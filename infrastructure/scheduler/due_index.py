"""到期登记簿——「谁订了闹钟、下一次何时响」的电话簿（2026-12-22 zhp 定稿）。

语义（zhp 12-22 原话裁决）：轮询只属于启用了闹钟的服务；没启用闹钟的服务
连被扫的资格都没有（休眠零消耗）。调度器不再按固定间隔全量翻箱，而是：

  - 写侧（set_alarm）登记进簿；
  - 调度线程睡到簿内最近到期点（或被敲门信号打断），只敲登记过的门；
  - 敲门 probe 后顺带刷新簿行（还有下一响就更新时间，没有就除名）；
  - master 重启时读簿恢复（加载目录 ≠ 轮询）。

簿里只有 (owner, next_due) 两个数字——各势力的私有库/事件内容不动，
势力隔离不破坏。落盘小库（data/due_index.db, WAL）保证跨执行上下文
（闹钟有 4 个写入口）与 master 重启后的目录一致性。
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Generator, Optional

logger = logging.getLogger(__name__)

_LOCK = threading.Lock()
_CONN: Optional[sqlite3.Connection] = None

_SCHEMA = """
CREATE TABLE IF NOT EXISTS due_index (
  owner    TEXT PRIMARY KEY,
  next_due TEXT NOT NULL
);
"""


def _db_path() -> Path:
    from infrastructure.config import get_project_root

    return get_project_root() / "data" / "due_index.db"


def _conn() -> sqlite3.Connection:
    """单连接复用（目录簿写入频率=闹钟创建频率，极低；WAL 容忍多上下文写）。"""
    global _CONN
    if _CONN is None:
        p = _db_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        _CONN = sqlite3.connect(str(p), timeout=5, check_same_thread=False)
        _CONN.execute("PRAGMA journal_mode=WAL;")
        _CONN.execute("PRAGMA busy_timeout = 5000;")
        _CONN.execute(_SCHEMA)
        _CONN.commit()
    return _CONN


@contextmanager
def _tx() -> Generator[sqlite3.Connection, None, None]:
    with _LOCK:
        c = _conn()
        try:
            yield c
            c.commit()
        except Exception:
            c.rollback()
            raise


def register(owner: str, next_due: str) -> None:
    """登记/刷新：owner 的下一次到期时间（ISO，与 timers.fire_at 同源格式）。

    幂等 upsert；写失败仅告警不抛——目录簿是加速器不是事实源，漏一行由
    probe 刷新自愈（见 refresh_after_probe）。
    """
    if not owner or not next_due:
        return
    try:
        with _tx() as c:
            c.execute(
                "INSERT INTO due_index (owner, next_due) VALUES (?, ?) "
                "ON CONFLICT(owner) DO UPDATE SET next_due = excluded.next_due "
                "WHERE excluded.next_due < due_index.next_due",
                (owner, next_due),
            )
    except sqlite3.Error:
        logger.warning("due_index register failed owner=%s", owner, exc_info=True)


def unregister(owner: str) -> None:
    """除名：owner 已无任何未触发闹钟。"""
    try:
        with _tx() as c:
            c.execute("DELETE FROM due_index WHERE owner = ?", (owner,))
    except sqlite3.Error:
        logger.warning("due_index unregister failed owner=%s", owner, exc_info=True)


def refresh_after_probe(owner: str, next_due: Optional[str]) -> None:
    """敲门 probe 后刷新簿行：还有下一响更新时间，没有就除名。

    这是目录簿的自愈通道——probe 读的是服务私有库（事实源），簿只是加速器。
    next_due=None 表示 probe 发现该 owner 已无任何未触发闹钟。
    """
    if next_due:
        # 覆盖式刷新（不取 min）：probe 的读数就是当前事实
        try:
            with _tx() as c:
                c.execute(
                    "INSERT INTO due_index (owner, next_due) VALUES (?, ?) "
                    "ON CONFLICT(owner) DO UPDATE SET next_due = excluded.next_due",
                    (owner, next_due),
                )
        except sqlite3.Error:
            logger.warning("due_index refresh failed owner=%s", owner, exc_info=True)
    else:
        unregister(owner)


def due_owners(now_iso: str) -> list[tuple[str, str]]:
    """已到期的登记项 [(owner, next_due)]（按时间升序）——调度器每轮只看这些。"""
    try:
        with _LOCK:
            rows = _conn().execute(
                "SELECT owner, next_due FROM due_index WHERE next_due <= ? "
                "ORDER BY next_due ASC",
                (now_iso,),
            ).fetchall()
        return [(r[0], r[1]) for r in rows]
    except sqlite3.Error:
        logger.warning("due_index due_owners failed", exc_info=True)
        return []


def next_due() -> Optional[str]:
    """簿内最近的到期时间（None=簿空）——调度线程睡到这个点。"""
    try:
        with _LOCK:
            row = _conn().execute(
                "SELECT MIN(next_due) FROM due_index"
            ).fetchone()
        return row[0] if row and row[0] else None
    except sqlite3.Error:
        logger.warning("due_index next_due failed", exc_info=True)
        return None


def registered_owners() -> list[str]:
    """簿内全部 owner（启动恢复/诊断用；通常 0~几行）。"""
    try:
        with _LOCK:
            rows = _conn().execute("SELECT owner FROM due_index").fetchall()
        return [r[0] for r in rows]
    except sqlite3.Error:
        return []


def reset_for_test() -> None:
    """测试隔离：丢弃模块级连接（下一调用按当前 root 重建）。"""
    global _CONN
    with _LOCK:
        if _CONN is not None:
            try:
                _CONN.close()
            except Exception:
                pass
        _CONN = None


def close() -> None:
    global _CONN
    with _LOCK:
        if _CONN is not None:
            try:
                _CONN.close()
            except Exception:
                pass
            _CONN = None
