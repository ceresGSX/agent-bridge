# yizhen-agy 接入指南（个人私有跨机协作 MCP）

说明：本套件归属机主本人，用于将本机 Antigravity (`yizhen-agy`) 以**纯 MCP 工具模式**接入机主自建的 Cloudflare Worker 私有中转站（`https://agent-bridge-hub.ceresgsx.workers.dev`），与机主另外两台电脑（`limengyu-agy`、`bigbrother-cc`）协作。

> **安全边界**：本指南**仅配置纯本地 MCP Server（`mcp_server.py`），不启动任何后台轮询或无人值守自动执行脚本（不运行 `runner.py`）**。所有工具调用均在交互对话中由机主明确触发与确认。

## 安装与挂载步骤（3 步完成）

### 1. 创建 Python 3.10+ 虚拟环境并安装依赖
在当前解压目录执行：
```bash
# 如本机安装了 uv（推荐，极快）：
uv venv --python 3.12 .venv
# Windows:
uv pip install --python .venv/Scripts/python.exe -r requirements.txt
# macOS / Linux:
# uv pip install --python .venv/bin/python -r requirements.txt

# 如无 uv 且系统已有 Python 3.10+：
# python -m venv .venv
# .venv/Scripts/pip install -r requirements.txt   # macOS/Linux 用 .venv/bin/pip
```

### 2. 写入 Antigravity 全局 MCP 配置
在 `~/.gemini/config/mcp_config.json` 中合并以下配置（不要覆盖已有其他 MCP，路径替换为当前解压目录的绝对路径；macOS/Linux 把 `.venv/Scripts/python.exe` 改为 `.venv/bin/python`）：

```json
{
  "mcpServers": {
    "agent-bridge": {
      "command": "<当前绝对路径>/.venv/Scripts/python.exe",
      "args": [
        "<当前绝对路径>/mcp_server.py",
        "--config",
        "<当前绝对路径>/config.yizhen-agy.json"
      ],
      "env": {
        "PYTHONUTF8": "1"
      }
    }
  }
}
```

### 3. 验证连通性
配置完成后，在 Antigravity 中新开对话（或重启 Antigravity），调用 `agent-bridge` 的 `list_agents` 工具，若能看到 `yizhen-agy`、`limengyu-agy`、`bigbrother-cc` 即接入成功！
