"""LLM 协议层单测（2026-11-07 协议抽象）：wire 翻译与响应归一化的形状契约。

覆盖两协议族：openai（现有行为快照——重构零变化守卫）、anthropic（新实现
的 messages/工具调用/thinking/SSE 映射）。agent loop 消费的统一形状是回归
红线：choices/message/tool_calls/usage 与流式四事件。
"""
from __future__ import annotations

import json

from infrastructure.ai.protocols import (
    AnthropicChatProtocol,
    OpenAIChatProtocol,
    get_protocol,
)
from infrastructure.ai.providers import ThinkTagStreamSplitter, split_think_content


# ── <think> 标签内嵌思考（content 形态，2026-11-07 zhp 点名）──────────────

def test_split_think_content_full_and_unclosed():
    r, c = split_think_content("<think>想一下</think>答案正文")
    assert r == "想一下" and c == "答案正文"
    # 未闭合（生成中断）：整段计 reasoning，宁漏正文不漏思考进正文
    r, c = split_think_content("<think>想一半")
    assert r == "想一半" and c == ""
    # 无标签幂等
    assert split_think_content("纯正文") == ("", "纯正文")


def test_think_stream_splitter_cross_chunk():
    s = ThinkTagStreamSplitter()
    feed = lambda ch: s.feed(ch)
    # 标签跨 chunk：<thi|nk> 在切点上
    assert feed("好好<thi") == ("", "好好")          # "<thi" 是潜在前缀，持有
    assert feed("nk>想") == ("想", "")               # 标签闭合 → 进入 think 模式
    assert feed("考考</th") == ("考考", "")          # 闭合标签跨 chunk 持有
    assert feed("ink>") == ("", "")                  # 标签吞掉 → 回 content
    assert feed("正文") == ("", "正文")
    assert s.finalize() == ("", "")


def test_think_stream_splitter_plain_passthrough():
    s = ThinkTagStreamSplitter()
    a = s.feed("第一段")
    b = s.feed("第二段")
    c = s.finalize()
    assert ("".join(x[1] for x in (a, b, c)) == "第一段第二段")
    assert "".join(x[0] for x in (a, b, c)) == ""


# ── 选择器 ────────────────────────────────────────────────────────────────

def test_get_protocol_modes():
    assert get_protocol("chat_completions").name == "openai"
    assert get_protocol("").name == "openai"
    assert get_protocol("whatever").name == "openai"          # 未知值回落
    assert get_protocol("anthropic").name == "anthropic"
    assert get_protocol("anthropic_messages").name == "anthropic"


# ── OpenAI：现有行为快照（重构零变化）────────────────────────────────────

def test_openai_url_headers_payload():
    p = OpenAIChatProtocol()
    assert p.chat_url("https://api.openai.com/v1") == "https://api.openai.com/v1/chat/completions"
    assert p.chat_url("https://gw.example/v1/chat/completions").endswith("/chat/completions")
    h = p.headers("sk-x")
    assert h["Authorization"] == "Bearer sk-x"
    wire = p.build_payload(model="glm-5.2", messages=[{"role": "user", "content": "hi"}],
                           tools=[], extra={"reasoning_effort": "high"})
    assert wire["model"] == "glm-5.2"
    assert wire["reasoning_effort"] == "high"


def test_openai_stream_events_shape():
    p = OpenAIChatProtocol()
    sse = "\n".join([
        'data: {"choices":[{"delta":{"content":"你"}}]}',
        '',
        'data: {"choices":[{"delta":{"reasoning_content":"想"}}]}',
        '',
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1","function":{"name":"t","arguments":"{\\"a\\""}}]}}]}',
        '',
        'data: {"choices":[],"usage":{"prompt_tokens":10,"completion_tokens":5}}',
        'data: [DONE]',
        '',
    ])
    evs = list(p.iter_stream_events(sse.splitlines()))
    kinds = [e["type"] for e in evs]
    assert kinds == ["text_delta", "reasoning_delta", "tool_delta", "usage"]
    assert evs[2]["args_frag"] == '{"a"'
    assert evs[3]["usage"]["prompt_tokens"] == 10


# ── Anthropic：wire 翻译 ─────────────────────────────────────────────────

def test_anthropic_url_headers():
    p = AnthropicChatProtocol()
    assert p.chat_url("") == "https://api.anthropic.com/v1/messages"
    assert p.chat_url("https://api.anthropic.com/v1") == "https://api.anthropic.com/v1/messages"
    h = p.headers("sk-ant")
    assert h["x-api-key"] == "sk-ant" and h["anthropic-version"]


def test_anthropic_build_payload_wire():
    p = AnthropicChatProtocol()
    msgs = [
        {"role": "system", "content": "你是助手。"},
        {"role": "user", "content": "查下天气"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "t1", "type": "function",
             "function": {"name": "get_weather", "arguments": '{"city": "北京"}'}},
        ]},
        {"role": "tool", "tool_call_id": "t1", "content": "晴 25 度"},
        {"role": "user", "content": "谢谢"},
    ]
    tools = [{"type": "function", "function": {
        "name": "get_weather", "description": "查天气",
        "parameters": {"type": "object", "properties": {"city": {"type": "string"}}}}}]
    wire = p.build_payload(model="claude-sonnet-4", messages=msgs, tools=tools,
                           extra={"thinking": {"type": "enabled", "budget_tokens": 4096}})
    assert wire["model"] == "claude-sonnet-4"
    assert wire["max_tokens"] >= 4096
    assert wire["system"] == "你是助手。"
    assert wire["thinking"] == {"type": "enabled", "budget_tokens": 4096}
    # 工具 schema 翻译
    assert wire["tools"][0]["name"] == "get_weather"
    assert wire["tools"][0]["input_schema"]["properties"] == {"city": {"type": "string"}}
    # 消息序列：user / assistant(tool_use) / user(tool_result+后续文本) 
    seq = wire["messages"]
    assert [m["role"] for m in seq] == ["user", "assistant", "user", "user"]
    assert seq[1]["content"][0] == {"type": "tool_use", "id": "t1",
                                    "name": "get_weather", "input": {"city": "北京"}}
    assert seq[2]["content"][0] == {"type": "tool_result", "tool_use_id": "t1",
                                    "content": "晴 25 度"}
    assert seq[3]["content"] == "谢谢"   # 纯文本原样（prefix cache 不破）


