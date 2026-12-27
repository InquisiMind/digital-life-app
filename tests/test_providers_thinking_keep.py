"""LLM Provider — thinking_keep_mode 行为校验。

覆盖四件事：
1. resolve_provider 按模型名路由到正确 family class
2. reuse 家族（GLMProvider）：跨轮 reasoning 拼回 assistant message 的 reasoning_content 字段
3. drop 家族（GenericOpenAIProvider，Qwen/Kimi/Moonshot 默认走这个）：
   完全不动历史 messages，不写 reasoning_content —— 这是修 DeepSeek-Reasoner 多轮 400 的关键
4. DeepSeekProvider（2026-11-29）：思考开关按档位，思考开启时回传 reasoning_content，
   并给缺字段的 assistant 消息补空串（官方端点本轮工具链的硬约束）

GenericOpenAIProvider 保持默认 mode=drop 这一不变量。
"""
from __future__ import annotations

from infrastructure.ai.providers import (
    DeepSeekProvider,
    GLMProvider,
    GenericOpenAIProvider,
    OpenAIReasoningProvider,
    StepFunProvider,
    resolve_provider,
)


# ─────────────────── resolve_provider 路由 ───────────────────


def test_resolve_glm_family():
    assert isinstance(resolve_provider("glm-5.2"), GLMProvider)
    assert isinstance(resolve_provider("GLM-4.6"), GLMProvider)
    assert isinstance(resolve_provider("glm-z1-air"), GLMProvider)


def test_resolve_stepfun_family():
    # step- 前缀的文本模型路由到 StepFunProvider
    for model in ["step-3.7-flash", "step-3.5-flash", "step-2-16k", "step-3"]:
        p = resolve_provider(model)
        assert isinstance(p, StepFunProvider), f"{model} 应路由到 StepFunProvider"
        assert p.thinking_keep_mode == "reuse"


def test_resolve_stepfun_not_misroute_unsupported_models():
    """非 step- 前缀的 step-* 不应误匹配（这里无 LLM 入口，仅防御性）。"""
    # stepfun 字面量也匹配
    assert isinstance(resolve_provider("stepfun-custom"), StepFunProvider)
    # gpt-4o 等不该走 StepFun
    assert not isinstance(resolve_provider("gpt-4o"), StepFunProvider)
    assert not isinstance(resolve_provider("deepseek-reasoner"), StepFunProvider)


def test_resolve_openai_reasoning_family():
    assert isinstance(resolve_provider("o1-preview"), OpenAIReasoningProvider)
    assert isinstance(resolve_provider("o3-mini"), OpenAIReasoningProvider)
    assert isinstance(resolve_provider("o4-mini"), OpenAIReasoningProvider)


def test_resolve_generic_openai_for_domestic_models():
    # Qwen / Kimi / Moonshot / 裸 GPT 走 GenericOpenAIProvider（drop）；
    # deepseek-* 走 DeepSeekProvider（2026-10-30 DS 官方直连接入后认领；2026-11-29
    # 起按档位开思考，思考内容 reuse 回传）
    p = resolve_provider("deepseek-reasoner")
    assert isinstance(p, DeepSeekProvider), "deepseek-reasoner 应路由到 DeepSeekProvider"
    assert p.thinking_keep_mode == "reuse"
    for model in ["qwen-max", "kimi-k1.5", "moonshot-v1-8k", "gpt-4o", "unknown-model"]:
        p = resolve_provider(model)
        assert isinstance(p, GenericOpenAIProvider), f"{model} 应路由到 GenericOpenAIProvider"
        assert p.thinking_keep_mode == "drop"


# ─────────────────── thinking_keep_mode=reuse（GLM）───────────────────


