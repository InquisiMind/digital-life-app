"""视觉跟随闸回归——旗标文件控制 screen_frame 是否叫醒（2026-12-23 CLI 化配套）。"""
import importlib

from domain.lifecycle import events as lifecycle_events


def _reload():
    importlib.reload(lifecycle_events)
    return lifecycle_events


def test_screen_frame_passes_by_default(tmp_path, monkeypatch):
    ev = _reload()
    monkeypatch.chdir(tmp_path)   # 无旗标文件 = 跟随开（现状兼容）
    assert ev._subscription_allows("screen_frame", "instance:abc") is True


def test_screen_frame_blocked_when_follow_off(tmp_path, monkeypatch):
    ev = _reload()
    cfg = tmp_path / "apps" / "abc" / "config"
    cfg.mkdir(parents=True)
    (cfg / "visual_follow").write_text("off\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert ev._subscription_allows("screen_frame", "instance:abc") is False


def test_screen_frame_on_wins_over_stale_cache(tmp_path, monkeypatch):
    ev = _reload()
    cfg = tmp_path / "apps" / "abc" / "config"
    cfg.mkdir(parents=True)
    (cfg / "visual_follow").write_text("off\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert ev._subscription_allows("screen_frame", "instance:abc") is False
    (cfg / "visual_follow").unlink()
    assert ev._subscription_allows("screen_frame", "instance:abc") is True


def test_other_passthrough_kinds_unaffected(tmp_path, monkeypatch):
    ev = _reload()
    cfg = tmp_path / "apps" / "abc" / "config"
    cfg.mkdir(parents=True)
    (cfg / "visual_follow").write_text("off\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert ev._subscription_allows("tool_result", "instance:abc") is True
    assert ev._subscription_allows("message", "instance:abc") is True


# ── 落点回证=动作收据，直通不受跟随门管（2026-12-23 zhp：定位单不许裸像素
# 定稿，回证是点击结果的一部分）─────────────────────────────────────────────

CLICK_RECEIPT_SOURCE = "cli:desktopctl:click"


def test_click_receipt_passes_even_when_follow_off(tmp_path, monkeypatch):
    ev = _reload()
    cfg = tmp_path / "apps" / "abc" / "config"
    cfg.mkdir(parents=True)
    (cfg / "visual_follow").write_text("off\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert ev._subscription_allows("screen_frame", "instance:abc",
                                   source=CLICK_RECEIPT_SOURCE) is True


def test_screenshot_frame_still_gated_when_receipt_passes(tmp_path, monkeypatch):
    ev = _reload()
    cfg = tmp_path / "apps" / "abc" / "config"
    cfg.mkdir(parents=True)
    (cfg / "visual_follow").write_text("off\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    # 同一跟随关状态：CLI 自报收据全家直通（feaed6a——模型自己调 screenshot
    # 拿回的帧与 click 回证同权，terminal 工具没有第二条进上下文的路）；
    # 无 source 的跟随馈源照旧被拦——两者解耦
    assert ev._subscription_allows("screen_frame", "instance:abc",
                                   source=CLICK_RECEIPT_SOURCE) is True
    assert ev._subscription_allows("screen_frame", "instance:abc",
                                   source="cli:desktopctl:screenshot") is True
    assert ev._subscription_allows("screen_frame", "instance:abc") is False
