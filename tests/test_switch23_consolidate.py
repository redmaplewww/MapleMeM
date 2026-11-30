"""Switch ②/③ full-chain isolated tests — TC-01..TC-12.

Every test uses ``tmp_path`` (SQLite + fake project + fake agent home); the real
``~/.shadow-memory/memory.sqlite`` is never opened and no network LLM call is
ever made (all LLM interaction goes through the ``llm_call`` hook).
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from shadow_memory import api as api_mod
from shadow_memory import cli, compiler
from shadow_memory.consolidate import (
    run_consolidation,
    should_run_nightly,
    undo_consolidation,
)
from shadow_memory.daemon import Daemon, run_automation_tick
from shadow_memory.learn import get_settings, run_learn_pass, update_settings
from shadow_memory.store import SCHEMA_VERSION, Store, iso, utcnow

REPO_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable


# =============================================================================
# fixtures / helpers
# =============================================================================


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SHADOW_MEMORY_HOME", str(tmp_path / "smem-home"))
    home = tmp_path / "agent-home"
    home.mkdir()
    root = tmp_path / "proj"
    root.mkdir()
    store = Store(tmp_path / "smem-home" / "memory.sqlite")
    proj = store.ensure_project(str(root))
    yield {
        "store": store,
        "home": home,
        "root": root,
        "proj": proj,
        "pid": proj["project_id"],
        "tmp": tmp_path,
        "db": tmp_path / "smem-home" / "memory.sqlite",
    }
    store.close()


@pytest.fixture()
def server(env):
    httpd = api_mod.create_server(env["store"], "127.0.0.1", 0, home=env["home"])
    thread = threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    yield base
    httpd.shutdown()
    httpd.server_close()
    thread.join(timeout=3)


def get_json(base: str, path: str) -> dict:
    with urllib.request.urlopen(base + path, timeout=10) as resp:
        assert resp.status == 200
        return json.loads(resp.read().decode("utf-8"))


def post_json(base: str, path: str, payload: dict | None = None) -> dict:
    data = json.dumps(payload or {}).encode("utf-8")
    req = urllib.request.Request(
        base + path, data=data, method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        assert resp.status == 200
        return json.loads(resp.read().decode("utf-8"))


def _age_fact(store: Store, fact_id: str, days: int = 30) -> None:
    with store._write_lock:
        store._conn.execute(
            "UPDATE memory_fact SET created_at=?, updated_at=? WHERE fact_id=?",
            (iso(utcnow() - timedelta(days=days)),
             iso(utcnow() - timedelta(days=days)), fact_id),
        )


def _age_topic(store: Store, topic_id: str, days: int = 30) -> None:
    with store._write_lock:
        store._conn.execute(
            "UPDATE memory_topic SET updated_at=? WHERE topic_id=?",
            (iso(utcnow() - timedelta(days=days)), topic_id),
        )


def _set_session_age(store: Store, session_key: str, minutes: int) -> None:
    with store._write_lock:
        store._conn.execute(
            "UPDATE session_digest SET updated_at=? WHERE session_key=?",
            (iso(utcnow() - timedelta(minutes=minutes)), session_key),
        )


def _fact_snapshot(store: Store, pid: str) -> dict:
    facts = store.search_facts(
        project_id=pid, status=None, limit=100000, include_expired=True
    )
    return {
        f["fact_id"]: {
            "content": f["content"],
            "status": f["status"],
            "evidence": f["evidence"],
            "superseded_by": f["superseded_by"],
            "pinned": int(f["pinned"] or 0),
            "user_authored": int(f["user_authored"] or 0),
            "kind": f["kind"],
        }
        for f in sorted(facts, key=lambda x: x["fact_id"])
    }


def _topic_snapshot(store: Store, pid: str) -> dict:
    topics = store.list_topics(pid, status="all")
    return {
        t["topic_id"]: {
            "slug": t["slug"],
            "title": t["title"],
            "one_liner": t["one_liner"],
            "body_md": t["body_md"],
            "superseded_md": t["superseded_md"],
            "key_files": list(t["key_files"]),
            "source_refs": list(t["source_refs"]),
            "status": t["status"],
            "pinned": int(t["pinned"] or 0),
            "user_authored": int(t["user_authored"] or 0),
        }
        for t in sorted(topics, key=lambda x: x["topic_id"])
    }


def _disk_snapshot(root: Path) -> dict:
    files: dict = {}
    agents = root / compiler.AGENTS_DIR
    candidates = []
    if (root / "AGENTS.md").exists():
        candidates.append(root / "AGENTS.md")
    if agents.exists():
        candidates.extend(sorted(agents.rglob("*")))
    for path in candidates:
        if path.is_file():
            files[str(path.relative_to(root)).replace("\\", "/")] = path.read_text(
                encoding="utf-8"
            )
    return files


def _fake_slim_llm(messages, config):
    """Deterministic slim response preserving the hard technical anchors."""
    return {
        "body_md": (
            "压缩后正文：端口 8080；命令 run --fast；数值阈值 0.78；"
            "错误码 E1024；正则 ^/api/v[0-9]+/；会话 ID sess-abc123；"
            "关键文件 src/live.py。"
        ),
        "superseded_md": "旧结论：使用旧方案A（已被新方案B取代）。",
    }


# =============================================================================
# TC-01 — v2 → v3 migration + hand-written backfill
# =============================================================================


def test_tc01_v2_to_v3_migration(tmp_path):
    db = tmp_path / "legacy.sqlite"
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE memory_fact (
            fact_id        TEXT PRIMARY KEY,
            scope          TEXT NOT NULL DEFAULT 'project',
            project_id     TEXT,
            kind           TEXT NOT NULL DEFAULT 'fact',
            content        TEXT NOT NULL,
            evidence       TEXT DEFAULT '',
            confidence     REAL NOT NULL DEFAULT 0.8,
            status         TEXT NOT NULL DEFAULT 'active',
            supersedes_id  TEXT,
            superseded_by  TEXT,
            source_agent   TEXT DEFAULT '',
            source_session TEXT DEFAULT '',
            ttl_days       INTEGER,
            created_at     TEXT NOT NULL,
            updated_at     TEXT NOT NULL,
            forget_reason  TEXT
        );
        CREATE TABLE memory_topic (
            topic_id      TEXT PRIMARY KEY,
            project_id    TEXT NOT NULL,
            slug          TEXT NOT NULL,
            title         TEXT NOT NULL,
            category      TEXT NOT NULL DEFAULT 'topic',
            one_liner     TEXT NOT NULL,
            body_md       TEXT NOT NULL DEFAULT '',
            superseded_md TEXT DEFAULT '',
            key_files     TEXT DEFAULT '[]',
            source_refs   TEXT DEFAULT '[]',
            source_kind   TEXT DEFAULT 'session',
            priority      INTEGER DEFAULT 50,
            status        TEXT NOT NULL DEFAULT 'active',
            updated_at    TEXT NOT NULL
        );
        """
    )
    now = iso()
    conn.execute(
        "INSERT INTO memory_fact(fact_id, scope, project_id, kind, content, evidence, "
        "confidence, status, source_agent, source_session, created_at, updated_at) "
        "VALUES ('f_user', 'project', NULL, 'decision', '手写结论：统一用 Decimal', '', 0.8, "
        "'active', 'user', '', ?, ?)",
        (now, now),
    )
    conn.execute(
        "INSERT INTO memory_fact(fact_id, scope, project_id, kind, content, evidence, "
        "confidence, status, source_agent, source_session, created_at, updated_at) "
        "VALUES ('f_auto', 'project', NULL, 'fact', '自动提炼的普通结论', '', 0.8, "
        "'active', 'zcode', '', ?, ?)",
        (now, now),
    )
    conn.commit()
    conn.close()

    store = Store(db)
    try:
        assert SCHEMA_VERSION == 3
        assert store._conn.execute("PRAGMA user_version").fetchone()[0] == 3
        cols = {r[1] for r in store._conn.execute("PRAGMA table_info(memory_fact)")}
        assert {"pinned", "user_authored"} <= cols
        topic_cols = {r[1] for r in store._conn.execute("PRAGMA table_info(memory_topic)")}
        assert {"pinned", "user_authored"} <= topic_cols
        for table in ("app_setting", "learned_session", "consolidation_run", "consolidation_item"):
            row = store._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            assert row is not None, table
        user = store.get_fact("f_user")
        auto = store.get_fact("f_auto")
        assert user["user_authored"] == 1
        assert auto["user_authored"] == 0
        assert user["content"] == "手写结论：统一用 Decimal"
        assert auto["content"] == "自动提炼的普通结论"
    finally:
        store.close()


