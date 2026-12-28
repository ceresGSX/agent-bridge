"""
看板测试：只读和令牌边界、文件预览、监听进程判断、失败时如实显示、本机待办、任务状态判断、页面内容安全。

大部分用 dashboard_demo.py 的假 Hub；另用 tests/real_hub.py 跑真实 Hub 源码核对字段（没有 Node.js 时跳过）。
"""

from __future__ import annotations

import contextlib
import http.client
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Iterator

import httpx

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent
for p in (TESTS_DIR, REPO_ROOT / "dashboard"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import dashboard_demo as demo  # noqa: E402
import real_hub  # noqa: E402
import server as dash  # noqa: E402

SECRET = "SUPER_SECRET_TOKEN_DO_NOT_LEAK"


def assert_eq(actual: Any, expected: Any, label: str) -> None:
    if actual != expected:
        raise AssertionError(f"[{label}] expected {expected!r}, got {actual!r}")
    print(f"  [PASS] {label}")


def assert_true(cond: Any, label: str) -> None:
    assert_eq(bool(cond), True, label)


def write_config(client: Path, name: str, **data: Any) -> None:
    client.mkdir(parents=True, exist_ok=True)
    (client / name).write_text(json.dumps(data), encoding="utf-8")


@contextlib.contextmanager
def serve(proxy: dash.BridgeReadOnlyProxy) -> Iterator[httpx.Client]:
    srv = dash.DashboardServer(("127.0.0.1", 0), proxy=proxy)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{srv.server_address[1]}", timeout=20, trust_env=False) as c:
            yield c
    finally:
        srv.shutdown()
        srv.server_close()
        proxy.close()


@contextlib.contextmanager
def demo_board(scenario: str = "normal") -> Iterator[tuple[httpx.Client, demo.FakeHub, Path]]:
    with tempfile.TemporaryDirectory() as tmp:
        hub = demo.FakeHub(scenario)
        client = demo.make_client_dir(Path(tmp), hub.url)
        try:
            with serve(dash.BridgeReadOnlyProxy(client_dir=client, options={})) as c:
                yield c, hub, client
        finally:
            hub.shutdown()
            hub.server_close()


def mock_proxy(client: Path, handler: Any, **options: Any) -> dash.BridgeReadOnlyProxy:
    return dash.BridgeReadOnlyProxy(client_dir=client, options=options, http_client=httpx.Client(transport=httpx.MockTransport(handler)))


def snapshot(root: Path) -> dict[str, tuple[bytes, int]]:
    return {str(p.relative_to(root)): (p.read_bytes(), p.stat().st_mtime_ns) for p in sorted(root.rglob("*")) if p.is_file()}


# ---------------------------------------------------------------------------
def test_local_http_guard() -> None:
    print("--- 本机访问边界 ---")
    for host in ("0.0.0.0", "::", "192.168.1.5", "example.com", ""):
        try:
            dash.DashboardServer((host, 0), proxy=None)  # type: ignore[arg-type]
            raise AssertionError(f"不应该能监听 {host!r}")
        except ValueError:
            pass
    r = subprocess.run([sys.executable, str(REPO_ROOT / "dashboard" / "server.py"), "--host", "0.0.0.0"], capture_output=True, check=False)
    assert_eq(r.returncode, 2, "--host 传非回环地址时拒绝启动")

    with demo_board() as (c, hub, _):
        port = c.base_url.port
        for host, want in ((f"127.0.0.1:{port}", 200), (f"localhost:{port}", 200), (f"evil.example:{port}", 403), ("127.0.0.1", 403), (f"127.0.0.1:{port}.evil.example", 403)):
            assert_eq(c.get("/", headers={"Host": host}).status_code, want, f"Host: {host.replace(str(port), '<端口>')} → {want}")
        with socket.create_connection(("127.0.0.1", port)) as s:
            s.sendall(b"GET /api/overview HTTP/1.0\r\n\r\n")
            assert_true(b" 403 " in s.recv(200), "没有 Host 头也拒绝")
        assert_eq(c.get("/api/overview", headers={"Sec-Fetch-Site": "cross-site"}).status_code, 403, "其他网页发来的数据请求被拒绝")

        hub.requests.clear()
        for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "PROPFIND", "WHATEVER"):
            assert_eq(c.request(method, "/api/overview").status_code, 405, f"{method} 返回 405")
        assert_eq(hub.requests, [], "被拒绝的方法不会引发对 Hub 的请求")
        head = c.head("/")
        assert_eq((head.status_code, head.content), (200, b""), "HEAD 只返回头")

        page = c.get("/")
        csp = page.headers["Content-Security-Policy"]
        assert_true("default-src 'none'" in csp and "unsafe" not in csp and "http" not in csp, "CSP 严格，不放行外网")
        assert_eq(page.headers["X-Content-Type-Options"], "nosniff", "带 nosniff")
        for path in ("/server.py", "/dashboard.config.json", "/../client/config.json", "/%2e%2e/README.md", "/start_dashboard.ps1"):
            assert_eq(c.get(path).status_code, 404, f"白名单以外的文件取不到：{path}")


