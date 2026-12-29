"""语音通道入口（断点闭合/联系人绑定/事件发射是入口编排，不是账本）。

2026-12-08 账本归一 + 批B 模块归位定稿：

- 对话账本=domain.messages（messages.db 唯一账本，UNIQUE(source,msg_ref)
  原生签收）；log_conversation/read_conversation 等账本面已迁入正家；
- 本模块剩余职责：语音通道入口编排（submit_voice_channel_message /
  record_voice_inbound / resolve 系）与语音投递水位（chat_stream
  「流水不含当前」的进程内账）；
- 通道 ID 语义（voice_channel_chat_id / channel_* 系）单一来源在
  domain.messages，本模块按需 import 不再 re-export。
"""

from __future__ import annotations

import logging
import uuid as _uuid
from datetime import datetime
from typing import TYPE_CHECKING

from domain.messages import (
    VOICE_LEGACY_CHANNEL,
    channel_chat_type,
    channel_platform,
    group_id_from_channel,
    is_app_group_channel,
    is_local_window_channel,
    is_voice_window_channel,
    read_conversation,
    voice_channel_chat_id,
)

if TYPE_CHECKING:
    # 仅注解用（submit 的 lane 形参）；运行时零耦合——lane 实例由调用方传入
    from infrastructure.perception.voice_lane import Lane

logger = logging.getLogger(__name__)

# 话轮相邻注的时间窗（秒）：间隔超过它视为新话轮，不注（不制造伪关联）。
# 120s 与事件防抖合并窗同量级——窗内两句才谈得上「接着说」。
_TURN_ADJACENCY_WINDOW_S = 120


def _utterance_adjacency_note(instance_id: str, chat: str, speaker_label: str,
                              sender_name: str = "") -> str:
    """上一条同通道入站语音的事实性相邻注（只报事实，不判语义）。

    用户思考停顿被投递闸切成两句（0.8s 人停 + 0.5s 字停，2026-12-26 定）时，
    后半句以独立事件到达，与前半句之间没有任何关联字段——模型此前只能靠
    流水相邻性猜续接。这里给事件 notes 带一句账本事实：上一条语音多久前
    投出、说话人是谁（换了人如实标注）、其间我回了几条。续接/修订的判定
    留给模型读上下文完成，不新增 LLM 调用。通道里还没有入站语音（首次
    开口）或间隔超窗 → 空串不注。"""
    who = (speaker_label or sender_name or "").strip()
    try:
        from domain.lifecycle.clock import LOCAL, now_dt
        from domain.messages import read_channel_history
        from infrastructure.config import (
            reset_current_instance_id,
            set_current_instance_id,
        )

        token = set_current_instance_id(instance_id)
        try:
            rows = read_channel_history(conversation_id=chat, limit=10)
        finally:
            reset_current_instance_id(token)
    except Exception:
        logger.debug("utterance adjacency read failed", exc_info=True)
        return ""
    if not rows:
        return ""
    rows.reverse()  # 时间正序
    prev_in = None
    outs_between = 0
    for r in rows:
        if (r.get("direction") or "") == "in":
            prev_in = r
            outs_between = 0
        elif prev_in is not None:
            outs_between += 1
    if prev_in is None:
        return ""
    try:
        prev_dt = datetime.fromisoformat(prev_in.get("created_at") or "")
        if prev_dt.tzinfo is None:
            # 账本 ts 存 naive 本地时间（messages.db 实测「YYYY-MM-DD HH:MM:SS」），
            # now_dt() 是 aware——不补 tz 就相减是 TypeError，且会被上面的兜底
            # 吞成「永远不注」。按账本口径补本地时区。
            prev_dt = prev_dt.replace(tzinfo=LOCAL)
        gap = (now_dt() - prev_dt).total_seconds()
    except Exception:
        return ""
    if gap < 0 or gap > _TURN_ADJACENCY_WINDOW_S:
        return ""
    prev_speaker = (prev_in.get("sender_name") or "").strip() or "未知"
    if outs_between:
        reply_fact = f"其间我已回复 {outs_between} 条"
    else:
        reply_fact = "其间我未回复"
    if prev_speaker == who:
        return (f"话轮相邻：上一条语音（{prev_speaker}）{int(gap)} 秒前投出，"
                f"{reply_fact}。")
    return (f"话轮相邻：上一条语音（{prev_speaker}，非{who or '未知'}）"
            f"{int(gap)} 秒前投出，{reply_fact}。")


