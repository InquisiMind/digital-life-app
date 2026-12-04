"""位置合法性校验：规则都相对窗口，用真机上的框做例子。"""

from __future__ import annotations

from wechat_perception import validate
from wechat_perception.types import Layout

WINDOW = (0.0, 160.0, 1634.0, 985.0)


def test_measured_boxes_all_pass() -> None:
    search_bar = (96, 179, 343, 197)
    entrance = (0, 264, 60, 300)
    input_area = (417, 850, 1614, 929)
    header = (397, 167, 1630, 212)
    assert validate.is_valid_search_bar(search_bar, WINDOW)
    assert validate.is_valid_chat_entrance(entrance, WINDOW)
    assert validate.is_valid_input_area(input_area, WINDOW)
    assert validate.is_valid_header(header, input_area, WINDOW)


def test_search_bar_rules() -> None:
    assert not validate.is_valid_search_bar((96, 400, 343, 418), WINDOW)  # 太靠下
    assert not validate.is_valid_search_bar((96, 179, 1200, 197), WINDOW)  # 太靠右
    assert not validate.is_valid_search_bar((96, 179, 343, 400), WINDOW)  # 太高
    assert not validate.is_valid_search_bar((96, 179, 120, 197), WINDOW)  # 太窄


def test_chat_entrance_rules() -> None:
    assert not validate.is_valid_chat_entrance((600, 264, 660, 300), WINDOW)  # 不在左侧导航区
    assert not validate.is_valid_chat_entrance((600, 500, 660, 536), WINDOW)  # 太靠下
    assert not validate.is_valid_chat_entrance((0, 264, 3, 267), WINDOW)  # 小得不像按钮


def test_chat_entrance_point_must_be_in_left_navigation_area() -> None:
    assert validate.is_valid_chat_entrance_point((30, 282), WINDOW)
    assert not validate.is_valid_chat_entrance_point((700, 282), WINDOW)
    assert not validate.is_valid_chat_entrance_point((30, 700), WINDOW)


def test_input_area_rules() -> None:
    assert not validate.is_valid_input_area((100, 850, 1614, 929), WINDOW)  # 左缘太靠左
    assert not validate.is_valid_input_area((417, 850, 1614, 890), WINDOW)  # 太矮
    assert not validate.is_valid_input_area((417, 600, 1614, 679), WINDOW)  # 不在底部


def test_header_rules() -> None:
    input_area = (417, 850, 1614, 929)
    assert not validate.is_valid_header((397, 150, 1630, 195), input_area, WINDOW)  # 顶到窗口外
    assert not validate.is_valid_header((397, 500, 1630, 545), input_area, WINDOW)  # 太靠下
    assert not validate.is_valid_header((397, 167, 1630, 845), input_area, WINDOW)  # 和输入区之间没有聊天主区
    assert validate.is_valid_header((397, 167, 1630, 212), None, WINDOW)


def test_layout_problems_lists_only_what_failed() -> None:
    layout = Layout(search_bar=(96, 179, 343, 197), chat_entrance=(0, 264, 60, 300))
    assert validate.layout_problems(layout, WINDOW) == []
    layout.search_bar = (96, 400, 343, 418)
    layout.input_area = (417, 850, 1614, 890)
    assert validate.layout_problems(layout, WINDOW) == ["search_bar", "input_area"]


def test_missing_names_what_was_not_detected() -> None:
    layout = Layout(search_bar=(96, 179, 343, 197))
    names = ("searchBar", "chatEntrance", "messageInput", "header", "chatMain")
    assert validate.missing(layout, names) == ["chatEntrance", "messageInput", "header", "chatMain"]
