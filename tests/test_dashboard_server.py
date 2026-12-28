"""
Agent Bridge Local Read-Only Dashboard Tests

覆盖：
1. 去私人硬编码：默认不含任何私人节点或任务 ID，支持可选 dashboard.config.json 配置；
2. 依赖注入：DashboardServer(ThreadingHTTPServer) 注入 proxy，无全局 PROXY 单例；
3. 本地下载递归扫描修复：扫描 downloads/<task_id>/ 子目录并过滤隐藏 .part 临时文件；
4. 严格只读安全护栏：不泄露 api_token、过滤 config.example.json、拒绝路径穿越、对写方法返回 405。
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent
DASHBOARD_DIR = REPO_ROOT / "dashboard"
if str(DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(DASHBOARD_DIR))

import server as dashboard_server  # noqa: E402


def assert_eq(actual: Any, expected: Any, label: str) -> None:
    if actual != expected:
        raise AssertionError(f"[{label}] expected {expected!r}, got {actual!r}")
    print(f"  [PASS] {label}")


def assert_true(cond: bool, label: str) -> None:
    if not cond:
        raise AssertionError(f"[{label}] assertion failed")
    print(f"  [PASS] {label}")


def test_dashboard_server() -> None:
    assert_true(not hasattr(dashboard_server, "PROXY"), "无模块级全局 PROXY 单例")
    assert_true(not hasattr(dashboard_server, "FORMER_TASK_MEMBERS"), "无硬编码 FORMER_TASK_MEMBERS")

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        cdir = root / "client"
        cdir.mkdir()
        dl_dir = cdir / "downloads"
        (dl_dir / "task-abc").mkdir(parents=True)
        (dl_dir / "task-abc" / "design.pdf").write_bytes(b"%PDF-1.4")
        (dl_dir / "task-abc" / ".design.pdf.part.1234").write_bytes(b"tmp")
        (dl_dir / "_unbound").mkdir(parents=True)
        (dl_dir / "_unbound" / "note.txt").write_text("hi", encoding="utf-8")

        (cdir / "config.alpha.json").write_text(
            json.dumps({
                "agent_id": "alpha-agy",
                "agent_name": "Alpha",
                "hub_url": "http://127.0.0.1:9999",
                "api_token": "SUPER_SECRET_TOKEN_DO_NOT_LEAK",
            }),
            encoding="utf-8",
        )
        (cdir / "config.example.json").write_text(
            json.dumps({"agent_id": "example", "hub_url": "http://x", "api_token": "REPLACE_ME"}),
            encoding="utf-8",
        )

        opt_file = root / "dashboard.config.json"
        opt_file.write_text(
            json.dumps({"former_task_members": {"t1": ["retired-cc"]}, "preferred_agents": ["alpha-agy"]}),
            encoding="utf-8",
        )
        loaded_opts = dashboard_server.load_dashboard_options(opt_file)
        assert_eq(loaded_opts["former_task_members"], {"t1": ["retired-cc"]}, "load_dashboard_options 正常读取可选配置")

        def mock_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/health":
                return httpx.Response(200, json={"ok": True, "version": "v2.11.1"})
            if request.url.path == "/api/tasks":
                return httpx.Response(
                    200,
                    json={
                        "tasks": [
                            {
                                "id": "t1",
                                "from_agent": "old-node",
                                "to_agent": "alpha-agy",
                                "participants": ["alpha-agy"],
                                "updated_at": "2026-12-28T00:00:00Z",
                            }
                        ]
                    },
                )
            return httpx.Response(404, json={"error": "not found"})

        mock_http = httpx.Client(base_url="http://127.0.0.1:9999", transport=httpx.MockTransport(mock_handler))
        proxy = dashboard_server.BridgeReadOnlyProxy(
            client_dir=cdir,
            downloads_dir=dl_dir,
            options=loaded_opts,
            http_client=mock_http,
        )

        local_dl = proxy.get_local_downloads()
        names = {f["rel_path"]: f["task_id"] for f in local_dl["files"]}
        assert_eq(local_dl["count"], 2, "递归扫描命中子目录有效文件并过滤隐藏临时文件")
        assert_eq(names.get("task-abc/design.pdf"), "task-abc", "正确提取子目录 task_id")
        assert_eq(names.get("_unbound/note.txt"), "", "_unbound 目录 task_id 为空")

        srv = dashboard_server.DashboardServer(("127.0.0.1", 0), proxy=proxy)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=5.0) as c:
                r_health = c.get("/api/health")
                assert_eq(r_health.status_code, 200, "GET /api/health 返回 200")
                assert_true("SUPER_SECRET_TOKEN" not in r_health.text, "响应绝不泄露 api_token")
                assert_eq(r_health.json()["loaded_profiles"], ["alpha-agy"], "正确过滤 config.example.json")

                r_tasks = c.get("/api/tasks")
                assert_eq(r_tasks.status_code, 200, "GET /api/tasks 返回 200")
                assert_eq(
                    r_tasks.json()["tasks"][0]["former_participants"],
                    ["retired-cc", "old-node"],
                    "可选配置 former_task_members 生效",
                )

                r_dl = c.get("/api/local-downloads")
                assert_eq(r_dl.status_code, 200, "GET /api/local-downloads 返回 200")
                assert_eq(r_dl.json()["count"], 2, "HTTP 接口返回递归扫描结果")

                r_trav = c.get("/api/files/download", params={"key": "../secret"})
                assert_eq(r_trav.status_code, 400, "下载接口拒绝路径穿越 ..")

                r_abs = c.get("/api/files/download", params={"key": "/etc/passwd"})
                assert_eq(r_abs.status_code, 400, "下载接口拒绝绝对路径")

                for method in ("POST", "PUT", "PATCH", "DELETE"):
                    r_w = c.request(method, "/api/tasks")
                    assert_eq(r_w.status_code, 405, f"{method} 请求被只读看台返回 405 拦截")
        finally:
            srv.shutdown()
            srv.server_close()
            mock_http.close()


def test_get_agents_fallback() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        cdir = Path(tmp) / "client"
        cdir.mkdir()
        (cdir / "config_a_revoked.json").write_text(
            json.dumps({"hub_url": "https://mock.hub", "agent_id": "a-revoked", "api_token": "BAD_TOKEN"}),
            encoding="utf-8",
        )
        (cdir / "config_b_valid.json").write_text(
            json.dumps({"hub_url": "https://mock.hub", "agent_id": "b-valid", "api_token": "GOOD_TOKEN"}),
            encoding="utf-8",
        )

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/agents":
                if request.headers.get("Authorization") == "Bearer GOOD_TOKEN":
                    return httpx.Response(200, json={"agents": [{"id": "b-valid", "status": "active"}]})
                return httpx.Response(403, json={"error": "Forbidden"})
            return httpx.Response(404, json={"error": "Not Found"})

        mock_http = httpx.Client(base_url="https://mock.hub", transport=httpx.MockTransport(handler))
        proxy = dashboard_server.BridgeReadOnlyProxy(client_dir=cdir, options={}, http_client=mock_http)
        try:
            data = proxy.get_agents()
            assert_eq(len(data["agents"]), 1, "首个视角 403 时 get_agents 自动回退到下一个有效视角")
            assert_eq(data["agents"][0]["id"], "b-valid", "回退后返回正确节点列表")
        finally:
            mock_http.close()


def main() -> int:
    print("=== Agent Bridge Dashboard Server Tests ===")
    test_dashboard_server()
    test_get_agents_fallback()
    print("ALL DASHBOARD SERVER TESTS PASSED!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