def _inbound_chat(channel_id: str, sender_id: str) -> str:
    """本入口的通道（落账与事件 payload 共用这一个算法）：会话建立即绑定的
    通道 ID 优先（VAD/ASR 整条感知链路带着它），否则按约定生成（未连会话的
    文字入口）。带通道 ID 时只认本机窗口通道——语音窗或内部群（群里打字也从
    这里落账）；外部 IM 的会话 ID 不收，回落约定语音窗并告警（2026-12-12：
    一条被记到飞书私聊名下的语音行，会让会话重启后跟着它挂到飞书上，且每次
    重启自我维持）。"""
    chat = (channel_id or "").strip()
    if chat and not is_local_window_channel(chat):
        logger.warning(
            "voice inbound channel is not a local window channel "
            "(prefix=%s…); filed to the default voice window instead",
            chat[:3],
        )
        chat = ""
    return chat or voice_channel_chat_id(sender_id)


def record_voice_inbound(
    *,
    instance_id: str,
    text: str,
    channel_id: str = "",
    speaker_label: str = "",
    sender_id: str = "zhp",
    sender_name: str = "对方",
    attachments: list[dict] | None = None,
    meta_json: str = "",
    format: str = "text",
) -> tuple["int | None", bool]:
    """语音通道入站统一账务入口（2026-11-05 zhp 通道抽象：入口必须唯一，
    落账不随调用方分叉）。一次写：签收（UNIQUE(source,msg_ref) 幂等）+ 对话
    正文 + 渲染元数据同体落账本（2026-12-08 归一：旧 record_inbound+
    log_conversation 双笔退役）。窗口档案自动注册（联系人与通道解耦）。
    事件发射（message / perception_signal）留在各自调用方——事件语义允许
    按入口分，落账不允许。

    Returns:
        (row_id, inserted) 三态契约（同 record_message）：inserted=True=
        新消息（row_id=账本行 id，随 event_sent 帧下行——tickHist 会话中
        分支据此精确去重，12-08 丢行挂账根修）；inserted=False 且
        row_id>0=平台级重复（重放/双投，拦截事件）；row_id=None=落账失败
        （宁重复不丢失，事件照发）。
    """
    if not instance_id or not (text or "").strip():
        return None, False
    chat = _inbound_chat(channel_id, sender_id)
    # 说话人（zhp 2026-11-05：未知/主人/张三显示在 who 行，不拼进消息文本）——
    # 语音输入的 sender_name=实际说话人；落库文本剥掉"说话人："前缀（纯文本域）。
    who = (speaker_label or "").strip()
    if who and text.startswith(f"{who}："):
        text = text[len(who) + 1:]
    display_name = who or sender_name
    try:
        from domain.contacts import upsert_chat
        from domain.messages import record_message
        from infrastructure.config import (
            reset_current_instance_id,
            set_current_instance_id,
        )

        token = set_current_instance_id(instance_id)
        # 类型/平台是通道属性（2026-11-06 群=通道）：app:group:* → group/app，
        # 单聊窗口 → dm/voice。调用方零新增参数，落账与通道 ID 永不漂移。
        ctype = channel_chat_type(chat)
        platform = channel_platform(chat)
        up_name = display_name
        if ctype == "group":
            # 群窗口档案名=群名（不随发言人漂移；读注册表，查不到退发言人）
            try:
                from domain.app_groups import get_group

                up_name = ((get_group(group_id_from_channel(chat)) or {})
                           .get("name") or display_name)
            except Exception:
                pass
        try:
            # dm 窗口绑对方联系人（2026-11-09 外键改造，与 ingress 同构）：
            # 幂等取 stub（_register_voice_contact 随后补名，同 stub 同行）；
            # 群窗口不绑（成员多人）。
            _ct_id = ""
            if ctype == "dm":
                try:
                    from domain.contacts import get_or_create_stub
                    _stub = get_or_create_stub(platform, sender_id, kind="human")
                    _ct_id = (_stub or {}).get("id") or ""
                except Exception:
                    _ct_id = ""
            upsert_chat(chat, name=up_name, chat_type=ctype, contact_id=_ct_id)
            _row, inserted = record_message(
                direction="in",
                source="customer",
                chat_id=chat,
                platform_sender=sender_id,
                sender_name=display_name,
                sender_role="human",
                # 全文入库（007 切片A FR-019）：写入侧不再截 2000——模型回看
                # 的裁剪在读取侧，显示投影拿到的也是全文。
                text=text,
                msg_ref=f"cust-{_uuid.uuid4().hex[:12]}",
                attachments=attachments or None,
                platform=platform,
                chat_type=ctype,
                meta_json=meta_json or "",
                format=(format or "").strip() or "text",
            )
            if not inserted and _row is not None:
                # 明确的平台重复（重放）→ 拦截；row_id=None 是落库异常
                # （如沙箱无 DB）→ 宁重复不丢失，照常放行
                return _row, False
            return _row, True
        finally:
            reset_current_instance_id(token)
    except Exception:
        # 整个账务失败（如沙箱无 DB）不拦截事件——宁重复不丢失
        logger.debug("record_voice_inbound failed (non-blocking)", exc_info=True)
        return None, False


