"""视觉模型兜底：输出解析、配置读取、请求构造。不联网，urlopen 换成假的。"""

from __future__ import annotations

import io
import json
import urllib.error

import pytest

from perception_helpers import make_frame, make_target
from wechat_perception import vlm_provider
from wechat_perception.errors import ProviderError
from wechat_perception.frame import Frame
from wechat_perception.vlm_provider import VLMConfig, VLMProvider

ENV = {"WX_PERCEPTION_VISION_BASE_URL": "https://example.test/v1/", "WX_PERCEPTION_VISION_API_KEY": "k", "WX_PERCEPTION_VISION_MODEL": "m"}


# ---- 解析 -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        '{"point": [500, 250], "box": null}',
        '```json\n{"point": [500, 250], "box": null}\n```',
        '好的，结果如下：{"point": [500, 250], "box": null} 请查收。',
        '{"note": "a {b} c", "point": [500, 250], "box": null}',
        '结果 {大概} 是：{"point": [500, 250], "box": null}',
        '```\n{"point": [500, 250], "box": null}\n```',
    ],
)
def test_json_object_is_found_in_several_wrappings(raw) -> None:
    assert vlm_provider._extract_json_object(raw)["point"] == [500, 250]


@pytest.mark.parametrize("raw", ["", "找不到", "[1, 2]", '{"point": [1', "```json\n\n```"])
def test_no_json_object_is_an_error(raw) -> None:
    with pytest.raises(ProviderError):
        vlm_provider._extract_json_object(raw)


def test_parse_ground() -> None:
    point, box = vlm_provider.parse_ground('{"point": [500, 250], "box": [100, 100, 900, 900]}')
    assert point == (500.0, 250.0)
    assert box == (100.0, 100.0, 900.0, 900.0)
    assert vlm_provider.parse_ground('{"point": null, "box": null}') == (None, None)
    assert vlm_provider.parse_ground('{"point": [1200, 0], "box": [100, 100, 90, 900]}') == (None, None)
    assert vlm_provider.parse_ground('{"point": ["a", "b"], "box": [1, 2, 3]}') == (None, None)


@pytest.mark.parametrize(
    "raw, expected",
    [("1", True), (" 1\n", True), ("0", False), ("1。", None), ("是", None), ("", None), ("10", None), ("[1]", None)],
)
def test_answer_must_be_exactly_one_or_zero(raw, expected) -> None:
    assert vlm_provider.parse_boolean(raw) is expected


# ---- 配置 -------------------------------------------------------------------------------


def test_config_needs_all_three_values(monkeypatch) -> None:
    for name in list(ENV):
        monkeypatch.delenv(name, raising=False)
    assert VLMConfig.from_env() is None
    monkeypatch.setenv("WX_PERCEPTION_VISION_BASE_URL", "https://example.test/v1")
    assert VLMConfig.from_env() is None
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    config = VLMConfig.from_env()
    assert config is not None
    assert config.base_url == "https://example.test/v1" and config.api_key == "k" and config.model == "m"
    assert config.options == {} and config.timeout == vlm_provider.DEFAULT_TIMEOUT


def test_extra_options_are_merged_into_the_request_body(monkeypatch) -> None:
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("WX_PERCEPTION_VISION_OPTIONS", '{"thinking": {"type": "disabled"}, "max_tokens": 50}')
    config = VLMConfig.from_env()
    assert config is not None and config.options == {"thinking": {"type": "disabled"}, "max_tokens": 50}
    monkeypatch.setenv("WX_PERCEPTION_VISION_OPTIONS", "[1, 2]")
    assert VLMConfig.from_env().options == {}  # type: ignore[union-attr]
    monkeypatch.setenv("WX_PERCEPTION_VISION_OPTIONS", "{broken")
    with pytest.raises(ProviderError):
        VLMConfig.from_env()


# ---- 请求 -------------------------------------------------------------------------------


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        pass


