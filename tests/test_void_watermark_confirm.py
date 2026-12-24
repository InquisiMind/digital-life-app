"""作废水位确认制 + 回声短碎片严格档（2026-11-11「第一次没播放/回声比刚刚还大」根修契约）。

三链实证（20:54 会话日志）：
1. VAD 假开口（幽灵噪音/回声碎片）即抬作废水位 → armed 晚于开口的全新回复
   整条 stale 静音（seq=0-10 十一段=「第一次没播放」；「地点」碎片开口又杀
   seq=13-20）。改：开口只观测不抬水位，首个过闸确认句才抬
   （_confirm_void_watermark）；扣住段由补播口按 reply_ts 复查。
2. 「地点」coverage=0.50 短碎片钻过 0.6 线 → 停播 seq=12 + 注入假事件双伤害。
   改：播放中短碎片（<imm_len）非本人确认且 coverage≥imm_cov → 丢。
3. flush 尾巴带说话人前缀稀释 coverage（0.50→0.12）二次钻闸注入假事件。
   改：回声闸在加说话人前缀之前跑。
"""
from __future__ import annotations

import time

import pytest

from infrastructure.perception import voice_output as vo
from infrastructure.perception import web_voice as wv
from infrastructure.perception.voice import silent
from infrastructure.perception.web_voice import WebVoiceHub, WebVoiceSession

# 与 20:54 实况同构的回声比对窗（含「地点」二字）
_WINDOW = (
    "这一天的事从头捋：早上开盘我就盯着比亚迪，从八十四块多一路往下，"
    "十点多到八十二块三毛六，那个地点就在福田"
)


class _Buf:
    def __init__(self, text: str):
        self._text = text
        self.first_pending_at = 0.0     # 这段话从何时开始在等（投出那行「待投」读它；真缓冲出队时清零）

    def pending_content(self) -> bool:
        return bool(self._text)

    def consume(self, force: bool = False) -> str:
        t, self._text = self._text, ""
        return t

    def compact(self) -> None:
        pass


def _session(raw_text: str = "", *, live: bool = True) -> WebVoiceSession:
    """最小会话替身：只备齐回声闸/水位/flush 链路所需状态。"""
    s = object.__new__(WebVoiceSession)
    s.instance_id = "iid-w"
    s._sens = {}
    s._agent_recent_text = _WINDOW
    s._last_echo_gate_text = ""
    s._last_playback_signal_at = time.time() if live else 0.0
    s._last_tts_sent_at = time.time() if live else 0.0
    s._last_agent_spoke_at = time.time() if live else 0.0
    s._voiceprint_matched = False
    s._dropped_echo = 0
    s._push = lambda item: None
    s.debug_log = lambda *a, **kw: None
    # flush 依赖
    s._buf = _Buf(raw_text)
    s._pending_speaker = "s"
    s._pending_speaker_label = "未知说话人"
    s._vad_speech_started_at = time.time() - 8
    s._utterance_open = True
    s._vad = type("V", (), {"available": False})()
    s._last_vad_speech_at = time.time() - 8
    s._last_definite_at = 0
    s._turn_timing = None
    s._transcript_lines = []
    s._utterance_seq = 0
    s._utterance_log = []
    s._user_interrupted = False
    s._low_coverage_streak = 0
    s._interrupted_agent_text = []
    s._playback_stopped_at = None
    s._in_silent = lambda: False
    s._last_dialogue_voice_at = 0.0
    s._last_emit_at = 0.0
    s._last_flush_at = 0.0
    s._void_reply_ts = 0.0
    s._last_submit_ts = 0.0
    s._gate_open = False
    # 区间账本四件套（12-03 落库的 flush 消费水位推进所需；本夹具绕过
    # __init__，新属性在此补位）
    s._consumed_abs_hi = 0
    s._ledger_pending_ed = 0   # 12-10 漏话根修：水位只由已投递 definite 区间推进
    s._pcm_dropped = 0
    s._pcm_ring = []
    s._vad_is_user = None
    s._held_tts = []
    s._log_stuck_if_any = lambda: None
    s._emit_to_instance = lambda *a, **kw: None
    return s


def _hub_with(session) -> WebVoiceHub:
    hub = WebVoiceHub()
    hub._session = session
    return hub


@pytest.fixture(autouse=True)
def _speaker_on(monkeypatch):
    monkeypatch.setattr(vo, "is_tts_enabled", lambda iid=None: True)
    monkeypatch.setattr(wv, "is_tts_active", lambda iid=None: False)


# ── 链2：播放中短回声碎片严格档 ──────────────────────────────────


def test_short_echo_fragment_dropped_during_live_tts(monkeypatch):
    """「地点」类（短+与刚播文案重合）在播放中直接丢，不再停播/注入。"""
    monkeypatch.setattr(wv, "is_tts_active", lambda iid=None: True)
    s = _session()
    assert s._echo_gate_blocks("地点") is True
    assert s._last_echo_gate_text == "地点"   # 熔断基准留下（增量碎片续杀）


