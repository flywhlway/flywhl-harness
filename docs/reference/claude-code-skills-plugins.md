# 调研：Claude Code 的技能与插件机制

本页整理 Claude Code 的技能（Agent Skills）、插件（plugins）和插件市场（marketplaces），给 flywhl 的[技能与插件架构](/advanced/skills)做对照：

- 哪些设计值得照搬；
- 哪些和本项目的安全模型冲突，要改造或者不做。

::: tip 事实来源与时效
- 调研日期：2026-11-26。
- 事实来自官方文档、开放规范与 CHANGELOG，每条标注来源代号，代号对应的 URL 见文末。
- 标“观察”的条目来自本机 Claude Code 2.1.307 的落盘文件和本会话里看到的上下文，只描述结构。
- 标“推测”的条目文档没有写明，不要当成事实引用。
- CHANGELOG 不带日期，只按版本号排先后。文档里写到的最新版本是 2.1.332，比本机新。
:::

## 1. 总览

| 概念 | 是什么 | 谁来调用 | 来源 |
|---|---|---|---|
| 技能（skill） | 一个目录：`SKILL.md`（YAML frontmatter + Markdown 正文）加上可选的脚本、参考资料、素材 | 模型按描述自动选用，或用户输入 `/名字` | [S][SPEC] |
| 命令（command） | `.claude/commands/<名字>.md`，已并入技能体系，旧文件照常生效 | 用户 `/名字` | [S] |
| 插件（plugin） | 一个目录，打包技能、命令、子代理、hooks、MCP / LSP 服务器等组件，`.claude-plugin/plugin.json` 是可选清单 | 启用后各组件按自己的方式生效 | [PM] |
| 市场（marketplace） | 一个仓库或目录，`.claude-plugin/marketplace.json` 列出插件和各自的来源 | 用户 `/plugin install 名字@市场` | [MK] |

技能是“按需加载的提示词 + 附带文件”，插件是“分发和启停的单位”，市场是“目录”。三者是三层，不是三种并列的东西。

## 2. 技能文件格式

`SKILL.md` 的 frontmatter 字段 [S][SPEC]：

| 字段 | 默认 | 含义 |
|---|---|---|
| `name` | 目录名 | 开放规范：1–64 个字符，只含小写字母、数字、连字符，必须和目录名一致 [SPEC]。Claude Code 的长度上限文档没写 |
| `description` | 正文首段 | 模型据此决定什么时候用。规范上限 1024 字符 [SPEC] |
| `when_to_use` | — | 补充触发条件，进列表时与 description 拼接 |
| `argument-hint`、`arguments` | — | 用户调用时的参数提示；具名参数 |
| `disable-model-invocation` | `false` | `true`：只有用户能用 `/名字` 调用，模型看不到 |
| `user-invocable` | `true` | `false`：不出现在 `/` 菜单，只给模型用 |
| `allowed-tools` | — | 预先批准的工具（见 §5）。规范里是空格分隔的实验性字段，Claude Code 也接受逗号和 YAML 列表 |
| `disallowed-tools` | — | 技能生效期间从工具池里拿掉的工具 |
| `model`、`effort` | 会话的 | 技能执行时换模型、换思考强度 |
| `context: fork`、`agent`、`background` | — | 在子代理里执行，`agent` 选子代理类型（默认 general-purpose） |
| `hooks` | — | 技能自带的 hooks |
| `paths` | — | 只在处理匹配的文件时启用 |
| `shell` | `bash` | `!` 注入用的 shell |
| `license`、`compatibility`、`metadata` | — | 开放规范字段，`compatibility` 不超过 500 字符 |

不认识的字段忽略 [S]。Claude API 侧另外禁止名字里出现 `anthropic`、`claude` [API]。

目录约定 [SPEC]：`scripts/`（可执行脚本）、`references/`（按需读的文档）、`assets/`（模板、图片）。规范建议 `SKILL.md` 正文不超过 500 行，细节放进 `references/`。

## 3. 发现位置与同名优先级

