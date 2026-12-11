"""B5b 逐句提交行为锁（tests/test_tts_early_speak.py）。

覆盖：句单元 raw 边界与尾巴收账（tool_stream）、逐句提交/失败重试 dedup、
markdown/开关/关喇叭不提交、提交失败停手保偏移、800 字封顶、回复域账本
复位 tripwire。

观测缝（勿读共享 _tts_queue——更早的测试文件起过真合成线程会消费队列）：
speak 全部 patch 成捕获列表；agent 用 ``object.__new__(AIAgent)`` 裸构造，
``_notify_voice_reply_delta`` 实例级打桩。
"""
import inspect

import pytest

import infrastructure.ai.agent as agent_mod
from infrastructure.ai.agent import AIAgent
from infrastructure.ai.tool_stream import TextFieldSentenceStream


def _bare_agent(**attrs):
    ag = object.__new__(AIAgent)
    ag._voice_sentence_stream = None
    ag._voice_reply_fmt = ""
    ag._voice_emitted_text = ""
    ag._voice_msg_spoke_any = False
    ag._voice_prespeak_chars = 0
    ag._voice_spoken_text = ""
    ag._voice_early_dead = False
    ag._notify_voice_reply_delta = lambda text, fmt="": None
    for k, v in attrs.items():
        setattr(ag, k, v)
    return ag


@pytest.fixture()
def voice_env(monkeypatch):
    """语音场景全套桩：platform=voice、TTS 出口捕获、hub 无会话。"""
    import domain.lifecycle.runtime_context as rc
    import infrastructure.config as cfg
    import infrastructure.perception.voice_output as vo
    import infrastructure.perception.web_voice as wv

    said: list[tuple[str, str, str]] = []
    state = {"enabled": True, "ok": True}

    monkeypatch.setattr(rc, "get_current_event_platform", lambda: "voice")
    monkeypatch.setattr(cfg, "get_app_instance_id", lambda: "iid-test")
    monkeypatch.setattr(vo, "is_tts_enabled", lambda iid: state["enabled"])
    monkeypatch.setattr(vo, "get_tts_voice", lambda iid: "doubao:vtest")
    monkeypatch.setattr(wv, "web_tts_voice", lambda iid: "doubao:vtest")
    monkeypatch.setattr(wv, "web_tts_rate", lambda: "+0%")

    def _speak(text, *, voice="", rate="", **kw):
        if not state["ok"]:
            return False
        said.append((text, voice, rate))
        return True

    monkeypatch.setattr(vo, "speak", _speak)

    class _Hub:
        _session = None

    monkeypatch.setattr(wv, "get_web_voice_hub", lambda: _Hub())
    monkeypatch.delenv("DL_TTS_EARLY_SPEAK", raising=False)
    return said


def _feed(ag, args_json: str) -> None:
    ag._maybe_voice_early_speak(0, "send_message", args_json)


def test_sentence_units_raw_boundary_and_flush_tail():
    """句单元带 raw 句界（含被 strip 的空白）；flush_tail 收最后的未成句尾巴。"""
    s = TextFieldSentenceStream()
    s.feed('{"channel": "customer:zhp_voice", "text": "你好。\\n\\n第二句。尾巴未完"}')
    units = s.pop_sentence_units(strip=True)
    assert units == [("你好。", 3), ("第二句。", 9)]
    # pop_sentences 薄包装行为不变
    s2 = TextFieldSentenceStream()
    s2.feed('{"channel": "customer:zhp_voice", "text": "你好。\\n\\n第二句。尾巴未完"}')
    assert s2.pop_sentences(strip=True) == [u[0] for u in units]
    # 尾巴：无句末标点，pop 永不出，flush 一次收走（raw 累计到全文长）
    assert s.pop_sentence_units() == []
    tail, end = s.flush_tail()
    assert tail == "尾巴未完"
    assert end == 13   # 3 + 2(\n\n) + 4 + 4 = 原始前缀全长
    assert s.flush_tail() == ("", 13)   # 二次 flush 空收账不重复计


def test_first_submit_per_sentence_and_ledger(voice_env):
    """无历史账本：每句提交一次，账本按句累计，偏移落 raw 句界。"""
    ag = _bare_agent()
    _feed(ag, '{"channel": "customer:zhp_voice", "text": "你好。第二句。尾巴未完"}')
    assert voice_env == [("你好。", "doubao:vtest", "+0%"), ("第二句。", "doubao:vtest", "+0%")]
    assert ag._voice_spoken_text == "你好。第二句。"
    assert ag._voice_prespeak_chars == 7
    assert ag._voice_msg_spoke_any is True


