"""播报期的第二票：能量（2026-12-12 回声专项）。

噪声剥离门在播报期豁免之后，声学链只剩 Silero 一票——小满的 TTS 本身就是
人声，消回声没消干净的残声它照样说"有人声"。这里钉的是 voice_settings.
PLAYBACK_ENERGY_GATE 三档各自的边界：
  off     旧行为：播报期只凭 Silero 一票（这一行代码等于不存在）
  shadow  旧行为照跑，每个播报窗结束留一行对账——缺省
  on      播报窗内过不了能量线的人声帧按"没人声"走：不刷新话音计时、不开云流

帧：16ms（512 字节）。电平用直流幅度近似——frame_dbfs 只看均方根。
安静档 100 ≈ -50.3 dBFS，响亮档 2000 ≈ -24.3 dBFS，缺省能量线 -45 dBFS。
"""
from __future__ import annotations

import logging
import struct
import time
from collections import deque
from unittest.mock import patch

import pytest

from infrastructure.perception import web_voice
from infrastructure.perception.config import PerceptionConfig
from infrastructure.perception.voice import settings as voice_settings
from infrastructure.perception.web_voice import WebVoiceSession

QUIET, LOUD = 100, 2000
FRAME_MS = 16.0


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    """感知配置：project root 重定向到 tmp（标记/配置读写不触真实仓库）。"""
    monkeypatch.setattr(
        "infrastructure.config.get_project_root", lambda: tmp_path, raising=False
    )
    return PerceptionConfig(enabled=True, stream_asr_provider="volc_sauc")


@pytest.fixture(autouse=True)
def _isolate_other_gates(monkeypatch):
    """只考察能量门：声纹关（线上现状）、噪声剥离门关、唤醒分流门关。"""
    monkeypatch.setenv("DL_VOICEPRINT_OFF", "1")
    monkeypatch.setenv("NS_GATE_MODE", "off")
    monkeypatch.setenv("ASR_GATE_MODE", "off")


class _VadSays:
    """假 Silero：构造时给什么判定就永远给什么。"""

    def __init__(self, verdict):
        self.v = verdict

    def feed(self, pcm):
        return self.v


class _Speaking:
    """小满在不在播的开关（顶替 is_tts_active）。"""

    def __init__(self):
        self.on = False

    def __call__(self, iid):
        return self.on


@pytest.fixture
def speaking(monkeypatch):
    s = _Speaking()
    monkeypatch.setattr(web_voice, "is_tts_active", s)
    return s


def _pcm(amp: int) -> bytes:
    return struct.pack("<256h", *([amp] * 256))


def _session(cfg, vad: bool = True) -> WebVoiceSession:
    with patch.object(WebVoiceSession, "start", return_value=True):
        s = WebVoiceSession("iid-pb", config=cfg, push_client=lambda p: None)
    s._vad = _VadSays(vad)
    return s


def _feed(s: WebVoiceSession, amps) -> None:
    for a in amps:
        s.feed_pcm(_pcm(a))


def _window_lines(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records
            if "web-voice play-energy[" in r.getMessage()]


# ── 档位 ────────────────────────────────────────────────────────────────────


def test_default_is_shadow_and_three_modes_exist():
    assert voice_settings.PLAYBACK_ENERGY_GATE == "shadow"
    assert voice_settings.PLAYBACK_ENERGY_GATE_MODES == ("off", "shadow", "on")


def test_mode_reads_env_and_falls_back_on_garbage(monkeypatch):
    monkeypatch.setenv("ASR_PLAYBACK_ENERGY_GATE", " ON ")
    assert WebVoiceSession._playback_energy_gate_mode() == "on"
    monkeypatch.setenv("ASR_PLAYBACK_ENERGY_GATE", "whatever")
    assert WebVoiceSession._playback_energy_gate_mode() == "shadow"
    monkeypatch.delenv("ASR_PLAYBACK_ENERGY_GATE")
    assert WebVoiceSession._playback_energy_gate_mode() == "shadow"


