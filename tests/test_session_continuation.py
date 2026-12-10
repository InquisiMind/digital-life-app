"""session 接续测试（2026-12-10 终态语义）。

接续资格唯一判据 = 上轮结束 <15min 时间窗。两个旧判据均已退役（zhp 拍板）：
  - 轮次长度闸（SESSION_CONTEXT_HARD_LIMIT=160 砍断）——上下文预算归压缩层
  - user_reset 翻篇终态（/new 指令整体退役，"翻篇"语义交还对话本身）

与触发唤醒的事件类型无关（语音/群/私聊/timer 都做同一判定）。
"""
from __future__ import annotations

import pytest

from domain.lifecycle import scheduler
from domain.lifecycle.scheduler import _check_continuation


@pytest.fixture(autouse=True)
def _clean():
    yield
    scheduler._last_session_end.pop("test-ent-iid", None)
    scheduler._last_session_end.pop("test-ent2-iid", None)


def _set_prev(iid, sid, reason="", minutes_ago=0.0):
    from domain.lifecycle.clock import now_dt
    from datetime import timedelta
    scheduler._last_session_end[iid] = {
        "session_id": sid,
        "at": now_dt() - timedelta(minutes=minutes_ago),
        "end_reason": reason,
    }


def test_normal_continuation_within_window():
    """completed 终态 + 窗口内 → 接续。"""
    _set_prev("test-ent-iid", "s1", "completed")
    assert _check_continuation("test-ent-iid") == "s1"


def test_user_reset_no_longer_blocks():
    """12-10 /new 退役事故锁：user_reset 终态在窗口内照常接续——end_reason
    仅存档不参与判定（/new 解析块与 close_session_user_reset 已删）。"""
    _set_prev("test-ent-iid", "s1", "user_reset")
    assert _check_continuation("test-ent-iid") == "s1", \
        "/new 已退役：user_reset 终态不得再断接续"


def test_expired_window_blocks_continuation():
    """窗口外 → 不接续（原有行为保持）。"""
    _set_prev("test-ent-iid", "s1", "completed", minutes_ago=30)
    assert _check_continuation("test-ent-iid") is None


def test_error_reason_still_continues():
    """error 终态（如 429）在窗口内仍接续。"""
    _set_prev("test-ent-iid", "s1", "error:429")
    assert _check_continuation("test-ent-iid") == "s1"


def test_long_session_still_continues(monkeypatch):
    """12-10 session 跳案事故锁：轮次长度闸退役——session 消息量再大，
    窗口内仍接续。当日实账：12 个 session 10 个超 160 闸，几乎每次对话
    突发都被砍开新 session；上下文预算归压缩层管（CMP 后判定/T-w 纪要
    单行道），接续判定只看时间窗（zhp「C 端 session 不设上限闸」）。"""
    from infrastructure.ai.session_db import SessionDB

    class _FakeDB:
        def __init__(self):
            self._conn = None

        def count_messages(self, sid):
            return 99999          # 远超任何轮次预算

    monkeypatch.setattr("infrastructure.ai.session_db.SessionDB", _FakeDB)
    _set_prev("test-ent-iid", "s1", "completed")
    assert _check_continuation("test-ent-iid") == "s1", \
        "轮次闸必须已退役：长 session 窗口内不得被砍断接续"


def test_no_prev_session_returns_none():
    scheduler._last_session_end.pop("test-ent2-iid", None)
    assert _check_continuation("test-ent2-iid-none") is None


def test_new_command_entity_op_retired():
    """/new 的实体操作已退役：close_session_user_reset 不再存在，
    handler 不再特判 /new（翻篇语义交还对话本身）。"""
    assert not hasattr(scheduler, "close_session_user_reset"), \
        "/new 实体操作必须已删除"
    from application.ingress import handler as handler_mod
    import inspect
    src = inspect.getsource(handler_mod)
    assert "close_session_user_reset" not in src, \
        "handler 不得再调用 /new 实体操作"
