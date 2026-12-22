"""坐标域表与换算（纯函数，无任何 IO 依赖）。

2026-12-21 grounding 对照实验的实锤：各模型回坐标的"域"不一样——
  - glm-4.5v / glm-4v / glm-4.6v / glm-5v 家族：0~1000 归一化（按像素解读
    命中率 90%→10%，差异巨大）
  - glm-5.3-flash：像素直出（自报角点 = 图片真实尺寸）
  - deepseek-chat：归一化但跨图不稳定（同页四目标齐偏 ~218px），不推荐当定位件
换算一律以"产生该坐标的那张图的实际尺寸"为基准——模型看的是缩放后的定位帧，
换算时用该帧的 width/height，不是物理屏尺寸。
"""
from __future__ import annotations

# 型号小写子串 → 坐标域。显式配置（config.json grounding.domain）优先于本表。
MODEL_DOMAINS: tuple[tuple[str, str], ...] = (
    ("glm-4.5v", "norm1000"),
    ("glm-4.6v", "norm1000"),
    ("glm-4v", "norm1000"),
    ("glm-5v", "norm1000"),
    ("glm-5.3-flash", "pixel"),
    ("deepseek", "norm1000"),
)

KNOWN_DOMAINS = ("pixel", "norm1000")
DOMAIN_LABEL = {"pixel": "像素坐标", "norm1000": "0~1000 归一化坐标"}


def domain_for(model: str, explicit: str = "") -> str:
    """解析坐标域：显式配置 > 型号表 > 缺省 norm1000（当前主流视觉模型口径）。"""
    d = (explicit or "").strip().lower()
    if d in KNOWN_DOMAINS:
        return d
    m = (model or "").lower()
    for marker, dom in MODEL_DOMAINS:
        if marker in m:
            return dom
    return "norm1000"


def to_screen(pt: tuple[float, float], img_w: int, img_h: int, domain: str,
              scr_w: int, scr_h: int) -> tuple[int, int]:
    """模型坐标 → 屏幕逻辑点。

    像素域：x*scr_w/img_w（模型看的是缩放帧，要先还原到屏面比例）；
    归一化域：x*scr_w/1000。结果四舍五入取整并钳到屏内。
    """
    x, y = float(pt[0]), float(pt[1])
    if domain == "pixel":
        sx = x * scr_w / max(1, img_w)
        sy = y * scr_h / max(1, img_h)
    else:  # norm1000
        sx = x * scr_w / 1000.0
        sy = y * scr_h / 1000.0
    ix, iy = round(sx), round(sy)
    return (max(0, min(scr_w - 1, ix)), max(0, min(scr_h - 1, iy)))


def box_to_screen(box: tuple[float, float, float, float], img_w: int, img_h: int,
                  domain: str, scr_w: int, scr_h: int) -> tuple[int, int, int, int]:
    """元素框 (x,y,w,h) → 屏幕逻辑点框，同样按域换算（供复验/返回值用）。"""
    x, y, w, h = box
    if domain == "pixel":
        f = (scr_w / max(1, img_w), scr_h / max(1, img_h))
        return (round(x * f[0]), round(y * f[1]), round(w * f[0]), round(h * f[1]))
    f = (scr_w / 1000.0, scr_h / 1000.0)
    return (round(x * f[0]), round(y * f[1]), round(w * f[0]), round(h * f[1]))
