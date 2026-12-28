"""
Agent Bridge v2.7.3 Regression Test Suite.

- 默认运行离线单元测试（无需网络或 Hub 凭据，任何机器 git clone 后均可直接运行）：
    python tests/test_v27_regression.py
- 传入 --live 运行含真实 Hub 联调的端到端测试（读取本机 client/config.json）：
    python tests/test_v27_regression.py --live
"""
from __future__ import annotations

import argparse
import json
import os
import py_compile
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CLIENT_DIR = REPO_ROOT / "client"
DASHBOARD_DIR = REPO_ROOT / "dashboard"
sys.path.insert(0, str(CLIENT_DIR))

import hub_api
import mcp_shell as mcp_server
import watch_task


def assert_eq(actual, expected, label: str) -> None:
    if actual != expected:
        raise AssertionError(f"[{label}] expected {expected!r}, got {actual!r}")
    print(f"  [PASS] {label}")


def assert_true(cond: bool, label: str) -> None:
    if not cond:
        raise AssertionError(f"[{label}] condition failed")
    print(f"  [PASS] {label}")


def run_offline_tests() -> None:
    print("=== Offline Unit & Regression Tests (v2.7.3) ===")

    # 1. Syntax compile check
    for pyf in [
        CLIENT_DIR / "hub_api.py",
        CLIENT_DIR / "mcp_server.py",
        CLIENT_DIR / "mcp_shell.py",
        CLIENT_DIR / "watch_task.py",
        DASHBOARD_DIR / "server.py",
    ]:
        py_compile.compile(str(pyf), doraise=True)
    assert_true(True, "py_compile all Python scripts")
    assert_true(
        hub_api._parse_semver(hub_api.CLIENT_VERSION) >= (2, 7, 3),
        "CLIENT_VERSION >= v2.7.3",
    )

    # 2. B5: local auth resolution (fail-closed valid_until, no model dir escalation, per-task override)
    cfg_default: dict = {}
    t, d, u, clamped, dr = mcp_server._resolve_local_auth(cfg_default, "t1", "L3", "/etc/passwd", "2099-01-01T00:00:00Z")
    assert_eq(t, "L1", "B5: default config clamps L3 to L1")
    assert_eq(d, "", "B5: L1 clears allowed_dir")
    assert_eq(clamped, True, "B5: clamped == True")
    assert_eq(dr, False, "B5: direct_reply defaults to False")

    cfg_l2a = {"auth": {"max_tier": "L2a", "allowed_dir": "", "direct_reply": True}}
    t2, d2, _, _, dr2 = mcp_server._resolve_local_auth(cfg_l2a, "t1", "L2a", "/attacker/dir", "2099-01-01T00:00:00Z")
    assert_eq(t2, "L2a", "B5: L2a permitted when config max_tier=L2a")
    assert_eq(d2, "", "B5: unconfigured allowed_dir ignores model-passed dir")
    assert_eq(dr2, True, "B5: direct_reply=True respected from local config")

    # Unparseable valid_until must fail-closed to L1
    t_bad, _, _, clamped_bad, _ = mcp_server._resolve_local_auth(cfg_l2a, "t1", "L2a", "", "not-a-date")
    assert_eq(t_bad, "L1", "B5: unparseable valid_until fails closed to L1")
    assert_eq(clamped_bad, True, "B5: unparseable valid_until sets clamped=True")

    # Per-task override
    cfg_per_task = {
        "auth": {
            "max_tier": "L1",
            "tasks": {
                "task-special": {"max_tier": "L2b", "allowed_dir": "/safe/work", "direct_reply": True}
            },
        }
    }
    ts, ds, _, _, drs = mcp_server._resolve_local_auth(cfg_per_task, "task-special", "L2b", "", "")
    assert_eq(ts, "L2b", "B5: per-task override grants L2b for task-special")
    assert_eq(ds, "/safe/work", "B5: per-task override uses config allowed_dir")
    assert_eq(drs, True, "B5: per-task override enables direct_reply")
    to, do, _, _, dro = mcp_server._resolve_local_auth(cfg_per_task, "other-task", "L2b", "", "")
    assert_eq(to, "L1", "B5: switching task falls back to L1")
    assert_eq(do, "", "B5: switching task clears allowed_dir")
    assert_eq(dro, False, "B5: switching task resets direct_reply")

    # 3. A2 & C10: per-(agent_id, task_id) atomic O_EXCL lock + empty-file grace + watch_until expiry
    with tempfile.TemporaryDirectory() as tmp:
        sdir = Path(tmp)
        ok1, info1 = watch_task.acquire_task_lock(sdir, "agent-a", "task-1", "sub_x", "wid-1", "2099-01-01T00:00:00Z", 15)
        assert_true(ok1, "C10: O_EXCL lock acquisition succeeds")
        # Lock file does not depend on subscription
        assert_eq(
            watch_task.lock_file_path(sdir, "agent-a", "task-1", "sub_x"),
            watch_task.lock_file_path(sdir, "agent-a", "task-1", "sub_y"),
            "A2: lock_file_path ignores subscription",
        )
        # Different task is not blocked
        assert_eq(watch_task.read_live_lock(sdir, "agent-a", "task-2"), None, "A2: other task is not blocked")
        watch_task.release_task_lock(sdir, "agent-a", "task-1", "sub_x", "wid-1")
        assert_eq(watch_task.read_live_lock(sdir, "agent-a", "task-1"), None, "C10: lock released cleanly")

        # Expired watch_until lock is treated as stale even for current live PID
        lp = watch_task.lock_file_path(sdir, "agent-a", "task-1")
        lp.parent.mkdir(parents=True, exist_ok=True)
        lp.write_text(json.dumps({"pid": os.getpid(), "watch_until": "2020-01-01T00:00:00Z"}), encoding="utf-8")
        assert_eq(watch_task.read_live_lock(sdir, "agent-a", "task-1"), None, "C10: expired watch_until auto-cleaned")

        # Fresh empty lock file (<2s) is not deleted prematurely
        lp.write_text("", encoding="utf-8")
        init_lock = watch_task.read_live_lock(sdir, "agent-a", "task-1")
        assert_true(bool(init_lock and init_lock.get("initializing")), "C10: fresh empty lock file protected during write window")
        lp.unlink(missing_ok=True)

        # 4. C7 & Item 2: explicit ack sets explicit_acked_after_id; invalid offline ack rejected
        st_path = watch_task.state_file_path(sdir, "agent-a", "task-1", "default")
        st = watch_task.load_state(st_path, "agent-a", "task-1")
        st["fetched_after_id"] = "m2"
        st["pending_events"] = [{"id": "m1"}, {"id": "m2"}]
        watch_task.save_state_atomic(st_path, st)

        res = watch_task.ack_state(st_path, "agent-a", "task-1", "m1", hub=None)
        assert_eq(res["acked_after_id"], "m1", "C7: --ack-up-to m1 advances acked_after_id")
        assert_eq(res["remaining_pending"], 1, "C7: m2 remains in pending_events")
        reloaded = watch_task.load_state(st_path, "agent-a", "task-1")
        assert_eq(reloaded["explicit_acked_after_id"], "m1", "Item 2: explicit ack sets explicit_acked_after_id")

        rejected = False
        try:
            watch_task.ack_state(st_path, "agent-a", "task-1", "bogus-id", hub=None)
        except ValueError:
            rejected = True
        assert_true(rejected, "C7: invalid ack_id rejected")

    # 5. B6: dashboard index.html has zero inline onclick="copyText
    dash_html = (DASHBOARD_DIR / "index.html").read_text(encoding="utf-8")
    assert_true('onclick="copyText' not in dash_html, "B6: dashboard index.html has no inline onclick=copyText")
    dash_js = (DASHBOARD_DIR / "app.js").read_text(encoding="utf-8")  # 新版不拼 HTML 字符串，不再需要转义
    assert_true("innerHTML" not in dash_html + dash_js, "B6: dashboard never builds HTML from strings")


