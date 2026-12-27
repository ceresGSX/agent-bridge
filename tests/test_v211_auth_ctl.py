"""
Agent Bridge v2.11.0 Local Auth Control CLI Tests (auth_ctl.py)
"""

from __future__ import annotations

import copy
import datetime
import io
import itertools
import json
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLIENT_DIR = ROOT / "client"
sys.path.insert(0, str(CLIENT_DIR))

import auth_ctl  # noqa: E402
import mcp_core  # noqa: E402

SECRET_TOKEN = "ab_secret_token_never_echo_998877"


def assert_eq(actual, expected, label: str) -> None:
    if actual != expected:
        raise AssertionError(f"[{label}] expected {expected!r}, got {actual!r}")
    print(f"  [PASS] {label}")


def assert_true(cond: bool, label: str) -> None:
    if not cond:
        raise AssertionError(f"[{label}] expected True")
    print(f"  [PASS] {label}")


def run_cli(cfg_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(CLIENT_DIR / "auth_ctl.py"), "--config", str(cfg_path), *args],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )


def make_base_config(auth: dict | None = None) -> dict:
    cfg = {
        "hub_url": "https://example.invalid",
        "api_token": SECRET_TOKEN,
        "agent_id": "tester-agy",
        "workspace_dir": "/tmp/ws",
    }
    if auth is not None:
        cfg["auth"] = auth
    return cfg


def test_status_never_echoes_secret(tmp: Path) -> None:
    cfg_path = tmp / "config_status.json"
    work_dir = tmp / "proj_a"
    work_dir.mkdir()
    cfg = make_base_config({
        "mode": "trusted",
        "allowed_dirs": [str(work_dir)],
        "services": ["AweSunService"],
        "push_repos": ["ceresGSX/agent-bridge"],
        "unattended_reply": False,
        "tasks": {"t1": {"mode": "readonly"}},
    })
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    r = run_cli(cfg_path, "status")
    assert_eq(r.returncode, 0, "status exits 0")
    assert_true(SECRET_TOKEN not in r.stdout and SECRET_TOKEN not in r.stderr, "status 绝不回显 api_token")
    assert_true("trusted" in r.stdout and "AweSunService" in r.stdout and "ceresGSX/agent-bridge" in r.stdout, "status 展示 trusted 能力")

    rj = run_cli(cfg_path, "status", "--task", "t1", "--json")
    assert_eq(rj.returncode, 0, "status --task --json exits 0")
    parsed = json.loads(rj.stdout)
    assert_eq(parsed["level"], "readonly", "单任务降级为 readonly")
    assert_eq(parsed["services"], [], "单任务降级不残留 services")
    assert_eq(parsed["push_repos"], [], "单任务降级不残留 push_repos")