def test_token_boundary() -> None:
    print("--- 令牌边界 ---")
    with tempfile.TemporaryDirectory() as tmp:
        client = Path(tmp) / "client"
        write_config(client, "config.a.json", agent_id="a", hub_url="https://one.test", api_token=SECRET + "_A")
        write_config(client, "config.b.json", agent_id="b", hub_url="https://two.test", api_token=SECRET + "_B")
        write_config(client, "config.same.json", agent_id="a", hub_url="https://two.test", api_token=SECRET + "_C")
        write_config(client, "config.example.json", agent_id="example", hub_url="https://x.test", api_token="REPLACE_ME")
        write_config(client, "config.nohub.json", agent_id="lost", api_token=SECRET + "_D")
        write_config(client, "config.badtoken.json", agent_id="odd", hub_url="https://one.test", api_token=SECRET + "\n换行")
        write_config(client, "config.skip.json", agent_id="skipped", hub_url="https://one.test", api_token=SECRET + "_E")
        (client / "config.broken.json").write_text('{"api_token": "' + SECRET, encoding="utf-8")
        sent: list[tuple[str, str, str]] = []

        def handler(req: httpx.Request) -> httpx.Response:
            sent.append((req.url.host, req.headers.get("Authorization", ""), req.method))
            if req.url.path == "/api/tasks":
                return httpx.Response(200, json={"tasks": [{"id": "same-id", "title": req.url.host, "from_agent": "x", "to_agent": "y", "status": "pending",
                                                            "participants": ["x", "y"], "updated_at": demo.ago(60)}]})
            if req.url.path == "/api/agents":
                return httpx.Response(302, headers={"Location": "https://evil.test/steal"})
            return httpx.Response(500, json={"error": f"debug: {req.headers['Authorization']}"})

        with serve(mock_proxy(client, handler, skip_config_files=["config.skip.json"])) as c:
            text = c.get("/api/overview").text
            ov = json.loads(text)
            texts = [text] + [c.get(p).text for p in ("/api/files", "/api/tasks/same-id?via=a", "/api/files/download?via=a&key=k", "/", "/app.js")]
        assert_true(not any(SECRET in t for t in texts), "Hub 在错误里回显令牌，浏览器也看不到")
        pairs = {(host, auth.rsplit("_", 1)[-1]) for host, auth, _ in sent}
        assert_eq(pairs, {("one.test", "A"), ("two.test", "B"), ("two.test", "C")}, "每个令牌只发给自己的 hub_url，跳转没有被跟随")
        assert_eq({m for *_, m in sent}, {"GET"}, "对 Hub 只发 GET")
        assert_eq(sorted((t["hub"], t["title"]) for t in ov["tasks"]), [("one.test", "one.test"), ("two.test", "two.test")], "不同 Hub 上编号相同的任务不混在一起")
        assert_eq(sorted(p["pid"] for p in ov["profiles"]), ["a", "a（config.same.json）", "b"], "同名但不同 Hub 的配置都保留；跳过示例和 skip_config_files")
        assert_eq(sorted(p["agent"] for p in ov["problems"] if p["kind"] == "config"), ["config.badtoken.json", "config.broken.json", "config.nohub.json"], "不能用的配置说明原因，不借用别人的 hub_url")

    with tempfile.TemporaryDirectory() as tmp:
        client = Path(tmp) / "client"
        write_config(client, "config.json", agent_id="a", hub_url="https://one.test", api_token=SECRET)

        def leaky(req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"task": {"id": "t", "title": "x"}, "messages": [{"id": "m", "sender": "b", "content": f"token={SECRET}"}], "member_states": []})

        with serve(mock_proxy(client, leaky)) as c:
            assert_true(SECRET not in c.get("/api/tasks/t?via=a").text, "令牌混进消息正文时也会被隐藏")


def test_read_only_and_details() -> None:
    print("--- 只读、对话、搜索、下载 ---")
    with demo_board() as (c, hub, client):
        before = snapshot(client)
        ov = c.get("/api/overview").json()
        first = c.get("/api/tasks/task-paging", params={"via": "atlas-cc"}).json()
        assert_eq((len(first["messages"]), first["has_more"]), (30, True), "先给最近 30 条")
        older = c.get("/api/tasks/task-paging", params={"via": "atlas-cc", "before_id": first["messages"][0]["id"]}).json()
        assert_true(older["messages"][-1]["id"] == "h048" and "task" not in older, "能接着往前翻")
        hub.say("task-paging", "nova-cc", "@atlas-cc 改好了")
        new = c.get("/api/tasks/task-paging", params={"via": "atlas-cc", "after_id": "p4"}).json()
        assert_eq([(m["content"], m["asks"]) for m in new["messages"]], [("@atlas-cc 改好了", ["atlas-cc"])], "只取新消息；没写 waiting_on 时按 @ 判断")
        assert_eq([(w["by"], w["agent"]) for w in new["task"]["waits"]], [("nova-cc", "atlas-cc")], "新消息到了，谁在等谁马上更新")
        found = c.get("/api/tasks/task-paging/search", params={"via": "atlas-cc", "q": "导出"}).json()
        assert_true(len(found["matches"]) >= 2, "能搜索")
        assert_eq(c.get("/api/tasks/task-paging/search", params={"via": "atlas-cc", "q": " "}).status_code, 400, "空搜索返回 400")

        files = c.get("/api/files").json()["files"]
        assert_eq(len(files), 7, "列出 Hub 文件")
        f = next(x for x in files if x["name"] == "登录方案 v2.pdf")
        r = c.get("/api/files/download", params={"via": f["via"], "key": f["key"]})
        assert_eq((r.status_code, r.content), (200, demo.demo_pdf()), "附件能下载")
        assert_true(r.headers["Content-Disposition"].startswith("attachment;") and "%E7%99%BB%E5%BD%95" in r.headers["Content-Disposition"], "一律作为附件下载，保留中文名")
        assert_eq((r.headers["Content-Type"], r.headers["X-Content-Type-Options"]), ("application/octet-stream", "nosniff"), "不用 Hub 给的类型（text/html），浏览器不会直接打开")
        assert_eq(c.get("/api/files/download", params={"via": f["via"], "key": "tasks/x/gone.txt"}).status_code, 404, "文件不在了返回 404")
        for key in ("../secret", "/etc/passwd", "tasks/../../x", ""):
            assert_eq(c.get("/api/files/download", params={"via": f["via"], "key": key}).status_code, 400, f"拒绝不安全的文件地址 {key!r}")
        assert_eq(c.get("/api/tasks/task-paging", params={"via": "nobody"}).status_code, 404, "未知节点返回 404")

        local = c.get("/api/local-downloads").json()
        assert_eq(sorted((x["name"], x["task_id"]) for x in local["files"]), [("支付页修复说明.md", "task-done"), ("登录方案 v2.pdf", "task-login"), ("随手记.txt", "")], "本机文件按任务归类")

        assert_eq({m for m, *_ in hub.requests}, {"GET"}, "对 Hub 只发 GET")
        assert_true(not any(k.lower().startswith("x-watch") or k.lower() == "x-client-version" for *_, h in hub.requests for k in h), "不带会改变监听状态的请求头")
        assert_eq(snapshot(client), before, "本机文件（含 .watch_state）一个字节都没变，也没有新增锁文件")
        assert_eq([g["task_id"] for g in ov["attention"]], ["task-login", "task-copy", "task-report", "task-mail"], "需要机主处理的任务：草稿、监听进程不在了、监听断了、监听过期")
        assert_eq([(r["watch"], r["process"], r["message_id"]) for g in ov["attention"][1:3] for r in g["reasons"]], [("died", "dead", ""), ("stale", "dead", "r1")], "Hub 还显示在监听，但本机进程没了也提醒；带上可以跳过去的消息")
        assert_eq(ov["attention"][0]["reasons"][0]["drafts"][0]["to"], ["atlas-cc"], "带上待确认的草稿")
        assert_eq({t["id"]: t["phase"] for t in ov["tasks"]}, {
            "task-login": "human", "task-report": "stuck", "task-paging": "working", "task-photo": "working", "task-mail": "stuck",
            "task-copy": "quiet", "task-old": "idle", "task-done": "done"}, "任务状态判断")
    assert_eq(dash.safe_filename("a/..\\b\r\n\u202egpj.exe\"?.txt"), "bgpj.exe__.txt", "文件名去掉路径、换行、反向显示字符")


