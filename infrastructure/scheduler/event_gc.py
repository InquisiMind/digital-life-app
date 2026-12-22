"""全实例历史事件每日清扫守护（2026-12-05 zhp「清理历史事件」拍板固化）。

events 表=运行时事件账（唤醒/语音/例程/回调），消费完即成历史；长期不清
累积数千行（小满 4246 条/11-04 起 30 天实测）。保留策略：
  - 已消费且早于保留窗（缺省 7 天，env EVENT_RETENTION_DAYS）→ 删
  - 未消费的永不删（那是还没人接的工作，删了=丢活）

节奏与 dump_gc 同族（daemon 线程，6h 一扫，首扫延迟 10 分钟避开启动
高峰）；异常逐实例吞掉（清扫是维护任务，不干扰主流程）。
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
from datetime import timedelta
from pathlib import Path

logger = logging.getLogger("scheduler.event_gc")

_DEFAULT_INTERVAL_S = 6 * 3600   # 与 dump_gc 同节奏（宁密勿疏）


def _retention_days() -> int:
    try:
        return max(1, int(os.getenv("EVENT_RETENTION_DAYS", "7")))
    except (TypeError, ValueError):
        return 7


def discover_state_dbs(apps_root: Path) -> list[Path]:
    """两代布局下所有实例 state.db。

    apps/<def>/services/<sid>/data 与 apps/<id>/data 都可能持有；
    直接按文件名 glob，不猜层级（与 dump_gc.discover_dump_dirs 同构）。
    """
    dbs: list[Path] = []
    dbs.extend(apps_root.glob("*/data/state.db"))
    dbs.extend(apps_root.glob("*/services/*/data/state.db"))
    return sorted(set(dbs))


def sweep_instance_events(db_path: Path, retention_days: int) -> int:
    """单实例清一轮：删已消费且早于保留窗的事件，返回删除行数。"""
    if not db_path.exists():
        return 0
    from domain.lifecycle.clock import now_dt

    cutoff = (now_dt() - timedelta(days=retention_days)).isoformat(timespec="seconds")
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    try:
        # 没有 events 表的库（只存会话/消息的布局）直接跳过——否则每轮各抛一张
        # "no such table" 堆栈进主日志，是纯噪音
        has_events = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'events'"
        ).fetchone()
        if not has_events:
            return 0
        cur = conn.execute(
            "DELETE FROM events "
            "WHERE consumed_at IS NOT NULL AND consumed_at < ?",
            (cutoff,),
        )
        removed = cur.rowcount or 0
        conn.commit()
    finally:
        conn.close()
    return removed


def sweep_app_events(apps_root: Path) -> tuple[int, int]:
    """全仓库扫一轮，返回 (清理实例数, 删除事件行数)。异常逐实例吞掉。"""
    instances, removed = 0, 0
    for db in discover_state_dbs(apps_root):
        try:
            n = sweep_instance_events(db, _retention_days())
        except Exception:
            logger.warning("event sweep failed db=%s", db, exc_info=True)
            continue
        if n:
            instances += 1
            removed += n
            logger.info("event sweep: db=%s removed=%d retention=%dd",
                        db, n, _retention_days())
    if removed:
        logger.info("event sweep total: instances=%d removed=%d", instances, removed)
    return instances, removed


def start_event_gc_daemon(
    stop_event: threading.Event | None = None,
    interval_s: int = _DEFAULT_INTERVAL_S,
) -> threading.Thread:
    """启动历史事件清扫 daemon（daemon 线程，随主进程退出）。"""

    def _loop() -> None:
        ev = stop_event or threading.Event()
        if ev.wait(timeout=600):
            return
        while True:
            try:
                from infrastructure.config import get_project_root

                sweep_app_events(Path(get_project_root()) / "apps")
            except Exception:
                logger.warning("event sweep failed", exc_info=True)
            if ev.wait(timeout=interval_s):
                return

    t = threading.Thread(target=_loop, name="event-gc", daemon=True)
    t.start()
    return t
