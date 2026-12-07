"""语音判定门行为锁（2026-12-06 语音栈重构 B0）。

目的：重构（发言权模型 + 判定门分离）之前，用**稳定入口**把现行判定行为
锁住。只走公开/半公开入口（_on_partial / hub.push_tts_audio / feed_pcm），
不拨私有锚，所以 B1/B2（零行为变化批次）靠它回归；B3 起按新行为定义逐条
改写。

状态对齐线上：声纹关闭（DL_VOICEPRINT_OFF=1）——身份判不了时所有身份
判据按"保守放行"走，判定只取决于转写文本与播放事实。
"""
from __future__ import annotations

import time
from unittest.mock import MagicMock, patch

import pytest

from infrastructure.perception import voice_output as vo
from infrastructure.perception import web_voice
from infrastructure.perception.config import PerceptionConfig
from infrastructure.perception.web_voice import WebVoiceHub, WebVoiceSession

IID = "iid-x"
TTS_TEXT = "今天天气不错，适合出去走走。"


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


@pytest.fixture
def marker(cfg, tmp_path, monkeypatch):
    """把 TTS 播放标记路径指到 tmp；调用 = 写一个新鲜的播放标记。

    不调用时只有路径重定向的副作用（保证任何标记读写都落在 tmp）。
    """
    monkeypatch.setattr(
        "infrastructure.perception.web_voice.tts_marker_path",
        lambda iid: tmp_path / "run" / f"tts_active_{iid}",
    )

    def _write(iid: str = IID) -> None:
        p = tmp_path / "run" / f"tts_active_{iid}"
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


def _make_session(cfg, pushed: list) -> WebVoiceSession:
    with patch.object(WebVoiceSession, "start", return_value=True):
        return WebVoiceSession(IID, config=cfg, push_client=pushed.append)


def _barge_ins(pushed: list[dict]) -> list[dict]:
    return [m for m in pushed if m.get("type") == "barge_in"]


# ── 打断门 ──────────────────────────────────────────────────────────────────


def test_stop_command_interrupts_without_playback_evidence(cfg, marker, stops):
    """喊停零门槛：不要求"在播"证据（没在播时停也是无害 no-op）。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session._on_partial("停")
    stops.assert_called_once_with(instance_id=IID)
    assert {"type": "barge_in", "partial": "停", "stop_command": True} in pushed


def test_non_echo_speech_during_playback_interrupts(cfg, marker, stops):
    """播报中转写出 ≥3 字、且不是刚播文案的残片 → 打断（onset 档）。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session.note_agent_reply(TTS_TEXT)
    marker()
    session._on_partial("我想问一下")
    stops.assert_called_once_with(instance_id=IID)
    assert {"type": "barge_in", "partial": "我想问一下"} in pushed


def test_echo_partial_during_playback_does_not_interrupt(cfg, marker, stops):
    """播报中转写恰是刚播文案的残片（逐字包含）→ 入口即弃：不打断、不进字幕。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session.note_agent_reply(TTS_TEXT)
    marker()
    session._on_partial("适合出去走走")
    stops.assert_not_called()
    assert _barge_ins(pushed) == []
    assert not any(
        m.get("type") == "partial" and "适合出去走走" in m.get("text", "")
        for m in pushed
    )


def test_backchannel_does_not_interrupt(cfg, marker, stops):
    """一声"嗯"（不足 2 字）不打断——附和不是抢话。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    marker()
    session._on_partial("嗯")
    stops.assert_not_called()