def test_waiting_human_without_local_record() -> None:
    print("--- 节点说在等机主决定，但本机没有待办记录 ---")
    with demo_board() as (c, _, client):
        for path in client.rglob("*.pending_*.json"):
            path.unlink()
        r = c.get("/api/overview")
        reasons = [(g["task_id"], x["agent"], x["message_id"]) for g in r.json()["attention"] for x in g["reasons"] if x["kind"] == "human"]
        assert_eq(reasons, [("task-login", "juno-codex", "l4")], "照样提醒机主，并指向这个节点自己的那条消息")
        for path in client.glob("config*.json"):
            if json.loads(path.read_text(encoding="utf-8")).get("agent_id") != "juno-codex":
                path.unlink()
        with serve(dash.BridgeReadOnlyProxy(client_dir=client, options={})) as alone:
            assert_eq(alone.get("/api/overview").status_code, 200, "本机只有这一个节点时，首页也照常显示")


def test_preview() -> None:
    print("--- 文件预览 ---")
    png, limit = demo.demo_png(8, 8), dash.PREVIEW_LIMITS["text"]
    with demo_board() as (c, hub, client):
        def see(name: str, body: bytes | None = None) -> httpx.Response:
            if body is not None:
                hub.bodies[f"tasks/t/{name}"] = body
            return c.get("/api/files/preview", params={"via": "atlas-cc", "key": f"tasks/t/{name}"})

        for name, body, want in (("a.png", png, "image/png"), ("a.PDF", demo.demo_pdf(), "application/pdf"), ("说明.md", b"# x", "text/plain; charset=utf-8"),
                                 ("a.json", b"{}", "text/plain; charset=utf-8"), ("a.py", b"<script>1</script>", "text/plain; charset=utf-8")):
            r = see(name, body)
            assert_eq((r.status_code, r.headers["Content-Type"], r.content), (200, want, body), f"{name} 可以预览；类型由看板决定，不用 Hub 给的 text/html")
            csp = r.headers["Content-Security-Policy"]
            assert_true("default-src 'none'" in csp and re.search(r"; sandbox$", csp) and r.headers["X-Content-Type-Options"] == "nosniff"
                        and r.headers["Content-Disposition"].startswith("inline;"), f"{name} 带 nosniff 和不放行任何权限的 CSP sandbox")
        hub.requests.clear()
        for name in ("a.html", "a.HTM", "a.svg", "a.xhtml", "a.xml", "a.png.html", "a.png\x00.html", "a.html ", "a.html.", "png", "a.exe", "a."):
            assert_eq(see(name, png).status_code, 415, f"只能下载：{name!r}")
        assert_eq(hub.requests, [], "不能预览的类型不会去问 Hub")
        for name, body in (("fake.png", b"<html><script>1</script>"), ("svg.png", b"<svg xmlns='http://www.w3.org/2000/svg'/>"), ("jpg.png", b"\xff\xd8\xff\xe0"),
                           ("fake.webp", b"RIFF1234WAVE"), ("fake.pdf", b"<html>%PDF-"), ("empty.gif", b"")):
            assert_eq(see(name, body).status_code, 415, f"内容和扩展名对不上：{name}")
        assert_eq((see("max.txt", b"a" * limit).status_code, see("over.txt", b"a" * (limit + 1)).status_code), (200, 413), "刚好到上限能看，多一个字节就不行")
        assert_true("MB" in see("over.txt").text and see("gone.txt").status_code == 404, "说明超过多少；文件不在了是 404")
        assert_true("SUPER" not in see("x.txt", b"demo-token-atlas-0001").text and "demo-token" not in see("x.txt").text, "文件里混进本机令牌时会隐藏")
        for key in ("", "../a.txt", "tasks/../a.txt", "/etc/a.txt", "tasks//a.txt", "./a.txt"):
            assert_eq(c.get("/api/files/preview", params={"via": "atlas-cc", "key": key}).status_code, 400, f"拒绝不安全的地址 {key!r}")
        assert_eq(c.get("/api/files/preview", params={"via": "nobody", "key": "a.txt"}).status_code, 404, "未知节点返回 404")
        listed = {f["name"]: f["preview"] for f in c.get("/api/files").json()["files"]}
        assert_eq(listed, {"登录方案 v2.pdf": "pdf", "压测原始数据.csv": "text", "耗时对比.png": "image", "分页配置.json": "json", "测试报告.html": "", "完整日志.log": "big", "压缩前后对比.zip": ""}, "列表里说明每个文件能不能预览")

        # 本机文件
        down, outside = client / "downloads", client.parent / "outside"
        (outside / "dir").mkdir(parents=True)
        for path in (outside / "secret.txt", outside / "dir" / "secret.txt", down / ".hidden.txt", down / "task-login" / ".hidden.txt", down / "task-login" / "page.html", down / "task-login" / "deep" / "x.txt"):
            path.parent.mkdir(exist_ok=True)
            path.write_text("SECRET", encoding="utf-8")
        (down / ".git").mkdir()
        (down / ".git" / "x.txt").write_text("SECRET", encoding="utf-8")
        (down / "task-login" / "big.txt").write_bytes(b"a" * (limit + 1))
        odd = "怪 名&id=0%2F..#?.txt" if os.name != "nt" else "怪 名&id=0%2F..#.txt"
        (down / "task-login" / odd).write_text("ok", encoding="utf-8")
        links = []
        with contextlib.suppress(OSError, NotImplementedError):  # Windows 上没有权限时建不了链接
            (down / "link.txt").symlink_to(outside / "secret.txt")
            (down / "linkdir").symlink_to(outside / "dir", target_is_directory=True)
            (down / "loop").symlink_to(down / "loop")
            links = ["0/link.txt", "0/linkdir/secret.txt", "0/loop"]
        local = {f["name"]: f for f in c.get("/api/local-downloads").json()["files"]}
        assert_eq(sorted(local), sorted(["登录方案 v2.pdf", "支付页修复说明.md", "随手记.txt", "page.html", "big.txt", odd]), "不列出隐藏的、链接和更深处的文件")

        def look(fid: str) -> httpx.Response:
            return c.get("/api/local-downloads/preview", params={"id": fid})

        assert_eq((look(local["支付页修复说明.md"]["id"]).text, look(local[odd]["id"]).text), (demo.REVIEW, "ok"), "本机文件能预览，怪文件名也行")
        assert_eq((look(local["page.html"]["id"]).status_code, look(local["big.txt"]["id"]).status_code), (415, 413), "本机的 HTML 和太大的文件同样不能预览")
        secret = str(outside / "secret.txt")
        bad = [secret, "0/" + secret, "../outside/secret.txt", "0/../../outside/secret.txt", "0/task-login/../../../outside/secret.txt", "0\\..\\..\\outside\\secret.txt",
               "0/..\\..\\outside\\secret.txt", "C:\\Windows\\win.ini", "0/C:/Windows/win.ini", "//host/share/a.txt", "0/%2e%2e/%2e%2e/outside/secret.txt", "1/task-login/big.txt",
               "0/.hidden.txt", "0/task-login/.hidden.txt", "0/.git/x.txt", "0/task-login/deep/x.txt", "0/task-login", "0", "", "0/随手记.txt\x00", *links]
        for fid in bad:
            r = look(fid)
            assert_true(r.status_code in (400, 404) and "SECRET" not in r.text, f"绕不出下载目录：{fid.replace(str(client.parent), '<临时目录>')!r}")
        assert_eq(c.post("/api/local-downloads/preview").status_code, 405, "预览地址同样只读")

    with tempfile.TemporaryDirectory() as tmp:
        client = Path(tmp) / "client"
        write_config(client, "config.json", agent_id="a", hub_url="https://one.test", api_token=SECRET)
        read = []

        class Endless(httpx.SyncByteStream):
            def __iter__(self) -> Iterator[bytes]:
                for _ in range(1000):
                    read.append(1)
                    yield b"a" * 65536

        proxy = mock_proxy(client, lambda req: httpx.Response(200, headers={"Content-Encoding": "gzip"} if "gz" in req.url.path else {}, stream=Endless()))
        with serve(proxy) as c:
            assert_eq(c.get("/api/files/preview", params={"via": "a", "key": "endless.txt"}).status_code, 413, "Hub 没说大小、一直发也会停")
            assert_true(len(read) <= limit // 65536 + 2, f"超过上限就不再读（读了 {len(read)} 块）")
            assert_eq(c.get("/api/files/preview", params={"via": "a", "key": "gz.txt"}).status_code, 415, "压缩传来的不解开，避免解压后变得很大")


def test_watch_process() -> None:
    print("--- 本机监听进程 ---")
    gone = subprocess.Popen([sys.executable, "-c", ""], stdin=subprocess.DEVNULL)
    gone.wait()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "a_b"
        root.mkdir()

        def lock(name: str, content: Any, age: float = 0) -> None:
            path = root / name
            path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
            os.utime(path, (time.time() - age,) * 2)

        me = os.getpid()
        lock("live.lock", {"pid": me, "watch_until": demo.ago(-600), "os_lock": True})
        lock("old-version.lock", {"pid": me, "watch_until": demo.ago(-600)})
        lock("runner.codex_runner.lock", {"pid": me, "runner_id": "r", "os_lock": True})
        lock("dead.lock", {"pid": gone.pid, "watch_until": demo.ago(-600)})
        lock("reused.lock", {"pid": me, "watch_until": demo.ago(-600)}, age=30 * 86400)
        lock("expired.lock", {"pid": me, "watch_until": demo.ago(120)})
        lock("grace.lock", {"pid": me, "watch_until": demo.ago(20)})
        lock("both.lock", {"pid": gone.pid})
        lock("both.codex_runner.lock", {"pid": me})
        unclear = {"empty": "", "broken": '{"pid": 1', "list": "[]", "nopid": {"os_lock": True}, "text": {"pid": "12"}, "true": {"pid": True}, "zero": {"pid": 0}, "minus": {"pid": -1}, "huge": {"pid": 10**30}}
        for name, content in unclear.items():
            lock(f"{name}.lock", content)
        lock("skip.pending_human.lock", {"pid": me})
        lock("skip.lock.oslock", "")
        before = snapshot(Path(tmp))
        got = dash.read_processes(Path(tmp), "a/b")
        assert_eq({k: v for k, v in got.items() if k not in unclear}, {
            "live": "alive", "old-version": "alive", "runner": "alive", "dead": "dead", "reused": "dead", "expired": "expired", "grace": "alive", "both": "alive"},
            "在运行、不在了、PID 被别的程序复用、过期、新旧两种锁都分得清；短时锁和 .oslock 不算")
        assert_eq({k: got[k] for k in unclear}, dict.fromkeys(unclear, "unknown"), "空的、损坏的、没有有效 PID 的一律是“无法确认”")
        assert_eq(snapshot(Path(tmp)), before, "锁文件没有被改动或清理")
        assert_eq(dash.read_processes(Path(tmp), "nobody"), {}, "没有状态目录也不出错")
        real = dash.subprocess.run
        dash.subprocess.run = lambda *a, **k: (_ for _ in ()).throw(OSError())  # type: ignore[assignment]
        try:
            if os.name != "nt":
                assert_eq(set(dash.read_processes(Path(tmp), "a/b").values()), {"unknown"}, "查不了进程时全部说“无法确认”，不误报")
        finally:
            dash.subprocess.run = real
    code = (REPO_ROOT / "dashboard" / "server.py").read_text(encoding="utf-8")
    assert_eq(re.findall(r"os\.kill|flock|msvcrt|TerminateProcess|unlink|os\.replace", code), [], "看板代码里没有发信号、加锁、删改文件的调用")

    # 用客户端自己的代码加锁，核对格式
    sys.path.insert(0, str(REPO_ROOT / "client"))
    import task_store

    with tempfile.TemporaryDirectory() as tmp:
        ok, _ = task_store.acquire_task_lock(Path(tmp), "a", "t:1", "default", "w1", demo.ago(-600), 30)
        assert_eq((ok, dash.read_processes(Path(tmp), "a")), (True, {"t_1": "alive"}), "认得客户端真正写的锁")
        task_store.release_task_lock(Path(tmp), "a", "t:1", "default", "w1")
        assert_eq(dash.read_processes(Path(tmp), "a"), {}, "正常结束后不再显示")


def test_colors() -> None:
    print("--- 自定义颜色 ---")

    def light(color: str) -> float:
        parts = [int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        r, g, b = (c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in parts)
        return 0.2126 * r + 0.7152 * g + 0.0722 * b

    with contextlib.redirect_stderr(io.StringIO()):
        for value in (None, [], "red", {"a": "red"}, {"a": "#fff"}, {"a": "#12345g"}, {"a": "#123456;color:red"}, {"a": "#123456\n"}, {"a": 123456}, {"a": None}, {"a": "url(//x)"}):
            assert_eq(dash.read_colors(value), {}, f"忽略不合格的颜色 {value!r}")
        assert_eq(dash.read_colors({"a": "#ffd166", "b": "bad"}), {"a": ["#ffd166", "#000000"]}, "一项写错不影响别的")
    pairs = [dash.read_colors({"a": f"#{r:02x}{g:02x}{b:02x}"})["a"] for r in range(0, 256, 17) for g in range(0, 256, 17) for b in range(0, 256, 17)]
    worst = min((max(light(x), light(y)) + 0.05) / (min(light(x), light(y)) + 0.05) for x, y in pairs)
    assert_true(worst >= 4.5, f"不管选什么底色，字都看得清（最低对比度 {worst:.2f}）")


def test_failures_are_visible() -> None:
    print("--- 失败要说清楚 ---")
    with demo_board("offline") as (c, _, _c):
        ov = c.get("/api/overview").json()
        assert_eq((ov["ok"], ov["tasks"]), (False, []), "全部失败时 ok=false，不冒充“没有任务”")
        assert_eq({p["kind"] for p in ov["problems"]}, {"offline"}, "说明是连不上")
        assert_eq([g["task_id"] for g in ov["attention"]], ["task-login"], "断网时仍显示本机待办")
        r = c.get("/api/files")
        assert_eq((r.status_code, r.json()["kind"]), (502, "offline"), "文件读取失败时报错，不返回空列表")
    with demo_board("empty") as (c, _, _c):
        ov = c.get("/api/overview").json()
        assert_eq((ov["ok"], ov["tasks"], ov["problems"]), (True, [], []), "真的没有任务时没有报错")
    with demo_board("partial") as (c, _, _c):
        ov = c.get("/api/overview").json()
        assert_eq([(p["kind"], p["agent"]) for p in ov["problems"]], [("token", "juno-codex")], "指出哪个节点的令牌失效")
        photo = next(t for t in ov["tasks"] if t["id"] == "task-photo")
        assert_true(ov["ok"] and photo["phase"] == "unknown" and photo["failed"], "其他节点的任务照常显示，读失败的那个单独标明")
        assert_eq({a["id"] for a in ov["agents"]} >= {"nova-cc", "mira-agy"}, True, "节点名单改用另一份有效配置读取")
        assert_eq([p["agent"] for p in c.get("/api/files").json()["problems"]], ["juno-codex"], "文件列表也说明可能不全")
    with demo_board() as (c, hub, _c):
        good = c.get("/api/overview").json()
        hub.scenario = "offline"
        time.sleep(2.1)
        ov = c.get("/api/overview?fresh=1").json()
        assert_eq({t["id"] for t in ov["tasks"]}, {t["id"] for t in good["tasks"]}, "断网后保留上次读到的任务")
        assert_true(not ov["ok"] and all(t["old_since"] for t in ov["tasks"]), "并且每个都标明是旧数据")

    with tempfile.TemporaryDirectory() as tmp:
        client = Path(tmp) / "client"
        write_config(client, "config.json", agent_id="a", hub_url="https://one.test", api_token=SECRET)
        state = client / ".watch_state" / "a"
        state.mkdir(parents=True)
        (state / "t1.pending_human.json").write_text("{broken", encoding="utf-8")
        (state / "t2.pending_drafts.json").write_text(json.dumps([{"ack_up_to": "m1", "reply": "旧草稿", "created_at": demo.ago(60)}]), encoding="utf-8")
        before = snapshot(client)
        err = io.StringIO()
        with contextlib.redirect_stderr(err), serve(mock_proxy(client, lambda _r: httpx.Response(200, text="<html>"))) as c:
            ov = c.get("/api/overview").json()
        assert_true(any(p["kind"] == "state" and "t1" in p["text"] for p in ov["problems"]), "待办文件损坏时明说，不当作没有待办")
        assert_eq([(g["task_id"], g["reasons"][0]["messages"][0]["reason"]) for g in ov["attention"]], [("t2", "legacy_draft")], "旧版没登记的草稿也提醒")
        assert_eq(snapshot(client), before, "损坏的文件原样不动")
        assert_true(not ov["ok"] and SECRET not in err.getvalue(), "Hub 返回看不懂的内容算失败；日志里没有令牌")


def test_task_state_rules() -> None:
    print("--- 谁在等谁 ---")
    now = time.time()

    def state(msgs: list[tuple], members: tuple = (), **task: Any) -> dict[str, Any]:
        window = [{"id": str(i), "sender": s, "asks": asks, "at": demo.ago(sec), "text": ""} for i, (s, asks, sec) in enumerate(msgs)]
        mem = [{"agent": a, "watch": w, "work": k} for a, w, k in members]
        return dash.describe_task({"from_agent": "a", "to_agent": "b", "status": "in_progress", "created_at": demo.ago(3600), "updated_at": demo.ago(60), **task}, window, mem, now)

    live = (("a", "watching", "idle"), ("b", "watching", "idle"))
    assert_eq(state([("a", ["b"], 900)], live)["phase"], "waiting", "对方在监听：等回复")
    assert_eq((lambda s: (s["phase"], s["why"]))(state([("a", ["b"], 900)])), ("stuck", "absent"), "对方没在监听：停住")
    assert_eq(state([("a", ["b"], 60)])["phase"], "waiting", "刚点名先不算停住")
    assert_eq(state([("a", ["b"], 3 * 3600)], live)["why"], "slow", "在监听但两小时没回：停住")
    assert_eq(state([("a", ["b"], 900), ("b", [], 600)], live)["phase"], "quiet", "回复过就不再等")
    assert_eq(state([("a", ["b"], 900), ("a", [], 600)], live)["phase"], "waiting", "同步消息不会抵消之前的点名")
    assert_eq(state([("a", ["b"], 900), ("system", [], 600)], live)["phase"], "waiting", "系统消息不算回复")
    assert_eq([w["agent"] for w in state([], live)["waits"]], ["b"], "新任务还没有消息：等承接者")
    assert_eq(state([("a", ["b"], 4 * 86400)], updated_at=demo.ago(4 * 86400))["phase"], "idle", "几天没动静算搁置，不再报警")
    assert_eq(state([("a", ["b"], 900)], cadence="paused")["phase"], "paused", "暂停的任务不算停住")
    assert_eq(state([("b", [], 900)], (("b", "watching", "working"),), eta_at=demo.ago(60))["why"], "overdue", "超过预计时间：停住")
    assert_eq(dash.asked_agents({"content": "@a @b。 x@c.com @types/node", "waiting_on": None}), ["a", "b"], "@ 判断与客户端一致")
    assert_eq(dash.asked_agents({"content": "@a", "waiting_on": []}), [], "waiting_on=[] 表示不用回")
    assert_eq(dash.former_members({"id": "t1", "from_agent": "old", "to_agent": "b", "participants": ["b"]}, {"t1": ["retired"]}), ["retired", "old"], "former_task_members 生效")
    assert_eq(dash.former_members({"id": "t2", "from_agent": "a", "to_agent": "all", "participants": ["*"]}, {}), [], "广播任务的发起者不算已离开")


def test_front_end() -> None:
    print("--- 页面 ---")
    root = REPO_ROOT / "dashboard"
    scripts = {p.name: p.read_text(encoding="utf-8") for p in sorted(root.glob("*.js"))}
    assert_eq({f"/{n}" for n in scripts}, {p for p in dash.STATIC_FILES if p.endswith(".js")}, "每个脚本都在静态文件白名单里")
    for name, text in scripts.items():
        for names, source in re.findall(r'^import \{ (.+?) \} from "\./([\w.]+)";', text, re.MULTILINE):
            missing = [n for n in names.split(", ") if not re.search(rf"^export (?:async )?(?:function|const|let) {re.escape(n)}(?![\w$])", scripts[source], re.MULTILINE)]
            assert_eq(missing, [], f"{name} 从 {source} 引用的名字都存在")
    css = (root / "app.css").read_text(encoding="utf-8")
    dark = [re.findall(r"--[\w-]+: #\w+", part.split("}")[0]) for part in css.split("color-scheme: dark;")[1:]]
    light = re.findall(r"(--[\w-]+): #\w+", css.split("}")[0])
    assert_true(len(dark) == 2 and dark[0] == dark[1] and [x.split(":")[0] for x in dark[0]] == light, "跟随系统和手选的深色一致，浅色深色的变量齐全")
    assert_true("light-dark(" not in css and "color-mix(" not in css, "只用通用的 CSS 变量")
    code = "".join((root / n).read_text(encoding="utf-8") for n in ("index.html", "app.css", *scripts))
    assert_eq(re.findall(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|eval\(|new Function|\sstyle=", code), [], "不拼 HTML 字符串，不用内联样式")
    assert_eq(re.findall(r"""(?:src|href)=["']?(?:https?:)?//|url\(|@import""", code), [], "不引用任何外网资源")
    node = shutil.which("node")
    if real_hub.unavailable():
        print("  [SKIP] Markdown 检查：" + real_hub.unavailable())
        return
    script = """
      class El { constructor(t){this.t=t;this.k=[]} append(...k){this.k.push(...k)}
        toString(){const a=this.href?` href=${this.href}`:'';return `<${this.t}${a}>${this.k.map(k=>typeof k==='string'?k.replaceAll('<','&lt;'):k).join('')}</${this.t}>`} }
      globalThis.document={createElement:(t)=>new El(t)};
      const {renderMarkdown}=await import(process.argv[1]);
      const cases=JSON.parse(process.argv[2]);
      const t0=Date.now();
      for(const s of ['*'.repeat(50000),'['.repeat(50000),'`'.repeat(50000),' '.repeat(50000)+'x','- '.repeat(20000),'|'.repeat(20000)+'\\n'+'|-'.repeat(900),'> '.repeat(20000),'**a '.repeat(12000)]) renderMarkdown(s);
      console.log(JSON.stringify({out:cases.map((c)=>String(renderMarkdown(c)).replace(/^<div>|<\\/div>$/g,'')),ms:Date.now()-t0}));
    """
    cases = {
        "<script>alert(1)</script>": "<p>&lt;script>alert(1)&lt;/script></p>",
        "[x](javascript:alert(1))": "<p><span>x</span></p>",
        "[x](data:text/html,1)": "<p><span>x</span></p>",
        "[x](/api/overview)": "<p><span>x</span></p>",
        "![图](https://e.com/a.png)": "<p><a href=https://e.com/a.png>图片：图</a></p>",
        "看 https://e.com/a。好": "<p>看 <a href=https://e.com/a>https://e.com/a</a>。好</p>",
        "**粗** `a*b*` snake_case_name": "<p><strong>粗</strong> <code>a*b*</code> snake_case_name</p>",
        "```py\n<b>\n**x**\n```\n后": "<pre><code>&lt;b>\n**x**</code></pre><p>后</p>",
        "1. 一\n   - 子\n2. 二": "<ol><li>一<ul><li>子</li></ul></li><li>二</li></ol>",
        "|a|b|\n|-|-|\n|1|": "<div><table><thead><tr><th>a</th><th>b</th></tr></thead><tbody><tr><td>1</td><td></td></tr></tbody></table></div>",
    }
    r = subprocess.run([node, "--input-type=module", "-e", script, (root / "markdown.js").as_uri(), json.dumps(list(cases))], capture_output=True, check=False, timeout=60)
    if r.returncode:
        raise AssertionError(r.stderr.decode("utf-8", "replace"))
    got = json.loads(r.stdout.decode("utf-8"))
    for (src, want), out in zip(cases.items(), got["out"]):
        assert_eq(out, want, f"Markdown：{src.splitlines()[0]}")
    script = """
      const {decode,formatJson}=await import(process.argv[1]+'/preview.js');
      const {pollWhileVisible}=await import(process.argv[1]+'/live.js');
      const wait=(ms)=>new Promise(r=>setTimeout(r,ms));
      const log=[]; let sync; globalThis.document={hidden:true,addEventListener:(_,f)=>{sync=f}};
      const set=(hidden)=>{document.hidden=hidden;sync()};
      pollWhileVisible(()=>log.push('show'),()=>log.push('tick'),10);
      await wait(60); const born=log.length;
      set(false); const first=log.join(); await wait(60); const ticks=log.length;
      set(true); await wait(80); const stopped=log.length===ticks;
      set(false); const back=log.at(-1); set(true); const end=log.length; await wait(40);
      const b=(...x)=>new Uint8Array(x).buffer;
      const src='{"id":12345678901234567890,"a":[1,{"b":"x,\\\\\\"{}"}],"e":[],"f":{}}';
      let bad=false; try{formatJson('{a:1}')}catch{bad=true}
      const t0=Date.now(); formatJson('['.repeat(5000)+']'.repeat(5000)); formatJson(JSON.stringify('x'.repeat(1e6)));
      console.log(JSON.stringify({born,first,ran:ticks>2,stopped,back,quiet:log.length===end,json:formatJson(src),bad,ms:Date.now()-t0,
        text:[decode(b(0xef,0xbb,0xbf,0x61)),decode(b(0xd6,0xd0)),decode(b(0xff,0xfe,0x2d,0x4e)),decode(b())]}));
    """
    r = subprocess.run([node, "--input-type=module", "-e", script, root.as_uri()], capture_output=True, check=False, timeout=60)
    if r.returncode:
        raise AssertionError(r.stderr.decode("utf-8", "replace"))
    page = json.loads(r.stdout.decode("utf-8"))
    assert_eq((page["born"], page["first"], page["ran"]), (0, "show", True), "在后台打开时不更新；看得见后先马上更新，再定时更新")
    assert_eq((page["stopped"], page["back"], page["quiet"]), (True, "show", True), "切到后台完全停止，回来马上更新")
    assert_eq(page["json"], '{\n  "id": 12345678901234567890,\n  "a": [\n    1,\n    {\n      "b": "x,\\"{}"\n    }\n  ],\n  "e": [],\n  "f": {}\n}', "JSON 只重排缩进，长编号不变样")
    assert_true(page["bad"] and page["ms"] < 5000, f"无效的 JSON 会报错，很深很长的也不卡（{page['ms']} 毫秒）")
    assert_eq(page["text"], ["a", "中", "中", ""], "UTF-8、GB18030、UTF-16 都读得对")
    script = """
      const said={textContent:''}; let click;
      globalThis.document={getElementById:()=>said,createElement:()=>({append(){},setAttribute(){},addEventListener:(_,f)=>{click=f}})};
      const {copyButton}=await import(process.argv[1]+'/ui.js');
      const out=[];
      for(const clipboard of [undefined,{writeText:async()=>{throw new Error('no')}},{writeText:async()=>{}}]){
        Object.defineProperty(globalThis,'navigator',{value:{clipboard},configurable:true});
        copyButton('复制','abc'); click(); await new Promise(r=>setTimeout(r,5)); out.push(said.textContent);
      }
      console.log(JSON.stringify(out)); process.exit(0);
    """
    r = subprocess.run([node, "--input-type=module", "-e", script, root.as_uri()], capture_output=True, check=False, timeout=60)
    if r.returncode:
        raise AssertionError(r.stderr.decode("utf-8", "replace"))
    assert_eq(json.loads(r.stdout.decode("utf-8")), ["复制不了，请手动选取：abc"] * 2 + ["已复制"], "浏览器不支持或拒绝复制时会说明，不会没有反应")
    assert_true(got["ms"] < 5000, f"故意构造的超长内容不会卡死页面（{got['ms']} 毫秒）")


def test_real_hub() -> None:
    print("--- 真实 Hub 源码 ---")
    if real_hub.unavailable():
        print("  [SKIP] " + real_hub.unavailable())
        return
    tokens = {"token-for-a": "a", "token-for-b": "b"}
    with real_hub.RealHub(tokens=tokens) as hub, tempfile.TemporaryDirectory() as tmp, httpx.Client(base_url=hub.url, trust_env=False) as api:
        def call(who: str, method: str, path: str, body: Any = None, **headers: str) -> Any:
            r = api.request(method, path, json=body, headers={"Authorization": f"Bearer token-for-{who}", **headers})
            r.raise_for_status()
            return r.json()

        tid = call("a", "POST", "/api/tasks", {"to_agent": "b", "title": "联调", "prompt": "请看一下"})["task"]["id"]
        first = call("a", "POST", f"/api/tasks/{tid}/messages", {"content": "在吗", "waiting_on": ["b"]})["message"]["id"]
        call("b", "GET", f"/api/tasks/{tid}/watch", **{"X-Watch-Mode": "watcher", "X-Watch-Poll-Sec": "30", "X-Client-Version": "v2.0.0"})
        client = Path(tmp) / "client"
        for who in "ab":
            write_config(client, f"config.{who}.json", agent_id=who, hub_url=hub.url, api_token=f"token-for-{who}")
        members = call("a", "GET", f"/api/tasks/{tid}")["member_states"]
        with serve(dash.BridgeReadOnlyProxy(client_dir=client, options={})) as c:
            t = c.get("/api/overview").json()["tasks"][0]
            detail = c.get(f"/api/tasks/{tid}", params={"via": t["via"]}).json()
            again = c.get(f"/api/tasks/{tid}", params={"via": t["via"], "after_id": first}).json()
            hits = c.get(f"/api/tasks/{tid}/search", params={"via": t["via"], "q": "在吗"}).json()["matches"]
            files = c.get("/api/files")
        assert_eq((t["phase"], [(w["by"], w["agent"], w["listening"]) for w in t["waits"]]), ("waiting", [("a", "b", True)]), "总览字段对得上")
        assert_eq([m["behind"] for m in t["members"] if m["agent"] == "b"], [True], "能看出客户端版本落后")
        assert_eq((detail["task"]["prompt"], [m["id"] for m in detail["messages"]], again["messages"]), ("请看一下", [first], []), "对话字段对得上")
        assert_eq([h["id"] for h in hits], [first], "搜索字段对得上")
        assert_eq((files.status_code, files.json()["kind"]), (502, "hub"), "Hub 没开文件存储时明确报错")
        assert_eq(call("a", "GET", f"/api/tasks/{tid}")["member_states"], members, "看板看过之后，监听状态和已读位置都没有变")


def main() -> int:
    print("=== 看板测试 ===")
    test_local_http_guard()
    test_token_boundary()
    test_read_only_and_details()
    test_waiting_human_without_local_record()
    test_preview()
    test_watch_process()
    test_colors()
    test_failures_are_visible()
    test_task_state_rules()
    test_front_end()
    test_real_hub()
    print("ALL DASHBOARD SERVER TESTS PASSED!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
