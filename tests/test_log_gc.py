"""日志按时间清理守护契约（2026-12-17 zhp「日志按时间清理即可」固化）。

不变量：
  - digital-life.log 的轮转文件超保留窗必须真删（extMatch 与自定义 suffix 成对）
  - 捕获日志一天（UTC）只切一次；归档名 = 最后写入日；超大文件只留尾部、从整行起
  - 归档按文件名日期删；没登记的文件、digital-life.log、坏日期一律不碰
  - 内容全在窗外的捕获日志直接清零；拷贝失败的文件不清零
  - 逐文件吞异常；目录不存在静默；登记了但不存在的日志静默跳过（不刷告警）
"""

from __future__ import annotations

import logging
import os
import threading
from datetime import date, datetime, timedelta, timezone

from infrastructure.scheduler import log_gc as lg

TODAY = date(2026, 12, 18)  # 固定的"今天"：全部显式传入，测试不读真实时钟
YESTERDAY = TODAY - timedelta(days=1)


def _touch(path, when: date) -> None:
    """把 mtime 定死到 when 的正午（UTC）——归档名取自它，测试不随真实时间漂移。"""
    ts = datetime(
        when.year, when.month, when.day, 12, 0, tzinfo=timezone.utc
    ).timestamp()
    os.utime(path, (ts, ts))


def _empty() -> dict:
    return {"rotated": [], "purged": [], "deleted": []}


def test_daily_handler_deletes_beyond_keep_days(tmp_path):
    """根修回归：老写法（只改 suffix）下 getFilesToDelete 永远返回空，历史一个不删。"""
    handler = lg.make_daily_file_handler(tmp_path / "digital-life.log", keep_days=2)
    assert handler.backupCount == 2 and handler.suffix == "%Y-%m-%d.log"
    # 日期相对今天生成（修日期炸弹）：老写法留下的一堆历史
    real_today = datetime.now(timezone.utc).date()
    names = [
        f"digital-life.log.{real_today - timedelta(days=i)}.log" for i in (5, 4, 3, 2)
    ]
    for n in names:
        (tmp_path / n).write_text("old\n", encoding="utf-8")

    log = logging.getLogger("test.log_gc.daily")
    saved_handlers, saved_propagate = log.handlers[:], log.propagate
    log.handlers[:] = [handler]
    try:
        log.setLevel(logging.INFO)
        log.propagate = False
        # 轮转点 = 今天 0 点（UTC）：标准库按「这一段的起始日」给轮转文件起名，
        # 刚过去的这一段落成 <昨天>.log，与真机上的命名一致
        midnight = datetime(
            real_today.year, real_today.month, real_today.day, tzinfo=timezone.utc
        )
        handler.rolloverAt = int(midnight.timestamp())
        log.info("trigger rollover")
    finally:
        handler.close()
        log.handlers[:] = saved_handlers
        log.propagate = saved_propagate

    left = sorted(p.name for p in tmp_path.glob("digital-life.log.*.log"))
    # 4 份旧历史 + 这次轮转出的 1 份 = 5 份候选，只留最新 2 份
    rolled = f"digital-life.log.{real_today - timedelta(days=1)}.log"
    assert left == names[-1:] + [rolled]


def test_retention_days_env(monkeypatch):
    monkeypatch.delenv("LOG_RETENTION_DAYS", raising=False)
    assert lg.retention_days() == 7
    monkeypatch.setenv("LOG_RETENTION_DAYS", "3")
    assert lg.retention_days() == 3
    monkeypatch.setenv("LOG_RETENTION_DAYS", "0")
    assert lg.retention_days() == 1
    monkeypatch.setenv("LOG_RETENTION_DAYS", "abc")
    assert lg.retention_days() == 7


def test_rotate_once_per_day_and_name_by_last_write(tmp_path):
    src = tmp_path / "shell-engine.log"
    src.write_text("day1\n")
    _touch(src, YESTERDAY)
    stale = tmp_path / "service-workers.log"
    stale.write_text("ancient\n")
    _touch(stale, TODAY - timedelta(days=40))

    first = lg.sweep_log_dir(tmp_path, keep_days=7, today=TODAY)
    assert [p.name for p in first["rotated"]] == ["shell-engine.log.2026-12-17"]
    assert [p.name for p in first["purged"]] == [
        "service-workers.log"
    ]  # 全在窗外：不归档，直接清零
    assert (tmp_path / "shell-engine.log.2026-12-17").read_text() == "day1\n"
    assert src.stat().st_size == 0 and stale.stat().st_size == 0
    assert not (tmp_path / "service-workers.log.2026-11-08").exists()

    # 同一天再扫：什么都不动
    src.write_text("day2\n")
    assert lg.sweep_log_dir(tmp_path, keep_days=7, today=TODAY) == _empty()
    assert src.read_text() == "day2\n"
    assert (tmp_path / "shell-engine.log.2026-12-17").read_text() == "day1\n"

    # 第二天：前一天的归档照切，上上一天的归档还在
    _touch(src, TODAY)
    nxt = lg.sweep_log_dir(tmp_path, keep_days=7, today=TODAY + timedelta(days=1))
    assert [p.name for p in nxt["rotated"]] == ["shell-engine.log.2026-12-18"]
    assert (tmp_path / "shell-engine.log.2026-12-17").exists()
    assert (tmp_path / "shell-engine.log.2026-12-18").read_text() == "day2\n"


