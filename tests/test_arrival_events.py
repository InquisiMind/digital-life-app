"""到达门铃（2026-12-21 zhp「门铃化」）：跨进程标记从 0.2s 轮询升格为即时。

钉住的事：
- 注册/广播/注销的语义：同实例的等待方一起响、跨实例互不串；
- 门铃只是延迟优化——等待方丢铃后靠自己的轮询兜底，这里只保证「响到了就 set」；
- fire_cancel（进程内抢占 fire）同时响铃：让路等待、插队看护挂同一张表。
"""
import threading

import pytest

from domain.lifecycle import session_events as se


def test_fire_rings_only_that_instances_listeners():
    a1, a2, b1 = threading.Event(), threading.Event(), threading.Event()
    se.register_arrival_event("iid-a", a1)
    se.register_arrival_event("iid-a", a2)
    se.register_arrival_event("iid-b", b1)
    try:
        assert se.fire_arrival("iid-a") == 2
        assert a1.is_set() and a2.is_set() and not b1.is_set()
        assert se.fire_arrival("iid-b") == 1
        assert b1.is_set()
    finally:
        for iid, evt in (("iid-a", a1), ("iid-a", a2), ("iid-b", b1)):
            se.unregister_arrival_event(iid, evt)


def test_unregister_removes_only_the_owner_and_cleans_the_bucket():
    e1, e2 = threading.Event(), threading.Event()
    se.register_arrival_event("iid-u", e1)
    se.register_arrival_event("iid-u", e2)
    se.unregister_arrival_event("iid-u", e1)
    try:
        assert se.fire_arrival("iid-u") == 1          # 只注销了本人那个
        assert not e1.is_set() and e2.is_set()
    finally:
        se.unregister_arrival_event("iid-u", e2)
    assert se.fire_arrival("iid-u") == 0              # 桶空了：没人可响，也不报错
    se.unregister_arrival_event("iid-u", e1)          # 再注销（已不在表里）：无害


def test_fire_cancel_also_rings_the_arrival_bell():
    """进程内抢占 fire = 取消事件 + 门铃双响：插队看护等取消事件，让路等待等门铃。"""
    cancel, bell = threading.Event(), threading.Event()
    se.register_cancel_event("iid-fc", cancel)
    se.register_arrival_event("iid-fc", bell)
    try:
        assert se.fire_cancel("iid-fc") is True
        assert cancel.is_set() and bell.is_set()
    finally:
        se.unregister_cancel_event("iid-fc", cancel)
        se.unregister_arrival_event("iid-fc", bell)


def test_fire_cancel_without_registry_rings_nothing():
    """无注册者 → False，且门铃也不响（进程内等待方的响铃归调用方管）。"""
    bell = threading.Event()
    se.register_arrival_event("iid-none", bell)
    try:
        assert se.fire_cancel("iid-none") is False
        assert not bell.is_set()
    finally:
        se.unregister_arrival_event("iid-none", bell)


@pytest.mark.parametrize("bad", [None, ""])
def test_fire_arrival_without_instance_id_is_safe(bad):
    """不传/空实例号：按本进程实例身份解析，不抛（worker 单实例进程的用法）。"""
    e = threading.Event()
    try:
        se.register_arrival_event(bad, e)
        se.fire_arrival(bad)
        assert isinstance(se.fire_arrival(bad), int)
    finally:
        se.unregister_arrival_event(bad, e)
