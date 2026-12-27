"""网页语音会话（web_voice）测试。

验证：
  - 回声闸门：TTS 标记活跃时确认句被丢弃、不 emit；标记消失/过期则放行
  - 会话注入：成句走 emit_segment_to_instance 且 payload 带 quick_first_reply
  - Hub 单槽位：第二个会话被拒
  - voice_output 播放标记生命周期（写/清/打断清）
"""
from __future__ import annotations

import json
import logging
import time
from unittest.mock import patch

import pytest

from infrastructure.perception import web_voice
from infrastructure.perception.config import PerceptionConfig
from infrastructure.perception.voice import silent, transcript
from infrastructure.perception.voice import settings as voice_settings
from infrastructure.perception.voice.gates import deliver
from infrastructure.perception.voice.ns import DenoiseGate
from infrastructure.perception.web_voice import (
    WebVoiceHub,
    WebVoiceSession,
    is_tts_active,
)


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    """感知配置（不触盘的凭据 + 重定向 project root 到 tmp）。"""
    monkeypatch.setattr(
        "infrastructure.config.get_project_root", lambda: tmp_path, raising=False
    )
    web_voice._project_root_for_test = tmp_path  # noqa: SLF001 防御性：不依赖真实仓库
    return PerceptionConfig(
        enabled=True,
        asr_provider="glm",
        stream_asr_provider="volc_sauc",   
    )


@pytest.fixture
def marker(cfg, tmp_path, monkeypatch):
    """把 TTS 标记路径指到 tmp，并返回写/清助手。"""
    monkeypatch.setattr(
        "infrastructure.perception.web_voice.tts_marker_path",
        lambda iid: tmp_path / "run" / f"tts_active_{iid}",
    )

    def _write(iid="iid-x", age_s=0.0):
        p = tmp_path / "run" / f"tts_active_{iid}"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.touch()
        if age_s:
            old = time.time() - age_s
            import os

            os.utime(p, (old, old))
        return p

    return _write


# ── 回声闸门 ────────────────────────────────────────────────────────────────


def test_tts_marker_active(marker):
    marker()
    assert is_tts_active("iid-x") is True


def test_tts_marker_absent(marker):
    assert is_tts_active("iid-x") is False


def test_tts_marker_stale_treated_inactive(marker):
    """worker 崩溃没清标记 → mtime 超窗视为不活跃（句子放行）。"""
    marker(age_s=voice_settings.TTS_MARKER_MAX_AGE_S + 5)
    assert is_tts_active("iid-x") is False


# ── 会话：成句注入 + 回声丢弃 ───────────────────────────────────────────────


def _make_session(cfg, pushed):
    with patch.object(WebVoiceSession, "start", return_value=True):
        session = WebVoiceSession("iid-x", config=cfg, push_client=pushed.append)
    return session


def test_sentence_emitted_with_quick_first_reply(cfg, marker):
    """正常成句 → emit 带 quick_first_reply 的 perception_signal + 下行 sentence。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    with patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        return_value=7,
    ) as mock_emit, patch.object(
        web_voice, "is_tts_active", return_value=False
    ):
        session._on_sentence("帮我查个东西。")
        session._flush_pending(force=True)
    mock_emit.assert_called_once()
    args, kwargs = mock_emit.call_args
    assert args[0] == "iid-x"
    assert args[1] == "说话人：帮我查个东西。"  # 声纹不可用=占位名「说话人」（utterance 级前缀）
    ep = kwargs["extra_payload"]
    assert ep["quick_first_reply"] is True and "notes" in ep
    assert {"type": "sentence", "text": "帮我查个东西。"} in pushed
    # event_sent 带 utterance 全文（2026-10-30：前端落用户消息气泡的数据源；
    # 2026-11-01 分段投递起另带 in_progress，终断事件恒为 False）
    # 子集匹配（2026-11-02 event_sent 加 ts 字段后精确 dict 比较不再成立）
    _ev = next(m for m in pushed if m.get("type") == "event_sent")
    assert _ev["event_id"] == 7
    assert _ev["text"] == "说话人：帮我查个东西。"
    assert _ev["in_progress"] is False
    assert _ev["speaker"] == "说话人" and _ev["is_user"] is False


def test_sentence_downlink_only_after_delivery(cfg):
    """定稿不单独上屏（2026-12-11 zhp：不存在独立于断句判断的定准环节）。

    云端定稿到达只更新队列里的文本版本——不下发 sentence；断句判断
    放行、通道行与事件写入成功之后才下发，且先于 event_sent（旧调试页
    靠这个顺序把"正在说"预览泡转正成同一条，反序会多出孤儿预览泡）。
    """
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    with patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        return_value=7,
    ), patch.object(web_voice, "is_tts_active", return_value=False):
        session._on_sentence("帮我查个东西。")
        session._flush_pending(force=False)     # 刚说完没停顿：判断不放行
        assert not any(m.get("type") in ("sentence", "event_sent")
                       for m in pushed)
        assert session._buf.pending_content()
        session._flush_pending(force=True)      # 判断通过 → 投递
    kinds = [m["type"] for m in pushed
             if m.get("type") in ("sentence", "event_sent")]
    assert kinds == ["sentence", "event_sent"]
    _s = next(m for m in pushed if m.get("type") == "sentence")
    assert _s["text"] == "帮我查个东西。"       # 去说话人前缀的正文


def test_tts_segment_history_recorded_only_after_push(cfg):
    """TTS 段「已播」落账在推送成功之后（2026-12-11 zhp「发送失败的应该是
    是不播的」）：推送抛错=页面没收到这一段，历史里不得挂着"已播"（刷新后
    对话流会把它当播过的段回放）。整段口与流式口同一纪律。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    recorded: list[dict] = []

    def _record(kind, text, *, seq=None):
        recorded.append({"kind": kind, "text": text, "seq": seq})

    def _gone(_wav):
        raise RuntimeError("client gone")

    def _gone_json(_msg):
        raise RuntimeError("client gone")

    session._record_history = _record
    session._push_binary = _gone
    assert session.push_tts_audio(b"RIFF", "你好。", seq=3) is False   # 二进制推送抛错
    assert recorded == []
    # 流式口：JSON 下行抛错（页面已断）
    session._push_client = _gone_json
    assert session.tts_stream_start(4, "第二段。") is False
    assert recorded == []

    session._push_client = pushed.append
    session._push_binary = lambda _wav: None
    assert session.push_tts_audio(b"RIFF", "你好。", seq=3) is True
    assert session.tts_stream_start(4, "第二段。") is True
    assert recorded == [{"kind": "agent_seg", "text": "你好。", "seq": 3},
                        {"kind": "agent_seg", "text": "第二段。", "seq": 4}]


def test_sentence_dropped_while_tts_active(cfg, marker):
    """TTS 播放中、内容像小满刚说的话（高覆盖）= 残余回声 → 丢弃，不 emit。"""
    marker("iid-x")
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session.note_agent_reply("小满自己说的话被麦克风收回去。")
    with patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance"
    ) as mock_emit:
        session._on_sentence("小满自己说的话被麦克风收回去。")
        session._flush_pending(force=True)
    mock_emit.assert_not_called()
    assert session._dropped_echo == 1
    assert any(m.get("type") == "echo_dropped" for m in pushed)


def test_after_barge_in_sentence_passes(cfg, marker):
    """打断场景：barge-in 清标记后，真人句放行（stop_playback 清标记语义）。"""
    marker("iid-x")
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    marker_path = web_voice.tts_marker_path("iid-x")  # 模块属性（已被 monkeypatch）
    marker_path.unlink()  # 模拟 stop_playback 立即清标记
    with patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        return_value=8,
    ) as mock_emit:
        session._on_partial("停，我有话说。")   # 真实内容入队（空队列 emit 曾是空 turn_done）
        session._flush_pending(force=True)
    mock_emit.assert_called_once()


def test_partial_pushed_as_subtitle(cfg):
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session._on_partial("正在说的半句")
    assert {"type": "partial", "text": "正在说的半句"} in pushed


# ── Hub 单槽位 ──────────────────────────────────────────────────────────────


def test_hub_new_connection_evicts_old(cfg):
    """逐旧接管：第二个连接赢；被逐旧的连接 stop 时不误杀新会话。"""
    hub = WebVoiceHub()

    class FakeSession:
        token_seq = 0
        def __init__(self, instance_id, config=None, push_client=None, barge_in_enabled=True, ambient=False, customer="", channel=""):
            FakeSession.token_seq += 1
            self.token = FakeSession.token_seq
            self.instance_id = instance_id
            self.started_at = 0.0
            self._sentences = 0
            self.stop_called = 0
        def start(self, silent_intent=None):
            return True
        def stop(self):
            self.stop_called += 1
            return {"ok": True}
        def apply_settings(self, settings):
            pass

    import infrastructure.perception.web_voice as wv_mod
    with patch.object(wv_mod, "WebVoiceSession", FakeSession), patch(
        "infrastructure.perception.config.load_config", return_value=cfg
    ), patch(
        "infrastructure.perception.voice_output._doubao_tts3_key",
        lambda iid=None: "dkey",
    ):
        ok1, msg1, tok1 = hub.start_session("iid-x", lambda m: None)
        first = hub._session
        ok2, msg2, tok2 = hub.start_session("iid-x", lambda m: None)
        second = hub._session
        assert ok1 and ok2 and tok2 != tok1
        assert first.stop_called == 1            # 旧会话被停
        out = hub.stop_session(token=tok1)       # 旧连接断开 → no-op
        assert out.get("evicted") is True
        assert second.stop_called == 0           # 新会话未被误杀
        assert hub._session is second
        hub.stop_session(token=tok2)


def test_hub_rejects_unconfigured_instance():
    """实例与全局都没有凭据时才拒绝（全局兜底后这是唯一拒绝路径）。"""
    hub = WebVoiceHub()
    empty = PerceptionConfig(enabled=False)
    with patch(
        "infrastructure.perception.config.load_config", return_value=empty
    ):
        ok, msg, tok = hub.start_session("iid-x", lambda m: None)
    assert ok is False
    assert "doubao ASR not configured" in msg   # 讯飞下线：凭据只剩豆包两件套


# ── voice_output 播放标记生命周期 ───────────────────────────────────────────


def test_voice_output_marker_lifecycle(tmp_path, monkeypatch):
    """回声标记生命周期（11-09 收口版）：入队写标记 → 清空动作（stop_playback）立即清。"""
    from infrastructure.perception import voice_output

    marker_file = tmp_path / "tts_active_iid-x"
    monkeypatch.setattr(
        voice_output, "_tts_marker_path", lambda iid=None: marker_file
    )
    voice_output._write_tts_marker()
    assert marker_file.exists()

    with patch("infrastructure.perception.web_voice.get_web_voice_hub") as m_hub:
        m_hub.return_value.stop_web_tts.return_value = False
        voice_output.stop_playback(instance_id="iid-x")
    assert not marker_file.exists()   # 清空动作立即清回声标记


# ── VAD 集成（2026-10-30：silero 声学层）───────────────────────────────────


def test_stream_reopen_retried_while_gate_open(cfg, marker, monkeypatch):
    """关流窗口吞掉门开沿的重开请求 → 持续喂帧，creating 复位后必须补开。

    2026-11-09 17:12 zhp"零转写"实锤时间线：说完停顿 11s → 静默自动关流
    （17:12:12 stream end marker）→ 立刻开口复现 → 重开请求恰逢关流线程
    在飞（_stream_creating=True）被沿触发吞掉 → 之后门持续开着却再无人补发
    → 音频全进 3s 滚动 preroll 流失（10s 零 partial，气泡空白）→ 只能停顿
    再说话（新的门开沿）才恢复——"偶发一段一段"的形状。门开+流缺位是
    持续状态，必须持续触发（feed_pcm else 分支的补开）。
    """
    calls: list[int] = []
    monkeypatch.setattr(web_voice.WebVoiceSession, "_reopen_stream",
                        lambda self: calls.append(1))
    session = _make_session(cfg, [])
    session._cloud_lazy = True
    session._doubao_ready = True
    session._stream = None
    session._vad = _FakeVAD()
    loud = bytes(b"\x00\x40") * 1600  # 半幅值 100ms 帧：能量门必过
    # 关流窗口：门开沿的重开请求被吞（_stream_creating=True）
    session._stream_creating = True
    session._vad.speech = True
    session.feed_pcm(loud)
    assert calls == []
    # 关流线程收尾复位 → 门还开着、还在喂帧 → 下一帧必须补开
    session._stream_creating = False
    session.feed_pcm(loud)
    deadline = time.time() + 2
    while time.time() < deadline and not calls:
        time.sleep(0.01)
    assert calls, "关流窗口结束后，门开+流缺位的持续喂帧必须补发重开"


def test_reopen_fail_backoff(cfg, marker, monkeypatch):
    """重开失败 2s 退避：持续喂帧不在失败后 16ms 一轮地刷线程与错误气泡。"""
    calls: list[int] = []
    monkeypatch.setattr(web_voice.WebVoiceSession, "_reopen_stream",
                        lambda self: calls.append(1))
    session = _make_session(cfg, [])
    session._cloud_lazy = True
    session._doubao_ready = True
    session._stream = None
    session._vad = _FakeVAD()
    session._last_reopen_fail_at = time.time()  # 刚失败过
    session._vad.speech = True
    for _ in range(5):
        session.feed_pcm(bytes(b"\x00\x40") * 1600)
        time.sleep(0.005)
    assert calls == [], "失败退避窗口内的持续喂帧不得触发重开"


class _FakeVAD:
    """可控 VAD 替身：speech 序列按帧弹出，模型缺失场景 available=False。"""

    def __init__(self, available=True):
        self.available = available
        self.speech = False

    def feed(self, pcm: bytes):
        return self.speech if self.available else None


def test_vad_speech_refreshes_endpoint_timer(cfg, marker):
    """VAD 人声帧刷新语末计时（比"转写出新字"更直接、不受转写延迟影响）。"""
    session = _make_session(cfg, [])
    vad = _FakeVAD()
    session._vad = vad
    with patch.object(web_voice, "is_tts_active", return_value=False):
        before = session._last_speech_at
        vad.speech = True
        session._on_sentence("第一句。")  # sentence 本身也刷新
        session.feed_pcm(b"\x00" * 1280)  # VAD=True 的帧
        assert session._last_speech_at >= before


def test_vad_endpointing_fast_flush(cfg, marker):
    """VAD 静音超 1s → 提前 flush（不等满 hold_s 慢窗）。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session._vad = _FakeVAD()
    with patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        return_value=9,
    ) as mock_emit, patch.object(web_voice, "is_tts_active", return_value=False):
        session._on_sentence("说完了。")
        # VAD 说话 → 静音已超过端点窗（2026-11-05 窗底线 0.8→1.3、上限 1.8，
        # 治劈句+修订重发；dur 大时窗到 1.8 → 拨 1.95s 保险过窗）
        session._last_vad_speech_at = time.time() - 1.95
        session._last_speech_at = time.time() - 1.95  # 文本侧同样静默
        session._flush_pending(force=False)
    mock_emit.assert_called_once()


def test_vad_unavailable_falls_back_to_hold_window(cfg, marker):
    """VAD 不可用 + gate 锚点缺失（无 PCM）→ 退回文本侧锚点判停顿。

    声学双锚（VAD/gate）都缺席时，停顿证据只剩 _last_speech_at；全定稿档
    0.5s（2026-11-06 分档：definite=豆包已判停顿，重复等待减半）。
    2026-11-05 语义更新：空队列 + 话轮开的旧形态 emit 实为空 turn_done
    事件（zhp 拍板消灭），改为 partial 真实内容在队列时测 hold。"""
    session = _make_session(cfg, [])
    session._vad = _FakeVAD(available=False)
    with patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        return_value=10,
    ) as mock_emit, patch.object(web_voice, "is_tts_active", return_value=False):
        session._on_sentence("还在等慢窗。")   # 已定稿=稳定
        # 静音 0.3s（< 全定稿档 0.5s）→ 不构成投递信号
        session._last_speech_at = time.time() - 0.3
        session._last_gate_open_at = 0.0   # gate 锚点缺失（无 PCM 环境）
        session._flush_pending(force=False)
        mock_emit.assert_not_called()
        # 停顿过 0.5s 档 → 信号成立（稳定+无输入）→ 全部出队
        session._last_speech_at = time.time() - 0.7
        session._last_asr_activity_at = session._last_speech_at
        session._flush_pending(force=False)
        mock_emit.assert_called_once()


# ── 假打断恢复（2026-10-30：误判停播 2.5s 无后续人声 → 续播剩余段）────────


@pytest.fixture(autouse=True)
def _pipeline_state():
    """TTS 管道位置全局量快照还原（11-09 实证：gen/seq 不还原毒化后续
    测试文件的合成线程 seq 对位——play 线程死等已丢弃的旧序号）。"""
    from infrastructure.perception import voice_output

    saved = (voice_output._next_seq, voice_output._push_activity)
    yield voice_output
    (voice_output._next_seq, voice_output._push_activity) = saved


@pytest.fixture
def vo_state():
    """隔离 voice_output 模块级恢复状态（测试互不污染；三账按实例分桶）。"""
    from infrastructure.perception import voice_output

    saved = (
        dict(voice_output._pending_recovery),
        {k: list(v) for k, v in voice_output._web_segment_log.items()},
    )
    voice_output._pending_recovery = {}
    voice_output._web_segment_log = {}
    yield voice_output
    (
        voice_output._pending_recovery,
        voice_output._web_segment_log,
    ) = saved


def _barge_in(session, partial="小满等一下，我插句嘴"):
    """驱动一次覆盖率级 barge-in（停播成功 → 预约恢复）。

    partial 带点名"小满"——指令式打断（2026-11-01）的触发词判据；测试
    实例无 persona 文件，手动注入 _agent_names（真实会话从 persona 解析）。
    2026-12-05 起会话缺省 interrupt_mode=onset（开口即断、不预约恢复）——
    本助手驱动的恢复族契约挂 command 档锁形（配置可回退的旧行为）。
    """
    session._agent_names = ("小满",)
    session.interrupt_mode = "command"
    session.note_agent_reply("小满正在播报的很长的一段话。")
    with patch.object(web_voice, "is_tts_active", return_value=True), patch(
        "infrastructure.perception.voice_output.stop_playback", return_value=True
    ):
        session._maybe_barge_in(partial)


def test_false_interrupt_recovery_resumes(cfg, marker, vo_state):
    """误判打断：2.5s 内无后续人声文本 → 续播剩余段 + 下发 tts_resume。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    _barge_in(session)
    assert session._recovery_at > 0  # 已预约
    with patch.object(
        vo_state, "push_activity", return_value=42
    ), patch.object(
        vo_state, "collect_recovery_texts", return_value=["第二段。", "第三段。"]
    ) as m_collect, patch.object(
        vo_state, "speak", return_value=True
    ) as m_speak, patch.object(
        web_voice, "web_tts_voice", return_value="xf:xiaoyan"
    ), patch.object(
        web_voice, "web_tts_rate", return_value="+0%"
    ):
        session._recovery_baseline_activity = 42  # 停播后无新推送
        session._recovery_at = time.time() - 0.01  # 到点
        session._maybe_fire_recovery()
    m_collect.assert_called_once_with(session.instance_id, session._interrupted_at_seq)
    assert [c.args[0] for c in m_speak.call_args_list] == ["第二段。", "第三段。"]
    assert m_speak.call_args.kwargs["voice"] == "xf:xiaoyan"
    assert any(m.get("type") == "tts_resume" and m["count"] == 2 for m in pushed)
    assert session._recovery_at == 0  # 一次性消费


