"""值守本地闸测试（2026-12-09 拍板切流；12-10 真流式收口）。

终态=双档文本交接模型：热词档 StandbyStreamProbe 帧进即解（partial 含
唤醒词当下交棒，不等收口；断流自愈懒重开）→ 命中走 _on_sentence 全链
投递+开云流接后续；收口未命中 → _silent_buf 值守背景账（与云路同账）。
回退档（SenseVoice 非流式）=Segmenter 攒段（静音 0.8s 收口）→ 批量
裁判。播报期弃权（TTS 自食防线）。模型缺失/开关关自动回退现行为
（宁可烧钱不能聋）。能力派发=streamable 声明制，无字符串判型。
"""
from __future__ import annotations

import threading


# ── StandbySegmenter 纯逻辑 ───────────────────────────────────────────────

def _seg():
    from infrastructure.perception.audio_sense.standby import StandbySegmenter
    return StandbySegmenter()


def test_segmenter_accumulates_and_closes_on_quiet():
    s = _seg()
    assert s.absorb(b"\x01" * 3200, True, 0.0) is None
    assert s.absorb(b"\x02" * 3200, True, 0.5) is None     # 段内
    assert s.absorb(b"\x00" * 320, False, 0.8) is None     # 词间短静音（续录）
    assert s.absorb(b"\x00" * 320, False, 2.5) == (b"\x01" * 3200
                                                   + b"\x02" * 3200
                                                   + b"\x00" * 320)
    assert s.buf == bytearray()


def test_segmenter_new_utterance_after_long_quiet_closes_prev():
    s = _seg()
    s.absorb(b"\x01" * 4000, True, 0.0)
    s.absorb(b"\x02" * 4000, True, 5.0)   # 距上次 5s：先收上一段再开新段
    assert s.buf == bytearray(b"\x02" * 4000)


def test_segmenter_min_bytes_discard():
    s = _seg()
    s.absorb(b"\x01" * 100, True, 0.0)                     # 100B 噪点
    assert s.absorb(b"\x00" * 16, False, 3.0) is None      # 空收口=噪点弃
    assert s.flush() == b""


def test_segmenter_flush_forces_close():
    s = _seg()
    s.absorb(b"\x01" * 5000, True, 0.0)
    assert s.flush() == b"\x01" * 5000
    assert s.flush() == b""


def test_segmenter_vad_dropout_tail_continued():
    """VAD 词中掉线：段开着且未到收口窗，非人声帧续录（18:51 实弹
    0.64s/1.32s 腰斩案——尾字被 VAD 截走转写空）。计时锚不刷新：
    收口窗仍从最后真声帧起算。"""
    s = _seg()
    s.absorb(b"\x01" * 3200, True, 0.0)     # 开段（锚 0.0）
    assert s.absorb(b"\x00" * 1600, False, 0.4) is None   # 掉线帧续录
    assert len(s.buf) == 3200 + 1600
    assert s.absorb(b"\x00" * 1600, False, 0.7) is None   # 0.7<0.8 还开着
    assert len(s.buf) == 6400
    out = s.absorb(b"\x00" * 1600, False, 0.9)            # 0.9>0.8 收口
    assert out == b"\x01" * 3200 + b"\x00" * 3200         # 尾音在段里
    assert s.buf == bytearray()


def test_segmenter_reset_clears():
    s = _seg()
    s.absorb(b"\x01" * 20000, True, 0.0)
    s.reset()
    assert not s.buf and s.last_speech is None


def test_standby_local_enabled_env(monkeypatch):
    from infrastructure.perception.audio_sense import standby
    monkeypatch.delenv("DIGITAL_LIFE_STANDBY_LOCAL", raising=False)
    assert standby.standby_local_enabled() is True    # 缺省开（zhp 拍板）
    monkeypatch.setenv("DIGITAL_LIFE_STANDBY_LOCAL", "0")
    assert standby.standby_local_enabled() is False


def test_segmenter_quiet_end_env_override(monkeypatch):
    """收口窗 env 可调（DIGITAL_LIFE_STANDBY_QUIET_END，缺省 0.8 提速）。"""
    monkeypatch.delenv("DIGITAL_LIFE_STANDBY_QUIET_END", raising=False)
    assert _seg().QUIET_END_S == 0.8
    monkeypatch.setenv("DIGITAL_LIFE_STANDBY_QUIET_END", "1.2")
    assert _seg().QUIET_END_S == 1.2


