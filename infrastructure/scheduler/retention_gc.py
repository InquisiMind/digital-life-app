"""存储保留期清扫守护（2026-12-24 zhp 逐条定死的三条线）。

盘点发现三处会无限长、且都不属于「必须留」的东西，zhp 当天定了处置：

  1. 识别前音频留底 var/run/voice/asr_tap/*.wav（口径在 perception.asr_tap
     .prune_expired）：排障用的旁路留底，**留 2 天**，过期删。
  2. 话语存档 apps/<实例>/data/perception/utterance_archive/audio/（口径在
     perception.utterance_archive.prune_archive_audio）：**人工标注过的音频
     永留**——说话人标注的参考样本就是回来读这些已标注行；其余音频
     **1 天后删**。文字/标注/成绩单（index.jsonl、labels.json、reports/）
     不删：对话记录本身是产品。
  3. 运行审计账 runtime_log.db（口径在本模块，event_gc 同款直连 SQL）：
     排查用的旁路账本，**只留 7 天**，过期行删；SQLite 删行不缩文件，
     顺带把删出来的空闲页还给盘（见 _maybe_shrink）。

硬边界（zhp 原话「肯定都必须要留着」）：state.db 的 messages、messages.db、
记忆库、sessions/*.json 一律不碰——本模块根本不 glob 它们。

形态与 dump_gc / event_gc / log_gc / attachment_gc 一家（daemon 线程、6h
一扫、首扫延迟 10 分钟避开启动高峰、逐项吞异常——清扫是维护任务，不干扰
主流程；删失败的留着下轮再试）。只挂 master 一处扫，不起第二份循环。

runtime_log.db 的整理对在线写入的考虑：
  - 删行走小块分批（每批独立提交），写方在批间照常插队；
  - 整库 VACUUM 只在「值得 + 盘有余量 + 库看起来安静」时做一次，目的只是把
    auto_vacuum 换成 INCREMENTAL——之后每轮走 incremental_vacuum（普通增量
    写事务），不再整库重建；
  - 「安静」= 主库旁的 -wal 文件在一个观察窗内大小/修改时间都没动。正在写
    的库一律跳过整理，下轮再试。
  - -wal 文件只长不缩（停在历史最高水位）：删行 / 整理腾出的页要等它的内容
    写回主文件、它自己被截断，才真的回到盘上。所以整理完顺手做一次
    wal_checkpoint(TRUNCATE)（见 _reclaim_wal）——首轮整库 VACUUM 会把整个库
    过一遍 -wal，不收这一步，主文件缩了多少、-wal 就押着多少。
"""

from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import threading
import time
from pathlib import Path

logger = logging.getLogger("scheduler.retention_gc")

_DEFAULT_INTERVAL_S = 6 * 3600   # 与 dump_gc / event_gc / attachment_gc 同节奏
_DEFAULT_FIRST_DELAY_S = 600.0   # 首扫延迟 10 分钟，避开启动高峰

# ── 旋钮（缺省 = 2026-12-24 zhp 定的数）───────────────────────────────

_DEFAULT_ASR_TAP_DAYS = 2        # 「音频其实没必要 7 天，两天左右」
_DEFAULT_UTTERANCE_DAYS = 1      # 「其余的录音……一天删掉都可以」
_DEFAULT_LOG_DAYS = 7            # 「运行审计 30 天也没必要，7 天就够了」


