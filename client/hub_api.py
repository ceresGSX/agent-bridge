"""
Agent Bridge Hub HTTPS 客户端封装 (v2.7.0)。
纯标准 HTTPS (443) 出站请求，无任何入站监听或隧道依赖。
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import quote

import httpx

CLIENT_VERSION = "v2.10.0"
MAX_WORKER_UPLOAD_BYTES = 95 * 1024 * 1024  # 95 MB 预检阈值（Cloudflare Worker 单请求上限 100 MB）
STREAM_CHUNK_SIZE = 1024 * 1024  # 1 MB


def _parse_semver(ver: str) -> tuple[int, int, int]:
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", str(ver or ""))
    if not m:
        return (0, 0, 0)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))


def load_config(config_path: str | None = None) -> dict[str, Any]:
    path = config_path or os.environ.get("AGENT_BRIDGE_CONFIG")
    if not path:
        path = str(Path(__file__).resolve().parent / "config.json")
    cfg_file = Path(path)
    if not cfg_file.exists():
        raise FileNotFoundError(
            f"配置文件不存在: {cfg_file}。请先复制 config.example.json 为 config.json 并填好配置。"
        )
    with cfg_file.open("r", encoding="utf-8-sig") as f:
        return json.load(f)


def _compute_file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(STREAM_CHUNK_SIZE)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _iter_file_chunks(path: Path) -> Iterator[bytes]:
    with path.open("rb") as f:
        while True:
            chunk = f.read(STREAM_CHUNK_SIZE)
            if not chunk:
                break
            yield chunk


def _sanitize_filename(raw_name: str) -> str:
    normalized = str(raw_name or "").replace("\\", "/")
    base = normalized.rsplit("/", 1)[-1].strip()
    base = re.sub(r"[\x00-\x1f<>:\"|?*]", "_", base)
    if not base or base in (".", ".."):
        base = f"download-{uuid.uuid4().hex[:8]}"
    return base


def _sanitize_subdir(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]", "_", str(raw or "").strip())
    if not cleaned or cleaned in (".", ".."):
        return "_unbound"
    return cleaned


def _resolve_non_colliding_path(base_dir: Path, filename: str) -> Path:
    base_resolved = base_dir.resolve()
    candidate = (base_resolved / filename).resolve()
    if candidate.parent != base_resolved:
        raise ValueError(f"非法文件名，拒绝写入 downloads 目录外: {filename}")
    if not candidate.exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    for _ in range(16):
        alt = (base_resolved / f"{stem}_{uuid.uuid4().hex[:6]}{suffix}").resolve()
        if alt.parent == base_resolved and not alt.exists():
            return alt
    raise RuntimeError(f"无法为重名文件生成唯一落盘路径: {filename}")


def _default_client_dir() -> Path:
    here = Path(__file__).resolve().parent
    # 若从 client/versions/<ver>/ 快照目录加载，自动回到上两级 client/ 根目录，绝不把数据写入快照目录
    if here.parent.name == "versions":
        return here.parent.parent
    return here


class HubClient:
    def __init__(self, config: dict[str, Any], client_dir: Path | str | None = None):
        self.config = config
        self.client_dir = Path(client_dir).resolve() if client_dir else _default_client_dir()
        self.base_url = config["hub_url"].rstrip("/")
        self.api_token = config["api_token"]
        self.agent_id = config["agent_id"]
        self.client_version = CLIENT_VERSION
        self.last_hub_version = ""
        self.last_recommended_client = ""
        self.last_release_commit = ""
        self.headers = {
            "Authorization": f"Bearer {self.api_token}",
            "User-Agent": f"AgentBridge/{self.agent_id} ({CLIENT_VERSION})",
            "X-Client-Version": CLIENT_VERSION,
        }
        self._client = httpx.Client(
            base_url=self.base_url,
            headers=self.headers,
            timeout=httpx.Timeout(60.0, connect=15.0),
            follow_redirects=True,
        )

    def _capture_version_headers(self, resp: httpx.Response) -> None:
        hv = (resp.headers.get("X-Hub-Version") or "").strip()
        rv = (resp.headers.get("X-Recommended-Client") or "").strip()
        if hv:
            self.last_hub_version = hv
        if rv:
            self.last_recommended_client = rv
        self.last_release_commit = (resp.headers.get("X-Release-Commit") or "").strip()[:40]

    def check_health(self) -> dict[str, Any]:
        r = self._client.get("/health")
        self._capture_version_headers(r)
        r.raise_for_status()
        data = r.json()
        hub_ver = str(data.get("version") or self.last_hub_version or "")
        rec_ver = str(data.get("recommended_client_version") or self.last_recommended_client or "")
        data["client_version"] = self.client_version
        data["upgrade_recommended"] = bool(
            rec_ver and _parse_semver(self.client_version) < _parse_semver(rec_ver)
        )
        if hub_ver:
            self.last_hub_version = hub_ver
        if rec_ver:
            self.last_recommended_client = rec_ver
        return data

    def close(self) -> None:
        self._client.close()

    def heartbeat(self, status: str = "idle") -> dict[str, Any]:
        payload = {
            "id": self.agent_id,
            "name": self.config.get("agent_name", self.agent_id),
            "role": self.config.get("agent_role", ""),
            "capabilities": self.config.get("capabilities", ""),
            "status": status,
        }
        r = self._client.post("/api/agents/heartbeat", json=payload)
        self._capture_version_headers(r)
        r.raise_for_status()
        return r.json()

    def list_agents(self) -> list[dict[str, Any]]:
        r = self._client.get("/api/agents")
        self._capture_version_headers(r)
        r.raise_for_status()
        return r.json().get("agents", [])

    def create_task(
        self,
        to_agent: str,
        title: str,
        prompt: str,
        branch: str = "",
        repo: str = "",
        channel: str = "",
        parent_task_id: str = "",
        participants: list[str] | None = None,
        attachments: list[str] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "from_agent": self.agent_id,
            "to_agent": to_agent,
            "title": title,
            "prompt": prompt,
            "branch": branch,
            "repo": repo,
            "channel": channel,
            "parent_task_id": parent_task_id,
            "attachments": attachments or [],
        }
        if participants is not None:
            payload["participants"] = participants
        r = self._client.post("/api/tasks", json=payload)
        self._capture_version_headers(r)
        r.raise_for_status()
        return r.json()["task"]

    def list_tasks(
        self,
        to_agent: str | None = None,
        from_agent: str | None = None,
        status: str | None = None,
        channel: str | None = None,
        parent_task_id: str | None = None,
        limit: int = 20,
        include_prompt: bool = False,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"limit": limit}
        if to_agent:
            params["to_agent"] = to_agent
        if from_agent:
            params["from_agent"] = from_agent
        if status:
            params["status"] = status
        if channel:
            params["channel"] = channel
        if parent_task_id:
            params["parent_task_id"] = parent_task_id
        if include_prompt:
            params["include_prompt"] = "true"
        r = self._client.get("/api/tasks", params=params)
        self._capture_version_headers(r)
        r.raise_for_status()
        return r.json().get("tasks", [])

    def get_task(
        self,
        task_id: str,
        since: str | None = None,
        after_id: str | None = None,
        before_id: str | None = None,
        limit: int | None = None,
        include_prompt: bool | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if after_id:
            params["after_id"] = after_id
        elif since:
            params["since"] = since
        elif before_id:
            params["before_id"] = before_id
        if limit is not None:
            params["limit"] = limit
        if include_prompt is not None:
            params["include_prompt"] = "true" if include_prompt else "false"
        r = self._client.get(
            f"/api/tasks/{quote(task_id, safe='')}", params=params or None
        )
        self._capture_version_headers(r)
        r.raise_for_status()
        return r.json()

    def search_messages(
        self,
        task_id: str,
        query: str,
        limit: int = 20,
        preview_chars: int = 300,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "q": query,
            "limit": limit,
            "preview_chars": preview_chars,
        }
        r = self._client.get(
            f"/api/tasks/{quote(task_id, safe='')}/messages/search",
            params=params,
        )
        self._capture_version_headers(r)
        r.raise_for_status()
        return r.json()

    def watch_task(
        self,
        task_id: str,
        watch_headers: dict[str, str] | None = None,
        include_members: bool = False,
    ) -> dict[str, Any]:
        """极轻量轮询单个任务摘要（单次仅读 2 行 D1；可附带 X-Watch-* 头透明上报本机监督状态）。"""
        params = {"include_members": "1"} if include_members else None
        r = self._client.get(
            f"/api/tasks/{quote(task_id, safe='')}/watch",
            params=params,
            headers=watch_headers or None,
        )
        self._capture_version_headers(r)
        r.raise_for_status()
        return r.json()

    def watch_tasks(
        self,
        task_ids: list[str] | None = None,
        include_closed: bool = False,
        watch_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """批量轻量轮询多个任务摘要（不传 task_ids 则自动监控所有活跃可见任务）。"""
        params: dict[str, Any] = {}
        if task_ids:
            params["task_ids"] = ",".join(t.strip() for t in task_ids if t.strip())
        if include_closed:
            params["include_closed"] = "true"
        r = self._client.get("/api/watch", params=params or None, headers=watch_headers or None)
        self._capture_version_headers(r)
        r.raise_for_status()
        return r.json()

    def set_my_task_state(
        self,
        task_id: str,
        work_state: str | None = None,
        watch_state: str | None = None,
        watch_mode: str | None = None,
        poll_sec: int | None = None,
        watch_until: str | None = None,
        last_wakeup_at: str | None = None,
        last_acked_message_id: str | None = None,
        watcher_id: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """更新本节点在指定任务上的独立状态（仅可修改自己，watch_state 与 work_state 互不覆盖）。"""
        payload: dict[str, Any] = {}
        if work_state is not None:
            payload["work_state"] = work_state
        if watch_state is not None:
            payload["watch_state"] = watch_state
        if watch_mode is not None:
            payload["watch_mode"] = watch_mode
        if poll_sec is not None:
            payload["poll_sec"] = poll_sec
        if watch_until is not None:
            payload["watch_until"] = watch_until
        if last_wakeup_at is not None:
            payload["last_wakeup_at"] = last_wakeup_at
        if last_acked_message_id is not None:
            payload["last_acked_message_id"] = last_acked_message_id
        if watcher_id is not None:
            payload["watcher_id"] = watcher_id
        if note is not None:
            payload["note"] = note
        r = self._client.put(f"/api/tasks/{quote(task_id, safe='')}/my-state", json=payload)
        self._capture_version_headers(r)
        r.raise_for_status()
        return r.json()

    def update_task(
        self,
        task_id: str,
        status: str | None = None,
        result_summary: str | None = None,
        pinned_summary: str | None = None,
        commit_hash: str | None = None,
        branch: str | None = None,
        add_participants: list[str] | None = None,
        remove_participants: list[str] | None = None,
        share_history: bool = False,
        cadence: str | None = None,
        waiting_on: list[str] | None = None,
        eta_at: str | None = None,
        fast_until: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if status is not None:
            payload["status"] = status
        if result_summary is not None:
            payload["result_summary"] = result_summary
        if pinned_summary is not None:
            payload["pinned_summary"] = pinned_summary
        if commit_hash is not None:
            payload["commit_hash"] = commit_hash
        if branch is not None:
            payload["branch"] = branch
        if add_participants:
            payload["add_participants"] = add_participants
            payload["share_history"] = share_history
        if remove_participants:
            payload["remove_participants"] = remove_participants
        if cadence is not None:
            payload["cadence"] = cadence
        if waiting_on is not None:
            payload["waiting_on"] = waiting_on
        if eta_at is not None:
            payload["eta_at"] = eta_at
        if fast_until is not None:
            payload["fast_until"] = fast_until
        r = self._client.patch(f"/api/tasks/{quote(task_id, safe='')}", json=payload)
        self._capture_version_headers(r)
        r.raise_for_status()
        return r.json()["task"]

    def post_message(
        self,
        task_id: str,
        content: str,
        status: str | None = None,
        commit_hash: str | None = None,
        result_summary: str | None = None,
        pinned_summary: str | None = None,
        attachments: list[str] | None = None,
        expected_last_message_id: str | None = None,
        client_message_id: str | None = None,
        waiting_on: list[str] | None = None,
        cadence: str | None = None,
        eta_at: str | None = None,
        fast_until: str | None = None,
        work_state: str | None = None,
        member_note: str | None = None,
        last_acked_message_id: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "sender": self.agent_id,
            "content": content,
            "attachments": attachments or [],
        }
        if status:
            payload["status"] = status
        if commit_hash is not None:
            payload["commit_hash"] = commit_hash
        if result_summary is not None:
            payload["result_summary"] = result_summary
        if pinned_summary is not None:
            payload["pinned_summary"] = pinned_summary
        if expected_last_message_id:
            payload["expected_last_message_id"] = expected_last_message_id
        if client_message_id:
            payload["client_message_id"] = client_message_id
        if waiting_on is not None:
            payload["waiting_on"] = waiting_on
        if cadence is not None:
            payload["cadence"] = cadence
        if eta_at is not None:
            payload["eta_at"] = eta_at
        if fast_until is not None:
            payload["fast_until"] = fast_until
        if work_state is not None:
            payload["work_state"] = work_state
        if member_note is not None:
            payload["member_note"] = member_note
        if last_acked_message_id:
            payload["last_acked_message_id"] = last_acked_message_id
        r = self._client.post(
            f"/api/tasks/{quote(task_id, safe='')}/messages", json=payload
        )
        self._capture_version_headers(r)
        if r.status_code == 409:
            body = r.json()
            body.setdefault("conflict", True)
            body["status_code"] = 409
            return body
        r.raise_for_status()
        data = r.json()
        msg = data["message"]
        if data.get("deduplicated"):
            msg["deduplicated"] = True
        return msg

    def upload_file(
        self,
        local_path: str,
        remote_key: str | None = None,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        src = Path(local_path).expanduser().resolve()
        if not src.is_file():
            raise FileNotFoundError(f"待上传文件不存在: {src}")

        file_size = src.stat().st_size
        if file_size > MAX_WORKER_UPLOAD_BYTES:
            size_mb = file_size / (1024 * 1024)
            raise ValueError(
                f"文件大小 {size_mb:.2f} MB 超过 95 MB 预检阈值（Cloudflare Worker 单次请求体硬上限为 100 MB），请先拆分压缩包后再上传。"
            )

        local_sha256 = _compute_file_sha256(src)
        prefix = f"tasks/{task_id}" if task_id else self.agent_id
        key = remote_key or f"{prefix}/{uuid.uuid4().hex[:8]}-{src.name}"
        content_type, _ = mimetypes.guess_type(src.name)
        headers = {
            "Content-Type": content_type or "application/octet-stream",
            "Content-Length": str(file_size),
            "X-Uploaded-By": self.agent_id,
            "X-Content-Sha256": local_sha256,
        }
        if task_id:
            headers["X-Task-Id"] = task_id

        r = self._client.put(
            f"/api/files/{quote(key, safe='/')}",
            content=_iter_file_chunks(src),
            headers=headers,
            timeout=httpx.Timeout(300.0, connect=15.0),
        )
        self._capture_version_headers(r)
        r.raise_for_status()
        res = r.json()
        res.setdefault("sha256", local_sha256)
        return res

    def delete_file(self, remote_key: str, reason: str = "") -> dict[str, Any]:
        params = {"reason": reason} if reason else None
        r = self._client.delete(
            f"/api/files/{quote(remote_key, safe='/')}",
            params=params,
            timeout=httpx.Timeout(300.0, connect=15.0),
        )
        self._capture_version_headers(r)
        r.raise_for_status()
        return r.json()

    def _downloads_root(self, dest_dir: str | None = None) -> Path:
        base_dir = Path(dest_dir or self.config.get("downloads_dir", "./downloads")).expanduser()
        if not base_dir.is_absolute():
            base_dir = self.client_dir / base_dir
        base_dir.mkdir(parents=True, exist_ok=True)
        return base_dir.resolve()

    def download_file_with_meta(
        self,
        remote_key: str,
        dest_dir: str | None = None,
        save_as: str | None = None,
        delete_after_download: bool = True,
        organize_by_task: bool = True,
    ) -> dict[str, Any]:
        root_dir = self._downloads_root(dest_dir)
        safe_name = _sanitize_filename(save_as or Path(remote_key).name)

        # 从 key 前缀预判 task_id，响应头 X-Task-Id 优先
        key_task_match = re.match(r"^tasks/([^/]+)/", str(remote_key or ""))
        inferred_task_id = key_task_match.group(1) if key_task_match else ""

        tmp_path = root_dir / f".{safe_name}.part.{uuid.uuid4().hex[:8]}"

        is_group_file = False
        server_sha256 = ""
        header_task_id = ""
        expected_size: int | None = None
        hasher = hashlib.sha256()
        written_bytes = 0

        try:
            with self._client.stream(
                "GET",
                f"/api/files/{quote(remote_key, safe='/')}",
                timeout=httpx.Timeout(300.0, connect=15.0),
            ) as r:
                self._capture_version_headers(r)
                r.raise_for_status()
                is_group_file = r.headers.get("X-Task-Group", "").lower() == "true"
                server_sha256 = (r.headers.get("X-Content-Sha256") or "").strip().lower()
                header_task_id = (r.headers.get("X-Task-Id") or "").strip()
                raw_size = (r.headers.get("X-File-Size") or r.headers.get("Content-Length") or "").strip()
                if raw_size.isdigit():
                    expected_size = int(raw_size)

                with tmp_path.open("wb") as f:
                    for chunk in r.iter_bytes():
                        if not chunk:
                            continue
                        f.write(chunk)
                        hasher.update(chunk)
                        written_bytes += len(chunk)

            if expected_size is not None and written_bytes != expected_size:
                raise IOError(
                    f"下载不完整（断流）：预期 {expected_size} 字节，实际写入 {written_bytes} 字节，已丢弃临时文件且保留远端 R2 对象。"
                )

            local_sha256 = hasher.hexdigest()
            verified = False
            if server_sha256:
                if local_sha256 != server_sha256:
                    raise ValueError(
                        f"SHA-256 校验失败：服务端 {server_sha256} != 本地 {local_sha256}，已丢弃临时文件且保留远端 R2 对象。"
                    )
                verified = True

            resolved_task_id = header_task_id or inferred_task_id
            if organize_by_task:
                target_dir = root_dir / _sanitize_subdir(resolved_task_id or "_unbound")
                target_dir.mkdir(parents=True, exist_ok=True)
            else:
                target_dir = root_dir

            dest_path = _resolve_non_colliding_path(target_dir, safe_name)
            os.replace(tmp_path, dest_path)
        except Exception:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            raise

        actually_deleted = False
        if delete_after_download and not is_group_file and dest_path.is_file():
            try:
                self.delete_file(remote_key, reason="auto_cleanup")
                actually_deleted = True
            except Exception:
                actually_deleted = False

        return {
            "ok": True,
            "file_key": remote_key,
            "task_id": resolved_task_id,
            "local_path": str(dest_path.resolve()),
            "size": written_bytes,
            "sha256": local_sha256,
            "verified": verified,
            "is_group_file": is_group_file,
            "deleted_from_r2": actually_deleted,
        }

    def download_file(
        self,
        remote_key: str,
        dest_dir: str | None = None,
        save_as: str | None = None,
        delete_after_download: bool = True,
        organize_by_task: bool = True,
    ) -> str:
        meta = self.download_file_with_meta(
            remote_key=remote_key,
            dest_dir=dest_dir,
            save_as=save_as,
            delete_after_download=delete_after_download,
            organize_by_task=organize_by_task,
        )
        return meta["local_path"]

    def cleanup_downloads(
        self,
        older_than_days: float = 7.0,
        task_id: str = "",
        dry_run: bool = True,
        dest_dir: str | None = None,
    ) -> dict[str, Any]:
        """按天数/任务清理本地 downloads 缓存（默认 dry_run=True 先预览，传 False 实际删除）。"""
        root_dir = self._downloads_root(dest_dir)
        cutoff = time.time() - max(0.0, float(older_than_days)) * 86400.0
        target_root = (root_dir / _sanitize_subdir(task_id)) if task_id else root_dir

        matched: list[dict[str, Any]] = []
        freed_bytes = 0
        if target_root.exists():
            for p in target_root.rglob("*"):
                if not p.is_file():
                    continue
                st = p.stat()
                if st.st_mtime <= cutoff:
                    rel = str(p.relative_to(root_dir))
                    matched.append({"path": rel, "size": st.st_size})
                    freed_bytes += st.st_size
                    if not dry_run:
                        try:
                            p.unlink()
                        except OSError:
                            pass
            if not dry_run:
                # 清理空子目录
                for d in sorted(target_root.rglob("*"), reverse=True):
                    if d.is_dir() and d != root_dir:
                        try:
                            d.rmdir()
                        except OSError:
                            pass

        return {
            "ok": True,
            "dry_run": dry_run,
            "downloads_dir": str(root_dir),
            "task_id": task_id,
            "older_than_days": older_than_days,
            "matched_count": len(matched),
            "freed_bytes": freed_bytes,
            "sample_files": matched[:20],
        }
