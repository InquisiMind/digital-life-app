"""交付门（2026-12-06 语音栈重构 B2：自会话类原样迁入，逻辑不动）。

`_flush_pending` 只消费这里的结论。它读的仍是会话上的时间锚——B3 起判定门
改读事实层（voice/facts.py），届时锚随事实层一起收敛。
"""
from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

from infrastructure.perception.voice import settings

if TYPE_CHECKING:                       # 只为类型标注；运行时不产生模块环
    from infrastructure.perception.web_voice import WebVoiceSession

logger = logging.getLogger(__name__)


def decide(session: WebVoiceSession, *, force: bool) -> tuple[bool, str]:
    """投递判定的唯一决策点（2026-12-01 zhp「判断逻辑收口，不要分开写」）。

    投不投、哪条触发，全在这一个函数里；_flush_pending 只消费结论。
    判据一览（按短路顺序）：
      1. 队列空       → 不投（没东西可投）
      2. force        → 投（会话停/说话人切换/收尾，信号强制成立）
      3. 停顿闸（任一证据成立即过）：
         - VAD 静默 ≥ 档位（声学层说"停嘴了"）
         - 声学门静默 ≥ 档位（VAD 不可用时的降级证据）
         - 停嘴静默 ≥ 档位（无声学层时的最后证据）
         - ASR 停吐新字 ≥ settings.ASR_IDLE_FLUSH_S=1.75s（声学层被持续杂音
           钉死时的唯一活口：声音输入的唯一证据=新字流动，字停即话完。
           锚只在**新字**时刷新，空包/重包不刷——杂音抖动骗不动，
           2026-10-30 保护；2026-12-01 zhp 从 2.5s 下调）
      4. 稳定闸：全部定稿；ASR 停吐 ≥1.75s 视为流收敛（definite 长期
         缺席的唯一兜底，2026-11-05 豆包 36s 事故形态，正常路径不触达）
      5. 短句闸：无定稿且 <4 字且话轮未开 → 杂音抖动不成段，留队等涨
    档位：全定稿 0.5s（豆包已判句尾停顿，重复等待减半，2026-11-06）；
    兜底 1.0s（豆包 36s 事故的防线不动）。返回 (是否投递, 触发原因)。
    """
    buf = session._buf
    if not buf.pending_content():
        return False, "队列空"
    if force:
        return True, "force(会话停/说话人切换)"
    now = time.time()
    silence = (
        now - session._last_vad_speech_at
        if (session._vad.available and session._last_vad_speech_at > 0)
        else None
    )
    _idle = now - session._last_speech_at
    _gate_silence = (
        now - session._last_gate_open_at
        if session._last_gate_open_at > 0
        else None
    )
    _asr_idle = (
        now - session._last_asr_activity_at
        if session._last_asr_activity_at > 0
        else None
    )
    pause_s = (
        settings.DELIVERY_PAUSE_CONFIRMED_S if buf.is_fully_confirmed()
        else settings.DELIVERY_PAUSE_S
    )
    # 区间账本·兜底禁手（原则3）：恢复禁手窗内（STUCK 滞留/带锚重开后的
    # 在途补转写期），ASR停吐兜底不交半句——14:05 :56/:58 两次兜底把
    # 坏半句+修正半句各交一遍实锤。窗口过仍可兜底（半句也比丢字强）。
    _stall_hit = (
        _asr_idle is not None and _asr_idle >= settings.ASR_IDLE_FLUSH_S
    )
    if (
        _stall_hit
        and time.time() < session._retranscribe_until
        and not buf.is_fully_confirmed()
    ):
        if session._ledger_mode() == "enforce":
            logger.info(
                "ledger retranscribe-window: 停吐兜底禁手 (余%.1fs tail=%r)",
                session._retranscribe_until - time.time(),
                buf.pending_preview()[-24:],
            )
            _stall_hit = False
        else:
            logger.info(
                "ledger shadow: would 禁手 停吐兜底 (恢复窗内 tail=%r)",
                buf.pending_preview()[-24:],
            )
    quiet_hits = [
        name for name, hit in (
            ("VAD静默", silence is not None and silence >= pause_s),
            ("声学门静默", _gate_silence is not None
                and _gate_silence >= pause_s),
            ("停嘴静默", silence is None and _gate_silence is None
                and _idle >= pause_s),
            ("ASR停吐", _stall_hit),
        ) if hit
    ]
    if not quiet_hits:
        return False, "停顿闸未满足"
    if not (buf.is_fully_confirmed()
            or _stall_hit):
        return False, "稳定闸未满足(有 partial 未定稿)"
    if (
        not buf.has_confirmed()
        and len(buf.live_delta()) < 4
        and not session._utterance_open
    ):
        return False, "短句留队(<4字无定稿)"
    return True, "触发=" + "+".join(quiet_hits)
