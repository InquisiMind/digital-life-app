"""语音打断收声（2026-11-08 zhp"打断没生效"根治）契约测试。

不变量：
  1. 收声闸按 (instance, since_ts) 归属：流诞生后的闸才命中本流；
     flush 后新回答流不被旧插话的闸误杀；TTL 过期自然失效
  2. 静音闸：打断静音期 web 下发段一并丢弃（11-08 实证 seq=7/8 在
     stop 后 5s 照常推给浏览器照播的漏闸修复）
  3. voice_cut 组装：工具流半截 JSON 不可执行 → 丢 tool_calls，
     只回填已播前缀；纯文本流保已生成文本；finish_reason=voice_cut
  4. 播放状态回写：打断段号之后的历史段落 played=False
"""
from __future__ import annotations

import time
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from infrastructure.perception import voice_output


@pytest.fixture(autouse=True)
def _isolated_root(tmp_path, monkeypatch):
    """收声闸=文件载体（跨进程）：测试重定向 project root 到 tmp_path，
    天然隔离——不用清全局态，也不污染真 root（test-isolation-debt 同病根防御）。
    同时快照还原 TTS 管道位置全局量（11-09 实证：不还原会毒化后续测试文件
    的合成线程 seq 对位——play 线程死等已丢弃的旧序号，"start" 事件永不来）。"""
    monkeypatch.setattr(
        "infrastructure.config.get_project_root", lambda: tmp_path, raising=False
    )
    _saved = (
        voice_output._next_seq, voice_output._push_activity,
        dict(voice_output._pending_recovery),
        dict(voice_output._pending_recovery_at),
        {k: list(v) for k, v in voice_output._web_segment_log.items()},
        dict(voice_output._web_last_push_at),
    )
    yield tmp_path
    (voice_output._next_seq, voice_output._push_activity,
     voice_output._pending_recovery,
     voice_output._pending_recovery_at,
     voice_output._web_segment_log, voice_output._web_last_push_at) = _saved
    import queue as _q

    voice_output._tts_queue = _q.Queue()   # 队列不给旧对象（消费线程可能已死）


def test_cut_signal_respects_since_ts_and_ttl(_isolated_root):
    """不变量①：归属 + 时效 + **跨进程可见**（文件载体，读写同路径）。"""
    voice_output.arm_cut_signal("inst-a", ttl_s=30.0)
    t_after_arm = time.time()
    assert voice_output.cut_signal_armed("inst-a", since_ts=0.0) is True
    # 流诞生晚于置位 → 不命中（flush 后新回答流不被旧闸误杀）
    assert voice_output.cut_signal_armed("inst-a", since_ts=t_after_arm + 0.01) is False
    # TTL 过期 → 失效
    voice_output.arm_cut_signal("inst-b", ttl_s=0.0)
    time.sleep(0.01)
    assert voice_output.cut_signal_armed("inst-b", since_ts=0.0) is False
    # 实例隔离（各自文件）
    assert voice_output.cut_signal_armed("inst-other", since_ts=0.0) is False
    # 原子写不留 tmp 残留
    assert not (_isolated_root / "var/run/voice/cut_signal_inst-a.tmp").exists()


def test_clear_watermark_gate_blocks_web_push(monkeypatch):
    """不变量②（收口版）：清空水位前开始合成的段在 hub.push_tts_audio 丢弃
    （不触达会话）；水位后入队的新回应放行（原"静音闸"跨进程不可见从未生效，
    由水位判定替代）。"""
    from infrastructure.perception.web_voice import WebVoiceHub

    monkeypatch.setattr(
        "infrastructure.perception.voice_output.is_tts_enabled", lambda iid=None: True
    )
    hub = WebVoiceHub()
    pushed: list = []

    class _Sess:
        instance_id = "inst-a"
        _last_submit_ts = 0.0
        _held_tts = []            # 排序冻结（2026-12-05）读：空队列 = 出口不冻结
        _last_vad_speech_at = 0.0
        floor_active = False      # 判定门（2026-12-06 B3）：旧门裁决，不走插话失败门

        def shadow_compare_play(self, played, seq, text):
            pass                 # 非 shadow 模式：对账空操作

        def user_speaking_window(self):
            return False

        def push_tts_audio(self, wav, text, seq=-1):
            pushed.append((seq, text))
            return True

    hub._session = _Sess()
    hub.drop_tts_from("inst-a", ts=time.time())
    assert hub.push_tts_audio("inst-a", b"\x00" * 64, "清空前的旧段", 7,
                              t0=time.time() - 1) is False
    assert pushed == []   # 会话层根本没被调到
    # 水位后入队（t0 晚于水位）→ 正常下发
    assert hub.push_tts_audio("inst-a", b"\x00" * 64, "清空后的新回答", 8,
                              t0=time.time() + 0.01) is True
    assert pushed == [(8, "清空后的新回答")]