def _days_from_env(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        return default


def asr_tap_retention_days() -> int:
    """留底保留天数：env ASR_TAP_RETENTION_DAYS（天，≥1），缺省 2。"""
    return _days_from_env("ASR_TAP_RETENTION_DAYS", _DEFAULT_ASR_TAP_DAYS)


def utterance_audio_retention_days() -> int:
    """存档未标注音频保留天数：env UTTERANCE_AUDIO_RETENTION_DAYS（天，≥1），缺省 1。"""
    return _days_from_env("UTTERANCE_AUDIO_RETENTION_DAYS", _DEFAULT_UTTERANCE_DAYS)


def runtime_log_retention_days() -> int:
    """运行审计保留天数：env RUNTIME_LOG_RETENTION_DAYS（天，≥1），缺省 7。"""
    return _days_from_env("RUNTIME_LOG_RETENTION_DAYS", _DEFAULT_LOG_DAYS)


# ── 1. 识别前音频留底 ─────────────────────────────────────────────────


def sweep_asr_tap(root: Path | None = None, *,
                  retention_days_: int | None = None) -> tuple[int, float]:
    """清一轮留底目录，返回 (删除份数, 释放 MB)。口径全在 asr_tap.prune_expired。"""
    from infrastructure.perception.asr_tap import prune_expired, tap_dir

    days = asr_tap_retention_days() if retention_days_ is None else max(1, retention_days_)
    directory = tap_dir() if root is None else (Path(root) / "var" / "run" / "voice" / "asr_tap")
    try:
        removed, freed_bytes = prune_expired(directory, max_age_s=days * 86400)
    except Exception:
        logger.warning("asr tap sweep failed dir=%s", directory, exc_info=True)
        return 0, 0.0
    if removed:
        logger.info("asr tap sweep: removed=%d freed=%.1fMB retention=%dd dir=%s",
                    removed, freed_bytes / 1e6, days, directory)
    return removed, freed_bytes / 1e6


# ── 2. 话语存档（只清未标注音频）──────────────────────────────────────


def sweep_utterance_archives(apps_root: Path, *,
                             retention_days_: int | None = None) -> tuple[int, int, int]:
    """全实例扫一轮存档音频，返回 (有删除的实例数, 删除份数, 释放 MB)。

    话语存档只由 media_dir（顶层布局 apps/<id>/data）落盘，服务型布局不存在
    这个目录，只认顶层的 audio/，不去别处找（宁可少清，不动拿不准的路径）。
    """
    from infrastructure.perception.utterance_archive import prune_archive_audio

    days = (utterance_audio_retention_days() if retention_days_ is None
            else max(1, retention_days_))
    instances = removed = skipped = 0
    freed = 0.0
    try:
        audio_dirs = sorted(Path(apps_root).glob(
            "*/data/perception/utterance_archive/audio"))
    except OSError:
        return 0, 0, 0.0
    for audio in audio_dirs:
        try:
            res = prune_archive_audio(audio.parent, max_age_s=days * 86400)
        except Exception:
            logger.warning("utterance prune failed: %s", audio.parent, exc_info=True)
            skipped += 1
            continue
        if res is None:
            skipped += 1   # labels 读不了等「宁可不删」的情形
            continue
        n, freed_bytes, _kept = res
        if n:
            instances += 1
            removed += n
            freed += freed_bytes / 1e6
            logger.info("utterance sweep: base=%s removed=%d freed=%.1fMB retention=%dd",
                        audio.parent, n, freed_bytes / 1e6, days)
    if removed or skipped:
        logger.info("utterance sweep total: instances=%d removed=%d skipped=%d freed=%.1fMB",
                    instances, removed, skipped, freed)
    return instances, removed, freed


# ── 3. 运行审计 runtime_log.db ────────────────────────────────────────

# (表, 该行自己的写时间列)。列名定死在 schema（persistence/instance/runtime_log.py），
# 这里照 event_gc 的先例把 SQL 放在守护侧；时间列的选择理由：它们是「这行审计
# 记的是什么时刻」的语义字段（排查时间轴就用它们），不是 rowid 那种只看插入
# 顺序的代理。NULL/0 的脏行落不进 < cutoff 的条件——宁可多留，不误删。
_LOG_TABLES: tuple[tuple[str, str], ...] = (
    ("turn", "timestamp"),
    ("injection", "injected_at"),
    ("wake", "started_at"),
)

_CHUNK_ROWS = 5000        # 每批删这么多、批间独立提交，写方在批间插队
_MAX_ROWS_PER_SWEEP = 400_000   # 单库单轮上限（首轮 49 天也就十几万行，一轮收完）
_VACUUM_MIN_FREE_PAGES = 1000   # 少于这个不值得动锁
_VACUUM_MIN_FREE_RATIO = 0.05   # 空闲页占比不到 5% 也不值得
_VACUUM_PAGE_BUDGET = 20_000    # incremental_vacuum 每轮最多还这么多页（~80MB）
_WAL_QUIET_S = 2.5              # 「库安静」的观察窗
_BUSY_TIMEOUT_MS = 2000         # 等锁的上限；耗尽就下轮再来，不跟写方耗
_WAL_TRUNCATE_MIN_BYTES = 4 * 1024 * 1024   # -wal 停在这个水位以下不值得动它


def _wal_quiet(db_path: Path, quiet_s: float) -> bool:
    """主库旁的 -wal 在观察窗内没动 = 看起来安静（实例正在写就返回 False）。

    读不加 WAL；自己这条连接建库时补出的空 -wal 大小/时间都不变，不影响判断。
    """
    wal = Path(str(db_path) + "-wal")
    try:
        st = wal.stat()
        before = (st.st_size, st.st_mtime_ns)
    except OSError:
        return True   # 没有 WAL：近期没人写（或已 checkpoint 干净）
    if quiet_s > 0:
        time.sleep(quiet_s)
    try:
        st = wal.stat()
        return (st.st_size, st.st_mtime_ns) == before
    except OSError:
        return True   # 检查间隙 WAL 被回收：更安静


def _count_expired(conn: sqlite3.Connection, tables: set[str], cutoff: float) -> dict[str, int]:
    out: dict[str, int] = {}
    for name, col in _LOG_TABLES:
        if name not in tables:
            continue
        out[name] = int(conn.execute(
            f"SELECT COUNT(*) FROM {name} WHERE {col} < ?", (cutoff,)
        ).fetchone()[0] or 0)
    return out


def _open_runtime_log(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=_BUSY_TIMEOUT_MS / 1000, isolation_level=None)
    conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
    return conn


def _purge_expired_rows(conn: sqlite3.Connection, tables: set[str],
                        cutoff: float) -> dict[str, int]:
    """分批删过期行（每批独立提交），返回各表删除数。任何一批失败就停在这批
    （删掉的已提交，剩下的下轮再试），异常往上抛给逐库吞异常。"""
    done: dict[str, int] = {}
    for name, col in _LOG_TABLES:
        if name not in tables:
            continue
        total = 0
        while total < _MAX_ROWS_PER_SWEEP:
            cur = conn.execute(
                f"DELETE FROM {name} WHERE rowid IN "
                f"(SELECT rowid FROM {name} WHERE {col} < ? LIMIT ?)",
                (cutoff, _CHUNK_ROWS),
            )
            n = cur.rowcount or 0
            total += n
            if n < _CHUNK_ROWS:
                break
        done[name] = total
    return done


def _maybe_shrink(db_path: Path, conn: sqlite3.Connection, *, quiet: bool) -> str:
    """把删行腾出的空闲页还给盘，返回动作说明（进日志）。

    路线：auto_vacuum 已是 INCREMENTAL → incremental_vacuum（普通增量写事务，
    页数有预算，不长时间占锁）；否则只有一次机会要整库 VACUUM（换模式必须
    VACUUM 一次）——它要独占写、重建整库，只在「值得 + 盘有余量 + 库安静」
    时做，失败/不安静都跳过，下轮再试。库不安静（quiet=False）时连增量
    路线也不走——正在写的库整轮不动整理，删行不受影响。
    """
    if not quiet:
        return "skip(wal_busy)"
    mode = int(conn.execute("PRAGMA auto_vacuum").fetchone()[0] or 0)
    free = int(conn.execute("PRAGMA freelist_count").fetchone()[0] or 0)
    if free < _VACUUM_MIN_FREE_PAGES:
        return f"skip(free_pages={free})"
    if mode == 2:
        conn.execute(f"PRAGMA incremental_vacuum({_VACUUM_PAGE_BUDGET})")
        left = int(conn.execute("PRAGMA freelist_count").fetchone()[0] or 0)
        return f"incremental(freed={free - left}pages, left={left})"
    pages = int(conn.execute("PRAGMA page_count").fetchone()[0] or 0)
    if not (free >= _VACUUM_MIN_FREE_RATIO * pages):
        return f"skip(free_ratio={free / max(pages, 1):.2f})"
    size = db_path.stat().st_size
    disk = shutil.disk_usage(str(db_path.parent))
    if disk.free < size * 1.2 + 100 * 1e6:
        return "skip(disk_headroom)"
    conn.execute("PRAGMA auto_vacuum=INCREMENTAL")   # VACUUM 落盘后才生效
    conn.execute("VACUUM")
    return f"vacuum(before={size}, after={db_path.stat().st_size})"


def _reclaim_wal(db_path: Path, conn: sqlite3.Connection) -> str:
    """把主库旁 -wal 文件占着的盘还回去，返回动作说明（进日志）。

    -wal 文件默认只长不缩：里面的内容写回主文件（checkpoint）之后文件本身还停在
    历史最高水位。这里做 wal_checkpoint(TRUNCATE)——先把还没写回的帧写回主
    文件，再把 -wal 截到 0。只动库安静时（调用方保证）；有别的连接还挂着读
    事务时它做不完，返回 busy（不抛），文件原样留着下轮再试。
    """
    wal = Path(str(db_path) + "-wal")
    try:
        before = wal.stat().st_size
    except OSError:
        return "skip(wal_absent)"
    if before < _WAL_TRUNCATE_MIN_BYTES:
        return "skip(wal_small)"
    busy = int(conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] or 0)
    try:
        after = wal.stat().st_size
    except OSError:
        after = 0
    return f"{'busy' if busy else 'done'}(before={before}, after={after})"