# =============================================================================
# TC-02 — pending quarantine + approve / reject
# =============================================================================


def test_tc02_pending_quarantine_and_decisions(env):
    store, proj, pid = env["store"], env["proj"], env["pid"]
    active = store.write_fact(
        content="长期结论：所有金额计算必须使用 Decimal，禁止 float。",
        project_id=pid, kind="decision", source_agent="zcode",
    )
    pending = store.write_fact(
        content="待审候选：所有金额计算必须使用 Decimal，禁止 float。",
        project_id=pid, kind="decision", source_agent="learn",
        status="pending",
    )
    # pending must never supersede/merge the active row
    assert store.get_fact(pending["fact_id"])["status"] == "pending"
    assert store.get_fact(active["fact_id"])["status"] == "active"

    compiler.compile_project(store, proj, force_agents_sync=True)
    for rel in ("AGENTS.md", ".agents/MEMORY.md", ".agents/decisions.md"):
        path = env["root"] / rel
        assert path.exists()
        assert "待审候选" not in path.read_text(encoding="utf-8")

    approved = store.approve_pending_fact(
        pending["fact_id"], content="审批修订：所有金额计算必须使用 Decimal。"
    )
    assert approved["status"] == "active"
    assert approved["user_authored"] == 1
    compiler.compile_project(store, proj, force_agents_sync=True)
    assert "审批修订：所有金额计算必须使用 Decimal。" in (
        env["root"] / "AGENTS.md"
    ).read_text(encoding="utf-8")

    other = store.write_fact(
        content="待驳回候选：这个结论没有长期价值。",
        project_id=pid, kind="fact", source_agent="learn", status="pending",
    )
    rejected = store.reject_pending_fact(other["fact_id"])
    assert rejected["status"] == "forgotten"
    assert store.get_fact(other["fact_id"])["status"] == "forgotten"


# =============================================================================
# TC-03 — learn pass: idle filter + native coverage + no re-scan
# =============================================================================


