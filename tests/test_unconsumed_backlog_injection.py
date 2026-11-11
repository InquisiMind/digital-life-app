"""未消费事件注入改制（2026-11-06 zhp）契约单测。

改制语义：
  1. pop_due_events(fresh_only=True) 只取从未被 wake 展示过的事件（resurrect_count=0）
  2. mark_events_woken：展示即触发——渲染进 wake prompt 的事件 resurrect_count+1，
     之后不再驱动唤醒（库存化）
  3. list_unconsumed_backlog：库存清单（wake 过仍未消费），注入块数据源
  4. 库存块渲染：kind 中文标签 + 时间 + 提示文案

根治：消费失败的事件每 60s cron tick 重复驱动唤醒、脏化历史。
"""

from __future__ import annotations

import pytest


@pytest.fixture
def test_instance():
    """文件级隔离（tmp RUNTIME_HOME 重定向 DB）+ 实例 channel 上下文。

    只设 ContextVar 不够——共享 DB 里其它测试残留事件会污染 fresh/backlog
    断言（test-isolation-debt 同款欠账）。照 test_alarm_event_system 模式。
    """
    import os
    import shutil
    import tempfile
    from pathlib import Path

    iid = "test-unconsumed-backlog"
    tmp = tempfile.mkdtemp()
    os.environ["DIGITAL_LIFE_INSTANCE_ID"] = iid
    os.environ["DIGITAL_LIFE_RUNTIME_HOME"] = tmp

    from domain.lifecycle.affairs.runtime import configure_runtime_hooks, init_db
    configure_runtime_hooks(db_path=Path(tmp) / "state.db")
    init_db()

    from domain.lifecycle.events import set_instance_context, reset_instance_context
    token = set_instance_context(iid)
    yield iid
    reset_instance_context(token)
    del os.environ["DIGITAL_LIFE_INSTANCE_ID"]
    os.environ.pop("DIGITAL_LIFE_RUNTIME_HOME", None)
    shutil.rmtree(tmp, ignore_errors=True)


class TestFreshOnlyPop:
    """pop fresh_only：展示过的事件退出触发队列。"""

    def test_marked_event_exits_fresh_queue(self, test_instance):
        from domain.lifecycle.events import (
            emit_event, pop_due_events, mark_events_woken,
        )
        eid = emit_event("timer", {"text": "重复触发根治", "title": "t"})
        fresh = pop_due_events(limit=50, fresh_only=True)
        assert any(e["event_id"] == eid for e in fresh), "新事件应在 fresh 队列"

        mark_events_woken([{"event_id": eid}])
        fresh2 = pop_due_events(limit=50, fresh_only=True)
        assert not any(e["event_id"] == eid for e in fresh2), "wake 过的不得再驱动唤醒"

    def test_full_pop_still_sees_backlog(self, test_instance):
        """展示/聚合类调用方（默认 fresh_only=False）仍看得到库存事件。"""
        from domain.lifecycle.events import (
            emit_event, pop_due_events, mark_events_woken,
        )
        eid = emit_event("timer", {"text": "全量可见", "title": "t"})
        mark_events_woken([{"event_id": eid}])
        full = pop_due_events(limit=50)
        assert any(e["event_id"] == eid for e in full), "展示语义须看全量"


class TestBacklogListAndBlock:
    """库存清单与注入块。"""

    def test_backlog_lists_woken_unconsumed(self, test_instance):
        from domain.lifecycle.events import (
            emit_event, mark_events_woken, list_unconsumed_backlog, consume_event,
        )
        e1 = emit_event("timer", {"text": "库存A", "title": "a"})
        e2 = emit_event("timer", {"text": "已消费", "title": "b"})
        mark_events_woken([{"event_id": e1}, {"event_id": e2}])
        consume_event(e2)
        backlog = list_unconsumed_backlog(limit=20)
        ids = [r["event_id"] for r in backlog]
        assert e1 in ids and e2 not in ids

    def test_block_renders_hint_and_label(self, test_instance):
        from domain.lifecycle.events import (
            emit_event, mark_events_woken, list_unconsumed_backlog,
        )
        from domain.lifecycle.heartbeat import _render_backlog_block
        eid = emit_event("timer", {"text": "渲染我", "title": "r"})
        mark_events_woken([{"event_id": eid}])
        rows = list_unconsumed_backlog(limit=20)
        block = _render_backlog_block(exclude_ids=set())
        assert block, "有库存必须渲染块"
        assert f"#{eid}" in block
        assert "sense_event_detail" in block, "必须提示消费方式"
        assert "不会再次唤醒" in block

    def test_block_excludes_current_pending(self, test_instance):
        """本轮已展示的事件不得出现在库存块（排除集生效）。"""
        from domain.lifecycle.events import emit_event, mark_events_woken
        from domain.lifecycle.heartbeat import _render_backlog_block
        eid = emit_event("timer", {"text": "本轮的", "title": "c"})
        mark_events_woken([{"event_id": eid}])
        block = _render_backlog_block(exclude_ids={eid})
        assert f"#{eid}" not in block
