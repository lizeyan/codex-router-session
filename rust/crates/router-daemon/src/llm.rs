//! 基于本机 `codex app-server` 的无状态 Ephemeral LLM 调用层。
//!
//! 复用本机 Codex 鉴权，全部调用均以 `ephemeral=true, sandbox="read-only", approvalPolicy="never"` 执行，
//! 不落盘、不污染 Codex Desktop 侧边栏，且当路由模型不支持 `outputSchema` 时自动降级纯 JSON 解析。

use crate::rpc::RpcClient;
use anyhow::{Result, anyhow, bail};
use router_core::config::{CROSS_HOST_GROUP_ID, OTHER_TASKS_PROJECT_NAME, RouterConfig};
use router_core::models::{
    LivingSummary, PriorityFocus, PriorityTodo, ProgressSuggestion, ProgressSuggestionItem,
    ProgressSuggestionKind, ProjectTodoItem, ProjectWorkstreamSummary, SessionKey, SessionRecord,
};
use router_core::rules::{
    build_fallback_workstreams, collapse_whitespace, format_defer_badge_zh,
    format_local_time_context_zh, format_workstreams_plain_text, is_meaningful_summary_field,
    is_session_awaiting_user, is_session_deferred, parse_flexible_resume_datetime,
    reconcile_followup_status_consistency, sort_workstreams_stably, truncate_chars,
};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, HashMap, HashSet};
use std::time::Duration;
use tracing::warn;
use uuid::Uuid;

/// 单会话 Living Summary 输出。
#[derive(Debug, Clone)]
pub struct SummaryLlmOutput {
    pub recommended_title: String,
    pub summary: LivingSummary,
    /// `followup_status` 的判定置信度（`"high"` / `"medium"` / `"low"`）。
    pub followup_confidence: String,
    /// 仅当 `followup_confidence == "low"` 且属于可复用判定口径分歧时给出的一句话疑问，否则为空。
    pub followup_question: String,
}

/// 注入单会话 Living Summary 的通用跨会话现实上下文（无场景硬编码）。
#[derive(Debug, Clone, Default)]
pub struct LivingSummaryRealityContext {
    /// 当前本地日期时间与星期，帮助模型准确判断窗口与期限。
    pub current_local_time: String,
    /// 同项目下近期活跃或已暂缓的关联会话精简事实。
    pub same_project_peers: Vec<Value>,
    /// 跨项目已暂缓会话的恢复时间/条件及普遍外部阻塞信号。
    pub global_reality_constraints: Vec<Value>,
}

/// 后台跨会话进度统筹输出（事件驱动、低频防抖）。
#[derive(Debug, Clone, Default)]
pub struct ProgressCoordinationLlmOutput {
    /// 面向 SuperAgent 排期问答的全局现实态与推进节奏简报（<=240 字）。
    pub pacing_summary: String,
    /// 经过会话存在性与状态校验后的确认式「进度建议」卡片列表。
    pub suggestions: Vec<ProgressSuggestion>,
}
/// 项目级汇总附带的可选高杠杆核心疑问（90%+ 场景应为 `None`）。
#[derive(Debug, Clone)]
pub struct DigestSecretaryQuestionProposal {
    /// `"classification"` 或 `"phrasing"`。
    pub kind: String,
    pub question: String,
    pub context: String,
    pub current_guess: String,
    /// `(按钮文案, 选中后沉淀的长期秘书偏好规则)`。
    pub options: Vec<(String, String)>,
}

/// 项目级压缩汇总（Project Digest）输出。
#[derive(Debug, Clone)]
pub struct ProjectDigestLlmOutput {
    pub progress_summary: String,
    pub workstreams: Vec<ProjectWorkstreamSummary>,
    pub key_todos: Vec<ProjectTodoItem>,
    pub secretary_question: Option<DigestSecretaryQuestionProposal>,
}

/// 高优二阶段语义精判单条结果。
#[derive(Debug, Clone)]
pub struct PriorityJudgeVerdict {
    pub thread_id: String,
    pub verdict: bool,
    pub confidence: String,
    pub reason: String,
}

/// 高优低频深度 TODO 扫描单条新 TODO。
#[derive(Debug, Clone)]
pub struct ScannedTodoProposal {
    pub source_thread_id: String,
    pub title: String,
    pub action_prompt: String,
    pub evidence: String,
}

/// 高优低频深度 TODO 扫描完整结果（包含新提炼与自动销项）。
#[derive(Debug, Clone, Default)]
pub struct PriorityTodoScanOutput {
    pub new_todos: Vec<ScannedTodoProposal>,
    pub resolved_todo_ids: Vec<String>,
}

/// 供未归属会话语义归类参考的已有正式项目/专题目录项。
#[derive(Debug, Clone)]
pub struct ProjectCatalogEntry {
    /// 正式项目为真实 `host_id`；跨宿主专题为 `CROSS_HOST_GROUP_ID`（`"multi"`）。
    pub host_id: String,
    pub host_display: String,
    pub project_name: String,
    /// `"desktop"` 或 `"auto_topic"`。
    pub source: String,
    /// 最多 6 条代表性会话标题或目标，帮助模型理解该项目的业务语义范围。
    pub sample_titles: Vec<String>,
    /// 该项目/专题已缓存的汇总进展描述（截断后用于补充项目整体业务职责）。
    pub digest_summary: Option<String>,
}

/// 单条未归属会话语义归类后的落库结果。
#[derive(Debug, Clone)]
pub struct SessionProjectAssignment {
    pub host_id: String,
    pub thread_id: String,
    pub project_name: String,
    pub project_host_id: Option<String>,
    /// 归类置信度（`"high"` / `"medium"` / `"low"`）。
    pub confidence: String,
    /// 当置信度较低时的备选项目或专题名，供低打扰「秘书确认」作为第二选项。
    pub alternative_project: String,
    /// 简短的归类不确定性说明（置信度非低时留空）。
    pub uncertainty_note: String,
}

/// 将非空的「用户秘书偏好」规则块拼接到系统提示词尾部，确保全链路后台模型统一遵守用户口径。
fn with_secretary_prefs(base_dev_prompt: &str, prefs_block: &str) -> String {
    let trimmed = prefs_block.trim();
    if trimmed.is_empty() {
        base_dev_prompt.to_string()
    } else {
        format!("{base_dev_prompt}\n\n{trimmed}")
    }
}

const LIVING_SUMMARY_DEV_PROMPT: &str = r#"你是 Codex Router 的全会话动态摘要器。读者没有打开过原会话，必须一眼看懂这个会话**当前真正推进的事项与最新进展**。请只输出纯 JSON：
1. 事实来源优先级（极重要）：
   - `latest_turn_user_prompt`、`recent_agent_msgs_chronological`、`recent_commands_chronological` 的实际内容 > `previous_summary` > `existing_title_may_be_stale` / `initial_preview_may_be_stale`。
   - `existing_title_may_be_stale` 和 `initial_preview_may_be_stale` 经常停留在会话早期话题，严禁被它们绑架；若最新消息、命令或 MR 描述表明会话已经转向新问题、新修复或新 MR，必须果断按最新主线重写 `recommended_title`、`mission` 与 `progress_*`，剔除已无关的早期旧支线（例如早期评估已结束、当前主线已转向某个具体修复 MR 时，不要再把旧评估挂在标题和目标最前面）。
   - 反之，若最新回合只是在为**同一核心工程改动**做 CI 检查、独立代码审查或回写 MR，请保持该核心工程改动作为 `mission` 和 `recommended_title`，不要窄化成「查 CI / 等审查」。
2. recommended_title（8~20中文字）：<具体动作> + <明确业务对象> + <当前核心改动或目标>；必须跟随当前实际内容演进，绝不照抄已经过期的 `existing_title_may_be_stale`。
3. mission（<=50字）：用自然白话概括会话**当前主线**的业务或工程目标。
4. progress_short（<=52字）与 progress_detail（<=180字）：写清当前主线已落地的具体改动/验证结论与当前推进状态；严禁电报体缩写（如「两案过测」「入库过测」）、严禁机翻术语（如「释放请求」应写「合并请求/PR」或「发布」）、严禁堆砌裸 commit hash 或零散命令。
5. 保留当前主线的核心业务 Case/模块锚点（如 ACC CPU、BurnRatePOT、FaultScout），把中途内部代号白话化并仅将**当前主线仍在使用的术语**写入 `glossary_entries`（最多 8 条，不要照搬早期过期话题术语）。
6. blocker_or_risk：严格只记录**当前尚未解决、直接阻塞任务闭环的核心缺陷、协议/评测漏洞、关键缺口或外部约束**；若已无未决问题，必须严格填 `"无"`（切勿把已经解决的历史插曲写进此字段）。
7. next_step（<=42字）：当 `followup_status == "awaiting_user"` 或存在尚未修复的核心缺陷时，必须一句话写明「需要用户拍板、确认、修复或验收的具体动作」；仅当任务已完整闭环或纯外部等待时填 `"无"`。
8. followup_status（四选一，严格按以下边界判定）：
   - `awaiting_user`：只要最新助手回复定位或暴露了**尚未修复的核心缺陷/协议漏洞/数据缺口**、给出了**待用户选择的修复方案/下一步选项/反问**，或原主线目标仍未闭环，**严禁仅因上一轮是问答交互（回答了用户的追问）就标 `completed`**，必须判为 `awaiting_user`！
   - `waiting_external`：任务明确卡在外部发布窗口、环境只读权限、他人评审/审批或上游依赖上，当前无需用户做技术拍板。
   - `on_hold`：用户已在会话中明确表示暂时搁置、延期或等待某日期/条件后再继续。
   - `completed`：仅当原主线目标已完整落地闭环、没有待修复缺陷（`blocker_or_risk == "无"`）且无需用户进一步确认或决策时，才可判 `completed`。
9. followup_confidence（high / medium / low）与 followup_question：绝大多数情况请填 high 或 medium 且 followup_question 留空 ""；仅当该会话处于明显灰色地带（例如交了结果但不知道用户习惯当「已收尾」还是「待验收」），且【用户秘书偏好】里尚未约定时，才设 low 并给出一句话简洁疑问。
10. 跨会话现实上下文（`current_local_time`、`same_project_peers`、`global_reality_constraints`）：仅用于帮助你更准确地理解当前会话是否受同项目/全局共享的现实约束影响，或目标是否已被同项目另一会话落地解决；不得据此臆造当前会话未实际执行过的操作。"#;

const PROJECT_DIGEST_DEV_PROMPT: &str = r#"你是 Codex Router 的「一屏项目速览」进展梳理器。读者没有打开原会话，需要在 3 秒内看懂这个项目当前有哪些独立事项、每件事分别做到哪一步。请只输出纯 JSON（字段为 workstreams 数组）：
1. 按「独立事项」归并和拆分（最多 4 条，优先展示 blocked / awaiting_user / in_progress）：
   - 属于同一业务目标或同一功能线的多条会话，必须合并为 1 个 workstream，绝对禁止按会话逐条平铺。
   - 同一个项目下彼此不相关的并行事项（例如一个在做根因定位优化、一个在估算成本、一个在配置 MCP），必须拆分成独立的 workstream，绝不强行揉成一句。
2. topic（6~22 个中文字，必填）：第一时间讲清楚「这是哪个具体事项」（如「修复关闭内置 Memory 后的上下文残留」「ACC CPU 根因定位优化」「估算 FaultScout 全链路成本」）；禁止使用裸仓库名或「功能推进/日常优化」这类空泛标题；严禁只根据 `title` 照抄标题——当 `title_source` 不是 `"router_auto"` 或 `title` 与 `progress_detail`/`progress_short`/`mission` 不一致时，`title` 往往是早期未更新的旧标题，必须严格以 `progress_detail`、`progress_short`、`mission`、`next_step` 反映的当前实际改动来提炼 `topic` 和进展。
3. status（四选一）：
   - blocked：存在等待审批/用户输入或未恢复异常；
   - awaiting_user：已完成阶段性调研或产出，明确在等用户拍板方案或验收；
   - in_progress：正在持续推进或运行中；
   - done：近期已收尾落地且无需用户介入。
