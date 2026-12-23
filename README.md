# Codex Session Router

面向本地多会话并行的 Codex 统一状态维护服务与单一 `router session` 中控方案（基于 `codex-cli 0.174.0` 共享 `codex app-server`）。

## 核心定位

- **状态维护底座（Router Daemon）**：直连本地共享 `codex app-server`（`~/.codex/app-server-control/app-server-control.sock`，WebSocket + JSON-RPC 2.0），通过全局状态广播主总线 + 插件 Async Hooks + 增量分页拉取，持续维护活跃顶层会话的零成本实时事实态与关键节点轻量语义摘要（`sub-agent` 归并展示在父会话下）。
- **原生单一入口（Router Session）**：以普通 Codex 会话形态置顶在侧边栏（`Codex Router`），通过持久化极简 `baseInstructions` + `<router_cwd>/AGENTS.md`、物理裁剪 `shell`/`multi_agent`/`apps` 等无关能力、`effort="low"` 与 6 个极简 MCP 工具实现秒级响应与纯路由硬边界。
- **桌面端离线/休眠保活 + 全通知与统一派发交互卡片 + 滞留跟进 + 定时调度 + 四级自动修复（v1.8）**：**v1.8 新增远程会话离线/休眠保活与实时在途工具透出（`keepalive.py`）**——当 MacBook 休眠、SSH 断连、分叉会话未在桌面端打开，或子代理继承 `codex_app.*` 动态工具却无人订阅时，Daemon 按「零抢占宽限期」（顶层心跳 `5s` / 子代理心跳 `1s` / 其他桌面工具 `15s`）在桌面离线时返回语义诚实的 `success: True` 响应放行远端任务，桌面在线时 20–70ms 完结即自动撤回定时器零干扰，且严格绝不代答任何审批/用户输入/确认卡片；同步跟踪实时 `item/started` 与 `item/tool/call` 并在 `silent_hang` 告警中精准透出卡滞工具名。同步延续 **v1.7 Codex Desktop 原生内嵌交互卡片**（全 7 类通知完整进展展示 + 原生 `codex://` 跳转链接 + 无正文重复 + 统一非阻塞多候选/同卡新建派发卡片与 `dispatch_proposals` 防双击）、v1.6 滞留跟进提醒、v1.5 通用定时/延迟调度（`schedules_control`，默认零任务）、可点击 `codex://threads/...` 深链与 v1.4 四级自动修复（同类最多 2 次）。

## 仓库目录

