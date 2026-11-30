"""Low-token module distillation (write-side tiers 2/3).

Pipeline
--------
1. Native cards are ingested for **zero** LLM tokens (``native_ingest``).
2. If a project has more native cards than ``max_topics``, one *compaction*
   request is sent with only ``title — one_liner`` per card (never the bodies);
   bodies are merged locally so no detail is lost.
3. Gap sessions (main sessions not covered by a native card and not already
   referenced by a topic) are distilled in batches of ≤15 using only the Stage-2
   ``outcome`` snippet — the raw message table is never read.
4. Any network / credential failure degrades to a deterministic grouping so
   ``smem sync`` / ``smem distill`` always finish.

The API key only ever lives in the ``config`` dict used to build the
``Authorization`` header; it is never logged, raised or persisted.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from .native_ingest import ingest_all_native
from .redact import redact
from .store import Store, safe_slug

LLM_CATEGORIES = ("map", "rule", "topic", "handoff")
CATEGORY_PRIORITY = {"rule": 90, "map": 80, "handoff": 70, "topic": 50}
MAX_BATCH_SESSIONS = 15
LLM_TIMEOUT_SECONDS = 60

LlmHook = Callable[[List[Dict[str, str]], Dict[str, Any]], Any]


# --- LLM configuration -------------------------------------------------------


def _norm_base_url(base: str) -> str:
    base = (base or "").strip().rstrip("/")
    if not base:
        return "https://api.deepseek.com/v1"
    if base.endswith("/chat/completions"):
        return base[: -len("/chat/completions")]
    if base.endswith("/v1"):
        return base
    return base + "/v1"


def _provider_rules(home: Optional[Path]) -> List[Dict[str, Any]]:
    path = (Path(home) if home else Path.home()) / ".zcode" / "v2" / "provider_config.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return []
    rules = (
        ((data.get("config") or {}).get("providerConfigRules") or {}).get("providerRules")
        or []
    )
    return [r for r in rules if isinstance(r, dict)]


def _rule_llm_config(rule: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    cfg = rule.get("config") if isinstance(rule.get("config"), dict) else {}
    access = cfg.get("access") if isinstance(cfg.get("access"), dict) else {}
    api = cfg.get("api") if isinstance(cfg.get("api"), dict) else {}
    if api.get("type") != "openai-chat-completions":
        return None
    key = str(access.get("apiKey") or "").strip()
    base = str(api.get("baseUrl") or "").strip()
    if not key or not base:
        return None
    models = [
        str(m)
        for m in (cfg.get("personalModelIds") or cfg.get("modelOrder") or [])
        if str(m).strip()
    ]
    model = (
        next((m for m in models if "deepseek-v4.1-flash" in m), "")
        or next((m for m in models if "deepseek-v4-flash" in m), "")
        or (models[0] if models else "")
    )
    if not model:
        return None
    if "api.deepseek.com" in base.lower() and "deepseek" in model:
        score = 3
    elif "deepseek-v4.1-flash" in model:
        score = 2
    elif "deepseek-v4-flash" in model:
        score = 1
    else:
        score = 0
    return {
        "api_key": key,
        "base_url": _norm_base_url(base),
        "model": model,
        "provider": str(rule.get("providerName") or ""),
        "source": "provider_config",
        "enabled": True,
        "score": score,
    }


def resolve_llm_config(home: Optional[Path] = None) -> Dict[str, Any]:
    """Env first, then the host's enabled OpenAI-compatible provider rules."""
    candidates = sorted(
        [c for c in (_rule_llm_config(r) for r in _provider_rules(home)) if c],
        key=lambda c: (-c["score"], c["provider"]),
    )
    for c in candidates:
        c.pop("score", None)

    explicit_base = (os.environ.get("SHADOW_MEMORY_LLM_BASE_URL") or os.environ.get("OPENAI_BASE_URL") or "").strip()
    key = (
        os.environ.get("SHADOW_MEMORY_LLM_API_KEY")
        or os.environ.get("DEEPSEEK_API_KEY")
        or (os.environ.get("OPENAI_API_KEY") if explicit_base else "")
        or ""
    ).strip()
    base = _norm_base_url(os.environ.get("SHADOW_MEMORY_LLM_BASE_URL") or explicit_base)
    model = (os.environ.get("SHADOW_MEMORY_LLM_MODEL") or "deepseek-chat").strip()
    if key:
        return {
            "api_key": key,
            "base_url": base,
            "model": model,
            "provider": "env",
            "source": "env",
            "enabled": True,
            "fallbacks": candidates,
        }

    if candidates:
        best = dict(candidates[0])
        best["fallbacks"] = candidates[1:]
        return best
    return {
        "api_key": "",
        "base_url": base,
        "model": model,
        "provider": "",
        "source": "",
        "enabled": False,
        "fallbacks": [],
    }


