"""发送前上下文检查 — send_message 发送消息前拦截。

check_before_send() 是 send_message 和实际发送之间的拦截层。
只问一个问题：会话中有没有被模型忽略的人类/群聊消息？

如果有 → 拦截发送，加载最近几轮对话流水（含新到消息）让模型重新组织
         回复，跟「主动调用了查看历史对话工具」一样的效果。
如果没有 → 放行，直接发送。

三道关卡的检测只写一份，两个入口共用——「说出去的话」和「发出去的消息」
过的是同一道裁决：
  check_before_send   执行时裁决：带副作用（消费被拦的未读事件、登记已查看
                      通道），给模型组装回执。
  send_block_reason   出声前预判：只读、零副作用。语音回复是逐句提前提交合成
                      的，第一句出声早于 send_message 真正执行——发声出口在
                      每一句出声前先问它（2026-12-12 zhp：发送失败的那句话被
                      念出来了）。预判只会扣住执行时真会拦的：关卡在影子档时
                      预判结果标 enforced=False，出声口只能留痕。

关卡三（对方还在说话）有自己的档位 off/shadow/on（缺省影子，定义见
infrastructure.perception.voice.settings）：它的判据 2026-12-12 才换成跨进程
问得到的发言权，此前在实例进程里从没触发过，先看真机留痕再转正。

事件消费：
  拦截时发现的未消费事件会被立即 consume（写入 consumed_at + consumed_by_session_id），
  下次调用不会再拦截同一事件。

数据来源（两路合并去重）：
  1. DB 事件队列（pop_due_events）— 持久化事件
  2. 内存信号事件（peek_signalled_events）— RUNNING 期间 cron 注入的事件
  3. chats.db 聚合表（如可拿 chat_id）— 群里近几轮完整对话
"""

from __future__ import annotations

import logging
import os
from typing import Any

from domain.messages import is_voice_channel

logger = logging.getLogger(__name__)

# 关卡三的回执：对方这一轮话还没说完。此刻没有事件可消费，拦截不带走任何东西。
_OTHER_SPEAKING_SUMMARY = (
    "消息没有发出：对方正在说话（这一轮转写还没提交），现在发"
    "出去就是过时的。不要立刻原样重试，也不要 rest 计时等待——"
    "TA 说完后消息会自动送达并唤醒你（在飞调用被抢占重拼，或新事件起"
    "一个新的 wake），届时结合 TA 的完整意思重新组织再发。若超过 10 秒仍"
    "没被唤醒且确认对方其实已经说完，可把这条消息重发一次。"
)


