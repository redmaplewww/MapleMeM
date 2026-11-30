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
* ``cited_fact``     — *after* reading a shadow file the session quoted a fact
  that already existed at that moment: its short id (6 hex), full id, or a
  verbatim ≥12-character fragment of an active fact.  Strict on purpose — a
  pre-install session cannot cite a fact created after it, and a bare
  ``#abc123`` that matches no fact is not a citation.
* ``user_correction``— a later user turn carries a correction signal
  (``记错`` / ``不是这个`` / ``搞混`` / ``已经改了`` / ``别用旧`` / ``用错`` ...);
  only counted when it follows the first read/cite.  ``no_correction_rate`` is
  named for what it measures (no correction wording), not accuracy.
* ``cache_hit_rate`` — ``cache_read / (input + cache_read + cache_creation)``
  from the ZCode ``model_usage`` table (Claude / Codex usage blocks are read the
  same way), so a static prefix injection can be checked for regressions.

Attribution
-----------
Reads/writes are bucketed by **when they happened** (``read_at`` / ``write_at``),
not by when the session started, so a long conversation that crosses midnight or
crosses the install boundary is not credited to the wrong day/period.  A session
that started before the cutoff but touched memory afterwards is reported as
``carry_over``: its session count stays in the baseline, its trigger moves to
the active period.

Exclusions
----------
Test/development sessions (cwd under a system temp dir, or a path component
containing ``eval`` / ``smoke`` / ``blind``) inflate the trigger rate badly.
They are **never deleted**: rows get ``excluded=1`` plus a reason and are hidden
from the default report.  ``smem observe run --include-excluded`` shows the raw
view.

Everything is standard library only and every source is opened read-only.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .collectors import common
from .store import Store, iso, parse_iso, project_id_for, resolve_home

WINDOW_DAYS_DEFAULT = 7
CONFIG_CUTOFF = "baseline_cutoff_iso"
CONFIG_WINDOW = "window_days"
CONFIG_EXCLUDE_SESSIONS = "exclude_session_ids"
CONFIG_EXCLUDE_CWD_PREFIXES = "exclude_cwd_prefixes"
CONFIG_EXCLUDE_CWD_KEYWORDS = "exclude_cwd_keywords"
CONFIG_EXCLUDE_TEMP_DIRS = "exclude_temp_dirs"

DEFAULT_EXCLUDE_KEYWORDS = ("eval", "smoke", "blind")
CITE_FRAGMENT_MIN_CHARS = 12

BASELINE = "baseline"
ACTIVE = "active"
PERIOD_LABELS = {BASELINE: "配置前基线", ACTIVE: "配置后实测"}

# Paths that only exist because shadow-memory was installed.  Matched after
# normalising ``\`` → ``/`` and lower-casing, so Windows and POSIX both hit.
READ_MARKERS = (
    ".agents/map.md",
    ".agents/topics/",
    ".agents/memory.md",
    ".agents/decisions.md",
    ".agents/live_pulse.md",
    ".agents/sessions/",
)
INJECTION_MARKERS = (
    "<!-- shadow-memory-index:start -->",
    "<!-- shadow-memory:start -->",
    "### 全局地图与红线",
    "### 本项目摘要",
)
WRITE_MARKERS = (".agents/inbox.jsonl",)

WRITE_CMD_RX = re.compile(r"\bsmem\s+write\b", re.IGNORECASE)
SHORT_ID_RX = re.compile(r"#[0-9a-f]{6}\b", re.IGNORECASE)
FULL_ID_RX = re.compile(r"(?<![0-9a-z])[0-9a-f]{16}(?![0-9a-z])", re.IGNORECASE)
CORRECTION_RX = re.compile(
    r"记错|不是这个|搞混|已经改了|不是旧的|别用旧|用错|拿错"
)

AUDIT_LABELS = ("correct", "wrong", "na")

# safety valves for pathological transcripts
MAX_PARTS_PER_SESSION = 6000
MAX_PART_CHARS = 8000
MAX_JSONL_FILES = 2000
MAX_CITE_FACT_CHARS = 4000
MAX_CITE_FACTS = 20000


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


# --- exclusions --------------------------------------------------------------
#
# Rows are never deleted; they are tagged ``excluded=1`` with a reason.  The
# registry lives in ``observe_config`` so a rule survives a process restart and
# a re-scan recomputes the same verdict for every stored row.


def _json_list(raw: Any) -> List[str]:
    if isinstance(raw, list):
        return [str(x) for x in raw if str(x)]
    if not raw:
        return []
    try:
        obj = json.loads(raw)
    except (ValueError, TypeError):
        return []
    return [str(x) for x in obj if str(x)] if isinstance(obj, list) else []


def _norm_path(value: Optional[str]) -> str:
    if not value:
        return ""
    try:
        return os.path.normcase(os.path.abspath(str(value)))
    except (TypeError, ValueError):  # pragma: no cover - defensive
        return os.path.normcase(str(value))


