//! 统一异步 JSON-RPC 2.0 客户端，同时支持：
//! 1. 本地 stdio `codex app-server --stdio`（按行分隔 JSON-RPC）；
//! 2. 远端 SSH `codex app-server proxy`（在 SSH stdin/stdout 字节流上跑 RFC6455 WebSocket）。
//!
//! 之所以手写轻量 RFC6455 帧层而不是引入额外网络栈，是因为 SSH 代理走的是子进程标准输入输出管道，
//! 直接读写 `ChildStdin`/`ChildStdout` 最稳定且可完整捕获 stderr 识别 Kerberos/SSH 认证过期。

use anyhow::{Context, Result, anyhow, bail};
use base64::Engine;
use rand::RngCore;
use serde_json::{Value, json};
use std::collections::{HashMap, VecDeque};
use std::path::Path;
use std::process::Stdio;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::time::Duration;
use tokio::io::{AsyncBufReadExt, AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt, BufReader};
use tokio::process::{Child, Command};
use tokio::sync::{Mutex, broadcast, oneshot};
use tracing::{debug, warn};

const MAX_NOTIFICATION_BUFFER: usize = 600;

/// 远端 SSH 连接错误分类，用于向 UI 展示明确的认证过期提示与一键重连按钮。
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum TransportErrorKind {
    AuthExpired(String),
    Disconnected(String),
}

/// 根据 SSH stderr / 断连文案判断是 Kerberos/SSH 认证过期还是普通网络断开。
pub fn classify_ssh_disconnect(stderr_or_err: &str) -> TransportErrorKind {
    let lower = stderr_or_err.to_ascii_lowercase();
    let auth_markers = [
        "permission denied",
        "authentication failed",
        "kerberos",
        "kinit",
        "gssapi",
        "credentials cache",
        "ticket expired",
        "expired",
        "host key verification failed",
        "too many authentication failures",
        "publickey",
        "password:",
    ];
    for marker in auth_markers {
        if lower.contains(marker) {
            return TransportErrorKind::AuthExpired(stderr_or_err.trim().to_string());
        }
    }
    TransportErrorKind::Disconnected(stderr_or_err.trim().to_string())
}

/// 缓冲的通知记录（带单调递增序号，供 ephemeral LLM 回合按水位等待事件）。
#[derive(Debug, Clone)]
struct BufferedNotification {
    seq: u64,
    msg: Value,
}

enum OutboundFrame {
    JsonLine(String),
    WsFrame { opcode: u8, payload: Vec<u8> },
}

/// 可并发复用的 `codex app-server` 异步 JSON-RPC 2.0 客户端。
#[derive(Clone)]
pub struct RpcClient {
    inner: Arc<RpcClientInner>,
}

struct RpcClientInner {
    label: String,
    is_websocket: bool,
    connected: AtomicBool,
    next_id: AtomicU64,
    notif_seq: AtomicU64,
    outbound_tx: tokio::sync::mpsc::UnboundedSender<OutboundFrame>,
    pending: Mutex<HashMap<u64, oneshot::Sender<Value>>>,
    notifications: Mutex<VecDeque<BufferedNotification>>,
    notif_tx: broadcast::Sender<Value>,
    last_stderr: Mutex<String>,
    disconnect_reason: Mutex<Option<String>>,
    child: Mutex<Option<Child>>,
}

impl RpcClient {
    /// 启动本机 `codex app-server --stdio` 子进程并完成 JSON-RPC `initialize` 握手。
    pub async fn spawn_local_stdio(codex_bin: &Path, client_name: &str) -> Result<Self> {
        let mut cmd = Command::new(codex_bin);
        cmd.args(["app-server", "--stdio"])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .kill_on_drop(true);
        let mut child = cmd
            .spawn()
            .with_context(|| format!("启动本地 codex app-server 失败: {}", codex_bin.display()))?;

        let stdin = child.stdin.take().ok_or_else(|| anyhow!("缺少 child stdin"))?;
        let stdout = child
            .stdout
            .take()
            .ok_or_else(|| anyhow!("缺少 child stdout"))?;
        let stderr = child
            .stderr
            .take()
            .ok_or_else(|| anyhow!("缺少 child stderr"))?;

        let client = Self::from_stdio_pipes(
            format!("local:{client_name}"),
            false,
            child,
            stdin,
            stdout,
            stderr,
        );
        client.initialize(client_name).await?;
        Ok(client)
    }