def test_short_fragment_passes_when_speaker_matched(monkeypatch):
    """已确认本人不吃严格档：中覆盖（0.35-0.6）短引述照常过闸。"""
    monkeypatch.setattr(wv, "is_tts_active", lambda iid=None: True)
    s = _session()
    s._voiceprint_matched = True
    # 「去地点吗」4 字 2 字命中窗 → coverage≈0.5：严格档（≥0.35）与旧线（0.6）之间
    assert s._echo_gate_blocks("去地点吗") is False


def test_short_fragment_passes_after_playback_ends(monkeypatch):
    """停播后（live=False）短碎片不吃严格档——只高重合长句走旧 0.6 线。"""
    s = _session(live=False)
    assert s._echo_gate_blocks("地点") is False


def test_long_different_sentence_passes_during_live_tts(monkeypatch):
    """真人长插话（重合≈0）播放中照常过闸——打断通道不收窄。"""
    monkeypatch.setattr(wv, "is_tts_active", lambda iid=None: True)
    s = _session()
    assert s._echo_gate_blocks("你别念了我想问个问题") is False


# ── 链3：flush 前缀去稀释 ────────────────────────────────────────


def test_flush_gate_runs_before_speaker_prefix(monkeypatch):
    """「未知说话人：地点」不再靠前缀稀释钻闸注入假事件。"""
    monkeypatch.setattr(wv, "is_tts_active", lambda iid=None: True)
    s = _session("地点")
    emitted: list = []
    s._emit_to_instance = lambda *a, **kw: emitted.append(kw)
    WebVoiceSession._flush_pending(s, force=True)
    assert emitted == []
    assert s._last_flush_at > 0


def test_flush_passes_real_text(monkeypatch):
    """真人话 flush 照常注入（闸不误伤正常提交）。"""
    s = _session("帮我看看明天天气")
    emitted: list = []
    s._emit_to_instance = lambda *a, **kw: emitted.append(kw)
    WebVoiceSession._flush_pending(s, force=True)
    assert len(emitted) == 1


# ── 链1：作废水位确认制 ──────────────────────────────────────────


def test_confirm_watermark_raises_to_utterance_open():
    """首个确认句把水位抬到本轮开口时刻；单调不回退。"""
    s = _session()
    s._vad_speech_started_at = 1000.0
    s._void_reply_ts = 940.0
    s._confirm_void_watermark()
    assert s._void_reply_ts == 1000.0
    s._confirm_void_watermark()
    assert s._void_reply_ts == 1000.0


def test_confirm_without_open_uses_now():
    """VAD 漏开口但 definite 到了（真人话实锤）：抬到确认时刻。"""
    s = _session()
    s._vad_speech_started_at = 0.0
    before = time.time()
    s._confirm_void_watermark()
    assert s._void_reply_ts >= before


def test_fresh_reply_survives_deferred_watermark(monkeypatch):
    """开口不再抬水位：armed 晚于开口的段确认句过后到达仍放行
    （20:54 seq=0-10 整条 stale 静音的回归锁）。"""
    s = _session()
    t_open = time.time() - 8
    s._vad_speech_started_at = t_open
    s._void_reply_ts = t_open - 60
    s._last_vad_speech_at = time.time() - 10   # 无近因真声 → 不扣住
    sent: list = []
    s._push_tts_send = lambda wav, text, seq=-1: sent.append(text) or True
    hub = _hub_with(s)
    s._confirm_void_watermark()
    assert hub.push_tts_audio("iid-w", b"w", "新回复第一段", 1, 0.0, t_open + 2) is True
    assert sent == ["新回复第一段"]


def test_old_tail_voided_once_confirmed(monkeypatch):
    """开口前 armed 的旧尾巴在首个确认句后全部作废（打断语义保持）。"""
    s = _session()
    t_open = time.time() - 8
    s._vad_speech_started_at = t_open
    s._void_reply_ts = t_open - 60
    s._last_vad_speech_at = time.time() - 10
    sent: list = []
    s._push_tts_send = lambda wav, text, seq=-1: sent.append(text) or True
    hub = _hub_with(s)
    # 确认句未到：水位未抬，先到先播（历史行为）
    assert hub.push_tts_audio("iid-w", b"w", "开口前的旧尾巴", 1, 0.0, t_open - 10) is True
    s._confirm_void_watermark()
    assert hub.push_tts_audio("iid-w", b"w", "开口前的旧尾巴二", 2, 0.0, t_open - 10) is False
    assert sent == ["开口前的旧尾巴"]


