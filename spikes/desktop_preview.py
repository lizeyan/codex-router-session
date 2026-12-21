#!/usr/bin/env python3
"""在本地共享 codex app-server 上创建/清理 [SPIKE-DESKTOP-PREVIEW] 临时验收会话。

用于让用户在 Mac 侧 Codex Desktop 上目视验收两项真实效果：
1. Daemon 通过 turn/start(turnTrigger="router_proactive_push") 触发的未读红点与推送气泡观感；
2. 生产校准版单字段 MCP Elicitation (mode="form", oneOf + default) 交互卡片样式。
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

from app_server_client import AppServerClient

SPIKE_DIR = Path(__file__).resolve().parent
MCP_SCRIPT = SPIKE_DIR / "spike2_elicit_mcp.py"
PREVIEW_WIRE_LOG = SPIKE_DIR / "results" / "desktop_preview_mcp_wire.jsonl"

PREVIEW_DEVELOPER_INSTRUCTIONS = """你是 Codex Router 桌面端目视验收临时会话（[SPIKE-DESKTOP-PREVIEW]）。
请严格遵守以下两条规则：
1. 当收到以「🔔 [Router 推送」开头的合成触发消息时，不调用任何工具，直接用简洁清晰的中文分条渲染主动推送摘要卡片（每条包含严重级别、会话名、核心原因与建议动作），并在末尾用一行小提示告知用户：如需验收原生 MCP Elicitation 忙态确认卡片，直接回复「触发确认卡片」即可。
2. 当用户回复「触发确认卡片」（或要求测试 Elicitation / 确认卡片 / 忙态派发确认）时，不要先用文字询问，立刻直接调用 MCP 工具 `router_preview_elicit.spike_confirm_busy_dispatch`（传入简短忙态研判 summary）；工具返回后，只用 2-3 行简洁回报用户选择的 `action` 与 `strategy`（若返回 `decline` 或 `cancel`，明确说明已收到取消/拒绝并可降级为文本编号确认）。"""


def create_preview_session() -> dict[str, Any]:
    """创建 [SPIKE-DESKTOP-PREVIEW] 并由独立 Daemon 连接发起一次主动推送以点亮未读标记。"""
    PREVIEW_WIRE_LOG.parent.mkdir(parents=True, exist_ok=True)

    creator = AppServerClient(client_name="spike-preview-creator")
    daemon = AppServerClient(client_name="spike-preview-daemon")
    try:
        creator.connect()
        daemon.connect()

        c_idx, _ = creator.snapshot_counts()
        # 强制锁定 approvalPolicy="on-request"，确保 MCP Elicitation 卡片不会被静默 decline
        start_resp = creator.request(
            "thread/start",
            {
                "cwd": str(SPIKE_DIR),
                "sandbox": "read-only",
                "approvalPolicy": "on-request",
                "ephemeral": False,
                "developerInstructions": PREVIEW_DEVELOPER_INSTRUCTIONS,
                "config": {
                    "mcp_servers.router_preview_elicit.command": sys.executable,
                    "mcp_servers.router_preview_elicit.args": [str(MCP_SCRIPT)],
                    "mcp_servers.router_preview_elicit.env": {
                        "SPIKE2_MCP_WIRE_LOG": str(PREVIEW_WIRE_LOG)
                    },
                },
            },
        )
        thread_id = start_resp["thread"]["id"]
        creator.request(
            "thread/name/set",
            {"threadId": thread_id, "name": "[SPIKE-DESKTOP-PREVIEW] Router 推送与确认卡片验收"},
        )

        # 等待临时注入的 spike_elicit MCP 启动完成（或已复用热连接）
        mcp_notif = creator.wait_for_notification(
            lambda m: m.get("method") == "mcpServer/startupStatus/updated"
            and m.get("params", {}).get("threadId") == thread_id
            and m.get("params", {}).get("name") == "router_preview_elicit"
            and m.get("params", {}).get("status") in ("ready", "failed"),
            timeout=10.0,
            start_index=c_idx,
        )

        # 由独立 Daemon 连接发起 turn/start 主动推送（使用校准后的单行极简前缀）
        d_idx, _ = daemon.snapshot_counts()
        push_text = "🔔 [Router 推送 · 2 条] P0 docs-refactor 上下文超限；P1 hpa-autoscaler-fix 审批超时 6m"
        push_resp = daemon.request(
            "turn/start",
            {
                "threadId": thread_id,
                "turnTrigger": "router_proactive_push",
                "input": [{"type": "text", "text": push_text, "text_elements": []}],
                "effort": "low",
            },
        )
        push_turn_id = push_resp["turn"]["id"]

        done = creator.wait_for_notification(
            lambda m: m.get("method") == "turn/completed"
            and m.get("params", {}).get("threadId") == thread_id
            and m.get("params", {}).get("turn", {}).get("id") == push_turn_id,
            timeout=45.0,
            start_index=c_idx,
        )
        time.sleep(0.4)

        read_states = [
            rec["msg"]["params"]["readState"]
            for rec in daemon.notifications[d_idx:]
            if rec["msg"].get("method") == "thread/readState/changed"
            and rec["msg"].get("params", {}).get("threadId") == thread_id
        ]
        items_resp = creator.request(
            "thread/items/list",
            {"threadId": thread_id, "turnId": push_turn_id, "limit": 20},
        )
        agent_reply = "\n".join(
            e.get("item", e).get("text", "")
            for e in items_resp.get("data", [])
            if e.get("item", e).get("type") == "agentMessage"
        )

        result = {
            "thread_id": thread_id,
            "name": "[SPIKE-DESKTOP-PREVIEW] Router 推送与确认卡片验收",
            "mcp_startup": mcp_notif["msg"]["params"] if mcp_notif else "reused_or_cached",
            "push_turn_id": push_turn_id,
            "push_status": done["msg"]["params"]["turn"]["status"] if done else None,
            "latest_readState": read_states[-1] if read_states else None,
            "agent_reply_preview": agent_reply,
        }
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return result
    finally:
        creator.close()
        daemon.close()


def delete_preview_session(thread_id: str) -> None:
    """按 thread_id 清理临时验收会话（给足 35s 超时匹配服务端约 15s 的实际删除耗时）。"""
    client = AppServerClient(client_name="spike-preview-cleanup")
    try:
        client.connect()
        try:
            client.request("thread/unsubscribe", {"threadId": thread_id}, timeout=5.0)
        except Exception:
            pass
        res = client.request("thread/delete", {"threadId": thread_id}, timeout=35.0)
        print(json.dumps({"thread_id": thread_id, "deleted": True, "res": res}, ensure_ascii=False))
    finally:
        client.close()


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "delete" and len(sys.argv) == 3:
        delete_preview_session(sys.argv[2])
    else:
        create_preview_session()
