//! 本地 stdio MCP 服务端（`codex-router-cli mcp`）。
//!
//! 职责：
//! - 作为 Codex Desktop 置顶 `SuperAgent` 线程的项目级 MCP Server 运行，通过换行分隔 JSON-RPC 2.0 协议与宿主通信；
//! - 暴露 4 个面向模型的观测与治理工具（`sessions_list`、`session_detail`、`priorities_control`、`alerts_control`）
//!   与 4 个仅限交互卡片 iframe 调用的直连回调工具（`card_act_todo`、`card_act_focus`、`card_act_alert`、`card_open_app`）；
//! - 主动派发、新建、分叉与定时任务全部交由 Codex Desktop 原生 `codex_app` 工具执行，避免与 Desktop 争夺会话锁；
//! - 提供 MCP Apps HTML 交互卡片资源（`ACTION_CARD_URI`），所有工具调用通过本地 Unix Socket
//!   IPC 直连运行中的 `Codex Router.app` Daemon，保证零额外 LLM 回合即可原地执行。

use crate::ipc::ipc_call;
use crate::mcp_cards::{ACTION_CARD_HTML, ACTION_CARD_URI, MCP_APP_MIME_TYPE};
use anyhow::Result;
use serde_json::{Value, json};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::sync::Mutex;
use tracing::{debug, warn};

/// MCP 协议默认回退版本（当客户端未传 `protocolVersion` 时使用）。
const DEFAULT_MCP_PROTOCOL_VERSION: &str = "2025-11-25";
/// 单次工具转发到本地 Daemon IPC 的超时上限（覆盖远端 SSH 异常重试/压缩续跑）。
const MCP_IPC_CALL_TIMEOUT: Duration = Duration::from_secs(75);

/// 构造挂载 MCP Apps 交互卡片的 `_meta` 声明（同时兼容标准 MCP Apps 与 `openai/outputTemplate`）。
fn card_tool_meta(resource_uri: &str) -> Value {
    json!({
        "ui": {
            "resourceUri": resource_uri,
        },
        "ui/resourceUri": resource_uri,
        "openai/outputTemplate": resource_uri,
    })
}

/// 构造仅限卡片 iframe 回调的工具 `_meta` 声明（对模型隐藏，降低工具列表噪音）。
fn app_only_tool_meta() -> Value {
    json!({
        "ui": {
            "visibility": ["app"],
        },
        "openai/widgetAccessible": true,
        "openai/visibility": "private",
    })
}

