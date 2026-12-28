"""
Agent Bridge Local Auth Control CLI (v2.11.0)

让机主在终端用一行命令管理本机 config.json 的 auth 配置，告别手改 JSON：
- status  : 查看全局与任务实际生效权限（复用 mcp_core.resolve_auth，绝不回显密钥）
- grant   : 授予 readonly / work / trusted（支持多目录、services、push_repos、TTL）
- revoke  : 即时收紧/撤销全局或单任务权限（配合 mcp_core 每次重读配置立即生效）
- migrate : 保守迁移旧 L1–L3 配置到新三档（默认 --dry-run 预览，绝不静默放权）

说明：交互确认用于防误操作，并非针对已有 shell 权限的强隔离；授权修改应由机主本人执行。
"""

from __future__ import annotations

import argparse
import copy
import datetime
import json
import os
import re
import sys
import uuid
from pathlib import Path
from typing import Any

CLIENT_DIR = Path(__file__).resolve().parent
if str(CLIENT_DIR) not in sys.path:
    sys.path.insert(0, str(CLIENT_DIR))

import auth_policy  # noqa: E402

_TTL_PART = re.compile(r"(\d+)\s*([smhdw])", re.IGNORECASE)
_TTL_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


def default_config_path() -> Path:
    env = os.environ.get("AGENT_BRIDGE_CONFIG", "").strip()  # 与 hub_api.load_config 一致
    return Path(env).expanduser().resolve() if env else CLIENT_DIR / "config.json"


