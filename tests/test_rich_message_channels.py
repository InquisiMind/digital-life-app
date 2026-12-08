"""富消息通道契约（007 切片A/B）：附件登记回执、群发注记真实化、通道格式矩阵。

切片A 范围（T005 的子集）：_register_local_attachments 返回 (atts, failed)
并按扩展名判 kind；_send_app_group 的附件注记不再谎报「暂不支持已丢弃」。
切片B 范围（US1/T032/T049）：R-Speech（语音 markdown 不朗读照上屏落账）、
R-WeChat（markdown 读凭证前拒绝）、format_note（非法取值归一说实话）。
契约：specs/007-rich-message-rendering/contracts/send-message-format.md
"""
from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture()
def two_instances(tmp_path, monkeypatch):
    """tmp root + 双实例 + 注册表 + 群目录（群=通道，账本逐成员落全量）。

    只 patch get_project_root——get_app_instance_id 的 ContextVar 解析链必须
    保持原样（patch 成常量会把 record 链的按实例落库压扁成一锅）；
    需要实例上下文的用例自己 set_current_instance_id。"""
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
    groups = root / "data" / "groups.json"
    groups.parent.mkdir(parents=True, exist_ok=True)
    groups.write_text(json.dumps([
        {"gid": "g1", "name": "测试群", "members": ["i-a", "i-b"],
         "created_at": "2026-12-05T10:00:00", "created_by": "i-a"},
    ]), encoding="utf-8")
    monkeypatch.setattr(ic, "get_project_root", lambda: root, raising=False)
    return root


def _png_bytes() -> bytes:
    import struct
    import zlib

    def chunk(t: bytes, d: bytes) -> bytes:
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00"))
            + chunk(b"IEND", b""))


def test_register_local_attachments_tuple_and_kinds(two_instances):
    """返回 (atts, failed)：存在的文件登记（video 判对），缺失的点名不静默。"""
    from pathlib import Path

    from interfaces.tools import action_tools as at

    good_png = Path(two_instances) / "apps" / "i-a" / "uploads" / "a.png"
    good_png.parent.mkdir(parents=True, exist_ok=True)
    good_png.write_bytes(_png_bytes())
    good_mp4 = Path(two_instances) / "apps" / "i-a" / "uploads" / "b.mp4"
    good_mp4.write_bytes(b"\x00\x00\x00\x20ftypmp42")
    missing = str(Path(two_instances) / "apps" / "i-a" / "uploads" / "ghost.pdf")

    atts, failed = at._register_local_attachments("i-a", [str(good_png), str(good_mp4), missing])
    kinds = sorted(a["kind"] for a in atts)
    assert kinds == ["image", "video"], f"kind 判定错误：{[a['kind'] for a in atts]}"
    assert all(a.get("attachment_id") for a in atts), "登记件必须带 attachment_id"
    assert failed == [missing], f"缺失文件必须进 failed 点名：{failed}"


def test_group_send_attachments_note_truthful(two_instances):
    """群发带附件：附件随发（不再谎报「群通道暂不支持已丢弃」）；
    注记只点名登记失败的文件；全文入账（不截 2000）。"""
    import infrastructure.config as ic
    from pathlib import Path

    from interfaces.tools.action_tools import _send_app_group

    good = Path(two_instances) / "apps" / "i-a" / "uploads" / "g.png"
    good.parent.mkdir(parents=True, exist_ok=True)
    good.write_bytes(_png_bytes())
    missing = str(Path(two_instances) / "apps" / "i-a" / "uploads" / "nope.bin")

    long_text = "群发正文" * 600   # 2400 字 > 旧 2000 截断
    # 发送者上下文（自己是谁、广播 token 链）走 ContextVar，不打桩
    token = ic.set_current_instance_id("i-a")
    try:
        out = _send_app_group("app:group:g1", long_text, [str(good), missing])
    finally:
        ic.reset_current_instance_id(token)
    res = json.loads(out)
    assert res["sent"] is True, res
    note = res.get("attachments_error") or ""
    assert "暂不支持" not in note, f"群通道早已支持附件，注记不得谎报：{note}"
    assert "nope.bin" in note, f"登记失败文件应被点名：{note}"
    assert res["note"].count("nope.bin") >= 1

    # 账本：自己落 out 全文（无提示行——提示行只在广播副本）；成员落 in
    # 全文 + 提示行（模型感知投影不变，FR-018）；两侧附件都在账
    import domain.lifecycle.voice_channel as cl
    import domain.messages as _dm

    for iid, direction in (("i-a", "out"), ("i-b", "in")):
        tok = ic.set_current_instance_id(iid)
        try:
            rows = _dm.read_conversation(platform="app", conversation_id="app:group:g1",
                                        limit=5, offset=0)
        finally:
            ic.reset_current_instance_id(tok)
        row = next((r for r in rows if r.get("direction") == direction), None)
        assert row is not None, f"{iid} 库无群账 {direction} 行：{[(r['direction'], len(r['text'])) for r in rows]}"
        assert row["text"].startswith(long_text), (
            f"{iid} {direction} 行不是全文开头（可能被截断）：len={len(row['text'])}")
        if direction == "out":
            assert len(row["text"]) == len(long_text), (
                f"自己 out 行应存纯全文 {len(long_text)}，实际 {len(row['text'])}")
        else:
            assert "[附件·图片]" in row["text"], "广播副本必须保留提示行（FR-018）"
        atts = json.loads(row.get("attachments_json") or "[]")
        assert atts and atts[0]["name"] == "g.png", f"{iid} 群账附件缺失：{atts}"


