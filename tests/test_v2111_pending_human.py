"""
Agent Bridge v2.11.1 待人工处理清单测试
- 被点名却没有真正发帖：先登记、再推进游标、最后上报 Hub，不再“已读不回”
- 只有显式 last_acked_message_id 才清除，按 Hub 顺序判断先后，拿不准就保留
- 不覆盖人工状态和备注；公开备注不带内容；附件与 ACK 提示正确
运行：.venv/bin/python tests/test_v2111_pending_human.py
"""

from __future__ import annotations

import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_v28_hotreload import _copy_client_to_tmp, assert_eq, assert_true  # noqa: E402

import hub_api  # noqa: E402
import mcp_core  # noqa: E402
import watch_task  # noqa: E402

ME, TASK = "tester-agy", "t-hot"


class Hub:
    """按真实 Hub 的规则模拟：未知 after_id 返回 404，my-state 只改传入的字段。"""

    def __init__(self) -> None:
        self.msgs = [{"id": "seed", "sender": "peer", "content": "seed", "waiting_on": []}]
        self.member = {"agent_id": ME, "work_state": "idle", "note": "", "work_updated_at": ""}
        self.puts: list[dict] = []
        self.gets = 0
        self.fail_put = self.fail_post = False
        self.tick = 0
        hub = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                return

            def send(self, code, obj):
                raw = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def body(self):
                return json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")

            def do_GET(self):
                hub.gets += 1
                u = urlparse(self.path)
                if u.path.endswith("/watch"):
                    return self.send(200, {"task_id": TASK, "cadence": "fast", "coordination_rev": 1, "poll_after_sec": 5,
                                           "last_message_id": hub.msgs[-1]["id"], "member_states": [dict(hub.member)]})
                after = (parse_qs(u.query).get("after_id") or [""])[0]
                ids = [m["id"] for m in hub.msgs]
                if after and after not in ids:
                    return self.send(404, {"error": "after_id message not found in this task"})
                rest = hub.msgs[ids.index(after) + 1:] if after else hub.msgs
                page = rest[: int((parse_qs(u.query).get("limit") or ["30"])[0])]
                self.send(200, {"task": {"id": TASK}, "messages": page, "has_more": len(rest) > len(page), "next_after_id": page[-1]["id"] if page else after})

            def do_POST(self):
                b = self.body()
                if hub.fail_post:
                    return self.send(500, {"error": "boom"})
                if b.get("expected_last_message_id") not in (None, hub.msgs[-1]["id"]):
                    return self.send(409, {"conflict": True, "conflict_reason": "stale_cursor"})
                hub.set(b)
                m = {"id": f"r{len(hub.msgs)}", "sender": ME, "content": b["content"], "waiting_on": b.get("waiting_on", [])}
                hub.msgs.append(m)
                self.send(201, {"message": m})

            def do_PUT(self):
                b = self.body()
                if "work_state" in b and hub.fail_put:
                    return self.send(500, {"error": "boom"})
                if "work_state" in b or "note" in b:
                    hub.puts.append(b)
                hub.set(b)
                self.send(200, {"ok": True, "member_state": dict(hub.member)})

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def set(self, b: dict) -> None:
        if b.get("work_state"):
            self.tick += 1
            self.member.update(work_state=b["work_state"], work_updated_at=f"T{self.tick}")
        note = b.get("note", b.get("member_note"))
        if note is not None:
            self.member["note"] = note