/// 构造 `tools/list` 返回的完整工具目录（4 个模型工具 + 4 个卡片直连回调工具）。
pub fn build_mcp_tools_catalog() -> Vec<Value> {
    vec![
        json!({
            "name": "sessions_list",
            "description": "获取本机与远端 SSH 宿主的当前本地时间、跨会话全局排期简报（pacing_summary）、待确认进度建议、活跃项目汇总（含 Desktop 原生 desktop_project_id）、宿主连接状态与按条件过滤后的 Codex 会话列表（含 desktop_project_id、暂缓恢复时间与条件备注）。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "host_id": {
                        "type": "string",
                        "description": "可选，按宿主筛选（支持简称如 local / devbox 或完整 host_id）"
                    },
                    "project": {
                        "type": "string",
                        "description": "可选，按项目名模糊匹配"
                    },
                    "state": {
                        "type": "string",
                        "enum": ["active", "running", "attention", "deferred", "all"],
                        "description": "可选，默认 active（排除已暂缓并遵循时间窗）；attention 仅看待处理，deferred 仅看已暂缓"
                    },
                    "window": {
                        "type": "string",
                        "enum": ["24h", "72h", "7d", "all"],
                        "description": "可选，活跃时间窗，默认 72h"
                    },
                    "query": {
                        "type": "string",
                        "description": "可选，按标题、进展摘要、阻塞原因或 thread_id 关键词检索"
                    },
                    "limit": {
                        "type": "integer",
                        "description": "可选，返回条数上限（1-200，默认 50）"
                    }
                }
            }
        }),
        json!({
            "name": "session_detail",
            "description": "查看单条 Codex 会话的完整 Living Summary、desktop_project_id、末轮用户输入与最新助手回复预览（latest_agent_reply_preview）、跟进/暂缓状态、异常告警、子代理与关联 TODO。",
            "inputSchema": {
                "type": "object",
                "required": ["thread_id"],
                "properties": {
                    "thread_id": {
                        "type": "string",
                        "description": "目标会话的完整 thread_id（或长度>=6的唯一前缀）"
                    },
                    "host_id": {
                        "type": "string",
                        "description": "可选，宿主简称（local/devbox）或完整 host_id"
                    }
                }
            }
        }),
        json!({
            "name": "priorities_control",
            "description": "查看或管理高优主题与高优待办 TODO。action=list 时返回交互式卡片，用户可在卡片内一键完成、暂缓、忽略或保持/淡出高优主题；如需派发执行 TODO，请使用 Codex Desktop 原生 codex_app 工具，完成后调用 todo_done 收口。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["list", "create_focus", "keep_high", "downgrade", "todo_done", "todo_dismiss", "todo_snooze"],
                        "description": "默认 list；其余用于新增高优主题或直接处置主题/TODO"
                    },
                    "include_downgraded": {
                        "type": "boolean",
                        "description": "action=list 时是否包含已淡出主题（默认 false）"
                    },
                    "focus_id": {
                        "type": "string",
                        "description": "keep_high / downgrade 时必填"
                    },
                    "todo_id": {
                        "type": "string",
                        "description": "todo_* 操作时必填"
                    },
                    "snooze_secs": {
                        "type": "integer",
                        "description": "todo_snooze 时的暂缓秒数（默认 86400）"
                    },
                    "name": {
                        "type": "string",
                        "description": "create_focus 时的新高优主题名称"
                    },
                    "description": {
                        "type": "string",
                        "description": "create_focus 时的主题目标说明"
                    },
                    "scope": {
                        "type": "string",
                        "enum": ["topic", "project"],
                        "description": "create_focus 时的作用域，默认 topic"
                    },
                    "projects": {
                        "type": "array",
                        "items": { "type": "string" },
                        "description": "create_focus 时关联的项目名称列表"
                    },
                    "keywords": {
                        "type": "array",
                        "items": { "type": "string" },
                        "description": "create_focus 时的语义关键词列表"
                    }
                }
            },
            "_meta": card_tool_meta(ACTION_CARD_URI)
        }),
        json!({
            "name": "alerts_control",
            "description": "查看或处置当前「待我处理」阻塞告警、待拍板会话、暂缓状态与跨会话进度建议。action=list 返回交互式操作卡片及待确认进度建议；retry / compact_retry 仅支持远端 SSH 宿主异常恢复（本机 local 会话保持纯只读，请通过 Desktop 原生 codex_app 处理）；亦支持 batch_defer / batch_mark_done / apply_suggestion / dismiss_suggestion。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "list",
                            "mute",
                            "mark_done",
                            "defer",
                            "resume",
                            "retry",
                            "compact_retry",
                            "batch_defer",
                            "batch_mark_done",
                            "apply_suggestion",
                            "dismiss_suggestion"
                        ],
                        "description": "默认 list；单会话动作需提供 thread_id（其中 retry/compact_retry 仅限远端 SSH 宿主）；batch_defer/batch_mark_done 需提供 targets 或 thread_ids；apply_suggestion/dismiss_suggestion 需提供 suggestion_id"
                    },
                    "host_id": {
                        "type": "string",
                        "description": "可选，宿主简称（local/devbox）或完整 host_id"
                    },
                    "thread_id": {
                        "type": "string",
                        "description": "单会话操作（mute/mark_done/defer/resume/retry/compact_retry）必填的目标会话 thread_id"
                    },
                    "targets": {
                        "type": "array",
                        "description": "batch_defer / batch_mark_done / apply_suggestion 可选的目标会话数组，元素可为 {host_id?, thread_id} 或 thread_id 字符串",
                        "items": {
                            "type": "object",
                            "properties": {
                                "host_id": { "type": "string" },
                                "thread_id": { "type": "string" }
                            }
                        }
                    },
                    "thread_ids": {
                        "type": "array",
                        "description": "batch_defer / batch_mark_done 的简写目标 thread_id 字符串数组",
                        "items": { "type": "string" }
                    },
                    "suggestion_id": {
                        "type": "string",
                        "description": "apply_suggestion / dismiss_suggestion 必填的进度建议 ID"
                    },
                    "duration_secs": {
                        "type": "integer",
                        "description": "action=mute 时的静音时长（秒，默认 14400）"
                    },
                    "forever": {
                        "type": "boolean",
                        "description": "action=mark_done 时是否永久静默该会话当前跟进"
                    },
                    "never_remind": {
                        "type": "boolean",
                        "description": "action=defer / batch_defer / apply_suggestion 时是否永不提醒（仍会在有新对话时自动解除暂缓）"
                    },
                    "resume_at": {
                        "type": "integer",
                        "description": "action=defer / batch_defer / apply_suggestion 时的到期恢复 Unix 秒级时间戳"
                    },
                    "resume_at_iso": {
                        "type": "string",
                        "description": "可选，到期恢复本地时间文本（如 2027-01-04 09:00 或 2027-01-04）"
                    },
                    "defer_hours": {
                        "type": "integer",
                        "description": "action=defer / batch_defer 时的相对暂缓小时数（默认 24）"
                    },
                    "condition_note": {
                        "type": "string",
                        "description": "action=defer / batch_defer / apply_suggestion 时备注之后继续推进的条件"
                    }
                }
            },
            "_meta": card_tool_meta(ACTION_CARD_URI)
        }),
        // === 以下 4 个工具仅由交互卡片 iframe 通过 MCP Apps Bridge 直接调用 ===
        json!({
            "name": "card_act_todo",
            "description": "交互卡片内部回调：对高优待办执行完成、暂缓或忽略。",
            "inputSchema": {
                "type": "object",
                "required": ["action", "todo_id"],
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["todo_done", "todo_dismiss", "todo_snooze"]
                    },
                    "todo_id": { "type": "string" },
                    "snooze_secs": { "type": "integer" }
                }
            },
            "_meta": app_only_tool_meta()
        }),
        json!({
            "name": "card_act_focus",
            "description": "交互卡片内部回调：保持或淡出高优主题。",
            "inputSchema": {
                "type": "object",
                "required": ["action", "focus_id"],
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["keep_high", "downgrade"]
                    },
                    "focus_id": { "type": "string" }
                }
            },
            "_meta": app_only_tool_meta()
        }),
        json!({
            "name": "card_act_alert",
            "description": "交互卡片内部回调：对会话告警/跟进执行标记已处理、暂缓、恢复、静音或（仅远端 SSH）重试续跑。",
            "inputSchema": {
                "type": "object",
                "required": ["action", "thread_id"],
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["mute", "mark_done", "defer", "resume", "retry", "compact_retry"]
                    },
                    "host_id": { "type": "string" },
                    "thread_id": { "type": "string" },
                    "duration_secs": { "type": "integer" },
                    "forever": { "type": "boolean" },
                    "never_remind": { "type": "boolean" },
                    "resume_at": { "type": "integer" },
                    "defer_hours": { "type": "integer" },
                    "condition_note": { "type": "string" }
                }
            },
            "_meta": app_only_tool_meta()
        }),
        json!({
            "name": "card_open_app",
            "description": "交互卡片内部回调：唤醒本地 Codex Router.app 并定位到指定视图、项目或会话。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "target_kind": {
                        "type": "string",
                        "enum": ["overview", "attention", "project", "session"]
                    },
                    "host_id": { "type": "string" },
                    "project_name": { "type": "string" },
                    "thread_id": { "type": "string" }
                }
            },
            "_meta": app_only_tool_meta()
        }),
    ]
}

