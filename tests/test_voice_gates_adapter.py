"""判定门 × 会话适配器（2026-12-06 语音栈重构 B3）：三档开关与动作执行。

voice/core 只出判决；这里钉的是会话适配器——把发生的事喂进去、按判决
执行动作（停播 / 不播 / 记账 / 关流），以及三档开关各自的边界：
  floor   新门接管：旧门不再执行
  legacy  纯旧行为，新代码一行不跑
  核心出错 → 停用核心、退回旧门
  （shadow 影子档已随 B6 终清退役：空配置缺省即 floor。）

只走半公开入口（_on_partial / _on_sentence / note_browser_playback /
hub.push_tts_audio）。声纹关闭（线上现状），动作出口换成记录器。
"""
from __future__ import annotations

import asyncio
import logging
import time
from unittest.mock import MagicMock, patch

import pytest

from infrastructure.perception import voice_output as vo
from infrastructure.perception import web_voice
from infrastructure.perception.config import PerceptionConfig
from infrastructure.perception.voice import settings as voice_settings
from infrastructure.perception.voice.gates import speak
from infrastructure.perception.voice.floor import Holder
from infrastructure.perception.web_voice import WebVoiceHub, WebVoiceSession

IID = "iid-x"
TTS_TEXT = "今天天气不错，适合出去走走。"


# ── 夹具 ────────────────────────────────────────────────────────────────────


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    """感知配置：project root 重定向到 tmp（标记/配置读写不触真实仓库）。"""
    monkeypatch.setattr(
        "infrastructure.config.get_project_root", lambda: tmp_path, raising=False
    )
    return PerceptionConfig(enabled=True, stream_asr_provider="volc_sauc")


@pytest.fixture(autouse=True)
def _voiceprint_off(monkeypatch):
    """声纹关闭（线上现状）：身份判据一律"判不了"。"""
    monkeypatch.setenv("DL_VOICEPRINT_OFF", "1")


@pytest.fixture(autouse=True)
def _speaker_on(monkeypatch):
    monkeypatch.setattr(vo, "is_tts_enabled", lambda iid=None: True)


@pytest.fixture
def marker(tmp_path, monkeypatch):
    """把 TTS 播放标记路径指到 tmp；调用 = 写一个新鲜的播放标记。

    旧门认它判断"在播"；floor 模式只认壳上报，不该再依赖它。
    """
    monkeypatch.setattr(
        "infrastructure.perception.web_voice.tts_marker_path",
        lambda iid: tmp_path / "run" / f"tts_active_{iid}",
    )

    def _write() -> None:
        p = tmp_path / "run" / f"tts_active_{IID}"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.touch()

    return _write


@pytest.fixture
def stops(monkeypatch):
    """打断的动作出口换成记录器（不碰真实播放/收声闸）。"""
    stop = MagicMock(return_value=True)
    monkeypatch.setattr(vo, "stop_playback", stop)
    monkeypatch.setattr(vo, "arm_cut_signal", MagicMock())
    return stop


@pytest.fixture
def no_emit(monkeypatch):
    """成句投递换成记录器（不落库、不唤醒实例）。"""
    emit = MagicMock()
    monkeypatch.setattr(WebVoiceSession, "_emit_to_instance", emit)
    return emit


def _apply(s: WebVoiceSession, patch_: dict | None = None, *, gates: str | None = None) -> None:
    """按 hub 的真实路径下发设置：整份配置（片段会把没带的键打回缺省，
    包括判定门模式）。"""
    settings = {**voice_settings.DEFAULT_SETTINGS, "gates": s.gates_mode, **(patch_ or {})}
    if gates is not None:
        settings["gates"] = gates
    s.apply_settings(settings)


def _make(cfg, pushed: list, *, gates: str = "floor") -> WebVoiceSession:
    with patch.object(WebVoiceSession, "start", return_value=True):
        s = WebVoiceSession(IID, config=cfg, push_client=pushed.append)
    s._push_binary = lambda wav: None
    _apply(s, gates=gates)
    return s


def _agent_speaking(s: WebVoiceSession, text: str = TTS_TEXT) -> None:
    """小满在播：一段真实下发（进待播队列）+ 壳上报起播。"""
    assert s.push_tts_audio(b"w", text, 0) is True
    s.note_browser_playback(True)
    assert s._core.holder is Holder.AGENT


def _barge_ins(pushed: list[dict]) -> list[dict]:
    return [m for m in pushed if m.get("type") == "barge_in"]


def _hub(s: WebVoiceSession) -> WebVoiceHub:
    hub = WebVoiceHub()
    hub._session = s
    return hub


# ── floor：对方的发言权与打断 ──────────────────────────────────────────────


def test_floor_two_non_echo_chars_interrupt_playing_agent(cfg, stops):
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    assert s.gates_mode == "floor" and s.floor_active is True
    _agent_speaking(s)
    s._on_partial("我")                          # 1 字：还没拿到发言权
    stops.assert_not_called()
    s._on_partial("我想")                         # 满 2 字（2026-12-12 起）：打断
    stops.assert_called_once_with(instance_id=IID)
    assert s._core.holder is Holder.OTHER
    assert {"type": "barge_in", "partial": "我想"} in pushed


def test_floor_two_char_veto_without_any_draft_interrupts(cfg, stops, no_emit):
    """12-12 18:13 实锤：小满在播，对方只说了两个字（「不行」），云端一条草稿
    都没给、直接出了定稿。门槛 3 字时这两字判成正常说话——句子照常投给
    小满，但旧播报不停（又播了 18 秒），新回复排在旧段后面才出声。"""
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    _agent_speaking(s)
    s._on_sentence("不行。")                      # 没有任何草稿，直接成句
    stops.assert_called_once_with(instance_id=IID)
    assert s._core.holder is Holder.OTHER
    assert {"type": "barge_in", "partial": "不行。"} in pushed


def test_floor_interrupt_once_per_turn(cfg, stops):
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    _agent_speaking(s)
    for text in ("我想问一下", "我想问一下今天", "我想问一下今天天气怎么样"):
        s._on_partial(text)
    assert stops.call_count == 1 and len(_barge_ins(pushed)) == 1


def test_floor_echo_partial_is_not_delivered_and_does_not_interrupt(cfg, stops):
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    _agent_speaking(s)
    s._on_partial("适合出去走走")                # 正在播的文案被转写回来
    stops.assert_not_called()
    assert s._core.holder is Holder.AGENT
    assert not any(m.get("type") == "partial" for m in pushed)   # 不显字幕
    assert not s._buf.pending_content()                          # 不进转写队列