def _register_voice_contact(instance_id: str, sender_id: str,
                            speaker_label: str, sender_name: str) -> None:
    """语音/对话框入口的联系人注册补位（2026-11-06 zhp：和我联系不是联系么）。

    外部通道（飞书等）由 ingress handler 注册 sender；语音/主界面打字走本
    通道统一入口此前没接，contacts 一直空表。命名优先级：声纹说话人标签
    （最具体的身份）> 调用方 sender_name（非默认占位"对方"）> 主人声纹档
    label > 不命名（stub 留空，agent 可见 ID）。

    占位不是名字（2026-11-09 zhp：机制而非一次性修复）：档案现有名为空或
    占位名（现措辞「说话人」，存量「未知说话人」）时都允许刷新；候选名本身
    是占位值（声纹没判出）也不配当真名写入——否则占位永久挡住真名（小满
    实锤）。占位判定统一走 is_placeholder_speaker_name（两类措辞都认）。
    """
    from domain.contacts import (
        get_or_create_stub, is_placeholder_speaker_name, update_contact,
    )

    stub = get_or_create_stub("voice", sender_id, kind="human")
    if stub is None:
        return
    cur = (stub.get("name") or "").strip()
    if not is_placeholder_speaker_name(cur):
        return
    name = (speaker_label or "").strip()
    if is_placeholder_speaker_name(name):
        name = ""
    if not name and sender_name and sender_name.strip() not in ("", "对方") \
            and sender_name.strip() != (sender_id or "").strip():
        # ID 不是名字（zero 实锤：主界面入口 sender_name 传了 "zhp"，档案
        # 就叫 zhp——平台标识当人名是占位，不是命名）。
        name = sender_name.strip()
    if not name:
        try:
            from infrastructure.perception.speaker_registry import get_speaker_registry

            profile = get_speaker_registry(instance_id).get_user_profile()
            if profile is not None:
                name = (profile.label or "").strip()
        except Exception:
            name = ""
    if not is_placeholder_speaker_name(name):
        update_contact(stub["id"], name=name)