def _temp_dirs() -> Set[str]:
    dirs: Set[str] = set()
    for cand in (
        tempfile.gettempdir(),
        "/tmp",
        "/var/tmp",
        os.environ.get("TMPDIR"),
        os.environ.get("TEMP"),
        os.environ.get("TMP"),
    ):
        if not cand:
            continue
        try:
            dirs.add(os.path.normcase(os.path.realpath(cand)))
        except OSError:  # pragma: no cover - defensive
            dirs.add(os.path.normcase(os.path.abspath(cand)))
    return dirs


def exclusion_rules(store: Store) -> Dict[str, Any]:
    """Current exclusion configuration (defaults applied)."""
    cfg = store.observe_config()
    raw_keywords = cfg.get(CONFIG_EXCLUDE_CWD_KEYWORDS)
    return {
        "session_ids": _json_list(cfg.get(CONFIG_EXCLUDE_SESSIONS)),
        "cwd_prefixes": _json_list(cfg.get(CONFIG_EXCLUDE_CWD_PREFIXES)),
        "cwd_keywords": (
            list(DEFAULT_EXCLUDE_KEYWORDS)
            if raw_keywords is None
            else _json_list(raw_keywords)
        ),
        "temp_dirs": str(cfg.get(CONFIG_EXCLUDE_TEMP_DIRS, "1")).strip().lower()
        not in ("0", "false", "no", "off"),
    }


def exclusion_reason(
    *,
    cwd: Optional[str],
    session_id: Optional[str] = None,
    rules: Optional[Dict[str, Any]] = None,
) -> str:
    """Return ``""`` when counted, otherwise a short machine-readable reason."""
    rules = rules or {}
    if session_id and str(session_id) in (rules.get("session_ids") or []):
        return "session"
    norm = _norm_path(cwd)
    if not norm:
        return ""

    sep = os.sep
    for prefix in rules.get("cwd_prefixes") or []:
        np = _norm_path(prefix)
        if np and (norm == np or norm.startswith(np.rstrip(sep) + sep)):
            return f"cwd-prefix:{prefix}"

    parts = [p for p in re.split(r"[\\/]+", norm) if p]
    for keyword in rules.get("cwd_keywords") or []:
        kw = str(keyword).lower()
        if kw and any(kw in part.lower() for part in parts):
            return f"cwd-keyword:{kw}"

    if rules.get("temp_dirs"):
        for tmp in _temp_dirs():
            if norm == tmp or norm.startswith(tmp.rstrip(sep) + sep):
                return f"temp:{tmp}"
    return ""


def save_exclusion_rules(
    store: Store,
    *,
    session_ids: Sequence[str],
    cwd_prefixes: Sequence[str],
    cwd_keywords: Optional[Sequence[str]] = None,
    temp_dirs: Optional[bool] = None,
) -> Dict[str, Any]:
    values: Dict[str, Any] = {
        CONFIG_EXCLUDE_SESSIONS: json.dumps(sorted(set(session_ids)), ensure_ascii=False),
        CONFIG_EXCLUDE_CWD_PREFIXES: json.dumps(
            sorted(set(cwd_prefixes)), ensure_ascii=False
        ),
    }
    if cwd_keywords is not None:
        values[CONFIG_EXCLUDE_CWD_KEYWORDS] = json.dumps(
            sorted(set(cwd_keywords)), ensure_ascii=False
        )
    if temp_dirs is not None:
        values[CONFIG_EXCLUDE_TEMP_DIRS] = "1" if temp_dirs else "0"
    store.observe_set_config(**values)
    return exclusion_rules(store)


def add_exclusions(
    store: Store,
    *,
    session_ids: Sequence[str] = (),
    cwd_prefixes: Sequence[str] = (),
) -> Dict[str, Any]:
    """Register ids/prefixes and immediately re-tag every stored event."""
    rules = exclusion_rules(store)
    merged_sessions = list(rules["session_ids"]) + [
        str(s) for s in session_ids if str(s).strip()
    ]
    merged_prefixes = list(rules["cwd_prefixes"]) + [
        str(p) for p in cwd_prefixes if str(p).strip()
    ]
    save_exclusion_rules(
        store,
        session_ids=merged_sessions,
        cwd_prefixes=merged_prefixes,
    )
    changed = reapply_exclusions(store)
    return {"rules": exclusion_rules(store), "changed": changed}


def clear_exclusions(store: Store) -> Dict[str, Any]:
    """Drop the *registered* ids/prefixes; default temp/keyword rules stay."""
    save_exclusion_rules(store, session_ids=(), cwd_prefixes=())
    changed = reapply_exclusions(store)
    return {"rules": exclusion_rules(store), "changed": changed}


def reapply_exclusions(store: Store) -> int:
    """Recompute ``excluded`` / ``exclude_reason`` for every stored event."""
    rules = exclusion_rules(store)
    changed = 0
    for event in store.observe_events(limit=1_000_000):
        reason = exclusion_reason(
            cwd=event.get("cwd"),
            session_id=event.get("session_id"),
            rules=rules,
        )
        if int(event.get("excluded") or 0) != (1 if reason else 0) or (
            event.get("exclude_reason") or ""
        ) != reason:
            changed += store.observe_set_excluded(event["event_key"], bool(reason), reason)
    return changed


# --- citation index ----------------------------------------------------------


def _cite_norm(text: str) -> str:
    return re.sub(r"\s+", " ", text or "")


