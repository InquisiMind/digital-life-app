"""session JSON 镜像后台写行为锁（2026-12-23 zhp「0.5 秒以内都不可接受」）。

前端「原始会话」页读的是这份 JSON（`/sessions/{id}/raw` 直接 FileResponse、
`/full` 读它再归一化），但模型一个字都不读。以前**每轮**同步整份重写
（真机 5809 条 session：拉库 31ms + 序列化 16ms + 写盘 4ms），压在唤醒
关键路径上。锁四件事：
  1. `_write_log` 提交即返回（不拉库、不序列化、不写盘）；
  2. 后台真的把文件写出来，内容 = DB 镜像（tool_calls 解析回结构、reasoning 带出）；
  3. 同一文件只写最新一版（连提多次 → 落盘一份、内容是最新的）；
  4. 原子落盘：留下的只有正式文件，没有 .tmp 残骸；DB 读不到时退回内存稿。
"""
from __future__ import annotations

import json
import sqlite3
import time as _t

from infrastructure.ai import agent as agent_mod
from infrastructure.ai.session_db import SessionDB


def _drain(timeout=5.0):
    agent_mod._flush_session_logs(timeout)


def _new_agent(tmp_path, db: SessionDB, sid: str):
    ag = object.__new__(agent_mod.AIAgent)
    ag.session_db = db
    ag.session_id = sid
    ag.session_log_file = tmp_path / f"{sid}.json"
    return ag


def _db(tmp_path) -> SessionDB:
    db = SessionDB(tmp_path / "state.db")
    db.create_session("s1", source="test")
    db.advance_segment("s1")
    return db


def test_write_log_returns_immediately(tmp_path):
    """提交本身不拉库、不写盘（20 万字符的内存稿也只排队）。"""
    db = _db(tmp_path)
    ag = _new_agent(tmp_path, db, "s1")
    big = [{"role": "user", "content": "字" * 200_000}]
    t0 = _t.perf_counter()
    ag._write_log(big)
    elapsed = _t.perf_counter() - t0
    assert elapsed < 0.02, f"提交阻塞了 {elapsed:.3f}s（应立刻返回）"
    assert not ag.session_log_file.exists()      # 还没写（后台在写）
    _drain(10.0)
    assert ag.session_log_file.exists()


def test_background_write_mirrors_db(tmp_path):
    """内容 = DB 镜像：tool_calls 解析回结构、tool_name→name、reasoning 带出。"""
    db = _db(tmp_path)
    tc = [{"id": "c1", "type": "function", "function": {"name": "terminal", "arguments": "{}"}}]
    db.append_message("s1", "user", "在吗")
    db.append_message("s1", "assistant", None, tool_calls=tc, reasoning="先看一眼")
    db.append_message("s1", "tool", '{"ok":true}', tool_name="terminal", tool_call_id="c1")
    ag = _new_agent(tmp_path, db, "s1")
    ag._write_log([])                            # 内存稿是空的——应完全以 DB 为准
    _drain()
    data = json.loads(ag.session_log_file.read_text(encoding="utf-8"))
    rows = data["messages"]
    assert [r["role"] for r in rows] == ["user", "assistant", "tool"]
    assert rows[1]["tool_calls"][0]["function"]["name"] == "terminal"
    assert rows[1]["reasoning"] == "先看一眼"
    assert rows[2]["name"] == "terminal" and rows[2]["tool_call_id"] == "c1"


def test_repeated_submits_keep_only_latest(tmp_path):
    """连提多次（每轮都写）→ 落盘的是最新一版，不留中间版。"""
    db = _db(tmp_path)
    ag = _new_agent(tmp_path, db, "s1")
    db.append_message("s1", "user", "第一句")
    ag._write_log([])
    db.append_message("s1", "user", "第二句")
    ag._write_log([])
    db.append_message("s1", "user", "第三句")
    ag._write_log([])
    _drain()
    data = json.loads(ag.session_log_file.read_text(encoding="utf-8"))
    assert data["messages"][-1]["content"] == "第三句"
    assert len(list(tmp_path.glob("*.tmp"))) == 0     # 原子落盘：无残骸


def test_falls_back_to_memory_when_db_unavailable(tmp_path):
    """DB 读不到（session_id 空/库空）→ 用提交时的内存稿，别写空文件。"""
    ag = object.__new__(agent_mod.AIAgent)
    ag.session_db = None
    ag.session_id = ""
    ag.session_log_file = tmp_path / "mem.json"
    ag._write_log([{"role": "user", "content": "只有内存"}])
    _drain()
    data = json.loads(ag.session_log_file.read_text(encoding="utf-8"))
    assert data["messages"][0]["content"] == "只有内存"


def test_get_messages_restore_flag_keeps_segment_state(tmp_path):
    """镜像读者不许动写侧段号：restore_segment=False 是纯读。"""
    db = _db(tmp_path)
    db.append_message("s1", "user", "第一句")
    db._current_segment.pop("s1", None)          # 模拟另一实例冷启动
    db.get_messages("s1", restore_segment=False)
    assert "s1" not in db._current_segment
    db.get_messages("s1")                        # 默认仍恢复（写侧语义不变）
    assert db._current_segment["s1"] == 1