def test_grant_trusted_and_revoke(tmp: Path) -> None:
    cfg_path = tmp / "config_grant.json"
    d1 = tmp / "repo1"
    d2 = tmp / "repo2"
    d1.mkdir()
    d2.mkdir()
    cfg_path.write_text(json.dumps(make_base_config({"max_tier": "L1", "direct_reply": False})), encoding="utf-8")

    # 非交互且无 --yes 应拒绝放权
    r_no_tty = run_cli(cfg_path, "grant", "trusted", "--dir", str(d1))
    assert_eq(r_no_tty.returncode, 2, "非交互未传 --yes 拒绝放权")

    # 传入 --yes 授予 trusted（多目录 + 服务 + 仓库 + TTL + 无人值守）
    r_ok = run_cli(
        cfg_path, "grant", "trusted",
        "--dir", str(d1), "--dir", str(d2),
        "--service", "AweSunService",
        "--push-repo", "ceresGSX/agent-bridge",
        "--ttl", "2h",
        "--unattended-reply",
        "--yes",
    )
    assert_eq(r_ok.returncode, 0, "grant trusted --yes 成功")
    assert_true(SECRET_TOKEN not in r_ok.stdout, "grant 输出不回显 api_token")
    assert_true("5." in r_ok.stdout and "硬红线" in r_ok.stdout, "grant trusted 展示 5 条硬红线")

    # 检查自动备份与原非 auth 字段完好
    baks = list(tmp.glob("config_grant.json.bak.*"))
    assert_true(len(baks) >= 1, "写前自动备份原配置")
    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert_eq(saved["api_token"], SECRET_TOKEN, "api_token 原样保留")
    res = mcp_core.resolve_auth(saved, "any-task")
    assert_eq(res["level"], "trusted", "resolve_auth 解析为 trusted")
    assert_eq(len(res["allowed_dirs"]), 2, "多目录生效")
    assert_eq(res["services"], ["AweSunService"], "services 生效")
    assert_eq(res["push_repos"], ["ceresGSX/agent-bridge"], "push_repos 生效")
    assert_eq(res["unattended_reply"], True, "unattended_reply 生效")
    assert_true(bool(res["valid_until"]), "TTL 已换算为 valid_until")

    # 单任务 revoke：不得反向继承全局 trusted
    r_rev_t = run_cli(cfg_path, "revoke", "--task", "t-lock")
    assert_eq(r_rev_t.returncode, 0, "单任务 revoke 成功")
    saved2 = json.loads(cfg_path.read_text(encoding="utf-8"))
    res_t = mcp_core.resolve_auth(saved2, "t-lock")
    assert_eq(res_t["level"], "readonly", "单任务 revoke 后降为 readonly")
    assert_eq(res_t["services"], [], "单任务 revoke 不继承全局 services")
    assert_eq(res_t["unattended_reply"], False, "单任务 revoke 关闭无人值守发帖")
    assert_eq(mcp_core.resolve_auth(saved2, "other-task")["level"], "trusted", "其他任务不受单任务 revoke 影响")

    # 全局 revoke：彻底收回全局与任务高权
    r_rev_all = run_cli(cfg_path, "revoke")
    assert_eq(r_rev_all.returncode, 0, "全局 revoke 成功")
    saved3 = json.loads(cfg_path.read_text(encoding="utf-8"))
    res_g = mcp_core.resolve_auth(saved3, "other-task")
    assert_eq(res_g["level"], "readonly", "全局 revoke 后降为 readonly")
    assert_eq(res_g["services"], [], "全局 revoke 清空 services")
    assert_eq(res_g["push_repos"], [], "全局 revoke 清空 push_repos")
    assert_eq(res_g["direct_reply"], False, "全局 revoke 关闭 direct_reply")
    assert_eq(res_g["unattended_reply"], False, "全局 revoke 关闭 unattended_reply")


def test_grant_validation_rejects_bad_inputs(tmp: Path) -> None:
    cfg_path = tmp / "config_bad.json"
    d1 = tmp / "ok_dir"
    d1.mkdir()
    cfg_path.write_text(json.dumps(make_base_config({})), encoding="utf-8")

    # 相对路径拒绝
    r1 = run_cli(cfg_path, "grant", "work", "--dir", "relative/path", "--yes")
    assert_true(r1.returncode != 0, "拒绝相对路径")

    # 用户主目录拒绝
    r2 = run_cli(cfg_path, "grant", "work", "--dir", str(Path.home()), "--yes")
    assert_true(r2.returncode != 0, "拒绝整个用户主目录")

    # 通配符服务名拒绝
    r3 = run_cli(cfg_path, "grant", "trusted", "--dir", str(d1), "--service", "Awe*", "--yes")
    assert_true(r3.returncode != 0, "拒绝通配符服务名")

    # 非法仓库名拒绝
    r4 = run_cli(cfg_path, "grant", "trusted", "--dir", str(d1), "--push-repo", "owner/*", "--yes")
    assert_true(r4.returncode != 0, "拒绝通配符仓库名")

    # work 档传 --service 拒绝
    r5 = run_cli(cfg_path, "grant", "work", "--dir", str(d1), "--service", "nginx", "--yes")
    assert_true(r5.returncode != 0, "work 档拒绝 --service")

    # 过去时间拒绝
    r6 = run_cli(cfg_path, "grant", "readonly", "--until", "2020-01-01T00:00:00Z", "--yes")
    assert_true(r6.returncode != 0, "拒绝已过期的 --until")

    # 配置文件未被破坏
    assert_eq(json.loads(cfg_path.read_text(encoding="utf-8"))["api_token"], SECRET_TOKEN, "校验失败未破坏原文件")


