"""Switch ② — learn candidate memories from finished conversations.

The daemon only ever reads already-summarised ``session_digest`` rows (title +
summary + outcome); raw transcripts are never replayed.  Every eligible session
is distilled **once**: a session already covered by the host's native memory or
by an existing fact/topic card is recorded in ``learned_session`` and skipped
for zero tokens.

Candidates go to ``status='pending'`` by default and stay invisible to every
compiled artifact until a human approves them (or ``approval_mode='auto'``).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .backfill import is_noise_project_path
from .distill import LlmHook, _call_llm, resolve_llm_config
from .native_ingest import ingest_all_native
from .observe import exclusion_reason, exclusion_rules
from .redact import redact
from .store import STATUS_ACTIVE, STATUS_PENDING, Store, age_seconds, iso

LEARN_BATCH_SIZE = 10
LEARN_MAX_SESSIONS = 20
MIN_OUTCOME_CHARS = 40

DEFAULT_SETTINGS: Dict[str, Any] = {
    "learn_from_sessions": True,
    "learn_approval_mode": "review",  # "review" | "auto"
    "learn_idle_minutes": 20,
    "learn_lookback_days": 7,
    "nightly_consolidate": True,
    "consolidate_hour": 2,
    "consolidate_handoff_ttl_days": 14,
    "consolidate_daily_token_budget": 30000,
}

ALLOWED_KINDS = ("decision", "constraint", "preference", "fact", "handoff")


# --- settings ----------------------------------------------------------------


def _as_bool(raw: Any, default: bool) -> bool:
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return default


def _as_int(raw: Any, default: int) -> int:
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


def get_settings(store: Store) -> Dict[str, Any]:
    """Defaults overlaid with persisted ``app_setting`` values (typed)."""
    raw = store.app_settings()
    out: Dict[str, Any] = dict(DEFAULT_SETTINGS)
    for key, default in DEFAULT_SETTINGS.items():
        if key not in raw:
            continue
        value = raw[key]
        if isinstance(default, bool):
            out[key] = _as_bool(value, default)
        elif isinstance(default, int):
            out[key] = _as_int(value, default)
        else:
            out[key] = str(value)
    if out.get("learn_approval_mode") not in ("review", "auto"):
        out["learn_approval_mode"] = "review"
    out["consolidate_hour"] = max(0, min(23, int(out.get("consolidate_hour", 2))))
    out["learn_idle_minutes"] = max(1, int(out.get("learn_idle_minutes", 20)))
    out["learn_lookback_days"] = max(0, int(out.get("learn_lookback_days", 7)))
    out["consolidate_handoff_ttl_days"] = max(1, int(out.get("consolidate_handoff_ttl_days", 14)))
    out["consolidate_daily_token_budget"] = max(0, int(out.get("consolidate_daily_token_budget", 30000)))
    return out


def update_settings(store: Store, **values: Any) -> Dict[str, Any]:
    """Validate and persist a partial settings update."""
    clean: Dict[str, Any] = {}
    for key, value in values.items():
        if key not in DEFAULT_SETTINGS or value is None:
            continue
        if key == "learn_approval_mode":
            v = str(value).strip().lower()
            if v not in ("review", "auto"):
                raise ValueError("learn_approval_mode must be 'review' or 'auto'")
            clean[key] = v
        elif key in ("learn_from_sessions", "nightly_consolidate"):
            clean[key] = _as_bool(value, False)
        elif key in ("learn_idle_minutes", "learn_lookback_days", "consolidate_hour",
                     "consolidate_handoff_ttl_days", "consolidate_daily_token_budget"):
            number = _as_int(value, int(DEFAULT_SETTINGS[key]))
            if key == "consolidate_hour" and not 0 <= number <= 23:
                raise ValueError("consolidate_hour must be in 0..23")
            if key in ("learn_idle_minutes", "consolidate_handoff_ttl_days") and number < 1:
                raise ValueError(f"{key} must be >= 1")
            if key in ("consolidate_daily_token_budget", "learn_lookback_days") and number < 0:
                raise ValueError(f"{key} must be >= 0")
            clean[key] = number
    if clean:
        store.set_app_settings(clean)
    return get_settings(store)


# --- candidate extraction ----------------------------------------------------


def _kind_from_text(text: str) -> str:
    low = (text or "").lower()
    if any(token in low for token in ("禁止", "不要", "必须", "不能", "红线", "constraint", "forbidden")):
        return "constraint"
    if any(token in low for token in ("偏好", "喜欢", "prefer", "风格", "习惯")):
        return "preference"
    if any(token in low for token in ("交接", "下一步", "待办", "handoff", "todo")):
        return "handoff"
    if any(token in low for token in ("决定", "结论", "采用", "使用", "改为", "decision", "decided", "choose")):
        return "decision"
    return "fact"


def _first_conclusion(outcome: str, limit: int = 400) -> str:
    text = (outcome or "").strip()
    if not text:
        return ""
    # Prefer one complete sentence from the first meaningful line.
    for line in text.splitlines():
        line = line.strip().lstrip("#").strip()
        line = line.replace("**", "").strip()
        if line.startswith(("-", "*", "+")):
            line = line[1:].strip()
        if len(line) < 8:
            continue
        parts = line.replace("\r", "\n").split("\n")
        line = parts[0]
        for sep in ("。", "；", "！", "？", ". ", "; "):
            idx = line.find(sep)
            if 12 <= idx <= limit:
                return line[: idx + 1].strip()
        return line[:limit].strip()
    return text[:limit].strip()


_DURABLE_SIGNAL_TOKENS = (
    "决定", "结论", "采用", "禁止", "必须", "红线", "根因", "修复", "端口",
    "交接", "下一步", "改为", "偏好", "定稿", "约定", "decision", "constraint",
    "must", "forbidden", "root cause", "handoff", "prefer",
)


def _has_durable_signal(text: str) -> bool:
    low = (text or "").lower()
    return any(tok in low for tok in _DURABLE_SIGNAL_TOKENS)


def _deterministic_candidates(session: Dict[str, Any], *, require_signal: bool = False) -> List[Dict[str, Any]]:
    """Offline fallback: first key conclusion sentence (zero network tokens)."""
    outcome_raw = str(session.get("outcome") or "")
    if require_signal and not _has_durable_signal(outcome_raw):
        return []
    sentence = _first_conclusion(outcome_raw)
    if len(sentence) < 12:
        return []
    return [
        {
            "kind": _kind_from_text(sentence),
            "content": sentence[:500],
            "confidence": 0.45,
            "evidence": f"启发式提取 · {session.get('agent') or 'agent'}/{session.get('session_id') or ''}",
        }
    ]


def _coerce_candidates(data: Any) -> List[Dict[str, Any]]:
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        items = []
        for key in ("memories", "facts", "candidates", "items", "results", "data"):
            value = data.get(key)
            if isinstance(value, list):
                items = value
                break
    else:
        items = []
    out: List[Dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        content = str(item.get("content") or item.get("text") or "").strip()
        if not content:
            continue
        kind = str(item.get("kind") or "fact").strip().lower()
        if kind not in ALLOWED_KINDS:
            kind = "fact"
        try:
            confidence = float(item.get("confidence", 0.6))
        except (TypeError, ValueError):
            confidence = 0.6
        out.append(
            {
                "kind": kind,
                "content": content[:2000],
                "confidence": max(0.1, min(0.99, confidence)),
                "evidence": str(item.get("evidence") or ""),
                "session": str(item.get("session") or item.get("session_key") or ""),
            }
        )
    return out


def _batch_messages(batch: Sequence[Dict[str, Any]]) -> List[Dict[str, str]]:
    payload = []
    for s in batch:
        payload.append(
            {
                "session": s.get("session_key") or "",
                "agent": s.get("agent") or "",
                "title": str(s.get("clean_title") or "")[:160],
                "summary": str(s.get("summary") or "")[:240],
                "outcome": str(s.get("outcome") or "")[:1200],
            }
        )
    system = (
        "你是 MapleMeM 的记忆整理助手。只输出 JSON 数组，不要解释、不要 Markdown。"
        "从已完结会话中提炼值得跨会话长期保留的候选记忆；普通寒暄、一次性操作过程"
        "或无持久价值的对话返回空数组 []。"
    )
    user = (
        "请提取候选记忆，数组元素格式："
        '{"session":"会话key","kind":"decision|constraint|preference|fact|handoff",'
        '"content":"一句话结论","confidence":0.0-1.0,"evidence":"依据"}。\n'
        "规则：每条 content 必须自包含、可独立阅读；保留关键文件路径、命令、端口与阈值；"
        "不要编造原文没有的结论。\n\n会话列表：\n"
        + json.dumps(payload, ensure_ascii=False)
    )
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


# --- eligibility -------------------------------------------------------------


def _covered_by_existing(store: Store, session: Dict[str, Any], native_ids: set) -> str:
    """Return a non-empty coverage reason for the zero-token skip."""
    sid = str(session.get("session_id") or "")
    key = str(session.get("session_key") or "")
    if key and store.get_learned_session(key):
        return "learned"
    if sid and sid in native_ids:
        return "native"
    if sid:
        row = store._conn.execute(
            "SELECT 1 FROM memory_fact WHERE source_session=? OR source_session LIKE ? LIMIT 1",
            (sid, f"%{sid}%"),
        ).fetchone()
        if row:
            return "fact"
        row = store._conn.execute(
            "SELECT 1 FROM memory_topic WHERE source_refs LIKE ? LIMIT 1",
            (f"%{sid}%",),
        ).fetchone()
        if row:
            return "topic"
    return ""


def _cwd_is_registered(store: Store, cwd: str) -> bool:
    """True when ``cwd`` lives inside a registered project root.

    A pytest ``tmp_path`` project is still a real registered project; only
    unregistered scratch directories count as noise.
    """
    if not cwd:
        return False
    try:
        norm = os.path.normcase(os.path.abspath(cwd))
    except (OSError, ValueError):  # pragma: no cover - defensive
        return False
    for proj in store.list_projects():
        root = str(proj.get("root") or "")
        if not root:
            continue
        try:
            nroot = os.path.normcase(os.path.abspath(root))
        except (OSError, ValueError):  # pragma: no cover
            continue
        if norm == nroot or norm.startswith(nroot + os.sep) or norm.startswith(nroot + "/"):
            return True
    return False


def _skip_reason(
    store: Store,
    session: Dict[str, Any],
    *,
    idle_minutes: int,
    lookback_days: int,
    rules: Dict[str, Any],
) -> str:
    sid = str(session.get("session_id") or "")
    if sid.startswith("sess_subagent_"):
        return "subagent"
    age = age_seconds(session.get("updated_at"))
    if age < idle_minutes * 60:
        return "active"
    if lookback_days > 0 and age > lookback_days * 86400:
        return "too_old"
    cwd = str(session.get("cwd") or "")
    if exclusion_reason(cwd=cwd, session_id=sid, rules=rules):
        return "excluded"
    if cwd and is_noise_project_path(cwd) and not _cwd_is_registered(store, cwd):
        return "noise"
    return ""


# --- main entry --------------------------------------------------------------


def run_learn_pass(
    store: Store,
    *,
    project_id: Optional[str] = None,
    home: Optional[Path] = None,
    use_llm: Optional[bool] = None,
    llm_call: Optional[LlmHook] = None,
    idle_minutes: Optional[int] = None,
    lookback_days: Optional[int] = None,
    approval_mode: Optional[str] = None,
    max_sessions: int = LEARN_MAX_SESSIONS,
) -> Dict[str, Any]:
    """Scan finished sessions and write candidate memories (pending by default)."""
    settings = get_settings(store)
    idle = int(idle_minutes if idle_minutes is not None else settings["learn_idle_minutes"])
    lookback = int(lookback_days if lookback_days is not None else settings["learn_lookback_days"])
    mode = str(approval_mode or settings["learn_approval_mode"]).strip().lower()
    if mode not in ("review", "auto"):
        mode = "review"

    config = resolve_llm_config(home)
    llm_ready = use_llm is not False and (llm_call is not None or bool(config.get("enabled")))

    native = ingest_all_native(store, home=home, project_id=project_id)
    native_ids = {
        str(e.get("origin_session_id") or "").strip()
        for e in native.get("entries") or []
        if str(e.get("origin_session_id") or "").strip()
    }
    rules = exclusion_rules(store)

    skipped: Dict[str, int] = {}
    covered: Dict[str, int] = {}
    eligible: List[Dict[str, Any]] = []
    sessions = store.list_sessions(project_id, limit=5000)
    for session in sessions:
        reason = _skip_reason(store, session, idle_minutes=idle, lookback_days=lookback, rules=rules)
        if reason:
            skipped[reason] = skipped.get(reason, 0) + 1
            continue
        cover = _covered_by_existing(store, session, native_ids)
        if cover:
            covered[cover] = covered.get(cover, 0) + 1
            if cover != "learned" and not store.get_learned_session(session["session_key"]):
                store.mark_learned_session(session["session_key"], session.get("project_id"), "covered")
            continue
        if len(str(session.get("outcome") or "").strip()) < MIN_OUTCOME_CHARS:
            skipped["short"] = skipped.get("short", 0) + 1
            continue
        eligible.append(session)

    eligible = eligible[: max(0, int(max_sessions))]
    stats: Dict[str, Any] = {
        "ok": True,
        "approval_mode": mode,
        "idle_minutes": idle,
        "lookback_days": lookback,
        "sessions_seen": len(sessions),
        "sessions_eligible": len(eligible),
        "sessions_skipped": skipped,
        "sessions_covered": covered,
        "sessions_processed": 0,
        "llm_calls": 0,
        "llm_used": bool(llm_ready),
        "facts_written": 0,
        "fact_ids": [],
        "projects": sorted({str(s.get("project_id") or "") for s in eligible if s.get("project_id")}),
    }

    changed_projects: set = set()
    for start in range(0, len(eligible), LEARN_BATCH_SIZE):
        batch = eligible[start : start + LEARN_BATCH_SIZE]
        candidates: List[Dict[str, Any]] = []
        llm_succeeded = False
        if llm_ready and batch:
            try:
                data, _usage = _call_llm(_batch_messages(batch), config, llm_call)
                stats["llm_calls"] += 1
                candidates = _coerce_candidates(data)
                llm_succeeded = True
            except Exception:
                candidates = []
        if not llm_succeeded:
            # Never override a valid empty [] decision from the LLM; when running
            # without an LLM in background mode, require explicit durable signal.
            require_sig = use_llm is not False
            for session in batch:
                candidates.extend(_deterministic_candidates(session, require_signal=require_sig))

        by_key = {str(s.get("session_key") or ""): s for s in batch}
        for cand in candidates:
            owner = by_key.get(str(cand.get("session") or "")) or batch[0]
            content = redact(str(cand.get("content") or "").strip())
            if not content:
                continue
            fact = store.write_fact(
                content=content,
                project_id=owner.get("project_id"),
                kind=str(cand.get("kind") or "fact"),
                evidence=redact(str(cand.get("evidence") or "")),
                confidence=float(cand.get("confidence") or 0.6),
                source_agent="learn",
                source_session=str(owner.get("session_id") or ""),
                status=STATUS_PENDING if mode == "review" else STATUS_ACTIVE,
            )
            stats["facts_written"] += 1
            stats["fact_ids"].append(fact.get("fact_id"))
            if owner.get("project_id"):
                changed_projects.add(str(owner["project_id"]))

        for session in batch:
            store.mark_learned_session(
                str(session.get("session_key") or ""),
                session.get("project_id"),
                "processed",
            )
            stats["sessions_processed"] += 1

    if mode == "auto":
        from .compiler import compile_project

        for pid in sorted(changed_projects):
            proj = store.get_project(pid)
            if proj:
                try:
                    compile_project(store, proj, force_agents_sync=True)
                except Exception:  # pragma: no cover - never fail extraction over render
                    pass
    return stats
