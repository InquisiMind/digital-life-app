"""CV 感知的通用中间层：把一帧截图元素化——应用无关，只认像素、文字和比例框。

这一层不知道"微信"是什么。它提供四样通用能力：

1. LayoutProfile：一份"布局档"——窗口内的区域比例 + 杂项参数（行距等），按应用+版本标定一次、存档复用。
2. 像素原语：区域内按颜色谓词数像素、找连通块（气泡、图标、红点这类色块）。
3. 文字原语：区域内本机识别（OCR），文字行按锚点归带（列表的行、气泡的段）。
4. Element / render_html：统一的元素表模型和"翻译过的画面"（模型读 HTML 视图、以 id 下指令）。

动作协议与感知解耦：模型输出 {"action": "click|type|enter|scroll", "id": ..., "text": ...}，
执行器把 id 的 bbox 中心换算成屏幕坐标。应用各自的解读（哪块是会话列表、哪块是气泡）放在
apps/<app>/ 的适配器里，这里不出现。
"""

from __future__ import annotations

import json
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

import numpy as np

from wechat_perception.ocr_provider import OCRProvider, OcrLine
from wechat_perception.types import Box

PixelPredicate = Callable[[np.ndarray], np.ndarray]
"""输入 (H,W,3) 的 RGB 数组，输出同尺寸的 bool 数组。"""


def _touches_two_edges(x0: int, x1: int, y0: int, y1: int, gh: int, gw: int) -> bool:
    """块的外框（采样格坐标）是否贴住搜索框的两条边（容差一格）。"""
    tol = 1
    touches = 0
    if x0 <= tol:
        touches += 1
    if x1 >= gw - 1 - tol:
        touches += 1
    if y0 <= tol:
        touches += 1
    if y1 >= gh - 1 - tol:
        touches += 1
    return touches >= 2


@dataclass(frozen=True)
class LayoutProfile:
    """布局档：区域名 → 窗口比例框 (x, y, w, h)，左上原点；fractions 放行距这类标量。"""

    app: str = ""
    version: str = ""
    regions: dict[str, tuple[float, float, float, float]] = None  # type: ignore[assignment]
    fractions: dict[str, float] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.regions is None:
            object.__setattr__(self, "regions", {})
        if self.fractions is None:
            object.__setattr__(self, "fractions", {})

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(self), ensure_ascii=False), encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> "LayoutProfile | None":
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return cls(**data)
        except (OSError, ValueError, TypeError):
            return None

    def box(self, name: str, win: Box) -> Box:
        """把某个区域的比例框换算成全局逻辑点框。"""
        x, y, w, h = self.regions[name]
        left, top, right, bottom = win
        width, height = right - left, bottom - top
        return (left + x * width, top + y * height, left + (x + w) * width, top + (y + h) * height)

    def num(self, name: str, default: float) -> float:
        return self.fractions.get(name, default)


def fraction_box(box: tuple[float, float, float, float], win: Box) -> Box:
    """比例框 → 全局逻辑点框（独立于布局档的顺手函数）。"""
    x, y, w, h = box
    left, top, right, bottom = win
    width, height = right - left, bottom - top
    return (left + x * width, top + y * height, left + (x + w) * width, top + (y + h) * height)


@dataclass(frozen=True)
class Element:
    """元素表里的一项：一个 id、一个种类、一个全局框、一段文字和几个附加属性。"""

    id: str
    kind: str
    bbox: Box
    text: str = ""
    attrs: tuple[tuple[str, str], ...] = ()

    def html(self) -> str:
        attrs = " ".join(f'{k}="{v}"' for k, v in self.attrs)
        body = f" {attrs}" if attrs else ""
        if self.text:
            return f'<{self.kind} id="{self.id}"{body}>{self.text}</{self.kind}>'
        return f'<{self.kind} id="{self.id}"{body}/>'


