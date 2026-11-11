"""选屏面板授权路契约（macOS 15/26 屏幕录制新模型，2026-11-12）。

架构=承载子进程（screen_presenter.py，面板 UI 必须有 NSApplication 上下文
才渲染）+ 引擎读帧文件。本文件锁编排纯逻辑：新鲜度判定/指引文案/端点接线
——面板弹出行与回调签名留给真机点击验收。
"""
from __future__ import annotations

import os
import time

import pytest

from infrastructure.computer import sc_picker


@pytest.fixture(autouse=True)
def _clean_state():
    sc_picker._child = None
    yield
    if sc_picker._child is not None and sc_picker._child.poll() is None:
        sc_picker._child.terminate()
    sc_picker._child = None


def _touch_frame(age_s: float) -> None:
    f = sc_picker._latest()
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(b"\x89PNG fake")
    os.utime(f, (time.time() - age_s, time.time() - age_s))


def test_stream_inactive_without_frames():
    assert sc_picker.stream_active() is False
    assert sc_picker.presenting() is False


def test_freshness_window():
    _touch_frame(age_s=5.0)
    assert sc_picker.stream_active() is True    # 60s 窗内=流活跃
    assert sc_picker.capture_via_stream  # 可取帧路径存在
    _touch_frame(age_s=90.0)
    assert sc_picker.stream_active() is False   # 过期即不活跃


def test_capture_without_stream_raises_human_guidance():
    with pytest.raises(RuntimeError) as ei:
        sc_picker.capture_via_stream("/tmp/dl-test-shot.png", auto_present=False)
    assert "整个屏幕" in str(ei.value)   # 指引面向模型+人类，不是裸报错


def test_status_and_consent_endpoints_wired():
    """status 带 sc_picker 三字段；screen-consent 路由已注册（守卫防孤儿端点）。"""
    from application.api import app_config_routes as routes

    text = open(routes.__file__, encoding="utf-8").read()
    assert "post_computer_screen_consent" in text
    assert 'app.router.add_post("/api/app/computer/screen-consent"' in text
    assert "stream_active" in text and "sc_picker" in text