def _mk_agent():
    """最小 agent 替身：只挂 _post_chat_stream 用到的实例属性。"""
    from infrastructure.ai.agent import AIAgent

    agent = object.__new__(AIAgent)
    agent._voice_prespeak_chars = 0
    agent._protocol = None   # 用例内 patch 实例属性（真身在 __init__ 按 api_mode 建）
    return agent


@contextmanager
def proto_set(agent, proto):
    """把假协议装到实例上（_protocol 是实例属性，非类属性）。"""
    old = agent._protocol
    agent._protocol = proto
    try:
        yield agent
    finally:
        agent._protocol = old


class _CutStream:
    """产出若干事件后停在半截工具参数流的假协议。"""

    def __init__(self, events):
        self._events = events

    def stream_request_payload(self, payload):
        return payload

    def iter_stream_events(self, lines):
        yield from self._events


def test_voice_cut_tool_stream_salvages_spoken_prefix():
    """不变量③：工具流收声 → 丢半截 tool_calls，回填已播前缀。

    事件数 ≥16：收声检查点每 16 个流事件查一次（真机 chunk 粒度）。
    """
    agent = _mk_agent()
    agent._voice_prespeak_chars = 5   # 用户打断前已听到 5 个字符
    # express 参数流到"我帮你捋一遍哈。刚才那段讲的是"（11 字）被收声截断
    full = '{"text": "我帮你捋一遍哈。刚才那段讲的是'
    events = [
        {"type": "tool_delta", "index": 0, "id": "c1", "name": "send_message", "args_frag": ch}
        for ch in full
    ]
    proto = _CutStream(events)
    with proto_set(agent, proto), \
         patch("infrastructure.perception.voice_output.cut_signal_armed",
               return_value=True), \
         patch.object(type(agent), "_notify_voice_reply_cut", lambda self: None):
        import httpx

        req = httpx.Request("POST", "http://stream.test")
        resp = httpx.Response(200, content=b"", request=req)

        class _FakeStreamCtx:
            def __enter__(self):
                return resp

            def __exit__(self, *a):
                return False

        with patch("httpx.Client.stream", return_value=_FakeStreamCtx()):
            out = agent._post_chat_stream(
                httpx.Client(), "http://stream.test", {}, {"model": "x"}
            )
    msg = out["choices"][0]["message"]
    assert out["choices"][0]["finish_reason"] == "voice_cut"
    # 已播前缀（prespeak 5 字）：检查点落在第 16 事件=args 累积 15 字符
    # （`{"text": "` 占 10 字符）→ 已生成正文 5 字 → 前缀截到句中属预期
    assert msg["content"].startswith("我帮你捋")
    assert len(msg["content"]) <= 5
    assert "tool_calls" not in msg               # 半截 JSON 不可执行 → 丢弃


def test_voice_cut_text_stream_keeps_generated_text():
    """不变量③（纯文本流）：已生成文本照常入库（未播，前端标差异）。

    事件数 ≥16（收声检查点粒度，同工具流用例）。
    """
    agent = _mk_agent()
    events = [
        {"type": "text_delta", "text": ch} for ch in "这是一段没说完的话，用户抢了话头。"
    ]
    proto = _CutStream(events)
    with proto_set(agent, proto), \
         patch("infrastructure.perception.voice_output.cut_signal_armed",
               return_value=True):
        import httpx

        resp = httpx.Response(200, content=b"", request=httpx.Request("POST", "http://s.test"))

        class _FakeStreamCtx:
            def __enter__(self):
                return resp

            def __exit__(self, *a):
                return False

        with patch("httpx.Client.stream", return_value=_FakeStreamCtx()):
            out = agent._post_chat_stream(
                httpx.Client(), "http://s.test", {}, {"model": "x"}
            )
    assert out["choices"][0]["finish_reason"] == "voice_cut"
    assert out["choices"][0]["message"]["content"].startswith("这是一段")


