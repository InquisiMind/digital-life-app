"""语音通道入口 + 对话账本兼容委托（2026-12-08 账本归一）。

归一定案（zhp 拍板：一切过通道——进=写通道账（签收+触发事件），出=写通
道账）：对话账本整体并入 messages.db（domain.messages，UNIQUE(source,
msg_ref) 原生签收）。本模块剩余职责：

- 语音通道入口编排（submit_voice_channel_message / record_voice_inbound /
  resolve 系）：断点闭合、联系人绑定、事件发射是入口语义，不是账本；
- 兼容委托（log_conversation / read_conversation）：≈25 个调用点与测试
  的平滑面，内部转发 domain.messages——清扫后调用方直连（退役批次处理）；
- 语音投递水位（进程内，chat_stream「流水不含当前」）。

通道 ID 约定（voice_channel_chat_id / group_channel_id / channel_* 系）
已搬家 domain.messages，此处 re-export 保住既有 import 面。
"""

from __future__ import annotations

import logging
import uuid as _uuid

from domain.messages import (  # 通道 ID 语义单一来源（兼容 re-export）
    APP_GROUP_CHANNEL_PREFIX,
    VOICE_LEGACY_CHANNEL,
    channel_chat_type,
    channel_platform,
    group_channel_id,
    group_id_from_channel,
    is_app_group_channel,
    is_voice_channel,
    voice_channel_chat_id,
)