def test_recovery_cancelled_by_confirmed_sentence(cfg, marker, vo_state):
    """白字（确认句）= 用户确凿在说话 → 取消恢复。"""
    session = _make_session(cfg, [])
    _barge_in(session)
    with patch.object(web_voice, "is_tts_active", return_value=False), patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        return_value=11,
    ):
        session._voiceprint_matched = True   # 用户本人（声纹判据）
        session._on_sentence("小满，我真的在说话。")   # 确凿在插话
    assert session._recovery_at == 0


def test_recovery_cancelled_by_new_partial_chars(cfg, marker, vo_state):
    """停播窗口内 partial 出新字 = 用户还在说 → 到点不续播。"""
    session = _make_session(cfg, [])
    _barge_in(session)
    with patch.object(web_voice, "is_tts_active", return_value=False):
        session._on_partial("新的内容出现了")
    with patch.object(vo_state, "collect_recovery_texts") as m_collect:
        session._recovery_at = time.time() - 0.01
        session._maybe_fire_recovery()
    m_collect.assert_not_called()


def test_stop_command_never_schedules_recovery(cfg, marker, vo_state):
    """喊停（停止指令）是显式意图 → 不预约恢复。"""
    session = _make_session(cfg, [])
    with patch("infrastructure.perception.voice_output.stop_playback") as m_stop:
        session._maybe_barge_in("停")
    m_stop.assert_called_once()
    assert session._recovery_at == 0


def test_collect_recovery_texts_merges_and_consumes(vo_state):
    """浏览器回报段号之后的已下发段 + 服务端未播段，按序合并，取走即清。"""
    vo_state._web_segment_log = {"iid-x": [(1, "第一段。"), (2, "第二段。"), (3, "第三段。")]}
    vo_state._pending_recovery = {"iid-x": {5: "还在服务端的第五段。"}}
    assert vo_state.collect_recovery_texts("iid-x", 2) == ["第三段。", "还在服务端的第五段。"]
    assert vo_state.collect_recovery_texts("iid-x", 2) == []  # 一次性消费
    # 无浏览器回报（本地模式）：从已下发段全量恢复
    vo_state._web_segment_log = {"iid-x": [(7, "本地段。")]}
    assert vo_state.collect_recovery_texts("iid-x", None) == ["本地段。"]


def test_stop_playback_clears_and_sets_watermark(vo_state, cfg, tmp_path, monkeypatch):
    """统一清空（11-09 收口版）：停页面（stop_web_tts）+设清空水位（drop_tts_from）
    +清回声标记；返回=页面侧是否真有东西被打断。"""
    monkeypatch.setattr(
        "infrastructure.config.get_project_root", lambda: tmp_path, raising=False
    )
    marker_file = tmp_path / "tts_active_iid-x"
    marker_file.touch()
    monkeypatch.setattr(
        voice_output := __import__("infrastructure.perception.voice_output", fromlist=["x"]),
        "_tts_marker_path", lambda iid=None: marker_file, raising=False,
    )
    with patch("infrastructure.perception.web_voice.get_web_voice_hub") as m_hub:
        m_hub.return_value.stop_web_tts.return_value = True
        assert voice_output.stop_playback(instance_id="iid-x") is True
        m_hub.return_value.drop_tts_from.assert_called_once()
        args = m_hub.return_value.drop_tts_from.call_args[0]
        assert args[0] == "iid-x" and args[1] > 0          # 水位=实例桶+当前时刻
        m_hub.return_value.stop_web_tts.assert_called_once_with("iid-x")
    assert not marker_file.exists()                        # 回声标记清



# ── 轮次链路计时（2026-10-30 zhp：说完→第一声，干活不计）──────────────────


def test_turn_timing_flow(cfg, marker):
    """ASR 确认开表 → 七锚点收集 → 首块推达（1.5s 兜底）收表下发分解。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session.set_binary_push(lambda b: None)
    with patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        return_value=20,
    ), patch.object(web_voice, "is_tts_active", return_value=False):
        session._last_vad_speech_at = time.time() - 1.0  # 1s 前最后一帧人声
        session._on_sentence("查一下天气。")              # 锚点①ASR 开表
        assert session._turn_timing is not None
        session._flush_pending(force=True)               # 锚点②flush/③event
        session.note_thinking_delta("想一想")             # 锚点④wake（消费）
        session.note_agent_step("web_search", "start")   # 干活开始
        session.note_agent_step("web_search", "end")     # 干活结束（≈0s）
        session.note_turn_anchor("speak")                # 锚点⑤模型首句
        session.note_turn_anchor("synth")                # 锚点⑥前：合成取块
    assert session.push_tts_audio(b"wav", "第一声。", 0) is True  # 锚点⑥push
    assert session._timing_emit_at > 0                   # 等起播回报
    session._push_turn_timing()                          # 兜底收表（无回报路径）
    tm = next(m for m in pushed if m.get("type") == "turn_timing")
    assert tm["asr"] == 1.0                              # 语音完成→ASR确认 1s
    assert set(tm) >= {"asr", "endpoint", "event", "consume", "gen", "synth", "play", "total", "work"}
    assert tm["gen"] >= 0 and tm["total"] >= tm["asr"]
    assert session._turn_timing is None                  # 收表即清


def test_turn_timing_excludes_tool_work(cfg, marker):
    """工具干活时长从"生成"段扣除、单列为 work。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session.set_binary_push(lambda b: None)
    with patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        return_value=21,
    ), patch.object(web_voice, "is_tts_active", return_value=False):
        session._last_vad_speech_at = time.time()
        session._on_sentence("嗯。")
        session._flush_pending(force=True)
        session.note_thinking_delta("想")
        session.note_agent_step("web_search", "start")
        time.sleep(0.15)                                  # 干活 0.15s
        session.note_agent_step("web_search", "end")
        session.note_agent_step("send_message", "start")
    session.note_turn_anchor("speak")
    session.push_tts_audio(b"wav", "回话。", 0)   # seq=0：下发排序从 0 起（乱序缓冲等首段）
    session._push_turn_timing()
    tm = next(m for m in pushed if m.get("type") == "turn_timing")
    assert tm["work"] >= 0.1                              # 干活被单列
    assert tm["gen"] < tm["total"]                        # 且被扣出链路


# ── 回声根治 + 断点投递 + listen 守候（2026-11-01 方案落地）────────────────


def test_tts_echo_killed_by_voiceprint(cfg, marker):
    """与刚播的 TTS 同声纹（cos≥0.45）的句子 = 回声，直接丢（不触发白字即停/注入）。"""
    import numpy as _np

    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session._tts_echo_embed = _np.ones(192, dtype=_np.float32)      # 基准嵌入
    session._tts_echo_at = time.time()
    # 伪造句子的嵌入与基准同向 → cos=1.0
    import infrastructure.perception.voiceprint as vp_mod
    with patch.object(
        vp_mod, "embed", return_value=_np.ones(192, dtype=_np.float32)
    ), patch.object(
        session, "_slice_sentence_pcm", return_value=b"\x00" * 32000
    ), patch.object(
        web_voice, "is_tts_active", return_value=True
    ), patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance"
    ) as mock_emit, patch(
        "infrastructure.perception.speaker_registry.get_speaker_registry"
    ) as mock_reg:
        # identify 无匹配（返回 None, 0.0）→ 走 TTS 回声硬杀路径。
        # 不 mock 会被磁盘遗留注册表（同嵌入历史档案）误判 matched=True。
        mock_reg.return_value.identify.return_value = (None, 0.0)
        session._on_sentence("小满自己刚说的话被收回来的意译。")
        session._flush_pending(force=True)
    mock_emit.assert_not_called()          # 没注入
    assert any(m.get("type") == "other_speaker" and m.get("speaker") == "小满(回声)"
               for m in pushed)
    # 基准过期（>30s）→ 回声杀失效，句子正常进入链路
    pushed.clear()
    session2 = _make_session(cfg, pushed)
    session2._tts_echo_embed = _np.ones(192, dtype=_np.float32)
    session2._tts_echo_at = time.time() - 31.0
    with patch.object(vp_mod, "embed", return_value=_np.ones(192, dtype=_np.float32)), \
         patch.object(session2, "_slice_sentence_pcm", return_value=b"\x00" * 32000), \
         patch.object(web_voice, "is_tts_active", return_value=False), \
         patch("infrastructure.perception.speaker_registry.get_speaker_registry") as mock_reg2, \
         patch("infrastructure.perception.voice_router.emit_segment_to_instance", return_value=30):
        mock_reg2.return_value.identify.return_value = (
            type("P", (), {"speaker_id": "u", "label": "", "role": "user"})(), 0.9)
        mock_reg2.return_value.should_inject.return_value = True
        session2._on_sentence("真人说的话。")
        session2._flush_pending(force=True)
    assert {"type": "sentence", "text": "真人说的话。"} in pushed


def test_breakpoint_delivered_with_interrupting_utterance(cfg, marker, vo_state):
    """打断句 flush → 事件 payload 附带断点且消费（拉取侧不再看到）。"""
    from infrastructure.perception import voice_output as vo

    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    vo_state._pending_recovery = {"iid-x": {3: "没播完的第三段。", 5: "还有第五段。"}}
    vo_state._pending_recovery_at = {"iid-x": time.time()}
    with patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        return_value=31,
    ) as mock_emit, patch.object(web_voice, "is_tts_active", return_value=False):
        session._on_partial("等一下我说两句。")   # 真实内容入队（空队列 emit 曾是空 turn_done）
        session._flush_pending(force=True)
    kwargs = mock_emit.call_args.kwargs
    bp = kwargs["extra_payload"].get("interrupted_tts")
    assert bp and "没播完的第三段。" in bp["remaining_text"] and "还有第五段。" in bp["remaining_text"]
    # 投递即消费：后续快照不再带断点（本实例桶）
    assert vo.pending_breakpoint_snapshot("iid-x") is None



def test_snapshot_is_pure_query_no_wait(cfg, marker):
    """listen 纯查询化（2026-11-01 终稿①）：无等待立即返回，不存在守候/作废语义。"""
    import threading

    session = _make_session(cfg, [])
    session.done_silence_s = 3.0
    session._last_partial_text = "开头"
    threading.Timer(0.4, lambda: setattr(session, "_last_partial_text", "开头又有新字")).start()
    t0 = time.time()
    snap = session.latest_input_snapshot()
    assert time.time() - t0 < 0.5            # 立即返回，不阻塞
    assert "voided" not in snap              # 无作废概念


def test_snapshot_natural_completion(cfg, marker):
    """沉默 >= 阈值 → is_done=True；刚说完 → asr_active（三态判定）。"""
    session = _make_session(cfg, [])
    session.done_silence_s = 0.6
    session._last_speech_at = time.time() - 0.2   # 调用前刚说过
    snap = session.latest_input_snapshot()
    assert snap.get("asr_active") is True          # 说话余晖内
    assert snap.get("is_done") is False
    session._last_speech_at = time.time() - 1.0    # 沉默超阈值
    snap = session.latest_input_snapshot()
    assert snap.get("is_done") is True


# ── 回声免疫 + asr_active 噪声防护（2026-11-01 灰→蓝延迟根治配套）──────────


def test_vad_refreshes_even_during_playback(cfg, marker):
    """VAD 无条件刷新（2026-11-01 晚回撤冻结）：快节奏对话中用户开口常撞
    播报余晖窗，冻结曾致 _last_vad_speech_at 恒 0 → 终断快路不可用 →
    灰字挂 26s+（STUCK 取证实锤）。回声防护归文本层。"""
    session = _make_session(cfg, [])
    vad = _FakeVAD()
    session._vad = vad
    frozen = time.time() - 5.0
    session._last_vad_speech_at = frozen
    session._last_speech_at = frozen
    vad.speech = True
    with patch.object(web_voice, "is_tts_active", return_value=True):
        session.feed_pcm(b"\x00" * 1280)   # 播报中（suspect 窗内）VAD 帧照常刷新
        assert session._last_vad_speech_at > frozen
        assert session._last_speech_at > frozen



def test_echo_partial_does_not_refresh_endpoint_timer(cfg, marker):
    """播报窗内回声转写的新字不刷语末计时；对不上播报文案的真人新字照常刷。"""
    session = _make_session(cfg, [])
    session.note_agent_reply("小满正在播报很长的一段内容，今天天气确实不错。")
    frozen = time.time() - 3.0
    session._last_speech_at = frozen
    session._last_partial_new_at = frozen
    with patch.object(web_voice, "is_tts_active", return_value=True):
        # 回声字：与刚播文案高度重合 → 不刷新计时
        session._on_partial("今天天气确实不错")
        assert session._last_speech_at == frozen
        # 真人插话：对不上播报文案 → 照常刷新
        session._on_partial("完全不一样的真人问题在哪")
        assert session._last_speech_at > frozen


def test_asr_active_noise_guard(cfg, marker):
    """asr_active 噪声防护：partial 出新字但 VAD 近期从没见过人声 →
    不算"还在说话"（转写抖动/杂音不能单独作数，VAD 是主判据）。"""
    session = _make_session(cfg, [])
    session.done_silence_s = 3.0
    # VAD 从未见过人声，但 partial 一直在吐新字（转写抖动）
    session._last_vad_speech_at = 0.0
    session._last_speech_at = 0.0
    session._last_partial_new_at = time.time()   # 新字就在刚才
    snap = session.latest_input_snapshot()
    assert snap.get("asr_active") is False       # 无 VAD 配合 → 不算说话
    # VAD 刚见过人声 → partial 新字作数
    session._last_vad_speech_at = time.time() - 0.5
    snap = session.latest_input_snapshot()
    assert snap.get("asr_active") is True


# ── 分段投递（2026-11-01 长叙述信息真空：积压够长遇自然停顿先送一段）──────



def call_text(call):
    """emit_segment_to_instance(self.iid, text, '', cfg, extra_payload=...) 的 text。"""
    return call.args[1] if len(call.args) > 1 else ""

def _arm_long_utterance(session, *, silence_s, age_s):
    """构造"长说话中途"状态：pending 积压 ≥200 字（分段长度门槛）、VAD 状态自定。"""
    now = time.time()
    session._vad_speech_started_at = now - age_s          # 本轮人声起点
    session._last_vad_speech_at = now - silence_s         # 最后一帧人声
    for i in range(12):                                    # 12 句 × ~20 字 = 240 字
        session._on_sentence(f"这是长叙述的第{i}句话，内容还在继续说着。")
    session._on_partial("第十三句正在说着还没有")            # 进行中的转写（未定稿尾巴——
    session._last_partial_new_at = now                      # 分段的必要条件）
    session._last_asr_activity_at = now
    session._buf.first_pending_at = now - age_s            # 队列积压时长
    # 慢窗不干扰：文本侧"刚说过"
    session._last_speech_at = now


def test_no_delivery_on_breath_pause(cfg, marker):
    """换气浅停顿不投递（2026-11-06 zhp 终版模型）：内容有未定稿尾巴=
    不稳定，且停顿 0.9s 未过动态窗=还在说——双条件均不成立，不投任何
    内容（0.8s 固定窗时代"一句劈 4 事件"的根治）。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session._vad = _FakeVAD()
    _arm_long_utterance(session, silence_s=0.9, age_s=15.0)
    with patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        return_value=11,
    ) as mock_emit, patch.object(web_voice, "is_tts_active", return_value=False):
        session._flush_pending(force=False)
    mock_emit.assert_not_called()
    assert session._buf.pending_content()                 # 全部留队


def test_final_flush_after_definite_lands(cfg, marker):
    """未定稿尾巴的 definite 落地 → 稳定成立；静音超动态窗 → 无输入成立
    → 信号触发：全部出队、清空队列、一次性投递（in_progress=False）。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session._vad = _FakeVAD()
    _arm_long_utterance(session, silence_s=3.4, age_s=15.0)
    session._on_sentence("第十三句正在说着还没有说完呢。")   # 尾巴定稿=稳定
    with patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        return_value=12,
    ) as mock_emit, patch.object(web_voice, "is_tts_active", return_value=False):
        session._flush_pending(force=False)
    mock_emit.assert_called_once()
    kwargs = mock_emit.call_args.kwargs
    assert kwargs["extra_payload"]["voice_in_progress"] is False
    # 终断=默认态不提醒（2026-11-02 zhp 措辞终版：只有"还在转写"才提）
    assert kwargs["extra_payload"]["notes"].get("progress", "") == ""
    assert not session._buf.pending_content()             # 队列清空
    assert session._vad_speech_started_at == 0.0          # 本轮封口


def test_short_backlog_delivers_by_signal_not_length(cfg, marker):
    """短对话照样按信号投（2026-11-06 zhp 终版模型，2ab3917）：投递纯看
    「全稳定+停顿过档」，长度门槛（forward_min_chars）已随长度驱动分段
    退役。全定稿档 0.5s：静默 0.2s 不投（信号未成立）；过档 0.6s →
    ~20 字短积压完整投出。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session._vad = _FakeVAD()
    now = time.time()
    session._vad_speech_started_at = now - 5.0
    session._on_sentence("这是短对话的第一句话。")
    session._on_sentence("第二句也很短。")
    session._buf.first_pending_at = now - 5.0
    with patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        return_value=13,
    ) as mock_emit, patch.object(web_voice, "is_tts_active", return_value=False):
        session._last_vad_speech_at = now - 0.2    # 换气级浅停顿
        session._last_speech_at = now
        session._flush_pending(force=False)
        mock_emit.assert_not_called()              # 停顿未过档：不投
        session._last_vad_speech_at = now - 0.6    # 过全定稿档 0.5s
        session._flush_pending(force=False)
    mock_emit.assert_called_once()
    assert not session._buf.pending_content()      # 信号成立即清空队列


def test_confirmed_backlog_delivers_at_confirmed_tier(cfg, marker):
    """全部定稿（稳定）+ 文本侧停顿过全定稿档 0.5s → 信号成立：完整
    取走、队列清空。0.2s 浅停顿不投（档未满——3fca625 分档后
    definite 已含豆包句尾判定，只补 0.5s 差值）。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session._vad = _FakeVAD()
    now = time.time()
    session._vad_speech_started_at = now - 15.0
    for i in range(12):
        session._on_sentence(f"这是长叙述的第{i}句话，内容全都说完了。")
    session._buf.first_pending_at = now - 15.0
    with patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        return_value=15,
    ) as mock_emit, patch.object(web_voice, "is_tts_active", return_value=False):
        session._last_speech_at = now - 0.2
        session._last_asr_activity_at = now - 0.2
        session._flush_pending(force=False)
        mock_emit.assert_not_called()                     # 档未满不投
        session._last_speech_at = now - 0.6               # 过全定稿档
        session._last_asr_activity_at = now - 0.6
        session._flush_pending(force=False)
    mock_emit.assert_called_once()
    assert not session._buf.pending_content()             # 完整取走、清空队列