def test_tc03_learn_pass_filters_and_no_rescan(env):
    store, proj, pid, home = env["store"], env["proj"], env["pid"], env["home"]

    def digest(sid: str, minutes: int, title: str, outcome: str) -> None:
        store.upsert_session_digest(
            agent="zcode", session_id=sid, project_id=pid,
            cwd=r"C:\workspace\learn-demo",
            clean_title=title, summary=outcome[:120], outcome=outcome,
            updated_at=iso(utcnow() - timedelta(minutes=minutes)),
        )

    digest("sess_fresh", 2, "刚更新的会话",
           "这是一段足够长的结论内容，用来验证未满静默窗口的会话不会进入候选提取流程。")
    digest("sess_subagent_x", 40, "子代理会话",
           "这是一段足够长的结论内容，用来验证子代理会话会被明确过滤而不是浪费提取成本。")
    digest("sess_native_covered", 40, "原生已覆盖会话",
           "这是一段足够长的结论内容，用来验证已被 ZCode 原生记忆卡覆盖的会话会零 Token 跳过。")
    digest("sess_learn_ok", 40, "值得记忆的有效会话",
           "结论：项目采用分层缓存架构，热点数据保存在内存中，冷数据定期落盘，以保证读取性能稳定。")

    # Fake native ZCode memory card with matching originSessionId.
    memory_dir = home / ".zcode" / "cli" / "memories" / "projects" / "x" / "memory"
    memory_dir.mkdir(parents=True)
    (memory_dir / "MEMORY.md").write_text(
        "- [覆盖卡](covered.md) — 已覆盖结论\n", encoding="utf-8"
    )
    (memory_dir / "covered.md").write_text(
        "---\nname: covered\noriginSessionId: sess_native_covered\n---\n"
        f"项目路径：{env['root']}\n",
        encoding="utf-8",
    )

    calls: list = []

    def fake_llm(messages, config):
        calls.append(messages)
        return (
            [
                {"kind": "decision", "content": "候选一：采用分层缓存架构",
                 "confidence": 0.9, "evidence": "会话结论"},
                {"kind": "constraint", "content": "候选二：禁止把冷数据留在内存",
                 "confidence": 0.8, "evidence": "会话结论"},
            ],
            {"input_tokens": 12, "output_tokens": 8},
        )

    result = run_learn_pass(
        store, project_id=pid, home=home, approval_mode="review",
        llm_call=fake_llm, idle_minutes=20,
    )
    assert result["sessions_eligible"] == 1
    assert result["sessions_processed"] == 1
    assert len(calls) == 1
    blob = json.dumps(calls[0], ensure_ascii=False)
    assert "sess_learn_ok" in blob
    assert "sess_native_covered" not in blob
    assert "sess_subagent_x" not in blob
    assert "sess_fresh" not in blob
    assert result["sessions_covered"].get("native", 0) == 1

    pending = store.list_pending_facts(pid)
    assert len(pending) == 2
    assert all(f["status"] == "pending" for f in pending)

    compiler.compile_project(store, proj, force_agents_sync=True)
    for rel in ("AGENTS.md", ".agents/MEMORY.md", ".agents/decisions.md"):
        content = (env["root"] / rel).read_text(encoding="utf-8")
        assert "候选一：采用分层缓存架构" not in content

    first = next(f for f in pending if "候选一" in f["content"])
    second = next(f for f in pending if "候选二" in f["content"])
    approved = store.approve_pending_fact(
        first["fact_id"], content="审批修订：项目采用分层缓存架构"
    )
    assert approved["status"] == "active" and approved["user_authored"] == 1
    compiler.compile_project(store, proj, force_agents_sync=True)
    assert "审批修订：项目采用分层缓存架构" in (
        env["root"] / "AGENTS.md"
    ).read_text(encoding="utf-8")
    store.reject_pending_fact(second["fact_id"])
    assert store.get_fact(second["fact_id"])["status"] == "forgotten"

    calls.clear()
    again = run_learn_pass(
        store, project_id=pid, home=home, approval_mode="review",
        llm_call=fake_llm, idle_minutes=20,
    )
    assert calls == []
    assert again["facts_written"] == 0
    assert store.get_learned_session("zcode:sess_learn_ok")["status"] == "processed"


# =============================================================================
# TC-04 — hard protection lock
# =============================================================================


