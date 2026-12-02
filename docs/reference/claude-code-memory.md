# 调研：Claude Code 的记忆机制

本页整理 Claude Code 的两类记忆：一类是跨会话的长期记忆（指令文件、自动记忆），另一类是会话内的短期记忆（上下文管理与压缩）。目的是给 flywhl 的[记忆架构](/advanced/memory)提供对照：

- 哪些设计值得照搬；
- 哪些不适合本项目的安全模型。

::: tip 事实来源与时效
- 调研日期：2026-11-26。
- 事实来自官方文档与 CHANGELOG，每条标注来源代号，代号对应的 URL 见文末。
- 标“观察”的条目来自本机 Claude Code 2.1.307 的落盘文件，只描述结构，不含任何记忆正文。
- 标“推测”的条目文档没有写明，不要当成事实引用。
- 版本号取自 CHANGELOG。CHANGELOG 不带日期，所以只按版本号排先后。
:::

## 1. 总览

Claude Code 把“记忆”分成**人写的指令**和**模型写的笔记**两类，再加上会话内的上下文管理：

| 层次 | 谁写 | 存在哪里 | 何时进上下文 | 来源 |
|---|---|---|---|---|
| 托管策略 CLAUDE.md | 管理员 | macOS `/Library/Application Support/ClaudeCode/CLAUDE.md`，Linux `/etc/claude-code/CLAUDE.md`，Windows `C:\Program Files\ClaudeCode\CLAUDE.md` | 启动时 | [M] |
| 用户 CLAUDE.md、`~/.claude/rules/` | 用户 | 家目录 | 启动时 | [M] |
| 项目 CLAUDE.md、`.claude/rules/` | 团队（随仓库提交） | 仓库内 | 启动时；子目录的、带 `paths:` 的按需 | [M] |
| 项目本地 `CLAUDE.local.md` | 个人 | 仓库内（不提交） | 启动时，排在同目录 CLAUDE.md 之后 | [M] |
| 自动记忆（auto memory） | 模型 | `~/.claude/projects/<project>/memory/` | 启动时加载索引 `MEMORY.md`；主题文件按需读 | [M] |
| 子代理记忆（agent memory） | 子代理 | `~/.claude/agent-memory/<agent>/` 等 | 子代理启动时 | [SA] |
| 会话内上下文 | 运行时 | `~/.claude/projects/<project>/<session>.jsonl` | 每轮；超限时压缩 | [CW][CD] |

官方对这些文件的定位是**“上下文，不是强制配置”**：需要确定性执行的规则，应该交给 hooks 或托管设置 [M]。flywhl 的设计直接继承了这一点：

- 权限永远由代码判定；
- 记忆正文无权改变权限。

## 2. 指令记忆：CLAUDE.md 体系

- **拼接，不覆盖**：各层从宽到窄依次拼接 [M]。
- **启动时向上查找**：从工作目录起，查到它的所有上级目录。越靠近工作目录的文件越靠后。文档没有写查找的终点 [M]。
- **子目录按需加载**：子目录里的 CLAUDE.md 启动时不加载，等 Claude 读写该目录下的文件时才加载 [M]。读写包括 Read、Write、Edit，也包括单文件的 `cat`、`head`。
- **`@path` 导入** [M]：
  - 相对路径按“写了这条导入的文件”所在位置解析；
  - 最多递归 4 层，支持 `@~/...`；
  - 代码块和行内代码里的 `@` 不解析；
  - 导入目标在工作目录之外时，第一次出现要用户确认；
  - 用户自己的 `~/.claude/CLAUDE.md` 和 `~/.claude/rules/` 不需要确认。
- **规则目录 `.claude/rules/`** [M]：
  - 递归发现其中的 `.md` 文件；
  - 没有 `paths:` 的规则，启动时就加载；
  - 带 `paths:`（glob）的规则，读写匹配的文件时才加载。
- **排除与 AGENTS.md** [M][CL]：
  - `claudeMdExcludes` 按绝对路径 glob 排除不想加载的文件，托管的那份排除不了；
  - 2.1.277 起，没有 CLAUDE.md 时读 AGENTS.md，可配置成两者都读或只读一种。
- **大小限制** [M][CL]：
  - 文档建议 CLAUDE.md 控制在 200 行以内；
  - 超过 4 MiB 的文件整份跳过；
  - 子目录文件按模型窗口设字符上限（2.1.309）。
- **命令** [M][CL]：`/memory` 编辑记忆；`/init` 生成 CLAUDE.md；`/context all` 查看加载了哪些文件；`/doctor prompt-audit` 检查指令冲突（2.1.283）。

## 3. 自动记忆（auto memory）

- **开关** [M][CL]：
  - 本地会话默认开启；
  - `/memory` 里切换，写入用户设置 `autoMemoryEnabled`；
  - 项目设置可以写 `autoMemoryEnabled: false` 关掉；
  - 环境变量 `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` 也能关掉；
  - 后台会话、由 Claude 自己启动的会话不能重新打开（2.1.285）。
