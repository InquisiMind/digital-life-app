"""流水读口单一来源锁（tests/test_stream_msgs_single_source.py）。

演进账：12-08 晨「近期流水只有我说的」→ 读口倒置（conversation_log 主源，
当日 aa2a817）；同日账本归一（zhp 拍板 conversation_log 并入 messages.db）
→ 本锁改锁终态：_fetch_stream_msgs 只认 messages.db 一本账，双方向齐全；
旧账本由 migration 回填进新账（幂等 cl_ refs + 配对去重 + 布局闸）。
"""

from __future__ import annotations

import json
import sqlite3

import pytest


def _redirect(monkeypatch, tmp_path):
    """统一账本重定向到 tmp（测试钩子；布局闸使迁移器不捞真实机器库）。"""
    import domain.messages as dm

    monkeypatch.setattr(dm, "_INSTANCE_DATA_PATH_OVERRIDE", tmp_path)


def _seed_via_log(rows):
    """经兼容委托写账（= 生产写路的真实路径）。"""
    from domain.messages import log_conversation

    for r in rows:
        log_conversation(
            platform=r["platform"], conversation_id=r["chat_id"],
            chat_type=r.get("chat_type", "dm"), direction=r["direction"],
            text=r["text"], sender_name=r.get("sender_name", ""),
        )


def test_stream_single_source_both_directions(monkeypatch, tmp_path):
    """统一账本双向齐全：出站行（我说的）与入站行同源在场，时间正序。"""
    _redirect(monkeypatch, tmp_path)
    _seed_via_log([
        {"platform": "voice", "chat_id": "customer:zhp_voice", "direction": "in",
         "text": "你好", "sender_name": "未知说话人"},
        {"platform": "voice", "chat_id": "customer:zhp_voice", "direction": "out",
         "text": "醒着呢，有事儿你说。", "sender_name": "小满"},
        {"platform": "voice", "chat_id": "customer:zhp_voice", "direction": "in",
         "text": "搜个新闻", "sender_name": "未知说话人"},
    ])
    from domain.lifecycle.scheduler import _fetch_stream_msgs

    msgs = _fetch_stream_msgs("customer:zhp_voice", limit=10)
    texts = [m["text"] for m in msgs]
    assert "醒着呢，有事儿你说。" in texts, "出站行（我说的）必须在场"
    assert "搜个新闻" in texts and "你好" in texts
    assert msgs == sorted(msgs, key=lambda m: m["created_at"]), "时间正序"


def test_stream_voice_row_read_side_truncation_kept(monkeypatch, tmp_path):
    """voice 行 2000 裁剪（FR-018/019）在读口保持。"""
    _redirect(monkeypatch, tmp_path)
    _seed_via_log([
        {"platform": "voice", "chat_id": "customer:zhp_voice", "direction": "out",
         "text": "长" * 3000, "sender_name": "小满"},
    ])
    from domain.lifecycle.scheduler import _fetch_stream_msgs

    msgs = _fetch_stream_msgs("customer:zhp_voice", limit=10)
    assert len(msgs[0]["text"]) == 2000, "voice 行读侧 2000 裁剪不回退"


def test_migration_backfills_old_ledger_idempotent(monkeypatch, tmp_path):
    """旧 conversation_log 回填进统一账本：幂等（cl_ refs）、配对去重、
    双向落位。布局闸要求旧 state.db 与新 messages.db 同目录。"""
    from domain.messages.migration import migrate_conversation_log

    # 同目录布局：tmp 下既有 messages.db（含一条配对入站行）与 state.db
    # 旧账（两条：一条与 messages 重复、一条出站独有）
    old = sqlite3.connect(str(tmp_path / "state.db"))
    old.execute(
        "CREATE TABLE conversation_log (id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " platform TEXT, conversation_id TEXT, chat_type TEXT, direction TEXT,"
        " text TEXT, sender_name TEXT, created_at TEXT, meta_json TEXT DEFAULT '',"
        " attachments_json TEXT DEFAULT '[]', format TEXT DEFAULT '')"
    )
    old.executemany(
        "INSERT INTO conversation_log (platform, conversation_id, chat_type,"
        " direction, text, sender_name, created_at) VALUES (?,?,?,?,?,?,?)",
        [
            ("voice", "customer:zhp_voice", "dm", "in", "配对行（messages 已有）",
             "未知说话人", "2026-12-08T10:00:01.000+08:00"),
            ("voice", "customer:zhp_voice", "dm", "out", "旧账独有的出站行",
             "小满", "2026-12-08T10:00:05.000+08:00"),
        ],
    )
    old.commit()
    old.close()

    import domain.messages as dm
    monkeypatch.setattr(dm, "_INSTANCE_DATA_PATH_OVERRIDE", tmp_path)
    # 旧账路径必须与测试布局一致（否则 ContextVar 解析到真实机器库 → 布局闸）
    monkeypatch.setattr(
        "infrastructure.config.get_instance_state_db_path",
        lambda: tmp_path / "state.db")
    # 配对行裸 SQL 播种（不走 record_message——它的 _ensure_schema 尾钩会把
    # 迁移先跑完，后面的直接调用就只剩空账）
    conn = sqlite3.connect(str(tmp_path / "messages.db"))
    conn.execute(
        "CREATE TABLE IF NOT EXISTS messages ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, direction TEXT,"
        " source TEXT, chat_id TEXT, platform_sender TEXT DEFAULT '',"
        " sender_name TEXT DEFAULT '', sender_role TEXT DEFAULT '',"
        " text TEXT, msg_ref TEXT DEFAULT '', platform TEXT DEFAULT '',"
        " chat_type TEXT DEFAULT '', meta_json TEXT DEFAULT '',"
        " attachments_json TEXT DEFAULT '', format TEXT DEFAULT '',"
        " UNIQUE (source, msg_ref))"
    )
    conn.execute(
        "INSERT INTO messages (ts, direction, source, chat_id, sender_name,"
        " sender_role, text, msg_ref, platform, chat_type)"
        " VALUES ('2026-12-08T10:00:01.000+08:00','in','customer',"
        "'customer:zhp_voice','未知说话人','human','配对行（messages 已有）','pair-1','voice','dm')"
    )
    conn.commit()
    conn.close()

    stats = migrate_conversation_log()
    assert stats["imported"] == 1, f"只导入独有行：{stats}"
    assert stats["skipped_paired"] == 1, f"配对行对账跳过：{stats}"

    # 幂等：重跑零新增
    stats2 = migrate_conversation_log()
    assert stats2["imported"] == 0, f"重跑不得重复导入：{stats2}"

    # 读口可见双向（含迁移来的出站行）
    from domain.lifecycle.scheduler import _fetch_stream_msgs

    msgs = _fetch_stream_msgs("customer:zhp_voice", limit=10)
    texts = [m["text"] for m in msgs]
    assert "旧账独有的出站行" in texts, "迁移行必须进读口"
    assert "配对行（messages 已有）" in texts and texts.count("配对行（messages 已有）") == 1


