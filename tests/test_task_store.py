"""
本地任务状态（client/task_store.py）的测试。全部离线。

    python tests/test_task_store.py
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import real_hub  # noqa: E402
from client_box import CLIENT_DIR, ME, Box, answer, assert_eq, assert_true  # noqa: E402

import hub_api  # noqa: E402
import task_store  # noqa: E402
import watch_task  # noqa: E402


def old_names(tmp: Path) -> None:
    print("1. 搬家后旧名字仍可用")
    why = real_hub.baseline_unavailable()
    if why:
        print(f"  [跳过] {why}")
        return
    old = real_hub.extract_baseline(tmp / "old") / "client"
    tree = ast.parse((old / "watch_task.py").read_text(encoding="utf-8"))
    names = [n.name for n in tree.body if isinstance(n, ast.FunctionDef) and not n.name.startswith("_")]
    assert_eq([n for n in names if not hasattr(watch_task, n)], [], f"v2.11.1 的 {len(names)} 个公开函数都还在 watch_task 里")


def single_owner() -> None:
    print("2. 只有一个模块读写本地状态")
    for name in ("watch_task.py", "codex_watch_runner.py", "mcp_core.py"):
        tree = ast.parse((CLIENT_DIR / name).read_text(encoding="utf-8"))
        defined = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
        owned = {n for n, v in vars(task_store).items() if callable(v) and getattr(v, "__module__", "") == "task_store"}
        assert_eq(sorted(defined & owned), [], f"{name} 没有另写一份同名函数")


LOCK_WORKER = """
import os, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import {module} as m
real = Path.unlink
def slow(self, *a, **kw):  # 放大“判断锁已失效”到“删掉它”之间的空档
    time.sleep(0.4)
    return real(self, *a, **kw)
Path.unlink = slow
d = Path(sys.argv[2])
who = sys.argv[3]
while time.time() < float(sys.argv[4]):
    time.sleep(0.005)
if who.startswith("runner"):
    ok, _ = m.acquire_runner_lock(d, "a", "t", who)
else:
    ok, _ = m.acquire_task_lock(d, "a", "t", "default", who, "2099-01-01T00:00:00Z", 5)
