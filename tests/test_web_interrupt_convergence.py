"""打断收敛契约（2026-12-05 zhp「开口/3字即断」定调，四案一体）。

当日 seq=180 三次 clear 实锤的四族病灶与本案四刀：
  1. 打断资格两档：onset（新缺省）=非回声开口达字数即断、断得坚决不预约
     自动续播；command=11-01 指令式（streak 平衡+假打断恢复），配置可回退。
  2. 叫停词表配置化：web_voice.interrupt_words 非空=完全接管；空=内置表。
     喊停快路（停/闭嘴/别说了…）独立恒开，零门槛。
  3. 扣住段随打断清算：stop_web_tts 清 hold 队列 + 补播口复查打断清空水位
     （此前补播直推绕过收货裁决=「打断完了旧回复又响起来」的漏网口）。
  4. 计时锚点跨进程回流：worker 侧 speak/synth 锚点经 HTTP 转 master——
     此前静默丢弃，turn timing 生成/合成恒 0.00（说完→起播 31.19s 而分解
     合计 0.56s，观测面说谎实证）。
"""
from __future__ import annotations

import time
from unittest.mock import patch

import pytest

from infrastructure.perception import web_voice
from infrastructure.perception.config import PerceptionConfig
from infrastructure.perception.web_voice import WebVoiceHub, WebVoiceSession


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "infrastructure.config.get_project_root", lambda: tmp_path, raising=False
    )
    web_voice._project_root_for_test = tmp_path  # noqa: SLF001
    return PerceptionConfig(
        enabled=True,
        asr_provider="glm",
        stream_asr_provider="volc_sauc",
    )


def _make_session(cfg, pushed):
    with patch.object(WebVoiceSession, "start", return_value=True):
        session = WebVoiceSession("iid-c", config=cfg, push_client=pushed.append)
    return session


def _arming(session):
    """进入「播报中」判定前置：回声窗口填充 + 播放态桩。"""
    session.note_agent_reply("小满正在播报一段很长的内容，涉及今天下午的安排。")
    return (
        patch.object(web_voice, "is_tts_active", return_value=True),
        patch(
            "infrastructure.perception.voice_output.stop_playback", return_value=True
        ),
    )


# ── 1. 播报中两档：开放（缺省，开口即断）/ 保守（False opt-out 逃生舱）────


def test_playback_conservative_instruction_only(cfg):
    """播报保守档（interrupt_playback_open=False 显式 opt-out 逃生舱）：
    开放式资格（字数/覆盖率/声纹）全部让位——只认指令式。指令词「等一下」
    含即断；非指令内容哪怕确证本人也不断（10:52 背景源被声纹标成本人 →
    1-2s 一条白字即停切碎播报的实证；白天回声未修期的临时让位档）。"""
    pushed: list[dict] = []
    s = _make_session(cfg, pushed)
    s.interrupt_playback_open = False
    ctx_a, ctx_b = _arming(s)
    with patch.object(s, "_speaker_is_user_now", return_value=True):
        with ctx_a, ctx_b:
            s._maybe_barge_in("等一下")            # 内置指令词：含即断
            assert s._user_interrupted is True
            s._user_interrupted = False
            s._maybe_barge_in("我有句要紧的话要说")  # 非指令 + 确证本人 → 仍不断
    assert s._user_interrupted is False


def test_playback_open_restores_onset(cfg):
    """open（缺省，此处显式 True 亦同）：非回声 ≥3 字开口即断（声纹 False
    拦截、None 保守放行），且不预约假打断恢复。zhp 12-05 晚拍板：打断
    逻辑保留，回声根修归壳 AEC3 换装——打断不替声学层背锅。"""
    pushed: list[dict] = []
    s = _make_session(cfg, pushed)
    s.interrupt_playback_open = True
    ctx_a, ctx_b = _arming(s)
    with ctx_a, ctx_b:   # 声纹判不了（None）：open 档保守放行
        s._maybe_barge_in("打断这里可以做的")
    assert s._user_interrupted is True
    assert s._recovery_at == 0   # onset 不预约自动续播（复播打架根源）


def test_playback_open_blocked_for_non_user(cfg):
    """open 档：声纹明确旁人（False）→ 不打断（旁人防线归声纹闸）。"""
    pushed: list[dict] = []
    s = _make_session(cfg, pushed)
    s.interrupt_playback_open = True
    ctx_a, ctx_b = _arming(s)
    with patch.object(s, "_speaker_is_user_now", return_value=False):
        with ctx_a, ctx_b:
            s._maybe_barge_in("旁边同事在聊今天的午饭吃什么")
    assert s._user_interrupted is False


