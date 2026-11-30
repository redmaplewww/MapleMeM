"""TC-01..TC-05: tiered memory (L0–L3) and zero-double-billing distillation.

Every test is fully isolated in ``tmp_path``: no test touches the real
``~/.shadow-memory``, ``~/.zcode``, ``~/.codex`` or any project workspace.
LLM protocol tests use an injected fake ``llm_call`` hook (no network);
offline tests never construct a request at all.
"""

from __future__ import annotations

import json
import re
from datetime import timedelta
from pathlib import Path

import pytest

from shadow_memory import cli, compiler as C, distill, native_ingest
from shadow_memory.store import Store, iso, utcnow


# --- fixtures ----------------------------------------------------------------


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("SHADOW_MEMORY_HOME", str(tmp_path / "smem-home"))
    s = Store(tmp_path / "smem-home" / "memory.sqlite")
    yield s
    s.close()


@pytest.fixture()
def proj(tmp_path, store):
    root = tmp_path / "projA"
    root.mkdir()
    return store.ensure_project(str(root), name="projA")


def _old_fact(store: Store, *, content: str, project_id: str, kind: str, days: int = 10):
    fact = store.write_fact(content=content, project_id=project_id, kind=kind)
    old = iso(utcnow() - timedelta(days=days))
    with store._write_lock:
        store._conn.execute(
            "UPDATE memory_fact SET created_at=? WHERE fact_id=?", (old, fact["fact_id"])
        )
    return fact


def _digest(store: Store, project_id: str, cwd: str, session_id: str, outcome: str, title="会话"):
    return store.upsert_session_digest(
        agent="zcode",
        session_id=session_id,
        project_id=project_id,
        cwd=cwd,
        clean_title=title,
        summary=outcome[:120],
        outcome=outcome,
        touched_files=[str(Path(cwd) / "src" / "app.py")],
    )


def _write_card(memory_dir: Path, filename: str, name: str, description: str, origin: str, body: str):
    memory_dir.mkdir(parents=True, exist_ok=True)
    (memory_dir / filename).write_text(
        "---\n"
        f"name: {name}\n"
        f"description: {description}\n"
        "metadata:\n"
        "  node_type: memory\n"
        "  type: project\n"
        f"  originSessionId: {origin}\n"
        "---\n\n"
        f"{body}\n",
        encoding="utf-8",
    )


# --- TC-01 -------------------------------------------------------------------


def test_tc01_topic_redaction_crud_and_stale_handoff(store, proj):
    pid = proj["project_id"]
    topic = store.upsert_topic(
        project_id=pid,
        slug="secret-topic",
        title="密钥与联系方式",
        one_liner="key sk-abcdef1234567890abcdef1234567890 / phone 13812345678",
        body_md="正文包含 sk-abcdef1234567890abcdef1234567890 与 13812345678",
        key_files=["src/app.py"],
        source_refs=["sess_x"],
        category="rule",
        priority=90,
    )
    assert topic["slug"] == "secret-topic"

    rows = store.list_topics(pid)
    assert len(rows) == 1
    read = rows[0]
    assert "sk-abcdef1234567890abcdef1234567890" not in read["one_liner"]
    assert "13812345678" not in read["one_liner"]
    assert "sk-abcdef1234567890abcdef1234567890" not in read["body_md"]
    assert "13812345678" not in read["body_md"]
    assert "[REDACTED]" in read["one_liner"]

    # update in place (same project+slug), still one row
    store.upsert_topic(
        project_id=pid, slug="secret-topic", title="改名", one_liner="新结论", body_md="新正文"
    )
    rows = store.list_topics(pid)
    assert len(rows) == 1
    assert rows[0]["title"] == "改名"

    # 10-day-old handoff is demoted; an equally old decision survives
    handoff_fact = _old_fact(
        store, content="旧交接：等甲方确认彩色图纸", project_id=pid, kind="handoff"
    )
    decision_fact = _old_fact(
        store, content="决策：金额一律用 Decimal", project_id=pid, kind="decision"
    )
    demoted = store.demote_stale_handoffs(pid, max_age_days=7)
    assert demoted == 1

    assert store.get_fact(handoff_fact["fact_id"])["status"] == "expired"
    assert store.get_fact(decision_fact["fact_id"])["status"] == "active"

    facts = store.search_facts(project_id=pid, status="active", limit=100)
    block = C.agents_block(proj, proj_facts=facts)
    assert "旧交接" not in block
    assert "Decimal" in block

    assert store.delete_project_topics(pid) == 1
    assert store.list_topics(pid) == []


