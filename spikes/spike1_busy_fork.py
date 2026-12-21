#!/usr/bin/env python3
"""Spike 1: 真机实测忙态 thread/fork(beforeTurnId) + Git worktree cwd 覆写。"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from app_server_client import AppServerClient, RpcError

SPIKE_DIR = Path(__file__).resolve().parent
RESULTS_DIR = SPIKE_DIR / "results"
REPO_MAIN = SPIKE_DIR / "repo-main"
REPO_WT = SPIKE_DIR / "repo-wt"


def setup_git_repos() -> None:
    """准备干净的临时 Git 主仓与独立 worktree。"""
    for path in (REPO_WT, REPO_MAIN):
        if path.exists():
            shutil.rmtree(path)
    REPO_MAIN.mkdir(parents=True)

    subprocess.run(["git", "init"], cwd=REPO_MAIN, check=True, capture_output=True)
    subprocess.run(["git", "checkout", "-b", "main"], cwd=REPO_MAIN, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "spike@example.local"], cwd=REPO_MAIN, check=True)
    subprocess.run(["git", "config", "user.name", "Spike"], cwd=REPO_MAIN, check=True)
    (REPO_MAIN / "README.md").write_text("# Spike Repo\nmain-commit-1\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=REPO_MAIN, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=REPO_MAIN, check=True, capture_output=True)
    subprocess.run(
        ["git", "worktree", "add", "-b", "spike-wt", str(REPO_WT), "HEAD"],
        cwd=REPO_MAIN,
        check=True,
        capture_output=True,
    )
    # 在主仓放一个未提交改动，验证 worktree fork 不会继承主仓脏文件
    (REPO_MAIN / "UNCOMMITTED_IN_MAIN.txt").write_text("dirty-main\n", encoding="utf-8")


def text_input(text: str) -> list[dict[str, Any]]:
    """构造 app-server UserInput 文本载荷。"""
    return [{"type": "text", "text": text, "text_elements": []}]


def extract_agent_text(client: AppServerClient, thread_id: str, turn_id: str) -> str:
    """通过 thread/items/list 拉取某 turn 的最终 agentMessage 文本。"""
    try:
        items_resp = client.request(
            "thread/items/list",
            {"threadId": thread_id, "turnId": turn_id, "limit": 50},
        )
        raw_items = [entry.get("item", entry) for entry in items_resp.get("data", [])]
    except RpcError:
        # 实测发现部分已加载/新 fork 的 thread 上 thread/items/list 会返回 -32601，降级读 thread/read
        read_resp = client.request("thread/read", {"threadId": thread_id, "includeTurns": True})
        raw_items = []
        for turn in read_resp.get("thread", {}).get("turns", []):
            if turn.get("id") == turn_id:
                raw_items = turn.get("items", [])
                break
    texts: list[str] = []
    for item in raw_items:
        if item.get("type") == "agentMessage":
            texts.append(item.get("text", ""))
    return "\n".join(texts)


def extract_turn_details(client: AppServerClient, thread_id: str, turn_id: str) -> dict[str, Any]:
    """提取 turn 中的 agentMessage 和 commandExecution 证据，并记录 items/list 可用性。"""
    items_list_supported = True
    items_list_error = None
    try:
        items_resp = client.request(
            "thread/items/list",
            {"threadId": thread_id, "turnId": turn_id, "limit": 50},
        )
        raw_items = [entry.get("item", entry) for entry in items_resp.get("data", [])]
    except RpcError as err:
        items_list_supported = False
        items_list_error = err.error
        read_resp = client.request("thread/read", {"threadId": thread_id, "includeTurns": True})
        raw_items = []
        for turn in read_resp.get("thread", {}).get("turns", []):
            if turn.get("id") == turn_id:
                raw_items = turn.get("items", [])
                break

    agent_texts: list[str] = []
    commands: list[dict[str, Any]] = []
    for item in raw_items:
        item_type = item.get("type")
        if item_type == "agentMessage":
            agent_texts.append(item.get("text", ""))
        elif item_type == "commandExecution":
            commands.append(
                {
                    "command": item.get("command"),
                    "cwd": item.get("cwd"),
                    "status": item.get("status"),
                    "exitCode": item.get("exitCode"),
                    "output": (item.get("aggregatedOutput") or "")[:500],
                }
            )
    return {
        "items_list_supported": items_list_supported,
        "items_list_error": items_list_error,
        "reply": "\n".join(agent_texts),
        "commands": commands,
    }


def run_spike1() -> dict[str, Any]:
    """执行 Spike 1 全流程并返回结构化实测证据。"""
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    setup_git_repos()

    client = AppServerClient(client_name="spike-1-busy-fork")
    created_threads: list[str] = []
    evidence: dict[str, Any] = {
        "spike": "spike1_busy_fork",
        "repo_main": str(REPO_MAIN),
        "repo_wt": str(REPO_WT),
        "tests": {},
    }

    try:
        client.connect()

        # 1. 创建持久父会话（cwd = repo-main）
        start_resp = client.request(
            "thread/start",
            {
                "cwd": str(REPO_MAIN),
                "sandbox": "read-only",
                "approvalPolicy": "never",
                "ephemeral": False,
            },
        )
        parent_id = start_resp["thread"]["id"]
        created_threads.append(parent_id)
        client.request("thread/name/set", {"threadId": parent_id, "name": "[SPIKE-1] Parent"})
        evidence["parent_thread_id"] = parent_id
        print(f"[Spike 1] Parent thread started: {parent_id} cwd={start_resp['thread'].get('cwd')}")

        # 2. 完成 Turn 1，注入需要被 fork 继承的上下文
        notif_idx, _ = client.snapshot_counts()
        t1_resp = client.request(
            "turn/start",
            {
                "threadId": parent_id,
                "input": text_input(
                    "请记住暗号 SPIKE_TOKEN_7741。不需要执行任何工具，直接回复 ACK_TURN1 即可。"
                ),
                "effort": "low",
            },
        )
        turn1_id = t1_resp["turn"]["id"]
        evidence["turn1_id"] = turn1_id
        t1_done = client.wait_for_notification(
            lambda m: m.get("method") == "turn/completed"
            and m.get("params", {}).get("threadId") == parent_id
            and m.get("params", {}).get("turn", {}).get("id") == turn1_id,
            timeout=60.0,
            start_index=notif_idx,
        )
        assert t1_done is not None, "Turn 1 timed out"
        evidence["turn1_status"] = t1_done["msg"]["params"]["turn"]["status"]
        evidence["turn1_reply"] = extract_agent_text(client, parent_id, turn1_id)
        print(
            f"[Spike 1] Turn 1 completed: id={turn1_id} status={evidence['turn1_status']} "
            f"reply={evidence['turn1_reply']!r}"
        )

        # 3. 启动 Turn 2 执行慢速只读命令，使父会话进入明确的 active 忙态
        notif_idx, _ = client.snapshot_counts()
        t2_start_ts = time.time()
        t2_resp = client.request(
            "turn/start",
            {
                "threadId": parent_id,
                "input": text_input(
                    "请立即调用 shell 执行命令 `sleep 15 && echo TURN2_FINISHED_OK`，执行完后直接回复 TURN2_DONE。"
                ),
                "effort": "low",
            },
        )
        turn2_id = t2_resp["turn"]["id"]
        evidence["turn2_id"] = turn2_id

        # 等待真正进入 commandExecution（确保不是刚排队还没开始跑）
        cmd_started = client.wait_for_notification(
            lambda m: m.get("method") == "item/started"
            and m.get("params", {}).get("threadId") == parent_id
            and m.get("params", {}).get("turnId") == turn2_id
            and m.get("params", {}).get("item", {}).get("type") == "commandExecution",
            timeout=45.0,
            start_index=notif_idx,
        )
        parent_meta_busy = client.request("thread/read", {"threadId": parent_id, "includeTurns": False})
        evidence["parent_busy_status_snapshot"] = parent_meta_busy["thread"]["status"]
        evidence["turn2_cmd_started"] = cmd_started is not None
        print(
            f"[Spike 1] Turn 2 active: id={turn2_id} cmd_started={cmd_started is not None} "
            f"status={parent_meta_busy['thread']['status']}"
        )

        # 4A. 对照组：忙态下不传 beforeTurnId 直接调用 thread/fork
        t0 = time.time()
        try:
            fork_no_bt = client.request(
                "thread/fork",
                {
                    "threadId": parent_id,
                    "cwd": str(REPO_WT),
                    "excludeTurns": True,
                    "deferGoalContinuation": True,
                },
            )
            fork_no_bt_id = fork_no_bt["thread"]["id"]
            created_threads.append(fork_no_bt_id)
            turns_no_bt = client.request(
                "thread/turns/list", {"threadId": fork_no_bt_id, "limit": 10}
            )
            evidence["tests"]["1A_busy_fork_without_beforeTurnId"] = {
                "ok": True,
                "elapsed_ms": round((time.time() - t0) * 1000, 1),
                "forked_thread_id": fork_no_bt_id,
                "cwd": fork_no_bt["thread"].get("cwd"),
                "status": fork_no_bt["thread"].get("status"),
                "inherited_turn_ids": [t["id"] for t in turns_no_bt.get("data", [])],
                "inherited_turn_statuses": [t["status"] for t in turns_no_bt.get("data", [])],
            }
            print("[Spike 1A] fork WITHOUT beforeTurnId SUCCEEDED:", evidence["tests"]["1A_busy_fork_without_beforeTurnId"])
        except RpcError as err:
            evidence["tests"]["1A_busy_fork_without_beforeTurnId"] = {
                "ok": False,
                "elapsed_ms": round((time.time() - t0) * 1000, 1),
                "rpc_error": err.error,
            }
            print("[Spike 1A] fork WITHOUT beforeTurnId REJECTED:", err.error)

        # 4B. 主方案：忙态下传 beforeTurnId=turn2_id + cwd=repo-wt 调用 thread/fork
        t0 = time.time()
        fork_bt_id = None
        try:
            fork_bt = client.request(
                "thread/fork",
                {
                    "threadId": parent_id,
                    "beforeTurnId": turn2_id,
                    "cwd": str(REPO_WT),
                    "excludeTurns": True,
                    "deferGoalContinuation": True,
                },
            )
            fork_bt_id = fork_bt["thread"]["id"]
            created_threads.append(fork_bt_id)
            client.request("thread/name/set", {"threadId": fork_bt_id, "name": "[SPIKE-1] Fork-WT"})
            turns_bt = client.request(
                "thread/turns/list", {"threadId": fork_bt_id, "limit": 10}
            )
            parent_still_busy = client.request("thread/read", {"threadId": parent_id, "includeTurns": False})
            evidence["tests"]["1B_busy_fork_with_beforeTurnId"] = {
                "ok": True,
                "elapsed_ms": round((time.time() - t0) * 1000, 1),
                "forked_thread_id": fork_bt_id,
                "cwd": fork_bt["thread"].get("cwd"),
                "cwd_matches_wt": fork_bt["thread"].get("cwd") == str(REPO_WT),
                "status": fork_bt["thread"].get("status"),
                "inherited_turn_ids": [t["id"] for t in turns_bt.get("data", [])],
                "inherited_turn_count": len(turns_bt.get("data", [])),
                "turn2_excluded": turn2_id not in [t["id"] for t in turns_bt.get("data", [])],
                "parent_status_after_fork": parent_still_busy["thread"]["status"],
            }
            print("[Spike 1B] fork WITH beforeTurnId SUCCEEDED:", evidence["tests"]["1B_busy_fork_with_beforeTurnId"])
        except RpcError as err:
            evidence["tests"]["1B_busy_fork_with_beforeTurnId"] = {
                "ok": False,
                "elapsed_ms": round((time.time() - t0) * 1000, 1),
                "rpc_error": err.error,
            }
            print("[Spike 1B] fork WITH beforeTurnId FAILED:", err.error)

        # 4C. 对照组：忙态下传 lastTurnId=turn1_id 调用 thread/fork
        t0 = time.time()
        try:
            fork_lt = client.request(
                "thread/fork",
                {
                    "threadId": parent_id,
                    "lastTurnId": turn1_id,
                    "cwd": str(REPO_WT),
                    "excludeTurns": True,
                    "deferGoalContinuation": True,
                },
            )
            fork_lt_id = fork_lt["thread"]["id"]
            created_threads.append(fork_lt_id)
            turns_lt = client.request(
                "thread/turns/list", {"threadId": fork_lt_id, "limit": 10}
            )
            evidence["tests"]["1C_busy_fork_with_lastTurnId"] = {
                "ok": True,
                "elapsed_ms": round((time.time() - t0) * 1000, 1),
                "forked_thread_id": fork_lt_id,
                "inherited_turn_ids": [t["id"] for t in turns_lt.get("data", [])],
            }
            print("[Spike 1C] fork WITH lastTurnId SUCCEEDED:", evidence["tests"]["1C_busy_fork_with_lastTurnId"])
        except RpcError as err:
            evidence["tests"]["1C_busy_fork_with_lastTurnId"] = {
                "ok": False,
                "elapsed_ms": round((time.time() - t0) * 1000, 1),
                "rpc_error": err.error,
            }
            print("[Spike 1C] fork WITH lastTurnId FAILED:", err.error)

        # 5. 并发验证：在父会话 Turn 2 仍在运行时，立即在 1B 的 fork 会话上启动新 turn
        if fork_bt_id is not None:
            fork_notif_idx, _ = client.snapshot_counts()
            fork_turn_start_ts = time.time()
            parent_before_fork_turn = client.request(
                "thread/read", {"threadId": parent_id, "includeTurns": False}
            )["thread"]["status"]
            ft_resp = client.request(
                "turn/start",
                {
                    "threadId": fork_bt_id,
                    "input": text_input(
                        "请执行 shell 命令 `pwd && git rev-parse --abbrev-ref HEAD && ls -1`，并在回复中同时写出之前让你记住的暗号。"
                    ),
                    "effort": "low",
                },
            )
            fork_turn_id = ft_resp["turn"]["id"]
            ft_done = client.wait_for_notification(
                lambda m: m.get("method") == "turn/completed"
                and m.get("params", {}).get("threadId") == fork_bt_id
                and m.get("params", {}).get("turn", {}).get("id") == fork_turn_id,
                timeout=60.0,
                start_index=fork_notif_idx,
            )
            fork_done_ts = time.time()
            assert ft_done is not None, "Fork turn timed out"
            fork_details = extract_turn_details(client, fork_bt_id, fork_turn_id)
            fork_reply = fork_details["reply"]
            cmd_outputs = "\n".join(cmd.get("output", "") for cmd in fork_details["commands"])
            cmd_cwds = [cmd.get("cwd") for cmd in fork_details["commands"]]
            combined = f"{fork_reply}\n{cmd_outputs}"
            evidence["tests"]["1D_concurrent_fork_execution"] = {
                "parent_status_when_fork_turn_started": parent_before_fork_turn,
                "fork_turn_id": fork_turn_id,
                "fork_turn_status": ft_done["msg"]["params"]["turn"]["status"],
                "fork_turn_elapsed_sec": round(fork_done_ts - fork_turn_start_ts, 2),
                "items_list_supported_on_fork": fork_details["items_list_supported"],
                "items_list_error_on_fork": fork_details["items_list_error"],
                "fork_reply": fork_reply,
                "fork_commands": fork_details["commands"],
                "remembered_token": "SPIKE_TOKEN_7741" in fork_reply,
                "ran_in_worktree": (
                    str(REPO_WT) in combined
                    and "spike-wt" in combined
                    and any(c == str(REPO_WT) for c in cmd_cwds)
                ),
                "excluded_main_dirty_file": "UNCOMMITTED_IN_MAIN.txt" not in combined,
            }
            print("[Spike 1D] Fork concurrent turn completed:", evidence["tests"]["1D_concurrent_fork_execution"])

        # 6. 等待父会话 Turn 2 自然结束，确认完全未被中断
        t2_done = client.wait_for_notification(
            lambda m: m.get("method") == "turn/completed"
            and m.get("params", {}).get("threadId") == parent_id
            and m.get("params", {}).get("turn", {}).get("id") == turn2_id,
            timeout=60.0,
            start_index=notif_idx,
        )
        assert t2_done is not None, "Parent Turn 2 timed out"
        t2_done_ts = t2_done["ts"]
        t2_details = extract_turn_details(client, parent_id, turn2_id)
        evidence["parent_turn2_completion"] = {
            "status": t2_done["msg"]["params"]["turn"]["status"],
            "elapsed_sec": round(t2_done_ts - t2_start_ts, 2),
            "items_list_supported_on_parent": t2_details["items_list_supported"],
            "items_list_error_on_parent": t2_details["items_list_error"],
            "reply": t2_details["reply"],
            "commands": t2_details["commands"],
            "uninterrupted": t2_done["msg"]["params"]["turn"]["status"] == "completed",
        }
        print("[Spike 1] Parent Turn 2 completed:", evidence["parent_turn2_completion"])

    finally:
        # 清理所有临时测试线程：先 unsubscribe 再 delete/archive，避免污染侧边栏
        cleaned: list[dict[str, Any]] = []
        for tid in created_threads:
            try:
                try:
                    client.request("thread/unsubscribe", {"threadId": tid}, timeout=5.0)
                except Exception:
                    pass
                try:
                    client.request("thread/delete", {"threadId": tid}, timeout=5.0)
                    cleaned.append({"threadId": tid, "deleted": True, "method": "delete"})
                except Exception as del_exc:
                    # 若 thread/delete 长时间未回包，验证 rollout 是否已被删除或回退 archive
                    try:
                        client.request("thread/archive", {"threadId": tid}, timeout=5.0)
                        cleaned.append({"threadId": tid, "deleted": False, "archived": True, "delete_err": repr(del_exc)})
                    except RpcError as arch_exc:
                        already_gone = "no rollout found" in str(arch_exc)
                        cleaned.append({"threadId": tid, "deleted": already_gone, "delete_err": repr(del_exc), "archive_check": str(arch_exc)})
            except Exception as exc:
                cleaned.append({"threadId": tid, "deleted": False, "error": repr(exc)})
        evidence["cleanup"] = cleaned
        client.close()
        out_path = RESULTS_DIR / "spike1_busy_fork.json"
        out_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[Spike 1] Evidence saved to {out_path}")

    return evidence


if __name__ == "__main__":
    run_spike1()
