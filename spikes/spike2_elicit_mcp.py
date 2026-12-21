#!/usr/bin/env python3
"""Spike 2 专用最小 stdio MCP Server (2025-11-25)，用于真机实测 elicitation/create (mode=form)。"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any

WIRE_LOG = Path(
    os.environ.get(
        "SPIKE2_MCP_WIRE_LOG",
        str(Path(__file__).resolve().parent / "results" / "spike2_mcp_wire.jsonl"),
    )
)


def log_wire(direction: str, payload: dict[str, Any]) -> None:
    """把双向 MCP JSON-RPC 原始报文追加落盘，作为协议级实测证据。"""
    WIRE_LOG.parent.mkdir(parents=True, exist_ok=True)
    entry = {"ts": round(time.time(), 3), "dir": direction, "msg": payload}
    with WIRE_LOG.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def send_msg(payload: dict[str, Any]) -> None:
    """按 MCP stdio 规范以换行分隔的 JSON-RPC 2.0 写入 stdout 并立即 flush。"""
    log_wire("server->client", payload)
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def read_msg() -> dict[str, Any] | None:
    """从 stdin 读取一行 JSON-RPC 消息；遇到 EOF 返回 None。"""
    while True:
        line = sys.stdin.readline()
        if not line:
            return None
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        log_wire("client->server", msg)
        return msg


TOOLS = [
    {
        "name": "spike_confirm_busy_dispatch",
        "description": (
            "发起生产校准版【单字段】MCP Elicitation 忙态确认卡片（仅 strategy 单选 oneOf + default），"
            "避免多字段字母序重排，支持一键确认。"
        ),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "summary": {
                    "type": "string",
                    "description": "展示给用户的忙态研判摘要",
                }
            },
            "required": [],
        },
    },
    {
        "name": "spike_confirm_titled",
        "description": (
            "发起一个带标题单选枚举(oneOf + default)的 MCP Elicitation 表单确认，"
            "用于模拟 Codex Router 忙态派发策略确认卡片。"
        ),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "summary": {
                    "type": "string",
                    "description": "展示给用户的忙态研判摘要",
                }
            },
            "required": [],
        },
    },
    {
        "name": "spike_confirm_untitled",
        "description": (
            "发起一个普通单选枚举(enum + default)的 MCP Elicitation 表单确认，"
            "用于对比无标题枚举在客户端的渲染表现。"
        ),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {},
            "required": [],
        },
    },
]


def build_elicitation_params(tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
    """按工具名构造标准 MCP 2025-11-25 form elicitation 参数。"""
    summary = args.get("summary") or "目标会话正忙于修改仓库，新任务涉及独立代码改动，建议新建 Git worktree 分叉执行。"
    if tool_name == "spike_confirm_busy_dispatch":
        # 生产校准版：仅保留单字段 strategy，避免 app-server 按键名字母序重排把可选备注顶到 Field 1/2
        return {
            "mode": "form",
            "message": f"[Codex Router 忙态确认] {summary}",
            "requestedSchema": {
                "type": "object",
                "properties": {
                    "strategy": {
                        "type": "string",
                        "title": "请选择忙态派发策略",
                        "description": "已按语义研判预选推荐动作，确认后立即执行",
                        "oneOf": [
                            {"const": "fork_worktree", "title": "[推荐] 新建 Worktree 分叉（fork）— 并行隔离改代码"},
                            {"const": "steer", "title": "中途引导当前会话（steer）— 调整进行中的方向"},
                            {"const": "queue", "title": "末尾排队等待（queue）— 等当前回合结束顺序执行"},
                            {"const": "interrupt", "title": "中断并重做（interrupt）— 立刻停止当前任务"},
                        ],
                        "default": "fork_worktree",
                    }
                },
                "required": ["strategy"],
            },
        }
    if tool_name == "spike_confirm_titled":
        return {
            "mode": "form",
            "message": f"[Codex Router 忙态确认] {summary}",
            "requestedSchema": {
                "type": "object",
                "properties": {
                    "strategy": {
                        "type": "string",
                        "title": "派发策略",
                        "description": "已按语义研判预选推荐动作",
                        "oneOf": [
                            {"const": "fork_worktree", "title": "新建 Worktree 分叉（推荐）"},
                            {"const": "steer", "title": "中途引导当前会话（steer）"},
                            {"const": "queue", "title": "排队等待当前任务结束（queue）"},
                            {"const": "interrupt", "title": "打断当前任务重来（interrupt）"},
                        ],
                        "default": "fork_worktree",
                    },
                    "note": {
                        "type": "string",
                        "title": "补充说明（可选）",
                        "description": "可选附带给目标会话的额外指令",
                    },
                },
                "required": ["strategy"],
            },
        }
    return {
        "mode": "form",
        "message": f"[Codex Router 简单枚举测试] {summary}",
        "requestedSchema": {
            "type": "object",
            "properties": {
                "strategy": {
                    "type": "string",
                    "title": "选择策略",
                    "enum": ["fork_worktree", "steer", "queue", "interrupt"],
                    "default": "fork_worktree",
                }
            },
            "required": ["strategy"],
        },
    }


def main() -> None:
    """运行最小 MCP stdio 主循环；处理 tools/call 时同步发起 server->client elicitation/create。"""
    next_server_req_id = 100

    while True:
        msg = read_msg()
        if msg is None:
            break
        method = msg.get("method")
        req_id = msg.get("id")

        if method == "initialize":
            client_proto = msg.get("params", {}).get("protocolVersion", "2025-11-25")
            send_msg(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": client_proto,
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "spike-elicit-mcp", "version": "0.1.0"},
                    },
                }
            )
            continue

        if method == "notifications/initialized":
            continue

        if method == "ping":
            send_msg({"jsonrpc": "2.0", "id": req_id, "result": {}})
            continue

        if method == "tools/list":
            send_msg({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
            continue

        if method == "tools/call":
            params = msg.get("params", {})
            tool_name = params.get("name", "")
            args = params.get("arguments") or {}
            if tool_name not in ("spike_confirm_busy_dispatch", "spike_confirm_titled", "spike_confirm_untitled"):
                send_msg(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32601, "message": f"Unknown tool: {tool_name}"},
                    }
                )
                continue

            # 反向发起 elicitation/create，并等待客户端把结果回传给 MCP server
            elicit_id = next_server_req_id
            next_server_req_id += 1
            send_msg(
                {
                    "jsonrpc": "2.0",
                    "id": elicit_id,
                    "method": "elicitation/create",
                    "params": build_elicitation_params(tool_name, args),
                }
            )

            elicit_resp: dict[str, Any] | None = None
            while True:
                inner = read_msg()
                if inner is None:
                    return
                if inner.get("id") == elicit_id and "method" not in inner:
                    elicit_resp = inner
                    break
                # 若等待期间客户端发来 ping 或 cancel 通知，保证协议不卡死
                if inner.get("method") == "ping" and "id" in inner:
                    send_msg({"jsonrpc": "2.0", "id": inner["id"], "result": {}})

            tool_result = {
                "elicitation_response": elicit_resp,
                "tool": tool_name,
            }
            send_msg(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(tool_result, ensure_ascii=False),
                            }
                        ],
                        "isError": False,
                    },
                }
            )
            continue

        if req_id is not None:
            send_msg(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unsupported method: {method}"},
                }
            )


if __name__ == "__main__":
    main()
