"""近期对话流水读口单源化行为锁（tests/test_stream_msgs_single_source.py）。

2026-12-08 zhp「近期流水只有我说的、没有他说的话」根修：messages.db 全库
只有入站行（各通道出站只落 conversation_log——语音 out 2112 / 群 out 90 /
飞书私聊 out 132，messages.db out=0），旧读口「优先 messages.db，空才查
conversation_log」在实库上塌缩成只读入站，近期流水块与发送拦截加载双双
单边。锁：conversation_log（对话账本，双向全）为主源，messages.db 只作
账本缺席兜底。
"""

from __future__ import annotations

import sqlite3

import pytest


def _make_state_db(tmp_path, chat_id: str, rows: list[tuple]) -> str:
    """临时 state.db：conversation_log 表 + 指定行 (platform,direction,text,sender,ts)。"""
    db = tmp_path / "state.db"
    con = sqlite3.connect(db)
    con.execute(
        """CREATE TABLE conversation_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            platform TEXT, conversation_id TEXT, chat_type TEXT,
            direction TEXT, text TEXT, sender_name TEXT,
            created_at TEXT, meta_json TEXT DEFAULT '',
            attachments_json TEXT DEFAULT '', format TEXT DEFAULT '')"""
    )
    con.executemany(
        "INSERT INTO conversation_log (platform, conversation_id, chat_type,"
        " direction, text, sender_name, created_at) VALUES (?,?,?,?,?,?,?)",
        [(p, chat_id, "dm", d, t, s, ts) for (p, d, t, s, ts) in rows],
    )
    con.commit()
    con.close()
    return str(db)


def _stub_sources(monkeypatch, db_path: str, messages_db_rows: list[dict]):
    """messages.db 侧（domain.conversations.list_chat_messages）打桩。"""
    import infrastructure.config as cfg
    monkeypatch.setattr(cfg, "get_instance_state_db_path", lambda *a, **k: db_path)
    import domain.conversations as conv
    monkeypatch.setattr(conv, "list_chat_messages",
                        lambda chat_id, limit=10: messages_db_rows)


def test_stream_reads_conversation_log_both_directions(tmp_path, monkeypatch):
    """对话账本双向全：出站行必须进流水，不被 messages.db 入站桩短路。"""
    from domain.lifecycle.scheduler import _fetch_stream_msgs

    db = _make_state_db(tmp_path, "customer:zhp_voice", [
        ("voice", "in", "你好", "未知说话人", "2026-12-08T10:00:01+08:00"),
        ("voice", "out", "醒着呢，有事儿你说。", "小满", "2026-12-08T10:00:05+08:00"),
        ("voice", "in", "搜个新闻", "未知说话人", "2026-12-08T10:00:09+08:00"),
    ])
    # messages.db 侧只有入站（= 实库形态：旧读口在此短路，出站永远消失）
    _stub_sources(monkeypatch, db, [
        {"sender_name": "未知说话人", "text": "你好",
         "created_at": "2026-12-08T10:00:01+08:00"},
    ])
    msgs = _fetch_stream_msgs("customer:zhp_voice", limit=10)
    texts = [m["text"] for m in msgs]
    assert "醒着呢，有事儿你说。" in texts, "出站行（我说的）必须在场"
    assert "搜个新闻" in texts
    assert "你好" in texts and texts.count("你好") == 1, "不被 messages.db 桩重复带入"
    assert msgs == sorted(msgs, key=lambda m: m["created_at"]), "时间正序"


def test_fallback_to_messages_db_when_ledger_absent(tmp_path, monkeypatch):
    """对话账本无此通道 → messages.db 兜底仍生效（12-02 动机保留）。"""
    from domain.lifecycle.scheduler import _fetch_stream_msgs

    db = _make_state_db(tmp_path, "other:chat", [])   # 空账本
    fallback_rows = [
        {"sender_name": "路人", "text": "群消息",
         "created_at": "2026-12-08T11:00:00+08:00"},
    ]
    _stub_sources(monkeypatch, db, fallback_rows)
    msgs = _fetch_stream_msgs("customer:zhp_voice", limit=10)
    assert [m["text"] for m in msgs] == ["群消息"], "账本缺席走兜底"


def test_voice_row_read_side_truncation_kept(tmp_path, monkeypatch):
    """voice 行 2000 裁剪（FR-018/019）在读口保持。"""
    from domain.lifecycle.scheduler import _fetch_stream_msgs

    long_text = "长" * 3000
    db = _make_state_db(tmp_path, "customer:zhp_voice", [
        ("voice", "out", long_text, "小满", "2026-12-08T10:00:05+08:00"),
    ])
    _stub_sources(monkeypatch, db, [])
    msgs = _fetch_stream_msgs("customer:zhp_voice", limit=10)
    assert len(msgs[0]["text"]) == 2000, "voice 行读侧 2000 裁剪不回退"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
