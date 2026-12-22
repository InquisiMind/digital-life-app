"""值守关键词检测档（kws，2026-12-11 zhp 四模式）。

四模式定共识：对话 / 聆听 / 值守 / 静音。模式层只管「什么情况下投递事件」——
值守=待机只有本地关键词检测在听，不转写、不上云；检测到关键词才开始转写
（云端最好的模型），命中后不做二次确认，直接进对话；投出去走快道还是慢道
归分道（voice_lane），本文件不碰。

锁五件事：
  - 封装层：同一个唤醒词出现两次必须命中两次（旧实现第二次被吞）
  - 选型：缺省 kws；起不来降 hotword 并告警；两档都不行才退回云流
  - 值守命中链：全帧喂检测 → 命中即切对话态 → 回看补喂云端 → 唤醒句按
    对话规则投递（不走静默汇总、不加包裹）；播报期暂停防自唤醒
  - 进出值守：命中标记复位、检测器复位、云流关掉
  - 值守里小满开口（2026-12-12 zhp「他一说话别人就可能回」）：与聆听档同一条
    规矩，起播即进对话、说完闲置回人选的闲置档；开关
    AGENT_VOICE_ENTERS_DIALOG 缺省 on（off/shadow=回退档：旧行为）
  - 检测器常开与转写核对（2026-12-12 zhp：「它在值守模式就应该检测」「你最好
    确实是能够转写出小满之后，你再进行切换」）：小满播报期不暂停（开关
    STANDBY_KWS_ALWAYS_ON）；命中只当疑似，云端转写出名字才进对话，否则回
    值守不投（开关 STANDBY_KWS_VERIFY）。两个开关缺省 on（2026-12-12 转正）；
    off=旧行为，各由 env 回退
  - 核对窗的证人资格（2026-12-12 zhp 修复单）：回看补喂的旧音频里没名字的定稿
    不确认也不否决（上一句旧话 1 秒内否决、真名字晚到一行被丢）；名字落在回看
    段里也认；只有命中之后新说的话说完还没名字才算没被叫；到点收口不变
  - 放宽（2026-12-12 zhp「放宽一些」）：核对窗 5s→10s；刚被否决后 30s 内再次命中按
    命中放行；名字匹配不动（近音仍不算——放宽它只放进误触）。两个时长各有 env 回退口
  - 补送口（2026-12-12）：命中后补送云端的回看走补送口，不过云端客户端的节拍闸
    （闸一次性只放 3.1s，回看 3.4~3.6s 的最新 0.3~0.5s 曾被真丢）；活帧照旧过闸
  - 多路错开（2026-12-18 zhp「唤醒词两路，没有其他问题就 OK」）：检测器节拍是固定周期，
    同一段唤醒词落在哪个相位决定响不响（实录重放：一路按读音漏 0~四成，调阈值没用）；
    KwsDetector 多开几条检测流、复位后依次错开起步，任一路响就算；会话侧接口不变
"""
from __future__ import annotations

import struct
import time
from unittest.mock import patch

import numpy as np
import pytest

import infrastructure.perception.web_voice as web_voice
from infrastructure.perception import web_voice as wv_mod
from infrastructure.perception.audio_sense import standby as standby_mod
from infrastructure.perception.audio_sense.standby import KwsDetector
from infrastructure.perception.audio_sense.kws import KeywordHit, SherpaOnnxKWS, _Lane
from infrastructure.perception.config import PerceptionConfig
from infrastructure.perception.voice import settings as voice_settings
from infrastructure.perception.voice.floor import Holder
from infrastructure.perception.web_voice import WebVoiceSession

FRAME_B = 1280          # 40ms @16k/16bit/mono
BACK_B = int(voice_settings.KWS_REPLAY_BACK_S * 32000)


def _frame(i: int) -> bytes:
    """第 i 帧：样本值=帧号（回放内容可逐帧对账）。"""
    return struct.pack("<h", i) * 640


class _FakeKws:
    """关键词探测器替身：累计喂满 hit_after 帧后命中一次，之后不再命中。"""

    def __init__(self, hit_after: int | None = None, keyword: str = "小满"):
        self.hit_after = hit_after
        self.keyword = keyword
        self.fed = 0
        self.rearms = 0
        self.hits = 0

    def feed(self, pcm: bytes) -> str | None:
        self.fed += 1
        if self.hit_after is not None and self.fed == self.hit_after:
            self.hits += 1
            return self.keyword
        return None

    def rearm(self) -> None:
        self.rearms += 1


class _FakeCloud:
    def __init__(self):
        self.fed = bytearray()
        self.session_epoch = 1
        self.finished = False

    def start(self):
        return True

    def feed(self, pcm: bytes):
        self.fed.extend(pcm)

    def finish(self):
        self.finished = True


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "infrastructure.config.get_project_root", lambda: tmp_path, raising=False)
    return PerceptionConfig(enabled=True, asr_provider="glm",
                            stream_asr_provider="volc_sauc")


class _InertRec:
    """哑值守录音（2026-12-21 段起点线）：不给段起点。本文件多数用例锁的是
    「没有段账 → 退固定回看 2s」的老路；段起点行为另有 _SegRec 两条专测。"""

    def feed(self, pcm, vad, tts_active, abs_pos):
        pass

    def hit_onset(self):
        return None


class _SegRec:
    """段账替身：hit_onset 返回测试给的环绝对位。"""

    def __init__(self, onset):
        self.onset = onset

    def feed(self, pcm, vad, tts_active, abs_pos):
        pass

    def hit_onset(self):
        return self.onset


def _standby_session(cfg, pushed, kws: _FakeKws) -> WebVoiceSession:
    """真实会话进值守（kws 档在位）：VAD 恒判人声、无播报、探测器已探明。"""
    with patch.object(WebVoiceSession, "start", return_value=True):
        session = WebVoiceSession("iid-x", config=cfg, push_client=pushed.append)
    session._vad.feed = lambda pcm: True
    session._kws = kws
    session._standby_kind = "kws"
    session._standby_ready = True
    session._standby_rec = _InertRec()
    session.enter_silent_period(minutes=0, persist=True)
    return session


# ── 封装层：同一个词命中两次 ───────────────────────────────────────────────


class _Spot:
    """sherpa KeywordSpotter 替身：按脚本依次返回 get_result。"""

    def __init__(self, results):
        self.results = list(results)
        self.resets = 0

    def is_ready(self, stream):
        return False

    def decode_stream(self, stream):
        pass

    def get_result(self, stream):
        return self.results.pop(0) if self.results else ""

    def reset_stream(self, stream):
        self.resets += 1

    def create_stream(self):
        return _Stream()


class _Stream:
    def accept_waveform(self, rate, audio):
        pass


def _wrapper(results) -> tuple[SherpaOnnxKWS, _Spot]:
    spot = _Spot(results)
    det = SherpaOnnxKWS.__new__(SherpaOnnxKWS)
    det._kws = spot
    det._stream = _Stream()
    det._last_result = ""
    return det, spot


def test_kws_wrapper_reports_the_same_keyword_twice():
    """回归锁：命中后流复位，结果清空——同一个唤醒词第二次出现必须再报。
    旧实现把上次结果一直留着，第二次被「与上次相同」吞掉（值守一晚上只会
    醒一次；12-11 用两段真实录音拼接实测：旧 1 中、新 2 中）。"""
    det, spot = _wrapper(["小满", "", "", "小满", ""])
    frame = np.zeros(640, dtype=np.int16)
    hits = [det.feed(frame) for _ in range(5)]
    assert [h.keyword if h else None for h in hits] == ["小满", None, None, "小满", None]
    assert spot.resets == 2


def test_kws_wrapper_dedupes_same_hit_repeated_by_stream():
    """同一次命中的结果在后续帧重复报出（流没复位干净）→ 不重复上报。"""
    det, _ = _wrapper(["小满", "小满", ""])
    frame = np.zeros(640, dtype=np.int16)
    hits = [det.feed(frame) for _ in range(3)]
    assert [h.keyword if h else None for h in hits] == ["小满", None, None]


def test_kws_detector_adapts_bytes_and_rearms():
    """会话级适配：bytes 帧→int16→spotter；命中返回词；rearm 复位 spotter。"""
    fed = []

    class _S:
        def feed(self, samples):
            fed.append((samples.dtype, samples.size, int(samples[0])))
            return KeywordHit(keyword="小满", raw_text="小满") if len(fed) == 2 else None

        def reset(self):
            fed.append("reset")

    det = KwsDetector(_S(), ["小满"])
    assert det.wake_words == ("小满",)
    assert det.feed(_frame(7)) is None
    assert det.feed(_frame(9) + b"\x01") == "小满"      # 奇数长度：尾字节安全截掉
    assert det.feed(b"") is None
    det.rearm()
    assert fed == [(np.dtype(np.int16), 640, 7), (np.dtype(np.int16), 640, 9), "reset"]


class _LaneStream:
    """一条检测流替身：记下喂过几次；标了 hit 就当听到了唤醒词。"""

    def __init__(self):
        self.fed = 0
        self.hit = False

    def accept_waveform(self, rate, audio):
        self.fed += 1


class _LaneSpot:
    """多检测流的 KeywordSpotter 替身：create_stream 每次给一条新流；流上标了
    hit 就报「小满」；reset_stream 清掉命中并计数。"""

    def __init__(self):
        self.streams = []
        self.resets = 0

    def create_stream(self):
        s = _LaneStream()
        self.streams.append(s)
        return s

    def is_ready(self, stream):
        return False

    def decode_stream(self, stream):
        pass

    def get_result(self, stream):
        return "小满" if stream.hit else ""

    def reset_stream(self, stream):
        self.resets += 1
        stream.hit = False