def sweep_runtime_log_db(db_path: Path, *, retention_days_: int | None = None,
                         now: float | None = None,
                         wal_quiet_s: float = _WAL_QUIET_S) -> dict:
    """单库清一轮：删过期行 + 还空闲页 + 收 -wal 文件。返回计数摘要（给测试/预演用）。

    打开失败 / 库被锁（busy_timeout 耗尽）→ 抛给逐库吞异常；删行已提交的
    部分不回滚（本来就是该删的），整理留给下轮。
    """
    days = runtime_log_retention_days() if retention_days_ is None else max(1, retention_days_)
    now_ts = time.time() if now is None else now
    cutoff = now_ts - days * 86400
    if not db_path.exists():
        return {"db": str(db_path), "deleted": {}, "shrink": "skip(missing)"}
    quiet = _wal_quiet(db_path, wal_quiet_s)   # 在删行之前看：自己的删行也会长 WAL
    out: dict = {"db": str(db_path), "deleted": {}, "shrink": ""}
    conn = _open_runtime_log(db_path)
    try:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
        present = {n for n, _c in _LOG_TABLES} & tables
        if not present:
            out["shrink"] = "skip(no_audit_tables)"
            return out
        out["expired"] = _count_expired(conn, tables, cutoff)
        out["deleted"] = _purge_expired_rows(conn, tables, cutoff)
        # 整理只在库看起来安静时动手（busy 的库整轮跳过整理，删行照做，
        # 下轮再试）；被写方抢先（OperationalError）同样下轮再试。
        try:
            out["shrink"] = _maybe_shrink(db_path, conn, quiet=quiet)
        except sqlite3.OperationalError as exc:
            out["shrink"] = f"skip({type(exc).__name__})"
            quiet = False          # 写方抢了锁：这轮连它的 -wal 也不碰
        try:
            out["wal"] = _reclaim_wal(db_path, conn) if quiet else "skip(wal_busy)"
        except sqlite3.OperationalError as exc:
            out["wal"] = f"skip({type(exc).__name__})"
        return out
    finally:
        conn.close()