def test_retry_dedup_skips_covered_prefix(voice_env):
    """失败重试场景：账本已覆盖的前缀全部跳过，零重复提交，偏移照记。"""
    ag = _bare_agent()
    _feed(ag, '{"channel": "customer:zhp_voice", "text": "你好。第二句。尾巴未完"}')
    first_calls = len(voice_env)
    # 模拟 _chat 失败重试：流被重置，重发同一段 text
    ag._voice_sentence_stream = None
    ag._voice_emitted_text = ""
    ag._voice_prespeak_chars = 0
    _feed(ag, '{"channel": "customer:zhp_voice", "text": "你好。第二句。尾巴未完"}')
    assert len(voice_env) == first_calls   # 已念内容不重念
    assert ag._voice_prespeak_chars == 7   # 偏移仍推进到已念句界（dispatch 只补尾巴）


def test_dispatch_writeback_covered_retry_silent(voice_env):
    """dispatch sent=true 回写全文后，重试连尾巴也 dedup 掉（11-10 双重播报第二半）。"""
    ag = _bare_agent()
    _feed(ag, '{"channel": "customer:zhp_voice", "text": "你好。第二句。尾巴未完。"}')
    n = len(voice_env)
    # 模拟 dispatch 补播尾巴成功后的 sent 回写（对账块行为：账本=完整 emitted）
    ag._voice_spoken_text = "你好。第二句。尾巴未完。"
    ag._voice_sentence_stream = None
    ag._voice_emitted_text = ""
    ag._voice_prespeak_chars = 0
    _feed(ag, '{"channel": "customer:zhp_voice", "text": "你好。第二句。尾巴未完。"}')
    assert len(voice_env) == n
    assert ag._voice_prespeak_chars == 12   # 3+4+5 全文句界


def test_markdown_no_submit(voice_env):
    """markdown 回复不逐句合成（排版增量，交给 dispatch 全量路的 md 语义）。"""
    ag = _bare_agent()
    _feed(ag, '{"channel": "customer:zhp_voice", "format": "markdown", '
          '"text": "## 标题\\n\\n正文第一段。"}')
    assert voice_env == []
    assert ag._voice_spoken_text == ""
    assert ag._voice_prespeak_chars == 0


def test_switch_off_no_submit(voice_env, monkeypatch):
    """DL_TTS_EARLY_SPEAK=0：回退 11-10 收口行为，流式零提交。"""
    monkeypatch.setenv("DL_TTS_EARLY_SPEAK", "0")
    ag = _bare_agent()
    _feed(ag, '{"channel": "customer:zhp_voice", "text": "你好。第二句。"}')
    assert voice_env == []
    assert ag._voice_prespeak_chars == 0
    assert ag._voice_spoken_text == ""


def test_speaker_off_no_submit(voice_env, monkeypatch):
    """关喇叭：与 dispatch 的 speaker_off=只发文字同语义，零提交。"""
    import infrastructure.perception.voice_output as vo

    monkeypatch.setattr(vo, "is_tts_enabled", lambda iid: False)
    ag = _bare_agent()
    _feed(ag, '{"channel": "customer:zhp_voice", "text": "你好。第二句。"}')
    assert voice_env == []
    assert ag._voice_prespeak_chars == 0


def test_submit_fail_stops_and_keeps_offset(voice_env, monkeypatch):
    """提交失败：偏移停在最后已念句界，后续句子不再提交（留 dispatch 补播）。"""
    import infrastructure.perception.voice_output as vo

    calls = {"n": 0}

    def _flaky(text, **kw):
        calls["n"] += 1
        return False   # 首句即失败

    monkeypatch.setattr(vo, "speak", _flaky)   # 必败桩（覆盖 fixture 的捕获桩）
    ag = _bare_agent()
    _feed(ag, '{"channel": "customer:zhp_voice", "text": "一句。两句。三句。"}')
    assert calls["n"] == 1   # 失败即停手，不逐句硬试
    assert ag._voice_prespeak_chars == 0   # 没念成 → 偏移不虚记
    assert ag._voice_spoken_text == ""
    assert ag._voice_early_dead is True


def test_cap_stops_submits(voice_env, monkeypatch):
    """800 字封顶（monkeypatch 到 10 验证闸本身）：超限句不提交，留给 dispatch。"""
    monkeypatch.setattr(agent_mod, "_EARLY_SPEAK_CHAR_CAP", 10)
    ag = _bare_agent()
    _feed(ag, '{"channel": "customer:zhp_voice", "text": "一句话。两句话。三句话。"}')
    # "一句话。"(4)+“两句话。”(4)=8 ≤10 提交两句；第三句累计 12 >10 不提交
    assert [t for t, _, _ in voice_env] == ["一句话。", "两句话。"]
    assert ag._voice_prespeak_chars == 8


def test_customer_voice_target_does_not_disarm(voice_env):
    """customer:*_voice 是语音通道（判据=is_voice_channel 单一来源）：目标键
    流到 chat_id 也不缴械，整句照常逐句提交（2026-12-08 双重播报实锤：
    旧内联 startswith("voice") 漏 customer 族，小满对主人语音被误判缴械）。"""
    ag = _bare_agent()
    _feed(ag, '{"text": "醒着呢，浩普。有事儿你说。", "chat_id": "customer:zhp_voice"}')
    assert [t for t, _, _ in voice_env] == ["醒着呢，浩普。", "有事儿你说。"]
    assert ag._voice_early_renounced is False
    assert ag._voice_prespeak_chars == 13   # 两句 raw 句界（text 值内偏移）


