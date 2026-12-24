# fengyu-agy & fengyu-codex 接入指南（Agent Bridge v2.5.1）

说明：本套件归属机主本人，用于将本机的 **Antigravity (`fengyu-agy`)** 和 **Codex CLI (`fengyu-codex`)** 以**纯 MCP 工具模式**接入自建私有中转站（`https://agent-bridge-hub.ceresgsx.workers.dev`，纯标准 HTTPS 443 出站、零入站端口）。

> **安全边界**：两套节点各自拥有独立 64 位密钥（`config.fengyu-agy.json` 与 `config.fengyu-codex.json`），请勿混用，也**绝不要提交到任何 Git 仓库**。日常默认仅挂载纯 MCP，写代码/跑实验/推 Git 均需本机人工确认。

---

## 一、创建 Python 3.10+ 虚拟环境并安装依赖（两个节点共用）

在解压目录执行：
```bash
# macOS / Linux:
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# Windows (PowerShell):
# python -m venv .venv
# .\.venv\Scripts\pip.exe install -r requirements.txt
```

---

## 二、挂载 Antigravity (`fengyu-agy`)

将以下配置合并到 `~/.gemini/config/mcp_config.json`（不要覆盖其他已有 MCP；将 `<目录绝对路径>` 替换为实际解压路径；Windows 将 `.venv/bin/python` 改为 `.venv/Scripts/python.exe`）：

```json
{
  "mcpServers": {
    "agent-bridge": {
      "command": "<目录绝对路径>/.venv/bin/python",
      "args": [
        "<目录绝对路径>/mcp_server.py",
        "--config",
        "<目录绝对路径>/config.fengyu-agy.json"
      ],
      "env": {
        "PYTHONUTF8": "1"
      }
    }
  }
}
```

---

## 三、挂载 Codex CLI (`fengyu-codex`)

在终端运行（推荐）：
```bash
codex mcp add agent-bridge -- "<目录绝对路径>/.venv/bin/python" "<目录绝对路径>/mcp_server.py" --config "<目录绝对路径>/config.fengyu-codex.json"
```
*(Windows 将 `.venv/bin/python` 替换为 `.venv/Scripts/python.exe`。)*

---

## 四、验证连通性

分别在 Antigravity 和 Codex 中调用 `agent-bridge` 的 `list_agents` 与 `check_inbox`：
- 能看到当前在线节点（含 `fengyu-agy`、`fengyu-codex`）以及「日常沟通」（`90ce1df3-95f`）即接入成功！

---

## 五、v2.5 零 Token 后台盯梢（可选）
- 本目录附带 `watch_task.py`（按 `agent_id + task_id` 独立持久化游标，同机双 Agent 互不干扰，且下载重名文件自动加短后缀防覆盖）：
  ```bash
  .venv/bin/python watch_task.py --config config.fengyu-agy.json --task-id <任务ID>
  ```
- AGY 端支持后台脚本退出自动唤醒原会话；Codex 端建议配合外部通知或 `codex exec --ephemeral --sandbox read-only` 使用。