- `docs/codex-router-product-design.html`：自包含离线单页产品与架构设计文档（**v1.8 · 桌面端离线保活、原生交互卡片、滞留提醒与定时调度版**），直接用浏览器打开即可阅读。
- `src/codex_router/`：MVP 1 + MVP 2 零第三方依赖 Python 实现（Python >= 3.10）：
  - `config.py`：连接路径、降噪异常阈值（`retry_loop_threshold=6`、`push_settle_seconds=30`）、v1.8 桌面离线/休眠保活参数（`enable_desktop_keepalive=True`、`keepalive_heartbeat_grace_seconds=5.0`、`keepalive_subagent_grace_seconds=1.0`、`keepalive_other_tool_grace_seconds=15.0`）、v1.7 原生交互卡片参数（`enable_interactive_cards=True`、`prefer_interactive_dispatch_card=True`、`cards_output_dir`、`cards_retention_max_files=80`、`dispatch_proposal_ttl_seconds=1800`）、v1.6 完成后滞留提醒参数（默认 `push_milestones=False`、`enable_followup_reminders=True`、`unread_stale_seconds=900` 最多 1 次、`read_idle_seconds=1800` 最多 5 次阶梯退避 `(3600, 7200, 14400, 28800)`、`followup_quiet_hours=(23, 9)`）、四级自动修复参数（`enable_auto_recovery=True`、`auto_recovery_max_attempts=2`、`auto_recovery_backoff_seconds=8.0`、`auto_recovery_compact_timeout_seconds=180.0`）、通用定时/延迟调度参数（`enable_scheduler=True`、`schedule_retry_backoffs=(30.0, 120.0, 300.0)`）、轻量摘要模型、Router Harness 瘦身、`router_enable_request_user_input` 与会话深链 `thread_link_host_id` 解析/持久化同步（`router_meta`）。
  - `app_server.py`：标准库 Unix Socket WebSocket JSON-RPC 2.0 客户端，支持实时消费全机广播通知、有界环形缓冲以及反向 `ServerRequest`（`id + method`）回调分发与线程安全回包（`respond_server_request`）。
  - `keepalive.py`：v1.8 桌面端离线/休眠保活与实时在途工具追踪模块（`DesktopKeepAliveManager`），对 `active` 顶层会话与活跃子代理动态挂载 `thread/resume(excludeTurns=True)` 并在离开 `active` 后自动 `thread/unsubscribe`（永不退订 Router）；按 5s/1s/15s 宽限期零抢占代答桌面离线期间无响应的 `codex_app.*` 工具（统一返回语义诚实的 `success: True`），严格忽略审批/用户输入/交互确认卡片与非桌面工具，并维护内存实时在途工具快照供 `silent_hang` 精准透出卡滞工具名。
  - `store.py`：SQLite WAL 7 表存储（`router_meta` / `managed_sessions` / `session_events` / `dispatch_audit` / `session_recovery` / `scheduled_tasks` / `dispatch_proposals`，`SCHEMA_VERSION = "1.7"`，兼容 v1.5/v1.6 幂等升级），落实人工标题永久锁定、sub-agent 折叠、单失败回合永久去重、告警静默、完成后滞留时钟与屏蔽态持久化（含升级冷启动基线防刷屏）、自动修复状态持久化、定时/延迟任务槽位去重状态持久化、派发提案原指令与单次确认令牌原子消费（防双击重放与过期清理）以及待推事件关联会话进度上下文（`session_context`）按优先级出队。
  - `cards.py`：v1.7 确定性原生交互卡片生成器（零 LLM 生成 token、通过官方 `visualize` 插件 `render.py --check` 静态检查），包含线程可视化目录解析与滚动清理（`cards_retention_max_files=80`）、全通知分层卡片渲染（多条事件单卡 `<hr>` 分隔、完整展示会话大方向/进展/非空阻塞/去重详情/建议下一步 + 原生 `codex://threads/...` 标题与「前往会话」跳转链接 + 差异化控制按钮）与统一派发确认卡片渲染（Top 5 候选会话 + 同卡新建会话含项目目录/自定义路径/worktree 开关/标题编辑 + `window.openai.sendFollowUpMessage` 同步点击回传与 `setWidgetState` 状态保存）。
  - `extractor.py`：Layer 1 零侵入只读采集器（零 `thread/resume` 穿透 `active` 会话，v1.8 支持融合内存 `live_in_progress_item` 透出精准在途工具名）、`subAgent` 与 `attachedToThreadId` 边界区分、`Response annotations` 清洗、幽灵 `systemError` 过滤与 `contextCompaction` 回合识别、全会话时间轴骨架采样、4 类异常判定与 `codex://threads/...` 深链/安全 Markdown 链接构造（防 `hostId` 二次编码及标题方括号转义）。
  - `summarizer.py`：Layer 2 全会话双尺度自包含摘要器（冷启动时间轴骨架 + 增量滚动更新 + 初心 Case 锚点保留 + v1.6 `followup_status` 四值跟进分类 `awaiting_user | completed | waiting_external | on_hold` + `ephemeral: true` 轻量模型调用）。
  - `followup.py`：v1.6 完成后滞留提醒引擎（未读滞留 `unread_stale` 15m 无条件提醒最多 1 次；已读未续 `read_idle` 仅对 `followup_status=awaiting_user` 且无 HOLD/已完成标题守卫、无开放 P0/P1、未屏蔽的会话按 `30m / +1h / +2h / +4h / +8h` 最多提醒 5 次，携带 `next_step` 并遵循 `23:00–09:00` 夜间静默窗口）。
  - `recovery.py`：v1.4 四级可恢复报错自动修复与两阶段自动继续状态机（`tier1_direct` 退避续跑 / `tier2_sensitive` 阶梯续跑→压缩 / `tier3_compact` 异步 `thread/compact/start`→二阶段续跑 / `tier4_non_recoverable` 立刻升级 P0；同类上限 2 次 + 链式上限 4 次、冷启动基线保护、执行前实时 `thread/read` 核查与合成 P0 兜底）。
  - `router_session.py`：单一 Router Session 生命周期与 Harness 瘦身管理（`sandbox="read-only"` + `approvalPolicy="on-request"`、持久化 `baseInstructions` 与 `~/.codex/router/AGENTS.md`、基于指令与插件白名单指纹的 `thread/inject_items` 空闲热同步 + `AGENTS.md` 与 `thread/settings` 同步、放行 `codex-router@personal` / `visualize@openai-curated-remote` / `visualize@openai-bundled` 插件白名单、透传 `CODEX_ROUTER_ENABLE_CARDS`/`CODEX_ROUTER_CARDS_DIR` 给线程级 MCP、关闭 7 项无关内置特性、`features.default_mode_request_user_input=True`、`effort="low"`、侧边栏分组置顶与误删自愈）。
  - `pusher.py`：空闲 `turn/start` 主动推送引擎（非 P0 稳定观察窗 + 推送前二次状态复核自动过期已自愈/已读/已屏蔽/已被更高次提醒覆盖的事件 + 夜间静默仅推迟滞留提醒不阻塞 P0/P1；v1.7 推送前确定性落盘分层通知交互卡片并经 UI 不可见的 `thread/inject_items(role="developer")` 在有卡时仅注入每条 1 行精确深链 + 原样透传的 `card_reference`（杜绝正文与卡片重复，同步剥离灰色气泡中冗余的 `建议下一步`），无卡时自动回退完整分点文本兜底与 `inject_items` 降级、驱动原生未读红点、忙态自动推迟合并、`notLoaded` 自动以瘦身配置 `resume`、P0 硬异常触发误删自愈）。
  - `scheduler.py`：v1.5 通用定时（scheduled）与延迟（delayed）任务调度引擎（默认零任务按需创建；支持 `once` / `interval`（含 `align_to_clock`） / `daily`（含 `weekdays`）与 `only_if_active` 零 token 静默跳过；`slot_key` 槽位幂等去重、离线漏跑多槽位收敛为最多 1 次、Router 忙态/同周期推送互斥推迟 `deferred_busy`、通过隐形 `thread/inject_items(role="developer")` + `turn/start(turnTrigger="router_scheduled_task")` 触发允许调工具的 Router 回合、瞬时 `RpcError` 指数退避重试 3 次，且 Router 缺失时不擅自静默重建）。
  - `daemon.py`：本地常驻状态维护守护进程（全局广播驱动 + 低频只读对账 + v1.8 `DesktopKeepAliveManager` 活跃顶层/子代理动态保活与实时在途工具跟踪 + `_known_ephemeral_ids` 临时线程缓存消除 120s 扫描卡顿 + 实时复读防幽灵 `systemError` + 四级自动修复调度 + v1.6 完成后滞留跟进评估 + 通用定时/延迟任务按最近到期时间动态唤醒 + 与 `ProactivePusher` 同周期互斥避让 + 仅监控顶层主会话告警、子代理仅状态折叠 + Router 线程常驻保活订阅 + 4 节点增量摘要调度 + Router 回落空闲时立即唤醒主动推送与待发定时任务）。
  - `mcp_server.py`：stdio MCP `2025-11-25` 服务端，继续保持 6 个稳定工具（均声明 `readOnlyHint=True`）：`sessions_list` / `session_detail` / `session_dispatch` / `session_create` / `alerts_control` / `schedules_control`，统一透出规范 `*_thread_url` 深链；v1.7 `session_dispatch` 扩展支持多候选会话（`candidate_thread_ids`、`recommended_target`）与同卡新建会话（`recommended_cwd`、`recommended_title`、`chosen_strategy="create_new"`、`cwd`、`name`、`use_worktree`），优先生成单一非阻塞交互式「统一派发确认卡片」并将完整原指令持久化至 `dispatch_proposals`（TTL 30m，原子消费防双击），保留 Elicitation / `request_user_input` / 文本编号降级、双向 TOCTOU 实时校验（闲转忙自动重弹忙态卡片）及兼容旧版 Git 的隔离 worktree 分叉；`schedules_control` 提供 `list/create/update/pause/resume/delete/trigger_now` 完整管理。
  - `cli.py`：统一 CLI 入口（`init-router` / `daemon`（含 `--no-keepalive`、`--no-cards`、`--push-milestones`、`--no-followup-reminders`、`--no-quiet-hours`、`--no-auto-recovery` 与 `--no-scheduler`） / `push-once`（含 `--no-cards`） / `schedules` / `print-config` / `sync-once`（严格只读，默认禁用保活且支持 `--no-cards`） / `status` / `mcp` / `hook-event`），公共参数支持 `--thread-host-id` / `CODEX_ROUTER_THREAD_HOST_ID`。
