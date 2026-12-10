"""把看得见的界面变成元素清单：应用给不给无障碍树都一样能抽。

模型的动作面是「点 e7」，不是「点 (812.5, 914.8)」——模型点不了坐标，坐标是这里的活。
三个抽取源叠在**同一帧**上，合并成一份清单：

- AX：树肯暴露时用（role + 名字 + 框），最准；
- OCR：系统 Vision 的每个识别行算一个 text 元素，文字是大多数可点目标的主体；
- blob：平坦底上的深色连通块算 icon 元素（12-10 工具条实战的那套，参数放宽成通用）。

编号按阅读序（上→下、左→右）稳定生成。调用方点 eN 之前必须重验：
box 区域的像素还长得像当初那一片（extract 时留下的指纹），变了就如实报界面变了。
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class Element:
    """清单里的一项。box 是全局逻辑点 (l, t, r, b)；sig 是 box 区域的灰度指纹，
    点击前拿它对比新帧，界面变了就拒点。"""

    id: str
    box: tuple[float, float, float, float]
    kind: str  # text / icon / control
    text: str = ""
    source: str = ""  # ax / ocr / blob
    confidence: float = 1.0
    sig: str = ""


def blob_elements(frame, *, dark: int = 150, min_pt: float = 7.0, max_pt: float = 90.0) -> list[Element]:
    """一帧里平坦底上的深色连通块 → icon 元素。2px 格子并查集（12-10 工具条实战同款），
    块径过滤单位是逻辑点（pt），不是像素。"""
    px = frame.pixels()[:, :, :3].mean(axis=2) < dark
    ys, xs = px.nonzero()
    if not len(ys):
        return []
    sx, sy = frame.scale_x, frame.scale_y
    cells: dict[tuple[int, int], list[tuple[int, int]]] = {}
    for y, x in zip(ys.tolist(), xs.tolist()):
        cells.setdefault((y // 2, x // 2), []).append((y, x))
    parent = {k: k for k in cells}

    def find(k: tuple[int, int]) -> tuple[int, int]:
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    for (cy, cx) in list(cells):
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                if dy == 0 and dx == 0:
                    continue
                n = (cy + dy, cx + dx)
                if n in parent:
                    ra, rb = find((cy, cx)), find(n)
                    if ra != rb:
                        parent[ra] = rb
    groups: dict[tuple[int, int], list[tuple[int, int]]] = {}
    for k in cells:
        groups.setdefault(find(k), []).extend(cells[k])

    out: list[Element] = []
    for pts in groups.values():
        gy = [p[0] for p in pts]
        gx = [p[1] for p in pts]
        w_pt = (max(gx) - min(gx)) / sx
        h_pt = (max(gy) - min(gy)) / sy
        if not (min_pt <= w_pt <= max_pt and min_pt * 0.7 <= h_pt <= max_pt):
            continue
        p0 = frame.to_global(min(gx), min(gy))
        p1 = frame.to_global(max(gx) + 1, max(gy) + 1)
        out.append(Element(id="", box=(p0[0], p0[1], p1[0], p1[1]), kind="icon", text="", source="blob",
                           confidence=0.6, sig=_sig(frame, (p0[0], p0[1], p1[0], p1[1]))))
    return out


def ocr_elements(frame, lines) -> list[Element]:
    """每个 OCR 识别行一个 text 元素。OcrLine.box 已是全局逻辑点（recognize 里换算过的）。"""
    out: list[Element] = []
    for line in lines:
        l, t, r, b = line.box
        out.append(Element(id="", box=(l, t, r, b), kind="text", text=(line.text or "").strip(),
                           source="ocr", confidence=float(line.confidence),
                           sig=_sig(frame, (l, t, r, b))))
    return out


def ax_elements(ax, idx) -> list[Element]:
    """树肯暴露时的全量元素：有框的都算，role 收敛成 control/text。树藏着就是空表，由 OCR/blob 兜。"""
    out: list[Element] = []
    try:
        flat = ax.flat(idx)
    except Exception:
        return []
    for node in flat:
        frame = getattr(node, "frame", None)
        if not frame or frame[2] - frame[0] <= 1 or frame[3] - frame[1] <= 1:
            continue
        role = str(getattr(node, "role", "") or "")
        kind = "text" if role in ("AXStaticText", "AXTextField", "AXTextArea") else "control"
        out.append(Element(id="", box=tuple(float(v) for v in frame), kind=kind,
                           text=str(getattr(node, "title", "") or getattr(node, "value", "") or ""),
                           source="ax", confidence=1.0,
                           sig=""))
    return out


def merge(elements: list[Element]) -> list[Element]:
    """合并编号：AX 先来（最准，直接盖住同区域的小字段），OCR 次之，blob 垫底；
    跟前面元素重叠面积过半的丢弃，剩下的按阅读序编号。"""
    kept: list[Element] = []
    for el in elements:
        dropped = False
        for other in kept:
            if _overlap_ratio(el.box, other.box) >= 0.5 and (other.text or other.kind != "icon"):
                dropped = True
                break
        if not dropped:
            kept.append(el)
    kept.sort(key=lambda e: ((e.box[1] + e.box[3]) / 2, e.box[0]))
    from dataclasses import replace

    return [replace(e, id=f"e{i + 1}") for i, e in enumerate(kept)]


def drop_photo_fragments(frame, els: list[Element]) -> list[Element]:
    """blob 降噪：头像照片的暗碎块周边是杂的（照片有梯度），真图标坐在平坦底上。
    量元素四周一圈灰度的波动，波动大的（std>14）当照片碎块丢。"""
    if not els:
        return []
    px = frame.pixels()[:, :, :3].mean(axis=2)
    height, width = px.shape[:2]
    kept = []
    for el in els:
        l, t, r, b = frame.to_pixels(el.box)
        pad = max(3, int(round(4 * frame.scale_x)))
        l2, t2, r2, b2 = max(0, l - pad), max(0, t - pad), min(width, r + pad), min(height, b + pad)
        ring_mask = np.ones((b2 - t2, r2 - l2), dtype=bool)
        ring_mask[t - t2 : b - t2, l - l2 : r - l2] = False
        ring = px[t2:b2, l2:r2][ring_mask]
        std = float(ring.std()) if ring.size else 0.0
        if std <= 14:
            kept.append(el)
    return kept


def _overlap_ratio(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    l, t = max(a[0], b[0]), max(a[1], b[1])
    r, bo = min(a[2], b[2]), min(a[3], b[3])
    if r <= l or bo <= t:
        return 0.0
    inter = (r - l) * (bo - t)
    area = max(1e-6, (a[2] - a[0]) * (a[3] - a[1]))
    return inter / area


def _sig(frame, box_pt: tuple[float, float, float, float]) -> str:
    """box 区域的 8x8 灰度均值指纹：点击前拿新帧同位置对比，容差内才算没变。"""
    try:
        l, t, r, b = frame.to_pixels(box_pt)
    except Exception:
        return ""
    px = frame.pixels()[max(0, t):b, max(0, l):r, :3]
    if px.size == 0:
        return ""
    h, w = px.shape[:2]
    if h < 8 or w < 8:
        return ""
    import json

    small = px[: h // 8 * 8, : w // 8 * 8].mean(axis=2).reshape(h // 8, 8, w // 8, 8).mean(axis=(1, 3))
    return json.dumps([round(float(v)) for v in small.flatten()], separators=(",", ":"))


def line_box_elements(frame, *, min_w_pt: float = 60.0, min_h_pt: float = 24.0,
                      gray_lo: int = 150, gray_hi: int = 247, max_fill: float = 0.25) -> list[Element]:
    """通用定位的第三条腿：灰线围成的闭合框 → control 元素。

    输入框、搜索框、消息卡片……空的目标没有文字也没有深色块，但人眼能看见它，靠的是
    那圈描边。描边是浅灰细线：把「不白也不黑」的像素连成块，块的外接框够大、笔画占
    外接框面积的比例低（细线不填芯）、内部均匀，就是一个框。不依赖任何应用的常数。"""
    px = frame.pixels()[:, :, :3].mean(axis=2)
    sx, sy = frame.scale_x, frame.scale_y
    mask = (px >= gray_lo) & (px <= gray_hi)
    ys, xs = mask.nonzero()
    if not len(ys):
        return []
    cells: dict[tuple[int, int], list[tuple[int, int]]] = {}
    for y, x in zip(ys.tolist(), xs.tolist()):
        cells.setdefault((y // 3, x // 3), []).append((y, x))
    parent = {k: k for k in cells}

    def find(k: tuple[int, int]) -> tuple[int, int]:
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    for (cy, cx) in list(cells):
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                if dy == 0 and dx == 0:
                    continue
                n = (cy + dy, cx + dx)
                if n in parent:
                    ra, rb = find((cy, cx)), find(n)
                    if ra != rb:
                        parent[ra] = rb
    groups: dict[tuple[int, int], list[tuple[int, int]]] = {}
    for k in cells:
        groups.setdefault(find(k), []).extend(cells[k])

    out: list[Element] = []
    for pts in groups.values():
        gy = [q[0] for q in pts]
        gx = [q[1] for q in pts]
        y0, y1, x0, x1 = min(gy), max(gy), min(gx), max(gx)
        w_pt, h_pt = (x1 - x0) / sx, (y1 - y0) / sy
        if w_pt < min_w_pt or h_pt < min_h_pt:
            continue
        fill = len(pts) / max(1.0, ((x1 - x0) * (y1 - y0)) / 9.0)
        if fill > max_fill * 9:
            continue
        inner = px[y0 + 3:y1 - 3, x0 + 3:x1 - 3]
        if inner.size == 0 or inner.mean() < 235 or inner.std() > 30:
            continue  # 芯里有内容的不算"空框"：那是卡片，卡片里的东西各自已是元素
        p0 = frame.to_global(x0, y0)
        p1 = frame.to_global(x1 + 1, y1 + 1)
        out.append(Element(id="", box=(p0[0], p0[1], p1[0], p1[1]), kind="control", text="", source="lines",
                           confidence=0.7, sig=_sig(frame, (p0[0], p0[1], p1[0], p1[1]))))
    return out