def test_onset_below_min_chars_holds_fire(cfg):
    """open 档：确证本人但不足 3 字不判（喊停词走零门槛快路，不受此限）。"""
    pushed: list[dict] = []
    s = _make_session(cfg, pushed)
    s.interrupt_playback_open = True
    ctx_a, ctx_b = _arming(s)
    with patch.object(s, "_speaker_is_user_now", return_value=True):
        with ctx_a, ctx_b:
            s._maybe_barge_in("嗯")
            assert s._user_interrupted is False
            s._maybe_barge_in("对")   # 单字即便低覆盖也不触发
    assert s._user_interrupted is False


def test_onset_echo_still_ignored(cfg):
    """open 档：回声防线恒在——与播报文本高覆盖的 partial 不打断。"""
    pushed: list[dict] = []
    s = _make_session(cfg, pushed)
    s.interrupt_playback_open = True
    ctx_a, ctx_b = _arming(s)
    with ctx_a, ctx_b:
        s._maybe_barge_in("小满正在播报一段很长的内容")   # 播报原文子串=回声
    assert s._user_interrupted is False


def test_onset_custom_min_chars(cfg):
    """open 档：interrupt_min_chars 可配——设 5 → 4 字不打断、5 字打断。"""
    pushed: list[dict] = []
    s = _make_session(cfg, pushed)
    s.interrupt_playback_open = True
    s.interrupt_min_chars = 5
    ctx_a, ctx_b = _arming(s)
    with patch.object(s, "_speaker_is_user_now", return_value=True):
        with ctx_a, ctx_b:
            s._maybe_barge_in("打断一下")
            assert s._user_interrupted is False   # 4 字 < 5
            s._maybe_barge_in("打断一下呀")
            assert s._user_interrupted is True    # 5 字 ≥ 5


# ── 2. command 档 + 喊停快路 ───────────────────────────────────────────────


def test_playback_open_restores_streak(cfg):
    """open=true：command 档 streak 平衡恢复——短 partial 首次不判，
    第二条异形才断。"""
    pushed: list[dict] = []
    s = _make_session(cfg, pushed)
    s.interrupt_mode = "command"
    s.interrupt_playback_open = True
    ctx_a, ctx_b = _arming(s)
    with ctx_a, ctx_b:
        s._maybe_barge_in("等一下")
        assert s._user_interrupted is False   # 首条短证据：等确认
        s._maybe_barge_in("不对不对")
        assert s._user_interrupted is True


def test_stop_command_zero_gate_under_onset(cfg):
    """喊停快路两档恒开：「停」零门槛立即断（不要求字数/声纹/覆盖）。"""
    pushed: list[dict] = []
    s = _make_session(cfg, pushed)
    stopped: list[int] = []
    with patch(
        "infrastructure.perception.voice_output.stop_playback",
        side_effect=lambda **kw: stopped.append(1) or True,
    ):
        s._maybe_barge_in("停")
    assert stopped == [1] and s._user_interrupted is True and s._recovery_at == 0


# ── 3. 叫停词表配置化 ──────────────────────────────────────────────────────


def test_interrupt_words_override(cfg):
    """interrupt_words 非空=完全接管；空=内置表。definite 级哨兵同源。

    配置走真实路径：hub → session.apply_settings（2026-12-06 B3 修复前这里
    读的是会话上不存在的 settings 属性，异常被吞、恒回落内置表——配了从不生效）。"""
    pushed: list[dict] = []
    s = _make_session(cfg, pushed)
    s.apply_settings({"interrupt_words": ["好"]})
    assert s._interrupt_triggered("你好吗") is True          # 配置含即触发
    assert s._interrupt_triggered("等一下") is False         # 接管后内置词失效
    s.apply_settings({"interrupt_words": []})
    assert s._interrupt_triggered("等一下") is True          # 回落内置表
    assert s._interrupt_triggered("你好吗") is False