def test_speech_when_not_playing_does_not_interrupt(cfg, marker, stops):
    """没在播时说话就是正常说话，不触发打断动作。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session.note_agent_reply(TTS_TEXT)
    session._on_partial("我想问一下")
    stops.assert_not_called()


# 播放侧设置变体：语速、模式、音色键（会话级设置不认音色，hub 另存）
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


def _interrupt_decisions(cfg, marker, stops, settings: dict) -> tuple:
    """跑一遍打断场景矩阵，返回每个场景的判定（停播次数、barge_in 条数）。

    每个场景开头清播放标记：标记是磁盘文件，前一场景写的会漏进后一场景
    （"没在播"被误判成在播）。
    """
    results = []
    for label, tts_text, partial, playing in _SCENARIOS:
        web_voice.tts_marker_path(IID).unlink(missing_ok=True)
        pushed: list[dict] = []
        session = _make_session(cfg, pushed)
        session.apply_settings(settings)
        if tts_text:
            session.note_agent_reply(tts_text)
        if playing:
            marker()
        stops.reset_mock()
        session._on_partial(partial)
        results.append((label, stops.call_count, len(_barge_ins(pushed))))
    return tuple(results)


def test_interrupt_decision_matrix_baseline(cfg, marker, stops):
    """现行判定矩阵逐格钉死（B3 改写时逐格对照）：(停播次数, barge_in 条数)。

    也防不变性测试空过——矩阵若因夹具问题全零，这里先红。
    gates 显式给 legacy：B6 起空配置缺省已切 floor（发言权模型），B0 锁的是旧门矩阵。
    """
    assert _interrupt_decisions(cfg, marker, stops, {"gates": "legacy"}) == (
        ("stop_command", 1, 1),
        ("non_echo", 1, 1),
        ("echo", 0, 0),
        ("backchannel", 0, 0),
        ("not_playing", 0, 0),
    )


@pytest.mark.parametrize("name", sorted(_PLAYBACK_SETTINGS))
def test_playback_settings_do_not_change_interrupt_decisions(
    cfg, marker, stops, name
):
    """换语速/模式/音色键，打断判定逐场景一致——"改 A 坏 B"的回归锁。
    两侧都显式钉 legacy：锁的是播放键不干扰旧门判定（floor 判定门归 B3 行为锁）。"""
    variant = _interrupt_decisions(
        cfg, marker, stops, {"gates": "legacy", **_PLAYBACK_SETTINGS[name]}
    )
    baseline = _interrupt_decisions(cfg, marker, stops, {"gates": "legacy"})
    assert variant == baseline


# ── 上行 PCM → 扣住 → 补播（现行行为；B3 起由发言权模型取代）────────────────


class _FakeClock:
    """假时钟：顶替 web_voice 命名空间里的 time 模块（只含用到的四个函数）。"""

    def __init__(self, start: float) -> None:
        self.now = start

    def time(self) -> float:
        return self.now

    def monotonic(self) -> float:
        return self.now

    def sleep(self, s: float) -> None:
        self.now += s

    def strftime(self, fmt: str, t=None) -> str:  # pragma: no cover - 日志用
        return time.strftime(fmt, time.localtime(self.now))

    def localtime(self, secs=None):  # pragma: no cover - 日志用
        return time.localtime(self.now if secs is None else secs)

    def advance(self, s: float) -> None:
        self.now += s


def _feed(session: WebVoiceSession, clock: _FakeClock, seconds: float, speech: bool,
          frame_ms: int = 100) -> None:
    """按帧喂音：VAD 判定脚本化（speech=True 恒报人声帧，False 恒报静音帧）。"""
    pcm = b"\x00" * (32 * frame_ms)   # 16k/16bit 单声道 = 32 B/ms
    with patch.object(session._vad, "feed", return_value=speech):
        for _ in range(int(seconds * 1000 / frame_ms)):
            clock.advance(frame_ms / 1000.0)
            session.feed_pcm(pcm)


def _pcm_driven_session(
    cfg, monkeypatch
) -> tuple[WebVoiceSession, _FakeClock, list[str]]:
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    # 动作出口（不是判定）：云端流重开/关流会起线程连外网，一律拦掉
    monkeypatch.setattr(session, "_kick_reopen", lambda: None)
    monkeypatch.setattr(session, "_maybe_idle_close_stream", lambda: None)
    sent: list[str] = []
    monkeypatch.setattr(
        session, "_push_tts_send",
        lambda wav_bytes, text, seq=-1: sent.append(text) or True,
    )
    clock = _FakeClock(time.time())
    monkeypatch.setattr(web_voice, "time", clock)
    return session, clock, sent


def test_user_speech_holds_tts_then_releases_after_quiet(cfg, marker, monkeypatch):
    """上行 PCM 驱动：人声帧满 300ms 开抢话窗口 → 语音被扣；静默 2s 后补播。"""
    monkeypatch.setattr(vo, "is_tts_enabled", lambda iid=None: True)
    session, clock, sent = _pcm_driven_session(cfg, monkeypatch)
    hub = WebVoiceHub()
    hub._session = session

    _feed(session, clock, 0.5, speech=True)          # 5 个人声帧 = 500ms
    assert hub.push_tts_audio(IID, b"w", "第一段", 1, 0.0) is False   # 扣住
    assert sent == []
    assert session.drain_interrupted_tts() == "第一段"

    _feed(session, clock, 1.0, speech=False)         # 停嘴 1.0s：未到 2s 放行线
    assert sent == [] and len(session._held_tts) == 1
    _feed(session, clock, 1.3, speech=False)         # 累计 2.3s（> 2s）→ 补播
    assert sent == ["第一段"]                         # 由 feed_pcm 触发
    assert session._held_tts == []


def test_quiet_audio_does_not_hold_tts(cfg, marker, monkeypatch):
    """上行 PCM 驱动：没有真人声帧时，抢话窗口不开，语音直接放行。"""
    monkeypatch.setattr(vo, "is_tts_enabled", lambda iid=None: True)
    session, clock, sent = _pcm_driven_session(cfg, monkeypatch)
    hub = WebVoiceHub()
    hub._session = session

    _feed(session, clock, 1.0, speech=False)
    assert hub.push_tts_audio(IID, b"w", "安静时的回复", 1, 0.0) is True
    assert sent == ["安静时的回复"]
