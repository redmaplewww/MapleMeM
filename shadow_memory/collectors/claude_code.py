"""Collector: Claude Code session transcripts (``~/.claude/projects/**/*.jsonl``)."""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..store import iso
from . import common

AGENT = "claude-code"


def default_base() -> Path:
    return Path.home() / ".claude" / "projects"


def _iter_messages(path: Path) -> Dict[str, Any]:
    """Parse one transcript file into ``{meta, messages}``."""
    cwd: Optional[str] = None
    session_id = path.stem
    messages: List[Dict[str, Any]] = []
    summary_line = ""

    for obj in common.iter_jsonl(path):
        otype = obj.get("type")
        if obj.get("cwd") and not cwd:
            cwd = obj["cwd"]
        if obj.get("sessionId"):
            session_id = obj["sessionId"]
        if otype == "summary" and obj.get("summary"):
            summary_line = obj["summary"]
            continue
        if otype in ("user", "assistant"):
            msg = obj.get("message")
            if isinstance(msg, dict):
                role = msg.get("role") or otype
                messages.append(
                    {
                        "role": role,
                        "content": msg.get("content"),
                        "ts": obj.get("timestamp"),
                    }
                )
            elif isinstance(obj.get("content"), (str, list)):
                messages.append(
                    {"role": otype, "content": obj.get("content"), "ts": obj.get("timestamp")}
                )

    return {"cwd": cwd, "session_id": session_id, "messages": messages, "summary": summary_line}


def _peek_meta(path: Path, default_sid: str, *, max_lines: int = 50) -> Dict[str, str]:
    """Read only the head of a transcript: ``cwd`` / ``sessionId`` appear early."""
    cwd, sid = "", default_sid
    seen = 0
    for obj in common.iter_jsonl(path):
        seen += 1
        if obj.get("cwd") and not cwd:
            cwd = str(obj["cwd"])
        if obj.get("sessionId"):
            sid = str(obj["sessionId"])
        if seen >= max_lines or (cwd and sid != default_sid):
            break
    return {"cwd": cwd, "session_id": sid}


def recent_sessions(
    base: Optional[Path] = None,
    *,
    since_epoch: float,
    limit: int = 50,
) -> List[Dict[str, Any]]:
    """Transcripts written at/after ``since_epoch`` (newest first).

    Only file metadata is read for the walk; the head of a candidate file is
    parsed to recover ``cwd`` and ``sessionId``.
    """
    root = Path(base) if base else default_base()
    if not root.exists():
        return []
    files: List[tuple] = []
    for dirpath, _dirs, names in os.walk(root):
        for name in names:
            if not name.endswith(".jsonl"):
                continue
            path = Path(dirpath) / name
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            if mtime >= since_epoch:
                files.append((mtime, path))
    files.sort(key=lambda item: item[0], reverse=True)

    out: List[Dict[str, Any]] = []
    for mtime, path in files[:limit]:
        meta = _peek_meta(path, path.stem)
        out.append(
            {
                "agent": AGENT,
                "session_id": meta["session_id"],
                "cwd": meta["cwd"],
                "updated_at": iso(datetime.fromtimestamp(mtime, tz=timezone.utc)),
                "epoch": mtime,
            }
        )
    return out


def collect(store, home: Optional[Path] = None, *, limit: int = 400) -> Dict[str, Any]:
    base = Path(home) if home else default_base()
    if not base.exists():
        return {"agent": AGENT, "count": 0, "skipped": "no base dir"}

    files: List[Path] = []
    for root, _dirs, names in os.walk(base):
        for n in names:
            if n.endswith(".jsonl"):
                files.append(Path(root) / n)
    files.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)

    count = 0
    for path in files[:limit]:
        try:
            parsed = _iter_messages(path)
        except Exception:  # pragma: no cover - never crash a collection run
            continue
        if not parsed["messages"]:
            continue
        cwd = parsed["cwd"] or ""
        project = store.ensure_project(cwd) if cwd and os.path.isdir(cwd) else None
        project_id = project["project_id"] if project else None
        digest = common.extract_digest(
            parsed["messages"], cwd or None, fallback_title=parsed["summary"] or path.stem
        )
        try:
            updated = iso(datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc))
        except OSError:
            updated = None
        store.upsert_session_digest(
            agent=AGENT,
            session_id=parsed["session_id"] or path.stem,
            project_id=project_id,
            cwd=cwd,
            digest_source=str(path),
            updated_at=updated,
            **digest,
        )
        count += 1
    return {"agent": AGENT, "count": count, "scanned": len(files)}