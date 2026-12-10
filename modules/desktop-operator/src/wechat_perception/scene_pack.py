"""场景包渲染：把一帧窗口画成模型能读的画面（12-10 与用户逐轮迭代出的形态）。

- 全局图：截图 + 0–200 唯一坐标系的淡网格（10 一档数字、5 一档中刻度、1 一档细刻度，
  全住边距不盖画面）+ 鼠标位置（十字 + 黑签）；
- 查看窗：鼠标周边 25%×25% 裁剪放大 2 倍，同一套全局坐标，窗内元素画框挂签
  「eN x·y 文字」；上下拼成一张交付。

上色纪律（用户定的）：叠线不能单色——逐像素看底下画面换色（灰白底深浅互斥、
彩色底避同色相），保证每一段线都跟当地画面冲突。实现先在 numpy 数组画线、
后建 PIL 图像——顺序反了线全丢（实测教训）。
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

TOP, LEFT = 46, 90          # 上/左边距：刻度标签住这里，不盖画面
N = 200                     # 全图唯一坐标系
ZOOM = 2
CJK = "/System/Library/Fonts/STHeiti Medium.ttc"
FONT = ImageFont.truetype(CJK, 20)
FONT_S = ImageFont.truetype(CJK, 14)

ORANGE = np.array([255, 120, 0], dtype=np.uint8)
MAGENTA = np.array([200, 0, 220], dtype=np.uint8)
CYAN = np.array([0, 170, 230], dtype=np.uint8)
BLACK = np.array([15, 15, 15], dtype=np.uint8)
WHITE = np.array([245, 245, 245], dtype=np.uint8)
CANDS = (ORANGE, MAGENTA, CYAN)


def _hues(cands):
    out = []
    for c in cands:
        r, g, b = (float(v) / 255 for v in c)
        mx, mn = max(r, g, b), min(r, g, b)
        d = mx - mn
        if d == 0:
            out.append(-1.0)
            continue
        if mx == r:
            h = ((g - b) / d) % 6
        elif mx == g:
            h = (b - r) / d + 2
        else:
            h = (r - g) / d + 4
        out.append(h * 60.0)
    return out


_HUES = _hues(CANDS)


def contrast_colors(bg: np.ndarray) -> np.ndarray:
    """逐像素选线色：bg 是 (n,3) uint8 底色，返回 (n,3) 线色。"""
    r = bg[:, 0].astype(np.int32)
    g = bg[:, 1].astype(np.int32)
    b = bg[:, 2].astype(np.int32)
    mx = np.maximum(np.maximum(r, g), b)
    mn = np.minimum(np.minimum(r, g), b)
    d = mx - mn
    lum = (r * 299 + g * 587 + b * 114) // 1000
    sat = d > 48

    out = np.where((lum > 140)[..., None], BLACK, WHITE)  # 灰白底深浅互斥

    # 彩色底：算底色色相，选色相离得最远的候选
    d = d.astype(np.float64).clip(1, None)
    rr = np.where(mx == r, ((g - b) / d) % 6, np.where(mx == g, (b - r) / d + 2, (r - g) / d + 4))
    bhue = np.where(sat, rr * 60.0, 0.0)

    def hdist(h1, h2):
        x = np.abs(h1 - h2) % 360.0
        return np.minimum(x, 360.0 - x)

    dists = np.stack([np.where(sat, hdist(bhue, h), -1.0) for h in _HUES], axis=1)
    best = dists.argmax(axis=1)
    colorful = np.stack(CANDS)[best]
    return np.where(sat[..., None], colorful, out)


def draw_line_adaptive(canvas: np.ndarray, y0: int, x0: int, y1: int, x1: int, width: int = 1, alpha: float = 1.0) -> None:
    """画一条线，颜色逐像素跟底色互斥；alpha<1 与底色混合成淡线。"""
    ys = np.arange(y0, y1 + 1)
    xs = np.arange(x0, x1 + 1)
    for w in range(width):
        if y1 > y0:
            yy, xx = ys, np.full(len(ys), x0 + w)
        else:
            yy, xx = np.full(len(xs), y0 + w), xs
        ok = (yy >= 0) & (yy < canvas.shape[0]) & (xx >= 0) & (xx < canvas.shape[1])
        if not ok.any():
            continue
        yy, xx = yy[ok], xx[ok]
        colors = contrast_colors(canvas[yy, xx])
        canvas[yy, xx] = (colors * alpha + canvas[yy, xx] * (1 - alpha)).astype(np.uint8)


def draw_box_outline(canvas: np.ndarray, l: int, t: int, r: int, b: int, width: int = 1) -> None:
    draw_line_adaptive(canvas, t, l, t, r, width)
    draw_line_adaptive(canvas, b, l, b, r, width)
    draw_line_adaptive(canvas, t, l, b, l, width)
    draw_line_adaptive(canvas, t, r, b, r, width)


def chip(draw: ImageDraw.ImageDraw, x: int, y: int, text: str, font) -> None:
    """小签：白底黑字或黑底白字，跟当地明暗互斥，字永远清楚。"""
    w = int(draw.textlength(text, font=font)) + 6
    h = font.size + 6
    region = draw._image.crop((x, y, min(x + w, draw._image.width), min(y + h, draw._image.height)))
    arr = np.asarray(region.convert("L"))
    lum = float(arr.mean()) if arr.size else 200
    fill = (255, 255, 255) if lum < 120 else (20, 20, 20)
    tcol = (20, 20, 20) if fill == (255, 255, 255) else (255, 255, 255)
    draw.rectangle([x, y, x + w, y + h], fill=fill)
    draw.text((x + 3, y + 2), text, fill=tcol, font=font)


def inventory(frame, elements, *, mouse_frac=None) -> dict:
    """元素清单：每个元素的类型/文字/全局 0–200 坐标/精确相对值。"""
    wl, wt, wr, wb = (float(v) for v in frame.target.bounds)
    ww, wh = wr - wl, wb - wt

    def coord(el) -> tuple[int, int]:
        cx = ((el.box[0] + el.box[2]) / 2 - wl) / ww
        cy = ((el.box[1] + el.box[3]) / 2 - wt) / wh
        return round(cx * N), round(cy * N)

    inv = {
        "window": {"x": wl, "y": wt, "w": ww, "h": wh},
        "grid_divisions": N,
        "elements": [
            {
                "id": el.id,
                "kind": el.kind,
                "text": el.text,
                "source": el.source,
                "center_rel": [round(((el.box[0] + el.box[2]) / 2 - wl) / ww, 3), round(((el.box[1] + el.box[3]) / 2 - wt) / wh, 3)],
                "coord": list(coord(el)),
                "confidence": round(el.confidence, 2),
            }
            for el in elements
        ],
    }
    if mouse_frac is not None:
        inv["mouse"] = {"coord": [round(mouse_frac[0] * N), round(mouse_frac[1] * N)], "fraction": [round(mouse_frac[0], 3), round(mouse_frac[1], 3)]}
    return inv


def render_pack(frame, elements, *, mouse_frac=None, out_dir: Path, stem: str) -> Path:
    """画整包（全局+查看窗拼一张），返回打包图路径。不落 JSON，清单归调用方。"""
    img = frame.pixels()[:, :, :3].astype(np.uint8)
    ih, iw = img.shape[:2]
    canvas = np.full((ih + TOP, iw + LEFT, 3), 248, dtype=np.uint8)
    canvas[TOP:, LEFT:] = img

    # 全局层：画面内 10 一档淡线、50 一档略粗
    for i in range(N + 1):
        if i % 10:
            continue
        f = i / N
        x = LEFT + round(f * iw)
        y = TOP + round(f * ih)
        major = i % 50 == 0
        draw_line_adaptive(canvas, TOP, x, TOP + ih - 1, x, 2 if major else 1, alpha=0.9 if major else 0.6)
        draw_line_adaptive(canvas, y, LEFT, y, LEFT + iw - 1, 2 if major else 1, alpha=0.9 if major else 0.6)

    pil = Image.fromarray(canvas)
    draw = ImageDraw.Draw(pil)

    # 边距标尺
    for i in range(N + 1):
        f = i / N
        x = LEFT + round(f * iw)
        y = TOP + round(f * ih)
        if i % 10 == 0:
            label = f"{i:02d}"
            draw.text((x - 12, 8), label, fill=(170, 70, 0), font=FONT_S)
            draw.text((8, y - 9), label, fill=(170, 70, 0), font=FONT_S)
        elif i % 5 == 0:
            draw.line([x, TOP - 10, x, TOP - 2], fill=(200, 140, 90), width=1)
            draw.line([LEFT - 10, y, LEFT - 2, y], fill=(200, 140, 90), width=1)
        else:
            draw.line([x, TOP - 6, x, TOP - 2], fill=(215, 175, 135), width=1)
            draw.line([LEFT - 6, y, LEFT - 2, y], fill=(215, 175, 135), width=1)

    # 鼠标（十 + 圆 + 签）；坐标在窗外也要如实说
    if mouse_frac is not None:
        fx, fy = mouse_frac
        inside = 0 <= fx <= 1 and 0 <= fy <= 1
        if inside:
            cx = LEFT + round(fx * iw)
            cy = TOP + round(fy * ih)
            col = tuple(int(v) for v in contrast_colors(canvas[cy - 2 : cy + 3, cx - 2 : cx + 3].reshape(-1, 3)).mean(axis=0))
            draw.line([cx - 26, cy, cx + 26, cy], fill=col, width=2)
            draw.line([cx, cy - 26, cx, cy + 26], fill=col, width=2)
            draw.ellipse([cx - 11, cy - 11, cx + 11, cy + 11], outline=col, width=2)
            tag = f"鼠标 {round(fx * N)}·{round(fy * N)}"
            w = int(draw.textlength(tag, font=FONT_S)) + 6
            chip(draw, min(cx + 16, LEFT + iw - w), max(TOP + 2, cy - 34), tag, FONT_S)
        else:
            chip(draw, LEFT + 4, TOP + 4, "鼠标在窗外", FONT_S)

    # 查看窗：鼠标周边放大；没给鼠标就看画面中心
    if mouse_frac is None:
        fx, fy = 0.5, 0.5
    else:
        fx, fy = mouse_frac
    mwx, mwy = fx * iw, fy * ih
    cl = int(max(0, mwx - iw * 0.125))
    cr = int(min(iw, mwx + iw * 0.125))
    ct = int(max(0, mwy - ih * 0.125))
    cb = int(min(ih, mwy + ih * 0.125))
    crop = img[ct:cb, cl:cr]
    ch, cw = crop.shape[:2]
    peek = np.full((ch * ZOOM + TOP, cw * ZOOM + LEFT, 3), 248, dtype=np.uint8)
    peek[TOP:, LEFT:] = np.asarray(Image.fromarray(crop).resize((cw * ZOOM, ch * ZOOM), Image.NEAREST))

    def zpt(px: float, py: float) -> tuple[int, int]:
        return LEFT + round((px - cl) * ZOOM), TOP + round((py - ct) * ZOOM)

    # 局部网格：还是全局 0–200，每根线在它的全局真位置上
    for g in range(N + 1):
        if g % 10:
            continue
        major = g % 50 == 0
        px, py = g / N * iw, g / N * ih
        if cl <= px <= cr:
            zx, _ = zpt(px, 0)
            draw_line_adaptive(peek, TOP, zx, TOP + ch * ZOOM - 1, zx, 2 if major else 1, alpha=0.9 if major else 0.6)
        if ct <= py <= cb:
            _, zy = zpt(0, py)
            draw_line_adaptive(peek, zy, LEFT, zy, LEFT + cw * ZOOM - 1, 2 if major else 1, alpha=0.9 if major else 0.6)

    wl, wt, wr, wb = (float(v) for v in frame.target.bounds)
    ww, wh = wr - wl, wb - wt
    sx, sy = frame.scale_x, frame.scale_y
    for el in elements:  # 窗内元素：描边
        l, t, r, b = frame.to_pixels(el.box)
        if r <= cl or l >= cr or b <= ct or t >= cb:
            continue
        zx0, zy0 = zpt(l, t)
        zx1, zy1 = zpt(r, b)
        draw_box_outline(peek, zx0, zy0, zx1, zy1, width=2)

    ppil = Image.fromarray(peek)
    pdraw = ImageDraw.Draw(ppil)

    placed: list[tuple[int, int, int, int]] = []

    def place(l: int, t: int, r: int, b: int, w: int, h: int) -> tuple[int, int]:
        spots = [(l + 2, t - h - 2), (l + 2, b + 2), (r - w - 2, t - h - 2), (r - w - 2, b + 2)]
        for x, y in spots:
            x = max(LEFT, min(x, LEFT + cw * ZOOM - w))
            y = max(TOP, min(y, TOP + ch * ZOOM - h))
            rect = (x, y, x + w, y + h)
            if not any(x1 < rect[2] and rect[0] < x2 and y1 < rect[3] and rect[1] < y2 for x1, y1, x2, y2 in placed):
                placed.append(rect)
                return x, y
        return spots[0]

    for el in elements:  # 小签：id + 全局坐标 + 文字开头
        l, t, r, b = frame.to_pixels(el.box)
        if r <= cl or l >= cr or b <= ct or t >= cb:
            continue
        zx0, zy0 = zpt(l, t)
        zx1, zy1 = zpt(r, b)
        cx_cell = round(((el.box[0] + el.box[2]) / 2 - wl) / ww * N)
        cy_cell = round(((el.box[1] + el.box[3]) / 2 - wt) / wh * N)
        tag = f"{el.id} {cx_cell}·{cy_cell}" + (f" {el.text[:8]}" if el.text else "")
        w = int(pdraw.textlength(tag, font=FONT_S)) + 6
        h = FONT_S.size + 6
        x, y = place(zx0, zy0, zx1, zy1, w, h)
        chip(pdraw, x, y, tag, FONT_S)

    gx0, gx1 = round(cl / iw * N), round(cr / iw * N)
    gy0, gy1 = round(ct / ih * N), round(cb / ih * N)
    rng = f"查看窗（放大 {ZOOM}x）覆盖全局 {gx0}–{gx1} × {gy0}–{gy1}；坐标系与全局同一套 0–{N}，签内数字即全局坐标"
    pdraw.text((LEFT + 4, 8), rng, fill=(180, 70, 0), font=FONT_S)
    for g in range(N + 1):
        if g % 10:
            continue
        px, py = g / N * iw, g / N * ih
        if cl <= px <= cr:
            zx, _ = zpt(px, 0)
            pdraw.text((zx - 12, 30), f"{g:02d}", fill=(170, 70, 0), font=FONT_S)
        if ct <= py <= cb:
            _, zy = zpt(0, py)
            pdraw.text((54, zy - 9), f"{g:02d}", fill=(170, 70, 0), font=FONT_S)

    cxp, cyp = zpt(mwx, mwy)
    col = tuple(int(v) for v in contrast_colors(peek[cyp - 2 : cyp + 3, cxp - 2 : cxp + 3].reshape(-1, 3)).mean(axis=0))
    pdraw.line([cxp - 26, cyp, cxp + 26, cyp], fill=col, width=2)
    pdraw.line([cxp, cyp - 26, cxp, cyp + 26], fill=col, width=2)
    pdraw.ellipse([cxp - 11, cyp - 11, cxp + 11, cyp + 11], outline=col, width=2)
    chip(pdraw, min(cxp + 16, LEFT + cw * ZOOM - 150), max(TOP + 2, cyp - 34), "鼠标（局部定位用）", FONT_S)

    pack = Image.new("RGB", (max(pil.width, ppil.width), pil.height + ppil.height + 12), (255, 255, 255))
    pack.paste(pil, (0, 0))
    pack.paste(ppil, ((pack.width - ppil.width) // 2, pil.height + 12))
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"{stem}-pack.png"
    pack.save(path)
    return path