def test_gate_ns_rejected_frames_still_absorbed():
    """ns 影子判「剥离为空」的帧照样进段：那道滤曾把远场真话整窗吃掉
    （18:34 实弹喊小满零段=聋）。防幻听线归还段器能量地板。"""
    s = _session()
    s._ns_last_vad = False
    assert s._wake_gate_permits(b"\x01" * 3200, True) is False
    assert len(s._standby_seg.buf) == 3200          # ns 拒判帧照进段
    s._ns_last_vad = None
    assert s._wake_gate_permits(b"\x02" * 3200, True) is False
    assert len(s._standby_seg.buf) == 6400          # 未裁决帧直通


def test_segmenter_rms_floor_discards_phantom():
    """能量地板收口杀：近静音段（rms 0~55 幻听，'ま。'级乱码源）收口即弃，
    真声响度（实测 262~824）过。env DIGITAL_LIFE_STANDBY_MIN_RMS 可调。"""
    import array as _a
    s = _seg()
    s.absorb(b"\x00" * 32000, True, 0.0)            # 1s 零振幅（>字节地板）
    assert s.flush() == b""                          # rms=0 < 120 地板
    s2 = _seg()
    pcm = _a.array("h", [300] * 16000).tobytes()     # 1s 恒幅 300（rms=300）
    s2.absorb(pcm, True, 0.0)
    assert s2.flush() == pcm                         # 过地板放行


# ── 会话接线（__new__ 最小态） ────────────────────────────────────────────

class _FakeASR:
    def __init__(self, text: str):
        self.text = text
        self.calls = []

    def transcribe(self, pcm, sr):
        self.calls.append(pcm)
        return self.text


def _session(fake_asr=None, silent=True):
    """最小会话态：只装值守本地闸路径所需属性（floor_active 是 property
    不直接赋——需要 True 的测试用 monkeypatch 打类级 property；未打桩时
    _standby_local_gate 里 getattr 缺省 False 生效）。"""
    from infrastructure.perception.web_voice import WebVoiceSession
    from infrastructure.perception.audio_sense.standby import StandbySegmenter

    s = WebVoiceSession.__new__(WebVoiceSession)
    s.instance_id = "test"    # 降级告警参数（生产 __init__ 必有，桩同形）
    s._stream = None
    s._stream_creating = False
    s._standby_local_asr = fake_asr if fake_asr is not None else _FakeASR("")
    s._standby_seg = StandbySegmenter()
    s._silent_keywords = ["小满"]
    s._silent_buf = []
    s._in_silent = lambda: silent
    s._tts_echo_suspect = lambda: False   # 播报期弃权判据之一（生产读 TTS 标记态）
    s._ns_last_vad = None                 # ns 判据缺省未裁决（幽灵滤直通）
    s._sentence_gate_lock = threading.Lock()   # 生产 _on_sentence 串行闸同型
    from infrastructure.perception.voice.transcript import UtteranceBuffer
    s._buf = UtteranceBuffer()   # 交棒裁剪器要读 strip_punct/offset_of（真实现）
    s.sentences = []          # 文本交接：_on_sentence 投递记录
    s._on_sentence = lambda text, bg_ms=0, ed_ms=0: s.sentences.append(text)
    s.kick_calls = []         # 开流（接后续话）记录
    s._kick_reopen = lambda: s.kick_calls.append(1)
    return s


def test_gate_silent_absorbs_and_never_permits_cloud():
    s = _session()
    assert s._wake_gate_permits(b"\x01" * 3200, True) is False
    assert len(s._standby_seg.buf) == 3200          # 进段
    assert s._wake_gate_permits(b"\x02" * 3200, True) is False
    assert len(s._standby_seg.buf) == 6400


def test_gate_playback_abstains(monkeypatch):
    """播报期弃权：TTS 在响不进段（判据=is_tts_active/ns 门同款）。"""
    import infrastructure.perception.web_voice as wv
    monkeypatch.setattr(wv, "is_tts_active", lambda iid: True)
    s = _session()
    s._tts_echo_suspect = lambda: False
    assert s._wake_gate_permits(b"\x01" * 3200, True) is False
    assert len(s._standby_seg.buf) == 0             # 播报期不进段


def test_gate_floor_mode_still_absorbs(monkeypatch):
    """floor 判定门模式在位（全程态）≠播报中：值守段照常攒。
    （曾误用 floor_active 当播报态=整场弃光，12-09 15:04 实弹三句聋。）"""
    from infrastructure.perception.web_voice import WebVoiceSession
    import infrastructure.perception.web_voice as wv
    monkeypatch.setattr(WebVoiceSession, "floor_active",
                        property(lambda self: True))
    monkeypatch.setattr(wv, "is_tts_active", lambda iid: False)
    s = _session()
    s._tts_echo_suspect = lambda: False
    assert s._wake_gate_permits(b"\x01" * 3200, True) is False
    assert len(s._standby_seg.buf) == 3200          # floor 模式照样进段


