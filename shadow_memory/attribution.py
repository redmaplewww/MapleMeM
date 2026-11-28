"""Attribute a memory write back to the agent session that produced it.

A bare ``smem write`` used to record ``source_agent="cli"`` and an empty
``source_session``, which makes the ledger unattributable.  The resolution is
layered, first hit wins per field:

1. explicit ``--agent`` / ``--session`` (API: ``source_agent`` / ``source_session``)
2. ``SMEM_AGENT`` / ``SMEM_SESSION`` environment variables
3. the newest session touched in the last 15 minutes whose recorded ``cwd`` is
   the write directory or one of its ancestors (collectors are reused, so
   zcode / claude-code / codex are all covered)
4. a caller-supplied fallback (``cli`` for the CLI, ``web`` for HTTP)

Step 3 only *reads* session metadata (SQLite row / transcript head); it never
opens the data directory of this service.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, Optional, Tuple

from .collectors import recent_sessions

ENV_AGENT = "SMEM_AGENT"
ENV_SESSION = "SMEM_SESSION"

RECENT_MINUTES = 15


def _norm(path: Optional[str]) -> str:
    if not path:
        return ""
    try:
        return os.path.normcase(os.path.abspath(str(path)))
    except (TypeError, ValueError):  # pragma: no cover - defensive
        return ""


def path_related(a: Optional[str], b: Optional[str]) -> bool:
    """True when the two paths are equal or one contains the other.

    "含祖先目录" matters because an agent session usually runs at the project
    root while the user/agent calls ``smem write`` from a subdirectory (and the
    reverse also happens when a session is rooted deeper than the invocation).
    """
    na, nb = _norm(a), _norm(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    sep = os.sep
    return na.startswith(nb.rstrip(sep) + sep) or nb.startswith(na.rstrip(sep) + sep)


def _discover(cwd: str, home: Optional[Path], minutes: int) -> Optional[Dict[str, str]]:
    if not cwd:
        return None
    try:
        sessions = recent_sessions(home=home, minutes=minutes)
    except Exception:  # pragma: no cover - attribution must never break a write
        return None
    for session in sessions:  # already newest-first
        if path_related(session.get("cwd"), cwd):
            return {
                "agent": str(session.get("agent") or ""),
                "session_id": str(session.get("session_id") or ""),
            }
    return None


def resolve_source(
    *,
    agent: Optional[str] = None,
    session: Optional[str] = None,
    cwd: Optional[str] = None,
    home: Optional[Path] = None,
    fallback: str = "cli",
    minutes: int = RECENT_MINUTES,
) -> Tuple[str, str]:
    """Return ``(source_agent, source_session)`` following the layer order."""
    agent = str(agent or "").strip()
    session = str(session or "").strip()
    env_agent = os.environ.get(ENV_AGENT, "").strip()
    env_session = os.environ.get(ENV_SESSION, "").strip()

    discovered: Optional[Dict[str, str]] = None
    if not (agent and session) and not (env_agent and env_session):
        discovered = _discover(str(cwd or ""), home, minutes)

    resolved_agent = (
        agent
        or env_agent
        or (discovered or {}).get("agent", "")
        or fallback
    )
    resolved_session = (
        session
        or env_session
        or (discovered or {}).get("session_id", "")
    )
    return resolved_agent, resolved_session
