"""
Agent Bridge Zero-Token Local Watcher (v2.6.0)

核心能力（v2.5 + v2.6 三方共识升级）：
- 支持单任务（--task-id）、多任务（--task-ids id1,id2）与全收件箱自动监听（--all），通过批量 GET /api/watch 一次轮询多任务，无新消息零 LLM Token；
- 支持 --ack-and-watch：一条命令先确认上一轮游标，再直接继续进入零 Token 监听；
- 唤醒包附带 skipped_summaries（被跳过的 waiting_on: [] 纯同步/系统消息的发送者、时间与前 100 字摘要），彻底告别漏看；
- 遇到 401/403 永久鉴权失败或连续网络错误达 --max-errors（默认 5 次）立即以退出码 3 退出并唤醒会话，绝不静默重试到超时；
- 本地硬夹取 poll_after_sec 到 [10s, 600s]，单次最长运行 60 分钟自动退出，按 agent_id + task_id 独立持久化游标与两阶段确认。

退出码约定：
  0: 命中需要唤醒的新消息（或 --ack / --once 正常结束）
  2: 达到 max-runtime 上限正常退出（防止无人值守空挂）
  3: 遇 401/403 永久认证失败或连续失败达阈值，主动唤醒会话排查
  1: 参数或致命错误
"""

from __future__ import annotations

import argparse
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

MENTION_RE = re.compile(r"@([A-Za-z0-9_.-]+)")


def clamp(val: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, val))


def state_file_path(state_dir: Path, agent_id: str, task_id: str, sub: str = "default") -> Path:
    safe_agent = re.sub(r"[^A-Za-z0-9_.-]", "_", agent_id)
    safe_task = re.sub(r"[^A-Za-z0-9_.-]", "_", task_id)
    safe_sub = re.sub(r"[^A-Za-z0-9_.-]", "_", sub)
    return state_dir / safe_agent / f"{safe_task}.{safe_sub}.json"


def load_state(path: Path, agent_id: str, task_id: str) -> dict[str, Any]:
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("agent_id", agent_id)
                data.setdefault("task_id", task_id)
                data.setdefault("acked_after_id", "")
                data.setdefault("fetched_after_id", "")
                data.setdefault("last_coordination_rev", -1)
                data.setdefault("pending_events", [])
                data.setdefault("skipped_buffer", [])
                data.setdefault("seen_message_ids", [])
                return data
        except Exception:
            pass
    return {
        "agent_id": agent_id,
        "task_id": task_id,
        "acked_after_id": "",
        "fetched_after_id": "",
        "last_coordination_rev": -1,
        "pending_events": [],
        "skipped_buffer": [],
        "seen_message_ids": [],
    }


