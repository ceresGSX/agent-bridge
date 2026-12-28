"""
Agent Bridge 本机只读看板：后端。

边界（改代码前先看）：
- 只监听本机回环地址，并核对 Host 头；除 GET / HEAD 外一律 405。
- 对 Hub 只发 GET，且只从 _get / open_file 两处发出：令牌只发给它自己配置里的 hub_url，不跟随重定向，
  不带 X-Watch-* 头（Hub 靠这些头更新监听状态和已读位置）。
- 本机 .watch_state 只读打开，不加锁、不改名、不修复；查监听进程在不在时不发信号。
- 令牌不进入浏览器、日志和错误信息；Hub 的错误原文也不转发，只给固定说明。
- 预览只开放扩展名白名单里的类型，类型由这里决定，不信 Hub；响应带 CSP sandbox。其余（HTML、SVG 等）只能下载。
"""

from __future__ import annotations

import argparse
import ctypes
import datetime
import ipaddress
import json
import os
import re
import socket
import stat
import subprocess
import sys
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterable, Iterator
from urllib.parse import parse_qs, quote, urlsplit

import httpx

DASHBOARD_DIR = Path(__file__).resolve().parent
CLIENT_DIR = DASHBOARD_DIR.parent / "client"
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    **{f"/{n}.js": (f"{n}.js", "text/javascript; charset=utf-8") for n in ("app", "chat", "live", "markdown", "preview", "state", "ui")},
    "/icon.svg": ("icon.svg", "image/svg+xml"),
}
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'; require-trusted-types-for 'script'; trusted-types 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Cache-Control": "no-store",
}

LIST_LIMIT = 50  # Hub 每列一个任务要多查一次库，再大可能超出免费额度
MAX_CHECKED = 30  # 最多逐个查看多少个任务的成员状态
CHECK_DAYS = 14  # 超过这么久没动静的任务不再逐个查看
IDLE_SEC = 3 * 86400  # 超过这么久没动静算“搁置”，不再当作停住来提醒
GRACE_SEC = 600  # 刚点名时对方可能正要启动，先不算停住
SLOW_SEC = 2 * 3600  # 对方在监听但这么久没回，算停住
OVERVIEW_TTL = 20
QUIET_TTL = 600  # 一天没动静的任务，成员状态不必每次都查

MB = 1024 * 1024
PREVIEW_LIMITS = {"text": MB, "markdown": MB, "json": MB, "image": 10 * MB, "pdf": 20 * MB}
_TEXT = "text/plain; charset=utf-8"
PREVIEW_TYPES = {  # 扩展名 -> (怎么显示, 发给浏览器的类型)；代码也按纯文本发送
    **dict.fromkeys(
        "txt log csv tsv yaml yml toml ini cfg conf diff patch py js mjs ts jsx tsx css sh ps1 bat sql r go rs java kt c h cpp hpp cs rb php swift lua tex".split(),
        ("text", _TEXT)),
    "md": ("markdown", _TEXT), "markdown": ("markdown", _TEXT), "json": ("json", _TEXT), "jsonl": ("text", _TEXT),
    "png": ("image", "image/png"), "jpg": ("image", "image/jpeg"), "jpeg": ("image", "image/jpeg"),
    "gif": ("image", "image/gif"), "webp": ("image", "image/webp"), "pdf": ("pdf", "application/pdf"),
}
FILE_HEADS = {
    "image/png": rb"\x89PNG\r\n\x1a\n", "image/jpeg": rb"\xff\xd8\xff", "image/gif": rb"GIF8[79]a",
    "image/webp": rb"RIFF....WEBP", "application/pdf": rb"%PDF-",
}
PREVIEW_CSP = "default-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'; sandbox"


# ---------------------------------------------------------------------------
# 本机配置
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Profile:
    pid: str  # 给浏览器用的编号，通常就是 agent_id
    agent_id: str
    hub_url: str
    token: str = field(repr=False)
    config_file: str
    downloads_dir: Path

    @property
    def hub(self) -> str:
        parts = urlsplit(self.hub_url)
        return parts.netloc + parts.path


def load_dashboard_options(config_path: Path | str | None = None) -> dict[str, Any]:
    """可选配置：former_task_members / preferred_agents / skip_config_files / agent_colors。"""
    raw = str(config_path or os.environ.get("AGENT_BRIDGE_DASHBOARD_CONFIG") or "").strip()
    path = Path(raw).expanduser() if raw else DASHBOARD_DIR / "dashboard.config.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(data, dict):
            return data
    except FileNotFoundError:
        if not raw:
            return {}
    except (OSError, ValueError):
        pass
    print(f"[dashboard] 读不出可选配置 {path.name}，已按默认设置启动", file=sys.stderr)
    return {}


