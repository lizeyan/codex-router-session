"""Codex Session Router 命令行入口（daemon / sync-once / status / schedules / mcp）。"""

from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
import time
from pathlib import Path
from typing import Any, Optional, Sequence

from codex_router.app_server import AppServerClient
from codex_router.config import RouterConfig, default_db_path, default_sock_path
from codex_router.daemon import RouterDaemon
from codex_router.extractor import format_duration, short_cwd
from codex_router.mcp_server import RouterMcpServer
from codex_router.pusher import ProactivePusher
from codex_router.router_session import RouterSessionManager
from codex_router.scheduler import describe_schedule, format_local_time
from codex_router.store import RouterStore


def _add_shared_args(target_parser: argparse.ArgumentParser, *, suppress_defaults: bool) -> None:
    """为根命令和子命令同时注册 --db / --sock / --thread-host-id / --verbose，兼容两种常见参数顺序。"""
    default_db: Any = argparse.SUPPRESS if suppress_defaults else default_db_path()
    default_sock: Any = argparse.SUPPRESS if suppress_defaults else default_sock_path()
    default_thread_host_id: Any = argparse.SUPPRESS if suppress_defaults else None
    default_verbose: Any = argparse.SUPPRESS if suppress_defaults else False
    target_parser.add_argument(
        "--db",
        type=Path,
        default=default_db,
        help="SQLite WAL 状态库路径（默认 ~/.codex/router/state.sqlite）",
    )
    target_parser.add_argument(
        "--sock",
        type=str,
        default=default_sock,
        help="本地共享 codex app-server 控制 socket 路径",
    )
    target_parser.add_argument(
        "--thread-host-id",
        type=str,
        default=default_thread_host_id,
        help="拼接 codex://threads 深链的客户端 hostId（本机桌面端留空；Remote SSH 如 remote-ssh-discovered:devbox；传空串可清除持久化值）",
    )
    target_parser.add_argument(
        "--verbose",
        action="store_true",
        default=default_verbose,
        help="输出调试日志到 stderr（绝不污染 MCP stdout）",
    )


