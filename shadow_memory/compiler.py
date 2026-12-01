"""Shadow memory compiler.

Turns the SQLite ledger into small, always-cheap text files that an agent can
read on every turn:

    .agents/MEMORY.md           the 450-token index (hard priorities, newest handoff)
    .agents/decisions.md        full ledger with real fact ids + evidence
    .agents/LIVE_PULSE.md       30-minute live activity, real totals
    .agents/sessions/s_<8hex>.md one card per cross-agent session
    .agents/sessions/latest.md  the most recent 15 cards
    .agents/inbox.processed.jsonl  redacted archive of consumed inbox lines

Two invariants that matter more than features:

* **Never truncate a line mid-sentence.**  The budget allocator drops whole
  low-priority blocks instead of cutting text.
* **Cache safety.**  While a session is actively running (< 180 s), the
  ``AGENTS.md`` block is *not* rewritten, so a host agent's prompt cache is not
  invalidated mid-conversation.  Identical content never touches ``mtime``.
"""

from __future__ import annotations

import json
import math
import os
import re
import stat
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

from .redact import redact
from .store import Store, age_seconds, iso

AGENTS_DIR = ".agents"
DEFAULT_INDEX_BUDGET = 450
ACTIVE_WINDOW_SECONDS = 180
PULSE_WINDOW_SECONDS = 30 * 60
RUNNING_WINDOW_SECONDS = 3 * 60
MAX_SESSIONS_IN_INDEX = 5
MIN_SESSIONS_IN_INDEX = 3
MAX_SESSION_CARDS = 15
INBOX_ARCHIVE_LIMIT = 200

BLOCK_START = "<!-- shadow-memory-index:start -->"
BLOCK_END = "<!-- shadow-memory-index:end -->"
_BLOCK_RX = re.compile(re.escape(BLOCK_START) + r".*?" + re.escape(BLOCK_END), re.S)

_CJK_RX = re.compile(
    "[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]"
)

_KIND_RANK = {
    "constraint": 0,
    "redline": 0,
    "禁止": 0,
    "decision": 1,
    "decided": 1,
    "preference": 2,
    "handoff": 3,
    "todo": 4,
    "fact": 5,
    "note": 6,
}


# --- primitives --------------------------------------------------------------


def estimate_tokens(text: str) -> int:
    """Rough but stable token estimate: 1 per Han char, 0.28 per other char."""
    if not text:
        return 0
    cjk = 0
    for ch in text:
        if _CJK_RX.match(ch):
            cjk += 1
    other = len(text) - cjk
    return int(math.ceil(cjk * 1.0 + other * 0.28))


def short_id(fact_id: str) -> str:
    return "#" + (fact_id or "")[:6]


def _one_line(text: str) -> str:
    return re.sub(r"\s*\n\s*", " ⏎ ", (text or "").strip())


def _ago(seconds: float) -> str:
    if seconds is None or seconds == float("inf"):
        return "—"
    s = int(max(0, seconds))
    if s < 60:
        return "刚刚"
    if s < 3600:
        return f"{s // 60}m"
    if s < 86400:
        return f"{s // 3600}h"
    return f"{s // 86400}d"


def _state(age: float) -> str:
    return "[RUNNING]" if age <= RUNNING_WINDOW_SECONDS else "[RECENT]"