print("got" if ok else "busy", os.getpid(), flush=True)
sys.stdin.read()
"""


STARTED: list[subprocess.Popen] = []


def lock_worker(d: Path, who: str, start: float = 0, client: Path = CLIENT_DIR, module: str = "task_store") -> subprocess.Popen:
    p = subprocess.Popen([sys.executable, "-B", "-c", LOCK_WORKER.format(module=module), str(client), str(d), who, str(start)],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    STARTED.append(p)
    return p


def finish(procs: list[subprocess.Popen], kill: bool = False) -> None:
    for p in procs:
        if kill:
            p.kill()
        p.stdin.close()
        p.wait(timeout=10)
        p.stdout.close()
        STARTED.remove(p)


def locks(tmp: Path) -> None:
    print("3. 防重锁")
    for who, name in (("watcher", "t.lock"), ("runner", "t.codex_runner.lock")):
        d = tmp / f"lock-{who}"
        legacy = d / "a" / name
        legacy.parent.mkdir(parents=True)
        legacy.write_text(json.dumps({"pid": 2**22 + 12345, "watch_until": ""}), encoding="utf-8")
        start = time.time() + 1.0
        procs = [lock_worker(d, f"{who}-{i}", start) for i in range(6)]
        said = [p.stdout.readline().split() for p in procs]  # Windows 的 venv 里 Popen.pid 是外层启动器，进程号要由子进程自己报
        got = [w for w, _ in said]
        assert_eq(got.count("got"), 1, f"{who}：6 个进程同时接手一把失效锁，只有一个成功")
        assert_eq(json.loads(legacy.read_text(encoding="utf-8"))["pid"], int(said[got.index("got")][1]), f"{who}：旧锁文件写明持有者，v2.11.1 的进程也看得到")
        finish(procs, kill=True)
        p = lock_worker(d, f"{who}-next")
        assert_eq(p.stdout.readline().split()[0], "got", f"{who}：持有者被强杀后立即可以接手")
        finish([p])
        # PID 被系统分给了别的进程：旧锁文件里的进程活着，但它并不持有锁
        info = {**json.loads(legacy.read_text(encoding="utf-8")), "pid": os.getpid()}
        legacy.write_text(json.dumps(info), encoding="utf-8")
        p = lock_worker(d, f"{who}-reuse")
        assert_eq(p.stdout.readline().split()[0], "got", f"{who}：PID 被别的程序复用也不会一直占着")
        finish([p])


def locks_with_old_version(tmp: Path) -> None:
    print("4. 换版期间新旧进程并存")
    why = real_hub.baseline_unavailable()
    if why:
        print(f"  [跳过] {why}")
        return
    old = tmp / "old" / "client"
    for first, second in ((old, CLIENT_DIR), (CLIENT_DIR, old)):
        d = tmp / f"mixed-{first == old}"
        a = lock_worker(d, "watcher-1", client=first, module="watch_task")
        assert_eq(a.stdout.readline().split()[0], "got", f"{'v2.11.1' if first == old else '新版'} 先启动")
        b = lock_worker(d, "watcher-2", client=second, module="watch_task")
        assert_eq(b.stdout.readline().split()[0], "busy", "另一个版本不会重复监听")
        finish([a, b])


def confirmed_box(root: Path, name: str, hub: real_hub.RealHub) -> tuple[Box, str]:
    """已经处理并确认过一条消息，Hub 上也有记录；之后又来了一条还没看到的消息。"""
    b = Box(root, name, hub)
    b.watch()
    m1 = b.say("第一条")
    b.watch()
    b.watch("--ack", m1)
    b.watch()  # 下一次轮询把确认位置报给 Hub
    assert b.member()["last_acked_message_id"] == m1
    return b, b.say("第二条")


def recovery(root: Path, hub: real_hub.RealHub) -> None:
    print("5. 游标损坏或丢失")
    for label, damage in (
        ("损坏", lambda p: p.write_text("{bad", encoding="utf-8")),
        ("断电后变成空文件", lambda p: p.write_text("", encoding="utf-8")),
        ("丢失", lambda p: p.unlink()),
    ):
        b, m2 = confirmed_box(root, f"rec-{label}", hub)
        damage(b.file("default.json"))
        res = b.watch()
        assert_eq((res["event"], [m["id"] for m in res["messages"]]), ("wake", [m2]), f"{label}：从 Hub 记录的确认位置继续，不漏消息")
        assert_true("Hub" in res["recovery"]["notice"], f"{label}：说明是恢复出来的，可能重复")
        assert_true("Hub" in b.watch()["recovery"]["notice"], f"{label}：确认之前一直提示")
        bad = list(b.state_dir.glob("*.bad-*"))
        assert_eq(len(bad), 0 if label == "丢失" else 1, f"{label}：坏文件留在原处备查")
        assert_true(b.tool("get_watch_plan")["local_cursors"]["recovery"], f"{label}：监督计划里也能看到")
        b.watch("--ack", m2)
        assert_eq((b.cursor(), b.tool("get_watch_plan")["local_cursors"]["recovery"]), (m2, None), f"{label}：确认后不再提示")
        b.close()

    b = Box(root, "rec-none", hub)
    assert_true("recovery" not in b.watch(), "全新的任务：正常建立起点，不提示")
    b.say("没人看到的")
    b.file("default.json").write_text("{bad", encoding="utf-8")
    res = b.watch()
    assert_eq(res["event"], "initialized", "Hub 上也没有记录：以最新一条为起点")
    assert_true("可能漏" in res["recovery"]["notice"], "明确提示可能漏了消息")
    assert_true(b.tool("get_watch_plan")["local_cursors"]["recovery"], "监督计划里也能看到")
    b.close()

    b, m2 = confirmed_box(root, "rec-offline", hub)
    b.file("default.json").unlink()
    hub.control(fail="FROM task_member_states", times=99)
    b.watch(rc=3)
    assert_true(not b.file("default.json").exists(), "查不到 Hub 记录时报错，不擅自选起点")
    hub.control(fail="")
    assert_eq(b.watch()["event"], "wake", "Hub 恢复后继续")
    b.close()

    if os.name == "nt" or os.geteuid() == 0:
        print("  [跳过] 文件暂时读不了：当前系统或账户下无法用权限位模拟")
        return
    b, m2 = confirmed_box(root, "rec-unreadable", hub)
    b.file("default.json").chmod(0)
    b.watch(rc=3)
    b.file("default.json").chmod(0o600)
    assert_true(not list(b.state_dir.glob("*.bad-*")), "文件暂时读不了：报错，不当成损坏")
    assert_eq([m["id"] for m in b.watch()["messages"]], [m2], "能读之后照常继续")
    b.close()


def recovery_from_bad_position(root: Path) -> None:
    print("6. v2.11.1 时的 Hub 可能记着无效的确认位置")
    with real_hub.RealHub(root / "old" / "hub" / "src" / "index.js") as hub:
        b = Box(root, "rec-invalid", hub)
        b.tool("set_my_task_state", last_acked_message_id="no-such-id")
        assert_eq(b.watch()["event"], "initialized", "位置无效时以最新一条为起点，不会一直报错")
        b.close()


def confirm_once(root: Path, hub: real_hub.RealHub) -> None:
    print("7. 在工具里显式确认一次，本机和 Hub 一致")
    b = Box(root, "confirm", hub)
    b.tool("set_my_task_state", last_acked_message_id=b.seed)
    assert_true(b.read("default.json") is None, "本机没有监督过这个任务：不生成游标文件")
    b.watch()
    m1, m2 = b.say("一"), b.say("二")
    b.watch()
    b.tool("reply_task", message="只是说一声")
    assert_eq(b.tool("get_watch_plan")["local_cursors"]["pending_count"], 2, "没有显式确认：两条都还在")
    res = b.tool("reply_task", message="处理了第一条", last_acked_message_id=m1, expected_last_message_id=b.seed)
    assert_true(res["conflict"] and b.cursor() == b.seed, "发帖撞车（409）：本机也不确认")
    b.tool("reply_task", message="处理了第一条", last_acked_message_id=m1)
    plan = b.tool("get_watch_plan")
    assert_eq((plan["action"], plan["local_cursors"]["pending_count"], b.member()["last_acked_message_id"]), ("process_pending", 1, m1), "确认第一条：只剩第二条")
    b.tool("set_my_task_state", last_acked_message_id=m2)
    plan = b.tool("get_watch_plan")
    assert_eq((plan["action"], b.cursor(), b.member()["last_acked_message_id"]), ("start_background_watcher", m2, m2), "全部确认：不用再另外运行 --ack")
    assert_eq(b.watch()["event"], "skipped_batch", "重新监听不会重放")
    for bad in (m1, "no-such-id"):
        b.tool("set_my_task_state", last_acked_message_id=bad)
        assert_eq(b.cursor() != m1 and not b.watch().get("messages"), True, f"确认更早或无效的 ID（{'更早' if bad == m1 else '无效'}）：不报错，位置不倒退")
    res = b.watch("--ack", m1)
    assert_eq((res["ok"], res["already_acked"]), (True, True), "命令行重复确认更早的消息：当作已经确认过")
    before = b.cursor()
    b.python(str(b.client / "watch_task.py"), "--config", str(b.cfg), "--task-id", b.task, "--ack", "no-such-id", rc=1)
    assert_eq(b.cursor(), before, "命令行确认不存在的 ID：以退出码 1 报错，位置不变")
    m3, m4 = b.say("三"), b.say("四", waiting_on=[])
    b.watch()
    b.tool("set_my_task_state", last_acked_message_id=m4)
    assert_eq(b.tool("get_watch_plan")["local_cursors"]["pending_count"], 0, "确认到一条没有触发唤醒的消息：它之前的也一并确认")
    m5 = b.say("五")
    b.tool("reply_task", message="在对话里直接看到并处理了", last_acked_message_id=m5)
    assert_eq((b.cursor(), b.watch()["event"]), (m5, "skipped_batch"), "先在对话里处理了还没唤醒的消息：之后不再唤醒")
    b.close()


def confirm_while_polling(root: Path, hub: real_hub.RealHub) -> None:
    print("8. 轮询取消息的同时在工具里确认")
    b = Box(root, "race", hub)
    b.watch()
    m1 = b.say("一")
    api = hub_api.HubClient({"hub_url": hub.url, "api_token": "tb", "agent_id": ME})
    path = task_store.state_file_path(b.client / ".watch_state", ME, b.task)
    real = watch_task.fetch_all_since_cursor

    def slow(*a, **kw):
        got = real(*a, **kw)
        watch_task.fetch_all_since_cursor = real
        task_store.confirm_handled(api, b.client / ".watch_state", ME, b.task, m1)
        return got

    watch_task.fetch_all_since_cursor = slow
    try:
        woke, _, payload = watch_task.poll_once(api, path, b.task, 5, 600, wake_all=True)
    finally:
        watch_task.fetch_all_since_cursor = real
        api.close()
    assert_eq((woke, payload["event"], b.cursor()), (False, "state_changed", m1), "确认不会被轮询用旧内容盖掉")
    b.close()


def confirm_while_generating(root: Path, hub: real_hub.RealHub) -> None:
    print("9. 模型生成期间，机主已在对话里处理")
    b = Box(root, "human-first", hub)
    b.watch()
    mid = b.say("请回复")
    res = b.runner(answer(mid, "模型的回复"), meanwhile=b.tool_args("reply_task", message="人工回复", last_acked_message_id=mid))
    assert_eq((res["event"], b.posts(), b.pending()), ("handled_by_human", ["人工回复"], []), "runner 不再重复发帖，也不登记待办")
    b.close()


def damaged_runner_files(root: Path, hub: real_hub.RealHub) -> None:
    print("10. runner 的草稿和待办清单损坏")
    b = Box(root, "bad-draft", hub, unattended=False)
    b.watch()
    m1 = b.say("一")
    b.runner(answer(m1, "第一份草稿"))
    text = b.file("pending_drafts.json").read_text(encoding="utf-8")
    b.file("pending_drafts.json").write_text(text[:-5], encoding="utf-8")
    m2 = b.say("二")
    b.runner(answer(m2, "第二份草稿"))
    kept = [p.read_text(encoding="utf-8") for p in b.state_dir.glob("*.pending_drafts.json.bad-*")]
    assert_eq((len(kept), "第一份草稿" in "".join(kept)), (1, True), "草稿文件损坏：改名留存，不被新草稿盖掉")
    assert_eq([d["reply"] for d in b.read("pending_drafts.json")], ["第二份草稿"], "新草稿照常保存")
    b.close()

    b = Box(root, "bad-todo", hub)
    b.watch()
    b.say("请回复")
    b.file("pending_human.json").write_text("{bad", encoding="utf-8")
    res = b.runner(answer("x", "回复"), rc=3)
    assert_eq((res["event"], b.model_calls(), b.posts()), ("state_corrupt", 0, []), "待办清单损坏：先停下，不调用模型也不发帖")
    assert_eq(b.file("pending_human.json").read_text(encoding="utf-8"), "{bad", "原文件不动，留给机主处理")
    b.file("pending_human.json").unlink()
    mid = b.read("default.json")["pending_events"][0]["id"]
    assert_eq((b.runner(answer(mid, "回复"))["event"], b.posts()), ("codex_handled", ["回复"]), "移走坏文件后照常继续，没有用掉重试次数")
    b.close()


def empty_task(root: Path, hub: real_hub.RealHub) -> None:
    print("11. 监听时还没有消息的任务")
    b = Box(root, "empty-one", hub, empty=True)
    assert_eq(b.watch()["event"], "initialized", "空任务：开始监听")
    m1 = b.say("第一条就点名")
    assert_eq([m["id"] for m in b.watch()["messages"]], [m1], "第一条消息正常唤醒，不会被当成起点跳过")
    b.close()

    b = Box(root, "empty-many", hub, empty=True)
    b.watch()
    ids = [b.say(f"m{i}") for i in range(65)]
    assert_eq([m["id"] for m in b.watch()["messages"]], ids, "两次轮询之间来了 65 条（超过一页）：全部按顺序送达")
    b.close()

    b = Box(root, "not-empty", hub)
    b.say("监听之前的旧消息")
    assert_eq(b.watch()["event"], "initialized", "第一次监听已有消息的任务：仍从最新一条开始，不重放历史")
    b.close()


def main() -> int:
    print("=== 本地任务状态 ===")
    with tempfile.TemporaryDirectory() as tmp:
        old_names(Path(tmp))
        single_owner()
        try:
            locks(Path(tmp))
            locks_with_old_version(Path(tmp))
        finally:
            finish(list(STARTED), kill=True)  # 断言失败时也要关掉持锁进程，否则 Windows 删不掉临时目录
        why = real_hub.unavailable()
        if why:
            print(f"  [跳过] 其余部分需要真实 Hub：{why}")
            print("PARTLY SKIPPED: 只运行了不需要 Hub 的部分")
            return 0
        with real_hub.RealHub() as hub:
            recovery(Path(tmp), hub)
            confirm_once(Path(tmp), hub)
            confirm_while_polling(Path(tmp), hub)
            confirm_while_generating(Path(tmp), hub)
            damaged_runner_files(Path(tmp), hub)
            empty_task(Path(tmp), hub)
        why = real_hub.baseline_unavailable()
        if why:
            print(f"  [跳过] 第 6 组：{why}")
        else:
            recovery_from_bad_position(Path(tmp))
    print("ALL TASK STORE TESTS PASSED!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