def build_parser() -> argparse.ArgumentParser:
    """构造 CLI 子命令与公共参数解析器。"""
    parser = argparse.ArgumentParser(
        prog="codex-router",
        description="Codex Session Router：本地状态维护 Daemon、只读同步、状态看板与 stdio MCP 服务",
    )
    _add_shared_args(parser, suppress_defaults=False)

    subparsers = parser.add_subparsers(dest="command", required=True)

    daemon_cmd = subparsers.add_parser("daemon", help="启动本地常驻状态维护服务")
    _add_shared_args(daemon_cmd, suppress_defaults=True)
    daemon_cmd.add_argument(
        "--interval",
        type=float,
        default=15.0,
        help="兜底只读对账周期（秒），默认 15s",
    )
    daemon_cmd.add_argument(
        "--no-summarize",
        action="store_true",
        help="仅维护 Layer 1 事实态与异常记录，跳过 Layer 2 轻量摘要",
    )
    daemon_cmd.add_argument(
        "--no-push",
        action="store_true",
        help="禁用空闲 turn/start 主动推送（事件仍记录在 SQLite 供手动查询）",
    )
    daemon_cmd.add_argument(
        "--no-auto-recovery",
        action="store_true",
        help="禁用可恢复报错的自动继续/压缩修复（遇报错直接记录并推送 P0）",
    )
    daemon_cmd.add_argument(
        "--no-scheduler",
        action="store_true",
        help="禁用后台定时/延迟任务调度引擎（任务仍持久化在 SQLite 中）",
    )
    daemon_cmd.add_argument(
        "--push-milestones",
        action="store_true",
        help="按需恢复 30s 无条件完成里程碑推送（v1.6 起默认关闭，由未读滞留/已读未续提醒替代）",
    )
    daemon_cmd.add_argument(
        "--no-followup-reminders",
        action="store_true",
        help="禁用完成后未读滞留与已读未续主动跟进提醒",
    )
    daemon_cmd.add_argument(
        "--no-quiet-hours",
        action="store_true",
        help="关闭滞留提醒的夜间静默窗口（默认本机 23:00–09:00 推迟滞留提醒）",
    )
    daemon_cmd.add_argument(
        "--no-cards",
        action="store_true",
        help="禁用 Codex Desktop 原生交互式通知与派发确认卡片（全部回退纯文本与 request_user_input）",
    )
    daemon_cmd.add_argument(
        "--no-keepalive",
        action="store_true",
        help="禁用桌面端离线/休眠保活（不再对活跃会话挂载 codex_app.* 超时兜底放行）",
    )
    daemon_cmd.add_argument(
        "--exclude-prefix",
        action="append",
        default=[],
        help="额外排除监控的 thread_id 前缀（可多次传入）",
    )

    sync_cmd = subparsers.add_parser(
        "sync-once", help="执行一次严格只读状态对账后立即退出"
    )
    _add_shared_args(sync_cmd, suppress_defaults=True)
    sync_cmd.add_argument(
        "--no-summarize",
        action="store_true",
        help="仅同步 Layer 1 事实态与异常，不触发轻量模型摘要",
    )
    sync_cmd.add_argument(
        "--push",
        action="store_true",
        help="对账完成后顺便触发一次空闲主动推送（默认关闭以保持 sync-once 严格只读）",
    )
    sync_cmd.add_argument(
        "--no-cards",
        action="store_true",
        help="配合 --push 使用时禁用交互式通知卡片，回退纯文本推送",
    )
    sync_cmd.add_argument(
        "--max-summaries",
        type=int,
        default=4,
        help="单轮最多刷新的 Layer 2 摘要条数，默认 4",
    )
    sync_cmd.add_argument(
        "--exclude-prefix",
        action="append",
        default=[],
        help="额外排除监控的 thread_id 前缀（可多次传入）",
    )
    sync_cmd.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="以纯 JSON 输出本轮同步统计",
    )

    status_cmd = subparsers.add_parser(
        "status", help="从本地 SQLite 读取并展示当前受管会话总览"
    )
    _add_shared_args(status_cmd, suppress_defaults=True)
    status_cmd.add_argument(
        "--scope",
        choices=("recent", "active"),
        default="recent",
        help="展示范围：recent（默认）或 active",
    )
    status_cmd.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="以纯 JSON 输出会话列表",
    )

    schedules_cmd = subparsers.add_parser(
        "schedules", help="查看当前持久化在本地 SQLite 中的定时与延迟任务"
    )
    _add_shared_args(schedules_cmd, suppress_defaults=True)
    schedules_cmd.add_argument(
        "--active-only",
        action="store_true",
        help="仅列出未完成的定时/延迟任务（隐藏已完成的一次性任务）",
    )
    schedules_cmd.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="以纯 JSON 输出定时任务列表",
    )

    mcp_cmd = subparsers.add_parser("mcp", help="以 stdio 模式运行 MCP 2025-11-25 服务端")
    _add_shared_args(mcp_cmd, suppress_defaults=True)

    init_cmd = subparsers.add_parser(
        "init-router",
        help="初始化、置顶或自愈本机唯一的 Codex Router 中控会话",
    )
    _add_shared_args(init_cmd, suppress_defaults=True)
    init_cmd.add_argument(
        "--force-recreate",
        action="store_true",
        help="强制新建并重新绑定 Router 会话（保留 SQLite 全部历史受管摘要）",
    )
    init_cmd.add_argument(
        "--no-pin",
        action="store_true",
        help="跳过创建/移入独立侧边栏分组（threadSection）",
    )
    init_cmd.add_argument(
        "--no-attach-mcp",
        action="store_true",
        help="不在线程级 config 中注入 codex_router MCP（改用全局 ~/.codex/config.toml 或插件）",
    )
    init_cmd.add_argument(
        "--cwd",
        type=Path,
        default=None,
        help="Router 会话工作目录（默认 ~/.codex/router）",
    )
    init_cmd.add_argument(
        "--name",
        type=str,
        default="Codex Router",
        help="Router 会话与置顶分组展示名（默认 Codex Router）",
    )
    init_cmd.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="以纯 JSON 输出初始化结果",
    )

    push_cmd = subparsers.add_parser(
        "push-once",
        help="立即尝试将待推送的 pending 事件写入空闲 Router 会话",
    )
    _add_shared_args(push_cmd, suppress_defaults=True)
    push_cmd.add_argument(
        "--no-auto-heal",
        action="store_true",
        help="若已绑定 Router 会话被删/归档，不自动重建",
    )
    push_cmd.add_argument(
        "--push-milestones",
        action="store_true",
        help="额外推送旧版 P2 里程碑完成事件（v1.6 起默认关闭）",
    )
    push_cmd.add_argument(
        "--no-milestones",
        action="store_true",
        help="跳过旧版 P2 里程碑完成通知（v1.6 起已是默认行为，保留兼容参数）",
    )
    push_cmd.add_argument(
        "--no-cards",
        action="store_true",
        help="禁用交互式通知卡片，回退纯文本推送",
    )
    push_cmd.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="以纯 JSON 输出推送结果",
    )

    cfg_cmd = subparsers.add_parser(
        "print-config",
        help="打印一键挂载本地 MCP、插件与常驻 Daemon 的完整配置指引（不修改本机文件）",
    )
    _add_shared_args(cfg_cmd, suppress_defaults=True)
    cfg_cmd.add_argument(
        "--format",
        choices=("all", "toml", "plugin", "daemon"),
        default="all",
        help="输出段落：all（默认）/ toml / plugin / daemon",
    )

    hook_cmd = subparsers.add_parser(
        "hook-event",
        help="供插件 hooks/hooks.json 异步调用的轻量生命周期事件接收入口",
    )
    _add_shared_args(hook_cmd, suppress_defaults=True)
    hook_cmd.add_argument(
        "event_name",
        type=str,
        help="Codex Hook 事件名（SessionStart / PermissionRequest / Stop / Interrupt）",
    )
    return parser


