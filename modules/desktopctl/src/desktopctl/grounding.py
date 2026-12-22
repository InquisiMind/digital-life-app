"""定位件：目标描述 + 屏幕帧 → 元素框。

协议：OpenAI 兼容 chat/completions（glm-4.5v 等），一次调用一条消息（图+短句），
输出 JSON。解析器鲁棒（JSON 优先 → bbox 四数兜底 → box token 剥壳 → think 剥壳），
解析不出 = not_found，绝不瞎猜坐标往下点。

失败三态在 actions 层组装：locate_failed（没找到/解析不出）/ scene_changed（复验不过）/
正常。本模块只管"描述→框"，不碰鼠标键盘——与执行器彻底解耦。
"""
from __future__ import annotations

import base64
import json
import logging
import mimetypes
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

PROMPT = (
    "这是一张屏幕截图，图片尺寸 {w}×{h} 像素。请在图中找到「{target}」。\n"
    "找到了只输出一个 JSON 对象：{{\"found\":true,\"x\":数字,\"y\":数字,\"w\":数字,\"h\":数字}}——"
    "x,y 是该元素中心点坐标，w,h 是该元素的宽高；坐标以你处理这张图片所用的像素坐标系为准。\n"
    "注意：目标常带应用名（如「微信的输入框」）——该应用窗口不在屏幕上时，别的应用里的"
    "同类元素不算数，只输出 {{\"found\":false}}。\n"
    "找不到或不确定时只输出 {{\"found\":false}}。不要输出别的文字。"
)


@dataclass
class LocateResult:
    ok: bool
    x: float = 0.0
    y: float = 0.0
    w: float = 0.0
    h: float = 0.0
    raw: str = ""
    latency_ms: int = 0
    error: str = ""          # http/timeout/parse 等；ok=True 时为空


class GroundingClient:
    """一次定位 = 一次小模型调用（图 ~1-2k token + 短输出），无任何常驻。"""

    def __init__(self, base_url: str, api_key: str, model: str,
                 timeout_s: float = 30.0):
        self.base_url = (base_url or "").rstrip("/")
        self.api_key = api_key or ""
        self.model = model
        self.timeout_s = float(timeout_s)

    def locate(self, image_path: Path, target: str, img_w: int, img_h: int) -> LocateResult:
        t0 = time.monotonic()
        if not self.api_key:
            return LocateResult(ok=False, latency_ms=0, raw="",
                                error="no_api_key:未配置定位模型密钥（模块 config.json grounding.api_key，"
                                      "或引擎数据根 zhipu-coding 钥匙缺失）")
        try:
            data, mime = _read_image(image_path)
        except Exception as exc:
            return LocateResult(ok=False, raw="", error=f"image_read:{exc}")
        body = {
            "model": self.model,
            "temperature": 0,
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{data}"}},
                {"type": "text", "text": PROMPT.format(target=target, w=img_w, h=img_h)},
            ]}],
        }
        # 思考档关掉（bench 实测：关思考 1.7s vs 开思考 4~6s，准度不降）；
        # 个别模型不认这个参数报 400 时去掉重发。
        body["thinking"] = {"type": "disabled"}
        try:
            return self._send(body, t0)
        except urllib.error.HTTPError as exc:
            if exc.code == 400:
                body.pop("thinking", None)
                return self._send(body, t0)
            raise

    def _send(self, body: dict, t0: float) -> LocateResult:
        req = urllib.request.Request(
            self.base_url + "/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            headers={"Authorization": "Bearer " + self.api_key,
                     "Content-Type": "application/json"})
        text = ""
        for attempt in (0, 1):   # 5xx/网络抖动重试一次
            try:
                with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                    payload = json.loads(resp.read())
                choice = (payload.get("choices") or [{}])[0]
                text = str((choice.get("message") or {}).get("content") or "")
                break
            except urllib.error.HTTPError as exc:
                if exc.code in (429, 500, 502, 503) and attempt == 0:
                    time.sleep(2.0)
                    continue
                detail = ""
                try:
                    detail = str(json.loads(exc.read()).get("error", {}))[:160]
                except Exception:
                    detail = str(exc)[:120]
                return LocateResult(ok=False, raw="", error=f"http_{exc.code}:{detail}",
                                    latency_ms=int((time.monotonic() - t0) * 1000))
            except Exception as exc:
                if attempt == 0:
                    time.sleep(1.0)
                    continue
                return LocateResult(ok=False, raw="", error=f"request:{str(exc)[:120]}",
                                    latency_ms=int((time.monotonic() - t0) * 1000))
        latency = int((time.monotonic() - t0) * 1000)
        parsed = parse_element(text)
        if parsed is None:
            return LocateResult(ok=False, raw=text[:200], latency_ms=latency,
                                error="parse:模型输出解析不出坐标（found=false 或格式不认识）")
        x, y, w, h = parsed
        return LocateResult(ok=True, x=x, y=y, w=w, h=h, raw=text[:200], latency_ms=latency)


def parse_element(text: str) -> tuple[float, float, float, float] | None:
    """模型回答 → (x, y, w, h)。找不到/解析不出返回 None（不猜）。"""
    t = str(text or "")
    t = t.replace("<|begin_of_box|>", "").replace("<|end_of_box|>", "")
    t = re.sub(r"<think>.*?</think>", "", t, flags=re.S)
    t = re.sub(r"```[a-z]*", "", t)
    # 显式 found=false
    if re.search(r'"found"\s*:\s*false', t, re.I):
        return None
    m = re.search(r"\{[^{}]*\}", t, re.S)
    if m:
        try:
            j = json.loads(m.group(0))
            if j.get("found") is False:
                return None
            x, y = j.get("x", j.get("X")), j.get("y", j.get("Y"))
            w, h = j.get("w", j.get("width")), j.get("h", j.get("height"))
            if x is not None and y is not None:
                xf, yf = float(x), float(y)
                wf = float(w) if w is not None else 0.0
                hf = float(h) if h is not None else 0.0
                if wf <= 0 or hf <= 0:
                    # 只有中心点：按小元素估个框（复验用，宽高不影响落点）
                    wf, hf = 24.0, 24.0
                return (xf, yf, wf, hf)
        except Exception:
            pass
    # JSON 无果：bbox 四数（x1,y1,x2,y2）→ 中心+宽高；两数 → 中心+估框
    vals = [float(v) for v in re.findall(r"-?\d+(?:\.\d+)?", t)]
    if len(vals) >= 4 and (abs(vals[2] - vals[0]) > 1 or abs(vals[3] - vals[1]) > 1):
        x1, y1, x2, y2 = vals[0], vals[1], vals[2], vals[3]
        return ((x1 + x2) / 2, (y1 + y2) / 2, abs(x2 - x1), abs(y2 - y1))
    if len(vals) >= 2:
        return (vals[0], vals[1], 24.0, 24.0)
    return None


def _read_image(path: Path) -> tuple[str, str]:
    suffix = Path(path).suffix.lower()
    mime = mimetypes.types_map.get(suffix, "image/png")
    if not mime.startswith("image/"):
        mime = "image/png"
    b64 = base64.b64encode(Path(path).read_bytes()).decode("ascii")
    return b64, mime
