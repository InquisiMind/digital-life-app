"""像素规则：气泡左右、未读圆点。输入全是按真机几何合成的数组。"""

from __future__ import annotations

import numpy as np
import pytest

from perception_helpers import COLORS, canvas, disc, message_row, rect, session_row
from wechat_perception import pixels

ROW = (397.0, 500.0, 1000.0, 557.0)
"""一行消息：603 点宽、57 点高。"""


def blank_row() -> np.ndarray:
    return canvas(ROW[2] - ROW[0], ROW[3] - ROW[1], COLORS["chat_bg"])


# ---- 气泡左右 -------------------------------------------------------------------------


def test_other_persons_bubble_is_on_the_left() -> None:
    rgba = blank_row()
    message_row(rgba, (0.0, 0.0, ROW[2] - ROW[0], ROW[3] - ROW[1]), "left")
    decision = pixels.bubble_side(rgba)
    assert decision.side == "left"
    assert decision.confidence == 1.0
    assert decision.left_gap == 40  # 像素：头像离行左缘 20 点


def test_my_bubble_is_on_the_right() -> None:
    rgba = blank_row()
    message_row(rgba, (0.0, 0.0, ROW[2] - ROW[0], ROW[3] - ROW[1]), "right")
    decision = pixels.bubble_side(rgba)
    assert decision.side == "right"
    assert decision.content_color is not None
    assert decision.content_color[1] - decision.content_color[0] > 40


def test_centered_text_has_no_side() -> None:
    rgba = blank_row()
    width = ROW[2] - ROW[0]
    for i in range(5):  # 居中的一行系统提示
        rect(rgba, (width / 2 - 50 + i * 20, 22, width / 2 - 36 + i * 20, 36), (160, 160, 160))
    assert pixels.bubble_side(rgba).side is None


def test_full_width_content_has_no_side() -> None:
    rgba = blank_row()
    width = ROW[2] - ROW[0]
    rect(rgba, (80, 4, width - 80, 53), (120, 160, 200))  # 整行铺开的图片
    assert pixels.bubble_side(rgba).side is None


def test_empty_row_has_no_side() -> None:
    decision = pixels.bubble_side(blank_row())
    assert decision.side is None
    assert decision.left_gap == -1


def test_centered_green_content_counts_as_mine() -> None:
    """居中且偏绿的内容按我方处理，置信度压低：白气泡看不出颜色，只有绿气泡会被这条规则命中。"""
    rgba = blank_row()
    width = ROW[2] - ROW[0]
    rect(rgba, (width / 2 - 60, 8, width / 2 + 60, 49), COLORS["bubble_mine"])
    decision = pixels.bubble_side(rgba)
    assert decision.side == "right"
    assert decision.confidence < 1.0


# ---- 未读圆点 -------------------------------------------------------------------------


def row_canvas(*, dot: bool = False, avatar_color: tuple[int, int, int] | None = None) -> np.ndarray:
    rgba = canvas(337, 65, COLORS["list_bg"])
    session_row(rgba, (0.0, 0.0, 337.0, 65.0), dot=dot, avatar_color=avatar_color)
    return rgba


def test_dot_on_avatar_corner_is_found() -> None:
    decision = pixels.red_badge(row_canvas(dot=True), region=(60, 4, 120, 52))
    assert decision.present
    assert decision.bbox is not None
    left, top, right, bottom = decision.bbox
    assert 9 <= right - left <= 24 and 9 <= bottom - top <= 24
    assert (left + right) / 2 / 2 == pytest.approx(48, abs=1.5)
    assert (top + bottom) / 2 / 2 == pytest.approx(14, abs=1.5)
    assert decision.confidence > 0.9


def test_row_without_dot_is_not_flagged() -> None:
    decision = pixels.red_badge(row_canvas(), region=(60, 4, 120, 52))
    assert not decision.present
    assert decision.bbox is None


def test_red_avatar_alone_is_not_a_dot() -> None:
    """整块头像都是另一种红：它碰到查找范围的下边界，不算圆点。"""
    decision = pixels.red_badge(row_canvas(avatar_color=COLORS["avatar_red"]), region=(60, 4, 120, 52))
    assert not decision.present


