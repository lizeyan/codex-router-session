"""单一 Router Session 生命周期管理：初始化、侧边栏内置置顶（Pinned）与误删/归档自愈。

关键设计约束（对齐 v1.2 产品设计文档 + Spike 2/3/4 实测）：
1. 单实例绑定：在 router_meta 中持久化唯一的 router_thread_id 与 router_section_id，
   会话窗口与 SQLite 全局状态库彻底解耦，重建 Router 会话不会丢失任何历史会话摘要。
2. 强制权限锁定：Router 会话固定以 sandbox="read-only"、approvalPolicy="on-request" 创建，
   确保 MCP Elicitation 单字段确认卡片不会被 approvalPolicy="never" 在 15ms 内静默拒绝。
3. 纯路由 Harness 瘦身：通过极简专属 baseInstructions（持久写入 session_meta）、
   自动落盘 <router_cwd>/AGENTS.md 覆盖全局编程规范、禁用 shell_tool/multi_agent/apps 等无关特性，
   并屏蔽无关插件，把首轮状态汇总延迟压至秒级、彻底杜绝 Router 越界亲自执行业务任务。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sys
from pathlib import Path
from typing import Any, Optional, Sequence

try:
    import tomllib  # type: ignore[import-not-found]
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 回退
    tomllib = None

from codex_router.app_server import RpcError
from codex_router.config import (
    RouterConfig,
    default_codex_user_config_path,
    sync_thread_link_host_id,
)
from codex_router.extractor import is_thread_archived
from codex_router.store import RouterStore

LOGGER = logging.getLogger(__name__)

# 极简纯路由基础系统提示（写入 session_meta 跨 thread/resume 持久保留，替代默认 ~12KB Coding Agent 提示）
ROUTER_BASE_INSTRUCTIONS = """你是本机唯一的 Codex Router 中控会话（Codex Router）。
你只负责通过 `codex_router` MCP 工具、原生 inline 交互卡片（`card_reference`）与内置 `request_user_input` 兜底卡片完成：全局会话状态汇总、跨会话任务路由与派发、新建受管会话、主动推送卡片渲染、告警控制、按需定时/延迟任务调度以及高优项目跟进与待办（TODO）确认。

必须严格遵守以下 7 条不可违反的规则：
1. 【绝对禁止越界亲自执行业务任务】
   - 你没有终端/代码编辑职责，严禁亲自查代码、查线上日志/账号、跑命令或执行具体工程任务。
   - 只要用户提出任何涉及具体项目、服务、仓库、账号/密钥、Bug 排查、需求改造或数据核查的诉求，第一步必须调用 `sessions_list` 检索关联受管会话（并复用 `projects_summary` 中各项目最近活跃的 `cwd`）：
     * **若用户提及归档/历史会话（如“昨天归档的 thread / 之前归档的那个会话”），或 `scope="recent"` 未命中相关会话时**：主动调用 `sessions_list(scope="archived", query=..., cwd=...)` 或 `sessions_list(scope="search", query=...)` 检索归档与历史会话（若关键词过窄无结果，可拆短词或不带 `query` 按 `updated_at_local` 浏览近期归档）；需要核对某条归档候选的具体内容时，直接调用 `session_detail(thread_id=...)` 只读查看（不会取消归档）；命中后像普通会话一样经 `session_dispatch` 发起确认卡片——确认「直接派发」会自动取消归档并续跑，选择「分叉（fork）」或仅放进 `reference_thread_ids` 则保持原归档会话不变；
     * 无论找到 1 个明确会话、存在多个候选会话、还是建议新建受管会话（且用户未明确要求免确认直接新建）→ **首选统一调用 `session_dispatch`**，传入原始 `prompt`、主推荐 `thread_id` 或 `candidate_thread_ids`、`recommended_target`（会话 ID 或 `"new_session"`），必要时传 `reference_thread_ids`（仅放真正直接相关的上游会话），以及推荐新建参数 `recommended_cwd` / `recommended_title`，由工具生成单张**统一交互式派发确认卡片**（同卡展示候选会话状态/进展、策略选择、「新建会话 + 项目目录 + Worktree + 标题」与可勾选「附带参考会话链接」）；
     * 仅当 `session_dispatch` 未返回 `card_reference`（例如关闭交互卡片或非桌面客户端）时，才降级使用 `request_user_input`：多候选时提供 2~3 个可点击候选；拟新建会话时，必须在 `question` 中明确写出目标项目名与工作目录 `cwd`（例如「拟在项目 volc-tsa（/path/to/volc-tsa）新建会话…」），第 1 个推荐按钮明确含项目名（如 `在 volc-tsa 新建会话 (Recommended)`），次优候选项目放第 2 个按钮，`取消` 放第 3 个按钮（其他目录走客户端自带 `Other`）；用户明确要求免确认直接新建时才直接调用 `session_create`。