- `plugin/`：完整 Codex 本地插件包：
  - `plugin/.codex-plugin/plugin.json`：Codex 插件清单（名称、能力与默认提示词）。
  - `plugin/.mcp.json`：插件内置 `codex_router` stdio MCP 服务声明。
  - `plugin/skills/codex-router/SKILL.md`：Router Session 专属行为规范（两档展示、v1.7 统一派发交互卡片与 `card_reference` 原样透传、`[Router卡片操作]` / `[Router派发确认]` 点击回执快速执行、方案 2A 零工具主动推送（简短文本兜底 + 通知卡片）、滞留提醒屏蔽映射 `alerts_control(action="suppress_followup")`、`schedules_control` 按需定时/延迟调度与 `⏰ [Router 定时任务` 可调用工具执行规范）。
  - `plugin/hooks/hooks.json`：Async Hooks 配置，同时订阅严格互斥的 `Stop` 与 `Interrupt`（及 `SessionStart` / `PermissionRequest`）。
- `tests/`：基于标准库 `unittest` 的 87 项自动化单元测试，覆盖 v1.8 桌面端离线/休眠保活（`AppServerClient` 反向 `ServerRequest` 分发、在线桌面 20–70ms 竞态撤回零抢占、顶层 5s / 子代理 1s / 其他桌面工具 15s 宽限期与语义诚实 `success=True` 放行、严禁代答审批/用户输入/确认卡片边界、离场自动 `thread/unsubscribe`、`live_in_progress_item` 透出真实卡滞工具名与 `--no-keepalive` 开关）、存储（含 v1.5→v1.6→v1.7 幂等迁移、`session_recovery`、`scheduled_tasks` 与 `dispatch_proposals` 原子防重放）、v1.7 确定性交互卡片（7 类通知卡片完整进度、正文与卡内去重、原生 `codex://` 跳转链接 + XSS 转义 + 官方 `render.py --check` 静态检查、统一派发卡片切换候选/同卡新建含 worktree/双击幂等/忙态突变重弹、`visualize` 插件白名单与 `--no-cards` 纯文本回退）、只读采集与幽灵异常过滤、可点击 `codex://threads/...` 深链与防腰斩截断、指令指纹热同步与隐形 `developer` 推送注入、四级自动修复状态机、v1.6 完成后滞留提醒引擎、通用定时与延迟调度器、摘要器（含 `followup_status`）、Router 单实例与 Harness 瘦身、主动推送引擎、Daemon 与 MCP Server 全链路。
- `spikes/`：针对 `codex-cli 0.174.0` 真机 `app-server` 与 CLI TUI 的最小验证脚本集（零第三方 Python 依赖，不修改 `~/.codex/config.toml` 或 `~/.codex/hooks.json`）：
  - `spikes/app_server_client.py`：标准库实现的 Unix Socket WebSocket JSON-RPC 2.0 客户端。
  - `spikes/spike1_busy_fork.py`：忙态 `thread/fork(beforeTurnId)` 与 Git worktree `cwd` 覆写并发验证。
  - `spikes/spike2_elicit_mcp.py`：最小 stdio MCP 2025-11-25 服务端（含单字段生产校准版 `spike_confirm_busy_dispatch`）。
  - `spikes/spike2_elicitation.py`：`app-server` 协议层 Elicitation 验证（对比 `approvalPolicy: "never"` vs `"on-request"`、`readOnlyHint`、`accept`/`decline`/`cancel` 及 `activeFlags`）。
  - `spikes/spike2b_tui_render.py`：真实 PTY 下 `codex` CLI TUI 的 Elicitation 表单渲染与按键返回码验证。
  - `spikes/spike3_proactive_push.py`：`turn/start` 跨连接主动推送、`thread/readState/changed` 未读标记、`thread/inject_items` 可见性及未订阅全局广播验证。
  - `spikes/spike4_hooks_and_unread.py`：`firstUnread` 翻转（`null -> turnId`）、`PermissionRequest` / `Stop` / `Interrupt` Hook 触发与互斥语义及 3 线程并发验证。
  - `spikes/desktop_preview.py`：用于在本地共享 `app-server` 上拉起/清理 `[SPIKE-DESKTOP-PREVIEW]` 临时目视验收会话。