def check_before_send(
    text: str,
    *,
    session_id: str = "",
    target_chat_id: str = "",
    channel: str = "",
) -> dict[str, Any] | None:
    """发送前拦截核心——三道独立关卡，命中任一即拦截。

    关卡一（原有）：是否有模型还没看到的人类/群消息？
      有未读 → 拦截，回执带未读原话 + 发送目标通道的近期流水让模型重写
      （2026-12-14 前只带"当前 wake 所属 chat"的流水——例行/timer 唤醒没有
      事件源 chat，历史必空=盲重发）。
    关卡二（新增）：目标通道 chat_id 是否被本 session 查看过？
      未查看 → 拦截，加载【目标通道】的近期流水让模型先看再发。
      （覆盖 BUG #1：timer/主动 wake 凭 stale reply-context 盲发未看过的通道）
    关卡三（2026-12-01 zhp；判据 2026-12-12 换成发言权）：对方这一轮话还没
      说完（有转写、没提交）→ 现在发出去就是过时的，拦截。判定与播报收货门
      同一个来源（发言权模型：对方拿着发言权=小满此刻开口会被让位），所以
      「发得出去却播不出来」在这里就拦下，不会落一条没说出口的账。排在两道
      未读关之前：此刻无事件可消费，拦截不带走任何东西——TA 说完的投递会
      自动到达（在飞 LLM 调用被 preempt 重拼 / 已 rest 则新事件起新 wake），
      无需 rest 计时等待。只听到声音、还没转出字不算（幽灵噪声不会叫小满
      哑火）；语音会话不可用即 fail-open。只管用嘴说的回复（见
      _is_voice_reply）：发到别的窗口的话不跟对方抢话，不归这道关卡管。
      有档位（off/shadow/on，缺省影子）：影子档只留痕、放行。

    channel：这次发送的通道 ID（customer:x_voice / app:group:g / feishu:dm:ou_…）。
      给了就按它判「是不是用嘴说的回复」；没给沿用旧推断。

    三关都过 → return None 放行。

    consume_event() 是关卡一事件消费的唯一入口。
    """
    voice_reply = _is_voice_reply(target_chat_id, channel)
    if voice_reply:
        block = _other_speaking_block(len(text))
        if block is not None:
            return _withhold(text, block, voice_reply=True)
    unread, seen_ids = _collect_unread()

    if not unread:
        # 关卡一通过。在放行前，先过关卡二：目标通道是否被本 session 查看过。
        block = _check_target_channel_viewed(target_chat_id, session_id=session_id)
        return _withhold(text, block, voice_reply=voice_reply)

    # Consume discovered events — single consumption entry point.
    # After this, consumed_at + consumed_by_session_id are set in DB.
    # 同步清空内存 signalled_events 池里的同一批 event_id——避免
    # 下一次 express 又被 signalled_events 拦截 (peek_signalled_events
    # 只读不清，必须显式 consume_signalled_events_by_ids)。否则同一
    # 条消息进 signalled 池一次就让后续所有 express 都被拦截，循环死锁。
    if session_id:
        try:
            from domain.lifecycle.events import consume_event as _consume
            for eid in seen_ids:
                _consume(eid, session_id=session_id)
        except Exception:
            pass
        try:
            from domain.lifecycle.session_events import consume_signalled_events_by_ids
            consume_signalled_events_by_ids(seen_ids)
        except Exception as pass_err:
            logger.debug("consume_signalled_events_by_ids failed: %s", pass_err)

    # 未读原话直接进回执（2026-12-14 浩普案：_unread_entry 建好了条目却没装
    # 进 response——模型只知道「有 1 条未读」，看不到对方说了什么，只能盲重
    # 发；该次回执的历史还是空的，重发全凭运气）。近期流水按【发送调用的目
    # 标通道】拉，与关卡二同一机制——例行/timer 唤醒没有事件源 chat，旧口径
    # （不传 chat_id 回退 wake 源）在这些场景必出空历史，让「先看再发」整个
    # 落空。显式给了 target 就用它；未给（普通事件内回复）保留事件源回退。
    recent_chat_log = _build_recent_chat_log(target_chat_id)
    unread_briefs = [
        {"sender": str(e.get("sender") or "对方"), "text": str(e.get("text") or "")}
        for e in unread
    ]

    # 设计原则：模型读完后必须立刻重新组织回复。
    # 不保留草稿（让模型自己根据完整历史判断要怎么改）；用平铺直叙的语义。
    response: dict[str, Any] = {
        "sent": False,
        "result_summary": (
            f"我的消息发送失败了，因为有 {len(unread)} 条新消息未读，"
            "原话在 unread_messages 里。为了避免我的回复过时，"
            "结合未读原话和下面的近期对话历史，重新组织我的回复再发一次。"
        ),
        # 未读消息原话（谁说了什么——盲重发的根修）
        "unread_messages": unread_briefs,
        # 完整对话流水：发送目标通道的近 10 条（含本实例 + 其他 bot + 真人）
        "recent_chat_log": recent_chat_log or "（目标通道暂无可加载的近期流水）",
    }

    return _withhold(text, response, voice_reply=voice_reply)


def send_block_reason(*, target_chat_id: str = "") -> dict[str, Any] | None:
    """发送裁决的预判（只读）：此刻发出去会不会被拦、拦在哪道关卡。

    与 check_before_send 同一套检测、零副作用——不消费事件、不登记「已查看
    通道」。用在出声之前：语音回复的参数逐句流出时就在提交合成了，第一句
    出声早于 send_message 真正执行；发声出口每一句出声前先问这里，会被拦的
    一句都不提交，整条留给执行时的 check_before_send 裁决（2026-12-12 zhp：
    发送失败的那句话被念出来了）。问它的只会是出声口——经过那里的都是用嘴
    说的话，所以关卡三在这里不看唤醒来自哪个平台，一律照问。

    target_chat_id 留空 = 目标还不知道（工具参数只流出了一半），关卡二不判，
    执行时照判。

    返回 {"gate": 名称, "unread": 未读条数, "enforced: 执行时是否真拦}；None =
    放行。enforced=False 只出现在影子档的关卡三上：执行时裁决对它只留痕、
    不拦，预判也就只能留痕——预判扣住的必须是执行时真会拦下的，否则会出
    「没念出声、却照常发出去」的错位。影子档的关卡三命中不挡后面的关卡：
    后面还有真会拦的，报后面那道。

    自身出错按放行——关卡故障不拦发送，与 check_before_send 同口径。
    """
    try:
        mode = _other_speaking_gate_mode()
        shadow_hit = None
        if mode != "off" and _other_holds_floor():
            if mode == "on":
                return {"gate": "other_speaking", "unread": 0, "enforced": True}
            shadow_hit = {"gate": "other_speaking", "unread": 0, "enforced": False}
        unread, _seen_ids = _collect_unread(quiet=True)
        if unread:
            return {"gate": "unread", "unread": len(unread), "enforced": True}
        if target_chat_id and _channel_unviewed(target_chat_id):
            return {"gate": "channel_unviewed", "unread": 0, "enforced": True}
        return shadow_hit
    except Exception:
        logger.debug("send_block_reason failed (fail-open)", exc_info=True)
    return None


