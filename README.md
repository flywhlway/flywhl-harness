# flywhl-harness

[![tests](https://github.com/flywhlway/flywhl-harness/actions/workflows/tests.yml/badge.svg)](https://github.com/flywhlway/flywhl-harness/actions/workflows/tests.yml)
[![PyPI](https://img.shields.io/pypi/v/flywhl-harness)](https://pypi.org/project/flywhl-harness/)

简体中文 | [English](README.en.md)

> **Agent = Model + Harness.** 模型负责“想”，harness 负责其余的一切。

一个用 Python 从零手写的最小 Agent Harness：核心不依赖任何 Agent 框架，约 3.3 万行 Python（其中大量是中文注释），
把 harness 工程里最关键的机制都做成了 **可运行、可测试、可替换** 的代码，并配一个带工作台的 Agent 控制台（Web UI）与一套 32 章的教程。

```
                 ┌────────────── Harness ──────────────────────────────────────────────┐
  用户 / UI ──►  │ Loop ─ 工具 ─ 上下文 ─ 状态 ─ 生命周期 ─ 策略 ─ 执行环境 ─ 度量  │ ──► 模型
                 └─────────────────────────────────────────────────────────────────────┘
```

## 演示视频

<a href="https://flywhlway.github.io/flywhl-harness/media/promo.mp4"><img src="docs/public/media/promo-poster-play.webp" alt="演示视频封面：写文件前的审批卡与变更预览。点击播放，1 分 55 秒" width="100%"></a>

点封面播放，1 分 55 秒，带中文旁白：一句话交代任务 → 写文件前的审批卡与变更预览 → 工作台 → 默认开启的沙箱与工作区信任 →
暂停、压缩、循环检测，以及进程被 `kill -9` 之后由另一个进程接管 → 长期记忆、技能与配置页。
画面是真实界面的截图加镜头移动，不是实时录屏；跑的是内置演示模型和演示数据，旁白是合成语音。

## 控制台长什么样

<table>
<tr>
<td width="50%" valign="top">
<a href="docs/public/screenshots/write-approval-light.webp"><picture><source media="(prefers-color-scheme: dark)" srcset="docs/public/screenshots/write-approval-dark.webp"><img src="docs/public/screenshots/write-approval-light.webp" alt="会话停在审批卡上：卡片里是 hello.py 的变更预览，下方有拒绝、本会话始终允许、批准三个按钮，右侧检查器显示状态流转"></picture></a>
<br><b>写文件前先停下</b><br>
审批卡上有变更预览和实际参数，可以改完再批、直接拒绝，或者本会话始终允许；右侧检查器记着这次运行的每一次状态迁移。
</td>
<td width="50%" valign="top">
<a href="docs/public/screenshots/ide-agent-run-light.webp"><picture><source media="(prefers-color-scheme: dark)" srcset="docs/public/screenshots/ide-agent-run-dark.webp"><img src="docs/public/screenshots/ide-agent-run-light.webp" alt="工作台：左侧文件树，中间编辑器与 Markdown 预览，下方集成终端，右侧会话面板里是一次已完成的运行和它的工具调用"></picture></a>
<br><b>工作台</b><br>
文件树、编辑器、集成终端和会话面板在同一页；代理改过的文件在树和标签上实时标出。终端是你自己的 shell，不在沙箱里。
</td>
</tr>
<tr>
<td width="50%" valign="top">
<a href="docs/public/screenshots/settings-light.webp"><picture><source media="(prefers-color-scheme: dark)" srcset="docs/public/screenshots/settings-dark.webp"><img src="docs/public/screenshots/settings-light.webp" alt="环境与安全页：安全体检逐项列出访问令牌、Host 校验、命令沙箱、密钥剥离等，下方是模型、权限与审批、命令执行、访问控制"></picture></a>
<br><b>环境与安全</b><br>
安全体检逐项列出访问令牌、Host 校验、命令沙箱、密钥剥离、写前快照这些防线现在的状态，下面是模型、权限和沙箱网络的生效值。
</td>
<td width="50%" valign="top">
<a href="docs/public/screenshots/s-compact-light.webp"><picture><source media="(prefers-color-scheme: dark)" srcset="docs/public/screenshots/s-compact-dark.webp"><img src="docs/public/screenshots/s-compact-light.webp" alt="检查器的上下文页：水位条标着清理旧结果与触发压缩两条线，下方是构成和模型此刻看到的消息列表"></picture></a>
<br><b>上下文水位</b><br>
检查器里看真实用量、清理与压缩两条水位线、各类内容的占比，以及模型此刻看到的每一条消息。
</td>
</tr>
<tr>
<td width="50%" valign="top">
<a href="docs/public/screenshots/memory-light.webp"><picture><source media="(prefers-color-scheme: dark)" srcset="docs/public/screenshots/memory-dark.webp"><img src="docs/public/screenshots/memory-light.webp" alt="记忆页：上方是用户指令和存放位置，下方列出用户范围和项目范围的四条记忆"></picture></a>
<br><b>长期记忆</b><br>
用户范围和项目范围的记忆逐条可查、可改、可删，回收站保留 30 天；用户指令只有你能改，模型的工具读写不了。
</td>
<td width="50%" valign="top">
<a href="docs/public/screenshots/config-saved-light.webp"><picture><source media="(prefers-color-scheme: dark)" srcset="docs/public/screenshots/config-saved-dark.webp"><img src="docs/public/screenshots/config-saved-light.webp" alt="配置页：预算与限额、循环检测等分组，每项标着生效值与来源，右上角提示已保存并切换到新配置"></picture></a>
<br><b>配置页</b><br>
93 项配置按组列出，每项标出生效值和来源；保存后热更新，已打开的项目按新配置重建。
</td>
</tr>
</table>

截图是主分支上的真实界面，随 GitHub 的明暗主题切换，点开看原图；跑的是内置演示模型，项目 `shop-api` 是演示数据。
工作台文件树上的 git 状态标记是 0.4.0 之后合入的，0.4.0 的安装包里没有（见 [CHANGELOG](CHANGELOG.md)）。

## 它实现了什么

| 维度 | 机制 | 代码 |
|---|---|---|
| **Loop** | async generator 主循环；阶段化（整形→模型→落盘→工具→守卫→续跑）；插话 / 排队；输出被长度上限截断时续写或分步重来，本次运行的输出上限按需提高 | `agent/loop.py` |
| **模型接入** | 统一消息与流事件；`<供应商>:<模型>` 写法与供应商档案（DeepSeek 默认、百炼、Kimi、智谱、MiniMax、OpenRouter、Ollama、OpenAI 及任意兼容服务、Anthropic 官方 SDK）；思考内容按各家规则回传；错误分类（含余额不足、模型不存在）、重试 + 全抖动、熔断、跨供应商降级链；`flywhl doctor` 接入自检 | `llm/` |
| **工具** | 副作用三级（read/write/external）；schema 校验与可操作错误；只读并发、写操作串行、原序回填；大结果外置句柄；MCP 接入 | `tools/`、`agent/executor.py` |
| **联网** | `web_search` / `web_fetch`，默认关闭；会话开工前选能力、开工后只能收紧；DeepSeek / 博查 / SearXNG 故障转移；读取范围按完整网址匹配（只放宽顺序翻页），外传检查；唯一的出站 HTTP 入口（只放行公网、连接钉在核过的 IP、每跳重新核验）；次数与费用进预算；可选的模型侧联网（Anthropic server tool） | `tools/web.py`、`net/`、`llm/native.py` |
| **上下文** | 水位估算（真实 usage + 增量估算）；旧结果清理（水位线）；摘要压缩（不切开工具配对、增量更新、确定性保留原始任务）；计划复述 | `agent/context.py`、`agent/compaction.py` |
| **长期记忆** | 用户范围（跨项目的偏好与纠正）与项目范围（不显而易见的事实），一条一个 Markdown 文件，存在 `~/.flywhl/memory/`；会话首次运行拍快照，之后新增的以追加消息送达，不打碎前缀缓存；`memory` 工具读写，写用户范围、删除、覆盖别人写的都要当场确认（bypass 也一样）；记忆目录按凭证级保护；压缩前提醒转存 | `memory/` |
| **状态** | Session / Entry / Run / Step / Event 四层 + SQLite WAL，默认按断电耐久落盘（`durability = "full"`）；会话树与分支；只追加 | `runtime/store.py`、`runtime/session.py` |
| **生命周期** | 14 态状态机 + CAS 迁移（接管时钉住观察到的版本）；协作式取消（可中断/不可中断/结果未知）；暂停恢复 + 漂移说明；失败重试；心跳租约 + 周期性崩溃接管（kill -9 后副作用恰好一次）；关闭服务时暂停、重启后继续 | `runtime/state.py`、`cancel.py`、`runtime/manager.py` |
| **策略** | 四种权限模式；deny>ask>allow 规则；命令风险分析（剥包装命令、递归分析 `sh -c`、工作区边界、灾难性命令任何模式都拒绝）；凭证位置在文件工具与 bash 里共用一份清单、任何模式都拒绝；默认开启的系统沙箱（macOS sandbox-exec、Linux bubblewrap，bash、命令 hook、MCP 服务器、验收命令都在里面，网络默认只放行白名单，用不了时拒绝执行）；沙箱外执行单独一道人工门（无人值守时只认 `--approve-outside` 写明的命令）；工作区信任与污点感知（跨暂停持久）；Hooks（含与 Claude Code 协议兼容的进程外 hook）；带变更预览的持久化人审 | `policy/`、`tools/sandbox.py` |
| **执行环境** | 路径约束与逃逸检测；影子 git 快照 / 回滚；密钥不进子进程；端云幂等指令下发 | `runtime/workspace.py`、`runtime/dispatch.py` |
| **多 Agent** | 子代理（隔离上下文 + 回传契约 + 违约修正）；DAG 调度（并发配额、失败策略、关键路径） | `agent/subagent.py`、`runtime/scheduler.py` |
| **技能与插件** | 格式与 Claude Code 的技能、插件、插件市场兼容；模型用 `skill` 工具按需加载，人用 `/名字 参数` 直接调用；仓库里的技能跟随工作区信任、永不预授权；插件装上不启用，看过确认页才启用，它的 hook 与 MCP 服务器在系统沙箱里运行、默认禁网（插件与市场是**实验性**的） | `skills/` |
| **控制台与工作台** | REST + SSE（断线续传）；多项目（同时最多打开 8 个）、文件树、编辑器（ETag 校验、冲突三方合并、快照对比）、集成终端；配置页列出全部 93 项配置（工作区与数据目录两项只读，其余可改），保存后热更新；访问令牌、Host 白名单、CSP | `server/`、`web/`、`runtime/{projects,files,terminal}.py` |
| **度量** | 轨迹导出 + OTel GenAI 风格 span；确定性回放 / 反事实分叉；评测（Wilson 区间、McNemar 检验、过早停止率） | `observe/` |

## 三分钟上手

需要 Python 3.11+，支持 macOS 和 Linux。Linux 上要先装 [bubblewrap](https://github.com/containers/bubblewrap)（`sudo apt install bubblewrap`）：
bash 工具默认在系统沙箱里运行，没有沙箱时拒绝执行，不会退回沙箱外。

```bash
pipx install flywhl-harness      # 或 uv tool install flywhl-harness

mkdir agent-demo
flywhl serve -w agent-demo       # 打开终端打印的带令牌链接
```

第一次在某个目录启动时，终端会问一次是否信任这个工作区：不信任也能用，只是读过文件之后的写操作和外部操作都要人确认（`--trust` 直接信任）。
访问令牌默认开启：首次启动生成并保存到 `~/.flywhl/server_token`（权限 0600）。链接里的令牌在首次访问时换成 Cookie，之后用书签直接打开，重启服务也不失效。

没有任何 API Key 时自动使用内置的 **flywhl-demo** 演示模型——点击开始页的演示场景即可体验审批、取消、压缩、子代理、
循环检测等全部机制。

控制台包含：会话工作区（流式对话、工具调用卡片、带 diff 预览与可编辑参数的审批卡片、暂停 / 停止 / 继续 / 重试、插话与排队）、
检查器（运行概览与状态流转、上下文水位、事件流与断线续传演示、会话分支与快照回滚）、跨会话的运行记录、审批收件箱、工具目录、
会话重命名 / 归档 / 导出 Markdown、「记忆」页（编辑用户指令，查看、修改、删除记忆）、「技能」页（技能、插件、市场三个标签）、
「配置」页（配置项在页面上改，保存后热更新）、「环境与安全」页、命令面板（`⌘K` / `Ctrl+K`），以及工作台：多项目切换、文件树、编辑器（冲突三方合并、快照对比）、
集成终端，和右侧会话面板联动（`@` 引用文件、选区发到会话、代理改过的文件实时标出）。不依赖任何外部字体或 CDN，离线可用；明暗主题、键盘操作与屏幕阅读器均已适配。

接入真实模型（默认 `deepseek:deepseek-flash`）：

```bash
cd agent-demo
export DEEPSEEK_API_KEY=sk-...       # 也可以写进启动目录的 .env
flywhl doctor                        # 对每个配置了密钥的供应商跑一次流式文本 + 工具往返
flywhl serve -w .                    # 有 DEEPSEEK_API_KEY 时 auto 模式即用 deepseek:deepseek-flash
flywhl chat --model kimi:kimi-k2.6   # 其它写法：dashscope:qwen3.8-flash、minimax:MiniMax-M2.7、ollama:qwen3.5:9b-mlx
```

Anthropic 官方 SDK 是可选依赖：`pipx install 'flywhl-harness[anthropic]'`，之后用 `--model anthropic:claude-opus-5-5`。
工作台的集成终端和递归文件监听也是可选依赖：`pipx install 'flywhl-harness[ide]'`。终端是你自己的 shell，不在沙箱里，默认只在回环地址上开，`--expose` 时要另加 `--terminal`，见[快速上手](docs/guide/quickstart.md)。

网络默认只放行白名单，模型要装包时把主机加进去，比如 `--net-allow pypi.org --net-allow files.pythonhosted.org`。
升级前看 [CHANGELOG](CHANGELOG.md) 的“行为变化”。

想读代码、跑示例和测试，就克隆仓库：

```bash
git clone https://github.com/flywhlway/flywhl-harness && cd flywhl-harness
uv sync --all-extras                 # 或 python -m venv .venv && .venv/bin/pip install -e ".[dev,anthropic,ide]"
.venv/bin/flywhl serve -w playground
```

## 命令行

```bash
flywhl serve                     # Web UI
flywhl chat                      # 终端交互（Ctrl-C 取消当前运行）
flywhl run "列出目录" --json      # 一次性执行，输出 JSONL 事件流；无人值守，需要审批的一律拒绝
flywhl run "跑测试" --json --approve 'bash(npm test*)'   # 只自动批准写明的操作；沙箱外命令另用 --approve-outside
flywhl runs / sessions           # 查看运行与会话
flywhl resume <run_id>           # 恢复暂停/中断的运行
flywhl retry <run_id>            # 重试失败的运行（从历史继续，attempt + 1）
flywhl recover                   # 接管崩溃的运行
flywhl replay <run_id> [--fork-at N]   # 确定性回放 / 反事实分叉（分叉后默认不联网，--allow-web 放开）
flywhl trace <run_id> -o t.json  # 导出轨迹与 span
flywhl export <会话ID> -o s.md   # 会话导出为 Markdown 对话记录
flywhl memory list               # 长期记忆：另有 show / rm / export（备份）/ path / projects / adopt（认领搬家前的记忆）
flywhl skills list               # 技能：按来源列出；show 看全文，path 看放在哪
flywhl plugin list               # 插件与市场（实验性，命令后续可能调整）：install / enable / disable / update / marketplace …
flywhl tools                     # 工具与副作用等级
flywhl doctor [供应商:模型 ...]   # 模型接入自检
```

## 作为库使用

```python
import asyncio
from typing import Annotated
from flywhl_harness import Harness, HarnessConfig, HookEvent, HookOutput, Effect, tool

@tool(effect=Effect.READ)
async def weather(city: Annotated[str, "城市名"]) -> str:
    """查询城市天气。"""
    return f"{city}：晴，23℃"

async def main():
    async with Harness(HarnessConfig.load(workspace="playground")) as h:
        h.tools.register(weather)

        @h.hooks.on(HookEvent.PRE_TOOL_USE, matcher="bash")
        async def no_rm(inp):
            if "rm " in inp.tool_input["command"]:
                return HookOutput(decision="deny", reason="禁止删除文件")

        result = await h.run("上海天气怎么样？", on_event=print)
        print(result.status, result.text)

asyncio.run(main())
```

## 示例（全部无需 API Key）

示例不在 wheel 里，要先克隆仓库。

| 示例 | 演示 |
|---|---|
| `examples/01_minimal_loop.py` | 自定义工具、并行只读调用、五种异常都变成模型可读的错误 |
| `examples/02_crash_resume.py` | **真实 kill -9**：工具执行中途杀进程，重启后对账，外部副作用恰好一次 |
| `examples/03_cancel_semantics.py` | 流式中途取消、可中断/不可中断工具的取消差异 |
| `examples/04_context_compaction.py` | 大结果外置 → 旧结果清理 → 摘要压缩，逐轮打印水位 |
| `examples/05_hooks_permissions.py` | 命令风险分析、四种权限模式、hook 改写/拒绝、Stop 验收、进程外 hook、人审改参 |
| `examples/06_subagent.py` | 子代理隔离上下文、回传契约违约修正 |
| `examples/07_swarm_dag.py` | DAG 调度：并发配额、失败只跳过下游、关键路径 |
| `examples/08_replay_eval.py` | 轨迹与 span、确定性回放、定位分叉、带置信区间的评测 |
| `examples/09_edge_cloud.py` | 丢包/重复/乱序网络下的幂等指令下发 |
| `examples/10_long_running.py` | 长时任务：功能清单 + 进度文件 + 每会话一个单元 |
| `examples/11_kill9_cli_recover.py` | **跨进程接管**：`flywhl run` 被 kill -9，另一个 `flywhl recover` 进程接管；打印完整状态迁移轨迹并核对 7 条不变量（CI 每次都跑） |

```bash
.venv/bin/python examples/11_kill9_cli_recover.py
.venv/bin/python -m pytest -q          # 约 2900 个离线测试，包含真实 kill -9 恢复测试与录制的各家真实 SSE 流
```

`examples/11_kill9_cli_recover.py` 的输出节选（不需要 API Key，结果确定）：

```
━━ 崩溃现场
  run.status = running  worker = w38180-37b3e8  心跳停在 0.2s 前  version = 2
  step send_notification  status = started    effect = external 幂等键 = r_…:call_…_0
  外部通知数 = 1
━━ 状态迁移轨迹（每一次迁移都是一条 status 事件）
   1.      created → queued       v1   已创建，等待执行
   2.       queued → running      v2   开始执行
   3.      running → interrupted  v3   Worker w38180-37b3e8 心跳超时
   4.  interrupted → queued       v4   恢复执行
   5.       queued → running      v5   开始执行
   6.      running → completed    v6   自然完成
  step send_notification：reconciled  [对账] 外部系统确认该通知已发送给 ops-team，未重复发送。
```

CI（`.github/workflows/tests.yml`）在 Ubuntu × Python 3.11 / 3.12 / 3.13 与 macOS × 3.12 上跑离线测试和这个演示；
真实模型测试要花钱、要密钥，不进 CI。

`pytest` 会自动转到 `scripts/safe_pytest.py`，在系统沙箱里分两段运行。测试进程和它启动的命令只能写一个临时目录，
读不到真实家目录，原因见[事故复盘](docs/quality-audit/incident-2026-10-31.md)。
要看覆盖率：`FLYWHL_COVERAGE=1 .venv/bin/python -m pytest -q`，再运行 `.venv/bin/python -m coverage report`。

2026-12-02 的复现结果（0.4.0 的[发布门禁](docs/quality-audit/evidence/release-gate-0.4.0.md)）：

| 环境 | 离线用例 | 系统沙箱用例 |
|---|---|---|
| GitHub 的 macOS 运行器，Python 3.12 | 2920 项通过，1 项跳过 | 41 项通过，7 项跳过 |
| 一次性 Linux 容器，Python 3.11～3.13 | 各 2907 项通过，14 项跳过 | 各 36 项通过，12 项跳过 |

干净安装验收（`scripts/sandbox_acceptance.py`：装 wheel、不写配置）在这两个环境都是 23 项通过。

## 真实模型测试

离线测试用脚本化模型验证 harness 的逻辑；协议细节与模型行为只有真实模型能回答。`tests/live/` 覆盖 46 个真实场景：
接入层（思考开关、前缀缓存、截断、错误分类、降级链与项目配置的降级链、多供应商、Anthropic 协议）、Agent 机制（多步工具、并行调用、审批与拒绝理由、
Stop 验收、计划、规划模式、子代理契约、上下文压缩、预算收尾、提示注入、大结果句柄、跨供应商续聊）、运行时（流式中途取消、插话、
暂停恢复、kill -9 接管、真实轨迹回放、Web API 端到端）、联网（DeepSeek 搜索与读取、本机直连读取、博查、带来源回答时效性问题）、技能与插件（模型自己加载并照做、`/名字` 带参数调用与回放、
预授权到下一条人的输入为止、不可信项目的技能不能预授权、会话中途新增技能、插件技能与 hook、插件的 MCP 工具、控制台接口新建并运行技能）。默认不运行：

```bash
.venv/bin/python -m pytest -m live tests/live                       # 读取 .env，没有密钥的用例自动跳过
FLYWHL_LIVE_MODEL=kimi:kimi-k2.6 .venv/bin/python -m pytest -m live tests/live   # 换一个被测模型
```

2026-12-02，0.4.0 的[发布门禁](docs/quality-audit/evidence/release-gate-0.4.0.md)只经一个本机的 OpenAI 兼容网关跑：25 项通过，7 项因为网关的特性或模型没按要求做而失败，14 项因缺其他供应商的密钥跳过，逐项的归类在门禁记录里。
2026-11-18，0.3.0 的[发布门禁](docs/quality-audit/evidence/release-gate-0.3.0.md)只带 DeepSeek 密钥：29 项通过，9 项因缺其他供应商的密钥跳过（约 27 万 token、0.036 美元）。
2026-11-05，候选版本 0.2.0 上 33 个用例全部通过（约 28 万 token、0.03 美元），记录见[发布门禁](docs/quality-audit/evidence/release-gate-0.2.0.md)。
2026-10-16 复现：33 个用例全部通过（约 34 万 token、0.05 美元）。此前本机记录的 30 个失败逐项排查过：
缺密钥 0 个（没有密钥只会跳过，不会失败）；当时的运行环境问题 29 个（同样的密钥重跑即通过）；真实缺陷 1 个。
复跑过程中 plan 模式用例又暴露出第 2 个真实缺陷。两个缺陷都与 plan 模式有关：执行器记录的副作用等级没带工作区；
规则命中后不再受 plan 模式约束，自动审批时能在规划阶段执行写操作。两个都已修复，并补了离线回归测试。
需要哪些密钥、分类明细见 [tests/live/README.md](tests/live/README.md)。

公开基准的第一次结果见[基准概览](docs/benchmark/index.md)：5 家模型上各跑 24 个机制场景，另有 30 个小任务做开沙箱与关沙箱的配对，绑定一个提交。它是 harness 机制的证据，不代表真实工作中的任务成功率。

## 教程

`docs/` 是一个可独立部署的 VitePress 站点：从“什么是 harness”到每个机制的原理、设计取舍与源码精读，共 32 章，另有 7 页的精简手册。
在线阅读：[中文教程](https://flywhlway.github.io/flywhl-harness/) · [English docs](https://flywhlway.github.io/flywhl-harness/en/)。

```bash
cd docs && npm install && npm run dev    # 本地预览
npm run build                            # 输出到 docs/.vitepress/dist，可部署到任意静态托管
```

## 目录

```
src/flywhl_harness/
  agent/      loop · executor · context · compaction · budget · inbox · subagent · run_context
  llm/        base · profiles · models · openai_compat · anthropic · native · mock · replay · resilient · doctor
  tools/      base · schema · registry · fs · shell · extra · web · demo · mcp · sandbox · confine · egress · regex_search
  net/        client（唯一出站入口）· search · exfil · extract · backends/{deepseek,bocha,searxng,direct}
  policy/     permissions · bash_analyzer · sensitive · hooks · approvals · fatigue · supply_chain
  runtime/    manager · store · session · state · workspace · retry · scheduler · dispatch · capabilities · origin
              工作台用到的：projects（多项目）· files · trash（回收站）· watch（变更推送）· terminal（集成终端）
  memory/     长期记忆：store · context · tool
  skills/     技能、插件与市场：spec · catalog · context · tool · plugins · market · cli
  observe/    trace · replay · evals · export
  server/     FastAPI：REST + SSE（Last-Event-ID 续传）· exposure（serve 的网络暴露判定）· ws_guard（终端 WebSocket 的访问控制）
              routes_{projects,files,terminal,config,memory,skills}
  web/        Agent 控制台（原生 ES 模块，无构建步骤）：app · boot · lib/{api,configform,dom,icons,meta,ui}
              views/{session,timeline,inspector,pages,settings,config,memory,skills,projects}
              ide/（工作台：文件树、编辑器、搜索、终端）· vendor/（预打包的 CodeMirror 与 xterm.js）
  cli.py · config.py · config_edit.py（配置页的校验与写入）· keystore.py（控制台保存的密钥）· prompts.py · types.py · events.py · cancel.py
```

## 适用范围与已知局限

- **本机、单用户的开发工具。** 不支持多用户共享和多租户，控制台不应该暴露到回环地址之外（[SECURITY.md](SECURITY.md)“适用范围”）。
- **只支持 macOS 和 Linux**，没有 Windows。
- **系统沙箱不是虚拟机。** 它和宿主共用内核，挡的是失误和被注入之后的越界；要跑完全不可信的代码，请放进容器或 microVM。
- **集成终端不在沙箱里。** 它是你自己的登录 shell，代理的工具碰不到它，但你在里面敲的命令没有沙箱兜底。
- **插件与市场是实验性的。** 清单的兼容范围、`flywhl plugin` 的命令和相关配置，后续版本里可能调整。
- **1.0 之前，次版本升级可能带破坏性变化**，都写在 [CHANGELOG](CHANGELOG.md) 的“行为变化”里；只支持最新的 0.x 次版本。
- **控制台界面、命令行提示和代码注释是简体中文**；教程有中文全文；英文站有快速上手与架构全文，以及前 30 章的摘要（第 31、32 章只有中文）。
- **项目由个人维护。** 安全问题的响应时间是目标，不是保证，报告方式见 [SECURITY.md](SECURITY.md)。

## 设计取舍

- **核心零框架依赖**：只用标准库 + httpx；FastAPI 只用于 Web 层；Anthropic provider 使用官方 SDK。
- **SQLite 而非 PostgreSQL**：单文件、WAL、事务——足以讲清四层模型与 CAS；生产中替换为 PG + 对象存储 + outbox。
- **串行执行 hooks**：便于参数改写的链式传递（Claude Code 选择并行执行）。
- **默认需要审批**：与 pi 的 “YOLO + 容器” 不同，这里把权限与人审作为可学习的机制实现出来；`bypass` 模式只应在隔离环境中使用。
- **Web 服务有访问控制**：Host 白名单（防 DNS 重绑定，监听所有网卡时也不关闭）+ 跨站写请求检查 + 访问令牌（默认开启，`--no-token` 只允许回环地址，Agent 运行的命令连得到控制台端口时也拒绝启动）+ CSP（禁止内联脚本与被嵌入）。监听非回环地址要显式加 `--expose`，并且必须带令牌。
- **Anthropic 模型默认开启 server-side fallback**（`fallbacks: "default"`），被安全策略拒答时服务端改用推荐的备用模型；
  只在官方端点上发送（经 OpenRouter 等网关调用时自动关闭），可通过 `AnthropicProvider(server_fallback=False)` 关闭。
- **启动目录的 `.env` 只接受密钥与模型选择**：工作区默认就是启动目录，可能是不可信的仓库；它的 `.env` 若能设置 `*_BASE_URL`、
  `HTTPS_PROXY` 或权限模式，就能骗走真实密钥或绕过审批。这类变量只从环境变量或 `--env-file` 显式指定的文件读取。
- **启动目录的 `flywhl.toml` 先信任再生效**：其中执行命令（`hooks`、`mcp_servers`、`verify_command`）、改变请求去向（`base_url`、
  `api_key_env`）、放宽审批（`bypass`、allow 规则）的设置，确认后才生效，信任按“路径 + 内容哈希”记在 `~/.flywhl/trusted.json`；
  模型选择、限额、deny 规则这类设置直接生效。代价是在新仓库里第一次运行要多回答一个问题（或加 `--trust`）；
  用户配置 `~/.flywhl/config.toml` 与 `-c` 指定的文件视为可信。
- **工作区默认不信任**：`AGENTS.md`、技能清单放在带信任标注的独立消息里，不进系统提示词。没信任过的工作区里，读到的内容算污点，
  之后的写操作和外部操作要人确认。终端问一次，`--trust` 直接信任，非交互运行不信任。

MIT License
