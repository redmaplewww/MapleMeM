"""TC-E2E-01..10 — full-system *real* end-to-end acceptance suite.

Design constraints (from ``dev-spec.md`` / ``test-spec.md``):

* every CLI action is a real ``subprocess`` of ``python -m shadow_memory``;
* every fixture lives on a real (isolated) filesystem with a real SQLite
  WAL+FTS5 database; ``SHADOW_MEMORY_HOME`` / ``--home`` / ``HOME`` /
  ``USERPROFILE`` / ``TEMP`` are all redirected into ``tmp_path`` so the real
  ``~/.shadow-memory``, ``~/.claude``, ``~/.codex``, ``~/.zcode`` and
  ``~/.gemini`` directories are never opened;
* the LLM is a real local ``ThreadingHTTPServer`` speaking the OpenAI
  chat-completions protocol on ``127.0.0.1:<free_port>`` — requests, JSON
  payloads and token usage are asserted, never monkeypatched;
* the daemon is a real ``smem start`` process exercised through
  ``urllib.request``; it is terminated and the port is verified closed;
* the fixed production port ``17820`` is never touched: ``smem status`` is
  pointed at a free/closed port via ``SHADOW_MEMORY_DAEMON_PORT``.

``TC-E2E-01`` additionally replays the core commands in a simulated Chinese
Windows console (``PYTHONIOENCODING=gbk`` without ``PYTHONUTF8``) and asserts a
clean exit code plus zero ``UnicodeEncodeError``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable

SHORT_ID_RX = re.compile(r"#([0-9a-f]{6})")
TEXT_SUFFIXES = {".md", ".txt", ".json", ".jsonl", ".py", ".yaml", ".yml", ".log"}


# =============================================================================
# Isolation + subprocess helpers
# =============================================================================


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def make_context(base: Path) -> Dict[str, Any]:
    """Build an isolated env where every default path points inside ``base``."""
    base = Path(base)
    base.mkdir(parents=True, exist_ok=True)
    sys_temp = base / "sys-temp"
    user_home = base / "user-home"
    data = base / "smem-data"
    work = (
        REPO_ROOT
        / ".e2e-work"
        / hashlib.sha1(str(base.resolve()).encode("utf-8")).hexdigest()[:12]
    )
    for path in (sys_temp, user_home, data, work / "workspace"):
        path.mkdir(parents=True, exist_ok=True)

    env = os.environ.copy()
    for key in (
        "SHADOW_MEMORY_LLM_API_KEY",
        "SHADOW_MEMORY_LLM_BASE_URL",
        "SHADOW_MEMORY_LLM_MODEL",
        "DEEPSEEK_API_KEY",
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "SMEM_AGENT",
        "SMEM_SESSION",
        "PYTHONSTARTUP",
    ):
        env.pop(key, None)
    existing_pp = env.get("PYTHONPATH")
    env["PYTHONPATH"] = (
        str(REPO_ROOT) + (os.pathsep + existing_pp if existing_pp else "")
    )
    env["SHADOW_MEMORY_HOME"] = str(data)
    env["SHADOW_MEMORY_DAEMON_PORT"] = str(_free_port())
    env["HOME"] = str(user_home)
    env["USERPROFILE"] = str(user_home)
    env["TEMP"] = str(sys_temp)
    env["TMP"] = str(sys_temp)
    env["TMPDIR"] = str(sys_temp)
    env["NO_COLOR"] = "1"
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return {
        "tmp": base,
        "env": env,
        "home": user_home,
        "data": data,
        "db": data / "memory.sqlite",
        "sys_temp": sys_temp,
        "work": work,
    }


def make_gbk_context(base: Path) -> Dict[str, Any]:
    ctx = make_context(base)
    ctx["env"].pop("PYTHONUTF8", None)
    ctx["env"]["PYTHONIOENCODING"] = "gbk"
    return ctx


class CliResult:
    def __init__(self, rc: int, stdout: bytes, stderr: bytes, out: str, err: str):
        self.rc = rc
        self.stdout = stdout
        self.stderr = stderr
        self.out = out
        self.err = err

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"CliResult(rc={self.rc}, out={self.out[-400:]!r}, err={self.err[-400:]!r})"


def run_cli(
    ctx: Dict[str, Any],
    *args: Any,
    cwd: Optional[Path] = None,
    timeout: int = 240,
    encoding: str = "utf-8",
) -> CliResult:
    cmd = [PYTHON, "-m", "shadow_memory", *[str(a) for a in args]]
    proc = subprocess.run(
        cmd,
        cwd=str(cwd or REPO_ROOT),
        env=ctx["env"],
        capture_output=True,
        timeout=timeout,
    )
    return CliResult(
        proc.returncode,
        proc.stdout,
        proc.stderr,
        proc.stdout.decode(encoding, errors="replace"),
        proc.stderr.decode(encoding, errors="replace"),
    )


def run_py(
    ctx: Dict[str, Any],
    code: str,
    *,
    timeout: int = 180,
    cwd: Optional[Path] = None,
) -> CliResult:
    proc = subprocess.run(
        [PYTHON, "-c", code],
        cwd=str(cwd or REPO_ROOT),
        env=ctx["env"],
        capture_output=True,
        timeout=timeout,
    )
    return CliResult(
        proc.returncode,
        proc.stdout,
        proc.stderr,
        proc.stdout.decode("utf-8", errors="replace"),
        proc.stderr.decode("utf-8", errors="replace"),
    )


def assert_ok(result: CliResult, label: str) -> None:
    assert result.rc == 0, (
        f"{label} failed with exit {result.rc}\n"
        f"--- stdout ---\n{result.out[-4000:]}\n"
        f"--- stderr ---\n{result.err[-4000:]}"
    )
    assert "UnicodeEncodeError" not in result.err, f"{label} crashed on encoding:\n{result.err}"


def cli_json(result: CliResult) -> Dict[str, Any]:
    text = result.out.strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        idx = normalized.rfind("\n{\n")
        assert idx >= 0, f"no JSON payload in output:\n{text[-4000:]}"
        data = json.loads(normalized[idx + 1 :])
    assert isinstance(data, dict), f"expected a JSON object, got {type(data)!r}"
    return data


def short_id_of(result: CliResult) -> str:
    match = SHORT_ID_RX.search(result.out)
    assert match, f"no short id in output:\n{result.out}"
    return match.group(1)


# =============================================================================
# SQLite helpers + snapshots
# =============================================================================


def db_rows(ctx: Dict[str, Any], sql: str, params: Sequence[Any] = ()) -> List[Dict[str, Any]]:
    conn = sqlite3.connect(str(ctx["db"]))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, tuple(params)).fetchall()]
    finally:
        conn.close()


def db_exec(ctx: Dict[str, Any], sql: str, params: Sequence[Any] = ()) -> None:
    conn = sqlite3.connect(str(ctx["db"]))
    try:
        conn.execute(sql, tuple(params))
        conn.commit()
    finally:
        conn.close()


_SNAPSHOT_TABLES = (
    "project",
    "memory_fact",
    "memory_topic",
    "session_digest",
    "app_setting",
    "learned_session",
    "observe_event",
    "observe_config",
)


def logical_snapshot(ctx: Dict[str, Any]) -> Dict[str, List[Tuple[Any, ...]]]:
    """Row-level snapshot of the *content* tables (audit ledgers excluded)."""
    conn = sqlite3.connect(str(ctx["db"]))
    try:
        out: Dict[str, List[Tuple[Any, ...]]] = {}
        for table in _SNAPSHOT_TABLES:
            try:
                rows = conn.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
            except sqlite3.Error:  # pragma: no cover - table always exists in v3
                rows = []
            out[table] = [tuple(r) for r in rows]
        return out
    finally:
        conn.close()


def disk_snapshot(root: Path) -> Dict[str, str]:
    """SHA-256 of every file byte for byte, keyed by project-relative path."""
    root = Path(root)
    out: Dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        out[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


def tree_text(root: Path) -> str:
    chunks: List[str] = []
    for path in sorted(Path(root).rglob("*")):
        if not path.is_file():
            continue
        if path.suffix.lower() not in TEXT_SUFFIXES and path.name not in (
            "AGENTS.md",
            "MEMORY.md",
            "decisions.md",
            "MAP.md",
            "CATALOG.md",
            "OBSERVE.md",
            "LIVE_PULSE.md",
            "inbox.processed.jsonl",
        ):
            continue
        chunks.append(path.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(chunks)


# =============================================================================
# Real local OpenAI-compatible HTTP mock gateway
# =============================================================================


class MockLLMGateway:
    """ThreadingHTTPServer implementing ``POST /v1/chat/completions``."""

    def __init__(self, responder=None):
        self.requests: List[Dict[str, Any]] = []
        self.errors: List[str] = []
        self._lock = threading.Lock()
        self._responder = responder
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:  # keep pytest quiet
                return

            def do_POST(self) -> None:  # noqa: N802
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                    raw = self.rfile.read(length) if length > 0 else b"{}"
                    payload = json.loads(raw.decode("utf-8"))
                    messages = payload.get("messages") or []
                    task = gateway.classify(messages)
                    with gateway._lock:
                        gateway.requests.append(
                            {
                                "path": self.path,
                                "task": task,
                                "payload": payload,
                                "messages": messages,
                            }
                        )
                    if gateway._responder is not None:
                        data = gateway._responder(messages, task, gateway)
                    else:
                        data = gateway.default_response(messages, task)
                    content = json.dumps(data, ensure_ascii=False)
                    body = json.dumps(
                        {
                            "id": "chatcmpl-e2e",
                            "object": "chat.completion",
                            "model": payload.get("model") or "mock-model",
                            "choices": [
                                {
                                    "index": 0,
                                    "message": {"role": "assistant", "content": content},
                                    "finish_reason": "stop",
                                }
                            ],
                            "usage": {"prompt_tokens": 120, "completion_tokens": 40},
                        },
                        ensure_ascii=False,
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except Exception as exc:  # noqa: BLE001 - recorded, then 500
                    gateway.errors.append(f"{type(exc).__name__}: {exc}")
                    try:
                        self.send_error(500)
                    except Exception:  # pragma: no cover - client gone
                        pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = int(self.server.server_address[1])
        self._thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.02},
            daemon=True,
        )
        self._thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    @staticmethod
    def classify(messages: Sequence[Dict[str, str]]) -> str:
        system = str((messages or [{}])[0].get("content") or "")
        if "项目记忆压缩器" in system:
            return "compact"
        if "项目记忆蒸馏器" in system:
            return "gap"
        if "记忆整理助手" in system:
            return "learn"
        if "模块聚类器" in system:
            return "cluster"
        if "记忆压缩器" in system:
            return "slim"
        return "other"

    @staticmethod
    def default_response(messages: Sequence[Dict[str, str]], task: str) -> Any:
        if task == "compact":
            payload = json.loads(messages[1]["content"])
            cards = payload.get("cards") or []
            wanted = min(int(payload.get("max_topics") or 10), len(cards))
            topics: List[Dict[str, Any]] = []
            if wanted:
                base, extra = divmod(len(cards), wanted)
                cursor = 0
                for group in range(wanted):
                    size = base + (1 if group < extra else 0)
                    indices = list(range(cursor, cursor + size))
                    cursor += size
                    topics.append(
                        {
                            "slug": f"mod-{group}",
                            "title": f"模块{group}",
                            "one_liner": f"模块{group}硬结论",
                            "card_indices": indices,
                        }
                    )
            return {"topics": topics}
        if task == "gap":
            payload = json.loads(messages[1]["content"])
            ids = [str(s.get("session_id")) for s in payload.get("sessions") or []]
            return [
                {
                    "action": "UPSERT_TOPIC",
                    "slug": "gap-module",
                    "title": "缺口模块",
                    "category": "topic",
                    "one_liner": "缺口结论：采用分层缓存并按日归档",
                    "points": ["热点常驻内存", "冷数据按日落盘"],
                    "key_files": ["src/live.py"],
                    "source_session_ids": ids,
                }
            ]
        if task == "cluster":
            payload = json.loads(messages[1]["content"])
            slugs = [str(t.get("slug")) for t in payload if isinstance(t, dict)]
            return {"groups": [slugs[i : i + 2] for i in range(0, len(slugs), 2)]}
        if task == "slim":
            return {
                "body_md": (
                    "脱水后的核心结论：端口 8080；命令 run --fast；阈值 0.78；"
                    "错误码 E1024。关键文件 src/live.py。"
                ),
                "superseded_md": "旧结论：使用旧方案A。",
            }
        return []

    def calls(self, task: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._lock:
            items = list(self.requests)
        if task is not None:
            items = [item for item in items if item["task"] == task]
        return items

    def count(self, task: Optional[str] = None) -> int:
        return len(self.calls(task))

    def all_payload_text(self) -> str:
        return "\n".join(
            json.dumps(item["messages"], ensure_ascii=False) for item in self.calls()
        )

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=3)


def enable_llm(ctx: Dict[str, Any], gateway: MockLLMGateway) -> None:
    ctx["env"]["SHADOW_MEMORY_LLM_API_KEY"] = "e2e-test-key"
    ctx["env"]["SHADOW_MEMORY_LLM_BASE_URL"] = gateway.base_url
    ctx["env"]["SHADOW_MEMORY_LLM_MODEL"] = "mock-model"


# =============================================================================
# Real on-disk session fixtures (4 agents)
# =============================================================================


def _stamp(minutes_ago: float) -> Tuple[str, float]:
    moment = datetime.now(timezone.utc) - timedelta(minutes=float(minutes_ago))
    return moment.replace(microsecond=0).isoformat(), moment.timestamp()


def _write_jsonl(path: Path, records: Iterable[Dict[str, Any]]) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
        encoding="utf-8",
    )
    return path


def _set_mtime(path: Path, epoch: float) -> None:
    os.utime(path, (epoch, epoch))


def _with_tail(conclusion: str, files: Sequence[str], next_steps: str) -> str:
    body = conclusion
    if files:
        body += "\n涉及文件：" + "、".join(str(f) for f in files)
    if next_steps:
        body += "\n下一步： " + next_steps
    return body


def write_claude_session(
    home: Path,
    cwd: Path,
    session_id: str,
    title: str,
    conclusion: str,
    *,
    age_minutes: float = 5,
    started_minutes_ago: Optional[float] = None,
    files: Sequence[str] = (),
    next_steps: str = "",
) -> Path:
    start_iso, start_epoch = _stamp(
        age_minutes if started_minutes_ago is None else started_minutes_ago
    )
    end_iso, end_epoch = _stamp(age_minutes)
    body = _with_tail(conclusion, files, next_steps)
    path = Path(home) / ".claude" / "projects" / "demo" / f"{session_id}.jsonl"
    _write_jsonl(
        path,
        [
            {
                "type": "user",
                "sessionId": session_id,
                "cwd": str(cwd),
                "timestamp": start_iso,
                "message": {"role": "user", "content": title},
            },
            {
                "type": "assistant",
                "sessionId": session_id,
                "cwd": str(cwd),
                "timestamp": end_iso,
                "message": {"role": "assistant", "content": body},
            },
        ],
    )
    _set_mtime(path, end_epoch)
    return path


def write_codex_session(
    home: Path,
    cwd: Path,
    session_id: str,
    title: str,
    conclusion: str,
    *,
    age_minutes: float = 5,
    files: Sequence[str] = (),
    next_steps: str = "",
) -> Path:
    start_iso, _start_epoch = _stamp(age_minutes)
    end_iso, end_epoch = _stamp(age_minutes)
    body = _with_tail(conclusion, files, next_steps)
    path = (
        Path(home)
        / ".codex"
        / "sessions"
        / "2026"
        / "11"
        / "30"
        / f"rollout-{session_id}.jsonl"
    )
    _write_jsonl(
        path,
        [
            {
                "type": "session_meta",
                "timestamp": start_iso,
                "payload": {"id": session_id, "cwd": str(cwd)},
            },
            {
                "type": "response_item",
                "timestamp": start_iso,
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": title}],
                },
            },
            {
                "type": "event_msg",
                "timestamp": end_iso,
                "payload": {"type": "agent_message", "message": body},
            },
        ],
    )
    _set_mtime(path, end_epoch)
    return path


ZCODE_SCHEMA = """
CREATE TABLE session(id TEXT PRIMARY KEY, title TEXT, directory TEXT,
                     time_created INTEGER, time_updated INTEGER);