# ---------------------------------------------------------------------------
# Shared helpers — 检测（只读）
# ---------------------------------------------------------------------------


def _other_speaking_gate_mode() -> str:
    """关卡三的档位：off / shadow / on（缺省影子）。档位的定义与理由在
    infrastructure.perception.voice.settings，与发言权模型的其它档位同处；
    env 覆盖，非法值回落缺省档。档位自己读不出来按缺省档——不能因为读不到
    档位就让整道发送关卡失效。"""
    try:
        from infrastructure.perception.voice import settings as _vset

        v = (os.getenv("ASR_OTHER_SPEAKING_GATE") or _vset.OTHER_SPEAKING_GATE).strip().lower()
        return v if v in _vset.OTHER_SPEAKING_GATE_MODES else _vset.OTHER_SPEAKING_GATE
    except Exception:
        return "shadow"


def _other_speaking_block(text_len: int) -> dict[str, Any] | None:
    """关卡三（执行时），按档位裁决：on → 拦截回执；shadow → 只留痕、放行；
    off、或对方没拿着发言权 → None（放行）。只对用嘴说的回复调用。"""
    mode = _other_speaking_gate_mode()
    if mode == "off" or not _other_holds_floor():
        return None
    if mode == "shadow":
        logger.info(
            "[shadow] send would be blocked: other holds the floor "
            "(对方这一轮还没说完), %d chars", text_len,
        )
        return None
    logger.info(
        "send blocked: other holds the floor (对方这一轮还没说完), reply withheld"
    )
    return {"sent": False, "result_summary": _OTHER_SPEAKING_SUMMARY}


def _is_voice_reply(target_chat_id: str, channel: str = "") -> bool:
    """这次发送是不是「对着对方的耳朵说话」的语音回复——关卡三和被拦后的收拾
    只管它（2026-12-12）。只在这里判一次，check_before_send 全程用同一个结论。

    调用方给了通道就按通道判（is_voice_channel：这条通道的话用嘴说）——被
    飞书消息叫醒、小满却用嘴回，也是对着对方的耳朵说话，同样归关卡三管。
    没给通道（旧调用）沿用推断，两个条件：目标不是别的窗口；唤醒事件来自
    语音（对方正在跟小满说话）。飞书/群/微信的通道都带目标 chat，语音通道
    （customer:x_voice）不带——调用方给到这里的 target_chat_id 为空。别的窗口
    的发送不归「对方话没说完」管：那不是在跟对方抢话，内容也未必是对这句话
    的回应。
    """
    if target_chat_id:
        return False
    if channel:
        return is_voice_channel(channel)
    try:
        from domain.lifecycle.runtime_context import get_current_event_platform

        return (get_current_event_platform() or "") == "voice"
    except Exception:
        return False


def _other_holds_floor() -> bool:
    """关卡三的检测：对方拿着发言权（这一轮有转写、还没提交）。

    事实在语音会话里。小满的脑子跑在实例进程、会话在 master：进程内有会话
    直接问，没有就跨进程问（2026-12-12 之前这里只问进程内——实例进程里永远
    问不到，这道关卡从上线起一次都没触发过）。问不到按「没拿着」处理。
    """
    try:
        from infrastructure.config import get_app_instance_id
        from infrastructure.perception.web_voice import voice_session_snapshot

        iid = get_app_instance_id() or ""
        snapshot = voice_session_snapshot(iid) if iid else None
        return bool(snapshot and snapshot.get("other_holds_floor"))
    except Exception:
        logger.debug("voice floor gate check failed (fail-open)", exc_info=True)
        return False


