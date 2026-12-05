"""对话日志 — 平台无关的 SQLite 双向记录。

记录人类消息（in）和模型回复（out），支持飞书/微信/实例间对话等平台。
sense_conversation 工具从此表查询数据。
"""

from __future__ import annotations

import logging
from datetime import timedelta
import json
import sqlite3

from infrastructure.config import get_instance_state_db_path
from domain.lifecycle import clock

logger = logging.getLogger(__name__)

_MAX_ENTRIES_PER_CONVERSATION = 200

# 语音通道（2026-11-05 zhp 通道抽象定稿）：对话窗口=本通道 IM，与飞书/微信
# IM 通道同族。通道身份由库自洽定义——输入侧落库定义通道，输出侧跟随，
# 不依赖跨进程上下文传递（worker 里 ContextVar 缺失曾致回复回落假通道）。
VOICE_LEGACY_CHANNEL = "voice_local_speaker"


def voice_channel_chat_id(sender_id: str = "zhp") -> str:
    """语音通道 chat_id 约定（与 /internal/voice/message 入口同构）。"""
    return f"customer:{sender_id}_voice"


# 群聊通道约定（2026-11-06 zhp：群=通道，复刻单聊通道逻辑）。
# 格式 app:group:<gid>，gid 与 data/groups.json 注册表对账。
APP_GROUP_CHANNEL_PREFIX = "app:group:"


def is_app_group_channel(channel: str) -> bool:
    return (channel or "").strip().startswith(APP_GROUP_CHANNEL_PREFIX)


def group_channel_id(gid: str) -> str:
    return f"{APP_GROUP_CHANNEL_PREFIX}{(gid or '').strip()}"


def group_id_from_channel(channel: str) -> str:
    if not is_app_group_channel(channel):
        return ""
    return (channel or "").strip()[len(APP_GROUP_CHANNEL_PREFIX):]


def is_voice_channel(channel: str) -> bool:
    """判定通道是否语音（单聊）通道（2026-11-05 zhp 通道抽象定稿：channel=
    通道 ID，投递类型是通道的属性、由通道 ID 约定承载，不再有 voice:speaker
    这类把类型塞进通道名的伪通道）。兼容期同时认旧 voice: 前缀。
    群通道（app:group:*）是另一族，走 is_app_group_channel——语义正交。"""
    c = (channel or "").strip()
    if c.startswith("voice:"):
        return True
    return c.startswith("customer:") and c.endswith("_voice")


def channel_chat_type(channel: str) -> str:
    """通道的会话类型是通道属性（单一来源=通道 ID 约定）：
    app:group:* → group，其余单聊窗口 → dm。"""
    return "group" if is_app_group_channel(channel) else "dm"


