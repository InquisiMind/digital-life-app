"""门关窗环账补喂（2026-12-26 浩普「打断光掐头」根修）契约测试。

背景（2026-12-26 实测）：小满播报 TTS 时用户插话打断，转写「光掐头」——
每句开头那一小截被吃掉、句尾正常。时序：播报期声学门把麦克风帧按住
（Silero 认不出 AEC 残声 / 播报期能量第二票说"不够响"），8s 余晖一过期
门就关；用户此刻开口，句头帧全被按住、只进 400ms 预滚（流在位档
PREROLL_B），超出部分被预滚容量当场滚掉。等声音终于过线门才开：预滚只
喂出最后 400ms，句尾照常活喂——掐头不掐尾。音频本体还在 120s 环里，但
环账回放只服务「流缺位重开」（_closed_onset_ring_pos 锚路），流在位的
门关窗此前没有任何补喂口。

契约：
  A1 门开瞬间：门关窗被按住的音频从环账一次补喂（走补送口），跨度起点=
     当前云流已拿到的最新环字节位（_stream_fed_hi_abs）——没进过这条流的
     才补，零双送。
  A2 补喂跨度止于触发门开的那一帧之前——它随后走活喂，带上它=双送。
  A3 跨度以内含预滚内容：补喂即清预滚，不双喂。
  A4 跨度有上限（GATE_BACKFILL_B，缺省 3s）：门关窗可能几分钟长，全补=
     把静音灌回去白烧计费；上限只截头不截尾（句头在跨度末端）。
  A5 补喂关（ASR_GATE_BACKFILL_B=0）= 精确旧行为（只补 400ms 预滚）。
  A6 门关窗 ≤ 预滚容量：老路（预滚补喂），字节行为不变。
  A7 重开回放后已喂水位重记（喂到环尾）——随后门关窗的补喂不重灌旧回放段。
"""
from __future__ import annotations

import threading
import time
from unittest.mock import patch

import pytest

import infrastructure.perception.web_voice as web_voice
from infrastructure.perception.config import PerceptionConfig
from infrastructure.perception.web_voice import WebVoiceSession

from tests.test_voice_lazy_stream import (
    _FakeCloud,
    _FakeVAD,
    _make_session,
    _wait_idle,
)

FRAME = 1280          # 40ms × 32B/ms
PREROLL_FRAMES = 10   # PREROLL_B=12800 / FRAME


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "infrastructure.config.get_project_root", lambda: tmp_path, raising=False
    )
    web_voice._project_root_for_test = tmp_path  # noqa: SL001 防御性
    return PerceptionConfig(
        enabled=True,
        asr_provider="glm",
        stream_asr_provider="volc_sauc",
    )


def _open_stream(session: WebVoiceSession, vad: _FakeVAD, log: list,
                 frames: int = 20, tag: bytes = b"\x11") -> None:
    """用户先说话把云流开起来（对话态，流在位基准）。"""
    with patch.object(session, "_new_cloud_stream", return_value=_FakeCloud(log)):
        vad.speech = True
        for _ in range(frames):
            session.feed_pcm(tag * FRAME)
        assert _wait_idle(session)
        assert session._stream is not None


def _gate_closed_speech(session: WebVoiceSession, vad: _FakeVAD,
                        frames: int, tag: bytes) -> None:
    """门关窗里的"用户开口"：声学门判没人声（vad=False）+ 余晖早已过期
    （播报期 AEC 残声/第二票压制的形状）——帧被按住、只进预滚。"""
    vad.speech = False
    session._last_vad_speech_at = time.time() - 60.0   # 8s 余晖过期
    for _ in range(frames):
        session.feed_pcm(tag * FRAME)


def _live_feeds(log: list) -> list[bytes]:
    return [e[1] for e in log if e[0] == "feed"]


def test_barge_head_recovered_from_ring_after_long_gate_closed(cfg):
    """A1+A2+A3：门关窗 >400ms，句头经环账补喂零丢失；触发帧不双送。"""
    session = _make_session(cfg, [])
    session._doubao_ready = True
    session.start()
    vad = _FakeVAD()
    session._vad = vad
    log: list = []
    _open_stream(session, vad, log)

    # 门关窗 1.2s（30 帧 > 10 帧预滚容量）：旧实现只活 10 帧
    _gate_closed_speech(session, vad, 30, b"\x33")
    assert session._gate_open is False
    assert len(session._preroll) == PREROLL_FRAMES * FRAME   # 预滚容量滚掉句头
    fed_before = b"".join(_live_feeds(log))
    assert fed_before.count(b"\x33" * FRAME) == 0            # 门关期零帧上云（旧行为形状）

    # 声音终于过线 → 门开 → 环账补喂把被按住的句头接上
    vad.speech = True
    session.feed_pcm(b"\x44" * FRAME)   # 触发门开的帧（随后活喂）
    for _ in range(9):
        session.feed_pcm(b"\x44" * FRAME)

    fed = b"".join(_live_feeds(log))
    # A1：门关窗 30 帧句头全部上云（环还在，补喂接上）
    assert fed.count(b"\x33" * FRAME) == 30
    # A2：触发帧恰好一次（补喂止于它之前，活喂只送一次）
    assert fed.count(b"\x44" * FRAME) == 10
    # A3：预滚已清、内容含在补喂跨度里（无第二次 preroll_fed 形状）
    assert session._preroll == bytearray()
    # 顺序：补喂（句头）在活喂（触发帧）之前——时间轴不断
    blob = b"".join(_live_feeds(log))
    assert blob.index(b"\x33" * FRAME) < blob.index(b"\x44" * FRAME)


