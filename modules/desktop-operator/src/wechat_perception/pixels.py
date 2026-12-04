"""像素启发式：气泡在左还是在右、有没有未读圆点、两块图差了多少。

输入都是 (高, 宽, 4) 的 RGBA uint8 数组，即 Frame.crop 的输出。只做确定性规则，不调模型。

规则的来历：识流靠它的目标检测给出每条消息的左右和未读红点。微信的无障碍树不给消息的左右（已实测：气泡是整行
等宽、没有子元素、没有方向属性），所以左右只能靠像素；未读的条数无障碍树其实给了（会话行标题里的"[N条]"），
像素圆点只用来交叉校验。几何与颜色都是微信 4.2.0 在 2 倍屏上的实测值。
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from wechat_perception.types import LEFT, RIGHT

RGB = tuple[int, int, int]


@dataclass(frozen=True)
class SideDecision:
    """一条消息的左右判断。side 为空表示看不出（时间分隔、居中的系统提示、整行铺满的图）。"""

    side: str | None
    confidence: float
    left_gap: int
    right_gap: int
    background: RGB
    content_color: RGB | None


@dataclass(frozen=True)
class BadgeDecision:
    """一块区域里有没有未读圆点。bbox 是相对输入数组的像素框；red_pixels 是这块里所有偏红像素的总数。"""

    present: bool
    pixels: int
    bbox: tuple[int, int, int, int] | None
    confidence: float
    red_pixels: int = 0


def _quantized(rgb: np.ndarray, shift: int = 3) -> np.ndarray:
    return (rgb.astype(np.uint16) >> shift) << shift


def dominant_color(rgb: np.ndarray) -> RGB:
    """出现最多的颜色（按 3 位量化后统计，再在该桶内取中位数）。用来估计一块区域的底色。"""
    q = _quantized(rgb[..., :3])
    packed = (
        (q[..., 0].astype(np.uint32) << 16) | (q[..., 1].astype(np.uint32) << 8) | q[..., 2].astype(np.uint32)
    ).ravel()
    values, counts = np.unique(packed, return_counts=True)
    winner = int(values[int(counts.argmax())])
    bucket = (
        ((q[..., 0].astype(np.uint32) << 16) | (q[..., 1].astype(np.uint32) << 8) | q[..., 2].astype(np.uint32))
        == winner
    )
    median = np.median(rgb[..., :3][bucket], axis=0)
    return (int(median[0]), int(median[1]), int(median[2]))


def bubble_side(
    rgba: np.ndarray,
    *,
    tol: int = 24,
    step: int = 2,
    min_column_coverage: float = 0.08,
    centered_ratio: float = 0.05,
) -> SideDecision:
    """判断一行气泡靠左还是靠右。

    做法：先估计底色，再逐列看"和底色不同的像素占比"，占比够高的列算内容。内容最左和最右各离行边多远，哪边空得少
    内容就靠哪边——头像贴着主人那一侧。两边差距很小时，再用内容颜色投票：偏绿的是我发的。
    """
    height, width = rgba.shape[:2]
    rgb = rgba[::step, ::step, :3]
    background = dominant_color(rgb)
    differs = np.abs(rgb.astype(np.int16) - np.array(background, dtype=np.int16)).max(axis=2) > tol
    column_coverage = differs.mean(axis=0)
    columns = np.flatnonzero(column_coverage >= min_column_coverage)
    if columns.size == 0:
        return SideDecision(None, 0.0, -1, -1, background, None)

    left_gap = int(columns[0]) * step
    right_gap = (width - 1) - int(columns[-1]) * step
    # 内容颜色只看中间 70%，避开两侧头像
    span_lo = int(columns[0]) + int(columns.size * 0.15)
    span_hi = int(columns[-1]) - int(columns.size * 0.15)
    content_color: RGB | None = None
    if span_hi > span_lo:
        inner = differs[:, span_lo:span_hi]
        if inner.any():
            median = np.median(rgb[:, span_lo:span_hi][inner], axis=0)
            content_color = (int(median[0]), int(median[1]), int(median[2]))

    margin = left_gap - right_gap  # 正数：左边空得多，内容靠右
    if abs(margin) <= centered_ratio * width:
        # 居中的内容（时间、系统提示）没有左右可言
        if content_color is not None and _greenness(content_color) > 24:
            return SideDecision(RIGHT, 0.3, left_gap, right_gap, background, content_color)
        return SideDecision(None, 0.0, left_gap, right_gap, background, content_color)
    confidence = min(1.0, abs(margin) / max(1.0, 0.25 * width))
    side = RIGHT if margin > 0 else LEFT
    return SideDecision(side, confidence, left_gap, right_gap, background, content_color)


def _greenness(color: RGB) -> int:
    return color[1] - max(color[0], color[2])


def red_mask(rgba: np.ndarray) -> np.ndarray:
    """偏红的掩码，画字符画和数"红色像素"用。取得宽，头像、彩色文字都会进来。"""
    sub = rgba[..., :3].astype(np.int16)
    r, g, b = sub[..., 0], sub[..., 1], sub[..., 2]
    return (r >= 190) & (g <= 140) & (b <= 140) & ((r - np.maximum(g, b)) >= 90)


BADGE_RED = (250, 81, 81)
"""微信未读圆点的颜色（#FA5151）。实测 93% 的圆点像素与它的色距不超过 12，头像上的红色离它都更远。"""

DOT_DIAMETER_PT = 9.0
"""未读圆点的直径（逻辑点），微信 4.2 实测。未读 1 条和 18 条都是圆点，不带数字。"""


