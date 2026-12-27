"""抢话抑制+回复作废契约（2026-11-09 zhp 需求 1+2 定稿）。

需求1：用户抢话期间 agent TTS 一律不出声（文字产出不受限）。
需求2：从用户话提交起正常播放；提交前未被提交的增量内容标记为打断、
      随该次提交带出（interrupted_agent_text）；旧回复尾巴（回复起点早于
      提交）作废——t0 水位拦不住流式尾巴（17:08 实证"就没插话"打断后
      1s 继续播）。

生效条件拍板：抢话=有声音就算（VAD 门开+声纹非明确旁人），不等 ASR 出字。
"""
from __future__ import annotations

import sys
import time
from unittest.mock import MagicMock

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="抢话闸音频时长链在 Windows 音频栈下行为未验证（v0.2 原生语音接线后回补）",
)

from infrastructure.perception import voice_output as vo
from infrastructure.perception.web_voice import WebVoiceHub, WebVoiceSession


class _GateSession(WebVoiceSession):
    """最小会话替身：不跑真实感知链，只开门/定声纹/记水位。"""

    def __init__(self):
        self.instance_id = "iid-h"
        self._gate_open = False
        self._vad_is_user = None
        self._vad_speech_started_at = 0.0
        self._last_vad_speech_at = 0.0   # B 修：真人声近因锚（残烟判据）
        self._held_tts: list[tuple] = []   # B 修：扣住待放队列
        self._interrupted_agent_text = []
        self._last_submit_ts = 0.0
        self._void_reply_ts = 0.0
        self._last_agent_spoke_at = 0.0   # a66b372 播完锚：TTS 播完/打断时刻只前进
        self._pushed: list[tuple] = []

    def push_tts_audio(self, wav_bytes, text, seq=-1):   # noqa: A002
        self._pushed.append((text, seq))
        return True


@pytest.fixture(autouse=True)
def _speaker_on(monkeypatch):
    """喇叭开关桩：收货判定第①道（真实配置读盘）不拦测试。"""
    monkeypatch.setattr(vo, "is_tts_enabled", lambda iid=None: True)


def _hub_with(session) -> WebVoiceHub:
    hub = WebVoiceHub()
    hub._session = session
    return hub


def test_user_speaking_holds_tts_and_records_text():
    """需求1 + B 修去抖：真人声抢话扣住待放；窗口残烟放行。

    B 修（2026-11-10 zhp"迟放好过吞"）：窗口判定后还要看近 1.5s 有无真
    人声帧（_last_vad_speech_at）——单帧误报把窗口开着但无下文=残烟，
    直接放行，不再"扣住即永久吞"（11:23:59 实证整条回复扣死）。

    保序铁律（2026-12-05，22:49:44 实锤 seq=6 插队已押的 3/4/5）：押有段=
    出口冻结，后到段一律排队尾——残烟散了也不插队，只有队列清空后残烟
    放行才生效。此前本测试仍按"押段后残烟即放行"断言，自那次改动起常红。
    """
    s = _GateSession()
    hub = _hub_with(s)
    # 真人声抢话：门开+声纹本人+本轮未提交+近 1.5s 有真人声帧
    s._gate_open = True
    s._vad_is_user = True
    s._vad_speech_started_at = time.time()
    s._last_vad_speech_at = time.time()
    assert hub.push_tts_audio("iid-h", b"w", "被扣的话", 1, 0.0) is False
    assert s._pushed == []            # 不出声
    assert s.drain_interrupted_tts() == "被扣的话"   # 文本进打断记账
    assert s._held_tts and s._held_tts[0][1] == "被扣的话"   # 扣住待放（非吞）
    # 保序铁律：押有段期间，残烟已散的后到段照旧排队尾（不插队）
    s._last_vad_speech_at = time.time() - 5
    assert hub.push_tts_audio("iid-h", b"w", "排队尾", 2, 0.0) is False
    assert [h[1] for h in s._held_tts] == ["被扣的话", "排队尾"]
    assert s.drain_interrupted_tts() == ""   # 残烟期（近 1.5s 无真人声帧）不记打断文本
    # 队列清空（补播之后）→ 窗口残烟：门还开着但 2s+ 无真人声帧 → 放行
    s.drain_held_tts()
    assert hub.push_tts_audio("iid-h", b"w", "残烟放行", 3, 0.0) is True
    # 提交即关窗（17:58 错位根修）：flush 封口后，余晖期门虽开、段照放
    s._vad_speech_started_at = 0.0
    s.note_submit()
    assert hub.push_tts_audio("iid-h", b"w", "提交后的新回应首句", 15, 0.0) is True
    # 旁人说话（声纹明确 False）：不扣
    s._vad_is_user = False
    s._vad_speech_started_at = time.time()
    s._last_vad_speech_at = time.time()
    assert hub.push_tts_audio("iid-h", b"w", "旁人时不扣", 2, 0.0) is True
    assert s.drain_interrupted_tts() == ""
    # 判不了（None）：按用户算（保守扣）——"有声音就算"
    s._vad_is_user = None
    assert hub.push_tts_audio("iid-h", b"w", "判不了也扣", 3, 0.0) is False
    assert s.drain_interrupted_tts() == "判不了也扣"


