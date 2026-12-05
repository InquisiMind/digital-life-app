"""打字来源标记投影契约（2026-11-09 zhp"会话中打字不上屏"根修）。

打字不经 ws 语音流（引擎对打字无下行），渲染只能靠投影——而 tickHist
会话中分支"只推游标不渲染"把打字吞掉（17:12:22 实锤：打字落账 id=773、
页面游标推到 777，气泡始终不出现）。契约：
  1. 打字入口落账 meta.media="text"（来源标记，落库→读回全链）
  2. channel_history 投影 items 带出 meta.media（前端据此渲染文字行）
  3. 语音行无 media 标记（会话中由 ws 实时上屏，投影跳过）
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web


@pytest.fixture()
def one_instance(tmp_path, monkeypatch):
    """tmp project root + 单实例目录 + 注册表（真实落账链）。"""
    import infrastructure.config as ic

    root = tmp_path
    d = root / "apps" / "i-a" / "data"
    d.mkdir(parents=True)
    (d / "state.db").touch()
    reg = root / "var" / "instances.json"
    reg.parent.mkdir(parents=True, exist_ok=True)
    reg.write_text(json.dumps({
        "i-a": {"display_name": "甲", "created_at": "2026-11-09T10:00:00"},
    }), encoding="utf-8")
    monkeypatch.setattr(ic, "get_project_root", lambda: root, raising=False)
    return root


def test_typed_message_meta_roundtrip(one_instance):
    """打字入口 meta.media="text" 落库 → read_conversation 读回。"""
    import infrastructure.config as ic
    import domain.lifecycle.conversation_log as cl

    cl.submit_voice_channel_message(
        instance_id="i-a", text="现在问题出现了", media="text",
        sender_id="zhp", sender_name="对方",
        meta_json='{"media": "text"}',
    )
    token = ic.set_current_instance_id("i-a")
    try:
        rows = cl.read_conversation(platform="voice", limit=10, offset=0)
    finally:
        ic.reset_current_instance_id(token)
    hit = [r for r in rows if "现在问题出现了" in str(r.get("text") or "")]
    assert hit, f"打字行未落账：{[str(r.get('text'))[:20] for r in rows]}"
    assert hit[0].get("meta", {}).get("media") == "text", (
        f"来源标记丢失：meta={hit[0].get('meta')}")


def test_projection_exposes_media_marker(monkeypatch):
    """投影 items 带出 meta.media；语音行 meta 为空对象。"""
    import application.api.voice_ws_routes as vwr

    rows = [
        {"id": 1, "direction": "in", "text": "打字内容", "sender_name": "对方",
         "created_at": "2026-11-09T17:12:22", "meta": {"media": "text"},
         "conversation_id": "customer:zhp_voice"},
        {"id": 2, "direction": "in", "text": "语音内容", "sender_name": "李明",
         "created_at": "2026-11-09T17:12:30", "meta": {},
         "conversation_id": "customer:zhp_voice"},
    ]
    monkeypatch.setattr(
        "domain.lifecycle.conversation_log.read_conversation",
        lambda **kw: rows, raising=False,
    )

    async def _run() -> dict:
        app = web.Application()
        app.router.add_get("/internal/voice/channel_history",
                           vwr._handle_voice_channel_history)
        runner = web.AppRunner(app)
        await runner.setup()
        port = 18000 + (id(rows) % 1000)
        site = web.TCPSite(runner, "127.0.0.1", port)
        await site.start()
        try:
            timeout = aiohttp.ClientTimeout(total=5)
            async with aiohttp.ClientSession(timeout=timeout) as s:
                async with s.get(
                    f"http://127.0.0.1:{port}/internal/voice/channel_history"
                    "?instance=i-a&after=0",
                ) as resp:
                    assert resp.status == 200
                    return await resp.json()
        finally:
            await runner.cleanup()

    d = asyncio.run(_run())
    items = {it["id"]: it for it in d["items"]}
    assert items[1]["meta"].get("media") == "text"
    assert items[2]["meta"] == {}, f"语音行 meta 应为空：{items[2]['meta']}"


def test_projection_meta_untouched_by_rich_keys(monkeypatch):
    """007 切片A：带 format/attachments 的新投影不得动 meta 语义（media/silent）。"""
    import application.api.voice_ws_routes as vwr

    rows = [
        {"id": 10, "direction": "in", "text": "打字+附件", "sender_name": "对方",
         "created_at": "2026-12-05T10:00:00", "meta": {"media": "text"},
         "conversation_id": "customer:zhp_voice", "format": "text",
         "attachments_json": json.dumps([
             {"attachment_id": "local:x", "name": "a.png",
              "path": "/tmp/a.png", "kind": "image", "size": 1}])},
        {"id": 11, "direction": "in", "text": "静默注入", "sender_name": "对方",
         "created_at": "2026-12-05T10:01:00",
         "meta": {"omitted": True, "background": ["行"]},
         "conversation_id": "customer:zhp_voice", "format": "text",
         "attachments_json": "[]"},
    ]
    monkeypatch.setattr(
        "domain.lifecycle.conversation_log.read_conversation",
        lambda **kw: rows, raising=False)

    async def _run() -> dict:
        app = web.Application()
        app.router.add_get("/internal/voice/channel_history",
                           vwr._handle_voice_channel_history)
        runner = web.AppRunner(app)
        await runner.setup()
        port = 18000 + (id(rows) % 1000)
        site = web.TCPSite(runner, "127.0.0.1", port)
        await site.start()
        try:
            timeout = aiohttp.ClientTimeout(total=5)
            async with aiohttp.ClientSession(timeout=timeout) as s:
                async with s.get(
                    f"http://127.0.0.1:{port}/internal/voice/channel_history"
                    "?instance=i-a&after=0",
                ) as resp:
                    assert resp.status == 200
                    return await resp.json()
        finally:
            await runner.cleanup()

    d = asyncio.run(_run())
    items = {it["id"]: it for it in d["items"]}
    assert items[10]["meta"] == {"media": "text"}
    assert items[10]["attachments"], "结构化附件必须带出（bug 修复面）"
    assert items[11]["meta"].get("silent", {}).get("omitted") is True
    assert items[11]["attachments"] == [], "format 非空的行 attachments 必有（可为空列表）"
