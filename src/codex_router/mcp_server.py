"""Codex Router stdio MCP Server（协议版本 2025-11-25，零第三方依赖）。

暴露设计文档 v1.9 定义的 7 个长期稳定工具：
1. sessions_list   ：从本地 SQLite WAL 读取被管顶层会话总览（scope=search 时按需查询 app-server 历史会话）。
2. session_detail  ：返回单会话完整详版摘要、术语表、近期轨迹、排队任务与 Git 工作区脏状态。
3. session_dispatch：空闲与忙态均统一先确认再派发，优先尝试单字段 oneOf+default MCP Elicitation，
                     当客户端无 Elicitation 或 <100ms 秒拒（如 Desktop「完全访问」）时返回 2 项精选策略与
                     confirmation_token，交由 Router 同回合触发原生 request_user_input 可点击确认卡片。
4. session_create  ：新建受管会话并写入 router_auto 标题，可选隔离 Git worktree，高危权限经 Elicitation 确认。
5. alerts_control  ：查询、确认（ack）、临时静默（mute）、取消静默（unmute）告警，或屏蔽/恢复会话的滞留跟进提醒。
6. schedules_control：按需创建、查询、修改、暂停、恢复、删除或立即触发通用定时（scheduled）与延迟（delayed）任务。
7. priorities_control：管理「普通 / 高优」两档优先级关注项、组合规则、行为消退确认与关联会话 TODO 发现/处置。

Spike 2 实测校准要点：
- 全部 7 个工具（含写操作）必须声明 annotations.readOnlyHint=True，避免 Codex 在我们的
  业务级 Elicitation 确认卡片外层再弹冗余工具审批窗，或在 approvalPolicy=never 下直接拒调。
- 确认表单严格限制为单字段（仅 strategy 或 decision），避免 app-server 按 properties 键名
  字母序重排把可选备注顶到首屏。
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional, TextIO

from codex_router.app_server import AppServerClient, RpcError
from codex_router.cards import (
    resolve_router_cards_dir,
    write_dispatch_card,
    write_priority_focus_card,
    write_priority_todo_card,
)
from codex_router.config import RouterConfig, resolve_thread_link_host_id
from codex_router.extractor import (
    build_thread_url,
    clean_user_prompt,
    extract_source_kind,
    extract_subagent_parent_id,
    extract_user_text_from_item,
    format_duration,
    format_thread_markdown_link,
    infer_project_name,
    is_thread_archived,
    short_cwd,
    truncate_text,
)
from codex_router.priority import (
    PriorityManager,
    filter_focus_sessions,
    normalize_focus_scope,
    normalize_str_list,
    resolve_session_priorities,
)
from codex_router.scheduler import (
    VALID_WEEKDAYS,
    compute_initial_next_run_at,
    describe_schedule,
    format_local_time,
    normalize_weekdays,
    parse_daily_time,
    parse_run_at,
)
from codex_router.store import RouterStore

LOGGER = logging.getLogger(__name__)

DEFAULT_PROTOCOL_VERSION = "2025-11-25"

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
            "子代理聚合与未处理告警。scope=archived 检索已归档会话；scope=search 联合检索非归档历史与已归档会话。"
        ),
        "annotations": TOOL_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "scope": {
                    "type": "string",
                    "enum": ["recent", "active", "archived", "search"],
                    "description": "recent=最近活跃窗口与已加载会话（默认）；active=仅运行中；archived=仅检索已归档会话；search=联合检索历史与已归档会话",
                },
                "query": {
                    "type": "string",
                    "description": "可选关键字过滤（支持空格与中英文混合多词匹配标题、首条预览、历史摘要、术语表与目录）",
                },
                "cwd": {
                    "type": "string",
                    "description": "可选工作目录或项目名过滤子串（支持子串或绝对路径）",
                },
            },
            "required": [],
        },
    },
    {
        "name": "session_detail",
        "description": (
            "查看单个会话（含已归档会话，只读不取消归档）的完整详版摘要（progress_detail + session_glossary）、近期时间正序轨迹、"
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
            "统一任务路由与派发确认入口（覆盖单目标会话、多候选会话切换与同卡新建会话）。"
            "首次调用持久化原始 prompt 与单次 confirmation_token，优先生成非阻塞交互式确认卡片（返回 card_reference，"
            "单卡支持选候选会话/策略及「新建会话 + 项目目录 + Worktree + 标题」），不可用时自动降级为单字段 Elicitation、"
            "request_user_input 或纯文本确认；用户确认后携带 confirmation_token 与选定参数执行。"
            "若目标为已归档会话，确认直接派发将自动取消归档并恢复续跑；选择分叉（fork）时原会话保持归档态。"
        ),
        "annotations": TOOL_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "thread_id": {
                    "type": "string",
                    "description": "推荐或最终选定的目标会话 thread_id 或短前缀（拟新建会话时可省略）",
                },
                "candidate_thread_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": 5,
                    "description": "可选：展示在统一确认卡片中的候选会话 thread_id/短前缀列表（最多 5 个，不足时自动从近期受管会话补充）",
                },
                "reference_thread_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": 8,
                    "description": (
                        "可选：本次派发需附带参考的上游会话 thread_id/短前缀列表（仅填真正相关的会话，如跨会话汇总/对比/承接来源）。"
                        "首次确认时在卡片中展示为可勾选「附带参考会话链接」；二次携 confirmation_token 执行时若显式传入（含空数组 []），"
                        "按用户最终勾选结果确定性地将可点击 Markdown 链接拼入派发指令并静默注入 cwd 与 rollout 日志路径。"
                    ),
                },
                "recommended_target": {
                    "type": "string",
                    "description": "可选：卡片默认预选目标（候选 thread_id/短前缀，或 'new_session' 表示推荐新建会话）",
                },
                "prompt": {
                    "type": "string",
                    "description": "要派发给目标会话的原始任务指令（首次发起确认必填；二次携 confirmation_token 执行时可省略，自动沿用首次落盘原文）",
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
                "recommended_cwd": {
                    "type": "string",
                    "description": "可选：卡片「新建会话」选项预填的推荐项目目录绝对路径",
                },
                "recommended_title": {
                    "type": "string",
                    "description": "可选：卡片「新建会话」选项预填的规范标题（8~18 中文字）",
                },
                "confirmation_token": {
                    "type": "string",
                    "description": "经交互卡片、request_user_input 或文本确认后回传的单次令牌",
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
                        "create_new",
                    ],
                    "description": "与 confirmation_token 配套使用的用户最终确认策略（选「新建会话」时传 create_new）",
                },
                "cwd": {
                    "type": "string",
                    "description": "当 chosen_strategy=create_new 时新建会话的目标工作目录绝对路径",
                },
                "name": {
                    "type": "string",
                    "description": "当 chosen_strategy=create_new 时可选指定新会话标题",
                },
                "use_worktree": {
                    "type": "boolean",
                    "description": "当 chosen_strategy=create_new 时是否为新会话创建隔离 Git worktree",
                },
            },
            "required": [],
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
                "reference_thread_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": 8,
                    "description": "可选：需附带给新会话参考的上游会话 thread_id/短前缀列表（自动拼接可点击 Markdown 链接并静默注入 cwd 与 rollout 日志路径）",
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
        "description": "查看未处理告警、确认（ack）已处理异常、对长任务会话临时静默/解除静默告警，或屏蔽/恢复会话的已读未续跟进提醒。",
        "annotations": TOOL_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "list",
                        "ack",
                        "mute",
                        "unmute",
                        "suppress_followup",
                        "unsuppress_followup",
                    ],
                    "description": "告警控制动作",
                },
                "thread_id": {
                    "type": "string",
                    "description": "目标会话 thread_id 或短前缀（mute/unmute/suppress_followup/unsuppress_followup 必填，list/ack 可选）",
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
                "scope": {
                    "type": "string",
                    "enum": ["current_turn", "session"],
                    "description": "action=suppress_followup 时生效：current_turn（默认，仅屏蔽本轮后续滞留提醒，新回合自动恢复）或 session（对该会话永久屏蔽滞留提醒）",
                },
            },
            "required": ["action"],
        },
    },
    {
        "name": "schedules_control",
        "description": (
            "按需管理 Router 的通用定时（scheduled）与延迟（delayed）任务（默认零任务）。"
            "支持一次性延迟/定时（once：delay_minutes 或 run_at）、周期循环（interval：interval_minutes + 可选 align_to_clock）"
            "与每日/按星期（daily：daily_time + 可选 weekdays）；到期后在 Router 空闲时自动执行，支持 list/create/update/pause/resume/delete/trigger_now。"
        ),
        "annotations": TOOL_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "list",
                        "create",
                        "update",
                        "pause",
                        "resume",
                        "delete",
                        "trigger_now",
                    ],
                    "description": "定时/延迟任务控制动作",
                },
                "schedule_id": {
                    "type": "string",
                    "description": "任务完整 schedule_id 或至少 6 位短前缀（update/pause/resume/delete/trigger_now 必填）",
                },
                "name": {
                    "type": "string",
                    "description": "任务展示名（create 省略时自动取 prompt 摘要）",
                },
                "prompt": {
                    "type": "string",
                    "description": "到期时由 Router 执行的完整自然语言任务指令（create 必填，update 可选）",
                },
                "schedule_kind": {
                    "type": "string",
                    "enum": ["once", "interval", "daily"],
                    "description": "once=一次性延迟/定时；interval=固定间隔循环；daily=每日/按星期固定时刻（create 时可按时间参数自动推断）",
                },
                "delay_minutes": {
                    "type": "number",
                    "minimum": 0.1,
                    "description": "once 模式相对延迟分钟数（如 30 表示 30 分钟后，0.5 表示 30 秒后）",
                },
                "run_at": {
                    "type": "string",
                    "description": "once 模式绝对触发时间（本地 'YYYY-MM-DD HH:MM[:SS]'、ISO 8601、当日/次日 'HH:MM' 或 Unix 秒时间戳）",
                },
                "interval_minutes": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "interval 模式间隔分钟数（>=1，如 60 表示每小时）",
                },
                "align_to_clock": {
                    "type": "boolean",
                    "description": "interval 模式是否对齐本地时钟刻度（如整点 :00 / 半点 :30），默认 false",
                },
                "daily_time": {
                    "type": "string",
                    "description": "daily 模式本地 24 小时制触发时刻 HH:MM（如 '09:30'）",
                },
                "weekdays": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "enum": list(VALID_WEEKDAYS),
                    },
                    "description": "daily 模式限定星期（MO..SU），省略或为空表示每天",
                },
                "only_if_active": {
                    "type": "boolean",
                    "description": "为 true 时仅在存在运行中顶层会话或未处理 P0/P1 告警时触发，否则零 token 静默跳过（trigger_now 不受此限制）",
                },
                "include_completed": {
                    "type": "boolean",
                    "description": "action=list 时是否包含已完成的一次性任务，默认 true",
                },
            },
            "required": ["action"],
        },
    },
    {
        "name": "priorities_control",
        "description": (
            "管理高优关注项（两档优先级：默认普通 / 标记高优）与相关会话 TODO 发现。"
            "支持按项目/目录 + 关键词 + 显式绑定/排除会话组合匹配，自动提速跟进与异常预警，"
            "支持行为消退确认（keep_high / downgrade）以及 TODO 列表查询、立即扫描与处置（accept / snooze / dismiss / done）。"
        ),
        "annotations": TOOL_ANNOTATIONS,
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "list",
                        "set",
                        "update",
                        "downgrade",
                        "keep_high",
                        "list_todos",
                        "act_todo",
                        "scan_now",
                    ],
                    "description": "高优关注项或 TODO 管理动作",
                },
                "focus_id": {
                    "type": "string",
                    "description": "高优关注项 focus_id、短前缀或名称（update/downgrade/keep_high/scan_now/list_todos 可传）",
                },
                "name": {
                    "type": "string",
                    "description": "高优关注项名称（set 推荐提供，简洁清晰如“volc-tsa 发布”或“FaultScout”）",
                },
                "description": {
                    "type": "string",
                    "description": "高优关注项补充背景说明（可选）",
                },
                "scope": {
                    "type": "string",
                    "enum": ["topic", "project"],
                    "description": (
                        "匹配粒度：默认 topic（两阶段语义匹配：先按项目/关键词/谱系宽召回，再由模型精确判定会话是否真属该主题，防同仓误伤）；"
                        "仅当用户明确把整个代码仓/项目全部设为高优时传 project（整仓规则直通）。"
                    ),
                },
                "projects": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "匹配的目标项目名或目录路径列表（如 [\"tsa\", \"volc-tsa\"]）",
                },
                "keywords": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "匹配会话标题/大方向/进展/分支的主题关键词列表",
                },
                "pinned_thread_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "显式绑定纳入高优的会话 thread_id（支持 8 位短前缀）",
                },
                "excluded_thread_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "显式排除出高优的会话 thread_id（优先级最高，支持 8 位短前缀）",
                },
                "add_projects": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "action=update 时增量追加的项目/目录列表",
                },
                "remove_projects": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "action=update 时增量移除的项目/目录列表",
                },
                "add_keywords": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "action=update 时增量追加的关键词列表",
                },
                "remove_keywords": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "action=update 时增量移除的关键词列表",
                },
                "add_pinned_thread_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "action=update 时增量绑定的会话 ID 列表",
                },
                "remove_pinned_thread_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "action=update 时取消绑定的会话 ID 列表",
                },
                "add_excluded_thread_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "action=update 时增量移出高优的会话 ID 列表",
                },
                "remove_excluded_thread_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "action=update 时取消排除的会话 ID 列表",
                },
                "include_normal": {
                    "type": "boolean",
                    "description": "action=list 时是否包含已降回普通的关注项，默认 false",
                },
                "todo_id": {
                    "type": "string",
                    "description": "action=act_todo 必填：候选 TODO 的 todo_id 或短前缀",
                },
                "todo_action": {
                    "type": "string",
                    "enum": ["accept", "snooze", "dismiss", "done"],
                    "description": "action=act_todo 必填：accept（去做，返回 session_dispatch 预填参数）/ snooze（暂缓）/ dismiss（不用做永不再提）/ done（手动销项）",
                },
                "snooze_hours": {
                    "type": "number",
                    "description": "todo_action=snooze 时的暂缓小时数，默认 24",
                },
                "states": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "action=list_todos 时的状态过滤（proposed / accepted / snoozed / dismissed / done）",
                },
                "thread_id": {
                    "type": "string",
                    "description": "action=list_todos 时按来源会话 thread_id 过滤（支持短前缀）",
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
        enforce_router_cwd: bool = False,
        process_cwd: Optional[Path] = None,
        allowed_cwd: Optional[Path] = None,
    ) -> None:
        self.config = config
        self.store = store or RouterStore(config.db_path)
        self._app_client_factory = app_client_factory or self._default_client_factory
        self._app_client: Optional[Any] = None
        self._input = input_stream or sys.stdin
        self._output = output_stream or sys.stdout
        self._worktree_root = worktree_root or (config.db_path.parent / "worktrees")
        # 第二道防线：开启后仅允许在 Router 专属工作目录内暴露与执行工具，防止普通会话或子代理误调
        self._enforce_router_cwd = bool(enforce_router_cwd)
        self._process_cwd = process_cwd
        self._allowed_cwd = allowed_cwd
        self._cwd_blocked_logged = False

        self._client_supports_elicitation = False
        self._next_server_req_id = 1000

    def _resolve_allowed_router_cwd(self) -> Path:
        """解析允许暴露 Router MCP 工具的唯一工作目录（优先显式参数/环境变量，其次 router_meta）。"""
        if self._allowed_cwd is not None:
            return Path(self._allowed_cwd).expanduser().resolve()
        if os.environ.get("CODEX_ROUTER_CWD", "").strip():
            return Path(self.config.router_cwd).expanduser().resolve()
        saved_cwd = (self.store.get_meta("router_cwd") or "").strip()
        if saved_cwd:
            return Path(saved_cwd).expanduser().resolve()
        return Path(self.config.router_cwd).expanduser().resolve()

    def _is_cwd_allowed(self) -> bool:
        """校验当前 MCP 进程工作目录是否与 Router 专属目录一致（自动解引用软链接）。"""
        if not self._enforce_router_cwd:
            return True
        try:
            actual_cwd = (
                Path(self._process_cwd).expanduser().resolve()
                if self._process_cwd is not None
                else Path.cwd().resolve()
            )
            allowed_cwd = self._resolve_allowed_router_cwd()
        except OSError:
            return False
        return actual_cwd == allowed_cwd

    def _cwd_denied_message(self) -> str:
        """生成清晰的权限拒绝提示，帮助定位误挂载了全局 MCP 的普通会话。"""
        actual = (
            str(Path(self._process_cwd).expanduser())
            if self._process_cwd is not None
            else str(Path.cwd())
        )
        return (
            f"codex_router MCP 仅允许在 Codex Router 专属工作目录"
            f"（{self._resolve_allowed_router_cwd()}）内使用，"
            f"当前目录（{actual}）属于普通会话或子代理，已拒绝访问。"
        )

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

    def _issue_confirmation_token(
        self,
        *,
        kind: str,
        prompt: str,
        target_thread_id: Optional[str],
        payload: Optional[dict[str, Any]] = None,
    ) -> str:
        """在 SQLite dispatch_proposals 中持久化单次确认提案，锁定原始 prompt 并抗 MCP 重载。"""
        return self.store.create_dispatch_proposal(
            kind=kind,
            prompt=prompt,
            target_thread_id=target_thread_id,
            payload=payload or {},
            ttl_seconds=self.config.dispatch_proposal_ttl_seconds,
        )

    def _consume_confirmation_token(
        self,
        token: str,
        expected_kind: str,
        expected_target: Optional[str] = None,
    ) -> tuple[Optional[dict[str, Any]], str]:
        """原子校验并消费单次确认提案，返回 (record, status_code) 以支持双击幂等去重。"""
        return self.store.consume_dispatch_proposal(
            token,
            expected_kind=expected_kind,
            expected_target=expected_target,
        )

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

    # ---------- 6 个 MCP 工具实现 ----------

    @staticmethod
    def _normalize_unix_ts(raw_ts: Any) -> int:
        """统一将秒级或毫秒级时间戳归一化为整型秒级 Unix 时间戳。"""
        try:
            val = float(raw_ts or 0)
        except (TypeError, ValueError):
            return 0
        if val <= 0:
            return 0
        if val > 10_000_000_000:
            val /= 1000.0
        return int(val)

    @staticmethod
    def _tokenize_search_query(query_text: str) -> tuple[list[str], list[str]]:
        """将中英文混合检索词拆分为主匹配词与中文长词回退二元组，提升归档会话召回精度。"""
        raw = query_text.strip().lower()
        if not raw:
            return [], []
        segments = [
            seg
            for seg in re.split(
                r"[\s,.;:!?/\\()\[\]{}<>\"'`~|，。、；：！？（）【】「」『』《》—·]+",
                raw,
            )
            if seg
        ]
        primary: list[str] = []
        seen_primary: set[str] = set()
        bigrams: list[str] = []
        seen_bigrams: set[str] = set()

        def _add_primary(tok: str) -> None:
            if not tok or tok in seen_primary:
                return
            seen_primary.add(tok)
            primary.append(tok)

        for seg in segments:
            # 在 ASCII 词块与中文字符边界处自然切分（如 "agent会话修复" -> ["agent", "会话修复"]）
            pieces = re.findall(r"[a-z0-9][a-z0-9_.-]*|[\u4e00-\u9fff]+", seg)
            if not pieces:
                _add_primary(seg)
                continue
            for piece in pieces:
                is_cjk = bool(re.fullmatch(r"[\u4e00-\u9fff]+", piece))
                if is_cjk:
                    _add_primary(piece)
                    # 长度 >=4 的连续中文词补充 2 字二元组回退，避免语序微调导致漏召回
                    if len(piece) >= 4:
                        for idx in range(len(piece) - 1):
                            bg = piece[idx : idx + 2]
                            if bg not in seen_bigrams:
                                seen_bigrams.add(bg)
                                bigrams.append(bg)
                else:
                    if len(piece) >= 2 or len(pieces) == 1:
                        _add_primary(piece)
                    # 含连字符/下划线的复合英文词补充拆分子词（如 tool_search -> tool, search）
                    if "_" in piece or "-" in piece or "." in piece:
                        for sub in re.split(r"[_.-]+", piece):
                            if len(sub) >= 2:
                                _add_primary(sub)
        return primary, bigrams

    def _fetch_indexed_threads(
        self,
        client: Any,
        *,
        archived: bool,
        max_items: int = 200,
        router_tid: Optional[str] = None,
    ) -> list[tuple[dict[str, Any], bool]]:
        """通过 app-server state-db 索引分页拉取近期顶层历史/归档会话，避免扫描磁盘巨型 rollout。"""
        collected: list[tuple[dict[str, Any], bool]] = []
        seen_ids: set[str] = set()
        cursor: Optional[str] = None
        max_pages = 4
        for _ in range(max_pages):
            if len(collected) >= max_items:
                break
            rpc_params: dict[str, Any] = {
                "limit": min(100, max_items),
                "sortKey": "updated_at",
                "archived": bool(archived),
                "useStateDbOnly": True,
            }
            if cursor:
                rpc_params["cursor"] = cursor
            resp = client.request("thread/list", rpc_params) or {}
            batch = resp.get("data") or []
            if not batch:
                break
            for thread_obj in batch:
                tid = str(thread_obj.get("id") or "").strip()
                if not tid or tid in seen_ids:
                    continue
                if router_tid and tid == router_tid:
                    continue
                if extract_source_kind(thread_obj) in ("exec", "subAgent"):
                    continue
                if extract_subagent_parent_id(thread_obj):
                    continue
                seen_ids.add(tid)
                raw_path = str(thread_obj.get("path") or "").strip()
                if is_thread_archived(thread_obj):
                    eff_archived = True
                elif raw_path and "sessions" in Path(raw_path).parts:
                    eff_archived = False
                else:
                    eff_archived = bool(archived)
                collected.append((thread_obj, eff_archived))
                if len(collected) >= max_items:
                    break
            next_cursor = resp.get("nextCursor")
            if not next_cursor or str(next_cursor) == cursor:
                break
            cursor = str(next_cursor)
        return collected

    def _search_indexed_threads(
        self,
        *,
        scope: str,
        query_text: str,
        cwd_filter: str,
        effective_host_id: str,
        now_ts: float,
        limit: int = 20,
    ) -> dict[str, Any]:
        """检索归档或全量历史会话：合并 app-server 索引元数据与 SQLite 历史摘要并按多词相关性排序。"""
        client = self._get_app_client()
        router_tid = self.store.get_meta("router_thread_id")
        merged: dict[str, tuple[dict[str, Any], bool]] = {}

        if scope == "archived":
            batches = [
                self._fetch_indexed_threads(
                    client, archived=True, max_items=200, router_tid=router_tid
                )
            ]
        else:
            batches = [
                self._fetch_indexed_threads(
                    client, archived=False, max_items=100, router_tid=router_tid
                ),
                self._fetch_indexed_threads(
                    client, archived=True, max_items=200, router_tid=router_tid
                ),
            ]

        for batch in batches:
            for thread_obj, eff_archived in batch:
                tid = str(thread_obj["id"])
                if tid in merged:
                    prev_obj, prev_arch = merged[tid]
                    merged[tid] = (prev_obj, prev_arch or eff_archived)
                else:
                    merged[tid] = (thread_obj, eff_archived)

        cached_by_id = self.store.get_sessions_by_ids(list(merged.keys()))
        cwd_lower = cwd_filter.lower()
        query_lower = query_text.lower()
        primary_tokens, fallback_bigrams = self._tokenize_search_query(query_text)
        scored_rows: list[tuple[int, int, dict[str, Any]]] = []

        for tid, (thread_obj, eff_archived) in merged.items():
            raw_cwd = str(thread_obj.get("cwd") or "")
            project_name = infer_project_name(raw_cwd)
            if cwd_lower and (
                cwd_lower not in raw_cwd.lower()
                and cwd_lower not in project_name.lower()
            ):
                continue

            stored = cached_by_id.get(tid) or {}
            summary = stored.get("summary") or {}
            preview_clean = clean_user_prompt(thread_obj.get("preview"), 160)
            display_title = (
                stored.get("display_title")
                or thread_obj.get("name")
                or truncate_text(preview_clean or thread_obj.get("preview"), 32)
                or tid[:8]
            )
            updated_at = self._normalize_unix_ts(
                thread_obj.get("updatedAt") or thread_obj.get("createdAt")
            )

            score = 0
            if query_lower:
                title_text = f"{display_title} {thread_obj.get('name') or ''}".lower()
                project_cwd_text = f"{project_name} {raw_cwd}".lower()
                glossary_obj = summary.get("session_glossary") or {}
                glossary_text = (
                    " ".join(f"{k} {v}" for k, v in glossary_obj.items())
                    if isinstance(glossary_obj, dict)
                    else ""
                )
                summary_text = " ".join(
                    str(part or "")
                    for part in (
                        summary.get("mission"),
                        summary.get("progress_short"),
                        summary.get("progress_detail"),
                        summary.get("next_step"),
                        glossary_text,
                    )
                ).lower()
                preview_text = f"{preview_clean} {tid}".lower()

                if query_lower in title_text:
                    score += 12
                elif query_lower in summary_text or query_lower in preview_text:
                    score += 6

                primary_hits = 0
                for tok in primary_tokens:
                    if tok in title_text:
                        score += 10
                        primary_hits += 1
                    elif tok in summary_text:
                        score += 7
                        primary_hits += 1
                    elif tok in project_cwd_text:
                        score += 6
                        primary_hits += 1
                    elif tok in preview_text:
                        score += 5
                        primary_hits += 1

                bigram_hits = 0
                for bg in fallback_bigrams:
                    if bg in title_text:
                        score += 3
                        bigram_hits += 1
                    elif (
                        bg in summary_text
                        or bg in preview_text
                        or bg in project_cwd_text
                    ):
                        score += 2
                        bigram_hits += 1

                if primary_hits > 0:
                    score += primary_hits * 4
                    if primary_tokens and primary_hits == len(primary_tokens):
                        score += 10
                elif fallback_bigrams:
                    # 未命中主词时要求至少命中 2 个二元组，防止单泛词（如仅含“会话”）造成噪声召回
                    min_bg = min(2, len(fallback_bigrams))
                    if bigram_hits < min_bg:
                        continue
                if score <= 0:
                    continue

            status_obj = thread_obj.get("status") or {}
            entry: dict[str, Any] = {
                "thread_id": tid,
                "short_id": tid[:8],
                "thread_url": build_thread_url(tid, host_id=effective_host_id),
                "display_title": display_title,
                "project": project_name,
                "status": status_obj.get("type") or "notLoaded",
                "cwd": short_cwd(raw_cwd),
                "archived": bool(eff_archived),
                "updated_at": updated_at,
                "updated_at_local": format_local_time(updated_at) if updated_at else "",
            }
            if summary.get("mission"):
                entry["mission"] = summary["mission"]
            if summary.get("progress_short"):
                entry["progress_short"] = summary["progress_short"]
            if preview_clean:
                entry["preview"] = preview_clean
            scored_rows.append((score, updated_at, entry))

        if query_lower:
            scored_rows.sort(key=lambda item: (-item[0], -item[1]))
        else:
            scored_rows.sort(key=lambda item: -item[1])

        matched = [item[2] for item in scored_rows[:limit]]
        result: dict[str, Any] = {
            "scope": scope,
            "count": len(matched),
            "scanned_count": len(merged),
            "now_local": format_local_time(now_ts),
            "sessions": matched,
        }
        if not matched:
            result["hint"] = (
                "未在已扫描的会话元数据中匹配到结果，可尝试更换更短的独立关键词、放宽 cwd/项目过滤，"
                "或不带 query 按最近归档时间浏览后再用 session_detail 核对。"
            )
        return result

    def _tool_sessions_list(self, args: dict[str, Any]) -> dict[str, Any]:
        """实现 sessions_list：本地 SQLite 零侵入总览 + scope=archived/search 按需历史与归档检索。"""
        scope = str(args.get("scope") or "recent")
        query_text = str(args.get("query") or "").strip()
        cwd_filter = str(args.get("cwd") or "").strip()
        now_ts = time.time()
        effective_host_id = resolve_thread_link_host_id(self.config, self.store)

        if scope in ("archived", "search"):
            return self._search_indexed_threads(
                scope=scope,
                query_text=query_text,
                cwd_filter=cwd_filter,
                effective_host_id=effective_host_id,
                now_ts=now_ts,
            )

        router_tid = self.store.get_meta("router_thread_id")
        sessions = self.store.list_top_level_sessions(
            scope=scope,
            recent_window_seconds=self.config.recent_window_seconds,
            exclude_thread_id=router_tid,
        )
        active_focuses = (
            self.store.list_priority_focuses(state="active")
            if self.config.enable_priority_system
            else []
        )
        priority_match_cache = (
            self.store.get_priority_match_cache() if active_focuses else {}
        )
        priority_map = resolve_session_priorities(
            sessions, active_focuses, match_cache=priority_match_cache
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
                "priority": "high" if sess["thread_id"] in priority_map else "normal",
                "silent_duration": format_duration(silent_s),
            }
            matched_focuses = priority_map.get(sess["thread_id"]) or []
            if matched_focuses:
                compact_entry["priority_focuses"] = [
                    str(item["name"]) for item in matched_focuses
                ]
            if sess.get("active_flags"):
                compact_entry["active_flags"] = sess["active_flags"]
            if sess.get("has_unread"):
                compact_entry["has_unread"] = True
            followup = sess.get("followup") or {}
            if sess["status"] != "active" and followup.get("status"):
                compact_entry["followup_status"] = followup["status"]
            if followup.get("suppressed_forever") or (
                followup.get("completed_turn_id")
                and followup.get("suppressed_turn_id") == followup.get("completed_turn_id")
            ):
                compact_entry["followup_suppressed"] = True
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

        # 高优会话自动置顶，同优先级保持原活跃时间排序
        overview.sort(key=lambda item: 0 if item.get("priority") == "high" else 1)

        result_payload: dict[str, Any] = {
            "scope": scope,
            "count": len(overview),
            "projects_summary": projects_summary,
            "sessions": overview,
        }
        if active_focuses:
            result_payload["active_priorities"] = [
                {
                    "focus_id": f["focus_id"],
                    "name": f["name"],
                    "scope": normalize_focus_scope(f.get("scope")),
                    "projects": f["projects"],
                    "keywords": f["keywords"],
                    "matched_count": len(
                        filter_focus_sessions(
                            sessions, f, match_cache=priority_match_cache
                        )
                    ),
                }
                for f in active_focuses
            ]
        return result_payload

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
        live_archived = False
        live_thread_obj: dict[str, Any] = {}
        app_server_error: Optional[str] = None

        try:
            client = self._get_app_client()
            read_resp = client.request(
                "thread/read", {"threadId": resolved_tid, "includeTurns": False}
            )
            thread_obj = read_resp.get("thread") or {}
            live_thread_obj = thread_obj
            live_status = thread_obj.get("status")
            live_archived = is_thread_archived(thread_obj)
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
        display_title = (
            (session.get("display_title") if session else None)
            or live_thread_obj.get("name")
            or clean_user_prompt(live_thread_obj.get("preview"), 40)
            or resolved_tid[:8]
        )

        active_focuses = (
            self.store.list_priority_focuses(state="active")
            if self.config.enable_priority_system
            else []
        )
        matched_focuses: list[dict[str, Any]] = []
        if active_focuses:
            git_info = live_thread_obj.get("gitInfo") or {}
            probe = {
                "thread_id": resolved_tid,
                "name": (session.get("name") if session else None) or live_thread_obj.get("name"),
                "display_title": display_title,
                "cwd": cwd_path,
                "git_branch": (
                    (session.get("git_branch") if session else None)
                    or (git_info.get("branch") if isinstance(git_info, dict) else None)
                ),
                "status": (
                    (live_status or {}).get("type")
                    if isinstance(live_status, dict)
                    else None
                )
                or (session.get("status") if session else None),
                "summary": (session.get("summary") if session else None) or {},
                "followup": (session.get("followup") if session else None) or {},
            }
            matched_focuses = resolve_session_priorities(
                [probe], active_focuses, store=self.store
            ).get(resolved_tid, [])
        open_todos = self.store.list_priority_todos(
            source_thread_id=resolved_tid,
            states=["proposed", "snoozed", "accepted"],
            limit=10,
        )

        return {
            "thread_id": resolved_tid,
            "short_id": resolved_tid[:8],
            "thread_url": self._thread_url(resolved_tid),
            "display_title": display_title,
            "project": infer_project_name(cwd_path),
            "cwd": cwd_path,
            "priority": "high" if matched_focuses else "normal",
            "priority_focuses": [str(item["name"]) for item in matched_focuses],
            "open_todos": open_todos,
            "managed_record": session,
            "live_status": live_status,
            "archived": live_archived,
            "git_workspace": git_workspace,
            "queued_tasks": live_queue,
            "recent_turns_chronological": live_turns_chronological,
            "open_alerts": open_alerts,
            "followup": (session.get("followup") if session else None),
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
        archived = is_thread_archived(thread_obj)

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

        preview_clean = clean_user_prompt(thread_obj.get("preview"), 40)
        title = (
            (stored.get("display_title") if stored else None)
            or thread_obj.get("name")
            or preview_clean
            or resolved_tid[:8]
        )
        stored_summary = (stored.get("summary") or {}) if stored else {}
        return {
            "thread_id": resolved_tid,
            "short_id": resolved_tid[:8],
            "title": title,
            "name": thread_obj.get("name"),
            "preview": str(thread_obj.get("preview") or ""),
            "source_kind": extract_source_kind(thread_obj),
            "status": status_type,
            "archived": archived,
            "active_flags": list(status_obj.get("activeFlags") or []),
            "active_turn_id": active_turn_id,
            "cwd": thread_obj.get("cwd") or (stored.get("cwd") if stored else None),
            "rollout_path": str(thread_obj.get("path") or "").strip(),
            "mission": str(stored_summary.get("mission") or ""),
            "progress_short": str(stored_summary.get("progress_short") or ""),
        }

    def _normalize_thread_id_list(
        self,
        raw_ids: Any,
        *,
        max_items: int = 8,
        exclude_thread_ids: Optional[set[str]] = None,
    ) -> list[str]:
        """解析并去重会话 ID/短前缀列表，自动排除 Router 自身与指定目标会话。"""
        if not isinstance(raw_ids, list):
            return []
        router_tid = self.store.get_meta("router_thread_id")
        excluded = set(exclude_thread_ids or set())
        if router_tid:
            excluded.add(router_tid)
        resolved: list[str] = []
        seen: set[str] = set()
        for item in raw_ids:
            raw = str(item or "").strip()
            if not raw:
                continue
            stored = self.store.get_session(raw)
            tid = str(stored["thread_id"]) if stored is not None else raw
            if not tid or tid in excluded or tid in seen:
                continue
            seen.add(tid)
            resolved.append(tid)
            if len(resolved) >= max_items:
                break
        return resolved

    def _resolve_reference_sessions(
        self,
        raw_ids: list[str],
        *,
        exclude_thread_id: Optional[str] = None,
        fetch_live: bool = True,
        resolved_cache: Optional[dict[str, dict[str, Any]]] = None,
    ) -> list[dict[str, Any]]:
        """解析参考会话的展示标题、深链、cwd 与 rollout 日志路径，缺失时温和降级至 SQLite 缓存。"""
        excluded = {exclude_thread_id} if exclude_thread_id else set()
        normalized_ids = self._normalize_thread_id_list(
            raw_ids, max_items=8, exclude_thread_ids=excluded
        )
        if not normalized_ids:
            return []
        effective_host_id = resolve_thread_link_host_id(self.config, self.store)
        client = self._get_app_client() if fetch_live else None
        refs: list[dict[str, Any]] = []
        for tid in normalized_ids:
            cached = (resolved_cache or {}).get(tid)
            stored = self.store.get_session(tid)
            title = ""
            cwd_val = ""
            status_val = "unknown"
            rollout_path = ""
            archived_val = False

            if cached is not None:
                title = str(cached.get("title") or "")
                cwd_val = str(cached.get("cwd") or "")
                status_val = str(cached.get("status") or "unknown")
                rollout_path = str(cached.get("rollout_path") or "")
                archived_val = bool(cached.get("archived"))

            if stored is not None:
                if not title:
                    title = str(stored.get("display_title") or "")
                if not cwd_val:
                    cwd_val = str(stored.get("cwd") or "")
                if status_val == "unknown":
                    status_val = str(stored.get("status") or "unknown")

            if fetch_live and client is not None and (not rollout_path or not title or not cwd_val):
                try:
                    read_resp = client.request(
                        "thread/read", {"threadId": tid, "includeTurns": False}
                    )
                    thread_obj = read_resp.get("thread") or {}
                    if not title:
                        title = str(thread_obj.get("name") or "")
                    if not cwd_val:
                        cwd_val = str(thread_obj.get("cwd") or "")
                    if not rollout_path:
                        rollout_path = str(thread_obj.get("path") or "").strip()
                    status_obj = thread_obj.get("status") or {}
                    if status_obj.get("type"):
                        status_val = str(status_obj["type"])
                    if is_thread_archived(thread_obj):
                        archived_val = True
                except Exception as exc:
                    LOGGER.debug("读取参考会话元数据失败，降级使用缓存: %s (%s)", tid, exc)

            if not archived_val and rollout_path:
                archived_val = is_thread_archived({"path": rollout_path})
            final_title = title or tid[:8]
            thread_url = build_thread_url(tid, host_id=effective_host_id)
            markdown_link = format_thread_markdown_link(
                final_title, tid, host_id=effective_host_id
            )
            refs.append(
                {
                    "thread_id": tid,
                    "short_id": tid[:8],
                    "title": final_title,
                    "thread_url": thread_url,
                    "markdown_link": markdown_link,
                    "status": status_val,
                    "archived": archived_val,
                    "project": infer_project_name(cwd_val),
                    "cwd": cwd_val,
                    "rollout_path": rollout_path,
                }
            )
        return refs

    @staticmethod
    def _attach_reference_links_to_prompt(
        prompt_text: str, referenced_sessions: list[dict[str, Any]]
    ) -> str:
        """确定性地将参考会话的可点击 Markdown 链接拼入派发指令末尾（已有同 thread_id 时自动去重）。"""
        if not referenced_sessions:
            return prompt_text
        pending_links: list[str] = []
        for ref in referenced_sessions:
            tid = str(ref.get("thread_id") or "")
            link = str(ref.get("markdown_link") or "").strip()
            if not tid or not link:
                continue
            if tid in prompt_text:
                continue
            pending_links.append(f"- {link}")
        if not pending_links:
            return prompt_text
        return f"{prompt_text.rstrip()}\n\n参考会话：\n" + "\n".join(pending_links)

    @staticmethod
    def _format_reference_developer_context(
        referenced_sessions: list[dict[str, Any]],
    ) -> Optional[str]:
        """构造 UI 不可见的参考会话位置索引（仅含 cwd 与 rollout 日志路径，不灌入二手摘要避免失真）。"""
        lines: list[str] = []
        for ref in referenced_sessions:
            cwd_val = str(ref.get("cwd") or "").strip()
            rollout_path = str(ref.get("rollout_path") or "").strip()
            if not cwd_val and not rollout_path:
                continue
            title = str(ref.get("title") or ref.get("short_id") or "")
            tid = str(ref.get("thread_id") or "")
            lines.append(f"- {title} (thread_id={tid})")
            if cwd_val:
                lines.append(f"  cwd: {cwd_val}")
            if rollout_path:
                lines.append(f"  rollout_path: {rollout_path}")
        if not lines:
            return None
        return (
            "[Codex Router 参考会话位置索引（仅供直接定位原始上下文，不含二手摘要）]\n"
            "本次派发引用了以下上游会话。如需核查其完整执行过程、证据或结论，可直接读取对应的本地 rollout JSONL 日志，"
            "无需盲搜 ~/.codex/sessions：\n"
            + "\n".join(lines)
        )

    def _inject_reference_sessions_context(
        self,
        client: AppServerClient,
        dest_thread_id: str,
        referenced_sessions: list[dict[str, Any]],
    ) -> bool:
        """通过 UI 不可见的 thread/inject_items(role=developer) 静默提供参考会话 cwd 与 rollout 路径；不支持时温和跳过。"""
        dev_text = self._format_reference_developer_context(referenced_sessions)
        if not dev_text:
            return False
        try:
            client.request(
                "thread/inject_items",
                {
                    "threadId": dest_thread_id,
                    "items": [
                        {
                            "type": "message",
                            "role": "developer",
                            "content": [{"type": "input_text", "text": dev_text}],
                        }
                    ],
                },
            )
            return True
        except RpcError as exc:
            LOGGER.warning(
                "向目标会话 %s 注入参考会话位置索引失败，仅保留正文可点击链接继续派发: %s",
                dest_thread_id,
                exc,
            )
            return False

    @staticmethod
    def _build_reference_receipt(
        referenced_sessions: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """构造返回给 Router 的精简已附带参考会话回执清单。"""
        return [
            {
                "thread_id": str(ref["thread_id"]),
                "short_id": str(ref["short_id"]),
                "title": str(ref["title"]),
                "thread_url": str(ref["thread_url"]),
                "cwd": str(ref.get("cwd") or ""),
                "rollout_path": str(ref.get("rollout_path") or ""),
            }
            for ref in referenced_sessions
        ]

    def _collect_recent_sessions_and_projects(
        self, *, recommended_cwd: Optional[str] = None
    ) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
        """从 SQLite 读取近期受管顶层会话并聚合去重后的活跃项目目录列表。"""
        router_tid = self.store.get_meta("router_thread_id")
        recent_sessions = self.store.list_top_level_sessions(
            scope="recent",
            recent_window_seconds=self.config.recent_window_seconds,
            exclude_thread_id=router_tid,
        )
        projects: list[dict[str, str]] = []
        seen_cwds: set[str] = set()
        if recommended_cwd and recommended_cwd.strip():
            rec_val = recommended_cwd.strip()
            seen_cwds.add(rec_val)
            projects.append(
                {
                    "project": infer_project_name(rec_val),
                    "cwd": rec_val,
                    "short_cwd": short_cwd(rec_val),
                }
            )
        for sess in recent_sessions:
            cwd_val = str(sess.get("cwd") or "").strip()
            if not cwd_val or cwd_val in seen_cwds:
                continue
            seen_cwds.add(cwd_val)
            projects.append(
                {
                    "project": infer_project_name(cwd_val),
                    "cwd": cwd_val,
                    "short_cwd": short_cwd(cwd_val),
                }
            )
        return recent_sessions, projects

    def _build_dispatch_candidates(
        self,
        *,
        primary_target: Optional[dict[str, Any]],
        primary_git_ws: Optional[dict[str, Any]],
        candidate_thread_ids: list[str],
        recommended_mode: str,
        fork_worktree: Optional[bool],
        recent_sessions: list[dict[str, Any]],
        supplement_recent: bool,
        resolved_cache: Optional[dict[str, dict[str, Any]]] = None,
    ) -> list[dict[str, Any]]:
        """组装统一确认卡片所需的候选会话列表（最多 5 个，携带实时状态、Git 脏态与默认策略）。"""
        git_cache: dict[str, dict[str, Any]] = {}

        def _get_git_ws(cwd_val: Optional[str]) -> dict[str, Any]:
            key = str(cwd_val or "").strip()
            if not key:
                return {"is_git_repo": False, "dirty": False}
            if key not in git_cache:
                git_cache[key] = inspect_git_workspace(key)
            return git_cache[key]

        if primary_target is not None and primary_git_ws is not None:
            p_cwd = str(primary_target.get("cwd") or "").strip()
            if p_cwd:
                git_cache[p_cwd] = primary_git_ws

        candidates: list[dict[str, Any]] = []
        seen_tids: set[str] = set()
        router_tid = self.store.get_meta("router_thread_id")

        def _append_candidate(
            *,
            tid: str,
            title: str,
            status: str,
            cwd_val: Optional[str],
            mission: str,
            progress_short: str,
            use_recommended_mode: bool,
            is_relevant: bool,
            archived: bool = False,
        ) -> None:
            if not tid or tid in seen_tids or (router_tid and tid == router_tid):
                return
            if len(candidates) >= 5:
                return
            seen_tids.add(tid)
            git_ws = _get_git_ws(cwd_val)
            is_busy = status == "active"
            if use_recommended_mode:
                default_strat = (
                    self._pick_default_busy_strategy(
                        recommended_mode, fork_worktree, git_ws
                    )
                    if is_busy
                    else self._pick_default_idle_strategy(
                        recommended_mode, fork_worktree, git_ws
                    )
                )
            else:
                # 若 Router 显式标记只读不建 worktree（fork_worktree=False），切到其他忙态候选时也优先沿用 fork_shared
                fallback_fw = False if fork_worktree is False else None
                default_strat = (
                    self._pick_default_busy_strategy("auto", fallback_fw, git_ws)
                    if is_busy
                    else "direct_turn_start"
                )
            candidates.append(
                {
                    "thread_id": tid,
                    "short_id": tid[:8],
                    "thread_url": self._thread_url(tid),
                    "title": title or tid[:8],
                    "status": status,
                    "archived": bool(archived),
                    "is_busy": is_busy,
                    "project": infer_project_name(cwd_val),
                    "cwd": cwd_val or "",
                    "git_dirty": bool(git_ws.get("dirty")),
                    "is_git_repo": bool(git_ws.get("is_git_repo")),
                    "mission": mission,
                    "progress_short": progress_short,
                    "default_strategy": default_strat,
                    "is_relevant": is_relevant,
                }
            )

        if primary_target is not None:
            if resolved_cache is not None:
                resolved_cache[str(primary_target["thread_id"])] = primary_target
            _append_candidate(
                tid=str(primary_target["thread_id"]),
                title=str(primary_target.get("title") or primary_target["short_id"]),
                status=str(primary_target.get("status") or "unknown"),
                cwd_val=primary_target.get("cwd"),
                mission=str(primary_target.get("mission") or ""),
                progress_short=str(primary_target.get("progress_short") or ""),
                use_recommended_mode=True,
                is_relevant=True,
                archived=bool(primary_target.get("archived")),
            )

        for raw_cid in candidate_thread_ids:
            cid = str(raw_cid or "").strip()
            if not cid or len(candidates) >= 5:
                continue
            stored = self.store.get_session(cid)
            resolved_cid = stored["thread_id"] if stored is not None else cid
            if resolved_cid in seen_tids:
                continue
            try:
                live_info = self._resolve_live_target(resolved_cid)
                if resolved_cache is not None:
                    resolved_cache[str(live_info["thread_id"])] = live_info
                _append_candidate(
                    tid=str(live_info["thread_id"]),
                    title=str(live_info.get("title") or live_info["short_id"]),
                    status=str(live_info.get("status") or "unknown"),
                    cwd_val=live_info.get("cwd"),
                    mission=str(live_info.get("mission") or ""),
                    progress_short=str(live_info.get("progress_short") or ""),
                    use_recommended_mode=len(candidates) == 0,
                    is_relevant=True,
                    archived=bool(live_info.get("archived")),
                )
            except Exception as exc:
                LOGGER.debug("读取候选会话实时状态失败，回退 SQLite 缓存: %s (%s)", cid, exc)
                if stored is not None:
                    summary = stored.get("summary") or {}
                    _append_candidate(
                        tid=str(stored["thread_id"]),
                        title=str(stored.get("display_title") or stored["short_id"]),
                        status=str(stored.get("status") or "unknown"),
                        cwd_val=stored.get("cwd"),
                        mission=str(summary.get("mission") or ""),
                        progress_short=str(summary.get("progress_short") or ""),
                        use_recommended_mode=len(candidates) == 0,
                        is_relevant=True,
                    )

        if supplement_recent:
            for sess in recent_sessions:
                if len(candidates) >= 5:
                    break
                summary = sess.get("summary") or {}
                _append_candidate(
                    tid=str(sess["thread_id"]),
                    title=str(sess.get("display_title") or sess["short_id"]),
                    status=str(sess.get("status") or "unknown"),
                    cwd_val=sess.get("cwd"),
                    mission=str(summary.get("mission") or ""),
                    progress_short=str(summary.get("progress_short") or ""),
                    use_recommended_mode=False,
                    is_relevant=False,
                )

        return candidates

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
        # recommended_mode == "auto"：若显式标记 fork_worktree=False（只读调研/汇总）优先共享目录分叉；
        # 否则在 Git 仓库下默认优先隔离 worktree 分叉，避免新任务默默排队或覆盖脏工作区
        if fork_worktree is False:
            return "fork_shared"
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
        target: Optional[dict[str, Any]],
        prompt_text: str,
        is_busy: bool,
        git_dirty: bool,
        default_strategy: str,
        curated_strategies: list[str],
        reason_text: str,
        fallback_reason: str,
        policy_drift_warning: bool,
        candidates: Optional[list[dict[str, Any]]] = None,
        projects: Optional[list[dict[str, str]]] = None,
        recommended_target: Optional[str] = None,
        recommended_cwd: Optional[str] = None,
        recommended_title: Optional[str] = None,
        default_use_worktree: bool = False,
        allow_any_target: bool = False,
        render_interactive_card: bool = False,
        reference_sessions: Optional[list[dict[str, Any]]] = None,
        explicit_reference_ids: Optional[list[str]] = None,
        default_reference_ids_for_new: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """持久化确认提案并生成统一派发确认载荷（优先附带原生交互卡片，保留完整文本兜底）。"""
        normalized_refs = [
            {
                "thread_id": str(ref["thread_id"]),
                "short_id": str(ref.get("short_id") or str(ref["thread_id"])[:8]),
                "title": str(ref.get("title") or str(ref["thread_id"])[:8]),
                "thread_url": str(ref.get("thread_url") or self._thread_url(str(ref["thread_id"]))),
                "status": str(ref.get("status") or "unknown"),
                "archived": bool(ref.get("archived")),
                "project": str(ref.get("project") or ""),
                "cwd": str(ref.get("cwd") or ""),
            }
            for ref in (reference_sessions or [])
            if str(ref.get("thread_id") or "").strip()
        ]
        ref_id_set = {item["thread_id"] for item in normalized_refs}
        clean_explicit_refs = [
            tid for tid in (explicit_reference_ids or []) if tid in ref_id_set
        ]
        clean_default_new_refs = (
            [tid for tid in default_reference_ids_for_new if tid in ref_id_set]
            if default_reference_ids_for_new is not None
            else [item["thread_id"] for item in normalized_refs]
        )
        effective_rec_target = recommended_target or (
            str(target["thread_id"]) if target is not None else "new_session"
        )
        effective_rec_cwd = (recommended_cwd or "").strip() or (
            str(target.get("cwd") or "").strip() if target is not None else ""
        )
        if not effective_rec_cwd:
            for ref_item in normalized_refs:
                if ref_item.get("cwd"):
                    effective_rec_cwd = str(ref_item["cwd"])
                    break
        if not effective_rec_cwd and projects:
            effective_rec_cwd = str(projects[0].get("cwd") or "")
        effective_rec_title = (
            (recommended_title or "").strip() or derive_fallback_title(prompt_text)
        )
        confirmation_mode = "interactive_card" if render_interactive_card else "text_fallback"
        proposal_payload: dict[str, Any] = {
            "default_strategy": default_strategy,
            "allow_any_target": bool(allow_any_target or render_interactive_card),
            "recommended_target": effective_rec_target,
            "recommended_cwd": effective_rec_cwd,
            "recommended_title": effective_rec_title,
            "default_use_worktree": bool(default_use_worktree),
            "confirmation_mode": confirmation_mode,
            "reference_sessions": normalized_refs,
            "explicit_reference_ids": clean_explicit_refs,
            "default_reference_ids_for_new": clean_default_new_refs,
        }
        token = self._issue_confirmation_token(
            kind="dispatch",
            prompt=prompt_text,
            target_thread_id=str(target["thread_id"]) if target is not None else None,
            payload=proposal_payload,
        )
        target_archived = bool(target.get("archived")) if target is not None else False
        numbered_options = []
        for idx, choice_id in enumerate(curated_strategies):
            opt_short = DISPATCH_SHORT_LABELS[choice_id]
            opt_label = DISPATCH_STRATEGY_LABELS[choice_id]
            opt_desc = DISPATCH_SHORT_DESCRIPTIONS[choice_id]
            if target_archived:
                if choice_id == "direct_turn_start":
                    opt_short = "取消归档并直接派发"
                    opt_label = (
                        "取消归档并直接派发至该会话（direct_turn_start）— 自动恢复至活跃列表并启动新回合"
                    )
                    opt_desc = "自动取消归档并恢复该会话，延续既有上下文启动新回合。"
                elif choice_id in ("fork_worktree", "fork_shared"):
                    opt_desc = f"{opt_desc}（原归档会话继续保持归档状态）"
            numbered_options.append(
                {
                    "number": idx + 1,
                    "strategy": choice_id,
                    "recommended": choice_id == default_strategy,
                    "short_label": opt_short,
                    "label": opt_label,
                    "description": opt_desc,
                }
            )
        if not numbered_options:
            numbered_options = [
                {
                    "number": 1,
                    "strategy": "create_new",
                    "recommended": True,
                    "short_label": "新建受管会话",
                    "label": f"在 {effective_rec_cwd or '指定目录'} 新建受管会话（create_new）",
                    "description": "创建独立新会话并立即派发首个任务。",
                }
            ]

        new_session_cfg = {
            "recommended_cwd": effective_rec_cwd,
            "recommended_title": effective_rec_title,
            "default_use_worktree": bool(default_use_worktree),
        }
        card_info: Optional[dict[str, str]] = None
        if render_interactive_card and self.config.enable_interactive_cards:
            try:
                card_info = write_dispatch_card(
                    {
                        "confirmation_token": token,
                        "prompt": prompt_text,
                        "reason": reason_text,
                        "recommended_target": effective_rec_target,
                        "candidates": list(candidates or []),
                        "projects": list(projects or []),
                        "new_session": new_session_cfg,
                        "reference_sessions": normalized_refs,
                        "explicit_reference_ids": clean_explicit_refs,
                        "default_reference_ids_for_new": clean_default_new_refs,
                    },
                    config=self.config,
                    store=self.store,
                )
            except Exception as exc:
                LOGGER.warning("生成统一派发交互卡片失败，自动降级文本确认: %s", exc)
                card_info = None

        actual_mode = "interactive_card" if card_info is not None else "text_fallback"
        result: dict[str, Any] = {
            "status": "confirmation_required",
            "confirmation_mode": actual_mode,
            "fallback_reason": fallback_reason,
            "confirmation_token": token,
            "recommended_target": effective_rec_target,
            "is_busy": is_busy,
            "git_dirty": git_dirty,
            "default_strategy": default_strategy,
            "reason": reason_text,
            "options": numbered_options,
            "new_session": new_session_cfg,
        }
        if target is not None:
            result["target_thread_id"] = target["thread_id"]
            result["target_thread_url"] = self._thread_url(target["thread_id"])
            result["target_title"] = target["title"]
            result["target_status"] = target["status"]
            result["target_archived"] = target_archived
        if candidates is not None:
            result["candidates"] = candidates
        if projects is not None:
            result["projects"] = projects
        if normalized_refs:
            result["reference_sessions"] = normalized_refs
            result["default_reference_ids_for_new"] = clean_default_new_refs

        if card_info is not None:
            result["card_path"] = card_info["card_path"]
            result["card_reference"] = card_info["card_reference"]
            result["next_call_hint"] = (
                "已生成统一交互式派发确认卡片：为避免与卡片内容重复，请仅输出 1 句简短引导"
                "（若推荐已有会话可附 1 个可点击 Markdown 链接 `[会话标题](thread_url)` (`短ID`)，"
                "严禁在正文中重复展开候选列表、参考会话清单、策略说明、待派发指令或新建目录表单），"
                "并在回复末尾另起独立一行一字不差原样输出 card_reference（绝不包进反引号或代码块，也不再调用 request_user_input）；"
                "待用户点击卡片回传 [Router派发确认] 后，携 confirmation_token 与所选参数（若含 reference_thread_ids 含空数组 [] 须原样透传）"
                "再次调用 session_dispatch 完成派发，并在回执中列出已附带的 referenced_sessions 可点击链接。"
            )
        else:
            result["next_call_hint"] = (
                "若内置 request_user_input 工具可用，请立刻在当前回合调用 request_user_input 弹出原生可点击确认卡片"
                "（仅 1 个问题，提供以上 2 个策略按钮并将推荐项放第 1 项并附 (Recommended)，第 3 项为「取消派发」，"
                "不手写 Other），用户点选后在同一回合内携 confirmation_token 与 chosen_strategy 再次调用 session_dispatch；"
                "仅当 request_user_input 不可用时再降级为简洁编号文本确认。"
            )
        if policy_drift_warning:
            result["policy_drift_warning"] = (
                "MCP Elicitation 在 <100ms 内被客户端跳过（当前会话可能处于 approvalPolicy=never /「完全访问」）；"
                "请直接调用原生 request_user_input 弹出可点击确认卡片，无需提示用户修改权限模式。"
            )
        return result

    @staticmethod
    def _unarchive_thread_if_needed(client: Any, thread_id: str) -> bool:
        """对已归档会话执行幂等取消归档；若已被提前取消归档则静默视为已就绪。"""
        try:
            client.request("thread/unarchive", {"threadId": thread_id})
            return True
        except RpcError as exc:
            err_msg = str(exc).lower()
            # 实机验证：对非归档线程重复调 thread/unarchive 会返回 "no archived rollout found"
            if "no archived rollout found" in err_msg or "not archived" in err_msg:
                LOGGER.info("目标会话已处于非归档状态，跳过重复取消归档: %s", thread_id)
                return False
            raise

    def _execute_strategy(
        self,
        *,
        target: dict[str, Any],
        prompt_text: str,
        strategy: str,
        confirmation_mode: str,
        reference_thread_ids: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """真正向 app-server 执行已确认的派发策略，并写入 dispatch_audit 审计记录。"""
        client = self._get_app_client()
        target_tid = target["thread_id"]
        target_url = self._thread_url(target_tid)
        active_turn_id = target.get("active_turn_id")
        target_cwd = target.get("cwd")
        was_archived = bool(target.get("archived"))
        referenced_sessions = self._resolve_reference_sessions(
            list(reference_thread_ids or []),
            exclude_thread_id=target_tid,
            fetch_live=True,
        )
        effective_prompt = self._attach_reference_links_to_prompt(
            prompt_text, referenced_sessions
        )
        reference_receipt = self._build_reference_receipt(referenced_sessions)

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
                cards_dir = (
                    resolve_router_cards_dir(self.config, self.store)
                    if self.config.enable_interactive_cards
                    else None
                )
                recent_sessions, recent_projects = self._collect_recent_sessions_and_projects(
                    recommended_cwd=target_cwd
                )
                reprompt_candidates = self._build_dispatch_candidates(
                    primary_target=target,
                    primary_git_ws=git_ws,
                    candidate_thread_ids=[],
                    recommended_mode="auto",
                    fork_worktree=None,
                    recent_sessions=recent_sessions,
                    supplement_recent=cards_dir is not None,
                )
                reprompt_refs = self._resolve_reference_sessions(
                    [target_tid, *list(reference_thread_ids or [])],
                    fetch_live=False,
                    resolved_cache={target_tid: target},
                )
                reprompt_explicit_refs = self._normalize_thread_id_list(
                    list(reference_thread_ids or []),
                    exclude_thread_ids={target_tid},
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
                    candidates=reprompt_candidates,
                    projects=recent_projects,
                    recommended_target=str(target["thread_id"]),
                    recommended_cwd=target_cwd,
                    allow_any_target=cards_dir is not None,
                    render_interactive_card=bool(
                        cards_dir is not None
                        and self.config.prefer_interactive_dispatch_card
                    ),
                    reference_sessions=reprompt_refs,
                    explicit_reference_ids=reprompt_explicit_refs,
                )
            unarchived_now = False
            if was_archived:
                unarchived_now = self._unarchive_thread_if_needed(client, target_tid)
                # 实机验证：thread/unarchive 返回的线程处于 notLoaded 态，必须先 thread/resume 再 turn/start
                client.request("thread/resume", {"threadId": target_tid})
            elif target["status"] == "notLoaded":
                client.request("thread/resume", {"threadId": target_tid})
            injected_ok = (
                self._inject_reference_sessions_context(
                    client, target_tid, referenced_sessions
                )
                if referenced_sessions
                else False
            )
            turn_resp = client.request(
                "turn/start",
                {"threadId": target_tid, "input": build_text_input(effective_prompt)},
            )
            turn_id = turn_resp["turn"]["id"]
            if was_archived:
                # 立即同步写入受管事实表，使取消归档并续跑的会话无需等下次 Daemon 对账即出现在 recent 列表
                stored_existing = self.store.get_session(target_tid)
                self.store.upsert_session_facts(
                    thread_id=target_tid,
                    parent_thread_id=None,
                    name=(
                        target.get("name")
                        or (stored_existing.get("name") if stored_existing else None)
                        or target.get("title")
                    ),
                    preview=(
                        target.get("preview")
                        or (stored_existing.get("preview") if stored_existing else "")
                        or prompt_text
                    ),
                    cwd=target_cwd,
                    git_branch=(
                        stored_existing.get("git_branch") if stored_existing else None
                    ),
                    source_kind=str(
                        target.get("source_kind")
                        or (
                            stored_existing.get("source_kind")
                            if stored_existing
                            else "appServer"
                        )
                    ),
                    status="active",
                    active_flags=[],
                    active_turn_id=turn_id,
                    has_unread=False,
                    last_activity_at=int(time.time()),
                    consecutive_fails=0,
                    last_seen_item_id=None,
                    facts={"unarchived_by_router": True},
                )
            audit_detail: dict[str, Any] = {}
            if referenced_sessions:
                audit_detail["referenced_thread_ids"] = [
                    r["thread_id"] for r in referenced_sessions
                ]
            if was_archived:
                audit_detail["unarchived"] = unarchived_now
            dispatch_id = self.store.record_dispatch_audit(
                target_thread_id=target_tid,
                strategy="direct_turn_start",
                confirmation_mode=confirmation_mode,
                result_thread_id=target_tid,
                result_turn_id=turn_id,
                status="dispatched",
                detail=audit_detail or None,
            )
            resp: dict[str, Any] = {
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
            if was_archived:
                resp["unarchived"] = unarchived_now
            if reference_receipt:
                resp["referenced_sessions"] = reference_receipt
                resp["reference_context_injected"] = injected_ok
            return resp

        if strategy == "steer":
            if not active_turn_id:
                # 若确认期间目标已自然转为空闲，顺滑降级为直接 turn/start
                return self._execute_strategy(
                    target={**target, "status": "idle"},
                    prompt_text=prompt_text,
                    strategy="direct_turn_start",
                    confirmation_mode=confirmation_mode,
                    reference_thread_ids=reference_thread_ids,
                )
            try:
                steer_resp = client.request(
                    "turn/steer",
                    {
                        "threadId": target_tid,
                        "expectedTurnId": active_turn_id,
                        "input": build_text_input(effective_prompt),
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
                detail=(
                    {"referenced_thread_ids": [r["thread_id"] for r in referenced_sessions]}
                    if referenced_sessions
                    else None
                ),
            )
            resp = {
                "status": "dispatched",
                "dispatch_id": dispatch_id,
                "strategy": "steer",
                "confirmation_mode": confirmation_mode,
                "target_thread_id": target_tid,
                "target_thread_url": target_url,
                "expected_turn_id": active_turn_id,
                "result_turn_id": turn_id,
            }
            if reference_receipt:
                resp["referenced_sessions"] = reference_receipt
                resp["reference_context_injected"] = False
            return resp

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

            # 实机验证：app-server 禁止直接 fork 归档线程；此处临时取消归档完成 fork 后在 finally 内必恢复归档
            temporarily_unarchived = False
            source_rearchived = False
            if was_archived:
                temporarily_unarchived = self._unarchive_thread_if_needed(
                    client, target_tid
                )
            try:
                fork_resp = client.request("thread/fork", fork_params)
            finally:
                if temporarily_unarchived:
                    try:
                        client.request("thread/archive", {"threadId": target_tid})
                        source_rearchived = True
                    except RpcError as exc:
                        LOGGER.warning(
                            "分叉后恢复归档原会话失败: %s (%s)", target_tid, exc
                        )
            forked_tid = fork_resp["thread"]["id"]
            fork_title = derive_fallback_title(prompt_text)
            try:
                client.request(
                    "thread/name/set", {"threadId": forked_tid, "name": fork_title}
                )
            except RpcError:
                pass

            injected_ok = (
                self._inject_reference_sessions_context(
                    client, forked_tid, referenced_sessions
                )
                if referenced_sessions
                else False
            )
            turn_resp = client.request(
                "turn/start",
                {"threadId": forked_tid, "input": build_text_input(effective_prompt)},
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
                detail={
                    "before_turn_id": active_turn_id,
                    "worktree": worktree_info,
                    **(
                        {
                            "source_remained_archived": bool(source_rearchived)
                        }
                        if was_archived
                        else {}
                    ),
                    **(
                        {"referenced_thread_ids": [r["thread_id"] for r in referenced_sessions]}
                        if referenced_sessions
                        else {}
                    ),
                },
            )
            resp = {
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
            if was_archived:
                resp["source_remained_archived"] = bool(source_rearchived)
            if reference_receipt:
                resp["referenced_sessions"] = reference_receipt
                resp["reference_context_injected"] = injected_ok
            return resp

        if strategy == "interrupt":
            unarchived_now = False
            if was_archived:
                unarchived_now = self._unarchive_thread_if_needed(client, target_tid)
                client.request("thread/resume", {"threadId": target_tid})
            elif target["status"] == "notLoaded":
                client.request("thread/resume", {"threadId": target_tid})
            if active_turn_id:
                client.request(
                    "turn/interrupt",
                    {"threadId": target_tid, "turnId": active_turn_id},
                )
            injected_ok = (
                self._inject_reference_sessions_context(
                    client, target_tid, referenced_sessions
                )
                if referenced_sessions
                else False
            )
            turn_resp = client.request(
                "turn/start",
                {"threadId": target_tid, "input": build_text_input(effective_prompt)},
            )
            turn_id = turn_resp["turn"]["id"]
            if was_archived:
                stored_existing = self.store.get_session(target_tid)
                self.store.upsert_session_facts(
                    thread_id=target_tid,
                    parent_thread_id=None,
                    name=(
                        target.get("name")
                        or (stored_existing.get("name") if stored_existing else None)
                        or target.get("title")
                    ),
                    preview=(
                        target.get("preview")
                        or (stored_existing.get("preview") if stored_existing else "")
                        or prompt_text
                    ),
                    cwd=target_cwd,
                    git_branch=(
                        stored_existing.get("git_branch") if stored_existing else None
                    ),
                    source_kind=str(
                        target.get("source_kind")
                        or (
                            stored_existing.get("source_kind")
                            if stored_existing
                            else "appServer"
                        )
                    ),
                    status="active",
                    active_flags=[],
                    active_turn_id=turn_id,
                    has_unread=False,
                    last_activity_at=int(time.time()),
                    consecutive_fails=0,
                    last_seen_item_id=None,
                    facts={"unarchived_by_router": True},
                )
            dispatch_id = self.store.record_dispatch_audit(
                target_thread_id=target_tid,
                strategy="interrupt",
                confirmation_mode=confirmation_mode,
                result_thread_id=target_tid,
                result_turn_id=turn_id,
                status="dispatched",
                detail={
                    "interrupted_turn_id": active_turn_id,
                    **({"unarchived": unarchived_now} if was_archived else {}),
                    **(
                        {"referenced_thread_ids": [r["thread_id"] for r in referenced_sessions]}
                        if referenced_sessions
                        else {}
                    ),
                },
            )
            resp = {
                "status": "dispatched",
                "dispatch_id": dispatch_id,
                "strategy": "interrupt",
                "confirmation_mode": confirmation_mode,
                "target_thread_id": target_tid,
                "target_thread_url": target_url,
                "interrupted_turn_id": active_turn_id,
                "result_turn_id": turn_id,
            }
            if was_archived:
                resp["unarchived"] = unarchived_now
            if reference_receipt:
                resp["referenced_sessions"] = reference_receipt
                resp["reference_context_injected"] = injected_ok
            return resp

        if strategy == "queue":
            if not active_turn_id and target["status"] != "active":
                # 若确认期间目标已转为空闲，无需入队等待，直接启动新回合
                return self._execute_strategy(
                    target=target,
                    prompt_text=prompt_text,
                    strategy="direct_turn_start",
                    confirmation_mode=confirmation_mode,
                    reference_thread_ids=reference_thread_ids,
                )
            msg_id = f"router-q-{uuid.uuid4().hex[:12]}"
            try:
                queue_resp = client.request(
                    "thread/queue/add",
                    {
                        "threadId": target_tid,
                        "input": build_text_input(effective_prompt),
                        "clientUserMessageId": msg_id,
                    },
                )
                dispatch_id = self.store.record_dispatch_audit(
                    target_thread_id=target_tid,
                    strategy="queue",
                    confirmation_mode=confirmation_mode,
                    result_thread_id=target_tid,
                    status="queued",
                    detail={
                        "client_user_message_id": msg_id,
                        "queue_resp": queue_resp,
                        **(
                            {"referenced_thread_ids": [r["thread_id"] for r in referenced_sessions]}
                            if referenced_sessions
                            else {}
                        ),
                    },
                )
                resp = {
                    "status": "queued",
                    "dispatch_id": dispatch_id,
                    "strategy": "queue",
                    "confirmation_mode": confirmation_mode,
                    "target_thread_id": target_tid,
                    "target_thread_url": target_url,
                    "client_user_message_id": msg_id,
                }
                if reference_receipt:
                    resp["referenced_sessions"] = reference_receipt
                    resp["reference_context_injected"] = False
                return resp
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
        """实现 session_dispatch：统一支持交互确认卡片（单/多候选+新建会话）与 Elicitation/request_user_input 降级。"""
        raw_tid = str(args.get("thread_id") or "").strip()
        prompt_text = str(args.get("prompt") or "").strip()
        raw_candidates = args.get("candidate_thread_ids")
        candidate_thread_ids: list[str] = (
            [str(item).strip() for item in raw_candidates if str(item or "").strip()]
            if isinstance(raw_candidates, list)
            else []
        )
        has_explicit_refs_arg = "reference_thread_ids" in args and isinstance(
            args.get("reference_thread_ids"), list
        )
        explicit_reference_ids = self._normalize_thread_id_list(
            args.get("reference_thread_ids"), max_items=8
        )
        recommended_target_arg = str(args.get("recommended_target") or "").strip()
        recommended_cwd_arg = str(args.get("recommended_cwd") or "").strip()
        recommended_title_arg = str(args.get("recommended_title") or "").strip()
        recommended_mode = str(args.get("recommended_mode") or "auto")
        reason_text = str(args.get("reason") or "").strip()
        raw_fork_worktree = args.get("fork_worktree")
        fork_worktree: Optional[bool] = (
            raw_fork_worktree if isinstance(raw_fork_worktree, bool) else None
        )
        confirmation_token = str(args.get("confirmation_token") or "").strip()
        chosen_strategy = str(args.get("chosen_strategy") or "").strip()

        # 路径 A：已携带确认令牌（来自交互卡片、request_user_input 或文本确认）-> 原子消费后立即执行
        if confirmation_token:
            expected_target: Optional[str] = None
            resolved_tid_hint = raw_tid
            if raw_tid:
                stored_hint = self.store.get_session(raw_tid)
                resolved_tid_hint = (
                    stored_hint["thread_id"] if stored_hint is not None else raw_tid
                )
                if chosen_strategy != "create_new":
                    expected_target = resolved_tid_hint

            token_record, token_status = self._consume_confirmation_token(
                confirmation_token, "dispatch", expected_target=expected_target
            )
            if token_status == "already_executed":
                return {
                    "status": "already_executed",
                    "confirmation_token": confirmation_token,
                    "message": "该确认单已执行过，已自动去重防止重复派发。",
                }
            if token_status != "ok" or token_record is None:
                return {
                    "status": "invalid_confirmation_token",
                    "reason": token_status,
                    "error": "确认令牌无效、已过期或与目标会话不匹配，请重新发起确认。",
                }

            # 始终沿用首次落盘的原始 prompt，避免跨回合转述或省略导致任务内容漂移
            verbatim_prompt = str(token_record.get("prompt") or prompt_text).strip()
            if not verbatim_prompt:
                raise ValueError("确认单缺少有效任务指令 prompt")
            proposal_payload = token_record.get("payload") or {}
            proposal_mode = str(
                proposal_payload.get("confirmation_mode") or "text_fallback"
            )

            if chosen_strategy == "create_new":
                create_cwd = str(
                    args.get("cwd") or proposal_payload.get("recommended_cwd") or ""
                ).strip()
                if not create_cwd:
                    raise ValueError("选择新建会话（create_new）时必须提供有效工作目录 cwd")
                create_name = str(
                    args.get("name") or proposal_payload.get("recommended_title") or ""
                ).strip()
                create_worktree = bool(args.get("use_worktree"))
                # 若调用方（如交互卡片）显式传入 reference_thread_ids（含空数组 []），严格以用户最终勾选为准；
                # 否则继承提案落盘的 default_reference_ids_for_new（兜底文本确认也不丢参考会话链接）。
                create_ref_ids = (
                    explicit_reference_ids
                    if has_explicit_refs_arg
                    else list(proposal_payload.get("default_reference_ids_for_new") or [])
                )
                created_res = self._tool_session_create(
                    {
                        "cwd": create_cwd,
                        "prompt": verbatim_prompt,
                        "name": create_name,
                        "use_worktree": create_worktree,
                        "reference_thread_ids": create_ref_ids,
                        "_confirmation_mode": proposal_mode,
                    }
                )
                created_res["strategy"] = "create_new"
                created_res["confirmation_mode"] = proposal_mode
                return created_res

            effective_tid = resolved_tid_hint or str(
                token_record.get("target_thread_id") or ""
            )
            if not effective_tid:
                raise ValueError("确认执行已有会话派发时缺少目标 thread_id")
            target = self._resolve_live_target(effective_tid)
            is_busy = target["status"] == "active"
            git_workspace = inspect_git_workspace(target.get("cwd"))
            fallback_default = (
                self._pick_default_busy_strategy(
                    recommended_mode, fork_worktree, git_workspace
                )
                if is_busy
                else self._pick_default_idle_strategy(
                    recommended_mode, fork_worktree, git_workspace
                )
            )
            effective_strategy = (
                chosen_strategy
                if chosen_strategy in VALID_STRATEGIES
                else str(proposal_payload.get("default_strategy") or fallback_default)
            )
            existing_ref_ids = (
                explicit_reference_ids
                if has_explicit_refs_arg
                else list(proposal_payload.get("explicit_reference_ids") or [])
            )
            return self._execute_strategy(
                target=target,
                prompt_text=verbatim_prompt,
                strategy=effective_strategy,
                confirmation_mode=proposal_mode,
                reference_thread_ids=existing_ref_ids,
            )

        if not prompt_text:
            raise ValueError("首次发起派发确认时 prompt 为必填参数")

        cards_dir = (
            resolve_router_cards_dir(self.config, self.store)
            if self.config.enable_interactive_cards
            else None
        )
        use_unified_card = bool(
            cards_dir is not None and self.config.prefer_interactive_dispatch_card
        )

        # 解析主目标（若仅传 candidate_thread_ids 或 recommended_target 指向某会话，可自动补全主目标）
        primary_tid_input = raw_tid
        if not primary_tid_input and recommended_target_arg and recommended_target_arg != "new_session":
            primary_tid_input = recommended_target_arg
        if (
            not primary_tid_input
            and candidate_thread_ids
            and recommended_target_arg != "new_session"
        ):
            primary_tid_input = candidate_thread_ids[0]

        if not primary_tid_input and recommended_target_arg != "new_session" and not use_unified_card:
            raise ValueError("thread_id 和 prompt 均为必填参数")

        recent_sessions, recent_projects = self._collect_recent_sessions_and_projects(
            recommended_cwd=recommended_cwd_arg or None
        )

        # 场景 1：显式推荐新建会话（无特定主目标）或统一交互卡片模式
        if (
            use_unified_card
            or not primary_tid_input
            or bool(candidate_thread_ids)
            or bool(explicit_reference_ids)
            or recommended_target_arg == "new_session"
        ):
            primary_target: Optional[dict[str, Any]] = None
            primary_git_ws: Optional[dict[str, Any]] = None
            resolved_cache: dict[str, dict[str, Any]] = {}
            if primary_tid_input:
                primary_target = self._resolve_live_target(primary_tid_input)
                primary_git_ws = inspect_git_workspace(primary_target.get("cwd"))
                resolved_cache[str(primary_target["thread_id"])] = primary_target

            # 将 Router 显式传入的 reference_thread_ids 一并纳入候选列表（优先于 supplement_recent）
            merged_explicit_candidates = list(candidate_thread_ids)
            for ref_tid in explicit_reference_ids:
                if ref_tid not in merged_explicit_candidates:
                    merged_explicit_candidates.append(ref_tid)

            candidates = self._build_dispatch_candidates(
                primary_target=primary_target,
                primary_git_ws=primary_git_ws,
                candidate_thread_ids=merged_explicit_candidates,
                recommended_mode=recommended_mode,
                fork_worktree=fork_worktree,
                recent_sessions=recent_sessions,
                supplement_recent=True,
                resolved_cache=resolved_cache,
            )

            # 严格仅收集 Router 显式识别的相关会话（reference_thread_ids / thread_id / candidate_thread_ids），
            # 绝不把 supplement_recent 自动填充的无关近期会话混入「附带参考会话链接」清单
            relevant_raw_ids: list[str] = []
            relevant_raw_ids.extend(explicit_reference_ids)
            if raw_tid:
                relevant_raw_ids.append(raw_tid)
            if recommended_target_arg and recommended_target_arg != "new_session":
                relevant_raw_ids.append(recommended_target_arg)
            relevant_raw_ids.extend(candidate_thread_ids)
            reference_sessions = self._resolve_reference_sessions(
                relevant_raw_ids,
                fetch_live=True,
                resolved_cache=resolved_cache,
            )
            default_reference_ids_for_new = [
                item["thread_id"] for item in reference_sessions
            ]

            resolved_rec_target = recommended_target_arg
            if resolved_rec_target and resolved_rec_target != "new_session":
                stored_rec = self.store.get_session(resolved_rec_target)
                if stored_rec is not None:
                    resolved_rec_target = str(stored_rec["thread_id"])
            if not resolved_rec_target:
                resolved_rec_target = (
                    str(primary_target["thread_id"])
                    if primary_target is not None
                    else (
                        str(candidates[0]["thread_id"])
                        if candidates
                        else "new_session"
                    )
                )

            if (
                resolved_rec_target != "new_session"
                and primary_target is not None
                and primary_git_ws is not None
            ):
                is_busy = primary_target["status"] == "active"
                default_strategy = (
                    self._pick_default_busy_strategy(
                        recommended_mode, fork_worktree, primary_git_ws
                    )
                    if is_busy
                    else self._pick_default_idle_strategy(
                        recommended_mode, fork_worktree, primary_git_ws
                    )
                )
                curated_strategies = self._curate_confirmation_options(
                    is_busy=is_busy,
                    default_strategy=default_strategy,
                    git_workspace=primary_git_ws,
                )
                git_dirty = bool(primary_git_ws.get("dirty"))
            else:
                is_busy = False
                default_strategy = "create_new"
                curated_strategies = []
                git_dirty = False

            if not reason_text:
                if resolved_rec_target == "new_session":
                    if reference_sessions:
                        reason_text = (
                            f"本次任务需综合或承接 {len(reference_sessions)} 个相关上游会话，推荐新建独立会话并自动附带参考会话链接（也可勾选调整或切换为下方任一候选会话）。"
                        )
                    else:
                        reason_text = "未命中高度匹配的历史会话，推荐在目标项目新建独立会话（也可直接切换为下方任一候选会话）。"
                elif is_busy:
                    reason_text = (
                        f"目标会话正忙，优先建议 {DISPATCH_SHORT_LABELS[default_strategy]}；"
                        "也可在卡内改选其他候选会话或直接新建会话。"
                    )
                elif primary_target is not None and primary_target.get("archived"):
                    reason_text = (
                        "目标会话当前已归档，确认直接派发将自动取消归档并恢复续跑；"
                        "若改选分叉（fork）或仅作为参考会话，原会话将保持归档态。"
                    )
                else:
                    reason_text = (
                        f"目标会话当前空闲，推荐 {DISPATCH_SHORT_LABELS[default_strategy]} 延续既有上下文；"
                        "也可在卡内切换其他候选或新建会话。"
                    )

            # 仅在卡片可用，或确属多候选/新建会话场景时直接走统一确认载荷；
            # 若卡片不可用且为标准单目标派发，继续沿用下方单字段 MCP Elicitation 路径
            if (
                use_unified_card
                or primary_target is None
                or recommended_target_arg == "new_session"
                or len(candidate_thread_ids) > 1
                or bool(explicit_reference_ids)
            ):
                return self._build_text_fallback_payload(
                    target=primary_target,
                    prompt_text=prompt_text,
                    is_busy=is_busy,
                    git_dirty=git_dirty,
                    default_strategy=default_strategy,
                    curated_strategies=curated_strategies,
                    reason_text=reason_text,
                    fallback_reason=(
                        "interactive_dispatch_card"
                        if use_unified_card
                        else "multi_target_or_new_session"
                    ),
                    policy_drift_warning=False,
                    candidates=candidates,
                    projects=recent_projects,
                    recommended_target=resolved_rec_target,
                    recommended_cwd=recommended_cwd_arg or None,
                    recommended_title=recommended_title_arg or None,
                    default_use_worktree=bool(fork_worktree),
                    allow_any_target=True,
                    render_interactive_card=use_unified_card,
                    reference_sessions=reference_sessions,
                    explicit_reference_ids=explicit_reference_ids,
                    default_reference_ids_for_new=default_reference_ids_for_new,
                )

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
            elif target.get("archived"):
                reason_text = (
                    "目标会话当前已归档，确认直接派发将自动取消归档并恢复续跑；"
                    "若改选分叉（fork），原会话将继续保持归档态。"
                )
            else:
                reason_text = (
                    f"目标当前空闲，推荐 {DISPATCH_SHORT_LABELS[default_strategy]} 以延续既有上下文"
                )

        # 路径 B：发起单字段 MCP Elicitation 表单确认
        elicit_params = self.build_dispatch_elicitation(
            target_title=target["title"],
            short_id=target["short_id"],
            target_status="已归档" if target.get("archived") else target["status"],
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
        has_explicit_refs_arg = "reference_thread_ids" in args and isinstance(
            args.get("reference_thread_ids"), list
        )
        create_reference_ids = self._normalize_thread_id_list(
            args.get("reference_thread_ids"), max_items=8
        )

        is_high_risk = sandbox == "danger-full-access" or approval_policy == "never"
        confirmation_mode = str(args.get("_confirmation_mode") or "none")

        if is_high_risk:
            if confirmation_token:
                token_record, token_status = self._consume_confirmation_token(
                    confirmation_token, "high_risk_create", expected_target=cwd_path
                )
                if token_status == "already_executed":
                    return {
                        "status": "already_executed",
                        "confirmation_token": confirmation_token,
                        "message": "该高危创建确认单已执行过，已自动去重。",
                    }
                if token_status != "ok" or token_record is None:
                    return {
                        "status": "invalid_confirmation_token",
                        "reason": token_status,
                        "error": "高危权限确认令牌无效或已过期，请重新发起创建。",
                    }
                confirmation_mode = "text_fallback"
                chosen_decision = decision or "downgrade_safe"
                if not has_explicit_refs_arg:
                    stored_refs = (token_record.get("payload") or {}).get(
                        "reference_thread_ids"
                    )
                    if isinstance(stored_refs, list):
                        create_reference_ids = self._normalize_thread_id_list(
                            stored_refs, max_items=8
                        )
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
                        kind="high_risk_create",
                        prompt=prompt_text,
                        target_thread_id=cwd_path,
                        payload={
                            "allow_any_target": False,
                            "reference_thread_ids": create_reference_ids,
                        },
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
        referenced_sessions = self._resolve_reference_sessions(
            create_reference_ids, fetch_live=True
        )
        effective_prompt = self._attach_reference_links_to_prompt(
            prompt_text, referenced_sessions
        )
        reference_receipt = self._build_reference_receipt(referenced_sessions)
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

        injected_ok = (
            self._inject_reference_sessions_context(
                client, new_tid, referenced_sessions
            )
            if referenced_sessions
            else False
        )
        turn_resp = client.request(
            "turn/start",
            {"threadId": new_tid, "input": build_text_input(effective_prompt)},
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
            detail={
                "sandbox": sandbox,
                "approval_policy": approval_policy,
                **(
                    {"referenced_thread_ids": [r["thread_id"] for r in referenced_sessions]}
                    if referenced_sessions
                    else {}
                ),
            },
        )
        created_payload: dict[str, Any] = {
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
        if reference_receipt:
            created_payload["referenced_sessions"] = reference_receipt
            created_payload["reference_context_injected"] = injected_ok
        return created_payload

    def _tool_alerts_control(self, args: dict[str, Any]) -> dict[str, Any]:
        """实现 alerts_control：查询、确认（ack）、静默（mute/unmute）告警，以及屏蔽/恢复滞留跟进提醒。"""
        action = str(args.get("action") or "").strip()
        raw_tid = str(args.get("thread_id") or "").strip()
        event_id = str(args.get("event_id") or "").strip() or None
        duration_minutes = int(args.get("duration_minutes") or 60)
        scope = str(args.get("scope") or "current_turn").strip()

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

        if action == "suppress_followup":
            if not resolved_tid:
                raise ValueError("action=suppress_followup 时必须提供 thread_id")
            if scope not in ("current_turn", "session"):
                raise ValueError("scope 仅支持 current_turn 或 session")
            res = self.store.set_followup_suppression(
                resolved_tid, suppressed=True, scope=scope
            )
            if res is None:
                raise ValueError(f"未找到受管会话: {raw_tid}")
            return {
                "action": "suppress_followup",
                **res,
                "thread_url": self._thread_url(res["thread_id"]),
                "note": (
                    "已永久屏蔽该会话的已读未续滞留提醒（随时可通过 unsuppress_followup 恢复）。"
                    if scope == "session"
                    else "已屏蔽本轮后续滞留提醒；当该会话开始新回合后将自动恢复正常提醒。"
                ),
            }

        if action == "unsuppress_followup":
            if not resolved_tid:
                raise ValueError("action=unsuppress_followup 时必须提供 thread_id")
            res = self.store.set_followup_suppression(resolved_tid, suppressed=False)
            if res is None:
                raise ValueError(f"未找到受管会话: {raw_tid}")
            return {
                "action": "unsuppress_followup",
                **res,
                "thread_url": self._thread_url(res["thread_id"]),
            }

        raise ValueError(f"不支持的 alerts_control action: {action}")

    @staticmethod
    def _serialize_schedule(schedule: dict[str, Any]) -> dict[str, Any]:
        """将数据库定时任务记录格式化为面向 Router 展示的紧凑结构。"""
        return {
            "schedule_id": schedule["schedule_id"],
            "name": schedule["name"],
            "prompt": schedule["prompt"],
            "schedule_kind": schedule["schedule_kind"],
            "schedule_summary": describe_schedule(schedule),
            "interval_minutes": schedule["interval_minutes"],
            "align_to_clock": schedule["align_to_clock"],
            "daily_time": schedule["daily_time"],
            "weekdays": schedule["weekdays"],
            "run_at": schedule["run_at"],
            "only_if_active": schedule["only_if_active"],
            "enabled": schedule["enabled"],
            "state": schedule["state"],
            "next_run_at": schedule["next_run_at"],
            "next_run_at_local": format_local_time(schedule["next_run_at"]),
            "pending_slot_key": schedule["pending_slot_key"],
            "retry_count": schedule["retry_count"],
            "next_retry_at_local": format_local_time(schedule["next_retry_at"]),
            "last_run_at_local": format_local_time(schedule["last_run_at"]),
            "last_turn_id": schedule["last_turn_id"],
            "last_status": schedule["last_status"],
            "last_error": schedule["last_error"],
            "run_count": schedule["run_count"],
        }

    @staticmethod
    def _resolve_schedule_timing_args(
        args: dict[str, Any],
        *,
        now_ts: float,
        existing: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """校验并归一化 once / interval / daily 调度参数，返回持久化列与首次 next_run_at。"""
        raw_kind = str(args.get("schedule_kind") or "").strip()
        delay_minutes = args.get("delay_minutes")
        raw_run_at = args.get("run_at")
        interval_minutes = args.get("interval_minutes")
        has_align_arg = "align_to_clock" in args and args["align_to_clock"] is not None
        raw_daily_time = (
            str(args["daily_time"]).strip()
            if args.get("daily_time") is not None
            else None
        )
        has_weekdays_arg = "weekdays" in args and args["weekdays"] is not None

        has_once = delay_minutes is not None or raw_run_at is not None
        has_interval = interval_minutes is not None
        has_daily = raw_daily_time is not None and raw_daily_time != ""

        if sum([has_once, has_interval, has_daily]) > 1:
            raise ValueError(
                "只能选择一种定时模式：once（delay_minutes/run_at）、"
                "interval（interval_minutes）或 daily（daily_time）"
            )

        if raw_kind:
            schedule_kind = raw_kind
        elif has_once:
            schedule_kind = "once"
        elif has_interval:
            schedule_kind = "interval"
        elif has_daily:
            schedule_kind = "daily"
        elif existing is not None:
            schedule_kind = str(existing["schedule_kind"])
        else:
            raise ValueError(
                "创建定时任务必须提供时间参数（delay_minutes / run_at / interval_minutes / daily_time）"
            )

        if schedule_kind not in ("once", "interval", "daily"):
            raise ValueError(f"不支持的 schedule_kind: {schedule_kind!r}")

        same_kind = existing is not None and existing["schedule_kind"] == schedule_kind

        if schedule_kind == "once":
            if has_interval or has_daily:
                raise ValueError("once 模式不能同时传入 interval_minutes 或 daily_time")
            parsed_run_at: Optional[int] = None
            if raw_run_at is not None:
                parsed_run_at = parse_run_at(raw_run_at, now_ts=now_ts)
            elif delay_minutes is None and same_kind and existing is not None:
                parsed_run_at = existing.get("run_at")
            next_run_at, resolved_run_at = compute_initial_next_run_at(
                schedule_kind="once",
                now_ts=now_ts,
                delay_minutes=delay_minutes,
                run_at=parsed_run_at,
            )
            return {
                "schedule_kind": "once",
                "interval_minutes": None,
                "align_to_clock": False,
                "daily_time": None,
                "weekdays": [],
                "run_at": resolved_run_at,
                "next_run_at": next_run_at,
            }

        if schedule_kind == "interval":
            if has_once or has_daily:
                raise ValueError("interval 模式不能同时传入 delay_minutes、run_at 或 daily_time")
            eff_interval = (
                interval_minutes
                if interval_minutes is not None
                else (existing.get("interval_minutes") if same_kind and existing else None)
            )
            eff_align = (
                bool(args["align_to_clock"])
                if has_align_arg
                else (bool(existing.get("align_to_clock")) if same_kind and existing else False)
            )
            next_run_at, _ = compute_initial_next_run_at(
                schedule_kind="interval",
                now_ts=now_ts,
                interval_minutes=eff_interval,
                align_to_clock=eff_align,
            )
            return {
                "schedule_kind": "interval",
                "interval_minutes": int(eff_interval),
                "align_to_clock": eff_align,
                "daily_time": None,
                "weekdays": [],
                "run_at": None,
                "next_run_at": next_run_at,
            }

        # daily 模式
        if has_once or has_interval:
            raise ValueError("daily 模式不能同时传入 delay_minutes、run_at 或 interval_minutes")
        eff_daily_time = (
            raw_daily_time
            if has_daily
            else (existing.get("daily_time") if same_kind and existing else None)
        )
        if not eff_daily_time:
            raise ValueError("daily 模式必须提供 HH:MM 格式的 daily_time")
        parse_daily_time(eff_daily_time)
        eff_weekdays = (
            normalize_weekdays(args.get("weekdays"))
            if has_weekdays_arg
            else (list(existing.get("weekdays") or []) if same_kind and existing else [])
        )
        next_run_at, _ = compute_initial_next_run_at(
            schedule_kind="daily",
            now_ts=now_ts,
            daily_time=eff_daily_time,
            weekdays=eff_weekdays,
        )
        return {
            "schedule_kind": "daily",
            "interval_minutes": None,
            "align_to_clock": False,
            "daily_time": eff_daily_time,
            "weekdays": eff_weekdays,
            "run_at": None,
            "next_run_at": next_run_at,
        }

    def _require_schedule(self, args: dict[str, Any]) -> dict[str, Any]:
        """按必填 schedule_id 或短前缀查回定时任务，不存在时抛出清晰错误。"""
        raw_sid = str(args.get("schedule_id") or "").strip()
        if not raw_sid:
            raise ValueError("必须提供 schedule_id")
        existing = self.store.get_schedule(raw_sid)
        if existing is None:
            raise ValueError(f"未找到定时任务: {raw_sid}")
        return existing

    def _tool_schedules_control(self, args: dict[str, Any]) -> dict[str, Any]:
        """实现 schedules_control：通用定时/延迟任务的 list/create/update/pause/resume/delete/trigger_now。"""
        action = str(args.get("action") or "").strip()
        now_ts = time.time()
        now_local = format_local_time(now_ts)

        if action == "list":
            include_completed = bool(args.get("include_completed", True))
            rows = self.store.list_schedules(include_completed=include_completed)
            return {
                "action": "list",
                "now_local": now_local,
                "count": len(rows),
                "schedules": [self._serialize_schedule(row) for row in rows],
            }

        if action == "create":
            prompt = str(args.get("prompt") or "").strip()
            if not prompt:
                raise ValueError("action=create 时 prompt 不能为空")
            timing = self._resolve_schedule_timing_args(args, now_ts=now_ts)
            name = str(args.get("name") or "").strip() or truncate_text(prompt, 24)
            only_if_active = bool(args.get("only_if_active", False))
            created = self.store.create_schedule(
                name=name,
                prompt=prompt,
                schedule_kind=timing["schedule_kind"],
                next_run_at=timing["next_run_at"],
                interval_minutes=timing["interval_minutes"],
                align_to_clock=timing["align_to_clock"],
                daily_time=timing["daily_time"],
                weekdays=timing["weekdays"],
                run_at=timing["run_at"],
                only_if_active=only_if_active,
                now_ts=now_ts,
            )
            return {
                "action": "create",
                "now_local": now_local,
                "schedule": self._serialize_schedule(created),
            }

        if action == "update":
            existing = self._require_schedule(args)
            updates: dict[str, Any] = {}
            if "name" in args and args["name"] is not None:
                new_name = str(args["name"]).strip()
                if not new_name:
                    raise ValueError("name 不能为空字符串")
                updates["name"] = new_name
            if "prompt" in args and args["prompt"] is not None:
                new_prompt = str(args["prompt"]).strip()
                if not new_prompt:
                    raise ValueError("prompt 不能为空字符串")
                updates["prompt"] = new_prompt
            if "only_if_active" in args and args["only_if_active"] is not None:
                updates["only_if_active"] = bool(args["only_if_active"])

            timing_keys = (
                "schedule_kind",
                "delay_minutes",
                "run_at",
                "interval_minutes",
                "align_to_clock",
                "daily_time",
                "weekdays",
            )
            if any(key in args and args[key] is not None for key in timing_keys):
                timing = self._resolve_schedule_timing_args(
                    args, now_ts=now_ts, existing=existing
                )
                updates.update(timing)
                # 调度时间调整后清理旧待发槽位与重试计数，防止过期槽位误发
                updates["pending_slot_key"] = None
                updates["pending_due_at"] = None
                updates["retry_count"] = 0
                updates["next_retry_at"] = None
                if existing["state"] == "completed":
                    updates["state"] = "active"
                    updates["enabled"] = True
                    updates["last_status"] = "updated"

            if not updates:
                raise ValueError("action=update 至少需要提供一个待修改字段")
            updated = self.store.update_schedule(
                existing["schedule_id"], now_ts=now_ts, **updates
            )
            assert updated is not None
            return {
                "action": "update",
                "now_local": now_local,
                "schedule": self._serialize_schedule(updated),
            }

        if action == "pause":
            existing = self._require_schedule(args)
            if existing["state"] == "completed":
                raise ValueError("该一次性任务已完成，无需暂停")
            updated = self.store.update_schedule(
                existing["schedule_id"],
                now_ts=now_ts,
                enabled=False,
                state="paused",
                pending_slot_key=None,
                pending_due_at=None,
                retry_count=0,
                next_retry_at=None,
                last_status="paused",
            )
            assert updated is not None
            return {
                "action": "pause",
                "now_local": now_local,
                "schedule": self._serialize_schedule(updated),
            }

        if action == "resume":
            existing = self._require_schedule(args)
            if existing["state"] == "completed":
                raise ValueError("该一次性任务已完成，请通过 update 指定新时间或重新创建")
            if existing["schedule_kind"] == "once":
                orig_run_at = existing.get("run_at")
                if orig_run_at is None or float(orig_run_at) <= now_ts:
                    raise ValueError(
                        "原一次性触发时间已过期，请使用 update 指定新的 delay_minutes 或 run_at"
                    )
                new_next = float(orig_run_at)
            else:
                # 恢复时强制按当前时间重新计算严格未来的下一槽位，绝不补发暂停期间错过的旧周期
                new_next, _ = compute_initial_next_run_at(
                    schedule_kind=existing["schedule_kind"],
                    now_ts=now_ts,
                    interval_minutes=existing.get("interval_minutes"),
                    align_to_clock=bool(existing.get("align_to_clock")),
                    daily_time=existing.get("daily_time"),
                    weekdays=existing.get("weekdays"),
                )
            updated = self.store.update_schedule(
                existing["schedule_id"],
                now_ts=now_ts,
                enabled=True,
                state="active",
                next_run_at=new_next,
                pending_slot_key=None,
                pending_due_at=None,
                retry_count=0,
                next_retry_at=None,
                last_status="resumed",
                last_error=None,
            )
            assert updated is not None
            return {
                "action": "resume",
                "now_local": now_local,
                "schedule": self._serialize_schedule(updated),
            }

        if action == "delete":
            existing = self._require_schedule(args)
            deleted = self.store.delete_schedule(existing["schedule_id"])
            return {
                "action": "delete",
                "now_local": now_local,
                "deleted": deleted,
                "schedule_id": existing["schedule_id"],
                "name": existing["name"],
            }

        if action == "trigger_now":
            existing = self._require_schedule(args)
            if existing["state"] != "active" or not existing["enabled"]:
                raise ValueError(
                    "该任务当前未启用（paused/completed），请先 resume 后再 trigger_now，或重新创建"
                )
            slot_epoch = int(now_ts)
            manual_key = f"sched:{existing['schedule_id']}:manual:{slot_epoch}"
            if manual_key == existing.get("last_slot_key"):
                manual_key = f"sched:{existing['schedule_id']}:manual:{slot_epoch + 1}"
            # 手动立即执行仅写入 pending_slot_key，不改动原有周期任务的 next_run_at
            updated = self.store.update_schedule(
                existing["schedule_id"],
                now_ts=now_ts,
                pending_slot_key=manual_key,
                pending_due_at=now_ts,
                retry_count=0,
                next_retry_at=None,
                last_status="queued_manual",
            )
            assert updated is not None
            return {
                "action": "trigger_now",
                "now_local": now_local,
                "queued": True,
                "slot_key": manual_key,
                "note": "已写入立即执行槽位；当前回合结束后守护进程将自动启动新回合执行，且不影响原有周期计划。",
                "schedule": self._serialize_schedule(updated),
            }

        raise ValueError(f"不支持的 schedules_control action: {action}")

    @staticmethod
    def _apply_list_delta(
        existing: list[str],
        *,
        replace: Optional[list[Any]] = None,
        add: Optional[list[Any]] = None,
        remove: Optional[list[Any]] = None,
        is_thread_list: bool = False,
    ) -> list[str]:
        """对项目、关键词或会话 ID 规则列表执行全量替换或增量增删，并规范化去重。"""
        base = normalize_str_list(replace) if replace is not None else list(existing)
        if add:
            base = normalize_str_list([*base, *add])
        if remove:
            rm_items = [str(item or "").strip().lower() for item in remove if str(item or "").strip()]
            filtered: list[str] = []
            for val in base:
                val_low = val.lower()
                matched_rm = False
                for rm in rm_items:
                    if val_low == rm:
                        matched_rm = True
                        break
                    if is_thread_list and len(rm) >= 6 and (val_low.startswith(rm) or rm.startswith(val_low)):
                        matched_rm = True
                        break
                if not matched_rm:
                    filtered.append(val)
            base = filtered
        return base

    def _format_focus_matches(
        self,
        focus: dict[str, Any],
        *,
        all_sessions: Optional[list[dict[str, Any]]] = None,
        match_cache: Optional[dict[tuple[str, str], dict[str, Any]]] = None,
    ) -> list[dict[str, Any]]:
        """计算高优关注项当前命中的受管顶层会话列表，并附带可点击深链与命中原因。"""
        router_tid = self.store.get_meta("router_thread_id")
        sessions = (
            all_sessions
            if all_sessions is not None
            else self.store.list_top_level_sessions(
                scope="all", exclude_thread_id=router_tid
            )
        )
        matched = filter_focus_sessions(
            sessions, focus, match_cache=match_cache, store=self.store
        )
        effective_host_id = resolve_thread_link_host_id(self.config, self.store)
        formatted: list[dict[str, Any]] = []
        for sess in matched:
            tid = str(sess["thread_id"])
            formatted.append(
                {
                    "thread_id": tid,
                    "short_id": tid[:8],
                    "thread_url": build_thread_url(tid, host_id=effective_host_id),
                    "display_title": sess.get("display_title") or sess.get("name") or tid[:8],
                    "project": infer_project_name(sess.get("cwd")),
                    "status": sess.get("status"),
                    "match_reason": sess.get("match_reason"),
                }
            )
        return formatted

    def _run_sync_topic_match(
        self,
        focus: dict[str, Any],
        *,
        now_ts: float,
        force: bool = False,
    ) -> Optional[dict[str, Any]]:
        """对 scope='topic' 的高优关注项同步执行一次批量语义判别，确保确认卡片立即呈现精确结果。"""
        if normalize_focus_scope(focus.get("scope")) != "topic":
            return None
        router_tid = self.store.get_meta("router_thread_id")
        try:
            manager = PriorityManager(self._get_app_client(), self.store, self.config)
            return manager.judge_focus_matches(
                focus,
                now_ts=now_ts,
                exclude_thread_id=router_tid,
                force=force,
            )
        except Exception as exc:
            # 严格遵守不降级粗糙 OR：无法连通 app-server 时仅记告警并保留已有缓存/显式绑定
            LOGGER.warning("同步语义高优匹配跳过（app-server 不可用）: %s", exc)
            return {
                "focus_id": str(focus.get("focus_id") or ""),
                "skipped": "app_server_unavailable",
                "error": truncate_text(str(exc), 160),
            }

    def _resolve_priority_focus_arg(self, args: dict[str, Any]) -> dict[str, Any]:
        """从参数 focus_id 或 name 定位已有高优关注项；不存在时抛出清晰错误。"""
        key = str(args.get("focus_id") or args.get("name") or "").strip()
        if not key:
            raise ValueError("请提供 focus_id 或高优关注项名称 name")
        focus = self.store.get_priority_focus(key)
        if focus is None:
            raise ValueError(f"未找到高优关注项: {key}")
        return focus

    def _render_focus_card_safe(
        self, focus: dict[str, Any], matched_sessions: list[dict[str, Any]]
    ) -> Optional[dict[str, str]]:
        """安全生成高优关注确认卡，失败时温和降级为 None。"""
        if not self.config.enable_interactive_cards:
            return None
        try:
            effective_host_id = resolve_thread_link_host_id(self.config, self.store)
            return write_priority_focus_card(
                focus,
                matched_sessions,
                config=self.config,
                store=self.store,
                host_id=effective_host_id,
            )
        except Exception as exc:
            LOGGER.warning("生成高优关注确认卡失败，自动降级文本输出: %s", exc)
            return None

    def _tool_priorities_control(self, args: dict[str, Any]) -> dict[str, Any]:
        """实现 priorities_control：高优关注项全生命周期管理与关联会话 TODO 主动扫描/处置。"""
        action = str(args.get("action") or "").strip().lower()
        now_ts = time.time()
        effective_host_id = resolve_thread_link_host_id(self.config, self.store)
        router_tid = self.store.get_meta("router_thread_id")

        if action == "list":
            include_normal = bool(args.get("include_normal", False))
            focuses = self.store.list_priority_focuses(
                state=None if include_normal else "active"
            )
            all_sessions = self.store.list_top_level_sessions(
                scope="all", exclude_thread_id=router_tid
            )
            match_cache = self.store.get_priority_match_cache()
            items: list[dict[str, Any]] = []
            for focus in focuses:
                matched = (
                    self._format_focus_matches(
                        focus,
                        all_sessions=all_sessions,
                        match_cache=match_cache,
                    )
                    if focus["state"] == "active"
                    else []
                )
                open_todos = self.store.list_priority_todos(
                    focus_id=focus["focus_id"],
                    states=["proposed", "snoozed", "accepted"],
                    limit=20,
                )
                items.append(
                    {
                        **focus,
                        "last_user_engagement_local": format_local_time(
                            focus.get("last_user_engagement_at")
                        ),
                        "fadeout_cooldown_until_local": format_local_time(
                            focus.get("fadeout_cooldown_until")
                        ),
                        "matched_count": len(matched),
                        "matched_sessions": matched,
                        "open_todo_count": len(open_todos),
                    }
                )
            return {
                "action": "list",
                "count": len(items),
                "focuses": items,
            }

        if action == "set":
            projects = normalize_str_list(args.get("projects"))
            keywords = normalize_str_list(args.get("keywords"))
            pinned = normalize_str_list(args.get("pinned_thread_ids"))
            excluded = normalize_str_list(args.get("excluded_thread_ids"))
            raw_name = str(args.get("name") or "").strip()
            if not raw_name:
                if projects:
                    raw_name = projects[0]
                elif keywords:
                    raw_name = keywords[0]
                else:
                    raise ValueError("action=set 至少需要提供 name、projects 或 keywords")
            description = str(args.get("description") or "").strip()

            # 若用户只给了主题名而未拆出项目/关键词/绑定会话，自动把主题名作为关键词兜底匹配
            if not projects and not keywords and not pinned:
                keywords = [raw_name]

            lookup_key = str(args.get("focus_id") or raw_name).strip()
            existing = self.store.get_priority_focus(lookup_key)
            raw_scope = args.get("scope")
            if existing is not None:
                merged_projects = normalize_str_list([*existing["projects"], *projects])
                merged_keywords = normalize_str_list([*existing["keywords"], *keywords])
                merged_pinned = normalize_str_list(
                    [*existing["pinned_thread_ids"], *pinned]
                )
                merged_excluded = normalize_str_list(
                    [*existing["excluded_thread_ids"], *excluded]
                )
                focus = self.store.update_priority_focus(
                    existing["focus_id"],
                    name=raw_name,
                    description=description or existing["description"],
                    projects=merged_projects,
                    keywords=merged_keywords,
                    pinned_thread_ids=merged_pinned,
                    excluded_thread_ids=merged_excluded,
                    scope=(
                        normalize_focus_scope(raw_scope)
                        if raw_scope is not None
                        else None
                    ),
                    state="active",
                    reset_initial_scan=(existing["state"] != "active"),
                    now_ts=int(now_ts),
                )
                assert focus is not None
                created_flag = False
            else:
                focus = self.store.create_priority_focus(
                    name=raw_name,
                    description=description,
                    projects=projects,
                    keywords=keywords,
                    pinned_thread_ids=pinned,
                    excluded_thread_ids=excluded,
                    scope=(
                        normalize_focus_scope(raw_scope)
                        if raw_scope is not None
                        else "topic"
                    ),
                    now_ts=int(now_ts),
                )
                created_flag = True

            match_res = self._run_sync_topic_match(focus, now_ts=now_ts)
            matched = self._format_focus_matches(focus)
            card_info = self._render_focus_card_safe(focus, matched)
            payload: dict[str, Any] = {
                "status": "ok",
                "action": "set",
                "created": created_flag,
                "focus": focus,
                "matched_count": len(matched),
                "matched_sessions": matched,
                "initial_scan_queued": not bool(focus.get("initial_scan_done")),
                "cadence": {
                    "read_idle_first_minutes": round(
                        self.config.high_priority_read_idle_seconds / 60, 1
                    ),
                    "approval_timeout_minutes": round(
                        self.config.high_priority_approval_timeout_seconds / 60, 1
                    ),
                    "silent_hang_minutes": round(
                        self.config.high_priority_silent_hang_seconds / 60, 1
                    ),
                    "summary_heartbeat_seconds": self.config.high_priority_summary_heartbeat_seconds,
                    "push_turn_milestones": self.config.high_priority_push_milestones,
                    "todo_scan_interval_hours": round(
                        self.config.priority_todo_scan_interval_seconds / 3600, 1
                    ),
                    "todo_session_settle_minutes": round(
                        self.config.priority_todo_session_settle_seconds / 60, 1
                    ),
                },
            }
            if match_res is not None:
                payload["match_judge"] = match_res
            if card_info is not None:
                payload["card_path"] = card_info["card_path"]
                payload["card_reference"] = card_info["card_reference"]
            return payload

        if action == "update":
            focus = self._resolve_priority_focus_arg(args)
            new_projects = self._apply_list_delta(
                focus["projects"],
                replace=args.get("projects"),
                add=args.get("add_projects"),
                remove=args.get("remove_projects"),
            )
            new_keywords = self._apply_list_delta(
                focus["keywords"],
                replace=args.get("keywords"),
                add=args.get("add_keywords"),
                remove=args.get("remove_keywords"),
            )
            new_pinned = self._apply_list_delta(
                focus["pinned_thread_ids"],
                replace=args.get("pinned_thread_ids"),
                add=args.get("add_pinned_thread_ids"),
                remove=args.get("remove_pinned_thread_ids"),
                is_thread_list=True,
            )
            new_excluded = self._apply_list_delta(
                focus["excluded_thread_ids"],
                replace=args.get("excluded_thread_ids"),
                add=args.get("add_excluded_thread_ids"),
                remove=args.get("remove_excluded_thread_ids"),
                is_thread_list=True,
            )
            # 若用户显式排除某个原本被 pinned 的会话，自动同步从 pinned 移除，保持规则无矛盾
            if args.get("add_excluded_thread_ids"):
                new_pinned = self._apply_list_delta(
                    new_pinned,
                    remove=args.get("add_excluded_thread_ids"),
                    is_thread_list=True,
                )
            updated = self.store.update_priority_focus(
                focus["focus_id"],
                name=(
                    str(args["name"]).strip()
                    if args.get("name") and str(args["name"]).strip()
                    else None
                ),
                description=(
                    str(args["description"]).strip()
                    if args.get("description") is not None
                    else None
                ),
                projects=new_projects,
                keywords=new_keywords,
                pinned_thread_ids=new_pinned,
                excluded_thread_ids=new_excluded,
                scope=(
                    normalize_focus_scope(args["scope"])
                    if args.get("scope") is not None
                    else None
                ),
                now_ts=int(now_ts),
            )
            assert updated is not None
            match_res = self._run_sync_topic_match(updated, now_ts=now_ts)
            matched = self._format_focus_matches(updated)
            card_info = self._render_focus_card_safe(updated, matched)
            payload = {
                "status": "ok",
                "action": "update",
                "focus": updated,
                "matched_count": len(matched),
                "matched_sessions": matched,
            }
            if match_res is not None:
                payload["match_judge"] = match_res
            if card_info is not None:
                payload["card_path"] = card_info["card_path"]
                payload["card_reference"] = card_info["card_reference"]
            return payload

        if action in ("downgrade", "remove", "unset"):
            focus = self._resolve_priority_focus_arg(args)
            updated = self.store.update_priority_focus(
                focus["focus_id"],
                state="normal",
                now_ts=int(now_ts),
            )
            assert updated is not None
            self.store.update_priority_focus_fadeout(
                updated["focus_id"], candidate_since=None
            )
            return {
                "status": "ok",
                "action": "downgrade",
                "focus_id": updated["focus_id"],
                "name": updated["name"],
                "state": updated["state"],
                "message": f"已将「{updated['name']}」降回普通优先级，相关会话恢复普通跟进节奏。",
            }

        if action == "keep_high":
            focus = self._resolve_priority_focus_arg(args)
            if focus["state"] != "active":
                updated = self.store.update_priority_focus(
                    focus["focus_id"], state="active", now_ts=int(now_ts)
                )
                assert updated is not None
                focus = updated
            cooldown_until = int(now_ts + self.config.priority_fadeout_cooldown_seconds)
            self.store.touch_priority_focus_engagement(
                focus["focus_id"],
                engaged_at=int(now_ts),
                reset_fadeout=True,
                cooldown_until=cooldown_until,
            )
            return {
                "status": "ok",
                "action": "keep_high",
                "focus_id": focus["focus_id"],
                "name": focus["name"],
                "cooldown_until": cooldown_until,
                "cooldown_until_local": format_local_time(cooldown_until),
                "message": f"已继续保持「{focus['name']}」为高优优先级（7 天内不再询问消退）。",
            }

        if action == "list_todos":
            focus_id: Optional[str] = None
            if args.get("focus_id") or args.get("name"):
                focus = self._resolve_priority_focus_arg(args)
                focus_id = focus["focus_id"]
            source_tid: Optional[str] = None
            if args.get("thread_id"):
                sess = self.store.get_session(str(args["thread_id"]).strip())
                source_tid = sess["thread_id"] if sess is not None else str(args["thread_id"]).strip()
            states = normalize_str_list(args.get("states")) or None
            todos = self.store.list_priority_todos(
                focus_id=focus_id,
                states=states,
                source_thread_id=source_tid,
                limit=50,
            )
            enriched_todos: list[dict[str, Any]] = []
            for item in todos:
                src_sess = self.store.get_session(str(item["source_thread_id"]))
                src_title = (
                    (src_sess.get("display_title") or src_sess.get("name"))
                    if src_sess
                    else str(item["source_thread_id"])[:8]
                )
                enriched_todos.append(
                    {
                        **item,
                        "source_short_id": str(item["source_thread_id"])[:8],
                        "source_title": str(src_title),
                        "source_thread_url": build_thread_url(
                            str(item["source_thread_id"]), host_id=effective_host_id
                        ),
                        "snoozed_until_local": format_local_time(item.get("snoozed_until")),
                    }
                )
            return {
                "action": "list_todos",
                "count": len(enriched_todos),
                "todos": enriched_todos,
            }

        if action == "act_todo":
            todo_id = str(args.get("todo_id") or "").strip()
            todo_action = str(args.get("todo_action") or "").strip().lower()
            if not todo_id:
                raise ValueError("action=act_todo 必须提供 todo_id")
            if todo_action not in ("accept", "snooze", "dismiss", "done"):
                raise ValueError(
                    f"不支持的 todo_action: {todo_action}（仅支持 accept/snooze/dismiss/done）"
                )
            todo = self.store.get_priority_todo(todo_id)
            if todo is None:
                raise ValueError(f"未找到待办: {todo_id}")

            state_map = {
                "accept": "accepted",
                "snooze": "snoozed",
                "dismiss": "dismissed",
                "done": "done",
            }
            snoozed_until: Optional[int] = None
            if todo_action == "snooze":
                snooze_hours = max(0.5, float(args.get("snooze_hours") or 24.0))
                snoozed_until = int(now_ts + snooze_hours * 3600)
            updated = self.store.update_priority_todo_state(
                todo["todo_id"],
                state=state_map[todo_action],
                snoozed_until=snoozed_until,
                now_ts=int(now_ts),
            )
            assert updated is not None

            src_tid = str(updated["source_thread_id"])
            src_sess = self.store.get_session(src_tid)
            src_title = (
                (src_sess.get("display_title") or src_sess.get("name"))
                if src_sess
                else src_tid[:8]
            )
            result: dict[str, Any] = {
                "status": "ok",
                "action": "act_todo",
                "todo_action": todo_action,
                "todo": {
                    **updated,
                    "source_short_id": src_tid[:8],
                    "source_title": str(src_title),
                    "source_thread_url": build_thread_url(
                        src_tid, host_id=effective_host_id
                    ),
                    "snoozed_until_local": format_local_time(updated.get("snoozed_until")),
                },
            }
            if todo_action == "accept":
                # 用户决定推进该高优待办，刷新父高优项用户投入时间并重置消退消抖
                self.store.touch_priority_focus_engagement(
                    updated["focus_id"],
                    engaged_at=int(now_ts),
                    reset_fadeout=True,
                )
                ref_ids = list(updated.get("related_thread_ids") or [])
                if src_tid not in ref_ids:
                    ref_ids = [src_tid, *ref_ids]
                result["dispatch_hint"] = {
                    "prompt": updated["action_prompt"],
                    "source_thread_id": src_tid,
                    "source_title": str(src_title),
                    "source_thread_url": build_thread_url(
                        src_tid, host_id=effective_host_id
                    ),
                    "reference_thread_ids": ref_ids,
                    "recommended_cwd": src_sess.get("cwd") if src_sess else None,
                    "recommended_title": truncate_text(updated["title"], 24),
                    "instruction": (
                        "请立即调用 session_dispatch（传入上述 prompt、source_thread_id/reference_thread_ids 与推荐目录）"
                        "弹出统一派发确认卡片，让用户确认回原会话继续、分叉 Worktree 还是新建会话后再下发。"
                    ),
                }
            return result

        if action == "scan_now":
            targets: list[dict[str, Any]] = []
            if args.get("focus_id") or args.get("name"):
                targets = [self._resolve_priority_focus_arg(args)]
            else:
                targets = self.store.list_priority_focuses(state="active")[:3]
            if not targets:
                return {
                    "status": "ok",
                    "action": "scan_now",
                    "scanned": [],
                    "todos": [],
                    "message": "当前没有活跃的高优关注项可扫描。",
                }

            manager = PriorityManager(self._get_app_client(), self.store, self.config)
            scan_results: list[dict[str, Any]] = []
            all_proposed: list[dict[str, Any]] = []
            card_references: list[str] = []
            card_paths: list[str] = []

            for focus in targets:
                match_res: Optional[dict[str, Any]] = None
                if normalize_focus_scope(focus.get("scope")) == "topic":
                    match_res = manager.judge_focus_matches(
                        focus,
                        now_ts=now_ts,
                        exclude_thread_id=router_tid,
                        force=False,
                    )
                res = manager.scan_focus_todos(
                    focus,
                    now_ts=now_ts,
                    force=True,
                    exclude_thread_id=router_tid,
                )
                entry_res: dict[str, Any] = {"focus_name": focus["name"], **res}
                if match_res is not None:
                    entry_res["match_judge"] = match_res
                scan_results.append(entry_res)
                proposed = self.store.list_priority_todos(
                    focus_id=focus["focus_id"],
                    states=["proposed"],
                    limit=max(1, int(self.config.priority_todo_max_per_push)),
                )
                formatted_items: list[dict[str, Any]] = []
                for item in proposed:
                    src_tid = str(item["source_thread_id"])
                    src_sess = self.store.get_session(src_tid)
                    src_title = (
                        (src_sess.get("display_title") or src_sess.get("name"))
                        if src_sess
                        else src_tid[:8]
                    )
                    entry = {
                        **item,
                        "source_short_id": src_tid[:8],
                        "source_title": str(src_title),
                        "source_thread_url": build_thread_url(
                            src_tid, host_id=effective_host_id
                        ),
                    }
                    formatted_items.append(entry)
                    all_proposed.append(entry)

                if formatted_items:
                    # 已通过手动 scan_now 当场呈现给用户的 proposed TODO 标记为 prompted，避免 Daemon 15s 后重复推送同一批
                    self.store.mark_priority_todos_prompted(
                        [t["todo_id"] for t in formatted_items], now_ts=int(now_ts)
                    )
                    if self.config.enable_interactive_cards:
                        try:
                            card_info = write_priority_todo_card(
                                focus_id=focus["focus_id"],
                                focus_name=focus["name"],
                                todos=formatted_items,
                                config=self.config,
                                store=self.store,
                                host_id=effective_host_id,
                            )
                            if card_info is not None:
                                card_references.append(card_info["card_reference"])
                                card_paths.append(card_info["card_path"])
                        except Exception as exc:
                            LOGGER.warning("scan_now 生成 TODO 交互卡片失败: %s", exc)

            response_obj: dict[str, Any] = {
                "status": "ok",
                "action": "scan_now",
                "scanned": scan_results,
                "todo_count": len(all_proposed),
                "todos": all_proposed,
            }
            if card_references:
                response_obj["card_reference"] = card_references[0]
                response_obj["card_path"] = card_paths[0]
                response_obj["card_references"] = card_references
                response_obj["card_paths"] = card_paths
            return response_obj

        raise ValueError(
            f"不支持的 priorities_control action: {action}"
            "（仅支持 list/set/update/downgrade/keep_high/list_todos/act_todo/scan_now）"
        )

    # ---------- 请求分发与主循环 ----------

    def dispatch_tool(self, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        """按工具名路由至具体处理方法。"""
        if not self._is_cwd_allowed():
            raise PermissionError(self._cwd_denied_message())
        handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
            "sessions_list": self._tool_sessions_list,
            "session_detail": self._tool_session_detail,
            "session_dispatch": self._tool_session_dispatch,
            "session_create": self._tool_session_create,
            "alerts_control": self._tool_alerts_control,
            "schedules_control": self._tool_schedules_control,
            "priorities_control": self._tool_priorities_control,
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
            if not self._is_cwd_allowed():
                if not self._cwd_blocked_logged:
                    LOGGER.warning("%s（tools/list 返回空列表）", self._cwd_denied_message())
                    self._cwd_blocked_logged = True
                self._send_msg(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"tools": []},
                    }
                )
                return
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
