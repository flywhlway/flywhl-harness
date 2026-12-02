# 源码地图

`src/flywhl_harness/` 约 1.9 万行 Python（其中大量是中文注释）加约 4,100 行前端（原生 JS 与 CSS，无构建步骤）。下面给出推荐的阅读顺序，
以及每个文件“读它时该带着什么问题”。

## 推荐阅读顺序

| 顺序 | 文件 | 带着这个问题读 | 配套章节 |
|---|---|---|---|
| 1 | `types.py` | 为什么 system 不在消息列表里？`details` 为什么不送给模型？ | [05](/core/messages-and-models) |
| 2 | `events.py` | 一个 UI 需要哪些事件才能完整还原一次 Run？ | [03](/guide/architecture) |
| 3 | `agent/loop.py` | 一轮有哪些阶段？Loop 如何保证一定以明确状态结束？ | [04](/core/agent-loop) |
| 4 | `agent/executor.py` | 一个工具调用从“想调用”到“结果落盘”经过哪几道关？ | [06](/core/tools) |
| 5 | `cancel.py` | `guard` 和 `iterate` 如何让任意等待都能被取消打断？ | [12](/reliability/cancellation) |
| 6 | `runtime/store.py` | 哪些写入必须在同一个事务里？CAS 写在哪？ | [09](/reliability/state-persistence) |
| 7 | `runtime/state.py` | 哪些状态迁移是非法的？为什么终态不可变？ | [10](/reliability/run-lifecycle) |
| 8 | `runtime/manager.py` | Run 与 HTTP 连接如何解耦？崩溃后谁来接管？ | [11](/reliability/checkpoint-recovery)、[15](/reliability/streaming) |
| 9 | `agent/context.py` + `agent/compaction.py` | 水位怎么估？切点为什么不能落在工具结果上？ | [07](/core/context-engineering) |
| 10 | `policy/permissions.py` + `policy/bash_analyzer.py` | 规则、模式、命令分析、污点如何叠加成一个决定？ | [17](/governance/permissions-hitl) |
| 11 | `policy/hooks.py` | hook 为什么只能收紧不能放宽？ | [16](/governance/hooks) |
| 12 | `llm/base.py` + `llm/anthropic.py` | 不同 provider 的流式协议如何归一化？ | [05](/core/messages-and-models) |
| 13 | `llm/resilient.py` + `runtime/retry.py` | 流式输出已经推给 UI 之后还能重试吗？ | [13](/reliability/retry-fallback) |
| 14 | `agent/subagent.py` | 子代理凭什么不污染父上下文？ | [20](/multi-agent/subagents) |
| 15 | `observe/` | 回放时如何发现“harness 行为变了”？ | [22](/multi-agent/trajectory-eval) |

## 逐文件说明

### 顶层

| 文件 | 行数量级 | 内容 |
|---|---|---|
| `types.py` | 260 | `Message`、`TextBlock`、`ThinkingBlock`、`ToolCall`、`Usage`、`StopReason`、`MsgKind`、`unpaired_tool_calls()` |
| `events.py` | 70 | 事件类型常量 `E`、`Event`、`EPHEMERAL_EVENTS` |
| `cancel.py` | 130 | `CancelToken`（`cancel` / `child` / `guard` / `iterate` / `sleep`）、`RunCancelled`、`RunPaused` |
| `config.py` | 820 | `HarnessConfig` 及子配置（含 `[web]`）；`load()`：默认值 → 用户配置 → 项目配置 → 环境变量 → 参数，未知键报错；项目配置信任（`split_untrusted`、`trusted.json`）、工作区信任（`is_workspace_trusted`） |
| `prompts.py` | 190 | 系统提示、`build_project_context()`（项目指令通道）、`find_project_context()`（AGENTS.md）、`quote_channel`（通道标签转义）、压缩模板、`reminder()` |
| `_utils.py` | 160 | `new_id`、`canonical_json`、`estimate_tokens`、截断函数、`extract_json_block` |
| `cli.py` | 600 | `flywhl` 命令、`TerminalRenderer`、终端审批、`.env` 白名单、项目配置与工作区的信任确认 |