def sweep_runtime_logs(apps_root: Path, *, retention_days_: int | None = None,
                       now: float | None = None,
                       wal_quiet_s: float = _WAL_QUIET_S) -> tuple[int, dict[str, int]]:
    """全实例扫一轮 runtime_log.db，返回 (清理的库数, 各表删除总数)。

    apps/<id>/data 与 apps/<def>/services/<sid>/data 两代布局都认（与
    event_gc 的发现同构）。异常逐库吞掉。
    """
    root = Path(apps_root)
    days = (runtime_log_retention_days() if retention_days_ is None
            else max(1, retention_days_))
    dbs: list[Path] = []
    dbs.extend(root.glob("*/data/runtime_log.db"))
    dbs.extend(root.glob("*/services/*/data/runtime_log.db"))
    cleaned, totals = 0, {}
    for db in sorted(set(dbs)):
        try:
            res = sweep_runtime_log_db(db, retention_days_=retention_days_,
                                       now=now, wal_quiet_s=wal_quiet_s)
        except Exception:
            logger.warning("runtime log sweep failed db=%s", db, exc_info=True)
            continue
        removed = res.get("deleted") or {}
        if any(removed.values()):
            cleaned += 1
            for name, n in removed.items():
                totals[name] = totals.get(name, 0) + n
        # 没删行但动了 -wal（收成了或没收成）也留一行账——不然盘上少了 / 没少都没处查
        if any(removed.values()) or str(res.get("wal", "")).startswith(("done", "busy")):
            logger.info("runtime log sweep: db=%s removed=%s shrink=%s wal=%s retention=%dd",
                        db, removed, res.get("shrink", ""), res.get("wal", "-"), days)
    if totals:
        logger.info("runtime log sweep total: dbs=%d removed=%s", cleaned, totals)
    return cleaned, totals