def test_held_tts_released_in_order_after_silence():
    """B 修补播出口：扣住的段在 2s 无真人声后按序补播（迟放好过吞）。"""
    s = _GateSession()
    hub = _hub_with(s)
    s._gate_open = True
    s._vad_is_user = True
    s._vad_speech_started_at = time.time()
    s._last_vad_speech_at = time.time()
    hub.push_tts_audio("iid-h", b"w", "第一段", 1, 0.0)
    hub.push_tts_audio("iid-h", b"w", "第二段", 2, 0.0)
    assert len(s._held_tts) == 2
    n = s._release_held_tts()   # feed_pcm 检测 2s 无真声时触发
    assert n == 2
    assert [p[0] for p in s._pushed] == ["第一段", "第二段"]   # 按扣住顺序原样下发


def test_submit_releases_and_voids_stale_reply_tail():
    """需求2 + "整段未播"根修：作废分界=用户开口时刻，不是提交时刻。

    打断唤醒的新回复 armed 于提交之前（打断即唤醒、提交要等成句）——
    按提交算水位会把整条新回复误当旧尾巴拦光（18:0x 实证"下一段整段
    未播放"）。开口前 armed=旧尾巴作废；开口后 armed=新回复放行。
    """
    s = _GateSession()
    hub = _hub_with(s)
    s._gate_open = False
    # 模拟本轮开口（VAD 人声起点刷新水位）
    origin = time.time() - 20
    s._vad_speech_started_at = origin
    s._void_reply_ts = origin
    # 旧回复（开口前 armed）：提交后才交付也作废
    assert hub.push_tts_audio("iid-h", b"w", "旧尾巴", 4, time.time(), origin - 30) is False
    assert s._pushed == []
    # 打断唤醒的新回复：armed 于开口之后、提交之前（本次根修的放行路径）。
    # 语音提交=flush（封口清 started_at），不动作废水位
    s._vad_speech_started_at = 0.0
    assert hub.push_tts_audio("iid-h", b"w", "打断唤醒的新回应", 5, time.time(), origin + 1) is True
    assert s._pushed and s._pushed[-1][0] == "打断唤醒的新回应"
    # 打字提交也刷新水位（无声学开口）：其后 armed 放行、此前 armed 作废
    old_ts = time.time() - 5
    s.note_submit()
    assert hub.push_tts_audio("iid-h", b"w", "打字前的尾巴", 6, time.time(), old_ts) is False
    assert hub.push_tts_audio("iid-h", b"w", "打字后的回应", 7, time.time(), time.time()) is True
    # 无 reply_ts 的独立段（0）：不吃作废水位，正常播
    assert hub.push_tts_audio("iid-h", b"w", "独立段", 8, 0.0, 0.0) is True


def test_mark_reply_start_then_speak_carries_reply_ts(monkeypatch):
    """armed 标记 → speak 入队的段携带回复起点（跨线程裁决材料）。"""
    captured: list[tuple] = []
    monkeypatch.setattr(vo, "is_tts_enabled", lambda iid=None: True)
    monkeypatch.setattr(vo, "_ensure_player", lambda: None)
    monkeypatch.setattr(vo, "_write_tts_marker", lambda: None)
    monkeypatch.setattr(vo, "get_tts_voice", lambda iid: "doubao:x")
    monkeypatch.setattr(vo._tts_queue, "put", lambda item: captured.append(item))
    vo.mark_agent_reply_start()
    first = vo._cur_reply_ts
    vo.speak("你好。", voice="doubao:x", instance_id="iid-h")
    vo.mark_agent_reply_start()
    vo.speak("第二条回复。", voice="doubao:x", instance_id="iid-h")
    # 队列元组 7 元（aa4a132 起末位=section_id 会话 ID，reply_ts 倒数第二）
    assert captured and captured[0][-2] == first
    assert captured[-1][-2] > first   # 新 armed 起点更晚
    assert vo._tts_dequeue_ready.is_set()   # 入队即唤醒合成线程（它们不持锁等队列）