def fake_urlopen(captured: dict, reply: str, status: int = 200):
    def urlopen(request, timeout=None):
        captured["url"] = request.full_url
        captured["headers"] = dict(request.header_items())
        captured["timeout"] = timeout
        captured["body"] = json.loads(request.data.decode("utf-8"))
        return FakeResponse(reply.encode("utf-8"))

    return urlopen


def test_complete_sends_an_openai_style_request(monkeypatch) -> None:
    captured: dict = {}
    reply = json.dumps({"choices": [{"message": {"content": "1"}}]})
    monkeypatch.setattr(vlm_provider.urllib.request, "urlopen", fake_urlopen(captured, reply))
    provider = VLMProvider(VLMConfig("https://example.test/v1", "k", "m", timeout=7.0, options={"max_tokens": 50, "model": "override"}))

    assert provider.complete(image_base64="QUJD", prompt="问题") == "1"
    assert captured["url"] == "https://example.test/v1/chat/completions"
    assert captured["headers"]["Authorization"] == "Bearer k"
    assert captured["headers"]["Content-type"] == "application/json"
    assert captured["timeout"] == 7.0
    body = captured["body"]
    assert body["model"] == "override" and body["max_tokens"] == 50 and body["temperature"] == 0
    content = body["messages"][0]["content"]
    assert content[0]["image_url"]["url"] == "data:image/png;base64,QUJD"
    assert content[1]["text"] == "问题"


def test_http_and_network_failures_are_reported(monkeypatch) -> None:
    provider = VLMProvider(VLMConfig("https://example.test/v1", "k", "m"))

    def raise_http(request, timeout=None):
        raise urllib.error.HTTPError(request.full_url, 401, "Unauthorized", {}, io.BytesIO(b'{"error":"bad key"}'))

    monkeypatch.setattr(vlm_provider.urllib.request, "urlopen", raise_http)
    with pytest.raises(ProviderError, match="401"):
        provider.complete(image_base64="QUJD", prompt="问题")

    def raise_url(request, timeout=None):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(vlm_provider.urllib.request, "urlopen", raise_url)
    with pytest.raises(ProviderError, match="connection refused"):
        provider.complete(image_base64="QUJD", prompt="问题")


@pytest.mark.parametrize(
    "reply, expected",
    [
        ({"choices": [{"message": {"content": ["", {"type": "text", "text": "答"}, {"type": "image_url"}]}}]}, "答"),
        ({"choices": [{"message": {"content": "  "}}]}, ProviderError),
        ({"choices": []}, ProviderError),
        ({"unexpected": True}, ProviderError),
        ("not json", ProviderError),
        ({"choices": [{"message": {"content": None}}]}, ProviderError),
    ],
)
def test_reply_shapes(monkeypatch, reply, expected) -> None:
    text = reply if isinstance(reply, str) else json.dumps(reply)
    monkeypatch.setattr(vlm_provider.urllib.request, "urlopen", fake_urlopen({}, text))
    provider = VLMProvider(VLMConfig("https://example.test/v1", "k", "m"))
    if isinstance(expected, str):
        assert provider.complete(image_base64="QUJD", prompt="问题") == expected
    else:
        with pytest.raises(ProviderError):
            provider.complete(image_base64="QUJD", prompt="问题")


# ---- 定位与判定 -------------------------------------------------------------------------


def fake_provider(monkeypatch, reply: str) -> VLMProvider:
    monkeypatch.setattr(Frame, "crop_png_base64", lambda self, box, max_side=900: ("QUJD", 100, 50))
    provider = VLMProvider(VLMConfig("https://example.test/v1", "k", "m"))
    monkeypatch.setattr(provider, "complete", lambda **kwargs: reply)
    return provider


def a_frame() -> Frame:
    return make_frame(__import__("numpy").zeros((40, 60, 4), dtype="uint8"), make_target(30, 20, origin=(100.0, 200.0)))


