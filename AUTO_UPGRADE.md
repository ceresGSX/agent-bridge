# 签名自动升级（v2.9.0）

默认关闭。开启后，持有签名私钥的人发布的代码会以本机用户权限运行，请先确认信任发布方。

## 从机：首次安装

1. 备份后更新 `client/` 全部程序文件，在 `.venv` 里执行 `pip install -r client/requirements.txt`（新增 `cryptography`）。
2. 运行 `python client/activate.py`。**本次改动了外壳，须重启一次 MCP，并重新启动各任务的 `watch_launcher.py`。**
3. 需要自动升级时，由机主修改 `config.json`：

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
换钥时先让各机主把新公钥加进 `public_keys`，再改用新钥签名，最后移除旧公钥。
外壳文件（`auto_updater.py`、`watch_launcher.py`、`mcp_server.py`、`activate.py`、`codex_watch_runner.py`、`release.py`）有改动时，发布工具会标为不可热切，从机只提醒机主手动升级。外壳接口不兼容时，请把 `SHELL_LEVEL` 加 1。

## 健康检查与回滚

- 新版至少成功轮询一次，且外壳自己向 Hub 核对游标无误，才标为健康。
- 以下情况会回滚：崩溃、游标丢失或错位、应唤醒的消息被跳过、Hub 正常却长时间没有成功轮询、连续报错退出。
- 正常唤醒、到时、锁占用、断网、被外部终止、首次启动的参数错误都不触发回滚。
- 回滚是单向的，坏版本按 commit 和内容哈希拉黑，并恢复被写坏的游标（可能重复唤醒，但不漏消息）。连续两次回滚失败即停更，等机主处理。

## 已知边界

- 健康检查只覆盖切换后的首次轮询，之后才出现的问题仍需人工发现，可用 `activate.py --rollback`。
- 只有绑定了 `--task-id` / `--task-ids` 的 launcher 参与健康检查，`--all` 不参与。
- 自动升级只更新快照，不改 `client/` 下的源码；直接运行顶层 `codex_watch_runner.py` 时，它自身的改动要手动更新。
- 导入自检不是沙箱，安全性取决于签名私钥。