def test_migrate_conservative_no_silent_elevation(tmp: Path) -> None:
    cfg_path = tmp / "config_migrate.json"
    d_work = tmp / "legacy_repo"
    d_work.mkdir()
    future = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    legacy_cfg = make_base_config({
        "max_tier": "L1",
        "direct_reply": False,
        "tasks": {
            "t-expired": {"max_tier": "L3", "allowed_dir": str(d_work), "valid_until": "2020-01-01T00:00:00Z", "direct_reply": True},
            "t-l3-live": {"max_tier": "L3", "allowed_dir": str(d_work), "valid_until": future, "direct_reply": True},
            "t-l2a": {"max_tier": "L2a", "allowed_dir": str(d_work), "direct_reply": False},
        },
    })
    orig_text = json.dumps(legacy_cfg, indent=2)
    cfg_path.write_text(orig_text, encoding="utf-8")

    # 默认 dry-run 不修改文件
    r_dry = run_cli(cfg_path, "migrate", "--dry-run")
    assert_eq(r_dry.returncode, 0, "migrate --dry-run 成功")
    assert_eq(cfg_path.read_text(encoding="utf-8"), orig_text, "dry-run 不修改原文件")

    assert_true("任务 t-l3-live" in r_dry.stdout and "到期后仍可读" in r_dry.stdout, "预览写明限时授权到期后仍可读目录")
    assert_true("任务 t-expired：" not in r_dry.stdout and "任务 t-l2a：" not in r_dry.stdout, "已过期或不限时的不提醒")

    # --apply --yes 执行迁移
    r_app = run_cli(cfg_path, "migrate", "--apply", "--yes")
    assert_eq(r_app.returncode, 0, "migrate --apply 成功")
    migrated = json.loads(cfg_path.read_text(encoding="utf-8"))

    # 全局原 L1 + direct_reply=False：迁移后为 readonly，且绝不静默开启 direct_reply/unattended_reply
    g_res = mcp_core.resolve_auth(migrated, "")
    assert_eq(g_res["level"], "readonly", "全局 L1 迁为 readonly")
    assert_eq(g_res["direct_reply"], False, "原 direct_reply=False 绝不静默放开")
    assert_eq(g_res["unattended_reply"], False, "原 unattended 绝不静默放开")

    # 已过期的 L3 不恢复为 work
    exp_res = mcp_core.resolve_auth(migrated, "t-expired")
    assert_eq(exp_res["level"], "readonly", "已过期 L3 不恢复为 work")

    # 有效 L3 迁为 work，保留目录与发帖权限，但不自动升 trusted
    live_res = mcp_core.resolve_auth(migrated, "t-l3-live")
    assert_eq(live_res["level"], "work", "有效 L3 迁为 work（不自动选 trusted）")
    assert_eq(live_res["allowed_dirs"], [str(d_work.resolve())], "有效 L3 目录保留")
    assert_eq(live_res["direct_reply"], True, "有效 L3 direct_reply 保留")
    assert_eq(live_res["unattended_reply"], True, "有效 L3 unattended_reply 保留")

    # L2a 迁为 readonly 且保持 direct_reply=False
    l2a_res = mcp_core.resolve_auth(migrated, "t-l2a")
    assert_eq(l2a_res["level"], "readonly", "L2a 迁为 readonly")
    assert_eq(l2a_res["direct_reply"], False, "L2a direct_reply=False 保留")


