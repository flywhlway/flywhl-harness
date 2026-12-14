# 更新记录

版本号遵循[语义化版本](https://semver.org/lang/zh-CN/)。1.0 之前，次版本号的升级可能带破坏性变化，这类变化都写在“行为变化”一节。

## [未发布]

### 新增

- 档位 `profile`：`teaching`（默认）与 `productivity`。教学档与以前的默认值逐字段相同；生产力档改用 `accept_edits`，打开沙箱里的命令免确认，预算放宽到 200 轮、1000 次工具调用，工具超时 300 秒，审批超时 1800 秒，Stop 验收最多拦 5 次，不加载演示工具，联网只读出现过的网址。档位只换默认值，显式写的字段照样覆盖。只认 `--profile`、`FLYWHL_PROFILE`、`-c` 文件和用户配置，项目配置里写的丢弃并告警。控制台「配置」页切档位时逐条列出被放宽的设置。
- `permissions.auto_allow_sandboxed`：系统沙箱实际生效、而且沙箱网络完全关闭时，写级与外部级 bash 命令不再确认；高危、不透明、写技能目录、有污点、申请沙箱外执行的照常确认。项目配置打开它要先信任。
- 全自主模式 `autonomous`（`--autonomous`、`/mode autonomous`、控制台模式菜单「全自主」）：运行中不再停下来问人。按 default 判定，判成要确认的调用当场裁决——沙箱兜得住的放行；人工门、托管基线、hook 或用户规则要求确认的、文件工具越出工作区的、高危命令、不在沙箱里运行的工具，以及读过不可信内容之后的外部操作、不透明命令、改会被工具自动执行的文件，一律拒绝，拒绝原因回给模型。每次裁决都记入审批记录（`decided_by = policy:autonomous`），审批页有「全自主裁决」一栏。只在系统沙箱实际生效时可用：沙箱关闭或探测失败时命令行退出码 2，控制台不可选，已是全自主的会话不开跑、不续跑，崩溃后不自动继续。项目配置选不了这个模式。预算、Stop 验收、暂停续跑、取消、子代理照常可用。
- 工作台文件树显示 git 状态：有未提交改动的文件带字母标记，所在目录带圆点。取状态时先清空项目 `.git/config` 里定义的过滤器，不执行仓库配置里的命令。`.git/` 默认不列，右键菜单里可以打开。
- 会话检查器的“历史”页标出每条工作区快照是哪个会话留下的（本会话、子代理、另一会话或手动修改），可以只看本会话的。

### 修复

- 浏览器后退或前进时，打开着的对话框随旧页面一起关闭，不再盖住新页面。
- 侧栏会话列表如实显示等待审批、已暂停等状态，颜色和运行记录页一致；以前只要有活动运行就显示“运行中”。当前会话的状态一变就刷新，不用等轮询；在审批页批准或拒绝后，侧栏会一直刷新到那次运行结束。
- 工作台编辑区分栏变窄时，工具栏按钮只留图标，不再溢出到相邻一栏。
- 非 Mac 平台的快捷键统一写成 `Ctrl+Shift+F` 这种形式，不再出现 `Ctrl⇧E`、`CtrlL`。
- 手机上：工具页的工具名不再从中间断开，筛选框单独占一行；进入工作台时文件树先收起，打开文件后自动收起；触屏设备不显示快捷键提示。
- 令牌错误页给出的令牌文件路径跟随 `FLYWHL_HOME`。
- 无障碍：品牌链接和命令面板按钮的名称包含可见文字；段落里的链接常显下划线；工作台面板的 tablist 里只放标签；编辑器标签不再嵌套关闭按钮，名称包含可见的目录；代码块可以用键盘滚动。

## [0.4.0] - 2026-12-03

次版本，主线是把控制台变成能干活的工作台：多个项目的文件树、编辑器和集成终端放进一页，全部配置可以在页面上改并热更新。另外新增长期记忆、技能与插件，其中插件与市场是实验性的。

安全上有三处修复在 0.3.x 上同样存在，建议升级：随仓库提交的影子仓库能让打快照的 git 在沙箱外执行命令；原子写的临时文件名固定，可以被软链接引到项目外；macOS 上用变体字符能绕过凭证档。细节见下面的“安全”。

从 0.3.x 升级，先看下面的“行为变化”。最容易碰到的有三条：hook 的事件名拼错现在在加载配置时报错；写 `~/.flywhl/skills`、`commands`、`plugins`，或者用 bash 写项目的 `.claude/`，要当场确认；模型结束回合却没有正文时，运行不再记成 `completed`。集成终端和递归文件监听要装可选依赖：`pip install 'flywhl-harness[ide]'`。0.4.0 发布后，0.3.x 不再提供修复。

### 行为变化

**模型结束回合时没有正文，不再记成 `completed`。** 最后一条回复只有思考（或者是空的），也没有工具调用时，
Loop 先以 system-reminder 追问一次，要求用正文说明结果或卡在哪一步，并告诉模型那段思考不会保留。
追问后仍然没有正文，Run 以 `incomplete` 结束，同时发一条 `empty_reply` 警告。追问发生在 Stop 验收之前，
Stop hook 和验收命令只看追问之后的回复。每个 Run 最多追问一次，和输出被截断时的续写分开计数。

以前这种回复直接按自然完成收尾，用户看到的最后一句是更早一轮的话，拿不到“为什么没做”的说明。
0.3.0 发版前的基准回归里出现过一次：命令被出站白名单拦下后，模型想了一段就结束了回合。

**hook 的事件名拼错、命令为空时，加载配置直接报错。** 以前 `event = "pre_tool_us"` 照常加载，hook 永远不触发：守卫型 hook 等于没装。事件名只认 `session_start`、`user_prompt_submit`、`pre_tool_use`、`post_tool_use`、`stop`、`subagent_stop`、`pre_compact`、`run_end`。

**技能清单移出项目指令，变成独立的前缀消息。** 新会话里，技能清单排在项目指令之后、记忆快照之前，按会话冻结；
会话中途新增、修改的技能以一条变化提醒送达。技能与记忆的变化提醒都排在这次输入的前面，人的输入仍是模型最后看到的一条；
输入被 UserPromptSubmit hook 拦下时提醒照样写进历史，以后不会漏掉。

**写 `~/.flywhl/skills`、`commands`、`plugins` 要人当场确认，bash 写项目的 `.claude/` 或 `SKILL.md` 要确认。**
写进去的内容以后每个会话都会读到，用户技能还能预授权。bypass 模式也一样；`auto_approve` 规则和 `--approve-outside` 不放行。

### 新增

**长期记忆。** 跨会话记住用户的偏好与纠正（所有项目共用）和项目里不显而易见的事实（按项目），设计见文档“31 长期记忆与短期记忆”。

- 存在 `~/.flywhl/memory/`，一条一个 Markdown 文件；用户指令写在 `~/.flywhl/AGENTS.md`。重装、升级、删掉项目的 `.flywhl/`、`git clean -fdx` 都碰不到。同一仓库的各个 worktree 共用一份项目记忆。
- 会话第一次运行时拍一份快照，排在项目指令之后。之后只在压缩后、有记忆被删除、用户指令或信任状态变了时重拍；别处新增的记忆以追加消息送达，前缀缓存不被打碎。快照预算按模型窗口缩放。
- 模型用 `memory` 工具（`list` / `view` / `save` / `delete`）读写：
  - 项目范围新建、改本会话自己写的，在 default 模式下自动放行；
  - 写用户范围、删除、覆盖别的会话或你写的、会话读过不可信内容后的写入，一律要你当场确认，bypass 也一样；plan 模式下拒绝写入。
  - 偏好要附用户原话；密钥和凭证写不进去。
  - 记忆目录按凭证级保护：文件工具、bash 都碰不到。
- 控制台「记忆」页（`#/memory`）：编辑用户指令；查看、编辑、新建、删除（可撤销）记忆；回收站 30 天；仓库搬家后认领旧记忆。
- CLI：`flywhl memory list | show | path | rm | export | projects | adopt`。
- 导出轨迹默认不带记忆正文，`flywhl trace --include-memory` 才带；回放不读写真实的记忆目录。
- 配置 `[memory]`：`enabled`、`auto_save`、`user_instructions`、`dir`。项目的 `flywhl.toml` 只能写 `auto_save = false`。

**技能与插件。** 格式与 Claude Code 的技能（Agent Skills）、插件、插件市场兼容，设计见文档“32 技能与插件”。
其中插件与市场是**实验性**功能：清单的兼容范围、`flywhl plugin` 的命令、`skills.plugins` 与 `skills.plugin_network`、控制台的插件与市场接口，后续版本里可能调整。

- 技能来源：用户（`~/.flywhl/skills`、`~/.flywhl/commands`）、额外目录（`skills.extra_dirs`）、项目（`.claude/skills`、`.claude/commands` 等）、插件（`插件:名字`）。同名时用户优先；仓库里的技能跟随工作区信任。
- 模型用 `skill` 工具按需加载正文与支持文件；用户在控制台或 CLI 输入 `/名字 参数` 直接调用。加载过的技能不被上下文清理清掉，压缩后保留原文节选。
- `allowed-tools` 只收 `Bash(具体命令)` 与工作区内的 `Write` / `Edit`，到下一条人的输入为止；仓库里的技能和额外目录里的永远不预授权。`disallowed-tools` 任何来源都生效。
- 插件（实验性）：装上不启用，启用就是看过确认页并回传它的摘要；更新后摘要变了进入待确认；停用立即生效。支持技能、命令、Claude Code 写法的 command 型 hook、stdio 的 MCP 服务器，hook 与 MCP 在系统沙箱里运行、默认禁网（`skills.plugin_network` 点名放行）。
- 市场（实验性）：本地目录、GitHub、https git；`local`、`official`、`anthropic*`、`claude-*` 只留给 GitHub 上 `anthropics/*` 的市场。
- 控制台「技能」页（技能、插件、市场三个标签）；CLI `flywhl skills list | show | path`、`flywhl plugin …`、`flywhl plugin marketplace …`。
- 配置 `[skills]`：`project`、`extra_dirs`、`disabled`、`ignore_hooks`、`plugins`、`plugin_network`。项目的 `flywhl.toml` 只能写 `project = false`。

**压缩前转存提醒。** 水位到压缩阈值的 85% 时提醒一次：先把用户说过的长期偏好、项目事实存进长期记忆。存不了时不提醒，包括子代理、plan 模式、关了自动保存、带污点又无人值守。提醒和压缩撞在同一轮时，压缩推迟一轮。
压缩摘要里列出本段写入过的记忆；读过、改过的文件清单分别只保留最近 50、200 个。

**控制台配置页（`#/config`）：全部配置项可以在页面上改，保存后热更新。** 只写用户配置 `~/.flywhl/config.toml`。

- 93 项配置按组列出，每项给出说明、生效值和来源（默认、用户配置、项目配置、环境变量、命令行），被更高一层覆盖时标出这里的修改不生效。
- 保存后每个已打开的项目按新配置重建，空闲的立即替换，有运行中任务的等它结束再换；重建失败保留旧的并显示原因。别处改了配置文件或密钥时同样自动应用。项目的 `flywhl.toml` 不自动监听，改了之后在页面上点“重新应用”。
- 供应商、模型、服务地址可以先“测试连接”再保存。密钥按环境变量名存进 `~/.flywhl/secrets.toml`（0600），环境变量优先，只写不读，不写进进程环境。
- 放宽限制的改动逐条列出，确认后才保存或测试；`--expose` 而没开终端时不能放宽，`--no-token` 时只能查看。保存按标准格式重写文件，注释不保留，原文件留在 `config.toml.bak`。

**控制台工作台（`#/ide`）。** 文件树、编辑器、集成终端和当前项目的会话面板放在一页里，可以在多个项目之间切换。

- 多项目：登记其他目录，每个项目有自己的 `.flywhl/`，按需打开，同时最多 8 个，闲置的按最近最少使用关闭（运行中的在安全点暂停）。
  `/`、家目录、`~/.flywhl` 和会与别的项目共用数据目录的目录拒绝登记；新项目默认不信任；有运行或打开着终端的项目不能移除。
  项目清单在 `~/.flywhl/projects.json`。
- 文件：树遵循 `.gitignore`，`.git/` 和 `.flywhl/` 只读（`config.toml`、`skills/` 除外）；敏感文件分两档，凭据类打不开，`.env` 类确认后才显示，
  都不进搜索、快速打开和 zip 下载。保存带 ETag 校验，冲突时三方合并；5MB 以上只读分段显示；删除进 `.flywhl/trash/`（7 天、2GB），可撤销；
  手动保存打快照（30 秒内合并），编辑器里可以和任意快照对比；上传单文件 8MB。
  页面先读内容、后订阅变更，订阅生效后会把刚打开的目录和文件再核对一遍，这段时间里磁盘上的改动不会漏。
- 集成终端：最多 10 个、每个标签最多两栏，刷新页面后终端、标签和分栏都还在。终端是登录 shell，不在 bash 工具的沙箱里，任何代理工具都碰不到它。
- 会话联动：`@` 补全文件路径（只插入路径，不注入内容）；编辑器选区发到输入框；代理写文件时树和标签实时标出；工具卡片可以在编辑器里对比快照，
  bash 卡片可以确认后粘贴到终端（不回车，拒绝多行、控制字符和不可见字符，非 ASCII 字符按码位列出）。
- 快照回滚的确认框先列出会覆盖、删除、恢复的文件，标出快照之后手动改过的。

**可选依赖 `[ide]`**（`watchfiles`、`websockets`）：集成终端和递归文件监听要用它。没装时其他功能照常，文件变化改为轮询，终端面板提示安装命令。

**`flywhl serve --terminal`。** 回环地址加令牌时终端默认开启；`--expose` 时默认关闭，加 `--terminal` 才开，启动时警告；
`--no-token --terminal` 拒绝启动（退出码 2）。终端的 WebSocket 只接受同源页面和白名单主机，令牌只认 Cookie 和 `Authorization` 头，不认查询串。

**`scripts/e2e_docker.sh`：工作台的浏览器端到端测试。** 在一次性的 Playwright 容器里跑编辑保存、刚打开时的磁盘改动、冲突合并、删除撤销、终端哨兵五条路径，
不挂载宿主目录，根分区可用空间不到 20GB 时直接退出。默认的 `pytest` 用 `-m 'not live and not e2e'` 排除它们。

### 安全

- **随仓库提交的 `.flywhl/shadow.git` 不再沿用。** 仓库可以带一个配置了 clean 过滤器的影子仓库，harness 打快照时的 `git add -A`
  就会在沙箱外执行它写的命令。现在每次调用 git 之前核对：config 只许有 `git init` 写的键，不许有 `commondir`、`config.worktree`、
  `info/attributes`、`objects/info/alternates`，目录和 config 不能是软链接。不符合就原样挪到 `shadow.git.untrusted-<时间>`，
  再新建一个；挪开的那份里的快照不能再回滚，确认没用后可以自己删掉。
- **原子写的临时文件不再是固定名字。** 以前是 `.<文件名>.flywhl-tmp`，预先放一个同名软链接，write、edit 工具或控制台保存就会写到
  链接指向的位置。现在名字带随机段，用 `O_EXCL | O_NOFOLLOW` 新建。
- **凭证档和 `.git`、`.flywhl` 保护区按 Unicode 大小写折叠判定。** macOS 的文件系统把 `ſ` 当 `s`、`ß` 当 `ss`，
  `id_rſa`、`.awſ/credentials` 打开的就是凭证文件，以前只做 `.lower()` 拦不住。
- **会话库在工作区里时，只认工作区在本项目里的会话。** 会话库可能是随仓库提交进来的，里面的会话能把工作区写成任意路径。
  快照列表、回滚预览和回滚之外，新 Run、恢复、重试和回放也拒绝这类会话（控制台返回 409），恢复时不自动继续它们中断的运行。
  `.flywhl` 是指向项目外的软链接时同样算在工作区里。`data_dir` 在工作区外（共用数据目录）时不受影响。
- **认出随仓库带进来的会话库。** 数据目录在项目里时，检查 `.flywhl/` 里有没有被 git 跟踪的文件（`config.toml`、`skills/`、
  `.gitignore` 除外），以及 `harness.db` 是不是本机建的：新建的库带一条来源记录，用 flywhl 用户目录里的 `origin-key.json` 签名。
  有问题时，控制台的项目卡片和切换器标出来，`flywhl serve`、`run`、`chat` 启动时在终端提示，两处都给出隔离办法（停服务、
  把会话库改名挪开、`git rm --cached` 取消跟踪、重启新建）；中断的运行不自动继续。只提示，不删除、不移动任何文件。
  升级前就有、没被跟踪的会话库，第一次检查时按本机建的处理。
- **整个 `FLYWHL_HOME` 在命令沙箱里只读。** 它一般在工作区之外；落在工作区或临时目录里时（自定义位置、容器），沙箱里的 bash
  以前能改用户配置（里面的 hook 在沙箱外执行）、信任记录，或者留下可信、能预授权的用户技能。现在整个目录只读；
  Linux 上从工作区到它的每一级目录都挂到自己身上，改名再新建一份也不行，还不存在的盖一层只读的空 tmpfs。
  hook、插件各自的状态目录照常可写。
- **hook 与 MCP 服务器的沙箱状态目录换不成符号链接。** 以前在 macOS 上，它们能在沙箱里删掉自己的状态目录
  （`~/.flywhl/sandbox/…`）、换成指向家目录的符号链接，下一次启动时沙箱放行的就是家目录。现在目录本身删不掉、
  换不了；启动前查到它（或上一级）是符号链接时拒绝执行，提示删掉链接。
- **插件的 hook 只能收紧。** PreToolUse 的插件 hook 出错按拒绝处理，`allow` 当作不干预；审批人改过参数后，插件 hook 再改写要重新申请。
  控制台 safe 策略下，停用、卸载带 hook 的插件算放宽。插件停用后，它的技能装上的放行立即失效。
- **市场条目只能指向公网。** 解析到回环、私网、保留地址的拒绝，并钉住解析结果防 DNS 重绑定（需要 git ≥ 2.37）；git 拉取不读全局配置、
  不跑 hook、不检出链接，链接与子模块拒绝。保留名的市场只能按分支、标签取，不能按提交号或 `pull/…`。
- 控制台保存的密钥文件 `secrets.toml` 和它的临时文件列入凭据清单，`FLYWHL_HOME` 指到别处时同样生效：文件工具读写一律拒绝，开着命令沙箱时 bash 也读不到。配置接口返回前打码，除了键名像密钥的值，`--token` 一类参数后面的值、地址里的 `user:pass@`、放宽项和校验错误里出现的原值也换成占位符。设置页上的 hook 命令和验收命令同样打码。

## [0.3.0] - 2026-11-19

次版本，主线是让不可信仓库跑得更放心：工作区默认不信任，沙箱的只读保护和出站判定补上了缺口，`flywhl serve` 收紧了网络暴露，会话库默认按断电耐久落盘。另外新增默认关闭的联网工具，以及无人值守时放行写明命令的 `--approve-outside`。

从 0.2.x 升级，先看下面的“行为变化”。最容易碰到的有三条：第一次在某个目录运行会多问一句是否信任；监听非回环地址要加 `--expose`；`network_allow` 里写成 IP 的条目可能在加载配置时报错。0.3.0 发布后，0.2.x 不再提供修复。

### 行为变化

**沙箱的只读保护补上了几处缺口，项目配置也不能放开沙箱网络。**

| 你会看到 | 原因 | 怎么处理 |
|---|---|---|
| 项目 `flywhl.toml` 里的 `sandbox_network = "allow"` 不生效，单条 hook、MCP 服务器写的也一样 | 放开网络和关沙箱同等对待，信任项目配置也不行 | 写进用户配置或 `-c` 文件，或启动时加 `--network allow`；只要几个主机时用 `network_allow` |
| 沙箱里写不了 `.git/commondir`、`.git/config.worktree`、`.git/worktrees`，Linux 上新建的会被 harness 随时删掉；macOS 上改不了工作区和上级目录的名字 | 前者决定 git 去哪读配置，写得了就绕过了 `.git/config` 的只读；后者让写死路径的只读规则失效 | 这些操作放到沙箱外做 |
| linked worktree 里沙箱内的命令改不了 `.git` 文件；`.git` 没有 `hooks` 时写不进去 | 这两处都会让内容之后在沙箱外执行 | 走 `outside_sandbox`，或者自己在终端里改 |

**人批准过的沙箱外命令保留 `SSH_AUTH_SOCK`。** 这个变量名含 AUTH，以前和密钥一起剥离，靠它找 ssh-agent 的 `git push` 用 `outside_sandbox` 也 push 不了。`--approve-outside` 提前放行的命令同样保留，无人值守的发布也能用 ssh-agent 推送。只改这一条路径：沙箱里的 bash、关掉沙箱时的 bash、hook、MCP 服务器都不变，`GH_TOKEN`、`*_API_KEY` 在沙箱外也继续剥离。

**工作区默认不信任，项目指令文件不再是系统提示词的一部分。** `AGENTS.md`、`CLAUDE.md`、技能清单放进一条带来源和信任标注的独立消息。
工作区没信任过时，这些文件标注为不可信，读到的工作区内容算污点，之后的写操作和外部操作要人确认。

| 你会看到 | 原因 | 怎么处理 |
|---|---|---|
| 第一次在某个目录运行 `flywhl run`、`chat`、`serve` 时多问一句 | 要确认工作区里的文件是不是自己人写的 | 回答 `y`，或加 `--trust`。记录在 `~/.flywhl/trusted.json`，按 git 仓库根算 |
| 没信任的工作区里，`allow` 规则、会话授权、`accept_edits` 不再自动放行写操作 | 读过工作区文件之后会话带污点，`allow` 升级为 `ask` | 信任这个工作区 |
| `--json`、管道运行时，读过文件之后 `allow` 规则放行的写操作被拒绝 | 非交互运行不会自动信任 | 加 `--trust`；只跑自己代码的 CI 可以在用户配置或 `-c` 文件里写 `trust_workspace = true` |
| 子代理在污点会话里写文件要确认 | 子代理开局继承父代理的污点 | 同上 |

项目配置里的 `trust_workspace` 一律丢弃。bypass 模式不看污点，行为不变。已有会话的系统提示词是冻结的，继续用旧内容。

**`flywhl serve` 收紧了网络暴露。** 以前监听 `0.0.0.0`、`::` 时 Host 白名单被关掉，DNS 重绑定的防线随之消失，只剩共享令牌。现在白名单始终生效，监听非回环地址也要明确声明。

| 你会看到 | 原因 | 怎么处理 |
|---|---|---|
| `--host 0.0.0.0` 或别的非回环地址退出码 2 | 控制台能批准命令、切换权限，暴露到网络要明确声明 | 加 `--expose`。回环地址不需要 |
| 监听 `0.0.0.0`、`::` 时从别的机器打开返回 403 | 白名单只有回环地址和 `--allow-host` 写的 | 加 `--allow-host <主机名或IP>`。没写时启动会提示。监听具体的 IP 时这个 IP 自动进白名单 |
| 监听 `0.0.0.0`、`::` 时打印的链接变成 `http://127.0.0.1:…`、`http://[::1]:…` | 通配地址不在白名单里，原样打印的链接打开就是 403 | 从别的机器打开时换成 `--allow-host` 写的地址 |
| `--allow-host '*'` 退出码 2，`create_app(allowed_hosts=["*"])` 抛 `ValueError` | 白名单不能关闭 | 写出具体的主机名或 IP |
| 非回环地址上 `--token` 不足 16 个字符时退出码 2 | 网络上的其他机器能反复试，短令牌挡不住 | 换长令牌，或者不写 `--token`，用自动生成的 |
| `--no-token` 退出码 2，提示命令连得到控制台端口 | 不带令牌时，连得到这个端口的命令能调用审批接口，批准自己的人工门 | 去掉 `--no-token`，或者收紧提示里列出的沙箱设置 |
| `/api/settings` 的 `access` 里没有 `any_host` 了 | 这个状态不再存在 | 读这个字段的脚本去掉它 |

“连得到控制台端口”指全局沙箱档位 off、全局 `sandbox_network = "allow"`、`allowlist` 放行了回环地址上的这个端口，以及单条 hook、MCP 服务器自己的同类设置。配置了沙箱但这台机器用不了时命令不会执行，不算连得到。

**English summary.** `flywhl serve` no longer disables the Host allowlist on `0.0.0.0` and `::`, and `*` is refused by both `--allow-host` and `create_app`. Listening on a non-loopback address now requires `--expose` plus a token, and a manual `--token` there needs at least 16 characters. A wildcard listen trusts only loopback names and `--allow-host` entries, so remote browsers get 403 until you add the address, and the printed link uses a loopback address. `--no-token` is refused when commands the agent runs can reach the console port, because they could otherwise approve their own human gate: sandbox off, `sandbox_network = "allow"`, or an allowlist rule for that loopback port, globally or on a single hook or MCP server. `access.any_host` is gone from `/api/settings`.

**会话库默认按断电耐久落盘。** 新配置项 `durability` 默认 `full`：`synchronous=FULL`，加上 `fullfsync` 和 `checkpoint_fullfsync`。
之前是 `NORMAL`，断电可能丢掉最后几次提交，其中可能有执行前写的工具 intent，恢复时看不到记录，非幂等调用会再执行一次。
保证只覆盖会话库，影子 git 和工作区文件不在内。

代价是提交变慢，而提交在事件循环线程上执行。在一台 Apple M5 Pro 的内置 SSD 上，提交 p50 从约 0.05ms 变成约 4ms。
单个会话按快模型的速度输出时每轮慢 0～15%，4 个会话并发时每轮慢 0.7～1.1 倍，机器负载越高越慢，事件循环最长卡过将近 1 秒。
数字只代表那台机器的那种磁盘，见[压测记录](https://github.com/flywhlway/flywhl-harness/blob/main/docs/quality-audit/evidence/sqlite-durability-2026-11-06.md)。

要回到之前的行为，写 `durability = "normal"`。它放宽了保证，写在项目配置里要先信任才生效。取值写错时加载就报错。

**出站白名单里写成 IP 的条目，连不到的地址加载配置时就报错。**

| 你会看到 | 原因 | 怎么处理 |
|---|---|---|
| 报“出站白名单条目连不到：… 是回环、链路本地、保留或云元数据地址” | 代理从来不放行这些地址。以前规则写成 IP 时字面相同就放行（见“修复”），现在和域名规则走同一个判定，加载时说清楚 | `network_allow` 里连本机端口写 `localhost:端口`。`127.0.0.2` 这类回环别名、`169.254.x.y` 的链路本地设备没有放行写法，确实要连只能 `sandbox_network = "allow"`；`web.fetch_allow` 只放公网地址 |
| 报“像 IP 地址，但不是标准的点分十进制” | `127.1`、`0x7f.0.0.1`、`2130706433` 连接时会被解析成别的地址，规则和实际连到的地方对不上 | 写成 `10.0.0.5` 这样的标准写法 |

全局 `permissions.network_allow`、单条 hook 和 MCP 服务器的 `network_allow`、`web.fetch_allow` 都这样校验。

**English summary.** IP-literal entries in `network_allow` and `web.fetch_allow` that the egress check never connects to (`0.0.0.0`, loopback addresses other than `127.0.0.1`, link-local, reserved, multicast and cloud metadata addresses) now fail when the config loads, and so do non-canonical IPv4 forms such as `127.1` or `0x7f.0.0.1`. Use `localhost:PORT` for local ports; loopback aliases and link-local devices can only be reached with `sandbox_network = "allow"`.

**命令的某个参数整条就是灾难性命令时，任何模式都拒绝，bypass 也一样。**

| 你会看到 | 原因 | 怎么处理 |
|---|---|---|
| `python3 tool.py 'rm -rf ~'`、`make 'rm -rf ~'` 被拒绝 | 可写或未知的命令可能把参数交给 shell 执行（`script -c`、`flock f -c` 就是这样），静态看不出它会不会执行 | 参数里不写整条删除命令；确实要传，改从文件读 |

只影响判成可写或未知的命令。`echo`、`git commit -m`、`gh … --body` 这类认得的命令不受影响。

**English summary.** When one argument of a writing or unknown command is itself a whole catastrophic command (`python3 tool.py 'rm -rf ~'`), the call is refused in every mode, bypass included, because such commands may hand the argument to a shell (`script -c`, `flock f -c`). Known commands such as `echo`, `git commit -m` and `gh … --body` are not affected.

**bash 的 `post_tool_use` hook 收到完整输出。** 以前收到的是截断后的结尾（最多 400 行 / 30KB），现在保尾截断和存句柄都排在 hook 之后，hook 输入的 `details` 里也不再有 `full_output_ref`。完整输出没有上限，命令打出几十 MB 时 hook 的输入也是几十 MB，默认 10 秒的 `timeout` 可能不够：超时的 fail-open hook 被忽略，fail-closed 的 hook 把结果换成占位文字。脱敏 hook 请写 `fail_closed`，并按可能的输出规模调大 `timeout`。

**Anthropic provider 不再发送 `temperature`。** 以前只在开着 thinking 时不发。用非思考模型或关掉 `thinking` 时，它会传给 SDK，anthropic 2.x 直接抛 `TypeError`，Run 以失败结束。升级 SDK 之前就有这个问题。
现在一律不发。DeepSeek、OpenAI 兼容等其他供应商照常发送。

| 你会看到 | 原因 | 怎么处理 |
|---|---|---|
| 配了 `temperature` 的 Run，第一次调用 Anthropic 时多一条 warn 级 `notice`（`code=temperature_ignored`），一个 Run 只有一条 | Anthropic API 版本 `2026-10-21` 对所有模型都用 400 拒绝 `temperature`、`top_p`、`top_k`，SDK 2.x 的 `messages.create()` 也删掉了这几个参数 | 只用 Anthropic 时删掉 `temperature`，提示随之消失。降级链里还有别家时可以留着，对别家照常生效 |

项目登记的 Claude 模型本来就不接受非默认的采样值，输出不受影响。自己配置的旧模型（如 Claude Sonnet 4.6）调低 `temperature` 的效果没有了，也没有替代参数。

**English summary.** The Anthropic provider no longer sends `temperature`. API version `2026-10-21` rejects `temperature`, `top_p` and `top_k` on every model with a 400, and anthropic SDK 2.x removed them from `messages.create()`, so a configured `temperature` with a non-thinking model (or with `thinking` off) used to fail the run with a `TypeError`. The request now goes out without it, and each run emits one warn-level `notice` with `code=temperature_ignored`. DeepSeek and other OpenAI-compatible providers still send it. Remove `temperature` if Anthropic is your only provider; keep it if a fallback provider uses it.

### 新增

**联网工具 `web_search` 与 `web_fetch`，默认关闭。** 在用户配置里写 `[web] enabled = true` 后，每个会话在开工前选“关闭 / 仅搜索 / 搜索并读取”，
开工后只能收紧，新会话默认关闭。没开联网的会话，工具名单和请求与以前逐字节相同。

- 搜索默认用 DeepSeek Search（与模型共用 `DEEPSEEK_API_KEY`），可以按顺序加博查、自建 SearXNG 做故障转移；读取默认用 DeepSeek Fetch，
  也可以 `fetch_backend = "direct"` 从本机直连。
- 读取范围 `fetch_scope` 默认 `ask`：用户给过的、搜索结果里出现过的网址直接读，其他网址要确认。按完整网址比对，查询串一个字符都不动；
  只有顺序翻页例外：出现过的网址只换页码参数（`page`、`pageIndex`、`offset` 这类）的取值，或者原来没有页码、在末尾加一个，
  而且正好是已读页的下一页，也算出现过。读取失败的页、同一批并行调用里先放行的页也算已读。
  跳页、往回翻、重读、换参数名都要确认，其余参数的顺序和写法不能变。
  `--yes` 和完全放行模式只在会话还没读过不可信内容时替你确认，读过之后没出现过的网址直接拒绝并提示先搜索，不会停下来等人；用户自己写的 `ask` 规则照旧问人。
  查询词和网址里带像密钥的内容（不分大小写）直接拒绝。
- 所有联网请求走同一个出站入口：只允许 https，只放行公网地址，连接钉在核过的 IP 上，重定向逐跳重新核验，不收发 Cookie。
- 结果按不可信内容处理，第一次出现即置污点。次数受 `max_searches_per_run`（默认 60）、`max_fetches_per_run`（默认 30）限制，费用计入 `max_cost_usd` 并单列为 `tool_cost_usd`。
- 项目配置里的 `[web]` 只能收紧；后端、端点、密钥变量名、`fetch_allow` 只认用户配置，不出现在 `/api` 接口、事件和日志里。
- 时间线显示来源卡片；回答里的 `[n]` 变成链接，多次搜索编号重复时按回答在同一段里写出的网址认定，对不上的不链；运行结束卡片单列联网费用；设置页并列显示命令沙箱的网络设置和联网工具。
- `[web] native = true`：主模型是 Anthropic 官方 API 的 `claude-` 系列时，改用供应商自带的搜索，次数、费用、来源照样记账。
  DeepSeek 的 Anthropic 兼容端点与百炼 `enable_search` 还没确认能与函数工具同时使用，暂不启用。
- 回放用录制的联网结果；反事实分叉默认不联网。OTel span 带上联网后端、条数、读取的主机与状态码，不带查询词与正文。
- `.env` 白名单加入 `BOCHA_API_KEY`。`bench/web_eval.py` 用 10 道时效性问题量“带可打开来源的回答占比”、平均搜索次数与平均花费。

**`flywhl run --approve-outside '模式'`：无人值守时放行写明的沙箱外命令。** 只有命令行能写，只在无人值守时生效，只管 bash。必须写具体的命令，`*`、路径、解释器都拒绝；复合命令每段都要匹配，有污点、高危、重定向到文件、实际程序不在命令文本里的照样拒绝。每次放行在 `approvals` 表和事件流里各留一条记录。

- `scripts/durability_bench.py`：用 mock 模型跑真实的 Agent 循环，比较两种落盘强度的提交耗时、事件循环延迟和吞吐。

### 安全

命令分析不是安全边界，系统沙箱才是。下面这些判定偏松的问题已修：

- 判成只读的：here-document 结束符里的续行（`EO\⏎F` 就是 `EOF`，后面的行是真命令）、`ps` 的值紧贴在字母后面、`printf -vPATH`、`awk` 的 `|&` 和 `getline <` 读工作区外文件。
- 脚本经标准输入进 shell：here-string、here-document 正文、管道前 `echo`、`printf` 的文本现在递归分析，`sh -` 同样算从标准输入读。
- 包装命令：`env -S`、`env -vS`、`env -C/` 接着解包；`ionice -t` 不带值；`mapfile -C`、`less +!` 的命令递归分析；shell 名单补上 ash、mksh、fish、csh、tcsh。
- 灾难性命令的写法：`$'rm\x00junk'`、`find -f ~ -delete`、`-exec` 的全部起点、`{r..r..1}m`、未赋值的 `A+=/usr`、`export -n`、`tee`/`cp`/`mv` 写块设备、改了名字的 fork 炸弹。
- `sed`、`awk`：程序来源取全（`-e`、`--expression`、`--source`、长选项缩写），`sed` 的程序按语法解析，地址和 `s` 的分隔符不再被误认成命令；`e` 的内容递归分析，认不出的程序判 `external`。程序写在引号里时不做花括号展开，没加引号时照样展开（`awk {-f,x.awk} f` 就是 `awk -f x.awk f`）；分词后分不出是哪种，两种读法取更严的，所以花括号里带逗号的 sed 块（`sed '1,3{s/a,b/c/}'`）要人确认。awk 程序被切碎时，执行命令、改写 ARGV、`getline` 读文件的检查都查全部位置参数。
- `sed`、`awk` 程序词的定位不再依赖花括号展开前的位置：命令名、包装命令的参数或命令名本身带花括号、命令名来自变量时，引号里的程序以前只剩照常展开那份、被切碎后丢了结论。现在对命令词之后每个含花括号的词都枚举“展开 / 不展开”两种读法、所有组合取更严的，前缀里的花括号绕不过程序解析；含花括号的词太多、组合穷举不过来时，只有这段可能是 `sed`/`awk`（程序会被花括号切碎）才按 `external` 兜底（默认模式要人确认），普通命令照常全部展开、级别不变，不会因为花括号多就被挡。
- `sh -c 脚本 名字 参数`：脚本后面的词代入 `$0`、`$1` 再分析，`--command=` 的脚本也能取到。长选项只有 bash 的 `--rcfile`、`--init-file` 等少数几个带值，`sh --rcfile x.sh -c ls` 执行的是 x.sh（dash、ash 的长选项都不带值）；sh 也可能是 bash 或 ksh，几种读法都查；bash 开头的单横线长选项（`-rcfile`）按长选项算；`bash --rcfile x.sh -ic` 先执行 x.sh，判 `external`，rc 文件是标准输入时分析它的内容；bash、dash 里 `-o` 在选项簇中间（`bash -oc posix …`）也从后面的参数取值，zsh、ksh 里簇中 `o` 后面的部分就是值；zsh 的 `-O` 是开关。
- 只读命令的短选项紧贴工作区外路径时过边界（`date -f/etc/passwd`）；`$'\x{72}m'`、前置的 `D+=/` 按 bash 的语义解开。
- `git clean` 的选项簇和缩写（`-dfx`、`--force`）、`-i`、`--no-dry-run` 判高危，`-n` 空跑不算。
- `require_pinned`：40 位提交号只有写在 git 地址上才算锁住版本，普通 URL 的 `#片段`、npm dist-tag 不算。

工具结果和子进程环境里的敏感信息：

- bash 长输出存成句柄的完整输出，现在同样经过 `post_tool_use` hook 的脱敏，见“行为变化”。
- 崩溃恢复时对账补出来的结果，现在和执行出来的结果一样经过 `post_tool_use` hook、`<system-reminder>` 转义、大结果外置和污点标记。
- `GIT_CONFIG_KEY_<n>` / `GIT_CONFIG_VALUE_<n>` 传进来的 `http.extraHeader`（包括 `http.<url>.extraHeader`）现在从 bash、hook、MCP 的子进程环境里剥离，其余配置重新连续编号。
- `GIT_CONFIG_PARAMETERS`（`git -c` 传给子进程的配置）现在逐条检查，带凭证的条目去掉，其余原样保留；git 认不出的格式整个去掉。
- 两条通道里都按条目剥离的 git 配置：`http[.<url>].extraHeader`、`sendemail[.<身份>].smtpPass`、`imap.pass`、除了空值和只写助手名字以外的 `credential[.<url>].helper`，以及键里任意位置或值开头是带口令网址的条目。

### 修复

**出站白名单里写成 IP 的规则不再绕过地址判定。** 以前规则和解析出的地址字面相同就放行：`network_allow` 写 `169.254.169.254`、`100.100.100.200` 能连到云元数据服务，写 `0.0.0.0:端口`、`127.0.0.2:端口` 能连到本机，这些都是地址判定本来要拒绝的。现在写成 IP 的规则和域名规则走同一个判定，这类条目加载时报错，见“行为变化”。

**`git push --receive-pack`、`--upload-pack`、`--exec`、`ext::` 这类地址不再被 allow 规则覆盖。** 它们指定了要运行的程序，`allow:bash(git push*)` 按文本匹配时看不见，现在按“实际程序不在命令文本里”处理，要人确认。
长选项的缩写（`--rece=x`）、`--repo=ext::x`、`git clone` 的 `-c`、`--config`、`--template`，`git pull` 的 `-s`、`--strategy` 同样处理。

**解析不了的 bash 命令不再被 allow 规则和 `auto_approve` 覆盖，要人确认。** 比如结尾一个反斜杠：解析器放弃，bash 照样执行分号后面的命令。这类命令按读到外部内容算，灾难性命令的判定也会逐段再查一遍。

**`git push` 的合写和缩写不再绕过高危判定。** `-qf`、`--mirror`、`--delete`、`-d`、`--prune`、`:分支` 都算高危，要人确认。

- `AGENTS.md`、`CLAUDE.md`、`SKILL.md` 是符号链接，目标又在进不去的目录里时，会话起不来。现在和其他读不了的项目文件一样跳过。
- 检查器「预算」里的工具调用次数在运行结束后打开页面时一直是 0。现在 Run 结束时把次数写进 `result`，页面先读实时快照，再读 `result` 和每轮的 checkpoint，旧的 Run 也能显示；每批工具执行完会立即下发一次 `usage` 快照，运行中不用等下一次模型回复。
- 检查器概览在失败后发“继续”时显示 1/40 轮、0 token、0 次搜索，看上去前面的工作都没算。“继续”是一次新的运行，预算重新计数，概览只显示了这一次，
  上限还取当前配置而不是那次运行的配置。现在预算一节写明是哪次运行、上限取那次运行开始时的值，会话有多次运行时另列“本会话累计”；
  实时 `usage` 快照只用在它所属的运行上，切换到别的运行不会错用。
- 页面上的确定性回放只比较工具序列和最终答案，上下文指纹对不上时也报“回放一致”。模型输出取自录制，这两项几乎总是相同，这种分叉以前看不出来。现在按后端的 `deterministic` 判定，结果弹出对话框：逐项列出上下文、工具序列、结局、最终答案的比较，两边工具序列并排对照并标出第一处不同，附上分叉点的指纹和最终答案对照，报告可以复制成 JSON。
- 页面上每次回放都会在系统临时目录留下一份工作区副本，没有地方删。现在回放接口用完就删，回放出错时副本也当场删掉；复制工作区挪到线程里，大工作区不再卡住服务。`flywhl replay` 和 `replay_trajectory()` 默认仍保留副本，可以传 `keep_workspace=False`。
- 回放说明里“第 N 次模型调用”从 0 开始数，现在从 1 开始；`divergence.step` 的取值不变。
- DeepSeek 思考型模型的思考把单次输出上限（默认 8192）用完、没有正文也没有工具调用时，这条消息原样落盘，下一次请求发出去是内容为空的 assistant 消息，
  DeepSeek 返回 400 `Invalid assistant message: content or tool_calls must be set`。这个错误不重试，历史里又一直带着它，重试和“继续”都同样失败。
  现在组装请求时跳过只有思考的消息，已经出过这个错的会话点“重试”就能接着跑；Loop 改用“少推演、分步做”的提示让模型重来，
  每次被截断后把本次运行的输出上限提高到 4 倍，不超过模型登记的最大输出和 65536，降级到备用模型时按备用模型的上限收回；连续 3 次仍只有思考，以 `incomplete` 结束。
- bash 长输出保尾截断时，放不下的那一行整行丢掉：结尾几行短输出之前是一行几十 KB 的内容（压缩过的 JSON、没换行的日志）时，模型只看得到结尾那几行。现在保留这一行的结尾部分，前面标 `…`；只有一行、超过 30KB 的输出同样只保留结尾，不再整行放进上下文。

补测试时发现的问题：

- fail-closed 的 `post_tool_use` hook 出错时，工具原文会交给模型：前面 hook 的脱敏结果被丢掉，没脱敏过的原文也不隐藏。现在保留前面的脱敏结果，没有的话换成占位文字；附给模型的原因只写 hook 名和异常类型，异常文本可能带着原文，完整信息只发给人看。
- 旧 Worker 失去租约后，如果在下一次心跳之前跑完，会把新主人的 Run 标成 `completed`，或者把已中断的 Run 标成 `failed`。收尾前现在先核对租约。
- 恢复时对账接口报错、或者重试退避中被取消，已经发出的调用会被记成“未执行”，模型可能照着重试。现在记成“结果未知”。
- `recover` 恢复一个 Run 失败时，这一轮后面的接管全部中断，服务启动时异常会直接抛出。现在跳过这个 Run，记日志，继续接管其余的。
- `recover` 启动 queued 孤儿时没有检查会话是否正忙，两个 Loop 可能同时写一个会话日志。现在等下一轮。
- 接管取消中的 Run 和子 Run 时，待审批没有标记过期。
- `recover` 的返回值包含恢复失败的 Run。
- 取消抢在完成之前到达时，`result` 里的原因仍是自然完成，状态原因写着“发起人：None”。
- `Harness.run()`、`wait()`、`aclose()` 不等 `run_end` hook。CLI 跑完就退出时，命令 hook 可能被半路取消。
- 服务端返回重复的工具调用 id 时，两个调用都会执行，只留下一条结果。现在给重复的调用换一个 id。
- bash 超时或取消时，如果 shell 已经退出，留在后台的进程不会被结束，结果却写着“已终止进程组”。
- `GIT_CONFIG_VALUE_<n>` 的值像带口令的 URL 被剥掉之后，键和计数还在，所有 git 命令都报错退出。现在整对去掉，其余的重新编号。
- 出站代理、MCP 启动失败时，文字为空的异常（比如超时）不显示错误类型。
- Python 3.13 及以上，取消请求先于下一段模型输出到达时，会报 `RuntimeWarning: coroutine method 'asend' ... was never awaited`，取消本身不受影响。现在令牌已取消时，`CancelToken.guard()` 先关掉还没开始等待的对象再抛出。

### 依赖

- 锁文件和 CI 里的 `anthropic` 从 1.13.0 升到 2.8.0，Anthropic provider 在 2.x 上测过。`anthropic` 可选依赖的下限仍是 `>=1.0`，新装会拿到 2.x。2.x 对自定义网关（`ANTHROPIC_BASE_URL`）也用 `Authorization: Bearer` 发 API Key，不再发 `X-Api-Key`，只认后者的网关要相应调整。
- 锁文件里的 fastapi 升到 0.162.7，pytest 升到 9.2.0。
- 锁文件里的 `opentelemetry-api` 升到 1.45.2，修复 CVE-2026-126360（特制的 `traceparent` 引起正则回溯）。它经 fastapi 和 anthropic 进入运行依赖，`pyproject.toml` 不锁版本，新装会拿到修复后的版本。
- 工作流里的 `actions/checkout` 升到 v7，并且不再把令牌留在 git 配置里。`download-artifact`、`deploy-pages`、`upload-pages-artifact` 也升了大版本。

## [0.2.1] - 2026-11-06

安全补丁，在不可信仓库上运行 `flywhl` 的用户都应该升级，说明见[安全公告](https://github.com/flywhlway/flywhl-harness/security/advisories/GHSA-7cw9-49p4-27vj)。只改了项目文件这条通道，沙箱和权限规则没有变。

### 安全

**项目文件不能再绕过信任和凭证拒绝。** 项目配置和自动读进上下文的文件，以前都有一条不用确认的路：`AGENTS.md`、`CLAUDE.md`、`SKILL.md` 不经过权限层，做成符号链接时能把项目之外或凭证位置的内容带进模型请求；项目配置能写系统提示词，也能打开用户关掉的加载，都没有告警。

已有会话不会变干净：系统提示词在建会话时冻结，升级后恢复旧会话，里面的内容照样发给模型。在可疑仓库上跑过 0.2.0 的话，换掉可能泄露的密钥，新建会话，并删掉这个工作区的 `.flywhl/harness.db*`（里面的会话会一起删掉）和导出过的轨迹。

### 修复

- 技能的 `SKILL.md`、项目的 `AGENTS.md`、`CLAUDE.md` 是目录、悬空链接、循环链接、管道或读不了时，跳过这个文件，不再让会话起不来。

### 行为变化

| 你会看到 | 原因 | 怎么处理 |
|---|---|---|
| `flywhl.toml` 里的 `system_prompt`、`append_system_prompt` 被忽略，并给出警告 | 这两项是 harness 对模型说的话，要先信任才生效 | 终端里确认，或加 `--trust`；也可以写进用户配置或 `-c` 文件。**CI 这类非交互运行只提示，运行照常继续，退出码还是 0，靠提示词写的约束要自己检查** |
| 启动时警告跳过 `AGENTS.md`、`CLAUDE.md` 或 `SKILL.md` | 这些文件不经过权限层，符号链接指向项目之外或密钥位置时不再读取 | 把内容放回项目里，或改成项目内的链接。`--trust` 不放行这种链接，指向个人规则文件的链接也一样 |
| 不在 git 仓库里时，上层目录的 `AGENTS.md`、`CLAUDE.md` 不再加载，没有告警 | 上层目录不是这个项目的 | 把文件放进工作区。靠 `~/AGENTS.md` 写全局约定的要改掉 |
| 项目配置写 `load_agents_md = true`、`load_skills = true` 不再顶掉用户配置的 `false` | 用户关掉的加载，仓库不能自己打开 | 要打开就改用户配置，或用 `-c` |

## [0.2.0] - 2026-11-05

第一个发布到 PyPI 的版本。v0.1.0 之后的主线是安全边界：系统沙箱从可选原型变成默认开启，命令分析、凭证保护、供应链检查都重做了一轮。

### 行为变化

**bash、命令 hook、stdio MCP 服务器、`verify_command` 默认都在系统沙箱里运行。** macOS 用 `sandbox-exec`，Linux 用 bubblewrap。
命令读不到凭证位置，只能写工作区和临时目录，网络默认是空白名单。

| 你会看到 | 原因 | 怎么处理 |
|---|---|---|
| Linux 上 bash 拒绝执行，提示没有可用的沙箱 | 没装 bubblewrap，或 user namespace 被限制。这时不会退回沙箱外 | 装 bubblewrap；Ubuntu 24.04 可能还要 `sudo sysctl kernel.apparmor_restrict_unprivileged_userns=0`。确实不要沙箱时，在 `~/.flywhl/config.toml` 写 `sandbox = "off"`，或启动时加 `--sandbox off` |
| 配置了 MCP 服务器时 harness 启动失败 | 同上，MCP 服务器不会在沙箱外启动 | 同上 |
| `pip install`、`npm install`、`git clone` 连不上网 | 默认白名单为空，报错里写着被拦的主机 | 启动时加 `--net-allow pypi.org`，或写进 `permissions.network_allow` |
| `git push`（SSH）、`gh`、`kubectl`、`docker` 失败 | 沙箱里没有凭证和本机套接字 | 让模型带 `outside_sandbox: true` 请求，由人确认后在沙箱外执行；或者自己在终端里跑 |
| `git config`、`git remote add`、`git push -u` 失败 | `.git/hooks`、`.git/config` 在沙箱里只读。`git add`、`git commit` 不受影响 | 同上 |
| 项目 `flywhl.toml` 里的 `sandbox = "off"` 不生效 | 关闭沙箱只有三个入口：用户配置、`-c` 指定的文件、`--sandbox off`。信任项目配置也不行 | 改用这三个入口之一 |
| 无人值守时 `write`、`edit` 改 `.git/config`、`.git/hooks`、`flywhl.toml` 被拒绝，`--yes` 也不行；有人看时每次都要确认 | 这些位置在沙箱里只读，文件工具不在沙箱里，放开就能绕过沙箱。没开沙箱时不受影响 | 由人确认，或者自己在终端里改 |
| 写了 `sandbox = "macos"` 或 `"linux"` 的配置连不上网 | 没写 `sandbox_network` 时从 `allow` 变成 `allowlist` | 显式写 `sandbox_network = "allow"`，或把主机加进白名单 |

`outside_sandbox` 是一道独立的人工门：任何模式下都要人确认，`auto_approve`、规则、会话授权都放行不了，无人值守时直接拒绝。
`write`、`edit` 写沙箱里只读的位置走同一道门。

**English summary.** bash, command hooks, stdio MCP servers and `verify_command` now run inside an OS sandbox by default
(`sandbox-exec` on macOS, bubblewrap on Linux). Credentials are unreadable, writes are limited to the workspace and temp directories,
and the network starts as an empty allowlist. If no sandbox is available the harness refuses to run instead of falling back:
install bubblewrap, or opt out with `sandbox = "off"` in `~/.flywhl/config.toml` or `--sandbox off`; project config cannot opt out.
Allow hosts with `--net-allow` or `permissions.network_allow`. Commands that need your credentials (`git push` over SSH, `gh`, `kubectl`)
either go through the human-only `outside_sandbox` gate or run in your own terminal. `.git/hooks` and `.git/config` are read-only inside the
sandbox, so `git config`, `git remote add` and `git push -u` fail there. `write` and `edit` on those paths and on `flywhl.toml` take the same
human-only gate, so unattended runs refuse them, including `--yes`. Configs that set `macos` or `linux` without `sandbox_network`
move from `allow` to `allowlist`.

### 新增

- 系统沙箱：`sandbox = "auto"` 启动时真跑一次探测；Linux bubblewrap 档位；两个平台都有出站白名单，宿主代理按解析结果放行、重写 Host，命令结束时回收后台进程；单条 hook、MCP 服务器可以单独设 `sandbox`、`network_allow`，MCP 还可以设 `sandbox_network`。
- `outside_sandbox`：在沙箱外执行一条命令的人工门。
- 无人值守自动批准：`auto_approve` 配置和 `--approve`。
- 审批疲劳提示：秒批成串、同类操作反复批准时提醒，审批页给出疲劳指标。
- hook 与 MCP 的供应链检查：引用的脚本按内容绑定，经 `npx`、`uvx`、`docker run` 临时拉取的包可以要求锁到确切版本（`require_pinned`）。
- 「环境与安全」页、`flywhl doctor`、启动信息显示实际生效的沙箱档位和网络策略。
- 精简手册、能力清单与质量审计记录。

### 安全

- 命令分析：按 bash 的命令边界切分，堵住换行、注释、保留字绕过；跟踪变量取值与当前目录；展开函数和别名；预算或组合数超限时拒绝，不再放行。
- 凭证保护：匹配不区分大小写；bash 命中凭证位置时任何模式都拒绝；文件工具和 bash 共用一份清单。
- 本机 IPC：钥匙串、剪贴板、`open`、launchd、Unix 套接字不再绕过沙箱。
- 关掉沙箱外的两条通道：影子 git 快照不再替沙箱执行工作区里的配置，回放不再绕过人工门。
- 命令 hook 子进程剥离密钥类环境变量，需要的用 `env`、`pass_env` 显式传入。MCP 服务器自报的注解默认不采信。
- 项目配置不能替人打开自动批准；放行规则按文件实际落点匹配；MCP 服务器与 hook 的放宽类设置按类型严格校验。
- Web 服务：写请求的 Origin 必须与 Host 同主机同端口，查询串里的令牌只在 `/` 兑换。会话库与数据目录只给属主访问。

### 修复

- 演示模型名只走内置演示供应商，不会访问网络。
- 命令行的 `--provider` 优先于 `.env` 和环境变量里自带供应商的模型。
- 窄屏下检查器覆盖层避开页头，可以点遮罩收起。
- 内置提示词不再要求模型用中文回答，改为跟随用户使用的语言。
- 审批时写的拒绝理由改走提醒通道。放在工具结果里时，模型会按“工具结果是数据”的规则不照做，停下来反问。
- 压缩时模型没给出可用的摘要，之前保留的事实不再丢失。调用失败或空回复时退回的确定性摘要不带上一次的内容；模型接着对话往下说时，那句话会被当成摘要存下来。
- OpenRouter 的 `not a valid model ID` 识别为模型不存在，降级链能接手。
- 经 OpenRouter 调 Claude 时打开缓存。之前缓存命中一直是 0。
- `.flywhl/` 里自动放一份 `.gitignore`，忽略会话库、审批记录和快照，`config.toml` 和 `skills/` 仍然可以提交。之前这些文件一直显示为未跟踪，`git add -A` 会把它们带进仓库。
- 命令的环境变量过滤不再删掉 `GIT_AUTHOR_NAME`、`GIT_AUTHOR_EMAIL`、`GIT_AUTHOR_DATE`。它们撞上了 `AUTH` 规则，靠环境变量配身份时提交会报身份未知。
- 确定性回放用录制的压缩摘要、插话、恢复说明和验收结果，同一会话的后续 Run 也能回放。之前真实模型的压缩轨迹必定报分叉，验收失败重试的轨迹会少走几步而查不出来。新增 `replay_trajectory()`，只靠保存的轨迹就能回放。

### 工程

- 新增 `bench/`：公开基准的流水线、30 个任务和方法说明。真实模型只在一次性容器里运行，第一次结果见[基准页](https://flywhlway.github.io/flywhl-harness/benchmark/)。live 夹具可以用 `FLYWHL_LIVE_ARTIFACTS` 导出结果和轨迹。
- 包：`pip install flywhl-harness`、`pipx install flywhl-harness` 可用；sdist 改成白名单；版本号只在 `__init__.py` 写一处。
- 测试统一在系统沙箱里运行，子进程启动前有执行绊线，起因见[事故复盘](https://github.com/flywhlway/flywhl-harness/blob/main/docs/quality-audit/incident-2026-10-31.md)。
- CI：Linux 和 macOS 真跑沙箱用例，沙箱起不来时失败；新增干净安装验收、覆盖率和依赖漏洞报告；推送 `v*` 标签走发布流水线。

## [0.1.0] - 2026-10-16

首个标签。Agent Loop、工具与 MCP、上下文压缩、四层状态模型、检查点与崩溃恢复、取消语义、权限与 Hooks、多 Agent、轨迹回放与评测、Web 控制台和 30 章教程。
