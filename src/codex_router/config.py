"""Router Daemon 与 MCP Server 的统一配置定义。"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional


def default_sock_path() -> str:
    """返回本地共享 codex app-server 控制 socket 默认路径。"""
    return os.environ.get(
        "CODEX_ROUTER_APP_SERVER_SOCK",
        os.path.expanduser("~/.codex/app-server-control/app-server-control.sock"),
    )


def default_db_path() -> Path:
    """返回独立于 Codex 主库的 Router SQLite WAL 状态库路径。"""
    raw_path = os.environ.get(
        "CODEX_ROUTER_DB_PATH",
        os.path.expanduser("~/.codex/router/state.sqlite"),
    )
    return Path(raw_path).expanduser()


def default_router_cwd() -> Path:
    """返回 Router 会话专属工作目录（支持经 CODEX_ROUTER_CWD 覆盖，默认随状态库父目录）。"""
    raw_cwd = os.environ.get("CODEX_ROUTER_CWD", "").strip()
    if raw_cwd:
        return Path(raw_cwd).expanduser()
    return default_db_path().parent


def default_codex_user_config_path() -> Path:
    """返回当前用户的 Codex 全局 config.toml 路径（优先遵循 CODEX_HOME）。"""
    codex_home = os.environ.get("CODEX_HOME", "").strip()
    base_dir = Path(codex_home).expanduser() if codex_home else Path("~/.codex").expanduser()
    return base_dir / "config.toml"


def default_mcp_restrict_to_router_cwd() -> bool:
    """返回 stdio MCP 服务端是否默认限制仅在 Router 专属工作目录运行。"""
    raw_val = os.environ.get("CODEX_ROUTER_ALLOW_ANY_CWD", "").strip().lower()
    if raw_val in ("1", "true", "yes", "on"):
        return False
    return True


def default_thread_link_host_id() -> Optional[str]:
    """返回拼接 codex://threads 深链的客户端 hostId（本地留空，Remote SSH 如 remote-ssh-discovered:devbox）。"""
    raw_host = os.environ.get("CODEX_ROUTER_THREAD_HOST_ID", "").strip()
    return raw_host or None


def default_enable_interactive_cards() -> bool:
    """返回是否默认启用 Codex Desktop 原生交互卡片（支持经 CODEX_ROUTER_ENABLE_CARDS=0 关闭）。"""
    raw_val = os.environ.get("CODEX_ROUTER_ENABLE_CARDS", "").strip().lower()
    if raw_val in ("0", "false", "no", "off"):
        return False
    return True


def default_todo_scan_model() -> Optional[str]:
    """返回高优深度 TODO 扫描模型（默认 None 表示继承本机 Codex 主模型，支持环境变量覆写）。"""
    raw_model = os.environ.get("CODEX_ROUTER_TODO_SCAN_MODEL", "").strip()
    return raw_model or None


def default_todo_scan_effort() -> str:
    """返回高优深度 TODO 扫描推理档位（默认 medium，兼顾跨会话深审质量与可控耗时）。"""
    raw_effort = os.environ.get("CODEX_ROUTER_TODO_SCAN_EFFORT", "").strip().lower()
    if raw_effort in ("low", "medium", "high", "max"):
        return raw_effort
    return "medium"


def default_todo_scan_interval_seconds() -> int:
    """返回高优深度 TODO 扫描定时周期（默认 6 小时，支持经环境变量按小时覆写为 4~8h 等）。"""
    raw_hours = os.environ.get("CODEX_ROUTER_TODO_SCAN_INTERVAL_HOURS", "").strip()
    if raw_hours:
        try:
            hours = float(raw_hours)
            if hours >= 0.5:
                return int(round(hours * 3600))
        except ValueError:
            pass
    return 6 * 3600


def default_priority_match_model() -> Optional[str]:
    """返回高优二阶段语义精判模型（默认 None 继承本机 Codex 主模型，支持环境变量覆写）。"""
    raw_model = os.environ.get("CODEX_ROUTER_PRIORITY_MATCH_MODEL", "").strip()
    return raw_model or None


def default_priority_match_effort() -> str:
    """返回高优二阶段语义精判推理档位（默认 low，兼顾批量精判准确性与 2~5s 同步体验）。"""
    raw_effort = os.environ.get("CODEX_ROUTER_PRIORITY_MATCH_EFFORT", "").strip().lower()
    if raw_effort in ("low", "medium", "high", "max"):
        return raw_effort
    return "low"


