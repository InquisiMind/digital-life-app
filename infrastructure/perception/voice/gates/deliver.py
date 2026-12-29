"""交付门（2026-12-06 语音栈重构 B2：自会话类原样迁入；2026-12-10 两出口收口）。

`_flush_pending` 只消费这里的结论。

**两出口模型（2026-12-10 zhp 拍板）**：
    确定了就提交；没确定但转不出字了，也提交。

  出口① 确定道：队列全定稿（章到了）→ 停嘴 0.5s 投权威版；
         或云停吐 ≥CONFIRMED_STALL_S（2026-12-18 zhp 拍板独立定档 0.5s：
         嘈杂环境本地 VAD 被旁人说话钉死、停嘴静默永不成立——12-18 实证
         确定道 ~35% 被拖到旧 1.5s 档才投；章在手=云已判完结，云 0.5s
         无新字即投，时效优先、换气拆句可接受）。
  出口② 不清楚道：有未确认内容（章没来/草稿还在）→ 两条路，先到先投：
         - 说完了（2026-12-23 zhp「两件事并行、各记各的钟、两个取最大值」；
           2026-12-26 停顿标准 0.4→0.8s、判完优先投定稿）：
         人确实没声音满 0.8s（可用的声学证据个个都静）且云 0.5s 没吐新字。
         等的是两个钟里较大的那个，不串联相加。判完说完了定稿已在手就投定稿，
         没在手最多再等 DELIVERY_FINAL_WAIT_S（他接着说就作废、前后并成一段），
         到点仍没来投草稿、晚到的按已投区间对账（「来就要，不来就抛弃」）。
         0.4 那档比他句中的自然停顿短——2026-12-26 真机 12% 的投出他 0.8s 内
         就接着说了，云端一句被投成 1.38 段。
         恢复禁手窗同日从 3s 压到 0.5s（窗一禁 3 秒曾把这条道整个堵死，
         投递回退成等定稿=12-23 断句收尾变慢的真根子）。
         只看「云没吐字」不行（当天试过 0.5s 云字停就切，撤回）：人还在说
         时云也会 0.56~0.79s 不出新字，一句话被切成碎片（真机 6 秒 4 刀）。
         - 云字停 ≥1.5s（_last_asr_activity_at 锚）兜底：声学层被环境声钉死、
         确认不了「没声音」时仍能收口。
         **闭嘴线单独不投（2026-12-11 zhp）**：光有 VAD 静默不够——草稿可能
         还缺最后一个字（00:30:16「静默……一下」：闭嘴线先到投半句，定稿到
         再投尾差）；2026-12-23 起静默必须和「云没吐字」一起成立。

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


def clocks(session: WebVoiceSession) -> dict:
    """这一刻五口钟各读了多少秒（投递判据的全部输入；decide 用它判、日志用它取证）。

    取证口径（2026-12-23 zhp「到底是哪个判断的问题」）：投出那行只写「最后
    是哪道放的行」，不写其余几道当时读了多少——「人停+字停」这类句子到底哪口
    钟在拖就说不清。五口钟：vad=VAD 静默、gate=声学门静默、idle=停嘴静默
    （前两口都不可用时的降级）、text=字没变（队列文本最后一次变化：新草稿字、
    或定稿改了字；定稿只是确认草稿不算——2026-12-23 zhp「都改」）、
    asr=云没动静（草稿、定稿、丢弃都算活动；两处兜底用的口径）。
    """
    now = time.time()
    silence = (
        now - session._last_vad_speech_at
        if (session._vad.available and session._last_vad_speech_at > 0)
        else None
    )
    asr_at = session._last_asr_activity_at
    return {
        "at": now,
        "vad": silence,
        "gate": (
            now - session._last_gate_open_at
            if session._last_gate_open_at > 0
            else None
        ),
        "idle": now - session._last_speech_at,
        "text": (
            now - (getattr(session, "_last_text_change_at", 0.0) or asr_at)
            if (getattr(session, "_last_text_change_at", 0.0) or asr_at) > 0
            else None
        ),
        "asr": now - asr_at if asr_at > 0 else None,
    }


def person_quiet(session: WebVoiceSession, seconds: float) -> bool:
    """人确实没声音了满 seconds：可用的声学证据个个都静了这么久（VAD、声学门；
    两样都不可用时退到停嘴静默）——和 decide 里「停嘴静默」的降级同一口径。
    滞留取证、等待取证都用它认「人停了」。"""
    c = clocks(session)
    quiet = [d for d in (c["vad"], c["gate"]) if d is not None] or [c["idle"]]
    return all(d is not None and d >= seconds for d in quiet)


def decide(session: WebVoiceSession, *, force: bool,
           preview: bool = False) -> tuple[bool, str]:
    """投递判定的唯一决策点（2026-12-01 zhp「判断逻辑收口，不要分开写」）。

    preview=True：收音明细的暂扣原因预演（draft_state 的 hold 字段）——
    本函数是纯谓词可安全重入，但预演不落判定日志（那两行日志是投递取证，
    预演重写只会一鱼两吃污染取证）。

    投不投、哪条触发，全在这一个函数里；_flush_pending 只消费结论。
    判据一览（按短路顺序）：
      1. 队列空       → 不投（没东西可投）
      2. force        → 投（会话停/说话人切换/收尾，信号强制成立）
      3. 出口①确定道：队列全定稿 → 停顿闸任一证据 ≥0.5s 即投
         （VAD 静默 / 声学门静默 / 停嘴静默降级）——或云停吐
         ≥CONFIRMED_STALL_S（0.5s，声学层被环境声钉死时的云兜底，
         独立于不清楚道的 CLOUD_STALL_S）
      4. 出口②不清楚道：有未确认内容 → 说完了（人没声音满 0.8s 且字 0.5s
         没变——新草稿字、定稿改字才算变；两个钟取较大者；判完没定稿最多再等
         DELIVERY_FINAL_WAIT_S）或云字停 ≥CLOUD_STALL_S（1.5s，云没动静的口径）
         兜底；禁手窗（0.5s）内不交半句
      5. 短句闸：无定稿且 <4 字且话轮未开 → 杂音抖动不成段，留队等涨
    """
    buf = session._buf
    if not buf.pending_content():
        return False, "队列空"
    if force:
        return True, "force(会话停/说话人切换)"
    c = clocks(session)
    silence, _gate_silence, _idle, _asr_idle = c["vad"], c["gate"], c["idle"], c["asr"]
    _text_idle = c["text"]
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
    # 「说完了」（2026-12-23 zhp「两件事并行、各记各的钟、两个取最大值」）：
    # ① 人确实没声音了——可用的声学证据个个都静满 DELIVERY_DRAFT_PAUSE_S（0.8s，
    #    2026-12-26 从 0.4 提上来）；② 云 0.5s 没吐新字。
    # 两条同时成立才投：等的是两个钟里较大的那个，不串联相加。只看②不行——
    # 人还在说时云也会 0.56~0.79s 不出新字，被当成「说完了」，一句话切成
    # 碎片（当天真机 6 秒 4 刀）；只看①也不行——最后一个字的草稿可能还没到。
    # 「字」看的是队列文本有没有变（_last_text_change_at，当日 zhp「都改」）：
    # 定稿只是确认草稿、一个字没改 → 不算新字，这口钟不归零——此前定稿一到
    # 就归零，定稿后还得再等 0.5s，和「云 0.5s 没吐新字」的口径对不上。
    pause_s = settings.DELIVERY_DRAFT_PAUSE_S
    text_s = settings.DELIVERY_TEXT_QUIET_S
    _quiet = [d for d in (silence, _gate_silence) if d is not None]
    _stopped = (
        bool(_quiet) and all(d >= pause_s for d in _quiet)
        and _text_idle is not None and _text_idle >= text_s
    )
    _in_window = time.time() < session._retranscribe_until
    if _stopped and _in_window and session._ledger_mode() == "enforce":
        _stopped = False     # 恢复窗（≤0.5s）内不交半句：坏半句+修正半句各交一遍实锤
    # 判完说完了优先投定稿（2026-12-26 zhp「可以」）：定稿还没到就最多再等一小段。
    # 「已经说完了多久」不用另记状态——每口钟都是「现在 − 它的锚」，各条件从
    # 「锚 + 闸值」那一刻起成立，全部成立以来的时长 = 各钟超出闸值的最少那个。
    # 他一接着说，锚挪了、这个数就掉回闸值以内，这次「说完了」自然作废、前后并一段。
    _stopped_for = (
        min([d - pause_s for d in _quiet] + [_text_idle - text_s])
        if (_stopped and _text_idle is not None) else None
    )
    if _stopped and not _stall_hit and _stopped_for < settings.DELIVERY_FINAL_WAIT_S:
        return False, "说完了·等定稿(最多%.1fs)" % settings.DELIVERY_FINAL_WAIT_S
    # 出口②不清楚道：说完了（上面两条）或云字停 1.5s 兜底（声学层被环境声
    # 钉死、确认不了「没声音」时仍能收口），先到先投。
    # 区间账本恢复禁手窗（原则3）：STUCK 滞留/带锚重开后，半句不交——
    # 14:05 :56/:58 两次兜底把坏半句+修正半句各交一遍实锤；窗口过仍可兜底。
    if _stall_hit and _in_window:
        if session._ledger_mode() == "enforce":
            if not preview:
                logger.info(
                    "ledger retranscribe-window: 云字停兜底禁手 (余%.1fs tail=%r)",
                    session._retranscribe_until - time.time(),
                    buf.pending_preview()[-24:],
                )
            _stall_hit = False
        elif not preview:
            logger.info(
                "ledger shadow: would 禁手 云字停兜底 (恢复窗内 tail=%r)",
                buf.pending_preview()[-24:],
            )
    if not (_stall_hit or _stopped):
        return False, "不清楚道等证据(字未停/人没停)"
    if (
        not buf.has_confirmed()
        and len(buf.live_delta()) < 4
        and not session._utterance_open
    ):
        return False, "短句留队(<4字无定稿)"
    return True, "不清楚道(触发=" + ("ASR停吐" if _stall_hit else "人停+字停") + ")"