### agent/ —— 大脑

| 文件 | 内容 |
|---|---|
| `loop.py` | `AgentLoop`：`run()` 外层兜底、`_body()` 主循环、`_call_model()` 流事件翻译、`_maybe_compact()`、`_inject_reminders()`、`_wrap_up()`、`_stop_gaps()` |
| `executor.py` | `ToolExecutor`：`run_batch()` 分批并发与原序落盘、`_prepare()` 校验、`_run_one()` 权限/hooks/审批（变更预览、改参后重跑守卫）/intent/执行/外置/污点、`_race()` 与取消超时赛跑（外部调用超时记为结果未知） |
| `context.py` | `ContextManager`：`estimate()`、`thresholds()`、`shape_tool_result()`（外置大结果、转义伪造的 system-reminder 标签）、`apply_clearing()`、`todo_reminder()` |
| `compaction.py` | `find_cut_index()`、`serialize_transcript()`、`extract_file_ops()`、`Compactor` |
| `budget.py` | `Budget`（软/硬阈值、分层 `child()`）、`LoopGuard` |
| `inbox.py` | 插话（steer）与排队（follow-up） |
| `subagent.py` | `TaskTool`、`CONTRACT_SCHEMA`、`check_contract()` |
| `run_context.py` | `RunContext`：一次 Run 的全部依赖与可变状态 |

### llm/ —— 模型接入

| 文件 | 内容 |
|---|---|
| `base.py` | `ModelRequest`、`StreamEvent`、`ErrorKind`、`ProviderError`、`classify_http_error()`、`MessageBuilder`、`Provider`、`prepare_history()`（跳过只有思考、没有正文和工具调用的消息，见 `has_payload()`） |
| `models.py` | `ModelInfo` 能力矩阵、`MODELS` 价格表、`compute_cost()` |
| `profiles.py` | `ProviderProfile` 供应商档案（地址、密钥变量、思考内容的来源与回传方式、思考开关）、`<供应商>:<模型>` 解析 `resolve()` |
| `openai_compat.py` | 用 httpx 直读 Chat Completions SSE（DeepSeek / 百炼 / Kimi / 智谱 / MiniMax / OpenRouter / Ollama…）；思考回传、`<think>` 拆分、流完整性 |
| `doctor.py` | `flywhl doctor` 接入自检：流式文本 + 工具往返 |
| `anthropic.py` | 基于官方 SDK 的原始流事件；tool_result 合并、thinking 回传、缓存、refusal、server-side fallback |
| `mock.py` | `ScriptedProvider`（测试与示例）、`DemoProvider`（无 Key 演示）、`deterministic_summary()` |
| `replay.py` | `ReplayProvider`、`context_fingerprint()` |
| `resilient.py` | `ResilientProvider`：重试 + 熔断 + 降级链；降级时按备用模型的最大输出收回截断后提高的 `max_tokens` |
| `native.py` | 模型侧联网的声明（`NativeSearchSpec`）、`native_for()` 门槛、server tool 参数、响应摘要 |
| `__init__.py` | `create_provider()`（可跨供应商的降级链）、`detect_provider()` |

### tools/ —— 双手

