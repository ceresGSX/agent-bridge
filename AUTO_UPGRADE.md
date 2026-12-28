# 签名自动升级（v2.10.0）

默认关闭。开启后，持有签名私钥的人发布的代码会以本机用户权限运行，请先确认信任发布方。

## 从机：首次安装

1. 备份后更新 `client/` 全部程序文件，在 `.venv` 里执行 `pip install -r client/requirements.txt`（新增 `cryptography`）。
2. 运行 `python client/activate.py`。
3. **v2.10.0 改了外壳：从旧版升上来时，MCP 要在会话下次重启后才换成新外壳，不必专门重启；监督任务下次重新启动时自然换新，不用逐个窗口操作。** 之后的常规更新不再需要这一步。
4. 运行 `python client/entry_check.py --client-dir <实际使用的 client 目录>`（只读），确认没有 `legacy_entry`，也没有“不在这个目录下运行”的提示。如果 launchd 等常驻服务还指向旧脚本，它不会自动升级，须由机主同意后改用 `get_watch_plan` 给出的命令。
5. 需要自动升级时，由机主修改 `config.json`：

```json
"auto_upgrade": {
  "mode": "download_only",
  "public_keys": ["发布方线下交给你的 64 位十六进制公钥"],
  "check_interval_hours": 6,
  "min_age_hours": 24
}
```

| mode | 行为 |
|---|---|
| `off` | 默认，不联网检查 |
| `download_only` | 下载、验签、暂存并提醒，机主执行 `--activate-staged` 后才切换 |
| `auto_activate` | 发布满 `min_age_hours` 且没有正在处理的消息时自动切换。试点机可设为 0 |

配置写错（大小写不符、公钥格式不对等）一律按关闭处理。检查由运行中的 `watch_launcher.py` 触发，没有监督任务时不会检查。

```
python client/auto_updater.py --config client/config.json --status            # 状态
python client/auto_updater.py --config client/config.json --check             # 立即检查
python client/auto_updater.py --config client/config.json --activate-staged   # 确认激活
python client/auto_updater.py --disable                                       # 一键停用（--enable 恢复）
python client/auto_updater.py --resume                                        # 停更后，人工处理完再恢复
```

审计日志在 `client/.auto_upgrade/audit.log`，不含 token 和密钥。

## 发布方

```
python client/release.py keygen --out ~/agent-bridge-release-key.pem     # 只做一次；私钥离线备份
python client/release.py sign --key ~/agent-bridge-release-key.pem --commit <40 位代码 commit> --version v2.9.1 --seq 2
python client/release.py verify --public-key <公钥>
```

每次发版都要递增 patch 版本号（如 v2.9.1 → v2.9.2）和 `--seq`。只增加 `--seq` 也能升级，但 Hub 的新版提示不会生效，从机要等到下一次定时检查。

先推送代码 commit，再把 `RELEASE_MANIFEST.json` 作为后续 commit 推送。口令只能在交互式终端输入。
发布后把 `hub/src/config.js` 的 `RECOMMENDED_CLIENT_VERSION` 改成新版本并重新部署 Hub，否则从机收不到“有新版”的提示，要等到下一次定时检查。
换钥时先让各机主把新公钥加进 `public_keys`，再改用新钥签名，最后移除旧公钥。

### 哪些能自动更新

| 类别 | 文件 | 更新方式 |
|---|---|---|
| 固定外壳 | `watch_launcher.py`、`mcp_server.py` | 基本不再改动 |
| 安全检查 | `auto_updater.py`（验签、健康检查、回滚）、`activate.py` | 只能手动升级，坏版本改不到检查自己的程序 |
| 快照 | `mcp_shell.py`（工具定义）、`mcp_core.py`、`watch_task.py`、`hub_api.py`、`codex_watch_runner.py` 等，以及以后新增的 `.py` | 自动更新，不用重启会话 |

- 固定外壳、安全检查文件或 `requirements.txt` 有改动时，`release.py sign` 会直接拒绝；确有必要才加 `--allow-shell-change`，此时清单标为不可热切，每位机主都要手动升级一次。外壳接口不兼容时，请把 `SHELL_LEVEL` 加 1。
- 部分客户端不会重新读取工具列表：已有工具只能新增可选参数，不能改名、删除参数或新增必填参数；`release.py sign` 会与上一版比较，不兼容就拒绝发布。
- `get_watch_plan` 返回的 `served_by_version` 是实际处理请求的快照，可用来核对换版是否生效。
- `watch_launcher.py` 传给 `watch_task.py` 的参数、`mcp_server.py` 传给 `mcp_shell.py` 的 `--config` / `--client-dir` / `--code-dir`，以及退出码 75 的含义，是新旧版本之间的固定约定，不能改。

## 哪些事会提醒机主

只有需要机主动手的事才提醒：自动升级停用、需要手动升级、已下载等确认、清单过期或验签失败。同一件事 launcher 每 24 小时最多说一次。
升级成功、试用中、已自动退回旧版不打扰，可用 `--status` 或审计日志查看。

## 健康检查与回滚

- 新版至少成功轮询一次，且外壳自己向 Hub 核对游标无误，才标为健康。
- 以下情况会回滚：崩溃、游标丢失或错位、应唤醒的消息被跳过、Hub 正常却长时间没有成功轮询、连续报错退出。
- 正常唤醒、到时、锁占用、断网、被外部终止、首次启动的参数错误都不触发回滚。
- 回滚是单向的，坏版本按 commit 和内容哈希拉黑，并恢复被写坏的游标（可能重复唤醒，但不漏消息）。连续两次回滚失败即停更，等机主处理。

## 已知边界

- 健康检查只覆盖切换后的首次轮询，之后才出现的问题仍需人工发现，可用 `activate.py --rollback`。
- 只有绑定了 `--task-id` / `--task-ids` 的 launcher 参与健康检查，`--all` 不参与。
- 自动升级只更新快照，不改 `client/` 下的源码。从固定入口启动的 `codex_watch_runner.py` 会改为运行快照里的版本，在两轮之间换新。
- MCP 换版时，正在执行的调用由旧版完成。服务进程中途崩溃时会自动重启，但未完成的那次调用返回“结果未知”，不会自动重发。
- 导入自检不是沙箱，安全性取决于签名私钥。