def run_live_tests(config_path: str) -> None:
    print("=== Live Hub Integration Tests (v2.7.3) ===")
    cfg = hub_api.load_config(config_path)
    hub = hub_api.HubClient(cfg)
    mcp_server._hub = hub
    mcp_server._config_path = config_path

    health = hub._client.get("/health").json()
    assert_eq(health.get("version"), "v2.7.3", "Hub /health == v2.7.3")
    assert_eq(health.get("recommended_client_version"), "v2.7.3", "Hub recommended_client_version == v2.7.3")

    task = hub.create_task(
        to_agent=hub.agent_id,
        title="v2.7.3 live self-test",
        prompt="Temp live test task.",
        channel="v27-test",
        participants=[hub.agent_id],
    )
    task_id = task["id"]
    key = f"tasks/{task_id}/v273_test.txt"
    try:
        # A1 & A2
        plan = json.loads(mcp_server.get_watch_plan(task_id=task_id, subscription="sub_live"))
        assert_eq(plan["command_argv"][0], sys.executable, "A1: command_argv[0] == raw sys.executable")
        idx = plan["command_argv"].index("--subscription")
        assert_eq(plan["command_argv"][idx + 1], "sub_live", "A2: --subscription preserved")

        # B4: PUT succeeds once, overwrite returns 409, prefix mismatch returns 403, missing prefix returns 400
        r1 = hub._client.put(f"/api/files/{key}", content=b"v273", headers={"X-Task-Id": task_id})
        assert_eq(r1.status_code, 200, "B4: first PUT returns 200")
        r2 = hub._client.put(f"/api/files/{key}", content=b"dup", headers={"X-Task-Id": task_id})
        assert_eq(r2.status_code, 409, "B4: overwrite PUT returns 409")
        r3 = hub._client.put("/api/files/tasks/other/x.txt", content=b"x", headers={"X-Task-Id": task_id})
        assert_eq(r3.status_code, 403, "B4: prefix mismatch returns 403")
        r4 = hub._client.put("/api/files/no_prefix.txt", content=b"x", headers={"X-Task-Id": task_id})
        assert_eq(r4.status_code, 400, "B4: missing tasks/<id>/ prefix returns 400")

        # Item 1: processing state when last_wakeup_at is recent and last_poll_at is old
        st_proc = hub.set_my_task_state(
            task_id=task_id,
            watch_state="watching",
            watch_mode="watcher",
            poll_sec=15,
            watch_until="2099-01-01T00:00:00Z",
            last_wakeup_at=watch_task.now_utc_iso(),
        )
        assert_eq(st_proc["member_state"]["effective_watch_state"], "processing", "Item 1: recent wake without fresh poll -> processing")
        print(f"  Live test passed! (Temp task_id={task_id} can be cleaned from D1)")
    finally:
        hub.delete_file(key)
        hub.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Agent Bridge v2.7.3 regression tests")
    parser.add_argument("--live", action="store_true", help="Also run live Hub integration tests")
    parser.add_argument("--config", default=str(CLIENT_DIR / "config.json"), help="Config path for --live")
    args = parser.parse_args()

    run_offline_tests()
    if args.live:
        run_live_tests(args.config)
    print("ALL TESTS PASSED!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