def test_rotate_keeps_only_tail_of_oversized_file(tmp_path):
    lines = [f"line-{i:04d}\n" for i in range(200)]  # 每行 10 字节，共 2000
    src = tmp_path / "shell-engine.log"
    src.write_text("".join(lines))
    _touch(src, TODAY)

    lg.sweep_log_dir(
        tmp_path,
        keep_days=7,
        today=TODAY + timedelta(days=1),
        copy_cap_bytes=905,
    )

    kept = (tmp_path / "shell-engine.log.2026-12-18").read_text()
    assert kept == "".join(
        lines[110:]
    )  # 905 字节的起点落在 line-0109 中间 → 让到下一整行
    assert src.stat().st_size == 0


def test_delete_aged_rotations_respects_window_and_ignores_strangers(tmp_path):
    keep = {
        "shell-engine.log.2026-12-11": "边界（恰好是保留窗的第一天）\n",
        "shell-engine.log.2026-12-17": "昨天的\n",
        "digital-life.log.2026-01-01.log": "handler 管的轮转文件，不归我删\n",
        "notes.log.2026-01-01": "没登记的日志不碰\n",
        "shell-engine.log.2026-99-99": "坏日期不碰\n",
    }
    for n, body in keep.items():
        (tmp_path / n).write_text(body, encoding="utf-8")
    (tmp_path / "shell-engine.log.2026-12-10").write_text("窗外\n", encoding="utf-8")

    result = lg.sweep_log_dir(tmp_path, keep_days=7, today=TODAY)

    assert [p.name for p in result["deleted"]] == ["shell-engine.log.2026-12-10"]
    assert set(os.listdir(tmp_path)) == set(keep) | {lg._STAMP_NAME}
    assert result["rotated"] == [] and result["purged"] == []


def test_sweep_never_touches_handler_managed_log(tmp_path):
    (tmp_path / "digital-life.log").write_text(
        "走 TimedRotatingFileHandler\n", encoding="utf-8"
    )

    assert lg.sweep_log_dir(tmp_path, keep_days=7, today=TODAY) == _empty()

    assert sorted(os.listdir(tmp_path)) == [".log-gc-rotated-on", "digital-life.log"]
    assert (tmp_path / "digital-life.log").read_text(
        encoding="utf-8"
    ) == "走 TimedRotatingFileHandler\n"


def test_sweep_keeps_file_when_archive_write_fails(tmp_path, caplog):
    """拷贝失败就不清零（宁可明天再切，不丢）；别的文件照常。"""
    stuck = tmp_path / "stdout.log"
    stuck.write_text("keep me\n")
    _touch(stuck, YESTERDAY)
    (tmp_path / "stdout.log.2026-12-17").mkdir()  # 归档路径被目录占住 → 写不进去
    fine = tmp_path / "shell-voice.log"
    fine.write_text("fine\n")
    _touch(fine, YESTERDAY)

    with caplog.at_level(logging.WARNING, logger="scheduler.log_gc"):
        result = lg.sweep_log_dir(tmp_path, keep_days=7, today=TODAY)

    assert [p.name for p in result["rotated"]] == ["shell-voice.log.2026-12-17"]
    assert stuck.read_text() == "keep me\n"
    assert fine.stat().st_size == 0
    assert "stdout.log" in caplog.text


def test_sweep_missing_dir_silent(tmp_path):
    assert lg.sweep_log_dir(tmp_path / "nope", keep_days=7, today=TODAY) == _empty()


def test_sweep_is_silent_when_registered_logs_are_absent(tmp_path, caplog):
    """登记的日志这台机器上没有 = 常态：不能每轮各抛一张告警堆栈（真机演练抓到）。"""
    src = tmp_path / "stdout.log"
    src.write_text("x\n")
    _touch(src, YESTERDAY)

    with caplog.at_level(logging.WARNING, logger="scheduler.log_gc"):
        result = lg.sweep_log_dir(tmp_path, keep_days=7, today=TODAY)

    assert [p.name for p in result["rotated"]] == ["stdout.log.2026-12-17"]
    assert caplog.text == ""


def test_daemon_thread_sweeps_and_stops(monkeypatch):
    """daemon 首扫后进入周期等待；stop_event 置位即退出。"""
    calls: list[str] = []
    stop = threading.Event()

    def _fake_sweep(log_dir):
        calls.append(log_dir.name)
        stop.set()

    monkeypatch.setattr(lg, "sweep_log_dir", _fake_sweep)
    t = lg.start_log_gc_daemon(stop_event=stop, interval_s=3600, first_delay_s=0)
    try:
        t.join(timeout=2)
    finally:
        stop.set()
    assert not t.is_alive()
    assert calls == ["logs"]
