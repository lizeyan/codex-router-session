#!/usr/bin/env python3
"""Spike 2B: 在真实 PTY 中启动 codex CLI TUI，实测 MCP Elicitation (mode=form, oneOf + default) 卡片渲染与按键交互。"""

from __future__ import annotations

import fcntl
import json
import os
import pty
import re
import select
import signal
import struct
import subprocess
import sys
import termios
import time
from pathlib import Path
from typing import Any

SPIKE_DIR = Path(__file__).resolve().parent
RESULTS_DIR = SPIKE_DIR / "results"
MCP_SCRIPT = SPIKE_DIR / "spike2_elicit_mcp.py"
WIRE_LOG = RESULTS_DIR / "spike2b_tui_wire.jsonl"

ANSI_RE = re.compile(
    r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]"
)


def strip_ansi(text: str) -> str:
    """清理终端控制序列，保留可读文本用于审计 TUI 卡片内容。"""
    cleaned = ANSI_RE.sub("", text)
    return cleaned.replace("\r", "")


def read_wire_events(path: Path) -> list[dict[str, Any]]:
    """读取 MCP Server 记录的双向 JSON-RPC 报文。"""
    if not path.exists():
        return []
    events = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return events


def run_tui_case(case_name: str, key_sequence: bytes, tool_name: str) -> dict[str, Any]:
    """拉起真实 codex TUI，等待 elicitation/create 出现后抓屏并发送按键序列，返回实测证据。"""
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    if WIRE_LOG.exists():
        WIRE_LOG.unlink()

    master_fd, slave_fd = pty.openpty()
    # 设置 120x40 终端窗口，确保表单选项不被窄屏截断
    winsize = struct.pack("HHHH", 40, 120, 0, 0)
    fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, winsize)

    prompt = (
        f"请立即直接调用 `spike_elicit` 的 `{tool_name}` 工具（不要先问我），"
        "工具返回后简短汇报结果即可。"
    )
    cmd = [
        "codex",
        "--no-alt-screen",
        "--no-daemon",
        "-a",
        "on-request",
        "-s",
        "read-only",
        "-C",
        str(SPIKE_DIR),
        "-c",
        f'mcp_servers.spike_elicit.command="{sys.executable}"',
        "-c",
        f'mcp_servers.spike_elicit.args=["{MCP_SCRIPT}"]',
        "-c",
        f'mcp_servers.spike_elicit.env.SPIKE2_MCP_WIRE_LOG="{WIRE_LOG}"',
        "-c",
        'model_reasoning_effort="low"',
        prompt,
    ]

    env = os.environ.copy()
    env["TERM"] = "xterm-256color"
    env["COLUMNS"] = "120"
    env["LINES"] = "40"

    proc = subprocess.Popen(
        cmd,
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        env=env,
        close_fds=True,
        start_new_session=True,
    )
    os.close(slave_fd)

    raw_chunks: list[bytes] = []
    elicit_seen_at: float | None = None
    keys_sent = False
    card_snapshot = ""
    elicit_response: dict[str, Any] | None = None
    t0 = time.time()
    timeout_sec = 75.0

    try:
        while time.time() - t0 < timeout_sec:
            rlist, _, _ = select.select([master_fd], [], [], 0.15)
            if rlist:
                try:
                    data = os.read(master_fd, 8192)
                    if data:
                        raw_chunks.append(data)
                        # 响应 TUI 发出的光标位置查询 (DSR \x1b[6n)，否则部分终端库会等待超时
                        if b"\x1b[6n" in data:
                            os.write(master_fd, b"\x1b[1;1R")
                except OSError:
                    break

            wire = read_wire_events(WIRE_LOG)
            if elicit_seen_at is None:
                for ev in wire:
                    if ev.get("dir") == "server->client" and ev["msg"].get("method") == "elicitation/create":
                        elicit_seen_at = time.time()
                        break

            # 收到 elicitation/create 后等待 2 秒让 TUI 把表单卡片完整绘制到终端
            if elicit_seen_at is not None and not keys_sent and (time.time() - elicit_seen_at >= 2.0):
                card_snapshot = strip_ansi(b"".join(raw_chunks).decode("utf-8", errors="replace"))
                # 分步发送按键，给 TUI 事件循环处理间隔
                for byte_val in key_sequence:
                    os.write(master_fd, bytes([byte_val]))
                    time.sleep(0.25)
                keys_sent = True

            # 检查 MCP Server 是否已收到客户端回传的 elicitation 响应
            if keys_sent:
                for ev in wire:
                    if ev.get("dir") == "client->server" and ev["msg"].get("id") == 100 and "method" not in ev["msg"]:
                        elicit_response = ev["msg"]
                        break
                if elicit_response is not None:
                    # 再收集 2 秒渲染结果后干净退出 TUI
                    time.sleep(2.0)
                    while True:
                        r2, _, _ = select.select([master_fd], [], [], 0.1)
                        if not r2:
                            break
                        try:
                            more = os.read(master_fd, 8192)
                            if not more:
                                break
                            raw_chunks.append(more)
                        except OSError:
                            break
                    break

            if proc.poll() is not None:
                break
    finally:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except Exception:
            pass
        try:
            proc.wait(timeout=5)
        except Exception:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception:
                pass
        try:
            os.close(master_fd)
        except Exception:
            pass

    full_text = strip_ansi(b"".join(raw_chunks).decode("utf-8", errors="replace"))
    wire = read_wire_events(WIRE_LOG)
    return {
        "case": case_name,
        "tool": tool_name,
        "elapsed_sec": round(time.time() - t0, 2),
        "elicitation_triggered": elicit_seen_at is not None,
        "keys_sent": keys_sent,
        "elicitation_response": elicit_response,
        "card_snapshot_tail": card_snapshot[-3500:],
        "full_output_tail": full_text[-3500:],
        "wire_events_count": len(wire),
    }


def main() -> None:
    """依次在 CLI TUI 中实测默认确认 (Enter) 与取消 (Esc) 行为。"""
    results = []
    # 用例 1：带标题 oneOf + default，直接回车测试是否支持默认选项并成功 accept
    # 注意表单有 2 个字段 (strategy + 可选 note)，先发 2 次 Enter 观察行为
    r1 = run_tui_case("tui_titled_oneOf_enter_default", b"\r\r", "spike_confirm_titled")
    results.append(r1)
    print("[Spike 2B Case 1] triggered=", r1["elicitation_triggered"], "resp=", r1["elicitation_response"])
    print("--- CARD SNAPSHOT (Case 1) ---")
    print(r1["card_snapshot_tail"][-1800:])

    # 用例 2：带标题 oneOf，按 Esc 测试取消返回码（cancel vs decline）
    r2 = run_tui_case("tui_titled_oneOf_esc_cancel", b"\x1b", "spike_confirm_titled")
    results.append(r2)
    print("[Spike 2B Case 2] triggered=", r2["elicitation_triggered"], "resp=", r2["elicitation_response"])

    out_path = RESULTS_DIR / "spike2b_tui_render.json"
    out_path.write_text(json.dumps({"spike": "spike2b_tui_render", "cases": results}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[Spike 2B] Saved to {out_path}")


if __name__ == "__main__":
    main()