- **按项目存放** [M]：
  - 目录名由 git 仓库派生，**同一仓库的 worktree 和子目录共用一份**；不在仓库里时用项目根；
  - 编码规则没有文档化。
  - **观察**：本机的目录名是把绝对路径里的 `/` 换成 `-`；在 worktree 里工作的会话，记忆写进主检出对应的目录。
- **自定义目录** [M][CL]：
  - `autoMemoryDirectory` 必须是绝对路径或 `~/` 开头；
  - 写在项目设置里的，要先通过工作区信任；
  - 开了 `permissions.blockReadsOutsideWorkingDirectories` 时，仓库设置指定的目录不加载（2.1.273）。
- **只存本机** [M]：不跨机器同步。`cleanupPeriodDays` 清理会话记录时，不删除记忆文件。
- **结构** [M][CL]：
  - 索引 `MEMORY.md`，加上若干主题文件；
  - frontmatter 的 `type` 取 `user`、`feedback`、`project`、`reference`；
  - 写入时记 `modified` 时间戳（2.1.214）。
  - **观察**：一条记忆一个文件，frontmatter 有 `name`、`description`、`metadata.type`；运行时另外补上来源会话 id 和修改时间。索引每条一行，指向对应文件；正文可以用 `[[名字]]` 互相链接。
- **写什么、不写什么** [M]：
  - 由模型判断“以后的对话用不用得上”；
  - 能从代码、git、CLAUDE.md 推出来的不写；
  - 用户说“记住……”时写进自动记忆；要写进 CLAUDE.md，得用户明确要求。
- **上限** [M][CL]：
  - 启动时只加载 `MEMORY.md` 的前 200 行或前 25KB，先到哪个算哪个；
  - 超限后写入会报错（2.1.210）；
  - 接近上限时提醒整理（2.1.186）。
- **防注入** [CL]：`MEMORY.md` 和召回的笔记里，不可见字符、模仿 Claude Code 内部标记的标签都会被中和（2.1.284）。

## 4. 召回与注入

- **启动时** [M][SDK]：
  - CLAUDE.md 以用户消息的形式排在系统提示之后；
  - `MEMORY.md` 的前 200 行或 25KB 加载进来；
  - 记忆目录的位置和用法说明写在系统提示里。
- **每轮召回** [M][CL]：
  - 界面上会出现“Recalled N memories”；
  - 2.1.288 的 CHANGELOG 提到召回依赖结构化输出，说明存在一个独立的挑选环节。
  - **推测**：由模型按每条记忆的描述挑出相关的几条，再注入上下文；挑选算法和注入位置都没有文档化。
  - **观察**：召回的记忆以“读过这个文件”的系统提醒形式出现在对话里。
- **压缩之后** [M][CW][CL]：
  - 项目根 CLAUDE.md 和自动记忆从磁盘重新读取、重新注入；
  - 2.1.311 修过压缩后看到旧版 `MEMORY.md` 的问题。

## 5. 子代理记忆

- **配置** [SA]：frontmatter 写 `memory: user | project | local`，三者对应的目录分别是：
  - `user`：`~/.claude/agent-memory/<agent>/`
  - `project`：`.claude/agent-memory/<agent>/`
  - `local`：`.claude/agent-memory-local/<agent>/`
- **加载** [SA]：子代理的系统提示里带上读写说明和该目录 `MEMORY.md` 的前 200 行或 25KB，并自动开启 Read、Write、Edit。
- **与主会话的关系** [M][SA]：
  - 主会话的自动记忆不进子代理，fork 除外；
  - 自动记忆关闭时，子代理的 `memory` 字段也不生效。

## 6. 短期记忆：会话内上下文管理

| 机制 | 做法 | 来源 |
|---|---|---|
| 自动压缩 | 接近窗口上限时把历史改写为结构化摘要。`autoCompactEnabled`、`autoCompactWindow` 可调；`CLAUDE_AUTOCOMPACT_PCT_OVERRIDE` 只能调低阈值；`DISABLE_COMPACT` 全关 | [S][MC][E] |
| 手动压缩 | `/compact [指令]`，CLAUDE.md 里的 “Compact Instructions” 小节也会影响摘要 | [C][HW] |
| 压缩 hook | `PreCompact` 的输出作为摘要指令，退出码 2 阻止压缩；另有 `PostCompact`，以及 matcher 为 `compact` 的 `SessionStart` | [H] |
| 压缩后恢复 | 重新注入项目根 CLAUDE.md、自动记忆、计划和 skill 描述；最近读写过的文件重读最多 5 个（单个超过 5,000 tokens 的只给路径）；已调用的 skill 正文每个最多 5,000 tokens、合计 25,000 | [CW] |
| 防空转 | 压缩后马上又超限时报 “Autocompact is thrashing”，停止重试 | [TS] |
| 超大工具结果 | 落盘到 `<session>/tool-results/`，上下文里只放预览。Bash 输出默认截到 30000 字符 | [CD][E] |
| 回退与分支 | `/rewind` 回滚代码和对话，也可以只摘要其中一段；`/branch` 或 `--fork-session` 复制成新会话 | [C][HW] |
| 会话记录 | 存成 JSONL，默认保留 30 天（`cleanupPeriodDays`） | [CD] |

