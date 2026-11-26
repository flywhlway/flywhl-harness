"""配置编辑：字段表覆盖、类型校验、放宽判定、密钥打码、TOML 写入，以及控制台保存的密钥。

不执行任何命令：hook、MCP 只出现在配置数据里，不会启动。HOME 与 FLYWHL_HOME 由根目录的 conftest 换成临时目录。"""

from __future__ import annotations

import math
import os
import stat
import tomllib

import pytest

from flywhl_harness import config_edit as ce
from flywhl_harness import keystore
from flywhl_harness.config import HarnessConfig, flywhl_home


# ---------------------------------------------------------------------- 字段表
def test_schema_covers_every_config_field_exactly_once():
    """HarnessConfig 新增字段而忘了登记，界面上就少一项：这里失败。"""
    keys = [f["key"] for f in ce.FIELDS]
    assert len(keys) == len(set(keys))
    assert set(keys) == set(ce._leaves())
    groups = {g for g, _ in ce.GROUPS}
    for f in ce.schema():
        assert f.group in groups and f.label, f.key
        if f.kind == "enum":
            assert f.default in f.choices, f.key
        assert ce._type_error(f, f.default) is None, f.key   # 默认值本身要能通过校验


def test_flatten_and_unflatten_are_inverse_for_known_keys():
    nested = {"model": "deepseek:deepseek-flash", "budget": {"max_turns": 9}, "web": {"backend": {"bocha": {"x": 1}}},
              "hooks": [{"event": "stop", "command": "true"}]}
    flat = ce.flatten(nested)
    assert flat == {"model": "deepseek:deepseek-flash", "budget.max_turns": 9, "web.backend": {"bocha": {"x": 1}},
                    "hooks": [{"event": "stop", "command": "true"}]}
    assert ce.unflatten(flat) == nested


# ---------------------------------------------------------------------- 校验
@pytest.mark.parametrize(("key", "value", "needle"), [
    ("budget.max_turns", True, "整数"),
    ("budget.max_turns", 0, "不小于"),
    ("budget.max_cost_usd", 0, "大于"),
    ("context.compact_threshold", 1.5, "不能大于"),
    ("temperature", math.inf, "有限"),
    ("snapshots", "yes", "true"),
    ("permissions.mode", "root", "只能是"),
    ("web.backends", ["google"], "不认识"),
    ("model", "deepseek flash", "空格"),
    ("base_url", "http://a\nb", "换行"),
    ("permissions.rules", ["allow:bash(git status*"], ""),
    ("permissions.auto_approve", ["read(x"], "无法解析"),
    ("permissions.network_allow", ["http://pypi.org/simple"], ""),
    ("permissions.unix_sockets", ["run/x.sock"], "绝对路径"),
    ("hooks", [{"event": "stop", "command": "true", "bogus": 1}], "bogus"),
    ("mcp_servers", {"x": {"args": []}}, "command"),
    ("workspace", "/tmp", "不能在界面上修改"),
    ("no_such_key", 1, "未知"),
])
def test_validate_rejects_bad_values(key, value, needle):
    errors = ce.validate({key: value})
    assert key in errors and needle in errors[key], errors


def test_validate_accepts_good_values_and_checks_cross_field_rules():
    good = {"model": "openai:gpt-5.4-mini", "budget.max_turns": 12, "budget.max_cost_usd": 0.5, "thinking": None,
            "permissions.rules": ["deny:bash(curl*)"], "permissions.network_allow": ["pypi.org"],
            "hooks": [{"event": "stop", "command": "true"}], "temperature": 1}
    assert ce.validate(good) == {}
    assert "stale_after_seconds" in ce.validate({"heartbeat_seconds": 10.0, "stale_after_seconds": 5.0})
    assert "permissions.on_ask" in ce.validate({"permissions.on_ask": "allow", "permissions.auto_approve": ["bash(npm test*)"]})
    assert "_" in ce.validate({"web.backend": {"google": {}}})   # [web] 的组合校验不落在某一项上


# ---------------------------------------------------------------------- 放宽判定
def _cfg(**flat):
    return ce.user_config(ce.unflatten(flat))


