"""语音投递分级（voice_lane）测试（2026-12-03 zhp 语音 lane 立项）。

验证：
  - judge_lane：off 缺省回退（缺省零改动）/keyword 命中分级/对话惯性优先/
    非法模式回退
  - kind 映射与语音会话句谓词（单一来源）
  - emit_segment_to_instance 分流：fast→perception_signal（速答标记保留）/
    normal→voice_note（速答标记剥离、lane 随 payload 落账）
  - WebVoiceSession._dialog_warm：余温窗=8s、双锚（出声锚+快道投递锚）、
    静默期恒冷
  - voice_note 事件类型已注册（event_types.yaml）
  - 语音未回复提醒（voice_unanswered，2026-12-26 zhp：连续 N 条没回 → 提醒
    自判降档）：连击判据/到线/复位、事件类型注册与两层文案、发射口只说事实、
    入队后本实例立刻可取、没被看走的提醒可收回
"""
from __future__ import annotations

import logging
import time
from itertools import pairwise
from unittest.mock import patch

import pytest

from infrastructure.config import current_instance_id
from infrastructure.perception.config import PerceptionConfig
from infrastructure.perception.voice import settings as voice_settings
from infrastructure.perception.voice import unanswered
from infrastructure.perception.voice_lane import (
    KIND_FAST,
    KIND_NORMAL,
    Lane,
    is_voice_session_kind,
    judge_lane,
    kind_for_lane,
)
from infrastructure.perception.voice_router import (
    KIND_UNANSWERED,
    emit_segment_to_instance,
    emit_unanswered_reminder,
    withdraw_unanswered_reminder,
)


# ── judge_lane：模式与判据 ──────────────────────────────────────────────────


def _cfg(mode: str | None, words: list[str] | None = None) -> dict:
    perc: dict = {}
    if mode is not None:
        perc["voice_lane"] = {"mode": mode}
    if words is not None:
        perc["wake_words"] = words
    return {"display_name": "小满", "perception": perc}


def _patch_cfg(cfg: dict | None):
    if cfg is None:
        return patch(
            "infrastructure.perception.voice_router.read_instance_perception_config",
            side_effect=FileNotFoundError("no config"),
        )
    return patch(
        "infrastructure.perception.voice_router.read_instance_perception_config",
        return_value=cfg,
    )


def test_missing_config_defaults_off_always_fast():
    """配置读不到 → off（缺省=现状行为等价，全部快速道）。"""
    with _patch_cfg(None):
        assert judge_lane("iid-x", "今天天气不错") is Lane.FAST
        assert judge_lane("iid-x", "小满在吗") is Lane.FAST


def test_off_mode_always_fast():
    with _patch_cfg(_cfg("off", ["小满"])):
        assert judge_lane("iid-x", "今天天气不错") is Lane.FAST


def test_keyword_hit_is_fast():
    with _patch_cfg(_cfg("keyword", ["小满"])):
        assert judge_lane("iid-x", "小满帮我查个天气") is Lane.FAST


def test_keyword_miss_is_normal():
    with _patch_cfg(_cfg("keyword", ["小满"])):
        assert judge_lane("iid-x", "今天天气不错") is Lane.NORMAL


def test_keyword_empty_text_is_normal():
    """空转写宁可不抢（误抢=腰斩任务，漏抢只慢几秒）。"""
    with _patch_cfg(_cfg("keyword", ["小满"])):
        assert judge_lane("iid-x", "") is Lane.NORMAL
        assert judge_lane("iid-x", "   ") is Lane.NORMAL


def test_keyword_empty_wordlist_is_normal():
    with _patch_cfg(_cfg("keyword", [])):
        assert judge_lane("iid-x", "随便说点什么") is Lane.NORMAL


