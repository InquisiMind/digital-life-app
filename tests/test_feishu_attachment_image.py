"""飞书附件图片分流（2026-11-10 zhp 报"发图 2300"修复锁定）。

根因：png/jpg 曾被映射 file_type="opus"（语音）上传 im/v1/files + file 消息
发送 → 飞书 2300 文件类型与消息类型不匹配。修复：图片走 im/v1/images 拿
image_key + msg_type=image；非图片维持 files+file（音频 opus 合法）。
"""

from unittest.mock import patch, MagicMock

from interfaces.tools.action_tools import (
    _send_feishu_file_messages,
    _FEISHU_IMAGE_EXTS,
    _FEISHU_FILE_TYPE_BY_EXT,
)


def _fake_response(code=0, key="img_xxx"):
    r = MagicMock()
    r.json.return_value = {"code": code, "data": {("image_key" if key == "img_xxx" else "file_key"): key}}
    return r


def test_image_exts_are_not_file_types():
    """图片扩展名不再出现在 files 的 opus/文件映射里。"""
    for ext in ("png", "jpg", "jpeg", "webp"):
        assert ext not in _FEISHU_FILE_TYPE_BY_EXT, f"{ext} 仍走 files 映射"
        assert ext in _FEISHU_IMAGE_EXTS
    assert "mp3" in _FEISHU_FILE_TYPE_BY_EXT  # 音频走 files/opus 合法


def test_image_uses_images_endpoint_and_image_message(tmp_path):
    """png → im/v1/images 上传 + msg_type=image（image_key）。"""
    img = tmp_path / "shot.png"
    img.write_bytes(b"\x89PNG fake")
    calls = []

    def fake_post(url, **kw):
        calls.append(url)
        if "tenant_access_token" in url:
            r = MagicMock(); r.json.return_value = {"tenant_access_token": "t", "code": 0}; return r
        if url.endswith("/im/v1/images"):
            return _fake_response(0, "img_xxx")
        return _fake_response(0, "file_xxx")

    with patch("httpx.post", side_effect=fake_post), \
         patch("httpx.get", return_value=MagicMock(json=lambda: {"code": 0, "data": {"tenant_access_token": "t"}})):
        out = _send_feishu_file_messages("app", "sec", "oc_x", [str(img)])
        import httpx as _hx
        msgs_calls = [c for c in _hx.post.call_args_list if "/im/v1/messages?" in c.args[0]]
    assert out[0]["ok"] is True, out
    assert any(u.endswith("/im/v1/images") for u in calls), calls
    assert not any(u.endswith("/im/v1/files") for u in calls), calls
    body = msgs_calls[-1].kwargs["json"]
    assert body["msg_type"] == "image"
    assert "image_key" in body["content"]


def test_non_image_still_uses_files(tmp_path):
    """pdf → 仍走 im/v1/files + msg_type=file（file_key）。"""
    pdf = tmp_path / "doc.pdf"
    pdf.write_bytes(b"%PDF fake")
    calls = []

    def fake_post(url, **kw):
        calls.append(url)
        if "tenant_access_token" in url:
            r = MagicMock(); r.json.return_value = {"tenant_access_token": "t", "code": 0}; return r
        return _fake_response(0, "file_xxx")

    with patch("httpx.post", side_effect=fake_post), \
         patch("httpx.get", return_value=MagicMock(json=lambda: {"code": 0, "data": {"tenant_access_token": "t"}})):
        out = _send_feishu_file_messages("app", "sec", "oc_x", [str(pdf)])
        import httpx as _hx
        msgs_calls = [c for c in _hx.post.call_args_list if "/im/v1/messages?" in c.args[0]]
    assert out[0]["ok"] is True, out
    assert any(u.endswith("/im/v1/files") for u in calls), calls
    assert not any(u.endswith("/im/v1/images") for u in calls), calls
    body = msgs_calls[-1].kwargs["json"]
    assert body["msg_type"] == "file"
    assert "file_key" in body["content"]