| 层 | 位置 | 说明 |
|---|---|---|
| 企业托管 | 托管设置目录 | 优先级最高 |
| 个人 | `~/.claude/skills/<名字>/SKILL.md` | 所有项目共用 |
| 项目 | `.claude/skills/<名字>/SKILL.md` | 从工作目录往上找到仓库根；子目录里的在首次读写该目录时加载；`--add-dir` 目录下的也加载 |
| 插件 | `<插件>/skills/` | 名字带命名空间：`插件名:技能名` |

- 同名时：企业 > 个人 > 项目；技能 > `.claude/commands` 里的同名命令 [S]。
- 插件技能有命名空间，不和别的层冲突 [S]。
- `--add-dir` 带进来的技能与已有的同名时，加目录前缀（2.1.309 起）[CL]。

“个人胜过项目”是这里最要紧的一条：克隆来的仓库不能放一个同名技能，把用户自己的技能顶掉。

## 4. 渐进披露与调用

**三级加载** [S][API]：

1. 名字和描述常驻上下文；
2. 被选用时加载 `SKILL.md` 正文；
3. 正文里提到的支持文件按需读，脚本只执行、不读进上下文。

**列表预算** [S][EV]：

- 每条（description 加 when_to_use）截断到 1,536 字符，不管总预算多少；
- 总预算按模型上下文窗口的 1% 缩放，兜底 8,000 字符 [EV]。可以用环境变量 `SLASH_COMMAND_TOOL_CHAR_BUDGET` 覆盖，或者用设置 `skillListingBudgetFraction`、`skillListingMaxDescChars` 调；
- 超出预算时，从调用最少的技能开始丢描述，常用的保留全文。**名字一个不丢**，列表里总有全部技能的名字 [S]。

**列表放在哪**（观察）：在本会话里，可用技能列表是作为一条 `<system-reminder>` 送进上下文的，开头是“The following skills are available for use with the Skill tool”，不是写在系统提示里。技能装上、卸掉之后，送来的是一条新的列表。

**调用**：模型调用 `Skill` 工具，参数是技能名和参数串；用户输入 `/名字 参数`。正文里的变量在加载时替换 [S]：

| 变量 | 含义 |
|---|---|
| `$ARGUMENTS`、`$ARGUMENTS[N]`、`$N`、`$名字` | 整串参数、第 N 个、具名参数。正文里没有 `$ARGUMENTS` 时，参数追加在末尾 |
| `${CLAUDE_SKILL_DIR}` | 技能目录 |
| `${CLAUDE_PROJECT_DIR}`、`${CLAUDE_SESSION_ID}`、`${CLAUDE_EFFORT}` | 项目目录、会话 ID、思考强度 |
| `${CLAUDE_PLUGIN_ROOT}`、`${CLAUDE_PLUGIN_DATA}` | 插件技能才有：插件目录、插件数据目录 |

**`` !`命令` `` 动态注入** [S]：

- 加载时执行命令，用输出替换这一行，然后模型才看到正文；
- 任何一条命令失败，整次调用中止，不只是这一处占位。例外是默认 shell 下搜索、比较类命令的退出码 1，按正常结果处理；
- 每条命令用 Bash 工具默认的 2 分钟超时。超时后被 Bash 转到后台的命令不算失败，技能照常渲染；
- 设置 `disableSkillShellExecution: true` 可以关掉，占位换成 `[shell command execution disabled by policy]`；
- 2.1.332 新增了 `PreSkillShellCommand` hook [CL]。

**压缩之后** [S]：加载过的技能正文留在会话里。压缩后重新附上，每个技能保留最近一次调用的前 5,000 token，合计不超过 25,000 token。预算从最近调用的技能开始分，更早调用的技能可能整个被丢掉。

## 5. 调用控制与权限

- **谁能调用**：默认用户和模型都能。`disable-model-invocation: true` 只给用户，`user-invocable: false` 只给模型。设置里的 `skillOverrides` 能改成 `on`、`name-only`、`user-invocable-only`、`off`，对插件技能无效 [S]。
- **`allowed-tools` 是预授权，不是限制**：列出的工具在调用这个技能的那一轮里免确认，用户发下一条消息时失效。它不限制可用的工具，其他工具照样能调 [S]。要从工具池里拿掉工具，用 `disallowed-tools`。
- **Skill 工具本身的规则**：`Skill(commit)` 精确匹配，`Skill(review-pr *)` 前缀匹配，拒绝 `Skill` 等于禁用全部技能 [S]。
- **技能 hooks** 在调用时注册，对会话剩下的部分一直有效，不是只在技能执行期间 [S]。退出、`/clear`、`/resume` 时移除 [HK]。
- **托管管控** [S][CL]：
  - `allowManagedPermissionRulesOnly` 下，个人、项目技能的 `allowed-tools` 被忽略（2.1.282 起）；
  - `strictPluginOnlyCustomization` 含 hooks 时，个人、项目技能的 hooks 不运行。

