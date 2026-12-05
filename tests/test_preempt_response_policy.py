"""抢占式响应策略（response_policy.preempt_kinds）单测。

zhp 定模型（2026-11-16）：会话循环两阶段按新事件到达施策——tool 节点=拼接
等待（软注入现状）；LLM 节点=取消在飞调用、重拼事件、重新请求。策略按
agent×事件类型配置、仅单事件链路（scheduler 控制态传入非空清单），缺省空 =
纯软注入，行为与旧版等价。

本文件锁定：取消事件注册表语义（fire/unregister/缺省不注册）与 agent 配置
通路。LLM 节点的真实取消链路（在飞 future 被抛弃）由本地真机实测覆盖
（tests 外：meinian 会话连发消息看 CHAT_PREEMPTED 时间线）。
"""
import threading

from domain.lifecycle import session_events


def setup_function(_):
    # 注册表是模块级 dict——清掉跨用例残留
    with session_events._cancel_lock:
        session_events._cancel_events.clear()


def test_fire_without_registration_returns_false():
    assert session_events.fire_cancel("no-such-instance") is False


def test_register_fire_unregister_roundtrip():
    evt = threading.Event()
    session_events.register_cancel_event("iid-a", evt)
    assert session_events.fire_cancel("iid-a") is True
    assert evt.is_set()
    evt.clear()
    session_events.unregister_cancel_event("iid-a", evt)
    assert session_events.fire_cancel("iid-a") is False


def test_unregister_rejects_stale_handle():
    """新 wake 注册覆盖后，旧 agent 的 finalize 注销不得误删新注册。"""
    old, new = threading.Event(), threading.Event()
    session_events.register_cancel_event("iid-b", old)
    session_events.register_cancel_event("iid-b", new)  # 新 wake 覆盖
    session_events.unregister_cancel_event("iid-b", old)  # 旧句柄注销
    assert session_events.fire_cancel("iid-b") is True
    assert new.is_set()
    session_events.unregister_cancel_event("iid-b", new)


def test_agent_registers_only_when_configured(tmp_path):
    """配置了 preempt_kinds 的 agent 注册取消事件；缺省空不注册（缺省等价主闸）。"""
    import os

    os.environ["DIGITAL_LIFE_INSTANCE_ID"] = ""
    from infrastructure.ai.agent import AIAgent
    from infrastructure.config import (
        reset_current_instance_id,
        set_current_instance_id,
    )
    from domain.lifecycle.session_events import fire_cancel

    tok = set_current_instance_id("t-preempt")
    try:
        ag = AIAgent(
            model="x", base_url="http://x", session_id="s1",
            instance_id="t-preempt", preempt_kinds=["message"],
        )
        assert ag._cancel_event is not None
        assert fire_cancel("t-preempt") is True
        assert ag._cancel_event.is_set()

        # 缺省空清单：不注册 → fire 无效果（旧版行为等价）
        ag2 = AIAgent(
            model="x", base_url="http://x", session_id="s2", instance_id="t-preempt",
        )
        assert ag2._cancel_event is None
    finally:
        reset_current_instance_id(tok)
        with session_events._cancel_lock:
            session_events._cancel_events.pop("t-preempt", None)


def test_preempt_cross_process_mark_and_peek(tmp_path, monkeypatch):
    """跨进程抢占桥（23:00 断链实修）：事件层在非执行进程 fire 永远 False →
    落标记文件；执行进程 _preempt_watch 侧 peek 拾取。旧标记不误切新调用。"""
    import time

    monkeypatch.setattr(
        "infrastructure.config.get_runtime_home", lambda: tmp_path
    )
    from domain.lifecycle.session_events import (
        fire_cancel,
        fire_cancel_cross_process,
        peek_preempt_mark,
    )

    iid = "iid-mark-test"
    # 无注册者：本地 fire False（master 视角），跨进程标记落成功
    assert fire_cancel(iid) is False
    assert fire_cancel_cross_process(iid) is True
    mtime = peek_preempt_mark(iid, since_ts=0.0)
    assert mtime > 0
    # 新调用（since=现在）：晚于调用起点的标记命中
    assert peek_preempt_mark(iid, since_ts=time.time() - 60) == mtime
    # 旧账不误切：调用晚于标记落盘 → 返回 0
    assert peek_preempt_mark(iid, since_ts=time.time() + 5) == 0.0
    # 无标记实例：0
    assert peek_preempt_mark("iid-none", since_ts=0.0) == 0.0