def test_dialog_active_overrides_keyword_miss():
    """对话惯性优先于判据：对话延续句不再点名，误降级伤对话连续性。"""
    with _patch_cfg(_cfg("keyword", ["小满"])):
        assert judge_lane("iid-x", "把天气播报关了",
                          dialog_active=True) is Lane.FAST


def test_invalid_mode_falls_back_off():
    """llm 模式未实现 → 落回 off（新判据上线前不许失聪）。"""
    with _patch_cfg(_cfg("llm", ["小满"])):
        assert judge_lane("iid-x", "今天天气不错") is Lane.FAST


# ── 主人声纹判据（2026-12-19 zhp 拍板「只要是我的声纹都走快车道」）──────────


def test_owner_voiceprint_fast_without_wake_word():
    """声纹标注 who=me → FAST：主人说话多数不点名，惯性窗一过也保住快道。"""
    with _patch_cfg(_cfg("keyword", ["小满"])):
        assert judge_lane("iid-x", "帮我把这个查一下",
                          speaker_tag={"who": "me"}) is Lane.FAST


def test_other_voiceprint_keeps_keyword_logic():
    """不是主人 → 照旧走判据模式（唤醒词未命中=普通道）。"""
    with _patch_cfg(_cfg("keyword", ["小满"])):
        assert judge_lane("iid-x", "今天天气不错",
                          speaker_tag={"who": "other"}) is Lane.NORMAL


def test_mixed_or_unjudged_tag_keeps_keyword_logic():
    """混播（TTS 余音混入）/判不了/没传标注 → 判据不触发，照旧走模式。"""
    with _patch_cfg(_cfg("keyword", ["小满"])):
        assert judge_lane("iid-x", "今天天气不错",
                          speaker_tag={"who": "mixed"}) is Lane.NORMAL
        assert judge_lane("iid-x", "今天天气不错",
                          speaker_tag={"who": ""}) is Lane.NORMAL
        assert judge_lane("iid-x", "今天天气不错",
                          speaker_tag={}) is Lane.NORMAL
        assert judge_lane("iid-x", "今天天气不错") is Lane.NORMAL


def test_owner_fast_off_switch():
    """perception.voice_lane.owner_fast: off → 主人声纹判据整体关掉（回退现状）。"""
    cfg = _cfg("keyword", ["小满"])
    cfg["perception"]["voice_lane"]["owner_fast"] = "off"
    with _patch_cfg(cfg):
        assert judge_lane("iid-x", "帮我把这个查一下",
                          speaker_tag={"who": "me"}) is Lane.NORMAL


def test_owner_fast_config_missing_defaults_on():
    """owner_fast 配置缺失 → 缺省 on（12-19 拍板=新缺省行为）；配置读不到
    也照旧 on——判据以标注事实为前提，标注没开时天然不触发。"""
    cfg = _cfg("keyword", ["小满"])          # voice_lane 里没有 owner_fast 键
    with _patch_cfg(cfg):
        assert judge_lane("iid-x", "帮我把这个查一下",
                          speaker_tag={"who": "me"}) is Lane.FAST
    with _patch_cfg(None):                   # 整个配置读不到
        assert judge_lane("iid-x", "帮我把这个查一下",
                          speaker_tag={"who": "me"}) is Lane.FAST


def test_kind_mapping_and_predicate():
    assert kind_for_lane(Lane.FAST) == KIND_FAST == "perception_signal"
    assert kind_for_lane(Lane.NORMAL) == KIND_NORMAL == "voice_note"
    assert is_voice_session_kind("perception_signal")
    assert is_voice_session_kind("voice_note")
    assert not is_voice_session_kind("message")
    assert not is_voice_session_kind("")
    assert not is_voice_session_kind(None)  # type: ignore[arg-type]


def test_voice_note_registered():
    """voice_note 已在 event_types.yaml 注册（普通道事件形态）。"""
    from domain.lifecycle.event_registry import get_event_type

    type_def = get_event_type("voice_note")
    assert type_def is not None
    assert type_def.display_name == "环境语音"