def _cite_shingles(text: str) -> Set[str]:
    norm = _cite_norm(text)
    if len(norm) < CITE_FRAGMENT_MIN_CHARS:
        return set()
    size = CITE_FRAGMENT_MIN_CHARS
    return {norm[i : i + size] for i in range(len(norm) - size + 1)}


class _CitationIndex:
    """Facts that could legitimately be cited, with their creation moment.

    A citation only counts when the fact already existed at the message time,
    which makes every pre-install session automatically score 0.
    """

    __slots__ = ("short", "full", "shingles")

    def __init__(self, facts: Sequence[Dict[str, Any]]) -> None:
        self.short: Dict[str, datetime] = {}
        self.full: Dict[str, datetime] = {}
        self.shingles: Dict[str, datetime] = {}
        for fact in list(facts)[:MAX_CITE_FACTS]:
            created = _aware(parse_iso(str(fact.get("created_at") or "")))
            if created is None:
                continue
            fid = str(fact.get("fact_id") or "").lower()
            if not fid:
                continue
            self._remember(self.full, fid, created)
            self._remember(self.short, fid[:6], created)
            if str(fact.get("status") or "") != "active":
                continue
            content = str(fact.get("content") or "")[:MAX_CITE_FACT_CHARS]
            for shingle in _cite_shingles(content):
                self._remember(self.shingles, shingle, created)

    @staticmethod
    def _remember(mapping: Dict[str, datetime], key: str, created: datetime) -> None:
        old = mapping.get(key)
        if old is None or created < old:
            mapping[key] = created

    def matches(self, text: str, at: Optional[str]) -> bool:
        moment = _aware(parse_iso(at or ""))
        if not text or moment is None:
            return False
        for match in SHORT_ID_RX.finditer(text):
            created = self.short.get(match.group(0)[1:].lower())
            if created is not None and created <= moment:
                return True
        for match in FULL_ID_RX.finditer(text):
            created = self.full.get(match.group(0).lower())
            if created is not None and created <= moment:
                return True
        norm = _cite_norm(text)
        size = CITE_FRAGMENT_MIN_CHARS
        for i in range(max(0, len(norm) - size + 1)):
            created = self.shingles.get(norm[i : i + size])
            if created is not None and created <= moment:
                return True
        return False


