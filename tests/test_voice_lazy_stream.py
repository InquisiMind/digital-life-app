"""云端 ASR 流按需开/断（2026-11-08 zhp"静音也烧 ASR token"省计费刀）契约测试。

不变量：
  1. 会话打开≠流打开——云端流首个人声命中才 start（静音零连接零计费）
  2. VAD 命中 → 重开流 + preroll 先补喂（句头不丢），且喂序=preroll→实时帧
  3. 静默超 settings.STREAM_IDLE_CLOSE_S → 主动 finish（不是饿死等 45000081）；
     2026-12-11 起只管聆听档——对话档不因静默关流（zhp 拍板），坏流当场摘掉重开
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
    """不变量③（聆听档）：静默超阈值 → 主动 finish，流摘除回 None（计费归零）。

    对话档 2026-12-11 起不因静默关流（见下一条）；这条闲置规则只剩聆听档在用。"""
    session = _make_session(cfg, [])
    session._doubao_ready = True
    session.start()
    session.enter_silent_period(minutes=0, reason="测试：聆听档")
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


def _stream_in_dialog(cfg, pushed=None) -> tuple[WebVoiceSession, list]:
    """对话档会话 + 一条已开的假云流。返回 (会话, 假流的调用记录)。"""
    session = _make_session(cfg, pushed or [])
    session._doubao_ready = True
    session.start()
    session._vad = _FakeVAD()
    log: list = []
    with patch.object(session, "_new_cloud_stream", return_value=_FakeCloud(log)):
        session._vad.speech = True
        session.feed_pcm(b"\x01" * 1280)   # 人声门开 → 按需开流
        assert _wait_idle(session)
    assert session._stream is not None
    assert not session._in_silent()        # 引擎三态：对话档
    return session, log


def test_dialog_keeps_stream_open_across_silence(cfg):
    """对话档不因静默关流（2026-12-11 zhp 拍板）：关流→再开是 4 秒级的接缝，
    小满刚说完就接话正好撞上。安静远超旧阈值也不关，下一句开口流本来就在。"""
    session, log = _stream_in_dialog(cfg)
    session._vad.speech = False
    session._last_gate_open_at = time.time() - (voice_settings.STREAM_IDLE_CLOSE_S + 30)
    session._last_asr_activity_at = time.time() - (voice_settings.STREAM_IDLE_CLOSE_S + 30)
    for _ in range(3):
        session.feed_pcm(b"\x00" * 1280)
        assert _wait_idle(session)
    assert session._stream is not None
    assert ("finish",) not in log


def test_dialog_keep_open_has_a_switch_to_roll_back(cfg, monkeypatch):
    """回退口：env ASR_STREAM_KEEP_OPEN=0 → 对话档回到「安静满 idle 就关」。"""
    monkeypatch.setenv("ASR_STREAM_KEEP_OPEN", "0")
    session, log = _stream_in_dialog(cfg)
    session._vad.speech = False
    session._last_gate_open_at = time.time() - (voice_settings.STREAM_IDLE_CLOSE_S + 1)
    session._last_asr_activity_at = time.time() - (voice_settings.STREAM_IDLE_CLOSE_S + 1)
    session.feed_pcm(b"\x00" * 1280)
    assert _wait_idle(session)
    assert ("finish",) in log
    assert session._stream is None


def test_standby_entry_still_closes_the_stream(cfg):
    """四档逐档：待机=进档即关（本地只听唤醒词，不上云）——对话档不关流不动这条。"""
    session, log = _stream_in_dialog(cfg)
    with patch.object(session, "_standby_detector_ready", return_value=True):
        session.enter_silent_period(minutes=0, reason="测试：进待机", persist=True)
        assert _wait_idle(session)
    assert ("finish",) in log
    assert session._stream is None


class _DeadCloud(_FakeCloud):
    """已报错的流：重连失败 / 服务端拒绝后 volc_sauc 的状态。"""

    def __init__(self, log: list) -> None:
        super().__init__(log)
        self.error = "sauc code=45000000: internal error"


def test_dead_stream_is_retired_and_reopened_in_dialog(cfg):
    """流坏了就换（对话档不关流的配套）：此前坏流靠「每轮关流重开」顺手换掉；
    对话档不关流后必须当场认——摘流、活帧转预滚、门开着下一帧按需重开，
    并按人声起点补断流锚，说进坏流的那句话由重开回放补转写。"""
    session = _make_session(cfg, [])
    session._doubao_ready = True
    session.start()
    session._vad = _FakeVAD()
    dead_log: list = []
    session._stream = _DeadCloud(dead_log)
    session._vad_speech_started_at = time.time() - 2.0     # 这句话说到了一半
    session._pcm_ring.extend(b"\x05" * (32000 * 30))       # 环里 30s 音频
    tail_abs = session._pcm_dropped + len(session._pcm_ring)
    new_log: list = []
    with patch.object(session, "_new_cloud_stream", return_value=_FakeCloud(new_log)):
        session._vad.speech = True
        session.feed_pcm(b"\x01" * 1280)   # 这一帧认出坏流 → 摘掉
        assert session._stream is None
        # 断流锚≈2 秒前的人声起点（环绝对字节）
        anchor = session._closed_onset_ring_pos
        assert anchor is not None
        assert abs(anchor - (tail_abs - 2 * 32000)) < 32000
        session.feed_pcm(b"\x02" * 1280)   # 下一帧：门开着、流缺位 → 补开
        assert _wait_idle(session)
        assert session._stream is not None
    deadline = time.time() + 3.0          # 坏流收尾在后台线程
    while time.time() < deadline and ("finish",) not in dead_log:
        time.sleep(0.01)
    assert ("finish",) in dead_log
    assert new_log[0] == ("start",)
    assert ("feed",) == new_log[1][:1]             # 回放在前：环账补喂
    assert any(entry[:1] == ("feed",) and b"\x05" in entry[1] for entry in new_log)


def test_reopen_never_handshakes_without_credentials(cfg):
    """没凭据=没有可开的流（同会话首开那道存在性检查）：不拿空凭据去真握手。
    此前喂帧用例的后台补开线程会用空凭据连云端，失败的告警还会漏进后面的用例。"""
    session = _make_session(cfg, [])
    session._doubao_ready = False
    session._vad = _FakeVAD()
    with patch.object(session, "_new_cloud_stream") as build:
        session._vad.speech = True
        session.feed_pcm(b"\x01" * 1280)   # 门开、流缺位：持续状态，每帧都会来补开
        assert _wait_idle(session)
    build.assert_not_called()
    assert session._stream_creating is False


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
