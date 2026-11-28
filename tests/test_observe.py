"""Tests for the 7-day observation engine (baseline vs post-install metrics).

Every source is a tmp_path fake: no test ever reads the real machine's
``~/.zcode`` / ``~/.claude`` / ``~/.codex`` or the real ``~/.shadow-memory``.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import urllib.request
from datetime import datetime
from pathlib import Path

import pytest

from shadow_memory import api as api_mod
from shadow_memory import cli, observe
from shadow_memory.store import Store

CUTOFF = "2026-11-20T00:00:00Z"


# --- fixtures ----------------------------------------------------------------


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SHADOW_MEMORY_HOME", str(tmp_path / "smem-home"))
    home = tmp_path / "agent-home"
    home.mkdir()
    cwd = tmp_path / "proj"
    cwd.mkdir()
    store = Store(tmp_path / "smem-home" / "memory.sqlite")
    proj = store.ensure_project(str(cwd))
    # Pytest's tmp_path lives under the system temp dir, which F1 excludes by default.
    # Disable temp-dir auto-exclusion for generic tests; dedicated exclusion tests turn it on.
    store.observe_set_config(**{observe.CONFIG_EXCLUDE_TEMP_DIRS: "0"})
    # Seed real facts created before 2026-11-17 so strict F4 citation matching can be exercised.
    for fid, txt in (
        ("a1b2c30000000001", "结论 a1b2c3 历史架构方案已定稿"),
        ("d4e5f60000000002", "决策 d4e5f6 缓存统一走本机 SQLite"),
        ("0f0f0f0000000003", "红线 0f0f0f 禁止明文密钥落库"),
        ("9f9f9f0000000004", "跨代理同步规则 9f9f9f 需走增量游标"),
    ):
        store._conn.execute(
            "INSERT INTO memory_fact(fact_id,scope,project_id,kind,content,evidence,confidence,"
            "status,supersedes_id,superseded_by,source_agent,source_session,ttl_days,created_at,updated_at) "
            "VALUES(?,'project',?,'decision',?,'',0.9,'active',NULL,NULL,'zcode','',NULL,'2026-11-15T00:00:00Z','2026-11-15T00:00:00Z')",
            (fid, proj["project_id"], txt),
        )
    store._conn.commit()
    yield {"store": store, "home": home, "cwd": cwd, "tmp": tmp_path}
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


def _http(base: str, path: str, payload=None):
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(
        base + path,
        data=data,
        headers={"Content-Type": "application/json"},
        method="GET" if payload is None else "POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode())


def _ms(day_iso: str) -> int:
    return int(datetime.fromisoformat(day_iso.replace("Z", "+00:00")).timestamp() * 1000)


# --- fixture builders ---------------------------------------------------------


def _make_zcode_db(home: Path, sessions):
    db = home / ".zcode" / "cli" / "db" / "db.sqlite"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db))
    conn.executescript(
        """
        CREATE TABLE session(id TEXT PRIMARY KEY, directory TEXT, title TEXT,
                             time_created INTEGER, time_updated INTEGER);
        CREATE TABLE message(id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER,
                             data TEXT, sequence INTEGER);
        CREATE TABLE part(id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT,
                          data TEXT, sequence INTEGER);
        CREATE TABLE tool_usage(id TEXT PRIMARY KEY, session_id TEXT, tool_name TEXT,
                                started_at INTEGER);
        CREATE TABLE model_usage(session_id TEXT, input_tokens INTEGER,
                                 cache_read_input_tokens INTEGER,
                                 cache_creation_input_tokens INTEGER);
        """
    )
    for s in sessions:
        conn.execute(
            "INSERT INTO session VALUES (?,?,?,?,?)",
            (s["id"], str(s.get("cwd", "")), s.get("title", "t"), s["created_ms"],
             s["created_ms"]),
        )
        for i, m in enumerate(s.get("messages", [])):
            mid = f"{s['id']}-m{i}"
            meta = {"role": m["role"]}
            if m.get("metadata"):
                meta["metadata"] = m["metadata"]
            conn.execute(
                "INSERT INTO message VALUES (?,?,?,?,?)",
                (mid, s["id"], s["created_ms"], json.dumps(meta), i),
            )
            for j, part in enumerate(m.get("parts", [])):
                conn.execute(
                    "INSERT INTO part VALUES (?,?,?,?,?)",
                    (f"{mid}-p{j}", mid, s["id"], json.dumps(part), j),
                )
        for usage in s.get("usage", []):
            conn.execute(
                "INSERT INTO model_usage VALUES (?,?,?,?)",
                (s["id"], usage[0], usage[1], usage[2]),
            )
    conn.commit()
    conn.close()
    return db


def _zcode_sessions(cwd: Path):
    return [
        {
            # baseline: reads MEMORY.md, cites a short id, then gets corrected
            "id": "sess-base",
            "cwd": cwd,
            "created_ms": _ms("2026-11-17T09:00:00Z"),
            "messages": [
                {"role": "user", "parts": [{"type": "text", "text": "看看影子记忆"}]},
                {
                    "role": "assistant",
                    "parts": [
                        {"type": "text", "text": "先读 .agents/MEMORY.md"},
                        {
                            "type": "tool",
                            "tool": "Read",
                            "state": {"input": {"file_path": str(cwd / ".agents" / "MEMORY.md")}},
                        },
                    ],
                },
                {
                    "role": "assistant",
                    "parts": [{"type": "text", "text": "结论 #a1b2c3 已生效"}],
                },
                {"role": "user", "parts": [{"type": "text", "text": "不对，记错了"}]},
            ],
            "usage": [(100, 900, 0)],
        },
        {
            # active: writes via `smem write`, never reads
            "id": "sess-write",
            "cwd": cwd,
            "created_ms": _ms("2026-11-22T10:00:00Z"),
            "messages": [
                {"role": "user", "parts": [{"type": "text", "text": "沉淀结论"}]},
                {
                    "role": "assistant",
                    "parts": [
                        {
                            "type": "tool",
                            "tool": "Bash",
                            "state": {"input": {"command": "smem write -k decision 'hello'"}},
                        }
                    ],
                },
            ],
        },
        {
            # active: reads decisions.md, cites, then gets corrected
            "id": "sess-read",
            "cwd": cwd,
            "created_ms": _ms("2026-11-23T11:00:00Z"),
            "messages": [
                {
                    "role": "assistant",
                    "parts": [
                        {
                            "type": "tool",
                            "tool": "Read",
                            "state": {"input": {"file_path": ".agents/decisions.md"}},
                        }
                    ],
                },
                {"role": "assistant", "parts": [{"type": "text", "text": "按 #d4e5f6 执行"}]},
                {"role": "user", "parts": [{"type": "text", "text": "搞混了，不是这个"}]},
            ],
            "usage": [(500, 500, 0)],
        },
        {
            # active: reads + cites, user stays happy → proxy precision numerator
            "id": "sess-clean",
            "cwd": cwd,
            "created_ms": _ms("2026-11-24T12:00:00Z"),
            "messages": [
                {"role": "user", "parts": [{"type": "text", "text": "继续"}]},
                {
                    "role": "assistant",
                    "parts": [
                        {
                            "type": "tool",
                            "tool": "Read",
                            "state": {"input": {"file_path": ".agents/LIVE_PULSE.md"}},
                        }
                    ],
                },
                {"role": "assistant", "parts": [{"type": "text", "text": "按 #0f0f0f 执行"}]},
            ],
        },
        {
            # outside the ±7d window → must never be recorded
            "id": "sess-old",
            "cwd": cwd,
            "created_ms": _ms("2026-10-01T10:00:00Z"),
            "messages": [{"role": "user", "parts": [{"type": "text", "text": "旧会话"}]}],
        },
    ]


def _make_claude_transcript(home: Path):
    root = home / ".claude" / "projects" / "-proj"
    root.mkdir(parents=True, exist_ok=True)
    path = root / "sess-claude.jsonl"
    lines = [
        {
            "type": "user",
            "sessionId": "sess-claude",
            "cwd": str(root),
            "timestamp": "2026-11-24T10:00:00Z",
            "message": {"role": "user", "content": [{"type": "text", "text": "整理一下"}]},
        },
        {
            "type": "assistant",
            "sessionId": "sess-claude",
            "cwd": str(root),
            "timestamp": "2026-11-24T10:00:05Z",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "name": "Read",
                        "input": {"file_path": ".agents/LIVE_PULSE.md"},
                    }
                ],
                "usage": {
                    "input_tokens": 250,
                    "cache_read_input_tokens": 750,
                    "cache_creation_input_tokens": 0,
                },
            },
        },
        {
            "type": "assistant",
            "sessionId": "sess-claude",
            "cwd": str(root),
            "timestamp": "2026-11-24T10:00:09Z",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "根据 #9f9f9f 结论"}],
            },
        },
        {
            "type": "user",
            "sessionId": "sess-claude",
            "cwd": str(root),
            "timestamp": "2026-11-24T10:01:00Z",
            "message": {
                "role": "user",
                "content": [{"type": "text", "text": "不是这个，别用旧的了"}],
            },
        },
    ]
    path.write_text("\n".join(json.dumps(o, ensure_ascii=False) for o in lines), encoding="utf-8")
    return path


def _make_codex_transcript(home: Path):
    root = home / ".codex" / "sessions" / "2026" / "11" / "25"
    root.mkdir(parents=True, exist_ok=True)
    path = root / "rollout-sess-codex.jsonl"
    lines = [
        {
            "type": "session_meta",
            "timestamp": "2026-11-25T08:00:00Z",
            "payload": {"id": "sess-codex", "cwd": str(root)},
        },
        {
            "type": "event_msg",
            "timestamp": "2026-11-25T08:00:01Z",
            "payload": {"type": "user_message", "message": "继续"},
        },
        {
            "type": "response_item",
            "timestamp": "2026-11-25T08:00:02Z",
            "payload": {
                "type": "function_call",
                "name": "shell",
                "arguments": json.dumps({"command": "cat .agents/decisions.md"}),
            },
        },
        {
            "type": "response_item",
            "timestamp": "2026-11-25T08:00:05Z",
            "payload": {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "已按 #0f0f0f 执行"}],
            },
        },
        {
            "type": "event_msg",
            "timestamp": "2026-11-25T08:00:09Z",
            "payload": {
                "type": "token_count",
                "info": {
                    "total_token_usage": {
                        "input_tokens": 400,
                        "cached_input_tokens": 1200,
                    }
                },
            },
        },
    ]
    path.write_text("\n".join(json.dumps(o, ensure_ascii=False) for o in lines), encoding="utf-8")
    return path


def _events_by_session(store):
    return {e["session_id"]: e for e in store.observe_events()}


# --- experiment lifecycle ----------------------------------------------------


def test_init_experiment_locks_and_preserves_cutoff(env):
    store = env["store"]
    first = observe.init_experiment(store, cutoff_iso=CUTOFF, window_days=7)
    assert first["baseline_cutoff_iso"] == CUTOFF
    assert first["window_days"] == 7
    assert first["created"] is True

    # a second start must not move the boundary
    second = observe.init_experiment(store, cutoff_iso="2026-12-01T00:00:00Z")
    assert second["baseline_cutoff_iso"] == CUTOFF
    assert second["created"] is False

    # ... unless explicitly reset
    third = observe.init_experiment(
        store, cutoff_iso="2026-12-01T00:00:00Z", window_days=3, reset=True
    )
    assert third["baseline_cutoff_iso"] == "2026-12-01T00:00:00Z"
    assert third["window_days"] == 3
    assert store.observe_config()[observe.CONFIG_CUTOFF] == "2026-12-01T00:00:00Z"


def test_init_experiment_defaults_to_now(env):
    store = env["store"]
    info = observe.init_experiment(store)
    assert info["baseline_cutoff_iso"].endswith("Z")
    assert store.observe_config()[observe.CONFIG_WINDOW] == "7"


# --- ZCode scanning ----------------------------------------------------------


def test_scan_zcode_classifies_and_detects_signals(env):
    store = env["store"]
    observe.init_experiment(store, cutoff_iso=CUTOFF, window_days=7)
    _make_zcode_db(env["home"], _zcode_sessions(env["cwd"]))

    scan = observe.scan_sessions(store, home=env["home"])
    assert scan["ok"] is True
    assert scan["events"] == {"total": 4, "baseline": 1, "active": 3}
    assert scan["by_agent"] == {"zcode": 4}
    assert scan["errors"] == []

    events = _events_by_session(store)
    assert set(events) == {"sess-base", "sess-write", "sess-read", "sess-clean"}
    assert "sess-old" not in events  # outside the ±window

    base = events["sess-base"]
    assert base["period"] == "baseline"
    assert base["triggered_read"] == 1
    assert base["triggered_write"] == 0
    assert base["cited_fact"] == 1
    assert base["user_correction"] == 1
    assert base["read_files"] == [".agents/memory.md"]
    assert base["cache_hit_rate"] == 90.0
    assert base["day"] == "2026-11-17"
    assert base["event_key"] == "zcode:sess-base"
    assert base["project_id"]  # cwd exists → stable project hash

    write = events["sess-write"]
    assert write["period"] == "active"
    assert write["triggered_read"] == 0
    assert write["triggered_write"] == 1
    assert write["cited_fact"] == 0
    assert write["cache_hit_rate"] == -1.0

    read = events["sess-read"]
    assert read["period"] == "active"
    assert read["triggered_read"] == 1
    assert read["read_files"] == [".agents/decisions.md"]
    assert read["cited_fact"] == 1
    assert read["user_correction"] == 1
    assert read["cache_hit_rate"] == 50.0

    clean = events["sess-clean"]
    assert clean["triggered_read"] == 1
    assert clean["cited_fact"] == 1
    assert clean["user_correction"] == 0

    # metric roll-up: active = 3 sessions, 2 reads, 1 write, 1 clean read
    report = observe.build_report(store)
    assert report["baseline"]["sessions"] == 1
    assert report["baseline"]["trigger_read_rate"] == 100.0
    assert report["baseline"]["no_correction_rate"] == 0.0
    assert report["active"]["sessions"] == 3
    assert report["active"]["trigger_read_rate"] == 66.7
    assert report["active"]["trigger_write_rate"] == 33.3
    assert report["active"]["no_correction_rate"] == 50.0
    assert report["active"]["cited_rate"] == 100.0
    assert report["active"]["avg_cache_hit_rate"] == 50.0


def test_scan_is_idempotent_and_preserves_audit(env):
    store = env["store"]
    observe.init_experiment(store, cutoff_iso=CUTOFF)
    _make_zcode_db(env["home"], _zcode_sessions(env["cwd"]))
    observe.scan_sessions(store, home=env["home"])

    res = observe.audit_event(store, "sess-base", "wrong", "引错了旧结论")
    assert res["updated"] == 1
    assert res["label"] == "wrong"

    observe.scan_sessions(store, home=env["home"])
    again = _events_by_session(store)["sess-base"]
    assert again["audit_label"] == "wrong"
    assert again["audit_note"] == "引错了旧结论"
    # still exactly one row per session
    assert len(store.observe_events()) == 4


def test_scan_without_cutoff_initialises_one(env):
    store = env["store"]
    _make_zcode_db(env["home"], _zcode_sessions(env["cwd"]))
    scan = observe.scan_sessions(store, home=env["home"], window_days=7)
    assert scan["baseline_cutoff_iso"]
    assert store.observe_config()[observe.CONFIG_CUTOFF] == scan["baseline_cutoff_iso"]


def test_scan_tolerates_missing_sources(env):
    scan = observe.scan_sessions(env["store"], home=env["home"])
    assert scan["events"]["total"] == 0
    assert scan["errors"] == []


# --- Claude Code / Codex scanning --------------------------------------------


def test_scan_claude_jsonl(env):
    store = env["store"]
    observe.init_experiment(store, cutoff_iso=CUTOFF)
    _make_claude_transcript(env["home"])

    scan = observe.scan_sessions(store, home=env["home"])
    assert scan["by_agent"] == {"claude-code": 1}

    event = _events_by_session(store)["sess-claude"]
    assert event["period"] == "active"
    assert event["triggered_read"] == 1
    assert event["read_files"] == [".agents/live_pulse.md"]
    assert event["cited_fact"] == 1
    assert event["user_correction"] == 1
    assert event["cache_hit_rate"] == 75.0
    assert event["day"] == "2026-11-24"


def test_scan_codex_jsonl(env):
    store = env["store"]
    observe.init_experiment(store, cutoff_iso=CUTOFF)
    _make_codex_transcript(env["home"])

    scan = observe.scan_sessions(store, home=env["home"])
    assert scan["by_agent"] == {"codex": 1}

    event = _events_by_session(store)["sess-codex"]
    assert event["agent"] == "codex"
    assert event["period"] == "active"
    assert event["triggered_read"] == 1
    assert event["read_files"] == [".agents/decisions.md"]
    assert event["cited_fact"] == 1
    assert event["user_correction"] == 0
    assert event["cache_hit_rate"] == 75.0


# --- report / markdown -------------------------------------------------------


def _seed_all(env):
    observe.init_experiment(env["store"], cutoff_iso=CUTOFF)
    _make_zcode_db(env["home"], _zcode_sessions(env["cwd"]))
    _make_claude_transcript(env["home"])
    _make_codex_transcript(env["home"])
    observe.scan_sessions(env["store"], home=env["home"])


def test_build_report_structure_and_audit_metrics(env):
    store = env["store"]
    _seed_all(env)

    report = observe.build_report(store, pending_limit=10)
    assert report["baseline_cutoff_iso"] == CUTOFF
    assert report["window_days"] == 7
    assert report["period_labels"]["baseline"] == "配置前基线"

    # daily trend: one row per (day, period), sorted by date
    dates = [(d["date"], d["period"]) for d in report["daily"]]
    assert dates == sorted(dates)
    assert ("2026-11-17", "baseline") in dates
    assert ("2026-11-23", "active") in dates

    # pending audit: every triggered read session, newest first, max 10
    pending_ids = [p["session_id"] for p in report["pending_audit"]]
    assert len(pending_ids) == 5
    assert pending_ids[0] == "sess-codex"
    assert all(p["session_id"] != "sess-write" for p in report["pending_audit"])

    # human audit maths: 1 correct + 1 wrong → 50%
    observe.audit_event(store, "sess-base", "wrong")
    observe.audit_event(store, "sess-clean", "correct")
    observe.audit_event(store, "sess-codex", "na")  # never counted
    audited = observe.build_report(store)
    assert audited["baseline"]["audited_count"] == 1
    assert audited["baseline"]["audited_precision"] == 0.0
    assert audited["active"]["audited_count"] == 1
    assert audited["active"]["audited_precision"] == 100.0
    assert [p["session_id"] for p in audited["pending_audit"]].count("sess-clean") == 0


def test_audit_event_prefix_and_errors(env):
    store = env["store"]
    _seed_all(env)

    # 8-char prefix resolves
    res = observe.audit_event(store, "sess-cle", "correct", "ok")
    assert res["session_id"] == "sess-clean"
    assert res["label"] == "correct"
    assert _events_by_session(store)["sess-clean"]["audit_note"] == "ok"

    # event key works too
    res2 = observe.audit_event(store, "zcode:sess-read", "wrong")
    assert res2["session_id"] == "sess-read"

    with pytest.raises(ValueError):
        observe.audit_event(store, "sess-clean", "maybe")
    with pytest.raises(KeyError):
        observe.audit_event(store, "nope-nope", "correct")


def test_render_and_export_markdown(env):
    store = env["store"]
    _seed_all(env)
    observe.audit_event(store, "sess-clean", "correct")

    report = observe.build_report(store)
    md = observe.render_markdown_report(report)
    assert "# shadow-memory · 7 天触发率与准确率观测报告" in md
    assert "配置前基线" in md and "配置后实测" in md
    assert "触发读记忆率" in md and "平均 Prompt Cache 命中率" in md
    assert "每日趋势" in md
    assert "2026-11-17" in md
    assert "sess-base" in md  # still pending, so it shows up as an audit candidate

    path = Path(observe.export_report(report))
    assert path.exists()
    assert path.name.startswith("observe-") and path.suffix == ".md"
    assert "配置后实测" in path.read_text(encoding="utf-8")


# --- HTTP API ----------------------------------------------------------------


def test_api_observe_endpoints(env, server):
    _make_zcode_db(env["home"], _zcode_sessions(env["cwd"]))
    observe.init_experiment(env["store"], cutoff_iso=CUTOFF)

    flat = _http(server, "/api/observe")
    assert flat["ok"] is True
    assert flat["active"]["sessions"] == 0  # nothing scanned yet
    assert flat["baseline_cutoff_iso"] == CUTOFF

    scanned = _http(server, "/api/observe/scan", {})
    assert scanned["ok"] is True
    assert scanned["scan"]["events"] == {"total": 4, "baseline": 1, "active": 3}
    assert scanned["report"]["active"]["sessions"] == 3

    after = _http(server, "/api/observe")
    assert after["active"]["sessions"] == 3
    assert len(after["pending_audit"]) == 3  # sess-base / sess-read / sess-clean

    audited = _http(
        server,
        "/api/observe/audit",
        {"session_id": "sess-cle", "label": "correct", "note": "对"},
    )
    assert audited["ok"] is True
    assert audited["session_id"] == "sess-clean"
    assert _http(server, "/api/observe")["active"]["audited_count"] == 1


def test_api_observe_scan_reset_locks_new_cutoff(env, server):
    _make_zcode_db(env["home"], _zcode_sessions(env["cwd"]))
    observe.init_experiment(env["store"], cutoff_iso=CUTOFF)

    res = _http(server, "/api/observe/scan", {"reset": True, "window_days": 7})
    cutoff = res["report"]["baseline_cutoff_iso"]
    assert cutoff != CUTOFF
    assert env["store"].observe_config()[observe.CONFIG_CUTOFF] == cutoff


def test_api_observe_audit_errors(env, server):
    _seed_all(env)
    with pytest.raises(urllib.error.HTTPError) as exc:
        _http(server, "/api/observe/audit", {"session_id": "sess-clean"})
    assert exc.value.code == 400

    with pytest.raises(urllib.error.HTTPError) as exc2:
        _http(server, "/api/observe/audit", {"session_id": "ghost", "label": "correct"})
    assert exc2.value.code == 404


# --- CLI ---------------------------------------------------------------------


def test_cli_observe_start_run_audit(env, capsys):
    _make_zcode_db(env["home"], _zcode_sessions(env["cwd"]))
    common = ["--db", str(env["store"].path), "--home", str(env["home"])]

    # 1. lock the cutoff explicitly so fixtures land in the right periods
    observe.init_experiment(env["store"], cutoff_iso=CUTOFF)

    # 2. run + save
    rc = cli.main(common + ["observe", "run", "--save"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "7 天观测对比" in out
    assert "配置前" in out and "配置后" in out
    assert "日报已写入" in out

    # 3. audit by prefix
    rc = cli.main(common + ["observe", "audit", "sess-cle", "--label", "correct", "--note", "ok"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "已打标" in out
    assert _events_by_session(env["store"])["sess-clean"]["audit_label"] == "correct"

    # 4. flag aliases work (--wrong)
    rc = cli.main(common + ["observe", "audit", "sess-read", "--wrong"])
    assert rc == 0
    assert _events_by_session(env["store"])["sess-read"]["audit_label"] == "wrong"

    # 5. start re-locks (after --reset) and prints the baseline snapshot
    rc = cli.main(common + ["observe", "start", "--window", "7", "--reset"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "观测分界线" in out
    assert env["store"].observe_config()[observe.CONFIG_CUTOFF] != CUTOFF


def test_cli_observe_errors(env, capsys):
    store = env["store"]
    common = ["--db", str(store.path), "--home", str(env["home"])]

    rc = cli.main(common + ["observe", "audit", "ghost", "--label", "correct"])
    assert rc == 2
    assert "错误" in capsys.readouterr().err

    rc = cli.main(common + ["observe", "audit", "ghost"])
    assert rc == 2  # no label at all


def test_cli_observe_without_action_prints_usage(env, capsys):
    rc = cli.main(["--db", str(env["store"].path), "observe"])
    assert rc == 2
    assert "observe start|run|audit" in capsys.readouterr().err


def test_injected_vs_triggered_read_split(env):
    """Passive AGENTS.md / hook injection must not inflate triggered_read."""
    store = env["store"]
    observe.init_experiment(store, cutoff_iso=CUTOFF)
    _make_zcode_db(
        env["home"],
        [
            {
                "id": "sess-injected-only",
                "cwd": env["cwd"],
                "created_ms": _ms("2026-11-21T10:00:00Z"),
                "messages": [
                    {
                        "role": "user",
                        "visibility": "model-only",
                        "parts": [
                            {
                                "type": "text",
                                "text": "<!-- shadow-memory-index:start -->\n### 全局地图与红线\n- #a1b2c3 已存在事实",
                            }
                        ],
                    },
                    {"role": "user", "parts": [{"type": "text", "text": "检查规范"}]},
                    {"role": "assistant", "parts": [{"type": "text", "text": "按 #a1b2c3 规则执行。"}]},
                ],
            }
        ],
    )
    observe.scan_sessions(store, home=env["home"])
    ev = _events_by_session(store)["sess-injected-only"]
    assert ev["injected"] == 1
    assert ev["triggered_read"] == 0
    assert ev["cited_fact"] == 1
    rep = observe.build_report(store)
    assert rep["active"]["injected"] == 1
    assert rep["active"]["injected_rate"] == 100.0
    assert rep["active"]["triggered_read"] == 0
    assert rep["active"]["trigger_read_rate"] == 0.0
    md = observe.render_markdown_report(rep)
    assert "被动注入率" in md

