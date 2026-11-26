"""技能与插件：Agent Skills 格式的技能（SKILL.md），以及打包、分发它们的 Claude Code 兼容插件与市场。

- ``spec``：SKILL.md 的解析、字段校验与正文渲染；
- ``catalog``：从用户、项目、插件三个来源发现技能，处理同名遮蔽与停用；
- ``context``：按会话冻结的技能清单、变化提醒、压缩后保留；
- ``tool``：模型加载技能的 ``skill`` 工具，以及用户 ``/名字`` 调用的展开；
- ``plugins`` / ``market``：插件的安装、启停、确认、更新与市场。

架构与取舍见 docs/advanced/skills.md。
"""
