#!/usr/bin/env python3
"""操作现场的经验联想：她刚做的这一步，和哪条经验对得上。

图景（zhp 2026-12-18 定）：记账（现有 runtime_log）→ 复盘照旧，每条经验多带一行
「什么时候提醒我：…」（复盘那次调用现成，零新增）→ 哪一步的返回和这行触发条件
对得上，就把那条经验按现有联想方式送回去。钥匙是「她亲口写的触发条件」，不是
拿操作去和经验全文比；经验没有这行就退回开头第一句（离线验证：不亏不赚）。

打分是检索领域的标准做法（BM25）：每个词的权重 = 它在她操作历史里的少见程度
（在线数出来，没有人定的数，也没有按工具写的特例）。文献对账（2026-12-18 三路
扫描）：拿「工具名+返回/报错」当记忆钥匙在文献里没人占；「模型自己写适用条件」
也没有验证过的系统做过（业界最接近 Cursor 的 Agent Requested 规则）；文字重合
对这类短技术文本是强基线（BEIR/SPAR：向量模型在少见词上系统性吃亏）。

离线回放定下来的规矩（小满 11-01 起 6 周日志，experiments/memory-lab/opstruct/）：
  1. 权重按她的「操作历史」数，不按记忆库词频数——后者把最常见的参数错当稀罕事。
  2. 「什么时候开口」光靠分数定不了（不带条件 27%~48% 的醒都在吵）：只在「刚这一步
     失败」之后开口（失败是最强信号，区分度 0.95），第一名 ≥ MIN_SCORE 才说。
  3. 查询词不截断（截断会把对得上的词挤掉）；只认第一名，不退而带第二名。

零模型调用：全是本地数数和乘加。
"""
from __future__ import annotations

import json
import math
import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from . import step_fact

SWITCH = step_fact.SWITCH

K1 = 1.2            # BM25 的标准常数：经验里一个词出现越多分越高，但越往上加得越少
B = 0.75            # BM25 的标准常数：长经验不至于只因为词多而占便宜
MIN_SCORE = 20.0    # 第一名至少这么多分才开口（全局一个数，回放里定的，不按个案调）
ARG_HEAD = 800      # 参数只看开头这么多字（只用来数词频）
RES_TAIL = 400      # 返回只看末尾这么多字
MAX_ITEMS = 1       # 一步失败只带最对得上的那一条
COG_SOURCES = ("rule", "rules", "lesson", "lessons", "insight", "fact", "knowledge", "project")

# 经验正文里的触发条件行（复盘产出规范要求每条笔记带一行；dream 合并后的长文可能带多行）。
TRIGGER_LINE = re.compile(r"^\s*(?:[-*·]?\s*)?什么时候提醒我[：:]\s*(.+)$", re.MULTILINE)
_KEY_HEAD = 120      # 退回「开头第一句」时最多取这么多字

_WORD = re.compile(r"[a-z_][a-z0-9_]+|\d+|[\u4e00-\u9fff]+")
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|_+")


def tokenize(text: str | None) -> list[str]:
    """通用切词：英文按词、中文按两字一组；驼峰和下划线拆开再各算一个；纯数字不要。不认任何具体工具。"""
    out: list[str] = []
    if not text:
        return out
    for m in _WORD.finditer(text.lower()):
        w = m.group(0)
        if w.isdigit():
            continue
        if "\u4e00" <= w[0] <= "\u9fff":
            if len(w) == 2:
                out.append(w)
            else:
                out.extend(w[i:i + 2] for i in range(len(w) - 1))
            continue
        out.append(w)
        for p in _CAMEL.split(w):
            if len(p) >= 3 and p != w and not p.isdigit():
                out.append(p)
    return out


def key_text(text: str | None) -> str:
    """一条经验的钥匙：正文里的「什么时候提醒我」行（合并长文取全部行）；没有就退回开头第一句。"""
    body = text or ""
    hits = TRIGGER_LINE.findall(body)
    if hits:
        return "；".join(h.strip() for h in hits if h.strip())[:_KEY_HEAD * 4]
    plain = body.strip().lstrip("#*-· ")
    if not plain:
        return ""
    cut = re.split(r"[。！？；;\n]", plain, 1)[0].strip()
    return (cut or plain)[:_KEY_HEAD]


def _tail(content: str | None) -> str:
    return (content or "")[-RES_TAIL:]


def weight_tokens(tool: str, content: str | None, arguments: Any = None) -> list[str]:
    """一步操作的全部特征词——只用来数「哪些词到处都有」：工具名 + 参数开头 + 返回末尾。"""
    if arguments is None:
        args = ""
    elif isinstance(arguments, str):
        args = arguments
    else:
        try:
            args = json.dumps(arguments, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            args = ""
    return tokenize(tool) + tokenize(args[:ARG_HEAD]) + tokenize(_tail(content))


def query_tokens(tool: str, content: str | None) -> list[str]:
    """拿去比经验的查询：工具名 + 返回末尾。不带参数（「一般不是工具，而是工具执行结果」）。"""
    return tokenize(tool) + tokenize(_tail(content))


def idf(n_ops: int, df: int) -> float:
    """一个词的权重 = 它在她操作历史里的少见程度。到处都有 → 趋近 0；很少出现 → 高。"""
    if n_ops <= 0:
        return 0.0
    return max(math.log(1.0 + (n_ops - df + 0.5) / (df + 0.5)), 0.0)


def tf_norm(tf: int, doc_len: int, avg_len: float) -> float:
    """经验那一头：词频饱和 + 长短归一（BM25 的文档侧）。"""
    return tf * (K1 + 1.0) / (tf + K1 * (1.0 - B + B * doc_len / max(avg_len, 1.0)))


def bm25(query: Mapping[str, int] | Sequence[str], idf_of: Callable[[str], float],
         doc: Mapping[str, int], doc_len: int, avg_len: float) -> float:
    """一步操作对一条经验的得分：两边共有的每个词，权重 × 经验那一头的词频分。

    查询这一头不截断、不按长度归一（BM25 的标准做法）——返回里那串没用的网址、状态码
    只会落进「共有的词」之外，不会把真正对得上的词挤掉。
    """
    counts = Counter(query)
    total = 0.0
    for t in counts:
        w = idf_of(t)
        if w > 0.0 and doc.get(t):
            total += w * tf_norm(doc[t], doc_len, avg_len)
    return total


def render_cue(tool: str, err: str, rows: Sequence[Mapping[str, Any]]) -> str:
    """注入文本：只说事实（哪一步、怎么失败的、哪条经验对得上），不写指导她怎么做的话。"""
    if not rows:
        return ""
    from domain.memory.memory.recall.unified.facade import render_breadcrumbs

    lines = render_breadcrumbs([dict(r) for r in rows], max_items=MAX_ITEMS).splitlines()
    if lines and lines[0].startswith("["):
        lines = lines[1:]     # 去掉 render_breadcrumbs 自带的头，换成本处的头
    if not lines:
        return ""
    what = f"刚才「{tool}」失败" + (f"：{err}" if err else "") + "。库里和这次对得上的经验："
    return "[操作现场 · 框架注入] " + what + "\n" + "\n".join(lines)


__all__ = [
    "SWITCH", "K1", "B", "MIN_SCORE", "ARG_HEAD", "RES_TAIL", "MAX_ITEMS", "COG_SOURCES",
    "TRIGGER_LINE", "tokenize", "key_text", "weight_tokens", "query_tokens",
    "idf", "tf_norm", "bm25", "render_cue",
]
