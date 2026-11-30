"""SQLite 存储（WAL）——模块唯一的数据访问点（计划决策：规格/运行态/话语/收件箱/客观记录）。

所有表存 JSON 文本或简单列；Store 用一把线程锁串行化写，读多写少足够。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

_SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (
  k TEXT PRIMARY KEY,
  v TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS residents (
  rid TEXT PRIMARY KEY,
  iid TEXT NOT NULL,
  name TEXT NOT NULL,
  state TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS utterances (
  seq INTEGER PRIMARY KEY,
  speaker TEXT NOT NULL,
  speaker_name TEXT NOT NULL,
  loc TEXT NOT NULL,
  mode TEXT NOT NULL,
  text TEXT NOT NULL,
  day INTEGER NOT NULL,
  phase TEXT NOT NULL,
  ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS inbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  rid TEXT NOT NULL,
  front INTEGER NOT NULL DEFAULT 0,
  item TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS log (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  entry TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_inbox_rid ON inbox(rid);
"""


class Store:
    def __init__(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(db_path), check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(_SCHEMA)
        self._db.commit()
        self._lock = threading.RLock()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # ── kv（规格文本 / 世界态 / 时钟 / 用户角色 / 游戏秒水位） ──

    def kv_get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self._db.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def kv_set(self, key: str, value: Any) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                (key, json.dumps(value, ensure_ascii=False)))
            self._db.commit()

    def kv_del(self, key: str) -> None:
        with self._lock:
            self._db.execute("DELETE FROM kv WHERE k=?", (key,))
            self._db.commit()

    # ── 居民 ──

    def put_resident(self, rid: str, iid: str, name: str, state: dict) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO residents(rid,iid,name,state) VALUES(?,?,?,?) "
                "ON CONFLICT(rid) DO UPDATE SET iid=excluded.iid, name=excluded.name, state=excluded.state",
                (rid, iid, name, json.dumps(state, ensure_ascii=False)))
            self._db.commit()

    def get_resident(self, rid: str) -> dict | None:
        with self._lock:
            row = self._db.execute("SELECT state FROM residents WHERE rid=?", (rid,)).fetchone()
        return json.loads(row[0]) if row else None

    def resident_iid(self, rid: str) -> str:
        with self._lock:
            row = self._db.execute("SELECT iid FROM residents WHERE rid=?", (rid,)).fetchone()
        return row[0] if row else ""

    def residents_by_iid(self) -> dict[str, str]:
        """iid → rid（工具调用身份映射，FR-046）。"""
        with self._lock:
            rows = self._db.execute("SELECT iid, rid FROM residents").fetchall()
        return {r[0]: r[1] for r in rows}

    def all_residents(self) -> dict[str, dict]:
        with self._lock:
            rows = self._db.execute("SELECT rid, state FROM residents").fetchall()
        return {r[0]: json.loads(r[1]) for r in rows}

    def clear_residents(self) -> None:
        with self._lock:
            self._db.execute("DELETE FROM residents")
            self._db.commit()

    # ── 话语（FR-019 客观原话） ──

    def add_utterance(self, utt: dict) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO utterances(seq,speaker,speaker_name,loc,mode,text,day,phase,ts) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (utt["seq"], utt["speaker_rid"], utt.get("speaker_name", ""),
                 utt["loc"], utt["mode"], utt["text"], utt["day"], utt["phase"],
                 utt.get("ts", time.time())))
            self._db.commit()

    def utterances_since(self, since_seq: int = 0, limit: int = 200) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT seq,speaker,speaker_name,loc,mode,text,day,phase FROM utterances "
                "WHERE seq>? ORDER BY seq LIMIT ?", (since_seq, limit)).fetchall()
        return [dict(zip(("seq", "speaker_rid", "speaker_name", "loc", "mode",
                          "text", "day", "phase"), r)) for r in rows]

    # ── 收件箱（投递失败留队补发，FR-045 边缘） ──

    def push_inbox(self, rid: str, payload: dict, front: bool = False) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO inbox(rid,front,item) VALUES(?,?,?)",
                (rid, 1 if front else 0, json.dumps(payload, ensure_ascii=False)))
            self._db.commit()

    def peek_inbox(self, rid: str | None = None, limit: int = 100) -> list[tuple[int, str, dict]]:
        q = "SELECT id, rid, item FROM inbox"
        args: tuple = ()
        if rid:
            q += " WHERE rid=?"
            args = (rid,)
        q += " ORDER BY front DESC, id LIMIT ?"
        with self._lock:
            rows = self._db.execute(q, (*args, limit)).fetchall()
        return [(r[0], r[1], json.loads(r[2])) for r in rows]

    def pop_inbox(self) -> tuple[str, dict] | None:
        """取最旧一条（优先前台即时件）。取走不删——发送成功才 ack。"""
        with self._lock:
            row = self._db.execute(
                "SELECT id, rid, item FROM inbox ORDER BY front DESC, id LIMIT 1").fetchone()
        if row is None:
            return None
        return row[1], json.loads(row[2])

    def ack_inbox(self, item_id: int) -> None:
        with self._lock:
            self._db.execute("DELETE FROM inbox WHERE id=?", (item_id,))
            self._db.commit()

    def drop_inbox(self, rid: str | None = None) -> None:
        with self._lock:
            if rid:
                self._db.execute("DELETE FROM inbox WHERE rid=?", (rid,))
            else:
                self._db.execute("DELETE FROM inbox")
            self._db.commit()

    # ── 客观记录（导演视角用，FR-044） ──

    def add_log(self, entry: dict) -> None:
        with self._lock:
            self._db.execute("INSERT INTO log(ts,entry) VALUES(?,?)",
                             (time.time(), json.dumps(entry, ensure_ascii=False)))
            self._db.commit()

    def recent_log(self, limit: int = 200) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT entry FROM log ORDER BY seq DESC LIMIT ?", (limit,)).fetchall()
        return [json.loads(r[0]) for r in rows]

    def clear_log(self) -> None:
        with self._lock:
            self._db.execute("DELETE FROM log")
            self._db.commit()

    # ── 一局清场（reset/restart） ──

    def clear_run(self, keep_residents: bool) -> None:
        """世界态/时钟/话语/收件箱/记录清零；restart 时居民表也清（记忆随实例重建）。"""
        with self._lock:
            for key in ("world", "clock", "user", "last_total", "utt_seq", "spec_text"):
                self._db.execute("DELETE FROM kv WHERE k=?", (key,))
            self._db.execute("DELETE FROM utterances")
            self._db.execute("DELETE FROM inbox")
            self._db.execute("DELETE FROM log")
            if not keep_residents:
                self._db.execute("DELETE FROM residents")
            self._db.commit()
