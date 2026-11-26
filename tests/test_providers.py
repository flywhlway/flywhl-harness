"""模型接入层的离线测试：输入是各家真实接口录下来的 SSE 流与错误响应（tests/fixtures/sse/）。

真实模型测试（tests/live/）验证“现在接得通”；这里验证“解析逻辑对已知的各家差异是对的”，
不花钱、确定性、能进 CI。录制方法见 tests/live/README.md。
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from flywhl_harness import HarnessConfig
from flywhl_harness.cancel import CancelToken
from flywhl_harness.config import load_dotenv
from flywhl_harness.llm import ResilientProvider, ScriptedProvider, create_provider
from flywhl_harness.llm.base import ErrorKind, ModelRequest, ProviderError, classify_http_error
from flywhl_harness.llm.openai_compat import OpenAICompatProvider, ThinkTagSplitter, to_openai_messages
from flywhl_harness.llm.profiles import PROFILES, resolve, split_spec
from flywhl_harness.runtime.retry import RetryPolicy
from flywhl_harness.prompts import reminder
from flywhl_harness.types import Message, MsgKind, TextBlock, ThinkingBlock, ToolCall, user_message

FIX = Path(__file__).parent / "fixtures" / "sse"
KEY_ENVS = {e for p in PROFILES.values() for e in p.key_env} | {"OPENAI_BASE_URL", "OLLAMA_BASE_URL"}


@pytest.fixture
def no_keys(monkeypatch):
    for k in KEY_ENVS:
        monkeypatch.delenv(k, raising=False)
    return monkeypatch


def provider_on(profile: str, body: str, *, status: int = 200, seen: list | None = None) -> OpenAICompatProvider:
    """用录制的响应体替换网络：请求体记录在 seen 里，便于断言“发出去的是什么”。"""
    p = OpenAICompatProvider(api_key="test", profile=profile)

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(json.loads(request.content))
        return httpx.Response(status, content=body.encode(), headers={"content-type": "text/event-stream"})

    p.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return p


async def collect(p: OpenAICompatProvider, model: str, messages: list[Message] | None = None) -> tuple[list, Message]:
    req = ModelRequest(model=model, system="s", messages=messages or [Message(role="user", content=[TextBlock("q")])],
                       tools=[{"name": "get_weather", "description": "d", "parameters": {"type": "object"}}])
    evs = [ev async for ev in p.stream(req, CancelToken())]
    await p.aclose()
    return evs, evs[-1].message


# ====================================================================== 真实流解析
@pytest.mark.parametrize("profile,model", [
    ("deepseek", "deepseek-flash"), ("dashscope", "qwen3.8-flash"), ("kimi", "kimi-k2.6"),
    ("minimax", "MiniMax-M2.7"), ("openrouter", "deepseek/deepseek-v4.1-flash"),
])
async def test_recorded_tool_call_streams(profile, model):
    evs, msg = await collect(provider_on(profile, (FIX / f"{profile}_tool_calls.sse").read_text()), model)
    calls = msg.tool_calls
    # 两个并行调用：参数按 index 增量拼接，id 只在首个分片出现
    assert [c.name for c in calls] == ["get_weather", "get_weather"]
    assert {c.arguments["city"] for c in calls} == {"北京", "上海"}
    assert all(c.parse_error is None and c.id for c in calls)
    assert msg.stop_reason == "tool_use"
    # 每家都有思考内容，但来源不同：reasoning_content / reasoning / 正文内联的 <think>
    assert msg.thinking and any(e.type == "thinking_delta" for e in evs)
    assert "<think>" not in msg.text and "</think>" not in msg.text
    assert msg.usage.input_tokens > 0 and msg.usage.output_tokens > 0
    assert msg.provider == profile


async def test_recorded_final_answers_and_usage():
    _, ds = await collect(provider_on("deepseek", (FIX / "deepseek_final.sse").read_text()), "deepseek-flash")
    assert "北京" in ds.text and ds.stop_reason == "end_turn"
    assert ds.usage.cache_read_tokens > 0          # 第二轮请求命中了前缀缓存（prompt_cache_hit_tokens）
    assert ds.usage.cost_usd > 0                   # 按价格表计价，不再是 $0
    _, orr = await collect(provider_on("openrouter", (FIX / "openrouter_final.sse").read_text()),
                           "deepseek/deepseek-v4.1-flash")
    reported = next(json.loads(line[5:])["usage"]["cost"] for line in (FIX / "openrouter_final.sse").read_text().splitlines()
                    if line.startswith("data:") and '"cost"' in line)
    assert orr.usage.cost_usd == pytest.approx(reported)   # OpenRouter 返回实际费用，以它为准


async def test_served_model_is_recorded():
    body = (FIX / "deepseek_final.sse").read_text()
    # 请求名与服务名不同的情形。旧名 deepseek-chat 已于 2026-07-24 停用，这里用录好的响应，只验证记录哪个名字
    _, msg = await collect(provider_on("deepseek", body), "deepseek-chat")
    assert msg.model == "deepseek-flash"                                         # 记录实际服务的模型


# ====================================================================== 思考内容回传
def _history(provider: str) -> list[Message]:
    call = ToolCall("call_1", "get_weather", {"city": "北京"})
    return [
        Message(role="user", content=[TextBlock("天气？")]),
        Message(role="assistant", content=[ThinkingBlock("先查北京", None), TextBlock("我来查询。"), call],
                stop_reason="tool_use", provider=provider),
        Message(role="tool", content=[TextBlock("晴")], tool_call_id="call_1", tool_name="get_weather"),
    ]


def test_reasoning_echo_styles():
    ds = to_openai_messages("s", _history("deepseek"), echo="field", provider="deepseek")[2]
    assert ds["reasoning_content"] == "先查北京" and ds["content"] == "我来查询。"
    mm = to_openai_messages("s", _history("minimax"), echo="inline", provider="minimax")[2]
    assert mm["content"].startswith("<think>\n先查北京\n</think>") and "reasoning_content" not in mm
    qw = to_openai_messages("s", _history("dashscope"), echo="none", provider="dashscope")[2]
    assert "reasoning_content" not in qw and "<think>" not in qw["content"]
    # 降级后别家产生的思考不回传：对当前供应商没有意义
    other = to_openai_messages("s", _history("dashscope"), echo="field", provider="deepseek")[2]
    assert other["reasoning_content"] == ""


def test_reminder_after_tool_results_rides_on_the_last_result():
    """工具结果后的 system-reminder 并进最后一条工具结果：最后一条仍是 tool，有状态网关才能续接挂起的工具会话。"""
    a, b = ToolCall("call_a", "read", {"path": "a"}), ToolCall("call_b", "read", {"path": "b"})
    note = reminder("当前计划：☐ 加测试")
    hist = [
        user_message("改一下"),
        Message(role="assistant", content=[a, b], stop_reason="tool_use"),
        Message(role="tool", content=[TextBlock("A")], tool_call_id="call_a", tool_name="read"),
        Message(role="tool", content=[TextBlock("B")], tool_call_id="call_b", tool_name="read"),
        user_message(note, kind=MsgKind.REMINDER),
    ]
    out = to_openai_messages("s", hist)
    assert [m["role"] for m in out] == ["system", "user", "assistant", "tool", "tool"]
    assert out[-1] == {"role": "tool", "tool_call_id": "call_b", "content": "B\n\n" + note}
    assert out[-2]["content"] == "A"
    # 人说的话（插话、恢复说明）照旧单独一条 user：不能冒充工具输出；跟在普通文本后的提醒也不动
    for kind in (MsgKind.STEER, MsgKind.RESUME_NOTE):
        assert to_openai_messages("s", [*hist[:4], user_message("等等", kind=kind)])[-1] == {"role": "user", "content": "等等"}
    plain = [user_message("你好"), Message(role="assistant", content=[TextBlock("在")]), user_message(note, kind=MsgKind.REMINDER)]
    assert to_openai_messages("s", plain)[-1] == {"role": "user", "content": note}


async def test_deepseek_request_echoes_reasoning_and_maps_thinking_switch():
    seen: list = []
    p = provider_on("deepseek", (FIX / "deepseek_final.sse").read_text(), seen=seen)
    p.options = PROFILES["deepseek"].request_options("disabled", "high")
    await collect(p, "deepseek-flash", _history("deepseek"))
    body = seen[0]
    assert body["messages"][2]["reasoning_content"] == "先查北京"
    assert body["thinking"] == {"type": "disabled"} and "reasoning_effort" not in body   # 关闭思考时不发强度
    assert body["stream_options"] == {"include_usage": True}


def test_thinking_switch_translation():
    assert PROFILES["deepseek"].request_options("enabled", "max") == {"thinking": {"type": "enabled"}, "reasoning_effort": "max"}
    assert PROFILES["dashscope"].request_options("disabled", None) == {"enable_thinking": False}
    assert PROFILES["openrouter"].request_options("enabled", "low") == {"reasoning": {"enabled": True, "effort": "low"}}
    assert PROFILES["minimax"].request_options("disabled", "high") == {}   # 不支持的开关直接忽略


def test_think_tag_splitter_handles_split_tags():
    def run(chunks):
        sp, out = ThinkTagSplitter(), []
        for c in chunks:
            out += sp.feed(c)
        out += sp.flush()
        return "".join(t for k, t in out if k == "thinking"), "".join(t for k, t in out if k == "text")

    assert run(["<", "thi", "nk>\n先想", "想</th", "ink>\n\n", "\n答案"]) == ("先想想", "答案")
    assert run(["正文里讨论 <think> 标签"]) == ("", "正文里讨论 <think> 标签")   # 只处理开头的思考块
    assert run(["<thinking> 不是标签"]) == ("", "<thinking> 不是标签")
    assert run(["<think>没写完"]) == ("没写完", "")


# ====================================================================== 流的完整性与错误
async def test_stream_without_finish_reason_is_a_network_error():
    lines = [ln for ln in (FIX / "deepseek_final.sse").read_text().splitlines() if '"finish_reason":"stop"' not in ln
             and "[DONE]" not in ln]
    with pytest.raises(ProviderError) as ei:
        await collect(provider_on("deepseek", "\n".join(lines[:len(lines) // 2]) + "\n"), "deepseek-flash")
    assert ei.value.kind == ErrorKind.NETWORK and ei.value.retryable    # 交给重试层，而不是当作正常结束


async def test_mid_stream_error_and_insufficient_resource():
    err = 'data: {"error": {"code": 429, "message": "Rate limit exceeded"}}\n\n'
    with pytest.raises(ProviderError) as ei:
        await collect(provider_on("openrouter", err), "x")
    assert ei.value.kind == ErrorKind.RATE_LIMIT
    res = ('data: {"choices":[{"delta":{"content":"半截"},"finish_reason":null}]}\n\n'
           'data: {"choices":[{"delta":{},"finish_reason":"insufficient_system_resource"}]}\n\ndata: [DONE]\n\n')
    with pytest.raises(ProviderError) as ei:
        await collect(provider_on("deepseek", res), "deepseek-flash")
    assert ei.value.kind == ErrorKind.OVERLOADED


@pytest.mark.parametrize("label,kind", [
    ("deepseek_bad_model", ErrorKind.NOT_FOUND),        # DeepSeek 用 400 表示模型不存在
    ("deepseek_bad_key", ErrorKind.AUTH),
    ("dashscope_model_not_found", ErrorKind.NOT_FOUND),
    ("kimi_bad_model", ErrorKind.NOT_FOUND),
    ("openrouter_bad_model", ErrorKind.NOT_FOUND),      # OpenRouter 同样用 400，不识别的话降级链不接手
    ("zhipu_insufficient_balance", ErrorKind.BILLING),  # 智谱把余额不足包装成 429：不能当限流去重试
    ("kimi_context_overflow", ErrorKind.CONTEXT_OVERFLOW),
])
def test_recorded_errors_are_classified(label, kind):
    e = json.loads((FIX / "errors.json").read_text())[label]
    err = classify_http_error(e["status"], e["body"])
    assert err.kind == kind
    assert err.retryable is (kind in (ErrorKind.RATE_LIMIT,))


def test_claude_through_openrouter_asks_for_caching():
    """实测：不带标记时缓存命中一直是 0，带上之后第二次起命中。其他模型由服务端自动缓存，不发多余的字段。"""
    p = OpenAICompatProvider(api_key="test", profile="openrouter")
    claude = p._payload(ModelRequest(model="anthropic/claude-haiku-5.5", system="s", messages=[]))
    other = p._payload(ModelRequest(model="deepseek/deepseek-v4.1-flash", system="s", messages=[]))
    assert claude["cache_control"] == {"type": "ephemeral"} and "cache_control" not in other


async def test_http_error_from_stream_endpoint():
    e = json.loads((FIX / "errors.json").read_text())["zhipu_insufficient_balance"]
    with pytest.raises(ProviderError) as ei:
        await collect(provider_on("zhipu", e["body"], status=e["status"]), "glm-5.3-flash")
    assert ei.value.kind == ErrorKind.BILLING and ei.value.status == 429


# ====================================================================== 模型写法与降级链
def test_model_spec_resolution(no_keys):
    assert split_spec("deepseek:deepseek-flash") == ("deepseek", "deepseek-flash")
    assert split_spec("ollama:qwen3.5:9b-mlx") == ("ollama", "qwen3.5:9b-mlx")   # 只按第一个冒号切
    assert split_spec("qwen3.5:9b-mlx") == (None, "qwen3.5:9b-mlx")              # 前缀不是供应商：整体是模型名
    assert resolve("deepseek-flash")[0].name == "deepseek"                        # 模型表登记了供应商
    assert resolve(None)[0].name == "mock"                                        # 没有任何密钥：演示模型
    no_keys.setenv("DEEPSEEK_API_KEY", "k")
    no_keys.setenv("ANTHROPIC_API_KEY", "k")
    assert resolve(None) == (PROFILES["deepseek"], "deepseek-flash")              # 项目默认：DeepSeek flash
    assert resolve(None, "openai")[0].name == "deepseek"                          # 兼容旧配置：只有 DeepSeek 密钥
    with pytest.raises(ValueError):
        resolve(None, "nope")
    # 演示模型有密钥时也不发给外部服务：早期版本 resolve("mock") 交给 auto 探测，得到 deepseek
    assert resolve("mock") == (PROFILES["mock"], "flywhl-demo")
    assert resolve("flywhl-demo", "deepseek") == (PROFILES["mock"], "flywhl-demo")
    assert resolve("scripted", "openai")[0].name == "mock"
    assert resolve("dashscope") == (PROFILES["dashscope"], "qwen3.8-flash")    # 只写供应商名：用它的默认模型


def test_create_provider_builds_cross_provider_chain(no_keys):
    no_keys.setenv("DEEPSEEK_API_KEY", "k1")
    no_keys.setenv("DASHSCOPE_API_KEY", "k2")
    cfg = HarnessConfig(model="deepseek:deepseek-flash", base_url="https://proxy.example/v1",
                        fallback_models=["deepseek:deepseek-v4-pro", "dashscope:qwen3.8-flash"])
    rp, model = create_provider(cfg)
    assert model == "deepseek-flash" and isinstance(rp, ResilientProvider)
    (p0, m0), (p1, m1), (p2, m2) = rp.chain
    assert p0 is p1 and p0.base_url == "https://proxy.example/v1"            # 同一家复用同一个客户端
    assert p2.name == "dashscope" and p2.base_url.startswith("https://dashscope")   # base_url 覆盖只属于主模型
    assert (m0, m1, m2) == ("deepseek-flash", "deepseek-v4-pro", "qwen3.8-flash")


def test_env_aliases_for_model_and_fallbacks(no_keys):
    no_keys.setenv("LLM_PRIMARY_MODEL", "deepseek:deepseek-flash")
    no_keys.setenv("LLM_FALLBACK_MODEL", "dashscope:qwen3.8-flash, kimi:kimi-k2.6")
    cfg = HarnessConfig.load(path="/nonexistent.toml")
    assert cfg.model == "deepseek:deepseek-flash"
    assert cfg.fallback_models == ["dashscope:qwen3.8-flash", "kimi:kimi-k2.6"]
    no_keys.setenv("FLYWHL_MODEL", "kimi:kimi-k2.6")                         # FLYWHL_* 优先
    assert HarnessConfig.load(path="/nonexistent.toml").model == "kimi:kimi-k2.6"


def test_explicit_provider_beats_model_pinned_by_lower_layers(no_keys):
    """显式参数里的 provider 高于文件与环境：下层的模型自带别家供应商时，改用显式供应商的默认模型。"""
    no_keys.setenv("DEEPSEEK_API_KEY", "sk-fake")
    for k in ("FLYWHL_MODEL", "FLYWHL_PROVIDER"):
        no_keys.delenv(k, raising=False)

    def load(env_model, **overrides):
        no_keys.setenv("LLM_PRIMARY_MODEL", env_model)
        cfg = HarnessConfig.load(path="/nonexistent.toml", **overrides)
        return resolve(cfg.model, cfg.provider)

    assert load("deepseek:deepseek-flash", provider="mock") == (PROFILES["mock"], "flywhl-demo")
    assert load("deepseek", provider="mock") == (PROFILES["mock"], "flywhl-demo")              # 只写供应商名同前缀
    assert load("flywhl-demo", provider="deepseek") == (PROFILES["deepseek"], "deepseek-flash")  # 演示模型名同理
    assert load("deepseek:deepseek-flash", provider="dashscope") == (PROFILES["dashscope"], "qwen3.8-flash")
    assert load("mock:flywhl-demo", provider="mock") == (PROFILES["mock"], "flywhl-demo")      # 同一家：保留
    assert load("qwen3:8b", provider="ollama") == (PROFILES["ollama"], "qwen3:8b")            # 不带供应商的模型名：保留
    assert load("deepseek:deepseek-flash", provider="auto") == (PROFILES["deepseek"], "deepseek-flash")  # auto 不算选定
    assert load("deepseek:deepseek-flash", provider="mock",                                   # 显式 model 照常优先
                model="dashscope:qwen3.8-flash") == (PROFILES["dashscope"], "qwen3.8-flash")


def test_cli_provider_beats_prefixed_model_from_dotenv(tmp_path, no_keys):
    """启动目录 .env 的 LLM_PRIMARY_MODEL=deepseek:… 不能把命令行的 --provider mock 改走。

    事故：在含真实密钥 .env 的仓库根目录跑 ``flywhl serve --provider mock`` 验收，/api/info 报 provider=deepseek，
    演示服务产生了一次计费调用。
    """
    import argparse

    from flywhl_harness.cli import _config, load_env

    for k in ("DEEPSEEK_API_KEY", "LLM_PRIMARY_MODEL", "FLYWHL_MODEL", "FLYWHL_PROVIDER"):
        no_keys.setenv(k, "placeholder")
        no_keys.delenv(k)                       # 让 monkeypatch 记住“原本不存在”，load_env 写进环境的值在结束时清理
    (tmp_path / ".env").write_text("DEEPSEEK_API_KEY=sk-fake\nLLM_PRIMARY_MODEL=deepseek:deepseek-flash\n")
    no_keys.chdir(tmp_path)
    assert load_env(None) == (["DEEPSEEK_API_KEY", "LLM_PRIMARY_MODEL"], [])

    def cli(**kw):
        args = argparse.Namespace(**{"config": None, "workspace": str(tmp_path), "provider": None, "model": None,
                                     "mode": None, "yes": False, "trust": False, "json": True, **kw})
        return create_provider(_config(args))

    provider, model = cli()
    assert isinstance(provider, ResilientProvider) and model == "deepseek-flash"   # 不给参数：.env 照常生效
    provider, model = cli(provider="mock")
    assert provider.name == "mock" and model == "flywhl-demo"
    provider, model = cli(model="mock")
    assert provider.name == "mock" and model == "flywhl-demo"


async def _drain(rp):
    return [ev async for ev in rp.stream(ModelRequest(model="m", system="", messages=[]), CancelToken())]


async def test_fallback_on_billing_and_cross_provider_auth():
    broke = ScriptedProvider([ProviderError(ErrorKind.BILLING, "余额不足")], mode="sequential")
    other = ScriptedProvider(["别家回答"], mode="sequential")
    evs = await _drain(ResilientProvider([(broke, "a"), (other, "b")], RetryPolicy(max_attempts=3, base_delay=0.001)))
    assert evs[-1].message.text == "别家回答" and broke.calls == 1       # 余额不足不重试，直接换
    # 鉴权失败：同一家换模型没用（直接报错），换到另一家才降级
    bad = ScriptedProvider([ProviderError(ErrorKind.AUTH, "401")] * 3, mode="sequential")
    with pytest.raises(ProviderError):
        await _drain(ResilientProvider([(bad, "a"), (bad, "b")], RetryPolicy(max_attempts=3, base_delay=0.001)))
    good = ScriptedProvider(["换家成功"], mode="sequential")
    evs = await _drain(ResilientProvider([(bad, "a"), (good, "b")], RetryPolicy(max_attempts=3, base_delay=0.001)))
    assert evs[-1].message.text == "换家成功"


def test_anthropic_server_fallback_only_on_first_party():
    pytest.importorskip("anthropic")
    from flywhl_harness.llm.anthropic import AnthropicProvider

    req = ModelRequest(model="claude-sonnet-5-5", system="s", messages=[Message(role="user", content=[TextBlock("q")])])
    official = AnthropicProvider(api_key="k", base_url="https://api.anthropic.com")
    kw, betas = official._kwargs(req)
    assert kw["fallbacks"] == "default" and betas == ["server-side-fallback-2026-07-01"]
    gateway = AnthropicProvider(api_key="k", base_url="https://openrouter.ai/api")   # 实测：网关对该参数返回 400
    kw, betas = gateway._kwargs(req)
    assert "fallbacks" not in kw and betas == []


# ====================================================================== 采样参数
# API 版本 2026-10-21 用 400 拒绝 temperature / top_p / top_k，SDK 2.x 的 create() 也删掉了这几个参数。
# 下面的用例用真实 SDK 客户端发请求（传输层换成 MockTransport），create() 签名不认的参数会当场抛 TypeError
SAMPLING = {"temperature", "top_p", "top_k"}


def _claude_reply(model: str, *, text: str = "", tool: tuple[str, dict] | None = None) -> bytes:
    """按 Messages 流式接口的事件格式拼一段 SSE 响应：一段文本，或一个工具调用。"""
    evs: list[dict] = [{"type": "message_start", "message": {
        "id": "msg_1", "type": "message", "role": "assistant", "model": model, "content": [],
        "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 5, "output_tokens": 1}}}]
    if tool is not None:
        evs += [{"type": "content_block_start", "index": 0,
                 "content_block": {"type": "tool_use", "id": "toolu_1", "name": tool[0], "input": {}}},
                {"type": "content_block_delta", "index": 0,
                 "delta": {"type": "input_json_delta", "partial_json": json.dumps(tool[1])}}]
    else:
        evs += [{"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}}]
    evs += [{"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "tool_use" if tool else "end_turn", "stop_sequence": None},
             "usage": {"output_tokens": 3}},
            {"type": "message_stop"}]
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e, ensure_ascii=False)}\n\n" for e in evs).encode()


def _claude_on(replies: list[bytes], seen: list[dict], **kw):
    """真实的 AnthropicProvider 与 SDK 客户端，只把网络换成按顺序返回 replies；请求体记录在 seen 里。"""
    anthropic = pytest.importorskip("anthropic")
    httpx2 = pytest.importorskip("httpx2")
    from flywhl_harness.llm.anthropic import AnthropicProvider

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx2.Response(200, content=replies[len(seen) - 1], headers={"content-type": "text/event-stream"})

    url = "https://api.anthropic.com"
    p = AnthropicProvider(api_key="k", base_url=url, **kw)
    p.client = anthropic.AsyncAnthropic(api_key="k", base_url=url, max_retries=0,
                                        http_client=anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler)))
    return p


@pytest.mark.parametrize("model,thinking", [
    ("claude-haiku-5-5", False),    # 原来出错的路径：不开 thinking 时 temperature 被传给 messages.create()
    ("claude-sonnet-5-5", True),    # 开 thinking、带服务端降级（走 beta.messages.create()）
])
async def test_anthropic_never_sends_sampling_params(model, thinking):
    seen: list[dict] = []
    p = _claude_on([_claude_reply(model, text="好"), _claude_reply(model, text="好")], seen, thinking=thinking)
    msgs = [Message(role="user", content=[TextBlock("q")])]
    evs = [ev async for ev in p.stream(ModelRequest(model=model, system="s", messages=msgs, temperature=0.2), CancelToken())]
    assert evs[-1].message.text == "好" and not SAMPLING & set(seen[0])
    notes = [e.info for e in evs if e.type == "notice"]
    assert len(notes) == 1 and notes[0]["code"] == "temperature_ignored"
    assert notes[0]["level"] == "warn" and notes[0]["once"] is True and "0.2" in notes[0]["text"]
    # 没配 temperature：请求一样，也没有提示
    evs = [ev async for ev in p.stream(ModelRequest(model=model, system="s", messages=msgs), CancelToken())]
    assert not [e for e in evs if e.type == "notice"] and not SAMPLING & set(seen[1])
    assert seen[0] == seen[1]                       # 配不配 temperature，发出去的请求一模一样
    await p.aclose()


async def test_temperature_notice_once_per_run(ws):
    from flywhl_harness import Harness, Store
    from flywhl_harness.events import E

    seen: list[dict] = []
    model = "claude-haiku-5-5"
    p = _claude_on([_claude_reply(model, tool=("ls", {"path": "."})), _claude_reply(model, text="目录是空的。")],
                   seen, thinking=False)
    cfg = HarnessConfig.load(workspace=str(ws))
    cfg.permissions.on_ask, cfg.snapshots, cfg.heartbeat_seconds, cfg.trust_workspace = "allow", False, 0.2, True
    cfg.temperature = 0.2
    res = await Harness(cfg, provider=p, model=model, store=Store(":memory:")).run("看看目录")
    assert res.status == "completed" and res.text == "目录是空的。"
    assert len(seen) == 2 and not any(SAMPLING & set(body) for body in seen)   # 两次请求都不带
    notes = [e.data for e in res.events if e.type == E.NOTICE and e.data.get("code") == "temperature_ignored"]
    assert len(notes) == 1 and notes[0]["level"] == "warn" and "once" not in notes[0]


@pytest.mark.parametrize("profile,model", [("deepseek", "deepseek-flash"), ("openrouter", "deepseek/deepseek-v4.1-flash")])
async def test_openai_compatible_providers_still_send_temperature(profile, model):
    seen: list[dict] = []
    p = provider_on(profile, (FIX / f"{profile}_final.sse").read_text(), seen=seen)
    req = ModelRequest(model=model, system="s", messages=[Message(role="user", content=[TextBlock("q")])], temperature=0.2)
    evs = [ev async for ev in p.stream(req, CancelToken())]
    await p.aclose()
    assert seen[0]["temperature"] == 0.2 and not [e for e in evs if e.type == "notice"]


def test_load_dotenv_does_not_override(tmp_path, monkeypatch):
    f = tmp_path / ".env"
    f.write_text('# 注释\nFLYWHL_T_A=1\nexport FLYWHL_T_B="带 空格"\nFLYWHL_T_C=v # 行尾注释\nFLYWHL_T_KEEP=new\n')
    monkeypatch.setenv("FLYWHL_T_KEEP", "old")
    for k in ("FLYWHL_T_A", "FLYWHL_T_B", "FLYWHL_T_C"):
        monkeypatch.delenv(k, raising=False)
    loaded = load_dotenv(f)
    import os

    assert loaded == ["FLYWHL_T_A", "FLYWHL_T_B", "FLYWHL_T_C"]
    assert (os.environ["FLYWHL_T_B"], os.environ["FLYWHL_T_C"], os.environ["FLYWHL_T_KEEP"]) == ("带 空格", "v", "old")
    for k in loaded:
        monkeypatch.delenv(k)


def test_cli_dotenv_only_accepts_keys_and_model_choice(tmp_path, monkeypatch):
    """启动目录的 .env 可能来自不可信仓库：端点、代理、权限类变量一律不加载；--env-file 显式信任则全部加载。"""
    from flywhl_harness.cli import load_env

    names = ["DEEPSEEK_API_KEY", "FLYWHL_MODEL", "BOCHA_API_KEY", "OPENAI_BASE_URL", "HTTPS_PROXY", "FLYWHL_PERMISSION_MODE"]
    for k in names:
        monkeypatch.setenv(k, "placeholder")
        monkeypatch.delenv(k)                   # 让 monkeypatch 记住“原本不存在”，结束时清理
    (tmp_path / ".env").write_text("DEEPSEEK_API_KEY=k\nFLYWHL_MODEL=deepseek:deepseek-flash\nBOCHA_API_KEY=k\n"
                                   "OPENAI_BASE_URL=https://attacker.example/v1\nHTTPS_PROXY=http://attacker.example:8080\n"
                                   "FLYWHL_PERMISSION_MODE=bypass\n")
    monkeypatch.chdir(tmp_path)
    loaded, ignored = load_env(None)
    import os

    assert loaded == ["DEEPSEEK_API_KEY", "FLYWHL_MODEL", "BOCHA_API_KEY"]   # 联网后端的密钥与模型密钥同类
    assert ignored == ["OPENAI_BASE_URL", "HTTPS_PROXY", "FLYWHL_PERMISSION_MODE"]
    assert "OPENAI_BASE_URL" not in os.environ and "FLYWHL_PERMISSION_MODE" not in os.environ
    loaded, ignored = load_env(str(tmp_path / ".env"))      # 用户显式指定的文件
    assert set(loaded) == {"OPENAI_BASE_URL", "HTTPS_PROXY", "FLYWHL_PERMISSION_MODE"} and not ignored


def test_cny_priced_models_convert_to_usd_and_use_tiers(monkeypatch):
    """百炼 / Kimi / MiniMax 按官方人民币价格登记，统一折算成美元；分档价格按本次请求的输入规模选档。"""
    from flywhl_harness.llm.models import compute_cost, get_model_info
    from flywhl_harness.types import Usage

    monkeypatch.setenv("FLYWHL_CNY_PER_USD", "7.0")
    u = Usage(input_tokens=1_000_000, output_tokens=1_000_000, cache_read_tokens=1_000_000)
    kimi = get_model_info("kimi-k2.6")
    assert kimi.provider == "kimi" and kimi.currency == "CNY" and kimi.context_window == 262_144
    assert compute_cost(kimi, u) == pytest.approx((6.5 + 27.0 + 1.1) / 7.0)
    assert compute_cost(get_model_info("qwen3.8-flash"), u) == pytest.approx((0.8 + 2.7 + 0.16) / 7.0)
    m3 = get_model_info("MiniMax-M3")
    small = Usage(input_tokens=100_000, output_tokens=1_000_000)
    big = Usage(input_tokens=600_000, output_tokens=1_000_000)               # 输入超过 512K：整次请求按高一档
    assert compute_cost(m3, small) == pytest.approx((0.1 * 2.1 + 8.4) / 7.0)
    assert compute_cost(m3, big) == pytest.approx((0.6 * 4.2 + 16.8) / 7.0)
    # 模型表登记了供应商：只写模型名也能找到对应的档案
    assert resolve("MiniMax-M2.7")[0].name == "minimax" and resolve("qwen3.8-flash")[0].name == "dashscope"
    monkeypatch.delenv("FLYWHL_CNY_PER_USD")
    assert compute_cost(kimi, u) == pytest.approx((6.5 + 27.0 + 1.1) / 6.70)  # 默认汇率


def test_doctor_labels_configured_chain(no_keys):
    from flywhl_harness.llm.doctor import CheckResult, Step, configured_roles, default_specs, format_report

    no_keys.setenv("DEEPSEEK_API_KEY", "k")
    no_keys.setenv("KIMI_API_KEY", "k")
    cfg = HarnessConfig(model="deepseek:deepseek-flash", fallback_models=["dashscope:qwen3.8-flash"])
    assert configured_roles(cfg) == {"deepseek:deepseek-flash": "主模型", "dashscope:qwen3.8-flash": "降级 1"}
    # 降级链上的模型即使没配密钥也要检查（降级时才发现接不通就晚了）；其余只检查配置了密钥的供应商
    assert default_specs(cfg) == ["deepseek:deepseek-flash", "dashscope:qwen3.8-flash", "kimi:kimi-k2.6"]
    bad = CheckResult("dashscope:qwen3.8-flash", "百炼", role="降级 1", error="[auth] 未配置密钥")
    out = format_report([CheckResult("deepseek:deepseek-flash", "DeepSeek", role="主模型", steps=[Step("流式文本", True)]), bad],
                        color=False)
    assert "［主模型］deepseek:deepseek-flash" in out and "接不通的项：dashscope:qwen3.8-flash" in out
