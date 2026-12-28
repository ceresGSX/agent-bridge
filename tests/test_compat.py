"""
新旧版本混用、换版与退回、中途强杀。

旧版客户端和旧版 Hub 都取自 v2.11.1 基线提交；Hub 是本机 Node 运行的真实 Worker 源码；换版用 activate.py。
运行：python tests/test_compat.py
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import real_hub  # noqa: E402
from client_box import CLIENT_DIR, Box, answer, assert_eq, assert_true  # noqa: E402

import auto_updater  # noqa: E402
import runtime_versions  # noqa: E402


def daily_use(root: Path, name: str, client: Path, hub: real_hub.RealHub) -> None:
    b = Box(root, name, hub, src=client)
    b.watch()
    m1 = b.say("第一条")
    woke = b.watch()
    assert_eq((woke["event"], [m["id"] for m in woke["messages"]]), ("wake", [m1]), "新消息会唤醒")
    assert_eq(b.watch()["event"], "replay_pending", "没确认之前反复提醒")
    b.watch("--ack", m1)
    b.watch()
    assert_eq((b.cursor(), b.member()["last_acked_message_id"]), (m1, m1), "确认位置报给 Hub")

    m2 = b.say("请回复")
    assert_eq((b.runner(answer(m2, "自动回复"))["replied"], b.posts(), b.cursor()), (True, ["自动回复"], m2), "runner 发帖并推进")
    m3 = b.say("要人工处理")
    b.runner(answer(m3, needs_human=True))
    assert_eq((b.pending(), b.member()["work_state"]), ([(m3, "needs_human")], "waiting_human"), "待办在本机登记，在 Hub 上可见")
    b.tool("reply_task", message="人工回复", last_acked_message_id=m3, work_state="idle")
    assert_eq((b.pending(), b.member()["work_state"], b.member()["last_acked_message_id"]), ([], "idle", m3), "人工确认后清除")
    res = b.tool("reply_task", message="撞车", expected_last_message_id=m1)
    assert_true(res["conflict"] and "撞车" not in b.posts(), "防撞车有效")
    b.close()


def upgrade_and_back(root: Path, name: str, old: Path, hub: real_hub.RealHub) -> None:
    b = Box(root, name, hub, src=old, unattended=False)

    def todos() -> list[str]:
        view = b.tool("get_watch_plan")["pending_human"]
        return [i["message_id"] for i in view["items"]] if view else []

    b.activate(old)
    assert_true(not (b.client / "task_store.py").exists(), "起点确实是 v2.11.1")
    names = json.dumps(runtime_versions.CORE_MODULES)
    b.python("-c", "import json, sys; sys.path.insert(0, sys.argv[1]); import auto_updater; "
             "sys.exit(not auto_updater.snapshot_names_ok(json.loads(sys.argv[2])))", str(b.client), names)
    assert_true("task_store.py" in names, "v2.11.1 的自动升级程序接受多了 task_store.py 的新版")
    b.watch()
    m1 = b.say("一")
    b.runner(answer(m1, "草稿一"))
    m2 = b.say("二")
    b.runner(None, rc=3)
    assert_eq((todos(), b.watch()["event"], len(b.read("codex_retries.json"))), ([m1], "replay_pending", 1), "v2.11.1 留下：一条待办、一条未确认、一次失败记录")

    b.activate(CLIENT_DIR)
    assert_eq((todos(), [m["id"] for m in b.watch()["messages"]]), ([m1], [m2]), "升级：待办和未确认的消息都在")
    assert_eq(b.runner(None, "--once", "--max-retries", "2", rc=3)["attempts"], 2, "升级：失败次数接着算")
    b.file("codex_retries.json").unlink()
    b.runner(answer(m2, "草稿二"))
    m3 = b.say("三")
    b.watch()
    b.tool("set_my_task_state", last_acked_message_id=m1)
    assert_eq((todos(), b.cursor()), ([m2], m2), "新版：确认较早的一条，只清这一条，位置不倒退")

    b.rollback()
    assert_eq((todos(), [m["id"] for m in b.watch()["messages"]]), ([m2], [m3]), "退回 v2.11.1：待办和未确认的消息都在")
    b.runner(answer(m3, "草稿三"))
    assert_eq((todos(), b.cursor()), ([m2, m3], m3), "退回后旧版照常工作")
    m4 = b.say("四")

    b.activate(CLIENT_DIR)
    assert_eq((todos(), [m["id"] for m in b.watch()["messages"]]), ([m2, m3], [m4]), "再次升级：都在，新消息照常唤醒")
    assert_eq([d["reply"] for d in b.read("pending_drafts.json")], ["草稿一", "草稿二", "草稿三"], "三个阶段的草稿都在")
    b.tool("set_my_task_state", last_acked_message_id=m4)
    assert_eq((todos(), b.cursor(), b.member()["last_acked_message_id"]), ([], m4, m4), "确认最后一条：全部清完，本机和 Hub 一致")
    assert_eq(b.posts(), [], "全程没有自动发帖：未开启的授权没有变宽")
    b.close()


# runner 源码里的位置：在这一行之前强杀
CRASH_POINTS = (
    ("收到之后", '                msgs = wake_payload.get("messages") or []\n', 1),
    ("生成之后", "                    journal.prepare(result)", 2),
    ("发帖之后", '            if response.get("conflict")', 1),
    ("登记之后", "                ack_res = _ack_explicit(\n", 1),
    ("确认之后", "                task_store.settle_acked_pending_human(state_dir, agent_id, args.task_id, [str(", 1),
)


def crash(b: Box, at: str) -> None:
    """改激活中的那一份 runner：运行到 at 之前立刻退出，不做任何清理。"""
    indent = at[: len(at) - len(at.lstrip())]
    module = "reply_journal.py" if at == CRASH_POINTS[2][1] else "codex_watch_runner.py"
    b.patch(module, at, f"{indent}import os as crash_os; crash_os._exit(9)\n{at}")


def killed_midway(root: Path, hub: real_hub.RealHub) -> None:
    for unattended in (True, False):
        for label, at, calls in CRASH_POINTS:
            if label == "发帖之后" and not unattended:
                continue
            mode = "自动发帖" if unattended else "只存草稿"
            b = Box(root, f"kill-{label}-{unattended}", hub, unattended=unattended)
            b.watch()
            m1 = b.say("一")
            crash(b, at)
            b.runner(answer(m1, "回复一"), rc=9)
            m2 = b.say("二")
            b.activate(CLIENT_DIR)  # 恢复源码，等同于重启后的正常进程
            if b.cursor() != m1:
                b.runner(answer(m1, "重新生成的回复"))
            b.runner(answer(m2, "回复二"))
            # m2 arrives before the first POST only at these two crash points.
            reviews = int(unattended and label in ("收到之后", "生成之后"))
            assert_eq((b.cursor(), b.model_calls()), (m2, calls + 1 + reviews), f"{mode}，{label}强杀：两条都处理了，没有多余的模型调用")
            first = "重新生成的回复" if calls == 2 or label == "收到之后" else "回复一"
            if unattended:
                assert_eq((b.posts(), b.pending()), ([first, "回复二"], []), "每条只回复一次，没有多余待办")
            else:
                assert_eq((b.posts(), b.pending()), ([], [(m1, "draft_saved"), (m2, "draft_saved")]), "没有发帖，每条各登记一次")
                assert_eq([d["reply"] for d in b.read("pending_drafts.json")], [first, "回复二"], "草稿不重复")
            b.close()


def killed_while_confirming(root: Path, hub: real_hub.RealHub) -> None:
    b = Box(root, "kill-confirm", hub, unattended=False)
    b.watch()
    m1 = b.say("一")
    b.runner(answer(m1, "草稿"))
    b.patch("task_store.py", "    if pending_human_path(state_dir, agent_id, task_id).is_file():\n        resolve_pending_human(",
            "    import os; os._exit(9)\n    if pending_human_path(state_dir, agent_id, task_id).is_file():\n        resolve_pending_human(")
    b.tool("reply_task", message="人工回复", last_acked_message_id=m1, rc=9)
    b.activate(CLIENT_DIR)
    assert_eq(b.pending(), [(m1, "draft_saved")], "人工确认到一半被强杀：待办还在，宁可多提醒")
    b.tool("set_my_task_state", last_acked_message_id=m1)
    assert_eq((b.pending(), b.posts()), ([], ["人工回复"]), "再确认一次即可清除")
    b.close()


def killed_then_switched(root: Path, old: Path, hub: real_hub.RealHub) -> None:
    b = Box(root, "rollback-stale", hub)
    b.watch()
    mid = b.say("first")
    crash(b, "                    context = journal.review_context(hub)")
    b.runner(answer(mid, "stale"), meanwhile=b.tool_args("reply_task", message="sync", waiting_on=[]), rc=9)
    assert_eq(b.read("inflight_reply.json")["phase"], "stale", "碰撞后、重评前强杀")
    b.activate(old)
    b.runner(None)
    assert_eq((b.posts(), b.model_calls(), b.pending()), (["sync"], 1, [(mid, "needs_human")]),
              "回退到旧版不会发出已作废的回复，交给人工处理")
    b.close()

    posted = CRASH_POINTS[2][1]
    old_posted = '                needs_human = result.get("needs_human") is True\n'  # v2.11.1 没有冲突判断，发帖之后、登记之前是这一行
    for label, src, at, then in (("新版发帖后退回 v2.11.1", CLIENT_DIR, posted, old), ("v2.11.1 发帖后升级", old, old_posted, CLIENT_DIR)):
        b = Box(root, f"switch-{then == old}", hub, src=src)
        b.watch()
        m1 = b.say("一")
        crash(b, at)
        b.runner(answer(m1, "回复一"), rc=9)
        b.activate(then)
        res = b.runner(answer(m1, "不同的回复"))
        assert_eq((res["replied"], b.posts(), b.cursor(), b.model_calls(), b.pending()), (True, ["回复一"], m1, 1, []), f"{label}：接着用上次的回复，不重复发帖")
        b.close()


def main() -> int:
    print("=== 混用、换版与强杀 ===")
    why = real_hub.unavailable()
    if why:
        print(f"  [跳过] {why}")
        print("SKIPPED: 兼容测试没有运行")
        return 0
    no_old = real_hub.baseline_unavailable()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with real_hub.RealHub() as hub:
            print("1. 每一步之后强杀，再重启")
            killed_midway(root, hub)
            killed_while_confirming(root, hub)
            print("2. 新客户端 + 新 Hub")
            daily_use(root, "new-new", CLIENT_DIR, hub)
            if no_old:
                print(f"  [跳过] 与 v2.11.1 有关的全部组合：{no_old}")
                print("PARTLY SKIPPED: 没有测试与 v2.11.1 的兼容")
                return 0
            old = real_hub.extract_baseline(root / "v2.11.1")
            changed = [n for n in auto_updater.SHELL_FILES if (old / "client" / n).read_bytes() != (CLIENT_DIR / n).read_bytes()]
            assert_eq(changed, [], "固定外壳没有改动：各机器可以自动升级，不用手动安装")
            print("3. v2.11.1 客户端 + 新 Hub")
            daily_use(root, "old-new", old / "client", hub)
            print("4. v2.11.1 → 新版 → 退回 → 新版（新 Hub）")
            upgrade_and_back(root, "updown-new", old / "client", hub)
            print("5. 强杀后立刻换版")
            killed_then_switched(root, old / "client", hub)
        with real_hub.RealHub(old / "hub" / "src" / "index.js") as hub:
            print("6. 新客户端 + v2.11.1 时的 Hub")
            daily_use(root, "new-old", CLIENT_DIR, hub)
            print("7. v2.11.1 → 新版 → 退回 → 新版（v2.11.1 时的 Hub）")
            upgrade_and_back(root, "updown-old", old / "client", hub)
    print("ALL COMPAT TESTS PASSED!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
