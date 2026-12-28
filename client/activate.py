"""
Agent Bridge Atomic Version Activator (v2.10.0)

用法（机主拉取/复制新版代码后显式执行一次）：
    .venv/bin/python client/activate.py
    .venv/bin/python client/activate.py --status
    .venv/bin/python client/activate.py --rollback

工作流程：
1. 将当前 client/ 核心模块复制到独立的不可变快照目录 client/versions/<version_id>/；
2. 在隔离的子进程中对快照执行导入与基础自检（不污染当前环境）；
3. 自检通过后，通过 os.replace 原子更新 client/ACTIVE 指针；
4. 本机正在运行的 mcp_server、watch_launcher 和 codex_watch_runner 会自动换到该快照，
   不需要重启 AGY/CC/Codex，也不需要逐个窗口操作。
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import hashlib
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

from runtime_versions import (
    CORE_MODULES,
    read_active_snapshot,
    versions_dir_path,
    write_active_atomic,
)

CLIENT_DIR = Path(__file__).resolve().parent
REPO_ROOT = CLIENT_DIR.parent


try:
    import auto_updater
except ImportError:  # 旧安装只复制了部分文件
    auto_updater = None  # type: ignore[assignment]


def _update_lock(client_dir: Path):
    """手动激活/回滚与自动升级共用一把锁。"""
    return auto_updater.file_lock(client_dir) if auto_updater else contextlib.nullcontext()


def _source_version(client_dir: Path) -> tuple[int, ...]:
    m = re.search(r'^CLIENT_VERSION = "v?(\d+)\.(\d+)\.(\d+)', (client_dir / "hub_api.py").read_text(encoding="utf-8"), re.M)
    return tuple(int(x) for x in m.groups()) if m else ()


def _compute_snapshot_hash(client_dir: Path) -> str:
    h = hashlib.sha256()
    for name in CORE_MODULES:
        p = client_dir / name
        if not p.is_file():
            raise FileNotFoundError(f"缺少核心模块文件: {p}")
        h.update(name.encode("utf-8"))
        h.update(b"\x00")
        h.update(p.read_bytes())
        h.update(b"\x00")
    return h.hexdigest()[:12]


def _read_git_short_sha(repo_root: Path) -> str:
    try:
        r = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if r.returncode == 0:
            return r.stdout.strip()
    except Exception:
        pass
    return ""


def _self_check_snapshot(snap_dir: Path) -> tuple[bool, str, str]:
    """在独立子进程中验证快照可干净导入 hub_api / watch_task / mcp_core 且基本函数完整。"""
    check_code = (
        "import sys, json; "
        f"sys.path.insert(0, {str(snap_dir)!r}); "
        "import runtime_versions, hub_api, watch_task, mcp_core; "
        "assert hasattr(hub_api, 'HubClient'); "
        "assert hasattr(watch_task, 'main') and hasattr(watch_task, 'read_live_lock'); "
        "assert hasattr(mcp_core, 'get_watch_plan') and hasattr(mcp_core, 'dispatch_tool'); "
        + (
            "import auth_policy; assert callable(auth_policy.resolve_auth) and callable(auth_policy.unattended_reply_allowed); "
            if (snap_dir / "auth_policy.py").is_file()
            else ""
        )
        + (
            # 与运行时一致：外壳模块（watch_launcher）排在快照之后
            f"sys.path.append({str(snap_dir.parent.parent)!r}); "
            "import mcp_shell, codex_watch_runner; "
            "assert callable(mcp_shell.main) and callable(codex_watch_runner.main); "
            if (snap_dir / "mcp_shell.py").is_file()
            else ""
        )
        +        "print(json.dumps({'ok': True, 'client_version': getattr(hub_api, 'CLIENT_VERSION', '')}))"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", check_code],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    # 某些 venv 下 -I 会跳过 site-packages（如 httpx），回退不带 -I 仅隔离 sys.path[0]
    if proc.returncode != 0 and "No module named" in (proc.stderr or ""):
        proc = subprocess.run(
            [sys.executable, "-c", check_code],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    if proc.returncode != 0:
        return False, "", (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
    try:
        info = json.loads(proc.stdout.strip().splitlines()[-1])
        return bool(info.get("ok")), str(info.get("client_version") or ""), ""
    except Exception as exc:
        return False, "", f"自检输出解析失败: {exc} ({proc.stdout!r})"


def activate_current(client_dir: Path, keep_old: int = 5, force: bool = False) -> dict:
    with _update_lock(client_dir):
        return _activate_current(client_dir, keep_old, force)


def _activate_current(client_dir: Path, keep_old: int, force: bool) -> dict:
    prev = read_active_snapshot(client_dir)
    # 自动升级只更新快照，不改 client/ 下的源码：直接重跑本脚本会把版本退回源码版
    active_ver = tuple(int(x) for x in re.findall(r"\d+", prev["client_version"])[:3]) if prev else ()
    src_ver = _source_version(client_dir)
    if not force and src_ver and active_ver and src_ver < active_ver:
        return {
            "ok": False,
            "error": f"client/ 源码版本低于当前运行的 {prev['client_version']}，已拒绝降级；请先更新源码，确要降级请加 --force",
            "active_version_id": prev["version_id"],
        }
    prev_id = prev["version_id"] if prev else ""

    snap_hash = _compute_snapshot_hash(client_dir)
    git_sha = _read_git_short_sha(client_dir.parent)
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d%H%M%S")
    ver_id = f"{ts}-{git_sha}-{snap_hash}" if git_sha else f"{ts}-{snap_hash}"

    vroot = versions_dir_path(client_dir)
    vroot.mkdir(parents=True, exist_ok=True)
    snap_dir = vroot / ver_id
    if snap_dir.exists():
        shutil.rmtree(snap_dir)
    snap_dir.mkdir(parents=True, exist_ok=True)

    try:
        for name in CORE_MODULES:
            shutil.copy2(client_dir / name, snap_dir / name)

        ok, cver, err = _self_check_snapshot(snap_dir)
        if not ok:
            shutil.rmtree(snap_dir, ignore_errors=True)
            return {
                "ok": False,
                "error": "快照自检失败，已拒绝切换 ACTIVE（旧版继续运行）",
                "detail": err,
                "active_version_id": prev_id or "source",
            }

        write_active_atomic(
            client_dir,
            version_id=ver_id,
            client_version=cver,
            previous_version_id=prev_id,
        )

        # 清理过旧快照（始终保留当前与上一版本；若旧快照内出现核心模块/__pycache__之外的文件则拒绝删除，防误删数据）
        allowed_entries = set(CORE_MODULES) | {"__pycache__"}
        skipped_cleanup: list[str] = []
        dirs = sorted(
            [d for d in vroot.iterdir() if d.is_dir() and not d.name.startswith(".")], key=lambda p: p.name, reverse=True
        )
        protected = {ver_id, prev_id}
        if auto_updater:
            protected |= auto_updater.protected_versions(client_dir)
        kept = 0
        for d in dirs:
            if d.name in protected:
                continue
            kept += 1
            if kept > max(1, keep_old - 2):
                unexpected = [
                    p.name
                    for p in d.iterdir()
                    if p.name not in allowed_entries and not re.fullmatch(r"[a-z][a-z0-9_]*\.py", p.name)
                ]
                if unexpected:
                    skipped_cleanup.append(f"{d.name} (含非代码文件: {', '.join(unexpected[:5])})")
                    continue
                shutil.rmtree(d, ignore_errors=True)

        out = {
            "ok": True,
            "event": "activated",
            "version_id": ver_id,
            "client_version": cver,
            "previous_version_id": prev_id,
            "snapshot_dir": str(snap_dir),
        }
        if skipped_cleanup:
            out["skipped_cleanup"] = skipped_cleanup
        return out
    except Exception as exc:
        shutil.rmtree(snap_dir, ignore_errors=True)
        return {
            "ok": False,
            "error": f"激活过程异常，已中止且未修改 ACTIVE: {exc}",
            "active_version_id": prev_id or "source",
        }


def rollback_active(client_dir: Path) -> dict:
    with _update_lock(client_dir):
        return _rollback_active(client_dir)


def _rollback_active(client_dir: Path) -> dict:
    cur = read_active_snapshot(client_dir)
    if not cur or not cur.get("previous_version_id"):
        return {"ok": False, "error": "没有可回滚的 previous_version_id"}
    target_id = cur["previous_version_id"]
    target_dir = versions_dir_path(client_dir) / target_id
    if not target_dir.is_dir():
        return {"ok": False, "error": f"目标回滚快照目录不存在: {target_dir}"}
    ok, cver, err = _self_check_snapshot(target_dir)
    if not ok:
        return {"ok": False, "error": f"目标回滚快照自检失败: {err}"}
    write_active_atomic(
        client_dir,
        version_id=target_id,
        client_version=cver,
        previous_version_id="",  # 单向回滚：再执行一次不会换回坏版本
    )
    return {
        "ok": True,
        "event": "rolled_back",
        "version_id": target_id,
        "client_version": cver,
        "rolled_back_from": cur["version_id"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Agent Bridge v2.10.0 Atomic Version Activator")
    parser.add_argument("--client-dir", default=str(CLIENT_DIR), help="Path to client/ directory")
    parser.add_argument("--status", action="store_true", help="Show current ACTIVE snapshot status")
    parser.add_argument("--rollback", action="store_true", help="Roll back ACTIVE to previous snapshot")
    parser.add_argument("--force", action="store_true", help="Allow activating a source version older than ACTIVE")
    args = parser.parse_args()

    cdir = Path(args.client_dir).resolve()
    if args.status:
        snap = read_active_snapshot(cdir)
        out = (
            {
                "active": True,
                "version_id": snap["version_id"],
                "client_version": snap["client_version"],
                "activated_at": snap["activated_at"],
                "previous_version_id": snap["previous_version_id"],
                "dir": str(snap["dir"]),
            }
            if snap
            else {"active": False, "mode": "source", "dir": str(cdir)}
        )
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if args.rollback:
        res = rollback_active(cdir)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    res = activate_current(cdir, force=args.force)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