def test_kws_wrapper_multi_lane_staggers_start_and_reports_any_lane():
    """多路错开（2026-12-18 zhp「唤醒词两路，没有其他问题就 OK」）：模型一份、
    检测流多条；复位后第 i 路晚起步 i×(节拍周期/路数)；每一帧每一路都喂；
    任一路命中就报，只复位命中的那条；reset 全部复位并重新错开。

    Why: 检测器节拍固定周期，同一段唤醒词落在哪个相位决定响不响——一路漏检
    是相位碰运气（实录 7 次成功唤醒的录音按线上 40ms 一帧重放 427 个相位：
    一路漏 11.7%，三路 0.9%；见 voice/settings.py STANDBY_KWS_STREAMS 注）。"""
    spot = _LaneSpot()
    det = SherpaOnnxKWS.__new__(SherpaOnnxKWS)
    det._kws = spot
    det._stream = spot.create_stream()
    det._last_result = ""
    det._lanes = [_Lane(spot.create_stream()) for _ in range(2)]
    det._stagger()
    assert det.streams == 3
    frame = np.zeros(640, dtype=np.int16)                 # 1280 字节 = 40ms
    step_b = SherpaOnnxKWS.BEAT_S / 3 * SherpaOnnxKWS._BYTES_PER_S     # 0.533s
    first_fed = [-(-int(i * step_b) // frame.nbytes) for i in range(3)]  # 让过的按整帧算
    assert step_b / 32000 <= first_fed[1] * 0.04 < step_b / 32000 + 0.04
    n = 50                                                 # 2s：三路都起过步
    assert all(det.feed(frame) is None for _ in range(n))
    assert [s.fed for s in spot.streams] == [n - f for f in first_fed]
    spot.streams[2].hit = True                             # 第 3 路听到唤醒词
    assert det.feed(frame).keyword == "小满"
    assert spot.resets == 1                                # 只复位命中的那条
    for _ in range(10):
        assert det.feed(frame) is None                     # 同一次命中不重复报；三路照常每帧都喂
    assert [s.fed for s in spot.streams] == [n + 11 - f for f in first_fed]
    det.reset()
    assert spot.resets == 4
    base = [s.fed for s in spot.streams]
    for _ in range(40):                                    # 1.6s：三路都重新起过步
        det.feed(frame)
    assert [s.fed - b for s, b in zip(spot.streams, base)] == [40 - f for f in first_fed]   # 重新错开，起点同上


def test_build_kws_detector_opens_configured_streams(tmp_path, monkeypatch):
    """构建时按路数开检测流：env DIGITAL_LIFE_STANDBY_KWS_STREAMS 覆盖，非法值
    回缺省，夹在 1~4；显式 streams 优先。模型只建一份。"""
    model = tmp_path / "kws-model"
    model.mkdir()
    (model / "tokens.txt").write_text("x\niǎo\nm\nǎn\n", encoding="utf-8")
    made = []

    class _Spot:
        def __init__(self, model_dir, kf, *, keywords_threshold, streams=1):
            made.append((keywords_threshold, streams))

        def feed(self, samples):
            return None

        def reset(self):
            pass

    monkeypatch.setattr(standby_mod, "default_model_dir", lambda: model)
    monkeypatch.setattr(standby_mod, "kws_keywords_path",
                        lambda md, words: tmp_path / "keywords.txt")
    monkeypatch.setattr("infrastructure.perception.audio_sense.kws.SherpaOnnxKWS", _Spot)
    default = int(voice_settings.STANDBY_KWS_STREAMS)
    for env, want in (("3", 3), ("0", 1), ("9", 4), ("abc", default), (None, default)):
        if env is None:
            monkeypatch.delenv("DIGITAL_LIFE_STANDBY_KWS_STREAMS", raising=False)
        else:
            monkeypatch.setenv("DIGITAL_LIFE_STANDBY_KWS_STREAMS", env)
        made.clear()
        det = standby_mod.build_kws_detector("iid", ["小满"], threshold=0.25)
        assert det is not None and made == [(0.25, want)]      # 一次构造 = 一份模型
    made.clear()
    standby_mod.build_kws_detector("iid", ["小满"], threshold=0.25, streams=1)
    assert made == [(0.25, 1)]


# ── 选型 ───────────────────────────────────────────────────────────────────


def test_detector_default_kws_then_hotword_then_cloud(cfg, monkeypatch):
    """缺省 kws；构建不起来降 hotword 并告警；两档都不行才让值守退回云流。"""
    monkeypatch.setenv("DIGITAL_LIFE_STANDBY_DETECTOR", "kws")
    kws = _FakeKws()
    built = []

    def _build(iid, words, *, threshold):
        built.append((iid, tuple(words), threshold))
        return kws
    with patch.object(WebVoiceSession, "start", return_value=True):
        session = WebVoiceSession("iid-x", config=cfg, push_client=[])
    session._silent_keywords = ["小满"]
    monkeypatch.setattr(standby_mod, "build_kws_detector", _build)

    assert session._standby_detector_ready() is True
    assert session._standby_kind == "kws" and session._kws is kws
    assert built == [("iid-x", ("小满",), voice_settings.STANDBY_KWS_THRESHOLD)]
    # 探明一次不再重建
    assert session._standby_detector_ready() is True and len(built) == 1

    alerts = []
    monkeypatch.setattr(wv_mod, "_report_alert",
                        lambda kind, msg, iid="": alerts.append(kind))
    monkeypatch.setattr(standby_mod, "build_kws_detector",
                        lambda iid, words, *, threshold: None)

    def _session2():
        with patch.object(WebVoiceSession, "start", return_value=True):
            return WebVoiceSession("iid-x", config=cfg, push_client=[])
    s2 = _session2()
    s2._silent_keywords = ["小满"]
    monkeypatch.setattr(type(s2), "_standby_local_active", lambda self: True)
    assert s2._standby_detector_ready() is True
    assert s2._standby_kind == "hotword"                 # 降 hotword（不聋）
    assert alerts == ["standby_kws_off"]

    s3 = _session2()
    s3._silent_keywords = ["小满"]
    monkeypatch.setattr(type(s3), "_standby_local_active", lambda self: False)
    assert s3._standby_detector_ready() is False         # 两档都不行：退回云流+句级哨兵
    assert s3._standby_kind is None


def test_detector_env_overrides_and_skips_kws_build(cfg, monkeypatch):
    """env 钉 hotword → 不碰 kws 构建（canary）。"""
    with patch.object(WebVoiceSession, "start", return_value=True):
        session = WebVoiceSession("iid-x", config=cfg, push_client=[])
    monkeypatch.setattr(standby_mod, "build_kws_detector",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("hotword 档不该构建 kws")))
    monkeypatch.setattr(type(session), "_standby_local_active", lambda self: True)
    assert session._standby_detector_ready() is True
    assert session._standby_kind == "hotword"


def test_detector_config_and_env_precedence(monkeypatch, tmp_path):
    """env > 实例配置 perception.standby.detector > 缺省 kws。"""
    monkeypatch.delenv("DIGITAL_LIFE_STANDBY_DETECTOR", raising=False)
    cfgs = {"a": {"perception": {"standby": {"detector": "hotword"}}},
            "b": {"perception": {"standby": {"detector": "kws"}}},
            "c": {"perception": {"standby": {"detector": "啥"}}},
            "d": {}}
    monkeypatch.setattr("infrastructure.perception.voice_router.read_instance_perception_config",
                        lambda iid: cfgs[iid])
    assert [standby_mod.standby_detector(i) for i in "abcd"] == [
        "hotword", "kws", "kws", "kws"]
    monkeypatch.setenv("DIGITAL_LIFE_STANDBY_DETECTOR", "KWS ")
    assert standby_mod.standby_detector("a") == "kws"


def test_standby_detector_config_read_failure_falls_back(monkeypatch):
    """配置读不出来（实例配置文件缺失等）→ 缺省 kws，不抛。"""
    monkeypatch.delenv("DIGITAL_LIFE_STANDBY_DETECTOR", raising=False)

    def _boom(iid):
        raise FileNotFoundError(iid)
    monkeypatch.setattr("infrastructure.perception.voice_router.read_instance_perception_config",
                        _boom)
    assert standby_mod.standby_detector("x") == "kws"


# ── 值守命中链 ─────────────────────────────────────────────────────────────


def test_standby_kws_never_opens_cloud_before_hit(cfg):
    """值守待机：人声帧持续进来也不开云（不转写、不上云），全帧进检测器。"""
    pushed: list = []
    kws = _FakeKws(hit_after=None)
    session = _standby_session(cfg, pushed, kws)
    kicks = []
    with patch.object(session, "_kick_reopen", lambda: kicks.append(1)):
        for i in range(40):
            session.feed_pcm(_frame(i))
    assert kws.fed == 40                    # 全帧喂（不只人声帧——这里恰好都是）
    assert session._in_standby() is True
    assert kicks == []
    assert session._stream is None
    assert session._closed_onset_ring_pos is None   # 值守期断流锚不做账


def test_kws_hit_switches_to_dialog_and_replays_wake_utterance(cfg, monkeypatch):
    """命中=唤醒（核对档关着的旧行为，回退档）：切对话态、停喂检测器、回看
    KWS_REPLAY_BACK_S 起补喂云端（另叠通用余量），之后帧照常走对话路。"""
    monkeypatch.setenv("ASR_STANDBY_KWS_VERIFY", "off")
    pushed: list = []
    hit_frame = 300                                  # 第 300 帧（12s）命中：回看起点扣余量仍为正
    kws = _FakeKws(hit_after=hit_frame + 1)
    session = _standby_session(cfg, pushed, kws)
    kicks = []
    cloud = _FakeCloud()
    patcher = patch.object(session, "_kick_reopen", lambda: kicks.append(1))
    with patcher:
        for i in range(hit_frame + 1):
            session.feed_pcm(_frame(i))
        ring_end = (hit_frame + 1) * FRAME_B
        assert kws.hits == 1
        assert session._in_silent() is False                       # 命中即进对话
        assert {"type": "silent_exit", "trigger": "唤醒词"} in pushed
        assert session._closed_onset_ring_pos == ring_end - BACK_B  # 回看起点
        assert kicks                                            # 命中即请求开云
        for i in range(hit_frame + 1, hit_frame + 4):               # 命中后不再喂检测器
            session.feed_pcm(_frame(i))
        assert kws.fed == hit_frame + 1
        assert session._wake_gate_permits(_frame(999), True) is True   # 对话态：放行

    # 云流就绪：从「回看起点 - 通用余量」起整段补喂，接到环尾
    session._new_cloud_stream = lambda: cloud
    session._reopen_stream()
    onset = ring_end - BACK_B
    start = onset - voice_settings.REPLAY_MARGIN_B
    assert start > 0 and start % FRAME_B == 0                   # 落在帧边界上（221 帧）
    ring = b"".join(_frame(i) for i in range(hit_frame + 4))
    assert session._stream is cloud
    assert bytes(cloud.fed) == ring[start:]
    assert session._stream_zero_ring_byte == start
    assert session._closed_onset_ring_pos is None


def test_kws_hit_replays_from_the_recorded_segment_start(cfg, monkeypatch):
    """值守录音记了段账：命中回放从「这句话所在段的起点」起，不再固定回看 2s
    （zhp 2026-12-19「转写的时候，基于前面的 vad 分段还是啥的做分割」）——
    整句进云端核对，不再只有名字前两秒。"""
    monkeypatch.setenv("ASR_STANDBY_KWS_VERIFY", "off")
    pushed: list = []
    kws = _FakeKws(hit_after=301)
    session = _standby_session(cfg, pushed, kws)
    session._standby_rec = _SegRec(250 * FRAME_B)       # 这句话的段从第 250 帧起
    with patch.object(session, "_kick_reopen", lambda: None):
        for i in range(301):
            session.feed_pcm(_frame(i))
    assert session._closed_onset_ring_pos == 250 * FRAME_B   # 段起点，不是回看 2s


def test_kws_hit_replay_falls_back_when_segment_point_left_the_ring(cfg, monkeypatch):
    """段账给的位已不在环里（比如段早被 120s 环窗淘汰）→ 退固定回看，
    不能拿一个够不着的位当回放起点。"""
    monkeypatch.setenv("ASR_STANDBY_KWS_VERIFY", "off")
    pushed: list = []
    kws = _FakeKws(hit_after=301)
    session = _standby_session(cfg, pushed, kws)
    session._standby_rec = _SegRec(10 ** 12)            # 远超环窗的位
    with patch.object(session, "_kick_reopen", lambda: None):
        for i in range(301):
            session.feed_pcm(_frame(i))
    ring_end = 301 * FRAME_B
    assert session._closed_onset_ring_pos == ring_end - BACK_B


def test_kws_hit_replays_inside_open_stream_without_reopen(cfg, monkeypatch):
    """云流恰好在位（进值守时关流在途等）：锁内直接补喂，省一次开流握手；
    触发命中的那一帧不喂两次。（核对档关着的旧行为）"""
    monkeypatch.setenv("ASR_STANDBY_KWS_VERIFY", "off")
    pushed: list = []
    kws = _FakeKws(hit_after=120)                    # 第 120 次喂（帧 119）命中
    session = _standby_session(cfg, pushed, kws)
    cloud = _FakeCloud()
    session._stream = cloud
    session._stream_creating = False
    kicks = []
    with patch.object(session, "_kick_reopen", lambda: kicks.append(1)):
        for i in range(123):
            session.feed_pcm(_frame(i))
    assert kws.hits == 1 and kicks == []
    ring = b"".join(_frame(i) for i in range(123))
    # 回看段+其后活帧，逐字节等于环账的那一段：顺序不乱、预滚没有被「门开」
    # 再补喂一遍（12-11 自测抓到的双喂）
    assert bytes(cloud.fed) == ring[120 * FRAME_B - BACK_B:]
    assert session._preroll == bytearray()


def test_kws_hit_while_stream_closing_waits_for_reopen(cfg, monkeypatch):
    """关流在途（_stream_creating）：不往要关的流里灌；回看起点留着，交给
    之后每帧续发的重开（余晖已刷新，开流不靠 VAD 恰好认出这段话）。"""
    monkeypatch.setenv("ASR_STANDBY_KWS_VERIFY", "off")
    pushed: list = []
    kws = _FakeKws(hit_after=120)
    session = _standby_session(cfg, pushed, kws)
    session._stream = _FakeCloud()          # 还没被关流线程摘掉
    session._stream_creating = True
    kicks = []
    with patch.object(session, "_kick_reopen", lambda: kicks.append(1)):
        for i in range(120):
            session.feed_pcm(_frame(i))
    assert kws.hits == 1
    assert session._closed_onset_ring_pos == 120 * FRAME_B - BACK_B   # 起点留着
    assert kicks                                            # 重开请求已发（creating 守卫先挡，之后每帧续发）
    # 关流线程完成 → 重开：从回看起点扣余量起整段补喂，关流在途期间进旧流
    # 的那几帧也在环账里，一句不丢
    cloud = _FakeCloud()
    session._new_cloud_stream = lambda: cloud
    session._stream = None
    session._stream_creating = False
    session._reopen_stream()
    ring = b"".join(_frame(i) for i in range(120))
    assert bytes(cloud.fed) == ring[120 * FRAME_B - BACK_B - voice_settings.REPLAY_MARGIN_B:]


def test_kws_wake_bypasses_murky_gate_and_keeps_replay_anchor(cfg, monkeypatch):
    """唤醒句在途不过糊声门（强制模式下）：远场喊名声音小，若被当成「远处
    微弱声」拦掉还会作废断流锚——叫醒了却没人应。关键词命中就是在叫我。"""
    monkeypatch.setenv("ASR_GATE_MODE", "enforce")
    monkeypatch.setenv("ASR_STANDBY_KWS_VERIFY", "off")
    pushed: list = []
    kws = _FakeKws(hit_after=150)
    session = _standby_session(cfg, pushed, kws)
    onset = 150 * FRAME_B - BACK_B
    with patch.object(session, "_kick_reopen"):
        for i in range(150):
            session.feed_pcm(_frame(i))
        assert session._closed_onset_ring_pos == onset
        quiet = struct.pack("<h", 3) * 640           # 近乎静音的人声帧（余晖内照走门）
        for _ in range(30):                          # 过了下判所需的 300ms
            session.feed_pcm(quiet)
    assert session._wake_gate_blocked is False       # 没被糊声门拦
    assert session._closed_onset_ring_pos == onset   # 回看起点没被作废
    assert session._in_silent() is False


def test_wake_utterance_delivered_by_dialog_rules_without_wrapper(cfg, monkeypatch):
    """唤醒句按对话规则投：普通 perception_signal、正文就是这句话——没有
    「你刚从静默期返回…」的汇总包裹（那是聆听档背景汇总的格式）。"""
    monkeypatch.setenv("ASR_STANDBY_KWS_VERIFY", "off")
    pushed: list = []
    kws = _FakeKws(hit_after=20)
    session = _standby_session(cfg, pushed, kws)
    with patch.object(session, "_kick_reopen"), patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        return_value=7,
    ) as mock_emit, patch.object(web_voice, "is_tts_active", return_value=False):
        for i in range(21):
            session.feed_pcm(_frame(i))
        session._on_sentence("小满，在吗。")
        session._flush_pending(force=True)
    assert mock_emit.call_count == 1
    assert mock_emit.call_args.args[1] == "说话人：小满，在吗。"
    assert session._silent_buf == []