def _unread_entry(ev: dict[str, Any], *, from_db: bool) -> dict[str, Any] | None:
    """一条事件算不算「模型还没看到的对方的话」——关卡一的判据只写在这里。

    算 → 返回给模型看的条目；不算（或没有 event_id）→ None。
    from_db：来自持久化事件队列（显示名查事件类型表）；否则来自内存信号池
    （显示名随事件带）。
    """
    eid = ev.get("event_id")
    if not eid:
        return None
    kind = ev.get("kind", "")
    payload = ev.get("payload", {}) if isinstance(ev.get("payload"), dict) else {}
    if kind in ("message", "group_message"):
        if from_db:
            from domain.lifecycle.event_registry import get_event_type

            type_def = get_event_type(kind)
            display_name = type_def.display_name if type_def else kind
        else:
            display_name = ev.get("display_name") or "新消息"
        return {
            "event_id": eid,
            "kind": kind,
            "display_name": display_name,
            "text": (payload.get("text") or "").strip(),
            "sender": payload.get("sender_name", ""),
        }
    from infrastructure.perception.voice_router import is_voice_session_kind

    if is_voice_session_kind(kind) and payload.get("reply_channel") == "voice":
        # 语音会话句（2026-10-28 zhp：发言前保证回复基于最新语音消息——
        # 语音句走同一道未读闸，模型会带着新句重写回复再发）。
        # kind 集合谓词单一来源（voice_router，2026-12-03 语音 lane
        # 后含 perception_signal/voice_note 两态）
        return {
            "event_id": eid,
            "kind": kind,
            "display_name": "新的语音消息",
            "text": (payload.get("transcript") or "").strip(),
            "sender": "对方",
        }
    return None


def _collect_unread(*, quiet: bool = False) -> "tuple[list[dict[str, Any]], set[int]]":
    """关卡一的检测（只读）：持久化到期未消费事件 + 内存信号池，合并去重。

    返回（给模型看的未读条目，这些事件的 id）。不消费——消费是执行时裁决
    （check_before_send）的事，出声前的预判不能带走任何事件。
    quiet：不记 POP_DUE 那行日志（预判每句出声前问一次，记下来是噪音）。
    """
    unread: list[dict[str, Any]] = []
    seen_ids: set[int] = set()

    def _take(events: Any, *, from_db: bool) -> None:
        for ev in events:
            eid = ev.get("event_id")
            if not eid or eid in seen_ids:
                continue
            entry = _unread_entry(ev, from_db=from_db)
            if entry is None:
                continue
            seen_ids.add(eid)
            unread.append(entry)

    # DB-backed event queue (unconsumed events only)
    try:
        from domain.lifecycle.events import pop_due_events

        _take(pop_due_events(limit=20, quiet=quiet), from_db=True)
    except Exception:
        pass
    # In-memory signalled events (from cron tick during RUNNING session)
    try:
        from domain.lifecycle.session_events import peek_signalled_events

        _take(peek_signalled_events(), from_db=False)
    except Exception:
        pass
    return unread, seen_ids


def _channel_unviewed(target_chat_id: str, *, session_id: str = "") -> str | None:
    """关卡二的检测（只读）：目标通道本会话没看过 → 返回它的近期流水；否则 None。

    通道确实没有对话记录（新通道 / chat_id 没落库）也算看过——空历史拦了
    也不知道该看什么。账本不可用按不拦（fail-open）。
    """
    if not target_chat_id:
        return None
    try:
        from domain.lifecycle.channel_views import has_viewed_channel

        if has_viewed_channel(target_chat_id, session_id=session_id):
            return None
    except Exception:
        # 账本不可用时不应阻塞发送（fail-open）。
        return None
    return _build_recent_chat_log(target_chat_id) or None