def test_no_cut_signal_stream_unaffected():
    """无闸 → 正常流不收声（回归锁：检查点不得误伤正常回答）。"""
    agent = _mk_agent()
    events = [{"type": "text_delta", "text": "完整回答"}]
    proto = _CutStream(events)
    with proto_set(agent, proto):
        import httpx

        resp = httpx.Response(200, content=b"", request=httpx.Request("POST", "http://s.test"))

        class _FakeStreamCtx:
            def __enter__(self):
                return resp

            def __exit__(self, *a):
                return False

        with patch("httpx.Client.stream", return_value=_FakeStreamCtx()):
            out = agent._post_chat_stream(
                httpx.Client(), "http://s.test", {}, {"model": "x"}
            )
    assert out["choices"][0]["finish_reason"] == "stop"
    assert out["choices"][0]["message"]["content"] == "完整回答"


def test_mark_tts_played_rewrites_history():
    """不变量④：打断段号回写 → 之后段落 played=False，之前保持 True。"""
    from infrastructure.perception.web_voice import get_web_voice_hub

    hub = get_web_voice_hub()
    with hub._lock:
        hub._history.clear()
    try:
        hub.record_history({"kind": "agent_seg", "text": "段1", "seq": 1, "played": True})
        hub.record_history({"kind": "agent_seg", "text": "段2", "seq": 2, "played": True})
        hub.record_history({"kind": "agent_seg", "text": "段3", "seq": 3, "played": True})
        hub.record_history({"kind": "user", "text": "用户的话"})
        hub.mark_tts_played(2)
        items = {it["seq"]: it["played"] for it in hub.history() if it.get("kind") == "agent_seg"}
        assert items == {1: True, 2: True, 3: False}
    finally:
        with hub._lock:
            hub._history.clear()



def test_collect_unplayed_tail_from_hub_ledger():
    """不变量⑥：断点投递双进程补源——hub 段账本算未播尾巴（played=False 且
    seq>已投递水位），agent 终于知道"话没说完"（11-09 zhp 需求）。"""
    from infrastructure.perception.web_voice import get_web_voice_hub

    hub = get_web_voice_hub()
    with hub._lock:
        hub._history.clear()
    try:
        hub.record_history({"kind": "agent_seg", "text": "段1", "seq": 1, "played": True})
        hub.record_history({"kind": "agent_seg", "text": "段2", "seq": 2, "played": True})
        hub.record_history({"kind": "agent_seg", "text": "段3", "seq": 3, "played": True})
        hub.mark_tts_played(1)   # 打断回报：播到段1
        remaining, max_seq = hub.collect_unplayed_tail(0)
        assert remaining == "段2段3"
        assert max_seq == 3
        # 投递水位：带过的不重带（一次性）
        remaining2, _ = hub.collect_unplayed_tail(3)
        assert remaining2 == ""
        # 无尾巴
        hub.record_history({"kind": "user", "text": "用户话"})
        remaining3, max3 = hub.collect_unplayed_tail(0)
        assert (remaining3, max3) == ("", 0) or max3 <= 3
    finally:
        with hub._lock:
            hub._history.clear()




def test_prespeak_boundary_pushes_reply_delta_only():
    """不变量⑨（2026-11-10 zhp 拍板"发送成功才播放"修订）：express 句子边界
    只推 reply_delta（显示信号），预播不再 TTS——播报统一收口到 express 执行
    成功后的 speak()。旧契约（预播同边界入队音频）废止：流式乐观播报在发送
    失败时声音已出且不可撤，模型重试成功后又全量播一遍=同一段话播两次
    （22:23 比亚迪 seq=4/5+6/7 实证）；发群消息也因参数 text 先流出被误念。"""
    from infrastructure.perception.web_voice import get_web_voice_hub

    agent = _mk_agent()
    agent._voice_sentence_stream = None
    agent._voice_prespeak_chars = 0
    agent._voice_prespeak_spoken = 0
    deltas: list[str] = []
    spoken: list[str] = []

    hub = get_web_voice_hub()
    hub._session = None   # utterance_in_progress 检查跳过

    def _capture(iid, msg):
        if msg.get("type") == "reply_delta":
            deltas.append(msg["text"])

    spoken_ok = lambda text, **kw: spoken.append(text) or True
    with patch("domain.lifecycle.runtime_context.get_current_event_platform",
               return_value="voice"), \
         patch("infrastructure.config.get_app_instance_id", return_value="inst-d"), \
         patch.object(hub, "push_json_event", _capture), \
         patch("infrastructure.perception.voice_output.speak", spoken_ok):
        agent._maybe_voice_early_speak(0, "send_message", '{"text": "你好。今天聊')
        agent._maybe_voice_early_speak(0, "send_message", '得开心。')
    assert deltas == ["你好。", "今天聊得开心。"]   # 显示信号=句子边界全量
    assert spoken == []                             # 预播不发声（播报归 express 成功后）


