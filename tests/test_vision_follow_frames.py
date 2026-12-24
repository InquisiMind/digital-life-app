"""视觉跟随「带最近几帧」（2026-12-24 zhp「当成一个配置项，决定它是单图片还是
放视频帧」「当它启动的时候就滚动」）。

锁定：
  - follow_frames 缺省 1=单图，行为与从前一致；配置怎么乱写都夹在安全区间；
  - 多帧：向源要最近 N 帧，排进**同一条**消息（旧→新），文字只说事实；
    要不到就退回现拍一张——多帧模式永远不比单图差；
  - 开关与滚动采集对齐：开着且多帧→叫它拍；从多帧关掉/退回单图→收工；
    单图实例从头到尾不碰采集；
  - 帧组不占随消息图片那 3 张的额度；接口能读能改帧数。
"""
from __future__ import annotations

import base64
import time
from pathlib import Path

import pytest

import infrastructure.ai.vision_sources  # noqa: F401,E402  同款现实：内置源注册进表
from infrastructure.ai import vision_inline as vi

VISION_MODEL = "glm-5.3-flash"


def _patch_cfg(monkeypatch, tmp_path):
    import yaml as _yaml

    import infrastructure.config as ic

    cfg = tmp_path / "app.yaml"
    monkeypatch.setattr(ic, "get_instance_config_path", lambda iid: str(cfg), raising=False)
    return cfg, _yaml


@pytest.fixture(autouse=True)
def _chat_context(monkeypatch):
    # 多帧注入只发生在有对话语境的交互轮——钉一个会话 chat_id
    monkeypatch.setattr("domain.lifecycle.runtime_context.get_current_event_chat_id",
                        lambda: "chat-unit")


@pytest.fixture
def frames(tmp_path):
    """四张不同的小图；名字按时间从旧到新。"""
    out = []
    for i, name in enumerate(("t0.png", "t1.png", "t2.png", "t3.png")):
        p = tmp_path / name
        p.write_bytes(f"frame-{i}".encode())
        out.append(p)
    return out


class FakeSource:
    """会滚动的替身源：现拍一张 / 给最近 N 帧 / 被叫起、被叫停，全记账。"""

    def __init__(self, frames, rolling=None):
        self.frames = frames
        self.rolling_result = rolling
        self.frame_calls = 0
        self.rolling_calls: list[tuple[int, float]] = []
        self.on_calls: list[float] = []
        self.off_calls = 0

    def frame(self, iid):
        self.frame_calls += 1
        return {"path": str(self.frames[-1]), "name": self.frames[-1].name, "kind": "image"}

    def rolling(self, iid, count, *, fps):
        self.rolling_calls.append((count, fps))
        return self.rolling_result() if callable(self.rolling_result) else self.rolling_result

    def roll_on(self, iid, fps):
        self.on_calls.append(fps)

    def roll_off(self, iid):
        self.off_calls += 1

    def register(self, name="roll_src"):
        vi.register_follow_source(name, self.frame, rolling=self.rolling,
                                  roll_on=self.roll_on, roll_off=self.roll_off)
        return self


def _group(frames, ages):
    """采集进程那种帧清单：旧→新，带距今秒数。"""
    return [{"path": str(p), "name": p.name, "kind": "image", "age_s": a}
            for p, a in zip(frames, ages)]


def _image_payloads(msg):
    out = []
    for part in msg["content"]:
        if part["type"] == "image_url":
            out.append(base64.b64decode(part["image_url"]["url"].split(",", 1)[1]))
    return out


def _write(cfg, yaml, vision):
    cfg.write_text(yaml.safe_dump({"model": {"vision_capable": True}, "vision": vision}),
                   encoding="utf-8")


# ── 缺省=单图 ─────────────────────────────────────────────────────────────

