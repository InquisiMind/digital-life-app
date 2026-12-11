"""自家发送的台账：按会话记住我们发过的每一条字。

监听要分清两件事。「这条字是谁的」是台账问题——查这张表，发过就是我们的，没有时间窗，
盲区跨多久都不变味（12-11 实证：02:47 自家测试消息 10:25 被当新动静叫醒了 agent，
根源是旧发件箱按时间过期，窗比盲区短就拦不住）；「这条字是不是新来的」是结构信号
（角标增量、气泡尾巴、时间列）的事，不归台账管——收到的消息不能按"见过就不报"去重，
同一句话发两遍会吞掉真的第二条。别人的同文消息不进这张表，也永远不该被它吞掉。
"""

from __future__ import annotations

import difflib
import json
import threading
from pathlib import Path

CAPACITY_PER_CHAT = 64
"""每个会话最多记这么多条：容量界，不是时间界。最老的挤出去——这是给误标留的逃生口，
不是按时间翻篇。"""

MATCH_CONTAIN_CHARS = 8
"""去省略号后互相包含的最短字数。"""
MATCH_PREFIX_CHARS = 12
"""前缀相似度比对的最短字数。"""
MATCH_PREFIX_RATIO = 0.8


def texts_match(snippet: str, sent: str) -> bool:
    """比对要扛四件事（12-09 真漏过三条）：CV 识别噪字；行预览被截断（尾部 …、
    OCR 掉尾连省略号都没有）；自己消息的行预览不带「我：」，split_sender 会从正文里
    的第一个冒号把它从中间剁开，剁出的碎尾巴对不上原文；短消息整段都进不了长的
    字数门。所以：整段相等、去省略号后互相包含（≥8 字）、或前缀足够像（≥12 字 ≥0.8）。"""
    if snippet == sent:
        return True
    core = snippet.replace("…", "").replace("...", "").strip()
    if not core:
        return False
    if len(core) >= MATCH_CONTAIN_CHARS and (core in sent or sent in core):
        return True
    if len(core) >= MATCH_PREFIX_CHARS:
        if difflib.SequenceMatcher(None, core, sent[: len(core)]).ratio() >= MATCH_PREFIX_RATIO:
            return True
        return difflib.SequenceMatcher(None, core, sent).ratio() >= MATCH_PREFIX_RATIO
    return False


class SentLedger:
    """线程安全：add 在发送路的线程里调，has 在监听线程里调。"""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._chats: dict[str, list[str]] = self._load(path)

    def add(self, chat: str, text: str) -> None:
        text = (text or "").strip()
        if not chat or not text:
            return
        with self._lock:
            entries = self._chats.setdefault(chat, [])
            if text not in entries:
                entries.append(text)
                del entries[:-CAPACITY_PER_CHAT]
            self._save()

    def has(self, chat: str, text: str) -> bool:
        """这个会话里，这段字是不是我们发过的。模糊比对见 texts_match。"""
        snippet = (text or "").strip()
        if not chat or not snippet:
            return False
        with self._lock:
            entries = list(self._chats.get(chat, ()))
        return any(texts_match(snippet, sent) for sent in entries)

    def has_exact(self, chat: str, text: str) -> bool:
        """严格同文（不模糊）：给读回认左右用——标错一侧会骗到读的人，必须字字对上。"""
        with self._lock:
            entries = self._chats.get(chat, ())
        return (text or "").strip() in entries

    # ---- 落盘 --------------------------------------------------------------------------------

    def _load(self, path: Path | None) -> dict[str, list[str]]:
        if path is None:
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        chats = data.get("chats") if isinstance(data, dict) else None
        if not isinstance(chats, dict):
            return {}
        return {str(chat): [str(t) for t in texts if str(t)]
                for chat, texts in chats.items() if isinstance(texts, list)}

    def _save(self) -> None:
        if self._path is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps({"chats": self._chats}, ensure_ascii=False) + "\n", encoding="utf-8")
            tmp.replace(self._path)
        except OSError:
            pass  # 记不进盘只丢重启后的台账，不丢在线判定
