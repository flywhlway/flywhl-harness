# 工作台的浏览器端到端测试

五条关键路径，在真的 Chromium 里按键操作，结果以磁盘为准：

| 用例 | 路径 |
|---|---|
| `test_open_edit_and_save` | Ctrl+P 打开文件 → 输入 → Ctrl+S → 磁盘内容正确、标签不再是未保存 |
| `test_changes_right_after_opening_are_not_missed` | 页面刚加载完、文件刚打开就改磁盘，不做任何等待 → 树里出现新文件，编辑器静默换成磁盘上的内容 |
| `test_conflict_is_merged_in_the_merge_view` | 有未保存修改时磁盘被改 → 冲突条“对比并合并” → 保存合并结果 → 两边的改动都在 |
| `test_delete_then_undo` | 文件树里按 Delete → 文件进回收站 → Ctrl+Z 撤销 → 原样回来 |
| `test_terminal_runs_the_sentinel_and_echoes` | Ctrl+\` 打开终端 → 输入哨兵命令 → 隔离的 TMPDIR 里出现标记文件，屏幕上有命令输出 |

## 怎么跑

```bash
sh scripts/e2e_docker.sh            # 当前工作区（含未提交的改动）
sh scripts/e2e_docker.sh HEAD       # 只测某个提交
```

脚本用 `mcr.microsoft.com/playwright:v1.63.0-noble` 起一次性容器，代码用 tar 灌进去，不挂载任何宿主目录；容器里装
`uv` 和 `playwright==1.63.0`，再跑前端的 node 单测（tests/js）和这五条用例。根分区可用空间不到 20GB 时脚本直接退出。

默认的 `pytest` 用 `-m 'not live and not e2e'` 排除了它们。不在容器里时（没有 `/.dockerenv`）用例会跳过，
确实要在别处跑时设 `FLYWHL_E2E=1`，并自己装好 `playwright` 和浏览器。

## 约定

- 每个用例起一个真的 `flywhl serve`（mock provider、`--terminal`），HOME、TMPDIR、FLYWHL_HOME 和工作区都在 `tmp_path`；
- 会真正执行的命令只有终端里的无害哨兵：`touch "$TMPDIR/flywhl-e2e-sentinel"`；
- 不写任何破坏性命令，“预期会被拦下”也不行。提交前运行 `sh scripts/payload_check.sh`，必须通过。