def _write_if_changed(path: Path, content: str) -> bool:
    """Write only when bytes differ — keeps mtime stable for cache friendliness."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if path.exists():
            with path.open("r", encoding="utf-8", newline="") as fh:
                if fh.read() == content:
                    return False
    except (OSError, UnicodeDecodeError):
        pass
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(content)
    return True


# --- project resolution ------------------------------------------------------


def _resolve_project(store: Store, project) -> Dict[str, Any]:
    if isinstance(project, dict):
        return project
    if project is None:
        raise ValueError("project required")
    return store.ensure_project(str(project))


# --- data gathering ----------------------------------------------------------


def _rank_facts(facts: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    def key(f: Dict[str, Any]):
        rank = _KIND_RANK.get(str(f.get("kind") or "").lower(), 5)
        return (
            -int(f.get("pinned") or 0),
            -int(f.get("user_authored") or 0),
            rank,
            -float(f.get("confidence") or 0.0),
            -len(f.get("content") or ""),
        )

    return sorted(facts, key=key)


def _pulse(store: Store, project_id: Optional[str]) -> Dict[str, Any]:
    sessions = store.list_sessions(project_id, limit=5000)
    window = [s for s in sessions if (s.get("age_seconds") or 0) <= PULSE_WINDOW_SECONDS]
    running = [s for s in window if (s.get("age_seconds") or 0) <= RUNNING_WINDOW_SECONDS]
    return {
        "total_recent": len(window),
        "running": len(running),
        "shown": window[:10],
        "sessions": sessions,
    }


def _split_global_and_project(
    facts: Sequence[Dict[str, Any]],
) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    global_facts = [f for f in facts if str(f.get("scope") or "").lower() == "global"]
    proj_facts = [f for f in facts if str(f.get("scope") or "").lower() != "global"]
    return _rank_facts(global_facts), _rank_facts(proj_facts)


# --- renderers ---------------------------------------------------------------

def render_index(
    project: Dict[str, Any],
    facts: Sequence[Dict[str, Any]],
    pulse: Dict[str, Any],
    *,
    budget: int = DEFAULT_INDEX_BUDGET,
    global_facts: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Compose ``MEMORY.md`` honouring ``budget`` without cutting any line."""
    name = project.get("name") or project.get("root") or "project"
    g_in_facts, proj_ranked = _split_global_and_project(facts)
    if global_facts is not None:
        seen_ids = {f.get("fact_id") for f in g_in_facts}
        merged_g = list(g_in_facts) + [
            f for f in global_facts if f.get("fact_id") not in seen_ids
        ]
        global_ranked = _rank_facts(merged_g)
    else:
        global_ranked = g_in_facts

    header = [
        f"# Shadow Memory · {name}",
        "> 自动生成的跨 Agent 记忆索引，请勿手改。写入用 `smem write`，改口用 `--replace #<id>`。",
        "",
    ]

    # --- P0-1: Global constraints / project map before project Top 3
    global_lines: List[str] = []
    if global_ranked:
        g_pool = [f for f in global_ranked if len(_one_line(f.get("content") or "")) <= 240]
        g_pool += [f for f in global_ranked if f not in g_pool]
        global_lines = ["## 全局红线"]
        for f in g_pool[:3]:
            global_lines.append(
                f"- {short_id(f['fact_id'])} [{f.get('kind')}] {_one_line(f['content'])}"
            )
        global_lines.append("")

    # --- Top 3: pinned/hand-written entries always get a slot; otherwise
    # prefer short, high-priority project facts so every line stays complete.
    priority_pool = [
        f for f in proj_ranked
        if int(f.get("pinned") or 0) or int(f.get("user_authored") or 0)
    ]
    top_pool = list(priority_pool)
    top_pool += [
        f for f in proj_ranked
        if f not in top_pool and len(_one_line(f.get("content") or "")) <= 200
    ]
    top_pool += [f for f in proj_ranked if f not in top_pool]
    top3 = top_pool[:3]
    top_lines = ["## 红线 · Top 3"]
    for f in top3:
        top_lines.append(f"- {short_id(f['fact_id'])} [{f.get('kind')}] {_one_line(f['content'])}")
    if not top3 and not global_lines:
        top_lines.append("- （暂无记忆，先用 `smem write -k decision \"...\"` 记一条）")
    elif not top3:
        top_lines.append("- （本项目暂无专属记忆，已载入全局红线）")
    top_lines.append("")

    # --- P0-2: handoff — never pollute with an in-progress session's outcome
    handoff_lines: List[str] = []
    handoffs = [f for f in proj_ranked if str(f.get("kind") or "").lower() in ("handoff", "todo")]
    if handoffs:
        h = handoffs[0]
        handoff_lines = ["## 最新交接", f"- {short_id(h['fact_id'])} {_one_line(h['content'])}", ""]
    else:
        for cand in (pulse["sessions"] or []):
            age = cand.get("age_seconds")
            if age is None or age <= RUNNING_WINDOW_SECONDS:
                continue
            nxt = (cand.get("next_steps") or "").strip()
            if nxt:
                handoff_lines = [
                    "## 最新交接",
                    f"- {_one_line(nxt)[:200]}（{cand.get('agent')} · {_ago(age)}前）",
                    "",
                ]
                break

    # --- recent sessions (up to 5, titles complete; link to archive when > 15)
    sess_lines: List[str] = []
    all_sessions = pulse["sessions"] or []
    chosen = all_sessions[:MAX_SESSIONS_IN_INDEX]
    if len(chosen) >= MIN_SESSIONS_IN_INDEX:
        sess_lines = ["## 最近会话"]
        for s in chosen:
            title = s.get("clean_title") or "(未命名会话)"
            sess_lines.append(
                f"- {_state(s.get('age_seconds'))} {title} · {s.get('agent')} · {_ago(s.get('age_seconds'))}"
            )
        if len(all_sessions) > MAX_SESSION_CARDS:
            sess_lines.append(
                f"- 共 {len(all_sessions)} 条历史会话，全量按月归档见 `sessions/index.md`"
            )
        sess_lines.append("")

    # --- pulse summary (lowest priority)
    pulse_lines = [
        "## 现场脉冲",
        f"- 30 分钟内活跃会话 {pulse['total_recent']} 条（RUNNING {pulse['running']}）· 详见 LIVE_PULSE.md",
        "",
    ]

    blocks = [
        ("header", header, True),
        ("global", global_lines, True),
        ("top3", top_lines, True),
        ("handoff", handoff_lines, False),
        ("sessions", sess_lines, True),
        ("pulse", pulse_lines, False),
    ]

    out: List[str] = []
    used = 0
    soft_ceiling = int(budget * 1.35)
    for _name, lines, mandatory in blocks:
        if not lines:
            continue
        cost = sum(estimate_tokens(l) + 1 for l in lines)
        if mandatory or used + cost <= budget:
            out.extend(lines)
            used += cost
        elif used + cost <= soft_ceiling:
            # squeeze in only if still within the soft ceiling
            out.extend(lines)
            used += cost

    text = "\n".join(out).rstrip() + "\n"
    return {"text": text, "est_tokens": estimate_tokens(text)}


def render_decisions(project: Dict[str, Any], facts: Sequence[Dict[str, Any]], when: str) -> str:
    name = project.get("name") or project.get("root") or "project"
    lines = [
        f"# 决策账本 · {name}",
        f"> {len(facts)} 条 active 记忆 · 编译于 {when} · 完整 fact_id 可用于 `--replace`",
        "",
    ]
    if not facts:
        lines.append("（暂无 active 记忆）")
    for f in _rank_facts(facts):
        lines.append(f"## {f.get('kind')} · {short_id(f['fact_id'])}")
        lines.append("")
        lines.append(f"- **内容**：{_one_line(f.get('content'))}")
        if f.get("evidence"):
            lines.append(f"- **依据**：{_one_line(f['evidence'])}")
        src = " / ".join(x for x in (f.get("source_agent"), f.get("source_session")) if x) or "—"
        lines.append(f"- **来源**：{src}")
        lines.append(
            f"- **置信度**：{float(f.get('confidence') or 0):.2f} · 创建 {f.get('created_at')} · 更新 {f.get('updated_at')}"
        )
        lines.append(f"- **fact_id**：`{f['fact_id']}`")
        if f.get("supersedes_id"):
            lines.append(f"- **取代**：`{f['supersedes_id']}`")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def render_live_pulse(project: Dict[str, Any], pulse: Dict[str, Any], when: str) -> str:
    name = project.get("name") or project.get("root") or "project"
    lines = [
        f"# LIVE_PULSE · {name}",
        f"> 30 分钟内活跃会话 **{pulse['total_recent']}** 条（RUNNING {pulse['running']}）· 展示前 {min(10, len(pulse['shown']))} 条 · {when}",
        "",
    ]
    if not pulse["shown"]:
        lines.append("（30 分钟内无活跃会话）")
    for s in pulse["shown"]:
        files = s.get("touched_files") or []
        files_bit = f" · 涉及 {len(files)} 文件" if files else ""
        lines.append(
            f"- {_state(s.get('age_seconds'))} {s.get('agent')} · {s.get('clean_title') or '(未命名)'}"
            f"{files_bit} · {_ago(s.get('age_seconds'))}前"
        )
    if pulse["total_recent"] > len(pulse["shown"]):
        lines.append("")
        lines.append(f"… 另有 {pulse['total_recent'] - len(pulse['shown'])} 条未展示")
    return "\n".join(lines).rstrip() + "\n"