def test_echo_residue_partial_dropped_at_entry(cfg):
    """播报中回声残段入口闸（2026-12-05「回声很明显」实证）：NS 门播报豁免
    后 AEC 残段直达 ASR，与回声窗口近逐字重叠（≥0.5）的 partial 入口即弃
    ——不显字幕、不喂断句草稿；真人抢话（覆盖率低）照常过。
    长度下限（11:35 实弹「无法正常转写」主诉）：真声短碎片（「嗯，我肯定」
    「问题」）必然撞播报文本同词 → coverage 虚高，<6 字不判放行。"""
    pushed: list[dict] = []
    s = _make_session(cfg, pushed)
    s.note_agent_reply("小满正在播报一段很长的内容，涉及今天下午的日程安排。")
    with patch.object(s, "_tts_echo_suspect", return_value=True), patch.object(
        web_voice, "is_tts_active", return_value=True
    ):
        s._on_partial("很长的内容，涉及今天下午的")   # 播报原文片段=回声残段
        assert not any(m.get("type") == "partial" for m in pushed)   # 不显字幕
        s._on_partial("嗯，我肯定")                   # 真声开头短碎片：放行
        s._on_partial("问题")                          # 播报文本里也有的词：放行
        s._on_partial("我插一句完全不同的话")          # 真人抢话：照常过
        # 11:48 实弹回归：真声句与播报文本高字符重叠（虚词中文 coverage 虚
        # 高 0.67-0.75）但非逐字——必须放行（裸 coverage 判据误杀主诉）
        s._on_partial("我想看一下我这边的转写正不正常")
        assert any(
            m.get("type") == "partial" and "转写正不正常" in (m.get("text") or "")
            for m in pushed
        )
    assert any(m.get("type") == "partial" for m in pushed)


# ── 4. 扣住段清算（复播打架收敛）─────────────────────────────────────────


def test_stop_web_tts_drains_held(cfg):
    """打断停播同时清扣住队列：未播尾巴随打断代际死亡，不再停嘴补播复活。"""
    pushed: list[dict] = []
    s = _make_session(cfg, pushed)
    hub = WebVoiceHub()
    hub._session = s
    s.hold_tts_audio(b"w", "旧尾巴一", 1, time.time())
    s.hold_tts_audio(b"w", "旧尾巴二", 2, time.time())
    assert hub.stop_web_tts("iid-c") is True
    assert s._held_tts == []
    assert any(m.get("type") == "stop_tts" for m in pushed)


def test_release_drops_held_before_barge_watermark(cfg, monkeypatch):
    """补播口第二道闸：扣住早于打断水位的段丢弃；水位后扣住的放行。"""
    pushed: list[dict] = []
    s = _make_session(cfg, pushed)
    hub = WebVoiceHub()
    hub._session = s
    monkeypatch.setattr(web_voice, "get_web_voice_hub", lambda: hub)
    s.hold_tts_audio(b"w", "打断前的扣住段", 1, time.time())   # held_at=T0
    hub.drop_tts_from("iid-c", ts=time.time() + 0.005)         # 打断水位=T1>T0
    time.sleep(0.01)
    s.hold_tts_audio(b"w", "打断后的新扣住段", 2, time.time())  # held_at=T2 > T1
    s._push_binary = lambda b: None   # 真下发需二进制通道；桩上即可发 JSON 标签
    released = s._release_held_tts()
    assert released == 1
    assert [m.get("text") for m in pushed if m.get("type") == "tts_segment"] == (
        ["打断后的新扣住段"]
    )


# ── 5. 计时锚点跨进程回流 ──────────────────────────────────────────────────


def test_note_tts_timing_forwards_when_no_session(monkeypatch):
    """worker 进程（无会话）→ 锚点经 HTTP 转发，不再静默丢弃。"""
    hub = WebVoiceHub()
    hub._session = None
    seen: list[tuple] = []
    monkeypatch.setattr(
        web_voice, "push_event_cross_process",
        lambda iid, ev: seen.append((iid, ev)) or True,
    )
    hub.note_tts_timing("iid-c", "speak")
    assert seen == [("iid-c", {"type": "turn_anchor", "key": "speak"})]


def test_push_event_intercepts_turn_anchor(cfg):
    """master 收货口：turn_anchor 折回计时表，不漏进 WS 下行。"""
    pushed: list[dict] = []
    s = _make_session(cfg, pushed)
    hub = WebVoiceHub()
    hub._session = s
    s._turn_timing = {}   # 开启一轮计时表
    assert hub.push_event("iid-c", {"type": "turn_anchor", "key": "speak"}) is True
    assert "speak" in s._turn_timing
    assert not any(m.get("type") == "turn_anchor" for m in pushed)   # 不进前端