# ── 切片B/US1：通道格式矩阵（007 契约 §4）─────────────────────────

class _FakeVoiceHub:
    """capture notify_agent_voice_reply / push_json_event 的假 hub。"""

    _session = None   # 回声比对分支读到 None 直接跳过

    def __init__(self):
        self.voice_replies = []

    def notify_agent_voice_reply(self, iid, text, format="text", attachments=None):
        self.voice_replies.append({"iid": iid, "text": text,
                                   "format": format, "attachments": attachments})

    def push_json_event(self, iid, ev):
        pass


def test_voice_markdown_not_spoken(two_instances, monkeypatch):
    """R-Speech（T032）：format=markdown 走语音通道——不进 TTS、不登记回声
    基准，但照常推活窗（带 format）+ 落账全文（format=markdown）+ 回执
    sent:true 附「未朗读」注记（sent 语义=已投递，不是已朗读）。"""
    import infrastructure.config as ic
    from interfaces.tools import action_tools as at

    def _no_speak(*a, **k):
        raise AssertionError("markdown 不得进 TTS（R-Speech）")

    hub = _FakeVoiceHub()
    monkeypatch.setattr("infrastructure.perception.voice_output.speak", _no_speak)
    monkeypatch.setattr("infrastructure.perception.voice_output.is_tts_enabled",
                        lambda iid: True)
    monkeypatch.setattr("infrastructure.perception.web_voice.get_web_voice_hub",
                        lambda: hub)

    # 不带尾换行：账本写入侧 text.strip()（既有行为）只剥首尾空白，
    # 内部空行/换行原样——markdown 语义（表格/代码块）恰好只依赖内部空白
    md_text = "# 日报\n\n| 项 | 值 |\n|---|---|\n| 甲 | 1 |"
    token = ic.set_current_instance_id("i-a")
    try:
        out = at._send_voice_local("customer:x_voice", md_text, {}, [], fmt="markdown")
    finally:
        ic.reset_current_instance_id(token)
    res = json.loads(out)
    assert res["sent"] is True, res
    assert res["format"] == "markdown"
    assert "未朗读" in res.get("note", ""), res.get("note")
    assert hub.voice_replies, "markdown 也必须推活窗（只显示不朗读≠不上屏）"
    assert hub.voice_replies[0]["format"] == "markdown"
    assert hub.voice_replies[0]["text"] == md_text

    import domain.lifecycle.voice_channel as cl
    import domain.messages as _dm

    tok = ic.set_current_instance_id("i-a")
    try:
        rows = _dm.read_conversation(platform="voice", direction="out",
                                    limit=5, offset=0)
    finally:
        ic.reset_current_instance_id(tok)
    row = next(r for r in rows if r["text"] == md_text)
    assert row.get("format") == "markdown", f"账本行 format 错：{row.get('format')!r}"


def test_voice_text_still_spoken(two_instances, monkeypatch):
    """format=text（缺省）照旧朗读——R-Speech 只豁免 markdown。"""
    import infrastructure.config as ic
    from interfaces.tools import action_tools as at

    calls = []
    hub = _FakeVoiceHub()
    monkeypatch.setattr("infrastructure.perception.voice_output.is_tts_enabled",
                        lambda iid: True)
    monkeypatch.setattr(
        "infrastructure.perception.voice_output.speak",
        lambda text, voice=None, rate=None: calls.append(text) or True)
    monkeypatch.setattr("infrastructure.perception.web_voice.web_tts_voice",
                        lambda iid: "")
    monkeypatch.setattr("infrastructure.perception.web_voice.web_tts_rate",
                        lambda: 1.0)
    monkeypatch.setattr("infrastructure.perception.web_voice.get_web_voice_hub",
                        lambda: hub)

    token = ic.set_current_instance_id("i-a")
    try:
        out = at._send_voice_local("customer:x_voice", "你好呀。", {}, [])
    finally:
        ic.reset_current_instance_id(token)
    res = json.loads(out)
    assert res["sent"] is True, res
    assert res.get("format") == "text"
    assert calls == ["你好呀。"], f"TTS 调用异常：{calls}"


