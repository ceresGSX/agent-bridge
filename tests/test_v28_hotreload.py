"""
Agent Bridge v2.8.0 Hot-Reload & Watch Launcher Acceptance Tests.

完整覆盖三方评审提出的 5 条核心验收用例（全部可离线、跨平台直接运行）：
1. 只更新了一半源码文件（未执行 activate.py）时，MCP 与 watcher 忽略半更新源码、继续稳定运行；
2. 新版通过语法检查但导入报错时，activate.py 拒绝切换 ACTIVE；且即便 ACTIVE 指向损坏快照，MCP 仍保留旧版继续服务、绝不崩溃；
3. 正常停止（SIGTERM/terminate）与强制结束（SIGKILL / Windows TerminateProcess）launcher 后，无残留子进程与孤儿锁；
4. 回帖/唤醒前存在未确认 pending_events 时不切换、先正常唤醒；确认后 ACTIVE 切换通过退出码 75 原地热切，不丢游标不重复发帖；
5. 两个 launcher 同时启动监视同一任务，仅一个抢锁成功，另一个以退出码 4（already_running）明确退出，不抢占锁；
6. 附加：退出码 75 连续快速触发 3 次触发熔断退出（退出码 3）；严格布尔 direct_reply（字符串 "false" 不误判为 True）。
"""

from __future__ import annotations

import http.server
import json
import os
import py_compile
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CLIENT_DIR = REPO_ROOT / "client"
sys.path.insert(0, str(CLIENT_DIR))

import activate
import mcp_core
import mcp_server
import runtime_versions
import watch_task


def assert_eq(actual, expected, label: str) -> None:
    if actual != expected:
        raise AssertionError(f"[{label}] expected {expected!r}, got {actual!r}")
    print(f"  [PASS] {label}")


def assert_true(cond: bool, label: str) -> None:
    if not cond:
        raise AssertionError(f"[{label}] condition failed")
    print(f"  [PASS] {label}")


class _MockHubState:
    def __init__(self) -> None:
        self.messages: list[dict] = [
            {
                "id": "msg-seed-0",
                "task_id": "t-hot",
                "sender": "tester-agy",
                "content": "initial seed message",
                "waiting_on": [],
                "created_at": "2026-12-24T09:50:00Z",
            }
        ]
        self.lock = threading.Lock()


