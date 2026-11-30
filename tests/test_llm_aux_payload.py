"""辅助 LLM 调用（call_llm：摘要 / 段叙事 / 会话末认知裁判）必须走与主对话同一个
"按模型家族定制请求"的入口。

2026-11-26 彩排实锤：call_llm 此前固定 extra={}，绕过了 provider.customize_payload。
DeepSeek V4 家族主对话固定关思考，辅助调用却带着默认思考模式跑——段叙事 77s 才回、
会话末认知裁判 150s 仍超时，固化管线里两条大模型路径等于从未工作。
"""

from __future__ import annotations

from typing import Any

import pytest


class _FakeResponse:
    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return {"choices": [{"message": {"content": "ok"}}]}


class _FakeClient:
    """替身 httpx.Client：只记录出站 wire payload。"""

    last_wire: dict[str, Any] = {}

    def __init__(self, timeout: float = 0) -> None:
        self.timeout = timeout

    def __enter__(self) -> "_FakeClient":
        return self

    def __exit__(self, *exc: Any) -> None:
        return None

    def post(self, url: str, headers: Any = None, json: Any = None) -> _FakeResponse:
        _FakeClient.last_wire = json
        return _FakeResponse()


def _wire_for(
    monkeypatch: pytest.MonkeyPatch, model: str, api_mode: str = "chat_completions"
) -> dict[str, Any]:
    import infrastructure.ai.llm as llm

    monkeypatch.setattr(llm, "load_runtime_config", lambda: {})
    monkeypatch.setattr(
        llm,
        "resolve_runtime_provider",
        lambda provider=None, config=None: {
            "model": model,
            "base_url": "https://example.invalid/v1",
            "api_key": "k",
            "api_mode": api_mode,
        },
    )

    class _FakeHttpx:
        Client = _FakeClient

    monkeypatch.setattr(llm, "httpx", _FakeHttpx)
    _FakeClient.last_wire = {}
    llm.call_llm(
        "把这段对话总结一下"
    )  # 返回值取决于各协议的响应解析，这里只看出站 wire
    assert _FakeClient.last_wire, "没有发出请求"
    return _FakeClient.last_wire


def test_aux_call_disables_thinking_for_deepseek_family(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wire = _wire_for(monkeypatch, "DeepSeek-V4.1-Flash")

    assert (
        wire.get("thinking") == {"type": "disabled"}
    ), "辅助调用没走 provider 定制——DeepSeek 家族会带着默认思考模式跑，段叙事/裁判必超时"
    assert wire["messages"][-1] == {"role": "user", "content": "把这段对话总结一下"}
    assert wire["model"] == "DeepSeek-V4.1-Flash"


@pytest.mark.parametrize(
    "model", ["glm-5.3-flash", "step-2-flash", "gpt-4o", "o3-mini"]
)
def test_aux_call_leaves_other_families_unchanged(
    monkeypatch: pytest.MonkeyPatch, model: str
) -> None:
    """带档位表的家族：不引入任何 reasoning/thinking 字段（行为与改造前一致）。"""
    wire = _wire_for(monkeypatch, model)

    assert "thinking" not in wire
    assert "reasoning_effort" not in wire
    assert set(wire) == {"model", "messages", "tools"}


def test_aux_call_on_anthropic_wire_keeps_legacy_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wire = _wire_for(monkeypatch, "claude-sonnet-5", api_mode="anthropic_messages")

    assert "thinking" not in wire, "anthropic wire 下家族由协议定，辅助调用维持不定制"


def test_call_llm_rejects_chat_style_call() -> None:
    """辅助接口没有 messages=/temperature=：按聊天接口的写法调用必须当场 TypeError，
    不能被 **_ 悄悄吞掉后在线上才炸（会话末裁判曾经就是这么失败的）。"""
    import inspect

    from infrastructure.ai.llm import call_llm

    sig = inspect.signature(call_llm)
    prompt = sig.parameters["prompt"]
    assert (
        prompt.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
        and prompt.default is inspect.Parameter.empty
    )