/// 构造 `resources/list` 返回的 MCP Apps HTML 卡片资源清单。
pub fn build_mcp_resources_catalog() -> Vec<Value> {
    vec![
        json!({
            "uri": ACTION_CARD_URI,
            "name": "Codex Router 待办/高优/告警操作卡片",
            "description": "在 Codex Desktop SuperAgent 会话内直接完成、暂缓、静音、重试或淡出高优事项的交互卡片。",
            "mimeType": MCP_APP_MIME_TYPE,
        }),
    ]
}

/// 将 MCP 工具名映射到本地 Daemon Unix Socket IPC 方法名。
fn map_tool_to_ipc_method(tool_name: &str) -> Option<&'static str> {
    match tool_name {
        "sessions_list" => Some("sessions_list"),
        "session_detail" => Some("session_detail"),
        "priorities_control" => Some("priorities_control"),
        "alerts_control" => Some("alerts_control"),
        "card_act_todo" | "card_act_focus" => Some("priorities_control"),
        "card_act_alert" => Some("alerts_control"),
        "card_open_app" => Some("open_app"),
        _ => None,
    }
}

/// 生成给模型阅读的 `tools/call` 文本内容（返回完整结构化 JSON）。
fn format_tool_text_content(payload: &Value) -> String {
    serde_json::to_string(payload).unwrap_or_else(|_| "{}".to_string())
}

