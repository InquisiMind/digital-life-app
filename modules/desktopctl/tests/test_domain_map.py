"""坐标域表与换算——2026-12-21 对照实验定下的口径，回归锁死。"""
from desktopctl.domain_map import box_to_screen, domain_for, to_screen


def test_domain_for_model_table():
    assert domain_for("glm-4.5v") == "norm1000"
    assert domain_for("glm-4v-flash") == "norm1000"
    assert domain_for("glm-5.3-flash") == "pixel"
    assert domain_for("deepseek-chat") == "norm1000"
    assert domain_for("未知模型") == "norm1000"   # 缺省：当前视觉模型主流口径


def test_domain_for_explicit_overrides_table():
    assert domain_for("glm-4.5v", "pixel") == "pixel"
    assert domain_for("glm-5.3-flash", "norm1000") == "norm1000"
    assert domain_for("任何", "  NORM1000 ") == "norm1000"   # 大小写/空白容忍
    assert domain_for("任何", "bogus") == "norm1000"          # 非法值回落表


def test_to_screen_norm1000():
    # 归一化 0~1000 → 屏幕逻辑点
    assert to_screen((500, 500), 1024, 640, "norm1000", 1024, 640) == (512, 320)
    assert to_screen((1000, 1000), 1024, 640, "norm1000", 1024, 640) == (1023, 639)
    assert to_screen((0, 0), 1024, 640, "norm1000", 1024, 640) == (0, 0)


def test_to_screen_pixel_with_downscaled_frame():
    # 模型看的是 1024 宽的缩放帧、真实屏 1512×982：先还原比例
    x, y = to_screen((512, 320), 1024, 640, "pixel", 1512, 982)
    assert x == round(512 * 1512 / 1024)
    assert y == round(320 * 982 / 640)


def test_to_screen_clamps_into_screen():
    assert to_screen((2000, -50), 1024, 640, "norm1000", 1024, 640) == (1023, 0)


def test_box_to_screen():
    # 左上角+尺寸的框按域换算（norm1000 → 屏幕点）
    x, y, w, h = box_to_screen((400, 300, 100, 50), 1024, 640, "norm1000", 1024, 640)
    assert (x, y, w, h) == (410, 192, 102, 32)