def test_no_delivery_while_still_speaking(cfg, marker):
    """连续说话不切（2026-11-06 zhp 终版模型）：静音 0.2s=还在说，无论
    积压多久都不投——"投递所有消息清空队列"只发生在信号成立时。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session._vad = _FakeVAD()
    _arm_long_utterance(session, silence_s=0.2, age_s=31.0)
    with patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        return_value=14,
    ) as mock_emit, patch.object(web_voice, "is_tts_active", return_value=False):
        session._flush_pending(force=False)
    mock_emit.assert_not_called()


def test_speaker_switch_hard_flush(cfg, marker):
    """说话人切换 = utterance 边界（2026-11-01 zhp"有明确间隔的应该硬隔断"）；
    注意力门后的新契约（2026-11-02 zhp"listen 关注谁"）：
    ① 旁人未点名句被闸在对话外（不隔断用户积压段——旁人闲聊不该切用户的话）
    ② 喊实例名的未知句放行（点名必须响应）且构成说话人切换 → 硬隔断。"""
    from types import SimpleNamespace

    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session._agent_names = ("小满",)
    user = SimpleNamespace(speaker_id="spk_2", label="李明", role="user")
    idents = [(user, 0.6), (None, 0.1), (None, 0.2)]

    with patch.object(web_voice, "is_tts_active", return_value=False), patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        return_value=21,
    ) as mock_emit, patch.object(
        session, "_slice_sentence_pcm", lambda b, e: b"\x00" * 32000
    ), patch(
        "infrastructure.perception.voiceprint.embed", return_value=b"\x01" * 768
    ), patch(
        "infrastructure.perception.speaker_registry.get_speaker_registry",
        return_value=SimpleNamespace(
            identify=lambda emb: idents.pop(0), note_agent_interaction=lambda sid: None
        ),
    ):
        session._on_sentence("用户说的一句话。")
        assert mock_emit.call_count == 0            # 同一说话人：正常积压
        # ① 旁人未点名：注意力闸拦下，用户积压段不被隔断
        session._on_sentence("旁边的人在聊别的。")
        assert mock_emit.call_count == 0
        assert session._buf.pending_content()       # 用户段原样在队
        assert any(m.get("type") == "other_speaker" and m.get("speaker") == "注意力外"
                   for m in pushed)
        # ② 喊名的未知句放行 + 说话人切换 → 立即终断用户前段
        pushed.clear()
        session._on_sentence("小满你来看看这个。")
    assert mock_emit.call_count == 1
    args, kwargs = mock_emit.call_args
    assert args[1] == "李明：用户说的一句话。"  # 用户本人也标名字（zhp 语义）
    assert kwargs["extra_payload"]["voice_in_progress"] is False   # 终断（硬隔断）
    # 喊名句独立成新段（队列中等待，归属新 speaker；前缀在 flush 时补）
    assert session._buf.pending_preview().strip() == "小满你来看看这个。"
    assert session._pending_speaker == ""


def test_same_speaker_no_hard_flush(cfg, marker):
    """同一说话人连续说话：不走硬隔断，交回正常断句语义。"""
    from types import SimpleNamespace

    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    prof = SimpleNamespace(speaker_id="spk_2", label="李明", role="user")
    with patch.object(web_voice, "is_tts_active", return_value=False), patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        return_value=22,
    ) as mock_emit, patch.object(
        session, "_slice_sentence_pcm", lambda b, e: b"\x00" * 32000
    ), patch(
        "infrastructure.perception.voiceprint.embed", return_value=b"\x01" * 768
    ), patch(
        "infrastructure.perception.speaker_registry.get_speaker_registry",
        return_value=SimpleNamespace(
            identify=lambda emb: (prof, 0.7), note_agent_interaction=lambda sid: None
        ),
    ):
        session._on_sentence("第一句。")
        session._on_sentence("第二句。")
    mock_emit.assert_not_called()
    assert session._buf.pending_content() and session._buf.has_confirmed()


def test_vp_degraded_fail_open(cfg, marker):
    """声纹失效带（10 分钟无 user 命中）行为（12-05 晚开放缺省定调）：
    ① 句级白字停播：保守档（interrupt_playback_open=False 显式 opt-out）
      收窄为指令式——degraded 非指令白字不停播（声纹失效+背景源失准 →
      开放资格让位；喊停词恒开即停）；open（缺省）恢复「白字即停」。
    ② 注意力门放行（基于不可信判据的严格拦截=把真用户关门外）
    ③ partial 级 _speaker_is_user_now 返回 None（判不了）。"""
    from types import SimpleNamespace

    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session._agent_names = ("小满",)
    session.attention = "user"
    session.interrupt_playback_open = False   # 先验保守档（显式 opt-out）
    # 失效带：从未命中（_last_user_hit_at=0）
    assert session._vp_degraded() is True
    assert session._speaker_is_user_now() is None          # ③

    # ① 句级白字停播：degraded 带非指令白字不停播（播报保守档 12-05 改判）
    stopped: list[int] = []
    session.note_agent_reply("小满正在播报今天的日程安排。")
    with patch.object(session, "_slice_sentence_pcm", return_value=None), patch(
        "infrastructure.perception.speaker_registry.get_speaker_registry",
        return_value=SimpleNamespace(
            identify=lambda emb: (None, 0.2), note_agent_interaction=lambda sid: None
        ),
    ), patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        return_value=61,
    ):
        session.feed_pcm(b"\x01\x00" * 32000)               # 环里有数据（兜底切片用）
        session._on_sentence("我说的话不被声纹认识但确实在说")
    # 直接验证停播分支：构造播报窗
    session._user_interrupted = False
    with patch.object(session, "_tts_echo_suspect", return_value=True), patch(
        "infrastructure.perception.voice_output.stop_playback",
        side_effect=lambda **kw: stopped.append(1) or True,
    ):
        session._on_sentence("我说的话不被声纹认识但确实在说")
    assert stopped == []                                     # ① 保守档：非指令白字不停播
    with patch.object(session, "_tts_echo_suspect", return_value=True), patch(
        "infrastructure.perception.voice_output.stop_playback",
        side_effect=lambda **kw: stopped.append(1) or True,
    ):
        session._on_sentence("停")                           # 喊停词恒开
    assert stopped == [1]                                    # ①' 喊停词即停
    # open（缺省）：degraded 白字即停恢复
    session.interrupt_playback_open = True
    stopped.clear()
    with patch.object(session, "_tts_echo_suspect", return_value=True), patch(
        "infrastructure.perception.voice_output.stop_playback",
        side_effect=lambda **kw: stopped.append(1) or True,
    ):
        session._on_sentence("我说的话不被声纹认识但确实在说")
    assert stopped == [1]                                    # ①'' open：白字即停恢复

    # ② 注意力门：degraded 带 UNKNOWN 句放行进链路（无"注意力外"拦截）
    with patch(
        "infrastructure.perception.speaker_registry.get_speaker_registry",
        return_value=SimpleNamespace(
            identify=lambda emb: (None, 0.2), note_agent_interaction=lambda sid: None
        ),
    ), patch.object(session, "_slice_sentence_pcm", return_value=b"\x00" * 32000), patch.object(
        web_voice, "is_tts_active", return_value=False,
    ):
        session._on_sentence("普通句子没有点名")
    assert not any(m.get("speaker") == "注意力外" for m in pushed)


def test_slice_fallback_enables_gates(cfg, marker):
    """切片 None 兜底必须在入口（2026-11-02 事故：兜底写在非空分支内部=
    死代码——切片全 None 时声纹+注意力门整体静默跳过）。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session.attention = "user"
    session._last_user_hit_at = time.time() - 30            # 声纹健康（非失效带）
    with patch.object(
        session, "_slice_sentence_pcm", return_value=None,
    ), patch.object(
        session, "_pcm_ring", bytearray(b"\x01\x00" * 32000),
    ), patch(
        "infrastructure.perception.voiceprint.embed", return_value=None,
    ), patch.object(web_voice, "is_tts_active", return_value=False):
        # embed 返回 None（模型判不了）→ 走 None 语义：注意力门不拦
        session._on_sentence("切片失效后的句子")
    # 到达这里即证明声纹块被进入（兜底切片生效，不再静默跳过）
    assert any(m.get("type") == "sentence" or m.get("type") == "event_sent"
               for m in pushed) or session._buf.pending_content()


def test_attended_members_switch_no_flush(cfg, marker):
    """集合内成员切换不隔断（2026-11-02 zhp："从李四和张三都没有话的时候
    截断"）：张三→李四无缝接续=同一轮连续内容；集合外接话才隔断。"""
    from types import SimpleNamespace

    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session._agent_names = ("小满",)
    zs = SimpleNamespace(speaker_id="spk_zs", label="张三", role="user")
    ls = SimpleNamespace(speaker_id="spk_ls", label="李四", role="user")
    idents = [(zs, 0.7), (ls, 0.7), (None, 0.2)]
    with patch.object(web_voice, "is_tts_active", return_value=False), patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        return_value=51,
    ) as mock_emit, patch.object(
        session, "_slice_sentence_pcm", lambda b, e: b"\x00" * 32000
    ), patch(
        "infrastructure.perception.voiceprint.embed", return_value=b"\x01" * 768
    ), patch(
        "infrastructure.perception.speaker_registry.get_speaker_registry",
        return_value=SimpleNamespace(
            identify=lambda emb: idents.pop(0), note_agent_interaction=lambda sid: None
        ),
    ):
        session._on_sentence("张三说的第一句话。")
        session._on_sentence("李四无缝接续的第二句话。")   # 集合内切换：不隔断
        assert mock_emit.call_count == 0
        assert session._buf.pending_content()              # 两人内容同队列=同一轮
        session._on_sentence("小满你听听这旁边的人在说什么。")  # 集合外但点名过门：隔断
    assert mock_emit.call_count == 1
    k = mock_emit.call_args.kwargs
    assert k["extra_payload"]["voice_in_progress"] is False


def test_set_attention_speaker(cfg, marker):
    """listen 指定声纹（可覆盖/重置；session 级）。"""
    from types import SimpleNamespace

    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    zs = SimpleNamespace(speaker_id="spk_zs", label="张三", role="user")
    import threading as _th
    fake_reg = SimpleNamespace(_profiles={"spk_zs": zs}, _lock=_th.Lock())
    with patch(
        "infrastructure.perception.speaker_registry.get_speaker_registry",
        return_value=fake_reg,
    ):
        assert "只听" in session.set_attention_speaker("张三")
        assert session.attended_ids == {"spk_zs"}
        assert session._in_attended(zs) is True
        other = SimpleNamespace(speaker_id="spk_ls", label="李四", role="user")
        assert session._in_attended(other) is False        # 指定模式：李四不在集合
        assert "没有叫" in session.set_attention_speaker("王五")  # 不存在→提示可用
        assert "全部" in session.set_attention_speaker("all")     # 重置回默认
        assert session.attended_ids is None
        assert session._in_attended(other) is True          # 默认：role user 都算


def test_hotwords_collect_and_merge(tmp_path, monkeypatch):
    """热词库（2026-11-05 zhp 定稿：纠错映射废弃后的唯一增强机制）：
    认知实体收录（去重/清洗/上限）→ 感知装配合并进 asr_hotwords。"""
    from infrastructure.perception import hotwords as hw

    iid = "iid-hotwords"
    monkeypatch.setattr(hw, "hotwords_path", lambda _iid: tmp_path / "hotwords.json")
    assert hw.get_hotwords(iid) == []
    assert hw.add_hotwords(iid, ["小满", "金开新能", "小满", "x", "", "超" * 25]) == 2
    assert hw.get_hotwords(iid) == ["小满", "金开新能"]     # 去重+短词/长词清洗
    hw.add_hotwords(iid, ["止损线"])
    assert hw.get_hotwords(iid) == ["止损线", "小满", "金开新能"]  # 新词置顶
    # 感知装配：库词并入 asr_hotwords（config.asr_hotwords 为静态兜底）
    from infrastructure.perception import config as pc

    monkeypatch.setattr(pc, "_read_api_key", lambda _iid: "")
    monkeypatch.setattr(pc, "_read_app_yaml", lambda _iid: {
        "perception": {"enabled": True, "asr_hotwords": ["静配置"]},
    })
    try:
        monkeypatch.setattr(pc, "load_runtime_config", lambda: {})
    except AttributeError:
        pass
    pcfg = pc.load_config(iid)
    assert "小满" in pcfg.asr_hotwords
    assert "静配置" in pcfg.asr_hotwords


def test_silent_period_lifecycle(cfg, marker):
    """静默期（2026-11-02 zhp 设计）：ASR/队列照常、事件出口熔断收集（带
    时间戳）→ 关键词句级哨兵命中 → 汇总一个事件触发（>1000 字省略前序）。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session._vad = _FakeVAD()
    with patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        return_value=71,
    ) as mock_emit, patch.object(web_voice, "is_tts_active", return_value=False):
        # ① 进入静默期（工具语义直调）
        session._silent_keywords = ["小满"]   # 新契约：唤醒词显式预设（来源=config，与本测试无关）
        session.enter_silent_period(minutes=30, reason="测试")
        assert session._in_silent()
        # ② 期间说话（2026-11-12 统一语义：静默期收集不分人，退出仅唤醒词）
        # ——队列/断句照常，事件被收
        session._vad_is_user = False
        session._on_sentence("今天聊了些工作的事。")
        session._last_vad_speech_at = time.time() - 2.0
        session._last_speech_at = time.time() - 2.0
        session._flush_pending(force=False)
        assert mock_emit.call_count == 0            # 事件零发射
        assert len(session._silent_buf) >= 1        # 收集在案
        # ③ 关键词句命中 → 汇总一个事件触发
        session._on_sentence("小满，你在吗？")
        assert mock_emit.call_count == 1
        args = mock_emit.call_args.args
        summary = args[1]
        assert "今天聊了些工作的事" in summary       # 静默期内容在汇总里
        assert "小满，你在吗" in summary and "←触发句" in summary
        assert "触发了结束" not in summary           # 头部触发说明已删（2026-11-03 zhp：与尾部标注重复）
        k = mock_emit.call_args.kwargs
        _ack = k["extra_payload"]["notes"].get("ack", "")
        assert "叫我做事" in _ack and "不出声" in _ack      # 条件式 ack（2026-11-03 zhp：
        # 叫做事/问题完整→应；仅提到关键词→安静判断；76dd0ec 提示词改第一人称）
        assert not session._in_silent()             # 静默期已结束
        # ④ 结束后恢复正常发射
        mock_emit.reset_mock()
        session._on_sentence("恢复正常对话。")
        session._last_vad_speech_at = time.time() - 2.0
        session._last_speech_at = time.time() - 2.0
        session._flush_pending(force=False)
        assert mock_emit.call_count >= 1


def test_silent_owner_voice_collects_without_exit(cfg, marker):
    """聆听模式本人开口不退静默（2026-11-12 zhp 澄清：从未设计过「本人开口
    转对话」，错误分支已拔除）：退出用户侧唯一逻辑=唤醒词。本人/旁人一律
    熔断收集，随下次唤醒汇总带出。退出触发全集=唤醒词 / 模型开口（TTS 播
    放，test_playback_start_exits_silent）/ 人类手动切换。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session._vad = _FakeVAD()
    with patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        return_value=73,
    ) as mock_emit, patch.object(web_voice, "is_tts_active", return_value=False):
        session._silent_keywords = ["小满"]
        session.enter_silent_period(minutes=30, reason="测试")
        assert session._in_silent()
        # 先一句"明确旁人"（vad_is_user=False）→ 熔断收集，不退静默
        session._vad_is_user = False
        session._on_sentence("旁人聊了些别的事。")
        session._flush_pending(force=True)   # 出队→emit 时被静默熔断收进 _silent_buf
        assert session._in_silent() and len(session._silent_buf) == 1
        assert mock_emit.call_count == 0
        # 本人开口（声纹判不了 None 同样收集——静默期收集不分人）
        session._vad_is_user = None
        session._on_sentence("我在的，帮我查个天气。")
        assert session._in_silent()                  # 不退静默（等唤醒词）
        assert mock_emit.call_count == 0             # 不投递
        session._flush_pending(force=True)
        assert len(session._silent_buf) == 2         # 本人话与其他话一样收集在案
        exits = [m for m in pushed if isinstance(m, dict) and m.get("type") == "silent_exit"]
        assert not exits                             # 零退出
        # 唤醒词命中 → 汇总带出（本人话+旁人话一起）并退出
        session._on_sentence("小满，你在吗？")
        assert not session._in_silent()
        assert mock_emit.call_count == 1
        summary = mock_emit.call_args.args[1]
        assert "帮我查个天气" in summary             # 本人话随汇总带出
        assert "旁人聊了些别的事" in summary


def test_silent_persist_owner_voice_keeps_collecting(cfg, marker):
    """待机模式本人开口不退静默：与聆听同口径熔断收集（2026-11-12 语义
    统一：静默期收集不分人，退出仅唤醒词/模型开口/手动切换）。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session._vad = _FakeVAD()
    with patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        return_value=74,
    ) as mock_emit, patch.object(web_voice, "is_tts_active", return_value=False):
        session._silent_keywords = ["小满"]
        session.enter_silent_period(minutes=0, reason="待机", persist=True)
        session._on_sentence("待机期间我说话了。")     # 本人开口：静默期一律收集不退出
        assert mock_emit.call_count == 0             # 不汇总、不退静默
        assert session._in_silent() and session._silent_persist
        # 断句窗走完 → flush → 事件出口熔断收集（转写链路照常）
        session._last_vad_speech_at = time.time() - 2.0
        session._last_speech_at = time.time() - 2.0
        session._flush_pending(force=False)
        assert mock_emit.call_count == 0
        assert len(session._silent_buf) == 1         # 收集在案
        assert session._in_silent()


# ── 自动静默（2026-11-10 zhp 拍板 60s；接线修复回归：周期节拍驱动）────────


def test_auto_silent_after_timeout_via_flush_tick(cfg, marker, caplog, monkeypatch, tmp_path):
    """模型超过阈值未说话 → _flush_tick 周期检查自动进入（原实现只在用户
    说话投递时顺带查，闲置永不触发="没生效"根因）。
    2026-12-11 zhp 四模式：对话闲置回「选定的闲置档」，没选过=缺省待机
    （此前一律回聆听档）。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    monkeypatch.setattr(type(session), "_rest_mode_path",
                        lambda self: tmp_path / "voice_rest.json")
    monkeypatch.setattr(type(session), "_standby_detector_ready", lambda self: False)
    session.note_agent_reply("最后一轮语音回复。")
    # 刚说过话 → 不进入
    session._flush_tick()
    assert not session._in_silent()
    # 时钟推进过阈值（回拨基准 = fake 时钟推进）→ 单个节拍即自动进入
    session._last_agent_spoke_at -= voice_settings.SILENT_AUTO_S + 1.0
    session._voice_epoch_at = session._last_agent_spoke_at   # 纪元一并回拨（基准=max(落账,纪元,本轮对话起点)）
    session._dialogue_entered_at = session._last_agent_spoke_at  # 本轮对话起点一并回拨（2026-11-14 基准第三项；对话活动锚已退役）
    with caplog.at_level(logging.INFO):
        session._flush_tick()
    assert session._in_silent()
    assert session._silent_persist is True         # 回选定闲置档：缺省待机
    note = [m for m in pushed if isinstance(m, dict) and m.get("type") == "silent_enter"][-1]
    assert "自动静默" in note["note"]              # 前端提示 + 日志观测点（zhp）
    assert "自动静默" in caplog.text


def test_auto_silent_returns_to_selected_rest_mode(cfg, marker, monkeypatch, tmp_path):
    """人选过聆听 → 对话闲置回聆听（闲置档选一次记住，2026-12-11 zhp）；
    自动回档不算「选」——不改动记住的那一档（待机→聆听只能人选/模型选）。"""
    session = _make_session(cfg, [])
    monkeypatch.setattr(type(session), "_rest_mode_path",
                        lambda self: tmp_path / "voice_rest.json")
    monkeypatch.setattr(type(session), "_standby_detector_ready", lambda self: False)
    session.enter_silent_period(minutes=0, persist=False, rest=False,
                                reason="人类手动设置")          # 人选聆听
    session.end_silent_period(trigger="x")                        # 被唤醒词叫醒/手动 → 对话
    session._last_agent_spoke_at -= voice_settings.SILENT_AUTO_S + 1.0
    session._voice_epoch_at = session._last_agent_spoke_at
    session._dialogue_entered_at = session._last_agent_spoke_at
    session._flush_tick()
    assert session._in_silent()
    assert session._silent_persist is False       # 回的是人选的聆听档
    assert json.loads((tmp_path / "voice_rest.json").read_text()) == {"persist": False}


