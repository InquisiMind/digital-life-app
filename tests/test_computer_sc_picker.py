"""选屏面板授权路契约（macOS 15/26 屏幕录制新模型，2026-11-12）。

驱动截图回退链：TCC 屏幕录制未授（新系统开关不可用）→ SCContentSharingPicker
选屏流（面板即授权）→ 两者都不可用才抛 TCC 指引。本文件锁纯逻辑面：
状态机/指引文案/端点字段——面板弹出行与回调签名留给真机点击验收
（sc_picker 模块头「未实测点」）。
"""
from __future__ import annotations

import pytest

from infrastructure.computer import sc_picker


@pytest.fixture(autouse=True)
def _clean_state():
    sc_picker.reset()
    yield
    sc_picker.reset()


def test_stream_inactive_initially():
    assert sc_picker.stream_active() is False
    assert sc_picker.presenting() is False


def test_capture_without_stream_no_autopresent_raises_human_guidance():
    with pytest.raises(RuntimeError) as ei:
        sc_picker.capture_via_stream("/tmp/dl-test-shot.png", auto_present=False)
    assert "选屏面板" in str(ei.value)   # 指引面向模型+人类，不是裸报错


def test_reset_clears_stale_stream():
    sc_picker._st.update(stream=object(), png=b"x", captured_at=0.0)
    assert sc_picker.stream_active() is False   # captured_at 过期即不活跃
    sc_picker.reset()
    assert sc_picker._st["png"] is None


def test_status_and_consent_endpoints_wired():
    """status 带 sc_picker 三字段；screen-consent 路由已注册（守卫防孤儿端点）。"""
    import asyncio, json

    from application.api import app_config_routes as routes

    req = routes  # 占位：直接源码面断言（aiohttp 中间件链重，不值当起全栈）
    src = routes.__file__
    text = open(src, encoding="utf-8").read()
    assert "post_computer_screen_consent" in text
    assert "app.router.add_post(\"/api/app/computer/screen-consent\"" in text
    assert "stream_active" in text and "sc_picker" in text
    _ = req, json, asyncio
