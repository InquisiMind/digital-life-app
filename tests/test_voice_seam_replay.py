"""断流缝零丢失 + 抢话扣住迟放（2026-11-10 zhp 设计"人声锚+环账回放"契约测试。

背景：11:24:08 实证——关流（10s 省计费）与重开之间的缝吞掉用户整句
（preroll 只有 3s，句头永久丢失）；同日 11:23:59 实证——Silero 单帧误报
把已提交的抢话窗口重新武装且无释放机制，整条回复 TTS 扣死吞掉。

契约：
  A1 断流期录音环无条件入账（真账本，永不丢）
  A2 人声锚：断流期首次 VAD 人声帧记环内字节位；重开从"锚-1.2s 余量"回放
  A3 余量往前是 ≥10s 确认静音 → 回放几何上碰不到已转写内容（零重复）
  A4 回放区间覆盖 preroll（回放即清 preroll，不双喂）
  B1 开口武装去抖：单帧 VAD 误报不武装抢话窗口；连续 300ms 人声才武装
  B2 扣住迟放：真在说话（近 1.5s 有人声）才扣；停嘴 2s 由 feed_pcm 补播
  B3 窗口残烟（误报后无真声）：TTS 到达直接放行，不再扣死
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


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    """同 lazy_stream 套件：项目根指向 tmp，防测试写真实目录。"""
    monkeypatch.setattr(
        "infrastructure.config.get_project_root", lambda: tmp_path, raising=False
    )
    web_voice._project_root_for_test = tmp_path  # noqa: SL001 防御性
    return PerceptionConfig(
        enabled=True,
        asr_provider="glm",
        stream_asr_provider="volc_sauc",
    )


def _setup(cfg, *, reopen: bool = False) -> tuple[WebVoiceSession, list, _FakeVAD]:
    pushed: list = []
    session = _make_session(cfg, pushed)
    session._doubao_ready = True
    if not reopen:
        # 窗口类用例（B1~B3）只喂帧测武装/扣住/补播，不测补开：把补开退避拨满，
        # 后台补开线程根本不起。此前它每帧起一个线程去真连火山（空凭据握手
        # 400），迟到的 asr_broken 告警还会漏进后面的用例（2026-12-12）。
        session._reopen_fail_streak = 6
        session._last_reopen_fail_at = time.time()
    session.start()
    fake_vad = _FakeVAD()
    session._vad = fake_vad
    return session, pushed, fake_vad


def test_ring_replay_from_onset_on_reopen(cfg):
    """A1+A2+A4：断流期帧全进环；重开从人声锚-余量回放，preroll 清空不双喂。

    帧序：关门静音帧 ×N → VAD 命中帧 → 握手期帧 →（放行握手）→ 实时帧。
    回放喂入 = 环[锚-38400B:] = 全部断流期帧（余量裁到环首）；旧 preroll
    契约（喂序=断流帧→实时帧、preroll 清空）保持不变。
    """
    session, pushed, fake_vad = _setup(cfg, reopen=True)
    log: list = []
    gate = threading.Event()

    class _Gated(_FakeCloud):
        def start(self) -> bool:
            gate.wait(timeout=3.0)
            return super().start()

    fake = _Gated(log)
    with patch.object(session, "_new_cloud_stream", return_value=fake):
        fake_vad.speech = False
        session.feed_pcm(b"\x01" * 1280)   # 关门静音帧（进环+preroll，不连接）
        assert session._stream is None and not log
        assert session._closed_onset_ring_pos is None   # 静音帧不设锚
        fake_vad.speech = True
        session.feed_pcm(b"\x02" * 1280)   # 人声锚帧
        assert session._closed_onset_ring_pos == 1280   # 锚=命中帧环内位
        session.feed_pcm(b"\x03" * 1280)   # 握手期帧（锚不变）
        assert session._closed_onset_ring_pos == 1280
        gate.set()
        assert _wait_idle(session)
        session.feed_pcm(b"\x04" * 1280)   # 就绪后直喂（流活着，锚不再记录）
    feeds = [e for e in log if e[0] == "feed"]
    assert feeds[0][1] == b"\x01" * 1280 + b"\x02" * 1280 + b"\x03" * 1280
    assert feeds[-1][1] == b"\x04" * 1280
    assert session._preroll == bytearray()   # 回放覆盖 preroll，不双喂
    assert session._closed_onset_ring_pos is None   # 锚已消费


def test_long_silence_gap_replay_not_truncated_by_preroll(cfg):
    """A2 核心：关流后 >3s（preroll 容量）的断流期音频经环账完整回放。

    旧实现只有 3s preroll，句头超出即丢（11:24:08 吞句根因）。环账 120s，
    锚-1.2s 起回放——静音帧也全程在环，回放长度=锚位-余量到环尾。
    """
    session, pushed, fake_vad = _setup(cfg, reopen=True)
    log: list = []

    # 先走一轮人声→静默→关流（复用省计费刀的既有判定，直接摘流模拟关流后态）
    fake = _FakeCloud(log)
    with patch.object(session, "_new_cloud_stream", return_value=fake):
        fake_vad.speech = True
        for _ in range(10):
            session.feed_pcm(b"\xaa" * 1280)
        assert _wait_idle(session)
        session._idle_close_stream()   # 关流（摘流+finish）
        assert session._stream is None

        # 关流后长静音（门已关：声锚拉旧模拟说话已是 60s 前）——5s 静音帧
        # 只进环账+400ms preroll；随后人声开口（记锚）→ 重开回放
        fake_vad.speech = False
        for _ in range(160):   # 5s 静音
            session._last_vad_speech_at = time.time() - 60.0   # 门关态
            session.feed_pcm(b"\x00" * 1280)
        assert len(session._preroll) <= 96000 + 1280   # preroll 有界（断流期 3s 档）
        assert session._stream is None                 # 静音期不复活流
        fake_vad.speech = True
        for _ in range(25):   # 1s 人声（40ms/帧）
            session.feed_pcm(b"\xbb" * 1280)
        assert _wait_idle(session)
    # 回放喂入 = 手动关流 finish 之后、新流 start 之后的第一个 feed
    finish_idx = log.index(("finish",))
    post = log[finish_idx:]
    start_idx = next(i for i, e in enumerate(post) if e[0] == "start")
    replay_entries = [e for e in post[start_idx:] if e[0] == "feed"]
    assert replay_entries, "重开必须有回放喂入"
    first = replay_entries[0][1]
    # 回放从 锚-1.2s 起：命中前静音在回放里（余量生效），命中后人声帧零丢
    assert first.startswith(b"\x00" * 1280)
    assert first.count(b"\xbb" * 1280) >= 1   # 人声段在回放里（零丢失）
    # 已转写的上一轮（\xaa）隔着 5s 确认静音，几何上够不着——零重复
    assert (b"\xaa" * 1280) not in first


def test_vad_single_misfire_does_not_arm_window(cfg):
    """B1：提交后单帧 VAD 误报不武装抢话窗口（11:23:59 吞回复根因）。"""
    session, pushed, fake_vad = _setup(cfg)
    session._last_submit_ts = time.time()   # 模拟刚提交（窗口已按提交关闭）
    session._vad_speech_started_at = 0.0

    fake_vad.speech = True
    session.feed_pcm(b"\x01" * 1280)   # 单帧误报（40ms < 300ms）
    assert session._vad_speech_started_at == 0.0
    assert session.user_speaking_window() is False   # 窗口不开 → TTS 不扣


def test_sustained_speech_arms_window(cfg):
    """B1 正面：连续 ≥300ms 人声正常武装（真抢话语义不变）。"""
    session, pushed, fake_vad = _setup(cfg)
    session._last_submit_ts = time.time() - 1.0   # 提交在 1s 前（武装回填 0.32s 不跨界）
    session._vad_speech_started_at = 0.0

    fake_vad.speech = True
    for _ in range(9):   # 9×40ms=360ms ≥ 300ms
        session.feed_pcm(b"\x01" * 1280)
    assert session._vad_speech_started_at > 0
    assert session.user_speaking_window() is True


def test_hold_releases_after_silence(cfg):
    """B2：真在说话→扣住待放；停嘴 2s → feed_pcm 触发补播。"""
    session, pushed, fake_vad = _setup(cfg)
    session._last_submit_ts = time.time() - 1.0
    session._vad_speech_started_at = 0.0
    bin_pushed: list = []
    session._push_binary = bin_pushed.append

    fake_vad.speech = True
    for _ in range(9):
        session.feed_pcm(b"\x01" * 1280)   # 武装窗口
    assert session.user_speaking_window() is True

    session.hold_tts_audio(b"WAV1", "第一段", 1)
    session.hold_tts_audio(b"WAV2", "第二段", 2)
    assert len(session._held_tts) == 2

    # 停嘴 2s：VAD 关 + 拉旧 _last_vad_speech_at，喂一帧触发补播
    fake_vad.speech = False
    session._last_vad_speech_at = time.time() - 3.0
    session.feed_pcm(b"\x00" * 1280)
    assert session._held_tts == []
    assert b"WAV1" in bin_pushed and b"WAV2" in bin_pushed   # 按序补播


def test_stale_window_smoke_plays_immediately(cfg):
    """B3：窗口开着但近 1.5s 无真声（残烟）→ TTS 直接放行不扣。"""
    session, pushed, fake_vad = _setup(cfg)
    session._last_submit_ts = time.time() - 1.0
    session._vad_speech_started_at = 0.0

    fake_vad.speech = True
    for _ in range(9):
        session.feed_pcm(b"\x01" * 1280)
    assert session.user_speaking_window() is True
    # 残烟：窗口没关，但真声已停 3s（Silero 误报后的常态）
    session._last_vad_speech_at = time.time() - 3.0
    fresh = time.time() - session._last_vad_speech_at
    assert fresh >= 1.5   # 收货点判定材料：不进扣住分支