def test_off_keeps_the_single_vote(cfg, speaking, monkeypatch, caplog):
    """off=旧行为：播报期轻的人声帧照样算人声，也不留对账行。"""
    caplog.set_level(logging.INFO, logger="infrastructure.perception.web_voice")
    monkeypatch.setenv("ASR_PLAYBACK_ENERGY_GATE", "off")
    s = _session(cfg)
    speaking.on = True
    _feed(s, [QUIET] * 20)
    assert s._vad_true_run_ms == pytest.approx(20 * FRAME_MS)   # Silero 一票就算
    assert s._last_vad_speech_at > 0.0
    assert s._pb_eg is None
    assert _window_lines(caplog) == []


def test_shadow_records_the_verdict_without_acting(cfg, speaking, caplog):
    """shadow（缺省）：行为与 off 一致；窗结束留一行对账，数字对得上喂进去的帧。"""
    caplog.set_level(logging.INFO, logger="infrastructure.perception.web_voice")
    s = _session(cfg)
    speaking.on = True
    _feed(s, [LOUD] * 3 + [QUIET] * 10 + [LOUD] * 2 + [QUIET] * 4)
    assert s._vad_true_run_ms == pytest.approx(19 * FRAME_MS)   # 轻的帧也照常算人声
    assert s._pb_eg is not None                                  # 窗还开着，账还没结
    speaking.on = False
    _feed(s, [QUIET, QUIET])
    assert s._pb_eg is None                                      # 窗一关账就结
    lines = _window_lines(caplog)
    assert len(lines) == 1
    line = lines[0]
    assert line.startswith("web-voice play-energy[shadow]: ")
    # 能量按 32ms 窗量（上一块+这一块）：每次"响→轻"的交界，第一块轻帧的窗里
    # 还含着刚响过的那块，算响。所以响的 = 3+1+2+1 = 7 帧 112ms；轻的 = 9+3
    # = 12 帧 192ms 分两段，最长 144ms
    assert "loud=0.11s(loud_peak=-24.3dBFS)" in line
    assert "quiet=0.19s(runs=2 longest=0.14s run_peak=-50.3dBFS)" in line
    assert "gate=-45.0dBFS verdict=would-suppress" in line


def test_on_treats_quiet_vad_speech_as_not_speech(cfg, speaking, monkeypatch):
    """on：播报窗内过不了能量线的帧按"没人声"走——不刷新话音计时。"""
    monkeypatch.setenv("ASR_PLAYBACK_ENERGY_GATE", "on")
    s = _session(cfg)
    speaking.on = True
    _feed(s, [QUIET] * 20)
    assert s._vad_true_run_ms == 0.0
    assert s._last_vad_speech_at == 0.0
    assert s._vad_speech_started_at <= 0.0
    # 够响的帧不受影响，照常累计
    _feed(s, [LOUD] * 20)
    assert s._vad_true_run_ms == pytest.approx(20 * FRAME_MS)
    assert s._last_vad_speech_at > 0.0


def test_on_measures_the_vad_window_not_the_arriving_chunk(cfg, speaking, monkeypatch):
    """能量按 Silero 一个判定窗（32ms）量，不按到达的分块：上一块响、这一块轻，
    Silero 判的是这两块合起来的那一窗——这一帧仍算响。"""
    monkeypatch.setenv("ASR_PLAYBACK_ENERGY_GATE", "on")
    s = _session(cfg)
    speaking.on = True
    _feed(s, [LOUD, QUIET, LOUD, QUIET])
    # 4 帧全算人声（每帧的 32ms 窗里都含一个响亮档）
    assert s._vad_true_run_ms == pytest.approx(4 * FRAME_MS)
    assert s._pb_eg["quiet_ms"] == 0.0


def test_on_does_not_open_the_cloud_stream_for_residue(cfg, speaking, monkeypatch):
    """流缺位时（睡着期小满开口）：残声不开云流；够响的真人声才开。"""
    monkeypatch.setenv("ASR_PLAYBACK_ENERGY_GATE", "on")
    s = _session(cfg)
    s._cloud_lazy = True
    s._stream = None
    speaking.on = True
    with patch.object(s, "_kick_reopen") as reopen:
        _feed(s, [QUIET] * 30)
        reopen.assert_not_called()
        assert s._gate_open is False
        _feed(s, [LOUD] * 3)
        reopen.assert_called()


