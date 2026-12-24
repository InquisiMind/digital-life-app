"""对话流水的读口与渲染（2026-12-24 自 scheduler 抽出，中立模块）。

为什么单独一个模块：中期之前这块住在 `domain.lifecycle.scheduler` 里，而
`infrastructure.ai.agent` 在**会话中途投递**事件时也要刷新流水——agent 反向
依赖 scheduler 会绕出环（scheduler 里 `from infrastructure.ai import AIAgent`
是函数级 import，勉强能跑，但那是巧合，不是结构）。所以把「读账本 + 渲染成
注入正文」这两件事收到这里：scheduler（唤醒装配）与 agent（中途投递）都只
依赖本模块，谁也不依赖谁。

语义（zhp 2026-12-24 定的五条，原文见 scheduler 侧旧注释）：
  1. 流水 = 这条通道**最近 N 条**（含本次会话内双方的话）；
  2. 不拿会话开始时刻（T0）当边界，投递水位也不当边界；
  3. 与事件不重复：事件自己带进来的那几句用文本键精确排掉；
  4. 每次注入都刷新（不做「同 session 只引导一次」）；
  5. 贴在最新事件正上方。

本模块里的函数都是**纯读**（除了读账本本身），可以放进并行池。
"""
from __future__ import annotations

import logging
from typing import Callable

from domain.wake_envelope import SILENT_PREAMBLE

logger = logging.getLogger(__name__)

# 静默期汇总行的开头（voice/silent.compose_wake_summary）。这类行是「整段背景
# +当前情况」的复合体，不是一句对话——它已随事件整块送达，再进流水就是把同一
# 坨内容复述一遍。字样与生成方同源：domain/wake_envelope.py（2026-12-24 收口）。
SILENT_SUMMARY_HEAD = SILENT_PREAMBLE

STREAM_LIMIT = 50
"""流水带几条（2026-12-24 zhp 定：12 → 50 条）。

原因：连续对话 10 轮以上时，任取一次唤醒都要能看到这 10 轮内双方的话；12 条
（约 6 轮往来）不够，实测浩普要求「多三四十条」→ 50 条。按条数截，**不加时间
窗**（zhp 12-24 10:15：「反正每个都有时间戳」）——宁可多给，模型自己挑重点。
token 代价：语音一行 20-50 字，50 条约 1.5-2.5k 字，跟系统提示比不大。"""

CARRIED_KEY_CHARS = 40
"""事件携带文本的比对前缀长度。太短会把别的话认成同一句，太长则被后到的
补字/断句差异挡住（实测：「要么你可以安静了，我在看」vs 账本「…我在看电影」）。"""


def is_voice_chat(channel: str) -> bool:
    """这条通道是不是语音窗（流水该跟语音通道走——2026-12-24）。

    认两族：主人的 `customer:{X}_voice`（is_voice_channel）与客户来电的
    `customer:{cid}`（is_voice_window_channel），外加遗留的 `voice_local_speaker`。
    """
    chan = (channel or "").strip()
    if not chan:
        return False
    if chan == "voice_local_speaker":
        return True
    try:
        from domain.messages import is_voice_channel, is_voice_window_channel

        return is_voice_channel(chan) or is_voice_window_channel(chan)
    except Exception:
        return chan.startswith("customer:")


def strip_speaker_prefix(text: str) -> str:
    """去掉行首的「说话人：」前缀再做比对（2026-12-24 真机实测）。

    事件体的 transcript 带说话人前缀（`说话人：表示，现在就表示。`、`浩普：…`），
    账本里的正文不带（`表示，现在就表示。`）。不剥前缀，两边永远对不上，
    事件那句就会在流水里再出现一遍。
    """
    body = (text or "").strip()
    pos = body.find("：")
    if 0 < pos <= 8:
        tail = body[pos + 1:].strip()
        if tail:
            return tail
    return body