class _Probe:
    """Accumulate trigger signals per session without retaining the transcript.

    Only one small integer per conversation row is stored, which keeps memory
    flat even for 100k-row sessions while still preserving ordering for the
    "correction came after the trigger" and "citation came after the read"
    rules.  Each part carries its own timestamp so a long session can be
    attributed to the right day.
    """

    __slots__ = (
        "flags",
        "read_files",
        "read_at",
        "write_at",
        "last_at",
        "days",
        "_read_seen",
        "_injected_seen",
        "_cite",
        "_fallback_ts",
    )

    READ = 1
    WRITE = 2
    CITE = 4
    CORRECT = 8

    def __init__(
        self,
        cite: Optional[_CitationIndex] = None,
        *,
        fallback_ts: str = "",
    ) -> None:
        self.flags: List[int] = []
        self.read_files: List[str] = []
        self.read_at = ""
        self.write_at = ""
        self.last_at = ""
        self.days: Set[str] = set()
        self._read_seen = False
        self._injected_seen = False
        self._cite = cite
        self._fallback_ts = fallback_ts

    # -- ingestion ----------------------------------------------------------

    def tool(self, text: str, ts: str = "") -> None:
        self._feed(text, ts, allow_cite=False)

    def thought(self, text: str, ts: str = "") -> None:
        # reasoning can reveal a read, but never counts as a citation
        self._feed(text, ts, allow_cite=False)

    def assistant(self, text: str, ts: str = "") -> None:
        self._feed(text, ts, allow_cite=True)

    def user(self, text: str, ts: str = "", *, synthetic: bool = False) -> None:
        self._touch(ts)
        if text:
            low = text.lower()
            if any(m in low for m in INJECTION_MARKERS):
                self._injected_seen = True
        if synthetic or not text:
            self.flags.append(0)
            return
        self.flags.append(self.CORRECT if CORRECTION_RX.search(text) else 0)

    def _feed(self, text: str, ts: str, *, allow_cite: bool) -> None:
        self._touch(ts)
        flag = self._markers(text)
        if flag & self.READ:
            self._read_seen = True
            if not self.read_at:
                self.read_at = ts or ""
        if flag & self.WRITE and not self.write_at:
            self.write_at = ts or ""
        if allow_cite and (self._read_seen or self._injected_seen) and self._cite is not None:
            if self._cite.matches(text, ts or self._fallback_ts):
                flag |= self.CITE
        self.flags.append(flag)

    def _touch(self, ts: str) -> None:
        if not ts:
            return
        if ts > self.last_at:
            self.last_at = ts
        day = ts[:10]
        if len(day) == 10:
            self.days.add(day)

    def _markers(self, text: str) -> int:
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
        return bit

    # -- result -------------------------------------------------------------

    def result(self) -> Dict[str, Any]:
        first_trigger = next(
            (
                i
                for i, f in enumerate(self.flags)
                if f & (self.READ | self.CITE)
            ),
            None,
        )
        correction = False
        if first_trigger is not None:
            correction = any(f & self.CORRECT for f in self.flags[first_trigger + 1 :])
        return {
            "triggered_read": any(f & self.READ for f in self.flags),
            "injected": bool(self._injected_seen),
            "read_files": list(self.read_files),
            "triggered_write": any(f & self.WRITE for f in self.flags),
            "cited_fact": any(f & self.CITE for f in self.flags),
            "user_correction": correction,
            "read_at": self.read_at,
            "write_at": self.write_at,
            "last_at": self.last_at,
            "active_days": sorted(self.days),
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
    updated_at: str = "",
    cutoff: datetime,
    window_days: int,
    probe: _Probe,
    cache: _CacheMeter,
    keep_outside_window: bool = False,
) -> Optional[Dict[str, Any]]:
    start = _aware(parse_iso(started_at))
    if start is None:
        return None
    if not keep_outside_window:
        if start < cutoff - timedelta(days=window_days):
            return None
        if start > cutoff + timedelta(days=window_days):
            return None
    period = BASELINE if start < cutoff else ACTIVE
    signals = probe.result()
    fallback = updated_at or started_at
    read_at = signals["read_at"] or (fallback if signals["triggered_read"] else "")
    write_at = signals["write_at"] or (fallback if signals["triggered_write"] else "")
    last_at = signals["last_at"] or fallback
    days = signals["active_days"] or ([started_at[:10]] if started_at[:10] else [])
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
        "read_at": read_at,
        "write_at": write_at,
        "last_at": last_at,
        "active_days": days,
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
        "SELECT m.data AS mdata, m.time_created AS mts, p.data AS pdata "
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
        ts = _ms_to_iso(row["mts"])
        ptype = part.get("type")
        if ptype == "tool":
            probe.tool(
                json.dumps(part.get("state") or part, ensure_ascii=False), ts
            )
        elif ptype in ("text", "input_text", "output_text"):
            text = part.get("text") or ""
            if role == "assistant":
                if part.get("synthetic"):
                    probe.thought(text, ts)
                else:
                    probe.assistant(text, ts)
            elif role == "user":
                probe.user(text, ts, synthetic=synthetic or bool(part.get("synthetic")))
        elif ptype in ("reasoning", "reasoning_text", "summary"):
            probe.thought(part.get("text") or "", ts)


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
    cite: Optional[_CitationIndex] = None,
    session_ids: Optional[Set[str]] = None,
    keep_outside_window: bool = False,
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
        if session_ids is not None:
            ids = [str(s) for s in session_ids]
            sessions = []
            for start in range(0, len(ids), 500):
                chunk = ids[start : start + 500]
                marks = ",".join("?" for _ in chunk)
                sessions.extend(
                    conn.execute(
                        "SELECT id, title, directory, time_created, time_updated FROM session "
                        f"WHERE id IN ({marks}) ORDER BY time_created",
                        chunk,
                    ).fetchall()
                )
            sessions.sort(key=lambda row: row["time_created"] or 0)
        else:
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
            updated_at = _ms_to_iso(s["time_updated"])
            cwd = (s["directory"] or "") if "directory" in s.keys() else ""
            probe = _Probe(cite, fallback_ts=updated_at or started_at)
            cache = _CacheMeter()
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
                updated_at=updated_at,
                cutoff=cutoff,
                window_days=window_days,
                probe=probe,
                cache=cache,
                keep_outside_window=keep_outside_window,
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
    # Only skip files untouched since before the window started; a session modified
    # after the window end can still contain messages from inside the window.
    lo = (cutoff - timedelta(days=window_days)).timestamp() - 86400
    return mtime < lo


