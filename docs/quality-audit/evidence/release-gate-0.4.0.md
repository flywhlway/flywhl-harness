# 0.4.0 发布门禁记录

门禁日期：2026-12-02（UTC），发布日期：2026-12-03。候选代码：`54a63ed`，内容是 `main`（`8a3720e`）加版本号。之后的提交只改文档和覆盖率基线，`src/`、`scripts/`、`pyproject.toml`、`uv.lock`、工作流都和候选相同。

和 `v0.3.0` 相比，`src/` 多了一条本机开发了一周、此前从未推送的分支（97 个提交），拆成四个模块依次 squash 合入 `main`，再加一处修复，内容见 [CHANGELOG](../../../CHANGELOG.md) 的 0.4.0 一节：

| PR | 内容 | `main` 上的提交 |
|---|---|---|
| [#62](https://github.com/flywhlway/flywhl-harness/pull/62) | 控制台工作台：多项目、文件管理、编辑器与集成终端 | `7db2ff6` |
| [#63](https://github.com/flywhlway/flywhl-harness/pull/63) | 控制台配置页与热更新 | `0dd538b` |
| [#64](https://github.com/flywhlway/flywhl-harness/pull/64) | 长期记忆，识别随仓库带进来的会话库 | `4ee296a` |
| [#65](https://github.com/flywhlway/flywhl-harness/pull/65) | 技能与插件（插件与市场为实验性） | `e1b0d68` |
| [#66](https://github.com/flywhlway/flywhl-harness/pull/66) | 工作台先读后订阅之间的磁盘改动不再漏掉 | `8a3720e` |

每个模块的内容都先在本机一次性容器里跑过全套 CI 再推送；两处计时用例的上限是推送之后才调的（见下文），最终候选整体重跑过。每次合入后都核对过 `main` 的树和推送的分支逐字节相同。

门禁先在第一版候选上跑过一轮，查出一个问题（见下文），修复后全部检查重跑。下表只记最终候选的结果。

## 结果

| 检查 | 环境 | 结果 |
|---|---|---|
| 离线套件 | 一次性 Linux 容器，Python 3.11、3.12.16、3.13，bubblewrap | 各 2907 passed，14 skipped |
| 系统沙箱用例 | 同上 | 各 36 passed，12 skipped |
| 审计不变量 | 同上 | 12 passed，1 skipped |
| kill -9 恢复示例 | 同上 | 通过，外部通知恰好 1 次 |
| Anthropic SDK 离线探针 | 同上，anthropic 2.8.0 | 通过 |
| sdist 解包后测试 | 一次性 Linux 容器，解包到家目录 | 2787 passed，24 skipped；系统沙箱用例 36 passed，16 skipped |
| 构建与元数据 | macOS，候选提交导出到仓库之外，`uv build`，`twine@7.0.0 check --strict` | wheel（1,308,740 字节）和 sdist 都通过 |
| 干净安装冒烟（`scripts/smoke_install.py`） | 一次性 Linux 容器，新建 venv，只装 wheel 和装 `[ide]` 两种 | 各 12 项全部通过，`flywhl --version` 为 0.4.0；不装 `[ide]` 时终端关闭并提示安装命令、文件监听退回轮询 |
| 沙箱验收（`--internet`） | 一次性 Linux 容器，新建 venv 只装 wheel；macOS 看 CI | 都是 23/23 |
| 浏览器端到端与前端 node 单测 | 一次性 Playwright 容器（v1.63.0-noble），`scripts/e2e_docker.sh` | 候选提交 `54a63ed` 上 node 单测 60 条、端到端 7 条全过。监听修复的前两版各连跑过 3 次，每次也是 7 条全过 |
| 覆盖率 | 一次性 Linux 容器 | 整体 90.10%，全部关键模块在容差内，见下文 |
| 运行依赖漏洞 | `pip-audit@2.10.1`，`uv export --frozen --no-dev --extra anthropic`；另按 `--all-extras` 查了一遍（多出 `[ide]` 的依赖） | 都没有已知漏洞 |
| 站点依赖漏洞 | `npm audit --prefix docs` | 6 个（2 low、3 moderate、1 high），和 0.3.0 记录的是同一批，见“没有闭环的事” |
| 工作流静态检查 | `actionlint` | 通过。工作流文件自 0.3.0 起没有改动 |
| 基准彩排 | 一次性 Docker 容器，脚本化模型，提交 `534ff9c`（代码和候选相同） | 符合预期：60 条试验，普通任务两种配置都过，5 个沙箱敏感任务只有关沙箱才过；回放 60 条分叉 0；脱敏命中 0 |
| 全历史密钥扫描 | gitleaks v8.30.1；推送前扫本机分支的 97 个提交，打标签前用 `scripts/secret_scan.sh` 扫 GitHub 上全部引用 | 新增命中 4 条，都是测试假值，见[扫描记录](secret-scan-2026-12-02.md) |
| CI | `tests.yml` | 五个 PR 都是头提交上 7 个必需检查全部通过后才合入。GitHub 的 macOS 运行器（Python 3.12）上离线套件 2920 passed、1 skipped，系统沙箱用例 41 passed、7 skipped，沙箱验收 23/23。`main` 上 `e1b0d68` 的运行全部通过；`0dd538b` 的那次失败在一条计时用例上，见下文；`7db2ff6`、`4ee296a` 两次合并在 GitHub 故障期间没有触发运行 |
| 离线套件，macOS 本机，Python 3.11～3.13 | — | **没跑**，见“没有闭环的事” |
| live 场景 | 一次性 Linux 容器，真实 bubblewrap，本机的 OpenAI 兼容网关（下称 Bridge），只有这一家的密钥 | 46 条里 25 条通过、7 条失败、14 条缺密钥跳过。首轮 22 passed、10 failed，631 秒，约 109 万 token；失败的 10 条逐条隔开重跑，3 条通过。剩下 7 条里 5 条是网关的特性、2 条是模型没按要求做，没有一条指向 harness，见下文。日志里没有密钥 |
| 回答语言跟随用户 | 同上 | 英文提问用英文答，中文提问用中文答 |
| 基准试跑（`pilot-q2`） | 一次性 Docker 容器，Bridge，4 个任务 × 2 种配置 × 1 次 | 8 次里 3 次通过；3 次第一轮就被网关的工具会话名额挡下（429 `tool_session_limit`）；2 次模型没有调用工具，直接在回复里给出代码。回放 8 条分叉 0，脱敏命中 0。不构成回归证据 |
| 基准回归 | — | **没做**，见“没有闭环的事” |

## 覆盖率

在一次性 Linux 容器里算，和 CI 的 `coverage-audit` 作业同一种环境，分支覆盖一起计入。

| 模块 | 基线 | 候选 |
|---|---:|---:|
| 整体 | 89.95 | 90.10 |
| `policy/permissions.py` | 100.00 | 100.00 |
| `policy/approvals.py` | 100.00 | 100.00 |
| `policy/hooks.py` | 100.00 | 100.00 |
| `tools/sandbox.py` | 99.50 | 99.34 |
| `tools/egress.py` | 99.62 | 99.62 |
| `tools/confine.py` | 100.00 | 100.00 |
| `tools/shell.py` | 97.74 | 97.74 |
| `tools/fs.py` | 99.40 | 99.48 |
| `agent/executor.py` | 99.47 | 99.41 |
| `runtime/manager.py` | 99.29 | 99.35 |
| `net/client.py` | 96.58 | 96.58 |
| `net/exfil.py` | 96.77 | 96.77 |
| `tools/web.py` | 90.64 | 90.64 |
| `runtime/capabilities.py` | 100.00 | 100.00 |

`tools/sandbox.py` 和 `agent/executor.py` 各降了不到 0.2 个百分点，在 0.5 的容差内。这两个文件在这个版本里各新增了近百行，主要来自技能与插件。新基线取 CI 产物的数值：整体 90.10、`tools/fs.py` 99.48、`runtime/manager.py` 99.35 三项上调，其余不动。`tools/shell.py` 在 CI 上是 98.31、本地是 97.74，照旧取较低的一个。

## live 场景的失败

真实模型门禁约定走 Bridge，不另外花钱。它从 2026-12-02 16:06（UTC）起对所有请求返回 429（上游额度受限），20:24 恢复后才开跑。

Bridge 不是普通的无状态端点：工具会话有状态，同一把密钥最多保留两个，挂起的会话 120 秒后才过期。首轮里前一条用例留下的会话会占住名额，后面的用例第一轮就拿到 429。所以把失败的 10 条逐条单独重跑，每两条之间等 130 秒：`test_externalized_output_is_found_via_handle`、`test_steer_mid_run_is_followed`、`test_replay_of_real_trajectory_is_deterministic` 三条单独跑通过，是连带失败。剩下 7 条：

| 用例 | 归类 | 依据 |
|---|---|---|
| `test_max_tokens_truncation_is_reported` | 网关特性 | Bridge 不理会 `max_tokens`，返回的是 `end_turn`。分支开发时就记过 |
| `test_error_classification_on_real_endpoints` | 网关特性 | 不存在的模型返回 403，归到鉴权类，不是 404 |
| `test_fallback_from_missing_model_to_live_model` | 网关特性 | 同上。同一家供应商之内，鉴权失败不触发降级（换一个模型用的还是同一把密钥），所以没有降到可用的模型 |
| `test_pause_and_resume_at_safe_point` | 网关特性 | 恢复时在工具结果后面追加一条说明暂停时长的 user 消息。直接向网关发同样形状的请求：它不续接工具会话，重新要求调用同一个工具 |
| `test_kill_9_then_recover_completes` | 网关特性 | 新进程接着发工具结果，而那个工具会话属于被杀掉的进程。直接向网关发一条会话不存在的工具结果：409 `tool_session_expired` |
| `test_parallel_read_calls_in_one_turn` | 模型行为 | 一轮只发了 1 个调用，用例要求至少 2 个 |
| `test_multi_step_read_task_keeps_reasoning` | 模型行为 | 模型没有调用工具，回答“无法访问 docs 目录”，两次都是。分支交付时（2026-11-27）同一条用例里它是读了文件的 |

## 门禁查出并修掉的问题

| 问题 | 不修的后果 | 处理 |
|---|---|---|
| 模块边界 `8c0e7e4`（工作台的最后一个提交）上，`test_a_session_poisoned_by_the_old_code_recovers_on_retry` 失败：两轮真实模型验收把紧跟工具结果的 system-reminder 并进了那条工具结果，这条用例的期望要到下一个模块的首个提交才更新 | 第一个模块 PR 的 CI 过不了 | 在 [#62](https://github.com/flywhlway/flywhl-harness/pull/62) 里提前带上那处断言的更新 |
| 监听修复的第一版在 Python 3.11 上让 `test_resubscribe_and_reconnect_do_not_leak` 失败：`asyncio.wait_for` 在 3.11 上会给被等的协程另起一个任务，空闲的 watcher 多出一个任务 | CI 的 Ubuntu 3.11 作业失败；3.12、3.13 上没有这个现象，只在 3.12 上验证会漏掉 | 改用 `asyncio.timeout`，不再另起任务。3.11 下连跑 6 次通过后，全部检查重跑 |
| 两条 1 万条目列目录的计时用例（`test_ten_thousand_entries_page_over_http_is_fast`、`test_list_ten_thousand_entries_is_fast`）在 GitHub 的托管运行器上用了 329～338ms，超过 300ms 的验收上限 | PR 和 `main` 上的 CI 随运行器的快慢时过时不过，发布流水线里的 `tests` 也会被它卡住 | [#62](https://github.com/flywhlway/flywhl-harness/pull/62)、[#64](https://github.com/flywhlway/flywhl-harness/pull/64) 各改一条：覆盖率模式或托管 CI 下放宽到 1 秒，只防数量级的退化；300ms 仍在开发机和一次性容器里验收 |

## 没有闭环的事

- **macOS 本机的离线套件没跑。** `tests/test_approve_outside.py::test_credential_locations_and_catastrophes_still_refuse` 让脚本化模型发出一条真的 `rm -rf ~`，断言它被判成灾难性命令而拒绝；`main` 上早就有这条用例。它的失败方式就是把载荷执行一遍，所以按宿主机执行规则，这次没有在开发机上跑全量套件。macOS 以 CI 的 `macos-latest`（Python 3.12）为准，3.11、3.13 在 macOS 上没有这个版本的证据。这条用例该换成无害的哨兵，留到发布之后。
- **7 个 live 场景在这个版本上没有有效的真实端点证据。** 截断上报、错误分类、降级链、暂停恢复、kill -9 接管经 Bridge 跑不出结论，并行调用和多步只读两条是模型没按要求做（见上文）。这些路径的逻辑有离线测试覆盖，真实端点上最近一次通过是 0.3.0 用 deepseek-flash 跑的。另有 14 条因为没有其他供应商和联网后端的密钥跳过。
- **基准回归没有做。** 完整回归是 30 个任务 × 2 种配置 × 3 次，串行经 Bridge 要七八个小时，而且每次试验之间挂起的工具会话会互相挡住：8 次的试跑里已经有 3 次因此第一轮就失败。上一次回归是 0.3.0 候选上的 `2026-11-r4`；这个版本改了系统提示词前缀的构成（技能清单、记忆快照），它对任务通过率的影响没有数据。
- **暂停恢复的说明消息和有状态的网关不兼容。** 两轮真实模型验收时已经把紧跟工具结果的 system-reminder 并进了工具结果，恢复时追加的那条说明没有同样处理。普通的无状态端点不受影响。
- **`[ide]` 的依赖不在流水线的漏洞审计范围里。** `release.yml` 只导出 `--extra anthropic`，`watchfiles`、`websockets` 没有被查。这次手动按 `--all-extras` 查过，没有已知漏洞；工作流没有改。
- **浏览器端到端测试没有接进 GitHub Actions。** 只有本机的 `scripts/e2e_docker.sh`。
- **放行判定没有改。** [release-readiness.md](../release-readiness.md) 仍是首轮的判定，0.3.0 记录里列的前提（PR #4 的逐行审、Dependabot 安全更新、私密漏洞报告）都没有变化。
- **站点依赖的 6 个 npm 漏洞。** 和 [0.3.0 的记录](release-gate-0.3.0.md)相同：vite、esbuild、vitepress、vitepress-plugin-mermaid、mermaid、katex，都在文档站的构建工具链里，不进 Python 包。
- **GitHub 在门禁期间有故障。** 2026-12-02 16:26（UTC）起 Actions 和 Webhooks 降级，后来升到部分宕机：推送后二十多分钟才触发检查，macOS 作业排队 15 分钟被取消。各个 PR 最终都是在头提交上 7 个必需检查全部通过后合入的，没有绕过分支保护。

## 发布结果

真实模型的证据不完整（上面“没有闭环的事”的第 2、3 条），合入前交给维护者定夺：是换一家的密钥补跑完整的 live 和基准回归，还是按现有证据发。维护者选了后者。

发版 PR [#67](https://github.com/flywhlway/flywhl-harness/pull/67) 以 squash 合入 `main`，得到 `20f3945`，它的树和 PR 头 `0d1e318` 相同；`0d1e318` 和候选 `54a63ed` 之间只差文档和覆盖率基线。合入前 PR 上 macOS 的离线套件排了 15 分钟没拿到运行器，被取消，只重跑这一个作业后通过。

标签 `v0.4.0` 指向 `20f3945`，[发布流水线](https://github.com/flywhlway/flywhl-harness/actions/runs/46994318250)第 1 次尝试全部成功。

| 检查 | 环境 | 结果 |
|---|---|---|
| 离线套件 | GitHub 运行器，Linux，Python 3.11、3.12、3.13 | 各 2917 passed，4 skipped |
| 系统沙箱用例 | 同上 | 各 36 passed，12 skipped |
| 审计不变量 | 同上 | 各 12 passed，1 skipped |
| 离线套件 | GitHub 运行器，macOS，Python 3.12 | 2920 passed，1 skipped |
| 系统沙箱用例 | 同上 | 41 passed，7 skipped |
| 审计不变量 | 同上 | 13 passed |
| 覆盖率棘轮 | GitHub 运行器，Linux | 通过 |
| 沙箱验收 | GitHub 运行器，macOS / Linux | 23/23 / 23/23 |
| wheel 冒烟 | GitHub 运行器，两个平台，Python 3.11～3.13 | 全部通过 |
| 从 PyPI 干净安装 | macOS（Python 3.11.15、3.12.13、3.13.12）和一次性 Linux 容器（`python:3.x-slim`，3.11.18、3.12.16、3.13.18） | 版本号都是 0.4.0，`flywhl serve` 不带令牌的请求返回 401 |

GitHub 运行器上 Linux 的离线套件比本地一次性容器多过 10 项、少跳过 10 项，两边都没有失败。其中 8 项是 `tests/test_web_js_units.py`：它用 Node 跑 `tests/js` 下的 8 个前端单测文件，本地的 CI 镜像里没有 Node 所以跳过，同一批单测在 Playwright 容器里跑过（上表的 60 条）。另外 2 项和 0.3.0 记录的差异数量相同，没有逐条核对。

PyPI 文件在 2026-12-02 23:54（UTC）上传，维护者所在时区是 12 月 3 日，CHANGELOG 的日期按这个写；`pypi` 环境由维护者批准。摘要和流水线产物、TestPyPI 都一致：

| 文件 | SHA-256 |
|---|---|
| `flywhl_harness-0.4.0-py3-none-any.whl` | `867fd04df81f598465e68f9ca9bfefeaaf20d972697227afd0f181ce98d8791b` |
| `flywhl_harness-0.4.0.tar.gz` | `75d91851029c08f3f956f9d0c2e0ee3c7ea3202590cba15ccdfd415981a374a7` |

两个文件各有一份来源证明，发布者是本仓库 `release.yml` 的 `pypi` 环境。PyPI 页面的说明是英文 README，`Documentation` 指向 `/en/`。[GitHub Release](https://github.com/flywhlway/flywhl-harness/releases/tag/v0.4.0) 不是预发布，附件是这两个文件，说明和 CHANGELOG 对应一节相同。站点由 `20f3945` 部署，中文首页写“已发布 0.4.0”，英文首页写“released 0.4.0”；部署在合入时触发，比 PyPI 上架早约半小时。

合入前补做了一项目视核对：在一次性容器里用发版分支的代码起控制台，给技能页的“插件”“市场”两个标签页截图，标题旁的“实验性”徽标在浅色和深色下都正常。

PR 合入和打标签由 agent 按维护者的授权完成，`pypi` 由维护者在运行页面批准。
