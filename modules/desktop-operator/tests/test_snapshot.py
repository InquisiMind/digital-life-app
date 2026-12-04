"""微信界面的解析：标题怎么拆、布局、会话行、消息、输入状态。例子都来自真机上看到的标题形态。"""

from __future__ import annotations

import pytest

from perception_helpers import FakeAX, draw_wechat_window, make_frame, make_target, wechat_tree
from wechat_perception.apps.wechat import snapshot
from wechat_perception.types import READY


@pytest.mark.parametrize(
    "title, expected",
    [
        ("群甲\n在吗\n12:34\n消息免打扰", dict(name="群甲", preview="在吗", time_text="12:34", flags=("消息免打扰",))),
        ("张三\n好的\n昨天", dict(name="张三", preview="好的", time_text="昨天", flags=())),
        ("群甲\n[15条]\n12:34\n消息免打扰", dict(name="群甲", preview="", time_text="12:34", unread=15, unread_text="[15条]")),
        ("群甲\n[18条] 高冷: [视频]\n12:34\n消息免打扰", dict(name="群甲", preview="高冷: [视频]", unread=18)),
        ("李四\n[1条]\n[抱拳][抱拳][抱拳]\n星期三", dict(name="李四", preview="[抱拳][抱拳][抱拳]", time_text="星期三", unread=1, flags=())),
        ("王五\n[红包] 恭喜发财¥99.99\n12:34", dict(name="王五", preview="[红包] 恭喜发财¥99.99", unread=None)),
        ("群甲\n[15条]\n[18条] 后面的照样是内容\n12:34", dict(name="群甲", preview="[18条] 后面的照样是内容", unread=15)),
        ("群甲\n[99+条] 预览\n2024年1月1日", dict(name="群甲", preview="预览", time_text="2024年1月1日", unread=99, unread_text="[99+条]")),
        ("赵六\n请问怎么设置免打扰\n12:34", dict(name="赵六", preview="请问怎么设置免打扰", flags=())),
        ("群甲\n[1条] 第一行\n第二行\n第三行\n12:34\n消息免打扰", dict(preview="第一行\n第二行\n第三行", unread=1)),
        ("群乙\n置顶\n早安\n周一\n已置顶", dict(name="群乙", preview="早安", time_text="周一", flags=("置顶", "已置顶"))),
        ("", dict(name="", preview="", time_text="", flags=(), unread=None)),
        (None, dict(name="", preview="", time_text="", flags=(), unread=None)),
    ],
)
def test_parse_session_title(title, expected) -> None:
    parts = snapshot.parse_session_title(title)
    for key, value in expected.items():
        assert getattr(parts, key) == value, key
    assert parts.unread is None or parts.unread_text.startswith("[")


@pytest.mark.parametrize(
    "text, is_time",
    [("12:34", True), ("9:05", True), ("23:59", True), ("昨天", True), ("前天", True), ("星期三", True), ("周日", True),
     ("12月31日", True), ("2024年1月1日", True), ("25:00", False), ("12:60", False), ("周", False), ("在吗", False), ("", False)],
)
def test_is_time_text(text, is_time) -> None:
    assert snapshot.is_time_text(text) is is_time


def test_chat_name_normalization() -> None:
    assert snapshot.normalize_chat_name(" 项目群 (12)") == "项目群"
    assert snapshot.normalize_chat_name("项目群（12）") == "项目群"
    assert snapshot.normalize_chat_name(None) == ""
    assert snapshot.chat_name_matches("项目群（12）", "项目群")
    assert snapshot.chat_name_matches("张三", "张三")
    assert not snapshot.chat_name_matches("张三", "张四")
    assert not snapshot.chat_name_matches(None, "张三")


def test_badge_slot_is_measured_in_row_heights_and_reaches_above_the_row() -> None:
    left, top, right, bottom = snapshot.badge_slot(130)
    assert (left, top, right, bottom) == (59, -28, 119, 52)  # 点：x 30~60，y -14~26


# ---- 用假的微信界面读一遍 ---------------------------------------------------------------


def read_with_frame():
    root, named = wechat_tree()
    frame = make_frame(draw_wechat_window(), make_target(1000, 825))
    return FakeAX(root, focused=named["input_field"]), named, frame


