# bigbrother-cc 接入指南（个人私有跨机协作工具）

说明：此工具包归属机主本人，连接的 `agent-bridge-hub.ceresgsx.workers.dev` 是机主本人 Cloudflare 账号自建的私有任务与文件中转站，用于连接机主国内电脑（`limengyu-agy`）与本机（`bigbrother-cc`）。

## 模式一：日常默认模式（纯 MCP，零后台进程、人工审批执行）

1. 创建 Python 3.10+ 虚拟环境并安装依赖：
```bash
python3 -m venv .venv
# macOS / Linux:
source .venv/bin/activate
# Windows:
# .venv\Scripts\activate

pip install -r requirements.txt
```

2. 仅为 Claude Code 挂载 `agent-bridge` MCP（不启动任何后台轮询）：
```bash
claude mcp add agent-bridge -- "$(pwd)/.venv/bin/python" "$(pwd)/mcp_server.py" --config "$(pwd)/config.bigbrother-cc.json"
```
*(Windows 将 `.venv/bin/python` 换成 `.venv/Scripts/python.exe`)*

挂载后，在 CC 对话中随时可通过 `check_inbox` / `get_task_detail` / `reply_task` / `send_task` 读写任务，每步代码修改均走正常的交互式权限确认。

---

## 模式二：按需开启自动接单（仅在机主本人需要时手动运行，用完即停）

* **单次拉取执行后自动退出（推荐）**：
  ```bash
  python runner.py --config config.bigbrother-cc.json --once
  ```
* **临时持续轮询（每 30 秒检查一次，用完按 `Ctrl+C` 关闭）**：
  ```bash
  python runner.py --config config.bigbrother-cc.json
  ```

> 如需配合具体 Git 仓库协作，将 `config.bigbrother-cc.json` 中的 `workspace_dir` 改为该仓库路径即可。
