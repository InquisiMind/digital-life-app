"""conversation_log → messages.db 一次性回填（通道账本归一，2026-12-08 zhp 拍板）。

双账本时代（ingest 签收台 + state.db 对话正账）的存量对话行搬进统一账本：

- 幂等：每行 source='chlog'、msg_ref=f'cl_{旧id}'——UNIQUE(source,msg_ref)
  命中即跳过，重跑/中断重跑零重复。
- 配对去重：飞书群发/广播接收/语音入站/飞书 ingress 等旧双写路径在
  messages.db 已有同内容行 → 按 chat_id+direction+text+ts±2s 命中跳过，
  避免同一句话在统一账本里出现两行。
- marker：messages.db `_ledger_meta` 表记完成态；进程内再加速记（每实例
  每进程只查一次 marker）。

放独立文件的原因：test_messages_idempotent_gate 用 inspect 锁死
__init__.py 源码禁裸 sqlite3.connect——读旧 state.db 必须裸连。
"""

from __future__ import annotations

import json
import logging
import sqlite3

logger = logging.getLogger(__name__)

_MARKER_KEY = "conversation_log_imported"

# 进程内加速记：db 路径 → 已确认无需再查 marker（本进程生命周期内）
_DONE_PATHS: set[str] = set()
# 进行中防护：回填内部经 record_message 会再进 _ensure_schema → 本函数，
# 无此防会重入
_IN_PROGRESS: set[str] = set()


def maybe_migrate_conversation_log(instance_id: str | None = None) -> bool:
    """懒触发回填（幂等、廉价）。Returns: 本次是否执行了迁移。"""
    from domain.messages import _connect, _ensure_schema, messages_db_path

    p = messages_db_path(instance_id)
    key = str(p)
    if key in _DONE_PATHS or key in _IN_PROGRESS:
        return False
    conn = _connect(p)
    try:
        row = conn.execute(
            "SELECT value FROM _ledger_meta WHERE key=?", (_MARKER_KEY,)
        ).fetchone()
    except sqlite3.OperationalError:
        row = None  # 表还没建（_ensure_schema 首跑中）→ 视为未迁移
    finally:
        conn.close()
    if row and row[0] == "done":
        _DONE_PATHS.add(key)
        return False
    # value='running' = 上次中断未完成 → 照常重跑（UNIQUE(source,msg_ref) 幂等兜底）
    _IN_PROGRESS.add(key)
    _ensure_schema(instance_id)  # 确保表+marker 表在（在防护内调用防重入）
    try:
        stats = migrate_conversation_log(instance_id=instance_id)
    finally:
        _IN_PROGRESS.discard(key)
    _DONE_PATHS.add(key)
    if stats.get("imported") or stats.get("skipped_paired") or stats.get("skipped_dup"):
        logger.info(
            "conversation_log backfill done: imported=%(imported)s "
            "paired=%(skipped_paired)s dup=%(skipped_dup)s",
            stats,
        )
    return True


def migrate_conversation_log(instance_id: str | None = None) -> dict[str, int]:
    """执行一次回填。Returns: {imported, skipped_dup, skipped_paired, total}。

    幂等可重入：中断/异常后 marker 不落，下次触达重跑——已导入行被
    UNIQUE(source,msg_ref) 挡住，不会重复。
    """
    from domain.lifecycle.clock import parse_iso
    from infrastructure.config import get_instance_state_db_path

    from domain.messages import (
        _connect,
        _ensure_schema,
        messages_db_path,
        record_message,
    )

    stats = {"imported": 0, "skipped_dup": 0, "skipped_paired": 0, "total": 0}
    new_path = messages_db_path(instance_id)
    # 重入防护提前到一切之前：本函数内部任何 record_message/_ensure_schema
    # 都会触发懒迁移钩子 → maybe → 本函数。无此防，内层递归会把活干完并落
    # done marker，外层撞 done 早退返回空账（stats 被吞）。
    key = str(new_path)
    _IN_PROGRESS.add(key)
    try:
        return _migrate_locked(instance_id, new_path, stats)
    finally:
        _IN_PROGRESS.discard(key)