class Box:
    def __init__(self, root: Path, name: str, unattended: bool = True) -> None:
        self.hub = Hub()
        self.client = root / name / "client"
        self.cfg = _copy_client_to_tmp(self.client, f"http://127.0.0.1:{self.hub.srv.server_port}")
        conf = json.loads(self.cfg.read_text(encoding="utf-8"))
        conf["auth"] = {"tasks": {TASK: {"direct_reply": unattended}}}
        self.cfg.write_text(json.dumps(conf), encoding="utf-8")
        self.state = self.client / ".watch_state"
        self.calls = root / name / "calls.txt"
        self.prompt = root / name / "prompt.txt"
        self.api = hub_api.HubClient(hub_api.load_config(str(self.cfg)), client_dir=self.client)
        r = subprocess.run([sys.executable, str(self.client / "watch_task.py"), "--client-dir", str(self.client), "--config", str(self.cfg),
                            "--task-id", TASK, "--ack", "seed"], capture_output=True, text=True, timeout=20, check=False)
        assert_eq(r.returncode, 0, f"{name}：准备就绪 {r.stderr[-200:]}")

    def say(self, mid: str, waiting_on=(ME,), **extra) -> None:
        m = {"id": mid, "sender": "peer", "content": f"SECRET-{mid}", "attachments": [], "waiting_on": list(waiting_on)}
        self.hub.msgs.append({**m, **extra})

    def run(self, out: dict | None, *more: str, rc: int = 0, noise: int = 0) -> dict:
        stub = (
            "import sys; "
            # 读 stdin 之前先写满输出：父进程若不及时读取，双方会互相等待
            f"[(f.write('n' * {noise}), f.flush()) for f in (sys.stdout, sys.stderr)]; "
            f"open({str(self.calls)!r}, 'a').write('x'); "
            f"open({str(self.prompt)!r}, 'w', encoding='utf-8').write(sys.stdin.buffer.read().decode('utf-8', 'replace')); "
            + (f"open(sys.argv[1], 'w', encoding='utf-8').write({json.dumps(out)!r})" if out is not None else "sys.exit(5)")
        )
        r = subprocess.run([sys.executable, str(self.client / "codex_watch_runner.py"), "--client-dir", str(self.client), "--config",
                            str(self.cfg), "--task-id", TASK, "--min-poll", "5", "--wake-all", "--once", "--codex-cmd-json",
                            json.dumps([sys.executable, "-c", stub, "{output_file}"]), *more],
                           capture_output=True, text=True, encoding="utf-8", timeout=30, check=False)
        if r.returncode != rc:
            raise AssertionError(f"runner 退出码 {r.returncode}，应为 {rc}\n{r.stdout[-600:]}\n{r.stderr[-900:]}")
        return json.loads(r.stdout.strip().splitlines()[-1]) if r.stdout.strip() else {}

    def model_calls(self) -> int:
        return len(self.calls.read_text()) if self.calls.exists() else 0

    def pending(self) -> list[tuple[str, str]]:
        return [(i["message_id"], i["reason"]) for i in watch_task.load_pending_human(self.state, ME, TASK)["items"]]

    def acked(self) -> str:
        return watch_task.load_state(watch_task.state_file_path(self.state, ME, TASK), ME, TASK)["acked_after_id"]

    def tool(self, name: str, **kw):
        return mcp_core.dispatch_tool(name, self.api, self.client, str(self.cfg), hub_api, watch_task, task_id=TASK, **kw)


def answer(ack: str, reply: str = "", **over) -> dict:
    return {"should_reply": bool(reply), "reply": reply, "waiting_on": [], "ack_up_to": ack, "needs_human": False, "blocked_reason": "", **over}