def submit_voice_channel_message(
    *,
    instance_id: str,
    text: str,
    media: str,
    channel_id: str = "",
    speaker_label: str = "",
    sender_id: str = "zhp",
    sender_name: str = "对方",
    extra_payload: dict | None = None,
    attachments: list[dict] | None = None,
    format: str = "text",
    emit: bool = True,
    meta_json: str = "",
    lane: "Lane | None" = None,
) -> dict:
    """语音通道统一消息入口（2026-11-05 zhp 通道抽象终态）：落入通道、
    由通道触发事件。入口（ws 麦 ASR 切分 / 对话框文字）只带内容与 media
    类型，不直接操作事件系统；通道负责落账 + 按 media 选事件形态并透传
    参数——语义/模版决策归下游，模块间低耦合。

    extra_payload：调用方附加参数原样并入事件 payload（语音会话的
    in_progress、quick_first_reply、终断提示等，通道不理解其语义）。

    attachments：用户上传的附件（2026-11-06 拖拽上传）：
    [{"path": "apps/{iid}/uploads/xxx.png", "name": "xxx.png", "kind": "image|file"}]
    ——文本侧追加附件提示行（agent 感知路径：文档直接读，图片由 agent 层
    转 vision content）；落账 media 升级为 image（有图片附件时）。

    emit：False=只落账不投递事件（2026-11-06 zhp 群响应策略：不查看/
    未被艾特的成员消息照进账本——房间可见——但不唤醒）。

    lane：语音投递分级（2026-12-03 zhp 语音 lane，fast/normal）。由调用方
    （会话状态拥有方，带对话惯性事实）判定后透传给投递点选事件 kind；
    缺省 None=投递点冷状态兜底判定。通道不理解其语义，只透传。

    Returns:
        {"inserted": bool, "event_id": int, "lane": str|None, "row_id":
        int|None}——inserted=False 为重复消息（或落账失败），调用方不应下发
        event_sent；row_id=账本行 id（12-08 起随 event_sent 帧下行，前端
        tickHist 会话中分支精确去重的实据——丢行挂账根修）。
    """
    if media == "text" and not (channel_id or "").strip():
        # 单聊文字输入 → 打断残局作废（2026-11-09 zhp"下一事件非语音→打断
        # 带的内容没价值，可以清掉了"）。概念归属：残局=语音能力内部状态
        # （挂本通道的语音会话），清除规则=通道侧规则——谓词与下方 chat 默认
        # 逻辑同构（无 channel_id=默认单聊=语音会话通道）；群/跨通道文字
        # （显式 channel_id，含 agent 群广播——那是 agent 说话不是用户输入）
        # 不属本通道，不动残局。语音能力只执行清理（close_breakpoint），
        # 何时清由通道判（media/channel 是通道词汇）。
        try:
            from infrastructure.perception.web_voice import get_web_voice_hub

            get_web_voice_hub().close_breakpoint(instance_id)
        except Exception:
            pass
    atts = [a for a in (attachments or [])
            if isinstance(a, dict) and str(a.get("path") or "").strip()]
    # 提示行拼装收口到 rich_content（007 切片A：显示投影用其确定性求逆
    # strip_attachment_hint 剥行，模型感知投影逐字不变——compose 与求逆
    # 必须同源，否则要么吞正文要么留尾巴）
    from domain.messages.rich_content import compose_attachment_hint

    _hint = compose_attachment_hint(atts)
    text_out = ((text + "\n") if (text and _hint) else text) + _hint
    # 落账与事件 payload 用同一个通道（算法在 _inbound_chat，只算一次）
    chat = _inbound_chat(channel_id, sender_id)
    # 话轮相邻注必须在落账前算：落账后「上一条入站语音」就是当前这句自己，
    # 会读出 0 秒假相邻（2026-12-28 自查；测试桩挡不住——record 被打桩时账本
    # 不增长，真机路径才会露馅）。
    _adj = _utterance_adjacency_note(instance_id, chat, speaker_label,
                                     sender_name)
    row_id, inserted = record_voice_inbound(
        instance_id=instance_id, text=text_out, channel_id=chat,
        speaker_label=speaker_label,
        sender_id=sender_id, sender_name=sender_name,
        attachments=atts,
        meta_json=meta_json,
        format=format or "text",
    )
    if not inserted:
        return {"inserted": False, "event_id": 0}
    if not emit:
        # 只落账不投递（群响应策略：不查看/未被艾特——房间可见、不唤醒）
        return {"inserted": True, "event_id": 0, "no_event": True,
                "row_id": row_id}
    try:
        from domain.lifecycle.events import (
            emit_event,
            reset_instance_context,
            set_instance_context,
        )
        from domain.lifecycle.clock import beijing_now_dt

        payload = {
            "chat_id": chat,
            "sender_id": sender_id,
            "sender_name": sender_name,
            "reply_channel": "voice",
            "at": beijing_now_dt().isoformat(timespec="seconds"),
        }
        evt_token = set_instance_context(instance_id)
        # DB 路径上下文（2026-11-06 跨库写入变体 bug）：事件落库按
        # infrastructure._instance_id_var 解析 state.db——只设生命周期
        # channel var 不够，非 default 实例的消息会静默写进 default
        # 实例的库（目标实例永远看不到，8/26 同族 bug 第 N 变体）。
        # 通道统一入口是唯一正确的修补点——所有通道消息一起受益。
        try:
            from infrastructure.config import (
                reset_current_instance_id,
                set_current_instance_id,
            )

            db_token = set_current_instance_id(instance_id)
        except Exception:
            db_token = None
        try:
            # 主人也是联系人：注册补位放在 db_token scope 内（contacts 的
            # state.db 按 instance ContextVar 解析，作用域外会写错库）。
            try:
                _register_voice_contact(instance_id, sender_id, speaker_label, sender_name)
            except Exception:
                logger.debug("voice channel contact register failed", exc_info=True)
            if media == "voice":
                # 语音事件形态复用感知层既有发射器（payload 组装/日志不重复造；
                # audio_sense 的非通道感知注入也走它）。通道字段经 extra 并入，
                # 调用方会话参数（quick_first_reply 等）原样透传。
                from infrastructure.perception.voice_router import (
                    emit_segment_to_instance,
                )

                voice_extra = {
                    "chat_id": chat,
                    "sender_id": sender_id,
                    "sender_name": (speaker_label or "").strip() or sender_name,
                    "speaker": (speaker_label or "").strip(),
                    "media": "voice",
                    "platform": "voice",
                }
                if extra_payload:
                    voice_extra.update(extra_payload)
                # 话轮相邻事实注（落账前已算，见上方注释）：与调用方自带 notes
                # 合并，不覆盖其键（web_voice 的模式文案/打断三件套在 notes 里）。
                if _adj:
                    _notes = dict((extra_payload or {}).get("notes") or {})
                    _notes["turn_adjacency"] = _adj
                    voice_extra["notes"] = _notes
                event_id = emit_segment_to_instance(
                    instance_id, text, "", None, extra_payload=voice_extra,
                    lane=lane,
                ) or 0
                return {"inserted": True, "event_id": event_id,
                        "lane": lane.value if lane is not None else None,
                        "row_id": row_id}
            payload.update({
                "text": text_out,
                "media": "image" if any(a.get("kind") == "image" for a in atts) else "text",
                "customer_message": True,
                "platform": "voice",
            })
            # format 非缺省才带（007 契约 §4：群事件 payload 带 format；
            # 旧前端按缺省 text 处理，键省略即兼容）
            if (format or "text") != "text":
                payload["format"] = format
            if atts:
                payload["attachments"] = [
                    {"path": a["path"], "name": a.get("name") or "", "kind": a.get("kind") or "file"}
                    for a in atts
                ]
            if extra_payload:
                payload.update(extra_payload)
            event_id = emit_event("message", payload)
            return {"inserted": True, "event_id": event_id, "row_id": row_id}
        finally:
            reset_instance_context(evt_token)
            if db_token is not None:
                try:
                    reset_current_instance_id(db_token)
                except Exception:
                    pass
    except Exception:
        logger.warning("submit_voice_channel_message emit failed", exc_info=True)
        return {"inserted": True, "event_id": 0, "row_id": row_id}


