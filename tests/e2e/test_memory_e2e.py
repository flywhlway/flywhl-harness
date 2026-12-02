"""「记忆」页的关键路径：新建、删除后撤销、编辑用户指令。结果以隔离的 FLYWHL_HOME 里的文件为准。

不执行任何命令，只点页面。运行方式见 tests/e2e/README.md。
"""

from __future__ import annotations

import pytest

from .conftest import wait_until

pytestmark = pytest.mark.e2e


def open_memory(page) -> None:
    page.get_by_role("link", name="记忆").click()
    page.wait_for_selector("#mem-list")


def project_file(server, name: str):
    hits = list((server.fhome / "memory" / "projects").glob(f"*/{name}.md"))
    return hits[0] if hits else None


def test_create_delete_and_undo(page, server):
    open_memory(page)
    page.get_by_role("button", name="新建记忆").click()
    page.locator("#me-name").fill("e2e-note")
    page.locator("#me-desc").fill("端到端测试写的一条项目记忆")
    page.locator("#me-content").fill("正文第一行\n**Why:** 验收用")
    page.locator(".dialog").get_by_role("button", name="保存", exact=True).click()
    page.get_by_text("已新建记忆").first.wait_for()
    wait_until(lambda: project_file(server, "e2e-note") is not None, what="记忆文件落盘")
    path = project_file(server, "e2e-note")
    assert "origin: user" in path.read_text(encoding="utf-8")

    page.get_by_role("button", name="删除 e2e-note").click()
    page.locator(".dialog").get_by_role("button", name="删除", exact=True).click()
    wait_until(lambda: not path.exists(), what="记忆移进回收站")
    page.get_by_role("button", name="撤销").click()
    wait_until(lambda: path.exists(), what="撤销后记忆回到原处")
    page.locator("#mem-list .mem-row[data-ref='project/e2e-note']").wait_for()


def test_edit_user_instructions(page, server):
    open_memory(page)
    box = page.get_by_role("textbox", name="用户指令")
    box.wait_for()
    box.fill("- 回复用简体中文\n")
    page.locator("#mem-ins-save").click()
    page.get_by_text("已保存用户指令").first.wait_for()
    wait_until(lambda: (server.fhome / "AGENTS.md").exists()
               and (server.fhome / "AGENTS.md").read_text(encoding="utf-8") == "- 回复用简体中文\n",
               what="用户指令落盘")
