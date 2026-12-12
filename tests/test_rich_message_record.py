"""富消息记录契约（007 切片A）：format 列、全文入库、附件入账、提示行求逆。

契约：specs/007-rich-message-rendering/{data-model.md §1–§4, contracts/send-message-format.md §2}
背景：小满经 send_message(attachments=…) 发出的附件在单聊窗口不可见——写入侧
2026-11-10 已接（attachments_json），读取侧从未接（channel_history 不带）；
本切片补读取侧，同时账本记录升级为「正文全文 + format + 附件清单」。
"""
from __future__ import annotations

import json
import sqlite3

import pytest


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


def _read_rows(platform="voice", limit=10):
    import infrastructure.config as ic
    import domain.lifecycle.voice_channel as cl
    import domain.messages as _dm

    token = ic.set_current_instance_id("i-a")
    try:
        return _dm.read_conversation(platform=platform, limit=limit, offset=0)
    finally:
        ic.reset_current_instance_id(token)


def test_format_column_created_and_default_text(one_instance):
    """新写入缺省 format="text"；读回带 format 键。"""
    import domain.lifecycle.voice_channel as cl
    import domain.messages as _dm
    import infrastructure.config as ic

    token = ic.set_current_instance_id("i-a")
    try:
        _dm.log_conversation(platform="voice", conversation_id="customer:zhp_voice",
                            chat_type="dm", direction="out", text="你好", sender_name="甲")
    finally:
        ic.reset_current_instance_id(token)
    rows = _read_rows()
    assert rows and rows[0]["format"] == "text", f"缺省 format 应为 text：{rows[0].get('format')!r}"


def test_legacy_row_keeps_empty_format(one_instance):
    """存量行（改造前写入，无 format 值）读出 format==''——显示按纯文本的判据。
    2026-12-08 账本归一：存量=messages 表直插省略 format 列（迁移搬来的行的形态）。"""
    import infrastructure.config as ic
    from domain.messages import _connect, _ensure_schema, messages_db_path

    token = ic.set_current_instance_id("i-a")
    try:
        _ensure_schema()
        conn = _connect(messages_db_path())
        try:
            conn.execute(
                "INSERT INTO messages (ts, direction, source, chat_id, platform_sender,"
                " sender_name, sender_role, text, msg_ref, attachments_json, platform,"
                " chat_type)"
                " VALUES ('2026-01-01T00:00:00','out','legacy','customer:zhp_voice','',"
                "'甲','self','旧消息','legacy-1','[]','voice','dm')")
            conn.commit()
        finally:
            conn.close()
    finally:
        ic.reset_current_instance_id(token)
    rows = _read_rows()
    legacy = [r for r in rows if r["text"] == "旧消息"]
    assert legacy and legacy[0]["format"] == "", f"存量行 format 应为空串：{legacy[0].get('format')!r}"


def test_format_column_migration_idempotent(one_instance):
    """_ensure_schema 重复调用不炸、列恰一（老库 PRAGMA-guard ALTER 幂等）。"""
    import infrastructure.config as ic
    from domain.messages import _connect, _ensure_schema, messages_db_path

    token = ic.set_current_instance_id("i-a")
    try:
        _ensure_schema()
        _ensure_schema()
        _ensure_schema()
        conn = _connect(messages_db_path())
        try:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(messages)").fetchall()]
        finally:
            conn.close()
    finally:
        ic.reset_current_instance_id(token)
    assert cols.count("format") == 1, f"format 列应恰一：{cols}"


def test_inbound_attachments_persisted_and_hint_in_text(one_instance):
    """入站附件：账本 attachments_json 非空 + 正文仍带提示行（模型感知投影不变）。"""
    import domain.lifecycle.voice_channel as cl
    import domain.messages as _dm

    att = {"path": "/tmp/x.png", "name": "x.png", "kind": "image",
           "attachment_id": "local:t1"}
    res = cl.submit_voice_channel_message(
        instance_id="i-a", text="看看这个", media="text",
        sender_id="zhp", sender_name="对方", attachments=[att],
    )
    assert res["inserted"] is True
    assert isinstance(res.get("row_id"), int) and res["row_id"] > 0, \
        f"row_id 必须随返回（event_sent 帧贯穿 ws 用，丢行根修）：{res}"
    rows = _read_rows()
    row = next(r for r in rows if "看看这个" in str(r.get("text") or ""))
    assert row["id"] == res["row_id"], f"row_id 必须等于账本行 id：{res} vs {row['id']}"
    atts = json.loads(row.get("attachments_json") or "[]")
    assert atts and atts[0]["attachment_id"] == "local:t1", f"入站附件未落账：{atts}"
    assert "[附件·图片]" in row["text"], f"提示行丢失（模型感知投影必须不变）：{row['text']!r}"


def test_strip_attachment_hint_inverse(one_instance):
    """strip_attachment_hint 是 compose 的确定性求逆：只剥尾部、剥出原始正文。"""
    from domain.messages import rich_content as rc

    atts = [{"path": "/tmp/x.png", "name": "x.png", "kind": "image",
             "attachment_id": "local:t1"}]
    original = "看看这个"
    composed = original + "\n" + rc.compose_attachment_hint(atts)
    assert rc.strip_attachment_hint(composed, atts) == original
    # 无提示行的正文原样返回
    assert rc.strip_attachment_hint(original, atts) == original
    # 空附件原样返回
    assert rc.strip_attachment_hint(composed, []) == composed


