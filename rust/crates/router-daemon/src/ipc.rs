//! 本地 Unix Domain Socket IPC 服务端与客户端。
//!
//! 架构职责：
//! - `Codex Router.app` 后台 Daemon 启动后监听 `~/.codex/router/daemon.sock`（权限 `0600`，仅当前用户可访问）；
//! - Codex Desktop 置顶 `SuperAgent` 线程挂载的本地 stdio MCP (`codex-router-cli mcp`) 通过本模块向 Daemon 发起同步请求；
//! - 所有 MCP 查询、派发准备、以及交互卡片点击回调（确认派发/完成/暂缓/重试/拉起 App）全部直接命中内存态与单写者 Daemon 循环，零额外 LLM 回合。

use anyhow::{Context, Result, anyhow, bail};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::path::{Path, PathBuf};
use std::time::Duration;
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::net::{UnixListener, UnixStream};
use tokio::sync::{mpsc, oneshot};
use tokio::task::JoinHandle;
use tracing::{debug, info, warn};
use uuid::Uuid;

/// 服务端单条请求等待 Daemon 处理的超时时长（覆盖远端 SSH 派发 / worktree 创建耗时）。
const IPC_SERVER_HANDLER_TIMEOUT: Duration = Duration::from_secs(90);

/// 客户端发往 Daemon 的换行分隔 JSON 请求信封。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct IpcRequestEnvelope {
    pub id: String,
    pub method: String,
    #[serde(default)]
    pub params: Value,
}

/// Daemon 回传给客户端的换行分隔 JSON 响应信封。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct IpcResponseEnvelope {
    pub id: String,
    pub ok: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub result: Option<Value>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

/// 投递给 `DaemonRuntime` 主事件循环处理的单条 IPC 请求。
pub struct IpcIncomingRequest {
    pub method: String,
    pub params: Value,
    pub reply_tx: oneshot::Sender<Result<Value, String>>,
}

/// 启动本地 Unix Socket IPC 监听任务。
///
/// 会自动清理旧实例残留的过期 socket 文件，并将新 socket 权限收紧为 `0600`。
pub fn start_ipc_server<E, F>(
    socket_path: PathBuf,
    event_tx: mpsc::UnboundedSender<E>,
    wrap_event: F,
) -> Result<JoinHandle<()>>
where
    E: Send + 'static,
    F: Fn(IpcIncomingRequest) -> E + Send + Sync + 'static,
{
    if let Some(parent) = socket_path.parent() {
        std::fs::create_dir_all(parent)
            .with_context(|| format!("创建 IPC socket 目录失败: {}", parent.display()))?;
    }

    if socket_path.exists() {
        // 应用重启场景下直接清理残留 socket（旧实例退出时可能来不及 unlink，新启动实例接管服务路径）
        if let Err(err) = std::fs::remove_file(&socket_path) {
            warn!("清理旧 IPC socket 失败 ({}): {err}", socket_path.display());
        }
    }

    let listener = UnixListener::bind(&socket_path)
        .with_context(|| format!("绑定 IPC Unix socket 失败: {}", socket_path.display()))?;

    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        if let Err(err) =
            std::fs::set_permissions(&socket_path, std::fs::Permissions::from_mode(0o600))
        {
            warn!(
                "设置 IPC socket 0600 权限失败 ({}): {err}",
                socket_path.display()
            );
        }
    }

    info!("本地 Daemon IPC 已监听: {}", socket_path.display());
    let wrap_event = std::sync::Arc::new(wrap_event);

    let handle = tokio::spawn(async move {
        loop {
            match listener.accept().await {
                Ok((stream, _addr)) => {
                    let tx = event_tx.clone();
                    let wrap = wrap_event.clone();
                    tokio::spawn(async move {
                        if let Err(err) = handle_ipc_connection(stream, tx, wrap).await {
                            debug!("IPC 连接结束或异常: {err:#}");
                        }
                    });
                }
                Err(err) => {
                    warn!("IPC accept 失败: {err}");
                    tokio::time::sleep(Duration::from_millis(120)).await;
                }
            }
        }
    });

    Ok(handle)
}

/// 处理单个客户端连接（支持单连接多行顺序请求）。
async fn handle_ipc_connection<E, F>(
    stream: UnixStream,
    event_tx: mpsc::UnboundedSender<E>,
    wrap_event: std::sync::Arc<F>,
) -> Result<()>
where
    E: Send + 'static,
    F: Fn(IpcIncomingRequest) -> E + Send + Sync + 'static,
{
    let (read_half, mut write_half) = stream.into_split();
    let mut lines = BufReader::new(read_half).lines();

    while let Some(line) = lines.next_line().await? {
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }

        let response = match serde_json::from_str::<IpcRequestEnvelope>(trimmed) {
            Ok(req) => {
                let req_id = req.id.clone();
                let (reply_tx, reply_rx) = oneshot::channel();
                let incoming = IpcIncomingRequest {
                    method: req.method,
                    params: req.params,
                    reply_tx,
                };
                if event_tx.send(wrap_event(incoming)).is_err() {
                    IpcResponseEnvelope {
                        id: req_id,
                        ok: false,
                        result: None,
                        error: Some("Codex Router Daemon 正在退出，无法处理请求".to_string()),
                    }
                } else {
                    match tokio::time::timeout(IPC_SERVER_HANDLER_TIMEOUT, reply_rx).await {
                        Ok(Ok(Ok(val))) => IpcResponseEnvelope {
                            id: req_id,
                            ok: true,
                            result: Some(val),
                            error: None,
                        },
                        Ok(Ok(Err(err_msg))) => IpcResponseEnvelope {
                            id: req_id,
                            ok: false,
                            result: None,
                            error: Some(err_msg),
                        },
                        Ok(Err(_)) => IpcResponseEnvelope {
                            id: req_id,
                            ok: false,
                            result: None,
                            error: Some("Daemon 处理中断，未返回结果".to_string()),
                        },
                        Err(_) => IpcResponseEnvelope {
                            id: req_id,
                            ok: false,
                            result: None,
                            error: Some("Daemon 处理超时（超过 90 秒）".to_string()),
                        },
                    }
                }
            }
            Err(err) => IpcResponseEnvelope {
                id: String::new(),
                ok: false,
                result: None,
                error: Some(format!("IPC 请求 JSON 解析失败: {err}")),
            },
        };

        let mut encoded = serde_json::to_string(&response)?;
        encoded.push('\n');
        write_half.write_all(encoded.as_bytes()).await?;
        write_half.flush().await?;
    }

    Ok(())
}