def test_default_is_single_frame_even_if_source_can_roll(monkeypatch, tmp_path, frames):
    cfg, yaml = _patch_cfg(monkeypatch, tmp_path)
    src = FakeSource(frames, rolling=lambda: _group(frames, [3, 2, 1, 0.4])).register()
    _write(cfg, yaml, {"follow": True, "follow_source": "roll_src"})
    msg = vi.follow_frame_and_mode("i1", VISION_MODEL)[1]
    assert msg is not None and len(_image_payloads(msg)) == 1
    assert _image_payloads(msg) == [b"frame-3"]           # 现拍的那张
    assert "实时画面" in msg["content"][0]["text"]
    assert src.rolling_calls == [] and src.frame_calls == 1


def test_source_without_rolling_is_fine_in_frames_mode(monkeypatch, tmp_path, frames):
    cfg, yaml = _patch_cfg(monkeypatch, tmp_path)
    vi.register_follow_source("plain_src", lambda iid: {"path": str(frames[0]), "name": "t0.png",
                                                        "kind": "image"})
    _write(cfg, yaml, {"follow": True, "follow_source": "plain_src", "follow_frames": 4})
    msg = vi.follow_frame_and_mode("i1", VISION_MODEL)[1]
    assert len(_image_payloads(msg)) == 1


# ── 多帧 ──────────────────────────────────────────────────────────────────

def test_frames_come_in_one_message_in_time_order(monkeypatch, tmp_path, frames):
    cfg, yaml = _patch_cfg(monkeypatch, tmp_path)
    src = FakeSource(frames, rolling=lambda: _group(frames, [3.2, 2.1, 1.0, 0.2])).register()
    _write(cfg, yaml, {"follow": True, "follow_source": "roll_src",
                       "follow_frames": 4, "follow_fps": 2.0})
    on, msg = vi.follow_frame_and_mode("i1", VISION_MODEL)
    assert on is True and msg["role"] == "user"
    assert _image_payloads(msg) == [b"frame-0", b"frame-1", b"frame-2", b"frame-3"]   # 旧→新
    text = msg["content"][0]["text"]
    assert "最近 4 帧" in text and "按时间先后排列" in text
    assert "3、2、1、0 秒" in text and "最后一帧是最新画面" in text
    assert src.rolling_calls == [(4, 2.0)] and src.frame_calls == 0   # 取现成，不现拍


def test_fewer_frames_than_asked_are_all_kept(monkeypatch, tmp_path, frames):
    cfg, yaml = _patch_cfg(monkeypatch, tmp_path)
    src = FakeSource(frames, rolling=lambda: _group(frames[-2:], [1.1, 0.3])).register()
    _write(cfg, yaml, {"follow": True, "follow_source": "roll_src", "follow_frames": 4})
    msg = vi.follow_frame_and_mode("i1", VISION_MODEL)[1]
    assert _image_payloads(msg) == [b"frame-2", b"frame-3"]
    assert "最近 2 帧" in msg["content"][0]["text"] and "1、0 秒" in msg["content"][0]["text"]


def test_last_source_note_still_rides_along(monkeypatch, tmp_path, frames):
    cfg, yaml = _patch_cfg(monkeypatch, tmp_path)
    group = _group(frames[-2:], [1.0, 0.2])
    group[-1]["note"] = "对照清单：1 按钮"
    src = FakeSource(frames, rolling=lambda: group).register()
    _write(cfg, yaml, {"follow": True, "follow_source": "roll_src", "follow_frames": 2})
    msg = vi.follow_frame_and_mode("i1", VISION_MODEL)[1]
    assert msg["content"][0]["text"].endswith("对照清单：1 按钮")


def _boom():
    raise RuntimeError("采集挂了")


@pytest.mark.parametrize("answer", [None, [], "not-a-list", [{"no_path": 1}], _boom])
def test_rolling_unavailable_falls_back_to_single_capture(monkeypatch, tmp_path, frames, answer):
    cfg, yaml = _patch_cfg(monkeypatch, tmp_path)
    src = FakeSource(frames, rolling=answer).register()
    _write(cfg, yaml, {"follow": True, "follow_source": "roll_src", "follow_frames": 4})
    msg = vi.follow_frame_and_mode("i1", VISION_MODEL)[1]
    assert msg is not None and _image_payloads(msg) == [b"frame-3"]
    assert "实时画面" in msg["content"][0]["text"]
    assert src.frame_calls == 1 and len(src.rolling_calls) == 1


