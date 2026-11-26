"""插件：安装记录、版本目录、确认、启停与运行时（hook、MCP）。完整实现见后续提交。"""

from __future__ import annotations

from typing import Any


class PluginHost:
    def __init__(self, harness: Any):
        self.harness = harness

    def views(self) -> list[Any]:
        return []