def test_gate_creating_returns_true_without_absorb():
    """开流中：帧照走 preroll（云流就绪即接管），不进段。"""
    s = _session()
    s._stream_creating = True
    assert s._wake_gate_permits(b"\x01" * 3200, True) is True
    assert len(s._standby_seg.buf) == 0


def test_gate_not_silent_falls_through():
    """非值守：不走本地闸（不进段）——原判定链不受影响。"""
    s = _session(silent=False)
    s._standby_local_gate = lambda *a: (_ for _ in ()).throw(
        AssertionError("should not be called"))
    try:
        s._wake_gate_permits(b"\x01" * 3200, True)
    except AttributeError:
        pass   # 落到原 RMS 门缺属性即止——重点是没进本地闸


def test_active_false_without_model(monkeypatch):
    """模型缺失降级：active=False，门回到原链路（云流照开）。
    懒构建两级（热词版→SenseVoice）全探明不可用才判 False。"""
    import infrastructure.perception.local_speech as ls
    s = _session()
    s._standby_local_asr = None                     # 触发懒构建
    monkeypatch.setattr(ls, "LocalHotwordASR",
                        lambda **kw: (_ for _ in ()).throw(
                            RuntimeError("no hotword model")))
    monkeypatch.setattr(ls, "LocalSenseVoiceASR",
                        lambda: (_ for _ in ()).throw(RuntimeError("no model")))
    assert s._standby_local_active() is False
    assert s._standby_local_asr is False            # 探明不可用，防每帧重探


def test_active_hotword_preferred(monkeypatch):
    """热词版优先（本地也写得出「小满」），SenseVoice 只是回退——
    回退级被触达即断言失败（canary）。"""
    import infrastructure.perception.local_speech as ls

    class _FakeHW:
        def __init__(self, wake_words=None):
            self.wake_words = wake_words

        def available(self):
            return True

    def _canary():
        raise AssertionError("fallback reached while hotword available")

    monkeypatch.setattr(ls, "LocalHotwordASR", _FakeHW)
    monkeypatch.setattr(ls, "LocalSenseVoiceASR", _canary)
    s = _session()
    s._standby_local_asr = None
    assert s._standby_local_active() is True
    assert isinstance(s._standby_local_asr, _FakeHW)
    assert s._standby_local_asr.wake_words == ["小满"]   # 唤醒词透传进热词表


# ── 裁判：文本交接 ────────────────────────────────────────────────────────

def test_judge_hit_delivers_local_text():
    """文本交接：本地文本直接走 _on_sentence 全链投递+开流接后续话。"""
    s = _session(fake_asr=_FakeASR("小马帮我看看日程"))
    s._standby_local_judge(b"\x01" * 8000)
    assert s.sentences == ["小马帮我看看日程"]       # 本地文本直接投递
    assert s.kick_calls == [1]                       # 开流给后续话


def test_judge_homophone_hit_delivers():
    """同音网：转写成「小妈」也认出在叫它，照样投递。"""
    s = _session(fake_asr=_FakeASR("喂，小妈，你在吗"))
    s._standby_local_judge(b"\x01" * 8000)
    assert s.sentences == ["喂，小妈，你在吗"]


def test_judge_miss_no_delivery_but_background():
    """收口未命中：不投递不开流，进值守背景账（与云路同语义）。"""
    s = _session(fake_asr=_FakeASR("今天天气真不错"))
    s._standby_local_judge(b"\x01" * 8000)
    assert not s.sentences and not s.kick_calls
    assert len(s._silent_buf) == 1
    ts, text = s._silent_buf[0]
    assert "今天天气真不错" in text and ts > 0


def test_judge_miss_nonsilent_no_background():
    """非静默下不进背景账（闸只在值守期活，防御性）。"""
    s = _session(fake_asr=_FakeASR("今天天气真不错"), silent=False)
    s._standby_local_judge(b"\x01" * 8000)
    assert s._silent_buf == []


def test_judge_hit_delivers_even_budget_exceeded():
    """文本交接后投递不依赖云流——预算耗尽仍投递唤醒句（不再喊了不理）。"""
    s = _session(fake_asr=_FakeASR("小满在吗"))
    s._asr_budget_exceeded = lambda: True
    s._standby_local_judge(b"\x01" * 8000)
    assert s.sentences == ["小满在吗"]               # 投递无条件
    assert s.kick_calls == [1]                       # kick 仍尝试（内部预算闸自会挡）


