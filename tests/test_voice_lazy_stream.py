"""云端 ASR 流按需开/断（2026-11-08 zhp"静音也烧 ASR token"省计费刀）契约测试。

不变量：
  1. 会话打开≠流打开——云端流首个人声命中才 start（静音零连接零计费）
  2. VAD 命中 → 重开流 + preroll 先补喂（句头不丢），且喂序=preroll→实时帧
  3. 静默超 settings.STREAM_IDLE_CLOSE_S → 主动 finish（不是饿死等 45000081）
  4. stop() 与在飞重开竞态安全：流不泄漏、无 None 崩溃
本地 ASR 档（sensevoice）不参与此生命周期（零计费，保持常开旧语义）。
"""
from __future__ import annotations

import threading
import time
from unittest.mock import patch

import pytest

import infrastructure.perception.web_voice as web_voice
from infrastructure.perception.voice import settings as voice_settings
from infrastructure.perception.config import PerceptionConfig
from infrastructure.perception.web_voice import WebVoiceSession


class _FakeVAD:
    """vad_speech 可编程的 VAD 替身（None=不可用，走能量门）。"""

    def __init__(self) -> None:
        self.speech = False

    def feed(self, pcm: bytes) -> bool | None:
        return self.speech


class _FakeCloud:
    """记录 start/feed/finish 调用序的云端流替身。"""

    def __init__(self, log: list, fail: bool = False) -> None:
        self.log = log
        self.error = "" if not fail else "handshake boom"

    @property
    def _error(self) -> str:
        return self.error

    def start(self) -> bool:
        self.log.append(("start",))
        return not self.error

    def feed(self, pcm: bytes) -> None:
        self.log.append(("feed", bytes(pcm)))

    def finish(self) -> None:
        self.log.append(("finish",))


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


def _make_session(cfg, pushed) -> WebVoiceSession:
    with patch.object(WebVoiceSession, "start", return_value=True):
        session = WebVoiceSession("iid-x", config=cfg, push_client=pushed.append)
    return session


def _wait_idle(session, timeout_s: float = 3.0) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if not session._stream_creating:
            return True
        time.sleep(0.01)
    return False


def test_session_opens_with_no_stream(cfg):
    """不变量①：会话打开（云端档）时流必须是 None——零连接零计费起点。"""
    session = _make_session(cfg, [])
    session._doubao_ready = True
    assert session.start() is True
    assert session._stream is None
    assert session._cloud_lazy is True


def test_start_fails_fast_without_creds(cfg):
    """凭据缺失照旧 fail fast（原握手失败前移为存在性检查）。"""
    session = _make_session(cfg, [])
    session._doubao_ready = False
    assert session.start() is False


def test_voice_hit_reopens_and_prefeeds_preroll_in_order(cfg):
    """不变量②：VAD 命中 → 重开流，preroll 先补喂，喂序 preroll→实时帧。

    握手挂门制造确定性竞态窗：命中帧与握手期帧必须攒 preroll（不丢），
    就绪后一次性补喂且在实时帧之前。
    """
    pushed: list = []
    session = _make_session(cfg, pushed)
    session._doubao_ready = True
    session.start()
    fake_vad = _FakeVAD()
    session._vad = fake_vad
    log: list = []
    gate = threading.Event()

    class _Gated(_FakeCloud):
        def start(self) -> bool:
            gate.wait(timeout=3.0)   # 挂住握手：命中帧/握手期帧只能走 preroll
            return super().start()

    fake = _Gated(log)
    with patch.object(session, "_new_cloud_stream", return_value=fake):
        # 门关期帧 → 攒 preroll（流还 None，不连接）
        fake_vad.speech = False
        session.feed_pcm(b"\x01" * 1280)
        assert session._stream is None and not log
        # VAD 命中 → 门开 → 按需重开；握手期帧继续攒
        fake_vad.speech = True
        session.feed_pcm(b"\x02" * 1280)   # 命中帧
        assert session._stream_creating is True
        session.feed_pcm(b"\x03" * 1280)   # 握手期帧
        assert session._stream is None     # 握手未完成，帧不许进流也不许丢
        gate.set()                         # 放行握手
        assert _wait_idle(session)
        assert session._stream is fake
        session.feed_pcm(b"\x04" * 1280)   # 就绪后帧直喂
    # start 在前；喂序 = preroll（句头+命中帧+握手期帧）→ 实时帧，内容零丢
    assert log[0] == ("start",)
    feeds = [e for e in log if e[0] == "feed"]
    assert feeds[0][1] == b"\x01" * 1280 + b"\x02" * 1280 + b"\x03" * 1280
    assert feeds[-1][1] == b"\x04" * 1280
    assert session._preroll == bytearray()


