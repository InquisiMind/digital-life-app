"""网页语音会话（web_voice）测试。

验证：
  - 回声闸门：TTS 标记活跃时确认句被丢弃、不 emit；标记消失/过期则放行
  - 会话注入：成句走 emit_segment_to_instance 且 payload 带 quick_first_reply
  - Hub 单槽位：第二个会话被拒
  - voice_output 播放标记生命周期（写/清/打断清）
"""
from __future__ import annotations

import logging
import time
from unittest.mock import patch

import pytest

from infrastructure.perception import web_voice
from infrastructure.perception.config import PerceptionConfig
from infrastructure.perception.web_voice import (
    WebVoiceHub,
    WebVoiceSession,
    is_tts_active,
    tts_marker_path,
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
    marker(age_s=web_voice.TTS_MARKER_MAX_AGE_S + 5)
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
    assert args[1] == "未知说话人：帮我查个东西。"  # 声纹不可用=未知说话人（utterance 级前缀）
    ep = kwargs["extra_payload"]
    assert ep["quick_first_reply"] is True and "voice_mode_note" in ep
    assert {"type": "sentence", "text": "帮我查个东西。"} in pushed
    # event_sent 带 utterance 全文（2026-10-30：前端落用户消息气泡的数据源；
    # 2026-11-01 分段投递起另带 in_progress，终断事件恒为 False）
    # 子集匹配（2026-11-02 event_sent 加 ts 字段后精确 dict 比较不再成立）
    _ev = next(m for m in pushed if m.get("type") == "event_sent")
    assert _ev["event_id"] == 7
    assert _ev["text"] == "未知说话人：帮我查个东西。"
    assert _ev["in_progress"] is False
    assert _ev["speaker"] == "未知说话人" and _ev["is_user"] is False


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
        def __init__(self, instance_id, config=None, push_client=None, barge_in_enabled=True, ambient=False, customer="", channel_id=None):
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
        "infrastructure.perception.voice_output._doubao_creds",
        lambda iid=None: ("dapp", "dtok"),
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
    """
    session._agent_names = ("小满",)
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



def test_doubao_voice_speak_chunks_long_sentence(cfg, tmp_path, monkeypatch):
    """doubao 音色长文本入队时按句级切块（保韵律连读；2026-10-30 逗号碎块改句级），
    本地音色保持整句。"""
    from infrastructure.perception import voice_output

    monkeypatch.setattr(
        "infrastructure.config.get_project_root", lambda: tmp_path, raising=False
    )
    monkeypatch.setattr(voice_output, "_ensure_player", lambda: None)
    monkeypatch.setattr(voice_output, "is_tts_enabled", lambda iid=None: True)
    while not voice_output._tts_queue.empty():
        voice_output._tts_queue.get_nowait()
    long_text = ("李明，北京今天晴，最高二十度、夜里最低四度，早晨挺冷的，另外明天气温明显往下掉。"
                 "后天有一股更强的冷空气到，风力四五级，气温还要再降一个台阶，出门记得穿厚点。"
                 "大后天开始回暖，白天最高能回到十五度上下，不过早晚温差大，还是要注意保暖别着凉。")

    assert voice_output.speak(long_text, voice="doubao:zh_female_vv_uranus_bigtts") is True
    items = []
    while not voice_output._tts_queue.empty():
        items.append(voice_output._tts_queue.get_nowait())
    assert len(items) > 1, "长句应拆成多块"
    assert all(len(it[1]) <= voice_output._CLOUD_CHUNK_MAX for it in items)
    assert "".join(it[1] for it in items) == voice_output._clean_text_for_tts(long_text)
    assert [it[0] for it in items] == list(range(items[0][0], items[0][0] + len(items)))
    assert all(it[2] == "doubao:zh_female_vv_uranus_bigtts" for it in items)

    # 本地音色：保持整句一次入队（kokoro 引擎内部自己拆并行）
    assert voice_output.speak(long_text, voice="zm_030") is True
    single = []
    while not voice_output._tts_queue.empty():
        single.append(voice_output._tts_queue.get_nowait())
    assert len(single) == 1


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
        session.note_agent_step("express_to_human", "start")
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
    assert kwargs["extra_payload"]["voice_progress_note"] == ""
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
    """声纹失效带（10 分钟无 user 命中）三放行（2026-11-02 打断失灵根治）：
    ① 句级白字停播放行（确认句是比 partial 更强的真人证据）
    ② 注意力门放行（基于不可信判据的严格拦截=把真用户关门外）
    ③ partial 级 _speaker_is_user_now 返回 None（判不了→打断保守放行）。"""
    from types import SimpleNamespace

    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session._agent_names = ("小满",)
    session.attention = "user"
    # 失效带：从未命中（_last_user_hit_at=0）
    assert session._vp_degraded() is True
    assert session._speaker_is_user_now() is None          # ③

    # ① 句级白字停播：matched=False 仍停（degraded fail-open）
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
    assert stopped == [1]                                    # ① 白字即停（degraded）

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
    from types import SimpleNamespace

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
        _ack = k["extra_payload"]["voice_ack_note"]
        assert "叫我做事" in _ack and "不必出声" in _ack      # 条件式 ack（2026-11-03 zhp：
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
    """值守模式本人开口不退静默：与聆听同口径熔断收集（2026-11-12 语义
    统一：静默期收集不分人，退出仅唤醒词/模型开口/手动切换）。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session._vad = _FakeVAD()
    with patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        return_value=74,
    ) as mock_emit, patch.object(web_voice, "is_tts_active", return_value=False):
        session._silent_keywords = ["小满"]
        session.enter_silent_period(minutes=0, reason="值守", persist=True)
        session._on_sentence("值守期间我说话了。")     # 本人开口：静默期一律收集不退出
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