def render_session_card(project: Dict[str, Any], s: Dict[str, Any]) -> str:
    files = s.get("touched_files") or []
    lines = [
        f"# {s.get('clean_title') or '(未命名会话)'}",
        "",
        f"- **Agent**：{s.get('agent')}",
        f"- **Session**：`{s.get('session_id')}`",
        f"- **项目**：{project.get('name')} · `{project.get('root')}`",
        f"- **更新时间**：{s.get('updated_at')}（{_ago(s.get('age_seconds'))}前）",
        f"- **消息数**：{s.get('message_count')}",
        "",
        "## 摘要",
        s.get("summary") or "（无）",
        "",
        "## 末轮结论",
        s.get("outcome") or "（无）",
        "",
        "## 未完事项",
        s.get("next_steps") or "（无）",
        "",
        "## 涉及文件",
    ]
    if files:
        lines.extend(f"- `{p}`" for p in files)
    else:
        lines.append("（无）")
    return "\n".join(lines).rstrip() + "\n"


_WORKSPACE_SKIP_DIRS = {
    ".git",
    ".agents",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    "dist",
    "build",
    "_build",
}
_WORKSPACE_SKIP_PREFIXES = ("backup-", "归档")


def _build_workspace_file_index(
    root: Path, *, max_depth: int = 4, max_files: int = 8000
) -> Dict[str, str]:
    """Shallow filename -> relative-path index used to resolve bare key files.

    Noise directories (VCS, virtualenvs, builds, backups, archives) are pruned
    so a common filename never resolves to a vendored or stale copy.
    """
    root = Path(root)
    best: Dict[str, tuple[int, str]] = {}
    if not root.is_dir():
        return {}
    scanned = 0
    for dirpath, dirnames, filenames in os.walk(root):
        current = Path(dirpath)
        try:
            depth = len(current.relative_to(root).parts)
        except ValueError:  # pragma: no cover - defensive
            depth = 0
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in _WORKSPACE_SKIP_DIRS
            and not d.startswith(_WORKSPACE_SKIP_PREFIXES)
            and depth + 1 <= max_depth
        )
        for filename in sorted(filenames):
            scanned += 1
            if scanned > max_files:
                return {k: v[1] for k, v in best.items()}
            rel = current.relative_to(root)
            rel_posix = (rel / filename).as_posix()
            cand = rel_posix if rel.parts else f"./{filename}"
            key = filename.lower()
            if key not in best or depth < best[key][0]:
                best[key] = (depth, cand)
    return {k: v[1] for k, v in best.items()}


def _resolve_topic_files(
    key_files: Sequence[str], file_index: Dict[str, str], root: Path
) -> List[str]:
    """Rewrite key files to verified workspace-relative paths when possible."""
    root = Path(root)
    out: List[str] = []
    for raw in key_files or []:
        name = str(raw).strip()
        if not name:
            continue
        resolved = name
        path = Path(name)
        if path.is_absolute():
            try:
                rel = path.resolve().relative_to(root.resolve())
            except (ValueError, OSError):
                resolved = name
            else:
                rel_posix = rel.as_posix()
                resolved = f"./{rel_posix}" if len(rel.parts) == 1 else rel_posix
        elif "/" in name or "\\" in name:
            resolved = name.replace("\\", "/")
        elif ":" not in name:
            resolved = file_index.get(name.lower(), name)
        if resolved and resolved not in out:
            out.append(resolved)
    return out


def render_map_md(
    project: Dict[str, Any],
    topics: Sequence[Dict[str, Any]],
    facts: Optional[Sequence[Dict[str, Any]]] = None,
    *,
    budget: int = 1500,
) -> str:
    """L1 routing page: one line per module, hard-capped at ``budget`` tokens.

    The budget guard only ever drops whole lines (and then whole file
    suffixes); it never cuts a sentence in half.
    """
    name = project.get("name") or project.get("root") or "project"
    header = [
        f"# {name} · 模块地图（L1）",
        "> 先按本文件定位业务模块，再读 `topics/<slug>.md` 取完整结论与坑点；"
        "原始会话底账见 `.agents/sessions/index.md`。",
        "",
    ]
    redlines: List[str] = []
    ranked = _rank_facts(facts or [])
    for f in ranked:
        if str(f.get("kind") or "").lower() not in ("constraint", "redline", "decision", "decided"):
            continue
        text = _one_line(f.get("content") or "")
        if len(text) > 110:
            text = text[:110].rstrip("，,、;；") + "…"
        redlines.append(f"- {text}")
        if len(redlines) >= 3:
            break

    ordered = sorted(
        [t for t in topics if str(t.get("status") or "active") == "active"],
        key=lambda t: (
            -int(t.get("pinned") or 0),
            -int(t.get("user_authored") or 0),
            -int(t.get("priority") or 50),
            str(t.get("slug") or ""),
        ),
    )

    def entries(with_files: bool) -> List[str]:
        out: List[str] = []
        for t in ordered:
            files = ""
            if with_files and t.get("key_files"):
                shown = ", ".join(f"`{x}`" for x in list(t["key_files"])[:3])
                files = f"（关键文件：{shown}）"
            out.append(
                f"- **[{t.get('title')}](topics/{t.get('slug')}.md)**："
                f"{_one_line(t.get('one_liner') or '')[:200]}{files}"
            )
        return out or ["- （尚无模块主题；先运行 `smem distill` 生成 L2 卡片）"]

    def assemble(body: List[str], tail: str = "") -> str:
        lines = list(header)
        if redlines:
            lines += ["## 项目硬红线"] + redlines + [""]
        lines += ["## 业务模块"] + body
        if tail:
            lines.append(tail)
        return "\n".join(lines).rstrip() + "\n"

    text = assemble(entries(True))
    if estimate_tokens(text) <= budget:
        return text
    text = assemble(entries(False))
    if estimate_tokens(text) <= budget:
        return text

    # keep the highest-priority modules whole; point at the directory for the rest
    no_files = entries(False)
    kept: List[str] = []
    best = assemble(
        [],
        f"- 其余 {len(no_files)} 个模块见 `topics/` 目录" if no_files else "",
    )
    for i, line in enumerate(no_files):
        remaining = len(no_files) - len(kept) - 1
        tail = f"- 其余 {remaining} 个模块见 `topics/` 目录" if remaining > 0 else ""
        candidate = assemble(kept + [line], tail)
        if estimate_tokens(candidate) > budget:
            break
        kept.append(line)
        best = candidate
    return best


