#!/usr/bin/env python3
"""面向本地 Codex app-server Unix Socket (WebSocket JSON-RPC 2.0) 的轻量验证客户端。"""

from __future__ import annotations

import base64
import json
import os
import queue
import socket
import struct
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

DEFAULT_SOCK_PATH = os.path.expanduser(
    "~/.codex/app-server-control/app-server-control.sock"
)


class RpcError(RuntimeError):
    """JSON-RPC 返回 error 字段时抛出的异常。"""

    def __init__(self, method: str, error: dict[str, Any]) -> None:
        super().__init__(f"RPC {method} failed: {json.dumps(error, ensure_ascii=False)}")
        self.method = method
        self.error = error


class AppServerClient:
    """基于标准库实现的 Unix Socket WebSocket JSON-RPC 客户端，避免外部依赖。"""

    def __init__(
        self,
        sock_path: str = DEFAULT_SOCK_PATH,
        client_name: str = "codex-router-spike",
        experimental_api: bool = True,
        extensions: Optional[dict[str, Any]] = None,
    ) -> None:
        self.sock_path = sock_path
        self.client_name = client_name
        self.experimental_api = experimental_api
        self.extensions = extensions
        self._sock: Optional[socket.socket] = None
        self._send_lock = threading.Lock()
        self._id_lock = threading.Lock()
        self._next_id = 1
        self._pending: dict[int, queue.Queue[dict[str, Any]]] = {}
        self._pending_lock = threading.Lock()
        self._closed = threading.Event()
        self._reader_thread: Optional[threading.Thread] = None

        # 记录完整事件流，方便事后审计通知顺序与字段结构
        self.notifications: list[dict[str, Any]] = []
        self.server_requests: list[dict[str, Any]] = []
        self._events_lock = threading.Lock()
        self._event_cond = threading.Condition(self._events_lock)
        self._server_request_handler: Optional[Callable[[dict[str, Any]], None]] = None

    def set_server_request_handler(
        self, handler: Optional[Callable[[dict[str, Any]], None]]
    ) -> None:
        """注册 ServerRequest 回调，用于在后台及时响应审批或 Elicitation 请求。"""
        self._server_request_handler = handler

    def connect(self) -> dict[str, Any]:
        """建立 Unix Socket 连接、完成 RFC6455 WebSocket 握手并执行 JSON-RPC initialize。"""
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.connect(self.sock_path)
        self._sock = sock

        # RFC6455 客户端握手；app-server 在 Unix Socket 上暴露标准 WebSocket 端点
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

        # 逐字节读取 HTTP 101 响应头，避免把紧随其后的 WebSocket 帧吞进缓冲区
        header_buf = bytearray()
        while b"\r\n\r\n" not in header_buf:
            chunk = sock.recv(1)
            if not chunk:
                raise ConnectionError("WebSocket handshake closed before header end")
            header_buf.extend(chunk)
        status_line = header_buf.split(b"\r\n", 1)[0].decode("latin1")
        if "101" not in status_line:
            raise ConnectionError(f"WebSocket handshake failed: {status_line}")

        self._reader_thread = threading.Thread(
            target=self._reader_loop, name=f"ws-reader-{self.client_name}", daemon=True
        )
        self._reader_thread.start()

        capabilities: dict[str, Any] = {
            "experimentalApi": self.experimental_api,
            "requestAttestation": False,
        }
        if self.extensions is not None:
            capabilities["extensions"] = self.extensions

        init_result = self.request(
            "initialize",
            {
                "clientInfo": {
                    "name": self.client_name,
                    "title": f"Spike ({self.client_name})",
                    "version": "0.1.0",
                },
                "capabilities": capabilities,
            },
            timeout=15.0,
        )
        # 按 JSON-RPC / Codex 约定发送 initialized 通知
        self.notify("initialized", {})
        return init_result

    def close(self) -> None:
        """优雅关闭 WebSocket 与底层 Unix Socket。"""
        if self._closed.is_set():
            return
        self._closed.set()
        try:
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

    def _recv_exact(self, num_bytes: int) -> bytes:
        """从 socket 精确读取指定字节数，遇到 EOF 抛出 ConnectionError。"""
        assert self._sock is not None
        buf = bytearray()
        while len(buf) < num_bytes:
            chunk = self._sock.recv(num_bytes - len(buf))
            if not chunk:
                raise ConnectionError("Socket closed during recv")
            buf.extend(chunk)
        return bytes(buf)

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        """按 RFC6455 发送带客户端掩码的 WebSocket 帧（客户端到服务端帧必须加掩码）。"""
        assert self._sock is not None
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
            self._sock.sendall(bytes(header) + masked)

    def _send_json(self, obj: dict[str, Any]) -> None:
        """序列化 JSON 对象并以 WebSocket 文本帧发送。"""
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send_frame(0x1, data)

    def _read_message(self) -> Optional[str]:
        """读取并重组一条完整的 WebSocket 文本消息，自动回复 Ping 帧。"""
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

            if opcode == 0x8:  # Close
                return None
            if opcode == 0x9:  # Ping -> 回复 Pong 保持长连接活跃
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:  # Pong
                continue
            if opcode in (0x1, 0x0):
                fragments.append(payload)
                if fin:
                    return b"".join(fragments).decode("utf-8")
        return None

    def _reader_loop(self) -> None:
        """后台循环读取服务端消息并分发至响应队列、通知缓冲或 ServerRequest 回调。"""
        try:
            while not self._closed.is_set():
                text = self._read_message()
                if text is None:
                    break
                msg = json.loads(text)
                now = time.time()

                # 区分三类 JSON-RPC 消息：Response / ServerRequest / ServerNotification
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
                    record = {"ts": now, "msg": msg}
                    with self._event_cond:
                        self.server_requests.append(record)
                        self._event_cond.notify_all()
                    if self._server_request_handler is not None:
                        # 单独起线程避免回调内调用 RPC 或等待时阻塞读循环
                        threading.Thread(
                            target=self._server_request_handler,
                            args=(msg,),
                            daemon=True,
                        ).start()
                    continue

                if has_method:
                    record = {"ts": now, "msg": msg}
                    with self._event_cond:
                        self.notifications.append(record)
                        self._event_cond.notify_all()
        except Exception as exc:
            if not self._closed.is_set():
                with self._event_cond:
                    self.notifications.append(
                        {
                            "ts": time.time(),
                            "msg": {
                                "method": "_client_error",
                                "params": {"error": str(exc)},
                            },
                        }
                    )
                    self._event_cond.notify_all()
        finally:
            self._closed.set()
            with self._pending_lock:
                for pending_queue in self._pending.values():
                    pending_queue.put(
                        {"error": {"code": -32000, "message": "connection closed"}}
                    )

    def request(
        self, method: str, params: Any = None, timeout: float = 30.0
    ) -> Any:
        """发送 JSON-RPC 请求并同步等待结果。"""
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
        """发送无需响应的 JSON-RPC 通知。"""
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        self._send_json(payload)

    def respond_server_request(
        self,
        req_id: Any,
        result: Any = None,
        error: Optional[dict[str, Any]] = None,
    ) -> None:
        """响应服务端发来的 ServerRequest（如 elicitation/approval）。"""
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id}
        if error is not None:
            payload["error"] = error
        else:
            payload["result"] = result
        self._send_json(payload)

    def wait_for_notification(
        self,
        predicate: Callable[[dict[str, Any]], bool],
        timeout: float = 30.0,
        start_index: int = 0,
    ) -> Optional[dict[str, Any]]:
        """阻塞等待满足条件的通知出现，返回匹配的通知记录。"""
        deadline = time.time() + timeout
        idx = start_index
        with self._event_cond:
            while True:
                while idx < len(self.notifications):
                    rec = self.notifications[idx]
                    idx += 1
                    if predicate(rec["msg"]):
                        return rec
                remaining = deadline - time.time()
                if remaining <= 0:
                    return None
                self._event_cond.wait(timeout=remaining)

    def wait_for_server_request(
        self,
        predicate: Callable[[dict[str, Any]], bool],
        timeout: float = 30.0,
        start_index: int = 0,
    ) -> Optional[dict[str, Any]]:
        """阻塞等待满足条件的 ServerRequest 出现。"""
        deadline = time.time() + timeout
        idx = start_index
        with self._event_cond:
            while True:
                while idx < len(self.server_requests):
                    rec = self.server_requests[idx]
                    idx += 1
                    if predicate(rec["msg"]):
                        return rec
                remaining = deadline - time.time()
                if remaining <= 0:
                    return None
                self._event_cond.wait(timeout=remaining)

    def snapshot_counts(self) -> tuple[int, int]:
        """返回当前已收到的 (notifications, server_requests) 数量，便于后续增量过滤。"""
        with self._events_lock:
            return len(self.notifications), len(self.server_requests)


if __name__ == "__main__":
    client = AppServerClient(client_name="spike-smoke")
    try:
        init_res = client.connect()
        print("INIT:", json.dumps(init_res, ensure_ascii=False))
        loaded = client.request("thread/loaded/list", {})
        print("LOADED_COUNT:", len(loaded.get("data", [])))
        hooks = client.request("hooks/list", {"cwds": [str(Path.cwd())]})
        print("HOOKS_LIST:", json.dumps(hooks, ensure_ascii=False)[:1500])
    finally:
        client.close()
