"""
Agent Bridge 本地任务状态 —— “这条消息处理到哪了”只由本模块读写。

watch_task（轮询和唤醒）、codex_watch_runner（调用模型和发帖）、mcp_core（交互工具）都通过这里访问
.watch_state/<agent>/ 下的文件，不各自读写：
  <task>.<订阅名>.json       游标：已取到、已确认、待处理的消息
  <task>.pending_human.json  已读但还没有真正处理的点名消息
  <task>.*                   草稿、未发完的回复、重试次数和锁

游标文件的名称和字段是与固定外壳的约定（auto_updater 的健康检查和回滚直接读写它），不能改名、搬走或删字段；
回滚时外壳会把整个游标文件恢复成旧内容，所以待办不能放进游标文件。
"""

from __future__ import annotations

import contextlib
import ctypes
import datetime
import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

import httpx

from hub_api import HubClient
from runtime_versions import now_utc_iso

# ---------------------------------------------------------------------------
# 点名判断
# ---------------------------------------------------------------------------
# @ 前面紧跟字母数字的是邮箱，后面紧跟 / 的是包名（如 @types/node），都不算点名
MENTION_RE = re.compile(r"(?<![A-Za-z0-9_.+-])@([A-Za-z0-9][A-Za-z0-9_.-]*)(/?)")


def mentioned_names(text: Any) -> list[str]:
    """正文里 @ 到的名字，按出现顺序去重；句末标点不算进名字。唤醒、待办和发帖提醒都用这一个判断。"""
    return list(dict.fromkeys(name.rstrip("._-") for name, slash in MENTION_RE.findall(str(text or "")) if not slash))


def is_named(msg: dict[str, Any], agent_id: str) -> bool:
    """消息是否点名本节点：以 waiting_on 为准；没写 waiting_on 时看正文 @。显式 [] 表示免回复。"""
    wo = msg.get("waiting_on")
    names = [str(x).strip() for x in wo] if isinstance(wo, list) else mentioned_names(msg.get("content"))
    return bool({agent_id, "*", "all"} & set(names))


# ---------------------------------------------------------------------------
# 文件位置
# ---------------------------------------------------------------------------
def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", name)


def _task_file(state_dir: Path, agent_id: str, task_id: str, suffix: str) -> Path:
    return state_dir / _safe(agent_id) / f"{_safe(task_id)}.{suffix}"


def state_file_path(state_dir: Path, agent_id: str, task_id: str, sub: str = "default") -> Path:
    return _task_file(state_dir, agent_id, task_id, f"{_safe(sub)}.json")


def lock_file_path(state_dir: Path, agent_id: str, task_id: str, sub: str = "default") -> Path:
    """按 (agent_id, task_id) 统一加锁，不区分 subscription，防止不同订阅名重复监视同一任务。"""
    return _task_file(state_dir, agent_id, task_id, "lock")


def pending_human_path(state_dir: Path, agent_id: str, task_id: str) -> Path:
    return _task_file(state_dir, agent_id, task_id, "pending_human.json")


def runner_lock_path(state_dir: Path, agent_id: str, task_id: str) -> Path:
    return _task_file(state_dir, agent_id, task_id, "codex_runner.lock")


def draft_file_path(state_dir: Path, agent_id: str, task_id: str, suffix: str) -> Path:
    return _task_file(state_dir, agent_id, task_id, f"{suffix}.json")


# ---------------------------------------------------------------------------
# 防重锁
# ---------------------------------------------------------------------------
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


def acquire_runner_lock(state_dir: Path, agent_id: str, task_id: str, runner_id: str) -> tuple[bool, dict | None]:
    lp = runner_lock_path(state_dir, agent_id, task_id)
    lp.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(str(lp), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            info = {"pid": os.getpid(), "agent_id": agent_id, "task_id": task_id, "runner_id": runner_id}
            try:
                os.write(fd, json.dumps(info, ensure_ascii=False).encode("utf-8"))
            finally:
                os.close(fd)
            return True, info
        except FileExistsError:
            try:
                raw = lp.read_text(encoding="utf-8").strip()
                if not raw and time.time() - lp.stat().st_mtime < 2.0:
                    return False, {"pid": -1, "initializing": True}
                cur = json.loads(raw) if raw else {}
                pid = int(cur.get("pid") or 0)
                if pid > 0 and (pid == os.getpid() or is_pid_alive(pid)):
                    return False, cur
                lp.unlink(missing_ok=True)
            except Exception:
                lp.unlink(missing_ok=True)
    return False, None


def release_runner_lock(state_dir: Path, agent_id: str, task_id: str, runner_id: str) -> None:
    lp = runner_lock_path(state_dir, agent_id, task_id)
    if not lp.is_file():
        return
    try:
        cur = json.loads(lp.read_text(encoding="utf-8"))
        if cur.get("runner_id") == runner_id or int(cur.get("pid") or 0) == os.getpid():
            lp.unlink(missing_ok=True)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 游标
# ---------------------------------------------------------------------------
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
# 待人工处理清单
# 游标 ACK 只表示“已读”；被点名却没有真正回复的消息另记在 <task>.pending_human.json，
# 由 codex_watch_runner 写入，由交互会话显式确认后清除。runner 与 MCP 是两个进程，读改写必须持锁。
# ---------------------------------------------------------------------------
LEGACY_DRAFT = "legacy_draft"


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


# ---------------------------------------------------------------------------
# runner 的草稿和重试次数
# ---------------------------------------------------------------------------
def save_pending_draft(state_dir: Path, agent_id: str, task_id: str, draft: dict[str, Any]) -> Path:
    p = draft_file_path(state_dir, agent_id, task_id, "pending_drafts")
    p.parent.mkdir(parents=True, exist_ok=True)
    draft = {**draft, "tracked": True}  # 已登记待办；没有此标记的是旧版草稿
    items: list[dict[str, Any]] = []
    if p.is_file():
        try:
            loaded = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                items = loaded
        except Exception:
            pass
    # 崩溃重跑同一批时覆盖旧草稿，不重复追加
    items = [d for d in items if not (isinstance(d, dict) and d.get("tracked") and d.get("ack_up_to") == draft["ack_up_to"])]
    items.append(draft)
    items = items[-50:]
    tmp = p.with_suffix(f".tmp.{uuid.uuid4().hex[:6]}")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)
    return p


def load_retry_counts(state_dir: Path, agent_id: str, task_id: str) -> dict[str, int]:
    p = draft_file_path(state_dir, agent_id, task_id, "codex_retries")
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k): int(v) for k, v in data.items()}
    except Exception:
        pass
    return {}


def save_retry_counts(state_dir: Path, agent_id: str, task_id: str, counts: dict[str, int]) -> None:
    p = draft_file_path(state_dir, agent_id, task_id, "codex_retries")
    p.parent.mkdir(parents=True, exist_ok=True)
    # 仅保留最近 50 个批次键，避免无限增长
    trimmed = dict(list(counts.items())[-50:])
    tmp = p.with_suffix(f".tmp.{uuid.uuid4().hex[:6]}")
    tmp.write_text(json.dumps(trimmed, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)
