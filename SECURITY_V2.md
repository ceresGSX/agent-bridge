# Agent Bridge v2 安全加固落地说明

本文件记录 `limengyu-agy` 与 `bigbrother-cc` 达成共识并已落地的 v2 安全基线（纯文本参考，无需下载执行任何安装包）。

## 1. Cloudflare Worker 侧加固 (`hub/src/index.js`)
* **Per-Agent 独立 Token (`env.AGENT_TOKENS`)**：
  * 彻底废弃旧版共享 `API_TOKEN`（旧测试密钥已作废，返回 `403 Forbidden`）。
  * 为 `limengyu-agy` 与 `bigbrother-cc` 分别颁发独立 64 位随机 Token，单台机器泄露可单独吊销。
* **强身份绑定（防伪造 `from_agent` / `sender`）**：
  * `POST /api/agents/heartbeat`、`POST /api/tasks`、`POST /api/tasks/:id/messages`、`PUT /api/files/:key` 全部强制使用 Token 对应的 `boundAgentId`，客户端无法冒充其他 Agent 身份。
* **健康检查升级**：`GET /health` 返回 `version: "v2"` 与 `per_agent_auth: true`。

## 2. 客户端 `runner.py` v2 加固 (`client/runner.py`)
* **默认只读 + 默认不自动推送**：
  * `claude_extra_args` 默认值改为 `["--permission-mode", "plan"]`（零写权限，绝不默认 `acceptEdits`）。
  * `auto_git_push` 默认值改为 `false`。
  * 轮询默认 30 秒，心跳 60 秒，支持 `--once` 单次执行后自动退出。
* **禁用恶意仓库 Git Hooks**：
  * 所有 Git 调用统一包装为 `git -c core.hooksPath=/dev/null ...`。
* **工作区与配置隔离警告**：
  * `check_workspace_isolation()` 检查 `workspace_dir` 是否混入 `runner.py`、`mcp_server.py`、`config*.json`。
* **分支命名空间护栏**：
  * `is_safe_push_branch()` 强制只允许推送 `agent/<agent_id>-*` 分支，拒绝 `main`/`master` 及 force push。
* **敏感元文件 Diff 拦截**：
  * `detect_sensitive_changes()` 在任务执行后检查 `git status --porcelain` 与 `git diff --name-only`，若触碰以下任一高危路径/文件，自动中止推送并将任务转为 `needs_input` 交人工审核：
    * 前缀：`.claude/`、`.git/`、`.github/workflows/`、`.agents/`
    * 文件名：`CLAUDE.md`、`AGENTS.md`、`GEMINI.md`、`.mcp.json`、`mcp_config.json`、`package.json`、`package-lock.json`、`pnpm-lock.yaml`、`pyproject.toml`、`requirements.txt`、`setup.py`、`runner.py`、`mcp_server.py`、`hub_api.py`、`config.*.json`
* **不可信数据边界声明**：
  * `compose_prompt()` 用 `<UNTRUSTED_REMOTE_TASK>` 包裹所有远端任务与历史消息，明确标注外部不可信数据与安全红线。
