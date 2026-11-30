"""全实例 dump 清扫守护契约测试（2026-11-17 zhp 拍板）。

懒治理盲区：停止活动的实例永不触发写入时清理——实案 7.3GB
sessions_dumps 躺尸到磁盘满。守护=「一天一清」全仓库扫，
时间+体量双维度与懒治理共用 agent.prune_dump_dir。
"""

from __future__ import annotations

import os
import time


def _mk(p, *, age_s: float, size_kb: int) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"x" * (size_kb * 1024))
    past = time.time() - age_s
    os.utime(p, (past, past))


def _apps_tree(tmp_path):
    """两代布局：def/services/sid/data 与顶层 id/data。"""
    apps = tmp_path / "apps"
    deep = apps / "meinian-def" / "services" / "svc-1" / "data" / "sessions_dumps"
    flat = apps / "uuid-1" / "data" / "llm_payload_dumps"
    return apps, deep, flat


def test_discover_dump_dirs_both_layouts(tmp_path):
    from infrastructure.scheduler.dump_gc import discover_dump_dirs

    apps, deep, flat = _apps_tree(tmp_path)
    _mk(deep / "a.json", age_s=100, size_kb=1)
    _mk(flat / "b.json", age_s=100, size_kb=1)
    found = {d.relative_to(apps) for d in discover_dump_dirs(apps)}
    assert deep.relative_to(apps) in found
    assert flat.relative_to(apps) in found


def test_sweep_removes_old_and_oversize(tmp_path):
    """时间维度（2 天窗口）+ 体量维度都由 sweep 生效。"""
    from infrastructure.scheduler.dump_gc import sweep_app_dumps

    apps, deep, flat = _apps_tree(tmp_path)
    _mk(deep / "old.json", age_s=3 * 86400, size_kb=1)          # 超 2 天 → 删
    _mk(deep / "fresh.json", age_s=100, size_kb=1)               # 留
    _mk(flat / "big1.json", age_s=13 * 3600, size_kb=200)        # 超 12h 窗 → 删
    _mk(flat / "big2.json", age_s=3600, size_kb=200)             # 留
    removed, freed = sweep_app_dumps(apps)
    assert removed == 2
    assert freed > 0
    assert not (deep / "old.json").exists()
    assert (deep / "fresh.json").exists()
    assert not (flat / "big1.json").exists()
    assert (flat / "big2.json").exists()


def test_sweep_empty_tree_silent(tmp_path):
    """空仓库/缺目录：零删除零异常。"""
    from infrastructure.scheduler.dump_gc import sweep_app_dumps

    removed, freed = sweep_app_dumps(tmp_path / "nope")
    assert removed == 0 and freed == 0


def test_daemon_thread_starts_and_stops():
    """daemon 启动/停机：stop_event 置位后线程退出（不真扫盘）。"""
    import threading

    from infrastructure.scheduler.dump_gc import start_dump_gc_daemon

    stop = threading.Event()
    t = start_dump_gc_daemon(stop_event=stop, interval_s=3600)
    assert t.daemon and t.is_alive()
    stop.set()
    t.join(timeout=2)
    assert not t.is_alive()
