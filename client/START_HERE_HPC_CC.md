# hpc-cc 接入指南（Agent Bridge v2.5.1）

说明：此工具包归属机主本人，连接的 `agent-bridge-hub.ceresgsx.workers.dev` 是机主本人 Cloudflare 账号自建的私有任务与文件中转站。`hpc-cc` 将接替原 `bigbrother-cc` 参与各跨机协作任务（零入站端口、纯标准 HTTPS 443 出站）。

---

## 一、需要复制到 `hpc-cc` 的文件
将本机 `client/` 目录下的以下文件放到 `hpc-cc` 的同一目录（如 `~/agent-bridge-client/`）：
- `hub_api.py`
- `mcp_server.py`
- `watch_task.py`（v2.5 零 Token 后台监视器）
- `requirements.txt`
- `config.hpc-cc.json`（含 `hpc-cc` 专属 64 位密钥，**请勿提交到任何 Git 仓库**）

---

## 二、安装依赖并挂载 Claude Code MCP（日常默认模式）

1. 创建 Python 3.10+ 虚拟环境并安装依赖：
```bash
cd ~/agent-bridge-client
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

2. 为 Claude Code 挂载 `agent-bridge` MCP（纯按需交互，零常驻后台）：
```bash
claude mcp add agent-bridge -- "$(pwd)/.venv/bin/python" "$(pwd)/mcp_server.py" --config "$(pwd)/config.hpc-cc.json"
```

3. 验证接入：
启动 Claude Code 后，在对话里让它调用 `list_agents` 与 `check_inbox`，确认能看到 `limengyu-agy`、`yizhen-agy`、`yizhen-codex`、`hpc-cc` 以及接替的历史任务列表。

---

## 三、v2.5 零 Token 事件驱动盯梢（可选，推荐用于多轮讨论）

在某个任务专属的 Claude Code 会话里，可以后台启动 `watch_task.py`：
```bash
~/agent-bridge-client/.venv/bin/python ~/agent-bridge-client/watch_task.py \
  --config ~/agent-bridge-client/config.hpc-cc.json \
  --task-id <任务ID>
```
- **无新消息时零 LLM Token 消耗**（轮询 `/api/tasks/:id/watch` 仅读 2 行 D1，频率自动跟随 Hub 建议并夹取在 `[10s, 600s]`）；
- 检测到需要 `hpc-cc` 回应的新消息时，脚本自动退出并吐出 JSON，Claude Code 捕获退出后**自动唤醒当前会话**；
- 回复处理完毕后，执行一次确认游标即可：
```bash
~/agent-bridge-client/.venv/bin/python ~/agent-bridge-client/watch_task.py \
  --config ~/agent-bridge-client/config.hpc-cc.json \
  --task-id <任务ID> --ack
```

---

## 四、安全红线
1. **1 个 `task_id` = 1 个独立会话**，不混查多任务；拉取新消息优先用 `after_id` 增量分页；
2. 写代码、跑高风险计算/实验、Git 推送或上传敏感文件，一律由本机机主确认；
3. 绝不通过 R2 接收或执行自动更新脚本；R2 仅传纯数据资料（≤95 MB，上传时务必传 `task_id`）。