def test_ground_maps_normalized_coordinates_back_into_the_box(monkeypatch) -> None:
    provider = fake_provider(monkeypatch, '{"point": [500, 200], "box": [0, 0, 1000, 1000]}')
    result = provider.ground(a_frame(), (100, 200, 130, 220), "聊天按钮")
    assert result.ok and result.source == "vlm" and result.confidence == 0.6
    assert result.data.points["target"] == (115.0, 204.0)
    assert result.data.boxes["target"] == (100.0, 200.0, 130.0, 220.0)
    assert result.detail["sent_size"] == [100, 50]


def test_pick_chat_entry_answers_element_id(monkeypatch) -> None:
    """元素表协议：模型只回答元素编号；表和分区进提示词，坐标不由模型给。"""
    seen: list[str] = []
    provider = VLMProvider(VLMConfig("https://example.test/v1", "k", "m"))
    table = [
        {"id": "e1", "section": "联系人区", "text": "功能"},
        {"id": "e2", "section": "联系人区", "text": "文件传输助手"},
        {"id": "e3", "section": "网页建议区", "text": "文件传输助手京东购物"},
    ]

    def complete(*, image_base64, prompt):
        seen.append(prompt)
        return "ELEMENT: e2"

    monkeypatch.setattr(provider, "complete", complete)
    result = provider.pick_chat_entry(a_frame(), (100, 200, 130, 220), "文件传输助手", table)
    assert result.ok and result.data["element"] == "e2" and result.data["raw"] == "ELEMENT: e2"
    assert "e1 [联系人区] 功能" in seen[0] and "e3 [网页建议区]" in seen[0]
    assert "「文件传输助手」" in seen[0] and "网页搜索建议" in seen[0] and "ELEMENT:" in seen[0]

    none_case = VLMProvider(VLMConfig("https://example.test/v1", "k", "m"))
    monkeypatch.setattr(none_case, "complete", lambda *, image_base64, prompt: "NONE")
    miss = none_case.pick_chat_entry(a_frame(), (100, 200, 130, 220), "文件传输助手", table)
    assert not miss.ok and miss.data["element"] == ""

    loose = VLMProvider(VLMConfig("https://example.test/v1", "k", "m"))
    monkeypatch.setattr(loose, "complete", lambda *, image_base64, prompt: "我觉得应该选 e3 那一条")
    sloppy = loose.pick_chat_entry(a_frame(), (100, 200, 130, 220), "文件传输助手", table)
    assert sloppy.ok and sloppy.data["element"] == "e3"   # 没守格式也给兜出来，原话留账


def test_ground_reports_when_nothing_was_found(monkeypatch) -> None:
    provider = fake_provider(monkeypatch, '{"point": null, "box": null}')
    result = provider.ground(a_frame(), (100, 200, 130, 220), "聊天按钮")
    assert not result.ok and "聊天按钮" in result.error


def test_ask_only_accepts_one_or_zero(monkeypatch) -> None:
    box = (100, 200, 130, 220)
    assert fake_provider(monkeypatch, "1").ask(a_frame(), box, "这是聊天窗口的标题吗？").data.value is True
    refused = fake_provider(monkeypatch, "是的").ask(a_frame(), box, "这是聊天窗口的标题吗？")
    assert not refused.ok and refused.data.value is None and refused.confidence == 0.0


def test_prompts(monkeypatch) -> None:
    seen: list[str] = []
    monkeypatch.setattr(Frame, "crop_png_base64", lambda self, box, max_side=900: ("QUJD", 100, 50))
    provider = VLMProvider(VLMConfig("https://example.test/v1", "k", "m"))

    def complete(*, image_base64, prompt):
        seen.append(prompt)
        return '{"point": null, "box": null}' if "point" in prompt else "0"

    monkeypatch.setattr(provider, "complete", complete)
    provider.ground(a_frame(), (100, 200, 130, 220), "发送")
    assert "「发送」" in seen[0] and "0 到 1000" in seen[0]
    provider.ask(a_frame(), (100, 200, 130, 220), "输入框是空的吗？\n")
    assert seen[1] == "输入框是空的吗？" + vlm_provider.ASK_SUFFIX

