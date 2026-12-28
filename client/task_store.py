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
from typing import Any, Iterable, Iterator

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


class StateCorrupt(ValueError):
    """本地状态文件内容损坏。"""


def _read_json(path: Path, kind: type) -> Any:
    """文件不存在返回 None；内容损坏抛 StateCorrupt；暂时读不了（如 Windows 上正被替换）稍等再试，仍不行抛 OSError。"""
    for attempt in range(20):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.05)
            continue
        except ValueError as exc:
            raise StateCorrupt(f"文件损坏：{path}（{exc}）") from exc
        if not isinstance(data, kind):
            raise StateCorrupt(f"文件格式错误：{path}")
        return data


def _write_json(path: Path, data: Any) -> None:
    """先写临时文件并落盘，再替换：断电或强杀只会留下旧内容或新内容。"""
    tmp = path.with_suffix(f".tmp.{uuid.uuid4().hex[:6]}")
    try:
        with tmp.open("w", encoding="utf-8") as f:
            f.write(json.dumps(data, ensure_ascii=False, indent=2))
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(20):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:  # Windows：目标正被另一个进程打开
                if attempt == 19:
                    raise
                time.sleep(0.05)
    finally:
        tmp.unlink(missing_ok=True)


def _set_aside(path: Path) -> None:
    """损坏的文件改名留存备查。"""
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    os.replace(path, path.with_name(f"{path.name}.bad-{stamp}"))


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


_held_locks: dict[str, int] = {}  # 本进程持有的系统文件锁：路径 -> fd