def badge_core_mask(rgba: np.ndarray, *, tol: int = 16) -> np.ndarray:
    """和微信红几乎同色的像素。只认颜色，所以头像上的红图形不会和圆点连成一块。"""
    distance = np.abs(rgba[..., :3].astype(np.int16) - np.array(BADGE_RED, dtype=np.int16)).max(axis=2)
    return distance <= tol


def _region(rgba: np.ndarray, region: tuple[int, int, int, int] | None) -> tuple[int, int, int, int] | None:
    height, width = rgba.shape[:2]
    x0, y0, x1, y1 = region or (0, 0, width, height)
    x0, y0, x1, y1 = max(0, x0), max(0, y0), min(width, x1), min(height, y1)
    if x1 <= x0 or y1 <= y0:
        return None
    return x0, y0, x1, y1


def components(mask: np.ndarray) -> list[tuple[int, tuple[int, int, int, int]]]:
    """掩码的 8 连通块，按像素数从大到小。返回 (像素数, 框)，框是 (left, top, right, bottom) 像素。"""
    height, width = mask.shape
    remaining = mask.copy()
    found: list[tuple[int, tuple[int, int, int, int]]] = []
    for start_y, start_x in np.argwhere(remaining).tolist():
        if not remaining[start_y, start_x]:
            continue
        stack = [(start_y, start_x)]
        remaining[start_y, start_x] = False
        count, left, right, top, bottom = 0, start_x, start_x, start_y, start_y
        while stack:
            y, x = stack.pop()
            count += 1
            left, right, top, bottom = min(left, x), max(right, x), min(top, y), max(bottom, y)
            for ny in (y - 1, y, y + 1):
                for nx in (x - 1, x, x + 1):
                    if (ny != y or nx != x) and 0 <= ny < height and 0 <= nx < width and remaining[ny, nx]:
                        remaining[ny, nx] = False
                        stack.append((ny, nx))
        found.append((count, (left, top, right + 1, bottom + 1)))
    found.sort(key=lambda item: item[0], reverse=True)
    return found


def red_badge(
    rgba: np.ndarray,
    *,
    region: tuple[int, int, int, int] | None = None,
    scale: float = 2.0,
    tol: int = 16,
) -> BadgeDecision:
    """一块区域里有没有未读圆点。

    实测的圆点：直径约 9 点的实心圆，颜色几乎是单一的微信红，压在头像右上角。所以不看"红色像素够不够多"——
    会话行里的头像和彩色文字本来就可能有红——而是找一块同色的连通区域，要求它的大小像个圆点、够实心、长短轴相近，
    并且不碰区域边界（碰边说明是更大的红色图形被区域截出来的一角）。
    """
    clipped = _region(rgba, region)
    if clipped is None:
        return BadgeDecision(False, 0, None, 0.0)
    x0, y0, x1, y1 = clipped
    sub = rgba[y0:y1, x0:x1]
    red_pixels = int(red_mask(sub).sum())
    core = badge_core_mask(sub, tol=tol)
    if not core.any():
        return BadgeDecision(False, 0, None, 0.0, red_pixels)
    # 核心比整个圆点略小（边缘是和头像混合过的过渡色），所以下限收到直径的一半
    lo = max(2, int(round(0.5 * DOT_DIAMETER_PT * scale)))
    hi = int(round(1.35 * DOT_DIAMETER_PT * scale))
    for count, (left, top, right, bottom) in components(core):
        width, height = right - left, bottom - top
        if not (lo <= width <= hi and lo <= height <= hi):
            continue
        if max(width, height) > 1.25 * max(1, min(width, height)):
            continue
        if count < 0.6 * width * height:
            continue
        if left == 0 or top == 0 or right == sub.shape[1] or bottom == sub.shape[0]:
            continue
        fill = count / float(width * height)
        return BadgeDecision(True, count, (x0 + left, y0 + top, x0 + right, y0 + bottom), min(1.0, 0.7 + fill * 0.3), red_pixels)
    return BadgeDecision(False, 0, None, 0.0, red_pixels)


def content_ratio(rgba: np.ndarray, *, tol: int = 24) -> float:
    """一块区域里和底色不同的像素占比。自检用：某块区域如果几乎全是底色，说明框对了位置但那里什么都没有。"""
    rgb = rgba[..., :3]
    background = dominant_color(rgb)
    differs = np.abs(rgb.astype(np.int16) - np.array(background, dtype=np.int16)).max(axis=2) > tol
    return float(differs.mean())


def ascii_mask(rgba: np.ndarray, *, cols: int = 72, rows: int = 4, tol: int = 24) -> list[str]:
    """把"和底色不同"的位置画成字符画，每行 cols 个字符。只暴露布局，不暴露文字，用于自检。"""
    height, width = rgba.shape[:2]
    background = np.array(dominant_color(rgba[..., :3]), dtype=np.int16)
    differs = (np.abs(rgba[..., :3].astype(np.int16) - background).max(axis=2) > tol).astype(np.float32)
    red = red_mask(rgba).astype(np.float32)
    lines: list[str] = []
    for row in range(rows):
        y0, y1 = int(height * row / rows), int(height * (row + 1) / rows)
        y1 = max(y0 + 1, y1)
        chars = []
        for col in range(cols):
            x0, x1 = int(width * col / cols), int(width * (col + 1) / cols)
            x1 = max(x0 + 1, x1)
            cell = differs[y0:y1, x0:x1].mean()
            mark = "#" if cell >= 0.5 else ("+" if cell >= 0.15 else ".")
            if red[y0:y1, x0:x1].mean() >= 0.05:
                mark = "R"
            chars.append(mark)
        lines.append("".join(chars))
    return lines