def test_tc04_protection_locks(env):
    store, proj, pid = env["store"], env["proj"], env["pid"]
    user_fact = store.write_fact(
        content="手写规则：金额必须使用 Decimal 计算，禁止使用浮点数。",
        project_id=pid, kind="constraint", source_agent="user",
    )
    auto_fact = store.write_fact(
        content="手写规则：金额必须使用 Decimal 计算，禁止使用浮点数！",
        project_id=pid, kind="constraint", source_agent="zcode",
        force_new=True,
    )
    pinned_handoff = store.write_fact(
        content="置顶交接：上线窗口等待老板确认，谁都不要动这条。",
        project_id=pid, kind="handoff",
    )
    store.set_fact_pinned(pinned_handoff["fact_id"], True)
    _age_fact(store, pinned_handoff["fact_id"], 30)
    loose_handoff = store.write_fact(
        content="普通旧交接：等待测试反馈，过期即可归档。",
        project_id=pid, kind="handoff",
    )
    _age_fact(store, loose_handoff["fact_id"], 30)

    pinned_topic = store.upsert_topic(
        project_id=pid, slug="pinned-card", title="置顶模块卡",
        one_liner="用户手写，任何自动整理都不能改",
        body_md="置顶正文：端口 8080，命令 run --fast。\n\n" + ("关键细节必须保留。" * 900),
        priority=60,
    )
    store.set_topic_pinned(pinned_topic["topic_id"], True)
    for i in range(12):
        store.upsert_topic(
            project_id=pid, slug=f"auto-{i}", title=f"自动模块{i}",
            one_liner=f"自动模块{i}的说明", body_md=f"正文{i}",
        )

    before_topic = store.find_topic_by_id(pinned_topic["topic_id"])
    result = run_consolidation(
        store, project_id=pid, dry_run=False, llm_call=_fake_slim_llm,
        max_topics=10,
    )
    assert result["facts_merged"] >= 1
    assert result["topics_compacted"] >= 1

    user_after = store.get_fact(user_fact["fact_id"])
    pinned_handoff_after = store.get_fact(pinned_handoff["fact_id"])
    auto_after = store.get_fact(auto_fact["fact_id"])
    pinned_topic_after = store.find_topic_by_id(pinned_topic["topic_id"])

    assert user_after["status"] == "active"
    assert user_after["content"] == "手写规则：金额必须使用 Decimal 计算，禁止使用浮点数。"
    assert pinned_handoff_after["status"] == "active"
    assert pinned_handoff_after["content"] == "置顶交接：上线窗口等待老板确认，谁都不要动这条。"
    assert auto_after["status"] == "superseded"
    assert auto_after["superseded_by"] == user_fact["fact_id"]
    assert pinned_topic_after["status"] == "active"
    assert pinned_topic_after["pinned"] == 1
    assert pinned_topic_after["body_md"] == before_topic["body_md"]
    # pinned topic must also survive a subsequent upsert_topic call untouched
    store.upsert_topic(
        project_id=pid, slug="pinned-card", title="试图覆盖置顶标题",
        one_liner="试图覆盖一句话", body_md="试图覆盖正文",
        source_refs=["sess_extra"],
    )
    pinned_after_upsert = store.find_topic_by_id(pinned_topic["topic_id"])
    assert pinned_after_upsert["title"] == "置顶模块卡"
    assert pinned_after_upsert["body_md"] == before_topic["body_md"]
    assert "sess_extra" in pinned_after_upsert["source_refs"]
    # pinned topic must still be the first card in compile order
    assert store.list_topics(pid)[0]["topic_id"] == pinned_topic["topic_id"]


# =============================================================================
# TC-05 — Step 1 zero-token dedupe of facts and topic cards
# =============================================================================


def test_tc05_fact_and_topic_dedupe(env):
    store, proj, pid = env["store"], env["proj"], env["pid"]
    (env["root"] / "src").mkdir()
    (env["root"] / "src" / "a.py").write_text("a\n", encoding="utf-8")
    (env["root"] / "src" / "b.py").write_text("b\n", encoding="utf-8")
    first = store.write_fact(
        content="部署结论：生产环境一律使用容器化发布流程。",
        project_id=pid, kind="decision", evidence="证据A", source_agent="zcode",
        force_new=True,
    )
    second = store.write_fact(
        content="部署结论：生产环境一律使用容器化发布流程！",
        project_id=pid, kind="decision", evidence="证据B", source_agent="zcode",
        force_new=True,
    )
    top_a = store.upsert_topic(
        project_id=pid, slug="deploy-a", title="部署流程",
        one_liner="生产环境容器化发布", body_md="正文A：使用 Docker。",
        key_files=["src/a.py"], source_refs=["sess-a"],
    )
    top_b = store.upsert_topic(
        project_id=pid, slug="deploy-b", title="部署流程",
        one_liner="生产环境容器化发布", body_md="正文B：回滚使用上一镜像。",
        key_files=["src/b.py"], source_refs=["sess-b"],
    )
    compiler.compile_project(store, proj, force_agents_sync=True)
    assert (env["root"] / ".agents" / "topics" / "deploy-b.md").exists()

    result = run_consolidation(store, project_id=pid, dry_run=False, llm_call=_fake_slim_llm)
    assert result["facts_merged"] == 1
    assert result["topics_compacted"] >= 1

    status_map = {
        fid: store.get_fact(fid)["status"] for fid in (first["fact_id"], second["fact_id"])
    }
    assert sorted(status_map.values()) == ["active", "superseded"]
    winner_id = next(fid for fid, st in status_map.items() if st == "active")
    winner = store.get_fact(winner_id)
    assert "证据A" in winner["evidence"] and "证据B" in winner["evidence"]

    topics = {t["slug"]: t for t in store.list_topics(pid, status="all")}
    assert topics["deploy-a"]["status"] != topics["deploy-b"]["status"]
    active_slug = "deploy-a" if topics["deploy-a"]["status"] == "active" else "deploy-b"
    archived_slug = "deploy-b" if active_slug == "deploy-a" else "deploy-a"
    active_topic = topics[active_slug]
    assert "使用 Docker" in active_topic["body_md"] and "上一镜像" in active_topic["body_md"]
    assert set(active_topic["key_files"]) == {"src/a.py", "src/b.py"}
    assert set(active_topic["source_refs"]) == {"sess-a", "sess-b"}
    assert not (env["root"] / ".agents" / "topics" / f"{archived_slug}.md").exists()


