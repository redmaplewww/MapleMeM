"""``smem`` command line interface (argparse only, no third-party deps)."""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import webbrowser
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import __version__
from .attribution import resolve_source
from .compiler import compile_project, consume_inbox, read_shadow_file
from .consolidate import run_consolidation, undo_consolidation
from .daemon import Daemon, run_sync
from .learn import get_settings, run_learn_pass, update_settings
from .onboard import apply_init, apply_uninstall, inspect_agents
from .store import Store, resolve_db_path, resolve_home, safe_slug

PROG = "smem"


# --- console encoding guard --------------------------------------------------

def harden_console_streams() -> None:
    """Never crash on a non-UTF-8 console (Windows ``cp936``/``gbk`` pipes).

    The CLI prints Unicode glyphs (``✓`` / ``→`` / ``·``).  When stdout or
    stderr is a real file/pipe whose encoding cannot represent them, Python
    raises ``UnicodeEncodeError`` mid-command.  Reconfiguring ``errors`` to
    ``replace`` keeps every command exit-code clean; genuine UTF-8 terminals
    are untouched (their encoding already handles all glyphs, so behaviour is
    byte-identical).
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            encoding = (getattr(stream, "encoding", None) or "").lower()
            reconfigure = getattr(stream, "reconfigure", None)
            if not encoding or "utf" in encoding or not callable(reconfigure):
                continue
            reconfigure(errors="replace")
        except (ValueError, OSError, AttributeError):  # pragma: no cover - defensive
            continue


# --- output helpers ----------------------------------------------------------

def _supports_color() -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    return sys.stdout.isatty()


def _c(text: str, code: str) -> str:
    if not _supports_color():
        return text
    return f"\033[{code}m{text}\033[0m"


def dim(t: str) -> str:
    return _c(t, "2")


def bold(t: str) -> str:
    return _c(t, "1")


def ok(t: str) -> str:
    return _c(t, "32")


def warn(t: str) -> str:
    return _c(t, "33")


def bad(t: str) -> str:
    return _c(t, "31")


def accent(t: str) -> str:
    return _c(t, "36")


def _kv(label: str, value: Any, width: int = 18) -> str:
    return f"  {dim(label.ljust(width))} {value}"


# --- shared ------------------------------------------------------------------

def _store(args) -> Store:
    return Store(args.db)


def _cwd(args) -> str:
    return os.path.abspath(getattr(args, "cwd", None) or os.getcwd())


def _do_sync(args, store: Store) -> Dict[str, Any]:
    return run_sync(
        store,
        cwd=_cwd(args),
        all_projects=bool(getattr(args, "all", False)),
        collect=True,
        home=getattr(args, "home", None),
        sync_agents=bool(getattr(args, "inject_agents_md", False)),
        force_agents_sync=bool(getattr(args, "inject_agents_md", False)),
    )


def _print_sync_report(report: Dict[str, Any], as_json: bool = False) -> None:
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return
    col = report.get("collected") or {}
    agents = col.get("agents") or {}
    if agents:
        print(bold("采集"))
        for name, r in agents.items():
            cnt = r.get("count", 0)
            extra = r.get("skipped") or r.get("error")
            line = _kv(name, f"{cnt} 条会话")
            if extra:
                line += dim(f"  ({extra})")
            print(line)
    if report.get("projects"):
        print(bold("编译"))
        for p in report["projects"]:
            print(
                _kv(
                    p.get("name") or "?",
                    f"{p['facts']} 记忆 · {p['sessions']} 会话 · "
                    f"{p['est_tokens']}/450 tokens"
                    + (dim("  · AGENTS.md 推迟(活跃中)") if p.get("agents_md_deferred") else ""),
                )
            )
    for err in report.get("errors") or []:
        print(bad("  ! " + err))


# --- commands ----------------------------------------------------------------

def cmd_init(args) -> int:
    store = _store(args)
    dry = not args.yes
    agents = inspect_agents(store, args.home)
    print(bold("Agent 探测"))
    for a in agents:
        if a["configured"]:
            state = ok("已接入")
        elif a["installed"]:
            state = warn("已安装 · 未接入")
        else:
            state = dim("未安装")
        print(_kv(a["label"], f"{state}  {dim(a['path'])}"))

    result = apply_init(
        dry_run=dry,
        create_missing=bool(args.create_missing),
        home=args.home,
        agents=args.agent or None,
    )
    print()
    print(bold("预览" if dry else "写入"))
    for r in result["results"]:
        if r.get("action", "").startswith("skipped"):
            print(_kv(r["agent"], dim(r["action"])))
            continue
        if r.get("changed") or "preview" in r:
            tag = ok(r["action"])
            print(_kv(r["agent"], f"{tag}  {dim(r['path'])}"))
            if r.get("backup"):
                print(_kv("", dim("backup → " + r["backup"])))
        else:
            print(_kv(r["agent"], dim("无变化")))
    skills = result.get("skills") or []
    if skills:
        print()
        print(bold("Skill 同步"))
        for sk in skills:
            act = sk.get("action") or "unchanged"
            tag = dim("无变化") if act == "unchanged" else ok(act)
            print(_kv("maplemem", f"{tag}  {dim(sk['path'])}"))
    if dry:
        print()
        print(dim("这是 dry-run。确认无误后运行： ") + accent(f"{PROG} init --yes"))
    else:
        print()
        print(ok("✓ 已接入。") + " 下一步： " + accent(f"{PROG} sync --all") + " 然后 " + accent(f"{PROG} start"))
    store.close()
    return 0


def cmd_uninstall(args) -> int:
    dry = not args.yes
    result = apply_uninstall(dry_run=dry, home=args.home, agents=args.agent or None)
    print(bold("预览" if dry else "卸载"))
    for r in result["results"]:
        action = r.get("action", "")
        if action.startswith("skipped"):
            print(_kv(r["agent"], dim(action)))
        elif r.get("changed") or "preview" in r:
            print(_kv(r["agent"], f"{ok(action)}  {dim(r['path'])}"))
            if r.get("backup"):
                print(_kv("", dim("backup → " + r["backup"])))
        else:
            print(_kv(r["agent"], dim("无变化")))
    if getattr(args, "clean_projects", False):
        from .compiler import remove_agents_block
        store = _store(args)
        try:
            cleaned = 0
            for p in store.list_projects():
                root = p.get("root") or ""
                if not root or not Path(root).is_dir():
                    continue
                if dry:
                    am = Path(root) / "AGENTS.md"
                    if am.exists() and "<!-- shadow-memory-index:start -->" in am.read_text(encoding="utf-8", errors="replace"):
                        print(_kv("project", f"{ok('remove-block')}  {dim(str(am))}"))
                        cleaned += 1
                else:
                    res = remove_agents_block(Path(root))
                    if res.get("changed"):
                        print(_kv("project", f"{ok(res['action'])}  {dim(res['path'])}"))
                        cleaned += 1
            print(_kv("项目受控块", f"{'预计清理' if dry else '已清理'} {cleaned} 个项目"))
        finally:
            store.close()
    if dry:
        print()
        print(dim("这是 dry-run。确认无误后运行： ") + accent(f"{PROG} uninstall --yes" + (" --clean-projects" if getattr(args, "clean_projects", False) else "")))
    else:
        print()
        print(ok("✓ 已卸载，受控块已移除。"))
    return 0


def cmd_sync(args) -> int:
    store = _store(args)
    try:
        report = _do_sync(args, store)
        _print_sync_report(report, as_json=bool(args.json))
        return 0
    finally:
        store.close()


def cmd_write(args) -> int:
    store = _store(args)
    try:
        cwd = _cwd(args)
        proj = store.ensure_project(cwd)
        text = " ".join(args.text).strip()
        if not text:
            print(bad("错误：正文为空"), file=sys.stderr)
            return 2
        source_agent, source_session = resolve_source(
            agent=args.agent,
            session=getattr(args, "session", None),
            cwd=cwd,
            home=getattr(args, "home", None),
            fallback="cli",
        )
        res = store.write_fact(
            content=text,
            project_id=None if args.scope == "global" else proj["project_id"],
            scope=args.scope,
            kind=args.kind,
            evidence=args.evidence or "",
            confidence=args.confidence,
            source_agent=source_agent,
            source_session=source_session,
            ttl_days=args.ttl,
            supersedes_id=args.replace,
        )
        compiled = compile_project(store, proj, force_agents_sync=True, sync_agents=True)
        status = res.get("status")
        if status == "merged":
            print(ok("✓ 已合并") + f" 进相近记忆 {accent('#' + res['short_id'])}"
                  + dim(f" (jaccard={res.get('similarity')})"))
        elif status == "superseded":
            print(ok("✓ 已取代") + f" {accent('#' + res.get('superseded','')[:6])}"
                  f" → {accent('#' + res['short_id'])}")
        else:
            print(ok("✓ 已写入") + f" {accent('#' + res['short_id'])}")
        src = source_agent + (f"/{source_session[:8]}" if source_session else "")
        print(_kv("来源", src))
        print(_kv("索引", f"{compiled['est_tokens']}/450 tokens · {compiled['facts']} 条 active"))
        return 0
    except KeyError as exc:
        print(bad("错误：" + str(exc)), file=sys.stderr)
        return 2
    finally:
        store.close()


def _recompile_after_fact(store: Store, fact: Optional[Dict[str, Any]]) -> None:
    if not fact:
        return
    pid = fact.get("project_id")
    if pid:
        proj = store.get_project(pid)
        if proj and Path(proj.get("root") or "").is_dir():
            compile_project(store, proj, force_agents_sync=True)
        return
    # global scope: recompile all valid existing projects
    from .backfill import is_noise_project_path
    for proj in store.list_projects():
        root = proj.get("root") or ""
        if not root or is_noise_project_path(root) or not Path(root).is_dir():
            continue
        try:
            compile_project(store, proj, force_agents_sync=True)
        except Exception:
            continue


def cmd_forget(args) -> int:
    store = _store(args)
    try:
        fact = store.get_fact(args.fact_id)
        res = store.forget_fact(args.fact_id, args.reason or "")
        _recompile_after_fact(store, fact)
        print(ok("✓ 已废弃") + f" {accent('#' + res['short_id'])}"
              + (dim(f"  原因：{args.reason}") if args.reason else ""))
        print(dim(f"  恢复： {PROG} restore {res['short_id']}"))
        return 0
    except KeyError as exc:
        print(bad("错误：" + str(exc)), file=sys.stderr)
        return 2
    finally:
        store.close()


def _probe_daemon(port: Optional[int] = None) -> Optional[Dict[str, Any]]:
    import urllib.request
    if port is None:
        port = _daemon_probe_port()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=0.4) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None
    return None


def _daemon_probe_port() -> int:
    """Port probed by ``smem status``; overridable for isolated test runs.

    ``SHADOW_MEMORY_DAEMON_PORT`` lets a sandbox point the probe at a closed
    port so the real ``127.0.0.1:17820`` daemon is never contacted.
    """
    raw = os.environ.get("SHADOW_MEMORY_DAEMON_PORT")
    if raw:
        try:
            return int(raw)
        except ValueError:
            pass
    return 17820


def cmd_status(args) -> int:
    store = _store(args)
    try:
        counts = store.counts()
        projects = store.list_projects()
        probe_port = _daemon_probe_port()
        live = _probe_daemon(probe_port)
        print(bold(f"MapleMem (shadow-memory) {__version__}"))
        print(_kv("守护服务", ok(f"运行中 · http://127.0.0.1:{probe_port}/") if live else warn("未运行（可用 smem start 启动）")))
        print(_kv("数据库", str(store.path)))
        print(_kv("数据目录", str(Path(store.path).parent)))
        print(_kv("FTS5", "可用" if getattr(store, "fts_enabled", False) else dim("不可用（降级 LIKE）")))
        print()
        print(bold("规模"))
        print(_kv("项目", counts["projects"]))
        print(_kv("活跃记忆", f"{counts['facts_active']} / {counts['facts_total']}"))
        print(_kv("会话档案", counts["sessions"]))
        print()
        print(bold("项目"))
        if not projects:
            print(dim("  （暂无项目，先 CD 到项目目录跑 smem sync）"))
        for p in projects:
            print(
                _kv(
                    p.get("name") or "?",
                    f"{p['fact_count']} 记忆 · {p['session_count']} 会话 · {dim(p['root'])}",
                )
            )
        print()
        print(bold("Agent 接入"))
        for a in inspect_agents(store, args.home):
            state = ok("已接入") if a["configured"] else (warn("未接入") if a["installed"] else dim("未安装"))
            print(_kv(a["label"], f"{state}  {dim(str(a['sessions_count']) + ' 会话')}"))
        if args.json:
            print()
            print(json.dumps({"counts": counts, "projects": projects}, ensure_ascii=False, indent=2))
        return 0
    finally:
        store.close()


def cmd_web(args) -> int:
    from .api import serve_forever

    store = _store(args)
    daemon = None
    if not args.no_daemon:
        daemon = Daemon(store, home=args.home).start()
    url = f"http://127.0.0.1:{args.port}/"
    print(bold(f"MapleMem (shadow-memory) {__version__}"))
    print(_kv("查看页", accent(url)))
    print(_kv("数据库", str(store.path)))
    print(_kv("守护线程", ok("运行中") if daemon else dim("已禁用")))
    print(dim("  Ctrl+C 退出"))
    if args.open:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        serve_forever(store, "127.0.0.1", args.port, home=args.home, daemon=daemon)
    except KeyboardInterrupt:
        print(dim("\n已停止"))
    finally:
        if daemon:
            daemon.stop()
        store.close()
    return 0


def cmd_start(args) -> int:
    return cmd_web(args)


def _pct_cell(value: Any) -> str:
    if value is None:
        return "—"
    v = float(value)
    return "—" if v < 0 else f"{v:.1f}%"


def _delta_cell(value: Any, *, pct: bool = True) -> str:
    if value is None:
        return "—"
    v = float(value)
    unit = "pp" if pct else ""
    return f"{'+' if v > 0 else ''}{v:g}{unit}"


def _print_observe_report(report: Dict[str, Any]) -> None:
    b = report.get("baseline") or {}
    a = report.get("active") or {}
    d = report.get("delta") or {}
    print(bold("7 天观测对比"))
    print(_kv("分界线", report.get("baseline_cutoff_iso") or dim("未设置")))
    print(_kv("窗口", f"配置前后各 {report.get('window_days')} 天"))
    excluded = report.get("excluded") or {}
    print(
        _kv(
            "已排除",
            f"{excluded.get('sessions', 0)} 个会话"
            f"（其中触发读 {excluded.get('triggered_read', 0)} / "
            f"写 {excluded.get('triggered_write', 0)}）",
        )
        + (dim("  · 当前含排除项") if report.get("include_excluded") else "")
    )
    if report.get("carry_over"):
        print(
            _kv(
                "carry-over",
                f"{report.get('carry_over')} 个会话（会话数计基线、触发计实测）",
            )
        )
    print()
    print(
        f"  {dim('指标'.ljust(14))} {dim('配置前基线'.rjust(12))} "
        f"{dim('配置后实测'.rjust(12))} {dim('变化'.rjust(10))}"
    )
    rows = [
        ("会话数", "sessions", False),
        ("触发读记忆率", "trigger_read_rate", True),
        ("触发写记忆率", "trigger_write_rate", True),
        ("引用率", "cited_rate", True),
        ("无纠偏率", "no_correction_rate", True),
        ("平均缓存命中率", "avg_cache_hit_rate", True),
    ]
    for label, key, pct in rows:
        left = (
            _pct_cell(b.get(key))
            if pct
            else str(int(b.get(key) or 0))
        )
        right = (
            _pct_cell(a.get(key))
            if pct
            else str(int(a.get(key) or 0))
        )
        delta = _delta_cell(d.get(key), pct=pct)
        print(f"  {label.ljust(14)} {left.rjust(12)} {right.rjust(12)} {delta.rjust(10)}")
    audit_line = (
        f"{_pct_cell(a.get('audited_precision'))} "
        f"({a.get('audited_count', 0)} 条已复核, correct={a.get('audited_correct', 0)}, "
        f"wrong={a.get('audited_wrong', 0)})"
    )
    print(f"  {'人工核验准确率'.ljust(14)} {audit_line}")
    print()
    print(
        dim(
            "  口径：无纠偏率仅表示未出现纠偏用语，不代表准确；"
            "引用率只认「读取之后引用当时已存在的事实」。"
        )
    )
    pending = report.get("pending_audit") or []
    if pending:
        print()
        print(bold("待人工复核") + dim(f"  （最近 {len(pending)} 条触发会话）"))
        for p in pending[:5]:
            flags = "引用已存在事实" if p.get("cited_fact") else "未引用"
            flags += " · 有纠偏信号" if p.get("user_correction") else " · 无纠偏"
            print(
                "  "
                + accent(str(p.get("session_id"))[:8])
                + dim(f"  {p.get('agent')} · {p.get('day')} · {flags}")
            )
        if pending:
            sid = str(pending[0].get("session_id"))[:8]
            print(
                dim("  打标： ")
                + accent(f"{PROG} observe audit {sid} --label correct|wrong --note \"...\"")
            )


def cmd_observe(args) -> int:
    from . import observe as observe_mod

    action = getattr(args, "observe_action", None)
    if not action:
        print(bad("用法： smem observe start|run|audit|exclude"), file=sys.stderr)
        print(dim(f"  {PROG} observe start [--window 7]      锁定分界线并扫配置前基线"))
        print(dim(f"  {PROG} observe run [--save] [--rescan] 增量扫描并打印对比"))
        print(dim(f"  {PROG} observe run --include-excluded  含测试/开发会话的口径"))
        print(dim(f"  {PROG} observe audit <id> --label correct|wrong|na"))
        print(dim(f"  {PROG} observe exclude --session <id> | --cwd-prefix <path> | --list | --clear"))
        return 2

    store = _store(args)
    try:
        if action == "start":
            info = observe_mod.init_experiment(
                store, window_days=args.window, reset=bool(getattr(args, "reset", False))
            )
            print(bold("观测分界线"))
            print(_kv("时间", info["baseline_cutoff_iso"]))
            print(_kv("窗口", f"配置前后各 {info['window_days']} 天"))
            if not info.get("created"):
                print(dim("  （已有分界线，保持不变；如需重设加 --reset）"))
            scan = observe_mod.scan_sessions(
                store, home=args.home, window_days=info["window_days"]
            )
            print(_kv("本次扫描", f"{scan['events']['total']} 会话"
                                   f"（基线 {scan['events']['baseline']} / 实测 {scan['events']['active']}）"
                                   f" · 已排除 {scan['excluded']['sessions']}"))
            for err in scan.get("errors") or []:
                print(bad("  ! " + err))
            print()
            _print_observe_report(observe_mod.build_report(store))
            return 0

        if action == "run":
            rescan = bool(getattr(args, "rescan", False))
            include_excluded = bool(getattr(args, "include_excluded", False))
            scan = observe_mod.scan_sessions(
                store, home=args.home, window_days=args.window, rescan=rescan
            )
            report = observe_mod.build_report(
                store, include_excluded=include_excluded
            )
            saved_path = None
            project_reports: List[str] = []
            if getattr(args, "save", False):
                saved_path = observe_mod.export_report(report)
                project_reports = observe_mod.export_project_reports(store, report)
            if getattr(args, "json", False):
                payload: Dict[str, Any] = {"ok": True, "scan": scan, "report": report}
                if saved_path is not None:
                    payload["saved"] = saved_path
                    payload["project_reports"] = project_reports
                print(json.dumps(payload, ensure_ascii=False, indent=2))
                return 0
            extra = f" · 已排除 {scan['excluded']['sessions']}"
            if rescan:
                extra += f" · 重判 {scan['rescanned']} 条"
            print(bold("本次扫描") + dim(f"  {scan['events']['total']} 会话 "
                                        f"(基线 {scan['events']['baseline']} / "
                                        f"实测 {scan['events']['active']})" + extra))
            for err in scan.get("errors") or []:
                print(bad("  ! " + err))
            print()
            _print_observe_report(report)
            if saved_path is not None:
                print()
                print(ok("✓ 日报已写入 ") + accent(saved_path))
                for rel in project_reports:
                    print(ok("✓ 项目观测 ") + accent(rel))
            return 0

        if action == "exclude":
            if getattr(args, "list", False):
                rules = observe_mod.exclusion_rules(store)
                report = observe_mod.build_report(store)
                excluded = report.get("excluded") or {}
                print(bold("观测排除规则"))
                print(_kv("显式会话", ", ".join(rules["session_ids"]) or dim("（无）")))
                print(_kv("cwd 前缀", ", ".join(rules["cwd_prefixes"]) or dim("（无）")))
                print(_kv("目录关键字", ", ".join(rules["cwd_keywords"]) or dim("（无）")))
                print(_kv("系统临时目录", "启用" if rules["temp_dirs"] else "关闭"))
                print(
                    _kv(
                        "命中事件",
                        f"{excluded.get('sessions', 0)} 会话"
                        f"（触发读 {excluded.get('triggered_read', 0)} / "
                        f"写 {excluded.get('triggered_write', 0)}）",
                    )
                )
                for item in excluded.get("sample") or []:
                    print(
                        "  "
                        + accent(str(item.get("session_id"))[:8])
                        + dim(
                            f"  {item.get('agent')} · {item.get('day')} · "
                            f"{item.get('exclude_reason')}"
                        )
                    )
                return 0
            if getattr(args, "clear", False):
                res = observe_mod.clear_exclusions(store)
                print(ok("✓ 已清空显式登记") + dim(f"  （重判 {res['changed']} 条事件）"))
                return 0
            session_ids = list(getattr(args, "session", None) or [])
            prefixes = list(getattr(args, "cwd_prefix", None) or [])
            if not session_ids and not prefixes:
                print(
                    bad("用法： smem observe exclude --session <id> | --cwd-prefix <path> "
                        "| --list | --clear"),
                    file=sys.stderr,
                )
                return 2
            res = observe_mod.add_exclusions(
                store, session_ids=session_ids, cwd_prefixes=prefixes
            )
            print(ok("✓ 已登记排除") + dim(f"  （重判 {res['changed']} 条事件）"))
            print(_kv("显式会话", ", ".join(res["rules"]["session_ids"]) or dim("（无）")))
            print(_kv("cwd 前缀", ", ".join(res["rules"]["cwd_prefixes"]) or dim("（无）")))
            _print_observe_report(observe_mod.build_report(store))
            return 0

        if action == "audit":
            label = args.label
            if not label:
                label = (
                    "correct"
                    if getattr(args, "correct", False)
                    else "wrong"
                    if getattr(args, "wrong", False)
                    else "na"
                    if getattr(args, "na", False)
                    else ""
                )
            res = observe_mod.audit_event(store, args.session_id, label, args.note or "")
            print(ok("✓ 已打标") + f" {accent(res['session_id'][:8])} → {res['label']}")
            print(_kv("Agent", res["agent"]))
            print(_kv("事件键", res["event_key"]))
            if res["note"]:
                print(_kv("备注", res["note"]))
            _print_observe_report(observe_mod.build_report(store))
            return 0

        print(bad(f"未知动作：{action}"), file=sys.stderr)
        return 2
    except (KeyError, ValueError) as exc:
        print(bad("错误：" + str(exc)), file=sys.stderr)
        return 2
    finally:
        store.close()


def cmd_distill(args) -> int:
    """四层沉淀：原生收编 → 模块压缩 → 缺口蒸馏 → 编译 L0/L1/L2。"""
    from . import distill as distill_mod
    from .compiler import compile_project

    store = _store(args)
    try:
        if args.all:
            from .backfill import is_ignored_root, is_noise_project_path
            from .native_ingest import _inside, _norm_root

            all_projs = store.list_projects()
            if not all_projs:
                print(bad("错误：还没有任何项目，先 CD 到项目目录跑 smem sync"), file=sys.stderr)
                return 2
            real = [
                p for p in all_projs
                if p.get("root")
                and Path(p["root"]).is_dir()
                and not is_noise_project_path(p["root"])
                and not is_ignored_root(Path(p["root"]), store.path)
            ]
            if real:
                norms = [(p, _norm_root(p["root"])) for p in real]
                projects = [
                    p for p, nr in norms
                    if not any(qr != nr and _inside(nr, qr) for _q, qr in norms)
                ]
            else:
                # Fallback for isolated tmp_path unit tests where all roots live under %TEMP%
                projects = [p for p in all_projs if p.get("root") and Path(p["root"]).is_dir()] or all_projs
        else:
            root = os.path.abspath(getattr(args, "cwd", None) or os.getcwd())
            projects = [store.ensure_project(root)]

        pilot = Path(args.pilot_dir).expanduser() if args.pilot_dir else None
        home = getattr(args, "home", None)
        entries: List[Dict[str, Any]] = []
        for proj in projects:
            demoted = store.demote_stale_handoffs(proj["project_id"])
            stats = distill_mod.distill_project_topics(
                store,
                proj,
                home=home,
                max_topics=int(args.max_topics),
                use_llm=not bool(args.no_llm),
            )
            shadow_root = None
            if pilot is not None:
                shadow_root = (
                    pilot
                    if not args.all
                    else pilot / safe_slug(str(proj.get("name") or "project"))
                )
            compiled = compile_project(
                store,
                proj,
                force_agents_sync=True,
                shadow_root=shadow_root,
            )
            entry = dict(stats)
            entry.update(
                {
                    "demoted_handoffs": demoted,
                    "topics_active": int(compiled.get("topics_active") or 0),
                    "map_md_tokens": int(compiled.get("map_md_tokens") or 0),
                    "agents_block_tokens": int(compiled.get("agents_block_tokens") or 0),
                    "pilot_dir": str(shadow_root) if shadow_root else "",
                    "map_path": str((compiled.get("files") or {}).get("map") or ""),
                    "warnings": list(stats.get("warnings") or []),
                }
            )
            entries.append(entry)

        totals = {
            "native_cards_ingested": sum(e["native_cards_ingested"] for e in entries),
            "sessions_distilled": sum(e["sessions_distilled"] for e in entries),
            "sessions_skipped_covered": sum(e["sessions_skipped_covered"] for e in entries),
            "topics_active": sum(e["topics_active"] for e in entries),
            "map_md_tokens": sum(e["map_md_tokens"] for e in entries),
            "agents_block_tokens": max((e["agents_block_tokens"] for e in entries), default=0),
            "llm_calls": sum(e["llm_calls"] for e in entries),
            "llm_input_tokens": sum(e["llm_input_tokens"] for e in entries),
            "llm_output_tokens": sum(e["llm_output_tokens"] for e in entries),
            "projects": len(entries),
        }
        payload = {"ok": True, "totals": totals, "projects": entries}

        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0

        for e in entries:
            print(bold(f"沉淀 · {e.get('project') or e.get('project_id')}"))
            print(_kv("原生卡收编", e["native_cards_ingested"]))
            print(_kv("模块主题", f"{e['topics_active']} 个（本次压缩 {e['native_topics']}）"))
            print(
                _kv(
                    "缺口会话",
                    f"蒸馏 {e['sessions_distilled']} · "
                    f"已覆盖跳过 {e['sessions_skipped_covered']} · "
                    f"过短跳过 {e['sessions_skipped_short']}",
                )
            )
            print(_kv("过期交接降级", e["demoted_handoffs"]))
            print(
                _kv(
                    "Token 预算",
                    f"MAP.md {e['map_md_tokens']}/1500 · "
                    f"AGENTS.md 块 {e['agents_block_tokens']}/380",
                )
            )
            print(
                _kv(
                    "LLM",
                    f"{e['llm_calls']} 次调用 · 输入 {e['llm_input_tokens']} / "
                    f"输出 {e['llm_output_tokens']} tokens",
                )
            )
            if e["pilot_dir"]:
                print(_kv("隔离输出", e["pilot_dir"]))
            for w in e["warnings"][:5]:
                print(bad("  ! " + str(w)))
            print()
        print(
            ok("✓ 完成")
            + dim(
                f"  {totals['projects']} 个项目 · "
                f"{totals['native_cards_ingested']} 原生卡 · "
                f"{totals['topics_active']} 个模块"
            )
        )
        return 0
    except (KeyError, ValueError, OSError) as exc:
        print(bad("错误：" + str(exc)), file=sys.stderr)
        return 2
    finally:
        store.close()


def cmd_inspect(args) -> int:
    store = _store(args)
    try:
        proj = store.ensure_project(_cwd(args))
        if args.file:
            data = read_shadow_file(Path(proj["root"]), args.file)
            if not data["exists"]:
                print(bad(f"文件不存在：{data['path']}"), file=sys.stderr)
                return 2
            sys.stdout.write(data["content"])
            return 0
        facts = store.search_facts(project_id=proj["project_id"], status="active", limit=500)
        sessions = store.list_sessions(proj["project_id"], limit=20)
        print(bold(proj["name"]) + dim("  " + proj["root"]))
        print(_kv("记忆", len(facts)))
        print(_kv("会话", len(sessions)))
        for f in facts[:10]:
            src = " / ".join(
                x
                for x in (
                    f.get("source_agent"),
                    (f.get("source_session") or "")[:8],
                )
                if x
            )
            line = (
                f"  {accent('#' + f['fact_id'][:6])} {dim('[' + f['kind'] + ']')} "
                f"{f['content'][:90]}"
            )
            if src:
                line += dim(f"  · 来源 {src}")
            print(line)
        return 0
    finally:
        store.close()


def _on_off(value: str) -> bool:
    return str(value or "").strip().lower() in ("on", "1", "true", "yes")


def cmd_settings(args) -> int:
    store = _store(args)
    try:
        changes: Dict[str, Any] = {}
        if getattr(args, "learn", None) is not None:
            changes["learn_from_sessions"] = _on_off(args.learn)
        if getattr(args, "approval_mode", None) is not None:
            changes["learn_approval_mode"] = args.approval_mode
        if getattr(args, "idle_minutes", None) is not None:
            changes["learn_idle_minutes"] = int(args.idle_minutes)
        if getattr(args, "consolidate", None) is not None:
            changes["nightly_consolidate"] = _on_off(args.consolidate)
        if getattr(args, "hour", None) is not None:
            changes["consolidate_hour"] = int(args.hour)
        if getattr(args, "handoff_ttl", None) is not None:
            changes["consolidate_handoff_ttl_days"] = int(args.handoff_ttl)
        settings = update_settings(store, **changes) if changes else get_settings(store)
        if args.json:
            print(json.dumps({"ok": True, "settings": settings}, ensure_ascii=False, indent=2))
            return 0
        print(bold("记忆自动化设置"))
        print(_kv("从对话中学习", "开启" if settings["learn_from_sessions"] else "关闭"))
        print(_kv("审批模式", settings["learn_approval_mode"]))
        print(_kv("静默阈值", f"{settings['learn_idle_minutes']} 分钟"))
        print(_kv("每晚整理", "开启" if settings["nightly_consolidate"] else "关闭"))
        print(_kv("整理窗口", f"{settings['consolidate_hour']}:00 起 3 小时"))
        print(_kv("交接单 TTL", f"{settings['consolidate_handoff_ttl_days']} 天"))
        print(_kv("每日 Token 预算", settings["consolidate_daily_token_budget"]))
        return 0
    finally:
        store.close()


def cmd_pin(args) -> int:
    store = _store(args)
    try:
        fact = store.set_fact_pinned(args.fact_id, pinned=not args.unpin)
        _recompile_after_fact(store, fact)
        state = "取消置顶" if args.unpin else "已置顶保护"
        if args.json:
            print(json.dumps({"ok": True, "fact": fact, "pinned": not args.unpin}, ensure_ascii=False, indent=2))
        else:
            print(ok(f"✓ {state}") + f" {accent('#' + fact['fact_id'][:6])}")
        return 0
    except KeyError as exc:
        print(bad("错误：" + str(exc)), file=sys.stderr)
        return 2
    finally:
        store.close()


def cmd_review(args) -> int:
    store = _store(args)
    try:
        pid: Optional[str] = None
        if getattr(args, "cwd", None):
            pid = store.ensure_project(os.path.abspath(args.cwd))["project_id"]
        learn_result = None
        if args.learn_now:
            learn_result = run_learn_pass(
                store,
                project_id=pid,
                home=args.home,
                use_llm=False if args.no_llm else None,
            )
        if args.approve:
            result = store.approve_pending_fact(args.approve)
            fact = store.get_fact(args.approve)
            _recompile_after_fact(store, fact)
            payload: Dict[str, Any] = {"ok": True, "action": "approve", **result}
        elif args.reject:
            result = store.reject_pending_fact(args.reject)
            payload = {"ok": True, "action": "reject", **result}
        elif args.approve_all:
            pending = store.list_pending_facts(pid)
            results = [store.approve_pending_fact(f["fact_id"]) for f in pending]
            for f in pending:
                _recompile_after_fact(store, store.get_fact(f["fact_id"]))
            payload = {"ok": True, "action": "approve_all", "count": len(results), "results": results}
        else:
            pending = store.list_pending_facts(pid)
            payload = {"ok": True, "count": len(pending), "pending": pending}
        if learn_result is not None:
            payload["learn"] = learn_result
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            if payload.get("action") == "approve":
                print(ok("✓ 已确认生效") + f" {accent('#' + payload['short_id'])}")
            elif payload.get("action") == "reject":
                print(ok("✓ 已忽略") + f" {accent('#' + payload['short_id'])}")
            elif payload.get("action") == "approve_all":
                print(ok("✓ 已全部确认") + f" {payload['count']} 条")
            else:
                print(bold("待确认记忆") + dim(f"  {payload['count']} 条"))
                for f in payload["pending"]:
                    print(
                        f"  {accent('#' + f['fact_id'][:6])} {dim('[' + str(f.get('kind')) + ']')} "
                        f"{str(f.get('content') or '')[:110]}"
                    )
            if learn_result is not None:
                print(_kv("本轮提取", f"{learn_result.get('facts_written', 0)} 条候选"))
        return 0
    except (KeyError, ValueError) as exc:
        print(bad("错误：" + str(exc)), file=sys.stderr)
        return 2
    finally:
        store.close()


def cmd_consolidate(args) -> int:
    store = _store(args)
    try:
        if args.undo is not None:
            result = undo_consolidation(store, args.undo or None)
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                print(
                    ok("✓ 已撤销上次整理")
                    + dim(f"  run={result['run_id']} · 还原 {result['items_restored']} 项")
                )
            return 0
        pid: Optional[str] = None
        if not args.all:
            root = os.path.abspath(getattr(args, "cwd", None) or os.getcwd())
            pid = store.ensure_project(root)["project_id"]
        report = run_consolidation(
            store,
            project_id=pid,
            dry_run=bool(args.dry_run),
            use_llm=False if args.no_llm else None,
            home=args.home,
        )
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            prefix = "预览" if args.dry_run else "整理完成"
            print(bold(prefix) + dim(f"  run={report.get('run_id') or '—'}"))
            print(_kv("近似合并", report["facts_merged"]))
            print(_kv("归档条目", report["items_archived"]))
            print(_kv("模块压缩", report["topics_compacted"]))
            print(_kv("肥卡脱水", report["cards_slimmed"]))
            if args.dry_run and report.get("preview_actions"):
                print(dim("  预览变更："))
                for item in report["preview_actions"][:20]:
                    print(
                        dim(
                            f"  · {item.get('action')} · {item.get('item') or item.get('item_type')}"
                        )
                    )
        return 0
    except (KeyError, ValueError) as exc:
        print(bad("错误：" + str(exc)), file=sys.stderr)
        return 2
    finally:
        store.close()


# --- parser ------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    # SUPPRESS so a subcommand-level value never clobbers a global one
    common.add_argument(
        "--db", default=argparse.SUPPRESS,
        help="SQLite 数据库路径（默认 ~/.shadow-memory/memory.sqlite）",
    )
    common.add_argument(
        "--home", type=Path, default=argparse.SUPPRESS,
        help="Agent 配置根目录（默认用户主目录；测试用）",
    )

    p = argparse.ArgumentParser(
        prog=PROG,
        description="MapleMem (shadow-memory) · 零依赖跨 Agent / 跨 Session 影子记忆服务",
        epilog=f"示例： {PROG} init --yes && {PROG} sync --all && {PROG} start --open",
    )
    p.add_argument("--version", action="version", version=f"{PROG} {__version__}")
    # global copies: `smem --db X status` and `smem status --db X` both work
    p.add_argument(
        "--db", default=None,
        help="SQLite 数据库路径（默认 ~/.shadow-memory/memory.sqlite）",
    )
    p.add_argument(
        "--home", type=Path, default=None,
        help="Agent 配置根目录（默认用户主目录；测试用）",
    )
    sub = p.add_subparsers(dest="command", metavar="<command>")

    sp = sub.add_parser("init", parents=[common], help="接入本机 Agent（默认 dry-run）")
    sp.add_argument("--yes", "-y", action="store_true", help="实际写入（否则只预览）")
    sp.add_argument("--create-missing", action="store_true", help="为未安装的 Agent 创建配置目录")
    sp.add_argument("--agent", action="append", help="只处理指定 Agent（可重复）")
    sp.set_defaults(func=cmd_init)

    sp = sub.add_parser("uninstall", parents=[common], help="移除受控块（默认 dry-run）")
    sp.add_argument("--yes", "-y", action="store_true", help="实际移除（否则只预览）")
    sp.add_argument("--clean-projects", action="store_true", help="同时清理所有纳管项目根目录 AGENTS.md 的受控块")
    sp.add_argument("--agent", action="append", help="只处理指定 Agent（可重复）")
    sp.set_defaults(func=cmd_uninstall)

    sp = sub.add_parser("sync", parents=[common], help="采集会话 + 消费 inbox + 重编译")
    sp.add_argument("--cwd", default=None, help="项目根目录（默认当前目录）")
    sp.add_argument("--all", action="store_true", help="所有已知项目")
    sp.add_argument("--inject-agents-md", action="store_true", help="强制同步 AGENTS.md（忽略活跃窗口推迟）")
    sp.add_argument("--json", action="store_true", help="JSON 输出")
    sp.set_defaults(func=cmd_sync)

    sp = sub.add_parser("start", parents=[common], help="常驻：守护同步 + HTTP 查看页")
    sp.add_argument("--port", type=int, default=17820)
    sp.add_argument("--open", action="store_true", help="自动打开浏览器")
    sp.add_argument("--no-daemon", action="store_true", help="不启动后台同步线程")
    sp.set_defaults(func=cmd_start)

    sp = sub.add_parser("web", parents=[common], help="启动查看页并打开浏览器")
    sp.add_argument("--port", type=int, default=17820)
    sp.add_argument("--open", action="store_true", default=True)
    sp.add_argument("--no-daemon", action="store_true")
    sp.set_defaults(func=cmd_web)

    sp = sub.add_parser("write", parents=[common], help="写一条记忆")
    sp.add_argument("text", nargs="+", help="记忆正文")
    sp.add_argument("-k", "--kind", default="fact", help="类型：decision/constraint/preference/handoff/fact")
    sp.add_argument("--cwd", default=None, help="项目根目录（默认当前目录）")
    sp.add_argument("--scope", default="project", choices=["project", "global"])
    sp.add_argument("--replace", default=None, help="取代旧记忆（完整 ID 或 #短ID）")
    sp.add_argument("--evidence", default=None, help="依据")
    sp.add_argument("--confidence", type=float, default=0.8)
    sp.add_argument("--ttl", type=int, default=None, help="过期天数")
    sp.add_argument(
        "--agent", default=None,
        help="来源 Agent 名（默认按 SMEM_AGENT → 最近会话 → cli 解析）",
    )
    sp.add_argument(
        "--session", default=None,
        help="来源会话 ID（默认按 SMEM_SESSION → 最近会话解析）",
    )
    sp.set_defaults(func=cmd_write)

    sp = sub.add_parser("forget", parents=[common], help="废弃一条记忆")
    sp.add_argument("fact_id")
    sp.add_argument("--reason", default=None)
    sp.set_defaults(func=cmd_forget)

    sp = sub.add_parser("restore", parents=[common], help="恢复一条被废弃的记忆")
    sp.add_argument("fact_id")
    sp.set_defaults(func=_cmd_restore)

    sp = sub.add_parser("status", parents=[common], help="查看服务状态与规模")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("search", parents=[common], help="搜索记忆（支持中英文、全局与已废弃记录）")
    sp.add_argument("query", nargs="*", help="搜索关键词")
    sp.add_argument("--cwd", default=None, help="限定项目目录（默认全部）")
    sp.add_argument("--scope", default="all", choices=["all", "project", "global"])
    sp.add_argument("-k", "--kind", default=None, help="按类型筛选")
    sp.add_argument("--status", default="active", choices=["active", "forgotten", "superseded", "expired", "all"])
    sp.add_argument("--limit", type=int, default=30)
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_search)

    sp = sub.add_parser("list", parents=[common], help="列出记忆（含查已废弃短 ID 便于 restore）")
    sp.add_argument("--cwd", default=None, help="限定项目目录（默认全部）")
    sp.add_argument("--scope", default="all", choices=["all", "project", "global"])
    sp.add_argument("-k", "--kind", default=None, help="按类型筛选")
    sp.add_argument("--status", default="active", choices=["active", "forgotten", "superseded", "expired", "all"])
    sp.add_argument("--limit", type=int, default=30)
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_list)

    sp = sub.add_parser("ignore", parents=[common], help="管理不写入 AGENTS.md 受控块的项目忽略表")
    sp.add_argument("path", nargs="?", default=None, help="要忽略或移除的项目目录路径")
    sp.add_argument("--remove", action="store_true", help="从忽略表中移除该目录")
    sp.add_argument("--list", action="store_true", help="列出当前已忽略目录")
    sp.set_defaults(func=cmd_ignore)

    sp = sub.add_parser("inspect", parents=[common], help="查看当前项目编译结果")
    sp.add_argument("--cwd", default=None)
    sp.add_argument("--file", default=None, help="直接打印某个影子文件")
    sp.set_defaults(func=cmd_inspect)

    sp = sub.add_parser("observe", parents=[common], help="7 天触发率 / 准确率观测")
    sp.set_defaults(func=cmd_observe)
    osp = sp.add_subparsers(dest="observe_action", metavar="<start|run|audit|exclude>")

    o = osp.add_parser("start", parents=[common], help="锁定配置分界线并扫描配置前基线")
    o.add_argument("--window", type=int, default=7, help="窗口天数（默认 7）")
    o.add_argument("--reset", action="store_true", help="重设已有分界线（会丢弃旧基线）")
    o.set_defaults(func=cmd_observe)

    o = osp.add_parser("run", parents=[common], help="增量扫描并打印配置前后对比")
    o.add_argument("--window", type=int, default=None, help="临时覆盖窗口天数")
    o.add_argument("--save", action="store_true", help="落盘 Markdown 日报（reports/ 与项目 .agents/OBSERVE.md）")
    o.add_argument(
        "--include-excluded", action="store_true",
        help="报表含测试/开发会话（默认排除）",
    )
    o.add_argument(
        "--rescan", action="store_true",
        help="按最新规则重判所有已有事件（幂等，不覆盖人工打标）",
    )
    o.add_argument("--json", action="store_true", help="JSON 输出（scan + report）")
    o.set_defaults(func=cmd_observe)

    o = osp.add_parser("exclude", parents=[common], help="登记/查看观测排除项（只打标不删数据）")
    o.add_argument("--session", action="append", help="排除指定会话（可重复）")
    o.add_argument("--cwd-prefix", action="append", help="排除 cwd 前缀（可重复）")
    o.add_argument("--list", action="store_true", help="查看当前规则与命中数")
    o.add_argument("--clear", action="store_true", help="清空显式登记的会话/前缀")
    o.set_defaults(func=cmd_observe)

    o = osp.add_parser("audit", parents=[common], help="人工抽样打标（correct / wrong / na）")
    o.add_argument("session_id", help="完整 session_id、agent:session 或前 8 位前缀")
    o.add_argument("--label", choices=["correct", "wrong", "na"], default=None)
    o.add_argument("--correct", action="store_true", help="等价于 --label correct")
    o.add_argument("--wrong", action="store_true", help="等价于 --label wrong")
    o.add_argument("--na", action="store_true", help="等价于 --label na")
    o.add_argument("--note", default=None, help="复核备注")
    o.set_defaults(func=cmd_observe)

    sp = sub.add_parser("backfill", parents=[common], help="确定性历史记忆入库与目录卫生（零 LLM）")
    sp.add_argument("--project-map", action="store_true", help="生成 ≤200 token 全局项目地图写入 global 层")
    sp.add_argument("--positions", action="store_true", help="从历史会话提取每项目高频入口文件（只提路径）")
    sp.add_argument("--repair", action="store_true", help="回填 project_id=NULL 孤儿会话并清理临时噪音项目")
    sp.add_argument("--clean-conflicts", action="store_true", help="清理各项目 .agents/ 下的 *.remote-* 同步盘冲突副本")
    sp.add_argument("--full-history", action="store_true", help="突破默认 400 条采集上限，全量回填本机全部历史会话")
    sp.add_argument("--all", action="store_true", help="按序执行 repair + clean-conflicts + project-map + positions")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_backfill)

    sp = sub.add_parser("archive", parents=[common], help="历史会话全量按月归档落盘")
    sp.add_argument("--sessions", action="store_true", default=True, help="归档全部有效项目的会话到 .agents/sessions/archive/")
    sp.add_argument("--inject-agents-md", action="store_true", help="同时将紧凑索引内联更新到各项目 AGENTS.md")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_archive)

    sp = sub.add_parser(
        "distill", parents=[common],
        help="四层沉淀：原生卡收编 + 模块压缩 + 缺口会话蒸馏",
    )
    sp.add_argument("--cwd", default=None, help="项目根目录（默认当前目录）")
    sp.add_argument("--all", action="store_true", help="对所有已知项目执行")
    sp.add_argument("--pilot-dir", default=None, help="隔离输出目录（不写真实项目）")
    sp.add_argument("--no-llm", action="store_true", help="离线确定性回退（不发起网络请求）")
    sp.add_argument("--max-topics", type=int, default=10, help="模块数上限（默认 10）")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_distill)

    sp = sub.add_parser("settings", parents=[common], help="查看/修改记忆自动化设置（开关②③）")
    sp.add_argument("--learn", choices=["on", "off"], default=None, help="从对话中学习开关")
    sp.add_argument("--approval-mode", choices=["review", "auto"], default=None, help="审批模式")
    sp.add_argument("--idle-minutes", type=int, default=None, help="会话静默阈值（分钟）")
    sp.add_argument("--consolidate", choices=["on", "off"], default=None, help="每晚整理开关")
    sp.add_argument("--hour", type=int, choices=range(0, 24), default=None, help="整理窗口起始小时")
    sp.add_argument("--handoff-ttl", type=int, default=None, help="交接单 TTL（天）")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_settings)

    sp = sub.add_parser("pin", parents=[common], help="置顶/取消置顶一条记忆（保护锁）")
    sp.add_argument("fact_id")
    sp.add_argument("--unpin", action="store_true", help="取消置顶")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_pin)

    sp = sub.add_parser("review", parents=[common], help="查看待确认候选并审批")
    sp.add_argument("--cwd", default=None, help="限定项目目录")
    sp.add_argument("--learn-now", action="store_true", help="先跑一次对话提取")
    sp.add_argument("--approve", default=None, help="确认生效指定 pending id")
    sp.add_argument("--reject", default=None, help="忽略指定 pending id")
    sp.add_argument("--approve-all", action="store_true", help="全部确认生效")
    sp.add_argument("--no-llm", action="store_true", help="离线确定性提取")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_review)

    sp = sub.add_parser("consolidate", parents=[common], help="闲时整理：去重/归档/压缩/撤销")
    sp.add_argument("--cwd", default=None, help="项目根目录（默认当前目录）")
    sp.add_argument("--all", action="store_true", help="所有已知项目")
    sp.add_argument("--dry-run", action="store_true", help="只预览不改库不改盘")
    sp.add_argument("--undo", nargs="?", const="", default=None, help="撤销上次整理（可指定 run_id）")
    sp.add_argument("--no-llm", action="store_true", help="不使用 LLM（确定性脱水）")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_consolidate)

    return p


def cmd_backfill(args) -> int:
    from . import backfill as bf
    from .collectors import collect_all

    store = _store(args)
    try:
        do_all = bool(args.all) or not (
            args.project_map or args.positions or args.repair or args.clean_conflicts or args.full_history
        )
        out: Dict[str, Any] = {}
        if args.full_history:
            home = Path(args.home) if getattr(args, "home", None) else None
            out["collect_full"] = collect_all(store, home=home, limit=100_000)
        if do_all or args.repair:
            out["repair"] = bf.repair_orphan_digests(store, prune_noise_projects=True)
        if do_all or args.clean_conflicts:
            roots = [p["root"] for p in store.list_projects() if p.get("root")]
            out["clean_conflicts"] = bf.clean_sync_conflicts(roots)
        if do_all or args.project_map:
            out["project_map"] = bf.backfill_project_map(store)
        if do_all or args.positions:
            out["positions"] = bf.backfill_positions(store)
        if args.json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            for k, v in out.items():
                print(bold(k), json.dumps(v, ensure_ascii=False))
        return 0
    finally:
        store.close()


def cmd_archive(args) -> int:
    from . import backfill as bf

    store = _store(args)
    try:
        inject = bool(getattr(args, "inject_agents_md", False))
        res = bf.archive_all_sessions(
            store, sync_agents=inject, force_agents_sync=inject
        )
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(
                ok("✓ 归档完成")
                + f" {res['projects_compiled']} 个项目 · {res['archived_sessions']} 条历史会话（跳过 {res['skipped']} 个无效/临时目录）"
            )
        return 0
    finally:
        store.close()


def _print_facts_table(facts: List[Dict[str, Any]], as_json: bool = False) -> None:
    if as_json:
        print(json.dumps({"count": len(facts), "facts": facts}, ensure_ascii=False, indent=2))
        return
    if not facts:
        print(dim("（没有匹配的记忆）"))
        return
    for f in facts:
        sc = "全局" if f.get("scope") == "global" else "项目"
        st = f.get("status") or "active"
        st_txt = "" if st == "active" else f" ({st})"
        src = f.get("source_agent") or "—"
        print(
            f"  {accent('#' + f['fact_id'][:6])} {dim('[' + sc + '/' + str(f.get('kind')) + st_txt + ']')} "
            f"{str(f.get('content') or '')[:120]}  {dim('· ' + src)}"
        )


def _query_facts_cli(args, query: Optional[str]) -> int:
    store = _store(args)
    try:
        pid = None
        if getattr(args, "cwd", None):
            proj = store.find_project_by_root(os.path.abspath(args.cwd))
            pid = proj["project_id"] if proj else "__none__"
        scope = None if args.scope == "all" else args.scope
        status = None if args.status == "all" else args.status
        facts = store.search_facts(
            q=query or None,
            project_id=pid if pid != "__none__" else None,
            scope=scope,
            kind=args.kind or None,
            status=status,
            limit=args.limit,
            include_expired=(args.status in ("expired", "all")),
        )
        if pid == "__none__":
            facts = []
        _print_facts_table(facts, as_json=bool(args.json))
        return 0
    finally:
        store.close()


def cmd_search(args) -> int:
    q = " ".join(args.query or []).strip()
    return _query_facts_cli(args, q)


def cmd_list(args) -> int:
    return _query_facts_cli(args, None)


def cmd_ignore(args) -> int:
    from .backfill import load_ignored_roots, save_ignored_roots, _norm
    store = _store(args)
    try:
        roots = load_ignored_roots(store.path)
        if args.list or not args.path:
            print(bold("已忽略 AGENTS.md 写入的项目"))
            if not roots:
                print(dim("  （无）"))
            for r in roots:
                print("  " + r)
            return 0
        target = os.path.abspath(args.path)
        if args.remove:
            nt = _norm(target)
            updated = [r for r in roots if _norm(r) != nt]
            save_ignored_roots(store.path, updated)
            print(ok("✓ 已移出忽略表") + f"  {target}")
        else:
            roots.append(target)
            save_ignored_roots(store.path, roots)
            print(ok("✓ 已加入忽略表（不再自动改写其 AGENTS.md）") + f"  {target}")
        return 0
    finally:
        store.close()


def _cmd_restore(args) -> int:
    store = _store(args)
    try:
        res = store.restore_fact(args.fact_id)
        fact = store.get_fact(res["fact_id"])
        _recompile_after_fact(store, fact)
        print(ok("✓ 已恢复") + f" {accent('#' + res['short_id'])} (status={res['status']})")
        return 0
    except KeyError as exc:
        print(bad("错误：" + str(exc)), file=sys.stderr)
        return 2
    finally:
        store.close()


def main(argv: Optional[List[str]] = None) -> int:
    harden_console_streams()
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return 1
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        print(dim("\n已中断"))
        return 130


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())