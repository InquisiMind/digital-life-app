"""日志按时间清理守护（2026-12-17 zhp「日志按时间清理即可」拍板固化）。

日志内容不砍，但每份日志都得按时间自己走掉。同日真机审计（43 天约 5.2 GB）
发现此前有两处做不到：

  1. digital-life.log「保留 N 份历史」从未生效：gateway/main.py 把 suffix 覆盖成
     "%Y-%m-%d.log"，而标准库按 suffix 推导的 extMatch 仍是纯日期，且新版标准库
     （本仓 Python 3.12.14）getFilesToDelete 用 fullmatch 比——多出来的 ".log"
     永远匹配不上，backupCount 形同虚设，master 和每个实例各留了 43 天。
  2. 只追加、从不轮转的捕获日志（APPEND_ONLY_LOGS）没有任何保留策略，
     shell-engine.log 自 11-04 长到 2.3 GB。

策略：
  - digital-life.log：按天轮转 + 保留 LOG_RETENTION_DAYS 天（缺省 7，≥1）。
    handler 统一由 make_daily_file_handler 构造；轮转文件命名不变（老文件照删）。
  - 捕获日志：每天（UTC）把当前文件切出一份 <名字>.<日期> 再原地清零，归档
    超过保留窗的按文件名日期删。写方都是 O_APPEND 追加写——清零后接着从头写、
    不出空洞，所以不用惊动写方（壳的 Rust 句柄也无从通知）。代价是「拷完→
    清零」之间几毫秒内追加的行会丢（copytruncate 的固有窗口）。历史包袱
    （首次遇到的超大文件）只留尾部 ROTATE_COPY_CAP_BYTES（约 9 天的量）。
  - 归档名取「文件最后写入日」而不是「上次切分日」：按名删的时候，文件里
    最新的一行也一定过了保留窗——宁晚删一天，不早删一天。

节奏与 dump_gc / event_gc 同族（daemon 线程，6h 一扫，首扫延迟 10 分钟避开
启动高峰）；逐文件吞异常（清理是维护任务，不干扰主流程）。
"""

from __future__ import annotations

import logging
import os
import re
import stat
import threading
from datetime import date, datetime, timedelta, timezone
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

logger = logging.getLogger("scheduler.log_gc")

_DEFAULT_INTERVAL_S = 6 * 3600  # 与 dump_gc / event_gc 同节奏（宁密勿疏）
_DEFAULT_RETENTION_DAYS = 7  # 与 EVENT_RETENTION_DAYS 同缺省

# 轮转文件后缀沿用 "%Y-%m-%d.log"（真机上的历史文件已是这个命名，要照样认）。
# extMatch 必须与 suffix 成对设：标准库构造函数给的是纯日期式
# "(?<!\\d)\\d{4}-\\d{2}-\\d{2}(?!\\d)"，只改 suffix 不改它 = 永远匹配不上。
DAILY_LOG_SUFFIX = "%Y-%m-%d.log"
DAILY_LOG_EXT_MATCH = r"^\d{4}-\d{2}-\d{2}\.log$"

# 只追加、不轮转的捕获日志。登记条件：写方以 O_APPEND 打开（Python "a"、
# Rust .append(true)），清零后才能接着从头写。digital-life.log 走 handler，不在此列。
APPEND_ONLY_LOGS: tuple[str, ...] = (
    "shell-engine.log",  # mac-app/src/main.rs：壳落引擎 stdout/stderr
    "shell-voice.log",  # mac-app/src/cloud_voice.rs log_voice
    "shell-stderr.log",  # mac-app/src/platform/{macos,windows}.rs：壳自身 stderr
    "stdout.log",  # gateway/instance_supervisor.py：实例进程 stdout
    "service-workers.log",  # infrastructure/scheduler/service_runner.py
    "kokoro-tts-server.log",  # scripts/kokoro_tts_server.py
    "perception_capture.log",  # scripts/perception_trigger.py
)

# 捕获日志的归档命名：<名字>.<YYYY-MM-DD>（不带 ".log" 尾巴——那是 digital-life.log 轮转文件的样式）
_ROTATED_RE = re.compile(r"^(?P<base>.+\.log)\.(?P<date>\d{4}-\d{2}-\d{2})$")
_STAMP_NAME = ".log-gc-rotated-on"  # 内容 = 上次切分日（UTC ISO），一天只切一次
ROTATE_COPY_CAP_BYTES = 512 * 1024 * 1024  # 超大文件只留尾部
_COPY_CHUNK_BYTES = 1024 * 1024


def retention_days() -> int:
    """保留天数：env LOG_RETENTION_DAYS（天，≥1），缺省 7。"""
    try:
        return max(
            1, int(os.getenv("LOG_RETENTION_DAYS", str(_DEFAULT_RETENTION_DAYS)))
        )
    except (TypeError, ValueError):
        return _DEFAULT_RETENTION_DAYS


def make_daily_file_handler(
    log_path: Path | str, keep_days: int
) -> TimedRotatingFileHandler:
    """按天轮转、超期自动删的 digital-life.log handler（backupCount 失效的根修）。"""
    handler = TimedRotatingFileHandler(
        str(log_path),
        when="midnight",  # 每天 0 点 UTC 轮转
        interval=1,
        backupCount=max(1, keep_days),
        encoding="utf-8",
        utc=True,
    )
    handler.suffix = DAILY_LOG_SUFFIX
    handler.extMatch = re.compile(DAILY_LOG_EXT_MATCH)
    return handler


def _utc_date(ts: float) -> date:
    return datetime.fromtimestamp(ts, tz=timezone.utc).date()


