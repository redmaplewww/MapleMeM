"""Tests for P1 hygiene/repair and P2 deterministic history backfill."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from shadow_memory import backfill as B
from shadow_memory import compiler as C
from shadow_memory.store import Store, iso, utcnow


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "memory.sqlite")
    yield s
    s.close()


def _mk_real_proj(store: Store, root: str, name: str):
    return store.ensure_project(root, name=name)


def test_is_noise_project_path_filters_temp_uuid_and_eval():
    assert B.is_noise_project_path(r"C:\Users\dev\AppData\Local\Temp\live-memory-eval") is True
    assert B.is_noise_project_path(r"C:\Users\dev\.zcode\workspace\97435253-a76f-4edc-b844-22002d785c25") is True
    assert B.is_noise_project_path(r"G:\Projects\d58653ff-6a1d-49a4-a39b-feb9dd9f964d") is True
    assert B.is_noise_project_path(r"G:\Projects\OrderLab") is False
    assert B.is_noise_project_path(r"D:\仿真算例") is False


def test_repair_orphan_digests_and_prune_noise(store):
    p_real = _mk_real_proj(store, r"D:\SimLab", "仿真平台")
    p_noise = _mk_real_proj(store, r"C:\Users\dev\AppData\Local\Temp\eval-xyz", "eval-xyz")

    store.upsert_session_digest(
        agent="zcode", session_id="s-orphan-hit", project_id=None,
        cwd=r"D:\SimLab\backend", clean_title="子目录会话",
        updated_at=iso(utcnow() - timedelta(minutes=10)),
    )
    store.upsert_session_digest(
        agent="zcode", session_id="s-orphan-miss", project_id=None,
        cwd=r"X:\RandomUnknownDir", clean_title="未知目录会话",
        updated_at=iso(utcnow() - timedelta(minutes=10)),
    )
    res = B.repair_orphan_digests(store, prune_noise_projects=True)
    assert res["matched"] == 1
    assert res["unknown"] == 1
    assert res["pruned_noise_projects"] == 1
    assert store.get_project(p_noise["project_id"]) is None
    rows = {r["session_id"]: r["project_id"] for r in store._conn.execute("SELECT session_id, project_id FROM session_digest")}
    assert rows["s-orphan-hit"] == p_real["project_id"]
    assert rows["s-orphan-miss"] == "_unknown"


def test_clean_sync_conflicts_removes_remote_copies(tmp_path):
    proj = tmp_path / "proj"
    agents = proj / C.AGENTS_DIR / "sessions"
    agents.mkdir(parents=True)
    good = agents / "latest.md"
    bad1 = proj / C.AGENTS_DIR / "MEMORY.remote-DESKTOP-ADE2AR9.md"
    bad2 = agents / "s_12345678.remote-DESKTOP-ADE2AR9.md"
    good.write_text("ok", encoding="utf-8")
    bad1.write_text("dup", encoding="utf-8")
    bad2.write_text("dup", encoding="utf-8")

    out = B.clean_sync_conflicts([proj])
    assert out["removed"] == 2
    assert good.exists()
    assert not bad1.exists() and not bad2.exists()


def test_backfill_project_map_and_positions(store):
    p1 = _mk_real_proj(store, r"D:\SimLab", "仿真平台")
    p2 = _mk_real_proj(store, r"D:\OrderLab", "OrderLab")
    for i in range(4):
        store.upsert_session_digest(
            agent="zcode", session_id=f"kb-{i}", project_id=p1["project_id"],
            cwd=p1["root"], clean_title=f"仿真迭代{i}",
            touched_files=["src/main.py", "src/solver.py", "README.md"],
            updated_at=iso(utcnow() - timedelta(hours=i + 1)),
        )
    store.upsert_session_digest(
        agent="codex", session_id="ol-1", project_id=p2["project_id"],
        cwd=p2["root"], clean_title="OrderLab 计费",
        touched_files=["src/pricing.py"],
        updated_at=iso(utcnow() - timedelta(hours=2)),
    )

    pm = B.backfill_project_map(store, max_tokens=200, include_nonexistent=True)
    assert pm["ok"] is True and pm["included"] == 2
    assert pm["est_tokens"] <= 200
    g_facts = store.search_facts(scope="global", status="active")
    assert any("仿真平台" in f["content"] and "OrderLab" in f["content"] for f in g_facts)

    # Idempotent re-run
    pm2 = B.backfill_project_map(store, max_tokens=200, include_nonexistent=True)
    assert pm2["status"] == "unchanged"

    pos = B.backfill_positions(store, include_nonexistent=True)
    assert pos["created"] == 2
    kb_facts = store.search_facts(project_id=p1["project_id"], status="active")
    assert any("src/main.py" in f["content"] and "src/solver.py" in f["content"] for f in kb_facts)