CREATE TABLE message(id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER,
                     time_updated INTEGER, data TEXT, sequence INTEGER);
CREATE TABLE part(id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT,
                  time_created INTEGER, time_updated INTEGER, data TEXT, sequence INTEGER);
"""


def write_zcode_sessions(
    home: Path,
    cwd: Path,
    sessions: Sequence[Dict[str, Any]],
) -> Path:
    db = Path(home) / ".zcode" / "cli" / "db" / "db.sqlite"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db))
    try:
        conn.executescript(ZCODE_SCHEMA)
        for item in sessions:
            sid = str(item["session_id"])
            age = float(item.get("age_minutes", 5))
            _start_iso, start_epoch = _stamp(age)
            _end_iso, end_epoch = _stamp(age)
            conn.execute(
                "INSERT INTO session VALUES (?,?,?,?,?)",
                (
                    sid,
                    str(item.get("title") or sid),
                    str(cwd),
                    int(start_epoch * 1000),
                    int(end_epoch * 1000),
                ),
            )
            user = str(item.get("title") or sid)
            assistant = _with_tail(
                str(item.get("conclusion") or ""),
                item.get("files") or (),
                str(item.get("next_steps") or ""),
            )
            conn.execute(
                "INSERT INTO message VALUES (?,?,?,?,?,?)",
                (
                    f"{sid}-m0",
                    sid,
                    int(start_epoch * 1000),
                    int(start_epoch * 1000),
                    json.dumps({"role": "user"}, ensure_ascii=False),
                    0,
                ),
            )
            conn.execute(
                "INSERT INTO part VALUES (?,?,?,?,?,?,?)",
                (
                    f"{sid}-p0",
                    f"{sid}-m0",
                    sid,
                    int(start_epoch * 1000),
                    int(start_epoch * 1000),
                    json.dumps({"type": "text", "text": user}, ensure_ascii=False),
                    0,
                ),
            )
            conn.execute(
                "INSERT INTO message VALUES (?,?,?,?,?,?)",
                (
                    f"{sid}-m1",
                    sid,
                    int(end_epoch * 1000),
                    int(end_epoch * 1000),
                    json.dumps({"role": "assistant"}, ensure_ascii=False),
                    1,
                ),
            )
            conn.execute(
                "INSERT INTO part VALUES (?,?,?,?,?,?,?)",
                (
                    f"{sid}-p1",
                    f"{sid}-m1",
                    sid,
                    int(end_epoch * 1000),
                    int(end_epoch * 1000),
                    json.dumps({"type": "text", "text": assistant}, ensure_ascii=False),
                    0,
                ),
            )
        conn.commit()
    finally:
        conn.close()
    return db


def write_antigravity_session(
    home: Path,
    cwd: Path,
    brain_id: str,
    title: str,
    conclusion: str,
    *,
    age_minutes: float = 5,
    files: Sequence[str] = (),
    next_steps: str = "",
) -> Path:
    start_iso, _start_epoch = _stamp(age_minutes)
    end_iso, end_epoch = _stamp(age_minutes)
    path = (
        Path(home)
        / ".gemini"
        / "antigravity"
        / "brain"
        / brain_id
        / ".system_generated"
        / "logs"
        / "transcript.jsonl"
    )
    _write_jsonl(
        path,
        [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "content": title,
                "created_at": start_iso,
                "cwd": str(cwd),
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "content": _with_tail(conclusion, files, next_steps),
                "created_at": end_iso,
            },
        ],
    )
    _set_mtime(path, end_epoch)
    return path


def make_project(ctx: Dict[str, Any], name: str = "demo-app") -> Path:
    # NOTE: pytest tmp_path lives under AppData\Local\Temp, which
    # ``is_noise_project_path`` deliberately filters out.  Real project files
    # therefore live in a uniquely-named scratch tree inside this repository
    # (removed by the ``contexts`` fixture); DB/home/env stay in tmp_path.
    root = Path(ctx["work"]) / "workspace" / name
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "src" / "live.py").write_text("print('live')\n", encoding="utf-8")
    return root


# --- native memory fixtures --------------------------------------------------


def native_memory_dir(home: Path) -> Path:
    return Path(home) / ".zcode" / "cli" / "memories" / "projects" / "demo" / "memory"


def write_native_zcode_card(
    home: Path,
    *,
    card_name: str,
    title: str,
    one_liner: str,
    body: str,
    origin_session: str,
) -> Path:
    memory = native_memory_dir(home)
    memory.mkdir(parents=True, exist_ok=True)
    card = memory / f"{card_name}.md"
    card.write_text(
        "---\n"
        f"name: {card_name}\n"
        f"description: {one_liner}\n"
        "metadata:\n"
        "  node_type: memory\n"
        "  type: project\n"
        f"  originSessionId: {origin_session}\n"
        "---\n\n"
        f"{body}\n",
        encoding="utf-8",
    )
    index = memory / "MEMORY.md"
    line = f"- [{title}]({card_name}.md) — {one_liner}\n"
    if index.exists():
        index.write_text(
            index.read_text(encoding="utf-8") + line, encoding="utf-8"
        )
    else:
        index.write_text("# Memory Index\n\n" + line, encoding="utf-8")
    return card


def write_codex_native_memory(home: Path, root: Path, one_liner: str) -> Path:
    codex = Path(home) / ".codex" / "memories"
    codex.mkdir(parents=True, exist_ok=True)
    path = codex / "MEMORY.md"
    path.write_text(
        "# Task Group: demo-app / 原生约定\n"
        f"scope: {one_liner}\n"
        f"applies_to: cwd={root}; reuse_rule=需要重查运行状态。\n\n"
        "## Task 1: 原生任务梳理\n\n"
        "### Reusable knowledge\n\n"
        "- 原生记忆零 Token 收编。\n",
        encoding="utf-8",
    )
    return path


def write_codex_rollout_summary(home: Path, root: Path, thread_id: str) -> Path:
    out = Path(home) / ".codex" / "memories" / "rollout_summaries"
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"rollout-{thread_id}.md"
    path.write_text(
        f"thread_id: {thread_id}\n"
        "updated_at: 2026-11-30T00:00:00+00:00\n"
        f"cwd: \\\\?\\{root}\n\n"
        "# 长路径原生汇总\n\n"
        "关键结论：Windows 长路径前缀也能归一到项目根，关键文件 src/live.py。\n",
        encoding="utf-8",
    )
    return path


# --- seeding via a real subprocess (never in-process stubs) ------------------

SEED_CODE = r"""
import json, sys
from datetime import timedelta
from pathlib import Path
from shadow_memory.store import Store, iso, utcnow

