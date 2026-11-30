"""P2 — 词法检索路 (FTS5 + BM25)，作为向量路的离线兜底。

设计见 specs/002-unified-memory/contracts/contracts.md §3 FTS5 schema、research.md R-04。

要点:
- FTS5 虚拟表挂到既有 `chunks` 表(content='chunks')，触发器同步
- 索引用 FTS5 内置 `trigram` 分词器，查询侧发同样的三字片段 + 拉丁词
  (2026-11-26 修正；见 tokenize_for_fts)
- 编译时若未 ENABLE_FTS5，模块降级为 no-op，但保留接口
- 永远不抛——失败由 unified_recall facade 捕获降级(检索非阻断点 FR-001)

2026-11-26 活库实测——此前索引用默认 `unicode61`（整段中文一个词），查询侧
却发双字 bigram：一条切片用自己的中文双字词去找自己，只有 0.3% 找得到。
即词法路对中文从未真正工作过，两路召回实际只有向量一路。换 trigram 后同一
实验为 99.5%，现有 BM25≥3 门槛对相关/其他命中的区分度不变（92% vs 48% 过线）。
"""

from __future__ import annotations

import logging
import re
import sqlite3
import threading
from typing import Any

from domain.memory.memory.recall.vector import _get_db, _get_db_path

logger = logging.getLogger("domain.memory.recall.unified.fts")

_FTS5_AVAILABLE: bool | None = None  # lazy 探测，缓存结果


def _detect_fts5() -> bool:
    """探测本环境 sqlite3 是否编入 FTS5。结果缓存。"""
    global _FTS5_AVAILABLE
    if _FTS5_AVAILABLE is None:
        try:
            conn = sqlite3.connect(":memory:")
            conn.execute("CREATE VIRTUAL TABLE probe USING fts5(content)")
            conn.close()
            _FTS5_AVAILABLE = True
        except Exception as e:
            logger.warning(
                "FTS5 not available in this SQLite build; "
                "lexical route will be a no-op. cause=%s", e
            )
            _FTS5_AVAILABLE = False
    return _FTS5_AVAILABLE


# ───────────────────── 分词 ─────────────────────

# 索引侧：FTS5 内置 trigram 分词器——每个连续的 3 个 unicode 字符一个 token，
# 天然支持中文子串匹配（unicode61 把整段中文当一个词，双字/三字查询永远命不中）。
_FTS_TOKENIZE = "trigram"
_CJK_RUN = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]+")
_LATIN_WORD = re.compile(r"[A-Za-z0-9_]+")
_TRIGRAM = 3


def tokenize_for_fts(text: str) -> str:
    """把 text 转成 FTS5 MATCH query 字符串（与索引侧 trigram 分词器对齐）。

    - 连续 CJK 段切成三字片段——片段必须在原文里连续，索引里的 token 才对得上
    - 拉丁/数字词整词下发（trigram 下即子串命中）
    - 片段/词之间以 OR 连接（MATCH 多 token 默认 AND；这里要"任一命中"语义）

    已知边界（trigram 分词器固有）：纯双字中文词（如"交付"）和不足 3 个字符的
    英文词不成片段，词法路不出结果，由向量路负责。
    """
    if not text:
        return ""
    tokens: list[str] = []

    for run in _CJK_RUN.findall(text):
        for i in range(len(run) - _TRIGRAM + 1):
            tokens.append(run[i:i + _TRIGRAM])

    tokens.extend(m.lower() for m in _LATIN_WORD.findall(text))

    if not tokens:
        return ""
    # 去重保序：长查询里同一片段反复出现只会白白放大 MATCH 表达式
    seen: set[str] = set()
    safe: list[str] = []
    for t in tokens:
        if t and t not in seen:
            seen.add(t)
            safe.append(t)
    return " OR ".join(safe)


# ───────────────────── Schema 与触发器 ─────────────────────

