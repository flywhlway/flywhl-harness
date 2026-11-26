"""工作台的四条关键路径：编辑保存、冲突合并、删除后撤销、终端哨兵回显。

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


def wait_for_live_events(page, server) -> None:
    """等文件推送真正生效再改磁盘。服务端在第一次订阅时才起监听，没有就绪信号：
    页面刚加载完就写文件，改动可能落在监听生效之前而收不到。这里在根目录新建探针文件，等它出现在树里。
    探针自己也可能被漏掉，没出现就换个名字再建：树只对新建、删除重新列目录，同一个文件再写一次只算修改"""
    probes = page.locator(".wb-tree [role=treeitem]", has_text="probe-")
    for i in range(20):
        (server.ws / f"probe-{i}.txt").write_text("", encoding="utf-8")
        for _ in range(10):   # 每个探针等 1 秒
            if probes.count():
                return
            page.wait_for_timeout(100)
    raise AssertionError("20 秒内文件推送都没有生效")


def test_conflict_is_merged_in_the_merge_view(page, server):
    target = server.ws / "notes.txt"
    wait_for_live_events(page, server)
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