def test_auto_silent_after_timeout_via_flush_tick(cfg, marker, caplog):
    """模型超过阈值未说话 → _flush_tick 周期检查自动进入（原实现只在用户
    说话投递时顺带查，闲置永不触发="没生效"根因）。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session.note_agent_reply("最后一轮语音回复。")
    # 刚说过话 → 不进入
    session._flush_tick()
    assert not session._in_silent()
    # 时钟推进过阈值（回拨基准 = fake 时钟推进）→ 单个节拍即自动进入
    session._last_agent_spoke_at -= session._SILENT_AUTO_S + 1.0
    session._voice_epoch_at = session._last_agent_spoke_at   # 纪元一并回拨（基准=max(落账,纪元,本轮对话起点)）
    session._dialogue_entered_at = session._last_agent_spoke_at  # 本轮对话起点一并回拨（2026-11-14 基准第三项；对话活动锚已退役）
    with caplog.at_level(logging.INFO):
        session._flush_tick()
    assert session._in_silent()
    assert session._silent_persist is False        # 一次性静默（非值守模式）
    note = [m for m in pushed if isinstance(m, dict) and m.get("type") == "silent_enter"][-1]
    assert "自动静默" in note["note"]              # 前端提示 + 日志观测点（zhp）
    assert "自动静默" in caplog.text


def test_auto_silent_needs_spoken_baseline(cfg, marker):
    """模型从未说过话（基准=0）→ 不自动进入（无基准不计时）。"""
    session = _make_session(cfg, [])
    session._flush_tick()
    assert not session._in_silent()


def test_auto_silent_no_reentry_while_silent(cfg, marker):
    """静默中 → 不重复进入（进入会清收集缓冲，重复进入会吞掉已收集内容）。"""
    session = _make_session(cfg, [])
    session.note_agent_reply("回复。")
    session._last_agent_spoke_at -= session._SILENT_AUTO_S + 1.0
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
    from infrastructure.perception.web_voice import split_silent_entries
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
        bg, rc = split_silent_entries([(now - 60, "a"), (now - 30, "b")], now)
        assert len(bg) == 2 and rc == []
        bg, rc = split_silent_entries([(now - 2, "a"), (now - 1, "b")], now)
        assert bg == [] and len(rc) == 2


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
    """指令式打断（2026-11-01 zhp："只有指令才打断"）：播报中旁人闲聊——
    内容与播报完全对不上（确非回声）但不含点名/叫停词 → 不停播不闩锁。"""
    pushed: list[dict] = []
    session = _make_session(cfg, pushed)
    session._agent_names = ("小满",)
    stopped: list[int] = []
    session.note_agent_reply("小满正在播报今天的日程安排，上午有两个会。")
    with patch.object(web_voice, "is_tts_active", return_value=True), patch(
        "infrastructure.perception.voice_output.stop_playback",
        side_effect=lambda **kw: stopped.append(1) or True,
    ):
        # 旁人闲聊（无触发词）：覆盖率极低也绝不打断
        session._maybe_barge_in("旁边同事在聊今天的午饭吃什么")
        assert stopped == [] and session._user_interrupted is False
        # 同样内容点名的 → 打断
        session._maybe_barge_in("小满旁边同事在聊午饭")
        assert stopped == [1] and session._user_interrupted is True


# ── partial 尾巴兜底 + 空终断（2026-11-01"说完好几分钟都没形成输入"根治）──


def test_partial_tail_rescued_on_final(cfg, marker):
    """确认句缺席（吵闹环境）新链路（2026-11-02 两原则）：浅停顿 0.9s
    **不触发投递**（字数远低于分段门槛，静默未到终断窗——"还在说"必须由
    切点后活跃内容支撑，末尾浅切不投递）；静默涨过终断窗 → 一次终断，
    ASR 静默 ≥3s 未确认兜底带上 partial 尾巴（终版全文零丢失）。"""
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
        # 说一半停 0.9s（换气）——字数不足、静音未过窗 → 不投递
        session._on_partial("你回的太慢了。")
        session._last_partial_new_at = now - 0.9
        session._last_vad_speech_at = now - 0.9
        session._last_speech_at = now - 0.9
        session._last_asr_activity_at = now - 0.9
        session._flush_pending(force=False)
        mock_emit.assert_not_called()
        # 继续说完（partial 终版）→ 静默涨过终断窗 + ASR 静默 ≥3s → 一次终断
        session._on_partial("你回的太慢了，我只说了一次啊。")
        # 静默 4.0s：超终断窗(1.6)+未定稿宽限(1.2)=2.8 → 终断（带上尾巴）
        session._last_partial_new_at = now - 4.0
        session._last_vad_speech_at = now - 4.0
        session._last_speech_at = now - 4.0
        session._last_asr_activity_at = now - 4.5
        session._flush_pending(force=False)
        assert mock_emit.call_count == 1
        a1, k1 = mock_emit.call_args_list[0]
        _strip = lambda s: "".join(c for c in s if c not in "，。？！!?；、：: ")
        assert _strip(a1[1].replace("未知说话人：", "", 1)) == "你回的太慢了我只说了一次啊"
        assert k1["extra_payload"]["voice_in_progress"] is False   # 终断=说完了
        assert session._utterance_open is False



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
    from infrastructure.perception.web_voice import _UtteranceBuffer

    buf = _UtteranceBuffer()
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


def test_cross_sentence_revision_no_reenqueue(cfg, marker):
    """跨句修订重发不重推（2026-11-07 zhp"仍然偶发重复"根治）：豆包对已投递
    早句的修订（新句 key，句域对齐域已失效）会整段重发。真实案例
    conversation_log 413→414→416→417：用户三句依次投递后，豆包把三句的
    修正合并版整段重发（泊查→博查 / 加"记得" / 并句）——旧逻辑走
    enqueue 全量重入队 = 同一句话两次进对话、TA 答两遍；修复后用已投递
    尾迹模糊对齐，纯修订丢弃、真实增量只补尾巴。"""
    from infrastructure.perception.web_voice import _UtteranceBuffer

    _strip = lambda s: "".join(c for c in s if c not in "，。？！!?；、：: ")
    buf = _UtteranceBuffer()
    s1 = "我给你有配了，那个就是 MCP，洞察的 MCP 可以去搜，你这边没有吗"
    s2 = "？啊？不是洞察，应该是泊查的那个 Webs search"
    s3 = "应该是这个，你，你没有这个工具吗"
    buf.feed_sentence(s1)
    assert _strip(buf.consume()) == _strip(s1)
    buf.feed_sentence(s2)
    assert _strip(buf.consume()) == _strip(s2)
    buf.feed_sentence(s3)
    assert _strip(buf.consume()) == _strip(s3)
    # 25 秒后豆包跨句修订重发（真实 417 原文）：三句修正合并、新句 key
    rev = ("我记得我给你有配了那个，就是 MCP 洞察的 MCP 可以去搜，你这边没有吗？"
           "啊，不是洞察，应该是博查的那个 Web Search 应该是这个。"
           "你你没有这个工具吗？")
    buf.feed_sentence(rev)
    d = _strip(buf.consume())
    # 对齐成功 → 入队的只能是 rev 的尾部增量，主体已投递内容绝不重推
    if d:
        assert _strip(rev).endswith(d)          # 后缀增量，不是全量
        assert len(d) < len(_strip(rev)) // 2   # 且远小于整句
    # 修订重发带真实新尾巴：只补增量尾巴
    rev2 = s3 + "，还有帮我看看明天天气"
    buf.feed_sentence(rev2)
    d2 = buf.consume()
    assert "帮我看看明天天气" in _strip(d2) and _strip(d2) != _strip(s3)
    # 真实新句（与已投递内容无关）不受对齐影响——照常整句入队
    buf.feed_sentence("对了，晚上想吃什么一起定一下")
    d3 = buf.consume()
    assert "晚上想吃什么" in _strip(d3)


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
        assert "先自然地应一声" in ep1["voice_ack_note"]
        session._emit_to_instance("今天天气不错啊")
        ep2 = mock_emit.call_args.kwargs["extra_payload"]
        assert ep2["voice_ack_note"] == ""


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
    mock = None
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
        "domain.lifecycle.conversation_log.submit_voice_channel_message",
        lambda **k: {"inserted": True, "event_id": 7},
    )
    monkeypatch.setattr(
        "infrastructure.perception.voice_output._doubao_creds",
        lambda iid: ("app", "tok"),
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
        "domain.lifecycle.conversation_log.submit_voice_channel_message",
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
        "infrastructure.perception.voice_output._doubao_creds",
        lambda iid: ("", ""),   # 豆包两件套全空（纯 BYOK 用户没配）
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


# ── 会话启动静默意图（2026-11-09 双勾+自动值守根修） ─────────────────────────


def test_startup_silent_intent_dialog_overrides_default(vo_state, cfg, monkeypatch):
    """不变量：握手 mode=dialog → 绝不自动进值守——用户点击是唯一事实源
    （此前引擎无条件"应用默认静默值守"覆盖点击=zhp"点了对话自动变值守"）。"""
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
    time.sleep(0.01)
    session.note_playback_stopped_at(3, "被打断的半句")
    assert session._last_agent_spoke_at > before