    /// 通过 SSH 启动远端 `codex app-server proxy` 并完成 RFC6455 握手与 `initialize`。
    pub async fn spawn_ssh_proxy(ssh_alias: &str, client_name: &str) -> Result<Self> {
        let mut cmd = Command::new("ssh");
        cmd.args([
            "-T",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=5",
            "-o",
            "ServerAliveInterval=15",
            "-o",
            "ServerAliveCountMax=3",
            "-o",
            "ControlMaster=no",
            "-o",
            "ControlPath=none",
            ssh_alias,
            r#"PATH="$HOME/.local/bin:$PATH" exec codex app-server proxy"#,
        ])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .kill_on_drop(true);

        let mut child = cmd
            .spawn()
            .with_context(|| format!("启动 SSH proxy 失败: {ssh_alias}"))?;
        let mut stdin = child.stdin.take().ok_or_else(|| anyhow!("缺少 ssh stdin"))?;
        let mut stdout = child
            .stdout
            .take()
            .ok_or_else(|| anyhow!("缺少 ssh stdout"))?;
        let stderr = child
            .stderr
            .take()
            .ok_or_else(|| anyhow!("缺少 ssh stderr"))?;

        // 并发收集 stderr，便于握手失败时立即拿到真实 Kerberos / SSH 错误详情
        let stderr_buf = Arc::new(Mutex::new(String::new()));
        let stderr_buf_clone = stderr_buf.clone();
        tokio::spawn(async move {
            let mut reader = BufReader::new(stderr);
            let mut line = String::new();
            while let Ok(n) = reader.read_line(&mut line).await {
                if n == 0 {
                    break;
                }
                let mut guard = stderr_buf_clone.lock().await;
                if guard.len() < 4096 {
                    guard.push_str(&line);
                }
                line.clear();
            }
        });

        // 在 SSH stdio 字节流上执行 RFC6455 HTTP 101 升级握手
        let handshake_res = tokio::time::timeout(
            Duration::from_secs(12),
            perform_ws_handshake(&mut stdin, &mut stdout),
        )
        .await;

        if let Err(err) = match handshake_res {
            Ok(inner) => inner,
            Err(_) => Err(anyhow!("SSH WebSocket 握手超时（12s）")),
        } {
            tokio::time::sleep(Duration::from_millis(120)).await;
            let stderr_text = stderr_buf.lock().await.trim().to_string();
            let _ = child.kill().await;
            if stderr_text.is_empty() {
                return Err(err);
            }
            bail!("{err}: {stderr_text}");
        }

        let client = Self::from_ws_pipes(
            format!("ssh:{ssh_alias}"),
            child,
            stdin,
            stdout,
            stderr_buf,
        );
        if let Err(err) = client.initialize(client_name).await {
            let stderr_text = client.last_stderr().await;
            client.close().await;
            if stderr_text.is_empty() {
                return Err(err);
            }
            bail!("{err}: {stderr_text}");
        }
        Ok(client)
    }