def test_backfill_capped_keeps_tail_not_head(cfg, monkeypatch):
    """A4：上限只截头不截尾——门关窗超出 GATE_BACKFILL_B 时，保留的是靠近
    门开时刻的部分（句头在跨度末端，正是要救的那段）。"""
    monkeypatch.setenv("ASR_GATE_BACKFILL_B", str(10 * FRAME))   # 10 帧上限
    session = _make_session(cfg, [])
    session._doubao_ready = True
    session.start()
    vad = _FakeVAD()
    session._vad = vad
    log: list = []
    _open_stream(session, vad, log)

    _gate_closed_speech(session, vad, 30, b"\x33")   # 30 帧 > 10 帧上限
    vad.speech = True
    session.feed_pcm(b"\x44" * FRAME)

    fed = b"".join(_live_feeds(log))
    assert fed.count(b"\x33" * FRAME) == 10   # 只补最近 10 帧（触发帧前的那段）
    assert fed.count(b"\x44" * FRAME) == 1


def test_backfill_disabled_is_exact_old_behavior(cfg, monkeypatch):
    """A5：ASR_GATE_BACKFILL_B=0 → 只补 400ms 预滚，与旧实现逐字节一致。"""
    monkeypatch.setenv("ASR_GATE_BACKFILL_B", "0")
    session = _make_session(cfg, [])
    session._doubao_ready = True
    session.start()
    vad = _FakeVAD()
    session._vad = vad
    log: list = []
    _open_stream(session, vad, log)

    _gate_closed_speech(session, vad, 30, b"\x33")
    vad.speech = True
    session.feed_pcm(b"\x44" * FRAME)

    fed = b"".join(_live_feeds(log))
    # 旧行为：只有预滚里活下来的最后 10 帧 + 触发帧
    assert fed.count(b"\x33" * FRAME) == PREROLL_FRAMES
    assert fed.count(b"\x44" * FRAME) == 1


def test_short_gate_closed_still_uses_preroll_path(cfg):
    """A6：门关窗 ≤ 预滚容量走老路（预滚补喂），字节行为不变。"""
    session = _make_session(cfg, [])
    session._doubao_ready = True
    session.start()
    vad = _FakeVAD()
    session._vad = vad
    log: list = []
    _open_stream(session, vad, log)

    _gate_closed_speech(session, vad, 4, b"\x33")   # 4 帧 < 10 帧容量
    assert session._stream_fed_hi_abs is not None
    hi_before = session._stream_fed_hi_abs
    vad.speech = True
    session.feed_pcm(b"\x44" * FRAME)

    # 没有回放口大包（跨度没超过预滚 → 走 preroll_fed 老路）：补到的就是
    # 4 帧句头 + 触发帧，与旧行为一致
    fed = b"".join(_live_feeds(log))
    assert fed.count(b"\x33" * FRAME) == 4
    assert fed.count(b"\x44" * FRAME) == 1
    assert session._stream_fed_hi_abs == hi_before + 4 * FRAME + FRAME


def test_reopen_replays_set_watermark_no_double_replay(cfg):
    """A7：重开回放喂到环尾后水位重记——随后门关窗的补喂只补新按住的帧，
    不把刚回放过的段再送一遍。"""
    session = _make_session(cfg, [])
    session._doubao_ready = True
    session.start()
    vad = _FakeVAD()
    session._vad = vad
    log: list = []
    _open_stream(session, vad, log, frames=10, tag=b"\xaa")

    session._idle_close_stream()
    assert session._stream is None and session._stream_fed_hi_abs is None
    vad.speech = False
    session._last_vad_speech_at = time.time() - 60.0
    for _ in range(5):
        session.feed_pcm(b"\x00" * FRAME)

    gate = threading.Event()

    class _Gated(_FakeCloud):
        def start(self) -> bool:
            gate.wait(timeout=3.0)
            return super().start()

    with patch.object(session, "_new_cloud_stream", return_value=_Gated(log)):
        vad.speech = True
        session.feed_pcm(b"\xbb" * FRAME)   # 断流期人声锚
        assert session._closed_onset_ring_pos is not None
        gate.set()                          # 放行重开握手：环账回放
        assert _wait_idle(session)
        assert session._stream_fed_hi_abs == session._pcm_dropped + len(session._pcm_ring)

        # 重开后门关窗 2 帧（新按住的帧）→ 门开：补喂只含这 2 帧
        _gate_closed_speech(session, vad, 2, b"\x33")
        n_feeds_before = len(_live_feeds(log))
        vad.speech = True
        session.feed_pcm(b"\x44" * FRAME)
        new_feeds = _live_feeds(log)[n_feeds_before:]
        assert b"\x33" * FRAME * 2 in b"".join(new_feeds)
        assert b"\xbb" * FRAME not in b"".join(new_feeds)   # 旧回放段不重灌


def test_kws_inplace_replay_advances_watermark(cfg):
    """就地回放（_kws_replay_now）喂到触发帧之前——水位跟上，随后的门开补喂
    不会把刚补喂的回看段再送一遍。"""
    session = _make_session(cfg, [])
    session._doubao_ready = True
    session.start()
    vad = _FakeVAD()
    session._vad = vad
    log: list = []
    _open_stream(session, vad, log)

    # 门关窗 3 帧（流还在，帧进预滚）→ 命中就地回放（onset 覆盖预滚跨度）
    _gate_closed_speech(session, vad, 3, b"\x33")
    onset = session._pcm_dropped + len(session._pcm_ring) - 6 * FRAME
    end_b = len(session._pcm_ring) - FRAME   # 命中帧 1 帧（cur_len=FRAME）
    session._kws_replay_now(onset, FRAME)
    assert session._stream_fed_hi_abs == session._pcm_dropped + end_b
    assert session._preroll == bytearray()   # 回看段覆盖预滚，已清
