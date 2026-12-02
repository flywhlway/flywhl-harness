"""命令行：``flywhl skills …`` 与 ``flywhl plugin …``。不建 Harness：不连模型、不起 MCP、不跑插件的 hook。

启用插件在终端里同样是确认：交互时先打印确认页，再要求输入 y；非交互（管道、脚本）时必须带 ``--digest``，
而且要和确认页上的摘要一致。

插件、市场和技能文件里来的字符串一律先过 ``safe``：控制字符（含 ESC）、双向覆盖、零宽字符和行分隔符换成转义写法，
不让插件在终端上改颜色、回车覆盖、伪造确认页的行。只有文件正文和更新的差异保留换行与制表符。
"""

from __future__ import annotations

import argparse
import sys
import unicodedata
from pathlib import Path
from typing import Any, Callable

from ..config import HarnessConfig, is_workspace_trusted
from . import market as mk
from . import plugins as pl
from .catalog import SOURCE_LABEL, discover, user_commands_dir, user_skills_dir
from .plugins import PluginError
from .spec import read_regular

Color = Callable[[str, str], str]


def _plain(_c: str, text: str) -> str:
    return text


def safe(text: Any, *, multiline: bool = False) -> str:
    s = str(text)
    if s.isprintable():
        return s
    out = []
    for ch in s:
        if multiline and ch in "\n\t":
            out.append(ch)
            continue
        cat = unicodedata.category(ch)
        out.append(ch.encode("unicode_escape").decode("ascii") if cat[0] == "C" or cat in ("Zl", "Zp") else ch)
    return "".join(out)