def _scan_claude(
    base: Path,
    cutoff: datetime,
    window_days: int,
    errors: List[str],
    *,
    cite: Optional[_CitationIndex] = None,
    session_ids: Optional[Set[str]] = None,
    keep_outside_window: bool = False,
) -> List[Dict[str, Any]]:
    root = base / ".claude" / "projects"
    out: List[Dict[str, Any]] = []
    for path in _jsonl_paths(root):
        if session_ids is None and _skip_by_mtime(path, cutoff, window_days):
            continue
        if session_ids is not None and not any(sid in path.stem for sid in session_ids):
            continue
        try:
            entries = list(common.iter_jsonl(path))
        except OSError:  # pragma: no cover - defensive
            continue
        if not entries:
            continue
        sid, cwd, started, last_ts = path.stem, "", "", ""
        probe = _Probe(cite)
        cache = _CacheMeter()
        for obj in entries:
            sid = str(obj.get("sessionId") or sid)
            cwd = str(obj.get("cwd") or cwd)
            ts = str(obj.get("timestamp") or "")
            if ts and not started:
                started = ts
            if ts:
                last_ts = ts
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
                    probe.tool(payload, ts)
                elif otype == "assistant":
                    probe.assistant(payload, ts)
                else:
                    probe.user(payload, ts)
        updated_at = last_ts
        if not started:
            try:
                mtime_iso = iso(datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc))
            except OSError:  # pragma: no cover - defensive
                continue
            started = mtime_iso
            updated_at = updated_at or mtime_iso
        probe._fallback_ts = updated_at or started
        event = _build_event(
            agent="claude-code",
            session_id=sid,
            cwd=cwd,
            started_at=started,
            updated_at=updated_at,
            cutoff=cutoff,
            window_days=window_days,
            probe=probe,
            cache=cache,
            keep_outside_window=keep_outside_window,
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
    *,
    cite: Optional[_CitationIndex] = None,
    session_ids: Optional[Set[str]] = None,
    keep_outside_window: bool = False,
) -> List[Dict[str, Any]]:
    root = base / ".codex" / "sessions"
    out: List[Dict[str, Any]] = []
    for path in _jsonl_paths(root):
        if session_ids is None and _skip_by_mtime(path, cutoff, window_days):
            continue
        if session_ids is not None and not any(sid in path.stem for sid in session_ids):
            continue
        try:
            entries = list(common.iter_jsonl(path))
        except OSError:  # pragma: no cover - defensive
            continue
        if not entries:
            continue
        sid, cwd, started, last_ts = path.stem, "", "", ""
        probe = _Probe(cite)
        cache = _CacheMeter()
        last_usage: Dict[str, Any] = {}
        for obj in entries:
            otype = obj.get("type")
            payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
            ts = str(obj.get("timestamp") or "")
            if ts and not started:
                started = ts
            if ts:
                last_ts = ts
            if otype == "session_meta":
                sid = str(payload.get("id") or sid)
                cwd = str(payload.get("cwd") or cwd)
            elif otype == "response_item":
                ptype = payload.get("type")
                if ptype == "message":
                    text = _flatten_content(payload.get("content"))
                    if payload.get("role") == "assistant":
                        probe.assistant(text, ts)
                    else:
                        probe.user(text, ts)
                elif ptype in (
                    "function_call",
                    "function_call_output",
                    "local_shell_call",
                    "custom_tool_call",
                    "custom_tool_call_output",
                ):
                    probe.tool(json.dumps(payload, ensure_ascii=False), ts)
            elif otype == "event_msg":
                etype = payload.get("type")
                if etype == "user_message":
                    probe.user(str(payload.get("message") or ""), ts)
                elif etype == "agent_message":
                    probe.assistant(str(payload.get("message") or ""), ts)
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
        updated_at = last_ts
        if not started:
            try:
                mtime_iso = iso(datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc))
            except OSError:  # pragma: no cover - defensive
                continue
            started = mtime_iso
            updated_at = updated_at or mtime_iso
        probe._fallback_ts = updated_at or started
        event = _build_event(
            agent="codex",
            session_id=sid,
            cwd=cwd,
            started_at=started,
            updated_at=updated_at,
            cutoff=cutoff,
            window_days=window_days,
            probe=probe,
            cache=cache,
            keep_outside_window=keep_outside_window,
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
    rescan: bool = False,
) -> Dict[str, Any]:
    """Scan local agent transcripts around the cutoff and upsert ``observe_event``.

    ``home`` is the *user home* that holds ``.zcode`` / ``.claude`` / ``.codex``;
    it exists so tests never touch the real machine.

    ``rescan=True`` re-derives every stored event from its source (even when it
    fell out of the mtime window) and re-applies the current exclusion rules, so
    a rule change or a citation-logic change can be retrodicted.  It is
    idempotent and never touches ``audit_label`` / ``audit_note``.
    """
    base = Path(home) if home else Path.home()
    cutoff_iso, cutoff, wd = _experiment(store, window_days)
    errors: List[str] = []
    rules = exclusion_rules(store)
    cite = _CitationIndex(store.facts_for_citation())

    stored: List[Dict[str, Any]] = []
    known: Dict[str, Set[str]] = {}
    if rescan:
        stored = store.observe_events(limit=1_000_000)
        for old in stored:
            known.setdefault(str(old.get("agent") or ""), set()).add(
                str(old.get("session_id") or "")
            )

    events: List[Dict[str, Any]] = []
    events += _scan_zcode(
        base,
        cutoff,
        wd,
        errors,
        db_path=zcode_db,
        cite=cite,
        session_ids=known.get("zcode") if rescan else None,
        keep_outside_window=rescan,
    )
    events += _scan_claude(
        base,
        cutoff,
        wd,
        errors,
        cite=cite,
        session_ids=known.get("claude-code") if rescan else None,
        keep_outside_window=rescan,
    )
    events += _scan_codex(
        base,
        cutoff,
        wd,
        errors,
        cite=cite,
        session_ids=known.get("codex") if rescan else None,
        keep_outside_window=rescan,
    )

    scanned_at = iso()
    excluded = {"sessions": 0, "triggered_read": 0, "triggered_write": 0}
    for event in events:
        reason = exclusion_reason(
            cwd=event.get("cwd"),
            session_id=event.get("session_id"),
            rules=rules,
        )
        event["excluded"] = 1 if reason else 0
        event["exclude_reason"] = reason
        store.observe_upsert_event(dict(event, scanned_at=scanned_at))
        if reason:
            excluded["sessions"] += 1
            excluded["triggered_read"] += int(bool(event.get("triggered_read")))
            excluded["triggered_write"] += int(bool(event.get("triggered_write")))

    rescanned = 0
    if rescan:
        found = {event["event_key"] for event in events}
        for old in stored:
            if old["event_key"] in found:
                continue
            updated = dict(old)
            start = _aware(parse_iso(str(old.get("started_at") or "")))
            if start is not None:
                updated["period"] = BASELINE if start < cutoff else ACTIVE
                updated["day"] = str(old.get("started_at") or "")[:10]
            reason = exclusion_reason(
                cwd=old.get("cwd"),
                session_id=old.get("session_id"),
                rules=rules,
            )
            updated["excluded"] = 1 if reason else 0
            updated["exclude_reason"] = reason
            updated["scanned_at"] = scanned_at
            store.observe_upsert_event(updated)
            rescanned += 1
            if reason:
                excluded["sessions"] += 1
                excluded["triggered_read"] += int(bool(old.get("triggered_read")))
                excluded["triggered_write"] += int(bool(old.get("triggered_write")))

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
        "excluded": excluded,
        "rescanned": rescanned,
        "errors": errors,
    }