## 6. 热更新

- 监听 `~/.claude/skills/`、项目 `.claude/skills/` 和 `--add-dir` 下的同名目录，增删改即时生效；不生效时用 `/reload-skills` [S]。
- 插件的 `.mcp.json`、`agents/`、`hooks/`、`output-styles/` 改了要 `/reload-plugins` [PM]。

## 7. 插件

**目录结构** [PM]：清单 `.claude-plugin/plugin.json` 可选，组件放插件根目录。

| 组件 | 默认位置 | 说明 |
|---|---|---|
| 技能 | `skills/` | 清单的 `skills` 是追加的扫描路径 |
| 命令 | `commands/` | 清单的 `commands` 替换默认目录（`agents`、`outputStyles` 同理） |
| 子代理 | `agents/` | |
| hooks | `hooks/hooks.json` | 或清单里内联 |
| MCP 服务器 | `.mcp.json` | 或清单的 `mcpServers` |
| LSP 服务器 | `.lsp.json` | |
| 其他 | `output-styles/`、`workflows/`、`themes/`、`monitors/`、`bin/` | `bin/` 会加进 Bash 的 PATH |

清单里的路径必须以 `./` 开头，不能逃出插件根目录 [PM]。2.1.325 起跳过不安全的路径和链接 [CL]。

**清单字段** [PM]：

- 基本信息：`name`（必填，kebab-case，就是命名空间）、`displayName`、`version`（不校验 semver）、`description`、`author`、`homepage`、`repository`、`license`、`keywords`；
- 启停：`defaultEnabled`（默认 true）；
- 兼容与依赖：`engines`（2.1.323 起）、`dependencies`、`optionalDependencies`（2.1.331 起）；
- 网络声明：`network.hosts`（2.1.328 起）；
- 组件路径：见上表；
- `userConfig`：安装、启用时问用户要的配置。类型有 string、number、boolean、directory、file。`sensitive: true` 的值进系统凭据库，其余存在设置的 `pluginConfigs` 里。引用写 `${user_config.KEY}`，或读环境变量 `CLAUDE_PLUGIN_OPTION_<KEY>`。

**两个目录变量** [PM]：

- `${CLAUDE_PLUGIN_ROOT}`：插件当前版本的目录，随版本变化，不能用来存状态；
- `${CLAUDE_PLUGIN_DATA}`：`~/.claude/plugins/data/<id>/`，更新后保留，卸载时默认删除（`--keep-data` 保留）。

## 8. 市场与安装

**`marketplace.json`** [MK]：必填 `name`、`owner`、`plugins`。可选 `metadata.pluginRoot`、`renames`（改名映射）、`forceRemoveDeletedPlugins`。不认识的键忽略并告警。

**插件条目**：必填 `name`、`source`。`strict` 默认 true。

- `strict: true`：以插件自己的 `plugin.json` 为准；
- `strict: false`：由市场条目定义组件，插件可以没有清单。

**插件来源** [MK]：

| 写法 | 含义 |
|---|---|
| `"./plugins/x"` | 市场仓库里的相对路径 |
| `{"source":"github","repo":"o/r","ref","sha"}` | GitHub 仓库 |
| `{"source":"url","url":"https://…git"}` | 任意 git 地址 |
| `{"source":"git-subdir","url","path","ref","sha"}` | 仓库里的子目录 |
| `{"source":"npm",…}`、`{"source":"archive","url","sha256"}` | npm 包、压缩包 |
| `{"source":"command","command","mode":"copy"\|"link"}` | 执行一条命令，用它的输出当插件路径 |

**命令行** [CLI]：`claude plugin install|uninstall|enable|disable|update|list|validate|marketplace add|list|remove|update`。

