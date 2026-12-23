"""发送面回归——文字/文件两条路 + 参数闸。剪贴板真调用在验收里打，这里打替身。"""
from __future__ import annotations

import os

os.environ.setdefault("DESKTOPCTL_HOME", "/tmp/desktopctl-test-home")

from desktopctl.actions import Desktopctl          # noqa: E402
from desktopctl.config import Config               # noqa: E402


class FakeExecutor:
    def __init__(self):
        self.typed: list[str] = []
        self.keys: list[str] = []
        self.clicks: list[tuple] = []

    def screen_size(self):
        return (1024, 640)

    def click(self, x, y, **kw):
        self.clicks.append((x, y))
        return {"ok": True}

    def type_text(self, text):
        self.typed.append(text)
        return {"ok": True, "chars": len(text)}

    def press_key(self, key, modifiers=None):
        self.keys.append(key)
        return {"ok": True}


def _ctl(ex):
    return Desktopctl(cfg=Config(), executor=ex, ax=object(), grounder=None)


def test_send_text_focuses_and_types():
    ex = FakeExecutor()
    ctl = _ctl(ex)
    # click 走视觉定位——替身里没有 grounder 会炸，改用无 target 的直打路
    out = ctl.send({"text": "你好", "window_id": 42})
    assert out["ok"] is True and out["mode"] == "text"
    assert ex.typed == ["你好"] and ex.clicks == []


def test_send_requires_something_to_send():
    out = _ctl(FakeExecutor()).send({"window_id": 42})
    assert out["ok"] is False and out["error"] == "bad_args"


def test_send_rejects_both_text_and_file():
    out = _ctl(FakeExecutor()).send({"text": "a", "file": "b", "window_id": 1})
    assert out["ok"] is False and out["error"] == "bad_args"


def test_send_needs_destination():
    out = _ctl(FakeExecutor()).send({"text": "a"})
    assert out["ok"] is False and out["error"] == "bad_args"


def test_send_file_pastes_and_optionally_sends(tmp_path):
    ex = FakeExecutor()
    ctl = _ctl(ex)
    f = tmp_path / "天气记录.txt"
    f.write_text("今天（12月21日）上海：阴", encoding="utf-8")
    ctl._clipboard_put_file = lambda p: None   # 真剪贴板调用在验收打
    out = ctl.send({"file": str(f), "window_id": 42})
    assert out["ok"] is True and out["mode"] == "file"
    assert out["via"] == "clipboard+paste" and "sent" not in out
    assert ex.keys == ["cmd+v"]
    out2 = ctl.send({"file": str(f), "window_id": 42, "enter": True})
    assert out2["sent"] is True and ex.keys == ["cmd+v", "cmd+v", "Return"]


def test_send_file_missing_reports(tmp_path):
    out = _ctl(FakeExecutor()).send({"file": str(tmp_path / "没有.txt"),
                                     "window_id": 1})
    assert out["ok"] is False and out["error"] == "bad_args"


# ── read-title 读眼（原子感知件，不是闸——zhp 2026-12-23 裁决不加方法层限制）──

def _seeing_ctl(ex, title_ocr_text, expect_raise=None):
    ctl = _ctl(ex)
    ctl.screenshot = lambda args: {"ok": True, "image_path": "/tmp/shot.jpg",
                                   "width": 1024, "height": 432}
    if expect_raise is not None:
        ctl._title_reader = lambda img, box: (_ for _ in ()).throw(expect_raise)
    else:
        ctl._title_reader = lambda img, box: title_ocr_text
    return ctl


def test_read_title_reports_ocr_and_match():
    ctl = _seeing_ctl(FakeExecutor(), "文件传输助手")
    out = ctl.read_title({"window_id": 42, "expect": "文件传输助手"})
    assert out["ok"] is True and out["match"] is True
    out2 = _seeing_ctl(FakeExecutor(), "某群 (31)").read_title(
        {"window_id": 42, "expect": "文件传输助手"})
    assert out2["ok"] is False and out2["error"] == "target_mismatch"
    out3 = _seeing_ctl(FakeExecutor(), "随便什么").read_title({"window_id": 42})
    assert out3["ok"] is True and out3["title_ocr"] == "随便什么"
