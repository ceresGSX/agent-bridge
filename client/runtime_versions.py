"""
Agent Bridge Runtime Snapshot & ACTIVE Pointer Helper (v2.8.0)

安全热更新基石：
- 所有热加载（MCP 薄壳 / watch_launcher / watch_task）只认 client/ACTIVE 原子指针文件，
  绝不直接监控源码 mtime（避免 git pull 写一半、本地编辑或切分支触发半新半旧模块）。
- 只有机主显式运行 `python client/activate.py`（打独立快照 + 自检通过 + os.replace 原子更新 ACTIVE）后，
  本机运行中的 MCP 与各任务 watcher 才会安全切换到新版本。
"""

from __future__ import annotations

import datetime
import json
import os
import uuid
from pathlib import Path
from typing import Any

ACTIVE_FILENAME = "ACTIVE"
VERSIONS_DIRNAME = "versions"
CORE_MODULES = (
    "runtime_versions.py",
    "auth_policy.py",
    "hub_api.py",
    "task_store.py",
    "reply_journal.py",
    "watch_task.py",
    "mcp_core.py",
    "mcp_shell.py",
    "codex_watch_runner.py",
    "codex_watch_schema.json",
)


def now_utc_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def active_file_path(client_dir: Path) -> Path:
    return client_dir / ACTIVE_FILENAME


def versions_dir_path(client_dir: Path) -> Path:
    return client_dir / VERSIONS_DIRNAME


def read_active_snapshot(client_dir: Path) -> dict[str, Any] | None:
    """读取 client/ACTIVE 指针。若不存在、损坏或目标目录缺失则返回 None（回退到 client/ 自身源码）。"""
    ap = active_file_path(client_dir)
    if not ap.is_file():
        return None
    try:
        data = json.loads(ap.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        ver_id = str(data.get("version_id") or "").strip()
        rel_dir = str(data.get("rel_dir") or "").strip()
        if not ver_id:
            return None
        snap_dir = (client_dir / rel_dir).resolve() if rel_dir else (versions_dir_path(client_dir) / ver_id).resolve()
        # 严格限制快照目录必须位于 client/versions/ 之内，防止路径穿越
        vroot = versions_dir_path(client_dir).resolve()
        if snap_dir.parent != vroot or not snap_dir.is_dir():
            return None
        return {
            "version_id": ver_id,
            "dir": snap_dir,
            "client_version": str(data.get("client_version") or ""),
            "activated_at": str(data.get("activated_at") or ""),
            "previous_version_id": str(data.get("previous_version_id") or ""),
        }
    except Exception:
        return None


def write_active_atomic(
    client_dir: Path,
    version_id: str,
    client_version: str = "",
    previous_version_id: str = "",
) -> Path:
    """使用临时文件 + os.replace 原子更新 client/ACTIVE。"""
    ap = active_file_path(client_dir)
    payload = {
        "version_id": version_id,
        "rel_dir": f"{VERSIONS_DIRNAME}/{version_id}",
        "client_version": client_version,
        "activated_at": now_utc_iso(),
        "previous_version_id": previous_version_id,
    }
    tmp = ap.with_name(f".{ACTIVE_FILENAME}.tmp.{uuid.uuid4().hex[:8]}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, ap)
    return ap


def resolve_code_dir(client_dir: Path) -> tuple[str, Path]:
    """返回当前生效的 (version_id, code_dir)。若无 ACTIVE 指针则返回 ('source', client_dir)。"""
    snap = read_active_snapshot(client_dir)
    if snap:
        return snap["version_id"], snap["dir"]
    return "source", client_dir.resolve()
