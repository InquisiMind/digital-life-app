"""LLM dump 里内联二进制只留引用（2026-12-24 zhp「图片不应该占空间」）。

真机实测 llm_payload_dumps 200MB 里 55MB（27%）是图片 base64；dump 是事后
溯因用的，没有谁从 dump 里取图看。契约：
  - 发给模型的 payload 一个字节不动（只在写盘那份拷贝上换）；
  - 引用带原字节数 + 原字节 sha256（可直接对 attachments 账本的 sha256 列）；
  - OpenAI 式 data URL 与 anthropic 式 base64 source 两种形状都认；
  - 幂等；没有图片时返回原对象（零拷贝）。
"""
from __future__ import annotations

import base64
import hashlib
import json


def _png(n: int = 3000) -> bytes:
    return bytes(range(256)) * (n // 256) + b"\x00" * (n % 256)


def _data_url(raw: bytes, mime: str = "image/png") -> str:
    return f"data:{mime};base64,{base64.b64encode(raw).decode()}"


def test_openai_data_url_becomes_reference_and_original_untouched():
    from infrastructure.ai.agent import _strip_inline_bytes

    raw = _png()
    payload = {"messages": [{"role": "user", "content": [
        {"type": "text", "text": "看这张"},
        {"type": "image_url", "image_url": {"url": _data_url(raw)}},
    ]}]}
    out = _strip_inline_bytes(payload)
    url = out["messages"][0]["content"][1]["image_url"]["url"]
    assert url == (f"data:image/png;base64,[omitted {len(raw)} bytes "
                   f"sha256={hashlib.sha256(raw).hexdigest()}]")
    # 原对象一个字节不动
    assert payload["messages"][0]["content"][1]["image_url"]["url"] == _data_url(raw)
    assert payload is not out


def test_anthropic_base64_source_becomes_reference():
    from infrastructure.ai.agent import _strip_inline_bytes

    raw = _png()
    b64 = base64.b64encode(raw).decode()
    obj = {"type": "image", "source": {
        "type": "base64", "media_type": "image/jpeg", "data": b64}}
    out = _strip_inline_bytes(obj)
    assert out["source"]["data"] == (f"[omitted {len(raw)} bytes "
                                     f"sha256={hashlib.sha256(raw).hexdigest()}]")
    assert obj["source"]["data"] == b64


def test_returns_same_object_when_nothing_to_strip():
    from infrastructure.ai.agent import _strip_inline_bytes

    obj = {"a": [1, "x", {"b": None}], "url": "https://example.invalid/a.png"}
    assert _strip_inline_bytes(obj) is obj


def test_only_changed_path_is_copied():
    """没改动的子树仍是原对象（浅拷贝，不付整份深拷贝的钱）。"""
    from infrastructure.ai.agent import _strip_inline_bytes

    untouched = {"role": "assistant", "content": "好"}
    obj = {"messages": [untouched, {"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": _data_url(_png(64))}}]}]}
    out = _strip_inline_bytes(obj)
    assert out is not obj and out["messages"] is not obj["messages"]
    assert out["messages"][0] is untouched


def test_idempotent_on_reference():
    from infrastructure.ai.agent import _strip_inline_bytes

    obj = {"url": "data:image/png;base64,[omitted 12 bytes sha256=ab]"}
    assert _strip_inline_bytes(obj) is obj


def test_non_image_data_url_is_stripped_too():
    """凡是内联 base64 都只留引用——字节不属于一份给人看的 JSON。"""
    from infrastructure.ai.agent import _strip_inline_bytes

    raw = b"%PDF-1.4" * 100
    out = _strip_inline_bytes({"url": _data_url(raw, "application/pdf")})
    assert out["url"].startswith("data:application/pdf;base64,[omitted ")
    assert base64.b64encode(raw).decode()[:40] not in out["url"]


def _wait_until(pred, timeout_s: float = 5.0) -> None:
    import time

    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if pred():
            return
        time.sleep(0.02)
    raise AssertionError("后台写线程没在期限内落盘")


def test_writer_dumps_reference_not_bytes_and_keeps_usage_backfill(tmp_path):
    """端到端：后台写线程落盘的那份不含 base64；usage 回填那一遍同样；
    内存里发给模型的那份原封不动。"""
    from infrastructure.ai.agent import _submit_dump

    raw = _png()
    b64 = base64.b64encode(raw).decode()
    dump = {"payload": {"messages": [{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}]}]}}
    path = tmp_path / "call_1.json"
    assert _submit_dump(path, dump)
    _wait_until(path.exists)
    text = path.read_text(encoding="utf-8")
    assert b64[:80] not in text and "[omitted" in text
    assert dump["payload"]["messages"][0]["content"][0]["image_url"]["url"].endswith(b64)

    # usage 回填：同一份对象再排一次（与 _record_token_usage 同一走法）
    dump["usage"] = {"prompt_tokens": 29211, "completion_tokens": 300}
    assert _submit_dump(path, dump)
    _wait_until(lambda: '"usage"' in path.read_text(encoding="utf-8"))
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert on_disk["usage"]["prompt_tokens"] == 29211
    assert b64[:80] not in path.read_text(encoding="utf-8")
