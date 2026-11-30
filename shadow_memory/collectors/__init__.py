"""Collector dispatcher.

``collect_all(conn)`` runs every available collector and returns a per-agent
report.  Individual collector failures are captured, never propagated, so one
broken transcript directory cannot stop a sync.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import antigravity, claude_code, codex, common, zcode

__all__ = [
    "collect_all",
    "recent_sessions",
    "common",
    "antigravity",
    "claude_code",
    "codex",
    "zcode",
]

COLLECTORS = (
    ("claude-code", claude_code.collect),
    ("codex", codex.collect),
    ("zcode", zcode.collect),
    ("antigravity", antigravity.collect),
)


def recent_sessions(
    *,
    home: Optional[Path] = None,
    minutes: int = 15,
    limit: int = 50,
) -> List[Dict[str, Any]]:
    """Sessions updated in the last ``minutes``, newest first, all agents.

    This is the "which conversation is running right now?" primitive used to
    attribute a bare ``smem write`` back to an agent session.  ``home`` mirrors
    :func:`collect_all`: it is the parent of the dot-directories, so tests can
    point at a tmp tree instead of the real user profile.
    """
    since = time.time() - max(1, int(minutes)) * 60
    base = Path(home) if home else None
    if base is None:
        probes = (
            lambda: antigravity.recent_sessions(since_epoch=since, limit=limit),
            lambda: claude_code.recent_sessions(since_epoch=since, limit=limit),
            lambda: codex.recent_sessions(since_epoch=since, limit=limit),
            lambda: zcode.recent_sessions(since_epoch=since, limit=limit),
        )
    else:
        probes = (
            lambda: antigravity.recent_sessions(
                base / ".gemini" / "antigravity" / "brain",
                since_epoch=since,
                limit=limit,
            ),
            lambda: claude_code.recent_sessions(
                base / ".claude" / "projects", since_epoch=since, limit=limit
            ),
            lambda: codex.recent_sessions(
                base / ".codex" / "sessions", since_epoch=since, limit=limit
            ),
            lambda: zcode.recent_sessions(
                base / ".zcode" / "cli" / "db" / "db.sqlite",
                since_epoch=since,
                limit=limit,
            ),
        )

    out: List[Dict[str, Any]] = []
    for probe in probes:
        try:
            out.extend(probe())
        except Exception:  # pragma: no cover - one broken source never breaks writes
            continue
    out.sort(key=lambda s: float(s.get("epoch") or 0), reverse=True)
    return out[:limit]


def collect_all(store, *, home: Optional[Path] = None, limit: int = 400) -> Dict[str, Any]:
    """Run all collectors.

    ``home``, when given, is used as the *parent* of each agent's dot-directory
    (handy for tests: pass a tmp dir containing ``.claude`` / ``.codex`` /
    ``.zcode``).  With ``home=None`` each collector uses the real user paths.
    """
    report: Dict[str, Any] = {"agents": {}, "total": 0}
    for name, fn in COLLECTORS:
        try:
            if home is not None:
                base = _override_base(name, Path(home))
                result = fn(store, base, limit=limit)
            else:
                result = fn(store, limit=limit)
        except Exception as exc:  # pragma: no cover - defensive
            result = {"agent": name, "count": 0, "error": f"{type(exc).__name__}: {exc}"}
        report["agents"][name] = result
        report["total"] += int(result.get("count") or 0)
    return report


def _override_base(name: str, home: Path) -> Path:
    if name == "claude-code":
        return home / ".claude" / "projects"
    if name == "codex":
        return home / ".codex" / "sessions"
    if name == "zcode":
        return home / ".zcode" / "cli" / "db" / "db.sqlite"
    if name == "antigravity":
        return home / ".gemini" / "antigravity" / "brain"
    return home