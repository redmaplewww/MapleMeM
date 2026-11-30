"""One-shot onboarding: detect agent configs, inject a controlled block, undo it.

Safety rules baked in:

* Every write is preceded by a ``<file>.bak.<timestamp>`` backup.
* Injection is idempotent — re-running never stacks a second block.
* Files we did not create are never deleted; only a file that ends up empty
  (i.e. it contained nothing but our block) is removed on uninstall.
* A missing agent directory is *not* created unless ``create_missing=True``.
"""

from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

MARKER_START = "<!-- shadow-memory:start -->"
MARKER_END = "<!-- shadow-memory:end -->"
_BLOCK_RX = re.compile(re.escape(MARKER_START) + r".*?" + re.escape(MARKER_END), re.S)

# agent -> config file (relative to home)
TARGETS: Dict[str, str] = {
    "claude-code": ".claude/CLAUDE.md",
    "codex": ".codex/AGENTS.md",
    "zcode": ".zcode/AGENTS.md",
    "antigravity": ".gemini/GEMINI.md",
}

SKILL_ROOTS: tuple[str, ...] = (
    ".agents/skills",
    ".claude/skills",
    ".codex/skills",
    ".gemini/config/skills",
    ".zcode/skills",
)
SKILL_NAME = "maplemem"
LEGACY_SKILL_NAMES: tuple[str, ...] = ("shadow-memory",)

AGENT_LABELS = {
    "claude-code": "Claude Code",
    "codex": "Codex CLI",
    "zcode": "ZCode",
    "antigravity": "Antigravity / Gemini",
}

BLOCK_BODY = """{start}
## Shadow Memory · MapleMem（0/1 跳渐进披露 · 禁盲搜 · 闲时自整理）
- 查历史结论/文档/坑点：先看 `AGENTS.md` 内联「模块速查」；一句够答直接回，需细节直接用原生 `Read` 读对应 `.agents/topics/<slug>.md`（禁起 `Bash ls/cat/find` 探 `.agents/`，溢出模块见 `.agents/MAP.md`）。
- 问「之前/当时」等历史结论且卡片已覆盖（含会话 ID 与已核验路径）时，直接据卡片作答并注明出处；仅当需核实现行代码变更时再定点 `Read` 源码。
- 记结论 `smem write -k decision "结论"`；置顶保护 `smem pin <短ID>`；改口 `--replace #<短ID>`；废弃 `smem forget <短ID>`；审候选 `smem review`；整理 `smem consolidate`（禁写密钥/手机号/邮箱）。
{end}"""


def block_text() -> str:
    return BLOCK_BODY.format(start=MARKER_START, end=MARKER_END)


def bundled_skill_text() -> str:
    """Return the canonical ``SKILL.md`` shipped with shadow-memory."""
    pkg_copy = Path(__file__).resolve().parent / "SKILL.md"
    repo_copy = Path(__file__).resolve().parents[1] / "skills" / SKILL_NAME / "SKILL.md"
    for candidate in (repo_copy, pkg_copy):
        if candidate.is_file():
            try:
                return candidate.read_text(encoding="utf-8")
            except OSError:
                continue
    return (
        f"---\nname: {SKILL_NAME}\n"
        "description: Cross-agent zero-dependency local shadow memory (MapleMeM).\n---\n\n"
        + block_text()
        + "\n"
    )


