"""AlertCenter — 引擎侧故障告警中心（zhp 2026-12-08 拍板：拦了必须告出来）。

为什么存在：预算闸拒绝、LLM 调不通、TTS 失败这类故障此前只写 worker 日志
（stdout.log），zhp 的体感一律是「崩了但不知道为什么」，每次都要人查日志
定位。告警中心把故障上报到一等人可见面：壳页轮询 GET /api/alerts 渲染
告警条。ASR 错误此前已有 asr_error ws 气泡，但也并入中心统一留账。

为什么是 sqlite 不是进程内存：master（HTTP 服务）与实例 worker 是不同
进程（004 后 master 统一躯体，但 worker 仍在旁路进程），预算闸拒绝发生
在 worker 里；跨进程只有共享文件一条低成本路。故障上报绝不反过来炸调用
方——所有写失败静默降级为 debug 日志。

写侧：report_alert(kind, message, instance_id)——一行上报，冷却窗口内同
kind 合并（读侧聚合 count），超过保留窗口的旧行写入时顺手剪掉。
读侧：recent_alerts(max_age_s)——按 kind 聚合 {kind, count, last_ts,
last_message, instance_id}，按最近发生倒序。
"""
from __future__ import annotations

import logging
import os
import sqlite3
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List

logger = logging.getLogger(__name__)

_DB_TIMEOUT_S = 5.0
_RETENTION_S = 24 * 3600          # 单行保留一天（读侧窗口通常 1h）
_MAX_ROWS = 200                   # 硬顶，防异常风暴写爆

_SCHEMA = """
CREATE TABLE IF NOT EXISTS alerts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL NOT NULL,             -- Unix 秒
    kind        TEXT NOT NULL,             -- budget_exhausted / tts_failed / asr_broken / llm_call_failed ...
    message     TEXT NOT NULL DEFAULT '',
    instance_id TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_alerts_ts ON alerts(ts DESC);
"""


def _db_path() -> Path:
    home = os.environ.get("L4_HOME")
    if home:
        root = Path(home).expanduser().resolve()
    elif os.environ.get("PYTEST_CURRENT_TEST"):
        # 测试进程、又没指定账本位置：落临时目录，绝不写进真实账本。把工作目录
        # 切到真机数据根跑测试时 cwd 就是真机根，假实例（iid-x / test）的告警
        # 会写进真机的 data/alerts.db、上真机的告警条（2026-12-18 17:26 实发：
        # 值守三类共 16 条，全是测试造的）。
        root = Path(tempfile.gettempdir()) / "digital-life-test-alerts"
    else:
        root = Path.cwd().resolve()
    return root / "data" / "alerts.db"


def report_alert(kind: str, message: str, instance_id: str = "") -> None:
    """上报一条故障。绝不抛——告警链路自身的失败只配 debug。"""
    try:
        path = _db_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        now = time.time()
        conn = sqlite3.connect(str(path), timeout=_DB_TIMEOUT_S)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(_SCHEMA)
            conn.execute(
                "INSERT INTO alerts(ts, kind, message, instance_id) VALUES(?,?,?,?)",
                (now, kind, message, instance_id),
            )
            # 顺手剪枝：保留窗口外的删掉；硬顶再按 id 兜一次
            conn.execute("DELETE FROM alerts WHERE ts < ?", (now - _RETENTION_S,))
            conn.execute(
                "DELETE FROM alerts WHERE id NOT IN "
                "(SELECT id FROM alerts ORDER BY id DESC LIMIT ?)", (_MAX_ROWS,))
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        logger.debug("report_alert failed (kind=%s): %s", kind, exc)


def recent_alerts(max_age_s: int = 3600) -> List[Dict[str, Any]]:
    """读最近窗口内告警，按 kind 聚合（count 合并、last_message 取最新）。"""
    try:
        path = _db_path()
        if not path.exists():
            return []
        since = time.time() - max_age_s
        conn = sqlite3.connect(str(path), timeout=_DB_TIMEOUT_S)
        try:
            rows = conn.execute(
                "SELECT ts, kind, message, instance_id FROM alerts "
                "WHERE ts >= ? ORDER BY ts ASC", (since,)).fetchall()
        finally:
            conn.close()
    except Exception as exc:
        logger.debug("recent_alerts failed: %s", exc)
        return []

    agg: Dict[str, Dict[str, Any]] = {}
    for ts, kind, message, instance_id in rows:
        item = agg.get(kind)
        if item is None:
            agg[kind] = {
                "kind": kind, "count": 1, "last_ts": ts,
                "last_message": message, "instance_id": instance_id,
            }
        else:
            item["count"] += 1
            item["last_ts"] = ts
            item["last_message"] = message
    return sorted(agg.values(), key=lambda x: x["last_ts"], reverse=True)


def reset_alerts_for_test() -> None:
    """测试用：清空告警表（库文件不存在则跳过）。"""
    try:
        path = _db_path()
        if not path.exists():
            return
        conn = sqlite3.connect(str(path), timeout=_DB_TIMEOUT_S)
        try:
            conn.executescript(_SCHEMA)
            conn.execute("DELETE FROM alerts")
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        logger.debug("reset_alerts_for_test failed: %s", exc)


__all__ = ["report_alert", "recent_alerts", "reset_alerts_for_test"]