API 侧的配套 [MT][CE]：

- **memory tool**（`memory_20250818`）是客户端实现的文件式记忆。
  - 命令有 `view`、`create`、`str_replace`、`insert`、`delete`、`rename`，所有路径都在 `/memories` 之下；
  - 文档要求实现方规范化每个路径，拒绝 `../` 及其编码变体，并限制文件大小。
- **context editing**（`clear_tool_uses_20250919`）清理旧的工具结果。快到清理阈值时，Claude 会收到提醒，先把重要信息存进记忆文件。
- **没找到的**：官方文档里没有找到 Claude Code 自身的 “microcompact” 或 “session memory” 机制，这里不断言它们存在。

## 7. 安全面：文档写了什么、没写什么

**写了的：**

- 导入工作目录之外的文件要确认；
- 仓库设置指定的记忆目录要经过工作区信任；
- 记忆里模仿内部标记的标签会被中和；
- 需要强制执行的规则用 hooks，不靠记忆。

**没写的：**

- **持久化注入**：被网页或文件注入的模型，把恶意“经验”写进自动记忆，之后的会话照着做。
- **推断写成事实**：模型把自己的猜测记成“用户偏好”。
- **密钥落进记忆文件**：文档只说“敏感信息由应用自行过滤”[MT]。
- **删除语义**：谁有权删、删了能不能找回。

这几条是 flywhl 设计时必须自己回答的问题。

## 8. 对 flywhl 的启示

| Claude Code 的做法 | flywhl 的取舍 | 理由 |
|---|---|---|
| 人写的指令与模型写的笔记分层 | **照搬** | 两者的可信度不同，注入时要分别标注 |
| 自动记忆放在用户目录、按项目分目录、worktree 共用 | **照搬** | 重装、`git clean -fdx` 都碰不到；同一仓库的 worktree 共享项目知识 |
| 一条记忆一个文件，带类型和描述 | **照搬**，类型沿用四种 | 人能直接用编辑器看和改，便于逐条删除和审计 |
| 模型维护 `MEMORY.md` 索引 | **改为程序生成** | 模型手维护的索引会和文件漂移，也白白多一次写入；索引从 frontmatter 现算 |
| 每轮用小模型召回 | **不做**，改为开局放索引并附上一部分正文，再提供 `memory` 工具检索 | 每轮多一次模型调用；本机网关并发只有 2；还会打碎前缀缓存 |
| 压缩后从磁盘重读记忆 | **不做**，会话内冻结 | 与系统提示的冻结原则一致，回放可复现；会话里新写的记忆在摘要里确定性列出 |
| 压缩后重读最近的文件 | **不做** | 文件内容必须经过工具管道（权限、hook、敏感文件、污点）才能进上下文 |
| 清理旧结果前提醒存记忆 | **照搬** | 压缩前提醒一次，是短期记忆向长期记忆转存的唯一时机 |
| 只有用户自己的文件免确认 | **加强**：用户范围的记忆必须附用户原话，程序逐字核对 | 防止推断写成偏好，也防止被注入的会话污染所有项目 |

## 来源

- [M] https://code.claude.com/docs/en/memory
- [S] https://code.claude.com/docs/en/settings
- [SA] https://code.claude.com/docs/en/sub-agents
- [SDK] https://code.claude.com/docs/en/agent-sdk/modifying-system-prompts
- [CW] https://code.claude.com/docs/en/context-window
- [H] https://code.claude.com/docs/en/hooks
- [E] https://code.claude.com/docs/en/env-vars
- [C] https://code.claude.com/docs/en/commands
- [MC] https://code.claude.com/docs/en/model-config
- [CD] https://code.claude.com/docs/en/claude-directory
- [HW] https://code.claude.com/docs/en/how-claude-code-works
- [TS] https://code.claude.com/docs/en/troubleshooting
- [CL] https://github.com/anthropics/claude-code/blob/main/CHANGELOG.md
- [MT] https://platform.claude.com/docs/en/agents-and-tools/tool-use/memory-tool
- [CE] https://platform.claude.com/docs/en/build-with-claude/context-editing

**不确定、文档没覆盖的：**

- 每轮召回的挑选算法和注入位置；
- 项目目录名的编码规则；
- 200K 窗口模型的自动压缩阈值；
- 压缩摘要的具体格式；
- 各版本的发布日期。