def render_topic_card(project: Dict[str, Any], topic: Dict[str, Any]) -> str:
    """L2 module card: never truncates body / superseded sections."""
    title = str(topic.get("title") or topic.get("slug") or "模块")
    lines = [
        f"# {title}",
        "",
        f"- 一句话结论：{_one_line(topic.get('one_liner') or '')}",
        f"- 模块：{topic.get('category') or 'topic'} · 优先级 {topic.get('priority') or 50} · "
        f"更新 {str(topic.get('updated_at') or '')[:10]}",
        "",
        "## 核心细节与坑点",
        "",
        str(topic.get("body_md") or "").strip() or "（暂无细节）",
        "",
    ]
    files = list(topic.get("key_files") or [])
    if files:
        lines += [
            "## 关键文件（已核验相对路径，直接 Read/引用无需 find）",
            "",
        ] + [f"- `{f}`" for f in files] + [""]
    refs = list(topic.get("source_refs") or [])
    if refs:
        lines += ["## 溯源引用", ""] + [f"- `{r}`" for r in refs] + [""]
    superseded = str(topic.get("superseded_md") or "").strip()
    if superseded:
        lines += ["## 已取代旧结论", "", superseded, ""]
    return "\n".join(lines).rstrip() + "\n"


def render_latest(project: Dict[str, Any], sessions: Sequence[Dict[str, Any]]) -> str:
    name = project.get("name") or project.get("root") or "project"
    lines = [f"# 首页会话卡片 · {name}", "", f"共 {len(sessions)} 张首页卡片（最多保留 {MAX_SESSION_CARDS}；全量按月归档见 [index.md](index.md)）", ""]
    for s in sessions:
        card = _card_name(s)
        lines.append(
            f"## {s.get('clean_title') or '(未命名)'}\n"
            f"- {s.get('agent')} · {_ago(s.get('age_seconds'))}前 · [{card}]({card})"
        )
        if s.get("outcome"):
            lines.append(f"- 结论：{_one_line(s['outcome'])[:200]}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _clean_index_files(touched: Sequence[str], limit: int = 3) -> List[str]:
    bad_toks = ("://", "..", "`", "，", "。", "appdata/", "/temp/", "/.codex/", "/.claude/", "/.zcode/", ".agents/")
    bad_names = {"agents.md", "memory.md", "node.js", "python.exe", "skill.md"}
    out: List[str] = []
    seen: set = set()
    for raw in touched or []:
        fp = str(raw or "").strip().replace("\\", "/")
        low = fp.lower()
        if not fp or len(fp) > 120 or any(t in low for t in bad_toks):
            continue
        name = Path(fp).name
        if not name or name.lower() in bad_names:
            continue
        if name.lower() in seen:
            continue
        seen.add(name.lower())
        out.append(fp if len(fp) <= 48 else name)
        if len(out) >= limit:
            break
    return out


def render_monthly_archives(
    project: Dict[str, Any],
    sessions: Sequence[Dict[str, Any]],
    *,
    facts: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, str]:
    """Build project-level semantic ``index.md`` + unchopped ``archive/<YYYY-MM>.md``."""
    from collections import Counter

    name = project.get("name") or project.get("root") or "project"
    # Filter any leftover subagent noise rows from the rendered archive/index
    main_sessions = [
        s for s in sessions if not str(s.get("session_id") or "").startswith("sess_subagent_")
    ]

    by_month: Dict[str, List[Dict[str, Any]]] = {}
    for s in main_sessions:
        ts = str(s.get("updated_at") or "")
        month = ts[:7] if len(ts) >= 7 and ts[4] == "-" else "unknown"
        by_month.setdefault(month, []).append(s)

    files: Dict[str, str] = {}
    toc_rows: List[str] = []
    file_counter: Counter[str] = Counter()
    file_latest: Dict[str, str] = {}

    for month in sorted(by_month.keys(), reverse=True):
        items = by_month[month]
        rel = f"archive/{month}.md"
        m_lines = [f"# 会话归档 · {name} · {month}", "", f"共 {len(items)} 条主会话", ""]
        for s in items:
            ts_full = str(s.get("updated_at") or "")[:16].replace("T", " ")
            day = ts_full[:10] or month
            title = _one_line(s.get("clean_title") or "(未命名)")
            heading_line = len(m_lines) + 1
            m_lines.append(f"## {title}")
            m_lines.append(f"- {s.get('agent')} · `{s.get('session_id')}` · {ts_full}")
            if s.get("outcome"):
                m_lines.append("")
                m_lines.append("### 末轮结论")
                m_lines.extend(str(s["outcome"]).strip().splitlines())
            elif s.get("summary"):
                m_lines.append(f"- 摘要：{_one_line(s['summary'])}")
            if s.get("next_steps"):
                m_lines.append("")
                m_lines.append(f"- **未完事项**：{_one_line(s['next_steps'])}")
            touched = s.get("touched_files") or []
            if touched:
                m_lines.append("")
                m_lines.append("- **涉及文件**：" + ", ".join(f"`{p}`" for p in touched[:12]))
            m_lines.append("")

            # Track project-level high-frequency deliverables & build semantic TOC row
            clean_fs = _clean_index_files(touched, limit=3)
            for cf in _clean_index_files(touched, limit=6):
                file_counter[cf] += 1
                if cf not in file_latest or day > file_latest[cf]:
                    file_latest[cf] = day
            raw_prev = re.sub(r"(?m)^\s{0,3}#{1,6}\s*", "", str(s.get("outcome") or s.get("summary") or ""))
            raw_prev = re.sub(r"\*\*|__", "", raw_prev)
            raw_prev = re.sub(r"\s+", " ", raw_prev).strip().replace("|", "/")
            title_cell = title.replace("|", "/")
            if raw_prev and title_cell[:12] not in raw_prev[:40]:
                topic = f"{title_cell[:42]} — {raw_prev[:82]}"
            else:
                topic = (raw_prev or title_cell)[:125]
            f_cell = ", ".join(f"`{f}`" for f in clean_fs[:2]) if clean_fs else "—"
            toc_rows.append(
                f"| {day} | {topic} | {f_cell} | [{month}#L{heading_line}]({rel}#L{heading_line}) |"
            )
        files[rel] = "\n".join(m_lines).rstrip() + "\n"

    # Build project-level semantic index.md
    idx_lines = [
        f"# 项目记忆总目录 · {name}",
        "",
        f"共 {len(main_sessions)} 条主会话（跨 {len(by_month)} 个月份，已折叠子代理噪音）；"
        "首页卡片见 [latest.md](latest.md)。",
        "> 查历史请先扫本页语义目录，再按定位锚点读取月度归档里的完整结论（无需全盘搜索或派子代理）。",
        "",
    ]

    # Section 1: Project confirmed decisions & handoffs (aggregated at project level)
    curated = [
        f for f in _rank_facts(facts or [])
        if not str(f.get("content") or "").startswith("高频入口文件：")
    ]
    if curated:
        idx_lines.append("## 1. 项目核心决策与交接")
        for f in curated[:10]:
            idx_lines.append(
                f"- [{f.get('kind')} {short_id(f['fact_id'])}] {_one_line(f['content'])}"
            )
        idx_lines.append("")

    # Section 2: Project key deliverables / files aggregated across all sessions
    if file_counter:
        idx_lines.append("## 2. 项目关键产物与高频文件（按项目聚合）")
        for fp, cnt in file_counter.most_common(12):
            idx_lines.append(f"- `{fp}`（{cnt} 次 · 最近 {file_latest.get(fp, '')}）")
        idx_lines.append("")

    # Section 3: Semantic table of contents for all main sessions
    idx_lines.append("## 3. 历史主题语义目录（按时间倒序）")
    if toc_rows:
        idx_lines.append("| 日期 | 主题与核心结论摘要 | 关键文件 | 定位 |")
        idx_lines.append("| --- | --- | --- | --- |")
        idx_lines.extend(toc_rows)
    else:
        idx_lines.append("（暂无历史会话）")

    files["index.md"] = "\n".join(idx_lines).rstrip() + "\n"
    return files


def _card_name(s: Dict[str, Any]) -> str:
    import hashlib

    key = s.get("session_key") or f"{s.get('agent')}:{s.get('session_id')}"
    return "s_" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:8] + ".md"