def test_non_voice_disarm_keeps_stream_and_ledger(voice_env):
    """真非语音目标（feishu）缴械：一个字不念；流与偏移账保留，后续分片只
    喂流不清账。

    2026-12-08 实锤第二半：旧实现缴械毁流 → 新分片重建流把偏移清零 →
    dispatch 拿偏移 0 把已念全文重播一遍。缴械后 dispatch 仍按偏移对账
    （text[偏移:] 只补未念尾巴）。

    2026-12-11 zhp「发送失败的应该是不播的」：text 先流出时不再抢跑——发给
    谁未知前一句不提交（tool_stream 目的地门）。此前本用例把「首句已提交」
    写成预期；线上日志实锤缴械前已念 46/117/163/449 字，发给飞书且发送
    失败的话被当成语音回复念了出来。"""
    ag = _bare_agent()
    _feed(ag, '{"text": "先记下了。')          # value 未闭合、通道未知：不提交
    assert voice_env == []
    _feed(ag, '", "chat_id": "feishu:ou123"}')
    assert ag._voice_early_renounced is True
    assert ag._voice_prespeak_chars == 0                     # 账本：一个字没念
    assert ag._voice_sentence_stream is not None             # 流没被毁
    _feed(ag, ', "channel": "feishu:ou123"}')
    assert ag._voice_prespeak_chars == 0                     # 后续分片不清账
    assert voice_env == []                                   # 全程零提交


def test_non_voice_after_long_text_spoken_zero_chars(voice_env):
    """日志实锤（12-11 09:28 缴械时已念 449 字）：text 先流、通道后到的飞书
    消息，正文再长也一个字不提交——不是发给语音的不念。"""
    ag = _bare_agent()
    _feed(ag, '{"text": "' + "第一句很长。" * 60)
    _feed(ag, '", "channel": "feishu:dm:ou_1"}')
    assert ag._voice_early_renounced is True
    assert voice_env == []
    assert ag._voice_prespeak_chars == 0


def test_channel_first_voice_target_keeps_first_sentence_latency(voice_env):
    """schema 字段序 channel 先于 text（2026-12-11）：通道值一闭合目的地就
    确定，首句照常边流边提交——目的地门不拖慢逐句提前播报。"""
    ag = _bare_agent()
    _feed(ag, '{"channel": "customer')
    _feed(ag, ':zhp_voice", "text": "在呢。')
    assert ag._voice_early_renounced is False
    assert [t for t, _, _ in voice_env] == ["在呢。"]
    _feed(ag, '什么事。"}')
    assert [t for t, _, _ in voice_env] == ["在呢。", "什么事。"]


def test_partial_channel_value_never_disarms(voice_env):
    """通道值流到一半不算目标：'customer' 是 'customer:zhp_voice' 的前半，
    旧判据拿到半截值就缴械（2026-12-10/11 日志实锤 9 次，'customer'/'fe'）。
    值闭合前流不暴露它（tool_stream.raw_args）。"""
    ag = _bare_agent()
    for frag in ('{"channel": "cust', "omer", ":zhp", "_voice",
                 '", "text": "好的。'):
        _feed(ag, frag)
        assert ag._voice_early_renounced is False, frag
    assert [t for t, _, _ in voice_env] == ["好的。"]


def test_missing_channel_never_prespeaks(voice_env):
    """没写通道/通道留空：send_message 必然发送失败（附候选清单）——发不
    出去的消息不提前念（2026-12-11 zhp「发送失败的应该是不播的」），
    出不出声交给 dispatch 按发送结果定。"""
    ag = _bare_agent()
    _feed(ag, '{"text": "你好。第二句。"}')
    assert voice_env == [] and ag._voice_prespeak_chars == 0
    ag2 = _bare_agent()
    _feed(ag2, '{"channel": "", "text": "你好。"}')
    assert voice_env == [] and ag2._voice_prespeak_chars == 0


def test_reply_ledger_reset_tripwire():
    """回复域账本复位 tripwire：run_conversation 每 wake 清账（防跨回复误去重）。"""
    src = inspect.getsource(agent_mod.AIAgent.run_conversation)
    assert 'self._voice_spoken_text = ""' in src
    assert "self._voice_msg_spoke_any = False" in src
    # 流创建处的逐句账复位（每条消息清 emitted/偏移/停手标记）
    src2 = inspect.getsource(agent_mod.AIAgent._maybe_voice_early_speak)
    for line in (
        "self._voice_emitted_text = \"\"",
        "self._voice_prespeak_chars = 0",
        "self._voice_early_dead = False",
    ):
        assert line in src2