def test_kws_paused_while_agent_speaks_and_rearms_on_resume(cfg, monkeypatch):
    """播报期暂停检测（TTS 念到自己的名字不该把自己叫醒）；恢复时先复位
    检测流再继续。（常开档关着的旧行为，回退档）"""
    monkeypatch.setenv("ASR_STANDBY_KWS_ALWAYS_ON", "off")
    pushed: list = []
    kws = _FakeKws(hit_after=3)
    session = _standby_session(cfg, pushed, kws)
    base = kws.rearms                              # 进值守时复位过一次
    monkeypatch.setattr(web_voice, "is_tts_active", lambda iid: True)
    session.feed_pcm(_frame(0))
    session.feed_pcm(_frame(1))
    assert kws.fed == 0 and session._kws_paused is True
    monkeypatch.setattr(web_voice, "is_tts_active", lambda iid: False)
    session.feed_pcm(_frame(2))
    assert kws.rearms == base + 1 and kws.fed == 1  # 恢复时复位一次，接缝不喂
    session.feed_pcm(_frame(3))
    assert kws.rearms == base + 1 and kws.fed == 2


def test_kws_runtime_error_degrades_to_hotword_and_alerts(cfg, monkeypatch):
    """检测器运行出错：告警、本会话不再重建 kws、降 hotword（不聋）。"""
    pushed: list = []
    session = _standby_session(cfg, pushed, _FakeKws())

    class _Broken:
        def feed(self, pcm):
            raise RuntimeError("onnx exploded")

        def rearm(self):
            pass
    session._kws = _Broken()
    monkeypatch.setenv("DIGITAL_LIFE_STANDBY_DETECTOR", "kws")
    alerts = []
    monkeypatch.setattr(wv_mod, "_report_alert",
                        lambda kind, msg, iid="": alerts.append(kind))
    builds = []
    monkeypatch.setattr(standby_mod, "build_kws_detector",
                        lambda *a, **k: builds.append(1) or _FakeKws())
    monkeypatch.setattr(type(session), "_standby_local_active", lambda self: True)
    session.feed_pcm(_frame(0))
    assert alerts == ["standby_kws_error"]
    assert session._kws is None and session._kws_broken is True
    # 重新探明：直接落 hotword，不再试 kws
    assert session._standby_detector_ready() is True
    assert session._standby_kind == "hotword" and builds == []


