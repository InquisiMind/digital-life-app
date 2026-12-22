"""会话中事件注入信号。

当 affair 为 RUNNING 状态时，cron tick 无法直接触发唤醒，
而是通过本模块将新事件注入到内存中，供正在运行的会话感知。

工作流程：
  1. cron_lifecycle._inject_events_to_running_session() → signal_new_events()
  2. sense_tools（sense_time/sense_event_queue）→ consume_signalled_events() 读取并清除
  3. communication.check_before_send() → peek_signalled_events() 只读不清除，用于发送拦截

多实例隔离：
  事件按 instance_id 分桶存储（_pending_inject: dict[str, list[dict]]），
  防止实例 A 的事件被实例 B 消费。

与 DB 事件队列的关系：
  DB 事件队列（pop_due_events）是持久化的，跨进程存活。
  内存信号事件是瞬时的，只存在于 RUNNING 会话期间。
  communication.py 的 check_before_send 合并两路来源并去重。
"""
import threading

_lock = threading.Lock()
# Keyed by instance_id to isolate event pools between instances.
_pending_inject: dict[str, list[dict]] = {}


def _resolve_instance_id(explicit: str | None) -> str:
    if explicit:
        return explicit
    try:
        from infrastructure.config import get_app_instance_id
        return get_app_instance_id()
    except Exception:
        import os as _os
        return _os.environ.get("DIGITAL_LIFE_INSTANCE_ID", "zero")


def signal_new_events(events: list[dict], *, instance_id: str | None = None) -> None:
    """批量写入新事件到内存队列，运行中会话的 sense 工具会拾取。"""
    _id = _resolve_instance_id(instance_id)
    with _lock:
        if _id not in _pending_inject:
            _pending_inject[_id] = []
        _pending_inject[_id].extend(events)


def consume_signalled_events_by_ids(event_ids: set[int], *, instance_id: str | None = None) -> list[dict]:
    """从内存队列中移除指定 event_id 的事件并返回它们。

    与 consume_signalled_events（清空全部）不同，此函数只移除指定 ID，
    其他事件保留在队列中不受影响。用于第 1 步拦截精确消费。
    """
    _id = _resolve_instance_id(instance_id)
    with _lock:
        remaining: list[dict] = []
        removed: list[dict] = []
        for ev in _pending_inject.get(_id, []):
            if ev.get("event_id") in event_ids:
                removed.append(ev)
            else:
                remaining.append(ev)
        _pending_inject[_id] = remaining
        return removed


def consume_signalled_events(*, instance_id: str | None = None) -> list[dict]:
    """读取并清空指定实例的信号事件（sense 工具调用）。"""
    _id = _resolve_instance_id(instance_id)
    with _lock:
        events = list(_pending_inject.get(_id, []))
        _pending_inject[_id] = []
        return events


def peek_signalled_events(*, instance_id: str | None = None) -> list[dict]:
    """只读信号事件（不清空），供 guard check 使用。"""
    _id = _resolve_instance_id(instance_id)
    with _lock:
        return list(_pending_inject.get(_id, []))


# ── LLM 节点抢占（响应策略：response_policy.preempt_kinds，2026-11-16） ──
# 通用响应策略（zhp 定模型）：会话循环两阶段，新事件到达按阶段施策——
#   tool 节点：拼接等待（软注入现状）；
#   LLM 节点：抛弃在飞调用、重拼事件、重新请求（业界 Realtime cancel→re-request）。
# 策略按 agent×事件类型配置（response_policy.preempt_kinds），且仅单事件链路
# 生效（多事件批量唤醒的合批/风暴延后本就是其调度语义，不抢占）。
# 注册表同 signal 池惯例：per-instance 分桶 + 锁；跨线程安全性由 Event 语义保证。

_cancel_events: dict[str, "threading.Event"] = {}
_cancel_lock = threading.Lock()


def register_cancel_event(instance_id: str, evt: "threading.Event") -> None:
    """wake 开始时注册本会话的取消事件（幂等覆盖：同实例新 wake 取代旧值）。"""
    with _cancel_lock:
        _cancel_events[instance_id or ""] = evt