# --- AGENTS.md / git hygiene -------------------------------------------------


AGENTS_NO_TOPICS_HARD_TOKENS = 380
AGENTS_BLOCK_SOFT_TOKENS = 950
AGENTS_BLOCK_HARD_TOKENS = 1100
AGENTS_TOPIC_QUICKREF_MAX = 12
AGENTS_ROUTE_LINE = (
    "- 查本项目模块结论/排错坑点先读：`.agents/MAP.md`"
    "（深层细节再读 `.agents/topics/<slug>.md`；原始会话见 `.agents/sessions/index.md`）"
)


def _clip_line(text: str, limit: int = 110) -> str:
    """Keep at most ``limit`` chars, cutting on a clause boundary when possible."""
    t = _one_line(text)
    if len(t) <= limit:
        return t
    cut = t[:limit]
    for sep in ("；", "。", "，", ",", ";"):
        pos = cut.rfind(sep)
        if pos >= limit // 2:
            return cut[: pos + 1]
    return cut.rstrip("，,、;；") + "…"


def agents_block(
    project: Dict[str, Any],
    *,
    global_facts: Optional[Sequence[Dict[str, Any]]] = None,
    proj_facts: Optional[Sequence[Dict[str, Any]]] = None,
    pulse: Optional[Dict[str, Any]] = None,
    topics: Optional[Sequence[Dict[str, Any]]] = None,
    inline_payload: bool = True,
) -> str:
    """L0 controlled block: quick module index + hard rules + fresh handoff.

    With active topics the block softens to 950 / hard 1100 tokens and inlines
    up to 12 module one-liners, so a one-sentence question is answered in zero
    extra hops.  Without topics the old compact 380-token guard still applies.
    """
    name = project.get("name") or "project"
    g_lines: List[str] = []
    p_lines: List[str] = []
    handoff = ""
    active_topics = [
        t for t in (topics or []) if str(t.get("status") or "active") == "active"
    ]
    ordered_topics = sorted(
        active_topics,
        key=lambda t: (
            -int(t.get("pinned") or 0),
            -int(t.get("user_authored") or 0),
            -int(t.get("priority") or 50),
            str(t.get("slug") or ""),
        ),
    )
    total_topics = len(ordered_topics)
    t_lines: List[str] = []
    overflow = ""

    def sync_overflow() -> None:
        nonlocal overflow
        remaining = total_topics - len(t_lines)
        overflow = f"- 其余 {remaining} 个模块见 .agents/MAP.md" if remaining > 0 else ""

    if inline_payload:
        used = 0
        for f in _rank_facts(global_facts or [])[:3]:
            line = (
                f"- [全局 {short_id(f['fact_id'])}] "
                f"{_clip_line(f.get('content') or '', 420)}"
            )
            cost = estimate_tokens(line) + 1
            if g_lines and used + cost > 240:
                break
            g_lines.append(line)
            used += cost

        used = 0
        for f in _rank_facts(proj_facts or []):
            if str(f.get("kind") or "").lower() not in (
                "constraint",
                "redline",
                "decision",
                "decided",
            ):
                continue
            line = (
                f"- [{f.get('kind')} {short_id(f['fact_id'])}] "
                f"{_clip_line(f.get('content') or '', 110)}"
            )
            cost = estimate_tokens(line) + 1
            if p_lines and used + cost > 130:
                break
            p_lines.append(line)
            used += cost
            if len(p_lines) >= 3:
                break

        for f in _rank_facts(proj_facts or []):
            if str(f.get("kind") or "").lower() not in ("handoff", "todo"):
                continue
            protected = int(f.get("pinned") or 0) or int(f.get("user_authored") or 0)
            if age_seconds(f.get("created_at")) > 7 * 86400 and not protected:
                continue  # stale automatic handoffs must not occupy L0
            handoff = (
                f"- [交接 {short_id(f['fact_id'])}] "
                f"{_clip_line(f.get('content') or '', 90)}"
            )
            break

        for t in ordered_topics[:AGENTS_TOPIC_QUICKREF_MAX]:
            t_lines.append(
                f"- [{t.get('title')}](.agents/topics/{t.get('slug')}.md)："
                f"{_clip_line(t.get('one_liner') or '', 90)}"
            )
        sync_overflow()

    def render() -> str:
        lines = [BLOCK_START, f"## Shadow Memory · {name} 的跨 Agent 影子记忆"]
        if g_lines:
            lines.append("### 全局地图与红线")
            lines.extend(g_lines)
        if p_lines or handoff:
            lines.append(f"### 本项目摘要（{name}）")
            lines.extend(p_lines)
            if handoff:
                lines.append(handoff)
        if t_lines or overflow:
            lines.append(
                "### 模块速查（一句够答直接回；需细节直接 Read 对应路径，禁 Bash ls/cat）"
            )
            lines.extend(t_lines)
            if overflow:
                lines.append(overflow)
            lines.append("- 全量模块地图：`.agents/MAP.md` · 原始会话底账：`.agents/sessions/index.md`")
        else:
            lines.append(AGENTS_ROUTE_LINE)
        lines.append(
            '- 写记忆：`smem write -k decision "结论"`；'
            '改口：`smem write -k decision --replace #<短ID> "新结论"`'
        )
        lines.append(BLOCK_END)
        return "\n".join(lines)

    hard_limit = (
        AGENTS_BLOCK_HARD_TOKENS if total_topics else AGENTS_NO_TOPICS_HARD_TOKENS
    )
    block = render()
    while estimate_tokens(block) > hard_limit:
        if len(t_lines) > 6:
            t_lines.pop()
            sync_overflow()
        elif handoff:
            handoff = ""
        elif p_lines:
            p_lines.pop()
        elif t_lines:
            t_lines.pop()
            sync_overflow()
        elif g_lines:
            g_lines.pop()
        else:  # pragma: no cover - fixed lines alone stay below the guard
            break
        block = render()
    return block


