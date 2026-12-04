"""坐标与几何工具。规范坐标见 types 模块：全局屏幕逻辑点，左上角为原点。"""

from __future__ import annotations

import random

from wechat_perception.types import Box, Point

SafeMargins = tuple[float, float, float, float]
"""(left, right, top, bottom) 四边内缩的比例，取值 0 到 1。"""

SAFE_SEARCH_INPUT: SafeMargins = (0.25, 0.42, 0.35, 0.35)
SAFE_CHAT_ENTRANCE: SafeMargins = (0.35, 0.35, 0.35, 0.35)
SAFE_MESSAGE_INPUT: SafeMargins = (0.30, 0.30, 0.40, 0.40)
SAFE_SEARCH_RESULT: SafeMargins = (0.25, 0.25, 0.25, 0.25)


def box_size(box: Box) -> tuple[float, float]:
    return (box[2] - box[0], box[3] - box[1])


def box_center(box: Box) -> Point:
    return ((box[0] + box[2]) / 2.0, (box[1] + box[3]) / 2.0)


def box_area(box: Box) -> float:
    w, h = box_size(box)
    return max(0.0, w) * max(0.0, h)


def box_contains(outer: Box, inner: Box) -> bool:
    return outer[0] <= inner[0] and outer[1] <= inner[1] and inner[2] <= outer[2] and inner[3] <= outer[3]


def box_contains_point(box: Box, point: Point) -> bool:
    return box[0] <= point[0] < box[2] and box[1] <= point[1] < box[3]


def intersect(a: Box, b: Box) -> Box | None:
    """两个框的交集；不相交时返回 None。"""
    left, top = max(a[0], b[0]), max(a[1], b[1])
    right, bottom = min(a[2], b[2]), min(a[3], b[3])
    if right <= left or bottom <= top:
        return None
    return (left, top, right, bottom)


def clamp_box(box: Box, limit: Box) -> Box | None:
    """把 box 裁进 limit 内；完全在外时返回 None。"""
    return intersect(box, limit)


def relative(box: Box, ref: Box) -> tuple[float, float, float, float]:
    """把 box 的四边换算成相对 ref 的比例 (left, top, right, bottom)。合法性校验用比例写，换窗口尺寸不用改。"""
    w = max(1e-6, ref[2] - ref[0])
    h = max(1e-6, ref[3] - ref[1])
    return ((box[0] - ref[0]) / w, (box[1] - ref[1]) / h, (box[2] - ref[0]) / w, (box[3] - ref[1]) / h)


def safe_point(box: Box, margins: SafeMargins, rng: random.Random | None = None) -> Point:
    """在框内按安全比例随机取点。

    识流的做法：不取中心，而是在框中部的一段范围里随机，避免点到边缘。四边内缩比例之和小于 1 时才有取点空间，
    否则退回到中心。
    """
    rng = rng or random.Random()
    left, right, top, bottom = margins
    x0, x1 = box[0], box[2]
    y0, y1 = box[1], box[3]
    w, h = x1 - x0, y1 - y0
    if left + right < 1.0:
        lo, hi = x0 + w * left, x1 - w * right
        x = lo + (hi - lo) * rng.random()
    else:
        x = (x0 + x1) / 2.0
    if top + bottom < 1.0:
        lo, hi = y0 + h * top, y1 - h * bottom
        y = lo + (hi - lo) * rng.random()
    else:
        y = (y0 + y1) / 2.0
    return (x, y)
