#!/usr/bin/env python3
"""操作现场联想的存放处——词频账本与在场经验索引。

op_recall.py 是纯函数；这里管会变的两样东西：

  · 操作词频：她每用一次工具，把这一步的特征词各记一笔「在多少步操作里出现过」。
    权重（少见程度）从这里来。存实例目录下 data/memories/op_lex.json（原子替换；
    只记词和次数，不记任何操作内容）。
  · 在场经验的索引：经验全集里还在场的那部分（rule / lesson / insight / fact /
    knowledge / project），每条用「什么时候提醒我」行（没有就退回开头第一句，
    op_recall.key_text）做钥匙，只读记忆库，几分钟刷新一次。

读取：一步失败之后，拿这一步去比，第一名够分就交给调用方注入。一醒里同一条经验
只带一次；别的路已经带过的不再带。不走文字闸，不调模型。

开关：DL_OP_RECALL=1 才启用；默认关 = 所有入口回空、不建文件。
关开关、删文件即可完全退回——不碰记忆库。
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from . import op_recall, step_fact

logger = logging.getLogger("domain.memory.recall.unified.op_recall_store")

_VERSION = 1
_SIDECAR = "op_lex.json"
_REFRESH_S = 300.0        # 在场经验的索引多久重读一次记忆库
_SAVE_INTERVAL_S = 30.0   # 词频落盘最多这么密（只丢最近几十秒的计数，无碍）
_MAX_VOCAB = 200_000      # 词表太大时丢掉只出现过一次的词（它们的权重和没出现过差不多）

_SRC_PH = ",".join("?" * len(op_recall.COG_SOURCES))
_DEAD_PH = ",".join("?" * len(step_fact.DEAD_STATES))
_DOCS_SQL = (
    "SELECT id, text, source, created_at, horizon FROM chunks "
    f"WHERE source IN ({_SRC_PH}) AND text IS NOT NULL "
    f"AND (cognition_state IS NULL OR cognition_state NOT IN ({_DEAD_PH}))"
)

_STORES: dict[str, "OpRecallStore"] = {}
_STORES_LOCK = threading.Lock()


def _get_db() -> sqlite3.Connection:
    from domain.memory.memory.recall.vector import _get_db as _vector_db

    return _vector_db()


def enabled() -> bool:
    return step_fact.enabled()


def sidecar_path(instance_id: str) -> Path | None:
    """侧文件位置（只算路径，不建目录）。没有实例 id → None。"""
    if not instance_id:
        return None
    from infrastructure.config import get_instance_dir

    return Path(get_instance_dir(instance_id)) / "data" / "memories" / _SIDECAR


def get_store(instance_id: str) -> "OpRecallStore | None":
    """取本实例的词频账本。开关关 / 没有实例 id → None（调用方据此零行为）。"""
    if not enabled() or not instance_id:
        return None
    path = sidecar_path(instance_id)
    if path is None:
        return None
    with _STORES_LOCK:
        store = _STORES.get(instance_id)
        if store is None:
            store = OpRecallStore(path)
            _STORES[instance_id] = store
        return store


def reset_stores() -> None:
    """测试与离线回放用：清掉进程内单例。"""
    with _STORES_LOCK:
        for st in _STORES.values():
            st.flush()
        _STORES.clear()


class OpRecallStore:
    """词频账本 + 在场经验索引。一个实例一个；一个实例同一时刻只有一个醒在跑。"""

    def __init__(self, path: Path, clock: Callable[[], float] | None = None) -> None:
        self._path = Path(path)
        self._clock = clock or time.time
        self._n = 0                       # 见过多少步操作
        self._df: Counter[str] = Counter()  # 每个词在多少步操作里出现过
        self._dirty = False
        self._saved_at = float("-inf")
        self._wake: str | None = None
        self._cued: set[int] = set()      # 本醒已经带过的经验
        self._last: tuple[str, str] | None = None   # 本醒最后一步：(工具名, 返回)
        self._docs: dict[int, tuple[Counter[str], int, dict[str, Any]]] = {}
        self._post: dict[str, list[int]] = defaultdict(list)   # 词 → 含它的经验 id
        self._avg = 1.0
        self._docs_at = float("-inf")
        self._load()

    @property
    def last_op(self) -> tuple[str, str] | None:
        return self._last

    @property
    def n_ops(self) -> int:
        return self._n

    def begin_wake(self, wake_id: str) -> None:
        """换了醒 → 「本醒带过的」清零。"""
        if wake_id != self._wake:
            self._wake = wake_id
            self._cued.clear()
            self._last = None

    def note(self, tool: str, content: str | None, arguments: Any = None) -> None:
        """记一步操作：词频各加一笔，并记住这是最后一步（失败后拿它去比）。"""
        for t in set(op_recall.weight_tokens(tool, content, arguments)):
            self._df[t] += 1
        self._n += 1
        self._last = (tool, content or "")
        self._dirty = True
        self._save(throttled=True)

    def refresh(self) -> None:
        """现在就重读在场经验（写完经验后可以催一下；平时几分钟一次）。"""
        self._refresh(force=True)

    def lookup(self, exclude: Iterable[int] = ()) -> list[dict[str, Any]]:
        """最后一步失败了 → 找和这次返回最对得上的那条经验（钥匙 = 触发条件行）。

        只认第一名：不够分 → 空；第一名本醒已经带过（或别的路刚带过）→ 也空——不退而求
        其次带第二名（回放里退而求其次带出来的全是相干的）。
        """
        if self._last is None:
            return []
        tool, content = self._last
        if step_fact.verdict(content, None, tool=tool) != step_fact.FAIL:
            return []
        self._refresh()
        acc: dict[int, float] = defaultdict(float)
        for t in set(op_recall.query_tokens(tool, content)):
            w = op_recall.idf(self._n, self._df[t])
            if w <= 0.0:
                continue
            for cid in self._post.get(t, ()):
                counts, doc_len, _meta = self._docs[cid]
                acc[cid] += w * op_recall.tf_norm(counts[t], doc_len, self._avg)
        if not acc:
            return []
        score, cid = max(((s, c) for c, s in acc.items()), key=lambda x: (x[0], -x[1]))
        if score < op_recall.MIN_SCORE or cid in self._cued or cid in set(exclude):
            return []
        self._cued.add(cid)
        _counts, _doc_len, meta = self._docs[cid]
        row = dict(meta)
        row["chunk_id"] = cid
        return [row]

    def flush(self) -> None:
        self._save(force=True)

    # ── 内部 ──

    def _refresh(self, force: bool = False) -> None:
        now = self._clock()
        if not force and self._docs and now - self._docs_at < _REFRESH_S:
            return
        try:
            db = _get_db()
            try:
                rows = db.execute(_DOCS_SQL, op_recall.COG_SOURCES + step_fact.DEAD_STATES).fetchall()
            finally:
                db.close()
        except Exception:
            logger.debug("op recall refresh docs failed", exc_info=True)
            self._docs_at = now
            return
        docs: dict[int, tuple[Counter[str], int, dict[str, Any]]] = {}
        post: dict[str, list[int]] = defaultdict(list)
        total = 0
        for r in rows:
            try:
                cid, text = int(r[0]), str(r[1] or "")
                source, created_at, horizon = r[2], r[3], r[4]
            except (TypeError, ValueError, IndexError):
                continue
            key = op_recall.key_text(text)
            counts = Counter(op_recall.tokenize(key))
            doc_len = sum(counts.values())
            if not doc_len:
                continue
            docs[cid] = (counts, doc_len, {"text": text, "source": source, "created_at": created_at,
                                           "horizon": horizon, "routes": ["vector"]})
            total += doc_len
            for t in counts:
                post[t].append(cid)
        self._docs, self._post = docs, post
        self._avg = total / len(docs) if docs else 1.0
        self._docs_at = now

    def _load(self) -> None:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict) or not isinstance(data.get("df"), dict):
            return
        try:
            self._n = max(int(data.get("n") or 0), 0)
        except (TypeError, ValueError):
            self._n = 0
        self._df = Counter({t: c for t, c in data["df"].items()
                            if isinstance(t, str) and isinstance(c, int) and c > 0})

    def _save(self, *, force: bool = False, throttled: bool = False) -> None:
        if not self._dirty and not force:
            return
        if throttled and self._clock() - self._saved_at < _SAVE_INTERVAL_S:
            return
        df = self._df
        if len(df) > _MAX_VOCAB:
            df = Counter({t: c for t, c in df.items() if c > 1})
            self._df = df               # 内存里也瘦下来（只出现过一次的词，权重和没出现过差不多）
        tmp = self._path.with_suffix(".tmp")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps({"v": _VERSION, "n": self._n, "df": dict(df)}, ensure_ascii=False),
                           encoding="utf-8")
            os.replace(tmp, self._path)
            self._dirty = False
            self._saved_at = self._clock()
        except OSError:
            logger.debug("op recall save failed", exc_info=True)


__all__ = ["OpRecallStore", "enabled", "get_store", "reset_stores", "sidecar_path"]