def test_full_text_stored_no_write_truncation(one_instance):
    """写入侧不再截 2000：3000 字正文全文入库（FR-019）。"""
    import domain.lifecycle.voice_channel as cl
    import domain.messages as _dm

    long_text = "长" * 3000
    cl.submit_voice_channel_message(
        instance_id="i-a", text=long_text, media="text",
        sender_id="zhp", sender_name="对方",
    )
    rows = _read_rows()
    row = next(r for r in rows if str(r.get("text") or "").startswith("长长长"))
    assert len(row["text"]) >= 3000, f"出站/入站正文被截断：len={len(row['text'])}"


def test_normalize_format_cases():
    """格式归一：大小写/空白不敏感；非法取值回 text 且带回执提示（FR-005）。"""
    from domain.messages import rich_content as rc

    assert rc.normalize_format(None) == ("text", None)
    assert rc.normalize_format("") == ("text", None)
    assert rc.normalize_format("text") == ("text", None)
    assert rc.normalize_format(" Markdown ") == ("markdown", None)
    fmt, note = rc.normalize_format("html")
    assert fmt == "text" and "html" in (note or "")


def test_attachment_views_url_resolution(monkeypatch, tmp_path):
    """附件视图 url 三级解析：登记件→raw 端点；uploads 内→uploads 端点；其余→空。"""
    import infrastructure.config as ic
    from domain.messages import rich_content as rc

    root = tmp_path
    monkeypatch.setattr(ic, "get_project_root", lambda: root, raising=False)
    up = root / "apps" / "i-a" / "uploads" / "20261205"
    up.mkdir(parents=True)
    f = up / "x.mp4"
    f.write_bytes(b"vvvv")
    views = rc.attachment_views([
        {"attachment_id": "upload:20261205/x.mp4", "name": "x.mp4",
         "path": str(f), "kind": "video", "size": 4},
        {"attachment_id": "", "name": "y.png", "path": str(up / "y.png"),
         "kind": "image", "size": 0},
        {"attachment_id": "", "name": "z.txt", "path": "/etc/hosts",
         "kind": "file", "size": 0},
    ], "i-a")
    v0, v1, v2 = views
    assert v0["url"] == "/api/app/attachments/upload%3A20261205%2Fx.mp4/raw", v0["url"]
    assert v1["url"].startswith("/internal/voice/uploads?instance=i-a&p=")
    assert "y.png" in v1["url"]
    assert v2["url"] == "", "越界路径的 url 必须为空串（卡片不可点）"


def test_local_image_paths_skips_fences_and_remote():
    """Markdown 本机图片提取：围栏内的图片语法不取；http(s) 不取。"""
    from domain.messages import rich_content as rc

    md = (
        "看这张 ![本地图](/Users/me/a.png)\n\n"
        "```python\n# ![代码里的不算](/tmp/no.png)\n```\n\n"
        "![外链](https://example.com/b.png) ![协议外的](data:image/png;base64,xx)"
    )
    paths = rc.local_image_paths(md)
    assert paths == ["/Users/me/a.png"], paths


def test_local_image_paths_accepts_paths_with_spaces_and_non_ascii():
    """本机图的路径带空格、中文、括号时，要写成尖括号包住的 `![说明](<路径>)`（markdown 的
    规矩：裸串里出现空白就不算图片，页面的解析器也这么认）；路径按网址规矩做过百分号
    转义的，按还原后的算。Windows 上用户名带空格、中文用户名，上传目录就在这种路径下。"""
    from domain.messages import rich_content as rc

    md = "\n".join([
        "![裸串](/abs/a.png)",
        "![带空格和中文](</Users/张三/Library/Application Support/x/屏幕 截图 (1).png>)",
        "![转义过](</tmp/%E5%BC%A0%E4%B8%89/a%20b.png>)",
        '![带标题](</abs/c d.png> "说明")',
        "![裸串带空格](/abs/g h.png)",     # 不合规的写法：不算图片
        "![没闭合](</abs/e.png)",          # 同上
        "![尖括号外链](<https://a.b/c d.png>)",
    ])
    assert rc.local_image_paths(md) == [
        "/abs/a.png",
        "/Users/张三/Library/Application Support/x/屏幕 截图 (1).png",
        "/tmp/张三/a b.png",
        "/abs/c d.png",
    ]


def test_replace_local_image_touches_only_that_path():
    """把本机图换掉（飞书换成 image_key）：同一路径的各处都换、说明文字带过去；
    别的路径、围栏里的、外链的一个字不动。"""
    from domain.messages import rich_content as rc

    md = ("甲 ![一](</tmp/a b.png>) 乙 ![二](</tmp/a%20b.png> \"标题\") 丙 ![三](/tmp/c.png)\n\n"
          "```md\n![四](</tmp/a b.png>)\n```\n![五](<https://a.b/c d.png>)")
    out = rc.replace_local_image(md, "/tmp/a b.png", lambda alt: f"![{alt}](img_key)")
    assert out == ("甲 ![一](img_key) 乙 ![二](img_key) 丙 ![三](/tmp/c.png)\n\n"
                   "```md\n![四](</tmp/a b.png>)\n```\n![五](<https://a.b/c d.png>)")
    assert rc.replace_local_image(md, "/tmp/nope.png", lambda alt: "x") == md