# ── 进出值守 ───────────────────────────────────────────────────────────────


def test_enter_standby_resets_hit_and_closes_cloud_stream(cfg):
    """进值守：命中标记清零、检测器复位、云流异步关掉（不转写不上云）。"""
    pushed: list = []
    kws = _FakeKws()
    with patch.object(WebVoiceSession, "start", return_value=True):
        session = WebVoiceSession("iid-x", config=cfg, push_client=pushed.append)
    session._kws = kws
    session._standby_kind = "kws"
    session._standby_ready = True
    session._kws_woke = True
    session._kws_paused = True
    session._stream = _FakeCloud()
    session._stream_creating = False
    closes = []
    with patch.object(session, "_kick_idle_close", lambda: closes.append(1)):
        session.enter_silent_period(minutes=0, persist=True)
    assert closes == [1]
    assert session._kws_woke is False and session._kws_paused is False
    assert kws.rearms == 1
    assert session._in_standby() is True


def test_enter_listen_keeps_cloud_stream_and_detector_idle(cfg):
    """进聆听：云端照常转写（流留着），关键词检测器不参战。"""
    pushed: list = []
    kws = _FakeKws()
    with patch.object(WebVoiceSession, "start", return_value=True):
        session = WebVoiceSession("iid-x", config=cfg, push_client=pushed.append)
    session._kws = kws
    session._standby_kind = "kws"
    session._standby_ready = True
    session._stream = _FakeCloud()
    session._stream_creating = False
    with patch.object(session, "_kick_idle_close",
                      lambda: (_ for _ in ()).throw(AssertionError("聆听不该关流"))):
        session.enter_silent_period(minutes=0, persist=False)
    session._vad.feed = lambda pcm: True
    for i in range(5):
        session.feed_pcm(_frame(i))
    assert kws.fed == 0 and kws.rearms == 0
    assert session._in_standby() is False and session._in_silent() is True


def test_standby_note_names_the_mode(cfg, monkeypatch):
    """下行提示按档说话（页面上看得见自己在哪一档）。"""
    pushed: list = []
    with patch.object(WebVoiceSession, "start", return_value=True):
        session = WebVoiceSession("iid-x", config=cfg, push_client=pushed.append)
    session._silent_keywords = ["小满"]
    monkeypatch.setattr(type(session), "_standby_detector_ready", lambda self: False)
    session.enter_silent_period(minutes=0, persist=True, reason="人选")
    session.enter_silent_period(minutes=0, persist=False, reason="人选")
    notes = [m["note"] for m in pushed if m.get("type") == "silent_enter"]
    assert notes == [
        "🔕 值守开始（人选；本地待机不上云，喊「小满」才进对话）",
        "🔇 聆听开始（人选；照常转写记录，喊「小满」才进对话）",
    ]
    assert [m["persist"] for m in pushed if m.get("type") == "silent_enter"] == [True, False]


# ── 值守里小满开口（2026-12-12 zhp：「他一说话别人就可能回，那不进对话模式
# 进啥」）：与聆听档同一条规矩，起播即进对话 ────────────────────────────────
#
# 实锤：2026-12-12 01:32:37 zhp 切值守，9 秒后小满开口说了 72 秒——值守不退，
# 本地检测器又按防自唤醒暂停、云端转写进档即关，这 60 多秒怎么喊都没反应。
# 开关 voice_settings.AGENT_VOICE_ENTERS_DIALOG：on=进对话（缺省，2026-12-12
# 转正）/ off=旧行为 / shadow=旧行为+留痕（两个都是回退档）。


def _floor_armed(session: WebVoiceSession) -> None:
    """按 hub 的真实路径下发设置（发言权模型接管判定门），音频下发不外推。"""
    session._push_binary = lambda wav: None
    session.apply_settings({**voice_settings.DEFAULT_SETTINGS, "gates": "floor"})


def _agent_utterance(session: WebVoiceSession) -> None:
    """小满一轮新发言：一段真实下发（进待播队列）+ 壳上报起播（发言权到小满）。"""
    assert session.push_tts_audio(b"w", "我看一下", 0) is True
    session.note_browser_playback(True)
    assert session._core.holder is Holder.AGENT


def _shadow_lines(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if "agent voice in standby" in r.getMessage()]


def test_standby_agent_voice_default_is_on(cfg, monkeypatch, caplog):
    """缺省 on（2026-12-12 转正）：值守里小满一开口就进对话，不留影子痕。"""
    import logging
    monkeypatch.delenv("ASR_AGENT_VOICE_DIALOG", raising=False)
    assert voice_settings.AGENT_VOICE_ENTERS_DIALOG == "on"
    pushed: list = []
    session = _standby_session(cfg, pushed, _FakeKws(hit_after=3))
    _floor_armed(session)
    with caplog.at_level(logging.INFO, logger="infrastructure.perception.web_voice"):
        _agent_utterance(session)
    assert session._in_standby() is False
    assert [m["trigger"] for m in pushed if m.get("type") == "silent_exit"] == ["模型开口"]
    assert _shadow_lines(caplog) == []


def test_standby_agent_voice_shadow_keeps_old_behavior_with_trace(cfg, monkeypatch, caplog):
    """回退档 shadow：值守里小满开口仍是旧行为（不退），只多留痕。"""
    import logging
    monkeypatch.setenv("ASR_AGENT_VOICE_DIALOG", "shadow")
    pushed: list = []
    session = _standby_session(cfg, pushed, _FakeKws(hit_after=3))
    _floor_armed(session)
    with caplog.at_level(logging.INFO, logger="infrastructure.perception.web_voice"):
        _agent_utterance(session)
        assert session._in_standby() is True
        session.note_browser_playback(False)       # 整条发言播完：发言权归还
        _agent_utterance(session)                  # 又一轮开口：还是只留痕
        assert session._in_standby() is True
    lines = _shadow_lines(caplog)
    assert len(lines) == 2 and all("[shadow]" in m for m in lines)
    assert not [m for m in pushed if m.get("type") == "silent_exit"]


def test_standby_agent_voice_off_is_the_old_behavior(cfg, monkeypatch, caplog):
    """回退口 env ASR_AGENT_VOICE_DIALOG=off：不退，也不留痕。"""
    import logging
    monkeypatch.setenv("ASR_AGENT_VOICE_DIALOG", "off")
    session = _standby_session(cfg, [], _FakeKws(hit_after=3))
    _floor_armed(session)
    with caplog.at_level(logging.INFO, logger="infrastructure.perception.web_voice"):
        _agent_utterance(session)
        assert session._in_standby() is True
    assert _shadow_lines(caplog) == []


def test_standby_agent_voice_enters_dialog_when_on(cfg, monkeypatch):
    """开：值守里小满一开口就进对话（trigger=模型开口），之后按对话规矩走——
    本地检测器不再吃帧，人一出声就照常请求云端转写（能插话）。"""
    monkeypatch.setenv("ASR_AGENT_VOICE_DIALOG", "on")
    pushed: list = []
    kws = _FakeKws(hit_after=3)
    session = _standby_session(cfg, pushed, kws)
    _floor_armed(session)
    _agent_utterance(session)
    assert session._in_standby() is False and session._in_silent() is False
    assert [m["trigger"] for m in pushed if m.get("type") == "silent_exit"] == ["模型开口"]
    kicks: list = []
    with patch.object(session, "_kick_reopen", lambda: kicks.append(1)):
        for i in range(5):                          # 小满在说，人这边出声
            session.feed_pcm(_frame(i))
    assert kws.fed == 0                             # 本地耳朵下班
    assert len(kicks) >= 5                          # 对话档：人声帧照常请求开云流


def test_standby_agent_voice_returns_to_selected_standby_when_idle(cfg, monkeypatch):
    """开：进对话不改「人选的闲置档」——小满说完、闲置到点，回值守重新上岗。"""
    monkeypatch.setenv("ASR_AGENT_VOICE_DIALOG", "on")
    kws = _FakeKws()
    session = _standby_session(cfg, [], kws)
    _floor_armed(session)
    _agent_utterance(session)
    assert session._rest_persist_now() is True      # 选定的还是值守
    session._last_agent_spoke_at = 0.0
    session._voice_epoch_at = 0.0
    session._dialogue_entered_at = time.time() - voice_settings.SILENT_AUTO_S - 1
    session._maybe_auto_silent()
    assert session._in_standby() is True
    assert kws.rearms >= 2                          # 回值守：检测器复位重新上岗


def test_standby_agent_voice_same_utterance_tail_stays_standby(cfg, monkeypatch):
    """开：12-07 那条口径对值守同样成立——同一条发言里后面的段不算开口（发言权
    本来就在小满手里）：小满说着说着档位切到值守，这条发言的尾巴照播、不退。"""
    monkeypatch.setenv("ASR_AGENT_VOICE_DIALOG", "on")
    pushed: list = []
    session = _standby_session(cfg, pushed, _FakeKws())
    _floor_armed(session)
    session.end_silent_period(trigger="x")
    _agent_utterance(session)                          # 第一段在播：发言权到小满
    assert session.push_tts_audio(b"w", "你再想想", 1) is True   # 尾巴进待播队列
    session.enter_silent_period(minutes=0, persist=True)   # 小满在说话时档位切到值守
    session.note_browser_playback(False)               # 第一段播完（还有待播：不换人）
    assert session._core.holder is Holder.AGENT
    session.note_browser_playback(True)                # 尾巴起播：不算开口
    assert session._in_standby() is True
    # 唯一一次退出是测试自己那次手动退出；尾巴起播没有产生「模型开口」
    assert [m["trigger"] for m in pushed if m.get("type") == "silent_exit"] == ["x"]


