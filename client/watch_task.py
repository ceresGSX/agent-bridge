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
import contextlib
import ctypes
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

# @ 前面紧跟字母数字的是邮箱，后面紧跟 / 的是包名（如 @types/node），都不算点名
MENTION_RE = re.compile(r"(?<![A-Za-z0-9_.+-])@([A-Za-z0-9][A-Za-z0-9_.-]*)(/?)")


def mentioned_names(text: Any) -> list[str]:
    """正文里 @ 到的名字，按出现顺序去重；句末标点不算进名字。唤醒、待办和发帖提醒都用这一个判断。"""
    return list(dict.fromkeys(name.rstrip("._-") for name, slash in MENTION_RE.findall(str(text or "")) if not slash))


def now_utc_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def clamp(val: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, val))


def is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return False
            exit_code = ctypes.c_ulong()
            ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            ctypes.windll.kernel32.CloseHandle(handle)
            return bool(ok and exit_code.value == 259)  # STILL_ACTIVE = 259
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def state_file_path(state_dir: Path, agent_id: str, task_id: str, sub: str = "default") -> Path:
    safe_agent = re.sub(r"[^A-Za-z0-9_.-]", "_", agent_id)
    safe_task = re.sub(r"[^A-Za-z0-9_.-]", "_", task_id)
    safe_sub = re.sub(r"[^A-Za-z0-9_.-]", "_", sub)
    return state_dir / safe_agent / f"{safe_task}.{safe_sub}.json"


def lock_file_path(state_dir: Path, agent_id: str, task_id: str, sub: str = "default") -> Path:
    """按 (agent_id, task_id) 统一加锁，不区分 subscription，防止不同订阅名重复监视同一任务。"""
    safe_agent = re.sub(r"[^A-Za-z0-9_.-]", "_", agent_id)
    safe_task = re.sub(r"[^A-Za-z0-9_.-]", "_", task_id)
    return state_dir / safe_agent / f"{safe_task}.lock"


def _is_watch_until_expired(watch_until: str) -> bool:
    s = (watch_until or "").strip()
    if not s:
        return False
    try:
        dt = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        # 留 60s 宽限期，过期则判定旧锁已失效（防止 OS 复用 PID 造成僵尸锁常驻）
        return dt + datetime.timedelta(seconds=60) < datetime.datetime.now(datetime.timezone.utc)
    except Exception:
        return False


def read_live_lock(state_dir: Path, agent_id: str, task_id: str, sub: str = "default") -> dict[str, Any] | None:
    """检查该 (agent_id, task_id) 是否已有存活的本地 watcher 进程。"""
    lp = lock_file_path(state_dir, agent_id, task_id)
    if not lp.is_file():
        return None
    try:
        raw = lp.read_text(encoding="utf-8").strip()
        if not raw:
            # 刚 O_EXCL 创建、内容尚未刷盘的极短窗口（<2s）不误删
            if time.time() - lp.stat().st_mtime < 2.0:
                return {"pid": -1, "initializing": True}
            lp.unlink(missing_ok=True)
            return None
        info = json.loads(raw)
        pid = int(info.get("pid") or 0)
        if _is_watch_until_expired(str(info.get("watch_until") or "")):
            lp.unlink(missing_ok=True)
            return None
        if pid == os.getpid() or is_pid_alive(pid):
            return info
        # 僵尸锁自动清理
        lp.unlink(missing_ok=True)
    except Exception:
        pass
    return None