# --- raw HTTP ----------------------------------------------------------------


def _parse_json_block(content: str) -> Any:
    text = (content or "").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except ValueError:
        pass
    for opener in ("[", "{"):
        idx = text.find(opener)
        if idx < 0:
            continue
        try:
            obj, _end = json.JSONDecoder().raw_decode(text[idx:])
            return obj
        except ValueError:
            continue
    raise ValueError("LLM response is not valid JSON")


def call_llm_json(
    messages: Sequence[Dict[str, str]],
    config: Dict[str, Any],
    *,
    timeout: int = LLM_TIMEOUT_SECONDS,
) -> Tuple[Any, Dict[str, int]]:
    """One OpenAI-compatible chat completion returning parsed JSON + usage."""
    if not config.get("api_key"):
        raise RuntimeError("no LLM credentials available")
    payload = {
        "model": config.get("model") or "deepseek-chat",
        "messages": list(messages),
        "temperature": 0.2,
        "stream": False,
    }
    req = urllib.request.Request(
        config["base_url"].rstrip("/") + "/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + str(config["api_key"]),
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read().decode("utf-8", errors="replace")
    data = json.loads(body)
    choices = data.get("choices") or []
    content = ""
    if choices:
        message = choices[0].get("message") or {}
        content = message.get("content") or ""
    usage = data.get("usage") or {}
    return _parse_json_block(content), {
        "input_tokens": int(usage.get("prompt_tokens") or 0),
        "output_tokens": int(usage.get("completion_tokens") or 0),
    }


def _call_llm(
    messages: Sequence[Dict[str, str]],
    config: Dict[str, Any],
    llm_call: Optional[LlmHook],
) -> Tuple[Any, Dict[str, int]]:
    if llm_call is not None:
        result = llm_call(list(messages), dict(config))
        if isinstance(result, tuple) and len(result) == 2:
            return result[0], dict(result[1] or {})
        return result, {"input_tokens": 0, "output_tokens": 0}
    chain = [config] + list(config.get("fallbacks") or [])
    last_exc: Optional[Exception] = None
    for idx, cand in enumerate(chain):
        if not cand.get("api_key"):
            continue
        try:
            res = call_llm_json(messages, cand)
            if idx > 0:
                # Promote working fallback in-place so remaining batches skip dead credentials
                for k in ("api_key", "base_url", "model", "provider", "source"):
                    config[k] = cand.get(k, "")
                config["fallbacks"] = [c for j, c in enumerate(chain) if j != idx]
            return res
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            continue
    if last_exc is not None:
        raise last_exc
    return call_llm_json(messages, config)


def _coerce_topic_list(data: Any) -> List[Dict[str, Any]]:
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for key in ("topics", "items", "results", "data", "modules"):
            value = data.get(key)
            if isinstance(value, list):
                return [x for x in value if isinstance(x, dict)]
    return []


def _first_sentence(text: str, limit: int = 200) -> str:
    """One complete sentence/clause, never a mid-word cut."""
    text = (text or "").strip()
    if not text:
        return ""
    # prefer a complete line / bullet
    for line in text.splitlines():
        line = line.strip().lstrip("#").strip()
        line = re.sub(r"^[-*+]\s+", "", line)
        if len(line) >= 12:
            text = line
            break
    if len(text) <= limit:
        return text
    for sep in ("。", "；", "！", "？", ". ", "; "):
        idx = text.find(sep)
        if 20 <= idx <= limit:
            return text[: idx + 1].strip()
    return text[:limit].rsplit(" ", 1)[0].rstrip("，,、;；") + "…"


# --- native card compaction --------------------------------------------------


def _prefix_key(slug: str) -> str:
    return slug.split("-", 1)[0] if "-" in slug else slug


def _group_fallback(
    cards: Sequence[Dict[str, Any]], max_topics: int
) -> List[List[Dict[str, Any]]]:
    """Deterministic grouping: same slug prefix first, then balanced chunks."""
    if not cards:
        return []
    if len(cards) <= max_topics:
        return [[c] for c in cards]
    buckets: Dict[str, List[Dict[str, Any]]] = {}
    for card in cards:
        buckets.setdefault(_prefix_key(str(card.get("slug") or "")), []).append(card)
    groups = sorted(buckets.values(), key=lambda g: (-len(g), str(g[0].get("slug"))))
    if len(groups) > max_topics:
        keep = groups[: max_topics - 1]
        rest = [c for g in groups[max_topics - 1 :] for c in g]
        keep.append(rest)
        groups = keep
    if len(groups) <= 1:
        size = max(1, (len(cards) + max_topics - 1) // max_topics)
        groups = [list(cards[i : i + size]) for i in range(0, len(cards), size)]
    return [g for g in groups if g][:max_topics]


def _merge_card_group(group: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    first = group[0]
    refs: List[str] = []
    files: List[str] = []
    for c in group:
        if c.get("origin_session_id") and c["origin_session_id"] not in refs:
            refs.append(c["origin_session_id"])
        for f in c.get("key_files") or []:
            if f not in files:
                files.append(f)
    parts: List[str] = []
    for c in group:
        head = f"### {c.get('title') or c.get('slug')}"
        if c.get("origin_session_id"):
            head += f"（来源 {c['origin_session_id']}）"
        parts.append(head + "\n\n" + str(c.get("body_md") or "").strip())
    prefix = _prefix_key(str(first.get("slug") or ""))
    if len(group) > 1:
        title = f"{prefix} 模块" if prefix and prefix != "topic" else str(first.get("title") or prefix)
        one_liner = "；".join(
            str(c.get("one_liner") or "").strip() for c in group[:3] if c.get("one_liner")
        )[:220]
    else:
        title = str(first.get("title") or prefix or "模块")
        one_liner = str(first.get("one_liner") or "")[:220]
    return {
        "slug": safe_slug(str(first.get("slug") or title)),
        "title": title,
        "one_liner": one_liner,
        "body_md": "\n\n---\n\n".join(parts),
        "key_files": files[:8],
        "source_refs": refs,
        "source_kind": str(first.get("source_kind") or "native_zcode"),
        "category": "topic",
        "priority": 50,
        "superseded_md": "",
    }


def _compact_prompt(cards: Sequence[Dict[str, Any]], max_topics: int) -> List[Dict[str, str]]:
    compact_cards = [
        {
            "card_index": i,
            "title": str(c.get("title") or "")[:120],
            "one_liner": str(c.get("one_liner") or "")[:220],
        }
        for i, c in enumerate(cards)
    ]
    system = (
        "你是项目记忆压缩器。把同一业务模块的卡片聚成 6..max_topics 个模块。"
        "严禁输出推理过程或解释，只输出一个 JSON 对象。title ≤20 字，"
        "one_liner 是一句完整硬结论（≤100 字，保留关键数字与定稿文件名）；"
        "card_indices 必须覆盖所有输入卡片，且每个 index 只出现一次。"
    )
    user = json.dumps(
        {
            "task": "compact_native_cards",
            "language": "zh",
            "min_topics": 6,
            "max_topics": max_topics,
            "schema": {
                "topics": [
                    {
                        "slug": "lowercase-ascii-slug",
                        "title": "模块标题",
                        "one_liner": "一句话结论",
                        "card_indices": [0, 1],
                    }
                ]
            },
            "cards": compact_cards,
        },
        ensure_ascii=False,
    )
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def compact_native_cards(
    cards: Sequence[Dict[str, Any]],
    *,
    max_topics: int = 10,
    use_llm: bool = True,
    config: Optional[Dict[str, Any]] = None,
    llm_call: Optional[LlmHook] = None,
) -> Dict[str, Any]:
    """Cluster native cards into ≤``max_topics`` modules (bodies merged locally)."""
    cards = [c for c in cards if str(c.get("one_liner") or "").strip()]
    warnings: List[str] = []
    stats = {"llm_calls": 0, "llm_input_tokens": 0, "llm_output_tokens": 0}
    if not cards:
        return {"topics": [], "warnings": warnings, **stats}

    groups: Optional[List[List[Dict[str, Any]]]] = None
    if len(cards) <= max_topics:
        groups = [[c] for c in cards]
    elif use_llm and config and config.get("enabled"):
        try:
            data, usage = _call_llm(_compact_prompt(cards, max_topics), config, llm_call)
            stats["llm_calls"] += 1
            stats["llm_input_tokens"] += int(usage.get("input_tokens") or 0)
            stats["llm_output_tokens"] += int(usage.get("output_tokens") or 0)
            used = set()
            parsed: List[List[Dict[str, Any]]] = []
            for item in _coerce_topic_list(data)[:max_topics]:
                indices = item.get("card_indices")
                if not isinstance(indices, list):
                    continue
                picked: List[Dict[str, Any]] = []
                for raw in indices:
                    try:
                        idx = int(raw)
                    except (TypeError, ValueError):
                        continue
                    if 0 <= idx < len(cards) and idx not in used:
                        used.add(idx)
                        picked.append(cards[idx])
                if not picked:
                    continue
                merged = _merge_card_group(picked)
                merged["slug"] = safe_slug(str(item.get("slug") or merged["slug"]))
                merged["title"] = str(item.get("title") or merged["title"])[:120]
                merged["one_liner"] = str(item.get("one_liner") or merged["one_liner"])[:240]
                parsed.append(merged)
            if parsed:
                groups = None  # already merged
                if len(used) < len(cards):
                    warnings.append(
                        f"compaction covered {len(used)}/{len(cards)} cards; "
                        f"uncovered cards go to the fallback module"
                    )
                    rest = [c for i, c in enumerate(cards) if i not in used]
                    parsed.append(_merge_card_group(rest))
                return {"topics": parsed[:max_topics], "warnings": warnings, **stats}
            warnings.append("compaction returned no usable group; using deterministic grouping")
        except Exception as exc:  # noqa: BLE001 - must never break smem sync
            warnings.append(f"compaction LLM failed ({type(exc).__name__}); fallback used")

    if groups is None:
        groups = _group_fallback(cards, max_topics)
    topics = [_merge_card_group(g) for g in groups]
    return {"topics": topics[:max_topics], "warnings": warnings, **stats}


# --- gap session distillation ------------------------------------------------


def _session_date(session: Dict[str, Any]) -> str:
    return str(session.get("updated_at") or "")[:10]


def _gap_prompt(
    sessions: Sequence[Dict[str, Any]],
    existing_topics: Sequence[Dict[str, Any]],
    max_topics: int,
    *,
    strict_cover: bool = False,
) -> List[Dict[str, str]]:
    system = (
        "你是项目记忆蒸馏器。基于给出的会话结论片段，只输出一个 JSON 数组；"
        "严禁输出推理过程、思考过程或解释。"
        "若会话是纯问候/测试/无结论中断，输出 {\"action\":\"SKIP\"}。"
        "否则输出 {action:\"UPSERT_TOPIC\", slug, title, category(map|rule|topic|handoff), "
        "one_liner(一句完整硬结论，≤100 字，含关键数字与产物名), points(≤4 条要点), "
        "superseded_note(若推翻旧结论则说明), key_files(数组), source_session_ids(数组)}。"
        "同一业务模块必须合并，本批输出条目数不超过 6。"
        "已有模块能容纳时必须复用其 slug；active 模块总数不得超过 max_topics。"
        "source_session_ids 只能取自本批输入的 session_id，禁止编造。"
    )
    if strict_cover:
        system += (
            "这是补录轮：本批每个 session_id 必须至少被一个输出条目的 "
            "source_session_ids 引用；禁止新建模块，只能复用 existing_topics 的 slug。"
        )
    payload = {
        "task": "distill_gap_sessions",
        "language": "zh",
        "max_topics": max_topics,
        "existing_topics": [
            {
                "slug": t.get("slug"),
                "title": t.get("title"),
                "one_liner": t.get("one_liner"),
            }
            for t in existing_topics
        ],
        "sessions": [
            {
                "session_id": s.get("session_id"),
                "date": _session_date(s),
                "clean_title": (s.get("clean_title") or "")[:120],
                "outcome": (s.get("outcome") or "")[:1200],
                "touched_files": list(s.get("touched_files") or [])[:6],
            }
            for s in sessions
        ],
    }
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
    ]


def _outcome_excerpt(text: str, max_chars: int = 2200) -> str:
    """Keep the complete Stage-1 structured outcome (≤2000 chars) without mid-body elision.

    Chopping a 1.8k-char outcome with ``…（中段略）…`` inside an L2 card saves only
    ~300 tokens when opened, while forcing the reader agent to spend extra turns
    chasing ``.agents/sessions/`` for the missing middle section.
    """
    t = (text or "").strip()
    if not t or len(t) <= max_chars:
        return t
    cut = t[:max_chars]
    nl = cut.rfind("\n")
    if nl >= max_chars * 2 // 3:
        cut = cut[:nl]
    return cut.rstrip()


def _body_from_points(points: Sequence[Any], sessions: Sequence[Dict[str, Any]]) -> str:
    lines = [f"- {str(p).strip()}" for p in points if str(p).strip()]
    if sessions:
        lines.append("")
        lines.append("## 来源会话")
        for s in sessions:
            lines.append(
                f"- `{s.get('session_id')}` · {_session_date(s)} · "
                f"{(s.get('clean_title') or '')[:80]}"
            )
        # keep at most two verbatim excerpts (the longest ones) so decisive
        # numbers survive even when the LLM's points compress them away
        longest = sorted(
            sessions, key=lambda s: len(s.get("outcome") or ""), reverse=True
        )[:2]
        for s in longest:
            excerpt = _outcome_excerpt(s.get("outcome") or "")
            if not excerpt:
                continue
            lines += [
                "",
                f"### 原文摘录 · {s.get('session_id')} · {_session_date(s)}",
                excerpt,
            ]
    return "\n".join(lines).strip()


def _merge_one_liner(prev: str, new: str, limit: int = 130) -> str:
    """Merge two batch one-liners without letting a peripheral batch win.

    A later batch may carry the core baseline that the first batch missed, so a
    shorter-but-more-important line must not be discarded just by length.
    """
    prev = (prev or "").strip().rstrip("。；;")
    new = (new or "").strip().rstrip("。；;")
    if not prev:
        return new[:limit]
    if not new:
        return prev[:limit]
    if new in prev:
        return prev[:limit]
    if prev in new:
        return new[:limit]
    merged = f"{prev}；{new}"
    if len(merged) <= limit:
        return merged
    head_cap = max(30, int(limit * 0.58))
    head = prev[:head_cap]
    h_idx = max(head.rfind("；"), head.rfind("，"), head.rfind("。"))
    if h_idx >= head_cap // 2:
        head = head[:h_idx]
    tail_cap = max(20, limit - len(head) - 1)
    tail = new[:tail_cap]
    t_idx = max(tail.rfind("；"), tail.rfind("，"), tail.rfind("。"))
    if t_idx >= tail_cap // 2:
        tail = tail[:t_idx]
    return f"{head.rstrip('，,、；;')}；{tail.rstrip('，,、；;')}"[:limit]


def _apply_gap_items(
    items: Sequence[Dict[str, Any]],
    batch: Sequence[Dict[str, Any]],
    *,
    store: Store,
    pid: str,
    max_topics: int,
    active_slugs: set,
    stats: Dict[str, Any],
) -> set:
    """Validate LLM gap items, merge into existing modules, return covered ids."""
    accepted: set = set()
    allowed = {str(s.get("session_id")) for s in batch}
    for item in items:
        action = str(item.get("action") or "").strip().upper()
        if action == "SKIP":
            continue
        if action not in ("", "UPSERT_TOPIC"):
            continue
        refs = [
            str(x) for x in (item.get("source_session_ids") or []) if str(x) in allowed
        ]
        if not refs:
            stats["warnings"].append(
                f"rejected hallucinated topic {item.get('slug')!r}: no valid source_session_ids"
            )
            continue
        slug = safe_slug(str(item.get("slug") or item.get("title") or ""))
        title = str(item.get("title") or "").strip()[:120]
        one_liner = str(item.get("one_liner") or "").strip()[:240]
        if not title or not one_liner:
            continue
        prev = store.find_topic(pid, slug)
        if prev is None and len(active_slugs) >= max_topics:
            stats["warnings"].append(
                f"topic cap {max_topics} reached; skipped new module {slug!r}"
            )
            continue
        category = str(item.get("category") or "topic").strip().lower()
        if category not in LLM_CATEGORIES:
            category = "topic"
        batch_sessions = [s for s in batch if str(s.get("session_id")) in refs]
        points = item.get("points") if isinstance(item.get("points"), list) else []
        body_md = _body_from_points(points, batch_sessions)
        if not body_md:
            body_md = "\n".join(
                f"- {_first_sentence(s.get('outcome') or '', 600)}" for s in batch_sessions
            )
        key_files = [
            str(f) for f in (item.get("key_files") or []) if str(f).strip()
        ][:8]
        if not key_files:
            key_files = [
                f for s in batch_sessions for f in (s.get("touched_files") or [])
            ][:8]
        superseded = redact(str(item.get("superseded_note") or ""))
        if prev:
            # same module touched by several batches: keep every reference and
            # append (never replace) the earlier body so nothing is lost
            refs = list(dict.fromkeys(list(prev.get("source_refs") or []) + refs))
            prev_body = str(prev.get("body_md") or "").strip()
            extra = body_md
            if "### 原文摘录" in extra:
                # the first creation already kept verbatim excerpts; do not
                # duplicate them when a later batch merges into this module
                extra = extra.split("### 原文摘录")[0].rstrip()
            if extra and extra not in prev_body:
                body_md = (prev_body + "\n\n" + extra).strip() if prev_body else extra
            else:
                body_md = prev_body
            one_liner = _merge_one_liner(str(prev.get("one_liner") or ""), one_liner)
            key_files = list(
                dict.fromkeys(list(prev.get("key_files") or []) + key_files)
            )[:12]
            if not superseded:
                superseded = str(prev.get("superseded_md") or "")
        store.upsert_topic(
            project_id=pid,
            slug=slug,
            title=title,
            one_liner=redact(one_liner),
            category=category,
            body_md=body_md,
            superseded_md=superseded,
            key_files=key_files,
            source_refs=refs,
            source_kind="session",
            priority=CATEGORY_PRIORITY.get(category, 50),
        )
        active_slugs.add(slug)
        accepted.update(refs)
    return accepted


def _session_dir_key(path: str, root: str = "") -> str:
    p = str(path or "").replace("\\", "/")
    r = str(root or "").replace("\\", "/").rstrip("/")
    if r and p.lower().startswith(r.lower() + "/"):
        p = p[len(r) + 1 :]
    parts = [x for x in p.split("/") if x and x != "."]
    if parts and parts[0].endswith(":"):
        parts = parts[1:]
    if parts and parts[0].lower() in ("zcode", "users", "home"):
        parts = parts[1:]
    return parts[0] if parts else ""


def _deterministic_session_topics(
    sessions: Sequence[Dict[str, Any]], max_topics: int, root: str = ""
) -> List[Dict[str, Any]]:
    """Offline fallback: group by the first project-relative directory segment."""
    buckets: Dict[str, List[Dict[str, Any]]] = {}
    for s in sessions:
        key = ""
        for f in s.get("touched_files") or []:
            key = _session_dir_key(str(f), root)
            if key:
                break
        buckets.setdefault(key or "general", []).append(s)

    groups = sorted(buckets.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    if len(groups) > max_topics:
        head = groups[: max_topics - 1]
        tail = [s for _k, g in groups[max_topics - 1 :] for s in g]
        groups = head + [("other", tail)]
    topics: List[Dict[str, Any]] = []
    for key, group in groups:
        group = sorted(group, key=lambda s: str(s.get("updated_at") or ""), reverse=True)
        lead = group[0]
        one_liner = _first_sentence(lead.get("outcome") or lead.get("clean_title") or key, 200)
        title = "其他会话结论" if key in ("general", "other") else f"{key} 模块"
        body_lines: List[str] = []
        for s in group:
            body_lines.append(
                f"### {_session_date(s)} · {(s.get('clean_title') or '未命名会话')[:80]}\n"
                f"- 结论：{_first_sentence(s.get('outcome') or '', 600)}"
            )
            files = list(s.get("touched_files") or [])[:5]
            if files:
                body_lines.append("- 文件：" + "、".join(f"`{f}`" for f in files))
            body_lines.append(f"- 溯源：`{s.get('session_id')}`")
        topics.append(
            {
                "slug": safe_slug(key if key not in ("general", "other") else "session-conclusions"),
                "title": title,
                "one_liner": one_liner or title,
                "body_md": "\n\n".join(body_lines),
                "key_files": [f for s in group for f in (s.get("touched_files") or [])][:8],
                "source_refs": [str(s.get("session_id")) for s in group if s.get("session_id")],
                "source_kind": "session",
                "category": "topic",
                "priority": 50,
                "superseded_md": "",
            }
        )
    return topics


# --- public entry ------------------------------------------------------------


def _as_project(store: Store, project: Any) -> Dict[str, Any]:
    if isinstance(project, dict):
        if project.get("project_id"):
            return project
        if project.get("root"):
            return store.ensure_project(project["root"])
    if isinstance(project, (str, os.PathLike)):
        return store.ensure_project(str(project))
    raise ValueError("project must be a dict, path or root string")


def distill_project_topics(
    store: Store,
    project: Any,
    *,
    home: Optional[Path] = None,
    max_topics: int = 10,
    use_llm: bool = True,
    llm_call: Optional[LlmHook] = None,
    batch_size: int = MAX_BATCH_SESSIONS,
    config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Ingest natives, compact, then distil uncovered main sessions."""
    proj = _as_project(store, project)
    pid = proj["project_id"]
    max_topics = max(1, int(max_topics or 10))
    cfg = config if config is not None else resolve_llm_config(home)
    llm_ready = bool(use_llm and cfg.get("enabled"))

    stats: Dict[str, Any] = {
        "project_id": pid,
        "project": proj.get("name"),
        "native_cards_ingested": 0,
        "native_topics": 0,
        "sessions_considered": 0,
        "sessions_distilled": 0,
        "sessions_skipped_covered": 0,
        "sessions_skipped_short": 0,
        "sessions_skipped_subagent": 0,
        "topics_active": 0,
        "llm_calls": 0,
        "llm_input_tokens": 0,
        "llm_output_tokens": 0,
        "mode": "llm" if llm_ready else "deterministic",
        "warnings": [],
    }

    # 1. native ingest (zero LLM tokens)
    native = ingest_all_native(store, home=home, project_id=pid)
    cards = native["entries"]
    stats["native_cards_ingested"] = len(cards)

    # Incremental guard: skip native cards already represented in active topics
    existing_before = store.list_topics(pid)
    existing_refs = {
        str(r) for t in existing_before for r in (t.get("source_refs") or []) if str(r).strip()
    }
    existing_slugs = {str(t.get("slug") or "") for t in existing_before}
    if existing_before:
        new_cards = [
            c for c in cards
            if (not c.get("origin_session_id") or c["origin_session_id"] not in existing_refs)
            and c.get("slug") not in existing_slugs
        ]
    else:
        new_cards = cards

    # 2. compaction / 1:1 upsert (for newly discovered native cards only)
    slots_for_native = max(1, max_topics - len(existing_before)) if existing_before else max_topics
    compaction = compact_native_cards(
        new_cards,
        max_topics=slots_for_native,
        use_llm=llm_ready,
        config=cfg,
        llm_call=llm_call,
    ) if new_cards else {"topics": [], "llm_calls": 0, "llm_input_tokens": 0, "llm_output_tokens": 0, "warnings": []}
    for t in compaction["topics"]:
        prev_t = store.find_topic(pid, t["slug"])
        if prev_t:
            merged_refs = list(dict.fromkeys(list(prev_t.get("source_refs") or []) + list(t.get("source_refs") or [])))
            merged_files = list(dict.fromkeys(list(prev_t.get("key_files") or []) + list(t.get("key_files") or [])))[:12]
            prev_b = str(prev_t.get("body_md") or "").strip()
            new_b = str(t.get("body_md") or "").strip()
            body_out = (prev_b + "\n\n---\n\n" + new_b).strip() if (new_b and new_b not in prev_b) else prev_b
            store.upsert_topic(
                project_id=pid,
                slug=t["slug"],
                title=prev_t.get("title") or t["title"],
                one_liner=_merge_one_liner(str(prev_t.get("one_liner") or ""), t["one_liner"]),
                category=prev_t.get("category") or t.get("category") or "topic",
                body_md=body_out,
                superseded_md=prev_t.get("superseded_md") or t.get("superseded_md") or "",
                key_files=merged_files,
                source_refs=merged_refs,
                source_kind=prev_t.get("source_kind") or t.get("source_kind") or "native_zcode",
                priority=int(prev_t.get("priority") or t.get("priority") or 50),
            )
        elif len(store.list_topics(pid)) < max_topics:
            store.upsert_topic(
                project_id=pid,
                slug=t["slug"],
                title=t["title"],
                one_liner=t["one_liner"],
                category=t.get("category") or "topic",
                body_md=t.get("body_md") or "",
                superseded_md=t.get("superseded_md") or "",
                key_files=t.get("key_files") or [],
                source_refs=t.get("source_refs") or [],
                source_kind=t.get("source_kind") or "native_zcode",
                priority=int(t.get("priority") or 50),
            )
        elif existing_before:
            # Merge overflow native card into lowest-priority existing module so zero card detail is lost
            target = existing_before[-1]
            merged_refs = list(dict.fromkeys(list(target.get("source_refs") or []) + list(t.get("source_refs") or [])))
            merged_files = list(dict.fromkeys(list(target.get("key_files") or []) + list(t.get("key_files") or [])))[:12]
            prev_b = str(target.get("body_md") or "").strip()
            new_b = str(t.get("body_md") or "").strip()
            body_out = (prev_b + "\n\n---\n\n" + new_b).strip() if (new_b and new_b not in prev_b) else prev_b
            store.upsert_topic(
                project_id=pid,
                slug=target["slug"],
                title=target["title"],
                one_liner=_merge_one_liner(str(target.get("one_liner") or ""), t["one_liner"]),
                category=target.get("category") or "topic",
                body_md=body_out,
                superseded_md=target.get("superseded_md") or "",
                key_files=merged_files,
                source_refs=merged_refs,
                source_kind=target.get("source_kind") or "native_zcode",
                priority=int(target.get("priority") or 50),
            )
    stats["native_topics"] = len(compaction["topics"])
    stats["llm_calls"] += int(compaction.get("llm_calls") or 0)
    stats["llm_input_tokens"] += int(compaction.get("llm_input_tokens") or 0)
    stats["llm_output_tokens"] += int(compaction.get("llm_output_tokens") or 0)
    stats["warnings"].extend(compaction.get("warnings") or [])

    # 3. coverage: never pay a second time for an ingested native card or any prior topic ref
    covered = set()
    for card in cards:
        origin = str(card.get("origin_session_id") or "").strip()
        if origin:
            covered.add(origin)
    topics = store.list_topics(pid, status=None)
    for t in topics:
        for ref in t.get("source_refs") or []:
            sref = str(ref or "").strip()
            if len(sref) >= 6 and "/" not in sref and "\\" not in sref:
                covered.add(sref)

    # 4. candidate gap sessions (skipping subagents, covered sessions, and observe-excluded eval sessions)
    excluded_eval = set(str(x) for x in (store.observe_config().get("exclude_session_ids") or []))
    sessions = store.list_sessions_for_root(pid, str(proj.get("root") or ""))
    candidates: List[Dict[str, Any]] = []
    for s in sessions:
        sid = str(s.get("session_id") or "")
        if not sid or sid in excluded_eval:
            continue
        if sid.startswith("sess_subagent_"):
            stats["sessions_skipped_subagent"] += 1
            continue
        if sid in covered:
            stats["sessions_skipped_covered"] += 1
            continue
        if len((s.get("outcome") or "").strip()) < 40:
            stats["sessions_skipped_short"] += 1
            continue
        candidates.append(s)
    stats["sessions_considered"] = len(candidates)

    distilled: set = set()
    batching_failed = False
    if candidates and llm_ready:
        active_slugs = {t["slug"] for t in store.list_topics(pid)}
        step = max(1, int(batch_size))
        queue: List[List[Dict[str, Any]]] = [
            candidates[i : i + step] for i in range(0, len(candidates), step)
        ]
        while queue:
            batch = queue.pop(0)
            allowed = {str(s.get("session_id")) for s in batch}
            existing = store.list_topics(pid)
            try:
                data, usage = _call_llm(_gap_prompt(batch, existing, max_topics), cfg, llm_call)
                stats["llm_calls"] += 1
                stats["llm_input_tokens"] += int(usage.get("input_tokens") or 0)
                stats["llm_output_tokens"] += int(usage.get("output_tokens") or 0)
            except Exception as exc:  # noqa: BLE001 - graceful degradation
                # A slow proxy can exceed the 60 s budget on large batches:
                # halve the batch and retry before giving up on the remainder.
                if len(batch) > 4:
                    mid = len(batch) // 2
                    queue.insert(0, batch[mid:])
                    queue.insert(0, batch[:mid])
                    stats["warnings"].append(
                        f"gap batch of {len(batch)} failed ({type(exc).__name__}); split and retry"
                    )
                    continue
                stats["warnings"].append(
                    f"gap batch of {len(batch)} LLM failed "
                    f"({type(exc).__name__}); deterministic fallback"
                )
                batching_failed = True
                break

            distilled.update(
                _apply_gap_items(
                    _coerce_topic_list(data),
                    batch,
                    store=store,
                    pid=pid,
                    max_topics=max_topics,
                    active_slugs=active_slugs,
                    stats=stats,
                )
            )

        # 4b. coverage pass: the per-batch prompt may skip long-tail sessions,
        # so force every remaining main session into an existing module.
        if not batching_failed:
            uncovered = [
                s for s in candidates if str(s.get("session_id")) not in distilled
            ]
            for start in range(0, len(uncovered), 10):
                batch = uncovered[start : start + 10]
                try:
                    data, usage = _call_llm(
                        _gap_prompt(
                            batch, store.list_topics(pid), max_topics, strict_cover=True
                        ),
                        cfg,
                        llm_call,
                    )
                    stats["llm_calls"] += 1
                    stats["llm_input_tokens"] += int(usage.get("input_tokens") or 0)
                    stats["llm_output_tokens"] += int(usage.get("output_tokens") or 0)
                except Exception as exc:  # noqa: BLE001
                    stats["warnings"].append(
                        f"coverage pass failed ({type(exc).__name__}); "
                        f"remaining sessions go to fallback"
                    )
                    batching_failed = True
                    break
                distilled.update(
                    _apply_gap_items(
                        _coerce_topic_list(data),
                        batch,
                        store=store,
                        pid=pid,
                        max_topics=max_topics,
                        active_slugs=active_slugs,
                        stats=stats,
                    )
                )
            still = [s for s in candidates if str(s.get("session_id")) not in distilled]
            if still:
                stats["warnings"].append(
                    f"coverage pass left {len(still)} sessions uncovered"
                )

    # 5. deterministic fallback for whatever the LLM could not cover
    if candidates and (not llm_ready or batching_failed):
        remaining = [s for s in candidates if str(s.get("session_id")) not in distilled]
        if remaining:
            # global cap: native modules + gap modules must stay within max_topics
            used_slugs = {t["slug"] for t in store.list_topics(pid)}
            slots = max_topics - len(used_slugs)
            if slots <= 0:
                stats["warnings"].append(
                    f"topic cap {max_topics} already reached; "
                    f"{len(remaining)} uncovered sessions left to the next run"
                )
                fallback = []
            else:
                fallback = _deterministic_session_topics(
                    remaining, slots, root=str(proj.get("root") or "")
                )
            for t in fallback:
                store.upsert_topic(
                    project_id=pid,
                    slug=t["slug"],
                    title=t["title"],
                    one_liner=t["one_liner"],
                    category=t.get("category") or "topic",
                    body_md=t.get("body_md") or "",
                    key_files=t.get("key_files") or [],
                    source_refs=t.get("source_refs") or [],
                    source_kind="session",
                    priority=int(t.get("priority") or 50),
                )
                distilled.update(str(r) for r in (t.get("source_refs") or []))
        stats["mode"] = "deterministic" if not llm_ready else "llm+fallback"

    stats["sessions_distilled"] = len(distilled)
    stats["topics_active"] = len(store.list_topics(pid))
    return stats
