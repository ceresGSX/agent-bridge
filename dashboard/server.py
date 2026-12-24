"""
Agent Bridge 本地只读网络看台后端 (v1.1)
- 仅监听 127.0.0.1（纯本机访问，绝不暴露公网/局域网）
- 100% 只读代理（无任何写接口），聚合本机 client/config*.json 可见视角，绝不向前端泄露任何 api_token
- 支持 R2 云端文件清单、只读流式下载（绝不删远端）、以及本机 client/downloads 缓存清单
"""

from __future__ import annotations

import argparse
import datetime
import json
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


# 曾参与过协作、现已停用/吊销权限的历史节点映射（仅用于看台只读追溯展示，绝不授予任何访问权限）
FORMER_TASK_MEMBERS: dict[str, list[str]] = {
    "90ce1df3-95f": ["bigbrother-cc"],
    "4fbfb94c-771": ["bigbrother-cc"],
    "6a984913-67e": ["bigbrother-cc"],
    "573c02d1-4f1": ["bigbrother-cc"],
    "2e7ab7fb-9b2": ["bigbrother-cc"],
}


def attach_former_participants(task: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(task, dict):
        return task
    tid = str(task.get("id") or "")
    current = set(task.get("participants") or [])
    former: list[str] = []
    # 从已知历史映射 + from_agent/to_agent 推导已退出/停用但曾参与过的节点
    candidates = list(FORMER_TASK_MEMBERS.get(tid, []))
    for field in ("from_agent", "to_agent"):
        val = str(task.get(field) or "").strip()
        if val and val != "all" and val not in current and val not in candidates:
            candidates.append(val)
    for aid in candidates:
        if aid not in current and aid not in former:
            former.append(aid)
    task["former_participants"] = former
    return task


def load_all_clients() -> tuple[str, dict[str, dict[str, Any]]]:
    """加载本机 client/ 下所有有效节点配置（排除 example 和旧测试 cc-us）。"""
    hub_url = "https://agent-bridge-hub.ceresgsx.workers.dev"
    clients: dict[str, dict[str, Any]] = {}
    skip_names = {"config.example.json", "config.cc-us.json"}

    for cfg_path in sorted(CLIENT_DIR.glob("config*.json")):
        if cfg_path.name in skip_names:
            continue
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        agent_id = str(data.get("agent_id") or "").strip()
        token = str(data.get("api_token") or "").strip()
        url = str(data.get("hub_url") or "").strip().rstrip("/")
        if not agent_id or not token or token.startswith("REPLACE"):
            continue
        if url:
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
    def __init__(self) -> None:
        self.hub_url, self.profiles = load_all_clients()
        self._http = httpx.Client(
            base_url=self.hub_url,
            timeout=httpx.Timeout(30.0, connect=10.0),
            follow_redirects=True,
        )
        self._task_owner_cache: dict[str, str] = {}
        self._file_owner_cache: dict[str, str] = {}

    def _headers(self, agent_id: str) -> dict[str, str]:
        prof = self.profiles[agent_id]
        return {
            "Authorization": f"Bearer {prof['token']}",
            "User-Agent": f"AgentBridgeDashboard/{agent_id}",
        }

    def _ordered_agents(self, view: str = "all") -> list[str]:
        if view != "all" and view in self.profiles:
            return [view]
        preferred = ["hpc-cc", "limengyu-agy", "yizhen-agy", "yizhen-codex", "fengyu-agy", "fengyu-codex"]
        out = [a for a in preferred if a in self.profiles]
        for a in self.profiles:
            if a not in out:
                out.append(a)
        return out

    def _primary_agent(self) -> str:
        if "limengyu-agy" in self.profiles:
            return "limengyu-agy"
        return next(iter(self.profiles.keys()))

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
        aid = self._primary_agent()
        r = self._http.get("/api/agents", headers=self._headers(aid))
        r.raise_for_status()
        return r.json()

    def get_tasks(self, view: str = "all") -> dict[str, Any]:
        merged: dict[str, dict[str, Any]] = {}
        for aid in self._ordered_agents(view):
            try:
                r = self._http.get(
                    "/api/tasks",
                    params={"limit": 50},
                    headers=self._headers(aid),
                )
                if r.status_code != 200:
                    continue
                for t in r.json().get("tasks", []):
                    tid = t.get("id")
                    if not tid:
                        continue
                    if tid not in merged:
                        merged[tid] = attach_former_participants(t)
                        self._task_owner_cache[tid] = aid
            except Exception:
                continue

        tasks = sorted(
            merged.values(),
            key=lambda x: str(x.get("updated_at") or ""),
            reverse=True,
        )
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
                    attach_former_participants(data["task"])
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
                    if not k:
                        continue
                    if k not in merged:
                        merged[k] = f
                        self._file_owner_cache[k] = aid
            except Exception:
                continue

        files = sorted(
            merged.values(),
            key=lambda x: str(x.get("uploaded_at") or ""),
            reverse=True,
        )
        total_bytes = sum(int(f.get("size") or 0) for f in files)
        now_ts = time.time()
        expiring_24h = 0
        for f in files:
            exp = f.get("expires_at") or ""
            if exp:
                try:
                    dt = datetime.datetime.fromisoformat(exp.replace("Z", "+00:00"))
                    rem = dt.timestamp() - now_ts
                    if rem <= 86400:
                        expiring_24h += 1
                except Exception:
                    pass

        return {
            "files": files,
            "count": len(files),
            "total_bytes": total_bytes,
            "expiring_24h": expiring_24h,
            "quota_bytes": 10 * 1024 * 1024 * 1024,  # 10 GB R2 free tier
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
        files: list[dict[str, Any]] = []
        total_bytes = 0
        if LOCAL_DOWNLOADS_DIR.is_dir():
            for p in LOCAL_DOWNLOADS_DIR.iterdir():
                if not p.is_file():
                    continue
                st = p.stat()
                total_bytes += st.st_size
                mtime_iso = datetime.datetime.fromtimestamp(
                    st.st_mtime, tz=datetime.timezone.utc
                ).isoformat().replace("+00:00", "Z")
                files.append(
                    {
                        "name": p.name,
                        "size": st.st_size,
                        "modified_at": mtime_iso,
                        "local_path": str(p.resolve()),
                        "ext": p.suffix.lower().lstrip("."),
                    }
                )
        files.sort(key=lambda x: x["modified_at"], reverse=True)
        return {
            "dir": str(LOCAL_DOWNLOADS_DIR.resolve()),
            "count": len(files),
            "total_bytes": total_bytes,
            "files": files,
        }


PROXY: BridgeReadOnlyProxy | None = None


class DashboardHandler(BaseHTTPRequestHandler):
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

    def do_GET(self) -> None:
        assert PROXY is not None
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        def q1(name: str, default: str = "") -> str:
            vals = qs.get(name)
            return vals[0] if vals else default

        try:
            if path in ("/", "/index.html"):
                if not INDEX_HTML_PATH.is_file():
                    self._send_json({"error": "index.html not found"}, 404)
                    return
                self._send_html(INDEX_HTML_PATH.read_bytes())
                return

            if path == "/api/health":
                self._send_json(PROXY.get_health())
                return

            if path == "/api/agents":
                self._send_json(PROXY.get_agents())
                return

            if path == "/api/tasks":
                self._send_json(PROXY.get_tasks(view=q1("view", "all")))
                return

            if path == "/api/files":
                self._send_json(PROXY.get_files(view=q1("view", "all"), task_id=q1("task_id", "")))
                return

            if path == "/api/files/download":
                key = q1("key", "").strip()
                if not key or ".." in key:
                    self._send_json({"error": "Invalid file key"}, 400)
                    return
                content, ctype, filename = PROXY.fetch_file_bytes(key, view=q1("view", "all"))
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(filename)}")
                self.send_header("Content-Length", str(len(content)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(content)
                return

            if path == "/api/local-downloads":
                self._send_json(PROXY.get_local_downloads())
                return

            if path.startswith("/api/tasks/"):
                rest = path[len("/api/tasks/"):]
                parts = [p for p in rest.split("/") if p]
                if len(parts) == 1:
                    tid = parts[0]
                    limit = int(q1("limit", "30") or "30")
                    self._send_json(
                        PROXY.get_task_detail(
                            tid,
                            view=q1("view", "all"),
                            after_id=q1("after_id", ""),
                            before_id=q1("before_id", ""),
                            limit=limit,
                        )
                    )
                    return
                if len(parts) == 2 and parts[1] == "watch":
                    self._send_json(PROXY.get_task_watch(parts[0], view=q1("view", "all")))
                    return
                if len(parts) == 2 and parts[1] == "search":
                    q = q1("q", "").strip()
                    if not q:
                        self._send_json({"error": "Missing q"}, 400)
                        return
                    limit = int(q1("limit", "20") or "20")
                    self._send_json(PROXY.search_messages(parts[0], q, view=q1("view", "all"), limit=limit))
                    return

            self._send_json({"error": "Not Found"}, 404)
        except Exception as exc:
            self._send_json({"error": str(exc)}, 502)


def main() -> int:
    global PROXY
    parser = argparse.ArgumentParser(description="Agent Bridge Local Read-Only Dashboard")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=18765, help="Bind port (default 18765)")
    args = parser.parse_args()

    PROXY = BridgeReadOnlyProxy()
    if not PROXY.profiles:
        print("[dashboard] 未在 client/ 下找到任何有效 config*.json", file=sys.stderr)
        return 1

    server = ThreadingHTTPServer((args.host, args.port), DashboardHandler)
    print(f"Agent Bridge 本地只读看台已启动: http://{args.host}:{args.port}", flush=True)
    print(f"已加载只读视角: {', '.join(sorted(PROXY.profiles.keys()))}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