def _migrate_locked(instance_id: str | None, new_path, stats: dict[str, int]) -> dict[str, int]:
    """migrate_conversation_log 的主体（调用方已持 _IN_PROGRESS 防护）。"""
    from domain.lifecycle.clock import parse_iso
    from infrastructure.config import get_instance_state_db_path

    from domain.messages import (
        _connect,
        _ensure_schema,
        record_message,
    )

    _ensure_schema(instance_id)  # marker 表保证在（布局闸/占 marker 都要写它）
    try:
        old_path = get_instance_state_db_path()
    except Exception:
        return stats
    # 布局闸：旧账与新账必须同目录（apps/<iid>/data/ 的兄弟文件）。不一致
    # =测试重定向布局（_INSTANCE_DATA_PATH_OVERRIDE 等）——那种布局没有
    # 旧账可搬，绝不许把 ContextVar 解析到的真实机器库捞进来（测试污染/
    # 真实库误读双防线）
    try:
        if old_path.resolve().parent != new_path.resolve().parent:
            conn = _connect(new_path)
            try:
                conn.execute(
                    "INSERT OR REPLACE INTO _ledger_meta (key, value) VALUES (?, 'done')",
                    (_MARKER_KEY,),
                )
                conn.commit()
            finally:
                conn.close()
            return stats
    except Exception:
        return stats
    old = sqlite3.connect(f"file:{old_path}?mode=ro", uri=True)
    old.row_factory = sqlite3.Row
    try:
        try:
            rows = old.execute(
                "SELECT id, platform, conversation_id, chat_type, direction, text,"
                " sender_name, created_at, meta_json, attachments_json, format"
                " FROM conversation_log ORDER BY id ASC"
            ).fetchall()
        except sqlite3.OperationalError:
            rows = []  # 旧表不存在（新装机）→ 直接落 marker
    finally:
        old.close()

    conn = _connect(new_path)
    try:
        # 并发防护：先占 marker（running），完成才改写成 done
        conn.execute(
            "INSERT OR IGNORE INTO _ledger_meta (key, value) VALUES (?, 'running')",
            (_MARKER_KEY,),
        )
        conn.commit()
        marker = conn.execute(
            "SELECT value FROM _ledger_meta WHERE key=?", (_MARKER_KEY,)
        ).fetchone()
        if marker and marker[0] == "done":
            return stats

        for r in rows:
            stats["total"] += 1
            text = (r["text"] or "").strip()
            chat = (r["conversation_id"] or "").strip()
            direction = r["direction"] or "in"
            if not chat or not text:
                stats["skipped_dup"] += 1
                continue
            created = r["created_at"] or ""
            # 配对去重：旧双写路径的同内容 messages 行（±2s 窗口，解析失败
            # 退化为精确串比较）
            if _has_paired_row(conn, chat, direction, text, created, parse_iso):
                stats["skipped_paired"] += 1
                continue
            atts: list | None = None
            try:
                parsed = json.loads(r["attachments_json"] or "[]")
                if isinstance(parsed, list) and parsed:
                    atts = parsed
            except Exception:
                atts = None
            _, inserted = record_message(
                direction=direction,
                source="chlog",
                chat_id=chat,
                text=text,
                sender_name=r["sender_name"] or "",
                sender_role="self" if direction == "out" else "human",
                msg_ref=f"cl_{r['id']}",
                platform=r["platform"] or "",
                chat_type=r["chat_type"] or "",
                meta_json=r["meta_json"] or "",
                format=r["format"] or "",
                attachments=atts,
                instance_id=instance_id,
                ts=created,  # 原账时序是事实：搬运不得盖迁移时刻（历史行的
                             # ts 失真会让读投影把几年历史叠到同一天）
            )
            # 三态契约：inserted=False = 重入/并发已导入同一 cl_ ref → 计 skip
            if inserted:
                stats["imported"] += 1
            else:
                stats["skipped_dup"] += 1

        # 存量 messages 行的 platform 回填（写入口历史上没带 platform 的行，
        # 从 chat_id 家族可确定性推导的三族；推导不了的留空=中性）
        for like, plat in (
            ("customer:%_voice", "voice"),
            ("app:group:%", "app"),
            ("%@im.wechat", "wechat"),
        ):
            conn.execute(
                "UPDATE messages SET platform=? WHERE platform='' AND chat_id LIKE ?",
                (plat, like),
            )
        conn.execute(
            "INSERT OR REPLACE INTO _ledger_meta (key, value) VALUES (?, 'done')",
            (_MARKER_KEY,),
        )
        conn.commit()
    except Exception:
        logger.warning("conversation_log backfill failed (will retry next touch)",
                       exc_info=True)
        try:
            conn.rollback()
        except Exception:
            pass
    finally:
        conn.close()
    return stats


def _has_paired_row(conn, chat: str, direction: str, text: str,
                    created: str, parse_iso) -> bool:
    """统一账本里是否已有同内容行（旧双写路径的另一半）。"""
    lo = hi = created
    try:
        ts = parse_iso(created).timestamp()
        lo = _iso_at(ts - 2.0)
        hi = _iso_at(ts + 2.0)
        row = conn.execute(
            "SELECT 1 FROM messages WHERE chat_id=? AND direction=? AND text=?"
            " AND ts BETWEEN ? AND ? LIMIT 1",
            (chat, direction, text, lo, hi),
        ).fetchone()
        if row:
            return True
        # ±2s 串比较对毫秒精度边界足够；解析失败再退精确匹配
        row = conn.execute(
            "SELECT 1 FROM messages WHERE chat_id=? AND direction=? AND text=?"
            " AND ts=? LIMIT 1",
            (chat, direction, text, created),
        ).fetchone()
        return bool(row)
    except Exception:
        return False


def _iso_at(epoch: float) -> str:
    from datetime import datetime

    from domain.lifecycle.clock import LOCAL

    return datetime.fromtimestamp(epoch, LOCAL).isoformat(timespec="milliseconds")