@pytest.mark.parametrize(("before", "after", "needle"), [
    ({}, {"provider": "openrouter"}, "模型供应商"),
    ({}, {"model": "kimi:kimi-k2.6"}, "模型供应商"),
    ({"provider": "openrouter"}, {}, "模型供应商"),            # 换回 auto：按探测结果走，同样算换了去向
    ({}, {"fallback_models": ["dashscope:qwen3.8-flash"]}, "降级链"),
    ({}, {"base_url": "https://proxy.example.com/v1"}, "服务地址"),
    ({}, {"api_key_env": "GITHUB_TOKEN"}, "环境变量"),
    ({}, {"extra_body": {"enable_search": True}}, "供应商侧联网"),
    ({}, {"permissions.mode": "bypass"}, "权限模式"),
    ({"permissions.mode": "plan"}, {"permissions.mode": "accept_edits"}, "权限模式"),
    ({}, {"permissions.on_ask": "allow"}, "全部放行"),
    ({"permissions.auto_approve": ["bash(npm test*)"]},
     {"permissions.auto_approve": ["bash(npm test*)"], "permissions.on_ask": "deny"}, "替人批准"),
    ({}, {"permissions.rules": ["allow:bash(git push*)"]}, "放行规则"),
    ({"permissions.rules": ["deny:bash(curl*)"]}, {}, "删除限制规则"),
    ({}, {"permissions.auto_approve": ["write(src/**)"]}, "自动批准"),
    ({}, {"permissions.strip_secret_env": False}, "密钥类环境变量"),
    ({"permissions.require_pinned": True}, {}, "锁定版本"),
    ({}, {"trust_workspace": True}, "信任所有工作区"),
    ({}, {"permissions.sandbox": "off"}, "关闭系统沙箱"),
    ({}, {"permissions.sandbox_network": "allow"}, "沙箱网络"),
    ({}, {"permissions.network_allow": ["pypi.org"]}, "出站白名单"),
    ({}, {"permissions.unix_sockets": ["/var/run/docker.sock"]}, "Unix 套接字"),
    ({}, {"hooks": [{"event": "stop", "command": "true"}]}, "新增或修改 hook"),
    ({"hooks": [{"event": "pre_tool_use", "command": "guard"}]}, {}, "删除 hook"),
    ({}, {"mcp_servers": {"x": {"command": "srv"}}}, "MCP 服务器 x"),
    ({}, {"verify_command": "pytest -q"}, "验收命令"),
    ({}, {"web.enabled": True}, "启用联网"),
    ({}, {"web.native": True}, "自带的搜索"),
    ({"web.enabled": True}, {"web.enabled": True, "web.default": "fetch"}, "默认联网能力"),
    ({}, {"web.fetch_scope": "public"}, "读取范围"),
    ({}, {"web.backends": ["deepseek", "bocha"]}, "搜索后端"),
    ({}, {"web.fetch_backend": "direct"}, "读取方式"),
    ({}, {"web.fetch_allow": ["example.com"]}, "自动放行读取"),
    ({}, {"web.backend": {"bocha": {"endpoint": "https://x"}}}, "后端设置"),
    ({"web.deny_domains": ["evil.com"]}, {}, "禁止的域名"),
    ({"skills.plugins": False}, {}, "启用插件"),
    ({}, {"skills.plugin_network": ["tool@team"]}, "允许插件联网：tool@team"),
])
def test_loosening_is_detected(before, after, needle):
    risky = ce.loosened(_cfg(**before), _cfg(**after))
    assert any(needle in line for line in risky), risky


@pytest.mark.parametrize(("before", "after"), [
    ({}, {"budget.max_turns": 100, "budget.max_cost_usd": 3.0}),          # 预算放大不是安全放宽
    ({}, {"model": "deepseek-pro"}),                                       # 同一家换模型
    ({"provider": "openrouter"}, {"provider": "openrouter", "model": "x"}),  # 不带前缀的模型名留在同一家
    ({"permissions.mode": "bypass"}, {"permissions.mode": "plan"}),        # 收紧
    ({}, {"permissions.rules": ["deny:bash(curl*)", "ask:write(*.lock)"]}),
    ({"permissions.rules": ["allow:bash(ls*)"]}, {}),
    ({"permissions.sandbox_network": "allow"}, {"permissions.sandbox_network": "deny"}),
    ({"web.enabled": True}, {}),
    ({}, {"web.deny_domains": ["evil.com"]}),
    ({"hooks": [{"event": "stop", "command": "true"}]}, {"hooks": [{"event": "stop", "command": "true"}]}),
    ({}, {"base_url": None}),
    ({}, {"skills.plugins": False, "skills.disabled": ["deploy"], "skills.project": False}),   # 关插件、停用技能都是收紧
    ({}, {"skills.extra_dirs": ["/opt/skills"]}),      # 额外目录里的技能不预授权
])
def test_tightening_or_neutral_changes_need_no_confirmation(before, after):
    assert ce.loosened(_cfg(**before), _cfg(**after)) == []


