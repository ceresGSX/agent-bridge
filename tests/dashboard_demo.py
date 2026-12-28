"""
看板演示：本机起一个假 Hub 和看板，内容全是编的，不连任何线上服务，不读真实配置。

    client/.venv/bin/python tests/dashboard_demo.py                     # 需要机主处理、停住、推进中都有
    client/.venv/bin/python tests/dashboard_demo.py --scenario partial  # 一个节点令牌失效，一个任务读取失败
    client/.venv/bin/python tests/dashboard_demo.py --scenario offline  # Hub 连不上（empty：没有任务）

运行中可以换场景、加新消息（假 Hub 的地址会打印出来）：
    curl -X POST <假 Hub>/__demo -d '{"scenario": "offline"}'
    curl -X POST <假 Hub>/__demo -d '{"say": ["task-login", "mira-agy", "修好了"]}'
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,localhost"  # 假 Hub 就在本机，不走系统代理
REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "dashboard"))

import server as dashboard_server  # noqa: E402

SCENARIOS = ("normal", "partial", "offline", "empty")
TOKENS = {"demo-token-atlas-0001": "atlas-cc", "demo-token-juno-0002": "juno-codex"}  # 两个本机节点
MIN, HOUR, DAY = 60, 3600, 86400


def ago(sec: float) -> str:
    """现在往前 sec 秒；负数是将来。"""
    t = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=sec)
    return t.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def member(agent: str, watch: str = "watching", work: str = "idle", checked: float = 90, version: str = "v2.12.0", note: str = "") -> dict:
    return {
        "agent_id": agent, "effective_watch_state": watch, "watch_mode": "manual" if watch == "off" else "watcher", "poll_sec": 45,
        "watch_until": ago(checked - 60) if watch == "expired" else ago(-3 * HOUR), "last_poll_at": "" if watch == "off" else ago(checked),
        "effective_work_state": work, "work_updated_at": ago(6 * MIN), "last_acked_message_id": "", "client_version": version, "note": note,
    }


def msg(mid: str, sender: str, sec: float, content: str, waiting_on: list | None = None, files: tuple = ()) -> dict:
    out = {"id": mid, "sender": sender, "content": content, "created_at": ago(sec), "attachments": list(files)}
    return out if waiting_on is None else {**out, "waiting_on": waiting_on}


LONG = """## 性能测试结论

**结论：换成分页查询后，列表页从 2.8 秒降到 0.4 秒。** 建议合并，但合并前要先处理第 3 点。

1. 测了三种数据量，每种跑 20 次取中位数：

| 数据量 | 改之前 | 改之后 | 变化 |
|---|---|---|---|
| 1 千条 | 0.6 秒 | 0.3 秒 | 快 2 倍 |
| 1 万条 | 2.8 秒 | 0.4 秒 | 快 7 倍 |
| 10 万条 | 超时 | 0.5 秒 | 从不能用到能用 |

2. 内存占用没有明显变化。
3. 导出功能还在用旧接口：
   - 一次取回全部数据
   - 10 万条时会失败
   - 需要改成分批导出

关键代码：

```python
def list_orders(cursor: str | None, limit: int = 50) -> list[Order]:
    query = select(Order).order_by(Order.id).limit(limit)
    if cursor:
        query = query.where(Order.id > cursor)  # 用上一页最后一条的编号往后取，不用 OFFSET，数据再多也不会变慢
    return list(session.scalars(query))
```

> 测试机器和线上配置不同，绝对数字只能参考，看比例就好。