# --- TC-02 -------------------------------------------------------------------


def test_tc02_native_ingest_strict_attribution(tmp_path, store):
    home = tmp_path / "home"
    root_a = tmp_path / "projA"
    root_b = tmp_path / "projB"
    root_a.mkdir()
    root_b.mkdir()
    proj_a = store.ensure_project(str(root_a), name="projA")
    proj_b = store.ensure_project(str(root_b), name="projB")

    _digest(store, proj_a["project_id"], str(root_a), "sess_a", "A 项目的一次完整结论。" * 3)
    _digest(store, proj_b["project_id"], str(root_b), "sess_b", "B 项目的一次完整结论。" * 3)

    memory = home / ".zcode" / "cli" / "memories" / "projects" / "proj-hash" / "memory"
    _write_card(
        memory, "card-a.md", "card-a", "A 卡描述", "sess_a",
        "A 的正文，提到 I:/nowhere 也没关系。",
    )
    _write_card(
        memory, "card-b.md", "card-b", "B 卡描述", "sess_b",
        "B 的正文，路径 " + str(root_b),
    )
    (memory / "MEMORY.md").write_text(
        "# Memory Index\n\n"
        "- [卡片A标题](card-a.md) — 索引里的一句话硬结论A\n"
        "- [卡片B标题](card-b.md) — 索引里的一句话硬结论B\n",
        encoding="utf-8",
    )

    codex = home / ".codex" / "memories"
    codex.mkdir(parents=True)
    (codex / "MEMORY.md").write_text(
        "# Task Group: projA / 数据入库\n"
        "scope: A 模块硬结论：19 种后缀白名单，仅 10 种能采出内容。\n"
        f"applies_to: cwd={root_a}; reuse_rule=需要重查运行状态。\n\n"
        "## Task 1: 梳理链路\n\n"
        "### keywords\n\n- 入库, 白名单\n\n"
        "## Reusable knowledge\n\n- 14 类业务实体。\n\n"
        "## Failures and how to do differently\n\n- 压缩包不解包。\n",
        encoding="utf-8",
    )
    (codex / "MEMORY.md").write_text(
        (codex / "MEMORY.md").read_text(encoding="utf-8")
        + "\n# Task Group: 无关项目C / 其他\n"
        "scope: 与试点无关。\n"
        f"applies_to: cwd={tmp_path / 'projC'}; reuse_rule=never.\n\n"
        "## Task 1: nothing\n",
        encoding="utf-8",
    )

    only_a = native_ingest.ingest_all_native(store, home=home, project_id=proj_a["project_id"])
    assert len(only_a["zcode"]) == 1
    assert len(only_a["codex"]) == 1
    assert only_a["total"] == 2

    zc = only_a["zcode"][0]
    assert zc["slug"] == "card-a"
    assert zc["origin_session_id"] == "sess_a"
    assert zc["one_liner"] == "索引里的一句话硬结论A"  # native index wins
    assert zc["source_kind"] == "native_zcode"

    cx = only_a["codex"][0]
    assert cx["source_kind"] == "native_codex"
    assert "19 种后缀" in cx["one_liner"]
    assert "14 类业务实体" in cx["body_md"]

    # project B never leaks into project A, and unknown project C is dropped
    all_entries = native_ingest.ingest_all_native(store, home=home)
    by_slug = {e["slug"]: e for e in all_entries["entries"]}
    assert "card-b" in by_slug and by_slug["card-b"]["project_id"] == proj_b["project_id"]
    assert all("无关项目C" not in e["title"] for e in all_entries["entries"])
    assert len(all_entries["entries"]) == 3  # card-a, card-b, projA task group


# --- TC-03 -------------------------------------------------------------------


