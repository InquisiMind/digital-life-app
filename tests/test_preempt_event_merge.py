"""抢占取消点同类事件合并（2026-12-02 zhp 定案）单测。

定案语义：LLM 思考阶段被抢占 = 取消在飞调用重拼；此时被取消 wake 的源事件
尚未回答，若信号池里已有同类同窗（kind + chat_id 相同）的新事件，则「旧事件
+ 新事件」合并为一条重新投递——复用防抖合批的 accumulate 形态
（_merged_texts，渲染侧 wake_prompt 的 _merged_texts_block 天然支持），主字段
取最新一条，合并件替换池中散件。零延迟（合并在取消点发生，不引入窗口等待；
2026-11-16 退役的 8s 合批窗按时间等的老问题不复辟）。非同类/不同窗/缺源事件
一律不合并（照旧软注入）。

scheduler 侧只做一件事：单事件抢占链路把本 wake 源事件挂到
agent._wake_source_event（多事件合批链路不挂，本就不抢占）。
"""
import pytest

from domain.lifecycle import session_events


def _clear_pool():
    with session_events._lock:
        session_events._pending_inject.clear()


def setup_function(_):
    _clear_pool()


def teardown_function(_):
    _clear_pool()


def _ev(event_id, kind="message", chat="chat-1", text="", sender="老张"):
    return {
        "event_id": event_id,
        "kind": kind,
        "payload": {
            "chat_id": chat,
            "transcript": text,
            "sender_name": sender,
            "at": "2026-12-02 16:30:00",
        },
    }


@pytest.fixture
def agent():
    import os

    os.environ["DIGITAL_LIFE_INSTANCE_ID"] = ""
    from infrastructure.config import reset_current_instance_id, set_current_instance_id

    tok = set_current_instance_id("t-preempt-merge")
    from infrastructure.ai.agent import AIAgent

    ag = AIAgent(
        model="x", base_url="http://x", session_id="s-merge",
        instance_id="t-preempt-merge",
    )
    yield ag
    reset_current_instance_id(tok)
    with session_events._cancel_lock:
        session_events._cancel_events.pop("t-preempt-merge", None)


def test_merge_folds_same_kind_same_chat(agent):
    """同类同窗：旧主行 + 两条新主行并入 _merged_texts，池中散件收敛为一条。"""
    agent._wake_source_event = _ev(101, text="下午三点开会吗")
    session_events.signal_new_events([
        _ev(102, text="三点会议室见"),
        _ev(103, text="带上上周的纪要"),
    ], instance_id="t-preempt-merge")

    assert agent._merge_preempt_events() is True

    pool = session_events.peek_signalled_events(instance_id="t-preempt-merge")
    assert len(pool) == 1
    merged = pool[0]
    # 合并件沿用最新事件身份（DB 未消费校验、去重账本继续成立）
    assert merged["event_id"] == 103
    texts = merged["payload"]["_merged_texts"]
    assert [t["text"] for t in texts] == ["下午三点开会吗", "三点会议室见", "带上上周的纪要"]
    assert merged["payload"]["transcript"] == "带上上周的纪要"
    assert merged["payload"]["_merged_count"] == 3


def test_merge_carries_existing_accumulate_history(agent):
    """旧事件本身已带 _merged_texts（多级合并）：历史不丢，继续向后追加。"""
    old = _ev(201, text="第三句")
    old["payload"]["_merged_texts"] = [
        {"sender": "老张", "text": "第一句", "at": "…"},
        {"sender": "老张", "text": "第二句", "at": "…"},
    ]
    agent._wake_source_event = old
    session_events.signal_new_events([_ev(202, text="第四句")],
                                     instance_id="t-preempt-merge")

    assert agent._merge_preempt_events() is True
    merged = session_events.peek_signalled_events(instance_id="t-preempt-merge")[0]
    assert [t["text"] for t in merged["payload"]["_merged_texts"]] == [
        "第一句", "第二句", "第三句", "第四句",
    ]


def test_no_merge_when_kind_or_chat_differs(agent):
    """不同类/不同窗不合并——池保持原样（照旧软注入逐条进）。"""
    agent._wake_source_event = _ev(301, kind="message", chat="chat-1", text="甲窗")
    session_events.signal_new_events([
        _ev(302, kind="todo_reminder", chat="chat-1", text="待办"),
        _ev(303, kind="message", chat="chat-2", text="乙窗"),
    ], instance_id="t-preempt-merge")

    assert agent._merge_preempt_events() is False
    pool = session_events.peek_signalled_events(instance_id="t-preempt-merge")
    assert [e["event_id"] for e in pool] == [302, 303]


def test_no_merge_without_source_or_pool(agent):
    """缺源事件（多事件合批链路/软注入路径）或池空：不合并。"""
    agent._wake_source_event = None
    assert agent._merge_preempt_events() is False

    agent._wake_source_event = _ev(401, text="旧话")
    assert agent._merge_preempt_events() is False