    fn from_stdio_pipes(
        label: String,
        is_websocket: bool,
        child: Child,
        mut stdin: tokio::process::ChildStdin,
        stdout: tokio::process::ChildStdout,
        stderr: tokio::process::ChildStderr,
    ) -> Self {
        let (outbound_tx, mut outbound_rx) = tokio::sync::mpsc::unbounded_channel::<OutboundFrame>();
        let (notif_tx, _) = broadcast::channel(512);
        let inner = Arc::new(RpcClientInner {
            label: label.clone(),
            is_websocket,
            connected: AtomicBool::new(true),
            next_id: AtomicU64::new(1),
            notif_seq: AtomicU64::new(0),
            outbound_tx,
            pending: Mutex::new(HashMap::new()),
            notifications: Mutex::new(VecDeque::with_capacity(MAX_NOTIFICATION_BUFFER)),
            notif_tx,
            last_stderr: Mutex::new(String::new()),
            disconnect_reason: Mutex::new(None),
            child: Mutex::new(Some(child)),
        });

        // 写任务：串行写 stdin，避免多线程交错破坏 JSON 行
        let writer_inner = inner.clone();
        tokio::spawn(async move {
            while let Some(frame) = outbound_rx.recv().await {
                let res = match frame {
                    OutboundFrame::JsonLine(line) => {
                        let mut bytes = line.into_bytes();
                        bytes.push(b'\n');
                        stdin.write_all(&bytes).await
                    }
                    OutboundFrame::WsFrame { opcode, payload } => {
                        let encoded = encode_ws_client_frame(opcode, &payload);
                        stdin.write_all(&encoded).await
                    }
                };
                if let Err(err) = res {
                    writer_inner.mark_closed(&format!("写入失败: {err}")).await;
                    break;
                }
                if let Err(err) = stdin.flush().await {
                    writer_inner.mark_closed(&format!("刷新管道失败: {err}")).await;
                    break;
                }
            }
        });

        // stderr 采集任务
        let stderr_inner = inner.clone();
        tokio::spawn(async move {
            let mut reader = BufReader::new(stderr);
            let mut line = String::new();
            while let Ok(n) = reader.read_line(&mut line).await {
                if n == 0 {
                    break;
                }
                let trimmed = line.trim();
                if !trimmed.is_empty() {
                    debug!(target: "router_rpc", "[{}] stderr: {}", stderr_inner.label, trimmed);
                    let mut guard = stderr_inner.last_stderr.lock().await;
                    if guard.len() > 2048 {
                        guard.clear();
                    }
                    guard.push_str(trimmed);
                    guard.push('\n');
                }
                line.clear();
            }
        });

        // 读任务：逐行解析 JSON-RPC
        let reader_inner = inner.clone();
        tokio::spawn(async move {
            let mut reader = BufReader::new(stdout);
            let mut line = String::new();
            loop {
                line.clear();
                match reader.read_line(&mut line).await {
                    Ok(0) => {
                        let stderr_snapshot = reader_inner.last_stderr.lock().await.clone();
                        let reason = if stderr_snapshot.trim().is_empty() {
                            "本地 app-server stdout 已关闭".to_string()
                        } else {
                            stderr_snapshot.trim().to_string()
                        };
                        reader_inner.mark_closed(&reason).await;
                        break;
                    }
                    Ok(_) => {
                        let trimmed = line.trim();
                        if trimmed.is_empty() {
                            continue;
                        }
                        if let Ok(msg) = serde_json::from_str::<Value>(trimmed) {
                            reader_inner.handle_incoming_message(msg).await;
                        }
                    }
                    Err(err) => {
                        reader_inner.mark_closed(&format!("stdout 读取异常: {err}")).await;
                        break;
                    }
                }
            }
        });

        Self { inner }
    }