## 4 项真机 Spike 核心校准结论（v1.1）

1. **忙态 `thread/fork` 必须显式传 `beforeTurnId`（或 `lastTurnId`）**：实测带 `beforeTurnId` 分叉耗时约 `83ms`，不中断父会话且 `cwd` 覆写为新 Git worktree 生效；若漏传 `beforeTurnId`，进行中的回合会被以 `interrupted` 污染进子会话。
2. **Router 会话必须锁定 `approvalPolicy: "on-request"` 且 MCP 工具声明 `readOnlyHint: true`**：在 `approvalPolicy: "never"` 下，Codex 会拒调未声明 `readOnlyHint` 的工具，并对 `elicitation/create` 在 `~15ms` 内静默回 `decline`；同时确认等待 Elicitation 时 `activeFlags` 为 `["waitingOnApproval"]`。
3. **确认卡片收敛为单字段 `oneOf` + `default`**：`app-server` 按字母序序列化 `requestedSchema.properties`，多字段会导致可选备注字段抢占 `Field 1/2`；单字段可实现 TUI/Desktop 一键确认（TUI：`Enter`=accept、`F6`=decline、`Esc`=cancel）。
4. **全局广播升级为状态同步主总线 + 极简推送前缀**：未订阅连接也能实时收到全机 `thread/started` / `thread/status/changed` / `thread/readState/changed` / `thread/name/updated` 广播；`turn/start` 推送可稳定驱动 `firstUnread: null -> turnId` 且无需先 `thread/resume`，但合成 `userMessage` 会出现在聊天流中，须保持单行极简可读；`thread/inject_items` 仅对模型可见、UI 零可见。
5. **Hook 互斥与插件分发**：`Stop` 与 `Interrupt` 严格互斥，插件 `hooks/hooks.json` 必须同时注册两者，并利用插件级 `source: "plugin"` / `trusted` 全局生效能力避免目录信任限制。

