"""Zero-token ingest of host-native memory cards (ZCode / Codex).

The host agents already paid tokens to distil these cards, so shadow-memory
must never re-distil the same session.  This module only reads text, parses a
small frontmatter subset by hand (no ``pyyaml``) and returns normalised
entries; attribution is strict — a card that cannot be pinned to exactly one
registered project is skipped rather than guessed.
"""

from __future__ import annotations

import functools
import os
import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .collectors import common as ccommon
from .store import Store, safe_slug

SOURCE_KIND_ZCODE = "native_zcode"
SOURCE_KIND_CODEX = "native_codex"

_INDEX_LINE_RX = re.compile(
    r"^\s*-\s+\[([^\]]+)\]\(([^)]+)\)\s*(?:[—–-]{1,2})\s*(.+?)\s*$"
)
# nested YAML (one level) is enough for ``metadata.originSessionId``
_FM_LINE_RX = re.compile(r"^(\s*)([A-Za-z0-9_\-]+)\s*:\s*(.*)$")
_APPLIES_CWD_RX = re.compile(r"cwd\s*=\s*([^;]+)")
_TASK_GROUP_RX = re.compile(r"(?m)^#\s*Task Group:\s*(.+?)\s*$")


# --- helpers -----------------------------------------------------------------


def parse_frontmatter(text: str) -> Tuple[Dict[str, str], str]:
    """Return ``(meta, body)`` for a leading ``---`` frontmatter block."""
    t = (text or "").lstrip("\ufeff")
    lines = t.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, t.strip()
    meta: Dict[str, str] = {}
    end: Optional[int] = None
    for i in range(1, len(lines)):
        line = lines[i]
        if line.strip() == "---":
            end = i
            break
        m = _FM_LINE_RX.match(line)
        if not m:
            continue
        indent, key, value = m.group(1), m.group(2), m.group(3).strip()
        value = value.strip("\"'")
        if not value:
            continue  # parent key such as ``metadata:``
        # top-level keys win over nested duplicates
        if indent:
            meta.setdefault(key, value)
        else:
            meta[key] = value
    if end is None:
        return {}, t.strip()
    return meta, "\n".join(lines[end + 1 :]).strip()


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _first_meaningful_line(body: str, limit: int = 140) -> str:
    for line in (body or "").splitlines():
        text = line.strip().lstrip("#").strip()
        text = re.sub(r"^[-*+]\s+", "", text)
        if text:
            return text[:limit]
    return ""


@functools.lru_cache(maxsize=4096)
def _norm_root(value: str) -> str:
    cleaned = re.sub(r"^\\\\\?\\", "", str(value or "").strip())
    try:
        return os.path.normcase(os.path.realpath(cleaned)).rstrip("\\/")
    except OSError:  # pragma: no cover - defensive
        return os.path.normcase(cleaned).rstrip("\\/")


def _inside(child: str, root: str) -> bool:
    return child == root or child.startswith(root + os.sep) or child.startswith(root + "/")


def match_project_by_cwd(
    projects: Sequence[Dict[str, Any]], cwd: Optional[str]
) -> Optional[str]:
    """Longest registered root that contains ``cwd`` → project_id."""
    if not cwd:
        return None
    child = _norm_root(cwd)
    best: Optional[Tuple[int, str]] = None
    for p in projects:
        root = _norm_root(p.get("root") or "")
        if not root or not _inside(child, root):
            continue
        if best is None or len(root) > best[0]:
            best = (len(root), p["project_id"])
    return best[1] if best else None


def _paths_in_text(text: str) -> str:
    return (text or "").replace("\\", "/").lower()


def match_project_by_text(
    projects: Sequence[Dict[str, Any]], text: str
) -> Optional[str]:
    """Unique project whose absolute root literally appears in ``text``."""
    low = _paths_in_text(text)
    hits = set()
    for p in projects:
        root = str(p.get("root") or "")
        if len(root) < 4:
            continue
        for variant in {root, root.replace("\\", "/")}:
            if variant.lower() in low:
                hits.add(p["project_id"])
                break
    return hits.pop() if len(hits) == 1 else None


# --- ZCode natives -----------------------------------------------------------


def _parse_memory_index(path: Path) -> Dict[str, Tuple[str, str]]:
    """``- [title](card.md) — conclusion`` → ``{card.md: (title, conclusion)}``."""
    out: Dict[str, Tuple[str, str]] = {}
    for line in _read(path).splitlines():
        m = _INDEX_LINE_RX.match(line)
        if not m:
            continue
        title, filename, one_liner = (x.strip() for x in m.groups())
        filename = filename.rsplit("/", 1)[-1].strip()
        if filename and filename.lower() != "memory.md":
            out[filename] = (title, one_liner)
    return out


