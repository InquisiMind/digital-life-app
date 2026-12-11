"""工具调用参数的流式增量解析（语音提前播报用）。

背景（2026-10-28 zhp 提议）：工具调用通常要等模型输出完整 JSON 才能解析执行；
语音对话里 send_message 的 ``text`` 参数边生成边可用——在流式 SSE 上增量
解码出"已完成的前缀"，按句子边界提前喂 TTS，首句发声时间 ≈ 模型写出首句的
时刻，而不是整个响应结束。

只做一件事：从**累积的** arguments JSON 片段里，安全地解码 ``text`` 字段的最长
前缀。安全 = 不会停在转义序列中间（``\\"`` / ``\\uXXXX`` 被切断时回退到上一个
边界），因此前缀随输入增长单调不减，可作"TTS 已播前缀长度"的记账依据。

目的地门（2026-12-11 zhp「发送失败的应该是不播的」）：句子再完整，不知道这条
消息发给谁之前也不吐——发飞书/客户文字版的消息被当成语音回复念出来，根因就是
text 先于 channel 流出，首句在看到通道之前已经出声（日志实锤：缴械时已念
46/117/163/449 字）。发给谁确定 = 顶层 channel/chat_id 的非空字符串值完整
到达。没写通道不算（send_message 通道留空=发送失败附候选清单，发不出去的
消息不提前念，整条交给 dispatch 按发送结果处理）；数组形态（多目标）同理。
schema 把 channel 排在 text 之前（见 action_tools.send_message），常规路径下
门在正文开始流动前就已打开，逐句提前播报的首句时延不变。
"""
from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)

# 句末标点：完整句（立即出）。换行也当句界（模型偶尔分行）。
_SENTENCE_END = "。！？!?；;"
# 缓冲内软句界（逗号/顿号）：攒够 min_soft_len 字才切，避免碎句连播
_SOFT_BREAK = "，、,"
_TEXT_KEY_RE = re.compile(r'"text"\s*:\s*"')
# 目的地键（顶层非空 string 值）：值必须有闭合引号才算到达——半截值不匹配
_TARGET_RE = re.compile(r'"(?:channel|chat_id)"\s*:\s*"((?:[^"\\]|\\.)+)"')

# \u 转义按 4 个 hex 解码
_SIMPLE_ESCAPES = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}


def safe_text_prefix(raw_args: str) -> str | None:
    """从累积的 arguments JSON 文本里解码 ``text`` 字段的最长安全前缀。

    返回 None 表示还没流到 text 值（找不到完整的 ``"text":`` 开引号）。
    字符串已闭合（遇到未转义 ``"``）时返回到此为止的完整值。
    """
    m = _TEXT_KEY_RE.search(raw_args)
    if m is None:
        return None
    i = m.end()                     # 开引号后第一个字符
    out: list[str] = []
    n = len(raw_args)
    while i < n:
        ch = raw_args[i]
        if ch == '"':
            break                   # 字符串闭合
        if ch == "\\":
            if i + 1 >= n:
                break               # 转义被切断：回退到上一个安全边界
            esc = raw_args[i + 1]
            if esc == "u":
                hex_part = raw_args[i + 2:i + 6]
                if len(hex_part) < 4 or any(c not in "0123456789abcdefABCDEF" for c in hex_part):
                    break           # \u 不完整：回退
                out.append(chr(int(hex_part, 16)))
                i += 6
                continue
            out.append(_SIMPLE_ESCAPES.get(esc, esc))
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