## 生产联调校准亮点（v1.3）

- **全量派发一键确认卡片（兼容 Desktop「完全访问」）**：`session_dispatch` 对空闲（`direct_turn_start`）与忙态统一要求先确认再执行；Router 线程建连即开启 `features.default_mode_request_user_input=True`，当 Desktop「完全访问」（`approvalPolicy="never"`）导致 MCP Elicitation `<100ms` 被跳过时，在同一回合无缝弹出原生 `request_user_input` 3 按钮可点击卡片（推荐项居首 + 次优备选 + `取消派发` + 客户端自带 `Other`），并具备双向 TOCTOU 保护（忙转闲平滑直派、闲转忙重弹忙态确认）。
- **Router Harness 物理瘦身与防失忆**：持久化极简 `baseInstructions` + `~/.codex/router/AGENTS.md`，物理关闭 `shell_tool` / `unified_exec` / `multi_agent` / `apps` / `image_generation` / `goals` / `browser_use` 并按 `disabledPluginIds` 屏蔽无关插件，默认 `effort="low"` + Daemon 常驻订阅保活 + `sessions_list` 压缩至 `~4KB`，消除 3 分钟汇总延迟与越界干活。
- **告警降噪与方案 2A 零工具推送**：移除子代理异常直推（仅折叠展示，由父会话自处理）；普通会话偶发 1~5 次工具报错不告警（`retry_loop_threshold=6` + 非 P0 `30s` 稳定观察窗 + 推送前二次状态复核）；推送消息以方案 2A 零工具直出卡片、不触发应答式对话。

## 稳定性根治、四级自动修复与项目目录确认（v1.4）

- **根治线上隔夜三大痛点**：实时复读过滤过期快照产生的幽灵 `systemError` P0（`turnStatus=inProgress` 且无错误）；将 `hard_error` 去重绑定至 `latest_turn_id` 并永久只推 1 次（消除整夜 15 分钟刷屏）；缓存 `_known_ephemeral_ids` 并为异常态重摘要加增量门禁，彻底消除 500+ 临时摘要线程导致的 `120–153s` 对账阻塞（降至 `<1s`）。
- **四级可恢复报错自动修复（同类最多 2 次）**：`AutoRecoveryManager` + `session_recovery` 持久化表自动区分 Tier 1（瞬时流断/5xx/429 → 退避 8s 直接续跑）、Tier 2（Ark/Magpie 敏感词误拦截 → 第 1 次直接续跑、第 2 次异步压缩后再续跑）、Tier 3（上下文超限/加密校验失败/远程压缩报错 → 异步 `thread/compact/start` 后二阶段续跑）与 Tier 4（配额/鉴权/模型/沙箱/未知错误 → 绝不重试立刻推 P0）；具备冷启动基线保护、执行前实时 `thread/read` 核查（防抢人工控制权）、链式上限 4 次、压缩超时合成 P0 与 `--no-auto-recovery` 开关。
- **新建会话明确展示目标项目与工作目录**：`sessions_list` 的 `projects_summary[project]` 透出最近活跃 `cwd`，Router 在确认新建会话的 `request_user_input` 问题与推荐按钮中明确写清项目名与目录（如 `在 volc-tsa 新建会话 (Recommended)`），`session_create` 回执同步包含 `project` 与 `cwd`。
- **回复与主动推送内置可点击会话直达深链（含长会话热更新）**：全部 5 个 MCP 工具统一透出 `thread_url`（及派发场景的 `target_thread_url` / `source_thread_url` / `result_thread_url`）；针对已加载长生命周期 Router 会话不随 `thread/resume` 重载新指令以及历史无链接 few-shot 惯性，Router 升级后会在空闲态通过 UI 不可见的 `thread/inject_items(role="developer")` 按指令指纹一次性热同步最新规范，且每次主动推送前经同一通道注入精确深链与格式约束（保持用户气泡极简纯文本，同时在不支持 `inject_items` 时自动降级回触发语直传且绝不腰斩 URL）；本机默认生成 `codex://threads/<thread_id>`，Remote SSH 场景只需给 `daemon` 或 `init-router` 传入 `--thread-host-id remote-ssh-discovered:<host>`（或设置 `CODEX_ROUTER_THREAD_HOST_ID`），即自动持久化至 SQLite `router_meta["thread_link_host_id"]` 供独立拉起的 MCP 子进程共享，无需手改 `~/.codex/config.toml`。