def test_silence_closes_stream_after_threshold(cfg):
    """不变量③：静默超阈值 → 主动 finish，流摘除回 None（计费归零）。"""
    session = _make_session(cfg, [])
    session._doubao_ready = True
    session.start()
    fake_vad = _FakeVAD()
    session._vad = fake_vad
    log: list = []
    with patch.object(session, "_new_cloud_stream", return_value=_FakeCloud(log)):
        fake_vad.speech = True
        session.feed_pcm(b"\x01" * 1280)
        assert _wait_idle(session)
        assert session._stream is not None
        # 静默超阈值（锚点拨回 11s 前）→ 下一关门帧触发断流
        fake_vad.speech = False
        session._last_gate_open_at = time.time() - (voice_settings.STREAM_IDLE_CLOSE_S + 1)
        session._last_asr_activity_at = time.time() - (voice_settings.STREAM_IDLE_CLOSE_S + 1)
        session.feed_pcm(b"\x00" * 1280)
        assert _wait_idle(session)
    assert ("finish",) in log
    assert session._stream is None


def test_asr_activity_blocks_idle_close(cfg):
    """旁人说话（非用户声纹）的 partial 活动=有人在说，不许拦腰断流。"""
    session = _make_session(cfg, [])
    session._doubao_ready = True
    session.start()
    session._last_gate_open_at = time.time() - 60     # 用户锚很老
    session._last_asr_activity_at = time.time()       # ASR 正在吐字
    session._stream = _FakeCloud([])                  # 直灌一个在开的流
    session._maybe_idle_close_stream()
    assert _wait_idle(session)
    assert session._stream is not None                # 未被断


def test_stop_never_crashes_and_no_leak(cfg):
    """不变量④：stop 对 None 流安全；对在开的流 finish 恰一次。"""
    pushed: list = []
    session = _make_session(cfg, pushed)
    session._doubao_ready = True
    session.start()
    with patch("infrastructure.perception.voice_router.emit_segment_to_instance", return_value=1):
        session.stop()   # 从未开过流 → 不崩
    assert session._stream is None

    log: list = []
    fake = _FakeCloud(log)
    session2 = _make_session(cfg, [])
    session2._doubao_ready = True
    session2.start()
    session2._stream = fake
    with patch("infrastructure.perception.voice_router.emit_segment_to_instance", return_value=1):
        session2.stop()
    assert ("finish",) in log
    assert log.count(("finish",)) == 1
    assert session2._stream is None


def test_stop_wins_over_inflight_reopen(cfg):
    """stop 与在飞重开竞态：重开完成后不得复活流（孤儿就地 finish）。"""
    session = _make_session(cfg, [])
    session._doubao_ready = True
    session.start()
    log: list = []
    gate = threading.Event()

    class _SlowStart(_FakeCloud):
        def start(self) -> bool:
            gate.wait(timeout=3.0)   # 挂住握手，制造与 stop 的竞态窗
            return super().start()

    fake = _SlowStart(log)
    with patch.object(session, "_new_cloud_stream", return_value=fake), \
         patch("infrastructure.perception.voice_router.emit_segment_to_instance", return_value=1):
        session._vad = _FakeVAD()
        session._vad.speech = True
        session.feed_pcm(b"\x01" * 1280)   # 触发重开（线程挂在 gate）
        assert session._stream_creating is True
        session.stop()                     # stop 等在飞收尾（≤3s）
        gate.set()                         # 放行握手
        assert _wait_idle(session)
    assert session._stream is None         # 未复活
    assert ("finish",) in log              # 孤儿被就地收尾