def test_read_layout_matches_the_tree() -> None:
    ax, named, _ = read_with_frame()
    layout = snapshot.read_layout(ax, ax.index())
    assert layout.search_bar == (96, 179, 343, 197)
    assert layout.chat_entrance == (0, 264, 60, 300)
    assert layout.input_area == (417, 850, 960, 929)
    assert layout.chat_main == (397, 212, 1000, 841)
    assert layout.session_list == (60, 212, 397, 981)
    assert layout.header == (397, 167, 1000, 212)  # 标题文字上方留 10 点
    assert layout.chat_name == "张三"
    assert layout.session_rows == [(60, 201, 397, 266), (60, 266, 397, 331), (60, 331, 397, 396)]
    assert layout.state == READY


def test_read_layout_state_when_nothing_is_open() -> None:
    root, _ = wechat_tree()
    root.children = [child for child in root.children if child.identifier not in ("chat_input_field", "chat_message_list", "current_chat_name_label")]
    ax = FakeAX(root)
    layout = snapshot.read_layout(ax, ax.index())
    assert layout.state == "inactive"


def test_read_session_rows_with_and_without_a_frame() -> None:
    ax, _, frame = read_with_frame()
    idx = ax.index()
    rows = snapshot.read_session_rows(ax, idx, frame)
    assert [row.name for row in rows] == ["群甲", "张三", "李四"]
    assert [row.unread for row in rows] == [3, None, 1]
    assert rows[0].preview == "某人: 在吗" and rows[0].time_text == "12:34"
    assert rows[0].muted and rows[0].flags == ("消息免打扰",)
    assert rows[0].badge is not None and rows[0].badge.present
    assert rows[1].badge is not None and not rows[1].badge.present
    assert rows[2].badge is not None and not rows[2].badge.present  # 有条数，没画圆点
    assert all(row.badge is None for row in snapshot.read_session_rows(ax, idx, None))


def test_session_row_cut_off_on_the_left_is_not_checked_for_a_dot() -> None:
    """圆点的位置按行的左上角算。行的左边被窗口边缘截掉时截图里没有这个原点，不查。"""
    ax, named, _ = read_with_frame()
    named["row_c"].frame = (-30, 331, 307, 396)
    rows = snapshot.read_session_rows(ax, ax.index(), read_with_frame()[2])
    assert rows[2].badge is None
    named["row_c"].frame = (60, 950, 397, 1015)  # 只是底下伸出窗口：圆点那一角还在，照常查
    rows = snapshot.read_session_rows(ax, ax.index(), read_with_frame()[2])
    assert rows[2].badge is not None and not rows[2].badge.present


def test_read_messages_keeps_only_what_is_visible() -> None:
    ax, _, frame = read_with_frame()
    messages = snapshot.read_messages(ax, ax.index(), frame, chat_name="张三")
    assert [m.text for m in messages] == [
        "被标题栏挡了一半", "12:30", "在吗", "好的", "你已添加了张三，现在可以开始聊天了", None,
    ]
    clipped, time_row, from_them, from_me, system, media = messages

    assert clipped.role == "left" and clipped.clipped
    assert time_row.is_time_marker and time_row.kind == "time"
    assert from_them.role == "left" and from_them.role_source == "pixel" and from_them.time_text == "12:30"
    assert from_me.role == "right" and from_me.time_text is None and from_me.kind == "text"
    assert system.role is None and system.kind == "system" and not system.is_time_marker
    assert media.role == "right" and media.kind == "media" and media.time_text is None
    assert all(m.chat == "张三" for m in messages)
    assert not from_them.clipped and from_me.role_confidence == 1.0


def test_read_messages_without_a_frame_still_gives_text_but_no_side() -> None:
    ax, _, _ = read_with_frame()
    messages = snapshot.read_messages(ax, ax.index(), None)
    assert [m.text for m in messages if m.kind in ("time", "system")] == ["12:30", "你已添加了张三，现在可以开始聊天了"]
    assert len(messages) == 6 and not any(m.clipped for m in messages[1:]) and messages[0].clipped
    assert all(m.role_source == "" for m in messages)
    assert len(messages) == 6


def test_a_row_barely_visible_is_not_judged() -> None:
    ax, named, frame = read_with_frame()
    named["clipped"].frame = (397, 200, 1000, 225)  # 只露出 13 点
    messages = snapshot.read_messages(ax, ax.index(), frame)
    assert messages[0].role is None and messages[0].clipped


def test_read_input_state() -> None:
    ax, named, _ = read_with_frame()
    state = snapshot.read_input_state(ax, ax.index())
    assert state == snapshot.InputState(
        chat_name="张三", value="", send_enabled=False, input_focused=True, search_focused=False
    )
    ax.focused = None
    assert snapshot.read_input_state(ax, ax.index()).input_focused is None