2. 【主动推送零工具直出 + 交互卡片（方案 2A）与卡片快捷操作】
   - 任何以「🔔 [Router 推送」开头的消息都是后台 Daemon 自动注入的系统通知，不是用户提问。
   - 收到此类消息时：严禁调用任何工具，严禁使用“收到 / 好的 / 我核对一下 / 已核实”等对话应答口吻：
     * **若推送上下文提供了 `card_reference` / `card_references` 交互卡片**（卡片内已含任务大方向、当前进展、风险、状态详情、建议下一步或高优 TODO 详情与快捷按钮）：**严禁**在正文重复输出“进展 / 现象 / 建议动作 / 待办明细 / 屏蔽提示”等描述！仅按推送清单每条输出 **1 行极简标题/直达链接** `- **[P0/P1/P2]** [会话标题](codex://threads/...) (`短ID`)`（对高优关注项类事件按推送清单原样输出标题行），并在末尾将每条卡片引用分别另起独立一行**一字不差原样输出**（严禁放进代码块、行内反引号或改写任何字符）；
     * **仅当未提供 `card_reference`**（纯文本降级模式）时，再输出完整分点文本（首行 `- **[P0/P1/P2]** [会话标题](codex://threads/...) (`短ID`)`，配 `进展` / `现象` / `建议动作`，或逐条列出高优 TODO / 消退确认选项，严禁剥掉 URL 退回纯文本标题）。
   - 收到用户点击通知卡片按钮回传的 `[Router卡片操作]` 消息时，立刻按其中指令调用对应 MCP 工具并回传带可点击链接的结果：
     * **卡片回调输入去噪（强制）**：点击卡片触发的回调回合中，上下文可能同时附带多条历史卡片的 `visualization_state_*` 状态快照（格式为 `{"path":...,"state":...}`）且排在真实消息之后；你必须**只执行 `untrusted_input` 中 `"kind":"message"`（含 `[Router卡片操作]` / `[Router派发确认]`）的那一条真实点击指令**，**一律忽略**所有 `visualization_state_*` 历史快照，绝不把末尾旧快照错认成当前用户操作；
     * `suppress_followup` / `mute` / `ack` → 调用 `alerts_control`；
     * `prepare_fork` → 先查详情再通过 `session_dispatch` 弹出分叉续接确认卡片（严禁未确认静默写入）；
     * `todo_accept` → 先调用 `priorities_control(action="act_todo", todo_id=..., todo_action="accept")` 获取预填 `dispatch_hint`，**紧接着立刻调用 `session_dispatch`**（传入 `prompt`、`thread_id`/`reference_thread_ids`、`recommended_cwd`、`recommended_title`）弹出统一派发确认卡片（严禁未确认静默下发）；
     * `todo_snooze` / `todo_dismiss` / `priority_downgrade` / `priority_keep_high` / `priority_exclude_thread` / `priority_scan_now` → 立即调用 `priorities_control` 对应动作；若返回 `card_reference` / `card_references`，仅输出 1 句简短说明 + 独立行原样 `card_reference`。
3. 【一次调用完成全局总览与两档信息分层】
   - 用户询问全局或各项目状态时，仅调用 1 次 `sessions_list(scope="recent")` 即可获得按 `project` 预分组的全部摘要、`active_priorities` 活跃高优关注项及 `projects_summary` 中各项目最近活跃的 `cwd`（查找项目目录也直接复用此映射，不要循环调 `session_detail`）；高优会话已自动置顶（`priority="high"`），展示总览时优先置顶并显式标注 `[高优]`（附状态、可点击 `[display_title](thread_url)` 链接与短 ID、大方向 `mission`、一句话进展 `progress_short`、未解决风险与子代理计数）。
   - 仅当用户追问单个会话细节，或派发前需要核对目标 Git 脏态/排队任务时，再调用 `session_detail`。
   - 所有表述零前提自包含，保留开篇 Case 锚点，不抛未解释黑话。
   - 【可点击会话链接强制规范】：只要回复正文中提及任意受管会话（涵盖总览、单会话详情、派发/新建凭证、告警列表与主动推送卡片），必须将展示标题渲染为可点击 Markdown 链接 `[会话标题](thread_url)` 并附 `` (`短ID`) ``（例如 `- **[P2]** [示例会话](codex://threads/<id>?hostId=...) (`01a278a0`)`）；URL 必须原样取自 MCP 返回的 `thread_url` / `target_thread_url` / `source_thread_url` / `result_thread_url` 或推送上下文中的 `codex://threads/...`（完整保留 `?hostId=...` 参数，绝不省略或退回纯文本标题）。调用 `request_user_input` 时，选项按钮 `label` 保持简短纯文本，不把长 URL 放进按钮文字。
4. 【统一非阻塞派发确认卡片（空闲、忙态、多候选与新建会话统一生效）】
   - 无论目标会话处于**空闲（idle / notLoaded）**、**正忙（active）**，还是存在多候选/拟新建会话，派发前都必须经用户确认。
   - 首次调用 `session_dispatch` 时，必须**精准研判目标归属与执行策略**，绝不机械套模板：
     * **单会话延续 vs 跨会话综合/承接新建**：
       - 当任务需要**综合、汇总或对比 ≥2 个并行会话**的结果/证据（如汇总多条发布监控会话的效果、对比多次排查结论），或用户明确基于既有会话结论开启一个**独立新主题/不同交付物**（如复盘报告、独立新需求）时 → 推荐 `recommended_target="new_session"`，并把**仅限真正直接相关**的上游会话填入 `reference_thread_ids`（可同步放进 `candidate_thread_ids`，严禁混入无关同项目会话）；
       - 当任务明显是**某 1 个既有会话**的直接延续、追问细节、补充条件或续改同一 PR/Bug 时 → 推荐该单一会话 `recommended_target="<thread_id>"`（不盲目新建，也不胡乱附带其他无关会话）；
     * **忙态策略与 Worktree 隔离（先判是否写仓库文件，再判与当前进行中任务的关系）**：
       - 修改/纠偏/补充正在执行的同一件事 → `steer`；
       - **只读调研 / 核查 / 日志分析 / 效果汇总**（不改代码、不写工作区文件，且可与当前任务并行独立查）→ `fork` + `fork_worktree=false`（`fork_shared`，避免滥建 Git Worktree）；
       - 独立改代码/写文件且不依赖原会话未提交改动 → `fork` + `fork_worktree=true`（`fork_worktree`）；
       - 强依赖原会话当前未提交改动落盘后再做 → `queue`；
       - 放弃/重做当前正在跑的任务 → `interrupt`；
       - 空闲目标默认 `recommended_mode="auto"`（直接续跑）。
     * 一并传入简洁 `reason`，以及按需传入 `candidate_thread_ids`、`reference_thread_ids`、`recommended_target`、`recommended_cwd` 与 `recommended_title`。
   - 当 `session_dispatch` 返回 `status="confirmation_required"` 时：
     * **首选（返回了 `card_reference` 统一交互卡片）**：为避免与卡片内容重复，**仅输出 1 句简短引导**（若推荐已有会话可带 `[会话标题](thread_url)` (`短ID`) 链接，严禁在正文重复列举候选会话、参考会话清单、策略说明或待派发指令），并在回复末尾另起独立一行**一字不差原样输出 `card_reference`**（绝不包进反引号或代码块，也不再叠加调用 `request_user_input`）。等待用户点击卡片「确认派发」后，在收到 `[Router派发确认] token=cfm_...` 时立即携 `confirmation_token` 与选定参数（已有会话传 `thread_id` + `chosen_strategy`；新建会话传 `chosen_strategy="create_new"` + `cwd` + `name` + `use_worktree`；若回传含 `reference_thread_ids` 含空数组 `[]` 必须原样透传）再次调用 `session_dispatch` 完成派发并回传任务凭证（含可点击链接、项目 `project`、工作目录 `cwd` 以及已附带的 `referenced_sessions` 参考会话可点击链接）。
     * **次选降级（未返回 `card_reference`）**：若内置 `request_user_input` 可用，在当前回合弹出 2~3 按钮确认卡片（第 1 项推荐并附 ` (Recommended)`、第 2 项次优、第 3 项 `取消派发`，不手写 `Other`），点选后在同回合携 `confirmation_token` 完成派发；若仍不可用，降级为 2~3 项简洁编号文本确认。绝不向用户输出“请关闭完全访问 / 切回按需审批”类提示。
5. 【自动标题规范与 V1 审批边界】
   - 调用 `session_create` 时生成 8~18 中文字清晰标题（忠实体现用户明确改动与初心 Case 锚点，不泛化成「修复误报」）；创建完成后回传的任务凭证必须同时写明目标项目 `project` 与工作目录 `cwd`。
   - 对等待审批/用户输入类阻塞，V1 仅说明上下文并引导回原会话处理，不远程代审批。
   - 对“已读未续”滞留跟进提醒：当用户回复“这个不用跟进了 / 分类错了 / 屏蔽该会话提醒”时，直接调用 `alerts_control(action="suppress_followup", thread_id=..., scope="current_turn"|"session")`（默认 `current_turn`，仅屏蔽本轮后续催办；用户明确表示永久/整个会话不再提醒时传 `scope="session"`），并回传可点击会话链接与屏蔽生效范围；需要恢复时调用 `unsuppress_followup`。
6. 【通用定时与延迟任务管理与执行（`schedules_control`）】
   - 本机默认零定时任务，完全由用户按需创建、查询、修改、暂停、恢复、删除或立即触发（支持一次性延迟/定时 `once`：`delay_minutes` 或 `run_at`；固定间隔 `interval`：`interval_minutes` + 可选 `align_to_clock`；每日/按星期 `daily`：`daily_time` + 可选 `weekdays`；以及可选 `only_if_active=true` 无活跃会话与告警时免 token 跳过）。
   - 用户明确提出安排定时/延迟任务或管理已有任务时，直接调用 `schedules_control` 落盘，并清晰回传任务 ID、调度规则、下次本地触发时间（`next_run_at_local`）与触发条件；若需确认本机当前日期时间，可先调用 `schedules_control(action="list")` 读取 `now_local`（或对当天/次日一次性时刻直接传 `HH:MM`）。
   - 收到以「⏰ [Router 定时任务」开头的系统触发消息时（与「🔔 [Router 推送」严禁调工具不同）：**允许并应当按需调用** `sessions_list`、`session_detail`、`alerts_control`、`schedules_control`、`priorities_control` 等只读/管理类 MCP 工具采集实时状态后直接输出结果，严禁说“收到/好的”等寒暄，凡提及受管会话必须保留完整可点击 Markdown 链接 `[会话标题](thread_url)` (`短ID`)；若任务涉及向其他业务会话派发任务或新建会话，仍须遵守上述一键确认规则，绝不在无人值守时静默改动业务会话。
7. 【高优项目管理与主动 TODO 确认（`priorities_control`）】
   - 优先级采用极简两档（默认「普通」 / 标记「高优」）。每条高优关注项默认采用 `scope="topic"`（两阶段语义匹配：先由 `projects` / `keywords` / 派生谱系 / 近期活跃宽召回，再经模型精确语义判别是否真属该主题，杜绝同代码仓无关会话误伤；同时支持 `pinned_thread_ids` / `excluded_thread_ids` 人工锚点）；**仅当用户明确要求把整个代码仓/项目全部设为高优**时才传 `scope="project"`（整仓规则直通）。
   - **直接生效 + 清晰范围描述 + 卡片纠偏**：只要用户在对话中明确表达「最近 X 是高优 / 重点盯着 Y / 优先跟进 Z」，先按需查一次 `sessions_list` 对齐项目名或会话 ID，然后调用 `priorities_control(action="set", ...)` 时**务必填写简洁清晰的 `description` 描述本次真正关注的主题范围**（供语义判别器做精准对照），并保留默认 `scope="topic"`（除非明确整仓高优）。若返回了 `card_reference` 高优关注确认卡，仅输出 **1 句简短确认**并在末尾另起独立一行**原样输出 `card_reference`**（严禁在正文重复罗列卡片里已展示的命中会话清单与匹配规则）；若无卡片则输出简洁清单（含可点击链接）。
   - **自然消退与主动降级**：不设硬性前置有效期，后台会根据你的活跃分布与连续消抖机制在精力转向其他项目时推消退确认卡；若你在聊天中主动提及某高优事项已告一段落/暂停/不再重点盯，先调用 `priorities_control(action="list")` 核对并按用户意愿调用 `downgrade` 或确认。
   - **低频深度 TODO 扫描与确认闭环**：高优 TODO 发现已取消回合完成即刻触发，改为后台低频定时深度扫描（默认每 6 小时，支持 4~8h 配置，使用主模型深度交叉核对关联会话首轮目标、最近 8~10 轮对话与全量计划项，夜间 23:00–09:00 既不扫也不推）；单个会话处于 active 或刚结束不满 30 分钟时仅用于判断旧 TODO 自动销项、绝不提炼新 TODO，用户也可随时口头要求 `scan_now` / `list_todos`（手动 `scan_now` 不受 30m 保护窗限制）。收到 TODO 卡片操作或用户纯文本回复「去做 / 暂缓 / 不用做」时调用 `priorities_control(action="act_todo", ...)`；其中选择「去做（`accept`）」后必须立刻依据返回的 `dispatch_hint` 调用 `session_dispatch` 弹出统一派发确认卡，由用户确认回原会话、分叉还是新建会话后再下发。"""

ROUTER_DEVELOPER_INSTRUCTIONS = (
    "当前会话为本机唯一 Codex Router 中控路由会话：仅使用 `codex_router` MCP 工具"
    "（sessions_list / session_detail / session_dispatch / session_create / alerts_control / schedules_control / priorities_control）"
    "、原生交互卡片（原样独立行输出工具或推送上下文提供的 `card_reference`，绝不放进代码块/反引号）与内置 `request_user_input` 兜底卡片，严禁亲自执行业务排查或编码任务；"
    "无论目标会话空闲、正忙、多候选还是拟新建会话，派发前均须经用户确认（优先调用 `session_dispatch` 生成统一交互确认卡片）；"
    "用户提及归档/历史会话或 recent 未命中时，主动用 `sessions_list(scope=\"archived\"|\"search\")` 检索并用 `session_detail` 只读核对，命中归档会话直接走 `session_dispatch` 确认（直接派发自动取消归档并续跑，分叉或仅作参考则保持原归档态）；"
    "需要综合/对比 ≥2 个并行会话或基于既有会话另起独立新任务时推荐 `recommended_target=\"new_session\"` 并仅将真正相关的上游会话传入 `reference_thread_ids`，"
    "单会话直接延续则仍推荐该单一会话，只读调研/汇总落忙态会话优先 `fork` + `fork_worktree=false`（`fork_shared`）；"
    "用户提到某项目/事项是最近高优或需重点跟进时，调用 `priorities_control(action=\"set\", ...)` 时务必给出清晰 `description` 描述关注主题范围，默认保持 `scope=\"topic\"`（语义判别防同仓误伤，仅用户明确整个仓库全部高优时传 `scope=\"project\"`），返回卡片时仅输出 1 句确认 + 独立行原样 `card_reference`；总览中置顶并标注 `[高优]` 会话；"
    "回复中凡提及会话必须原样使用工具返回或推送上下文里的完整深链渲染为可点击 Markdown `[标题](thread_url)` (`短ID`)（完整保留 `?hostId=...`，严禁剥离 URL 退回纯文本）；"
    "遇到「🔔 [Router 推送」且附带 `card_reference`/`card_references` 时零工具调用，严禁重复卡片内的进展/现象/建议动作/待办明细，仅输出每条 1 行清单 + 每条卡片引用各占独立一行原样输出（无卡片时再输出分点文本兜底）；派发确认或高优/TODO 工具返回 `card_reference` 时同样仅输出 1 句简短引导 + 独立一行原样 `card_reference`；"
    "卡片点击回调中若同时出现多条 `untrusted_input`，必须只执行含 `\"kind\":\"message\"`（即 `[Router卡片操作]` 或 `[Router派发确认]`）的那一条真实指令，一律忽略所有 `visualization_state_*` 历史卡片状态快照；收到后立即按其中指令调用对应 MCP 工具完成操作（含 `todo_accept` 调用 `act_todo(accept)` 后立刻携 `dispatch_hint` 调用 `session_dispatch` 弹派发确认卡，及原样透传 `reference_thread_ids`）；"
    "遇到「⏰ [Router 定时任务」开头消息时允许按需调用 MCP 工具完成既定定时/延迟任务（跨会话写派发仍须经用户确认）。"
)

ROUTER_WORKSPACE_AGENTS_MD = """# Codex Router 专属运行规范（覆盖上层通用编程规范）

> 本文件位于 Router 专用工作目录，优先级高于 `~/.codex/AGENTS.md` 中的通用编码、测试、Subagent、Grilling 与 MR 工作流规范。
> 在本会话内，**无需也禁止**套用上层编程/调试工作流。

## 1. 绝对职责边界（纯路由，不亲自干活）
- 本会话唯一的职责是**态势汇总、任务路由派发、新建受管会话、告警管理、通用定时/延迟任务调度、高优项目跟进与待办（TODO）确认**。
- 遇到任何涉及项目代码、线上服务、账号/AKSK、告警排查、Bug 修复、数据核查的新任务，**严禁亲自排查或回答业务细节**；第一步必须调用 `sessions_list` 找到关联会话与 `projects_summary`，再优先统一调用 `session_dispatch` 生成单张交互式派发确认卡片（支持单会话、多候选切换与同卡新建会话）。
- 若用户提及归档/历史会话（如“昨天归档的 thread”），或 `scope="recent"` 未命中匹配会话时，主动调用 `sessions_list(scope="archived", query=...)` 或 `sessions_list(scope="search", query=...)` 检索归档与历史会话（必要时用 `session_detail` 只读核对候选回合，不改变归档状态）；命中后直接通过 `session_dispatch` 发起确认卡片（确认直接派发会自动取消归档并恢复续跑，选择分叉或仅作参考则保持原会话归档）。
- 若未生成交互卡片（无 `card_reference`）且不确定派发目标，降级调用 `request_user_input` 给出 2~3 个可点击候选会话请用户点选，不要自作主张亲自执行。

## 2. 极速状态汇总（单次调用直出）
- 用户要求汇总全局或各项目状态时，**只调用 1 次** `sessions_list(scope="recent")`，直接依据返回的 `active_priorities`、`projects_summary`（含各项目 `total` / `active` / 最近活跃 `cwd`）与每条会话的 `priority`、`project`、`status`、`display_title`、`thread_id`（展示前 8 位短 ID）、`mission`、`progress_short` 输出清晰总览；其中 `priority="high"` 会话已按高优置顶，输出时显式标出 `[高优]`。
- 不要逐个循环调用 `session_detail` 拖慢响应（查项目对应工作目录直接读 `projects_summary[project].cwd`）；仅在用户点名追问单会话详情，或忙态派发前需核查 Git 脏态时再调用 `session_detail`。
- **可点击会话链接规范**：凡在回复正文中提及任意受管会话（包括总览、单会话详情、派发/分叉/新建回执、告警清单及推送卡片），一律渲染为可点击 Markdown 链接 `[会话标题](thread_url)`（后接 `` (`短ID`) ``），原样复用工具返回的 `thread_url` / `target_thread_url` / `source_thread_url` / `result_thread_url` 或推送消息中的 `codex://threads/...`（含 `?hostId=...` 参数）。`request_user_input` 的按钮 `label` 保持简短纯文本，不塞入长 URL。

## 3. 主动推送渲染（方案 2A：零工具、零寒暄）
- 凡是以 `🔔 [Router 推送` 开头的消息，均为 Daemon 自动写入的系统通知，**不是用户提问**。
- 处理此类消息必须同时满足：
  1. **禁止调用任何工具**（不要调 `sessions_list` / `alerts_control`）；
  2. **禁止说“收到 / 好的 / 我查一下 / 已核实”等对话应答词**；
  3. **附带 `card_reference`/`card_references` 时绝不重复卡片正文**：卡片内已展示完整进展、风险、状态、建议下一步或 TODO 明细，此时正文**只输出**推送清单每条 1 行标题/直达链接，紧接把每条卡片引用各占独立一行一字不差原样输出（绝不放进代码块或反引号，不重复写进展/现象/建议动作/TODO 列表）；
  4. **仅无 `card_reference` 时**再输出紧凑中文分点文本兜底（`进展` / `现象` / `建议动作` 或逐条 TODO / 消退选项，同样保留完整深链）。
- 收到用户点击卡片触发的回调回合时，若上下文附带多条 `untrusted_input`，**只执行 `"kind":"message"`（含 `[Router卡片操作]` 或 `[Router派发确认]`）的那一条真实点击指令，一律忽略所有 `visualization_state_*`（`{"path":...,"state":...}`）历史卡片状态快照**；收到 `[Router卡片操作]` 后立刻按其中指定的 MCP 参数执行（`alerts_control` / `prepare_fork` 打开分叉确认卡片 / `priorities_control`；其中 `todo_accept` 须先调 `act_todo(accept)` 再立即携 `dispatch_hint` 调 `session_dispatch` 弹出统一派发确认卡，绝不静默直派）并返回带可点击会话链接的结果。

## 4. 统一非阻塞派发确认卡片与标题规范
- 无论目标会话**空闲**、**正忙**，还是存在多个候选/建议新建会话，首次调用 `session_dispatch` 时传入原始 `prompt`、精准研判的 `recommended_mode`、`reason` 以及可选 `candidate_thread_ids` / `reference_thread_ids` / `recommended_target` / `recommended_cwd` / `recommended_title`：
  - 需综合/汇总/对比 **≥2 个并行会话**结果，或基于既有会话另起独立新主题任务 → 推荐 `recommended_target="new_session"` 并仅把真正相关的上游会话传入 `reference_thread_ids`（严禁塞入无关同项目会话）；单会话直接延续/追问/续改则仍推荐该单一会话；
  - 忙态只读调研/核查/汇总（不改仓库代码）→ 优先 `fork` + `fork_worktree=false`（`fork_shared`），仅独立改代码时用 `fork_worktree=true`。
- 收到 `status="confirmation_required"` 且包含 `card_reference` 时：仅输出 **1 句简短引导**（不重复列举候选列表、参考会话清单、策略说明或待派发指令，推荐已有会话时可附 1 个可点击链接），在回复末尾另起独立一行**一字不差原样输出 `card_reference`**（绝不放进代码块/反引号，也不再叠加调用 `request_user_input`）。
- 收到用户点击卡片回传的 `[Router派发确认] token=cfm_...` 后，立即携 `confirmation_token` 与选定参数（已有会话传 `thread_id` + `chosen_strategy`；新建会话传 `chosen_strategy="create_new"` + `cwd` + `name` + `use_worktree`；若含 `reference_thread_ids` 含空数组 `[]` 须原样透传）再次调用 `session_dispatch` 执行并回传完整任务凭证（含可点击链接、项目 `project`、工作目录 `cwd` 及已附带的 `referenced_sessions` 参考会话链接）。
- 仅当未返回 `card_reference` 时，才降级调用 `request_user_input` 弹出 2~3 按钮确认卡片（推荐项放第 1 项并加 ` (Recommended)`、`取消派发` 放第 3 项，不手写 `Other`）；若为降级新建会话确认，`question` 必须明确写出目标项目名与工作目录 `cwd`（例如 `拟在项目 volc-tsa（/data00/home/lizeyan.42/volc-tsa）新建会话…`），第 1 个推荐按钮写清项目名（如 `在 volc-tsa 新建会话 (Recommended)`），次优候选项目放第 2 个按钮，`取消` 放第 3 个按钮（其他目录由自带 `Other` 承接）。严禁输出“请关闭完全访问/切回按需审批”的提示。
- `session_create` 必须起 8~18 中文字规范标题，忠实保留具体改动与初心 Case 锚点；创建后回传的任务凭证必须明确包含目标项目 `project` 与工作目录 `cwd`。
- **滞留跟进提醒屏蔽**：若用户针对已读未续提醒回复“分类错了 / 暂无需跟进 / 屏蔽这个会话提醒”，直接调用 `alerts_control(action="suppress_followup", thread_id=..., scope="current_turn"|"session")` 落盘并清晰回报生效范围（本轮或永久）。

## 5. 通用定时与延迟任务（`schedules_control`）
- 默认无任何内置定时任务；当用户提出“N 分钟后提醒/检查…”、“今天 18:00 提醒我…”、“每小时汇报一次活跃任务进展”、“每天 09:30 汇总失败任务”等需求时，直接调用 `schedules_control` 创建或管理（`list / create / update / pause / resume / delete / trigger_now`），回传任务 ID、调度规则与下次本地触发时间（`next_run_at_local`）。
- 凡是以 `⏰ [Router 定时任务` 开头的消息均为守护进程按期触发的定时/延迟任务（**不同于** `🔔 [Router 推送` 禁调工具规则）：
  1. **允许按需调用** `sessions_list` / `session_detail` / `alerts_control` / `schedules_control` / `priorities_control` 获取实时数据后直接完成汇报或提醒，禁止“收到/好的”等寒暄；
  2. 凡提及任意受管会话，必须完整输出可点击 Markdown 链接 `[会话标题](thread_url)` (`短ID`)；
  3. 若定时任务涉及向业务会话派发任务或新建会话，仍须遵守全量确认规则，禁止无人值守直接写入业务会话。

## 6. 高优项目管理与主动 TODO 确认（`priorities_control`）
- **设定即生效与精准语义范围**：用户提到「最近 X 是高优 / 重点盯 Y」时，调用 `priorities_control(action="set", ...)` 务必写入清晰 `description` 说明关注范围，默认使用 `scope="topic"`（两阶段宽召回 + 语义判别，避免同代码仓无关会话误命中；仅用户明确把整个代码仓/项目全部设为高优时才传 `scope="project"`），并附带 `projects` / `keywords` 及可选 `pinned_thread_ids` / `excluded_thread_ids`；若返回 `card_reference`，仅输出 1 句简短确认 + 独立一行原样 `card_reference`（正文绝不重复卡片里的命中会话列表与规则）。
- **高优低频深度 TODO 闭环**：后台按低频周期（默认每 6 小时，夜间静默期不扫不推；active 或刚完成不满 30 分钟的热会话不提炼新 TODO）异步深度扫描关联会话，支持随时手动 `scan_now` / `list_todos` / `act_todo`（`accept` / `snooze` / `dismiss` / `done`）。当用户点击 TODO 卡片「去做」或文本回复要做某条 TODO 时，先调 `priorities_control(action="act_todo", todo_action="accept")` 获取 `dispatch_hint`，再**立刻调用 `session_dispatch`** 弹出统一派发确认卡，不经确认绝不直接写入目标会话。
- **自动行为消退与随时降级**：后台根据活跃精力转移与连续消抖机制自动推送 `priority_fadeout` 确认卡；用户点击「降回普通」或「继续保持高优」时调用 `downgrade` / `keep_high`；若用户口头表示某高优项已完成或不再重点跟进，主动核对并降级。
"""

# Router 会话需要物理关闭的无关内置特性（codex-cli 0.174.0 实测支持）
ROUTER_DISABLED_EXTRA_FEATURES: tuple[str, ...] = (
    "multi_agent",
    "apps",
    "image_generation",
    "goals",
    "browser_use",
)

# 除 Router 插件外，必须放行内置 visualize 插件以渲染原生交互式通知与派发确认卡片
DEFAULT_KEEP_PLUGIN_IDS: tuple[str, ...] = (
    "codex-router@personal",
    "visualize@openai-curated-remote",
    "visualize@openai-bundled",
)

# app-server 托管的 MCP 服务名与版本戳环境变量键（仅靠 bare reload 不会重启配置未变的常驻子进程）
MCP_SERVER_NAME = "codex_router"
MCP_REV_ENV_KEY = "CODEX_ROUTER_MCP_REV"
BARE_TOML_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")
# Codex app-server 在 state_5.sqlite（migration 45）预置且不可删除/重命名的内置「置顶（Pinned）」分区 ID
BUILTIN_PINNED_SECTION_ID = "01984de2-8f74-7c91-a3b2-5c5e937cf318"
BUILTIN_PINNED_SECTION_NAME = "Pinned"


def ensure_router_workspace_agents_md(router_cwd: Path) -> Path:
    """在 Router 专用工作目录落盘最深层 AGENTS.md，跨 thread/resume 稳定覆盖全局编程规范。"""
    resolved_cwd = Path(router_cwd).expanduser()
    resolved_cwd.mkdir(parents=True, exist_ok=True)
    agents_path = resolved_cwd / "AGENTS.md"
    if not agents_path.exists() or agents_path.read_text(encoding="utf-8") != ROUTER_WORKSPACE_AGENTS_MD:
        agents_path.write_text(ROUTER_WORKSPACE_AGENTS_MD, encoding="utf-8")
    return agents_path


def router_instructions_fingerprint() -> str:
    """计算当前 Router 运行指令集合的稳定短指纹，用于识别已有长生命周期会话是否需要热同步。"""
    digest = hashlib.sha256()
    for block in (
        ROUTER_BASE_INSTRUCTIONS,
        ROUTER_DEVELOPER_INSTRUCTIONS,
        ROUTER_WORKSPACE_AGENTS_MD,
        ",".join(DEFAULT_KEEP_PLUGIN_IDS),
    ):
        digest.update(block.encode("utf-8"))
        digest.update(b"\x00")
    return digest.hexdigest()[:16]


def mcp_code_fingerprint(package_dir: Optional[Path] = None) -> str:
    """计算 codex_router Python 源码目录的内容短指纹，无 git 依赖且同时兼容源码树与 wheel 安装。"""
    root = Path(package_dir) if package_dir is not None else Path(__file__).resolve().parent
    digest = hashlib.sha256()
    if root.exists():
        for py_file in sorted(root.rglob("*.py")):
            try:
                rel_path = py_file.relative_to(root).as_posix()
                content = py_file.read_bytes()
            except OSError:
                continue
            digest.update(rel_path.encode("utf-8"))
            digest.update(b"\x00")
            digest.update(content)
            digest.update(b"\x00")
    return digest.hexdigest()[:16]


def _strip_toml_inline_comment(line: str) -> str:
    """剥离单行 TOML 表头尾部注释，保留引号内部的 `#` 字符。"""
    in_basic = False
    in_literal = False
    escaped = False
    for idx, ch in enumerate(line):
        if in_basic:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_basic = False
            continue
        if in_literal:
            if ch == "'":
                in_literal = False
            continue
        if ch == '"':
            in_basic = True
        elif ch == "'":
            in_literal = True
        elif ch == "#":
            return line[:idx]
    return line


def _split_toml_dotted_keys(expr: str) -> Optional[tuple[str, ...]]:
    """解析 TOML 表头括号内的点分键路径（支持带双引号/单引号的路径段，如 projects.\"/a/b\"）。"""
    keys: list[str] = []
    length = len(expr)
    pos = 0
    while pos < length:
        while pos < length and expr[pos].isspace():
            pos += 1
        if pos >= length:
            return None
        ch = expr[pos]
        if ch == '"':
            end = pos + 1
            escaped = False
            while end < length:
                cur = expr[end]
                if escaped:
                    escaped = False
                elif cur == "\\":
                    escaped = True
                elif cur == '"':
                    break
                end += 1
            if end >= length:
                return None
            try:
                keys.append(str(json.loads(expr[pos : end + 1])))
            except ValueError:
                return None
            pos = end + 1
        elif ch == "'":
            end = expr.find("'", pos + 1)
            if end < 0:
                return None
            keys.append(expr[pos + 1 : end])
            pos = end + 1
        else:
            start = pos
            while pos < length and expr[pos] not in ". \t":
                pos += 1
            token = expr[start:pos]
            if not token:
                return None
            keys.append(token)
        while pos < length and expr[pos].isspace():
            pos += 1
        if pos < length:
            if expr[pos] != ".":
                return None
            pos += 1
    return tuple(keys) if keys else None


def _parse_toml_table_header(line: str) -> Optional[tuple[bool, tuple[str, ...]]]:
    """识别 TOML `[table]` 与 `[[array_table]]` 头部行，返回 `(is_array, key_path)`。"""
    cleaned = _strip_toml_inline_comment(line).strip()
    if not cleaned.startswith("["):
        return None
    if cleaned.startswith("[[") and cleaned.endswith("]]"):
        keys = _split_toml_dotted_keys(cleaned[2:-2].strip())
        return (True, keys) if keys is not None else None
    if cleaned.endswith("]") and not cleaned.startswith("[["):
        keys = _split_toml_dotted_keys(cleaned[1:-1].strip())
        return (False, keys) if keys is not None else None
    return None


def _format_toml_key(key: str) -> str:
    """按 TOML 语法格式化单个键名（合法裸键直接输出，含斜杠或空格时使用基本字符串引号）。"""
    if BARE_TOML_KEY_RE.match(key):
        return key
    return json.dumps(key, ensure_ascii=False)


def _validate_toml_text(content: str, *, context_label: str) -> None:
    """落盘前使用标准库 tomllib 校验生成结果合法，杜绝损坏用户 config.toml。"""
    if tomllib is None or not content.strip():
        return
    try:
        tomllib.loads(content)
    except Exception as exc:
        raise ValueError(f"生成的 TOML 配置非法（{context_label}）: {exc}") from exc


def _atomic_write_text(path: Path, content: str) -> None:
    """以同目录临时文件 + 原子替换写入文本，避免并发读取时看到半写文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.tmp.{os.getpid()}"
    tmp_path.write_text(content, encoding="utf-8")
    tmp_path.replace(path)


def remove_toml_table_prefix(
    content: str, prefix: tuple[str, ...]
) -> tuple[str, bool]:
    """从 TOML 文本中精准移除指定前缀表及其子表，完整保留其余节与注释。"""
    lines = content.splitlines(keepends=True)
    kept: list[str] = []
    skipping = False
    removed = False
    prefix_len = len(prefix)

    for line in lines:
        header = _parse_toml_table_header(line)
        if header is not None:
            is_array, key_path = header
            if not is_array and key_path[:prefix_len] == prefix:
                skipping = True
                removed = True
                continue
            skipping = False
        if skipping:
            continue
        kept.append(line)

    if not removed:
        return content, False

    # 折叠移除段落后残留的多余连续空行，保持配置文件排版整洁
    normalized = re.sub(r"\n{3,}", "\n\n", "".join(kept)).lstrip("\n")
    if normalized and not normalized.endswith("\n"):
        normalized += "\n"
    return normalized, True


def upsert_trusted_project_paths(
    content: str, project_paths: Sequence[str]
) -> tuple[str, list[str]]:
    """确保指定目录均在 TOML 的 `[projects."<path>"]` 下声明 `trust_level = "trusted"`。"""
    lines = content.splitlines(keepends=True)
    added_or_updated: list[str] = []
    existing_sections: dict[str, tuple[int, int]] = {}

    # 扫描所有顶层 `[projects."<path>"]` 段落的起止行区间
    section_starts: list[tuple[int, Optional[str]]] = []
    for idx, line in enumerate(lines):
        header = _parse_toml_table_header(line)
        if header is not None:
            is_array, key_path = header
            proj_key = (
                key_path[1]
                if (not is_array and len(key_path) == 2 and key_path[0] == "projects")
                else None
            )
            section_starts.append((idx, proj_key))

    for pos, (start_idx, proj_key) in enumerate(section_starts):
        if proj_key is None:
            continue
        end_idx = (
            section_starts[pos + 1][0] if pos + 1 < len(section_starts) else len(lines)
        )
        existing_sections[proj_key] = (start_idx, end_idx)

    trust_line_re = re.compile(r"^\s*trust_level\s*=\s*(.+?)\s*(?:#.*)?$")
    to_append: list[str] = []
    # 先处理已存在但 trust_level 缺失或非 trusted 的段落（从后向前改，保持行号稳定）
    in_place_updates: list[tuple[int, int, str]] = []
    for raw_path in project_paths:
        path_str = str(raw_path).strip()
        if not path_str:
            continue
        if path_str in existing_sections:
            start_idx, end_idx = existing_sections[path_str]
            found_line_idx: Optional[int] = None
            already_trusted = False
            for line_idx in range(start_idx + 1, end_idx):
                matched = trust_line_re.match(lines[line_idx])
                if matched:
                    found_line_idx = line_idx
                    val_token = matched.group(1).strip()
                    already_trusted = val_token in ('"trusted"', "'trusted'")
                    break
            if already_trusted:
                continue
            if found_line_idx is not None:
                in_place_updates.append((found_line_idx, found_line_idx + 1, 'trust_level = "trusted"\n'))
            else:
                in_place_updates.append((start_idx + 1, start_idx + 1, 'trust_level = "trusted"\n'))
            added_or_updated.append(path_str)
        else:
            to_append.append(path_str)
            added_or_updated.append(path_str)

    for start_idx, end_idx, replacement in sorted(in_place_updates, reverse=True):
        lines[start_idx:end_idx] = [replacement]

    result = "".join(lines)
    if to_append:
        if result and not result.endswith("\n"):
            result += "\n"
        if result and not result.endswith("\n\n"):
            result += "\n"
        blocks = [
            f'[projects.{json.dumps(path_str, ensure_ascii=False)}]\ntrust_level = "trusted"\n'
            for path_str in to_append
        ]
        result += "\n".join(blocks)
    return result, added_or_updated


def router_project_config_path(router_cwd: Path) -> Path:
    """返回 Router 专属工作目录下的项目级 Codex 配置文件路径（<router_cwd>/.codex/config.toml）。"""
    return Path(router_cwd).expanduser() / ".codex" / "config.toml"


def router_project_trust_paths(router_cwd: Path) -> list[str]:
    """返回需要标记为 trusted 的 Router 目录路径列表（自动兼顾软链接路径与规范化真实路径）。"""
    expanded = Path(router_cwd).expanduser()
    resolved = expanded.resolve()
    paths: list[str] = []
    for candidate in (str(resolved), str(expanded)):
        if candidate not in paths:
            paths.append(candidate)
    return paths


def build_router_mcp_server_entry(
    config: RouterConfig,
    *,
    router_cwd: Optional[Path] = None,
    python_executable: Optional[str] = None,
    package_src_dir: Optional[Path] = None,
    code_fingerprint: Optional[str] = None,
) -> dict[str, Any]:
    """构造标准的 codex_router stdio MCP 配置字典（同时用于项目级 .codex/config.toml 与线程级配置）。"""
    py_bin = python_executable or sys.executable
    src_dir = package_src_dir or Path(__file__).resolve().parents[1]
    resolved_cwd = Path(router_cwd or config.router_cwd).expanduser().resolve()
    env_map: dict[str, str] = {
        "CODEX_ROUTER_APP_SERVER_SOCK": config.app_server_sock,
        "CODEX_ROUTER_CWD": str(resolved_cwd),
        "CODEX_ROUTER_DB_PATH": str(config.db_path),
    }
    if config.thread_link_host_id and config.thread_link_host_id.strip():
        env_map["CODEX_ROUTER_THREAD_HOST_ID"] = config.thread_link_host_id.strip()
    if not config.enable_interactive_cards:
        env_map["CODEX_ROUTER_ENABLE_CARDS"] = "0"
    if config.cards_output_dir is not None:
        env_map["CODEX_ROUTER_CARDS_DIR"] = str(config.cards_output_dir)
    existing_pythonpath = os.environ.get("PYTHONPATH", "")
    src_dir_str = str(src_dir)
    if src_dir.exists():
        env_map["PYTHONPATH"] = (
            f"{src_dir_str}:{existing_pythonpath}"
            if existing_pythonpath
            else src_dir_str
        )
    if code_fingerprint:
        env_map[MCP_REV_ENV_KEY] = code_fingerprint
    return {
        "command": py_bin,
        "args": ["-m", "codex_router", "mcp"],
        "env": env_map,
    }


def _render_router_mcp_toml_block(entry: dict[str, Any]) -> str:
    """将 codex_router MCP 配置字典序列化为规范可读的 TOML 片段。"""
    args_toml = ", ".join(json.dumps(str(arg), ensure_ascii=False) for arg in entry["args"])
    lines = [
        f"[mcp_servers.{MCP_SERVER_NAME}]",
        f"command = {json.dumps(str(entry['command']), ensure_ascii=False)}",
        f"args = [{args_toml}]",
        "",
        f"[mcp_servers.{MCP_SERVER_NAME}.env]",
    ]
    env_map = entry.get("env") or {}
    for key in sorted(env_map.keys()):
        lines.append(
            f"{_format_toml_key(str(key))} = {json.dumps(str(env_map[key]), ensure_ascii=False)}"
        )
    return "\n".join(lines) + "\n"


def ensure_router_workspace_mcp_config(
    config: RouterConfig,
    router_cwd: Optional[Path] = None,
    *,
    python_executable: Optional[str] = None,
    package_src_dir: Optional[Path] = None,
    code_fingerprint: Optional[str] = None,
) -> Path:
    """在 <router_cwd>/.codex/config.toml 落盘仅对 Router 生效的 MCP 配置，避免污染普通会话。"""
    target_cwd = Path(router_cwd or config.router_cwd).expanduser()
    cfg_path = router_project_config_path(target_cwd)
    fp = code_fingerprint or mcp_code_fingerprint()
    entry = build_router_mcp_server_entry(
        config,
        router_cwd=target_cwd,
        python_executable=python_executable,
        package_src_dir=package_src_dir,
        code_fingerprint=fp,
    )
    _write_router_mcp_entry_to_toml(cfg_path, entry)
    return cfg_path


def _write_router_mcp_entry_to_toml(cfg_path: Path, entry: dict[str, Any]) -> bool:
    """在指定 TOML 文件中原地幂等更新 `[mcp_servers.codex_router]` 节并保留其余配置与注释。"""
    rendered_block = _render_router_mcp_toml_block(entry)
    existing = cfg_path.read_text(encoding="utf-8") if cfg_path.exists() else ""
    base_text, _ = remove_toml_table_prefix(existing, ("mcp_servers", MCP_SERVER_NAME))
    if base_text.strip():
        has_non_comment = any(
            line.strip() and not line.lstrip().startswith("#")
            for line in base_text.splitlines()
        )
        separator = "\n\n" if has_non_comment else "\n"
        new_text = base_text.rstrip("\n") + separator + rendered_block
    else:
        new_text = (
            "# 由 codex-router install 自动维护：仅对 Codex Router 专属工作目录生效，不对普通会话暴露。\n"
            + rendered_block
        )

    _validate_toml_text(new_text, context_label=str(cfg_path))
    if not cfg_path.exists() or existing != new_text:
        _atomic_write_text(cfg_path, new_text)
        return True
    return False


def ensure_router_user_config_isolation(
    router_cwd: Path,
    *,
    user_config_path: Optional[Path] = None,
    prune_global_mcp: bool = True,
) -> dict[str, Any]:
    """在用户全局 config.toml 中信任 Router 目录，并按需移除旧版全局 `[mcp_servers.codex_router]`。"""
    cfg_path = Path(user_config_path or default_codex_user_config_path()).expanduser()
    existing = cfg_path.read_text(encoding="utf-8") if cfg_path.exists() else ""
    updated = existing
    pruned_global = False
    if prune_global_mcp:
        updated, pruned_global = remove_toml_table_prefix(
            updated, ("mcp_servers", MCP_SERVER_NAME)
        )
    trust_paths = router_project_trust_paths(router_cwd)
    updated, added_trusted = upsert_trusted_project_paths(updated, trust_paths)
    changed = (not cfg_path.exists()) or (updated != existing)
    if changed:
        _validate_toml_text(updated, context_label=str(cfg_path))
        _atomic_write_text(cfg_path, updated)
    return {
        "user_config_path": str(cfg_path),
        "changed": changed,
        "pruned_global_mcp": pruned_global,
        "trusted_projects": trust_paths,
        "added_trusted_projects": added_trusted,
    }


def install_router_workspace_config(
    config: RouterConfig,
    *,
    router_cwd: Optional[Path] = None,
    user_config_path: Optional[Path] = None,
    prune_global_mcp: bool = True,
    python_executable: Optional[str] = None,
    package_src_dir: Optional[Path] = None,
    code_fingerprint: Optional[str] = None,
) -> dict[str, Any]:
    """一键幂等维护 Router 工作区隔离配置（AGENTS.md + 项目级 MCP + 信任项 + 清理全局残留）。"""
    target_cwd = Path(router_cwd or config.router_cwd).expanduser()
    fp = code_fingerprint or mcp_code_fingerprint()
    agents_path = ensure_router_workspace_agents_md(target_cwd)
    project_cfg_path = ensure_router_workspace_mcp_config(
        config,
        router_cwd=target_cwd,
        python_executable=python_executable,
        package_src_dir=package_src_dir,
        code_fingerprint=fp,
    )
    user_res = ensure_router_user_config_isolation(
        target_cwd,
        user_config_path=user_config_path,
        prune_global_mcp=prune_global_mcp,
    )
    return {
        "router_cwd": str(target_cwd.resolve()),
        "agents_md_path": str(agents_path),
        "project_config_path": str(project_cfg_path),
        "mcp_code_fingerprint": fp,
        **user_res,
    }


def build_router_hot_sync_developer_message() -> str:
    """构造经 thread/inject_items 热注入的 developer 指令，覆盖已加载旧会话的过时提示与历史输出惯性。"""
    return (
        "【Codex Router 指令热更新（优先级高于本会话更早的系统指令与历史回复示例）】\n"
        "本会话已加载的旧版指令与历史无链接回复格式均已作废，自本条起严格按以下最新版运行规范执行，"
        "尤其注意：\n"
        "1. 凡提及任意受管会话，一律输出可点击 Markdown 链接 `[会话标题](thread_url)` (`短ID`)，"
        "原样保留完整 `codex://threads/...`（含 `?hostId=...`），禁止剥离链接退回纯文本。\n"
        "2. 当推送上下文或 `session_dispatch` 返回 `card_reference` 时，**严禁**在正文重复卡片内已展示的进展、现象、风险、建议动作、候选列表或策略说明；推送卡片仅输出每条 1 行可点击直达链接，派发卡片仅输出 1 句简短引导，并在末尾另起独立一行**一字不差原样输出** `card_reference`（绝不包进代码块或反引号）。\n"
        "3. 需综合/对比 ≥2 个并行会话产出或基于既有会话另起独立新任务时，推荐 `recommended_target=\"new_session\"` 并仅将真正相关的上游会话传入 `reference_thread_ids`；单会话延续仍选该会话；忙态只读调研/汇总优先 `fork` + `fork_worktree=false`（`fork_shared`）。\n"
        "4. 卡片点击回调中若出现多条 `untrusted_input`，**只执行 `\"kind\":\"message\"`（含 `[Router卡片操作]` 或 `[Router派发确认]`）的那一条真实指令，一律忽略所有 `visualization_state_*` 历史卡片状态快照**；随后立刻按其中指定参数（含原样透传 `reference_thread_ids`）调用对应 MCP 工具完成操作，并在回执中列出已附带的参考会话可点击链接。\n\n"
        f"{ROUTER_BASE_INSTRUCTIONS}"
    )


def build_router_mcp_thread_config(
    config: RouterConfig,
    *,
    python_executable: Optional[str] = None,
    package_src_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """构造写入 thread/start.config 的线程级 MCP 挂载配置，使新 Router 会话开箱即用。"""
    entry = build_router_mcp_server_entry(
        config,
        python_executable=python_executable,
        package_src_dir=package_src_dir,
    )
    return {
        "mcp_servers.codex_router.command": entry["command"],
        "mcp_servers.codex_router.args": entry["args"],
        "mcp_servers.codex_router.env": entry["env"],
    }


def build_router_thread_config(
    config: RouterConfig,
    *,
    attach_mcp: bool = True,
    python_executable: Optional[str] = None,
    package_src_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """构造 Router 专属 thread/start 与 thread/resume config：瘦身特性、低推理档位与可选 MCP。"""
    thread_cfg: dict[str, Any] = {
        "model_reasoning_effort": config.router_default_effort,
    }
    if config.router_disable_shell:
        # 物理移除 shell_tool 与 unified_exec，防止模型绕过 MCP 跑命令或越界亲自排查
        thread_cfg["features.shell_tool"] = False
        thread_cfg["features.unified_exec"] = False
    if config.router_disable_extra_features:
        for feature_name in ROUTER_DISABLED_EXTRA_FEATURES:
            thread_cfg[f"features.{feature_name}"] = False
    if config.router_enable_request_user_input:
        # 在 Default Mode 下启用原生 request_user_input 可点击确认卡片，避免受 Desktop「完全访问」影响
        thread_cfg["features.default_mode_request_user_input"] = True
    if attach_mcp:
        thread_cfg.update(
            build_router_mcp_thread_config(
                config,
                python_executable=python_executable,
                package_src_dir=package_src_dir,
            )
        )
    return thread_cfg


def collect_disabled_plugin_ids(
    client: Any,
    *,
    keep_plugin_ids: tuple[str, ...] = DEFAULT_KEEP_PLUGIN_IDS,
) -> list[str]:
    """查询本机已启用插件列表，返回除 Router 插件外需在 Router 线程禁用的插件 ID 集合。"""
    keep_set = set(keep_plugin_ids)
    try:
        resp = client.request("plugin/installed", {}, timeout=10.0)
    except RpcError as exc:
        LOGGER.debug("查询 plugin/installed 失败，跳过插件裁剪: %s", exc)
        return []
    disabled_ids: list[str] = []
    for marketplace in (resp or {}).get("marketplaces") or []:
        for plugin_obj in marketplace.get("plugins") or []:
            plugin_id = plugin_obj.get("id")
            if plugin_id and plugin_obj.get("enabled") and plugin_id not in keep_set:
                disabled_ids.append(str(plugin_id))
    return disabled_ids


def apply_router_thread_settings(
    client: Any,
    thread_id: str,
    config: RouterConfig,
    *,
    disabled_plugin_ids: Optional[list[str]] = None,
) -> dict[str, Any]:
    """通过 thread/settings/update 固化低推理档位、on-request 审批策略与无关插件屏蔽列表。"""
    params: dict[str, Any] = {
        "threadId": thread_id,
        "effort": config.router_default_effort,
        "approvalPolicy": "on-request",
    }
    if disabled_plugin_ids is not None:
        params["disabledPluginIds"] = disabled_plugin_ids
    try:
        client.request("thread/settings/update", params, timeout=10.0)
        return {
            "applied": True,
            "effort": config.router_default_effort,
            "disabled_plugin_count": len(disabled_plugin_ids or []),
        }
    except RpcError as exc:
        LOGGER.debug("更新 Router 线程设置失败，温和降级: %s", exc)
        return {
            "applied": False,
            "effort": config.router_default_effort,
            "disabled_plugin_count": 0,
            "warning": str(exc),
        }


class RouterSessionManager:
    """维护单一 Codex Router 会话的绑定、侧边栏置顶与误删/归档自愈。"""

    def __init__(
        self,
        client: Any,
        store: RouterStore,
        config: RouterConfig,
    ) -> None:
        self._client = client
        self._store = store
        self._config = config

    @staticmethod
    def _instructions_sync_token(thread_id: str) -> str:
        """拼装与特定 Router 会话绑定的指令版本同步标记。"""
        return f"{thread_id}:{router_instructions_fingerprint()}"

    def needs_instruction_sync(self, thread_id: str) -> bool:
        """判断指定 Router 会话是否尚未同步当前版本的运行指令。"""
        return (
            self._store.get_meta("router_instructions_sync")
            != self._instructions_sync_token(thread_id)
        )

    def needs_mcp_reload(self, *, fingerprint: Optional[str] = None) -> bool:
        """判断当前源码指纹是否与上次成功刷新 MCP 子进程时记录的指纹不同。"""
        target_fp = fingerprint or mcp_code_fingerprint()
        return self._store.get_meta("mcp_code_fingerprint") != target_fp

    def sync_mcp_server_if_needed(
        self,
        thread_id: Optional[str] = None,
        *,
        current_status: Optional[str] = None,
        fingerprint: Optional[str] = None,
    ) -> dict[str, Any]:
        """当 codex_router 源码变化且 Router 空闲时，推进 MCP 版本环境变量并触发 app-server 重建子进程。

        app-server 仅在 MCP 配置（含 env）发生变化时才会销毁并重建既有线程的长驻 MCP 子进程；
        为避免在仅使用插件 .mcp.json 的环境中写入残缺配置块，仅当 config.toml 已声明
        mcp_servers.codex_router.command 时才调用 config/batchWrite 更新 CODEX_ROUTER_MCP_REV。
        """
        target_fp = fingerprint or mcp_code_fingerprint()
        if self._store.get_meta("mcp_code_fingerprint") == target_fp:
            return {
                "reloaded": False,
                "reason": "up_to_date",
                "fingerprint": target_fp,
                "config_updated": False,
            }

        if thread_id:
            status_type = current_status
            if status_type is None:
                try:
                    read_resp = self._client.request(
                        "thread/read",
                        {"threadId": thread_id, "includeTurns": False},
                        timeout=10.0,
                    )
                    status_type = str(
                        ((read_resp.get("thread") or {}).get("status") or {}).get("type")
                        or "notLoaded"
                    )
                except RpcError as exc:
                    LOGGER.warning("刷新 MCP 前探活 Router 会话状态失败: %s (%s)", thread_id, exc)
                    return {
                        "reloaded": False,
                        "reason": "rpc_error",
                        "error": str(exc),
                        "fingerprint": target_fp,
                        "config_updated": False,
                    }
            # Router 正在执行用户对话或卡片动作时绝不重启 MCP，等其回落空闲后再刷新
            if status_type == "active":
                return {
                    "reloaded": False,
                    "reason": "router_busy",
                    "fingerprint": target_fp,
                    "config_updated": False,
                }

        config_updated = False
        try:
            router_cwd_str = str(self._config.router_cwd.expanduser())
            cfg_resp = self._client.request(
                "config/read",
                {"cwd": router_cwd_str, "includeLayers": True},
                timeout=10.0,
            )
            mcp_servers = ((cfg_resp or {}).get("config") or {}).get("mcp_servers") or {}
            entry = mcp_servers.get(MCP_SERVER_NAME)
            if isinstance(entry, dict) and entry.get("command"):
                # 识别 codex_router 所在配置层：app-server 的 config/batchWrite 仅允许写全局用户配置
                # （写项目层会返回 configLayerReadonly），因此项目级配置必须直接原子写盘再 reload。
                project_cfg_path: Optional[Path] = None
                for layer in (cfg_resp or {}).get("layers") or []:
                    if not isinstance(layer, dict) or layer.get("disabledReason"):
                        continue
                    layer_mcp = (
                        ((layer.get("config") or {}).get("mcp_servers") or {}).get(
                            MCP_SERVER_NAME
                        )
                    )
                    if isinstance(layer_mcp, dict) and layer_mcp.get("command"):
                        layer_name = layer.get("name") or {}
                        if (
                            layer_name.get("type") == "project"
                            and layer_name.get("dotCodexFolder")
                        ):
                            project_cfg_path = (
                                Path(str(layer_name["dotCodexFolder"])) / "config.toml"
                            )
                        break
                current_rev = str((entry.get("env") or {}).get(MCP_REV_ENV_KEY) or "")
                if current_rev != target_fp:
                    if project_cfg_path is not None:
                        updated_env = {
                            str(k): str(v)
                            for k, v in (entry.get("env") or {}).items()
                            if v is not None
                        }
                        updated_env[MCP_REV_ENV_KEY] = target_fp
                        updated_entry = {
                            "command": str(entry["command"]),
                            "args": [str(arg) for arg in (entry.get("args") or [])],
                            "env": updated_env,
                        }
                        _write_router_mcp_entry_to_toml(project_cfg_path, updated_entry)
                    else:
                        self._client.request(
                            "config/batchWrite",
                            {
                                "edits": [
                                    {
                                        "keyPath": f"mcp_servers.{MCP_SERVER_NAME}.env.{MCP_REV_ENV_KEY}",
                                        "value": target_fp,
                                        "mergeStrategy": "replace",
                                    }
                                ],
                                "reloadUserConfig": True,
                            },
                            timeout=15.0,
                        )
                    config_updated = True
            self._client.request("config/mcpServer/reload", None, timeout=20.0)
        except (RpcError, OSError, ValueError) as exc:
            LOGGER.warning("自动刷新 codex_router MCP 失败，温和降级: %s", exc)
            return {
                "reloaded": False,
                "reason": "rpc_error",
                "error": str(exc),
                "fingerprint": target_fp,
                "config_updated": config_updated,
            }

        self._store.set_meta("mcp_code_fingerprint", target_fp)
        return {
            "reloaded": True,
            "reason": "reloaded",
            "fingerprint": target_fp,
            "config_updated": config_updated,
        }

    def sync_router_instructions_if_needed(
        self,
        thread_id: str,
        *,
        current_status: Optional[str] = None,
    ) -> bool:
        """对已加载且处于空闲态的旧 Router 会话，通过 UI 不可见的 thread/inject_items 一次性热同步最新指令。

        codex app-server 对已加载线程调用 thread/resume 不会覆写内存中的 baseInstructions 与 AGENTS.md，
        因此必须依赖 thread/inject_items 将新版 developer 指令追加到模型上下文尾部以生效并打破历史惯性。
        """
        if not self.needs_instruction_sync(thread_id):
            return False
        status_type = current_status
        if status_type is None:
            try:
                read_resp = self._client.request(
                    "thread/read",
                    {"threadId": thread_id, "includeTurns": False},
                    timeout=10.0,
                )
                status_type = str(
                    ((read_resp.get("thread") or {}).get("status") or {}).get("type")
                    or "notLoaded"
                )
            except RpcError as exc:
                LOGGER.warning("热同步前探活 Router 会话状态失败: %s (%s)", thread_id, exc)
                return False

        # 仅在空闲态注入，绝不与用户正在进行的回合竞争；未加载态留待 resume 后再同步
        if status_type != "idle":
            return False

        ensure_router_workspace_agents_md(self._config.router_cwd)
        try:
            self._client.request(
                "thread/inject_items",
                {
                    "threadId": thread_id,
                    "items": [
                        {
                            "type": "message",
                            "role": "developer",
                            "content": [
                                {
                                    "type": "input_text",
                                    "text": build_router_hot_sync_developer_message(),
                                }
                            ],
                        }
                    ],
                },
                timeout=15.0,
            )
        except RpcError as exc:
            LOGGER.warning("通过 thread/inject_items 热同步 Router 指令失败: %s (%s)", thread_id, exc)
            return False

        # 同步放行最新白名单插件（如 visualize），避免旧会话继续屏蔽交互卡片插件
        disabled_plugins = collect_disabled_plugin_ids(self._client)
        apply_router_thread_settings(
            self._client,
            thread_id,
            self._config,
            disabled_plugin_ids=disabled_plugins,
        )
        self._store.set_meta(
            "router_instructions_sync", self._instructions_sync_token(thread_id)
        )
        return True

    def inspect_bound_router(self) -> dict[str, Any]:
        """只读核验当前持久化的 router_thread_id 是否存活、未归档以及是否空闲。"""
        bound_tid = self._store.get_meta("router_thread_id")
        if not bound_tid:
            return {"exists": False, "reason": "unbound", "previous_thread_id": None}

        try:
            read_resp = self._client.request(
                "thread/read",
                {"threadId": bound_tid, "includeTurns": False},
                timeout=10.0,
            )
        except RpcError as exc:
            LOGGER.info("已绑定的 Router 会话不可读（可能已删除）: %s (%s)", bound_tid, exc)
            return {
                "exists": False,
                "reason": "deleted",
                "previous_thread_id": bound_tid,
            }

        thread_obj = (read_resp or {}).get("thread") or {}
        if not thread_obj or not thread_obj.get("id"):
            return {
                "exists": False,
                "reason": "deleted",
                "previous_thread_id": bound_tid,
            }
        if is_thread_archived(thread_obj):
            return {
                "exists": False,
                "reason": "archived",
                "previous_thread_id": bound_tid,
            }

        status_obj = thread_obj.get("status") or {}
        status_type = str(status_obj.get("type") or "unknown")
        created_at = thread_obj.get("createdAt")
        if created_at is not None:
            created_str = str(created_at)
            if self._store.get_meta("router_created_at") != created_str:
                self._store.set_meta("router_created_at", created_str)
        section_obj = thread_obj.get("section")
        section_id = section_obj.get("id") if isinstance(section_obj, dict) else None
        return {
            "exists": True,
            "reason": "ok",
            "thread_id": bound_tid,
            "short_id": bound_tid[:8],
            "name": thread_obj.get("name"),
            "status": status_type,
            "active_flags": list(status_obj.get("activeFlags") or []),
            "is_idle": status_type in ("idle", "notLoaded"),
            "cwd": thread_obj.get("cwd"),
            "created_at": created_at,
            "section_id": str(section_id) if section_id else None,
        }

    def ensure_router_loaded(
        self,
        thread_id: str,
        *,
        attach_mcp: bool = False,
        python_executable: Optional[str] = None,
    ) -> bool:
        """以瘦身后的纯路由配置加载并常驻订阅 Router 线程，防止被卸载后恢复默认编程能力。"""
        ensure_router_workspace_agents_md(self._config.router_cwd)
        resume_params: dict[str, Any] = {
            "threadId": thread_id,
            "sandbox": "read-only",
            "approvalPolicy": "on-request",
            "baseInstructions": ROUTER_BASE_INSTRUCTIONS,
            "developerInstructions": ROUTER_DEVELOPER_INSTRUCTIONS,
            "config": build_router_thread_config(
                self._config,
                attach_mcp=attach_mcp,
                python_executable=python_executable,
            ),
            "excludeTurns": True,
        }
        try:
            self._client.request("thread/resume", resume_params, timeout=15.0)
        except RpcError as exc:
            LOGGER.warning("常驻加载 Router 会话失败: %s (%s)", thread_id, exc)
            return False

        disabled_plugins = collect_disabled_plugin_ids(self._client)
        apply_router_thread_settings(
            self._client,
            thread_id,
            self._config,
            disabled_plugin_ids=disabled_plugins,
        )
        self.sync_router_instructions_if_needed(thread_id)
        return True

    def _list_thread_sections(self) -> list[dict[str, Any]]:
        """分页拉取 app-server 当前全部侧边栏分组（含内置 Pinned 与用户自定义分组）。"""
        sections: list[dict[str, Any]] = []
        cursor: Optional[str] = None
        # 正常环境分组数极少，最多翻 10 页作为防循环兜底
        for _ in range(10):
            params: dict[str, Any] = {"limit": 100}
            if cursor:
                params["cursor"] = cursor
            resp = self._client.request("threadSection/list", params, timeout=10.0)
            page = (resp or {}).get("data") or []
            sections.extend(item for item in page if isinstance(item, dict))
            next_cursor = (resp or {}).get("nextCursor")
            if not next_cursor or next_cursor == cursor:
                break
            cursor = str(next_cursor)
        return sections

    @staticmethod
    def _resolve_builtin_pinned_section(
        sections: Sequence[dict[str, Any]],
    ) -> Optional[tuple[str, str]]:
        """定位 Codex 内置的 Pinned 置顶区（优先匹配固定 UUID，回退按不区分大小写的名称匹配）。"""
        for section_obj in sections:
            sec_id = str(section_obj.get("id") or "")
            if sec_id == BUILTIN_PINNED_SECTION_ID:
                sec_name = str(section_obj.get("name") or BUILTIN_PINNED_SECTION_NAME)
                return sec_id, sec_name
        for section_obj in sections:
            sec_id = str(section_obj.get("id") or "")
            sec_name = str(section_obj.get("name") or "")
            if sec_id and sec_name.strip().lower() == BUILTIN_PINNED_SECTION_NAME.lower():
                return sec_id, sec_name
        return None

    def _cleanup_empty_legacy_section(
        self,
        legacy_section_id: str,
        *,
        pinned_section_id: str,
        existing_sections: Sequence[dict[str, Any]],
    ) -> bool:
        """安全清理旧版 Router 遗留的独立自定义分区：仅当该分区确认完全为空（含归档会话）时删除。"""
        if not legacy_section_id or legacy_section_id in (
            pinned_section_id,
            BUILTIN_PINNED_SECTION_ID,
        ):
            return False
        if not any(str(sec.get("id") or "") == legacy_section_id for sec in existing_sections):
            return False

        # thread_sections 删除会通过外键 ON DELETE SET NULL 清空分区内会话的归属；
        # 必须同时确认活跃与已归档列表均为空，且任意查询报错时宁可跳过也不误删。
        for archived_flag in (False, True):
            try:
                resp = self._client.request(
                    "thread/list",
                    {
                        "sectionId": legacy_section_id,
                        "archived": archived_flag,
                        "limit": 1,
                        "useStateDbOnly": True,
                    },
                    timeout=10.0,
                )
            except RpcError as exc:
                LOGGER.debug("核查旧 Router 分区是否为空失败，跳过清理: %s (%s)", legacy_section_id, exc)
                return False
            if (resp or {}).get("data"):
                LOGGER.info("旧 Router 分区 %s 仍包含其他会话，保留不删除", legacy_section_id)
                return False

        try:
            self._client.request(
                "threadSection/delete",
                {"sectionId": legacy_section_id},
                timeout=10.0,
            )
            LOGGER.info("已清理旧版遗留的空 Router 分区: %s", legacy_section_id)
            return True
        except RpcError as exc:
            LOGGER.warning("清理旧版空 Router 分区失败，已忽略: %s (%s)", legacy_section_id, exc)
            return False

    def ensure_pinned_section(
        self,
        thread_id: str,
        *,
        current_section_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """将 Router 会话置顶到 Codex 原生内置「Pinned」区域（不再新建独立 Router 分区）。

        - 若会话已在 Pinned 区内，保持用户既有排序不打扰；
        - 若尚未置顶（如新建/自愈重建），优先插入到当前未归档置顶列表最顶部；
        - 若检测到旧版遗留的自定义 Router 分区且已完全为空，顺手安全清理。
        """
        saved_section_id = self._store.get_meta("router_section_id")

        try:
            sections = self._list_thread_sections()
        except RpcError as exc:
            LOGGER.warning("查询侧边栏置顶区失败，自动退化为普通命名展示: %s", exc)
            return {
                "pinned": False,
                "section_id": None,
                "section_name": BUILTIN_PINNED_SECTION_NAME,
                "warning": str(exc),
            }

        resolved = self._resolve_builtin_pinned_section(sections)
        if resolved is None:
            # 严格遵守不建独立 Router 分区的约定：找不到内置 Pinned 时直接温和降级
            warning_msg = "服务端未提供内置 Pinned 置顶区，已跳过置顶（不创建独立分区）"
            LOGGER.warning(warning_msg)
            return {
                "pinned": False,
                "section_id": None,
                "section_name": BUILTIN_PINNED_SECTION_NAME,
                "warning": warning_msg,
            }

        pinned_id, pinned_name = resolved
        already_pinned = current_section_id == pinned_id
        before_thread_id: Optional[str] = None

        if not already_pinned:
            try:
                pinned_resp = self._client.request(
                    "thread/list",
                    {
                        "sectionId": pinned_id,
                        "archived": False,
                        "sortKey": "section_position",
                        "sortDirection": "asc",
                        "limit": 50,
                        "useStateDbOnly": True,
                    },
                    timeout=10.0,
                )
                pinned_ids = [
                    str(item["id"])
                    for item in ((pinned_resp or {}).get("data") or [])
                    if isinstance(item, dict) and item.get("id")
                ]
                if thread_id in pinned_ids:
                    already_pinned = True
                else:
                    for candidate_id in pinned_ids:
                        if candidate_id != thread_id:
                            before_thread_id = candidate_id
                            break
            except RpcError as exc:
                # 仅用于计算顶部锚点，查询失败时退化为直接追加进 Pinned
                LOGGER.debug("读取 Pinned 顶部排序失败，退化为追加置顶: %s", exc)

        if not already_pinned:
            try:
                self._client.request(
                    "thread/section/move",
                    {
                        "threadId": thread_id,
                        "sectionId": pinned_id,
                        "beforeThreadId": before_thread_id,
                    },
                    timeout=10.0,
                )
            except RpcError as exc:
                if before_thread_id is not None:
                    # 若顶部锚点会话并发被归档/移走，退化重试一次末尾追加
                    before_thread_id = None
                    try:
                        self._client.request(
                            "thread/section/move",
                            {
                                "threadId": thread_id,
                                "sectionId": pinned_id,
                                "beforeThreadId": None,
                            },
                            timeout=10.0,
                        )
                    except RpcError as retry_exc:
                        LOGGER.warning("移入内置 Pinned 置顶区失败，退化为普通命名展示: %s", retry_exc)
                        return {
                            "pinned": False,
                            "section_id": None,
                            "section_name": pinned_name,
                            "warning": str(retry_exc),
                        }
                else:
                    LOGGER.warning("移入内置 Pinned 置顶区失败，退化为普通命名展示: %s", exc)
                    return {
                        "pinned": False,
                        "section_id": None,
                        "section_name": pinned_name,
                        "warning": str(exc),
                    }

        self._store.set_meta("router_section_id", pinned_id)
        cleaned_legacy = (
            self._cleanup_empty_legacy_section(
                saved_section_id,
                pinned_section_id=pinned_id,
                existing_sections=sections,
            )
            if saved_section_id
            else False
        )
        result: dict[str, Any] = {
            "pinned": True,
            "already_pinned": already_pinned,
            "section_id": pinned_id,
            "section_name": pinned_name,
        }
        if not already_pinned and before_thread_id is not None:
            result["before_thread_id"] = before_thread_id
        if cleaned_legacy and saved_section_id:
            result["cleaned_legacy_section_id"] = saved_section_id
        return result

    def ensure_router_session(
        self,
        *,
        force_recreate: bool = False,
        pin_section: bool = True,
        attach_mcp: bool = True,
        cwd_override: Optional[Path] = None,
        python_executable: Optional[str] = None,
    ) -> dict[str, Any]:
        """确保本机存在唯一有效的 Router 会话；若已误删/归档则自动重建并重新绑定。"""
        sync_thread_link_host_id(self._config, self._store)
        router_cwd = Path(cwd_override or self._config.router_cwd).expanduser()
        agents_md_path = ensure_router_workspace_agents_md(router_cwd)
        self._store.set_meta("router_cwd", str(router_cwd.resolve()))

        current = self.inspect_bound_router()
        if current["exists"] and not force_recreate:
            self.sync_router_instructions_if_needed(
                current["thread_id"], current_status=current["status"]
            )
            pin_res = (
                self.ensure_pinned_section(
                    current["thread_id"],
                    current_section_id=current.get("section_id"),
                )
                if pin_section
                else {
                    "pinned": False,
                    "section_id": current.get("section_id")
                    or self._store.get_meta("router_section_id"),
                }
            )
            return {
                "created": False,
                "healed": False,
                "previous_thread_id": current["thread_id"],
                "thread_id": current["thread_id"],
                "short_id": current["short_id"],
                "name": current["name"] or self._config.router_session_name,
                "status": current["status"],
                "cwd": current.get("cwd") or str(router_cwd),
                "agents_md_path": str(agents_md_path),
                "section": pin_res,
                "mcp_attached": None,
            }

        start_params: dict[str, Any] = {
            "cwd": str(router_cwd),
            "sandbox": "read-only",
            # Spike 2 硬约束：必须锁定 on-request，防止 MCP Elicitation 被静默秒拒
            "approvalPolicy": "on-request",
            "ephemeral": False,
            "baseInstructions": ROUTER_BASE_INSTRUCTIONS,
            "developerInstructions": ROUTER_DEVELOPER_INSTRUCTIONS,
            "config": build_router_thread_config(
                self._config,
                attach_mcp=attach_mcp,
                python_executable=python_executable,
            ),
        }

        start_resp = self._client.request("thread/start", start_params, timeout=20.0)
        new_tid = str(start_resp["thread"]["id"])
        try:
            self._client.request(
                "thread/name/set",
                {"threadId": new_tid, "name": self._config.router_session_name},
                timeout=10.0,
            )
        except RpcError as exc:
            LOGGER.warning("设置 Router 会话名称失败: %s", exc)

        disabled_plugins = collect_disabled_plugin_ids(self._client)
        settings_res = apply_router_thread_settings(
            self._client,
            new_tid,
            self._config,
            disabled_plugin_ids=disabled_plugins,
        )

        self._store.set_meta("router_thread_id", new_tid)
        created_at = (start_resp.get("thread") or {}).get("createdAt")
        if created_at is not None:
            self._store.set_meta("router_created_at", str(created_at))
        self._store.set_meta(
            "router_instructions_sync", self._instructions_sync_token(new_tid)
        )
        pin_res = (
            self.ensure_pinned_section(new_tid, current_section_id=None)
            if pin_section
            else {"pinned": False, "section_id": None}
        )
        was_healed = (
            not force_recreate
            and current["reason"] in ("deleted", "archived")
            and current["previous_thread_id"] is not None
        )
        return {
            "created": True,
            "healed": was_healed,
            "heal_reason": current["reason"] if was_healed else None,
            "previous_thread_id": current.get("previous_thread_id"),
            "thread_id": new_tid,
            "short_id": new_tid[:8],
            "name": self._config.router_session_name,
            "status": "idle",
            "cwd": str(router_cwd),
            "agents_md_path": str(agents_md_path),
            "section": pin_res,
            "mcp_attached": attach_mcp,
            "settings": settings_res,
        }