def test_standby_agent_voice_listen_mode_unaffected(cfg, monkeypatch):
    """开：聆听档本来就是「小满开口进对话」，开关不影响它。"""
    monkeypatch.setenv("ASR_AGENT_VOICE_DIALOG", "on")
    pushed: list = []
    with patch.object(WebVoiceSession, "start", return_value=True):
        session = WebVoiceSession("iid-x", config=cfg, push_client=pushed.append)
    _floor_armed(session)
    session.enter_silent_period(minutes=0, persist=False)
    _agent_utterance(session)
    assert session._in_silent() is False
    assert [m["trigger"] for m in pushed if m.get("type") == "silent_exit"] == ["模型开口"]


# ── 值守检测器常开（2026-12-12 zhp：「本地检测器只跟它的状态有关系，它在值守
# 模式就应该检测」）：小满播报期不再暂停 ──────────────────────────────────────
# 实锤：12-12 01:32 切值守 9 秒后小满开口说了 72 秒，检测器按防自唤醒全程暂停、
# 云端转写进档即关，三阵喊声（麦克风峰值 0.70）零命中。开关
# voice_settings.STANDBY_KWS_ALWAYS_ON：on=常开（缺省，2026-12-12 转正）/ off=旧行为。


def test_kws_always_on_keeps_listening_while_agent_speaks(cfg, monkeypatch):
    """开：小满在播报，检测器照吃每一帧，不暂停、不复位。"""
    monkeypatch.setenv("ASR_STANDBY_KWS_ALWAYS_ON", "on")
    pushed: list = []
    kws = _FakeKws(hit_after=None)
    session = _standby_session(cfg, pushed, kws)
    base = kws.rearms
    monkeypatch.setattr(web_voice, "is_tts_active", lambda iid: True)
    for i in range(6):
        session.feed_pcm(_frame(i))
    assert kws.fed == 6 and session._kws_paused is False
    assert kws.rearms == base and session._in_standby() is True


def test_kws_always_on_hit_during_playback_still_wakes(cfg, monkeypatch):
    """开：播报期里的命中照样算（核对档关着=命中即进对话）。"""
    monkeypatch.setenv("ASR_STANDBY_KWS_ALWAYS_ON", "on")
    monkeypatch.setenv("ASR_STANDBY_KWS_VERIFY", "off")
    pushed: list = []
    kws = _FakeKws(hit_after=3)
    session = _standby_session(cfg, pushed, kws)
    monkeypatch.setattr(web_voice, "is_tts_active", lambda iid: True)
    with patch.object(session, "_kick_reopen"):
        for i in range(4):
            session.feed_pcm(_frame(i))
    assert kws.hits == 1 and session._in_standby() is False
    assert {"type": "silent_exit", "trigger": "唤醒词"} in pushed


# ── 命中后的转写核对（2026-12-12 zhp：「你最好确实是能够转写出小满之后，你再
# 进行切换」）─────────────────────────────────────────────────────────────────
# 检测器只负责「好像有人叫」：听到就开云端转写这句，转写里出现名字（原字或
# 完全同音）才进对话；那句话说完了也没出现=没被叫，不投、回值守；云端始终
# 没到过位=按命中放行。实锤：上线以来 13 次命中 5 次听错（近音「小马/小班」，
# 还有连近似音都没有的），命中即进对话让那些话全投了进去（12-12 09:35 一次
# 误触，之后 3 分钟里 7 句话全成了事件）。开关 voice_settings.STANDBY_KWS_VERIFY：
# on=核对（缺省，2026-12-12 转正）/ off=旧行为（命中即进对话，回退档）。


def _verify_session(cfg, pushed, kws, monkeypatch) -> WebVoiceSession:
    """核对档开着的值守会话（唤醒词=小满）。"""
    monkeypatch.setenv("ASR_STANDBY_KWS_VERIFY", "on")
    session = _standby_session(cfg, pushed, kws)
    session._silent_keywords = ["小满"]
    return session


def _feed_until_hit(session: WebVoiceSession, hit_frame: int, kick=None) -> None:
    """喂到命中那一帧（检测器第 hit_frame+1 次喂命中）。"""
    with patch.object(session, "_kick_reopen", kick or (lambda: None)):
        for i in range(hit_frame + 1):
            session.feed_pcm(_frame(i))


def _no_tts_and_emit(pushed_emit: list):
    """无播报 + 投递出口打桩（只记正文）。"""
    return (
        patch.object(web_voice, "is_tts_active", return_value=False),
        patch("infrastructure.perception.voice_router.emit_segment_to_instance",
              side_effect=lambda iid, text, *a, **k: pushed_emit.append(text) or 7),
    )


def test_kws_verify_defaults_are_on(monkeypatch):
    """缺省=新行为（2026-12-12 转正）；回退口 env ASR_STANDBY_KWS_VERIFY /
    ASR_STANDBY_KWS_ALWAYS_ON，非法值回落缺省档。"""
    monkeypatch.delenv("ASR_STANDBY_KWS_VERIFY", raising=False)
    monkeypatch.delenv("ASR_STANDBY_KWS_ALWAYS_ON", raising=False)
    assert voice_settings.STANDBY_KWS_VERIFY == "on"
    assert voice_settings.STANDBY_KWS_ALWAYS_ON == "on"
    assert WebVoiceSession._kws_verify_mode() is True
    assert WebVoiceSession._kws_always_on() is True
    monkeypatch.setenv("ASR_STANDBY_KWS_VERIFY", "off")
    assert WebVoiceSession._kws_verify_mode() is False
    monkeypatch.setenv("ASR_STANDBY_KWS_ALWAYS_ON", "off")
    assert WebVoiceSession._kws_always_on() is False
    monkeypatch.setenv("ASR_STANDBY_KWS_VERIFY", "啥")
    assert WebVoiceSession._kws_verify_mode() is True       # 非法值回落缺省档
    monkeypatch.setenv("ASR_STANDBY_KWS_ALWAYS_ON", "啥")
    assert WebVoiceSession._kws_always_on() is True


def test_kws_verify_hit_opens_cloud_but_stays_standby(cfg, monkeypatch):
    """开：命中只当疑似——请求开云端转写、回看起点照旧，档位留在值守。"""
    pushed: list = []
    hit_frame = 300
    kws = _FakeKws(hit_after=hit_frame + 1)
    session = _verify_session(cfg, pushed, kws, monkeypatch)
    kicks: list = []
    _feed_until_hit(session, hit_frame, lambda: kicks.append(1))
    assert kws.hits == 1 and kicks
    assert session._in_standby() is True                  # 还没进对话
    assert not [m for m in pushed if m.get("type") == "silent_exit"]
    assert session._kws_verify_at > 0
    assert session._closed_onset_ring_pos == (hit_frame + 1) * FRAME_B - BACK_B
    for i in range(hit_frame + 1, hit_frame + 4):         # 核对期：检测器不吃帧
        session.feed_pcm(_frame(i))
    assert kws.fed == hit_frame + 1
    # 帧放行去云端（不经糊声门）；值守期不做闲置关流（核对窗自己收口）
    with patch.object(session, "_kick_idle_close",
                      lambda: (_ for _ in ()).throw(AssertionError("核对期不该闲置关流"))):
        session._stream = _FakeCloud()
        session.feed_pcm(_frame(hit_frame + 4))
    assert session._kws_verify_cloud is True              # 云端到过位
    assert session._in_standby() is True


def test_kws_verify_replays_lookback_and_feeds_live_frames(cfg, monkeypatch):
    """开：云流就绪后从「回看起点 - 通用余量」起整段补喂，之后活帧照常进云；
    全程档位仍是值守——名字转写出来之前不进对话。"""
    pushed: list = []
    hit_frame = 300
    kws = _FakeKws(hit_after=hit_frame + 1)
    session = _verify_session(cfg, pushed, kws, monkeypatch)
    _feed_until_hit(session, hit_frame)
    cloud = _FakeCloud()
    session._new_cloud_stream = lambda: cloud
    session._reopen_stream()
    onset = (hit_frame + 1) * FRAME_B - BACK_B
    start = onset - voice_settings.REPLAY_MARGIN_B
    for i in range(hit_frame + 1, hit_frame + 4):
        session.feed_pcm(_frame(i))
    ring = b"".join(_frame(i) for i in range(hit_frame + 4))
    assert bytes(cloud.fed) == ring[start:]
    assert session._in_standby() is True
    assert session._kws_verify_at > 0


def test_kws_verify_partial_without_name_is_not_shown(cfg, monkeypatch):
    """开：核对期里没名字的草稿不上屏、不入队、不判打断（长句不用等到句末）。"""
    pushed: list = []
    kws = _FakeKws(hit_after=20)
    session = _verify_session(cfg, pushed, kws, monkeypatch)
    _feed_until_hit(session, 20)
    session._on_partial("那个")
    session._on_partial("那个你帮我")
    assert not [m for m in pushed if m.get("type") == "partial"]
    assert not session._buf.pending_content()
    assert session._in_standby() is True and session._kws_verify_at > 0


