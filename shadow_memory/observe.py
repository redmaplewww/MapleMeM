"""7-day installation observation: trigger rate, precision, prompt-cache health.

Why this module exists
----------------------
After wiring shadow-memory into an agent, "does it actually help?" has to be
answered with numbers, not vibes.  We therefore cut the timeline in two at the
install moment and compare the same metrics on both sides:

* **baseline** — the ``window_days`` before the cutoff,
* **active**   — the ``window_days`` after the cutoff.

Metrics
-------
* ``trigger_read``   — the session actually touched ``.agents/MEMORY.md``,
  ``decisions.md``, ``LIVE_PULSE.md`` or ``.agents/sessions/`` (tool arguments
  / tool output, or the assistant's own prose).  Text in **user** messages is
  deliberately ignored: ``AGENTS.md`` is injected into every session prompt and
  contains those paths verbatim, which would otherwise pin the trigger rate at
  100% forever.
* ``trigger_write``  — the session used ``.agents/inbox.jsonl`` or ``smem write``.
* ``cited_fact``     — the assistant reply quoted a ``#abc123`` short id.
* ``user_correction``— a later user turn carries a correction signal
  (``记错`` / ``不是这个`` / ``搞混`` / ``已经改了`` / ``别用旧`` / ``用错`` ...);
  only counted when it follows the first read/cite, which makes
  ``proxy_precision`` a cheap stand-in for human review.
* ``cache_hit_rate`` — ``cache_read / (input + cache_read + cache_creation)``
  from the ZCode ``model_usage`` table (Claude / Codex usage blocks are read the
  same way), so a static prefix injection can be checked for regressions.

Everything is standard library only and every source is opened read-only.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .collectors import common
from .store import Store, iso, parse_iso, project_id_for, resolve_home

WINDOW_DAYS_DEFAULT = 7
CONFIG_CUTOFF = "baseline_cutoff_iso"
CONFIG_WINDOW = "window_days"

BASELINE = "baseline"
ACTIVE = "active"
PERIOD_LABELS = {BASELINE: "配置前基线", ACTIVE: "配置后实测"}

# Paths that only exist because shadow-memory was installed.  Matched after
# normalising ``\`` → ``/`` and lower-casing, so Windows and POSIX both hit.
READ_MARKERS = (
    ".agents/memory.md",
    ".agents/decisions.md",
    ".agents/live_pulse.md",
    ".agents/sessions/",
)
WRITE_MARKERS = (".agents/inbox.jsonl",)

WRITE_CMD_RX = re.compile(r"\bsmem\s+write\b", re.IGNORECASE)
SHORT_ID_RX = re.compile(r"#[0-9a-f]{6}\b", re.IGNORECASE)
CORRECTION_RX = re.compile(
    r"记错|不是这个|搞混|已经改了|不是旧的|别用旧|用错|拿错"
)

AUDIT_LABELS = ("correct", "wrong", "na")

# safety valves for pathological transcripts
MAX_PARTS_PER_SESSION = 6000
MAX_PART_CHARS = 8000
MAX_JSONL_FILES = 2000


# --- small helpers -----------------------------------------------------------


def _load_json(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        obj = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return obj if isinstance(obj, dict) else {}


def _int(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _ms_to_iso(value: Any) -> str:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return ""
    if v <= 0:
        return ""
    if v > 1e11:  # milliseconds
        v = v / 1000.0
    return iso(datetime.fromtimestamp(v, tz=timezone.utc))


def _aware(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _pct(num: float, den: float) -> float:
    if not den:
        return 0.0
    return round(100.0 * num / den, 1)


def _truncate(text: str) -> str:
    if len(text) <= MAX_PART_CHARS:
        return text
    # keep both ends: a path can be at either extreme of a long tool payload
    half = MAX_PART_CHARS // 2
    return text[:half] + "\n…\n" + text[-half:]


class _Probe:
    """Accumulate trigger signals per session without retaining the transcript.

    Only one small integer per conversation row is stored, which keeps memory
    flat even for 100k-row sessions while still preserving ordering for the
    "correction came after the trigger" rule.
    """

    __slots__ = ("flags", "read_files")

    READ = 1
    WRITE = 2
    CITE = 4
    CORRECT = 8

    def __init__(self) -> None:
        self.flags: List[int] = []
        self.read_files: List[str] = []

    # -- ingestion ----------------------------------------------------------

    def tool(self, text: str) -> None:
        self.flags.append(self._scan(text, allow_cite=False))

    def thought(self, text: str) -> None:
        # reasoning can reveal a read, but never counts as a citation
        self.flags.append(self._scan(text, allow_cite=False))

    def assistant(self, text: str) -> None:
        self.flags.append(self._scan(text, allow_cite=True))

    def user(self, text: str, *, synthetic: bool = False) -> None:
        if synthetic or not text:
            self.flags.append(0)
            return
        self.flags.append(self.CORRECT if CORRECTION_RX.search(text) else 0)

    def _scan(self, text: str, *, allow_cite: bool) -> int:
        if not text:
            return 0
        text = _truncate(text)
        low = text.replace("\\", "/").lower()
        bit = 0
        for marker in READ_MARKERS:
            if marker in low:
                bit |= self.READ
                if marker not in self.read_files:
                    self.read_files.append(marker)
        if any(m in low for m in WRITE_MARKERS) or WRITE_CMD_RX.search(text):
            bit |= self.WRITE
        if allow_cite and SHORT_ID_RX.search(text):
            bit |= self.CITE
        return bit

    # -- result -------------------------------------------------------------

    def result(self) -> Dict[str, Any]:
        first_trigger = next(
            (i for i, f in enumerate(self.flags) if f & (self.READ | self.CITE)), None
        )
        correction = False
        if first_trigger is not None:
            correction = any(f & self.CORRECT for f in self.flags[first_trigger + 1 :])
        return {
            "triggered_read": any(f & self.READ for f in self.flags),
            "read_files": list(self.read_files),
            "triggered_write": any(f & self.WRITE for f in self.flags),
            "cited_fact": any(f & self.CITE for f in self.flags),
            "user_correction": correction,
        }


class _CacheMeter:
    """Sums prompt-cache accounting; ``-1`` means "no billing data"."""

    __slots__ = ("input", "read", "create")

    def __init__(self) -> None:
        self.input = 0
        self.read = 0
        self.create = 0

    def add(self, *, input_tokens: Any = 0, cache_read: Any = 0, cache_create: Any = 0) -> None:
        self.input += _int(input_tokens)
        self.read += _int(cache_read)
        self.create += _int(cache_create)

    def rate(self) -> float:
        denom = self.input + self.read + self.create
        if denom <= 0:
            return -1.0
        return round(100.0 * self.read / denom, 2)


# --- experiment lifecycle ----------------------------------------------------


def init_experiment(
    store: Store,
    *,
    cutoff_iso: str = "",
    window_days: int = WINDOW_DAYS_DEFAULT,
    reset: bool = False,
) -> Dict[str, Any]:
    """Lock the install moment as the baseline/active boundary.

    An existing boundary is preserved unless ``reset=True`` — re-running
    ``smem observe start`` on a live experiment must not silently throw away
    the baseline it already captured.
    """
    cfg = store.observe_config()
    existing = cfg.get(CONFIG_CUTOFF) or ""
    created = False

    wd = max(1, min(365, int(window_days or WINDOW_DAYS_DEFAULT)))
    cutoff = existing
    if reset or not existing:
        cutoff = cutoff_iso or iso()
        created = True
    values: Dict[str, Any] = {CONFIG_CUTOFF: cutoff}
    if created or reset:
        values[CONFIG_WINDOW] = wd
    cfg = store.observe_set_config(**values)
    return {
        "baseline_cutoff_iso": cfg.get(CONFIG_CUTOFF) or cutoff,
        "window_days": int(cfg.get(CONFIG_WINDOW) or wd),
        "created": created,
        "reset": bool(reset),
        "config": cfg,
    }


def _experiment(store: Store, window_days: Optional[int]) -> Tuple[str, datetime, int]:
    cfg = store.observe_config()
    cutoff_iso = cfg.get(CONFIG_CUTOFF) or ""
    cutoff = _aware(parse_iso(cutoff_iso))
    if cutoff is None:
        info = init_experiment(store, window_days=window_days or WINDOW_DAYS_DEFAULT)
        cutoff_iso = info["baseline_cutoff_iso"]
        cutoff = _aware(parse_iso(cutoff_iso))
    if cutoff is None:  # pragma: no cover - iso() always parses
        cutoff = datetime.now(timezone.utc)
        cutoff_iso = iso(cutoff)
    wd = int(window_days or cfg.get(CONFIG_WINDOW) or WINDOW_DAYS_DEFAULT)
    wd = max(1, min(365, wd))
    return cutoff_iso, cutoff, wd


def _build_event(
    *,
    agent: str,
    session_id: str,
    cwd: str,
    started_at: str,
    cutoff: datetime,
    window_days: int,
    probe: _Probe,
    cache: _CacheMeter,
) -> Optional[Dict[str, Any]]:
    start = _aware(parse_iso(started_at))
    if start is None:
        return None
    if start < cutoff - timedelta(days=window_days):
        return None
    if start > cutoff + timedelta(days=window_days):
        return None
    period = BASELINE if start < cutoff else ACTIVE
    signals = probe.result()
    return {
        "event_key": f"{agent}:{session_id}",
        "agent": agent,
        "session_id": session_id,
        "project_id": project_id_for(cwd) if cwd and os.path.isdir(cwd) else "",
        "cwd": cwd or "",
        "period": period,
        "started_at": started_at,
        "day": started_at[:10],
        **signals,
        "cache_hit_rate": cache.rate(),
    }


# --- ZCode (SQLite) ----------------------------------------------------------


def _connect_ro(path: Path) -> Optional[sqlite3.Connection]:
    try:
        conn = sqlite3.connect(
            "file:" + path.as_posix() + "?mode=ro&immutable=0",
            uri=True,
            timeout=5.0,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        return conn
    except sqlite3.Error:  # pragma: no cover - defensive
        return None


def _zcode_transcript(conn: sqlite3.Connection, session_id: str, probe: _Probe) -> None:
    rows = conn.execute(
        "SELECT m.data AS mdata, p.data AS pdata "
        "FROM message m LEFT JOIN part p ON p.message_id = m.id "
        "WHERE m.session_id = ? ORDER BY m.sequence, p.sequence LIMIT ?",
        (session_id, MAX_PARTS_PER_SESSION),
    ).fetchall()
    for row in rows:
        meta = _load_json(row["mdata"])
        role = str(meta.get("role") or "")
        synthetic = (meta.get("metadata") or {}).get("visibility") == "model-only"
        part = _load_json(row["pdata"]) if row["pdata"] else {}
        if not part:
            continue
        ptype = part.get("type")
        if ptype == "tool":
            probe.tool(
                json.dumps(part.get("state") or part, ensure_ascii=False)
            )
        elif ptype in ("text", "input_text", "output_text"):
            text = part.get("text") or ""
            if role == "assistant":
                if part.get("synthetic"):
                    probe.thought(text)
                else:
                    probe.assistant(text)
            elif role == "user":
                probe.user(text, synthetic=synthetic or bool(part.get("synthetic")))
        elif ptype in ("reasoning", "reasoning_text", "summary"):
            probe.thought(part.get("text") or "")


def _zcode_cache(conn: sqlite3.Connection, session_id: str, meter: _CacheMeter) -> None:
    row = conn.execute(
        "SELECT COALESCE(SUM(input_tokens),0) AS a, "
        "       COALESCE(SUM(cache_read_input_tokens),0) AS b, "
        "       COALESCE(SUM(cache_creation_input_tokens),0) AS c "
        "FROM model_usage WHERE session_id=?",
        (session_id,),
    ).fetchone()
    if row is not None:
        meter.add(input_tokens=row[0], cache_read=row[1], cache_create=row[2])


def _scan_zcode(
    base: Path,
    cutoff: datetime,
    window_days: int,
    errors: List[str],
    *,
    db_path: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    db = Path(db_path) if db_path else base / ".zcode" / "cli" / "db" / "db.sqlite"
    if not db.exists():
        return []
    conn = _connect_ro(db)
    if conn is None:
        errors.append(f"zcode: cannot open {db} read-only")
        return []

    out: List[Dict[str, Any]] = []
    lo_ms = int((cutoff - timedelta(days=window_days)).timestamp() * 1000)
    hi_ms = int((cutoff + timedelta(days=window_days)).timestamp() * 1000)
    try:
        sessions = conn.execute(
            "SELECT id, title, directory, time_created, time_updated FROM session "
            "WHERE time_created >= ? AND time_created <= ? ORDER BY time_created",
            (lo_ms, hi_ms),
        ).fetchall()
    except sqlite3.Error as exc:
        errors.append(f"zcode session: {exc}")
        conn.close()
        return []

    try:
        for s in sessions:
            sid = s["id"]
            started_at = _ms_to_iso(s["time_created"])
            if not started_at:
                continue
            cwd = (s["directory"] or "") if "directory" in s.keys() else ""
            probe, cache = _Probe(), _CacheMeter()
            try:
                _zcode_transcript(conn, sid, probe)
            except sqlite3.Error as exc:  # pragma: no cover - defensive
                errors.append(f"zcode part {sid}: {exc}")
            try:
                _zcode_cache(conn, sid, cache)
            except sqlite3.Error:
                pass
            event = _build_event(
                agent="zcode",
                session_id=sid,
                cwd=cwd,
                started_at=started_at,
                cutoff=cutoff,
                window_days=window_days,
                probe=probe,
                cache=cache,
            )
            if event:
                out.append(event)
    finally:
        conn.close()
    return out


# --- Claude Code (JSONL) -----------------------------------------------------


def _claude_blocks(content: Any) -> Iterable[Tuple[str, str]]:
    if isinstance(content, str):
        yield ("text", content)
        return
    if not isinstance(content, list):
        return
    for item in content:
        if isinstance(item, str):
            yield ("text", item)
            continue
        if not isinstance(item, dict):
            continue
        itype = item.get("type")
        if itype == "text":
            yield ("text", str(item.get("text") or ""))
        elif itype == "tool_use":
            yield (
                "tool",
                json.dumps(
                    {"name": item.get("name"), "input": item.get("input")},
                    ensure_ascii=False,
                ),
            )
        elif itype == "tool_result":
            payload = item.get("content")
            if isinstance(payload, str):
                yield ("tool", payload)
            elif payload is not None:
                yield ("tool", json.dumps(payload, ensure_ascii=False))


def _jsonl_paths(root: Path) -> List[Path]:
    files: List[Path] = []
    if not root.exists():
        return files
    for dirpath, _dirs, names in os.walk(root):
        for name in names:
            if name.endswith(".jsonl"):
                files.append(Path(dirpath) / name)
    files.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)
    return files[:MAX_JSONL_FILES]


def _skip_by_mtime(path: Path, cutoff: datetime, window_days: int) -> bool:
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return True
    # a transcript cannot start after it was last written; allow a day of slack
    lo = (cutoff - timedelta(days=window_days)).timestamp() - 86400
    hi = (cutoff + timedelta(days=window_days)).timestamp() + 86400
    return mtime < lo or mtime > hi


def _scan_claude(
    base: Path,
    cutoff: datetime,
    window_days: int,
    errors: List[str],
) -> List[Dict[str, Any]]:
    root = base / ".claude" / "projects"
    out: List[Dict[str, Any]] = []
    for path in _jsonl_paths(root):
        if _skip_by_mtime(path, cutoff, window_days):
            continue
        try:
            entries = list(common.iter_jsonl(path))
        except OSError:  # pragma: no cover - defensive
            continue
        if not entries:
            continue
        sid, cwd, started = path.stem, "", ""
        probe, cache = _Probe(), _CacheMeter()
        for obj in entries:
            sid = str(obj.get("sessionId") or sid)
            cwd = str(obj.get("cwd") or cwd)
            ts = obj.get("timestamp")
            if ts and not started:
                started = str(ts)
            otype = obj.get("type")
            if otype not in ("user", "assistant"):
                continue
            msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
            usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
            if usage:
                cache.add(
                    input_tokens=usage.get("input_tokens"),
                    cache_read=usage.get("cache_read_input_tokens"),
                    cache_create=usage.get("cache_creation_input_tokens"),
                )
            for kind, payload in _claude_blocks(msg.get("content")):
                if kind == "tool":
                    probe.tool(payload)
                elif otype == "assistant":
                    probe.assistant(payload)
                else:
                    probe.user(payload)
        if not started:
            try:
                started = iso(datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc))
            except OSError:  # pragma: no cover - defensive
                continue
        event = _build_event(
            agent="claude-code",
            session_id=sid,
            cwd=cwd,
            started_at=started,
            cutoff=cutoff,
            window_days=window_days,
            probe=probe,
            cache=cache,
        )
        if event:
            out.append(event)
    return out


# --- Codex (JSONL) -----------------------------------------------------------


def _flatten_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    chunks: List[str] = []
    for item in content:
        if isinstance(item, str):
            chunks.append(item)
        elif isinstance(item, dict):
            text = item.get("text")
            if isinstance(text, str):
                chunks.append(text)
    return "\n".join(chunks)


def _scan_codex(
    base: Path,
    cutoff: datetime,
    window_days: int,
    errors: List[str],
) -> List[Dict[str, Any]]:
    root = base / ".codex" / "sessions"
    out: List[Dict[str, Any]] = []
    for path in _jsonl_paths(root):
        if _skip_by_mtime(path, cutoff, window_days):
            continue
        try:
            entries = list(common.iter_jsonl(path))
        except OSError:  # pragma: no cover - defensive
            continue
        if not entries:
            continue
        sid, cwd, started = path.stem, "", ""
        probe, cache = _Probe(), _CacheMeter()
        last_usage: Dict[str, Any] = {}
        for obj in entries:
            otype = obj.get("type")
            payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
            ts = obj.get("timestamp")
            if ts and not started:
                started = str(ts)
            if otype == "session_meta":
                sid = str(payload.get("id") or sid)
                cwd = str(payload.get("cwd") or cwd)
            elif otype == "response_item":
                ptype = payload.get("type")
                if ptype == "message":
                    text = _flatten_content(payload.get("content"))
                    if payload.get("role") == "assistant":
                        probe.assistant(text)
                    else:
                        probe.user(text)
                elif ptype in (
                    "function_call",
                    "function_call_output",
                    "local_shell_call",
                    "custom_tool_call",
                    "custom_tool_call_output",
                ):
                    probe.tool(json.dumps(payload, ensure_ascii=False))
            elif otype == "event_msg":
                etype = payload.get("type")
                if etype == "user_message":
                    probe.user(str(payload.get("message") or ""))
                elif etype == "agent_message":
                    probe.assistant(str(payload.get("message") or ""))
                elif etype == "token_count":
                    info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
                    usage = info.get("total_token_usage")
                    if isinstance(usage, dict):
                        last_usage = usage  # cumulative: last wins
        if last_usage:
            cache.add(
                input_tokens=last_usage.get("input_tokens"),
                cache_read=last_usage.get("cached_input_tokens"),
            )
        if not started:
            try:
                started = iso(datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc))
            except OSError:  # pragma: no cover - defensive
                continue
        event = _build_event(
            agent="codex",
            session_id=sid,
            cwd=cwd,
            started_at=started,
            cutoff=cutoff,
            window_days=window_days,
            probe=probe,
            cache=cache,
        )
        if event:
            out.append(event)
    return out


# --- public API --------------------------------------------------------------


def scan_sessions(
    store: Store,
    *,
    home: Optional[Path] = None,
    window_days: Optional[int] = None,
    zcode_db: Optional[Path] = None,
) -> Dict[str, Any]:
    """Scan local agent transcripts around the cutoff and upsert ``observe_event``.

    ``home`` is the *user home* that holds ``.zcode`` / ``.claude`` / ``.codex``;
    it exists so tests never touch the real machine.
    """
    base = Path(home) if home else Path.home()
    cutoff_iso, cutoff, wd = _experiment(store, window_days)
    errors: List[str] = []

    events: List[Dict[str, Any]] = []
    events += _scan_zcode(base, cutoff, wd, errors, db_path=zcode_db)
    events += _scan_claude(base, cutoff, wd, errors)
    events += _scan_codex(base, cutoff, wd, errors)

    scanned_at = iso()
    for event in events:
        store.observe_upsert_event(dict(event, scanned_at=scanned_at))

    by_agent: Dict[str, int] = {}
    for event in events:
        by_agent[event["agent"]] = by_agent.get(event["agent"], 0) + 1

    baseline = sum(1 for e in events if e["period"] == BASELINE)
    return {
        "ok": True,
        "scanned_at": scanned_at,
        "baseline_cutoff_iso": cutoff_iso,
        "window_days": wd,
        "range": {
            "from": iso(cutoff - timedelta(days=wd)),
            "to": iso(cutoff + timedelta(days=wd)),
        },
        "events": {
            "total": len(events),
            "baseline": baseline,
            "active": len(events) - baseline,
        },
        "by_agent": by_agent,
        "errors": errors,
    }


def _metrics(events: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    total = len(events)
    triggered = sum(1 for e in events if e.get("triggered_read"))
    writes = sum(1 for e in events if e.get("triggered_write"))
    corrected = sum(
        1 for e in events if e.get("triggered_read") and e.get("user_correction")
    )
    correct = sum(1 for e in events if e.get("audit_label") == "correct")
    wrong = sum(1 for e in events if e.get("audit_label") == "wrong")
    caches = [
        float(e["cache_hit_rate"])
        for e in events
        if e.get("cache_hit_rate") is not None and float(e["cache_hit_rate"]) >= 0
    ]
    return {
        "sessions": total,
        "triggered_read": triggered,
        "triggered_write": writes,
        "cited_fact": sum(1 for e in events if e.get("cited_fact")),
        "user_correction": sum(1 for e in events if e.get("user_correction")),
        "trigger_read_rate": _pct(triggered, total),
        "trigger_write_rate": _pct(writes, total),
        "proxy_precision": _pct(triggered - corrected, triggered),
        "triggered_unflagged": triggered - corrected,
        "audited_count": correct + wrong,
        "audited_correct": correct,
        "audited_wrong": wrong,
        "audited_precision": _pct(correct, correct + wrong),
        "avg_cache_hit_rate": round(sum(caches) / len(caches), 2) if caches else -1.0,
    }


def _daily(events: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    buckets: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for e in events:
        buckets.setdefault((e.get("day") or "", e.get("period") or ""), []).append(e)
    out: List[Dict[str, Any]] = []
    for (day, period), group in sorted(buckets.items()):
        m = _metrics(group)
        out.append(
            {
                "date": day,
                "period": period,
                "sessions": m["sessions"],
                "trigger_read_rate": m["trigger_read_rate"],
                "trigger_write_rate": m["trigger_write_rate"],
                "proxy_precision": m["proxy_precision"],
                "avg_cache_hit_rate": m["avg_cache_hit_rate"],
            }
        )
    return out


def build_report(store: Store, *, pending_limit: int = 10) -> Dict[str, Any]:
    """Aggregate the ledger into baseline/active metrics + daily trend."""
    cfg = store.observe_config()
    cutoff_iso = cfg.get(CONFIG_CUTOFF) or ""
    wd = int(cfg.get(CONFIG_WINDOW) or WINDOW_DAYS_DEFAULT)
    events = store.observe_events(limit=1_000_000)

    baseline_events = [e for e in events if e.get("period") == BASELINE]
    active_events = [e for e in events if e.get("period") == ACTIVE]
    baseline = _metrics(baseline_events)
    active = _metrics(active_events)

    deltas: Dict[str, Any] = {}
    for key in ("trigger_read_rate", "trigger_write_rate", "proxy_precision", "avg_cache_hit_rate"):
        b, a = baseline[key], active[key]
        if key == "avg_cache_hit_rate" and (b < 0 or a < 0):
            deltas[key] = None
        else:
            deltas[key] = round(a - b, 1)
    deltas["sessions"] = active["sessions"] - baseline["sessions"]

    pending = [
        {
            "event_key": e["event_key"],
            "agent": e["agent"],
            "session_id": e["session_id"],
            "period": e["period"],
            "day": e["day"],
            "started_at": e["started_at"],
            "cited_fact": int(e.get("cited_fact") or 0),
            "user_correction": int(e.get("user_correction") or 0),
            "read_files": e.get("read_files") or [],
        }
        for e in sorted(
            (
                e
                for e in events
                if e.get("triggered_read") and not e.get("audit_label")
            ),
            key=lambda e: e.get("started_at") or "",
            reverse=True,
        )[: max(0, int(pending_limit))]
    ]

    by_agent: Dict[str, Dict[str, int]] = {}
    for e in events:
        slot = by_agent.setdefault(e.get("agent") or "?", {BASELINE: 0, ACTIVE: 0})
        slot[e.get("period")] = slot.get(e.get("period"), 0) + 1

    return {
        "generated_at": iso(),
        "baseline_cutoff_iso": cutoff_iso,
        "window_days": wd,
        "period_labels": dict(PERIOD_LABELS),
        "baseline": baseline,
        "active": active,
        "delta": deltas,
        "daily": _daily(events),
        "pending_audit": pending,
        "by_agent": by_agent,
        "reports_dir": str(resolve_home() / "reports"),
    }


def _fmt(value: Any, *, pct: bool = True) -> str:
    if value is None:
        return "—"
    if pct:
        v = float(value)
        return "—" if v < 0 else f"{v:.1f}%"
    return str(int(value))


def _fmt_delta(value: Any, *, pct: bool = True) -> str:
    if value is None:
        return "—"
    v = float(value)
    sign = "+" if v > 0 else ""
    if pct:
        return f"{sign}{v:.1f}pp"
    return f"{sign}{int(v)}"


def render_markdown_report(report: Dict[str, Any]) -> str:
    """Render the comparison table + daily trend as a Markdown daily report."""
    b = report.get("baseline") or {}
    a = report.get("active") or {}
    d = report.get("delta") or {}
    wd = report.get("window_days") or WINDOW_DAYS_DEFAULT

    lines: List[str] = [
        "# shadow-memory · 7 天触发率与准确率观测报告",
        "",
        f"- 生成时间：`{report.get('generated_at') or ''}`",
        f"- 配置分界线：`{report.get('baseline_cutoff_iso') or '未设置'}`",
        f"- 观测窗口：配置前 {wd} 天 vs 配置后 {wd} 天",
        "",
        "## 核心指标对比",
        "",
        "| 指标 | 配置前基线 | 配置后实测 | 变化 |",
        "| --- | ---: | ---: | ---: |",
        f"| 会话数 | {_fmt(b.get('sessions'), pct=False)} | "
        f"{_fmt(a.get('sessions'), pct=False)} | {_fmt_delta(d.get('sessions'), pct=False)} |",
        f"| 触发读记忆率 | {_fmt(b.get('trigger_read_rate'))} | "
        f"{_fmt(a.get('trigger_read_rate'))} | {_fmt_delta(d.get('trigger_read_rate'))} |",
        f"| 触发写记忆率 | {_fmt(b.get('trigger_write_rate'))} | "
        f"{_fmt(a.get('trigger_write_rate'))} | {_fmt_delta(d.get('trigger_write_rate'))} |",
        f"| 代理准确率（引用短ID/无纠偏） | {_fmt(b.get('proxy_precision'))} | "
        f"{_fmt(a.get('proxy_precision'))} | {_fmt_delta(d.get('proxy_precision'))} |",
        f"| 人工核验准确率 | {_fmt(b.get('audited_precision'))} "
        f"({b.get('audited_count', 0)} 条) | {_fmt(a.get('audited_precision'))} "
        f"({a.get('audited_count', 0)} 条) | — |",
        f"| 平均 Prompt Cache 命中率 | {_fmt(b.get('avg_cache_hit_rate'))} | "
        f"{_fmt(a.get('avg_cache_hit_rate'))} | {_fmt_delta(d.get('avg_cache_hit_rate'))} |",
        "",
        "## 每日趋势",
        "",
        "| 日期 | 阶段 | 会话 | 触发读 | 触发写 | 代理准确率 | 缓存命中 |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in report.get("daily") or []:
        lines.append(
            "| {date} | {period} | {sessions} | {read} | {write} | {prec} | {cache} |".format(
                date=row.get("date") or "",
                period="配置前" if row.get("period") == BASELINE else "配置后",
                sessions=row.get("sessions") or 0,
                read=_fmt(row.get("trigger_read_rate")),
                write=_fmt(row.get("trigger_write_rate")),
                prec=_fmt(row.get("proxy_precision")),
                cache=_fmt(row.get("avg_cache_hit_rate")),
            )
        )
    if not report.get("daily"):
        lines.append("| — | — | 0 | — | — | — | — |")

    lines += ["", "## 待人工抽样复核（最近 10 条触发会话）", ""]
    pending = report.get("pending_audit") or []
    if not pending:
        lines.append("_暂无待复核会话。_")
    for p in pending:
        flags = []
        if p.get("cited_fact"):
            flags.append("引用短ID")
        flags.append("有纠偏信号" if p.get("user_correction") else "无纠偏")
        lines.append(
            f"- [ ] `{p.get('agent')}:{p.get('session_id')}` · {p.get('day')} · "
            f"{' / '.join(flags)} · `smem observe audit {str(p.get('session_id'))[:8]} "
            f"--label correct|wrong`"
        )

    lines += [
        "",
        "## 口径说明",
        "",
        "- 触发读：工具参数/输出或助手正文出现 `.agents/MEMORY.md`、`decisions.md`、"
        "`LIVE_PULSE.md`、`.agents/sessions/`；用户输入的提示词不计（`AGENTS.md` 每次都会注入，"
        "计入会把触发率钉死在 100%）。",
        "- 触发写：出现 `.agents/inbox.jsonl` 或 `smem write`。",
        "- 代理准确率：触发会话中「未被用户纠偏」的占比；纠偏词表："
        "记错 / 不是这个 / 搞混 / 已经改了 / 不是旧的 / 别用旧 / 用错 / 拿错。",
        "- 人工核验准确率：仅统计已打标（correct / wrong）的会话，`na` 不计入分母。",
        "- 缓存命中率：`cache_read / (input + cache_read + cache_creation)`，"
        "无账单数据时记 `—`。",
        "",
    ]
    return "\n".join(lines)


def export_report(report: Dict[str, Any], *, home: Optional[Path] = None) -> str:
    """Write the Markdown daily report to ``<home>/reports/observe-YYYY-MM-DD.md``."""
    base = Path(home) if home else resolve_home()
    out_dir = base / "reports"
    out_dir.mkdir(parents=True, exist_ok=True)
    day = (report.get("generated_at") or iso())[:10]
    path = out_dir / f"observe-{day}.md"
    path.write_text(render_markdown_report(report), encoding="utf-8")
    return str(path)


def audit_event(
    store: Store,
    session_id: str,
    label: str,
    note: str = "",
) -> Dict[str, Any]:
    """Label one observed session (``correct`` / ``wrong`` / ``na``).

    ``session_id`` may be a full id, an ``agent:session`` event key, or an
    8-character prefix as printed by the CLI / web UI.
    """
    lab = str(label or "").strip().lower()
    if lab not in AUDIT_LABELS:
        raise ValueError(f"label must be one of: {', '.join(AUDIT_LABELS)}")
    matches = store.observe_find_events(session_id)
    if not matches:
        raise KeyError(f"no observe event matches {session_id!r}")
    sessions = {m["session_id"] for m in matches}
    if len(sessions) > 1:
        raise KeyError(
            f"ambiguous session prefix {session_id!r} ({len(sessions)} sessions match)"
        )
    updated = 0
    for m in matches:
        updated += store.observe_set_audit(m["event_key"], lab, note)
    first = matches[0]
    return {
        "ok": True,
        "event_key": first["event_key"],
        "agent": first["agent"],
        "session_id": first["session_id"],
        "label": lab,
        "note": str(note or ""),
        "updated": updated,
    }