def test_floor_backchannel_keeps_playing(cfg, stops):
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    _agent_speaking(s)
    s._on_partial("嗯")
    stops.assert_not_called()
    assert s._core.holder is Holder.AGENT
    assert any(m.get("type") == "partial" for m in pushed)       # 照常显字幕（不是回声）


def test_floor_stop_command_interrupts_without_playback(cfg, stops):
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    s._on_partial("停")
    stops.assert_called_once_with(instance_id=IID)
    assert {"type": "barge_in", "partial": "停", "stop_command": True} in pushed


def test_floor_speech_when_agent_is_not_speaking_is_not_an_interrupt(cfg, stops):
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    s.note_agent_reply(TTS_TEXT)                # 小满说过话，但此刻没在播
    s._on_partial("我想问一下")
    stops.assert_not_called()
    assert s._core.holder is Holder.OTHER        # 发言权归对方：接下来的语音不播
    assert _barge_ins(pushed) == []


def test_floor_echo_of_stop_phrase_is_not_a_stop(cfg, stops):
    """小满自己说"你先停吧"被转写回来：是回声，不是喊停。"""
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    _agent_speaking(s, "这件事我先记下，你先停吧。")
    s._on_partial("你先停吧")
    stops.assert_not_called()
    assert s._core.holder is Holder.AGENT


def test_floor_does_not_run_legacy_barge_in(cfg, stops):
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    with patch.object(s, "_maybe_barge_in", MagicMock()) as legacy:
        _agent_speaking(s)
        s._on_partial("我想问一下")
    legacy.assert_not_called()
    stops.assert_called_once()


def test_floor_interrupt_voids_the_reply_and_arms_cut(cfg, stops):
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    _agent_speaking(s)
    armed = time.time()
    s._on_partial("我想问一下")
    assert s._void_reply_ts >= armed            # 这条回复其余段作废
    vo.arm_cut_signal.assert_called_once_with(IID, ttl_s=voice_settings.INTERRUPT_CUT_TTL_S)
    assert s._recovery_at == 0                  # 不预约续播


# ── floor：成句路径 ─────────────────────────────────────────────────────────


def test_floor_echo_sentence_is_dropped(cfg, stops):
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    _agent_speaking(s)
    s._on_sentence("今天天气不错，适合出去走走。", 0, 2400)
    stops.assert_not_called()
    assert s._dropped_echo == 1
    assert {"type": "echo_dropped", "text": TTS_TEXT} in pushed
    assert not s._buf.has_unflushed()           # 没进队列


def test_floor_sentence_without_partials_interrupts(cfg, stops):
    """本地转写档没有增量字幕，整句到了才出全文：成句那一刻打断。"""
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    _agent_speaking(s)
    s._on_sentence("我想问一下天气。", 0, 1500)
    stops.assert_called_once_with(instance_id=IID)
    # 定稿不单独上屏（2026-12-11 zhp：断句判断通过、投递成功才下发
    # sentence）——此刻只有停播反应，显示/投递都还没发生
    assert not any(m.get("type") == "sentence" for m in pushed)
    assert s._buf.has_unflushed()               # 照常进对话


def test_floor_non_echo_sentence_after_partial_interrupt_is_not_a_second_stop(cfg, stops):
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    _agent_speaking(s)
    s._on_partial("我想问一下")
    s._on_sentence("我想问一下天气。", 0, 1500)
    assert stops.call_count == 1


def test_floor_utterance_submission_releases_the_floor(cfg, no_emit):
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    s._on_partial("我想问一下")
    assert s._core.holder is Holder.OTHER
    s._on_sentence("我想问一下。", 0, 900)
    s._flush_pending(force=True)                # 出队提交
    assert s._core.holder is Holder.NOBODY
    assert s._core.facts.sentences[0][1] == "我想问一下。"


# ── 队列为准：判定门只认转写队列收下的内容（2026-12-11 zhp「落到实处的
#    队列是唯一事实源」）───────────────────────────────────────────────────
# 云端返回的那一瞬间不算数：写回队列、队列的未投内容变了，才算对方有没投递的
# 新话。三档：queue=新行为 / shadow=旧行为+记分歧 / raw=旧行为。


def _resent_after_delivered(s: WebVoiceSession, text: str = "这句话已经投出去了") -> None:
    """一句话写进队列并投出，云端又把同一区间重发了一遍（同文去标点/改几个字）。"""
    s._stream_zero_ring_byte = 0
    s._buf.feed_sentence(text, bg=1000 * 32, ed=5000 * 32)
    s._buf.consume(force=True)
    s._on_sentence(text, 1000, 5000)


def test_queue_source_resent_definite_does_not_interrupt(cfg, stops, monkeypatch):
    """误打断那一案：小满在播，云端重发一句已经投出去的旧话——队列不收，
    就不是新发言，不打断。"""
    monkeypatch.setenv("ASR_FLOOR_SOURCE", "queue")
    s = _make(cfg, [])
    _agent_speaking(s)
    _resent_after_delivered(s)
    stops.assert_not_called()
    assert s._core.holder is Holder.AGENT


def test_queue_source_late_definite_does_not_take_the_floor_back(cfg, no_emit, monkeypatch):
    """「说了没回应」那一案：草稿等不到定稿先被兜底投出，定稿迟到——旧逻辑
    它又把发言权抢回去，人已不说了，发言权被空占，小满的回复到达被让位丢弃。
    队列没添新内容：不抢。"""
    monkeypatch.setenv("ASR_FLOOR_SOURCE", "queue")
    s = _make(cfg, [])
    s._stream_zero_ring_byte = 0
    s._on_partial("我想问一下今天天气", 1000)      # 草稿：拿到发言权
    assert s._core.holder is Holder.OTHER
    s._flush_pending(force=True)                   # 停吐兜底投出：发言权归还
    assert s._core.holder is Holder.NOBODY
    s._on_sentence("我想问一下今天天气", 1000, 5000)   # 迟到的定稿
    assert s._core.holder is Holder.NOBODY


def test_queue_source_genuine_new_sentence_still_interrupts(cfg, stops, monkeypatch):
    monkeypatch.setenv("ASR_FLOOR_SOURCE", "queue")
    s = _make(cfg, [])
    _agent_speaking(s)
    s._stream_zero_ring_byte = 0
    s._on_sentence("帮我查一下明天天气。", 90000, 95000)
    stops.assert_called_once_with(instance_id=IID)
    assert s._buf.has_unflushed()                  # 照常进对话