def test_migration_layout_guard_never_touches_real_machine_db(monkeypatch, tmp_path):
    """布局闸：messages.db 与 state.db 不同目录（测试重定向）→ 不捞
    ContextVar 解析到的真实机器旧账，直接落 done marker。"""
    from domain.messages.migration import migrate_conversation_log

    import domain.messages as dm
    monkeypatch.setattr(dm, "_INSTANCE_DATA_PATH_OVERRIDE", tmp_path)
    # 旧账路径落在别的目录（父目录不同 → 布局闸必须拦，不许捞）
    monkeypatch.setattr(
        "infrastructure.config.get_instance_state_db_path",
        lambda: tmp_path / "elsewhere" / "state.db")
    stats = migrate_conversation_log()
    assert stats["imported"] == 0
    conn = sqlite3.connect(str(tmp_path / "messages.db"))
    try:
        marker = conn.execute(
            "SELECT value FROM _ledger_meta WHERE key='conversation_log_imported'"
        ).fetchone()
    finally:
        conn.close()
    assert marker and marker[0] == "done", "布局不一致必须落 done（防反复探测）"



def test_migration_preserves_original_created_at(monkeypatch, tmp_path):
    """迁移 ts 保留锁（12-08 活库缺陷回归）：搬运行必须带原账 created_at，
    绝不许盖成迁移时刻——历史行的时序是事实，盖了=伪造历史（读投影会把
    几年历史叠到同一天，12-08 活库 2432 行实锤）。"""
    from domain.messages.migration import migrate_conversation_log

    old = sqlite3.connect(str(tmp_path / "state.db"))
    old.execute(
        "CREATE TABLE conversation_log (id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " platform TEXT, conversation_id TEXT, chat_type TEXT, direction TEXT,"
        " text TEXT, sender_name TEXT, created_at TEXT, meta_json TEXT DEFAULT '',"
        " attachments_json TEXT DEFAULT '[]', format TEXT DEFAULT '')"
    )
    old.executemany(
        "INSERT INTO conversation_log (platform, conversation_id, chat_type,"
        " direction, text, sender_name, created_at) VALUES (?,?,?,?,?,?,?)",
        [
            ("voice", "customer:zhp_voice", "dm", "out",
             "去年的行", "小满", "2026-01-15T09:30:00.000+08:00"),
            ("voice", "customer:zhp_voice", "dm", "in",
             "上月的行", "未知说话人", "2026-11-20T14:00:00.000+08:00"),
        ],
    )
    old.commit()
    old.close()

    import domain.messages as dm
    monkeypatch.setattr(dm, "_INSTANCE_DATA_PATH_OVERRIDE", tmp_path)
    monkeypatch.setattr(
        "infrastructure.config.get_instance_state_db_path",
        lambda: tmp_path / "state.db")

    stats = migrate_conversation_log()
    assert stats["imported"] == 2, stats

    conn = sqlite3.connect(str(tmp_path / "messages.db"))
    try:
        rows = dict(conn.execute(
            "SELECT text, ts FROM messages WHERE source='chlog'").fetchall())
    finally:
        conn.close()
    assert rows["去年的行"] == "2026-01-15T09:30:00.000+08:00", (
        f"迁移行 ts 必须保留原账 created_at：{rows}")
    assert rows["上月的行"] == "2026-11-20T14:00:00.000+08:00", rows



if __name__ == "__main__":
    pytest.main([__file__, "-v"])