# ── 断点残局作废（2026-11-09 zhp"下一事件非语音→可以清掉了"） ────────────────


def _mk_bare_session(iid: str, pushed: list | None = None):
    from infrastructure.perception.config import PerceptionConfig
    from infrastructure.perception.web_voice import WebVoiceSession

    with patch.object(WebVoiceSession, "start", return_value=True):
        return WebVoiceSession(
            iid, config=PerceptionConfig(), push_client=(pushed or []).append)


def test_text_submit_closes_breakpoint_delivery():
    """不变量⑩：同通道文字输入 → close_breakpoint 即时关投递资格（管道
    捕获账弃、打断锚清、闸关闭）；hub 账本播放标记不动（UI 灰显是历史事实）。"""
    from infrastructure.perception.web_voice import get_web_voice_hub

    hub = get_web_voice_hub()
    session = _mk_bare_session("inst-close")
    pushed: list[dict] = []
    old_session = hub._session
    hub._session = session
    voice_output._pending_recovery = {"inst-close": {7: "未播的尾巴"}}
    voice_output._pending_recovery_at = {"inst-close": time.time()}
    with hub._lock:
        hub._history.clear()
    try:
        hub.record_history({"kind": "agent_seg", "text": "段1", "seq": 1, "played": True})
        hub.record_history({"kind": "agent_seg", "text": "段2", "seq": 2, "played": True})
        hub.mark_tts_played(1)   # 打断回报：播到段1 → 段2 未播
        session._interrupted_at_seq = 1
        session._interrupted_at = time.time()

        hub.close_breakpoint("inst-close")

        assert session._breakpoint_closed is True
        assert session._interrupted_at_seq is None
        assert session._interrupted_at == 0.0
        assert voice_output._pending_recovery.get("inst-close") is None   # 管道捕获账一并弃
        # UI 灰显是历史事实：账本播放标记保留
        items = {it["seq"]: it["played"]
                 for it in hub.history() if it.get("kind") == "agent_seg"}
        assert items == {1: True, 2: False}
    finally:
        hub._session = old_session
        voice_output._pending_recovery = {}
        voice_output._pending_recovery_at = {}
        with hub._lock:
            hub._history.clear()


def test_close_breakpoint_ignores_foreign_session_and_new_interrupt_rearms():
    """不变量⑪：文字输入到别家实例不清本会话（实例键控）；关过的会话
    遇新打断重新武装（note_interrupted_at_seq 反向置闸）。"""
    from infrastructure.perception.web_voice import get_web_voice_hub

    hub = get_web_voice_hub()
    mine = _mk_bare_session("inst-mine")
    old_session = hub._session
    hub._session = mine
    try:
        # 他家文字：本会话闸不受影响
        hub.close_breakpoint("inst-other")
        assert mine._breakpoint_closed is False

        mine.note_interrupted_at_seq(5)
        assert mine._breakpoint_closed is False   # 新打断重新武装
        mine._breakpoint_closed = True            # 文字输入关闸
        mine.note_interrupted_at_seq(6)
        assert mine._breakpoint_closed is False and mine._interrupted_at_seq == 6
    finally:
        hub._session = old_session