def test_queue_source_partial_on_delivered_interval_is_not_judged(cfg, stops, monkeypatch):
    monkeypatch.setenv("ASR_FLOOR_SOURCE", "queue")
    s = _make(cfg, [])
    _agent_speaking(s)
    s._stream_zero_ring_byte = 0
    s._buf.feed_sentence("已经投出去的那句话", bg=1000 * 32, ed=5000 * 32)
    s._buf.consume(force=True)
    s._on_partial("已经投出去的那句话改了几个字", 1000)   # 已投区间的重识别
    stops.assert_not_called()
    assert s._core.holder is Holder.AGENT
    assert s._buf.pending_preview() == ""          # 没写回队列，也没进判定


def test_queue_source_core_error_still_falls_back_to_the_old_echo_gate(cfg, monkeypatch):
    """队列不收 ≠ 核心出错：判定门真出错时核心标坏、发言权模型整体退场，
    旧回声闸照旧接管——新分支不许把这道兜底一起带丢。"""
    monkeypatch.setenv("ASR_FLOOR_SOURCE", "queue")
    s = _make(cfg, [])

    class _Broken:
        def transcript(self, *a, **k):
            raise RuntimeError("core boom")

    s._core = _Broken()
    s._stream_zero_ring_byte = 0
    with patch.object(s, "_echo_gate_blocks", return_value=False) as gate:
        s._on_sentence("帮我查一下明天天气。", 90000, 95000)
    gate.assert_called_once()
    assert s._core_broken is True and s.floor_active is False


def test_queue_is_the_default_source(cfg, stops, monkeypatch):
    """现行档=queue（2026-12-12 影子实锤后转正）：不设 env 也是「只认队列」。"""
    monkeypatch.delenv("ASR_FLOOR_SOURCE", raising=False)
    assert voice_settings.FLOOR_SOURCE == "queue"
    s = _make(cfg, [])
    _agent_speaking(s)
    _resent_after_delivered(s)
    stops.assert_not_called()
    assert s._core.holder is Holder.AGENT


def test_queue_source_skips_leave_a_trace(cfg, monkeypatch, caplog):
    """上线对账靠留痕：定稿被跳过每条都记；草稿同文重发很密，2 秒最多记一条。"""
    monkeypatch.setenv("ASR_FLOOR_SOURCE", "queue")
    s = _make(cfg, [])
    s._stream_zero_ring_byte = 0
    s._buf.feed_sentence("已经投出去的那句话", bg=1000 * 32, ed=5000 * 32)
    s._buf.consume(force=True)
    with caplog.at_level(logging.INFO, logger="infrastructure.perception.web_voice"):
        for _ in range(5):
            s._on_partial("已经投出去的那句话改了几个字", 1000)   # 已投区间的重识别
        s._on_sentence("已经投出去的那句话", 1000, 5000)
        s._on_sentence("已经投出去的那句话", 1000, 5000)
    kinds = [r.getMessage().split(":")[1].split()[0] for r in caplog.records
             if "floor-source queue:" in r.getMessage()]
    assert kinds.count("partial") == 1              # 5 条同文重发只留 1 条
    assert kinds.count("definite") == 2             # 定稿每条都留
    assert "floor-source shadow:" not in caplog.text


@pytest.mark.parametrize("mode", ["shadow", "raw"])
def test_old_source_modes_keep_the_old_judgment(cfg, stops, monkeypatch, caplog, mode):
    """回退/影子档=旧行为：重发的定稿照样打断。shadow 多一行分歧留痕，raw 不记。"""
    monkeypatch.setenv("ASR_FLOOR_SOURCE", mode)
    s = _make(cfg, [])
    _agent_speaking(s)
    with caplog.at_level(logging.INFO, logger="infrastructure.perception.web_voice"):
        _resent_after_delivered(s)
    stops.assert_called_once_with(instance_id=IID)
    assert ("floor-source shadow:" in caplog.text) is (mode == "shadow")


# ── floor：插话失败门（一段语音要起播的那一刻）────────────────────────────


def test_floor_tts_yields_while_other_holds_floor(cfg):
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    hub = _hub(s)
    s._on_partial("我想问一下")                  # 对方拿到发言权（小满没在播）
    assert hub.push_tts_audio(IID, b"w", "回复段", 1, 0.0, time.time()) is False
    assert s._core.facts.pending_segments == 0   # 不排队
    assert s.drain_interrupted_tts() == "回复段"  # 文本记账，随对方下一句话带出
    assert s._held_tts == []                     # 不进扣住队列：不补播


def test_floor_rest_of_the_yielded_reply_is_void(cfg):
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    hub = _hub(s)
    # 回复严格早于随后的让位水位 1ms：Windows 的 time.time() 精度约 15ms，不拉开
    # 会让 reply_ts 与水位相等，"旧回复余段作废"的判定退化成放行（2026-12-12 Windows CI）
    reply_ts = time.time() - 0.001
    s._on_partial("我想问一下")
    assert hub.push_tts_audio(IID, b"w", "第一段", 1, 0.0, reply_ts) is False
    s._core_event("other_done")                 # 对方说完了，发言权归还
    assert hub.push_tts_audio(IID, b"w", "同一条回复的第二段", 2, 0.0, reply_ts) is False
    assert s.drain_interrupted_tts() == "第一段同一条回复的第二段"
    # 这条回复唤起的新回复（armed 在让位之后）照常出声
    assert hub.push_tts_audio(IID, b"w", "新回复", 1, 0.0, time.time() + 0.01) is True
    assert s._core.facts.sent[-1].text == "新回复"


def test_floor_tts_plays_when_nobody_holds_floor(cfg):
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    hub = _hub(s)
    assert hub.push_tts_audio(IID, b"w", "回复段", 0, 0.0, time.time()) is True
    assert s._core.facts.pending_segments == 1
    assert {"type": "tts_segment", "text": "回复段", "seq": 0} in pushed


def test_floor_tts_keeps_playing_between_agent_segments(cfg):
    """小满自己的话轮：段间麦克风有声音也不让。"""
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    hub = _hub(s)
    _agent_speaking(s)
    s._core_event("frame", 3200, True)           # 段间听到声音
    assert hub.push_tts_audio(IID, b"w", "第二段", 1, 0.0, time.time()) is True


def test_floor_voice_without_transcript_plays_immediately(cfg):
    """只听到声音、还没转出字 → 立即播（2026-12-11：起播等待已退役）。"""
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    hub = _hub(s)
    s._core_event("frame", 3200, True)           # 对方开口，还没出字
    t0 = time.monotonic()
    assert hub.push_tts_audio(IID, b"w", "回复段", 1, 0.0, time.time()) is True
    assert time.monotonic() - t0 < 0.1
    assert s.drain_interrupted_tts() == ""


def test_floor_transcript_before_play_yields(cfg):
    """有转写、未提交（对方持发言权）→ 舍弃并记账。"""
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    hub = _hub(s)
    s._on_partial("我想问一下")                    # 字先到
    assert hub.push_tts_audio(IID, b"w", "回复段", 1, 0.0, time.time()) is False
    assert s.drain_interrupted_tts() == "回复段"


