#!/usr/bin/env python3
"""Spike 3D + Spike 4: 实测 firstUnread(null->turnId) 翻转、Hook 全事件覆盖率 (PermissionRequest/Stop/Interrupt)、并发稳定性与 Hook stdin 载荷格式。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from app_server_client import AppServerClient, RpcError

SPIKE_DIR = Path(__file__).resolve().parent
RESULTS_DIR = SPIKE_DIR / "results"
HOOK_TEST_DIR = SPIKE_DIR / "hook-test"
HOOK_PAYLOAD_LOG = RESULTS_DIR / "spike4_hook_stdin_payloads.jsonl"


def text_input(text: str) -> list[dict[str, Any]]:
    """构造 app-server UserInput 文本载荷。"""
    return [{"type": "text", "text": text, "text_elements": []}]


def collect_hooks_for_thread(
    client: AppServerClient, start_idx: int, thread_id: str
) -> list[dict[str, Any]]:
    """从通知流中提取指定 thread 的所有 hook/started 与 hook/completed 记录。"""
    hooks: list[dict[str, Any]] = []
    for rec in client.notifications[start_idx:]:
        msg = rec["msg"]
        method = msg.get("method")
        if method not in ("hook/started", "hook/completed"):
            continue
        params = msg.get("params") or {}
        if params.get("threadId") != thread_id:
            continue
        run = params.get("run") or {}
        hooks.append(
            {
                "ts": round(rec["ts"], 3),
                "method": method,
                "turnId": params.get("turnId"),
                "eventName": run.get("eventName"),
                "executionMode": run.get("executionMode"),
                "status": run.get("status"),
                "durationMs": run.get("durationMs"),
                "id": run.get("id"),
            }
        )
    return hooks


def cleanup_threads(client: AppServerClient, thread_ids: list[str]) -> list[dict[str, Any]]:
    """先退订再删除临时线程。"""
    out = []
    for tid in thread_ids:
        try:
            client.request("thread/unsubscribe", {"threadId": tid}, timeout=5.0)
        except Exception:
            pass
        try:
            client.request("thread/delete", {"threadId": tid}, timeout=5.0)
            out.append({"threadId": tid, "deleted": True})
        except Exception as exc:
            out.append({"threadId": tid, "deleted": "async_or_timeout", "err": repr(exc)})
    return out


def run_spike4() -> dict[str, Any]:
    """运行 Spike 3D + Spike 4A + Spike 4B 并保存完整实测证据。"""
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    viewer = AppServerClient(client_name="spike-4-viewer")
    daemon = AppServerClient(client_name="spike-4-daemon")
    unsub = AppServerClient(client_name="spike-4-unsub")

    created_threads: list[str] = []
    evidence: dict[str, Any] = {
        "spike": "spike3d_and_spike4_hooks",
        "tests": {},
    }

    try:
        viewer.connect()
        daemon.connect()
        unsub.connect()

        # ============================================================
        # 1. Spike 3D: 验证 firstUnread: null (已读) -> push_turn_id (未读)
        #    + Spike 4A-1: 正常 Turn 验证 SessionStart / UserPromptSubmit / PreToolUse / PostToolUse / Stop
        # ============================================================
        v_idx, _ = viewer.snapshot_counts()
        st = viewer.request(
            "thread/start",
            {
                "cwd": str(SPIKE_DIR),
                "sandbox": "read-only",
                "approvalPolicy": "on-request",
                "ephemeral": False,
            },
        )
        tid1 = st["thread"]["id"]
        created_threads.append(tid1)
        viewer.request("thread/name/set", {"threadId": tid1, "name": "[SPIKE-4] Main"})

        t1 = viewer.request(
            "turn/start",
            {
                "threadId": tid1,
                "input": text_input("请执行只读命令 `echo SPIKE4_NORMAL_OK`，然后只回复 DONE。"),
                "effort": "low",
            },
        )
        turn1_id = t1["turn"]["id"]
        viewer.wait_for_notification(
            lambda m: m.get("method") == "turn/completed"
            and m.get("params", {}).get("threadId") == tid1
            and m.get("params", {}).get("turn", {}).get("id") == turn1_id,
            timeout=45.0,
            start_index=v_idx,
        )
        time.sleep(0.5)

        # 从通知流中捕获最新 readState revision
        rs_notifs_1 = [
            rec["msg"]["params"]["readState"]
            for rec in viewer.notifications[v_idx:]
            if rec["msg"].get("method") == "thread/readState/changed"
            and rec["msg"].get("params", {}).get("threadId") == tid1
        ]
        normal_hooks = collect_hooks_for_thread(viewer, v_idx, tid1)
        normal_hook_events = sorted({h["eventName"] for h in normal_hooks})

        # 标记已读 -> 验证 firstUnread 变为 None
        unread_transition: dict[str, Any] = {"readState_after_turn1": rs_notifs_1[-1] if rs_notifs_1 else None}
        if rs_notifs_1:
            rev = rs_notifs_1[-1]["revision"]
            v_idx_mark, _ = viewer.snapshot_counts()
            mark_res = viewer.request(
                "thread/readState/update",
                {
                    "threadId": tid1,
                    "operation": {"type": "read"},
                    "expectedRevision": rev,
                },
            )
            time.sleep(0.3)
            rs_after_mark = [
                rec["msg"]["params"]["readState"]
                for rec in viewer.notifications[v_idx_mark:]
                if rec["msg"].get("method") == "thread/readState/changed"
                and rec["msg"].get("params", {}).get("threadId") == tid1
            ]
            unread_transition["mark_read_response"] = mark_res
            unread_transition["readState_after_mark_read"] = rs_after_mark[-1] if rs_after_mark else None

            # 由 Daemon 发起 turn/start 主动推送，验证 firstUnread 从 null 翻转为新 turnId
            v_idx_push, _ = viewer.snapshot_counts()
            u_idx_push, _ = unsub.snapshot_counts()
            push_resp = daemon.request(
                "turn/start",
                {
                    "threadId": tid1,
                    "turnTrigger": "router_proactive_push",
                    "input": text_input("[Router 推送 · 里程碑] 示例测试完成，请用一句中文播报，不调用工具。"),
                    "effort": "low",
                },
            )
            push_turn_id = push_resp["turn"]["id"]
            viewer.wait_for_notification(
                lambda m: m.get("method") == "turn/completed"
                and m.get("params", {}).get("threadId") == tid1
                and m.get("params", {}).get("turn", {}).get("id") == push_turn_id,
                timeout=45.0,
                start_index=v_idx_push,
            )
            time.sleep(0.3)
            rs_after_push_viewer = [
                rec["msg"]["params"]["readState"]
                for rec in viewer.notifications[v_idx_push:]
                if rec["msg"].get("method") == "thread/readState/changed"
                and rec["msg"].get("params", {}).get("threadId") == tid1
            ]
            rs_after_push_unsub = [
                rec["msg"]["params"]["readState"]
                for rec in unsub.notifications[u_idx_push:]
                if rec["msg"].get("method") == "thread/readState/changed"
                and rec["msg"].get("params", {}).get("threadId") == tid1
            ]
            unread_transition["push_turn_id"] = push_turn_id
            unread_transition["readState_after_push_viewer"] = rs_after_push_viewer
            unread_transition["readState_after_push_unsub"] = rs_after_push_unsub
            final_fu = (rs_after_push_viewer[-1] if rs_after_push_viewer else {}).get("firstUnread")
            unread_transition["flipped_null_to_push_turn"] = (
                (unread_transition.get("readState_after_mark_read") or {}).get("firstUnread") is None
                and isinstance(final_fu, dict)
                and final_fu.get("type") == "turn"
                and final_fu.get("turnId") == push_turn_id
            )

        evidence["tests"]["3D_unread_null_to_turnId"] = unread_transition
        evidence["tests"]["4A_1_normal_turn_hooks"] = {
            "events_fired": normal_hook_events,
            "total_hook_notifs": len(normal_hooks),
            "hooks_sample": normal_hooks[:20],
        }
        print(
            "[Spike 3D] flipped_null_to_push_turn=",
            unread_transition.get("flipped_null_to_push_turn"),
            "after_mark=", unread_transition.get("readState_after_mark_read"),
            "after_push=", unread_transition.get("readState_after_push_viewer"),
        )
        print("[Spike 4A-1] Normal turn hook events:", normal_hook_events)

        # ============================================================
        # 2. Spike 4A-2: 验证 PermissionRequest Hook 触发 + waitingOnApproval 状态
        # ============================================================
        v_idx_perm, req_idx_perm = viewer.snapshot_counts()
        u_idx_perm, _ = unsub.snapshot_counts()
        st_perm = viewer.request(
            "thread/start",
            {
                "cwd": str(SPIKE_DIR),
                "sandbox": "workspace-write",
                "approvalPolicy": "on-request",
                "ephemeral": False,
            },
        )
        tid_perm = st_perm["thread"]["id"]
        created_threads.append(tid_perm)
        viewer.request("thread/name/set", {"threadId": tid_perm, "name": "[SPIKE-4] PermTest"})

        # 请求在沙箱外执行写入并带 require_escalated，稳定触发命令审批 ServerRequest 与 PermissionRequest Hook
        tp = viewer.request(
            "turn/start",
            {
                "threadId": tid_perm,
                "input": text_input(
                    "请用 shell 工具以 sandbox_permissions=\"require_escalated\" 执行命令 "
                    "`touch /tmp/codex_router_spike4_never_created`（需要用户审批，请直接发起调用；如果审批被拒绝，直接回复 DENIED 即可，不要重试）。"
                ),
                "effort": "low",
            },
        )
        tp_id = tp["turn"]["id"]

        approval_req = None
        status_during_approval = None
        perm_deadline = time.time() + 50.0
        cur_r = req_idx_perm
        cur_n = v_idx_perm
        perm_done = None
        while time.time() < perm_deadline:
            while cur_r < len(viewer.server_requests):
                rrec = viewer.server_requests[cur_r]
                cur_r += 1
                rmsg = rrec["msg"]
                if rmsg.get("params", {}).get("threadId") != tid_perm:
                    continue
                approval_req = rmsg
                # 等 0.6s 让 permissionRequest hook 完成并在通知流里落账
                time.sleep(0.6)
                status_during_approval = viewer.request(
                    "thread/read", {"threadId": tid_perm, "includeTurns": False}
                )["thread"]["status"]
                # 拒绝该命令审批，确保不创建任何 /tmp 文件
                viewer.respond_server_request(rmsg["id"], result={"decision": "decline"})
            while cur_n < len(viewer.notifications):
                nrec = viewer.notifications[cur_n]
                cur_n += 1
                nmsg = nrec["msg"]
                if (
                    nmsg.get("method") == "turn/completed"
                    and nmsg.get("params", {}).get("threadId") == tid_perm
                    and nmsg.get("params", {}).get("turn", {}).get("id") == tp_id
                ):
                    perm_done = nrec
            if perm_done is not None:
                break
            time.sleep(0.05)

        perm_hooks = collect_hooks_for_thread(viewer, v_idx_perm, tid_perm)
        perm_hook_events = sorted({h["eventName"] for h in perm_hooks})
        unsub_perm_statuses = [
            rec["msg"]["params"]["status"]
            for rec in unsub.notifications[u_idx_perm:]
            if rec["msg"].get("method") == "thread/status/changed"
            and rec["msg"].get("params", {}).get("threadId") == tid_perm
        ]
        evidence["tests"]["4A_2_permission_request_hook"] = {
            "approval_server_request_method": approval_req.get("method") if approval_req else None,
            "status_during_approval": status_during_approval,
            "unsub_saw_waitingOnApproval": any(
                "waitingOnApproval" in (s.get("activeFlags") or []) for s in unsub_perm_statuses
            ),
            "unsub_status_sequence": unsub_perm_statuses,
            "hook_events_fired": perm_hook_events,
            "permissionRequest_hook_fired": "permissionRequest" in perm_hook_events,
            "permissionRequest_hook_runs": [h for h in perm_hooks if h["eventName"] == "permissionRequest"],
        }
        print(
            "[Spike 4A-2] approval_method=",
            evidence["tests"]["4A_2_permission_request_hook"]["approval_server_request_method"],
            "perm_hook_fired=",
            evidence["tests"]["4A_2_permission_request_hook"]["permissionRequest_hook_fired"],
            "unsub_saw_waiting=",
            evidence["tests"]["4A_2_permission_request_hook"]["unsub_saw_waitingOnApproval"],
        )

        # ============================================================
        # 3. Spike 4A-3: 验证 Interrupt Hook 触发（以及 Interrupt 时 Stop 是否同时触发）
        # ============================================================
        v_idx_int, _ = viewer.snapshot_counts()
        ti = viewer.request(
            "turn/start",
            {
                "threadId": tid1,
                "input": text_input("请立即执行命令 `sleep 25 && echo SHOULD_BE_INTERRUPTED`。"),
                "effort": "low",
            },
        )
        ti_id = ti["turn"]["id"]
        cmd_started = viewer.wait_for_notification(
            lambda m: m.get("method") == "item/started"
            and m.get("params", {}).get("threadId") == tid1
            and m.get("params", {}).get("turnId") == ti_id
            and m.get("params", {}).get("item", {}).get("type") == "commandExecution",
            timeout=40.0,
            start_index=v_idx_int,
        )
        if cmd_started is not None:
            viewer.request("turn/interrupt", {"threadId": tid1, "turnId": ti_id})
        int_done = viewer.wait_for_notification(
            lambda m: m.get("method") == "turn/completed"
            and m.get("params", {}).get("threadId") == tid1
            and m.get("params", {}).get("turn", {}).get("id") == ti_id,
            timeout=25.0,
            start_index=v_idx_int,
        )
        time.sleep(0.6)
        int_hooks = collect_hooks_for_thread(viewer, v_idx_int, tid1)
        int_hook_events = sorted({h["eventName"] for h in int_hooks})
        evidence["tests"]["4A_3_interrupt_hook"] = {
            "cmd_started_before_interrupt": cmd_started is not None,
            "turn_status": int_done["msg"]["params"]["turn"]["status"] if int_done else None,
            "hook_events_fired": int_hook_events,
            "interrupt_hook_fired": "interrupt" in int_hook_events,
            "stop_hook_also_fired_on_interrupt": "stop" in int_hook_events,
            "interrupt_hook_runs": [h for h in int_hooks if h["eventName"] in ("interrupt", "stop")],
        }
        print(
            "[Spike 4A-3] status=",
            evidence["tests"]["4A_3_interrupt_hook"]["turn_status"],
            "interrupt_fired=",
            evidence["tests"]["4A_3_interrupt_hook"]["interrupt_hook_fired"],
            "stop_also_fired=",
            evidence["tests"]["4A_3_interrupt_hook"]["stop_hook_also_fired_on_interrupt"],
        )

        # ============================================================
        # 4. Spike 4A-4: 3 线程高并发 Turn -> 验证 Hook & 未订阅全局广播零遗漏
        # ============================================================
        u_idx_conc, _ = unsub.snapshot_counts()
        v_idx_conc, _ = viewer.snapshot_counts()
        conc_tids: list[str] = []
        conc_turns: dict[str, str] = {}
        for idx in range(3):
            r = viewer.request(
                "thread/start",
                {
                    "cwd": str(SPIKE_DIR),
                    "sandbox": "read-only",
                    "approvalPolicy": "never",
                    "ephemeral": False,
                },
            )
            ctid = r["thread"]["id"]
            created_threads.append(ctid)
            conc_tids.append(ctid)
            viewer.request("thread/name/set", {"threadId": ctid, "name": f"[SPIKE-4] Conc-{idx+1}"})

        # 同时并发发起 3 个 turn/start
        for idx, ctid in enumerate(conc_tids):
            tr = viewer.request(
                "turn/start",
                {
                    "threadId": ctid,
                    "input": text_input(f"直接回复 CONC_{idx+1}_OK，不要执行工具。"),
                    "effort": "low",
                },
            )
            conc_turns[ctid] = tr["turn"]["id"]

        for ctid, cturn in conc_turns.items():
            viewer.wait_for_notification(
                lambda m, tid=ctid, turn_id=cturn: m.get("method") == "turn/completed"
                and m.get("params", {}).get("threadId") == tid
                and m.get("params", {}).get("turn", {}).get("id") == turn_id,
                timeout=60.0,
                start_index=v_idx_conc,
            )
        time.sleep(0.6)

        conc_report: dict[str, Any] = {}
        for ctid in conc_tids:
            chooks = collect_hooks_for_thread(viewer, v_idx_conc, ctid)
            cevents = sorted({h["eventName"] for h in chooks})
            unsub_statuses = [
                rec["msg"]["params"]["status"]["type"]
                for rec in unsub.notifications[u_idx_conc:]
                if rec["msg"].get("method") == "thread/status/changed"
                and rec["msg"].get("params", {}).get("threadId") == ctid
            ]
            conc_report[ctid] = {
                "hook_events": cevents,
                "has_stop": "stop" in cevents,
                "unsub_status_types": unsub_statuses,
                "unsub_saw_active_and_idle": ("active" in unsub_statuses and "idle" in unsub_statuses),
            }
        evidence["tests"]["4A_4_concurrent_3_threads"] = {
            "per_thread": conc_report,
            "all_fired_stop_hook": all(v["has_stop"] for v in conc_report.values()),
            "all_broadcasted_to_unsub": all(v["unsub_saw_active_and_idle"] for v in conc_report.values()),
        }
        print(
            "[Spike 4A-4] all_stop=",
            evidence["tests"]["4A_4_concurrent_3_threads"]["all_fired_stop_hook"],
            "all_unsub=",
            evidence["tests"]["4A_4_concurrent_3_threads"]["all_broadcasted_to_unsub"],
        )

        # ============================================================
        # 5. Spike 4B: 隔离工作区 .codex/hooks.json 的信任状态 + stdin JSON 载荷实测
        # ============================================================
        if HOOK_TEST_DIR.exists():
            shutil.rmtree(HOOK_TEST_DIR)
        (HOOK_TEST_DIR / ".codex").mkdir(parents=True)
        if HOOK_PAYLOAD_LOG.exists():
            HOOK_PAYLOAD_LOG.unlink()

        # 轻量捕获脚本：记录 Codex 传给 async command hook 的完整 stdin JSON
        capture_script = HOOK_TEST_DIR / "capture_hook.py"
        capture_script.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys, time\n"
            "from pathlib import Path\n"
            f"out = Path({str(HOOK_PAYLOAD_LOG)!r})\n"
            "raw = sys.stdin.read()\n"
            "try:\n"
            "    parsed = json.loads(raw) if raw.strip() else {}\n"
            "except Exception:\n"
            "    parsed = {'_raw': raw}\n"
            "with out.open('a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps({'ts': round(time.time(), 3), 'arg': sys.argv[1] if len(sys.argv)>1 else None, 'payload': parsed}, ensure_ascii=False) + '\\n')\n",
            encoding="utf-8",
        )
        capture_script.chmod(0o755)

        hook_cfg = {
            "hooks": {
                ev: [
                    {
                        "hooks": [
                            {
                                "type": "command",
                                "command": f"{sys.executable} {capture_script} {ev}",
                                "async": True,
                                "timeout": 5,
                            }
                        ]
                    }
                ]
                for ev in ("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop", "Interrupt", "PermissionRequest")
            }
        }
        (HOOK_TEST_DIR / ".codex" / "hooks.json").write_text(
            json.dumps(hook_cfg, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        # 通过 app-server hooks/list 核验 workspace .codex/hooks.json 的默认 trustStatus
        ws_hooks_list = viewer.request("hooks/list", {"cwds": [str(HOOK_TEST_DIR)]})
        ws_entries = [
            {
                "eventName": h["eventName"],
                "source": h["source"],
                "async": h.get("async"),
                "trustStatus": h["trustStatus"],
                "enabled": h["enabled"],
            }
            for h in ws_hooks_list["data"][0]["hooks"]
            if str(HOOK_TEST_DIR) in h.get("sourcePath", "")
        ]
        # 用 --dangerously-bypass-hook-trust 跑一次隔离 codex exec（只读，不落盘污染）捕获真实 stdin JSON 字段
        exec_res = subprocess.run(
            [
                "codex",
                "exec",
                "--ephemeral",
                "--dangerously-bypass-hook-trust",
                "-s",
                "read-only",
                "-C",
                str(HOOK_TEST_DIR),
                "-c",
                'model_reasoning_effort="low"',
                "请执行只读命令 `echo HOOK_STDIN_TEST` 后直接回复 OK。",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        time.sleep(0.5)
        captured_payloads = []
        if HOOK_PAYLOAD_LOG.exists():
            for line in HOOK_PAYLOAD_LOG.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    captured_payloads.append(json.loads(line))

        evidence["tests"]["4B_workspace_hook_trust_and_stdin_schema"] = {
            "workspace_hooks_list": ws_entries,
            "exec_returncode": exec_res.returncode,
            "captured_async_events": [p["arg"] for p in captured_payloads],
            "captured_payload_keys_by_event": {
                p["arg"]: sorted(p["payload"].keys()) if isinstance(p["payload"], dict) else []
                for p in captured_payloads
            },
            "captured_payloads_sample": captured_payloads,
        }
        print(
            "[Spike 4B] workspace trustStatus=",
            sorted({e["trustStatus"] for e in ws_entries}),
            "captured_events=",
            [p["arg"] for p in captured_payloads],
        )

    finally:
        evidence["cleanup"] = cleanup_threads(viewer, created_threads)
        viewer.close()
        daemon.close()
        unsub.close()
        out_path = RESULTS_DIR / "spike4_hooks_and_unread.json"
        out_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[Spike 4] Evidence saved to {out_path}")

    return evidence


if __name__ == "__main__":
    run_spike4()
