"""富消息端点契约（007 切片A）：MessageView 投影、媒体 Range、编码 id、vendor、打开。

契约：specs/007-rich-message-rendering/contracts/display-projection.md §1–§4、§6
"""
from __future__ import annotations

import asyncio
import json
import socket
from pathlib import Path
from urllib.parse import quote

import aiohttp
import pytest
from aiohttp import web


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture()
def one_instance(tmp_path, monkeypatch):
    """tmp project root + 单实例 + 注册表（与 test_channel_projection_meta 同款）。"""
    import infrastructure.config as ic

    root = tmp_path
    d = root / "apps" / "i-a" / "data"
    d.mkdir(parents=True)
    (d / "state.db").touch()
    reg = root / "var" / "instances.json"
    reg.parent.mkdir(parents=True, exist_ok=True)
    reg.write_text(json.dumps({
        "i-a": {"display_name": "甲", "created_at": "2026-12-05T10:00:00"},
    }), encoding="utf-8")
    monkeypatch.setattr(ic, "get_project_root", lambda: root, raising=False)
    return root


async def _serve(router_adds, path_qs: str, method: str = "GET", **kw) -> tuple[int, dict | bytes]:
    """起一次性 app 跑一个请求（与 test_channel_projection_meta 同款）。"""
    app = web.Application()
    for add in router_adds:
        add(app)
    runner = web.AppRunner(app)
    await runner.setup()
    port = free_port()
    site = web.TCPSite(runner, "127.0.0.1", port)
    await site.start()
    try:
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as s:
            async with s.request(method, f"http://127.0.0.1:{port}{path_qs}", **kw) as resp:
                raw = await resp.read()
                try:
                    body = json.loads(raw.decode())
                except Exception:
                    body = raw
                return resp.status, body
    finally:
        await runner.cleanup()


# ── MessageView 投影（channel_history）───────────────────────────────


def test_projection_message_view_keys_and_meta(one_instance, monkeypatch):
    """切片A 投影契约（display-projection §1.1）：
    - 新行（format 非空）→ format + attachments 必有；
    - 存量行（format 空、attachments_json 空）→ 两键省略（原路径判据）；
    - 存量行带 attachments_json（既有 bug 修复面）→ attachments 有、format 省略、
      正文剥提示行；
    - meta（media/silent）投影不变。"""
    import application.api.voice_ws_routes as vwr

    # 提示行=compose_attachment_hint 的逐字真实形态（id 不编码、带查看提示）
    hint = "[附件·图片] a.png（attachment_id=local:x，调 sense_image 可查看） → /tmp/a.png"
    rows = [
        {"id": 1, "direction": "out", "text": "## 排版", "sender_name": "小满",
         "created_at": "2026-12-05T10:00:00", "meta": {},
         "conversation_id": "customer:zhp_voice", "format": "markdown",
         "attachments_json": json.dumps([
             {"attachment_id": "upload:20261205/a.png", "name": "a.png",
              "path": "/tmp/a.png", "kind": "image", "size": 9}])},
        {"id": 2, "direction": "in", "text": "打字内容", "sender_name": "对方",
         "created_at": "2026-12-05T10:01:00", "meta": {"media": "text"},
         "conversation_id": "customer:zhp_voice"},
        {"id": 3, "direction": "out", "text": "看这张\n" + hint, "sender_name": "小满",
         "created_at": "2026-12-05T10:02:00", "meta": {},
         "conversation_id": "customer:zhp_voice",
         "attachments_json": json.dumps([
             {"attachment_id": "local:x", "name": "a.png",
              "path": "/tmp/a.png", "kind": "image", "size": 1}])},
        {"id": 4, "direction": "in", "text": "静默注入头", "sender_name": "对方",
         "created_at": "2026-12-05T10:03:00",
         "meta": {"omitted": True, "background": ["背景行"]},
         "conversation_id": "customer:zhp_voice"},
    ]
    monkeypatch.setattr(
        "domain.lifecycle.conversation_log.read_conversation",
        lambda **kw: rows, raising=False)

    async def _run():
        return await _serve(
            [lambda app: app.router.add_get(
                "/internal/voice/channel_history", vwr._handle_voice_channel_history)],
            "/internal/voice/channel_history?instance=i-a&after=0")

    status, d = asyncio.run(_run())
    assert status == 200
    items = {it["id"]: it for it in d["items"]}
    # 新行：format + attachments 必有；url 走 raw 端点、id URL 编码
    assert items[1]["format"] == "markdown"
    assert items[1]["attachments"][0]["url"] == \
        "/api/app/attachments/upload%3A20261205%2Fa.png/raw"
    # 存量行（无附件无格式）：两键省略
    assert "format" not in items[2] and "attachments" not in items[2]
    assert items[2]["meta"] == {"media": "text"}
    # 存量行带附件（bug 修复面）：attachments 有、format 省略、正文剥提示行
    assert "format" not in items[3]
    assert items[3]["attachments"][0]["url"].startswith("/api/app/attachments/local%3Ax")
    assert items[3]["text"] == "看这张", f"提示行未剥：{items[3]['text']!r}"
    # meta.silent 归并不被附件/markdown 逻辑破坏
    assert items[4]["meta"].get("silent", {}).get("omitted") is True