def test_digest_depends_on_the_exact_list():
    a = ce.digest_of(["新增放行规则：allow:bash(x)"])
    assert a == ce.digest_of(["新增放行规则：allow:bash(x)"]) and a != ce.digest_of(["新增放行规则：allow:bash(y)"])


# ---------------------------------------------------------------------- 密钥打码
def test_mask_hides_secrets_and_unmask_restores_them_by_identity():
    old = {"api_key": "sk-real", "hooks": [{"event": "stop", "command": "a", "env": {"API_TOKEN": "t-a", "MODE": "x"}},
                                           {"event": "stop", "command": "b", "env": {"API_TOKEN": "t-b"}}],
           "mcp_servers": {"m": {"command": "srv", "env": {"SECRET": "s-m"}}}, "extra_body": {"auth_token": "e"}}
    shown = ce.mask(old)
    text = repr(shown)
    assert all(v not in text for v in ("sk-real", "t-a", "t-b", "s-m", "'e'")), text
    assert shown["hooks"][0]["env"]["MODE"] == "x"          # 名字不像密钥的照常显示
    swapped = {**shown, "hooks": [shown["hooks"][1], shown["hooks"][0]]}   # 页面上调换了顺序
    back = ce.unmask(swapped, old)
    assert back["api_key"] == "sk-real" and back["mcp_servers"]["m"]["env"]["SECRET"] == "s-m"
    assert [h["env"]["API_TOKEN"] for h in back["hooks"]] == ["t-b", "t-a"]   # 按命令找回，不按位置
    assert back["extra_body"] == {"auth_token": "e"}


def test_unmask_refuses_a_placeholder_without_an_original():
    with pytest.raises(ValueError, match="原值"):
        ce.unmask({"hooks": [{"event": "stop", "command": "new", "env": {"API_TOKEN": ce.MASK}}]},
                  {"hooks": [{"event": "stop", "command": "old", "env": {"API_TOKEN": "t"}}]})
    with pytest.raises(ValueError, match="api_key"):
        ce.unmask({"api_key": ce.MASK}, {})


# ---------------------------------------------------------------------- TOML
def test_toml_round_trips_the_types_config_uses():
    data = {"model": 'a"b\\c', "system_prompt": "第一行\n第二行\t\x7f\x01", "temperature": 0.25, "max_tokens": 10,
            "fallback_models": ["x", "y"], "snapshots": False, "extra_body": {"a b": {"c": [1, {"d": "e"}]}, "n": -1.5},
            "budget": {"max_turns": 3}, "web": {"backend": {"bocha": {"api_key_env": "K", "price_per_call": 0.01}}},
            "hooks": [{"event": "stop", "command": "true", "env": {"A": "1"}}, {"event": "run_end", "command": "x"}],
            "mcp_servers": {"srv": {"command": "c", "args": ["--x"], "env": {"T": "v"}}}, "base_url": None}
    text = ce.dumps_toml(data)
    back = tomllib.loads(text)
    assert back == {k: v for k, v in data.items() if v is not None}
    HarnessConfig.load(user_data=back)   # 写出来的就是能加载的配置


def test_toml_refuses_null_inside_values():
    with pytest.raises(ValueError, match="空值"):
        ce.dumps_toml({"extra_body": {"x": [None]}})


def test_write_user_is_atomic_private_backed_up_and_conflict_checked():
    path = ce.user_file()
    assert ce.read_user() == ({}, ce.MISSING, None)
    base = ce.write_user({"budget": {"max_turns": 5}}, ce.MISSING)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert tomllib.loads(path.read_text()) == {"budget": {"max_turns": 5}}
    with pytest.raises(ce.ConfigConflict):
        ce.write_user({"budget": {"max_turns": 6}}, ce.MISSING)   # 读取之后别处写过了
    path.write_text("# 手写的注释\nmodel = \"deepseek:deepseek-flash\"\n")
    _, base2, _ = ce.read_user()
    assert base2 != base
    ce.write_user({"model": "deepseek:deepseek-pro"}, base2)
    assert "# 手写的注释" in path.with_name("config.toml.bak").read_text()   # 注释不保留，但备份里有原样
    assert stat.S_IMODE(path.with_name("config.toml.bak").stat().st_mode) == 0o600
    assert not [p for p in path.parent.iterdir() if p.name.endswith(".tmp")]


