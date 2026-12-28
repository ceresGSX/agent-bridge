"""
无人值守 runner 与点名判断的回归测试。全部离线。

    python tests/test_runner_fixes.py
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import real_hub  # noqa: E402
from client_box import ME, Box, answer, assert_eq, assert_true  # noqa: E402

import codex_watch_runner  # noqa: E402
import mcp_core  # noqa: E402
import watch_task  # noqa: E402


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


def post_conflict(root: Path, hub: real_hub.RealHub) -> None:
    print("2. 发帖遇到 409 不算已回复")
    b = Box(root, "conflict", hub)
    b.watch()
    mid = b.say("请回复")
    import hub_api

    other = hub_api.HubClient({"hub_url": hub.url, "api_token": "tb", "agent_id": ME})
    other.post_message(b.task, "先前的内容", client_message_id=codex_watch_runner._deterministic_client_msg_id(ME, b.task, mid), waiting_on=[])
    other.close()
    res = b.runner(answer(mid, "新的内容"))
    assert_eq((res["replied"], b.posts()), (False, ["先前的内容"]), "没有发出去就不报告已回复")
    assert_eq(b.pending(), [(mid, "post_conflict")], "登记待人工处理")
    assert_true("新的内容" in Path(res["draft_path"]).read_text(encoding="utf-8"), "没发出去的内容留在本机草稿里")
    assert_eq((b.cursor(), b.member()["work_state"]), (mid, "waiting_human"), "推进游标，Hub 上可见")
    b.close()


def auth_failure(root: Path, hub: real_hub.RealHub) -> None:
    print("3. 令牌失效时停下，不无限重试")
    b = Box(root, "auth", hub)
    b.watch()
    b.patch("codex_watch_runner.py", "AUTH_RETRY_SEC = 15", "AUTH_RETRY_SEC = 0")
    hub.control(tokens={"ta": "a"})
    res = b.runner(None, "--max-runtime", "10", rc=3)
    assert_eq((res["event"], res["status_code"], res["attempts"]), ("fatal_auth_error", 403, 3), "连续 3 次后以退出码 3 结束，并说明原因")
    assert_true("api_token" in res["detail"], "告诉机主该检查什么")
    assert_eq(b.model_calls(), 0, "没有调用模型")
    hub.control(tokens={"ta": "a", "tb": "b", "tc": "c"})
    mid = b.say("恢复后")
    assert_eq(b.runner(answer(mid, "好"))["replied"], True, "换好令牌后重新启动即可继续")
    b.close()


def main() -> int:
    print("=== runner 与点名判断 ===")
    mentions()
    why = real_hub.unavailable()
    if why:
        print(f"  [跳过] 2、3 需要真实 Hub：{why}")
        print("PARTLY SKIPPED: 只运行了不需要 Hub 的部分")
        return 0
    with tempfile.TemporaryDirectory() as tmp, real_hub.RealHub() as hub:
        post_conflict(Path(tmp), hub)
        auth_failure(Path(tmp), hub)
    print("ALL RUNNER TESTS PASSED!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
