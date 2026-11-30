"""Switch ③ — nightly idle consolidation and memory compression.

Four deterministic-first steps:

1. merge near-duplicate facts/topics (zero tokens);
2. archive stale ``handoff`` / ``todo`` memories and prune dead key-file paths;
3. collapse an over-grown module set (``> max_topics``) into at most
   ``max_topics`` modules while keeping every protected card;
4. slim fat cards (``> slim_token_threshold`` tokens) with a small LLM call,
   falling back to deterministic paragraph de-duplication.

The hard rule: **anything the user wrote or pinned stays byte-for-byte
unchanged and active**.  Every mutating run writes per-item before/after
snapshots so :func:`undo_consolidation` can restore the exact previous state.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .compiler import compile_project, estimate_tokens
from .distill import LlmHook, _call_llm, resolve_llm_config
from .learn import get_settings
from .redact import redact
from .store import (
    STATUS_ACTIVE,
    STATUS_ARCHIVED,
    STATUS_EXPIRED,
    Store,
    is_protected,
    parse_iso,
    similarity,
    utcnow,
)

DEFAULT_SIMILARITY_THRESHOLD = 0.78
TOPIC_SIMILARITY_THRESHOLD = 0.80
DEFAULT_MAX_TOPICS = 10
DEFAULT_SLIM_TOKEN_THRESHOLD = 2200
NIGHTLY_IDLE_SECONDS = 15 * 60
NIGHTLY_WINDOW_HOURS = 3

_FACT_RESTORE_FIELDS = (
    "content", "evidence", "confidence", "status", "supersedes_id",
    "superseded_by", "source_agent", "source_session", "ttl_days",
    "created_at", "updated_at", "forget_reason", "pinned", "user_authored",
)
_TOPIC_RESTORE_FIELDS = (
    "slug", "title", "category", "one_liner", "body_md", "superseded_md",
    "key_files", "source_refs", "source_kind", "priority", "status",
    "updated_at", "pinned", "user_authored",
)


# --- helpers -----------------------------------------------------------------


def _local_naive(moment: Optional[datetime]) -> Optional[datetime]:
    if moment is None:
        return None
    if moment.tzinfo is not None:
        return moment.astimezone().replace(tzinfo=None)
    return moment


def _parse_local(value: Optional[str]) -> Optional[datetime]:
    dt = parse_iso(value)
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone().replace(tzinfo=None)
    return dt


def _combine_evidence(*values: Iterable[str]) -> str:
    parts: List[str] = []
    for value in values:
        text = str(value or "").strip()
        if not text:
            continue
        for chunk in re.split(r"\s*\|\s*", text):
            chunk = chunk.strip()
            if chunk and chunk not in parts:
                parts.append(chunk)
    return " | ".join(parts)


def _merge_text(base: str, extra: str) -> str:
    """Lossless paragraph merge (dedupe identical blocks, keep order)."""
    parts: List[str] = []
    for chunk in (base, extra):
        for para in re.split(r"\n\s*\n", str(chunk or "")):
            text = para.strip()
            if not text:
                continue
            key = re.sub(r"\s+", "", text).lower()
            if any(re.sub(r"\s+", "", p).lower() == key for p in parts):
                continue
            parts.append(text)
    return "\n\n".join(parts)


def _merge_files(*groups: Iterable[str]) -> List[str]:
    out: List[str] = []
    for group in groups:
        for item in group or []:
            text = str(item or "").strip()
            if text and text not in out:
                out.append(text)
    return out


def _topic_text(topic: Dict[str, Any]) -> str:
    return f"{topic.get('title') or ''} {topic.get('one_liner') or ''}"


def _local_slim(text: str) -> str:
    """Deterministic zero-token dehydration: drop repeated paragraphs/lines."""
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", str(text or "")) if p.strip()]
    seen: set = set()
    kept: List[str] = []
    for para in paragraphs:
        key = re.sub(r"\s+", "", para).lower()
        if key in seen:
            continue
        seen.add(key)
        kept.append(para)
    joined = "\n\n".join(kept)
    if joined != str(text or "").strip():
        return joined
    # Paragraph-level dedupe produced nothing: drop repeated single lines.
    lines = [ln.rstrip() for ln in str(text or "").splitlines()]
    seen_lines: set = set()
    out: List[str] = []
    for line in lines:
        key = re.sub(r"\s+", "", line).lower()
        if key and key in seen_lines:
            continue
        if key:
            seen_lines.add(key)
        out.append(line)
    return "\n".join(out).strip()


def _snapshot(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    return json.loads(json.dumps(row, ensure_ascii=False, default=str))


def _preview_item(action: Dict[str, Any]) -> Dict[str, Any]:
    project_id = action.get("project_id")
    before = action.get("before") or {}
    return {
        "project_id": project_id,
        "action": action.get("action"),
        "item_type": action.get("type"),
        "item": str(before.get("content") or before.get("title") or action.get("key"))[:160],
        "before_status": before.get("status"),
        "after_status": (action.get("after") or {}).get("status"),
    }


# --- nightly gate ------------------------------------------------------------


def should_run_nightly(
    store: Store,
    settings: Dict[str, Any],
    now: Optional[datetime] = None,
) -> bool:
    """True when the machine is idle and the nightly window/24h catch-up fits."""
    if not bool(settings.get("nightly_consolidate")):
        return False
    if store.latest_session_update_seconds() < NIGHTLY_IDLE_SECONDS:
        return False
    moment = _local_naive(now or datetime.now())
    assert moment is not None
    start = int(settings.get("consolidate_hour", 2)) % 24
    window = {(start + offset) % 24 for offset in range(NIGHTLY_WINDOW_HOURS)}
    in_window = moment.hour in window

    last = store.last_successful_consolidation()
    if in_window:
        if last is None:
            return True
        last_local = _parse_local(last.get("finished_at") or last.get("started_at"))
        if last_local is None:
            return True
        return last_local.date() != moment.date()
    if last is None:
        return False
    last_utc = parse_iso(last.get("finished_at") or last.get("started_at"))
    elapsed = (utcnow() - last_utc).total_seconds() if last_utc else float("inf")
    return elapsed >= 24 * 3600


# --- dirty-project gate ------------------------------------------------------


def _project_is_dirty(store: Store, project_id: str, ttl_days: int, max_topics: int) -> bool:
    last = store.last_successful_consolidation(project_id)
    if last is None:
        return True
    since = last.get("finished_at") or last.get("started_at") or ""
    for table in ("memory_fact", "memory_topic"):
        row = store._conn.execute(
            f"SELECT 1 FROM {table} WHERE project_id=? AND "
            "(COALESCE(updated_at,'') > ? OR COALESCE(created_at,'') > ?) LIMIT 1"
            if table == "memory_fact"
            else f"SELECT 1 FROM {table} WHERE project_id=? AND COALESCE(updated_at,'') > ? LIMIT 1",
            (project_id, since, since) if table == "memory_fact" else (project_id, since),
        ).fetchone()
        if row:
            return True
    row = store._conn.execute(
        "SELECT 1 FROM session_digest WHERE project_id=? AND COALESCE(updated_at,'') > ? LIMIT 1",
        (project_id, since),
    ).fetchone()
    if row:
        return True
    if len(store.list_topics(project_id)) > max_topics:
        return True
    cutoff = (utcnow() - timedelta(days=max(1, ttl_days))).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    row = store._conn.execute(
        "SELECT 1 FROM memory_fact WHERE project_id=? AND status='active' "
        "AND kind IN ('handoff','todo') AND created_at < ? AND COALESCE(pinned,0)=0 "
        "AND COALESCE(user_authored,0)=0 LIMIT 1",
        (project_id, cutoff),
    ).fetchone()
    return bool(row)


# --- planning ----------------------------------------------------------------


def _plan_fact_merges(
    facts: List[Dict[str, Any]],
    threshold: float,
    project_id: Optional[str],
    actions: List[Dict[str, Any]],
) -> int:
    """Union-find near-duplicate facts; returns number of superseded losers.

    ``facts`` is the shared mutable planning state; this function updates the
    dicts in place so later steps see the post-merge statuses.
    """
    active = [f for f in facts if str(f.get("status") or "") == STATUS_ACTIVE]
    n = len(active)
    if n < 2:
        return 0
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for i in range(n):
        for j in range(i + 1, n):
            if similarity(active[i].get("content") or "", active[j].get("content") or "") >= threshold:
                union(i, j)

    groups: Dict[int, List[int]] = {}
    for idx in range(n):
        groups.setdefault(find(idx), []).append(idx)

    merged = 0
    for members in groups.values():
        if len(members) < 2:
            continue
        rows = [active[i] for i in members]
        protected = [r for r in rows if is_protected(r)]
        unprotected = [r for r in rows if not is_protected(r)]
        if len(protected) >= 2:
            # Protected entries never merge with each other; only unprotected
            # rows in the same duplicate cluster are attached to the first one.
            if not unprotected:
                continue
            winner = protected[0]
            losers = unprotected
        elif len(protected) == 1:
            winner = protected[0]
            losers = unprotected
        else:
            ordered = sorted(
                rows,
                key=lambda r: (str(r.get("updated_at") or ""), str(r.get("created_at") or ""),
                               float(r.get("confidence") or 0.0)),
                reverse=True,
            )
            winner = ordered[0]
            losers = [r for r in ordered[1:]]
        if not losers:
            continue
        if not is_protected(winner):
            evidence = _combine_evidence(
                winner.get("evidence"),
                *[r.get("evidence") for r in losers],
                *[r.get("content") for r in losers],
            )
            if evidence != str(winner.get("evidence") or ""):
                before = _snapshot(winner)
                winner["evidence"] = evidence
                actions.append({
                    "type": "fact", "key": winner["fact_id"], "project_id": project_id,
                    "action": "merge_evidence", "before": before, "after": _snapshot(winner),
                })
        for loser in losers:
            before = _snapshot(loser)
            loser["status"] = "superseded"
            loser["superseded_by"] = winner["fact_id"]
            loser["updated_at"] = _iso_now()
            actions.append({
                "type": "fact", "key": loser["fact_id"], "project_id": project_id,
                "action": "merge_fact", "before": before, "after": _snapshot(loser),
            })
            merged += 1
    return merged


def _iso_now() -> str:
    return utcnow().replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _plan_topic_merges(
    topics: List[Dict[str, Any]],
    project_id: str,
    actions: List[Dict[str, Any]],
) -> int:
    """Merge unprotected near-duplicate topic cards (zero tokens)."""
    active = [t for t in topics if str(t.get("status") or "") == STATUS_ACTIVE and not is_protected(t)]
    n = len(active)
    if n < 2:
        return 0
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i in range(n):
        for j in range(i + 1, n):
            if similarity(_topic_text(active[i]), _topic_text(active[j])) >= TOPIC_SIMILARITY_THRESHOLD:
                ra, rb = find(i), find(j)
                if ra != rb:
                    parent[rb] = ra
    groups: Dict[int, List[int]] = {}
    for idx in range(n):
        groups.setdefault(find(idx), []).append(idx)
    merged = 0
    for members in groups.values():
        if len(members) < 2:
            continue
        rows = [active[i] for i in members]
        rows.sort(key=lambda t: (int(t.get("priority") or 50), str(t.get("updated_at") or "")), reverse=True)
        winner = rows[0]
        before_winner = _snapshot(winner)
        for loser in rows[1:]:
            winner["body_md"] = _merge_text(winner.get("body_md") or "", loser.get("body_md") or "")
            winner["key_files"] = _merge_files(winner.get("key_files") or [], loser.get("key_files") or [])
            winner["source_refs"] = _merge_files(winner.get("source_refs") or [], loser.get("source_refs") or [])
        winner["updated_at"] = _iso_now()
        if _snapshot(winner) != before_winner:
            actions.append({
                "type": "topic", "key": winner["topic_id"], "project_id": project_id,
                "action": "merge_topic", "before": before_winner, "after": _snapshot(winner),
            })
        for loser in rows[1:]:
            before = _snapshot(loser)
            loser["status"] = STATUS_ARCHIVED
            loser["updated_at"] = _iso_now()
            actions.append({
                "type": "topic", "key": loser["topic_id"], "project_id": project_id,
                "action": "merge_topic", "before": before, "after": _snapshot(loser),
            })
            merged += 1
    return merged


def _plan_handoff_archives(
    facts: List[Dict[str, Any]],
    project_id: str,
    ttl_days: int,
    actions: List[Dict[str, Any]],
) -> int:
    now = utcnow()
    archived = 0
    for fact in facts:
        if str(fact.get("status") or "") != STATUS_ACTIVE or is_protected(fact):
            continue
        if str(fact.get("kind") or "").lower() not in ("handoff", "todo"):
            continue
        created = parse_iso(fact.get("created_at"))
        if created is None:
            continue
        due = created + timedelta(days=ttl_days) <= now
        if fact.get("ttl_days"):
            try:
                due = due or created + timedelta(days=int(fact["ttl_days"])) <= now
            except (TypeError, ValueError):
                pass
        if not due:
            continue
        before = _snapshot(fact)
        fact["status"] = STATUS_ARCHIVED
        fact["updated_at"] = _iso_now()
        actions.append({
            "type": "fact", "key": fact["fact_id"], "project_id": project_id,
            "action": "archive_handoff", "before": before, "after": _snapshot(fact),
        })
        archived += 1
    return archived


def _plan_stale_handoff_topics(
    topics: List[Dict[str, Any]],
    project_id: str,
    ttl_days: int,
    latest_session_update: Optional[str],
    actions: List[Dict[str, Any]],
) -> int:
    now = utcnow()
    active = [t for t in topics if str(t.get("status") or "") == STATUS_ACTIVE]
    latest_topic_update = max((str(t.get("updated_at") or "") for t in active), default="")
    archived = 0
    for topic in active:
        if is_protected(topic) or str(topic.get("category") or "") != "handoff":
            continue
        updated = parse_iso(topic.get("updated_at"))
        if updated is None or updated + timedelta(days=ttl_days) > now:
            continue
        newer_session = bool(latest_session_update and str(latest_session_update) > str(topic.get("updated_at") or ""))
        newer_topic = bool(
            latest_topic_update
            and latest_topic_update > str(topic.get("updated_at") or "")
            and latest_topic_update != str(topic.get("updated_at") or "")
        )
        if not (newer_session or newer_topic):
            continue
        before = _snapshot(topic)
        topic["status"] = STATUS_ARCHIVED
        topic["updated_at"] = _iso_now()
        actions.append({
            "type": "topic", "key": topic["topic_id"], "project_id": project_id,
            "action": "archive_handoff_topic", "before": before, "after": _snapshot(topic),
        })
        archived += 1
    return archived


def _key_file_exists(root: Path, raw: str) -> bool:
    text = str(raw or "").strip()
    if not text:
        return False
    if "://" in text:
        return True
    if re.match(r"^[A-Za-z]:[\\/]", text) or text.startswith(("/", "\\")):
        return True  # absolute paths are outside the project-relative check
    rel = text.replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    return (root / rel).exists()


def _plan_dead_paths(
    topics: List[Dict[str, Any]],
    project_id: str,
    root: Path,
    actions: List[Dict[str, Any]],
) -> int:
    if not root.is_dir():
        return 0
    cleaned = 0
    for topic in topics:
        if str(topic.get("status") or "") != STATUS_ACTIVE or is_protected(topic):
            continue
        files = [str(f) for f in (topic.get("key_files") or [])]
        alive = [f for f in files if _key_file_exists(root, f)]
        if alive == files:
            continue
        before = _snapshot(topic)
        topic["key_files"] = alive
        topic["updated_at"] = _iso_now()
        actions.append({
            "type": "topic", "key": topic["topic_id"], "project_id": project_id,
            "action": "prune_dead_path", "before": before, "after": _snapshot(topic),
        })
        cleaned += 1
    return cleaned


def _coerce_topic_groups(data: Any) -> List[List[str]]:
    raw: Any = []
    if isinstance(data, dict):
        for key in ("groups", "clusters", "items", "data"):
            if isinstance(data.get(key), list):
                raw = data[key]
                break
    elif isinstance(data, list):
        raw = data
    groups: List[List[str]] = []
    for item in raw:
        if isinstance(item, list):
            slugs = [str(x) for x in item if str(x).strip()]
        elif isinstance(item, dict):
            values = item.get("slugs") or item.get("modules") or item.get("items") or []
            slugs = [str(x) for x in values if str(x).strip()]
        else:
            continue
        if slugs:
            groups.append(slugs)
    return groups


def _cluster_messages(topics: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    system = (
        "你是 MapleMeM 的模块聚类器。只输出 JSON 对象，不要解释、不要 Markdown。"
        "把同一业务领域的模块分到一组，输出 {\"groups\":[[\"slug\", ...], ...]}；"
        "每组必须至少包含一个输入 slug，所有输入 slug 恰好出现一次。"
    )
    payload = [
        {"slug": t.get("slug"), "title": t.get("title"), "one_liner": t.get("one_liner")}
        for t in topics
    ]
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
    ]


def _cluster_topics(
    topics: List[Dict[str, Any]],
    target: int,
) -> List[List[Dict[str, Any]]]:
    clusters: List[List[Dict[str, Any]]] = [[t] for t in topics]
    while len(clusters) > target:
        best_i, best_j, best_sim = 0, 1, -1.0
        for i in range(len(clusters)):
            for j in range(i + 1, len(clusters)):
                sim = similarity(_topic_text(clusters[i][0]), _topic_text(clusters[j][0]))
                if sim > best_sim:
                    best_i, best_j, best_sim = i, j, sim
        clusters[best_i].extend(clusters[best_j])
        clusters.pop(best_j)
    return clusters


def _plan_topic_compaction(
    topics: List[Dict[str, Any]],
    project_id: str,
    max_topics: int,
    actions: List[Dict[str, Any]],
    *,
    use_llm: Optional[bool] = None,
    llm_call: Optional[LlmHook] = None,
    config: Optional[Dict[str, Any]] = None,
    budget_left: int = 0,
    stats: Optional[Dict[str, Any]] = None,
    dry_run: bool = False,
) -> int:
    active = [t for t in topics if str(t.get("status") or "") == STATUS_ACTIVE]
    if len(active) <= max_topics:
        return 0
    protected = [t for t in active if is_protected(t)]
    unprotected = [t for t in active if not is_protected(t)]
    target = max(1, max_topics - len(protected))
    if len(unprotected) <= target:
        return 0
    unprotected.sort(key=lambda t: (-int(t.get("priority") or 50), str(t.get("updated_at") or "")))
    stats = stats if stats is not None else {}
    clusters: Optional[List[List[Dict[str, Any]]]] = None
    llm_ready = use_llm is not False and (llm_call is not None or bool((config or {}).get("enabled")))
    if llm_ready and budget_left > 0 and not dry_run:
        try:
            data, usage = _call_llm(_cluster_messages(unprotected), config or {}, llm_call)
            stats["llm_calls"] = int(stats.get("llm_calls") or 0) + 1
            groups = _coerce_topic_groups(data)
            by_slug = {str(t.get("slug")): t for t in unprotected}
            mapped: List[List[Dict[str, Any]]] = []
            used: set = set()
            for group in groups:
                rows = [by_slug[s] for s in group if s in by_slug and s not in used]
                if rows:
                    mapped.append(rows)
                    used.update(str(r.get("slug")) for r in rows)
            for t in unprotected:
                if str(t.get("slug")) not in used:
                    mapped.append([t])
            if mapped and len(mapped) <= target:
                clusters = mapped
            input_tokens = int((usage or {}).get("input_tokens") or 0)
            output_tokens = int((usage or {}).get("output_tokens") or 0)
            if not input_tokens and not output_tokens:
                input_tokens = estimate_tokens(json.dumps(_cluster_messages(unprotected), ensure_ascii=False))
                output_tokens = estimate_tokens(json.dumps(groups, ensure_ascii=False))
            stats["tokens_used"] = int(stats.get("tokens_used") or 0) + input_tokens + output_tokens
        except Exception:
            clusters = None
    if not clusters:
        clusters = _cluster_topics(unprotected, target)
    compacted = 0
    for cluster in clusters:
        if len(cluster) < 2:
            continue
        cluster.sort(key=lambda t: (int(t.get("priority") or 50), str(t.get("updated_at") or "")), reverse=True)
        winner = cluster[0]
        before_winner = _snapshot(winner)
        for loser in cluster[1:]:
            winner["body_md"] = _merge_text(winner.get("body_md") or "", loser.get("body_md") or "")
            winner["key_files"] = _merge_files(winner.get("key_files") or [], loser.get("key_files") or [])
            winner["source_refs"] = _merge_files(winner.get("source_refs") or [], loser.get("source_refs") or [])
        winner["updated_at"] = _iso_now()
        actions.append({
            "type": "topic", "key": winner["topic_id"], "project_id": project_id,
            "action": "compact_topic", "before": before_winner, "after": _snapshot(winner),
        })
        for loser in cluster[1:]:
            before = _snapshot(loser)
            loser["status"] = STATUS_ARCHIVED
            loser["updated_at"] = _iso_now()
            actions.append({
                "type": "topic", "key": loser["topic_id"], "project_id": project_id,
                "action": "compact_topic", "before": before, "after": _snapshot(loser),
            })
            compacted += 1
    return compacted


def _slim_messages(topic: Dict[str, Any]) -> List[Dict[str, str]]:
    system = (
        "你是 MapleMeM 的记忆压缩器。只输出 JSON 对象，不要解释、不要 Markdown。"
        "要求：必须原样保留所有文件路径、端口、命令、数值阈值、正则、错误码与会话 ID；"
        "将被推翻的旧结论移入 superseded_md；body_md 压缩到 400~900 tokens（中文按字计）。"
    )
    user = json.dumps(
        {
            "title": topic.get("title") or "",
            "one_liner": topic.get("one_liner") or "",
            "body_md": topic.get("body_md") or "",
            "superseded_md": topic.get("superseded_md") or "",
            "output_format": {"body_md": "...", "superseded_md": "..."},
        },
        ensure_ascii=False,
    )
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def _plan_fat_cards(
    topics: List[Dict[str, Any]],
    project_id: str,
    *,
    slim_threshold: int,
    budget_left: int,
    use_llm: Optional[bool],
    llm_call: Optional[LlmHook],
    config: Dict[str, Any],
    stats: Dict[str, Any],
    actions: List[Dict[str, Any]],
    dry_run: bool,
) -> int:
    llm_ready = use_llm is not False and (llm_call is not None or bool(config.get("enabled")))
    slimmed = 0
    for topic in topics:
        if str(topic.get("status") or "") != STATUS_ACTIVE or is_protected(topic):
            continue
        body = str(topic.get("body_md") or "")
        if estimate_tokens(body) <= slim_threshold:
            continue
        before = _snapshot(topic)
        if dry_run:
            preview_body = _local_slim(body) or body
            after = _snapshot(topic)
            after["body_md"] = preview_body
            after["_slim_preview"] = True
            actions.append({
                "type": "topic", "key": topic["topic_id"], "project_id": project_id,
                "action": "slim_card", "before": before, "after": after,
            })
            slimmed += 1
            continue
        new_body = ""
        new_superseded = str(topic.get("superseded_md") or "")
        if llm_ready and budget_left > 0 and not dry_run:
            try:
                data, usage = _call_llm(_slim_messages(topic), config, llm_call)
                stats["llm_calls"] = int(stats.get("llm_calls") or 0) + 1
                if isinstance(data, dict):
                    candidate = str(data.get("body_md") or "").strip()
                    if len(candidate) >= 40 and estimate_tokens(candidate) < estimate_tokens(body):
                        new_body = redact(candidate)
                        if data.get("superseded_md"):
                            new_superseded = redact(str(data["superseded_md"]))
                        # Provenance guard: never lose session/thread IDs mentioned in the original card
                        orig_sids = list(dict.fromkeys(re.findall(r"\b(?:sess_[0-9a-zA-Z_-]{4,}|01a[0-9a-f-]{8,})\b", body)))
                        combined_out = new_body + "\n" + new_superseded
                        missing_sids = [sid for sid in orig_sids if sid not in combined_out]
                        if missing_sids:
                            new_body = new_body.rstrip() + "\n\n## 溯源引用补充\n" + "\n".join(f"- `{s}`" for s in missing_sids)
                input_tokens = int((usage or {}).get("input_tokens") or 0)
                output_tokens = int((usage or {}).get("output_tokens") or 0)
                if not input_tokens and not output_tokens:
                    input_tokens = estimate_tokens(json.dumps(_slim_messages(topic), ensure_ascii=False))
                    output_tokens = estimate_tokens(new_body)
                budget_left -= max(0, input_tokens) + max(0, output_tokens)
                stats["tokens_used"] = int(stats.get("tokens_used") or 0) + input_tokens + output_tokens
            except Exception:
                new_body = ""
        if not new_body:
            new_body = _local_slim(body)
        if not new_body or new_body == body:
            continue
        topic["body_md"] = new_body
        topic["superseded_md"] = new_superseded
        topic["updated_at"] = _iso_now()
        actions.append({
            "type": "topic", "key": topic["topic_id"], "project_id": project_id,
            "action": "slim_card", "before": before, "after": _snapshot(topic),
        })
        slimmed += 1
    return slimmed


def _plan_project(
    store: Store,
    proj: Dict[str, Any],
    *,
    similarity_threshold: float,
    ttl_days: int,
    max_topics: int,
    slim_threshold: int,
    budget_left: int,
    use_llm: Optional[bool],
    llm_call: Optional[LlmHook],
    config: Dict[str, Any],
    dry_run: bool,
    include_global: bool,
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    pid = str(proj["project_id"])
    actions: List[Dict[str, Any]] = []
    stats = {
        "facts_merged": 0, "items_archived": 0, "topics_compacted": 0,
        "cards_slimmed": 0, "paths_cleaned": 0, "llm_calls": 0, "tokens_used": 0,
    }

    project_facts = store.search_facts(project_id=pid, status="active", limit=100000)
    project_fact_state = [dict(f) for f in project_facts]
    groups: List[Tuple[List[Dict[str, Any]], Optional[str]]] = [
        (project_fact_state, pid)
    ]
    if include_global:
        global_facts = store.search_facts(scope="global", status="active", limit=100000)
        if global_facts:
            groups.append(([dict(f) for f in global_facts], None))
    for state, owner_pid in groups:
        stats["facts_merged"] += _plan_fact_merges(
            state, similarity_threshold, owner_pid, actions
        )

    topics = [dict(t) for t in store.list_topics(pid, status="active")]
    stats["topics_compacted"] += _plan_topic_merges(topics, pid, actions)
    stats["items_archived"] += _plan_handoff_archives(
        project_fact_state, pid, ttl_days, actions
    )

    sessions = store.list_sessions(pid, limit=1000)
    latest_session = max((str(s.get("updated_at") or "") for s in sessions), default="")
    stats["items_archived"] += _plan_stale_handoff_topics(
        topics, pid, ttl_days, latest_session, actions
    )
    stats["paths_cleaned"] += _plan_dead_paths(
        topics, pid, Path(str(proj.get("root") or "")), actions
    )

    stats["topics_compacted"] += _plan_topic_compaction(
        topics, pid, max_topics, actions,
        use_llm=use_llm, llm_call=llm_call, config=config,
        budget_left=budget_left, stats=stats, dry_run=dry_run,
    )
    budget_left = max(0, budget_left - int(stats.get("tokens_used") or 0))
    stats["cards_slimmed"] += _plan_fat_cards(
        topics, pid,
        slim_threshold=slim_threshold,
        budget_left=budget_left,
        use_llm=use_llm,
        llm_call=llm_call,
        config=config,
        stats=stats,
        actions=actions,
        dry_run=dry_run,
    )
    # Drop no-op actions (before == after) and keep deterministic ordering.
    actions = [a for a in actions if a.get("before") != a.get("after")]
    return actions, stats


# --- applying / undo ---------------------------------------------------------


def _apply_action(store: Store, run_id: str, action: Dict[str, Any]) -> None:
    item_type = str(action.get("type") or "")
    key = str(action.get("key") or "")
    before = action.get("before") or {}
    after = action.get("after") or {}
    if item_type == "fact":
        fields = {
            k: after.get(k)
            for k in _FACT_RESTORE_FIELDS
            if k in after and before.get(k) != after.get(k)
        }
        if fields:
            store.update_fact(key, **fields)
    elif item_type == "topic":
        fields = {
            k: after.get(k)
            for k in _TOPIC_RESTORE_FIELDS
            if k in after and before.get(k) != after.get(k)
        }
        if fields:
            store.update_topic(key, **fields)
    store.add_consolidation_item(
        run_id,
        item_type=item_type,
        item_key=key,
        project_id=action.get("project_id"),
        before=_snapshot(before),
        after=_snapshot(after),
    )


def _restore_snapshot(store: Store, item: Dict[str, Any]) -> bool:
    item_type = str(item.get("item_type") or "")
    key = str(item.get("item_key") or "")
    before = item.get("before_json")
    if before is None:
        if item_type == "fact":
            store.delete_fact_row(key)
        elif item_type == "topic":
            store.delete_topic_row(key)
        return True
    if item_type == "fact":
        fields = {k: before.get(k) for k in _FACT_RESTORE_FIELDS if k in before}
        return store.update_fact(key, **fields) is not None
    if item_type == "topic":
        fields = {k: before.get(k) for k in _TOPIC_RESTORE_FIELDS if k in before}
        return store.update_topic(key, **fields) is not None
    return False


def _recompile_projects(store: Store, project_ids: Iterable[str]) -> List[str]:
    done: List[str] = []
    for pid in sorted({str(p) for p in project_ids if p}):
        proj = store.get_project(pid)
        if not proj or not Path(str(proj.get("root") or "")).is_dir():
            continue
        try:
            compile_project(store, proj, force_agents_sync=True)
            done.append(pid)
        except Exception:  # pragma: no cover - never fail a batch over render
            continue
    return done


# --- public entry points -----------------------------------------------------


def run_consolidation(
    store: Store,
    *,
    project_id: Optional[str] = None,
    dry_run: bool = False,
    use_llm: Optional[bool] = None,
    llm_call: Optional[LlmHook] = None,
    similarity_threshold: float = DEFAULT_SIMILARITY_THRESHOLD,
    handoff_ttl_days: Optional[int] = None,
    max_topics: int = DEFAULT_MAX_TOPICS,
    slim_token_threshold: int = DEFAULT_SLIM_TOKEN_THRESHOLD,
    daily_token_budget: Optional[int] = None,
    trigger: str = "manual",
    home: Optional[Path] = None,
) -> Dict[str, Any]:
    settings = get_settings(store)
    ttl_days = int(handoff_ttl_days if handoff_ttl_days is not None else settings["consolidate_handoff_ttl_days"])
    budget = int(daily_token_budget if daily_token_budget is not None else settings["consolidate_daily_token_budget"])
    config = resolve_llm_config(home)

    projects: List[Dict[str, Any]] = []
    if project_id:
        proj = store.get_project(project_id)
        if not proj:
            proj = store.find_project_by_root(project_id)
        if not proj:
            raise KeyError(f"unknown project {project_id!r}")
        projects = [proj]
    else:
        projects = store.list_projects()
        if trigger == "daemon":
            from .backfill import is_noise_project_path

            projects = [p for p in projects if p.get("root") and not is_noise_project_path(p["root"])]

    all_actions: List[Dict[str, Any]] = []
    project_reports: List[Dict[str, Any]] = []
    totals = {
        "facts_merged": 0, "items_archived": 0, "topics_compacted": 0,
        "cards_slimmed": 0, "paths_cleaned": 0, "llm_calls": 0, "tokens_used": 0,
    }
    skipped_dirty = 0
    global_done = False
    for proj in projects:
        pid = str(proj["project_id"])
        if trigger == "daemon" and not _project_is_dirty(store, pid, ttl_days, max_topics):
            skipped_dirty += 1
            project_reports.append({
                "project_id": pid, "name": proj.get("name"),
                "skipped": "clean", "facts_merged": 0, "items_archived": 0,
                "topics_compacted": 0, "cards_slimmed": 0,
            })
            continue
        include_global = not global_done
        global_done = True
        actions, stats = _plan_project(
            store, proj,
            similarity_threshold=similarity_threshold,
            ttl_days=ttl_days,
            max_topics=max_topics,
            slim_threshold=slim_token_threshold,
            budget_left=budget,
            use_llm=use_llm,
            llm_call=llm_call,
            config=config,
            dry_run=dry_run,
            include_global=include_global,
        )
        budget = max(0, budget - int(stats.get("tokens_used") or 0))
        all_actions.extend(actions)
        entry = {"project_id": pid, "name": proj.get("name"), "skipped": ""}
        entry.update(stats)
        project_reports.append(entry)
        for key in totals:
            totals[key] += int(stats.get(key) or 0)

    preview = [_preview_item(a) for a in all_actions]
    run_id: Optional[str] = None
    if not dry_run:
        run_id = store.create_consolidation_run(
            project_id=project_id, trigger=trigger, dry_run=False,
            details={"projects": project_reports},
        )
        for action in all_actions:
            _apply_action(store, run_id, action)
        store.finish_consolidation_run(
            run_id,
            facts_merged=totals["facts_merged"],
            items_archived=totals["items_archived"],
            topics_compacted=totals["topics_compacted"],
            cards_slimmed=totals["cards_slimmed"],
            details={"projects": project_reports, "preview_actions": preview},
        )
        affected = {a.get("project_id") for a in all_actions}
        if None in affected or project_id is None:
            affected |= {
                p["project_id"] for p in store.list_projects() if p.get("root")
            }
        _recompile_projects(store, affected)

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "run_id": run_id,
        "trigger": trigger,
        "project_id": project_id,
        "projects": project_reports,
        "skipped_dirty": skipped_dirty,
        "preview_actions": preview,
        **totals,
    }


def undo_consolidation(store: Store, run_id: Optional[str] = None) -> Dict[str, Any]:
    run = store.get_consolidation_run(run_id) if run_id else store.latest_undoable_run()
    if not run:
        raise KeyError("no consolidation run to undo")
    if int(run.get("dry_run") or 0):
        raise ValueError("cannot undo a dry-run preview")
    if int(run.get("undone") or 0):
        raise ValueError("consolidation run already undone")
    rid = str(run["run_id"])
    items = store.list_consolidation_items(rid)
    restored = 0
    project_ids = {run.get("project_id")} | {it.get("project_id") for it in items}
    if None in project_ids or run.get("project_id") is None:
        project_ids |= {
            p["project_id"] for p in store.list_projects() if p.get("root")
        }
    for item in reversed(items):
        if _restore_snapshot(store, item):
            restored += 1
    store.mark_consolidation_run_undone(rid)
    _recompile_projects(store, [p for p in project_ids if p])
    return {
        "ok": True,
        "undone": True,
        "run_id": rid,
        "items_restored": restored,
        "projects": sorted({str(p) for p in project_ids if p}),
    }