# ── emit_segment_to_instance：投递点分流 ───────────────────────────────────


def _emit(text: str, *, lane=None, extra=None) -> tuple[str, dict]:
    emitted: list[tuple[str, dict]] = []

    def fake_emit(kind, payload, **kw):
        emitted.append((kind, payload))
        return 42

    with patch("domain.lifecycle.events.emit_event", side_effect=fake_emit), \
         _patch_cfg(_cfg("keyword", ["小满"])):
        emit_segment_to_instance("iid-x", text, "", PerceptionConfig(api_key="t"),
                                 extra_payload=extra, lane=lane)
    assert len(emitted) == 1
    return emitted[0]


def test_emit_fast_keeps_kind_and_quick_flag():
    kind, payload = _emit("小满帮我查个天气",
                          extra={"quick_first_reply": True})
    assert kind == "perception_signal"
    assert payload["lane"] == "fast"
    assert payload["quick_first_reply"] is True


def test_emit_normal_becomes_voice_note_and_strips_quick_flag():
    """普通道=voice_note，点名速答标记剥离（速答只属于快速道）。"""
    kind, payload = _emit("今天天气不错", extra={"quick_first_reply": True})
    assert kind == "voice_note"
    assert payload["lane"] == "normal"
    assert "quick_first_reply" not in payload


def test_emit_lane_none_cold_judges():
    """调用方没带判定 → 冷状态兜底（不继承任何惯性）。"""
    kind, payload = _emit("今天天气不错")
    assert kind == "voice_note"
    assert payload["lane"] == "normal"


# ── WebVoiceSession._dialog_warm：对话惯性事实 ─────────────────────────────


def _session():
    from infrastructure.perception.web_voice import WebVoiceSession

    with patch.object(WebVoiceSession, "start", return_value=True):
        return WebVoiceSession("iid-warm", config=PerceptionConfig(),
                               push_client=lambda p: None)


def test_dialog_warm_window_is_eight_seconds():
    """余温窗=8s（2026-12-03 zhp：「30秒太多了，感觉就是8秒吧」）。"""
    from infrastructure.perception.voice import settings as voice_settings

    assert voice_settings.DIALOG_WARM_S == 8.0


def test_dialog_warm_false_when_never_active():
    sess = _session()
    assert sess._dialog_warm() is False


def test_dialog_warm_true_within_window():
    """TTS 播放中/刚播完（出声锚 3s 前）→ 对话中。"""
    sess = _session()
    sess._last_agent_spoke_at = time.time() - 3.0
    assert sess._dialog_warm() is True


def test_dialog_warm_false_after_window():
    """明显断了（出声锚 9s 前、无快道活动）→ 冷，交唤醒词判定。"""
    sess = _session()
    sess._last_agent_spoke_at = time.time() - 9.0
    assert sess._dialog_warm() is False


def test_dialog_warm_from_fast_lane_anchor():
    """我方还在处理上一句（出声锚久远）时，紧跟着的补充句由快道锚保住。"""
    sess = _session()
    sess._last_agent_spoke_at = time.time() - 60.0
    sess._last_fast_lane_at = time.time() - 3.0
    assert sess._dialog_warm() is True


def test_dialog_warm_false_in_silent():
    """静默期恒冷：只听不应答，唤醒词哨兵另有出口。"""
    sess = _session()
    sess._last_agent_spoke_at = time.time() - 1.0
    sess.enter_silent_period(minutes=5, reason="测试")
    assert sess._dialog_warm() is False


# ── 语音未回复提醒：连击判据（纯逻辑，voice/unanswered）─────────────────────


