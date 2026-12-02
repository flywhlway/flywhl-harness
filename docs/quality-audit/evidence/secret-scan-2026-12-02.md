# 全历史密钥扫描（2026-12-02）

## 结论

0.4.0 把一条本机开发了一周、从未推送的分支（97 个提交）合入 `main`，所以这次扫了两遍：推送前扫待推送的提交，打标签前扫 GitHub 上的全部引用。新增命中 4 处，核对都是测试假值。没有发现真实密钥，没有修改历史。

## 工具

和[上一次](secret-scan-2026-11-18.md)相同：gitleaks v8.30.1 默认规则，镜像 `zricethezav/gitleaks@sha256:c00b6bd0aeb3071cbcb79009cb16a60dd9e0a7c60e2be9ab65d25e6bc8abbb7f`，一次性容器，`--network none`，只读挂载。

第 1 遍扫的是还没推送的提交，`scripts/secret_scan.sh` 只会克隆 GitHub，用不上：改为把本机仓库的那条分支裸克隆到仓库之外的目录，gitleaks 的参数和脚本里的一致，范围用 `--log-opts` 限定为 `69db9ac..feature/ide-workbench`。第 2 遍用 `scripts/secret_scan.sh`。

## 范围

| 次序 | 时间（UTC） | 范围 | 提交数 | 命中 |
|---|---|---|---:|---:|
| 1 | 2026-12-02 15:34，推送前 | 本机 `feature/ide-workbench` 相对 `main`（`69db9ac`）新增的提交 | 97 | 4 |
| 2 | 2026-12-02 20:05，打标签前，发版分支已推送到 `534ff9c` | GitHub 上全部引用，含各个 PR 的头 | 368 | 9，归并后是 5 处：上面 4 处加上一次记下的 1 处 |

## 命中

报告只取规则、文件和提交，不含匹配内容和作者。

| 规则 | 文件 | 引入的提交 | 判定 |
|---|---|---|---|
| `generic-api-key` | `tests/test_memory_api.py` 第 91 行 | `86dfdb3` | 测试假值。用例往环境变量里放一个 `sk-sentinel` 开头的哨兵，断言带着它的记忆保存请求被拒绝 |
| `generic-api-key` | `tests/test_memory_api.py` 第 100 行 | `86dfdb3` | 测试假值。请求体里的 `token: abcdef123456`，断言用户指令的保存被拒绝 |
| `generic-api-key` | `tests/test_config_edit.py` 第 322 行 | `9c0c43d` | 测试假值。hook 环境变量里的 `ghp_sentinel123`，断言配置接口返回前把它打码 |
| `generic-api-key` | `tests/test_memory.py` 第 393 行 | `2ac569e` | 测试假值。同样是 `token: abcdef123456`，断言密钥判定认得出它 |

提交号是本机分支上的。第 2 遍里这四处各报了两次：一次在 PR 分支的提交上（重放后的 `8ef5270`、`63d4705`、`2587ae6`），一次在 `main` 上压成的提交上（`0dd538b`、`4ee296a`）。文件和行都没有变。

加上[上一次](secret-scan-2026-11-18.md)记下的 `tests/test_net_client.py` 第 234 行，以后的扫描会报这 5 处，判定照这里沿用，前提是文件和行没有变。