def _format_status_dashboard(sessions: list[dict[str, Any]], now_ts: float) -> str:
    """将 SQLite 受管会话渲染为紧凑可读的终端两档总览视图。"""
    if not sessions:
        return "当前无受管活跃或近期会话。可先运行 `codex-router sync-once` 同步本地状态。"

    lines: list[str] = [f"Codex Router 受管顶层会话（共 {len(sessions)} 个）："]
    for sess in sessions:
        summary = sess.get("summary") or {}
        sub_info = sess.get("subagents_summary") or {}
        alerts = sess.get("open_alerts") or []
        silent_str = format_duration(max(0.0, now_ts - float(sess["last_activity_at"])))
        flags_str = (
            f" flags={','.join(sess['active_flags'])}" if sess["active_flags"] else ""
        )
        sub_str = (
            f" subagents={sub_info.get('active_count', 0)}/{sub_info.get('tracked_count', 0)}"
            if sub_info.get("tracked_count")
            else ""
        )
        alert_str = f" alerts={len(alerts)}" if alerts else ""
        lines.append(
            f"- [{sess['status']}{flags_str}] {sess['display_title'] or sess['short_id']} "
            f"({sess['short_id']}) | {short_cwd(sess.get('cwd'))} | 静默 {silent_str}{sub_str}{alert_str}"
        )
        if summary.get("mission"):
            lines.append(f"  大方向：{summary['mission']}")
        if summary.get("progress_short"):
            lines.append(f"  进展：{summary['progress_short']}")
        if summary.get("blocker_or_risk") and summary.get("blocker_or_risk") != "无":
            lines.append(f"  风险/阻塞：{summary['blocker_or_risk']}")
        for alert_item in alerts[:2]:
            detail = (alert_item.get("payload") or {}).get("detail") or alert_item["event_type"]
            lines.append(f"  告警 [{alert_item['severity']}]：{detail}")
    return "\n".join(lines)


