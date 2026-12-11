"""007 切片B/T007：流式链路——strip 参数 + format 嗅探。

契约 §1：schema 里 format 排在 text 之前（T020），agent 在 text 值开始
流动前就能从 raw_args 前缀嗅出格式并锁死（T022）；markdown 增量按原样
吐（T021 strip=False），空行/缩进保留给前端增量渲染（T026）。
契约：specs/007-rich-message-rendering/contracts/send-message-format.md
"""
from __future__ import annotations

import json

import pytest

from infrastructure.ai.tool_stream import TextFieldSentenceStream, safe_text_prefix


def test_safe_text_prefix_decodes_escapes():
    """转义安全前缀：\\n 解码、半截转义回退（既有语义不回归）。"""
    assert safe_text_prefix('{"format": "markdown", "text": "a。\\n\\nb"}') == "a。\n\nb"
    assert safe_text_prefix('{"text": "x\\u4f60"}') == "x你"
    assert safe_text_prefix('{"text": "y\\u04"}') == "y"   # \\u 不完整：回退


def test_pop_sentences_strip_default_trims():
    """旧行为（TTS 口语形态）：句界空白剥掉。"""
    s = TextFieldSentenceStream()
    s.feed('{"channel": "customer:zhp_voice", "text": "你好。\\n\\n第二句。"}')
    assert s.pop_sentences() == ["你好。", "第二句。"]


def test_pop_sentences_strip_false_keeps_whitespace():
    """T021：strip=False 保留空行/缩进原样——markdown 增量渲染靠它；
    emitted_chars 记账按原始前缀长度推进（与 prespeak 切片严格对齐）。"""
    s = TextFieldSentenceStream()
    s.feed('{"channel": "customer:zhp_voice", "text": "第一段。\\n\\n  - 项目一\\n"}')
    got = s.pop_sentences(strip=False)
    assert "".join(got) == "第一段。\n\n  - 项目一\n", got
    assert "\n" in got, "裸空行句子必须原样保留（strip=False 的意义所在）"
    assert s.emitted_chars == len("第一段。\n\n  - 项目一\n")


def _make_agent():
    """轻量 Agent：object.__new__ 绕开重量初始化，只装流式路径用到的属性。"""
    from infrastructure.ai.agent import AIAgent

    ag = object.__new__(AIAgent)
    ag._voice_sentence_stream = None
    ag._voice_reply_fmt = ""
    ag._voice_prespeak_chars = 0
    return ag


class _FakeHub:
    def __init__(self):
        self.events = []
        self._session = None

    def push_json_event(self, iid, ev):
        self.events.append(dict(ev))


def _patch_voice_env(monkeypatch, hub):
    import infrastructure.config as ic
    import infrastructure.perception.voice_output as vo
    import infrastructure.perception.web_voice as wv
    from domain.lifecycle import runtime_context as rc

    monkeypatch.setattr(rc, "get_current_event_platform", lambda: "voice")
    monkeypatch.setattr(ic, "get_app_instance_id", lambda: "i-a")
    monkeypatch.setattr(wv, "get_web_voice_hub", lambda: hub)
    monkeypatch.setattr(vo, "mark_agent_reply_start", lambda *a, **k: None)


def _feed(ag, *fragments):
    for f in fragments:
        ag._maybe_voice_early_speak(0, "send_message", f)


def test_agent_sniffs_format_before_text(monkeypatch):
    """T022：format 先于 text 流出 → text 开始流动时格式已锁死，
    reply_delta 带 format=markdown 且增量原样（空行保留）。"""
    hub = _FakeHub()
    ag = _make_agent()
    _patch_voice_env(monkeypatch, hub)

    _feed(ag, '{"channel": "customer:zhp_voice", "format": "markdown",',
          ' "text": "## 标题\\n\\n第一段。')
    assert hub.events, hub.events
    assert all(e.get("type") == "reply_delta" for e in hub.events)
    assert hub.events[0].get("format") == "markdown"
    assert hub.events[0]["text"].startswith("## 标题\n")
    assert "".join(e["text"] for e in hub.events) == "## 标题\n\n第一段。"


def test_agent_no_format_key_when_absent(monkeypatch):
    """缺省 text 通道：事件不带 format 键（前端走旧纯文本流式路径）。"""
    hub = _FakeHub()
    ag = _make_agent()
    _patch_voice_env(monkeypatch, hub)
    _feed(ag, '{"channel": "customer:zhp_voice", "text": "你好。"}')
    assert hub.events and all("format" not in e for e in hub.events)


def test_agent_no_format_misfire_from_body(monkeypatch):
    """正文里出现 format 字样不得误触：嗅探只看 "text": 之前的前缀。"""
    hub = _FakeHub()
    ag = _make_agent()
    _patch_voice_env(monkeypatch, hub)
    _feed(ag, '{"channel": "customer:zhp_voice", "text": "用户问 format 参数怎么用。"}')
    assert hub.events and all("format" not in e for e in hub.events)


def test_agent_streaming_across_fragments(monkeypatch):
    """增量跨片段：同一 JSON 分三段喂，句子按边界陆续吐出，格式首段锁死。"""
    hub = _FakeHub()
    ag = _make_agent()
    _patch_voice_env(monkeypatch, hub)
    _feed(ag, '{"channel": "customer:zhp_voice", "format": "markdown",')
    assert hub.events == []          # text 还没开始 → 无事件
    _feed(ag, ' "text": "第一段。\\n\\n第二')
    assert [e["text"] for e in hub.events] == ["第一段。", "\n", "\n"]
    _feed(ag, '段。"}')
    assert hub.events[-1]["text"] == "第二段。"
    assert "".join(e["text"] for e in hub.events) == "第一段。\n\n第二段。"
    assert all(e.get("format") == "markdown" for e in hub.events)


def test_agent_non_voice_target_disarms(monkeypatch):
    """既有语义不回归：非语音目标（channel=feishu:*）→ 缴械不再推 delta。"""
    hub = _FakeHub()
    ag = _make_agent()
    _patch_voice_env(monkeypatch, hub)
    _feed(ag, '{"format": "markdown", "text": "群里的。", "channel": "feishu:group:oc_1"}')
    assert hub.events == [], f"非语音目标不得推显示流：{hub.events}"
