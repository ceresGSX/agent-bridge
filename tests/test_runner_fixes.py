"""
无人值守 runner 与点名判断的回归测试。全部离线。

    python tests/test_runner_fixes.py
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "client"))

import mcp_core  # noqa: E402
import watch_task  # noqa: E402


def assert_eq(got, want, label: str) -> None:
    if got != want:
        raise AssertionError(f"[FAIL] {label}: got={got!r}, want={want!r}")
    print(f"  [PASS] {label}")


def mentions() -> None:
    print("1. 点名判断只有一套规则")

    class Hub:
        agent_id = "someone"
        config: dict = {}

        def post_message(self, **kw):
            return {"id": "m"}

    me = "hpc-cc"
    for text, named, others in (
        (f"@{me} 看一下", True, False),
        (f"请看 @{me}.", True, False),
        (f"（@{me}）", True, False),
        (f"@{me}-2 看一下", False, True),
        ("@all 开会", True, True),
        ("联系 me@hpc-cc 或 a.b@example.org", False, False),
        ("升级 @types/node 和 @hpc-cc/core", False, False),
        ("没有点名", False, False),
    ):
        msg = {"id": "m", "sender": "peer", "content": text}
        assert_eq(watch_task.is_named(msg, me), named, f"待办：{text}")
        want = (True, "at_mention") if named else (False, "mentioned_others_only") if others else (True, "untargeted_message")
        assert_eq(watch_task.should_wake_for_message(msg, me), want, f"唤醒：{text}")
        warned = "_warning" in mcp_core.dispatch_tool("reply_task", Hub(), Path("."), "", None, watch_task, task_id="t", message=text, waiting_on=[])
        assert_eq(warned, named or others, f"发帖提醒：{text}")


def main() -> int:
    print("=== runner 与点名判断 ===")
    mentions()
    print("ALL RUNNER TESTS PASSED!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
