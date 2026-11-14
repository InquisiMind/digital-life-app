"""实例级事件订阅闸单测（2026-09-28 语义 + 2026-11-14 passthrough 扩充锁定）。

订阅闸语义：apps/{iid}/config/event_subscriptions.yaml 显式名单=只收列出的
kind；缺文件=全收。message/group_message/birth 是人发消息必须能叫醒，永远
放行；screen_frame（2026-11-14）是截图工具契约的组成部分——工具返回文本
承诺"画面已送达"，订阅闸拦下它=工具说谎，且全程无日志线索（静默失效实案：
视觉直达上线当日下午被 agent 自己说破）。工具自面孔事件不过订阅审查。
"""
from __future__ import annotations

import pytest

import domain.lifecycle.events as events_mod


@pytest.fixture()
def strict_list(monkeypatch):
    """模拟贝塔式严格订阅名单（不含 screen_frame）。"""
    monkeypatch.setattr(events_mod, "_load_event_subscriptions",
                        lambda iid: {"vital_threshold", "initiative", "timer"})


def test_screen_frame_passes_strict_list(strict_list):
    assert events_mod._subscription_allows(
        "screen_frame", "instance:6f307170-0000") is True


def test_message_family_still_passthrough(strict_list):
    for kind in ("message", "group_message", "birth"):
        assert events_mod._subscription_allows(kind, "instance:x") is True


def test_unsubscribed_kind_blocked_by_strict_list(strict_list):
    """名单外的普通事件仍被拦（订阅闸本体语义不被 passthrough 扩充稀释）。"""
    assert events_mod._subscription_allows(
        "initiative", "instance:6f307170-0000") is True      # 名单内
    assert events_mod._subscription_allows(
        "nurture_energy", "instance:6f307170-0000") is False  # 名单外


def test_no_subscription_config_allows_all(monkeypatch):
    monkeypatch.setattr(events_mod, "_load_event_subscriptions",
                        lambda iid: None)
    assert events_mod._subscription_allows(
        "nurture_energy", "instance:x") is True


def test_non_instance_channel_not_gated(strict_list):
    assert events_mod._subscription_allows("nurture_energy", "default") is True