def test_unreadable_frame_in_group_is_skipped_with_hint(monkeypatch, tmp_path, frames):
    cfg, yaml = _patch_cfg(monkeypatch, tmp_path)
    group = _group(frames[:3], [2.0, 1.0, 0.3])
    group[1]["path"] = str(tmp_path / "gone.png")          # 中间那张已被清掉
    src = FakeSource(frames, rolling=lambda: group).register()
    _write(cfg, yaml, {"follow": True, "follow_source": "roll_src", "follow_frames": 3})
    msg = vi.follow_frame_and_mode("i1", VISION_MODEL)[1]
    assert _image_payloads(msg) == [b"frame-0", b"frame-2"]
    assert "2、0 秒" in msg["content"][0]["text"]           # 年龄跟着活下来的帧走
    assert "无本地文件" in msg["content"][0]["text"]


def test_frame_group_has_its_own_budget(monkeypatch, tmp_path, frames):
    """随消息图片每条还是 3 张；跟随帧组按帧数算，不占那 3 张。"""
    atts = [{"path": str(p), "name": p.name, "kind": "image"} for p in frames]
    parts, hints = vi.load_image_parts(atts)
    assert len(parts) == 3 and any("超出单条直传上限" in h for h in hints)
    assert len(vi.load_frame_parts(atts)[0]) == 4


# ── 配置项 ────────────────────────────────────────────────────────────────

def test_config_values_are_clamped(monkeypatch, tmp_path):
    cfg, yaml = _patch_cfg(monkeypatch, tmp_path)
    _write(cfg, yaml, {"follow": True, "follow_source": "roll_src",
                       "follow_frames": 99, "follow_fps": 100})
    assert vi.follow_frames_config("i1") == (vi.MAX_FOLLOW_FRAMES, vi._MAX_FOLLOW_FPS)
    _write(cfg, yaml, {"follow_frames": 0, "follow_fps": 0})
    assert vi.follow_frames_config("i1") == (1, vi._MIN_FOLLOW_FPS)
    _write(cfg, yaml, {"follow_frames": "abc", "follow_fps": None})
    assert vi.follow_frames_config("i1") == (1, 1.0)


@pytest.mark.parametrize("kw", [
    {"frames": 0}, {"frames": vi.MAX_FOLLOW_FRAMES + 1}, {"frames": 2.5},
    {"frames": "four"}, {"fps": 10}, {"fps": 0}, {"fps": "fast"},
])
def test_set_follow_mode_rejects_bad_frames_and_fps_without_writing(monkeypatch, tmp_path, frames, kw):
    cfg, yaml = _patch_cfg(monkeypatch, tmp_path)
    FakeSource(frames).register()
    _write(cfg, yaml, {"follow": True, "follow_source": "roll_src", "follow_frames": 2})
    before = cfg.read_bytes()
    ok, msg = vi.set_follow_mode("i1", False, **kw)
    word = "帧数" if "frames" in kw else "每秒帧数"
    assert ok is False and word in msg
    assert cfg.read_bytes() == before                    # 拒绝=零落盘，连「关」都没写


