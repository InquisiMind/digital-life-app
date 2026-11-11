"""⑤图片直传（2026-11-06）单测：型号判定 / 装载 / agent payload 转换。

锁定 zhp 定稿语义：直传得看模型类型——支持才转 image_url content-parts，
不支持或无图时 payload 字节级零改动（sense_image 兜底不受影响）。
"""

from __future__ import annotations

import base64
from pathlib import Path
from types import SimpleNamespace

import pytest

from infrastructure.ai.vision_inline import (
    MAX_IMAGE_BYTES,
    load_image_parts,
    should_inline,
    supports_inline_vision,
)


# ── 型号判定 ─────────────────────────────────────────────────────────────

def test_supports_inline_vision_model_table():
    # 支持名单：GLM 视觉系 + zhp 实测的 glm-5.3-flash + 通用视觉标记
    assert supports_inline_vision("glm-5.3-flash")
    assert supports_inline_vision("glm-4.6v")
    assert supports_inline_vision("GLM-5V")
    assert supports_inline_vision("qwen-vl-max")
    assert supports_inline_vision("gpt-4o")
    # 纯文本模型不支持
    assert not supports_inline_vision("glm-5.3")
    assert not supports_inline_vision("glm-4.5-air")
    assert not supports_inline_vision("deepseek-chat")


def test_should_inline_three_modes(monkeypatch, tmp_path):
    cfg = tmp_path / "app.yaml"
    import yaml as _yaml

    # patch infrastructure.config.get_instance_config_path（模块内 from-import
    # 拿的是函数引用，必须打源头模块才生效）
    def _patch_cfg(mode: str) -> None:
        cfg.write_text(_yaml.safe_dump({"model": {"vision_inline": mode}}),
                       encoding="utf-8")
        import infrastructure.config as ic
        monkeypatch.setattr(ic, "get_instance_config_path",
                            lambda iid: str(cfg), raising=False)

    _patch_cfg("on")
    assert should_inline("deepseek-chat", "i1")       # on 强制直传
    _patch_cfg("off")
    assert not should_inline("glm-5.3-flash", "i1")   # off 永不直传
    _patch_cfg("auto")
    assert should_inline("glm-5.3-flash", "i1")
    assert not should_inline("glm-5.3", "i1")          # auto 按型号名单


# ── 图片装载 ─────────────────────────────────────────────────────────────

def _png_bytes() -> bytes:
    # 1x1 红点 PNG（真实字节，非伪造头）
    return base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")


def test_load_image_parts_happy_path(tmp_path):
    p = tmp_path / "shot.png"
    p.write_bytes(_png_bytes())
    parts, hints = load_image_parts([{"path": str(p), "name": "shot.png", "kind": "image"}])
    assert hints == []
    assert len(parts) == 1
    assert parts[0]["type"] == "image_url"
    assert parts[0]["image_url"]["url"].startswith("data:image/png;base64,")


def test_load_image_parts_skips_and_hints(tmp_path):
    big = tmp_path / "big.png"
    big.write_bytes(b"\x89PNG" + b"0" * (MAX_IMAGE_BYTES + 1))   # 超大
    missing = tmp_path / "ghost.png"
    feishu_key = "feishu:img_v3_xxx"                              # 远端 key 无本地文件
    parts, hints = load_image_parts([
        {"path": str(big), "name": "big.png", "kind": "image"},
        {"path": str(missing), "name": "ghost.png", "kind": "image"},
        {"path": feishu_key, "name": "feishu.png", "kind": "image"},
        {"path": str(tmp_path / "doc.txt"), "name": "doc.txt", "kind": "file"},
    ])
    assert parts == []                    # 没有一张能直传
    assert len(hints) == 3                # 超大/缺失/远端 key 三条提示；txt 静默跳过
    assert any("过大" in h for h in hints)
    assert any("无本地文件" in h for h in hints)


# ── agent payload 转换（_apply_inline_images 咽喉语义）─────────────────────

def _apply(stub, payload):
    from infrastructure.ai.agent import AIAgent
    return AIAgent._apply_inline_images(stub, payload)


def _stub(model="glm-5.3-flash", prompt="💬 新消息\n发言：zhp：看这张图 [附件·图片] a.png"):
    return SimpleNamespace(_wake_prompt_text=prompt, model=model, instance_id="i1")