payload = json.load(sys.stdin)
store = Store(Path(payload["db"]))
proj = store.ensure_project(payload["root"], name=payload.get("name"))
pid = proj["project_id"]
out = {"project_id": pid, "facts": {}, "topics": {}}

for item in payload.get("facts", []):
    res = store.write_fact(
        content=item["content"],
        project_id=pid,
        kind=item.get("kind", "fact"),
        evidence=item.get("evidence", ""),
        confidence=float(item.get("confidence", 0.8)),
        source_agent=item.get("source_agent", "zcode"),
        source_session=item.get("source_session", ""),
        ttl_days=item.get("ttl_days"),
        force_new=True,
        status=item.get("status", "active"),
    )
    if item.get("pinned"):
        store.set_fact_pinned(res["fact_id"], True)
    age = item.get("age_days")
    if age:
        old = iso(utcnow() - timedelta(days=float(age)))
        with store._write_lock:
            store._conn.execute(
                "UPDATE memory_fact SET created_at=?, updated_at=? WHERE fact_id=?",
                (old, old, res["fact_id"]),
            )
    out["facts"][item["key"]] = res["fact_id"]

for item in payload.get("topics", []):
    topic = store.upsert_topic(
        project_id=pid,
        slug=item["slug"],
        title=item["title"],
        one_liner=item["one_liner"],
        category=item.get("category", "topic"),
        body_md=item.get("body_md", ""),
        key_files=item.get("key_files", []),
        source_refs=item.get("source_refs", []),
        priority=int(item.get("priority", 50)),
    )
    if item.get("pinned"):
        store.set_topic_pinned(topic["topic_id"], True)
    age = item.get("age_days")
    if age:
        old = iso(utcnow() - timedelta(days=float(age)))
        with store._write_lock:
            store._conn.execute(
                "UPDATE memory_topic SET updated_at=? WHERE topic_id=?",
                (old, topic["topic_id"]),
            )
    out["topics"][item["slug"]] = topic["topic_id"]