class TextFieldSentenceStream:
    """喂 arguments 片段 → 按句吐出已完成的 text 前缀句子。

    用法::

        stream = TextFieldSentenceStream()
        for frag in sse_argument_fragments:
            stream.feed(frag)
            for sentence in stream.pop_sentences():
                tts_speak(sentence)          # 提前播报
        # 流结束后剩余未成句的尾巴不吐——由工具正式执行时播（见
        # voice prespeak offset：_send_voice_local 剥离已播前缀）

    发给谁确定之前（destination_known）不吐句：见模块文档「目的地门」。
    """

    def __init__(self, *, min_soft_len: int = 18) -> None:
        self._args = ""
        self._min_soft_len = min_soft_len
        self._pending = ""          # 已解码、未成句的缓冲
        self._emitted_chars = 0     # 已吐出总字符数（= prespeak offset）
        # 字符串扫描状态（feed 里增量推进，见 _scan；raw_args 据此截断）
        self._open_quote = -1       # 未闭合字符串的开引号下标（-1=没有）
        self._esc = False           # 未闭合字符串里上一字符是否为转义符
        self._dest_seen = False     # 顶层 channel/chat_id 完整非空值已到达

    @property
    def emitted_chars(self) -> int:
        return self._emitted_chars

    @property
    def raw_args(self) -> str:
        """已到达且完整的原始 arguments 文本（目标甄别/格式嗅探用）。

        未闭合的字符串值不暴露（截到它的开引号为止），闭合后一次给全。
        消费方按正则取 ``"channel": "…"`` 的值时没有"值到齐了没有"的信息：
        ``customer`` 是 ``customer:zhp_voice`` 流到一半，会被当成完整目标——
        2026-12-10/11 实锤 9 次误缴械（'customer' / 'fe'）。本模块对 text 值
        本来就只暴露安全前缀（safe_text_prefix），这里是同一条纪律。"""
        if self._open_quote < 0:
            return self._args
        return self._args[:self._open_quote + 1]

    @property
    def destination_known(self) -> bool:
        """这条消息发给谁是否已经确定（目的地门）。

        True = 顶层 channel/chat_id 的非空字符串值完整到达。只认 string：
        没写通道/留空=send_message 必然发送失败（附候选清单），发不出去的
        消息不提前念；数组形态（多目标）同样交给 dispatch 按发送结果播。
        正文里举例通道写法不会误命中：JSON 字符串里的引号必须转义
        （``\\"channel\\"``），键名后紧跟的是反斜杠，正则要求紧贴未转义的
        引号。是不是语音通道不在这里判（agent 侧目标甄别，缴械非语音目标）。"""
        if not self._dest_seen:
            self._dest_seen = _TARGET_RE.search(self._args) is not None
        return self._dest_seen

    def feed(self, fragment: str) -> None:
        self._args += fragment
        self._scan(fragment)

    def _scan(self, fragment: str) -> None:
        """逐字符推进字符串开合扫描（每个字符只看一次），喂 raw_args 截断。"""
        base = len(self._args) - len(fragment)
        for i, ch in enumerate(fragment):
            if self._open_quote >= 0:
                if self._esc:
                    self._esc = False
                elif ch == "\\":
                    self._esc = True
                elif ch == '"':
                    self._open_quote = -1
                continue
            if ch == '"':
                self._open_quote = base + i

    def pop_sentences(self, strip: bool = True) -> list[str]:
        """吐出已完成的 text 前缀句子。

        strip=True（缺省）：句子首尾空白剥掉（TTS 口语形态，旧行为）。
        strip=False（007 US1/T021）：保留空白原样吐——markdown 增量
        依赖空行/缩进（表格、代码块、段落边界），剥了排版就碎；emitted_chars
        记账不受影响（按原始前缀长度推进，与 prespeak 切片严格对齐）。
        """
        return [s for s, _ in self.pop_sentence_units(strip)]

    def pop_sentence_units(self, strip: bool = True) -> list[tuple[str, int]]:
        """逐句吐 (句子, 该句吐出时的原始前缀累计长度)。

        与 pop_sentences 同一套切句与 strip 语义，只是每句多带一个 raw
        边界（emitted_chars 推进后的值，含被 strip 掉的空白）——逐句提交
        （B5b）做失败重试对账时，按句记账偏移必须落在句界上，批次粒度的
        emitted_chars 末值切不到中间句。pop_sentences 是本方法的薄包装。

        目的地门：发给谁还没确定（destination_known=False）时一句不吐，
        也不动缓冲——已解码的增量留在原处，门一开按原切句语义一次放行，
        emitted_chars 记账不受影响。
        """
        prefix = safe_text_prefix(self._args)
        if prefix is None:
            return []
        if not self.destination_known:
            return []
        # 已见过的解码文本 = 已吐出 + 待成句缓冲；只处理新增量
        seen = self._emitted_chars + len(self._pending)
        if len(prefix) <= seen:
            return []
        self._pending += prefix[seen:]

        units: list[tuple[str, int]] = []
        while self._pending:
            cut = -1
            for idx, ch in enumerate(self._pending):
                if ch in _SENTENCE_END or ch == "\n":
                    cut = idx + 1
                    break
                if ch in _SOFT_BREAK and idx + 1 >= self._min_soft_len:
                    cut = idx + 1
                    break
            if cut <= 0:
                break
            sentence = self._pending[:cut].strip() if strip else self._pending[:cut]
            self._pending = self._pending[cut:]
            # offset 记账按原始前缀长度推进（含 strip 掉的空白），
            # 与 _send_voice_local 的 text[offset:] 切片严格对齐
            self._emitted_chars += cut
            if sentence:
                units.append((sentence, self._emitted_chars))
        return units

    def flush_tail(self) -> tuple[str, int]:
        """把待成句缓冲整段当一个尾单元吐出（B5b 逐句提交收账用）。

        工具执行（dispatch）时 args 已完整，缓冲里是最后一句的剩余部分——
        它没有句末标点所以 pop 永远不出，但不吐它账就闭不了口：收账方
        （dispatch 对账回写）需要「已出声内容 = 完整消息文本」的闭环。
        返回 (尾句（strip 后，空则空串）, 吐出后的原始前缀累计长度)。
        """
        buf = self._pending
        self._pending = ""
        if not buf:
            return "", self._emitted_chars
        self._emitted_chars += len(buf)
        sentence = buf.strip()
        return (sentence, self._emitted_chars) if sentence else ("", self._emitted_chars)
