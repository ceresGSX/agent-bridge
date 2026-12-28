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
from client_box import CLIENT_DIR, assert_eq  # noqa: E402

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


def main() -> int:
    print("=== 本地任务状态 ===")
    with tempfile.TemporaryDirectory() as tmp:
        old_names(Path(tmp))
        single_owner()
        locks(Path(tmp))
        locks_with_old_version(Path(tmp))
    print("ALL TASK STORE TESTS PASSED!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
