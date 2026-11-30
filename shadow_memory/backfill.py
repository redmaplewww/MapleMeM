"""Deterministic history backfill, project attribution repair, and hygiene (P1 + P2).

Zero LLM calls, zero fabricated conclusions:
  * P1-1 / P1-2: repair orphan digests (project_id IS NULL) via longest registered
    root prefix; exclude Temp / AppData / UUID scratch workspaces from project map.
  * P1-3: clean cloud-sync conflict copies (``*.remote-*``) inside
    ``.agents/`` derivative trees.
  * P2-1: ``backfill_project_map`` — build a <=200-token global project map
    (name + root + recent activity + up to 3 top entry files) into ``scope='global'``.
  * P2-2: ``backfill_positions`` — extract top <=5 touched file paths per project
    from ``session_digest.touched_files`` into ``kind='fact', confidence=0.6``.
  * P2-3: ``archive_all_sessions`` — write monthly markdown archives for all valid
    projects so deep history is never trapped in SQLite.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .compiler import AGENTS_DIR, compile_project, estimate_tokens
from .store import Store

_UUID_NAME_RX = re.compile(
    r"^(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|"
    r"[0-9a-f]{32}|"
    r"\d{13}-[0-9a-f-]{8,}|"
    r"draft-[0-9a-f-]{8,}|"
    r"sandbox-[a-z0-9-]+)$",
    re.I,
)
_NOISE_PARTS = ("eval", "smoke", "blind", "pytest", "zcode-dispatch", "bench")
_REMOTE_CONFLICT_RX = re.compile(r"\.remote-[^\\/]+", re.I)
_BAD_POSITION_NAMES = {
    "node.js",
    "python.exe",
    "python3.exe",
    "cmd.exe",
    "powershell.exe",
    "pwsh.exe",
    "bash.exe",
    "git.exe",
}
_BAD_POSITION_SUBSTRS = ("://", "..", "`", "，", "。", "appdata/", "/temp/", "/.codex/", "/.claude/", "/.zcode/")

PROJECT_MAP_PREFIX = "全局项目地图："
POSITIONS_PREFIX = "高频入口文件："


def _norm(p: str) -> str:
    if not p:
        return ""
    try:
        return os.path.normcase(os.path.abspath(str(p))).rstrip("\\/")
    except OSError:
        return os.path.normcase(str(p)).rstrip("\\/")


def is_noise_project_path(root: str) -> bool:
    """Return True for temp dirs, AppData scratch dirs, UUID workspaces, or eval dirs."""
    if not root:
        return True
    norm = _norm(root)
    low = norm.replace("\\", "/").lower()

    temp_candidates = {
        _norm(c)
        for c in (
            tempfile.gettempdir(),
            "/tmp",
            "/var/tmp",
            os.environ.get("TEMP"),
            os.environ.get("TMP"),
        )
        if c
    }
    for td in temp_candidates:
        if td and (norm == td or norm.startswith(td + os.sep)):
            return True

    if "/appdata/" in low or "/.zcode/workspace/" in low or "/.gemini/antigravity/brain/" in low:
        return True

    parts = [seg for seg in low.split("/") if seg]
    if not parts:
        return True
    leaf = parts[-1]
    if _UUID_NAME_RX.match(leaf):
        return True
    for seg in parts[-3:]:
        if any(kw in seg for kw in _NOISE_PARTS):
            return True
    return False


def repair_orphan_digests(store: Store, *, prune_noise_projects: bool = False) -> Dict[str, Any]:
    """P1-1: bind ``project_id IS NULL`` digests to longest matching valid project root."""
    projects = [
        p
        for p in store.list_projects()
        if p.get("root") and not is_noise_project_path(p["root"])
    ]
    roots = sorted(
        [( _norm(p["root"]), p["project_id"]) for p in projects if _norm(p["root"])],
        key=lambda x: len(x[0]),
        reverse=True,
    )

    orphans = store._conn.execute(
        "SELECT session_key, cwd FROM session_digest WHERE project_id IS NULL OR project_id=''"
    ).fetchall()

    matched = 0
    unknown = 0
    with store._write_lock:
        for row in orphans:
            ck = _norm(row["cwd"] or "")
            pid = None
            if ck:
                for r_norm, r_pid in roots:
                    if ck == r_norm or ck.startswith(r_norm + os.sep):
                        pid = r_pid
                        break
            if pid:
                store._conn.execute(
                    "UPDATE session_digest SET project_id=? WHERE session_key=?",
                    (pid, row["session_key"]),
                )
                matched += 1
            else:
                store._conn.execute(
                    "UPDATE session_digest SET project_id='_unknown' WHERE session_key=?",
                    (row["session_key"],),
                )
                unknown += 1

        pruned = 0
        if prune_noise_projects:
            for p in store.list_projects():
                if is_noise_project_path(p.get("root") or "") and int(p.get("fact_count") or 0) == 0:
                    store._conn.execute(
                        "UPDATE session_digest SET project_id='_unknown' WHERE project_id=?",
                        (p["project_id"],),
                    )
                    store._conn.execute(
                        "DELETE FROM project WHERE project_id=?", (p["project_id"],)
                    )
                    pruned += 1

    return {
        "orphans_checked": len(orphans),
        "matched": matched,
        "unknown": unknown,
        "pruned_noise_projects": pruned,
    }


def clean_sync_conflicts(roots: Sequence[str | Path]) -> Dict[str, Any]:
    """P1-3: remove ``*.remote-*`` cloud-sync conflict copies inside ``.agents/``."""
    removed: List[str] = []
    errors: List[str] = []
    seen: set = set()
    for r in roots:
        agents = Path(r) / AGENTS_DIR
        key = _norm(str(agents))
        if not key or key in seen or not agents.is_dir():
            continue
        seen.add(key)
        for dirpath, _dirnames, filenames in os.walk(agents):
            for name in filenames:
                if _REMOTE_CONFLICT_RX.search(name):
                    fp = Path(dirpath) / name
                    try:
                        fp.unlink()
                        removed.append(str(fp))
                    except OSError as exc:
                        errors.append(f"{fp}: {exc}")
    return {"checked_roots": len(seen), "removed": len(removed), "files": removed[:50], "errors": errors}


def _is_clean_position_path(fp: str, root: str) -> bool:
    if not fp or len(fp) > 180:
        return False
    low = fp.lower()
    if low.startswith(".agents/") or _REMOTE_CONFLICT_RX.search(fp):
        return False
    if any(tok in low for tok in _BAD_POSITION_SUBSTRS):
        return False
    if Path(fp).name.lower() in _BAD_POSITION_NAMES:
        return False
    norm_root = _norm(root)
    if norm_root and _norm(fp) == norm_root:
        return False
    if os.path.isabs(fp) and not Path(fp).exists():
        return False
    return True


def _top_touched_files(store: Store, project_id: str, root: str, limit: int = 5) -> List[str]:
    sessions = store.list_sessions(project_id, limit=500)
    counter: Counter[str] = Counter()
    for s in sessions:
        for fp in s.get("touched_files") or []:
            fp = str(fp or "").strip().replace("\\", "/")
            if not _is_clean_position_path(fp, root):
                continue
            counter[fp] += 1
    return [path for path, _cnt in counter.most_common(limit)]


def backfill_project_map(
    store: Store,
    *,
    max_tokens: int = 200,
    max_projects: int = 20,
    include_nonexistent: bool = False,
) -> Dict[str, Any]:
    """P2-1: generate a <=200-token global project map fact into ``scope='global'``."""
    candidates = []
    for p in store.list_projects():
        root = p.get("root") or ""
        if is_noise_project_path(root):
            continue
        if not include_nonexistent and not Path(root).is_dir():
            continue
        candidates.append(p)

    # Sort by (session_count + fact_count*3) desc, then last_active desc
    candidates.sort(
        key=lambda p: (
            int(p.get("session_count") or 0) + int(p.get("fact_count") or 0) * 3,
            str(p.get("last_active") or ""),
        ),
        reverse=True,
    )

    entries: List[str] = []
    used = estimate_tokens(PROJECT_MAP_PREFIX)
    included = 0
    for p in candidates[:max_projects]:
        name = p.get("name") or Path(p["root"]).name
        root_disp = str(p["root"]).replace("\\", "/")
        seg = f"{name}={root_disp}"
        cost = estimate_tokens(seg) + 2
        if entries and used + cost > max_tokens:
            break
        entries.append(seg)
        used += cost
        included += 1

    if not entries:
        return {"ok": True, "included": 0, "skipped": True, "reason": "no valid projects"}

    content = PROJECT_MAP_PREFIX + " ; ".join(entries)
    # Supersede previous global project map if one already exists
    existing = [
        f
        for f in store.search_facts(scope="global", status="active", limit=100)
        if str(f.get("content") or "").startswith(PROJECT_MAP_PREFIX)
    ]
    prev_id = existing[0]["fact_id"] if existing else None
    if existing and existing[0]["content"] == content:
        return {
            "ok": True,
            "status": "unchanged",
            "fact_id": prev_id,
            "included": included,
            "est_tokens": estimate_tokens(content),
        }

    res = store.write_fact(
        content=content,
        project_id=None,
        scope="global",
        kind="fact",
        evidence=f"deterministic backfill from {len(candidates)} valid projects",
        confidence=0.7,
        source_agent="smem-backfill",
        supersedes_id=prev_id,
        force_new=True,
    )
    return {
        "ok": True,
        "status": res["status"],
        "fact_id": res["fact_id"],
        "short_id": res["short_id"],
        "included": included,
        "est_tokens": estimate_tokens(content),
    }


def backfill_positions(
    store: Store,
    *,
    project_id: Optional[str] = None,
    max_files: int = 5,
    include_nonexistent: bool = False,
) -> Dict[str, Any]:
    """P2-2: write top <=5 touched entry file paths per project (paths only, no conclusions)."""
    projects = (
        [store.get_project(project_id)]
        if project_id
        else store.list_projects()
    )
    created = 0
    updated = 0
    unchanged = 0
    skipped = 0
    items: List[Dict[str, Any]] = []

    for p in projects:
        if not p:
            continue
        root = p.get("root") or ""
        if is_noise_project_path(root):
            skipped += 1
            continue
        if not include_nonexistent and not Path(root).is_dir():
            skipped += 1
            continue
        top = _top_touched_files(store, p["project_id"], root, limit=max_files)
        if not top:
            skipped += 1
            continue
        content = POSITIONS_PREFIX + ", ".join(top)
        existing = [
            f
            for f in store.search_facts(project_id=p["project_id"], status="active", limit=100)
            if str(f.get("content") or "").startswith(POSITIONS_PREFIX)
        ]
        prev_id = existing[0]["fact_id"] if existing else None
        if existing and existing[0]["content"] == content:
            unchanged += 1
            continue
        res = store.write_fact(
            content=content,
            project_id=p["project_id"],
            scope="project",
            kind="fact",
            evidence="deterministic top touched_files from session_digest",
            confidence=0.6,
            source_agent="smem-backfill",
            supersedes_id=prev_id,
            force_new=True,
        )
        if prev_id:
            updated += 1
        else:
            created += 1
        items.append({"project": p.get("name"), "fact_id": res["fact_id"], "files": top})

    return {
        "ok": True,
        "created": created,
        "updated": updated,
        "unchanged": unchanged,
        "skipped": skipped,
        "items": items,
    }


def _ignore_file(db_path: str | Path) -> Path:
    return Path(db_path).parent / "ignored_projects.json"


def load_ignored_roots(db_path: str | Path) -> List[str]:
    fp = _ignore_file(db_path)
    if not fp.exists():
        return []
    try:
        data = json.loads(fp.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return [str(x).strip() for x in data if str(x).strip()]
    except (OSError, ValueError):
        pass
    return []


def save_ignored_roots(db_path: str | Path, roots: Sequence[str]) -> List[str]:
    seen: set = set()
    cleaned: List[str] = []
    for r in roots:
        n = _norm(str(r))
        if n and n not in seen:
            seen.add(n)
            cleaned.append(str(Path(str(r)).resolve()) if os.path.exists(str(r)) else str(r))
    fp = _ignore_file(db_path)
    fp.parent.mkdir(parents=True, exist_ok=True)
    fp.write_text(json.dumps(cleaned, ensure_ascii=False, indent=2), encoding="utf-8")
    return cleaned


def is_ignored_root(root: str | Path, db_path: str | Path) -> bool:
    nr = _norm(str(root))
    if not nr:
        return False
    for ig in load_ignored_roots(db_path):
        ni = _norm(ig)
        if ni and (nr == ni or nr.startswith(ni + os.sep)):
            return True
    return False


def _write_text_if_changed(path: Path, text: str) -> bool:
    try:
        if path.exists() and path.read_text(encoding="utf-8", errors="replace") == text:
            return False
    except OSError:  # pragma: no cover - defensive
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return True


def mirror_archive_catalog(root: Path, project_name: str) -> Dict[str, Any]:
    """Mirror ``sessions/archive/*.md`` into ``archives/`` and write ``CATALOG.md``.

    ``compiler`` owns the canonical monthly archives (``.agents/sessions/``);
    this deterministic companion keeps the documented top-level names
    ``.agents/archives/YYYY-MM.md`` + ``.agents/CATALOG.md`` in sync without
    changing the compile contract.
    """
    agents = Path(root) / AGENTS_DIR
    archive = agents / "sessions" / "archive"
    out_dir = agents / "archives"
    months = sorted(archive.glob("*.md")) if archive.is_dir() else []
    mirrored = 0
    for src in months:
        try:
            text = src.read_text(encoding="utf-8", errors="replace")
        except OSError:  # pragma: no cover - defensive
            continue
        if _write_text_if_changed(out_dir / src.name, text):
            mirrored += 1

    lines = [
        f"# 会话归档总目录 · {project_name}",
        "",
        "> 由 `smem archive --sessions` 生成；月度归档与语义索引一一对应。",
        "",
        "## 月度归档",
        "",
    ]
    if months:
        lines.extend(f"- [{src.stem}](archives/{src.name})" for src in months)
    else:
        lines.append("（暂无历史会话）")
    lines += ["", "## 语义索引", "", "- [sessions/index.md](sessions/index.md)"]
    catalog = "\n".join(lines) + "\n"
    catalog_changed = _write_text_if_changed(agents / "CATALOG.md", catalog)
    return {
        "months": len(months),
        "mirrored": mirrored,
        "catalog_changed": catalog_changed,
    }


def archive_all_sessions(
    store: Store, *, force_agents_sync: bool = False, sync_agents: bool = False
) -> Dict[str, Any]:
    """P2-3: compile monthly session archives for all valid existing projects."""
    compiled = 0
    total_sessions = 0
    skipped = 0
    catalog_files = 0
    mirrored_months = 0
    for p in store.list_projects():
        root = p.get("root") or ""
        if is_noise_project_path(root) or not Path(root).is_dir():
            skipped += 1
            continue
        out = compile_project(
            store, p, sync_agents=sync_agents, force_agents_sync=force_agents_sync
        )
        compiled += 1
        total_sessions += int(out.get("archived_sessions") or 0)
        meta = mirror_archive_catalog(
            Path(root), str(p.get("name") or Path(root).name)
        )
        mirrored_months += int(meta["months"])
        if meta["catalog_changed"]:
            catalog_files += 1
    return {
        "ok": True,
        "projects_compiled": compiled,
        "archived_sessions": total_sessions,
        "skipped": skipped,
        "catalog_files": catalog_files,
        "mirrored_months": mirrored_months,
    }