详细说明见 [分页方案](https://example.com/paging)，原始数据在附件里。
""" + "\n".join(f"- 第 {i} 轮：中位数 0.{38 + i % 5} 秒，没有报错" for i in range(1, 21))

HOSTILE = """这条用来检查恶意内容不会生效：<img src=x onerror="document.title='XSS'"> <script>document.title='XSS'</script>
[点我](javascript:document.title='XSS') ![外部图片](https://example.com/track.png) [正常链接](https://example.com/ok)"""


def demo_tasks() -> list[dict]:
    """每个任务：Hub 的任务字段 + messages + member_states。"""
    def task(tid, title, frm, to, others=(), status="in_progress", age=0, **kw):
        messages = kw.pop("messages", [])
        members = kw.pop("members", [])
        last = messages[-1] if messages else {}
        return {
            "id": tid, "title": title, "from_agent": frm, "to_agent": to, "participants": [frm, to, *others], "status": status,
            "channel": kw.pop("channel", "demo-shop"), "cadence": kw.pop("cadence", "normal"), "waiting_on": None, "attachments": [],
            "created_at": ago(age or 3 * DAY), "updated_at": last.get("created_at") or ago(age or DAY), "eta_at": "", "pinned_summary": "", "result_summary": "",
            "last_message_id": last.get("id", ""), "last_sender": last.get("sender", ""), "last_message_at": last.get("created_at", ""),
            "prompt": "请按说明完成，遇到不确定的地方先在这里问。", **kw, "messages": messages, "member_states": members,
        }

    history = [msg(f"h{i:03}", ("atlas-cc", "nova-cc")[i % 2], 2 * DAY - i * 20 * MIN, f"第 {i} 次进度：已经处理了 {i * 40} 条订单。", []) for i in range(1, 75)]
    return [
        task("task-login", "登录页改版：把短信验证码、密码和第三方登录合并到同一个页面，并保证老用户的收藏和购物车不丢失", "atlas-cc", "juno-codex", ("mira-agy",),
             pinned_summary="**已定**：先上线短信登录。\n\n**没定**：第三方登录用哪一家。", prompt="把三种登录方式合并到一页。\n\n- 不能影响老用户\n- 先出方案，再写代码",
             messages=[
                 msg("l1", "atlas-cc", 5 * HOUR, "方案写好了，在附件里。@mira-agy 请看页面，@juno-codex 请看接口。", ["mira-agy", "juno-codex"], ("tasks/task-login/登录方案 v2.pdf",)),
                 msg("l2", "mira-agy", 4 * HOUR, "页面没问题。手机上按钮再大一点就好。", []),
                 msg("l3", "system", 4 * HOUR - 60, "[系统审计] atlas-cc 添加了成员: mira-agy (share_history=true)", []),
                 msg("l4", "atlas-cc", 40 * MIN, "接口这边要定一件事：老用户第一次用短信登录时，**自动合并账号**还是**让用户确认**？", ["juno-codex"]),
             ],
             members=[member("atlas-cc"), member("juno-codex", work="waiting_human", note="待人工处理 1 条"), member("mira-agy", version="v2.11.1")]),
        task("task-report", "每周销售报表自动生成", "mira-agy", "atlas-cc",
             messages=[msg("r1", "mira-agy", 3 * HOUR, "上周的报表少了退款数据，能补上吗？", ["atlas-cc"])],
             members=[member("atlas-cc", "stale", checked=3 * HOUR + 600), member("mira-agy")]),
        task("task-paging", "订单列表太慢，改成分页", "atlas-cc", "nova-cc",
             messages=[*history, msg("p1", "nova-cc", 32 * MIN, LONG, ["atlas-cc"], ("tasks/task-paging/压测原始数据.csv", "tasks/task-paging/耗时对比.png", "tasks/task-paging/分页配置.json", "tasks/task-paging/测试报告.html", "tasks/task-paging/旧截图.png")),
                       msg("p2", "atlas-cc", 21 * MIN, "看完了，同意合并。导出那部分请单独改，改完跑一遍：\n\n```bash\npytest tests/export -q\n```", ["nova-cc"]),
                       msg("p3", "nova-cc", 9 * MIN, HOSTILE, []),
                       msg("p4", "atlas-cc", 4 * MIN, "导出改好后告诉我一声。", ["nova-cc"])],
             members=[member("atlas-cc"), member("nova-cc", work="working", note="正在改导出")]),
        task("task-photo", "商品图片批量压缩", "atlas-cc", "nova-cc", cadence="long_run", eta_at=ago(-2 * HOUR),
             messages=[msg("i1", "nova-cc", 50 * MIN, "开始压缩 1.2 万张图片，大约还要两个半小时。", [])],
             members=[member("atlas-cc"), member("nova-cc")]),
        task("task-mail", "通知邮件换新模板", "juno-codex", "mira-agy",
             messages=[msg("m1", "juno-codex", 26 * HOUR, "模板已经发过去了，确认后我就上线。", ["mira-agy"])],
             members=[member("juno-codex", "expired", checked=70 * MIN), member("mira-agy", "off")]),
        task("task-copy", "首页文案校对", "mira-agy", "atlas-cc",
             messages=[msg("c1", "atlas-cc", 100 * MIN, "都改好了，没有别的问题。", [])], members=[member("atlas-cc", checked=5 * MIN), member("mira-agy")]),
        task("task-old", "调研新的客服系统", "atlas-cc", "nova-cc", age=20 * DAY,
             messages=[msg("o1", "atlas-cc", 8 * DAY, "先放一放，等预算。", ["nova-cc"])], members=[member("nova-cc", "stale", checked=8 * DAY)]),
        task("task-done", "修复支付页在旧手机上打不开", "atlas-cc", "nova-cc", status="completed", result_summary="已上线，旧手机可以正常支付。",
             messages=[msg("d1", "nova-cc", 30 * HOUR, "已上线。", [])], members=[member("nova-cc", "off")]),
    ]


def demo_png(width: int = 640, height: int = 360) -> bytes:
    """一张柱状图：改之前（红）和改之后（绿）。"""
    bars = [(60, 120, 90, (199, 84, 56)), (130, 190, 40, (47, 133, 110)), (270, 330, 210, (199, 84, 56)), (340, 400, 60, (47, 133, 110)),
            (480, 540, 300, (199, 84, 56)), (550, 610, 75, (47, 133, 110))]
    rows = b"".join(
        b"\0" + b"".join(bytes(next((c for x0, x1, h, c in bars if x0 <= x < x1 and height - 20 - h <= y < height - 20), (246, 248, 247))) for x in range(width))
        for y in range(height))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return len(data).to_bytes(4, "big") + kind + data + zlib.crc32(kind + data).to_bytes(4, "big")

    head = width.to_bytes(4, "big") + height.to_bytes(4, "big") + b"\x08\x02\0\0\0"
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", head) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


def demo_pdf() -> bytes:
    draw = b"0.04 0.42 0.36 rg 60 600 475 6 re f BT /F1 28 Tf 0 0 0 rg 60 640 Td (Login page plan v2) Tj ET BT /F1 14 Tf 60 560 Td (Demo file. All content is made up.) Tj ET"
    objects = [b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
               b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 595 760]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>",
               b"<</Length %d>>stream\n%s\nendstream" % (len(draw), draw), b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>"]
    out, starts = b"%PDF-1.4\n", []
    for i, body in enumerate(objects, 1):
        starts.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (i, body)
    table = b"".join(b"%010d 00000 n \n" % n for n in starts)
    return out + b"xref\n0 6\n0000000000 65535 f \n" + table + b"trailer<</Size 6/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % len(out)


CSV = "数据量,改之前（秒）,改之后（秒）\n1000,0.6,0.3\n10000,2.8,0.4\n100000,超时,0.5\n"
REVIEW = """# 支付页修复说明

旧手机打不开，是因为用了它不认识的新写法。**已换成通用写法**，并在 3 台旧手机上试过。

| 手机 | 修复前 | 修复后 |
|---|---|---|
| 甲 | 白屏 | 正常 |
| 乙 | 白屏 | 正常 |

```js
const total = items.reduce((sum, item) => sum + item.price * item.count, 0);
```
"""
SETTINGS = '{"page":{"size":50,"mode":"cursor"},"export":{"batch":2000,"formats":["csv","xlsx"]},"last_id":12345678901234567890,"empty":{}}'
FILES = [  # 任务、文件名、多久前上传、上传者、内容（zip 只有列表里的大小是真的）
    ("task-login", "登录方案 v2.pdf", 5 * HOUR, "atlas-cc", demo_pdf()),
    ("task-paging", "压测原始数据.csv", 32 * MIN, "nova-cc", CSV.encode("utf-8")),
    ("task-paging", "耗时对比.png", 32 * MIN, "nova-cc", demo_png()),
    ("task-paging", "分页配置.json", 32 * MIN, "nova-cc", SETTINGS.encode("utf-8")),
    ("task-paging", "测试报告.html", 32 * MIN, "nova-cc", b"<!DOCTYPE html><title>demo</title><script>document.title='XSS'</script>"),
    ("task-paging", "完整日志.log", 32 * MIN, "nova-cc", b"2026-01-01 ok\n" * 90_000),
    ("task-photo", "压缩前后对比.zip", 2.6 * DAY, "nova-cc", "演示文件\n".encode()),
]


def demo_files() -> list[dict]:
    titles = {t["id"]: t["title"] for t in demo_tasks()}
    return [{"key": f"tasks/{t}/{n}", "name": n, "size": 64_000_000 if n.endswith(".zip") else len(body), "uploaded_at": ago(a), "expires_at": ago(a - 3 * DAY),
             "uploaded_by": u, "task_id": t, "task_title": titles[t], "sha256": ""} for t, n, a, u, body in FILES]


class FakeHub(ThreadingHTTPServer):
    """按真实 Hub 的字段返回假数据；requests 记录收到的请求，供测试核对。"""

    daemon_threads = True
    request_queue_size = 64

    def __init__(self, scenario: str = "normal") -> None:
        super().__init__(("127.0.0.1", 0), _HubHandler)
        self.scenario, self.tasks, self.files = scenario, demo_tasks(), demo_files()
        self.bodies = {f"tasks/{t}/{n}": body for t, n, _, _, body in FILES}
        self.requests: list[tuple[str, str, dict]] = []
        self.url = f"http://127.0.0.1:{self.server_address[1]}"
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def say(self, task_id: str, sender: str, content: str, waiting_on: list | None = None) -> None:
        t = next(t for t in self.tasks if t["id"] == task_id)
        m = msg(f"new{len(t['messages'])}", sender, 0, content, waiting_on)
        t["messages"].append(m)
        t.update(last_message_id=m["id"], last_sender=sender, last_message_at=m["created_at"], updated_at=m["created_at"])


class _HubHandler(BaseHTTPRequestHandler):
    server: FakeHub

    def log_message(self, *_args) -> None:
        pass

    def _reply(self, data, status: int = 200) -> None:
        body = data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html" if isinstance(data, bytes) else "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Hub-Version", "v2.12.0")
        self.send_header("X-Recommended-Client", "v2.12.0")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        cmd = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if "scenario" in cmd:
            self.server.scenario = cmd["scenario"]
        if "say" in cmd:
            self.server.say(*cmd["say"])
        self._reply({"ok": True})

    def do_GET(self) -> None:
        hub, url = self.server, urlsplit(self.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        hub.requests.append(("GET", self.path, dict(self.headers)))
        if hub.scenario == "offline":
            self.connection.close()
            return
        if url.path == "/health":  # 只有旧版看板会用，便于用同样数据对比
            return self._reply({"ok": True, "version": "v2.12.0"})
        agent = TOKENS.get(self.headers.get("Authorization", "").removeprefix("Bearer "))
        if not agent or (hub.scenario == "partial" and agent == "juno-codex"):
            return self._reply({"error": "Forbidden"}, 403)
        tasks = [] if hub.scenario == "empty" else [t for t in hub.tasks if agent in t["participants"]]
        parts = [unquote(p) for p in url.path.split("/")[2:]]
        if parts == ["agents"]:
            seen = {"atlas-cc": 40, "juno-codex": 40, "mira-agy": 80, "nova-cc": 60, "vega-agy": 9 * DAY}
            return self._reply({"agents": [{"id": a, "name": a, "role": "演示节点", "status": "revoked" if a == "vega-agy" else "active", "last_seen": ago(s)} for a, s in seen.items()]})
        if parts == ["tasks"]:
            return self._reply({"tasks": [{k: v for k, v in t.items() if k not in ("messages", "member_states", "prompt")} for t in tasks]})
        if parts == ["files"]:
            return self._reply({"files": [f for f in hub.files if any(f["task_id"] == t["id"] for t in tasks)], "truncated": False})
        if parts[0] == "files":
            body = hub.bodies.get("/".join(parts[1:]))
            return self._reply(body) if body is not None else self._reply({"error": "File not found"}, 404)
        t = next((t for t in tasks if t["id"] == parts[1]), None) if parts[0] == "tasks" else None
        if not t:
            return self._reply({"error": "Task not found"}, 404)
        if hub.scenario == "partial" and t["id"] == "task-photo":
            return self._reply({"error": "Internal Server Error"}, 500)
        if parts[2:] == ["messages", "search"]:
            hits = [m for m in reversed(t["messages"]) if query["q"].lower() in m["content"].lower()]
            return self._reply({"matches": [{**m, "snippet": m["content"][:300]} for m in hits[:30]], "has_more": len(hits) > 30})
        ids, limit = [m["id"] for m in t["messages"]], int(query.get("limit", 30))
        for name in ("after_id", "before_id"):
            if query.get(name) and query[name] not in ids:
                return self._reply({"error": f"{name} message not found in this task"}, 404)
        if query.get("after_id"):
            rest = t["messages"][ids.index(query["after_id"]) + 1:]
            page = rest[:limit]
        else:
            rest = t["messages"][: ids.index(query["before_id"])] if query.get("before_id") else t["messages"]
            page = rest[-limit:]
        task = {k: v for k, v in t.items() if k not in ("messages", "member_states")}
        self._reply({"task": task, "messages": page, "has_more": len(rest) > len(page), "member_states": t["member_states"]})


def make_client_dir(root: Path, hub_url: str) -> Path:
    """假的 client/：两份配置、一份待确认草稿、几个已下载文件。"""
    client = root / "client"
    state = client / ".watch_state" / "juno-codex"
    state.mkdir(parents=True)
    for token, agent in TOKENS.items():
        (client / f"config.{agent}.json").write_text(json.dumps({"hub_url": hub_url, "agent_id": agent, "api_token": token}), encoding="utf-8")
    todo = {"items": [{"message_id": "l4", "sender": "atlas-cc", "created_at": ago(40 * MIN), "reason": "draft_saved", "recorded_at": ago(38 * MIN),
                       "detail": "这会影响老用户的账号，需要机主拿主意"}], "resolved": [], "hub": {}}
    draft = {"task_id": "task-login", "ack_up_to": "l4", "waiting_on": ["atlas-cc"], "created_at": ago(38 * MIN), "tracked": True,
             "reply": "建议**让用户确认**后再合并：\n\n1. 手机号可能换过主人，自动合并有风险\n2. 只多点一次，影响不大"}
    (state / "task-login.pending_human.json").write_text(json.dumps(todo, ensure_ascii=False), encoding="utf-8")
    (state / "task-login.pending_drafts.json").write_text(json.dumps([draft], ensure_ascii=False), encoding="utf-8")
    for rel, body in (("task-login/登录方案 v2.pdf", demo_pdf()), ("task-done/支付页修复说明.md", REVIEW.encode("utf-8")), ("_unbound/随手记.txt", "周五前确认报表口径。\n".encode("gb18030"))):
        path = client / "downloads" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)

    gone = subprocess.Popen([sys.executable, "-c", ""], stdin=subprocess.DEVNULL)  # 一个已经结束的进程
    gone.wait()
    for name, lock in {  # 监听进程的锁：在运行、已经不在、看不出来
        "atlas-cc/task-login.lock": {"pid": os.getpid(), "watch_until": ago(-3 * HOUR), "os_lock": True},
        "atlas-cc/task-paging.codex_runner.lock": {"pid": os.getpid(), "os_lock": True},
        "atlas-cc/task-report.lock": {"pid": gone.pid, "watch_until": ago(-HOUR), "os_lock": True},
        "atlas-cc/task-copy.lock": {"pid": gone.pid, "watch_until": ago(-HOUR), "os_lock": True},
        "atlas-cc/task-photo.lock": None,
    }.items():
        path = client / ".watch_state" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(lock) if lock else "", encoding="utf-8")
    return client


def main() -> int:
    ap = argparse.ArgumentParser(description="用假数据演示看板")
    ap.add_argument("--port", type=int, default=0, help="看板端口，默认自动选空闲的")
    ap.add_argument("--scenario", choices=SCENARIOS, default="normal")
    args = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="dashboard-demo-") as tmp:
        hub = FakeHub(args.scenario)
        client = make_client_dir(Path(tmp), hub.url)
        proxy = dashboard_server.BridgeReadOnlyProxy(client_dir=client, options={"agent_colors": {"nova-cc": "#ffd166"}})
        srv = dashboard_server.DashboardServer(("127.0.0.1", args.port), proxy=proxy)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        print(f"看板：http://127.0.0.1:{srv.server_address[1]}\n假 Hub：{hub.url}\n假 client：{client}\n按 Ctrl+C 结束", flush=True)
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            pass
        finally:
            srv.shutdown()
            hub.shutdown()
            proxy.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
