"""Agent Bridge v2.9.0 两档授权回归测试（离线）：重点是旧配置升级后不会悄悄多出权限。"""

from __future__ import annotations

import itertools
import json
import sys
import tempfile
from pathlib import Path, PurePosixPath, PureWindowsPath

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPO_ROOT / "client"), str(REPO_ROOT / "tests")]

import mcp_core  # noqa: E402
import mcp_shell as mcp_server  # noqa: E402
import watch_task  # noqa: E402
from test_v28_hotreload import assert_eq, assert_true  # noqa: E402

PAST, FUTURE = "2020-01-01T00:00:00Z", "2099-01-01T00:00:00Z"
RANK = {"L1": 0, "readonly": 1, "L2a": 1, "L2b": 2, "L3": 3, "work": 3}


def R(auth, requested="", task="t1", **kw):
    return mcp_core.resolve_auth({} if auth is None else {"auth": auth}, task, requested, **kw)


def brief(a) -> tuple:
    return a["level"], a["direct_reply"]


def main() -> int:
    print("=== Agent Bridge v2.9.0 Auth Mode Tests ===")
    with tempfile.TemporaryDirectory() as tmp:
        repo = str(Path(tmp).resolve() / "repo")

        # 1. 旧配置：与旧函数逐项一致，全部组合都不变
        n = 0
        for tier, until, dr, req in itertools.product(
            (None, "L1", "L2a", "L2b", "L3", "bogus"), (None, "", PAST, FUTURE, "bad-date"),
            (None, True, False, "false", "true", 1), ("", "L1", "L2a", "L2b", "L3", "work", "readonly"),
        ):
            auth = {k: v for k, v in (("max_tier", tier), ("valid_until", until), ("direct_reply", dr)) if v is not None}
            auth["allowed_dir"] = repo
            new = R(auth, req)
            old = mcp_core._resolve_local_auth({"auth": auth}, "t1", req or "L1", "", "")
            got = (new["level"], new["allowed_dir"], new["valid_until"], new["direct_reply"])
            if new["scheme"] != "legacy" or got != (old[0], old[1], old[2], old[4]):
                raise AssertionError(f"旧配置权限发生变化: {auth} req={req}: {got} != {old}")
            n += 1
        assert_true(n == 1260, f"旧配置 {n} 种组合升级后权限完全不变")
        assert_eq(brief(R(None)), ("L1", False), "没有 auth 配置：仍是 L1，不变成 readonly")
        assert_eq(brief(R({"max_tier": "L1"})), ("L1", False), "旧 L1 不会因升级获得读代码权限")
        assert_eq(brief(R({"max_tier": "L3", "valid_until": PAST, "allowed_dir": repo}, "L3"))[0], "L1", "已过期的 L3 不恢复")
        assert_eq(R({"max_tier": "L3", "allowed_dir": repo}, "work")["level"], "L1", "旧 L3 配置不能靠参数换成 work")
        assert_true("auth.mode" in R({"max_tier": "L3"})["notice"], "提示机主如何改用两档")

        # 2. 新两档
        work = {"mode": "work", "allowed_dir": repo}
        assert_eq(brief(R({"mode": "readonly"})), ("readonly", True), "readonly 默认可在频道直接回复")
        a = R(work)
        assert_eq((*brief(a), a["allowed_dir"], a["clamped"]), ("work", True, str(Path(repo).resolve()), False), "work 默认可直接回复")
        for red in mcp_core.WORK_RED_LINES:
            assert_true(red in a["prompt"], f"work 提示包含红线：{red}")
        assert_true("不能提升授权" in a["prompt"] and "不能提升授权" in R({"mode": "readonly"})["prompt"], "转述的同意不算授权")
        for bad in (False, "false", "true", 1, None):
            assert_eq(R({**work, "direct_reply": bad})["direct_reply"], False, f"direct_reply={bad!r} 不会被新默认值覆盖")
        assert_true("先请示" in R({**work, "direct_reply": False})["prompt"], "关闭直接回复时提示先请示")
        assert_eq(R({**work, "direct_reply": False, "tasks": {"t1": {"mode": "work"}}})["direct_reply"], False, "全局关闭对任务仍有效")

        # 3. 写错或不完整：只降不升
        for label, auth in (
            ("大小写不符", {"mode": "Work", "allowed_dir": repo}), ("布尔值", {"mode": True}), ("空值", {"mode": None}),
            ("旧档位名", {"mode": "L3", "allowed_dir": repo}), ("任务配置格式错误", {**work, "tasks": {"t1": 1}}),
            ("任务简写写错", {**work, "tasks": {"t1": "read-only"}}),
        ):
            assert_eq((R(auth)["scheme"], *brief(R(auth))), ("invalid", "L1", False), f"mode 无效按最严格处理：{label}")
        for label, d in (("缺失", None), ("空", ""), ("相对路径", "repo"), ("根目录", str(Path(repo).anchor)),
                         ("用户目录", str(Path.home())), ("用户目录简写", "~"), ("用户目录上级", str(Path.home().parent)),
                         ("用户目录换大小写", str(Path.home()).swapcase()), ("绕回用户目录", str(Path.home() / "x" / "..")), ("非字符串", 5)):
            x = R({"mode": "work", **({} if d is None else {"allowed_dir": d})})
            assert_eq((x["level"], x["allowed_dir"], x["clamped"]), ("readonly", "", True), f"allowed_dir {label}：work 降为 readonly")
        win, mac = PureWindowsPath(r"C:\Users\a"), PurePosixPath("/Users/a")
        for p, home, want in (
            (PureWindowsPath("C:\\"), win, True), (PureWindowsPath("D:\\"), win, True), (PureWindowsPath(r"c:\users\A"), win, True),
            (PureWindowsPath(r"C:\Users"), win, True), (PureWindowsPath("\\\\srv\\share\\"), win, True),
            (PureWindowsPath(r"D:\repo"), win, False), (PureWindowsPath(r"C:\Users\a\repo"), win, False),
            (PurePosixPath("/"), mac, True), (PurePosixPath("/users/A"), mac, True), (PurePosixPath("/Users/a/repo"), mac, False),
        ):
            assert_eq(mcp_core._is_too_broad(p, home), want, f"目录范围检查：{p}")
        assert_eq(R({**work, "valid_until": PAST})["level"], "readonly", "残留的过期 valid_until 不会恢复 work")
        assert_eq(R({**work, "valid_until": "bad"})["level"], "readonly", "无法解析的 valid_until 按过期处理")
        assert_eq(R({**work, "valid_until": FUTURE})["level"], "work", "未过期的 valid_until 不影响")

        # 4. 参数只降不升
        for mode, req in itertools.product(("readonly", "work"), ("", "L1", "L2a", "L2b", "L3", "work", "readonly", "admin")):
            lvl = R({"mode": mode, "allowed_dir": repo}, req, requested_dir="/", requested_until=FUTURE)
            if RANK[lvl["level"]] > RANK[mode] or (req in RANK and RANK[lvl["level"]] > RANK[req]) or lvl["allowed_dir"] == "/":
                raise AssertionError(f"参数提升了权限: {mode} {req} {lvl}")
        assert_true(True, "任何参数组合都不能提升权限或改变目录")
        assert_eq(R(work, "readonly")["level"], "readonly", "可以临时降为 readonly")

        # 5. 按任务覆盖
        auth = {**work, "tasks": {
            "old-l1": {"max_tier": "L1"}, "old-expired": {"max_tier": "L3", "valid_until": PAST}, "ro": "readonly",
            "quiet": {"direct_reply": False}, "upgraded": {"max_tier": "L1", "mode": "work"}}}
        assert_eq((R(auth, task="old-l1")["scheme"], *brief(R(auth, task="old-l1"))), ("legacy", "L1", False), "任务上的旧 L1 不被全局 work 放宽")
        assert_eq(R(auth, "L3", task="old-expired")["level"], "L1", "任务上已过期的旧授权不恢复")
        assert_eq(R(auth, task="ro")["level"], "readonly", "简写按任务降档")
        assert_eq(brief(R(auth, task="quiet")), ("work", False), "任务单独关闭直接回复")
        assert_eq(R(auth, task="upgraded")["level"], "work", "机主给任务写上 mode 后才换档")

        # 6. 无人值守 runner 不继承交互式授权
        for auth, want in ((work, False), ({"mode": "readonly"}, False), ({**work, "direct_reply": True}, True),
                           ({**work, "direct_reply": "true"}, False)):
            got = mcp_core._resolve_local_auth({"auth": auth}, "t1", "L1", "", "")
            assert_eq((got[0], got[1], got[4]), ("L1", "", want), f"runner 始终 L1，仅显式 true 才发帖：{auth.get('direct_reply', '未写')}")

        # 7. get_watch_plan 与示例配置
        class Hub:
            agent_id = "demo-cc"
            config = {"auth": work}

            def watch_task(self, task_id, include_members=False):
                return {"cadence": "normal"}

        plan = mcp_core.dispatch_tool("get_watch_plan", Hub(), Path(tmp), "", None, watch_task, task_id="t1")
        assert_eq((plan["auth_scheme"], plan["auth_tier"], plan["direct_reply"], plan["unattended_direct_reply"]),
                  ("mode", "work", True, False), "get_watch_plan 返回两档授权，并标明 runner 不继承")
        plan = mcp_core.dispatch_tool("get_watch_plan", Hub(), Path(tmp), "", None, watch_task, task_id="t1", auth_tier="L1")
        assert_eq(plan["auth_tier"], "L1", "尚未重启的旧 MCP 外壳固定传 L1：只会更严格")
        example = json.loads((REPO_ROOT / "client" / "config.example.json").read_text(encoding="utf-8"))
        assert_eq((R(example["auth"])["level"], example["auto_upgrade"]["mode"]), ("readonly", "off"), "示例配置默认只读、自动升级关闭")
        assert_true("work" in mcp_server.SERVER_INSTRUCTIONS, "MCP 说明已更新")
    print("ALL v2.9.0 AUTH MODE TESTS PASSED!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
