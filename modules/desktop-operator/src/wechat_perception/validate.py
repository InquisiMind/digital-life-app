"""位置合法性校验。

规则移植自识流：它不直接信检测结果，先过一遍几何约束。规则都写成相对窗口的比例，所以无障碍树、像素、视觉模型三种
来源的结果都过同一套校验。来源是无障碍树时，校验不过通常意味着选择器指错了元素，或窗口处于没见过的布局。
"""

from __future__ import annotations

from wechat_perception.geometry import relative
from wechat_perception.types import Box, Layout, Point

RULES = {
    "search_bar": "上缘不超过窗高 25%，右缘不超过窗宽 65%，宽不小于窗高 8%，高不超过窗高 20%",
    "chat_entrance": "右缘不超过窗宽 30%，上缘不超过窗高 50%，宽高都不小于 8 像素",
    "input_area": "左缘不小于窗宽 15%，上缘不小于窗高 35%，右缘不小于窗宽 55%，下缘不小于窗高 75%，"
                  "宽不小于窗宽 25%，高不小于窗高 8%",
    "header": "上缘在窗高 2‰ 到 350‰ 之间，底边离输入区上缘至少 100‰",
}


def is_valid_search_bar(box: Box, window: Box) -> bool:
    _, top, right, _ = relative(box, window)
    width, height = box[2] - box[0], box[3] - box[1]
    win_h = window[3] - window[1]
    return top <= 0.25 and right <= 0.65 and width >= 0.08 * win_h and height <= 0.20 * win_h


def is_valid_chat_entrance(box: Box, window: Box) -> bool:
    _, top, right, _ = relative(box, window)
    width, height = box[2] - box[0], box[3] - box[1]
    return right <= 0.30 and top <= 0.50 and width >= 8 and height >= 8


def is_valid_chat_entrance_point(point: Point, window: Box) -> bool:
    """视觉模型补出来的"聊天入口"点必须落在左侧导航区。"""
    left, top, _, _ = relative((point[0], point[1], point[0], point[1]), window)
    return 0 <= left <= 0.30 and 0 <= top <= 0.50


def is_valid_input_area(box: Box, window: Box) -> bool:
    left, top, right, bottom = relative(box, window)
    width, height = box[2] - box[0], box[3] - box[1]
    win_w, win_h = window[2] - window[0], window[3] - window[1]
    return (
        left >= 0.15
        and top >= 0.35
        and right >= 0.55
        and bottom >= 0.75
        and width >= 0.25 * win_w
        and height >= 0.08 * win_h
    )


def is_valid_header(header: Box, input_area: Box | None, window: Box) -> bool:
    _, top, _, _ = relative(header, window)
    if not 0.002 < top < 0.350:
        return False
    win_h = window[3] - window[1]
    if input_area is not None:
        # 标题栏底边到输入区上缘是聊天主区，至少要留出窗高的 10%
        if (input_area[1] - header[3]) < 0.100 * win_h:
            return False
    return True


def layout_problems(layout: Layout, window: Box) -> list[str]:
    """逐项校验布局，返回不满足的项。空列表表示全部通过。没检出的项不报。"""
    problems: list[str] = []
    if layout.search_bar is not None and not is_valid_search_bar(layout.search_bar, window):
        problems.append("search_bar")
    if layout.chat_entrance is not None and not is_valid_chat_entrance(layout.chat_entrance, window):
        problems.append("chat_entrance")
    if layout.input_area is not None and not is_valid_input_area(layout.input_area, window):
        problems.append("input_area")
    if layout.header is not None and not is_valid_header(layout.header, layout.input_area, window):
        problems.append("header")
    return problems


def missing(layout: Layout, capabilities: tuple[str, ...]) -> list[str]:
    """要的能力里哪些没检出来。能力名：searchBar / chatEntrance / messageInput / header / chatMain。"""
    present = {
        "searchBar": layout.search_bar,
        "chatEntrance": layout.chat_entrance,
        "messageInput": layout.input_area,
        "header": layout.header,
        "chatMain": layout.chat_main,
    }
    return [name for name in capabilities if present.get(name) is None]
