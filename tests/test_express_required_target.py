# -*- coding: utf-8 -*-
"""express_to_human 必填制测试（2026-09-24 zhp 定稿；2026-11-10 二次收紧）。

三起误发事故（9/16、9/22、9/24）根治：留空 chat_id/channel 一律报错并附
「猜我想发的窗口」清单；不再走 LRU/事件源隐式路由。2026-11-10 zhp 收紧：
"为空的时候，甚至应该发送失败"——语音唤醒兜底/voice:default 例外全部取消，
没有任何猜目标路径；channel 是唯一目标权威（chat_id 为兼容层，channel 已给
时被忽略）。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import interfaces.tools.action_tools as at
from interfaces.tools.action_tools import _express_one


class _RT:
    """runtime_context 打桩：可设事件源窗口/平台。"""

    def __init__(self, chat_id="", platform="feishu"):
        self.chat_id, self.platform = chat_id, platform

    def get_current_event_chat_id(self):
        return self.chat_id

    def get_current_event_platform(self):
        return self.platform


def _patch_rt(monkeypatch, rt):
    import domain.lifecycle.runtime_context as rtc
    monkeypatch.setattr(rtc, "get_current_event_chat_id", rt.get_current_event_chat_id, raising=False)
    monkeypatch.setattr(rtc, "get_current_event_platform", rt.get_current_event_platform, raising=False)


def _patch_chats(monkeypatch, rows):
    import domain.contacts as contacts_mod
    monkeypatch.setattr(contacts_mod, "list_chats", lambda limit=50: rows, raising=False)


ROWS_3 = [
    {"chat_id": "oc_0d5fAAA", "name": "李明和他的跟班", "type": "group", "notes": "", "updated_at": "2026-09-24T14:58:00"},
    {"chat_id": "oc_818fBBB", "name": "李明", "type": "p2p", "notes": "", "updated_at": "2026-09-24T15:02:00"},
    {"chat_id": "oc_f2f6CCC", "name": "demo 协作群", "type": "group", "notes": "", "updated_at": "2026-09-24T11:02:00"},
]


def test_empty_target_errors_with_window_list(monkeypatch):
    _patch_rt(monkeypatch, _RT(chat_id="oc_0d5fAAA", platform="feishu"))
    _patch_chats(monkeypatch, ROWS_3)
    out = json.loads(_express_one({"text": "hi"}, channel=""))
    assert out.get("sent") is False
    assert "必填" in out["error"]
    assert "猜我想发的窗口" in out["error"]
    # 事件源标 ★ 且排首位
    first = out["candidates"][0]
    assert first["chat_id"] == "oc_0d5fAAA"
    assert out["error"].splitlines()[1].startswith("★ oc_0d5fAAA")
    # ≤6 窗口全列
    assert len(out["candidates"]) == 3


def test_more_than_six_takes_recent_five(monkeypatch):
    rows = [
        {"chat_id": "oc_w%03d" % i, "name": "群%d" % i, "type": "group", "notes": "",
         "updated_at": "2026-09-24T1%d:00:00" % i}
        for i in range(8)
    ]
    _patch_rt(monkeypatch, _RT(chat_id="", platform="feishu"))
    _patch_chats(monkeypatch, rows)
    out = json.loads(_express_one({"text": "hi"}, channel=""))
    assert out.get("sent") is False
    assert len(out["candidates"]) == 5  # 最近活跃 5 个


def test_voice_wake_empty_also_errors(monkeypatch):
    """2026-11-10 收紧：语音唤醒不再是例外——channel 留空=发送失败。"""
    _patch_rt(monkeypatch, _RT(chat_id="", platform="voice"))
    _patch_chats(monkeypatch, ROWS_3)
    out = json.loads(_express_one({"text": "hi"}, channel=""))
    assert out.get("sent") is False
    assert "必填" in out["error"]


def test_voice_default_marker_errors(monkeypatch):
    """voice:default 自动归一例外取消，与其他 default 标记一律拦截。"""
    _patch_rt(monkeypatch, _RT(chat_id="oc_818fBBB", platform="voice"))
    _patch_chats(monkeypatch, ROWS_3)
    out = json.loads(_express_one({"text": "hi"}, channel="voice:default"))
    assert out.get("sent") is False
    assert "已拦截" in out["error"]


def test_default_marker_errors_not_lru(monkeypatch):
    _patch_rt(monkeypatch, _RT(chat_id="oc_818fBBB", platform="feishu"))
    _patch_chats(monkeypatch, ROWS_3)
    out = json.loads(_express_one({"text": "hi"}, channel="feishu:default"))
    assert out.get("sent") is False
    assert "已拦截" in out["error"]
    assert "猜我想发的窗口" in out["error"]


# ── 2026-11-10 通道权威契约：channel 唯一目标权威，通道形 chat_id 升级兼容 ──

def test_channel_shaped_chat_id_promotes(monkeypatch):
    """chat_id 填通道 ID（customer:*_voice）→ 按通道理解，不再包 feishu:dm: 打飞书。"""
    _patch_rt(monkeypatch, _RT(chat_id="", platform="voice"))
    captured = {}
    monkeypatch.setattr(at, "_send_voice_local",
                        lambda channel, text, ctx, men, **kw: captured.update(ch=channel) or '{"sent": true}')
    out = json.loads(_express_one({"text": "hi", "chat_id": "customer:zhp_voice"}, channel=""))
    assert captured["ch"] == "customer:zhp_voice"
    assert out.get("sent") is True


def test_explicit_channel_beats_chat_id(monkeypatch):
    """channel 显式给值时不被 chat_id 抢路由（与多通道扇出层同一语义）。"""
    _patch_rt(monkeypatch, _RT(chat_id="app:group:59de34d6287f", platform="voice"))
    captured = {}
    monkeypatch.setattr(at, "_send_voice_local",
                        lambda channel, text, ctx, men, **kw: captured.update(ch=channel) or '{"sent": true}')
    out = json.loads(_express_one(
        {"text": "hi", "chat_id": "customer:zhp_voice", "wait_reply": "none"},
        channel="customer:zhp_voice"))
    assert captured["ch"] == "customer:zhp_voice"
    assert not captured["ch"].startswith("feishu:dm:")


def test_explicit_voice_target_not_group_hijacked(monkeypatch):
    """群唤醒上下文里显式语音目标直达语音路径（旧"群禁声闸"劫持已删）。

    实证：小满在内部群任务上下文里 channel=customer:zhp_voice 被旧闸整条
    转发进群（sent→app:group:*，主人一个字收不到）。
    """
    _patch_rt(monkeypatch, _RT(chat_id="app:group:59de34d6287f", platform="voice"))
    captured = {}
    monkeypatch.setattr(at, "_send_voice_local",
                        lambda channel, text, ctx, men, **kw: captured.update(ch=channel) or '{"sent": true}')
    out = json.loads(_express_one({"text": "hi", "wait_reply": "none"}, channel="customer:zhp_voice"))
    assert captured["ch"] == "customer:zhp_voice"  # 到语音路径，而非 app:group:*
    assert out.get("sent") is True


def test_explicit_chat_id_unaffected(monkeypatch):
    _patch_rt(monkeypatch, _RT(chat_id="oc_0d5fAAA", platform="feishu"))
    _patch_chats(monkeypatch, ROWS_3)
    out = json.loads(_express_one({"text": "hi", "chat_id": "oc_818fBBB"}, channel=""))
    # 显式 chat_id 正常走渠道解析，不进必填报错
    assert "必填" not in (out.get("error") or "")
