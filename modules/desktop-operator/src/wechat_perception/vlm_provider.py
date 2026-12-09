"""视觉模型兜底：定位与是非判定。只在无障碍树和像素都给不出结果时才用。

对应识流的两个慢能力：视觉定位（"某个东西在哪个点"）和视觉判定（回答 1 或 0）。走 OpenAI 兼容的
chat/completions 接口，用标准库发请求，不引入 HTTP 依赖，也不依赖任何宿主应用。

输入构造沿用识流的纪律：能裁就裁、长边不超过 900 像素、坐标用所发图片的千分比、结果回到调用方后还要过
validate 里的位置校验。
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

from wechat_perception.errors import ProviderError
from wechat_perception.frame import Frame
from wechat_perception.types import Ask, Box, Ground, Point, Result

logger = logging.getLogger(__name__)

ENV_PREFIX = "WX_PERCEPTION_VISION"
DEFAULT_TIMEOUT = 60.0

GROUND_PROMPT = (
    "在图中找到「{target}」。坐标用所给图片宽高的千分比表示：原点在左上角，x 向右，y 向下，范围 0 到 1000。\n"
    "只输出一行 JSON，不要解释：\n"
    '{{"point": [x, y] 或 null, "box": [left, top, right, bottom] 或 null}}\n'
    "找不到时 point 和 box 都给 null。"
)
SEARCH_ENTRY_PROMPT = (
    "这是微信电脑版的搜索下拉截图。下面是截图里可点条目的元素表（自上而下，格式：id [分区] 识别文本）：\n"
    "{table}\n"
    "下拉的分区语义（通用常识，按它判断）：\n"
    "· 联系人区（最常使用/联系人/群聊/最近使用这些标题下）：点击直接打开与该联系人的会话。\n"
    "· 聊天记录区：「聊天记录」标题之下，是历史消息命中——点击打开的是搜索聊天记录面板，不进入会话。\n"
    "· 网页建议区：「搜索网络结果」标题之下，是网页搜索建议，点击打开网页搜索。\n"
    "任务：选出点击后能打开与「{name}」的会话的那一条（联系人、群聊、官方账号或功能入口）。\n"
    "搜索词常常只是全名的一部分（如搜「摸鱼人」，联系人行的显示名是「摸鱼人张三三」）：\n"
    "联系人区里识别文本与搜索词相同、以搜索词开头或包含搜索词的行，就是目标，选它，不要因为名字更长而回答 NONE。\n"
    "只输出一行，格式：ELEMENT: e编号（例如 ELEMENT: e2）。表里没有合适的就输出 NONE。"
)
ASK_SUFFIX = "\n只返回数字1或0。"


@dataclass(frozen=True)
class VLMConfig:
    base_url: str
    api_key: str
    model: str
    timeout: float = DEFAULT_TIMEOUT
    # 随请求附带的额外字段。例如智谱的模型可设 {"thinking": {"type": "disabled"}}，否则思考会吃光输出。
    options: dict = field(default_factory=dict)

    @classmethod
    def from_env(cls, prefix: str = ENV_PREFIX) -> "VLMConfig | None":
        """三项都配了才返回配置，否则为 None，表示不启用视觉模型兜底。"""
        base_url = os.environ.get(f"{prefix}_BASE_URL", "").strip()
        api_key = os.environ.get(f"{prefix}_API_KEY", "").strip()
        model = os.environ.get(f"{prefix}_MODEL", "").strip()
        if not (base_url and api_key and model):
            return None
        options: dict = {}
        raw_options = os.environ.get(f"{prefix}_OPTIONS", "").strip()
        if raw_options:
            try:
                loaded = json.loads(raw_options)
            except ValueError as exc:
                raise ProviderError(f"{prefix}_OPTIONS 不是合法的 JSON：{exc}") from exc
            if isinstance(loaded, dict):
                options = loaded
        return cls(base_url=base_url.rstrip("/"), api_key=api_key, model=model, options=options)


def _extract_json_object(raw: str) -> dict:
    """从模型的回答里取出第一个能解析成对象的 JSON。模型爱在前后加解释，甚至带一对没用的花括号，所以逐个"{"试。"""
    text = raw.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, flags=re.S)
    if fence:
        text = fence.group(1).strip()
    decoder = json.JSONDecoder()
    for start in (index for index, char in enumerate(text) if char == "{"):
        try:
            loaded, _ = decoder.raw_decode(text, start)
        except ValueError:
            continue
        if isinstance(loaded, dict):
            return loaded
    raise ProviderError("视觉模型没有按要求返回 JSON")


def _as_point(value) -> tuple[float, float] | None:
    if isinstance(value, (list, tuple)) and len(value) >= 2:
        try:
            x, y = float(value[0]), float(value[1])
        except (TypeError, ValueError):
            return None
        if 0 <= x <= 1000 and 0 <= y <= 1000:
            return (x, y)
    return None


def _as_box(value) -> tuple[float, float, float, float] | None:
    if isinstance(value, (list, tuple)) and len(value) >= 4:
        try:
            coords = [float(v) for v in value[:4]]
        except (TypeError, ValueError):
            return None
        left, top, right, bottom = coords
        if all(0 <= c <= 1000 for c in coords) and right > left and bottom > top:
            return (left, top, right, bottom)
    return None


def parse_ground(raw: str) -> tuple[tuple[float, float] | None, tuple[float, float, float, float] | None]:
    """解析定位回答，返回 (千分比点, 千分比框)。找不到时都是 None；格式不对时抛 ProviderError。"""
    loaded = _extract_json_object(raw)
    return _as_point(loaded.get("point")), _as_box(loaded.get("box"))


def parse_boolean(raw: str) -> bool | None:
    """是非回答必须严格等于 1 或 0，其余一律当作没回答。"""
    text = raw.strip()
    if text == "1":
        return True
    if text == "0":
        return False
    return None


class VLMProvider:
    def __init__(self, config: VLMConfig) -> None:
        self.config = config

    def complete(self, *, image_base64: str, prompt: str) -> str:
        payload: dict = {
            "model": self.config.model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{image_base64}"}},
                        {"type": "text", "text": prompt},
                    ],
                }
            ],
            "temperature": 0,
            "max_tokens": 600,
        }
        payload.update(self.config.options)
        request = urllib.request.Request(
            f"{self.config.base_url}/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.config.api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.config.timeout) as response:
                body = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            raise ProviderError(f"视觉模型接口返回 HTTP {exc.code}：{detail}") from exc
        except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
            raise ProviderError(f"视觉模型接口调用失败：{exc}") from exc
        try:
            content = body["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ProviderError(f"视觉模型返回结构异常：{str(body)[:200]}") from exc
        if isinstance(content, list):
            content = "\n".join(
                str(part.get("text", "")) for part in content if isinstance(part, dict) and part.get("type") == "text"
            )
        text = (content or "").strip()
        if not text:
            raise ProviderError("视觉模型返回空内容")
        return text

    def ground(self, frame: Frame, box: Box, target: str) -> Result[Ground]:
        started = time.perf_counter()
        image_base64, sent_w, sent_h = frame.crop_png_base64(box)
        raw = self.complete(image_base64=image_base64, prompt=GROUND_PROMPT.format(target=target))
        return self._assemble_ground(frame, box, raw, started, sent_w, sent_h, f"视觉模型没有在图里找到「{target}」")

    def pick_chat_entry(self, frame: Frame, box: Box, name: str, table: list[dict]) -> Result:
        """元素表协议：模型只回答元素编号（ELEMENT: eN），坐标由调用方的元素表给出，
        模型做判断不做定位（12-09 用户定的协议）。table 是 [{id, section, text}]。"""
        started = time.perf_counter()
        image_base64, sent_w, sent_h = frame.crop_png_base64(box)
        listing = "\n".join(f"{item['id']} [{item['section']}] {item['text']}" for item in table)
        raw = self.complete(image_base64=image_base64, prompt=SEARCH_ENTRY_PROMPT.format(table=listing, name=name))
        match = re.search(r"ELEMENT:\s*(e\d+)", raw, re.IGNORECASE) or re.search(r"\b(e\d+)\b", raw)
        element = match.group(1) if match else ""
        return Result(
            ok=bool(element),
            data={"element": element, "raw": raw[:300]},
            source="vlm",
            confidence=0.6 if element else 0.0,
            frame_id=frame.frame_id,
            elapsed_ms=int((time.perf_counter() - started) * 1000),
            error="" if element else "视觉模型没按格式给出元素编号",
            detail={"sent_size": [sent_w, sent_h], "raw": raw[:200]},
        )

    def _assemble_ground(
        self, frame: Frame, box: Box, raw: str, started: float, sent_w: int, sent_h: int, miss: str
    ) -> Result[Ground]:
        point, rect = parse_ground(raw)
        ground = Ground()
        if point is not None:
            ground.points["target"] = frame.normalized_to_global(box, point[0], point[1])
        if rect is not None:
            corners: list[Point] = [
                frame.normalized_to_global(box, rect[0], rect[1]),
                frame.normalized_to_global(box, rect[2], rect[3]),
            ]
            ground.boxes["target"] = (corners[0][0], corners[0][1], corners[1][0], corners[1][1])
        found = point is not None or rect is not None
        return Result(
            ok=found,
            data=ground,
            source="vlm",
            confidence=0.6 if found else 0.0,
            frame_id=frame.frame_id,
            elapsed_ms=int((time.perf_counter() - started) * 1000),
            error="" if found else miss,
            detail={"sent_size": [sent_w, sent_h], "raw": raw[:200]},
        )

    def ask(self, frame: Frame, box: Box, question: str) -> Result[Ask]:
        started = time.perf_counter()
        image_base64, sent_w, sent_h = frame.crop_png_base64(box)
        raw = self.complete(image_base64=image_base64, prompt=question.rstrip() + ASK_SUFFIX)
        value = parse_boolean(raw)
        return Result(
            ok=value is not None,
            data=Ask(value=value, raw=raw[:200]),
            source="vlm",
            confidence=0.8 if value is not None else 0.0,
            frame_id=frame.frame_id,
            elapsed_ms=int((time.perf_counter() - started) * 1000),
            error="" if value is not None else "视觉模型没有严格回答 1 或 0",
            detail={"sent_size": [sent_w, sent_h]},
        )