def unregister_cancel_event(instance_id: str, evt: "threading.Event") -> None:
    """wake 结束时注销——只移除本人注册的那个，防止覆盖掉新 wake 的注册。"""
    with _cancel_lock:
        if _cancel_events.get(instance_id or "") is evt:
            _cancel_events.pop(instance_id or "", None)


def fire_cancel(instance_id: str | None = None) -> bool:
    """通知运行中会话：preempt_kinds 内的新事件已到达，LLM 节点应取消重拼。

    返回是否有活跃注册（无注册=该实例未启用抢占或无在飞 wake，调用方照旧走软注入）。
    通知同时打到达门铃（fire_arrival）——工具让路的等待、插队看护的合并铃
    都挂在那张表上，进程内路径同样即时醒。
    """
    _id = _resolve_instance_id(instance_id)
    with _cancel_lock:
        evt = _cancel_events.get(_id)
    if evt is None:
        return False
    evt.set()
    fire_arrival(_id)
    return True


# ── 到达门铃（2026-12-21 zhp「门铃化」：跨进程标记从 0.2s 轮询升格为即时）──
# worker 侧的等待方（工具让路的等待、LLM 插队的看护）各自登记一个 Event；
# 门铃一响（knock / 进程内 fire_cancel）广播 set。门铃只是「尽快看一眼」的
# 延迟优化：事实判定（信号池、stamp mtime、cancel_event）由等待方每拍重推，
# 丢了铃最多退回一个轮询周期，正确性不依赖门铃。

_arrival_events: dict[str, set] = {}
_arrival_lock = threading.Lock()


def register_arrival_event(instance_id: str | None, evt: "threading.Event") -> None:
    """等待方登记自己的唤醒事件（幂等：同一事件重复登记无害，set 本就幂等）。"""
    _id = _resolve_instance_id(instance_id)
    with _arrival_lock:
        _arrival_events.setdefault(_id, set()).add(evt)


def unregister_arrival_event(instance_id: str | None, evt: "threading.Event") -> None:
    """只注销本人登记的那个；桶空了顺手清掉。"""
    _id = _resolve_instance_id(instance_id)
    with _arrival_lock:
        bucket = _arrival_events.get(_id)
        if bucket is not None:
            bucket.discard(evt)
            if not bucket:
                _arrival_events.pop(_id, None)


def fire_arrival(instance_id: str | None = None) -> int:
    """广播「有新东西到了」：set 该实例登记的全部唤醒事件，返回响到的个数。"""
    _id = _resolve_instance_id(instance_id)
    with _arrival_lock:
        targets = list(_arrival_events.get(_id, ()))
    for evt in targets:
        try:
            evt.set()
        except Exception:
            pass
    return len(targets)


# ── 跨进程抢占标记（23:00 实案：注册表在实例执行进程，事件武装在 master——
# master 查自家空注册表永远 False，PREEMPT_FIRED 全历史 0 次的断点）────────

def fire_cancel_cross_process(instance_id: str | None = None) -> bool:
    """本进程无注册者时落每实例标记文件；执行进程由门铃（knock → fire_arrival）
    即时唤醒去 stat 拾取，门铃发不通时退回 0.2s 轮询兜底。"""
    try:
        import time as _time

        from infrastructure.config import get_runtime_home

        d = get_runtime_home() / "preempt"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{_resolve_instance_id(instance_id)}.stamp").write_text(
            str(_time.time()), encoding="utf-8"
        )
        return True
    except Exception:
        return False


def peek_preempt_mark(instance_id: str | None, since_ts: float) -> float:
    """返回本实例抢占标记的 mtime；无标记或早于 since_ts 视为旧账返回 0.0。

    2026-12-21 起抢占判定不再读标记（改查事件队列「未消费、从未展示」，
    见 agent._oldest_unseen_preempt_event——拼上下文的零点几秒缝会把事件
    夹漏，mtime 对起点的猜测两头不认）。标记保留为跨进程按铃的落点与
    现场取证（PREEMPT_MARKED 日志的物证），本函数仅供诊断。"""
    import os as _os

    try:
        from infrastructure.config import get_runtime_home

        p = get_runtime_home() / "preempt" / f"{_resolve_instance_id(instance_id)}.stamp"
        m = _os.stat(p).st_mtime
        return m if m > since_ts else 0.0
    except OSError:
        return 0.0
    except Exception:
        return 0.0