def test_kws_verify_confirms_on_partial_then_delivers_by_dialog_rules(cfg, monkeypatch):
    """开：草稿里转写出名字=当场进对话；这句话按对话规则投（普通格式、无包裹）。"""
    pushed: list = []
    emitted: list = []
    kws = _FakeKws(hit_after=20)
    session = _verify_session(cfg, pushed, kws, monkeypatch)
    _feed_until_hit(session, 20)
    p1, p2 = _no_tts_and_emit(emitted)
    with p1, p2:
        session._on_partial("小")
        assert session._in_standby() is True               # 「小」一个字：还没定
        session._on_partial("小满，在吗")
        assert session._in_standby() is False              # 名字出来了：进对话
        assert [m["trigger"] for m in pushed if m.get("type") == "silent_exit"] == ["唤醒词"]
        assert session._kws_woke is True and session._kws_verify_at == 0
        assert [m["text"] for m in pushed if m.get("type") == "partial"] == ["小满，在吗"]
        session._on_sentence("小满，在吗。")
        session._flush_pending(force=True)
    assert emitted == ["说话人：小满，在吗。"]
    assert session._silent_buf == []                       # 不进背景账


def test_kws_verify_confirms_on_definite(cfg, monkeypatch):
    """开：只喊了一声「小满」（没有后续草稿）——成句里转写出名字才进对话并投递。"""
    pushed: list = []
    emitted: list = []
    kws = _FakeKws(hit_after=20)
    session = _verify_session(cfg, pushed, kws, monkeypatch)
    _feed_until_hit(session, 20)
    p1, p2 = _no_tts_and_emit(emitted)
    with p1, p2:
        session._on_sentence("小满。")
        assert session._in_standby() is False
        session._flush_pending(force=True)
    assert emitted == ["说话人：小满。"]


def test_kws_verify_rejects_nameless_sentence_and_stays_standby(cfg, monkeypatch):
    """开：那句话说完了也没转写出名字=没被叫——不投、不进背景账、关云流、
    检测器复位、继续值守。12-12 09:35 的误触（之后 3 分钟 7 句话全成了事件）
    到这里为止。"""
    pushed: list = []
    emitted: list = []
    kws = _FakeKws(hit_after=20)
    session = _verify_session(cfg, pushed, kws, monkeypatch)
    _feed_until_hit(session, 20)
    base = kws.rearms
    closes: list = []
    cloud = _FakeCloud()
    session._stream = cloud
    session._stream_creating = False
    p1, p2 = _no_tts_and_emit(emitted)
    with p1, p2, patch.object(session, "_kick_idle_close", lambda: closes.append(1)):
        session._on_partial("你把门")
        session._on_sentence("你把门关一下。")
        assert session._in_standby() is True and session._kws_verify_at == 0
        session._flush_pending(force=True)                 # 队列里没有东西可投
        # 关流在途旧流又吐出一条：值守里回来的一律吞掉——「小马」在聆听那套
        # 宽松哨兵里算命中，不吞的话否决就白做了
        session._on_sentence("小马你过来。")
        session._flush_pending(force=True)
    assert emitted == [] and session._silent_buf == []
    assert not [m for m in pushed if m.get("type") in ("silent_exit", "partial")]
    assert closes == [1]
    assert kws.rearms == base + 1
    assert session._kws_woke is False
    # 之后还是值守规矩：帧不开云（云流摘掉之后）
    session._stream = None
    kicks: list = []
    with patch.object(session, "_kick_reopen", lambda: kicks.append(1)):
        session.feed_pcm(_frame(21))
    assert kicks == [] and kws.fed == 21


def test_kws_verify_near_sound_is_not_a_name(cfg, monkeypatch):
    """开：近音不算被叫（12-12 02:21 实锤：检测器把「小马」听成「小满」）。"""
    pushed: list = []
    kws = _FakeKws(hit_after=20)
    session = _verify_session(cfg, pushed, kws, monkeypatch)
    _feed_until_hit(session, 20)
    session._on_partial("小马")
    session._on_partial("小马你来一下")
    assert session._in_standby() is True
    session._on_sentence("小马你来一下。")
    assert session._in_standby() is True and session._kws_verify_at == 0


def test_kws_verify_accepts_exact_homophone(cfg, monkeypatch):
    """开：云端把名字写成完全同音的字（小慢/晓满）照认——严格档去调、不放宽鼻音尾。"""
    pushed: list = []
    kws = _FakeKws(hit_after=20)
    session = _verify_session(cfg, pushed, kws, monkeypatch)
    _feed_until_hit(session, 20)
    session._on_partial("小慢在吗")
    assert session._in_standby() is False


def test_kws_verify_empty_result_is_not_evidence(cfg, monkeypatch):
    """开：空结果（尾包/空终断）既不确认也不否决，核对窗照常开着。"""
    pushed: list = []
    kws = _FakeKws(hit_after=20)
    session = _verify_session(cfg, pushed, kws, monkeypatch)
    _feed_until_hit(session, 20)
    session._on_sentence("")
    assert session._in_standby() is True and session._kws_verify_at > 0
    assert session._kws_verify_cloud is False               # 空结果不算云端到过位


def test_kws_verify_long_nameless_speech_rejected_at_deadline(cfg, monkeypatch):
    """开：一句很长的话里一直没名字（12-12 02:28 那句说了 20 秒）——核对窗到点
    收口：云端到过位=没听到名字，回值守，这期间一个字不投。"""
    pushed: list = []
    emitted: list = []
    kws = _FakeKws(hit_after=20)
    session = _verify_session(cfg, pushed, kws, monkeypatch)
    _feed_until_hit(session, 20)
    closes: list = []
    session._stream = _FakeCloud()
    session._stream_creating = False
    p1, p2 = _no_tts_and_emit(emitted)
    with p1, p2, patch.object(session, "_kick_idle_close", lambda: closes.append(1)):
        session._on_partial("我跟你讲一件")
        session._on_partial("我跟你讲一件事情你别急")
        assert session._in_standby() is True
        session._kws_verify_at = time.time() - voice_settings.KWS_VERIFY_MAX_S - 0.1
        session.feed_pcm(_frame(21))                        # 每帧查到点
        assert session._in_standby() is True and session._kws_verify_at == 0
        session._flush_pending(force=True)
    assert emitted == [] and session._silent_buf == []
    assert closes == [1]


def test_kws_verify_lets_through_when_cloud_never_came(cfg, monkeypatch):
    """开：云端始终没到过位（没凭据/预算闸/握手失败）——到点按命中放行，
    不把真喊的人切聋（与旧行为同一个出口）。"""
    pushed: list = []
    kws = _FakeKws(hit_after=20)
    session = _verify_session(cfg, pushed, kws, monkeypatch)
    _feed_until_hit(session, 20)
    session._kws_verify_at = time.time() - voice_settings.KWS_VERIFY_MAX_S - 0.1
    with patch.object(session, "_kick_reopen"):
        session.feed_pcm(_frame(21))
    assert session._in_standby() is False and session._kws_woke is True
    assert [m["trigger"] for m in pushed if m.get("type") == "silent_exit"] == ["唤醒词"]


def test_kws_verify_echo_of_agent_speech_is_not_a_name(cfg, monkeypatch):
    """开（常开也开）：小满播报里念到自己的名字被转回来了——逐字落在刚播文案
    里，不算被叫；真人接着喊的那句才算。"""
    monkeypatch.setenv("ASR_STANDBY_KWS_ALWAYS_ON", "on")
    pushed: list = []
    kws = _FakeKws(hit_after=3)
    session = _verify_session(cfg, pushed, kws, monkeypatch)
    session._agent_recent_text = "你好，我是小满，有什么可以帮你。"
    monkeypatch.setattr(web_voice, "is_tts_active", lambda iid: True)
    _feed_until_hit(session, 3)
    session._on_partial("我是小满，有什么可以帮你")
    assert session._in_standby() is True and session._kws_verify_at > 0
    session._on_partial("小满，你先停一下")
    assert session._in_standby() is False


def test_kws_verify_cancelled_by_mode_switch(cfg, monkeypatch):
    """开：核对期里人换了档（选了聆听）——核对作废，转写回到聆听那套规矩。"""
    pushed: list = []
    kws = _FakeKws(hit_after=20)
    session = _verify_session(cfg, pushed, kws, monkeypatch)
    _feed_until_hit(session, 20)
    session.enter_silent_period(minutes=0, persist=False)
    assert session._kws_verify_at == 0 and session._in_standby() is False
    session._on_sentence("随便说点什么。")
    session._flush_pending(force=True)                     # 聆听：投递那一步进背景账
    assert len(session._silent_buf) == 1


# ── 核对窗的证人资格（2026-12-12 zhp 修复单）：回放段没有证人资格 ─────────────
# 云流重开后，定稿的 bg/ed 从「回看起点 - 通用余量」起算：命中点之前都是回看补
# 喂的旧音频，之后才是新说的话。


def _verify_hit_with_reopened_cloud(cfg, pushed, kws, monkeypatch, hit_frame=300):
    """命中并等云流重开完成（零点锚在回看起点-通用余量，定稿坐标从这里起算）。
    返回 (会话, 云端替身, 命中点在云流坐标里的毫秒数)。"""
    session = _verify_session(cfg, pushed, kws, monkeypatch)
    _feed_until_hit(session, hit_frame)
    cloud = _FakeCloud()
    session._new_cloud_stream = lambda: cloud
    session._reopen_stream()
    # 命中点=命中帧尾的环绝对位（这里的环从 0 起、没淘汰过）；按云流零点换成
    # 定稿用的毫秒坐标。不读核对窗的新状态——同一份用例要能对着改前模块跑。
    live_ms = ((hit_frame + 1) * FRAME_B - session._stream_zero_ring_byte) // 32
    return session, cloud, live_ms


