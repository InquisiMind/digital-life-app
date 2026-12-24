"""全实例附件每日清扫守护（2026-12-24 zhp「画面只有实时有用，没有视觉残留」）。

附件账本此前只增不删：小满 18 天攒了 406 行 / 487MB，其中 99% 是她为了
「看一眼」截的/登记的本机画面（PNG 全分辨率，单张中位 912KB、最大 15.9MB）。
画面看过了就该走——人的记忆里也没有图片残留，而我们的记忆层目前并不存图。

回收口径在 persistence.instance.attachments.prune_attachments（人给的不清；
本机产生的、且字节归附件目录所有的，时间 + 体量双维度）。本守护只负责
「全实例、定时」：与 dump_gc / event_gc 同族节奏（daemon 线程，6h 一扫，首扫
延迟 10 分钟避开启动高峰）；异常逐实例吞掉（清扫是维护任务，不干扰主流程）。
"""

from __future__ import annotations

import logging
import os
import threading
from pathlib import Path

logger = logging.getLogger("scheduler.attachment_gc")

_DEFAULT_INTERVAL_S = 6 * 3600   # 与 dump_gc / event_gc 同节奏（宁密勿疏）
_DEFAULT_RETENTION_DAYS = 7      # 与 LOG/EVENT_RETENTION_DAYS 同缺省
_DEFAULT_MAX_MB = 300            # 小满日均 ~27MB，7 天约 200MB；实验日两天能写 205MB


def retention_days() -> int:
    """保留天数：env ATTACHMENT_RETENTION_DAYS（天，≥1），缺省 7。"""
    try:
        return max(
            1, int(os.getenv("ATTACHMENT_RETENTION_DAYS", str(_DEFAULT_RETENTION_DAYS)))
        )
    except (TypeError, ValueError):
        return _DEFAULT_RETENTION_DAYS


def max_mb() -> int:
    """单实例本机画面体量上限：env ATTACHMENT_MAX_MB（MB，≥1），缺省 300。"""
    try:
        return max(1, int(os.getenv("ATTACHMENT_MAX_MB", str(_DEFAULT_MAX_MB))))
    except (TypeError, ValueError):
        return _DEFAULT_MAX_MB


def discover_attachment_roots(apps_root: Path) -> list[tuple[str, Path]]:
    """两代布局下所有带附件目录的运行体：(运行时身份, data 目录)。

    apps/<id>/data 与 apps/<def>/services/<sid>/data 都可能持有 attachments/；
    直接按目录名 glob，不猜层级（与 dump_gc / event_gc 的发现同构）。
    """
    found: list[tuple[str, Path]] = []
    for d in apps_root.glob("*/data/attachments"):
        found.append((d.parent.parent.name, d.parent))
    for d in apps_root.glob("*/services/*/data/attachments"):
        found.append((d.parent.parent.name, d.parent))
    return sorted(set(found))


def sweep_app_attachments(
    apps_root: Path,
    *,
    retention_days_: int | None = None,
    max_mb_: int | None = None,
) -> tuple[int, int, float]:
    """全仓库扫一轮，返回 (有删除的实例数, 删除账本行数, 释放 MB)。

    目录→身份是按目录名反推的；身份→目录必须回到同一个地方才动手——对不上
    说明这个身份在注册表里已不认（或解析到了别处），宁可不清也不去别处建目录。
    """
    days = retention_days() if retention_days_ is None else max(1, retention_days_)
    cap = max_mb() if max_mb_ is None else max(1, max_mb_)
    instances, removed, freed = 0, 0, 0.0
    for iid, data_dir in discover_attachment_roots(apps_root):
        try:
            from infrastructure.config import get_instance_data_dir

            if get_instance_data_dir(iid).resolve() != data_dir.resolve():
                logger.debug("attachment sweep skip: 身份 %s 与目录对不上", iid)
                continue
            from infrastructure.persistence.instance.attachments import prune_attachments

            res = prune_attachments(iid, max_age_s=days * 86400, max_mb=cap)
        except Exception:
            logger.warning("attachment sweep failed instance=%s", iid, exc_info=True)
            continue
        if res.removed:
            instances += 1
            removed += res.removed
            freed += res.freed_bytes / 1e6
            logger.info(
                "attachment sweep: instance=%s removed=%d freed=%.1fMB kept=%d "
                "retention=%dd cap=%dMB",
                iid, res.removed, res.freed_bytes / 1e6, res.kept, days, cap,
            )
    if removed:
        logger.info("attachment sweep total: instances=%d removed=%d freed=%.1fMB",
                    instances, removed, freed)
    return instances, removed, freed


def start_attachment_gc_daemon(
    stop_event: threading.Event | None = None,
    interval_s: int = _DEFAULT_INTERVAL_S,
    first_delay_s: float = 600,
) -> threading.Thread:
    """启动附件清扫 daemon（daemon 线程，随主进程退出）。

    只挂 master：按 apps 根全仓库扫，实例进程不各扫各的（同一份账本不并发删）。
    """
    def _loop() -> None:
        ev = stop_event or threading.Event()
        if ev.wait(timeout=first_delay_s):
            return
        while True:
            try:
                from infrastructure.config import get_project_root

                sweep_app_attachments(Path(get_project_root()) / "apps")
            except Exception:
                logger.warning("attachment sweep failed", exc_info=True)
            if ev.wait(timeout=interval_s):
                return

    t = threading.Thread(target=_loop, name="attachment-gc", daemon=True)
    t.start()
    return t