/// 处理单条 MCP JSON-RPC 2.0 消息；若为无需响应的通知则返回 `None`。
pub async fn handle_mcp_jsonrpc_message(
    message: &Value,
    socket_path: &Path,
) -> Option<Value> {
    let id = message.get("id").cloned();
    let method = message
        .get("method")
        .and_then(Value::as_str)
        .unwrap_or("");
    let params = message
        .get("params")
        .cloned()
        .unwrap_or_else(|| json!({}));

    // JSON-RPC Notification（无 id 字段）不回发响应
    if id.is_none() {
        debug!("收到 MCP 通知: {method}");
        return None;
    }
    let req_id = id.unwrap();

    match method {
        "initialize" => {
            let client_ver = params
                .get("protocolVersion")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .unwrap_or(DEFAULT_MCP_PROTOCOL_VERSION);
            Some(json!({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": client_ver,
                    "capabilities": {
                        "extensions": {
                            "io.modelcontextprotocol/ui": {}
                        },
                        "tools": { "listChanged": false },
                        "resources": { "subscribe": false, "listChanged": false },
                    },
                    "serverInfo": {
                        "name": "codex_router",
                        "version": env!("CARGO_PKG_VERSION"),
                    },
                },
            }))
        }
        "ping" => Some(json!({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {},
        })),
        "tools/list" => Some(json!({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "tools": build_mcp_tools_catalog(),
            },
        })),
        "resources/list" => Some(json!({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "resources": build_mcp_resources_catalog(),
            },
        })),
        "resources/templates/list" => Some(json!({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "resourceTemplates": [],
            },
        })),
        "resources/read" => {
            let uri = params
                .get("uri")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim();
            let html = match uri {
                ACTION_CARD_URI => Some(ACTION_CARD_HTML),
                _ => None,
            };
            if let Some(body) = html {
                Some(json!({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "contents": [
                            {
                                "uri": uri,
                                "mimeType": MCP_APP_MIME_TYPE,
                                "text": body,
                                "_meta": {
                                    "ui": {
                                        "prefersBorder": false,
                                    }
                                }
                            }
                        ]
                    }
                }))
            } else {
                Some(json!({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32602,
                        "message": format!("未知 MCP 资源 URI: {uri}"),
                    }
                }))
            }
        }
        "tools/call" => {
            let tool_name = params
                .get("name")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim();
            let arguments = params
                .get("arguments")
                .cloned()
                .unwrap_or_else(|| json!({}));

            let Some(ipc_method) = map_tool_to_ipc_method(tool_name) else {
                return Some(json!({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32602,
                        "message": format!("未知 MCP 工具: {tool_name}"),
                    }
                }));
            };

            match ipc_call(socket_path, ipc_method, arguments, MCP_IPC_CALL_TIMEOUT).await {
                Ok(payload) => {
                    let summary_text = format_tool_text_content(&payload);
                    Some(json!({
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [
                                {
                                    "type": "text",
                                    "text": summary_text,
                                }
                            ],
                            "structuredContent": payload,
                            "isError": false,
                        }
                    }))
                }
                Err(err) => {
                    let err_text = format!(
                        "无法执行 {tool_name}（请确认本地 Codex Router.app 正在运行）：{err:#}"
                    );
                    Some(json!({
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [
                                {
                                    "type": "text",
                                    "text": err_text,
                                }
                            ],
                            "isError": true,
                        }
                    }))
                }
            }
        }
        other => Some(json!({
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {
                "code": -32601,
                "message": format!("不支持的 MCP 方法: {other}"),
            }
        })),
    }
}