def parse_ttl_to_iso(ttl: str, now: datetime.datetime | None = None) -> str:
    """将如 '30m'、'2h'、'1d12h' 转为 UTC ISO 8601 字符串。"""
    raw = (ttl or "").strip()
    if not raw:
        raise ValueError("TTL 不能为空")
    pos = 0
    total_sec = 0
    for m in _TTL_PART.finditer(raw):
        if m.start() != pos:
            raise ValueError(f"无法解析 TTL: {ttl!r}（示例：30m、2h、7d、1h30m）")
        total_sec += int(m.group(1)) * _TTL_UNITS[m.group(2).lower()]
        pos = m.end()
    if pos != len(raw) or total_sec <= 0:
        raise ValueError(f"无法解析 TTL: {ttl!r}（示例：30m、2h、7d、1h30m）")
    base = now or datetime.datetime.now(datetime.timezone.utc)
    if base.tzinfo is None:
        base = base.replace(tzinfo=datetime.timezone.utc)
    target = base + datetime.timedelta(seconds=total_sec)
    return target.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def validate_future_iso(raw_until: str) -> str:
    s = (raw_until or "").strip()
    if not s:
        return ""
    try:
        dt = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
    except Exception as exc:
        raise ValueError(f"valid_until 格式无效: {raw_until!r}（需 ISO 8601，如 2026-12-31T23:59:59Z）") from exc
    if dt <= datetime.datetime.now(datetime.timezone.utc):
        raise ValueError(f"valid_until 必须晚于当前时间: {raw_until!r}")
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_config_file(config_path: Path) -> dict[str, Any]:
    if not config_path.is_file():
        raise FileNotFoundError(f"配置文件不存在: {config_path}")
    try:
        data = json.loads(config_path.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        raise ValueError(f"解析配置文件失败（{type(exc).__name__}）") from exc
    if not isinstance(data, dict):
        raise ValueError("配置文件顶层必须是 JSON 对象")
    return data


def _write_private(path: Path, payload: bytes, mode: int) -> None:
    """内容含 api_token：先以 0600 新建再写入，不留下别人可读的瞬间。"""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(payload)
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def save_config_atomic(
    config_path: Path, data: dict[str, Any], backup: bool = True, expected: dict[str, Any] | None = None
) -> Path | None:
    """
    备份原配置并通过同目录临时文件 + os.replace 原子写回，避免并发读到半个文件。
    传入 expected（计算变更时读到的内容）时，若文件已被别处改过就拒绝写入，避免把刚撤销的授权又写回去。
    """
    if expected is not None and load_config_file(config_path) != expected:
        raise ValueError("配置文件在确认期间已被修改，未写入；请重新运行本命令")
    mode = 0o600
    bak_path: Path | None = None
    if config_path.is_file():
        mode = config_path.stat().st_mode & 0o777
        if backup:
            stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            bak_path = config_path.with_name(f"{config_path.name}.bak.{stamp}.{uuid.uuid4().hex[:6]}")
            _write_private(bak_path, config_path.read_bytes(), mode)
    tmp_path = config_path.with_name(f".{config_path.name}.tmp.{uuid.uuid4().hex[:8]}")
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    try:
        _write_private(tmp_path, payload.encode("utf-8"), mode)
        os.replace(tmp_path, config_path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return bak_path


def _resolve_max(config: dict[str, Any], task_id: str) -> dict[str, Any]:
    """旧配置不带参数时只显示 L1；这里取它实际允许的最高档，变更前后才能如实比较。"""
    res = auth_policy.resolve_auth(config, task_id)
    return auth_policy.resolve_auth(config, task_id, "L3") if res["scheme"] == "legacy" else res


def snapshot_auth_view(config: dict[str, Any], task_id: str = "") -> dict[str, Any]:
    """用 auth_policy.resolve_auth 提取不含任何密钥的生效权限视图。"""
    res = _resolve_max(config, task_id)
    return {
        "task_id": task_id or "(global)",
        "scheme": res["scheme"],
        "level": res["level"],
        "allowed_dirs": list(res.get("allowed_dirs") or []),
        "services": list(res.get("services") or []),
        "push_repos": list(res.get("push_repos") or []),
        "direct_reply": bool(res.get("direct_reply")),
        "unattended_reply": bool(res.get("unattended_reply")),
        "valid_until": str(res.get("valid_until") or ""),
        "clamped": bool(res.get("clamped")),
        "notice": str(res.get("notice") or ""),
    }


def format_auth_view(view: dict[str, Any], indent: str = "  ") -> str:
    lines = [
        f"{indent}作用域      : {view['task_id']}",
        f"{indent}生效档位    : {view['level']} (scheme={view['scheme']})",
        f"{indent}允许目录    : {', '.join(view['allowed_dirs']) or '(无)'}",
        f"{indent}交互直发    : {'开启' if view['direct_reply'] else '关闭'}",
        f"{indent}无人值守发帖: {'开启' if view['unattended_reply'] else '关闭'}",
    ]
    if view["services"]:
        lines.append(f"{indent}允许服务    : {', '.join(view['services'])}")
    if view["push_repos"]:
        lines.append(f"{indent}允许推送仓库: {', '.join(view['push_repos'])}")
    if view["valid_until"]:
        lines.append(f"{indent}有效期至    : {view['valid_until']}")
    if view["notice"]:
        lines.append(f"{indent}说明        : {view['notice']}")
    return "\n".join(lines)


def format_diff(before: dict[str, Any], after: dict[str, Any]) -> str:
    return (
        "--- 变更前 ---\n"
        + format_auth_view(before)
        + "\n--- 变更后 ---\n"
        + format_auth_view(after)
    )


def _task_ids(config: dict[str, Any]) -> list[str]:
    auth = config.get("auth") if isinstance(config.get("auth"), dict) else {}
    tasks = auth.get("tasks") if isinstance(auth.get("tasks"), dict) else {}
    return sorted(tasks)


_LEVEL_RANK = {"L1": 0, "readonly": 1, "L2a": 1, "L2b": 2, "L3": 3, "work": 3, "trusted": 4}


def widened(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    """after 比 before 多出的权限。没有目录的 readonly 与 L1 一样读不到任何目录，不算放宽。"""
    out: list[str] = []
    no_reach = after["level"] == "readonly" and not after["allowed_dirs"]
    if _LEVEL_RANK[after["level"]] > _LEVEL_RANK[before["level"]] and not no_reach:
        out.append(f"档位 {before['level']} → {after['level']}")
    # 旧格式的目录没有规范化，先统一解析（例如 macOS 的 /var 实际是 /private/var）
    olds = [Path(d).expanduser().resolve() for d in before["allowed_dirs"]]
    news = {d: Path(d).expanduser().resolve() for d in after["allowed_dirs"]}
    extra = [d for d, p in news.items() if not any(p == o or o in p.parents for o in olds)]
    if extra:
        out.append(f"目录 {', '.join(extra)}")
    for key in ("services", "push_repos"):
        more = [x for x in after[key] if x not in before[key]]
        if more:
            out.append(f"{key} {', '.join(more)}")
    out += [key for key in ("direct_reply", "unattended_reply") if after[key] and not before[key]]
    return out


def _assert_not_widened(old: dict[str, Any], new: dict[str, Any]) -> None:
    """撤销和迁移的最后一道检查：全局、每个已配置任务、以及任意未配置任务都不能变宽。"""
    for tid in ["", *sorted(set(_task_ids(old)) | set(_task_ids(new)))]:
        more = widened(snapshot_auth_view(old, tid), snapshot_auth_view(new, tid))
        if more:
            raise ValueError(f"内部检查未通过，{tid or '全局'} 的权限会变宽（{'；'.join(more)}），未写入")


def format_changes(old: dict[str, Any], new: dict[str, Any], task_id: str = "") -> str:
    """单任务变更只显示该任务；全局变更要一并列出实际受影响的每个任务。"""
    parts = [format_diff(snapshot_auth_view(old, task_id), snapshot_auth_view(new, task_id))]
    if not task_id:
        for tid in sorted(set(_task_ids(old)) | set(_task_ids(new))):
            before, after = snapshot_auth_view(old, tid), snapshot_auth_view(new, tid)
            if before != after:
                parts.append(f"[任务 {tid} 也会受影响]\n" + format_diff(before, after))
    return "\n\n".join(parts)


def _validate_dirs_arg(raw_dirs: list[str]) -> list[str]:
    cleaned: list[str] = []
    for d in raw_dirs:
        norm, err = auth_policy.check_allowed_dir(d)
        if err:
            raise ValueError(f"目录无效 {d!r}: {err}")
        if norm not in cleaned:
            cleaned.append(norm)
    return cleaned


def _validate_services_arg(raw_services: list[str]) -> list[str]:
    cleaned: list[str] = []
    for s in raw_services:
        item = (s or "").strip()
        if not auth_policy.is_valid_service_name(item):
            raise ValueError(f"服务名无效 {s!r}（不能为空且不支持通配符 *）")
        if item not in cleaned:
            cleaned.append(item)
    return cleaned


def _validate_repos_arg(raw_repos: list[str]) -> list[str]:
    cleaned: list[str] = []
    for r in raw_repos:
        item = (r or "").strip()
        if not auth_policy.is_valid_repo_name(item):
            raise ValueError(f"仓库名无效 {r!r}（须为 owner/repo 格式，不支持通配符）")
        if item not in cleaned:
            cleaned.append(item)
    return cleaned


def build_granted_config(
    config: dict[str, Any],
    *,
    mode: str,
    task_id: str = "",
    dirs: list[str] | None = None,
    services: list[str] | None = None,
    push_repos: list[str] | None = None,
    valid_until: str = "",
    unattended_reply: bool | None = None,
    direct_reply: bool | None = None,
) -> dict[str, Any]:
    if mode not in auth_policy.AUTH_MODES:
        raise ValueError(f"不支持的档位: {mode!r}（可选：readonly / work / trusted）")

    norm_dirs = _validate_dirs_arg(dirs or [])
    norm_services = _validate_services_arg(services or [])
    norm_repos = _validate_repos_arg(push_repos or [])
    if mode != "trusted" and (norm_services or norm_repos):
        raise ValueError("仅 trusted 档支持配置 --service 或 --push-repo")

    new_cfg = copy.deepcopy(config)
    auth = new_cfg.get("auth")
    if not isinstance(auth, dict):
        auth = {}
        new_cfg["auth"] = auth

    if task_id:
        tasks = auth.get("tasks")
        if not isinstance(tasks, dict):
            tasks = {}
            auth["tasks"] = tasks
        existing = tasks.get(task_id)
        target: dict[str, Any] = copy.deepcopy(existing) if isinstance(existing, dict) else {}
        tasks[task_id] = target
    else:
        target = auth

    # 切到新三档后清理旧 legacy 字段，避免语义混淆
    target.pop("max_tier", None)
    target["mode"] = mode

    if norm_dirs:
        target["allowed_dirs"] = norm_dirs
        target.pop("allowed_dir", None)
    elif mode != "readonly":
        # 未新传 --dir 时，检查当前目标或全局是否已有有效目录
        eff_dirs, _ = auth_policy.resolve_dirs(auth, target if task_id else {})
        if not eff_dirs:
            raise ValueError(f"授予 {mode} 档需要至少一个有效的 --dir 绝对路径")

    if mode == "trusted":
        if services is not None:
            target["services"] = norm_services
        if push_repos is not None:
            target["push_repos"] = norm_repos
    else:
        target.pop("services", None)
        target.pop("push_repos", None)

    if valid_until:
        target["valid_until"] = valid_until
    else:
        target.pop("valid_until", None)

    if unattended_reply is not None:
        target["unattended_reply"] = bool(unattended_reply)
    if direct_reply is not None:
        target["direct_reply"] = bool(direct_reply)
    # 没有传 --direct-reply / --no-direct-reply 时保留原值：机主明确关掉的开关不能顺带打开

    # 最终用 resolve_auth 自检，确保没有意外降级或报错
    check = auth_policy.resolve_auth(new_cfg, task_id)
    if check["level"] != mode:
        raise ValueError(f"配置校验未通过：期望 {mode}，实际解析为 {check['level']}（{check['notice']}）")
    return new_cfg


def _tightened(config: dict[str, Any], task_id: str) -> dict[str, Any]:
    """按当前实际权限收紧。原本是旧规则（L1–L3）或写错的，收到 L1；不能改成 readonly，否则反而多出读目录的权限。"""
    off = {"direct_reply": False, "unattended_reply": False}
    before = auth_policy.resolve_auth(config, task_id)
    if before["scheme"] != "mode":
        return {"max_tier": "L1", **off}
    # 写明目录：不写会继承全局目录，可能比该任务原来的更宽
    return {"mode": "readonly", "allowed_dirs": list(before["allowed_dirs"]), **off}


def build_revoked_config(
    config: dict[str, Any],
    *,
    task_id: str = "",
    keep_tasks: bool = False,
) -> dict[str, Any]:
    """
    收紧/撤销权限，任何情况下都不会比原来宽：
    - 指定 --task：只收紧该任务（写明档位和目录，防止删键后反向继承全局高权）。
    - 全局撤销：收紧全局，默认同步收紧所有 tasks。
    """
    new_cfg = copy.deepcopy(config)
    auth = new_cfg.get("auth")
    if not isinstance(auth, dict):
        auth = new_cfg["auth"] = {}
    tasks = auth.get("tasks") if isinstance(auth.get("tasks"), dict) else {}

    if task_id:
        auth["tasks"] = {**tasks, task_id: _tightened(config, task_id)}
    else:
        if tasks and not keep_tasks:
            tasks = {tid: _tightened(config, tid) for tid in tasks}
        new_auth = _tightened(config, "")
        if tasks and auth.get("valid_until"):
            # 任务可能继承全局有效期；删掉它会让已过期或限时的任务授权变成长期有效
            new_auth["valid_until"] = auth["valid_until"]
        if tasks:
            new_auth["tasks"] = tasks
        new_cfg["auth"] = new_auth
        for tid in tasks if keep_tasks else ():
            # 原本靠全局设置限制住的任务，保留原样反而会变宽，一并收紧
            if widened(snapshot_auth_view(config, tid), snapshot_auth_view(new_cfg, tid)):
                new_auth["tasks"] = {**new_auth["tasks"], tid: _tightened(config, tid)}
    _assert_not_widened(config, new_cfg)
    return new_cfg


def _migrate_legacy(config: dict[str, Any], task_id: str) -> dict[str, Any]:
    """
    把一处旧 L1–L3 配置换成新档位，只会相同或更严：
    L3 → work；L2a / L2b → readonly（L2b 不能改正式文件，换成 work 会放宽）；L1 或已过期 → 不带目录的 readonly。
    """
    view = snapshot_auth_view(config, task_id)
    dirs = []
    if view["level"] != "L1" and view["allowed_dirs"]:
        norm, err = auth_policy.check_allowed_dir(view["allowed_dirs"][0])
        dirs = [] if err else [norm]
    out: dict[str, Any] = {
        "mode": "work" if view["level"] == "L3" and dirs else "readonly",
        "allowed_dirs": dirs,  # 空数组也写明，避免继承全局目录
        "direct_reply": view["direct_reply"],
        "unattended_reply": view["unattended_reply"],
    }
    if view["valid_until"] and not auth_policy.is_iso_expired(view["valid_until"]):
        out["valid_until"] = view["valid_until"]
    return out


def build_migrated_config(config: dict[str, Any]) -> dict[str, Any]:
    """只改旧格式的部分。已经写了 mode 的、以及写错的，原样保留；绝不自动选 trusted。"""
    new_cfg = copy.deepcopy(config)
    auth = config.get("auth") if isinstance(config.get("auth"), dict) else {}
    tasks = auth.get("tasks") if isinstance(auth.get("tasks"), dict) else {}
    global_legacy = auth_policy.resolve_auth(config, "")["scheme"] == "legacy"

    new_tasks: dict[str, Any] = {}
    for tid, raw in tasks.items():
        scheme = auth_policy.resolve_auth(config, tid)["scheme"]
        if scheme == "legacy":
            new_tasks[tid] = _migrate_legacy(config, tid)
        elif scheme == "mode" and global_legacy:
            # 全局即将改写：把该任务原来从全局继承的值固定下来，保持它的实际权限不变
            section = {"mode": raw} if isinstance(raw, str) else copy.deepcopy(raw)
            view = snapshot_auth_view(config, tid)
            if "allowed_dirs" not in section and "allowed_dir" not in section:
                section["allowed_dirs"] = view["allowed_dirs"]
            section.setdefault("direct_reply", view["direct_reply"])
            section.setdefault("unattended_reply", view["unattended_reply"])
            if "valid_until" not in section and auth.get("valid_until"):
                section["valid_until"] = auth["valid_until"]
            new_tasks[tid] = section
        else:
            new_tasks[tid] = copy.deepcopy(raw)

    if global_legacy:
        new_cfg["auth"] = _migrate_legacy(config, "")
    if new_tasks:
        new_cfg["auth"]["tasks"] = new_tasks
    _assert_not_widened(config, new_cfg)
    return new_cfg


def migration_expiry_notes(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    """限时的旧授权到期后退到 L1（不能读目录）；迁移后退到 readonly，仍可读。确认前逐项说明。"""
    notes = []
    for tid in ["", *_task_ids(old)]:
        before, after = snapshot_auth_view(old, tid), snapshot_auth_view(new, tid)
        if before["scheme"] == "legacy" and after["scheme"] == "mode" and after["valid_until"] and after["allowed_dirs"]:
            notes.append(
                f"{'任务 ' + tid if tid else '全局'}：{after['valid_until']} 到期后仍可读 {', '.join(after['allowed_dirs'])}"
                "（旧规则到期后不能读）"
            )
    return notes


def _confirm_interactive(prompt_text: str, expect: str = "yes") -> bool:
    if not sys.stdin.isatty():
        return False
    try:
        ans = input(prompt_text).strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    return ans == expect.lower()


def cmd_status(args: argparse.Namespace, config_path: Path) -> int:
    cfg = load_config_file(config_path)
    auth = cfg.get("auth") if isinstance(cfg.get("auth"), dict) else {}
    tasks = auth.get("tasks") if isinstance(auth.get("tasks"), dict) else {}

    views: list[dict[str, Any]] = []
    if args.task:
        views.append(snapshot_auth_view(cfg, args.task))
    else:
        views.append(snapshot_auth_view(cfg, ""))
        for tid in sorted(tasks.keys()):
            views.append(snapshot_auth_view(cfg, tid))

    if args.json:
        print(json.dumps(views if not args.task else views[0], ensure_ascii=False, indent=2))
        return 0

    print(f"配置文件: {config_path}")
    for i, v in enumerate(views):
        if i > 0:
            print("-" * 40)
        print(format_auth_view(v))
    return 0


def cmd_grant(args: argparse.Namespace, config_path: Path) -> int:
    cfg = load_config_file(config_path)
    task_id = (args.task or "").strip()

    if args.ttl and args.until:
        raise ValueError("--ttl 与 --until 不能同时指定")
    valid_until = ""
    if args.ttl:
        valid_until = parse_ttl_to_iso(args.ttl)
    elif args.until:
        valid_until = validate_future_iso(args.until)

    unattended: bool | None = None
    if args.unattended_reply:
        unattended = True
    elif args.no_unattended_reply:
        unattended = False
    elif args.mode == "trusted" and not args.yes and sys.stdin.isatty():
        if _confirm_interactive("是否同时开启无人值守自动发帖 (unattended_reply=true)？输入 yes 开启，直接回车保持关闭: ", "yes"):
            unattended = True

    direct: bool | None = True if args.direct_reply else (False if args.no_direct_reply else None)
    if unattended:
        if direct is False:
            raise ValueError("--unattended-reply 与 --no-direct-reply 冲突：关闭直接回复时，无人值守也不会发帖")
        direct = True  # 明确要求无人值守发帖，就包含直接回复；变更会在下面的差异里列出

    new_cfg = build_granted_config(
        cfg,
        mode=args.mode,
        task_id=task_id,
        dirs=args.dir,
        services=args.service if args.service else None,
        push_repos=args.push_repo if args.push_repo else None,
        valid_until=valid_until,
        unattended_reply=unattended,
        direct_reply=direct,
    )

    print(format_changes(cfg, new_cfg, task_id))
    if args.mode != "readonly" and not snapshot_auth_view(new_cfg, task_id)["direct_reply"]:
        print("\n提示：交互直发仍是关闭的（保留原设置）；要打开请加 --direct-reply。")

    if args.mode == "trusted":
        print("\n[trusted 档位依然保留的 5 条不可逆硬红线]")
        for idx, rule in enumerate(auth_policy.TRUSTED_RED_LINES, 1):
            print(f"  {idx}. {rule}")

    if not args.yes:
        if not sys.stdin.isatty():
            print("错误：放权需要机主确认。请机主本人在终端里运行同一条命令；Agent 不要自行加 --yes。", file=sys.stderr)
            return 2
        if not _confirm_interactive("\n确认写入以上授权变更？请输入 yes 继续: ", "yes"):
            print("已取消，未修改配置文件。")
            return 1

    bak = save_config_atomic(config_path, new_cfg, backup=True, expected=cfg)
    print(f"\n已原子更新授权配置（下一次工具调用立即生效）。备份文件: {bak}")
    return 0


def cmd_revoke(args: argparse.Namespace, config_path: Path) -> int:
    cfg = load_config_file(config_path)
    task_id = (args.task or "").strip()
    new_cfg = build_revoked_config(cfg, task_id=task_id, keep_tasks=args.keep_tasks)

    print(format_changes(cfg, new_cfg, task_id))

    bak = save_config_atomic(config_path, new_cfg, backup=True, expected=cfg)
    print(f"\n已收回权限并原子更新配置（下一次工具调用立即生效）。备份文件: {bak}")
    return 0


def cmd_migrate(args: argparse.Namespace, config_path: Path) -> int:
    cfg = load_config_file(config_path)
    new_cfg = build_migrated_config(cfg)

    if new_cfg == cfg:
        print("没有需要迁移的旧格式配置，未修改文件。")
        return 0
    print(format_changes(cfg, new_cfg))
    notes = migration_expiry_notes(cfg, new_cfg)
    if notes:
        print("\n[注意] 迁移后，以下限时授权到期时不会完全收回：")
        print("\n".join(f"  - {n}" for n in notes))
        print("  到期后要彻底收回，请届时把该处的 allowed_dirs 改为 []；不接受就不要迁移。")

    if not args.apply:
        print("\n[dry-run 预览] 未修改配置文件。确认无误后请追加 --apply 写入。")
        return 0

    if not args.yes:
        if not sys.stdin.isatty():
            print("错误：迁移需要机主确认。请机主本人在终端里运行同一条命令；Agent 不要自行加 --yes。", file=sys.stderr)
            return 2
        if not _confirm_interactive("\n确认应用以上迁移？请输入 yes 继续: ", "yes"):
            print("已取消，未修改配置文件。")
            return 1

    bak = save_config_atomic(config_path, new_cfg, backup=True, expected=cfg)
    print(f"\n已完成迁移并原子更新配置。备份文件: {bak}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="auth_ctl.py",
        description="Agent Bridge 本机授权管理 CLI（status / grant / revoke / migrate）",
    )
    p.add_argument("--config", default="", help="config.json 路径（默认同目录 client/config.json）")
    sub = p.add_subparsers(dest="command", required=True)

    p_st = sub.add_parser("status", help="查看当前生效的授权状态")
    p_st.add_argument("--task", default="", help="指定 task_id（省略则展示全局及所有已配置任务）")
    p_st.add_argument("--json", action="store_true", help="以 JSON 格式输出")

    p_gr = sub.add_parser("grant", aliases=["set"], help="授予 readonly / work / trusted 档位")
    p_gr.add_argument("mode", choices=["readonly", "work", "trusted"], help="目标授权档位")
    p_gr.add_argument("--task", default="", help="仅针对指定 task_id（省略则修改全局默认）")
    p_gr.add_argument("--dir", action="append", default=[], help="允许目录（绝对路径，可重复传多次）")
    p_gr.add_argument("--service", action="append", default=[], help="trusted 档允许重启的服务名（可重复，禁用 *）")
    p_gr.add_argument("--push-repo", action="append", default=[], help="trusted 档允许推送工作分支的仓库 owner/repo（可重复）")
    p_gr.add_argument("--ttl", default="", help="临时有效期，如 30m、2h、7d（省略则长期有效）")
    p_gr.add_argument("--until", default="", help="绝对过期时间（ISO 8601，与 --ttl 互斥）")
    grp_u = p_gr.add_mutually_exclusive_group()
    grp_u.add_argument("--unattended-reply", action="store_true", help="显式开启无人值守自动发帖")
    grp_u.add_argument("--no-unattended-reply", action="store_true", help="显式关闭无人值守自动发帖")
    grp_d = p_gr.add_mutually_exclusive_group()
    grp_d.add_argument("--direct-reply", action="store_true", help="打开交互式频道直接回复（不传则保留原设置）")
    grp_d.add_argument("--no-direct-reply", action="store_true", help="关闭交互式频道直接回复")
    p_gr.add_argument("--yes", "-y", action="store_true", help="跳过交互确认直接写入")

    p_rv = sub.add_parser("revoke", help="即时收紧/撤销授权（只会更严，不需要确认）")
    p_rv.add_argument("--task", default="", help="仅撤销指定 task_id（省略则全局撤销）")
    p_rv.add_argument("--keep-tasks", action="store_true", help="全局撤销时保留 tasks 下的单独配置")
    p_rv.add_argument("--yes", "-y", action="store_true", help="兼容参数（revoke 属收紧动作，默认直接生效）")

    p_mg = sub.add_parser("migrate", help="将旧 L1–L3 配置保守迁移为新三档（绝不静默放权）")
    grp_m = p_mg.add_mutually_exclusive_group()
    grp_m.add_argument("--dry-run", action="store_true", help="仅预览变更前后差异（默认）")
    grp_m.add_argument("--apply", action="store_true", help="备份并原子写入迁移结果")
    p_mg.add_argument("--yes", "-y", action="store_true", help="配合 --apply 跳过交互确认")

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    config_path = Path(args.config).expanduser().resolve() if args.config else default_config_path()
    try:
        if args.command == "status":
            return cmd_status(args, config_path)
        if args.command in ("grant", "set"):
            return cmd_grant(args, config_path)
        if args.command == "revoke":
            return cmd_revoke(args, config_path)
        if args.command == "migrate":
            return cmd_migrate(args, config_path)
        parser.error(f"未知命令: {args.command}")
        return 2
    except Exception as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