def _zcode_db_cwd_map(home: Optional[Path]) -> Dict[str, str]:
    base = Path(home) if home else Path.home()
    db = base / ".zcode" / "cli" / "db" / "db.sqlite"
    if not db.exists():
        return {}
    try:
        conn = sqlite3.connect(
            "file:" + db.as_posix() + "?mode=ro", uri=True, timeout=5.0
        )
        conn.execute("PRAGMA query_only=ON")
        try:
            rows = conn.execute(
                "SELECT id, directory FROM session WHERE COALESCE(directory,'')<>''"
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:  # pragma: no cover - defensive
        return {}
    return {str(r[0]): str(r[1]) for r in rows if r[0] and r[1]}


def _resolve_origin_cwd(
    store: Store, db_map: Dict[str, str], session_id: str
) -> Optional[str]:
    for cwd in store.session_cwds(session_id):
        if cwd:
            return cwd
    return db_map.get(session_id)


def ingest_zcode_memories(
    store: Store,
    *,
    home: Optional[Path] = None,
    project_id: Optional[str] = None,
    project_root: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Read ``<home>/.zcode/cli/memories/projects/*/memory/*.md``.

    Returns normalised entries; nothing is written to the database here.
    """
    base = Path(home) if home else Path.home()
    projects = store.list_projects()
    target_pid = project_id
    if project_root:
        target_pid = store.ensure_project(str(project_root))["project_id"]
        projects = store.list_projects()

    root = base / ".zcode" / "cli" / "memories" / "projects"
    if not root.exists():
        return []

    db_map = _zcode_db_cwd_map(home)
    entries: List[Dict[str, Any]] = []
    for mem_root in sorted(p for p in root.iterdir() if p.is_dir()):
        memory_dir = mem_root / "memory"
        if not memory_dir.is_dir():
            continue
        index = _parse_memory_index(memory_dir / "MEMORY.md")
        for card_path in sorted(memory_dir.glob("*.md")):
            if card_path.name.lower() == "memory.md":
                continue
            meta, body = parse_frontmatter(_read(card_path))
            origin = (meta.get("originSessionId") or "").strip()
            resolved_cwd = ""
            if origin:
                resolved_cwd = _resolve_origin_cwd(store, db_map, origin) or ""
            pid = match_project_by_cwd(projects, resolved_cwd) if resolved_cwd else None
            if pid is None:
                # fall back to an explicit absolute root inside the card body
                pid = match_project_by_text(projects, body)
            if pid is None:
                continue  # cannot attribute uniquely → never guess
            if target_pid and pid != target_pid:
                continue

            name = (meta.get("name") or card_path.stem).strip()
            idx_title, idx_one_liner = index.get(card_path.name, ("", ""))
            title = idx_title or name or card_path.stem
            one_liner = (
                idx_one_liner
                or (meta.get("description") or "").strip()
                or _first_meaningful_line(body)
            )
            if not one_liner:
                continue
            entries.append(
                {
                    "slug": safe_slug(name or card_path.stem),
                    "title": title,
                    "one_liner": one_liner,
                    "body_md": body,
                    "origin_session_id": origin,
                    "source_path": str(card_path),
                    "source_kind": SOURCE_KIND_ZCODE,
                    "project_id": pid,
                    "key_files": ccommon.extract_paths(body, limit=8),
                }
            )
    return entries


# --- Codex natives -----------------------------------------------------------


def _split_codex_groups(text: str) -> List[Tuple[str, str]]:
    matches = list(_TASK_GROUP_RX.finditer(text or ""))
    out: List[Tuple[str, str]] = []
    for i, m in enumerate(matches):
        title = m.group(1).strip()
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        out.append((title, text[start:end].strip()))
    return out


def _strip_meta_lines(body: str) -> str:
    lines = []
    for line in body.splitlines():
        if re.match(r"(?i)^\s*(scope|applies_to)\s*:", line):
            continue
        lines.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _codex_one_liner(title: str, body: str) -> str:
    m = re.search(r"(?im)^\s*scope\s*:\s*(.+)$", body)
    if m:
        return m.group(1).strip()[:200]
    if " / " in title:
        return title.split(" / ", 1)[1].strip()[:200]
    return title[:200]


def ingest_codex_memories(
    store: Store,
    *,
    home: Optional[Path] = None,
    project_id: Optional[str] = None,
    project_root: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Read ``<home>/.codex/memories/MEMORY.md`` task groups."""
    base = Path(home) if home else Path.home()
    path = base / ".codex" / "memories" / "MEMORY.md"
    if not path.exists():
        return []
    projects = store.list_projects()
    target_pid = project_id
    if project_root:
        target_pid = store.ensure_project(str(project_root))["project_id"]
        projects = store.list_projects()

    entries: List[Dict[str, Any]] = []
    for title, body in _split_codex_groups(_read(path)):
        pid: Optional[str] = None
        m = _APPLIES_CWD_RX.search(body)
        if m:
            pid = match_project_by_cwd(projects, m.group(1).strip())
        if pid is None:
            pid = match_project_by_text(projects, body)
        if pid is None and " / " in title:
            prefix = title.split(" / ", 1)[0].strip().lower()
            hits = {
                p["project_id"]
                for p in projects
                if str(p.get("name") or "").strip().lower() == prefix
            }
            pid = hits.pop() if len(hits) == 1 else None
        if pid is None:
            continue
        if target_pid and pid != target_pid:
            continue

        one_liner = _codex_one_liner(title, body)
        if not one_liner:
            continue
        entries.append(
            {
                "slug": safe_slug(title[:80]),
                "title": title,
                "one_liner": one_liner,
                "body_md": _strip_meta_lines(body),
                "origin_session_id": "",
                "source_path": str(path),
                "source_kind": SOURCE_KIND_CODEX,
                "project_id": pid,
                "key_files": ccommon.extract_paths(body, limit=8),
            }
        )
    return entries


_ROLLOUT_HEADER_RX = re.compile(r"^(thread_id|updated_at|rollout_path|cwd)\s*:\s*(.+)$")


def ingest_codex_rollout_summaries(
    store: Store,
    *,
    home: Optional[Path] = None,
    project_id: Optional[str] = None,
    project_root: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Read ``<home>/.codex/memories/rollout_summaries/*.md`` (zero-token reuse)."""
    base = Path(home) if home else Path.home()
    sdir = base / ".codex" / "memories" / "rollout_summaries"
    if not sdir.is_dir():
        return []
    projects = store.list_projects()
    target_pid = project_id
    if project_root:
        target_pid = store.ensure_project(str(project_root))["project_id"]
        projects = store.list_projects()

    entries: List[Dict[str, Any]] = []
    for spath in sorted(sdir.glob("*.md")):
        raw = _read(spath)
        if not raw.strip():
            continue
        lines = raw.splitlines()
        hdr: Dict[str, str] = {}
        body_start = 0
        for idx, ln in enumerate(lines[:12]):
            s = ln.strip()
            if not s:
                if hdr:
                    body_start = idx + 1
                    break
                continue
            m = _ROLLOUT_HEADER_RX.match(s)
            if m:
                hdr[m.group(1)] = m.group(2).strip()
                body_start = idx + 1
            else:
                break
        body_raw = "\n".join(lines[body_start:]).strip()
        cwd = hdr.get("cwd") or ""
        pid = match_project_by_cwd(projects, cwd) if cwd else None
        if pid is None:
            pid = match_project_by_text(projects, body_raw)
        if pid is None:
            continue
        if target_pid and pid != target_pid:
            continue

        thread_id = hdr.get("thread_id") or ""
        title = ""
        for ln in body_raw.splitlines():
            if ln.startswith("# "):
                title = ln[2:].strip()
                break
        title = (title or spath.stem)[:120]
        one_liner = _first_meaningful_line(body_raw, limit=160) or title
        slug_seed = f"codex-{thread_id[:8]}-{title[:40]}" if thread_id else spath.stem
        entries.append(
            {
                "slug": safe_slug(slug_seed),
                "title": title[:60],
                "one_liner": one_liner,
                "body_md": body_raw,
                "origin_session_id": thread_id,
                "source_path": str(spath),
                "source_kind": SOURCE_KIND_CODEX,
                "project_id": pid,
                "key_files": ccommon.extract_paths(body_raw, limit=8),
            }
        )
    return entries


def ingest_all_native(
    store: Store,
    *,
    home: Optional[Path] = None,
    project_id: Optional[str] = None,
    project_root: Optional[str] = None,
) -> Dict[str, Any]:
    """All native sources (ZCode cards + Codex MEMORY.md + Codex rollout_summaries)."""
    zcode = ingest_zcode_memories(
        store, home=home, project_id=project_id, project_root=project_root
    )
    codex_groups = ingest_codex_memories(
        store, home=home, project_id=project_id, project_root=project_root
    )
    codex_rollouts = ingest_codex_rollout_summaries(
        store, home=home, project_id=project_id, project_root=project_root
    )
    codex = codex_groups + codex_rollouts
    seen = set()
    entries: List[Dict[str, Any]] = []
    for entry in zcode + codex:
        key = (entry["source_kind"], entry["slug"])
        if key in seen:
            continue
        seen.add(key)
        entries.append(entry)
    return {"zcode": zcode, "codex": codex, "entries": entries, "total": len(entries)}