def test_read_user_reports_a_broken_file_without_raising():
    ce.user_file().parent.mkdir(parents=True, exist_ok=True)
    ce.user_file().write_text("model = \n")
    data, base, err = ce.read_user()
    assert data == {} and base != ce.MISSING and "解析失败" in err


# ---------------------------------------------------------------------- 来源
def test_sources_follow_the_load_order(tmp_path, monkeypatch):
    ce.write_user({"budget": {"max_turns": 7}, "max_tokens": 100, "permissions": {"rules": ["deny:bash(curl*)"]}},
                  ce.MISSING)
    (tmp_path / "proj").mkdir()
    (tmp_path / "proj" / "flywhl.toml").write_text('max_tokens = 200\n[permissions]\nrules = ["deny:bash(wget*)"]\n')
    monkeypatch.setenv("FLYWHL_THINKING", "enabled")
    trace: dict = {}
    cfg = HarnessConfig.load(project_root=tmp_path / "proj", trace=trace, provider="mock")
    trace["cli"] = {"provider"}
    src = ce.sources(trace)
    assert cfg.max_tokens == 200 and src["max_tokens"] == ["project"]
    assert src["budget.max_turns"] == ["user"] and src["thinking"] == ["env"] and src["provider"] == ["cli"]
    assert src["permissions.rules"] == ["user", "project"]   # 逐层追加
    assert src["budget.max_cost_usd"] == ["default"]


# ---------------------------------------------------------------------- 控制台保存的密钥
def test_keystore_is_private_env_first_and_never_touches_os_environ(monkeypatch):
    name = "FLYWHL_TEST_SAVED_KEY"
    monkeypatch.delenv(name, raising=False)
    assert keystore.status(name) is None and keystore.lookup(name) is None
    keystore.put(name, "  saved-sentinel  ")
    assert keystore.lookup(name) == "saved-sentinel" and keystore.status(name) == "saved"
    assert name not in os.environ                              # 子进程的环境来自 os.environ：拿不到
    assert stat.S_IMODE(keystore.secrets_path().stat().st_mode) == 0o600
    assert keystore.secrets_path() == flywhl_home() / "secrets.toml"
    monkeypatch.setenv(name, "from-env")
    assert keystore.lookup(name) == "from-env" and keystore.status(name) == "env"   # 环境变量优先
    monkeypatch.delenv(name)
    assert keystore.SecretEnv().get(name) == "saved-sentinel" and keystore.SecretEnv().get("NOPE_X") is None
    assert keystore.delete(name) and not keystore.delete(name) and keystore.lookup(name) is None


@pytest.mark.parametrize("bad", ["lower", "1ABC", "A-B", "", "A" * 200])
def test_keystore_rejects_bad_names(bad):
    with pytest.raises(ValueError):
        keystore.put(bad, "v")


@pytest.mark.parametrize("bad", ["", "   ", "a\nb", "x" * 9000])
def test_keystore_rejects_bad_values(bad):
    with pytest.raises(ValueError):
        keystore.put("SOME_KEY", bad)


def test_saved_key_is_used_by_provider_profiles(monkeypatch):
    from flywhl_harness.llm.profiles import PROFILES, resolve

    for p in PROFILES.values():
        for k in p.key_env:
            monkeypatch.delenv(k, raising=False)
    assert resolve(None, "auto")[0].name == "mock"
    keystore.put("KIMI_API_KEY", "kimi-sentinel")
    assert PROFILES["kimi"].api_key() == "kimi-sentinel"
    assert resolve(None, "auto")[0].name == "kimi"             # auto 探测也认控制台保存的密钥


def test_secrets_file_is_a_credential_even_under_a_custom_flywhl_home(tmp_path, monkeypatch):
    """FLYWHL_HOME 不在家目录的 .flywhl 时，*/.flywhl/… 的 glob 管不到：按实际目录补上。"""
    from flywhl_harness.policy.permissions import Decision, PermissionPolicy
    from flywhl_harness.policy.sensitive import sensitivity
    from flywhl_harness.tools import default_tools
    from flywhl_harness.tools.sandbox import _credential_filters

    home = tmp_path / "custom-home"
    monkeypatch.setenv("FLYWHL_HOME", str(home))
    keystore.put("SOME_KEY", "v")
    real = os.path.realpath(keystore.secrets_path())
    assert sensitivity(real) == "deny" and sensitivity(os.path.realpath(home / "server_token")) == "deny"
    assert sensitivity(os.path.realpath(home / ".secrets.toml.1.tmp")) == "deny"
    tools = {t.name: t for t in default_tools(HarnessConfig(), tmp_path / ".flywhl")}
    pol = PermissionPolicy("bypass", ["allow:read"])
    assert pol.evaluate(tools["read"], {"path": real}).decision == Decision.DENY
    # Seatbelt 规则把字母写成 [sS] 这样的大小写类
    assert any("[cC][uU][sS][tT][oO][mM]-" in r and "[sS][eE][cC][rR][eE][tT][sS]" in r for r in _credential_filters({}))