def _fake_llm(calls):
    def hook(messages, config):
        payload = json.loads(messages[1]["content"])
        calls.append(payload)
        if payload["task"] == "compact_native_cards":
            cards = payload["cards"]
            assert all(set(c) == {"card_index", "title", "one_liner"} for c in cards)
            groups = min(6, len(cards))
            topics = []
            for g in range(groups):
                idx = list(range(g * len(cards) // groups, (g + 1) * len(cards) // groups))
                if idx:
                    topics.append(
                        {
                            "slug": f"mod-{g}",
                            "title": f"模块{g}",
                            "one_liner": f"模块{g}的一句话结论 {g}",
                            "card_indices": idx,
                        }
                    )
            # make sure every card is covered
            covered = {i for t in topics for i in t["card_indices"]}
            missing = [i for i in range(len(cards)) if i not in covered]
            if missing:
                topics[-1]["card_indices"].extend(missing)
            return {"topics": topics}, {"prompt_tokens": 1200, "completion_tokens": 300}
        if payload["task"] == "distill_gap_sessions":
            ids = [s["session_id"] for s in payload["sessions"]]
            return (
                [
                    {
                        "action": "UPSERT_TOPIC",
                        "slug": "gap-module",
                        "title": "缺口模块",
                        "category": "topic",
                        "one_liner": "缺口结论：19 种后缀里只有 10 种能采出内容",
                        "points": ["压缩包不解包", "置信度 <0.7 静默丢弃"],
                        "key_files": ["src/ingest.py"],
                        "source_session_ids": ids + ["fake_999"],
                    }
                ],
                {"prompt_tokens": 800, "completion_tokens": 200},
            )
        raise AssertionError(payload["task"])

    return hook


def test_tc03_compaction_coverage_hallucination_and_offline(tmp_path, store):
    home = tmp_path / "home"
    root = tmp_path / "projA"
    root.mkdir()
    proj = store.ensure_project(str(root), name="projA")
    pid = proj["project_id"]

    # 15 native cards → compaction request with title+one_liner only
    memory = home / ".zcode" / "cli" / "memories" / "projects" / "h" / "memory"
    origins = [f"sess_native_{i}" for i in range(15)]
    for i, origin in enumerate(origins):
        _write_card(
            memory, f"card-{i}.md", f"card-{i}", f"描述{i}", origin, f"原始正文详情 {i} 号"
        )
        _digest(store, pid, str(root), origin, f"原生卡覆盖的会话 {i} 的完整结论。" * 3)
    (memory / "MEMORY.md").write_text(
        "# Memory Index\n\n"
        + "\n".join(f"- [卡片{i}](card-{i}.md) — 结论{i}" for i in range(15)),
        encoding="utf-8",
    )

    # gap sessions: sess_1 is covered by a native card, sess_2 is not, sess_3 too short
    covered_sid = origins[0]
    _digest(store, pid, str(root), "sess_2", "未覆盖主会话的详细结论：压缩包不解包、置信度闸门 0.7。" * 2)
    _digest(store, pid, str(root), "sess_3", "太短")
    store.upsert_session_digest(
        agent="zcode", session_id="sess_subagent_x", project_id=pid, cwd=str(root),
        clean_title="子代理", outcome="子代理的长结论" * 20,
    )

    calls = []
    hook = _fake_llm(calls)
    stats = distill.distill_project_topics(
        store, proj, home=home, max_topics=10, use_llm=True,
        llm_call=hook, config={"enabled": True},
    )
    assert stats["native_cards_ingested"] == 15
    assert 6 <= stats["native_topics"] <= 10
    assert stats["sessions_skipped_covered"] >= 15
    assert stats["sessions_skipped_subagent"] == 1
    assert stats["sessions_skipped_short"] == 1
    assert stats["llm_calls"] == 2  # 1 compaction + 1 gap batch

    compact_calls = [c for c in calls if c["task"] == "compact_native_cards"]
    gap_calls = [c for c in calls if c["task"] == "distill_gap_sessions"]
    assert len(compact_calls) == 1 and len(gap_calls) == 1

    gap_ids = [s["session_id"] for s in gap_calls[0]["sessions"]]
    assert covered_sid not in gap_ids  # no second billing for covered sessions
    assert "sess_2" in gap_ids
    assert "sess_3" not in gap_ids
    assert "sess_subagent_x" not in gap_ids

    topics = {t["slug"]: t for t in store.list_topics(pid)}
    assert "gap-module" in topics
    assert topics["gap-module"]["source_refs"] == ["sess_2"]  # fake_999 stripped
    # merged native bodies preserve raw details and are redacted-safe
    merged = [t for t in topics.values() if t["slug"].startswith("mod-")]
    assert merged
    assert any("原始正文详情" in t["body_md"] for t in merged)


def test_tc03_hallucinated_sources_are_rejected(tmp_path, store):
    home = tmp_path / "home"
    root = tmp_path / "projH"
    root.mkdir()
    proj = store.ensure_project(str(root), name="projH")
    _digest(store, proj["project_id"], str(root), "sess_h", "真实会话的长结论内容。" * 5)

    def hook(messages, config):
        payload = json.loads(messages[1]["content"])
        assert payload["task"] == "distill_gap_sessions"
        return (
            [
                {
                    "action": "UPSERT_TOPIC",
                    "slug": "fake-topic",
                    "title": "伪造主题",
                    "one_liner": "编造",
                    "source_session_ids": ["fake_999"],
                }
            ],
            {"prompt_tokens": 10, "completion_tokens": 5},
        )

    stats = distill.distill_project_topics(
        store, proj, home=home, use_llm=True, llm_call=hook, config={"enabled": True}
    )
    assert stats["sessions_distilled"] == 0
    assert store.list_topics(proj["project_id"]) == []
    assert any("hallucinated" in w for w in stats["warnings"])


def test_tc03_offline_fallback_never_calls_network(tmp_path, store, monkeypatch):
    root = tmp_path / "projOffline"
    root.mkdir()
    proj = store.ensure_project(str(root), name="projOffline")
    for i in range(4):
        _digest(
            store, proj["project_id"], str(root), f"sess_off_{i}",
            f"离线会话 {i} 的完整结论，包含 19 种后缀与 14 类实体。" * 2,
            title=f"离线任务{i}",
        )

    def boom(*_a, **_kw):  # pragma: no cover - must never run
        raise AssertionError("network must not be touched when use_llm=False")

    monkeypatch.setattr(distill.urllib.request, "urlopen", boom)
    stats = distill.distill_project_topics(
        store, proj, home=tmp_path / "empty-home", use_llm=False, max_topics=6
    )
    assert stats["llm_calls"] == 0
    assert stats["mode"] == "deterministic"
    assert stats["sessions_distilled"] == 4
    topics = store.list_topics(proj["project_id"])
    assert 1 <= len(topics) <= 6
    assert any("19 种后缀" in t["body_md"] for t in topics)


def test_resolve_llm_config_env_and_provider(tmp_path, monkeypatch):
    for key in ("SHADOW_MEMORY_LLM_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("SHADOW_MEMORY_LLM_BASE_URL", raising=False)
    monkeypatch.delenv("SHADOW_MEMORY_LLM_MODEL", raising=False)

    home = tmp_path / "home"
    cfg_dir = home / ".zcode" / "v2"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "provider_config.json").write_text(
        json.dumps(
            {
                "config": {
                    "providerConfigRules": {
                        "providerRules": [
                            {
                                "providerName": "deepseek",
                                "config": {
                                    "access": {"type": "api-key", "apiKey": "k" * 20},
                                    "api": {
                                        "type": "openai-chat-completions",
                                        "baseUrl": "https://api.deepseek.com",
                                    },
                                    "personalModelIds": ["deepseek-v4.1-flash"],
                                    "modelOrder": ["deepseek-v4.1-flash"],
                                },
                            },
                            {
                                "providerName": "anthropic",
                                "config": {
                                    "access": {"type": "api-key", "apiKey": "x" * 20},
                                    "api": {
                                        "type": "anthropic-messages",
                                        "baseUrl": "https://x.example",
                                    },
                                    "personalModelIds": ["claude"],
                                },
                            },
                        ]
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    cfg = distill.resolve_llm_config(home)
    assert cfg["enabled"] is True
    assert cfg["source"] == "provider_config"
    assert cfg["model"] == "deepseek-v4.1-flash"
    assert cfg["base_url"] == "https://api.deepseek.com/v1"

    monkeypatch.setenv("SHADOW_MEMORY_LLM_API_KEY", "env-key")
    monkeypatch.setenv("SHADOW_MEMORY_LLM_BASE_URL", "https://proxy.example/v1")
    monkeypatch.setenv("SHADOW_MEMORY_LLM_MODEL", "custom-model")
    env_cfg = distill.resolve_llm_config(home)
    assert env_cfg["source"] == "env"
    assert env_cfg["model"] == "custom-model"
    assert env_cfg["base_url"] == "https://proxy.example/v1"


# --- TC-04 -------------------------------------------------------------------


def test_tc04_l0_l1_l2_budget_guards(tmp_path, store):
    root = tmp_path / "projBudget"
    root.mkdir()
    proj = store.ensure_project(str(root), name="projBudget")
    pid = proj["project_id"]

    long_body = "核心细节：" + ("参数与坑点说明，定稿文件 pipeline.py。" * 30)
    for i in range(25):
        store.upsert_topic(
            project_id=pid,
            slug=f"module-{i:02d}",
            title=f"业务模块 {i}",
            one_liner=f"模块 {i} 的硬结论：19 种后缀里只有 10 种能采出内容，产物是 report_{i}.docx",
            body_md=long_body + f"（模块 {i}）",
            superseded_md="旧结论：曾经认为全部后缀都能抽取。" if i == 0 else "",
            key_files=[f"src/module_{i}.py", "docs/spec.md"],
            source_refs=[f"sess_{i}"],
            priority=50 + (i % 3),
        )

    store.write_fact(
        content="项目地图：projBudget 在 " + str(root),
        project_id=None,
        scope="global",
        kind="fact",
    )
    store.write_fact(content="全局禁止：任何写操作必须先备份", project_id=None, scope="global", kind="constraint")
    for i in range(6):
        store.write_fact(
            content=f"项目约束 {i}：" + ("这是一条很长的硬约束说明。" * 8),
            project_id=pid,
            kind="constraint" if i % 2 == 0 else "decision",
        )

    out = C.compile_project(store, proj, force_agents_sync=True)
    agents = (root / "AGENTS.md").read_text(encoding="utf-8")
    block = agents.split(C.BLOCK_START)[1].split(C.BLOCK_END)[0]
    assert C.estimate_tokens(block) <= C.AGENTS_BLOCK_HARD_TOKENS == 1100
    assert ".agents/MAP.md" in block
    assert ".agents/topics/" in block

    map_path = root / ".agents" / "MAP.md"
    assert map_path.exists()
    map_text = map_path.read_text(encoding="utf-8")
    assert C.estimate_tokens(map_text) <= 1500
    assert out["map_md_tokens"] == C.estimate_tokens(map_text)
    assert out["topics_active"] == 25

    links = re.findall(r"\]\(topics/([^)]+)\.md\)", map_text)
    assert links
    for slug in links:
        assert (root / ".agents" / "topics" / f"{slug}.md").exists()

    card0 = (root / ".agents" / "topics" / "module-00.md").read_text(encoding="utf-8")
    assert long_body in card0
    assert "旧结论：曾经认为全部后缀都能抽取。" in card0
    assert "## 已取代旧结论" in card0

    # stale topic files are cleaned when the slug disappears
    store.delete_project_topics(pid)
    store.upsert_topic(
        project_id=pid, slug="only-one", title="唯一模块", one_liner="唯一结论", body_md="正文"
    )
    C.compile_project(store, proj, force_agents_sync=True)
    remaining = sorted(p.name for p in (root / ".agents" / "topics").glob("*.md"))
    assert remaining == ["only-one.md"]


# --- TC-05 -------------------------------------------------------------------


def test_tc05_cli_distill_no_llm_pilot_dir_and_onboard_block(tmp_path, store, monkeypatch, capsys):
    monkeypatch.setenv("SHADOW_MEMORY_HOME", str(tmp_path / "smem-home"))
    home = tmp_path / "home"
    root = tmp_path / "projCli"
    root.mkdir()
    pilot = tmp_path / "pilot-out"

    store.ensure_project(str(root), name="projCli")
    for i in range(3):
        _digest(
            store, store.ensure_project(str(root))["project_id"], str(root),
            f"sess_cli_{i}", f"CLI 会话 {i} 的完整结论，产物 report_{i}.docx。" * 3,
            title=f"CLI 任务{i}",
        )

    rc = cli.main(
        [
            "--db", str(store.path), "--home", str(home),
            "distill", "--cwd", str(root), "--pilot-dir", str(pilot),
            "--no-llm", "--json",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0
    payload = json.loads(out)
    assert payload["ok"] is True
    totals = payload["totals"]
    for key in (
        "native_cards_ingested",
        "sessions_distilled",
        "sessions_skipped_covered",
        "topics_active",
        "map_md_tokens",
        "agents_block_tokens",
        "llm_calls",
        "llm_input_tokens",
        "llm_output_tokens",
    ):
        assert key in totals
    assert totals["llm_calls"] == 0
    assert totals["sessions_distilled"] == 3

    assert (pilot / "MAP.md").exists()
    assert (pilot / "AGENTS.md").exists()
    assert (pilot / "topics").is_dir() and list((pilot / "topics").glob("*.md"))
    # pilot isolation: the real project root is untouched
    assert not (root / "AGENTS.md").exists()
    assert not (root / ".agents").exists()

    # onboard block stays exactly four non-empty lines between markers
    from shadow_memory import onboard

    inner = onboard.block_text().split(onboard.MARKER_START)[1].split(onboard.MARKER_END)[0]
    lines = [l for l in inner.splitlines() if l.strip()]
    assert len(lines) == 4
    assert lines[0].startswith("## Shadow Memory")
    assert ".agents/MAP.md" in onboard.block_text()
    assert "smem write" in onboard.block_text() and "smem forget" in onboard.block_text()

# --- Phase 4 review fixes ----------------------------------------------------


def test_compile_idempotent_across_clock_ticks(store, proj, monkeypatch):
    """B1: a second compile must not rewrite merely because the clock ticked."""
    store.write_fact(content="跨秒幂等测试", project_id=proj["project_id"])
    ticks = iter(range(1000))
    monkeypatch.setattr(C, "iso", lambda *a, **k: f"2026-11-30T00:00:{next(ticks)%60:02d}Z")
    first = C.compile_project(store, proj)
    second = C.compile_project(store, proj)
    assert first["written"]
    assert second["written"] == []


def test_extract_paths_and_topic_key_files_are_clean(store, proj):
    """M1: prose after a path must not leak backticks / CJK punctuation."""
    from shadow_memory.collectors.common import extract_paths

    paths = extract_paths("见 D:/仿真平台/dir/_build`，可复现；另见 C:/x/y.py。")
    joined = "|".join(paths)
    assert "D:/仿真平台/dir/_build" in joined
    assert "C:/x/y.py" in joined
    assert "`" not in joined
    for ch in "，。；：、（）":
        assert ch not in joined

    topic = store.upsert_topic(
        project_id=proj["project_id"],
        slug="clean-key-files",
        title="路径清洗",
        one_liner="路径清洗验证",
        key_files=["D:/仿真平台/dir/_build`，可复现", "C:/x/y.py。", "D:/", "D:/仿真平台/a.py"],
    )
    assert topic["key_files"] == ["D:/仿真平台/dir/_build", "C:/x/y.py", "D:/仿真平台/a.py"]


def test_merge_one_liner_keeps_later_core_baseline():
    """M1: a shorter later one-liner must not be dropped by length alone."""
    merged = distill._merge_one_liner(
        "早期边缘会话结论", "14类业务实体、19种后缀白名单仅10种可采；入库分支feat/db-ingest"
    )
    assert "早期边缘会话结论" in merged
    assert "14类业务实体" in merged
    assert len(merged) <= 130


def test_tc_c02_workspace_key_file_resolution(tmp_path, store, monkeypatch):
    """TC-C02: bare key_files resolve to shallowest verified workspace-relative paths."""
    root = tmp_path / "projResolve"
    (root / "sub" / "src").mkdir(parents=True)
    (root / "a_deep" / "b" / "c").mkdir(parents=True)
    (root / "node_modules").mkdir()
    (root / "backup-2026").mkdir()
    (root / "report_2026.md").write_text("root doc", encoding="utf-8")
    (root / "sub" / "src" / "schema.py").write_text("x=1", encoding="utf-8")
    (root / "a_deep" / "b" / "c" / "schema.py").write_text("x=2", encoding="utf-8")
    (root / "node_modules" / "fake.py").write_text("vendored", encoding="utf-8")
    (root / "backup-2026" / "only_in_bak.py").write_text("bak", encoding="utf-8")

    proj = store.ensure_project(str(root), name="projResolve")
    store.upsert_topic(
        project_id=proj["project_id"],
        slug="mod-res",
        title="路径解析模块",
        one_liner="测试工作区路径预解析",
        key_files=["report_2026.md", "schema.py", "fake.py", "only_in_bak.py", "missing.docx"],
    )
    ticks = iter(range(100))
    monkeypatch.setattr(C, "iso", lambda *a, **k: f"2026-11-30T01:00:{next(ticks)%60:02d}Z")
    first = C.compile_project(store, proj, force_agents_sync=True)
    second = C.compile_project(store, proj, force_agents_sync=True)
    assert first["written"] and second["written"] == []

    card = (root / ".agents" / "topics" / "mod-res.md").read_text(encoding="utf-8")
    assert "`./report_2026.md`" in card
    assert "`sub/src/schema.py`" in card
    assert "node_modules" not in card
    assert "backup-2026" not in card
    assert "`missing.docx`" in card


def test_codex_unc_prefix_rollout_summaries_and_incremental_skip(tmp_path, store):
    """Codex \\\\?\\ prefix + rollout_summaries reuse + non-sess_ incremental coverage."""
    home = tmp_path / "home"
    root = tmp_path / "projCodex"
    root.mkdir()
    proj = store.ensure_project(str(root), name="projCodex")
    pid = proj["project_id"]

    # Codex session with UUIDv7 (not starting with sess_)
    tid = "01a22828-5fc1-7ca2-afa2-6dc4760367fd"
    _digest(store, pid, str(root), tid, "Codex 会话的完整结论，已被 rollout_summary 覆盖。" * 3)

    rdir = home / ".codex" / "memories" / "rollout_summaries"
    rdir.mkdir(parents=True)
    (rdir / f"rollout-{tid}.md").write_text(
        f"thread_id: {tid}\n"
        "updated_at: 2026-11-29T17:03:19+00:00\n"
        f"cwd: \\\\?\\{root}\n\n"
        "# 桌宠高帧率动画质检契约\n\n"
        "Rollout context: 16–20 FPS、192x208 透明图集、保护 spritesheet.webp。\n",
        encoding="utf-8",
    )

    calls = []
    def hook(messages, cfg):
        calls.append(messages)
        return [], {"prompt_tokens": 0, "completion_tokens": 0}

    st1 = distill.distill_project_topics(
        store, proj, home=home, max_topics=10, use_llm=True, llm_call=hook, config={"enabled": True}
    )
    assert st1["native_cards_ingested"] == 1
    assert st1["sessions_skipped_covered"] == 1
    assert st1["llm_calls"] == 0  # zero LLM tokens!

    # Second incremental run must also make 0 LLM calls and keep the topic intact
    st2 = distill.distill_project_topics(
        store, proj, home=home, max_topics=10, use_llm=True, llm_call=hook, config={"enabled": True}
    )
    assert st2["llm_calls"] == 0
    assert len(store.list_topics(pid)) == 1

    # Long _merge_one_liner retains both clauses
    m = distill._merge_one_liner(
        "skill 已推仓库 agent-design-table（提交 4e84051），26 张表与 sheet-map 一一对应且校验全过",
        "阶段2定方案：固定五步流水线（收集→解析→生成→校验→交付），模型仅介入解析与生成",
    )
    assert "agent-design-table" in m and "五步流水线" in m and len(m) <= 130