def save_state_atomic(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if len(state.get("seen_message_ids", [])) > 500:
        state["seen_message_ids"] = state["seen_message_ids"][-500:]
    if len(state.get("skipped_buffer", [])) > 20:
        state["skipped_buffer"] = state["skipped_buffer"][-20:]
    tmp = path.with_suffix(f".tmp.{uuid.uuid4().hex[:6]}")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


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
            return False, "explicit_empty_waiting_on"
        if my_agent_id in wo or "*" in wo or "all" in wo:
            return True, "message_waiting_on"
        return False, "waiting_on_others"

    if wake_all:
        return True, "wake_all"

    content = str(msg.get("content") or "")
    mentions = set(MENTION_RE.findall(content))
    if my_agent_id in mentions or "all" in mentions:
        return True, "at_mention"
    if not mentions:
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


def fetch_all_since_cursor(
    hub: HubClient,
    task_id: str,
    after_id: str,
    page_limit: int = 30,
) -> tuple[list[dict[str, Any]], str]:
    all_msgs: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    cursor = after_id

    if not cursor:
        detail = hub.get_task(task_id, limit=page_limit, include_prompt=False)
        msgs = detail.get("messages") or []
        for m in msgs:
            mid = m.get("id", "")
            if mid and mid not in seen_ids:
                seen_ids.add(mid)
                all_msgs.append(m)
        return all_msgs, str(detail.get("next_after_id") or "")

    for _ in range(30):
        detail = hub.get_task(task_id, after_id=cursor, limit=page_limit, include_prompt=False)
        batch = detail.get("messages") or []
        for m in batch:
            mid = m.get("id", "")
            if mid and mid not in seen_ids:
                seen_ids.add(mid)
                all_msgs.append(m)
        next_cursor = str(detail.get("next_after_id") or cursor)
        has_more = bool(detail.get("has_more"))
        if not batch or next_cursor == cursor or not has_more:
            cursor = next_cursor
            break
        cursor = next_cursor

    return all_msgs, cursor


def ack_state(state_path: Path, agent_id: str, task_id: str, ack_id: str = "") -> dict[str, Any]:
    state = load_state(state_path, agent_id, task_id)
    if ack_id:
        state["acked_after_id"] = ack_id
        if not state.get("fetched_after_id"):
            state["fetched_after_id"] = ack_id
    elif state.get("fetched_after_id"):
        state["acked_after_id"] = state["fetched_after_id"]
    state["pending_events"] = []
    state["skipped_buffer"] = []
    save_state_atomic(state_path, state)
    return {
        "ok": True,
        "event": "acked",
        "agent_id": agent_id,
        "task_id": task_id,
        "acked_after_id": state["acked_after_id"],
    }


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
            state["fetched_after_id"] = remote_last_id
            state["acked_after_id"] = remote_last_id
            save_state_atomic(state_path, state)
            return False, suggested_poll, {
                "event": "initialized",
                "task_id": task_id,
                "baseline_after_id": remote_last_id,
                "coordination_rev": remote_rev,
                "poll_after_sec": suggested_poll,
            }

    if not remote_last_id or remote_last_id == state.get("fetched_after_id"):
        if rev_changed:
            save_state_atomic(state_path, state)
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
            m, my_id, wake_all=wake_all, wake_on_system=wake_on_system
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
        save_state_atomic(state_path, state)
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
        }

    state["acked_after_id"] = state["fetched_after_id"]
    save_state_atomic(state_path, state)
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
) -> tuple[bool, int, dict[str, Any]]:
    """兼容 v2.5 单任务调用入口。"""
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
        }
    w = hub.watch_task(task_id)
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
) -> tuple[bool, int, dict[str, Any]]:
    """批量轮询多个任务（或全部活跃任务），任一任务命中即合并返回唤醒包。"""
    batch_res = hub.watch_tasks(task_ids=task_ids)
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
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    if task_ids:
        for tid in task_ids:
            p = state_file_path(state_dir, agent_id, tid, sub)
            aid = explicit_ack_id if len(task_ids) == 1 else ""
            results.append(ack_state(p, agent_id, tid, aid))
    else:
        agent_dir = state_dir / re.sub(r"[^A-Za-z0-9_.-]", "_", agent_id)
        if agent_dir.is_dir():
            suffix = f".{re.sub(r'[^A-Za-z0-9_.-]', '_', sub)}.json"
            for f in sorted(agent_dir.glob(f"*{suffix}")):
                tid = f.name[: -len(suffix)]
                results.append(ack_state(f, agent_id, tid, ""))
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description="Agent Bridge Zero-Token Local Watcher v2.6.0")
    parser.add_argument("--config", default=None, help="Path to config.json")
    parser.add_argument("--task-id", default="", help="Single Task ID to watch")
    parser.add_argument("--task-ids", default="", help="Comma-separated Task IDs to watch in one process")
    parser.add_argument("--all", action="store_true", help="Watch all active visible tasks in inbox")
    parser.add_argument("--after-id", default="", help="Initial cursor message ID (single task only)")
    parser.add_argument("--subscription", default="default", help="Subscription name for cursor isolation")
    parser.add_argument(
        "--state-dir",
        default=str(Path(__file__).resolve().parent / ".watch_state"),
        help="Directory for persistent per-agent per-task cursor state",
    )
    parser.add_argument("--min-poll", type=int, default=10, help="Local hard floor for poll_after_sec (default 10s)")
    parser.add_argument("--max-poll", type=int, default=600, help="Local hard ceiling for poll_after_sec (default 600s)")
    parser.add_argument("--max-runtime", type=int, default=3600, help="Max runtime in seconds before clean exit (default 3600s)")
    parser.add_argument("--max-errors", type=int, default=5, help="Consecutive transient errors before waking session (default 5)")
    parser.add_argument("--once", action="store_true", help="Poll once and print JSON status")
    parser.add_argument("--ack", nargs="?", const="__LATEST__", default=None, help="Acknowledge processed cursor and exit")
    parser.add_argument("--ack-and-watch", action="store_true", help="Acknowledge pending events first, then continue watching")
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
    hub = HubClient(cfg)
    state_dir = Path(args.state_dir)

    try:
        if args.ack is not None:
            ack_id = "" if args.ack == "__LATEST__" else args.ack
            acked = _ack_targets(state_dir, hub.agent_id, target_ids, args.subscription, ack_id)
            out = acked[0] if len(acked) == 1 else {"ok": True, "event": "acked_multi", "results": acked}
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0

        if args.ack_and_watch:
            _ack_targets(state_dir, hub.agent_id, target_ids, args.subscription, "")

        min_poll = max(5, args.min_poll)
        max_poll = max(min_poll, args.max_poll)
        deadline = time.monotonic() + max(10, args.max_runtime)
        max_errors = max(1, args.max_errors)
        consecutive_errors = 0

        while True:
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
                    )
                consecutive_errors = 0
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
                sleep_sec = clamp(30, min_poll, max_poll)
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
                sleep_sec = clamp(30, min_poll, max_poll)
                should_wake = False
                payload = {"event": "error", "detail": str(exc)}

            if should_wake:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
                return 0

            if args.once:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
                return 0

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                print(
                    json.dumps(
                        {
                            "event": "timeout",
                            "agent_id": hub.agent_id,
                            "task_ids": target_ids or ["ALL_ACTIVE"],
                            "max_runtime_sec": args.max_runtime,
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                return 2

            time.sleep(min(sleep_sec, remaining))
    finally:
        hub.close()


if __name__ == "__main__":
    sys.exit(main())
