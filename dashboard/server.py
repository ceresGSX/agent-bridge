"""
Agent Bridge 本地只读网络看台后端

安全与架构特性：
- 仅监听 127.0.0.1（纯本机访问，绝不暴露公网/局域网）
- 100% 只读代理（显式拒绝 POST/PUT/PATCH/DELETE，返回 405），绝不向前端泄露任何 api_token
- 零私人硬编码：历史成员映射与视角排序可通过可选 dashboard.config.json 或 AGENT_BRIDGE_DASHBOARD_CONFIG 配置
- 通过 DashboardServer 实例注入依赖，消除全局可变 PROXY 单例，完全可单测
- 递归扫描 downloads/<task_id>/ 子目录（过滤 .*.part.* 临时文件），与 hub_api.py v2.7+ 目录组织完全一致
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

import httpx

ROOT_DIR = Path(__file__).resolve().parent.parent
CLIENT_DIR = ROOT_DIR / "client"
LOCAL_DOWNLOADS_DIR = CLIENT_DIR / "downloads"
DASHBOARD_DIR = Path(__file__).resolve().parent
INDEX_HTML_PATH = DASHBOARD_DIR / "index.html"


def load_dashboard_options(config_path: Path | str | None = None) -> dict[str, Any]:
    """加载可选看台配置（如 former_task_members / preferred_agents / skip_config_files）。"""
    raw_path = str(config_path or os.environ.get("AGENT_BRIDGE_DASHBOARD_CONFIG") or "").strip()
    candidate = Path(raw_path).expanduser().resolve() if raw_path else (DASHBOARD_DIR / "dashboard.config.json")
    if not candidate.is_file():
        return {}
    try:
        data = json.loads(candidate.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def attach_former_participants(
    task: dict[str, Any],
    former_task_members: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    if not isinstance(task, dict):
        return task
    tid = str(task.get("id") or "")
    current = set(task.get("participants") or [])
    former: list[str] = []
    candidates = list((former_task_members or {}).get(tid, []))
    for field in ("from_agent", "to_agent"):
        val = str(task.get(field) or "").strip()
        if val and val != "all" and val not in current and val not in candidates:
            candidates.append(val)
    for aid in candidates:
        if aid not in current and aid not in former:
            former.append(aid)
    task["former_participants"] = former
    return task


def load_all_clients(
    client_dir: Path = CLIENT_DIR,
    skip_names: set[str] | None = None,
) -> tuple[str, dict[str, dict[str, Any]]]:
    """加载指定 client/ 下所有有效节点配置（自动跳过示例模板与占位 token）。"""
    hub_url = ""
    clients: dict[str, dict[str, Any]] = {}
    excluded = {"config.example.json"} | (skip_names or set())

    if not client_dir.is_dir():
        return hub_url, clients

    for cfg_path in sorted(client_dir.glob("config*.json")):
        if cfg_path.name in excluded:
            continue
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        agent_id = str(data.get("agent_id") or "").strip()
        token = str(data.get("api_token") or "").strip()
        url = str(data.get("hub_url") or "").strip().rstrip("/")
        if not agent_id or not token or token.startswith("REPLACE"):
            continue
        if url and not hub_url:
            hub_url = url
        clients[agent_id] = {
            "agent_id": agent_id,
            "agent_name": data.get("agent_name", agent_id),
            "hub_url": url or hub_url,
            "token": token,
            "config_file": cfg_path.name,
        }
    return hub_url, clients


class BridgeReadOnlyProxy:
    def __init__(
        self,
        *,
        client_dir: Path = CLIENT_DIR,
        downloads_dir: Path | None = None,
        options: dict[str, Any] | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.client_dir = client_dir
        self.downloads_dir = downloads_dir if downloads_dir is not None else (client_dir / "downloads")
        self.options = options if options is not None else load_dashboard_options()
        skip = set(self.options.get("skip_config_files") or [])
        self.hub_url, self.profiles = load_all_clients(client_dir=self.client_dir, skip_names=skip)
        self.former_task_members: dict[str, list[str]] = (
            self.options.get("former_task_members")
            if isinstance(self.options.get("former_task_members"), dict)
            else {}
        )
        self.preferred_agents: list[str] = (
            [str(x) for x in self.options.get("preferred_agents")]
            if isinstance(self.options.get("preferred_agents"), list)
            else []
        )
        self._owns_http = http_client is None
        self._http = http_client or httpx.Client(
            base_url=self.hub_url or "http://127.0.0.1",
            timeout=httpx.Timeout(30.0, connect=10.0),
            follow_redirects=True,
        )
        self._task_owner_cache: dict[str, str] = {}
        self._file_owner_cache: dict[str, str] = {}

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def _headers(self, agent_id: str) -> dict[str, str]:
        prof = self.profiles[agent_id]
        return {
            "Authorization": f"Bearer {prof['token']}",
            "User-Agent": f"AgentBridgeDashboard/{agent_id}",
        }

    def _ordered_agents(self, view: str = "all") -> list[str]:
        if view != "all" and view in self.profiles:
            return [view]
        out = [a for a in self.preferred_agents if a in self.profiles]
        for a in sorted(self.profiles.keys()):
            if a not in out:
                out.append(a)
        return out

    def _primary_agent(self) -> str:
        ordered = self._ordered_agents("all")
        if not ordered:
            raise ValueError("未加载任何有效 Agent 配置")
        return ordered[0]

    def get_health(self) -> dict[str, Any]:
        t0 = time.perf_counter()
        r = self._http.get("/health")
        latency_ms = round((time.perf_counter() - t0) * 1000, 1)
        r.raise_for_status()
        data = r.json()
        data["latency_ms"] = latency_ms
        data["hub_url"] = self.hub_url
        data["loaded_profiles"] = sorted(self.profiles.keys())
        return data

    def get_agents(self) -> dict[str, Any]:
        last_exc: Exception | None = None
        for aid in self._ordered_agents("all"):
            try:
                r = self._http.get("/api/agents", headers=self._headers(aid))
                if r.status_code == 200:
                    return r.json()
                r.raise_for_status()
            except Exception as exc:
                last_exc = exc
                continue
        if last_exc is not None:
            raise last_exc
        raise ValueError("未加载任何有效 Agent 配置")

    def get_tasks(self, view: str = "all") -> dict[str, Any]:
        merged: dict[str, dict[str, Any]] = {}
        for aid in self._ordered_agents(view):
            try:
                r = self._http.get("/api/tasks", params={"limit": 50}, headers=self._headers(aid))
                if r.status_code != 200:
                    continue
                for t in r.json().get("tasks", []):
                    tid = t.get("id")
                    if not tid or tid in merged:
                        continue
                    merged[tid] = attach_former_participants(t, self.former_task_members)
                    self._task_owner_cache[tid] = aid
            except Exception:
                continue

        tasks = sorted(merged.values(), key=lambda x: str(x.get("updated_at") or ""), reverse=True)
        return {"tasks": tasks, "view": view, "count": len(tasks)}

    def _pick_agent_for_task(self, task_id: str, view: str = "all") -> list[str]:
        if view != "all" and view in self.profiles:
            return [view]
        order: list[str] = []
        cached = self._task_owner_cache.get(task_id)
        if cached and cached in self.profiles:
            order.append(cached)
        for a in self._ordered_agents("all"):
            if a not in order:
                order.append(a)
        return order

    def get_task_detail(
        self,
        task_id: str,
        view: str = "all",
        after_id: str = "",
        before_id: str = "",
        limit: int = 30,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": max(1, min(limit, 100))}
        if after_id:
            params["after_id"] = after_id
        elif before_id:
            params["before_id"] = before_id

        last_err = "Task not found"
        for aid in self._pick_agent_for_task(task_id, view):
            r = self._http.get(
                f"/api/tasks/{quote(task_id, safe='')}",
                params=params,
                headers=self._headers(aid),
            )
            if r.status_code == 200:
                self._task_owner_cache[task_id] = aid
                data = r.json()
                if isinstance(data.get("task"), dict):
                    attach_former_participants(data["task"], self.former_task_members)
                data["fetched_as"] = aid
                return data
            last_err = f"HTTP {r.status_code}"
        raise ValueError(f"无法读取任务 {task_id} ({last_err})")

    def get_task_watch(self, task_id: str, view: str = "all") -> dict[str, Any]:
        for aid in self._pick_agent_for_task(task_id, view):
            r = self._http.get(
                f"/api/tasks/{quote(task_id, safe='')}/watch",
                params={"include_members": "1"},
                headers=self._headers(aid),
            )
            if r.status_code == 200:
                self._task_owner_cache[task_id] = aid
                return r.json()
        raise ValueError(f"无法监听任务 {task_id}")

    def search_messages(
        self,
        task_id: str,
        query: str,
        view: str = "all",
        limit: int = 20,
    ) -> dict[str, Any]:
        for aid in self._pick_agent_for_task(task_id, view):
            r = self._http.get(
                f"/api/tasks/{quote(task_id, safe='')}/messages/search",
                params={"q": query, "limit": max(1, min(limit, 50)), "preview_chars": 400},
                headers=self._headers(aid),
            )
            if r.status_code == 200:
                self._task_owner_cache[task_id] = aid
                return r.json()
        raise ValueError(f"无法检索任务 {task_id}")

    def get_files(self, view: str = "all", task_id: str = "") -> dict[str, Any]:
        merged: dict[str, dict[str, Any]] = {}
        params: dict[str, Any] = {"limit": 2000}
        if task_id:
            params["task_id"] = task_id

        agents_to_query = (
            self._pick_agent_for_task(task_id, view)[:1]
            if task_id and task_id in self._task_owner_cache and view == "all"
            else self._ordered_agents(view)
        )

        for aid in agents_to_query:
            try:
                r = self._http.get("/api/files", params=params, headers=self._headers(aid))
                if r.status_code != 200:
                    continue
                for f in r.json().get("files", []):
                    k = f.get("key")
                    if not k or k in merged:
                        continue
                    merged[k] = f
                    self._file_owner_cache[k] = aid
            except Exception:
                continue

        files = sorted(merged.values(), key=lambda x: str(x.get("uploaded_at") or ""), reverse=True)
        total_bytes = sum(int(f.get("size") or 0) for f in files)
        now_ts = time.time()
        expiring_24h = 0
        for f in files:
            exp = f.get("expires_at") or ""
            if exp:
                try:
                    dt = datetime.datetime.fromisoformat(exp.replace("Z", "+00:00"))
                    if dt.timestamp() - now_ts <= 86400:
                        expiring_24h += 1
                except Exception:
                    pass

        return {
            "files": files,
            "count": len(files),
            "total_bytes": total_bytes,
            "expiring_24h": expiring_24h,
            "quota_bytes": 10 * 1024 * 1024 * 1024,
            "view": view,
            "task_id": task_id,
        }

    def fetch_file_bytes(self, key: str, view: str = "all") -> tuple[bytes, str, str]:
        """只读拉取 R2 文件供浏览器下载（绝不删除远端对象）。"""
        order: list[str] = []
        cached = self._file_owner_cache.get(key)
        if view != "all" and view in self.profiles:
            order = [view]
        else:
            if cached and cached in self.profiles:
                order.append(cached)
            for a in self._ordered_agents("all"):
                if a not in order:
                    order.append(a)

        for aid in order:
            r = self._http.get(
                f"/api/files/{quote(key, safe='/')}",
                headers=self._headers(aid),
                timeout=httpx.Timeout(120.0, connect=10.0),
            )
            if r.status_code == 200:
                self._file_owner_cache[key] = aid
                ctype = r.headers.get("Content-Type") or "application/octet-stream"
                filename = Path(key).name or "download.bin"
                return r.content, ctype, filename
        raise ValueError(f"无法下载文件 {key}（可能已过期或无权限）")

    def get_local_downloads(self) -> dict[str, Any]:
        """递归扫描本地 downloads 目录（兼容 downloads/<task_id>/<file> 与顶层文件，过滤临时 .part 文件）。"""
        files: list[dict[str, Any]] = []
        total_bytes = 0
        root = self.downloads_dir
        if root.is_dir():
            resolved_root = root.resolve()
            for p in resolved_root.rglob("*"):
                if not p.is_file() or p.name.startswith("."):
                    continue
                st = p.stat()
                total_bytes += st.st_size
                mtime_iso = (
                    datetime.datetime.fromtimestamp(st.st_mtime, tz=datetime.timezone.utc)
                    .isoformat()
                    .replace("+00:00", "Z")
                )
                rel = p.relative_to(resolved_root)
                rel_posix = rel.as_posix()
                task_id = rel.parts[0] if len(rel.parts) > 1 and rel.parts[0] != "_unbound" else ""
                files.append(
                    {
                        "name": p.name,
                        "rel_path": rel_posix,
                        "task_id": task_id,
                        "size": st.st_size,
                        "modified_at": mtime_iso,
                        "local_path": str(p.resolve()),
                        "ext": p.suffix.lower().lstrip("."),
                    }
                )
        files.sort(key=lambda x: x["modified_at"], reverse=True)
        return {
            "dir": str(root.resolve()),
            "count": len(files),
            "total_bytes": total_bytes,
            "files": files,
        }


class DashboardServer(ThreadingHTTPServer):
    """带依赖注入的本地只读看台 HTTP 服务器。"""

    def __init__(
        self,
        server_address: tuple[str, int],
        proxy: BridgeReadOnlyProxy,
        index_html_path: Path = INDEX_HTML_PATH,
    ) -> None:
        self.proxy = proxy
        self.index_html_path = index_html_path
        super().__init__(server_address, DashboardHandler)


class DashboardHandler(BaseHTTPRequestHandler):
    server: DashboardServer

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _send_json(self, data: Any, status: int = 200) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _send_html(self, html_bytes: bytes) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(html_bytes)))
        self.end_headers()
        self.wfile.write(html_bytes)

    def _reject_write(self) -> None:
        self._send_json({"error": "Method Not Allowed: dashboard is strictly read-only"}, 405)

    do_POST = _reject_write
    do_PUT = _reject_write
    do_PATCH = _reject_write
    do_DELETE = _reject_write

    def do_GET(self) -> None:
        proxy = self.server.proxy
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        def q1(name: str, default: str = "") -> str:
            vals = qs.get(name)
            return vals[0] if vals else default

        try:
            if path in ("/", "/index.html"):
                if not self.server.index_html_path.is_file():
                    self._send_json({"error": "index.html not found"}, 404)
                    return
                self._send_html(self.server.index_html_path.read_bytes())
                return

            if path == "/api/health":
                self._send_json(proxy.get_health())
                return

            if path == "/api/agents":
                self._send_json(proxy.get_agents())
                return

            if path == "/api/tasks":
                self._send_json(proxy.get_tasks(view=q1("view", "all")))
                return

            if path == "/api/files":
                self._send_json(proxy.get_files(view=q1("view", "all"), task_id=q1("task_id", "")))
                return

            if path == "/api/files/download":
                key = q1("key", "").strip()
                if not key or ".." in key or key.startswith("/"):
                    self._send_json({"error": "Invalid file key"}, 400)
                    return
                content, ctype, filename = proxy.fetch_file_bytes(key, view=q1("view", "all"))
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(filename)}")
                self.send_header("Content-Length", str(len(content)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(content)
                return

            if path == "/api/local-downloads":
                self._send_json(proxy.get_local_downloads())
                return

            if path.startswith("/api/tasks/"):
                rest = path[len("/api/tasks/"):]
                parts = [p for p in rest.split("/") if p]
                if len(parts) == 1:
                    tid = parts[0]
                    limit = int(q1("limit", "30") or "30")
                    self._send_json(
                        proxy.get_task_detail(
                            tid,
                            view=q1("view", "all"),
                            after_id=q1("after_id", ""),
                            before_id=q1("before_id", ""),
                            limit=limit,
                        )
                    )
                    return
                if len(parts) == 2 and parts[1] == "watch":
                    self._send_json(proxy.get_task_watch(parts[0], view=q1("view", "all")))
                    return
                if len(parts) == 2 and parts[1] == "search":
                    q = q1("q", "").strip()
                    if not q:
                        self._send_json({"error": "Missing q"}, 400)
                        return
                    limit = int(q1("limit", "20") or "20")
                    self._send_json(proxy.search_messages(parts[0], q, view=q1("view", "all"), limit=limit))
                    return

            self._send_json({"error": "Not Found"}, 404)
        except Exception as exc:
            self._send_json({"error": str(exc)}, 502)


def main() -> int:
    parser = argparse.ArgumentParser(description="Agent Bridge Local Read-Only Dashboard")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=18765, help="Bind port (default 18765)")
    parser.add_argument("--client-dir", default=str(CLIENT_DIR), help="Path to client/ directory")
    parser.add_argument("--config", default="", help="Optional dashboard.config.json path")
    args = parser.parse_args()

    options = load_dashboard_options(args.config or None)
    proxy = BridgeReadOnlyProxy(client_dir=Path(args.client_dir).resolve(), options=options)
    if not proxy.profiles:
        print("[dashboard] 未在 client/ 下找到任何有效 config*.json", file=sys.stderr)
        proxy.close()
        return 1

    server = DashboardServer((args.host, args.port), proxy=proxy)
    print(f"Agent Bridge 本地只读看台已启动: http://{args.host}:{args.port}", flush=True)
    print(f"已加载只读视角: {', '.join(sorted(proxy.profiles.keys()))}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        proxy.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