def test_judge_transcribe_fail_silent():
    """本地转写炸：吞掉不外抛（裁判线程绝不炸主链）。"""
    class _Boom:
        def transcribe(self, pcm, sr):
            raise RuntimeError("onnx exploded")
    s = _session(fake_asr=_Boom())
    s._standby_local_judge(b"\x01" * 8000)   # 不抛即过
    assert not s.sentences and s._silent_buf == []


def test_judge_delivers_through_real_wrapper_lock():
    """裁判直调 _on_sentence（真 wrapper+真锁+桩 impl）：验证接线与串行闸
    单点性。历史上裁判自持外层锁再进 wrapper=同线程二次加锁，Lock 非重入
    死锁持锁、云路全堵（2026-12-09 定位）——本用例若回退旧写法会挂死。"""
    s = _session(fake_asr=_FakeASR("小满在吗"))
    s._on_sentence_impl = lambda text, bg_ms=0, ed_ms=0: s.sentences.append(text)
    del s._on_sentence   # 露出类上真 wrapper（_session 桩只遮实例属性）
    s._standby_local_judge(b"\x01" * 8000)
    assert s.sentences == ["小满在吗"]
    assert s.kick_calls == [1]


def test_hit_opens_cloud_immediately_with_cut_point():
    """命中即切（22:14 死锁翻案）：命中帧同步算切点+立切点+开流，不等收口。"""
    import time as _t
    from infrastructure.perception.web_voice import WebVoiceSession
    s = _session(fake_asr=_FakeASR("小满在吗"))
    s._stream_creating = False
    s._cloud_lazy = False
    s._handoff_cut_abs = None
    s._pcm_ring = bytearray(b"\x01" * 64000)
    s._pcm_dropped = 0
    # 命中出口：同步算切点、rearm 探针、线程内投递+开流
    s._standby_deliver_hit("小满在吗")
    assert s._handoff_cut_abs is not None            # 切点当场落账
    cut, at = s._handoff_cut_abs
    assert 0 <= cut <= 64000
    deadline = _t.time() + 2
    while _t.time() < deadline and not s.kick_calls:
        _t.sleep(0.01)
    assert s.sentences == ["小满在吗"]               # 本地文本照投
    assert s.kick_calls == [1]                       # 命中即开流（不等收口）


def test_hit_baseline_set_after_delivery_not_before():
    """顺序即正确性（22:40 唤醒失效实锤）：baseline 必须在本句投递**之后**
    才设——先设=本地『哎小满』进队时被自己的重转判据丢掉，静默哨兵不触发，
    唤醒完全失效。"""
    import time as _t
    s = _session(fake_asr=_FakeASR("哎小满"))
    s._stream_creating = False
    s._cloud_lazy = False
    s._pcm_ring = bytearray(b"\x01" * 32000)
    s._pcm_dropped = 0
    s._handoff_baseline = "OLD"
    seen: list[tuple[str, str]] = []

    def _on_sent(text, bg_ms=0, ed_ms=0):
        seen.append((text, s._handoff_baseline))   # 投递时刻的 baseline 现场

    s._on_sentence = _on_sent
    s._handoff_baseline = ""
    s._standby_deliver_hit("哎小满")
    deadline = _t.time() + 3
    while _t.time() < deadline and not s._handoff_baseline:
        _t.sleep(0.02)
    assert seen and seen[0] == ("哎小满", "")        # 投递时 baseline 已清空
    assert s._handoff_baseline == "哎小满"           # 投递后才设


def test_handoff_trim_cloud_cases():
    """交棒裁剪器四态：整条重听丢/末字重叠剥/唤醒词重头剥/无重叠解除。"""
    from infrastructure.perception.web_voice import WebVoiceSession
    s = _session()
    import time as _t
    s._handoff_baseline = "哎小满"
    s._handoff_baseline_at = _t.time()
    trim = WebVoiceSession._handoff_trim_cloud
    assert trim(s, "小满") == ""                      # 整条在已投内=重听
    s._handoff_baseline = "哎小满"
    s._handoff_baseline_at = _t.time()
    assert trim(s, "小满帮我查天气") == "帮我查天气"    # 末字重叠：剥「小满」
    s._handoff_baseline = "哎小满"
    s._handoff_baseline_at = _t.time()
    assert trim(s, "哎小满帮我查天气") == "帮我查天气"  # 重头转：剥已投全串
    s._handoff_baseline = "哎小满"
    s._handoff_baseline_at = _t.time()
    assert trim(s, "帮我查天气") == "帮我查天气"        # 无重叠：解除 baseline
    assert s._handoff_baseline == ""