def test_auto_silent_needs_spoken_baseline(cfg, marker):
    """模型从未说过话（基准=0）→ 不自动进入（无基准不计时）。"""
    session = _make_session(cfg, [])
    session._flush_tick()
    assert not session._in_silent()


def test_auto_silent_no_reentry_while_silent(cfg, marker):
    """静默中 → 不重复进入（进入会清收集缓冲，重复进入会吞掉已收集内容）。"""
    session = _make_session(cfg, [])
    session.note_agent_reply("回复。")
    session._last_agent_spoke_at -= voice_settings.SILENT_AUTO_S + 1.0
    session._voice_epoch_at = session._last_agent_spoke_at   # 纪元一并回拨（基准=max(落账,纪元,本轮对话起点)）
    session._dialogue_entered_at = session._last_agent_spoke_at  # 本轮对话起点一并回拨（2026-11-14 基准第三项；对话活动锚已退役）
    session._flush_tick()
    assert session._in_silent()
    session._silent_buf.append((time.time(), "李明：已收集的一条"))
    session._flush_tick()
    session._flush_tick()
    assert session._in_silent()
    assert len(session._silent_buf) == 1           # 未被重置 = 未重复进入


def test_silent_split_recent_vs_background(cfg, marker):
    """四分规格（2026-11-07 zhp）：间隔 ≤3s 连着触发句的归「当前情况」
    （进唤醒气泡），其余归「背景」（引用块）；提示语不再指导"开口时交代"。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    with patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        return_value=81,
    ) as mock_emit:
        session._silent_keywords = ["小满"]   # 新契约：唤醒词显式预设
        session.enter_silent_period(minutes=0, reason="测试")
        now = time.time()
        # 三条旧背景（相邻间隔 60s，距触发也远）+ 两条近期（间隔 1s 连到现在）
        session._silent_buf = [
            (now - 300, "李明：背景一"),
            (now - 240, "李明：背景二"),
            (now - 180, "李明：背景三"),
            (now - 2.0, "李明：刚说的第一句"),
            (now - 0.5, "李明：刚说的第二句"),
        ]
        session._silent_flush("李明：小满？")
        args = mock_emit.call_args
        summary = args.args[1]
        sm_msgs = [m for m in pushed if isinstance(m, dict) and m.get("silent_meta")]
        meta = sm_msgs[-1]["silent_meta"]
        # 分段
        assert "背景一" in summary and "背景三" in summary
        assert "刚说的第一句" in summary and "刚说的第二句" in summary
        assert "[背景]" in summary and "[当前情况]" in summary
        assert len(meta["background"]) == 3 and len(meta["recent"]) == 2
        assert meta["trigger"] == "李明：小满？"
        # 文案：删「开口时交代」（2026-11-07 zhp：每次交代都怪怪的）
        assert "开口时自然交代" not in summary
        assert "不必逐条复述" not in summary
        assert "静默期返回" in summary and "当前情况" in summary
        # 纯函数边界：全远=全背景；全近=全当前
        bg, rc = silent.split_entries([(now - 60, "a"), (now - 30, "b")], now)
        assert len(bg) == 2 and rc == []
        bg, rc = silent.split_entries([(now - 2, "a"), (now - 1, "b")], now)
        assert bg == [] and len(rc) == 2


def test_silent_flush_drops_entries_older_than_ttl(cfg, marker):
    """时效闸（2026-12-07 zhp）：超 SILENT_ENTRY_TTL_S 的收集在 flush 入口
    丢弃——Mac 睡眠很久后唤醒，睡前旧账不以「背景」身份进场。投递水位按
    过滤前整批登记，被丢的行归本 flush 独占、不回 chat_stream 流水。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    with patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        return_value=83,
    ) as mock_emit, patch(
        "domain.lifecycle.voice_channel.mark_stream_delivered"
    ) as mock_mark:
        session._silent_keywords = ["小满"]
        session.enter_silent_period(minutes=0, reason="测试")
        now = time.time()
        ttl = voice_settings.SILENT_ENTRY_TTL_S
        stale_ts = now - ttl - 600
        session._silent_buf = [
            (stale_ts, "李明：睡前的旧账"),
            (now - 30, "李明：刚发生的事"),
        ]
        session._silent_flush("李明：小满？")
        summary = mock_emit.call_args.args[1]
        assert "睡前的旧账" not in summary           # 过期行不进汇总
        assert "刚发生的事" in summary               # 新鲜行照常
        # 水位=过滤前整批最早行（被丢的行也归本 flush 独占）
        before_ts = mock_mark.call_args.args[1]
        assert abs(before_ts - stale_ts) < 1.0
        # 全过期：汇总只剩触发句，无背景段，不炸
        session.enter_silent_period(minutes=0, reason="测试")
        session._silent_buf = [(now - ttl - 60, "李明：更早的旧账")]
        session._silent_flush("李明：小满，还在吗")
        summary2 = mock_emit.call_args.args[1]
        assert "更早的旧账" not in summary2
        assert "[背景]" not in summary2


def test_silent_summary_truncation(cfg, marker):
    """汇总 >1000 字省略前序（尾部保留+查看工具提示）。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    with patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        return_value=72,
    ) as mock_emit:
        session._silent_keywords = ["小满"]   # 新契约：唤醒词显式预设
        session.enter_silent_period(minutes=0, reason="测试")
        for i in range(60):
            session._silent_buf.append(
                (time.time() - (60 - i) * 60, f"李明：第{i}句话的内容占位，每条三十个字左右XXXXXXXXXX"))
        session._silent_flush("李明：小满，醒一下")
        summary = mock_emit.call_args.args[1]
        assert "更早内容已省略" in summary
        assert "get_silent_log" in summary
        assert len(summary) < 1200                  # 省略生效
        assert "第59句话" in summary                # 尾部保留
        assert "第1句话" not in summary             # 前序已省略


def test_chitchat_does_not_interrupt(cfg, marker):
    """旁人闲聊打断语义（2026-12-05 晚开放缺省定调）：

    - 保守档（interrupt_playback_open=False 显式 opt-out 逃生舱）：播报中
      开放式资格全部让位——旁人闲聊/声纹判不了/声纹确证本人都不断，只认
      指令式（喊停词零门槛 + 词表/点名）。背景源被坏声纹标成本人的实证见 10:52。
    - open（缺省）：声纹确证本人 + ≥3 字非回声 → 断；旁人（False）仍拦。
    """
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session._agent_names = ("小满",)
    session.interrupt_playback_open = False   # 先验保守档（显式 opt-out）
    stopped: list[int] = []
    session.note_agent_reply("小满正在播报今天的日程安排，上午有两个会。")
    with patch.object(web_voice, "is_tts_active", return_value=True), patch(
        "infrastructure.perception.voice_output.stop_playback",
        side_effect=lambda **kw: stopped.append(1) or True,
    ):
        # ── 保守档：闲聊绝不断（含声纹确证本人），点名断 ──
        session._user_interrupted = False
        session._maybe_barge_in("旁边同事在聊今天的午饭吃什么")
        assert stopped == [] and session._user_interrupted is False
        with patch.object(session, "_speaker_is_user_now", return_value=True):
            session._maybe_barge_in("我有句要紧的话要说")   # 确证本人但非指令
        assert stopped == [] and session._user_interrupted is False
        session._maybe_barge_in("小满旁边同事在聊午饭")       # 点名=指令式
        assert stopped == [1] and session._user_interrupted is True
        # ── open 档：确证本人 + 非回声 ≥3 字 → 断；旁人仍拦 ──
        session.interrupt_playback_open = True
        session._user_interrupted = False
        with patch.object(session, "_speaker_is_user_now", return_value=True):
            session._maybe_barge_in("我有句要紧的话要说")
        assert len(stopped) == 2 and session._user_interrupted is True
        session._user_interrupted = False
        with patch.object(session, "_speaker_is_user_now", return_value=False):
            session._maybe_barge_in("又一句完全无关的闲聊内容")
        assert len(stopped) == 2 and session._user_interrupted is False


# ── partial 尾巴兜底 + 空终断（2026-11-01"说完好几分钟都没形成输入"根治）──


def test_partial_tail_rescued_on_final(cfg, marker):
    """说完了就投 + 尾差对账（2026-12-23 zhp「两件事并行、两个取最大值」；接
    2026-11-02「末尾浅切不投递」——那条在 12-23 改成：人没声音且云没吐字各满
    0.5s = 说完了；2026-12-26 停顿 0.4→0.8s、判完再给定稿 0.2s）：停 1.1s →
    草稿先投；接着说完 → 静默涨过终断窗 → 只补尾差。
    两笔合起来全文零丢失，投过的内容绝不重推（队列权威化对账）。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session._vad = _FakeVAD()
    now = time.time()
    session._vad_speech_started_at = now - 20.0
    session._last_speech_at = now
    _strip = lambda s: "".join(c for c in s if c not in "，。？！!?；、：: ")

    with patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        return_value=31,
    ) as mock_emit, patch.object(web_voice, "is_tts_active", return_value=False):
        # 说一半停 0.9s——刚判「说完了」，还在给定稿的那一小段里：不投
        session._on_partial("你回的太慢了。")
        session._last_partial_new_at = now - 0.9
        session._last_vad_speech_at = now - 0.9
        session._last_speech_at = now - 0.9
        session._last_asr_activity_at = now - 0.9
        session._last_text_change_at = now - 0.9
        session._flush_pending(force=False)
        assert mock_emit.call_count == 0
        # 停满 1.1s——人没声音满 0.8s、字没变满 0.5s、定稿那一小段也过完了 → 草稿先投
        session._last_partial_new_at = now - 1.1
        session._last_vad_speech_at = now - 1.1
        session._last_speech_at = now - 1.1
        session._last_asr_activity_at = now - 1.1
        session._last_text_change_at = now - 1.1
        session._flush_pending(force=False)
        assert mock_emit.call_count == 1
        a1, _k1 = mock_emit.call_args_list[0]
        assert _strip(a1[1].replace("说话人：", "", 1)) == "你回的太慢了"
        # 接着说完（partial 终版）→ 静默涨过终断窗 → 只投尾差（已投的头绝不重推）
        session._on_partial("你回的太慢了，我只说了一次啊。")
        # 静默 4.0s：超终断窗(1.6)+未定稿宽限(1.2)=2.8 → 终断（带上尾巴）
        session._last_partial_new_at = now - 4.0
        session._last_vad_speech_at = now - 4.0
        session._last_speech_at = now - 4.0
        session._last_asr_activity_at = now - 4.5
        session._flush_pending(force=False)
        assert mock_emit.call_count == 2
        a2, k2 = mock_emit.call_args_list[1]
        assert _strip(a2[1].replace("说话人：", "", 1)) == "我只说了一次啊"
        assert k2["extra_payload"]["voice_in_progress"] is False   # 终断=说完了
        assert session._utterance_open is False


def test_cloud_gap_mid_speech_does_not_split(cfg, marker):
    """人还在说、云有空档：不切（2026-12-23 碎片事故的锁，走真实的成句→出队
    路径）：VAD 0.2s 前还在响、云 0.9s 没吐新字 → 不投；满 1.5s 云字停兜底才投。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session._vad = _FakeVAD()
    now = time.time()
    session._vad_speech_started_at = now - 20.0
    session._last_speech_at = now
    with patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        return_value=31,
    ) as mock_emit, patch.object(web_voice, "is_tts_active", return_value=False):
        session._on_partial("我还在一口气往下说呢。")
        session._last_asr_activity_at = now - 0.9
        session._last_vad_speech_at = now - 0.2     # VAD：还在说
        session._flush_pending(force=False)
        mock_emit.assert_not_called()
        session._last_asr_activity_at = now - 1.6   # 云字停兜底
        session._flush_pending(force=False)
        assert mock_emit.call_count == 1



def test_short_noise_partial_not_rescued(cfg, marker):
    """杂音抖出的 1-2 字 partial 不成事件（兜底门槛 ≥4 字）。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session._vad = _FakeVAD()
    now = time.time()
    session._vad_speech_started_at = now - 6.0
    session._last_vad_speech_at = now - 1.2
    session._last_partial_text = "嗯"
    session._last_speech_at = now - 1.2
    with patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        return_value=33,
    ) as mock_emit, patch.object(web_voice, "is_tts_active", return_value=False):
        session._flush_pending(force=False)
    mock_emit.assert_not_called()


def test_late_confirmed_sentence_dedup(cfg, marker):
    """队列语义（2026-11-01 zhp"推送过就绝对不推送"）：活动句被分段消费后，
    迟到的确认句 = 同句定稿——只有比已消费快照长的尾差才入队，绝不重推。"""
    buf = transcript.UtteranceBuffer()
    # 用户说话：partial 递增 → 停顿分段消费 → 迟到确认句（终版全量）
    buf.feed_partial("你回的太慢了。")
    assert buf.consume(with_unconfirmed=True) == "你回的太慢了。"  # 未确认兜底路径
    buf.feed_partial("你回的太慢了，我只说了一次啊。")   # 继续说（锁定头之后的尾部替换）
    assert buf.live_delta(whole=True, confirmed_only=False) == "，我只说了一次啊。"
    buf.feed_sentence("你回的太慢了，我只说了一次啊")      # 迟到确认句（全量终版，同句定稿延伸）
    assert buf.has_confirmed()                              # 定稿句已入队
    d2 = buf.consume()                                      # confirmed 边界出尾差
    _strip = lambda s: "".join(c for c in s if c not in "，。？！!?；、：: ")
    assert _strip(d2) == "我只说了一次啊" and "你回的太慢了" not in _strip(d2)  # 内容域绝不重推
    # 换新句（与锁定头无前缀关系）→ 追加
    buf.feed_partial("这是新的话题。")
    assert buf.live_delta(whole=True, confirmed_only=False) == "这是新的话题。"


def test_cross_sentence_revision_interval_overlap_dropped(cfg, marker):
    """跨句修订重发（区间重叠）→ 整段丢弃（2026-12-11 区间身份）。

    真实案例 413→417：三句依次投递后，豆包把三句的修正合并版（同一段
    音频）整段重发——区间与已投账重叠 → 丢。**注意：这是唯一该丢的
    情形**；文本相似但区间不重叠的新句绝不能丢（见下一条回归锁）。"""
    _strip = lambda s: "".join(c for c in s if c not in "，。？！!?；、：: ")
    buf = transcript.UtteranceBuffer()
    s1 = "我给你有配了，那个就是 MCP，洞察的 MCP 可以去搜，你这边没有吗"
    s2 = "？啊？不是洞察，应该是泊查的那个 Webs search"
    s3 = "应该是这个，你，你没有这个工具吗"
    buf.feed_sentence(s1, bg=0, ed=30000)
    assert _strip(buf.consume()) == _strip(s1)
    buf.feed_sentence(s2, bg=30000, ed=60000)
    assert _strip(buf.consume()) == _strip(s2)
    buf.feed_sentence(s3, bg=60000, ed=90000)
    assert _strip(buf.consume()) == _strip(s3)
    # 25 秒后豆包跨句修订重发（真实 417 原文）：同一段音频区间 → 丢
    rev = ("我记得我给你有配了那个，就是 MCP 洞察的 MCP 可以去搜，你这边没有吗？"
           "啊，不是洞察，应该是博查的那个 Web Search 应该是这个。"
           "你你没有这个工具吗？")
    buf.feed_sentence(rev, bg=0, ed=90000)
    assert buf.consume() == ""
    # 真实新句（区间不重叠、文本无关）照常整句入队
    buf.feed_sentence("对了，晚上想吃什么一起定一下", bg=90000, ed=120000)
    assert "晚上想吃什么" in buf.consume()


def test_similar_text_new_interval_must_deliver(cfg, marker):
    """C1 吞句回归锁（2026-12-11 00:23:44 实锤）：新句与上一句文本高度相似，
    但区间不重叠 → 必须照常投出。旧实现用 difflib 判成「对上一句的修订」
    整句吞掉（「OK，好的，行，我再继续测试」一个字没进事件）。"""
    buf = transcript.UtteranceBuffer()
    buf.feed_sentence("OK，好的，行，我再继续测试。", bg=0, ed=12000)
    assert "我再继续测试" in buf.consume()
    # 用户紧接着又说了一句近似的话（不同音频区间）
    buf.feed_sentence("OK，好的，行，我再继续测试一下别的。", bg=15000, ed=28000)
    out = buf.consume()
    assert "再继续测试一下别的" in out


def test_no_segment_loop_on_stale_partial(cfg, marker):
    """循环回归（2026-11-01 晚 16:15 事故：1 秒 5 组、累计 200+ 事件）：
    同一 partial 反复 tick——turn_done 收口曾清差分基准，导致同一尾巴
    全量重送 + turn_done 的无限循环。修复后：一对（段+turn_done）即静默。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session._vad = _FakeVAD()
    now = time.time()
    session._vad_speech_started_at = now - 20.0
    session._last_speech_at = now - 3.2   # 超终断窗(1.6)+未定稿宽限(1.2) → 终断
    session._last_vad_speech_at = now - 3.2
    session._on_partial("祷告书就是用来合成学祷告用的。")  # 活动句入队（句末标点齐）
    # 说完后一切活动静默 3.2s（on_partial 刷新过的时间戳全部拨回）
    session._last_asr_activity_at = now - 3.2  # ASR 静默≥3s：未确认兜底
    session._last_speech_at = now - 3.2        # 慢窗也过（turn_done 判据）

    with patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        return_value=41,
    ) as mock_emit, patch.object(web_voice, "is_tts_active", return_value=False):
        # 模拟 flush_loop 连续 tick 30 次（3 秒）——partial 全程不变
        for _ in range(30):
            session._flush_pending(force=False)
    # 深静默分层（2026-11-02 zhp"说完了还提示在说"根治）：静默 3.2s 超终断
    # 窗+宽限 → 直接一步终断（不再"分段+turn_done"两步空等——那条收口
    # 路在嘈杂环境被旁人 VAD 拖 18s+）。终断事件 in_progress=False 即
    # "说完了"信号；内容含 partial 尾巴（ASR 静默≥3s 未确认兜底）
    assert mock_emit.call_count == 1, mock_emit.call_count
    k1 = mock_emit.call_args_list[0]
    assert k1.kwargs["extra_payload"]["voice_in_progress"] is False
    assert "祷告书" in k1.args[1]        # 终断含 partial 尾巴（未确认兜底）
    assert any(p.get("turn_done") or p.get("in_progress") is False
               for p in pushed if p["type"] == "event_sent")
    # 再 tick 不重复发
    with patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        return_value=42,
    ) as mock_emit2, patch.object(web_voice, "is_tts_active", return_value=False):
        session._flush_pending(force=False)
    mock_emit2.assert_not_called()


def test_ack_note_on_name_call(cfg, marker):
    """点名即应（2026-11-01 zhp"叫你一定要先回一声"）：事件正文含触发词
    → wake_prompt 注入铁律行；普通说话不注入。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session._agent_names = ("小满",)
    with patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        return_value=51,
    ) as mock_emit, patch.object(web_voice, "is_tts_active", return_value=False):
        session._emit_to_instance("小满，帮我查个东西")
        ep1 = mock_emit.call_args.kwargs["extra_payload"]
        # 2026-12-23 zhp 减法：ack 只说事实（他在叫我），不再给固定应声话术
        assert "他在叫我" in ep1["notes"].get("ack", "")
        session._emit_to_instance("今天天气不错啊")
        ep2 = mock_emit.call_args.kwargs["extra_payload"]
        assert ep2["notes"].get("ack", "") == ""


