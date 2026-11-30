"""Local-only HTTP API + single-page viewer (stdlib ``ThreadingHTTPServer``).

Binding defaults to ``127.0.0.1:17820``.  There is no authentication because
there is no remote surface: the socket never leaves loopback.
"""

from __future__ import annotations

import json
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from . import __version__
from .attribution import resolve_source
from .compiler import compile_project, consume_inbox, read_shadow_file
from .consolidate import run_consolidation, undo_consolidation
from .daemon import Daemon, run_sync
from .learn import DEFAULT_SETTINGS, get_settings, run_learn_pass, update_settings
from .onboard import inspect_agents
from .observe import (
    add_exclusions,
    audit_event,
    build_report,
    clear_exclusions,
    exclusion_rules,
    init_experiment,
    scan_sessions,
)
from .store import Store

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 17820


class AppState:
    """Everything a request handler needs, assembled once."""

    def __init__(
        self,
        store: Store,
        *,
        home: Optional[Path] = None,
        daemon: Optional[Daemon] = None,
    ) -> None:
        self.store = store
        self.home = home
        self.daemon = daemon
        self.host = DEFAULT_HOST
        self.port = DEFAULT_PORT
        self.started_at = __import__("time").time()
        self._lock = threading.Lock()

    # -- helpers ------------------------------------------------------------

    def resolve_project(self, project_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if project_id:
            return self.store.get_project(project_id)
        projects = self.store.list_projects()
        return projects[0] if len(projects) == 1 else None

    def project_for_root(self, root: str) -> Dict[str, Any]:
        return self.store.ensure_project(root)


class Handler(BaseHTTPRequestHandler):
    server_version = f"shadow-memory/{__version__}"
    state: AppState  # injected by create_server

    # -- plumbing -----------------------------------------------------------

    def log_message(self, fmt: str, *args: Any) -> None:  # keep the console quiet
        return

    def _send(self, code: int, body: bytes, ctype: str, *, cache: bool = False) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        if not cache:
            self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):  # pragma: no cover
            pass

    def _json(self, data: Any, code: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False, indent=None).encode("utf-8")
        self._send(code, body, "application/json; charset=utf-8")

    def _error(self, message: str, code: int = 400) -> None:
        self._json({"ok": False, "error": message}, code)

    def _body(self) -> Dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return {}
        if length <= 0:
            return {}
        raw = self.rfile.read(min(length, 1_000_000))
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {}
        return obj if isinstance(obj, dict) else {}

    # -- routing ------------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        qs = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        try:
            if path == "/":
                from .web_ui import HTML

                self._send(200, HTML.encode("utf-8"), "text/html; charset=utf-8", cache=False)
            elif path == "/api/status":
                self._json(self._api_status())
            elif path == "/api/projects":
                self._json({"ok": True, "projects": self.state.store.list_projects()})
            elif path == "/api/facts":
                self._json(self._api_facts(qs))
            elif path == "/api/sessions":
                self._json(self._api_sessions(qs))
            elif path == "/api/shadow":
                self._json(self._api_shadow(qs))
            elif path == "/api/settings":
                self._json(self._api_settings())
            elif path == "/api/review":
                self._json(self._api_review(qs))
            elif path == "/api/consolidate/runs":
                self._json(self._api_consolidate_runs())
            elif path == "/api/agents":
                self._json({"ok": True, "agents": inspect_agents(self.state.store, self.state.home)})
            elif path == "/api/observe":
                self._json(
                    {
                        "ok": True,
                        **build_report(
                            self.state.store,
                            include_excluded=qs.get("include_excluded") == "1",
                        ),
                    }
                )
            elif path == "/api/observe/exclude":
                self._json(
                    {
                        "ok": True,
                        "rules": exclusion_rules(self.state.store),
                        "report": build_report(self.state.store),
                    }
                )
            elif path == "/api/facts/pending":
                pid = qs.get("project_id") or None
                facts = self.state.store.list_pending_facts(pid)
                self._json({"ok": True, "count": len(facts), "facts": facts, "pending": facts})
            elif path.startswith("/api/facts/") and path.endswith("/chain"):
                fid = path[len("/api/facts/") : -len("/chain")].strip("/")
                self._json(self._api_chain(fid))
            elif path == "/favicon.ico":
                self._send(204, b"", "image/x-icon")
            else:
                self._error(f"not found: {path}", 404)
        except KeyError as exc:
            self._error(str(exc), 404)
        except Exception as exc:  # pragma: no cover - defensive
            self._error(f"{type(exc).__name__}: {exc}", 500)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        body = self._body()
        try:
            if path == "/api/facts":
                self._json(self._api_write_fact(body))
            elif path == "/api/facts/approve-all":
                self._json(self._api_approve_all(body))
            elif path == "/api/settings":
                self._json(self._api_update_settings(body))
            elif path == "/api/learn/run":
                self._json(self._api_learn_run(body))
            elif path == "/api/review/decide":
                self._json(self._api_review_decide(body))
            elif path == "/api/consolidate/preview":
                self._json(self._api_consolidate_preview(body))
            elif path == "/api/consolidate/run":
                self._json(self._api_consolidate_run(body))
            elif path == "/api/consolidate/undo":
                self._json(self._api_consolidate_undo(body))
            elif path == "/api/sync":
                self._json(self._api_sync(body))
            elif path == "/api/compile":
                self._json(self._api_compile(body))
            elif path == "/api/inbox/consume":
                self._json(self._api_consume(body))
            elif path == "/api/observe/start":
                self._json(self._api_observe_start(body))
            elif path == "/api/observe/scan":
                self._json(self._api_observe_scan(body))
            elif path == "/api/observe/exclude":
                self._json(self._api_observe_exclude(body))
            elif path == "/api/observe/audit":
                self._json(self._api_observe_audit(body))
            elif path.startswith("/api/facts/") and path.endswith("/unpin"):
                fid = path[len("/api/facts/") : -len("/unpin")].strip("/")
                self._json(self._api_fact_pin(fid, {"pinned": False}))
            elif path.startswith("/api/facts/") and path.endswith("/approve"):
                fid = path[len("/api/facts/") : -len("/approve")].strip("/")
                self._json(self._api_fact_approve(fid, body))
            elif path.startswith("/api/facts/") and path.endswith("/reject"):
                fid = path[len("/api/facts/") : -len("/reject")].strip("/")
                self._json(self._api_fact_reject(fid, body))
            elif path.startswith("/api/facts/") and path.endswith("/pin"):
                fid = path[len("/api/facts/") : -len("/pin")].strip("/")
                self._json(self._api_fact_pin(fid, body))
            elif path.startswith("/api/topics/") and path.endswith("/pin"):
                tid = path[len("/api/topics/") : -len("/pin")].strip("/")
                self._json(self._api_topic_pin(tid, body))
            elif path.startswith("/api/facts/") and path.endswith("/forget"):
                fid = path[len("/api/facts/") : -len("/forget")].strip("/")
                self._json(self._api_forget(fid, body))
            elif path.startswith("/api/facts/") and path.endswith("/restore"):
                fid = path[len("/api/facts/") : -len("/restore")].strip("/")
                self._json(self._api_restore(fid))
            else:
                self._error(f"not found: {path}", 404)
        except KeyError as exc:
            self._error(str(exc), 404)
        except ValueError as exc:
            self._error(str(exc), 400)
        except Exception as exc:  # pragma: no cover - defensive
            self._error(f"{type(exc).__name__}: {exc}", 500)

    # -- endpoints ----------------------------------------------------------

    def _api_status(self) -> Dict[str, Any]:
        st = self.state
        counts = st.store.counts()
        agents = inspect_agents(st.store, st.home)
        import time as _t

        return {
            "ok": True,
            "version": __version__,
            "service": "shadow-memory",
            "host": st.host,
            "port": st.port,
            "uptime_seconds": round(_t.time() - st.started_at, 1),
            "data": {"db": str(st.store.path), "home": str(Path(st.store.path).parent)},
            "counts": counts,
            "daemon": st.daemon.status() if st.daemon else {"running": False},
            "agents": agents,
            "budget": 450,
        }

    def _api_facts(self, qs: Dict[str, str]) -> Dict[str, Any]:
        store = self.state.store
        status = qs.get("status") or None
        scope = qs.get("scope") or None
        facts = store.search_facts(
            q=qs.get("q") or None,
            project_id=qs.get("project_id") or None,
            scope=scope,
            kind=qs.get("kind") or None,
            status=status,
            limit=int(qs.get("limit") or 200),
            include_expired=qs.get("include_expired") == "1",
        )
        return {"ok": True, "count": len(facts), "facts": facts}

    def _api_chain(self, fact_id: str) -> Dict[str, Any]:
        store = self.state.store
        chain = store.get_fact_chain(fact_id)
        if not chain:
            raise KeyError(f"no fact matches {fact_id!r}")
        current = store.get_fact(chain[-1]["fact_id"])
        return {"ok": True, "fact": current, "chain": chain, "length": len(chain)}

    def _api_write_fact(self, body: Dict[str, Any]) -> Dict[str, Any]:
        store = self.state.store
        content = body.get("content") or body.get("text")
        if not content or not str(content).strip():
            raise ValueError("content required")
        scope = str(body.get("scope") or "project")
        project_id = None if scope == "global" else (body.get("project_id") or None)
        if scope != "global" and not project_id and body.get("root"):
            project_id = store.ensure_project(body["root"])["project_id"]
        if scope != "global" and not project_id:
            proj = self.state.resolve_project(None)
            project_id = proj["project_id"] if proj else None

        cwd = str(body.get("cwd") or body.get("root") or "")
        if not cwd and project_id:
            proj = store.get_project(project_id)
            cwd = str((proj or {}).get("root") or "")
        explicit_agent = str(body.get("source_agent") or "").strip()
        if explicit_agent:
            source_agent, source_session = resolve_source(
                agent=explicit_agent,
                session=str(body.get("source_session") or ""),
                cwd=cwd,
                home=self.state.home,
                fallback="web",
            )
        else:
            # Web UI 手写记忆默认归因 user，避免误标成最近 15 分钟跑过的 Agent 会话
            source_agent = "user"
            source_session = str(body.get("source_session") or "")
        result = store.write_fact(
            content=str(content),
            project_id=project_id,
            scope=scope,
            kind=str(body.get("kind") or "fact"),
            evidence=str(body.get("evidence") or ""),
            confidence=float(body.get("confidence") or 0.8),
            source_agent=source_agent,
            source_session=source_session,
            supersedes_id=body.get("supersedes_id") or body.get("replace") or None,
            ttl_days=body.get("ttl_days"),
        )
        self._recompile(project_id)
        return {"ok": True, **result}

    def _api_forget(self, fact_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
        store = self.state.store
        fact = store.get_fact(fact_id)
        res = store.forget_fact(fact_id, str(body.get("reason") or "web"))
        self._recompile(fact.get("project_id") if fact else None)
        return {"ok": True, **res}

    def _api_restore(self, fact_id: str) -> Dict[str, Any]:
        store = self.state.store
        fact = store.get_fact(fact_id)
        res = store.restore_fact(fact_id)
        self._recompile(fact.get("project_id") if fact else None)
        return {"ok": True, **res}

    def _api_fact_approve(self, fact_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
        store = self.state.store
        result = store.approve_pending_fact(
            fact_id,
            content=body.get("content"),
            kind=body.get("kind"),
        )
        fact = store.get_fact(fact_id)
        self._recompile(fact.get("project_id") if fact else None)
        return {"ok": True, "action": "approve", **result}

    def _api_fact_reject(self, fact_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
        store = self.state.store
        fact = store.get_fact(fact_id)
        result = store.reject_pending_fact(
            fact_id, str(body.get("reason") or "rejected by user")
        )
        self._recompile(fact.get("project_id") if fact else None)
        return {"ok": True, "action": "reject", **result}

    def _api_approve_all(self, body: Dict[str, Any]) -> Dict[str, Any]:
        store = self.state.store
        project_id = body.get("project_id") or None
        facts = store.list_pending_facts(project_id)
        results = [
            store.approve_pending_fact(f.get("fact_id") or "") for f in facts
        ]
        self._recompile(project_id)
        return {
            "ok": True,
            "action": "approve_all",
            "count": len(results),
            "results": results,
        }

    def _api_learn_run(self, body: Dict[str, Any]) -> Dict[str, Any]:
        result = run_learn_pass(
            self.state.store,
            project_id=body.get("project_id") or None,
            home=self.state.home,
            use_llm=False if body.get("no_llm") else None,
        )
        return {"ok": True, "learn": result}

    def _api_consolidate_preview(self, body: Dict[str, Any]) -> Dict[str, Any]:
        report = run_consolidation(
            self.state.store,
            project_id=body.get("project_id") or None,
            dry_run=True,
            use_llm=False if body.get("no_llm") else None,
            trigger=str(body.get("trigger") or "manual"),
            home=self.state.home,
        )
        return {"ok": True, **report}

    def _api_observe_start(self, body: Dict[str, Any]) -> Dict[str, Any]:
        store = self.state.store
        info = init_experiment(
            store,
            window_days=int(body.get("window_days") or 7),
            reset=bool(body.get("reset")),
        )
        scan = scan_sessions(
            store, home=self.state.home, window_days=info["window_days"]
        )
        return {
            "ok": True,
            "experiment": info,
            "scan": scan,
            "report": build_report(store),
        }

    def _api_sessions(self, qs: Dict[str, str]) -> Dict[str, Any]:
        store = self.state.store
        pid = qs.get("project_id") or None
        sessions = store.list_sessions(pid, limit=int(qs.get("limit") or 60))
        pulse = []
        for s in sessions:
            if (s.get("age_seconds") or 0) <= 30 * 60:
                pulse.append(
                    {
                        "session_key": s["session_key"],
                        "agent": s["agent"],
                        "title": s.get("clean_title"),
                        "state": "RUNNING" if (s.get("age_seconds") or 0) <= 180 else "RECENT",
                        "age_seconds": round(s.get("age_seconds") or 0, 1),
                    }
                )
        return {"ok": True, "count": len(sessions), "pulse": pulse, "sessions": sessions}

    def _api_shadow(self, qs: Dict[str, str]) -> Dict[str, Any]:
        proj = self.state.resolve_project(qs.get("project_id"))
        if not proj:
            # 默认“全部项目”视角自动选取最近活跃且存在的项目，不再直接报错
            for cand in self.state.store.list_projects():
                if cand.get("root") and Path(cand["root"]).is_dir():
                    proj = cand
                    break
        if not proj:
            raise ValueError("project_id required (no valid projects)")
        filename = qs.get("file") or "MEMORY.md"
        data = read_shadow_file(Path(proj["root"]), filename)
        return {"ok": True, "project_id": proj["project_id"], "project_name": proj.get("name"), **data}

    def _api_sync(self, body: Dict[str, Any]) -> Dict[str, Any]:
        store = self.state.store
        pid = body.get("project_id")
        if pid:
            proj = store.get_project(pid)
            if not proj:
                raise KeyError(f"unknown project {pid}")
            rep = run_sync(store, cwd=proj["root"], home=self.state.home)
        else:
            rep = run_sync(store, all_projects=True, home=self.state.home)
        return {"ok": True, **rep}

    def _api_compile(self, body: Dict[str, Any]) -> Dict[str, Any]:
        pid = body.get("project_id")
        proj = self.state.resolve_project(pid)
        if not proj:
            raise ValueError("project_id required")
        res = compile_project(self.state.store, proj, force_agents_sync=True)
        return {"ok": True, **res}

    def _api_consume(self, body: Dict[str, Any]) -> Dict[str, Any]:
        proj = self.state.resolve_project(body.get("project_id"))
        if not proj:
            raise ValueError("project_id required")
        res = consume_inbox(self.state.store, proj)
        compiled = compile_project(self.state.store, proj, force_agents_sync=True)
        return {"ok": True, "inbox": res, "compiled": compiled}

    def _api_observe_scan(self, body: Dict[str, Any]) -> Dict[str, Any]:
        store = self.state.store
        window = body.get("window_days")
        window_days = int(window) if window else None
        if body.get("reset"):
            init_experiment(
                store,
                window_days=window_days or 7,
                reset=True,
            )
        scan = scan_sessions(
            store,
            home=self.state.home,
            window_days=window_days,
            rescan=bool(body.get("rescan")),
        )
        return {
            "ok": True,
            "scan": scan,
            "report": build_report(
                store, include_excluded=bool(body.get("include_excluded"))
            ),
        }

    def _api_observe_exclude(self, body: Dict[str, Any]) -> Dict[str, Any]:
        store = self.state.store
        if body.get("clear"):
            res = clear_exclusions(store)
        else:
            raw_ids = body.get("session_ids") or body.get("session_id") or []
            raw_prefixes = body.get("cwd_prefixes") or body.get("cwd_prefix") or []
            if isinstance(raw_ids, str):
                raw_ids = [raw_ids]
            if isinstance(raw_prefixes, str):
                raw_prefixes = [raw_prefixes]
            ids = [str(x) for x in raw_ids if str(x).strip()]
            prefixes = [str(x) for x in raw_prefixes if str(x).strip()]
            if not ids and not prefixes:
                raise ValueError("session_ids / cwd_prefixes (or clear) required")
            res = add_exclusions(store, session_ids=ids, cwd_prefixes=prefixes)
        return {"ok": True, **res, "report": build_report(store)}

    def _api_observe_audit(self, body: Dict[str, Any]) -> Dict[str, Any]:
        session_id = str(body.get("session_id") or "").strip()
        if not session_id:
            raise ValueError("session_id required")
        label = str(body.get("label") or "").strip()
        if not label:
            raise ValueError("label required (correct|wrong|na)")
        return audit_event(
            self.state.store, session_id, label, str(body.get("note") or "")
        )

    # -- switch ②/③ endpoints ------------------------------------------------

    def _api_settings(self) -> Dict[str, Any]:
        store = self.state.store
        undo_run = store.latest_undoable_run()
        return {
            "ok": True,
            "settings": get_settings(store),
            "pending_count": len(store.list_pending_facts()),
            "runs": store.list_consolidation_runs(10),
            "undoable_run_id": undo_run["run_id"] if undo_run else None,
        }

    def _api_update_settings(self, body: Dict[str, Any]) -> Dict[str, Any]:
        payload = body.get("settings") if isinstance(body.get("settings"), dict) else body
        values = {k: v for k, v in payload.items() if k in DEFAULT_SETTINGS}
        if not values:
            raise ValueError("no known setting keys supplied")
        return {"ok": True, "settings": update_settings(self.state.store, **values)}

    def _api_fact_pin(self, fact_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
        pinned = bool(body.get("pinned", True))
        fact = self.state.store.set_fact_pinned(fact_id, pinned)
        self._recompile(fact.get("project_id"))
        return {"ok": True, "fact": fact, "pinned": pinned}

    def _api_topic_pin(self, topic_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
        pinned = bool(body.get("pinned", True))
        topic = self.state.store.set_topic_pinned(topic_id, pinned)
        self._recompile(topic.get("project_id"))
        return {"ok": True, "topic": topic, "pinned": pinned}

    def _api_review(self, qs: Dict[str, str]) -> Dict[str, Any]:
        store = self.state.store
        facts = store.list_pending_facts(qs.get("project_id") or None)
        return {"ok": True, "count": len(facts), "facts": facts, "pending": facts}

    def _api_review_decide(self, body: Dict[str, Any]) -> Dict[str, Any]:
        store = self.state.store
        action = str(body.get("action") or "").strip().lower()
        project_id = body.get("project_id") or None
        if action == "approve_all":
            facts = store.list_pending_facts(project_id)
            results = [
                store.approve_pending_fact(f.get("fact_id") or "")
                for f in facts
            ]
            self._recompile(project_id)
            return {"ok": True, "action": action, "count": len(results), "results": results}
        fact_id = body.get("fact_id") or body.get("id")
        if not fact_id:
            raise ValueError("fact_id required")
        if action == "approve":
            result = store.approve_pending_fact(
                str(fact_id),
                content=body.get("content"),
                kind=body.get("kind"),
            )
            fact = store.get_fact(str(fact_id))
            self._recompile(fact.get("project_id") if fact else project_id)
            return {"ok": True, "action": action, **result}
        if action == "reject":
            result = store.reject_pending_fact(
                str(fact_id), str(body.get("reason") or "rejected by user")
            )
            fact = store.get_fact(str(fact_id))
            self._recompile(fact.get("project_id") if fact else project_id)
            return {"ok": True, "action": action, **result}
        raise ValueError("action must be approve | reject | approve_all")

    def _api_consolidate_runs(self) -> Dict[str, Any]:
        runs = self.state.store.list_consolidation_runs(10)
        return {"ok": True, "count": len(runs), "runs": runs}

    def _api_consolidate_run(self, body: Dict[str, Any]) -> Dict[str, Any]:
        store = self.state.store
        project_id = body.get("project_id") or None
        learn_result = None
        if body.get("learn_now"):
            learn_result = run_learn_pass(
                store,
                project_id=project_id,
                home=self.state.home,
                use_llm=False if body.get("no_llm") else None,
            )
            if body.get("learn_only"):
                return {"ok": True, "learn": learn_result}
        report = run_consolidation(
            store,
            project_id=project_id,
            dry_run=bool(body.get("dry_run")),
            use_llm=False if body.get("no_llm") else None,
            trigger=str(body.get("trigger") or "manual"),
            home=self.state.home,
        )
        return {"ok": True, **report, "learn": learn_result}

    def _api_consolidate_undo(self, body: Dict[str, Any]) -> Dict[str, Any]:
        return undo_consolidation(
            self.state.store, body.get("run_id") or None
        )

    def _recompile(self, project_id: Optional[str]) -> None:
        if project_id:
            proj = self.state.store.get_project(project_id)
            if not proj:
                return
            try:
                compile_project(self.state.store, proj, force_agents_sync=True)
            except Exception:  # pragma: no cover - never fail a write over a render
                pass
            return
        # global scope: recompile all valid existing non-noise projects
        from .backfill import is_noise_project_path
        for proj in self.state.store.list_projects():
            root = proj.get("root") or ""
            if not root or is_noise_project_path(root) or not Path(root).is_dir():
                continue
            try:
                compile_project(self.state.store, proj, force_agents_sync=True)
            except Exception:  # pragma: no cover
                continue


def create_server(
    store: Store,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    *,
    home: Optional[Path] = None,
    daemon: Optional[Daemon] = None,
) -> ThreadingHTTPServer:
    state = AppState(store, home=home, daemon=daemon)
    state.host = host
    state.port = port
    handler = type("BoundHandler", (Handler,), {"state": state})
    httpd = ThreadingHTTPServer((host, port), handler)
    httpd.daemon_threads = True
    httpd.allow_reuse_address = True
    httpd.app_state = state  # type: ignore[attr-defined]
    return httpd


def serve_forever(
    store: Store,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    *,
    home: Optional[Path] = None,
    daemon: Optional[Daemon] = None,
) -> None:
    httpd = create_server(store, host, port, home=home, daemon=daemon)
    try:
        httpd.serve_forever(poll_interval=0.2)
    finally:
        httpd.server_close()