def test_send_outbox_preserves_order(monkeypatch):
    """发送端保序：乱序完成也按 seq 串行交付（18:47 吞段根治）。

    18:47 实证：短句先合成完先到，master 锚定即播、真第一句晚到被当
    重复静默丢弃（seq=0/1 无日志凭空消失）——发出去的收不回，顺序必须
    在发送端保证：只发"没有更小 seq 在飞"的最小段。B4 起 outbox 是
    per-seq 分片队列（首片带元数据），整段模式=队列里只有一个整段项。
    """
    sent: list[int] = []
    monkeypatch.setattr(vo, "_send_web_tts",
                        lambda audio, text, iid="", seq=-1, t0=0.0, reply_ts=0.0:
                        sent.append(seq))
    with vo._send_outbox_lock:
        vo._send_outbox.clear()
        vo._send_inflight.clear()
        vo._synth_active.clear()
    # 模拟 speak 分配 0,1,2（分配即登记在飞），三段都被合成线程取走
    vo._outbox_assign([0, 1, 2])
    with vo._send_outbox_lock:
        vo._synth_active.update({0, 1, 2})
    # 短句 seq=2 先合成完（seq 0/1 还在合成中=在飞）
    with vo._send_outbox_lock:
        vo._synth_active.discard(2)           # 投完 outbox 才摘「正在合成」
    vo._outbox_put(2, b"w", "第三句", "iid", 0.0, 0.0)
    vo._drain_outbox()
    assert sent == []            # 有更小 seq 在飞：等它（不乱序抢播）
    assert 2 in vo._send_outbox and vo._send_outbox[2]
    # seq=0 完成：此刻 0 是顺序上的下一段 → 0 先发，1 未完成仍等
    with vo._send_outbox_lock:
        vo._synth_active.discard(0)
    vo._outbox_put(0, b"w", "第一句", "iid", 0.0, 0.0)
    vo._drain_outbox()
    assert sent == [0]
    # seq=1 完成：1、2 依次放行——真第一句必然最先交付
    with vo._send_outbox_lock:
        vo._synth_active.discard(1)
    vo._outbox_put(1, b"w", "第二句", "iid", 0.0, 0.0)
    vo._drain_outbox()
    assert sent == [0, 1, 2]
    assert all(not d for d in vo._send_outbox.values()) and vo._send_inflight == set()
    assert not vo._synth_active


def test_send_outbox_failure_skip_and_next_round(monkeypatch):
    """合成失败段占位越过；下一轮回复（更大 seq）不受残留影响。"""
    sent: list[int] = []
    monkeypatch.setattr(vo, "_send_web_tts",
                        lambda audio, text, iid="", seq=-1, t0=0.0, reply_ts=0.0:
                        sent.append(seq))
    with vo._send_outbox_lock:
        vo._send_outbox.clear()
        vo._send_inflight.clear()
        vo._synth_active.clear()
    vo._outbox_assign([5, 6, 7])
    with vo._send_outbox_lock:
        vo._synth_active.update({5, 6, 7})     # 三段都在合成线程手里
    vo._outbox_skip(5)           # seq=5 合成失败：占位
    vo._outbox_skip(6)
    vo._drain_outbox()
    assert sent == []            # 7 还在合成：全等
    with vo._send_outbox_lock:
        vo._synth_active.discard(7)
    vo._outbox_put(7, b"w", "第七句", "iid", 0.0, 0.0)
    vo._drain_outbox()
    assert sent == [7]           # 5/6 以 skip 越过，7 正常交付
    assert all(not d for d in vo._send_outbox.values()) and vo._send_inflight == set()


def test_master_session_push_is_passthrough(monkeypatch):
    """master 收货直推（排序已退役）：到达即下发，无缓冲无静默丢弃。"""
    s = object.__new__(WebVoiceSession)
    sent: list[int] = []
    s._push_tts_send = lambda wav, text, seq=-1: sent.append(seq) or True
    push = WebVoiceSession.push_tts_audio.__get__(s)
    push(b"w", "第三句", 2)
    push(b"w", "真第一句", 0)    # 乱序到达也直推（保序在发送端完成）
    assert sent == [2, 0]