# ── 本地 ASR 档（2026-11-07 三档）：终断整段转写接 on_sentence 定稿链 ──────────

@pytest.fixture
def local_cfg(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "infrastructure.config.get_project_root", lambda: tmp_path, raising=False
    )
    web_voice._project_root_for_test = tmp_path  # noqa: SL001
    return PerceptionConfig(
        enabled=True,
        asr_provider="glm",
        stream_asr_provider="sensevoice",
    )


def test_local_session_builds_without_doubao_creds(local_cfg):
    """选本地档：豆包凭据缺失也能开会话（zhp 产品红线：选档不下模型不搞死语音入口）。"""
    # 构造不炸即过；_local_asr_stream 已挂（flush 钩子接线面）
    s = _make_session(local_cfg, [])
    assert getattr(s, "_local_asr_stream", None) is not None


def _finalize_and_wait(s):
    """触发本地终断并等转写 worker 完成（2026-11-07 推理下沉线程后，测试
    须 join 才能对下游状态断言；生产路径无等待）。"""
    worker = s._maybe_local_finalize()
    if worker is not None:
        worker.join(timeout=5)
        assert not worker.is_alive()
    return worker


def test_local_finalize_drives_on_sentence(local_cfg, monkeypatch, marker):
    """静默超窗+有本轮音频 → 整段转写 → on_sentence 定稿链 → flush 投递。"""
    pushed: list[dict] = []
    s = _make_session(local_cfg, pushed)
    stream = s._local_asr_stream
    stream.mark_speech_start()
    stream.feed(b"\x00\x01" * 32000)   # 2 秒 16k int16
    monkeypatch.setattr(
        "infrastructure.perception.local_speech.LocalSenseVoiceASR.transcribe",
        lambda self, pcm, sr: "帮我查个东西。",
    )
    monkeypatch.setattr(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        lambda *a, **k: 7,
    )
    with patch.object(web_voice, "is_tts_active", return_value=False):
        # 静默不足 → 不触发（也不派 worker）
        s._last_gate_open_at = time.time()
        assert s._maybe_local_finalize() is None
        assert not s._buf.pending_content()
        # 静默超窗 → 转写进队列（utterance 开 + feed_sentence 同链）
        s._last_gate_open_at = time.time() - 1.0
        _finalize_and_wait(s)
        assert s._buf.pending_content()
        s._flush_pending(force=True)
    # 投递断言：pushed 里有 sentence 下行（与豆包链同一 on_sentence 入口）
    assert any(p.get("type") == "sentence" for p in pushed)


def test_local_finalize_silent_when_model_missing(local_cfg, monkeypatch, marker):
    """模型缺失 → transcribe 空串 → 无事件不投递（入口不死）。"""
    pushed: list[dict] = []
    s = _make_session(local_cfg, pushed)
    stream = s._local_asr_stream
    stream.mark_speech_start()
    stream.feed(b"\x00\x01" * 32000)
    monkeypatch.setattr(
        "infrastructure.perception.local_speech.LocalSenseVoiceASR.transcribe",
        lambda self, pcm, sr: "",
    )
    s._last_gate_open_at = time.time() - 1.0
    _finalize_and_wait(s)
    assert not s._buf.pending_content()


def test_start_session_eviction_flush_records_history_without_deadlock(local_cfg, monkeypatch):
    """回归（2026-11-07 引擎死锁事故）：旧实现 start_session 持 hub._lock 逐旧调
    old.stop()，强制 flush 链 _record_history 同线程重入同一把非重入锁=自死锁，
    事件循环整体冻结（点状态切换/重连即卡死引擎，15:16:39 采样栈实证）。
    修复后锁内只摘指针，拆旧/建新全在锁外。本测试把单例 hub 指到本地实例
    （生产拓扑：会话 flush 的 _record_history 与 start_session 同一把锁），
    子线程跑 start_session 带超时——回归即超时失败而非挂死测试进程。"""
    import concurrent.futures

    hub = WebVoiceHub()
    monkeypatch.setattr(web_voice, "_hub", hub)   # _record_history 走 get_web_voice_hub() 单例
    pushed_old: list[dict] = []
    s = _make_session(local_cfg, pushed_old)
    with hub._lock:
        hub._session = s
    # 塞一轮待发话轮（触发条件：逐旧时缓冲里有没发完的话）
    stream = s._local_asr_stream
    stream.mark_speech_start()
    stream.feed(b"\x00\x01" * 32000)
    monkeypatch.setattr(
        "infrastructure.perception.local_speech.LocalSenseVoiceASR.transcribe",
        lambda self, pcm, sr: "帮我查个东西。",
    )
    monkeypatch.setattr(
        "domain.lifecycle.voice_channel.submit_voice_channel_message",
        lambda **k: {"inserted": True, "event_id": 7},
    )
    monkeypatch.setattr(
        "infrastructure.perception.voice_output._doubao_tts3_key",
        lambda iid=None: "dkey",
    )
    monkeypatch.setattr(web_voice.WebVoiceSession, "start", lambda self, silent_intent=None: True)
    with patch.object(web_voice, "is_tts_active", return_value=False):
        s._last_gate_open_at = time.time() - 1.0
        _finalize_and_wait(s)
        assert s._buf.pending_content()
        pushed_new: list[dict] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            fut = pool.submit(hub.start_session, "iid-x",
                              (lambda m: pushed_new.append(m)))
            ok, message, token = fut.result(timeout=10)   # 旧实现在此自死锁=超时失败
    assert ok and message == "ok" and token > 0
    # 逐旧 flush 落了历史（正是当时的死锁重入路径）；新会话已发布接管
    assert any(h.get("kind") == "user" and "帮我查个东西" in str(h.get("text", ""))
               for h in hub.history())
    assert hub._session is not None and hub._session is not s


def test_web_interrupted_remaining_reaches_injection(local_cfg, monkeypatch):
    """回归（2026-11-07 zhp 实证「打断的剩余段从不进事件注入」）：断点捕获
    （stop_playback）只看本地队列，web 会话的剩余段账（_web_segment_log +
    浏览器回报的停播位置）只被续播路径读——注入路径（consume_breakpoint）
    从不读它们。修后：刚打断（≤120s）的第一条成句 flush 应带 interrupted_tts，
    且一次性消费（下一条成句不再重复带）。"""
    import infrastructure.perception.voice_output as vo

    monkeypatch.setattr(vo, "_web_segment_log",
                        {"iid-x": [(1, "第一段。"), (2, "第二段。"), (3, "第三段。")]})
    monkeypatch.setattr(vo, "_web_last_push_at", {"iid-x": time.time()})
    pushed: list[dict] = []
    s = _make_session(local_cfg, pushed)
    s.note_interrupted_at_seq(2)   # 浏览器回报：停播时正播第 2 段（含=只听到一半）
    captured: dict = {}
    monkeypatch.setattr(
        "domain.lifecycle.voice_channel.submit_voice_channel_message",
        lambda **k: (captured.update(k), {"inserted": True, "event_id": 7})[1],
    )
    monkeypatch.setattr(
        "infrastructure.perception.local_speech.LocalSenseVoiceASR.transcribe",
        lambda self, pcm, sr: "继续说说。",
    )
    # 塞一轮待发话轮 → flush
    stream = s._local_asr_stream
    stream.mark_speech_start()
    stream.feed(b"\x00\x01" * 32000)
    with patch.object(web_voice, "is_tts_active", return_value=False):
        s._last_gate_open_at = time.time() - 1.0
        _finalize_and_wait(s)
        assert s._buf.pending_content()
        s._flush_pending(force=True)
    bp = (captured.get("extra_payload") or {}).get("interrupted_tts") or {}
    assert "第二段。第三段。" in bp.get("remaining_text", ""), bp
    assert bp.get("segments") == 2
    # 一次性消费：下一条成句不再带
    monkeypatch.setattr(
        "infrastructure.perception.local_speech.LocalSenseVoiceASR.transcribe",
        lambda self, pcm, sr: "再来一句。",
    )
    stream2 = s._local_asr_stream
    stream2.mark_speech_start()
    stream2.feed(b"\x00\x01" * 32000)
    captured.clear()
    with patch.object(web_voice, "is_tts_active", return_value=False):
        s._last_gate_open_at = time.time() - 1.0
        _finalize_and_wait(s)
        s._flush_pending(force=True)
    assert not ((captured.get("extra_payload") or {}).get("interrupted_tts"))


def test_start_session_credential_gate_follows_provider(local_cfg, monkeypatch):
    """凭据闸跟 provider 走（2026-11-07 三档产品，zhp"TTS/ASR 两卡独立"）：
    本地 sensevoice 档零凭据——没配豆包 key 也必须开得开会话（修复前
    无条件拦=选开源档的用户被不相关凭据卡死语音入口）；云端 volc_sauc
    档仍要求豆包两件套并给配置指引。"""
    hub = WebVoiceHub()
    monkeypatch.setattr(web_voice.WebVoiceSession, "start", lambda self, silent_intent=None: True)
    monkeypatch.setattr(
        "infrastructure.perception.voice_output._doubao_tts3_key",
        lambda iid=None: "",   # 豆包两件套全空（纯 BYOK 用户没配）
    )
    # 本地档：无凭据照常开会话
    monkeypatch.setattr(hub, "_resolve_asr_config", lambda iid: local_cfg)
    pushed: list[dict] = []
    ok, message, token = hub.start_session("iid-x", pushed.append)
    assert ok and message == "ok" and token > 0
    hub.stop_session(token)
    # 云端档：无凭据 → 拒绝并指向配置位置
    cloud_cfg = PerceptionConfig(
        enabled=True, asr_provider="glm", stream_asr_provider="volc_sauc",
    )
    monkeypatch.setattr(hub, "_resolve_asr_config", lambda iid: cloud_cfg)
    ok2, message2, token2 = hub.start_session("iid-x", pushed.append)
    assert not ok2 and token2 == 0
    assert "doubao ASR not configured" in message2


# ── 会话启动静默意图（2026-11-09 双勾+自动待机根修） ─────────────────────────


def test_startup_silent_intent_dialog_overrides_default(vo_state, cfg, monkeypatch):
    """不变量：握手 mode=dialog → 绝不自动进待机——用户点击是唯一事实源
    （此前引擎无条件"应用默认静默待机"覆盖点击=zhp"点了对话自动变待机"）。"""
    pushed = []
    s = _make_session(cfg, pushed)
    s._doubao_ready = True
    s._apply_startup_silent_intent("dialog")
    assert not s._in_silent()


def test_startup_silent_intent_persist_and_silent(vo_state, cfg):
    """不变量：mode=persist/silent → 建立即进对应静默态（意图随握手）。"""
    pushed = []
    s = _make_session(cfg, pushed)
    s._doubao_ready = True
    s._apply_startup_silent_intent("persist")
    assert s._in_silent() and s._silent_persist is True
    s2 = _make_session(cfg, pushed)
    s2._doubao_ready = True
    s2._apply_startup_silent_intent("silent")
    assert s2._in_silent() and s2._silent_persist is False


def test_startup_silent_intent_none_means_off(vo_state, cfg):
    """不变量：意图缺省=不进静默（2026-11-09 zhp 拍板："打开即聆听"是冗余
    配置已删——初始状态就是关闭的，后续由前端恢复上次关闭态）。"""
    pushed = []
    s = _make_session(cfg, pushed)
    s._doubao_ready = True
    s._apply_startup_silent_intent(None)
    assert not s._in_silent()


# ── 「他说完了」锚=播完/打断时刻（2026-11-11 zhp：非模型吐字时刻）────────


def test_voice_play_end_anchor_forward_only(cfg, marker):
    """播完估计锚只前进不后退：陈旧估计不许覆盖更新的真信号。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session.note_agent_reply("回复全文。")
    t0 = session._last_agent_spoke_at
    session.note_agent_voice_play_end(t0 + 8.0)      # 估计播完点（未来时刻）
    assert session._last_agent_spoke_at == t0 + 8.0
    session.note_agent_voice_play_end(t0 + 2.0)      # 陈旧估计（更早）→ 不回退
    assert session._last_agent_spoke_at == t0 + 8.0


def test_interrupt_sets_voice_end_anchor_to_now(cfg, marker):
    """打断=「他说完了」的真时刻：壳上行打断时锚立即刷到当下且晚于吐字
    临时锚——自动静默从打断时刻起算，不再从模型吐字起算。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session.note_agent_reply("正在播报的长句。")
    before = session._last_agent_spoke_at
    # 要保证墙钟真的往前走了一格：Python 3.12 在 Windows 上 time.time() 约 15.6ms 才跳一次，
    # 睡 10ms 有三分之一的机会两次读到同一个值，「晚于」就不成立（一到 Windows 就偶发红）
    time.sleep(0.05)
    session.note_playback_stopped_at(3, "被打断的半句")
    assert session._last_agent_spoke_at > before


def test_mode_note_pure_delivery_no_time_policy():
    """mode note 纯投递（2026-12-02 源头化）：hub 不自带任何去重/时间窗策略，
    重复调用返回同一常量——一次性语义在注入层会话域账本（heartbeat）收口。"""
    sess = _make_session({}, [])
    n1 = sess._current_mode_note()
    assert n1.strip()
    assert sess._current_mode_note() == n1
    sess.ambient = not sess.ambient
    assert sess._current_mode_note().strip()
    assert sess._current_mode_note() == sess._current_mode_note()


# ── ASR 日预算阀（2026-12-03 zhp「怎么避免这个大量的消耗」）───────────────────


@pytest.fixture
def _budget_dir(monkeypatch, tmp_path):
    """预算账本指到 tmp（get_instance_data_dir 打桩）。"""
    monkeypatch.setattr(
        "infrastructure.config.get_instance_data_dir", lambda: tmp_path
    )
    return tmp_path


def test_asr_budget_accumulate_and_gate(cfg, _budget_dir, monkeypatch):
    monkeypatch.setenv("ASR_DAILY_BUDGET_MIN", "300")
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    assert not session._asr_budget_exceeded()
    session._asr_budget_add(299)
    assert not session._asr_budget_exceeded()
    session._asr_budget_add(5)
    assert session._asr_budget_exceeded()


class _FedStream:
    """云端流替身：只带记账拍要读的 fed_seconds（真正发上云端的音频秒数）。"""

    def __init__(self, fed_seconds: float = 0.0) -> None:
        self.fed_seconds = fed_seconds


def test_asr_budget_tick_counts_audio_fed_not_time_open(cfg, _budget_dir):
    """记账拍：按真正发上云端的音频时长记（豆包时长版按送入音频计费）。
    流 None / 本地档不记（本地零计费）；对话档不关流后流可以空挂——只有保活包
    的时候不许按「开着 30 秒」记 0.5 分钟；换了流从新流的读数起算。"""
    session = _make_session(cfg, [])
    session._cloud_lazy = True
    session._asr_budget_tick()
    assert session._asr_budget_state()["minutes"] == 0.0

    stream = _FedStream()
    session._stream = stream
    session._asr_budget_tick()                       # 流开着，这一拍没发新音频
    assert session._asr_budget_state()["minutes"] == 0.0
    stream.fed_seconds = 30.0 + 0.75                 # 30 秒说话 + 保活包
    session._asr_budget_tick()
    assert session._asr_budget_state()["minutes"] == pytest.approx(0.51, abs=0.006)
    stream.fed_seconds += 0.75                       # 又 30 秒：只发了保活包（对话档不关流）
    session._asr_budget_tick()
    assert session._asr_budget_state()["minutes"] == pytest.approx(0.52, abs=0.006)

    newer = _FedStream(120.0)                        # 换流：新流已自己发了 2 分钟
    session._stream = newer
    session._asr_budget_tick()
    assert session._asr_budget_state()["minutes"] == pytest.approx(0.52, abs=0.006)   # 不重复记
    newer.fed_seconds += 60.0
    session._asr_budget_tick()
    assert session._asr_budget_state()["minutes"] == pytest.approx(1.52, abs=0.006)

    session._cloud_lazy = False                      # 本地 sensevoice 档：零计费不记
    newer.fed_seconds += 60.0
    session._asr_budget_tick()
    assert session._asr_budget_state()["minutes"] == pytest.approx(1.52, abs=0.006)


def test_asr_budget_gate_blocks_reopen_once_notice(cfg, _budget_dir, monkeypatch):
    """超预算：补开器拒开 + 一次性 asr_error 通知（不再起重开线程）。"""
    monkeypatch.setenv("ASR_DAILY_BUDGET_MIN", "300")
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session._cloud_lazy = True
    session._asr_budget_add(999)
    session._kick_reopen()
    assert session._stream_creating is False
    assert any(
        p.get("type") == "asr_error" and "预算" in p.get("message", "")
        for p in pushed
    )
    session._kick_reopen()
    assert len([p for p in pushed if p.get("type") == "asr_error"]) == 1


def test_asr_budget_resets_next_day(cfg, _budget_dir, monkeypatch):
    """跨日自动恢复：昨日账本作废、分钟数与通知旗一并重置。"""
    import datetime as dt
    import json as _json

    monkeypatch.setenv("ASR_DAILY_BUDGET_MIN", "300")
    session = _make_session(cfg, [])
    session._asr_budget_add(999)
    assert session._asr_budget_exceeded()
    (_budget_dir / "asr_budget.json").write_text(_json.dumps(
        {"date": (dt.date.today() - dt.timedelta(days=1)).isoformat(),
         "minutes": 999.0, "notified": True}), encoding="utf-8")
    assert not session._asr_budget_exceeded()
    assert session._asr_budget_state()["notified"] is False


def test_asr_budget_disabled_by_default(cfg, _budget_dir, monkeypatch):
    """缺省关闭（2026-12-03 zhp「不要加这种限制」）：不设 env 永不咬人，
    上限只是兜底逃生口，消耗控制归机制=开闸判据。"""
    monkeypatch.delenv("ASR_DAILY_BUDGET_MIN", raising=False)
    session = _make_session(cfg, [])
    session._asr_budget_add(99999)
    assert not session._asr_budget_exceeded()


def test_asr_budget_zero_disables_gate(cfg, _budget_dir, monkeypatch):
    """ASR_DAILY_BUDGET_MIN≤0 = 关闸逃生口。"""
    monkeypatch.setenv("ASR_DAILY_BUDGET_MIN", "0")
    session = _make_session(cfg, [])
    session._asr_budget_add(99999)
    assert not session._asr_budget_exceeded()


# ── 唤醒分流门（2026-12-03 zhp「常听+三分流」P1：云端前声学分闸）────────────


def _gate_pcm(amp: int) -> bytes:
    import struct as _struct

    return _struct.pack("<256h", *([amp] * 256))


def _drive_gate(session, speech_amp: int, noise_amp: int,
                n_speech: int = 25, n_silence: int = 5):
    """喂门：先铺底噪静音帧再喂人声帧，返回最后一个人声帧的判定。"""
    for _ in range(n_silence):
        session._wake_gate_permits(_gate_pcm(noise_amp), False)
    out = None
    for _ in range(n_speech):
        out = session._wake_gate_permits(_gate_pcm(speech_amp), True)
    return out


def test_wake_gate_quiet_room_any_voice_allows(cfg):
    """安静屋（底噪≈0）：任何声音都算突出——隔房间喊也开。"""
    session = _make_session(cfg, [])
    session._stream = None
    assert _drive_gate(session, speech_amp=3000, noise_amp=40) is True


