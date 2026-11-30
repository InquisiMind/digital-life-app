"""P3 — schema 迁移 + 历史 chunks backfill 入口。

T033 已在 vector/_get_db 幂等 ALTER 添加新列(DEFAULT)。
T034 这里做懒回填:首次访问某个 source 或 phase=='' 时,按 baseline 表
填 phase / source_kind / authority / permanence 等。

幂等: UPDATE WHERE col IS NULL OR col = ''
"""

from __future__ import annotations

import logging

from domain.memory.memory.recall.unified.slice import (
    baselines_for_source,
    register_normalizer,
    Slice,
    update_slice_dynamics,
)
from domain.memory.memory.recall.vector import _get_db

logger = logging.getLogger("domain.memory.recall.unified.migration")

_backfill_done: bool = False  # 单进程一次就够


def backfill_slice_fields_if_needed(*, force: bool = False) -> int:
    """幂等回填历史 chunks 行的 phase / source_kind / authority / permanence 等。
    返回更新的行数。仅一次(force=False 时) — 单进程启动后跑一次。
    """
    global _backfill_done
    if _backfill_done and not force:
        return 0

    try:
        db = _get_db()
    except Exception as e:
        logger.warning("backfill: cannot open db: %s", e)
        return 0

    updated = 0
    try:
        # 用 baselines 表,按 source 分组 UPDATE
        # (按 source 反推比逐行扫表更省,且 baseline 已覆盖现有所有 source)
        from domain.memory.memory.recall.unified.slice import _BASELINES

        for source, baseline in _BASELINES.items():
            # P0-2 fix: 之前 WHERE 只匹配 phase='' OR source_kind='',
            # 但 _index_source 已写 phase 后 backfill 跳过 → rules/lessons 的
            # authority 一直停在 0.5 default 不是 baseline 的 1.0/0.8。
            # 修法: 改成 'phase 空 OR source_kind 空 OR authority 偏离 baseline 较多'。
            cur = db.execute(
                """
                UPDATE chunks
                SET phase = ?, source_kind = ?, authority = ?, permanence = ?,
                    freshness = COALESCE(NULLIF(freshness, ''), 1.0),
                    activation = COALESCE(NULLIF(activation, ''), 0.0),
                    verification = COALESCE(NULLIF(verification, ''), 0.0),
                    derived_from = COALESCE(NULLIF(derived_from, ''), '[]'),
                    entity_links = COALESCE(NULLIF(entity_links, ''), '[]'),
                    attention_tokens = COALESCE(NULLIF(attention_tokens, ''), '[]')
                WHERE source = ?
                  AND (
                    phase = '' OR phase IS NULL
                    OR source_kind = '' OR source_kind IS NULL
                    OR ABS(COALESCE(authority, 0) - ?) > 0.15
                    OR ABS(COALESCE(permanence, 0) - ?) > 0.15
                  )
                """,
                (baseline["phase"], baseline["source_kind"],
                 baseline["authority"], baseline["permanence"],
                 source, baseline["authority"], baseline["permanence"]),
            )
            updated += cur.rowcount if cur.rowcount > 0 else 0
        # 兜底:未在 _BASELINES 里的 source 走 experience 默认
        cur = db.execute(
            """
            UPDATE chunks
            SET phase = 'experience', source_kind = COALESCE(NULLIF(source_kind, ''), 'misc'),
                authority = COALESCE(NULLIF(authority, ''), 0.3),
                permanence = COALESCE(NULLIF(permanence, ''), 0.2),
                freshness = COALESCE(NULLIF(freshness, ''), 1.0),
                activation = COALESCE(NULLIF(activation, ''), 0.0),
                verification = COALESCE(NULLIF(verification, ''), 0.0),
                derived_from = COALESCE(NULLIF(derived_from, ''), '[]'),
                entity_links = COALESCE(NULLIF(entity_links, ''), '[]'),
                attention_tokens = COALESCE(NULLIF(attention_tokens, ''), '[]')
            WHERE (phase = '' OR phase IS NULL)
            """,
        )
        updated += cur.rowcount if cur.rowcount > 0 else 0

        # horizon 存续层物化 (2026-11-15 zhp 统一规划: 认知记忆分短期/长期两层):
        # 长期名单按 horizon_for_source 单一派生点标 'long', 其余显式标 'short'。
        # 新写入的行由写入口自带 horizon; 这里只兜底 horizon='' 的老行, 幂等。
        from domain.memory.memory.recall.unified.slice import (
            _LONG_LIVED_NEVER_DECAY_SOURCES as _HZ_LONG_SOURCES,
            horizon_for_source,
        )

        ph = ",".join("?" * len(_HZ_LONG_SOURCES))
        cur = db.execute(
            f"UPDATE chunks SET horizon='long' WHERE horizon='' AND source IN ({ph})",
            tuple(sorted(_HZ_LONG_SOURCES)),
        )
        updated += cur.rowcount if cur.rowcount > 0 else 0
        cur = db.execute("UPDATE chunks SET horizon='short' WHERE horizon=''")
        updated += cur.rowcount if cur.rowcount > 0 else 0

        # 被取代的认知必须有失效时间（2026-11-30）。时序过滤（unified_recall 的 center_time）
        # 只认 valid_at / invalid_at，不看 cognition_state。supersede() 一直会写 invalid_at，
        # 但活库里一半被取代的行是空的（早期的写入路径没写）——被动联想每轮都带
        # center_time=now 并为此放开向量路的废止过滤，这些行就借着「在该时刻有效」回到
        # 结果里，和现行说法并排出现。失效时刻取接班认知的生效时刻（没有就取它的写入
        # 时刻，再没有就取自己的写入时刻）。幂等：只补空值。
        cur = db.execute(
            """
            UPDATE chunks
            SET invalid_at = COALESCE(
                (SELECT COALESCE(s.valid_at, s.created_at) FROM chunks s WHERE s.id = chunks.supersede_by),
                created_at)
            WHERE cognition_state = 'replaced' AND invalid_at IS NULL AND supersede_by IS NOT NULL
            """
        )
        if cur.rowcount > 0:
            logger.info("backfill: %d replaced chunks had no invalid_at; filled from their successors", cur.rowcount)
        updated += cur.rowcount if cur.rowcount > 0 else 0

        db.commit()
        _backfill_done = True
        logger.info("Slice backfill: %d chunk rows updated with baseline values", updated)
        return updated
    except Exception as e:
        logger.warning("backfill_slice_fields failed: %s", e)
        return 0
    finally:
        db.close()


