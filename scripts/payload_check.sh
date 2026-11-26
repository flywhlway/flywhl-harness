#!/bin/sh
# 会真实执行命令的测试（终端、浏览器端到端）里不许出现破坏性载荷，“预期会被拦下”也不行：
# 这些用例的失败方式就是把载荷真的执行一遍。提交前运行，必须没有命中。
cd "$(dirname "$0")/.." || exit 2
if grep -rnE 'rm -rf|mkfs|dd if=|chmod -R|:\(\)\{' tests/test_terminal*.py tests/e2e; then
  echo "载荷检查：上面这些行有破坏性命令，改成无害哨兵（往隔离的 TMPDIR 里 touch 一个标记文件）" >&2
  exit 1
fi
echo "载荷检查：通过"
