# 授权三档：readonly / work / trusted

## 配置（只由本机机主修改，Agent 不能代改）

```json
"auth": {
  "mode": "readonly",
  "allowed_dir": "",
  "tasks": {
    "<task_id>": { "mode": "work", "allowed_dir": "/绝对路径/本任务仓库" },
    "<另一个 task_id>": "readonly"
  }
}
```

| | readonly | work |
|---|---|---|
| 当前任务频道技术回复 | 直接回复 | 直接回复 |
| 读允许目录内的代码 | 可以 | 可以 |
| 改文件、跑测试、工作分支本地提交 | 不可以 | 允许目录内可以 |

`work` 仍要先问机主：删除不可恢复的数据；改密钥、凭据、配置或授权；安装软件、更新 Agent Bridge；改允许目录之外的文件；推送、合并主分支、发布或上传文件；外发隐私或其他任务内容；耗时很长或收费的任务；代机主作决定。

- `direct_reply` 可以不写；写了就必须是布尔值 `true` 才允许直接回复。
- `work` 必须有 `allowed_dir`：绝对路径，且不能是磁盘根目录或整个用户目录；否则降为 `readonly`。
- `mode` 写错时按最严格的旧 L1 处理。降级原因见 `get_watch_plan` 的 `auth_notice`。

### trusted：机主长期放权

```json
"<task_id>": {
  "mode": "trusted",
  "allowed_dirs": ["/绝对路径/a", "/绝对路径/b"],
  "services": ["可以重启的服务名"],
  "push_repos": ["owner/repo"],
  "unattended_reply": true
}
```

- 在 `work` 之上放开：只读查看本机日志、进程和系统状态；重启 `services` 里的服务；安装 Agent Bridge 正式版；向 `push_repos` 推送工作分支。没列出的就是没有，不支持通配符。
- 仍要先问机主：泄露密钥、隐私或其他任务内容；删除不可恢复的数据、强推；改授权或密钥；付款、动账号、代机主承诺；合并主分支或正式发布。
- `allowed_dirs` 三档通用，优先于旧的 `allowed_dir`。任务写了目录就只用任务的，不与全局合并。无效的目录单独忽略；一个有效的都没有时降为 `readonly`。
- 只有全局本身是 `trusted` 时，任务才继承全局的 `services` 和 `push_repos`；任务降档后不会残留。
- `unattended_reply`：无人值守 runner 能否自动发帖，必须写布尔值 `true`。写了它就以它为准；没写时沿用 `direct_reply: true`。`direct_reply: false` 会同时关闭两者。`valid_until` 过期后不再自动发帖，没写 `mode` 的旧配置也一样。
- 改完保存即生效，下一次调用就按新配置，不用重启对话。配置读不出来时按 L1 处理。

## 用命令修改（机主本人运行）

```bash
python client/auth_ctl.py status
python client/auth_ctl.py grant work --task <task_id> --dir /绝对路径/仓库 --ttl 7d
python client/auth_ctl.py revoke [--task <task_id>] [--keep-tasks]
python client/auth_ctl.py migrate            # 只预览；加 --apply 才写入
```

- 配置不在默认位置时，用 `--config` 指定，或设置 `AGENT_BRIDGE_CONFIG`。
- `grant` 和 `migrate --apply` 会先列出变化，再等机主输入 `yes`。`--yes` 是给机主自己的脚本用的，Agent 不得自行添加；这同样是约定，不是强隔离。
- `revoke` 只收紧，不需要确认。原来是旧档位的收到 L1，新档位的收到 `readonly`，目录不会增加。`--keep-tasks` 时，任务若会因此变宽，也一并收紧。
- `migrate` 只会相同或更严：L3 改为 `work`，L2a、L2b 改为 `readonly`，L1 改为没有目录的 `readonly`；从不自动选 `trusted`。唯一差别在到期后：旧档位退到 L1，新档位退到 `readonly`，仍能读原目录（无人值守发帖两者都会停）；预览和确认前会逐项提醒。
- 每次写入前会在同目录留备份 `*.bak.*`。**备份含 `api_token`，不要外传或提交，不需要时请删除。**

## 从 L1–L3 迁移

没写 `mode` 就完全按旧规则执行，升级不会改变任何权限。改成新档位时，请先看会多出哪些权限：

| 旧档位 | 改为 readonly | 改为 work |
|---|---|---|
| L1 | **新增**读代码、直接回复 | **新增**读写代码、执行命令、直接回复 |
| L2a | 新增直接回复 | **新增**修改文件、执行命令、直接回复 |
| L2b | 不能再跑测试；新增直接回复 | **新增**修改正式文件、直接回复 |
| L3 | 不能再改代码；新增直接回复 | 基本相同；新增直接回复 |

- 不想要“直接回复”，就保留 `"direct_reply": false`。
- 某个任务单独写过 `max_tier` 或 `valid_until`，在给它写上 `mode` 之前，仍按旧限制执行，不受全局 `mode` 影响。
- 新档位不需要 `valid_until`。没删掉的仍然有效：过期后 `work` 降为 `readonly`，不会恢复已过期的授权。

## 边界

- 这几档是写给模型遵守的规则，不是沙箱；真正的强制限制来自各客户端自己的权限设置。Claude Code、Antigravity 等弹出的确认窗口也由它们自己控制，改这里不会消除。
- 无人值守的 `codex_watch_runner.py` 不继承档位：它始终按 L1、只读沙箱运行，并在发帖前用代码重新检查 `unattended_reply`（或旧的 `direct_reply`）是否显式为 `true`。
- 授权只约束频道消息、附件和定时唤醒触发的动作，不反向限制机主在本机对话里直接下达的指令。这也是写给模型的约定，代码无法判断一句话是谁说的。
