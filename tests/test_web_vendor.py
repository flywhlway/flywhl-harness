"""控制台预打包的第三方前端库（web/vendor/）：清单与文件逐个对得上、体积在预算内、离线可用、CSP 下能跑、随静态目录提供。

重新生成用 ``cd scripts/vendor && npm ci --ignore-scripts && node build.mjs``；这里只核对入库的产物，不需要 Node。"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import httpx

from flywhl_harness.server.app import create_app

from .conftest import make_harness

VENDOR = Path(__file__).resolve().parents[1] / "src" / "flywhl_harness" / "web" / "vendor"
BUDGET = int(2.5 * 1024 * 1024)


def _manifest() -> dict:
    return json.loads((VENDOR / "MANIFEST.json").read_text())


def test_manifest_matches_every_file():
    m = _manifest()
    on_disk = {p.relative_to(VENDOR).as_posix() for p in VENDOR.rglob("*") if p.is_file()} - {"MANIFEST.json"}
    assert on_disk == set(m["files"]), "web/vendor/ 里的文件与 MANIFEST.json 不一致：重新运行 build.mjs"
    for rel, meta in m["files"].items():
        data = (VENDOR / rel).read_bytes()
        assert len(data) == meta["bytes"] and hashlib.sha256(data).hexdigest() == meta["sha256"], rel
    assert sum(x["bytes"] for x in m["files"].values()) == m["total_bytes"] <= BUDGET


def test_every_bundled_package_has_its_license():
    m = _manifest()
    lic = (VENDOR / "LICENSES.txt").read_text()
    for name, ver in m["packages"].items():
        assert f"=== {name}@{ver}" in lic
    assert {"@codemirror/state", "@codemirror/merge", "@xterm/xterm", "@xterm/addon-webgl"} <= set(m["packages"])
    # 版本与 scripts/vendor/package.json 的精确锁定一致（没有 ^ ~ 范围）
    pkg = Path(__file__).resolve().parents[1] / "scripts" / "vendor" / "package.json"
    if pkg.exists():
        wanted = json.loads(pkg.read_text())["devDependencies"]
        for name, ver in wanted.items():
            assert re.fullmatch(r"\d+\.\d+\.\d+", ver), f"{name} 没有精确锁定版本"
            if name in m["packages"]:
                assert m["packages"][name] == ver


def test_vendor_code_is_offline_and_csp_safe():
    """控制台 CSP 是 script-src 'self'（不放行 eval），而且不能依赖任何外部地址。"""
    for p in VENDOR.rglob("*.js"):
        text = p.read_text()
        assert not re.search(r"new Function\(|(?<![.\w])eval\(", text), p.name
        urls = set(re.findall(r"https?://[\w./-]+", text))
        assert urls <= {"http://www.w3.org/1999/xhtml", "http://www.w3.org/2000/svg"}, (p.name, urls)


async def test_vendor_is_served_as_javascript(tmp_path):
    app = create_app(make_harness(tmp_path, ["好"]), auto_recover=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765") as c:
        js = await c.get("/static/vendor/cm.js")
        css = await c.get("/static/vendor/xterm.css")
        chunk = next(iter(r for r in _manifest()["files"] if r.startswith("chunks/")))
        part = await c.get(f"/static/vendor/{chunk}")
    assert js.status_code == 200 and "javascript" in js.headers["content-type"]
    assert css.status_code == 200 and "text/css" in css.headers["content-type"]
    assert part.status_code == 200