def sync_agents_md(
    root: Path,
    block: str,
    *,
    defer: bool = False,
    filename: str = "AGENTS.md",
) -> Dict[str, Any]:
    """Idempotently upsert the controlled block into ``<root>/<filename>``."""
    path = Path(root) / filename
    if defer:
        return {"path": str(path), "updated": False, "deferred": True}

    existing = ""
    if path.exists():
        try:
            existing = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            existing = ""

    if _BLOCK_RX.search(existing):
        new_text = _BLOCK_RX.sub(lambda _m: block, existing, count=1)
    elif existing.strip():
        new_text = existing.rstrip("\n") + "\n\n" + block + "\n"
    else:
        new_text = block + "\n"

    changed = _write_if_changed(path, new_text)
    return {"path": str(path), "updated": changed, "deferred": False}


def remove_agents_block(root: Path, filename: str = "AGENTS.md") -> Dict[str, Any]:
    """Remove the controlled index block from ``<root>/<filename>``."""
    path = Path(root) / filename
    if not path.exists():
        return {"path": str(path), "changed": False, "action": "missing"}
    try:
        existing = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return {"path": str(path), "changed": False, "action": "unreadable"}
    if not _BLOCK_RX.search(existing):
        return {"path": str(path), "changed": False, "action": "not-found"}
    new_text = _BLOCK_RX.sub("", existing, count=1)
    new_text = re.sub(r"\n{3,}", "\n\n", new_text).strip("\n")
    if not new_text.strip():
        try:
            path.unlink()
            return {"path": str(path), "changed": True, "action": "delete-file"}
        except OSError:
            return {"path": str(path), "changed": False, "action": "error"}
    _write_if_changed(path, new_text + "\n")
    return {"path": str(path), "changed": True, "action": "remove-block"}


