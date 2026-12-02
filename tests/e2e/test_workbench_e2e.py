"""工作台的关键路径：编辑保存、刚打开时的磁盘改动、冲突合并、删除后撤销、终端哨兵回显。

在真的浏览器里按键操作，结果以磁盘（或隔离 TMPDIR 里的哨兵文件）为准。运行方式见 tests/e2e/README.md。
"""

from __future__ import annotations

import pytest

from .conftest import wait_until

pytestmark = pytest.mark.e2e


def open_file(page, name: str) -> None:
    """Ctrl+P 快速打开，等编辑器出来"""
    page.keyboard.press("Control+p")
    page.wait_for_selector(".wb-quickopen input[role=combobox]")
    page.keyboard.type(name)
    page.wait_for_selector(f".wb-quickopen .qo-item:has-text('{name}')")   # 索引是异步读的：等匹配出来再回车
    page.keyboard.press("Enter")
    page.wait_for_selector(f".wb-tab:has-text('{name}')")
    page.locator(".cm-content").first.click()


def test_open_edit_and_save(page, server):
    target = server.ws / "src" / "app.py"
    open_file(page, "app.py")
    page.keyboard.press("Control+End")
    page.keyboard.type("print('b')")
    page.keyboard.press("Control+s")
    wait_until(lambda: target.read_text(encoding="utf-8") == "print('a')\nprint('b')", what="保存后的内容落盘")
    page.wait_for_selector(".wb-tab.dirty", state="detached")


def test_changes_right_after_opening_are_not_missed(page, server):
    """页面是先读内容、后订阅变更的。订阅生效前磁盘上的改动没有事件，靠订阅生效后的核对补上：
    这里不做任何等待就改磁盘，树和干净的编辑器都要跟上。"""
    (server.ws / "just-added.txt").write_text("", encoding="utf-8")   # 树刚列出来就多了一个文件
    page.locator(".wb-tree [role=treeitem]", has_text="just-added.txt").wait_for(timeout=5000)
    target = server.ws / "notes.txt"
    open_file(page, "notes.txt")
    target.write_text("1\n2\n3\n4\n5-disk\n", encoding="utf-8")   # 刚打开就被别人改了，这里没有未保存的修改
    page.locator(".cm-content", has_text="5-disk").first.wait_for(timeout=5000)
    page.wait_for_selector(".wb-conflict:visible", state="detached")   # 静默重载，不出冲突条


def test_conflict_is_merged_in_the_merge_view(page, server):
    target = server.ws / "notes.txt"
    open_file(page, "notes.txt")
    page.keyboard.press("Control+Home")
    page.keyboard.type("X")   # 第一行有未保存的修改
    target.write_text("1\n2\n3\n4\n5-disk\n", encoding="utf-8")   # 同时磁盘上最后一行被别人改了
    page.get_by_role("button", name="对比并合并").click()
    page.get_by_role("button", name="保存合并结果").click()
    wait_until(lambda: target.read_text(encoding="utf-8") == "X1\n2\n3\n4\n5-disk\n", what="两边的改动都合进磁盘")


def test_delete_then_undo(page, server):
    target = server.ws / "old.txt"
    page.locator(".wb-tree [role=treeitem]", has_text="old.txt").click()
    tree = page.locator(".wb-tree")   # 树用 aria-activedescendant：键盘焦点在树本身，不在行上
    tree.focus()
    page.keyboard.press("Delete")
    wait_until(lambda: not target.exists(), what="文件移进回收站")
    page.get_by_text("已移到回收站").first.wait_for()
    tree.focus()
    page.keyboard.press("Control+z")
    wait_until(lambda: target.exists() and target.read_text(encoding="utf-8") == "还在吗\n", what="撤销后文件回到原处")


def test_terminal_runs_the_sentinel_and_echoes(page, server):
    page.keyboard.press("Control+Backquote")
    page.wait_for_selector(".wb-term .xterm")
    page.locator(".wb-term .xterm").first.click()
    # 回显用算术展开：屏幕上出现 E2E-42 说明命令真的跑过，而不是只看到输入的字
    page.keyboard.type('touch "$TMPDIR/flywhl-e2e-sentinel"; echo E2E-$((40+2))')
    page.keyboard.press("Enter")
    wait_until(server.sentinel.exists, what="隔离 TMPDIR 里的哨兵文件")
    # 终端可能用 WebGL 渲染，DOM 里没有文字：直接读 xterm 的缓冲区
    screen = """async () => {
      const { workbenchOf } = await import('/static/ide/shell.js');
      const v = workbenchOf(document.querySelector('.wb').dataset.pid)?.openPanel('bottom', 'terminal')?.active();
      const b = v?.term?.buffer.active;
      const out = [];
      for (let i = 0; b && i < b.length; i++) out.push(b.getLine(i)?.translateToString(true) || '');
      return out.join('\\n');
    }"""
    for _ in range(100):
        if any(line.strip().startswith("E2E-42") for line in page.evaluate(screen).splitlines()):
            break
        page.wait_for_timeout(100)
    else:
        raise AssertionError("终端里没有出现 E2E-42：\n" + page.evaluate(screen)[-2000:])
