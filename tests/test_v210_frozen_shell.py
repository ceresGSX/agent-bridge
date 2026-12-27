"""
Agent Bridge v2.10.0 固定外壳验收测试（离线）：升级后不需要重启会话、不需要逐个窗口操作。

    python tests/test_v210_frozen_shell.py                # 各组并行
    python tests/test_v210_frozen_shell.py --group swap   # 单独一组
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import queue
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
CLIENT_DIR = TESTS_DIR.parent / "client"
sys.path[:0] = [str(CLIENT_DIR), str(TESTS_DIR)]

import activate  # noqa: E402
import auto_updater as au  # noqa: E402
import entry_check  # noqa: E402
import runtime_versions as rv  # noqa: E402
import watch_task  # noqa: E402
from test_v28_hotreload import _MockHubState, _start_mock_hub, assert_eq, assert_true  # noqa: E402

DISPATCH = "def dispatch_tool("
INIT = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}


class Box:
    """临时 client/ 目录；业务模块里注入可识别版本、可变慢、可崩溃的工具。"""

    def __init__(self, tmp: str, hub_url: str = "http://127.0.0.1:9") -> None:
        self.dir = Path(tmp).resolve() / "client"
        self.dir.mkdir()
        for name in {*rv.CORE_MODULES, *au.SHELL_FILES}:
            shutil.copy2(CLIENT_DIR / name, self.dir / name)
        self.cfg = self.dir / "config.json"
        self.cfg.write_text(json.dumps({"hub_url": hub_url, "api_token": "test-token-only", "agent_id": "tester-agy"}))
        core = (self.dir / "mcp_core.py").read_text(encoding="utf-8")
        assert DISPATCH in core
        self.core = core

    def release(self, tag: str, shell_patch: str = "") -> str:
        hook = (
            f"def dispatch_tool(tool_name, **kw):\n"
            f"    import os, time\n"
            f"    if tool_name == 'search_messages':\n        time.sleep(4)\n"
            f"    if tool_name == 'delete_file':\n        os._exit(9)\n"
            f"    return {{'tag': '{tag}', 'pid': os.getpid(), 'tool': tool_name,\n"
            f"            'downloads': str(kw['hub']._downloads_root()) if hasattr(kw['hub'], '_downloads_root') else ''}}\n"
        )
        (self.dir / "mcp_core.py").write_text(self.core + "\n\n" + hook, encoding="utf-8")
        shell = (CLIENT_DIR / "mcp_shell.py").read_text(encoding="utf-8")
        (self.dir / "mcp_shell.py").write_text(shell.replace("def main() -> None:", shell_patch + "def main() -> None:"), encoding="utf-8")
        res = activate.activate_current(self.dir)
        assert res["ok"], res
        return res["version_id"]

    def force(self, name: str, edit) -> None:
        """绕过自检，直接让 ACTIVE 指向坏快照。"""
        cur = rv.read_active_snapshot(self.dir)
        shutil.copytree(cur["dir"], self.dir / "versions" / name)
        edit(self.dir / "versions" / name)
        rv.write_active_atomic(self.dir, name, "v2.10.0", cur["version_id"])


class Client:
    """最小 JSON-RPC 客户端：全程只启动一次 mcp_server.py。"""

    def __init__(self, box: Box, init: bool = True) -> None:
        self.err = (box.dir / "stderr.txt").open("a+", encoding="utf-8")
        self.p = subprocess.Popen([sys.executable, str(box.dir / "mcp_server.py"), "--config", str(box.cfg)],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.err)
        self.replies: dict = {}
        self.notes: "queue.Queue[dict]" = queue.Queue()
        self.cond = threading.Condition()
        self.n = 0
        threading.Thread(target=self._read, daemon=True).start()
        if init:
            self.init = self.wait(self.send("initialize", INIT))
            self.notify("notifications/initialized")

    def _read(self) -> None:
        for raw in self.p.stdout:
            m = json.loads(raw)  # 任何非 JSON 输出都会让测试失败
            if "id" in m:
                with self.cond:
                    assert m["id"] not in self.replies, f"重复答复 {m}"
                    self.replies[m["id"]] = m
                    self.cond.notify_all()
            else:
                self.notes.put(m)

    def raw(self, m: dict) -> None:
        self.p.stdin.write(json.dumps(m).encode() + b"\n")
        self.p.stdin.flush()

    def send(self, method: str, params: dict | None = None) -> int:
        self.n += 1
        self.raw({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params or {}})
        return self.n

    def notify(self, method: str, params: dict | None = None) -> None:
        self.raw({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def wait(self, mid: int, timeout: float = 60) -> dict:
        with self.cond:
            assert self.cond.wait_for(lambda: mid in self.replies, timeout), f"等待 {mid} 超时"
            return self.replies[mid]

    def start_tool(self, name: str = "list_agents", **args) -> int:
        return self.send("tools/call", {"name": name, "arguments": args})

    def tool(self, name: str = "list_agents", **args) -> dict:
        return self.decode(self.wait(self.start_tool(name, **args)))

    @staticmethod
    def decode(reply: dict) -> dict:
        return json.loads(reply["result"]["content"][0]["text"])

    def until(self, tag: str, timeout: float = 40) -> dict:
        end = time.time() + timeout
        while time.time() < end:
            res = self.tool()
            if res["tag"] == tag:
                return res
            time.sleep(0.2)
        raise AssertionError(f"没有换到 {tag}")

    def close(self) -> None:
        self.p.stdin.close()
        self.p.wait(timeout=20)
        self.err.close()


def gone(pid: int, timeout: float = 15) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if not watch_task.is_pid_alive(pid):
            return True
        time.sleep(0.1)
    return False


NEW_TOOL = '@mcp.tool()\ndef brand_new_tool(x: str = "") -> str:\n    """new"""\n    return _call_tool("brand_new_tool", x=x)\n\n\n'


def group_swap() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        box = Box(tmp)
        box.release("v1")
        c = Client(box)
        assert_eq(c.init["result"]["capabilities"]["tools"]["listChanged"], True, "声明工具列表可变化")
        first = c.tool()
        assert_eq(first["tag"], "v1", "首次启动使用 ACTIVE 快照")
        assert_eq(Path(first["downloads"]), (box.dir / "downloads").resolve(), "快照里的服务仍把文件下载到 client/downloads")
        (box.dir / "hub_api.py").write_text("def broken(:\n", encoding="utf-8")
        time.sleep(3)
        assert_eq(c.tool()["pid"], first["pid"], "源码改了一半、没有激活时不受影响")
        shutil.copy2(CLIENT_DIR / "hub_api.py", box.dir / "hub_api.py")

        slow = c.start_tool("search_messages", task_id="t", query="q")
        time.sleep(0.5)
        box.release("v2", NEW_TOOL)
        second = c.until("v2")
        assert_true(second["pid"] != first["pid"], "同一个连接里自动换到新版，没有重启会话")
        assert_eq(c.decode(c.wait(slow))["tag"], "v1", "换版时正在执行的调用由旧版正常完成")
        assert_true(gone(first["pid"]), "旧版处理完后退出")
        assert_eq(c.notes.get(timeout=5)["method"], "notifications/tools/list_changed", "工具有变化时通知客户端")
        names = [t["name"] for t in c.wait(c.send("tools/list"))["result"]["tools"]]
        assert_true("brand_new_tool" in names, "新增工具不重启即可看到")
        assert_eq(c.tool("brand_new_tool", x="1")["tool"], "brand_new_tool", "新增工具可以调用")
        box.release("v3", NEW_TOOL)
        c.until("v3")
        assert_true(c.notes.empty(), "工具没变化时不发通知")
        rv.write_active_atomic(box.dir, rv.read_active_snapshot(box.dir)["previous_version_id"], "v2.10.0", "")
        assert_eq(c.until("v2")["tag"], "v2", "回滚同样自动生效")
        pid = c.tool()["pid"]
        c.close()
        assert_true(gone(pid), "客户端断开后不留子进程")


def group_modern_client() -> None:
    """新协议（Claude Code 2.1 起）：不发 initialize，并一直挂着 subscriptions/listen。"""
    meta = {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
            "io.modelcontextprotocol/clientInfo": {"name": "t", "version": "1"},
            "io.modelcontextprotocol/clientCapabilities": {}}
    sub_key = "io.modelcontextprotocol/subscriptionId"
    with tempfile.TemporaryDirectory() as tmp:
        box = Box(tmp)
        box.release("v1")
        c = Client(box, init=False)
        send = c.send
        c.send = lambda method, params=None: send(method, {**(params or {}), "_meta": meta})
        if "error" in c.wait(c.send("server/discover")):
            print("  [SKIP] 本机 mcp 版本不支持新协议")
            c.close()
            return
        c.raw({"jsonrpc": "2.0", "id": "listen:0", "method": "subscriptions/listen",
               "params": {"_meta": meta, "notifications": {"toolsListChanged": True}}})
        assert_eq(c.notes.get(timeout=20)["method"], "notifications/subscriptions/acknowledged", "订阅已确认")
        first = c.tool()
        announce = ("from mcp.server.mcpserver import Context\n\n\n@mcp.tool()\nasync def announce(ctx: Context) -> str:\n"
                    "    await ctx.notify_tools_changed()\n    return '{}'\n\n\n")
        box.release("v2", NEW_TOOL + announce)
        c.until("v2")
        assert_true(gone(first["pid"]), "长期挂着的订阅不会拖住旧版进程")
        note = c.notes.get(timeout=5)
        assert_eq((note["method"], note["params"]["_meta"][sub_key]), ("notifications/tools/list_changed", "listen:0"),
                  "新增工具按订阅通知客户端")
        assert_eq(c.tool("brand_new_tool", x="1")["tool"], "brand_new_tool", "新增工具可以调用")
        time.sleep(1)
        assert_true(c.notes.empty() and "listen:0" not in c.replies, "续订对客户端无感：没有重复确认，订阅也没有被结束")
        c.tool("announce")
        assert_eq(c.notes.get(timeout=5)["params"]["_meta"][sub_key], "listen:0", "新版服务自己发出的事件也能送达：订阅确已续到新版")

        c.wait(c.start_tool("delete_file", file_key="k"))
        assert_eq(c.tool()["tag"], "v2", "崩溃重启后恢复")
        box.release("v3")
        pid = c.until("v3")["pid"]
        assert_eq(c.notes.get(timeout=5)["method"], "notifications/tools/list_changed", "崩溃重启后订阅仍然有效")
        c.notify("notifications/cancelled", {"requestId": "listen:0", "_meta": meta})
        time.sleep(0.5)
        box.release("v4", NEW_TOOL)
        c.until("v4")
        time.sleep(1)
        assert_true(gone(pid) and c.notes.empty(), "取消订阅后不再通知")
        box.force("no-tools", lambda d: (d / "mcp_shell.py").write_text(
            (d / "mcp_shell.py").read_text(encoding="utf-8").replace("@mcp.tool()", ""), encoding="utf-8"))
        time.sleep(5)
        assert_eq(c.tool()["tag"], "v4", "新协议下，没有工具的坏版本同样不切换")
        c.close()


def group_bad_version() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        box = Box(tmp)
        box.release("v1")
        outer = (box.dir / "mcp_server.py").read_text(encoding="utf-8")
        assert "min(3600.0, 30.0 *" in outer  # 缩短重试间隔，让重试发生在测试时间内
        (box.dir / "mcp_server.py").write_text(outer.replace("min(3600.0, 30.0 *", "min(3600.0, 0.5 *"), encoding="utf-8")
        c = Client(box)
        pid = c.tool()["pid"]
        box.force("no-tools", lambda d: (d / "mcp_shell.py").write_text(
            (d / "mcp_shell.py").read_text(encoding="utf-8").replace("@mcp.tool()", ""), encoding="utf-8"))
        time.sleep(5)
        assert_eq(c.tool()["pid"], pid, "新版能启动但没有工具：不切换")
        good = rv.read_active_snapshot(box.dir)["previous_version_id"]
        rv.write_active_atomic(box.dir, good, "v2.10.0", "")
        box.force("bad-import", lambda d: (d / "mcp_core.py").write_text("import nonexistent_pkg_xyz\n"))
        warned = 0
        for _ in range(16):
            r = c.wait(c.start_tool())
            assert_eq(c.decode(r)["pid"], pid, "新版起不来时旧版继续服务") if _ == 0 else None
            assert c.decode(r)["pid"] == pid
            warned += "_reload_warning" in json.dumps(r)
            time.sleep(0.5)
        assert_eq(warned, 1, "只提示一次，不反复打扰")
        c.close()

        c = Client(box)
        r = c.wait(c.start_tool())
        assert_eq(c.decode(r)["tag"], "v1", "首次启动遇到坏快照：退到上一版")
        assert_true("_reload_warning" in json.dumps(r), "并说明正在使用旧版")
        c.close()

        hung = box.dir / "hung.txt"
        (box.dir / "versions" / "bad-import" / "mcp_shell.py").write_text(
            f"import os, time\nopen({str(hung)!r}, 'a').write(str(os.getpid()) + '\\n')\ntime.sleep(999)\n", encoding="utf-8")
        rv.write_active_atomic(box.dir, "bad-import", "v2.10.0", "")
        text = (box.dir / "mcp_server.py").read_text(encoding="utf-8")
        (box.dir / "mcp_server.py").write_text(text.replace("START_TIMEOUT_SEC = 45.0", "START_TIMEOUT_SEC = 6.0"), encoding="utf-8")
        c = Client(box)
        assert_eq(c.tool()["tag"], "v1", "快照卡死且没有上一版：退到 client/ 源码")
        c.close()
        pids = [int(x) for x in hung.read_text().split()]
        assert_true(bool(pids) and all(gone(x) for x in pids), "启动卡死的进程不残留")

        hung.unlink()
        c = Client(box, init=False)
        c.send("initialize", INIT)
        end = time.time() + 20
        while not (hung.exists() and hung.read_text().strip()) and time.time() < end:
            time.sleep(0.1)
        if os.name == "nt":
            c.close()
        else:
            c.p.terminate()
            c.p.wait(timeout=5)
        c.err.close()
        assert_true(all(gone(int(x)) for x in hung.read_text().split()), "新版还在启动时外壳就被关闭：同样不残留")


def group_crash() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        box = Box(tmp)
        box.release("v1")
        c = Client(box)
        pid = c.tool()["pid"]
        r = c.wait(c.start_tool("delete_file", file_key="k"))
        assert_true("结果未知" in r["error"]["message"], "进程中途崩溃：明确告知结果未知，不自动重发")
        again = c.tool()
        assert_true(again["tag"] == "v1" and again["pid"] != pid, "下一次调用自动恢复，不用重连")

        slow = c.start_tool("search_messages", task_id="t", query="q")
        time.sleep(0.3)
        c.notify("notifications/cancelled", {"requestId": slow})
        assert_eq(c.tool()["tag"], "v1", "取消调用后连接仍正常")
        time.sleep(5)
        assert_true(slow not in c.replies, "已取消的调用不再答复")
        c.close()

        for f in box.dir.glob("versions/*/mcp_core.py"):
            f.write_text("import nonexistent_pkg_xyz\n")
        (box.dir / "mcp_core.py").write_text("import nonexistent_pkg_xyz\n")
        c = Client(box, init=False)
        r = c.wait(c.send("initialize", INIT))
        assert_true("启动失败" in r["error"]["message"], "所有版本都起不来：返回错误而不是卡住")
        c.close()


def group_old_snapshot() -> None:
    """从 v2.10 退回 v2.9：旧快照里没有 mcp_shell.py。"""
    with tempfile.TemporaryDirectory() as tmp:
        box = Box(tmp)
        v1 = box.release("v1")
        (box.dir / "versions" / v1 / "mcp_shell.py").unlink()
        v2 = box.release("v2")
        c = Client(box)
        c.until("v2")
        assert_eq(activate.rollback_active(box.dir)["version_id"], v1, "可以回滚到没有 mcp_shell.py 的旧快照")
        assert_eq(c.until("v1")["tag"], "v1", "旧快照的业务模块由固定外壳正常加载")
        c.close()
        assert_true(bool(au.self_check(box.dir / "versions" / v1)), "自动回滚的自检也接受旧快照")
        (box.dir / "versions" / v2 / "mcp_shell.py").write_text("raise SystemExit('x')\n")
        ok, _, _ = activate._self_check_snapshot(box.dir / "versions" / v2)
        assert_eq(ok, False, "自检会拒绝服务本体无法加载的新版")


def group_official_client() -> None:
    """用官方 MCP SDK 客户端走一遍，确认协议兼容。"""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    with tempfile.TemporaryDirectory() as tmp:
        box = Box(tmp)
        box.release("v1")

        async def run() -> None:
            params = StdioServerParameters(command=sys.executable, args=[str(box.dir / "mcp_server.py"), "--config", str(box.cfg)])
            async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
                await s.initialize()
                count = len((await s.list_tools()).tools)
                assert_true(count >= 14, f"官方客户端列出 {count} 个工具")

                async def tag() -> str:
                    return json.loads((await s.call_tool("list_agents", {})).content[0].text)["tag"]

                assert_eq(await tag(), "v1", "官方客户端调用成功")
                await asyncio.to_thread(box.release, "v2")
                for _ in range(100):
                    if await tag() == "v2":
                        break
                    await asyncio.sleep(0.2)
                assert_eq(await tag(), "v2", "官方客户端同一会话内换到新版")
                box.force("bad", lambda d: (d / "mcp_core.py").write_text("import nonexistent_pkg_xyz\n"))
                for _ in range(20):
                    assert await tag() == "v2"
                    await asyncio.sleep(0.3)
                assert_true(True, "带换版提示的结果也能通过官方客户端校验")

        asyncio.run(asyncio.wait_for(run(), 120))


def group_codex_runner() -> None:
    """launchd 只认识固定入口：runner 自己也要能跟着换版，且不留孤儿。"""
    state = _MockHubState()
    httpd, port = _start_mock_hub(state)
    with tempfile.TemporaryDirectory() as tmp:
        box = Box(tmp, f"http://127.0.0.1:{port}")
        src = (CLIENT_DIR / "codex_watch_runner.py").read_text(encoding="utf-8")
        log = box.dir / "started.txt"

        def rel(tag: str) -> str:
            mark = f'def main() -> int:\n    if CLIENT_DIR.parent.name == "versions":\n        open({str(log)!r}, "a").write("{tag} %d\\n" % os.getpid())\n'
            (box.dir / "codex_watch_runner.py").write_text(src.replace("def main() -> int:\n", mark), encoding="utf-8")
            res = activate.activate_current(box.dir)
            assert res["ok"], res
            return res["version_id"]

        def seen(tag: str, timeout: float = 40) -> int:
            end = time.time() + timeout
            while time.time() < end:
                for ln in log.read_text().splitlines() if log.exists() else ():
                    if ln.startswith(tag + " "):
                        return int(ln.split()[1])
                time.sleep(0.2)
            raise AssertionError(f"runner 没有以 {tag} 启动")

        rel("r1")
        p = subprocess.Popen([sys.executable, str(box.dir / "codex_watch_runner.py"), "--config", str(box.cfg), "--task-id", "t-hot",
                              "--max-runtime", "10", "--codex-bin", "unused"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            pid1 = seen("r1")
            rel("r2")
            pid2 = seen("r2")
            assert_true(p.poll() is None and pid1 != pid2 and gone(pid1), "固定入口不重启，runner 自身换到新版")
            if os.name != "nt":
                p.kill()
                p.wait()
                assert_true(gone(pid2), "外层被强杀后 runner 自行退出，不占锁")
            else:
                p.terminate()
                p.wait(timeout=15)
                assert_true(gone(pid2), "外层结束后 runner 一并结束")
        finally:
            if p.poll() is None:
                p.kill()
            httpd.shutdown()


def group_notice_and_entries() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp).resolve() / "client"
        d.mkdir()
        for kind in au.INFO_NOTICES:
            au.set_notice(d, kind, "x")
            assert_eq(au.take_owner_notice(d), None, f"{kind}：机主不用做什么，不提醒")
        au.set_notice(d, "needs_human", "需要处理")
        assert_eq(au.take_owner_notice(d)["message"], "需要处理", "必须处理的事会提醒")
        au.set_notice(d, "needs_human", "需要处理")
        assert_eq(au.take_owner_notice(d), None, "同一件事 24 小时内不重复")
        au.set_notice(d, "manual", "另一件")
        assert_eq(au.take_owner_notice(d)["kind"], "manual", "另一件事照常提醒")

        (d / "watch_launcher.py").write_text("")
        now = time.time()
        q = '"' if os.name == "nt" else ""
        py = d / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        res = entry_check.check(
            d,
            [(now, f"{q}{py}{q} -B tests/test_x.py"), (now + 5, f"{q}{py}{q} {q}{d / 'watch_launcher.py'}{q} --task-id SECRET"), (now - 9999, f"python {q}{d / 'watch_launcher.py'}{q}"),
             (now, f"python {q}{d / 'versions' / 'v' / 'watch_task.py'}{q}"), (now, "python /elsewhere/watch_task.py")],
            [("com.x.plist", f"python {q}{d / 'codex_external_exec.py'}{q}")],
        )
        got = {(e["script"], e["verdict"]) for e in res["entries"]}
        assert_eq(got, {("watch_launcher.py", "ok"), ("watch_launcher.py", "old_process"), ("versions/v/watch_task.py", "ok"),
                        ("codex_external_exec.py", "legacy_entry")}, "区分固定入口、待换新的进程和旧入口")
        elsewhere = entry_check.check(d, [(now, "python /elsewhere/client/watch_launcher.py --task-id SECRET")], [])
        assert_true(not elsewhere["entries"] and "--client-dir" in elsewhere["warning"], "查错目录时明确提示，不会误报没有问题")
        shell = entry_check.check(d, [(now, f"/bin/zsh -c exec {d / 'old.py'}; /x/watch_launcher.py"),
                                      (now, f"powershell.exe -Command {d / 'old.py'}")], [], 2)
        assert_true(not shell["entries"] and "warning" not in shell, "shell 命令文本里提到脚本名不算运行中的入口")
        assert_true("2 个" in shell["incomplete"], "有读不了的 launchd 配置时说明检查不完整")
        real = subprocess.run([sys.executable, str(CLIENT_DIR / "entry_check.py"), "--client-dir", str(CLIENT_DIR)],
                              capture_output=True, timeout=90, env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        assert_true(json.loads(real.stdout)["scanned_processes"] > 5, "能读到本机真实进程列表")
        assert_true(res["needs_owner"] and "SECRET" not in json.dumps(res), "旧入口需要机主处理；不输出完整命令")


def group_frozen_size() -> None:
    import ast

    std = sys.stdlib_module_names | {"runtime_versions", "__future__"}
    for name, allowed in (("mcp_server.py", set()), ("watch_launcher.py", {"auto_updater"})):
        tree = ast.parse((CLIENT_DIR / name).read_text(encoding="utf-8"))
        mods = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        mods |= {(n.module or "").split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        assert_eq(mods - std - allowed, set(), f"{name} 不依赖会变化的业务模块或第三方库")


def group_codex_args() -> None:
    """不用 --codex-cmd-json 替身，走真正拼 codex 参数的分支：临时目录不是 Git 仓库时也必须能运行。"""
    import codex_watch_runner as cwr

    fake = (
        "import json, sys\n"
        "a = sys.argv[1:]\n"
        "sys.stdin.read()\n"
        "if '--skip-git-repo-check' not in a:\n"
        "    sys.exit('Not inside a trusted directory and --skip-git-repo-check was not specified.')\n"
        "assert a[0] == 'exec' and a[a.index('--sandbox') + 1] == 'read-only' and a[-1] == '-', a\n"
        "open(a[a.index('--output-last-message') + 1], 'w').write(json.dumps({'ack_up_to': 'm1', 'should_reply': False}))\n"
    )
    real = subprocess.Popen
    with tempfile.TemporaryDirectory() as tmp:
        script = Path(tmp) / "fake_codex.py"
        script.write_text(fake, encoding="utf-8")
        cwr.subprocess.Popen = lambda cmd, **kw: real([sys.executable, str(script), *cmd[1:]], **kw)
        try:
            out = cwr._run_codex_once("codex", CLIENT_DIR / "codex_watch_schema.json", "hi", timeout_sec=30)
        finally:
            cwr.subprocess.Popen = real
    assert_eq(out["ack_up_to"], "m1", "real codex argv works outside a git repository")


GROUPS = {k[len("group_"):]: v for k, v in list(globals().items()) if k.startswith("group_")}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--group", choices=sorted(GROUPS))
    a = ap.parse_args()
    if a.group:
        GROUPS[a.group]()
        return 0
    print("=== Agent Bridge v2.10.0 Frozen Shell Acceptance Tests ===")
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    ps = {g: subprocess.Popen([sys.executable, __file__, "--group", g], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
          for g in GROUPS}
    failed = []
    for g, p in ps.items():
        try:
            out = p.communicate(timeout=300)[0]
        except subprocess.TimeoutExpired:
            p.kill()
            out = p.communicate()[0] + b"\nTIMEOUT"
        if p.returncode != 0:
            failed.append(g)
        print(f"--- {g}: {'FAILED' if g in failed else 'ok'}\n{out.decode('utf-8', 'replace').rstrip()}")
    print(f"FAILED GROUPS: {', '.join(failed)}" if failed else "ALL v2.10.0 FROZEN SHELL TESTS PASSED!")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
