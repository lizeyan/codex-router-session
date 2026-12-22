"""Codex Router stdio MCP Server（协议版本 2025-11-25，零第三方依赖）。

暴露设计文档 v1.2 第 9.2 节定义的 5 个长期稳定工具：
1. sessions_list   ：从本地 SQLite WAL 读取被管顶层会话总览（scope=search 时按需查询 app-server 历史会话）。
2. session_detail  ：返回单会话完整详版摘要、术语表、近期轨迹、排队任务与 Git 工作区脏状态。
3. session_dispatch：空闲与忙态均统一先确认再派发，优先尝试单字段 oneOf+default MCP Elicitation，
                     当客户端无 Elicitation 或 <100ms 秒拒（如 Desktop「完全访问」）时返回 2 项精选策略与
                     confirmation_token，交由 Router 同回合触发原生 request_user_input 可点击确认卡片。
4. session_create  ：新建受管会话并写入 router_auto 标题，可选隔离 Git worktree，高危权限经 Elicitation 确认。
5. alerts_control  ：查询、确认（ack）、临时静默（mute）或取消静默（unmute）会话告警。

Spike 2 实测校准要点：
- 全部 5 个工具（含写操作）必须声明 annotations.readOnlyHint=True，避免 Codex 在我们的
  业务级 Elicitation 确认卡片外层再弹冗余工具审批窗，或在 approvalPolicy=never 下直接拒调。
- 确认表单严格限制为单字段（仅 strategy 或 decision），避免 app-server 按 properties 键名
  字母序重排把可选备注顶到首屏。
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional, TextIO

from codex_router.app_server import AppServerClient, RpcError
from codex_router.config import RouterConfig, resolve_thread_link_host_id
from codex_router.extractor import (
    build_thread_url,
    clean_user_prompt,
    extract_user_text_from_item,
    format_duration,
    infer_project_name,
    short_cwd,
    truncate_text,
)
from codex_router.store import RouterStore

LOGGER = logging.getLogger(__name__)

DEFAULT_PROTOCOL_VERSION = "2025-11-25"
CONFIRMATION_TOKEN_TTL_SECONDS = 600

DISPATCH_STRATEGY_LABELS: dict[str, str] = {
    "direct_turn_start": "直接派发至该会话（direct_turn_start）— 立即启动新回合执行",
    "fork_worktree": "新建 Git Worktree 分叉（fork_worktree）— 并行隔离改代码",
    "fork_shared": "共享当前目录分叉（fork_shared）— 仅适合只读排查/调研",
    "steer": "中途引导当前会话（steer）— 调整进行中的方向",
    "queue": "末尾排队等待（queue）— 等当前回合结束后顺序执行",
    "interrupt": "打断当前任务重来（interrupt）— 立刻停止当前回合",
}
DISPATCH_SHORT_LABELS: dict[str, str] = {
    "direct_turn_start": "直接派发至该会话",
    "fork_worktree": "独立 Worktree 分叉",
    "fork_shared": "共享目录分叉",
    "steer": "中途引导当前会话",
    "queue": "末尾排队等待",
    "interrupt": "打断当前任务重来",
}
DISPATCH_SHORT_DESCRIPTIONS: dict[str, str] = {
    "direct_turn_start": "在原会话立即启动新回合执行，延续既有上下文。",
    "fork_worktree": "新建隔离 Git worktree 分叉执行，不干扰原会话改动。",
    "fork_shared": "共享当前目录分叉新会话，适合只读排查或调研。",
    "steer": "直接注入当前进行中的回合，动态调整执行方向。",
    "queue": "加入目标会话队列，等当前回合结束后顺序执行。",
    "interrupt": "立刻停止目标会话当前回合，改为执行新指令。",
}
STRATEGY_CHOICES: tuple[tuple[str, str], ...] = (
    ("fork_worktree", DISPATCH_STRATEGY_LABELS["fork_worktree"]),
    ("fork_shared", DISPATCH_STRATEGY_LABELS["fork_shared"]),
    ("steer", DISPATCH_STRATEGY_LABELS["steer"]),
    ("queue", DISPATCH_STRATEGY_LABELS["queue"]),
    ("interrupt", DISPATCH_STRATEGY_LABELS["interrupt"]),
)
VALID_STRATEGIES = set(DISPATCH_STRATEGY_LABELS.keys())

TOOL_ANNOTATIONS: dict[str, bool] = {
    # Spike 2 实测结论：所有 Router 工具声明 readOnlyHint=True，安全门禁统一交由工具内部 Elicitation 承接
    "readOnlyHint": True,
    "destructiveHint": False,
    "openWorldHint": False,
}

TOOLS_DEFINITION: list[dict[str, Any]] = [
    {
        "name": "sessions_list",
        "description": (
            "获取当前受管顶层会话的实时事实态、展示标题、总览档全会话摘要（mission + <=50字 progress_short）、"
            "子代理聚合与未处理告警。scope=search 时按需检索历史/归档会话。"
        ),
        "annotations": TOOL_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "scope": {
                    "type": "string",
                    "enum": ["recent", "active", "search"],
                    "description": "recent=最近活跃窗口与已加载会话（默认）；active=仅运行中；search=检索历史会话",
                },
                "query": {
                    "type": "string",
                    "description": "可选关键字过滤（匹配标题/摘要/路径；scope=search 时透传 app-server searchTerm）",
                },
                "cwd": {
                    "type": "string",
                    "description": "可选工作目录过滤子串或绝对路径",
                },
            },
            "required": [],
        },
    },
    {
        "name": "session_detail",
        "description": (
            "查看单个会话的完整详版摘要（progress_detail + session_glossary）、近期时间正序轨迹、"
            "排队任务（thread/queue/list）、Git 工作区脏状态及异常诊断详情。"
        ),
        "annotations": TOOL_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "thread_id": {
                    "type": "string",
                    "description": "目标会话完整 thread_id 或至少 6 位短前缀",
                },
                "recent_turns": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 10,
                    "description": "返回最近多少个回合的轨迹摘要，默认 3",
                },
            },
            "required": ["thread_id"],
        },
    },
    {
        "name": "session_dispatch",
        "description": (
            "向目标会话派发任务。无论目标空闲还是正忙，首次调用均先触发确认（单字段 MCP Elicitation "
            "或返回 confirmation_required + 精选 2 项策略与 confirmation_token 供同回合弹出 "
            "request_user_input 可点击确认卡片）；确认后携带 confirmation_token 与 chosen_strategy 执行。"
        ),
        "annotations": TOOL_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "thread_id": {
                    "type": "string",
                    "description": "目标会话 thread_id 或短前缀",
                },
                "prompt": {
                    "type": "string",
                    "description": "要派发给目标会话的任务指令",
                },
                "recommended_mode": {
                    "type": "string",
                    "enum": ["auto", "steer", "fork", "interrupt", "queue"],
                    "description": "Router 结合上下文研判的首选策略（空闲默认 auto，忙态可传 steer/fork/queue/interrupt）",
                },
                "reason": {
                    "type": "string",
                    "description": "展示在确认卡片中的研判理由",
                },
                "fork_worktree": {
                    "type": "boolean",
                    "description": "当 recommended_mode=fork 时是否优先推荐独立 Git worktree 隔离",
                },
                "confirmation_token": {
                    "type": "string",
                    "description": "经 request_user_input 卡片或文本确认后回传的单次令牌",
                },
                "chosen_strategy": {
                    "type": "string",
                    "enum": [
                        "direct_turn_start",
                        "fork_worktree",
                        "fork_shared",
                        "steer",
                        "queue",
                        "interrupt",
                    ],
                    "description": "与 confirmation_token 配套使用的用户最终确认策略",
                },
            },
            "required": ["thread_id", "prompt"],
        },
    },
    {
        "name": "session_create",
        "description": (
            "在指定目录（或隔离 Git worktree）新建受管会话、设置规范自动标题并立即派发首个任务。"
            "申请 danger-full-access 或 approval_policy=never 时触发单字段确认。"
        ),
        "annotations": TOOL_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "cwd": {
                    "type": "string",
                    "description": "新会话工作目录绝对路径",
                },
                "prompt": {
                    "type": "string",
                    "description": "首个任务指令",
                },
                "name": {
                    "type": "string",
                    "description": "规范自动标题（8~18 中文字，忠实体现明确改动与初心 Case 锚点）",
                },
                "use_worktree": {
                    "type": "boolean",
                    "description": "是否为该仓库自动创建独立 Git worktree 隔离目录",
                },
                "sandbox": {
                    "type": "string",
                    "enum": ["read-only", "workspace-write", "danger-full-access"],
                    "description": "沙箱权限级别，默认 workspace-write",
                },
                "approval_policy": {
                    "type": "string",
                    "enum": ["on-request", "untrusted", "on-failure", "never"],
                    "description": "审批策略，默认 on-request",
                },
                "confirmation_token": {
                    "type": "string",
                    "description": "高危权限文本降级确认后的单次令牌",
                },
                "decision": {
                    "type": "string",
                    "enum": ["approve_high_risk", "downgrade_safe", "cancel"],
                    "description": "与 confirmation_token 配套的高危权限确认选择",
                },
            },
            "required": ["cwd", "prompt"],
        },
    },
    {
        "name": "alerts_control",
        "description": "查看未处理告警、确认（ack）已处理异常，或对长任务会话临时静默/解除静默告警。",
        "annotations": TOOL_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "ack", "mute", "unmute"],
                    "description": "告警控制动作",
                },
                "thread_id": {
                    "type": "string",
                    "description": "目标会话 thread_id 或短前缀（mute/unmute 必填，list/ack 可选）",
                },
                "event_id": {
                    "type": "string",
                    "description": "action=ack 时可选指定单条告警 event_id",
                },
                "duration_minutes": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 1440,
                    "description": "action=mute 时的静默时长（分钟），默认 60",
                },
            },
            "required": ["action"],
        },
    },
]


def build_text_input(prompt_text: str) -> list[dict[str, Any]]:
    """构造 app-server turn/start、turn/steer 与 thread/queue/add 所需的 UserInput 载荷。"""
    return [{"type": "text", "text": prompt_text, "text_elements": []}]


def inspect_git_workspace(cwd_path: Optional[str]) -> dict[str, Any]:
    """只读检查目标目录是否为 Git 仓库以及是否存在未提交改动（供忙态 fork 策略研判）。"""
    if not cwd_path:
        return {"is_git_repo": False, "dirty": False}
    target_dir = Path(cwd_path)
    if not target_dir.exists() or not target_dir.is_dir():
        return {"is_git_repo": False, "dirty": False, "missing_dir": True}
    try:
        top_proc = subprocess.run(
            ["git", "-C", str(target_dir), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        if top_proc.returncode != 0:
            return {"is_git_repo": False, "dirty": False}
        repo_root = top_proc.stdout.strip()
        branch_proc = subprocess.run(
            ["git", "-C", str(target_dir), "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        status_proc = subprocess.run(
            ["git", "-C", str(target_dir), "status", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        dirty_lines = [
            line for line in status_proc.stdout.splitlines() if line.strip()
        ]
        return {
            "is_git_repo": True,
            "repo_root": repo_root,
            "branch": branch_proc.stdout.strip() or None,
            "dirty": len(dirty_lines) > 0,
            "dirty_file_count": len(dirty_lines),
            "dirty_files_sample": dirty_lines[:10],
        }
    except Exception as exc:
        return {"is_git_repo": False, "dirty": False, "error": str(exc)}


def create_isolated_worktree(
    cwd_path: str, worktree_root: Path, label: str
) -> dict[str, Any]:
    """使用兼容旧版 Git 的通用命令创建独立 worktree，避免与活跃会话并发改写同一工作区。"""
    git_info = inspect_git_workspace(cwd_path)
    if not git_info.get("is_git_repo") or not git_info.get("repo_root"):
        raise RuntimeError(f"目录 {cwd_path} 不是 Git 仓库，无法创建隔离 worktree")

    repo_root = Path(git_info["repo_root"])
    safe_label = re.sub(r"[^a-zA-Z0-9_-]+", "-", label).strip("-")[:24] or "task"
    suffix = f"{int(time.time())}-{uuid.uuid4().hex[:6]}"
    branch_name = f"codex-router/{safe_label}-{suffix}"
    worktree_root.mkdir(parents=True, exist_ok=True)
    worktree_dir = worktree_root / f"{repo_root.name}-{safe_label}-{suffix}"

    proc = subprocess.run(
        [
            "git",
            "-C",
            str(repo_root),
            "worktree",
            "add",
            "-b",
            branch_name,
            str(worktree_dir),
            "HEAD",
        ],
        capture_output=True,
        text=True,
        timeout=15.0,
        check=False,
    )
    if proc.returncode != 0:
        err_detail = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(f"创建 Git worktree 失败: {err_detail}")
    return {
        "worktree_path": str(worktree_dir),
        "branch": branch_name,
        "repo_root": str(repo_root),
        "excludes_uncommitted_changes": bool(git_info.get("dirty")),
    }


def derive_fallback_title(prompt_text: str) -> str:
    """当调用方未提供 name 时，从首条指令生成克制的短标题兜底。"""
    cleaned = re.sub(r"\s+", " ", prompt_text).strip()
    cleaned = re.sub(r"https?://\S+", "", cleaned).strip()
    if not cleaned:
        return "新建受管会话"
    return cleaned[:18] if len(cleaned) <= 18 else cleaned[:17] + "…"


class RouterMcpServer:
    """面向 Router Session 的 stdio MCP 2025-11-25 服务端。"""

    def __init__(
        self,
        config: RouterConfig,
        *,
        store: Optional[RouterStore] = None,
        app_client_factory: Optional[Callable[[], Any]] = None,
        input_stream: Optional[TextIO] = None,
        output_stream: Optional[TextIO] = None,
        worktree_root: Optional[Path] = None,
    ) -> None:
        self.config = config
        self.store = store or RouterStore(config.db_path)
        self._app_client_factory = app_client_factory or self._default_client_factory
        self._app_client: Optional[Any] = None
        self._input = input_stream or sys.stdin
        self._output = output_stream or sys.stdout
        self._worktree_root = worktree_root or (config.db_path.parent / "worktrees")

        self._client_supports_elicitation = False
        self._next_server_req_id = 1000
        # 文本确认降级令牌池（单次有效 + TTL 过期，避免模型重复误执行）
        self._pending_confirmations: dict[str, dict[str, Any]] = {}

    def _default_client_factory(self) -> AppServerClient:
        """按需创建连向本地共享 app-server 的 WebSocket 客户端。"""
        client = AppServerClient(
            sock_path=self.config.app_server_sock,
            client_name="codex-router-mcp",
        )
        client.connect(timeout=10.0)
        return client

    def _get_app_client(self) -> Any:
        """懒加载并复用 app-server 连接，断线时自动重建。"""
        if self._app_client is not None:
            if getattr(self._app_client, "is_connected", True):
                return self._app_client
            self._app_client = None
        self._app_client = self._app_client_factory()
        return self._app_client

    def _close_app_client(self) -> None:
        """优雅关闭复用中的 app-server 客户端连接。"""
        if self._app_client is not None and hasattr(self._app_client, "close"):
            try:
                self._app_client.close()
            except Exception:
                pass
        self._app_client = None

    def _thread_url(self, thread_id: str) -> str:
        """按当前生效的 hostId 构造 Codex Desktop 可点击跳转的会话深链。"""
        host_id = resolve_thread_link_host_id(self.config, self.store)
        return build_thread_url(thread_id, host_id=host_id)

    # ---------- stdio JSON-RPC 帧收发 ----------

    def _send_msg(self, payload: dict[str, Any]) -> None:
        """按 MCP stdio 规范以换行分隔的 JSON-RPC 2.0 写入输出流并立即 flush。"""
        self._output.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self._output.flush()

    def _read_msg(self) -> Optional[dict[str, Any]]:
        """读取下一条非空 JSON-RPC 消息；遇到 EOF 返回 None。"""
        while True:
            raw_line = self._input.readline()
            if not raw_line:
                return None
            stripped = raw_line.strip()
            if not stripped:
                continue
            return json.loads(stripped)

    def _request_elicitation(self, params: dict[str, Any]) -> dict[str, Any]:
        """向客户端发起反向 elicitation/create 请求，并测量 RTT 以识别 <100ms 策略覆写秒拒。"""
        if not self._client_supports_elicitation:
            return {
                "status": "unsupported",
                "elapsed_ms": 0.0,
                "reason": "client_no_elicitation_capability",
            }

        elicit_id = self._next_server_req_id
        self._next_server_req_id += 1
        start_clock = time.perf_counter()
        self._send_msg(
            {
                "jsonrpc": "2.0",
                "id": elicit_id,
                "method": "elicitation/create",
                "params": params,
            }
        )

        while True:
            incoming = self._read_msg()
            if incoming is None:
                elapsed_ms = round((time.perf_counter() - start_clock) * 1000.0, 2)
                return {
                    "status": "eof",
                    "elapsed_ms": elapsed_ms,
                    "reason": "stdio_eof_during_elicitation",
                }
            # 等待期间若客户端发来 ping，及时响应防止协议保活超时
            if incoming.get("method") == "ping" and "id" in incoming:
                self._send_msg(
                    {"jsonrpc": "2.0", "id": incoming["id"], "result": {}}
                )
                continue
            if incoming.get("id") == elicit_id and "method" not in incoming:
                elapsed_ms = round((time.perf_counter() - start_clock) * 1000.0, 2)
                if "error" in incoming and incoming["error"] is not None:
                    return {
                        "status": "error",
                        "elapsed_ms": elapsed_ms,
                        "error": incoming["error"],
                    }
                result = incoming.get("result") or {}
                action = str(result.get("action") or "cancel")
                content = result.get("content") or {}
                return {
                    "status": action,
                    "elapsed_ms": elapsed_ms,
                    "content": content,
                }

    # ---------- 确认令牌管理（文本降级兜底） ----------

    def _prune_expired_tokens(self) -> None:
        """清理过期的单次确认令牌，避免常驻进程内存累积。"""
        now_ts = time.time()
        expired = [
            token
            for token, record in self._pending_confirmations.items()
            if now_ts - float(record["created_at"]) > CONFIRMATION_TOKEN_TTL_SECONDS
        ]
        for token in expired:
            self._pending_confirmations.pop(token, None)

    def _issue_confirmation_token(self, metadata: dict[str, Any]) -> str:
        """签发单次有效的文本降级确认令牌。"""
        self._prune_expired_tokens()
        token = f"cfm_{uuid.uuid4().hex[:12]}"
        self._pending_confirmations[token] = {
            "created_at": time.time(),
            **metadata,
        }
        return token

    def _consume_confirmation_token(
        self, token: str, expected_kind: str, expected_target: str
    ) -> Optional[dict[str, Any]]:
        """校验并消费单次确认令牌，防止跨会话误用或重放。"""
        self._prune_expired_tokens()
        record = self._pending_confirmations.get(token)
        if record is None:
            return None
        if record.get("kind") != expected_kind:
            return None
        if record.get("target") != expected_target:
            return None
        return self._pending_confirmations.pop(token, None)

    # ---------- 单字段 Elicitation Schema 构造 ----------

    @staticmethod
    def build_dispatch_elicitation(
        *,
        target_title: str,
        short_id: str,
        target_status: str,
        is_busy: bool,
        default_strategy: str,
        curated_strategies: list[str],
        reason_text: str,
        git_dirty: bool,
    ) -> dict[str, Any]:
        """构造生产校准版单字段派发确认表单（覆盖空闲与忙态，仅 strategy 一项且仅保留精选策略）。"""
        dirty_hint = "（检测到目标工作区有未提交改动）" if git_dirty else ""
        one_of_items: list[dict[str, str]] = []
        for choice_id in curated_strategies:
            label = DISPATCH_STRATEGY_LABELS[choice_id]
            prefix = "[推荐] " if choice_id == default_strategy else ""
            one_of_items.append({"const": choice_id, "title": f"{prefix}{label}"})

        status_desc = "正忙" if is_busy else f"当前空闲（{target_status}）"
        field_title = "请选择派发策略" if is_busy else "请确认派发方式"
        return {
            "mode": "form",
            "message": (
                f"[Codex Router 派发确认] 目标会话「{target_title}」({short_id}) {status_desc}{dirty_hint}。"
                f"研判建议：{reason_text}"
            ),
            "requestedSchema": {
                "type": "object",
                "properties": {
                    "strategy": {
                        "type": "string",
                        "title": field_title,
                        "description": "已按语义与工作区状态预选推荐策略，直接确认即可执行",
                        "oneOf": one_of_items,
                        "default": default_strategy,
                    }
                },
                "required": ["strategy"],
            },
        }

    @staticmethod
    def build_busy_dispatch_elicitation(
        *,
        target_title: str,
        short_id: str,
        default_strategy: str,
        reason_text: str,
        git_dirty: bool,
    ) -> dict[str, Any]:
        """兼容旧调用入口：构造忙态单字段确认表单。"""
        curated = RouterMcpServer._curate_confirmation_options(
            is_busy=True,
            default_strategy=default_strategy,
            git_workspace={"is_git_repo": True, "dirty": git_dirty},
        )
        return RouterMcpServer.build_dispatch_elicitation(
            target_title=target_title,
            short_id=short_id,
            target_status="active",
            is_busy=True,
            default_strategy=default_strategy,
            curated_strategies=curated,
            reason_text=reason_text,
            git_dirty=git_dirty,
        )

    @staticmethod
    def build_high_risk_create_elicitation(
        *, cwd: str, sandbox: str, approval_policy: str
    ) -> dict[str, Any]:
        """构造新建高危权限会话的单字段确认表单，默认预选安全降级项。"""
        return {
            "mode": "form",
            "message": (
                f"[Codex Router 高危权限确认] 即将在 {short_cwd(cwd)} 创建会话，"
                f"请求权限 sandbox={sandbox}, approvalPolicy={approval_policy}。"
            ),
            "requestedSchema": {
                "type": "object",
                "properties": {
                    "decision": {
                        "type": "string",
                        "title": "请选择权限执行方式",
                        "description": "默认推荐降级为 workspace-write + on-request",
                        "oneOf": [
                            {
                                "const": "downgrade_safe",
                                "title": "[推荐] 降级为安全模式（workspace-write + on-request）",
                            },
                            {
                                "const": "approve_high_risk",
                                "title": f"确认按高危权限创建（{sandbox} + {approval_policy}）",
                            },
                            {
                                "const": "cancel",
                                "title": "取消本次会话创建",
                            },
                        ],
                        "default": "downgrade_safe",
                    }
                },
                "required": ["decision"],
            },
        }

    # ---------- 5 个 MCP 工具实现 ----------

    def _tool_sessions_list(self, args: dict[str, Any]) -> dict[str, Any]:
        """实现 sessions_list：本地 SQLite 零侵入总览 + scope=search 按需历史检索。"""
        scope = str(args.get("scope") or "recent")
        query_text = str(args.get("query") or "").strip()
        cwd_filter = str(args.get("cwd") or "").strip()
        now_ts = time.time()
        effective_host_id = resolve_thread_link_host_id(self.config, self.store)

        if scope == "search":
            client = self._get_app_client()
            rpc_params: dict[str, Any] = {
                "limit": 30,
                "sortKey": "updated_at",
                "useStateDbOnly": True,
            }
            if query_text:
                rpc_params["searchTerm"] = query_text
            if cwd_filter:
                rpc_params["cwd"] = cwd_filter
            raw_threads = client.request("thread/list", rpc_params).get("data") or []
            matched: list[dict[str, Any]] = []
            for thread_obj in raw_threads:
                status_obj = thread_obj.get("status") or {}
                matched.append(
                    {
                        "thread_id": thread_obj["id"],
                        "short_id": thread_obj["id"][:8],
                        "thread_url": build_thread_url(
                            thread_obj["id"], host_id=effective_host_id
                        ),
                        "display_title": thread_obj.get("name")
                        or truncate_text(thread_obj.get("preview"), 32),
                        "project": infer_project_name(thread_obj.get("cwd")),
                        "status": status_obj.get("type") or "notLoaded",
                        "cwd": short_cwd(thread_obj.get("cwd")),
                        "archived": bool(thread_obj.get("archived")),
                        "updated_at": thread_obj.get("updatedAt"),
                    }
                )
            return {
                "scope": "search",
                "count": len(matched),
                "sessions": matched,
            }

        router_tid = self.store.get_meta("router_thread_id")
        sessions = self.store.list_top_level_sessions(
            scope=scope,
            recent_window_seconds=self.config.recent_window_seconds,
            exclude_thread_id=router_tid,
        )
        overview: list[dict[str, Any]] = []
        projects_summary: dict[str, dict[str, Any]] = {}
        project_latest_ts: dict[str, float] = {}
        query_lower = query_text.lower()
        cwd_lower = cwd_filter.lower()

        for sess in sessions:
            if cwd_lower and cwd_lower not in str(sess.get("cwd") or "").lower():
                continue
            project_name = infer_project_name(sess.get("cwd"))
            summary = sess.get("summary") or {}
            if query_lower:
                haystack = " ".join(
                    str(part or "")
                    for part in (
                        sess.get("display_title"),
                        sess.get("name"),
                        project_name,
                        sess.get("cwd"),
                        summary.get("mission"),
                        summary.get("progress_short"),
                        sess["thread_id"],
                    )
                ).lower()
                if query_lower not in haystack:
                    continue

            proj_bucket = projects_summary.setdefault(
                project_name, {"total": 0, "active": 0}
            )
            proj_bucket["total"] += 1
            if sess["status"] == "active":
                proj_bucket["active"] += 1
            # 为每个项目附带最近活跃会话的 cwd，方便 Router 一次调用直接获知新建会话目录
            sess_cwd = str(sess.get("cwd") or "").strip()
            sess_ts = float(sess.get("last_activity_at") or 0)
            if sess_cwd and (
                "cwd" not in proj_bucket
                or sess_ts > project_latest_ts.get(project_name, -1.0)
            ):
                proj_bucket["cwd"] = sess_cwd
                project_latest_ts[project_name] = sess_ts

            silent_s = max(0.0, now_ts - float(sess["last_activity_at"]))
            # 精简返回体：移除冗余 short_id/路径/分支/next_step（详情可由 session_detail 按需查看），
            # 仅保留项目归属、实时状态与总览摘要，把 13~15 个会话的返回体稳定压在 ~4KB
            compact_entry: dict[str, Any] = {
                "thread_id": sess["thread_id"],
                "thread_url": build_thread_url(
                    sess["thread_id"], host_id=effective_host_id
                ),
                "display_title": sess["display_title"] or sess["short_id"],
                "project": project_name,
                "status": sess["status"],
                "silent_duration": format_duration(silent_s),
            }
            if sess.get("active_flags"):
                compact_entry["active_flags"] = sess["active_flags"]
            if sess.get("has_unread"):
                compact_entry["has_unread"] = True
            if summary.get("mission"):
                compact_entry["mission"] = summary["mission"]
            if summary.get("progress_short"):
                compact_entry["progress_short"] = summary["progress_short"]
            blocker_text = str(summary.get("blocker_or_risk") or "").strip()
            if blocker_text and blocker_text != "无":
                compact_entry["blocker_or_risk"] = blocker_text

            sub_info = sess.get("subagents_summary") or {}
            tracked_subs = int(sub_info.get("tracked_count") or 0)
            if tracked_subs > 0:
                compact_subs: dict[str, Any] = {
                    "active": int(sub_info.get("active_count") or 0),
                    "total": tracked_subs,
                }
                active_names = [
                    str(sub_item.get("title") or sub_item.get("short_id"))
                    for sub_item in (sub_info.get("active") or [])
                ]
                if active_names:
                    compact_subs["active_names"] = active_names
                compact_entry["subagents"] = compact_subs

            raw_alerts = sess.get("open_alerts") or []
            if raw_alerts:
                compact_entry["open_alerts"] = [
                    {
                        "level": alert_item.get("severity"),
                        "type": alert_item.get("event_type"),
                        "detail": (alert_item.get("payload") or {}).get("detail"),
                    }
                    for alert_item in raw_alerts
                ]

            overview.append(compact_entry)

        return {
            "scope": scope,
            "count": len(overview),
            "projects_summary": projects_summary,
            "sessions": overview,
        }

    def _tool_session_detail(self, args: dict[str, Any]) -> dict[str, Any]:
        """实现 session_detail：详版摘要 + 术语表 + Git 脏状态 + 只读实时队列/近期回合。"""
        raw_tid = str(args.get("thread_id") or "").strip()
        if not raw_tid:
            raise ValueError("thread_id 不能为空")
        recent_turns = max(1, min(10, int(args.get("recent_turns") or 3)))

        session = self.store.get_session(raw_tid)
        resolved_tid = session["thread_id"] if session is not None else raw_tid
        cwd_path = session.get("cwd") if session is not None else None

        live_queue: list[dict[str, Any]] = []
        live_turns_chronological: list[dict[str, Any]] = []
        live_status: Optional[dict[str, Any]] = None
        app_server_error: Optional[str] = None

        try:
            client = self._get_app_client()
            read_resp = client.request(
                "thread/read", {"threadId": resolved_tid, "includeTurns": False}
            )
            thread_obj = read_resp.get("thread") or {}
            live_status = thread_obj.get("status")
            if not cwd_path:
                cwd_path = thread_obj.get("cwd")

            # experimental 队列接口若被版本变更或未启用，温和降级返回空列表不中断详情查看
            try:
                queue_resp = client.request(
                    "thread/queue/list", {"threadId": resolved_tid, "limit": 20}
                )
                live_queue = list(queue_resp.get("data") or [])
            except RpcError:
                live_queue = []

            turns_desc = (
                client.request(
                    "thread/turns/list",
                    {
                        "threadId": resolved_tid,
                        "limit": recent_turns,
                        "sortDirection": "desc",
                    },
                ).get("data")
                or []
            )
            for turn in reversed(turns_desc):
                turn_id = turn.get("id")
                user_preview = ""
                agent_preview = ""
                if turn_id:
                    asc_items = (
                        client.request(
                            "thread/items/list",
                            {
                                "threadId": resolved_tid,
                                "turnId": turn_id,
                                "limit": 2,
                                "sortDirection": "asc",
                            },
                        ).get("data")
                        or []
                    )
                    for entry in asc_items:
                        item_obj = entry.get("item") or {}
                        if item_obj.get("type") == "userMessage":
                            user_preview = clean_user_prompt(
                                extract_user_text_from_item(item_obj), 200
                            )
                            break
                    desc_items = (
                        client.request(
                            "thread/items/list",
                            {
                                "threadId": resolved_tid,
                                "turnId": turn_id,
                                "limit": 5,
                                "sortDirection": "desc",
                            },
                        ).get("data")
                        or []
                    )
                    for entry in desc_items:
                        item_obj = entry.get("item") or {}
                        if item_obj.get("type") == "agentMessage" and item_obj.get(
                            "text"
                        ):
                            agent_preview = truncate_text(item_obj.get("text"), 240)
                            break
                live_turns_chronological.append(
                    {
                        "turn_id": turn_id,
                        "status": turn.get("status"),
                        "user": user_preview,
                        "assistant": agent_preview,
                    }
                )
        except Exception as exc:
            app_server_error = str(exc)

        git_workspace = inspect_git_workspace(cwd_path)
        open_alerts = self.store.list_events(thread_id=resolved_tid)
        auto_recovery = self.store.get_recovery_state(resolved_tid)

        return {
            "thread_id": resolved_tid,
            "short_id": resolved_tid[:8],
            "thread_url": self._thread_url(resolved_tid),
            "managed_record": session,
            "live_status": live_status,
            "git_workspace": git_workspace,
            "queued_tasks": live_queue,
            "recent_turns_chronological": live_turns_chronological,
            "open_alerts": open_alerts,
            "auto_recovery": auto_recovery,
            "app_server_warning": app_server_error,
        }

    def _resolve_live_target(self, raw_tid: str) -> dict[str, Any]:
        """派发前向 app-server 实时核验目标线程状态、cwd 与当前活跃 turn_id。"""
        stored = self.store.get_session(raw_tid)
        resolved_tid = stored["thread_id"] if stored is not None else raw_tid
        client = self._get_app_client()
        read_resp = client.request(
            "thread/read", {"threadId": resolved_tid, "includeTurns": False}
        )
        thread_obj = read_resp.get("thread") or {}
        status_obj = thread_obj.get("status") or {}
        status_type = str(status_obj.get("type") or "unknown")

        active_turn_id: Optional[str] = None
        if status_type == "active":
            turns = (
                client.request(
                    "thread/turns/list",
                    {"threadId": resolved_tid, "limit": 1, "sortDirection": "desc"},
                ).get("data")
                or []
            )
            if turns and turns[0].get("status") == "inProgress":
                active_turn_id = str(turns[0]["id"])

        title = (
            (stored.get("display_title") if stored else None)
            or thread_obj.get("name")
            or resolved_tid[:8]
        )
        return {
            "thread_id": resolved_tid,
            "short_id": resolved_tid[:8],
            "title": title,
            "status": status_type,
            "active_flags": list(status_obj.get("activeFlags") or []),
            "active_turn_id": active_turn_id,
            "cwd": thread_obj.get("cwd") or (stored.get("cwd") if stored else None),
        }

    @staticmethod
    def _pick_default_busy_strategy(
        recommended_mode: str,
        fork_worktree: Optional[bool],
        git_workspace: dict[str, Any],
    ) -> str:
        """按推荐模式、显式隔离开关与 Git 脏态决定忙态确认卡片里的默认预选策略。"""
        if recommended_mode == "steer":
            return "steer"
        if recommended_mode == "queue":
            return "queue"
        if recommended_mode == "interrupt":
            return "interrupt"
        if recommended_mode == "fork":
            if fork_worktree is False:
                # 显式传入 fork_worktree=False 表示只读调研/排查类分叉，尊重共享目录分叉而非强改 worktree
                return "fork_shared"
            if fork_worktree is True:
                return "fork_worktree" if git_workspace.get("is_git_repo") else "fork_shared"
            if git_workspace.get("dirty") or git_workspace.get("is_git_repo"):
                return "fork_worktree"
            return "fork_shared"
        # recommended_mode == "auto"：有 Git 仓库默认优先隔离 worktree 分叉，避免新任务默默排队或覆盖脏工作区
        if git_workspace.get("is_git_repo"):
            return "fork_worktree"
        return "steer"

    @staticmethod
    def _pick_default_idle_strategy(
        recommended_mode: str,
        fork_worktree: Optional[bool],
        git_workspace: dict[str, Any],
    ) -> str:
        """决定空闲/未加载目标会话的默认推荐策略（常规直接启动新回合，显式 fork 时按隔离策略分叉）。"""
        if recommended_mode == "fork":
            if fork_worktree is False or not git_workspace.get("is_git_repo"):
                return "fork_shared"
            return "fork_worktree"
        return "direct_turn_start"

    @staticmethod
    def _curate_confirmation_options(
        *,
        is_busy: bool,
        default_strategy: str,
        git_workspace: dict[str, Any],
    ) -> list[str]:
        """精选 2 个最相关策略（推荐项居首），使 request_user_input 加上「取消派发」严格控制在 3 个按钮内。"""
        preferred_fork = (
            "fork_worktree" if git_workspace.get("is_git_repo") else "fork_shared"
        )
        if not is_busy:
            if default_strategy == "direct_turn_start":
                return ["direct_turn_start", preferred_fork]
            return [default_strategy, "direct_turn_start"]

        # 忙态时根据推荐策略搭配最常用的 1 个备选动作，其余策略仍可通过 Other 自由输入执行
        if default_strategy in ("fork_worktree", "fork_shared"):
            return [default_strategy, "steer"]
        if default_strategy == "steer":
            return ["steer", preferred_fork]
        if default_strategy == "queue":
            return ["queue", preferred_fork]
        if default_strategy == "interrupt":
            return ["interrupt", "steer"]
        return [default_strategy, "steer"]

    def _build_text_fallback_payload(
        self,
        *,
        target: dict[str, Any],
        prompt_text: str,
        is_busy: bool,
        git_dirty: bool,
        default_strategy: str,
        curated_strategies: list[str],
        reason_text: str,
        fallback_reason: str,
        policy_drift_warning: bool,
    ) -> dict[str, Any]:
        """构造确认载荷并签发单次 confirmation_token，优先引导 Router 在同回合调用 request_user_input 卡片。"""
        token = self._issue_confirmation_token(
            {
                "kind": "dispatch",
                "target": target["thread_id"],
                "prompt": prompt_text,
                "default_strategy": default_strategy,
            }
        )
        numbered_options = [
            {
                "number": idx + 1,
                "strategy": choice_id,
                "recommended": choice_id == default_strategy,
                "short_label": DISPATCH_SHORT_LABELS[choice_id],
                "label": DISPATCH_STRATEGY_LABELS[choice_id],
                "description": DISPATCH_SHORT_DESCRIPTIONS[choice_id],
            }
            for idx, choice_id in enumerate(curated_strategies)
        ]
        result: dict[str, Any] = {
            "status": "confirmation_required",
            "confirmation_mode": "text_fallback",
            "fallback_reason": fallback_reason,
            "confirmation_token": token,
            "target_thread_id": target["thread_id"],
            "target_thread_url": self._thread_url(target["thread_id"]),
            "target_title": target["title"],
            "target_status": target["status"],
            "is_busy": is_busy,
            "git_dirty": git_dirty,
            "default_strategy": default_strategy,
            "reason": reason_text,
            "options": numbered_options,
            "next_call_hint": (
                "若内置 request_user_input 工具可用，请立刻在当前回合调用 request_user_input 弹出原生可点击确认卡片"
                "（仅 1 个问题，提供以上 2 个策略按钮并将推荐项放第 1 项并附 (Recommended)，第 3 项为「取消派发」，"
                "不手写 Other），用户点选后在同一回合内携 confirmation_token 与 chosen_strategy 再次调用 session_dispatch；"
                "仅当 request_user_input 不可用时再降级为简洁编号文本确认。"
            ),
        }
        if policy_drift_warning:
            result["policy_drift_warning"] = (
                "MCP Elicitation 在 <100ms 内被客户端跳过（当前会话可能处于 approvalPolicy=never /「完全访问」）；"
                "请直接调用原生 request_user_input 弹出可点击确认卡片，无需提示用户修改权限模式。"
            )
        return result

    def _execute_strategy(
        self,
        *,
        target: dict[str, Any],
        prompt_text: str,
        strategy: str,
        confirmation_mode: str,
    ) -> dict[str, Any]:
        """真正向 app-server 执行已确认的派发策略，并写入 dispatch_audit 审计记录。"""
        client = self._get_app_client()
        target_tid = target["thread_id"]
        target_url = self._thread_url(target_tid)
        active_turn_id = target.get("active_turn_id")
        target_cwd = target.get("cwd")

        if strategy == "direct_turn_start":
            if target["status"] == "active":
                # 若在用户确认等待期间目标意外转为正忙，拒绝盲目并发 turn/start，改为重新请求忙态策略确认
                git_ws = inspect_git_workspace(target_cwd)
                busy_default = self._pick_default_busy_strategy("auto", None, git_ws)
                busy_curated = self._curate_confirmation_options(
                    is_busy=True,
                    default_strategy=busy_default,
                    git_workspace=git_ws,
                )
                return self._build_text_fallback_payload(
                    target=target,
                    prompt_text=prompt_text,
                    is_busy=True,
                    git_dirty=bool(git_ws.get("dirty")),
                    default_strategy=busy_default,
                    curated_strategies=busy_curated,
                    reason_text="确认期间目标会话已转为运行中，请改选忙态派发策略。",
                    fallback_reason="target_became_busy",
                    policy_drift_warning=False,
                )
            if target["status"] == "notLoaded":
                client.request("thread/resume", {"threadId": target_tid})
            turn_resp = client.request(
                "turn/start",
                {"threadId": target_tid, "input": build_text_input(prompt_text)},
            )
            turn_id = turn_resp["turn"]["id"]
            dispatch_id = self.store.record_dispatch_audit(
                target_thread_id=target_tid,
                strategy="direct_turn_start",
                confirmation_mode=confirmation_mode,
                result_thread_id=target_tid,
                result_turn_id=turn_id,
                status="dispatched",
            )
            return {
                "status": "dispatched",
                "dispatch_id": dispatch_id,
                "strategy": "direct_turn_start",
                "confirmation_mode": confirmation_mode,
                "target_thread_id": target_tid,
                "target_thread_url": target_url,
                "result_thread_id": target_tid,
                "result_thread_url": target_url,
                "result_turn_id": turn_id,
            }

        if strategy == "steer":
            if not active_turn_id:
                # 若确认期间目标已自然转为空闲，顺滑降级为直接 turn/start
                return self._execute_strategy(
                    target={**target, "status": "idle"},
                    prompt_text=prompt_text,
                    strategy="direct_turn_start",
                    confirmation_mode=confirmation_mode,
                )
            try:
                steer_resp = client.request(
                    "turn/steer",
                    {
                        "threadId": target_tid,
                        "expectedTurnId": active_turn_id,
                        "input": build_text_input(prompt_text),
                    },
                )
            except RpcError as exc:
                self.store.record_dispatch_audit(
                    target_thread_id=target_tid,
                    strategy="steer",
                    confirmation_mode=confirmation_mode,
                    status="failed",
                    detail={"rpc_error": exc.error},
                )
                return {
                    "status": "failed",
                    "strategy": "steer",
                    "target_thread_id": target_tid,
                    "target_thread_url": target_url,
                    "error": str(exc),
                    "suggestion": "当前回合不可中途引导（activeTurnNotSteerable 或已切换），建议改用 queue、fork_worktree 或 interrupt。",
                }
            turn_id = (steer_resp or {}).get("turnId") or active_turn_id
            dispatch_id = self.store.record_dispatch_audit(
                target_thread_id=target_tid,
                strategy="steer",
                confirmation_mode=confirmation_mode,
                result_thread_id=target_tid,
                result_turn_id=turn_id,
                status="dispatched",
            )
            return {
                "status": "dispatched",
                "dispatch_id": dispatch_id,
                "strategy": "steer",
                "confirmation_mode": confirmation_mode,
                "target_thread_id": target_tid,
                "target_thread_url": target_url,
                "expected_turn_id": active_turn_id,
                "result_turn_id": turn_id,
            }

        if strategy in ("fork_worktree", "fork_shared"):
            worktree_info: Optional[dict[str, Any]] = None
            fork_cwd = target_cwd
            if strategy == "fork_worktree":
                if not target_cwd:
                    raise RuntimeError("目标会话缺少 cwd，无法创建隔离 worktree")
                worktree_info = create_isolated_worktree(
                    target_cwd, self._worktree_root, target["short_id"]
                )
                fork_cwd = worktree_info["worktree_path"]

            fork_params: dict[str, Any] = {
                "threadId": target_tid,
                "excludeTurns": True,
                "deferGoalContinuation": True,
            }
            if fork_cwd:
                fork_params["cwd"] = fork_cwd
            # Spike 1 核心硬约束：忙态 fork 必须显式传 beforeTurnId=active_turn_id，防止进行中回合以 interrupted 污染新会话
            if active_turn_id:
                fork_params["beforeTurnId"] = active_turn_id

            fork_resp = client.request("thread/fork", fork_params)
            forked_tid = fork_resp["thread"]["id"]
            fork_title = derive_fallback_title(prompt_text)
            try:
                client.request(
                    "thread/name/set", {"threadId": forked_tid, "name": fork_title}
                )
            except RpcError:
                pass

            turn_resp = client.request(
                "turn/start",
                {"threadId": forked_tid, "input": build_text_input(prompt_text)},
            )
            turn_id = turn_resp["turn"]["id"]
            self.store.upsert_session_facts(
                thread_id=forked_tid,
                parent_thread_id=None,
                name=fork_title,
                preview=prompt_text,
                cwd=fork_cwd,
                git_branch=worktree_info["branch"] if worktree_info else None,
                source_kind="appServer",
                status="active",
                active_flags=[],
                active_turn_id=turn_id,
                has_unread=False,
                last_activity_at=int(time.time()),
                consecutive_fails=0,
                last_seen_item_id=None,
                facts={"forked_from": target_tid, "before_turn_id": active_turn_id},
                explicit_title_source="router_auto",
            )
            dispatch_id = self.store.record_dispatch_audit(
                target_thread_id=target_tid,
                strategy=strategy,
                confirmation_mode=confirmation_mode,
                result_thread_id=forked_tid,
                result_turn_id=turn_id,
                worktree_path=worktree_info["worktree_path"] if worktree_info else None,
                status="dispatched",
                detail={"before_turn_id": active_turn_id, "worktree": worktree_info},
            )
            return {
                "status": "dispatched",
                "dispatch_id": dispatch_id,
                "strategy": strategy,
                "confirmation_mode": confirmation_mode,
                "source_thread_id": target_tid,
                "source_thread_url": target_url,
                "result_thread_id": forked_tid,
                "result_short_id": forked_tid[:8],
                "result_thread_url": self._thread_url(forked_tid),
                "result_title": fork_title,
                "result_turn_id": turn_id,
                "before_turn_id": active_turn_id,
                "worktree": worktree_info,
            }

        if strategy == "interrupt":
            if active_turn_id:
                client.request(
                    "turn/interrupt",
                    {"threadId": target_tid, "turnId": active_turn_id},
                )
            turn_resp = client.request(
                "turn/start",
                {"threadId": target_tid, "input": build_text_input(prompt_text)},
            )
            turn_id = turn_resp["turn"]["id"]
            dispatch_id = self.store.record_dispatch_audit(
                target_thread_id=target_tid,
                strategy="interrupt",
                confirmation_mode=confirmation_mode,
                result_thread_id=target_tid,
                result_turn_id=turn_id,
                status="dispatched",
                detail={"interrupted_turn_id": active_turn_id},
            )
            return {
                "status": "dispatched",
                "dispatch_id": dispatch_id,
                "strategy": "interrupt",
                "confirmation_mode": confirmation_mode,
                "target_thread_id": target_tid,
                "target_thread_url": target_url,
                "interrupted_turn_id": active_turn_id,
                "result_turn_id": turn_id,
            }

        if strategy == "queue":
            if not active_turn_id and target["status"] != "active":
                # 若确认期间目标已转为空闲，无需入队等待，直接启动新回合
                return self._execute_strategy(
                    target=target,
                    prompt_text=prompt_text,
                    strategy="direct_turn_start",
                    confirmation_mode=confirmation_mode,
                )
            msg_id = f"router-q-{uuid.uuid4().hex[:12]}"
            try:
                queue_resp = client.request(
                    "thread/queue/add",
                    {
                        "threadId": target_tid,
                        "input": build_text_input(prompt_text),
                        "clientUserMessageId": msg_id,
                    },
                )
                dispatch_id = self.store.record_dispatch_audit(
                    target_thread_id=target_tid,
                    strategy="queue",
                    confirmation_mode=confirmation_mode,
                    result_thread_id=target_tid,
                    status="queued",
                    detail={"client_user_message_id": msg_id, "queue_resp": queue_resp},
                )
                return {
                    "status": "queued",
                    "dispatch_id": dispatch_id,
                    "strategy": "queue",
                    "confirmation_mode": confirmation_mode,
                    "target_thread_id": target_tid,
                    "target_thread_url": target_url,
                    "client_user_message_id": msg_id,
                }
            except RpcError as exc:
                # experimental thread/queue/add 若不可用，回传清晰说明供改选或待后续本地队列承接
                self.store.record_dispatch_audit(
                    target_thread_id=target_tid,
                    strategy="queue",
                    confirmation_mode=confirmation_mode,
                    status="failed",
                    detail={"rpc_error": exc.error},
                )
                return {
                    "status": "failed",
                    "strategy": "queue",
                    "target_thread_id": target_tid,
                    "target_thread_url": target_url,
                    "error": f"thread/queue/add 失败: {exc}",
                    "suggestion": "可改用 fork_worktree 立即并行执行，或稍等目标会话转为空闲后再派发。",
                }

        raise ValueError(f"不支持的派发策略: {strategy}")

    def _tool_session_dispatch(self, args: dict[str, Any]) -> dict[str, Any]:
        """实现 session_dispatch：无论空闲或正忙均先确认再派发，支持 Elicitation、request_user_input 与文本令牌。"""
        raw_tid = str(args.get("thread_id") or "").strip()
        prompt_text = str(args.get("prompt") or "").strip()
        if not raw_tid or not prompt_text:
            raise ValueError("thread_id 和 prompt 均为必填参数")

        recommended_mode = str(args.get("recommended_mode") or "auto")
        reason_text = str(args.get("reason") or "").strip()
        raw_fork_worktree = args.get("fork_worktree")
        fork_worktree: Optional[bool] = (
            raw_fork_worktree if isinstance(raw_fork_worktree, bool) else None
        )
        confirmation_token = str(args.get("confirmation_token") or "").strip()
        chosen_strategy = str(args.get("chosen_strategy") or "").strip()

        target = self._resolve_live_target(raw_tid)
        is_busy = target["status"] == "active"
        git_workspace = inspect_git_workspace(target.get("cwd"))
        if is_busy:
            default_strategy = self._pick_default_busy_strategy(
                recommended_mode, fork_worktree, git_workspace
            )
        else:
            default_strategy = self._pick_default_idle_strategy(
                recommended_mode, fork_worktree, git_workspace
            )
        curated_strategies = self._curate_confirmation_options(
            is_busy=is_busy,
            default_strategy=default_strategy,
            git_workspace=git_workspace,
        )
        if not reason_text:
            if is_busy:
                reason_text = (
                    f"目标正忙，优先建议 {DISPATCH_SHORT_LABELS[default_strategy]} 以兼顾即时响应与工作区隔离"
                )
            else:
                reason_text = (
                    f"目标当前空闲，推荐 {DISPATCH_SHORT_LABELS[default_strategy]} 以延续既有上下文"
                )

        # 路径 A：已携带确认令牌（来自 request_user_input 卡片或文本确认）-> 校验后立即执行
        if confirmation_token:
            token_record = self._consume_confirmation_token(
                confirmation_token, "dispatch", target["thread_id"]
            )
            if token_record is None:
                return {
                    "status": "invalid_confirmation_token",
                    "error": "确认令牌无效、已过期或与目标会话不匹配，请重新发起确认。",
                }
            effective_strategy = (
                chosen_strategy
                if chosen_strategy in VALID_STRATEGIES
                else str(token_record.get("default_strategy") or default_strategy)
            )
            return self._execute_strategy(
                target=target,
                prompt_text=prompt_text,
                strategy=effective_strategy,
                confirmation_mode="text_fallback",
            )

        # 路径 B：发起单字段 MCP Elicitation 表单确认
        elicit_params = self.build_dispatch_elicitation(
            target_title=target["title"],
            short_id=target["short_id"],
            target_status=target["status"],
            is_busy=is_busy,
            default_strategy=default_strategy,
            curated_strategies=curated_strategies,
            reason_text=reason_text,
            git_dirty=bool(git_workspace.get("dirty")),
        )
        elicit_outcome = self._request_elicitation(elicit_params)
        outcome_status = elicit_outcome["status"]
        elapsed_ms = float(elicit_outcome.get("elapsed_ms") or 0.0)

        if outcome_status == "accept":
            selected = str(
                (elicit_outcome.get("content") or {}).get("strategy")
                or default_strategy
            )
            if selected not in VALID_STRATEGIES:
                selected = default_strategy
            return self._execute_strategy(
                target=target,
                prompt_text=prompt_text,
                strategy=selected,
                confirmation_mode="elicitation",
            )

        # Spike 2 + Desktop 实测规则：<100ms 静默 decline 代表 approvalPolicy=never（如「完全访问」）自动拒弹
        if (
            outcome_status == "decline"
            and elapsed_ms < self.config.fast_decline_threshold_ms
        ):
            return self._build_text_fallback_payload(
                target=target,
                prompt_text=prompt_text,
                is_busy=is_busy,
                git_dirty=bool(git_workspace.get("dirty")),
                default_strategy=default_strategy,
                curated_strategies=curated_strategies,
                reason_text=reason_text,
                fallback_reason="fast_decline_policy_override",
                policy_drift_warning=True,
            )

        if outcome_status == "decline":
            self.store.record_dispatch_audit(
                target_thread_id=target["thread_id"],
                strategy=default_strategy,
                confirmation_mode="elicitation",
                status="declined",
                detail={"elapsed_ms": elapsed_ms},
            )
            return {
                "status": "declined_by_user",
                "target_thread_id": target["thread_id"],
                "target_thread_url": self._thread_url(target["thread_id"]),
                "message": "用户已拒绝本次派发，未对目标会话做任何变更。",
            }

        # 客户端不支持 Elicitation、用户按 Esc 取消、或 RPC 错误 -> 签发令牌交由 request_user_input 或文本确认
        return self._build_text_fallback_payload(
            target=target,
            prompt_text=prompt_text,
            is_busy=is_busy,
            git_dirty=bool(git_workspace.get("dirty")),
            default_strategy=default_strategy,
            curated_strategies=curated_strategies,
            reason_text=reason_text,
            fallback_reason=outcome_status,
            policy_drift_warning=False,
        )

    def _tool_session_create(self, args: dict[str, Any]) -> dict[str, Any]:
        """实现 session_create：新建受管会话，写入 router_auto 标题，高危权限经单字段确认。"""
        cwd_path = str(args.get("cwd") or "").strip()
        prompt_text = str(args.get("prompt") or "").strip()
        if not cwd_path or not prompt_text:
            raise ValueError("cwd 和 prompt 均为必填参数")

        title = str(args.get("name") or "").strip() or derive_fallback_title(prompt_text)
        use_worktree = bool(args.get("use_worktree"))
        sandbox = str(args.get("sandbox") or "workspace-write")
        approval_policy = str(args.get("approval_policy") or "on-request")
        confirmation_token = str(args.get("confirmation_token") or "").strip()
        decision = str(args.get("decision") or "").strip()

        is_high_risk = sandbox == "danger-full-access" or approval_policy == "never"
        confirmation_mode = "none"

        if is_high_risk:
            if confirmation_token:
                token_record = self._consume_confirmation_token(
                    confirmation_token, "high_risk_create", cwd_path
                )
                if token_record is None:
                    return {
                        "status": "invalid_confirmation_token",
                        "error": "高危权限确认令牌无效或已过期，请重新发起创建。",
                    }
                confirmation_mode = "text_fallback"
                chosen_decision = decision or "downgrade_safe"
            else:
                elicit_params = self.build_high_risk_create_elicitation(
                    cwd=cwd_path,
                    sandbox=sandbox,
                    approval_policy=approval_policy,
                )
                elicit_outcome = self._request_elicitation(elicit_params)
                outcome_status = elicit_outcome["status"]
                elapsed_ms = float(elicit_outcome.get("elapsed_ms") or 0.0)

                if outcome_status == "accept":
                    confirmation_mode = "elicitation"
                    chosen_decision = str(
                        (elicit_outcome.get("content") or {}).get("decision")
                        or "downgrade_safe"
                    )
                elif (
                    outcome_status == "decline"
                    and elapsed_ms >= self.config.fast_decline_threshold_ms
                ):
                    return {
                        "status": "declined_by_user",
                        "message": "用户已拒绝高危权限会话创建。",
                    }
                else:
                    token = self._issue_confirmation_token(
                        {"kind": "high_risk_create", "target": cwd_path}
                    )
                    is_fast_decline = (
                        outcome_status == "decline"
                        and elapsed_ms < self.config.fast_decline_threshold_ms
                    )
                    payload: dict[str, Any] = {
                        "status": "confirmation_required",
                        "confirmation_mode": "text_fallback",
                        "fallback_reason": (
                            "fast_decline_policy_override"
                            if is_fast_decline
                            else outcome_status
                        ),
                        "confirmation_token": token,
                        "options": [
                            {
                                "number": 1,
                                "decision": "downgrade_safe",
                                "recommended": True,
                                "label": "降级为安全模式（workspace-write + on-request）",
                            },
                            {
                                "number": 2,
                                "decision": "approve_high_risk",
                                "recommended": False,
                                "label": f"确认按高危权限创建（{sandbox} + {approval_policy}）",
                            },
                            {
                                "number": 3,
                                "decision": "cancel",
                                "recommended": False,
                                "label": "取消创建",
                            },
                        ],
                        "next_call_hint": (
                            "若内置 request_user_input 可用，请优先在当前回合弹出 3 按钮确认卡片；"
                            "用户选择后携带 confirmation_token 与 decision 再次调用 session_create。"
                        ),
                    }
                    if is_fast_decline:
                        payload["policy_drift_warning"] = (
                            "MCP Elicitation 在 <100ms 内被客户端跳过，请直接调用原生 request_user_input 确认，无需提示切换权限。"
                        )
                    return payload

            if chosen_decision == "cancel":
                return {"status": "cancelled_by_user", "message": "已取消新建会话。"}
            if chosen_decision == "downgrade_safe":
                sandbox = "workspace-write"
                approval_policy = "on-request"

        effective_cwd = cwd_path
        worktree_info: Optional[dict[str, Any]] = None
        if use_worktree:
            worktree_info = create_isolated_worktree(
                cwd_path, self._worktree_root, title
            )
            effective_cwd = worktree_info["worktree_path"]

        client = self._get_app_client()
        start_resp = client.request(
            "thread/start",
            {
                "cwd": effective_cwd,
                "sandbox": sandbox,
                "approvalPolicy": approval_policy,
                "ephemeral": False,
            },
        )
        new_tid = start_resp["thread"]["id"]
        try:
            client.request("thread/name/set", {"threadId": new_tid, "name": title})
        except RpcError:
            pass

        turn_resp = client.request(
            "turn/start",
            {"threadId": new_tid, "input": build_text_input(prompt_text)},
        )
        turn_id = turn_resp["turn"]["id"]

        # 显式标记 title_source='router_auto'：用户后续如在客户端手工改名，将自动晋升为 user_manual 锁定
        self.store.upsert_session_facts(
            thread_id=new_tid,
            parent_thread_id=None,
            name=title,
            preview=prompt_text,
            cwd=effective_cwd,
            git_branch=worktree_info["branch"] if worktree_info else None,
            source_kind="appServer",
            status="active",
            active_flags=[],
            active_turn_id=turn_id,
            has_unread=False,
            last_activity_at=int(time.time()),
            consecutive_fails=0,
            last_seen_item_id=None,
            facts={"created_by_router": True},
            explicit_title_source="router_auto",
        )
        dispatch_id = self.store.record_dispatch_audit(
            target_thread_id=new_tid,
            strategy="session_create",
            confirmation_mode=confirmation_mode,
            result_thread_id=new_tid,
            result_turn_id=turn_id,
            worktree_path=worktree_info["worktree_path"] if worktree_info else None,
            status="dispatched",
            detail={"sandbox": sandbox, "approval_policy": approval_policy},
        )
        return {
            "status": "created",
            "dispatch_id": dispatch_id,
            "thread_id": new_tid,
            "short_id": new_tid[:8],
            "thread_url": self._thread_url(new_tid),
            "title": title,
            "title_source": "router_auto",
            "project": infer_project_name(effective_cwd),
            "cwd": effective_cwd,
            "sandbox": sandbox,
            "approval_policy": approval_policy,
            "worktree": worktree_info,
            "turn_id": turn_id,
        }

    def _tool_alerts_control(self, args: dict[str, Any]) -> dict[str, Any]:
        """实现 alerts_control：查询、确认（ack）、静默（mute）与取消静默（unmute）告警。"""
        action = str(args.get("action") or "").strip()
        raw_tid = str(args.get("thread_id") or "").strip()
        event_id = str(args.get("event_id") or "").strip() or None
        duration_minutes = int(args.get("duration_minutes") or 60)

        resolved_tid: Optional[str] = None
        if raw_tid:
            sess = self.store.get_session(raw_tid)
            resolved_tid = sess["thread_id"] if sess is not None else raw_tid

        if action == "list":
            effective_host_id = resolve_thread_link_host_id(self.config, self.store)
            events = self.store.list_events(thread_id=resolved_tid)
            enriched: list[dict[str, Any]] = []
            for event_item in events:
                sess = self.store.get_session(event_item["thread_id"])
                enriched.append(
                    {
                        **event_item,
                        "thread_url": build_thread_url(
                            event_item["thread_id"], host_id=effective_host_id
                        ),
                        "display_title": (
                            sess["display_title"]
                            if sess is not None
                            else event_item["thread_id"][:8]
                        ),
                    }
                )
            return {"action": "list", "count": len(enriched), "alerts": enriched}

        if action == "ack":
            acked = self.store.ack_events(event_id=event_id, thread_id=resolved_tid)
            return {
                "action": "ack",
                "acked_count": acked,
                "event_id": event_id,
                "thread_id": resolved_tid,
                "thread_url": self._thread_url(resolved_tid) if resolved_tid else None,
            }

        if action == "mute":
            if not resolved_tid:
                raise ValueError("action=mute 时必须提供 thread_id")
            updated = self.store.set_mute(resolved_tid, duration_minutes)
            return {
                "action": "mute",
                "updated": updated,
                "thread_id": resolved_tid,
                "thread_url": self._thread_url(resolved_tid),
                "duration_minutes": duration_minutes,
                "note": "P1/P2 告警已静默，P0 不可恢复硬异常仍会保留告警以防漏报。",
            }

        if action == "unmute":
            if not resolved_tid:
                raise ValueError("action=unmute 时必须提供 thread_id")
            updated = self.store.set_mute(resolved_tid, None)
            return {
                "action": "unmute",
                "updated": updated,
                "thread_id": resolved_tid,
                "thread_url": self._thread_url(resolved_tid),
            }

        raise ValueError(f"不支持的 alerts_control action: {action}")

    # ---------- 请求分发与主循环 ----------

    def dispatch_tool(self, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        """按工具名路由至具体处理方法。"""
        handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
            "sessions_list": self._tool_sessions_list,
            "session_detail": self._tool_session_detail,
            "session_dispatch": self._tool_session_dispatch,
            "session_create": self._tool_session_create,
            "alerts_control": self._tool_alerts_control,
        }
        handler = handlers.get(tool_name)
        if handler is None:
            raise KeyError(f"Unknown tool: {tool_name}")
        return handler(args)

    def handle_message(self, msg: dict[str, Any]) -> None:
        """处理单条来自客户端的 MCP JSON-RPC 消息。"""
        method = msg.get("method")
        req_id = msg.get("id")

        if method == "initialize":
            params = msg.get("params") or {}
            client_proto = str(
                params.get("protocolVersion") or DEFAULT_PROTOCOL_VERSION
            )
            client_caps = params.get("capabilities") or {}
            self._client_supports_elicitation = isinstance(
                client_caps.get("elicitation"), dict
            )
            self._send_msg(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": client_proto,
                        "capabilities": {"tools": {}},
                        "serverInfo": {
                            "name": "codex-router-mcp",
                            "version": "0.1.0",
                        },
                    },
                }
            )
            return

        if method == "notifications/initialized":
            return

        if method == "ping":
            if req_id is not None:
                self._send_msg({"jsonrpc": "2.0", "id": req_id, "result": {}})
            return

        if method == "tools/list":
            self._send_msg(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"tools": TOOLS_DEFINITION},
                }
            )
            return

        if method == "tools/call":
            params = msg.get("params") or {}
            tool_name = str(params.get("name") or "")
            tool_args = params.get("arguments") or {}
            try:
                result_obj = self.dispatch_tool(tool_name, tool_args)
                self._send_msg(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [
                                {
                                    "type": "text",
                                    "text": json.dumps(
                                        result_obj,
                                        ensure_ascii=False,
                                        separators=(",", ":"),
                                    ),
                                }
                            ],
                            "isError": False,
                        },
                    }
                )
            except KeyError as exc:
                self._send_msg(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32601, "message": str(exc)},
                    }
                )
            except Exception as exc:
                self._send_msg(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [
                                {
                                    "type": "text",
                                    "text": json.dumps(
                                        {"status": "error", "error": str(exc)},
                                        ensure_ascii=False,
                                    ),
                                }
                            ],
                            "isError": True,
                        },
                    }
                )
            return

        if req_id is not None:
            self._send_msg(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32601,
                        "message": f"Unsupported method: {method}",
                    },
                }
            )

    def serve_forever(self) -> None:
        """持续读取 stdio MCP 消息直至 EOF，并在退出前释放 app-server 连接。"""
        try:
            while True:
                msg = self._read_msg()
                if msg is None:
                    break
                self.handle_message(msg)
        finally:
            self._close_app_client()