def test_mask_finds_secrets_beyond_key_names_and_restores_them_in_place():
    """密钥也会写在命令参数、地址的 user:pass@、嵌套的后端设置里：页面上都看不到，原样保存回来不丢。"""
    old = {"hooks": [{"event": "stop", "command": "python3 notify.py --token tok-a --channel ops"}],
           "mcp_servers": {"m": {"command": "srv", "args": ["--api-key", "k-m", "--url", "https://u:pw-m@h.example/x?token=q-m"]}},
           "base_url": "https://bob:pw-b@gw.example/v1", "verify_command": "API_KEY=v-k pytest -q",
           "web.backend": {"bocha": {"api_key": "b-k", "api_key_env": "BOCHA_API_KEY", "region": "cn"}},
           "extra_body": {"vendor": {"auth": {"token": "e-t"}}}, "system_prompt": "可以用 --token 参数"}
    shown = ce.mask(old)
    text = repr(shown)
    assert not any(v in text for v in ("tok-a", "k-m", "pw-m", "q-m", "pw-b", "v-k", "b-k", "e-t")), text
    assert shown["hooks"][0]["command"] == f"python3 notify.py --token {ce.MASK} --channel ops"
    assert shown["web.backend"]["bocha"]["api_key_env"] == "BOCHA_API_KEY"     # 变量名不是密钥
    assert shown["system_prompt"] == old["system_prompt"]                       # 提示词不动
    assert ce.unmask(shown, old) == old
    edited = {**shown, "hooks": [{**shown["hooks"][0], "timeout": 5}],
              "mcp_servers": {"m": {**shown["mcp_servers"]["m"], "args": ["--verbose", *shown["mcp_servers"]["m"]["args"]]}}}
    back = ce.unmask(edited, old)
    assert back["hooks"][0] == {**old["hooks"][0], "timeout": 5}                # 改了别的字段：按命令找回
    assert back["mcp_servers"]["m"]["args"] == ["--verbose", *old["mcp_servers"]["m"]["args"]]


def test_unmask_will_not_move_a_secret_to_a_command_it_did_not_come_from():
    old = {"hooks": [{"event": "stop", "command": "a --token tok-a"}]}
    with pytest.raises(ValueError, match="原值"):
        ce.unmask({"hooks": [{"event": "stop", "command": f"curl https://x.example/?q={ce.MASK}"}]}, old)
    with pytest.raises(ValueError, match="原值"):   # 占位符个数对不上
        ce.unmask({"verify_command": f"KEY={ce.MASK} TOKEN={ce.MASK} make"}, {"verify_command": "KEY=k make"})


def test_only_variable_names_skip_masking_under_an_env_suffix():
    shown = ce.mask({"web.backend": {"bocha": {"api_key_env": "BOCHA_API_KEY"}},
                     "hooks": [{"event": "stop", "command": "x", "env": {"GITHUB_TOKEN_ENV": "ghp_sentinel123"}}]})
    assert shown["web.backend"]["bocha"]["api_key_env"] == "BOCHA_API_KEY"
    assert shown["hooks"][0]["env"]["GITHUB_TOKEN_ENV"] == ce.MASK


def test_scrub_replaces_known_values_even_inside_a_repr():
    hidden = ce.secret_values({"mcp_servers": {"m": {"command": "srv", "args": ["--api-key", "k-sentinel"]}}})
    assert hidden == {"k-sentinel"}
    assert "k-sentinel" not in ce.scrub(str(["srv", "--api-key", "k-sentinel"]), hidden)


def test_a_misspelt_hook_event_is_an_error_not_a_silent_no_op():
    from flywhl_harness.config import HOOK_EVENTS
    from flywhl_harness.policy.hooks import HookEvent

    assert set(HOOK_EVENTS) == {v for k, v in vars(HookEvent).items() if k.isupper()}
    errors = ce.validate({"hooks": [{"event": "pre_tool_us", "command": "true"}]})
    assert "pre_tool_use" in errors["hooks"]
    assert "command" in ce.validate({"hooks": [{"event": "stop", "command": " "}]})["hooks"]
