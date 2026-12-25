"""
Agent Bridge Release Signer (v2.10.0) —— 只由发布机主在自己的电脑上运行。

    python client/release.py keygen --out ~/agent-bridge-release-key.pem
    python client/release.py sign --key ~/agent-bridge-release-key.pem --commit <40位> --version v2.9.1 --seq 2
    python client/release.py verify --public-key <64位十六进制>

- 私钥必须有口令，且不能放在仓库里；口令只从交互式终端读取，没有参数、环境变量或管道入口，
  所以 agent 的后台命令无法完成签名。
- 哈希取自 code_commit 里的 Git 对象，不取工作区文件，避免签到未提交的改动。
- 清单里写的是“代码 commit”，清单本身要在它之后单独提交。
"""

from __future__ import annotations

import argparse
import ast
import datetime
import getpass
import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

CLIENT_DIR = Path(__file__).resolve().parent
if str(CLIENT_DIR) not in sys.path:
    sys.path.insert(0, str(CLIENT_DIR))

import auto_updater as au  # noqa: E402
import runtime_versions  # noqa: E402

MIN_PASSPHRASE = 12


class ReleaseError(Exception):
    pass


def _git(repo: Path, *args: str) -> bytes:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, timeout=30, check=False)
    if r.returncode != 0:
        raise ReleaseError(f"git {args[0]} 失败: {r.stderr.decode('utf-8', 'replace').strip()}")
    return r.stdout


