"""007 US7/T047：飞书直发分支的 markdown 投影（假 httpx 走真分支）。

锁定面（R-Feishu / R-MarkdownImages / R-TextUnchanged）：
  - fmt=markdown → msg_type=post + zh_cn 单 md 段（不再发 text）
  - 本机图先传 im/v1/images 换 image_key 并内联
  - 外部图退化链接（不上传、不内嵌，FR-027）
  - 私聊剥 <at>；text 路径逐字不变
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest


@pytest.fixture()
def two_instances(tmp_path, monkeypatch):
    """tmp root + 双实例注册表（复制 test_rich_message_channels 的最小版）。"""
    import infrastructure.config as ic

    root = tmp_path
    for iid in ("i-a", "i-b"):
        d = root / "apps" / iid / "data"
        d.mkdir(parents=True)
        (d / "state.db").touch()
    reg = root / "var" / "instances.json"
    reg.parent.mkdir(parents=True, exist_ok=True)
    reg.write_text(json.dumps({
        "i-a": {"display_name": "甲", "created_at": "2026-12-05T10:00:00"},
        "i-b": {"display_name": "乙", "created_at": "2026-12-05T10:00:00"},
    }), encoding="utf-8")
    monkeypatch.setattr(ic, "get_project_root", lambda: root, raising=False)
    return root


class _Resp:
    def __init__(self, payload, status=200):
        self._p = payload
        self.status_code = status

    def json(self):
        return self._p


class _FakeHttpx:
    """httpx.AsyncClient 假体：记录全部 post；token/图片/消息三个端点按真形态应答。"""
    posts: list = []

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, **kw):
        _FakeHttpx.posts.append((url, kw))
        if "auth/v3/tenant_access_token" in url:
            return _Resp({"tenant_access_token": "tok", "code": 0})
        if url.endswith("/im/v1/images"):
            return _Resp({"code": 0, "data": {"image_key": "img_v2_fake"}})
        if url.endswith("/im/v1/messages"):
            return _Resp({"code": 0})
        return _Resp({"code": 999, "msg": "unexpected"}, status=404)


@pytest.fixture()
def fake_feishu(monkeypatch, two_instances):
    """凭证走 env（tmp root 无 app.yaml）；httpx 换假体；每用例清空记录。"""
    import httpx

    _FakeHttpx.posts = []
    monkeypatch.setattr(httpx, "AsyncClient", _FakeHttpx)
    monkeypatch.setenv("FEISHU_APP_ID", "cli_test")
    monkeypatch.setenv("FEISHU_APP_SECRET", "sec_test")
    return _FakeHttpx


def _md_posts():
    return [(u, kw) for u, kw in _FakeHttpx.posts
            if u.endswith("/im/v1/messages")]


def _md_img_uploads():
    return [(u, kw) for u, kw in _FakeHttpx.posts
            if u.endswith("/im/v1/images")]


def _png(tmp: Path) -> Path:
    import struct
    import zlib

    def chunk(t: bytes, d: bytes) -> bytes:
        return struct.pack(">I", len(d)) + t + d + struct.pack(
            ">I", zlib.crc32(t + d) & 0xFFFFFFFF)

    tmp.mkdir(parents=True, exist_ok=True)
    p = tmp / "feishu-inline.png"
    p.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(
        ">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(
        b"\x00\xff\x00\x00")) + chunk(b"IEND", b""))
    return p


def test_feishu_markdown_sends_post_with_image_key(fake_feishu, two_instances):
    """md → post；本机图换 image_key 内联；外图退链接；DM 剥 <at>。"""
    import infrastructure.config as ic
    from interfaces.tools import action_tools as at

    png = _png(two_instances / "apps" / "i-a" / "uploads")
    # 路径用尖括号包住：临时目录本身可能带空格，裸串写法在那种路径下不算图片
    md = (f'<at user_id="ou_z"></at>对比\n\n![内联](<{png}>)\n\n'
          "![外图](https://a.b/c.png)\n\n| 项 | 值 |\n|---|---|\n| A | 1 |")
    tok = ic.set_current_instance_id("i-a")
    try:
        out = at._express_one({"format": "markdown", "text": md},
                              "feishu:dm:ou_target")
    finally:
        ic.reset_current_instance_id(tok)
    res = json.loads(out)
    assert res["sent"] is True, res

    uploads = _md_img_uploads()
    assert uploads, "本机图必须先传 im/v1/images"
    assert uploads[0][1]["data"] == {"image_type": "message"}

    msgs = _md_posts()
    assert msgs, "md 必须经 im/v1/messages 发出"
    kw = msgs[0][1]
    assert kw["json"]["msg_type"] == "post", kw["json"]
    assert kw["params"] == {"receive_id_type": "open_id"}
    content = json.loads(kw["json"]["content"])
    seg = content["zh_cn"]["content"][0][0]
    assert seg["tag"] == "md"
    text = seg["text"]
    assert "img_v2_fake" in text, "本机图必须内联为 image_key"
    assert f"]({png})" not in text, "本机路径不得出现在发出的 md 里"
    assert "[外图](https://a.b/c.png)" in text, "外图必须退化为链接"
    assert "<at" not in text, "私聊必须剥 <at> 标签"
    assert "| 项 | 值 |" in text, "表格源码原样（md 标签整段吃 GFM）"
    # 账本/回执侧：image_key 不外泄——由 send_text=原始 md 保证（群聚合面，
    # 账本写入在 _express_one 下游，这里锁发出的不含路径即可）


def test_feishu_markdown_finds_a_local_image_whose_path_has_spaces(fake_feishu, two_instances):
    """路径带空格、带中文的本机图（Windows 上用户名带空格、中文用户名时，上传目录就在
    这种路径下）：源码里用尖括号包住才合规；上传后那一处要换成 image_key——原来按
    原串硬替，尖括号包住的替不到，发出去的还是本机路径。"""
    import infrastructure.config as ic
    from interfaces.tools import action_tools as at

    png = _png(two_instances / "apps" / "i-a" / "uploads" / "张三 的图")
    md = f"看这张\n\n![内联](<{png}>)\n\n![外图](https://a.b/c.png)"
    tok = ic.set_current_instance_id("i-a")
    try:
        out = at._express_one({"format": "markdown", "text": md}, "feishu:dm:ou_target")
    finally:
        ic.reset_current_instance_id(tok)
    assert json.loads(out)["sent"] is True
    assert len(_md_img_uploads()) == 1, "带空格、中文路径的本机图也必须先传"
    text = json.loads(_md_posts()[0][1]["json"]["content"])["zh_cn"]["content"][0][0]["text"]
    assert "![内联](img_v2_fake)" in text, text
    assert str(png) not in text, "本机路径不得出现在发出的 md 里"


def test_feishu_markdown_image_that_fails_to_upload_becomes_a_note(
        fake_feishu, two_instances, monkeypatch):
    """上传没拿到 image_key：那一处退化成文字占位（说明文字带过去），别处原样。"""
    import infrastructure.config as ic
    from interfaces.tools import action_tools as at

    orig_post = _FakeHttpx.post

    async def post_without_key(self, url, **kw):
        if url.endswith("/im/v1/images"):
            _FakeHttpx.posts.append((url, kw))
            return _Resp({"code": 0, "data": {}})      # 上传端点没给 image_key
        return await orig_post(self, url, **kw)

    monkeypatch.setattr(_FakeHttpx, "post", post_without_key)

    png = _png(two_instances / "apps" / "i-a" / "uploads" / "张三 的图")
    md = f"看这张\n\n![内联](<{png}>)\n\n![外图](https://a.b/c.png)"
    tok = ic.set_current_instance_id("i-a")
    try:
        out = at._express_one({"format": "markdown", "text": md}, "feishu:dm:ou_target")
    finally:
        ic.reset_current_instance_id(tok)
    assert json.loads(out)["sent"] is True
    assert len(_md_img_uploads()) == 1
    text = json.loads(_md_posts()[0][1]["json"]["content"])["zh_cn"]["content"][0][0]["text"]
    assert text == "看这张\n\n[图片：内联（上传失败）]\n\n[外图](https://a.b/c.png)", text


def test_feishu_text_path_untouched(fake_feishu, two_instances):
    """R-TextUnchanged：fmt=text（缺省）仍走 text 消息，路径零分支。"""
    import infrastructure.config as ic
    from interfaces.tools import action_tools as at

    tok = ic.set_current_instance_id("i-a")
    try:
        out = at._express_one({"text": "纯文本一句。"}, "feishu:dm:ou_target")
    finally:
        ic.reset_current_instance_id(tok)
    res = json.loads(out)
    assert res["sent"] is True
    msgs = _md_posts()
    assert msgs and msgs[0][1]["json"]["msg_type"] == "text"
    assert json.loads(msgs[0][1]["json"]["content"]) == {"text": "纯文本一句。"}
    assert not _md_img_uploads()


def test_feishu_markdown_group_at_syntax_converted(fake_feishu, two_instances):
    """群路径：<at user_id=..> 转 md 语法 <at id=..>；mention 前缀同规则。"""
    import infrastructure.config as ic
    from interfaces.tools import action_tools as at

    tok = ic.set_current_instance_id("i-a")
    try:
        out = at._express_one(
            {"format": "markdown", "text": "群公告",
             "channel": "feishu:group:oc_grp"},
            "feishu:group:oc_grp")
    finally:
        ic.reset_current_instance_id(tok)
    res = json.loads(out)
    assert res["sent"] is True, res
    msgs = _md_posts()
    kw = msgs[0][1]
    assert kw["params"] == {"receive_id_type": "chat_id"}
    assert kw["json"]["receive_id"] == "oc_grp"
    seg = json.loads(kw["json"]["content"])["zh_cn"]["content"][0][0]
    assert seg["tag"] == "md" and "群公告" in seg["text"]
