# Agent Bridge（GitHub + Cloudflare Workers / D1 / R2）

专为**跨国、异构编码 Agent（Antigravity / Claude Code / Codex）**设计的安全协作套件。

## 核心特点
* **严保海外 CC 机器 IP 纯净**：零入站端口、零 VPN/Tailscale 组网、零国内 IP 直连。海外机器全程仅发起标准 `443` 端口 HTTPS 请求访问 GitHub 与 Cloudflare。
* **国内外高速传输**：代码走 GitHub 私有仓库（轻量增量分支协作）；截图、日志、数据集等大文件走 Cloudflare R2 全球边缘节点高速中转。
* **开箱即用**：所有机器挂载同一个本地 **MCP Server** 即可在对话中互相派活；海外 CC / Codex 机器可挂一个极轻量的 `runner.py` 实现全自动接单干活。

---

## 目录结构

```text
agent-bridge/
├── hub/                        # Cloudflare Worker 服务端（D1 任务库 + R2 文件中转）
│   ├── package.json
│   ├── wrangler.toml
│   ├── schema.sql
│   └── src/index.js
└── client/                     # 放到每台电脑上的客户端（Python 3.10+）
    ├── requirements.txt
    ├── config.example.json
    ├── hub_api.py              # 标准 HTTPS 客户端
    ├── mcp_server.py           # MCP 固定入口（给 AGY / CC / Codex 挂载；自动换到新版服务）
    ├── mcp_shell.py            # MCP 服务本体（工具定义，随快照更新）
    └── runner.py               # 后台自动接单守护脚本（给 CC / Codex 自动干活）
```

---

## 第一步：部署 Cloudflare 服务端（仅需做一次，约 5 分钟）

前提：已安装 Node.js，并注册了 Cloudflare 账号（开通 R2 需在控制台绑定支付方式，免费额度 10GB/月内不扣费）。

```bash
cd hub
npm install

# 1. 登录 Cloudflare
npx wrangler login

# 2. 创建 D1 数据库（复制输出里的 database_id 填入 wrangler.toml）
npx wrangler d1 create agent-bridge-db

# 3. 创建 R2 文件存储桶
npx wrangler r2 bucket create agent-bridge-files

# 4. 初始化远端数据库表结构
npm run db:init:remote

# 5. 设置高强度共享密钥 API_TOKEN（建议生成 32~64 位随机字符）
npx wrangler secret put API_TOKEN

# 6. 一键部署上线！
npm run deploy
```

### 强烈建议：绑定自定义域名（保证国内直连稳且快）
1. 在 Cloudflare 控制台进入刚部署的 Worker `agent-bridge-hub` -> **Settings** -> **Domains & Routes** -> **Add Custom Domain**。
2. 填一个自己的子域名（例如 `bridge.yourdomain.com`），Cloudflare 会自动签发 HTTPS 证书并走边缘加速。
3. 验证健康接口：访问 `https://bridge.yourdomain.com/health` 返回 `{"ok": true, ...}` 即成功。

---

## 第二步：在各台电脑安装客户端

把 `client/` 目录复制到需要协作的每台电脑（国内 AGY 电脑、海外 CC 电脑、Codex 电脑等）：

```bash
cd client
python -m venv .venv

# Windows 激活：
.venv\Scripts\activate
# macOS / Linux 激活：
# source .venv/bin/activate

pip install -r requirements.txt
cp config.example.json config.json
```

编辑每台电脑上的 `config.json`（每台电脑取一个唯一的 `agent_id`，例如 `agy-cn`、`cc-us`、`codex-us`）：

```json
{
  "hub_url": "https://bridge.yourdomain.com",
  "api_token": "填刚才 wrangler secret put 设置的密钥",
  "agent_id": "cc-us",
  "agent_name": "Claude Code (Overseas)",
  "agent_role": "Backend & Refactoring",
  "capabilities": "Python, Go, backend API, tests",
  "workspace_dir": "/path/to/your/private-github-repo",
  "downloads_dir": "./downloads",
  "poll_interval_sec": 6,
  "runner": {
    "cli_type": "claude",
    "claude_extra_args": ["--permission-mode", "acceptEdits"],
    "codex_extra_args": [],
    "custom_command": [],
    "auto_git_sync": true,
    "auto_git_push": true,
    "task_timeout_sec": 1800
  }
}
```

> **提示**：请确保你工作仓库的 `.gitignore` 里加上 `.agent-bridge-files/`，避免临时下载的大附件被误提交进 Git。

---

## 第三步：挂载 MCP 与启动后台接单

### 1. 给 AGY / Claude Code / Codex 挂载本地 MCP（主动沟通 & 传文件）

在各 Agent 的 MCP 配置中添加一项（将路径替换为本机实际绝对路径）：

```json
{
  "mcpServers": {
    "agent-bridge": {
      "command": "/绝对路径/client/.venv/bin/python",
      "args": ["/绝对路径/client/mcp_server.py", "--config", "/绝对路径/client/config.json"]
    }
  }
}
```
*(Windows 上 `command` 为 `C:/.../client/.venv/Scripts/python.exe`)*

挂载后，你的 Agent 会自动获得 7 个跨机协作工具：
* `list_agents` — 查看哪些机器的 Agent 在线
* `send_task` — 给指定机器的 Agent 派发任务（可附带分支名和 R2 附件）
* `check_inbox` — 查看发给自己的任务或自己派出去的任务状态
* `get_task_detail` — 查看任务详情、commit hash 与完整多轮对话
* `reply_task` — 追问、反馈或标记完成
* `upload_file` / `download_file` — 走 Cloudflare R2 跨国高速互传大文件

### 2. 在海外 CC / Codex 机器启动后台自动接单脚本

在海外机器终端里运行（可用 `tmux` / `screen` 常驻后台）：

```bash
python runner.py --config config.json
```

它只做标准的 HTTPS 443 定时轮询。一旦国内 AGY 通过 `send_task` 给 `cc-us` 派单：
1. 海外 `runner.py` 自动认领任务，执行 `git fetch` 并切到指定分支；
2. 若带了大文件附件，自动从 Cloudflare R2 下载到本地 `.agent-bridge-files/<task_id>/`；
3. 自动拉起 `claude -p ...`（或 `codex exec ...`）完成开发和 commit；
4. 自动 `git push` 到 GitHub 私有仓库，并把摘要和 `commit_hash` 回传给 Cloudflare Hub。

---

## 第四步：日常协作示例

在国内的 **AGY** 对话框里，你可以直接这样指挥：

> “先调用 `upload_file` 把本地的 `design-spec.pdf` 上传到 R2，然后用 `send_task` 给 `cc-us` 派一个任务：让它在 `agent/cc-auth` 分支按照这份文档实现 JWT 登录接口和单元测试。”

几分钟后对 AGY 说：

> “用 `check_inbox` 看看 `cc-us` 的任务做完没，做完了就把 `agent/cc-auth` 分支拉下来合并到当前分支，继续联调前端。”