4. done_summary（<=50字，无阶段性成果时填 ""）：用自然流畅的大白话写清已经做成/落地的具体结果，突出业务价值或验证结论。
5. active_summary（<=58字，已完全收尾时填 ""）：用自然流畅的大白话写清正在推进什么、卡在哪或具体在等用户决定什么。
6. thread_ids（字符串数组，必填，至少 1 个）：填写归并进该 workstream 的输入会话 thread_id 列表（必须原样取自输入 active_sessions[].thread_id，最重要或最需要处理的会话放最前，严禁编造）。
7. 严格表达约束：
   - 绝对禁止电报体压缩缩写（如「两案过测」「四修待齐」「双端复核」「入库过测」「待收尾」）；
   - 绝对禁止英文直译/机翻黑话（如把 MR/PR 写成「释放请求」）；
   - 禁止堆砌无上下文的裸哈希、无解释的 MR/Issue 编号或零散 shell 命令；如必须提及 MR，要说明它改了什么业务内容；
   - 仅基于给定活跃窗口内的最新实际改动事实，拒绝脑补，不要把已经无关的陈旧历史或未更新的早期旧标题硬凑进来。
8. secretary_question（低打扰秘书确认，极度克制！）：
   - 90% 以上情况必须设 ask=false（其余字段留空字符串/空数组）；
   - 仅当你发现一个**高杠杆、可长期复用**的核心疑问，且【用户秘书偏好】里尚未规定时，才可设 ask=true：
     a) kind="classification"：同项目下多条会话很难判断应拆成独立事项还是合并成一条主线；
     b) kind="phrasing"：项目中高频出现晦涩内部代号/缩写，或进展表述重点拿不准用户最看重哪一维（如线上指标 vs MR进度）；
   - 绝不询问一次性技术细节、不问已有偏好覆盖的问题、不问显而易见的常识；options 必须给出 2~3 个一键短选项及对应的长期偏好规则。"#;

const PRIORITY_JUDGE_DEV_PROMPT: &str = r#"你是 Codex Router 的高优主题语义精判器。请严格判断每个候选会话是否属于指定的高优主题（不要因为同项目就无脑判 true，要看目标与业务主题是否真相关）。只输出纯 JSON。"#;

const PRIORITY_TODO_SCAN_DEV_PROMPT: &str = r#"你是 Codex Router 的高优主题低频深度 TODO 扫描器。请结合高优主题下所有已沉淀会话（settled_sessions）和刚活跃热会话（hot_sessions）以及现有 open_todos，只输出纯 JSON：
1. resolved_todo_ids：哪些 open_todos 已经被任意会话（含 settled_sessions 和 hot_sessions）解决或无需再做。
2. new_todos（最多 4 条）：仅从 settled_sessions 中提炼明确尚未推进、需要用户拍板或派发的高价值遗漏 TODO；严禁从 hot_sessions 提炼新 TODO（热会话尚未稳定）；严禁重复已有 open_todos 或臆造需求。"#;

const PROGRESS_COORDINATION_DEV_PROMPT: &str = r#"你是 Codex Router 的跨会话现实态综合与任务推进进度统筹器。你会看到当前本地时间、用户近期所有活跃与已暂缓的 Codex 会话精简事实、以及活跃高优主题。请客观综合所有会话里的现实状态与任务依赖，输出纯 JSON（绝不臆造事实、绝不硬凑建议）：
1. `pacing_summary`（<=220字白话中文）：从全局视角浓缩当前最关键的现实约束与任务推进顺序建议——明确指出①当下最值得优先推进或解开前置阻塞的主线，②哪些事项可并行推进，③哪些事项受外部窗口/环境限制/上游依赖影响适合延后，供 SuperAgent 回答排期问题时直接引用。
2. `batch_defer_suggestions`（数组，最多 2 条，宁缺毋滥）：
   - 仅当发现 **2 条及以上** `is_deferred == false` 且 `is_running == false` 的活跃会话，正共同受制于**同一个具体的现实外部约束、窗口限制、权限只读或共享前置阻塞**，短期内无法直接落地且适合统一先暂缓时，才生成建议；
   - 请尽量参考全局已有 `is_deferred == true` 会话的 `defer_resume_at_local` / `defer_condition_note` 或会话原文里提到的具体恢复节点，给出合理的 `suggested_resume_at_iso`（格式如 `"2027-01-04 09:00"`，无明确时间点时留空 `""`）与简洁的 `suggested_condition_note`（恢复推进条件）；
   - 严禁把互不相关的普通待办强行凑组；严禁包含已暂缓或正在运行中的会话；`targets` 中的每个对象必须原样引用输入会话的 `host_id` 与 `thread_id`。
3. `cross_session_complete_suggestions`（数组，最多 2 条，宁缺毋滥）：
   - 仅当某条 `awaiting_user == true` 且 `is_deferred == false` 的会话，有**确凿事实证据**表明其核心目标或待确认缺陷已在另一条会话（通常同项目）中实际落地解决、合入或被完整替代时，才建议一键标记完成；
   - 必须提供 `evidence_thread_id`（解决它的那条会话 ID）与简明证据说明；有任何不确定请留空不输出。"#;

/// 为后台一次性 `ephemeral` JSON 任务解析独立空白工作目录。
///
/// 不直接复用 `config.router_cwd`（`~/.codex/router`），避免每个摘要/汇总/归类线程在启动时
/// 自动加载 SuperAgent 专属的 `.codex/config.toml`（重复拉起 `codex-router-cli mcp` 子进程）
/// 与 `AGENTS.md`（污染结构化 JSON 提示词）。
fn resolve_ephemeral_work_dir(config: &RouterConfig) -> std::path::PathBuf {
    let isolated = std::env::temp_dir().join("codex-router-ephemeral");
    if std::fs::create_dir_all(&isolated).is_ok() {
        isolated
    } else {
        config.router_cwd.clone()
    }
}

/// 在本机 `app-server` 上启动一次性 `ephemeral=true` 线程并获取结构化 JSON 输出。
///
/// 无论本轮成功、失败还是超时，退出前都会尽力发送 `thread/unsubscribe` 释放服务端线程状态。
async fn invoke_ephemeral_json(
    client: &RpcClient,
    config: &RouterConfig,
    model: Option<&str>,
    effort: &str,
    developer_instructions: &str,
    user_prompt: &str,
    output_schema: Value,
    timeout: Duration,
) -> Result<Value> {
    let watermark = client.notification_watermark();
    let ephemeral_cwd = resolve_ephemeral_work_dir(config);
    let mut start_params = json!({
        "cwd": ephemeral_cwd.to_string_lossy().to_string(),
        "sandbox": "read-only",
        "approvalPolicy": "never",
        "ephemeral": true,
        "developerInstructions": developer_instructions,
    });
    if let Some(m) = model.filter(|s| !s.trim().is_empty()) {
        start_params["model"] = json!(m);
    }

    let start_resp = client
        .request("thread/start", start_params, Duration::from_secs(20))
        .await?;
    let ephemeral_tid = start_resp
        .get("thread")
        .and_then(|t| t.get("id"))
        .and_then(Value::as_str)
        .ok_or_else(|| anyhow!("ephemeral thread/start 未返回 thread.id"))?
        .to_string();

    let result = run_ephemeral_turn(
        client,
        &ephemeral_tid,
        watermark,
        effort,
        user_prompt,
        output_schema,
        timeout,
    )
    .await;

    // 无论成功或失败均尽力释放 ephemeral 线程引用（叠加 service 层的进程定期回收彻底消除 FD 泄漏）
    if client.is_connected() {
        let _ = client
            .request(
                "thread/unsubscribe",
                json!({"threadId": ephemeral_tid}),
                Duration::from_secs(3),
            )
            .await;
    }
    result
}

/// 执行单个 ephemeral 线程的 `turn/start`、等待终态并解析 JSON 载荷。
async fn run_ephemeral_turn(
    client: &RpcClient,
    ephemeral_tid: &str,
    watermark: u64,
    effort: &str,
    user_prompt: &str,
    output_schema: Value,
    timeout: Duration,
) -> Result<Value> {
    let mut turn_params = json!({
        "threadId": ephemeral_tid,
        "input": [{"type": "text", "text": user_prompt, "text_elements": []}],
        "effort": effort,
        "outputSchema": output_schema,
    });
    let turn_resp = match client
        .request("turn/start", turn_params.clone(), Duration::from_secs(20))
        .await
    {
        Ok(resp) => resp,
        Err(_) => {
            // 部分模型路由不支持 outputSchema，自动回退纯 Prompt JSON 约束
            if let Some(obj) = turn_params.as_object_mut() {
                obj.remove("outputSchema");
            }
            client
                .request("turn/start", turn_params, Duration::from_secs(20))
                .await?
        }
    };
    let turn_id = turn_resp
        .get("turn")
        .and_then(|t| t.get("id"))
        .and_then(Value::as_str)
        .ok_or_else(|| anyhow!("ephemeral turn/start 未返回 turn.id"))?
        .to_string();

    let completed = client
        .wait_for_notification(watermark, timeout, |msg| {
            msg.get("method").and_then(Value::as_str) == Some("turn/completed")
                && msg
                    .get("params")
                    .and_then(|p| p.get("threadId"))
                    .and_then(Value::as_str)
                    == Some(ephemeral_tid)
                && msg
                    .get("params")
                    .and_then(|p| p.get("turn"))
                    .and_then(|t| t.get("id"))
                    .and_then(Value::as_str)
                    == Some(turn_id.as_str())
        })
        .await;
    let Some(completed_msg) = completed else {
        if client.is_connected() {
            let _ = client
                .request(
                    "turn/interrupt",
                    json!({"threadId": ephemeral_tid, "turnId": turn_id}),
                    Duration::from_secs(3),
                )
                .await;
        }
        bail!("ephemeral LLM 调用超时 ({}s)", timeout.as_secs());
    };

    let completed_turn = completed_msg
        .get("params")
        .and_then(|p| p.get("turn"))
        .unwrap_or(&Value::Null);
    if let Some(err_text) = extract_ephemeral_turn_error(completed_turn) {
        bail!("ephemeral LLM 执行失败: {err_text}");
    }

    let mut final_text = String::new();
    let mut fallback_commentary = String::new();
    for msg in client.notifications_since(watermark).await {
        let params = msg.get("params").unwrap_or(&Value::Null);
        if params.get("threadId").and_then(Value::as_str) != Some(ephemeral_tid) {
            continue;
        }
        if msg.get("method").and_then(Value::as_str) == Some("item/completed") {
            let item = params.get("item").unwrap_or(&Value::Null);
            if item.get("type").and_then(Value::as_str) == Some("agentMessage") {
                if let Some(txt) = item.get("text").and_then(Value::as_str) {
                    if !txt.trim().is_empty() {
                        if item.get("phase").and_then(Value::as_str) == Some("commentary") {
                            fallback_commentary = txt.to_string();
                        } else {
                            final_text = txt.to_string();
                        }
                    }
                }
            }
        }
    }

    if final_text.trim().is_empty() {
        if let Some(items) = completed_turn.get("items").and_then(Value::as_array) {
            for item in items {
                if item.get("type").and_then(Value::as_str) != Some("agentMessage") {
                    continue;
                }
                if let Some(txt) = item
                    .get("text")
                    .and_then(Value::as_str)
                    .filter(|s| !s.trim().is_empty())
                {
                    if item.get("phase").and_then(Value::as_str) == Some("commentary") {
                        if fallback_commentary.is_empty() {
                            fallback_commentary = txt.to_string();
                        }
                    } else {
                        final_text = txt.to_string();
                    }
                }
            }
        }
    }
    if final_text.trim().is_empty() {
        final_text = fallback_commentary;
    }

    if final_text.trim().is_empty() {
        bail!("ephemeral LLM 返回空文本");
    }
    extract_json_value(&final_text)
}