# ── 守护 ──────────────────────────────────────────────────────────────


def sweep_all(root: Path | None = None) -> None:
    """三条保留期各扫一轮，逐条吞异常（一条失败不拖累另两条）。"""
    from infrastructure.config import get_project_root

    base = Path(get_project_root()) if root is None else Path(root)
    try:
        sweep_asr_tap(base)
    except Exception:
        logger.warning("asr tap sweep failed", exc_info=True)
    try:
        sweep_utterance_archives(base / "apps")
    except Exception:
        logger.warning("utterance sweep failed", exc_info=True)
    try:
        sweep_runtime_logs(base / "apps")
    except Exception:
        logger.warning("runtime log sweep failed", exc_info=True)


def start_retention_gc_daemon(
    stop_event: threading.Event | None = None,
    interval_s: int = _DEFAULT_INTERVAL_S,
    first_delay_s: float = _DEFAULT_FIRST_DELAY_S,
) -> threading.Thread:
    """启动保留期清扫 daemon（daemon 线程，随主进程退出）。

    只挂 master：留底目录与 apps 树都在数据根下，一处扫全部。
    """

    def _loop() -> None:
        ev = stop_event or threading.Event()
        if ev.wait(timeout=first_delay_s):
            return
        while True:
            try:
                sweep_all()
            except Exception:
                logger.warning("retention sweep failed", exc_info=True)
            if ev.wait(timeout=interval_s):
                return

    t = threading.Thread(target=_loop, name="retention-gc", daemon=True)
    t.start()
    logger.info("Retention GC daemon started: interval=%ds "
                "(asr_tap=%dd utterance_audio=%dd runtime_log=%dd)",
                interval_s, asr_tap_retention_days(),
                utterance_audio_retention_days(), runtime_log_retention_days())
    return t