__all__ = [
    "backfill_slice_fields_if_needed",
    "register_normalizer",
    "backfill_entity_links",
]


def backfill_entity_links(*, force: bool = False, limit: int = 500) -> int:
    """对 entity_links 为空的 chunk 行做实体填充。
    用 extract_entities_from_context(text) 扫每条 chunk 的 text,
    把命中的 entity 名写入 entity_links JSON。

    这是一次性补全工具(适合 scheduler 低频调用 or 手动跑)。
    幂等: 仅更新 entity_links='[]' 的行 (除非 force=True)。
    """
    try:
        from domain.memory.memory.consciousness.entity_index import (
            extract_entities_from_context,
        )
    except Exception as e:
        logger.warning("entity_links backfill: entity_index import failed: %s", e)
        return 0

    try:
        db = _get_db()
    except Exception as e:
        logger.warning("entity_links backfill: db open failed: %s", e)
        return 0

    updated = 0
    try:
        where_clause = (
            "WHERE entity_links IS NULL OR entity_links = '[]'"
            if not force
            else ""
        )
        sql_limit = f" LIMIT {limit}" if limit > 0 else ""
        rows = db.execute(
            f"SELECT id, text FROM chunks {where_clause}{sql_limit}"
        ).fetchall()

        for row in rows:
            text = row["text"] or ""
            if not text.strip():
                continue
            try:
                entities = extract_entities_from_context(text)
            except Exception:
                continue
            if not entities:
                continue
            import json as _json
            links_json = _json.dumps(entities, ensure_ascii=False)
            db.execute(
                "UPDATE chunks SET entity_links=? WHERE id=?",
                (links_json, row["id"]),
            )
            updated += 1

        if updated:
            db.commit()
            logger.info("entity_links backfill: %d chunks updated", updated)
        _backfill_done = True
        return updated
    except Exception as e:
        logger.warning("backfill_entity_links failed: %s", e)
        return 0
    finally:
        db.close()