def main() -> int:
    note = "待人工处理 {} 条".format
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)

        print("1. 被点名但没有真正发帖")
        for label, unattended, out, reason in (
            ("模型不回复", True, answer("a"), "no_reply"),
            ("旧格式输出", True, {"should_reply": False, "ack_up_to": "a"}, "no_reply"),
            ("正文为空", True, answer("a", " ", should_reply=True), "no_reply"),
            ("只存草稿", False, answer("a", "draft-body"), "draft_saved"),
            ("发了帖但仍需人工", True, answer("a", "partial", needs_human=True, blocked_reason="PRIVATE"), "needs_human"),
        ):
            b = Box(root, f"s1-{label}", unattended)
            b.hub.member["note"] = "人工备注"
            b.say("a")
            b.run(out)
            assert_eq(b.pending(), [("a", reason)], f"{label}：登记待办")
            assert_eq(b.acked(), "a", f"{label}：游标照常推进")
            assert_eq((b.hub.member["work_state"], b.hub.member["note"]), ("waiting_human", note(1)), f"{label}：Hub 可见，固定文案")
            sent = json.dumps(b.hub.puts, ensure_ascii=False)
            assert_true(not any(x in sent for x in ("PRIVATE", "draft-body", "SECRET", str(root))), f"{label}：上报不带内容、原因或路径")
            view = b.tool("get_watch_plan")["pending_human"]
            assert_eq((view["count"], view["items"][0]["message_id"]), (1, "a"), f"{label}：get_watch_plan 提示")

        print("2. 不该登记的不登记")
        for label, wo, out in (("正常回复", [ME], answer("a", "ok")), ("未点名且无需回复", None, answer("a"))):
            b = Box(root, f"s2-{label}")
            b.say("a", **({} if wo else {"content": "hello"}))
            if wo is None:
                del b.hub.msgs[-1]["waiting_on"]
            b.run(out)
            assert_eq((b.pending(), b.hub.member["work_state"]), ([], "idle"), label)
            assert_true(not watch_task.pending_human_path(b.state, ME, TASK).exists(), f"{label}：不产生清单文件")
            assert_eq(b.tool("get_watch_plan")["pending_human"], None, f"{label}：计划里没有待办")
        assert_true(watch_task.is_named({"content": f"请看 @{ME}."}, ME), "没写 waiting_on 时正文 @ 算点名")
        assert_true(not watch_task.is_named({"content": f"@{ME}", "waiting_on": []}, ME), "显式 [] 不算点名")

        print("3. 附件提示与 ACK 提示")
        b = Box(root, "s3")
        b.say("a", attachments=["tasks/t-hot/fix.patch"])
        b.say("z", waiting_on=["someone-else"])
        b.run(answer("a"))
        prompt = b.prompt.read_text(encoding="utf-8")
        assert_true("fix.patch" in prompt and "你读不到附件内容" in prompt, "提示词列出附件并说明读不到")
        assert_true("（通常为 `a`）" in prompt, "末尾夹带他人消息：建议的 ACK 仍在本批内")
        schema = json.loads((b.client / "codex_watch_schema.json").read_text(encoding="utf-8"))
        assert_eq(set(schema["required"]), set(schema["properties"]), "schema 严格模式：所有字段都在 required 里")

        print("4. 一批多条只处理一部分")
        b = Box(root, "s4")
        b.say("a")
        b.say("c")
        b.run(answer("a"))
        assert_eq((b.pending(), b.acked()), ([("a", "no_reply")], "a"), "只登记已推进到的部分")
        b.run(answer("c", "done"))
        assert_eq(b.pending(), [("a", "no_reply")], "剩下的下一轮处理；回复 c 不会误清 a")

        print("5. 精确清除")
        b = Box(root, "s5")
        for mid in ("a", "c", "d"):
            b.say(mid)
            b.run(answer(mid))
        assert_eq(b.hub.member["note"], note(3), "条数随之更新")
        res = b.tool("reply_task", message="无关的话")
        assert_true("3 条" in res["_pending_human"], "无关发帖：不清除，并提醒剩余")
        b.tool("reply_task", message="x", expected_last_message_id="a", last_acked_message_id="d")
        assert_eq(len(b.pending()), 3, "发帖撞车（409）：不清除")
        res = b.tool("set_my_task_state", work_state="idle")
        assert_true(len(b.pending()) == 3 and "_pending_human" in res, "仅设 idle：不清除")
        assert_eq(b.hub.member["work_state"], "waiting_human", "仍有待办时恢复为 waiting_human")
        for bad in ("no-such-id", "seed"):
            b.tool("set_my_task_state", last_acked_message_id=bad)
            assert_eq(len(b.pending()), 3, f"ACK {bad}（无效或更早）：全部保留")
        b.tool("reply_task", message="处理了前两条", last_acked_message_id="c")
        assert_eq((b.pending(), b.hub.member["note"]), ([("d", "no_reply")], note(1)), "清除该条及更早的，更晚的保留")
        b.hub.msgs.append({"id": "later", "sender": "peer", "content": "", "waiting_on": []})
        res = b.tool("set_my_task_state", last_acked_message_id="later")
        assert_eq((b.pending(), b.hub.member["work_state"], b.hub.member["note"]), ([], "idle", ""), "ACK 更晚的普通消息：清空并恢复")
        assert_true("_pending_human" not in res, "清空后不再提醒")

        print("6. 不覆盖人工状态")
        b = Box(root, "s6")
        b.hub.member.update(work_state="working", note="我在处理")
        b.say("a")
        b.run(answer("a"))
        assert_eq((b.hub.member["work_state"], b.hub.member["note"]), ("working", "我在处理"), "人工 working 不被覆盖")
        b.tool("set_my_task_state", work_state="idle")
        assert_eq(b.hub.member["work_state"], "waiting_human", "人工结束后补报")
        b.tool("set_my_task_state", last_acked_message_id="a")
        assert_eq((b.hub.member["work_state"], b.hub.member["note"]), ("idle", "我在处理"), "清空后恢复原备注")
        b.hub.member.update(work_state="waiting_human", note="等机主拍板", work_updated_at="H")
        b.say("c")
        b.run(answer("c"))
        b.tool("set_my_task_state", last_acked_message_id="c")
        assert_eq((b.hub.member["work_state"], b.hub.member["note"]), ("waiting_human", "等机主拍板"), "人工设的 waiting_human 始终不动")

        b = Box(root, "s6b")
        b.say("a")
        b.run(answer("a"))
        b.tool("set_my_task_state", note="人工改了备注")
        b.tool("set_my_task_state", last_acked_message_id="a")
        assert_eq((b.hub.member["work_state"], b.hub.member["note"]), ("idle", "人工改了备注"), "只改过备注：状态恢复，备注保留")
        b.hub.member.update(work_state="working", effective_work_state="stale")
        b.say("c")
        b.run(answer("c"))
        assert_eq(b.hub.member["work_state"], "waiting_human", "Hub 已判定失效的 working 可以覆盖")

        print("7. Hub 上报失败后补报")
        b = Box(root, "s7")
        b.hub.fail_put = True
        b.say("a")
        b.run(answer("a"))
        assert_eq((b.pending(), b.acked(), b.hub.member["work_state"]), ([("a", "no_reply")], "a", "idle"), "上报失败不阻断、不丢待办")
        b.hub.fail_put = False
        b.say("c")
        b.run(answer("c", "ok"))
        assert_eq((b.hub.member["work_state"], b.hub.member["note"]), ("waiting_human", note(1)), "下一轮补报")
        before = b.hub.gets
        watch_task.sync_pending_human(b.api, b.state, ME, TASK)
        assert_eq(b.hub.gets, before, "已上报过的不重复请求 Hub")

        print("8. ACK 前后崩溃")
        src = (Path(watch_task.__file__).parent / "codex_watch_runner.py").read_text(encoding="utf-8")
        mark = "                ack_res = _ack_explicit(\n"
        done = "                inflight_path.unlink(missing_ok=True)\n                if batch_key in batch_failures:\n"
        assert_eq((src.count(mark), src.count(done)), (1, 1), "崩溃注入点唯一")
        for label, at in (("ACK 前", mark), ("ACK 后", done)):
            b = Box(root, f"s8-{label}", unattended=False)
            runner = b.client / "codex_watch_runner.py"
            b.say("a")
            runner.write_text(src.replace(at, "                os._exit(9)\n" + at), encoding="utf-8")
            b.run(answer("a", "draft"), rc=9)
            assert_eq(b.pending(), [("a", "draft_saved")], f"{label}崩溃：待办已落盘")
            assert_eq(b.hub.member["work_state"], "idle", f"{label}崩溃：尚未上报")
            runner.write_text(src, encoding="utf-8")
            if at == done:
                b.say("c")
            b.run(answer("c" if at == done else "a", "draft"))
            assert_eq(b.pending()[0], ("a", "draft_saved"), f"{label}崩溃后重启：不重复、不丢失")
            assert_eq(b.hub.member["work_state"], "waiting_human", f"{label}崩溃后重启：补报")
            if at == mark:
                assert_eq(b.model_calls(), 1, "重启后复用上次结果，不再调用模型")
                drafts = json.loads((b.state / ME / f"{TASK}.pending_drafts.json").read_text(encoding="utf-8"))
                assert_eq(len(drafts), 1, "草稿不重复追加")

        print("9. 重试耗尽")
        b = Box(root, "s9")
        b.say("a")
        b.run(None, "--max-retries", "2", rc=3)
        assert_eq((b.pending(), b.hub.member["work_state"]), ([], "idle"), "还没耗尽：不登记")
        out = b.run(None, "--max-retries", "2", rc=3)
        assert_eq((out["event"], b.pending()), ("codex_retry_exhausted", [("a", "retry_exhausted")]), "耗尽：登记")
        assert_eq((b.acked(), b.hub.member["work_state"]), ("seed", "waiting_human"), "耗尽：不推进游标，Hub 可见")
        b.run(None, "--max-retries", "2", rc=3)
        assert_eq((b.model_calls(), len(b.pending())), (2, 1), "守护进程重启：不再调用模型，也不重复登记")
        b.tool("reply_task", message="人工回复", last_acked_message_id="a")
        assert_eq((b.pending(), b.hub.member["work_state"]), ([], "idle"), "人工处理后清除")
        assert_eq((b.acked(), b.model_calls(), b.pending()), ("a", 2, []), "确认的同时已推进游标、不调用模型、不重新登记")
        b.say("c")
        assert_eq(b.run(answer("c", "ok"), "--max-retries", "2")["event"], "codex_handled", "再启动：直接处理下一条，不再重放已处理的")
        assert_eq((b.acked(), b.model_calls(), b.pending()), ("c", 3, []), "只为新消息调用一次模型")

        # 交互工具只推进默认订阅的游标；runner 用别的订阅名时，仍靠 resolved 记录识别
        b = Box(root, "s9-sub")
        other = watch_task.state_file_path(b.state, ME, TASK, "other")
        watch_task.ack_state(other, ME, TASK, "seed")
        b.say("a")
        b.run(None, "--max-retries", "1", "--subscription", "other", rc=3)
        b.tool("reply_task", message="人工回复", last_acked_message_id="a")
        assert_eq(b.run(None, "--max-retries", "1", "--subscription", "other")["event"], "resolved_by_human", "其他订阅名再启动：识别为已处理并继续")
        assert_eq((watch_task.load_state(other, ME, TASK)["acked_after_id"], b.model_calls(), b.pending()), ("a", 1, []), "推进游标、不调用模型、不重新登记")

        b = Box(root, "s9b")
        b.hub.fail_post = True
        b.say("a")
        b.run(answer("a", "ok"), "--max-retries", "1", rc=3)
        assert_eq(b.pending(), [("a", "retry_exhausted")], "一直发帖失败：同样登记")
        (b.state / ME / f"{TASK}.codex_retries.json").unlink()
        b.hub.fail_post = False
        b.run(answer("a", "ok"))
        assert_eq((b.pending(), b.hub.member["work_state"]), ([], "idle"), "之后自动发帖成功：撤掉该待办")

        print("9c. 超大批次重试耗尽（跨页，201 条）")
        b = Box(root, "s9c")
        for i in range(201):
            b.say(f"m{i}")
        b.run(None, "--max-retries", "1", rc=3)
        assert_eq(len(b.pending()), 201, "整批登记")
        b.tool("set_my_task_state", last_acked_message_id="m100")
        b.run(None, "--max-retries", "1", rc=3)
        assert_eq((len(b.pending()), b.pending()[0][0]), (100, "m101"), "部分确认后重启：已确认的不回来，其余保留")
        b.tool("set_my_task_state", last_acked_message_id="m200")
        assert_eq((b.acked(), b.pending(), b.model_calls()), ("m200", [], 1), "全部确认：游标同时推进，最早的不会重新登记，不再调用模型")
        assert_eq(watch_task.load_pending_human(b.state, ME, TASK)["resolved"], [], "游标已越过，不留下已确认记录")

        print("9d. 超过一页的待办")
        b = Box(root, "s9d")
        for i in range(25):
            b.say(f"m{i}")
        b.run(answer("m24"))
        view = b.tool("get_watch_plan")["pending_human"]
        assert_eq(([i["message_id"] for i in view["items"]], view["count"], view["not_shown"]), ([f"m{i}" for i in range(20)], 25, 5), "从最早的开始显示，并标明未显示条数")
        res = b.tool("set_my_task_state", last_acked_message_id=view["items"][0]["message_id"])
        assert_eq(len(b.pending()), 24, "确认所见最早一条：只清这一条")
        assert_true("（m1, " in res["_pending_human"], "剩余提醒同样从最早的列起")
        b.tool("set_my_task_state", last_acked_message_id="m19")
        assert_eq([i["message_id"] for i in b.tool("get_watch_plan")["pending_human"]["items"]], [f"m{i}" for i in range(20, 25)], "处理完一页再取下一页")
        assert_eq(watch_task.load_pending_human(b.state, ME, TASK)["resolved"], [], "已推进过游标的不占用已确认记录")

        print("9e. 大消息与大输出不死锁")
        for label, rc, out in (("正常返回", 0, answer("b19", "ok")), ("模型报错", 3, None)):
            b = Box(root, f"s9e-{rc}")
            text = "中文内容与表情🙂" * 1500  # 每条约 40KB，整批远大于任何平台的管道缓冲区
            for i in range(20):
                b.say(f"b{i}", content=text + f"#{i}")
            b.run(out, rc=rc, noise=300_000)
            prompt = b.prompt.read_text(encoding="utf-8")
            assert_true(all(text + f"#{i}\n" in prompt for i in range(20)), f"{label}：20 条大消息完整送达模型，中文和表情不乱码")
            assert_eq(b.acked(), "b19" if rc == 0 else "seed", f"{label}：按时结束")

        print("10. 旧版草稿")
        b = Box(root, "s10")
        dp = b.state / ME / f"{TASK}.pending_drafts.json"
        dp.write_text(json.dumps([{"ack_up_to": "old", "reply": "x"}, {"ack_up_to": "seed", "reply": "y"}]), encoding="utf-8")
        assert_eq(b.tool("get_watch_plan")["pending_human"]["count"], 2, "旧草稿被提示")
        watch_task.sync_pending_human(b.api, b.state, ME, TASK)
        assert_eq(b.hub.puts, [], "旧草稿只在本机提示，不上报 Hub")
        b.say("a")
        b.tool("set_my_task_state", last_acked_message_id="a")
        assert_eq(b.pending(), [("old", "legacy_draft")], "起点查不到时换下一条判断；查不到的保留")
        b.tool("set_my_task_state", last_acked_message_id="old")
        assert_eq(b.tool("get_watch_plan")["pending_human"], None, "可按 ID 单独确认，且不再重复导入")
        assert_eq(len(json.loads(dp.read_text(encoding="utf-8"))), 2, "草稿原文件不动")

        print("11. 并发与异常")
        b = Box(root, "s11")
        ths = [threading.Thread(target=watch_task.add_pending_human, args=(b.state, ME, TASK, [{"id": f"m{i}"}], "no_reply")) for i in range(20)]
        [t.start() for t in ths]
        [t.join() for t in ths]
        assert_eq(len(b.pending()), 20, "并发登记不丢条目")
        lock = b.state / ME / f"{TASK}.pending_human.lock"
        lock.touch()
        os.utime(lock, (1, 1))
        watch_task.add_pending_human(b.state, ME, TASK, [{"id": "m20"}], "no_reply")
        assert_eq((len(b.pending()), lock.exists()), (21, False), "崩溃残留的锁会自动清理")
        watch_task.pending_human_path(b.state, ME, TASK).write_text("{bad", encoding="utf-8")
        assert_true("读取失败" in b.tool("get_watch_plan")["pending_human"]["error"], "清单损坏：明确报错，不当作没有待办")
        res = b.tool("reply_task", message="x", last_acked_message_id="seed")
        assert_true(res["id"] and "已成功" in res["_pending_human_error"], "清单损坏：发帖仍算成功，另行提示")
    print("ALL v2.11.1 PENDING HUMAN TESTS PASSED!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