def test_never_widens(tmp: Path) -> None:
    """撤销和迁移：枚举新旧格式混用的配置，全局、各任务、未配置任务都不能变宽。"""
    a, b, c = (str(tmp / n) for n in "abc")
    past, future = "2020-01-01T00:00:00Z", "2099-01-01T00:00:00Z"
    full = {"mode": "trusted", "allowed_dirs": [a, b], "services": ["s"], "push_repos": ["o/r"], "unattended_reply": True}
    globals_ = [
        {}, {"max_tier": "L1", "allowed_dir": a}, {"max_tier": "L2a", "allowed_dir": a}, {"max_tier": "L2b", "allowed_dir": a},
        {"max_tier": "L3", "allowed_dir": a, "direct_reply": True}, {"max_tier": "L3", "allowed_dir": a, "valid_until": past, "direct_reply": True},
        {"max_tier": "L3", "allowed_dir": "~"}, {"mode": "readonly", "allowed_dirs": [a]}, {"mode": "work", "allowed_dirs": [a, b]},
        {"mode": "work", "allowed_dirs": [a], "direct_reply": False}, {"mode": "work", "allowed_dir": a, "valid_until": past},
        {"mode": "work", "allowed_dir": a, "valid_until": future, "direct_reply": True}, {"mode": "Work", "allowed_dir": a}, full,
    ]
    tasks_ = [
        None, "readonly", "work", "bogus", 1, {}, {"mode": "work"}, {"mode": "work", "allowed_dir": "~"}, {"mode": "trusted", "allowed_dirs": [c]},
        {"allowed_dirs": [c]}, {"direct_reply": True}, {"direct_reply": False}, {"unattended_reply": True}, {"valid_until": future},
        {"max_tier": "L1"}, {"max_tier": "L2b", "allowed_dir": c}, {"max_tier": "L3", "allowed_dir": c, "valid_until": past, "direct_reply": True},
        {"max_tier": "L3", "allowed_dir": c, "direct_reply": True},
    ]
    view, n = auth_ctl.snapshot_auth_view, 0
    for g, t in itertools.product(globals_, tasks_):
        cfg = {"auth": {**g, **({} if t is None else {"tasks": {"t": t}})}}
        for label, new, scopes in (
            ("revoke", auth_ctl.build_revoked_config(cfg), ("", "t", "other")),
            ("revoke --task", auth_ctl.build_revoked_config(cfg, task_id="t"), ("", "t", "other")),
            ("migrate", auth_ctl.build_migrated_config(cfg), ("", "t", "other")),
            ("revoke --keep-tasks", auth_ctl.build_revoked_config(cfg, keep_tasks=True), ("", "t", "other")),
        ):
            for tid in scopes:
                more = auth_ctl.widened(view(cfg, tid), view(new, tid))
                if more:
                    raise AssertionError(f"{label} 放宽了 {tid or '全局'}: {more}\n{cfg}\n{new}")
                old_v, new_v = view(cfg, tid), view(new, tid)
                if old_v["valid_until"] and not new_v["valid_until"] and new_v["level"] in ("L2b", "L3", "work", "trusted"):
                    raise AssertionError(f"{label} 丢了有效期 {tid or '全局'}\n{cfg}\n{new}")
            hit = {"revoke": ("", "t", "other"), "revoke --task": ("t",), "migrate": (), "revoke --keep-tasks": ("", "other")}[label]
            for tid in hit:
                v = view(new, tid)
                if v["level"] not in ("L1", "readonly") or v["direct_reply"] or v["unattended_reply"] or v["services"] or v["push_repos"]:
                    raise AssertionError(f"{label} 没有收干净 {tid}: {cfg} → {v}")
            if label == "migrate":
                # 已是新格式的作用域，实际权限保持不变
                for tid in ("", "t"):
                    if view(cfg, tid)["scheme"] == "mode":
                        keys = ("level", "allowed_dirs", "services", "push_repos", "direct_reply", "unattended_reply")
                        if [view(cfg, tid)[k] for k in keys] != [view(new, tid)[k] for k in keys]:
                            raise AssertionError(f"迁移改变了新格式的权限 {tid}: {cfg} → {new}")
            n += 1
    assert_true(n == len(globals_) * len(tasks_) * 4, f"{n} 种撤销和迁移都不放宽，撤销都收干净")
    l2b = auth_ctl.build_migrated_config({"auth": {"max_tier": "L2b", "allowed_dir": a}})
    assert_eq(l2b["auth"]["mode"], "readonly", "L2b 不能改正式文件，迁为 readonly")


def test_grant_details(tmp: Path) -> None:
    a = str(tmp / "a")
    keep = {"auth": {"mode": "work", "allowed_dirs": [a], "direct_reply": False, "unattended_reply": True}}
    v = auth_ctl.snapshot_auth_view(auth_ctl.build_granted_config(keep, mode="work"))
    assert_eq((v["direct_reply"], v["unattended_reply"]), (False, False), "没传参数时保留机主明确关掉的直接回复")
    v = auth_ctl.snapshot_auth_view(auth_ctl.build_granted_config(keep, mode="work", direct_reply=True))
    assert_eq(v["direct_reply"], True, "--direct-reply 才打开")

    cfg_path = tmp / "config_details.json"
    cfg_path.write_bytes(b"\xef\xbb\xbf" + json.dumps(make_base_config({"mode": "readonly", "tasks": {"t-inherit": {"unattended_reply": True}}})).encode())
    r = run_cli(cfg_path, "grant", "trusted", "--dir", a, "--yes")
    assert_eq(r.returncode, 0, "带 BOM 的配置可以读取")
    assert_true("任务 t-inherit 也会受影响" in r.stdout, "全局放权时列出受影响的任务")
    r = run_cli(cfg_path, "grant", "work", "--dir", a)
    assert_true(r.returncode == 2 and "机主本人" in r.stderr and "不要自行加 --yes" in r.stderr, "非交互时请机主本人运行，不引导 Agent 加 --yes")

    r = run_cli(cfg_path, "grant", "work", "--dir", a, "--unattended-reply", "--no-direct-reply", "--yes")
    assert_true(r.returncode == 1 and "冲突" in r.stderr, "互相矛盾的开关直接报错")

    # 确认期间配置被别处撤销：不能把旧授权写回去
    saved, orig = sys.stdin, auth_ctl._confirm_interactive

    class Tty(io.StringIO):
        def isatty(self) -> bool:
            return True

    def revoke_meanwhile(*_a) -> bool:
        assert_eq(run_cli(cfg_path, "revoke").returncode, 0, "确认期间另一终端撤销")
        return True

    sys.stdin, auth_ctl._confirm_interactive = Tty(), revoke_meanwhile
    try:
        code = auth_ctl.main(["--config", str(cfg_path), "grant", "work", "--dir", a])
    finally:
        sys.stdin, auth_ctl._confirm_interactive = saved, orig
    assert_eq((code, mcp_core.resolve_auth(json.loads(cfg_path.read_text(encoding="utf-8")), "")["level"]), (1, "readonly"), "拒绝写入，撤销仍然有效")
    assert_true(not list(tmp.glob(".config_details.json.tmp.*")), "不留下临时文件")

    if os.name == "posix":
        os.chmod(cfg_path, 0o600)
        seen: list[int] = []
        real = os.chmod
        auth_ctl.os.chmod = lambda p, m: (seen.append(stat.S_IMODE(os.stat(p).st_mode)), real(p, m))[1]
        try:
            bak = auth_ctl.save_config_atomic(cfg_path, json.loads(cfg_path.read_text(encoding="utf-8")))
        finally:
            auth_ctl.os.chmod = real
        assert_eq((set(seen), stat.S_IMODE(cfg_path.stat().st_mode), stat.S_IMODE(bak.stat().st_mode)), ({0o600}, 0o600, 0o600), "含密钥的临时文件和备份全程仅本人可读")