    fn from_ws_pipes(
        label: String,
        child: Child,
        mut stdin: tokio::process::ChildStdin,
        mut stdout: tokio::process::ChildStdout,
        stderr_buf: Arc<Mutex<String>>,
    ) -> Self {
        let (outbound_tx, mut outbound_rx) = tokio::sync::mpsc::unbounded_channel::<OutboundFrame>();
        let (notif_tx, _) = broadcast::channel(512);
        let inner = Arc::new(RpcClientInner {
            label: label.clone(),
            is_websocket: true,
            connected: AtomicBool::new(true),
            next_id: AtomicU64::new(1),
            notif_seq: AtomicU64::new(0),
            outbound_tx,
            pending: Mutex::new(HashMap::new()),
            notifications: Mutex::new(VecDeque::with_capacity(MAX_NOTIFICATION_BUFFER)),
            notif_tx,
            last_stderr: Mutex::new(String::new()),
            disconnect_reason: Mutex::new(None),
            child: Mutex::new(Some(child)),
        });

        // 写任务：串行发送带 4 字节掩码的 RFC6455 帧
        let writer_inner = inner.clone();
        tokio::spawn(async move {
            while let Some(frame) = outbound_rx.recv().await {
                let bytes = match frame {
                    OutboundFrame::WsFrame { opcode, payload } => {
                        encode_ws_client_frame(opcode, &payload)
                    }
                    OutboundFrame::JsonLine(line) => {
                        encode_ws_client_frame(0x1, line.as_bytes())
                    }
                };
                if let Err(err) = stdin.write_all(&bytes).await {
                    writer_inner.mark_closed(&format!("WS 写帧失败: {err}")).await;
                    break;
                }
                if let Err(err) = stdin.flush().await {
                    writer_inner.mark_closed(&format!("WS 刷新失败: {err}")).await;
                    break;
                }
            }
        });

        // 读任务：重组 RFC6455 文本帧并自动回包 Ping
        let reader_inner = inner.clone();
        tokio::spawn(async move {
            let mut fragments: Vec<u8> = Vec::new();
            loop {
                match read_ws_frame(&mut stdout).await {
                    Ok((fin, opcode, payload)) => match opcode {
                        0x8 => {
                            let stderr_text = stderr_buf.lock().await.trim().to_string();
                            let reason = if stderr_text.is_empty() {
                                "远端关闭了 WebSocket 连接".to_string()
                            } else {
                                stderr_text
                            };
                            reader_inner.mark_closed(&reason).await;
                            break;
                        }
                        0x9 => {
                            // 收到服务端 Ping，立即回复 Pong 保持 SSH 长连接活跃
                            let _ = reader_inner.outbound_tx.send(OutboundFrame::WsFrame {
                                opcode: 0xA,
                                payload,
                            });
                        }
                        0xA => {}
                        0x1 | 0x0 => {
                            fragments.extend_from_slice(&payload);
                            if fin {
                                let raw = std::mem::take(&mut fragments);
                                if let Ok(text) = String::from_utf8(raw) {
                                    if let Ok(msg) = serde_json::from_str::<Value>(&text) {
                                        reader_inner.handle_incoming_message(msg).await;
                                    }
                                }
                            }
                        }
                        _ => {}
                    },
                    Err(err) => {
                        let stderr_text = stderr_buf.lock().await.trim().to_string();
                        {
                            let mut guard = reader_inner.last_stderr.lock().await;
                            *guard = stderr_text.clone();
                        }
                        let reason = if stderr_text.is_empty() {
                            format!("SSH proxy 通道断开: {err}")
                        } else {
                            stderr_text
                        };
                        reader_inner.mark_closed(&reason).await;
                        break;
                    }
                }
            }
        });

        Self { inner }
    }

    async fn initialize(&self, client_name: &str) -> Result<()> {
        let _ = self
            .request(
                "initialize",
                json!({
                    "clientInfo": {
                        "name": client_name,
                        "title": format!("Codex Router ({client_name})"),
                        "version": "0.2.0"
                    },
                    "capabilities": {
                        "experimentalApi": true,
                        "requestAttestation": false
                    }
                }),
                Duration::from_secs(15),
            )
            .await?;
        self.notify("initialized", json!({}))?;
        Ok(())
    }

    /// 返回连接当前是否存活。
    pub fn is_connected(&self) -> bool {
        self.inner.connected.load(Ordering::Acquire)
    }

    /// 返回最近的 stderr 内容。
    pub async fn last_stderr(&self) -> String {
        self.inner.last_stderr.lock().await.clone()
    }

    /// 返回断连原因（若仍连接则返回 `None`）。
    pub async fn disconnect_reason(&self) -> Option<String> {
        self.inner.disconnect_reason.lock().await.clone()
    }

    /// 订阅服务端推送的所有 JSON-RPC 通知流。
    pub fn subscribe_notifications(&self) -> broadcast::Receiver<Value> {
        self.inner.notif_tx.subscribe()
    }