@dataclass
class RouterConfig:
    """集中管理连接路径、轮询周期、异常阈值与轻量摘要模型配置。"""

    app_server_sock: str = field(default_factory=default_sock_path)
    db_path: Path = field(default_factory=default_db_path)
    # 默认跟踪已加载会话及最近 24h 内未归档顶层交互式会话
    recent_window_seconds: int = 24 * 3600
    # 兜底只读对账周期（秒）；主状态变化仍由全局 WebSocket 广播实时驱动
    reconcile_interval_seconds: float = 15.0
    # 长任务周期性摘要心跳（秒），避免高频中间态反复调用轻量模型
    summary_heartbeat_seconds: int = 180
    # 4 类异常判定阈值（对齐设计文档 v1.2）
    approval_timeout_seconds: int = 5 * 60
    silent_hang_seconds: int = 10 * 60
    # 偶发 1~5 次工具调用失败属正常现象，默认仅在连续失败达到 6 次且无进展时判定为重试死循环
    retry_loop_threshold: int = 6
    # 同类异常冷却去重窗口（秒）
    alert_cooldown_seconds: int = 15 * 60
    # Layer 2 复用本机 Codex 鉴权调用轻量模型（在 ephemeral 临时线程内执行）
    summary_model: str = field(
        default_factory=lambda: os.environ.get(
            "CODEX_ROUTER_SUMMARY_MODEL", "auto/deepseek-v4.1-flash"
        )
    )
    summary_effort: str = "low"
    enable_summarizer: bool = True
    # 额外排除的线程 ID 前缀（例如调试或人工指定排除）
    excluded_thread_prefixes: tuple[str, ...] = ()
    # 确认卡片秒拒（approvalPolicy=never 覆写）快速降级阈值（毫秒）
    fast_decline_threshold_ms: float = 100.0
    # MVP 2：单一 Router Session 与空闲主动推送配置
    router_session_name: str = "Codex Router"
    # 兼容保留字段：Router 现固定置顶到 Codex 内置 Pinned 区域，不再创建独立自定义分区
    router_section_name: str = "Pinned"
    router_cwd: Path = field(default_factory=default_router_cwd)
    # 第二道防线：默认仅允许进程 cwd 与 router_cwd 一致时暴露/执行 MCP 工具，防普通会话误调
    mcp_restrict_to_router_cwd: bool = field(
        default_factory=default_mcp_restrict_to_router_cwd
    )
    enable_proactive_push: bool = True
    # v1.6 起默认关闭 30s 无条件完成推送，改由已读未续滞留提醒替代（保留 CLI 开关按需恢复）
    push_milestones: bool = False
    push_batch_max_events: int = 5
    push_effort: str = "low"
    # 非 P0 事件推送前稳定观测窗口（秒），配合推送前二次状态校验过滤瞬时自愈抖动
    push_settle_seconds: int = 30
    auto_heal_router_on_p0: bool = True
    # Router Harness 瘦身与常驻保活配置（禁用 shell/多代理/Apps 等无关能力，降低首轮开销）
    router_default_effort: str = "low"
    router_disable_shell: bool = True
    router_disable_extra_features: bool = True
    # 在 Default Mode 下开启原生 request_user_input 可点击确认卡片，不受 Desktop「完全访问」覆盖影响
    router_enable_request_user_input: bool = True
    keep_router_subscribed: bool = True
    # 源码变更后在 Router 空闲时自动推进 CODEX_ROUTER_MCP_REV 并触发 app-server 重启旧 MCP 子进程
    auto_reload_mcp_on_code_change: bool = True
    # v1.4：简单可恢复报错自动修复/自动继续配置（同类错误最多连续尝试 2 次，失败再升级 P0）
    enable_auto_recovery: bool = True
    auto_recovery_max_attempts: int = 2
    auto_recovery_backoff_seconds: float = 8.0
    auto_recovery_compact_timeout_seconds: float = 180.0
    # v1.5：通用定时与延迟任务调度配置（默认零任务，仅在用户主动创建时触发）
    enable_scheduler: bool = True
    schedule_retry_backoffs: tuple[float, ...] = (30.0, 120.0, 300.0)
    # v1.6+：完成后已读未续提醒（未读提醒已取消以免与 Codex 原生未读提醒重复；已读未续 30m 起算最多 5 次阶梯退避；夜间静默 23:00-09:00）
    enable_followup_reminders: bool = True
    read_idle_seconds: int = 30 * 60
    read_idle_max_reminders: int = 5
    # 已读未续第 2~5 次阶梯退避间隔（秒）：+2h / +6h / +24h / +48h，5 次内覆盖约 3.5 天跨日防遗忘
    read_idle_repeat_backoffs: tuple[int, ...] = (7200, 21600, 86400, 172800)
    # 本机时间夜间静默窗口 [start_hour, end_hour)，仅约束 P2 滞留提醒，永不影响 P0/P1 告警
    followup_quiet_hours: Optional[tuple[int, int]] = (23, 9)
    # 可点击会话深链的可选客户端 hostId（None=读取 router_meta 持久值；""=显式禁用 hostId 输出裸深链）
    thread_link_host_id: Optional[str] = field(
        default_factory=default_thread_link_host_id
    )
    # v1.7：交互式通知卡片与统一派发确认卡片配置（依赖 Codex Desktop 内置 visualize 运行时，保留文本兜底）
    enable_interactive_cards: bool = field(
        default_factory=default_enable_interactive_cards
    )
    # 启用卡片且卡片目录可用时，session_dispatch 默认优先渲染统一交互派发卡片而非单字段 Elicitation
    prefer_interactive_dispatch_card: bool = True
    cards_output_dir: Optional[Path] = None
    cards_retention_max_files: int = 80
    dispatch_proposal_ttl_seconds: int = 1800
    # v1.8：桌面端离线/休眠保活配置（宽限期内优先让在线 Codex Desktop 响应，超时后由 Daemon 代答放行）
    enable_desktop_keepalive: bool = True
    # 顶层会话 codex_app.update_running_summary 宽限期（秒）；在线桌面端实测 20-70ms 返回，5s 足够零抢占
    keepalive_heartbeat_grace_seconds: float = 5.0
    # 子代理 codex_app.update_running_summary 宽限期（秒）；桌面端通常不订阅子代理，缩短等待避免无谓卡滞
    keepalive_subagent_grace_seconds: float = 1.0
    # 其余 codex_app.* 桌面工具宽限期（秒）；超时后返回无桌面更新的正常响应（success=True），避免整晚卡死或误触发重试
    keepalive_other_tool_grace_seconds: float = 15.0
    # v1.9：两档高优项目跟进加速、会话级 TODO 主动扫描与行为消退消抖配置
    enable_priority_system: bool = True
    # 高优会话跟进提速参数（普通会话保持 30m/+2h/+6h/+24h/+48h、审批 5m、卡滞 10m、心跳 180s）
    high_priority_read_idle_seconds: int = 10 * 60
    high_priority_read_idle_repeat_backoffs: tuple[int, ...] = (
        20 * 60,
        40 * 60,
        3600,
        7200,
    )
    high_priority_read_idle_max_reminders: int = 5
    high_priority_push_milestones: bool = True
    high_priority_approval_timeout_seconds: int = 2 * 60
    high_priority_silent_hang_seconds: int = 5 * 60
    high_priority_summary_heartbeat_seconds: int = 90
    # 高优 TODO 深度扫描参数：取消回合完成即刻触发，改为纯低频定时深扫（默认 6h，可配 4~8h）；
    # 刚完成不满 30 分钟或 active 进行中的会话不提炼新 TODO（仅用于自动销项）；夜间静默窗口既不推也不扫
    priority_todo_scan_interval_seconds: int = field(
        default_factory=default_todo_scan_interval_seconds
    )
    priority_todo_session_settle_seconds: int = 30 * 60
    priority_todo_scan_model: Optional[str] = field(
        default_factory=default_todo_scan_model
    )
    priority_todo_scan_effort: str = field(
        default_factory=default_todo_scan_effort
    )
    priority_todo_scan_timeout_seconds: float = 180.0
    priority_todo_scan_max_turns: int = 10
    priority_todo_initial_lookback_seconds: int = 7 * 24 * 3600
    priority_todo_max_per_push: int = 5
    # v1.10：高优会话两阶段匹配（宽召回 + 批量语义精判 + 指纹缓存）参数
    priority_match_model: Optional[str] = field(
        default_factory=default_priority_match_model
    )
    priority_match_effort: str = field(default_factory=default_priority_match_effort)
    priority_match_timeout_seconds: float = 90.0
    # 宽召回近期兜底窗口（秒），确保跨仓验证/关联工作不会被漏召回
    priority_match_recent_fallback_seconds: int = 72 * 3600
    priority_match_max_candidates: int = 35
    # 行为消退与消抖参数（不设显式有效期，把 7 天作为默认内部基线；精力转向其他项目 3 天 + 12h 连续消抖后提请确认）
    priority_fadeout_shift_idle_seconds: int = 3 * 24 * 3600
    priority_fadeout_default_idle_seconds: int = 7 * 24 * 3600
    priority_fadeout_debounce_seconds: int = 12 * 3600
    priority_fadeout_cooldown_seconds: int = 7 * 24 * 3600
    priority_fadeout_other_active_min_sessions: int = 2


def resolve_thread_link_host_id(
    config: RouterConfig, store: Optional[Any] = None
) -> Optional[str]:
    """解析当前生效的会话深链 hostId：显式配置/环境变量优先，其次复用 SQLite router_meta。"""
    if config.thread_link_host_id is not None:
        cleaned = config.thread_link_host_id.strip()
        return cleaned or None
    if store is not None:
        saved = (store.get_meta("thread_link_host_id") or "").strip()
        if saved:
            return saved
    return None


def sync_thread_link_host_id(config: RouterConfig, store: Any) -> Optional[str]:
    """当通过 CLI 或环境变量显式指定 thread_link_host_id 时，持久同步进 router_meta 供 MCP 子进程共享。"""
    if config.thread_link_host_id is not None:
        cleaned = config.thread_link_host_id.strip()
        store.set_meta("thread_link_host_id", cleaned)
        return cleaned or None
    return resolve_thread_link_host_id(config, store)