def test_apply_inline_images_converts_wake_message(monkeypatch, tmp_path):
    p = tmp_path / "a.png"
    p.write_bytes(_png_bytes())
    import domain.lifecycle.runtime_context as rc
    monkeypatch.setattr(rc, "get_current_event_images",
                        lambda: ({"path": str(p), "name": "a.png", "kind": "image"},),
                        raising=False)
    payload = {"messages": [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "早前轮次"},
        {"role": "assistant", "content": "好"},
        {"role": "user", "content": _stub().prompt if False else "💬 新消息\n发言：zhp：看这张图 [附件·图片] a.png"},
    ]}
    _apply(_stub(), payload)
    content = payload["messages"][-1]["content"]
    assert isinstance(content, list)
    assert content[0]["type"] == "text"
    assert content[1]["type"] == "image_url"
    # 其他消息不受影响
    assert payload["messages"][1]["content"] == "早前轮次"


def test_apply_inline_images_noop_cases(monkeypatch):
    import domain.lifecycle.runtime_context as rc
    from infrastructure.ai import vision_inline as vi

    prompt = "💬 新消息"
    # 无图：零改动
    monkeypatch.setattr(rc, "get_current_event_images", lambda: (), raising=False)
    payload0 = {"messages": [{"role": "user", "content": prompt}]}
    _apply(_stub(), payload0)
    assert payload0["messages"][0]["content"] == prompt

    # 型号不支持：零改动（哪怕有图）
    monkeypatch.setattr(rc, "get_current_event_images",
                        lambda: ({"path": "/tmp/x.png", "name": "x", "kind": "image"},),
                        raising=False)
    monkeypatch.setattr(vi, "should_inline", lambda m, iid: False)
    payload1 = {"messages": [{"role": "user", "content": prompt}]}
    _apply(_stub(model="glm-5.3"), payload1)
    assert payload1["messages"][0]["content"] == prompt


def test_apply_inline_images_vision_off_via_config(monkeypatch, tmp_path):
    """off 档：有图也不转（端到端走配置而非 monkeypatch should_inline）。"""
    import base64 as b64
    import yaml as _yaml

    import domain.lifecycle.runtime_context as rc
    import infrastructure.config as ic

    cfg = tmp_path / "app.yaml"
    cfg.write_text(_yaml.safe_dump({"model": {"vision_inline": "off"}}), encoding="utf-8")
    monkeypatch.setattr(ic, "get_instance_config_path", lambda iid: str(cfg), raising=False)
    p = tmp_path / "a.png"
    p.write_bytes(b64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="))
    monkeypatch.setattr(rc, "get_current_event_images",
                        lambda: ({"path": str(p), "name": "a.png", "kind": "image"},),
                        raising=False)
    prompt = "看图"
    payload = {"messages": [{"role": "user", "content": prompt}]}
    _apply(_stub(model="glm-5.3-flash", prompt=prompt), payload)
    assert payload["messages"][0]["content"] == prompt


def test_apply_inline_images_continuation_wake_signal(monkeypatch, tmp_path):
    """续接会话（主场景）：prompt 在 wake_signal tool 消息里 → 后插轻量图 user 消息。"""
    import base64 as b64

    import domain.lifecycle.runtime_context as rc

    p = tmp_path / "a.png"
    p.write_bytes(b64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="))
    monkeypatch.setattr(rc, "get_current_event_images",
                        lambda: ({"path": str(p), "name": "a.png", "kind": "image"},),
                        raising=False)
    prompt = "💬 新消息\n发言：zhp：看图"
    payload = {"messages": [
        {"role": "user", "content": "旧 turn"},
        {"role": "assistant", "content": None,
         "tool_calls": [{"id": "sys_001", "type": "function",
                         "function": {"name": "wake_signal", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "sys_001", "name": "wake_signal", "content": prompt},
    ]}
    _apply(_stub(prompt=prompt), payload)
    injected = payload["messages"][3]
    assert injected["role"] == "user"
    assert isinstance(injected["content"], list)
    assert injected["content"][1]["type"] == "image_url"
    # wake_signal 本体保持纯文本（正文不重复）
    assert payload["messages"][2]["content"] == prompt
