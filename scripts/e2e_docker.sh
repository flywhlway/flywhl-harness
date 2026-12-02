#!/bin/sh
# 在一次性的 Playwright 容器里跑工作台的浏览器端到端测试（tests/e2e）和前端 node 单测（tests/js）。
#
#   sh scripts/e2e_docker.sh            # 当前工作区（含未提交的改动和未跟踪的新文件）
#   sh scripts/e2e_docker.sh <git-ref>  # 只测某个提交，例如 HEAD
#
# 容器不挂载任何宿主目录：代码用 tar 灌进去，跑完连同容器一起删掉。
# 容器里会从 Ubuntu 官方源装 python3-venv，从 PyPI 装 uv 和 playwright（都锁定版本）。
set -eu

IMAGE=mcr.microsoft.com/playwright:v1.63.0-noble
PLAYWRIGHT=1.63.0
UV=0.10.10
MIN_FREE_GB=20

cd "$(dirname "$0")/.."

# 磁盘余量不够时不跑：镜像 2.5GB，容器里装依赖还要 1GB 左右
free_kb=$(df -Pk / | awk 'NR==2 {print $4}')
df -h / | tail -1
if [ "$free_kb" -lt $((MIN_FREE_GB * 1024 * 1024)) ]; then
  echo "根分区可用空间不到 ${MIN_FREE_GB}GB，不跑容器" >&2
  exit 2
fi

if [ $# -gt 0 ]; then
  src() { git archive --format=tar "$1"; }
else
  src() { git ls-files -z --cached --others --exclude-standard | COPYFILE_DISABLE=1 tar --null -T - -cf -; }
fi

src "$@" | docker run -i --rm --init --ipc=host -e PLAYWRIGHT="$PLAYWRIGHT" -e UV="$UV" "$IMAGE" bash -c '
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive PIP_DISABLE_PIP_VERSION_CHECK=1 UV_LINK_MODE=copy
mkdir -p /work && cd /work && tar -xf -
echo "== 安装 python3-venv、uv ${UV}、playwright ${PLAYWRIGHT}"
apt-get update -qq >/dev/null && apt-get install -y -qq python3-venv >/dev/null
python3 -m venv /opt/boot && /opt/boot/bin/pip install -q "uv==${UV}"
/opt/boot/bin/uv sync -q --locked --all-extras
/opt/boot/bin/uv pip install -q "playwright==${PLAYWRIGHT}"
echo "== 前端 node 单测（$(node --version)）"
if ! NODE_NO_WARNINGS=1 node --test tests/js/*.test.mjs >/tmp/node.log 2>&1; then cat /tmp/node.log; exit 1; fi
grep -E "^ℹ (tests|pass|fail)" /tmp/node.log
echo "== 浏览器端到端测试"
.venv/bin/python -m pytest -q -p no:cacheprovider -m e2e tests/e2e
'
