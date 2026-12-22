"""交付门（2026-12-06 语音栈重构 B2：自会话类原样迁入；2026-12-10 两出口收口）。

`_flush_pending` 只消费这里的结论。

**两出口模型（2026-12-10 zhp 拍板）**：
    确定了就提交；没确定但转不出字了，也提交。

  出口① 确定道：队列全定稿（章到了）→ 停嘴 0.5s 投权威版；
         或云停吐 ≥CONFIRMED_STALL_S（2026-12-18 zhp 拍板独立定档 0.5s：
         嘈杂环境本地 VAD 被旁人说话钉死、停嘴静默永不成立——12-18 实证
         确定道 ~35% 被拖到旧 1.5s 档才投；章在手=云已判完结，云 0.5s
         无新字即投，时效优先、换气拆句可接受）。
  出口② 不清楚道：有未确认内容（章没来/草稿还在）→
         - 云字停 ≥1.5s（_last_asr_activity_at 锚：partial/definite 都没有）
         投手里的草稿版。
         **闭嘴 1.0s 线退役（2026-12-11 zhp）**：它由声学证据驱动，视频/
         回声/背景声都会误触发它，是本轮「一句话拆成两个事件」的直接来源
         （00:30:16「静默……一下」：闭嘴线先到投半句，定稿到再投尾差）。
         未定稿内容的最坏延迟本来就该是 1.5s 字停——这不是新增代价。

  章迟到不再是等待理由——投出即终局，迟到的 definite 由队列按已投区间
  对账（已投弃/尾差补），见 transcript.py 队列权威化。旧 2.8s 深静默档与
  10s 长垫底随之退役（今日实测章 10s 内不来占 38%，等 10s=纯延迟）。

  两把锁保留：区间账本恢复禁手窗（半句不交——坏半句+修正半句各交一遍
  实锤）；短句闸（<4 字无定稿且话轮未开=杂音抖动不成段）。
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
      3. 出口①确定道：队列全定稿 → 停顿闸任一证据 ≥0.5s 即投
         （VAD 静默 / 声学门静默 / 停嘴静默降级）——或云停吐
         ≥CONFIRMED_STALL_S（0.5s，声学层被环境声钉死时的云兜底，
         独立于不清楚道的 CLOUD_STALL_S）
      4. 出口②不清楚道：有未确认内容 → 云字停 ≥CLOUD_STALL_S（1.5s）；
         禁手窗内不交半句
      5. 短句闸：无定稿且 <4 字且话轮未开 → 杂音抖动不成段，留队等涨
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
    _stall_hit = (
        _asr_idle is not None and _asr_idle >= settings.CLOUD_STALL_S
    )
    _confirmed_stall = (
        _asr_idle is not None and _asr_idle >= settings.CONFIRMED_STALL_S
    )
    confirmed = buf.is_fully_confirmed()
    if confirmed:
        # 出口①确定道：章到了，停嘴 0.5s 投权威版；声学层被环境声钉死时
        # 云停吐 0.5s 兜底（2026-12-18 独立定档，不等不清楚道的 1.5s）
        pause_s = settings.DELIVERY_PAUSE_CONFIRMED_S
        quiet_hits = [
            name for name, hit in (
                ("VAD静默", silence is not None and silence >= pause_s),
                ("声学门静默", _gate_silence is not None
                    and _gate_silence >= pause_s),
                ("停嘴静默", silence is None and _gate_silence is None
                    and _idle >= pause_s),
                ("云停吐", _confirmed_stall),
            ) if hit
        ]
        if not quiet_hits:
            return False, "确定道停顿未满足"
        if (
            not buf.has_confirmed()
            and len(buf.live_delta()) < 4
            and not session._utterance_open
        ):
            return False, "短句留队(<4字无定稿)"
        return True, "确定道(触发=" + "+".join(quiet_hits) + ")"
    # 出口②不清楚道：未确认内容——闭嘴线 1.0s 或云字停 1.5s，先到先投。
    # 区间账本恢复禁手窗（原则3）：STUCK 滞留/带锚重开后，半句不交——
    # 14:05 :56/:58 两次兜底把坏半句+修正半句各交一遍实锤；窗口过仍可兜底。
    if _stall_hit and time.time() < session._retranscribe_until:
        if session._ledger_mode() == "enforce":
            logger.info(
                "ledger retranscribe-window: 云字停兜底禁手 (余%.1fs tail=%r)",
                session._retranscribe_until - time.time(),
                buf.pending_preview()[-24:],
            )
            _stall_hit = False
        else:
            logger.info(
                "ledger shadow: would 禁手 云字停兜底 (恢复窗内 tail=%r)",
                buf.pending_preview()[-24:],
            )
    if not _stall_hit:
        return False, "不清楚道等证据(字未停)"
    if (
        not buf.has_confirmed()
        and len(buf.live_delta()) < 4
        and not session._utterance_open
    ):
        return False, "短句留队(<4字无定稿)"
    return True, "不清楚道(触发=ASR停吐)"