def _check_target_channel_viewed(
    target_chat_id: str,
    *,
    session_id: str = "",
) -> dict[str, Any] | None:
    """关卡二（执行时）：目标通道是否被本 session 查看过。

    未查看 → 拦截，加载【目标通道】的近期流水（而非事件来源 chat），
    并登记已查看避免模型重发时被同一道关卡循环拦。
    已查看 / 目标为空 / 账本不可用 → return None 放行。
    """
    recent_chat_log = _channel_unviewed(target_chat_id, session_id=session_id)
    if not recent_chat_log:
        return None
    # 补完后立即登记，避免同一 session 重发被循环拦截。
    try:
        from domain.lifecycle.channel_views import mark_channel_viewed

        mark_channel_viewed(target_chat_id, session_id=session_id)
    except Exception:
        pass   # 登记失败也已尽力补历史，不拦

    return {
        "sent": False,
        "result_summary": (
            f"我正要发消息到通道 {target_chat_id}，但本会话还没看过它的近期对话。"
            "已把该通道的历史加载在下面。**先对照检查**：我刚才想发的内容是否已经被"
            "历史里的新消息回答/改变（对方可能已回复、情况可能已变化）——"
            "如果还该发就原样重发，如果过时就重新组织。"
        ),
        "recent_chat_log": recent_chat_log,
    }


def _withhold(
    text: str, block: dict[str, Any] | None, *, voice_reply: bool,
) -> dict[str, Any] | None:
    """拦截出口：没有拦截原样放行；拦截了、且是用嘴说的回复，先收拾这条语音
    回复的残局再交回去。是不是语音回复由入口判一次（_is_voice_reply），这里
    不再重判。"""
    if block is not None and voice_reply:
        _settle_withheld_voice_reply(text, block)
    return block


def _settle_withheld_voice_reply(text: str, block: dict[str, Any]) -> None:
    """发送被拦时收拾这条语音回复的残局（2026-12-12）。

    语音回复有两样东西跑在这道关卡前面：逐句提前出声、草稿气泡随模型输出
    流式长出来。裁决=拦截时——
      - 一个字没念（常态：出声前的预判已经拦住）→ 把草稿气泡收掉。没发出去
        的话不该留在对话里；
      - 已经念出字（预判放行后、执行前又来了新消息或对方又开口——窄口）→
        念出的不撤，在途的其余段停掉，气泡截到已念处，并在回执里告诉模型
        念了多少，重写时别把已念的部分原样再说一遍。
    只管用嘴说的回复：别的平台的发送既不出声、也没有草稿气泡。
    """
    try:
        from domain.lifecycle.runtime_context import get_voice_prespeak_offset
        from infrastructure.config import get_app_instance_id
        from infrastructure.perception.web_voice import (
            notify_reply_discard,
            voice_stop_playback,
        )

        iid = get_app_instance_id() or ""
        spoken = int(get_voice_prespeak_offset() or 0)
        heard = text[:spoken] if spoken > 0 else ""
        # 顺序要紧：先改气泡、后停播——停播事件会让页面把当前气泡封口。
        notify_reply_discard(iid, heard)
        if heard:
            voice_stop_playback(iid)
            block["result_summary"] = (
                f"{block.get('result_summary', '').rstrip()}"
                f"（这条回复的前 {len(heard)} 个字已经开始念了，后面的停了没念；"
                "重新组织时别把已念的部分原样再说一遍。）"
            )
        logger.info("send withheld on voice: spoken_chars=%d", len(heard))
    except Exception:
        logger.debug("settle withheld voice reply failed", exc_info=True)


def _build_recent_chat_log(chat_id: str = "") -> str | None:
    """构建指定通道的最近 10 条对话流水，仿 sense_conversation。

    chat_id 为空时回退到当前事件来源 chat（向后兼容旧调用）。
    """
    if not chat_id:
        try:
            from domain.lifecycle.runtime_context import get_current_event_chat_id
            chat_id = get_current_event_chat_id() or ""
        except Exception:
            chat_id = ""
    if not chat_id:
        return None
    try:
        # 双库统一读取（messages.db 群聊 + conversation_log 私聊/语音）——
        # 旧版只读 messages.db，私聊通道被关卡二拦截时加载不到任何流水
        # （私聊消息只落 conversation_log），拦截等于死循环拦空。
        from domain.lifecycle.scheduler import _fetch_stream_msgs
        msgs = _fetch_stream_msgs(chat_id, limit=10)
        if not msgs:
            return None
        lines: list[str] = []
        for m in msgs:
            sender = (m.get("sender_name") or "").strip()
            if not sender:
                sender = m.get("sender_id") or "未知"
                if len(sender) > 16:
                    sender = sender[:12] + "…"
            text = (m.get("text") or "").strip()
            if not text:
                continue
            lines.append(f"{sender}：{text}")
        return "\n\n".join(lines)
    except Exception:
        return None