def ensure_git_exclude(root: Path) -> Dict[str, Any]:
    """Keep ``.agents/`` out of version control without touching global config."""
    root = Path(root)
    git = root / ".git"
    entry = f"{AGENTS_DIR}/"
    if git.exists():
        info = git / "info"
        # worktrees store `.git` as a file pointing at the real dir
        if git.is_file():
            try:
                content = git.read_text(encoding="utf-8", errors="replace")
                m = re.search(r"gitdir:\s*(.+)", content)
                if m:
                    target = Path(m.group(1).strip())
                    if not target.is_absolute():
                        target = (root / target).resolve()
                    info = target / "info"
            except OSError:
                pass
        try:
            info.mkdir(parents=True, exist_ok=True)
            exclude = info / "exclude"
            current = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
            if entry not in current.splitlines():
                with exclude.open("a", encoding="utf-8", newline="\n") as fh:
                    if current and not current.endswith("\n"):
                        fh.write("\n")
                    fh.write(entry + "\n")
                return {"mode": "git-exclude", "path": str(exclude), "updated": True}
            return {"mode": "git-exclude", "path": str(exclude), "updated": False}
        except OSError:
            pass
    gi = root / AGENTS_DIR / ".gitignore"
    written = _write_if_changed(gi, "*\n")
    return {"mode": "local-gitignore", "path": str(gi), "updated": written}


# --- inbox -------------------------------------------------------------------


def inbox_paths(root: Path) -> Dict[str, Path]:
    d = Path(root) / AGENTS_DIR
    return {"dir": d, "inbox": d / "inbox.jsonl", "processed": d / "inbox.processed.jsonl"}


def consume_inbox(
    store: Store,
    project: Dict[str, Any],
    *,
    archive_limit: int = INBOX_ARCHIVE_LIMIT,
) -> Dict[str, Any]:
    """Consume ``.agents/inbox.jsonl`` -> facts, archive redacted, truncate."""
    paths = inbox_paths(Path(project["root"]))
    inbox = paths["inbox"]
    if not inbox.exists():
        return {"consumed": 0, "results": [], "path": str(inbox)}

    try:
        raw_lines = inbox.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {"consumed": 0, "results": [], "path": str(inbox)}

    results: List[Dict[str, Any]] = []
    archive: List[Dict[str, Any]] = []
    now = iso()
    for line in raw_lines:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except (ValueError, TypeError):
            continue
        if not isinstance(obj, dict):
            continue
        text = obj.get("text") or obj.get("content") or obj.get("memory")
        if not isinstance(text, str) or not text.strip():
            continue
        kind = str(obj.get("kind") or "fact")
        scope = str(obj.get("scope") or "project")
        replace = obj.get("replace") or obj.get("supersedes_id")
        evidence = obj.get("evidence") or ""
        confidence = obj.get("confidence", 0.8)
        try:
            res = store.write_fact(
                content=text,
                project_id=project["project_id"] if scope == "project" else None,
                scope=scope,
                kind=kind,
                evidence=evidence if isinstance(evidence, str) else "",
                confidence=float(confidence),
                source_agent=str(obj.get("source_agent") or "inbox"),
                source_session=str(obj.get("source_session") or ""),
                ttl_days=obj.get("ttl_days"),
                supersedes_id=str(replace) if replace else None,
            )
        except (ValueError, KeyError) as exc:
            results.append({"status": "error", "error": str(exc), "text": redact(text)[:200]})
            continue
        results.append(res)
        archive.append(
            {
                "ts": now,
                "status": res.get("status"),
                "fact_id": res.get("fact_id"),
                "short_id": res.get("short_id"),
                "kind": kind,
                "text": redact(text)[:500],
            }
        )

    # append archive, keep last N lines
    if archive:
        proc = paths["processed"]
        existing: List[str] = []
        if proc.exists():
            try:
                existing = proc.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                existing = []
        existing.extend(json.dumps(a, ensure_ascii=False) for a in archive)
        existing = [l for l in existing if l.strip()][-archive_limit:]
        _write_if_changed(proc, "\n".join(existing) + "\n")

    # clear the inbox (truncate rather than delete so editors keep the handle)
    try:
        with inbox.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write("")
    except OSError:
        pass

    return {
        "consumed": len(archive),
        "results": results,
        "path": str(inbox),
    }


# --- main entry --------------------------------------------------------------


