"""Codex Session Router 命令行入口（daemon / sync-once / status / schedules / priorities / mcp）。"""

from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
import time
from pathlib import Path
from typing import Any, Optional, Sequence

from codex_router.app_server import AppServerClient, RpcError
from codex_router.config import (
    RouterConfig,
    default_codex_user_config_path,
    default_db_path,
    default_sock_path,
    sync_thread_link_host_id,
)
from codex_router.daemon import RouterDaemon
from codex_router.extractor import format_duration, short_cwd
from codex_router.mcp_server import RouterMcpServer
from codex_router.priority import filter_focus_sessions, resolve_session_priorities
from codex_router.pusher import ProactivePusher
from codex_router.router_session import (
    RouterSessionManager,
    install_router_workspace_config,
    router_project_config_path,
    router_project_trust_paths,
)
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
        help="按需恢复 30s 无条件完成里程碑推送（v1.6 起默认关闭，由已读未续滞留提醒替代）",
    )
    daemon_cmd.add_argument(
        "--no-followup-reminders",
        action="store_true",
        help="禁用完成后已读未续主动跟进提醒",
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
        "--no-priority",
        action="store_true",
        help="禁用高优项目加速跟进、行为消退评估与会话级 TODO 主动扫描",
    )
    daemon_cmd.add_argument(
        "--priority-todo-scan-hours",
        type=float,
        default=None,
        help="高优深度 TODO 定时扫描周期（小时，>=0.5，默认 6；建议 4~8 小时）",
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

    priorities_cmd = subparsers.add_parser(
        "priorities", help="查看当前持久化在本地 SQLite 中的高优关注项与待确认 TODO"
    )
    _add_shared_args(priorities_cmd, suppress_defaults=True)
    priorities_cmd.add_argument(
        "--all",
        action="store_true",
        dest="include_all",
        help="同时列出已降回普通的历史关注项",
    )
    priorities_cmd.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="以纯 JSON 输出高优关注项列表",
    )

    mcp_cmd = subparsers.add_parser("mcp", help="以 stdio 模式运行 MCP 2025-11-25 服务端")
    _add_shared_args(mcp_cmd, suppress_defaults=True)
    mcp_cmd.add_argument(
        "--allow-any-cwd",
        action="store_true",
        help="关闭 Router 专属目录校验（仅用于调试；默认拒绝普通会话目录访问）",
    )

    install_cmd = subparsers.add_parser(
        "install",
        help="一键安装并维护 Router 专属目录隔离配置（项目级 MCP、信任目录、清理全局残留并初始化 Router 会话）",
    )
    _add_shared_args(install_cmd, suppress_defaults=True)
    install_cmd.add_argument(
        "--cwd",
        type=Path,
        default=None,
        help="Router 会话专属工作目录（默认 ~/.codex/router）",
    )
    install_cmd.add_argument(
        "--codex-config",
        type=Path,
        default=None,
        help="用户全局 Codex config.toml 路径（默认 $CODEX_HOME/config.toml 或 ~/.codex/config.toml）",
    )
    install_cmd.add_argument(
        "--name",
        type=str,
        default="Codex Router",
        help="Router 会话展示名（默认 Codex Router）",
    )
    install_cmd.add_argument(
        "--config-only",
        action="store_true",
        help="仅写入/同步隔离配置并按需刷新 MCP，不创建或修改 Router 会话",
    )
    install_cmd.add_argument(
        "--no-prune-global-mcp",
        action="store_true",
        help="保留全局 config.toml 中可能已有的 [mcp_servers.codex_router]（不推荐）",
    )
    install_cmd.add_argument(
        "--no-pin",
        action="store_true",
        help="跳过自动置顶到侧边栏内置「置顶（Pinned）」区域",
    )
    install_cmd.add_argument(
        "--force-recreate",
        action="store_true",
        help="强制新建并重新绑定 Router 会话（保留 SQLite 全部历史受管摘要）",
    )
    install_cmd.add_argument(
        "--no-reload",
        action="store_true",
        help="跳过向运行中的 app-server 发送 config/mcpServer/reload",
    )
    install_cmd.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="以纯 JSON 输出安装与初始化结果",
    )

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
        help="跳过自动置顶到侧边栏内置「置顶（Pinned）」区域",
    )
    init_cmd.add_argument(
        "--no-attach-mcp",
        action="store_true",
        help="配合 --no-manage-config 使用：不在线程级 config 中注入 codex_router MCP",
    )
    init_cmd.add_argument(
        "--no-manage-config",
        action="store_true",
        help="不自动维护 <router_cwd>/.codex/config.toml 与全局 config.toml 隔离项",
    )
    init_cmd.add_argument(
        "--codex-config",
        type=Path,
        default=None,
        help="用户全局 Codex config.toml 路径（默认 $CODEX_HOME/config.toml 或 ~/.codex/config.toml）",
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
        help="Router 会话展示名（默认 Codex Router）",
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
        pri_tag = "[高优] " if sess.get("priority") == "high" else ""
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
            f"- {pri_tag}[{sess['status']}{flags_str}] {sess['display_title'] or sess['short_id']} "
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


def _format_priorities_dashboard(focuses: list[dict[str, Any]]) -> str:
    """将 SQLite 高优关注项与关联待办统计渲染为紧凑可读的终端清单。"""
    if not focuses:
        return "当前无活跃高优关注项（可在 Codex Router 会话中直接说明「最近 X 是高优」按需开启）。"
    lines: list[str] = [f"Codex Router 高优关注项（共 {len(focuses)} 项）："]
    for item in focuses:
        rules: list[str] = []
        if item.get("projects"):
            rules.append("项目=" + ",".join(item["projects"]))
        if item.get("keywords"):
            rules.append("关键词=" + ",".join(item["keywords"]))
        if item.get("pinned_thread_ids"):
            rules.append(f"绑定={len(item['pinned_thread_ids'])}")
        if item.get("excluded_thread_ids"):
            rules.append(f"排除={len(item['excluded_thread_ids'])}")
        rule_str = " | ".join(rules) if rules else "显式规则"
        scope_lbl = "整仓规则" if str(item.get("scope") or "topic") == "project" else "主题语义"
        lines.append(
            f"- [{item['state']}|{scope_lbl}] {item['name']} ({item['focus_id']}) | "
            f"命中会话 {item.get('matched_count', 0)} 个 | 待确认 TODO {item.get('open_todo_count', 0)} 条 | {rule_str}"
        )
        last_scan = format_local_time(item.get("last_todo_scan_at")) or "尚未扫描"
        last_eng = format_local_time(item.get("last_user_engagement_at")) or "-"
        lines.append(f"  最近投入：{last_eng} | 最近 TODO 扫描：{last_scan}")
        if item.get("description"):
            lines.append(f"  说明：{item['description']}")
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
        host_toml_entry = (
            f', CODEX_ROUTER_THREAD_HOST_ID = "{host_id}"' if host_id else ""
        )
        router_cwd = config.router_cwd.expanduser()
        proj_cfg_path = router_project_config_path(router_cwd)
        trust_blocks = "\n\n".join(
            f'[projects.{json.dumps(path_str, ensure_ascii=False)}]\ntrust_level = "trusted"'
            for path_str in router_project_trust_paths(router_cwd)
        )
        blocks.append(
            "=== 1. Router 专属项目级 MCP 隔离配置（推荐直接执行 `codex-router install` 自动维护）===\n"
            "# 注意：请勿把 [mcp_servers.codex_router] 写入全局 ~/.codex/config.toml，\n"
            "# 否则本机所有普通会话与子代理都会暴露 schedules_control / session_dispatch 等控制面工具。\n\n"
            f"# (a) 写入 Router 专属项目配置 {proj_cfg_path}：\n"
            "[mcp_servers.codex_router]\n"
            f'command = "{py_bin}"\n'
            'args = ["-m", "codex_router", "mcp"]\n'
            f'env = {{ PYTHONPATH = "{src_dir}", CODEX_ROUTER_CWD = "{router_cwd.resolve()}", CODEX_ROUTER_DB_PATH = "{config.db_path}", CODEX_ROUTER_APP_SERVER_SOCK = "{config.app_server_sock}"{host_toml_entry} }}\n\n'
            f"# (b) 在 {default_codex_user_config_path()} 中信任 Router 目录（并确保全局无 [mcp_servers.codex_router]）：\n"
            f"{trust_blocks}\n\n"
            "# 一键自动完成上述全部配置并初始化 Router 会话：\n"
            f"codex-router install"
            + (f" --thread-host-id {host_id}" if host_id else "")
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
            f"# (a) 安装 Router 专属隔离配置并初始化置顶唯一的 Codex Router 会话：\n"
            f"PYTHONPATH={src_dir} {py_bin} -m codex_router install{host_arg}\n\n"
            f"# (b) 启动常驻 Daemon（全机广播驱动 + 15s 只读对账 + 轻量摘要 + 空闲主动推送）：\n"
            f"PYTHONPATH={src_dir} {py_bin} -m codex_router daemon --interval 15{host_arg}"
        )

    return "\n\n".join(blocks)


def _format_pin_label(section_info: Optional[dict[str, Any]], *, no_pin: bool) -> str:
    """格式化 CLI 展示的侧边栏置顶状态文案。"""
    info = section_info or {}
    if info.get("pinned"):
        section_name = info.get("section_name") or "Pinned"
        base = (
            f"已在侧边栏置顶区（{section_name}）"
            if info.get("already_pinned")
            else f"已自动置顶到侧边栏（{section_name}）"
        )
        if info.get("cleaned_legacy_section_id"):
            base += "，并已清理旧空分区"
        return base
    if no_pin:
        return "已跳过置顶（--no-pin）"
    return "未置顶（未检测到内置 Pinned 置顶区或暂不支持）"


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
        config.enable_priority_system = not args.no_priority
        if args.priority_todo_scan_hours is not None:
            if args.priority_todo_scan_hours < 0.5:
                parser.error("--priority-todo-scan-hours 必须 >= 0.5")
            config.priority_todo_scan_interval_seconds = int(
                round(args.priority_todo_scan_hours * 3600)
            )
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
        config.enable_priority_system = False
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
                run_priority=False,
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
        active_focuses = store.list_priority_focuses(state="active")
        priority_map = resolve_session_priorities(sessions, active_focuses, store=store)
        for sess in sessions:
            matched = priority_map.get(sess["thread_id"]) or []
            sess["priority"] = "high" if matched else "normal"
            if matched:
                sess["priority_focuses"] = [str(item["name"]) for item in matched]
        sessions.sort(
            key=lambda s: (
                0 if s.get("priority") == "high" else 1,
                0 if s.get("status") == "active" else 1,
                -int(s.get("last_activity_at") or 0),
            )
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

    if args.command == "priorities":
        store = RouterStore(config.db_path)
        router_tid = store.get_meta("router_thread_id")
        focuses = store.list_priority_focuses(
            state=None if args.include_all else "active"
        )
        all_sessions = store.list_top_level_sessions(
            scope="all", exclude_thread_id=router_tid
        )
        match_cache = store.get_priority_match_cache()
        enriched: list[dict[str, Any]] = []
        for focus in focuses:
            matched = filter_focus_sessions(
                all_sessions, focus, match_cache=match_cache
            )
            open_todos = store.list_priority_todos(
                focus_id=focus["focus_id"], states=["proposed", "snoozed"]
            )
            enriched.append(
                {
                    **focus,
                    "matched_count": len(matched),
                    "open_todo_count": len(open_todos),
                }
            )
        if args.as_json:
            print(json.dumps(enriched, ensure_ascii=False, indent=2))
        else:
            print(_format_priorities_dashboard(enriched))
        return 0

    if args.command == "mcp":
        enforce_cwd = config.mcp_restrict_to_router_cwd and not bool(args.allow_any_cwd)
        server = RouterMcpServer(config, enforce_router_cwd=enforce_cwd)
        server.serve_forever()
        return 0

    if args.command == "install":
        config.router_session_name = args.name
        router_cwd = (args.cwd or config.router_cwd).expanduser()
        config.router_cwd = router_cwd
        store = RouterStore(config.db_path)
        resolved_host_id = sync_thread_link_host_id(config, store)
        if resolved_host_id and config.thread_link_host_id is None:
            # 复用已持久化在 SQLite 中的 Remote SSH hostId，写入项目级 MCP 环境变量
            config.thread_link_host_id = resolved_host_id
        store.set_meta("router_cwd", str(router_cwd.resolve()))

        install_res = install_router_workspace_config(
            config,
            router_cwd=router_cwd,
            user_config_path=args.codex_config,
            prune_global_mcp=not bool(args.no_prune_global_mcp),
        )
        reload_info: dict[str, Any] = {"reloaded": False, "skipped": bool(args.no_reload)}
        router_res: Optional[dict[str, Any]] = None

        need_app_server = (not bool(args.no_reload)) or (not bool(args.config_only))
        if need_app_server:
            client = AppServerClient(
                sock_path=config.app_server_sock,
                client_name="codex-router-install",
            )
            try:
                client.connect()
                if not args.no_reload:
                    try:
                        client.request("config/mcpServer/reload", None, timeout=20.0)
                        reload_info = {"reloaded": True, "skipped": False}
                        store.set_meta(
                            "mcp_code_fingerprint",
                            str(install_res["mcp_code_fingerprint"]),
                        )
                    except RpcError as exc:
                        reload_info = {
                            "reloaded": False,
                            "skipped": False,
                            "warning": str(exc),
                        }
                if not args.config_only:
                    manager = RouterSessionManager(client, store, config)
                    # 已由项目级 .codex/config.toml 接管 MCP，不再叠加线程级 override，保证单一配置真相
                    router_res = manager.ensure_router_session(
                        force_recreate=bool(args.force_recreate),
                        pin_section=not args.no_pin,
                        attach_mcp=False,
                        cwd_override=router_cwd,
                    )
            except Exception as exc:
                if args.config_only:
                    reload_info = {
                        "reloaded": False,
                        "skipped": False,
                        "warning": f"未连接到运行中的 app-server（配置已落盘，重启 Codex 后自动生效）: {exc}",
                    }
                else:
                    raise
            finally:
                client.close()

        output_payload: dict[str, Any] = {
            "install": install_res,
            "mcp_reload": reload_info,
            "router": router_res,
        }
        if args.as_json:
            print(json.dumps(output_payload, ensure_ascii=False, indent=2))
        else:
            pruned_note = "已清理全局残留 [mcp_servers.codex_router]" if install_res["pruned_global_mcp"] else "全局 config.toml 无需清理"
            reload_note = (
                "已刷新 app-server MCP"
                if reload_info.get("reloaded")
                else (reload_info.get("warning") or "已跳过 MCP 刷新")
            )
            print(
                f"Router 专属隔离配置已就绪：{install_res['project_config_path']} | "
                f"{pruned_note} | {reload_note}"
            )
            if router_res is not None:
                state_label = (
                    "已自愈重建"
                    if router_res.get("healed")
                    else ("已创建" if router_res.get("created") else "已复用现有单实例")
                )
                pin_label = _format_pin_label(
                    router_res.get("section"), no_pin=bool(args.no_pin)
                )
                print(
                    f"Codex Router {state_label}：{router_res['name']} ({router_res['short_id']}) | "
                    f"thread_id={router_res['thread_id']} | {pin_label}"
                )
        return 0

    if args.command == "init-router":
        config.router_session_name = args.name
        router_cwd = (args.cwd or config.router_cwd).expanduser()
        config.router_cwd = router_cwd
        store = RouterStore(config.db_path)
        resolved_host_id = sync_thread_link_host_id(config, store)
        if resolved_host_id and config.thread_link_host_id is None:
            config.thread_link_host_id = resolved_host_id
        install_res: Optional[dict[str, Any]] = None
        if not args.no_manage_config:
            install_res = install_router_workspace_config(
                config,
                router_cwd=router_cwd,
                user_config_path=args.codex_config,
                prune_global_mcp=True,
            )
        client = AppServerClient(
            sock_path=config.app_server_sock,
            client_name="codex-router-init",
        )
        try:
            client.connect()
            if install_res is not None:
                try:
                    client.request("config/mcpServer/reload", None, timeout=20.0)
                    store.set_meta(
                        "mcp_code_fingerprint",
                        str(install_res["mcp_code_fingerprint"]),
                    )
                except RpcError as exc:
                    logging.getLogger(__name__).warning(
                        "初始化后刷新 app-server MCP 失败，温和忽略: %s", exc
                    )
            manager = RouterSessionManager(client, store, config)
            result = manager.ensure_router_session(
                force_recreate=bool(args.force_recreate),
                pin_section=not args.no_pin,
                attach_mcp=False if install_res is not None else (not args.no_attach_mcp),
                cwd_override=router_cwd,
            )
            if install_res is not None:
                result["install"] = install_res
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
            pin_label = _format_pin_label(
                result.get("section"), no_pin=bool(args.no_pin)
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