def carried_hit(text: str, keys: set | None) -> bool:
    """这句是不是本次事件已经带进 prompt 的那一句（剥前缀后前缀互相包含即算）。

    两个来源的文本常差一点点：语音转写在账本里可能是补全/未补全的两种状态
    （草稿投递 vs 定稿），断句和标点也会飘，还常差一个说话人前缀。所以
    剥掉前缀、不比逐字相等，只要一句是另一句的前缀（≥6 字）就认为同一条，
    宁可不重复注入。
    """
    if not keys:
        return False
    body = strip_speaker_prefix(text)
    if len(body) < 6:
        return False
    head = body[:CARRIED_KEY_CHARS]
    if head in keys:
        return True
    for key in keys:
        if len(key) >= 6 and (head.startswith(key) or key.startswith(head)):
            return True
    return False


def event_carried_texts(pending_events: list | None) -> set:
    """本次事件自己带进 prompt 的文本（流水去重用的前缀键）。

    语音事件带 `transcript` / `_merged_texts`（合批逐句），消息事件带 `text`。
    剥掉说话人前缀后取前 40 字符做键；短于 6 字的不当键（太容易误伤别的句子）。
    """
    keys: set = set()

    def _add(raw: object) -> None:
        text = strip_speaker_prefix(str(raw or ""))
        if len(text) >= 6:
            keys.add(text[:CARRIED_KEY_CHARS])

    for ev in pending_events or []:
        if not isinstance(ev, dict):
            continue
        payload = ev.get("payload") or {}
        if not isinstance(payload, dict):
            continue
        _add(payload.get("transcript"))
        _add(payload.get("text"))
        for item in (payload.get("_merged_texts") or []):
            if isinstance(item, dict):
                _add(item.get("text"))
            else:
                _add(item)
    return keys


def filter_before(msgs: list[dict], created_before: float, limit: int) -> list[dict]:
    """会话边界过滤：只留 created_at < created_before 的消息（epoch 秒比较，
    ISO 串先 parse_iso；解析失败按会话前保留——宁带勿丢）。裁尾 limit。"""
    if not created_before:
        return msgs[-limit:] if limit else msgs
    from domain.lifecycle.clock import parse_iso

    kept = []
    for m in msgs:
        try:
            ts = parse_iso(str(m.get("created_at") or "")).timestamp()
        except Exception:
            ts = 0.0
        if not ts or ts < created_before:
            kept.append(m)
    return kept[-limit:] if limit else kept


def fetch_stream_msgs(chat_id: str, *, limit: int = STREAM_LIMIT,
                      created_before: float = 0.0,
                      exclude_texts: set | None = None) -> list[dict]:
    """读一条对话流的近期消息（单一来源：messages.db 统一通道账本）。

    返回 dict 含 sender_name / text / created_at。

    `created_before` 只作字面时间过滤（老调用方显式传才生效），`exclude_texts`
    是本次事件自己带进来的文本前缀集合——命中的行不再进流水。
    """
    try:
        import sqlite3 as _sql

        from domain.messages import _ensure_schema, messages_db_path

        _ensure_schema()  # 咽喉点：首触触发旧 conversation_log 存量回填
        conn = _sql.connect(str(messages_db_path()))
        conn.row_factory = _sql.Row
        # 有排除/边界时多取几倍再裁尾（排除掉的要能回填）
        fetch_n = limit * 3 if (created_before or exclude_texts) else limit
        rows = conn.execute(
            """SELECT platform, direction, sender_name, text, ts AS created_at
               FROM messages WHERE chat_id = ? ORDER BY id DESC LIMIT ?""",
            (chat_id, fetch_n),
        ).fetchall()
        conn.close()
        # 倒序取出 → 反转成时间正序；007 切片A（FR-018/019）：写入侧存全文，
        # 模型回看的 2000 裁剪在本读取侧——只对 voice/app 行截（飞书等外部
        # 平台从未截过），字数与旧行为持平。
        picked = []
        for r in reversed(rows):
            text = r["text"] or ""
            if text.lstrip().startswith(SILENT_SUMMARY_HEAD):
                continue      # 静默期汇总复合行（那是事件体，不是一句对话）
            if carried_hit(text, exclude_texts):
                continue      # 本次事件已带这一句
            picked.append({
                "sender_name": r["sender_name"],
                "text": (text[:2000]
                         if (r["platform"] or "") in ("voice", "app") else text),
                "created_at": r["created_at"],
            })
        return filter_before(picked, created_before, limit)
    except Exception:
        logger.debug("stream msgs from channel ledger failed", exc_info=True)
    return []


