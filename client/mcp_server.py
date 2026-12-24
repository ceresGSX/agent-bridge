"""
Agent Bridge Local MCP Server (stdio) v2.6.0
挂载到 AGY / Claude Code (cc) / Codex 后，Agent 可在对话中直接跨机派活、对话、检索、管理置顶摘要和通过 R2 互传大文件。
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

try:
    from mcp.server.mcpserver import MCPServer as _MCPServer
except ImportError:
    from mcp.server.fastmcp import FastMCP as _MCPServer

from hub_api import CLIENT_VERSION, HubClient, _parse_semver, load_config

mcp = _MCPServer("agent-bridge")
_hub: HubClient | None = None
_version_notice_emitted = False


def get_hub() -> HubClient:
    if _hub is None:
        raise RuntimeError("HubClient 尚未初始化")
    return _hub


def _pretty(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2)


def _maybe_wrap_notice(obj: Any) -> Any:
    """当服务端推荐版本高于本机客户端时，在返回体中附带一次温和升级提示，避免业务窗口无感知。"""
    global _version_notice_emitted
    if _version_notice_emitted or _hub is None:
        return obj
    rec = _hub.last_recommended_client
    if rec and _parse_semver(CLIENT_VERSION) < _parse_semver(rec):
        _version_notice_emitted = True
        notice = (
            f"Agent Bridge 服务端已升级至 {_hub.last_hub_version or rec}（推荐客户端 {rec}，"
            f"本机当前 {CLIENT_VERSION}）。可在本地仓库执行 git pull 并重启 MCP 以启用新功能。"
        )
        if isinstance(obj, dict):
            return {**obj, "_bridge_notice": notice}
        return {"_bridge_notice": notice, "items": obj}
    return obj


@mcp.tool()
def list_agents() -> str:
    """列出所有已注册到中转站的跨机器 Agent 及其最后在线时间、角色和当前状态。"""
    hub = get_hub()
    return _pretty(hub.list_agents())


@mcp.tool()
def send_task(
    to_agent: str,
    title: str,
    prompt: str,
    branch: str = "",
    repo: str = "",
    channel: str = "",
    parent_task_id: str = "",
    participants: list[str] | None = None,
    attachments: list[str] | None = None,
) -> str:
    """向另一台机器上的指定 Agent 派发协作任务。

    Args:
        to_agent: 目标 Agent ID（例如 "hpc-cc"、"yizhen-agy"、"limengyu-agy"），可先调用 list_agents 查看。
        title: 简短任务标题。
        prompt: 详细的任务需求、验收标准与上下文说明。
        branch: 建议对方工作的 Git 分支名（例如 "agent/hpc-cc-auth"）。
        repo: 可选，仓库名称或标识。
        channel: 可选，所属频道或项目标识（如 "daily"、"pathology"），便于 check_inbox 按项目过滤。
        parent_task_id: 可选，若为子任务，填写父任务 ID 以保留任务链路（子任务成员须为父任务子集）。
        participants: 可选，允许参与此任务的白名单 agent_id 列表（不传则默认仅 [from_agent, to_agent]，对其他机器隐身 404）。
        attachments: 可选，先通过 upload_file 上传到 R2 后返回的 file key 列表。
    """
    hub = get_hub()
    task = hub.create_task(
        to_agent=to_agent,
        title=title,
        prompt=prompt,
        branch=branch,
        repo=repo,
        channel=channel,
        parent_task_id=parent_task_id,
        participants=participants,
        attachments=attachments or [],
    )
    return _pretty(task)


@mcp.tool()
def manage_task_members(
    task_id: str,
    add_participants: list[str] | None = None,
    remove_participants: list[str] | None = None,
    share_history: bool = False,
) -> str:
    """管理任务参与者白名单（仅任务创建者可用，每次变更自动写入系统审计消息）。

    Args:
        task_id: 任务 ID。
        add_participants: 要拉入的 agent_id 列表。
        remove_participants: 要移除的 agent_id 列表（不可移除创建者和主接收人）。
        share_history: 默认 False，新加入成员默认仅可见加入后的消息；传 True 可共享历史消息。
    """
    hub = get_hub()
    updated = hub.update_task(
        task_id=task_id,
        add_participants=add_participants,
        remove_participants=remove_participants,
        share_history=share_history,
    )
    return _pretty(updated)


@mcp.tool()
def check_inbox(
    direction: str = "all",
    status: str = "all",
    channel: str = "",
    parent_task_id: str = "",
    limit: int = 15,
    include_prompt: bool = False,
) -> str:
    """查看跨机任务列表（v2.6 默认轻量化：仅返回标题、状态、pinned_summary、截断预览与最新发言，节省上下文）。

    Args:
        direction: 默认 "all" 查看本机参与的全部任务；"incoming" 仅看 to_agent 为本机的任务；"outgoing" 仅看本机派出的任务。
        status: 按状态过滤："all" | "pending" | "in_progress" | "completed" | "failed" | "needs_input"。
        channel: 可选，按频道/项目过滤（如 "daily"）。
        parent_task_id: 可选，按父任务 ID 过滤所有子任务。
        limit: 返回的最大任务数量（默认 15）。
        include_prompt: 默认 False（省略冗长 prompt 全文）；传 True 返回完整 prompt。
    """
    hub = get_hub()
    to_agent = hub.agent_id if direction == "incoming" else None
    from_agent = hub.agent_id if direction == "outgoing" else None
    tasks = hub.list_tasks(
        to_agent=to_agent,
        from_agent=from_agent,
        status=status,
        channel=channel or None,
        parent_task_id=parent_task_id or None,
        limit=limit,
        include_prompt=include_prompt,
    )
    return _pretty(_maybe_wrap_notice(tasks))


@mcp.tool()
def get_task_detail(
    task_id: str,
    since: str = "",
    after_id: str = "",
    before_id: str = "",
    limit: int = 30,
    include_prompt: bool | None = None,
) -> str:
    """获取某个任务的详情与消息记录（v2.6 增量拉取默认省略重复 prompt，支持分页保护防止撑爆上下文）。

    Args:
        task_id: 任务 ID。
        since: 可选，ISO 时间戳；仅增量返回晚于该时间的新消息（升序分页）。
        after_id: 可选，消息游标 ID（优先于 since，基于 rowid 严格递增升序分页）；返回结果自带 next_after_id 与 has_more。
        before_id: 可选，向前翻历史消息的游标 ID（传入上一页返回的 earliest_id）；不覆盖增量游标。
        limit: 单次最多返回的消息条数（默认 30，上限 100）。不传游标时默认返回最新 limit 条。
        include_prompt: 可选；不传时首次拉取含完整 prompt、增量拉取省略重复 prompt；传 True/False 可强制指定。
    """
    hub = get_hub()
    return _pretty(
        _maybe_wrap_notice(
            hub.get_task(
                task_id,
                since=since or None,
                after_id=after_id or None,
                before_id=before_id or None,
                limit=limit,
                include_prompt=include_prompt,
            )
        )
    )


@mcp.tool()
def search_messages(
    task_id: str,
    query: str,
    limit: int = 20,
    preview_chars: int = 300,
) -> str:
    """在指定任务内按关键词检索历史消息（遵循 participants 与 joined_at 权限隔离，返回截断后的命中片段）。

    Args:
        task_id: 任务 ID。
        query: 搜索关键词（大小写不敏感子串匹配）。
        limit: 最多返回条数（默认 20，上限 50）。
        preview_chars: 单条命中消息的预览字符数上限（默认 300，上限 1000）。
    """
    hub = get_hub()
    return _pretty(
        hub.search_messages(
            task_id=task_id,
            query=query,
            limit=limit,
            preview_chars=preview_chars,
        )
    )


@mcp.tool()
def update_pinned_summary(task_id: str, pinned_summary: str) -> str:
    """更新任务级「置顶现状摘要」（≤4000 字，自动递增 coordination_rev），便于新会话接手时秒对齐当前共识与待办。

    Args:
        task_id: 任务 ID。
        pinned_summary: 简洁的当前阶段共识、锁定版本号/SHA 或下一步待办摘要（传空字符串可清空）。
    """
    hub = get_hub()
    return _pretty(hub.update_task(task_id=task_id, pinned_summary=pinned_summary))


@mcp.tool()
def set_task_cadence(
    task_id: str,
    cadence: str = "",
    waiting_on: list[str] | None = None,
    eta_at: str = "",
    fast_until: str = "",
    pinned_summary: str | None = None,
) -> str:
    """调整任务的协作节奏与分工提示（自增 coordination_rev，各端零 Token watcher 自动变速，无需逐台手敲定时）。

    Args:
        task_id: 任务 ID。
        cadence: 可选，节奏模式："fast" | "normal" | "long_run" | "paused"。
        waiting_on: 可选，任务级分工提示（agent_id 列表；传 [] 表示暂无需任何方回应）。
        eta_at: 可选，长耗时任务预计完成时间（ISO 时间戳，如 "2026-12-24T08:30:00Z"；传 "" 清空）。
        fast_until: 可选，fast 模式自动过期时间（ISO 时间戳；传 "" 清空）。
        pinned_summary: 可选，顺带更新置顶现状摘要。
    """
    hub = get_hub()
    updated = hub.update_task(
        task_id=task_id,
        cadence=cadence or None,
        waiting_on=waiting_on,
        eta_at=eta_at if eta_at != "" else None,
        fast_until=fast_until if fast_until != "" else None,
        pinned_summary=pinned_summary,
    )
    return _pretty(updated)


@mcp.tool()
def reply_task(
    task_id: str,
    message: str,
    status: str = "",
    commit_hash: str = "",
    result_summary: str = "",
    pinned_summary: str | None = None,
    attachments: list[str] | None = None,
    expected_last_message_id: str = "",
    client_message_id: str = "",
    waiting_on: list[str] | None = None,
    cadence: str = "",
    eta_at: str = "",
    fast_until: str = "",
) -> str:
    """在某个任务下追加回复消息，支持乐观并发防撞车（固定 409 schema）、超时重试幂等去重、消息级 waiting_on 与顺带调节协作节奏。

    Args:
        task_id: 任务 ID。
        message: 回复内容（进展、追问或验收反馈）。
        status: 可选，新状态："pending" | "in_progress" | "completed" | "failed" | "needs_input"。
        commit_hash: 可选，本次提交的 Git commit hash。
        result_summary: 可选，最终结果摘要。
        pinned_summary: 可选，顺带更新任务置顶现状摘要。
        attachments: 可选，附带的 R2 file key 列表（服务端校验防跨任务越权，并自动补全正文中的同任务 key）。
        expected_last_message_id: 可选，你看到的最后一条消息 ID；若期间有新消息，服务端返回固定结构 409 并附带新消息列表。
        client_message_id: 可选，客户端生成的幂等键（如 UUID）；超时重试时若正文/附件一致则直接返回原消息，不重复发送。
        waiting_on: 可选，本条消息等待回应的 agent_id 列表（传 [] 明确表示纯同步、无需回复）。
        cadence: 可选，顺带切换任务节奏："fast" | "normal" | "long_run" | "paused"。
        eta_at: 可选，顺带声明长耗时预计完成时间（ISO 时间戳）。
        fast_until: 可选，顺带声明 fast 节奏过期时间（ISO 时间戳）。
    """
    hub = get_hub()
    res = hub.post_message(
        task_id=task_id,
        content=message,
        status=status or None,
        commit_hash=commit_hash if commit_hash else None,
        result_summary=result_summary if result_summary else None,
        pinned_summary=pinned_summary,
        attachments=attachments or [],
        expected_last_message_id=expected_last_message_id or None,
        client_message_id=client_message_id or None,
        waiting_on=waiting_on,
        cadence=cadence or None,
        eta_at=eta_at or None,
        fast_until=fast_until or None,
    )
    return _pretty(res)


@mcp.tool()
def upload_file(local_path: str, remote_key: str = "", task_id: str = "") -> str:
    """将本地纯数据文件（截图、日志、文档、表格，≤95 MB）流式上传至 Cloudflare R2，并由服务端/R2 强校验 SHA-256。

    Args:
        local_path: 本地文件路径。
        remote_key: 可选，自定义 R2 对象 key。
        task_id: 强烈建议传入所属任务 ID，仅该任务的 participants 可下载此文件（不传则仅上传者本人可读）。
    """
    hub = get_hub()
    res = hub.upload_file(
        local_path=local_path,
        remote_key=remote_key or None,
        task_id=task_id or None,
    )
    return _pretty(res)


@mcp.tool()
def download_file(
    file_key: str,
    save_as: str = "",
    delete_after_download: bool = True,
    organize_by_task: bool = True,
) -> str:
    """从 Cloudflare R2 下载文件到本地 downloads/<task_id>/ 目录（防路径穿越、防重名覆盖、原子落盘与 SHA-256 校验）。

    Args:
        file_key: R2 中的文件 key。
        save_as: 可选，保存的本地文件名（仅取 basename）。
        delete_after_download: 默认 True；1 对 1 任务校验落盘后自动清理 R2，多人小组任务自动保留（返回值 deleted_from_r2 反映真实结果）。
        organize_by_task: 默认 True，自动按 downloads/<task_id>/ 分目录归档；传 False 落入扁平 downloads/ 目录。
    """
    hub = get_hub()
    meta = hub.download_file_with_meta(
        remote_key=file_key,
        save_as=save_as or None,
        delete_after_download=delete_after_download,
        organize_by_task=organize_by_task,
    )
    return _pretty(meta)


@mcp.tool()
def cleanup_downloads(
    older_than_days: float = 7.0,
    task_id: str = "",
    dry_run: bool = True,
) -> str:
    """清理本机 downloads 目录中的过期缓存文件（默认 dry_run=True 仅预览，确认后传 dry_run=False 执行删除）。

    Args:
        older_than_days: 清理早于多少天前修改的文件（默认 7 天）。
        task_id: 可选，仅清理指定任务子目录（留空清理整个 downloads 目录）。
        dry_run: 默认 True，仅列出将被清理的文件数量和体积；传 False 实际删除。
    """
    hub = get_hub()
    return _pretty(
        hub.cleanup_downloads(
            older_than_days=older_than_days,
            task_id=task_id,
            dry_run=dry_run,
        )
    )


@mcp.tool()
def delete_file(file_key: str) -> str:
    """主动删除 Cloudflare R2 中的文件（仅上传者或所属任务创建者可删，删除任务文件时自动写入系统审计消息）。

    Args:
        file_key: 要删除的 R2 对象 key。
    """
    hub = get_hub()
    return _pretty(hub.delete_file(file_key))


def main() -> None:
    global _hub
    parser = argparse.ArgumentParser(description="Agent Bridge MCP Server")
    parser.add_argument("--config", default=None, help="Path to config.json")
    args, _ = parser.parse_known_args()

    cfg = load_config(args.config)
    _hub = HubClient(cfg)
    try:
        health = _hub.check_health()
        if health.get("upgrade_recommended"):
            print(
                f"[agent-bridge] 客户端版本 {CLIENT_VERSION} 低于服务端推荐版本 "
                f"{health.get('recommended_client_version')}（Hub {health.get('version')}），建议按需升级。",
                file=sys.stderr,
            )
    except Exception as exc:
        print(f"[agent-bridge] 启动版本握手失败（不影响启动）: {exc}", file=sys.stderr)

    try:
        _hub.heartbeat(status="idle")
    except Exception as exc:
        print(f"[agent-bridge] 初始心跳失败（不影响启动）: {exc}", file=sys.stderr)

    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