- 安装范围 `--scope user|project|local`，默认 user；
- `validate --strict` 的退出码是 0 / 1 / 2；
- 单次会话可以用 `--plugin-dir`、`--plugin-url` 临时加载。

**设置键** [CLI][S]：

- 启停与发现：`enabledPlugins`（`{"名字@市场": true}`）、`extraKnownMarketplaces`（团队共享的市场）；
- 配置：`pluginConfigs`；
- 托管管控：`strictKnownMarketplaces`（白名单）、`blockedMarketplaces`、`disableCommandPluginSources`、`strictPluginOnlyCustomization`。

## 9. 观察：本机的落盘结构

下面是本机 `~/.claude/plugins/` 的结构，只看文件名和字段名：

| 位置 | 内容 |
|---|---|
| `known_marketplaces.json` | `{市场名: {source: {source: "github", repo} \| {source: "git", url}, installLocation, lastUpdated}}` |
| `marketplaces/<市场名>/` | 市场仓库的克隆 |
| `installed_plugins.json` | `version: 2`；`{"名字@市场": [{scope, installPath, version, installedAt, lastUpdated, gitCommitSha}]}`。值是数组：同一个插件可以在多个范围各装一份 |
| `cache/<市场>/<插件>/<版本>/` | 每个版本一个不可变目录。版本取清单的 `version`，没有时取提交 SHA 的前 12 位 |
| `cache/…/<版本>/.in_use/<pid>` | 正在使用这个版本的进程，一个进程一个文件 |
| `cache/…/<版本>/.orphaned_at` | 被新版本取代的时间（毫秒时间戳），没人用了之后才清理；根目录的 `.last_inuse_sweep` 记上次清理时间 |
| `data/<插件>-<市场>/` | `${CLAUDE_PLUGIN_DATA}`；`--plugin-dir` 临时加载的插件用 `<插件>-inline` |
| `blocklist.json` | 从官方拉下来的插件黑名单：`{plugin, added_at, reason, text}`，reason 有 `security` |
| `~/.claude/settings.json` 的 `enabledPlugins` | `{"名字@市场": true \| false}`：装了但停用的记 false |

官方市场 `claude-plugins-official` 的 `marketplace.json` 里有 317 个条目：

- 来源类型：`url` 163 个、`git-subdir` 98 个、相对路径 55 个、`command` 1 个（Xcode：`xcrun agent plugin path …`）；
- `git-subdir` 条目都带 `sha`，即锁定提交；
- 13 个条目 `strict: false`；
- 带 `renames` 映射。

Anthropic 的示例技能市场（`anthropics/skills`）只有两个插件，都是 `source: "./"`、`strict: false`，用 `skills` 列出整个仓库里的技能目录。所以只支持 `strict: true` 的话，这个最常用的技能来源装不上。

**同一版本多个目录、带进程引用计数**：这是“更新插件时，已经在跑的会话不受影响”的实现方式。旧版本目录先标记，等最后一个进程退出后才删掉。

## 10. 安全模型

- 官方的说法是：技能和插件能指示 Claude 调用工具、运行代码，要按“安装软件”的标准审查来源 [API]。
- 清单校验会拒绝逃出插件根目录的路径和不存在的路径 [PM]。
- 有冒充检查：官方名、保留名不能被第三方占用 [MK]。
- 托管设置可以限定市场来源、禁止 `command` 来源、禁止技能里的 `!` 执行（§5、§8）。
- 项目级插件（随仓库提交的 `enabledPlugins`）需要用户怎样确认，文档没写清楚，本次也没核实。

## 11. Agent SDK 与 Claude API

- **Agent SDK** [SDK]：
  - 技能来源由 `settingSources` / `setting_sources` 决定；
  - `skills` 选项可以是 `"all"`、名字列表或 `[]`（模型不能调用）；
  - 显式传 `tools` 时要包含 `"Skill"`。
  - 技能只能以文件形式定义，没有编程注册的接口。
- **Claude API** [API]：
  - Messages API 通过 `container.skills` 引用技能，需要代码执行工具；
  - 预置 pptx、xlsx、docx、pdf 四个，自定义的经 `/v1/skills` 上传；
  - 执行环境不联网。
  - claude.ai、API、Claude Code 三处的技能各自管理，不互通。