_FTS_TABLE_SQL = (
    "CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts\n"
    "    USING fts5(text, source UNINDEXED, content='chunks', content_rowid='id',\n"
    f"              tokenize='{_FTS_TOKENIZE}');"
)
_FTS_TRIGGERS_SQL = """
-- 保持 FTS 与 chunks 行同步
CREATE TRIGGER IF NOT EXISTS chunks_fts_ai AFTER INSERT ON chunks BEGIN
    INSERT INTO chunks_fts(rowid, text, source)
    VALUES (new.id, new.text, new.source);
END;
CREATE TRIGGER IF NOT EXISTS chunks_fts_ad AFTER DELETE ON chunks BEGIN
    INSERT INTO chunks_fts(chunks_fts, rowid, text, source)
    VALUES ('delete', old.id, old.text, old.source);
END;
CREATE TRIGGER IF NOT EXISTS chunks_fts_au AFTER UPDATE ON chunks BEGIN
    INSERT INTO chunks_fts(chunks_fts, rowid, text, source)
    VALUES ('delete', old.id, old.text, old.source);
    INSERT INTO chunks_fts(rowid, text, source)
    VALUES (new.id, new.text, new.source);
END;
"""
# 建表/迁移串行化：_get_db() 每条连接都会过这里，不能两条连接同时重建索引。
_SCHEMA_LOCK = threading.Lock()
# 本进程是否已确认 trigram 不可用（老 SQLite）：是则不再反复尝试迁移。
_TRIGRAM_UNSUPPORTED = False


def _index_tokenizer(db: Any) -> str | None:
    """已建索引声明的分词器；索引表不存在返回 None。"""
    row = db.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='chunks_fts'"
    ).fetchone()
    if not row or not row[0]:
        return None
    m = re.search(r"tokenize\s*=\s*'([^']+)'", str(row[0]), re.IGNORECASE)
    return m.group(1) if m else "unicode61"


def _table_sql() -> str:
    """建表语句：trigram 不可用的老 SQLite 退回默认分词器（中文召回差，但不至于没有词法路）。"""
    if _TRIGRAM_UNSUPPORTED:
        return (
            "CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts\n"
            "    USING fts5(text, source UNINDEXED, content='chunks', content_rowid='id');"
        )
    return _FTS_TABLE_SQL


def _has_rows(db: Any, table: str) -> bool:
    try:
        row = db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()  # table 名是本模块常量
        return row is not None
    except Exception:
        return False


def ensure_fts5_schema(db: Any | None = None) -> bool:
    """幂等建 chunks_fts 虚拟表 + 同步触发器；发现旧分词器的索引则一次性迁移重建。

    幂等:多次调用安全。SQLite IF NOT EXISTS + DROP TRIGGER IF EXISTS。
    返回 True 表示建好/已存在;False 表示 FTS5 不可用,facade 会跳过这一路。
    """
    global _TRIGRAM_UNSUPPORTED
    if not _detect_fts5():
        return False

    own_conn = db is None
    if own_conn:
        db = _get_db()
    try:
        with _SCHEMA_LOCK:
            tokenizer = _index_tokenizer(db)
            if tokenizer is not None and tokenizer != _FTS_TOKENIZE and not _TRIGRAM_UNSUPPORTED:
                # 旧索引（默认 unicode61，中文不可检索）→ trigram：删表重建 + 全量回填。
                db.executescript(
                    "DROP TRIGGER IF EXISTS chunks_fts_ai;\n"
                    "DROP TRIGGER IF EXISTS chunks_fts_ad;\n"
                    "DROP TRIGGER IF EXISTS chunks_fts_au;\n"
                    "DROP TABLE IF EXISTS chunks_fts;\n"
                    + _FTS_TABLE_SQL + _FTS_TRIGGERS_SQL
                )
                # 'rebuild' 令 FTS5 按新分词器重读 content 表
                db.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('rebuild')")
                db.commit()
                logger.info(
                    "chunks_fts migrated: tokenize %s → %s, index rebuilt", tokenizer, _FTS_TOKENIZE
                )
            else:
                db.executescript(_table_sql() + _FTS_TRIGGERS_SQL)
                # 触发器只管之后的新行：首次建表时库里已有切片 → 回填一次
                if tokenizer is None and _has_rows(db, "chunks") and not _has_rows(db, "chunks_fts"):
                    db.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('rebuild')")
                db.commit()
            return True
    except Exception as e:
        if "no such tokenizer" in str(e).lower():
            _TRIGRAM_UNSUPPORTED = True
            logger.warning(
                "trigram tokenizer unavailable in this SQLite build; "
                "lexical route falls back to the default tokenizer (Chinese recall will be poor). cause=%s",
                e,
            )
        else:
            logger.warning("ensure_fts5_schema failed (will degrade lexical route): %s", e)
        return False
    finally:
        if own_conn:
            db.close()