def resolve_voice_channel() -> str:
    """解析当前语音通道：只在语音窗家族（customer:*）里选，别的通道进不来。

    事件上下文的 chat_id 在家族内就用它（语音唤醒、客户来电会话）；不在
    家族内（飞书私聊、内部群…）或为空时，查库跟随输入侧最近的语音窗
    （worker 侧执行输出工具时上下文可能为空；in/out 同库同实例）。库内只有
    legacy 假通道时才回落。

    用嘴说出去的话只属于语音窗，叫醒它的是哪个通道不算数（2026-12-12
    zhp：语音通道只和语音通道有关，会话不可能切到飞书去）。此前这里只排除
    内部群（2026-11-06 zero「到」踩中后补的），飞书私聊 ID 畅通无阻：飞书
    消息叫醒的一次回复用嘴说了，就记到飞书私聊名下；会话重启按「库内最近
    一条语音行」重挂，跟着挂到飞书上，之后每句话都记过去、每次重启重来。
    """
    try:
        from domain.lifecycle.runtime_context import get_current_event_chat_id

        cid = (get_current_event_chat_id() or "").strip()
        if is_voice_window_channel(cid):
            return cid
    except Exception:
        pass
    try:
        for row in read_conversation(platform="voice", limit=50, offset=0):
            cid = str(row.get("conversation_id") or "").strip()
            if is_voice_window_channel(cid):
                return cid
    except Exception:
        pass
    return VOICE_LEGACY_CHANNEL