def test_wechat_markdown_rejected_before_credentials(two_instances):
    """R-WeChat（T049/FR-025）：markdown 在读凭证与联网**之前**直接拒绝——
    不进 clawbot 发送器，回执 not_sent_reason=format_unsupported + 明确文案。"""
    from unittest.mock import patch

    from interfaces.tools import action_tools as at

    def _must_not_run(*a, **k):
        raise AssertionError("wechat+markdown 不得进入发送器（应提前拦截）")

    with patch.object(at, "_send_wechat_clawbot", _must_not_run):
        out = at._express_one({"format": "markdown", "text": "hi"}, "wechat:dm:wx_1")
    res = json.loads(out)
    assert res["sent"] is False, res
    assert res["not_sent_reason"] == "format_unsupported"
    assert res["format"] == "markdown"
    assert "只支持纯文本" in res["error"]


def test_wechat_text_passes_through(two_instances):
    """format=text（缺省）不受闸影响，照常进发送器。"""
    from unittest.mock import patch

    from interfaces.tools import action_tools as at

    with patch.object(at, "_send_wechat_clawbot",
                      MagicMock(return_value=json.dumps({"sent": True}))) as m:
        out = at._express_one({"text": "hi"}, "wechat:dm:wx_1")
    assert json.loads(out)["sent"] is True
    assert m.call_count == 1


def test_format_note_in_receipt(two_instances):
    """007 契约 §2：非法 format 取值归一为 text，回执带 format_note 说实话；
    合法 markdown 则 format=markdown 且无注记。"""
    import infrastructure.config as ic
    from interfaces.tools import action_tools as at

    token = ic.set_current_instance_id("i-a")
    try:
        out_bad = at._express_one({"format": "html", "text": "hi",
                                   "channel": "app:group:g1"}, "app:group:g1")
        out_md = at._express_one({"format": "markdown", "text": "hi",
                                  "channel": "app:group:g1"}, "app:group:g1")
    finally:
        ic.reset_current_instance_id(token)
    bad = json.loads(out_bad)
    assert bad["sent"] is True
    assert bad["format"] == "text", "非法取值必须归一为 text"
    assert "html" in bad.get("format_note", ""), bad
    md = json.loads(out_md)
    assert md["format"] == "markdown"
    assert not md.get("format_note")


def test_markdown_local_images_registered_and_deduped(two_instances, monkeypatch):
    """R-MarkdownImages（US2/T028）：语音通道 markdown 里的本机图片自动登记为
    附件（与 attachments= 按 path 去重）；围栏代码块内的路径不取。"""
    import infrastructure.config as ic
    from pathlib import Path
    from unittest.mock import MagicMock

    from interfaces.tools import action_tools as at

    png = Path(two_instances) / "apps" / "i-a" / "uploads" / "inline.png"
    png.parent.mkdir(parents=True, exist_ok=True)
    png.write_bytes(_png_bytes())

    class _Hub:
        _session = None
        def notify_agent_voice_reply(self, *a, **k):
            pass
        def push_json_event(self, *a, **k):
            pass

    hub = _Hub()
    monkeypatch.setattr("infrastructure.perception.voice_output.is_tts_enabled",
                        lambda iid: True)
    monkeypatch.setattr("infrastructure.perception.voice_output.speak",
                        MagicMock(return_value=True))
    monkeypatch.setattr("infrastructure.perception.web_voice.web_tts_voice",
                        lambda iid: "")
    monkeypatch.setattr("infrastructure.perception.web_voice.web_tts_rate",
                        lambda: 1.0)
    monkeypatch.setattr("infrastructure.perception.web_voice.get_web_voice_hub",
                        lambda: hub)

    fenced = Path(two_instances) / "apps" / "i-a" / "uploads" / "fenced.png"
    fenced.write_bytes(_png_bytes())   # 只出现在围栏代码块内——提取必须无视它
    md_text = (f"看这张\n\n![内联]({png})\n\n"
               f"```python\nf = '![]({png})'\ng = '![]({fenced})'\n```\n")
    token = ic.set_current_instance_id("i-a")
    try:
        out = at._send_voice_local("customer:x_voice", md_text, {}, [],
                                   attach_files=[str(png)], fmt="markdown")
    finally:
        ic.reset_current_instance_id(token)
    res = json.loads(out)
    assert res["sent"] is True
    assert res.get("attachments_error") in (None, ""), res

    import domain.lifecycle.voice_channel as cl
    import domain.messages as _dm

    tok = ic.set_current_instance_id("i-a")
    try:
        rows = _dm.read_conversation(platform="voice", direction="out",
                                    limit=5, offset=0)
    finally:
        ic.reset_current_instance_id(tok)
    row = next(r for r in rows if r["text"].startswith("看这张"))
    atts = json.loads(row.get("attachments_json") or "[]")
    # 按 path 去重：源码内联 + attachments= 指向同一文件 → 只登记一份
    paths = [a.get("path") for a in atts]
    assert paths.count(str(png)) == 1, f"重复登记：{paths}"
    assert str(fenced) not in paths, "围栏代码块内的图片路径不得被提取（代码示例不是图片）"
    assert atts and atts[0]["kind"] == "image"
    assert all(a.get("attachment_id") for a in atts), "内联图必须拿到登记 id（前端寻址靠它）"