def channel_platform(channel: str) -> str:
    """落账平台名按通道派生：群通道记 app（群房视图按 platform=app 读），
    其余本机单聊窗口记 voice（与既有语音通道账本同族）。"""
    return "app" if is_app_group_channel(channel) else "voice"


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
) -> bool:
    """语音通道入站统一账务入口（2026-11-05 zhp 通道抽象：入口必须唯一，
    落账不随调用方分叉）。一件管三本账：
      1. 窗口档案自动注册（任意通道触发 agent 即自动注册——联系人与通道
         解耦，与飞书 ingress 同构）；
      2. messages 表（通道消息账本，record_inbound，含平台级去重）；
      3. conversation_log（in 定义通道，输出侧 resolve 跟随）。
    自带实例上下文，调用方无需设置。事件发射（message / perception_signal）
    留在各自调用方——事件语义允许按入口分，落账不允许。

    Returns:
        True=新消息（或落账失败——宁重复不丢失，事件照发）；False=平台级
        重复（重放/双投，拦截事件）。
    """
    if not instance_id or not (text or "").strip():
        return False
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
        import uuid

        from domain.messages import record_inbound
        from domain.contacts import upsert_chat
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
            # 注意 group_id_from_channel 是本模块函数——曾误写成从
            # domain.app_groups 导入（不存在），ImportError 被吞=窗口名漂移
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
            _row, inserted = record_inbound(
                chat_id=chat,
                sender_id=sender_id,
                sender_name=display_name,
                text=text,
                msg_id=f"cust-{uuid.uuid4().hex[:12]}",
                source="customer",
                sender_kind="human",
                attachments=attachments or None,
            )
            if not inserted and _row is not None:
                # 明确的平台重复（重放）→ 拦截；row_id=None 是落库异常
                # （如沙箱无 DB）→ 宁重复不丢失，照常放行
                return False
            log_conversation(
                platform=platform,
                conversation_id=chat,
                chat_type=ctype,
                direction="in",
                # 全文入库（007 切片A FR-019）：写入侧不再截 2000——模型回看
                # 的裁剪移到读取侧（scheduler._fetch_stream_msgs 只对 voice/app
                # 行截），显示投影拿到的也是全文。
                text=text,
                sender_name=display_name,
                meta_json=meta_json,
                attachments=attachments or None,
                format=format or "text",
            )
            return True
        finally:
            reset_current_instance_id(token)
    except Exception:
        # 整个账务失败（如沙箱无 DB）不拦截事件——宁重复不丢失
        logger.debug("record_voice_inbound failed (non-blocking)", exc_info=True)
        return False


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
    类型，不直接操作事件系统；通道负责三本账落账 + 按 media 选事件形态
    并透传参数——语义/模版决策归下游，模块间低耦合。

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
        {"inserted": bool, "event_id": int, "lane": str|None}——inserted=False
        为重复消息（或落账失败），调用方不应下发 event_sent。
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
    inserted = record_voice_inbound(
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
        return {"inserted": True, "event_id": 0, "no_event": True}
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
                    # 注入侧 {recent_context} 按 platform 读通道历史
                    # （heartbeat._window_context_block → read_window_context）
                    "platform": "voice",
                }
                if extra_payload:
                    voice_extra.update(extra_payload)
                event_id = emit_segment_to_instance(
                    instance_id, text, "", None, extra_payload=voice_extra,
                    lane=lane,
                ) or 0
                return {"inserted": True, "event_id": event_id,
                        "lane": lane.value if lane is not None else None}
            payload.update({
                "text": text_out,
                "media": "image" if any(a.get("kind") == "image" for a in atts) else "text",
                "customer_message": True,
                # 注入侧 {recent_context} 按 platform 读通道历史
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
            return {"inserted": True, "event_id": event_id}
        finally:
            reset_instance_context(evt_token)
            if db_token is not None:
                try:
                    reset_current_instance_id(db_token)
                except Exception:
                    pass
    except Exception:
        logger.warning("submit_voice_channel_message emit failed", exc_info=True)
        return {"inserted": True, "event_id": 0}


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


def _ensure_table() -> sqlite3.Connection:
    """获取 state.db 连接并确保 conversation_log 表存在。"""
    db_path = get_instance_state_db_path()
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    # durability: WAL + FULL synchronous 防 WAL 半写损坏（state.db 是 corruption 高发库）。
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS conversation_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            platform TEXT NOT NULL DEFAULT 'feishu',
            conversation_id TEXT NOT NULL,
            chat_type TEXT NOT NULL DEFAULT 'dm',
            direction TEXT NOT NULL,
            text TEXT NOT NULL,
            sender_name TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            meta_json TEXT NOT NULL DEFAULT '',
            attachments_json TEXT NOT NULL DEFAULT '[]',
            format TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_conv_lookup
            ON conversation_log(platform, conversation_id, created_at);
        CREATE INDEX IF NOT EXISTS idx_conv_direction
            ON conversation_log(direction, created_at);
    """)
    # 结构化 meta 列（2026-11-07 静默唤醒折叠渲染的回放：老库已存在时补列，
    # ALTER 无 IF NOT EXISTS，PRAGMA 判断——messages.attachments_json 同款先例）
    cols = {r[1] for r in conn.execute("PRAGMA table_info(conversation_log)").fetchall()}
    if "meta_json" not in cols:
        conn.execute("ALTER TABLE conversation_log ADD COLUMN meta_json TEXT NOT NULL DEFAULT ''")
    if "attachments_json" not in cols:
        # 附件账本（2026-11-10 zhp：聊天窗口图片/文档/视频渲染——发送侧群广播
        # 带附件登记、读取侧端点带出，前端气泡渲染消费）
        conn.execute("ALTER TABLE conversation_log ADD COLUMN attachments_json TEXT NOT NULL DEFAULT '[]'")
    if "format" not in cols:
        # 消息格式列（007 切片A，2026-12-05）：''=存量行（显示按纯文本、键
        # 省略，FR-017 存量不变样）；text/markdown=作者契约格式。只加列不
        # 回填——存量内容没有可靠依据判断作者意图。
        conn.execute("ALTER TABLE conversation_log ADD COLUMN format TEXT NOT NULL DEFAULT ''")
    conn.commit()
    return conn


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
    """写入一条对话记录。

    Args:
        platform: 'lark' | 'wechat' | 'internal'
        conversation_id: 平台内唯一 ID（飞书 oc_xxx、微信 wx_xxx）
        chat_type: 'dm' | 'group' | 'inter_instance'
        direction: 'in' | 'out'
        text: 消息文本（007 切片A 起存全文，FR-019；读取侧按平台裁剪）
        sender_name: 发送者名称（人类消息时有效）
        meta_json: 结构化附加元数据（JSON 字符串，如静默唤醒折叠渲染的
                   silent_meta——回放渲染与实时下行同构，2026-11-07）
        attachments: 附件清单（2026-11-10 附件账本）
        format: 作者契约格式（007 切片A：'text' | 'markdown'；显示投影按
                data-model §3 键省略规则消费）
    """
    # 毫秒精度（2026-11-18 zhp：对话流要毫秒时间戳）——只本表用 ms，不动
    # 全局 now_iso（事件 ID/去重/比较面仍秒级，避免字符串形态外溢）。
    # ISO 混精度串跨秒排序不受影响；同秒内 ms 串字典序靠后=时序仍正确。
    now = clock.now_dt().isoformat(timespec="milliseconds")
    try:
        conn = _ensure_table()
        conn.execute(
            "INSERT INTO conversation_log (platform, conversation_id, chat_type, direction, text, sender_name, created_at, meta_json, attachments_json, format) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (platform, conversation_id, chat_type, direction, text.strip(), sender_name, now,
             meta_json or "", json.dumps(attachments or [], ensure_ascii=False),
             (format or "").strip() or "text"),
        )
        conn.commit()
    except Exception as e:
        logger.warning("Failed to log conversation: %s", e)
    finally:
        try:
            conn.close()
        except Exception:
            pass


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
    """查询对话记录，支持多维度过滤。

    Args:
        platform: 平台过滤，不传则不过滤
        conversation_id: 对话对象过滤
        chat_type: 'dm' | 'group' 过滤
        direction: 'in' | 'out' 过滤
        limit: 返回条数
        offset: 偏移（翻页用）
        query: 关键词检索（text 子串 LIKE）——给了 query 就是在检索全部
          对话历史（2026-11-11 zhp"翻了对话记录没找到"：此前只能翻页，
          找旧沟通无从下手）
        days: 只看最近 N 天（0=不限；配合 query 圈检索范围）

    Returns:
        [{id, platform, conversation_id, chat_type, direction, text, sender_name, created_at}, ...]
    """
    try:
        conn = _ensure_table()
        where: list[str] = []
        params: list[str] = []

        if platform:
            where.append("platform=?")
            params.append(platform)
        if conversation_id:
            where.append("conversation_id=?")
            params.append(conversation_id)
        if chat_type:
            where.append("chat_type=?")
            params.append(chat_type)
        if direction:
            where.append("direction=?")
            params.append(direction)
        if query.strip():
            where.append("text LIKE ?")
            params.append(f"%{query.strip()}%")
        if days and days > 0:
            cutoff = (clock.now_dt() - timedelta(days=float(days))).isoformat(timespec="seconds")
            where.append("created_at >= ?")
            params.append(cutoff)

        sql = "SELECT * FROM conversation_log"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC LIMIT ? OFFSET ?"
        params.extend([str(limit), str(offset)])

        rows = conn.execute(sql, params).fetchall()
        conn.close()
        out = []
        for r in rows:
            d = dict(r)
            # 结构化 meta（JSON 解析，空 = 无；静默唤醒回放渲染用 2026-11-07）
            mj = d.pop("meta_json", "") or ""
            try:
                d["meta"] = json.loads(mj) if mj else {}
            except Exception:
                d["meta"] = {}
            out.append(d)
        return out
    except Exception as e:
        logger.warning("Failed to read conversation log: %s", e)
        return []


def read_recent_sent_from_db(limit: int = 5) -> str:
    """从 conversation_log 读取最近发出的消息（替代 read_recent_sent MD 版本）。"""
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


def read_window_context(
    *,
    conversation_id: str,
    platform: str = "lark",
    exclude_text: str = "",
    limit: int = 10,
    self_name: str = "我",
    platform_default: str = "feishu",
) -> str:
    """渲染同窗口最近对话，供 mid-session 事件注入附带（指代消解用）。

    背景（9/18 zhp 提议）：多线程对话时，mid-session 注入的新消息事件只有
    当前消息原文，模型看不到同窗口上文，单字回复（"要"/"先重启think吧"）
    容易被误读为另一话题的审批确认（9/18 10:56 群消息"要"被 11:21 误读）。

    Args:
        conversation_id: 同窗口 ID（oc_xxx）
        platform: 平台，空串回退 feishu（写入侧 ingress pf=feishu）
        exclude_text: 当前正在注入的消息文本（拉取侧已 log，需排除防重复）
        limit: 附带条数（2026-11-30 从 5 加宽到 10：连发指令串不能掉出窗口）
        self_name: direction=out 时的显示名
    Returns:
        渲染好的多行文本；无记录返回 ""（调用方判空不拼接）
    """
    rows = read_conversation(platform=platform or platform_default, conversation_id=conversation_id, limit=limit + 2)
    if not rows:
        return ""
    # 倒序 → 跳过当前消息（首个精确同文项，不限位置——拉取侧 log 与注入之间
    # 可能已插入本实例的 out 记录）→ 截 limit 条 → 反转回正序
    filtered: list[dict] = []
    skipped = False
    for r in rows:
        if (
            exclude_text
            and not skipped
            and r["text"].strip() == exclude_text.strip()
        ):
            skipped = True
            continue
        filtered.append(r)
        if len(filtered) >= limit:
            break
    if not filtered:
        return ""
    filtered.reverse()
    lines = []
    for r in filtered:
        ts = r["created_at"]
        stamp = ts[5:16].replace("T", " ") if len(ts) >= 16 else ts  # MM-DD HH:MM，跨天不误导
        who = self_name if r["direction"] == "out" else (r["sender_name"] or "对方")
        # 2026-11-30 事故：100 字截断把「这个窗口你在这个窗口跟」拦腰斩断，
        # 指代类指令全靠句尾；200 字 + 10 条（5×100 → 10×200）覆盖连发指令串
        text = r["text"][:200]
        lines.append(f"[{stamp}] {who}：{text}")
    return "\n".join(lines)
