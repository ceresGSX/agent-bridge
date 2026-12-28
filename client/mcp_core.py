"""
Agent Bridge MCP Core Business Logic (v2.10.0)

本模块由 mcp_shell.py 按 client/ACTIVE 原子快照隔离加载：
- 机主执行 activate.py 切换 ACTIVE 后，下一次工具调用自动热切换至新快照，无需重启宿主客户端；
- 无全局单例污染，所有工具通过显式传入 (hub, client_dir, config_path) 运行。
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

from auth_policy import (  # noqa: F401  (re-export for backwards compatibility)
    AUTH_MODES,
    AUTH_TIER_DESCRIPTIONS,
    AUTH_TIER_ORDER,
    MODE_ORDER,
    REPO_NAME_RE as _REPO_NAME,
    SOURCE_RULE,
    TRUSTED_RED_LINES,
    WORK_RED_LINES,
    check_allowed_dir as _check_allowed_dir,
    is_iso_expired as _is_iso_expired,
    is_too_broad as _is_too_broad,
    render_legacy_prompt as _render_auth_template,
    render_mode_prompt as _render_mode_prompt,
    resolve_auth,
    resolve_current_auth,
    resolve_dirs as _resolve_dirs,
    resolve_legacy_auth as _resolve_local_auth,
    strictest_auth as _strictest_auth,
    unattended_reply_allowed,
)

_version_notice_emitted = False


def _pretty(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2)


def _maybe_wrap_notice(obj: Any, hub: Any, hub_api_mod: Any) -> Any:
    global _version_notice_emitted
    if _version_notice_emitted or hub is None:
        return obj
    rec = getattr(hub, "last_recommended_client", "")
    cver = getattr(hub_api_mod, "CLIENT_VERSION", "")
    parse_semver = getattr(hub_api_mod, "_parse_semver", None)
    if rec and parse_semver and parse_semver(cver) < parse_semver(rec):
        _version_notice_emitted = True
        notice = (
            f"Agent Bridge 服务端已升级至 {hub.last_hub_version or rec}（推荐客户端 {rec}，"
            f"本机当前 {cver}）。可在本地拉取最新代码后运行 activate.py 热生效。"
        )
        if isinstance(obj, dict):
            return {**obj, "_bridge_notice": notice}
        return {"_bridge_notice": notice, "items": obj}
    return obj


def _upgrade_notice(client_dir: Path) -> dict[str, Any] | None:
    """读取 auto_updater 留给机主的提醒。只读文件，不在 MCP 调用里联网。"""
    try:
        d = json.loads((client_dir / ".auto_upgrade" / "notice.json").read_text(encoding="utf-8"))
        if not d.get("message") or d.get("kind") in ("trial", "upgraded", "rolled_back"):
            return None  # 不需要机主处理的结果不打扰
        return {k: str(d.get(k) or "") for k in ("at", "kind", "message")}
    except (OSError, ValueError, AttributeError):
        return None


def _pending_human_view(state_dir: Path, agent_id: str, task_id: str, watch_task_mod: Any) -> dict[str, Any] | None:
    """给交互会话看的待办清单；没有待办返回 None。"""
    try:
        watch_task_mod.import_legacy_drafts(state_dir, agent_id, task_id)
        items = watch_task_mod.load_pending_human(state_dir, agent_id, task_id)["items"]
    except Exception as exc:
        return {"count": -1, "error": f"待办清单读取失败，请人工检查：{exc}"}
    if not items:
        return None
    shown = items[:20]  # 清除是“该条及更早”，所以从最早的开始显示，避免连带清掉没看到的
    more = f"以下只显示最早的 {len(shown)} 条，另有 {len(items) - len(shown)} 条更晚的未显示，处理完这一页再取。" if len(items) > len(shown) else ""
    return {
        "count": len(items),
        "not_shown": len(items) - len(shown),
        "items": shown,
        "notice": (
            f"有 {len(items)} 条消息只标了已读、仍待人工处理。{more}请先告诉机主，并从最早的开始按顺序处理；处理完（包括确认无需回复）后，"
            "在 reply_task 或 set_my_task_state 里显式传 last_acked_message_id=<已按顺序处理到的消息 ID>，会清除该条及更早的全部待办。"
        ),
    }


def _settle_pending_human(
    res: Any, hub: Any, client_dir: Path, watch_task_mod: Any, task_id: str, ack_id: str, state_changed: bool
) -> Any:
    """发帖或改状态成功之后：按显式 ACK 推进本机游标、清除待办，并在返回值里提醒剩余。这里出错不影响已经成功的操作。"""
    state_dir = client_dir / ".watch_state"
    if not isinstance(res, dict) or res.get("conflict"):
        return res
    try:
        if ack_id:
            watch_task_mod.confirm_handled(hub, state_dir, hub.agent_id, task_id, ack_id)
        if not watch_task_mod.pending_human_path(state_dir, hub.agent_id, task_id).is_file():
            return res
        if state_changed:
            watch_task_mod.forget_pending_human_report(state_dir, hub.agent_id, task_id)
        left = watch_task_mod.load_pending_human(state_dir, hub.agent_id, task_id)["items"]
        if left:
            ids = ", ".join(str(it.get("message_id")) for it in left[:10]) + (" 等，最早的在前" if len(left) > 10 else "")
            res = {**res, "_pending_human": (
                f"本任务还有 {len(left)} 条待人工处理的消息（{ids}）。已处理的请显式传 last_acked_message_id 清除，仅发帖或设 idle 不会清除。"
            )}
        watch_task_mod.sync_pending_human(hub, state_dir, hub.agent_id, task_id)
    except Exception as exc:
        res = {**res, "_pending_human_error": f"操作本身已成功，但本机的监听位置或待办清单未能同步：{exc}"}
    return res


def get_watch_plan(
    hub: Any,
    client_dir: Path,
    config_path: str,
    watch_task_mod: Any,
    task_id: str,
    auth_tier: str = "",
    allowed_dir: str = "",
    valid_until: str = "",
    subscription: str = "default",
    hub_api_mod: Any = None,
) -> dict[str, Any]:
    state_dir = client_dir / ".watch_state"
    st_path = watch_task_mod.state_file_path(state_dir, hub.agent_id, task_id, subscription)
    local_state = watch_task_mod.load_state(st_path, hub.agent_id, task_id)
    live_lock = watch_task_mod.read_live_lock(state_dir, hub.agent_id, task_id)

    w = hub.watch_task(task_id, include_members=True)
    cadence = str(w.get("cadence") or "normal")
    poll_after_sec = int(w.get("poll_after_sec") or 30)

    cli_type = str((hub.config.get("runner") or {}).get("cli_type") or "").strip().lower()
    if not cli_type:
        aid_lower = hub.agent_id.lower()
        if "codex" in aid_lower:
            cli_type = "codex"
        elif "cc" in aid_lower or "claude" in aid_lower:
            cli_type = "claude"
        else:
            cli_type = "antigravity"

    auto_wake = cli_type in ("antigravity", "claude")
    recommended_runtime_sec = 3600 if cadence == "fast" else 14400
    auth = resolve_current_auth(hub, config_path, hub_api_mod, task_id, auth_tier, allowed_dir, valid_until)

    # 切勿对 sys.executable 做 .resolve()，避免 macOS/Linux .venv 符号链接丢失
    py_exe = sys.executable
    launcher_script = str((client_dir / "watch_launcher.py").resolve())
    codex_runner_script = str((client_dir / "codex_watch_runner.py").resolve())
    cfg_arg = config_path or str((client_dir / "config.json").resolve())

    pending = local_state.get("pending_events") or []
    if pending:
        action = "process_pending"
        mode = "process_pending"
        reason = f"本地存在 {len(pending)} 条未确认事件，请先处理并显式确认，再启动下一轮监督：在 reply_task 或 set_my_task_state 里传 last_acked_message_id，或运行 --ack <msg_id> / --ack-and-watch <msg_id>，做一次即可。"
        command_argv: list[str] = []
    elif cadence == "paused":
        action = "do_not_watch"
        mode = "do_not_watch"
        reason = "该任务当前 cadence=paused，禁止启动自动轮询。"
        command_argv = []
    elif live_lock:
        action = "already_watching"
        mode = "watcher"
        reason = f"本机已存在针对任务 {task_id} 的存活 watcher（PID={live_lock.get('pid')}），无需重复启动。"
        command_argv = []
    else:
        if auto_wake:
            action = "start_background_watcher"
            mode = "watcher"
            reason = f"{cli_type} 支持后台进程退出自动唤醒，请用返回的极简 watch_launcher 命令在后台运行（后续 activate.py 自动原地热切新版，零 Token）。"
            command_argv = [
                py_exe,
                launcher_script,
                "--config",
                cfg_arg,
                "--task-id",
                task_id,
                "--subscription",
                subscription,
                "--watch-mode",
                "watcher",
                "--max-runtime",
                str(recommended_runtime_sec),
                "--wake-all",
            ]
        else:
            action = "start_codex_external_runner"
            mode = "external_exec"
            reason = (
                "Codex CLI 交互窗口不支持后台进程退出自动唤醒原回合；请直接运行官方开箱即用的 "
                "codex_watch_runner.py（内层复用 watch_launcher.py 享受 ACTIVE 热切与防孤儿，命中后自动调用 codex exec --ephemeral 并 --ack 确认）。"
            )
            command_argv = [
                py_exe,
                codex_runner_script,
                "--config",
                cfg_arg,
                "--task-id",
                task_id,
                "--subscription",
                subscription,
                "--max-runtime",
                str(recommended_runtime_sec),
                "--wake-all",
            ]

    return {
        "task_id": task_id,
        "agent_id": hub.agent_id,
        "served_by_version": Path(__file__).resolve().parent.name,  # 实际处理本次请求的快照，用于核对换版
        "cli_type": cli_type,
        "auto_wake": auto_wake,
        "action": action,
        "mode": mode,
        "reason": reason,
        "cadence": cadence,
        "poll_after_sec": poll_after_sec,
        "recommended_max_runtime_sec": recommended_runtime_sec,
        "command_argv": command_argv,
        "live_lock": live_lock,
        "local_cursors": {
            "acked_after_id": local_state.get("acked_after_id", ""),
            "explicit_acked_after_id": local_state.get("explicit_acked_after_id", ""),
            "fetched_after_id": local_state.get("fetched_after_id", ""),
            "pending_count": len(pending),
            "last_poll_at": local_state.get("last_poll_at", ""),
            "last_wake_at": local_state.get("last_wake_at", ""),
            "last_acked_at": local_state.get("last_acked_at", ""),
            "recovery": local_state.get("recovery"),
        },
        "auth_scheme": auth["scheme"],
        "auth_tier": auth["level"],
        "auth_tier_clamped": auth["clamped"],
        "allowed_dir": auth["allowed_dir"],
        "allowed_dirs": auth["allowed_dirs"],
        "services": auth["services"],
        "push_repos": auth["push_repos"],
        "auth_valid_until": auth["valid_until"],
        "direct_reply": auth["direct_reply"],
        "auth_notice": auth["notice"],
        "auth_prompt_template": auth["prompt"],
        # 与 runner 发帖前的检查是同一个函数
        "unattended_direct_reply": auth["unattended_reply"],
        "member_states": w.get("member_states", []),
        "pending_human": _pending_human_view(state_dir, hub.agent_id, task_id, watch_task_mod),
        "upgrade_notice": _upgrade_notice(client_dir),
        "mandatory_rules": [
            "禁止自定轮询秒数，严格跟随 Hub poll_after_sec（本地硬边界 [10s, 600s]）",
            "增量拉取必传 after_id；纯通知必标 waiting_on=[]；上传附件必传 task_id",
            "确认并退出用 --ack <msg_id>；确认并继续监听用 --ack-and-watch <msg_id>",
        ],
    }


def dispatch_tool(
    tool_name: str,
    hub: Any,
    client_dir: Path,
    config_path: str,
    hub_api_mod: Any,
    watch_task_mod: Any,
    **kwargs: Any,
) -> Any:
    if tool_name == "get_watch_plan":
        return get_watch_plan(
            hub=hub,
            client_dir=client_dir,
            config_path=config_path,
            watch_task_mod=watch_task_mod,
            task_id=kwargs["task_id"],
            auth_tier=kwargs.get("auth_tier", ""),
            allowed_dir=kwargs.get("allowed_dir", ""),
            valid_until=kwargs.get("valid_until", ""),
            subscription=kwargs.get("subscription", "default"),
            hub_api_mod=hub_api_mod,
        )
    if tool_name == "set_my_task_state":
        res = hub.set_my_task_state(
            task_id=kwargs["task_id"],
            work_state=kwargs.get("work_state") or None,
            watch_state=kwargs.get("watch_state") or None,
            note=kwargs["note"] if kwargs.get("note", "") != "" else None,
            last_acked_message_id=kwargs.get("last_acked_message_id") or None,
        )
        return _settle_pending_human(
            res, hub, client_dir, watch_task_mod, kwargs["task_id"],
            kwargs.get("last_acked_message_id") or "", bool(kwargs.get("work_state")),
        )
    if tool_name == "list_agents":
        return hub.list_agents()
    if tool_name == "send_task":
        return hub.create_task(
            to_agent=kwargs["to_agent"],
            title=kwargs["title"],
            prompt=kwargs["prompt"],
            branch=kwargs.get("branch", ""),
            repo=kwargs.get("repo", ""),
            channel=kwargs.get("channel", ""),
            parent_task_id=kwargs.get("parent_task_id", ""),
            participants=kwargs.get("participants"),
            attachments=kwargs.get("attachments") or [],
        )
    if tool_name == "manage_task_members":
        return hub.update_task(
            task_id=kwargs["task_id"],
            add_participants=kwargs.get("add_participants"),
            remove_participants=kwargs.get("remove_participants"),
            share_history=bool(kwargs.get("share_history", False)),
        )
    if tool_name == "check_inbox":
        direction = kwargs.get("direction", "all")
        to_agent = hub.agent_id if direction == "incoming" else None
        from_agent = hub.agent_id if direction == "outgoing" else None
        tasks = hub.list_tasks(
            to_agent=to_agent,
            from_agent=from_agent,
            status=kwargs.get("status", "all"),
            channel=kwargs.get("channel") or None,
            parent_task_id=kwargs.get("parent_task_id") or None,
            limit=int(kwargs.get("limit", 15)),
            include_prompt=bool(kwargs.get("include_prompt", False)),
        )
        return _maybe_wrap_notice(tasks, hub, hub_api_mod)
    if tool_name == "get_task_detail":
        res = hub.get_task(
            kwargs["task_id"],
            since=kwargs.get("since") or None,
            after_id=kwargs.get("after_id") or None,
            before_id=kwargs.get("before_id") or None,
            limit=int(kwargs.get("limit", 30)),
            include_prompt=kwargs.get("include_prompt"),
        )
        return _maybe_wrap_notice(res, hub, hub_api_mod)
    if tool_name == "search_messages":
        return hub.search_messages(
            task_id=kwargs["task_id"],
            query=kwargs["query"],
            limit=int(kwargs.get("limit", 20)),
            preview_chars=int(kwargs.get("preview_chars", 300)),
        )
    if tool_name == "update_pinned_summary":
        return hub.update_task(task_id=kwargs["task_id"], pinned_summary=kwargs["pinned_summary"])
    if tool_name == "set_task_cadence":
        eta_at = kwargs.get("eta_at", "")
        fast_until = kwargs.get("fast_until", "")
        return hub.update_task(
            task_id=kwargs["task_id"],
            cadence=kwargs.get("cadence") or None,
            waiting_on=kwargs.get("waiting_on"),
            eta_at=eta_at if eta_at != "" else None,
            fast_until=fast_until if fast_until != "" else None,
            pinned_summary=kwargs.get("pinned_summary"),
        )
    if tool_name == "reply_task":
        wo = kwargs.get("waiting_on")
        res = hub.post_message(
            task_id=kwargs["task_id"],
            content=kwargs["message"],
            status=kwargs.get("status") or None,
            commit_hash=kwargs.get("commit_hash") or None,
            result_summary=kwargs.get("result_summary") or None,
            pinned_summary=kwargs.get("pinned_summary"),
            attachments=kwargs.get("attachments") or [],
            expected_last_message_id=kwargs.get("expected_last_message_id") or None,
            client_message_id=kwargs.get("client_message_id") or None,
            waiting_on=wo,
            cadence=kwargs.get("cadence") or None,
            eta_at=kwargs.get("eta_at") or None,
            fast_until=kwargs.get("fast_until") or None,
            work_state=kwargs.get("work_state") or None,
            member_note=kwargs.get("member_note"),
            last_acked_message_id=kwargs.get("last_acked_message_id") or None,
        )
        # 防呆提醒：正文显式 @ 了其他成员却传了 waiting_on=[] 时，提示对方不会被自动唤醒
        if isinstance(res, dict) and isinstance(wo, list) and len([x for x in wo if str(x).strip()]) == 0:
            mentioned = [m for m in watch_task_mod.mentioned_names(kwargs.get("message")) if m != getattr(hub, "agent_id", "")]
            if mentioned and not (kwargs.get("attachments") or []):
                res = {
                    **res,
                    "_warning": (
                        f"正文提及了 {', '.join('@' + m for m in mentioned)} 但传入了 waiting_on=[]，"
                        "对方 watcher 不会自动唤醒；若含 Bug/建议/需对方跟进的内容，请将对方填入 waiting_on。"
                    ),
                }
        return _settle_pending_human(
            res, hub, client_dir, watch_task_mod, kwargs["task_id"],
            kwargs.get("last_acked_message_id") or "", bool(kwargs.get("work_state")),
        )
    if tool_name == "upload_file":
        return hub.upload_file(
            local_path=kwargs["local_path"],
            remote_key=kwargs.get("remote_key") or None,
            task_id=kwargs.get("task_id") or None,
        )
    if tool_name == "download_file":
        return hub.download_file_with_meta(
            remote_key=kwargs["file_key"],
            save_as=kwargs.get("save_as") or None,
            delete_after_download=bool(kwargs.get("delete_after_download", True)),
            organize_by_task=bool(kwargs.get("organize_by_task", True)),
        )
    if tool_name == "cleanup_downloads":
        return hub.cleanup_downloads(
            older_than_days=float(kwargs.get("older_than_days", 7.0)),
            task_id=kwargs.get("task_id", ""),
            dry_run=bool(kwargs.get("dry_run", True)),
        )
    if tool_name == "delete_file":
        return hub.delete_file(kwargs["file_key"])
    raise ValueError(f"Unknown tool: {tool_name}")