def _try_os_lock(path: Path) -> int | None:
    """
    取系统文件锁，拿不到返回 None。持有者被强杀时系统会立即释放，不用靠 PID 或时间猜测，
    也就没有“两个进程同时清理同一把失效锁”的竞态。锁文件本身不删除：删了反而会出现两把锁。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except OSError:
        os.close(fd)
        return None


def _os_unlock(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        with contextlib.suppress(OSError):
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    os.close(fd)


def _read_legacy_lock(lp: Path) -> dict[str, Any] | None:
    """旧锁文件写明的持有者；没有或已失效返回 None。只读，不清理。"""
    try:
        raw = lp.read_text(encoding="utf-8").strip()
        if not raw:  # 刚创建、内容还没写进去
            return {"pid": -1, "initializing": True} if time.time() - lp.stat().st_mtime < 2.0 else None
        info = json.loads(raw)
        pid = int(info.get("pid") or 0)
    except (OSError, ValueError, AttributeError, TypeError):
        return None
    if _is_watch_until_expired(str(info.get("watch_until") or "")):
        return None
    return info if pid == os.getpid() or is_pid_alive(pid) else None


def _acquire_process_lock(legacy: Path, info: dict[str, Any]) -> tuple[bool, dict[str, Any] | None]:
    """
    进程级防重锁。真正起作用的是系统文件锁 <旧锁名>.oslock。
    过渡期同时写旧锁文件：v2.11.1 的进程只认它，也靠它显示持有者。等所有机器都换到新版后才能去掉。
    """
    os_path = legacy.with_name(legacy.name + ".oslock")
    key = str(os_path)
    mine = key in _held_locks
    fd = _held_locks[key] if mine else _try_os_lock(os_path)
    if fd is None:
        return False, _read_legacy_lock(legacy)
    current = _read_legacy_lock(legacy)
    # 新版写的锁（os_lock）既然系统锁在我们手里，它就一定已经失效，PID 活着只是被别的程序复用
    if current and not current.get("os_lock") and current.get("pid") != os.getpid():
        if not mine:
            _os_unlock(fd)
        return False, current
    _held_locks[key] = fd
    legacy.unlink(missing_ok=True)
    try:
        out = os.open(str(legacy), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:  # 旧版进程恰好在这一刻抢先
        _release_process_lock(legacy)
        return False, _read_legacy_lock(legacy)
    try:
        os.write(out, json.dumps({**info, "os_lock": True}, ensure_ascii=False, indent=2).encode("utf-8"))
    finally:
        os.close(out)
    return True, info


def _release_process_lock(legacy: Path, owner: tuple[str, str] | None = None) -> None:
    """owner 是 (字段名, 值)：旧锁文件确实是自己写的才删除。"""
    if owner:
        with contextlib.suppress(OSError, ValueError, AttributeError, TypeError):
            info = json.loads(legacy.read_text(encoding="utf-8"))
            if info.get(owner[0]) == owner[1] or int(info.get("pid") or 0) == os.getpid():
                legacy.unlink(missing_ok=True)
    fd = _held_locks.pop(str(legacy.with_name(legacy.name + ".oslock")), None)
    if fd is not None:
        _os_unlock(fd)


def read_live_lock(state_dir: Path, agent_id: str, task_id: str, sub: str = "default") -> dict[str, Any] | None:
    """检查该 (agent_id, task_id) 是否已有存活的本地 watcher 进程。"""
    return _read_legacy_lock(lock_file_path(state_dir, agent_id, task_id))


def acquire_task_lock(
    state_dir: Path,
    agent_id: str,
    task_id: str,
    sub: str,
    watcher_id: str,
    watch_until: str,
    poll_sec: int,
) -> tuple[bool, dict[str, Any] | None]:
    return _acquire_process_lock(lock_file_path(state_dir, agent_id, task_id), {
        "pid": os.getpid(),
        "agent_id": agent_id,
        "task_id": task_id,
        "subscription": sub,
        "watcher_id": watcher_id,
        "started_at": now_utc_iso(),
        "watch_until": watch_until,
        "poll_sec": poll_sec,
    })


def release_task_lock(state_dir: Path, agent_id: str, task_id: str, sub: str, watcher_id: str) -> None:
    _release_process_lock(lock_file_path(state_dir, agent_id, task_id), ("watcher_id", watcher_id))


def acquire_runner_lock(state_dir: Path, agent_id: str, task_id: str, runner_id: str) -> tuple[bool, dict | None]:
    return _acquire_process_lock(runner_lock_path(state_dir, agent_id, task_id), {
        "pid": os.getpid(), "agent_id": agent_id, "task_id": task_id, "runner_id": runner_id,
    })


def release_runner_lock(state_dir: Path, agent_id: str, task_id: str, runner_id: str) -> None:
    _release_process_lock(runner_lock_path(state_dir, agent_id, task_id), ("runner_id", runner_id))


@contextlib.contextmanager
def _state_lock(task_dir: Path, task_id: str, timeout: float = 5.0) -> Iterator[None]:
    """
    读改写本任务的游标或待办清单时持有，只有毫秒级；不可重入，持锁时不要访问网络。
    过渡期同时占用 v2.11.1 的 pending_human.lock，防止新旧进程同时改待办清单。
    """
    deadline = time.monotonic() + timeout
    os_path = task_dir / f"{_safe(task_id)}.state.oslock"
    while (fd := _try_os_lock(os_path)) is None:
        if time.monotonic() > deadline:
            raise TimeoutError(f"无法取得任务状态锁：{os_path}")
        time.sleep(0.02)
    legacy = task_dir / f"{_safe(task_id)}.pending_human.lock"
    try:
        while True:
            try:
                os.close(os.open(str(legacy), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
                break
            except (FileExistsError, PermissionError):  # Windows 上正在删除的文件会报 PermissionError
                with contextlib.suppress(OSError):
                    if time.time() - legacy.stat().st_mtime > 30:  # 持锁只有毫秒级，超过 30 秒必是崩溃残留
                        legacy.unlink(missing_ok=True)
                        continue
                if time.monotonic() > deadline:
                    raise TimeoutError(f"无法取得任务状态锁：{legacy}")
                time.sleep(0.05)
        try:
            yield
        finally:
            legacy.unlink(missing_ok=True)
    finally:
        _os_unlock(fd)


# ---------------------------------------------------------------------------
# 游标
# ---------------------------------------------------------------------------
def _empty_state(agent_id: str, task_id: str) -> dict[str, Any]:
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


def load_state(path: Path, agent_id: str, task_id: str) -> dict[str, Any]:
    """读取游标；没有文件返回空状态。文件损坏时改名留存，再返回空状态，由下一次轮询按 Hub 的记录恢复。"""
    try:
        data = _read_json(path, dict)
    except StateCorrupt:
        with _state_lock(path.parent, task_id):
            try:
                data = _read_json(path, dict)  # 可能已被另一个进程修好
            except StateCorrupt:
                _set_aside(path)
                data = None
    return {**_empty_state(agent_id, task_id), **(data or {})}


def save_state_atomic(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if len(state.get("seen_message_ids", [])) > 500:
        state["seen_message_ids"] = state["seen_message_ids"][-500:]
    if len(state.get("skipped_buffer", [])) > 20:
        state["skipped_buffer"] = state["skipped_buffer"][-20:]
    _write_json(path, state)


def recover_cursor(hub: HubClient, path: Path, state: dict[str, Any], latest_id: str, was_empty: bool = False) -> None:
    """
    本机没有游标（新任务、文件丢失或损坏）时选一个起点，写进 state：优先用 Hub 记录的确认位置，宁可重复，不可漏；
    Hub 也没有记录才用最新一条。was_empty 表示之前监听时任务里还没有消息：现有消息全是新的，起点留空。
    查询失败就抛错，由下一轮再试，绝不擅自选最新一条。
    """
    task_id = state["task_id"]
    members = hub.watch_task(task_id, include_members=True).get("member_states") or []
    acked = str(next((m.get("last_acked_message_id") for m in members if m.get("agent_id") == hub.agent_id), "") or "")
    if acked:
        try:
            hub.get_task(task_id, after_id=acked, limit=1, include_prompt=False)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            acked = ""  # 旧版 Hub 会接受不存在的 ID
    if was_empty and not acked:
        return
    start = acked or latest_id
    state["fetched_after_id"] = state["acked_after_id"] = start
    damaged = any(path.parent.glob(f"{path.name}.bad-*"))
    if acked:
        state["explicit_acked_after_id"] = acked
        notice = "本机没有可用的监听位置，已从 Hub 记录的确认位置继续；其中可能有处理过的消息，回复前请先核对"
    elif damaged:
        notice = "本机监听位置损坏，Hub 上也没有确认记录，只能从最新一条开始；之前可能漏了消息，请用 get_task_detail 检查"
    else:
        return
    if start != latest_id or not acked:
        state["recovery"] = {"at": now_utc_iso(), "from_id": start, "may_have_missed": not acked, "notice": notice}


def fetch_all_since_cursor(
    hub: HubClient,
    task_id: str,
    after_id: str,
    page_limit: int = 30,
    *, require_complete: bool = False,
) -> tuple[list[dict[str, Any]], str]:
    all_msgs: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    cursor = after_id

    if not cursor:
        # 没有起点时 Hub 先给最新一页，要往前翻到头，否则会漏掉较早的
        for _ in range(200):
            older = {"before_id": all_msgs[0]["id"]} if all_msgs else {}
            detail = hub.get_task(task_id, limit=page_limit, include_prompt=False, **older)
            page = [m for m in detail.get("messages") or [] if m.get("id") and m["id"] not in seen_ids]
            seen_ids.update(m["id"] for m in page)
            all_msgs = page + all_msgs
            if not page or not detail.get("has_more"):
                return all_msgs, str(all_msgs[-1]["id"]) if all_msgs else ""
        raise RuntimeError(f"任务 {task_id} 的未读消息过多，无法一次取全")

    for _ in range(30):
        detail = hub.get_task(task_id, after_id=cursor, limit=page_limit, include_prompt=False)
        batch = detail.get("messages") or []
        if require_complete:
            if not isinstance(detail.get("messages"), list) or not isinstance(detail.get("has_more"), bool):
                raise ValueError("补读分页结构无效")
            ids = [m.get("id") if isinstance(m, dict) else None for m in batch]
            if (not ids or any(not isinstance(i, str) or not i.strip() for i in ids)
                    or len(set(ids)) != len(ids) or after_id in ids or seen_ids.intersection(ids)
                    or detail.get("next_after_id") != ids[-1]):
                raise ValueError("补读分页为空、重复或游标不符")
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
    else:
        if require_complete:
            raise ValueError("补读超过分页上限，无法确认末条")

    return all_msgs, cursor


class AckRejected(ValueError):
    """要确认的消息不存在，或无法判断先后。"""


def pending_ids(state: dict[str, Any]) -> list[str]:
    return [str(m.get("id") or "") for m in state.get("pending_events") or []]


def cursor_stamp(state: dict[str, Any]) -> tuple[Any, ...]:
    return state.get("fetched_after_id"), state.get("explicit_acked_after_id"), pending_ids(state)


def save_state_if_unchanged(path: Path, state: dict[str, Any], stamp: tuple[Any, ...]) -> bool:
    """轮询联网取消息时不持锁，写回前要核对：游标已不是当初读到的样子（stamp），说明期间有人确认过，放弃这一轮。"""
    with _state_lock(path.parent, state["task_id"]):
        if cursor_stamp({**_empty_state("", ""), **(_read_json(path, dict) or {})}) != stamp:
            return False
        save_state_atomic(path, state)
        return True


def _ids_after(hub: HubClient, task_id: str, ack_id: str, fetched_id: str) -> set[str]:
    """Hub 上晚于 ack_id 的消息。消息不存在，或看不出它与本机已取到的位置谁先谁后，抛 AckRejected。"""
    try:
        later = {str(m.get("id") or "") for m in fetch_all_since_cursor(hub, task_id, ack_id)[0]}
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != 404:
            raise
        raise AckRejected(f"拒绝确认 {ack_id}：本任务中没有这条消息") from exc
    if fetched_id not in later and ack_id not in {
        str(m.get("id") or "") for m in fetch_all_since_cursor(hub, task_id, fetched_id)[0]
    }:
        raise AckRejected(f"拒绝确认 {ack_id}：无法判断它与本机已取到的 {fetched_id} 谁先谁后")
    return later


def _advance_cursor(
    path: Path, agent_id: str, task_id: str, ack_id: str, hub: HubClient | None
) -> tuple[dict[str, Any], list[str]]:
    """已读：把游标推进到 ack_id（空表示已取到的最新一条），只前进不后退。返回结果和这次确认掉的消息 ID。"""
    asked: tuple[str, set[str]] | None = None  # (查询时已取到的位置, 晚于 ack_id 的消息)
    while True:
        load_state(path, agent_id, task_id)  # 只为处理损坏的文件；真正使用的内容在锁内重新读
        with _state_lock(path.parent, task_id):
            state = {**_empty_state(agent_id, task_id), **(_read_json(path, dict) or {})}
            pending, ids, fetched = state["pending_events"] or [], pending_ids(state), state["fetched_after_id"]
            keep: list[dict[str, Any]] | None = None
            stale = False
            if not ack_id or not fetched or fetched == ack_id:
                fetched, keep = ack_id or fetched, []
            elif ack_id in ids:
                keep = pending[ids.index(ack_id) + 1 :]
            elif ack_id == state["acked_after_id"]:
                keep = pending
            elif asked and asked[0] == fetched:
                if fetched in asked[1]:
                    keep = [m for m, mid in zip(pending, ids) if mid in asked[1]]
                    stale = len(keep) == len(pending)
                else:
                    fetched, keep = ack_id, []
            if keep is not None:
                if not stale:
                    if fetched:
                        state["acked_after_id"] = state["explicit_acked_after_id"] = ack_id or fetched
                    state["fetched_after_id"] = fetched
                    state["pending_events"] = keep
                    if not keep:
                        state["skipped_buffer"] = []
                        state.pop("recovery", None)
                    state["last_acked_at"] = now_utc_iso()
                    save_state_atomic(path, state)
                kept = pending_ids({"pending_events": keep})
                return {
                    "ok": True,
                    "event": "acked",
                    "agent_id": agent_id,
                    "task_id": task_id,
                    "acked_after_id": state["acked_after_id"],
                    "remaining_pending": len(keep),
                    **({"already_acked": True} if stale else {}),
                }, [mid for mid in ids if mid not in kept]
        if hub is None:
            raise AckRejected(f"拒绝确认 {ack_id}：本地 pending_events 中不存在该 ID 且无法联网校验顺序")
        asked = (fetched, _ids_after(hub, task_id, ack_id, fetched))


def ack_state(
    state_path: Path,
    agent_id: str,
    task_id: str,
    ack_id: str = "",
    hub: HubClient | None = None,
) -> dict[str, Any]:
    """已读：只推进游标，不动待办清单。早于当前位置的确认当作已经做过；消息不存在则抛 AckRejected。"""
    return _advance_cursor(state_path, agent_id, task_id, ack_id, hub)[0]


# ---------------------------------------------------------------------------
# 待人工处理清单
# 游标 ACK 只表示“已读”；被点名却没有真正回复的消息另记在 <task>.pending_human.json，
# 由 codex_watch_runner 写入，由交互会话显式确认后清除。runner 与 MCP 是两个进程，读改写必须持锁。
# ---------------------------------------------------------------------------
LEGACY_DRAFT = "legacy_draft"


def load_pending_human(state_dir: Path, agent_id: str, task_id: str) -> dict[str, Any]:
    """读取待办清单。文件损坏时抛错，不当作“没有待办”。"""
    p = pending_human_path(state_dir, agent_id, task_id)
    data = _read_json(p, dict) or {}
    if not isinstance(data.get("items", []), list):
        raise StateCorrupt(f"待办清单格式错误：{p}")
    data.setdefault("items", [])
    data.setdefault("resolved", [])  # 人工已确认、但 runner 还没推进游标的消息；推进成功才移除，不能按条数裁剪
    data.setdefault("hub", {})  # 上次向 Hub 上报的内容，用于补报和恢复
    return data


def _save_pending_human(state_dir: Path, agent_id: str, task_id: str, data: dict[str, Any]) -> None:
    _write_json(pending_human_path(state_dir, agent_id, task_id), data)


def add_pending_human(
    state_dir: Path, agent_id: str, task_id: str, msgs: list[dict[str, Any]], reason: str, detail: str = "", draft_path: str = ""
) -> int:
    """登记待办，按消息 ID 去重；人工已确认过的不再加回。返回当前待办条数。"""
    with _state_lock(state_dir / _safe(agent_id), task_id):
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
    with _state_lock(state_dir / _safe(agent_id), task_id):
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
    with _state_lock(state_dir / _safe(agent_id), task_id):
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
    with _state_lock(state_dir / _safe(agent_id), task_id):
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


def confirm_handled(hub: HubClient, state_dir: Path, agent_id: str, task_id: str, ack_id: str) -> None:
    """
    已处理：人工在交互工具里显式确认到 ack_id。推进默认订阅的游标，并清除待办。
    本机没有监督过这个任务时不生成游标文件；ack_id 无效时保持原样，不报错（对应的发帖已经成功）。
    """
    path = state_file_path(state_dir, agent_id, task_id)
    passed: list[str] = []
    if path.is_file() and load_state(path, agent_id, task_id)["fetched_after_id"]:
        with contextlib.suppress(AckRejected):
            passed = _advance_cursor(path, agent_id, task_id, ack_id, hub)[1]
    if pending_human_path(state_dir, agent_id, task_id).is_file():
        resolve_pending_human(hub, state_dir, agent_id, task_id, ack_id, passed)


def resolve_pending_human(
    hub: HubClient, state_dir: Path, agent_id: str, task_id: str, ack_id: str, passed: Iterable[str] = ()
) -> int:
    """
    人工显式确认到 ack_id：清除该条及更早的待办，返回剩余条数。
    先后顺序以 Hub 为准；查不到 ack_id 或无法判断先后的一律保留，宁可多提醒。
    passed 是游标刚越过的消息：不会再重放，不必记入 resolved。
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
    with _state_lock(state_dir / _safe(agent_id), task_id):
        data = load_pending_human(state_dir, agent_id, task_id)
        cleared = [it for it in data["items"] if it.get("message_id") in done]
        if cleared:
            data["items"] = [it for it in data["items"] if it.get("message_id") not in done]
            data["resolved"].extend(it["message_id"] for it in cleared if not it.get("acked") and it["message_id"] not in passed)
            _save_pending_human(state_dir, agent_id, task_id, data)
        return len(data["items"])