def test_projection_media_marker_rows_without_new_keys(monkeypatch):
    """旧式行（无 format/attachments_json 键，如 monkeypatch 造的行）不炸。"""
    import application.api.voice_ws_routes as vwr

    rows = [{"id": 1, "direction": "in", "text": "打字内容", "sender_name": "对方",
             "created_at": "2026-11-09T17:12:22", "meta": {"media": "text"},
             "conversation_id": "customer:zhp_voice"}]
    monkeypatch.setattr(
        "domain.lifecycle.conversation_log.read_conversation",
        lambda **kw: rows, raising=False)

    async def _run():
        return await _serve(
            [lambda app: app.router.add_get(
                "/internal/voice/channel_history", vwr._handle_voice_channel_history)],
            "/internal/voice/channel_history?instance=i-a&after=0")

    status, d = asyncio.run(_run())
    assert status == 200
    it = d["items"][0]
    assert it["meta"] == {"media": "text"}
    assert "format" not in it and "attachments" not in it


# ── 上传：全类型登记（US4/T034）──────────────────────────────────────


def test_upload_registers_video_and_reports_attachment_id(one_instance):
    """视频上传：kind=video、登记附件账本、响应带 size 与 attachment_id。"""
    import application.api.voice_ws_routes as vwr
    import infrastructure.config as ic
    from infrastructure.persistence.instance.attachments import get_attachment

    async def _run():
        fd = aiohttp.FormData()
        fd.add_field("file", b"\x00\x00\x00\x20ftypmp42", filename="clip.mp4",
                     content_type="video/mp4")
        return await _serve(
            [lambda app: app.router.add_post("/internal/voice/upload", vwr._handle_voice_upload)],
            "/internal/voice/upload?instance=i-a", method="POST", data=fd)

    status, d = asyncio.run(_run())
    assert status == 200 and d["ok"] is True, d
    assert d["kind"] == "video", f"视频应登记为 video：{d}"
    assert d["attachment_id"], f"视频必须登记附件账本（此前只有图片登记）：{d}"
    assert d["size"] == len(b"\x00\x00\x00\x20ftypmp42")
    token = ic.set_current_instance_id("i-a")
    try:
        att = get_attachment(d["attachment_id"])
    finally:
        ic.reset_current_instance_id(token)
    assert att is not None and (att.kind == "video")


def test_upload_read_supports_range(one_instance):
    """uploads 回显端点：整读改 FileResponse——Range 206 / 全量 200 + 正确 MIME。"""
    import application.api.voice_ws_routes as vwr

    up = one_instance / "apps" / "i-a" / "uploads" / "20261205"
    up.mkdir(parents=True, exist_ok=True)
    f = up / "clip.mp4"
    f.write_bytes(b"0123456789abcdef")

    async def _run():
        q = f"/internal/voice/uploads?instance=i-a&p={quote(str(f), safe='')}"
        adds = [lambda app: app.router.add_get("/internal/voice/uploads", vwr._handle_voice_upload_read)]
        s1, b1 = await _serve(adds, q + "&x=1")   # 全量
        s2, b2 = await _serve(adds, q + "&x=2", headers={"Range": "bytes=0-3"})
        return s1, b1, s2, b2

    s1, b1, s2, b2 = asyncio.run(_run())
    assert s1 == 200 and b1 == b"0123456789abcdef"
    assert s2 == 206 and b2 == b"0123", f"Range 206 未生效：{s2} {b2!r}"


# ── 附件 raw 端点：Range + 编码 id（US4/T038）────────────────────────