def _trigger_period(event: Dict[str, Any], stamp_key: str, cutoff: datetime) -> str:
    """Period a trigger belongs to, by *when it happened* (fallback: session)."""
    stamp = str(event.get(stamp_key) or event.get("started_at") or "")
    moment = _aware(parse_iso(stamp))
    if moment is None:
        return str(event.get("period") or "")
    return BASELINE if moment < cutoff else ACTIVE


def _in_window(event: Dict[str, Any], cutoff: datetime, window_days: int) -> bool:
    start = _aware(parse_iso(str(event.get("started_at") or "")))
    if start is None:
        return False
    return (
        cutoff - timedelta(days=window_days)
        <= start
        <= cutoff + timedelta(days=window_days)
    )


def _carry_over(events: Sequence[Dict[str, Any]], cutoff: datetime) -> int:
    """Sessions that started in the baseline but touched memory in the active."""
    count = 0
    for e in events:
        if e.get("period") != BASELINE:
            continue
        read_after = bool(e.get("triggered_read")) and _trigger_period(
            e, "read_at", cutoff
        ) == ACTIVE
        write_after = bool(e.get("triggered_write")) and _trigger_period(
            e, "write_at", cutoff
        ) == ACTIVE
        if read_after or write_after:
            count += 1
    return count


def _metrics(
    events: Sequence[Dict[str, Any]],
    period: str,
    cutoff: datetime,
) -> Dict[str, Any]:
    session_events = [e for e in events if str(e.get("period") or "") == period]
    read_events = [
        e
        for e in events
        if e.get("triggered_read")
        and _trigger_period(e, "read_at", cutoff) == period
    ]
    write_events = [
        e
        for e in events
        if e.get("triggered_write")
        and _trigger_period(e, "write_at", cutoff) == period
    ]
    sessions = len(session_events)
    injected = sum(1 for e in session_events if e.get("injected"))
    triggered = len(read_events)
    writes = len(write_events)
    cited = sum(1 for e in read_events if e.get("cited_fact"))
    injected_cited = sum(1 for e in session_events if e.get("injected") and e.get("cited_fact"))
    corrected = sum(1 for e in read_events if e.get("user_correction"))
    correct = sum(1 for e in session_events if e.get("audit_label") == "correct")
    wrong = sum(1 for e in session_events if e.get("audit_label") == "wrong")
    caches = [
        float(e["cache_hit_rate"])
        for e in session_events
        if e.get("cache_hit_rate") is not None and float(e["cache_hit_rate"]) >= 0
    ]
    return {
        "sessions": sessions,
        "injected": injected,
        "injected_rate": _pct(injected, sessions),
        "injected_cited": injected_cited,
        "triggered_read": triggered,
        "triggered_write": writes,
        "cited_fact": cited,
        "cited_rate": _pct(cited, triggered),
        "user_correction": corrected,
        "trigger_read_rate": _pct(triggered, sessions),
        "trigger_write_rate": _pct(writes, sessions),
        "no_correction_rate": _pct(triggered - corrected, triggered),
        "triggered_unflagged": triggered - corrected,
        "carry_over": _carry_over(events, cutoff) if period == ACTIVE else 0,
        "audited_count": correct + wrong,
        "audited_correct": correct,
        "audited_wrong": wrong,
        "audited_precision": _pct(correct, correct + wrong),
        "avg_cache_hit_rate": round(sum(caches) / len(caches), 2) if caches else -1.0,
    }


def _day_period(day: str, cutoff: datetime) -> str:
    return BASELINE if day < iso(cutoff)[:10] else ACTIVE


