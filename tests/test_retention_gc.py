# -*- coding: utf-8 -*-
"""存储保留期守护契约（2026-12-24 zhp 逐条定死的三条线）。

不变量：
  1. 识别前音频留底 var/run/voice/asr_tap/*.wav：过 2 天删，正在录的/新落盘的
     绝不碰，非 wav 不碰
  2. 话语存档：标注过的（含成员名标注）音频永留——说话人标注的参考样本就是
     它们；没标注的音频 1 天后删；index/labels/reports 不是音频，一律不碰；
     labels 坏了整实例本轮跳过（宁可不删）
  3. runtime_log.db：三表各按自己的写时间列只留 7 天；删行分批提交；文件真的
     变小（首轮换 auto_vacuum=INCREMENTAL 走 VACUUM，之后增量回收；-wal 写回
     并截断，不然腾出的页押在它里面没还）；库被写方占着时不抛、不清、下轮再试
  4. 旋钮：三个 env，缺省 2 / 1 / 7；垃圾值/下限值落回缺省或 1
全部 tmp_path / 直接传目录，不碰仓库 apps/，不碰全局配置。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path

import pytest

DAY = 86400.0
NOW = time.time()   # 「现在」取导入时刻：守护入口用的是真实 time.time()，拨 mtime 一律相对它


def _age(days: float) -> float:
    return NOW - days * DAY


# ── 1. 识别前音频留底 ─────────────────────────────────────────────────


def _tap_file(directory: Path, name: str, *, age_days: float, size: int = 1024) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    p = directory / name
    p.write_bytes(b"\x00" * size)
    ts = _age(age_days)
    os.utime(p, (ts, ts))
    return p


def test_tap_expired_wav_deleted_fresh_kept(tmp_path):
    from infrastructure.perception.asr_tap import prune_expired

    d = tmp_path / "asr_tap"
    old = _tap_file(d, "20261220-010101-123-p001.wav", age_days=3)
    fresh = _tap_file(d, "20261224-010101-456-p001.wav", age_days=0.5)
    removed, freed = prune_expired(d, max_age_s=2 * DAY, now=NOW)
    assert not old.exists() and fresh.exists()
    assert (removed, freed) == (1, 1024)


def test_tap_leaves_non_wav_and_subdirs_alone(tmp_path):
    """只认直层的 *.wav 普通文件：别的名字、子目录里的都不碰。"""
    from infrastructure.perception.asr_tap import prune_expired

    d = tmp_path / "asr_tap"
    note = _tap_file(d, "notes.txt", age_days=30, size=10)
    inner = d / "nested"
    _tap_file(inner, "old.wav", age_days=30, size=10)
    removed, _freed = prune_expired(d, max_age_s=2 * DAY, now=NOW)
    assert removed == 0 and note.exists() and (inner / "old.wav").exists()


def test_tap_min_age_floor_and_clock_skew(tmp_path):
    """保险丝：比 min_age_s 新的绝不删（哪怕已过保留窗）；mtime 在未来
    （时钟略歪）的也不删。"""
    from infrastructure.perception.asr_tap import prune_expired

    d = tmp_path / "asr_tap"
    fresh = _tap_file(d, "live.wav", age_days=0)            # 正在录的那份
    skewed = _tap_file(d, "clock-skew.wav", age_days=-1)    # mtime 在「现在」之后
    removed, _ = prune_expired(d, max_age_s=2 * DAY, now=NOW, min_age_s=60)
    assert removed == 0 and fresh.exists() and skewed.exists()
    # min_age 兜住「保留窗比保险丝还短」的调用：45 秒前的文件已过 30 秒窗，
    # 但比 60 秒保险丝新 → 留
    recent = _tap_file(d, "just-now.wav", age_days=45 / DAY)
    removed2, _ = prune_expired(d, max_age_s=30, now=NOW, min_age_s=60)
    assert removed2 == 0 and recent.exists() and fresh.exists() and skewed.exists()


def test_tap_missing_dir_is_noop(tmp_path):
    from infrastructure.perception.asr_tap import prune_expired

    assert prune_expired(tmp_path / "absent", max_age_s=2 * DAY, now=NOW) == (0, 0)


def test_tap_sweep_via_daemon_entry(tmp_path):
    from infrastructure.scheduler.retention_gc import sweep_asr_tap

    root = tmp_path
    old = _tap_file(root / "var" / "run" / "voice" / "asr_tap",
                    "old-p001.wav", age_days=4, size=2048)
    _tap_file(root / "var" / "run" / "voice" / "asr_tap", "new-p001.wav", age_days=0.2)
    removed, freed_mb = sweep_asr_tap(root, retention_days_=2)
    assert removed == 1
    assert freed_mb == pytest.approx(2048 / 1e6)
    assert not old.exists()


# ── 2. 话语存档 ───────────────────────────────────────────────────────


def _archive_base(tmp_path: Path, iid: str) -> Path:
    base = tmp_path / "apps" / iid / "data" / "perception" / "utterance_archive"
    (base / "audio").mkdir(parents=True)
    (base / "reports").mkdir(parents=True)
    (base / "index.jsonl").write_text("", encoding="utf-8")
    (base / "reports" / "latest.txt").write_text("成绩单", encoding="utf-8")
    return base


def _wav(base: Path, rid: str, *, age_days: float, size: int = 512) -> Path:
    p = base / "audio" / f"{rid}.wav"
    p.write_bytes(b"RIFF" + b"\x00" * (size - 4))
    ts = _age(age_days)
    os.utime(p, (ts, ts))
    return p


def _labels(base: Path, mapping: dict[str, str]) -> None:
    data = {rid: {"label": lab, "at": 1.0, "text": ""} for rid, lab in mapping.items()}
    (base / "labels.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def test_archive_unlabeled_old_audio_deleted_labeled_kept(tmp_path):
    from infrastructure.perception.utterance_archive import prune_archive_audio

    base = _archive_base(tmp_path, "i-a")
    plain_old = _wav(base, "101", age_days=3)
    labeled_old = _wav(base, "102", age_days=3)
    member_old = _wav(base, "103", age_days=3)       # 成员名标注（不只 me/other）
    fresh = _wav(base, "104", age_days=0.2)
    _labels(base, {"102": "me", "103": "同事甲"})
    removed, freed, kept = prune_archive_audio(base, max_age_s=1 * DAY, now=NOW)
    assert not plain_old.exists() and fresh.exists()
    assert labeled_old.exists() and member_old.exists()
    assert (removed, freed, kept) == (1, 512, 2)


def test_archive_meta_files_never_touched(tmp_path):
    """文字/标注/成绩单不是音频：多老都不动（对话记录是产品）。"""
    from infrastructure.perception.utterance_archive import prune_archive_audio

    base = _archive_base(tmp_path, "i-a")
    _labels(base, {})   # 没有任何标注：所有音频都可回收
    for rel in ("index.jsonl", "labels.json", "reports/latest.txt"):
        ts = _age(400)
        os.utime(base / rel, (ts, ts))
    _wav(base, "201", age_days=3)
    prune_archive_audio(base, max_age_s=1 * DAY, now=NOW)
    for rel in ("index.jsonl", "labels.json", "reports/latest.txt"):
        assert (base / rel).exists()
    assert not (base / "audio" / "201.wav").exists()


def test_archive_stale_capture_tmp_deleted_unknown_names_kept(tmp_path):
    from infrastructure.perception.utterance_archive import prune_archive_audio

    base = _archive_base(tmp_path, "i-a")
    stale_tmp = base / "audio" / "301.99999.tmp"
    stale_tmp.write_bytes(b"half")
    os.utime(stale_tmp, (_age(3), _age(3)))
    stray = base / "audio" / "backup.txt"
    stray.write_text("x")
    os.utime(stray, (_age(3), _age(3)))
    removed, _freed, _kept = prune_archive_audio(base, max_age_s=1 * DAY, now=NOW)
    assert removed == 1 and not stale_tmp.exists() and stray.exists()


def test_archive_broken_labels_skip_instance_this_round(tmp_path):
    """labels.json 坏了：整实例本轮跳过，什么音频都不删（下轮再试）。"""
    from infrastructure.perception.utterance_archive import prune_archive_audio

    base = _archive_base(tmp_path, "i-a")
    victim = _wav(base, "401", age_days=10)
    (base / "labels.json").write_text("{broken", encoding="utf-8")
    assert prune_archive_audio(base, max_age_s=1 * DAY, now=NOW) is None
    assert victim.exists()


def test_archive_sweep_via_daemon_entry(tmp_path):
    from infrastructure.scheduler.retention_gc import sweep_utterance_archives

    apps = tmp_path / "apps"
    base = _archive_base(tmp_path, "i-a")
    assert base == apps / "i-a" / "data" / "perception" / "utterance_archive"
    gone = _wav(base, "501", age_days=5)
    keep = _wav(base, "502", age_days=5)
    _labels(base, {"502": "other"})
    instances, removed, freed_mb = sweep_utterance_archives(apps, retention_days_=1)
    assert (instances, removed) == (1, 1)
    assert not gone.exists() and keep.exists()
    assert freed_mb == pytest.approx(512 / 1e6)


def test_archive_sweep_covers_instances_and_counts_only_deleters(tmp_path):
    """全实例各扫各的；全受保护的实例不算「有删除」。"""
    from infrastructure.scheduler.retention_gc import sweep_utterance_archives

    apps = tmp_path / "apps"
    for iid in ("i-a", "i-b"):
        base = _archive_base(tmp_path, iid)
        _labels(base, {} if iid == "i-a" else {"601": "me"})
        _wav(base, "601", age_days=5)
    instances, removed, _mb = sweep_utterance_archives(apps, retention_days_=1)
    assert (instances, removed) == (1, 1)
    assert not (apps / "i-a" / "data" / "perception" / "utterance_archive"
                / "audio" / "601.wav").exists()
    assert (apps / "i-b" / "data" / "perception" / "utterance_archive"
            / "audio" / "601.wav").exists()


# ── 3. runtime_log.db ─────────────────────────────────────────────────


def _mk_log_db(path: Path, *, page_size: int | None = None) -> None:
    from infrastructure.persistence.instance.runtime_log import (
        SCHEMA_INJECTION, SCHEMA_TURN, SCHEMA_WAKE,
    )

    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    if page_size:
        conn.execute(f"PRAGMA page_size={page_size}")
    conn.executescript("\n".join((SCHEMA_WAKE, SCHEMA_TURN, SCHEMA_INJECTION)))
    conn.commit()
    conn.close()


def _insert_wake(db: Path, n: int, *, started_at: float, seq_start: int = 1,
                 size: int = 0) -> None:
    conn = sqlite3.connect(str(db))
    conn.execute("PRAGMA journal_mode=WAL")
    for i in range(n):
        conn.execute(
            "INSERT INTO wake (instance_id, wake_seq, meta_json, started_at, ended_at) "
            "VALUES ('i', ?, '{}', ?, ?)",
            (seq_start + i, started_at, started_at + 60),
        )
        if size:
            conn.execute(
                "INSERT INTO turn (instance_id, wake_id, wake_seq, llm_call_seq, "
                "position_in_call, role, content, timestamp) "
                "VALUES ('i', ?, ?, 0, 0, 'assistant', ?, ?)",
                (seq_start + i, seq_start + i, "x" * size, started_at + 1),
            )
    conn.commit()
    conn.close()


def test_runtime_log_expired_rows_deleted_recent_kept(tmp_path):
    from infrastructure.scheduler.retention_gc import sweep_runtime_log_db

    db = tmp_path / "runtime_log.db"
    _mk_log_db(db)
    _insert_wake(db, 3, started_at=_age(30))
    _insert_wake(db, 2, started_at=_age(1), seq_start=4)
    res = sweep_runtime_log_db(db, retention_days_=7, now=NOW, wal_quiet_s=0)
    assert res["deleted"] == {"turn": 0, "injection": 0, "wake": 3}
    assert res["expired"] == {"turn": 0, "injection": 0, "wake": 3}
    conn = sqlite3.connect(str(db))
    assert conn.execute("SELECT COUNT(*) FROM wake").fetchone()[0] == 2
    conn.close()


def test_runtime_log_turn_and_injection_expire_by_own_column(tmp_path):
    """老 wake 的行删了；新 wake 的 turn / injection 即使 wake_seq 相同也留。"""
    from infrastructure.scheduler.retention_gc import sweep_runtime_log_db

    db = tmp_path / "runtime_log.db"
    _mk_log_db(db)
    _insert_wake(db, 2, started_at=_age(30), size=100)   # 老 wake + 老 turn
    _insert_wake(db, 2, started_at=_age(1), seq_start=3, size=100)
    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO injection (instance_id, wake_id, wake_seq, sys_tool, scope_id, "
        "content, injected_at) VALUES ('i', 1, 1, 'task_board', '*', 'old', ?)",
        (_age(30),))
    conn.execute(
        "INSERT INTO injection (instance_id, wake_id, wake_seq, sys_tool, scope_id, "
        "content, injected_at) VALUES ('i', 3, 3, 'task_board', '*', 'new', ?)",
        (_age(1),))
    conn.commit()
    conn.close()
    res = sweep_runtime_log_db(db, retention_days_=7, now=NOW, wal_quiet_s=0)
    assert res["deleted"] == {"turn": 2, "injection": 1, "wake": 2}
    conn = sqlite3.connect(str(db))
    assert conn.execute("SELECT COUNT(*) FROM turn").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM injection").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM wake").fetchone()[0] == 2
    conn.close()


def test_runtime_log_missing_table_is_tolerated(tmp_path):
    """没有 injection 表的旧布局也能清（只认存在的表）。"""
    from infrastructure.scheduler.retention_gc import sweep_runtime_log_db

    db = tmp_path / "runtime_log.db"
    conn = sqlite3.connect(str(db))
    conn.executescript(
        "CREATE TABLE wake (id INTEGER PRIMARY KEY AUTOINCREMENT, instance_id TEXT, "
        "wake_seq INTEGER, meta_json TEXT, started_at REAL, ended_at REAL);")
    conn.execute("INSERT INTO wake (started_at) VALUES (?)", (_age(30),))
    conn.execute("INSERT INTO wake (started_at) VALUES (?)", (_age(1),))
    conn.commit()
    conn.close()
    res = sweep_runtime_log_db(db, retention_days_=7, now=NOW, wal_quiet_s=0)
    assert res["deleted"].get("wake") == 1 and "injection" not in res["deleted"]


def test_runtime_log_file_really_shrinks_and_switches_to_incremental(tmp_path):
    """删行后文件真的变小：首轮整库 VACUUM 换 auto_vacuum=INCREMENTAL，
    下轮删行后走 incremental_vacuum 继续还页、不再整库重建。"""
    from infrastructure.scheduler.retention_gc import sweep_runtime_log_db

    db = tmp_path / "runtime_log.db"
    _mk_log_db(db, page_size=512)
    # 900 个老 wake，各带一条 2KB turn（512B 页 ≈ 5 页/行）：库体量堆到数千页
    _insert_wake(db, 900, started_at=_age(30), size=2048)
    _insert_wake(db, 2, started_at=_age(1), seq_start=901, size=2048)
    size_before = db.stat().st_size
    res = sweep_runtime_log_db(db, retention_days_=7, now=NOW, wal_quiet_s=0)
    assert res["shrink"].startswith("vacuum")
    assert db.stat().st_size < size_before / 2
    conn = sqlite3.connect(str(db))
    assert int(conn.execute("PRAGMA auto_vacuum").fetchone()[0]) == 2
    conn.close()
    # 下轮：再攒一批过期的，走增量回收
    _insert_wake(db, 300, started_at=_age(30), seq_start=1000, size=2048)
    res2 = sweep_runtime_log_db(db, retention_days_=7, now=NOW, wal_quiet_s=0)
    assert res2["shrink"].startswith("incremental")
    assert db.stat().st_size < size_before


def test_runtime_log_missing_db_is_noop(tmp_path):
    from infrastructure.scheduler.retention_gc import sweep_runtime_log_db

    res = sweep_runtime_log_db(tmp_path / "absent.db", now=NOW, wal_quiet_s=0)
    assert res["shrink"] == "skip(missing)" and not res["deleted"]


def test_runtime_log_busy_db_skips_this_round_without_error(tmp_path):
    """写方持锁：整库本轮跳过（不抛、不动行），下轮再试。"""
    from infrastructure.scheduler.retention_gc import sweep_runtime_logs

    db = tmp_path / "apps" / "i" / "data" / "runtime_log.db"
    _mk_log_db(db)
    _insert_wake(db, 2, started_at=_age(30))
    holder = sqlite3.connect(str(db), isolation_level=None)
    holder.execute("PRAGMA busy_timeout=1000")
    holder.execute("BEGIN IMMEDIATE")
    holder.execute("INSERT INTO wake (instance_id, wake_seq, meta_json, started_at) "
                   "VALUES ('i', 99, '{}', ?)", (_age(1),))
    try:
        cleaned, totals = sweep_runtime_logs(db.parents[2], retention_days_=7,
                                             now=NOW, wal_quiet_s=0)
        assert (cleaned, totals) == (0, {})   # 逐库吞异常，安静收场
        conn = sqlite3.connect(str(db))
        # 两行老的还在（没删成，下轮再试）；持锁方那行未提交，本连接看不见
        assert conn.execute("SELECT COUNT(*) FROM wake").fetchone()[0] == 2
        conn.close()
    finally:
        holder.execute("ROLLBACK")
        holder.close()


def _wal_size(db: Path) -> int:
    wal = Path(str(db) + "-wal")
    return wal.stat().st_size if wal.exists() else 0


def test_runtime_log_wal_file_reclaimed_after_full_vacuum(tmp_path):
    """首轮整库 VACUUM 会把整个库过一遍 -wal：收尾要把 -wal 写回并截到 0——
    不然主文件缩了多少、-wal 就押着多少，盘上等于没还。行一行不能丢。"""
    from infrastructure.scheduler.retention_gc import sweep_runtime_log_db

    db = tmp_path / "runtime_log.db"
    _mk_log_db(db)                               # 缺省 4096B 页
    # 两头都要厚：过期的要过千页才值得整库重建；留下的过一遍 -wal 才会超过「值得动它」的水位
    _insert_wake(db, 1500, started_at=_age(1), size=3000)
    _insert_wake(db, 1500, started_at=_age(30), seq_start=1501, size=3000)
    res = sweep_runtime_log_db(db, retention_days_=7, now=NOW, wal_quiet_s=0)
    assert res["shrink"].startswith("vacuum")
    assert res["wal"].startswith("done(before=") and res["wal"].endswith("after=0)")
    assert _wal_size(db) == 0                    # 最后一个连接关掉后文件可能直接不在
    conn = sqlite3.connect(str(db))
    assert conn.execute("SELECT COUNT(*) FROM wake").fetchone()[0] == 1500
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    conn.close()


def test_runtime_log_small_wal_left_alone(tmp_path):
    """-wal 停在水位以下（小库）就不动它：删行照做，收尾跳过。"""
    from infrastructure.scheduler.retention_gc import sweep_runtime_log_db

    db = tmp_path / "runtime_log.db"
    _mk_log_db(db, page_size=512)
    _insert_wake(db, 20, started_at=_age(30), size=2048)
    _insert_wake(db, 2, started_at=_age(1), seq_start=21, size=2048)
    res = sweep_runtime_log_db(db, retention_days_=7, now=NOW, wal_quiet_s=0)
    assert res["deleted"] == {"turn": 20, "injection": 0, "wake": 20}
    assert res["wal"] == "skip(wal_small)"       # 水位以下不值得动锁


def test_runtime_log_wal_untouched_while_db_is_being_written(tmp_path, monkeypatch):
    """库正在写：删行照做，整理和 -wal 整轮都不碰。"""
    from infrastructure.scheduler import retention_gc
    from infrastructure.scheduler.retention_gc import sweep_runtime_log_db

    monkeypatch.setattr(retention_gc, "_wal_quiet", lambda db_path, quiet_s: False)
    db = tmp_path / "runtime_log.db"
    _mk_log_db(db)
    _insert_wake(db, 1500, started_at=_age(30), size=3000)
    res = sweep_runtime_log_db(db, retention_days_=7, now=NOW, wal_quiet_s=0)
    assert res["deleted"] == {"turn": 1500, "injection": 0, "wake": 1500}
    assert res["shrink"] == "skip(wal_busy)" and res["wal"] == "skip(wal_busy)"


def test_runtime_log_wal_truncation_reports_busy_then_succeeds_next_round(tmp_path, monkeypatch):
    """别的连接挂着读事务：截断做不完就如实报 busy、不抛、文件原样留着；
    读的一撒手，下一轮（哪怕这轮没删行）就把它收回来。"""
    from infrastructure.scheduler import retention_gc
    from infrastructure.scheduler.retention_gc import sweep_runtime_log_db

    monkeypatch.setattr(retention_gc, "_BUSY_TIMEOUT_MS", 100)
    db = tmp_path / "apps" / "i" / "data" / "runtime_log.db"
    _mk_log_db(db)
    _insert_wake(db, 1500, started_at=_age(1), size=3000)
    _insert_wake(db, 1500, started_at=_age(30), seq_start=1501, size=3000)
    # 这个连接全程开着，照真机上引擎的常驻连接：连接都关光的话数据库会自己把
    # -wal 删掉，下一轮就没东西可收了
    reader = sqlite3.connect(str(db), isolation_level=None)
    reader.execute("PRAGMA journal_mode=WAL")
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM wake").fetchone()   # 钉住一份旧快照
    try:
        res = sweep_runtime_log_db(db, retention_days_=7, now=NOW, wal_quiet_s=0)
        assert res["deleted"] == {"turn": 1500, "injection": 0, "wake": 1500}
        assert res["wal"].startswith("busy(") and res["wal"].endswith(f"after={_wal_size(db)})")
        assert _wal_size(db) >= retention_gc._WAL_TRUNCATE_MIN_BYTES   # 没收成，原样留着
        reader.execute("ROLLBACK")                                    # 读的撒手，连接还在
        res2 = sweep_runtime_log_db(db, retention_days_=7, now=NOW, wal_quiet_s=0)
        assert not any(res2["deleted"].values())   # 这轮没行可删
        assert res2["wal"].startswith("done(") and res2["wal"].endswith("after=0)")   # 但 -wal 收回来了
        assert _wal_size(db) == 0
    finally:
        reader.close()
    conn = sqlite3.connect(str(db))
    assert conn.execute("SELECT COUNT(*) FROM wake").fetchone()[0] == 1500
    conn.close()


def test_wal_quiet_detection(tmp_path):
    from infrastructure.scheduler.retention_gc import _wal_quiet

    db = tmp_path / "x.db"
    assert _wal_quiet(db, 0.05) is True   # 没有 WAL：安静
    wal = Path(str(db) + "-wal")
    wal.write_bytes(b"")
    assert _wal_quiet(db, 0.05) is True   # WAL 在但没动：安静
    stop = threading.Event()

    def _writer():
        c = sqlite3.connect(str(db), isolation_level=None)
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("CREATE TABLE IF NOT EXISTS t (a)")
        while not stop.is_set():
            c.execute("INSERT INTO t VALUES (1)")
            time.sleep(0.01)
        c.close()

    th = threading.Thread(target=_writer, daemon=True)
    th.start()
    try:
        assert _wal_quiet(db, 0.3) is False   # 一直在写：不安静
    finally:
        stop.set()
        th.join(timeout=2)


def test_runtime_log_sweep_finds_both_layouts(tmp_path):
    from infrastructure.scheduler.retention_gc import sweep_runtime_logs

    apps = tmp_path / "apps"
    for rel in ("i-a/data", "i-def/services/svc-1/data"):
        db = apps / rel / "runtime_log.db"
        _mk_log_db(db)
        _insert_wake(db, 1, started_at=_age(30))
    cleaned, totals = sweep_runtime_logs(apps, retention_days_=7, now=NOW, wal_quiet_s=0)
    assert cleaned == 2
    assert totals == {"turn": 0, "injection": 0, "wake": 2}


# ── 旋钮与守护 ────────────────────────────────────────────────────────


def test_knobs_defaults_and_env(monkeypatch):
    from infrastructure.scheduler import retention_gc as rg

    for name in ("ASR_TAP_RETENTION_DAYS", "UTTERANCE_AUDIO_RETENTION_DAYS",
                 "RUNTIME_LOG_RETENTION_DAYS"):
        monkeypatch.delenv(name, raising=False)
    assert (rg.asr_tap_retention_days(), rg.utterance_audio_retention_days(),
            rg.runtime_log_retention_days()) == (2, 1, 7)
    monkeypatch.setenv("ASR_TAP_RETENTION_DAYS", "5")
    monkeypatch.setenv("UTTERANCE_AUDIO_RETENTION_DAYS", "3")
    monkeypatch.setenv("RUNTIME_LOG_RETENTION_DAYS", "14")
    assert (rg.asr_tap_retention_days(), rg.utterance_audio_retention_days(),
            rg.runtime_log_retention_days()) == (5, 3, 14)
    monkeypatch.setenv("ASR_TAP_RETENTION_DAYS", "0")
    monkeypatch.setenv("UTTERANCE_AUDIO_RETENTION_DAYS", "junk")
    monkeypatch.setenv("RUNTIME_LOG_RETENTION_DAYS", "-2")
    assert (rg.asr_tap_retention_days(), rg.utterance_audio_retention_days(),
            rg.runtime_log_retention_days()) == (1, 1, 1)


def test_daemon_thread_starts_and_stops(monkeypatch):
    """起停与家族一致；线程体不真扫（打桩），测试不碰仓库真实目录。"""
    from infrastructure.scheduler import retention_gc as rg

    ran = []
    monkeypatch.setattr(rg, "sweep_all", lambda *a, **k: ran.append(1))
    stop = threading.Event()
    t = rg.start_retention_gc_daemon(stop_event=stop, interval_s=3600, first_delay_s=0.2)
    assert t.daemon and t.is_alive()
    stop.set()
    t.join(timeout=2)
    assert not t.is_alive()