def _format_schedules_dashboard(schedules: list[dict[str, Any]]) -> str:
    """将 SQLite 定时/延迟任务渲染为紧凑可读的终端清单。"""
    if not schedules:
        return "当前无已配置的定时或延迟任务（默认零任务，可在 Codex Router 会话中按需创建）。"
    lines: list[str] = [f"Codex Router 定时/延迟任务（共 {len(schedules)} 条）："]
    for sched in schedules:
        only_active_tag = " | 仅活跃时触发" if sched.get("only_if_active") else ""
        next_str = format_local_time(sched.get("next_run_at")) or "-"
        last_str = format_local_time(sched.get("last_run_at")) or "-"
        status_tag = sched.get("last_status") or "-"
        lines.append(
            f"- [{sched['state']}] {sched['name']} ({sched['schedule_id']}) | "
            f"{describe_schedule(sched)}{only_active_tag}"
        )
        lines.append(
            f"  下次触发：{next_str} | 上次执行：{last_str}（{status_tag}，累计 {sched['run_count']} 次）"
        )
        if sched.get("last_error"):
            lines.append(f"  最近错误：{sched['last_error']}")
    return "\n".join(lines)


def _render_setup_guide(config: RouterConfig, section: str) -> str:
    """生成面向本机真实路径的只读挂载指引，绝不擅自改写用户的 ~/.codex 配置。"""
    py_bin = sys.executable
    src_dir = Path(__file__).resolve().parents[1]
    repo_root = src_dir.parent
    plugin_dir = repo_root / "plugin"
    blocks: list[str] = []

    if section in ("all", "toml"):
        host_id = (config.thread_link_host_id or "").strip()
        host_cli_flag = (
            f"--env CODEX_ROUTER_THREAD_HOST_ID={host_id} " if host_id else ""
        )
        host_toml_entry = (
            f', CODEX_ROUTER_THREAD_HOST_ID = "{host_id}"' if host_id else ""
        )
        blocks.append(
            "=== 1. 全局挂载 MCP（可选，二选一：codex mcp add 或追加 ~/.codex/config.toml）===\n"
            "# 方式 A：一行官方 CLI 写入全局 MCP 配置：\n"
            f"codex mcp add codex_router --env PYTHONPATH={src_dir} "
            f"--env CODEX_ROUTER_DB_PATH={config.db_path} "
            f"--env CODEX_ROUTER_APP_SERVER_SOCK={config.app_server_sock} "
            f"{host_cli_flag}"
            f"-- {py_bin} -m codex_router mcp\n\n"
            "# 方式 B：手动追加到 ~/.codex/config.toml：\n"
            "[mcp_servers.codex_router]\n"
            f'command = "{py_bin}"\n'
            'args = ["-m", "codex_router", "mcp"]\n'
            f'env = {{ PYTHONPATH = "{src_dir}", CODEX_ROUTER_DB_PATH = "{config.db_path}", CODEX_ROUTER_APP_SERVER_SOCK = "{config.app_server_sock}"{host_toml_entry} }}\n'
            "# 提示：如果直接运行 `codex-router init-router`（默认开启 --attach-mcp），\n"
            "# 会通过线程级 config 自动为 Codex Router 会话挂载上述 MCP，无需改动全局 config.toml。\n"
            "# 若通过 Remote SSH 桌面端连接本机，只需给 daemon/init-router 传 --thread-host-id remote-ssh-discovered:<host> 即可自动持久同步深链。"
        )

    if section in ("all", "plugin"):
        blocks.append(
            "=== 2. 安装入口命令与本地插件目录（含 Skill + 互斥 Stop/Interrupt Async Hooks）===\n"
            f"# (a) 可编辑安装 CLI 入口 `codex-router`：\n"
            f"pip install --no-build-isolation -e {repo_root}\n\n"
            f"# (b) 将本地插件包放入个人插件缓存目录（或注册到 ~/.agents/plugins/marketplace.json 后执行 `codex plugin add codex-router@personal`）：\n"
            f"mkdir -p ~/.codex/plugins/cache/personal/codex-router\n"
            f"cp -R {plugin_dir} ~/.codex/plugins/cache/personal/codex-router/0.1.0\n\n"
            "# (c) 在 ~/.codex/config.toml 中启用该个人插件（刷新 Codex 后按提示信任插件 Hooks）：\n"
            '[plugins."codex-router@personal"]\n'
            "enabled = true"
        )

    if section in ("all", "daemon"):
        host_id = (config.thread_link_host_id or "").strip()
        host_arg = f" --thread-host-id {host_id}" if host_id else ""
        blocks.append(
            "=== 3. 初始化单一 Router 会话并启动常驻状态维护 Daemon ===\n"
            f"# (a) 创建并置顶唯一的 Codex Router 会话（自动锁定 approvalPolicy=on-request + 附挂 MCP）：\n"
            f"PYTHONPATH={src_dir} {py_bin} -m codex_router init-router{host_arg}\n\n"
            f"# (b) 启动常驻 Daemon（全机广播驱动 + 15s 只读对账 + 轻量摘要 + 空闲主动推送）：\n"
            f"PYTHONPATH={src_dir} {py_bin} -m codex_router daemon --interval 15{host_arg}"
        )

    return "\n\n".join(blocks)


