"""会话标题识别：macOS Vision OCR 局部读字——发送前身份核对的眼睛。

2026-12-23 发错群事故的对策：聊天窗口里「点输入框/粘贴/发送」三个动作
在任何会话里长得一样，只有读会话标题才能确认前台是谁。Vision 精确档
认中文，标题条这种小区域几百毫秒。任何一步失败都抛 OcrError——调用方
（send 面的身份闸）拿不到字就拒发，宁可不发也不瞎发。"""
from __future__ import annotations

from pathlib import Path


class OcrError(RuntimeError):
    """OCR 链路失败（框架缺失/图片读不了/识别没跑成）。调用方应 fail-closed。"""


def read_text(image_path: str | Path, box: tuple[int, int, int, int] | None = None) -> str:
    """读一张图的文字。box=(x1,y1,x2,y2) 像素坐标，None=整图。

    返回按视觉从上到下拼的文本；区域里没字返回空串。失败抛 OcrError。"""
    path = Path(image_path)
    src = path
    tmp = None
    try:
        if box is not None:
            from PIL import Image

            x1, y1, x2, y2 = box
            im = Image.open(path).crop((max(0, x1), max(0, y1),
                                        max(x1 + 1, x2), max(y1 + 1, y2)))
            import tempfile

            fd, tmpname = tempfile.mkstemp(suffix=".png", prefix="dctl-ocr-")
            import os as _os

            _os.close(fd)
            tmp = Path(tmpname)
            im.save(tmp)
            src = tmp

        from Foundation import NSURL
        from Vision import (VNImageRequestHandler, VNRecognizeTextRequest,
                            VNRequestTextRecognitionLevelAccurate)

        handler = VNImageRequestHandler.alloc().initWithURL_options_(
            NSURL.fileURLWithPath_(str(src)), None)
        req = VNRecognizeTextRequest.alloc().init()
        req.setRecognitionLanguages_(["zh-Hans", "en-US"])
        req.setRecognitionLevel_(VNRequestTextRecognitionLevelAccurate)
        req.setUsesLanguageCorrection_(True)
        done, err = handler.performRequests_error_([req], None)
        if not done:
            raise OcrError(f"识别没跑成：{err}")
        obs = sorted(req.results() or [],
                     key=lambda o: o.boundingBox().origin.y, reverse=True)
        lines = []
        for o in obs:
            cands = o.topCandidates_(1)
            if cands:
                lines.append(cands[0].string())
        return " ".join(t for t in lines if t)
    except OcrError:
        raise
    except Exception as exc:
        raise OcrError(f"{type(exc).__name__}: {exc}") from exc
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