def generate_key(out: Path, passphrase: str, repo: Path) -> str:
    """生成加密私钥（权限 600，不覆盖已有文件），返回公钥。"""
    from cryptography.hazmat.primitives import serialization as s
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    out = out.expanduser().resolve()
    if out.is_relative_to(repo.resolve()):
        raise ReleaseError("私钥不能放在仓库目录里")
    if len(passphrase) < MIN_PASSPHRASE:
        raise ReleaseError(f"口令至少 {MIN_PASSPHRASE} 个字符")
    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(s.Encoding.PEM, s.PrivateFormat.PKCS8, s.BestAvailableEncryption(passphrase.encode("utf-8")))
    fd = os.open(str(out), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(pem)
    return public_hex(key)


def load_key(path: Path, passphrase: str) -> Any:
    from cryptography.hazmat.primitives import serialization as s
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    try:
        key = s.load_pem_private_key(path.expanduser().read_bytes(), passphrase.encode("utf-8"))
    except (TypeError, ValueError) as exc:
        raise ReleaseError("私钥没有口令保护，或口令错误") from exc
    if not isinstance(key, Ed25519PrivateKey):
        raise ReleaseError("不是 Ed25519 私钥")
    return key


def public_hex(key: Any) -> str:
    from cryptography.hazmat.primitives import serialization as s

    return key.public_key().public_bytes(s.Encoding.Raw, s.PublicFormat.Raw).hex()


def tool_params(source: str) -> dict[str, tuple[set[str], set[str]]]:
    """从 mcp_shell.py 源码读出每个工具的（全部参数，必填参数）；只解析，不执行。"""
    out = {}
    for fn in ast.parse(source).body:
        if isinstance(fn, ast.FunctionDef) and any(ast.unparse(d).startswith("mcp.tool") for d in fn.decorator_list):
            a = fn.args
            pos = [x.arg for x in (*a.posonlyargs, *a.args)]
            required = set(pos[: len(pos) - len(a.defaults)])
            required |= {k.arg for k, d in zip(a.kwonlyargs, a.kw_defaults) if d is None}
            out[fn.name] = ({*pos, *(k.arg for k in a.kwonlyargs)}, required)
    return out


def tool_breaks(old: str, new: str) -> list[str]:
    """客户端可能一直用旧的工具定义：旧参数的调用在新版里必须仍然有效。"""
    before, after = tool_params(old), tool_params(new)
    out = []
    for name, (params, required) in before.items():
        if name not in after:
            out.append(f"删除了工具 {name}")
            continue
        out += [f"{name} 删除了参数 {p}" for p in sorted(params - after[name][0])]
        out += [f"{name} 新增了必填参数 {p}" for p in sorted(after[name][1] - required)]
    return out


def build_manifest(
    repo: Path, commit: str, version: str, seq: int, expires_days: int, hot_reloadable: bool | None,
    previous: dict[str, Any] | None, now: datetime.datetime | None = None, allow_shell_change: bool = False,
) -> dict[str, Any]:
    now = (now or au.utc_now()).replace(microsecond=0)
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ReleaseError("--commit 必须是完整的 40 位 commit")
    _git(repo, "cat-file", "-e", f"{commit}^{{commit}}")
    if not 1 <= expires_days <= au.MAX_LIFETIME.days:
        raise ReleaseError(f"有效期须在 1–{au.MAX_LIFETIME.days} 天")

    files: dict[str, dict[str, Any]] = {}
    for name in runtime_versions.CORE_MODULES:
        blob = _git(repo, "show", f"{commit}:client/{name}")
        if not 0 < len(blob) <= au.MAX_FILE_BYTES:
            raise ReleaseError(f"{name} 大小超出范围")
        files[name] = {"sha256": hashlib.sha256(blob).hexdigest(), "size": len(blob)}

    hub_src = _git(repo, "show", f"{commit}:client/hub_api.py").decode("utf-8")
    m = re.search(r'^CLIENT_VERSION = "([^"]+)"', hub_src, re.M)
    if not m or m.group(1) != version:
        raise ReleaseError(f"--version {version} 与代码里的 CLIENT_VERSION {m.group(1) if m else '缺失'} 不一致")
    up_src = _git(repo, "show", f"{commit}:client/auto_updater.py").decode("utf-8")
    lvl = re.search(r"^SHELL_LEVEL = (\d+)", up_src, re.M)
    if not lvl:
        raise ReleaseError("auto_updater.py 缺少 SHELL_LEVEL")

    shell_changed: list[str] = []
    if previous is not None:
        if seq <= previous["release_seq"]:
            raise ReleaseError(f"--seq 必须大于上一版的 {previous['release_seq']}")
        if _git(repo, "ls-tree", "--name-only", previous["code_commit"], "client/mcp_shell.py").strip():
            old, new = (_git(repo, "show", f"{c}:client/mcp_shell.py").decode("utf-8") for c in (previous["code_commit"], commit))
            if breaks := tool_breaks(old, new):
                raise ReleaseError(f"不兼容仍在使用旧工具定义的会话: {'；'.join(breaks)}")
        diff = _git(repo, "diff", "--name-only", previous["code_commit"], commit, "--",
                    *[f"client/{n}" for n in au.SHELL_FILES]).decode().split()
        shell_changed = [Path(p).name for p in diff]
        if shell_changed and not allow_shell_change:
            raise ReleaseError(f"外壳文件有改动: {', '.join(shell_changed)}。这会要求每位机主手动升级一次；"
                               "请先考虑改到快照模块里，确有必要再加 --allow-shell-change")
    if hot_reloadable is None:
        hot_reloadable = previous is not None and not shell_changed
    elif hot_reloadable and shell_changed:
        raise ReleaseError(f"外壳文件有改动，不能标为可热切: {', '.join(shell_changed)}")

    return {
        "schema": au.MANIFEST_SCHEMA,
        "product": au.PRODUCT,
        "version": version,
        "release_seq": seq,
        "code_commit": commit,
        "created_at": au.iso(now),
        "expires_at": au.iso(now + datetime.timedelta(days=expires_days)),
        "hot_reloadable": hot_reloadable,
        "min_shell_level": int(lvl.group(1)),
        "files": files,
    }


def sign_manifest(manifest: dict[str, Any], key: Any) -> bytes:
    pub = public_hex(key)
    m = {**manifest, "key_id": au.key_id_of(pub)}
    m["signature"] = key.sign(au.signing_bytes(m)).hex()
    raw = au.manifest_file_bytes(m)
    au.verify_manifest(raw, [pub], au.parse_iso(m["created_at"]))  # 用节点端同一套规则自查
    return raw


def _ask_tty(prompt: str) -> str:
    if not (sys.stdin.isatty() and sys.stderr.isatty()):
        raise ReleaseError("必须由发布机主在交互式终端里运行")
    return getpass.getpass(prompt)


def main() -> int:
    p = argparse.ArgumentParser(description="Agent Bridge Release Signer (v2.10.0)")
    p.add_argument("--repo", default=str(CLIENT_DIR.parent), help="Git 仓库根目录")
    sub = p.add_subparsers(dest="cmd", required=True)
    k = sub.add_parser("keygen")
    k.add_argument("--out", required=True)
    s = sub.add_parser("sign")
    s.add_argument("--key", required=True)
    s.add_argument("--commit", required=True)
    s.add_argument("--version", required=True)
    s.add_argument("--seq", type=int, required=True)
    s.add_argument("--expires-days", type=int, default=60)
    s.add_argument("--hot-reloadable", choices=("auto", "true", "false"), default="auto",
                   help="auto：与上一版清单相比外壳文件无改动才标为 true；首次发布为 false")
    s.add_argument("--allow-shell-change", action="store_true", help="确认本次必须改外壳，所有机主都要手动升级一次")
    v = sub.add_parser("verify")
    v.add_argument("--public-key", required=True, action="append")
    args = p.parse_args()
    repo = Path(args.repo).resolve()
    path = repo / au.MANIFEST_NAME
    try:
        if args.cmd == "keygen":
            pw = _ask_tty("设置私钥口令: ")
            if pw != _ask_tty("再次输入: "):
                raise ReleaseError("两次口令不一致")
            pub = generate_key(Path(args.out), pw, repo)
            print(f"公钥: {pub}\n指纹: {au.key_id_of(pub)}\n请线下把公钥交给各机主写入 auto_upgrade.public_keys；私钥请离线备份。")
        elif args.cmd == "verify":
            m = au.verify_manifest(path.read_bytes(), args.public_key)
            print(f"验签通过: {m['version']} seq={m['release_seq']} commit={m['code_commit']} 有效至 {m['expires_at']}")
        else:
            previous = None
            if path.exists():
                import json

                previous = json.loads(path.read_text(encoding="ascii"))
            hot = {"auto": None, "true": True, "false": False}[args.hot_reloadable]
            m = build_manifest(repo, args.commit, args.version, args.seq, args.expires_days, hot, previous,
                               allow_shell_change=args.allow_shell_change)
            print(f"即将签发 {m['version']} seq={m['release_seq']} commit={m['code_commit']}\n"
                  f"可热切={m['hot_reloadable']} 有效至 {m['expires_at']}", file=sys.stderr)
            raw = sign_manifest(m, load_key(Path(args.key), _ask_tty("私钥口令（确认签发）: ")))
            tmp = path.with_name(f".{path.name}.tmp")
            tmp.write_bytes(raw)
            os.replace(tmp, path)
            print(f"已写入 {path}。请先推送 {m['code_commit'][:7]}，再把清单作为后续 commit 推送。")
    except (ReleaseError, au.UpdateError, OSError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
