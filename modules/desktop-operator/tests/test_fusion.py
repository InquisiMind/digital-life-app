"""融合服务：用假的微信界面和假的截图，把对外的每个接口走一遍。不碰 macOS 框架。"""

from __future__ import annotations

import pytest

from perception_helpers import (
    FakeAX,
    FakeFrameSource,
    FakeOCR,
    WINDOW,
    draw_wechat_window,
    make_frame,
    make_target,
    wechat_tree,
)
from wechat_perception import fusion
from wechat_perception.errors import FrameError
from wechat_perception.trace import MemoryTrace
from wechat_perception.types import LEFT, RIGHT


def build(*, with_frame: bool = True, ocr: FakeOCR | None = None, locked: bool = False):
    root, named = wechat_tree()
    target = make_target(WINDOW[2] - WINDOW[0], WINDOW[3] - WINDOW[1])
    frame = make_frame(draw_wechat_window(), target)
    frames = FakeFrameSource(frame) if with_frame else FakeFrameSource(raise_with=FrameError("没有录屏权限"))
    trace = MemoryTrace()
    # 锁屏状态由测试指定，不看跑测试的那台机器现在锁没锁
    perceiver = fusion.Perceiver(
        target=target, frames=frames, ax=FakeAX(root, focused=named["input_field"]),
        ocr=ocr if ocr is not None else FakeOCR(["张三"]), trace=trace, refresher=lambda t: t,
        screen_locked=lambda: locked,
    )
    return perceiver, named, frame, trace


def test_a_locked_screen_fails_every_call_with_one_clear_reason() -> None:
    perceiver, _, _, trace = build(locked=True)
    for result in (perceiver.read_chat(), perceiver.sessions(),
                   perceiver.input_state(), perceiver.verify_chat("张三")):
        assert not result.ok and result.source == "host" and result.data is None
        assert result.error == fusion.SCREEN_LOCKED
    assert perceiver.frames.captures == 0  # 锁屏时连截图都不用截
    assert all(event["error"] == fusion.SCREEN_LOCKED for event in trace.events)


def test_sessions() -> None:
    perceiver, named, _, _ = build()
    sessions = perceiver.sessions()
    assert sessions.ok and [row.unread for row in sessions.data] == [3, None, 1]
    assert "pixel:red_badge" in sessions.fallbacks


def test_read_chat_gets_sides_from_pixels_and_text_from_the_tree() -> None:
    perceiver, _, _, _ = build()
    result = perceiver.read_chat()
    assert result.ok and result.source == "ax" and "pixel:bubble_side" in result.fallbacks
    data = result.data
    assert data.chat_name == "张三"
    assert [(m.role, m.kind) for m in data.messages if not m.is_time_marker] == [
        (LEFT, "text"), (LEFT, "text"), (RIGHT, "text"), (None, "system"), (RIGHT, "media"),
    ]
    assert data.last_role == RIGHT  # 最后一条是媒体消息：没有文字，但按露出来的头像和绿气泡判在我方
    assert [m.text for m in data.messages if m.text] == ["被标题栏挡了一半", "12:30", "在吗", "好的", "你已添加了张三，现在可以开始聊天了"]
    assert result.detail == {"messages": 5, "role_unknown": 1, "source": "ax"}
    assert result.confidence == pytest.approx(0.85)
    assert data.fingerprint


def test_last_role_is_right_when_my_message_is_the_latest() -> None:
    perceiver, named, _, _ = build()
    named["messages"].children = named["messages"].children[:5]
    result = perceiver.read_chat()
    assert result.data.last_role == RIGHT and result.confidence == 1.0


def test_read_chat_limit_keeps_the_tail_with_its_time_marker() -> None:
    perceiver, named, _, _ = build()
    named["messages"].children = named["messages"].children[:5]
    assert [m.text for m in perceiver.read_chat(limit=1).data.messages] == ["好的"]
    assert [m.text for m in perceiver.read_chat(limit=2).data.messages] == ["在吗", "好的"]
    assert [m.text for m in perceiver.read_chat(limit=9).data.messages] == ["被标题栏挡了一半", "12:30", "在吗", "好的"]
    assert perceiver.read_chat(limit=0).data.messages == []


def test_read_chat_without_pixels_never_captures_and_leaves_sides_unknown() -> None:
    """常驻进程要这样调：这台机器上它只要截过一次图，别的进程每次截图都要卡 30 秒。"""
    perceiver, _, _, _ = build()
    result = perceiver.read_chat(pixels=False)
    assert result.ok and perceiver.frames.captures == 0 and result.fallbacks == [] and result.frame_id == ""
    assert [m.role for m in result.data.messages if not m.is_time_marker] == [None] * 5
    assert [m.text for m in result.data.messages if m.text and not m.is_time_marker] == ["被标题栏挡了一半", "在吗", "好的", "你已添加了张三，现在可以开始聊天了"]
    assert result.data.fingerprint and result.detail == {"messages": 5, "role_unknown": 5, "source": "ax"}
    assert perceiver.read_chat().data.last_role == RIGHT and perceiver.frames.captures == 1  # 默认还是截图判左右


def test_fingerprint_ignores_text_but_not_layout() -> None:
    perceiver, named, _, _ = build()
    first = perceiver.read_chat().data.fingerprint
    assert perceiver.read_chat().data.fingerprint == first
    named["from_me"].title = "改了一个字"
    assert perceiver.read_chat().data.fingerprint == first
    named["from_me"].frame = (397, 335, 1000, 400)
    assert perceiver.read_chat().data.fingerprint != first


def test_read_chat_without_a_screenshot_has_no_sides() -> None:
    perceiver, _, _, _ = build(with_frame=False)
    result = perceiver.read_chat()
    assert result.ok and all(m.role is None for m in result.data.messages)
    assert result.fallbacks == [] and result.data.last_role is None


def test_verify_chat_compares_the_title() -> None:
    perceiver, _, _, _ = build()
    assert perceiver.verify_chat("张三").data.value is True
    assert perceiver.verify_chat("李四").data.value is False
    assert perceiver.verify_chat("张三").source == "ax" and perceiver.verify_chat("张三").confidence == 0.98


def test_input_state() -> None:
    perceiver, _, _, _ = build()
    state = perceiver.input_state().data
    assert state.chat_name == "张三" and state.send_enabled is False and state.input_focused is True


def test_ocr_reads_a_region() -> None:
    perceiver, _, _, _ = build(ocr=FakeOCR(["张三"]))
    result = perceiver.ocr(region=(397, 167, 1000, 212))
    assert result.ok and result.data == "张三" and result.source == "ocr" and result.confidence == 1.0
    assert perceiver.ocr(region=(5000, 5000, 5100, 5100)).ok is False


def test_perception_errors_become_failed_results() -> None:
    perceiver, _, _, _ = build(with_frame=False)
    result = perceiver.ocr(region=(397, 167, 1000, 212))
    assert not result.ok and "没有录屏权限" in result.error
    assert perceiver.trace.events[-1]["ok"] is False  # type: ignore[attr-defined]


def test_every_call_is_traced() -> None:
    perceiver, _, _, trace = build()
    perceiver.sessions()
    perceiver.read_chat()
    assert [event["op"] for event in trace.events] == ["sessions", "read_chat"]
    assert all("elapsed_ms" in event and "frame_id" in event for event in trace.events)