/// 从 `turn/completed` 的 `turn` 对象提取失败/中断原因；正常完成时返回 `None`。
fn extract_ephemeral_turn_error(turn: &Value) -> Option<String> {
    let status = turn.get("status").and_then(Value::as_str);
    let err_msg = turn
        .get("error")
        .filter(|v| !v.is_null())
        .and_then(|err| {
            let msg = err
                .get("message")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty());
            let detail = err
                .get("additionalDetails")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty());
            match (msg, detail) {
                (Some(m), Some(d)) if !m.contains(d) => Some(format!("{m} ({d})")),
                (Some(m), _) => Some(m.to_string()),
                (None, Some(d)) => Some(d.to_string()),
                (None, None) => None,
            }
        });
    match status {
        Some("failed") => Some(err_msg.unwrap_or_else(|| "turn status=failed".to_string())),
        Some("interrupted") => Some(err_msg.unwrap_or_else(|| "turn status=interrupted".to_string())),
        _ => None,
    }
}

/// 构造喂给 Living Summary 模型的事实态载荷。
///
/// 显式将原有标题与首条预览标记为 `*_may_be_stale`，并将旧词表裁剪为与近期事实或上轮摘要
/// 相关的最多 12 条，避免长会话前期话题的陈旧词条反向污染最新主题判断。
/// 为指定目标会话构造通用跨会话现实上下文（当前本地时间 + 同项目关联会话 + 全局已暂缓/外部约束信号）。
pub fn build_living_summary_reality_context(
    target: &SessionRecord,
    all_sessions: &[SessionRecord],
    now_ts: i64,
) -> LivingSummaryRealityContext {
    let recent_cutoff = now_ts - 14 * 86_400;
    let target_key = target.key();

    let mut same_project_candidates: Vec<&SessionRecord> = all_sessions
        .iter()
        .filter(|s| {
            s.key() != target_key
                && s.project_name.eq_ignore_ascii_case(&target.project_name)
                && (s.is_running()
                    || is_session_deferred(s, now_ts)
                    || s.last_activity_at >= recent_cutoff)
        })
        .collect();
    same_project_candidates.sort_by(|a, b| {
        is_session_deferred(b, now_ts)
            .cmp(&is_session_deferred(a, now_ts))
            .then_with(|| b.is_running().cmp(&a.is_running()))
            .then_with(|| b.last_activity_at.cmp(&a.last_activity_at))
    });
    let same_project_peers: Vec<Value> = same_project_candidates
        .into_iter()
        .take(10)
        .map(|s| {
            let deferred = is_session_deferred(s, now_ts);
            json!({
                "thread_id": s.thread_id,
                "host": s.host_display_name,
                "title": s.display_title,
                "status": s.status,
                "followup_status": s.summary.followup_status,
                "is_deferred": deferred,
                "defer_badge": if deferred { format_defer_badge_zh(s, now_ts).unwrap_or_default() } else { String::new() },
                "defer_condition_note": s.defer.condition_note.as_deref().unwrap_or(""),
                "progress_short": truncate_chars(&s.summary.progress_short, 72),
                "blocker_or_risk": truncate_chars(&s.summary.blocker_or_risk, 96),
            })
        })
        .collect();

    // 跨项目现实约束：优先注入所有跨项目已暂缓会话的恢复时间与条件，其次补充处于外部等待的阻塞事实
    let mut deferred_global: Vec<&SessionRecord> = all_sessions
        .iter()
        .filter(|s| s.key() != target_key && is_session_deferred(s, now_ts))
        .collect();
    deferred_global.sort_by(|a, b| {
        b.defer
            .resume_at
            .is_some()
            .cmp(&a.defer.resume_at.is_some())
            .then_with(|| b.last_activity_at.cmp(&a.last_activity_at))
    });
    let mut global_reality_constraints: Vec<Value> = deferred_global
        .into_iter()
        .take(10)
        .map(|s| {
            let resume_local = s
                .defer
                .resume_at
                .map(format_local_time_context_zh)
                .unwrap_or_default();
            json!({
                "kind": "deferred_session",
                "project": s.project_name,
                "host": s.host_display_name,
                "title": s.display_title,
                "resume_at_local": resume_local,
                "condition_note": s.defer.condition_note.as_deref().unwrap_or(""),
                "blocker_or_risk": truncate_chars(&s.summary.blocker_or_risk, 96),
            })
        })
        .collect();

    let mut external_wait_peers: Vec<&SessionRecord> = all_sessions
        .iter()
        .filter(|s| {
            s.key() != target_key
                && !is_session_deferred(s, now_ts)
                && s.last_activity_at >= now_ts - 7 * 86_400
                && s.summary.followup_status.as_deref() == Some("waiting_external")
                && is_meaningful_summary_field(&s.summary.blocker_or_risk)
        })
        .collect();
    external_wait_peers.sort_by(|a, b| b.last_activity_at.cmp(&a.last_activity_at));
    for s in external_wait_peers.into_iter().take(6) {
        global_reality_constraints.push(json!({
            "kind": "external_blocker",
            "project": s.project_name,
            "host": s.host_display_name,
            "title": s.display_title,
            "blocker_or_risk": truncate_chars(&s.summary.blocker_or_risk, 96),
        }));
    }

    LivingSummaryRealityContext {
        current_local_time: format_local_time_context_zh(now_ts),
        same_project_peers,
        global_reality_constraints,
    }
}

fn build_living_summary_payload(
    session: &SessionRecord,
    reality: &LivingSummaryRealityContext,
) -> Value {
    let recent_context = [
        session.opening_user_prompt.as_str(),
        &session.recent_agent_msgs.join("\n"),
        &session
            .recent_commands
            .iter()
            .filter_map(|cmd| cmd.get("command").and_then(Value::as_str))
            .collect::<Vec<_>>()
            .join("\n"),
        session.summary.progress_detail.as_str(),
        session.summary.progress_short.as_str(),
    ]
    .join("\n")
    .to_lowercase();

    let mut compact_glossary = BTreeMap::new();
    for (term, meaning) in &session.summary.glossary {
        if compact_glossary.len() >= 12 {
            break;
        }
        let needle = term.trim().to_lowercase();
        if !needle.is_empty() && recent_context.contains(&needle) {
            compact_glossary.insert(term.clone(), meaning.clone());
        }
    }

    json!({
        "host": session.host_display_name,
        "project": session.project_name,
        "current_local_time": reality.current_local_time,
        "existing_title_may_be_stale": session.display_title,
        "title_source": session.title_source,
        "status": session.status,
        "active_flags": session.active_flags,
        "initial_preview_may_be_stale": session.preview,
        "latest_turn_user_prompt": session.opening_user_prompt,
        "recent_agent_msgs_chronological": session.recent_agent_msgs,
        "recent_commands_chronological": session.recent_commands,
        "anomalies": session.anomalies,
        "active_subagents": session.subagents.iter().map(|sub| json!({
            "nickname": sub.nickname,
            "role": sub.role,
            "status": sub.status,
            "preview": sub.preview
        })).collect::<Vec<_>>(),
        "previous_summary": {
            "mission": session.summary.mission,
            "progress_short": session.summary.progress_short,
            "progress_detail": session.summary.progress_detail,
            "glossary": compact_glossary,
        },
        "same_project_peers": reality.same_project_peers,
        "global_reality_constraints": reality.global_reality_constraints,
    })
}

/// 合并并裁剪会话术语词表：优先采纳本轮模型输出，仅保留仍在新摘要中出现的旧词条，总数封顶 12 条。
///
/// 避免早期只追加不淘汰的逻辑让长会话累积数十条过时术语，进而导致后续摘要持续漂移回旧话题。
fn merge_living_summary_glossary(
    prev: &BTreeMap<String, String>,
    entries: Option<&[Value]>,
    active_texts: &[&str],
) -> BTreeMap<String, String> {
    const MAX_GLOSSARY_ENTRIES: usize = 12;
    let mut merged = BTreeMap::new();

    if let Some(items) = entries {
        for entry in items {
            if merged.len() >= MAX_GLOSSARY_ENTRIES {
                break;
            }
            if let (Some(term), Some(meaning)) = (
                entry.get("term").and_then(Value::as_str),
                entry.get("meaning").and_then(Value::as_str),
            ) {
                let clean_term = collapse_whitespace(term);
                let clean_meaning = collapse_whitespace(meaning);
                if !clean_term.is_empty() && !clean_meaning.is_empty() {
                    merged.insert(clean_term, truncate_chars(&clean_meaning, 80));
                }
            }
        }
    }

    if merged.len() < MAX_GLOSSARY_ENTRIES && !prev.is_empty() {
        let haystack = active_texts.join("\n").to_lowercase();
        for (term, meaning) in prev {
            if merged.len() >= MAX_GLOSSARY_ENTRIES {
                break;
            }
            if merged.contains_key(term) {
                continue;
            }
            let needle = term.trim().to_lowercase();
            if !needle.is_empty() && haystack.contains(&needle) {
                merged.insert(term.clone(), meaning.clone());
            }
        }
    }

    merged
}

/// 构造喂给项目级汇总模型的载荷，附带 `title_source` 并放宽 `progress_detail` 截断上限以保留具体改动细节。
fn build_project_digest_payload(
    host_display_name: &str,
    project_name: &str,
    ordered: &[&SessionRecord],
    now_ts: i64,
) -> Value {
    json!({
        "host": host_display_name,
        "project": project_name,
        "active_sessions": ordered.iter().take(12).map(|sess| json!({
            "host": sess.host_display_name,
            "thread_id": sess.thread_id,
            "title": sess.display_title,
            "title_source": sess.title_source,
            "is_running": sess.is_running(),
            "is_waiting_human": sess.is_waiting_human(),
            "status": sess.status,
            "active_flags": sess.active_flags,
            "followup_status": sess.followup.status.as_deref().or(sess.summary.followup_status.as_deref()),
            "last_activity_age": format_age_zh(sess.last_activity_at, now_ts),
            "mission": sess.summary.mission,
            "progress_short": if sess.summary.progress_short.is_empty() {
                truncate_chars(&collapse_whitespace(&sess.preview), 110)
            } else {
                sess.summary.progress_short.clone()
            },
            "progress_detail": truncate_chars(&collapse_whitespace(&sess.summary.progress_detail), 220),
            "blocker": sess.summary.blocker_or_risk,
            "next_step": sess.summary.next_step,
            "anomalies": sess.anomalies,
        })).collect::<Vec<_>>(),
    })
}