# =============================================================================
# TC-06 — Step 2 stale handoff archive + dead path pruning
# =============================================================================


def test_tc06_handoff_archive_and_dead_paths(env):
    store, proj, pid = env["store"], env["proj"], env["pid"]
    pinned = store.write_fact(
        content="置顶交接：必须保留的长期交接。",
        project_id=pid, kind="handoff", source_agent="zcode",
    )
    store.set_fact_pinned(pinned["fact_id"], True)
    _age_fact(store, pinned["fact_id"], 30)
    stale = store.write_fact(
        content="过期交接：这个待办已经完成，可以自动归档。",
        project_id=pid, kind="todo", source_agent="zcode",
    )
    _age_fact(store, stale["fact_id"], 30)

    (env["root"] / "src").mkdir()
    (env["root"] / "src" / "live.py").write_text("print('live')\n", encoding="utf-8")
    topic = store.upsert_topic(
        project_id=pid, slug="paths", title="路径卡",
        one_liner="校验关键文件路径",
        body_md="正文：路径校验。",
        key_files=["dead/missing.py", "src/live.py"],
    )
    old_handoff_topic = store.upsert_topic(
        project_id=pid, slug="old-handoff", title="旧交接模块",
        one_liner="旧交接", category="handoff", body_md="交接内容",
    )
    _age_topic(store, old_handoff_topic["topic_id"], 30)
    store.upsert_topic(
        project_id=pid, slug="fresh-topic", title="新模块",
        one_liner="新模块说明", body_md="新正文",
    )
    compiler.compile_project(store, proj, force_agents_sync=True)

    result = run_consolidation(
        store, project_id=pid, dry_run=False, llm_call=_fake_slim_llm,
        handoff_ttl_days=14,
    )
    assert result["items_archived"] >= 2
    assert store.get_fact(stale["fact_id"])["status"] == "archived"
    assert store.get_fact(pinned["fact_id"])["status"] == "active"
    assert store.get_fact(pinned["fact_id"])["content"] == "置顶交接：必须保留的长期交接。"
    assert store.find_topic_by_id(topic["topic_id"])["key_files"] == ["src/live.py"]
    assert store.find_topic_by_id(old_handoff_topic["topic_id"])["status"] == "archived"

    memory = (env["root"] / ".agents" / "MEMORY.md").read_text(encoding="utf-8")
    agents = (env["root"] / "AGENTS.md").read_text(encoding="utf-8")
    assert "过期交接：这个待办已经完成" not in memory
    assert "过期交接：这个待办已经完成" not in agents
    # Pinned handoffs are protected from the stale-age L0 guard.
    assert "置顶交接：必须保留的长期交接" in agents


# =============================================================================
# TC-07 — Step 3 compaction (>max_topics) + Step 4 fat-card slimming
# =============================================================================


def test_tc07_compaction_and_fat_card_slimming(env):
    store, proj, pid = env["store"], env["proj"], env["pid"]
    pinned = store.upsert_topic(
        project_id=pid, slug="pinned-card", title="置顶卡",
        one_liner="用户手写不可动", body_md="置顶正文",
    )
    store.set_topic_pinned(pinned["topic_id"], True)

    old_body = (
        "长篇技术细节：端口 8080；命令 run --fast；阈值 0.78；错误码 E1024。\n\n"
        + ("这是需要保留的关键技术内容。" * 700)
        + "\n\n旧结论：使用旧方案A。\n\n旧结论：使用旧方案A。"
    )
    fat = store.upsert_topic(
        project_id=pid, slug="fat-card", title="肥卡",
        one_liner="超长肥卡", body_md=old_body, priority=99,
    )
    for i in range(12):
        store.upsert_topic(
            project_id=pid, slug=f"topic-{i}", title=f"模块{i}",
            one_liner=f"模块说明{i}的独有内容", body_md=f"正文{i}",
        )
    assert len(store.list_topics(pid)) == 14
    assert compiler.estimate_tokens(old_body) > 2200

    result = run_consolidation(
        store, project_id=pid, dry_run=False, llm_call=_fake_slim_llm, max_topics=10,
    )
    assert result["topics_compacted"] >= 4
    assert result["cards_slimmed"] >= 1
    active = store.list_topics(pid)
    assert len(active) <= 10
    assert all(t["status"] == "active" for t in active)
    assert pinned["topic_id"] in {t["topic_id"] for t in active}
    assert "pinned-card" in {t["slug"] for t in active}
    assert "fat-card" in {t["slug"] for t in active}
    fat_after = store.find_topic_by_id(fat["topic_id"])
    assert fat_after["status"] == "active"
    assert compiler.estimate_tokens(fat_after["body_md"]) < compiler.estimate_tokens(old_body)
    assert "旧结论：使用旧方案A" in fat_after["superseded_md"]
    assert "端口 8080" in fat_after["body_md"]

    items = store.list_consolidation_items(result["run_id"])
    slim_items = [i for i in items if (i.get("after_json") or {}).get("body_md") and
                  (i.get("before_json") or {}).get("body_md") == old_body]
    assert slim_items, "fat-card before/after snapshot missing"
    assert slim_items[0]["before_json"]["body_md"] == old_body


