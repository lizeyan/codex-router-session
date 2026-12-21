#!/usr/bin/env python3
"""Spike 3: 真机实测 turn/start 主动推送、thread/readState 未读标记、thread/inject_items 可见性及多端广播边界。"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from app_server_client import AppServerClient, RpcError

SPIKE_DIR = Path(__file__).resolve().parent
RESULTS_DIR = SPIKE_DIR / "results"


def text_input(text: str) -> list[dict[str, Any]]:
    """构造 app-server UserInput 文本载荷。"""
    return [{"type": "text", "text": text, "text_elements": []}]


def summarize_notifs(
    client: AppServerClient, start_idx: int, thread_id: str
) -> list[dict[str, Any]]:
    """筛选与目标 thread 相关的通知序列（压缩 delta 避免日志爆炸）。"""
    out: list[dict[str, Any]] = []
    delta_counts: dict[str, int] = {}
    for rec in client.notifications[start_idx:]:
        msg = rec["msg"]
        method = msg.get("method", "")
        params = msg.get("params") or {}
        # 匹配直接带 threadId 或内嵌 thread.id 的通知
        tid = params.get("threadId") or (params.get("thread") or {}).get("id")
        if tid != thread_id:
            continue
        if "delta" in method.lower():
            delta_counts[method] = delta_counts.get(method, 0) + 1
            continue
        compact_params = params
        if method == "item/completed" or method == "item/started":
            item = params.get("item") or {}
            compact_params = {
                "threadId": tid,
                "turnId": params.get("turnId"),
                "item_type": item.get("type"),
                "item_id": item.get("id"),
                "text_preview": (item.get("text") or "")[:160] if item.get("type") == "agentMessage" else None,
            }
        out.append({"ts": round(rec["ts"], 3), "method": method, "params": compact_params})
    if delta_counts:
        out.append({"method": "_delta_summary", "counts": delta_counts})
    return out


def run_spike3() -> dict[str, Any]:
    """运行 Spike 3 全流程并落盘结构化证据。"""
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)

    viewer = AppServerClient(client_name="spike-3-desktop-viewer")
    daemon = AppServerClient(client_name="spike-3-router-daemon")
    unsub = AppServerClient(client_name="spike-3-unsubscribed")

    thread_id = None
    evidence: dict[str, Any] = {"spike": "spike3_proactive_push", "tests": {}}

    try:
        viewer.connect()
        daemon.connect()
        unsub.connect()

        # 1. 由 Desktop Viewer 创建一个持久会话（模拟已存在的 Router Session）并跑一轮初始对话
        u_idx_start, _ = unsub.snapshot_counts()
        start_resp = viewer.request(
            "thread/start",
            {
                "cwd": str(SPIKE_DIR),
                "sandbox": "read-only",
                "approvalPolicy": "on-request",
                "ephemeral": False,
            },
        )
        thread_id = start_resp["thread"]["id"]
        viewer.request("thread/name/set", {"threadId": thread_id, "name": "[SPIKE-3] RouterSim"})
        evidence["thread_id"] = thread_id
        evidence["initial_readState"] = start_resp["thread"].get("readState")
        print(f"[Spike 3] Thread started: {thread_id} initial readState={evidence['initial_readState']}")

        v_idx, _ = viewer.snapshot_counts()
        t0_resp = viewer.request(
            "turn/start",
            {
                "threadId": thread_id,
                "input": text_input("请直接回复 ROUTER_READY，不要执行工具。"),
                "effort": "low",
            },
        )
        t0_id = t0_resp["turn"]["id"]
        viewer.wait_for_notification(
            lambda m: m.get("method") == "turn/completed"
            and m.get("params", {}).get("threadId") == thread_id
            and m.get("params", {}).get("turn", {}).get("id") == t0_id,
            timeout=45.0,
            start_index=v_idx,
        )

        # 读取当前 readState 并显式标记为已读（模拟用户已读完当前 Router 会话）
        meta_before = viewer.request("thread/read", {"threadId": thread_id, "includeTurns": False})
        rs_before_mark = meta_before["thread"].get("readState")
        print("[Spike 3] readState before mark-read:", rs_before_mark)
        if rs_before_mark and rs_before_mark.get("revision"):
            mark_resp = viewer.request(
                "thread/readState/update",
                {
                    "threadId": thread_id,
                    "operation": {"type": "read"},
                    "expectedRevision": rs_before_mark["revision"],
                },
            )
            evidence["after_mark_read_1"] = mark_resp
            print("[Spike 3] Marked read #1:", mark_resp)

        # ============================================================
        # Test 3A: 由独立的 Daemon 连接调用 turn/start 主动推送
        # ============================================================
        v_idx_3a, _ = viewer.snapshot_counts()
        d_idx_3a, _ = daemon.snapshot_counts()
        u_idx_3a, _ = unsub.snapshot_counts()

        # 验证 Daemon 不先 resume 直接调用 turn/start 是否可行，若报错再 resume
        push_prompt = (
            "[ROUTER_EVENT P0 | session=api-refactor | code=contextWindowExceeded]\n"
            "请用 2 句简洁中文向用户推送这条异常提醒，不要调用任何工具。"
        )
        t_push_start = time.time()
        direct_without_resume_ok = True
        direct_error = None
        try:
            push_resp = daemon.request(
                "turn/start",
                {
                    "threadId": thread_id,
                    "turnTrigger": "router_proactive_push",
                    "input": text_input(push_prompt),
                    "effort": "low",
                },
            )
        except RpcError as err:
            direct_without_resume_ok = False
            direct_error = err.error
            daemon.request("thread/resume", {"threadId": thread_id, "excludeTurns": True})
            push_resp = daemon.request(
                "turn/start",
                {
                    "threadId": thread_id,
                    "turnTrigger": "router_proactive_push",
                    "input": text_input(push_prompt),
                    "effort": "low",
                },
            )

        push_turn_id = push_resp["turn"]["id"]
        done_3a = viewer.wait_for_notification(
            lambda m: m.get("method") == "turn/completed"
            and m.get("params", {}).get("threadId") == thread_id
            and m.get("params", {}).get("turn", {}).get("id") == push_turn_id,
            timeout=45.0,
            start_index=v_idx_3a,
        )
        time.sleep(0.5)

        meta_after_3a = viewer.request("thread/read", {"threadId": thread_id, "includeTurns": False})
        items_3a = viewer.request(
            "thread/items/list", {"threadId": thread_id, "turnId": push_turn_id, "limit": 20}
        )
        turns_after_3a = viewer.request("thread/turns/list", {"threadId": thread_id, "limit": 10})

        evidence["tests"]["3A_turn_start_proactive_push"] = {
            "direct_without_resume_ok": direct_without_resume_ok,
            "direct_error": direct_error,
            "push_turn_id": push_turn_id,
            "elapsed_sec": round(time.time() - t_push_start, 2),
            "turn_completed_on_viewer": done_3a is not None,
            "readState_after_push": meta_after_3a["thread"].get("readState"),
            "firstUnread_set": (meta_after_3a["thread"].get("readState") or {}).get("firstUnread") is not None,
            "viewer_notifications": summarize_notifs(viewer, v_idx_3a, thread_id),
            "daemon_notifications": summarize_notifs(daemon, d_idx_3a, thread_id),
            "unsubscribed_notifications": summarize_notifs(unsub, u_idx_3a, thread_id),
            "rendered_items_in_push_turn": [
                {
                    "type": e.get("item", e).get("type"),
                    "text": (e.get("item", e).get("text") or "")[:200]
                    if e.get("item", e).get("type") == "agentMessage"
                    else e.get("item", e).get("content"),
                }
                for e in items_3a.get("data", [])
            ],
            "turn_record": next(
                (t for t in turns_after_3a.get("data", []) if t.get("id") == push_turn_id), None
            ),
        }
        print(
            "[Spike 3A] direct_ok=", direct_without_resume_ok,
            "readState_after=", meta_after_3a["thread"].get("readState"),
            "unsub_notifs=", [n["method"] for n in evidence["tests"]["3A_turn_start_proactive_push"]["unsubscribed_notifications"]],
        )

        # 再次标记为已读，为 3B thread/inject_items 做干净基线
        rs_3a = meta_after_3a["thread"].get("readState")
        if rs_3a and rs_3a.get("revision"):
            mark_resp_2 = viewer.request(
                "thread/readState/update",
                {
                    "threadId": thread_id,
                    "operation": {"type": "read"},
                    "expectedRevision": rs_3a["revision"],
                },
            )
            evidence["after_mark_read_2"] = mark_resp_2
            print("[Spike 3] Marked read #2:", mark_resp_2)

        # ============================================================
        # Test 3B: 实测 thread/inject_items 的 UI 可见性、未读状态与模型可见性
        # ============================================================
        v_idx_3b, _ = viewer.snapshot_counts()
        u_idx_3b, _ = unsub.snapshot_counts()
        turns_before_3b = viewer.request("thread/turns/list", {"threadId": thread_id, "limit": 20})
        items_before_3b = viewer.request("thread/items/list", {"threadId": thread_id, "limit": 50})

        inject_ok = True
        inject_res = None
        inject_err = None
        try:
            inject_res = daemon.request(
                "thread/inject_items",
                {
                    "threadId": thread_id,
                    "items": [
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": "[INJECTED_TEST_9912] 这是通过 thread/inject_items 注入的测试消息。",
                                }
                            ],
                        }
                    ],
                },
            )
        except RpcError as err:
            inject_ok = False
            inject_err = err.error

        time.sleep(1.5)
        meta_after_3b = viewer.request("thread/read", {"threadId": thread_id, "includeTurns": False})
        turns_after_3b = viewer.request("thread/turns/list", {"threadId": thread_id, "limit": 20})
        items_after_3b = viewer.request("thread/items/list", {"threadId": thread_id, "limit": 50})

        # 验证模型在下一轮是否能看到注入的内容（区分 model-visible vs UI-visible）
        v_idx_3b_verify, _ = viewer.snapshot_counts()
        model_saw_injected = None
        model_verify_reply = None
        if inject_ok:
            tv = viewer.request(
                "turn/start",
                {
                    "threadId": thread_id,
                    "input": text_input(
                        "你刚才在对话历史中是否看到了编号 INJECTED_TEST_9912 的消息？如果有，请直接复述该编号；不要执行工具。"
                    ),
                    "effort": "low",
                },
            )
            tv_id = tv["turn"]["id"]
            viewer.wait_for_notification(
                lambda m: m.get("method") == "turn/completed"
                and m.get("params", {}).get("threadId") == thread_id
                and m.get("params", {}).get("turn", {}).get("id") == tv_id,
                timeout=45.0,
                start_index=v_idx_3b_verify,
            )
            tv_items = viewer.request(
                "thread/items/list", {"threadId": thread_id, "turnId": tv_id, "limit": 20}
            )
            model_verify_reply = "\n".join(
                e.get("item", e).get("text", "")
                for e in tv_items.get("data", [])
                if e.get("item", e).get("type") == "agentMessage"
            )
            model_saw_injected = "INJECTED_TEST_9912" in model_verify_reply

        all_items_text_after_3b = json.dumps(items_after_3b, ensure_ascii=False)
        evidence["tests"]["3B_thread_inject_items"] = {
            "inject_ok": inject_ok,
            "inject_res": inject_res,
            "inject_err": inject_err,
            "turns_count_before": len(turns_before_3b.get("data", [])),
            "turns_count_after": len(turns_after_3b.get("data", [])),
            "items_count_before": len(items_before_3b.get("data", [])),
            "items_count_after": len(items_after_3b.get("data", [])),
            "visible_in_thread_items_list": "INJECTED_TEST_9912" in all_items_text_after_3b,
            "readState_after_inject": meta_after_3b["thread"].get("readState"),
            "firstUnread_changed": (meta_after_3b["thread"].get("readState") or {}).get("firstUnread") is not None,
            "viewer_notifications_on_inject": summarize_notifs(viewer, v_idx_3b, thread_id),
            "unsubscribed_notifications_on_inject": summarize_notifs(unsub, u_idx_3b, thread_id),
            "model_saw_injected_in_next_turn": model_saw_injected,
            "model_verify_reply": model_verify_reply,
        }
        print(
            "[Spike 3B] inject_ok=", inject_ok,
            "visible_in_items_list=", evidence["tests"]["3B_thread_inject_items"]["visible_in_thread_items_list"],
            "firstUnread_changed=", evidence["tests"]["3B_thread_inject_items"]["firstUnread_changed"],
            "viewer_notifs=", [n["method"] for n in evidence["tests"]["3B_thread_inject_items"]["viewer_notifications_on_inject"]],
            "model_saw=", model_saw_injected,
        )

        # ============================================================
        # Test 3C: 总结未订阅全局连接在整场测试中收到了哪些通知类型
        # ============================================================
        unsub_all = summarize_notifs(unsub, u_idx_start, thread_id)
        evidence["tests"]["3C_unsubscribed_global_notifications"] = {
            "methods_received": sorted({n["method"] for n in unsub_all}),
            "events": unsub_all,
        }
        print("[Spike 3C] Unsubscribed client methods:", evidence["tests"]["3C_unsubscribed_global_notifications"]["methods_received"])

    finally:
        if thread_id:
            for cli in (viewer, daemon):
                try:
                    cli.request("thread/unsubscribe", {"threadId": thread_id}, timeout=5.0)
                except Exception:
                    pass
            try:
                daemon.request("thread/delete", {"threadId": thread_id}, timeout=5.0)
                evidence["cleanup"] = {"threadId": thread_id, "deleted": True}
            except Exception as exc:
                evidence["cleanup"] = {"threadId": thread_id, "deleted": "async_or_timeout", "err": repr(exc)}
        viewer.close()
        daemon.close()
        unsub.close()
        out_path = RESULTS_DIR / "spike3_proactive_push.json"
        out_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[Spike 3] Evidence saved to {out_path}")

    return evidence


if __name__ == "__main__":
    run_spike3()