/// 为单个会话生成或增量滚动更新 Living Summary（默认跟随本机 Codex 主模型 + `low` 思考强度）。
pub async fn generate_living_summary(
    client: &RpcClient,
    config: &RouterConfig,
    session: &SessionRecord,
    reality: &LivingSummaryRealityContext,
    prefs_block: &str,
    now_ts: i64,
) -> Result<SummaryLlmOutput> {
    let schema = json!({
        "type": "object",
        "additionalProperties": false,
        "required": [
            "recommended_title", "mission", "progress_short", "progress_detail",
            "blocker_or_risk", "next_step", "followup_status", "followup_confidence",
            "followup_question", "glossary_entries"
        ],
        "properties": {
            "recommended_title": {"type": "string"},
            "mission": {"type": "string"},
            "progress_short": {"type": "string"},
            "progress_detail": {"type": "string"},
            "blocker_or_risk": {"type": "string"},
            "next_step": {"type": "string"},
            "followup_status": {
                "type": "string",
                "enum": ["awaiting_user", "completed", "waiting_external", "on_hold"]
            },
            "followup_confidence": {
                "type": "string",
                "enum": ["high", "medium", "low"]
            },
            "followup_question": {"type": "string"},
            "glossary_entries": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": false,
                    "required": ["term", "meaning"],
                    "properties": {
                        "term": {"type": "string"},
                        "meaning": {"type": "string"}
                    }
                }
            }
        }
    });

    let payload = build_living_summary_payload(session, reality);

    let prompt = format!(
        "请根据以下会话事实态生成全会话自包含中文摘要 JSON：\n{}",
        serde_json::to_string(&payload)?
    );
    let dev_prompt = with_secretary_prefs(LIVING_SUMMARY_DEV_PROMPT, prefs_block);
    let val = invoke_ephemeral_json(
        client,
        config,
        config.summary_model.as_deref(),
        &config.summary_effort,
        &dev_prompt,
        &prompt,
        schema,
        Duration::from_secs(60),
    )
    .await?;

    Ok(parse_living_summary_output(session, &val, now_ts))
}

/// 解析单会话摘要模型 JSON 输出，并应用窄口径状态一致性兜底（拦截 `completed` + 未解决缺陷自相矛盾）。
fn parse_living_summary_output(
    session: &SessionRecord,
    val: &Value,
    now_ts: i64,
) -> SummaryLlmOutput {
    let followup_status = val
        .get("followup_status")
        .and_then(Value::as_str)
        .filter(|s| matches!(*s, "awaiting_user" | "completed" | "waiting_external" | "on_hold"))
        .map(String::from);
    let followup_confidence = match val
        .get("followup_confidence")
        .and_then(Value::as_str)
        .map(str::trim)
    {
        Some("low") => "low",
        Some("medium") => "medium",
        _ => "high",
    }
    .to_string();
    let followup_question = truncate_chars(
        &collapse_whitespace(
            val.get("followup_question")
                .and_then(Value::as_str)
                .unwrap_or(""),
        ),
        90,
    );

    let recommended_title = truncate_chars(
        &collapse_whitespace(
            val.get("recommended_title")
                .and_then(Value::as_str)
                .unwrap_or(""),
        ),
        32,
    );
    let mission = truncate_chars(
        &collapse_whitespace(val.get("mission").and_then(Value::as_str).unwrap_or("")),
        80,
    );
    let progress_short = truncate_chars(
        &collapse_whitespace(
            val.get("progress_short")
                .and_then(Value::as_str)
                .unwrap_or(""),
        ),
        72,
    );
    let progress_detail = truncate_chars(
        &collapse_whitespace(
            val.get("progress_detail")
                .and_then(Value::as_str)
                .unwrap_or(""),
        ),
        220,
    );
    let blocker_or_risk = truncate_chars(
        &collapse_whitespace(
            val.get("blocker_or_risk")
                .and_then(Value::as_str)
                .unwrap_or("无"),
        ),
        120,
    );
    let next_step = truncate_chars(
        &collapse_whitespace(val.get("next_step").and_then(Value::as_str).unwrap_or("无")),
        80,
    );
    let (reconciled_status, reconciled_next_step) =
        reconcile_followup_status_consistency(followup_status, &blocker_or_risk, &next_step);
    let glossary = merge_living_summary_glossary(
        &session.summary.glossary,
        val.get("glossary_entries").and_then(Value::as_array).map(Vec::as_slice),
        &[
            recommended_title.as_str(),
            mission.as_str(),
            progress_short.as_str(),
            progress_detail.as_str(),
            blocker_or_risk.as_str(),
            reconciled_next_step.as_str(),
        ],
    );

    SummaryLlmOutput {
        recommended_title,
        summary: LivingSummary {
            mission,
            progress_short,
            progress_detail,
            blocker_or_risk,
            next_step: reconciled_next_step,
            followup_status: reconciled_status,
            glossary,
            updated_at: Some(now_ts),
        },
        followup_confidence,
        followup_question,
    }
}

/// 计算跨会话进度统筹输入指纹：仅当活跃/已暂缓会话的状态、摘要、阻塞、暂缓条件或高优主题发生变化时才重新统筹。
pub fn compute_progress_coordination_fingerprint(
    sessions: &[SessionRecord],
    focuses: &[PriorityFocus],
    now_ts: i64,
) -> String {
    let cutoff = now_ts - 7 * 86_400;
    let mut relevant: Vec<&SessionRecord> = sessions
        .iter()
        .filter(|s| {
            s.is_running()
                || is_session_deferred(s, now_ts)
                || is_session_awaiting_user(s)
                || s.last_activity_at >= cutoff
        })
        .collect();
    relevant.sort_by(|a, b| {
        a.host_id
            .cmp(&b.host_id)
            .then_with(|| a.thread_id.cmp(&b.thread_id))
    });

    let mut hasher = Sha256::new();
    for s in relevant {
        let deferred = is_session_deferred(s, now_ts);
        let line = format!(
            "{}|{}|{}|{}|{:?}|{}|{:?}|{}|{}|{}\n",
            s.host_id,
            s.thread_id,
            s.project_name,
            s.status,
            s.summary.followup_status,
            deferred,
            s.defer.resume_at,
            s.defer.condition_note.as_deref().unwrap_or(""),
            s.summary.blocker_or_risk,
            s.summary.progress_short,
        );
        hasher.update(line.as_bytes());
    }
    let mut active_focus_names: Vec<&str> = focuses
        .iter()
        .filter(|f| f.state == "active")
        .map(|f| f.name.as_str())
        .collect();
    active_focus_names.sort_unstable();
    for name in active_focus_names {
        hasher.update(name.as_bytes());
        hasher.update(b"\n");
    }
    format!("{:x}", hasher.finalize())
}

/// 执行一次全局跨会话现实态综合与进度统筹，产出确认式「批量暂缓 / 跨会话收尾」建议卡及 SuperAgent 排期简报。
pub async fn generate_progress_suggestions(
    client: &RpcClient,
    config: &RouterConfig,
    sessions: &[SessionRecord],
    focuses: &[PriorityFocus],
    prefs_block: &str,
    now_ts: i64,
) -> Result<ProgressCoordinationLlmOutput> {
    let cutoff = now_ts - 7 * 86_400;
    let mut scoped: Vec<&SessionRecord> = sessions
        .iter()
        .filter(|s| {
            s.is_running()
                || is_session_deferred(s, now_ts)
                || is_session_awaiting_user(s)
                || s.last_activity_at >= cutoff
        })
        .collect();
    // 优先纳入待处理、已暂缓（带现实约束时间线）及高优会话，封顶 45 条控制 token 成本
    scoped.sort_by(|a, b| {
        let rank = |s: &SessionRecord| -> u8 {
            if is_session_deferred(s, now_ts) {
                0
            } else if is_session_awaiting_user(s) || s.is_waiting_human() {
                1
            } else if s.is_high_priority() || s.is_running() {
                2
            } else {
                3
            }
        };
        rank(a)
            .cmp(&rank(b))
            .then_with(|| b.last_activity_at.cmp(&a.last_activity_at))
    });
    scoped.truncate(45);

    if scoped.len() < 2 {
        return Ok(ProgressCoordinationLlmOutput::default());
    }

    let session_rows: Vec<Value> = scoped
        .iter()
        .map(|s| {
            let deferred = is_session_deferred(s, now_ts);
            json!({
                "host_id": s.host_id,
                "host": s.host_display_name,
                "thread_id": s.thread_id,
                "project": s.project_name,
                "title": s.display_title,
                "is_running": s.is_running(),
                "is_waiting_human": s.is_waiting_human(),
                "is_high_priority": s.is_high_priority(),
                "is_deferred": deferred,
                "awaiting_user": is_session_awaiting_user(s),
                "followup_status": s.summary.followup_status,
                "defer_resume_at_local": s.defer.resume_at.map(format_local_time_context_zh).unwrap_or_default(),
                "defer_condition_note": s.defer.condition_note.as_deref().unwrap_or(""),
                "mission": truncate_chars(&s.summary.mission, 64),
                "progress_short": truncate_chars(&s.summary.progress_short, 72),
                "blocker_or_risk": truncate_chars(&s.summary.blocker_or_risk, 100),
                "next_step": truncate_chars(&s.summary.next_step, 64),
            })
        })
        .collect();
    let focus_rows: Vec<Value> = focuses
        .iter()
        .filter(|f| f.state == "active")
        .map(|f| {
            json!({
                "name": f.name,
                "description": truncate_chars(&f.description, 100),
                "projects": f.projects,
            })
        })
        .collect();

    let payload = json!({
        "current_local_time": format_local_time_context_zh(now_ts),
        "priority_focuses": focus_rows,
        "sessions": session_rows,
    });

    let schema = json!({
        "type": "object",
        "additionalProperties": false,
        "required": [
            "pacing_summary",
            "batch_defer_suggestions",
            "cross_session_complete_suggestions"
        ],
        "properties": {
            "pacing_summary": {"type": "string"},
            "batch_defer_suggestions": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": false,
                    "required": [
                        "title",
                        "rationale",
                        "suggested_resume_at_iso",
                        "suggested_condition_note",
                        "targets"
                    ],
                    "properties": {
                        "title": {"type": "string"},
                        "rationale": {"type": "string"},
                        "suggested_resume_at_iso": {"type": "string"},
                        "suggested_condition_note": {"type": "string"},
                        "targets": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "additionalProperties": false,
                                "required": ["host_id", "thread_id", "reason_snippet"],
                                "properties": {
                                    "host_id": {"type": "string"},
                                    "thread_id": {"type": "string"},
                                    "reason_snippet": {"type": "string"}
                                }
                            }
                        }
                    }
                }
            },
            "cross_session_complete_suggestions": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": false,
                    "required": ["title", "rationale", "targets"],
                    "properties": {
                        "title": {"type": "string"},
                        "rationale": {"type": "string"},
                        "targets": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "additionalProperties": false,
                                "required": [
                                    "host_id",
                                    "thread_id",
                                    "evidence_thread_id",
                                    "reason_snippet"
                                ],
                                "properties": {
                                    "host_id": {"type": "string"},
                                    "thread_id": {"type": "string"},
                                    "evidence_thread_id": {"type": "string"},
                                    "reason_snippet": {"type": "string"}
                                }
                            }
                        }
                    }
                }
            }
        }
    });

    let prompt = format!(
        "请基于以下全局多宿主会话现实态与时间上下文，输出跨会话推进进度简报与高置信度确认式建议 JSON：\n{}",
        serde_json::to_string(&payload)?
    );
    let dev_prompt = with_secretary_prefs(PROGRESS_COORDINATION_DEV_PROMPT, prefs_block);
    let val = invoke_ephemeral_json(
        client,
        config,
        config.priority_match_model.as_deref(),
        &config.priority_match_effort,
        &dev_prompt,
        &prompt,
        schema,
        Duration::from_secs(75),
    )
    .await?;

    Ok(parse_progress_coordination_output(&val, sessions, now_ts))
}