def test_handoff_baseline_ttl_expires():
    """baseline 15s TTL（防唤醒失效·二）：交棒后很久才到的云端文本不再按
    重听裁剪——旧 baseline 会把下一轮再喊的「小满」吞掉。"""
    import time as _t
    from infrastructure.perception.web_voice import WebVoiceSession
    s = _session()
    s._handoff_baseline = "小满"
    s._handoff_baseline_at = _t.time() - 20.0      # 过期
    assert WebVoiceSession._handoff_trim_cloud(s, "小满") == "小满"
    assert s._handoff_baseline == ""


def test_handoff_trim_cloud_prefix_case():
    """云端从唤醒词起重头转（含语气词）：整串已投前缀剥掉，只留新话。"""
    from infrastructure.perception.web_voice import WebVoiceSession
    s = _session()
    import time as _t
    s._handoff_baseline = "哎小满"
    s._handoff_baseline_at = _t.time()
    out = WebVoiceSession._handoff_trim_cloud(s, "哎小满现在的天气如何")
    assert out == "现在的天气如何"


def test_hit_skipped_when_cloud_stream_already_open():
    """转写主权守卫：云流已开（对话态）时本地再命中不重复投递、不重开流
    ——否则同一句话本地+云端各投一次。"""
    s = _session(fake_asr=_FakeASR("小满"))
    s._stream = object()          # 云流已开
    s._standby_deliver_hit("小满")
    assert s.sentences == [] and s.kick_calls == []


def test_hit_cut_point_leaves_untranscribed_tail():
    """切点=环尾往回退未转写余量：解码器已喂 10s、末字起点 8s → 未转写
    ≈10−8−0.5=1.5s 交云端（本地之后不再转，丢字比重叠重）。"""
    from infrastructure.perception.web_voice import WebVoiceSession
    s = _session()
    s._handoff_cut_abs = None
    s._pcm_ring = bytearray(b"\x01" * (32000 * 10))   # 10s 环
    s._pcm_dropped = 0
    class _St:
        fed_samples = 16000 * 10
        last_token_end_s = 8.0
    class _Probe:
        _stream = _St()
    s._standby_probe = _Probe()
    cut = WebVoiceSession._handoff_cut_now(s)
    back_s = (32000 * 10 - cut) / 32000.0
    assert 1.3 <= back_s <= 1.7, back_s            # 10−8.5=1.5s 未转写余量


def test_hit_cut_point_no_forced_floor_without_decoder_state():
    """无解码状态：切点=环尾（零强制回放）——旧版 0.6s 下限=每次交棒都
    重放已投音频，云端重转成「小满/饱满」二次投递（22:24 实弹）。"""
    from infrastructure.perception.web_voice import WebVoiceSession
    s = _session()
    s._handoff_cut_abs = None
    s._pcm_ring = bytearray(b"\x01" * 32000)
    s._pcm_dropped = 0
    s._standby_probe = None
    cut = WebVoiceSession._handoff_cut_now(s)
    assert cut == 32000          # 零回放（宁可后端 baseline 兜底）


def test_handoff_baseline_drops_cloud_retranscription():
    """回放重转兜底（22:24 实弹锁）：交棒后云端第一条 definite 整体落在
    本地已投文本内 → 丢弃（不二次投递）；之后的真新话照常。队列层直接验
    （_on_sentence 前置判据在 web_voice，行为等价于「不 feed_sentence」）。"""
    from infrastructure.perception.voice.transcript import UtteranceBuffer
    b = UtteranceBuffer()
    baseline = b.strip_punct("喂小满")
    b.feed_partial("小满", key="hl")
    ss = b.strip_punct("小满")
    assert ss in baseline                     # 判据成立：整体包含
    b.feed_partial("帮我查一下天气")            # 真新话
    b.feed_sentence("帮我查一下天气")
    assert "帮我查一下天气" in b.pending_preview()


def test_gate_fallback_permits_cloud_when_local_down():
    """本地层不可用（探明 False）：静默期帧放行走云路（真回退）——
    此前落旧 ASR_GATE 门+关流=值守期整段聋（12-09 实弹三句零转写）。"""
    s = _session()
    s._standby_local_asr = False        # 探明不可用 memo（active() 短路）
    assert s._standby_local_active() is False
    assert s._wake_gate_permits(b"\x01" * 3200, True) is True   # 放行开云流
    assert len(s._standby_seg.buf) == 0                         # 不进本地段