| 文件 | 内容 |
|---|---|
| `base.py` | `Effect`、`ToolResult`、`ToolContext`、`Tool`（`effect_for` / `interruptible_for` / `untrusted_for` / `preview` / `reconcile`）、`FunctionTool`、`@tool` |
| `schema.py` | 迷你 JSON Schema 校验器、`schema_from_signature()` |
| `registry.py` | 顺序稳定的注册表、`subset()` |
| `fs.py` | `read` / `write` / `edit` / `ls` / `grep`，过期读取保护、严格 UTF-8、原子写、审批 diff 预览 |
| `shell.py` | `bash`：进程组、两段式终止、流式输出、保尾截断、密钥环境变量剥离、git 命令行级加固 |
| `sandbox.py` | 探测可用档位；生成 macOS Seatbelt 配置与 Linux bubblewrap 参数：凭证位置不可读写、写操作限制在工作区与临时目录、网络策略；Linux 出站白名单的转发器 |
| `confine.py` | 把配置解析成实际生效的档位，起出站代理，给 hook 与 MCP 服务器分独立目录；bash、命令 hook、MCP 服务器、验收命令共用这一层，用不了时抛 `SandboxUnavailable` |
| `egress.py` | 出站代理：按主机白名单放行，解析出的地址再核一遍，Linux 上听 Unix 套接字 |
| `extra.py` | `todo_write`、`read_ref`、`search_ref`、`latest_todos()` |
| `regex_search.py` | 正则搜索放进子进程执行（`grep`、`search_ref` 共用）：超时或取消时直接杀掉，灾难性回溯不卡事件循环 |
| `demo.py` | `FakeNotifyService`（同键不同内容报 `IdempotencyConflict`）、`send_notification`、`sleep` |
| `mcp.py` | 最小 MCP stdio 客户端与 `MCPTool`（注解的保守默认值、环境隔离、`notifications/cancelled`） |
| `web.py` | `web_search` / `web_fetch`：静态规格、结果格式、`fetch_scope` 判定（`precheck`）、本会话出现过的网址（`seen_urls()`）、已读的页（`fetched_urls()`）与顺序翻页（`page_of_seen()`） |

### net/ —— 联网

| 文件 | 内容 |
|---|---|
| `client.py` | `WebClient`：唯一的出站 HTTP 入口（https、公网地址、连接钉 IP、逐跳重定向、不收发 Cookie）；`canonical_url()` |
| `search.py` | `WebService`：后端归一化、故障转移、熔断、并发上限、会话内缓存、计费；`deny_domains` 过滤与去重 |
| `exfil.py` | `leaked()`：查询词与网址里的密钥、密钥前缀、长随机串 |
| `extract.py` | 直连读取的正文抽取（HTML 转文本） |
| `backends/` | DeepSeek Search / Fetch、博查、SearXNG、`direct` |

### policy/ —— 策略

| 文件 | 内容 |
|---|---|
| `permissions.py` | `Mode`、`Rule`、`PermissionPolicy.evaluate()`、`MANAGED_BASELINE`、`grant_for()` |
| `bash_analyzer.py` | `analyze()`：词法切分、剥包装命令、`sh -c` / `eval` 递归分析、花括号展开、工作区边界、`catastrophic` / `credential` / `network` 标记；无法静态分析的结构一律保守 |
| `sensitive.py` | 凭证位置清单分两档：`CREDENTIAL_GLOBS` / `CREDENTIAL_HINTS`（文件工具、bash、沙箱共用，任何模式拒绝）与 `SECRET_HINT_GLOBS` / `SECRET_HINTS`（需确认） |
| `hooks.py` | `HookEvent`、`HookInput`、`HookOutput`、`normalize_decision()`、`Hook`、`HookBus`、`CommandHook` |
| `approvals.py` | `ApprovalBroker`：持久化审批、超时、CAS 决定一次；无人值守时的自动批准与 `--approve-outside` 记录 |
| `fatigue.py` | 审批疲劳：秒批与同类重复批准的提示（`notice(code=approval_fatigue)`）、`approval_stats()` |
| `supply_chain.py` | hook 与 MCP 服务器的供应链检查：命令引用的脚本按内容绑定进信任哈希、包管理器临时拉取的代码要锁版本（`require_pinned`） |

### runtime/ —— 运行时