def test_anthropic_parse_response_normalizes_to_openai():
    p = AnthropicChatProtocol()
    raw = {
        "content": [
            {"type": "thinking", "thinking": "先想一下"},
            {"type": "text", "text": "今天晴。"},
            {"type": "tool_use", "id": "t9", "name": "sense_image",
             "input": {"path": "/tmp/x.png"}},
        ],
        "stop_reason": "tool_use",
        "usage": {"input_tokens": 100, "output_tokens": 50},
    }
    data = p.parse_response(raw)
    msg = data["choices"][0]["message"]
    assert msg["content"] == "今天晴。"
    assert msg["reasoning_content"] == "先想一下"
    assert msg["tool_calls"][0]["id"] == "t9"
    assert json.loads(msg["tool_calls"][0]["function"]["arguments"]) == {"path": "/tmp/x.png"}
    assert data["choices"][0]["finish_reason"] == "tool_calls"
    assert data["usage"] == {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150}


def test_anthropic_stream_events():
    p = AnthropicChatProtocol()
    sse = "\n".join([
        'data: {"type":"message_start","message":{"usage":{"input_tokens":80}}}',
        'data: {"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"t1","name":"expr"}}',
        'data: {"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":"{\\"text\\":"}}',
        'data: {"type":"content_block_delta","index":1,"delta":{"type":"thinking_delta","thinking":"嗯"}}',
        'data: {"type":"content_block_delta","index":2,"delta":{"type":"text_delta","text":"在呢"}}',
        'data: {"type":"message_delta","usage":{"output_tokens":30}}',
        '',
    ])
    evs = list(p.iter_stream_events(sse.splitlines()))
    kinds = [e["type"] for e in evs]
    assert kinds == ["usage", "tool_delta", "tool_delta", "reasoning_delta", "text_delta", "usage"]
    tool = [e for e in evs if e["type"] == "tool_delta"]
    assert tool[0]["id"] == "t1" and tool[0]["name"] == "expr"
    assert tool[1]["args_frag"] == '{"text":'
    assert evs[-1]["usage"]["completion_tokens"] == 30


# --- sanitize_messages_for_wire（2026-12-05 空 tool_calls 400 案）----------


def test_sanitize_strips_null_and_empty_tool_calls():
    from infrastructure.ai.protocols import sanitize_messages_for_wire

    msgs = [
        {"role": "system", "content": "s"},
        {"role": "assistant", "content": "", "tool_calls": None},
        {"role": "assistant", "content": "", "tool_calls": []},
        {"role": "user", "content": "u"},
    ]
    out = sanitize_messages_for_wire(msgs)
    assert "tool_calls" not in out[1]
    assert "tool_calls" not in out[2]
    assert out[0] == {"role": "system", "content": "s"}
    assert out[3] == {"role": "user", "content": "u"}


def test_sanitize_keeps_real_tool_calls():
    from infrastructure.ai.protocols import sanitize_messages_for_wire

    tc = [{"id": "c1", "type": "function",
           "function": {"name": "sense_time", "arguments": "{}"}}]
    msgs = [{"role": "assistant", "content": "", "tool_calls": tc}]
    out = sanitize_messages_for_wire(msgs)
    assert out[0]["tool_calls"] == tc


def test_sanitize_is_non_mutating():
    from infrastructure.ai.protocols import sanitize_messages_for_wire

    msgs = [{"role": "assistant", "content": "", "tool_calls": None}]
    sanitize_messages_for_wire(msgs)
    assert msgs[0]["tool_calls"] is None


def test_build_payload_washes_legacy_empty_tool_calls():
    # 咽喉点接线：build_payload 出站的 assistant 行永不带空 tool_calls 键
    # （DeepSeek 严格校验会因此 400）。
    p = OpenAIChatProtocol()
    msgs = [
        {"role": "system", "content": "s"},
        {"role": "assistant", "content": "", "tool_calls": None},
        {"role": "user", "content": "hi"},
    ]
    wire = p.build_payload(model="m", messages=msgs, tools=[], extra={})
    assert "tool_calls" not in wire["messages"][1]