def _read_stamp(log_dir: Path) -> date | None:
    try:
        return date.fromisoformat(
            (log_dir / _STAMP_NAME).read_text(encoding="utf-8").strip()
        )
    except (OSError, ValueError):
        return None


def _write_stamp(log_dir: Path, today: date) -> None:
    tmp = log_dir / (_STAMP_NAME + ".tmp")
    tmp.write_text(today.isoformat() + "\n", encoding="utf-8")
    os.replace(tmp, log_dir / _STAMP_NAME)


def _copy_tail(src: Path, dst: Path, cap_bytes: int) -> int:
    """把 src 尾部（最多 cap_bytes，从整行起）追加拷到 dst，返回拷贝字节数。"""
    size = src.stat().st_size
    with open(src, "rb") as f:
        start = max(0, size - cap_bytes)
        if start > 0:
            f.seek(start - 1)
            if f.read(1) != b"\n":  # 起点落在行中间 → 让到下一行开头
                f.readline()
        copied = 0
        with open(dst, "ab") as out:
            while True:
                chunk = f.read(_COPY_CHUNK_BYTES)
                if not chunk:
                    break
                out.write(chunk)
                copied += len(chunk)
    return copied


def rotate_append_logs(
    log_dir: Path,
    today: date,
    cutoff: date,
    *,
    copy_cap_bytes: int = ROTATE_COPY_CAP_BYTES,
) -> tuple[list[Path], list[Path]]:
    """把捕获日志「昨天及更早」的内容切出去，一天只切一次（按 stamp）。

    返回 (归档出的文件, 直接清零的文件)。最后写入日早于 cutoff 的文件内容已全在
    保留窗外——不归档，直接清零。拷贝失败的那个文件不清零（宁可明天再切，不丢）。
    """
    if _read_stamp(log_dir) == today:
        return [], []
    rotated: list[Path] = []
    purged: list[Path] = []
    for name in APPEND_ONLY_LOGS:
        path = log_dir / name
        try:
            st = path.stat()
        except FileNotFoundError:
            continue  # 这台机器上没有这份日志——常态，不是故障
        try:
            if not stat.S_ISREG(st.st_mode) or st.st_size == 0:
                continue
            last_write = _utc_date(st.st_mtime)
            if last_write >= cutoff:
                dest = log_dir / f"{name}.{last_write.isoformat()}"
                copied = _copy_tail(path, dest, copy_cap_bytes)
            else:
                dest, copied = path, 0
            os.truncate(path, 0)
        except Exception:
            logger.warning("log rotate failed file=%s", path, exc_info=True)
            continue
        if copied:
            rotated.append(dest)
            logger.info("log rotate: %s -> %s (%d bytes)", name, dest.name, copied)
        else:
            purged.append(path)
            logger.info(
                "log purge: %s (last write %s, older than retention)", name, last_write
            )
    _write_stamp(log_dir, today)
    return rotated, purged


def delete_aged_rotations(log_dir: Path, cutoff: date) -> list[Path]:
    """删掉文件名日期早于 cutoff 的捕获日志归档；没登记的名字一律不碰。"""
    deleted: list[Path] = []
    try:
        entries = sorted(log_dir.iterdir())
    except OSError:
        return deleted
    for path in entries:
        m = _ROTATED_RE.match(path.name)
        if not m or m.group("base") not in APPEND_ONLY_LOGS:
            continue
        try:
            seg = date.fromisoformat(m.group("date"))
        except ValueError:
            continue
        if seg >= cutoff:
            continue
        try:
            path.unlink()
        except OSError:
            logger.warning("log delete failed file=%s", path, exc_info=True)
            continue
        deleted.append(path)
        logger.info("log delete: %s (older than retention)", path.name)
    return deleted


def sweep_log_dir(
    log_dir: Path,
    keep_days: int | None = None,
    *,
    today: date | None = None,
    copy_cap_bytes: int = ROTATE_COPY_CAP_BYTES,
) -> dict[str, list[Path]]:
    """清一轮：先删过期归档，再把捕获日志切出去。

    返回 {"rotated": 归档出的, "purged": 直接清零的, "deleted": 删掉的归档}。
    today 缺省取 UTC 今天（捕获日志按 UTC 日切，与 digital-life.log 的轮转点一致）。
    """
    keep = retention_days() if keep_days is None else max(1, keep_days)
    today = today or datetime.now(timezone.utc).date()
    cutoff = today - timedelta(days=keep)
    result: dict[str, list[Path]] = {"rotated": [], "purged": [], "deleted": []}
    if not log_dir.is_dir():
        return result
    result["deleted"] = delete_aged_rotations(log_dir, cutoff)
    result["rotated"], result["purged"] = rotate_append_logs(
        log_dir,
        today,
        cutoff,
        copy_cap_bytes=copy_cap_bytes,
    )
    return result


def start_log_gc_daemon(
    stop_event: threading.Event | None = None,
    interval_s: int = _DEFAULT_INTERVAL_S,
    first_delay_s: float = 600,
) -> threading.Thread:
    """启动日志清理 daemon（daemon 线程，随主进程退出）。

    只挂 master：捕获日志都在项目根 var/logs，实例进程不各扫各的。
    """

    def _loop() -> None:
        ev = stop_event or threading.Event()
        if ev.wait(timeout=first_delay_s):
            return
        while True:
            try:
                from infrastructure.config import get_project_root

                sweep_log_dir(Path(get_project_root()) / "var" / "logs")
            except Exception:
                logger.warning("log sweep failed", exc_info=True)
            if ev.wait(timeout=interval_s):
                return

    t = threading.Thread(target=_loop, name="log-gc", daemon=True)
    t.start()
    return t
