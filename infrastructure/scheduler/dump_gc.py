"""全实例 LLM dump 每日清扫守护（2026-11-17 zhp 拍板）。

写入时懒治理（AIAgent._purge_*，双维度）有个盲区：**停止活动的实例
永不触发清理**——2026-11-16 实案里停掉的语音僵尸会话把 7.3GB
sessions_dumps 留在盘上，直到磁盘满（30G 盘 100% → SQLite disk I/O
error → 生产 500）靠手工清。本守护按「一天一清」的节奏全仓库扫一遍，
与懒治理共用同一实现（agent.prune_dump_dir），时间+体量双维度。

形态覆盖两代布局：apps/<def>/services/<sid>/data（服务实例）与
apps/<id>/data（顶层实例）。扫描只读目录名，删除决策全在
prune_dump_dir；异常逐实例吞掉（清扫是维护任务，不干扰主流程）。
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path

from infrastructure.ai.agent import prune_dump_dir

logger = logging.getLogger("scheduler.dump_gc")

# (目录名, 时间窗口秒, 体量上限 MB)——与 AIAgent 薄壳缺省一致
_DUMP_KINDS: tuple[tuple[str, float, int], ...] = (
    ("sessions_dumps", 2 * 86400, 200),
    ("llm_payload_dumps", 12 * 3600, 200),
)

_DEFAULT_INTERVAL_S = 6 * 3600   # 每日节奏（6h 一扫，宁密勿疏）


def discover_dump_dirs(apps_root: Path) -> list[Path]:
    """两代布局下所有 data 层 dump 目录。

    apps/<def>/services/<sid>/data 与 apps/<id>/data 都可能持有
    sessions_dumps / llm_payload_dumps；直接按名字 glob，不猜层级。
    """
    dirs: list[Path] = []
    for name, _age, _mb in _DUMP_KINDS:
        dirs.extend(apps_root.glob(f"*/data/{name}"))
        dirs.extend(apps_root.glob(f"*/services/*/data/{name}"))
    return sorted(set(dirs))


def sweep_app_dumps(apps_root: Path) -> tuple[int, float]:
    """全仓库扫一轮，返回 (删除文件数, 释放 MB)。异常逐目录吞掉。"""
    removed, freed_bytes = 0, 0
    for d in discover_dump_dirs(apps_root):
        before = _dir_size(d)
        for name, age_s, max_mb in _DUMP_KINDS:
            if d.name != name:
                continue
            removed += prune_dump_dir(d, max_age_s=age_s, max_mb=max_mb)
        freed_bytes += max(0, before - _dir_size(d))
    if removed:
        logger.info("dump sweep: removed=%d freed=%.1fMB root=%s",
                    removed, freed_bytes / 1e6, apps_root)
    return removed, freed_bytes / 1e6


def _dir_size(d: Path) -> int:
    total = 0
    try:
        for p in d.glob("*.json"):
            try:
                total += p.stat().st_size
            except OSError:
                continue
    except OSError:
        pass
    return total


def start_dump_gc_daemon(
    stop_event: threading.Event | None = None,
    interval_s: int = _DEFAULT_INTERVAL_S,
) -> threading.Thread:
    """启动清扫 daemon（daemon 线程，随主进程退出）。首扫延迟 10 分钟
    （避开启动高峰），此后每 interval_s 一轮。"""

    def _loop() -> None:
        ev = stop_event or threading.Event()
        if ev.wait(timeout=600):
            return
        while True:
            try:
                from infrastructure.config import get_project_root

                sweep_app_dumps(Path(get_project_root()) / "apps")
            except Exception:
                logger.warning("dump sweep failed", exc_info=True)
            if ev.wait(timeout=interval_s):
                return

    t = threading.Thread(target=_loop, name="dump-gc", daemon=True)
    t.start()
    logger.info("Dump GC daemon started: interval=%ds", interval_s)
    return t