| 文件 | 内容 |
|---|---|
| `manager.py` | `Harness` 门面、`EventHub`、生命周期控制（`pause` / `resume` / `retry` / `cancel` / `aclose`）、`recover()` 与 `recovery_loop()`、`_offline_transition()`、`subscribe()`、`run_subagent()` |
| `store.py` | SQLite 表结构、事务、CAS、条件续租、`append_event_next()`、`BlobStore` |
| `session.py` | `SessionLog`：会话树、分支、上下文视图、`render_summary()` |
| `state.py` | `RunStatus`、`TRANSITIONS`、`RunStateMachine`（`expect` / `expect_version`） |
| `workspace.py` | `Workspace`（路径约束、清单漂移）、`ShadowGit`（快照/对比/回滚，按工作区隔离） |
| `retry.py` | `RetryPolicy`、`CircuitBreaker`（探测名额 `release()` 与过期）、`RetryBudget`、`retry_async()` |
| `scheduler.py` | `DagScheduler`、`TaskSpec`、`UpstreamFailed`、`critical_path()` |
| `dispatch.py` | `CommandDispatcher`、`EdgeExecutor`（已执行表 + 在途去重）、`FlakyTransport` |
| `capabilities.py` | 会话联网能力位：`clamp()`、沿父会话链取最严的 `current_web()`、`session_native()` |

### memory/ —— 长期记忆

| 文件 | 内容 |
|---|---|
| `store.py` | `MemoryStore`：一条一个 Markdown 文件、原子写与 flock、回收站、快照文件（`put_snapshot` / `get_snapshot`）、`projects()` / `adopt()`；`memory_root()`、`check_root()`、`canonical_root()`（worktree 反向链接核对）、`instructions_path()` |
| `context.py` | 记忆快照：`build()`（按窗口缩放的预算 `limits()`、按类型排正文、未信任工作区只放 feedback）、`changes()` 与 `render_update()`（会话开着时别处的新增与修改） |
| `tool.py` | `memory` 工具：`list` / `view` / `save` / `delete`；人工门 `human_gate` / `session_gate` / `tainted_gate`、自动放行 `auto_allow`、原话核对 `user_said()`、密钥检查 `secret_reason()` |

### skills/ —— 技能与插件

设计见[技能与插件](/advanced/skills)。

| 文件 | 内容 |
|---|---|
| `spec.py` | `SKILL.md` 解析：YAML 子集 `parse_yaml()`（重复键报错）、`parse_skill()` 与 `Skill`、正文渲染 `render()`（参数、变量、`` !`命令` `` 换成中性文字）、`read_regular()`（不跟随链接、不等 FIFO、有上限） |
| `catalog.py` | 技能目录：`roots_for()`（用户、额外目录、项目、插件四个来源）、`scan()`、`discover()` 与 `Catalog`（先遮蔽后停用、`get()` / `lookup()`）、链接规则、调用次数 `record_use()` |
| `context.py` | 清单前缀：`build()` 与 `Snapshot`（按窗口 1% 分配描述预算、按来源分段标信任）、`changes()` 与 `render_update()`（变化提醒）、`skill_block()` |
| `tool.py` | `skill` 工具 `SkillTool`、一次加载的渲染 `expand()`（模型加载与 `/名字` 共用）；`map_allowed()` / `map_disallowed()` 把 frontmatter 映射成权限规则，`active_rules()` 在暂停、崩溃恢复时重建最后一条人的输入之后装上的规则（按插件状态过滤在 `agent/executor.py` 的 `_live_skill_rules()`） |
| `plugins.py` | 插件：`scan_tree()` 与 `tree_digest()`（校验、摘要）、`stage()` / `install()` / `review()` / `enable()`（确认即启用）、`Registry`；运行时 `PluginHost`、Claude Code 方言的 `PluginHook`、`PluginMCPTool`、`guards()`（拆掉守卫 hook 按放宽处理） |
| `market.py` | 市场：`parse_source()`、`public_pin()`（第三方市场条目的地址不许落到回环、私网与保留地址，并钉住解析结果防 DNS 重绑定）、`add()` / `refresh()` / `remove()`、`browse()`、从市场 `install()` |
| `cli.py` | `flywhl skills …`、`flywhl plugin …`：`cmd_skills()`、`cmd_plugin()`；非交互启用必须带 `--digest` |