def test_attachment_raw_range_and_encoded_id(one_instance):
    """GET /api/app/attachments/{aid}/raw：URL 编码 id（含 : 与 /）可路由；
    Range → 206 + Content-Range。"""
    import application.api.app_config_routes as acr
    import infrastructure.config as ic
    from infrastructure.persistence.instance.attachments import register_attachment

    up = one_instance / "apps" / "i-a" / "uploads"
    up.mkdir(parents=True, exist_ok=True)
    f = up / "c.png"
    f.write_bytes(b"PNGDATA0000")
    aid = register_attachment(instance_id="i-a", source="upload",
                              source_key="20261205/c.png", mime="image/png",
                              local_path=str(f), size_bytes=11,
                              sha256="x" * 16).attachment_id
    assert ":" in aid and "/" in aid

    async def _run():
        adds = [lambda app: app.router.add_get(
            "/api/app/attachments/{attachment_id}/raw", acr.get_attachment_raw)]
        url = "/api/app/attachments/" + quote(aid, safe="") + "/raw"
        s1, b1 = await _serve(adds, url + "?x=1")
        s2, b2 = await _serve(adds, url + "?x=2", headers={"Range": "bytes=0-3"})
        s3, b3 = await _serve(adds, url + "?x=3", headers={"Range": "bytes=99999-"})
        return s1, b1, s2, b2, s3, b3

    token = ic.set_current_instance_id("i-a")
    try:
        s1, b1, s2, b2, s3, b3 = asyncio.run(_run())
    finally:
        ic.reset_current_instance_id(token)
    assert s1 == 200 and b1 == b"PNGDATA0000"
    assert s2 == 206 and b2 == b"PNGD"
    assert s3 == 416, f"越界 Range 应 416：{s3}"


# ── vendor 白名单路由（T015）─────────────────────────────────────────


def test_vendor_asset_whitelist():
    """GET /app/vendor/{name}：白名单内 200，白名单外 404。"""
    import application.api.voice_ws_routes as vwr

    async def _run():
        adds = [lambda app: app.router.add_get("/app/vendor/{name}", vwr._handle_app_vendor_asset)]
        s1, b1 = await _serve(adds, "/app/vendor/markdown-it.min.js")
        s2, b2 = await _serve(adds, "/app/vendor/evil.js")
        return s1, b1, s2, b2

    s1, b1, s2, b2 = asyncio.run(_run())
    assert s1 == 200, f"vendor 白名单文件应可达（先跑 T015 复制）：{s1}"
    assert s2 == 404


# ── attachment_open：范围守卫（US4/T037，FR-032）─────────────────────


def test_attachment_open_guards(one_instance, monkeypatch):
    """POST /internal/voice/attachment_open：登记件 200；uploads 内 200；
    越界路径 403；交给系统应用走 platform_compat（打桩，不真开）。"""
    import application.api.voice_ws_routes as vwr
    import infrastructure.config as ic
    from infrastructure.persistence.instance.attachments import register_attachment

    up = one_instance / "apps" / "i-a" / "uploads"
    up.mkdir(parents=True, exist_ok=True)
    f = up / "d.pdf"
    f.write_bytes(b"%PDF-1.4 tiny")
    aid = register_attachment(instance_id="i-a", source="upload",
                              source_key="20261205/d.pdf", mime="application/pdf",
                              local_path=str(f), size_bytes=12,
                              sha256="y" * 16).attachment_id

    opened: list[str] = []
    monkeypatch.setattr("infrastructure.platform_compat.open_with_system_app",
                        lambda p: opened.append(str(p)))

    async def _run():
        adds = [lambda app: app.router.add_post(
            "/internal/voice/attachment_open", vwr._handle_voice_attachment_open)]
        s1, b1 = await _serve(adds, "/internal/voice/attachment_open?x=1", method="POST",
                              json={"instance": "i-a", "attachment_id": aid})
        s2, b2 = await _serve(adds, "/internal/voice/attachment_open?x=2", method="POST",
                              json={"instance": "i-a", "path": str(f)})
        s3, b3 = await _serve(adds, "/internal/voice/attachment_open?x=3", method="POST",
                              json={"instance": "i-a", "path": "/etc/hosts"})
        return s1, b1, s2, b2, s3, b3

    s1, b1, s2, b2, s3, b3 = asyncio.run(_run())
    assert s1 == 200 and opened and opened[0] == str(f), (s1, b1, opened)
    assert s2 == 200, (s2, b2)
    assert s3 == 403, f"越界路径必须 403：{s3} {b3}"
    assert len(opened) == 2, "403 不得触发系统打开"