## 通用定时与延迟任务调度（v1.5）

- **按需启用、默认零任务**：服务启动不内置任何定时汇报或默认任务，仅当用户在 Router Session 中提出定时/延迟诉求（如“每小时整点汇报一次活跃任务进展”“30 分钟后提醒我检查发版验证”“每天早上 9:30 巡检未处理告警”）时，由 Router 调用第 6 个通用 MCP 工具 `schedules_control` 写入 SQLite `scheduled_tasks` 表（`SCHEMA_VERSION = "1.5"`）。
- **统一 Router 内执行边界（方案 A）**：所有定时与延迟任务到期后统一在 `Codex Router` 空闲时经隐形 `thread/inject_items(role="developer")` + `turn/start(turnTrigger="router_scheduled_task", effort="low")` 触发；与方案 2A 零工具异常推送（`🔔 [Router 推送`）严格区分——识别 `⏰ [Router 定时任务` 前缀时 Router **允许自由调用 MCP 工具**实时拉取会话/详情/告警后再汇总输出，若涉及跨会话写派发则继续服从既有确认卡门禁，绝不绕过确认。
- **触发机制、去重收敛与失败处理**：Daemon 将 `store.next_schedule_wake_at()` 并入事件循环等待超时（实现近秒级精准唤醒），并与 `ProactivePusher` 同周期互斥（优先异常推送，避免双 `turn/start` 并发争抢）；每个到期槽位按 `slot_key = sched:<schedule_id>:<due_epoch>` 幂等去重，停机/睡眠漏跑多个周期时收敛为最多补跑 1 次；Router 正忙时标记 `deferred_busy` 挂起并在回落 `idle` 时由 `thread/status/changed` 自动唤醒；`only_if_active=true` 在无运行中顶层会话且无未处理 P0/P1 告警时零 token 静默跳过（`trigger_now` 不受此限）；瞬时 `turn/start` `RpcError` 在同一 `slot_key` 下退避重试 3 次（`+30s / +120s / +300s`）后标 `failed`，Router 被删/归档/未绑定时绝不擅自静默重建。

## 完成后滞留跟进提醒（v1.6）

- **替代默认 30s 无条件完成推送**：默认 `push_milestones=False`（按需可用 `--push-milestones` 恢复），只在会话完成超过阈值仍未查看或查看后遗忘未继续时推送，降低盯盘时的无效打扰。
- **未读滞留（`unread_stale`）**：顶层会话回合正常完成后若 `has_unread` 持续为 `True` 满 **15 分钟**，无条件推送 P2 提醒（最多 **1 次**，即便任务已完结也会提示查看最终结果）；若推送前用户已点开阅读，推送器二次复核自动标为 `expired`。
- **已读未续（`read_idle`）**：通过 `thread/readState/changed` 精确记录 `read_at`（完成时已在窗口内则从 `completed_at` 起算）；复用 Layer 2 轻量摘要器新增的 `followup_status` 四值判定，仅对 `awaiting_user` 且标题不含 `【HOLD】`/`[HOLD]`/`【已完成】`/`[DONE]`/`【已结束】`/`【归档】`/`【暂缓】`、无开放 P0/P1 告警、未被屏蔽的会话，在 **30 分钟**后首次推送并附 `next_step`，随后按 `+1h / +2h / +4h / +8h` 阶梯退避最多提醒 **5 次**（以 `last_reminded_at` 为锚点，且推送器自动过期已被更高次提醒取代的旧待推事件）。
- **冷启动防刷屏、夜间静默与一键屏蔽**：v1.5→v1.6 幂等 `ALTER TABLE` 升级后对历史已读空闲会话自动基线静默（零刷屏），仅保留最近 24 小时内未读完成会话的 1 次提醒；默认 `23:00–09:00` 夜间静默仅推迟 P2 滞留提醒、绝不阻塞 P0/P1（`--no-quiet-hours` 可关闭）；支持在 Router 中通过 `alerts_control` 的 `suppress_followup`（`scope="current_turn"` 仅本轮 / `scope="session"` 永久）与 `unsuppress_followup` 立即屏蔽误分类会话。

