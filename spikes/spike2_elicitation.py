#!/usr/bin/env python3
"""Spike 2A: 通过 app-server 真机实测 MCP Elicitation (mode=form) 协议链路与返回码。"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

from app_server_client import AppServerClient, RpcError

SPIKE_DIR = Path(__file__).resolve().parent
RESULTS_DIR = SPIKE_DIR / "results"
MCP_SCRIPT = SPIKE_DIR / "spike2_elicit_mcp.py"
WIRE_LOG = RESULTS_DIR / "spike2_mcp_wire.jsonl"


def text_input(text: str) -> list[dict[str, Any]]:
    """构造 app-server UserInput 文本载荷。"""
    return [{"type": "text", "text": text, "text_elements": []}]


def cleanup_thread(client: AppServerClient, thread_id: str) -> dict[str, Any]:
    """先退订再删除临时线程，避免残留侧边栏记录。"""
    try:
        client.request("thread/unsubscribe", {"threadId": thread_id}, timeout=5.0)
    except Exception:
        pass
    try:
        client.request("thread/delete", {"threadId": thread_id}, timeout=5.0)
        return {"threadId": thread_id, "deleted": True}
    except Exception as exc:
        return {"threadId": thread_id, "deleted": "async_or_timeout", "err": repr(exc)}


def run_case(
    client: AppServerClient,
    thread_id: str,
    case_name: str,
    prompt: str,
    response_payload: dict[str, Any],
    approval_policy: str,
) -> dict[str, Any]:
    """执行单个 Elicitation 用例并采集 ServerRequest、线程状态变化、resolved 通知及模型最终回复。"""
    notif_idx, req_idx = client.snapshot_counts()
    t0 = time.time()
    turn_resp = client.request(
        "turn/start",
        {
            "threadId": thread_id,
            "input": text_input(prompt),
            "effort": "low",
            "approvalPolicy": approval_policy,
        },
    )
    turn_id = turn_resp["turn"]["id"]

    # 并行观察 server_requests 和 turn/completed，避免 turn 已直接失败却白等 45 秒
    seen_requests: list[dict[str, Any]] = []
    elicitation_msg: dict[str, Any] | None = None
    status_during_wait = None
    resolved_rec = None
    done_rec = None

    deadline = time.time() + 60.0
    cur_req_idx = req_idx
    cur_notif_idx = notif_idx
    while time.time() < deadline:
        # 处理新到的 ServerRequest（可能先有 tool approval 或直接是 elicitation）
        while cur_req_idx < len(client.server_requests):
            rec = client.server_requests[cur_req_idx]
            cur_req_idx += 1
            req_msg = rec["msg"]
            if req_msg.get("params", {}).get("threadId") != thread_id:
                continue
            seen_requests.append({"method": req_msg.get("method"), "id": req_msg.get("id"), "params": req_msg.get("params")})
            if req_msg.get("method") == "mcpServer/elicitation/request":
                # 判断是工具审批包装型 elicitation 还是我们 MCP Server 发出的 form elicitation
                req_params = req_msg.get("params", {})
                if req_params.get("serverName") == "spike_elicit" and req_params.get("mode") == "form" and "strategy" in (req_params.get("requestedSchema", {}).get("properties") or {}):
                    elicitation_msg = req_msg
                    status_during_wait = client.request(
                        "thread/read", {"threadId": thread_id, "includeTurns": False}
                    )["thread"]["status"]
                    client.respond_server_request(req_msg["id"], result=response_payload)
                else:
                    # 若 app-server 用 mcpServer/elicitation/request 包装了 MCP 工具审批，先放行并记录
                    client.respond_server_request(req_msg["id"], result={"action": "accept", "content": None, "_meta": None})

        # 检查 turn/completed 与 serverRequest/resolved
        while cur_notif_idx < len(client.notifications):
            nrec = client.notifications[cur_notif_idx]
            cur_notif_idx += 1
            nmsg = nrec["msg"]
            nparams = nmsg.get("params", {})
            if (
                elicitation_msg is not None
                and nmsg.get("method") == "serverRequest/resolved"
                and nparams.get("requestId") == elicitation_msg["id"]
            ):
                resolved_rec = nrec
            if (
                nmsg.get("method") == "turn/completed"
                and nparams.get("threadId") == thread_id
                and nparams.get("turn", {}).get("id") == turn_id
            ):
                done_rec = nrec

        if done_rec is not None:
            break
        time.sleep(0.05)

    # 收集该 turn 期间的所有 status/changed 与 mcpToolCall 结果
    status_transitions = []
    mcp_tool_items = []
    agent_texts = []
    for rec in client.notifications[notif_idx:]:
        msg = rec["msg"]
        method = msg.get("method")
        params = msg.get("params", {})
        if params.get("threadId") != thread_id:
            continue
        if method == "thread/status/changed":
            status_transitions.append(params.get("status"))
        elif method == "item/completed":
            item = params.get("item", {})
            if item.get("type") == "mcpToolCall":
                mcp_tool_items.append(
                    {
                        "server": item.get("server"),
                        "tool": item.get("tool"),
                        "status": item.get("status"),
                        "result": item.get("result"),
                        "error": item.get("error"),
                    }
                )
            elif item.get("type") == "agentMessage":
                agent_texts.append(item.get("text", ""))

    return {
        "case": case_name,
        "approval_policy": approval_policy,
        "elapsed_sec": round(time.time() - t0, 2),
        "elicitation_received": elicitation_msg is not None,
        "all_server_requests_count": len(seen_requests),
        "all_server_requests": seen_requests,
        "server_request_id": elicitation_msg["id"] if elicitation_msg else None,
        "server_request_params": elicitation_msg["params"] if elicitation_msg else None,
        "status_during_wait": status_during_wait,
        "status_transitions": status_transitions,
        "client_response_sent": response_payload,
        "server_request_resolved_notif": resolved_rec["msg"]["params"] if resolved_rec else None,
        "mcp_tool_items": mcp_tool_items,
        "turn_status": done_rec["msg"]["params"]["turn"]["status"] if done_rec else None,
        "agent_reply": "\n".join(agent_texts),
    }


def run_spike2a() -> dict[str, Any]:
    """运行 Spike 2A（app-server 协议层 Elicitation 验证）。"""
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    if WIRE_LOG.exists():
        WIRE_LOG.unlink()

    client = AppServerClient(client_name="spike-2a-elicit")
    thread_id = None
    evidence: dict[str, Any] = {"spike": "spike2a_elicitation_protocol", "cases": []}

    try:
        client.connect()
        notif_idx, _ = client.snapshot_counts()

        # 使用每线程 config 临时注入 spike_elicit MCP，完全不改 ~/.codex/config.toml
        start_resp = client.request(
            "thread/start",
            {
                "cwd": str(SPIKE_DIR),
                "sandbox": "read-only",
                "approvalPolicy": "never",
                "ephemeral": False,
                "config": {
                    "mcp_servers.spike_elicit.command": sys.executable,
                    "mcp_servers.spike_elicit.args": [str(MCP_SCRIPT)],
                    "mcp_servers.spike_elicit.env": {"SPIKE2_MCP_WIRE_LOG": str(WIRE_LOG)},
                },
            },
        )
        thread_id = start_resp["thread"]["id"]
        client.request("thread/name/set", {"threadId": thread_id, "name": "[SPIKE-2A] Elicit"})
        evidence["thread_id"] = thread_id
        print(f"[Spike 2A] Thread started: {thread_id}")

        # 等待 spike_elicit MCP 启动状态通知
        mcp_ready = client.wait_for_notification(
            lambda m: m.get("method") == "mcpServer/startupStatus/updated"
            and m.get("params", {}).get("threadId") == thread_id
            and m.get("params", {}).get("name") == "spike_elicit"
            and m.get("params", {}).get("status") in ("ready", "failed"),
            timeout=20.0,
            start_index=notif_idx,
        )
        evidence["mcp_startup"] = mcp_ready["msg"]["params"] if mcp_ready else None
        print("[Spike 2A] MCP startup:", evidence["mcp_startup"])

        # Case 1: 带标题 oneOf 单选 + default -> accept
        # Case 0: approvalPolicy="never" + readOnlyHint=True，验证 never 策略是否放行 MCP elicitation
        c0 = run_case(
            client,
            thread_id,
            "never_policy_with_readOnlyHint_accept",
            "请立刻调用 `spike_elicit` 的 `spike_confirm_titled` 工具（不要问我，直接调用），完成后简短复述工具返回的 action 和 strategy。",
            {
                "action": "accept",
                "content": {"strategy": "fork_worktree", "note": "under never policy"},
                "_meta": None,
            },
            approval_policy="never",
        )
        evidence["cases"].append(c0)
        print("[Spike 2A] Case 0 (never+readOnlyHint):", c0["elicitation_received"], "reqs=", c0["all_server_requests_count"], "wait_status=", c0.get("status_during_wait"), "reply=", c0.get("agent_reply"))

        # Case 1: approvalPolicy="on-request" + titled oneOf -> accept
        c1 = run_case(
            client,
            thread_id,
            "on_request_titled_oneOf_accept",
            "请再次直接调用 `spike_elicit` 的 `spike_confirm_titled` 工具，完成后简短复述工具返回的 action 和 strategy。",
            {
                "action": "accept",
                "content": {"strategy": "fork_worktree", "note": "use isolated worktree"},
                "_meta": None,
            },
            approval_policy="on-request",
        )
        evidence["cases"].append(c1)
        print("[Spike 2A] Case 1 (on-request accept):", c1["elicitation_received"], "reqs=", c1["all_server_requests_count"], "wait_status=", c1.get("status_during_wait"), "reply=", c1.get("agent_reply"))

        # Case 2: titled oneOf -> decline
        c2 = run_case(
            client,
            thread_id,
            "on_request_titled_oneOf_decline",
            "请再次直接调用 `spike_elicit` 的 `spike_confirm_titled` 工具，完成后简短汇报工具返回的 action。",
            {"action": "decline", "content": None, "_meta": None},
            approval_policy="on-request",
        )
        evidence["cases"].append(c2)
        print("[Spike 2A] Case 2 (decline):", c2["elicitation_received"], "wait_status=", c2.get("status_during_wait"), "reply=", c2.get("agent_reply"))

        # Case 3: titled oneOf -> cancel
        c3 = run_case(
            client,
            thread_id,
            "on_request_titled_oneOf_cancel",
            "请再次直接调用 `spike_elicit` 的 `spike_confirm_titled` 工具，完成后简短汇报工具返回的 action。",
            {"action": "cancel", "content": None, "_meta": None},
            approval_policy="on-request",
        )
        evidence["cases"].append(c3)
        print("[Spike 2A] Case 3 (cancel):", c3["elicitation_received"], "wait_status=", c3.get("status_during_wait"), "reply=", c3.get("agent_reply"))

        # Case 4: 普通 enum 单选 + default -> accept
        c4 = run_case(
            client,
            thread_id,
            "on_request_untitled_enum_accept",
            "请直接调用 `spike_elicit` 的 `spike_confirm_untitled` 工具，完成后简短汇报结果。",
            {"action": "accept", "content": {"strategy": "steer"}, "_meta": None},
            approval_policy="on-request",
        )
        evidence["cases"].append(c4)
        print("[Spike 2A] Case 4 (untitled enum):", c4["elicitation_received"], "wait_status=", c4.get("status_during_wait"), "reply=", c4.get("agent_reply"))

        # 读取 MCP Server 侧原始 wire log（包含 Codex 声明的 client capabilities）
        if WIRE_LOG.exists():
            wire_entries = [json.loads(line) for line in WIRE_LOG.read_text(encoding="utf-8").splitlines() if line.strip()]
            evidence["mcp_wire_trace"] = wire_entries

    finally:
        if thread_id:
            evidence["cleanup"] = cleanup_thread(client, thread_id)
        client.close()
        out_path = RESULTS_DIR / "spike2a_elicitation.json"
        out_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[Spike 2A] Evidence saved to {out_path}")

    return evidence


if __name__ == "__main__":
    run_spike2a()