/// 校验并规范化跨会话进度统筹模型输出，彻底过滤幻觉 ID、已暂缓/运行中目标与弱证据收尾建议。
fn parse_progress_coordination_output(
    val: &Value,
    all_sessions: &[SessionRecord],
    now_ts: i64,
) -> ProgressCoordinationLlmOutput {
    let sess_by_key: HashMap<SessionKey, &SessionRecord> =
        all_sessions.iter().map(|s| (s.key(), s)).collect();
    let sess_by_tid: HashMap<&str, &SessionRecord> = all_sessions
        .iter()
        .map(|s| (s.thread_id.as_str(), s))
        .collect();

    let resolve_session = |host_id: &str, thread_id: &str| -> Option<&SessionRecord> {
        let tid = thread_id.trim();
        if tid.is_empty() {
            return None;
        }
        if let Some(s) = sess_by_key.get(&SessionKey::new(host_id.trim(), tid)) {
            return Some(*s);
        }
        if let Some(s) = sess_by_tid.get(tid) {
            return Some(*s);
        }
        if tid.len() >= 6 {
            let matches: Vec<&SessionRecord> = all_sessions
                .iter()
                .filter(|s| s.thread_id.starts_with(tid))
                .collect();
            if matches.len() == 1 {
                return Some(matches[0]);
            }
        }
        None
    };

    let pacing_summary = truncate_chars(
        &collapse_whitespace(
            val.get("pacing_summary")
                .and_then(Value::as_str)
                .unwrap_or(""),
        ),
        240,
    );
    let mut suggestions = Vec::new();

    if let Some(arr) = val.get("batch_defer_suggestions").and_then(Value::as_array) {
        for entry in arr.iter().take(2) {
            let title = truncate_chars(
                &collapse_whitespace(entry.get("title").and_then(Value::as_str).unwrap_or("")),
                48,
            );
            let rationale = truncate_chars(
                &collapse_whitespace(entry.get("rationale").and_then(Value::as_str).unwrap_or("")),
                160,
            );
            if title.is_empty() || rationale.is_empty() {
                continue;
            }
            let resume_raw = entry
                .get("suggested_resume_at_iso")
                .and_then(Value::as_str)
                .unwrap_or("");
            let suggested_resume_at = parse_flexible_resume_datetime(resume_raw, now_ts);
            let condition_note = truncate_chars(
                &collapse_whitespace(
                    entry
                        .get("suggested_condition_note")
                        .and_then(Value::as_str)
                        .unwrap_or(""),
                ),
                100,
            );
            let mut seen = HashSet::new();
            let mut items = Vec::new();
            if let Some(targets) = entry.get("targets").and_then(Value::as_array) {
                for t in targets {
                    let hid = t.get("host_id").and_then(Value::as_str).unwrap_or("");
                    let tid = t.get("thread_id").and_then(Value::as_str).unwrap_or("");
                    let Some(sess) = resolve_session(hid, tid) else {
                        continue;
                    };
                    // 绝不把运行中或已经暂缓的会话放进批量暂缓建议
                    if sess.is_running() || is_session_deferred(sess, now_ts) {
                        continue;
                    }
                    let key = sess.key();
                    if !seen.insert(key) {
                        continue;
                    }
                    let reason_snippet = truncate_chars(
                        &collapse_whitespace(
                            t.get("reason_snippet").and_then(Value::as_str).unwrap_or(""),
                        ),
                        80,
                    );
                    items.push(ProgressSuggestionItem {
                        host_id: sess.host_id.clone(),
                        host_name: sess.host_display_name.clone(),
                        thread_id: sess.thread_id.clone(),
                        project_name: sess.project_name.clone(),
                        session_title: sess.display_title.clone(),
                        reason_snippet,
                        evidence_thread_id: None,
                    });
                }
            }
            if items.len() < 2 {
                continue;
            }
            let mut id_parts: Vec<String> = items
                .iter()
                .map(|i| format!("{}:{}", i.host_id, i.thread_id))
                .collect();
            id_parts.sort();
            let dedup_key = format!("batch_defer:{}", id_parts.join(","));
            suggestions.push(ProgressSuggestion {
                suggestion_id: format!("ps-{}", Uuid::new_v4().simple()),
                kind: ProgressSuggestionKind::BatchDefer,
                dedup_key,
                title,
                rationale,
                suggested_resume_at,
                suggested_never_remind: false,
                suggested_condition_note: condition_note,
                items,
                state: "open".to_string(),
                created_at: now_ts,
                updated_at: now_ts,
            });
        }
    }

    if let Some(arr) = val
        .get("cross_session_complete_suggestions")
        .and_then(Value::as_array)
    {
        for entry in arr.iter().take(2) {
            let title = truncate_chars(
                &collapse_whitespace(entry.get("title").and_then(Value::as_str).unwrap_or("")),
                48,
            );
            let rationale = truncate_chars(
                &collapse_whitespace(entry.get("rationale").and_then(Value::as_str).unwrap_or("")),
                160,
            );
            if title.is_empty() || rationale.is_empty() {
                continue;
            }
            let mut seen = HashSet::new();
            let mut items = Vec::new();
            if let Some(targets) = entry.get("targets").and_then(Value::as_array) {
                for t in targets {
                    let hid = t.get("host_id").and_then(Value::as_str).unwrap_or("");
                    let tid = t.get("thread_id").and_then(Value::as_str).unwrap_or("");
                    let ev_tid = t
                        .get("evidence_thread_id")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .trim();
                    let Some(sess) = resolve_session(hid, tid) else {
                        continue;
                    };
                    let Some(ev_sess) = resolve_session(hid, ev_tid) else {
                        continue;
                    };
                    if sess.key() == ev_sess.key()
                        || is_session_deferred(sess, now_ts)
                        || !is_session_awaiting_user(sess)
                    {
                        continue;
                    }
                    let key = sess.key();
                    if !seen.insert(key) {
                        continue;
                    }
                    let reason_snippet = truncate_chars(
                        &collapse_whitespace(
                            t.get("reason_snippet").and_then(Value::as_str).unwrap_or(""),
                        ),
                        88,
                    );
                    items.push(ProgressSuggestionItem {
                        host_id: sess.host_id.clone(),
                        host_name: sess.host_display_name.clone(),
                        thread_id: sess.thread_id.clone(),
                        project_name: sess.project_name.clone(),
                        session_title: sess.display_title.clone(),
                        reason_snippet,
                        evidence_thread_id: Some(ev_sess.thread_id.clone()),
                    });
                }
            }
            if items.is_empty() {
                continue;
            }
            let mut id_parts: Vec<String> = items
                .iter()
                .map(|i| format!("{}:{}", i.host_id, i.thread_id))
                .collect();
            id_parts.sort();
            let dedup_key = format!("cross_complete:{}", id_parts.join(","));
            suggestions.push(ProgressSuggestion {
                suggestion_id: format!("ps-{}", Uuid::new_v4().simple()),
                kind: ProgressSuggestionKind::CrossSessionComplete,
                dedup_key,
                title,
                rationale,
                suggested_resume_at: None,
                suggested_never_remind: false,
                suggested_condition_note: String::new(),
                items,
                state: "open".to_string(),
                created_at: now_ts,
                updated_at: now_ts,
            });
        }
    }

    ProgressCoordinationLlmOutput {
        pacing_summary,
        suggestions,
    }
}

/// 合成项目级结构化白话汇总（Project Digest）：按独立事项合并同线会话、拆分无关事项，并输出清晰易懂的进展描述。
///
/// 默认使用 `config.project_digest_model`（`None` 时直接继承本机 `~/.codex/config.toml` 默认模型与 Provider）
/// 配合 `config.project_digest_effort`（默认 `low`，可在设置页切换），兼顾响应速度与白话清晰度。
pub async fn generate_project_digest(
    client: &RpcClient,
    config: &RouterConfig,
    host_display_name: &str,
    project_name: &str,
    sessions: &[&SessionRecord],
    prefs_block: &str,
    now_ts: i64,
) -> Result<ProjectDigestLlmOutput> {
    let schema = json!({
        "type": "object",
        "additionalProperties": false,
        "required": ["workstreams", "secretary_question"],
        "properties": {
            "workstreams": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": false,
                    "required": ["topic", "status", "done_summary", "active_summary", "thread_ids"],
                    "properties": {
                        "topic": {"type": "string"},
                        "status": {
                            "type": "string",
                            "enum": ["blocked", "awaiting_user", "in_progress", "done"]
                        },
                        "done_summary": {"type": "string"},
                        "active_summary": {"type": "string"},
                        "thread_ids": {
                            "type": "array",
                            "items": {"type": "string"}
                        }
                    }
                }
            },
            "secretary_question": {
                "type": "object",
                "additionalProperties": false,
                "required": ["ask", "kind", "question", "context", "current_guess", "options"],
                "properties": {
                    "ask": {"type": "boolean"},
                    "kind": {"type": "string", "enum": ["classification", "phrasing"]},
                    "question": {"type": "string"},
                    "context": {"type": "string"},
                    "current_guess": {"type": "string"},
                    "options": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": false,
                            "required": ["label", "pref_rule"],
                            "properties": {
                                "label": {"type": "string"},
                                "pref_rule": {"type": "string"}
                            }
                        }
                    }
                }
            }
        }
    });

    // 超过 12 条时优先截留阻塞/活跃/较近会话，随后按不可变 `(状态粗档, thread_id)` 固定输入顺序，
    // 避免秒级 last_activity_at 波动让 LLM 每次换序重排 workstreams
    let mut ordered: Vec<&SessionRecord> = sessions.to_vec();
    if ordered.len() > 12 {
        ordered.sort_by(|a, b| {
            let rank = |s: &SessionRecord| -> u8 {
                if s.is_waiting_human() || !s.anomalies.is_empty() {
                    0
                } else if router_core::rules::is_session_awaiting_user(s) || s.is_running() {
                    1
                } else {
                    2
                }
            };
            rank(a)
                .cmp(&rank(b))
                .then_with(|| b.last_activity_at.cmp(&a.last_activity_at))
                .then_with(|| a.thread_id.cmp(&b.thread_id))
        });
        ordered.truncate(12);
    }
    // 喂给 LLM 的会话列表严格按不可变 thread_id 升序排列，
    // 避免单轮运行态切换改变输入顺序进而诱发模型重写或打乱并行事项归组
    ordered.sort_by(|a, b| a.thread_id.cmp(&b.thread_id));

    let valid_thread_ids: std::collections::HashSet<&str> = ordered
        .iter()
        .take(12)
        .map(|s| s.thread_id.as_str())
        .collect();
    let payload = build_project_digest_payload(host_display_name, project_name, &ordered, now_ts);

    let prompt = format!(
        "请梳理以下项目当前活跃窗口内的独立事项并输出结构化白话 JSON（合并同一事项的多会话，拆分不相关的并行事项，每条先讲清是什么事项）：\n{}",
        serde_json::to_string(&payload)?
    );
    let dev_prompt = with_secretary_prefs(PROJECT_DIGEST_DEV_PROMPT, prefs_block);
    let val = invoke_ephemeral_json(
        client,
        config,
        config.project_digest_model.as_deref(),
        &config.project_digest_effort,
        &dev_prompt,
        &prompt,
        schema,
        Duration::from_secs(90),
    )
    .await?;

    let mut workstreams = Vec::new();
    if let Some(arr) = val.get("workstreams").and_then(Value::as_array) {
        for item in arr.iter().take(4) {
            let topic = truncate_chars(
                &collapse_whitespace(item.get("topic").and_then(Value::as_str).unwrap_or("")),
                52,
            );
            if topic.is_empty() {
                continue;
            }
            let status = match item
                .get("status")
                .and_then(Value::as_str)
                .map(str::trim)
                .unwrap_or("in_progress")
            {
                "blocked" => "blocked",
                "awaiting_user" => "awaiting_user",
                "done" => "done",
                _ => "in_progress",
            }
            .to_string();
            let done_summary = truncate_chars(
                &collapse_whitespace(
                    item.get("done_summary")
                        .and_then(Value::as_str)
                        .unwrap_or(""),
                ),
                120,
            );
            let active_summary = truncate_chars(
                &collapse_whitespace(
                    item.get("active_summary")
                        .and_then(Value::as_str)
                        .unwrap_or(""),
                ),
                130,
            );
            let mut source_thread_ids = Vec::new();
            if let Some(tids) = item.get("thread_ids").and_then(Value::as_array) {
                for tid_val in tids {
                    if let Some(tid) = tid_val.as_str().map(str::trim) {
                        if valid_thread_ids.contains(tid)
                            && !source_thread_ids.iter().any(|existing| existing == tid)
                        {
                            source_thread_ids.push(tid.to_string());
                        }
                    }
                }
            }
            workstreams.push(ProjectWorkstreamSummary {
                topic,
                status,
                done_summary,
                active_summary,
                source_thread_ids,
            });
        }
    }

    if workstreams.is_empty() {
        let cloned: Vec<SessionRecord> = ordered.iter().map(|s| (*s).clone()).collect();
        workstreams = build_fallback_workstreams(&cloned);
    }
    sort_workstreams_stably(&mut workstreams);

    let progress_summary = format_workstreams_plain_text(&workstreams);

    let secretary_question = val
        .get("secretary_question")
        .filter(|sq| sq.get("ask").and_then(Value::as_bool) == Some(true))
        .and_then(|sq| {
            let question = truncate_chars(
                &collapse_whitespace(sq.get("question").and_then(Value::as_str).unwrap_or("")),
                80,
            );
            if question.is_empty() {
                return None;
            }
            let kind = match sq.get("kind").and_then(Value::as_str) {
                Some("classification") => "classification",
                _ => "phrasing",
            }
            .to_string();
            let context = truncate_chars(
                &collapse_whitespace(sq.get("context").and_then(Value::as_str).unwrap_or("")),
                120,
            );
            let current_guess = truncate_chars(
                &collapse_whitespace(
                    sq.get("current_guess")
                        .and_then(Value::as_str)
                        .unwrap_or(""),
                ),
                80,
            );
            let mut options = Vec::new();
            if let Some(arr) = sq.get("options").and_then(Value::as_array) {
                for opt in arr.iter().take(3) {
                    let label = truncate_chars(
                        &collapse_whitespace(opt.get("label").and_then(Value::as_str).unwrap_or("")),
                        20,
                    );
                    let rule = truncate_chars(
                        &collapse_whitespace(
                            opt.get("pref_rule").and_then(Value::as_str).unwrap_or(""),
                        ),
                        100,
                    );
                    if !label.is_empty() {
                        options.push((label, rule));
                    }
                }
            }
            Some(DigestSecretaryQuestionProposal {
                kind,
                question,
                context,
                current_guess,
                options,
            })
        });

    Ok(ProjectDigestLlmOutput {
        progress_summary,
        workstreams,
        key_todos: Vec::new(),
        secretary_question,
    })
}