def _bound_family(channel: str) -> str:
    """会话挂载目标的家族名——只用于留痕（挂在哪一类通道上，不带具体 ID）。"""
    c = (channel or "").strip()
    if is_voice_window_channel(c):
        return "voice-window"
    if c == VOICE_LEGACY_CHANNEL:
        return "legacy"
    if is_app_group_channel(c):
        return "app-group"
    return "outside"


def resolve_bound_voice_channel(instance_id: str) -> str:
    """解析语音连接的通道挂载目标（2026-11-05 zhp：方向是"当前语音挂载
    到哪个通道"——通道是联系人/通道库里的先在实体，会话建立时解析挂载，
    不是语音生成通道）。库内无语音通道记录才按约定初始化（首次对话）。

    自带实例上下文，master/worker 两侧均可调。挂载结果留一行痕（只出家族
    名）：语音会话只可能挂在语音窗家族，挂到别的家族=解析还在漏（2026-12-12
    会话挂到飞书私聊的事故里，日志上找不到「会话挂在哪」这一行）。
    """
    try:
        from infrastructure.config import (
            reset_current_instance_id,
            set_current_instance_id,
        )

        token = set_current_instance_id(instance_id)
        try:
            channel = resolve_voice_channel()
        finally:
            reset_current_instance_id(token)
    except Exception:
        channel = voice_channel_chat_id()
    family = _bound_family(channel)
    log = logger.info if family in ("voice-window", "legacy") else logger.warning
    log("voice channel bound: instance=%s family=%s",
        (instance_id or "")[:8], family)
    return channel


# ── 语音事件投递水位（2026-12-03 zhp：流水不含当前）──────────────────
# 静默期收集随唤醒事件整块送达（事件消息=当前内容的唯一载体），同一批
# 行不由 chat_stream 流水在「本 wake」重复携带。一次性消费：T0 首次拉取
# 即取走水位，后续 wake 里这批行回归历史身份照常引导。
# 进程内账本（重启清零→重启后首个 wake 的流水可能多带一批旧行，可容忍）。
_STREAM_DELIVERED: dict[str, float] = {}


def mark_stream_delivered(chat_id: str, before_ts: float) -> None:
    """登记某会话的一批行已随事件投递（before_ts=本批最早行时刻）。

    本 wake 内 chat_stream 拉取排除 created_at >= before_ts 的行——单一
    来源：当前内容归事件消息独占，流水只带真历史。
    """
    if chat_id and before_ts > 0:
        prev = _STREAM_DELIVERED.get(chat_id, 0.0)
        _STREAM_DELIVERED[chat_id] = max(prev, before_ts)


def pop_stream_delivered(chat_id: str) -> float:
    """取走该会话的投递水位（epoch 秒，0=无登记；取走即清——只管本 wake）。"""
    return _STREAM_DELIVERED.pop(chat_id or "", 0.0)
