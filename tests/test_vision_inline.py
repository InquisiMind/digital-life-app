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
    # DS V4.1-Flash=多模态（2026-11-14 调研+实配：zhp 配了它却收不到直传图，
    # 根因=名单漏此型号——"V4.1-Flash" 不含旧子串 deepseek-vl/flash）
    assert supports_inline_vision("DeepSeek-V4.1-Flash")
    assert supports_inline_vision("deepseek-v4.1-flash")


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


def test_should_inline_declared_vision_capable(monkeypatch, tmp_path):
    """实例显式声明 vision_capable（配置清单勾「视觉」随选型落）→ 名单外
    型号也直传（2026-11-14 zhp：判定第一层是前端配置，名单只是 auto 兜底）；
    off 档仍最大。"""
    import yaml as _yaml

    import infrastructure.config as ic

    cfg = tmp_path / "app.yaml"
    monkeypatch.setattr(ic, "get_instance_config_path",
                        lambda iid: str(cfg), raising=False)
    cfg.write_text(_yaml.safe_dump({"model": {"vision_capable": True}}), encoding="utf-8")
    assert should_inline("totally-unknown-model", "i1")   # 名单外但声明了
    cfg.write_text(_yaml.safe_dump({"model": {"vision_capable": True,
                                              "vision_inline": "off"}}), encoding="utf-8")
    assert not should_inline("glm-5.3-flash", "i1")       # off 永不直传（最大）
    cfg.write_text(_yaml.safe_dump({"model": {}}), encoding="utf-8")
    assert not should_inline("totally-unknown-model", "i1")  # 未声明走名单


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
    return SimpleNamespace(_wake_prompt_text=prompt, model=model, instance_id="i1",
                         VISION_KEEP_TOOL_ROUNDS=3,
                         _vision_over_cap=lambda payload: False)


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


def test_apply_inline_images_over_cap_swaps_images_for_placeholder(monkeypatch, tmp_path):
    """3 轮保留：超轮次后 wake prompt 里的真图换成占位提示。

    此前这个分支先用后赋 hint_text——带图对话一过 3 个工具轮，第 4 轮请求必抛
    UnboundLocalError，整次唤醒失败（2026-11-19 / 11-27 线上各一次）。既有用例都把
    _vision_over_cap 短路成 False，这个分支从没被跑到。
    """
    p = tmp_path / "a.png"
    p.write_bytes(_png_bytes())
    import domain.lifecycle.runtime_context as rc
    from infrastructure.ai import vision_inline as vi

    monkeypatch.setattr(rc, "get_current_event_images",
                        lambda: ({"path": str(p), "name": "a.png", "kind": "image"},),
                        raising=False)
    monkeypatch.setattr(vi, "vision_id_for", lambda a: "vid-1")
    prompt = "💬 新消息\n发言：zhp：看这张图 [附件·图片] a.png"
    stub = _stub(prompt=prompt)
    stub._vision_over_cap = lambda payload: True
    payload = {"messages": [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": prompt},
        {"role": "assistant", "content": "（已跑 3 个工具轮）"},
    ]}
    _apply(stub, payload)

    content = payload["messages"][1]["content"]
    assert isinstance(content, list) and len(content) == 1, "超轮次不再重发真图"
    assert content[0]["type"] == "text"
    assert content[0]["text"].startswith(prompt)
    assert "vision_id=vid-1" in content[0]["text"] and "sense_image" in content[0]["text"]
    assert payload["messages"][2]["content"] == "（已跑 3 个工具轮）"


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
    """续接会话（主场景）：注入形态收敛后 prompt 恒为 user 消息 → 原地升级
    为 content-parts（text+image_url）；tool_name 通道标签保留。"""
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
        {"role": "user", "content": prompt, "tool_name": "wake_signal"},
    ]}
    _apply(_stub(prompt=prompt), payload)
    upgraded = payload["messages"][1]
    assert upgraded["role"] == "user"
    assert isinstance(upgraded["content"], list)
    assert upgraded["content"][0]["type"] == "text"
    assert prompt in upgraded["content"][0]["text"]
    assert upgraded["content"][1]["type"] == "image_url"
    # 通道标签保留（前端/审计判别用，wire 前由 sanitize 剥）
    assert upgraded.get("tool_name") == "wake_signal"


# ── 视觉直达（2026-11-14）：screen_frame 事件图注入 ─────────────────────────