def test_floor_yield_arms_cut_and_voids_reply(cfg, stops):
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    hub = _hub(s)
    s._on_partial("我想问一下")
    armed = time.time()
    assert hub.push_tts_audio(IID, b"w", "回复段", 1, 0.0, armed - 1.0) is False
    assert s._void_reply_ts >= armed
    vo.arm_cut_signal.assert_called_once_with(IID, ttl_s=voice_settings.INTERRUPT_CUT_TTL_S)


def test_floor_clear_watermark_still_applies_before_the_speak_gate(cfg):
    """统一清空（右上角关闭等）的清空水位在插话失败门之前，照常拦旧段。"""
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    hub = _hub(s)
    hub._drop_until[IID] = time.time()
    assert hub.push_tts_audio(IID, b"w", "清空前的旧段", 1, time.time() - 1.0, 0.0) is False
    assert s.drain_interrupted_tts() == ""       # 清空不是让位：不记"没播出去的话"


# ── floor：起播被挡 / 停播 / 关流 ──────────────────────────────────────────


def test_floor_playback_start_is_blocked_while_other_holds_floor(cfg, stops):
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    s.push_tts_audio(b"w", "回复段", 0)          # 下发时没人拿着发言权
    s._on_partial("我想问一下")                  # 起播前对方拿到发言权
    s.note_browser_playback(True)               # 壳上报起播
    stops.assert_called_once_with(instance_id=IID)
    assert s._core.holder is Holder.OTHER
    assert s._core.facts.playing is False        # 刚出声就停：区间已封口
    assert s._core.blocked_starts == 1


def test_floor_stop_does_not_release_the_other_speaker(cfg, stops):
    """打断的顺序是"对方拿到发言权 → 停播"：停播只收回小满的发言权。"""
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    hub = _hub(s)
    _agent_speaking(s)
    s.push_tts_audio(b"w", "第二段", 1)
    s._on_partial("等一下")                      # 打断
    hub.stop_web_tts(IID)                        # stop_playback 的页面停播出口
    assert s._core.holder is Holder.OTHER
    assert s._core.facts.pending_segments == 0   # 未播的段作废
    assert s._core.agent_busy is False
    assert {"type": "stop_tts"} in pushed


def test_floor_manual_stop_releases_agent_floor(cfg, stops):
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    hub = _hub(s)
    _agent_speaking(s)
    hub.stop_web_tts(IID)
    assert s._core.holder is Holder.NOBODY


def test_floor_stream_stays_open_while_reply_in_progress(cfg, monkeypatch):
    """回复进行中不关流。从聆听档起：小满一开口就切回对话档（现有语义「模型
    开口=对话」），所以播完之后也不关——对话档不因静默关流（2026-12-11）；
    再回聆听才轮到闲置规则。"""
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    s.enter_silent_period(minutes=0, reason="测试：聆听档")
    kick = MagicMock()
    monkeypatch.setattr(s, "_kick_idle_close", kick)
    s._cloud_lazy = True
    s._stream = object()
    # 对方安静满 idle（旧规则的关流条件已成立）
    s._last_gate_open_at = time.time() - 30
    s._last_asr_activity_at = time.time() - 30
    s._core_event("frame", 3200, False)
    s.push_tts_audio(b"w", "回复段", 0)          # 但小满的回复待播
    s._maybe_idle_close_stream()
    kick.assert_not_called()
    s.note_browser_playback(True)
    assert not s._in_silent()                    # 模型开口 → 对话档
    s._maybe_idle_close_stream()
    kick.assert_not_called()
    s.note_browser_playback(False)               # 播完、无待播：对话档继续不关
    s._maybe_idle_close_stream()
    kick.assert_not_called()
    s.enter_silent_period(minutes=0, reason="测试：回聆听档")
    s._maybe_idle_close_stream()
    kick.assert_called_once_with()


def test_floor_dialog_stream_stays_open_across_silence(cfg, monkeypatch):
    """对话档不因静默关流（2026-12-11 zhp 拍板）：对方安静、转写收口都远超
    idle 也不关——关流→再开是 4 秒级的接缝，小满刚说完就接话正好撞上。
    离开对话档（回聆听）后闲置规则接手。"""
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    kick = MagicMock()
    monkeypatch.setattr(s, "_kick_idle_close", kick)
    s._cloud_lazy = True
    s._stream = object()
    s._core.configure(stream_idle_s=0.25)
    s._core_event("frame", 3200, True)
    s._core_event("frame", 3200, False)
    time.sleep(0.35)                             # 安静远超 idle
    s._maybe_idle_close_stream()
    kick.assert_not_called()
    s.enter_silent_period(minutes=0, reason="测试：回聆听档")
    s._maybe_idle_close_stream()
    kick.assert_called_once_with()


def test_floor_dialog_stream_closes_again_when_switched_off(cfg, monkeypatch):
    """回退口：ASR_STREAM_KEEP_OPEN=off → 对话档回到「安静满 idle 就关」。"""
    monkeypatch.setenv("ASR_STREAM_KEEP_OPEN", "off")
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    kick = MagicMock()
    monkeypatch.setattr(s, "_kick_idle_close", kick)
    s._cloud_lazy = True
    s._stream = object()
    s._core.configure(stream_idle_s=0.25)
    s._core_event("frame", 3200, True)
    s._core_event("frame", 3200, False)
    time.sleep(0.35)
    s._maybe_idle_close_stream()
    kick.assert_called_once_with()


def test_floor_stream_closes_only_after_voice_and_transcript_settle(cfg, monkeypatch):
    """聆听档：对方静默与转写收口各满 idle 才关（对话档不关，见上一条）。"""
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    s.enter_silent_period(minutes=0, reason="测试：聆听档")
    kick = MagicMock()
    monkeypatch.setattr(s, "_kick_idle_close", kick)
    s._cloud_lazy = True
    s._stream = object()
    s._core.configure(stream_idle_s=0.25)        # 短 idle 档：测试不等 10 秒
    s._core_event("frame", 3200, True)           # 对方开口（旧锚点不看它）
    s._core_event("frame", 3200, False)
    s._maybe_idle_close_stream()
    kick.assert_not_called()                     # 刚停嘴：等静默满 idle
    time.sleep(0.35)
    s._on_partial("嗯")                          # 停嘴 0.35s 后转写才到：没收口
    s._maybe_idle_close_stream()
    kick.assert_not_called()
    time.sleep(0.35)
    s._maybe_idle_close_stream()                 # 人声与转写都安静满 idle
    kick.assert_called_once_with()