def test_glm_reuse_injects_reasoning_content_into_assistant():
    """GLM 跨轮延续：历史 assistant 的 reasoning_content 字段被 patch 上本轮 reasoning。"""
    provider = GLMProvider()
    assert provider.thinking_keep_mode == "reuse"

    messages = [
        {"role": "user", "content": "ping"},
        {"role": "assistant", "content": "pong"},
    ]
    reasonings = ["我决定回复 pong 因为用户说 ping"]
    result = provider.inject_into_messages(messages, reasonings)

    # 不动原始 messages list（_BaseProvider 返回 new list）
    assert "reasoning_content" not in messages[1]
    # 新 list 的 assistant 被注入 reasoning_content
    assert result[1]["reasoning_content"] == "我决定回复 pong 因为用户说 ping"
    # 保留 content
    assert result[1]["content"] == "pong"


def test_glm_reuse_skips_fake_assistant():
    """_is_fake 占位的 assistant 不应被注入。"""
    provider = GLMProvider()
    messages = [
        {"role": "assistant", "content": "占位", "_is_fake": True},
        {"role": "assistant", "content": "真回复"},
    ]
    result = provider.inject_into_messages(messages, ["上一轮思考"])
    assert "reasoning_content" not in result[0]  # fake 不动
    assert result[1]["reasoning_content"] == "上一轮思考"  # 真的注入


def test_glm_reuse_truncates_long_reasoning():
    provider = GLMProvider()
    messages = [{"role": "assistant", "content": "ok"}]
    long_think = "x" * 1000
    result = provider.inject_into_messages(messages, [long_think])
    trimmed = result[0]["reasoning_content"]
    # 300 头 + "…（中段省略）…"（8 字符）+ 300 尾 = 608
    assert len(trimmed) == 608
    assert trimmed.startswith("x" * 300)
    assert trimmed.endswith("x" * 300)
    assert "…" in trimmed


# ─────────────────── thinking_keep_mode=reuse（StepFun）───────────────────


def test_stepfun_reuse_injects_reasoning_content():
    """StepFun 与 GLM 同字段（reasoning_content），reuse 行为一致：拼回 assistant。"""
    provider = StepFunProvider()
    assert provider.thinking_keep_mode == "reuse"

    messages = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "你好"},
    ]
    result = provider.inject_into_messages(messages, ["判断用户在打招呼"])
    # 不动原 messages
    assert "reasoning_content" not in messages[1]
    # 新 list 注入了
    assert result[1]["reasoning_content"] == "判断用户在打招呼"
    assert result[1]["content"] == "你好"


def test_stepfun_maps_depth_like_glm():
    """StepFun 实测接受 reasoning_effort 字段，与 GLM 同一张声明表。"""
    out = StepFunProvider().customize_payload({}, reasoning_config={"depth": "standard"})
    assert out["reasoning_effort"] == "high"


# ─────────────────── reuse_max_rounds（per-provider 上限）───────────────────


def test_reuse_max_rounds_per_provider():
    """每个 provider 类声明自己的 reuse 累积上限。

    GLM=5（实测可维持不漂移）；StepFun=3（轻量模型累积效应强，需收紧）。
    历史背景：原硬编码 max_rounds=10，StepFun Flash 在 wake-499 把 10 轮 reasoning
    累积成"自我指令循环"，跑了 25 轮 add_lesson。
    """
    assert GLMProvider().reuse_max_rounds == 5
    assert StepFunProvider().reuse_max_rounds == 3
    # drop 模式的 provider 不参与 reuse，reuse_max_rounds 值不影响行为，但保持合理默认
    assert GenericOpenAIProvider().reuse_max_rounds == 10


def test_inject_uses_provider_default_when_max_rounds_none():
    """不传 max_rounds → 用 provider 的 reuse_max_rounds 默认值。

    这是 agent.py 调用 inject_into_messages 的新形态（不再 hardcode 10）。
    """
    provider = StepFunProvider()  # reuse_max_rounds=3
    # 5 个 assistant 槽位 + 5 段 reasoning，但只应 patch 最近 3 个
    messages = [{"role": "assistant", "content": f"r{i}"} for i in range(5)]
    reasonings = [f"思考{i}" for i in range(5)]
    result = provider.inject_into_messages(messages, reasonings)  # 不传 max_rounds
    patched = [m for m in result if "reasoning_content" in m]
    assert len(patched) == 3
    # 最近 3 段被注入：思考2/3/4
    assert result[-1]["reasoning_content"] == "思考4"
    assert result[-3]["reasoning_content"] == "思考2"
    # 更早的不动
    assert "reasoning_content" not in result[-4]