def rebuild_fts_index() -> int:
    """全量重建 FTS 索引(vacuum + 显式回填)。
    用于初次启用时或发现不一致时一次性修复。
    """
    if not _detect_fts5():
        return 0
    if not ensure_fts5_schema():
        return 0
    db = _get_db()
    try:
        # 'rebuild' 命令令 FTS5 重新读 content 表
        db.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('rebuild')")
        db.commit()
        # 统计回填了多少行
        count = db.execute("SELECT COUNT(*) FROM chunks_fts").fetchone()[0]
        logger.info("FTS rebuilt, indexed %d chunk rows", count)
        return count
    except Exception as e:
        logger.warning("rebuild_fts_index failed: %s", e)
        return 0
    finally:
        db.close()


# ───────────────────── 查询 ─────────────────────

def fts_search(
    query: str,
    *,
    limit: int = 20,
    sources: list[str] | None = None,
    include_obsolete: bool = False,
) -> list[tuple[int, float]]:
    """BM25 词法检索。返回 [(chunk_id, -bm25_score), ...]。
    bm25() 返回负数(越负越相关)，我们取负返(越大越相关),与 vector 路语义一致。

    sources 过滤:限定到特定 source 类型(如 ['conversation', 'digest_session'])。
    include_obsolete=False(默认): 过滤死信认知(replaced/challenged/archived)。
    """
    if not _detect_fts5():
        return []
    if not query or not query.strip():
        return []

    match_expr = tokenize_for_fts(query)
    if not match_expr:
        return []

    # ensure schema(幂等)。即使触发器从未跑过(老库),也对一次触发表查询里生效。
    ensure_fts5_schema()

    # 闸门一(2026-07-17): 默认过滤死信认知
    obsolete_filter = "" if include_obsolete else (
        " AND (c.cognition_state IS NULL "
        "      OR c.cognition_state NOT IN ('replaced','challenged','archived'))"
    )

    db = _get_db()
    try:
        if sources:
            placeholders = ",".join("?" * len(sources))
            rows = db.execute(
                f"""
                SELECT c.id AS cid, bm25(chunks_fts) AS score
                FROM chunks_fts
                JOIN chunks c ON c.id = chunks_fts.rowid
                WHERE chunks_fts MATCH ? AND c.source IN ({placeholders})
                {obsolete_filter}
                ORDER BY score
                LIMIT ?
                """,
                [match_expr, *sources, limit],
            ).fetchall()
        else:
            rows = db.execute(
                f"""
                SELECT c.id AS cid, bm25(chunks_fts) AS score
                FROM chunks_fts
                JOIN chunks c ON c.id = chunks_fts.rowid
                WHERE chunks_fts MATCH ?
                {obsolete_filter}
                ORDER BY score
                LIMIT ?
                """,
                [match_expr, limit],
            ).fetchall()
        # bm25() 越负越相关;翻转符号让 score 越大越相关
        return [(int(r["cid"]), -float(r["score"])) for r in rows]
    except Exception as e:
        logger.debug("fts_search failed (will be skipped by facade): %s", e)
        return []
    finally:
        db.close()


__all__ = [
    "tokenize_for_fts",
    "ensure_fts5_schema",
    "rebuild_fts_index",
    "fts_search",
]
