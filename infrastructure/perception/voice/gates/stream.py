"""云端流开合门（2026-12-06 语音栈重构 B3）——这条 ASR 流现在能不能关。

关流只发生在四件事同时成立：没有待播的段、没有在播的段、对方安静满
idle_s 秒、转写收口满 idle_s 秒。小满回复进行中一律不关——旧规则只看
"多久没人声"，小满说到第 10 秒就把流关了，回声或插话再重开一遍
（重开=握手+回放，"20 秒断一次"的来源）。

本门只管"关不关"；开流由人声触发（懒开流），不在这里。
"""
from __future__ import annotations

from enum import Enum


class Verdict(str, Enum):
    KEEP = "keep"
    CLOSE = "close"


def decide(*, agent_busy: bool, voice_active: bool, since_voice_end: float | None,
           since_transcript: float | None, idle_s: float) -> Verdict:
    """agent_busy = 有待播或在播的段；两个 since_* = None 表示"从未发生"
    （没人声、没转写 = 早已安静）。"""
    if agent_busy or voice_active:
        return Verdict.KEEP
    quiet = float("inf")
    if since_voice_end is not None:
        quiet = min(quiet, since_voice_end)
    if since_transcript is not None:
        quiet = min(quiet, since_transcript)
    return Verdict.CLOSE if quiet >= idle_s else Verdict.KEEP