def test_held_release_drops_stale_after_confirm(monkeypatch):
    """扣住段补播前按 reply_ts 复查：水位确认后抬升的旧尾巴不漏网。"""
    s = _session()
    t_open = time.time() - 8
    s._vad_speech_started_at = t_open
    s._void_reply_ts = t_open - 60
    s._last_vad_speech_at = time.time()   # 正在说话 → 扣住
    s._gate_open = True
    s._vad_is_user = None
    sent: list = []
    s._push_tts_send = lambda wav, text, seq=-1: sent.append(text) or True
    hub = _hub_with(s)
    assert hub.push_tts_audio("iid-w", b"w", "扣住的旧尾巴", 1, 0.0, t_open - 10) is False
    assert len(s._held_tts) == 1
    s._confirm_void_watermark()
    assert s._release_held_tts() == 0
    assert sent == []
    # armed 晚于开口的新回复段补播不受影响
    assert hub.push_tts_audio("iid-w", b"w", "扣住的新回复", 2, 0.0, t_open + 2) is False
    assert s._release_held_tts() == 1
    assert sent == ["扣住的新回复"]


# ── 链4：壳串播队列播完点（打断不生效死区根修，21:44 实证）──────


def test_shell_queue_accumulates_play_end(monkeypatch):
    """排队串播模型：两段 30s 音频连发，播完点≈+31s/+62s 累计而非各+31s。"""
    monkeypatch.setattr(wv, "is_tts_active", lambda iid=None: False)
    s = _session(live=False)   # 发送窗/标记全过期，只靠队列估计
    s._last_tts_sent_at = time.time() - 60   # 发送窗（9s）早已过期
    s._note_shell_queue_segment(30.0)
    end1 = s._shell_queue_end_at
    s._note_shell_queue_segment(30.0)
    end2 = s._shell_queue_end_at
    assert 29.0 < end1 - time.time() <= 32.0
    assert 59.0 < end2 - time.time() <= 64.0   # 第二段从第一段播完后起算
    assert s._tts_echo_suspect() is True       # 队列尾段=仍在播
    s._shell_queue_end_at = time.time() - 1    # 队列播完
    assert s._tts_echo_suspect() is False


def test_echo_gate_examines_coverage_during_queue_tail(monkeypatch):
    """播放尾段死区消除：回声闸对碎片执行覆盖率检查（21:44 实证此前静默放行）。"""
    monkeypatch.setattr(wv, "is_tts_active", lambda iid=None: False)
    s = _session(live=False)
    s._last_tts_sent_at = time.time() - 60
    s._note_shell_queue_segment(30.0)          # 队列播完点在未来
    # 短碎片+高重合：严格档执行并丢（证明闸真的跑了，而非静默 return False）
    assert s._echo_gate_blocks("地点") is True
    # 真人长插话：照常过闸
    assert s._echo_gate_blocks("你别念了我想问个问题") is False


def test_queue_end_resets_for_new_reply(monkeypatch):
    """新回复（旧队列早已播完）：播完点从当前时刻重新累计，不拖旧账。"""
    s = _session()
    s._shell_queue_end_at = time.time() - 500
    est = s._note_shell_queue_segment(5.0)
    assert 5.0 <= est - time.time() <= 7.0
    assert s._shell_queue_end_at == est


# ── 链5：关键词哨兵×常规 flush 同句双投递防线（22:49 双气泡实证）──────


def test_flush_skips_when_silent_wake_already_delivered(monkeypatch):
    """本句刚被静默唤醒汇总投递过 → 常规 flush 跳过（页面上不再冒双气泡）。"""
    s = _session("OK，贝塔，我想测试一下整体的打断")
    s._last_silent_trigger = (
        silent.norm_text("未知说话人：OK，贝塔，我想测试一下整体的打断"), time.time(),
    )
    emitted: list = []
    s._emit_to_instance = lambda *a, **kw: emitted.append(kw)
    WebVoiceSession._flush_pending(s, force=True)
    assert emitted == []


def test_flush_normal_repeats_not_blocked(monkeypatch):
    """普通重复句（无静默唤醒参与）不受防线影响——照常投递。"""
    s = _session("帮我看看明天天气")
    emitted: list = []
    s._emit_to_instance = lambda *a, **kw: emitted.append(kw)
    WebVoiceSession._flush_pending(s, force=True)
    assert len(emitted) == 1


def test_silent_flush_skips_when_trigger_already_flushed():
    """触发句刚被常规管线投递过 → 汇总不再重复发（唤醒使命已达成）。"""
    s = _session()
    s._silent_buf = []
    s._silent_persist = False
    s._silent_intr_pending = None
    ended: list = []
    s.end_silent_period = lambda trigger="": ended.append(trigger)
    s._last_flush_emit_norm = (
        silent.norm_text("未知说话人：OK，贝塔，我想测试一下整体的打断"), time.time(),
    )
    emitted: list = []
    s._emit_to_instance = lambda *a, **kw: emitted.append(kw)
    WebVoiceSession._silent_flush(s, "未知说话人：OK，贝塔，我想测试一下整体的打断")
    assert emitted == []              # 汇总不重复发
    assert len(ended) == 1            # 但退静默照常执行
