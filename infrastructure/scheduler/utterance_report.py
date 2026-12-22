"""话语存档成绩单守护（2026-12-17）：定时看一眼各实例的人工标注，有新料就重算一张。

成绩单本身在 infrastructure/perception/utterance_archive.report()；这里只管
节奏和「没变就不算」——只给人看，不改线上任何判断。

节奏与 dump_gc / event_gc / log_gc 同族（daemon 线程，6h 一扫，首扫延迟 10
分钟避开启动高峰）；逐实例吞异常（出成绩单是维护任务，不干扰主流程）。
"""

from __future__ import annotations

import logging
import os
import threading
from pathlib import Path
from typing import Any

logger = logging.getLogger("scheduler.utterance_report")

_DEFAULT_INTERVAL_S = 6 * 3600


def _stamp(base: Path) -> str:
    """标注 + 索引两个文件的修改时间——任一变了就算「有新料」。"""
    parts = []
    for name in ("labels.json", "index.jsonl"):
        try:
            parts.append(str((base / name).stat().st_mtime_ns))
        except OSError:
            parts.append("-")
    return " ".join(parts)


def refresh_all(*, force: bool = False) -> dict[str, Any]:
    """给每个有标注的实例重算成绩单。

    返回 {"done": [重算了的实例], "unchanged": 没变跳过的个数, "failed": 出错的个数}。
    """
    from infrastructure.config import get_project_root
    from infrastructure.perception.utterance_archive import archive_dir, report

    out: dict[str, Any] = {"done": [], "unchanged": 0, "failed": 0}
    try:
        labelled = sorted(
            (Path(get_project_root()) / "apps").glob(
                "*/data/perception/utterance_archive/labels.json"))
    except Exception:
        logger.warning("utterance report scan failed", exc_info=True)
        out["failed"] += 1
        return out
    for labels in labelled:
        iid = labels.parents[3].name
        try:
            base = archive_dir(iid)
            stamp = _stamp(base)
            stamp_path = base / "reports" / ".stamp"
            if (not force and stamp_path.exists()
                    and stamp_path.read_text(encoding="utf-8").strip() == stamp):
                out["unchanged"] += 1
                continue
            if report(iid) is None:
                continue
            stamp_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = stamp_path.with_name(f".stamp.{os.getpid()}.tmp")
            tmp.write_text(stamp, encoding="utf-8")
            os.replace(tmp, stamp_path)
            out["done"].append(iid)
        except Exception:
            out["failed"] += 1
            logger.warning("utterance report failed: %s", iid, exc_info=True)
    return out


def start_utterance_report_daemon(
    stop_event: threading.Event | None = None,
    interval_s: int = _DEFAULT_INTERVAL_S,
    first_delay_s: float = 600,
) -> threading.Thread:
    """启动成绩单 daemon（daemon 线程，随主进程退出）。只挂 master：标注按实例
    落盘，master 一处扫全部。"""

    def _loop() -> None:
        ev = stop_event or threading.Event()
        if ev.wait(timeout=first_delay_s):
            return
        while True:
            try:
                refresh_all()
            except Exception:
                logger.warning("utterance report sweep failed", exc_info=True)
            if ev.wait(timeout=interval_s):
                return

    t = threading.Thread(target=_loop, name="utterance-report", daemon=True)
    t.start()
    return t