def test_floor_after_last_segment_agent_lets_go_of_the_floor(cfg, stops):
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    _agent_speaking(s)
    s.note_browser_playback(False)
    assert s._core.holder is Holder.NOBODY


# ── floor：「模型开口」退静默的口径 ─────────────────────────────────────────
# 小满起播 → 静默中即回对话态（zhp 2026-11-11）。发言权模型接管后，「开口」
# 有了精确定义：小满这一下**新拿到**发言权。


def test_floor_own_reply_tail_keeps_model_set_silence(cfg, stops):
    """模型回复中途调了静默工具 → 同一条回复后面的段照播，但不顶出静默
    （2026-12-07 01:08 实证：进静默 3 秒后，下一句「你去看视频吧。」起播
    即退——此前每次起播都算「模型开口」）。"""
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    _agent_speaking(s)                                   # 第一段在播：发言权在小满
    assert s.push_tts_audio(b"w", "你去看视频吧。", 1) is True   # 尾巴已进待播队列
    s.enter_silent_period(minutes=0, reason="模型设置")   # 模型中途调了静默工具
    s.note_browser_playback(False)                       # 第一段播完（还有待播：不换人）
    assert s._core.holder is Holder.AGENT
    s.note_browser_playback(True)                        # 尾巴起播：发言权本来就在小满手里
    assert s._in_silent() is True
    assert not [m for m in pushed if m.get("type") == "silent_exit"]
    s.note_browser_playback(False)                       # 整条回复播完：静默照旧
    assert s._core.holder is Holder.NOBODY
    assert s._in_silent() is True
    stops.assert_not_called()


def test_floor_new_reply_while_silent_exits_silence(cfg, stops):
    """静默时小满没在说话 → 新的一轮开口 = 退静默（trigger=模型开口）。"""
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    s.enter_silent_period(minutes=0, reason="模型设置")
    assert s.push_tts_audio(b"w", "提醒你一下", 0) is True
    s.note_browser_playback(True)
    assert s._in_silent() is False
    exits = [m for m in pushed if m.get("type") == "silent_exit"]
    assert [m["trigger"] for m in exits] == ["模型开口"]
    stops.assert_not_called()


def test_floor_reply_after_barge_in_exits_silence(cfg, stops):
    """小满被对方打断后重新开口 = 新拿到发言权（对方 → 小满）= 退静默。"""
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    _agent_speaking(s)
    s._on_partial("我想问一下")                  # 对方拿到发言权：小满被打断
    assert s._core.holder is Holder.OTHER
    s.enter_silent_period(minutes=0, reason="模型设置")
    assert s.push_tts_audio(b"w", "你是想问", 0) is True
    s._core_event("other_done")                  # 对方这句话提交：发言权归还
    s.note_browser_playback(True)
    assert s._in_silent() is False
    assert [m["trigger"] for m in pushed if m.get("type") == "silent_exit"] == ["模型开口"]


def test_floor_blocked_start_is_not_agent_voice(cfg, stops):
    """起播被挡（发言权在对方）= 小满没出声：不算开口，静默不动。"""
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    s.push_tts_audio(b"w", "回复段", 0)
    s.enter_silent_period(minutes=0, reason="模型设置")
    s._on_partial("我想问一下")                  # 对方拿着发言权
    s.note_browser_playback(True)               # 小满起播即被挡
    stops.assert_called_once_with(instance_id=IID)
    assert s._core.holder is Holder.OTHER
    assert s._in_silent() is True
    assert not [m for m in pushed if m.get("type") == "silent_exit"]


def test_floor_persist_silence_exits_on_new_reply(cfg, stops):
    """值守（persist）：小满新回复起播也进对话（2026-12-12 zhp：「他一说话别人就可能
    回，那不进对话模式进啥」）。此前「应完继续值守是值守的定义」的旧口径退役——
    它让值守里小满说话的整段时间没有耳朵。闲置后由 _maybe_auto_silent 回值守。"""
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    s.enter_silent_period(minutes=0, reason="值守", persist=True)
    assert s.push_tts_audio(b"w", "提醒你一下", 0) is True
    s.note_browser_playback(True)
    assert s._in_silent() is False
    assert [m["trigger"] for m in pushed if m.get("type") == "silent_exit"] == ["模型开口"]


def test_floor_persist_silence_survives_new_reply_when_switched_off(cfg, stops, monkeypatch):
    """回退档（AGENT_VOICE_ENTERS_DIALOG=off）：值守（persist）小满开口也不退。"""
    monkeypatch.setenv("ASR_AGENT_VOICE_DIALOG", "off")
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    s.enter_silent_period(minutes=0, reason="值守", persist=True)
    assert s.push_tts_audio(b"w", "提醒你一下", 0) is True
    s.note_browser_playback(True)
    s.note_browser_playback(False)
    assert s._in_silent() is True
    assert not [m for m in pushed if m.get("type") == "silent_exit"]


def test_floor_shell_report_of_own_tail_keeps_model_set_silence(cfg, stops, tmp_path, monkeypatch):
    """走真实 WS 路由端到端复现 2026-12-07 01:08 的事故路径：壳上报的
    「起播」经路由进会话——模型回复中途调了静默工具，随后尾巴起播，
    静默不动。（事故不在会话方法里，在路由多调的那一下：会话级测试
    测不到，必须从路由进。）"""
    import asyncio

    import aiohttp
    from aiohttp import web

    from application.api import voice_ws_routes
    import infrastructure.perception.web_voice as wv

    class _Hub:
        """路由只认这三样：会话、起会话、收会话（收场不真停，断言在其后）。"""

        def __init__(self, session: WebVoiceSession) -> None:
            self._session = session

        def start_session(self, *args: object, **kwargs: object) -> tuple[bool, str, int]:
            return True, "", 42

        def stop_session(self, token: int) -> dict:
            return {}

    pushed: list[dict] = []
    s = _make(cfg, pushed)
    monkeypatch.setattr(wv, "get_web_voice_hub", lambda: _Hub(s))
    monkeypatch.setattr(voice_ws_routes, "_voice_channel_for", lambda iid, customer: "")
    monkeypatch.setattr(vo, "_tts_marker_path_for", lambda iid: tmp_path / f"tts_active_{iid}")

    async def _until(cond) -> None:
        for _ in range(500):                    # 等路由把这条上报处理完
            if cond():
                return
            await asyncio.sleep(0.01)
        raise AssertionError("路由没在 5 秒内处理壳的上报")

    async def _client(port: int) -> None:
        url = f"http://127.0.0.1:{port}/internal/voice/ws?instance={IID}"
        async with aiohttp.ClientSession() as http:
            async with http.ws_connect(url) as ws:
                assert '"hello"' in (await ws.receive()).data
                assert s.push_tts_audio(b"w", TTS_TEXT, 0) is True
                await ws.send_json({"type": "tts_playback", "state": "start"})    # 第一段起播
                await _until(lambda: s._core.holder is Holder.AGENT)
                assert s.push_tts_audio(b"w", "你去看视频吧。", 1) is True         # 尾巴进待播队列
                s.enter_silent_period(minutes=0, reason="模型设置")               # 模型中途调静默工具
                await ws.send_json({"type": "tts_playback", "state": "end"})
                await _until(lambda: s._core.facts.playing is False)
                await ws.send_json({"type": "tts_playback", "state": "start"})    # 尾巴起播
                await _until(lambda: s._core.facts.playing is True)
                await ws.send_json({"type": "stop"})
        assert s._in_silent() is True
        assert not [m for m in pushed if m.get("type") == "silent_exit"]
        stops.assert_not_called()

    async def _run() -> None:
        app = web.Application()
        app.router.add_get("/internal/voice/ws", voice_ws_routes._handle_voice_ws)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        try:
            await _client(runner.addresses[0][1])
        finally:
            await runner.cleanup()

    asyncio.run(_run())