/// 将单条 JSON-RPC 响应原子写入 stdout（带换行并立刻 flush）。
async fn write_stdout_json(
    stdout: &Arc<Mutex<tokio::io::Stdout>>,
    value: &Value,
) -> Result<()> {
    let mut encoded = serde_json::to_string(value)?;
    encoded.push('\n');
    let mut guard = stdout.lock().await;
    guard.write_all(encoded.as_bytes()).await?;
    guard.flush().await?;
    Ok(())
}

/// 启动基于 stdin/stdout 换行分隔 JSON-RPC 2.0 的 MCP 服务端主循环。
///
/// 除协议响应外严禁向 stdout 打印任何内容；耗时 `tools/call` 通过异步任务并发派发，
/// 避免单次远端 SSH 派发阻塞卡片内的其余按钮回调。
pub async fn run_mcp_stdio_server(socket_path: PathBuf) -> Result<()> {
    let stdin = tokio::io::stdin();
    let stdout = Arc::new(Mutex::new(tokio::io::stdout()));
    let mut lines = BufReader::new(stdin).lines();

    while let Some(line) = lines.next_line().await? {
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let msg: Value = match serde_json::from_str(trimmed) {
            Ok(v) => v,
            Err(err) => {
                warn!("忽略无法解析的 MCP JSON-RPC 行: {err}");
                let err_resp = json!({
                    "jsonrpc": "2.0",
                    "id": Value::Null,
                    "error": {
                        "code": -32700,
                        "message": format!("JSON 解析失败: {err}"),
                    }
                });
                let _ = write_stdout_json(&stdout, &err_resp).await;
                continue;
            }
        };

        let method = msg
            .get("method")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        if method == "tools/call" {
            let sock = socket_path.clone();
            let out = stdout.clone();
            tokio::spawn(async move {
                if let Some(resp) = handle_mcp_jsonrpc_message(&msg, &sock).await {
                    if let Err(err) = write_stdout_json(&out, &resp).await {
                        warn!("写入 MCP stdout 响应失败: {err:#}");
                    }
                }
            });
        } else if let Some(resp) = handle_mcp_jsonrpc_message(&msg, &socket_path).await {
            write_stdout_json(&stdout, &resp).await?;
        }
    }

    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ipc::start_ipc_server;
    use tokio::sync::mpsc;

    #[tokio::test]
    async fn test_mcp_initialize_tools_and_resources_metadata() {
        let dummy_sock = PathBuf::from("/tmp/codex-router-nonexistent-test.sock");

        // 1. initialize 应回显 protocolVersion 并宣告 tools + resources 能力
        let init_resp = handle_mcp_jsonrpc_message(
            &json!({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": { "protocolVersion": "2025-06-18" }
            }),
            &dummy_sock,
        )
        .await
        .expect("initialize response");
        assert_eq!(init_resp["result"]["protocolVersion"], "2025-06-18");
        assert_eq!(init_resp["result"]["serverInfo"]["name"], "codex_router");
        assert!(
            init_resp["result"]["capabilities"]["extensions"]
                .get("io.modelcontextprotocol/ui")
                .is_some()
        );

        // 2. notifications/initialized 无 id，不应产生响应
        let notif_resp = handle_mcp_jsonrpc_message(
            &json!({
                "jsonrpc": "2.0",
                "method": "notifications/initialized"
            }),
            &dummy_sock,
        )
        .await;
        assert!(notif_resp.is_none());

        // 3. tools/list 包含 4 个模型工具 + 4 个 app-only 回调工具，且已退役主动派发与定时任务工具
        let tools_resp = handle_mcp_jsonrpc_message(
            &json!({ "jsonrpc": "2.0", "id": 2, "method": "tools/list" }),
            &dummy_sock,
        )
        .await
        .expect("tools/list response");
        let tools = tools_resp["result"]["tools"].as_array().unwrap();
        assert_eq!(tools.len(), 8);
        for retired in [
            "session_dispatch",
            "session_create",
            "schedules_control",
            "card_execute_dispatch",
            "card_cancel_dispatch",
        ] {
            assert!(
                tools.iter().all(|t| t["name"] != retired),
                "应已移除退役工具: {retired}"
            );
        }

        let prio_tool = tools
            .iter()
            .find(|t| t["name"] == "priorities_control")
            .unwrap();
        assert_eq!(prio_tool["_meta"]["ui"]["resourceUri"], ACTION_CARD_URI);
        assert_eq!(prio_tool["_meta"]["openai/outputTemplate"], ACTION_CARD_URI);

        let card_todo = tools
            .iter()
            .find(|t| t["name"] == "card_act_todo")
            .unwrap();
        assert_eq!(card_todo["_meta"]["ui"]["visibility"], json!(["app"]));
        assert_eq!(card_todo["_meta"]["openai/widgetAccessible"], true);

        // 4. resources/list 与 resources/read 返回带正确 MIME 的 HTML 卡片
        let res_list = handle_mcp_jsonrpc_message(
            &json!({ "jsonrpc": "2.0", "id": 3, "method": "resources/list" }),
            &dummy_sock,
        )
        .await
        .expect("resources/list");
        assert_eq!(res_list["result"]["resources"].as_array().unwrap().len(), 1);

        let res_read = handle_mcp_jsonrpc_message(
            &json!({
                "jsonrpc": "2.0",
                "id": 4,
                "method": "resources/read",
                "params": { "uri": ACTION_CARD_URI }
            }),
            &dummy_sock,
        )
        .await
        .expect("resources/read");
        let content = &res_read["result"]["contents"][0];
        assert_eq!(content["mimeType"], MCP_APP_MIME_TYPE);
        assert!(content["text"].as_str().unwrap().contains("card_act_alert"));
        assert!(!content["text"].as_str().unwrap().contains("card_execute_dispatch"));
    }

    #[tokio::test]
    async fn test_mcp_tools_call_forwards_to_ipc_and_returns_structured_content() {
        let short_id = &uuid::Uuid::new_v4().simple().to_string()[..12];
        let sock_path = PathBuf::from(format!(
            "/tmp/cr-mcp-{short_id}.sock"
        ));
        let (tx, mut rx) = mpsc::unbounded_channel();
        let server = start_ipc_server(sock_path.clone(), tx, |req| req).expect("start ipc");

        let handler = tokio::spawn(async move {
            if let Some(req) = rx.recv().await {
                assert_eq!(req.method, "sessions_list");
                let _ = req.reply_tx.send(Ok(json!({
                    "active_projects": [{
                        "host_id": "remote-ssh-discovered:devbox",
                        "project_name": "FaultScout",
                        "desktop_project_id": "83f60af9-demo"
                    }],
                    "sessions": [],
                    "total_matched": 0
                })));
            }
        });

        let call_resp = handle_mcp_jsonrpc_message(
            &json!({
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/call",
                "params": {
                    "name": "sessions_list",
                    "arguments": {
                        "state": "active"
                    }
                }
            }),
            &sock_path,
        )
        .await
        .expect("tools/call response");

        assert_eq!(call_resp["result"]["isError"], false);
        assert_eq!(
            call_resp["result"]["structuredContent"]["active_projects"][0]["desktop_project_id"],
            "83f60af9-demo"
        );
        assert!(
            call_resp["result"]["content"][0]["text"]
                .as_str()
                .unwrap()
                .contains("83f60af9-demo")
        );

        let _ = handler.await;
        server.abort();
        let _ = std::fs::remove_file(&sock_path);
    }
}