class CVScreen:
    """对着已截好的一帧做应用无关的解析。帧由调用方提供，本类不截图。"""

    def __init__(self, frame, ocr: OCRProvider, profile: LayoutProfile | None = None) -> None:
        self.frame = frame
        self._ocr = ocr
        self.profile = profile or LayoutProfile()
        self.win = frame.target.bounds
        # 左右面板参照框。open_screen 里做面板自检后改写；检测不了就都退回整窗
        # （旧档常数的参照系），行为和改造前一致。
        self.win_list = self.win
        self.win_chat = self.win
        self._px: np.ndarray | None = None
        self._ocr_cache: dict[tuple[str, Box], list[OcrLine]] = {}

    # ---- 像素原语 -----------------------------------------------------------------------

    def pixels(self) -> np.ndarray:
        if self._px is None:
            self._px = self.frame.pixels()[:, :, :3].astype(np.int16)
        return self._px

    def region_mean(self, box: Box) -> float:
        """一个区域里像素的平均亮度。"""
        left, top, right, bottom = self.frame.to_pixels(box)
        region = self.pixels()[max(0, top):max(0, bottom), max(0, left):max(0, right)]
        return float(region.mean()) if region.size else 255.0

    def count_where(self, box: Box, predicate: PixelPredicate) -> int:
        """一个区域里满足颜色谓词的像素数。"""
        left, top, right, bottom = self.frame.to_pixels(box)
        region = self.pixels()[max(0, top):max(0, bottom), max(0, left):max(0, right)]
        if not region.size:
            return 0
        return int(predicate(region).sum())

    def color_components(self, box: Box, predicate: PixelPredicate, *, step: int = 6,
                         min_cells: int = 40, min_wh: tuple[int, int] = (5, 2)) -> list[Box]:
        """区域内按颜色谓词找连通块，返回全局逻辑点框（从上到下）。

        先按 step 降采样再 BFS，速度够用、精度对"色块外框"足够。
        """
        px = self.pixels()
        height, width = px.shape[:2]
        left, top, right, bottom = self.frame.to_pixels(box)
        top, bottom, right = max(0, top), min(height, bottom), min(width, right)
        sub = px[top:bottom:step, left:right:step]
        mask = predicate(sub)
        gh, gw = mask.shape
        seen = np.zeros((gh, gw), dtype=bool)
        out: list[Box] = []
        min_w, min_h = min_wh
        for sy in range(gh):
            for sx in range(gw):
                if seen[sy, sx] or not mask[sy, sx]:
                    continue
                queue = deque([(sy, sx)])
                seen[sy, sx] = True
                y0 = y1 = sy
                x0 = x1 = sx
                area = 0
                while queue:
                    cy, cx = queue.popleft()
                    area += 1
                    y0, y1 = min(y0, cy), max(y1, cy)
                    x0, x1 = min(x0, cx), max(x1, cx)
                    for dy, dx in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                        ny, nx = cy + dy, cx + dx
                        if 0 <= ny < gh and 0 <= nx < gw and not seen[ny, nx] and mask[ny, nx]:
                            seen[ny, nx] = True
                            queue.append((ny, nx))
                if area >= min_cells and (x1 - x0) >= min_w and (y1 - y0) >= min_h:
                    if _touches_two_edges(x0, x1, y0, y1, gh, gw):
                        continue  # 贴住两条边的块是界面镶边（标题栏、输入区、滚动条这类），不是内容
                    out.append(self.global_from_px(left + x0 * step, top + y0 * step,
                                                   left + (x1 + 1) * step, top + (y1 + 1) * step))
        out.sort(key=lambda b: b[1])
        return out

    def global_from_px(self, left: float, top: float, right: float, bottom: float) -> Box:
        p0 = self.frame.to_global(left, top)
        p1 = self.frame.to_global(right, bottom)
        return (p0[0], p0[1], p1[0], p1[1])

    # ---- 文字原语 -----------------------------------------------------------------------

    def ocr(self, box: Box) -> list[OcrLine]:
        """同帧同区域的识别只跑一次：一次发送会对同一帧的标题带、输入条反复读，
        Vision 识别一次 0.3~1.5 秒，像素没变结果必然一样，重跑纯浪费。"""
        key = (self.frame.frame_id, box)
        hit = self._ocr_cache.get(key)
        if hit is None:
            hit = self._ocr.recognize(self.frame, box)
            self._ocr_cache[key] = hit
        return list(hit)

    @staticmethod
    def cluster_bands(lines: list[OcrLine], anchors: list[float], half: float) -> list[list[OcrLine]]:
        """文字行按纵向中心归到最近的锚点带里（锚点=行的中心，half=带半径）。"""
        bands: list[list[OcrLine]] = [[] for _ in anchors]
        for line in lines:
            cy = (line.box[1] + line.box[3]) / 2
            dists = [abs(cy - a) for a in anchors]
            k = dists.index(min(dists)) if dists else -1
            if k >= 0 and dists[k] < half * 1.5:
                bands[k].append(line)
        return bands

    @staticmethod
    def fill_gaps(anchors: list[float], *, min_gap: float, max_gap: float, expected: float) -> list[float]:
        """锚点按行距补插：漏识别的行用行距补出来。锚点从上到下（值递增）。

        行距取"最小的良好间隔"：锚点间隔只可能是行高的整数倍（漏了 n-1 行就是 n 倍），
        取最小那个才是行高本身；中位数会被双倍间隔拖大，双倍间隔又够不着补插门槛。
        """
        if not anchors:
            return []
        gaps = [b - a for a, b in zip(anchors, anchors[1:])]
        good = sorted(g for g in gaps if min_gap < g < max_gap)
        pitch = good[0] if good else expected
        filled = [anchors[0]]
        for a in anchors[1:]:
            while a - filled[-1] > pitch * 1.6:
                filled.append(filled[-1] + pitch)
            filled.append(a)
        return filled

    @staticmethod
    def line_cy(line: OcrLine) -> float:
        return (line.box[1] + line.box[3]) / 2

    @staticmethod
    def line_cx(line: OcrLine) -> float:
        return (line.box[0] + line.box[2]) / 2


def render_html(elements: list[Element], *, root: str = "app-window") -> str:
    """把元素表渲染成 HTML 样子的视图：模型读这个、以 id 下指令。"""
    out = [f"<{root}>"]
    for element in elements:
        out.append("  " + element.html())
    out.append(f"</{root}>")
    return "\n".join(out)