def test_kws_verify_live_from_is_ring_tail_at_hit(cfg, monkeypatch):
    """「新音频」的起点=命中帧尾的环绝对位（环里已含触发命中的这一帧）。"""
    pushed: list = []
    hit_frame = 300
    session = _verify_session(cfg, pushed, _FakeKws(hit_after=hit_frame + 1), monkeypatch)
    _feed_until_hit(session, hit_frame)
    assert session._kws_verify_live_from_abs == (hit_frame + 1) * FRAME_B


def test_kws_verify_replayed_old_sentence_is_not_evidence(cfg, monkeypatch, caplog):
    """14:23:29 实锤：云流重开先转出来的是回看段里的上一句旧话（没名字），1 秒内
    否决；真名字晚到一行被丢，对方重喊一次才进对话。回放段的旧句不确认也不
    否决——窗开着等后面的，名字到了才进对话、这句照常投递。"""
    pushed: list = []
    emitted: list = []
    session, _cloud, live_ms = _verify_hit_with_reopened_cloud(
        cfg, pushed, _FakeKws(hit_after=301), monkeypatch)
    for i in range(301, 304):                               # 核对期：活帧照常进云
        session.feed_pcm(_frame(i))
    p1, p2 = _no_tts_and_emit(emitted)
    with p1, p2, caplog.at_level("INFO"):
        session._on_sentence("说句话。", 0, live_ms - 2100)   # 回放段：上一句旧话
        assert session._in_standby() is True and session._kws_verify_at > 0
        assert "回放段终句不计证据" in caplog.text
        assert not [m for m in pushed if m.get("type") == "silent_exit"]
        session._on_sentence("小满。", live_ms - 1100, live_ms + 250)   # 真名字，晚到一行
        assert session._in_standby() is False and session._kws_woke is True
        assert session._kws_verify_live_from_abs is None     # 收口即清
        session._flush_pending(force=True)
    assert emitted == ["说话人：小满。"]
    assert not [m for m in pushed if m.get("type") == "partial"]   # 旧句没上屏


def test_kws_verify_name_inside_replay_still_confirms(cfg, monkeypatch):
    """名字是有效证据，整句落在回看段里也认（检测器比名字说完晚 0.3~0.6s，名字
    本来就在命中点之前）。"""
    pushed: list = []
    emitted: list = []
    session, _cloud, live_ms = _verify_hit_with_reopened_cloud(
        cfg, pushed, _FakeKws(hit_after=301), monkeypatch)
    p1, p2 = _no_tts_and_emit(emitted)
    with p1, p2:
        session._on_sentence("小满。", live_ms - 1500, live_ms - 400)
        assert session._in_standby() is False
        session._flush_pending(force=True)
    assert emitted == ["说话人：小满。"]


def test_kws_verify_new_nameless_speech_after_hit_rejects_at_once(cfg, monkeypatch):
    """回看段的旧句不算证据；命中之后新说的话说完了还没名字=没被叫，当场回值守
    （守卫还在：检测器听错之后对方接着说别的，照旧拦，不等到点）。"""
    pushed: list = []
    emitted: list = []
    kws = _FakeKws(hit_after=301)
    session, _cloud, live_ms = _verify_hit_with_reopened_cloud(cfg, pushed, kws, monkeypatch)
    closes: list = []
    base = kws.rearms
    p1, p2 = _no_tts_and_emit(emitted)
    with p1, p2, patch.object(session, "_kick_idle_close", lambda: closes.append(1)):
        session._on_sentence("说句话。", 0, live_ms - 2100)
        assert session._kws_verify_at > 0
        session._on_sentence("你把门关一下。", live_ms + 120, live_ms + 1600)
        assert session._in_standby() is True and session._kws_verify_at == 0
        assert session._kws_verify_live_from_abs is None
        session._flush_pending(force=True)
    assert emitted == [] and session._silent_buf == []
    assert not [m for m in pushed if m.get("type") in ("silent_exit", "partial")]
    assert closes == [1]
    assert kws.rearms == base + 1 and session._kws_woke is False


def test_kws_verify_replay_only_then_silence_rejected_at_deadline(cfg, monkeypatch):
    """回放段不能立刻否决，但不是免死金牌：检测器听错的那句就在回看段里（转写
    没名字），之后没人再说话——云流在位、到点照样回值守。这次修复不放误触回来。"""
    pushed: list = []
    emitted: list = []
    kws = _FakeKws(hit_after=301)
    session, _cloud, live_ms = _verify_hit_with_reopened_cloud(cfg, pushed, kws, monkeypatch)
    closes: list = []
    p1, p2 = _no_tts_and_emit(emitted)
    with p1, p2, patch.object(session, "_kick_idle_close", lambda: closes.append(1)):
        session.feed_pcm(_frame(301))                      # 云流在位：帧在往云端走
        session._on_sentence("你过来一下。", live_ms - 1500, live_ms - 500)
        assert session._in_standby() is True and session._kws_verify_at > 0
        session._kws_verify_at = time.time() - voice_settings.KWS_VERIFY_MAX_S - 0.1
        session.feed_pcm(_frame(302))                      # 每帧查到点
        assert session._in_standby() is True and session._kws_verify_at == 0
        session._flush_pending(force=True)
    assert emitted == [] and closes == [1] and session._kws_woke is False


def test_kws_verify_definite_without_coordinates_keeps_old_verdict(cfg, monkeypatch):
    """定稿没带坐标（本地投递线程那一路 bg=ed=0）=位置不明：按新音频算，维持旧
    行为（没名字的终句照旧否决），不因为「没位置」被当成回放段放过去。"""
    pushed: list = []
    session, _cloud, _live_ms = _verify_hit_with_reopened_cloud(
        cfg, pushed, _FakeKws(hit_after=301), monkeypatch)
    assert session._stream_zero_ring_byte is not None       # 零点已锚，坐标可用
    with patch.object(session, "_kick_idle_close", lambda: None):
        session._on_sentence("你把门关一下。")
        assert session._in_standby() is True and session._kws_verify_at == 0
        assert session._kws_verify_live_from_abs is None


# ── 零点簿记：会话的第一条连接不许在首个活帧上漂移 ───────────────────────────
# 上面的位置判定全靠「定稿坐标 − 云流零点」。12-11 加连接纪元时，回放路径锚零点
# 没记纪元，活喂路径一看「纪元对不上」就重锚到活帧起点——每个会话的第一条连接
# （=重启后第一次喊名字那一次）零点后跳一整段回放，旧句全都像命中之后的新音频。


