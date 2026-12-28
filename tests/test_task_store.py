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
from client_box import CLIENT_DIR, Box, assert_eq, assert_true  # noqa: E402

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
import sys, time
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
print("got" if ok else "busy", flush=True)
sys.stdin.read()
"""


def lock_worker(d: Path, who: str, start: float = 0, client: Path = CLIENT_DIR, module: str = "task_store") -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-B", "-c", LOCK_WORKER.format(module=module), str(client), str(d), who, str(start)],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)


def finish(procs: list[subprocess.Popen], kill: bool = False) -> None:
    for p in procs:
        if kill:
            p.kill()
        p.stdin.close()
        p.wait(timeout=10)
        p.stdout.close()


def locks(tmp: Path) -> None:
    print("3. 防重锁")
    for who, name in (("watcher", "t.lock"), ("runner", "t.codex_runner.lock")):
        d = tmp / f"lock-{who}"
        legacy = d / "a" / name
        legacy.parent.mkdir(parents=True)
        legacy.write_text(json.dumps({"pid": 2**22 + 12345, "watch_until": ""}), encoding="utf-8")
        start = time.time() + 1.0
        procs = [lock_worker(d, f"{who}-{i}", start) for i in range(6)]
        got = [p.stdout.readline().strip() for p in procs]
        assert_eq(got.count("got"), 1, f"{who}：6 个进程同时接手一把失效锁，只有一个成功")
        assert_eq(json.loads(legacy.read_text(encoding="utf-8"))["pid"], procs[got.index("got")].pid, f"{who}：旧锁文件写明持有者，v2.11.1 的进程也看得到")
        finish(procs, kill=True)
        p = lock_worker(d, f"{who}-next")
        assert_eq(p.stdout.readline().strip(), "got", f"{who}：持有者被强杀后立即可以接手")
        finish([p])
        # PID 被系统分给了别的进程：旧锁文件里的进程活着，但它并不持有锁
        info = {**json.loads(legacy.read_text(encoding="utf-8")), "pid": os.getpid()}
        legacy.write_text(json.dumps(info), encoding="utf-8")
        p = lock_worker(d, f"{who}-reuse")
        assert_eq(p.stdout.readline().strip(), "got", f"{who}：PID 被别的程序复用也不会一直占着")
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
        assert_eq(a.stdout.readline().strip(), "got", f"{'v2.11.1' if first == old else '新版'} 先启动")
        b = lock_worker(d, "watcher-2", client=second, module="watch_task")
        assert_eq(b.stdout.readline().strip(), "busy", "另一个版本不会重复监听")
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


def main() -> int:
    print("=== 本地任务状态 ===")
    with tempfile.TemporaryDirectory() as tmp:
        old_names(Path(tmp))
        single_owner()
        locks(Path(tmp))
        locks_with_old_version(Path(tmp))
        why = real_hub.unavailable()
        if why:
            print(f"  [跳过] 其余部分需要真实 Hub：{why}")
            print("PARTLY SKIPPED: 只运行了不需要 Hub 的部分")
            return 0
        with real_hub.RealHub() as hub:
            recovery(Path(tmp), hub)
        if not real_hub.baseline_unavailable():
            recovery_from_bad_position(Path(tmp))
    print("ALL TASK STORE TESTS PASSED!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
