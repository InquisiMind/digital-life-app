"""目录簿驱动的服务调度测试（2026-12-22 zhp「休眠零消耗」语义锁定）。

语义：轮询只属于启用了闹钟/有到期登记的服务——簿里没有的服务不被打开。
tick 的扫描成本从 O(服务数) 降到 O(到期登记数)。
"""

from __future__ import annotations

import sqlite3
import types

import pytest

from infrastructure.persistence import services_registry
from infrastructure.scheduler import due_index
from infrastructure.scheduler.service_runner import ServiceWorkerLoop


@pytest.fixture()
def isolated_env(tmp_path, monkeypatch):
    monkeypatch.setenv("DIGITAL_LIFE_SERVICES_DB", str(tmp_path / "services.db"))
    monkeypatch.setattr(
        "infrastructure.config.get_project_root", lambda: tmp_path
    )
    services_registry.reset_for_test()
    due_index.reset_for_test()
    yield tmp_path
    due_index.reset_for_test()
    services_registry.reset_for_test()


def _write_pending_event(root, sid: str, *, fire_at=None) -> None:
    """往服务私有 state.db 落一条未消费事件（不经 emit，测试直写）。"""
    from infrastructure.persistence.services_registry import resolve_service_def

    def_id = resolve_service_def(sid) or sid
    db_dir = root / "apps" / def_id / "services" / sid / "data"
    db_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_dir / "state.db"))
    conn.execute(
        "CREATE TABLE IF NOT EXISTS events ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, channel TEXT, payload TEXT,"
        "created_at TEXT, fire_at TEXT, kind TEXT, consumed_at TEXT)"
    )
    conn.execute(
        "INSERT INTO events (channel, payload, created_at, fire_at, kind, consumed_at)"
        " VALUES (?, '{}', '2026-01-01T00:00:00+00:00', ?, 'timer', NULL)",
        (f"instance:{sid}", fire_at),
    )
    conn.commit()
    conn.close()


def _fake_proc() -> types.SimpleNamespace:
    return types.SimpleNamespace(poll=lambda: 0, pid=4242)


def test_tick_only_probes_registered(isolated_env):
    """核心语义：A/B 都有到期事件，但只有登记进簿的 A 被敲——B 不被扫。"""
    sid_a = services_registry.create_service("echo-def", display_name="A")["service_id"]
    sid_b = services_registry.create_service("echo-def", display_name="B")["service_id"]
    _write_pending_event(isolated_env, sid_a)
    _write_pending_event(isolated_env, sid_b)
    due_index.register(sid_a, "2026-01-01T00:00:00+00:00")   # 已到期 → 进候选

    spawned: list[str] = []
    loop = ServiceWorkerLoop(spawn=lambda sid: (spawned.append(sid), _fake_proc())[1])
    loop.tick()
    assert spawned == [sid_a], "未登记的 B 有事件也不被扫描"

    # A 处理完后簿行被刷新/除名（事件已消费语义由 probe 读库判断——这里
    # 事件仍在库里，peek 应给出 now 级候选；核心断言是 B 永远不出现）
    loop.tick()
    assert sid_b not in spawned


def test_due_index_register_and_settle(isolated_env):
    """登记簿单元行为：register → 到期候选 → settle 除名。"""
    due_index.register("svc-x", "2030-01-01T00:00:00+00:00")   # 未来
    assert due_index.due_owners("2026-01-01T00:00:00+00:00") == []
    assert due_index.due_owners("2031-01-01T00:00:00+00:00") == [("svc-x", "2030-01-01T00:00:00+00:00")]
    due_index.unregister("svc-x")   # 除名（幂等）
    assert due_index.registered_owners() == []
    due_index.unregister("svc-x")


def test_refresh_after_probe_rewrites(isolated_env):
    """probe 后刷新：有下一响覆盖时间，无下一响除名。"""
    due_index.register("svc-y", "2026-01-01T00:00:00+00:00")
    due_index.refresh_after_probe("svc-y", "2027-06-01T00:00:00+00:00")
    assert due_index.due_owners("2026-06-01T00:00:00+00:00") == []
    assert due_index.next_due() == "2027-06-01T00:00:00+00:00"
    due_index.refresh_after_probe("svc-y", None)
    assert due_index.registered_owners() == []