/// 将时间戳转为简短中文活跃时间，帮助汇总模型分辨正在推进与数天前已结束的事项。
fn format_age_zh(ts: i64, now_ts: i64) -> String {
    if ts <= 0 {
        return "未知".to_string();
    }
    let diff = (now_ts - ts).max(0);
    if diff < 60 {
        "刚刚".to_string()
    } else if diff < 3600 {
        format!("{} 分钟前", diff / 60)
    } else if diff < 86400 {
        format!("{} 小时前", diff / 3600)
    } else {
        format!("{} 天前", diff / 86400)
    }
}

/// 高优主题二阶段语义精判（单批最多 15 条候选会话，主模型 `effort=low`）。
pub async fn judge_priority_matches(
    client: &RpcClient,
    config: &RouterConfig,
    focus: &PriorityFocus,
    candidates: &[&SessionRecord],
    prefs_block: &str,
) -> Result<Vec<PriorityJudgeVerdict>> {
    let mut all_verdicts = Vec::new();
    let dev_prompt = with_secretary_prefs(PRIORITY_JUDGE_DEV_PROMPT, prefs_block);
    let schema = json!({
        "type": "object",
        "additionalProperties": false,
        "required": ["verdicts"],
        "properties": {
            "verdicts": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": false,
                    "required": ["thread_id", "verdict", "confidence", "reason"],
                    "properties": {
                        "thread_id": {"type": "string"},
                        "verdict": {"type": "boolean"},
                        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
                        "reason": {"type": "string"}
                    }
                }
            }
        }
    });

    for chunk in candidates.chunks(15) {
        let payload = json!({
            "priority_focus": {
                "name": focus.name,
                "description": focus.description,
                "projects": focus.projects,
                "keywords": focus.keywords,
            },
            "candidates": chunk.iter().map(|s| json!({
                "thread_id": s.thread_id,
                "host": s.host_display_name,
                "project": s.project_name,
                "title": s.display_title,
                "mission": s.summary.mission,
                "progress": if s.summary.progress_short.is_empty() { &s.preview } else { &s.summary.progress_short },
            })).collect::<Vec<_>>(),
        });
        let prompt = format!(
            "请判断下列候选会话是否属于该高优主题，返回 JSON：\n{}",
            serde_json::to_string(&payload)?
        );
        match invoke_ephemeral_json(
            client,
            config,
            config.priority_match_model.as_deref(),
            &config.priority_match_effort,
            &dev_prompt,
            &prompt,
            schema.clone(),
            Duration::from_secs(75),
        )
        .await
        {
            Ok(val) => {
                if let Some(arr) = val.get("verdicts").and_then(Value::as_array) {
                    for item in arr {
                        if let Some(tid) = item.get("thread_id").and_then(Value::as_str) {
                            all_verdicts.push(PriorityJudgeVerdict {
                                thread_id: tid.to_string(),
                                verdict: item
                                    .get("verdict")
                                    .and_then(Value::as_bool)
                                    .unwrap_or(false),
                                confidence: item
                                    .get("confidence")
                                    .and_then(Value::as_str)
                                    .unwrap_or("medium")
                                    .to_string(),
                                reason: truncate_chars(
                                    item.get("reason").and_then(Value::as_str).unwrap_or(""),
                                    80,
                                ),
                            });
                        }
                    }
                }
            }
            Err(err) => {
                warn!(target: "router_llm", "高优语义精判批次失败: {err}");
            }
        }
    }
    Ok(all_verdicts)
}

/// 高优主题低频深度 TODO 扫描（主模型 `effort=medium`，严格区分热会话 30m 保护窗）。
pub async fn scan_priority_todos(
    client: &RpcClient,
    config: &RouterConfig,
    focus: &PriorityFocus,
    settled_sessions: &[&SessionRecord],
    hot_sessions: &[&SessionRecord],
    open_todos: &[&PriorityTodo],
    prefs_block: &str,
) -> Result<PriorityTodoScanOutput> {
    let schema = json!({
        "type": "object",
        "additionalProperties": false,
        "required": ["resolved_todo_ids", "new_todos"],
        "properties": {
            "resolved_todo_ids": {
                "type": "array",
                "items": {"type": "string"}
            },
            "new_todos": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": false,
                    "required": ["source_thread_id", "title", "action_prompt", "evidence"],
                    "properties": {
                        "source_thread_id": {"type": "string"},
                        "title": {"type": "string"},
                        "action_prompt": {"type": "string"},
                        "evidence": {"type": "string"}
                    }
                }
            }
        }
    });

    let map_sess = |s: &&SessionRecord| {
        json!({
            "thread_id": s.thread_id,
            "host": s.host_display_name,
            "project": s.project_name,
            "title": s.display_title,
            "status": s.status,
            "mission": s.summary.mission,
            "progress_detail": if s.summary.progress_detail.is_empty() { &s.summary.progress_short } else { &s.summary.progress_detail },
            "blocker": s.summary.blocker_or_risk,
            "next_step": s.summary.next_step,
        })
    };

    let payload = json!({
        "focus": {
            "name": focus.name,
            "description": focus.description,
        },
        "settled_sessions": settled_sessions.iter().take(15).map(map_sess).collect::<Vec<_>>(),
        "hot_sessions": hot_sessions.iter().take(8).map(map_sess).collect::<Vec<_>>(),
        "open_todos": open_todos.iter().map(|t| json!({
            "todo_id": t.todo_id,
            "title": t.title,
            "source_thread_id": t.source_thread_id,
            "evidence": t.evidence,
        })).collect::<Vec<_>>(),
    });

    let prompt = format!(
        "请分析以下高优主题的会话进展，输出已销项的 resolved_todo_ids 以及从 settled_sessions 新发现的 new_todos：\n{}",
        serde_json::to_string(&payload)?
    );
    let dev_prompt = with_secretary_prefs(PRIORITY_TODO_SCAN_DEV_PROMPT, prefs_block);
    let val = invoke_ephemeral_json(
        client,
        config,
        config.priority_todo_scan_model.as_deref(),
        &config.priority_todo_scan_effort,
        &dev_prompt,
        &prompt,
        schema,
        Duration::from_secs(90),
    )
    .await?;

    let mut out = PriorityTodoScanOutput::default();
    if let Some(arr) = val.get("resolved_todo_ids").and_then(Value::as_array) {
        for id in arr {
            if let Some(s) = id.as_str() {
                out.resolved_todo_ids.push(s.to_string());
            }
        }
    }
    if let Some(arr) = val.get("new_todos").and_then(Value::as_array) {
        for item in arr.iter().take(4) {
            let tid = item
                .get("source_thread_id")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim();
            let title = truncate_chars(
                &collapse_whitespace(item.get("title").and_then(Value::as_str).unwrap_or("")),
                72,
            );
            if tid.is_empty() || title.is_empty() {
                continue;
            }
            out.new_todos.push(ScannedTodoProposal {
                source_thread_id: tid.to_string(),
                title,
                action_prompt: item
                    .get("action_prompt")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim()
                    .to_string(),
                evidence: truncate_chars(
                    item.get("evidence").and_then(Value::as_str).unwrap_or(""),
                    160,
                ),
            });
        }
    }
    Ok(out)
}

const PROJECT_CLASSIFY_DEV_PROMPT: &str = r#"你是 Codex Router 的会话语义归类器。你的职责是将没有显式代码仓库归属的会话（如 ~/Documents/Codex/... 或裸家目录会话），根据实际做的事情归入最合适的项目或专题，彻底消除无意义的「临时会话」桶。

请严格遵守以下优先级与规则，仅输出合法 JSON：
1. 优先归入已有正式项目或已有专题（target_type = "existing_project"）：
   - 如果会话实际服务于 catalog 中某个已有正式项目或已有专题（即使该会话跑在另一台宿主上，例如在 devbox 上帮某项目改告警/查日志，或在 local 上讨论 devbox 某系统），请直接选用 catalog 中完全一致的 project_name 与 project_host_id；
   - 仅当内容明显与该已有项目相关时才合并，禁止勉强乱挂。
2. 其次为持续推进或本批次多项相关的主题建简洁专题（target_type = "topic"）：
   - 如果本批次内有 2 条及以上会话属于同一个持续演进的系统/方向（哪怕分布在不同宿主，例如 local 的 Codex Router 客户端开发与 devbox 的 personal agent / codex-router-session 排查），或者单条会话本身属于长期持续演进的独立系统/专题，请给出一个简短稳定、不超过 16 个字符的专题名（如 "Codex Router"、"告警规则治理"），并保证本批次内同类会话使用完全相同的 project_name；
   - 专题名禁止使用泛词（「临时会话」「其他」「其他事项」「杂项」「未分类」「默认」「General」「Misc」）。
3. 一次性独立杂项落入兜底组（target_type = "other"）：
   - 一次性的本机卸载清理、临时问答、查网址、单次小工具验证等不适合单独占一张项目卡片的零散任务，请输出 target_type = "other"（project_name 留空或写 "其他事项"）。
4. confidence（high / medium / low）、alternative_project、uncertainty_note：绝大多数清晰归类请填 high 或 medium 且后两项留空 ""；仅当该会话在两个候选项目/专题之间明显难分伯仲时才设 low，并给出第二候选项目名和一句简短说明。
5. 每条输入 session_key 都必须输出一条且仅一条归类结果，禁止遗漏或虚构 session_key。"#;