### observe/、server/、web/

| 文件 | 内容 |
|---|---|
| `observe/trace.py` | `export_trajectory()`、`to_otel_spans()` |
| `observe/export.py` | `session_markdown()`：会话导出为 Markdown，`flywhl export` 与导出接口共用 |
| `observe/replay.py` | `replay_run()`、`replay_trajectory()`（只靠保存的轨迹回放）、`RecordedTool`、`HybridProvider` |
| `observe/evals.py` | `EvalCase`、`run_eval()`、`wilson_interval()`、`mcnemar_exact()` |
| `server/app.py` | FastAPI：会话/Run（含暂停、恢复、重试）/审批/上下文检查器/快照 REST；SSE（`Last-Event-ID`、心跳、断开检测）；lifespan 中启动周期性恢复；访问控制中间件（Host 白名单、跨站写请求检查、默认开启的访问令牌）、安全响应头（CSP）、请求体上限；会话导出、当前生效的设置 |
| `server/exposure.py` | `flywhl serve` 启动前的网络暴露判定：非回环要 `--expose`、令牌长度、`--no-token` 时沙箱里的命令连不连得到控制台端口（`console_reachers()`） |
| `web/app.js` | 控制台入口：路由（深链接 `#/s/<会话>`、`#/runs`、`#/approvals`、`#/tools`、`#/settings`）、侧边栏、命令面板、全局快捷键、审批计数轮询 |
| `web/views/session.js` | 会话工作区：SSE 订阅与按 seq 去重、断线续传、rAF 合并的流式渲染、贴底滚动、运行控制、权限模式 |
| `web/views/timeline.js` | 时间线渲染器：消息、思考过程、工具调用卡片、审批卡片（风险、命令分析、diff 预览、可编辑参数）、压缩分隔线、运行小结 |
| `web/views/inspector.js` | 检查器：概览（状态流转、按运行的预算与本会话累计、状态机）、上下文、事件、历史（分支与快照） |
| `web/views/pages.js` | 运行记录、审批收件箱、工具目录 |
| `web/views/settings.js` | 「环境与安全」页：当前实际生效的配置（只读）、安全体检、桌面通知等本机偏好 |
| `server/routes_memory.py` | 「记忆」页的接口：单条读写带 etag、回收站、用户指令、项目认领；只读策略 403，密钥 400 |
| `web/views/memory.js` | 「记忆」页：用户指令编辑、记忆列表与编辑、删除撤销、回收站、存放位置 |
| `server/routes_skills.py` | 「技能」页的接口：技能目录、用户技能增删改（etag、预授权回传摘要确认）、插件确认与启停、市场；`safe` 策略下只能做收紧的操作 |
| `web/views/skills.js` | 「技能」页：按来源列技能、看全文与支持文件、编辑用户技能、插件确认页与更新差异、市场浏览与安装 |
| `web/boot.js` | 首帧设置明暗主题；必须是外链脚本，因为 CSP 不执行内联脚本 |
| `web/lib/` | `api`（请求与错误）、`ui`（提示、对话框、菜单、命令面板，含焦点管理）、`meta`（状态与副作用的文案）、`icons`、`dom` |
| `web/md.js` | 先转义再渲染的极简 Markdown |

## 测试与示例对照

