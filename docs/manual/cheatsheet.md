# 速查表

## 命令

| 命令 | 用途 |
|---|---|
| `flywhl chat` | 终端交互；Ctrl-C 取消当前运行，连按两次退出 |
| `flywhl run "<任务>" [--json] [--yes] [--approve 规则] [--approve-outside 模式]` | 一次性执行；`completed` 时退出码为 0；`--approve`、`--approve-outside` 在无人值守时放行写明的操作、沙箱外命令 |
| `flywhl run\|chat\|serve --autonomous` | 全自主：不再停下来问，沙箱兜得住的放行、兜不住的拒绝，每次都记入审批记录；系统沙箱没生效时退出码 2 |
| `flywhl serve [--host] [--port] [--expose] [--token \| --no-token] [--allow-host]` | Web UI，默认 `127.0.0.1:8765`；监听非回环地址要加 `--expose` |
| `flywhl sessions` / `flywhl runs [--session]` | 列出会话 / 运行 |
| `flywhl resume <run_id>` / `flywhl retry <run_id>` | 恢复暂停或中断的运行 / 重试失败的运行 |
| `flywhl recover` | 接管心跳过期的运行 |
| `flywhl replay <run_id> [--fork-at N] [--allow-web]` | 确定性回放 / 反事实分叉（分叉后默认不联网） |
| `flywhl trace <run_id> -o trace.json` | 导出轨迹 |
| `flywhl export <会话ID> [-o 文件] [--injected]` | 会话导出为 Markdown；`--injected` 附带注入给模型的提醒 |
| `flywhl tools` / `flywhl doctor [模型…]` | 工具与副作用等级 / 模型接入自检 |
| `flywhl memory list \| show <名字> \| path \| rm <名字> \| export <文件> \| projects \| adopt <键>` | 长期记忆：查看、删除（进回收站）、备份、认领搬家前的项目记忆 |

通用参数：`-w` 工作区，`-c` 可信配置文件，`--trust` 信任工作区和项目配置，`--profile teaching|productivity` 档位，`--model`、`--provider`，`--env-file`，`--mode`，`--autonomous`，`-y` 自动批准，`--sandbox auto|off|macos|linux`，`--network allow|deny|allowlist`，`--net-allow 主机`（可重复，隐含 allowlist），`--thinking` 显示思考过程。

终端内命令：`/new` 新会话，`/mode <模式>` 切换权限，`/compact` 手动压缩，`/tree` 会话树，`/branch <entry_id>` 切换分支，`/exit` 退出。

## 文件与位置

| 路径 | 内容 |
|---|---|
| `flywhl.toml` | 项目配置，高危项需信任 |
| `~/.flywhl/config.toml` | 用户配置，视为可信 |
| `~/.flywhl/trusted.json` | 已信任的配置文件（路径 + SHA-256）和工作区（仓库根） |
| `~/.flywhl/server_token` | Web 访问令牌（0600） |
| `~/.flywhl/secrets.toml` | 在控制台「配置」页保存的密钥（0600），按环境变量名取值，环境变量优先 |
| `~/.flywhl/AGENTS.md` | 用户指令：你自己写的全局约定，所有项目都带上 |
| `~/.flywhl/memory/` | 长期记忆：`user/`、`projects/<键>/`，各带 `.trash/`（30 天） |
| `<工作区>/.flywhl/` | 会话库、审批记录、影子 git 快照 |
| `.env` | 各家密钥（含 `BOCHA_API_KEY`）与 `LLM_PRIMARY_MODEL`、`LLM_FALLBACK_MODEL` |

## 关键配置与默认值

| 配置 | 默认 |
|---|---|
| `profile` | `teaching`；`productivity` 换掉的默认值见[权限与人审](/governance/permissions-hitl#档位) |
| `model` / `provider` | `deepseek:deepseek-flash` / `auto` |
| `max_tokens` / `max_retries` | 8192 / 4 |
| `tool_timeout` / `cancel_grace_seconds` | 120 秒 / 5 秒 |
| `parallel_tool_limit` / `subagent_max_depth` | 8 / 2 |
| `verify_todos` / `max_stop_blocks` | true / 3 |
| `budget.max_turns` / `max_tool_calls` / `soft_ratio` | 40 / 200 / 0.8 |
| `context.clear_threshold` / `compact_threshold` | 0.55 / 0.8 |
| `context.reserve_tokens` / `keep_recent_tokens` / `tool_result_max_tokens` | 8192 / 12000 / 6000 |
| `loop_guard.warn_repeats` / `stop_repeats` / `max_consecutive_errors` | 3 / 5 / 6 |
| `permissions.mode` / `on_ask` / `approval_timeout` | `default` / `wait` / 600 秒 |
| `permissions.auto_allow_sandboxed` | false（生产力档为 true） |
| `permissions.sandbox` / `sandbox_network` / `strip_secret_env` | `auto` / `auto`（有沙箱时是空白名单的 `allowlist`）/ true |
| `web.enabled` / `default` / `fetch_scope` | false / `off` / `ask` |
| `web.backends` / `fetch_backend` / `max_searches_per_run` / `max_fetches_per_run` | `["deepseek"]` / `deepseek` / 60 / 30 |
| `memory.enabled` / `auto_save` / `user_instructions` / `dir` | true / true / true / 空（`~/.flywhl/memory`） |

## 规则语法

`决策:工具(glob)`，决策取 `allow`、`ask`、`deny`；省略括号表示该工具的全部调用。bash 匹配命令文本，文件工具匹配路径。

```toml
rules = ["allow:bash(git status*)", "ask:write(src/**)", "deny:read(**/.ssh/**)", "deny:send_notification"]
```

## Hook 事件

`session_start` · `user_prompt_submit` · `pre_tool_use` · `post_tool_use` · `stop` · `subagent_stop` · `pre_compact` · `run_end`

## Web 快捷键

`⌘K` / `Ctrl+K` 命令面板 · `/` 聚焦输入框 · `⌘\` 显示或隐藏检查器 · `Enter` 发送，`Shift+Enter` 换行 · `↑` / `↓` 输入历史 · `A` 定位第一个待审批操作（再按 `Enter` 批准） · `Esc` 关闭弹层
