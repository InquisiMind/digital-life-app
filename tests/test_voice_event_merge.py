"""语音事件合批（perception_signal accumulate 防抖）测试。

2026-10-30 zhp 需求：模型思考期间连续到来的语音句（事件 2、3……）应合并进
同一条事件一次注入，而不是一句一个事件逐条 midsession 注入。

2026-11-18 退役（8s 窗口让每句话干等到窗口到期）→ 2026-12-23 zhp「在队列已有的
情况下合并为一条」重新打开，但去掉延后：只并进队列里还没被取走的同类事件，
取走了就各成一条、照常即时唤醒（配置 storm_defer: false）。文件末尾四条
是 12-23 的真实配置行为；上面的机制测试仍把窗口钉在 8s。

机制 = 复用既有防抖合并（``_apply_debounce``，按 event_types.yaml 逐事件配置）：
perception_signal 开 ``debounce_window_s: 8`` + ``merge_policy: accumulate``。
窗口由消费闸门自然封口——事件被消费后合并链断开。

语义锚点：
- 窗口内第二条语音句 → 合并进同一条事件（_merged_texts 逐条带 at 时间）
- 事件被消费后再来一句 → 新事件（消费即封口）
- 唤醒模板 {_merged_texts_block} 渲染出合并的逐条内容（含时间标注）
- 消费竞态守卫：UPDATE 只打未消费行（rowcount=0 → 让位给新 INSERT）
"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

import pytest


def _make_env(instance_id: str) -> tuple[str, Path]:
    tmp = tempfile.mkdtemp()
    db_path = Path(tmp) / "state.db"
    os.environ["DIGITAL_LIFE_INSTANCE_ID"] = instance_id
    os.environ["DIGITAL_LIFE_RUNTIME_HOME"] = tmp

    from domain.lifecycle.affairs.runtime import configure_runtime_hooks, init_db

    configure_runtime_hooks(db_path=db_path)
    init_db()
    return tmp, db_path


def _cleanup(tmp: str) -> None:
    shutil.rmtree(tmp, ignore_errors=True)
    os.environ.pop("DIGITAL_LIFE_INSTANCE_ID", None)
    os.environ.pop("DIGITAL_LIFE_RUNTIME_HOME", None)


@pytest.fixture()
def voice_env(monkeypatch):
    tmp, db_path = _make_env("test-voice-merge")
    # 2026-11-18 zhp 拍板：perception_signal 合批退役（0/latest，连续句合并
    # 交给 mid-session 注入）——2026-12-23 又按「只并队列里已有的、不延后」
    # 打开（配置 120s/accumulate/storm_defer:false，见文件末尾）。防抖合并机制
    # 本身仍是通用能力（其他事件仍在用，如 perception 45s 档）——上面的机制
    # 测试锁机制，_apply_debounce 每次经 resolve_event_config 读配置层，这里
    # 把该解析钉回 8s/accumulate。
    import domain.lifecycle.event_registry as ER

    _orig = ER.resolve_event_config

    def _pinned(kind):
        cfg = _orig(kind)
        if kind == "perception_signal":
            cfg = dict(cfg) if isinstance(cfg, dict) else cfg
            cfg["debounce_window_s"] = (8, 8)
            cfg["merge_policy"] = "accumulate"
        return cfg

    monkeypatch.setattr(ER, "resolve_event_config", _pinned)
    yield db_path
    _cleanup(tmp)


def _ctx(instance_id: str):
    from domain.lifecycle.events import set_instance_context

    return set_instance_context(instance_id)


def _reset(token) -> None:
    from domain.lifecycle.events import reset_instance_context

    reset_instance_context(token)


def _voice_payload(text: str, at: str = "2026-10-30T11:00:00+08:00") -> dict:
    return {
        "source": "voice_session",
        "summary": text,
        "transcript": text,
        "ok": True,
        "reply_channel": "voice",
        "at": at,
    }


def test_voice_events_merge_into_one(voice_env):
    """窗口内第二句合并进同一事件：_merged_texts 逐条带时间，主字段留最新。"""
    from domain.lifecycle.events import emit_event, peek_unconsumed_event

    token = _ctx("test-voice-merge")
    try:
        eid1 = emit_event("perception_signal", payload=_voice_payload("你好", "2026-10-30T11:00:01+08:00"))
        assert eid1  # 订阅闸放行（测试实例走默认全订阅）

        eid2 = emit_event("perception_signal", payload=_voice_payload("你在么", "2026-10-30T11:00:05+08:00"))
        assert eid2 == eid1, "窗口内第二句应合并进同一条事件"

        ev = peek_unconsumed_event(eid1)
        assert ev is not None
        payload = ev["payload"]
        assert payload["_merged_count"] == 2
        assert payload["transcript"] == "你在么", "主字段保留最新一条"
        assert payload["at"] == "2026-10-30T11:00:05+08:00"
        texts = payload["_merged_texts"]
        assert [t["text"] for t in texts] == ["你好", "你在么"]
        assert all(not t.get("sender") for t in texts), "语音无 sender，条目不带发话者"
        assert texts[0]["at"] == "2026-10-30T11:00:01+08:00"
        assert texts[1]["at"] == "2026-10-30T11:00:05+08:00"

        # 第三句继续并进同一链（created_at 滚动刷新，链不断）
        eid3 = emit_event("perception_signal", payload=_voice_payload("今天怎么样", "2026-10-30T11:00:09+08:00"))
        assert eid3 == eid1
        payload3 = peek_unconsumed_event(eid1)["payload"]
        assert payload3["_merged_count"] == 3
        assert [t["text"] for t in payload3["_merged_texts"]] == ["你好", "你在么", "今天怎么样"]
    finally:
        _reset(token)


def test_consumed_event_breaks_merge_chain(voice_env):
    """消费即封口：事件被模型接走（consume）后再来一句 → 全新事件。"""
    from domain.lifecycle.events import consume_event, emit_event, peek_unconsumed_event

    token = _ctx("test-voice-merge")
    try:
        eid1 = emit_event("perception_signal", payload=_voice_payload("你好"))
        consume_event(eid1)

        eid2 = emit_event("perception_signal", payload=_voice_payload("下一轮的这句是新事件"))
        assert eid2 != eid1, "已消费目标不可再作合并宿主"

        payload2 = peek_unconsumed_event(eid2)["payload"]
        assert "_merged_texts" not in payload2
        assert payload2["transcript"] == "下一轮的这句是新事件"
    finally:
        _reset(token)


def test_merged_block_rendered_in_wake_prompt(voice_env):
    """唤醒模板 {_merged_texts_block}：合并的逐句内容 + 逐条时间标注可见。"""
    from domain.lifecycle.events import emit_event, peek_unconsumed_event
    from domain.lifecycle.heartbeat import render_event_facts

    token = _ctx("test-voice-merge")
    try:
        eid = emit_event("perception_signal", payload=_voice_payload("你好", "2026-10-30T11:00:01+08:00"))
        emit_event("perception_signal", payload=_voice_payload("今天怎么样", "2026-10-30T11:00:09+08:00"))

        ev = peek_unconsumed_event(eid)
        rendered = render_event_facts("perception_signal", [ev])
        assert "今天怎么样" in rendered, "主行 = 最新一条"
        assert "之前合并的 1 条消息" in rendered
        assert "你好" in rendered, "合并历史里的旧句也要可见"
        assert "11:00:01" in rendered, "逐条时间标注（zhp：合并行要有 xx时间）"
        assert "？：" not in rendered and "?:" not in rendered, "语音无 sender，行首不应有发话者前缀"
    finally:
        _reset(token)


def test_group_message_merge_still_has_sender(voice_env):
    """群消息 accumulate 回归：sender 正常入档、带前缀渲染（不被语音改动破坏）。"""
    from domain.lifecycle.events import emit_event, peek_unconsumed_event
    from domain.lifecycle.heartbeat import render_event_facts

    token = _ctx("test-voice-merge")
    try:
        eid = emit_event("group_message", payload={
            "text": "第一条", "sender_name": "合伙人", "chat_id": "oc_test",
            "at": "2026-10-30T11:00:01+08:00",
        })
        emit_event("group_message", payload={
            "text": "第二条", "sender_name": "质控", "chat_id": "oc_test",
            "at": "2026-10-30T11:00:03+08:00",
        })
        payload = peek_unconsumed_event(eid)["payload"]
        assert payload["_merged_count"] == 2
        senders = [t.get("sender") for t in payload["_merged_texts"]]
        assert senders == ["合伙人", "质控"]

        rendered = render_event_facts("group_message", [peek_unconsumed_event(eid)])
        assert "合伙人：第一条" in rendered
        assert "质控：第二条" in rendered
    finally:
        _reset(token)


# ── 2026-12-23 zhp「同类事件未合并……在队列已有的情况下，将事件队列中不同
# 语音消息合并为一条」：只并队里还没被取走的，绝不延后 ─────────────────────
# 真机事实：11-18 退役后每句各成一条；当天 27 条逐条消费、两条合并路径
# （中途注入合批 / 抢占取消时合并）一次都没触发——她空着时每条落表当秒就被
# 取走。所以合并要落在事件落表这一步：队列里已有没被取走的同类事件就并进去。


@pytest.fixture()
def voice_env_real(monkeypatch):
    """真实配置下的语音事件环境（不钉窗口）：配置自带 120s / accumulate / 不延后。"""
    tmp, db_path = _make_env("test-voice-merge-real")
    yield db_path
    _cleanup(tmp)


def _voice(text: str, at: str, speaker: str | None = None) -> dict:
    p = _voice_payload(text, at)
    if speaker:
        p["speaker_label"] = speaker
        p["speaker"] = speaker
    return p


def test_real_config_folds_into_pending_then_starts_fresh(voice_env_real):
    """上一句还没被取走 → 新句并进同一条（逐句带时间、主行是最新一句）；
    取走了 → 新句自成一条。全程没有等待：并进去的不叫醒也不延后，新开的照常。"""
    from domain.lifecycle.event_registry import get_event_type
    from domain.lifecycle.events import consume_event, emit_event, peek_unconsumed_event

    et = get_event_type("perception_signal")
    assert (et.debounce_window_s, et.merge_policy, et.storm_defer) == ((120, 120), "accumulate", False)

    token = _ctx("test-voice-merge-real")
    try:
        eid1 = emit_event("perception_signal", payload=_voice("第一句", "2026-12-23T11:00:01+08:00", "浩普"))
        assert eid1
        eid2 = emit_event("perception_signal", payload=_voice("第二句", "2026-12-23T11:00:05+08:00", "浩普"))
        assert eid2 == eid1, "队列里已有没被取走的语音事件：并进去"
        p = peek_unconsumed_event(eid1)["payload"]
        assert p["_merged_count"] == 2
        assert [t["text"] for t in p["_merged_texts"]] == ["第一句", "第二句"]
        assert p["transcript"] == "第二句" and p["at"] == "2026-12-23T11:00:05+08:00"

        consume_event(eid1)
        eid3 = emit_event("perception_signal", payload=_voice("她取走上一句之后才来的", "2026-12-23T11:00:09+08:00", "浩普"))
        assert eid3 != eid1, "已取走 = 队列里没有了：新句自成一条"
        p3 = peek_unconsumed_event(eid3)["payload"]
        assert "_merged_texts" not in p3
    finally:
        _reset(token)


def test_merged_voice_label_follows_the_newest_sentence(voice_env_real):
    """主行是最新一句，「谁说的」也跟着最新一句——不能正文换了、名字还是第一句的。"""
    from domain.lifecycle.events import emit_event, peek_unconsumed_event

    token = _ctx("test-voice-merge-real")
    try:
        eid = emit_event("perception_signal", payload=_voice("第一句", "2026-12-23T11:00:01+08:00", "浩普"))
        assert emit_event("perception_signal", payload=_voice(
            "第二句", "2026-12-23T11:00:03+08:00", "其他说话人")) == eid
        p = peek_unconsumed_event(eid)["payload"]
        assert p["transcript"] == "第二句"
        assert p["speaker_label"] == "其他说话人" and p["speaker"] == "其他说话人"
    finally:
        _reset(token)


def test_voice_is_never_storm_deferred(voice_env_real, monkeypatch):
    """storm_defer=false：同 kind 刚消费过一醒，新到的单条语音也不延后攒批
    （11-18 退役的正是「每句话干等窗口到期」）。把开关拨回缺省，同样的条件
    就会判「延后」——证明是这个开关在管，不是别的路径碰巧没走。"""
    from domain.lifecycle import event_registry as ER
    from domain.lifecycle import events as E

    token = _ctx("test-voice-merge-real")
    try:
        eid = E.emit_event("perception_signal", payload=_voice("刚被取走的一句", "2026-12-23T11:00:01+08:00"))
        E.consume_event(eid)
        chan = E._get_instance_channel()
        assert E._storm_should_defer({"kind": "perception_signal"}, chan) is False

        _orig = ER.resolve_event_config
        monkeypatch.setattr(ER, "resolve_event_config", lambda k: {**_orig(k), "storm_defer": True})
        assert E._storm_should_defer({"kind": "perception_signal"}, chan) is True
    finally:
        _reset(token)


def test_environment_voice_merges_the_same_way(voice_env_real):
    """普通道（voice_note，不打断手头工作、几句常一起在队列里等）同款：并成一条。"""
    from domain.lifecycle import events as E

    token = _ctx("test-voice-merge-real")
    try:
        eid = E.emit_event("voice_note", payload={"source": "voice_session", "transcript": "旁人的第一句",
                                                  "summary": "旁人的第一句", "at": "2026-12-23T11:00:01+08:00"})
        assert eid
        assert E.emit_event("voice_note", payload={"source": "voice_session", "transcript": "旁人的第二句",
                                                   "summary": "旁人的第二句", "at": "2026-12-23T11:00:04+08:00"}) == eid
        assert E.peek_unconsumed_event(eid)["payload"]["_merged_count"] == 2
    finally:
        _reset(token)
