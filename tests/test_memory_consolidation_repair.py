"""固化管线死路径回归（2026-11-26 运行副本逐行核实 + 活库/日志佐证）。

- 摘要清理在 db.close() 之后调用 → 必抛 ProgrammingError 被 debug 吞掉，
  留存期（session 30 天 / day 90 天 / 对话切片 7 天）从未执行；
- 周摘要 / 会话末 LLM 评估对 sqlite3.Row 调 .get → 必抛 AttributeError 被吞，
  活库 20 天周摘要 0 行、日志 LLM assessed 0 次；
- 段叙事 SELECT 没取 id 列却读 rows[0]["id"] → IndexError，活库 digest_segment 0 行；
- 跨层链接用 memory_layers 连接去查只在 memory_vectors 里的表 → 从未写入。

每条先复现（修前失败），修复后锁定。
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    instance_dir = tmp_path / "apps" / "inst-cons"
    (instance_dir / "data" / "memories").mkdir(parents=True)
    import infrastructure.config as cfg

    monkeypatch.setenv("DIGITAL_LIFE_INSTANCE_ID", "inst-cons")
    monkeypatch.setattr(cfg, "get_instance_dir", lambda iid=None: instance_dir)

    import domain.memory.memory.recall.vector as vec
    from domain.memory.memory.summaries import consolidation_runtime as cons

    # 测试不打真嵌入/真 LLM
    monkeypatch.setattr(
        vec,
        "_embed_single",
        lambda text: [0.1, 0.2, 0.3] if (text or "").strip() else None,
    )
    monkeypatch.setattr(
        vec, "_embed_texts", lambda texts: [[0.1, 0.2, 0.3] for _ in texts]
    )
    def _fake_call_llm(prompt, *, timeout=120, **_):  # 与真实 call_llm 同形：prompt 必填
        return "[]"

    monkeypatch.setattr(cons, "_llm_call_hook", _fake_call_llm)
    monkeypatch.setattr(cons, "_on_session_end_hook", lambda session_id, digest: None)
    return {
        "vec": vec,
        "cons": cons,
        "tmp_path": tmp_path,
        "layers": instance_dir / "data" / "memories" / "memory_layers.db",
        "vectors": instance_dir / "data" / "memories" / "memory_vectors.db",
    }


def _make_session(store: dict[str, Any], session_id: str) -> Any:
    from infrastructure.ai.session_db import SessionDB

    sdb = SessionDB(store["tmp_path"] / "state.db")
    sdb.create_session(session_id, source="test")
    sdb.advance_segment(session_id)
    return sdb


def _cleanup_slot_session_id() -> str:
    """清理按 hash(session_id) % 10 == 0 触发（每 10 次 session 一次）：挑一个命中的 id。"""
    i = 0
    while True:
        sid = f"tx_message_0101_0900_{i:06x}"
        if hash(sid) % 10 == 0:
            return sid
        i += 1


# ── 段叙事 ──────────────────────────────────────────────────────────────


def test_segment_digest_carries_message_ids_and_times(store: dict[str, Any]) -> None:
    cons = store["cons"]
    sdb = _make_session(store, "tx_message_0101_0900_abc123")
    first = sdb.append_message(
        "tx_message_0101_0900_abc123", "user", content="帮我把周报整理一下"
    )
    sdb.append_message(
        "tx_message_0101_0900_abc123",
        "assistant",
        content=None,
        tool_calls=[{"function": {"name": "todo", "arguments": "{}"}}],
    )
    last = sdb.append_message(
        "tx_message_0101_0900_abc123", "tool", content="ok", tool_name="todo"
    )

    digest = cons._generate_segment_digest(sdb, "tx_message_0101_0900_abc123", 1)

    assert digest is not None
    assert (
        digest["start_msg_id"] == first
    ), "SELECT 没取 id 列 → 读 rows[0]['id'] 抛 IndexError，段叙事从未生成"
    assert digest["end_msg_id"] == last
    # _save_segment_narrative 按 start_time/end_time 落库：缺了就写成 0，排序/日摘要全错位
    assert 0 < digest["start_time"] <= digest["end_time"]


# ── 周摘要 ──────────────────────────────────────────────────────────────


def test_week_digest_generated_from_day_rows(store: dict[str, Any]) -> None:
    cons = store["cons"]
    db = cons._get_db()
    try:
        base = time.time() - 12 * 86400
        for i in range(5):
            day = datetime.fromtimestamp(base + i * 86400).strftime("%Y-%m-%d")
            db.execute(
                "INSERT OR REPLACE INTO memory_layers "
                "(layer, period, digest, llm_summary, start_time, end_time, parent_ids, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, '[]', ?)",
                (
                    "day",
                    day,
                    f"{day}: 晨会同步/周报/评审",
                    f"{day} 晨会同步了周报进度与评审安排，下午整理了交付材料",
                    base + i * 86400,
                    base + i * 86400 + 3600,
                    base + i * 86400,
                ),
            )
        db.commit()

        out = cons._maybe_generate_week_digest(db)

        week_rows = db.execute(
            "SELECT period, digest, parent_ids FROM memory_layers WHERE layer='week'"
        ).fetchall()
    finally:
        db.close()

    assert (
        out and "本周主线" in out
    ), "对 sqlite3.Row 调 .get 抛 AttributeError——周摘要从未生成"
    assert len(week_rows) == 1
    assert re.fullmatch(
        r"\d{4}-W\d{2}", week_rows[0]["period"]
    ), f"周摘要 period 必须带年份（否则第 45 周逐年互相覆盖）：{week_rows[0]['period']!r}"


def test_week_digest_skipped_when_recent_days_already_covered(
    store: dict[str, Any],
) -> None:
    cons = store["cons"]
    db = cons._get_db()
    try:
        base = time.time() - 5 * 86400
        dates = []
        for i in range(4):
            day = datetime.fromtimestamp(base + i * 86400).strftime("%Y-%m-%d")
            dates.append(day)
            db.execute(
                "INSERT OR REPLACE INTO memory_layers "
                "(layer, period, digest, llm_summary, start_time, end_time, parent_ids, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, '[]', ?)",
                (
                    "day",
                    day,
                    f"{day}: 晨会同步/周报",
                    f"{day} 晨会同步了周报进度",
                    base + i * 86400,
                    base + i * 86400 + 3600,
                    base + i * 86400,
                ),
            )
        assert cons._maybe_generate_week_digest(db)
        assert (
            cons._maybe_generate_week_digest(db) is None
        ), "最近几天都已被上次周摘要覆盖，不该重复生成"
    finally:
        db.close()


# ── 跨层链接 ────────────────────────────────────────────────────────────


def test_cross_layer_links_are_written_to_the_vector_store(
    store: dict[str, Any],
) -> None:
    cons, vec = store["cons"], store["vec"]
    vdb = vec._get_db()
    try:
        vdb.execute(
            "INSERT INTO chunks (source, chunk_hash, text, file_mtime, created_at, phase) "
            "VALUES ('digest_session', 'session:s1', '会话摘要', 0, 0, 'experience')"
        )
        vdb.execute(
            "INSERT INTO chunks (source, chunk_hash, text, file_mtime, created_at, phase) "
            "VALUES ('digest_day', 'day:2026-01-05', '日摘要', 0, 0, 'experience')"
        )
        vdb.commit()
    finally:
        vdb.close()

    cons._build_cross_layer_links("day", "2026-01-05", "session", ["s1"])

    vdb = vec._get_db()
    try:
        links = vdb.execute(
            "SELECT chunk_a, chunk_b, weight FROM associations"
        ).fetchall()
    finally:
        vdb.close()
    assert (
        len(links) == 1
    ), "chunks / associations 只在 memory_vectors.db 里——用 memory_layers 的连接去写永远写不进去"
    assert links[0]["weight"] == 3.0


# ── 留存期清理 ──────────────────────────────────────────────────────────


def test_consolidation_enforces_retention(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    cons, vec = store["cons"], store["vec"]
    # 经历巩固 worker 改为单后台线程派发（v6）：本测试只验证留存期清理，不让后台真跑
    monkeypatch.setattr(cons, "_spawn_instance_thread", lambda target, args: None)

    old_session, recent_session = (
        "tx_message_0101_0800_old00001",
        "tx_message_0101_0800_new00001",
    )
    now = time.time()
    db = cons._get_db()
    try:
        for sid, created in (
            (old_session, now - 40 * 86400),
            (recent_session, now - 3600),
        ):
            db.execute(
                "INSERT OR REPLACE INTO memory_layers "
                "(layer, period, digest, start_time, end_time, parent_ids, created_at) "
                "VALUES ('session', ?, '摘要', ?, ?, '[]', ?)",
                (sid, created, created, created),
            )
        db.commit()
    finally:
        db.close()
    vdb = vec._get_db()
    try:
        for cid_hash, created in (
            ("conv-old", now - 8 * 86400),
            ("conv-new", now - 600),
        ):
            vdb.execute(
                "INSERT INTO chunks (source, chunk_hash, text, file_mtime, created_at, phase) "
                "VALUES ('conversation', ?, '对话切片', ?, ?, 'experience')",
                (cid_hash, created, created),
            )
        vdb.commit()
    finally:
        vdb.close()

    sid = _cleanup_slot_session_id()  # hash(sid) % 10 == 0 → 本次触发清理
    sdb = _make_session(store, sid)
    sdb.append_message(sid, "user", content="把今天的材料整理一下")
    sdb.append_message(sid, "assistant", content="好的，已整理完毕。")

    cons.consolidate_after_session(sdb, sid)

    db = cons._get_db()
    try:
        periods = {
            r["period"]
            for r in db.execute(
                "SELECT period FROM memory_layers WHERE layer='session'"
            )
        }
    finally:
        db.close()
    vdb = vec._get_db()
    try:
        conv = {
            r["chunk_hash"]
            for r in vdb.execute(
                "SELECT chunk_hash FROM chunks WHERE source='conversation'"
            )
        }
    finally:
        vdb.close()

    assert old_session not in periods, "清理在 db.close() 之后调用——30 天留存期从未执行"
    assert recent_session in periods and sid in periods
    assert "conv-old" not in conv, "7 天以上的对话切片应被清理"
    assert "conv-new" in conv


# ── 日记的经历摘要一节（v6：day 行 → slot 行 → session 骨架 逐级兜底）────


def test_day_diary_includes_todays_session_digests(store: dict[str, Any]) -> None:
    from domain.memory.memory.consciousness import runtime as consciousness

    cons = store["cons"]
    now = time.time()
    # 跨零点防护：now-600 在 00:00–00:10 之间会落到昨天，被 session 层
    # [day_start, day_end) 时间窗排除。改锚"今天 01:00"，任何时刻都在窗内。
    from datetime import datetime, timedelta

    _today_one_am = (
        datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        + timedelta(hours=1)
    ).timestamp()
    db = cons._get_db()
    try:
        for period, start in (
            ("tx_message_0101_0900_abc123", _today_one_am),  # 今天
            ("tx_message_0101_0900_old00001", now - 3 * 86400),
        ):  # 前几天
            db.execute(
                "INSERT OR REPLACE INTO memory_layers "
                "(layer, period, digest, start_time, end_time, parent_ids, created_at) "
                "VALUES ('session', ?, ?, ?, ?, '[]', ?)",
                (period, f"摘要-{period}", start, start, start),
            )
        db.commit()
    finally:
        db.close()

    consciousness.consolidate_day_diary()

    diary_dir = store["layers"].parent / "diary"
    files = sorted(diary_dir.glob("*.md"))
    assert files, "日记没写出来"
    text = files[-1].read_text(encoding="utf-8")
    assert (
        "### 今日经历" in text
    ), "day/slot 都缺时按时间窗捞 session 骨架——这一节不能是空的"
    assert "摘要-tx_message_0101_0900_abc123" in text
    assert "old00001" not in text


# ── Slot 时段层（L2，v6 新增）───────────────────────────────────────────

_SLOT_DATE = "2026-11-30"


def _insert_fold(db: Any, key: str, end_dt: datetime) -> None:
    db.execute(
        "INSERT OR REPLACE INTO memory_layers "
        "(layer, period, digest, llm_summary, start_time, end_time, parent_ids, created_at) "
        "VALUES ('segment', ?, ?, ?, ?, ?, '[]', ?)",
        (key, f"骨架-{key}", f"叙事-{key}",
         end_dt.timestamp() - 60, end_dt.timestamp(), end_dt.timestamp()),
    )


def _slot_now(hour: int = 15) -> datetime:
    """固定「今天下午 15:00」作当前时刻（下午桶 14-18）。"""
    return datetime.strptime(f"{_SLOT_DATE} {hour:02d}:00", "%Y-%m-%d %H:%M")


def _slot_test_llm(prompt: str, *, timeout: float = 60, **_) -> str:
    return "时段合并稿"


def _day_test_llm(prompt: str, *, timeout: float = 60, **_) -> str:
    return "当日合并稿"


_NARRATIVE_ONLY = "## 别人说了什么\n- 周报整理\n\n## 干了什么\n发了周报\n\n## 踩坑与修复\n无\n\n## 重要新事实\n无\n\n## 没做完\n无"


def _segment_review_llm(prompt: str, *, timeout: float = 60, **_) -> str:
    """段回顾（合并协议）：五节叙事 + ===笔记=== + 笔记段。"""
    return _NARRATIVE_ONLY + "\n===笔记===\n不需要记"


def test_slot_no_merge_below_absorb_threshold(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """未吸收折叠 ≤6 → 不合并不产行（T1 注入层自持，稀疏场景零成本）。"""
    cons = store["cons"]
    monkeypatch.setattr(cons, "_now_dt_hook", _slot_now)
    db = cons._get_db()
    try:
        for i in range(6):
            _insert_fold(db, f"s#{i}", _slot_now(14))
        db.commit()
        merged = cons._update_slot_summaries(db, _slot_now(), _slot_test_llm)
        rows = db.execute("SELECT period FROM memory_layers WHERE layer='slot'").fetchall()
    finally:
        db.close()
    assert merged == 0
    assert rows == [], "未到吸收线不该产 slot 行"


def test_slot_rolls_at_overflow_and_absorbs_all_folds(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """未吸收折叠 >6 → 滚动合并；原料=该时段全部折叠（全量重合并）；parent_ids 记全。"""
    cons = store["cons"]
    monkeypatch.setattr(cons, "_now_dt_hook", _slot_now)
    db = cons._get_db()
    try:
        for i in range(7):
            _insert_fold(db, f"s#{i}", _slot_now(14))
        db.commit()

        merged = cons._update_slot_summaries(db, _slot_now(), _slot_test_llm)

        row = db.execute(
            "SELECT period, llm_summary, parent_ids FROM memory_layers WHERE layer='slot'"
        ).fetchone()
    finally:
        db.close()
    assert merged == 1
    assert row is not None
    assert row["period"] == f"{_SLOT_DATE}#下午"
    assert row["llm_summary"] == "时段合并稿"
    assert len(json.loads(row["parent_ids"])) == 7, "全量重合并：吸收记录=全部 7 条折叠"


def test_slot_terminal_merge_fires_for_closed_slots(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """已过界时段（上午）有未吸收折叠就立即终版合并——不看阈值不看去抖（最后一班车）。"""
    cons = store["cons"]
    monkeypatch.setattr(cons, "_now_dt_hook", _slot_now)
    db = cons._get_db()
    try:
        _insert_fold(db, "s#morning-a", _slot_now(9))
        _insert_fold(db, "s#morning-b", _slot_now(10))
        db.commit()

        merged = cons._update_slot_summaries(db, _slot_now(), _slot_test_llm)

        periods = sorted(
            r["period"] for r in db.execute(
                "SELECT period FROM memory_layers WHERE layer='slot'"
            ).fetchall()
        )
    finally:
        db.close()
    assert merged == 1
    assert periods == [f"{_SLOT_DATE}#上午"], "只有过界的上午桶产行；当前下午桶未到线不产"


def test_slot_debounce_suppresses_rapid_remerge(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """当前时段两次合并至少隔 3 分钟：刚合并过（created_at 新）就攒一批下次再吸。"""
    cons = store["cons"]
    monkeypatch.setattr(cons, "_now_dt_hook", _slot_now)
    db = cons._get_db()
    try:
        for i in range(7):
            _insert_fold(db, f"s#{i}", _slot_now(14))
        db.commit()
        assert cons._update_slot_summaries(db, _slot_now(), _slot_test_llm) == 1

        # 再塞 7 条未吸收折叠（parent_ids 只记了前 7 条）
        for i in range(7, 14):
            _insert_fold(db, f"s#{i}", _slot_now(14))
        db.commit()
        merged_debounced = cons._update_slot_summaries(db, _slot_now(), _slot_test_llm)

        created_before = db.execute(
            "SELECT created_at FROM memory_layers WHERE layer='slot'"
        ).fetchone()[0]

        # 把行的 created_at 拨回 10 分钟前 → 去抖窗过，这次该合并
        db.execute(
            "UPDATE memory_layers SET created_at=? WHERE layer='slot'",
            (time.time() - 600,),
        )
        db.commit()
        merged_after_window = cons._update_slot_summaries(db, _slot_now(), _slot_test_llm)

        row = db.execute(
            "SELECT parent_ids FROM memory_layers WHERE layer='slot'"
        ).fetchone()
    finally:
        db.close()
    assert merged_debounced == 0, "去抖窗内的未吸收折叠应攒到下一轮"
    assert merged_after_window == 1
    assert len(json.loads(row["parent_ids"])) == 14, "窗口过了要全量重合并补齐"


def test_slot_rows_never_created_for_empty_buckets(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """空档不产行：只在有折叠的桶出现 slot 行。"""
    cons = store["cons"]
    monkeypatch.setattr(cons, "_now_dt_hook", _slot_now)
    db = cons._get_db()
    try:
        _insert_fold(db, "s#night", _slot_now(2))       # 深夜
        db.commit()
        cons._update_slot_summaries(db, _slot_now(), _slot_test_llm)
        periods = sorted(
            r["period"] for r in db.execute(
                "SELECT period FROM memory_layers WHERE layer='slot'"
            ).fetchall()
        )
    finally:
        db.close()
    assert periods == [f"{_SLOT_DATE}#深夜"]


def test_day_digest_merges_slot_rows(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """L3 只吃 L2：日摘要=当天 slot 行合并；parent_ids=slot periods。"""
    cons = store["cons"]
    db = cons._get_db()
    try:
        for slot, body in (("上午", "上午做了周报"), ("下午", "下午发了文件给张")):
            db.execute(
                "INSERT OR REPLACE INTO memory_layers "
                "(layer, period, digest, llm_summary, start_time, end_time, parent_ids, created_at) "
                "VALUES ('slot', ?, ?, ?, ?, ?, '[]', ?)",
                (f"{_SLOT_DATE}#{slot}", f"{_SLOT_DATE} {slot}: 骨架", body,
                 _slot_now(9).timestamp(), _slot_now(16).timestamp(), time.time()),
            )
        db.commit()

        out = cons._generate_day_digest(db, _SLOT_DATE, _day_test_llm)

        row = db.execute(
            "SELECT llm_summary, parent_ids, digest FROM memory_layers WHERE layer='day' AND period=?",
            (_SLOT_DATE,),
        ).fetchone()
    finally:
        db.close()
    assert out
    assert row is not None
    assert row["llm_summary"] == "当日合并稿"
    assert json.loads(row["parent_ids"]) == [f"{_SLOT_DATE}#上午", f"{_SLOT_DATE}#下午"]


def test_day_digest_falls_back_to_session_rows_without_slots(
    store: dict[str, Any],
) -> None:
    """无 slot 行的日子（历史日/稀疏日）退回 session 行拼接，不调 LLM，保底不空。"""
    cons = store["cons"]
    db = cons._get_db()
    try:
        start = _slot_now(10).timestamp()
        db.execute(
            "INSERT OR REPLACE INTO memory_layers "
            "(layer, period, digest, llm_summary, start_time, end_time, parent_ids, created_at) "
            "VALUES ('session', 'tx_message_1130_1000_aaa001', ?, ?, ?, ?, '[]', ?)",
            ("2026-11-30: 骨架", "上午做了旧式摘要", start, start + 600, start),
        )
        db.commit()

        out = cons._generate_day_digest(db, _SLOT_DATE, None)

        row = db.execute(
            "SELECT digest, llm_summary FROM memory_layers WHERE layer='day' AND period=?",
            (_SLOT_DATE,),
        ).fetchone()
    finally:
        db.close()
    assert out
    assert row is not None
    assert "旧式摘要" in (row["llm_summary"] or "")


# ── 会话末 LLM 评估 ─────────────────────────────────────────────────────


def test_session_cognition_assessment_reads_rows_and_stays_in_scope(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from domain.memory.memory.recall.unified import cognition_store as cs

    cons, vec = store["cons"], store["vec"]
    monkeypatch.setattr(
        vec,
        "_embed_single",
        lambda text: [0.1, 0.2, 0.3] if (text or "").strip() else None,
    )
    recalled = cs.add_cognition_direct(
        "交付之前先把文档转成统一格式再发出去", source="lesson"
    )
    bystander = cs.add_cognition_direct(
        "无关的另一条认知，不应被评估波及", source="lesson"
    )
    assert recalled["ok"] and bystander["ok"]
    rid, bid = recalled["chunk_id"], bystander["chunk_id"]

    sid = "tx_message_0101_0900_abc123"
    sdb = _make_session(store, sid)
    sdb.append_message(sid, "user", content="把材料发出去")
    sdb.append_message(
        sid,
        "tool",
        tool_name="entity_recall",
        content=(
            "[自动联想 · 框架注入]\n"
            f"- 🔍[LESSON·长期] #{rid} (1d前) 交付之前先把文档转成统一格式再发出去\n"
            "(如需更多调 recall_memory('关键词'))"
        ),
    )
    rows = sdb._conn.execute(
        "SELECT role, content, tool_calls, tool_name, timestamp FROM messages WHERE session_id=? ORDER BY timestamp",
        (sid,),
    ).fetchall()

    # 裁判"顺手"给了一条不在召回清单里的 id：必须被忽略，不能强化/质疑任意外部认知。
    # 假 LLM 与真实 call_llm 同形（prompt 必填、无 messages=/temperature=）：按聊天
    # 接口的写法调用会在这里直接 TypeError（2026-11-26 彩排实锤的线上失败）。
    seen_prompts: list[str] = []

    def _judge(prompt, *, timeout=120, **_):
        seen_prompts.append(prompt)
        return (
            f'[{{"id": {rid}, "verdict": "positive", "reason": "据此做了交付"}}, '
            f'{{"id": {bid}, "verdict": "negative", "reason": "不在召回清单里"}}]'
        )

    monkeypatch.setattr(cons, "_llm_call_hook", _judge)

    result = cons._assess_session_cognition(rows, sid)

    assert result is not None, "对 sqlite3.Row 调 .get 抛 AttributeError——评估从未执行"
    assert len(seen_prompts) == 1 and f"- #{rid}:" in seen_prompts[0]
    assert result["recalled_count"] == 1 and result["auto_verified"] == 1
    vdb = vec._get_db()
    try:
        ev = vdb.execute(
            "SELECT evidence_count, challenge_count FROM chunks WHERE id=?", (rid,)
        ).fetchone()
        by = vdb.execute(
            "SELECT evidence_count, challenge_count FROM chunks WHERE id=?", (bid,)
        ).fetchone()
    finally:
        vdb.close()
    assert tuple(ev) == (1, 0), "召回后被据以行动且结果正确 → verified"
    assert tuple(by) == (0, 0), "不在召回清单里的认知不因裁判的臆造 id 被质疑"


# ── 段叙事落库前的代码围栏 ────────────────────────────────────────────────

@pytest.mark.parametrize(
    "raw, expected",
    [
        ("```yaml\nsession_id: s\nmission: |\n  把事做成\n```\n", "session_id: s\nmission: |\n  把事做成"),
        ("```\nplain\n```", "plain"),
        ("session_id: s\nmission: |\n  正文里带 ``` 不动", "session_id: s\nmission: |\n  正文里带 ``` 不动"),
        ("", ""),
        (None, ""),
    ],
)
def test_segment_narrative_strips_code_fence(raw, expected) -> None:
    """模型惯手把 YAML 包进 ```yaml 围栏；叙事要原样进提示词和向量索引，落库前剥掉。"""
    from domain.memory.memory.summaries.consolidation_runtime import _strip_code_fence

    assert _strip_code_fence(raw) == expected


def test_consolidation_timeouts_match_where_they_run() -> None:
    """段叙事在后台线程（给足）；裁判同步跑在唤醒收尾里（封顶，不能拖住下一次唤醒）。"""
    from domain.memory.memory.summaries import consolidation_runtime as cons

    assert cons._SEGMENT_NARRATIVE_LLM_TIMEOUT_S >= 60
    assert cons._ASSESS_LLM_TIMEOUT_S <= 60


def test_fts_drift_self_heals_on_cleanup(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """chunks 与 chunks_fts 行数漂移 → 夜间清理尾部对账并 rebuild（2026-12-08）。

    实弹（dev 库）：索引里留有 chunks 已删的孤儿行，MATCH 扫到即抛
    "missing row N"，fts_search 吞错返回 []——词法路整路报废，被动闸的词法
    预检被毒化成"无证据"，且最相关的查询最先撞死。这里复现"触发器缺席的
    脏删"这一漂移成因，锁定清理尾部的对账自愈。
    """
    import domain.memory.memory.recall.unified.fts as fts_mod
    from domain.memory.memory.recall.vector import _get_db
    from domain.memory.memory.summaries import consolidation_runtime as cons

    db = _get_db()
    fts_mod.ensure_fts5_schema(db)  # 先补全插入/删除触发器：切片必须真进索引
    now = time.time()
    db.execute(
        "INSERT INTO chunks (source, chunk_hash, text, file_mtime, created_at) "
        "VALUES ('conversation', 'drift-h1', '微信发消息链路联调', ?, ?)",
        (now, now),
    )
    db.execute(
        "INSERT INTO chunks (source, chunk_hash, text, file_mtime, created_at) "
        "VALUES ('conversation', 'drift-h2', '别的切片', ?, ?)",
        (now, now),
    )
    db.commit()

    # 复现漂移成因：触发器缺席时脏删 chunks（历史 schema 演进期发生过）
    db.executescript("DROP TRIGGER IF EXISTS chunks_fts_ad;")
    db.execute("DELETE FROM chunks WHERE chunk_hash='drift-h2'")
    db.commit()
    fts_mod.ensure_fts5_schema(db)  # 触发器恢复（幂等），但孤儿已留在索引里
    assert db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 1
    import sqlite3

    with pytest.raises(sqlite3.DatabaseError):  # OperationalError 是其子类，这里抛的是父类
        # 漂移期内 MATCH 撞孤儿行报错（取正文列才触发；rowid-only 与 COUNT 都
        # 会被优化器顺着 content 表走，看不见漂移——三种结构化探测法全部
        # 不可信，这正是清理尾部选择无条件 rebuild 的原因）
        db.execute(
            "SELECT rowid, text FROM chunks_fts WHERE chunks_fts MATCH ?",
            (fts_mod.tokenize_for_fts("别的切片"),),
        ).fetchone()

    stats = cons._cleanup_vector_index()

    assert "fts_rebuild" in stats, "夜间清理必须无条件重建索引"
    assert db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 1
    # rebuild 后词法路复活：幸存行按 trigram 可命中，孤儿不再是地雷
    expr = fts_mod.tokenize_for_fts("微信发消息")
    assert db.execute(
        "SELECT c.chunk_hash FROM chunks_fts JOIN chunks c ON c.id = chunks_fts.rowid "
        "WHERE chunks_fts MATCH ?",
        (expr,),
    ).fetchone()[0] == "drift-h1"
    assert db.execute(
        "SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH ?",
        (fts_mod.tokenize_for_fts("别的切片"),),
    ).fetchall() == []


# ── 模型失败不写降级内容（2026-12-11 zhp：失败可以不写入，不要写垃圾进去）────
# 此前三处拿非模型内容顶上：段叙事失败→规则骨架（还进向量/实体索引）；时段摘要
# 失败→空壳行并把折叠标成「已吸收」（细节从此不再进任何一层）；全文压缩某块
# 失败→拿那一块的原文首尾顶上。现在：模型没写出来就是没有，等下次再写。


def _boom_llm(prompt: str, *, timeout: float = 60, **_) -> str:
    raise RuntimeError("429 Too Many Requests")


def _segment_session(store: dict[str, Any], session_id: str) -> Any:
    """有信息量的会话（≥30s、≥3 次工具调用、助手说过话），过得了段叙事的两道闸。"""
    sdb = _make_session(store, session_id)
    first = sdb.append_message(session_id, "user", content="帮我把周报整理一下")
    sdb.append_message(
        session_id, "assistant", content="我先把周报发给你",
        tool_calls=[{"function": {"name": "send_message",
                                  "arguments": json.dumps({"text": "周报已发"})}}],
    )
    sdb.append_message(session_id, "tool", content="ok", tool_name="send_message")
    sdb._conn.execute("UPDATE messages SET timestamp = timestamp - 60 WHERE id = ?", (first,))
    sdb._conn.execute("UPDATE sessions SET tool_call_count = 3 WHERE id = ?", (session_id,))
    sdb._conn.commit()
    return sdb


def test_segment_narrative_not_written_when_llm_fails(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """段叙事：模型失败 → 这一段不落叙事、不进索引；模型恢复后下一次照常生成。"""
    cons = store["cons"]
    sid = "tx_message_0101_0900_nofb01"
    sdb = _segment_session(store, sid)
    assert cons._should_generate_segment(sdb, sid), "夹具要先过得了极短会话闸，否则下面是空断言"
    indexed: list = []
    monkeypatch.setattr(cons, "_index_digest_to_vectors", lambda *a, **k: indexed.append(a))

    db = cons._get_db()
    try:
        monkeypatch.setattr(cons, "_llm_call_hook", _boom_llm)
        assert cons._generate_all_segment_narratives(sdb, sid, db) == 0
        assert db.execute(
            "SELECT COUNT(*) FROM memory_layers WHERE layer='segment'"
        ).fetchone()[0] == 0, "模型失败不该落一份「叙事生成失败」的骨架"

        monkeypatch.setattr(cons, "_llm_call_hook", _segment_review_llm)
        assert cons._generate_all_segment_narratives(sdb, sid, db) == 1
        row = db.execute(
            "SELECT llm_summary, fallback FROM memory_layers WHERE layer='segment'"
        ).fetchone()
    finally:
        db.close()
    assert row["llm_summary"] == _NARRATIVE_ONLY and row["fallback"] == 0
    assert indexed == [], "这个函数只写叙事，索引在调用方——失败时更不该有东西可索引"


def test_slot_not_written_when_llm_fails_then_merged_after_recovery(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """时段摘要：模型失败 → 不产行、折叠保持未吸收；模型恢复后当场合并，一段不少。"""
    cons = store["cons"]
    monkeypatch.setattr(cons, "_now_dt_hook", _slot_now)
    db = cons._get_db()
    try:
        for i in range(7):
            _insert_fold(db, f"s#{i}", _slot_now(14))
        db.commit()

        assert cons._update_slot_summaries(db, _slot_now(), _boom_llm) == 0
        assert db.execute(
            "SELECT COUNT(*) FROM memory_layers WHERE layer='slot'"
        ).fetchone()[0] == 0, "模型失败不该写一行没有摘要的空壳"

        assert cons._update_slot_summaries(db, _slot_now(), _slot_test_llm) == 1
        row = db.execute(
            "SELECT llm_summary, parent_ids FROM memory_layers WHERE layer='slot'"
        ).fetchone()
    finally:
        db.close()
    assert row["llm_summary"] == "时段合并稿"
    assert len(json.loads(row["parent_ids"])) == 7


def _three_block_material() -> str:
    return "\n".join(f"块{i}号" + "甲" * 9000 for i in range(3))   # 每行自成一块


def test_full_summary_is_nothing_when_any_chunk_fails() -> None:
    """全文压缩：任一块小结失败 → 整份不成立（None），不拿那一块的原文首尾顶上。"""
    from domain.memory.memory.summaries import consolidation_runtime as cons

    def flaky_llm(prompt: str, *, timeout: float = 60, **_) -> str:
        if "块1号" in prompt:
            raise RuntimeError("429 Too Many Requests")
        return f"小结:{prompt[:6]}"

    out = cons._summarize_full_conversation(
        _three_block_material(), flaky_llm,
        single_prompt_builder=lambda m: f"单趟:{m[:6]}",
        reduce_prompt_builder=lambda m: f"归并:{m[:30]}",
    )
    assert out is None


def test_full_summary_keeps_chunk_briefs_when_only_reduce_fails() -> None:
    """只有合并那一步失败：各块小结按序拼接——全是模型写的，照常返回。"""
    from domain.memory.memory.summaries import consolidation_runtime as cons

    def flaky_llm(prompt: str, *, timeout: float = 60, **_) -> str:
        if prompt.startswith("归并:"):
            raise RuntimeError("429 Too Many Requests")
        return "这一块的小结"

    out = cons._summarize_full_conversation(
        _three_block_material(), flaky_llm,
        single_prompt_builder=lambda m: f"单趟:{m[:6]}",
        reduce_prompt_builder=lambda m: f"归并:{m[:30]}",
    )
    assert out == "[段1] 这一块的小结\n[段2] 这一块的小结\n[段3] 这一块的小结"


def test_day_digest_not_overwritten_when_llm_fails(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """日摘要：模型失败 → 不写也不覆盖已有摘要（此前用只有关键词的空壳顶掉上一版）。"""
    cons = store["cons"]
    db = cons._get_db()
    try:
        db.execute(
            "INSERT OR REPLACE INTO memory_layers "
            "(layer, period, digest, llm_summary, start_time, end_time, parent_ids, created_at) "
            "VALUES ('slot', ?, ?, ?, ?, ?, '[]', ?)",
            (f"{_SLOT_DATE}#下午", f"{_SLOT_DATE} 下午: 骨架", "下午发了文件给张",
             _slot_now(14).timestamp(), _slot_now(16).timestamp(), time.time()),
        )
        db.commit()
        assert cons._generate_day_digest(db, _SLOT_DATE, _day_test_llm) is not None
        before = db.execute(
            "SELECT llm_summary, created_at FROM memory_layers WHERE layer='day'"
        ).fetchone()

        assert cons._generate_day_digest(db, _SLOT_DATE, _boom_llm) is None
        after = db.execute(
            "SELECT llm_summary, created_at FROM memory_layers WHERE layer='day'"
        ).fetchone()
    finally:
        db.close()
    assert before["llm_summary"] == "当日合并稿"
    assert after["llm_summary"] == before["llm_summary"], "模型失败不该顶掉已有的日摘要"
    assert after["created_at"] == before["created_at"]
