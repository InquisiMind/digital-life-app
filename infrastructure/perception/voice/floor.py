"""发言权（2026-12-06 语音栈重构 B3）——"现在轮到谁说话"的唯一定义。

同一时刻最多一方有发言权：无人 / 对方 / 小满。

  对方拿到   转写得出字（qualifies：满字数，或不满字数但是喊停指令 / 含关键词）
  对方放开   这句话出队提交（other_done）；话轮迟迟不出队时静默超时收回
             （other_went_quiet）
  小满拿到   壳上报起播（agent_started）
  小满放开   最后一段播完（agent_segment_ended）；停播/清空（agent_voided）

VAD（只听到声音）不在这里出现——它只管开流和断句，管不了发言权。

本模块只有状态机：不认识播放器、转写、会话，不做任何动作。每次调用
返回一次交接（Handover）；没换人返回 None。动作（停播、不播、记账）
由会话适配器按交接执行。
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from infrastructure.perception.voice import keywords, settings
from infrastructure.perception.voice.gates import echo


class Holder(str, Enum):
    NOBODY = "nobody"
    OTHER = "other"
    AGENT = "agent"


@dataclass(frozen=True)
class Handover:
    """一次发言权交接。"""

    holder: Holder
    prev: Holder
    at: float
    text: str = ""     # 对方=让他拿到发言权的那句转写；小满=起播的段

    @property
    def changed(self) -> bool:
        return self.holder is not self.prev


@dataclass(frozen=True)
class FloorParams:
    min_chars: int = settings.FLOOR_MIN_CHARS
    keywords: tuple[str, ...] = ()     # 额外关键词（叫停词表、实例名）；喊停词内建


def qualifies(text: str, params: FloorParams) -> bool:
    """这句转写算不算"对方得出了字"：满字数，或不满字数但是喊停指令 /
    含关键词。喊停词内建（keywords.STOP_PHRASES）——不靠适配器配，核心
    单独用也认得"停"。"""
    t = (text or "").strip()
    if not t:
        return False
    if len(echo.norm_text(t)) >= params.min_chars:
        return True
    return keywords.is_stop_command(t) or any(k and k in t for k in params.keywords)


class Floor:
    """发言权状态机。"""

    def __init__(self) -> None:
        self.holder = Holder.NOBODY
        self.since = 0.0                 # 当前持有者拿到的时刻
        self.current_text = ""           # 当前话轮的触发文本

    def __repr__(self) -> str:  # 调试/日志
        return f"Floor({self.holder.value})"

    # ── 对方 ──────────────────────────────────────────────────────────────

    def other_spoke(self, text: str, *, at: float) -> Handover | None:
        """对方得出了字。已经在对方手里 = 同一话轮继续，不换人。"""
        if self.holder is Holder.OTHER:
            return None
        prev = self.holder
        self.holder = Holder.OTHER
        self.since = at
        self.current_text = text
        return Handover(Holder.OTHER, prev, at, text)

    def other_done(self, *, at: float) -> Handover | None:
        """对方的话出队提交：发言权归还。"""
        if self.holder is not Holder.OTHER:
            return None
        return self._release(at)

    def other_went_quiet(self, *, at: float, voice_active: bool, quiet_s: float,
                         stale_s: float) -> Handover | None:
        """话轮迟迟不出队的兜底：没人声、没新转写已满 stale_s 秒 → 收回。

        正常路径出队即归还（停顿闸 0.5~1.75s），走不到这里。quiet_s =
        距最近一次人声结束与最近一条转写的较小值的秒数。
        """
        if self.holder is not Holder.OTHER or voice_active or quiet_s < stale_s:
            return None
        return self._release(at)

    def _release(self, at: float) -> Handover:
        prev, self.holder = self.holder, Holder.NOBODY
        self.since = at
        self.current_text = ""
        return Handover(Holder.NOBODY, prev, at)

    # ── 小满 ──────────────────────────────────────────────────────────────

    def agent_started(self, *, at: float, text: str = "") -> Handover | None:
        """壳上报起播。发言权在对方 → 起播被挡（状态不变，返回 None）。"""
        if self.holder is Holder.OTHER:
            return None
        prev = self.holder
        self.holder = Holder.AGENT
        self.since = at
        self.current_text = text
        return Handover(Holder.AGENT, prev, at, text)

    def agent_segment_ended(self, *, at: float, has_pending: bool) -> Handover | None:
        """一段播完。后面还有待播的段 = 同一轮发言继续（段间不换人）。"""
        if self.holder is not Holder.AGENT or has_pending:
            return None
        return self._release(at)

    def agent_voided(self, *, at: float) -> Handover | None:
        """小满的发言被收回（停播 / 队列清空）。发言权在对方或无人时不动。"""
        if self.holder is not Holder.AGENT:
            return None
        return self._release(at)