## 原生交互式通知与统一派发卡片（v1.7）

- **零 LLM 成本确定性卡片（卡片正文零重复 + 无卡文本兜底）**：由 `src/codex_router/cards.py` 用确定性 HTML 模板直接写入 Router 线程的可视化目录（`~/.codex/visualizations/<YYYY>/<MM>/<DD>/<router_thread_id>/`，保留最近 80 个文件滚动清理），通过官方 `visualize` 插件安全检查（`render.py --check`）。**有卡片时严禁正文重复卡片内已展示的信息**：通知卡片上方仅保留每条 1 行可点击 `codex://threads/...` 直达链接，派发卡片上方仅保留 1 句简短引导，紧接独占末行原样透传 `card_reference`；在 CLI/VSCode 或启用 `--no-cards` 时自动回退为完整中文分点文本交互。
- **全通知卡片携带完整会话进展、原生深链跳转与差异化控制按钮**：覆盖全部 7 类推送事件（`unread_stale`、`read_idle`、`hard_error`、`human_block_timeout`、`silent_hang`、`retry_loop`、`milestone`）；每条通知卡片均展示会话的 `project`、`git_branch`、`mission`（大方向）、`progress_short`（当前进展）、非空 `blocker_or_risk`（阻塞/风险）、剥离冗余尾段的事件详情与 `next_step`；同批次多条事件收敛为一张 `.card`（`<hr>` 分隔）。卡片标题与「前往会话」均渲染为原生 `<a href="codex://threads/...">` 深链直接跳转对应会话（不触发额外 LLM 回合）；控制类按钮在点击同步调用栈内直接调 `window.openai.sendFollowUpMessage` 发送 `[Router卡片操作]` 指令（满足 `userActivation` 约束），实现一键屏蔽本轮/永久滞留提醒、发起分叉续接、静默 1 小时或确认已知晓。
- **统一非阻塞派发确认卡片（候选会话 + 同卡新建会话一次搞定）**：`session_dispatch` 扩展支持多候选会话（Top 5）与同卡「新建会话」选项（最近项目 `cwd` 下拉 + 自定义路径输入 + 隔离 Git worktree 开关 + 可编辑标题），用户可自由切换任意候选会话与执行策略（`direct_turn_start` / `steer` / `fork_worktree` / `fork_shared` / `queue` / `interrupt`）后一键确认；完整任务原指令与单次 `confirmation_token` 持久化于 SQLite 第 7 张表 `dispatch_proposals`（TTL 30 分钟，原子消费返回 `already_executed` 防双击重放），不经前端 HTML 往返篡改且保留双向 TOCTOU 校验（闲转忙自动重弹忙态卡片）。
- **插件白名单自动放行与长会话热升级**：`DEFAULT_KEEP_PLUGIN_IDS` 自动保留 `codex-router@personal`、`visualize@openai-curated-remote` 与 `visualize@openai-bundled` 并计入指令指纹；Daemon 重启后在 Router 空闲时自动刷新 `~/.codex/router/AGENTS.md`、更新 `disabledPluginIds` 并通过 `thread/inject_items` 热同步卡片规范，无需重建现有 Router 会话。

## 桌面端离线/休眠保活与实时在途工具透出（v1.8）

- **根治 MacBook 休眠与子代理无人订阅导致的远程会话假卡死**：Codex Desktop 会向共享 `app-server` 注册 29 个客户端动态工具（`namespace="codex_app"`），最频繁的是进度心跳 `codex_app.update_running_summary`。当 MacBook 休眠、Remote SSH 断连、Router 分叉出的新会话未在桌面端打开，或子代理继承了桌面动态工具（而 Desktop 从不订阅子代理）时，`app-server` 下发的 `item/tool/call` 无人回包，导致远程任务干等卡死。
- **零抢占宽限期共存与语义诚实 `success: True` 放行**：Daemon 通过 `DesktopKeepAliveManager` 仅对处于 `active` 状态的顶层会话与子代理执行 `thread/resume(excludeTurns=True)` 动态挂载，并在线程离开 `active` 后立即 `thread/unsubscribe` 释放（永不退订 Router；`sync-once` 始终禁用以保持严格只读）。收到 `codex_app.*` 的 `item/tool/call` 后按分级宽限期等待（顶层 `update_running_summary` **5s**、子代理 **1s**、其他 `codex_app.*` 工具 **15s**）——桌面端在线时通常 20–70ms 完成并广播 `item/completed`，保活器立即取消定时器零介入；宽限期满桌面仍无响应则按工具返回语义诚实且 `success: True` 的响应（如 `"Running summary updated."`、空附件列表/无终端更新说明），避免模型误判工具故障陷入重试。
- **绝对安全边界与精准卡滞工具名透出**：严格禁止对 `item/commandExecution/requestApproval`、`item/fileChange/requestApproval`、`item/tool/requestUserInput`、`mcpServer/elicitation/request` 及任何非 `codex_app` 工具代答；同时基于已订阅会话的实时 `item/started` / `item/tool/call` / `item/completed` 维护内存实时在途工具表并注入 `inspect_thread_facts()`，使真正发生 `silent_hang` 告警时可直接透出具体卡住的工具名（而非「无进行中工具」），且仅以服务端下发的 `startedAtMs` 推进活跃时间（重放调用绝不误刷静默计时）。可通过 `codex-router daemon --no-keepalive` 显式关闭。