def main(argv: Optional[Sequence[str]] = None) -> int:
    """解析参数并分发到对应子命令。"""
    parser = build_parser()
    args = parser.parse_args(argv)

    # 日志固定写往 stderr，确保 mcp 子命令的 stdout 严格保留给 JSON-RPC 帧
    logging.basicConfig(
        stream=sys.stderr,
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    config = RouterConfig(
        app_server_sock=args.sock,
        db_path=args.db,
    )
    if args.thread_host_id is not None:
        config.thread_link_host_id = args.thread_host_id

    if args.command == "daemon":
        config.reconcile_interval_seconds = args.interval
        config.enable_summarizer = not args.no_summarize
        config.enable_proactive_push = not args.no_push
        config.enable_auto_recovery = not args.no_auto_recovery
        config.enable_scheduler = not args.no_scheduler
        config.push_milestones = bool(args.push_milestones)
        config.enable_followup_reminders = not args.no_followup_reminders
        if args.no_quiet_hours:
            config.followup_quiet_hours = None
        if args.no_cards:
            config.enable_interactive_cards = False
        config.enable_desktop_keepalive = not args.no_keepalive
        config.excluded_thread_prefixes = tuple(args.exclude_prefix)
        daemon = RouterDaemon(config)

        def _handle_stop_signal(_signum: int, _frame: Any) -> None:
            daemon.stop()

        signal.signal(signal.SIGINT, _handle_stop_signal)
        signal.signal(signal.SIGTERM, _handle_stop_signal)
        daemon.run_forever()
        return 0

    if args.command == "sync-once":
        config.enable_summarizer = not args.no_summarize
        config.enable_proactive_push = bool(args.push)
        config.enable_auto_recovery = False
        config.enable_scheduler = False
        config.enable_followup_reminders = False
        config.enable_desktop_keepalive = False
        config.auto_reload_mcp_on_code_change = False
        if args.no_cards:
            config.enable_interactive_cards = False
        config.excluded_thread_prefixes = tuple(args.exclude_prefix)
        daemon = RouterDaemon(config)
        try:
            daemon.client.connect()
            stats = daemon.reconcile_once(
                run_summarizer=not args.no_summarize,
                run_pusher=bool(args.push),
                run_recovery=False,
                run_scheduler=False,
                run_followup=False,
                run_keepalive=False,
                ensure_router_sub=False,
                sync_mcp=False,
                max_summaries_per_cycle=args.max_summaries,
            )
        finally:
            daemon.stop()
        if args.as_json:
            print(json.dumps(stats, ensure_ascii=False))
        else:
            pushed_count = (stats.get("push_result") or {}).get("pushed_count", 0)
            push_suffix = f"，主动推送 {pushed_count} 条" if args.push else ""
            print(
                f"同步完成：已加载 {stats['loaded_threads']} 个线程，"
                f"受管顶层会话 {stats['managed_sessions']} 个，"
                f"新增告警/里程碑 {stats['events_created']} 条，"
                f"刷新摘要 {stats['summaries_refreshed']} 条{push_suffix}（耗时 {stats['elapsed_ms']}ms）"
            )
        return 0

    if args.command == "status":
        store = RouterStore(config.db_path)
        router_tid = store.get_meta("router_thread_id")
        sessions = store.list_top_level_sessions(
            scope=args.scope,
            recent_window_seconds=config.recent_window_seconds,
            exclude_thread_id=router_tid,
        )
        if args.as_json:
            print(json.dumps(sessions, ensure_ascii=False, indent=2))
        else:
            print(_format_status_dashboard(sessions, time.time()))
        return 0

    if args.command == "schedules":
        store = RouterStore(config.db_path)
        schedules = store.list_schedules(include_completed=not args.active_only)
        if args.as_json:
            print(json.dumps(schedules, ensure_ascii=False, indent=2))
        else:
            print(_format_schedules_dashboard(schedules))
        return 0

    if args.command == "mcp":
        server = RouterMcpServer(config)
        server.serve_forever()
        return 0

    if args.command == "init-router":
        config.router_session_name = args.name
        config.router_section_name = args.name
        store = RouterStore(config.db_path)
        client = AppServerClient(
            sock_path=config.app_server_sock,
            client_name="codex-router-init",
        )
        try:
            client.connect()
            manager = RouterSessionManager(client, store, config)
            result = manager.ensure_router_session(
                force_recreate=bool(args.force_recreate),
                pin_section=not args.no_pin,
                attach_mcp=not args.no_attach_mcp,
                cwd_override=args.cwd,
            )
        finally:
            client.close()
        if args.as_json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            state_label = (
                "已自愈重建"
                if result.get("healed")
                else ("已创建" if result.get("created") else "已复用现有单实例")
            )
            pin_label = (
                f"已置顶到分组「{result['section']['section_name']}」"
                if (result.get("section") or {}).get("pinned")
                else "未置顶分组（仅按名称展示）"
            )
            print(
                f"Codex Router {state_label}：{result['name']} ({result['short_id']}) | "
                f"thread_id={result['thread_id']} | {pin_label}"
            )
        return 0

    if args.command == "push-once":
        config.push_milestones = bool(args.push_milestones) and not bool(args.no_milestones)
        if args.no_cards:
            config.enable_interactive_cards = False
        store = RouterStore(config.db_path)
        client = AppServerClient(
            sock_path=config.app_server_sock,
            client_name="codex-router-pusher",
        )
        try:
            client.connect()
            pusher = ProactivePusher(client, store, config)
            result = pusher.flush_pending_events(
                allow_auto_heal=not args.no_auto_heal
            )
        finally:
            client.close()
        if args.as_json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print(
                f"推送执行完成：action={result['action']} "
                f"pushed={result.get('pushed_count', 0)} "
                f"reason={result.get('reason') or result.get('push_turn_id', '-')}"
            )
        return 0

    if args.command == "print-config":
        print(_render_setup_guide(config, args.format))
        return 0

    if args.command == "hook-event":
        # 异步 Hook 接收端必须快进快出，永不因本地状态库异常而阻断业务会话
        raw_stdin = sys.stdin.read().strip()
        try:
            payload = json.loads(raw_stdin) if raw_stdin else {}
        except Exception:
            payload = {}
        thread_id = payload.get("session_id") or payload.get("thread_id")
        if thread_id:
            try:
                store = RouterStore(config.db_path)
                store.set_meta(
                    f"last_hook:{thread_id}",
                    json.dumps({"event": args.event_name, "ts": int(time.time())}),
                )
            except Exception:
                pass
        return 0

    parser.error(f"未知命令: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