def test_build_event_images_user_message_with_vision(tmp_path):
    """视觉模型 + 带本地图 payload → 临时 user 消息（text+image_url parts）。"""
    import base64 as b64

    from infrastructure.ai.vision_inline import build_event_images_user_message

    p = tmp_path / "screen_1.png"
    p.write_bytes(b64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="))
    payload = {"source": "computer_screenshot:1", "attachments": [
        {"path": str(p), "name": "screen_1.png", "kind": "image", "attachment_id": "att_x"}]}
    msg = build_event_images_user_message(payload, "glm-5.3-flash", "iid-1")
    assert msg is not None
    assert msg["role"] == "user"
    assert isinstance(msg["content"], list)
    assert msg["content"][0]["type"] == "text"
    assert msg["content"][1]["type"] == "image_url"
    assert msg["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")


def test_build_event_images_user_message_non_vision_returns_none(tmp_path):
    """非视觉模型 → None（零注入，模型靠 hint 走 sense_image 老路）。"""
    import base64 as b64

    from infrastructure.ai.vision_inline import build_event_images_user_message

    p = tmp_path / "screen_1.png"
    p.write_bytes(b64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="))
    payload = {"attachments": [{"path": str(p), "name": "s.png", "kind": "image"}]}
    # 纯文本模型（V4.1-Flash 已进视觉名单——2026-11-14，此前的非视觉样例换掉）
    assert build_event_images_user_message(payload, "deepseek-chat", "iid-1") is None


def test_build_event_images_user_message_no_images_returns_none():
    """无附件/远端 key → None。"""
    from infrastructure.ai.vision_inline import build_event_images_user_message

    assert build_event_images_user_message(
        {"source": "computer_screenshot:1"}, "glm-5.3-flash", "iid-1") is None
    assert build_event_images_user_message(
        {"attachments": [{"path": "feishu:img_x", "name": "x.png", "kind": "image"}]},
        "glm-5.3-flash", "iid-1") is None


# ── 视觉跟随模式（2026-11-14 zhp：源与模式解耦）──────────────────────────
# 源 2026-12-24 迁 infrastructure/ai/vision_sources.py（网关进程也要满表，
# 小满实测破案）；生产由消费口惰性自举，测试直接拉起同款现实
import infrastructure.ai.vision_sources  # noqa: F401,E402

def _patch_cfg(monkeypatch, tmp_path):
    """打源头模块的 get_instance_config_path（vision_inline 函数内懒 import）。"""
    import yaml as _yaml

    import infrastructure.config as ic

    cfg = tmp_path / "app.yaml"
    monkeypatch.setattr(ic, "get_instance_config_path",
                        lambda iid: str(cfg), raising=False)
    return cfg, _yaml


def test_follow_mode_roundtrip(monkeypatch, tmp_path):
    """缺省关/desktop；唯一写口写开→读回真、写关→读回假、源显式落盘。"""
    from infrastructure.ai.vision_inline import follow_mode, set_follow_mode

    cfg, _yaml = _patch_cfg(monkeypatch, tmp_path)
    assert follow_mode("i1") == (False, "desktop")            # 无配置文件
    cfg.write_text(_yaml.safe_dump({"model": {"name": "x"}}), encoding="utf-8")
    assert follow_mode("i1") == (False, "desktop")            # 有配置无 vision 段
    ok, msg = set_follow_mode("i1", True)
    assert ok and "desktop" in msg
    assert follow_mode("i1") == (True, "desktop")
    ok, _ = set_follow_mode("i1", True, source="desktop")
    assert ok
    assert follow_mode("i1") == (True, "desktop")
    set_follow_mode("i1", False)
    assert follow_mode("i1") == (False, "desktop")


def test_set_follow_mode_rejects_unknown_source(monkeypatch, tmp_path):
    from infrastructure.ai.vision_inline import follow_mode, set_follow_mode

    cfg, _yaml = _patch_cfg(monkeypatch, tmp_path)
    cfg.write_text(_yaml.safe_dump({}), encoding="utf-8")
    ok, msg = set_follow_mode("i1", True, source="camera")
    assert not ok and "camera" in msg
    assert follow_mode("i1") == (False, "desktop")            # 拒绝=零落盘


def test_follow_source_registry():
    """注册表语义：注册可取/未注册 None/取帧异常 None/无帧 None。"""
    from infrastructure.ai import vision_inline as vi

    vi.register_follow_source("unit_src", lambda iid: {"path": "/tmp/u.png",
                                                       "name": "u.png", "kind": "image"})
    assert "unit_src" in vi.follow_source_names()
    assert vi.get_follow_frame("unit_src", "i1")["name"] == "u.png"
    assert vi.get_follow_frame("no_such_src", "i1") is None

    def _boom(iid):
        raise RuntimeError("x")

    vi.register_follow_source("boom_src", _boom)
    assert vi.get_follow_frame("boom_src", "i1") is None
    vi.register_follow_source("empty_src", lambda iid: None)
    assert vi.get_follow_frame("empty_src", "i1") is None


def test_desktop_source_registered_by_import():
    """vision_sources 导入即注册 desktop 源（infrastructure 层内聚，网关也满表）。"""
    import infrastructure.ai.vision_sources  # noqa: F401
    from infrastructure.ai.vision_inline import follow_source_names

    assert "desktop" in follow_source_names()


def test_sources_bootstrap_without_import():
    """消费口惰性自举：不预导入源模块，follow_source_names 也该满表
    （2026-12-24 小满破案的网关空表回归）。模拟新进程=摘掉源模块缓存再 reload。"""
    import importlib
    import sys

    from infrastructure.ai import vision_inline as vi

    sys.modules.pop("infrastructure.ai.vision_sources", None)
    importlib.reload(vi)
    assert "desktop" in vi.follow_source_names()
    assert "deskop" in vi.follow_source_names()


def test_build_follow_frame_message_states(monkeypatch, tmp_path):
    """三态：关 / 非视觉脑 / 取不到帧 → None；开+视觉+帧 → 临时 user 消息。"""
    from infrastructure.ai import vision_inline as vi

    cfg, _yaml = _patch_cfg(monkeypatch, tmp_path)
    # 11-18 加了「后台唤醒（无 chat_id）不注入」闸——单测钉一个会话 chat_id
    monkeypatch.setattr("domain.lifecycle.runtime_context.get_current_event_chat_id",
                        lambda: "chat-unit")
    frame = tmp_path / "f.png"
    frame.write_bytes(_png_bytes())
    vi.register_follow_source("unit_src", lambda iid: {"path": str(frame),
                                                       "name": "f.png", "kind": "image"})
    cfg.write_text(_yaml.safe_dump({"vision": {"follow": False}}), encoding="utf-8")
    assert vi.build_follow_frame_message("i1", "glm-5.3-flash") is None
    # 钉 unit_src：不钉会走缺省 desktop 真截屏（首跑实锤，勿让单测碰屏幕）
    cfg.write_text(_yaml.safe_dump({"vision": {"follow": True,
                                               "follow_source": "unit_src"}}),
                   encoding="utf-8")
    assert vi.build_follow_frame_message("i1", "deepseek-chat") is None
    msg = vi.build_follow_frame_message("i1", "glm-5.3-flash")
    assert msg and msg["role"] == "user"
    assert msg["content"][0]["type"] == "text"
    assert "unit_src" in msg["content"][0]["text"]
    assert msg["content"][1]["type"] == "image_url"
    vi.register_follow_source("unit_src", lambda iid: None)
    assert vi.build_follow_frame_message("i1", "glm-5.3-flash") is None


def test_agent_apply_follow_frame_injects(monkeypatch, tmp_path):
    """agent 咽喉：开→帧消息 append 到 payload 尾部（历史零改动）；关→零注入。

    2026-12-23 起取帧走「唤醒级后台预取」：第一次用的时候后台发起、前台最多
    等 1 秒（zhp 定），所以这里用真 agent 壳（SimpleNamespace 没有预取器方法）。
    """
    from infrastructure.ai import vision_inline as vi
    from infrastructure.ai.agent import AIAgent

    cfg, _yaml = _patch_cfg(monkeypatch, tmp_path)
    # 11-18 加了「后台唤醒（无 chat_id）不注入」闸——单测钉一个会话 chat_id
    monkeypatch.setattr("domain.lifecycle.runtime_context.get_current_event_chat_id",
                        lambda: "chat-unit")
    frame = tmp_path / "f.png"
    frame.write_bytes(_png_bytes())
    vi.register_follow_source("unit_src", lambda iid: {"path": str(frame),
                                                       "name": "f.png", "kind": "image"})
    # 钉 unit_src（同 states 测试）：不钉会走缺省 desktop 真截屏——环境一变
    # （TCC/无会话）就静默 None，单测不能依赖屏幕（首跑+复跑两度实锤）
    cfg.write_text(_yaml.safe_dump({"vision": {"follow": True,
                                               "follow_source": "unit_src"}}),
                   encoding="utf-8")
    ag = object.__new__(AIAgent)
    ag.instance_id = "i1"
    ag.model = "glm-5.3-flash"
    ag._follow_pf = None
    payload = {"messages": [{"role": "user", "content": "早前轮次"}]}
    AIAgent._apply_follow_frame(ag, payload)
    tail = payload["messages"][-1]
    assert tail["role"] == "user" and tail["content"][1]["type"] == "image_url"
    assert payload["messages"][0]["content"] == "早前轮次"
    ag._close_follow_prefetch()

    cfg.write_text(_yaml.safe_dump({"vision": {"follow": False}}), encoding="utf-8")
    payload2 = {"messages": [{"role": "user", "content": "早前轮次"}]}
    AIAgent._apply_follow_frame(ag, payload2)
    assert len(payload2["messages"]) == 1
    ag._close_follow_prefetch()


def test_agent_follow_frame_waits_at_most_one_second(monkeypatch, tmp_path):
    """取帧慢（截图卡住）→ 这一轮不带图就走，绝不为看一眼屏幕停住。

    2026-12-23 zhp 定：「最多等 1 秒，没到就不带」。"""
    import time as _time

    import infrastructure.ai.vision_inline as vi
    from infrastructure.ai.agent import AIAgent

    cfg, _yaml = _patch_cfg(monkeypatch, tmp_path)
    monkeypatch.setattr("domain.lifecycle.runtime_context.get_current_event_chat_id",
                        lambda: "chat-unit")
    frame = tmp_path / "f.png"
    frame.write_bytes(_png_bytes())

    def _slow(iid):
        _time.sleep(2.0)
        return {"path": str(frame), "name": "f.png", "kind": "image"}

    vi.register_follow_source("slow_src", _slow)
    cfg.write_text(_yaml.safe_dump({"vision": {"follow": True,
                                               "follow_source": "slow_src"}}),
                   encoding="utf-8")
    ag = object.__new__(AIAgent)
    ag.instance_id = "i1"
    ag.model = "glm-5.3-flash"
    ag._follow_pf = None
    t0 = _time.perf_counter()
    payload = {"messages": [{"role": "user", "content": "早前轮次"}]}
    AIAgent._apply_follow_frame(ag, payload)
    elapsed = _time.perf_counter() - t0
    assert len(payload["messages"]) == 1          # 没到点就不带
    assert elapsed < 1.5, f"等太久了：{elapsed:.2f}s"
    ag._close_follow_prefetch()


# ── 视觉跟随 TTL 自动收起（2026-12-06 zhp「没有自动关闭的设计」）──────────

def _follow_cfg(tmp_path, monkeypatch, vision: dict):
    """实例 app.yaml 指向 tmp 并预写 vision 段，返回配置文件路径。"""
    import yaml as _yaml

    import infrastructure.config as ic

    cfg = tmp_path / "app.yaml"
    cfg.write_text(_yaml.safe_dump({"vision": vision}), encoding="utf-8")
    monkeypatch.setattr(ic, "get_instance_config_path",
                        lambda iid: str(cfg), raising=False)
    return cfg


def test_follow_ttl_auto_closes_after_idle(monkeypatch, tmp_path):
    """follow 开+上次取帧超 TTL → follow_mode 就地写回关闭并返回关态。"""
    import time as _time

    import yaml as _yaml

    from infrastructure.ai import vision_inline as vi

    cfg = _follow_cfg(tmp_path, monkeypatch, {
        "follow": True,
        "follow_source": "desktop",
        "follow_last_used": _time.time() - 3600,   # 1 小时前，> 缺省 30min
    })
    assert vi.follow_mode("i1") == (False, "desktop")
    on_disk = _yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert on_disk["vision"]["follow"] is False    # 配置已写回关闭


def test_follow_ttl_fresh_usage_stays_on(monkeypatch, tmp_path):
    """TTL 窗口内（刚取过帧/存量补记）保持开启；存量无时间戳补记当下。"""
    import time as _time

    import yaml as _yaml

    from infrastructure.ai import vision_inline as vi

    cfg = _follow_cfg(tmp_path, monkeypatch, {
        "follow": True, "follow_last_used": _time.time() - 60,
    })
    assert vi.follow_mode("i1") == (True, "desktop")
    assert _yaml.safe_load(cfg.read_text(encoding="utf-8"))["vision"]["follow"] is True

    # 存量 flag（无时间戳，升级前开的）→ 补记当下，给一个完整窗口，不误杀
    cfg2 = _follow_cfg(tmp_path, monkeypatch, {"follow": True})
    assert vi.follow_mode("i2") == (True, "desktop")
    assert _yaml.safe_load(cfg2.read_text(encoding="utf-8"))["vision"]["follow_last_used"] > 0


def test_follow_ttl_zero_opts_out(monkeypatch, tmp_path):
    """follow_ttl_min=0 显式 opt-out：永不自动收起。"""
    import time as _time

    import yaml as _yaml

    from infrastructure.ai import vision_inline as vi

    cfg = _follow_cfg(tmp_path, monkeypatch, {
        "follow": True, "follow_ttl_min": 0,
        "follow_last_used": _time.time() - 86400 * 30,
    })
    assert vi.follow_mode("i1") == (True, "desktop")
    assert _yaml.safe_load(cfg.read_text(encoding="utf-8"))["vision"]["follow"] is True


def test_set_follow_mode_stamps_ttl(monkeypatch, tmp_path):
    """开启写 follow_last_used；返回文案说清自动收起。"""
    import time as _time

    import yaml as _yaml

    from infrastructure.ai import vision_inline as vi

    vi.register_follow_source("desktop", lambda iid: {"path": "", "name": ""})
    try:
        cfg = _follow_cfg(tmp_path, monkeypatch, {})
        ok, msg = vi.set_follow_mode("i1", True)
        assert ok and "自动收起" in msg
        v = _yaml.safe_load(cfg.read_text(encoding="utf-8"))["vision"]
        assert v["follow"] is True
        assert _time.time() - v["follow_last_used"] < 10
    finally:
        vi._FOLLOW_SOURCES.pop("desktop", None)


def test_prune_keeps_newest_by_timestamp_not_name(tmp_path):
    """混名目录按文件名时间戳排序：刚写出的 desktop 帧不被 follow_deskop_* 顶掉。

    2026-12-24 真机实锤：'1'<'d' 让 follow_<ts>.jpg 在名字序里永远排在
    follow_deskop_*.jpg 前面，旧实现（png/jpg 名单各排各的）把它当「最老」
    当场删除——desktop 帧一落盘就没，跟随预取永远空手、真机 0 张帧文件。"""
    from infrastructure.ai.vision_sources import _prune_follow_frames

    d = tmp_path
    base = 1_798_000_000_000
    for i in range(8):
        (d / f"follow_deskop_{base + i}.jpg").write_bytes(b"x")
    fresh = d / f"follow_{base + 999}.jpg"
    fresh.write_bytes(b"new")

    _prune_follow_frames(d)

    assert fresh.exists(), "最新帧被误删（名字序≠时间序）"
    olds = sorted(d.glob("follow_deskop_*.jpg"))
    assert len(olds) == 7, "顶掉的应该是最老的 deskop 帧"
    assert int(olds[0].stem.rpartition("_")[2]) == base + 1


def test_prefetch_take_rechecks_when_flipped_on_midwake(monkeypatch):
    """唤醒开始时跟随关着 ≠ 整场没图：本轮内被打开（工具/HTTP/前端）也要见帧。

    2026-12-24 zhp「我一说它就应该能打开」：09:15 那问撞上 TTL 自动收起，
    旧实现把「开始时关着」快照成终身放行，本轮翻开关也没帧。"""
    from infrastructure.ai import vision_inline as vi

    pf = vi.FollowPrefetch("iid-x", "m")
    pf._started = True            # 跳过 start()，不真起后台线程
    pf._on = False                # 第一枪报关：跟随关着

    monkeypatch.setattr(vi, "follow_mode", lambda iid: (False, "desktop"))
    assert pf.take(0.01) is None  # 仍关着：立刻放行，不白等

    # 本轮里刚被打开 → 复查翻转 → 补一枪并等到帧
    monkeypatch.setattr(vi, "follow_mode", lambda iid: (True, "desktop"))

    def _fake_capture(self):
        self._on = True
        self._msg = {"role": "user", "content": [{"type": "text", "text": "帧"}]}
        self._event.set()

    monkeypatch.setattr(vi.FollowPrefetch, "_capture", _fake_capture)
    msg = pf.take(0.5)
    assert msg is not None and msg["content"][0]["text"] == "帧"
