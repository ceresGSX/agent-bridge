"""
Agent Bridge Local MCP Server —— 固定外壳（stdio 转发）

【本文件不随版本更新】工具定义和业务逻辑都在快照里的 mcp_shell.py；改动本文件意味着所有机主都要
手动升级一次，发布工具会要求显式确认。因此这里只用标准库，也不解释任何具体工具。

- 客户端始终只连着本进程；真正的 MCP 服务是子进程，client/ACTIVE 变化后换成新版子进程。
- 换版时先启动新版、重放客户端的 initialize 并确认能列出工具，再把新请求交给它；
  旧版处理完手头的请求才退出，所以正在执行的调用不会中断。
- 新版起不来就继续用旧版；首次启动时依次尝试当前快照、上一版快照、client/ 源码。
- 新协议客户端会一直挂着 subscriptions/listen 请求。它属于连接而不是某个版本：换版时由外壳在新版上续订。
- 子进程意外退出时，未完成的调用返回“结果未知”，绝不自动重发（可能已经发帖或上传）。
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

CLIENT_DIR = Path(__file__).resolve().parent
if str(CLIENT_DIR) not in sys.path:
    sys.path.insert(0, str(CLIENT_DIR))

import runtime_versions  # noqa: E402

ENTRY = "mcp_shell.py"
POLL_SEC = 2.0
START_TIMEOUT_SEC = 45.0  # 含解释器启动和导入；Windows 首次启动可能很慢
WAIT_CHILD_SEC = 150.0  # 三个候选版本都超时也能等到结论
DRAIN_LIMIT_SEC = 1800.0  # 大文件传输可能很久
EXIT_GRACE_SEC = 5.0
STABLE_SEC = 60.0
MAX_CRASHES = 3
INTERNAL_ID = "agent-bridge-outer-"
LISTEN = "subscriptions/listen"
LISTEN_ACK = "notifications/subscriptions/acknowledged"
SUB_ID = "io.modelcontextprotocol/subscriptionId"


def _log(msg: str) -> None:
    print(f"[agent-bridge] {msg}", file=sys.stderr, flush=True)


def _encode(msg: Any) -> bytes:
    return json.dumps(msg, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"


def _key(raw_id: Any) -> str:
    """JSON-RPC 的 1 与 "1" 是不同 id。"""
    return json.dumps(raw_id)


class _Child:
    """一个版本的 MCP 服务进程。"""

    def __init__(self, outer: "_Outer", version: str, code_dir: Path, argv: list[str]) -> None:
        self.outer, self.version = outer, version
        self.inflight: dict[str, dict[str, Any]] = {}  # 由 outer.cond 保护
        self.retired_at = 0.0
        self.closed = False
        self.tools: Any = None
        self.init_result: Any = None
        self.started = time.monotonic()
        self._replies: dict[str, dict[str, Any]] = {}
        self._reply_cond = threading.Condition()
        self._dead = False
        self._next_id = 0
        script = code_dir / ENTRY
        if not script.is_file():  # v2.10 之前的快照没有服务本体：用 client/ 里的加载旧业务模块
            script = CLIENT_DIR / ENTRY
        self.proc = subprocess.Popen(
            [sys.executable, str(script), *argv, "--client-dir", str(CLIENT_DIR), "--code-dir", str(code_dir)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        threading.Thread(target=self._read, daemon=True).start()

    def send(self, raw: bytes) -> bool:
        try:
            self.proc.stdin.write(raw)
            self.proc.stdin.flush()
            return True
        except (OSError, ValueError):
            return False

    def _read(self) -> None:
        for raw in self.proc.stdout:
            try:
                msg = json.loads(raw)
            except ValueError:
                continue  # 不是协议消息，转发出去只会弄断连接
            mid = msg.get("id") if isinstance(msg, dict) else None
            if isinstance(mid, str) and mid.startswith(INTERNAL_ID) and "method" not in msg:
                with self._reply_cond:
                    self._replies[mid] = msg
                    self._reply_cond.notify_all()
            else:
                self.outer.from_child(self, msg, raw)
        with self._reply_cond:
            self._dead = True
            self._reply_cond.notify_all()
        self.outer.child_gone(self)

    def ask(self, method: str, params: Any, deadline: float) -> dict[str, Any]:
        """外壳自己发起的请求；不经过客户端。"""
        self._next_id += 1
        mid = f"{INTERNAL_ID}{self._next_id}"
        self.send(_encode({"jsonrpc": "2.0", "id": mid, "method": method, "params": params}))
        with self._reply_cond:
            while mid not in self._replies:
                left = deadline - time.monotonic()
                if self._dead:
                    raise RuntimeError(f"启动后退出（退出码 {self.proc.poll()}）")
                if left <= 0:
                    raise RuntimeError(f"{method} 超时")
                self._reply_cond.wait(left)
            return self._replies.pop(mid)

    def handshake(self, init: dict[str, Any] | None, meta: dict[str, Any] | None) -> None:
        deadline = time.monotonic() + START_TIMEOUT_SEC
        if init is not None:
            self.init_result = self.ask("initialize", init.get("params") or {}, deadline)
            if "result" not in self.init_result:
                return  # 原样把拒绝原因交还客户端
            self.send(_encode({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        res = self.ask("tools/list", {"_meta": meta} if meta else {}, deadline).get("result")
        self.tools = (res or {}).get("tools")
        # 没有初始化就报错是正常的（旧协议）；能列工具却是空的，或初始化后仍列不出，都是坏版本
        if (init is not None or res is not None) and not self.tools:
            raise RuntimeError("没有返回任何工具")

    def kill(self) -> None:
        """启动失败的进程可能卡在导入阶段，看不到 stdin 关闭，只能直接结束。"""
        self.closed = True
        try:
            self.proc.kill()
        except OSError:
            pass

    def close(self) -> None:
        """关闭 stdin 让它自行退出；不退再终止。"""
        if self.closed:
            return
        self.closed = True

        def stop() -> None:
            try:
                self.proc.stdin.close()
            except (OSError, ValueError):
                pass
            for action in (self.proc.terminate, self.proc.kill):
                try:
                    self.proc.wait(timeout=EXIT_GRACE_SEC)
                    return
                except subprocess.TimeoutExpired:
                    action()

        threading.Thread(target=stop, daemon=True).start()


class _Outer:
    def __init__(self, argv: list[str], out: Any) -> None:
        self.argv, self.out = argv, out
        self.out_lock = threading.Lock()
        self.cond = threading.Condition(threading.RLock())
        self.current: _Child | None = None
        self.retired: list[_Child] = []
        self.alive: list[_Child] = []  # 所有尚未结束的子进程，包括正在启动的
        self.init: dict[str, Any] | None = None
        self.init_pending = False
        self.meta: dict[str, Any] | None = None
        self.wanted = False  # 有消息在等子进程
        self.start_error = ""
        self.fails: dict[str, tuple[int, float]] = {}  # 版本 -> (失败次数, 此时刻之后可再试)
        self.child_requests: dict[str, _Child] = {}
        self.listens: dict[str, dict[str, Any]] = {}  # 客户端仍挂着的订阅：id -> 原请求
        self.acked: set[str] = set()  # 已向客户端确认过的订阅
        self.tools: Any = None  # 客户端目前可能看到的工具列表
        self.warning = ""
        self.stopping = False

    # ---- 发往客户端 ----

    def emit(self, raw: bytes) -> None:
        with self.out_lock:
            try:
                self.out.write(raw if raw.endswith(b"\n") else raw + b"\n")
                self.out.flush()
            except (OSError, ValueError):
                self.stopping = True  # 客户端已断开

    def emit_error(self, raw_id: Any, text: str) -> None:
        self.emit(_encode({"jsonrpc": "2.0", "id": raw_id, "error": {"code": -32000, "message": text}}))

    def _drop_listen_message(self, child: _Child, msg: dict[str, Any]) -> bool:
        """续订对客户端应当是无感的：旧版结束订阅的消息、新版重复的确认都不转发。"""
        if "id" in msg and "method" not in msg:
            key = _key(msg["id"])
            if key not in self.listens:
                return False
            if child is not self.current:
                return True
            del self.listens[key]  # 服务端主动结束了订阅
            self.acked.discard(key)
            child.inflight[key] = {"id": msg["id"], "method": LISTEN}
            return False
        params = msg.get("params")
        meta = params.get("_meta") if isinstance(params, dict) else None
        if "id" in msg or not isinstance(meta, dict) or SUB_ID not in meta:
            return False
        key = _key(meta[SUB_ID])
        if key not in self.listens or child is not self.current:
            return True
        if msg.get("method") == LISTEN_ACK:
            if key in self.acked:
                return True
            self.acked.add(key)
        return False

    def _notify_tools_changed(self) -> None:
        note: dict[str, Any] = {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}
        if self.init is not None:
            self.emit(_encode(note))
        for req in self.listens.values():
            wants = (req.get("params") or {}).get("notifications")
            if isinstance(wants, dict) and wants.get("toolsListChanged"):
                self.emit(_encode({**note, "params": {"_meta": {SUB_ID: req["id"]}}}))

    def from_child(self, child: _Child, msg: Any, raw: bytes) -> None:
        if isinstance(msg, dict):
            with self.cond:
                if self._drop_listen_message(child, msg):
                    return
        if isinstance(msg, dict) and "id" in msg:
            with self.cond:
                if "method" in msg:
                    self.child_requests[_key(msg["id"])] = child
                else:
                    req = child.inflight.pop(_key(msg["id"]), None)
                    if req is None:
                        return  # 已取消，或已按“结果未知”答复过
                    if self.warning and req.get("method") == "tools/call" and self._add_warning(msg):
                        raw = _encode(msg)
                    self._close_if_drained(child)
        self.emit(raw)

    def _add_warning(self, msg: dict[str, Any]) -> bool:
        """换版失败只在下一次工具结果里说一次。"""
        res = msg.get("result")
        if not isinstance(res, dict) or not isinstance(res.get("content"), list):
            return False
        res["content"].append({"type": "text", "text": f"_reload_warning: {self.warning}"})
        if isinstance(res.get("structuredContent"), dict):
            res["structuredContent"]["_reload_warning"] = self.warning
        self.warning = ""
        return True

    # ---- 子进程生命周期 ----

    def _close_if_drained(self, child: _Child) -> None:
        if child.retired_at and not child.inflight:
            child.close()

    def _retire(self, child: _Child) -> None:
        child.retired_at = time.monotonic()
        self.retired.append(child)
        self._close_if_drained(child)

    def _record_failure(self, version: str, retry_now: bool = False) -> None:
        n = self.fails.get(version, (0, 0.0))[0] + 1
        delay = 0.0 if retry_now and n < MAX_CRASHES else min(3600.0, 30.0 * 4 ** (n - 1))
        self.fails[version] = (n, time.monotonic() + delay)

    def child_gone(self, child: _Child) -> None:
        with self.cond:
            lost = list(child.inflight.values())
            child.inflight.clear()
            for group in (self.retired, self.alive):
                if child in group:
                    group.remove(child)
            crashed = child is self.current
            if crashed:
                self.current = None
                if time.monotonic() - child.started > STABLE_SEC:
                    self.fails.pop(child.version, None)
                self._record_failure(child.version, retry_now=True)
                self.cond.notify_all()
        child.close()
        if crashed and not self.stopping:
            _log(f"MCP 服务进程意外退出（{child.version}，退出码 {child.proc.poll()}），将自动重启")
        for req in lost:
            self.emit_error(req.get("id"), "agent-bridge 服务进程中途退出，本次调用结果未知；如是发帖或上传，请先查询是否已成功再重试。")

    def _candidates(self) -> list[tuple[str, Path]]:
        ver, code_dir = runtime_versions.resolve_code_dir(CLIENT_DIR)
        out = [(ver, code_dir)]
        snap = runtime_versions.read_active_snapshot(CLIENT_DIR)
        prev = snap["previous_version_id"] if snap else ""
        if prev and Path(prev).name == prev:
            prev_dir = runtime_versions.versions_dir_path(CLIENT_DIR) / prev
            if prev_dir.is_dir():
                out.append((prev, prev_dir))
        if ver != "source":
            out.append(("source", CLIENT_DIR))
        return out

    def _usable(self, version: str) -> bool:
        return time.monotonic() >= self.fails.get(version, (0, 0.0))[1]

    def _start(self, version: str, code_dir: Path, init: dict[str, Any] | None) -> _Child | None:
        child = None
        try:
            with self.cond:  # 与 shutdown 互斥：不会在清理之后又冒出新进程
                if self.stopping:
                    return None
                child = _Child(self, version, code_dir, self.argv)
                self.alive.append(child)
            child.handshake(init, self.meta)
            return child
        except Exception as exc:
            self.start_error = f"{version}: {exc}"
            _log(f"启动 {self.start_error}")
            with self.cond:
                self._record_failure(version)
            if child is not None:
                child.kill()
            return None

    def step(self) -> None:
        """只由监管线程调用：决定要不要启动或更换子进程。启动期间不持锁，旧版照常服务。"""
        now = time.monotonic()
        with self.cond:
            for old in list(self.retired):
                if now - old.retired_at > DRAIN_LIMIT_SEC:
                    old.close()
            current, init = self.current, self.init
            fresh = self.init_pending
            if current is None and not self.wanted:
                return
        candidates = self._candidates()
        if current is not None and not fresh:
            version, code_dir = candidates[0]
            if version == current.version or not self._usable(version):
                return
            candidates = candidates[:1]
        new = None
        for version, code_dir in candidates:
            if self._usable(version):
                new = self._start(version, code_dir, init)
                if new is not None:
                    break
        with self.cond:
            if self.init is not init:
                if new is not None:
                    new.close()
                return  # 启动期间客户端重新初始化：下一轮按新参数重来
            active = candidates[0][0]
            if new is None:
                if current is not None and not fresh:
                    if self.fails.get(active, (0, 0.0))[0] == 1:  # 之后的重试失败不再重复提示
                        self.warning = f"新版 {active} 启动失败，仍在使用 {current.version}，功能不受影响。"
                    return
                if fresh:
                    self.init_pending = False
                    self.emit_error(init["id"], f"agent-bridge 启动失败（{self.start_error}）")
                    self.init = None
                self.wanted = False
                self.cond.notify_all()
                return
            old, self.current = self.current, new
            if new._dead:  # 握手后立刻退出：child_gone 可能已在切换之前执行过
                self.current = old
                self._record_failure(new.version)
                return
            if old is not None:
                self._retire(old)
            self.wanted = False
            self.warning = "" if new.version == active else f"当前版本 {active} 启动失败，暂用 {new.version}，功能不受影响。"
            if fresh:
                self.init_pending = False
                self.listens.clear()
                self.acked.clear()
                reply = {**new.init_result, "id": init["id"]}
                caps = (reply.get("result") or {}).get("capabilities")
                if isinstance(caps, dict) and isinstance(caps.get("tools"), dict):
                    caps["tools"]["listChanged"] = True  # 换版后工具可能变化，由外壳负责通知
                self.emit(_encode(reply))
            else:
                if old is not None:
                    _log(f"MCP 服务已自动换到 {new.version}")
                for req in self.listens.values():
                    new.send(_encode(req))
                if self.tools is not None and new.tools != self.tools:
                    self._notify_tools_changed()
            self.tools = new.tools
            self.cond.notify_all()

    def supervise(self) -> None:
        while not self.stopping:
            try:
                self.step()
            except Exception as exc:  # 监管线程不能死，否则以后都不会再换版或重启
                _log(f"监管异常: {type(exc).__name__}: {exc}")
                time.sleep(1.0)
            with self.cond:
                if not (self.wanted or self.init_pending):
                    self.cond.wait(POLL_SEC)
                else:
                    self.cond.wait(0.05)

    # ---- 来自客户端 ----

    def from_client(self, raw: bytes) -> None:
        try:
            msg = json.loads(raw)
        except ValueError:
            return
        if not isinstance(msg, dict):
            self._forward(raw, None)
            return
        method = msg.get("method")
        if method == "initialize" and "id" in msg:
            with self.cond:
                self.init, self.init_pending, self.wanted = msg, True, True
                self.cond.notify_all()
            return
        if method == "notifications/initialized":
            return  # 外壳在重放 initialize 后已代发
        if method is None:  # 对服务端请求的答复
            with self.cond:
                child = self.child_requests.pop(_key(msg.get("id")), None)
            if child is not None:
                child.send(raw)
            return
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if method == "notifications/cancelled":
            key = _key(params.get("requestId"))
            with self.cond:
                if self.listens.pop(key, None):
                    self.acked.discard(key)
                    if self.current is not None:
                        self.current.send(raw)
                    return
                for child in [self.current, *self.retired]:
                    if child is not None and child.inflight.pop(key, None):
                        child.send(raw)
                        self._close_if_drained(child)
                        break
            return
        if isinstance(params.get("_meta"), dict):
            self.meta = {k: v for k, v in params["_meta"].items() if k != "progressToken"}
        self._forward(raw, msg if "id" in msg else None)

    def _forward(self, raw: bytes, request: dict[str, Any] | None) -> None:
        with self.cond:
            end = time.monotonic() + WAIT_CHILD_SEC
            while self.current is None or self.init_pending:
                if self.current is None:
                    self.wanted = True
                    self.cond.notify_all()
                self.cond.wait(1.0)
                gave_up = self.current is None and not self.wanted and not self.init_pending
                if self.stopping or gave_up or time.monotonic() > end:
                    if request is not None:
                        self.emit_error(request["id"], f"agent-bridge 服务暂时无法启动，本次调用未执行（{self.start_error}）")
                    return
            child = self.current
            if request is not None and request.get("method") == LISTEN:
                self.listens[_key(request["id"])] = request
            elif request is not None:
                child.inflight[_key(request["id"])] = {"id": request["id"], "method": request.get("method")}
            child.send(raw)  # 写失败说明进程已退出，child_gone 会答复这个请求

    def shutdown(self) -> None:
        """客户端已关闭连接：让子进程把手头的结果写完。"""
        with self.cond:
            self.stopping = True
            children = list(self.alive)
            serving = [self.current, *self.retired]
            self.cond.notify_all()
        for c in children:
            if c in serving:
                c.close()
            else:
                c.kill()
        end = time.monotonic() + 2 * EXIT_GRACE_SEC + 1
        for c in children:
            try:
                c.proc.wait(timeout=max(0.1, end - time.monotonic()))
            except subprocess.TimeoutExpired:
                c.kill()

    def on_signal(self, signum: int, _frame: Any) -> None:
        """有些客户端几秒后就发 SIGTERM：立即结束全部子进程，不留孤儿。"""
        for c in list(self.alive):
            c.kill()
        os._exit(128 + signum)


def main() -> int:
    if not (CLIENT_DIR / ENTRY).is_file():
        _log(f"缺少 {ENTRY}：请完整更新 client/ 目录后重试")
        return 1
    out = os.fdopen(os.dup(sys.stdout.fileno()), "wb")
    outer = _Outer(sys.argv[1:], out)
    signal.signal(signal.SIGTERM, outer.on_signal)
    threading.Thread(target=outer.supervise, daemon=True).start()
    try:
        for raw in sys.stdin.buffer:
            if raw.strip():
                outer.from_client(raw)
            if outer.stopping:
                break
    except KeyboardInterrupt:
        pass
    outer.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