def acquire_task_lock(
    state_dir: Path,
    agent_id: str,
    task_id: str,
    sub: str,
    watcher_id: str,
    watch_until: str,
    poll_sec: int,
) -> tuple[bool, dict[str, Any] | None]:
    existing = read_live_lock(state_dir, agent_id, task_id)
    if existing and int(existing.get("pid") or 0) != os.getpid():
        return False, existing
    lp = lock_file_path(state_dir, agent_id, task_id)
    lp.parent.mkdir(parents=True, exist_ok=True)
    info = {
        "pid": os.getpid(),
        "agent_id": agent_id,
        "task_id": task_id,
        "subscription": sub,
        "watcher_id": watcher_id,
        "started_at": now_utc_iso(),
        "watch_until": watch_until,
        "poll_sec": poll_sec,
    }
    payload = json.dumps(info, ensure_ascii=False, indent=2).encode("utf-8")
    # 使用 O_CREAT | O_EXCL 原子抢锁，避免并发启动竞态
    for attempt in range(2):
        try:
            fd = os.open(str(lp), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                os.write(fd, payload)
            finally:
                os.close(fd)
            return True, info
        except FileExistsError:
            cur = read_live_lock(state_dir, agent_id, task_id)
            if cur and int(cur.get("pid") or 0) != os.getpid():
                return False, cur
            # 本进程重入或刚清理完僵尸锁，重试一次
            lp.unlink(missing_ok=True)
    return False, read_live_lock(state_dir, agent_id, task_id)


def release_task_lock(state_dir: Path, agent_id: str, task_id: str, sub: str, watcher_id: str) -> None:
    lp = lock_file_path(state_dir, agent_id, task_id)
    if not lp.is_file():
        return
    try:
        info = json.loads(lp.read_text(encoding="utf-8"))
        if info.get("watcher_id") == watcher_id or int(info.get("pid") or 0) == os.getpid():
            lp.unlink(missing_ok=True)
    except Exception:
        pass


def load_state(path: Path, agent_id: str, task_id: str) -> dict[str, Any]:
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("agent_id", agent_id)
                data.setdefault("task_id", task_id)
                data.setdefault("acked_after_id", "")
                data.setdefault("explicit_acked_after_id", "")
                data.setdefault("fetched_after_id", "")
                data.setdefault("last_coordination_rev", -1)
                data.setdefault("last_poll_at", "")
                data.setdefault("last_wake_at", "")
                data.setdefault("last_acked_at", "")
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
        "explicit_acked_after_id": "",
        "fetched_after_id": "",
        "last_coordination_rev": -1,
        "last_poll_at": "",
        "last_wake_at": "",
        "last_acked_at": "",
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


def ack_state(
    state_path: Path,
    agent_id: str,
    task_id: str,
    ack_id: str = "",
    hub: HubClient | None = None,
) -> dict[str, Any]:
    state = load_state(state_path, agent_id, task_id)
    now = now_utc_iso()
    if ack_id:
        pending = state.get("pending_events") or []
        idx = -1
        for i, m in enumerate(pending):
            if str(m.get("id") or "") == ack_id:
                idx = i
                break
        if idx >= 0:
            state["acked_after_id"] = ack_id
            state["explicit_acked_after_id"] = ack_id
            state["pending_events"] = pending[idx + 1 :]
            if not state.get("fetched_after_id"):
                state["fetched_after_id"] = ack_id
        elif not state.get("fetched_after_id") or state.get("fetched_after_id") == ack_id:
            state["acked_after_id"] = ack_id
            state["explicit_acked_after_id"] = ack_id
            state["fetched_after_id"] = ack_id
            state["pending_events"] = []
        elif hub is not None:
            # 确认 ID 不在本地 pending_events 中：向 Hub 验证其是否严格晚于当前 fetched_after_id（防无效 ID 与游标回退，同时避免通过 MCP 先读到更新消息后反复重放）
            newer_msgs, _ = fetch_all_since_cursor(hub, task_id, state.get("fetched_after_id") or "")
            newer_ids = [str(m.get("id") or "") for m in newer_msgs]
            if ack_id in newer_ids:
                state["acked_after_id"] = ack_id
                state["explicit_acked_after_id"] = ack_id
                state["fetched_after_id"] = ack_id
                state["pending_events"] = []
            elif ack_id == state.get("acked_after_id"):
                state["explicit_acked_after_id"] = ack_id  # 幂等重复确认同一游标
            else:
                raise ValueError(
                    f"拒绝 --ack-up-to={ack_id}：该消息 ID 无效或早于本地已拉取游标 {state.get('fetched_after_id')}（禁止游标回退）"
                )
        else:
            raise ValueError(
                f"拒绝 --ack-up-to={ack_id}：本地 pending_events 中不存在该 ID 且无法联网校验顺序"
            )
    elif state.get("fetched_after_id"):
        state["acked_after_id"] = state["fetched_after_id"]
        state["explicit_acked_after_id"] = state["fetched_after_id"]
        state["pending_events"] = []
    if not state.get("pending_events"):
        state["skipped_buffer"] = []
    state["last_acked_at"] = now
    save_state_atomic(state_path, state)
    return {
        "ok": True,
        "event": "acked",
        "agent_id": agent_id,
        "task_id": task_id,
        "acked_after_id": state["acked_after_id"],
        "remaining_pending": len(state.get("pending_events") or []),
    }


# ---------------------------------------------------------------------------
# 待人工处理清单（v2.11.1）
# 游标 ACK 只表示“已读”；被点名却没有真正回复的消息另记在 <task>.pending_human.json，
# 由 codex_watch_runner 写入，由交互会话显式确认后清除。runner 与 MCP 是两个进程，读改写必须持锁。
# ---------------------------------------------------------------------------
LEGACY_DRAFT = "legacy_draft"


def _task_file(state_dir: Path, agent_id: str, task_id: str, suffix: str) -> Path:
    safe_agent = re.sub(r"[^A-Za-z0-9_.-]", "_", agent_id)
    safe_task = re.sub(r"[^A-Za-z0-9_.-]", "_", task_id)
    return state_dir / safe_agent / f"{safe_task}.{suffix}"


def pending_human_path(state_dir: Path, agent_id: str, task_id: str) -> Path:
    return _task_file(state_dir, agent_id, task_id, "pending_human.json")


def is_named(msg: dict[str, Any], agent_id: str) -> bool:
    """消息是否点名本节点：以 waiting_on 为准；没写 waiting_on 时看正文 @。显式 [] 表示免回复。"""
    wo = msg.get("waiting_on")
    names = [str(x).strip() for x in wo] if isinstance(wo, list) else mentioned_names(msg.get("content"))
    return bool({agent_id, "*", "all"} & set(names))


@contextlib.contextmanager
def _pending_human_lock(state_dir: Path, agent_id: str, task_id: str, timeout: float = 5.0):
    lp = _task_file(state_dir, agent_id, task_id, "pending_human.lock")
    lp.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    while True:
        try:
            os.close(os.open(str(lp), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            break
        except (FileExistsError, PermissionError):  # Windows 上正在删除的文件会报 PermissionError
            try:
                if time.time() - lp.stat().st_mtime > 30:  # 持锁只有毫秒级，超过 30 秒必是崩溃残留
                    lp.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            if time.monotonic() > deadline:
                raise TimeoutError(f"无法取得待办清单锁：{lp}")
            time.sleep(0.05)
    try:
        yield
    finally:
        lp.unlink(missing_ok=True)


def load_pending_human(state_dir: Path, agent_id: str, task_id: str) -> dict[str, Any]:
    """读取待办清单。文件损坏时抛错，不当作“没有待办”。"""
    p = pending_human_path(state_dir, agent_id, task_id)
    data: dict[str, Any] = {}
    if p.is_file():
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise ValueError(f"待办清单格式错误：{p}")
    data.setdefault("items", [])
    data.setdefault("resolved", [])  # 人工已确认、但 runner 还没推进游标的消息；推进成功才移除，不能按条数裁剪
    data.setdefault("hub", {})  # 上次向 Hub 上报的内容，用于补报和恢复
    return data


def _save_pending_human(state_dir: Path, agent_id: str, task_id: str, data: dict[str, Any]) -> None:
    p = pending_human_path(state_dir, agent_id, task_id)
    tmp = p.with_suffix(f".tmp.{uuid.uuid4().hex[:6]}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def add_pending_human(
    state_dir: Path, agent_id: str, task_id: str, msgs: list[dict[str, Any]], reason: str, detail: str = "", draft_path: str = ""
) -> int:
    """登记待办，按消息 ID 去重；人工已确认过的不再加回。返回当前待办条数。"""
    with _pending_human_lock(state_dir, agent_id, task_id):
        data = load_pending_human(state_dir, agent_id, task_id)
        known = {it.get("message_id"): it for it in data["items"]}
        for m in msgs:
            mid = str(m.get("id") or "")
            if not mid or mid in data["resolved"]:
                continue
            item = {
                "message_id": mid,
                "sender": str(m.get("sender") or ""),
                "created_at": str(m.get("created_at") or ""),
                "reason": reason,
                "detail": detail[:300],
                "draft_path": draft_path,
                "recorded_at": now_utc_iso(),
            }
            if mid in known:
                known[mid].update(item)
            else:
                data["items"].append(item)
        _save_pending_human(state_dir, agent_id, task_id, data)
        return len(data["items"])


def settle_acked_pending_human(state_dir: Path, agent_id: str, task_id: str, msg_ids: list[str]) -> None:
    """游标已推进过这些消息，不会再重放：待办标为 acked（之后确认时不必再记入 resolved），并移除对应的已确认记录。"""
    if not pending_human_path(state_dir, agent_id, task_id).is_file():
        return
    ids = set(msg_ids)
    with _pending_human_lock(state_dir, agent_id, task_id):
        data = load_pending_human(state_dir, agent_id, task_id)
        for it in data["items"]:
            if it.get("message_id") in ids:
                it["acked"] = True
        data["resolved"] = [mid for mid in data["resolved"] if mid not in ids]
        _save_pending_human(state_dir, agent_id, task_id, data)


def drop_answered_pending_human(state_dir: Path, agent_id: str, task_id: str, msg_ids: list[str]) -> None:
    """runner 自己已对这些消息发帖成功（例如上次重试耗尽、这次成功），撤掉对应待办。"""
    if not pending_human_path(state_dir, agent_id, task_id).is_file():
        return
    with _pending_human_lock(state_dir, agent_id, task_id):
        data = load_pending_human(state_dir, agent_id, task_id)
        keep = [it for it in data["items"] if it.get("message_id") not in msg_ids]
        if len(keep) != len(data["items"]):
            data["items"] = keep
            _save_pending_human(state_dir, agent_id, task_id, data)


def import_legacy_drafts(state_dir: Path, agent_id: str, task_id: str) -> None:
    """v2.11.0 及以前的草稿没有登记待办：只导入一次，提示机主确认。"""
    drafts_path = _task_file(state_dir, agent_id, task_id, "pending_drafts.json")
    if not drafts_path.is_file() or load_pending_human(state_dir, agent_id, task_id).get("legacy_imported"):
        return
    try:
        drafts = json.loads(drafts_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    with _pending_human_lock(state_dir, agent_id, task_id):
        data = load_pending_human(state_dir, agent_id, task_id)
        if data.get("legacy_imported"):
            return
        seen = {it.get("message_id") for it in data["items"]} | set(data["resolved"])
        old: list[dict[str, Any]] = []
        for d in drafts if isinstance(drafts, list) else []:
            mid = str(d.get("ack_up_to") or "") if isinstance(d, dict) and not d.get("tracked") else ""
            if mid and mid not in seen:
                seen.add(mid)
                old.append({"message_id": mid, "sender": "", "created_at": "", "reason": LEGACY_DRAFT, "detail": "",
                            "draft_path": str(drafts_path), "acked": True, "recorded_at": str(d.get("created_at") or "")})
        data["items"] = old + data["items"]
        data["legacy_imported"] = True
        _save_pending_human(state_dir, agent_id, task_id, data)


def resolve_pending_human(hub: HubClient, state_dir: Path, agent_id: str, task_id: str, ack_id: str) -> int:
    """
    人工显式确认到 ack_id：清除该条及更早的待办，返回剩余条数。
    先后顺序以 Hub 为准；查不到 ack_id 或无法判断先后的一律保留，宁可多提醒。
    """
    items = load_pending_human(state_dir, agent_id, task_id)["items"]
    done = {ack_id} & {str(it.get("message_id")) for it in items}
    for base in [str(it.get("message_id")) for it in items]:
        if len(items) == len(done):
            break
        try:
            later, _ = fetch_all_since_cursor(hub, task_id, base)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                continue  # 这条消息本身查不到，换下一条作起点
            raise
        order = [base] + [str(m.get("id") or "") for m in later]
        if ack_id in order:
            done |= set(order[: order.index(ack_id) + 1])
        break  # 清单按时间排列：ack_id 不在最早一条之后，就不会在更晚的之后
    with _pending_human_lock(state_dir, agent_id, task_id):
        data = load_pending_human(state_dir, agent_id, task_id)
        cleared = [it for it in data["items"] if it.get("message_id") in done]
        if cleared:
            data["items"] = [it for it in data["items"] if it.get("message_id") not in done]
            data["resolved"].extend(it["message_id"] for it in cleared if not it.get("acked"))
            _save_pending_human(state_dir, agent_id, task_id, data)
        return len(data["items"])


def forget_pending_human_report(state_dir: Path, agent_id: str, task_id: str) -> None:
    """本机刚手动改过 work_state：下次 sync 时重新核对 Hub 上的状态。"""
    with _pending_human_lock(state_dir, agent_id, task_id):
        data = load_pending_human(state_dir, agent_id, task_id)
        if data["hub"].get("key"):
            data["hub"]["key"] = ""
            _save_pending_human(state_dir, agent_id, task_id, data)


def sync_pending_human(hub: HubClient, state_dir: Path, agent_id: str, task_id: str) -> None:
    """
    让 Hub 上的 work_state 与本地待办一致：有待办则 waiting_human，清空后恢复。可反复调用；失败抛错，由下一轮补报。
    - 公开备注只用固定文案，不带草稿、原因或消息内容；旧版遗留草稿只在本机提示，不上报；
    - 不覆盖人工设的 working / paused / waiting_human；只恢复本函数自己设的状态和备注。
    """
    if not pending_human_path(state_dir, agent_id, task_id).is_file():
        return
    data = load_pending_human(state_dir, agent_id, task_id)
    items = [it for it in data["items"] if it.get("reason") != LEGACY_DRAFT]
    rep = data["hub"]
    key = f"{len(items)}:{items[-1].get('message_id')}" if items else ""
    if rep.get("key", "") == key and (items or not rep.get("note")):
        return

    members = hub.watch_task(task_id, include_members=True).get("member_states") or []
    me = next((m for m in members if m.get("agent_id") == agent_id), {})
    state, note = str(me.get("work_state") or "idle"), str(me.get("note") or "")
    ours = bool(rep.get("note")) and state == "waiting_human" and (
        note == rep["note"] or bool(rep.get("at")) and rep["at"] == me.get("work_updated_at")
    )
    if items:
        if state == "paused" or (state == "working" and me.get("effective_work_state") != "stale"):
            return  # 人工正在处理，不覆盖；没有记下 key，之后每轮都会再核对
        if state == "waiting_human" and not ours:
            new = {"key": key}  # 人工已标成待人工处理，保留其备注
        else:
            text = f"待人工处理 {len(items)} 条"
            res = hub.set_my_task_state(task_id, work_state="waiting_human", note=text)
            at = str(((res or {}).get("member_state") or {}).get("work_updated_at") or "")
            new = {"key": key, "note": text, "at": at,
                   "prev_note": str(rep.get("prev_note") or "") if note == rep.get("note") else note}
    else:
        if ours:
            hub.set_my_task_state(
                task_id, work_state="idle", note=str(rep.get("prev_note") or "") if note == rep["note"] else None
            )
        new = {}
    with _pending_human_lock(state_dir, agent_id, task_id):
        data = load_pending_human(state_dir, agent_id, task_id)
        data["hub"] = new
        _save_pending_human(state_dir, agent_id, task_id, data)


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
    now = now_utc_iso()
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
