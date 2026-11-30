"""Collector: Antigravity brain transcripts.

Real on-disk layout (read-only):

    <home>/.gemini/antigravity/brain/<brain_id>/.system_generated/logs/transcript.jsonl

The transcript is JSONL.  Antigravity records carry a ``source`` / ``type``
pair (``USER_EXPLICIT`` / ``USER_INPUT`` for the human turn and ``MODEL`` /
``PLANNER_RESPONSE`` for the reply), so both that shape and the more generic
``role`` / ``content`` shape are accepted.  The workspace directory is taken
from the first record that names it, falling back to the brain metadata files.
Nothing here calls an LLM; text is digested by ``common.extract_digest``.
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..store import iso
from . import common

AGENT = "antigravity"

_META_FILES = ("metadata.json", "brain.json", "state.json", ".system_generated/metadata.json")

_USER_SOURCES = {"USER_EXPLICIT", "USER", "HUMAN"}
_USER_TYPES = {"USER_INPUT", "USER_MESSAGE", "USER", "HUMAN_INPUT"}
_MODEL_SOURCES = {"MODEL", "ASSISTANT", "AI"}
_MODEL_TYPES = {
    "PLANNER_RESPONSE",
    "MODEL_RESPONSE",
    "ASSISTANT_MESSAGE",
    "ASSISTANT",
    "AGENT_MESSAGE",
}
_TS_KEYS = ("created_at", "timestamp", "createdAt", "time", "ts")
_CWD_KEYS = ("cwd", "workspace", "workspacePath", "working_directory", "projectPath")
_TOOL_PATH_KEYS = ("Cwd", "DirectoryPath", "SearchPath", "Path", "TargetFile")
_PROJECT_MARKERS = (".git", "AGENTS.md", ".agents", "pyproject.toml", "package.json", "Cargo.toml", "go.mod")
_USER_REQ_RX = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.S)
_WRAP_BLOCK_RX = re.compile(
    r"<(?:CONTEXT_SUMMARY|ADDITIONAL_METADATA|SYSTEM_MESSAGE)>.*?</(?:CONTEXT_SUMMARY|ADDITIONAL_METADATA|SYSTEM_MESSAGE)>",
    re.S,
)
_SKIP_DIR_FRAGMENTS = (
    "/.gemini/",
    "/.claude/",
    "/.codex/",
    "/.zcode/",
    "/.agents/skills/",
    "/appdata/local/temp/",
    "/tmp/",
)


def default_base() -> Path:
    return Path.home() / ".gemini" / "antigravity" / "brain"


def _clean_path(value: Any) -> str:
    text = str(value or "").strip()
    if text.startswith("\\\\?\\"):
        text = text[4:]
    elif text.startswith("//?/"):
        text = text[4:]
    return text


def _role_of(obj: Dict[str, Any]) -> str:
    role = str(obj.get("role") or "").strip().lower()
    if role in ("user", "human"):
        return "user"
    if role in ("assistant", "model", "ai"):
        return "assistant"
    if role == "system":
        return "system"
    source = str(obj.get("source") or "").strip().upper()
    otype = str(obj.get("type") or "").strip().upper()
    if source in _USER_SOURCES or otype in _USER_TYPES:
        return "user"
    if source in _MODEL_SOURCES or otype in _MODEL_TYPES:
        return "assistant"
    return ""


def _timestamp_of(obj: Dict[str, Any]) -> str:
    for key in _TS_KEYS:
        value = obj.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, (int, float)) and float(value) > 0:
            try:
                return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat()
            except (OSError, OverflowError, ValueError):  # pragma: no cover - defensive
                continue
    return ""


def _strip_wrappers(text: str) -> str:
    match = _USER_REQ_RX.search(text)
    if match:
        return match.group(1).strip()
    cleaned = _WRAP_BLOCK_RX.sub("", text).strip()
    return cleaned


def _text_of(obj: Dict[str, Any]) -> str:
    content = obj.get("content")
    if isinstance(content, (str, list, dict)):
        text = common._content_text(content)
        if text.strip():
            return _strip_wrappers(text)
    for key in ("text", "message", "body"):
        value = obj.get(key)
        if isinstance(value, str) and value.strip():
            return _strip_wrappers(value)
    return ""


def _unquote_arg(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    val = raw.strip()
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        try:
            parsed = json.loads(val)
            if isinstance(parsed, str):
                val = parsed.strip()
        except ValueError:
            val = val[1:-1]
    return _clean_path(val)


def _infer_project_root_from_path(raw_path: str) -> str:
    cleaned = _unquote_arg(raw_path)
    if not cleaned or "://" in cleaned:
        return ""
    norm = cleaned.replace("\\", "/").lower()
    if any(frag in norm for frag in _SKIP_DIR_FRAGMENTS):
        return ""
    try:
        p = Path(cleaned)
        cur = p if p.is_dir() else p.parent
    except OSError:
        return ""
    # Walk upward looking for an actual project marker on disk
    probe = cur
    for _ in range(8):
        try:
            if probe.parent == probe:
                break
            if probe.is_dir():
                pnorm = str(probe).replace("\\", "/").lower() + "/"
                if any(frag in pnorm for frag in _SKIP_DIR_FRAGMENTS):
                    return ""
                if any((probe / m).exists() for m in _PROJECT_MARKERS):
                    return str(probe)
            probe = probe.parent
        except OSError:
            break
    try:
        if cur.is_dir() and cur.parent != cur:
            return str(cur)
    except OSError:
        pass
    return ""


def _tool_call_roots(obj: Dict[str, Any]) -> List[str]:
    tcs = obj.get("tool_calls")
    if not isinstance(tcs, list):
        return []
    roots: List[str] = []
    for tc in tcs[:20]:
        if not isinstance(tc, dict):
            continue
        args = tc.get("args") or tc.get("arguments") or {}
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = {}
        if not isinstance(args, dict):
            continue
        for key in _TOOL_PATH_KEYS:
            val = args.get(key)
            if isinstance(val, str) and val.strip():
                inferred = _infer_project_root_from_path(val)
                if inferred:
                    roots.append(inferred)
    return roots


def _cwd_of(obj: Dict[str, Any]) -> str:
    for key in _CWD_KEYS:
        value = obj.get(key)
        if isinstance(value, str) and value.strip():
            return _clean_path(value)
    return ""


def _deep_cwd(value: Any, depth: int = 0) -> str:
    """Recursively look for a workspace-ish string inside parsed metadata."""
    if depth > 5:
        return ""
    if isinstance(value, dict):
        for key in _CWD_KEYS:
            found = value.get(key)
            if isinstance(found, str) and found.strip():
                return _clean_path(found)
        for nested in value.values():
            found = _deep_cwd(nested, depth + 1)
            if found:
                return found
    elif isinstance(value, list):
        for nested in value[:50]:
            found = _deep_cwd(nested, depth + 1)
            if found:
                return found
    return ""


def _metadata_cwd(brain: Path) -> str:
    for rel in _META_FILES:
        path = brain / rel
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            continue
        found = _deep_cwd(data)
        if found:
            return found
    return ""


def _transcript_paths(root: Path) -> List[tuple[Path, Path]]:
    """``[(brain_dir, transcript_path), ...]`` newest first."""
    out: List[tuple[Path, Path]] = []
    if not root.is_dir():
        return out
    for brain in sorted(p for p in root.iterdir() if p.is_dir()):
        candidate = brain / ".system_generated" / "logs" / "transcript.jsonl"
        if candidate.is_file():
            out.append((brain, candidate))
    if not out:
        # defensive fallback for variants of the documented layout
        for path in root.rglob("transcript.jsonl"):
            if not path.is_file():
                continue
            parts = path.parts
            brain = path.parent.parent.parent if ".system_generated" in parts else path.parent
            out.append((brain, path))
    def _mtime(item: tuple[Path, Path]) -> float:
        try:
            return item[1].stat().st_mtime
        except OSError:  # pragma: no cover - defensive
            return 0.0

    out.sort(key=_mtime, reverse=True)
    return out


def _parse_transcript(brain: Path, path: Path) -> Dict[str, Any]:
    cwd = ""
    inferred_roots: Counter[str] = Counter()
    session_id = brain.name
    messages: List[Dict[str, Any]] = []
    started = ""
    last_ts = ""
    for obj in common.iter_jsonl(path):
        sid = str(obj.get("sessionId") or obj.get("session_id") or "").strip()
        if sid:
            session_id = sid
        found_cwd = _cwd_of(obj)
        if found_cwd and not cwd:
            cwd = found_cwd
        if not cwd and len(inferred_roots) < 25:
            for r in _tool_call_roots(obj):
                inferred_roots[r] += 1
        ts = _timestamp_of(obj)
        if ts and not started:
            started = ts
        if ts:
            last_ts = ts
        role = _role_of(obj)
        if not role:
            continue
        text = _text_of(obj)
        if not text.strip():
            continue
        messages.append({"role": role, "content": text, "ts": ts})
        if len(messages) >= 20000:  # safety valve for pathological transcripts
            break

    if not cwd:
        cwd = _metadata_cwd(brain)
    if not cwd and inferred_roots:
        cwd = inferred_roots.most_common(1)[0][0]
    if not started:
        try:
            started = iso(datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc))
            last_ts = last_ts or started
        except OSError:  # pragma: no cover - defensive
            started = iso()
    return {
        "cwd": cwd,
        "session_id": session_id,
        "messages": messages,
        "started_at": started,
        "updated_at": last_ts or started,
    }


def _peek_meta(brain: Path, path: Path, *, max_lines: int = 50) -> Dict[str, str]:
    cwd, sid = "", brain.name
    inferred_roots: Counter[str] = Counter()
    seen = 0
    for obj in common.iter_jsonl(path):
        seen += 1
        found = _cwd_of(obj)
        if found and not cwd:
            cwd = found
        if not cwd:
            for r in _tool_call_roots(obj):
                inferred_roots[r] += 1
        value = str(obj.get("sessionId") or obj.get("session_id") or "").strip()
        if value:
            sid = value
        if seen >= max_lines:
            break
    if not cwd:
        cwd = _metadata_cwd(brain)
    if not cwd and inferred_roots:
        cwd = inferred_roots.most_common(1)[0][0]
    return {"cwd": cwd, "session_id": sid}


def recent_sessions(
    base: Optional[Path] = None,
    *,
    since_epoch: float,
    limit: int = 50,
) -> List[Dict[str, Any]]:
    """Transcripts written at/after ``since_epoch`` (newest first)."""
    root = Path(base) if base else default_base()
    out: List[Dict[str, Any]] = []
    for brain, path in _transcript_paths(root):
        try:
            mtime = path.stat().st_mtime
        except OSError:  # pragma: no cover - defensive
            continue
        if mtime < since_epoch:
            continue
        meta = _peek_meta(brain, path)
        out.append(
            {
                "agent": AGENT,
                "session_id": meta["session_id"],
                "cwd": meta["cwd"],
                "updated_at": iso(datetime.fromtimestamp(mtime, tz=timezone.utc)),
                "epoch": mtime,
            }
        )
        if len(out) >= limit:
            break
    return out


def collect(store, home: Optional[Path] = None, *, limit: int = 400) -> Dict[str, Any]:
    root = Path(home) if home else default_base()
    if not root.exists():
        return {"agent": AGENT, "count": 0, "skipped": "no base dir"}

    paths = _transcript_paths(root)[:limit]
    count = 0
    for brain, path in paths:
        try:
            parsed = _parse_transcript(brain, path)
        except Exception:  # pragma: no cover - never crash a collection run
            continue
        if not parsed["messages"]:
            continue
        cwd = parsed["cwd"]
        project = (
            store.ensure_project(cwd)
            if cwd and os.path.isdir(cwd)
            else None
        )
        digest = common.extract_digest(
            parsed["messages"],
            cwd or None,
            fallback_title=brain.name,
        )
        updated = parsed["updated_at"] or None
        store.upsert_session_digest(
            agent=AGENT,
            session_id=parsed["session_id"] or brain.name,
            project_id=project["project_id"] if project else None,
            cwd=cwd,
            digest_source=str(path),
            updated_at=updated,
            **digest,
        )
        count += 1
    return {"agent": AGENT, "count": count, "scanned": len(paths)}