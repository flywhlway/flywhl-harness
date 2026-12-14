"""控制台的配置编辑：字段表、类型校验、放宽判定、密钥打码、TOML 写入、来源追踪。

- **只写用户配置** ``~/.flywhl/config.toml``。项目配置属于仓库，写了会出现在 git diff 里，也绕开“项目配置只能收紧”；
- **字段表覆盖每一项**：``FIELDS`` 与 ``HarnessConfig`` 的叶子字段一一对应，新增字段没登记时测试失败；
- **放宽要确认**：``loosened`` 比较新旧用户配置，列出放宽的设置。确认时客户端回传这份清单的 ``digest``，
  服务端重算后必须一致：确认的内容就是生效的内容；
- **密钥不出服务端**：``api_key``、hook / MCP ``env`` 里名字像密钥的值换成 ``MASK``，保存时还原成原值；
- **写文件**：自带的序列化器（只覆盖配置用到的类型），写完用 ``tomllib`` 读回逐项比对；旧文件先备份成
  ``config.toml.bak``，再原子替换，权限 0600。文件里的注释不保留。
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import math
import os
import re
import tomllib
from dataclasses import asdict, dataclass, fields, is_dataclass
from pathlib import Path
from typing import Any, Iterable

from .config import (DURABILITY_LEVELS, FETCH_BACKENDS, FETCH_SCOPES, PROFILE_NAMES, WEB_BACKENDS, WEB_LEVELS, HarnessConfig,
                     HookConfig, _merge, apply_profile, check_mcp_server, check_web, flywhl_home, native_web_search,
                     web_rank)

MASK = "<已隐藏>"
POLICIES = ("full", "safe", "readonly")
MISSING = "missing"          # 文件不存在时的“内容摘要”

_TIGHTENING_RULE = re.compile(r"^\s*(deny|ask)\s*:")
_SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|PASSWD|PASSPHRASE|CREDENTIAL|AUTH|COOKIE", re.I)


class ConfigConflict(Exception):
    """用户配置在读取之后被别处改过。"""


# ====================================================================== 字段表
GROUPS = (
    ("profile", "档位"), ("model", "模型与供应商"), ("prompt", "提示词与项目指令"), ("memory", "长期记忆"), ("skills", "技能与插件"), ("runtime", "运行时"), ("context", "上下文管理"),
    ("budget", "预算与限额"), ("loop_guard", "循环检测"), ("permissions", "权限与审批"), ("sandbox", "沙箱与网络"),
    ("web", "联网"), ("extensions", "hook 与 MCP"),
)


@dataclass(frozen=True)
class Field:
    key: str                         # 点分路径：budget.max_turns
    group: str
    label: str
    help: str = ""
    kind: str = ""                   # bool | int | float | str | text | enum | list | json | secret
    choices: tuple[Any, ...] = ()    # enum 的取值；list 的可选项（web.backends）
    suggest: tuple[str, ...] = ()    # str 的常用取值（不限定）
    nullable: bool = False
    lo: float | None = None          # 数值下限
    hi: float | None = None
    lo_open: bool = False            # True：必须大于 lo
    readonly: str = ""               # 非空 = 界面不能改，写明原因
    scope: str = "run"               # run：下一次运行起生效；session：新建的会话起生效
    default: Any = None

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if v not in ((), "", None) or k in ("default", "nullable")}


def _f(key: str, group: str, label: str, help: str = "", **kw: Any) -> dict[str, Any]:
    return {"key": key, "group": group, "label": label, "help": help, **kw}


def _provider_choices() -> tuple[str, ...]:
    from .llm.profiles import PROFILES

    return ("auto", *PROFILES)


_POS = {"lo": 0, "lo_open": True}
_NONNEG = {"lo": 0}
_RATIO = {"lo": 0, "hi": 1, "lo_open": True}
_RO_PATH = "改了会换会话库和工作区的位置：用启动参数 -w 或在项目列表里添加项目"

FIELDS: tuple[dict[str, Any], ...] = (
    # ---- 档位 ----
    _f("profile", "profile", "档位",
       "teaching：教学演示的默认值（默认）；productivity：日常使用——自动接受工作区内的编辑，系统沙箱生效且网络关闭时沙箱里的命令免确认，"
       "预算放宽到 200 轮、1000 次工具调用，去掉演示工具。只改默认值：下面显式写了的项不受影响", kind="enum"),
    # ---- 模型 ----
    _f("provider", "model", "供应商", "auto：按 DeepSeek、Anthropic、OpenAI……的顺序找第一个有密钥的供应商，都没有就用内置演示模型",
       kind="enum"),
    _f("model", "model", "模型", "写成 供应商:模型（如 deepseek:deepseek-flash），或只写模型名。不填时用供应商的默认模型"),
    _f("base_url", "model", "服务地址", "覆盖主模型供应商的地址：代理、私有部署、兼容网关。降级到别家时不用它"),
    _f("api_key_env", "model", "密钥变量名", "从这个环境变量（或控制台保存的同名密钥）读主模型的密钥。不填时按供应商的默认变量名"),
    _f("api_key", "model", "密钥（写在配置文件里）",
       "不建议：配置文件不在凭证清单里，Agent 执行的命令可能读到。请改用“密钥”一栏保存", kind="secret"),
    _f("fallback_models", "model", "降级链", "主模型连续失败时依次换用，每项同样可写 供应商:模型"),
    _f("max_tokens", "model", "单次输出上限（token）", lo=1),
    _f("temperature", "model", "温度", "不填用服务默认值", lo=0, hi=2),
    _f("thinking", "model", "思考开关", "按供应商翻译成各自的开关字段；不填用服务默认", kind="enum"),
    _f("reasoning_effort", "model", "思考强度", "各家取值不同，常见的是 low、medium、high", suggest=("low", "medium", "high", "max")),
    _f("extra_body", "model", "附加请求字段",
       "原样并入 OpenAI 兼容请求体的厂商私有参数（JSON）。打开供应商侧联网的字段会被识别出来：搜索结果直接进模型上下文，harness 看不到",
       kind="json"),
    _f("request_timeout", "model", "请求超时（秒）", **_POS),
    _f("max_retries", "model", "重试次数", "单个模型的最多尝试次数，之后换降级链里的下一个", lo=1),
    # ---- 提示词 ----
    _f("system_prompt", "prompt", "系统提示（替换）", "完全替换内置系统提示，一般不需要", kind="text"),
    _f("append_system_prompt", "prompt", "系统提示（追加）", "追加在内置系统提示之后", kind="text"),
    _f("load_agents_md", "prompt", "加载项目指令文件", "工作区的 AGENTS.md / CLAUDE.md。没信任的工作区里，它们标注为不可信内容"),
    _f("trust_workspace", "prompt", "信任所有工作区",
       "读到的项目文件不再算不可信内容。只在用户配置里有效；更稳妥的做法是在项目列表里逐个信任"),
    # ---- 长期记忆 ----
    _f("memory.enabled", "memory", "启用长期记忆",
       "会话开始时把用户指令和记下的记忆放进上下文，并提供 memory 工具。关掉后已有的记忆文件原样保留"),
    _f("memory.auto_save", "memory", "允许模型保存记忆",
       "关掉后 memory 工具只能查看。存进用户范围（所有项目共用）、删除、覆盖别的会话写的记忆都要你当场确认"),
    _f("memory.user_instructions", "memory", "加载用户指令", "~/.flywhl/AGENTS.md：你自己写的全局约定，所有项目都带上。在「记忆」页编辑"),
    _f("memory.dir", "memory", "记忆目录",
       "不填用 ~/.flywhl/memory。必须是已经建好的目录、绝对路径，不能在项目目录或临时目录里；改了之后旧目录里的记忆不会自动搬过去"),
    # ---- 技能与插件 ----
    _f("load_skills", "skills", "启用技能",
       "技能清单放在对话开头，模型用 skill 工具按需加载全文。关掉后不注册 skill 工具，已有会话的工具名单不变"),
    _f("skills.project", "skills", "加载项目技能",
       "仓库里的 .flywhl/skills、.claude/skills、.claude/commands、skills/。没信任的工作区里它们标为不可信；项目技能永远不能预授权"),
    _f("skills.extra_dirs", "skills", "额外技能目录", "绝对路径，每行一个。只在用户配置里有效；落在工作区或仓库里的按项目技能对待", kind="list"),
    _f("skills.disabled", "skills", "停用的技能", "技能名或通配（deploy、my-plugin:*）。只在用户配置里有效；停用的技能不会被同名的低优先级技能顶替",
       kind="list"),
    _f("skills.ignore_hooks", "skills", "忽略 hooks 字段的技能",
       "带 hooks 字段的技能默认停用（这里不运行技能自带的 hook）。写进这里的技能照常可用，只是不运行它的 hook", kind="list"),
    _f("skills.plugins", "skills", "启用插件", "只在用户配置里有效：项目配置关不掉你装的插件，也打不开"),
    _f("skills.plugin_network", "skills", "允许联网的插件",
       "插件 id（名字@市场）放行它的 MCP 服务器联网；写 id:hooks 才放行它的 hook 联网。默认都禁网", kind="list"),
    # ---- 运行时 ----
    _f("workspace", "runtime", "工作区", readonly=_RO_PATH),
    _f("data_dir", "runtime", "数据目录", readonly=_RO_PATH),
    _f("tool_timeout", "runtime", "工具超时（秒）", **_POS),
    _f("parallel_tool_limit", "runtime", "并行工具上限", lo=1),
    _f("cancel_grace_seconds", "runtime", "取消宽限（秒）", "不可中断的工具在取消后最多再等这么久", **_NONNEG),
    _f("heartbeat_seconds", "runtime", "心跳间隔（秒）", **_POS),
    _f("stale_after_seconds", "runtime", "心跳过期（秒）", "超过这么久没有心跳，运行视为进程崩溃，由恢复流程接管", **_POS),
    _f("snapshots", "runtime", "写前快照", "写操作前用影子 git 给工作区打快照，可以回滚"),
    _f("durability", "runtime", "会话库落盘强度",
       "full：每次提交都刷到盘上；normal：更快，断电可能丢最后几次提交", kind="enum"),
    _f("max_stop_blocks", "runtime", "验收最多拦截次数", "验收不通过时最多阻止结束几次", **_NONNEG),
    _f("verify_command", "runtime", "验收命令", "模型要结束时执行（如 pytest -q），失败就让它继续改。在沙箱里执行"),
    _f("verify_todos", "runtime", "计划未完成时阻止结束"),
    _f("subagent_max_depth", "runtime", "子代理嵌套上限", "2 = 子代理还能再委托一层", **_NONNEG),
    _f("enable_demo_tools", "runtime", "演示工具", "send_notification、sleep 这类演示用的外部副作用工具"),
    # ---- 上下文 ----
    _f("context.context_window", "context", "上下文窗口（token）", "不填按模型能力表", lo=1),
    _f("context.compact_threshold", "context", "压缩水位", "上下文超过窗口的这个比例就压缩", **_RATIO),
    _f("context.reserve_tokens", "context", "预留余量（token）", "给下一轮输出和工具结果留的空间", **_NONNEG),
    _f("context.keep_recent_tokens", "context", "压缩时保留最近（token）", **_NONNEG),
    _f("context.tool_result_max_tokens", "context", "单个工具结果上限（token）", "超过就外置成句柄，按需再读", lo=1),
    _f("context.clear_old_tool_results", "context", "清理旧工具结果", "水位较高时把旧的大工具结果换成占位"),
    _f("context.clear_threshold", "context", "清理水位", **_RATIO),
    _f("context.keep_tool_results_turns", "context", "保留最近几轮的工具结果", **_NONNEG),
    _f("context.auto_compact", "context", "自动压缩"),
    # ---- 预算 ----
    _f("budget.max_turns", "budget", "最多轮数", lo=1),
    _f("budget.max_tool_calls", "budget", "最多工具调用", lo=1),
    _f("budget.max_total_tokens", "budget", "token 上限", "不填不限", lo=1),
    _f("budget.max_cost_usd", "budget", "费用上限（美元）", "不填不限。模型没有配置单价时费用按 0 计，这一项不起作用", **_POS),
    _f("budget.max_wall_seconds", "budget", "时长上限（秒）", "不填不限", **_POS),
    _f("budget.soft_ratio", "budget", "提醒比例", "用到这个比例时提醒模型收尾", **_RATIO),
    _f("budget.wrap_up_on_exhaust", "budget", "耗尽时收尾", "让模型做一次不带工具的总结"),
    # ---- 循环检测 ----
    _f("loop_guard.window", "loop_guard", "观察窗口（次）", lo=1),
    _f("loop_guard.warn_repeats", "loop_guard", "重复几次提醒", lo=1),
    _f("loop_guard.stop_repeats", "loop_guard", "重复几次停止", lo=1),
    _f("loop_guard.max_consecutive_errors", "loop_guard", "连续出错几次", lo=1),
    _f("loop_guard.same_file_edit_warn", "loop_guard", "同一文件编辑几次提醒", lo=1),
    # ---- 权限 ----
    _f("permissions.mode", "permissions", "权限模式",
       "default：写和外部操作要确认；accept_edits：工作区内的编辑自动放行；plan：只读；bypass：全部放行（托管基线仍生效）；"
       "autonomous：全自主，不停下来问，沙箱兜得住的放行、兜不住的拒绝，每次都记入审批记录（要求系统沙箱实际生效）",
       kind="enum", scope="session"),
    _f("permissions.rules", "permissions", "规则", "写成 allow:工具(模式)、ask:…、deny:…，如 allow:bash(git status*)"),
    _f("permissions.on_ask", "permissions", "无人审批时",
       "wait：等人审；allow：全部放行；deny：拒绝（自动批准规则命中的照常放行）", kind="enum"),
    _f("permissions.approval_timeout", "permissions", "审批超时（秒）", "超时按拒绝处理", **_POS),
    _f("permissions.auto_allow_sandboxed", "permissions", "沙箱里的命令免确认",
       "系统沙箱实际生效、沙箱网络完全关闭（出站白名单为空）时，bash 命令（跑测试、运行脚本、装依赖）不再确认。"
       "白名单里有主机时照常确认；高危命令、读过不可信内容之后的操作照常确认"),
    _f("permissions.auto_approve", "permissions", "自动批准规则",
       "无人审批（deny）时仍自动批准的操作，写成 工具(模式)：bash(npm test*)、write(src/**)"),
    _f("permissions.strip_secret_env", "sandbox", "子进程剥离密钥变量", "bash、hook、MCP 拿不到 *KEY*、*TOKEN*、*SECRET* 这类环境变量"),
    _f("permissions.sandbox", "sandbox", "系统沙箱",
       "auto：探测，用不了时拒绝执行；off：关闭（命令直接在本机执行）；macos / linux：指定实现", kind="enum"),
    _f("permissions.sandbox_network", "sandbox", "沙箱网络",
       "auto：有沙箱时只连白名单；allow：放开；deny：断网；allowlist：只经出站代理连白名单", kind="enum"),
    _f("permissions.network_allow", "sandbox", "出站白名单", "pypi.org、*.github.com、registry.local:5000"),
    _f("permissions.unix_sockets", "sandbox", "放行的 Unix 套接字", "绝对路径。docker.sock 这类能绕开沙箱的守护进程不要放"),
    _f("permissions.require_pinned", "sandbox", "临时拉取的包必须锁版本",
       "hook、MCP 经 npx、uvx、docker run 拉取的包要写确切版本，否则拒绝启动"),
    # ---- 联网 ----
    _f("web.enabled", "web", "启用联网工具", "web_search / web_fetch。开启后每个会话开工前选能力"),
    _f("web.default", "web", "新会话默认能力", kind="enum", scope="session"),
    _f("web.backends", "web", "搜索后端", "按顺序使用，鉴权、余额、服务故障时换下一家", kind="list"),
    _f("web.fetch_backend", "web", "读取方式", "deepseek：服务端抓取；direct：本机直连", kind="enum"),
    _f("web.max_searches_per_run", "web", "每次运行最多搜索", lo=1),
    _f("web.max_fetches_per_run", "web", "每次运行最多读取", lo=1),
    _f("web.max_results", "web", "单次搜索条数", lo=1),
    _f("web.result_chars", "web", "搜索结果字符上限", lo=1),
    _f("web.fetch_chars", "web", "单页正文字符上限", lo=1),
    _f("web.fetch_max_bytes", "web", "响应体字节上限", lo=1),
    _f("web.fetch_scope", "web", "读取范围", "cited：只读搜索结果里的网址；ask：其余的要确认；public：公网地址都放行", kind="enum"),
    _f("web.fetch_allow", "web", "自动放行读取的主机", "写法同出站白名单"),
    _f("web.deny_domains", "web", "禁止的域名", "搜索结果过滤并禁止读取，含子域名"),
    _f("web.timeout", "web", "超时（秒）", **_POS),
    _f("web.cache_ttl", "web", "搜索缓存（秒）", "0 关闭", **_NONNEG),
    _f("web.backend", "web", "后端设置", "[web.backend.<名字>]（JSON）：api_key_env、price_per_call、endpoint……只写密钥的变量名",
       kind="json"),
    _f("web.native", "web", "改用模型供应商自带的搜索", "只对已确认的几家生效，搜索在供应商那边发生"),
    # ---- hook 与 MCP ----
    _f("hooks", "extensions", "hook",
       "JSON 数组，每项 {event, command, matcher, timeout, fail_closed, env, pass_env, sandbox…}。命令在沙箱里执行", kind="json"),
    _f("mcp_servers", "extensions", "MCP 服务器",
       "JSON 对象，名字 → {command, args, env, cwd, read_only_tools, trust_annotations, sandbox…}", kind="json"),
)

_ENUMS = {
    "profile": PROFILE_NAMES,
    "thinking": (None, "enabled", "disabled"), "durability": DURABILITY_LEVELS,
    "permissions.mode": ("default", "accept_edits", "plan", "bypass", "autonomous"),
    "permissions.on_ask": ("wait", "allow", "deny"),
    "permissions.sandbox": ("auto", "off", "macos", "linux"),
    "permissions.sandbox_network": ("auto", "allow", "deny", "allowlist"),
    "web.default": WEB_LEVELS, "web.fetch_backend": FETCH_BACKENDS, "web.fetch_scope": FETCH_SCOPES,
    "web.backends": WEB_BACKENDS,
}


def _leaves(dc: Any = None, prefix: str = "") -> dict[str, tuple[str, Any]]:
    """HarnessConfig 的叶子字段：{点分路径: (类型注解, 默认值)}。子配置（dataclass）展开，hooks、mcp_servers、web.backend 算叶子。"""
    dc = dc if dc is not None else HarnessConfig()
    out: dict[str, tuple[str, Any]] = {}
    for f in fields(dc):
        v = getattr(dc, f.name)
        if is_dataclass(v):
            out.update(_leaves(v, f"{prefix}{f.name}."))
        else:
            out[f"{prefix}{f.name}"] = (str(f.type), v)
    return out


def _kind(annotation: str) -> tuple[str, bool]:
    nullable = annotation.endswith("| None")
    base = annotation.removesuffix("| None").strip()
    return {"int": "int", "float": "float", "bool": "bool", "str": "str", "list[str]": "list"}.get(base, "json"), nullable


def schema() -> list[Field]:
    leaves = _leaves()
    out = []
    for spec in FIELDS:
        ann, default = leaves[spec["key"]]
        kind, nullable = _kind(ann)
        kw = dict(spec)
        kw.setdefault("kind", kind)
        if kw["key"] == "provider":
            kw["choices"] = _provider_choices()
        elif kw["key"] in _ENUMS:
            kw["choices"] = _ENUMS[kw["key"]]
        out.append(Field(**kw, nullable=nullable, default=copy.deepcopy(default)))
    return out


def schema_map() -> dict[str, Field]:
    return {f.key: f for f in schema()}


# ====================================================================== 展开与合拢
def get_path(data: dict[str, Any], key: str) -> tuple[bool, Any]:
    cur: Any = data
    for part in key.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return False, None
        cur = cur[part]
    return True, cur


def flatten(nested: dict[str, Any]) -> dict[str, Any]:
    """用户配置（嵌套表）→ {点分路径: 值}，只取字段表里的项。"""
    out = {}
    for f in schema():
        found, v = get_path(nested, f.key)
        if found:
            out[f.key] = v
    return out


def unflatten(flat: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, v in flat.items():
        parts = key.split(".")
        cur = out
        for p in parts[:-1]:
            cur = cur.setdefault(p, {})
        cur[parts[-1]] = v
    return out


def config_values(cfg: HarnessConfig) -> dict[str, Any]:
    """生效的配置 → {点分路径: 值}（hook 是字典，与配置文件的写法一致）。"""
    data = asdict(cfg)
    return {k: get_path(data, k)[1] for k in _leaves()}


# ====================================================================== 校验
def _type_error(f: Field, v: Any) -> str | None:
    if v is None:
        return None if f.nullable else "不能为空"
    k = f.kind
    if k == "bool":
        return None if isinstance(v, bool) else "必须是 true 或 false"
    if k in ("int", "float"):
        ok = isinstance(v, int) and not isinstance(v, bool) or (k == "float" and isinstance(v, float))
        if not ok:
            return "必须是整数" if k == "int" else "必须是数字"
        if isinstance(v, float) and not math.isfinite(v):
            return "必须是有限的数字"
        if f.lo is not None and (v < f.lo or (f.lo_open and v == f.lo)):
            return f"必须{'大于' if f.lo_open else '不小于'} {f.lo:g}"
        if f.hi is not None and v > f.hi:
            return f"不能大于 {f.hi:g}"
        return None
    if k in ("str", "text", "secret"):
        if not isinstance(v, str):
            return "必须是字符串"
        if k == "str" and any(c in v for c in "\r\n\0"):
            return "不能有换行"
        return None
    if k == "enum":
        return None if v in f.choices else f"只能是 {'、'.join(str(c) for c in f.choices if c is not None)}"
    if k == "list":
        if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
            return "必须是字符串列表"
        if f.choices and (bad := [x for x in v if x not in f.choices]):
            return f"不认识 {'、'.join(bad)}（可选：{'、'.join(f.choices)}）"
        return None
    if f.key == "hooks":
        return None if isinstance(v, list) and all(isinstance(h, dict) for h in v) else "必须是对象数组"
    return None if isinstance(v, dict) else "必须是对象（JSON 的 {…}）"


def user_config(nested: dict[str, Any]) -> HarnessConfig:
    """只叠加用户配置的 HarnessConfig（不读文件、不看环境变量与项目配置）：放宽判定在这一层比较。
    默认值按用户配置里写的档位取，和 ``HarnessConfig.load`` 一致。"""
    cfg = apply_profile(HarnessConfig(), nested.get("profile") or "teaching")
    _merge(cfg, copy.deepcopy(nested), layer=True)
    check_web(cfg.web)
    return cfg


def _memory_dir(value: str) -> None:
    from .memory.store import check_root

    if value:
        check_root(value)


def validate(flat: dict[str, Any]) -> dict[str, str]:
    """{点分路径: 错误}。先按字段表查类型，再用加载时同一套校验函数查结构化的项与互相矛盾的设置。"""
    from .policy.permissions import Rule, auto_approve_rule
    from .tools.egress import parse_rules

    fmap = schema_map()
    errors: dict[str, str] = {}
    for key, v in flat.items():
        f = fmap.get(key)
        if f is None:
            errors[key] = "未知配置项"
        elif f.readonly:
            errors[key] = f"不能在界面上修改：{f.readonly}"
        elif (e := _type_error(f, v)) is not None:
            errors[key] = e
    if errors:
        return errors

    def check(key: str, fn: Any) -> None:
        if key in flat and flat[key] is not None:
            try:
                fn(flat[key])
            except (ValueError, TypeError) as e:
                errors[key] = str(e)

    check("permissions.rules", lambda rs: [Rule.parse(r) for r in rs])
    check("permissions.auto_approve", lambda rs: [auto_approve_rule(r) for r in rs])
    check("permissions.network_allow", lambda rs: parse_rules(rs, key="permissions.network_allow"))
    check("permissions.unix_sockets", lambda rs: [_abs_path(r) for r in rs])
    check("web.fetch_allow", lambda rs: parse_rules(rs, key="web.fetch_allow"))
    check("fallback_models", lambda rs: [_spec(r) for r in rs])
    check("model", _spec)
    check("hooks", lambda hs: [HookConfig(**h) for h in hs])
    check("mcp_servers", lambda ms: [check_mcp_server(n, s) for n, s in ms.items()])
    check("extra_body", lambda b: json.dumps(b))
    check("memory.dir", _memory_dir)
    if errors:
        return errors
    try:
        cfg = user_config(unflatten(flat))
    except (ValueError, TypeError) as e:   # [web] 的组合校验等：不落在某一项上，用 "_" 表示整体
        return {"_": str(e)}
    if cfg.heartbeat_seconds >= cfg.stale_after_seconds:
        errors["stale_after_seconds"] = "必须大于心跳间隔，否则正常运行的任务也会被当成崩溃接管"
    if cfg.loop_guard.warn_repeats > cfg.loop_guard.stop_repeats:
        errors["loop_guard.warn_repeats"] = "不能大于“重复几次停止”"
    if cfg.permissions.auto_approve and cfg.permissions.on_ask == "allow":
        errors["permissions.on_ask"] = "已经全部放行（allow），自动批准规则用不上：改成 deny，或者清空自动批准规则"
    return errors


def _abs_path(p: str) -> str:
    if not p.startswith("/"):
        raise ValueError(f"Unix 套接字要写绝对路径，实际是 {p!r}")
    return p


def _spec(spec: str | None) -> str | None:
    if spec is not None and (not spec.strip() or any(c.isspace() for c in spec)):
        raise ValueError(f"模型写成 供应商:模型 或模型名，不能有空格，实际是 {spec!r}")
    return spec


# ====================================================================== 放宽判定
_MODE_RANK = {"plan": 0, "default": 1, "accept_edits": 2, "bypass": 3, "autonomous": 3}
_NET_RANK = {"deny": 0, "allowlist": 1, "auto": 1, "allow": 2}


def _dests(c: HarnessConfig) -> tuple[str, set[str]]:
    """模型请求发往哪些供应商：(主模型的, 降级链用到的)。auto 按名字比较：同样是 auto，探测结果相同。"""
    from .llm.profiles import pinned_provider

    primary = pinned_provider(c.model) or c.provider
    rest = {pinned_provider(s) or primary for s in c.fallback_models}
    return primary, {d for d in rest if d != "mock"}


def _hook_line(h: dict[str, Any]) -> str:
    return f"{h.get('event', 'pre_tool_use')}（{h.get('matcher', '*')}）执行 {h.get('command')!r}"


def _canon(x: Any) -> str:
    return json.dumps(x, ensure_ascii=False, sort_keys=True, default=str)


def loosened(a: HarnessConfig, b: HarnessConfig) -> list[str]:
    """从用户配置 a 改成 b，放宽了哪些设置。每项一行，给人审阅；顺序固定，摘要据此计算。"""
    out: list[str] = []
    # ---- 模型请求的去向：请求里带着工作区内容和密钥 ----
    (pa, fa), (pb, fb) = _dests(a), _dests(b)
    if pb != pa:
        out.append(f"模型供应商：{pa} → {pb}")
    out += [f"降级链用到新的供应商：{d}" for d in sorted(fb - fa - {pa})]
    if b.base_url and b.base_url != a.base_url:
        out.append(f"模型服务地址：{a.base_url or '供应商默认'} → {b.base_url}")
    if b.api_key_env and b.api_key_env != a.api_key_env:
        out.append(f"主模型改用环境变量 {b.api_key_env} 里的密钥")
    out += [f"附加请求字段打开了供应商侧联网：{k}" for k in native_web_search(b.extra_body)
            if k not in native_web_search(a.extra_body)]
    # ---- 权限 ----
    if b.profile != a.profile and b.profile == "productivity":
        out.append(f"档位：{a.profile} → {b.profile}（下面列出它改变的默认值里放宽的部分）")
    pa_, pb_ = a.permissions, b.permissions
    # bypass 与 autonomous 互相切换也算放宽：一个不要求沙箱，一个不再等人
    if pb_.mode != pa_.mode and pb_.mode in ("accept_edits", "bypass", "autonomous") \
            and (_MODE_RANK.get(pb_.mode, 0) > _MODE_RANK.get(pa_.mode, 0) or pb_.mode in ("bypass", "autonomous")):
        out.append(f"权限模式：{pa_.mode} → {pb_.mode}")
    if pb_.on_ask == "allow" and pa_.on_ask != "allow":
        out.append("无人审批时全部放行（on_ask = allow）")
    if pb_.on_ask == "deny" and pa_.on_ask != "deny" and pb_.auto_approve:
        out.append("无人审批时按自动批准规则替人批准（on_ask = deny）")
    out += [f"新增放行规则：{r}" for r in pb_.rules if r not in pa_.rules and not _TIGHTENING_RULE.match(r)]
    out += [f"删除限制规则：{r}" for r in pa_.rules if r not in pb_.rules and _TIGHTENING_RULE.match(r)]
    out += [f"新增自动批准规则：{r}" for r in pb_.auto_approve if r not in pa_.auto_approve]
    if pb_.auto_allow_sandboxed and not pa_.auto_allow_sandboxed:
        out.append("沙箱里的命令免确认（auto_allow_sandboxed）")
    if pa_.strip_secret_env and not pb_.strip_secret_env:
        out.append("子进程不再剥离密钥类环境变量")
    if pa_.require_pinned and not pb_.require_pinned:
        out.append("临时拉取的包不再要求锁定版本")
    if b.trust_workspace and not a.trust_workspace:
        out.append("信任所有工作区（trust_workspace）")
    # ---- 沙箱与网络 ----
    if pb_.sandbox == "off" and pa_.sandbox != "off":
        out.append("关闭系统沙箱：命令直接在本机执行")
    if _NET_RANK.get(pb_.sandbox_network, 0) > _NET_RANK.get(pa_.sandbox_network, 0):
        out.append(f"沙箱网络：{pa_.sandbox_network} → {pb_.sandbox_network}")
    out += [f"出站白名单新增：{h}" for h in pb_.network_allow if h not in pa_.network_allow]
    out += [f"放行 Unix 套接字：{s}" for s in pb_.unix_sockets if s not in pa_.unix_sockets]
    # ---- 会执行命令的设置 ----
    ha, hb = [asdict(h) for h in a.hooks], [asdict(h) for h in b.hooks]
    ca, cb = {_canon(h) for h in ha}, {_canon(h) for h in hb}
    out += [f"新增或修改 hook：{_hook_line(h)}" for h in hb if _canon(h) not in ca]
    out += [f"删除 hook：{_hook_line(h)}" for h in ha if _canon(h) not in cb]
    for name, spec in b.mcp_servers.items():
        if _canon(spec) != _canon(a.mcp_servers.get(name)):
            argv = " ".join(map(str, [spec.get("command"), *spec.get("args", [])]))
            out.append(f"新增或修改 MCP 服务器 {name}：启动 {argv!r}")
    if b.verify_command and b.verify_command != a.verify_command:
        out.append(f"验收命令：{b.verify_command!r}")
    # ---- 联网：把工作区内容送到第三方 ----
    wa, wb = a.web, b.web
    if wb.enabled and not wa.enabled:
        out.append("启用联网工具")
    if wb.native and not wa.native:
        out.append("改用模型供应商自带的搜索")
    if web_rank(wb.default) > web_rank(wa.default):
        out.append(f"新会话默认联网能力：{wa.default} → {wb.default}")
    if FETCH_SCOPES.index(wb.fetch_scope) > FETCH_SCOPES.index(wa.fetch_scope):
        out.append(f"读取范围：{wa.fetch_scope} → {wb.fetch_scope}")
    out += [f"新增搜索后端：{n}" for n in wb.backends if n not in wa.backends]
    if wb.fetch_backend != wa.fetch_backend:
        out.append(f"读取方式：{wa.fetch_backend} → {wb.fetch_backend}")
    out += [f"自动放行读取的主机新增：{h}" for h in wb.fetch_allow if h not in wa.fetch_allow]
    out += [f"后端设置有改动：{n}" for n in sorted({*wa.backend, *wb.backend})
            if _canon(wb.backend.get(n)) != _canon(wa.backend.get(n)) and n in wb.backend]
    out += [f"删除禁止的域名：{d}" for d in wa.deny_domains if d not in wb.deny_domains]
    # ---- 插件：确认过的插件的 hook 与 MCP 服务器在本机执行代码 ----
    if b.skills.plugins and not a.skills.plugins:
        out.append("启用插件：已确认的插件的 hook 与 MCP 服务器会运行")
    if a.skills.plugins and not b.skills.plugins:
        from .skills.plugins import guards   # 延迟导入：插件模块依赖 config

        if g := guards():   # 与“删除 hook”一致：插件的 hook 可能是守卫
            out.append(f"关掉插件：这些插件的 hook 不再运行：{'、'.join(g)}")
    out += [f"允许插件联网：{n}" for n in b.skills.plugin_network if n not in a.skills.plugin_network]
    return ["".join(c if c.isprintable() else repr(c)[1:-1] for c in s) for s in out]


def digest_of(items: Iterable[str]) -> str:
    return hashlib.sha256(_canon(list(items)).encode()).hexdigest()


# ====================================================================== 密钥打码
# 页面拿到的配置一律先打码。按键名认不全：密钥也会写在 hook 命令、MCP 参数、地址的 user:pass@、
# 嵌套的附加请求字段和联网后端设置里。所以对这几类值递归处理，字符串里按“像密钥的参数后面那一段”替换。
# 保存时按位置把占位符换回原值：没改过的整棵原样还原；改过的逐层对照，字符串里的占位符按出现顺序还原。
_SECRET_WORD = r"(?:key|token|secret|passw(?:or)?d|passphrase|credential|auth|cookie)"
_SECRET_FLAG = re.compile(rf"--?[\w.-]*{_SECRET_WORD}[\w.-]*", re.I)
_INLINE_SECRET = re.compile(
    rf"(?P<p1>--?[\w.-]*{_SECRET_WORD}[\w.-]*(?:=|\s+))(?P<v1>[^\s'\"]+)"     # --token xyz、--api-key=xyz
    rf"|(?P<p2>\b[\w.-]*{_SECRET_WORD}[\w.-]*=)(?P<v2>[^\s'\"&;]+)"           # API_KEY=xyz、?token=xyz
    r"|(?P<p3>\bbearer\s+)(?P<v3>[^\s'\"]+)"                                  # Authorization: Bearer xyz
    r"|(?P<p4>://)(?P<v4>[^/@\s]+)(?=@)",                                     # https://user:pass@host
    re.I)
# 这些配置项的值会递归打码；其余（提示词等）不动：误伤了提示词，改一个字就保存不了
_DEEP_KEYS = ("hooks", "mcp_servers", "extra_body", "web.backend", "verify_command", "base_url")


_ENV_NAME = re.compile(r"[A-Z_][A-Z0-9_]*")


def _secret_key(name: str, value: Any) -> bool:
    """键名像密钥（API_TOKEN、auth_token、Authorization）且值是非空字符串。
    例外只有一种：键名以 _env 结尾、值本身就是个环境变量名（api_key_env = "BOCHA_API_KEY"），存的是“去哪取”。"""
    if not (isinstance(value, str) and value and _SECRET_NAME.search(name)):
        return False
    return not (name.lower().endswith("_env") and _ENV_NAME.fullmatch(value))


def _inline_secrets(s: str) -> list[str]:
    return [next(v for g, v in m.groupdict().items() if g[0] == "v" and v is not None) for m in _INLINE_SECRET.finditer(s)]


def _mask_text(s: str) -> str:
    def sub(m: re.Match[str]) -> str:
        n = next(i for i in "1234" if m.group("v" + i) is not None)
        return m.group("p" + n) + MASK
    return _INLINE_SECRET.sub(sub, s)


def _deep_mask(v: Any) -> Any:
    if isinstance(v, dict):
        return {k: (MASK if _secret_key(str(k), x) else _deep_mask(x)) for k, x in v.items()}
    if isinstance(v, list):
        out: list[Any] = []
        for i, x in enumerate(v):
            prev = v[i - 1] if i else None
            flag = isinstance(prev, str) and _SECRET_FLAG.fullmatch(prev) is not None
            out.append(MASK if flag and isinstance(x, str) and x else _deep_mask(x))   # ["--token", "xyz"]
        return out
    if isinstance(v, str):
        return _mask_text(v)
    return v


def _mask_value(key: str, v: Any) -> Any:
    if key == "api_key":
        return MASK if v else v
    return _deep_mask(v) if key in _DEEP_KEYS else v


def mask(flat: dict[str, Any]) -> dict[str, Any]:
    """{点分路径: 值} 打码后的副本：api_key 整个隐藏；hook、MCP、附加请求字段、联网后端、验收命令、
    服务地址里的密钥（键名像密钥的值、像密钥的参数后面的值、地址里的 user:pass@）换成占位符。"""
    return {k: _mask_value(k, copy.deepcopy(v)) for k, v in flat.items()}


def _has_mask(v: Any) -> bool:
    return MASK in v if isinstance(v, str) else (
        any(_has_mask(x) for x in v.values()) if isinstance(v, dict) else
        any(_has_mask(x) for x in v) if isinstance(v, list) else False)


def _restore(new: Any, old: Any, masked_old: Any, where: str) -> Any:
    if not _has_mask(new):
        return new
    if new == masked_old:
        return copy.deepcopy(old)   # 这一棵没改过
    missing = ValueError(f"{where}：占位符没有对应的原值，请重新填写")
    if isinstance(new, dict):
        o = old if isinstance(old, dict) else {}
        mo = masked_old if isinstance(masked_old, dict) else {}
        return {k: _restore(x, o.get(k), mo.get(k), f"{where}.{k}") for k, x in new.items()}
    if isinstance(new, list):
        o = old if isinstance(old, list) else []
        mo = masked_old if isinstance(masked_old, list) else []
        used: set[int] = set()
        out = []
        for i, x in enumerate(new):
            if not _has_mask(x):
                out.append(x)
                continue
            # 原样没动的一项（顺序可能调换过）；否则只认命令相同的那一项（hook 改了别的字段），不拿别的项的密钥顶上
            j = next((j for j in range(len(o)) if j not in used and mo[j] == x), None)
            if j is None and isinstance(x, dict):
                same = [j for j in range(len(o)) if j not in used and isinstance(mo[j], dict)
                        and "command" in x and mo[j].get("command") == x.get("command")]
                j = same[0] if len(same) == 1 else None
            if j is None:
                raise ValueError(f"{where}[{i}]：占位符没有对应的原值，请重新填写")
            used.add(j)
            out.append(_restore(x, o[j], mo[j], f"{where}[{i}]"))
        return out
    if isinstance(new, str):
        if not isinstance(old, str):
            raise missing
        if new == MASK and masked_old == MASK:
            return old                # 整个值都隐藏了（键名像密钥、跟在 --token 后面）
        secrets = _inline_secrets(old)
        if new.count(MASK) != len(secrets) or masked_old.count(MASK) != len(secrets):
            raise missing
        it = iter(secrets)
        return re.sub(re.escape(MASK), lambda _: next(it), new)
    raise missing


def unmask(new: dict[str, Any], old: dict[str, Any]) -> dict[str, Any]:
    """保存时把占位符还原成文件里的原值。列表里的项按“打码后完全一样”找回（hook 调换顺序也认得），
    改过的 hook 按命令找原来的那一项，MCP、后端按名字。找不到原值的占位符报错：
    不能把占位符本身写进文件，也不能拿别的项的密钥顶上。"""
    out = copy.deepcopy(new)
    for k, v in new.items():
        if k == "api_key" or k in _DEEP_KEYS:
            if k == "api_key" and v == MASK and not old.get(k):
                raise ValueError("api_key：占位符没有对应的原值，请重新填写或清空")
            out[k] = _restore(v, old.get(k), _mask_value(k, old.get(k)), k)
    return out


def redact_text(s: str) -> str:
    """单独一段文字（设置页上的 hook 命令）里的密钥打码。"""
    return _mask_text(s)


def secret_values(flat: dict[str, Any]) -> set[str]:
    """打码会隐藏掉的原值。接口返回的说明文字（放宽项、校验错误）里出现它们也要换掉：
    放宽项会引用 hook 命令、MCP 的启动参数，校验错误会带上写错的那一项。"""
    out: set[str] = set()

    def walk(v: Any, m: Any) -> None:
        if isinstance(v, dict) and isinstance(m, dict):
            for k, x in v.items():
                walk(x, m.get(k))
        elif isinstance(v, list) and isinstance(m, list):
            for x, y in zip(v, m, strict=False):
                walk(x, y)
        elif isinstance(v, str) and isinstance(m, str) and v != m:
            out.update([v] if m == MASK else _inline_secrets(v))

    for k, v in flat.items():
        walk(v, _mask_value(k, v))
    return out


def scrub(text: str, secrets: Iterable[str]) -> str:
    """说明文字里的密钥换成占位符：已知的原值（含 repr 转义后的写法），再按“像密钥的参数后面那一段”兜底。"""
    for v in sorted({x for x in secrets if len(x) >= 3}, key=len, reverse=True):
        text = text.replace(v, MASK).replace(repr(v)[1:-1], MASK)
    return _mask_text(text)


# ====================================================================== TOML
_BARE = re.compile(r"[A-Za-z0-9_-]+")


def _key(k: str) -> str:
    if not isinstance(k, str):
        raise ValueError(f"表的键必须是字符串，实际是 {k!r}")
    return k if _BARE.fullmatch(k) else _str(k)


def _str(s: str) -> str:
    # JSON 的转义是 TOML 基本字符串转义的子集；DEL 在 TOML 里也要转义，json 不转
    return json.dumps(s, ensure_ascii=False).replace("\x7f", "\\u007f")


def _inline(v: Any) -> str:
    if v is None:
        raise ValueError("TOML 不能表示空值（null）：删掉这一项，或者填一个值")
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        if math.isnan(v):
            return "nan"
        if math.isinf(v):
            return "inf" if v > 0 else "-inf"
        return repr(v)
    if isinstance(v, str):
        return _str(v)
    if isinstance(v, list):
        return "[" + ", ".join(_inline(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{" + ", ".join(f"{_key(k)} = {_inline(x)}" for k, x in v.items()) + "}"
    raise ValueError(f"TOML 不支持这种值：{v!r}")


def _is_aot(v: Any) -> bool:
    return isinstance(v, list) and bool(v) and all(isinstance(x, dict) for x in v)


def _table(lines: list[str], path: list[str], d: dict[str, Any]) -> None:
    simple = {k: v for k, v in d.items() if not isinstance(v, dict)}
    subs = {k: v for k, v in d.items() if isinstance(v, dict)}
    if simple or not subs:
        lines += ["", f"[{'.'.join(_key(p) for p in path)}]"]
        lines += [f"{_key(k)} = {_inline(v)}" for k, v in simple.items()]
    for k, v in subs.items():
        _table(lines, [*path, k], v)


def dumps_toml(data: dict[str, Any]) -> str:
    """配置用到的类型：字符串、整数、浮点、布尔、列表、表、表数组。值为 None 的键不写（等于用下层的值）。
    写完立刻读回比对，对不上就报错：宁可不写，不能写出与预期不同的配置。"""
    data = _drop_none(data)
    lines: list[str] = []
    top = {k: v for k, v in data.items() if not isinstance(v, dict) and not _is_aot(v)}
    lines += [f"{_key(k)} = {_inline(v)}" for k, v in top.items()]
    for k, v in data.items():
        if isinstance(v, dict):
            _table(lines, [k], v)
    for k, v in data.items():
        if _is_aot(v):
            for item in v:
                lines += ["", f"[[{_key(k)}]]"]
                lines += [f"{_key(ik)} = {_inline(iv)}" for ik, iv in item.items()]
    text = "\n".join(lines).lstrip("\n") + "\n"
    if _norm(tomllib.loads(text)) != _norm(data):
        raise ValueError("生成的 TOML 读回来与要写入的内容不一致，已放弃写入")
    return text


def _drop_none(d: dict[str, Any]) -> dict[str, Any]:
    return {k: (_drop_none(v) if isinstance(v, dict) else v) for k, v in d.items() if v is not None}


def _norm(x: Any) -> Any:
    """读回比对用：nan 不等于自己，换成字符串比较。"""
    if isinstance(x, float) and math.isnan(x):
        return "nan"
    if isinstance(x, dict):
        return {k: _norm(v) for k, v in x.items()}
    if isinstance(x, list):
        return [_norm(v) for v in x]
    return x


# ====================================================================== 用户配置文件
def user_file() -> Path:
    return flywhl_home() / "config.toml"


def file_digest(raw: bytes | None) -> str:
    return MISSING if raw is None else hashlib.sha256(raw).hexdigest()


def read_user() -> tuple[dict[str, Any], str, str | None]:
    """(内容, 内容摘要, 解析错误)。文件不存在时内容为空表；解析不了时内容为空表并给出错误。"""
    try:
        raw = user_file().read_bytes()
    except FileNotFoundError:
        return {}, MISSING, None
    try:
        return tomllib.loads(raw.decode("utf-8")), file_digest(raw), None
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        return {}, file_digest(raw), f"用户配置 {user_file()} 解析失败：{e}"


def write_user(nested: dict[str, Any], base: str) -> str:
    """原子写入用户配置，返回新的内容摘要。``base`` 与磁盘上的当前内容不符时抛 ``ConfigConflict``。"""
    path = user_file()
    text = dumps_toml(nested)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raw = None
    if file_digest(raw) != base:
        raise ConfigConflict("用户配置在你打开之后被别处改过：请重新载入后再保存")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if raw is not None:   # 先备份：注释不保留，留一份原样的
        _atomic(path.with_name("config.toml.bak"), raw)
    body = text.encode("utf-8")
    _atomic(path, body)
    return file_digest(body)


def _atomic(path: Path, body: bytes) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with contextlib.suppress(FileNotFoundError):
        tmp.unlink()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(body)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    os.chmod(path, 0o600)


# ====================================================================== 来源
SOURCE_LABELS = {"default": "默认", "user": "用户配置", "project": "项目配置", "env": "环境变量", "cli": "命令行"}
_APPEND = ("hooks", "permissions.rules")


def sources(trace: dict[str, Any]) -> dict[str, list[str]]:
    """每一项的来源（后者覆盖前者）。hook 与规则是逐层追加的，可能有几个来源。

    ``trace`` 由 ``HarnessConfig.load(trace=...)`` 填写，``cli`` 由池补上命令行覆盖项改写的键。"""
    out: dict[str, list[str]] = {}
    user, project = trace.get("user") or {}, trace.get("project") or {}
    env, cli = set(trace.get("env") or {}), set(trace.get("cli") or ())
    for key in _leaves():
        if key in cli:
            src = ["cli"]
        elif key in env:
            src = ["env"]
        elif key in _APPEND:
            src = [s for s, d in (("user", user), ("project", project)) if get_path(d, key)[0] and get_path(d, key)[1]]
        elif get_path(project, key)[0]:
            src = ["project"]
        elif get_path(user, key)[0]:
            src = ["user"]
        else:
            src = []
        out[key] = src or ["default"]
    return out


__all__ = ["FIELDS", "GROUPS", "MASK", "MISSING", "POLICIES", "SOURCE_LABELS", "ConfigConflict", "Field", "config_values",
           "digest_of", "dumps_toml", "file_digest", "flatten", "get_path", "loosened", "mask", "read_user", "redact_text",
           "schema", "schema_map", "scrub", "secret_values", "sources", "unflatten", "unmask", "user_config", "user_file",
           "validate", "write_user"]
