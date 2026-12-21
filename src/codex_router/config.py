"""Router Daemon 与 MCP Server 的统一配置定义。"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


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
    retry_loop_threshold: int = 3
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
    router_section_name: str = "Codex Router"
    router_cwd: Path = field(default_factory=lambda: default_db_path().parent)
    enable_proactive_push: bool = True
    push_milestones: bool = True
    push_batch_max_events: int = 5
    push_effort: str = "low"
    auto_heal_router_on_p0: bool = True