# =============================================================================
# TC-08 — dry-run zero side effects, undo, idempotency
# =============================================================================


def test_tc08_dry_run_undo_and_idempotency(env):
    store, proj, pid = env["store"], env["proj"], env["pid"]
    store.write_fact(
        content="缓存策略结论：热点数据放在内存，冷数据落盘。",
        project_id=pid, kind="decision", evidence="证据A", source_agent="zcode",
        force_new=True,
    )
    store.write_fact(
        content="缓存策略结论：热点数据放在内存，冷数据落盘！",
        project_id=pid, kind="decision", evidence="证据B", source_agent="zcode",
        force_new=True,
    )
    old_handoff = store.write_fact(
        content="过期交接：两周前的临时事项。",
        project_id=pid, kind="handoff", source_agent="zcode",
    )
    _age_fact(store, old_handoff["fact_id"], 30)
    store.upsert_topic(
        project_id=pid, slug="dup-a", title="重复模块",
        one_liner="重复模块说明", body_md="正文A",
    )
    store.upsert_topic(
        project_id=pid, slug="dup-b", title="重复模块",
        one_liner="重复模块说明", body_md="正文B",
    )
    fat_body = "肥卡开头：端口 8080。\n\n" + ("长内容。" * 1800) + "\n\n旧结论：使用旧方案A。"
    fat = store.upsert_topic(
        project_id=pid, slug="fat", title="肥卡",
        one_liner="超长肥卡", body_md=fat_body, priority=99,
    )
    compiler.compile_project(store, proj, force_agents_sync=True)

    facts_before = _fact_snapshot(store, pid)
    topics_before = _topic_snapshot(store, pid)
    disk_before = _disk_snapshot(env["root"])

    preview = run_consolidation(
        store, project_id=pid, dry_run=True, llm_call=_fake_slim_llm,
    )
    assert preview["dry_run"] is True
    assert preview["run_id"] is None
    assert preview["facts_merged"] >= 1
    assert preview["items_archived"] >= 1
    assert preview["preview_actions"]
    assert _fact_snapshot(store, pid) == facts_before
    assert _topic_snapshot(store, pid) == topics_before
    assert _disk_snapshot(env["root"]) == disk_before

    real = run_consolidation(
        store, project_id=pid, dry_run=False, llm_call=_fake_slim_llm,
    )
    assert real["run_id"]
    assert _fact_snapshot(store, pid) != facts_before
    assert _topic_snapshot(store, pid) != topics_before

    second = run_consolidation(
        store, project_id=pid, dry_run=False, llm_call=_fake_slim_llm,
    )
    assert second["facts_merged"] == 0
    assert second["items_archived"] == 0

    undo = undo_consolidation(store)
    assert undo["undone"] is True
    assert undo["run_id"] == second["run_id"] or undo["run_id"] == real["run_id"]
    # The latest undoable run is the second (idempotent) run; rolling it back
    # must leave the real run's changes intact.  Undo the real run explicitly.
    if undo["run_id"] == second["run_id"]:
        undo = undo_consolidation(store, real["run_id"])
        assert undo["undone"] is True
    assert _fact_snapshot(store, pid) == facts_before
    assert _topic_snapshot(store, pid) == topics_before
    assert _disk_snapshot(env["root"]) == disk_before
    assert store.find_topic_by_id(fat["topic_id"])["body_md"] == fat_body


# =============================================================================
# TC-09 — nightly window / 24h catch-up / same-day no rerun
# =============================================================================


def test_tc09_nightly_scheduling(env):
    store, pid = env["store"], env["pid"]
    settings = {"nightly_consolidate": True, "consolidate_hour": 2}
    update_settings(store, nightly_consolidate=True, consolidate_hour=2)
    session = store.upsert_session_digest(
        agent="zcode", session_id="s1", project_id=pid, cwd=str(env["root"]),
        clean_title="活跃会话", outcome="正在运行中。", updated_at=iso(),
    )
    now_0230 = datetime.now().replace(hour=2, minute=30, second=0, microsecond=0)
    assert should_run_nightly(store, settings, now_0230) is False  # active <15m

    _set_session_age(store, session["session_key"], 20)
    assert should_run_nightly(store, settings, now_0230) is True   # idle + window

    # Automatic tick fires exactly once and records the run.
    state: dict = {}
    first = run_automation_tick(store, now=now_0230, state=state)
    assert first["consolidate"] is not None
    second = run_automation_tick(store, now=now_0230, state=state)
    assert second["consolidate"] is None  # same day → no rerun
    assert should_run_nightly(store, settings, now_0230) is False

    # 25 hours since last run + idle at 14:00 → catch-up run.
    run_id = store.list_consolidation_runs(1)[0]["run_id"]
    with store._write_lock:
        store._conn.execute(
            "UPDATE consolidation_run SET finished_at=? WHERE run_id=?",
            (iso(utcnow() - timedelta(hours=25)), run_id),
        )
    now_1400 = datetime.now().replace(hour=14, minute=0, second=0, microsecond=0)
    assert should_run_nightly(store, settings, now_1400) is True

    daemon = Daemon(store)
    try:
        report = daemon.run_automation_tick(now=now_1400)
        assert "consolidate" in report
        assert daemon.automation_runs == 1
    finally:
        daemon.stop()


# =============================================================================
# TC-10 — HTTP API + Web UI end-to-end
# =============================================================================