| 测试文件 | 守护的机制 |
|---|---|
| `tests/test_loop.py` | Loop 主干、五种错误、并行批与原序、预算收尾、循环检测、截断调用、Stop 验收、插话/排队、前缀稳定、结果外置 |
| `tests/test_cancel.py` | 流式中途取消、可中断/不可中断工具、审批中取消、取消与完成竞争、暂停恢复与漂移说明、外部调用超时记为结果未知 |
| `tests/test_recovery.py` | 进程内崩溃恢复、接管的 fencing、**真实 kill -9**、对账结果先于恢复说明 |
| `tests/test_lifecycle.py` | 失败重试、关闭时暂停与重启续跑、用户暂停不自动恢复、queued 孤儿、基于旧观察的接管被拒、续租不抢租约、离线迁移审计、验收期间的追加输入、原子写 |
| `tests/test_context.py` | 切点规则、自动压缩、保留段去 thinking、只追加模型不清理、先清理后压缩、usage 估算 |
| `tests/test_policy.py` | 命令分析、规则优先级、复合命令、四种模式、污点、会话授权、hooks、命令 hook 协议、状态机 CAS、审批改参 |
| `tests/test_runtime.py` | 退避与熔断（含探测名额归还）、降级、上下文超长、DAG（租户公平、失败信息下传、即时取消）、端云指令（含在途去重）、幂等键冲突、子代理契约、SSE 续传、MCP、回放与指纹、统计、schema |
| `tests/test_providers.py` | 用录制的真实 SSE 与错误响应离线验证各家差异：并行工具调用拼接、三种思考来源、思考回传方式、思考开关翻译、流不完整与流中错误、错误分类、模型写法解析、跨供应商降级链、`.env` 加载 |
| `tests/live/` | 真实模型端到端（`pytest -m live`，默认不跑）：接入层、Agent 机制、运行时与 Web API，见 `tests/live/README.md` |
| `tests/test_security.py` | hook 决策归一化、命令 hook 超时被杀、命令分析的绕过写法、灾难性命令全模式拒绝、工作区外读取、命令替换不被 allow 规则放行、网络输出污点、伪造提醒标签、改参重跑守卫、审批预览、MCP 注解默认值、影子仓库隔离、Web 服务访问控制 |
| `tests/test_sandbox_default.py` | 默认开启的系统沙箱：档位解析、项目配置的限制、沙箱外执行的人工门（含回放与批准后改写），bash、命令 hook、MCP 服务器、验收命令四条通道读不到凭证哨兵、写不了工作区外，只读位置、影子 git 不执行嵌套仓库配置、出站代理与转发器 |
| `tests/test_hardening.py` | 第二轮加固：伪装成只读的执行、仓库配置驱动 git、符号链接与判定后换链接、凭证清单、正则子进程、hook 改写与失败策略、沙箱断网、Web 令牌 / CSP / 请求体、回滚参数、断线续传、终端控制序列 |
| `tests/test_workspace_trust.py`、`tests/test_project_files.py` | 工作区信任与污点、项目指令文件的独立通道、项目文件的符号链接与读取边界 |
| `tests/test_skills_*.py` | 技能与插件：frontmatter 与渲染、来源与遮蔽、清单冻结与变化提醒、`skill` 工具与预授权、插件确认与 hook、市场、控制台接口、命令行；`tests/live/test_live_skills.py` 是真实模型回归 |
| `tests/test_approve_outside.py` | `--approve-outside` 的模式匹配与拒绝条件、放行记录、沙箱外保留 `SSH_AUTH_SOCK` |
| `tests/test_serve_exposure.py` | `flywhl serve` 的 `--expose`、Host 白名单、令牌长度、`--no-token` 的拒绝条件 |
| `tests/test_durability.py` | 会话库落盘强度（`durability`）的配置与 SQLite 设置 |
| `tests/test_truncation_recovery.py` | 只有思考的截断：请求里跳过这类消息、提高输出上限、降级时收回、连续截断以 `incomplete` 结束 |
| `tests/test_web_*.py`、`tests/test_net_client.py`、`tests/test_native_web.py` | 联网工具：能力位、后端与故障转移、读取范围与翻页、外传检查、出站入口、预算与计费、模型侧联网、回放 |

示例 `examples/01`–`11` 的说明见 [02 快速上手](/guide/quickstart) 与仓库 README。
