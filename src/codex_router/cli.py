"""Codex Session Router 命令行入口（daemon / sync-once / status / mcp）。"""

from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
import time
from pathlib import Path
from typing import Any, Optional, Sequence

from codex_router.config import RouterConfig, default_db_path, default_sock_path
from codex_router.daemon import RouterDaemon
from codex_router.extractor import format_duration, short_cwd
from codex_router.mcp_server import RouterMcpServer
from codex_router.store import RouterStore


def _add_shared_args(target_parser: argparse.ArgumentParser, *, suppress_defaults: bool) -> None:
    """为根命令和子命令同时注册 --db / --sock / --verbose，兼容两种常见参数顺序。"""
    default_db: Any = argparse.SUPPRESS if suppress_defaults else default_db_path()
    default_sock: Any = argparse.SUPPRESS if suppress_defaults else default_sock_path()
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

    mcp_cmd = subparsers.add_parser("mcp", help="以 stdio 模式运行 MCP 2025-11-25 服务端")
    _add_shared_args(mcp_cmd, suppress_defaults=True)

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

    if args.command == "daemon":
        config.reconcile_interval_seconds = args.interval
        config.enable_summarizer = not args.no_summarize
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
        config.excluded_thread_prefixes = tuple(args.exclude_prefix)
        daemon = RouterDaemon(config)
        try:
            daemon.client.connect()
            stats = daemon.reconcile_once(
                run_summarizer=not args.no_summarize,
                max_summaries_per_cycle=args.max_summaries,
            )
        finally:
            daemon.stop()
        if args.as_json:
            print(json.dumps(stats, ensure_ascii=False))
        else:
            print(
                f"同步完成：已加载 {stats['loaded_threads']} 个线程，"
                f"受管顶层会话 {stats['managed_sessions']} 个，"
                f"新增告警/里程碑 {stats['events_created']} 条，"
                f"刷新摘要 {stats['summaries_refreshed']} 条（耗时 {stats['elapsed_ms']}ms）"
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

    if args.command == "mcp":
        server = RouterMcpServer(config)
        server.serve_forever()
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