/// 判断模型输出的专题名是否为空或泛化占位词（命中时统一回退到「其他事项」）。
fn is_generic_fallback_project_name(name: &str) -> bool {
    let clean = name.trim();
    if clean.is_empty() {
        return true;
    }
    let lower = clean.to_ascii_lowercase();
    matches!(
        lower.as_str(),
        "其他事项"
            | "其他"
            | "临时会话"
            | "杂项"
            | "未分类"
            | "默认"
            | "日常"
            | "general"
            | "other"
            | "others"
            | "misc"
            | "temp"
            | "temporary"
            | "unattached"
            | "unknown"
    )
}

/// 在已有正式项目与专题目录中解析模型输出的归属目标（精确 `(host_id, name)` 优先，其次按名称大小写不敏感匹配）。
fn find_catalog_entry<'a>(
    raw_name: &str,
    raw_host_id: Option<&str>,
    session_host_id: &str,
    catalog: &'a [ProjectCatalogEntry],
) -> Option<&'a ProjectCatalogEntry> {
    let clean_name = raw_name.trim();
    if clean_name.is_empty() {
        return None;
    }
    let clean_host = raw_host_id.map(str::trim).filter(|s| !s.is_empty());

    if let Some(hid) = clean_host {
        if let Some(exact) = catalog
            .iter()
            .find(|e| e.host_id == hid && e.project_name.eq_ignore_ascii_case(clean_name))
        {
            return Some(exact);
        }
    }

    let mut name_matches: Vec<&ProjectCatalogEntry> = catalog
        .iter()
        .filter(|e| e.project_name.eq_ignore_ascii_case(clean_name))
        .collect();
    if name_matches.is_empty() {
        return None;
    }
    // 同名项目跨宿主存在时，优先同宿主，其次正式 Desktop 项目，再按字母序稳定收敛
    name_matches.sort_by(|a, b| {
        let a_same = a.host_id == session_host_id;
        let b_same = b.host_id == session_host_id;
        let a_desktop = a.source == "desktop";
        let b_desktop = b.source == "desktop";
        b_same
            .cmp(&a_same)
            .then_with(|| b_desktop.cmp(&a_desktop))
            .then_with(|| a.host_id.cmp(&b.host_id))
    });
    name_matches.into_iter().next()
}

/// 将模型输出的单条语义归类结果与真实项目目录对账并规范化，输出最终 `(project_name, project_host_id)`。
///
/// 设计意图：
/// - 命中已有目录项时严格复用其规范名称与 `host_id`（若与会话真实宿主相同则 `project_host_id = None`）；
/// - `"existing_project"` 幻觉出目录外名称时回退到「其他事项」，避免生成虚假项目卡片；
/// - `"topic"` 若与目录里已有项目/专题同名则自动合并，泛词或空串统一落底到 `("其他事项", Some("multi"))`。
pub fn resolve_classified_assignment(
    session_host_id: &str,
    target_type: &str,
    raw_project_name: &str,
    raw_project_host_id: Option<&str>,
    catalog: &[ProjectCatalogEntry],
) -> (String, Option<String>) {
    let fallback = (
        OTHER_TASKS_PROJECT_NAME.to_string(),
        Some(CROSS_HOST_GROUP_ID.to_string()),
    );
    let kind = target_type.trim().to_ascii_lowercase();
    match kind.as_str() {
        "other" | "misc" | "fallback" => fallback,
        "existing_project" | "existing" | "project" => {
            if let Some(entry) =
                find_catalog_entry(raw_project_name, raw_project_host_id, session_host_id, catalog)
            {
                let proj_host = if entry.host_id == session_host_id {
                    None
                } else {
                    Some(entry.host_id.clone())
                };
                (entry.project_name.clone(), proj_host)
            } else {
                fallback
            }
        }
        "topic" | "new_topic" => {
            let clean = truncate_chars(&collapse_whitespace(raw_project_name), 24);
            if is_generic_fallback_project_name(&clean) {
                return fallback;
            }
            if let Some(entry) =
                find_catalog_entry(&clean, raw_project_host_id, session_host_id, catalog)
            {
                let proj_host = if entry.host_id == session_host_id {
                    None
                } else {
                    Some(entry.host_id.clone())
                };
                (entry.project_name.clone(), proj_host)
            } else {
                (clean, Some(CROSS_HOST_GROUP_ID.to_string()))
            }
        }
        _ => fallback,
    }
}

/// 单次批量语义归类最多 15 条未归属会话，优先归入已有正式项目或稳定跨宿主专题，一次性杂项落入「其他事项」。
///
/// 同批次送入模型的关键收益：分布在 `local` 和 `devbox` 的同事项会话（如 `superagent` 与 `personal agent`）
/// 能在同一次推理中对齐为完全一致的专题名（如 `Codex Router`）。
pub async fn classify_unattached_sessions(
    client: &RpcClient,
    config: &RouterConfig,
    sessions: &[SessionRecord],
    catalog: &[ProjectCatalogEntry],
    prefs_block: &str,
) -> Result<Vec<SessionProjectAssignment>> {
    if sessions.is_empty() {
        return Ok(Vec::new());
    }

    let schema = json!({
        "type": "object",
        "additionalProperties": false,
        "properties": {
            "assignments": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": false,
                    "properties": {
                        "session_key": { "type": "string" },
                        "target_type": { "type": "string", "enum": ["existing_project", "topic", "other"] },
                        "project_name": { "type": "string" },
                        "project_host_id": { "type": "string" },
                        "confidence": { "type": "string", "enum": ["high", "medium", "low"] },
                        "alternative_project": { "type": "string" },
                        "uncertainty_note": { "type": "string" }
                    },
                    "required": [
                        "session_key", "target_type", "project_name", "project_host_id",
                        "confidence", "alternative_project", "uncertainty_note"
                    ]
                }
            }
        },
        "required": ["assignments"]
    });

    let batch: Vec<&SessionRecord> = sessions.iter().take(15).collect();
    let payload = json!({
        "catalog": catalog.iter().map(|c| {
            let mut obj = serde_json::Map::new();
            obj.insert("project_name".to_string(), json!(c.project_name));
            obj.insert("project_host_id".to_string(), json!(c.host_id));
            obj.insert("host_display".to_string(), json!(c.host_display));
            obj.insert("source".to_string(), json!(c.source));
            obj.insert("sample_titles".to_string(), json!(c.sample_titles));
            if let Some(summary) = c
                .digest_summary
                .as_deref()
                .map(str::trim)
                .filter(|s| !s.is_empty())
            {
                obj.insert("digest_summary".to_string(), json!(summary));
            }
            Value::Object(obj)
        }).collect::<Vec<_>>(),
        "sessions": batch.iter().map(|s| {
            let opening = truncate_chars(&collapse_whitespace(&s.opening_user_prompt), 200);
            let preview = truncate_chars(&collapse_whitespace(&s.preview), 180);
            json!({
                "session_key": format!("{}::{}", s.host_id, s.thread_id),
                "host": s.host_display_name,
                "title": s.display_title,
                "mission": s.summary.mission,
                "progress_short": s.summary.progress_short,
                "preview": preview,
                "opening_prompt": if opening == preview { String::new() } else { opening },
                "cwd": s.cwd.as_deref().unwrap_or(""),
            })
        }).collect::<Vec<_>>(),
    });

    let prompt = format!(
        "请将以下未归属会话按实际做的事项批量归类，优先复用 catalog 中的已有项目或专题，输出 JSON：\n{}",
        serde_json::to_string(&payload)?
    );
    let dev_prompt = with_secretary_prefs(PROJECT_CLASSIFY_DEV_PROMPT, prefs_block);
    let val = invoke_ephemeral_json(
        client,
        config,
        config.priority_match_model.as_deref(),
        &config.priority_match_effort,
        &dev_prompt,
        &prompt,
        schema,
        Duration::from_secs(60),
    )
    .await?;

    let mut parsed_by_key: std::collections::HashMap<
        String,
        (&str, &str, Option<&str>, String, String, String),
    > =
        std::collections::HashMap::new();
    if let Some(arr) = val.get("assignments").and_then(Value::as_array) {
        for item in arr {
            let skey = item
                .get("session_key")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim();
            if skey.is_empty() {
                continue;
            }
            let ttype = item
                .get("target_type")
                .and_then(Value::as_str)
                .unwrap_or("other");
            let pname = item
                .get("project_name")
                .and_then(Value::as_str)
                .unwrap_or("");
            let phost = item
                .get("project_host_id")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty());
            let confidence = match item.get("confidence").and_then(Value::as_str).map(str::trim) {
                Some("low") => "low",
                Some("medium") => "medium",
                _ => "high",
            }
            .to_string();
            let alt = truncate_chars(
                &collapse_whitespace(
                    item.get("alternative_project")
                        .and_then(Value::as_str)
                        .unwrap_or(""),
                ),
                32,
            );
            let note = truncate_chars(
                &collapse_whitespace(
                    item.get("uncertainty_note")
                        .and_then(Value::as_str)
                        .unwrap_or(""),
                ),
                90,
            );
            parsed_by_key.insert(skey.to_string(), (ttype, pname, phost, confidence, alt, note));
        }
    }

    let mut out = Vec::with_capacity(batch.len());
    for sess in batch {
        let skey = format!("{}::{}", sess.host_id, sess.thread_id);
        let (project_name, project_host_id, confidence, alternative_project, uncertainty_note) =
            match parsed_by_key.get(&skey) {
                Some((ttype, pname, phost, conf, alt, note)) => {
                    let (pn, ph) = resolve_classified_assignment(
                        &sess.host_id,
                        ttype,
                        pname,
                        *phost,
                        catalog,
                    );
                    (pn, ph, conf.clone(), alt.clone(), note.clone())
                }
                None => (
                    OTHER_TASKS_PROJECT_NAME.to_string(),
                    Some(CROSS_HOST_GROUP_ID.to_string()),
                    "high".to_string(),
                    String::new(),
                    String::new(),
                ),
            };
        out.push(SessionProjectAssignment {
            host_id: sess.host_id.clone(),
            thread_id: sess.thread_id.clone(),
            project_name,
            project_host_id,
            confidence,
            alternative_project,
            uncertainty_note,
        });
    }
    Ok(out)
}