def test_explicit_max_rounds_param_still_works():
    """显式传 max_rounds 参数仍然生效（覆盖 provider 默认，用于测试或特殊场景）。"""
    provider = GLMProvider()  # 默认 5
    messages = [{"role": "assistant", "content": f"r{i}"} for i in range(5)]
    reasonings = [f"思考{i}" for i in range(5)]
    # 显式只取最近 1 轮
    result = provider.inject_into_messages(messages, reasonings, max_rounds=1)
    patched = [m for m in result if "reasoning_content" in m]
    assert len(patched) == 1
    assert result[-1]["reasoning_content"] == "思考4"


# ─────────────────── thinking_keep_mode=drop（DeepSeek 等）───────────────────


def test_generic_drop_does_not_inject_reasoning_content():
    """修 DeepSeek-Reasoner 400 bug：GenericOpenAIProvider 不能写 reasoning_content。

    DeepSeek 官方文档明确：多轮 messages 不允许带 reasoning_content 字段，否则 400。
    """
    provider = GenericOpenAIProvider()
    assert provider.thinking_keep_mode == "drop"

    messages = [
        {"role": "user", "content": "ping"},
        {"role": "assistant", "content": "pong"},
    ]
    reasonings = ["上一轮思考"]
    result = provider.inject_into_messages(messages, reasonings)

    # 关键不变量：assistant message 上**没有** reasoning_content 字段
    assert "reasoning_content" not in result[1]
    # 原始 messages 不变
    assert messages == result


def test_openai_reasoning_provider_also_drops():
    """OpenAI o1/o3/o4 官方建议不拼历史 reasoning。"""
    provider = OpenAIReasoningProvider()
    assert provider.thinking_keep_mode == "drop"
    messages = [{"role": "assistant", "content": "ok"}]
    result = provider.inject_into_messages(messages, ["思考"])
    assert "reasoning_content" not in result[0]


# ─────────────────── extract_reasoning 同字段名兼容 ───────────────────


def test_extract_reasoning_via_uniform_field_name():
    """GLM/StepFun/DeepSeek/Qwen/Kimi 出站都用 message.reasoning_content —— 一份抽取逻辑覆盖。"""
    for provider_cls in [GLMProvider, StepFunProvider, GenericOpenAIProvider]:
        p = provider_cls()
        assert p.extract_reasoning({"reasoning_content": "想了一遍"}) == "想了一遍"
        assert p.extract_reasoning({"reasoning": "fallback"}) == "fallback"
        assert p.extract_reasoning({}) == ""
        assert p.extract_reasoning({"reasoning_content": "  "}) == ""


def test_openai_reasoning_extracts_from_reasoning_summary():
    """o1: 走 message.reasoning.summary，不复用 reasoning_content 字段。"""
    p = OpenAIReasoningProvider()
    assert p.extract_reasoning({"reasoning": {"summary": "推理摘要"}}) == "推理摘要"
    assert p.extract_reasoning({"reasoning": "字符串形态的 summary"}) == "字符串形态的 summary"


# ─────────────────── customize_payload reasoning_effort ───────────────────


def test_glm_depth_map_three_levels():
    """产品三档 → GLM 声明表 none/high/xhigh；medium 不进产品。
    quick→none（2026-11-02 实测 glm-5.3）：速答档取最浅思考——none 档
    思考 ~300 字 vs 默认 ~2100 字（模型架构保证最低思考，压不到零）。"""
    p = GLMProvider()
    assert p.customize_payload({}, reasoning_config={"depth": "quick"})["reasoning_effort"] == "none"
    assert p.customize_payload({}, reasoning_config={"depth": "standard"})["reasoning_effort"] == "high"
    assert p.customize_payload({}, reasoning_config={"depth": "deep"})["reasoning_effort"] == "xhigh"


