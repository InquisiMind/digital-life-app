"""插话失败门（2026-12-06 语音栈重构 B3）——小满想说话时：这段语音播不播。

一段语音要起播的那一刻看一眼发言权（2026-12-11 zhp 定稿）：
  在对方手里   不播（YIELD）——有转写、未提交就舍弃：标"未播放"，文本
               随对方下一句话交给小满，这条回复其余段作废。
  其余         播（PLAY）——包括"只听到声音、还没转出字"：不等。
               WAIT（起播前最多等 1s 听有没有字）已退役——那是纯延迟，
               环境声/电视声都会把它灌成一秒白等，体感就是"该响没响"。
"""
from __future__ import annotations

from enum import Enum

from infrastructure.perception.voice.floor import Holder


class Decision(str, Enum):
    PLAY = "play"
    YIELD = "yield"


def decide(*, holder: Holder) -> Decision:
    """发言权在对方（有字未提交）→ YIELD；其余一律 PLAY（不等）。"""
    if holder is Holder.OTHER:
        return Decision.YIELD
    return Decision.PLAY
