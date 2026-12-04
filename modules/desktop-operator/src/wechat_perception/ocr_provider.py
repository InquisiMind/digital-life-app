"""本机文字识别（Apple Vision 框架）。只在给定的小区域上跑，不出本机，不花钱。

用来接替识流的两件事："提取首行文字"（读聊天标题、群里的昵称）和无障碍树给不出文字时的兜底。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from wechat_perception.errors import ProviderError
from wechat_perception.frame import Frame
from wechat_perception.types import Box

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class OcrLine:
    text: str
    confidence: float
    box: Box


class OCRProvider:
    def __init__(
        self,
        *,
        languages: tuple[str, ...] = ("zh-Hans", "en-US"),
        accurate: bool = True,
        language_correction: bool = False,
    ) -> None:
        self._languages = languages
        self._accurate = accurate
        self._language_correction = language_correction

    def recognize(self, frame: Frame, box: Box) -> list[OcrLine]:
        """识别一个区域里的文字行，按从上到下、从左到右排序，位置换算回全局逻辑点。"""
        import Vision

        image = frame.crop_cg(box)
        request = Vision.VNRecognizeTextRequest.alloc().init()
        level = Vision.VNRequestTextRecognitionLevelAccurate if self._accurate else Vision.VNRequestTextRecognitionLevelFast
        request.setRecognitionLevel_(level)
        request.setRecognitionLanguages_(list(self._languages))
        request.setUsesLanguageCorrection_(self._language_correction)
        handler = Vision.VNImageRequestHandler.alloc().initWithCGImage_options_(image, {})
        # pyobjc 里 NSError** 出参要显式传 None，返回值变成 (成功与否, error)
        ok, err = handler.performRequests_error_([request], None)
        if not ok:
            raise ProviderError(f"本机文字识别失败：{err}")

        left, top, right, bottom = frame.to_pixels(box)
        lines: list[OcrLine] = []
        for observation in request.results() or []:
            candidates = observation.topCandidates_(1) or []
            if not candidates:
                continue
            # Vision 的归一化坐标原点在左下，像素原点在左上
            rect = observation.boundingBox()
            ox, oy = float(rect.origin.x), float(rect.origin.y)
            ow, oh = float(rect.size.width), float(rect.size.height)
            line_top = top + (1.0 - (oy + oh)) * (bottom - top)
            line_bottom = top + (1.0 - oy) * (bottom - top)
            line_left = left + ox * (right - left)
            line_right = left + (ox + ow) * (right - left)
            p0 = frame.to_global(line_left, line_top)
            p1 = frame.to_global(line_right, line_bottom)
            candidate = candidates[0]
            lines.append(OcrLine(str(candidate.string()), float(candidate.confidence()), (p0[0], p0[1], p1[0], p1[1])))
        lines.sort(key=lambda line: (int(line.box[1] // 8), line.box[0]))
        return lines

    def read_text(self, frame: Frame, box: Box) -> str:
        """一个区域里的文字，按行拼接。"""
        return "\n".join(line.text for line in self.recognize(frame, box))
