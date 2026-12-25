"""
Agent Bridge v2.9.0 签名自动升级验收测试（全部离线；密钥均为临时生成）。

    python tests/test_v29_autoupgrade.py                 # 各组互不依赖，并行运行
    python tests/test_v29_autoupgrade.py --group e2e_bad # 单独运行一组
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent
CLIENT_DIR = REPO_ROOT / "client"
sys.path[:0] = [str(CLIENT_DIR), str(TESTS_DIR)]

import activate  # noqa: E402
import auto_updater as au  # noqa: E402
import release  # noqa: E402
import runtime_versions as rv  # noqa: E402
import watch_task  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402
from test_v28_hotreload import _MockHubState, _start_mock_hub, assert_eq, assert_true  # noqa: E402

AGENT, TASK = "tester-agy", "t-hot"
COMMIT = "a" * 40


def expect(code: str, fn, label: str) -> None:
    try:
        fn()
    except au.UpdateError as exc:
        assert_eq(exc.code, code, label)
        return
    raise AssertionError(f"[{label}] expected UpdateError {code}")


def source(name: str) -> bytes:
    """按 LF 读取源码：与 Git 对象一致，不受 Windows core.autocrlf 影响。"""
    return (CLIENT_DIR / name).read_bytes().replace(b"\r\n", b"\n")


def try_symlink(link: Path, target: Path) -> bool:
    try:
        link.symlink_to(target)
        return True
    except OSError as exc:
        if os.name == "nt" and getattr(exc, "winerror", 0) == 1314:
            print("  [SKIP] 当前 Windows 账户没有创建符号链接的权限")
            return False
        raise


class Release:
    """内存里的一次发布：可注入有缺陷的代码。"""

    def __init__(self, key, seq: int, version: str = "v2.10.1", patch=None, commit: str = "", **over) -> None:
        self.blobs = {n: source(n) for n in rv.CORE_MODULES}
        self.edit("hub_api.py", 'CLIENT_VERSION = "v2.10.0"', f'CLIENT_VERSION = "{version}"')
        self.edit("mcp_core.py", "from __future__ import annotations", f"from __future__ import annotations\n# seq {seq}")
        for args in patch or ():
            self.edit(*args)
        now = over.pop("now", au.utc_now())
        m = {
            "schema": 1, "product": au.PRODUCT, "version": version, "release_seq": seq,
            "code_commit": commit or f"{seq:040x}", "created_at": au.iso(now),
            "expires_at": au.iso(now + datetime.timedelta(days=30)), "hot_reloadable": True, "min_shell_level": 1,
            "files": {n: {"sha256": hashlib.sha256(b).hexdigest(), "size": len(b)} for n, b in self.blobs.items()},
        }
        m.update(over)
        self.manifest = {**m, "key_id": au.key_id_of(release.public_hex(key))}
        self.manifest["signature"] = key.sign(au.signing_bytes(self.manifest)).hex()
        self.raw = au.manifest_file_bytes(self.manifest)
        self.urls: list[str] = []

    def edit(self, name: str, old: str, new: str) -> None:
        text = self.blobs[name].decode("utf-8")
        assert text.count(old) >= 1, (name, old)
        self.blobs[name] = text.replace(old, new, 1).encode("utf-8")

    def fetch(self, url: str, limit: int) -> bytes:
        self.urls.append(url)
        name = url.rsplit("/", 1)[-1]
        if name == au.MANIFEST_NAME:
            return self.raw
        assert f"/{self.manifest['code_commit']}/client/" in url, url
        return self.blobs[name]


class Node:
    """临时目录里的一台从机。"""

    def __init__(self, tmp: str, key, hub_url: str = "http://127.0.0.1:9", **auto) -> None:
        self.dir = Path(tmp).resolve() / "client"
        self.dir.mkdir()
        for name in {*rv.CORE_MODULES, "activate.py", "auto_updater.py", "watch_launcher.py", "mcp_server.py"}:
            shutil.copy2(CLIENT_DIR / name, self.dir / name)
        self.config = {
            "hub_url": hub_url, "api_token": "test-token-only", "agent_id": AGENT,
            "auto_upgrade": {"mode": "auto_activate", "public_keys": [release.public_hex(key)], "min_age_hours": 0, **auto},
        }
        self.cfg_path = self.dir / "config.json"
        self.cfg_path.write_text(json.dumps(self.config), encoding="utf-8")
        res = activate.activate_current(self.dir)
        assert res["ok"], res
        self.v0 = res["version_id"]

    @property
    def active(self) -> str:
        return rv.read_active_snapshot(self.dir)["version_id"]

    @property
    def state(self) -> dict:
        return au.load_state(self.dir)

    def update(self, rel: Release, **kw) -> dict:
        return au.run_update(self.dir, self.config, fetch=rel.fetch, **kw)

    def leftovers(self) -> list[str]:
        return [p.name for p in (self.dir / "versions").iterdir() if p.name != self.v0]


# --------------------------------------------------------------------------

def group_manifest() -> None:
    key, other = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    pub, pub2 = release.public_hex(key), release.public_hex(other)
    good = Release(key, 5)
    assert_eq(au.verify_manifest(good.raw, [pub])["release_seq"], 5, "合法清单通过验签")
    assert_eq(au.verify_manifest(Release(other, 6).raw, [pub, pub2])["release_seq"], 6, "公钥数组支持轮换")

    def raw_with(**over) -> bytes:
        return au.manifest_file_bytes({**good.manifest, **over})

    expect("untrusted_key", lambda: au.verify_manifest(good.raw, [pub2]), "公钥不在本机名单")
    expect("bad_signature", lambda: au.verify_manifest(raw_with(signature="0" * 128), [pub]), "签名错误")
    expect("bad_signature", lambda: au.verify_manifest(raw_with(release_seq=99), [pub]), "字段被改动")
    expect("bad_signature", lambda: au.verify_manifest(raw_with(key_id=au.key_id_of(pub2)), [pub, pub2]), "冒用另一把公钥的指纹")
    expect("manifest_malformed", lambda: au.verify_manifest(good.raw + b" ", [pub]), "非规范字节")
    dup = good.raw.replace(b'  "product"', b'  "release_seq": 5,\n  "product"', 1)
    expect("manifest_malformed", lambda: au.verify_manifest(dup, [pub]), "重复字段")
    expect("manifest_malformed", lambda: au.verify_manifest(raw_with(extra=1), [pub]), "多余字段")
    expect("manifest_too_large", lambda: au.verify_manifest(b"x" * (au.MAX_MANIFEST_BYTES + 1), [pub]), "清单过大")

    # 即使签名有效，不合规的内容也要拒绝
    files = good.manifest["files"]
    one = {"sha256": "0" * 64, "size": 1}
    for label, code, over in (
        ("路径穿越文件名", "file_not_whitelisted", {"files": {**files, "../config.json": one}}),
        ("外壳文件不得自动升级", "file_not_whitelisted", {"files": {**files, "auto_updater.py": one}}),
        ("外壳文件换大小写", "file_not_whitelisted", {"files": {**files, "Mcp_server.py": one}}),
        ("新增文件遮挡标准库", "file_not_whitelisted", {"files": {**files, "json.py": one}}),
        ("新增非代码文件", "file_not_whitelisted", {"files": {**files, "config.json": one}}),
        ("缺少核心文件", "file_not_whitelisted", {"files": {"hub_api.py": one}}),
        ("单文件超限", "manifest_malformed", {"files": {**files, "hub_api.py": {"sha256": "0" * 64, "size": au.MAX_FILE_BYTES + 1}}}),
        ("布尔冒充序号", "manifest_malformed", {"release_seq": True}),
        ("分支名冒充 commit", "manifest_malformed", {"code_commit": "main"}),
        ("有效期过长", "manifest_malformed", {"expires_at": au.iso(au.utc_now() + datetime.timedelta(days=400))}),
        ("字符串冒充布尔", "manifest_malformed", {"hot_reloadable": "true"}),
    ):
        expect(code, lambda: au.verify_manifest(Release(key, 7, **over).raw, [pub]), f"已签名但不合规：{label}")
    later = au.utc_now() + datetime.timedelta(days=31)
    expect("manifest_expired", lambda: au.verify_manifest(good.raw, [pub], later), "过期清单")
    expect("manifest_from_future", lambda: au.verify_manifest(good.raw, [pub], au.utc_now() - datetime.timedelta(days=1)), "未来清单")


def group_policy() -> None:
    key = Ed25519PrivateKey.generate()

    def boom(url, limit):
        raise AssertionError("不应联网")

    for label, auto in (
        ("默认", None), ("off", {"mode": "off"}), ("布尔 true", {"mode": True}), ("大小写不符", {"mode": "Auto_Activate"}),
        ("没有公钥", {"mode": "auto_activate"}), ("公钥无效", {"mode": "auto_activate", "public_keys": ["main"]}),
        ("仓库地址带路径穿越", {"mode": "auto_activate", "public_keys": ["0" * 64], "repo": "../x/y"}),
    ):
        cfg = {} if auto is None else {"auto_upgrade": auto}
        assert_eq(au.run_update(Path("/nonexistent"), cfg, fetch=boom)["result"], "off", f"关闭且不联网：{label}")
    for url in ("http://raw.githubusercontent.com/a", "https://evil.example/a", "https://raw.githubusercontent.com@evil.example/a",
                "https://raw.githubusercontent.com:8443/a"):
        expect("url_not_allowed", lambda: au.https_fetch(url, 10), f"拒绝地址 {url}")

    with tempfile.TemporaryDirectory() as tmp:
        n = Node(tmp, key)
        cfg_before = n.cfg_path.read_bytes()
        marker = n.dir / "EXECUTED"
        evil = [("runtime_versions.py", "from __future__ import annotations",
                 f"from __future__ import annotations\nopen({str(marker)!r}, 'w').close()")]
        r = Release(key, 2, patch=evil)
        r.manifest["signature"] = "0" * 128
        r.raw = au.manifest_file_bytes(r.manifest)
        assert_eq(n.update(r)["code"], "bad_signature", "签名错误被拒绝")
        assert_eq(len(r.urls), 1, "验签失败后不再下载任何文件")
        r = Release(key, 2, patch=evil)
        r.blobs["watch_task.py"] += b"\n"
        assert_eq(n.update(r)["code"], "file_hash_mismatch", "文件被篡改被拒绝")
        assert_true(not marker.exists(), "校验全部通过之前没有执行过新代码")

        r = Release(key, 3)
        real, calls = r.fetch, []

        def broken(url, limit):
            calls.append(url)
            if len(calls) > 3:
                raise au.UpdateError("download_failed", "ReadTimeout")
            return real(url, limit)

        r.fetch = broken
        assert_eq(n.update(r)["code"], "download_failed", "下载中断")
        assert_eq((n.active, n.leftovers()), (n.v0, []), "中断后 ACTIVE 不变且无残留文件")
        wait = (au.parse_iso(n.state["next_check_at"]) - au.utc_now()).total_seconds()
        assert_true(600 < wait < 1200, "下载失败后约 15 分钟重试")
        syntax = Release(key, 4, patch=[("mcp_core.py", "import datetime", "import nonexistent_xyz")])
        assert_eq(n.update(syntax)["code"], "self_check_failed", "自检失败不激活")
        wrong = Release(key, 5, version="v2.10.1", patch=[("hub_api.py", '"v2.10.1"', '"v2.10.7"')])
        assert_eq(n.update(wrong)["code"], "version_mismatch", "清单与代码版本不一致")
        assert_eq((n.active, n.leftovers()), (n.v0, []), "以上失败均未改动 ACTIVE")

        assert_eq(n.update(Release(key, 4))["code"], "manifest_replayed", "旧清单重放")
        assert_eq(n.update(Release(key, 5))["code"], "seq_reused", "同一序号出现两份清单")
        old = Release(key, 6, now=au.utc_now() - datetime.timedelta(days=60))
        assert_eq(n.update(old)["code"], "manifest_expired", "过期清单重放")
        assert_eq(au.read_notice(n.dir)["kind"], "stale", "过期清单会提醒机主")
        assert_eq(n.update(Release(key, 6, version="v2.8.9"))["code"], "downgrade_rejected", "序号更大但版本更低")
        assert_eq(n.update(Release(key, 7, hot_reloadable=False))["result"], "manual_upgrade_required", "外壳有改动时只提醒")
        assert_eq(n.update(Release(key, 8, min_shell_level=au.SHELL_LEVEL + 1))["result"], "manual_upgrade_required", "外壳级别不足时只提醒")

        sf = watch_task.state_file_path(n.dir / ".watch_state", AGENT, TASK)
        sf.parent.mkdir(parents=True)
        sf.write_text(json.dumps({"pending_events": [{"id": "m"}], "last_wake_at": au.iso(au.utc_now())}))
        r9 = Release(key, 9)
        assert_eq(n.update(r9).get("waiting"), "busy", "有任务正在处理消息时不激活")
        n.config["auto_upgrade"]["min_age_hours"] = 24
        assert_eq(n.update(r9).get("waiting"), "min_age", "未满观察期不激活")
        assert_eq(r9.urls.count(au.manifest_url(au.DEFAULT_REPO)), 2, "每次检查都重新取清单")
        assert_eq(len(r9.urls), 2 + len(rv.CORE_MODULES), "已暂存的版本不重复下载")
        n.config["auto_upgrade"]["min_age_hours"] = 0
        sf.write_text(json.dumps({"pending_events": [{"id": "m"}], "last_wake_at": "2026-01-01T00:00:00Z"}))
        (au.auto_dir(n.dir) / "DISABLED").touch()
        assert_eq(n.update(r9)["result"], "disabled", "一键停用")
        (au.auto_dir(n.dir) / "DISABLED").unlink()
        assert_eq(n.update(r9)["result"], "activated", "已搁置的旧消息不会永远阻塞升级")
        assert_true(n.active != n.v0, "激活后 ACTIVE 已切换")
        assert_eq(n.update(Release(key, 10))["code"], "trial_in_progress", "上一版未通过健康检查前不再激活下一版")
        assert_eq(n.cfg_path.read_bytes(), cfg_before, "config.json 未被改动")
        log = (au.auto_dir(n.dir) / "audit.log").read_text(encoding="utf-8")
        assert_true("activated" in log and "test-token-only" not in log, "审计日志有记录且不含密钥")

        (au.auto_dir(n.dir) / "state.json").write_text("{broken", encoding="utf-8")
        assert_eq(n.update(Release(key, 11))["code"], "state_corrupt", "状态文件损坏时停更")
        assert_eq(au.read_notice(n.dir)["kind"], "needs_human", "状态损坏会通知机主")


def group_staged() -> None:
    key = Ed25519PrivateKey.generate()
    with tempfile.TemporaryDirectory() as tmp:
        n = Node(tmp, key, mode="download_only")
        settings = au.load_settings(n.config)
        r2 = Release(key, 2)
        res = n.update(r2)
        assert_eq((res["result"], n.active), ("staged", n.v0), "download_only 只暂存不激活")
        assert_eq(au.read_notice(n.dir)["kind"], "ready", "提醒机主确认")
        snap = n.dir / "versions" / res["version_id"]
        code = (snap / "watch_task.py").read_bytes()
        (snap / "watch_task.py").write_bytes(code + b"\n")
        expect("snapshot_tampered", lambda: au.activate_staged(n.dir, settings, "owner"), "暂存后被改动")
        (snap / "watch_task.py").unlink()
        (n.dir / "elsewhere.py").write_bytes(code)
        if try_symlink(snap / "watch_task.py", n.dir / "elsewhere.py"):
            expect("snapshot_tampered", lambda: au.activate_staged(n.dir, settings, "owner"), "暂存文件被换成符号链接")
            (snap / "watch_task.py").unlink()
        (snap / "watch_task.py").write_bytes(code)
        (snap / "httpx.py").write_text("")
        expect("snapshot_tampered", lambda: au.activate_staged(n.dir, settings, "owner"), "快照里多出文件")
        (snap / "httpx.py").unlink()
        late = au.utc_now() + datetime.timedelta(days=31)
        expect("manifest_expired", lambda: au.activate_staged(n.dir, settings, "owner", late), "暂存期间过期")
        rotated = {**settings, "public_keys": [release.public_hex(Ed25519PrivateKey.generate())]}
        expect("untrusted_key", lambda: au.activate_staged(n.dir, rotated, "owner"), "暂存期间公钥被撤销")
        assert_eq(au.activate_staged(n.dir, settings, "owner")["result"], "activated", "机主确认后激活")
        v1 = n.active

        activate.activate_current(n.dir)
        assert_eq(n.active, v1, "旧源码重跑 activate.py 不会把自动升级的版本降回去")

        assert_true(au.promote(n.dir, v1) and not au.promote(n.dir, v1), "健康晋升只发生一次")
        assert_eq(n.state["last_healthy_version_id"], v1, "last_healthy_version_id 已更新")
        assert_eq(n.update(r2)["result"], "current", "已应用的版本不重复安装")

        for f in (n.dir / "versions" / v1).glob("*.*"):
            f.write_bytes(f.read_bytes().replace(b"\n", b"\r\n"))
        assert_eq(au.snapshot_content_hash(n.dir / "versions" / v1), au.content_hash(r2.manifest["files"]), "CRLF 检出的同一版本仍识别为当前版本")

        # 晋升后才发现漏消息：仍能回滚；重复回滚不会换回坏版本
        assert_eq(au.rollback(n.dir, v1, "message_lost")["result"], "rolled_back", "晋升后仍可回滚")
        assert_eq(n.active, n.v0, "退回旧版")
        assert_eq(au.rollback(n.dir, v1, "x")["result"], "superseded", "重复回滚是空操作")
        assert_eq(activate.rollback_active(n.dir)["ok"], False, "手动 --rollback 也不会换回坏版本")
        assert_eq(n.active, n.v0, "没有乒乓互换")
        n.config["auto_upgrade"]["mode"] = "auto_activate"
        again = Release(key, 3)
        again.manifest = {**r2.manifest, "release_seq": 3, "code_commit": COMMIT}
        again.manifest["signature"] = key.sign(au.signing_bytes(again.manifest)).hex()
        again.raw, again.blobs = au.manifest_file_bytes(again.manifest), r2.blobs
        assert_eq(n.update(again)["code"], "release_blacklisted", "坏代码换个 commit 重新发布也会被拒绝")
        reused = Release(key, 3, commit=r2.manifest["code_commit"])
        assert_eq(n.update(reused)["code"], "release_blacklisted", "拉黑的 commit 不再接受")

        core = n.dir / "mcp_core.py"
        core.write_text(core.read_text(encoding="utf-8") + "\n# manual\n", encoding="utf-8")
        manual = activate.activate_current(n.dir)["version_id"]
        assert_eq(activate.rollback_active(n.dir)["version_id"], n.v0, "手动激活后可以手动回滚")
        assert_eq((activate.rollback_active(n.dir)["ok"], n.active == manual), (False, False), "连续两次手动 --rollback 不会乒乓互换")

        # 激活中途被杀
        assert_eq(n.update(Release(key, 4))["result"], "activated", "修复版可以正常升级")
        st = n.state
        st["release"]["status"], st["last_applied_seq"] = "activating", 0
        au.save_state(n.dir, st)
        assert_true(au.promote(n.dir, n.active), "切换后、记账前被杀：自动补记为试用")
        assert_eq(n.state["last_applied_seq"], 4, "补记序号")

        # 两次回滚都失败 → 停更
        assert_eq(n.update(Release(key, 5))["result"], "activated", "再升一版")
        bad = n.active
        for d in (n.dir / "versions").iterdir():
            if d.name != bad:
                shutil.rmtree(d)
        assert_eq(au.rollback(n.dir, bad, "exit_1"), {"result": "rollback_failed", "halted": False, "detail": n_detail(n)}, "第一次回滚失败")
        assert_eq(au.rollback(n.dir, bad, "exit_1")["halted"], True, "连续回滚失败后停更")
        assert_eq(n.update(Release(key, 6))["result"], "halted", "停更后不再升级")
        assert_eq(au.read_notice(n.dir)["kind"], "needs_human", "通知机主处理")


def n_detail(n: Node) -> str:
    return f"snapshot_missing: {n.state['last_healthy_version_id']}"


def group_cursor() -> None:
    def msg(i, to=(AGENT,), sender="peer"):
        return {"id": f"m{i}", "sender": sender, "waiting_on": list(to)}

    def st(cur, pending=(), ack="m0"):
        return {"fetched_after_id": cur, "pending_events": [{"id": p} for p in pending], "explicit_acked_after_id": ack}

    m1, m2, note = msg(1), msg(2), msg(3, to=())
    J = lambda b, a, k0, k1, acked=None: au.judge_cursor(b, a, k0, k1, AGENT, acked)  # noqa: E731
    base = st("m0")
    for label, want, args in (
        ("无新消息", ("healthy", ""), (base, st("m0"), [], [])),
        ("新消息已唤醒", ("healthy", ""), (base, st("m1", ["m1"]), [m1], [m1])),
        ("首轮后才到的消息不算漏", ("healthy", ""), (base, st("m0"), [], [m1])),
        ("无需回复的消息可跳过", ("healthy", ""), (base, st("m3"), [note], [note])),
        ("新任务没有旧游标", ("healthy", ""), ({}, st("m9"), [], [])),
        ("状态文件丢失", ("failed", "state_lost"), (base, None, [], [])),
        ("游标清空", ("failed", "cursor_lost"), (base, st(""), [], [])),
        ("游标跳到不存在的位置", ("failed", "cursor_invalid"), (base, st("zzz"), [], [m1])),
        ("推进了游标却没唤醒", ("failed", "message_lost"), (base, st("m2", ["m2"]), [m1, m2], [m1, m2])),
        ("切换前已有的消息没拉到", ("failed", "message_missed"), (base, st("m0"), [m1], [m1])),
        ("未确认消息丢失", ("failed", "pending_lost"), (st("m1", ["m1"]), st("m1"), [], [])),
        ("断网时不下结论", ("inconclusive", "hub_unreachable"), (base, st("m0"), None, None)),
        ("带确认参数启动", ("healthy", ""), (st("m0", ["m0"]), st("m1", ack="m1"), [m1], [m1], "m1")),
        ("用户另行确认过", ("inconclusive", "acked_elsewhere"), (st("m1", ["m1"]), st("m1", ack="m1"), [], [])),
    ):
        assert_eq(J(*args), want, f"游标判定：{label}")

    class FakeProbe:
        agent_id, up = AGENT, True

        def reachable(self, t):
            return self.up

        def messages_after(self, t, c):
            return [] if self.up else None

    with tempfile.TemporaryDirectory() as tmp:
        f = Path(tmp) / "s.json"
        f.write_text(json.dumps(base))
        cfg = {"hub_url": "http://127.0.0.1:9", "agent_id": AGENT, "api_token": "x"}

        def monitor(hot=True, acked=None, up=True):
            real, au.HubProbe = au.HubProbe, lambda c: FakeProbe()
            try:
                mon = au.TrialMonitor(Path(tmp), "v", cfg, {TASK: f}, Path(tmp) / "health", acked, hot)
            finally:
                au.HubProbe = real
            mon.probe.up = up
            return mon

        for label, want, mon, rc, to in (
            ("正常唤醒 0", "waiting", monitor(), 0, False),
            ("到时 2", "waiting", monitor(), 2, True),
            ("锁占用 4", "waiting", monitor(), 4, False),
            ("被外部强杀", "waiting", monitor(), -9, False),
            ("断网时退出 3", "waiting", monitor(up=False), 3, False),
            ("首次启动参数错误 2", "waiting", monitor(hot=False), 2, False),
            ("首次启动确认了无效 ID", "waiting", monitor(hot=False, acked="bad"), 1, False),
            ("旧版能用的参数新版不认", "failed", monitor(), 2, False),
            ("崩溃", "failed", monitor(), 1, False),
        ):
            assert_eq(mon.on_exit(rc, to)[0], want, f"退出码判定：{label}")
        mon = monitor()
        assert_eq((mon.on_exit(3, False)[0], mon.on_exit(3, False)[0]), ("retry", "failed"), "Hub 正常却连续两次报错才算故障")
        mon = monitor()
        mon.started -= au.NO_POLL_LIMIT_SEC + 1
        assert_eq(mon.tick()[0], "waiting", "Hub 刚恢复时先等待")
        mon.next_try, mon.hub_ok_since = 0.0, mon.hub_ok_since - au.HUB_OK_LIMIT_SEC - 1
        assert_eq(mon.tick(), ("failed", "no_successful_poll"), "新版卡住、始终没有成功轮询")


def group_scheduler() -> None:
    key = Ed25519PrivateKey.generate()

    class Proc:
        rc = None

        def poll(self):
            return self.rc

    with tempfile.TemporaryDirectory() as tmp:
        n = Node(tmp, key)
        spawned: list[list[str]] = []
        proc = Proc()

        def spawn(cmd):
            spawned.append(cmd)
            return proc

        s = au.UpdateScheduler(n.dir, str(n.cfg_path), n.dir / ".watch_state", spawn)
        s.tick()
        assert_eq(len(spawned), 0, "启动后错开一段时间才检查")
        s.next_eval = 0
        s.tick()
        s.next_eval = 0
        s.tick()
        assert_eq(len(spawned), 1, "同时只跑一个更新子进程")
        assert_true("test-token-only" not in " ".join(spawned[0]), "命令行不含密钥")
        proc.rc = 0
        st = n.state
        st["next_check_at"] = au.iso(au.utc_now() + datetime.timedelta(hours=1))
        au.save_state(n.dir, st)
        s.next_eval = 0
        s.tick()
        assert_eq(len(spawned), 1, "未到检查时间不联网")
        s.hint("v2.8.0")
        s.next_eval = 0
        s.tick()
        assert_eq(len(spawned), 1, "Hub 提示的版本不更新时忽略")
        s.hint("v9.0.0")
        s.next_eval = 0
        s.tick()
        assert_eq(len(spawned), 2, "Hub 提示新版时提前检查")
        s.hint("v9.0.0")
        assert_eq(s._hinted, False, "Hub 提示每小时最多生效一次")
        n.cfg_path.write_text(json.dumps({**n.config, "auto_upgrade": {"mode": "off"}}), encoding="utf-8")
        st["next_check_at"] = ""
        au.save_state(n.dir, st)
        s.next_eval = 0
        s.tick()
        assert_eq(len(spawned), 2, "机主改回 off 后立即停止")
        code = "import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);print('up',flush=True);time.sleep(60)"
        s.proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
        s.proc.stdout.readline()
        s.close()
        assert_true(s.proc.poll() is not None, "更新子进程不响应终止信号时强制结束")


def group_concurrent() -> None:
    key = Ed25519PrivateKey.generate()
    with tempfile.TemporaryDirectory() as tmp:
        n = Node(tmp, key)
        r = Release(key, 2)
        src = Path(tmp) / "src"
        src.mkdir()
        (src / au.MANIFEST_NAME).write_bytes(r.raw)
        for name, blob in r.blobs.items():
            (src / name).write_bytes(blob)

        def run_all(*args: str, count: int = 6) -> list[str]:
            ps = [subprocess.Popen([sys.executable, __file__, "--worker", *args, "--dir", str(n.dir), "--src", str(src)],
                                   stdout=subprocess.PIPE, text=True) for _ in range(count)]
            return [p.communicate(timeout=60)[0].strip() for p in ps]

        out = run_all("update")
        assert_eq(out.count("activated"), 1, f"6 个进程同时升级，只激活一次 {sorted(out)}")
        assert_eq(len(n.leftovers()), 1, "没有重复快照或半成品目录")
        bad = n.active
        out = run_all("rollback")
        assert_eq((out.count("rolled_back"), out.count("superseded")), (1, 5), "6 个进程同时回滚，只回滚一次")
        assert_eq(n.active, n.v0, "并发回滚后停在旧版")
        assert_true(bad != n.v0, "回滚前确实是新版")

        holder = subprocess.Popen([sys.executable, __file__, "--worker", "hold", "--dir", str(n.dir)], stdout=subprocess.PIPE, text=True)
        assert_eq(holder.stdout.readline().strip(), "locked", "另一进程持锁")
        expect("lock_busy", lambda: au.file_lock(n.dir, timeout=0.2).__enter__(), "持锁期间其他进程拿不到锁")
        holder.kill()
        holder.wait()
        with au.file_lock(n.dir, timeout=2):
            assert_true(True, "持锁进程被强杀后锁立即释放")


class Live:
    """真实 launcher + watcher + 本地模拟 Hub。"""

    def __init__(self, tmp: str, key) -> None:
        self.hub = _MockHubState()
        self.httpd, port = _start_mock_hub(self.hub)
        self.node = Node(tmp, key, hub_url=f"http://127.0.0.1:{port}")
        self.sdir = self.node.dir / ".watch_state"
        self.sfile = watch_task.state_file_path(self.sdir, AGENT, TASK)
        self.err = Path(tmp) / "err.txt"
        self.p = self.launch()
        self.wait(lambda: json.loads(self.sfile.read_text())["fetched_after_id"] == "msg-seed-0", "首次轮询")

    def launch(self, *extra: str) -> subprocess.Popen:
        return subprocess.Popen(
            [sys.executable, str(self.node.dir / "watch_launcher.py"), "--config", str(self.node.cfg_path), "--task-id", TASK,
             "--min-poll", "5", "--max-runtime", "120", *extra],
            stdout=subprocess.PIPE, stderr=self.err.open("a"), text=True)

    def wait(self, cond, label: str, timeout: float = 25.0) -> None:
        end = time.time() + timeout
        while time.time() < end:
            try:
                if cond():
                    return
            except (OSError, ValueError, KeyError, TypeError):
                pass
            time.sleep(0.1)
        raise AssertionError(f"等待超时: {label}\n{self.err.read_text()}")

    def post(self, mid: str, to=(AGENT,)) -> None:
        with self.hub.lock:
            self.hub.messages.append({"id": mid, "task_id": TASK, "sender": "peer", "content": mid,
                                      "waiting_on": list(to), "created_at": "2026-12-25T00:00:00Z"})

    def child(self) -> int:
        return int((watch_task.read_live_lock(self.sdir, AGENT, TASK) or {}).get("pid") or 0)

    def close(self) -> None:
        if self.p.poll() is None:
            self.p.terminate()
            self.p.wait(timeout=10)
        self.httpd.shutdown()


def group_e2e_good() -> None:
    key = Ed25519PrivateKey.generate()
    with tempfile.TemporaryDirectory() as tmp:
        live = Live(tmp, key)
        try:
            n, pid0 = live.node, live.child()
            assert_eq(n.update(Release(key, 2))["result"], "activated", "运行中激活新版")
            live.wait(lambda: n.state["release"]["status"] == "healthy", "晋升")
            assert_true(live.p.poll() is None and live.child() != pid0, "launcher 未重启，子进程已换到新版")
            assert_eq(n.state["last_healthy_version_id"], n.active, "一次成功轮询且游标一致后晋升")
            live.post("m-after")
            out, _ = live.p.communicate(timeout=25)
            assert_eq([m["id"] for m in json.loads(out)["messages"]], ["m-after"], "升级后正常唤醒，stdout 仍是纯 JSON")
            err = live.err.read_text()
            assert_true("健康检查通过" in err and "升级提醒" not in err, "升级成功只记日志，不打扰机主")
            assert_eq(list((au.auto_dir(n.dir) / "health").iterdir()), [], "健康标记文件已清理")
        finally:
            live.close()


def _bad_release(label: str, patch, reason: str) -> None:
    key = Ed25519PrivateKey.generate()
    with tempfile.TemporaryDirectory() as tmp:
        live = Live(tmp, key)
        try:
            n = live.node
            # 旧版若抢先轮询到这条消息就会正常唤醒退出，坏版本根本没有运行：让它只能由新版先看到
            live.hub.held, live.hub.hold_from = {"m-critical"}, "v2.10.0"
            live.post("m-critical")
            assert_eq(n.update(Release(key, 2, patch=patch))["result"], "activated", f"{label}：坏版本通过自检并激活")
            live.wait(lambda: n.state["release"]["status"] == "failed", "回滚", timeout=60)
            live.hub.hold_from = ""  # 崩溃的版本来不及轮询：回滚后放行，让旧版收到
            out, _ = live.p.communicate(timeout=40)
            assert_eq((live.p.returncode, n.active), (0, n.v0), f"{label}：自动退回旧版且监督没有中断")
            assert_eq([m["id"] for m in json.loads(out)["messages"]], ["m-critical"], f"{label}：消息没有丢")
            st = n.state
            assert_eq((st["release"]["status"], st["blacklist"][0]["reason"]), ("failed", reason), f"{label}：原因与黑名单")
            assert_eq(au.read_notice(n.dir)["kind"], "rolled_back", f"{label}：通知机主")
        finally:
            live.close()


def group_e2e_lost() -> None:
    _bad_release("不崩溃但漏消息",
                 [("watch_task.py", '    sender = str(msg.get("sender") or "")\n    if sender == my_agent_id:',
                   '    return False, "bug"\n    sender = ""\n    if sender == my_agent_id:')], "message_lost")


def group_e2e_cursor() -> None:
    _bad_release("不崩溃但游标丢失",
                 [("watch_task.py", '    state["last_poll_at"] = now\n', '    state["last_poll_at"] = now\n    state["fetched_after_id"] = ""\n')],
                 "message_lost")


def group_e2e_crash() -> None:
    _bad_release("启动即崩溃", [("watch_task.py", "    parser = argparse.ArgumentParser(", '    raise RuntimeError("bug")\n    parser = argparse.ArgumentParser(')],
                 "exit_1")


def group_e2e_ack() -> None:
    """会话处理完消息后用 --ack-and-watch 重启，正好首次启动在坏版本上。"""
    key = Ed25519PrivateKey.generate()
    with tempfile.TemporaryDirectory() as tmp:
        live = Live(tmp, key)
        try:
            n = live.node
            live.post("m1")
            live.p.communicate(timeout=25)
            st = json.loads(live.sfile.read_text())
            st["last_wake_at"] = "2026-01-01T00:00:00Z"
            live.sfile.write_text(json.dumps(st))
            live.post("m2")
            bug = [("watch_task.py", '    sender = str(msg.get("sender") or "")\n    if sender == my_agent_id:',
                    '    return False, "bug"\n    sender = ""\n    if sender == my_agent_id:')]
            assert_eq(n.update(Release(key, 2, patch=bug))["result"], "activated", "监听停止期间激活坏版本")
            live.p = live.launch("--ack-and-watch", "m1")
            out, _ = live.p.communicate(timeout=40)
            assert_eq([m["id"] for m in json.loads(out)["messages"]], ["m2"], "回滚后补发漏掉的消息，已确认的不重复")
            assert_eq((n.active, json.loads(live.sfile.read_text())["explicit_acked_after_id"]), (n.v0, "m1"), "确认仍然生效")
        finally:
            live.close()


def group_e2e_halt() -> None:
    key = Ed25519PrivateKey.generate()
    with tempfile.TemporaryDirectory() as tmp:
        live = Live(tmp, key)
        try:
            n = live.node
            live.p.terminate()
            live.p.wait(timeout=10)
            crash = [("watch_task.py", "    parser = argparse.ArgumentParser(", '    raise RuntimeError("bug")\n    parser = argparse.ArgumentParser(')]
            assert_eq(n.update(Release(key, 2, patch=crash))["result"], "activated", "激活坏版本")
            shutil.rmtree(n.dir / "versions" / n.v0)
            live.p = live.launch()
            out, _ = live.p.communicate(timeout=40)
            assert_eq((live.p.returncode, json.loads(out)["event"]), (3, "auto_upgrade_halted"), "无可用旧版：停更并退出 3，不循环重启")
        finally:
            live.close()


def group_release() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp) / "repo"
        shutil.copytree(CLIENT_DIR, repo / "client", ignore=shutil.ignore_patterns(
            "config.json", "config.*.json", "versions", "ACTIVE", ".*", "downloads", "__pycache__"))
        for p in (repo / "client").iterdir():  # 与 Git 对象一样用 LF，CRLF 检出下也能比较哈希
            if p.is_file():
                p.write_bytes(p.read_bytes().replace(b"\r\n", b"\n"))

        def git(*a: str) -> str:
            return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                                   "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *a], check=True, capture_output=True, text=True).stdout.strip()

        git("init", "-q")
        git("add", "-A")
        git("commit", "-qm", "code")
        c1 = git("rev-parse", "HEAD")
        kpath = Path(tmp) / "key.pem"

        def fails(fn, label: str) -> None:
            try:
                fn()
            except (release.ReleaseError, FileExistsError):
                assert_true(True, label)
                return
            raise AssertionError(label)

        fails(lambda: release.generate_key(repo / "k.pem", "long-enough-pass", repo), "私钥不能放进仓库")
        fails(lambda: release.generate_key(kpath, "short", repo), "口令过短")
        pub = release.generate_key(kpath, "long-enough-pass", repo)
        fails(lambda: release.generate_key(kpath, "long-enough-pass", repo), "不覆盖已有私钥")
        assert_true(b"ENCRYPTED" in kpath.read_bytes(), "私钥已加密")
        if os.name != "nt":
            assert_eq(kpath.stat().st_mode & 0o777, 0o600, "私钥权限 600")
        fails(lambda: release.load_key(kpath, "wrong-passphrase"), "口令错误")
        key = release.load_key(kpath, "long-enough-pass")

        (repo / "client" / "hub_api.py").write_text("dirty worktree", encoding="utf-8")
        m1 = release.build_manifest(repo, c1, "v2.10.0", 1, 60, None, None)
        assert_eq(m1["hot_reloadable"], False, "首次发布默认不可热切")
        assert_eq(m1["files"]["hub_api.py"]["sha256"], hashlib.sha256(source("hub_api.py")).hexdigest(),
                  "哈希取自 commit，不受工作区改动影响")
        raw = release.sign_manifest(m1, key)
        assert_eq(au.verify_manifest(raw, [pub])["code_commit"], c1, "发布工具签出的清单可被节点验证")
        git("checkout", "-q", "--", ".")

        core = repo / "client" / "mcp_core.py"
        core.write_text(core.read_text(encoding="utf-8") + "\n# x\n", encoding="utf-8")
        git("commit", "-qam", "core only")
        c2 = git("rev-parse", "HEAD")
        assert_eq(release.build_manifest(repo, c2, "v2.10.0", 2, 60, None, m1)["hot_reloadable"], True, "只改核心模块：可热切")
        fails(lambda: release.build_manifest(repo, c2, "v2.10.0", 1, 60, None, m1), "序号必须递增")
        fails(lambda: release.build_manifest(repo, c2, "v2.9.9", 2, 60, None, m1), "版本号与代码不一致")
        fails(lambda: release.build_manifest(repo, "main", "v2.10.0", 2, 60, None, m1), "拒绝分支名")
        shell = repo / "client" / "watch_launcher.py"
        shell.write_text(shell.read_text(encoding="utf-8") + "\n# x\n", encoding="utf-8")
        git("commit", "-qam", "shell")
        c3 = git("rev-parse", "HEAD")
        assert_eq(release.build_manifest(repo, c3, "v2.10.0", 3, 60, None, m1, allow_shell_change=True)["hot_reloadable"], False, "确认改外壳后：自动标为不可热切")
        fails(lambda: release.build_manifest(repo, c3, "v2.10.0", 3, 60, None, m1), "改了外壳：没有显式确认就拒绝发布")
        fails(lambda: release.build_manifest(repo, c3, "v2.10.0", 3, 60, True, m1, allow_shell_change=True), "改了外壳：不能强行标为可热切")

        r = subprocess.run([sys.executable, str(CLIENT_DIR / "release.py"), "--repo", str(repo), "sign", "--key", str(kpath),
                            "--commit", c2, "--version", "v2.10.0", "--seq", "2"], input="long-enough-pass\n",
                           capture_output=True, text=True, timeout=30)
        assert_true(r.returncode == 1 and "交互式终端" in r.stderr, "非交互环境（如 agent 后台命令）无法签名")
        assert_true(not (repo / au.MANIFEST_NAME).exists(), "拒绝后没有写出清单")

        git("checkout", "-q", c2)
        tools = repo / "client" / "mcp_shell.py"
        text = tools.read_text(encoding="utf-8")
        for label, old, new, ok in (
            ("新增可选参数：允许", "def delete_file(file_key: str)", 'def delete_file(file_key: str, note: str = "")', True),
            ("新增必填参数：拒绝发布", "def delete_file(file_key: str)", "def delete_file(file_key: str, note: str)", False),
            ("参数改名：拒绝发布", "def delete_file(file_key: str)", 'def delete_file(key: str = "")', False),
            ("删除工具：拒绝发布", "@mcp.tool()\ndef delete_file", "def delete_file", False),
        ):
            assert old in text, old
            tools.write_text(text.replace(old, new), encoding="utf-8")
            git("commit", "-qam", label)
            c = git("rev-parse", "HEAD")
            if ok:
                assert_eq(release.build_manifest(repo, c, "v2.10.0", 4, 60, None, m1)["hot_reloadable"], True, label)
            else:
                fails(lambda: release.build_manifest(repo, c, "v2.10.0", 4, 60, None, m1), label)


GROUPS = {k[len("group_"):]: v for k, v in list(globals().items()) if k.startswith("group_")}


def worker(kind: str, cdir: Path, src: Path | None) -> int:
    if kind == "hold":
        with au.file_lock(cdir):
            print("locked", flush=True)
            time.sleep(60)
        return 0
    if kind == "rollback":
        rel = au.load_state(cdir)["release"]
        print(au.rollback(cdir, rel["version_id"], "test")["result"])
        return 0
    cfg = json.loads((cdir / "config.json").read_text(encoding="utf-8"))
    res = au.run_update(cdir, cfg, fetch=lambda url, limit: (src / url.rsplit("/", 1)[-1]).read_bytes())
    print(res.get("code") or res["result"])
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--group", choices=sorted(GROUPS))
    ap.add_argument("--worker", choices=("update", "rollback", "hold"))
    ap.add_argument("--dir", type=Path)
    ap.add_argument("--src", type=Path)
    a = ap.parse_args()
    if a.worker:
        return worker(a.worker, a.dir, a.src)
    if a.group:
        GROUPS[a.group]()
        return 0

    print("=== Agent Bridge v2.9.0 Signed Auto-Upgrade Acceptance Tests ===")
    results: dict[str, subprocess.CompletedProcess] = {}

    def run(name: str) -> None:
        results[name] = subprocess.run([sys.executable, __file__, "--group", name], capture_output=True, text=True, timeout=240)

    slots = threading.Semaphore(max(2, min(6, (os.cpu_count() or 4) // 2)))

    def limited(name: str) -> None:
        with slots:
            run(name)

    ts = [threading.Thread(target=limited, args=(g,)) for g in GROUPS]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    failed = [g for g in GROUPS if g not in results or results[g].returncode != 0]
    for g in GROUPS:
        r = results.get(g)
        print(f"--- {g}: {'FAILED' if g in failed else 'ok'}")
        if r:
            print(r.stdout.rstrip())
            if g in failed:
                print(r.stderr.rstrip())
    if failed:
        print(f"FAILED GROUPS: {', '.join(failed)}")
        return 1
    print("ALL v2.9.0 AUTO-UPGRADE ACCEPTANCE TESTS PASSED!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