def test_playback_stopped_at_freshness(monkeypatch):
    """打断位置记账：30s 内随提交带出；过期（打断后没成句提交）丢弃不污染。"""
    s = _GateSession()
    s.note_playback_stopped_at(4, "正在说的这句")
    got = s.drain_playback_stopped_at()
    assert got == (4, "正在说的这句")
    assert s.drain_playback_stopped_at() is None   # 一次性消费
    # 过期：手动把记账时刻拨回 40s 前 → 不带出
    s.note_playback_stopped_at(5, "陈旧位置")
    s._playback_stopped_at = (5, "陈旧位置", time.time() - 40)
    assert s.drain_playback_stopped_at() is None


def test_playback_stopped_at_same_seq_is_idempotent(monkeypatch):
    """同段号重复上行只记一次（2026-12-25 自动静默不触发根治）：壳端视频
    背景音连发 stop_tts，旧段号被反复冒充上行——每条都把「他说完了」锚往后
    推，自动静默 90s 永远凑不满（21:44-21:51 三十多条 seq=68 实锤）。段号
    全局单调（voice_output._next_seq，续播也发新号），同号重复=壳旧账不是
    第二次真打断，丢弃不推锚；新段号照常入账。"""
    s = object.__new__(WebVoiceSession)
    s._last_agent_spoke_at = 0.0
    s.note_playback_stopped_at(68, "播完的旧段")
    first_anchor = s._last_agent_spoke_at
    assert s.drain_playback_stopped_at() == (68, "播完的旧段")
    assert s.drain_playback_stopped_at() is None
    time.sleep(0.05)   # 墙钟走一格（时钟粒度，同 test_interrupt_sets_voice_end_anchor_to_now 注）
    s.note_playback_stopped_at(68, "播完的旧段")   # 同号重复（提交带出后也不复活）
    assert s.drain_playback_stopped_at() is None   # 不再入账
    assert s._last_agent_spoke_at == first_anchor  # 「他说完了」锚不被拖后
    s.note_playback_stopped_at(69, "新一段真被打断")   # 新段号照常
    assert s.drain_playback_stopped_at()[0] == 69
    assert s._last_agent_spoke_at > first_anchor


def test_silent_period_defers_interrupt_materials(monkeypatch):
    """静默期暂存的打断材料随唤醒汇总事件带出（20:09 实锤静默吞材料的根修）。"""
    s = object.__new__(WebVoiceSession)
    s._ledger_pending_ed = 0   # 12-10 漏话根修：_silent_flush 投出后水位转正所需
    s._consumed_abs_hi = 0
    s._silent_buf = [(time.time(), "李明：小满你在吗")]
    s._silent_persist = False
    s._silent_intr_pending = ("被扣的话", (9, "断在半句"), time.time())
    s.end_silent_period = lambda trigger="": None
    captured: dict = {}
    s._emit_to_instance = lambda *a, **kw: captured.update(kw) or None
    s.debug_log = lambda *a, **kw: None

    WebVoiceSession._silent_flush(s, "李明：小满你在吗")
    assert captured.get("interrupted_agent_text") == "被扣的话"
    assert captured.get("playback_stopped_at") == (9, "断在半句")
    assert s._silent_intr_pending is None   # 一次性消费

    # 过期暂存（>120s）：丢弃不污染
    s._silent_intr_pending = ("很旧的话", None, time.time() - 200)
    captured.clear()
    s._silent_buf = [(time.time(), "李明：小满你在吗")]
    WebVoiceSession._silent_flush(s, "李明：小满你在吗")
    assert captured.get("interrupted_agent_text") is None


# ─────── 2026-11-30 补播竞态守卫：输入未收口不放行 ───────


class _FakeBuf:
    def __init__(self, pending: bool):
        self._p = pending

    def pending_content(self) -> bool:
        return self._p


def _session_for_release_gate(*, pending: bool, partial_new_ago: float):
    s = _GateSession()
    s._buf = _FakeBuf(pending)
    s._last_partial_new_at = time.time() - partial_new_ago
    return s


def test_release_gate_blocks_while_asr_still_streaming():
    """ASR 1s 前还在吐新字 = 本轮输入未收口 → 不补播。"""
    s = _session_for_release_gate(pending=False, partial_new_ago=1.0)
    assert s._held_release_ready() is False


def test_release_gate_blocks_while_buffer_has_pending_definite():
    """缓冲有未消费定稿（确认已到但还没提交完）→ 不补播。"""
    s = _session_for_release_gate(pending=True, partial_new_ago=5.0)
    assert s._held_release_ready() is False


def test_release_gate_opens_when_input_settled():
    """ASR 停止吐字且缓冲已清 → 放行补播（迟放好过吞语义保持）。"""
    s = _session_for_release_gate(pending=False, partial_new_ago=5.0)
    assert s._held_release_ready() is True