def test_outside_playback_the_gate_has_no_say(cfg, speaking, monkeypatch):
    """不播报时本门不发言：轻的人声帧照旧走原路（与旧行为一致）。"""
    monkeypatch.setenv("ASR_PLAYBACK_ENERGY_GATE", "on")
    s = _session(cfg)
    speaking.on = False
    _feed(s, [QUIET] * 20)
    assert s._vad_true_run_ms == pytest.approx(20 * FRAME_MS)
    assert s._pb_eg is None


def test_vad_without_speech_is_left_alone(cfg, speaking, monkeypatch):
    """Silero 本来就说没人声：本门不插手，也不开窗。"""
    monkeypatch.setenv("ASR_PLAYBACK_ENERGY_GATE", "on")
    s = _session(cfg, vad=False)
    speaking.on = True
    _feed(s, [LOUD] * 5)
    assert s._pb_eg is None
    assert s._last_vad_speech_at == 0.0


def test_energy_line_off_means_no_second_vote(cfg, speaking, monkeypatch, caplog):
    """能量线关着（-69）=第二票无从量：on 档也不拦，留一句话说明。"""
    caplog.set_level(logging.INFO, logger="infrastructure.perception.web_voice")
    monkeypatch.setenv("ASR_PLAYBACK_ENERGY_GATE", "on")
    s = _session(cfg)
    s._sens = {**s._sens, "energy_gate_db": -69.0}
    speaking.on = True
    _feed(s, [QUIET] * 20)
    assert s._vad_true_run_ms == pytest.approx(20 * FRAME_MS)
    idle = [m for m in (r.getMessage() for r in caplog.records)
            if "play-energy: energy line off" in m]
    assert len(idle) == 1


def test_custom_energy_line_is_honoured(cfg, speaking, monkeypatch):
    """线跟着灵敏度设置走：调低到 -55，-50dBFS 的帧就算响。"""
    monkeypatch.setenv("ASR_PLAYBACK_ENERGY_GATE", "on")
    s = _session(cfg)
    s._sens = {**s._sens, "energy_gate_db": -55.0}
    speaking.on = True
    _feed(s, [QUIET] * 20)
    assert s._vad_true_run_ms == pytest.approx(20 * FRAME_MS)


def test_a_broken_second_vote_retires_without_breaking_the_pcm_loop(cfg, monkeypatch, caplog):
    """旁证出错只许它自己退场：这一帧按 Silero 原判定走，本会话不再问它。"""
    caplog.set_level(logging.WARNING, logger="infrastructure.perception.web_voice")
    monkeypatch.setenv("ASR_PLAYBACK_ENERGY_GATE", "on")
    s = _session(cfg)
    with patch.object(s, "_tts_echo_suspect", side_effect=RuntimeError("boom")) as ask:
        _feed(s, [QUIET, QUIET, QUIET])
    assert ask.call_count == 1                          # 出错后不再问
    assert s._pb_eg_broken is True
    assert s._pb_eg is None
    assert s._vad_true_run_ms == pytest.approx(3 * FRAME_MS)   # 主链照走（旧行为）
    assert any("second vote failed" in r.getMessage() for r in caplog.records)


# ── 播放响度感知门控（回声门，2026-12-25 施工单，浩普拍板直接启用）──────────
# 口径：阈值 = 基础线 - min(参考电平-播出RMS, 上限)，clamp 不许抬回基础线以上；
# 没有可信遥测（没收到 / 过期 / 停播 / 静音 / 开关 off）= 老行为（基础线）。