## 12. 对 flywhl 的启示

| Claude Code 的做法 | flywhl 怎么处理 | 理由 |
|---|---|---|
| `SKILL.md` 格式与开放规范 | **照搬**，直接读 `.claude/skills/` 和 Claude Code 插件 | 现成的技能库（anthropics/skills、各家插件）不用改就能用 |
| 个人 > 项目的同名优先级 | **照搬** | 仓库不能顶掉用户自己的技能 |
| 列表常驻，正文按需加载 | **照搬**，列表按会话冻结，变化以追加消息送达 | 与项目指令、记忆快照同一套前缀稳定策略 |
| 正文作为单独的用户消息送进来 | **改造**：正文放进 `skill` 工具的结果 | 有的 OpenAI 兼容网关只在末条是 tool 结果时续接工具会话 |
| `allowed-tools` 预授权 | **改造**：只对用户技能和确认过的插件生效，只到本次运行结束；拒绝规则、人工门、污点升级照旧 | 仓库里的文件不能替用户预先批准工具 |
| `` !`命令` `` 加载时执行 | **不做**：不执行，换成“需要这条命令的输出，请用 bash 运行” | 加载技能就执行命令，等于绕开 bash 的审批和沙箱 |
| 技能 frontmatter 里的 hooks | **不做** | 调用一次技能，就在会话剩下的部分里挂上任意命令 |
| 压缩后保留最近调用的技能正文 | **照搬**，预算按窗口缩放 | 压缩把技能正文摘要掉以后，模型会在半路丢掉流程 |
| 插件：不可变版本目录 | **照搬**，内容摘要绑定到用户的确认 | 插件被改动后，不能沿用原来的确认 |
| 插件 hooks、MCP 一启用就运行 | **改造**：要单独确认，逐条列出命令；跑在系统沙箱里 | 与项目配置里的 hooks、MCP 同一道信任门 |
| 市场来源：github、url、git-subdir、相对路径、`strict: false` | **照搬** | 官方市场和 anthropics/skills 都要用到 |
| npm、archive、command 来源 | **不做** | `command` 是执行任意命令；npm、archive 没有提交级锁定 |
| 项目级插件（仓库要求启用某插件） | **不做** | flywhl 的项目配置只能收紧，不能替用户安装、启用东西 |
| 子代理定义、LSP、output style、userConfig | **不做**，列出来标“不支持” | flywhl 没有对应的运行时 |

## 13. 存疑与未核实

1. Claude Code 自己的 `name` 长度上限（规范是 64）；
2. description 的上限：Claude Code 按 1,536 字符截断，规范和 API 是 1024，两者不一致；
3. `paths` 缺省时的行为、技能 hooks 的完整格式；
4. 插件自动更新的默认值、项目级插件的确认流程；
5. CHANGELOG 只读到 2.1.323–2.1.332，2025 年的条目没有取到。

§3 到 §5 里列表预算、压缩后保留、`allowed-tools`、`!` 注入、hooks 作用域、同名优先级这几条，已对照官方 Markdown 原文逐句核对过。

## 来源

- [S] Claude Code 文档：Skills，<https://code.claude.com/docs/en/skills>
- [SPEC] Agent Skills 开放规范，<https://agentskills.io/specification>
- [PM] 插件清单参考，<https://code.claude.com/docs/en/plugins/manifest-reference>
- [MK] 市场参考，<https://code.claude.com/docs/en/plugins/marketplace-reference>
- [CLI] 插件命令行参考，<https://code.claude.com/docs/en/plugins/cli-reference>
- [SDK] Agent SDK：Skills，<https://code.claude.com/docs/en/agent-sdk/skills>
- [API] Claude API：Agent Skills 概览，<https://platform.claude.com/docs/en/agents-and-tools/agent-skills/overview>
- [EV] 环境变量参考（`SLASH_COMMAND_TOOL_CHAR_BUDGET`），<https://code.claude.com/docs/en/env-vars>
- [HK] Hooks 参考（技能 hooks 的移除时机），<https://code.claude.com/docs/en/hooks>
- [CL] Claude Code CHANGELOG，<https://github.com/anthropics/claude-code/blob/main/CHANGELOG.md>