def test_set_follow_mode_writes_frames_and_aligns_rolling(monkeypatch, tmp_path, frames):
    cfg, yaml = _patch_cfg(monkeypatch, tmp_path)
    src = FakeSource(frames).register()
    _write(cfg, yaml, {})
    ok, msg = vi.set_follow_mode("i1", True, "roll_src", frames=4, fps=0.5)
    assert ok and "最近 4 帧" in msg and "roll_src" in msg
    assert vi.follow_frames_config("i1") == (4, 0.5)
    assert src.on_calls == [0.5] and src.off_calls == 0   # 一开就开始拍

    ok, _ = vi.set_follow_mode("i1", False)
    assert ok and src.off_calls == 1                     # 关=收工

    vi.set_follow_mode("i1", True, "roll_src")           # 开回去：还是 4 帧
    assert src.on_calls == [0.5, 0.5]
    vi.set_follow_mode("i1", True, "roll_src", frames=1)  # 多帧退回单图=也收工
    assert src.off_calls == 2
    assert vi.follow_frames_config("i1")[0] == 1
    vi.set_follow_mode("i1", False)
    assert src.off_calls == 2                            # 单图实例关掉：没什么可收的


def test_single_frame_instance_never_touches_rolling(monkeypatch, tmp_path, frames):
    cfg, yaml = _patch_cfg(monkeypatch, tmp_path)
    src = FakeSource(frames).register()
    _write(cfg, yaml, {})
    vi.set_follow_mode("i1", True, "roll_src")
    vi.set_follow_mode("i1", True, "roll_src", fps=2.0)  # 只改拍速、不改帧数
    vi.set_follow_mode("i1", False)
    assert src.on_calls == [] and src.off_calls == 0


def test_ttl_auto_close_stops_rolling(monkeypatch, tmp_path, frames):
    cfg, yaml = _patch_cfg(monkeypatch, tmp_path)
    src = FakeSource(frames).register()
    _write(cfg, yaml, {"follow": True, "follow_source": "roll_src", "follow_frames": 4,
                       "follow_last_used": time.time() - 3600})
    assert vi.follow_mode("i1") == (False, "roll_src")
    assert src.off_calls == 1


def test_taking_frames_refreshes_ttl_in_frames_mode(monkeypatch, tmp_path, frames):
    cfg, yaml = _patch_cfg(monkeypatch, tmp_path)
    stale = time.time() - 60
    FakeSource(frames, rolling=lambda: _group(frames, [1, 0.2])).register()
    _write(cfg, yaml, {"follow": True, "follow_source": "roll_src", "follow_frames": 2,
                       "follow_last_used": stale})
    vi.follow_frame_and_mode("i1", VISION_MODEL)
    assert yaml.safe_load(cfg.read_text(encoding="utf-8"))["vision"]["follow_last_used"] > stale + 1


# ── 接口 ──────────────────────────────────────────────────────────────────

def _run(coro):
    import asyncio

    return asyncio.run(coro)


def _request(method, payload=None):
    from aiohttp.test_utils import make_mocked_request

    req = make_mocked_request(method, "/api/app/instances/i1/vision-follow",
                              match_info={"instance_id": "i1"})
    if payload is not None:
        from unittest.mock import AsyncMock

        req.json = AsyncMock(return_value=payload)
    return req


def test_routes_read_and_write_frames(monkeypatch, tmp_path, frames):
    import json

    from application.api import app_config_routes as routes

    cfg, yaml = _patch_cfg(monkeypatch, tmp_path)
    src = FakeSource(frames).register()
    _write(cfg, yaml, {})
    out = json.loads(_run(routes.get_vision_follow(_request("GET"))).text)
    assert (out["enabled"], out["frames"], out["fps"]) == (False, 1, 1.0)

    resp = _run(routes.put_vision_follow(_request(
        "PUT", {"enabled": True, "source": "roll_src", "frames": 4, "fps": 2})))
    assert resp.status == 200
    assert src.on_calls == [2.0]
    out = json.loads(_run(routes.get_vision_follow(_request("GET"))).text)
    assert (out["enabled"], out["source"], out["frames"], out["fps"]) == (True, "roll_src", 4, 2.0)

    resp = _run(routes.put_vision_follow(_request("PUT", {"enabled": True, "frames": 40})))
    assert resp.status == 400 and "帧数" in json.loads(resp.text)["hint"]
    assert vi.follow_frames_config("i1") == (4, 2.0)       # 被拒的那次什么都没改