def test_avatar_in_exact_badge_red_is_not_a_dot() -> None:
    """头像恰好就是微信红也一样：颜色分不开时靠"碰边"排除。"""
    decision = pixels.red_badge(row_canvas(avatar_color=COLORS["badge"]), region=(60, 4, 120, 52))
    assert not decision.present


def test_dot_next_to_red_avatar_is_still_found() -> None:
    rgba = row_canvas(dot=True, avatar_color=COLORS["avatar_red"])
    decision = pixels.red_badge(rgba, region=(60, 4, 120, 52))
    assert decision.present


def test_red_specks_from_text_are_not_a_dot() -> None:
    rgba = row_canvas()
    rect(rgba, (44, 24, 46, 26), COLORS["badge"])  # 文字末尾的两三个红点
    rect(rgba, (47, 26, 48, 27), COLORS["badge"])
    assert not pixels.red_badge(rgba, region=(60, 4, 120, 52)).present


def test_red_emoji_outside_the_slot_is_not_looked_at() -> None:
    """名称开头的红色 emoji 落在 x 67~75，在查找范围之外。"""
    rgba = row_canvas()
    disc(rgba, 71, 12, 4.5, COLORS["badge"])
    assert not pixels.red_badge(rgba, region=(60, 4, 120, 52)).present


def test_wrong_red_is_not_a_dot() -> None:
    rgba = row_canvas()
    disc(rgba, 48, 14, 4.5, (240, 110, 60))
    assert not pixels.red_badge(rgba, region=(60, 4, 120, 52)).present


def test_dot_size_scales_with_screenshot_scale() -> None:
    rgba = canvas(337, 65, COLORS["list_bg"], scale=1.0)
    disc(rgba, 48, 14, 4.5, COLORS["badge"], scale=1.0)
    decision = pixels.red_badge(rgba, region=(30, 2, 60, 26), scale=1.0)
    assert decision.present


def test_empty_or_outside_region_is_not_a_dot() -> None:
    rgba = row_canvas(dot=True)
    assert not pixels.red_badge(rgba, region=(0, 0, 0, 0)).present
    assert not pixels.red_badge(rgba, region=(500, 0, 600, 20)).present


def test_region_is_clamped_to_the_image() -> None:
    rgba = row_canvas(dot=True)
    assert pixels.red_badge(rgba, region=(-50, -50, 120, 52)).present


def test_red_pixels_counts_every_reddish_pixel() -> None:
    rgba = row_canvas(dot=True, avatar_color=COLORS["avatar_red"])
    decision = pixels.red_badge(rgba, region=(60, 4, 120, 52))
    assert decision.present
    assert decision.red_pixels > decision.pixels


# ---- 其他 -----------------------------------------------------------------------------


def test_components_are_sorted_by_size() -> None:
    mask = np.zeros((10, 10), dtype=bool)
    mask[0:3, 0:3] = True
    mask[8, 8] = True
    mask[5, 6:9] = True
    found = pixels.components(mask)
    assert [count for count, _ in found] == [9, 3, 1]
    assert found[0][1] == (0, 0, 3, 3)
    assert found[2][1] == (8, 8, 9, 9)


def test_ascii_mask_marks_content_and_red() -> None:
    rgba = blank_row()
    rect(rgba, (0, 0, 30, 28), (0, 0, 0))
    rect(rgba, (400, 10, 430, 30), COLORS["badge"])
    lines = pixels.ascii_mask(rgba, cols=20, rows=2)
    assert lines[0][0] == "#" and lines[0][13] == "R"
    assert set(lines[1]) == {"."}


def test_content_ratio_and_dominant_color() -> None:
    rgba = canvas(100, 100, (10, 20, 30))
    assert pixels.content_ratio(rgba) == 0.0
    rect(rgba, (0, 0, 10, 100), (200, 200, 200))
    assert pixels.dominant_color(rgba) == (10, 20, 30)
    assert pixels.content_ratio(rgba) == pytest.approx(0.1)