def _daily(events: Sequence[Dict[str, Any]], cutoff: datetime) -> List[Dict[str, Any]]:
    """Daily trend: sessions by start day, activity and triggers by touch day."""
    rows: Dict[Tuple[str, str], Dict[str, Any]] = {}
    caches: Dict[Tuple[str, str], List[float]] = {}

    def slot(day: str, period: str) -> Dict[str, Any]:
        key = (day, str(period or ""))
        if key not in rows:
            rows[key] = {
                "date": day,
                "period": str(period or ""),
                "sessions": 0,
                "active_sessions": 0,
                "triggered_read": 0,
                "triggered_write": 0,
                "cited_fact": 0,
                "user_correction": 0,
                "trigger_read_rate": 0.0,
                "trigger_write_rate": 0.0,
                "cited_rate": 0.0,
                "no_correction_rate": 0.0,
                "avg_cache_hit_rate": -1.0,
            }
            caches[key] = []
        return rows[key]

    for event in events:
        start_day = str(event.get("started_at") or event.get("day") or "")[:10]
        period = str(event.get("period") or "")
        if start_day:
            row = slot(start_day, period)
            row["sessions"] += 1
            cache = event.get("cache_hit_rate")
            if cache is not None and float(cache) >= 0:
                caches[(start_day, period)].append(float(cache))

        for day in event.get("active_days") or []:
            day = str(day or "")[:10]
            if day:
                slot(day, _day_period(day, cutoff))["active_sessions"] += 1

        if event.get("triggered_read"):
            day = str(event.get("read_at") or event.get("started_at") or "")[:10]
            if day:
                row = slot(day, _trigger_period(event, "read_at", cutoff))
                row["triggered_read"] += 1
                if event.get("cited_fact"):
                    row["cited_fact"] += 1
                if event.get("user_correction"):
                    row["user_correction"] += 1

        if event.get("triggered_write"):
            day = str(event.get("write_at") or event.get("started_at") or "")[:10]
            if day:
                slot(day, _trigger_period(event, "write_at", cutoff))[
                    "triggered_write"
                ] += 1

    out: List[Dict[str, Any]] = []
    for key in sorted(rows):
        row = rows[key]
        denominator = row["active_sessions"] or row["sessions"]
        row["trigger_read_rate"] = _pct(row["triggered_read"], denominator)
        row["trigger_write_rate"] = _pct(row["triggered_write"], denominator)
        row["cited_rate"] = _pct(row["cited_fact"], row["triggered_read"])
        row["no_correction_rate"] = _pct(
            row["triggered_read"] - row["user_correction"], row["triggered_read"]
        )
        values = caches[key]
        row["avg_cache_hit_rate"] = (
            round(sum(values) / len(values), 2) if values else -1.0
        )
        out.append(row)
    return out