def test_unanswered_streak_counts_from_first_delivery_and_resets():
    st = unanswered.Streak()
    assert (st.count, st.first_at) == (0, 0.0)
    st.note_delivered(100.0)
    st.note_delivered(101.5)
    assert (st.count, st.first_at) == (2, 100.0)     # 起点钉在本连击第一条
    assert st.reset() == 0                           # 没有在途提醒可交回
    assert (st.count, st.first_at) == (0, 0.0)
    st.note_delivered(200.0)
    assert (st.count, st.first_at) == (1, 200.0)     # 复位后重新起算


def test_unanswered_streak_hands_back_outstanding_reminder_on_reset():
    """连击记着「已发出、还没被看走」的提醒；归零时把它交回去（调用方收回）。"""
    st = unanswered.Streak(reminder_event_id=77)
    assert st.reset() == 77
    assert st.reminder_event_id == 0


def _reminder_positions(threshold: int, max_gap: int, upto: int) -> list[int]:
    """逐条喂到 upto 条，收集提醒落在哪些条数上。"""
    st = unanswered.Streak()
    hits: list[int] = []
    for _ in range(upto):
        st.note_delivered(0.0)
        if st.take_due(threshold, max_gap):
            hits.append(st.count)
    return hits


_CAP = voice_settings.UNANSWERED_REMINDER_MAX_GAP_UTTS


def test_unanswered_schedule_backs_off_and_caps_at_twenty():
    """第一次在第 5 条，之后等待翻倍、封顶 20 条：5、15、35、55、75
    （zhp 2026-12-26「最多到 20 条」）。"""
    assert _CAP == 20
    assert _reminder_positions(voice_settings.UNANSWERED_REMINDER_N, _CAP, 80) == [
        5, 15, 35, 55, 75]


def test_unanswered_schedule_waits_double_then_stays_at_cap():
    """每两次提醒之间隔几条：10、20、20、20——翻倍到顶就不再涨。"""
    pos = _reminder_positions(5, _CAP, 100)
    assert [b - a for a, b in pairwise(pos)] == [10, 20, 20, 20, 20]


def test_unanswered_schedule_follows_n():
    """N 改了节奏跟着走：N=3 → 3、9（等 6）、21（等 12）、41（等 20，封顶）。"""
    assert _reminder_positions(3, _CAP, 45) == [3, 9, 21, 41]


def test_unanswered_schedule_never_waits_less_than_n():
    """封顶比 N 还小，也不缩短到 N 以下：N=30、封顶 20 → 30、60、90。"""
    assert _reminder_positions(30, _CAP, 95) == [30, 60, 90]


def test_unanswered_schedule_without_backoff_and_when_off():
    """封顶≤0 = 不退避（每满 N 条一次）；N≤0 = 关，一条不提醒。"""
    assert _reminder_positions(5, 0, 16) == [5, 10, 15]
    for n in (0, -1):
        assert _reminder_positions(n, _CAP, 40) == []


def test_unanswered_schedule_restarts_after_reset():
    """归零后节奏从头排：下一次又是第 5 条，不接着上次的 20 条等。"""
    st = unanswered.Streak()
    for _ in range(15):
        st.note_delivered(0.0)
        st.take_due(5, _CAP)
    assert st.next_due == 35
    st.reset()
    assert (st.next_due, st.gap) == (0, 0)
    hits: list[int] = []
    for _ in range(16):
        st.note_delivered(0.0)
        if st.take_due(5, _CAP):
            hits.append(st.count)
    assert hits == [5, 15]


def test_unanswered_n_instance_override_with_fallbacks():
    """实例 app.yaml perception.unanswered_reminder_n：非负整数生效（0=关），
    写错/缺省落兜底。"""
    assert unanswered.reminder_n({"unanswered_reminder_n": 3}, 5) == 3
    assert unanswered.reminder_n({"unanswered_reminder_n": 0}, 5) == 0
    assert unanswered.reminder_n({}, 5) == 5
    assert unanswered.reminder_n(None, 5) == 5
    for bad in ("3", True, -2, 2.5):
        assert unanswered.reminder_n({"unanswered_reminder_n": bad}, 5) == 5