    /// 返回当前通知水位序号，配合 `notifications_since` 和 `wait_for_notification` 避免竞态漏事件。
    pub fn notification_watermark(&self) -> u64 {
        self.inner.notif_seq.load(Ordering::Acquire)
    }

    /// 返回大于指定水位的所有历史缓冲通知。
    pub async fn notifications_since(&self, watermark: u64) -> Vec<Value> {
        let guard = self.inner.notifications.lock().await;
        guard
            .iter()
            .filter(|item| item.seq > watermark)
            .map(|item| item.msg.clone())
            .collect()
    }

    /// 阻塞等待满足断言的服务端通知（先检查水位之后的缓冲，再监听实时广播）。
    pub async fn wait_for_notification<F>(
        &self,
        since_watermark: u64,
        timeout: Duration,
        predicate: F,
    ) -> Option<Value>
    where
        F: Fn(&Value) -> bool,
    {
        let mut rx = self.subscribe_notifications();
        // 先检查水位之后已入队的缓冲消息，避免在 subscribe 前消息已经到达导致死等
        for msg in self.notifications_since(since_watermark).await {
            if predicate(&msg) {
                return Some(msg);
            }
        }

        let deadline = tokio::time::Instant::now() + timeout;
        loop {
            if !self.is_connected() {
                return None;
            }
            let remaining = deadline.saturating_duration_since(tokio::time::Instant::now());
            if remaining.is_zero() {
                return None;
            }
            match tokio::time::timeout(remaining, rx.recv()).await {
                Ok(Ok(msg)) => {
                    if predicate(&msg) {
                        return Some(msg);
                    }
                }
                Ok(Err(broadcast::error::RecvError::Lagged(_))) => {
                    // 若消费滞后，扫一遍缓冲区兜底
                    for msg in self.notifications_since(since_watermark).await {
                        if predicate(&msg) {
                            return Some(msg);
                        }
                    }
                }
                Ok(Err(broadcast::error::RecvError::Closed)) | Err(_) => return None,
            }
        }
    }

    /// 发送 JSON-RPC 2.0 请求并等待服务端响应。
    pub async fn request(&self, method: &str, params: Value, timeout: Duration) -> Result<Value> {
        if !self.is_connected() {
            bail!("RPC 连接已关闭 ({})", self.inner.label);
        }
        let req_id = self.inner.next_id.fetch_add(1, Ordering::AcqRel);
        let (tx, rx) = oneshot::channel();
        {
            let mut pending = self.inner.pending.lock().await;
            pending.insert(req_id, tx);
        }

        let payload = json!({
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
            "params": params,
        });
        if let Err(err) = self.send_json(&payload) {
            self.inner.pending.lock().await.remove(&req_id);
            return Err(err);
        }

        let msg = match tokio::time::timeout(timeout, rx).await {
            Ok(Ok(val)) => val,
            Ok(Err(_)) => {
                self.inner.pending.lock().await.remove(&req_id);
                bail!("RPC {method} 等待响应时通道关闭 ({})", self.inner.label);
            }
            Err(_) => {
                self.inner.pending.lock().await.remove(&req_id);
                bail!("RPC {method} 超时 ({}s)", timeout.as_secs());
            }
        };

        if let Some(err_obj) = msg.get("error").filter(|v| !v.is_null()) {
            bail!("RPC {method} 返回错误: {err_obj}");
        }
        Ok(msg.get("result").cloned().unwrap_or(Value::Null))
    }

    /// 发送单向 JSON-RPC 通知（不等待回复）。
    pub fn notify(&self, method: &str, params: Value) -> Result<()> {
        if !self.is_connected() {
            bail!("RPC 连接已关闭 ({})", self.inner.label);
        }
        let payload = json!({
            "jsonrpc": "2.0",
            "method": method,
            "params": params,
        });
        self.send_json(&payload)
    }