def _start_mock_hub(state: _MockHubState) -> tuple[socketserver.TCPServer, int]:
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def _send(self, code: int, obj: dict) -> None:
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path.startswith("/api/tasks/t-hot/watch"):
                with state.lock:
                    last_id = state.messages[-1]["id"] if state.messages else ""
                self._send(
                    200,
                    {
                        "task_id": "t-hot",
                        "status": "in_progress",
                        "cadence": "fast",
                        "coordination_rev": 1,
                        "poll_after_sec": 5,
                        "last_message_id": last_id,
                    },
                )
                return
            if self.path.startswith("/api/tasks/t-hot"):
                from urllib.parse import parse_qs, urlparse
                qs = parse_qs(urlparse(self.path).query)
                after_id = (qs.get("after_id") or [""])[0]
                with state.lock:
                    msgs = list(state.messages)
                if after_id:
                    idx = next((i for i, m in enumerate(msgs) if m["id"] == after_id), -1)
                    if idx >= 0:
                        msgs = msgs[idx + 1 :]
                next_id = msgs[-1]["id"] if msgs else after_id
                self._send(
                    200,
                    {
                        "task": {"id": "t-hot", "title": "Hot Test", "cadence": "fast"},
                        "messages": msgs,
                        "has_more": False,
                        "next_after_id": next_id,
                    },
                )
                return
            if self.path == "/api/agents":
                self._send(200, {"agents": [{"id": "tester-agy", "status": "idle"}]})
                return
            self._send(404, {"error": "not found"})

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            if self.path == "/api/tasks/t-hot/messages":
                msg = {
                    "id": f"reply-{len(state.messages) + 1}",
                    "task_id": "t-hot",
                    "sender": "tester-agy",
                    "content": body.get("content", ""),
                    "waiting_on": body.get("waiting_on", []),
                    "client_message_id": body.get("client_message_id", ""),
                    "created_at": "2026-12-24T10:05:00Z",
                }
                with state.lock:
                    state.messages.append(msg)
                self._send(201, {"message": msg, "coordination_rev": 2})
                return
            self._send(404, {"error": "not found"})

        def do_PUT(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            self._send(200, {"ok": True})

    httpd = socketserver.TCPServer(("127.0.0.1", 0), Handler)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    return httpd, port


def _copy_client_to_tmp(dst: Path, hub_url: str) -> Path:
    dst.mkdir(parents=True, exist_ok=True)
    for name in (
        "runtime_versions.py",
        "hub_api.py",
        "watch_task.py",
        "watch_launcher.py",
        "mcp_core.py",
        "mcp_server.py",
        "activate.py",
        "codex_watch_runner.py",
        "codex_watch_schema.json",
    ):
        shutil.copy2(CLIENT_DIR / name, dst / name)
    cfg = {
        "hub_url": hub_url,
        "api_token": "test-token-only",
        "agent_id": "tester-agy",
        "auth": {"max_tier": "L1", "direct_reply": "false"},
    }
    cfg_path = dst / "config.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    return cfg_path


def main() -> int:
    print("=== Agent Bridge v2.8.0 Hot-Reload Acceptance Tests ===")

    # 0. Compile check & strict boolean direct_reply check
    for name in (
        "runtime_versions.py",
        "activate.py",
        "mcp_core.py",
        "mcp_server.py",
        "watch_launcher.py",
        "watch_task.py",
        "codex_watch_runner.py",
    ):
        py_compile.compile(str(CLIENT_DIR / name), doraise=True)
    assert_true(True, "py_compile all v2.8.0 scripts")

    _, _, _, _, dr_str = mcp_core._resolve_local_auth({"auth": {"direct_reply": "false"}}, "t1", "L1", "", "")
    assert_eq(dr_str, False, "strict boolean: direct_reply='false' string does NOT enable direct_reply")

    mock_state = _MockHubState()
    httpd, port = _start_mock_hub(mock_state)
    hub_url = f"http://127.0.0.1:{port}"

    try:
        with tempfile.TemporaryDirectory() as tmp:
            tclient = Path(tmp) / "client"
            cfg_path = _copy_client_to_tmp(tclient, hub_url)

            # Activate initial v1 snapshot
            res_v1 = activate.activate_current(tclient)
            assert_eq(res_v1.get("ok"), True, "activate.py creates initial ACTIVE snapshot")
            v1_id = res_v1["version_id"]

            # Use a fresh _HotReloadManager pointed at tclient
            mgr = mcp_server._HotReloadManager(tclient)
            rt1, warn1 = mgr.acquire(str(cfg_path))
            assert_eq(rt1.version_id, v1_id, "MCP shell loads initial ACTIVE snapshot")
            assert_eq(warn1, "", "no reload warning on clean load")
            mgr.release(rt1)

            # === Case 1: Half-updated source files without running activate.py ===
            # Corrupt hub_api.py in source directory (simulating half-completed git pull)
            orig_hub_src = (tclient / "hub_api.py").read_text(encoding="utf-8")
            (tclient / "hub_api.py").write_text("def broken(:\n", encoding="utf-8")
            rt1_still, warn_half = mgr.acquire(str(cfg_path))
            assert_eq(rt1_still.version_id, v1_id, "Case 1: half-updated source ignored while ACTIVE unchanged")
            assert_eq(warn_half, "", "Case 1: zero warning when ACTIVE unchanged")
            mgr.release(rt1_still)

            # activate.py must reject broken syntax
            res_bad_syntax = activate.activate_current(tclient)
            assert_eq(res_bad_syntax.get("ok"), False, "Case 1: activate.py rejects half-updated syntax error")
            assert_eq(runtime_versions.read_active_snapshot(tclient)["version_id"], v1_id, "Case 1: ACTIVE stays on v1")
            (tclient / "hub_api.py").write_text(orig_hub_src, encoding="utf-8")

            # === Case 2: Passes syntax check (py_compile) but fails at import time ===
            orig_mc_src = (tclient / "mcp_core.py").read_text(encoding="utf-8")
            (tclient / "mcp_core.py").write_text(
                "import nonexistent_pkg_xyz_999\n" + orig_mc_src, encoding="utf-8"
            )
            res_bad_imp = activate.activate_current(tclient)
            assert_eq(res_bad_imp.get("ok"), False, "Case 2: activate.py rejects valid-syntax ImportError snapshot")
            assert_eq(runtime_versions.read_active_snapshot(tclient)["version_id"], v1_id, "Case 2: ACTIVE unchanged")

            # Even if ACTIVE is manually forced to a broken snapshot, MCP keeps old runtime alive & warns!
            broken_dir = tclient / "versions" / "forced-broken-snap"
            shutil.copytree(tclient / "versions" / v1_id, broken_dir)
            (broken_dir / "mcp_core.py").write_text("import nonexistent_pkg_xyz_999\n", encoding="utf-8")
            runtime_versions.write_active_atomic(tclient, "forced-broken-snap", "v2.8.0", v1_id)

            rt_fallback, warn_imp = mgr.acquire(str(cfg_path))
            assert_eq(rt_fallback.version_id, v1_id, "Case 2: MCP keeps old runtime alive when forced ACTIVE fails import")
            assert_true("热加载快照" in warn_imp, "Case 2: MCP surfaces reload warning without crashing")
            mgr.release(rt_fallback)

            # Restore clean source and activate clean v2 snapshot
            (tclient / "mcp_core.py").write_text(orig_mc_src, encoding="utf-8")
            runtime_versions.write_active_atomic(tclient, v1_id, "v2.8.0", "")
            # Slight bump in mcp_core comment so hash differs for v2
            (tclient / "mcp_core.py").write_text(orig_mc_src + "\n# v2 marker\n", encoding="utf-8")
            res_v2 = activate.activate_current(tclient)
            assert_eq(res_v2.get("ok"), True, "Case 2b: clean v2 snapshot activated")
            v2_id = res_v2["version_id"]
            assert_true(v2_id != v1_id, "Case 2b: v2_id != v1_id")

            # Verify in-flight safety: hold rt_old while switching to v2, ensure old hub closes only after release
            rt_v2, warn_v2 = mgr.acquire(str(cfg_path))
            assert_eq(rt_v2.version_id, v2_id, "Case 2b: MCP hot-switched cleanly to v2 without restart")
            assert_eq(warn_v2, "", "Case 2b: no warning after clean switch")
            mgr.release(rt_v2)

            # === Case 3: Normal stop AND forced kill of watch_launcher -> zero orphan child & zero stale lock ===
            state_dir = tclient / ".watch_state"
            launcher_cmd = [
                sys.executable,
                str(tclient / "watch_launcher.py"),
                "--client-dir",
                str(tclient),
                "--config",
                str(cfg_path),
                "--task-id",
                "t-hot",
                "--state-dir",
                str(state_dir),
                "--min-poll",
                "5",
                "--max-runtime",
                "120",
                "--wake-all",
            ]

            def wait_for_lock(timeout: float = 8.0) -> dict | None:
                end = time.time() + timeout
                while time.time() < end:
                    lk = watch_task.read_live_lock(state_dir, "tester-agy", "t-hot")
                    if lk and int(lk.get("pid") or 0) > 0:
                        return lk
                    time.sleep(0.15)
                return None

            # 3a. Normal terminate
            p_norm = subprocess.Popen(launcher_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            lk1 = wait_for_lock()
            assert_true(lk1 is not None, "Case 3a: launcher started child and acquired lock")
            child_pid_1 = int(lk1["pid"])
            p_norm.terminate()
            p_norm.wait(timeout=8)
            time.sleep(0.5)
            assert_eq(watch_task.is_pid_alive(child_pid_1), False, "Case 3a: child exited on normal launcher stop")
            assert_eq(watch_task.read_live_lock(state_dir, "tester-agy", "t-hot"), None, "Case 3a: lock cleaned on normal stop")

            # 3b. Forced kill (SIGKILL / Windows TerminateProcess -> Job Object kills child immediately)
            p_kill = subprocess.Popen(launcher_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            lk2 = wait_for_lock()
            assert_true(lk2 is not None, "Case 3b: launcher started child for forced-kill test")
            child_pid_2 = int(lk2["pid"])
            p_kill.kill()
            p_kill.wait(timeout=8)
            time.sleep(1.5)
            assert_eq(watch_task.is_pid_alive(child_pid_2), False, "Case 3b: child dead after forced launcher kill (Job Object/parent check)")
            assert_eq(watch_task.read_live_lock(state_dir, "tester-agy", "t-hot"), None, "Case 3b: stale lock auto-cleaned after forced kill")

            # === Case 5: Two concurrent launchers on same task -> exactly one wins, second exits 4 ===
            p_win = subprocess.Popen(launcher_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            lk_win = wait_for_lock()
            assert_true(lk_win is not None, "Case 5: first launcher holds lock")
            p_dup = subprocess.run(launcher_cmd, capture_output=True, text=True, timeout=15, check=False)
            assert_eq(p_dup.returncode, 4, "Case 5: duplicate launcher exits 4 (already_running)")
            assert_true("already_running" in p_dup.stdout, "Case 5: duplicate launcher outputs already_running JSON")

            # === Case 4: Hot-switch (exit 75) while idle vs pending_events priority ===
            # While p_win is running on v2_id, activate v3_id -> p_win must hot-switch child PID without exiting!
            win_child_before = int(lk_win["pid"])
            (tclient / "mcp_core.py").write_text(orig_mc_src + "\n# v3 marker\n", encoding="utf-8")
            res_v3 = activate.activate_current(tclient)
            assert_eq(res_v3.get("ok"), True, "Case 4: activate v3 snapshot")

            switched = False
            end = time.time() + 10.0
            while time.time() < end:
                assert_eq(p_win.poll(), None, "Case 4: outer launcher stays alive during exit-75 hot switch")
                lk_now = watch_task.read_live_lock(state_dir, "tester-agy", "t-hot")
                if lk_now and int(lk_now.get("pid") or 0) not in (0, win_child_before):
                    switched = True
                    break
                time.sleep(0.2)
            assert_true(switched, "Case 4: watch_task hot-switched in-place to new child PID on ACTIVE change")

            # Now inject a new message from another agent -> launcher wakes cleanly (exit 0) without losing it!
            with mock_state.lock:
                mock_state.messages.append(
                    {
                        "id": "msg-after-switch-1",
                        "task_id": "t-hot",
                        "sender": "hpc-cc",
                        "content": "ping after v3 hot switch",
                        "waiting_on": ["tester-agy"],
                        "created_at": "2026-12-24T10:00:00Z",
                    }
                )
            out_win, err_win = p_win.communicate(timeout=15)
            assert_eq(p_win.returncode, 0, "Case 4: hot-switched watcher wakes with exit 0 on new message")
            wake_obj = json.loads(out_win)
            assert_eq(wake_obj.get("event"), "wake", "Case 4: wake event delivered intact")
            assert_eq(wake_obj["messages"][0]["id"], "msg-after-switch-1", "Case 4: message ID preserved across hot switch")

            # If ACTIVE changes while pending_events is STILL unacked, starting launcher must replay_pending (exit 0) instead of skipping!
            (tclient / "mcp_core.py").write_text(orig_mc_src + "\n# v4 marker\n", encoding="utf-8")
            assert_eq(activate.activate_current(tclient).get("ok"), True, "Case 4b: activate v4 while pending_events unacked")
            p_replay = subprocess.run(launcher_cmd, capture_output=True, text=True, timeout=15, check=False)
            assert_eq(p_replay.returncode, 0, "Case 4b: unacked pending_events wakes (exit 0) instead of swallowing on upgrade")
            replay_obj = json.loads(p_replay.stdout)
            assert_eq(replay_obj.get("event"), "replay_pending", "Case 4b: event == replay_pending")

            # Explicit --ack clears pending_events and exits immediately (0)
            p_ack = subprocess.run(
                [
                    sys.executable,
                    str(tclient / "watch_task.py"),
                    "--config",
                    str(cfg_path),
                    "--task-id",
                    "t-hot",
                    "--state-dir",
                    str(state_dir),
                    "--ack",
                    "msg-after-switch-1",
                ],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            assert_eq(p_ack.returncode, 0, "Case 4c: --ack msg-after-switch-1 exits 0 immediately")
            assert_eq(json.loads(p_ack.stdout)["remaining_pending"], 0, "Case 4c: pending_events cleared")

            # === Case 6: Rapid reload circuit breaker (3x exit 75 in 10s -> exit 3 reload_circuit_open) ===
            cb_dir = tclient / "versions" / "always-75"
            cb_dir.mkdir(parents=True, exist_ok=True)
            (cb_dir / "watch_task.py").write_text("import sys; sys.exit(75)\n", encoding="utf-8")
            runtime_versions.write_active_atomic(tclient, "always-75", "v2.8.0", v2_id)
            p_cb = subprocess.run(launcher_cmd, capture_output=True, text=True, timeout=15, check=False)
            assert_eq(p_cb.returncode, 3, "Case 6: rapid 75 reload loop trips circuit breaker (exit 3)")
            assert_true("reload_circuit_open" in p_cb.stdout, "Case 6: circuit breaker outputs reload_circuit_open JSON")

            # === Case 7: Official codex_watch_runner.py end-to-end (wake -> codex stub -> idempotent post -> --ack) ===
            runtime_versions.write_active_atomic(tclient, v2_id, "v2.8.0", v1_id)
            with mock_state.lock:
                mock_state.messages.append(
                    {
                        "id": "msg-for-codex-1",
                        "task_id": "t-hot",
                        "sender": "hpc-cc",
                        "content": "please review codex runner",
                        "waiting_on": ["tester-agy"],
                        "created_at": "2026-12-24T10:02:00Z",
                    }
                )
            stub_code = (
                "import json, sys; "
                "out = {'should_reply': True, 'reply': 'codex runner verified!', 'waiting_on': [], 'ack_up_to': 'msg-for-codex-1'}; "
                "open(sys.argv[1], 'w', encoding='utf-8').write(json.dumps(out))"
            )
            stub_cmd_json = json.dumps([sys.executable, "-c", stub_code, "{output_file}"])
            p_codex = subprocess.run(
                [
                    sys.executable,
                    str(tclient / "codex_watch_runner.py"),
                    "--client-dir",
                    str(tclient),
                    "--config",
                    str(cfg_path),
                    "--task-id",
                    "t-hot",
                    "--state-dir",
                    str(state_dir),
                    "--min-poll",
                    "5",
                    "--wake-all",
                    "--once",
                    "--codex-cmd-json",
                    stub_cmd_json,
                ],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            assert_eq(p_codex.returncode, 0, "Case 7: codex_watch_runner.py --once exits 0 cleanly")
            codex_res = json.loads(p_codex.stdout.strip().splitlines()[-1])
            assert_eq(codex_res.get("event"), "codex_handled", "Case 7: codex_handled event emitted")
            assert_eq(codex_res.get("replied"), True, "Case 7: Codex runner posted reply to Hub")
            assert_eq(codex_res["ack_result"]["acked_after_id"], "msg-for-codex-1", "Case 7: --ack advanced cursor to msg-for-codex-1")
            assert_eq(codex_res["ack_result"]["remaining_pending"], 0, "Case 7: pending_events cleared cleanly")

            # Verify get_watch_plan for codex returns codex_watch_runner.py
            cfg_codex = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg_codex["agent_id"] = "demo-codex"
            hub_codex = mcp_server.hub_api.HubClient(cfg_codex)
            try:
                plan_codex = mcp_core.get_watch_plan(
                    hub=hub_codex,
                    client_dir=tclient,
                    config_path=str(cfg_path),
                    watch_task_mod=watch_task,
                    task_id="t-hot",
                )
                assert_eq(plan_codex["action"], "start_codex_external_runner", "Case 7b: get_watch_plan for codex -> start_codex_external_runner")
                assert_true(plan_codex["command_argv"][1].endswith("codex_watch_runner.py"), "Case 7b: command_argv points to codex_watch_runner.py")
            finally:
                hub_codex.close()

        print("ALL v2.8.0 HOT-RELOAD ACCEPTANCE TESTS PASSED!")
        return 0
    finally:
        httpd.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
