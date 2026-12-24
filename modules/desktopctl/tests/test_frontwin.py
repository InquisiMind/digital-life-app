"""frontwin「前台窗口」统一事实源回归（2026-12-24 跟随窗口档收口）。"""
import os

import pytest

os.environ.setdefault("DESKTOPCTL_HOME", "/tmp/desktopctl-test-home")

from desktopctl import frontwin                     # noqa: E402


def test_front_window_picks_largest_window_of_front_pid():
    wins = [
        {"window_id": 5, "pid": 2, "owner": "小", "title": "s",
         "bounds": {"x": 0, "y": 0, "width": 200, "height": 100}},
        {"window_id": 9, "pid": 2, "owner": "大", "title": "l",
         "bounds": {"x": 0, "y": 0, "width": 1129, "height": 788}},
        {"window_id": 3, "pid": 7, "owner": "别人", "title": "o",
         "bounds": {"x": 0, "y": 0, "width": 2000, "height": 1000}},
    ]
    out = frontwin.front_window(frontmost_pid_fn=lambda: 2,
                                list_windows_fn=lambda: wins)
    assert out["window_id"] == 9 and out["owner"] == "大"


def test_front_window_none_when_frontless_or_no_windows():
    assert frontwin.front_window(frontmost_pid_fn=lambda: 0,
                                 list_windows_fn=lambda: []) is None
    assert frontwin.front_window(frontmost_pid_fn=lambda: 2,
                                 list_windows_fn=lambda: [
                                     {"window_id": 1, "pid": 99, "owner": "别家",
                                      "title": "w",
                                      "bounds": {"x": 0, "y": 0, "width": 1,
                                                 "height": 1}}]) is None


def test_actions_auto_window_delegates_to_frontwin():
    """actions._auto_window 走同一事实源——替身注入后行为与原实现一致。"""
    from desktopctl.actions import Desktopctl

    class _Ex:
        def list_windows(self, *, on_screen_only=True):
            return [{"window_id": 244, "pid": 2, "owner": "微信", "title": "微信",
                     "bounds": {"x": 299, "y": 147, "width": 800, "height": 600}}]

    ctl = Desktopctl(executor=_Ex())
    ctl._frontmost_pid = lambda: 2
    assert ctl._auto_window() == (244, "微信")