def test_playback_loudness_defaults_and_switch(monkeypatch):
    """缺省 on（不留 shadow 档）；env 覆盖 + 非法值归缺省；off=一键回退。"""
    assert voice_settings.PLAYBACK_LOUDNESS_GATE == "on"
    assert voice_settings.PLAYBACK_LOUDNESS_GATE_MODES == ("off", "on")
    monkeypatch.setenv("ASR_PLAYBACK_LOUDNESS_GATE", " OFF ")
    assert WebVoiceSession._playback_loudness_gate_on() is False
    monkeypatch.setenv("ASR_PLAYBACK_LOUDNESS_GATE", "whatever")
    assert WebVoiceSession._playback_loudness_gate_on() is True
    monkeypatch.delenv("ASR_PLAYBACK_LOUDNESS_GATE")
    assert WebVoiceSession._playback_loudness_gate_on() is True


def test_bad_telemetry_samples_are_dropped(cfg):
    """坏样本（NaN/inf/非数值）整条丢弃，不进滚动窗。"""
    s = _session(cfg)
    for bad in (float("nan"), float("inf"), float("-inf"), "abc", None):
        s.note_playback_level(bad, playing=True, muted=False)
    assert len(s._pb_level) == 0


def test_low_playback_level_relaxes_the_gate(cfg, speaking, monkeypatch):
    """播出轻（-35dBFS，比参考-20 轻 15dB）→ 阈值降满上限 12dB 到 -57：
    -50dBFS 的真人帧过线算人声（旧固定 -45 会拦成残声）。"""
    monkeypatch.setenv("ASR_PLAYBACK_ENERGY_GATE", "on")
    s = _session(cfg)
    speaking.on = True
    s.note_playback_level(-35.0, playing=True, muted=False)
    assert s._effective_gate_db() == pytest.approx(-57.0)
    _feed(s, [QUIET] * 20)
    assert s._vad_true_run_ms == pytest.approx(20 * FRAME_MS)


def test_high_playback_level_keeps_base_gate(cfg, speaking, monkeypatch):
    """播出响（-18dBFS，比参考还响）→ 阈值不动（仍 -45）：只许更低不许更高，
    遥测在手也不因它放宽。"""
    monkeypatch.setenv("ASR_PLAYBACK_ENERGY_GATE", "on")
    s = _session(cfg)
    speaking.on = True
    s.note_playback_level(-18.0, playing=True, muted=False)
    assert s._effective_gate_db() == pytest.approx(-45.0)
    _feed(s, [QUIET] * 20)
    assert s._vad_true_run_ms == 0.0


def test_no_or_stale_or_not_playing_telemetry_falls_back(cfg, speaking, monkeypatch):
    """没遥测 / 样本过期 / 停播 / 静音 / 开关 off → 原样基础线=老行为，
    绝不放开成 -inf。"""
    monkeypatch.setenv("ASR_PLAYBACK_ENERGY_GATE", "on")
    s = _session(cfg)
    assert s._effective_gate_db() == pytest.approx(-45.0)   # 没收到过遥测
    speaking.on = True
    _feed(s, [QUIET] * 20)
    assert s._vad_true_run_ms == 0.0
    now = time.time()
    s._pb_level = deque([(now - 10.0, -35.0, True, False)])   # 样本过期（窗 2s）
    assert s._effective_gate_db() == pytest.approx(-45.0)
    s._pb_level = deque([(now, -35.0, False, False)])          # playing=false
    assert s._effective_gate_db() == pytest.approx(-45.0)
    s._pb_level = deque([(now, -35.0, True, True)])            # muted=true
    assert s._effective_gate_db() == pytest.approx(-45.0)
    monkeypatch.setenv("ASR_PLAYBACK_LOUDNESS_GATE", "off")
    s._pb_level = deque([(now, -35.0, True, False)])
    assert s._effective_gate_db() == pytest.approx(-45.0)


def test_floor_clamp_never_raises_above_base(cfg):
    """播出极轻（-60）→ 放宽到上限 12dB 即止（-57）；基础线本就低于 FLOOR
    （自定义 -65）时 FLOOR 不许把它抬回去——只许更低是硬口径。"""
    s = _session(cfg)
    s.note_playback_level(-60.0, playing=True, muted=False)
    assert s._effective_gate_db() == pytest.approx(-57.0)
    s._sens = {**s._sens, "energy_gate_db": -65.0}