def test_tc10_http_api_and_web_ui(server, env):
    store, pid = env["store"], env["pid"]

    settings = get_json(server, "/api/settings")
    assert settings["ok"] is True
    assert "learn_from_sessions" in settings["settings"]
    assert isinstance(settings["pending_count"], int)
    assert isinstance(settings["runs"], list)

    updated = post_json(server, "/api/settings", {
        "learn_from_sessions": True,
        "learn_approval_mode": "auto",
        "nightly_consolidate": True,
    })
    assert updated["settings"]["learn_from_sessions"] is True
    assert updated["settings"]["learn_approval_mode"] == "auto"

    pending = store.write_fact(
        content="API 待确认候选：这条需要人工审批。",
        project_id=pid, kind="decision", source_agent="learn", status="pending",
    )
    review = get_json(server, "/api/review?project_id=" + pid)
    assert review["ok"] is True and review["count"] == 1
    decided = post_json(server, "/api/review/decide", {
        "action": "approve", "fact_id": pending["fact_id"],
        "content": "API 审批修订后的候选结论。",
    })
    assert decided["status"] == "active"
    assert store.get_fact(pending["fact_id"])["user_authored"] == 1

    fact = store.write_fact(
        content="API 置顶测试条目。", project_id=pid, kind="fact", source_agent="zcode",
    )
    pinned = post_json(server, f"/api/facts/{fact['fact_id']}/pin", {"pinned": True})
    assert pinned["ok"] is True and pinned["fact"]["pinned"] == 1
    unpinned = post_json(server, f"/api/facts/{fact['fact_id']}/pin", {"pinned": False})
    assert unpinned["fact"]["pinned"] == 0

    topic = store.upsert_topic(
        project_id=pid, slug="api-topic", title="API 模块",
        one_liner="API 置顶模块", body_md="正文",
    )
    topic_pin = post_json(server, f"/api/topics/{topic['topic_id']}/pin", {"pinned": True})
    assert topic_pin["topic"]["pinned"] == 1

    preview = post_json(server, "/api/consolidate/run", {"project_id": pid, "dry_run": True})
    assert preview["ok"] is True and preview["dry_run"] is True

    real = post_json(server, "/api/consolidate/run", {"project_id": pid, "dry_run": False})
    assert real["ok"] is True and real["run_id"]
    runs = get_json(server, "/api/consolidate/runs")
    assert runs["ok"] is True and any(r["run_id"] == real["run_id"] for r in runs["runs"])

    undone = post_json(server, "/api/consolidate/undo", {"run_id": real["run_id"]})
    assert undone["ok"] is True and undone["undone"] is True

    html = urllib.request.urlopen(server + "/", timeout=10).read().decode("utf-8")
    assert "从对话中学习" in html
    assert "每晚整理" in html
    assert 'data-tab="review"' in html
    assert "135 MB" not in html
    assert "按意思搜索" not in html
    assert "location.reload" not in html
    _assert_js_syntax(html)


def _assert_js_syntax(html: str) -> None:
    match = re.search(r"<script>(.*)</script>", html, re.S)
    assert match, "no <script> block"
    import tempfile

    path = Path(tempfile.gettempdir()) / "smem_switch23_ui_check.js"
    path.write_text(match.group(1), encoding="utf-8")
    try:
        proc = subprocess.run(
            ["node", "--check", str(path)], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60,
        )
        assert proc.returncode == 0, proc.stderr
    finally:
        path.unlink(missing_ok=True)


# =============================================================================
# TC-11 — CLI round-trip
# =============================================================================


def test_tc11_cli_roundtrip(env, capsys):
    store, pid, root = env["store"], env["pid"], env["root"]
    base_args = ["--db", str(env["db"]), "--home", str(env["home"])]

    code = cli.main(base_args + [
        "settings", "--learn", "on", "--approval-mode", "auto",
        "--idle-minutes", "15", "--consolidate", "on",
        "--hour", "3", "--handoff-ttl", "10", "--json",
    ])
    out = capsys.readouterr().out
    assert code == 0
    payload = json.loads(out)
    assert payload["settings"]["learn_from_sessions"] is True
    assert payload["settings"]["consolidate_hour"] == 3

    fact = store.write_fact(
        content="CLI 置顶测试条目。", project_id=pid, kind="fact", source_agent="zcode",
    )
    code = cli.main(base_args + ["pin", fact["fact_id"][:6], "--json"])
    out = capsys.readouterr().out
    assert code == 0
    assert json.loads(out)["pinned"] is True
    assert store.get_fact(fact["fact_id"])["pinned"] == 1

    pending = store.write_fact(
        content="CLI 待确认候选。", project_id=pid, kind="decision",
        source_agent="learn", status="pending",
    )
    code = cli.main(base_args + ["review", "--approve", pending["fact_id"], "--json"])
    out = capsys.readouterr().out
    assert code == 0
    assert json.loads(out)["status"] == "active"

    store.write_fact(
        content="CLI 整理重复条目一：统一使用容器发布。",
        project_id=pid, kind="decision", source_agent="zcode", force_new=True,
    )
    store.write_fact(
        content="CLI 整理重复条目一：统一使用容器发布！",
        project_id=pid, kind="decision", source_agent="zcode", force_new=True,
    )
    old = store.write_fact(
        content="CLI 过期交接：可以归档。", project_id=pid, kind="handoff",
        source_agent="zcode",
    )
    _age_fact(store, old["fact_id"], 30)

    code = cli.main(base_args + [
        "consolidate", "--cwd", str(root), "--dry-run", "--no-llm", "--json",
    ])
    out = capsys.readouterr().out
    assert code == 0
    preview = json.loads(out)
    assert preview["dry_run"] is True and preview["facts_merged"] >= 1

    code = cli.main(base_args + [
        "consolidate", "--cwd", str(root), "--no-llm", "--json",
    ])
    out = capsys.readouterr().out
    assert code == 0
    real = json.loads(out)
    assert real["run_id"]

    code = cli.main(base_args + ["consolidate", "--undo", "--json"])
    out = capsys.readouterr().out
    assert code == 0
    undo_payload = json.loads(out)
    assert undo_payload["undone"] is True


