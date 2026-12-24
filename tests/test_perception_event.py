"""perception_signal 事件类型注册与 emit 集成测试（spec FR-013）。

验证：
  - perception_signal 在 event_registry 注册成功
  - emit_event("perception_signal", ...) 不报 ValueError
  - emit 后事件进队列、可 pop
"""
from __future__ import annotations

from domain.lifecycle import events as ev
from domain.lifecycle.event_registry import get_event_type, validate_event_type


def test_perception_signal_registered():
    """perception_signal 已在 event_types.yaml 注册。

    2026-10-28 语音会话改造；2026-11-05 单机版文案 display_name=语音消息；
    2026-10-30 语音合批：accumulate 防抖窗口 8s（模型思考期连续语音句
    合并进同一条事件，见 tests/test_voice_event_merge.py）。
    """
    assert validate_event_type("perception_signal", raise_on_unknown=True) is True
    et = get_event_type("perception_signal")
    assert et is not None
    assert et.display_name == "语音消息"
    assert et.priority == 10
    assert et.consumption_policy == "on_trigger"
    # 2026-10-30 语音合批 8s 窗口 → 2026-11-18 zhp 退役（窗口把每句话轮唤醒
    # 拖到窗口到期，与「每说一句就回应」冲突）→ 2026-12-23 zhp「在队列已有的
    # 情况下合并为一条」：窗口只用来并进队列里还没被取走的同类事件（取走了
    # 就各成一条、照常即时唤醒），storm_defer=false = 绝不为了攒批延后叫醒
    # ——11-18 退役的正是那个「干等窗口」。见 tests/test_voice_event_merge.py。
    assert et.debounce_window_s == (120, 120)  # registry 解析为 (min, max) 元组
    assert et.merge_policy == "accumulate"
    assert et.storm_defer is False
    # 环境语音（普通道）同款：不打断手头工作、几句常一起在队列里等
    vn = get_event_type("voice_note")
    assert vn is not None and vn.debounce_window_s == (120, 120)
    assert vn.merge_policy == "accumulate" and vn.storm_defer is False
    # allowed_tools 应含回看工具
    assert "sense_media" in et.allowed_tools
    assert "send_message" in et.allowed_tools
    # get_latest_input 已退役（2026-11-02 zhp）；静默期三工具替代
    assert "get_latest_input" not in et.allowed_tools
    assert "set_silent_period" in et.allowed_tools


def test_emit_perception_signal_does_not_raise(monkeypatch):
    """emit perception_signal 不应因 kind 未注册而 raise。"""
    # 避免 _wake_or_inject 真的去查 affair（测试环境无完整生命周期）
    monkeypatch.setattr(ev, "_wake_or_inject", lambda eid: None)
    # 设实例上下文，避免 "instance:zero" warning
    tok = ev.set_instance_context("test-perception-emit")
    try:
        eid = ev.emit_event("perception_signal", {
            "source": "hotkey_screen",
            "summary": "测试画面",
            "details": {"k": "v"},
            "media_path": "/tmp/x.png",
        })
        assert isinstance(eid, int)
        assert eid > 0
    finally:
        ev.reset_instance_context(tok)


def test_emit_perception_signal_unregistered_kind_raises(monkeypatch):
    """未注册的 kind 应 raise ValueError（对比：perception_signal 不会）。"""
    monkeypatch.setattr(ev, "_wake_or_inject", lambda eid: None)
    import pytest

    with pytest.raises(ValueError):
        ev.emit_event("perception_typo_kind", {"x": 1})