/// 清理当前进程创建的本地 IPC socket 文件（仅在正常关闭时调用）。
pub fn remove_ipc_socket_if_exists(socket_path: &Path) {
    if socket_path.exists() {
        let _ = std::fs::remove_file(socket_path);
    }
}

/// 向本地运行中的 `Codex Router.app` Daemon 发起一次 IPC 调用。
pub async fn ipc_call(
    socket_path: &Path,
    method: &str,
    params: Value,
    timeout: Duration,
) -> Result<Value> {
    if !socket_path.exists() {
        bail!(
            "Codex Router.app 后台 Daemon 未运行（未找到 IPC socket：{}），请先启动 Codex Router.app。",
            socket_path.display()
        );
    }

    let connect_timeout = timeout.min(Duration::from_secs(5));
    let stream = tokio::time::timeout(connect_timeout, UnixStream::connect(socket_path))
        .await
        .map_err(|_| anyhow!("连接 Codex Router.app 本地 Daemon 超时"))?
        .map_err(|err| {
            anyhow!(
                "无法连接 Codex Router.app 本地 Daemon ({}): {err}，请确认应用正在运行。",
                socket_path.display()
            )
        })?;

    let req_id = format!("ipc_{}", &Uuid::new_v4().simple().to_string()[..10]);
    let envelope = IpcRequestEnvelope {
        id: req_id.clone(),
        method: method.to_string(),
        params,
    };
    let mut payload = serde_json::to_string(&envelope)?;
    payload.push('\n');

    let (read_half, mut write_half) = stream.into_split();
    tokio::time::timeout(timeout, async {
        write_half.write_all(payload.as_bytes()).await?;
        write_half.flush().await?;

        let mut reader = BufReader::new(read_half);
        let mut line = String::new();
        let n = reader.read_line(&mut line).await?;
        if n == 0 {
            bail!("Codex Router Daemon 已关闭连接，未返回响应");
        }
        let resp: IpcResponseEnvelope =
            serde_json::from_str(line.trim()).context("解析 Daemon IPC 响应失败")?;
        if resp.id != req_id && !resp.id.is_empty() {
            bail!("Daemon IPC 响应 ID 不匹配");
        }
        if resp.ok {
            Ok(resp.result.unwrap_or(Value::Null))
        } else {
            Err(anyhow!(
                "{}",
                resp.error
                    .unwrap_or_else(|| "Daemon 返回未知错误".to_string())
            ))
        }
    })
    .await
    .map_err(|_| anyhow!("等待 Codex Router Daemon 响应超时（method={method}）"))?
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    /// 验证本地 Unix Socket IPC 服务端权限、请求回环与错误透传行为。
    #[tokio::test]
    async fn test_ipc_roundtrip_and_error_propagation() {
        let sock_path = std::env::temp_dir().join(format!(
            "codex_router_ipc_test_{}.sock",
            &Uuid::new_v4().simple().to_string()[..10]
        ));
        let (tx, mut rx) = mpsc::unbounded_channel::<IpcIncomingRequest>();
        let server_handle =
            start_ipc_server(sock_path.clone(), tx, |req| req).expect("启动 IPC 服务端");

        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mode = std::fs::metadata(&sock_path)
                .expect("读取 socket 元数据")
                .permissions()
                .mode()
                & 0o777;
            assert_eq!(mode, 0o600);
        }

        let worker = tokio::spawn(async move {
            while let Some(req) = rx.recv().await {
                match req.method.as_str() {
                    "echo" => {
                        let _ = req.reply_tx.send(Ok(json!({"echo": req.params})));
                    }
                    "fail" => {
                        let _ = req.reply_tx.send(Err("模拟业务失败".to_string()));
                    }
                    other => {
                        let _ = req.reply_tx.send(Err(format!("未知方法: {other}")));
                    }
                }
            }
        });

        let ok_res = ipc_call(
            &sock_path,
            "echo",
            json!({"hello": "superagent"}),
            Duration::from_secs(5),
        )
        .await
        .expect("echo 调用应成功");
        assert_eq!(ok_res["echo"]["hello"], "superagent");

        let err_res = ipc_call(&sock_path, "fail", json!({}), Duration::from_secs(5))
            .await
            .expect_err("fail 调用应透传业务错误");
        assert!(err_res.to_string().contains("模拟业务失败"));

        server_handle.abort();
        worker.abort();
        remove_ipc_socket_if_exists(&sock_path);
        assert!(!sock_path.exists());
    }
}