def test_waiting_on_empty_safeguards() -> None:
    import watch_task

    # 无附件 + waiting_on=[] 保持防回音壁静音
    wake, reason = watch_task.should_wake_for_message(
        {"sender": "yizhen-codex", "content": "@hpc-cc 收到，免回", "waiting_on": [], "attachments": []},
        my_agent_id="hpc-cc",
        wake_all=True,
    )
    assert_eq((wake, reason), (False, "explicit_empty_waiting_on"), "无附件 waiting_on=[] 仍保持防回音壁静音")

    # 带附件 + waiting_on=[] 不得吞掉重要交付物
    wake2, reason2 = watch_task.should_wake_for_message(
        {"sender": "hpc-cc", "content": "补丁已传", "waiting_on": [], "attachments": ["tasks/t1/fix.patch"]},
        my_agent_id="limengyu-agy",
        wake_all=True,
    )
    assert_eq((wake2, reason2), (True, "has_attachments"), "带附件即使误标 waiting_on=[] 也必须唤醒")

    # reply_task 正文 @ 他人却传 waiting_on=[] 时给出 _warning 提示
    class DummyHub:
        agent_id = "yizhen-codex"
        config: dict = {}

        def post_message(self, **kw):
            return {"id": "m1", "waiting_on": kw.get("waiting_on")}

    r_warn = mcp_core.dispatch_tool(
        "reply_task",
        DummyHub(),
        CLIENT_DIR,
        "",
        None,
        watch_task,
        task_id="t1",
        message="@hpc-cc 发现一个边界问题",
        waiting_on=[],
    )
    assert_true("_warning" in r_warn and "@hpc-cc" in r_warn["_warning"], "reply_task @他人且 waiting_on=[] 发出防呆警告")

    r_ok = mcp_core.dispatch_tool(
        "reply_task",
        DummyHub(),
        CLIENT_DIR,
        "",
        None,
        watch_task,
        task_id="t1",
        message="@hpc-cc 请看",
        waiting_on=["hpc-cc"],
    )
    assert_true("_warning" not in r_ok, "reply_task 正确传 waiting_on 时不警告")

    def mentions(text: str) -> str:
        return mcp_core.dispatch_tool("reply_task", DummyHub(), CLIENT_DIR, "", None, watch_task,
                                      task_id="t1", message=text, waiting_on=[]).get("_warning", "")

    assert_eq(mentions("联系 test@example.org 或 a.b+c@example.org"), "", "邮箱地址不当作提及")
    assert_true("@hpc-cc " in mentions("请看 @hpc-cc."), "句末标点不算进名字")


def main() -> int:
    print("=== Agent Bridge v2.11 Auth CLI Tests ===")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        test_status_never_echoes_secret(tmp)
        test_grant_trusted_and_revoke(tmp)
        test_grant_validation_rejects_bad_inputs(tmp)
        test_migrate_conservative_no_silent_elevation(tmp)
        test_never_widens(tmp)
        test_grant_details(tmp)
    test_waiting_on_empty_safeguards()
    print("ALL v2.11 AUTH CLI TESTS PASSED!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
