"""
Agent Bridge Signed Auto Updater (v2.10.0)

本文件是验签、健康检查与回滚的信任根，和 watch_launcher.py / mcp_server.py / activate.py 一样留在快照之外，
自动升级永远不会改写它，也不会改写 config*.json。

铁律：
1. 默认关闭。只有本机 config.json 的 auto_upgrade.mode 严格等于 "download_only" / "auto_activate" 才联网；
2. 公钥只来自本机 config.json。Hub 响应头只能让检查提前，不能决定公钥、地址或 commit；
3. 先验签 + 白名单 + 有效期 + 序号，再下载；全部文件大小与 SHA-256 吻合后才落盘；落盘后才做导入自检
   （自检会以当前用户权限真正执行新代码，它不是沙箱）；
4. 新版至少完成一次成功轮询且游标正确才算健康；失败时单向回退，不与坏版本来回互换；
5. 状态文件损坏、连续回滚失败时停更并通知机主，不猜测、不循环重启。

用法（均由机主在本机执行）：
    python client/auto_updater.py --config client/config.json --status
    python client/auto_updater.py --config client/config.json --check
    python client/auto_updater.py --config client/config.json --activate-staged
    python client/auto_updater.py --disable | --enable | --resume
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Iterator

CLIENT_DIR = Path(__file__).resolve().parent
if str(CLIENT_DIR) not in sys.path:
    sys.path.insert(0, str(CLIENT_DIR))

import runtime_versions  # noqa: E402

# 外壳（快照之外的文件）的兼容级别。外壳接口有不兼容改动时加 1；
# manifest.min_shell_level 高于本机时只提醒机主手动升级，不自动激活。
SHELL_LEVEL = 2
# 改动其中任何一个，都需要机主手动升级一次（requirements.txt：自动升级不会安装依赖）。
SHELL_FILES = (
    "activate.py",
    "auto_updater.py",
    "mcp_server.py",
    "requirements.txt",
    "watch_launcher.py",
)
# 不需要机主做任何事的提醒：只留在状态和审计里，不去打扰
INFO_NOTICES = ("trial", "upgraded", "rolled_back")
OWNER_NOTICE_REPEAT_SEC = 24 * 3600
MAX_SNAPSHOT_FILES = 40
_EXTRA_FILE = re.compile(r"[a-z][a-z0-9_]{0,63}\.py")

MANIFEST_NAME = "RELEASE_MANIFEST.json"
MANIFEST_SCHEMA = 1
PRODUCT = "agent-bridge-client"
SIGN_DOMAIN = b"agent-bridge-release-manifest-v1\n"
RAW_HOST = "raw.githubusercontent.com"
DEFAULT_REPO = "ceresGSX/agent-bridge"
MANIFEST_REF = "main"
MAX_MANIFEST_BYTES = 64 * 1024
MAX_FILE_BYTES = 1024 * 1024
MAX_LIFETIME = datetime.timedelta(days=180)
CLOCK_SKEW = datetime.timedelta(minutes=10)
DOWNLOAD_DEADLINE_SEC = 60.0
MODES = ("off", "download_only", "auto_activate")
PENDING_BUSY_SEC = 2 * 3600
MAX_ROLLBACK_FAILURES = 2
NO_POLL_LIMIT_SEC = 180.0
HUB_OK_LIMIT_SEC = 150.0  # 大于 watcher 的最长退避 120 秒：Hub 刚恢复时先给新版重试的机会
EXTERNAL_KILLS = (-2, -9, -15)  # 被人或系统杀掉，不是新版自己崩溃
HEALTH_ENV = "AGENT_BRIDGE_HEALTH_FILE"
AUDIT_MAX_BYTES = 512 * 1024

_HEX40 = re.compile(r"[0-9a-f]{40}")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_HEX128 = re.compile(r"[0-9a-f]{128}")
_VERSION = re.compile(r"v\d{1,4}\.\d{1,4}\.\d{1,4}")
_REPO = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*/[A-Za-z0-9_-][A-Za-z0-9_.-]*")
_SIGNED_KEYS = {
    "schema", "product", "version", "release_seq", "code_commit", "created_at",
    "expires_at", "hot_reloadable", "min_shell_level", "files", "key_id",
}


class UpdateError(Exception):
    """带稳定错误码的升级失败；code 写入审计日志。"""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


# --------------------------------------------------------------------------
# 时间与小工具
# --------------------------------------------------------------------------

def utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def iso(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(raw: Any) -> datetime.datetime:
    return datetime.datetime.strptime(str(raw), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)


def parse_version(raw: str) -> tuple[int, int, int]:
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", str(raw or ""))
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)) if m else (0, 0, 0)


def _write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{uuid.uuid4().hex[:8]}")
    fd = os.open(str(tmp), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


# --------------------------------------------------------------------------
# Manifest：规范化、验签
# --------------------------------------------------------------------------

def key_id_of(public_key_hex: str) -> str:
    return hashlib.sha256(bytes.fromhex(public_key_hex)).hexdigest()[:16]


def signing_bytes(manifest: dict[str, Any]) -> bytes:
    body = {k: v for k, v in manifest.items() if k != "signature"}
    return SIGN_DOMAIN + json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def manifest_file_bytes(manifest: dict[str, Any]) -> bytes:
    """清单文件的唯一合法字节形式。"""
    return (json.dumps(manifest, sort_keys=True, indent=2, ensure_ascii=True) + "\n").encode("ascii")


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"duplicate key {k!r}")
        out[k] = v
    return out


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def snapshot_names_ok(names: Any) -> bool:
    """
    核心模块一个不能少；新版可以带新增的 .py（否则每加一个模块都要机主手动升级）。
    新增文件不能与外壳或标准库同名，也不可能包含路径。
    """
    core = set(runtime_versions.CORE_MODULES)
    return (
        core <= set(names)
        and len(names) <= MAX_SNAPSHOT_FILES
        and all(
            _EXTRA_FILE.fullmatch(n) and n not in SHELL_FILES and n != "release.py"
            and n[:-3] not in sys.stdlib_module_names
            for n in set(names) - core
        )
    )


def verify_manifest(
    raw: bytes, public_keys: list[str], now: datetime.datetime | None = None
) -> dict[str, Any]:
    """验签并校验全部字段；任何歧义都拒绝。返回可信清单。"""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    now = now or utc_now()
    if len(raw) > MAX_MANIFEST_BYTES:
        raise UpdateError("manifest_too_large")
    try:
        m = json.loads(raw.decode("ascii"), object_pairs_hook=_no_duplicate_keys)
        if not isinstance(m, dict) or manifest_file_bytes(m) != raw:
            raise ValueError("not canonical")
    except (ValueError, TypeError, RecursionError) as exc:
        raise UpdateError("manifest_malformed", str(exc)) from exc
    if set(m) != _SIGNED_KEYS | {"signature"}:
        raise UpdateError("manifest_malformed", "字段集合不符")
    sig = m["signature"]
    if not isinstance(sig, str) or not _HEX128.fullmatch(sig):
        raise UpdateError("bad_signature", "签名格式错误")
    trusted = [k for k in public_keys if key_id_of(k) == m["key_id"]]
    if not trusted:
        raise UpdateError("untrusted_key", "清单的签名公钥不在本机 config.json 中")
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(trusted[0])).verify(bytes.fromhex(sig), signing_bytes(m))
    except InvalidSignature as exc:
        raise UpdateError("bad_signature") from exc

    # 以下字段均已受签名保护，仍逐项校验，防止发布工具出错
    if m["schema"] != MANIFEST_SCHEMA or not _is_int(m["schema"]) or m["product"] != PRODUCT:
        raise UpdateError("manifest_unsupported")
    if not isinstance(m["version"], str) or not _VERSION.fullmatch(m["version"]):
        raise UpdateError("manifest_malformed", "version")
    if not _is_int(m["release_seq"]) or not 0 < m["release_seq"] < 2**53:
        raise UpdateError("manifest_malformed", "release_seq")
    if not _is_int(m["min_shell_level"]) or m["min_shell_level"] < 1:
        raise UpdateError("manifest_malformed", "min_shell_level")
    if not isinstance(m["hot_reloadable"], bool):
        raise UpdateError("manifest_malformed", "hot_reloadable")
    if not isinstance(m["code_commit"], str) or not _HEX40.fullmatch(m["code_commit"]):
        raise UpdateError("manifest_malformed", "code_commit")
    files = m["files"]
    if not isinstance(files, dict) or not snapshot_names_ok(files):
        raise UpdateError("file_not_whitelisted", "清单须包含全部核心模块，新增文件只能是普通模块名的 .py")
    for name, meta in files.items():
        if (
            not isinstance(meta, dict)
            or set(meta) != {"sha256", "size"}
            or not isinstance(meta["sha256"], str)
            or not _HEX64.fullmatch(meta["sha256"])
            or not _is_int(meta["size"])
            or not 0 < meta["size"] <= MAX_FILE_BYTES
        ):
            raise UpdateError("manifest_malformed", f"files.{name}")
    try:
        created, expires = parse_iso(m["created_at"]), parse_iso(m["expires_at"])
    except ValueError as exc:
        raise UpdateError("manifest_malformed", "时间格式") from exc
    if created > now + CLOCK_SKEW:
        raise UpdateError("manifest_from_future")
    if expires <= created or expires - created > MAX_LIFETIME:
        raise UpdateError("manifest_malformed", "有效期过长或为负")
    if now >= expires:
        raise UpdateError("manifest_expired", f"已于 {m['expires_at']} 过期")
    return m


def content_hash(files: dict[str, dict[str, Any]]) -> str:
    h = hashlib.sha256()
    for name in sorted(files):
        h.update(f"{name}\x00{files[name]['sha256']}\n".encode("ascii"))
    return h.hexdigest()


def snapshot_content_hash(snap_dir: Path, names: Any = runtime_versions.CORE_MODULES) -> str:
    """
    只用于判断“当前版本是否已等于清单版本”，不用于安全校验。
    Windows 的 core.autocrlf 会把手动安装的源码检出为 CRLF，这里按 LF 归一，避免把同一版本当成新版。
    """
    return content_hash(
        {
            n: {"sha256": hashlib.sha256((snap_dir / n).read_bytes().replace(b"\r\n", b"\n")).hexdigest()}
            for n in names
        }
    )


# --------------------------------------------------------------------------
# 本机配置、状态、锁、审计
# --------------------------------------------------------------------------

def load_settings(config: dict[str, Any]) -> dict[str, Any]:
    """严格解析 auto_upgrade；任何不合法的写法都按关闭处理。"""
    off = {"mode": "off", "public_keys": [], "repo": DEFAULT_REPO, "check_interval_hours": 6.0,
           "min_age_hours": 24.0, "problem": ""}
    raw = config.get("auto_upgrade")
    if raw is None:
        return off
    if not isinstance(raw, dict):
        return {**off, "problem": "auto_upgrade 必须是对象"}
    mode = raw.get("mode", "off")
    if not isinstance(mode, str) or mode not in MODES:
        return {**off, "problem": f"auto_upgrade.mode 无效: {mode!r}"}
    if mode == "off":
        return off
    keys = raw.get("public_keys")
    if (
        not isinstance(keys, list)
        or not keys
        or not all(isinstance(k, str) and _HEX64.fullmatch(k) for k in keys)
    ):
        return {**off, "problem": "auto_upgrade.public_keys 必须是非空的 64 位小写十六进制公钥数组"}
    repo = raw.get("repo", DEFAULT_REPO)
    if not isinstance(repo, str) or not _REPO.fullmatch(repo):
        return {**off, "problem": "auto_upgrade.repo 格式无效"}

    def num(name: str, default: float, lo: float, hi: float) -> float:
        v = raw.get(name, default)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi:
            return default
        return float(v)

    return {
        "mode": mode,
        "public_keys": list(keys),
        "repo": repo,
        "check_interval_hours": num("check_interval_hours", 6.0, 1.0, 168.0),
        "min_age_hours": num("min_age_hours", 24.0, 0.0, 720.0),
        "problem": "",
    }


def load_config_file(path: str | Path) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def auto_dir(client_dir: Path) -> Path:
    return client_dir / ".auto_upgrade"


def is_disabled(client_dir: Path) -> bool:
    return (auto_dir(client_dir) / "DISABLED").exists()


_STATE_DEFAULTS: dict[str, Any] = {
    "last_applied_seq": 0,
    "highest_seen_seq": 0,
    "highest_seen_digest": "",
    "last_healthy_version_id": "",
    "release": None,
    "staged": None,
    "blacklist": [],
    "rollback_failures": 0,
    "halted": "",
    "fetch_failures": 0,
    "next_check_at": "",
    "last_result": "",
}


def load_state(client_dir: Path) -> dict[str, Any]:
    """状态缺失视为首次使用；存在但损坏则拒绝继续（丢失序号会重新打开旧清单重放）。"""
    path = auto_dir(client_dir) / "state.json"
    base = json.loads(json.dumps(_STATE_DEFAULTS))
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return base
    try:
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError("not an object")
        for key, default in _STATE_DEFAULTS.items():
            if key in data and default is not None and type(data[key]) is not type(default):
                raise ValueError(f"字段 {key} 类型错误")
        for key in ("release", "staged"):
            if data.get(key) is not None and not isinstance(data[key], dict):
                raise ValueError(f"字段 {key} 类型错误")
    except ValueError as exc:
        raise UpdateError("state_corrupt", f"{path}: {exc}") from exc
    base.update(data)
    return base


def save_state(client_dir: Path, state: dict[str, Any]) -> None:
    _write_json_atomic(auto_dir(client_dir) / "state.json", state)


def audit(client_dir: Path, event: str, **fields: Any) -> None:
    """只记版本、哈希和结果；绝不写入 token、配置内容或密钥。写日志失败不影响升级或回滚。"""
    try:
        d = auto_dir(client_dir)
        d.mkdir(parents=True, exist_ok=True)
        path = d / "audit.log"
        if path.exists() and path.stat().st_size > AUDIT_MAX_BYTES:
            os.replace(path, d / "audit.log.1")
        line = json.dumps({"at": iso(utc_now()), "event": event, **fields}, ensure_ascii=False)
        fd = os.open(str(path), os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
        try:
            os.write(fd, (line + "\n").encode("utf-8"))
        finally:
            os.close(fd)
    except OSError:
        pass


def set_notice(client_dir: Path, kind: str, message: str) -> None:
    """留给机主的提醒：get_watch_plan 会带上它，launcher 也会打印到 stderr。"""
    with contextlib.suppress(OSError):
        _write_json_atomic(auto_dir(client_dir) / "notice.json", {"at": iso(utc_now()), "kind": kind, "message": message})


def read_notice(client_dir: Path) -> dict[str, Any] | None:
    try:
        data = json.loads((auto_dir(client_dir) / "notice.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and data.get("message") else None
    except (OSError, ValueError):
        return None


def take_owner_notice(client_dir: Path) -> dict[str, Any] | None:
    """返回需要机主处理的提醒；同一条 24 小时内只返回一次，避免每次唤醒都打扰。"""
    notice = read_notice(client_dir)
    if not notice or notice.get("kind") in INFO_NOTICES:
        return None
    path = auto_dir(client_dir) / "notice_told.json"
    # 同一问题反复写入时 at 会变，因此按内容去重
    key = hashlib.sha256(f"{notice.get('kind')}\n{notice['message']}".encode("utf-8")).hexdigest()
    try:
        told = json.loads(path.read_text(encoding="utf-8"))
        age = (utc_now() - parse_iso(told["at"])).total_seconds()
        if told["key"] == key and 0 <= age < OWNER_NOTICE_REPEAT_SEC:
            return None
    except (OSError, ValueError, KeyError, TypeError):
        pass
    with contextlib.suppress(OSError):
        _write_json_atomic(path, {"key": key, "at": iso(utc_now())})
    return notice


def clear_notice(client_dir: Path) -> None:
    with contextlib.suppress(OSError):
        (auto_dir(client_dir) / "notice.json").unlink(missing_ok=True)


@contextlib.contextmanager
def file_lock(client_dir: Path, name: str = "update.lock", timeout: float = 30.0) -> Iterator[None]:
    """
    全机互斥锁。用操作系统文件锁而不是 O_EXCL 文件：持锁进程被强杀时系统会立即释放，
    不需要靠 PID 或超时猜测并删除“僵尸锁”，也就没有两个进程同时清锁的竞态。
    """
    d = auto_dir(client_dir)
    d.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(d / name), os.O_CREAT | os.O_RDWR, 0o600)
    locked = False
    try:
        end = time.monotonic() + timeout
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError as exc:
                if time.monotonic() >= end:
                    raise UpdateError("lock_busy", name) from exc
                time.sleep(0.05)
        yield
    finally:
        if locked and os.name == "nt":
            import msvcrt

            with contextlib.suppress(OSError):
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        os.close(fd)


# --------------------------------------------------------------------------
# 下载
# --------------------------------------------------------------------------

Fetcher = Callable[[str, int], bytes]


def https_fetch(url: str, max_bytes: int) -> bytes:
    """只允许固定主机的 HTTPS；不跟随重定向；限制大小和总时长。"""
    import httpx

    u = httpx.URL(url)
    if u.scheme != "https" or u.host != RAW_HOST or u.port not in (None, 443) or u.userinfo:
        raise UpdateError("url_not_allowed", str(u.host))
    end = time.monotonic() + DOWNLOAD_DEADLINE_SEC
    buf = bytearray()
    try:
        with httpx.Client(follow_redirects=False, timeout=httpx.Timeout(15.0, connect=10.0)) as c:
            with c.stream("GET", url, headers={"User-Agent": "AgentBridge-Updater"}) as r:
                if r.status_code != 200:
                    raise UpdateError("download_failed", f"HTTP {r.status_code}")
                for chunk in r.iter_bytes():
                    buf += chunk
                    if len(buf) > max_bytes:
                        raise UpdateError("download_too_large")
                    if time.monotonic() > end:
                        raise UpdateError("download_failed", "超过总时限")
    except httpx.HTTPError as exc:
        raise UpdateError("download_failed", type(exc).__name__) from exc
    return bytes(buf)


def manifest_url(repo: str) -> str:
    return f"https://{RAW_HOST}/{repo}/{MANIFEST_REF}/{MANIFEST_NAME}"


def file_url(repo: str, commit: str, name: str) -> str:
    return f"https://{RAW_HOST}/{repo}/{commit}/client/{name}"


def download_release(manifest: dict[str, Any], repo: str, fetch: Fetcher) -> dict[str, bytes]:
    """全部下载到内存并逐个核对；有一个不符就整体放弃，磁盘上不留半套文件。"""
    blobs: dict[str, bytes] = {}
    for name, meta in manifest["files"].items():
        data = fetch(file_url(repo, manifest["code_commit"], name), meta["size"])
        if len(data) != meta["size"] or hashlib.sha256(data).hexdigest() != meta["sha256"]:
            raise UpdateError("file_hash_mismatch", name)
        blobs[name] = data
    return blobs


# --------------------------------------------------------------------------
# 快照落盘与校验
# --------------------------------------------------------------------------

def _versions_root(client_dir: Path) -> Path:
    root = runtime_versions.versions_dir_path(client_dir)
    root.mkdir(parents=True, exist_ok=True)
    if root.is_symlink() or root.resolve() != client_dir.resolve() / runtime_versions.VERSIONS_DIRNAME:
        raise UpdateError("unsafe_path", "versions/ 不能是符号链接")
    return root


def verify_snapshot(client_dir: Path, version_id: str, files: dict[str, dict[str, Any]]) -> Path:
    snap = _versions_root(client_dir) / version_id
    if snap.is_symlink() or not snap.is_dir():
        raise UpdateError("snapshot_missing", version_id)
    extra = {p.name for p in snap.iterdir()} - set(files) - {"__pycache__"}
    if extra:
        raise UpdateError("snapshot_tampered", f"多余文件 {sorted(extra)[:3]}")
    for name, meta in files.items():
        p = snap / name
        if p.is_symlink() or not p.is_file():
            raise UpdateError("snapshot_tampered", name)
        if hashlib.sha256(p.read_bytes()).hexdigest() != meta["sha256"]:
            raise UpdateError("snapshot_tampered", name)
    return snap


def self_check(snap_dir: Path) -> str:
    """只能对已验签、已核对哈希（或本机既有）的快照调用：这里会真正执行快照代码。"""
    import activate

    # 按目录里实际有的文件检查：回滚目标可能是核心模块较少的旧版快照
    for path in sorted(snap_dir.glob("*.py")):
        try:
            compile(path.read_bytes(), path.name, "exec")
        except (OSError, SyntaxError, ValueError) as exc:
            raise UpdateError("self_check_failed", f"{path.name}: {exc}") from exc
    try:
        ok, version, err = activate._self_check_snapshot(snap_dir)
    except subprocess.TimeoutExpired as exc:
        raise UpdateError("self_check_failed", "自检超时") from exc
    if not ok:
        raise UpdateError("self_check_failed", str(err)[-300:])
    return version


def _install_snapshot(client_dir: Path, manifest: dict[str, Any], blobs: dict[str, bytes]) -> str:
    root = _versions_root(client_dir)
    ver_id = (
        f"{utc_now().strftime('%Y%m%d%H%M%S')}-{manifest['code_commit'][:7]}-{content_hash(manifest['files'])[:12]}"
    )
    staging = root / f".staging-{uuid.uuid4().hex}"
    staging.mkdir(mode=0o700)
    try:
        for name, data in blobs.items():
            fd = os.open(str(staging / name), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
        version = self_check(staging)
        if version != manifest["version"]:
            raise UpdateError("version_mismatch", f"清单 {manifest['version']}，代码 {version}")
        os.rename(staging, root / ver_id)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return ver_id


# --------------------------------------------------------------------------
# 策略：防降级、防重放、黑名单
# --------------------------------------------------------------------------

def _active_id(client_dir: Path) -> str:
    snap = runtime_versions.read_active_snapshot(client_dir)
    return snap["version_id"] if snap else ""


def _reconcile(client_dir: Path, state: dict[str, Any]) -> None:
    """处理激活中途被杀、或机主手动切换版本后留下的记录。调用者须持有 update.lock。"""
    rel = state.get("release")
    if not rel or rel.get("status") not in ("activating", "trial"):
        return
    if _active_id(client_dir) == rel.get("version_id"):
        rel["status"] = "trial"
        state["last_applied_seq"] = max(state["last_applied_seq"], int(rel["release_seq"]))
    else:
        rel["status"] = "interrupted" if rel["status"] == "activating" else "superseded"


def check_policy(client_dir: Path, state: dict[str, Any], m: dict[str, Any], digest: str) -> str:
    """返回 'new' 或 'current'；不允许的情况抛 UpdateError。"""
    seq = m["release_seq"]
    if seq < state["highest_seen_seq"]:
        raise UpdateError("manifest_replayed", f"seq {seq} < 已见过的 {state['highest_seen_seq']}")
    if seq == state["highest_seen_seq"] and digest != state["highest_seen_digest"]:
        raise UpdateError("seq_reused", f"seq {seq} 对应了两份不同清单")
    if seq <= state["last_applied_seq"]:
        return "current"
    chash = content_hash(m["files"])
    for item in state["blacklist"]:
        if item.get("code_commit") == m["code_commit"] or item.get("content_hash") == chash:
            raise UpdateError("release_blacklisted", m["code_commit"])
    snap = runtime_versions.read_active_snapshot(client_dir)
    if snap is None:
        raise UpdateError("no_active_snapshot", "请先手动运行一次 activate.py")
    if parse_version(m["version"]) < parse_version(snap["client_version"]):
        raise UpdateError("downgrade_rejected", f"{snap['client_version']} -> {m['version']}")
    with contextlib.suppress(OSError):
        if snapshot_content_hash(snap["dir"], m["files"]) == chash:
            return "current"
    return "new"


def busy_tasks(state_dir: Path, now: datetime.datetime | None = None) -> int:
    """最近 2 小时内唤醒、尚未确认的任务数。更早的视为已搁置，避免一个废弃任务永远阻塞升级。"""
    now = now or utc_now()
    count = 0
    for p in state_dir.glob("*/*.json") if state_dir.is_dir() else ():
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            if d.get("pending_events") and (now - parse_iso(d.get("last_wake_at"))).total_seconds() < PENDING_BUSY_SEC:
                count += 1
        except (OSError, ValueError, AttributeError):
            continue
    return count


# --------------------------------------------------------------------------
# 激活、晋升、回滚
# --------------------------------------------------------------------------

def activate_staged(client_dir: Path, settings: dict[str, Any], by: str, now: datetime.datetime | None = None) -> dict[str, Any]:
    """激活前重新验签、重新核对磁盘文件；暂存后被改动或已过期都会拒绝。"""
    with file_lock(client_dir):
        state = load_state(client_dir)
        if state["halted"]:
            raise UpdateError("halted", state["halted"])
        if is_disabled(client_dir):
            raise UpdateError("disabled")
        _reconcile(client_dir, state)
        rel = state.get("release")
        if rel and rel["status"] == "trial":
            raise UpdateError("trial_in_progress", rel["version_id"])
        staged = state.get("staged")
        if not staged:
            raise UpdateError("nothing_staged")
        raw = str(staged["manifest"]).encode("utf-8")
        m = verify_manifest(raw, settings["public_keys"], now)
        if check_policy(client_dir, state, m, hashlib.sha256(raw).hexdigest()) != "new":
            state["staged"] = None
            save_state(client_dir, state)
            return {"result": "current"}
        if not m["hot_reloadable"] or m["min_shell_level"] > SHELL_LEVEL:
            raise UpdateError("manual_upgrade_required")
        ver_id = staged["version_id"]
        self_check(verify_snapshot(client_dir, ver_id, m["files"]))
        fallback = _active_id(client_dir)
        state["release"] = {
            "version_id": ver_id,
            "version": m["version"],
            "release_seq": m["release_seq"],
            "code_commit": m["code_commit"],
            "content_hash": content_hash(m["files"]),
            "fallback_version_id": fallback,
            "status": "activating",
            "activated_at": iso(utc_now()),
        }
        state["last_healthy_version_id"] = fallback
        state["staged"] = None
        save_state(client_dir, state)  # 先记账再切换：中途被杀由 _reconcile 收尾
        runtime_versions.write_active_atomic(client_dir, ver_id, m["version"], fallback)
        _reconcile(client_dir, state)
        save_state(client_dir, state)
    audit(client_dir, "activated", by=by, version=m["version"], release_seq=m["release_seq"],
          code_commit=m["code_commit"], version_id=ver_id, fallback=fallback)
    set_notice(client_dir, "trial", f"已切换到 {m['version']}（seq {m['release_seq']}），正在等待首次健康轮询。")
    return {"result": "activated", "version_id": ver_id, "version": m["version"]}


def promote(client_dir: Path, version_id: str) -> bool:
    with file_lock(client_dir):
        state = load_state(client_dir)
        _reconcile(client_dir, state)
        rel = state.get("release")
        if not rel or rel["version_id"] != version_id or rel["status"] != "trial":
            return False
        rel["status"] = "healthy"
        state["last_healthy_version_id"] = version_id
        state["rollback_failures"] = 0
        save_state(client_dir, state)
    audit(client_dir, "promoted", version_id=version_id, version=rel["version"])
    set_notice(client_dir, "upgraded", f"已自动升级到 {rel['version']}，健康检查通过。")
    return True


def rollback(client_dir: Path, failed_version_id: str, reason: str) -> dict[str, Any]:
    """
    单向回滚：只有 ACTIVE 仍是出故障的版本时才动手，回退后清空 previous_version_id，
    因此重复或并发调用都不会再切回坏版本。
    """
    with file_lock(client_dir):
        state = load_state(client_dir)
        _reconcile(client_dir, state)
        rel = state.get("release")
        if _active_id(client_dir) != failed_version_id:
            return {"result": "superseded"}
        if not rel or rel["version_id"] != failed_version_id:
            return {"result": "not_auto_release"}
        if not any(b.get("content_hash") == rel["content_hash"] for b in state["blacklist"]):
            state["blacklist"].append({"code_commit": rel["code_commit"], "content_hash": rel["content_hash"],
                                       "reason": reason, "at": iso(utc_now())})
        candidates = [rel["fallback_version_id"], state["last_healthy_version_id"]]
        target, detail = "", "没有可用的健康版本"
        for cand in dict.fromkeys(c for c in candidates if c and c != failed_version_id):
            try:
                snap = _versions_root(client_dir) / cand
                if snap.is_symlink() or not snap.is_dir():
                    raise UpdateError("snapshot_missing", cand)
                version = self_check(snap)
                target = cand
                break
            except UpdateError as exc:
                detail = str(exc)
        if target:
            rel["status"] = "failed"
            state["last_healthy_version_id"] = target
            state["rollback_failures"] = 0
            save_state(client_dir, state)
            runtime_versions.write_active_atomic(client_dir, target, version, "")
            result = {"result": "rolled_back", "version_id": target}
            kind, msg = "rolled_back", f"{rel['version']} 出现故障（{reason}），已自动退回 {version}；该版本不会再被自动安装。"
        else:
            state["rollback_failures"] += 1
            if state["rollback_failures"] >= MAX_ROLLBACK_FAILURES:
                state["halted"] = f"连续 {state['rollback_failures']} 次回滚失败：{detail}"
            save_state(client_dir, state)
            result = {"result": "rollback_failed", "halted": bool(state["halted"]), "detail": detail}
            kind, msg = "needs_human", f"{rel['version']} 出现故障（{reason}），自动回滚失败：{detail}。需要机主处理。"
    audit(client_dir, result["result"], failed=failed_version_id, reason=reason, target=target, detail="" if target else detail)
    set_notice(client_dir, kind, msg)
    return result


# --------------------------------------------------------------------------
# 一次检查
# --------------------------------------------------------------------------

def run_update(
    client_dir: Path,
    config: dict[str, Any],
    fetch: Fetcher = https_fetch,
    now: datetime.datetime | None = None,
    state_dir: Path | None = None,
) -> dict[str, Any]:
    """检查、下载、暂存，按模式决定是否激活。下载期间不持有 update.lock，不会挡住回滚。"""
    settings = load_settings(config)
    if settings["mode"] == "off":
        return {"result": "off", "problem": settings["problem"]}
    if is_disabled(client_dir):
        return {"result": "disabled"}
    try:
        with file_lock(client_dir, "check.lock", timeout=0):
            return _run_update_locked(client_dir, settings, fetch, now or utc_now(), state_dir or client_dir / ".watch_state")
    except UpdateError as exc:
        if exc.code == "lock_busy":
            return {"result": "busy"}
        raise


def _run_update_locked(
    client_dir: Path, settings: dict[str, Any], fetch: Fetcher, now: datetime.datetime, state_dir: Path
) -> dict[str, Any]:
    try:
        state = load_state(client_dir)
    except UpdateError as exc:
        audit(client_dir, "check_failed", code=exc.code)
        set_notice(client_dir, "needs_human", f"自动升级已停止：状态文件损坏（{exc.detail}）。请机主检查。")
        return {"result": "error", "code": exc.code, "detail": exc.detail}
    if state["halted"]:
        return {"result": "halted", "detail": state["halted"]}

    interval = settings["check_interval_hours"] * 3600
    retry_soon = False
    try:
        out = _check_and_stage(client_dir, settings, fetch, now)
        if out["result"] == "staged":
            m = out.pop("manifest")
            if settings["mode"] != "auto_activate":
                set_notice(client_dir, "ready", f"{m['version']} 已下载并通过验签，等机主确认后激活："
                                                "python client/auto_updater.py --config <config> --activate-staged")
            elif now < parse_iso(m["created_at"]) + datetime.timedelta(hours=settings["min_age_hours"]):
                out["waiting"] = "min_age"
            elif busy_tasks(state_dir, now):
                out["waiting"], retry_soon = "busy", True
            else:
                out = activate_staged(client_dir, settings, "auto", now)
        code = ""
    except UpdateError as exc:
        code = exc.code
        out = {"result": "error", "code": exc.code, "detail": exc.detail}

    with file_lock(client_dir):
        state = load_state(client_dir)
        previous = state["last_result"]
        state["last_result"] = code or out["result"]
        state["fetch_failures"] = state["fetch_failures"] + 1 if code == "download_failed" else 0
        if state["fetch_failures"]:
            interval = min(interval, 900 * 2 ** min(state["fetch_failures"] - 1, 8))
        elif retry_soon:
            interval = 600
        state["next_check_at"] = iso(utc_now() + datetime.timedelta(seconds=interval * random.uniform(0.8, 1.2)))
        save_state(client_dir, state)
    if state["last_result"] != previous:  # 同一结果只记一次，避免离线时刷日志
        audit(client_dir, "check", result=state["last_result"], detail=out.get("detail", ""))
        if code == "manifest_expired":
            set_notice(client_dir, "stale", "发布清单已过期：可能是长期没有新发布，也可能有人在重放旧清单。请机主向发布方核实。")
        elif code and code not in ("download_failed", "trial_in_progress", "release_blacklisted"):
            set_notice(client_dir, "check_failed", f"自动升级检查被拒绝：{code} {out['detail']}。当前版本不受影响。")
    return out


def _check_and_stage(
    client_dir: Path, settings: dict[str, Any], fetch: Fetcher, now: datetime.datetime
) -> dict[str, Any]:
    raw = fetch(manifest_url(settings["repo"]), MAX_MANIFEST_BYTES)
    m = verify_manifest(raw, settings["public_keys"], now)
    digest = hashlib.sha256(raw).hexdigest()
    with file_lock(client_dir):
        state = load_state(client_dir)
        _reconcile(client_dir, state)
        verdict = check_policy(client_dir, state, m, digest)
        state["highest_seen_seq"], state["highest_seen_digest"] = m["release_seq"], digest
        if verdict == "current":
            state["last_applied_seq"] = max(state["last_applied_seq"], m["release_seq"])
        save_state(client_dir, state)
    if verdict == "current":
        return {"result": "current", "version": m["version"]}
    if not m["hot_reloadable"] or m["min_shell_level"] > SHELL_LEVEL:
        set_notice(client_dir, "manual", f"{m['version']} 需要手动更新一次：请更新 client/ 代码并运行 activate.py，各任务窗口不用管。")
        return {"result": "manual_upgrade_required", "version": m["version"]}

    staged = state.get("staged")
    if staged and staged.get("release_seq") == m["release_seq"]:
        try:
            verify_snapshot(client_dir, staged["version_id"], m["files"])
            return {"result": "staged", "version_id": staged["version_id"], "manifest": m}
        except UpdateError:
            pass  # 暂存副本缺失或被改动：重新下载

    ver_id = _install_snapshot(client_dir, m, download_release(m, settings["repo"], fetch))
    with file_lock(client_dir):
        state = load_state(client_dir)
        state["staged"] = {"version_id": ver_id, "release_seq": m["release_seq"], "version": m["version"],
                           "manifest": raw.decode("ascii"), "at": iso(utc_now())}
        save_state(client_dir, state)
    audit(client_dir, "staged", version=m["version"], release_seq=m["release_seq"],
          code_commit=m["code_commit"], version_id=ver_id)
    return {"result": "staged", "version_id": ver_id, "manifest": m}


def protected_versions(client_dir: Path) -> set[str]:
    """activate.py 清理旧快照时必须保留的版本。"""
    try:
        state = load_state(client_dir)
    except UpdateError:
        # 状态不可读时无法判断哪些还有用：全部保留
        root = runtime_versions.versions_dir_path(client_dir)
        return {p.name for p in root.iterdir()} if root.is_dir() else set()
    rel, staged = state.get("release") or {}, state.get("staged") or {}
    return {v for v in (state["last_healthy_version_id"], rel.get("version_id"), rel.get("fallback_version_id"),
                        staged.get("version_id")) if v}


# --------------------------------------------------------------------------
# 健康检查（由 watch_launcher 调用）
# --------------------------------------------------------------------------

def _ids(msgs: list[dict[str, Any]]) -> list[str]:
    return [str(m.get("id") or "") for m in msgs]


def judge_cursor(
    before: dict[str, Any],
    after: dict[str, Any] | None,
    known_before: list[dict[str, Any]] | None,
    known_after: list[dict[str, Any]] | None,
    agent_id: str,
    acked: str | None,
) -> tuple[str, str]:
    """
    比较切换前后的本地游标与 Hub 上的真实消息，返回 (healthy|failed|inconclusive, 原因)。
    known_before / known_after：切换前、首次轮询后，由外壳自己向 Hub 查到的“旧游标之后的全部消息”。
    acked：本次启动参数带的确认 ID（"" 表示确认最新，None 表示没有确认）。
    """
    base = str(before.get("fetched_after_id") or "")
    if after is None:
        return ("failed", "state_lost") if base else ("inconclusive", "no_state")
    cur = str(after.get("fetched_after_id") or "")
    if not base:
        return "healthy", ""  # 新任务，没有旧游标可比
    if not cur:
        return "failed", "cursor_lost"
    if acked is None and after.get("explicit_acked_after_id") != before.get("explicit_acked_after_id"):
        return "inconclusive", "acked_elsewhere"
    pending_after = set(_ids(after.get("pending_events") or []))
    if acked is None and not set(_ids(before.get("pending_events") or [])) <= pending_after:
        return "failed", "pending_lost"
    if known_after is None:
        return "inconclusive", "hub_unreachable"
    order = {mid: i for i, mid in enumerate(_ids(known_after))}
    if cur != base and cur not in order:
        return "failed", "cursor_invalid"
    cur_pos = order.get(cur, -1)
    ack_pos = order.get(acked, -1) if acked else -1
    seen = set(before.get("seen_message_ids") or [])
    for m in known_after[: cur_pos + 1]:
        mid, wo = str(m.get("id") or ""), m.get("waiting_on")
        must_wake = m.get("sender") not in (agent_id, "system") and isinstance(wo, list) and agent_id in wo
        if must_wake and mid not in pending_after and mid not in seen and order[mid] > ack_pos:
            return "failed", "message_lost"
    if known_before and not before.get("pending_events"):
        last = _ids(known_before)[-1]
        if last not in order:
            return "inconclusive", "history_changed"
        if cur_pos < order[last]:
            return "failed", "message_missed"
    return "healthy", ""


class HubProbe:
    """外壳自带的只读 Hub 查询，不依赖快照里的 hub_api，避免用被测代码证明自己。"""

    def __init__(self, config: dict[str, Any]) -> None:
        self.base = str(config["hub_url"]).rstrip("/")
        self.agent_id = str(config["agent_id"])
        self._headers = {"Authorization": f"Bearer {config['api_token']}", "User-Agent": f"AgentBridge/{self.agent_id} (launcher)"}

    def reachable(self, task_id: str) -> bool:
        """查 watcher 用的同一个 /watch 接口：它不可用时，轮询失败不能怪新版。"""
        import httpx
        from urllib.parse import quote

        try:
            r = httpx.get(f"{self.base}/api/tasks/{quote(task_id, safe='')}/watch", headers=self._headers, timeout=5.0)
            return r.status_code == 200 and isinstance(r.json(), dict)
        except (httpx.HTTPError, ValueError):
            return False

    def messages_after(self, task_id: str, cursor: str) -> list[dict[str, Any]] | None:
        import httpx
        from urllib.parse import quote

        out: list[dict[str, Any]] = []
        try:
            with httpx.Client(headers=self._headers, timeout=5.0) as c:
                for _ in range(10):
                    params: dict[str, Any] = {"limit": 100, "include_prompt": "false"}
                    if cursor:
                        params["after_id"] = cursor
                    r = c.get(f"{self.base}/api/tasks/{quote(task_id, safe='')}", params=params)
                    if r.status_code != 200:
                        return None
                    d = r.json()
                    out.extend(d.get("messages") or [])
                    nxt = str(d.get("next_after_id") or cursor)
                    if not d.get("has_more") or not cursor or nxt == cursor:
                        return out
                    cursor = nxt
        except (httpx.HTTPError, ValueError, AttributeError):
            return None
        return None  # 积压过多，无法给出完整结论


class TrialMonitor:
    """盯住一个 launcher 在自动升级版本上的首次轮询。"""

    def __init__(self, client_dir: Path, version_id: str, config: dict[str, Any], state_files: dict[str, Path],
                 health_file: Path, acked: str | None, hot_switched: bool) -> None:
        self.client_dir, self.version_id, self.health_file = client_dir, version_id, health_file
        self.acked, self.hot_switched = acked, hot_switched
        self.probe = HubProbe(config)
        self.state_files = state_files
        self.before = {t: self._read(p) for t, p in state_files.items()}
        self.known = {t: self._known(t) for t in state_files}
        self.started = time.monotonic()
        self.next_try = 0.0
        self.strikes = 0
        self.hub_ok_since: float | None = None
        self.done = False

    @staticmethod
    def needed(client_dir: Path, version_id: str, hot_switched: bool) -> bool:
        """试用期内总要检查；已由别的任务晋升时，热切过来的任务仍检查自己的游标一次。"""
        rel = load_state(client_dir).get("release")
        if not rel or rel.get("version_id") != version_id:
            return False
        return rel["status"] in ("activating", "trial") or (rel["status"] == "healthy" and hot_switched)

    @staticmethod
    def _read(path: Path) -> dict[str, Any] | None:
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else None
        except (OSError, ValueError):
            return None

    def _known(self, task_id: str) -> list[dict[str, Any]] | None:
        base = str((self.before[task_id] or {}).get("fetched_after_id") or "")
        return self.probe.messages_after(task_id, base) if base else []

    def _polled(self) -> bool:
        rec = self._read(self.health_file) or {}
        return rec.get("polled") is True and rec.get("version_id") == self.version_id

    def _judge_all(self) -> tuple[str, str]:
        worst = ("healthy", "")
        for task, path in self.state_files.items():
            before = self.before[task] or {}
            verdict = judge_cursor(before, self._read(path), self.known[task], self._known(task), self.probe.agent_id, self.acked)
            if verdict[0] == "failed":
                return verdict
            if verdict[0] == "inconclusive":
                worst = verdict
        return worst

    def hub_ok(self) -> bool:
        return all(self.probe.reachable(t) for t in self.state_files)

    def tick(self) -> tuple[str, str]:
        """子进程仍在运行时定期调用。返回 (healthy|failed|waiting, 原因)。"""
        now = time.monotonic()
        if self.done or now < self.next_try:
            return "waiting", ""
        self.next_try = now + 1.0
        if self._polled():
            verdict = self._judge_all()
            if verdict[0] == "inconclusive":
                self.next_try = now + 30.0
                return "waiting", verdict[1]
            self.done = True
            return verdict
        if now - self.started > NO_POLL_LIMIT_SEC:
            self.next_try = now + 60.0
            if not self.hub_ok():
                self.hub_ok_since = None
            elif self.hub_ok_since is None:
                self.hub_ok_since = now
            elif now - self.hub_ok_since > HUB_OK_LIMIT_SEC:
                self.done = True
                return "failed", "no_successful_poll"
        return "waiting", ""

    def on_exit(self, rc: int, timed_out: bool) -> tuple[str, str]:
        """
        子进程退出后的结论。正常唤醒(0)、到时(2)、锁占用(4)本身都不算故障；
        断网、配置或参数错误也不能怪到新版头上。
        """
        if self.done:
            return "waiting", ""
        polled = self._polled()
        if polled:
            verdict = self._judge_all()
            if verdict[0] != "inconclusive":
                self.done = True
                return verdict
        elif rc in (0, 75):
            # 没有轮询就退出（重放未确认消息，或版本又被切换）：只查本地游标有没有被破坏
            for task, path in self.state_files.items():
                verdict = judge_cursor(self.before[task] or {}, self._read(path), None, None, self.probe.agent_id, self.acked)
                if verdict[0] == "failed":
                    self.done = True
                    return verdict
        if rc in (0, 4, 75) or rc in EXTERNAL_KILLS or (rc == 2 and timed_out):
            return "waiting", ""
        # 首次启动带的参数未经旧版验证过（参数错误退出 2；确认了无效 ID 退出 1），不据此判定新版故障
        if not self.hot_switched and (rc == 2 or self.acked is not None):
            return "waiting", "args_unproven"
        if not self.hub_ok():
            return "waiting", "hub_unreachable"
        if rc == 3:  # 可能是刚恢复的网络故障：连续两次才算
            self.strikes += 1
            if self.strikes < 2:
                return "retry", "consecutive_errors"
        self.done = True
        return "failed", f"exit_{rc}"

    def restore_cursors(self) -> int:
        """坏版本可能已经写坏游标：恢复切换前的状态。宁可重复唤醒，也不能漏消息。"""
        n = 0
        for task, path in self.state_files.items():
            before = self.before[task]
            if before is None:
                continue
            verdict = judge_cursor(before, self._read(path), self.known[task], self._known(task), self.probe.agent_id, self.acked)
            if verdict[0] != "healthy" and self._read(path) != before:
                _write_json_atomic(path, before)
                n += 1
        return n


# --------------------------------------------------------------------------
# 调度（由 watch_launcher 调用；真正的联网工作在独立子进程里）
# --------------------------------------------------------------------------

class UpdateScheduler:
    def __init__(self, client_dir: Path, config_path: str, state_dir: Path,
                 spawn: Callable[[list[str]], Any] | None = None) -> None:
        self.client_dir, self.config_path, self.state_dir = client_dir, config_path, state_dir
        self._spawn = spawn or self._default_spawn
        self.proc: Any = None
        self.proc_started = 0.0
        self.not_before = time.monotonic() + random.uniform(20, 120)  # 多任务、多机器错开
        self.next_eval = self.not_before
        self.last_hint_check = float("-inf")
        self._hinted = False

    @staticmethod
    def _default_spawn(cmd: list[str]) -> subprocess.Popen:
        return subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def hint(self, recommended: str) -> None:
        """Hub 只能让检查提前，每小时最多一次。"""
        now = time.monotonic()
        snap = runtime_versions.read_active_snapshot(self.client_dir)
        if not snap or now - self.last_hint_check < 3600 or parse_version(recommended) <= parse_version(snap["client_version"]):
            return
        self.last_hint_check = now
        self.next_eval = min(self.next_eval, now + random.uniform(0, 60))
        self._hinted = True

    def tick(self) -> None:
        now = time.monotonic()
        if self.proc is not None:
            if self.proc.poll() is None:
                if now - self.proc_started > 600:
                    self.proc.kill()
                return
            self.proc = None
        if now < self.next_eval:
            return
        self.next_eval = now + 60
        settings = load_settings(load_config_file(self.config_path))
        if settings["mode"] == "off" or is_disabled(self.client_dir):
            return
        state = load_state(self.client_dir)
        if state["halted"]:
            return
        hinted, self._hinted = self._hinted, False
        if not hinted and state["next_check_at"] and iso(utc_now()) < state["next_check_at"]:
            return
        self.proc_started = now
        self.proc = self._spawn([sys.executable, str(CLIENT_DIR / "auto_updater.py"), "--client-dir", str(self.client_dir),
                                 "--config", self.config_path, "--state-dir", str(self.state_dir), "--check"])

    def close(self) -> None:
        """各步写入都是原子的，随时终止都安全。"""
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    self.proc.wait(timeout=2)


def _opt_value(argv: list[str], opt: str) -> str | None:
    for i, a in enumerate(argv):
        if a == opt and i + 1 < len(argv):
            return argv[i + 1]
        if a.startswith(opt + "="):
            return a.split("=", 1)[1]
    return None


class UpgradeGuard:
    """把自动升级接到监督循环上。每个入口都兜住异常：升级功能出错不能中断监督。"""

    def __init__(self, client_dir: Path, state_dir: Path, raw_args: list[str], log: Callable[[str], None]) -> None:
        self._log = log
        self.client_dir, self.state_dir = client_dir, state_dir
        self.config_path = _opt_value(raw_args, "--config") or str(client_dir / "config.json")
        ids = _opt_value(raw_args, "--task-ids") or _opt_value(raw_args, "--task-id") or ""
        self.task_ids = [t.strip() for t in ids.split(",") if t.strip()]
        self.subscription = _opt_value(raw_args, "--subscription") or "default"
        self.acked = self._ack_arg(raw_args)
        self.health_file = client_dir / ".auto_upgrade" / "health" / f"{os.getpid()}.json"
        self.scheduler = None
        self.monitor = None
        self.errors: set[str] = set()
        self.strikes: dict[str, int] = {}
        self.failed_recoveries = 0
        self.next_hint = 0.0
        # --once / --ack 是一次性命令，不做升级检查
        flags = {a.split("=", 1)[0] for a in raw_args}
        if not flags & {"--once", "--ack"}:
            self.scheduler = self._safe(
                lambda: UpdateScheduler(client_dir, self.config_path, state_dir), None
            )

    @staticmethod
    def _ack_arg(argv: list[str]) -> str | None:
        for i, a in enumerate(argv):
            name, _, val = a.partition("=")
            if name in ("--ack-and-watch", "--ack-up-to"):
                if val:
                    return val
                return argv[i + 1] if i + 1 < len(argv) and not argv[i + 1].startswith("-") else ""
        return None

    def _safe(self, fn, default):
        try:
            return fn()
        except Exception as exc:
            text = f"{type(exc).__name__}: {exc}"
            if text not in self.errors:
                self.errors.add(text)
                self._log(f"自动升级功能异常（不影响监督）: {text}")
            return default

    def child_env(self) -> dict[str, str] | None:
        if self.scheduler is None:
            return None
        return {**os.environ, HEALTH_ENV: str(self.health_file)}

    def before_start(self, version_id: str, first: bool) -> None:
        self.monitor = None
        if self.scheduler is None:
            return

        def begin():
            self.health_file.parent.mkdir(parents=True, exist_ok=True)
            self.health_file.unlink(missing_ok=True)
            # 多任务 --all 没有固定任务列表，无法核对游标：不作为晋升依据
            if not self.task_ids or not TrialMonitor.needed(self.client_dir, version_id, not first):
                return None
            cfg = load_config_file(self.config_path)
            safe = [re.sub(r"[^A-Za-z0-9_.-]", "_", s) for s in (str(cfg["agent_id"]), self.subscription)]
            files = {
                t: self.state_dir / safe[0] / f"{re.sub(r'[^A-Za-z0-9_.-]', '_', t)}.{safe[1]}.json"
                for t in self.task_ids
            }
            return TrialMonitor(
                self.client_dir, version_id, cfg, files, self.health_file, self.acked if first else None, not first
            )

        self.monitor = self._safe(begin, None)
        if self.monitor is not None:
            self.monitor.strikes = self.strikes.get(version_id, 0)  # 重启子进程不清零连续失败次数

    def tick(self) -> str:
        """运行中定期调用；返回非空表示当前版本已判定故障，值为原因。"""
        if self.scheduler is None:
            return ""
        self._safe(self.scheduler.tick, None)
        now = time.monotonic()
        if now >= self.next_hint:
            self.next_hint = now + 30
            rec = self._safe(lambda: TrialMonitor._read(self.health_file), None) or {}
            self._safe(lambda: self.scheduler.hint(str(rec.get("recommended_client") or "")), None)
        return self._verdict(lambda: self.monitor.tick()) if self.monitor else ""

    def after_exit(self, rc: int, timed_out: bool) -> str:
        return self._verdict(lambda: self.monitor.on_exit(rc, timed_out)) if self.monitor else ""

    def _verdict(self, fn) -> str:
        kind, reason = self._safe(fn, ("waiting", ""))
        mon = self.monitor
        self.strikes[mon.version_id] = mon.strikes
        if kind == "healthy":
            if self._safe(lambda: promote(self.client_dir, mon.version_id), False):
                self._log(f"新版 {mon.version_id} 健康检查通过")
            return ""
        return reason if kind == "failed" else ("retry" if kind == "retry" else "")

    def recover(self, reason: str) -> dict:
        """子进程已结束后调用：回滚代码，再恢复被写坏的游标。"""
        mon = self.monitor
        res = self._safe(
            lambda: rollback(self.client_dir, mon.version_id, reason), {"result": "rollback_failed"}
        )
        if res["result"] == "rollback_failed":
            self.failed_recoveries += 1
            if self.failed_recoveries >= 2:  # 连停更状态都写不进去时也不能无限重启
                res = {**res, "halted": True}
        restored = self._safe(mon.restore_cursors, 0)
        self._log(f"新版 {mon.version_id} 故障（{reason}）: {res['result']}，恢复游标 {restored} 个")
        return res

    def close(self) -> None:
        if self.scheduler is None:
            return
        self._safe(self.scheduler.close, None)
        self._safe(lambda: self.health_file.unlink(missing_ok=True), None)
        notice = self._safe(lambda: take_owner_notice(self.client_dir), None)
        if notice:
            self._log(f"升级提醒（请转告本机机主）: {notice['message']}")


# --------------------------------------------------------------------------
# 命令行
# --------------------------------------------------------------------------

def status(client_dir: Path, config: dict[str, Any] | None) -> dict[str, Any]:
    out: dict[str, Any] = {"active": _active_id(client_dir) or "source", "disabled": is_disabled(client_dir),
                           "notice": read_notice(client_dir)}
    if config is not None:
        s = load_settings(config)
        out.update(mode=s["mode"], problem=s["problem"], key_ids=[key_id_of(k) for k in s["public_keys"]])
    try:
        st = load_state(client_dir)
        staged = st.get("staged")
        out["state"] = {**st, "staged": {k: v for k, v in staged.items() if k != "manifest"} if staged else None}
    except UpdateError as exc:
        out["state_error"] = str(exc)
    return out


def main() -> int:
    p = argparse.ArgumentParser(description="Agent Bridge Signed Auto Updater (v2.10.0)")
    p.add_argument("--client-dir", default=str(CLIENT_DIR))
    p.add_argument("--config", default="")
    p.add_argument("--state-dir", default="")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--status", action="store_true", help="查看状态")
    g.add_argument("--check", action="store_true", help="立即检查一次")
    g.add_argument("--activate-staged", action="store_true", help="机主确认激活已暂存的版本")
    g.add_argument("--disable", action="store_true", help="一键停用自动升级")
    g.add_argument("--enable", action="store_true", help="撤销 --disable（不改 config.json）")
    g.add_argument("--resume", action="store_true", help="人工处理完毕，解除停更")
    args = p.parse_args()
    cdir = Path(args.client_dir).resolve()
    sdir = Path(args.state_dir).resolve() if args.state_dir else cdir / ".watch_state"
    flag = auto_dir(cdir) / "DISABLED"
    try:
        config = load_config_file(args.config) if args.config else None
        if (args.check or args.activate_staged) and config is None:
            p.error("--check / --activate-staged 需要 --config")
        if args.status:
            out = status(cdir, config)
        elif args.check:
            out = run_update(cdir, config, state_dir=sdir)
        elif args.activate_staged:
            out = activate_staged(cdir, load_settings(config), "owner")
        elif args.disable:
            flag.parent.mkdir(parents=True, exist_ok=True)
            flag.touch()
            audit(cdir, "disabled")
            out = {"result": "disabled"}
        elif args.enable:
            flag.unlink(missing_ok=True)
            audit(cdir, "enabled")
            out = {"result": "enabled"}
        else:
            with file_lock(cdir):
                st = load_state(cdir)
                st["halted"], st["rollback_failures"] = "", 0
                save_state(cdir, st)
            clear_notice(cdir)
            audit(cdir, "resumed")
            out = {"result": "resumed"}
    except UpdateError as exc:
        out = {"result": "error", "code": exc.code, "detail": exc.detail}
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 1 if out.get("result") == "error" else 0


if __name__ == "__main__":
    raise SystemExit(main())
