"""Agent Bridge v2.11 授权测试（离线）：trusted 档、多目录、统一的无人值守判断、改配置即时生效。"""

from __future__ import annotations

import itertools
import json
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPO_ROOT / "client"), str(REPO_ROOT / "tests")]

import mcp_core  # noqa: E402
import mcp_shell  # noqa: E402
from test_v28_hotreload import _copy_client_to_tmp, _MockHubState, _start_mock_hub, assert_eq, assert_true  # noqa: E402

PAST, FUTURE = "2020-01-01T00:00:00Z", "2099-01-01T00:00:00Z"


def R(auth, requested="", task="t1"):
    return mcp_core.resolve_auth({"auth": auth}, task, requested)


def U(auth, task="t1"):
    return mcp_core.unattended_reply_allowed({"auth": auth}, task)


def caps(a) -> tuple:
    return a["level"], a["allowed_dirs"], a["services"], a["push_repos"]


def main() -> int:
    print("=== Agent Bridge v2.11 Auth Tests ===")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        d1, d2, d3 = (str(root / n) for n in ("a", "b", "c"))
        full = {"mode": "trusted", "allowed_dirs": [d1, d2], "services": ["svc"], "push_repos": ["o/r"], "unattended_reply": True}

        # 1. trusted 与多目录
        a = R(full)
        assert_eq(caps(a), ("trusted", [d1, d2], ["svc"], ["o/r"]), "trusted 返回机主列出的全部范围")
        assert_eq((a["allowed_dir"], a["direct_reply"], a["unattended_reply"], a["clamped"], a["notice"]), (d1, True, True, False, ""), "兼容旧字段 allowed_dir")
        for red in mcp_core.TRUSTED_RED_LINES:
            assert_true(red in a["prompt"], f"trusted 提示包含红线：{red}")
        assert_true(all(x in a["prompt"] for x in (d1, d2, "svc", "o/r")), "提示列出目录、服务和仓库")
        bare = R({"mode": "trusted", "allowed_dirs": [d1]})
        assert_eq((*caps(bare), bare["unattended_reply"]), ("trusted", [d1], [], [], False), "没列出的就是没有，无人值守也不默认打开")
        assert_eq(R({"mode": "work", "allowed_dirs": [d1, d2]})["allowed_dirs"], [d1, d2], "work 支持多目录")
        assert_eq(R({"mode": "work", "allowed_dir": d1})["allowed_dirs"], [d1], "旧 allowed_dir 继续可用")
        assert_eq(caps(R({**full, "mode": "work"})), ("work", [d1, d2], [], []), "work 不带服务和推送")
        for auth in (full, {"mode": "work", "allowed_dir": d1}, {"mode": "readonly"}, {}, {"mode": "bogus"}):
            assert_true(mcp_core.SOURCE_RULE in R(auth)["prompt"], f"提示区分频道触发与机主当面指令：{auth.get('mode')}")

        # 2. 写错或不完整：只降不升
        for label, dirs in (("缺失", None), ("空数组", []), ("字符串", d1), ("相对路径", ["repo"]), ("用户目录", [str(Path.home())]), ("非字符串", [5])):
            x = R({k: v for k, v in {**full, "allowed_dirs": dirs}.items() if v is not None})
            assert_eq((*caps(x), x["clamped"]), ("readonly", [], [], [], True), f"trusted 目录{label}：降为 readonly")
        x = R({**full, "allowed_dirs": [d1, "/", d1]})
        assert_true(x["allowed_dirs"] == [d1] and "忽略" in x["notice"], "无效目录单独忽略并说明，重复目录去重")
        link = root / "link"
        try:
            link.symlink_to(Path.home(), target_is_directory=True)
            assert_eq(R({**full, "allowed_dirs": [str(link)]})["level"], "readonly", "指向用户目录的符号链接不能绕过范围检查")
        except OSError:
            print("  [SKIP] 当前账户没有创建符号链接的权限")
        x = R({**full, "services": ["svc", "*", "", 3], "push_repos": ["o/r", "o/*", "https://h/o/r", "o"]})
        assert_true((x["services"], x["push_repos"]) == (["svc"], ["o/r"]) and "忽略" in x["notice"], "通配符和格式不对的项忽略")
        assert_eq(caps(R({**full, "services": "svc", "push_repos": True}))[2:], ([], []), "不是数组就忽略")
        x = R({**full, "valid_until": PAST})
        assert_eq((*caps(x), x["unattended_reply"]), ("readonly", [d1, d2], [], [], False), "过期后降为 readonly，无人值守一并关闭")
        assert_eq(R({**full, "valid_until": "bad"})["level"], "readonly", "无法解析的有效期按过期处理")
        assert_eq(R({**full, "valid_until": FUTURE})["level"], "trusted", "未过期不影响")

        # 3. 参数只降不升
        order = mcp_core.MODE_ORDER
        for mode, req in itertools.product(mcp_core.AUTH_MODES, ("", "L1", "L2a", "L2b", "L3", "readonly", "work", "trusted", "admin")):
            x = R({**full, "mode": mode}, req)
            if order[x["level"]] > order[mode] or (req in order and order[x["level"]] > order[req]):
                raise AssertionError(f"参数提升了权限: {mode} {req}")
            if x["level"] != "trusted" and (x["services"] or x["push_repos"]):
                raise AssertionError(f"降档后仍带高权能力: {mode} {req}")
        assert_true(True, "任何参数组合都不能提升权限，降档后不残留服务和推送")

        # 4. 全局与任务合并
        g = {**full, "tasks": {
            "ro": "readonly", "wk": {"mode": "work"}, "own": {"allowed_dirs": [d3]}, "old1": {"allowed_dir": d3},
            "nosvc": {"services": []}, "quiet": {"unattended_reply": False}, "legacy": {"max_tier": "L1"}, "bad": 1}}
        assert_eq(caps(R(g, task="ro"))[0::2], ("readonly", []), "单任务收紧为 readonly，不留高权能力")
        assert_eq(caps(R(g, task="wk")), ("work", [d1, d2], [], []), "单任务收紧为 work，不留服务和推送")
        assert_eq((R(g, task="own")["allowed_dirs"], R(g, task="old1")["allowed_dirs"]), ([d3], [d3]), "任务写了目录就不与全局合并")
        assert_eq(R(g, task="nosvc")["services"], [], "任务可以单独关掉服务")
        assert_eq((U(g, "own"), U(g, "quiet"), U(g, "legacy"), U(g, "bad")), (True, False, False, False), "无人值守按任务收紧，旧限制和格式错误都不放开")
        up = {"mode": "readonly", "services": ["svc"], "push_repos": ["o/r"], "tasks": {"t1": {"mode": "trusted", "allowed_dirs": [d1]}}}
        assert_eq(caps(R(up)), ("trusted", [d1], [], []), "全局不是 trusted 时，任务不继承全局列出的服务和仓库")

        # 5. 无人值守：只认机主显式写的 true
        base = {"mode": "work", "allowed_dir": d1}
        for extra, want in (
            ({}, False), ({"direct_reply": True}, True), ({"unattended_reply": True}, True), ({"unattended_reply": "true"}, False),
            ({"unattended_reply": 1}, False), ({"unattended_reply": False, "direct_reply": True}, False),
            ({"unattended_reply": True, "direct_reply": False}, False), ({"unattended_reply": True, "mode": "Trusted"}, False),
            ({"direct_reply": True, "valid_until": PAST}, False),
        ):
            assert_eq(U({**base, **extra}), want, f"无人值守发帖：{extra}")
        assert_eq((U({"direct_reply": True}), U({"direct_reply": True, "unattended_reply": False}), U({"unattended_reply": True})),
                  (True, False, False), "旧配置沿用原规则，新字段在旧配置里只能收紧")
        for label, auth, want in (
            ("全局过期", {"direct_reply": True, "valid_until": PAST}, False),
            ("任务过期", {"tasks": {"t1": {"direct_reply": True, "valid_until": PAST}}}, False),
            ("任务继承全局过期", {"valid_until": PAST, "tasks": {"t1": {"direct_reply": True}}}, False),
            ("无法解析", {"direct_reply": True, "valid_until": "bad"}, False),
            ("未过期", {"direct_reply": True, "valid_until": FUTURE}, True),
            ("任务续期覆盖全局过期", {"valid_until": PAST, "tasks": {"t1": {"direct_reply": True, "valid_until": FUTURE}}}, True),
        ):
            assert_eq(U(auth), want, f"没写 mode 的旧配置，有效期{label}")

        # 6. 同一个 MCP 进程不重启：改配置后下一次调用就生效
        state = _MockHubState()
        httpd, port = _start_mock_hub(state)
        cfg = root / "config.json"
        conf = {"hub_url": f"http://127.0.0.1:{port}", "api_token": "test-token-only", "agent_id": "tester-agy"}

        def save(auth) -> None:
            cfg.write_text(json.dumps({**conf, "auth": auth}), encoding="utf-8")

        def plan() -> dict:
            return json.loads(mcp_shell._call_tool("get_watch_plan", task_id="t-hot"))

        try:
            save({"max_tier": "L1"})
            mcp_shell._config_path, mcp_shell._hub = str(cfg), None
            assert_eq(plan()["auth_tier"], "L1", "起始为旧 L1")
            hub = mcp_shell._hub
            save(full)
            p = plan()
            assert_eq((p["auth_tier"], p["allowed_dirs"], p["services"], p["push_repos"], p["unattended_direct_reply"]),
                      ("trusted", [d1, d2], ["svc"], ["o/r"], True), "放权后立即生效")
            save({"mode": "readonly"})
            p = plan()
            assert_eq((p["auth_tier"], p["services"], p["unattended_direct_reply"]), ("readonly", [], False), "撤销后立即生效")
            save(full)
            assert_eq(plan()["auth_tier"], "trusted", "再次放权")
            cfg.write_text('{"api_token": "SECRET-IN-FILE", ', encoding="utf-8")
            p = plan()
            assert_eq((p["auth_scheme"], p["auth_tier"], p["direct_reply"], p["unattended_direct_reply"]), ("invalid", "L1", False, False), "配置读坏时按 L1，不沿用旧授权")
            assert_true("SECRET-IN-FILE" not in json.dumps(p), "报错不带出配置内容")
            cfg.unlink()
            assert_eq(plan()["auth_tier"], "L1", "配置文件不见了也按 L1")
            assert_true(mcp_shell._hub is hub, "全程是同一个进程、同一个 Hub 连接")
        finally:
            if mcp_shell._hub is not None:
                mcp_shell._hub.close()
            mcp_shell._hub = None
            httpd.shutdown()
            httpd.server_close()

        # 7. 真实 runner 进程：生成回复期间过期或撤销，就不发帖、只存草稿
        state = _MockHubState()
        httpd, port = _start_mock_hub(state)
        try:
            client = root / "client"
            cfg = _copy_client_to_tmp(client, f"http://127.0.0.1:{port}")
            conf = json.loads(cfg.read_text(encoding="utf-8"))
            # 首次监听会把已有消息当作已读，先把游标定在种子消息上
            subprocess.run([sys.executable, str(client / "watch_launcher.py"), "--client-dir", str(client), "--config", str(cfg),
                            "--task-id", "t-hot", "--ack", "msg-seed-0"], capture_output=True, timeout=20, check=True)
            legacy, trusted = {"tasks": {"t-hot": {"direct_reply": True}}}, {**full}
            for i, (label, before, after, posts) in enumerate((
                ("旧配置未变", legacy, legacy, 1),
                ("旧配置生成中过期", legacy, {"tasks": {"t-hot": {"direct_reply": True, "valid_until": PAST}}}, 0),
                ("trusted 未变", trusted, trusted, 1),
                ("trusted 生成中过期", trusted, {**trusted, "valid_until": PAST}, 0),
                ("trusted 生成中关闭", trusted, {**trusted, "unattended_reply": False}, 0),
            )):
                mid = f"msg-{i}"
                cfg.write_text(json.dumps({**conf, "auth": before}), encoding="utf-8")
                with state.lock:
                    state.messages.append({"id": mid, "task_id": "t-hot", "sender": "peer", "content": "x",
                                           "waiting_on": ["tester-agy"], "created_at": f"2026-12-24T11:0{i}:00Z"})
                    count = len(state.messages)
                stub = (
                    "import json, sys; "
                    f"open({str(cfg)!r}, 'w', encoding='utf-8').write({json.dumps({**conf, 'auth': after})!r}); "
                    f"open(sys.argv[1], 'w', encoding='utf-8').write(json.dumps({{'should_reply': True, 'reply': 'r', 'waiting_on': [], 'ack_up_to': {mid!r}}}))"
                )
                run = subprocess.run(
                    [sys.executable, str(client / "codex_watch_runner.py"), "--client-dir", str(client), "--config", str(cfg),
                     "--task-id", "t-hot", "--min-poll", "5", "--wake-all", "--once",
                     "--codex-cmd-json", json.dumps([sys.executable, "-c", stub, "{output_file}"])],
                    capture_output=True, text=True, encoding="utf-8", timeout=15, check=False)
                assert_eq(run.returncode, 0, f"runner 正常结束：{label} {run.stderr[-200:]}")
                out = json.loads(run.stdout.strip().splitlines()[-1])
                with state.lock:
                    sent = len(state.messages) - count
                assert_eq((sent, out["replied"]), (posts, bool(posts)), f"{label}：发帖 {posts} 次")
                if not posts:
                    draft = json.loads(Path(out["draft_path"]).read_text(encoding="utf-8"))[-1]
                    assert_true("无人值守发帖未获许可" in draft["reason"] and "direct_reply" not in draft["reason"], f"{label}：草稿原因准确")
        finally:
            httpd.shutdown()
            httpd.server_close()
    print("ALL v2.11 AUTH TESTS PASSED!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