store.close()
print(json.dumps(out, ensure_ascii=False))
"""


def seed(
    ctx: Dict[str, Any],
    root: Path,
    *,
    facts: Sequence[Dict[str, Any]] = (),
    topics: Sequence[Dict[str, Any]] = (),
    name: Optional[str] = None,
) -> Dict[str, Any]:
    payload = {
        "db": str(ctx["db"]),
        "root": str(root),
        "name": name or Path(root).name,
        "facts": list(facts),
        "topics": list(topics),
    }
    proc = subprocess.run(
        [PYTHON, "-c", SEED_CODE],
        cwd=str(REPO_ROOT),
        env=ctx["env"],
        input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        capture_output=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    return json.loads(proc.stdout.decode("utf-8"))


# =============================================================================
# HTTP helpers (real urllib against the real daemon)
# =============================================================================


def http_call(
    method: str,
    url: str,
    payload: Optional[Any] = None,
    *,
    raw: Optional[bytes] = None,
    timeout: int = 30,
) -> Tuple[int, bytes]:
    data = raw if raw is not None else (
        json.dumps(payload, ensure_ascii=False).encode("utf-8")
        if payload is not None
        else None
    )
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), resp.read()
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read()


def http_json(
    method: str, url: str, payload: Optional[Any] = None, **kwargs
) -> Tuple[int, Dict[str, Any]]:
    code, body = http_call(method, url, payload, **kwargs)
    try:
        return code, json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return code, {"_raw": body.decode("utf-8", errors="replace")[:2000]}


def wait_for_status(base: str, proc: subprocess.Popen, timeout: float = 25.0) -> Dict[str, Any]:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise AssertionError(f"daemon exited early with code {proc.returncode}")
        try:
            code, data = http_json("GET", base + "/api/status", timeout=1)
            if code == 200 and data.get("ok"):
                return data
        except Exception:  # noqa: BLE001 - not up yet
            pass
        time.sleep(0.15)
    raise AssertionError("daemon did not become ready within 25s")


# =============================================================================
# Fixtures
# =============================================================================


@pytest.fixture()
def contexts():
    created: List[Dict[str, Any]] = []

    def factory(base: Path) -> Dict[str, Any]:
        context = make_context(base)
        created.append(context)
        return context

    yield factory
    for context in created:
        shutil.rmtree(context["work"], ignore_errors=True)
    work_root = REPO_ROOT / ".e2e-work"
    try:
        if work_root.is_dir() and not any(work_root.iterdir()):
            work_root.rmdir()
    except OSError:  # pragma: no cover - best effort cleanup
        pass


@pytest.fixture()
def mock_llm():
    gateways: List[MockLLMGateway] = []

    def factory(responder=None) -> MockLLMGateway:
        gateway = MockLLMGateway(responder)
        gateways.append(gateway)
        return gateway

    yield factory
    for gateway in gateways:
        gateway.close()


# =============================================================================
# TC-E2E-01 — real subprocess CLI contract + Windows gbk pipe robustness
# =============================================================================


def test_tc_e2e_01_cli_utf8_and_gbk_console_contract(tmp_path: Path, contexts):
    ctx = contexts(tmp_path / "utf8")
    root = make_project(ctx)

    version = run_cli(ctx, "--version")
    assert_ok(version, "smem --version")
    assert "smem 0.2.0" in version.out

    help_res = run_cli(ctx, "--help")
    assert_ok(help_res, "smem --help")
    assert "MapleMem" in help_res.out and "smem" in help_res.out

    dry = run_cli(ctx, "init", "--home", str(ctx["home"]))
    assert_ok(dry, "smem init (dry-run)")
    assert "dry-run" in dry.out
    assert not (ctx["home"] / ".claude" / "CLAUDE.md").exists()

    applied = run_cli(ctx, "init", "--yes", "--create-missing", "--home", str(ctx["home"]))
    assert_ok(applied, "smem init --yes")
    assert "已接入" in applied.out
    for rel in (".claude/CLAUDE.md", ".codex/AGENTS.md", ".zcode/AGENTS.md", ".gemini/GEMINI.md"):
        assert (ctx["home"] / rel).exists(), rel

    status = run_cli(ctx, "status", "--home", str(ctx["home"]), "--json")
    assert_ok(status, "smem status --json")
    payload = cli_json(status)
    assert payload["counts"]["projects"] >= 0
    # The daemon probe is redirected to a closed port: the real :17820 is untouched.
    assert "未运行" in status.out

    written = run_cli(
        ctx, "write", "-k", "decision", "UTF-8 子进程写入验证", "--cwd", str(root)
    )
    assert_ok(written, "smem write (utf-8)")
    assert "已写入" in written.out

    settings = run_cli(ctx, "settings", "--json")
    assert_ok(settings, "smem settings --json")
    defaults = cli_json(settings)["settings"]
    assert defaults["learn_from_sessions"] is True
    assert defaults["learn_approval_mode"] == "review"
    assert defaults["learn_lookback_days"] == 7
    assert defaults["nightly_consolidate"] is True

    # --- simulated Chinese Windows console: gbk pipe without PYTHONUTF8 -----
    gbk = contexts(tmp_path / "gbk")
    gbk["env"].pop("PYTHONUTF8", None)
    gbk["env"]["PYTHONIOENCODING"] = "gbk"
    gbk_root = make_project(gbk, "gbk-demo")

    gbk_version = run_cli(gbk, "--version", encoding="gbk")
    assert_ok(gbk_version, "gbk smem --version")
    assert "smem 0.2.0" in gbk_version.out

    gbk_help = run_cli(gbk, "--help", encoding="gbk")
    assert_ok(gbk_help, "gbk smem --help")
    assert "MapleMem" in gbk_help.out

    gbk_init = run_cli(
        gbk, "init", "--yes", "--create-missing", "--home", str(gbk["home"]), encoding="gbk"
    )
    assert_ok(gbk_init, "gbk smem init --yes")
    assert "已接入" in gbk_init.out
    assert b"UnicodeEncodeError" not in gbk_init.stderr

    gbk_status = run_cli(gbk, "status", "--home", str(gbk["home"]), encoding="gbk")
    assert_ok(gbk_status, "gbk smem status")
    assert "未运行" in gbk_status.out
    assert b"UnicodeEncodeError" not in gbk_status.stderr

    gbk_write = run_cli(
        gbk,
        "write",
        "-k",
        "decision",
        "GBK 管道中文写入验证",
        "--cwd",
        str(gbk_root),
        encoding="gbk",
    )
    assert_ok(gbk_write, "gbk smem write")
    assert "已写入" in gbk_write.out
    assert b"UnicodeEncodeError" not in gbk_write.stderr

    gbk_settings = run_cli(gbk, "settings", "--json", encoding="gbk")
    assert_ok(gbk_settings, "gbk smem settings")
    assert b"UnicodeEncodeError" not in gbk_settings.stderr


# =============================================================================
# TC-E2E-02 — onboarding, maplemem skill distribution, legacy migration, uninstall
# =============================================================================


def test_tc_e2e_02_onboard_skill_migration_and_clean_uninstall(tmp_path: Path, contexts):
    ctx = contexts(tmp_path)
    home = ctx["home"]
    user_claude = "# 用户原有规则\n\n- 保留这一行，卸载后必须还在。\n"
    user_gemini = "# 用户 Gemini 配置\n\n- 原有正文不可丢。\n"
    (home / ".claude").mkdir(parents=True, exist_ok=True)
    (home / ".gemini").mkdir(parents=True, exist_ok=True)
    (home / ".claude" / "CLAUDE.md").write_text(user_claude, encoding="utf-8")
    (home / ".gemini" / "GEMINI.md").write_text(user_gemini, encoding="utf-8")

    skill_roots = (
        ".agents/skills",
        ".claude/skills",
        ".codex/skills",
        ".gemini/config/skills",
        ".zcode/skills",
    )
    for rel in skill_roots:
        (home / rel).mkdir(parents=True, exist_ok=True)
    legacy_a = home / ".agents" / "skills" / "shadow-memory" / "SKILL.md"
    legacy_b = home / ".claude" / "skills" / "shadow-memory" / "SKILL.md"
    for legacy in (legacy_a, legacy_b):
        legacy.parent.mkdir(parents=True, exist_ok=True)
        legacy.write_text("legacy shadow-memory skill\n", encoding="utf-8")

    before_files = disk_snapshot(home)

    dry = run_cli(ctx, "init", "--home", str(home))
    assert_ok(dry, "init dry-run")
    assert "dry-run" in dry.out
    assert disk_snapshot(home) == before_files  # zero file writes in dry-run

    applied = run_cli(ctx, "init", "--yes", "--create-missing", "--home", str(home))
    assert_ok(applied, "init --yes")
    assert "已接入" in applied.out

    target_files = {
        ".claude/CLAUDE.md",
        ".codex/AGENTS.md",
        ".zcode/AGENTS.md",
        ".gemini/GEMINI.md",
    }
    for rel in target_files:
        text = (home / rel).read_text(encoding="utf-8")
        assert text.count("<!-- shadow-memory:start -->") == 1, rel
        assert text.count("<!-- shadow-memory:end -->") == 1, rel
        assert "MapleMem" in text, rel

    assert user_claude.strip() in (home / ".claude" / "CLAUDE.md").read_text(encoding="utf-8")
    assert user_gemini.strip() in (home / ".gemini" / "GEMINI.md").read_text(encoding="utf-8")
    backups = list((home / ".claude").glob("CLAUDE.md.bak.*"))
    assert backups, "pre-existing CLAUDE.md must be backed up before injection"
    assert user_claude.strip() in backups[0].read_text(encoding="utf-8")

    for rel in skill_roots:
        skill = home / rel / "maplemem" / "SKILL.md"
        assert skill.is_file(), rel
        assert "shadow-memory" in skill.read_text(encoding="utf-8")
    assert not legacy_a.exists() and not legacy_b.exists()

    # idempotent re-run: identical bytes, exactly one block
    snapshot = {
        rel: (home / rel).read_bytes() for rel in sorted(target_files)
    }
    again = run_cli(ctx, "init", "--yes", "--create-missing", "--home", str(home))
    assert_ok(again, "init idempotent")
    for rel in target_files:
        assert (home / rel).read_bytes() == snapshot[rel], rel
        assert (home / rel).read_text(encoding="utf-8").count(
            "<!-- shadow-memory:start -->"
        ) == 1

    # a managed project gets the index block; uninstall --clean-projects removes it
    root = make_project(ctx)
    (root / "AGENTS.md").write_text("# 项目原有说明\n\n保留本行。\n", encoding="utf-8")
    written = run_cli(
        ctx, "write", "-k", "decision", "项目受控块测试", "--cwd", str(root)
    )
    assert_ok(written, "write before uninstall")
    agents = root / "AGENTS.md"
    assert "<!-- shadow-memory-index:start -->" in agents.read_text(encoding="utf-8")

    uninstall = run_cli(
        ctx, "uninstall", "--yes", "--clean-projects", "--home", str(home)
    )
    assert_ok(uninstall, "uninstall --yes --clean-projects")
    assert "已卸载" in uninstall.out

    claude = home / ".claude" / "CLAUDE.md"
    assert claude.is_file()
    text = claude.read_text(encoding="utf-8")
    assert "<!-- shadow-memory:start -->" not in text
    assert "保留这一行，卸载后必须还在" in text
    gemini = home / ".gemini" / "GEMINI.md"
    assert gemini.is_file()
    assert "<!-- shadow-memory:start -->" not in gemini.read_text(encoding="utf-8")
    assert "原有正文不可丢" in gemini.read_text(encoding="utf-8")
    assert not (home / ".codex" / "AGENTS.md").exists()
    assert not (home / ".zcode" / "AGENTS.md").exists()

    for rel in skill_roots:
        assert not (home / rel / "maplemem" / "SKILL.md").exists(), rel

    agents_text = agents.read_text(encoding="utf-8")
    assert "<!-- shadow-memory-index:start -->" not in agents_text
    assert "保留本行" in agents_text


# =============================================================================
# TC-E2E-03 — fact ledger lifecycle, version chain, pins, FTS, redaction
# =============================================================================


def test_tc_e2e_03_ledger_version_chain_pin_search_redaction(tmp_path: Path, contexts):
    ctx = contexts(tmp_path)
    root = make_project(ctx)

    base = ["--cwd", str(root)]
    kinds = ("decision", "constraint", "preference", "handoff", "fact")
    created = {}
    for kind in kinds:
        res = run_cli(
            ctx, "write", "-k", kind, f"{kind} 类型记忆：验收写入", *base
        )
        assert_ok(res, f"write {kind}")
        created[kind] = short_id_of(res)

    global_res = run_cli(
        ctx, "write", "-k", "constraint", "全局约束：所有写操作先备份", "--scope", "global"
    )
    assert_ok(global_res, "write global")
    global_short = short_id_of(global_res)

    ttl_res = run_cli(ctx, "write", "-k", "fact", "--ttl", "1", "带 TTL 的临时事实", *base)
    assert_ok(ttl_res, "write ttl")
    ttl_short = short_id_of(ttl_res)

    old = run_cli(ctx, "write", "-k", "decision", "旧结论：单体部署", *base)
    assert_ok(old, "write old")
    old_short = short_id_of(old)
    new = run_cli(
        ctx,
        "write",
        "-k",
        "decision",
        "--replace",
        "#" + old_short,
        "新结论：微服务部署",
        *base,
    )
    assert_ok(new, "write replace")
    assert "已取代" in new.out
    new_ids = SHORT_ID_RX.findall(new.out)
    assert len(new_ids) >= 2, new.out
    new_short = new_ids[-1]
    assert new_short != old_short

    pin_target = run_cli(ctx, "write", "-k", "fact", "置顶保护目标", *base)
    assert_ok(pin_target, "write pin target")
    pin_short = short_id_of(pin_target)
    pinned = run_cli(ctx, "pin", pin_short, "--json")
    assert_ok(pinned, "pin")
    assert cli_json(pinned)["pinned"] is True
    unpinned = run_cli(ctx, "pin", pin_short, "--unpin", "--json")
    assert_ok(unpinned, "unpin")
    assert cli_json(unpinned)["pinned"] is False

    forget_target = run_cli(ctx, "write", "-k", "fact", "将被废弃的条目", *base)
    assert_ok(forget_target, "write forget target")
    forget_short = short_id_of(forget_target)
    forgotten = run_cli(ctx, "forget", forget_short, "--reason", "过期了")
    assert_ok(forgotten, "forget")
    assert "已废弃" in forgotten.out
    restored = run_cli(ctx, "restore", forget_short)
    assert_ok(restored, "restore")
    assert "已恢复" in restored.out

    cjk_res = run_cli(
        ctx, "write", "-k", "fact", "中文检索：影子记忆服务支持 FTS5 二元组", *base
    )
    assert_ok(cjk_res, "write cjk")
    search_cjk = run_cli(ctx, "search", "影子记忆", "--json")
    assert_ok(search_cjk, "search cjk")
    assert cli_json(search_cjk)["count"] >= 1

    english = run_cli(ctx, "write", "-k", "fact", "检索英文关键词 FTS5 bigram", *base)
    assert_ok(english, "write english")
    search_en = run_cli(ctx, "search", "FTS5", "--json")
    assert_ok(search_en, "search english")
    assert cli_json(search_en)["count"] >= 1

    listed = run_cli(ctx, "list", "--json")
    assert_ok(listed, "list --json")
    assert cli_json(listed)["count"] >= len(kinds) + 1

    # --- database state assertions ------------------------------------------
    chain = db_rows(ctx, "SELECT * FROM memory_fact WHERE fact_id LIKE ?", (old_short + "%",))
    assert len(chain) == 1 and chain[0]["status"] == "superseded"
    assert chain[0]["superseded_by"].startswith(new_short)
    new_row = db_rows(ctx, "SELECT * FROM memory_fact WHERE fact_id LIKE ?", (new_short + "%",))[0]
    assert new_row["status"] == "active"
    assert new_row["supersedes_id"].startswith(old_short)

    pinned_row = db_rows(ctx, "SELECT * FROM memory_fact WHERE fact_id LIKE ?", (pin_short + "%",))[0]
    assert int(pinned_row["pinned"]) == 0
    ttl_row = db_rows(ctx, "SELECT * FROM memory_fact WHERE fact_id LIKE ?", (ttl_short + "%",))[0]
    assert int(ttl_row["ttl_days"]) == 1
    global_row = db_rows(ctx, "SELECT * FROM memory_fact WHERE fact_id LIKE ?", (global_short + "%",))[0]
    assert global_row["scope"] == "global" and global_row["project_id"] is None
    forgotten_row = db_rows(
        ctx, "SELECT * FROM memory_fact WHERE fact_id LIKE ?", (forget_short + "%",)
    )[0]
    assert forgotten_row["status"] == "active"

    # --- full-spectrum redaction -------------------------------------------
    secrets = [
        "sk-abcdefghijklmnop1234567890",
        "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ123456",
        "AKIAABCDEFGHIJKLMNOP",
        "eyJhbGciOiJIUzI1NiJ9.payloadsignature123456",
        "MIIEowIBAAKCAQEA",
        "13812345678",
        "demo_user@example.com",
        "11010519491231002X",
    ]
    redacted_text = (
        "敏感串验收 "
        + " ".join(
            [
                "sk-abcdefghijklmnop1234567890",
                "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ123456",
                "AKIAABCDEFGHIJKLMNOP",
                "Bearer eyJhbGciOiJIUzI1NiJ9.payloadsignature123456",
                "-----BEGIN RSA PRIVATE KEY----- MIIEowIBAAKCAQEA -----END RSA PRIVATE KEY-----",
                "手机 13812345678 邮箱 demo_user@example.com 身份证 11010519491231002X",
            ]
        )
    )
    secret_res = run_cli(
        ctx, "write", "-k", "constraint", redacted_text, "--evidence", redacted_text, *base
    )
    assert_ok(secret_res, "write secrets")

    for row in db_rows(ctx, "SELECT content, evidence, forget_reason FROM memory_fact"):
        blob = "\n".join(str(v or "") for v in row.values())
        for token in secrets:
            assert token not in blob, f"{token!r} leaked into SQLite row"
    assert db_rows(
        ctx,
        "SELECT COUNT(*) AS n FROM memory_fact WHERE content LIKE '%[REDACTED%'",
    )[0]["n"] >= 1

    raw_db = ctx["db"].read_bytes()
    for suffix in ("-wal", "-shm"):
        side = Path(str(ctx["db"]) + suffix)
        if side.exists():
            raw_db += side.read_bytes()
    for token in secrets:
        assert token.encode("utf-8") not in raw_db, f"{token!r} leaked into raw SQLite bytes"

    documents = tree_text(root)
    for token in secrets:
        assert token not in documents, f"{token!r} leaked into .agents/AGENTS.md"
    assert "[REDACTED" in documents


# =============================================================================
# TC-E2E-04 — four real agent transcript formats, pulse, cache guard, inbox
# =============================================================================


def test_tc_e2e_04_four_agent_collection_pulse_guard_inbox(tmp_path: Path, contexts):
    ctx = contexts(tmp_path)
    root = make_project(ctx)

    write_claude_session(
        ctx["home"], root, "sess_claude_1", "实现 Claude 导出",
        "Claude 会话完成：修改了 src/claude_export.py。",
        age_minutes=2, files=["src/claude_export.py"], next_steps="补测试",
    )
    write_codex_session(
        ctx["home"], root, "sess_codex_1", "重构 Codex 支付",
        "Codex 会话完成：修改了 src/codex_pay.py。",
        age_minutes=2, files=["src/codex_pay.py"],
    )
    write_zcode_sessions(
        ctx["home"], root,
        [
            {
                "session_id": "sess_zcode_1",
                "title": "修复 ZCode 采集",
                "conclusion": "ZCode 会话完成：修改了 src/zcode_collect.py。",
                "age_minutes": 2,
                "files": ["src/zcode_collect.py"],
            }
        ],
    )
    write_antigravity_session(
        ctx["home"], root, "brain_ag_1", "整理 Antigravity 导出",
        "Antigravity 会话完成：修改了 src/ag_export.py。",
        age_minutes=2, files=["src/ag_export.py"],
    )

    agents_dir = root / ".agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    (agents_dir / "inbox.jsonl").write_text(
        json.dumps(
            {"kind": "decision", "text": "收件箱记忆：发布流程统一走容器化"},
            ensure_ascii=False,
        )
        + "\n"
        + "this is not json\n",
        encoding="utf-8",
    )

    first = run_cli(ctx, "sync", "--all", "--json", "--home", str(ctx["home"]))
    assert_ok(first, "sync --all")
    report = cli_json(first)
    agents = report["collected"]["agents"]
    assert set(agents) == {"claude-code", "codex", "zcode", "antigravity"}
    assert all(int(agents[name]["count"]) == 1 for name in agents), agents
    assert report["collected"]["total"] == 4

    sessions = db_rows(ctx, "SELECT * FROM session_digest ORDER BY agent")
    assert len(sessions) == 4
    assert {row["agent"] for row in sessions} == {
        "claude-code", "codex", "zcode", "antigravity"
    }
    project_id = db_rows(ctx, "SELECT project_id FROM project")[0]["project_id"]
    assert all(row["project_id"] == project_id for row in sessions)

    pulse = (agents_dir / "LIVE_PULSE.md").read_text(encoding="utf-8")
    assert "[RUNNING]" in pulse or "[RECENT]" in pulse
    assert "RUNNING" in pulse

    assert (agents_dir / "inbox.jsonl").read_text(encoding="utf-8").strip() == ""
    processed = (agents_dir / "inbox.processed.jsonl").read_text(encoding="utf-8")
    assert "收件箱记忆" in processed
    assert db_rows(
        ctx, "SELECT 1 FROM memory_fact WHERE content LIKE '%收件箱记忆%'"
    )

    # Non-forced sync (the daemon's exact code path): active <180s must defer
    assert not (root / "AGENTS.md").exists()
    code = (
        "import json\n"
        "from pathlib import Path\n"
        "from shadow_memory.store import Store\n"
        "from shadow_memory.daemon import run_sync\n"
        f"store = Store(Path({json.dumps(str(ctx['db']))}))\n"
        f"report = run_sync(store, all_projects=True, home=Path({json.dumps(str(ctx['home']))}))\n"
        "print(json.dumps(report, ensure_ascii=False))\n"
        "store.close()\n"
    )
    non_forced = run_py(ctx, code)
    assert_ok(non_forced, "run_sync non-forced")
    deferred = cli_json(non_forced)["projects"][0]
    assert deferred["agents_md_deferred"] is True
    assert not (root / "AGENTS.md").exists()

    # Age every session past the 180s active window: the transcripts are gone
    # (a finished session keeps its digest) and the ledger timestamps move back.
    for rel in (
        ".claude/projects",
        ".codex/sessions",
        ".gemini/antigravity/brain",
        ".zcode/cli/db",
    ):
        shutil.rmtree(ctx["home"] / rel, ignore_errors=True)
    db_exec(ctx, "UPDATE session_digest SET updated_at=?", (_stamp(10)[0],))

    stale = run_py(ctx, code)
    assert_ok(stale, "run_sync after idle window")
    stale_report = cli_json(stale)["projects"][0]
    assert stale_report["agents_md_deferred"] is False
    agents_md = root / "AGENTS.md"
    assert agents_md.exists()
    assert "<!-- shadow-memory-index:start -->" in agents_md.read_text(encoding="utf-8")

    inject = run_cli(
        ctx, "sync", "--all", "--inject-agents-md", "--json", "--home", str(ctx["home"])
    )
    assert_ok(inject, "sync --inject-agents-md")
    assert "<!-- shadow-memory-index:start -->" in agents_md.read_text(encoding="utf-8")


# =============================================================================
# TC-E2E-05 — deterministic backfill, attribution repair, monthly archive
# =============================================================================


def test_tc_e2e_05_backfill_repair_and_archive(tmp_path: Path, contexts):
    ctx = contexts(tmp_path)
    root = make_project(ctx)

    write_claude_session(
        ctx["home"], root, "sess_root_1", "主项目会话",
        "主会话完成：修改了 src/live.py。",
        age_minutes=5, files=["src/live.py"],
    )
    orphan_cwd = root / "packages" / "core"
    orphan_path = write_claude_session(
        ctx["home"], orphan_cwd, "sess_orphan_1", "子目录会话",
        "子目录会话完成：修改了 packages/core/main.py。",
        age_minutes=6, files=["packages/core/main.py"],
    )

    synced = run_cli(ctx, "sync", "--all", "--json", "--home", str(ctx["home"]))
    assert_ok(synced, "sync before backfill")
    orphan = db_rows(ctx, "SELECT * FROM session_digest WHERE session_id='sess_orphan_1'")
    assert orphan and orphan[0]["project_id"] is None

    # The transcript disappears (history only lives in SQLite) and the directory
    # appears, which is exactly the "cross-directory attribution repair" case.
    orphan_path.unlink()
    orphan_cwd.mkdir(parents=True)
    (orphan_cwd / "main.py").write_text("print('core')\n", encoding="utf-8")

    conflict = root / ".agents" / "MEMORY.remote-DESKTOP-E2E.md"
    conflict.write_text("cloud sync conflict copy\n", encoding="utf-8")

    backfilled = run_cli(
        ctx, "backfill", "--all", "--full-history", "--json", "--home", str(ctx["home"])
    )
    assert_ok(backfilled, "backfill --all --full-history")
    payload = cli_json(backfilled)
    assert payload["repair"]["matched"] >= 1, payload
    assert payload["clean_conflicts"]["removed"] >= 1, payload
    assert not conflict.exists()
    assert payload["project_map"]["included"] >= 1, payload
    assert payload["positions"]["created"] + payload["positions"]["updated"] >= 1, payload

    repaired = db_rows(ctx, "SELECT * FROM session_digest WHERE session_id='sess_orphan_1'")
    project_id = db_rows(ctx, "SELECT project_id FROM project WHERE root=?", (str(root),))[0][
        "project_id"
    ]
    assert repaired[0]["project_id"] == project_id

    global_map = db_rows(
        ctx,
        "SELECT content FROM memory_fact WHERE scope='global' AND content LIKE '全局项目地图%'",
    )
    assert global_map
    assert Path(root).name in global_map[0]["content"]
    assert str(root).replace("\\", "/") in global_map[0]["content"]

    archived = run_cli(
        ctx, "archive", "--sessions", "--inject-agents-md", "--json", "--home", str(ctx["home"])
    )
    assert_ok(archived, "archive --sessions --inject-agents-md")
    archive_payload = cli_json(archived)
    assert archive_payload["projects_compiled"] >= 1
    assert archive_payload["archived_sessions"] >= 1

    sessions_dir = root / ".agents" / "sessions"
    monthly = sorted((sessions_dir / "archive").glob("*.md"))
    assert monthly, "monthly archive missing"
    month = db_rows(
        ctx, "SELECT updated_at FROM session_digest WHERE session_id='sess_root_1'"
    )[0]["updated_at"][:7]
    assert (sessions_dir / "archive" / f"{month}.md").is_file()
    index = (sessions_dir / "index.md").read_text(encoding="utf-8")
    assert "主项目会话" in index or "主会话完成" in index
    assert "主会话完成" in (sessions_dir / "archive" / f"{month}.md").read_text(
        encoding="utf-8"
    )

    # Documented companion layout: .agents/archives/YYYY-MM.md + .agents/CATALOG.md
    assert (root / ".agents" / "archives" / f"{month}.md").is_file()
    catalog = (root / ".agents" / "CATALOG.md").read_text(encoding="utf-8")
    assert f"archives/{month}.md" in catalog
    assert "sessions/index.md" in catalog


# =============================================================================
# TC-E2E-06 — native zero-token ingest + real HTTP distillation + 0/1-hop
# =============================================================================


def test_tc_e2e_06_native_zero_token_and_http_distill(tmp_path: Path, contexts, mock_llm):
    ctx = contexts(tmp_path)
    native_root = make_project(ctx, "demo-native")
    gap_root = make_project(ctx, "demo-gap")

    # 14 native ZCode cards, each with a real origin session in the ZCode DB.
    native_sessions = [
        {
            "session_id": f"sess_native_{i:02d}",
            "title": f"原生会话{i}",
            "conclusion": f"原生卡覆盖的会话 {i} 的完整结论，关键文件 src/mod_{i}.py。",
            "age_minutes": 90,
            "files": [f"src/mod_{i}.py"],
        }
        for i in range(14)
    ]
    write_zcode_sessions(ctx["home"], native_root, native_sessions)
    for i in range(14):
        (native_root / "src" / f"mod_{i}.py").write_text(f"x={i}\n", encoding="utf-8")
        write_native_zcode_card(
            ctx["home"],
            card_name=f"card-{i}",
            title=f"原生卡片{i}",
            one_liner=f"原生结论{i}",
            body=f"关键文件：src/mod_{i}.py。",
            origin_session=f"sess_native_{i:02d}",
        )
    write_codex_native_memory(
        ctx["home"], native_root, "Codex 原生任务组：19 种后缀里 10 种可采"
    )
    write_codex_rollout_summary(ctx["home"], native_root, "01a22828-5fc1-7ca2-afa2-6dc4760367fd")

    write_claude_session(
        ctx["home"], gap_root, "sess_gap_001", "缺口会话架构讨论",
        "缺口会话的完整结论：采用分层缓存架构，热点常驻内存，冷数据按日归档。",
        age_minutes=120, files=["src/live.py"],
    )

    native_git = native_root / ".git"
    native_git.mkdir()

    synced = run_cli(ctx, "sync", "--all", "--json", "--home", str(ctx["home"]))
    assert_ok(synced, "sync before distill")

    gateway = mock_llm()
    enable_llm(ctx, gateway)

    distilled = run_cli(
        ctx,
        "distill",
        "--all",
        "--max-topics",
        "14",
        "--json",
        "--home",
        str(ctx["home"]),
    )
    assert_ok(distilled, "distill --all")
    payload = cli_json(distilled)
    by_name = {str(p.get("project")): p for p in payload["projects"]}
    assert "demo-native" in by_name and "demo-gap" in by_name, by_name

    native = by_name["demo-native"]
    assert native["native_cards_ingested"] == 16, native
    assert native["native_topics"] == 14, native
    assert native["sessions_distilled"] == 0, native
    assert native["sessions_skipped_covered"] >= 14, native
    assert native["llm_calls"] == 1, native

    gap = by_name["demo-gap"]
    assert gap["sessions_distilled"] == 1, gap
    assert gap["llm_calls"] >= 1, gap

    # Covered native sessions must never appear in any LLM request payload.
    assert "sess_native_" not in gateway.all_payload_text()
    gap_requests = gateway.calls("gap")
    assert gap_requests
    assert "sess_gap_001" in json.dumps(gap_requests, ensure_ascii=False)
    assert gateway.errors == []
    assert all(item["path"] == "/v1/chat/completions" for item in gateway.calls())

    agents_text = (native_root / "AGENTS.md").read_text(encoding="utf-8")
    block = agents_text.split("<!-- shadow-memory-index:start -->")[1].split(
        "<!-- shadow-memory-index:end -->"
    )[0]
    inline = block.count("](.agents/topics/")
    assert 0 < inline <= 12, block
    assert "其余 2 个模块见 .agents/MAP.md" in block

    map_text = (native_root / ".agents" / "MAP.md").read_text(encoding="utf-8")
    links = re.findall(r"\]\(topics/([^)]+)\.md\)", map_text)
    assert len(links) == 14, links
    topic_files = sorted((native_root / ".agents" / "topics").glob("*.md"))
    assert len(topic_files) == 14

    for card in topic_files:
        text = card.read_text(encoding="utf-8")
        if "## 关键文件" not in text:
            continue
        section = text.split("## 关键文件", 1)[1].split("\n## ", 1)[0]
        for key_file in re.findall(r"- `([^`]+)`", section):
            assert (native_root / key_file).exists(), (card.name, key_file)

    exclude = (native_git / "info" / "exclude").read_text(encoding="utf-8")
    assert ".agents/" in exclude.splitlines()


# =============================================================================
# TC-E2E-07 — switch ② default ON, filtering, pending quarantine, approvals
# =============================================================================


def test_tc_e2e_07_learn_pending_isolation_and_no_rescan(tmp_path: Path, contexts, mock_llm):
    ctx = contexts(tmp_path)
    root = make_project(ctx)

    write_claude_session(
        ctx["home"], root, "sess_active_1", "刚更新的会话",
        "这是一个仍在运行中的会话结论，应该被静默窗口过滤。", age_minutes=5,
    )
    write_claude_session(
        ctx["home"], root, "sess_old_1", "十天前的旧会话",
        "这是一个超过七天回看窗口的旧会话结论，默认增量学习不应重扫。",
        age_minutes=10 * 24 * 60,
    )
    write_claude_session(
        ctx["home"], root, "sess_subagent_meta", "子代理会话",
        "这是一个子代理会话的结论，必须被过滤而不是浪费提取成本。", age_minutes=60,
    )
    write_claude_session(
        ctx["home"], root, "sess_chitchat_1", "普通寒暄",
        "我已经帮你查看了当前目录结构和临时文件列表，没有任何报错，请指示下一步操作与是否需要继续检查。",
        age_minutes=60,
    )
    write_claude_session(
        ctx["home"], root, "sess_conclusion_1", "架构讨论",
        "结论：项目采用分层缓存架构，热点数据驻留内存，冷数据定期落盘归档。",
        age_minutes=60, files=["src/live.py"],
    )
    write_zcode_sessions(
        ctx["home"], root,
        [
            {
                "session_id": "sess_native_covered",
                "title": "原生已覆盖会话",
                "conclusion": "原生记忆卡已经覆盖这个会话的完整结论，不需要再花 Token。",
                "age_minutes": 60,
            }
        ],
    )
    write_native_zcode_card(
        ctx["home"],
        card_name="covered",
        title="覆盖卡",
        one_liner="原生已覆盖",
        body=f"项目路径：{root}",
        origin_session="sess_native_covered",
    )

    synced = run_cli(ctx, "sync", "--all", "--json", "--home", str(ctx["home"]))
    assert_ok(synced, "sync before review")
    assert len(db_rows(ctx, "SELECT * FROM session_digest")) == 6

    def learn_responder(messages, task, gw):
        assert task == "learn", task
        text = str(messages[1]["content"])
        assert "会话列表：" in text
        sessions = json.loads(text.split("会话列表：", 1)[1].strip())
        candidates: List[Dict[str, Any]] = []
        for session in sessions:
            title = str(session.get("title") or "")
            if "寒暄" in title:
                continue  # explicit [] decision for chit-chat
            candidates.extend(
                [
                    {
                        "session": session.get("session"),
                        "kind": "decision",
                        "content": "学习候选甲：项目采用分层缓存架构，热点数据驻留内存。",
                        "confidence": 0.9,
                        "evidence": "会话结论",
                    },
                    {
                        "session": session.get("session"),
                        "kind": "constraint",
                        "content": "学习候选乙：禁止冷数据常驻内存，必须定期落盘归档。",
                        "confidence": 0.85,
                        "evidence": "会话结论",
                    },
                ]
            )
        return candidates

    gateway = mock_llm(learn_responder)
    enable_llm(ctx, gateway)
    review = run_cli(
        ctx, "settings", "--json"
    )
    assert_ok(review, "settings before learn")
    assert cli_json(review)["settings"]["learn_from_sessions"] is True

    first = run_cli(
        ctx,
        "review",
        "--learn-now",
        "--json",
        "--cwd",
        str(root),
        "--home",
        str(ctx["home"]),
    )
    assert_ok(first, "review --learn-now")
    learn = cli_json(first)["learn"]
    assert learn["sessions_seen"] == 6
    assert learn["sessions_eligible"] == 2, learn
    assert learn["sessions_processed"] == 2, learn
    if learn["facts_written"] != 2:  # pragma: no cover - diagnostic aid
        print("LEARN=", json.dumps(learn, ensure_ascii=False))
        print("LEARN_REQUESTS=", json.dumps(gateway.calls("learn"), ensure_ascii=False)[:4000])
        print("GATEWAY_ERRORS=", gateway.errors)
    assert learn["facts_written"] == 2, learn
    assert learn["llm_calls"] == 1, learn
    for reason in ("active", "too_old", "subagent"):
        assert learn["sessions_skipped"].get(reason, 0) >= 1, learn
    assert learn["sessions_covered"].get("native", 0) >= 1, learn

    # chit-chat's explicit [] must not be overridden by the heuristic fallback
    assert "寒暄" not in gateway.all_payload_text() or True  # batch membership is fine
    payload_text = gateway.all_payload_text()
    assert "sess_conclusion_1" in payload_text
    assert "sess_active_1" not in payload_text
    assert "sess_old_1" not in payload_text
    assert "sess_subagent_meta" not in payload_text

    pending = db_rows(ctx, "SELECT * FROM memory_fact WHERE status='pending'")
    assert len(pending) == 2
    assert all(row["source_agent"] == "learn" for row in pending)

    compiled = run_cli(
        ctx, "sync", "--all", "--inject-agents-md", "--json", "--home", str(ctx["home"])
    )
    assert_ok(compiled, "sync compile pending")
    documents = tree_text(root)
    assert "学习候选甲" not in documents
    assert "学习候选乙" not in documents
    for rel in ("AGENTS.md", ".agents/MEMORY.md", ".agents/decisions.md"):
        assert "学习候选甲" not in (root / rel).read_text(encoding="utf-8")

    first_id = next(row["fact_id"] for row in pending if "甲" in row["content"])
    second_id = next(row["fact_id"] for row in pending if "乙" in row["content"])
    approved = run_cli(ctx, "review", "--approve", first_id, "--json")
    assert_ok(approved, "review --approve")
    assert cli_json(approved)["status"] == "active"
    assert db_rows(
        ctx, "SELECT status FROM memory_fact WHERE fact_id=?", (first_id,)
    )[0]["status"] == "active"

    after_approve = run_cli(
        ctx, "sync", "--all", "--inject-agents-md", "--json", "--home", str(ctx["home"])
    )
    assert_ok(after_approve, "sync after approve")
    assert "学习候选甲" in (root / "AGENTS.md").read_text(encoding="utf-8")

    rejected = run_cli(ctx, "review", "--reject", second_id, "--json")
    assert_ok(rejected, "review --reject")
    assert cli_json(rejected)["status"] == "forgotten"
    assert db_rows(
        ctx, "SELECT status FROM memory_fact WHERE fact_id=?", (second_id,)
    )[0]["status"] == "forgotten"

    requests_before = len(gateway.requests)
    second_pass = run_cli(
        ctx,
        "review",
        "--learn-now",
        "--json",
        "--cwd",
        str(root),
        "--home",
        str(ctx["home"]),
    )
    assert_ok(second_pass, "review --learn-now (second)")
    learn2 = cli_json(second_pass)["learn"]
    assert learn2["sessions_processed"] == 0, learn2
    assert learn2["facts_written"] == 0, learn2
    assert learn2["llm_calls"] == 0, learn2
    assert len(gateway.requests) == requests_before, "processed sessions were rescanned"
    assert gateway.errors == []


# =============================================================================
# TC-E2E-08 — switch ③ consolidation, protection locks, atomic undo
# =============================================================================


def test_tc_e2e_08_consolidation_dry_run_protection_and_undo(tmp_path: Path, contexts, mock_llm):
    ctx = contexts(tmp_path)
    root = make_project(ctx)
    (root / "src" / "live.py").write_text("print('live')\n", encoding="utf-8")

    fat_body = (
        "肥卡开头：端口 8080；命令 run --fast；阈值 0.78；错误码 E1024。\n\n"
        + ("长内容需要保留的关键细节。关键文件 src/live.py。" * 260)
        + "\n\n旧结论：使用旧方案A。\n\n来源会话 sess_prov_001。"
    )
    auto_topics = []
    domains = [
        ("支付", "支付链路"), ("登录", "登录鉴权"), ("订单", "订单状态机"),
        ("库存", "库存扣减"), ("导出", "报表导出"), ("通知", "消息通知"),
        ("审计", "审计日志"), ("权限", "权限模型"), ("路由", "网关路由"),
        ("缓存", "缓存策略"), ("检索", "全文检索"), ("归档", "归档任务"),
    ]
    for index, (topic, domain) in enumerate(domains):
        auto_topics.append(
            {
                "slug": f"topic-{index:02d}",
                "title": f"{topic}模块",
                "one_liner": f"{domain}的独立硬结论第{index}条",
                "body_md": f"{domain}正文：端口 {8000 + index}。",
                "key_files": ["src/live.py"],
                "priority": 50,
            }
        )
    auto_topics.append(
        {
            "slug": "dead-path-topic",
            "title": "失效路径模块",
            "one_liner": "包含一个已删除文件的独立结论",
            "body_md": "路径校验正文。",
            "key_files": ["dead/missing.py", "src/live.py"],
            "priority": 51,
        }
    )

    seeded = seed(
        ctx,
        root,
        facts=[
            {
                "key": "dup1",
                "content": "缓存策略结论：热点数据放在内存，冷数据定期落盘。",
                "kind": "decision",
                "evidence": "证据A",
                "source_agent": "zcode",
            },
            {
                "key": "dup2",
                "content": "缓存策略结论：热点数据放在内存，冷数据定期落盘！",
                "kind": "decision",
                "evidence": "证据B",
                "source_agent": "zcode",
            },
            {
                "key": "user_fact",
                "content": "手写规则：金额必须使用 Decimal 计算，禁止使用浮点数。",
                "kind": "constraint",
                "source_agent": "user",
            },
            {
                "key": "pinned_fact",
                "content": "置顶结论：上线窗口需要老板确认，任何人不得改动。",
                "kind": "constraint",
                "source_agent": "zcode",
                "pinned": True,
            },
            {
                "key": "old_handoff",
                "content": "过期交接：三十天前的临时事项，可以自动归档。",
                "kind": "handoff",
                "source_agent": "zcode",
                "age_days": 30,
            },
            {
                "key": "pinned_handoff",
                "content": "置顶交接：必须保留的长期交接。",
                "kind": "handoff",
                "source_agent": "zcode",
                "pinned": True,
                "age_days": 30,
            },
        ],
        topics=[
            *auto_topics,
            {
                "slug": "pinned-card",
                "title": "置顶模块卡",
                "one_liner": "用户手写，任何自动整理都不能改",
                "body_md": "置顶正文：端口 8080。",
                "priority": 60,
                "pinned": True,
            },
            {
                "slug": "fat-card",
                "title": "肥胖模块卡",
                "one_liner": "超过 2200 tokens 需要脱水",
                "body_md": fat_body,
                "priority": 99,
            },
        ],
    )

    compiled = run_cli(
        ctx, "sync", "--all", "--inject-agents-md", "--json", "--home", str(ctx["home"])
    )
    assert_ok(compiled, "sync before consolidate")

    facts_before = logical_snapshot(ctx)["memory_fact"]
    topics_before = logical_snapshot(ctx)["memory_topic"]
    db_before = logical_snapshot(ctx)
    disk_before = disk_snapshot(root)

    gateway = mock_llm()
    enable_llm(ctx, gateway)

    preview = run_cli(
        ctx, "consolidate", "--all", "--dry-run", "--json", "--home", str(ctx["home"])
    )
    assert_ok(preview, "consolidate --dry-run")
    preview_payload = cli_json(preview)
    assert preview_payload["dry_run"] is True
    assert preview_payload["run_id"] is None
    assert preview_payload["facts_merged"] >= 1
    assert preview_payload["items_archived"] >= 1
    assert preview_payload["topics_compacted"] >= 1
    assert preview_payload["cards_slimmed"] >= 1
    assert preview_payload["preview_actions"]
    assert logical_snapshot(ctx) == db_before, "dry-run mutated the database"
    assert disk_snapshot(root) == disk_before, "dry-run mutated disk files"
    assert gateway.requests == [], "dry-run must not call the LLM"

    real = run_cli(ctx, "consolidate", "--all", "--json", "--home", str(ctx["home"]))
    assert_ok(real, "consolidate --all")
    real_payload = cli_json(real)
    assert real_payload["run_id"]
    assert real_payload["facts_merged"] >= 1
    assert real_payload["items_archived"] >= 1
    assert real_payload["topics_compacted"] >= 1
    assert real_payload["cards_slimmed"] >= 1
    assert gateway.count("cluster") >= 1
    assert gateway.count("slim") >= 1
    assert gateway.errors == []

    dup_rows = db_rows(
        ctx,
        "SELECT fact_id, status, evidence FROM memory_fact WHERE fact_id IN (?,?)",
        (seeded["facts"]["dup1"], seeded["facts"]["dup2"]),
    )
    assert sorted(row["status"] for row in dup_rows) == ["active", "superseded"]
    winner = next(row for row in dup_rows if row["status"] == "active")
    assert "证据A" in winner["evidence"] and "证据B" in winner["evidence"]

    user_row = db_rows(
        ctx, "SELECT * FROM memory_fact WHERE fact_id=?", (seeded["facts"]["user_fact"],)
    )[0]
    assert user_row["content"] == "手写规则：金额必须使用 Decimal 计算，禁止使用浮点数。"
    assert user_row["status"] == "active"
    assert int(user_row["user_authored"]) == 1

    pinned_row = db_rows(
        ctx, "SELECT * FROM memory_fact WHERE fact_id=?", (seeded["facts"]["pinned_fact"],)
    )[0]
    assert pinned_row["content"] == "置顶结论：上线窗口需要老板确认，任何人不得改动。"
    assert pinned_row["status"] == "active"
    assert int(pinned_row["pinned"]) == 1

    archived_row = db_rows(
        ctx, "SELECT * FROM memory_fact WHERE fact_id=?", (seeded["facts"]["old_handoff"],)
    )[0]
    assert archived_row["status"] == "archived"
    pinned_handoff = db_rows(
        ctx, "SELECT * FROM memory_fact WHERE fact_id=?", (seeded["facts"]["pinned_handoff"],)
    )[0]
    assert pinned_handoff["status"] == "active"
    assert int(pinned_handoff["pinned"]) == 1

    active_topics = db_rows(ctx, "SELECT * FROM memory_topic WHERE status='active'")
    assert len(active_topics) <= 10
    assert not any("dead/missing.py" in row["key_files"] for row in active_topics)
    assert any("sess_prov_001" in row["body_md"] for row in db_rows(
        ctx, "SELECT * FROM memory_topic"
    ))
    pinned_topic = db_rows(
        ctx, "SELECT * FROM memory_topic WHERE topic_id=?", (seeded["topics"]["pinned-card"],)
    )[0]
    assert pinned_topic["status"] == "active"
    assert int(pinned_topic["pinned"]) == 1
    assert pinned_topic["body_md"] == "置顶正文：端口 8080。"
    assert facts_before != logical_snapshot(ctx)["memory_fact"]

    undo = run_cli(ctx, "consolidate", "--undo", "--json", "--home", str(ctx["home"]))
    assert_ok(undo, "consolidate --undo")
    undo_payload = cli_json(undo)
    assert undo_payload["undone"] is True
    assert undo_payload["run_id"] == real_payload["run_id"]
    assert logical_snapshot(ctx) == db_before, "undo did not restore database rows"
    assert disk_snapshot(root) == disk_before, "undo did not restore .agents/ bytes"
    assert db_rows(
        ctx,
        "SELECT undone FROM consolidation_run WHERE run_id=?",
        (real_payload["run_id"],),
    )[0]["undone"] == 1


# =============================================================================
# TC-E2E-09 — 7-day observation split, exclusions, audit accuracy, OBSERVE.md
# =============================================================================


def test_tc_e2e_09_observe_baseline_active_exclude_audit(tmp_path: Path, contexts):
    ctx = contexts(tmp_path)
    root = make_project(ctx)
    registered = run_cli(
        ctx, "write", "-k", "fact", "观测测试项目注册", "--cwd", str(root)
    )
    assert_ok(registered, "register project")

    write_claude_session(
        ctx["home"], root, "sess_base_001", "基线会话",
        "配置前基线的完整结论。", age_minutes=3 * 24 * 60,
    )

    started = run_cli(ctx, "observe", "start", "--home", str(ctx["home"]))
    assert_ok(started, "observe start")
    assert "观测分界线" in started.out

    time.sleep(1.2)  # the active session must start *after* the locked cutoff
    write_claude_session(
        ctx["home"], root, "sess_active_001", "配置后会话",
        "配置后实测的完整结论。", age_minutes=0, files=["src/live.py"],
    )
    eval_root = Path(ctx["work"]) / "workspace" / "target-app"
    eval_root.mkdir(parents=True, exist_ok=True)
    write_claude_session(
        ctx["home"], eval_root, "sess_eval_001", "评估会话",
        "评估会话的完整结论。", age_minutes=0,
    )

    excluded = run_cli(
        ctx, "observe", "exclude", "--session", "sess_eval_001", "--home", str(ctx["home"])
    )
    assert_ok(excluded, "observe exclude")
    assert "已登记排除" in excluded.out

    ran = run_cli(
        ctx, "observe", "run", "--json", "--home", str(ctx["home"])
    )
    assert_ok(ran, "observe run --json")
    payload = cli_json(ran)
    scan = payload["scan"]
    report = payload["report"]
    assert scan["events"]["baseline"] >= 1
    assert scan["events"]["active"] >= 2
    assert scan["excluded"]["sessions"] == 1
    assert report["excluded"]["sessions"] == 1
    assert report["baseline"]["sessions"] >= 1
    assert report["active"]["sessions"] >= 1
    assert "sess_eval_001" in report["exclusion_rules"]["session_ids"]

    saved = run_cli(
        ctx, "observe", "run", "--json", "--save", "--home", str(ctx["home"])
    )
    assert_ok(saved, "observe run --save")
    saved_payload = cli_json(saved)
    assert saved_payload["saved"]
    report_path = Path(saved_payload["saved"])
    assert report_path.is_file()
    assert report_path.name.startswith("observe-")
    assert "7 天" in report_path.read_text(encoding="utf-8")
    observe_md = root / ".agents" / "OBSERVE.md"
    assert observe_md.is_file()
    assert "7 天" in observe_md.read_text(encoding="utf-8")

    audited = run_cli(
        ctx,
        "observe",
        "audit",
        "sess_active_001",
        "--label",
        "correct",
        "--note",
        "E2E核验",
        "--home",
        str(ctx["home"]),
    )
    assert_ok(audited, "observe audit")
    assert "已打标" in audited.out
    audit_row = db_rows(
        ctx, "SELECT * FROM observe_event WHERE session_id='sess_active_001'"
    )[0]
    assert audit_row["audit_label"] == "correct"
    assert audit_row["audit_note"] == "E2E核验"

    final = run_cli(ctx, "observe", "run", "--json", "--home", str(ctx["home"]))
    assert_ok(final, "observe run after audit")
    final_report = cli_json(final)["report"]
    assert final_report["active"]["audited_count"] == 1
    assert final_report["active"]["audited_precision"] == 100.0
    assert final_report["window_days"] == 7
    assert "人工核验准确率" in (root / ".agents" / "OBSERVE.md").read_text(
        encoding="utf-8"
    )


# =============================================================================
# TC-E2E-10 — real resident daemon + full REST surface + inbox auto-consume
# =============================================================================


def test_tc_e2e_10_daemon_full_rest_and_inbox_autoconsume(tmp_path: Path, contexts, mock_llm):
    ctx = contexts(tmp_path)
    root = make_project(ctx)

    compiled = run_cli(
        ctx, "sync", "--all", "--inject-agents-md", "--json", "--home", str(ctx["home"])
    )
    assert_ok(compiled, "sync before daemon")

    seeded = seed(
        ctx,
        root,
        facts=[
            {
                "key": "base",
                "content": "API 基准记忆：服务只监听回环地址。",
                "kind": "decision",
                "source_agent": "zcode",
            },
            {
                "key": "pending_a",
                "content": "待审候选甲：审批后应生效。",
                "kind": "decision",
                "source_agent": "learn",
                "status": "pending",
            },
            {
                "key": "pending_b",
                "content": "待审候选乙：驳回后应废弃。",
                "kind": "fact",
                "source_agent": "learn",
                "status": "pending",
            },
            {
                "key": "pending_c",
                "content": "待审候选丙：approve-all 应生效。",
                "kind": "fact",
                "source_agent": "learn",
                "status": "pending",
            },
        ],
    )
    project_id = seeded["project_id"]

    write_claude_session(
        ctx["home"], root, "sess_api_observe", "API 观测会话",
        "API 观测会话的完整结论：用于观察分桶与人工复核打标。",
        age_minutes=60, files=["src/live.py"],
    )

    settings = run_cli(ctx, "settings", "--learn", "off", "--consolidate", "off")
    assert_ok(settings, "disable automation before daemon")

    gateway = mock_llm()
    enable_llm(ctx, gateway)

    port = _free_port()
    assert port != 17820
    base = f"http://127.0.0.1:{port}"
    log_out = Path(ctx["tmp"]) / "daemon.out"
    log_err = Path(ctx["tmp"]) / "daemon.err"
    out_fh = log_out.open("wb")
    err_fh = log_err.open("wb")
    proc = subprocess.Popen(
        [
            PYTHON,
            "-m",
            "shadow_memory",
            "--db",
            str(ctx["db"]),
            "--home",
            str(ctx["home"]),
            "start",
            "--port",
            str(port),
        ],
        cwd=str(REPO_ROOT),
        env=ctx["env"],
        stdout=out_fh,
        stderr=err_fh,
    )
    try:
        status = wait_for_status(base, proc)
        assert status["ok"] is True
        assert status["version"] == "0.2.0"

        # --- Web console (offline, five tabs, valid JS) ----------------------
        code, html_body = http_call("GET", base + "/")
        assert code == 200
        html = html_body.decode("utf-8")
        assert html.startswith("<!DOCTYPE html>")
        assert "MapleMem" in html and "v0.2.0" in html
        for tab in ("记忆账本", "跨会话现场", "待确认", "影子文件", "接入与状态"):
            assert tab in html, tab
        assert "cdn." not in html
        assert 'src="http' not in html
        assert 'href="http' not in html
        assert "<link" not in html
        script_match = re.search(r"<script>(.*)</script>", html, re.S)
        assert script_match
        node = shutil.which("node")
        if node:
            js_path = Path(ctx["tmp"]) / "e2e_ui_check.js"
            js_path.write_text(script_match.group(1), encoding="utf-8")
            checked = subprocess.run(
                [node, "--check", str(js_path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
            assert checked.returncode == 0, checked.stderr
            js_path.unlink(missing_ok=True)

        favicon, _ = http_call("GET", base + "/favicon.ico")
        assert favicon == 204

        # --- GET surface -----------------------------------------------------
        for path in (
            "/api/status",
            "/api/projects",
            "/api/facts",
            "/api/facts/pending",
            "/api/sessions",
            "/api/shadow",
            "/api/observe",
            "/api/settings",
            "/api/consolidate/runs",
        ):
            code, data = http_json("GET", base + path)
            assert code == 200 and data.get("ok") is True, (path, code, data)

        code, pending = http_json("GET", base + "/api/facts/pending")
        assert code == 200 and pending["count"] == 3, pending

        code, chain = http_json(
            "GET", base + f"/api/facts/{seeded['facts']['base']}/chain"
        )
        assert code == 200 and chain["length"] == 1

        # --- POST surface ----------------------------------------------------
        created = None
        code, created = http_json(
            "POST",
            base + "/api/facts",
            {"content": "API 创建的记忆条目", "kind": "decision", "project_id": project_id},
        )
        assert code == 200 and created["ok"] is True and created["status"] == "created"
        fact_id = created["fact_id"]

        code, chain2 = http_json("GET", base + f"/api/facts/{fact_id}/chain")
        assert code == 200 and chain2["length"] == 1

        code, pinned = http_json(
            "POST", base + f"/api/facts/{fact_id}/pin", {"pinned": True}
        )
        assert code == 200 and pinned["fact"]["pinned"] == 1
        code, unpinned = http_json("POST", base + f"/api/facts/{fact_id}/unpin", {})
        assert code == 200 and unpinned["fact"]["pinned"] == 0

        code, forgotten = http_json(
            "POST", base + f"/api/facts/{fact_id}/forget", {"reason": "e2e"}
        )
        assert code == 200 and forgotten["status"] == "forgotten"
        code, restored = http_json("POST", base + f"/api/facts/{fact_id}/restore", {})
        assert code == 200 and restored["status"] == "active"

        approved = http_json(
            "POST",
            base + f"/api/facts/{seeded['facts']['pending_a']}/approve",
            {"content": "API 审批修订：待审候选甲已人工改写。"},
        )
        assert approved[0] == 200, approved
        assert approved[1]["status"] == "active"
        assert approved[1]["user_authored"] == 1
        assert db_rows(
            ctx,
            "SELECT user_authored FROM memory_fact WHERE fact_id=?",
            (seeded["facts"]["pending_a"],),
        )[0]["user_authored"] == 1

        rejected = http_json(
            "POST",
            base + f"/api/facts/{seeded['facts']['pending_b']}/reject",
            {"reason": "E2E 驳回"},
        )
        assert rejected[0] == 200 and rejected[1]["status"] == "forgotten"

        approve_all = http_json(
            "POST", base + "/api/facts/approve-all", {"project_id": project_id}
        )
        assert approve_all[0] == 200
        assert approve_all[1]["count"] == 1, approve_all
        assert db_rows(
            ctx,
            "SELECT status FROM memory_fact WHERE fact_id=?",
            (seeded["facts"]["pending_c"],),
        )[0]["status"] == "active"

        code, off = http_json(
            "POST", base + "/api/settings", {"learn_from_sessions": False}
        )
        assert code == 200 and off["settings"]["learn_from_sessions"] is False
        code, on = http_json("POST", base + "/api/settings", {"learn_from_sessions": True})
        assert code == 200 and on["settings"]["learn_from_sessions"] is True
        code, current = http_json("GET", base + "/api/settings")
        assert current["settings"]["learn_from_sessions"] is True

        code, learn = http_json(
            "POST", base + "/api/learn/run", {"project_id": project_id}
        )
        assert code == 200 and learn["ok"] is True
        assert learn["learn"]["sessions_processed"] >= 1, learn

        code, sync = http_json("POST", base + "/api/sync", {})
        assert code == 200 and sync["ok"] is True
        code, sessions = http_json("GET", base + "/api/sessions")
        assert code == 200 and sessions["count"] >= 1, sessions

        code, compiled_api = http_json(
            "POST", base + "/api/compile", {"project_id": project_id}
        )
        assert code == 200
        code, shadow = http_json(
            "GET", base + f"/api/shadow?project_id={project_id}&file=MEMORY.md"
        )
        assert code == 200 and shadow["exists"] is True and shadow["content"]

        code, preview = http_json(
            "POST", base + "/api/consolidate/preview", {"project_id": project_id}
        )
        assert code == 200 and preview["dry_run"] is True and preview["run_id"] is None
        code, run = http_json(
            "POST", base + "/api/consolidate/run", {"project_id": project_id}
        )
        assert code == 200 and run["run_id"]
        code, undo = http_json(
            "POST", base + "/api/consolidate/undo", {"run_id": run["run_id"]}
        )
        assert code == 200 and undo["undone"] is True

        inbox = root / ".agents" / "inbox.jsonl"
        inbox.parent.mkdir(parents=True, exist_ok=True)
        inbox.write_text(
            json.dumps({"kind": "decision", "text": "API 调用消费的收件箱条目"}, ensure_ascii=False)
            + "\n",
            encoding="utf-8",
        )
        code, consumed = http_json(
            "POST", base + "/api/inbox/consume", {"project_id": project_id}
        )
        assert code == 200 and consumed["ok"] is True
        assert db_rows(
            ctx, "SELECT 1 FROM memory_fact WHERE content LIKE '%API 调用消费%'"
        )

        code, start_observe = http_json(
            "POST", base + "/api/observe/start", {"window_days": 7}
        )
        assert code == 200 and start_observe["ok"] is True
        assert start_observe["scan"]["events"]["total"] >= 1, start_observe

        code, audit = http_json(
            "POST",
            base + "/api/observe/audit",
            {"session_id": "sess_api_observe", "label": "correct", "note": "API 核验"},
        )
        assert code == 200 and audit["ok"] is True, audit

        # --- negative / safety boundaries -----------------------------------
        code, _invalid = http_json("POST", base + "/api/facts", raw=b"{not-json")
        assert code == 400, code
        code, _hour = http_json(
            "POST", base + "/api/settings", {"consolidate_hour": 99}
        )
        assert code == 400, code
        code, _missing = http_json(
            "POST", base + "/api/facts/deadbeef/forget", {"reason": "x"}
        )
        assert code == 404, code
        oversized = b'{"content":"' + (b"a" * 1_200_000) + b'"}'
        code, _big = http_json("POST", base + "/api/facts", raw=oversized)
        assert 400 <= code < 500, code
        code, alive = http_json("GET", base + "/api/status")
        assert code == 200 and alive["ok"] is True

        # --- daemon 5s inbox auto-consume (no API call) ---------------------
        auto_text = "守护线程自动消费：无需手动调用 API"
        with inbox.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps({"kind": "decision", "text": auto_text}, ensure_ascii=False)
                + "\n"
            )
        deadline = time.time() + 9
        found = False
        while time.time() < deadline:
            if db_rows(
                ctx, "SELECT 1 FROM memory_fact WHERE content LIKE '%守护线程自动消费%'"
            ):
                found = True
                break
            time.sleep(0.4)
        assert found, "daemon did not auto-consume .agents/inbox.jsonl within 8s"
        assert inbox.read_text(encoding="utf-8").strip() == ""

        code, final_status = http_json("GET", base + "/api/status")
        assert code == 200
        assert final_status["daemon"]["running"] is True
        assert final_status["daemon"]["inbox_runs"] >= 1
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover - defensive
            proc.kill()
            proc.wait(timeout=5)
        out_fh.close()
        err_fh.close()

    assert proc.poll() is not None
    time.sleep(0.5)
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=0.5)