# ── 播放侧设置不影响判定 ───────────────────────────────────────────────────


_PLAYBACK_SETTINGS = {
    "default": {},
    "fast_rate": {"tts_rate": "+40%"},
    "slow_rate_ambient": {"tts_rate": "-30%", "ambient": True},
    "voice_key": {"tts_voice": "doubao:zh_female_vv_uranus_bigtts"},
}

_SCENARIOS = (
    # (标签, 已播文案, partial, 是否在播)
    ("stop_command", "", "停", False),
    ("non_echo", TTS_TEXT, "我想问一下", True),
    ("echo", TTS_TEXT, "适合出去走走", True),
    ("backchannel", TTS_TEXT, "嗯", True),
    ("not_playing", TTS_TEXT, "我想问一下", False),
)


def _decisions(cfg, stops, settings: dict) -> tuple:
    results = []
    for label, tts_text, partial, playing in _SCENARIOS:
        pushed: list[dict] = []
        s = _make(cfg, pushed)
        _apply(s, settings)
        if playing:
            _agent_speaking(s, tts_text)
        stops.reset_mock()
        s._on_partial(partial)
        results.append((label, stops.call_count, len(_barge_ins(pushed)), s._core.holder.value))
    return tuple(results)


def test_floor_decision_matrix(cfg, stops):
    """发言权模型的判定矩阵逐格钉死：(停播次数, barge_in 条数, 发言权归属)。"""
    assert _decisions(cfg, stops, {}) == (
        ("stop_command", 1, 1, "other"),
        ("non_echo", 1, 1, "other"),
        ("echo", 0, 0, "agent"),          # 回声：发言权不动
        ("backchannel", 0, 0, "agent"),   # 附和：不拿发言权
        ("not_playing", 0, 0, "other"),   # 没在播：拿到发言权但不是打断
    )


@pytest.mark.parametrize("name", sorted(_PLAYBACK_SETTINGS))
def test_playback_settings_do_not_change_decisions(cfg, stops, name):
    """换语速/模式/音色键，判定逐场景一致——验收标准"改 A 不坏 B"的回归锁。"""
    assert _decisions(cfg, stops, _PLAYBACK_SETTINGS[name]) == _decisions(cfg, stops, {})


def test_floor_does_not_depend_on_the_playback_marker(cfg, stops):
    """旧门靠标记文件判断"在播"；floor 模式只认壳上报——没有标记照样打断。"""
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    _agent_speaking(s)
    assert web_voice.is_tts_active(IID) is True   # 适配器仍顺带维护标记（旧门的基准）
    web_voice.tts_marker_path(IID).unlink()
    s._on_partial("我想问一下")
    stops.assert_called_once_with(instance_id=IID)


# ── 配置到达核心 ───────────────────────────────────────────────────────────


def test_interrupt_words_setting_becomes_a_floor_keyword(cfg, stops):
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    _apply(s, {"interrupt_words": ["好"]})
    assert "好" in s._core.params.keywords
    _agent_speaking(s)
    s._on_partial("好")                          # 不满门槛，但是配置的叫停词
    stops.assert_called_once_with(instance_id=IID)


def test_instance_name_is_a_floor_keyword(cfg, stops, monkeypatch):
    pushed: list[dict] = []
    monkeypatch.setitem(web_voice._persona_name_cache, IID, ("小满",))
    try:
        s = _make(cfg, pushed)
    finally:
        web_voice._persona_name_cache.pop(IID, None)
    assert "小满" in s._core.params.keywords
    _agent_speaking(s)
    s._on_partial("小满")
    stops.assert_called_once_with(instance_id=IID)


def test_hub_setting_reaches_new_sessions(cfg, monkeypatch):
    """开关住 voice_sense.yaml 的 web_voice.gates，hub 建会话时下发给核心。"""
    monkeypatch.setattr(web_voice.WebVoiceSession, "start", lambda self, silent_intent=None: True)
    monkeypatch.setattr("infrastructure.perception.voice_output._doubao_tts3_key",
                        lambda iid=None: "dkey")
    hub = WebVoiceHub()
    hub.apply_settings({"gates": "floor"})
    ok, _, token = hub.start_session(IID, lambda m: None)
    assert ok
    try:
        assert hub._session.gates_mode == "floor" and hub._session.floor_active is True
    finally:
        hub.stop_session(token)


def test_hub_setting_change_switches_mode_on_the_live_session(cfg, monkeypatch):
    monkeypatch.setattr(web_voice.WebVoiceSession, "start", lambda self, silent_intent=None: True)
    monkeypatch.setattr("infrastructure.perception.voice_output._doubao_tts3_key",
                        lambda iid=None: "dkey")
    hub = WebVoiceHub()
    ok, _, token = hub.start_session(IID, lambda m: None)
    try:
        # B6 后缺省=floor（影子先行过渡已终，见 GATES_MODES）
        assert hub._session.gates_mode == "floor"
        hub.apply_settings({"gates": "legacy"})
        assert hub._session.gates_mode == "legacy"
        hub.apply_settings({"gates": "floor"})
        assert hub._session.gates_mode == "floor"
    finally:
        hub.stop_session(token)


# ── 三档开关的边界 ─────────────────────────────────────────────────────────