def test_first_connection_keeps_replay_zero_on_first_live_frame(cfg, monkeypatch):
    """会话的第一条连接：云流带着回放开出来，零点锚在回看起点——第一个活帧不许
    把它重锚到活帧起点（命中点在云流坐标里=回看 2.0s + 余量 1.2s = 3200ms）。"""
    pushed: list = []
    session, cloud, live_ms = _verify_hit_with_reopened_cloud(
        cfg, pushed, _FakeKws(hit_after=301), monkeypatch)
    zero = session._stream_zero_ring_byte
    assert live_ms == (voice_settings.KWS_REPLAY_BACK_S * 1000
                       + voice_settings.REPLAY_MARGIN_B // 32)
    session.feed_pcm(_frame(301))
    session.feed_pcm(_frame(302))
    assert session._stream_zero_ring_byte == zero            # 零点没动
    hit_now = (session._kws_verify_live_from_abs - session._stream_zero_ring_byte) // 32
    assert hit_now == live_ms                                 # 命中点还在原处
    assert cloud is session._stream


def test_stream_zero_reanchors_on_epoch_change(cfg, monkeypatch):
    """连接内部重连（纪元变化，云端时间轴从 0 重来）→ 照旧重锚到活帧起点。"""
    pushed: list = []
    session, cloud, _live_ms = _verify_hit_with_reopened_cloud(
        cfg, pushed, _FakeKws(hit_after=301), monkeypatch)
    session.feed_pcm(_frame(301))
    assert session._stream_zero_ring_byte is not None
    cloud.session_epoch = 2                                  # volc_sauc 内部重连会自增
    session.feed_pcm(_frame(302))
    assert session._stream_zero_ring_byte == 302 * FRAME_B   # 第 302 帧的起点
    assert session._stream_zero_epoch == 2


# ── 放宽（2026-12-12 zhp「放宽一些，阈值放宽一些，然后看一下吧」）──────────────
# 两天实录（每次命中后 6 秒内的定稿，严格档/近音档各认不认）：名字匹配从严格放宽到
# 近音只改变 1 次判定——02:21 检测器把「小马」听成「小满」的误触被放进来，真喊一次
# 都没多救；11:39:56 那次转写里连近音都没有。所以名字匹配不动（近音仍不算），放的是
# 两处时长：核对窗 5s→10s（名字等第一句说完才到的那类）、刚被否决后 30s 内再次命中
# 按命中放行（名字没被转出来那类，只有连着喊救得回来）。


class _FakeKwsOnDemand(_FakeKws):
    """先按 hit_after 命中一次；之后测试置 armed=True，下一帧再命中一次。"""
    armed = False

    def feed(self, pcm: bytes) -> str | None:
        self.fed += 1
        if not (self.armed or (self.hit_after is not None and self.fed == self.hit_after)):
            return None
        self.armed = False
        self.hits += 1
        return self.keyword


def _rejected_session(cfg, monkeypatch, pushed: list):
    """核对被否决过一次的值守会话（11:39:56 那类：触发句说完了也没名字）。"""
    kws = _FakeKwsOnDemand(hit_after=20)
    session = _verify_session(cfg, pushed, kws, monkeypatch)
    _feed_until_hit(session, 20)
    with patch.object(session, "_kick_idle_close", lambda: None):
        session._on_sentence("你过来一下。")
    assert session._in_standby() is True and session._kws_verify_at == 0
    assert session._kws_verify_rejected_at > 0
    return session, kws


def test_kws_verify_second_hit_right_after_a_rejection_wakes(cfg, monkeypatch):
    """刚被否决（名字没转出来）后紧接着又喊：不开核对窗、按命中放行，之后的话按
    对话规则投（实录：11:39:56 否决 → 11:40:13 重喊，间隔 17 秒）。"""
    pushed: list = []
    emitted: list = []
    session, kws = _rejected_session(cfg, monkeypatch, pushed)
    kws.armed = True
    p1, p2 = _no_tts_and_emit(emitted)
    with p1, p2, patch.object(session, "_kick_reopen", lambda: None):
        session.feed_pcm(_frame(21))                      # 又喊了一声：检测器再命中
        assert session._kws_woke is True and session._in_standby() is False
        assert session._kws_verify_at == 0                # 没有再开核对窗
        assert session._kws_verify_rejected_at == 0       # 只放行这一次
        session._on_sentence("你在听吗。")                  # 已经在对话：没名字的话照常投
        session._flush_pending(force=True)
    assert emitted == ["说话人：你在听吗。"]
    assert [m["trigger"] for m in pushed if m.get("type") == "silent_exit"] == ["唤醒词"]


def test_kws_verify_retry_window_expires(cfg, monkeypatch):
    """否决过了 30 秒才再命中：不算连着喊，照旧先核对名字。"""
    pushed: list = []
    session, kws = _rejected_session(cfg, monkeypatch, pushed)
    session._kws_verify_rejected_at = time.time() - voice_settings.KWS_VERIFY_RETRY_S - 0.1
    kws.armed = True
    with patch.object(session, "_kick_reopen", lambda: None):
        session.feed_pcm(_frame(21))
    assert session._in_standby() is True and session._kws_verify_at > 0
    assert session._kws_woke is False


def test_kws_verify_retry_switch_off(cfg, monkeypatch):
    """回退档：ASR_KWS_VERIFY_RETRY_S=0 → 每次命中都重新核对名字。"""
    pushed: list = []
    monkeypatch.setenv("ASR_KWS_VERIFY_RETRY_S", "0")
    session, kws = _rejected_session(cfg, monkeypatch, pushed)
    kws.armed = True
    with patch.object(session, "_kick_reopen", lambda: None):
        session.feed_pcm(_frame(21))
    assert session._in_standby() is True and session._kws_verify_at > 0
    assert session._kws_woke is False


def test_kws_verify_retry_does_not_cross_a_mode_switch(cfg, monkeypatch):
    """「刚被否决」不跨档：中间换过档，再命中照旧先核对。"""
    pushed: list = []
    session, _kws = _rejected_session(cfg, monkeypatch, pushed)
    session.enter_silent_period(minutes=0, persist=True)
    assert session._kws_verify_rejected_at == 0


def test_kws_verify_window_and_retry_settings(monkeypatch):
    """缺省：核对窗 10 秒、连喊放行窗 30 秒；env 是回退口，非法值回落缺省。"""
    monkeypatch.delenv("ASR_KWS_VERIFY_MAX_S", raising=False)
    monkeypatch.delenv("ASR_KWS_VERIFY_RETRY_S", raising=False)
    assert voice_settings.KWS_VERIFY_MAX_S == 10.0
    assert voice_settings.KWS_VERIFY_RETRY_S == 30.0
    assert WebVoiceSession._kws_verify_max_s() == 10.0
    assert WebVoiceSession._kws_verify_retry_s() == 30.0
    monkeypatch.setenv("ASR_KWS_VERIFY_MAX_S", "5")
    monkeypatch.setenv("ASR_KWS_VERIFY_RETRY_S", "0")
    assert WebVoiceSession._kws_verify_max_s() == 5.0      # 回到上午的 5 秒
    assert WebVoiceSession._kws_verify_retry_s() == 0.0
    monkeypatch.setenv("ASR_KWS_VERIFY_MAX_S", "啥")
    monkeypatch.setenv("ASR_KWS_VERIFY_RETRY_S", "啥")
    assert WebVoiceSession._kws_verify_max_s() == 10.0
    assert WebVoiceSession._kws_verify_retry_s() == 30.0


def test_kws_verify_tick_waits_the_full_window(cfg, monkeypatch):
    """核对窗 10 秒：名字要等第一句说完才出定稿的那类（12:59 第 4 秒才到），第 6 秒
    不能被到点否决（旧口径 5 秒就收口了）；过了上限才收口。"""
    pushed: list = []
    session = _verify_session(cfg, pushed, _FakeKws(hit_after=20), monkeypatch)
    _feed_until_hit(session, 20)
    session._stream = _FakeCloud()
    session._stream_creating = False
    with patch.object(session, "_kick_reopen", lambda: None), \
            patch.object(session, "_kick_idle_close", lambda: None):
        session._kws_verify_at = time.time() - 6.0
        session.feed_pcm(_frame(21))
        assert session._kws_verify_at > 0 and session._in_standby() is True
        session._kws_verify_at = time.time() - voice_settings.KWS_VERIFY_MAX_S - 0.1
        session.feed_pcm(_frame(22))
        assert session._kws_verify_at == 0 and session._in_standby() is True


# ── 补送口：命中后补送云端的回看不过节拍闸（2026-12-12）──────────────────────
# 实锤：回看（2s 回看+1.2s 余量+开流延迟=3.4~3.6s）一次性灌进云端客户端的节拍
# 闸，闸只放 3.1s，最新的 0.3~0.5s（检测器响之前 0.1s 到响之后 0.2~0.4s）被真
# 丢——名字后面紧跟着说的字没了（「小满在么」→「小满在」），11:39 那次连名字
# 都没送到云端（核对窗跟着否决）。闸只管壳侧进料，引擎自己补送的走补送口。


class _ReplayAwareCloud(_FakeCloud):
    """认补送口的云流替身（接口同 volc_sauc.VolcSaucStream：
    accepts_replay + feed(..., replay=)）。"""

    accepts_replay = True

    def __init__(self):
        super().__init__()
        self.calls: list[tuple[int, bool]] = []     # (字节数, 是不是补送)

    def feed(self, pcm: bytes, *, replay: bool = False):
        super().feed(pcm)
        self.calls.append((len(pcm), replay))


def test_kws_reopen_feeds_lookback_through_replay_port(cfg, monkeypatch):
    """重开补送的整段回看走补送口：一帧不丢（之前最新 0.3~0.5s 被节拍闸丢）。"""
    monkeypatch.setenv("ASR_STANDBY_KWS_VERIFY", "off")
    pushed: list = []
    hit_frame = 300
    session = _standby_session(cfg, pushed, _FakeKws(hit_after=hit_frame + 1))
    cloud = _ReplayAwareCloud()
    with patch.object(session, "_kick_reopen", lambda: None):
        for i in range(hit_frame + 1):
            session.feed_pcm(_frame(i))
    session._new_cloud_stream = lambda: cloud
    session._reopen_stream()
    fed_total = sum(n for n, _ in cloud.calls)
    assert cloud.calls and all(is_replay for _, is_replay in cloud.calls)   # 全是补送
    # 回看=2.0s 回看+1.2s 余量（替身开流瞬间完成、环不再增长时的下限；线上
    # 开流期间环继续长，实测 3.4~3.6s）
    assert fed_total >= BACK_B + voice_settings.REPLAY_MARGIN_B
    assert fed_total / 32000 > 3.1     # 这段回看本来就超过节拍闸的一次性额度
    # 补送的是环尾连续的一段（命中帧在内，一帧不缺）
    assert bytes(cloud.fed) == b"".join(
        _frame(i) for i in range(hit_frame + 1))[-fed_total:]


def test_kws_inplace_replay_uses_port_and_live_frames_stay_plain(cfg, monkeypatch):
    """云流在位时就地补喂的回看段=补送口；触发命中的那一帧及其后的活帧=普通
    feed（活帧照旧过节拍闸）。"""
    monkeypatch.setenv("ASR_STANDBY_KWS_VERIFY", "off")
    pushed: list = []
    kws = _FakeKws(hit_after=120)                    # 第 120 次喂（帧 119）命中
    session = _standby_session(cfg, pushed, kws)
    cloud = _ReplayAwareCloud()
    session._stream = cloud
    session._stream_creating = False
    with patch.object(session, "_kick_reopen", lambda: None):
        for i in range(123):
            session.feed_pcm(_frame(i))
    assert kws.hits == 1
    # 回看段不含触发命中的这一帧（它由活喂路径紧接着喂，免得同一帧喂两次）
    assert cloud.calls[0] == (BACK_B - FRAME_B, True)           # 回看 2.0s：补送
    assert cloud.calls[1:] == [(FRAME_B, False)] * 4            # 命中帧 + 之后三帧：活帧
    assert bytes(cloud.fed) == b"".join(
        _frame(i) for i in range(123))[120 * FRAME_B - BACK_B:]


def test_replay_falls_back_to_plain_feed_without_the_port():
    """不认补送口的流（本地档/别的 provider/替身）：普通 feed，行为同旧。"""

    class _Plain:
        accepts_replay = False

        def __init__(self):
            self.got = []

        def feed(self, pcm: bytes):                 # 没有 replay 形参
            self.got.append(pcm)

    class _NoAttr:
        def __init__(self):
            self.got = []

        def feed(self, pcm: bytes):
            self.got.append(pcm)

    for stream in (_Plain(), _NoAttr()):
        wv_mod._feed_replay(stream, b"abc")
        wv_mod._feed_replay(stream, b"")            # 空=不动
        assert stream.got == [b"abc"]
    port = _ReplayAwareCloud()
    wv_mod._feed_replay(port, b"abcd")
    assert port.calls == [(4, True)]