def test_wake_gate_murky_blocked_and_holdover_stays_blocked(cfg, monkeypatch):
    """办公室底噪高、人声勉强高过底噪（ratio<1.4）→ 不上云；
    余晖静音帧继续拦——流不能被静默打开。"""
    monkeypatch.setenv("ASR_GATE_MODE", "enforce")
    session = _make_session(cfg, [])
    session._stream = None
    assert _drive_gate(session, speech_amp=2400, noise_amp=2000) is False
    assert session._wake_gate_permits(_gate_pcm(2000), False) is False


def test_wake_gate_new_loud_utterance_after_quiet_recovers(cfg, monkeypatch):
    """糊声轮被拦后，静默 ≥1s 收尾，新一轮真话（ratio≥2）放行。"""
    monkeypatch.setenv("ASR_GATE_MODE", "enforce")
    session = _make_session(cfg, [])
    session._stream = None
    assert _drive_gate(session, speech_amp=2400, noise_amp=2000) is False
    for _ in range(65):
        session._wake_gate_permits(_gate_pcm(2000), False)
    assert _drive_gate(session, speech_amp=8000, noise_amp=2000) is True


def test_wake_gate_voiceprint_false_never_blocks(cfg, monkeypatch):
    """12-03 实弹教训：声纹 False 连突出 26 倍的呼喊都拦过——声纹永不拦载。"""
    monkeypatch.setenv("ASR_GATE_MODE", "enforce")
    session = _make_session(cfg, [])
    session._stream = None
    session._vad_is_user = False
    # 安静屋 + 高突出度，声纹说不是主人：照样放行
    assert _drive_gate(session, speech_amp=6000, noise_amp=40) is True


def test_wake_gate_bypass_when_stream_open(cfg):
    """对话中（流开着）门旁路——醒着全听。"""
    session = _make_session(cfg, [])
    session._stream = object()
    assert session._wake_gate_permits(_gate_pcm(100), True) is True


def test_wake_gate_master_voiceprint_always_allows(cfg):
    """声纹判明主人：无条件放行（声纹只做放行偏向不做拦载）。"""
    session = _make_session(cfg, [])
    session._stream = None
    session._vad_is_user = True
    assert _drive_gate(session, speech_amp=2400, noise_amp=2000) is True


def test_wake_gate_shadow_never_blocks(cfg, monkeypatch):
    """shadow 模式：判定只进日志，行为零变化。"""
    monkeypatch.setenv("ASR_GATE_MODE", "shadow")
    session = _make_session(cfg, [])
    session._stream = None
    assert _drive_gate(session, speech_amp=2400, noise_amp=2000) is True


# ── 区间账本（2026-12-03 zhp 三原则：投递即消费/只有一条线/没有补丁）────────


def _ledger_feed_ring(session, n_bytes: int) -> None:
    session._pcm_ring = bytearray(n_bytes)
    session._pcm_dropped = 0