# =============================================================================
# TC-12 — static checks (full pytest regression is command #4)
# =============================================================================


def test_tc12_compileall_and_js_syntax():
    proc = subprocess.run(
        [PYTHON, "-m", "compileall", "-q", "shadow_memory", "tests"],
        cwd=str(REPO_ROOT), capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=300,
    )
    assert proc.returncode == 0, proc.stderr
    from shadow_memory.web_ui import HTML

    _assert_js_syntax(HTML)


# =============================================================================
# TC-13 — default-ON switches, skill auto-sync, lookback/empty-LLM/provenance guards
# =============================================================================


def test_tc13_default_on_skill_sync_and_audit_guards(env):
    from shadow_memory import onboard

    store, pid, home = env["store"], env["pid"], env["home"]

    # 1. Both switches default to ON (True) on a fresh store
    defaults = get_settings(store)
    assert defaults["learn_from_sessions"] is True
    assert defaults["nightly_consolidate"] is True
    assert defaults["learn_approval_mode"] == "review"
    assert defaults["learn_lookback_days"] == 7

    # 2. Skill auto-sync into existing host skill roots + legacy cleanup + clean uninstall
    (home / ".agents" / "skills" / "shadow-memory").mkdir(parents=True)
    (home / ".agents" / "skills" / "shadow-memory" / "SKILL.md").write_text("legacy", encoding="utf-8")
    (home / ".gemini" / "config" / "skills").mkdir(parents=True)
    init_res = onboard.apply_init(dry_run=False, home=home)
    skill_a = home / ".agents" / "skills" / "maplemem" / "SKILL.md"
    skill_g = home / ".gemini" / "config" / "skills" / "maplemem" / "SKILL.md"
    assert skill_a.is_file() and skill_g.is_file()
    assert not (home / ".agents" / "skills" / "shadow-memory").exists()
    assert "learn_from_sessions = true" in skill_a.read_text(encoding="utf-8")
    assert "nightly_consolidate = true" in skill_g.read_text(encoding="utf-8")
    assert len(init_res["skills"]) == 2
    onboard.apply_uninstall(dry_run=False, home=home)
    assert not skill_a.exists() and not skill_g.exists()

    # 3. Lookback window skips ancient (>7d) backlog sessions; empty LLM [] is respected
    store.upsert_session_digest(
        agent="zcode", session_id="sess_ancient_backlog", project_id=pid,
        cwd=r"C:\workspace\learn-demo", clean_title="半个月前的老会话",
        outcome="结论：这是一条超过七天窗口的历史旧会话，默认增量学习不应重扫它。",
        updated_at=iso(utcnow() - timedelta(days=15)),
    )
    store.upsert_session_digest(
        agent="zcode", session_id="sess_trivial_chat", project_id=pid,
        cwd=r"C:\workspace\learn-demo", clean_title="普通寒暄",
        outcome="结论：我已经帮你查看了当前目录结构和临时文件列表，没有任何报错，请指示下一步操作与是否需要继续检查。",
        updated_at=iso(utcnow() - timedelta(minutes=35)),
    )
    learn_res = run_learn_pass(
        store, project_id=pid, home=home,
        llm_call=lambda msgs, cfg: ([], {"input_tokens": 10, "output_tokens": 2}),
    )
    assert learn_res["sessions_skipped"].get("too_old", 0) == 1
    assert learn_res["sessions_processed"] == 1
    assert learn_res["facts_written"] == 0  # LLM [] was NOT overridden by heuristic!

    # 4. Fat-card slimming provenance guard keeps omitted sess_ IDs
    fat_body = (
        "来源会话 sess_keep_me_999 与 01a99999-8888-7777。\n\n"
        + ("技术细节需要保留但正文过长。" * 800)
    )
    fat = store.upsert_topic(
        project_id=pid, slug="fat-prov", title="溯源肥卡",
        one_liner="验证脱水不丢会话ID", body_md=fat_body,
    )
    run_consolidation(
        store, project_id=pid, dry_run=False,
        llm_call=lambda msgs, cfg: (
            {"body_md": "脱水后核心结论：保留全部端口 8080 与配置规则，压缩冗余段落描述。"},
            {"input_tokens": 50, "output_tokens": 20},
        ),
    )
    after_fat = store.find_topic_by_id(fat["topic_id"])
    assert "sess_keep_me_999" in after_fat["body_md"]
    assert "01a99999-8888-7777" in after_fat["body_md"]