def stream_display_name(chat_id: str) -> str:
    """对话流的人类可读名（注入块的标注）。私聊/语音有语义名，群回退短 id。"""
    if chat_id == "voice_local_speaker":
        return "语音对话"
    if chat_id.startswith("ou_"):
        return "私聊"
    try:
        import sqlite3 as _sql

        from domain.messages import _ensure_schema, messages_db_path

        _ensure_schema()
        conn = _sql.connect(str(messages_db_path()))
        row = conn.execute(
            "SELECT chat_type FROM messages WHERE chat_id = ? LIMIT 1",
            (chat_id,),
        ).fetchone()
        conn.close()
        if row and row["chat_type"] == "dm":
            return "私聊"
    except Exception:
        pass
    if chat_id.startswith("customer:") and chat_id.endswith("_voice"):
        return "语音对话"
    return chat_id[:16]


def render_stream_text(chat_id: str, session_id: str | None = None, *,
                       limit: int = STREAM_LIMIT,
                       exclude_texts: set | None = None,
                       fetch: "Callable[..., list[dict]] | None" = None) -> str:
    """渲染单通道流水块的正文（**纯读、无副作用**，供并行池/中途刷新共用）。

    返回空串=没东西可注入。副作用（追加 history、登记 viewed、记账本）都在
    调用方——这样这一块能和其他前缀带一起并行扇出，取完料再按顺序拼。

    `fetch`：取料函数（缺省本模块的 fetch_stream_msgs）。唤醒侧传自己那层
    的同名函数进来——测试用 monkeypatch 替换它，替换必须真的生效。
    """
    _fetch = fetch or fetch_stream_msgs
    msgs = _fetch(chat_id, limit=limit, exclude_texts=exclude_texts)
    if not msgs:
        return ""
    # 增量锚点：本实例在流里最后一次发言的位置（引导块标注用）
    from infrastructure.config import get_instance_display_name

    _me_name = (get_instance_display_name() or "").strip()
    anchor_idx = -1
    if _me_name:
        for i in range(len(msgs) - 1, -1, -1):
            if (msgs[i].get("sender_name") or "").strip() == _me_name:
                anchor_idx = i
                break
    lines = []
    for i, m in enumerate(msgs):
        text = (m.get("text") or "").strip()
        if not text:
            continue
        sender = (m.get("sender_name") or "").strip() or "未知"
        marker = " ▶" if i == anchor_idx else ""
        lines.append(f"{sender}{marker}：{text}")
    if not lines:
        return ""

    snippet_lines = ["## ── 当前对话近期流水 ──",
                     f"（{stream_display_name(chat_id)}）"]
    if anchor_idx >= 0:
        new_after = len(msgs) - 1 - anchor_idx
        if new_after > 0:
            snippet_lines.append(
                f"↓ 我（{_me_name}）上次的发言在下面 ↓（其后有 {new_after} 条新消息，从那里接着看）")
        else:
            snippet_lines.append(
                f"↓ 我（{_me_name}）上次的发言是这条流里最新的一条 —— 之后没有任何新消息。")
    snippet_lines.extend(lines)
    snippet_lines.append("## ── /当前对话近期流水 ──")
    return "\n".join(snippet_lines)