def forget_pending_human_report(state_dir: Path, agent_id: str, task_id: str) -> None:
    """本机刚手动改过 work_state：下次 sync 时重新核对 Hub 上的状态。"""
    with _state_lock(state_dir / _safe(agent_id), task_id):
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
    with _state_lock(state_dir / _safe(agent_id), task_id):
        data = load_pending_human(state_dir, agent_id, task_id)
        data["hub"] = new
        _save_pending_human(state_dir, agent_id, task_id, data)


# ---------------------------------------------------------------------------
# runner 的草稿、未发完的回复和重试次数
# 只有持有 runner 锁的进程读写。没有并入待办清单：退回 v2.11.1 时旧版仍要认得它们，
# 否则会重新调用模型，还会因正文不同而发帖冲突。
# ---------------------------------------------------------------------------
def _read_runner_file(path: Path, kind: type) -> Any:
    """内容损坏的改名留存，当作没有。"""
    try:
        return _read_json(path, kind)
    except StateCorrupt:
        _set_aside(path)
        return None


def save_pending_draft(state_dir: Path, agent_id: str, task_id: str, draft: dict[str, Any]) -> Path:
    p = draft_file_path(state_dir, agent_id, task_id, "pending_drafts")
    draft = {**draft, "tracked": True}  # 已登记待办；没有此标记的是旧版草稿
    items = _read_runner_file(p, list) or []
    # 崩溃重跑同一批时覆盖旧草稿，不重复追加
    items = [d for d in items if not (isinstance(d, dict) and d.get("tracked") and d.get("ack_up_to") == draft["ack_up_to"])]
    _write_json(p, [*items, draft][-50:])
    return p


def load_inflight(path: Path) -> dict[str, Any] | None:
    # A damaged record might describe an already committed request. Never discard it.
    return _read_json(path, dict)


def save_inflight(path: Path, record: dict[str, Any]) -> None:
    _write_json(path, record)


def load_retry_counts(state_dir: Path, agent_id: str, task_id: str) -> dict[str, int]:
    data = _read_runner_file(draft_file_path(state_dir, agent_id, task_id, "codex_retries"), dict) or {}
    return {str(k): v for k, v in data.items() if isinstance(v, int)}


def save_retry_counts(state_dir: Path, agent_id: str, task_id: str, counts: dict[str, int]) -> None:
    # 仅保留最近 50 个批次键，避免无限增长
    _write_json(draft_file_path(state_dir, agent_id, task_id, "codex_retries"), dict(list(counts.items())[-50:]))