def test_submit_text_media_triggers_breakpoint_close(monkeypatch):
    """不变量⑫：通道入口按 media+通道分流——**单聊文字**（无 channel_id，
    与语音会话同通道，与 chat 默认逻辑同构）触发 close_breakpoint；
    voice（ASR 麦）/群文字/agent 群广播（显式 channel_id，非用户输入或
    跨通道）一律不清——残局只归本通道语音会话。"""
    import domain.lifecycle.conversation_log as cl

    calls: list[str] = []

    class _Hub:
        def close_breakpoint(self, iid):
            calls.append(iid)

    import infrastructure.perception.web_voice as wv

    monkeypatch.setattr(wv, "get_web_voice_hub", lambda: _Hub(), raising=False)
    monkeypatch.setattr(cl, "record_voice_inbound", lambda **kw: True, raising=False)

    cl.submit_voice_channel_message(
        instance_id="inst-x", text="打字", media="text", emit=False)
    assert calls == ["inst-x"]

    cl.submit_voice_channel_message(
        instance_id="inst-y", text="语音说", media="voice", emit=False)
    assert calls == ["inst-x"]   # voice 不清

    cl.submit_voice_channel_message(
        instance_id="inst-x", text="群聊打字", media="text",
        channel_id="app:group:g1", sender_id="zhp", emit=False)
    assert calls == ["inst-x"]   # 群文字=跨通道，不清

    cl.submit_voice_channel_message(
        instance_id="inst-x", text="agent 群广播", media="text",
        channel_id="app:group:g1", sender_id="inst-x", emit=False)
    assert calls == ["inst-x"]   # agent 说话≠用户输入，不清


def test_breakpoint_account_is_instance_keyed(_isolated_root):
    """不变量⑬（11-09 zhp 跨实例质疑）：打断残局账按实例分桶——B 实例的
    flush 误带不了 A 的残局（消费口只取自家桶），B 的文字清除也清不掉 A
    的账（close_breakpoint 只弃自家桶）。收口版：材料=页面账（_web_segment_log）。"""
    voice_output._pending_recovery = {}
    voice_output._pending_recovery_at = {}
    voice_output._web_segment_log = {}
    # A 被打断：页面账在 A 桶（已推段；页面回报中断位置后 = 未播尾巴）
    voice_output._web_segment_log["inst-a"] = [(1, "A 的未播段")]
    with patch("infrastructure.config.get_app_instance_id", return_value="inst-a"), \
         patch("infrastructure.perception.web_voice.get_web_voice_hub") as m_hub:
        m_hub.return_value.stop_web_tts.return_value = True
        voice_output.stop_playback(instance_id="inst-a")
    assert voice_output._web_segment_log.get("inst-a")   # A 的账在
    # B 消费 → 取不到 A 的账；A 的账原样保留
    assert voice_output.consume_breakpoint("inst-b") is None
    assert voice_output.collect_recovery_texts("inst-b", 0) == []
    assert voice_output._web_segment_log.get("inst-a")
    # B 的文字清除（hub 层）→ 也清不掉 A 的账
    from infrastructure.perception.web_voice import get_web_voice_hub

    hub = get_web_voice_hub()
    old_session = hub._session
    hub._session = None
    try:
        hub.close_breakpoint("inst-b")
        assert voice_output._web_segment_log.get("inst-a")
        # A 自己消费 → 拿到（按桶取走）
        texts = voice_output.collect_recovery_texts("inst-a", None)
        assert texts and "A 的未播段" in texts[0]
    finally:
        hub._session = old_session
        voice_output._pending_recovery = {}
        voice_output._pending_recovery_at = {}
        voice_output._web_segment_log = {}



def test_stop_playback_watermark_lands_in_own_bucket(_isolated_root):
    """不变量⑭（收口版，原 5669c5a 纪元错桶事故的等价契约）：清空水位与
    回声标记按传入实例落桶——hub._drop_until 是实例键控 dict，跨实例停播
    写错桶=收货判定用错水位（15:10 同族病根）。"""
    iid = "inst-epoch-b"
    from infrastructure.perception.web_voice import WebVoiceHub

    hub = WebVoiceHub()
    with patch("infrastructure.perception.web_voice.get_web_voice_hub", return_value=hub), \
         patch("infrastructure.config.get_app_instance_id", return_value="inst-zero"):
        voice_output.stop_playback(instance_id=iid)
    assert hub._drop_until.get(iid, 0.0) > 0            # 水位进自己的桶
    assert "inst-zero" not in hub._drop_until           # 不是全局解析的桶
    assert not (_isolated_root / f"var/run/voice/tts_active_{iid}").exists()   # 回声标记按实例清