def _scrub(obj: Any) -> Any:
    """确认页的数据整个过一遍：只有 ``diff`` 保留换行。"""
    if isinstance(obj, dict):
        return {k: safe(v, multiline=True) if k == "diff" and isinstance(v, str) else _scrub(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_scrub(v) for v in obj]
    return safe(obj) if isinstance(obj, str) else obj


def _status(sk: Any) -> str:
    if sk.error:
        return f"读不懂：{safe(sk.error)}"
    if sk.shadowed_by:
        return f"被{safe(sk.shadowed_by)}遮蔽"
    if sk.disabled:
        return f"已停用：{safe(sk.disabled)}"
    flags = [] if sk.model_invocable else ["只能 /名字 调用"]
    if not sk.user_invocable:
        flags.append("不能 /名字 调用")
    if sk.allowed_tools and sk.preauth:
        flags.append("带预授权")
    return "；".join(flags) or "可用"


def cmd_skills(args: argparse.Namespace, cfg: HarnessConfig, c: Color = _plain) -> int:
    ws = Path(cfg.workspace).expanduser().resolve()
    trusted = cfg.trust_workspace or is_workspace_trusted(ws)
    views = _plugin_views(cfg)
    cat = discover(ws, trusted=trusted, cfg=cfg.skills, plugins=views)
    if args.action == "path":
        print(f"用户技能：{user_skills_dir()}")
        print(f"用户命令：{user_commands_dir()}")
        print(f"插件：{pl.plugins_dir()}")
        for r in cat.roots:
            print(f"  {SOURCE_LABEL.get(r.source, r.source):<6} {safe(r.path)}{'' if r.trusted else '（不可信）'}")
        return 0
    if args.action == "show":
        if not args.target:
            raise SystemExit("flywhl skills show 要给技能名（插件技能写 插件:名字）")
        sk = cat.lookup(args.target)
        if sk is None:
            print(c("red", f"✗ 没有名为 {safe(args.target)} 的技能"), file=sys.stderr)
            return 1
        print(c("bold", f"{safe(sk.name)}  [{SOURCE_LABEL.get(sk.source, sk.source)}{'' if sk.trusted else '，不可信'}]  "
                        f"{_status(sk)}"))
        print(f"文件：{safe(sk.path)}")
        if sk.allowed_tools:
            print(f"allowed-tools：{safe('、'.join(sk.allowed_tools))}{'' if sk.preauth else '（这个来源不预授权）'}")
        for w in [*sk.warnings, *sk.unsupported]:
            print(c("yellow", f"! {safe(w)}"))
        print()
        print(safe(read_regular(sk.path, 512 * 1024).decode("utf-8", "replace"), multiline=True))
        return 0
    if not cfg.load_skills:
        print(c("yellow", "! 配置里关闭了技能（load_skills = false）：下面的技能现在不会进上下文"))
    groups: dict[str, list[Any]] = {}
    for sk in cat.items:
        groups.setdefault(sk.source, []).append(sk)
    for src in ("user", "plugin", "extra", "project"):
        items = groups.get(src) or []
        if not items:
            continue
        print(c("bold", f"{SOURCE_LABEL.get(src, src)}：{len(items)} 个"))
        for sk in items:
            mark = "" if sk.trusted else c("yellow", "（不可信）")
            print(f"  {safe(sk.name):<32} {_status(sk) if not sk.usable else safe((sk.description or '')[:80])}{mark}")
    for p in cat.problems:
        print(c("yellow", f"! {safe(p)}"))
    if not cat.items:
        print(f"没有技能。放一个 {user_skills_dir()}/<名字>/SKILL.md，或在项目的 .claude/skills/ 里放")
    return 0


def _plugin_views(cfg: HarnessConfig) -> list[Any]:
    """只读安装记录、核对摘要，不注册 hook：技能目录需要的那部分。"""
    if not cfg.skills.plugins:
        return []
    out = []
    try:
        records = pl.Registry().load()
    except (OSError, ValueError):
        return []
    for pid, rec in sorted(records.items()):
        if not rec.get("enabled"):
            continue
        try:
            root = pl._abs(rec["path"])
            if pl.tree_digest(root) != rec.get("confirmed"):
                continue
            m = pl.read_manifest(root, fallback_name=rec.get("name"))
        except (OSError, PluginError):
            continue
        out.append(pl.PluginView(pid, m.name, root, pl.data_dir(pid, "hook"), m.skill_dirs, m.command_paths))
    return out


# ====================================================================== plugin
def _print_review(rv: dict[str, Any], c: Color) -> None:
    head = f"{rv['id']}  版本 {rv['version']}  {rv['files']} 个文件，{rv['bytes'] // 1024}KB"
    print(c("bold", head))
    if rv.get("description"):
        print(f"  {rv['description']}")
    if not rv["intact"]:
        print(c("red", "✗ 版本目录和安装时的摘要对不上：不要启用，卸载后重新安装"))
    print(f"摘要：{rv['digest']}")
    if rv.get("pending"):
        d = rv.get("diff") or {}
        print(c("yellow", f"! 这是待确认的更新：新增 {len(d.get('added', []))}、删除 {len(d.get('removed', []))}、"
                          f"修改 {len(d.get('changed', []))} 个文件"))
        for t in d.get("text_diffs", [])[:10]:
            print(t["diff"])
    print(c("bold", f"技能与命令（{len(rv['skills'])}）："))
    for s in rv["skills"]:
        extra = f"  allowed-tools：{'、'.join(s['allowed_tools'])}" if s["allowed_tools"] else ""
        print(f"  {s['name']:<32} {s['description'][:60]}{extra}")
        for w in s["warnings"]:
            print(c("yellow", f"    ! {w}"))
    if rv["hooks"]:
        print(c("bold", f"hooks（{len(rv['hooks'])}）："))
        for h in rv["hooks"]:
            state = "会运行" if h["runs"] else f"不运行：{h['why']}"
            print(f"  {h['event']:<16} matcher={h['matcher']:<12} {state}\n    {h['command']}")
    if rv["mcp"]:
        print(c("bold", f"MCP 服务器（{len(rv['mcp'])}）："))
        for m in rv["mcp"]:
            if not m["runs"]:
                print(f"  {m['name']}：不运行，{m['why']}")
                continue
            print(f"  {m['name']}：{m['command']} {' '.join(m['args'])}")
            if m["env"]:
                print(f"    环境变量：{'、'.join(m['env'])}")
            if m["expands"]:
                print(c("yellow", f"    展开的变量：{'、'.join(m['expands'])}（启动时把这些变量的值交给它）"))
    if rv["unsupported"]:
        print(c("yellow", f"不支持的组件：{'、'.join(rv['unsupported'])}"))
    for w in rv["warnings"]:
        print(c("yellow", f"! {w}"))
    for n in rv["notes"]:
        print(f"· {n}")


def _review(pid: str, cfg: HarnessConfig) -> dict[str, Any]:
    from ..tools.confine import Confinement

    box = Confinement.from_config(cfg.permissions, [])
    return _scrub(pl.review(pid, network=cfg.skills.plugin_network, sandbox={"level": box.level, "network": box.network},
                            user_servers=set(cfg.mcp_servers)))


async def cmd_plugin(args: argparse.Namespace, cfg: HarnessConfig, c: Color = _plain) -> int:
    act, target = args.action, args.target
    try:
        if act == "marketplace":
            return await _marketplace(args, c)
        if act == "list":
            records = pl.Registry().load()
            if not records:
                print("没有安装插件。flywhl plugin install <目录 | 名字@市场>")
            for pid, r in sorted(records.items()):
                state = "已启用" if r.get("enabled") else "未启用"
                if r.get("pending"):
                    state += "，有待确认的更新"
                print(f"  {safe(pid):<36} {safe(r.get('version', '')):<12} {state}")
            if not cfg.skills.plugins:
                print(c("yellow", "! 用户配置里关闭了插件（skills.plugins = false）"))
            return 0
        if act == "prune":
            removed = pl.prune()
            print(f"清理了 {len(removed)} 个版本目录" + (f"：{safe('、'.join(removed))}" if removed else ""))
            return 0
        if not target:
            raise SystemExit(f"flywhl plugin {act} 要给目标")
        if act == "validate":
            root = Path(target).expanduser()
            entries = pl.scan_tree(root)
            m = pl.read_manifest(root, fallback_name=root.name)
            print(f"✓ {safe(m.name)} {safe(m.version)}：{len(entries)} 个文件，摘要 {pl.digest_of(entries)}")
            for w in m.warnings:
                print(c("yellow", f"! {safe(w)}"))
            for u in m.unsupported:
                print(c("yellow", f"! 不支持：{safe(u)}"))
            return 0
        if act == "install":
            if "@" in target and not Path(target).expanduser().exists():
                name, alias = target.split("@", 1)
                rec = await mk.install(alias, name)
            else:
                rec = pl.install(Path(target).expanduser())
            print(f"已安装 {safe(rec['id'])}（未启用）。看确认页并启用：flywhl plugin enable {safe(rec['id'])}")
            return 0
        if act == "show":
            _print_review(_review(target, cfg), c)
            return 0
        if act == "enable":
            rv = _review(target, cfg)
            if args.digest:
                digest = args.digest
            elif sys.stdin.isatty():
                _print_review(rv, c)
                if input("确认启用这个插件？输入 y 确认：").strip().lower() != "y":
                    print("没有启用")
                    return 1
                digest = rv["digest"]
            else:
                _print_review(rv, c)
                print(c("red", f"✗ 非交互运行要带 --digest（确认页上的摘要）：flywhl plugin enable {target} --digest {rv['digest']}"),
                      file=sys.stderr)
                return 1
            pl.enable(target, digest)
            print(f"已启用 {target}。正在运行的控制台会在空闲时重建，hook 与 MCP 随之生效")
            return 0
        if act == "disable":
            pl.disable(target)
            print(f"已停用 {target}（立即生效）")
            return 0
        if act == "update":
            out = await mk.update(target)
            msg = {"latest": "已是最新", "replaced": "已更新（还没启用过，启用时照常确认）",
                   "pending": "有新版本，确认前仍用旧版本：flywhl plugin enable " + target}[out["status"]]
            print(f"{target}：{msg}")
            return 0
        if act == "uninstall":
            pl.uninstall(target, keep_data=args.keep_data)
            print(f"已卸载 {target}" + ("，保留了数据目录" if args.keep_data else ""))
            return 0
    except PluginError as e:
        print(c("red", f"✗ {safe(e)}"), file=sys.stderr)
        return 1
    raise SystemExit(f"不认识的操作 {act}")


async def _marketplace(args: argparse.Namespace, c: Color) -> int:
    sub, target = args.target, args.extra
    if sub == "list" or sub is None:
        for m in mk.listing():
            src = m["source"].get("path") or m["source"].get("url")
            print(f"  {safe(m['alias']):<24} {safe(src)}  {safe(m.get('commit', '')[:12])}")
        return 0
    if not target:
        raise SystemExit(f"flywhl plugin marketplace {sub} 要给目标")
    if sub == "add":
        m = await mk.add(target, alias=args.name)
        print(f"已添加市场 {safe(m['alias'])}。浏览：flywhl plugin marketplace browse {safe(m['alias'])}")
    elif sub == "update":
        m = await mk.refresh(target)
        print(f"{target}：{'本地目录就地引用，不用更新' if m['status'] == 'in_place' else '已更新到 ' + m['commit'][:12]}")
    elif sub == "remove":
        mk.remove(target)
        print(f"已移除市场 {target}")
    elif sub == "browse":
        for e in mk.browse(target):
            state = "已启用" if e["enabled"] else "已安装" if e["installed"] else ""
            print(f"  {safe(e['id']):<36} {state:<6} {safe(e['description'][:70])}")
    else:
        raise SystemExit(f"不认识的操作 marketplace {sub}")
    return 0


def add_parsers(sub: Any, common: argparse.ArgumentParser) -> None:
    sp = sub.add_parser("skills", parents=[common], help="查看技能")
    sp.add_argument("action", nargs="?", default="list", choices=["list", "show", "path"],
                    help="list：按来源列出；show：看一个技能的全文；path：技能放在哪")
    sp.add_argument("target", nargs="?", help="show：技能名（插件技能写 插件:名字）")
    sp.set_defaults(fn_name="skills")
    sp = sub.add_parser("plugin", parents=[common], help="安装、确认、启停、更新插件；管理市场（实验性，命令后续可能调整）")
    sp.add_argument("action", choices=["list", "show", "install", "enable", "disable", "update", "uninstall", "validate",
                                       "prune", "marketplace"],
                    help="show：确认页；enable：确认并启用；validate：检查一个插件目录；marketplace：add|list|update|remove|browse")
    sp.add_argument("target", nargs="?", help="插件 id（名字@市场）、目录，或 marketplace 的子操作")
    sp.add_argument("extra", nargs="?", help="marketplace 子操作的目标：来源或别名")
    sp.add_argument("--digest", help="enable：确认页上的摘要（非交互运行必须给）")
    sp.add_argument("--keep-data", action="store_true", help="uninstall：保留插件的数据目录")
    sp.add_argument("--name", help="marketplace add：本地别名（默认取 marketplace.json 的 name）")
    sp.set_defaults(fn_name="plugin")


__all__ = ["add_parsers", "cmd_plugin", "cmd_skills"]