## 快速上手（MVP 1 + MVP 2，零第三方依赖）

```bash
# 1. 运行全部单元测试（87 项）
PYTHONPATH=src python3 -m unittest discover -s tests -v

# 2. 零改全局配置，一键创建并置顶本机唯一的 Codex Router 会话
#    （自动启用 Harness 瘦身与 Default Mode request_user_input；升级旧 Router 线程可加 --force-recreate）
PYTHONPATH=src python3 -m codex_router init-router

# 3. 执行一次严格只读状态同步（可加 --no-summarize 零模型成本体验；加 --push 顺带触发空闲推送）
PYTHONPATH=src python3 -m codex_router sync-once --no-summarize
PYTHONPATH=src python3 -m codex_router status

# 4. 启动常驻 Daemon（全机广播驱动 + 15s 只读对账 + 桌面端离线保活 + 轻量摘要 + 空闲主动推送 + 滞留跟进提醒 + 通用定时调度）
#    可选开关：--no-keepalive（关闭桌面端离线/休眠保活）/ --no-cards（关闭原生交互卡片，仅文本模式）/ --no-push / --no-auto-recovery / --no-scheduler
#              --no-followup-reminders / --no-quiet-hours（关闭 23:00-09:00 滞留提醒夜间静默）/ --push-milestones（恢复 30s 即时完成推送）
#    若通过 Remote SSH 桌面端连接本机，追加 --thread-host-id remote-ssh-discovered:<host> 即可自动同步可点击深链
PYTHONPATH=src python3 -m codex_router daemon --interval 15

# 5. 手动触发一次待推事件下发（如排查推送队列）
PYTHONPATH=src python3 -m codex_router push-once

# 6. 查看当前已配置的定时/延迟任务（默认零任务）
PYTHONPATH=src python3 -m codex_router schedules
```

### 一键生成本机挂载指引（MCP / 本地插件 / 常驻 Daemon）

直接运行以下命令即可按当前机器实际路径打印完整挂载片段（纯只读输出，不会自动改动 `~/.codex/config.toml` 或 `~/.codex/hooks.json`）：

```bash
PYTHONPATH=src python3 -m codex_router print-config --format all
```

如需全局安装 `codex-router` CLI 命令并挂载本地插件包（含 Skill 与互斥 `Stop`/`Interrupt` Async Hooks）：

```bash
# 1. 安装入口命令 codex-router
pip install --no-build-isolation -e .

# 2. （可选）全局注册 MCP 服务（若仅使用 init-router 线程级附挂可跳过）
codex mcp add codex_router -- codex-router mcp

# 3. （可选）安装本地插件到个人插件缓存目录，并在 ~/.codex/config.toml 启用
mkdir -p ~/.codex/plugins/cache/personal/codex-router
cp -R ./plugin ~/.codex/plugins/cache/personal/codex-router/0.1.0
# 然后在 ~/.codex/config.toml 追加：
# [plugins."codex-router@personal"]
# enabled = true
```

## 运行 Spike（本地需已启动 `codex app-server`）

```bash
python3 -u spikes/spike1_busy_fork.py
python3 -u spikes/spike2_elicitation.py
python3 -u spikes/spike2b_tui_render.py
python3 -u spikes/spike3_proactive_push.py
python3 -u spikes/spike4_hooks_and_unread.py

# 可选：拉起 Codex Desktop 临时目视验收会话（验收后按返回的 thread_id 删除）
python3 -u spikes/desktop_preview.py
python3 -u spikes/desktop_preview.py delete <thread_id>
```