def test_segmenter_max_length_force_close():
    """30s 强制收口上限：VAD 持续误跳会把段灌成巨段（19:05 实弹 213s/
    6.8MB）——到顶即收，不再无限灌。"""
    s = _seg()
    s.absorb(b"\x01" * 3200, True, 0.0)
    filler = b"\x02" * 3200                   # 0.1s 音频（32KB/s 同帧率）
    out = None
    t = 0.1
    for _ in range(350):                      # 35s 连续帧 > 30s 上限
        out = s.absorb(filler, True, t)
        t += 0.1
        if out is not None:
            break
    assert out is not None                    # 顶到上限收口了
    assert len(out) >= s.MAX_SEGMENT_BYTES


def test_wake_keywords_self_heal(monkeypatch):
    """出生快照空（重启窗读残配置→display_name 缺失）不自闭：判定时现场
    重读实例配置回填（20:29 实弹会话终身聋案）。"""
    import infrastructure.perception.web_voice as wv
    import infrastructure.perception.audio_sense.standby as sb
    monkeypatch.setattr(sb, "resolve_wake_words", lambda iid: ["小满"])
    s = _session()
    s._silent_keywords = []               # 出生快照空
    assert s._wake_keywords() == ["小满"]  # 现场重读
    assert s._silent_keywords == ["小满"]  # 回填会话
    assert s._silent_keyword_hit("喂小满在吗") == "小满"   # 判定真命中


def test_wake_keywords_still_empty_alerts_once(monkeypatch):
    """重读仍空：一次性告警（拦了要告出来），不刷屏。"""
    import infrastructure.perception.web_voice as wv
    import infrastructure.perception.audio_sense.standby as sb
    monkeypatch.setattr(sb, "resolve_wake_words", lambda iid: [])
    seen = []
    monkeypatch.setattr(wv, "_report_alert",
                        lambda kind, msg, iid: seen.append(kind))
    s = _session()
    s._silent_keywords = []
    assert s._wake_keywords() == []
    assert s._wake_keywords() == []
    assert seen == ["standby_wake_words_empty"]   # 只告一次


def test_segmenter_preroll_recovers_head():
    """0.6s 回看缓冲：开口首词（唤醒词恰在句首）被 VAD 起振延迟截掉时，
    段头由回看垫回（20:36 重启后首句「小满」丢失案）。"""
    s = _seg()
    s.absorb(b"\xaa" * 19200, False, 0.0)     # 安静期滚存 0.6s（句头「小满」）
    assert s.absorb(b"\x01" * 3200, True, 0.7) is None   # VAD 起振才开段
    assert s.buf[:19200] == b"\xaa" * 19200   # 句头被垫回
    assert s.absorb(b"\x00" * 3200, False, 1.4) is None  # 0.7s<0.8 窗内续录
    out = s.absorb(b"\x00" * 16, False, 1.6)             # 0.9s>0.8 收口
    assert out == b"\xaa" * 19200 + b"\x01" * 3200 + b"\x00" * 3200
    assert s.last_voice_window == (0.7 - 0.6, 1.6)   # 声音起点含回看
    assert s.pre == bytearray()               # 不重复垫


def test_segmenter_preroll_no_dup_after_close():
    """收口清回看：下一段不会垫进上一段的尾巴。"""
    s = _seg()
    s.absorb(b"\xaa" * 3200, True, 0.0)
    s.absorb(b"\x00" * 1600, False, 0.5)
    out = s.absorb(b"\x00" * 1600, False, 0.9)   # 收口
    assert out is not None
    assert s.pre == bytearray()
    s.absorb(b"\xbb" * 3200, False, 1.2)         # 静默滚存
    s.absorb(b"\x01" * 3200, True, 1.5)          # 开段
    assert s.buf[:3200] == b"\xbb" * 3200        # 只垫本段前的静默帧



# ── 真流式探针（2026-12-10 收口内聚 StandbyStreamProbe：命中不等收口）────

class _FakeStream:
    """流式探针桩：feed 按脚本逐帧吐 partial（脚本耗尽停在末项）。"""

    def __init__(self, script):
        self.script = list(script)
        self.i = 0
        self.active = True
        self.opens = 0
        self.resets = 0

    def open(self):
        self.opens += 1
        self.active = True
        return True

    def feed(self, pcm):
        t = self.script[min(self.i, len(self.script) - 1)]
        self.i += 1
        return t

    def reset(self):
        self.resets += 1
        self.i = 0


def _probe(script):
    """纯逻辑探针桩：回调入列表，时间显式传（无真实 sleep）。"""
    from infrastructure.perception.audio_sense.standby import StandbyStreamProbe
    st = _FakeStream(script)
    hits, bgs = [], []
    p = StandbyStreamProbe(
        st, rms_fn=lambda pcm: 500.0, keywords_fn=lambda: ["小满"],
        on_hit=hits.append, on_background=bgs.append)
    p.rearm()
    st.resets = 0    # rearm 本身合法重开一次；测试只数业务重开
    return p, st, hits, bgs