def test_session_without_settings_is_pure_legacy(cfg, stops):
    """没下发设置的会话（测试替身的常态）：新代码一行不跑。"""
    pushed: list[dict] = []
    with patch.object(WebVoiceSession, "start", return_value=True):
        s = WebVoiceSession(IID, config=cfg, push_client=pushed.append)
    assert s.gates_mode == "legacy" and s.floor_active is False
    s._core_event("frame", 3200, True)
    assert s._core.facts.pos == 0                 # 核心没被喂
    web_voice.tts_marker_path(IID).unlink(missing_ok=True)
    marker_file = web_voice.tts_marker_path(IID)
    marker_file.parent.mkdir(parents=True, exist_ok=True)
    marker_file.touch()
    s.note_agent_reply(TTS_TEXT)
    s._on_partial("我想问一下")
    stops.assert_called_once_with(instance_id=IID)   # 旧门照常工作


def test_unknown_mode_falls_back_to_floor(cfg, caplog):
    """B6 后影子档退役：非法值归 floor（调用方告警），不再有影子先行过渡。"""
    pushed: list[dict] = []
    s = _make(cfg, pushed, gates="bogus")
    assert s.gates_mode == "floor"
    assert "unknown mode" in caplog.text


# ── 日志留痕：判「她为什么这时候不说话 / 被打断」的依据 ────────────────────


def test_floor_handovers_are_logged_with_their_trigger(cfg, no_emit, caplog):
    """发言权每次交接一行：谁→谁、由哪件事触发；没交接不留痕。"""
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    with caplog.at_level(logging.INFO, logger="infrastructure.perception.web_voice"):
        s._on_partial("嗯")                       # 不满门槛（1 字）：没人拿到发言权
        s._on_partial("我想问一下")                # 对方拿到
        s._on_sentence("我想问一下。", 0, 900)
        s._flush_pending(force=True)              # 提交：归还
    assert s._core.holder is Holder.NOBODY
    lines = [r.getMessage() for r in caplog.records
             if r.getMessage().startswith("voice floor:")]
    assert lines == [
        "voice floor: nobody -> other (transcript)",
        "voice floor: other -> nobody (other_done)",
    ]


def test_floor_handovers_are_not_logged_outside_floor_mode(cfg, stops, caplog):
    """legacy：核心只对账，不往日志里写交接。"""
    pushed: list[dict] = []
    s = _make(cfg, pushed, gates="legacy")
    with caplog.at_level(logging.INFO, logger="infrastructure.perception.web_voice"):
        s._on_partial("我想问一下")
        s._core_event("other_done")
    assert s._core.holder is Holder.NOBODY       # 核心确实跟到了交接
    assert not [r for r in caplog.records if r.getMessage().startswith("voice floor:")]


def test_idle_stream_close_is_logged_with_its_rule(cfg, monkeypatch, caplog):
    """云端流关闭留痕：关的那一刻、按哪套规则（聆听档；对话档不关）。"""
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    s.enter_silent_period(minutes=0, reason="测试：聆听档")
    monkeypatch.setattr(s, "_kick_idle_close", MagicMock())
    s._cloud_lazy = True
    s._stream = object()
    s._core.configure(stream_idle_s=0.25)
    s._core_event("frame", 3200, True)
    s._core_event("frame", 3200, False)
    time.sleep(0.35)
    with caplog.at_level(logging.INFO, logger="infrastructure.perception.web_voice"):
        s._maybe_idle_close_stream()              # 人声与转写都安静满 idle
    assert "voice-asr stream closing (idle, floor gate)" in caplog.text


@pytest.mark.parametrize(
    "gates, expected", [("legacy", 1), ("floor", 3)]
)
def test_gates_identity_queries_all_go_through_shared_entry(cfg, gates, expected):
    """身份查询一律走 _speaker_is_user_now 单一入口（自带 0.6s 限频缓存，
    多问不等于多算）：legacy 只在 partial 断句资格处问一次；floor 每道
    判决都问，但都吃同一份限频缓存——真声纹计算仍是每 0.6s 至多一次。"""
    pushed: list[dict] = []
    s = _make(cfg, pushed, gates=gates)
    with patch.object(s, "_speaker_is_user_now", MagicMock(return_value=None)) as live:
        s._on_partial("我想问一下")
        s._on_sentence("我想问一下。", 0, 900)
    assert live.call_count == expected


def test_floor_submission_is_recorded_in_facts(cfg, stops, monkeypatch):
    """落库钩子：成句真正写进通道的那一刻记一笔（走真实 _emit_to_instance）。"""
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    submit = MagicMock(return_value={"inserted": True, "lane": "fast", "event_id": 7})
    monkeypatch.setattr("domain.lifecycle.voice_channel.submit_voice_channel_message", submit)
    monkeypatch.setattr("infrastructure.perception.voice_output.consume_breakpoint",
                        lambda iid: None)
    s._on_partial("我想问一下")
    s._on_sentence("我想问一下。", 0, 900)
    s._flush_pending(force=True)
    assert submit.call_count == 1
    assert s._core.facts.submissions[-1][1] == "说话人：我想问一下。"
    assert any(m.get("type") == "event_sent" and m.get("text", "").endswith("我想问一下。")
               for m in pushed)


def test_core_error_falls_back_to_legacy_gates(cfg, marker, stops, caplog):
    """核心出错：停用核心、退回旧门——新门宁可失效，不能让语音哑火。"""
    import logging

    pushed: list[dict] = []
    s = _make(cfg, pushed)
    s.note_agent_reply(TTS_TEXT)
    marker()

    class _Broken:
        def transcript(self, *a, **k):
            raise RuntimeError("core boom")

    s._core = _Broken()
    with caplog.at_level(logging.WARNING):
        s._on_partial("我想问一下")
    assert s._core_broken is True and s.floor_active is False
    assert "voice core disabled after error" in caplog.text
    stops.assert_called_once_with(instance_id=IID)   # 旧门接管，打断没丢
    hub = _hub(s)
    assert hub.push_tts_audio(IID, b"w", "回复段", 1, 0.0, time.time()) is True


def test_speak_gate_core_error_falls_back_to_legacy_hold(cfg):
    """起播那一刻核心出错：落回旧门的收货裁决（这里=旧门放行）。"""
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    hub = _hub(s)

    class _Broken:
        def speak_decision(self):
            raise RuntimeError("boom")

    s._core = _Broken()
    assert hub.push_tts_audio(IID, b"w", "回复段", 1, 0.0, time.time()) is True
    assert s._core_broken is True