def test_unknown_depth_or_missing_config_sends_no_field():
    p = GLMProvider()
    assert "reasoning_effort" not in p.customize_payload({}, reasoning_config={"depth": "medium"})
    assert "reasoning_effort" not in p.customize_payload({}, reasoning_config=None)
    assert "reasoning_effort" not in p.customize_payload({}, reasoning_config={})


def test_depth_map_override_for_gateway_value_domain():
    """网关值域与家族不同（newapi 只认 low/high/max）：配置声明单档覆盖，其余档照表。"""
    cfg = {"depth": "deep", "depth_map": {"deep": "max"}}
    assert GLMProvider().customize_payload({}, reasoning_config=cfg)["reasoning_effort"] == "max"
    cfg2 = {"depth": "standard", "depth_map": {"deep": "max"}}
    assert GLMProvider().customize_payload({}, reasoning_config=cfg2)["reasoning_effort"] == "high"


def test_generic_drops_depth():
    out = GenericOpenAIProvider().customize_payload({}, reasoning_config={"depth": "deep"})
    assert "reasoning_effort" not in out


def test_openai_reasoning_depth_map():
    p = OpenAIReasoningProvider()
    assert p.customize_payload({}, reasoning_config={"depth": "quick"})["reasoning_effort"] == "low"
    assert p.customize_payload({}, reasoning_config={"depth": "standard"})["reasoning_effort"] == "medium"
    assert p.customize_payload({}, reasoning_config={"depth": "deep"})["reasoning_effort"] == "high"


def test_payload_not_mutated():
    """customize_payload 返回副本，不修改入参。"""
    src = {"model": "glm"}
    GLMProvider().customize_payload(src, reasoning_config={"depth": "standard"})
    assert src == {"model": "glm"}


# ─────────────────── DeepSeek：思考开关按档位（2026-11-29）───────────────────


def _mixed_turn() -> list[dict]:
    """速答轮接思考轮的标准形状：事件 → 速答轮的工具调用（没有思考内容）→ 工具结果。"""
    return [
        {"role": "user", "content": "北京天气怎么样"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "get_weather", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "call_1", "content": "晴"},
    ]


def test_deepseek_quick_disables_thinking():
    """quick 档=首轮速答：思考整体关闭，不带 effort。"""
    out = DeepSeekProvider().customize_payload({}, reasoning_config={"depth": "quick"})
    assert out["thinking"] == {"type": "disabled"}
    assert "reasoning_effort" not in out


def test_deepseek_quick_drops_stale_reasoning_effort():
    """上游若已带了 effort，思考关闭时一并去掉（关着思考谈 effort 没有意义）。"""
    out = DeepSeekProvider().customize_payload(
        {"reasoning_effort": "low"}, reasoning_config={"depth": "quick"},
    )
    assert out["thinking"] == {"type": "disabled"}
    assert "reasoning_effort" not in out


def test_deepseek_standard_and_deep_enable_thinking_with_effort():
    p = DeepSeekProvider()
    out = p.customize_payload({}, reasoning_config={"depth": "standard"})
    assert out["thinking"] == {"type": "enabled"}
    assert out["reasoning_effort"] == "high"
    out = p.customize_payload({}, reasoning_config={"depth": "deep"})
    assert out["thinking"] == {"type": "enabled"}
    assert out["reasoning_effort"] == "max"


def test_deepseek_missing_or_unknown_depth_disables_thinking():
    """没给档位（或档位不认识）时保守关闭——DeepSeek 默认是开思考的，不能漏发开关。"""
    p = DeepSeekProvider()
    for cfg in (None, {}, {"depth": ""}, {"depth": "medium"}):
        out = p.customize_payload({}, reasoning_config=cfg)
        assert out["thinking"] == {"type": "disabled"}, cfg
        assert "reasoning_effort" not in out