logger = logging.getLogger(__name__)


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
    # 通道 ID：会话建立即绑定的优先（VAD/ASR 整条感知链路带着它），
    # 否则按约定生成（未连会话的文字入口）
    chat = (channel_id or "").strip() or voice_channel_chat_id(sender_id)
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
    占位"未知说话人"时都允许刷新；候选名本身是占位值（声纹没判出）也不配
    当真名写入——否则占位永久挡住真名（小满实锤）。
    """
    from domain.contacts import (
        UNKNOWN_SPEAKER_NAME, get_or_create_stub, update_contact,
    )

    stub = get_or_create_stub("voice", sender_id, kind="human")
    if stub is None:
        return
    cur = (stub.get("name") or "").strip()
    if cur and cur != UNKNOWN_SPEAKER_NAME:
        return
    name = (speaker_label or "").strip()
    if name == UNKNOWN_SPEAKER_NAME:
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
    if name and name != UNKNOWN_SPEAKER_NAME:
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
    row_id, inserted = record_voice_inbound(
        instance_id=instance_id, text=text_out, channel_id=channel_id,
        speaker_label=speaker_label,
        sender_id=sender_id, sender_name=sender_name,
        attachments=atts,
        meta_json=meta_json,
        format=format or "text",
    )
    if not inserted:
        return {"inserted": False, "event_id": 0}
    chat = (channel_id or "").strip() or voice_channel_chat_id(sender_id)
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
    """解析当前语音通道：事件上下文 chat_id 优先，其次库内最近的真通道。

    worker 侧执行输出工具时上下文可能为空，此时查库跟随输入侧已定义的
    通道（in/out 同库同实例，天然一致）；库内也只有 legacy 假通道时才回落。
    群通道（app:group:*）不是语音通道——上下文带群 chat_id 或库内最近落过
    群账时都不能被这里捞走（否则语音回复会错记进群流并出声，2026-11-06
    zero「到」实测踩中：语音通道回复落群账+TTS 出声）。
    """
    try:
        from domain.lifecycle.runtime_context import get_current_event_chat_id

        cid = (get_current_event_chat_id() or "").strip()
        if cid and not is_app_group_channel(cid):
            return cid
    except Exception:
        pass
    try:
        for row in read_conversation(platform="voice", limit=50, offset=0):
            cid = str(row.get("conversation_id") or "").strip()
            if cid and cid != VOICE_LEGACY_CHANNEL and not is_app_group_channel(cid):
                return cid
    except Exception:
        pass
    return VOICE_LEGACY_CHANNEL


def resolve_bound_voice_channel(instance_id: str) -> str:
    """解析语音连接的通道挂载目标（2026-11-05 zhp：方向是"当前语音挂载
    到哪个通道"——通道是联系人/通道库里的先在实体，会话建立时解析挂载，
    不是语音生成通道）。库内无语音通道记录才按约定初始化（首次对话）。

    自带实例上下文，master/worker 两侧均可调。
    """
    try:
        from infrastructure.config import (
            reset_current_instance_id,
            set_current_instance_id,
        )

        token = set_current_instance_id(instance_id)
        try:
            return resolve_voice_channel()
        finally:
            reset_current_instance_id(token)
    except Exception:
        return voice_channel_chat_id()


def log_conversation(
    *,
    platform: str,
    conversation_id: str,
    chat_type: str,
    direction: str,
    text: str,
    sender_name: str = "",
    meta_json: str = "",
    attachments: list[dict] | None = None,
    format: str = "text",
) -> None:
    """写入一条对话记录（2026-12-08 起为统一账本兼容委托——存储已归一
    messages.db，本函数保留 ≈25 个调用点的平滑面，清扫批次退役）。

    Args:
        platform: 'voice' | 'feishu'（lark 归一后） | 'wechat' | 'app'
        conversation_id: 通道 ID（customer:*_voice / app:group:* / oc_xxx / xxx@im.wechat）
        chat_type: 'dm' | 'group'
        direction: 'in' | 'out'
        text: 消息文本（007 切片A 起存全文，FR-019；读取侧按平台裁剪）
        sender_name: 发送者名称（人类消息时有效）
        meta_json: 结构化附加元数据（JSON 字符串，如静默唤醒折叠渲染的
                   silent_meta——回放渲染与实时下行同构，2026-11-07）
        attachments: 附件清单（2026-11-10 附件账本）
        format: 作者契约格式（007 切片A：'text' | 'markdown'；显示投影按
                data-model §3 键省略规则消费）
    """
    try:
        from domain.messages import record_message

        record_message(
            direction=direction,
            # source=签收身份：出站无平台重推问题，用通道家族+自动合成
            # msg_ref（UNIQUE 稳定不撞）；入站走各自入口的显式 source。
            source=f"chlog:{platform or 'internal'}",
            chat_id=conversation_id,
            text=text.strip(),
            sender_name=sender_name or "",
            sender_role="self" if direction == "out" else "human",
            platform=platform or "",
            chat_type=chat_type or "",
            meta_json=meta_json or "",
            format=(format or "").strip() or "text",
            attachments=attachments or None,
        )
    except Exception as e:
        logger.warning("Failed to log conversation: %s", e)


def read_conversation(
    *,
    platform: str | None = None,
    conversation_id: str | None = None,
    chat_type: str | None = None,
    direction: str | None = None,
    limit: int = 20,
    offset: int = 0,
    query: str = "",
    days: float = 0,
) -> list[dict]:
    """查询对话记录（2026-12-08 起为统一账本兼容委托——存储已归一
    messages.db，本函数保留调用点平滑面，清扫批次退役）。支持多维过滤：
    platform / conversation_id / chat_type / direction / query（LIKE 关键词
    检索，给了 query 即检索全部对话历史）/ days（最近 N 天窗口）。
    """
    from domain.messages import read_channel_history

    return read_channel_history(
        platform=platform,
        conversation_id=conversation_id,
        chat_type=chat_type,
        direction=direction,
        limit=limit,
        offset=offset,
        query=query,
        days=days,
    )


def read_recent_sent_from_db(limit: int = 5) -> str:
    """从统一账本读取最近发出的消息（替代 read_recent_sent MD 版本）。"""
    rows = read_conversation(direction="out", limit=limit)
    if not rows:
        return "（还没有发送过消息）"
    lines = []
    for r in rows:
        ts = r["created_at"]
        text = r["text"][:200]
        lines.append(f"{ts} | {text}")
    return "\n".join(lines)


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