def test_probe_hit_delivers_without_quiet_wait():
    """命中不等收口投递本地文本（攒段档要停嘴 0.8s+转写），但**不重置
    解码器**——同句尾巴继续本地转写，交棒推迟到句尾停顿（2026-12-10
    切割点改版：命中点切会让末字音频两头不完整）。"""
    p, st, hits, bgs = _probe(["喂", "喂小满", "喂小满在"])
    p.feed(b"\x01" * 3200, True, now=1000.0)          # 「喂」
    assert hits == []
    p.feed(b"\x01" * 3200, True, now=1000.1)          # 「喂小满」
    assert hits == ["喂小满"]                           # 说「小满」当下投递
    assert st.resets == 0                               # 解码器不重置（同句续转）
    assert p.partial == "喂小满在" or p.partial == "喂小满"
    assert bgs == []


def test_probe_hit_hands_off_at_hit_not_close():
    """命中即切（2026-12-10 终版，收口交棒死锁翻案）：on_hit 在命中帧同步
    触发（会话侧算切点+开流），不等句尾收口——命中→静默退出→探针被旁路
    时收口永不发生（22:14 实弹云流永不开）。命中后 rearm 由会话侧做。"""
    from infrastructure.perception.audio_sense.standby import StandbyStreamProbe
    st = _FakeStream(["喂小满", "喂小满在吗"])
    hits, bgs = [], []
    p = StandbyStreamProbe(
        st, rms_fn=lambda pcm: 500.0, keywords_fn=lambda: ["小满"],
        on_hit=hits.append, on_background=bgs.append)
    p.rearm()
    st.resets = 0
    p.feed(b"\x01" * 3200, True, now=1000.0)
    p.feed(b"\x01" * 3200, True, now=1000.2)      # 命中「小满」
    assert hits == ["喂小满"]                       # 命中帧当场交棒
    assert bgs == []
    # 会话侧 rearm（模拟 on_hit 里的 probe.rearm）：解码器重置、hit_at 清零
    p.rearm()
    assert st.resets >= 1 and p.hit_at == 0.0
    # 交棒后的新声音收口 → 背景账（本地不再二次裁判）
    p.feed(b"\x02" * 3200, True, now=1001.0)
    p.feed(b"\x00" * 3200, False, now=1002.0)
    assert len(bgs) == 1 and "喂小满在吗" in bgs[0]


def test_probe_belt_blocks_second_hit():
    """哑火带：云流开流退避期 partial 变字也不重复交棒。"""
    p, st, hits, bgs = _probe(["喂小满", "喂小满你好"])
    p.feed(b"\x01" * 3200, True, now=1000.0)
    assert hits == ["喂小满"]
    p.feed(b"\x01" * 3200, True, now=1000.2)          # 5s 哑火带内
    assert hits == ["喂小满"]                           # 不二命中


def test_probe_quiet_flush_to_background():
    """句尾静音收口：未命中 partial 入值守背景账（与批量档同语义）+重开。"""
    p, st, hits, bgs = _probe(["你好", "你好在吗"])
    p.feed(b"\x01" * 3200, True, now=1000.0)
    p.feed(b"\x01" * 3200, True, now=1000.1)
    assert hits == []                                   # 未命中不上屏不交棒
    p.feed(b"\x00" * 3200, False, now=1000.95)        # 静音窗 0.8s 过点
    assert len(bgs) == 1 and "你好在吗" in bgs[0]
    assert st.resets == 1                               # 入账即重开
    assert p.partial == ""


def test_probe_flush_stale_dropped():
    """幽灵闸·陈旧：partial 有字但语音锚太老（>60s）不入账。"""
    p, st, hits, bgs = _probe(["嗯"])
    p.feed(b"\x01" * 3200, True, now=1000.0)
    p.last_voice = 880.0                                # 两分钟前的锚
    p.feed(b"\x00" * 3200, False, now=1000.95)
    assert bgs == []                                    # 陈旧 partial 不入账
    assert st.resets == 1


