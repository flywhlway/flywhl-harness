"""控制台前端纯函数的单测（tests/js/*.test.mjs，node --test）。没装 Node 的环境跳过。

被测模块不碰 DOM、不读写文件、不起子进程；这里只是用 Node 把它们跑一遍。HOME、TMPDIR 指到临时目录。"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
UNITS = sorted((ROOT / "tests" / "js").glob("*.test.mjs"))


@pytest.mark.skipif(shutil.which("node") is None, reason="没有 Node")
@pytest.mark.parametrize("unit", UNITS, ids=[p.name for p in UNITS])
def test_js_unit(unit: Path, tmp_path: Path):
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path), "TMPDIR": str(tmp_path), "NODE_NO_WARNINGS": "1"}
    r = subprocess.run(["node", "--test", str(unit)], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout[-4000:] + r.stderr[-2000:]