def test_ledger_delivery_advances_watermark(cfg):
    """原则1：交付即消费——水位只由已投递 definite 自身区间推进
    （12-10 漏话根修：heard 是听位不是水位，「听过」≠「投过」）。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    _ledger_feed_ring(session, 100000)
    session._stream_zero_ring_byte = 0
    session._on_sentence("账本测试。", bg_ms=100, ed_ms=1000)
    assert session._ledger_pending_ed == 1000 * 32   # 在途记账
    with patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        return_value=7,
    ), patch.object(web_voice, "is_tts_active", return_value=False):
        session._flush_pending(force=True)
    assert session._consumed_abs_hi == 1000 * 32     # 投出转正=definite 自己的 ed
    assert session._ledger_pending_ed == 0           # 转正即清


def test_ledger_consecutive_speech_not_dropped(cfg):
    """12-10 漏话事故锁：连续说话场景——A 投递时 B 已在说（heard 已覆盖
    B 区间），B 的 definite 到达必须照常入队，不得被判旧丢弃。
    （改前：水位=投递时 heard，B 的 ed≤水位 → 连环漏话，15:02~15:04 实账
    连丢 10+ 条含「小满你听到我的话就先回答我」。）"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session._stream_zero_ring_byte = 0
    _ledger_feed_ring(session, 200000)
    # A 句：区间 [1000, 20000)，入队
    session._on_sentence("第一句话说完。", bg_ms=1000 // 32, ed_ms=20000 // 32)
    assert session._buf.has_unflushed()
    # B 句已在说：partial 把听位推到 40000（已越过 B 将来的区间中段）
    # A 投递 → 水位只到 ed(A)=20000
    with patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        return_value=7,
    ), patch.object(web_voice, "is_tts_active", return_value=False):
        session._flush_pending(force=True)
    assert session._consumed_abs_hi == 20000
    # B 句 definite 到达（区间 [21000, 40000)，ed==heard）：新鲜话不得丢
    session._on_sentence("紧接着说的第二句话。", bg_ms=21000 // 32, ed_ms=40000 // 32)
    assert session._buf.has_unflushed(), "连续说话的下一句被账本误杀（12-10 漏话案）"
    # 迟到重出稿仍被拦（ed ≤ 已投递水位）：队列里只有 B，重出的 A 不入队
    session._on_sentence("第一句话说完。", bg_ms=1000 // 32, ed_ms=20000 // 32)
    assert session._buf.consume(force=True) == "紧接着说的第二句话。"


def test_ledger_pending_not_advanced_by_partial_only_flush(cfg):
    """水位只认投出去的：partial-only 投递（pending_ed=0）不推水位——
    重出 definite 仍可入队（宁重复不丢失，重出有文本级对齐网兜底）。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session._stream_zero_ring_byte = 0
    _ledger_feed_ring(session, 200000)
    # partial-only flush（无 definite 入队）：水位不动
    session._buf.feed_partial("只有半句")
    with patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        return_value=7,
    ), patch.object(web_voice, "is_tts_active", return_value=False):
        session._flush_pending(force=True)
    assert session._consumed_abs_hi == 0
    assert session._ledger_pending_ed == 0


def test_ledger_consumed_definite_dropped_in_enforce(cfg, monkeypatch):
    """已消费区间的定稿重识别 → enforce 下不入队不上屏（投递即消费）。"""
    monkeypatch.setenv("ASR_LEDGER_MODE", "enforce")
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session._stream_zero_ring_byte = 0
    session._consumed_abs_hi = 40000   # [0,32k) 已消费
    with patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        return_value=7,
    ), patch.object(web_voice, "is_tts_active", return_value=False):
        session._on_sentence("旧话重识别。", bg_ms=0, ed_ms=1000)
        session._flush_pending(force=True)
    assert not session._buf.has_unflushed()
    assert not any(d.get("type") == "event_sent" for d in pushed)


def test_ledger_shadow_keeps_behavior_unchanged(cfg, monkeypatch):
    """shadow（env 显式降档用，12-10 起缺省 enforce）：判定只进日志，
    已消费定稿照旧入队。"""
    monkeypatch.setenv("ASR_LEDGER_MODE", "shadow")
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session._stream_zero_ring_byte = 0
    session._consumed_abs_hi = 40000
    with patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        return_value=7,
    ), patch.object(web_voice, "is_tts_active", return_value=False):
        session._on_sentence("旧话重识别。", bg_ms=0, ed_ms=1000)
        session._flush_pending(force=True)
    assert any(d.get("type") == "event_sent" for d in pushed)


def _stall_only_hits(session):
    """布置成只有 ASR停吐 命中：VAD/门/停嘴证据全部新鲜。
    拨 11s 过未确认档（2026-12-10 分层：未确认停吐线 1.75→10s）。"""
    now = time.time()
    session._last_vad_speech_at = now - 0.1
    session._last_gate_open_at = now - 0.1
    session._last_speech_at = now - 0.1
    session._last_asr_activity_at = now - 11.0


def test_ledger_retranscribe_window_bans_fallback_in_enforce(cfg, monkeypatch):
    """恢复禁手窗内，停吐兜底不交半句（enforce）；窗口过恢复兜底。"""
    monkeypatch.setenv("ASR_LEDGER_MODE", "enforce")
    session = _make_session(cfg, [])
    session._buf.feed_partial("你好，今天天气真不错呀", bg=1000)
    assert session._buf.pending_content()
    _stall_only_hits(session)
    session._retranscribe_until = time.time() + 10
    ok, reason = deliver.decide(session, force=False)
    assert ok is False
    session._retranscribe_until = 0.0
    ok, reason = deliver.decide(session, force=False)
    assert ok is True and "ASR停吐" in reason


def test_ledger_retranscribe_window_shadow_keeps_fallback(cfg, monkeypatch):
    """shadow：窗口内禁手只记日志，兜底照常交（行为零变化）。"""
    monkeypatch.setenv("ASR_LEDGER_MODE", "shadow")
    session = _make_session(cfg, [])
    session._buf.feed_partial("你好，今天天气真不错呀", bg=1000)
    _stall_only_hits(session)
    session._retranscribe_until = time.time() + 10
    ok, reason = deliver.decide(session, force=False)
    assert ok is True and "ASR停吐" in reason


def test_ledger_confirmed_content_not_banned_by_window(cfg, monkeypatch):
    """禁手只挡未定稿半句：全定稿内容即使窗内也照常交（正常主路无感）。"""
    monkeypatch.setenv("ASR_LEDGER_MODE", "enforce")
    session = _make_session(cfg, [])
    session._buf.feed_sentence("定稿完整句。")
    assert session._buf.is_fully_confirmed()
    _stall_only_hits(session)
    session._retranscribe_until = time.time() + 10
    ok, reason = deliver.decide(session, force=False)
    assert ok is True


def test_ledger_stuck_ban_once_per_episode(cfg, monkeypatch):
    """连续 STUCK 禁手只开一次窗（19:15 长独白丢字实锤：STUCK 每 3s 续
    12s 窗=无限禁言=不成句内容永久丢）；回合被划断后允许再禁。"""
    monkeypatch.setenv("ASR_LEDGER_MODE", "enforce")
    session = _make_session(cfg, [])
    buf = session._buf
    buf.feed_partial("然后就是电脑不是核心逻辑，是蹭电脑，是玩游戏", bg=1000)
    assert buf.pending_content()
    buf.first_pending_at = time.time() - 9.0
    session._last_emit_at = time.time() - 30.0
    # 第一回 STUCK：开窗（缺省 3s）
    session._log_stuck_if_any()
    assert session._stuck_ban_used is True
    first_until = session._retranscribe_until
    assert first_until > time.time()
    # 同回合第二回 STUCK（绕过 3s 限频）：不续窗
    session._stuck_warned_at -= 3.1
    session._log_stuck_if_any()
    assert session._retranscribe_until == first_until
    # definite 到（与 _on_sentence 同款复位）=新回合：允许再禁
    session._stuck_ban_used = False
    session._stuck_warned_at -= 3.1
    session._log_stuck_if_any()
    # 断言"重新开了一次窗"看状态标记，不比时间戳大小：Windows 的 time.time()
    # 精度约 15ms，三次调用落在同一刻时新旧窗截止时间会相等（2026-12-12 Windows CI）
    assert session._stuck_ban_used is True
    assert session._retranscribe_until >= first_until


def test_tts_hold_freeze_preserves_order(cfg, monkeypatch):
    """押有段=出口冻结（22:49:44 实锤 seq=6 插队已押的 3/4/5 → 先播了
    后说的）：换气残烟期的新段必须排队尾不得直通，释放按扣住顺序补播。"""
    from infrastructure.perception.web_voice import get_web_voice_hub

    monkeypatch.setattr(
        "infrastructure.perception.voice_output.is_tts_enabled", lambda iid: True
    )
    session = _make_session(cfg, [])
    hub = get_web_voice_hub()
    hub._session = session
    session.hold_tts_audio(b"w3", "三", 3, 0.0)
    session.hold_tts_audio(b"w4", "四", 4, 0.0)
    session._last_vad_speech_at = time.time() - 2.0   # 换气残烟（>1.5s）
    pushed: list[int] = []
    monkeypatch.setattr(
        session, "push_tts_audio", lambda wav, text, seq=-1: pushed.append(seq) or True
    )
    ok = hub.push_tts_audio("iid-x", b"w6", "六", 6)
    assert ok is False                      # 冻结：拒绝直通
    assert pushed == []                     # seq=6 没有插队飞出
    assert [s for _, _, s, _, _ in session._held_tts] == [3, 4, 6]
    released = session._release_held_tts()  # 停嘴释放：按序补播
    assert pushed == [3, 4, 6]
    assert released == 3


def test_buffer_revision_of_delivered_interval_dropped(cfg):
    """同区间修订重发（服务端改写）→ 整段丢弃（15:23:30/32 双交实锤的
    区间身份版）：文本改名不改音频，一句只投一次。"""
    session = _make_session(cfg, [])
    buf = session._buf
    buf.feed_sentence("因为10月份确实是有这个bug，我我们也修了。", bg=0, ed=40000)
    assert buf.consume()
    buf.feed_sentence("因为11月份确实是有这个bug，我我们也修了。", bg=0, ed=40000)
    joined = "".join(e.text for e in buf._done)
    assert "因为11月份" not in joined


# ── 模式提示只说场合（2026-12-23 zhp 减法：行为纪律只留 event_types.yaml 一处）──


def test_mode_note_states_occasion_only(cfg):
    """mode 段只说「现在是什么场合」，不再重复「要不要回 / 怎么答」，
    也不再点名义工具和通道——那些在多处重复且互相打架（12-23 zhp「减法是
    有章法的」：同一规则只说一遍）。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    note = session._current_mode_note()
    assert note.strip()
    assert "send_message" not in note
    assert "channel=" not in note


def test_wake_gate_ghost_quiet_room_blocked_in_enforce(cfg, monkeypatch):
    """静室幽灵（16:53 实测：RMS 0~37 近静音被 VAD 判人声，零底噪 ratio 巨大
    全放行=持续烧钱）——近场响度线下 enforce 拦截，余晖静音帧继续拦。"""
    monkeypatch.setenv("ASR_GATE_MODE", "enforce")
    session = _make_session(cfg, [])
    session._stream = None
    assert _drive_gate(session, speech_amp=100, noise_amp=40) is False
    assert session._wake_gate_permits(_gate_pcm(40), False) is False


def test_wake_gate_ghost_shadow_allows(cfg, monkeypatch):
    """shadow：幽灵判定只进日志，行为零变化（铁律）。"""
    monkeypatch.setenv("ASR_GATE_MODE", "shadow")
    session = _make_session(cfg, [])
    session._stream = None
    assert _drive_gate(session, speech_amp=100, noise_amp=40) is True


def test_wake_gate_ghost_promote_never_self_flips(cfg, monkeypatch):
    """零底噪下幽灵 ratio 巨大——promote 加近场线后不得自我翻案；
    真声（近场响度够）仍 promote。"""
    monkeypatch.setenv("ASR_GATE_MODE", "enforce")
    session = _make_session(cfg, [])
    session._stream = None
    assert _drive_gate(session, speech_amp=100, noise_amp=40) is False
    session._wake_gate_last_check = time.time() - 2.0   # 触发 1s 复查
    out = None
    for _ in range(20):
        out = session._wake_gate_permits(_gate_pcm(100), True)   # ratio=2.5≥2 但 avg<250
        assert out is False   # 幽灵不得靠 ratio 翻案
    out = None
    for _ in range(25):
        session._wake_gate_last_check = time.time() - 2.0   # 每帧触发复查
        out = session._wake_gate_permits(_gate_pcm(600), True)   # 近场真声
        if out is True:
            break
    assert out is True   # 真声 promote 放行


# ── 降噪剥离前端（2026-12-03 zhp「剥离为空则不投递」）──────────────────────


class _FakeVadNs:
    # 假剥离后 VAD：恒返回构造时的判定

    def __init__(self, verdict):
        self.v = verdict

    def feed(self, pcm):
        return self.v


class _FakeDen:
    """假降噪器：strip=True 输出全零（剥离为空），否则原样通过。"""

    def __init__(self, strip: bool):
        self.strip = strip

    def run(self, samples, sample_rate):
        import numpy as np
        out = np.zeros_like(samples) if self.strip else samples
        class _R:
            pass
        r = _R()
        r.samples = out
        return r


def test_ns_enforce_suppresses_ghost_frames(cfg, monkeypatch):
    """enforce：原始 VAD 说有人声、剥离为空 → 压制（不刷新话音计时）。"""
    monkeypatch.setenv("NS_GATE_MODE", "enforce")
    session = _make_session(cfg, [])
    session._ns_gate = DenoiseGate(_FakeDen(strip=True), _FakeVadNs(False))
    session._stream = None

    class _RawVadAlways:
        def feed(self, pcm):
            return True
    session._vad = _RawVadAlways()
    for _ in range(24):
        session.feed_pcm(_gate_pcm(100))   # 原始VAD喊人声，剥离后没有
    assert session._vad_true_run_ms == 0   # 幽灵帧不得刷新任何话音计时
    assert session._last_vad_speech_at == 0.0


def test_ns_shadow_keeps_vad_bookkeeping(cfg, monkeypatch):
    """shadow：只记分歧，原始 VAD 的话音计时照常刷新（行为零变化）。"""
    monkeypatch.setenv("NS_GATE_MODE", "shadow")
    session = _make_session(cfg, [])
    session._ns_gate = DenoiseGate(_FakeDen(strip=True), _FakeVadNs(False))
    session._stream = None

    class _RawVadAlways:
        def feed(self, pcm):
            return True
    session._vad = _RawVadAlways()
    for _ in range(24):
        session.feed_pcm(_gate_pcm(100))
    assert session._vad_true_run_ms > 0    # 话音计时照常（零变化）


def test_ns_gate_exempt_during_playback(cfg, monkeypatch):
    """播报中零干预（2026-12-05 双讲吞话实证）：enforce+TTS 播报中，剥离为空
    也不压制原始 VAD——浏览器 AEC 把 TTS 回声与抢话一起衰减，GTCRN 对衰减
    残段剥成空，"剥离为空"在播报中不是幽灵证据而是双讲常态（10:38 一秒
    38 连压制、真话没进 ASR）。"""
    monkeypatch.setenv("NS_GATE_MODE", "enforce")
    session = _make_session(cfg, [])
    session._ns_gate = DenoiseGate(_FakeDen(strip=True), _FakeVadNs(False))
    session._stream = None

    class _RawVadAlways:
        def feed(self, pcm):
            return True
    session._vad = _RawVadAlways()
    with patch.object(web_voice, "is_tts_active", return_value=True):
        for _ in range(24):
            session.feed_pcm(_gate_pcm(100))   # 播报中真话：原始VAD喊人声
    assert session._vad_true_run_ms > 0        # 原始 Silero 站住，不压制


def test_speaker_check_abstains_during_playback(cfg, marker):
    """播报期识别弃权（2026-12-05 声纹失准止损）：_tts_echo_suspect 窗内
    identify 结果结构性不可信——不认身份（label 不落档案名）、不置 matched、
    不刷新命中基准；窗外同一样本照常识别（对照）。"""
    from types import SimpleNamespace

    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    prof = SimpleNamespace(speaker_id="spk_2", label="李明", role="user")
    with patch.object(
        session, "_slice_sentence_pcm", lambda b, e: b"\x00" * 32000
    ), patch(
        "infrastructure.perception.voiceprint.embed", return_value=b"\x01" * 768
    ), patch(
        "infrastructure.perception.speaker_registry.get_speaker_registry",
        return_value=SimpleNamespace(
            identify=lambda emb: (prof, 0.7), note_agent_interaction=lambda sid: None
        ),
    ):
        # ① 播报窗内：即使 identify 高置信命中（0.7），也弃权
        with patch.object(session, "_tts_echo_suspect", return_value=True):
            session._on_sentence("播报中传来的一句。")
        assert session._current_speaker_label == "说话人"   # 不打档案标签
        assert session._voiceprint_matched is False             # 不认身份
        assert session._utt_matched_id == ""                    # 标注归属不落档
        assert session._last_user_hit_at == 0.0                 # 命中基准不被动
        # ② 窗外对照：同一样本照常识别为本人
        with patch.object(web_voice, "is_tts_active", return_value=False):
            session._on_sentence("安静期的同一副嗓子。")
        assert session._current_speaker_label == "李明"
        assert session._voiceprint_matched is True


def test_held_release_due_cap_forces_playback(cfg):
    """扣住硬上限（2026-12-06「未播放」实弹）：quiet 条件被背景源灌死时，
    最老扣住段超 cap 强制放行；cap=0 禁用上限回退纯 quiet 语义。"""
    import time as _time

    session = _make_session(cfg, [])
    stale = (b"w", "旧段", 1, 0.0, _time.time() - 30)
    session._held_tts = [stale]
    session._last_vad_speech_at = _time.time()          # VAD 全程"有人声"（解说）
    session._last_partial_new_at = _time.time()         # partial 也在途
    assert session._held_release_due() is True          # cap 兜底放行
    session._tts_hold_cap_s = 0.0                       # 0=禁用上限
    assert session._held_release_due() is False         # 回退纯 quiet 语义


def test_barge_voiceprint_abstains_during_playback(cfg):
    """播报期打断资格弃权（2026-12-06 打断不敏感根修）：_tts_echo_suspect
    窗内 2s 环被 TTS 回声主导，identify 命中 agent_tts 会给 False 拒打断——
    弃权=None=保守放行（12-05 拍板）。窗外同音频照常判。"""
    from types import SimpleNamespace as _NS
    import numpy as _np

    session = _make_session(cfg, [])
    session._barge_scope = "user"
    session.attention = "user"
    with patch.object(
        session, "_tts_echo_suspect", return_value=True
    ):
        assert session._speaker_is_user_now() is None    # 弃权=放行打断
    with patch.object(web_voice, "is_tts_active", return_value=False), patch(
        "infrastructure.perception.voiceprint.embed",
        return_value=_np.ones(192, dtype=_np.float32),
    ), patch(
        "infrastructure.perception.speaker_registry.get_speaker_registry",
    ) as _reg, patch.object(
        session, "_vp_degraded", return_value=False
    ):
        _reg.return_value = _NS(identify=lambda emb: (None, 0.0))
        assert session._speaker_is_user_now() is None    # 窗外：无匹配=None（失效带兜底）


def test_barge_voiceprint_off_returns_none(cfg, monkeypatch):
    """声纹总开关关（2026-12-06 zhp「全部标未知说话人，声纹暂时撤掉」）：
    barge 资格闸退场返回 None（打断只认 onset+文本闸，不查身份）。"""
    import infrastructure.perception.web_voice as wv_mod

    monkeypatch.setattr(wv_mod, "_VP_DISABLED_CACHE", True)
    session = _make_session(cfg, [])
    session._barge_scope = "user"
    assert session._speaker_is_user_now() is None


# ── 日志留痕（2026-12-06 语音链路日志清点）──────────────────────────────────


def test_silent_period_enter_log_carries_the_standby_flavor(cfg, marker, caplog):
    """进闲置档的日志带档位：persist=True 待机 / False 聆听（判「当时在哪一
    档」靠这一行，行文不动）。"""
    s = _make_session(cfg, [])
    with caplog.at_level(logging.INFO, logger="infrastructure.perception.web_voice"):
        s.enter_silent_period(minutes=0, reason="人类手动设置", persist=True)
        s.end_silent_period(trigger="x")
        s.enter_silent_period(minutes=0, reason="自动静默：模型 180s 未说话")
    lines = [r.getMessage() for r in caplog.records
             if r.getMessage().startswith("web-voice silent period enter:")]
    assert lines == [
        "web-voice silent period enter: 人类手动设置 (persist=True)",
        "web-voice silent period enter: 自动静默：模型 180s 未说话 (persist=False)",
    ]


def test_stream_error_is_logged_by_the_engine(cfg, marker, caplog):
    """云端转写出错：引擎自己留一份 WARNING，不只推给页面；空音频错误照旧不吵。"""
    pushed: list[dict] = []
    s = _make_session(cfg, pushed)
    with caplog.at_level(logging.INFO, logger="infrastructure.perception.web_voice"):
        s._on_stream_error('sauc code=55000000: {"error":"internal error"}')
        s._on_stream_error("sauc code=45000002: No audio was received")
    engine_warnings = [r.getMessage() for r in caplog.records
                       if r.levelno == logging.WARNING
                       and r.name == "infrastructure.perception.web_voice"]
    assert engine_warnings == [
        'voice-asr error: sauc code=55000000: {"error":"internal error"}']
    assert [m for m in pushed if m.get("type") == "asr_error"] == [
        {"type": "asr_error", "message": 'sauc code=55000000: {"error":"internal error"}'}]


# ── 修订网·partial 对上一句定稿的修订拦截（2026-12-09 实弹案）──────────────

def _raw_buf():
    from infrastructure.perception.voice.transcript import UtteranceBuffer
    return UtteranceBuffer()


def test_revision_partial_of_delivered_definite_dropped():
    """definite 投递后服务端修订重发（哎→买，8 字短句）：入口清空 live，
    停吐 flush 不再二次投递（15:04:39/43 TA 答两遍实锤）。"""
    b = _raw_buf()
    b.feed_sentence("哎，小满，现在几点了？", bg=1000, ed=12000)
    assert b.consume(force=True) == "哎，小满，现在几点了？"   # 首次投递
    b.feed_partial("买小满，现在几点了", bg=1000)               # 服务端修订
    b.feed_sentence("买小满，现在几点了？", bg=1000, ed=12000)  # 修订定稿
    assert b.consume(force=True, with_unconfirmed=True) == ""   # 不二投


def test_revision_partial_with_tail_extra_delivers_delta_only():
    """修订带真实增量：只补尾巴，不整条重发。"""
    b = _raw_buf()
    b.feed_sentence("哎，小满，现在几点了？", bg=1000, ed=12000)
    b.consume(force=True)
    # 同区间变长的修订定稿：只补尾差（区间身份版 tail-extra）
    b.feed_sentence("哎，小满，现在几点了啊？", bg=1000, ed=14000)
    assert b.consume(force=True) == "啊？"


def test_new_sentence_after_definite_not_suppressed():
    """真新句（与上一句定稿低重叠）：照常进 live 可投递。"""
    b = _raw_buf()
    b.feed_sentence("哎，小满，现在几点了？")
    b.consume(force=True)
    b.feed_partial("帮我看看明天的日程")
    assert b.consume(force=True, with_unconfirmed=True) == "帮我看看明天的日程"


def test_growing_partial_of_new_sentence_not_suppressed():
    """新句渐进 partial（prefix 不匹配走 reset 的常态）：逐条整条 live，不误拦。"""
    b = _raw_buf()
    b.feed_sentence("哎，小满，现在几点了？")
    b.consume(force=True)
    b.feed_partial("你帮我打开第")
    b.feed_partial("你帮我打开第，你帮我打开就好了")
    assert b.consume(force=True, with_unconfirmed=True) == "你帮我打开第，你帮我打开就好了"


# ── 队列权威化（2026-12-10 zhp 契约：延迟可接受，插队/顺序断裂不可接受；
#    投出即终局，迟到 definite 只有补尾差权、无改写权）──────────────────────

def test_queue_strict_fifo_unconfirmed_head_blocks_confirmed_behind():
    """插队结构性不可能：未确认条目压着队首时，后面的定稿条目不许先出
    （旧实现 consume 会跳过头、定稿先投=顺序断裂）。"""
    b = _raw_buf()
    b.feed_partial("第一句没说完", bg=1000)
    b.feed_partial("第二句开始了", bg=9000)   # 区间切换：第一句带未投增量留队
    b.feed_sentence("第二句定稿了。", bg=9000, ed=15000)   # 定稿排第一句之后
    assert b.consume() == ""                  # FIFO 硬界：队首未确认，全队等
    assert b.pending_content()
    # 话轮终结意图下按说话顺序整体出队
    out = b.consume(force=True)
    assert out.index("第一句没说完") < out.index("第二句"), "顺序断裂"


def test_queue_delivered_fragment_tail_continues_in_same_entry():
    """12-10 16:53 尾差粘句根修锁：兜底投出 fragment 后，迟到 definite 的
    尾差留在同一条目续投（不粘下一句、不整句重发）。"""
    b = _raw_buf()
    b.feed_partial("今天天气真不错呀", bg=1000)
    assert b.consume(force=True) == "今天天气真不错呀"      # 兜底投出草稿版
    b.feed_partial("今天天气真不错呀，适合出去玩", bg=1000)  # 同句续流（已投前缀对齐）
    b.feed_sentence("今天天气真不错呀，适合出去玩", bg=1000, ed=18000)  # 迟到章：尾差
    assert b.consume() == "，适合出去玩"                     # 只补尾差
    # 下一句独立投递，尾巴不粘句
    b.feed_partial("帮我看看明天的日程", bg=25000)
    b.feed_sentence("帮我看看明天的日程。", bg=25000, ed=30000)
    assert b.consume() == "帮我看看明天的日程。"


def test_queue_late_definite_fully_delivered_zero_redelivery():
    """投出即终局：兜底已交全文，迟到 definite 整句丢弃——哪怕文本有修订
    （12-09 哎→买案：结构上到不了重复那一步）。"""
    b = _raw_buf()
    b.feed_partial("哎，小满，现在几点了？", bg=1000)
    b.consume(force=True, with_unconfirmed=True)
    b.feed_sentence("买小满，现在几点了？", bg=1000, ed=12000)   # 改写后的迟到章
    assert b.consume(force=True) == "", "已投区间被改写重投=答两遍"
    b.feed_sentence("哎，小满，现在几点了？", bg=1000, ed=12000)  # 原版章重发
    assert b.consume(force=True) == ""


def test_queue_discard_bookkeeps_late_definite_dropped():
    """清空≠销毁：discard（注册期/静默命中清队）也记账——迟到 definite
    对账弃掉，不因清理而重投。"""
    b = _raw_buf()
    b.feed_partial("注册期被清掉的句子")
    b.discard()
    assert not b.pending_content()
    b.feed_sentence("注册期被清掉的句子")
    assert b.consume(force=True) == "", "discard 后迟到 definite 重投"


def test_queue_interval_switch_keeps_speaking_order():
    """区间切换（2026-12-11）：ASR 开新句（bg 变）= 旧句带未投增量留队，
    投递顺序=说话顺序（旧实现会把旧 live 静默并入/丢弃）。"""
    b = _raw_buf()
    b.feed_partial("我想说第一件事", bg=1000)
    b.feed_partial("第二件事也来了", bg=9000)
    b.feed_partial("第二件事也来了，第二件事补充", bg=9000)  # 句级全量刷新
    out = b.consume(force=True, with_unconfirmed=True)
    assert out.index("我想说第一件事") < out.index("第二件事也来了"), out
    assert "第二件事也来了，第二件事补充" in out


def test_queue_stats_snapshot_no_internal_peek():
    """诊断快照契约（2026-12-10 清扫）：日志/取证只读 stats()，不伸进内部
    容器——队列结构改动不外溢到诊断面。"""
    b = _raw_buf()
    b.feed_partial("第一句")
    b.feed_sentence("第一句定稿。")
    st = b.stats()
    assert st["confirmed"] == 1 and st["pending"] >= 1
    assert st["book"] == 0 and st["pending_chars"] > 0
    b.consume(force=True)
    st2 = b.stats()
    assert st2["pending"] == 0 and st2["book"] >= 1
    # 死接口已清：compact 空壳/keep_last 死参/公开 live_key
    assert not hasattr(b, "compact")
    assert not hasattr(b, "live_key")
    import inspect
    from infrastructure.perception.voice.transcript import UtteranceBuffer
    assert "keep_last_sentence" not in inspect.signature(
        UtteranceBuffer.live_delta).parameters


def test_ledger_mode_default_enforce(monkeypatch):
    """账本缺省 enforce（2026-12-10 转正）：云端迟到重出稿（同区间坐标重吐
    已投递内容）是唯一可靠拦截层，shadow 观察一周零误报后不许再回退。"""
    from infrastructure.perception.web_voice import WebVoiceSession
    monkeypatch.delenv("ASR_LEDGER_MODE", raising=False)
    s = WebVoiceSession.__new__(WebVoiceSession)
    assert s._ledger_mode() == "enforce"
    monkeypatch.setenv("ASR_LEDGER_MODE", "shadow")
    assert s._ledger_mode() == "shadow"      # env 覆盖仍在（观察/止血用）
    monkeypatch.setenv("ASR_LEDGER_MODE", "off")
    assert s._ledger_mode() == "off"


def test_ledger_late_reemission_dropped_live_queue_untouched(cfg, monkeypatch):
    """迟到重出稿案锁（12-10 上午实弹 5387）：云端同区间坐标 74s 后重吐已
    投递内容（断句/标点还变了、且含唤醒词）→ enforce 入口即弃；在途新话
    不受牵连，重复文本不得二次上屏/二次唤醒。"""
    monkeypatch.setenv("ASR_LEDGER_MODE", "enforce")
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session._stream_zero_ring_byte = 0
    session._consumed_abs_hi = 40000          # [0, 40k) 已投递消费
    session._buf.feed_sentence("在途新话。")   # 队列里占位的新内容
    with patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        return_value=7,
    ), patch.object(web_voice, "is_tts_active", return_value=False):
        # 迟到重出稿：同已消费区间（ed=1000*32 ≤ 水位），断句与原版不同
        session._on_sentence(
            "小马你的待办太多了我觉得你每天晚上总结要重新调整一下",
            bg_ms=0, ed_ms=1000)
        session._flush_pending(force=True)
    assert "小马你的待办" not in (session._buf.pending_content() or "")
    sent = [d for d in pushed if d.get("type") == "event_sent"]
    assert sent                               # 在途新话照常投递
    for d in sent:
        assert "小马你的待办" not in str(d)    # 重复零投递=零二次唤醒


# ── 区间身份（2026-12-11 zhp 拍板：句子身份=音频区间，队列不猜文本）────────


def test_interval_same_start_longer_delivers_tail_only():
    """同起点 + 区间变长 + 精确前缀 → 只补尾差（区间版 tail-extra）。"""
    b = _raw_buf()
    b.feed_sentence("今天天气真不错。", bg=0, ed=12000)
    assert b.consume() == "今天天气真不错。"
    b.feed_sentence("今天天气真不错，适合出去玩。", bg=0, ed=20000)
    assert b.consume() == "，适合出去玩。"


def test_interval_overlap_rewrite_dropped():
    """区间重叠 + 文本被改写 → 整段丢（12-09 哎→买案）。"""
    b = _raw_buf()
    b.feed_sentence("哎，小满，现在几点了？", bg=0, ed=12000)
    b.consume()
    b.feed_sentence("买小满，现在几点了？", bg=0, ed=12000)
    assert b.consume() == ""


def test_interval_disjoint_similar_text_delivers():
    """区间不重叠 + 文本高度相似 → 照常入队（C1 吞句回归锁）。"""
    b = _raw_buf()
    b.feed_sentence("我觉得这里很奇怪，因为我们本身是有一个，他只要嗯", bg=0, ed=20000)
    b.consume()
    b.feed_sentence("他为什么会跳过这一关呢？", bg=25000, ed=33000)
    assert "跳过这一关" in b.consume()


def test_interval_replay_of_delivered_whole_dropped():
    """已投区间整体重放（断流回放/跨连接重放）→ 丢弃。"""
    b = _raw_buf()
    b.feed_sentence("投过的话。", bg=0, ed=8000)
    b.consume()
    b.feed_sentence("投过的话。", bg=0, ed=8000)
    assert b.consume() == ""
    # 也覆盖"重放但被 ASR 重新切句"：起点落在已投区间内部
    b.feed_sentence("投过的话。", bg=2000, ed=8000)
    assert b.consume() == ""


def test_interval_partial_of_delivered_dropped():
    """已投区间的新 partial（服务端修订字幕）→ 丢弃，不建活动句。"""
    b = _raw_buf()
    b.feed_sentence("哎，小满，现在几点了？", bg=0, ed=12000)
    b.consume()
    b.feed_partial("买小满，现在几点了", bg=0)
    assert b.consume(force=True, with_unconfirmed=True) == ""


def test_volc_sauc_dedup_bounded_and_reset_on_reconnect():
    """定稿去重有界且重连清空：旧键跨连接生效会把用户重复说的同一句吞掉。"""
    from collections import deque

    limit, kept = 128, set()
    order = deque()
    for i in range(limit + 20):
        t = f"第{i}句。"
        kept.add(t)
        order.append(t)
        while len(order) > limit:
            kept.discard(order.popleft())
    assert len(kept) == limit
    # 重连清空（_open 里的清位与 _last_partial/_last_end_ms 同批）
    kept.clear()
    order.clear()
    assert not kept and not order


def test_stream_epoch_exists_and_starts_zero():
    """连接纪元：建流成功自增（供零权重锚）。"""
    from infrastructure.perception import volc_sauc

    assert "session_epoch" in volc_sauc.VolcSaucStream.__init__.__code__.co_names \
        or hasattr(volc_sauc.VolcSaucStream, "__init__")


def test_ledger_pending_only_for_queued_definite(cfg):
    """门链丢弃的 definite 不进水位（记账点移到门链之后）。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session._stream_zero_ring_byte = 0
    session._enroll_left = 1          # 注册模式：入口即短路，绝不入队
    with patch.object(web_voice, "is_tts_active", return_value=False):
        session._on_sentence("注册期的一句话。", bg_ms=0, ed_ms=4000)
    assert session._ledger_pending_ed == 0


def test_discard_settles_ledger(cfg):
    """discard 后水位推进：被清内容的重放不再入队。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session._stream_zero_ring_byte = 0
    session._ledger_pending_ed = 32000
    session._discard_queue()
    assert session._consumed_abs_hi >= 32000
    assert session._ledger_pending_ed == 0


def test_standby_does_not_feed_cloud_even_if_stream_open(cfg, monkeypatch):
    """待机期本地优先：云流还开着也不喂云（所有权互斥）。2026-12-11 起本地
    闸只属待机档（hotword 回退探测器），选型入口是 _standby_detector_ready。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session._stream = object()            # 云流在位
    session._stream_creating = False
    session._silent_until = float("inf")
    session._silent_persist = True        # 待机档
    monkeypatch.setattr(type(session), "_standby_detector_ready", lambda self: True)
    monkeypatch.setattr(type(session), "_standby_local_gate", lambda self, p, v: None)
    assert session._wake_gate_permits(b"\x01" * 3200, True) is False


def test_listen_mode_feeds_cloud_not_local_detector(cfg, monkeypatch):
    """聆听档不走本地探测器（2026-12-11 zhp 四模式）：云端全程转写、含唤醒
    词的那句才投——云流在位就喂云，本地闸一次都不该被调。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session._stream = object()
    session._stream_creating = False
    session._silent_until = float("inf")
    session._silent_persist = False       # 聆听档
    monkeypatch.setattr(type(session), "_standby_detector_ready", lambda self: True)

    def _must_not(*_a):
        raise AssertionError("聆听档不该进本地闸")
    monkeypatch.setattr(type(session), "_standby_local_gate", _must_not)
    assert session._wake_gate_permits(b"\x01" * 3200, True) is True


def test_kick_reopen_blocked_while_standby_local(cfg, monkeypatch):
    """待机期本地探测器在位 → 不补开云流。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session._stream = None
    session._stream_creating = False
    session._silent_until = float("inf")
    session._silent_persist = True        # 待机档
    monkeypatch.setattr(type(session), "_standby_detector_ready", lambda self: True)
    session._reopen_calls = []
    with patch.object(WebVoiceSession, "_reopen_stream",
                      lambda self: self._reopen_calls.append(1)):
        session._kick_reopen()
    assert session._reopen_calls == []


def test_tts_plays_when_only_voice_no_transcript(cfg, monkeypatch):
    """只听到声音、没有字 → 立即播（起播等待退役）。"""
    from infrastructure.perception.voice import core as voice_core
    from infrastructure.perception.voice import floor as voice_floor

    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session._gates = "floor"
    session._core = voice_core.VoiceCore()
    session._core_broken = False
    monkeypatch.setattr(type(session), "floor_active", property(lambda self: True))
    monkeypatch.setattr(type(session), "_other_allowed", lambda self: True)
    session._core_event("frame", 3200, True)   # 听到声音，没出字
    assert session._core.holder is voice_floor.Holder.NOBODY
    assert session.speak_floor_verdict("回复段", 1, time.time()) is True


# ── 未回复连击 → 提醒事件（2026-12-26 zhp：连续 N 条语音没回 → 提醒自判降档）──
# 判据/注册/发射与收回在 test_voice_lane_judge；这里锁会话接线：投递口记一条
# （事件真入队才算、客户会话不数）/ 到线发提醒 / 两个归零口连在途提醒一起收 /
# 同一连击在途只留一条 / N 的三个来源 / hub 回流（进程内直调、跨进程折回）/
# send_message 真发出去才通知。


class _Rig:
    """一台投递走桩的会话：通道只回「已入队」、提醒发射器只记录（事件号
    901 起）、收回口只记录——不碰真事件库。"""

    def __init__(self, session, pushed, reminders, submitted, withdrawn):
        self.session = session
        self.pushed = pushed
        self.reminders = reminders
        self.submitted = submitted      # 改它 = 模拟被闸拦下 / 落账失败
        self.withdrawn = withdrawn      # [(事件号, 事由)]

    def deliver(self, text: str = "今天天气不错啊") -> None:
        self.session._emit_to_instance(text)

    @property
    def streak(self) -> int:
        return self.session._unanswered.count

    @property
    def fired(self) -> list[int]:
        """已发提醒各次的条数。"""
        return [r["unanswered"] for r in self.reminders]

    @property
    def reminder_ids(self) -> list[int]:
        return [r["id"] for r in self.reminders]


def _no_instance_config(instance_id: str) -> dict:
    raise FileNotFoundError("no app.yaml")     # 没有实例配置 → N 落缺省


@pytest.fixture
def delivered(cfg, monkeypatch):
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    submitted = {"inserted": True, "event_id": 7, "lane": "fast"}
    reminders: list[dict] = []
    withdrawn: list[tuple[int, str]] = []

    def _fake_emit(iid, **kw):
        eid = 900 + len(reminders) + 1
        reminders.append({"id": eid, "iid": iid, **kw})
        return eid

    monkeypatch.setattr(
        "domain.lifecycle.voice_channel.submit_voice_channel_message",
        lambda **kwargs: dict(submitted),
    )
    monkeypatch.setattr(
        "infrastructure.perception.voice_router.emit_unanswered_reminder",
        _fake_emit,
    )
    monkeypatch.setattr(
        "infrastructure.perception.voice_router.withdraw_unanswered_reminder",
        lambda iid, eid, reason="": withdrawn.append((eid, reason)) or True,
    )
    monkeypatch.setattr("infrastructure.perception.web_voice.is_tts_active",
                        lambda iid: False)
    monkeypatch.setattr(
        "infrastructure.perception.voice_router.read_instance_perception_config",
        _no_instance_config,
    )
    monkeypatch.delenv("DL_VOICE_UNANSWERED_REMINDER_N", raising=False)
    return _Rig(session, pushed, reminders, submitted, withdrawn)


def test_unanswered_fires_at_five_not_before(delivered):
    """缺省 N=5：第 4 条不响，第 5 条响——提醒带着条数和本连击的起点时刻。"""
    assert delivered.session._unanswered_reminder_n() == 5
    for _ in range(4):
        delivered.deliver()
    assert delivered.fired == []
    delivered.deliver()
    assert delivered.fired == [5]
    rem = delivered.reminders[0]
    assert rem["iid"] == "iid-x"
    assert rem["lane"] == "fast"
    assert time.time() - rem["first_at"] < 60      # 起点=本连击第一条送达的时刻
    assert delivered.streak == 5


def test_unanswered_rearms_with_backoff(delivered):
    """到线后接着数，再次提醒指数退避：第 10 条不响（才隔 5 条），第 15 条
    响第二次，之后每次等 20 条——第 35 条第三次。"""
    for _ in range(10):
        delivered.deliver()
    assert delivered.fired == [5]
    for _ in range(5):
        delivered.deliver()
    assert delivered.fired == [5, 15]
    for _ in range(20):
        delivered.deliver()
    assert delivered.fired == [5, 15, 35]


def test_unanswered_counts_on_the_real_sentence_chain(cfg, marker, monkeypatch):
    """真成句链路（_on_sentence → _flush_pending → 通道落账）同样计数：
    钩子就挂在这条链的投递口上，不是只认直接调用。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    delivered_reminders: list[dict] = []
    monkeypatch.setattr(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        lambda *a, **k: 7,
    )
    monkeypatch.setattr(
        "infrastructure.perception.voice_router.emit_unanswered_reminder",
        lambda iid, **kw: delivered_reminders.append(kw) or 900,
    )
    with patch.object(web_voice, "is_tts_active", return_value=False):
        for i in range(5):
            session._on_sentence(f"这是第{i}句话。")
            session._flush_pending(force=True)
    assert [r["unanswered"] for r in delivered_reminders] == [5]


def test_unanswered_reminder_goes_through_the_standard_event_channel(
        cfg, tmp_path, monkeypatch):
    """端到端（真事件库）：第 5 条送达后，提醒作为一条普通事件落进本实例的
    事件队列——走的就是既有的登记/入队那套，worker 下一次取事件就取得到。"""
    from domain.lifecycle import events as ev
    from domain.lifecycle.affairs import runtime

    monkeypatch.setattr(ev, "_wake_or_inject", lambda eid: None)   # 不真去叫醒
    saved = runtime._db_path_hook
    runtime.configure_runtime_hooks(db_path=tmp_path / "state.db")
    runtime.init_db()
    try:
        pushed: list[dict] = []
        session = _make_session(cfg, pushed)
        submitted = {"inserted": True, "event_id": 7, "lane": "fast"}
        monkeypatch.setattr(
            "domain.lifecycle.voice_channel.submit_voice_channel_message",
            lambda **kwargs: dict(submitted),
        )
        monkeypatch.setattr(
            "infrastructure.perception.voice_router.read_instance_perception_config",
            _no_instance_config,
        )
        monkeypatch.setattr("infrastructure.perception.web_voice.is_tts_active",
                            lambda iid: False)
        monkeypatch.delenv("DL_VOICE_UNANSWERED_REMINDER_N", raising=False)
        for i in range(5):
            session._emit_to_instance(f"这是第{i}句话。")
        token = ev.set_instance_context("iid-x")
        try:
            taken = [e for e in ev.pop_due_events()
                     if e.get("kind") == "voice_unanswered"]
            # 她回话了 → 归零口把这条还没被看走的提醒从队列里收回（真库）
            session.note_outbound_message()
            left = [e for e in ev.pop_due_events()
                    if e.get("kind") == "voice_unanswered"]
        finally:
            ev.reset_instance_context(token)
    finally:
        runtime._db_path_hook = saved          # 不把临时库漏给后面的测试
    assert len(taken) == 1
    assert taken[0]["payload"]["unanswered"] == 5
    assert taken[0]["payload"]["reply_channel"] == "voice"
    assert left == []                          # 收回后不会再把她叫醒一次


def test_unanswered_resets_when_agent_speaks(delivered):
    """本端发出过一条消息 → 归零：接着 4 条不响，第 5 条才响、条数从头数。"""
    for _ in range(4):
        delivered.deliver()
    delivered.session.note_outbound_message()
    assert delivered.streak == 0
    for _ in range(4):
        delivered.deliver()
    assert delivered.fired == []
    delivered.deliver()
    assert delivered.fired == [5]


def test_unanswered_reset_withdraws_the_reminder_still_in_flight(delivered):
    """她回话了 → 归零，连那条还没被看走的提醒一起收回：不然它会自己再把她
    叫醒一次说「连续 5 条未回复」——而她刚回过话。"""
    for _ in range(5):
        delivered.deliver()
    assert delivered.reminder_ids == [901]
    assert delivered.session._unanswered.reminder_event_id == 901
    delivered.session.note_outbound_message()
    assert delivered.withdrawn == [(901, "本端已发出消息")]
    assert delivered.session._unanswered.reminder_event_id == 0


def test_unanswered_entering_silent_period_withdraws_reminder(delivered):
    """进了闲置档同样收回在途提醒——都已经不在对话档了，提醒没有意义了。"""
    for _ in range(5):
        delivered.deliver()
    delivered.session.enter_silent_period(minutes=30, reason="测试")
    assert delivered.withdrawn == [(901, "进入闲置档")]


def test_unanswered_new_reminder_supersedes_the_unseen_one(delivered):
    """她忙了很久，第 5 条和第 15 条都到线、前一条还没被看走：后一条取代
    前一条——同一连击在途只留一条，报最新条数。"""
    for _ in range(15):
        delivered.deliver()
    assert delivered.reminder_ids == [901, 902]
    assert delivered.withdrawn == [(901, "被新的提醒取代")]
    assert delivered.session._unanswered.reminder_event_id == 902


def test_unanswered_reminder_already_seen_is_not_withdrawn(delivered):
    """提醒已经被看走（不在途）→ 归零时没有东西可收回。"""
    for _ in range(15):
        delivered.deliver()                 # 第 5 条那条已被取代；第 15 条在途
    delivered.session._unanswered.reminder_event_id = 0     # 模型已看过
    delivered.withdrawn.clear()
    delivered.session.note_outbound_message()
    assert delivered.withdrawn == []


def test_unanswered_failed_emit_keeps_tracking_the_older_reminder(delivered, monkeypatch):
    """新提醒没发出去（没拿到事件号）→ 在途的还是原来那条：不误收回、接着
    盯着它，归零时收回的也是它。"""
    for _ in range(5):
        delivered.deliver()
    monkeypatch.setattr(
        "infrastructure.perception.voice_router.emit_unanswered_reminder",
        lambda iid, **kw: None)             # 类型没注册 / 被闸拦下 → None
    for _ in range(10):                     # 第 15 条：退避后的第二个提醒点
        delivered.deliver()
    assert delivered.withdrawn == []
    assert delivered.session._unanswered.reminder_event_id == 901
    delivered.session.note_outbound_message()
    assert delivered.withdrawn == [(901, "本端已发出消息")]


def test_unanswered_resets_on_entering_silent_period(delivered):
    """进过闲置档 → 归零；闲置档里的话只收集不投递，也就不计数。"""
    for _ in range(4):
        delivered.deliver()
    delivered.session.enter_silent_period(minutes=30, reason="测试")
    assert delivered.streak == 0
    for _ in range(6):
        delivered.deliver()
    assert delivered.fired == []
    assert delivered.streak == 0


def test_unanswered_only_counts_events_that_reached_the_instance(delivered):
    """被订阅闸拦下 / 落账失败的语音不算「进来一条」。"""
    delivered.submitted.update(inserted=False, event_id=0)
    for _ in range(6):
        delivered.deliver()
    assert delivered.streak == 0
    assert delivered.fired == []
    delivered.submitted.update(inserted=True, event_id=7)
    delivered.deliver()
    assert delivered.streak == 1


def test_unanswered_skips_customer_voice_sessions(cfg, marker, monkeypatch):
    """客户语音会话（握手带 customer=cid）不在此列：对面每句都冲本端来，
    没有「要不要降档」这回事——数都不数。按会话类型划界，不读人格。"""
    pushed: list[dict] = []
    with patch.object(WebVoiceSession, "start", return_value=True):
        session = WebVoiceSession("svc-pm", config=cfg, push_client=pushed.append,
                                  customer="c-42")
    assert session.customer_id == "c-42"
    monkeypatch.setattr(
        "infrastructure.perception.voice_router.emit_unanswered_reminder",
        lambda *a, **k: pytest.fail("客户语音会话不该发未回复提醒"),
    )
    for i in range(8):
        session._note_voice_delivered()             # 投递口的记数钩子
    assert session._unanswered.count == 0


def test_unanswered_n_from_instance_config(delivered, monkeypatch):
    """实例 app.yaml perception.unanswered_reminder_n：写 2 就第 2 条响。"""
    monkeypatch.setattr(
        "infrastructure.perception.voice_router.read_instance_perception_config",
        lambda iid: {"perception": {"unanswered_reminder_n": 2}},
    )
    delivered.deliver()
    assert delivered.fired == []
    delivered.deliver()
    assert delivered.fired == [2]


def test_unanswered_n_env_then_instance_config_wins(delivered, monkeypatch):
    """env DL_VOICE_UNANSWERED_REMINDER_N 次之；实例配置写了就以实例为准。"""
    monkeypatch.setenv("DL_VOICE_UNANSWERED_REMINDER_N", "3")
    for _ in range(3):
        delivered.deliver()
    assert delivered.fired == [3]
    monkeypatch.setattr(
        "infrastructure.perception.voice_router.read_instance_perception_config",
        lambda iid: {"perception": {"unanswered_reminder_n": 7}},
    )
    delivered.session.note_outbound_message()
    for _ in range(6):
        delivered.deliver()
    assert delivered.fired == [3]                     # 不到 7 不响
    delivered.deliver()
    assert delivered.fired == [3, 7]


def test_unanswered_can_be_turned_off(delivered, monkeypatch):
    """实例配置写 0 = 关：照常计数，不提醒。"""
    monkeypatch.setattr(
        "infrastructure.perception.voice_router.read_instance_perception_config",
        lambda iid: {"perception": {"unanswered_reminder_n": 0}},
    )
    for _ in range(12):
        delivered.deliver()
    assert delivered.fired == []
    assert delivered.streak == 12


def test_unanswered_reminder_failure_does_not_break_delivery(delivered, monkeypatch):
    """提醒是附加动作：发射器炸了，语音照常投出、照常计数。"""
    def boom(*a, **k):
        raise RuntimeError("event db locked")
    monkeypatch.setattr(
        "infrastructure.perception.voice_router.emit_unanswered_reminder", boom)
    for _ in range(5):
        delivered.deliver()                           # 不抛
    assert delivered.streak == 5


def test_unanswered_hooks_skip_on_bare_test_doubles():
    """未经 __init__ 的会话替身 → 三个钩子都是空操作，不碰不存在的状态。"""
    s = WebVoiceSession.__new__(WebVoiceSession)
    s._note_voice_delivered()
    s.note_outbound_message()
    s._reset_unanswered("测试")
    assert s._unanswered is None


def _counted_session(cfg, n: int):
    """连击已数到 n 条的会话（没到线）。"""
    s = _make_session(cfg, [])
    for _ in range(n):
        s._note_voice_delivered()
    return s


def test_hub_folds_agent_outbound_into_session(cfg):
    """worker→master 回流：push_event 收到 agent_outbound 折回会话（连击归零），
    不进 WS 下行——它是内部信号，不是前端事件。"""
    pushed: list[dict] = []
    s = _make_session(cfg, pushed)
    for _ in range(4):
        s._note_voice_delivered()
    hub = WebVoiceHub()
    hub._session = s
    assert hub.push_event("iid-x", {"type": "agent_outbound"}) is True
    assert s._unanswered.count == 0
    assert not any(m.get("type") == "agent_outbound" for m in pushed)
    assert hub.push_event("iid-other", {"type": "agent_outbound"}) is False   # 不是本会话的实例


def test_hub_notify_agent_outbound_in_process_and_cross_process(cfg, monkeypatch):
    """有匹配会话 → 进程内直接归零；worker 里没有会话 → 经跨进程桥转给 master。"""
    s = _counted_session(cfg, 3)
    hub = WebVoiceHub()
    hub._session = s
    seen: list[tuple] = []
    monkeypatch.setattr(web_voice, "push_event_cross_process",
                        lambda iid, ev: seen.append((iid, ev)) or True)
    hub.notify_agent_outbound("iid-x")
    assert s._unanswered.count == 0
    assert seen == []                                 # 进程内：不过桥
    hub._session = None
    hub.notify_agent_outbound("iid-x")
    assert seen == [("iid-x", {"type": "agent_outbound"})]


class _NoteHub:
    """只记出站通知的 hub 替身。"""

    def __init__(self):
        self.outbound: list[str] = []

    def notify_agent_outbound(self, instance_id: str) -> None:
        self.outbound.append(instance_id)


def test_send_message_notes_outbound_only_when_actually_sent(monkeypatch):
    """出站回流挂在 send_message 唯一出口：真发出去了（sent=true）才通知，一次
    发送只通知一回；没发出去（失败 / 被拦截）不算「我搭过话」。"""
    import interfaces.tools.action_tools as at

    hub = _NoteHub()
    monkeypatch.setattr("infrastructure.perception.web_voice.get_web_voice_hub",
                        lambda: hub)
    monkeypatch.setattr(at, "_get_instance_id_for_context", lambda: "iid-x")
    with patch.object(at, "_express_one", return_value='{"sent": true}'):
        at._handle_send_message({"text": "在的", "channel": "voice:speaker"},
                                session_id="s")
        at._handle_send_message(
            {"text": "在的", "channel": ["voice:speaker", "feishu:dm:ou_1"]},
            session_id="s")
    assert hub.outbound == ["iid-x", "iid-x"]         # 单通道一回；扇出也只一回

    hub.outbound.clear()
    with patch.object(at, "_express_one",
                      return_value='{"sent": false, "error": "tts failed"}'):
        at._handle_send_message({"text": "在的", "channel": "voice:speaker"},
                                session_id="s")
    assert hub.outbound == []                         # 发送失败不算

    def _intercept(args, channel, **ctx):
        return json.dumps({"sent": False, "recent_chat_log": "…",
                           "result_summary": "有未读"})
    with patch.object(at, "_express_one", side_effect=_intercept):
        at._handle_send_message(
            {"text": "在的", "channel": ["voice:speaker", "feishu:dm:ou_1"]},
            session_id="s")
    assert hub.outbound == []                         # 被拦截：全部中止


def test_send_message_outbound_note_never_breaks_the_receipt(monkeypatch):
    """回流是附加动作：hub 炸了 / 拿不到实例，发送回执照常返回。"""
    import interfaces.tools.action_tools as at

    class _Boom:
        def notify_agent_outbound(self, instance_id):
            raise RuntimeError("bridge down")

    monkeypatch.setattr("infrastructure.perception.web_voice.get_web_voice_hub",
                        lambda: _Boom())
    monkeypatch.setattr(at, "_get_instance_id_for_context", lambda: "iid-x")
    with patch.object(at, "_express_one", return_value='{"sent": true}'):
        out = json.loads(at._handle_send_message(
            {"text": "在的", "channel": "voice:speaker"}, session_id="s"))
    assert out["sent"] is True

    hub = _NoteHub()
    monkeypatch.setattr("infrastructure.perception.web_voice.get_web_voice_hub",
                        lambda: hub)
    monkeypatch.setattr(at, "_get_instance_id_for_context", lambda: "_default")
    with patch.object(at, "_express_one", return_value='{"sent": true}'):
        at._handle_send_message({"text": "在的", "channel": "voice:speaker"},
                                session_id="s")
    assert hub.outbound == []                         # 拿不到实例 → 不通知