def compile_project(
    store: Store,
    project,
    *,
    budget: int = DEFAULT_INDEX_BUDGET,
    sync_agents: bool = True,
    force_agents_sync: bool = False,
    write: bool = True,
    shadow_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Rebuild every shadow file for one project."""
    proj = _resolve_project(store, project)
    root = Path(proj["root"])
    pid = proj.get("project_id")

    # P0-1: include both project-scoped facts AND global facts
    proj_facts = store.search_facts(project_id=pid, status="active", limit=500)
    global_facts = store.search_facts(scope="global", status="active", limit=200)
    seen_fids = {f.get("fact_id") for f in proj_facts}
    all_facts = list(proj_facts) + [f for f in global_facts if f.get("fact_id") not in seen_fids]
    pulse = _pulse(store, pid)

    index = render_index(proj, proj_facts, pulse, budget=budget, global_facts=global_facts)
    # Deterministic timestamps: a second compile must never rewrite merely
    # because wall-clock time moved past a second boundary.
    decisions_when = max(
        (str(f.get("updated_at") or "") for f in all_facts if f.get("updated_at")),
        default="—",
    )
    pulse_when = max(
        (
            str(s.get("updated_at") or "")
            for s in (pulse.get("shown") or [])
            if s.get("updated_at")
        ),
        default="idle",
    )
    decisions = render_decisions(proj, all_facts, decisions_when)
    live = render_live_pulse(proj, pulse, pulse_when)
    topics = store.list_topics(pid) if pid else []
    file_index = _build_workspace_file_index(root)
    topics = [
        {
            **t,
            "key_files": _resolve_topic_files(
                t.get("key_files") or [], file_index, root
            ),
        }
        for t in topics
    ]
    map_text = render_map_md(proj, topics, proj_facts, budget=1500)

    out_dir = Path(shadow_root) if shadow_root is not None else (root / AGENTS_DIR)
    sessions_dir = out_dir / "sessions"

    written: List[str] = []
    archive_count = 0
    if write:
        if _write_if_changed(out_dir / "MEMORY.md", index["text"]):
            written.append(str(out_dir / "MEMORY.md"))
        if _write_if_changed(out_dir / "decisions.md", decisions):
            written.append(str(out_dir / "decisions.md"))
        if _write_if_changed(out_dir / "LIVE_PULSE.md", live):
            written.append(str(out_dir / "LIVE_PULSE.md"))
        if _write_if_changed(out_dir / "MAP.md", map_text):
            written.append(str(out_dir / "MAP.md"))

        # L2: one card per active module; stale slugs are cleaned up
        topics_dir = out_dir / "topics"
        current_cards: set = set()
        for t in topics:
            card_path = topics_dir / f"{t['slug']}.md"
            if _write_if_changed(card_path, render_topic_card(proj, t)):
                written.append(str(card_path))
            current_cards.add(card_path.name)
        if topics_dir.exists():
            for stale in topics_dir.glob("*.md"):
                if stale.name in current_cards:
                    continue
                try:
                    stale.unlink()
                    written.append(f"-{stale}")
                except OSError:  # pragma: no cover - defensive
                    pass

        cards = pulse["sessions"][:MAX_SESSION_CARDS]
        for s in cards:
            card_path = sessions_dir / _card_name(s)
            if _write_if_changed(card_path, render_session_card(proj, s)):
                written.append(str(card_path))
        if _write_if_changed(sessions_dir / "latest.md", render_latest(proj, cards)):
            written.append(str(sessions_dir / "latest.md"))

        # P0-3: project-level semantic index + unchopped monthly archives
        archives = render_monthly_archives(proj, pulse["sessions"], facts=proj_facts)
        for rel, body in archives.items():
            ap = sessions_dir / rel
            if _write_if_changed(ap, body):
                written.append(str(ap))
        archive_count = len(pulse["sessions"])

    agents_result = {"updated": False, "deferred": False, "ignored": False, "path": str(root / "AGENTS.md")}
    blk = agents_block(
        proj,
        global_facts=global_facts,
        proj_facts=proj_facts,
        pulse=pulse,
        topics=topics,
    )
    if sync_agents:
        from .backfill import is_ignored_root
        if is_ignored_root(root, store.path):
            agents_result["ignored"] = True
        else:
            active_age = store.latest_session_update_seconds(pid)
            defer = (not force_agents_sync) and active_age <= ACTIVE_WINDOW_SECONDS
            # A pilot ``shadow_root`` is a self-contained shadow tree: even
            # AGENTS.md must land there, never in the real workspace.
            agents_root = out_dir if shadow_root is not None else root
            agents_result = sync_agents_md(agents_root, blk, defer=defer)

    if write and shadow_root is None:
        ensure_git_exclude(root)

    return {
        "project_id": pid,
        "project": proj.get("name"),
        "root": str(root),
        "facts": len(all_facts),
        "project_facts": len(proj_facts),
        "global_facts": len(global_facts),
        "sessions": len(pulse["sessions"]),
        "archived_sessions": archive_count,
        "est_tokens": index["est_tokens"],
        "budget": budget,
        "topics_active": len(topics),
        "map_md_tokens": estimate_tokens(map_text),
        "agents_block_tokens": estimate_tokens(blk),
        "agents_md_deferred": bool(agents_result.get("deferred")),
        "agents_md_updated": bool(agents_result.get("updated")),
        "written": written,
        "files": {
            "memory": str(out_dir / "MEMORY.md"),
            "decisions": str(out_dir / "decisions.md"),
            "live_pulse": str(out_dir / "LIVE_PULSE.md"),
            "map": str(out_dir / "MAP.md"),
            "topics": str(out_dir / "topics"),
            "sessions": str(sessions_dir),
            "sessions_index": str(sessions_dir / "index.md"),
        },
    }


def read_shadow_file(root: Path, filename: str) -> Dict[str, Any]:
    """Read one compiled shadow file (including ``topics/*.md``) plus its live token estimate."""
    root_path = Path(root)
    topics_dir = root_path / AGENTS_DIR / "topics"
    topic_files: List[str] = []
    if topics_dir.is_dir():
        try:
            topic_files = sorted(
                f"topics/{p.name}"
                for p in topics_dir.glob("*.md")
                if p.is_file()
            )
        except OSError:
            topic_files = []

    allowed = {
        "MEMORY.md": root_path / AGENTS_DIR / "MEMORY.md",
        "MAP.md": root_path / AGENTS_DIR / "MAP.md",
        "AGENTS.md": root_path / "AGENTS.md",
        "decisions.md": root_path / AGENTS_DIR / "decisions.md",
        "LIVE_PULSE.md": root_path / AGENTS_DIR / "LIVE_PULSE.md",
        "sessions/index.md": root_path / AGENTS_DIR / "sessions" / "index.md",
        "sessions/latest.md": root_path / AGENTS_DIR / "sessions" / "latest.md",
        "inbox.processed.jsonl": root_path / AGENTS_DIR / "inbox.processed.jsonl",
    }
    path = allowed.get(filename)
    if path is None and re.match(r"^topics/[A-Za-z0-9._\u4e00-\u9fff-]+\.md$", str(filename)):
        cand = (root_path / AGENTS_DIR / filename).resolve()
        try:
            if cand.parent == topics_dir.resolve():
                path = cand
        except OSError:
            path = None
    if path is None:
        raise KeyError(f"unknown shadow file: {filename}")
    if not path.exists():
        return {
            "file": filename,
            "path": str(path),
            "exists": False,
            "content": "",
            "est_tokens": 0,
            "topic_files": topic_files,
        }
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        content = ""
    return {
        "file": filename,
        "path": str(path),
        "exists": True,
        "content": content,
        "est_tokens": estimate_tokens(content),
        "bytes": len(content.encode("utf-8")),
        "mtime": path.stat().st_mtime if path.exists() else None,
        "topic_files": topic_files,
    }