def test_floor_session_facts_come_from_real_entry_points(cfg, stops, no_emit, monkeypatch):
    """接线完整性：帧/下发/起播/转写/出队/落库六个入口都进同一份事实。"""
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    monkeypatch.setattr(s, "_kick_reopen", lambda: None)   # 流补开会连外网：拦掉
    with patch.object(s._vad, "feed", return_value=True):
        s._pcm_ring.extend(b"\x00" * 3200)
        s.feed_pcm(b"\x00" * 3200)
    facts = s._core.facts
    assert facts.pos == 3200 and facts.voice_active is True
    s.push_tts_audio(b"w", TTS_TEXT, 0)
    assert facts.sent[0].text == TTS_TEXT
    s.note_browser_playback(True)
    assert facts.playing is True
    s._on_partial("我想问一下")
    assert [t for _, t in facts.partials] == ["我想问一下"]
    s._on_sentence("我想问一下。", 0, 900)
    s._flush_pending(force=True)                # 出队提交
    assert s._core.holder is Holder.NOBODY
    no_emit.assert_called_once()                # 投递被记录器拦下：落库钩子在真实方法内（见下）


def test_vad_unavailable_feeds_the_energy_gate_to_the_core(cfg, monkeypatch):
    """VAD 不可用：会话的声学门就是能量门，核心记它的结论——否则关流门把
    "无证据"当"没人声"，一开流就判安静满额、下一帧又补开（静音期抖动）。"""
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    monkeypatch.setattr(s, "_kick_reopen", lambda: None)   # 流补开会连外网：拦掉
    s._sens = {**s._sens, "energy_gate_db": -99.0}         # 能量门控关闭 = 恒放行
    with patch.object(s._vad, "feed", return_value=None):
        s.feed_pcm(b"\x00" * 3200)
    assert s._core.facts.voice_active is True
    with patch.object(s._vad, "feed", return_value=None), \
            patch.object(s, "_energy_gate_allows", return_value=False):
        s.feed_pcm(b"\x00" * 3200)
    assert s._core.facts.voice_active is False              # 能量门关 = 这段没声音


def test_stream_gate_core_error_does_not_break_the_pcm_loop(cfg, monkeypatch):
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    s.enter_silent_period(minutes=0, reason="测试：聆听档")   # 对话档不问这道门
    kick = MagicMock()
    monkeypatch.setattr(s, "_kick_idle_close", kick)

    class _Broken:
        def stream_decision(self):
            raise RuntimeError("boom")

    s._core = _Broken()
    s._cloud_lazy = True
    s._stream = object()
    s._last_gate_open_at = time.time() - 30
    s._last_asr_activity_at = time.time() - 30
    s._maybe_idle_close_stream()                # 不向外抛
    assert s._core_broken is True
    kick.assert_not_called()                    # 这一帧不关；之后走旧规则


def test_speak_decision_enum_is_the_one_the_adapter_compares(cfg):
    """适配器比较用的就是 voice.gates.speak 的枚举（防两处各导一份）。"""
    pushed: list[dict] = []
    s = _make(cfg, pushed)
    assert s._core_event("speak_decision") is speak.Decision.PLAY


def test_hub_patch_keeps_the_gates_mode(cfg, monkeypatch):
    """hub 的 apply_settings 是补丁语义：改别的设置不会把判定门模式打回缺省
    （整份下发给会话的是 hub 合并后的配置）。"""
    monkeypatch.setattr(web_voice.WebVoiceSession, "start", lambda self, silent_intent=None: True)
    hub = WebVoiceHub()
    hub.apply_settings({"gates": "floor"})
    hub.apply_settings({"interrupt_words": ["好"], "tts_rate": "+20%"})
    assert hub.settings["gates"] == "floor" and hub.settings["interrupt_words"] == ["好"]


# ── 推送路由：收货裁决不堵事件循环 ──────────────────────────────────────────


class _Req:
    def __init__(self, data: dict) -> None:
        self._d = data

    async def json(self) -> dict:
        return self._d


def _run(coro):
    import asyncio

    return asyncio.run(coro)


def test_push_tts_route_runs_the_speak_gate_off_the_event_loop(cfg, monkeypatch):
    """插话失败门在"听到声音没出字"时最多等 1 秒：路由把它放线程，
    PCM 上行 / 播放回报 / 转写下行共用的事件循环照常转。"""
    import base64
    import json

    from application.api import voice_ws_routes

    class _SlowHub:
        def push_tts_audio(self, *args):
            time.sleep(0.5)                    # 模拟插话失败门的等待
            return False

    monkeypatch.setattr(web_voice, "get_web_voice_hub", lambda: _SlowHub())
    ticks: list[float] = []

    async def _main():
        async def _ticker():
            for _ in range(6):
                await asyncio.sleep(0.05)
                ticks.append(time.monotonic())

        ticker = asyncio.ensure_future(_ticker())
        req = _Req({"instance": IID, "text": "回复段", "seq": 0, "t0": 0.0, "reply_ts": 0.0,
                    "audio_b64": base64.b64encode(b"w").decode()})
        start = time.monotonic()
        resp = await voice_ws_routes._handle_voice_push_tts(req)
        done = time.monotonic()
        await ticker
        return resp, start, done

    resp, start, done = _run(_main())
    assert resp.status == 200 and json.loads(resp.text) == {"ok": False}
    assert done - start >= 0.45                 # 裁决确实等了
    # 判据：等待期间节拍照常落在等待窗口里（同步调用会让全部节拍挤到返回之后）
    during = [t for t in ticks if t < done - 0.1]
    assert len(during) >= 4, (len(during), done - start)


def test_push_tts_route_reports_hub_errors(cfg, monkeypatch, caplog):
    import base64
    import json

    from application.api import voice_ws_routes

    class _BrokenHub:
        def push_tts_audio(self, *args):
            raise RuntimeError("hub boom")

    monkeypatch.setattr(web_voice, "get_web_voice_hub", lambda: _BrokenHub())
    req = _Req({"instance": IID, "text": "回复段", "seq": 0,
                "audio_b64": base64.b64encode(b"w").decode()})
    with caplog.at_level("WARNING"):
        resp = _run(voice_ws_routes._handle_voice_push_tts(req))
    assert resp.status == 500 and "hub boom" in json.loads(resp.text)["reason"]
    assert "push_tts failed" in caplog.text      # 段被丢不再无声无息


def test_push_tts_route_survives_a_body_that_is_not_json(cfg, monkeypatch, caplog):
    """请求体不是 JSON（2026-12-06 10:30 实弹：空体探针）→ 失败分支自己不能再
    崩一次。此前记账语句引用了没赋值的 data，结果是 500 之外还丢了那一行。"""
    import json

    from application.api import voice_ws_routes

    class _BadReq:
        async def json(self):
            raise json.JSONDecodeError("Expecting value: line 1 column 1 (char 0)", "", 0)

    with caplog.at_level("WARNING"):
        resp = _run(voice_ws_routes._handle_voice_push_tts(_BadReq()))
    assert resp.status == 500 and "Expecting value" in json.loads(resp.text)["reason"]
    assert "push_tts failed (audio_b64_len=? iid=? text='?')" in caplog.text   # 记账走到底，字段记 ?
