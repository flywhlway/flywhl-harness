"""控制台的文件工作台（web/ide/）：模块之间的导入都能解析、入口挂好、HTML 预览的沙箱不放脚本、每类预览样例的 raw 类型。

浏览器里的交互（键盘操作、1 万条目录首屏、外部修改推送、主题）用预览工具手工验证；这里只核对不需要浏览器就能确定的部分。
不执行任何命令。"""

from __future__ import annotations

import re
import shutil
from pathlib import Path

import httpx
import pytest

from flywhl_harness.runtime.projects import HarnessPool, ServeOverrides
from flywhl_harness.server.app import create_app

from .conftest import make_harness

WEB = Path(__file__).resolve().parents[1] / "src" / "flywhl_harness" / "web"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "ide"
ORIGIN = "http://127.0.0.1:8765"

# import x from "y" / export { x } from "y" / import "y" / import("y")
_IMPORT = re.compile(r"""(?:\bfrom\s*|\bimport\s*\(?\s*)["']([^"']+)["']""")


def _modules() -> list[Path]:
    return [p for p in WEB.rglob("*.js") if "vendor" not in p.relative_to(WEB).parts]


def test_every_module_import_resolves_to_a_shipped_file():
    seen = 0
    for mod in _modules():
        for spec in _IMPORT.findall(mod.read_text(encoding="utf-8")):
            seen += 1
            # 只许相对路径：没有裸包名（没有打包器），也没有 CDN
            assert spec.startswith(("./", "../")), f"{mod.relative_to(WEB)} 导入了 {spec!r}"
            target = (mod.parent / spec).resolve()
            assert target.is_file(), f"{mod.relative_to(WEB)} 导入的 {spec} 不存在"
            assert WEB in target.parents, f"{mod.relative_to(WEB)} 导入了 web 目录以外的 {spec}"
    assert seen > 50


def test_workbench_is_wired_into_the_console():
    index = (WEB / "index.html").read_text(encoding="utf-8")
    assert 'id="workbench"' in index
    app = (WEB / "app.js").read_text(encoding="utf-8")
    assert '"./ide/shell.js"' in app


def test_html_preview_never_lets_the_document_run_scripts():
    """HTML 预览的 iframe 只给 allow-same-origin（否则导航时就是不透明源，被 frame-ancestors 'self' 拦成空白）；
    脚本由 iframe 的 sandbox 和响应头里的 CSP sandbox 双重禁止。任何前端模块都不许给 allow-scripts。"""
    values = []
    for mod in _modules():
        for v in re.findall(r"""\bsandbox\s*[:=]\s*["'`]([^"'`]*)["'`]""", mod.read_text(encoding="utf-8")):
            if re.fullmatch(r"(\s*allow-[a-z-]+)*\s*", v):   # iframe 的 sandbox 值（设置页里的 sandbox: "off" 是配置项，不算）
                values.append((mod.relative_to(WEB).as_posix(), v))
    assert ("ide/preview.js", "allow-same-origin") in values
    for where, v in values:
        assert set(v.split()) <= {"allow-same-origin"}, f"{where} 的 sandbox 放开了 {v!r}"


@pytest.fixture
def app_fixtures(tmp_path):
    ws = tmp_path / "ws"
    shutil.copytree(FIXTURES, ws)
    h = make_harness(ws, ["好"])
    pool = HarnessPool(h, overrides=ServeOverrides(provider="mock"), auto_recover=False)
    pool.start()
    return create_app(h, auto_recover=False, pool=pool)


EXPECTED = {
    "image.png": "image/png",
    "vector.svg": "image/svg+xml",
    "doc.pdf": "application/pdf",
    "sound.wav": "audio/wav",
    "clip.webm": "video/webm",
    "table.csv": "text/plain",
    "data.json": "text/plain",
    "readme.md": "text/plain",
    "page.html": "text/plain",
    "code.py": "text/plain",
    "script.sh": "text/plain",
    "Dockerfile": "text/plain",
    "crlf.txt": "text/plain",
    "blob.bin": "application/octet-stream",
}


def test_every_fixture_has_an_expectation():
    assert {p.name for p in FIXTURES.iterdir()} == set(EXPECTED)


async def test_fixture_raw_types_and_read_shapes(app_fixtures):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_fixtures), base_url=ORIGIN) as c:
        for name, ctype in EXPECTED.items():
            r = await c.get("/api/fs/raw", params={"path": name})
            assert r.status_code == 200, name
            assert r.headers["content-type"].split(";")[0] == ctype, name
            assert r.headers["x-content-type-options"] == "nosniff"
            assert r.content == (FIXTURES / name).read_bytes(), name
        render = await c.get("/api/fs/raw", params={"path": "page.html", "render": 1})
        assert render.headers["content-type"].startswith("text/html")
        assert render.headers["content-security-policy"].startswith("sandbox;")
        crlf = (await c.get("/api/fs/read", params={"path": "crlf.txt"})).json()
        assert crlf["eol"] == "crlf" and crlf["text"] == "line one\r\nline two\r\nline three\r\n"
        blob = (await c.get("/api/fs/read", params={"path": "blob.bin"})).json()
        assert blob["binary"] is True
        data = (await c.get("/api/fs/read", params={"path": "data.json"})).json()
        assert data["binary"] is False and '"中文"' in data["text"]