    /// 优雅关闭底层子进程并唤醒所有挂起请求。
    pub async fn close(&self) {
        if self.inner.is_websocket && self.is_connected() {
            let _ = self.inner.outbound_tx.send(OutboundFrame::WsFrame {
                opcode: 0x8,
                payload: Vec::new(),
            });
        }
        self.inner.mark_closed("客户端主动关闭").await;
        if let Some(mut child) = self.inner.child.lock().await.take() {
            let _ = child.kill().await;
        }
    }

    fn send_json(&self, value: &Value) -> Result<()> {
        let text = serde_json::to_string(value)?;
        let frame = if self.inner.is_websocket {
            OutboundFrame::WsFrame {
                opcode: 0x1,
                payload: text.into_bytes(),
            }
        } else {
            OutboundFrame::JsonLine(text)
        };
        self.inner
            .outbound_tx
            .send(frame)
            .map_err(|_| anyhow!("RPC 发送队列已关闭 ({})", self.inner.label))
    }
}

impl RpcClientInner {
    async fn handle_incoming_message(&self, msg: Value) {
        let has_id = msg.get("id").map(|v| !v.is_null()).unwrap_or(false);
        let has_method = msg.get("method").and_then(|v| v.as_str()).is_some();

        if has_id && !has_method {
            if let Some(req_id) = msg.get("id").and_then(|v| v.as_u64()) {
                if let Some(tx) = self.pending.lock().await.remove(&req_id) {
                    let _ = tx.send(msg);
                }
            }
            return;
        }

        if has_id && has_method {
            // 服务端反向请求（如只读客户端不应接管的审批/工具回调），安全忽略并记录日志
            debug!(
                target: "router_rpc",
                "[{}] 忽略服务端反向请求: {:?}",
                self.label,
                msg.get("method")
            );
            return;
        }

        if has_method {
            let seq = self.notif_seq.fetch_add(1, Ordering::AcqRel) + 1;
            {
                let mut guard = self.notifications.lock().await;
                guard.push_back(BufferedNotification {
                    seq,
                    msg: msg.clone(),
                });
                while guard.len() > MAX_NOTIFICATION_BUFFER {
                    guard.pop_front();
                }
            }
            let _ = self.notif_tx.send(msg);
        }
    }

    async fn mark_closed(&self, reason: &str) {
        let was_connected = self.connected.swap(false, Ordering::AcqRel);
        if was_connected {
            warn!(target: "router_rpc", "[{}] 连接关闭: {}", self.label, reason);
        }
        {
            let mut guard = self.disconnect_reason.lock().await;
            if guard.is_none() {
                *guard = Some(reason.to_string());
            }
        }
        let mut pending = self.pending.lock().await;
        for (_, tx) in pending.drain() {
            let _ = tx.send(json!({
                "error": {"code": -32000, "message": reason}
            }));
        }
    }
}

/// 在字节流上执行 RFC6455 HTTP/1.1 Upgrade 握手（逐字节读到 `\r\n\r\n` 防止吞掉首帧）。
async fn perform_ws_handshake<W, R>(writer: &mut W, reader: &mut R) -> Result<()>
where
    W: AsyncWrite + Unpin,
    R: AsyncRead + Unpin,
{
    let mut key_bytes = [0u8; 16];
    rand::rng().fill_bytes(&mut key_bytes);
    let ws_key = base64::engine::general_purpose::STANDARD.encode(key_bytes);
    let req = format!(
        "GET / HTTP/1.1\r\n\
         Host: localhost\r\n\
         Upgrade: websocket\r\n\
         Connection: Upgrade\r\n\
         Sec-WebSocket-Key: {ws_key}\r\n\
         Sec-WebSocket-Version: 13\r\n\r\n"
    );
    writer.write_all(req.as_bytes()).await?;
    writer.flush().await?;

    let mut header_buf: Vec<u8> = Vec::with_capacity(256);
    let mut byte = [0u8; 1];
    while !header_buf.ends_with(b"\r\n\r\n") {
        let n = reader.read(&mut byte).await?;
        if n == 0 {
            bail!("WebSocket 握手阶段流提前结束");
        }
        header_buf.push(byte[0]);
        if header_buf.len() > 8192 {
            bail!("WebSocket 握手响应头异常过长");
        }
    }
    let header_str = String::from_utf8_lossy(&header_buf);
    let first_line = header_str.lines().next().unwrap_or("");
    if !first_line.contains("101") {
        bail!("WebSocket 握手被拒绝: {first_line}");
    }
    Ok(())
}