def test_probe_flush_phantom_dropped():
    """幽灵闸·能量：整句峰能量低于地板（近静音乱码）不入账。"""
    from infrastructure.perception.audio_sense.standby import StandbyStreamProbe
    st = _FakeStream(["ま。"])
    bgs, hits = [], []
    p = StandbyStreamProbe(
        st, rms_fn=lambda pcm: 0.0, keywords_fn=lambda: ["小满"],
        on_hit=hits.append, on_background=bgs.append)
    p.rearm()
    st.resets = 0    # rearm 本身合法重开一次；测试只数业务重开
    p.feed(b"\x00" * 3200, True, now=1000.0)          # 零振幅帧
    p.feed(b"\x00" * 3200, False, now=1000.95)
    assert bgs == []
    assert st.resets == 1


def test_probe_max_utterance_force_flush():
    """30s 强制入账：电视等连续声源永不静音，到点按「一句」入账+重开。"""
    p, st, hits, bgs = _probe(["新闻联播", "新闻联播正在播报"])
    p.feed(b"\x01" * 3200, True, now=1000.0)
    p.feed(b"\x01" * 3200, True, now=1000.1)
    assert bgs == []
    p.flush_anchor = 970.0                              # 30s 上限过点
    p.feed(b"\x01" * 3200, True, now=1000.2)
    assert len(bgs) == 1 and "新闻联播正在播报" in bgs[0]
    assert st.resets == 1
    assert p.partial == ""


def test_probe_rearm_clears_state():
    """值守再入复位：partial/哑火带/能量峰全作废，探针重开。"""
    p, st, hits, bgs = _probe(["喂小满"])
    p.partial = "喂小满"
    p.hit_at = 999.0
    p.peak_rms = 500.0
    p.rearm()
    assert st.resets == 1
    assert p.partial == "" and p.hit_at == 0.0 and p.peak_rms == 0.0


def test_probe_dead_stream_self_heals():
    """断流自愈：流死（feed 异常置空）下一帧懒重开，不聋到会话重建。
    （12-10 结构审查：此前注释吹了没做——静默聋案隐患补真。）"""
    p, st, hits, bgs = _probe(["喂小满"])
    st.active = False                                   # 流死
    p.feed(b"\x01" * 3200, True, now=2000.0)
    assert st.opens == 1                                # 懒重开
    assert hits == ["喂小满"]                           # 自愈后照常交棒


# ── 接线：能力派发（streamable 声明制，无字符串判型）─────────────────────

def test_active_streamable_builds_probe(monkeypatch):
    """streamable 引擎 → 探针接线（standby_probe 在场、攒段器退位）。"""
    import infrastructure.perception.local_speech as ls

    class _FakeHW:
        streamable = True

        def __init__(self, wake_words=None):
            self.wake_words = wake_words

        def available(self):
            return True

    class _FakeStreamCls:
        active = True

        def __init__(self, asr):
            self.asr = asr

        def open(self):
            return True

    monkeypatch.setattr(ls, "LocalHotwordASR", _FakeHW)
    monkeypatch.setattr(ls, "LocalHotwordStream", _FakeStreamCls)
    s = _session()
    s._standby_local_asr = None
    assert s._standby_local_active() is True
    assert s._standby_probe is not None and s._standby_probe.active
    assert s._standby_seg is None                       # 攒段器退位（零双簿记）


def test_active_stream_open_fail_falls_back_batch(monkeypatch):
    """探针开流失败 → 退攒段档（宁降级不聋），不空转。"""
    import infrastructure.perception.local_speech as ls

    class _FakeHW:
        streamable = True

        def __init__(self, wake_words=None):
            self.wake_words = wake_words

        def available(self):
            return True

    class _DeadStream:
        def __init__(self, asr):
            pass

        def open(self):
            return False

    monkeypatch.setattr(ls, "LocalHotwordASR", _FakeHW)
    monkeypatch.setattr(ls, "LocalHotwordStream", _DeadStream)
    s = _session()
    s._standby_local_asr = None
    assert s._standby_local_active() is True
    assert s._standby_probe is None
    assert s._standby_seg is not None                   # 攒段档接住


def test_active_non_streamable_gets_segmenter(monkeypatch):
    """非流式引擎（SenseVoice）→ 攒段档，不建探针（能力声明制）。"""
    import infrastructure.perception.local_speech as ls

    class _FakeSV:
        def __init__(self):
            pass

        def available(self):
            return True

    class _NoHW:
        streamable = True

        def __init__(self, wake_words=None):
            pass

        def available(self):
            return False     # 热词模型探明不可用 → SenseVoice 接位

    monkeypatch.setattr(ls, "LocalHotwordASR", _NoHW)
    monkeypatch.setattr(ls, "LocalSenseVoiceASR", _FakeSV)
    s = _session()
    s._standby_local_asr = None
    assert s._standby_local_active() is True
    assert s._standby_probe is None
    assert s._standby_seg is not None
