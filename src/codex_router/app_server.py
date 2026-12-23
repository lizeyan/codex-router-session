"""面向本地共享 codex app-server（Unix Socket WebSocket JSON-RPC 2.0）的生产客户端。

设计要点：
1. 仅使用 Python 标准库实现 RFC6455 客户端握手、帧掩码、分片重组与 Ping/Pong 保活，零外部依赖。
2. 支持注册异步 notification_handler 实时消费全局广播（thread/started、thread/status/changed、
   thread/name/updated、thread/readState/changed），无需对业务会话调用 thread/resume。
3. 所有待响应 RPC 请求按 id 隔离在独立队列中，连接异常关闭时会主动唤醒所有阻塞调用方避免死等。
"""

from __future__ import annotations

import base64
import json
import logging
import os
import queue
import socket
import struct
import threading
import time
from typing import Any, Callable, Optional

LOGGER = logging.getLogger(__name__)


class RpcError(RuntimeError):
    """JSON-RPC 服务端返回 error 字段时抛出的异常。"""

    def __init__(self, method: str, error: dict[str, Any]) -> None:
        super().__init__(
            f"RPC {method} failed: {json.dumps(error, ensure_ascii=False)}"
        )
        self.method = method
        self.error = error


class AppServerClient:
    """线程安全的本地 codex app-server WebSocket JSON-RPC 2.0 客户端。"""

    def __init__(
        self,
        sock_path: str,
        client_name: str = "codex-router-daemon",
        experimental_api: bool = True,
        notification_handler: Optional[Callable[[dict[str, Any]], None]] = None,
        server_request_handler: Optional[Callable[[dict[str, Any]], None]] = None,
        max_notification_buffer: int = 500,
    ) -> None:
        self.sock_path = sock_path
        self.client_name = client_name
        self.experimental_api = experimental_api
        self._notification_handler = notification_handler
        self._server_request_handler = server_request_handler
        self._max_notification_buffer = max_notification_buffer

        self._sock: Optional[socket.socket] = None
        self._send_lock = threading.Lock()
        self._id_lock = threading.Lock()
        self._next_id = 1
        self._pending: dict[int, queue.Queue[dict[str, Any]]] = {}
        self._pending_lock = threading.Lock()
        self._closed = threading.Event()
        self._reader_thread: Optional[threading.Thread] = None

        # 仅保留有限长度的环形通知缓冲，避免常驻 Daemon 运行数天后内存无限增长
        self._notifications: list[dict[str, Any]] = []
        self._notif_seq = 0
        self._events_lock = threading.Lock()
        self._event_cond = threading.Condition(self._events_lock)

    @property
    def is_connected(self) -> bool:
        """返回当前连接是否仍处于活跃可用状态。"""
        return self._sock is not None and not self._closed.is_set()

    def set_notification_handler(
        self, handler: Optional[Callable[[dict[str, Any]], None]]
    ) -> None:
        """动态注册或替换服务端广播通知回调。"""
        self._notification_handler = handler

    def set_server_request_handler(
        self, handler: Optional[Callable[[dict[str, Any]], None]]
    ) -> None:
        """动态注册或替换服务端反向请求（ServerRequest）回调。"""
        self._server_request_handler = handler

    def connect(self, timeout: float = 15.0) -> dict[str, Any]:
        """建立 Unix Socket 连接、完成 RFC6455 握手并完成 JSON-RPC initialize。"""
        self._closed.clear()
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect(self.sock_path)
        # 握手完成后切回阻塞读模式，由读线程常驻监听服务端推送帧
        self._sock = sock

        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        handshake = (
            "GET / HTTP/1.1\r\n"
            "Host: localhost\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        ).encode("ascii")
        sock.sendall(handshake)

        # 逐字节读完 HTTP 101 头部，避免吞掉紧随其后的首帧 WebSocket 数据
        header_buf = bytearray()
        while b"\r\n\r\n" not in header_buf:
            chunk = sock.recv(1)
            if not chunk:
                raise ConnectionError("WebSocket 握手在读取响应头前被远端关闭")
            header_buf.extend(chunk)
        status_line = header_buf.split(b"\r\n", 1)[0].decode("latin1")
        if "101" not in status_line:
            raise ConnectionError(f"WebSocket 握手失败: {status_line}")

        sock.settimeout(None)
        self._reader_thread = threading.Thread(
            target=self._reader_loop,
            name=f"app-server-reader-{self.client_name}",
            daemon=True,
        )
        self._reader_thread.start()

        init_result = self.request(
            "initialize",
            {
                "clientInfo": {
                    "name": self.client_name,
                    "title": f"Codex Router ({self.client_name})",
                    "version": "0.1.0",
                },
                "capabilities": {
                    "experimentalApi": self.experimental_api,
                    "requestAttestation": False,
                },
            },
            timeout=timeout,
        )
        self.notify("initialized", {})
        return init_result

    def close(self) -> None:
        """优雅关闭 WebSocket 连接并唤醒全部等待中的请求。"""
        if self._closed.is_set():
            return
        self._closed.set()
        try:
            if self._sock is not None:
                self._send_frame(0x8, b"")
        except Exception:
            pass
        if self._sock is not None:
            try:
                self._sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None
        self._fail_all_pending("connection closed")

    def _fail_all_pending(self, reason: str) -> None:
        """在连接关闭或异常中断时通知所有阻塞等待的 RPC 调用方。"""
        with self._pending_lock:
            for pending_queue in self._pending.values():
                try:
                    pending_queue.put_nowait(
                        {"error": {"code": -32000, "message": reason}}
                    )
                except queue.Full:
                    pass

    def _recv_exact(self, num_bytes: int) -> bytes:
        """精确读取指定字节数，遇到 EOF 立即抛出 ConnectionError。"""
        sock = self._sock
        if sock is None:
            raise ConnectionError("socket is not connected")
        buf = bytearray()
        while len(buf) < num_bytes:
            chunk = sock.recv(num_bytes - len(buf))
            if not chunk:
                raise ConnectionError("socket closed during recv")
            buf.extend(chunk)
        return bytes(buf)

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        """按 RFC6455 发送带 4 字节掩码的 WebSocket 帧。"""
        sock = self._sock
        if sock is None:
            raise ConnectionError("socket is not connected")
        mask_key = os.urandom(4)
        length = len(payload)
        header = bytearray()
        header.append(0x80 | (opcode & 0x0F))
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask_key)
        masked = bytes(byte ^ mask_key[idx & 3] for idx, byte in enumerate(payload))
        with self._send_lock:
            sock.sendall(bytes(header) + masked)

    def _send_json(self, obj: dict[str, Any]) -> None:
        """序列化对象并以 WebSocket 文本帧发出。"""
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send_frame(0x1, raw)

    def _read_message(self) -> Optional[str]:
        """读取并重组一条完整文本消息，自动回复 Ping 维持长连接。"""
        fragments: list[bytes] = []
        while not self._closed.is_set():
            head = self._recv_exact(2)
            fin = (head[0] & 0x80) != 0
            opcode = head[0] & 0x0F
            masked = (head[1] & 0x80) != 0
            length = head[1] & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask_key = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(length) if length else b""
            if masked:
                payload = bytes(
                    byte ^ mask_key[idx & 3] for idx, byte in enumerate(payload)
                )
            if opcode == 0x8:
                return None
            if opcode == 0x9:
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:
                continue
            if opcode in (0x1, 0x0):
                fragments.append(payload)
                if fin:
                    return b"".join(fragments).decode("utf-8")
        return None

    def _reader_loop(self) -> None:
        """后台读循环：分发 Response 至对应请求队列，分发 Notification 至缓冲与回调。"""
        try:
            while not self._closed.is_set():
                text = self._read_message()
                if text is None:
                    break
                msg = json.loads(text)
                has_id = "id" in msg and msg["id"] is not None
                has_method = "method" in msg

                if has_id and not has_method:
                    req_id = msg["id"]
                    with self._pending_lock:
                        pending_queue = self._pending.get(req_id)
                    if pending_queue is not None:
                        pending_queue.put(msg)
                    continue

                if has_id and has_method:
                    # 服务端反向请求（例如 item/tool/call）；严禁在回调内同步调用 self.request() 以免读线程死锁
                    req_handler = self._server_request_handler
                    if req_handler is not None:
                        try:
                            req_handler(msg)
                        except Exception:
                            LOGGER.exception("处理 app-server ServerRequest 时发生未捕获异常")
                    continue

                if has_method and not has_id:
                    with self._event_cond:
                        self._notif_seq += 1
                        record = {
                            "seq": self._notif_seq,
                            "ts": time.time(),
                            "msg": msg,
                        }
                        self._notifications.append(record)
                        if len(self._notifications) > self._max_notification_buffer:
                            overflow = (
                                len(self._notifications) - self._max_notification_buffer
                            )
                            del self._notifications[:overflow]
                        self._event_cond.notify_all()
                    handler = self._notification_handler
                    if handler is not None:
                        try:
                            handler(msg)
                        except Exception:
                            LOGGER.exception("处理 app-server 通知时发生未捕获异常")
                    continue
        except Exception as exc:
            if not self._closed.is_set():
                LOGGER.warning("app-server WebSocket 读循环异常断开: %s", exc)
        finally:
            self._closed.set()
            self._fail_all_pending("connection closed")
            with self._event_cond:
                self._event_cond.notify_all()

    def request(
        self, method: str, params: Any = None, timeout: float = 30.0
    ) -> Any:
        """发送 JSON-RPC 请求并阻塞等待服务端返回。"""
        if self._closed.is_set():
            raise ConnectionError("app-server client is closed")
        with self._id_lock:
            req_id = self._next_id
            self._next_id += 1

        resp_queue: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
        with self._pending_lock:
            self._pending[req_id] = resp_queue

        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            payload["params"] = params

        try:
            self._send_json(payload)
            msg = resp_queue.get(timeout=timeout)
        finally:
            with self._pending_lock:
                self._pending.pop(req_id, None)

        if "error" in msg and msg["error"] is not None:
            raise RpcError(method, msg["error"])
        return msg.get("result")

    def notify(self, method: str, params: Any = None) -> None:
        """发送 JSON-RPC 单向通知。"""
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        self._send_json(payload)

    def respond_server_request(self, request_id: Any, result: dict[str, Any]) -> None:
        """回复 app-server 发来的 JSON-RPC ServerRequest（线程安全，供保活定时器回包使用）。"""
        if self._closed.is_set():
            raise ConnectionError("app-server client is closed")
        self._send_json(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": result,
            }
        )

    def notification_watermark(self) -> int:
        """返回当前通知序号水位，用于等待后续产生的特定事件。"""
        with self._events_lock:
            return self._notif_seq

    def notifications_since(self, watermark: int) -> list[dict[str, Any]]:
        """返回序号大于 watermark 的所有缓冲通知副本。"""
        with self._events_lock:
            return [rec["msg"] for rec in self._notifications if rec["seq"] > watermark]

    def wait_for_notification(
        self,
        predicate: Callable[[dict[str, Any]], bool],
        timeout: float = 30.0,
        since_watermark: int = 0,
    ) -> Optional[dict[str, Any]]:
        """阻塞等待满足断言的通知到达；超时或连接关闭时返回 None。"""
        deadline = time.time() + timeout
        cursor_seq = since_watermark
        with self._event_cond:
            while True:
                for rec in self._notifications:
                    if rec["seq"] <= cursor_seq:
                        continue
                    cursor_seq = rec["seq"]
                    if predicate(rec["msg"]):
                        return rec["msg"]
                if self._closed.is_set():
                    return None
                remaining = deadline - time.time()
                if remaining <= 0:
                    return None
                self._event_cond.wait(timeout=remaining)