def test_unanswered_default_n_is_five():
    """N 缺省 5（zhp 2026-12-26：「不是 3 条，是 5 条」）。"""
    assert voice_settings.UNANSWERED_REMINDER_N == 5


# ── 事件类型：注册与两层文案 ─────────────────────────────────────────────────


def test_unanswered_event_registered():
    """voice_unanswered 已在 event_types.yaml 注册：系统提醒、触发即消费、
    不防抖（提醒是独立一条，不许被语音的 120s 累并吞掉）、不是语音会话句
    （未读闸/回复路由那一套语义不适用）。"""
    from domain.lifecycle.event_registry import get_event_type

    assert KIND_UNANSWERED == "voice_unanswered"
    type_def = get_event_type(KIND_UNANSWERED)
    assert type_def is not None
    assert type_def.display_name == "语音未回复提醒"
    assert type_def.trigger_type == "system"
    assert type_def.consumption_policy == "on_trigger"
    assert type_def.debounce_window_s == (0, 0)
    assert "set_silent_period" in type_def.allowed_tools
    assert not is_voice_session_kind(KIND_UNANSWERED)


def test_unanswered_template_neutral_facts_plus_three_options():
    """事件层只说事实（几条、从何时起、期间我没发过消息）；提示层摆出三个
    去向（转聆听 / 转待机 / 不动）。通用能力：两层都不写人名、不认实例。"""
    from domain.lifecycle import heartbeat as hb
    from domain.lifecycle.event_registry import get_event_type

    type_def = get_event_type(KIND_UNANSWERED)
    for attr in ("prompt_template", "note_template"):
        text = getattr(type_def, attr)
        for name in ("小满", "浩普", "zhp", "主人"):
            assert name not in text, f"{attr} 写死了 {name!r}"

    ev = [{"event_id": 1, "kind": KIND_UNANSWERED,
           "payload": {"unanswered": 5, "since": "2026-12-26T14:03:02+08:00"}}]
    facts = hb.render_event_facts(KIND_UNANSWERED, ev)
    assert "连续 5 条语音事件未回复，请自判是否降档" in facts
    assert "2026-12-26T14:03:02+08:00" in facts
    assert "set_silent_period" not in facts            # 引导不混进落历史的事件层
    note = hb.render_event_note(KIND_UNANSWERED, ev)
    assert "set_silent_period(listen=true)" in note    # 转聆听：照常记录，喊唤醒词才叫我
    assert "set_silent_period(listen=false)" in note   # 转待机
    assert "什么都不用做" in note                         # 继续听着


def test_unanswered_wake_path_renders_facts_and_note():
    """真唤醒路径（build_wake_prompt）同一套：事件层进唤醒词，提示层单列。"""
    from domain.lifecycle.heartbeat import build_wake_prompt

    ev = {"event_id": 9, "kind": KIND_UNANSWERED,
          "payload": {"unanswered": 5, "since": "2026-12-26T14:03:02+08:00"}}
    ap, _ref, covered, note = build_wake_prompt(KIND_UNANSWERED, pending_events=[ev])
    assert covered == [9]
    assert "连续 5 条语音事件未回复，请自判是否降档" in ap
    assert "set_silent_period(listen=true)" in note


# ── 发射口：只说事实、上下文设上又复位、绝不抛 ──────────────────────────────


def _capture_emit(captured: list, seen: list | None = None):
    def fake_emit(kind, payload, **_kwargs):
        captured.append((kind, payload))
        if seen is not None:
            seen.append(current_instance_id())
        return 77
    return patch("domain.lifecycle.events.emit_event", side_effect=fake_emit)