def _read_profile(path: Path) -> Profile | str | None:
    """返回配置；不能用时返回原因；示例模板返回 None。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return "文件读不出来，或不是有效的 JSON"
    if not isinstance(data, dict):
        return "内容格式不对"
    agent_id, token, url = (str(data.get(k) or "").strip() for k in ("agent_id", "api_token", "hub_url"))
    if token.startswith("REPLACE"):
        return None
    if not agent_id or not token or not url:
        return "缺少 agent_id、api_token 或 hub_url"
    if not re.fullmatch(r"[\x21-\x7e]+", token):
        return "api_token 里有空格或特殊字符"
    try:
        parts = urlsplit(url)
        valid = parts.scheme in ("http", "https") and parts.hostname and "@" not in parts.netloc and not (parts.query or parts.fragment)
    except ValueError:
        valid = False
    if not valid:
        return "hub_url 不是有效的网址"
    downloads = Path(str(data.get("downloads_dir") or "downloads")).expanduser()
    return Profile(agent_id, agent_id, url.rstrip("/"), token, path.name, path.parent / downloads)


def load_profiles(client_dir: Path, skip_names: set[str]) -> tuple[list[Profile], list[dict[str, str]]]:
    """每份配置只用自己的 hub_url 和令牌。返回 (可用配置, 有问题的配置)。"""
    profiles: list[Profile] = []
    bad: list[dict[str, str]] = []
    for path in sorted(client_dir.glob("config*.json")):
        if path.name == "config.example.json" or path.name in skip_names:
            continue
        got = _read_profile(path)
        if isinstance(got, str):
            bad.append({"kind": "config", "agent": path.name, "text": got})
        elif got and not any((p.agent_id, p.hub_url, p.token) == (got.agent_id, got.hub_url, got.token) for p in profiles):
            if any(p.pid == got.pid for p in profiles):
                got = Profile(f"{got.agent_id}（{path.name}）", got.agent_id, got.hub_url, got.token, got.config_file, got.downloads_dir)
            profiles.append(got)
    return profiles, bad


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def _ts(iso: Any) -> float:
    """ISO 时间转秒；空或无效返回 0。"""
    try:
        dt = datetime.datetime.fromisoformat(str(iso or "").replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    return (dt if dt.tzinfo else dt.replace(tzinfo=datetime.timezone.utc)).timestamp()


def _iso(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _dicts(value: Any) -> list[dict[str, Any]]:
    return [x for x in value if isinstance(x, dict)] if isinstance(value, list) else []


def _strs(value: Any) -> list[str]:
    return [str(x) for x in value if x] if isinstance(value, list) else []


def _version(text: str) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d+", text)[:3])


def safe_filename(name: str) -> str:
    """去掉路径、控制字符、改变显示方向的字符和 Windows 不允许的字符。"""
    base = re.split(r"[\\/]", name)[-1]
    base = "".join(c for c in base if unicodedata.category(c)[0] != "C")
    return re.sub(r'[<>:"|?*]', "_", base).strip(" .")[:180] or "download.bin"


def read_colors(value: Any) -> dict[str, list[str]]:
    """agent_colors：节点名 -> [底色, 字色]。只认 #RRGGBB；字色取黑白中对比更高的，至少 4.5:1。"""
    colors = {}
    for name, color in (value.items() if isinstance(value, dict) else ()):
        if not isinstance(color, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
            print("[dashboard] agent_colors 里有一项不是 #RRGGBB 格式，已忽略", file=sys.stderr)
            continue
        parts = [int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        r, g, b = (c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in parts)
        light = 0.2126 * r + 0.7152 * g + 0.0722 * b
        colors[name] = [color, "#ffffff" if 1.05 / (light + 0.05) >= (light + 0.05) / 0.05 else "#000000"]
    return colors


def _preview_type(name: str) -> tuple[str, str]:
    """(怎么显示, 发给浏览器的类型)；不能预览时都是空。"""
    _, dot, ext = safe_filename(name).rpartition(".")
    return PREVIEW_TYPES.get(ext.lower(), ("", "")) if dot else ("", "")


def preview_kind(name: str, size: int) -> str:
    """给页面用：text / markdown / json / image / pdf；big 是太大；空是只能下载。"""
    kind = _preview_type(name)[0]
    return "big" if kind and size > PREVIEW_LIMITS[kind] else kind


def read_preview(name: str, chunks: Iterable[bytes]) -> tuple[bytes, str]:
    """边读边数，超过上限立刻停。返回 (内容, 类型)。"""
    kind, content_type = _preview_type(name)
    if not kind:
        raise HubError("type", "这种文件不能预览，只能下载")
    limit, data = PREVIEW_LIMITS[kind], bytearray()
    for chunk in chunks:
        data += chunk
        if len(data) > limit:
            raise HubError("big", f"文件超过 {limit // MB} MB，不能预览，请下载后打开")
    if content_type in FILE_HEADS and not re.match(FILE_HEADS[content_type], data, re.DOTALL):
        raise HubError("type", "文件内容和扩展名对不上，不能预览，只能下载")
    return bytes(data), content_type


# 与 client/task_store.py 的点名规则一致：写了 waiting_on 以它为准（[] 表示不用回），没写才看正文里的 @
_MENTION_RE = re.compile(r"(?<![A-Za-z0-9_.+-])@([A-Za-z0-9][A-Za-z0-9_.-]*)(/?)")


def asked_agents(msg: dict[str, Any]) -> list[str]:
    if isinstance(msg.get("waiting_on"), list):
        return _strs(msg["waiting_on"])
    names = (name.rstrip("._-") for name, slash in _MENTION_RE.findall(str(msg.get("content") or "")) if not slash)
    return list(dict.fromkeys(names))


# ---------------------------------------------------------------------------
# 本机待办（.watch_state，只读）
# ---------------------------------------------------------------------------
def _read_state_file(path: Path, kind: type) -> Any:
    """没有文件返回 None；读不出或格式不对抛 ValueError。"""
    try:
        data = json.loads(path.read_bytes().decode("utf-8"))
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError("读不出来") from exc
    if not isinstance(data, kind):
        raise ValueError("格式不对")
    return data


def _state_root(state_dir: Path, agent_id: str) -> Path:
    return state_dir / re.sub(r"[^A-Za-z0-9_.-]", "_", agent_id)


def read_pending(state_dir: Path, agent_id: str) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """某个节点等机主处理的消息和草稿，按任务归类。返回 (待办, 读不出的文件)。"""
    root = _state_root(state_dir, agent_id)
    suffixes = (".pending_human.json", ".pending_drafts.json")
    try:
        names = [p.name for p in root.iterdir()] if root.is_dir() else []
    except OSError:
        return [], [{"kind": "state", "agent": agent_id, "text": f"读不出本机待办目录 {root.name}"}]
    found, bad = [], []
    for tid in sorted({n[: -len(s)] for n in names for s in suffixes if n.endswith(s)}):
        try:
            todo = _read_state_file(root / (tid + suffixes[0]), dict) or {}
            if not isinstance(todo.get("items", []), list):
                raise ValueError("格式不对")
            drafts = _dicts(_read_state_file(root / (tid + suffixes[1]), list))
        except ValueError:
            bad.append({"kind": "state", "agent": agent_id, "text": f"任务 {tid} 的本机待办文件损坏，看不出有没有要你处理的事"})
            continue
        items = _dicts(todo.get("items"))
        if not todo.get("legacy_imported"):  # 旧版草稿没有登记；客户端下次运行时才会导入，这里先显示
            known = {i.get("message_id") for i in items} | set(_strs(todo.get("resolved")))
            items += [
                {"message_id": d["ack_up_to"], "reason": "legacy_draft", "recorded_at": d.get("created_at")}
                for d in drafts if d.get("ack_up_to") and not d.get("tracked") and d["ack_up_to"] not in known
            ]
        if not items:
            continue
        # 处理过的草稿仍留在文件里，只取与待办对应的：先按消息 ID；同一批只记最后一条 ID，再取登记前最近的一份
        used = []
        for it in items:
            if it.get("reason") not in ("draft_saved", "post_conflict", "legacy_draft"):
                continue
            match = [d for d in drafts if d.get("ack_up_to") == it.get("message_id")] or [
                d for d in drafts if 0 < _ts(d.get("created_at")) <= _ts(it.get("recorded_at"))
            ]
            if match and match[-1] not in used:
                used.append(match[-1])
        found.append({
            "task_id": tid,
            "messages": [{k: str(i.get(k) or "") for k in ("message_id", "sender", "reason", "detail", "recorded_at", "created_at")} for i in items],
            "drafts": [{"text": str(d.get("reply") or ""), "to": _strs(d.get("waiting_on")), "at": str(d.get("created_at") or "")} for d in used],
        })
    return found, bad


# ---------------------------------------------------------------------------
# 本机监听进程还在不在（.watch_state 里的锁文件，格式见 client/task_store.py）
# ---------------------------------------------------------------------------
def _windows_started(pid: int) -> float | None:
    """进程启动时间；不在了返回 0，在但查不到返回 None。只查询，不影响那个进程。"""
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    k32.OpenProcess.restype = ctypes.c_void_p
    handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return 0.0 if ctypes.get_last_error() == 87 else None  # type: ignore[attr-defined]  # 87：没有这个进程
    handle = ctypes.c_void_p(handle)
    try:
        code, times = ctypes.c_ulong(), [ctypes.c_ulonglong() for _ in range(4)]
        if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return None
        if code.value != 259:  # STILL_ACTIVE
            return 0.0
        ok = k32.GetProcessTimes(handle, *(ctypes.byref(t) for t in times))
        return times[0].value / 1e7 - 11644473600 if ok else None  # 从 1601 年起，每单位 100 纳秒
    finally:
        k32.CloseHandle(handle)


def process_started(pids: list[int]) -> dict[int, float | None]:
    """每个进程的启动时间；不在了是 0，判断不了是 None。"""
    if not pids:
        return {}
    if os.name == "nt":
        return {pid: _windows_started(pid) for pid in pids}
    try:
        r = subprocess.run(["ps", "-o", "pid=,stat=,etime=", "-p", ",".join(map(str, pids))], stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=5, check=False, env={**os.environ, "LC_ALL": "C"})
    except (OSError, ValueError, subprocess.SubprocessError):
        return dict.fromkeys(pids)
    if r.stderr.strip():  # 有一个编号不合法时，ps 会整批拒绝
        return dict.fromkeys(pids) if len(pids) == 1 else {k: v for pid in pids for k, v in process_started([pid]).items()}
    out: dict[int, float | None] = dict.fromkeys(pids, 0.0)
    for line in r.stdout.splitlines():
        m = re.fullmatch(r"\s*(\d+)\s+(\S+)\s+(?:(?:(\d+)-)?(\d+):)?(\d+):(\d+)\s*", line)
        if not m:
            return dict.fromkeys(pids)
        days, hours, minutes, secs = (int(x or 0) for x in m.groups()[2:])
        out[int(m[1])] = 0.0 if m[2].startswith("Z") else time.time() - (days * 86400 + hours * 3600 + minutes * 60 + secs)
    return out


def read_processes(state_dir: Path, agent_id: str) -> dict[str, str]:
    """任务 -> 本机监听进程：alive 在运行 / dead 不在了 / expired 过了监听时限 / unknown 无法确认。正常结束会删掉锁，所以查不到就是没在运行。"""
    try:
        paths = list(_state_root(state_dir, agent_id).glob("*.lock"))
    except OSError:
        return {}
    locks: list[tuple[str, int, float, float]] = []  # 任务、PID、写锁的时间、监听到何时
    for path in paths:
        if path.name.endswith(".pending_human.lock"):  # 改待办时短暂占用，与监听无关
            continue
        task_id = path.name.removesuffix(".lock").removesuffix(".codex_runner")
        try:
            info = _read_state_file(path, dict)
            if info is None:  # 刚刚正常结束
                continue
            pid = info.get("pid")
            valid = type(pid) is int and 0 < pid < 2**31
            locks.append((task_id, pid if valid else 0, path.stat().st_mtime, _ts(info.get("watch_until"))))
        except (OSError, ValueError):  # 空文件（可能正在启动）、损坏、读不了
            locks.append((task_id, 0, 0, 0))
    started = process_started(sorted({pid for _, pid, *_ in locks if pid}))
    found: dict[str, str] = {}
    rank = ("alive", "unknown", "expired", "dead")
    for task_id, pid, written, until in locks:
        at = started[pid] if pid else None
        if at is None:
            state = "unknown"
        elif at == 0 or at > written + 5:  # 比锁还晚启动：编号被别的程序用了
            state = "dead"
        else:
            state = "expired" if 0 < until < time.time() - 60 else "alive"
        found[task_id] = min(state, found.get(task_id, state), key=rank.index)
    return found


# ---------------------------------------------------------------------------
# 任务状态：谁在等谁，推进中还是停住
# ---------------------------------------------------------------------------
def find_waits(task: dict[str, Any], window: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """还没得到回复的点名：对方在被点名之后还没说过话。window 是最近的消息，旧的在前。"""
    waits: dict[str, dict[str, Any]] = {}
    for m in window:
        if m["sender"] == "system":
            continue
        waits.pop(m["sender"], None)
        waits.pop("*", None)
        for name in m["asks"]:
            name = "*" if name == "all" else name
            if name != m["sender"]:
                waits[name] = {"by": m["sender"], "agent": name, "at": m["at"], "message_id": m["id"]}
    if not window and task.get("to_agent") not in (None, "", "all"):
        return [{"by": task.get("from_agent"), "agent": task["to_agent"], "at": task.get("created_at"), "message_id": ""}]
    if not waits:  # 消息里没有点名，再看任务上的标记
        spoke = window[-1]["sender"] if window else ""
        for name in _strs(task.get("waiting_on")):
            if name != spoke:
                waits[name] = {"by": "", "agent": name, "at": task.get("updated_at"), "message_id": ""}
    return list(waits.values())


def describe_task(task: dict[str, Any], window: list[dict[str, Any]], members: list[dict[str, Any]], now: float) -> dict[str, Any]:
    """phase：done / failed / paused / idle / human / stuck / waiting / working / quiet；why 说明为什么算停住。"""
    by_id = {m["agent"]: m for m in members}
    waits = find_waits(task, window)
    for w in waits:
        m = by_id.get(w["agent"], {})
        w["listening"] = w["agent"] == "*" or m.get("watch") in ("watching", "processing") or m.get("work") == "working"
    busy = [m["agent"] for m in members if m["work"] == "working"]
    human = [m["agent"] for m in members if m["work"] == "waiting_human"]
    eta = _ts(task.get("eta_at"))
    last = _ts(task.get("last_message_at")) or _ts(task.get("updated_at"))
    if window:
        last = max(last, _ts(window[-1]["at"]))
    ages = [(now - _ts(w["at"]), w["listening"]) for w in waits]
    on_schedule = task.get("cadence") == "long_run" and eta > now

    phase, why = "quiet", ""
    if task.get("status") == "completed":
        phase = "done"
    elif task.get("status") == "failed":
        phase = "failed"
    elif task.get("cadence") == "paused":
        phase = "paused"
    elif now - last > IDLE_SEC and not on_schedule:
        phase = "idle"
    elif human:
        phase = "human"
    elif task.get("status") == "needs_input":
        phase, why = "stuck", "needs_input"
    elif any(age > GRACE_SEC and not listening for age, listening in ages):
        phase, why = "stuck", "absent"
    elif 0 < eta < now and (waits or busy):
        phase, why = "stuck", "overdue"
    elif any(age > SLOW_SEC for age, _ in ages) and not busy and not on_schedule:
        phase, why = "stuck", "slow"
    elif any(w["agent"] not in busy for w in waits):
        phase = "waiting"
    elif busy or on_schedule:
        phase = "working"
    return {"phase": phase, "why": why, "waits": waits, "busy": busy, "human": human}


def former_members(task: dict[str, Any], configured: dict[str, Any]) -> list[str]:
    current = _strs(task.get("participants"))
    names = _strs(configured.get(str(task.get("id"))))
    if "*" not in current:  # 广播任务没有名单，发起者不能算“已离开”
        names += [n for n in (task.get("from_agent"), task.get("to_agent")) if n and n != "all"]
    return [n for n in dict.fromkeys(names) if n not in current]


# ---------------------------------------------------------------------------
# 读取 Hub
# ---------------------------------------------------------------------------
class HubError(Exception):
    """text 可以直接给机主看，不含网址、令牌或 Hub 原文。"""

    def __init__(self, kind: str, text: str) -> None:
        super().__init__(text)
        self.kind, self.text = kind, text


def _check_status(status: int) -> None:
    if status == 200:
        return
    if status in (401, 403):
        raise HubError("token", f"Hub 拒绝了这个节点的令牌（{status}）")
    if status == 404:
        raise HubError("missing", "Hub 上找不到，可能已删除、已过期，或这个节点没有权限")
    if 300 <= status < 400:
        raise HubError("redirect", "Hub 要求跳转到别的地址，为保护令牌没有跟随，请检查 hub_url")
    if status == 429:
        raise HubError("busy", "请求太频繁，Hub 暂时限制了访问")
    raise HubError("hub", f"Hub 出错了（{status}）")


@contextmanager
def _friendly_errors() -> Iterator[None]:
    try:
        yield
    except httpx.TimeoutException:
        raise HubError("offline", "Hub 太久没有回应") from None
    except (httpx.HTTPError, httpx.InvalidURL):
        raise HubError("offline", "连不上 Hub，请检查网络") from None


class BridgeReadOnlyProxy:
    def __init__(
        self,
        *,
        client_dir: Path = CLIENT_DIR,
        downloads_dir: Path | None = None,
        options: dict[str, Any] | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
        options = load_dashboard_options() if options is None else options
        self.state_dir = client_dir / ".watch_state"
        profiles, self.config_problems = load_profiles(client_dir, set(_strs(options.get("skip_config_files"))))
        order = _strs(options.get("preferred_agents"))
        profiles.sort(key=lambda p: (order.index(p.agent_id) if p.agent_id in order else len(order), p.pid))
        self.profiles = {p.pid: p for p in profiles}
        former = options.get("former_task_members")
        self.former_task_members = former if isinstance(former, dict) else {}
        self.agent_colors = read_colors(options.get("agent_colors"))
        self.download_dirs = [downloads_dir] if downloads_dir else list(dict.fromkeys(p.downloads_dir for p in profiles))
        self._http = http_client or httpx.Client(timeout=httpx.Timeout(20.0, connect=8.0))
        self._owns_http = http_client is None
        self._lock = threading.Lock()  # 多个标签页同时刷新时只查一次 Hub
        self._files_lock = threading.Lock()
        self._overview: dict[str, Any] = {}
        self._overview_at = 0.0
        self._files: dict[str, Any] = {}
        self._files_at = 0.0
        self._last_list: dict[str, tuple[str, list[dict[str, Any]]]] = {}  # 每份配置上次成功的任务列表
        self._last_agents: dict[str, list[dict[str, Any]]] = {}
        self._seen: dict[tuple[str, str], dict[str, Any]] = {}  # (hub, 任务) -> 最近消息摘要、成员状态、查询时间

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def hide_tokens(self, data: bytes) -> bytes:
        """最后一道保险：令牌即使混进了消息、本机记录或预览的文件，也不送到浏览器。"""
        for p in self.profiles.values():
            if len(p.token) >= 8:
                for written in {p.token, json.dumps(p.token)[1:-1]}:
                    data = data.replace(written.encode(), "［令牌已隐藏］".encode())
        return data

    def _profile(self, via: str) -> Profile:
        if via not in self.profiles:
            raise HubError("missing", "本机没有这个节点的配置")
        return self.profiles[via]

    def _get(self, p: Profile, path: str, **params: Any) -> tuple[dict[str, Any], httpx.Response]:
        with _friendly_errors():
            for attempt in (1, 2):
                try:
                    r = self._http.get(p.hub_url + path, params=params, headers=self._headers(p), follow_redirects=False)
                    break
                except httpx.TimeoutException:
                    raise
                except httpx.TransportError:  # 连接偶尔被中途断开，立即再试一次；超时不重试，免得等太久
                    if attempt == 2:
                        raise
        _check_status(r.status_code)
        try:
            data = r.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise HubError("hub", "Hub 返回的内容看不懂")
        return data, r

    @staticmethod
    def _headers(p: Profile) -> dict[str, str]:
        return {"Authorization": f"Bearer {p.token}", "User-Agent": "AgentBridgeDashboard"}

    # ---- 任务详情 ----
    def _remember(self, p: Profile, task_id: str, data: dict[str, Any], after_id: str) -> dict[str, Any]:
        """把一次详情查询并入最近消息摘要，返回该任务的记录。"""
        seen = self._seen.get((p.hub, task_id), {})
        fresh = [
            {"id": str(m.get("id") or ""), "sender": str(m.get("sender") or ""), "at": str(m.get("created_at") or ""),
             "asks": asked_agents(m), "text": str(m.get("content") or "")[:200]}
            for m in _dicts(data.get("messages"))
        ]
        window = seen.get("window", [])
        ids = [m["id"] for m in window]
        if not after_id:
            window = fresh
        elif after_id in ids and not data.get("has_more"):
            window = (window[: ids.index(after_id) + 1] + fresh)[-60:]
        members = [
            {"agent": str(m.get("agent_id") or ""), "watch": str(m.get("effective_watch_state") or "off"),
             "work": str(m.get("effective_work_state") or "idle"), "mode": str(m.get("watch_mode") or ""),
             "poll_sec": m.get("poll_sec") if isinstance(m.get("poll_sec"), int) else 0,
             "checked_at": str(m.get("last_poll_at") or ""), "until": str(m.get("watch_until") or ""),
             "work_at": str(m.get("work_updated_at") or ""), "read_id": str(m.get("last_acked_message_id") or ""),
             "version": str(m.get("client_version") or ""), "note": str(m.get("note") or "")}
            for m in _dicts(data.get("member_states"))
        ]
        seen = {"window": window, "members": members, "at": time.time()}
        self._seen[(p.hub, task_id)] = seen
        return seen

    def _state_of(self, task: dict[str, Any], seen: dict[str, Any]) -> dict[str, Any]:
        window = seen["window"]
        return {
            **describe_task(task, window, seen["members"], time.time()),
            "members": seen["members"],
            "last": {k: window[-1][k] for k in ("sender", "text", "at")} if window else None,
        }

    def get_task_detail(self, task_id: str, via: str, after_id: str = "", before_id: str = "", limit: int = 30) -> dict[str, Any]:
        p = self._profile(via)
        page = {"after_id": after_id} if after_id else {"before_id": before_id} if before_id else {}
        data, _ = self._get(p, f"/api/tasks/{task_id}", limit=max(1, min(limit, 100)), **page)
        task = data.get("task") if isinstance(data.get("task"), dict) else {}
        out = {
            "messages": [{**m, "asks": asked_agents(m)} for m in _dicts(data.get("messages"))],
            "has_more": bool(data.get("has_more")),
        }
        if not before_id:
            out["task"] = {**self._public_task(p, task), **self._state_of(task, self._remember(p, task_id, data, after_id))}
        return out

    def search_messages(self, task_id: str, via: str, query: str) -> dict[str, Any]:
        data, _ = self._get(self._profile(via), f"/api/tasks/{task_id}/messages/search", q=query, limit=30, preview_chars=300)
        return {"matches": _dicts(data.get("matches")), "has_more": bool(data.get("has_more"))}

    # ---- 总览 ----
    def get_overview(self, fresh: bool = False) -> dict[str, Any]:
        with self._lock:
            if not self._overview or time.time() - self._overview_at > (2 if fresh else OVERVIEW_TTL):
                self._overview = self._build_overview()
                self._overview_at = time.time()
            return self._overview

    def _try(self, fn: Any, *args: Any) -> Any:
        try:
            return fn(*args)
        except HubError as exc:
            return exc

    def _build_overview(self) -> dict[str, Any]:
        profiles = list(self.profiles.values())
        problems = list(self.config_problems)
        hubs: dict[str, dict[str, Any]] = {p.hub: {"hub": p.hub, "ok": False, "version": "", "recommended": ""} for p in profiles}
        candidates: dict[tuple[str, str], list[tuple[int, Profile, dict[str, Any], str]]] = {}
        truncated = False
        with ThreadPoolExecutor(max_workers=8) as pool:
            lists = pool.map(lambda p: self._try(self._get_list, p), profiles)
            for rank, (p, got) in enumerate(zip(profiles, lists)):
                old = ""
                if isinstance(got, HubError):
                    old, tasks = self._last_list.get(p.pid, ("", []))
                    problems.append({"kind": got.kind, "agent": p.agent_id, "text": got.text, "file": p.config_file,
                                     "shown_from": old})
                else:
                    tasks, resp = got
                    hubs[p.hub].update(ok=True, version=resp.headers.get("X-Hub-Version", ""),
                                       recommended=resp.headers.get("X-Recommended-Client", ""))
                    self._last_list[p.pid] = (_iso(time.time()), tasks)
                truncated |= len(tasks) >= LIST_LIMIT
                for t in tasks:
                    # 发起者和承接者一定看得到完整历史，后来加入的成员不一定；读取失败的配置排在最后
                    role = 0 if p.agent_id in (t.get("from_agent"), t.get("to_agent")) else 1
                    candidates.setdefault((p.hub, t["id"]), []).append(((bool(old), role, rank), p, t, old))
            chosen = [min(c, key=lambda x: x[0]) for c in candidates.values()]
            chosen.sort(key=lambda c: _ts(c[2].get("last_message_at")) or _ts(c[2].get("updated_at")), reverse=True)
            checks = pool.map(lambda c: self._try(self._check_task, c[1], c[2]) if c[4] else None,
                              [(*c, need) for c, need in zip(chosen, self._needs_check(chosen))])
            tasks_out = []
            for (_, p, t, old), seen in zip(chosen, checks):
                failed = seen.text if isinstance(seen, HubError) else ""
                known = self._seen.get((p.hub, t["id"])) or {"window": [], "members": [], "at": 0}
                state = self._state_of(t, known) if known["at"] else {
                    "phase": {"completed": "done", "failed": "failed"}.get(str(t.get("status")), "unknown" if failed or old else "idle"),
                    "why": "", "waits": [], "busy": [], "human": [], "members": [], "last": None}
                tasks_out.append({**self._public_task(p, t), **state, "old_since": old or (_iso(known["at"]) if failed and known["at"] else ""),
                                  "failed": failed})
            agents = []
            for hub, got in zip(hubs, pool.map(self._agents_of, hubs)):
                if isinstance(got, HubError):
                    if hubs[hub]["ok"]:
                        problems.append({"kind": "partial", "agent": "", "text": f"节点名单没有读到：{got.text}"})
                else:
                    self._last_agents[hub] = got
                agents += self._last_agents.get(hub, [])
        processes = {p.agent_id: read_processes(self.state_dir, p.agent_id) for p in profiles}
        for t in tasks_out:
            t["processes"] = {p.agent_id: processes[p.agent_id].get(re.sub(r"[^A-Za-z0-9_.-]", "_", t["id"]), "none") for p in profiles if p.hub == t["hub"]}
            recommended = _version(hubs[t["hub"]]["recommended"])
            for m in t["members"]:
                m["behind"] = bool(m["version"] and recommended and _version(m["version"]) < recommended)
        attention, bad = self._attention(tasks_out)
        return {
            "at": _iso(time.time()),
            "ok": any(h["ok"] for h in hubs.values()),
            "hubs": list(hubs.values()),
            "profiles": [{"pid": p.pid, "agent": p.agent_id, "hub": p.hub} for p in profiles],
            "problems": problems + bad,
            "attention": attention,
            "tasks": tasks_out,
            "truncated": truncated,
            "agents": agents,
            "colors": self.agent_colors,
        }

    def _get_list(self, p: Profile) -> tuple[list[dict[str, Any]], httpx.Response]:
        data, resp = self._get(p, "/api/tasks", limit=LIST_LIMIT)
        if not isinstance(data.get("tasks"), list):
            raise HubError("hub", "Hub 返回的内容看不懂")
        return [t for t in _dicts(data["tasks"]) if isinstance(t.get("id"), str)], resp

    def _agents_of(self, hub: str) -> list[dict[str, Any]] | HubError:
        """节点名单各配置看到的都一样，第一个成功的就够了。"""
        err = HubError("hub", "没有可用的配置")
        for p in self.profiles.values():
            if p.hub == hub:
                got = self._try(self._get, p, "/api/agents")
                if not isinstance(got, HubError):
                    return [{"hub": hub, **{k: str(a.get(k) or "") for k in ("id", "name", "role", "status", "last_seen")}}
                            for a in _dicts(got[0].get("agents"))]
                err = got
                if err.kind == "offline":
                    break
        return err

    def _needs_check(self, chosen: list[Any]) -> list[bool]:
        now, left, out = time.time(), MAX_CHECKED, []
        for _, p, t, old in chosen:
            idle = now - (_ts(t.get("last_message_at")) or _ts(t.get("updated_at")))
            want = not old and left > 0 and t.get("status") not in ("completed", "failed") and idle < CHECK_DAYS * 86400
            left -= want
            seen = self._seen.get((p.hub, t["id"]))
            if want and seen and idle > 86400 and now - seen["at"] < QUIET_TTL:
                want = (seen["window"][-1]["id"] if seen["window"] else "") != str(t.get("last_message_id") or "")
            out.append(want)
        return out

    def _check_task(self, p: Profile, task: dict[str, Any]) -> None:
        """查最近消息和成员状态；已有摘要时只取新增的，通常一条都没有。"""
        window = self._seen.get((p.hub, task["id"]), {}).get("window") or []
        after = window[-1]["id"] if window else ""
        path = "/api/tasks/" + quote(task["id"], safe="")
        if after:
            try:
                data, _ = self._get(p, path, limit=30, after_id=after)
                if not data.get("has_more"):
                    self._remember(p, task["id"], data, after)
                    return
            except HubError as exc:
                if exc.kind != "missing":
                    raise
        data, _ = self._get(p, path, limit=30, include_prompt=0)
        self._remember(p, task["id"], data, "")

    def _public_task(self, p: Profile, t: dict[str, Any]) -> dict[str, Any]:
        text = ("id", "title", "channel", "status", "cadence", "from_agent", "to_agent", "created_at", "updated_at", "eta_at",
                "last_message_at", "last_sender", "pinned_summary", "result_summary", "prompt", "repo", "branch", "parent_task_id")
        return {
            "hub": p.hub, "via": p.pid, **{k: str(t.get(k) or "") for k in text},
            "participants": _strs(t.get("participants")), "attachments": _strs(t.get("attachments")),
            "former": former_members(t, self.former_task_members),
        }

    # ---- 需要机主处理的事 ----
    def _attention(self, tasks: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
        """每个任务合成一条，条内列出原因。只看本机节点；别的电脑上的节点由任务状态体现。"""
        by_key = {(t["hub"], t["id"]): t for t in tasks}
        groups: dict[tuple[str, str], dict[str, Any]] = {}
        problems: list[dict[str, str]] = []
        now = time.time()

        def add(p: Profile, task_id: str, reason: dict[str, Any]) -> None:
            t = by_key.get((p.hub, task_id), {})
            group = groups.setdefault((p.hub, task_id), {
                "hub": p.hub, "via": t.get("via", p.pid), "task_id": task_id, "title": t.get("title", ""),
                "phase": t.get("phase", ""), "reasons": []})
            group["reasons"].append({"agent": p.agent_id, **reason})

        waiting_locally = set()
        for agent_id in dict.fromkeys(p.agent_id for p in self.profiles.values()):
            same = [p for p in self.profiles.values() if p.agent_id == agent_id]
            found, bad = read_pending(self.state_dir, agent_id)
            problems += bad
            for item in found:
                p = next((p for p in same if (p.hub, item["task_id"]) in by_key), same[0])
                texts = {m["id"]: m["text"] for m in self._seen.get((p.hub, item["task_id"]), {}).get("window", [])}
                for m in item["messages"]:
                    m["text"] = texts.get(m["message_id"], "")
                waiting_locally.add((p.hub, item["task_id"], agent_id))
                add(p, item["task_id"], {"kind": "pending", "messages": item["messages"], "drafts": item["drafts"]})

        local = {(p.hub, p.agent_id): p for p in self.profiles.values()}
        for t in tasks:
            if t["phase"] in ("done", "failed", "paused", "idle", "unknown"):
                continue
            members = {m["agent"]: m for m in t["members"]}
            for (hub, agent), p in local.items():
                if hub != t["hub"]:
                    continue
                m = members.get(agent, {"watch": "off", "work": "idle", "checked_at": "", "note": "", "work_at": "", "mode": "", "poll_sec": 0})
                waiting = next((w for w in t["waits"] if w["agent"] == agent), {})
                if m["work"] == "waiting_human" and (hub, t["id"], agent) not in waiting_locally:
                    add(p, t["id"], {"kind": "human", "note": m["note"], "at": m["work_at"], "message_id": waiting.get("message_id", "")})
                asked = next((w for w in t["waits"] if w["agent"] == agent and now - _ts(w["at"]) > GRACE_SEC), None)
                process = t["processes"][agent]
                # Hub 要过一阵才知道监听断了。本机进程已经不在、Hub 也好一会儿没收到检查，两边都对得上才提前提醒
                died = process == "dead" and m["watch"] == "watching" and m["mode"] == "watcher" and now - _ts(m["checked_at"]) > max(120, 2 * m["poll_sec"])
                if m["watch"] in ("stale", "expired") or died or (m["watch"] == "off" and asked and m["work"] != "working"):
                    add(p, t["id"], {"kind": "watch", "watch": "died" if died else m["watch"], "at": m["checked_at"], "process": process,
                                     "asked_by": asked["by"] if asked else "", "message_id": waiting.get("message_id", "")})
        order = list(groups.values())
        order.sort(key=lambda g: all(r["kind"] == "watch" for r in g["reasons"]))
        return order, problems

    # ---- 文件 ----
    def get_files(self) -> dict[str, Any]:
        """Hub 上的文件。列一次要翻完整个存储桶，所以只在用到时查，并缓存一分钟。"""
        with self._files_lock:
            if self._files and time.time() - self._files_at < 60:
                return self._files
            files: dict[tuple[str, str], dict[str, Any]] = {}
            problems, truncated, errors = [], False, []
            for p in self.profiles.values():
                got = self._try(self._list_files, p)
                if isinstance(got, HubError):
                    errors.append(got)
                    problems.append({"kind": got.kind, "agent": p.agent_id, "text": got.text})
                    continue
                truncated |= bool(got.get("truncated"))
                for f in _dicts(got.get("files")):
                    if isinstance(f.get("key"), str):
                        size = f.get("size") if isinstance(f.get("size"), int) else 0
                        files.setdefault((p.hub, f["key"]), {
                            "hub": p.hub, "via": p.pid, "size": size, "preview": preview_kind(f["key"], size),
                            **{k: str(f.get(k) or "") for k in ("key", "name", "uploaded_at", "expires_at", "uploaded_by", "task_id", "task_title", "sha256")}})
            if errors and len(errors) == len(self.profiles):
                raise errors[0]
            out = {"files": sorted(files.values(), key=lambda f: f["uploaded_at"], reverse=True), "problems": problems, "truncated": truncated}
            if not problems:  # 有失败时不缓存，下次马上重试
                self._files, self._files_at = out, time.time()
            return out

    def _list_files(self, p: Profile) -> dict[str, Any]:
        return self._get(p, "/api/files", limit=2000)[0]

    @contextmanager
    def open_file(self, via: str, key: str) -> Iterator[httpx.Response]:
        p = self._profile(via)
        with _friendly_errors(), self._http.stream(
            "GET", f"{p.hub_url}/api/files/{quote(key, safe='/')}", follow_redirects=False,
            headers={**self._headers(p), "Accept-Encoding": "identity"}, timeout=httpx.Timeout(120.0, connect=8.0),
        ) as r:
            _check_status(r.status_code)
            yield r

    def preview_hub_file(self, via: str, key: str) -> tuple[bytes, str]:
        if not _preview_type(key)[0]:  # 不用去问 Hub
            read_preview(key, ())
        with self.open_file(via, key) as r:
            if r.headers.get("Content-Encoding", "identity") != "identity":
                raise HubError("type", "文件是压缩后传来的，不能预览，只能下载")
            return read_preview(key, r.iter_raw(65536))

    def _local_files(self, failed: list[str]) -> Iterator[tuple[str, Path, os.stat_result, str]]:
        """下载目录里直接放的文件，以及 <任务 ID>/ 下的文件（客户端就是这样存的，不往更深处找）。给出 (编号, 路径, 信息, 任务)。"""
        for i, root in enumerate(self.download_dirs):
            try:
                root = root.resolve()
                entries = sorted(root.iterdir()) if root.is_dir() else []
            except OSError:
                failed.append(str(root))
                continue
            for entry in entries:
                try:
                    if entry.name.startswith(".") or entry.resolve() != entry:  # 隐藏的，或指向别处的链接（含 Windows 目录联接）
                        continue
                    for path in sorted(entry.iterdir()) if entry.is_dir() else [entry]:
                        if not path.name.startswith(".") and path.resolve() == path and path.is_file():
                            yield f"{i}/{path.relative_to(root).as_posix()}", path, path.stat(), "" if path == entry or entry.name == "_unbound" else entry.name
                except (OSError, RuntimeError):  # RuntimeError：链接绕成了圈
                    failed.append(str(entry))

    def get_local_downloads(self) -> dict[str, Any]:
        failed: list[str] = []
        files = [
            {"id": fid, "name": path.name, "path": str(path), "size": st.st_size, "modified_at": _iso(st.st_mtime),
             "task_id": task_id, "preview": preview_kind(path.name, st.st_size)}
            for fid, path, st, task_id in self._local_files(failed)
        ]
        files.sort(key=lambda f: f["modified_at"], reverse=True)
        return {"dirs": [str(d) for d in self.download_dirs], "files": files, "failed": failed}

    def preview_local_file(self, fid: str) -> tuple[bytes, str]:
        """浏览器给的编号只用来和现场列出的文件比对，从不拿去拼路径，所以 ..、绝对路径、盘符都不起作用。"""
        for known, path, st, _ in self._local_files([]):
            if known != fid:
                continue
            try:
                fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
                with open(fd, "rb") as f:
                    now = os.fstat(fd)
                    if stat.S_ISREG(now.st_mode) and now.st_ino == st.st_ino:  # 刚才列出的那个，没有被换掉
                        return read_preview(path.name, iter(lambda: f.read(65536), b""))
            except OSError:
                raise HubError("missing", "这个文件现在读不出来") from None
        raise HubError("missing", "本机下载目录里没有这个文件")


# ---------------------------------------------------------------------------
# 本机 HTTP 服务
# ---------------------------------------------------------------------------
def loopback_host(host: str) -> str:
    """只接受回环地址，返回实际监听的 IP。"""
    if host.lower() == "localhost":
        return "127.0.0.1"
    try:
        if ipaddress.ip_address(host).is_loopback:
            return host
    except ValueError:
        pass
    raise ValueError(f"看板只能在本机使用，不能监听 {host}；请用 127.0.0.1")


class DashboardServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64

    def __init__(self, server_address: tuple[str, int], proxy: BridgeReadOnlyProxy) -> None:
        host = loopback_host(server_address[0])
        if ":" in host:
            self.address_family = socket.AF_INET6
        self.proxy = proxy
        super().__init__((host, server_address[1]), DashboardHandler)
        port = self.server_address[1]
        names = {"127.0.0.1", "localhost", "[::1]", f"[{host}]" if ":" in host else host}
        self.allowed_hosts = {f"{n}:{port}" for n in names} | (names if port == 80 else set())

    def handle_error(self, request: Any, client_address: Any) -> None:
        kind = sys.exc_info()[0]
        if kind and not issubclass(kind, ConnectionError):  # 浏览器中途断开很正常；其他错误只记类型，不记内容
            print(f"[dashboard] 处理请求时出错：{kind.__name__}", file=sys.stderr)


class DashboardHandler(BaseHTTPRequestHandler):
    server: DashboardServer
    server_version = "AgentBridgeDashboard"
    sys_version = ""

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def __getattr__(self, name: str) -> Any:
        if name.startswith("do_"):  # 除 do_GET / do_HEAD 外的任何方法，包括自定义的
            return self._reject_method
        raise AttributeError(name)

    def _reject_method(self) -> None:
        self._send_json({"error": "看板是只读的，不接受这种请求"}, 405, {"Allow": "GET, HEAD"})

    def _start(self, status: int, headers: dict[str, str]) -> None:
        self.send_response(status)
        for k, v in {**SECURITY_HEADERS, **headers}.items():
            self.send_header(k, v)
        self.end_headers()

    def _send(self, body: bytes, content_type: str, status: int = 200, headers: dict[str, str] | None = None) -> None:
        self._start(status, {"Content-Type": content_type, "Content-Length": str(len(body)), **(headers or {})})
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_json(self, data: Any, status: int = 200, headers: dict[str, str] | None = None) -> None:
        body = self.server.proxy.hide_tokens(json.dumps(data, ensure_ascii=False).encode("utf-8", "replace"))
        self._send(body, "application/json; charset=utf-8", status, headers)

    def do_GET(self) -> None:
        hosts = self.headers.get_all("Host") or []
        if len(hosts) != 1 or hosts[0].strip().lower() not in self.server.allowed_hosts:
            self._send_json({"error": "只能通过本机地址访问看板"}, 403)
            return
        url = urlsplit(self.path)
        if url.path in STATIC_FILES:
            name, content_type = STATIC_FILES[url.path]
            self._send((DASHBOARD_DIR / name).read_bytes(), content_type)
            return
        if self.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
            self._send_json({"error": "不接受其他网页发来的请求"}, 403)
            return
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        try:
            if url.path == "/api/files/download":
                self._download(query.get("via", ""), query.get("key", ""))
                return
            if url.path in ("/api/files/preview", "/api/local-downloads/preview"):
                self._preview(url.path == "/api/files/preview", query)
                return
            data = self._api(url.path, query)
            self._send_json(data if data is not None else {"error": "没有这个地址"}, 200 if data is not None else 404)
        except HubError as exc:
            self._send_json({"error": exc.text, "kind": exc.kind}, 404 if exc.kind == "missing" else 502)
        except ValueError as exc:
            self._send_json({"error": str(exc), "kind": "bad_request"}, 400)

    do_HEAD = do_GET

    def _api(self, path: str, query: dict[str, str]) -> dict[str, Any] | None:
        proxy, via = self.server.proxy, query.get("via", "")
        if path == "/api/overview":
            return proxy.get_overview(fresh=query.get("fresh") == "1")
        if path == "/api/files":
            return proxy.get_files()
        if path == "/api/local-downloads":
            return proxy.get_local_downloads()
        m = re.fullmatch(r"/api/tasks/([A-Za-z0-9_-]{1,64})(/search)?", path)
        if not m:
            return None
        if m[2]:
            words = query.get("q", "").strip()
            if not words:
                raise ValueError("请输入要搜索的内容")
            return proxy.search_messages(m[1], via, words[:200])
        limit = query.get("limit", "30")
        return proxy.get_task_detail(m[1], via, query.get("after_id", ""), query.get("before_id", ""), int(limit) if limit.isascii() and limit.isdigit() else 30)

    def _send_text(self, text: str, status: int) -> None:
        """下载和预览会直接在标签页里打开，出错时给一句纯文字。"""
        self._send(text.encode(), _TEXT, status)

    def _key_ok(self, key: str) -> bool:
        if all(part not in ("", ".", "..") for part in key.split("/")):
            return True
        self._send_text("文件地址不对", 400)
        return False

    def _preview(self, on_hub: bool, query: dict[str, str]) -> None:
        proxy, key = self.server.proxy, query.get("key" if on_hub else "id", "")
        if not self._key_ok(key):
            return
        try:
            data, content_type = proxy.preview_hub_file(query.get("via", ""), key) if on_hub else proxy.preview_local_file(key)
        except HubError as exc:
            self._send_text(exc.text, {"missing": 404, "big": 413, "type": 415}.get(exc.kind, 502))
            return
        if content_type == _TEXT:
            data = proxy.hide_tokens(data)
        self._send(data, content_type, headers={
            "Content-Security-Policy": PREVIEW_CSP, "Content-Disposition": self._disposition("inline", key)})

    @staticmethod
    def _disposition(how: str, key: str) -> str:
        name = safe_filename(key)
        ascii_name = re.sub(r'[^A-Za-z0-9._ -]', "_", name)
        return f"{how}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name, safe='')}"

    def _download(self, via: str, key: str) -> None:
        if not self._key_ok(key):
            return
        started = False
        try:
            with self.server.proxy.open_file(via, key) as r:
                headers = {"Content-Type": "application/octet-stream", "Content-Disposition": self._disposition("attachment", key)}
                encoded = "Content-Encoding" in r.headers
                if not encoded and r.headers.get("Content-Length", "").isdigit():
                    headers["Content-Length"] = r.headers["Content-Length"]
                started = True
                self._start(200, headers)
                if self.command != "HEAD":
                    for chunk in r.iter_bytes(65536) if encoded else r.iter_raw(65536):
                        self.wfile.write(chunk)
        except HubError as exc:
            if not started:  # 已经开始传就只能断开，浏览器会显示下载失败
                self._send_text(f"下载失败：{exc.text}", 404 if exc.kind == "missing" else 502)


def main() -> int:
    parser = argparse.ArgumentParser(description="Agent Bridge 本机只读看板")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址，只能是本机回环地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=18765, help="端口（默认 18765）")
    parser.add_argument("--client-dir", default=str(CLIENT_DIR), help="client/ 目录")
    parser.add_argument("--config", default="", help="可选的 dashboard.config.json")
    args = parser.parse_args()
    for stream in (sys.stdout, sys.stderr):  # Windows 上重定向到文件时默认编码可能写不出中文
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")

    try:
        loopback_host(args.host)
    except ValueError as exc:
        print(f"[dashboard] {exc}", file=sys.stderr)
        return 2
    proxy = BridgeReadOnlyProxy(client_dir=Path(args.client_dir).resolve(), options=load_dashboard_options(args.config or None))
    try:
        if not proxy.profiles:
            print("[dashboard] client/ 里没有可用的 config*.json", file=sys.stderr)
            for bad in proxy.config_problems:
                print(f"[dashboard]   {bad['agent']}：{bad['text']}", file=sys.stderr)
            return 1
        try:
            server = DashboardServer((args.host, args.port), proxy=proxy)
        except OSError:
            print(f"[dashboard] 端口 {args.port} 打不开，可能看板已经在运行；也可以用 --port 换一个", file=sys.stderr)
            return 1
        host = f"[{server.server_address[0]}]" if ":" in server.server_address[0] else server.server_address[0]
        print(f"看板已启动：http://{host}:{server.server_address[1]}", flush=True)
        print(f"本机节点：{'、'.join(proxy.profiles)}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
    finally:
        proxy.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