/// 容错提取 LLM 回复中的 JSON 对象（自动剥离 Markdown ```json 围栏或前后缀说明）。
pub fn extract_json_value(raw: &str) -> Result<Value> {
    let trimmed = raw.trim();
    if let Ok(val) = serde_json::from_str::<Value>(trimmed) {
        return Ok(val);
    }
    if let (Some(start), Some(end)) = (trimmed.find('{'), trimmed.rfind('}')) {
        if end > start {
            let slice = &trimmed[start..=end];
            if let Ok(val) = serde_json::from_str::<Value>(slice) {
                return Ok(val);
            }
        }
    }
    bail!("无法从模型回复中解析有效 JSON")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_extract_json_value_with_markdown_fence() {
        let raw = "结果如下：\n```json\n{\"progress_summary\": \"完成核心联调\", \"key_todos\": []}\n```";
        let val = extract_json_value(raw).unwrap();
        assert_eq!(val["progress_summary"], "完成核心联调");
    }

    #[test]
    fn test_resolve_classified_assignment_matches_catalog_and_guards_fallbacks() {
        let catalog = vec![
            ProjectCatalogEntry {
                host_id: "remote-ssh-discovered:devbox".to_string(),
                host_display: "devbox".to_string(),
                project_name: "volc-tsa".to_string(),
                source: "desktop".to_string(),
                sample_titles: vec!["内网同步方案".to_string()],
                digest_summary: Some("负责 volc-tsa 智能告警与内网数据同步".to_string()),
            },
            ProjectCatalogEntry {
                host_id: CROSS_HOST_GROUP_ID.to_string(),
                host_display: "local · devbox".to_string(),
                project_name: "Codex Router".to_string(),
                source: "auto_topic".to_string(),
                sample_titles: vec!["superagent".to_string()],
                digest_summary: None,
            },
        ];

        // 1. 同宿主归入已有 Desktop 项目：project_host_id 归一化为 None
        assert_eq!(
            resolve_classified_assignment(
                "remote-ssh-discovered:devbox",
                "existing_project",
                "volc-tsa",
                Some("remote-ssh-discovered:devbox"),
                &catalog,
            ),
            ("volc-tsa".to_string(), None)
        );

        // 2. 跨宿主（local 会话）归入 devbox Desktop 项目：project_host_id 指向 devbox
        assert_eq!(
            resolve_classified_assignment(
                "local",
                "existing_project",
                "VOLC-TSA",
                None,
                &catalog,
            ),
            (
                "volc-tsa".to_string(),
                Some("remote-ssh-discovered:devbox".to_string())
            )
        );

        // 3. 新建合理专题：落入跨宿主 "multi"
        assert_eq!(
            resolve_classified_assignment("local", "topic", "告警规则治理", None, &catalog),
            (
                "告警规则治理".to_string(),
                Some(CROSS_HOST_GROUP_ID.to_string())
            )
        );

        // 4. 泛词或幻觉已有项目：统一安全回退到「其他事项」
        assert_eq!(
            resolve_classified_assignment("local", "topic", "临时会话", None, &catalog),
            (
                OTHER_TASKS_PROJECT_NAME.to_string(),
                Some(CROSS_HOST_GROUP_ID.to_string())
            )
        );
        assert_eq!(
            resolve_classified_assignment(
                "local",
                "existing_project",
                "NonExistentRepo",
                None,
                &catalog,
            ),
            (
                OTHER_TASKS_PROJECT_NAME.to_string(),
                Some(CROSS_HOST_GROUP_ID.to_string())
            )
        );
        assert_eq!(
            resolve_classified_assignment("devbox", "other", "", None, &catalog),
            (
                OTHER_TASKS_PROJECT_NAME.to_string(),
                Some(CROSS_HOST_GROUP_ID.to_string())
            )
        );
    }

    /// 验证后台 ephemeral 线程工作目录与 SuperAgent 工作区严格隔离，不会误加载项目级 MCP 配置。
    #[test]
    fn test_ephemeral_work_dir_is_isolated_from_superagent_router_cwd() {
        let cfg = RouterConfig::default();
        let dir = resolve_ephemeral_work_dir(&cfg);
        assert!(dir.is_dir());
        assert!(!dir.starts_with(&cfg.router_cwd));
        assert!(!dir.join(".codex").join("config.toml").exists());
    }

    /// 验证单会话摘要与项目汇总提示词均明确要求「内容优先于可能过期的旧标题」。
    #[test]
    fn test_prompts_prioritize_latest_content_over_stale_titles() {
        assert!(!LIVING_SUMMARY_DEV_PROMPT.contains("跨回合保持稳定"));
        assert!(LIVING_SUMMARY_DEV_PROMPT.contains("existing_title_may_be_stale"));
        assert!(PROJECT_DIGEST_DEV_PROMPT.contains("严禁只根据 `title`"));
        assert!(PROJECT_DIGEST_DEV_PROMPT.contains("title_source"));
    }

    /// 验证术语词表合并会淘汰新摘要中不再出现的早期过时术语，并限制总条目数防止词表膨胀。
    #[test]
    fn test_merge_living_summary_glossary_prunes_obsolete_entries() {
        let mut prev = BTreeMap::new();
        prev.insert(
            "faultscout-maas rev 5".to_string(),
            "早期 Procedure Memory 质量评估使用的数据版本".to_string(),
        );
        prev.insert(
            "ContextProjectionPolicy".to_string(),
            "控制诊断上下文投影过滤规则的核心策略".to_string(),
        );

        let fresh = vec![json!({
            "term": "exclude_builtin_memory",
            "meaning": "关闭内置 Memory 时过滤历史记忆注入的参数"
        })];
        let merged = merge_living_summary_glossary(
            &prev,
            Some(&fresh),
            &[
                "修复关闭内置 Memory 后的上下文残留",
                "已通过 ContextProjectionPolicy 补齐关闭内置 Memory 后的上下文投影过滤。",
            ],
        );

        assert!(merged.contains_key("exclude_builtin_memory"));
        assert!(merged.contains_key("ContextProjectionPolicy"));
        assert!(!merged.contains_key("faultscout-maas rev 5"));
        assert_eq!(merged.len(), 2);
    }

    /// 验证单会话摘要解析拦截 `completed` + 未解决核心缺陷的自相矛盾，同时放行 `waiting_external`。
    #[test]
    fn test_parse_living_summary_output_reconciles_completed_with_unresolved_blocker() {
        let mut sess = make_test_session("devbox", "tid-nll", "time_series");
        sess.display_title = "ΔNLL 评测分析".to_string();
        let raw = json!({
            "recommended_title": "排查 ΔNLL 评测协议 σ 估计偏差",
            "mission": "确认 ΔNLL 指标波动根因并修复评测协议",
            "progress_short": "已定位 σ 估计存在不对称漏洞",
            "progress_detail": "回复回答了用户关于 ΔNLL 评测差异的追问，定位到基线与新模型 σ 估计方式不对称。",
            "blocker_or_risk": "ΔNLL 评测协议 σ 估计不对称问题尚未修复",
            "next_step": "无",
            "followup_status": "completed",
            "followup_confidence": "high",
            "followup_question": "",
            "glossary_entries": []
        });
        let parsed = parse_living_summary_output(&sess, &raw, 2000);
        assert_eq!(
            parsed.summary.followup_status.as_deref(),
            Some("awaiting_user"),
            "存在未解决核心缺陷时不得误判为 completed"
        );
        assert!(parsed.summary.next_step.contains("ΔNLL"));

        let raw_ext = json!({
            "recommended_title": "推进 ByteBrain 平台发布",
            "mission": "等待发布窗口解禁后合入 MR",
            "progress_short": "MR 已准备就绪，等待外部窗口",
            "progress_detail": "等待上游环境恢复写权限。",
            "blocker_or_risk": "外部环境暂时只读",
            "next_step": "无",
            "followup_status": "waiting_external",
            "followup_confidence": "high",
            "followup_question": "",
            "glossary_entries": []
        });
        let parsed_ext = parse_living_summary_output(&sess, &raw_ext, 2000);
        assert_eq!(
            parsed_ext.summary.followup_status.as_deref(),
            Some("waiting_external"),
            "waiting_external 不得被一致性兜底误改"
        );
    }

    /// 验证跨会话进度统筹解析严格过滤已暂缓/运行中目标、幻觉 ID，并生成稳定去重键。
    #[test]
    fn test_parse_progress_coordination_output_validates_targets_and_dedup() {
        let now_ts = 1_798_600_000;
        let mut s1 = make_test_session("remote-ssh-discovered:devbox", "tid-001", "ByteBrain");
        s1.summary.followup_status = Some("awaiting_user".to_string());
        let mut s2 = make_test_session("remote-ssh-discovered:devbox", "tid-002", "ByteBrain");
        s2.summary.followup_status = Some("waiting_external".to_string());
        let mut s3_running = make_test_session("remote-ssh-discovered:devbox", "tid-003", "ByteBrain");
        s3_running.status = "active".to_string();
        let mut s4_done = make_test_session("remote-ssh-discovered:devbox", "tid-004", "ByteBrain");
        s4_done.summary.followup_status = Some("completed".to_string());

        let all = vec![s1, s2, s3_running, s4_done];
        let raw = json!({
            "pacing_summary": "优先推进未受外部窗口影响的本地开发，ByteBrain 两条等待外部窗口的会话建议统一暂缓。",
            "batch_defer_suggestions": [{
                "title": "ByteBrain 2 条会话同受上游窗口阻塞",
                "rationale": "共同等待上游权限恢复后再合入验证",
                "suggested_resume_at_iso": "2027-01-04 09:00",
                "suggested_condition_note": "上游写权限恢复后继续",
                "targets": [
                    {"host_id": "remote-ssh-discovered:devbox", "thread_id": "tid-002", "reason_snippet": "受限于同一上游窗口"},
                    {"host_id": "remote-ssh-discovered:devbox", "thread_id": "tid-001", "reason_snippet": "同样等待写权限"},
                    {"host_id": "remote-ssh-discovered:devbox", "thread_id": "tid-003", "reason_snippet": "运行中应被过滤"},
                    {"host_id": "remote-ssh-discovered:devbox", "thread_id": "tid-ghost", "reason_snippet": "幻觉 ID 应被过滤"}
                ]
            }],
            "cross_session_complete_suggestions": [{
                "title": "tid-001 的修复已在 tid-004 落地",
                "rationale": "tid-004 已合入相同修复并通过验证",
                "targets": [{
                    "host_id": "remote-ssh-discovered:devbox",
                    "thread_id": "tid-001",
                    "evidence_thread_id": "tid-004",
                    "reason_snippet": "已由 tid-004 覆盖并验证"
                }]
            }]
        });
        let out = parse_progress_coordination_output(&raw, &all, now_ts);
        assert!(out.pacing_summary.contains("优先推进"));
        assert_eq!(out.suggestions.len(), 2);
        assert_eq!(out.suggestions[0].kind, ProgressSuggestionKind::BatchDefer);
        assert_eq!(out.suggestions[0].items.len(), 2);
        assert!(out.suggestions[0].suggested_resume_at.is_some());
        assert_eq!(
            out.suggestions[0].dedup_key,
            "batch_defer:remote-ssh-discovered:devbox:tid-001,remote-ssh-discovered:devbox:tid-002"
        );
        assert_eq!(
            out.suggestions[1].kind,
            ProgressSuggestionKind::CrossSessionComplete
        );
        assert_eq!(
            out.suggestions[1].items[0].evidence_thread_id.as_deref(),
            Some("tid-004")
        );
    }

    fn make_test_session(host_id: &str, thread_id: &str, project_name: &str) -> SessionRecord {
        SessionRecord {
            host_id: host_id.to_string(),
            host_display_name: if host_id == "local" {
                "local".to_string()
            } else {
                "devbox".to_string()
            },
            thread_id: thread_id.to_string(),
            parent_thread_id: None,
            project_name: project_name.to_string(),
            project_source: "desktop".to_string(),
            project_host_id: None,
            project_classify_fp: String::new(),
            name: None,
            display_title: thread_id.to_string(),
            title_source: "router_auto".to_string(),
            preview: String::new(),
            cwd: Some("/tmp/repo".to_string()),
            git_branch: None,
            rollout_path: None,
            source_kind: "vscode".to_string(),
            is_automation: false,
            status: "idle".to_string(),
            active_flags: vec![],
            active_turn_id: None,
            latest_turn_id: Some("turn-1".to_string()),
            latest_turn_status: Some("completed".to_string()),
            latest_turn_error: None,
            has_unread: false,
            last_activity_at: 1_798_590_000,
            waiting_since_at: None,
            consecutive_fails: 0,
            last_seen_item_id: None,
            in_progress_detail: None,
            opening_user_prompt: String::new(),
            recent_agent_msgs: vec![],
            recent_commands: vec![],
            recent_files: vec![],
            anomalies: vec![],
            bootstrap_done: true,
            summary: LivingSummary::default(),
            followup: router_core::models::FollowupState::default(),
            defer: router_core::models::SessionDeferState::default(),
            muted_until: None,
            updated_at: 1_798_590_000,
            subagents: vec![],
            priority_badges: vec![],
            folded_automation_count: 0,
        }
    }
}