def sync_skills(
    dry_run: bool = True,
    *,
    home: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """Install/refresh ``shadow-memory/SKILL.md`` into existing host skill roots."""
    base = Path(home) if home else Path.home()
    content = bundled_skill_text().rstrip("\n") + "\n"
    synced: List[Dict[str, Any]] = []
    seen_real: set = set()
    for rel_root in SKILL_ROOTS:
        root_dir = base / rel_root
        if not root_dir.is_dir():
            continue
        try:
            real_key = os.path.normcase(os.path.realpath(str(root_dir)))
        except OSError:
            real_key = os.path.normcase(str(root_dir))
        if real_key in seen_real:
            continue
        seen_real.add(real_key)
        dest = root_dir / SKILL_NAME / "SKILL.md"
        existing = _read(dest) if dest.exists() else ""
        if not dry_run:
            for legacy in LEGACY_SKILL_NAMES:
                leg_file = root_dir / legacy / "SKILL.md"
                if leg_file.exists():
                    leg_file.unlink(missing_ok=True)
                    try:
                        if leg_file.parent.is_dir() and not any(leg_file.parent.iterdir()):
                            leg_file.parent.rmdir()
                    except OSError:
                        pass
        if existing == content:
            synced.append({"path": str(dest), "action": "unchanged", "changed": False})
            continue
        action = "update" if dest.exists() else "create"
        if not dry_run:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8", newline="\n")
        synced.append({"path": str(dest), "action": action, "changed": not dry_run})
    return synced


def uninstall_skills(
    dry_run: bool = True,
    *,
    home: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """Remove installed ``maplemem/SKILL.md`` (and legacy aliases) from host skill roots."""
    base = Path(home) if home else Path.home()
    removed: List[Dict[str, Any]] = []
    seen_real: set = set()
    for rel_root in SKILL_ROOTS:
        root_dir = base / rel_root
        if not root_dir.is_dir():
            continue
        try:
            real_key = os.path.normcase(os.path.realpath(str(root_dir)))
        except OSError:
            real_key = os.path.normcase(str(root_dir))
        if real_key in seen_real:
            continue
        seen_real.add(real_key)
        for sname in (SKILL_NAME, *LEGACY_SKILL_NAMES):
            dest = root_dir / sname / "SKILL.md"
            if not dest.exists():
                continue
            if not dry_run:
                dest.unlink(missing_ok=True)
                try:
                    if dest.parent.is_dir() and not any(dest.parent.iterdir()):
                        dest.parent.rmdir()
                except OSError:
                    pass
            removed.append({"path": str(dest), "action": "delete-skill", "changed": not dry_run})
    return removed


def _path_for(agent: str, home: Optional[Path]) -> Path:
    base = Path(home) if home else Path.home()
    return base / TARGETS[agent]


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""


def _backup(path: Path) -> Optional[str]:
    if not path.exists():
        return None
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dest = path.with_name(path.name + f".bak.{stamp}")
    n = 1
    while dest.exists():
        dest = path.with_name(path.name + f".bak.{stamp}-{n}")
        n += 1
    try:
        dest.write_bytes(path.read_bytes())
    except OSError:
        return None
    return str(dest)


def _count_sessions(store, agent: str) -> int:
    if store is None:
        return 0
    try:
        row = store._conn.execute(
            "SELECT COUNT(*) FROM session_digest WHERE agent=?", (agent,)
        ).fetchone()
        return int(row[0]) if row else 0
    except Exception:  # pragma: no cover
        return 0


def inspect_agents(store=None, home: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Report detection state for every supported agent."""
    out: List[Dict[str, Any]] = []
    for agent, rel in TARGETS.items():
        path = _path_for(agent, home)
        agent_dir = path.parent
        text = _read(path) if path.exists() else ""
        out.append(
            {
                "agent": agent,
                "label": AGENT_LABELS.get(agent, agent),
                "path": str(path),
                "rel_path": rel,
                "installed": agent_dir.exists(),
                "file_exists": path.exists(),
                "configured": bool(_BLOCK_RX.search(text)),
                "sessions_count": _count_sessions(store, agent),
            }
        )
    return out


def apply_init(
    dry_run: bool = True,
    *,
    create_missing: bool = False,
    home: Optional[Path] = None,
    agents: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Inject the controlled block into every detected agent config."""
    selected = agents or list(TARGETS)
    results: List[Dict[str, Any]] = []

    for agent in selected:
        if agent not in TARGETS:
            results.append({"agent": agent, "action": "unknown-agent", "changed": False})
            continue
        path = _path_for(agent, home)
        entry: Dict[str, Any] = {
            "agent": agent,
            "path": str(path),
            "changed": False,
            "backup": None,
            "action": "unchanged",
        }

        if not path.parent.exists() and not create_missing:
            entry["action"] = "skipped (agent not installed)"
            results.append(entry)
            continue

        existing = _read(path) if path.exists() else ""
        block = block_text()

        if _BLOCK_RX.search(existing):
            new_text = _BLOCK_RX.sub(lambda _m: block, existing, count=1)
        elif existing.strip():
            new_text = existing.rstrip("\n") + "\n\n" + block + "\n"
        else:
            new_text = block + "\n"

        if existing == new_text:
            results.append(entry)
            continue

        entry["action"] = "update" if existing.strip() else "create"
        if not dry_run:
            if path.exists():
                entry["backup"] = _backup(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(new_text, encoding="utf-8", newline="\n")
            entry["changed"] = True
        else:
            entry["preview"] = new_text
        results.append(entry)

    skills = sync_skills(dry_run=dry_run, home=home) if agents is None else []
    return {
        "dry_run": dry_run,
        "changed": sum(1 for r in results if r.get("changed") or (dry_run and r.get("preview"))),
        "results": results,
        "skills": skills,
    }


def apply_uninstall(
    dry_run: bool = True,
    *,
    home: Optional[Path] = None,
    agents: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Remove the controlled block, leaving no trace."""
    selected = agents or list(TARGETS)
    results: List[Dict[str, Any]] = []

    for agent in selected:
        if agent not in TARGETS:
            results.append({"agent": agent, "action": "unknown-agent", "changed": False})
            continue
        path = _path_for(agent, home)
        entry: Dict[str, Any] = {
            "agent": agent,
            "path": str(path),
            "changed": False,
            "backup": None,
            "action": "unchanged",
        }
        if not path.exists():
            entry["action"] = "skipped (no config file)"
            results.append(entry)
            continue
        existing = _read(path)
        if not _BLOCK_RX.search(existing):
            entry["action"] = "skipped (not configured)"
            results.append(entry)
            continue

        new_text = _BLOCK_RX.sub("", existing, count=1)
        new_text = re.sub(r"\n{3,}", "\n\n", new_text).strip("\n")
        entry["action"] = "delete-file" if not new_text.strip() else "remove-block"
        if not dry_run:
            entry["backup"] = _backup(path)
            if not new_text.strip():
                path.unlink()
            else:
                path.write_text(new_text + "\n", encoding="utf-8", newline="\n")
            entry["changed"] = True
        else:
            entry["preview"] = new_text
        results.append(entry)

    skills = uninstall_skills(dry_run=dry_run, home=home) if agents is None else []
    return {
        "dry_run": dry_run,
        "changed": sum(1 for r in results if r.get("changed") or (dry_run and "preview" in r)),
        "results": results,
        "skills": skills,
    }