def test_emit_unanswered_reminder_payload_is_facts_only():
    """走标准 emit_event；payload 只有事实；实例上下文设上又复位。"""
    captured: list = []
    seen: list = []
    before = current_instance_id()
    with _capture_emit(captured, seen):
        eid = emit_unanswered_reminder("iid-x", unanswered=5,
                                       first_at=1_700_000_000.0, lane="fast")
    assert eid == 77
    assert seen == ["iid-x"]                            # 落账记在目标实例名下
    assert current_instance_id() == before              # 不污染调用线程
    assert len(captured) == 1
    kind, payload = captured[0]
    assert kind == KIND_UNANSWERED
    assert payload["unanswered"] == 5
    assert payload["source"] == "voice_session"
    assert payload["reply_channel"] == "voice"          # 这一醒开口仍走语音
    assert payload["lane"] == "fast"
    # epoch 1700000000 = UTC 2023-11-14 22:13:20 → 北京时间次日 06:13:20
    assert payload["since"] == "2023-11-15T06:13:20+08:00"
    assert payload["at"].endswith("+08:00")


def test_emit_unanswered_reminder_optional_fields_absent():
    captured: list = []
    with _capture_emit(captured):
        emit_unanswered_reminder("iid-x", unanswered=5)
    payload = captured[0][1]
    assert "lane" not in payload                        # 不知道投递道就不编
    assert payload["since"] == ""


def test_emit_unanswered_reminder_skips_when_type_unregistered(caplog):
    """event_types.yaml 没这一类 → 不发、只告警一次（配置缺项不许刷屏）。"""
    emitted: list = []
    with patch("domain.lifecycle.event_registry.get_event_type", return_value=None), \
         patch("infrastructure.perception.voice_router._unanswered_unregistered_warned", False), \
         patch("domain.lifecycle.events.emit_event",
               side_effect=lambda *a, **k: emitted.append(a) or 1), \
         caplog.at_level(logging.WARNING):
        assert emit_unanswered_reminder("iid-x", unanswered=5) is None
        assert emit_unanswered_reminder("iid-x", unanswered=5) is None
    assert emitted == []
    assert caplog.text.count("not registered") == 1


def test_emit_unanswered_reminder_never_raises():
    """发射失败只回 None、上下文照样复位——它挂在语音投递口上，不许把投递带崩。"""
    before = current_instance_id()
    with patch("domain.lifecycle.events.emit_event",
               side_effect=RuntimeError("db locked")):
        assert emit_unanswered_reminder("iid-x", unanswered=5) is None
    assert current_instance_id() == before


def test_unanswered_treated_as_signal_to_inject_mid_session():
    """全文注入清单里有它：随第 N 条语音同一通调用送达，不用模型再查详情。"""
    import infrastructure.ai.agent as agent_mod

    assert KIND_UNANSWERED in agent_mod._AUTO_CONSUME_SIGNAL_KINDS


def test_unanswered_not_hidden_at_the_factory():
    """出厂禁用清单里不许出现它——禁用 = emit 即丢弃，提醒永远发不出来。"""
    from domain.lifecycle import events as ev

    assert KIND_UNANSWERED not in ev._hidden_kinds()


# ── 入队与取出（隔离的临时数据根，走真库）──────────────────────────────────

_UA_IID = "t-unanswered"


@pytest.fixture
def bus(tmp_path, monkeypatch):
    from domain.lifecycle import events as ev
    from domain.lifecycle.affairs import runtime

    monkeypatch.setattr("infrastructure.config.get_project_root", lambda: tmp_path)
    monkeypatch.setattr(ev, "_wake_or_inject", lambda eid: None)   # 不真去叫醒
    saved = runtime._db_path_hook
    runtime.configure_runtime_hooks(db_path=tmp_path / "state.db")
    runtime.init_db()
    try:
        yield tmp_path
    finally:
        runtime._db_path_hook = saved          # 不把临时库漏给后面的测试


