"""播报收口契约（2026-11-09 播报体系收口，替代 afplay/代数时代测试）。

唯一队列=壳页面播放队列；master 收货裁决点（push_tts_audio）单点判定
"扬声器开着吗 + 段是不是清空前开始合成的"；合成产物带 t0 直交，本地
afplay/代数快照/跨进程文件信号全部退役（15:10 实证迟到观察误杀新回复）。

契约：
  - 收货判定①：扬声器关 → 丢弃（不推页面）
  - 收货判定②：t0 早于清空水位的段 → 丢弃；水位后入队的段放行
    （打断唤起的新回应不被误杀——15:10 事故的根修验收）
  - 清空动作：设水位 + 停页面，幂等（空停返回 False 不误报）
  - speak 入口：开关关 → 不入队（省合成），返回 True（文字链路照常）
"""
from __future__ import annotations

import time
from unittest.mock import MagicMock, patch

import pytest

from infrastructure.perception import voice_output as vo
from infrastructure.perception.web_voice import WebVoiceHub


@pytest.fixture(autouse=True)
def _clean_tts_pipeline():
    """管道全局态逐测清零（队列残留/seq 计数/发送 outbox 跨测试泄漏防护）。"""
    while not vo._tts_queue.empty():
        vo._tts_queue.get_nowait()
    saved_seq, saved_act = vo._next_seq, vo._push_activity
    yield
    while not vo._tts_queue.empty():
        vo._tts_queue.get_nowait()
    vo._next_seq, vo._push_activity = saved_seq, saved_act
    vo._send_outbox.clear()   # 发送端 outbox 残留会让发送线程死等缺席 seq
    vo._send_inflight.clear()


def _hub_with_session() -> tuple[WebVoiceHub, MagicMock]:
    hub = WebVoiceHub()
    session = MagicMock()
    session.instance_id = "iid-x"
    session.push_tts_audio.return_value = True
    session.user_speaking_window.return_value = False   # 判定③（抢话抑制）不拦
    session._last_submit_ts = 0.0                        # 判定④（旧尾巴作废）不拦
    # 排序冻结（2026-12-05）读的两个字段必须给真值：MagicMock 的自动属性
    # 是真值（冻结分支恒进）且不能与 float 比较，裁决会当场 TypeError
    session._held_tts = []
    session._last_vad_speech_at = 0.0
    # 判定门（2026-12-06 B3）：替身必须声明不是 floor 模式——MagicMock 的
    # 自动属性是真值，收货裁决会被插话失败门接走
    session.floor_active = False
    hub._session = session
    return hub, session


def test_push_drops_when_speaker_off(monkeypatch):
    """收货判定①：扬声器关 → 丢弃，页面收不到。"""
    hub, session = _hub_with_session()
    monkeypatch.setattr(
        "infrastructure.perception.voice_output.is_tts_enabled", lambda iid=None: False
    )
    assert hub.push_tts_audio("iid-x", b"wav", "你好", seq=1) is False
    session.push_tts_audio.assert_not_called()


def test_push_drops_segments_before_clear_watermark():
    """收货判定②：t0 早于清空水位的段丢弃（清空前开始合成的旧段）。"""
    hub, session = _hub_with_session()
    hub.drop_tts_from("iid-x", ts=100.0)
    assert hub.push_tts_audio("iid-x", b"wav", "旧段", seq=2, t0=99.0) is False
    session.push_tts_audio.assert_not_called()


def test_push_allows_segments_after_clear_watermark(monkeypatch):
    """收货判定②（根修验收）：水位后开始合成的段放行——打断唤起的新回应
    不被误杀（15:10 事故：旧代数快照把 TA 新回复全判过期）。"""
    monkeypatch.setattr(
        "infrastructure.perception.voice_output.is_tts_enabled", lambda iid=None: True
    )
    hub, session = _hub_with_session()
    hub.drop_tts_from("iid-x", ts=100.0)
    assert hub.push_tts_audio("iid-x", b"wav", "打断后的新回应", seq=3, t0=101.0) is True
    session.push_tts_audio.assert_called_once()


def test_stop_playback_sets_watermark_and_stops_web():
    """清空动作：水位记录 + 停页面（无条件发 stop_tts）；空停（无会话）=False 幂等。"""
    hub = WebVoiceHub()
    with patch("infrastructure.perception.web_voice.get_web_voice_hub", return_value=hub):
        assert vo.stop_playback(instance_id="iid-x") is False   # 无会话=没东西可停
        assert hub._drop_until["iid-x"] > 0
    hub3, _ = _hub_with_session()
    hub3.stop_web_tts = lambda iid="": True
    with patch("infrastructure.perception.web_voice.get_web_voice_hub", return_value=hub3):
        assert vo.stop_playback(instance_id="iid-x") is True


def test_speak_skips_enqueue_when_speaker_off(monkeypatch):
    """speak 入口：开关关 → 不入队不合成（省算力），返回 True（文字照常）。"""
    monkeypatch.setattr(vo, "is_tts_enabled", lambda iid=None: False)
    monkeypatch.setattr(vo, "_ensure_player", lambda: None)
    while not vo._tts_queue.empty():
        vo._tts_queue.get_nowait()
    assert vo.speak("这句不该入队", voice="doubao:zh_female_vv_uranus_bigtts",
                    instance_id="iid") is True
    assert vo._tts_queue.empty()


def test_synth_delivers_with_t0(monkeypatch):
    """合成线程：产物带合成开始时刻 t0 直交推送层（水位裁决材料）。

    替身签名必须照抄生产 `_send_web_tts` 的真实定义（audio, text, iid,
    seq, t0 五位）——16:42 实证：替身照抄调用处的坏签名（多带 ext 六位），
    生产"定义 5 参/调用 6 参"的漂移两头都拦不住，每次合成当场 TypeError
    全部丢弃=整场无声。替身=契约，漂移即红。
    """
    delivered: list[tuple] = []
    monkeypatch.setattr(vo, "is_tts_enabled", lambda iid=None: True)
    monkeypatch.setattr(vo, "_synth_one", lambda text, voice, rate, iid="", section_id="", on_chunk=None, timing_seq=-1: (b"wav", "wav"))

    def _fake_send(audio, text, iid="", seq=-1, t0=0.0, reply_ts=0.0):  # 与生产定义逐位一致
        delivered.append((text, seq, t0))
        return True

    monkeypatch.setattr(vo, "_send_web_tts", _fake_send)
    vo.speak("直交段", voice="doubao:zh_female_vv_uranus_bigtts", instance_id="iid-y")
    deadline = time.time() + 5
    while time.time() < deadline and not delivered:
        time.sleep(0.02)
    assert delivered and delivered[0][0] == "直交段" and delivered[0][2] > 0


def test_hub_push_returns_none_when_no_session(monkeypatch):
    """收货三态：本进程无该实例会话 → None（调用方据此走跨进程 HTTP 兜底）。

    16:42 无声第二根因：无会话曾与"判定拒绝"共用 False，worker 场景
    进程内直推必 False → 误判为判定拒绝 → HTTP 转发永远走不到。
    """
    monkeypatch.setattr(vo, "is_tts_enabled", lambda iid=None: True)
    hub = WebVoiceHub()
    hub._session = None
    assert hub.push_tts_audio("iid-z", b"wav", "内容", seq=1, t0=time.time()) is None
