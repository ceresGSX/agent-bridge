"""
Agent Bridge Zero-Token Local Watcher (v2.7.0)

核心能力（v2.7.0 三方共识定稿）：
- 每个任务独立一个 watcher + 按 (agent_id, task_id) 独立 PID 防重锁（不同任务完全并行，同一任务不重复启动）；
- 轮询自动携带 X-Watch-Mode / X-Watch-Poll-Sec / X-Watch-Until / X-Watch-Ack-Id / X-Watcher-Id，向 Hub 透明同步本机在当前任务的监督状态（Hub 侧 3 分钟变化优先节流，不消耗额外请求）；
- 支持显式 --ack-up-to <msg_id>（精准确认到已处理消息 ID，不盲目确认最新防误吞新消息）；
- 本地持久化三时间戳（last_poll_at / last_wake_at / last_acked_at）与 skipped_summaries（防漏纯同步消息）；
- 遇 401/403 永久错误或连续失败达 --max-errors（默认 5）立即以退出码 3 退出唤醒会话。

退出码约定：
  0: 命中需要唤醒的新消息（或 --ack / --once 正常结束）
  2: 达到 max-runtime 上限正常退出（防无人值守空挂）
  3: 遇 401/403 永久认证失败或连续失败达阈值，主动唤醒会话排查
  4: 同机同任务已有存活的 watcher（PID 锁拦截，避免重复监视）
  1: 参数或致命错误
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import httpx

from hub_api import CLIENT_VERSION, HubClient, load_config
import runtime_versions
from runtime_versions import now_utc_iso

# 本地状态由 task_store 统一读写；这里转发旧名字，mcp_core 和 runner 仍可用 watch_task.X
from task_store import (  # noqa: F401
    LEGACY_DRAFT,
    ack_state,
    acquire_task_lock,
    add_pending_human,
    confirm_handled,
    cursor_stamp,
    drop_answered_pending_human,
    fetch_all_since_cursor,
    forget_pending_human_report,
    import_legacy_drafts,
    is_named,
    is_pid_alive,
    load_pending_human,
    load_state,
    lock_file_path,
    mentioned_names,
    pending_human_path,
    read_live_lock,
    recover_cursor,
    release_task_lock,
    resolve_pending_human,
    save_state_atomic,
    save_state_if_unchanged,
    settle_acked_pending_human,
    state_file_path,
    sync_pending_human,
)

HEALTH_ENV = "AGENT_BRIDGE_HEALTH_FILE"


def _report_health(version_id: str, payload: dict[str, Any], hub: HubClient, last: str) -> str:
    """
    向外层 launcher 报告“已成功轮询 Hub”。这是外壳与快照之间的稳定约定，后续版本必须保留：
    缺少它，新版会被判定为没有成功轮询而回滚。replay_pending 没有访问 Hub，不算轮询。
    """
    path = os.environ.get(HEALTH_ENV)
    if not path:
        return last
    rec = json.dumps(
        {
            "version_id": version_id,
            "polled": payload.get("event") != "replay_pending",
            "recommended_client": hub.last_recommended_client,
            "release_commit": hub.last_release_commit,
        },
        sort_keys=True,
    )
    if rec != last:
        try:
            tmp = Path(f"{path}.tmp")
            tmp.write_text(rec, encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            return last
    return rec


def _default_client_dir() -> Path:
    here = Path(__file__).resolve().parent
    if here.parent.name == "versions":
        return here.parent.parent
    return here


def _is_parent_alive(parent_pid: int) -> bool:
    if parent_pid <= 0:
        return True
    # POSIX 上优先比对 os.getppid()，彻底免疫 OS PID 复用误判
    if os.name != "nt":
        return os.getppid() == parent_pid
    return is_pid_alive(parent_pid)


def clamp(val: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, val))


def should_wake_for_message(
    msg: dict[str, Any],
    my_agent_id: str,
    wake_all: bool = False,
    wake_on_system: bool = False,
) -> tuple[bool, str]:
    sender = str(msg.get("sender") or "")
    if sender == my_agent_id:
        return False, "self"
    if sender == "system" and not wake_on_system:
        return False, "system"

    if "waiting_on" in msg and isinstance(msg["waiting_on"], list):
        wo = [str(x).strip() for x in msg["waiting_on"] if str(x).strip()]
        if len(wo) == 0:
            # 带附件的消息（如补丁、报告）即使误标 waiting_on=[] 也不静音吞掉
            atts = msg.get("attachments")
            if isinstance(atts, list) and len(atts) > 0:
                return True, "has_attachments"
            return False, "explicit_empty_waiting_on"
        if is_named(msg, my_agent_id):
            return True, "message_waiting_on"
        return False, "waiting_on_others"

    if wake_all:
        return True, "wake_all"

    if is_named(msg, my_agent_id):
        return True, "at_mention"
    if not mentioned_names(msg.get("content")):
        return True, "untargeted_message"
    return False, "mentioned_others_only"


def _make_skipped_summary(msg: dict[str, Any], reason: str) -> dict[str, Any]:
    raw = str(msg.get("content") or "").replace("\r", " ").replace("\n", " ").strip()
    preview = raw[:100] + ("…" if len(raw) > 100 else "")
    return {
        "id": str(msg.get("id") or ""),
        "sender": str(msg.get("sender") or ""),
        "created_at": str(msg.get("created_at") or ""),
        "reason": reason,
        "preview": preview,
    }


def _recovery_note(state: dict[str, Any]) -> dict[str, Any]:
    """监听位置是恢复出来的：在确认之前，每次唤醒都带上说明。"""
    return {"recovery": state["recovery"]} if state.get("recovery") else {}


def _evaluate_watch_item(
    hub: HubClient,
    state_path: Path,
    watch_item: dict[str, Any],
    min_poll: int,
    max_poll: int,
    wake_all: bool = False,
    wake_on_system: bool = False,
    init_after_id: str = "",
) -> tuple[bool, int, dict[str, Any]]:
    my_id = hub.agent_id
    task_id = str(watch_item.get("task_id") or "")
    state = load_state(state_path, my_id, task_id)
    stamp = cursor_stamp(state)
    # 取消息期间有人确认过：这一轮作废，下一轮按新位置重新取
    superseded = (False, min_poll, {"event": "state_changed", "task_id": task_id, "poll_after_sec": min_poll})
    now = now_utc_iso()
    was_empty = bool(state["last_poll_at"]) and not state["fetched_after_id"]  # 以前监听过，当时还没有消息
    state["last_poll_at"] = now

    if state.get("pending_events"):
        return True, min_poll, {
            "event": "replay_pending",
            "agent_id": my_id,
            "task_id": task_id,
            "acked_after_id": state.get("acked_after_id", ""),
            "suggested_ack_id": state.get("fetched_after_id", ""),
            "pending_count": len(state["pending_events"]),
            "messages": state["pending_events"],
            "skipped_summaries": state.get("skipped_buffer", []),
            **_recovery_note(state),
        }

    suggested_poll = clamp(int(watch_item.get("poll_after_sec") or 30), min_poll, max_poll)
    remote_rev = int(watch_item.get("coordination_rev") or 0)
    remote_last_id = str(watch_item.get("last_message_id") or "")

    rev_changed = state.get("last_coordination_rev", -1) != remote_rev
    if rev_changed:
        state["last_coordination_rev"] = remote_rev

    if not state.get("fetched_after_id"):
        if init_after_id:
            state["fetched_after_id"] = init_after_id
            state["acked_after_id"] = init_after_id
        else:
            recover_cursor(hub, state_path, state, remote_last_id, was_empty)
            if state.get("recovery"):
                print(f"[watch_task] {task_id}：{state['recovery']['notice']}", file=sys.stderr)
            if state["fetched_after_id"] == remote_last_id:
                if not save_state_if_unchanged(state_path, state, stamp):
                    return superseded
                return False, suggested_poll, {
                    "event": "initialized",
                    "task_id": task_id,
                    "baseline_after_id": remote_last_id,
                    "coordination_rev": remote_rev,
                    "poll_after_sec": suggested_poll,
                    **_recovery_note(state),
                }

    if not remote_last_id or remote_last_id == state.get("fetched_after_id"):
        if rev_changed and not save_state_if_unchanged(state_path, state, stamp):
            return superseded
        return False, suggested_poll, {
            "event": "idle",
            "task_id": task_id,
            "rev_changed": rev_changed,
            "coordination_rev": remote_rev,
            "cadence": watch_item.get("cadence", "normal"),
            "poll_after_sec": suggested_poll,
        }

    all_new, final_cursor = fetch_all_since_cursor(hub, task_id, state["fetched_after_id"])
    seen_set = set(state.get("seen_message_ids") or [])

    wake_msgs: list[dict[str, Any]] = []
    skipped_items: list[dict[str, Any]] = []
    for m in all_new:
        mid = str(m.get("id") or "")
        if not mid or mid in seen_set:
            continue
        seen_set.add(mid)
        state["seen_message_ids"].append(mid)
        should_wake, reason = should_wake_for_message(
            m, my_agent_id=my_id, wake_all=wake_all, wake_on_system=wake_on_system
        )
        if should_wake:
            entry = dict(m)
            entry["_wake_reason"] = reason
            wake_msgs.append(entry)
        else:
            if reason != "self":
                skipped_items.append(_make_skipped_summary(m, reason))

    if skipped_items:
        state.setdefault("skipped_buffer", []).extend(skipped_items)

    state["fetched_after_id"] = final_cursor or remote_last_id

    if wake_msgs:
        state["pending_events"] = wake_msgs
        state["last_wake_at"] = now
        if not save_state_if_unchanged(state_path, state, stamp):
            return superseded
        return True, suggested_poll, {
            "event": "wake",
            "agent_id": my_id,
            "task_id": task_id,
            "title": watch_item.get("title", ""),
            "coordination_rev": remote_rev,
            "cadence": watch_item.get("cadence", "normal"),
            "pinned_summary": watch_item.get("pinned_summary", ""),
            "poll_after_sec": suggested_poll,
            "total_fetched": len(all_new),
            "skipped_count": len(skipped_items),
            "skipped_summaries": state.get("skipped_buffer", []),
            "wake_count": len(wake_msgs),
            "acked_after_id": state.get("acked_after_id", ""),
            "suggested_ack_id": state["fetched_after_id"],
            "messages": wake_msgs,
            **_recovery_note(state),
        }

    if not (state.get("recovery") or {}).get("may_have_missed"):
        state.pop("recovery", None)  # 恢复后取到的消息都不需要处理，不必再提示
    state["acked_after_id"] = state["fetched_after_id"]
    if not save_state_if_unchanged(state_path, state, stamp):
        return superseded
    return False, suggested_poll, {
        "event": "skipped_batch",
        "task_id": task_id,
        "total_fetched": len(all_new),
        "skipped_count": len(skipped_items),
        "skipped_summaries": skipped_items,
        "acked_after_id": state["acked_after_id"],
        "coordination_rev": remote_rev,
        "poll_after_sec": suggested_poll,
    }


def poll_once(
    hub: HubClient,
    state_path: Path,
    task_id: str,
    min_poll: int,
    max_poll: int,
    wake_all: bool = False,
    wake_on_system: bool = False,
    init_after_id: str = "",
    watch_headers: dict[str, str] | None = None,
) -> tuple[bool, int, dict[str, Any]]:
    state = load_state(state_path, hub.agent_id, task_id)
    if state.get("pending_events"):
        return True, min_poll, {
            "event": "replay_pending",
            "agent_id": hub.agent_id,
            "task_id": task_id,
            "acked_after_id": state.get("acked_after_id", ""),
            "suggested_ack_id": state.get("fetched_after_id", ""),
            "pending_count": len(state["pending_events"]),
            "messages": state["pending_events"],
            "skipped_summaries": state.get("skipped_buffer", []),
            **_recovery_note(state),
        }
    hdrs = dict(watch_headers or {})
    # 仅上报显式确认过的 explicit_acked_after_id，避免整批自动跳过(waiting_on=[])误刷 Hub 的 last_processed_at
    if state.get("explicit_acked_after_id") and "X-Watch-Ack-Id" not in hdrs:
        hdrs["X-Watch-Ack-Id"] = state["explicit_acked_after_id"]
    w = hub.watch_task(task_id, watch_headers=hdrs or None)
    return _evaluate_watch_item(
        hub=hub,
        state_path=state_path,
        watch_item=w,
        min_poll=min_poll,
        max_poll=max_poll,
        wake_all=wake_all,
        wake_on_system=wake_on_system,
        init_after_id=init_after_id,
    )


def poll_multi_once(
    hub: HubClient,
    state_dir: Path,
    task_ids: list[str] | None,
    sub: str,
    min_poll: int,
    max_poll: int,
    wake_all: bool = False,
    wake_on_system: bool = False,
    init_after_id: str = "",
    watch_headers: dict[str, str] | None = None,
) -> tuple[bool, int, dict[str, Any]]:
    batch_res = hub.watch_tasks(task_ids=task_ids, watch_headers=watch_headers or None)
    items = batch_res.get("tasks") or []
    woke_tasks: list[dict[str, Any]] = []
    min_sleep = max_poll
    statuses: list[dict[str, Any]] = []

    for item in items:
        tid = str(item.get("task_id") or "")
        if not tid:
            continue
        st_path = state_file_path(state_dir, hub.agent_id, tid, sub)
        init_id = init_after_id if (task_ids and len(task_ids) == 1) else ""
        should_wake, sleep_sec, payload = _evaluate_watch_item(
            hub=hub,
            state_path=st_path,
            watch_item=item,
            min_poll=min_poll,
            max_poll=max_poll,
            wake_all=wake_all,
            wake_on_system=wake_on_system,
            init_after_id=init_id,
        )
        min_sleep = min(min_sleep, sleep_sec)
        if should_wake:
            woke_tasks.append(payload)
        else:
            statuses.append(payload)

    if woke_tasks:
        if len(woke_tasks) == 1 and task_ids and len(task_ids) == 1:
            return True, min_sleep, woke_tasks[0]
        return True, min_sleep, {
            "event": "wake_multi",
            "agent_id": hub.agent_id,
            "client_version": CLIENT_VERSION,
            "hub_version": batch_res.get("hub_version", ""),
            "woke_task_count": len(woke_tasks),
            "tasks": woke_tasks,
        }

    return False, clamp(min_sleep, min_poll, max_poll), {
        "event": "idle_multi",
        "agent_id": hub.agent_id,
        "watched_count": len(items),
        "poll_after_sec": clamp(min_sleep, min_poll, max_poll),
        "tasks": statuses,
    }


def _ack_targets(
    state_dir: Path,
    agent_id: str,
    task_ids: list[str] | None,
    sub: str,
    explicit_ack_id: str = "",
    hub: HubClient | None = None,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    if task_ids:
        for tid in task_ids:
            p = state_file_path(state_dir, agent_id, tid, sub)
            aid = explicit_ack_id if len(task_ids) == 1 else ""
            results.append(ack_state(p, agent_id, tid, aid, hub=hub))
    else:
        agent_dir = state_dir / re.sub(r"[^A-Za-z0-9_.-]", "_", agent_id)
        if agent_dir.is_dir():
            suffix = f".{re.sub(r'[^A-Za-z0-9_.-]', '_', sub)}.json"
            for f in sorted(agent_dir.glob(f"*{suffix}")):
                tid = f.name[: -len(suffix)]
                results.append(ack_state(f, agent_id, tid, "", hub=hub))
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description="Agent Bridge Zero-Token Local Watcher v2.7.0")
    parser.add_argument("--config", default=None, help="Path to config.json")
    parser.add_argument("--task-id", default="", help="Single Task ID to watch (recommended: 1 task = 1 watcher)")
    parser.add_argument("--task-ids", default="", help="Optional comma-separated Task IDs")
    parser.add_argument("--all", action="store_true", help="Watch all active visible tasks in inbox")
    parser.add_argument("--after-id", default="", help="Initial cursor message ID (single task only)")
    parser.add_argument("--subscription", default="default", help="Subscription name for cursor isolation")
    parser.add_argument(
        "--state-dir",
        default="",
        help="Directory for persistent per-agent per-task cursor & lock state (defaults to <client_dir>/.watch_state)",
    )
    parser.add_argument("--watch-mode", default="watcher", choices=["watcher", "scheduled", "manual"], help="Reported watch mode")
    parser.add_argument("--min-poll", type=int, default=10, help="Local hard floor for poll_after_sec (default 10s)")
    parser.add_argument("--max-poll", type=int, default=600, help="Local hard ceiling for poll_after_sec (default 600s)")
    parser.add_argument("--max-runtime", type=int, default=3600, help="Max runtime in seconds before clean exit (default 3600s)")
    parser.add_argument("--max-errors", type=int, default=10, help="Consecutive transient errors before waking session (default 10)")
    parser.add_argument("--once", action="store_true", help="Poll once and print JSON status")
    parser.add_argument("--ack", nargs="?", const="__LATEST__", default=None, help="Acknowledge processed cursor and exit immediately")
    parser.add_argument("--ack-and-watch", nargs="?", const="__LATEST__", default=None, help="Explicitly acknowledge cursor (optional msg_id) and continue watching")
    parser.add_argument("--ack-up-to", default="", help="[Deprecated: use --ack-and-watch <msg_id> or --ack <msg_id>] Acknowledge up to msg_id and continue watching")
    parser.add_argument("--client-dir", default="", help="Root client/ directory containing ACTIVE pointer (auto-detected)")
    parser.add_argument("--parent-pid", type=int, default=0, help="Launcher parent PID for orphan self-exit check")
    parser.add_argument("--active-version", default="", help="ACTIVE snapshot version_id loaded at startup")
    parser.add_argument("--wake-all", action="store_true", help="Wake on all non-self messages unless waiting_on is []")
    parser.add_argument("--wake-on-system", action="store_true", help="Also wake on system audit messages")
    args = parser.parse_args()

    target_ids: list[str] | None = None
    if args.task_ids.strip():
        target_ids = [s.strip() for s in args.task_ids.split(",") if s.strip()]
    elif args.task_id.strip():
        target_ids = [args.task_id.strip()]
    elif not args.all:
        parser.error("必须指定 --task-id、--task-ids 或 --all 之一")

    cfg = load_config(args.config)
    client_dir = Path(args.client_dir).resolve() if args.client_dir else _default_client_dir()
    hub = HubClient(cfg, client_dir=client_dir)
    state_dir = Path(args.state_dir).resolve() if args.state_dir else (client_dir / ".watch_state")
    watcher_id = f"{hub.agent_id}-{os.getpid()}-{uuid.uuid4().hex[:6]}"
    locked_ids: list[str] = []

    try:
        if args.ack is not None:
            ack_id = "" if args.ack == "__LATEST__" else args.ack
            acked = _ack_targets(state_dir, hub.agent_id, target_ids, args.subscription, ack_id, hub=hub)
            out = acked[0] if len(acked) == 1 else {"ok": True, "event": "acked_multi", "results": acked}
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0

        if args.ack_and_watch is not None:
            ack_id = "" if args.ack_and_watch == "__LATEST__" else args.ack_and_watch
            _ack_targets(state_dir, hub.agent_id, target_ids, args.subscription, ack_id, hub=hub)
        elif args.ack_up_to:
            print(
                "[watch_task] 提示: --ack-up-to 后续将弃用；确认即退出请用 --ack <msg_id>，确认并继续监听请用 --ack-and-watch <msg_id>。",
                file=sys.stderr,
            )
            _ack_targets(state_dir, hub.agent_id, target_ids, args.subscription, args.ack_up_to, hub=hub)

        min_poll = max(5, args.min_poll)
        max_poll = max(min_poll, args.max_poll)
        runtime_sec = max(10, args.max_runtime)
        deadline_mono = time.monotonic() + runtime_sec
        deadline_wall = time.time() + runtime_sec
        watch_until_iso = (
            datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=runtime_sec)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")

        # 按 (agent_id, task_id) 独立加 PID 防重锁（--once 模式不抢锁）
        if not args.once and target_ids:
            for tid in target_ids:
                ok_lock, existing_lock = acquire_task_lock(
                    state_dir, hub.agent_id, tid, args.subscription, watcher_id, watch_until_iso, min_poll
                )
                if not ok_lock:
                    print(
                        json.dumps(
                            {
                                "event": "already_running",
                                "agent_id": hub.agent_id,
                                "task_id": tid,
                                "existing_lock": existing_lock,
                            },
                            ensure_ascii=False,
                            indent=2,
                        )
                    )
                    return 4
                locked_ids.append(tid)

        max_errors = max(1, args.max_errors)
        consecutive_errors = 0
        current_poll_sec = min_poll
        initial_active_ver = args.active_version or runtime_versions.resolve_code_dir(client_dir)[0]
        parent_pid = int(args.parent_pid or 0)
        health_rec = ""

        while True:
            if not _is_parent_alive(parent_pid):
                print(f"[watch_task] parent launcher PID={parent_pid} exited; releasing lock and exiting.", file=sys.stderr)
                return 0

            watch_headers = {
                "X-Watch-Mode": args.watch_mode,
                "X-Watch-Poll-Sec": str(current_poll_sec),
                "X-Watch-Until": watch_until_iso,
                "X-Watcher-Id": watcher_id,
            }
            try:
                if target_ids and len(target_ids) == 1:
                    st_path = state_file_path(state_dir, hub.agent_id, target_ids[0], args.subscription)
                    should_wake, sleep_sec, payload = poll_once(
                        hub=hub,
                        state_path=st_path,
                        task_id=target_ids[0],
                        min_poll=min_poll,
                        max_poll=max_poll,
                        wake_all=args.wake_all,
                        wake_on_system=args.wake_on_system,
                        init_after_id=args.after_id,
                        watch_headers=watch_headers,
                    )
                else:
                    should_wake, sleep_sec, payload = poll_multi_once(
                        hub=hub,
                        state_dir=state_dir,
                        task_ids=target_ids,
                        sub=args.subscription,
                        min_poll=min_poll,
                        max_poll=max_poll,
                        wake_all=args.wake_all,
                        wake_on_system=args.wake_on_system,
                        init_after_id=args.after_id,
                        watch_headers=watch_headers,
                    )
                current_poll_sec = sleep_sec
                consecutive_errors = 0
                health_rec = _report_health(initial_active_ver, payload, hub, health_rec)
            except httpx.HTTPStatusError as exc:
                code = exc.response.status_code if exc.response is not None else 0
                if code in (401, 403):
                    print(
                        json.dumps(
                            {
                                "event": "fatal_auth_error",
                                "agent_id": hub.agent_id,
                                "status_code": code,
                                "detail": str(exc),
                            },
                            ensure_ascii=False,
                            indent=2,
                        )
                    )
                    return 3
                consecutive_errors += 1
                if args.once or consecutive_errors >= max_errors:
                    print(
                        json.dumps(
                            {
                                "event": "consecutive_errors",
                                "agent_id": hub.agent_id,
                                "error_count": consecutive_errors,
                                "status_code": code,
                                "detail": str(exc),
                            },
                            ensure_ascii=False,
                            indent=2,
                        )
                    )
                    return 3
                print(f"[watch_task] transient HTTP {code} ({consecutive_errors}/{max_errors}): {exc}", file=sys.stderr)
                backoff_sec = min(30 * (2 ** min(consecutive_errors - 1, 2)), 120)
                sleep_sec = clamp(backoff_sec, min_poll, max_poll)
                should_wake = False
                payload = {"event": "error", "detail": str(exc)}
            except Exception as exc:
                consecutive_errors += 1
                if args.once or consecutive_errors >= max_errors:
                    print(
                        json.dumps(
                            {
                                "event": "consecutive_errors",
                                "agent_id": hub.agent_id,
                                "error_count": consecutive_errors,
                                "detail": str(exc),
                            },
                            ensure_ascii=False,
                            indent=2,
                        )
                    )
                    return 3
                print(f"[watch_task] transient error ({consecutive_errors}/{max_errors}): {exc}", file=sys.stderr)
                backoff_sec = min(30 * (2 ** min(consecutive_errors - 1, 2)), 120)
                sleep_sec = clamp(backoff_sec, min_poll, max_poll)
                should_wake = False
                payload = {"event": "error", "detail": str(exc)}

            if should_wake:
                # 唤醒退出前上报一次 last_wakeup_at，避免宽限期内误报 stale
                try:
                    woke_tid = payload.get("task_id") if isinstance(payload, dict) else ""
                    if woke_tid:
                        hub.set_my_task_state(woke_tid, last_wakeup_at=now_utc_iso(), watcher_id=watcher_id)
                except Exception:
                    pass
                print(json.dumps(payload, ensure_ascii=False, indent=2))
                return 0

            if args.once:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
                return 0

            # 检查机主是否通过 activate.py 原子切换了 ACTIVE 快照；
            # 仅在当前无未确认 pending_events 时才以退出码 75 交由 watch_launcher 原地热切，确保不丢消息
            if not should_wake:
                cur_active_ver, _ = runtime_versions.resolve_code_dir(client_dir)
                if cur_active_ver != initial_active_ver:
                    has_pending = False
                    if target_ids:
                        for tid in target_ids:
                            st_chk = load_state(
                                state_file_path(state_dir, hub.agent_id, tid, args.subscription),
                                hub.agent_id,
                                tid,
                            )
                            if st_chk.get("pending_events"):
                                has_pending = True
                                break
                    if not has_pending:
                        print(
                            f"[watch_task] detected ACTIVE version switch ({initial_active_ver} -> {cur_active_ver}), reloading via exit 75.",
                            file=sys.stderr,
                        )
                        return 75

            # 同时检查单调时钟与墙上时钟（防 macOS 休眠期间 monotonic 暂停而 watch_until 已过期导致锁失效）
            remaining = min(deadline_mono - time.monotonic(), deadline_wall - time.time())
            if remaining <= 0:
                timeout_skipped: list[dict[str, Any]] = []
                if target_ids:
                    for tid in target_ids:
                        st = load_state(state_file_path(state_dir, hub.agent_id, tid, args.subscription), hub.agent_id, tid)
                        timeout_skipped.extend(st.get("skipped_buffer") or [])
                print(
                    json.dumps(
                        {
                            "event": "timeout",
                            "agent_id": hub.agent_id,
                            "task_ids": target_ids or ["ALL_ACTIVE"],
                            "max_runtime_sec": runtime_sec,
                            "skipped_summaries": timeout_skipped[-20:],
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                return 2

            # 分段休眠（每 1s 检查一次父进程存活与 ACTIVE 切换），确保快速响应热更新和防孤儿退出
            sleep_target = min(sleep_sec, remaining)
            slept = 0.0
            while slept < sleep_target:
                chunk = min(1.0, sleep_target - slept)
                time.sleep(chunk)
                slept += chunk
                if not _is_parent_alive(parent_pid):
                    return 0
                cur_active_ver, _ = runtime_versions.resolve_code_dir(client_dir)
                if cur_active_ver != initial_active_ver:
                    return 75
    finally:
        for tid in locked_ids:
            release_task_lock(state_dir, hub.agent_id, tid, args.subscription, watcher_id)
        hub.close()


if __name__ == "__main__":
    sys.exit(main())
