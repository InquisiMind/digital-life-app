"""无事件源唤醒（timer/routine/initiative）装配近期往来流水（2026-12-14 施工单二）。

动机：这类 session 天生什么都没看过，播报首条必白挨发送关卡二一拦（12-14
实证：技术报首条被拦、重写重发才过）。变体 A（zhp 拍板）：装配时注入本实例
近期有真实往来的通道流水——走既有 _inject_chat_stream_block，展示即
mark_channel_viewed=真看过；关卡二语义不动（冷目标通道仍拦）。三档
WAKE_INJECT_RECENT=off|shadow|on，缺省 shadow 只记日志不注入（影子先行）。
"""
import logging
import sqlite3
from datetime import timedelta

import pytest

from domain.lifecycle import scheduler
from domain.lifecycle.clock import now_dt


CHATS = ["oc_alpha", "oc_beta"]


def _iso(hours_delta: float) -> str:
    """与 messages 写侧同口径的本地 ISO 串（毫秒精度）。"""
    return (now_dt() - timedelta(hours=hours_delta)).isoformat(
        timespec="milliseconds")


@pytest.fixture
def patched_inject(monkeypatch):
    calls = {"inject": [], "marked": []}

    def _fake_inject(chat_id, session_id, history):
        calls["inject"].append(chat_id)
        history.append({"role": "user", "content": f"stream:{chat_id}",
                        "_sys_tool": "chat_stream"})
        return True

    monkeypatch.setattr(scheduler, "_inject_chat_stream_block", _fake_inject)
    import domain.lifecycle.channel_views as cv
    monkeypatch.setattr(cv, "mark_channel_viewed",
                        lambda c: calls["marked"].append(c))
    monkeypatch.setattr(scheduler, "_recent_traffic_chats",
                        lambda *, hours=24.0, cap=5: list(CHATS))
    return calls


def test_shadow_default_only_logs(patched_inject, monkeypatch, caplog):
    """缺省 shadow：只记会注入哪些通道，不注入、不登记。"""
    monkeypatch.delenv("WAKE_INJECT_RECENT", raising=False)
    history: list = []
    with caplog.at_level(logging.INFO, logger="digital_life.lifecycle.scheduler"):
        scheduler._inject_recent_traffic_chats("timer", "sess-t", history)
    assert history == []
    assert patched_inject == {"inject": [], "marked": []}
    assert any("mode=shadow" in r.message for r in caplog.records)


def test_on_injects_and_marks(patched_inject, monkeypatch):
    """on：近期往来通道逐个注入，展示即登记 viewed。"""
    monkeypatch.setenv("WAKE_INJECT_RECENT", "on")
    history: list = []
    scheduler._inject_recent_traffic_chats("routine", "sess-r", history)
    assert [m["content"] for m in history] == [f"stream:{c}" for c in CHATS]
    assert patched_inject["marked"] == CHATS


def test_inject_failure_does_not_mark(monkeypatch):
    """注入返回 False（无可引导行）→ 不登记 viewed（没看过就没看过）。"""
    monkeypatch.setenv("WAKE_INJECT_RECENT", "on")
    monkeypatch.setattr(scheduler, "_inject_chat_stream_block",
                        lambda *a, **k: False)
    monkeypatch.setattr(scheduler, "_recent_traffic_chats",
                        lambda *, hours=24.0, cap=5: ["oc_x"])
    import domain.lifecycle.channel_views as cv
    marked: list = []
    monkeypatch.setattr(cv, "mark_channel_viewed", lambda c: marked.append(c))
    scheduler._inject_recent_traffic_chats("initiative", "sess-i", [])
    assert marked == []


def test_off_is_noop(patched_inject, monkeypatch):
    """off=现状：不查、不注入、不登记。"""
    monkeypatch.setenv("WAKE_INJECT_RECENT", "off")
    scheduler._inject_recent_traffic_chats("timer", "sess-t", [])
    assert patched_inject == {"inject": [], "marked": []}


def test_recent_traffic_chats_query(tmp_path, monkeypatch):
    """真库口径：窗口内按最后活跃倒序、封顶生效、空 chat_id 排除。"""
    import domain.messages as M

    db = tmp_path / "state.db"
    monkeypatch.setattr(M, "messages_db_path", lambda iid=None: db)
    M._ensure_schema()
    conn = sqlite3.connect(str(db))
    rows = [
        (_iso(1), "in", "oc_new", "对方", "新"),       # 1 小时前
        (_iso(2), "out", "oc_older", "我", "旧"),      # 2 小时前
        (_iso(48), "in", "oc_stale", "对方", "过窗"),  # 48 小时前
        (_iso(1), "in", "", "对方", "无通道"),
    ]
    for i, (ts, direction, chat_id, sender, text) in enumerate(rows):
        conn.execute(
            "INSERT INTO messages (ts, direction, source, chat_id, "
            "sender_name, text, msg_ref) VALUES (?,?,?,?,?,?,?)",
            (ts, direction, "test", chat_id, sender, text, f"r{i}"))
    conn.commit()
    conn.close()
    assert scheduler._recent_traffic_chats(hours=24.0, cap=5) \
        == ["oc_new", "oc_older"]          # 倒序；48h 前出窗；空通道排除
    assert scheduler._recent_traffic_chats(hours=24.0, cap=1) == ["oc_new"]