def test_deepseek_depth_map_override_applies():
    """配置层单档覆盖照常生效（网关值域不同时用）。"""
    out = DeepSeekProvider().customize_payload(
        {}, reasoning_config={"depth": "standard", "depth_map": {"standard": "low"}},
    )
    assert out["thinking"] == {"type": "enabled"}
    assert out["reasoning_effort"] == "low"


def test_deepseek_thinking_fills_empty_reasoning_key_on_quick_turn():
    """官方端点硬约束：思考模式下，本轮工具链里速答轮的消息必须带 reasoning_content
    字段（空串即可），否则 400「must be passed back」。"""
    out = DeepSeekProvider().customize_payload(
        {"messages": _mixed_turn()}, reasoning_config={"depth": "standard"},
    )
    assistant = out["messages"][1]
    assert assistant["reasoning_content"] == ""
    assert assistant["tool_calls"][0]["id"] == "call_1"   # 其余字段原样


def test_deepseek_thinking_without_messages_key_adds_nothing():
    """请求体没有消息列表时不凭空塞空列表——空 messages 发到端点就是 400。"""
    out = DeepSeekProvider().customize_payload({}, reasoning_config={"depth": "standard"})
    assert "messages" not in out
    assert out["thinking"] == {"type": "enabled"}


def test_deepseek_thinking_keeps_real_reasoning():
    """思考轮自己的推理原样回传，不被空串覆盖，也不截短。"""
    msgs = _mixed_turn() + [
        {"role": "assistant", "content": "", "reasoning_content": "先查北京", "tool_calls": [
            {"id": "call_2", "type": "function", "function": {"name": "get_wind", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "call_2", "content": "微风"},
    ]
    out = DeepSeekProvider().customize_payload({"messages": msgs}, reasoning_config={"depth": "standard"})
    assert out["messages"][1]["reasoning_content"] == ""
    assert out["messages"][3]["reasoning_content"] == "先查北京"
    # user / tool 消息不被加字段
    assert "reasoning_content" not in out["messages"][0]
    assert "reasoning_content" not in out["messages"][2]


def test_deepseek_customize_payload_does_not_mutate_input_messages():
    """补字段落在副本上：agent 内存里的消息列表与其中每条 dict 都不能被改。"""
    msgs = _mixed_turn()
    src = {"messages": msgs}
    out = DeepSeekProvider().customize_payload(src, reasoning_config={"depth": "standard"})
    assert "reasoning_content" not in src["messages"][1]
    assert "reasoning_content" not in msgs[1]
    assert out["messages"] is not msgs
    assert out["messages"][1] is not msgs[1]


def test_deepseek_quick_and_standard_emit_identical_message_bytes():
    """思考开着、关着，发出去的消息逐字相同（2026-12-26 更正）。

    同一个唤醒里档位会来回切（视觉跟随开=quick、关=回基本档）。旧实现 quick
    不补 reasoning_content、standard 给所有 assistant 行补——两种形态交替，
    历史行从第二条消息起就变了，前缀缓存断掉。开关只在顶层 thinking 字段里。"""
    import json

    msgs = _mixed_turn()
    quick = DeepSeekProvider().customize_payload(
        {"messages": msgs}, reasoning_config={"depth": "quick"},
    )
    standard = DeepSeekProvider().customize_payload(
        {"messages": msgs}, reasoning_config={"depth": "standard"},
    )
    assert quick["thinking"] == {"type": "disabled"}
    assert standard["thinking"] == {"type": "enabled"}
    wire = lambda out: json.dumps(out["messages"], ensure_ascii=False, sort_keys=True)  # noqa: E731
    assert wire(quick) == wire(standard)
    assert quick["messages"] is not msgs                 # 补字段落在副本上
    assert "reasoning_content" not in msgs[1]            # 入参不被改


def test_deepseek_reuses_bounded_rounds():
    """DeepSeek 与 GLM 同上限：回传最近 5 轮推理，更早的由 agent 摘掉。"""
    assert DeepSeekProvider().reuse_max_rounds == 5
