"""插话失败门（2026-12-06 语音栈重构 B3）——小满想说话时：这段语音播不播。

一段语音要起播的那一刻看一眼发言权：
  在对方手里   不播（YIELD）——标"未播放"，文本随对方下一句话交给小满，
               这条回复其余段作废。不排队、不补播、不设时长上限。
  在小满手里   播（PLAY）——自己的话轮在继续。
  没人拿       听到声音但还没转出字：最多等一会（WAIT）再判；等不到字就播。

WAIT 不是"扣住"：它有硬上限（起播等待），到期一定出 PLAY 或 YIELD，
不会无限期滞留。关掉起播等待（wait_s=0）= 听到声音也直接播。
"""
from __future__ import annotations

from enum import Enum

from infrastructure.perception.voice.floor import Holder


class Decision(str, Enum):
    PLAY = "play"
    YIELD = "yield"
    WAIT = "wait"


def decide(*, holder: Holder, voice_active: bool, since_voice_end: float | None,
           wait_s: float, heard_grace_s: float) -> Decision:
    """since_voice_end = 最近一次人声结束至今的秒数（人声进行中/从未有过 = None）。"""
    if holder is Holder.OTHER:
        return Decision.YIELD
    if holder is Holder.AGENT:
        return Decision.PLAY
    heard = voice_active or (
        since_voice_end is not None and since_voice_end <= heard_grace_s
    )
    if heard and wait_s > 0:
        return Decision.WAIT
    return Decision.PLAY