def test_unanswered_emit_lands_and_this_instance_takes_it(bus):
    """发射口自己认实例：从中性上下文调，事件落在本实例通道、立刻到期。"""
    from domain.lifecycle import events as ev

    eid = emit_unanswered_reminder(_UA_IID, unanswered=5, first_at=1_700_000_000.0)
    assert isinstance(eid, int) and eid > 0
    token = ev.set_instance_context(_UA_IID)
    try:
        taken = ev.pop_due_events()
    finally:
        ev.reset_instance_context(token)
    assert [e["event_id"] for e in taken] == [eid]
    assert taken[0]["kind"] == KIND_UNANSWERED
    assert taken[0]["payload"]["unanswered"] == 5
    assert taken[0]["channel"] == f"instance:{_UA_IID}"


def test_unanswered_other_instances_cannot_take_it(bus):
    from domain.lifecycle import events as ev

    emit_unanswered_reminder(_UA_IID, unanswered=5)
    token = ev.set_instance_context("someone-else")
    try:
        assert ev.pop_due_events() == []
    finally:
        ev.reset_instance_context(token)


def test_unanswered_subscription_gate_cannot_drop_it(bus):
    """实例一件都没订阅也拦不下它——这是系统对 TA 自己的提醒，不是外部消息。"""
    from domain.lifecycle import events as ev

    cfg = bus / "apps" / _UA_IID / "config" / "event_subscriptions.yaml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text("subscribed: []\n", encoding="utf-8")
    token = ev.set_instance_context(_UA_IID)
    try:
        assert emit_unanswered_reminder(_UA_IID, unanswered=5) > 0
        assert ev.emit_event("initiative", {"hours_idle": 1}) == 0     # 对照：别的照拦
    finally:
        ev.reset_instance_context(token)


def _due_reminder_ids() -> list[int]:
    from domain.lifecycle import events as ev

    token = ev.set_instance_context(_UA_IID)
    try:
        return [e["event_id"] for e in ev.pop_due_events()
                if e.get("kind") == KIND_UNANSWERED]
    finally:
        ev.reset_instance_context(token)


def test_unanswered_withdraw_takes_back_an_unseen_reminder(bus):
    """收回：本端回话后，那条还没被看走的提醒从队列里消失——不会再把她叫醒
    一次说「连续 5 条未回复」。"""
    eid = emit_unanswered_reminder(_UA_IID, unanswered=5)
    assert _due_reminder_ids() == [eid]
    assert withdraw_unanswered_reminder(_UA_IID, eid, reason="本端已发出消息") is True
    assert _due_reminder_ids() == []


def test_unanswered_withdraw_is_idempotent_and_tolerates_unknown_ids(bus):
    """已被看走 / 不存在的 id → 无事可做，回 False，不抛。"""
    eid = emit_unanswered_reminder(_UA_IID, unanswered=5)
    assert withdraw_unanswered_reminder(_UA_IID, eid) is True
    assert withdraw_unanswered_reminder(_UA_IID, eid) is False       # 已收回过
    assert withdraw_unanswered_reminder(_UA_IID, 987654) is False    # 不存在


def test_unanswered_withdraw_never_consumes_another_kind(bus):
    """只认自己的类型：别的事件哪怕 id 对上了也不动。"""
    from domain.lifecycle import events as ev

    token = ev.set_instance_context(_UA_IID)
    try:
        eid = ev.emit_event("tool_result", {
            "job_id": "tj_x", "tool": "terminal", "tool_call_id": "c1",
            "status": "ok", "started_at": 1.0, "duration_s": 1,
            "arguments": "a", "result": "r"})
        assert eid > 0
    finally:
        ev.reset_instance_context(token)
    assert withdraw_unanswered_reminder(_UA_IID, eid) is False


def test_unanswered_withdraw_never_raises():
    """收回失败只回 False——它挂在归零口上，不许把归零带崩。"""
    with patch("domain.lifecycle.events.peek_unconsumed_event",
               side_effect=RuntimeError("db locked")):
        assert withdraw_unanswered_reminder("iid-x", 5) is False
