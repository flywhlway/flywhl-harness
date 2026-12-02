"""工作台的浏览器端到端测试（Playwright）。

- 标记 ``e2e``，默认的 ``pytest`` 不跑；只在一次性容器里运行，见 tests/e2e/README.md；
- 每个测试起一个真的 ``flywhl serve``（mock provider、集成终端打开），HOME、TMPDIR、FLYWHL_HOME 和工作区都在 tmp_path；
- 会真正执行的命令只有终端里的无害哨兵（往隔离的 TMPDIR 里 touch 一个标记文件）。
"""

from __future__ import annotations

import os
import secrets
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

# 浏览器和 shell 都是真的：不在一次性容器里时默认不跑，免得在宿主机上误开
IN_CONTAINER = Path("/.dockerenv").exists() or os.environ.get("FLYWHL_E2E") == "1"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _seed(ws: Path) -> None:
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "app.py").write_text("print('a')\n", encoding="utf-8")
    (ws / "notes.txt").write_text("1\n2\n3\n4\n5\n", encoding="utf-8")
    (ws / "old.txt").write_text("还在吗\n", encoding="utf-8")


@pytest.fixture
def server(tmp_path: Path):
    if not IN_CONTAINER:
        pytest.skip("浏览器端到端测试只在一次性容器里跑（或设 FLYWHL_E2E=1）")
    # 名字带 srv- 前缀：tests/conftest.py 已经在 tmp_path 下建了 home 等目录给测试进程自己用
    ws, home, tmp, fhome = (tmp_path / n for n in ("srv-ws", "srv-home", "srv-tmp", "srv-flywhl"))
    for d in (home, tmp, fhome):
        d.mkdir()
    _seed(ws)
    token, port = secrets.token_hex(16), _free_port()   # 不用 token_urlsafe：可能以 - 开头，命令行会当成选项
    env = {**os.environ, "HOME": str(home), "TMPDIR": str(tmp), "FLYWHL_HOME": str(fhome)}
    flywhl = Path(sys.executable).with_name("flywhl")
    log = (tmp_path / "serve.log").open("wb")
    proc = subprocess.Popen([str(flywhl), "serve", "-w", str(ws), "--provider", "mock", "--terminal",
                             "--port", str(port), "--token", token],
                            cwd=ws, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    base = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 30
    while True:
        try:
            if httpx.get(f"{base}/api/info", headers={"Authorization": f"Bearer {token}"}, timeout=1).status_code == 200:
                break
        except httpx.HTTPError:
            pass
        if proc.poll() is not None or time.monotonic() > deadline:
            log.close()
            pytest.fail("flywhl serve 没起来：\n" + (tmp_path / "serve.log").read_text(errors="replace")[-3000:])
        time.sleep(0.2)
    yield SimpleNamespace(base=base, token=token, ws=ws, tmp=tmp, fhome=fhome, sentinel=tmp / "flywhl-e2e-sentinel")
    proc.send_signal(signal.SIGTERM)
    try:
        proc.wait(15)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(5)
    log.close()


@pytest.fixture(scope="session")
def browser():
    if not IN_CONTAINER:
        pytest.skip("浏览器端到端测试只在一次性容器里跑（或设 FLYWHL_E2E=1）")
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as pw:
        b = pw.chromium.launch()
        yield b
        b.close()


@pytest.fixture
def page(browser, server):
    """已登录、停在工作台的页面；测试结束时断言页面脚本没有报错"""
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    p = ctx.new_page()
    errors: list[str] = []
    p.on("pageerror", lambda e: errors.append(str(e)))
    p.goto(f"{server.base}/?token={server.token}#/ide")
    p.wait_for_selector(".wb-tree [role=treeitem]")
    yield p
    ctx.close()
    assert not errors, f"页面脚本报错：{errors}"


def wait_until(cond, timeout: float = 10, what: str = "") -> None:
    """轮询磁盘之类浏览器外的状态"""
    deadline = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > deadline:
            raise AssertionError(f"等了 {timeout} 秒还没有：{what}")
        time.sleep(0.1)
