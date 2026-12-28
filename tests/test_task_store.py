"""
本地任务状态（client/task_store.py）的测试。全部离线。

    python tests/test_task_store.py
"""

from __future__ import annotations

import ast
import sys
import tempfile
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


def main() -> int:
    print("=== 本地任务状态 ===")
    with tempfile.TemporaryDirectory() as tmp:
        old_names(Path(tmp))
        single_owner()
    print("ALL TASK STORE TESTS PASSED!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