def test_orphan_sweep_semantics(isolated_env):
    """孤儿自动归档：无项目+无簿登记+2 天无活动 → archived；订闹钟的不动。"""
    from business.consulting.governance import sweep_orphan_services

    sid_old = services_registry.create_service("echo-def", display_name="老孤儿")["service_id"]
    _write_pending_event(isolated_env, sid_old, fire_at=None)  # created_at 写死 2026-01-01 = 久无活动
    sid_booked = services_registry.create_service("echo-def", display_name="订闹钟")["service_id"]
    _write_pending_event(isolated_env, sid_booked, fire_at=None)
    due_index.register(sid_booked, "2030-01-01T00:00:00+00:00")

    r = sweep_orphan_services()
    assert sid_old in r["archived"], "久无活动且无挂靠的孤儿应归档"
    assert sid_booked not in r["archived"], "订了闹钟的不动"
    assert services_registry.lookup_service(sid_old)["status"] == "archived"
    assert services_registry.lookup_service(sid_booked)["status"] == "active"
    due_index.unregister(sid_booked)


def test_emit_event_fire_at_registers(isolated_env, monkeypatch, tmp_path):
    """第三写口：服务型运行体直调 emit_event 带 fire_at → 目录簿登记。

    实例事件（resolve_service_def 不认）不进簿——簿只属于服务。
    """
    import os
    import tempfile
    from pathlib import Path

    sid = services_registry.create_service("echo-def", display_name="直调")["service_id"]

    tmp = tempfile.mkdtemp(dir=tmp_path)
    os.environ["DIGITAL_LIFE_INSTANCE_ID"] = sid
    os.environ["DIGITAL_LIFE_RUNTIME_HOME"] = tmp
    from domain.lifecycle.affairs.runtime import configure_runtime_hooks, init_db
    configure_runtime_hooks(db_path=Path(tmp) / "state.db")
    init_db()

    # 服务型上下文：emit_event 的簿登记判据 get_app_instance_id + resolve_service_def
    monkeypatch.setattr("infrastructure.config.get_app_instance_id", lambda: sid)
    monkeypatch.setattr(
        "infrastructure.persistence.services_registry.resolve_service_def",
        lambda _sid: "echo-def",
    )

    from domain.lifecycle.events import emit_event
    emit_event(kind="timer", payload={"reason": "third-write"}, fire_at="2031-03-01T00:00:00+00:00")
    assert ("svc??" if False else sid) in due_index.registered_owners(), "服务型 fire_at 应进簿"

    # 非服务上下文：不登记
    due_index.unregister(sid)
    monkeypatch.setattr(
        "infrastructure.persistence.services_registry.resolve_service_def",
        lambda _sid: None,
    )
    emit_event(kind="timer", payload={"reason": "instance"}, fire_at="2031-04-01T00:00:00+00:00")
    assert sid not in due_index.registered_owners(), "实例事件不进簿"


def test_state_db_cache_respects_contextvar(monkeypatch, tmp_path):
    """回归（12-22 成员执行明细事故）：master 进程内 set_current_instance_id
    换实例后，_resolve_default_state_db 必须给出新实例的库——env 签名缓存
    不得吞掉 contextvar 变化。"""
    import os
    import domain.lifecycle.affairs.runtime as rt

    root = tmp_path
    monkeypatch.setenv("DIGITAL_LIFE_ROOT", str(root))
    monkeypatch.delenv("DIGITAL_LIFE_INSTANCE_ID", raising=False)
    monkeypatch.delenv("DIGITAL_LIFE_RUNTIME_HOME", raising=False)

    import infrastructure.config as cfg
    # 桩在 resolve_runtime_dir（真按实例 id 解析的那层）；resolve_instance_id
    # 测试 id 不进注册表，归一化桩成恒等
    monkeypatch.setattr(cfg, "resolve_runtime_dir",
                        lambda inst: root / "apps" / (inst or "none"))   # 运行体目录
    monkeypatch.setattr(cfg, "resolve_instance_id", lambda x: x)

    tok = cfg.set_current_instance_id("svc-aaa")
    rt._state_db_resolved = None
    pa = str(rt._resolve_default_state_db())
    cfg.reset_current_instance_id(tok)

    tok = cfg.set_current_instance_id("svc-bbb")
    pb = str(rt._resolve_default_state_db())
    cfg.reset_current_instance_id(tok)

    assert pa != pb, "换实例必须换路径——env 缓存不得跨 contextvar"
    assert pa.endswith("svc-aaa/data/state.db") and pb.endswith("svc-bbb/data/state.db")