def build_report(
    store: Store,
    *,
    pending_limit: int = 10,
    include_excluded: bool = False,
) -> Dict[str, Any]:
    """Aggregate the ledger into baseline/active metrics + daily trend.

    Excluded (test/development) sessions are hidden unless
    ``include_excluded=True``; they are still counted in ``excluded`` so the
    report can state exactly what was dropped.
    """
    cfg = store.observe_config()
    cutoff_iso = cfg.get(CONFIG_CUTOFF) or ""
    cutoff = _aware(parse_iso(cutoff_iso)) or datetime.now(timezone.utc)
    wd = int(cfg.get(CONFIG_WINDOW) or WINDOW_DAYS_DEFAULT)
    all_events = store.observe_events(limit=1_000_000)
    window_events = [e for e in all_events if _in_window(e, cutoff, wd)]

    hidden = [e for e in window_events if int(e.get("excluded") or 0)]
    events = (
        window_events
        if include_excluded
        else [e for e in window_events if not int(e.get("excluded") or 0)]
    )

    baseline = _metrics(events, BASELINE, cutoff)
    active = _metrics(events, ACTIVE, cutoff)

    deltas: Dict[str, Any] = {}
    for key in (
        "injected_rate",
        "trigger_read_rate",
        "trigger_write_rate",
        "cited_rate",
        "no_correction_rate",
        "avg_cache_hit_rate",
    ):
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
            "read_at": e.get("read_at") or "",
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
        "carry_over": active["carry_over"],
        "daily": _daily(events, cutoff),
        "pending_audit": pending,
        "by_agent": by_agent,
        "include_excluded": bool(include_excluded),
        "excluded": {
            "sessions": len(hidden),
            "triggered_read": sum(1 for e in hidden if e.get("triggered_read")),
            "triggered_write": sum(1 for e in hidden if e.get("triggered_write")),
            "sample": [
                {
                    "agent": e.get("agent") or "",
                    "session_id": e.get("session_id") or "",
                    "day": e.get("day") or "",
                    "exclude_reason": e.get("exclude_reason") or "",
                    "triggered_read": int(bool(e.get("triggered_read"))),
                    "triggered_write": int(bool(e.get("triggered_write"))),
                }
                for e in hidden[:20]
            ],
        },
        "exclusion_rules": exclusion_rules(store),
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
    excluded = report.get("excluded") or {}

    lines: List[str] = [
        "# shadow-memory · 7 天触发率与准确率观测报告",
        "",
        f"- 生成时间：`{report.get('generated_at') or ''}`",
        f"- 配置分界线：`{report.get('baseline_cutoff_iso') or '未设置'}`",
        f"- 观测窗口：配置前 {wd} 天 vs 配置后 {wd} 天",
        f"- 已排除 {excluded.get('sessions', 0)} 个会话"
        f"（其中触发读 {excluded.get('triggered_read', 0)} / "
        f"写 {excluded.get('triggered_write', 0)}）"
        + ("　*本次报表含排除项*" if report.get("include_excluded") else ""),
        f"- 跨分界线 carry-over：{report.get('carry_over', 0)} 个会话"
        "（会话数计基线，触发计实测）",
        "",
        "## 核心指标对比",
        "",
        "| 指标 | 配置前基线 | 配置后实测 | 变化 |",
        "| --- | ---: | ---: | ---: |",
        f"| 会话数 | {_fmt(b.get('sessions'), pct=False)} | "
        f"{_fmt(a.get('sessions'), pct=False)} | {_fmt_delta(d.get('sessions'), pct=False)} |",
        f"| 被动注入率（AGENTS.md / Hook） | {_fmt(b.get('injected_rate'))} | "
        f"{_fmt(a.get('injected_rate'))} | {_fmt_delta(d.get('injected_rate'))} |",
        f"| 触发读记忆率（主动读文件） | {_fmt(b.get('trigger_read_rate'))} | "
        f"{_fmt(a.get('trigger_read_rate'))} | {_fmt_delta(d.get('trigger_read_rate'))} |",
        f"| 触发写记忆率 | {_fmt(b.get('trigger_write_rate'))} | "
        f"{_fmt(a.get('trigger_write_rate'))} | {_fmt_delta(d.get('trigger_write_rate'))} |",
        f"| 引用率（触发读中引用事实） | {_fmt(b.get('cited_rate'))} | "
        f"{_fmt(a.get('cited_rate'))} | {_fmt_delta(d.get('cited_rate'))} |",
        f"| 无纠偏率（仅表示未出现纠偏用语，不代表准确） | "
        f"{_fmt(b.get('no_correction_rate'))} | {_fmt(a.get('no_correction_rate'))} | "
        f"{_fmt_delta(d.get('no_correction_rate'))} |",
        f"| 人工核验准确率 | {_fmt(b.get('audited_precision'))} "
        f"({b.get('audited_count', 0)} 条) | {_fmt(a.get('audited_precision'))} "
        f"({a.get('audited_count', 0)} 条) | — |",
        f"| 平均 Prompt Cache 命中率 | {_fmt(b.get('avg_cache_hit_rate'))} | "
        f"{_fmt(a.get('avg_cache_hit_rate'))} | {_fmt_delta(d.get('avg_cache_hit_rate'))} |",
        "",
        "## 每日趋势",
        "",
        "| 日期 | 阶段 | 会话（按开始日） | 当日活跃 | 触发读 | 触发写 | 引用率 | 无纠偏率 | 缓存命中 |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in report.get("daily") or []:
        lines.append(
            "| {date} | {period} | {sessions} | {active} | {read} | {write} | "
            "{cited} | {nocorr} | {cache} |".format(
                date=row.get("date") or "",
                period="配置前" if row.get("period") == BASELINE else "配置后",
                sessions=row.get("sessions") or 0,
                active=row.get("active_sessions") or 0,
                read=row.get("triggered_read") or 0,
                write=row.get("triggered_write") or 0,
                cited=_fmt(row.get("cited_rate")),
                nocorr=_fmt(row.get("no_correction_rate")),
                cache=_fmt(row.get("avg_cache_hit_rate")),
            )
        )
    if not report.get("daily"):
        lines.append("| — | — | 0 | 0 | 0 | 0 | — | — | — |")

    lines += ["", "## 待人工抽样复核（最近 10 条触发会话）", ""]
    pending = report.get("pending_audit") or []
    if not pending:
        lines.append("_暂无待复核会话。_")
    for p in pending:
        flags = []
        if p.get("cited_fact"):
            flags.append("引用已存在事实")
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
        "- 引用率：触发读的会话中，读取**之后**引用了「该时刻已存在」的事实（6 位短 ID / "
        "完整 ID / active 事实正文连续 ≥12 字符原文）的占比。安装前会话不可能引用，恒为 0。",
        "- 无纠偏率：触发读会话中「未被用户纠偏」的占比，**仅表示未出现纠偏用语，不代表准确**；"
        "纠偏词表：记错 / 不是这个 / 搞混 / 已经改了 / 不是旧的 / 别用旧 / 用错 / 拿错。",
        "- 样本排除：cwd 位于系统临时目录、目录名含 eval / smoke / blind、或显式登记的"
        "会话/前缀默认排除；数据只打标不删除，`--include-excluded` 可看全量口径。",
        "- 归日：读/写按首次触达时间（`read_at` / `write_at`）所在日统计，会话数按开始日统计；"
        "「当日活跃」= 该日有消息的会话。跨分界线会话的触发计入实测并标注 carry-over。",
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


def export_project_reports(
    store: Store,
    report: Dict[str, Any],
    *,
    filename: str = "OBSERVE.md",
) -> List[str]:
    """Mirror the observation report into every project's ``.agents/OBSERVE.md``."""
    from .compiler import AGENTS_DIR

    text = render_markdown_report(report)
    written: List[str] = []
    for proj in store.list_projects():
        root = Path(str(proj.get("root") or ""))
        if not root.is_dir():
            continue
        path = root / AGENTS_DIR / filename
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8", newline="\n")
        except OSError:  # pragma: no cover - defensive
            continue
        written.append(str(path))
    return written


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