/// 按 RFC6455 编码客户端上行帧（客户端帧必须带 4 字节随机掩码）。
pub fn encode_ws_client_frame(opcode: u8, payload: &[u8]) -> Vec<u8> {
    let mut mask = [0u8; 4];
    rand::rng().fill_bytes(&mut mask);
    let len = payload.len();
    let mut out = Vec::with_capacity(len + 14);
    out.push(0x80 | (opcode & 0x0F));
    if len < 126 {
        out.push(0x80 | (len as u8));
    } else if len < 65536 {
        out.push(0x80 | 126);
        out.extend_from_slice(&(len as u16).to_be_bytes());
    } else {
        out.push(0x80 | 127);
        out.extend_from_slice(&(len as u64).to_be_bytes());
    }
    out.extend_from_slice(&mask);
    for (idx, b) in payload.iter().enumerate() {
        out.push(b ^ mask[idx & 3]);
    }
    out
}

/// 从字节流精确读取一帧 RFC6455 WebSocket 数据（返回 `(fin, opcode, unmasked_payload)`）。
pub async fn read_ws_frame<R: AsyncRead + Unpin>(reader: &mut R) -> Result<(bool, u8, Vec<u8>)> {
    let mut head = [0u8; 2];
    reader.read_exact(&mut head).await?;
    let fin = (head[0] & 0x80) != 0;
    let opcode = head[0] & 0x0F;
    let masked = (head[1] & 0x80) != 0;
    let mut length = (head[1] & 0x7F) as u64;
    if length == 126 {
        let mut ext = [0u8; 2];
        reader.read_exact(&mut ext).await?;
        length = u16::from_be_bytes(ext) as u64;
    } else if length == 127 {
        let mut ext = [0u8; 8];
        reader.read_exact(&mut ext).await?;
        length = u64::from_be_bytes(ext);
    }
    if length > 32 * 1024 * 1024 {
        bail!("WebSocket 帧体积异常超大: {length} bytes");
    }
    let mask = if masked {
        let mut m = [0u8; 4];
        reader.read_exact(&mut m).await?;
        Some(m)
    } else {
        None
    };
    let mut payload = vec![0u8; length as usize];
    if length > 0 {
        reader.read_exact(&mut payload).await?;
    }
    if let Some(m) = mask {
        for (idx, b) in payload.iter_mut().enumerate() {
            *b ^= m[idx & 3];
        }
    }
    Ok((fin, opcode, payload))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Cursor;

    #[tokio::test]
    async fn test_ws_frame_roundtrip_short_and_medium() {
        for payload in [b"hello jsonrpc".to_vec(), vec![b'x'; 2000]] {
            let encoded = encode_ws_client_frame(0x1, &payload);
            let mut cursor = Cursor::new(encoded);
            let (fin, opcode, decoded) = read_ws_frame(&mut cursor).await.unwrap();
            assert!(fin);
            assert_eq!(opcode, 0x1);
            assert_eq!(decoded, payload);
        }
    }

    #[test]
    fn test_classify_ssh_auth_expiry() {
        assert!(matches!(
            classify_ssh_disconnect("Permission denied (gssapi-with-mic,publickey)."),
            TransportErrorKind::AuthExpired(_)
        ));
        assert!(matches!(
            classify_ssh_disconnect("Kerberos ticket expired, please run kinit"),
            TransportErrorKind::AuthExpired(_)
        ));
        assert!(matches!(
            classify_ssh_disconnect("ssh: connect to host devbox port 22: Operation timed out"),
            TransportErrorKind::Disconnected(_)
        ));
    }
}
