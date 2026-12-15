"""每实例独立消息库(messages.db)—去中心化消息总线的一部分。

设计参见 ``docs/architecture/decentralized-message-bus.md``。

核心原则:
- 每个实例一个独立 SQLite 文件 ``apps/<id>/data/messages.db``
- 不共享任何 DB 跨实例;跨实例同步仅靠同群 HTTP 广播(Phase 3 才上)
- 字段 sender_id 是平台视角(per-app open_id),永不跨实例输出
- 不维护"全局统一同一个人"映射(unified_contacts 那套伪需求)

本模块是全系统唯一对话账本（2026-12-08 zhp 拍板"一切过通道"：进=写通道账
签收+触发事件，出=写通道账）。曾经的 domain/conversations shim 与
lifecycle/conversation_log 双账本时代已退役——通道入口（ingress/voice_channel/
broadcast）调 record_inbound/record_outbound/record_message，出站旁路写口走
log_conversation，读面统一 read_channel_history（别名 read_conversation）。
"""
from __future__ import annotations

import logging
import json
import os
import sqlite3
import threading
import time
import uuid as _uuid
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# 路径解析:每实例一个 messages.db
# ─────────────────────────────────────────────────────────────────────────────

_INSTANCE_DATA_PATH_OVERRIDE: Optional[Path] = None  # 仅测试用


def _instance_data_dir(instance_id: str | None = None) -> Path:
    """返回当前(或指定)实例的 data 目录路径:apps/<id>/data/。

    当 ``instance_id`` 显式传入时,绕过 ContextVar 默认值——master 进程
    接收 peer 广播时用此写入目标实例库(避免错写到 master 默认实例)。
    """
    if instance_id is None and _INSTANCE_DATA_PATH_OVERRIDE is not None:
        return _INSTANCE_DATA_PATH_OVERRIDE
    if instance_id is not None:
        from infrastructure.config import get_instance_data_dir
        return get_instance_data_dir(instance_id)
    from infrastructure.config import get_instance_data_dir
    return get_instance_data_dir()


def messages_db_path(instance_id: str | None = None) -> Path:
    """当前(或指定)实例的 messages.db 路径(通常 ``apps/<id>/data/messages.db``)。"""
    return _instance_data_dir(instance_id) / "messages.db"


# ─────────────────────────────────────────────────────────────────────────────
# 时间戳 — followup/messages-utc-and-flow-doc 后统一用 kvm 本地时区,跟 clock.py 对齐
# ─────────────────────────────────────────────────────────────────────────────

def _now_iso() -> str:
    """本地 ISO8601(带毫秒),跟着 ``domain.lifecycle.clock`` 走。

    历史版本用 ``datetime.now(timezone.utc)`` 存 UTC,跟 conversation_log /
    events 表都用本地时区(+08:00)不一致——读各自表的人会混淆。
    followup/messages-utc-and-flow-doc(2026-06-23)统一到本地。

    本地时区由 ``domain.lifecycle.clock.LOCAL`` 提供,部署在 CST 机器上就是
    +08:00。带毫秒保留(per-call ordering 用)。

    保留模块内本地函数(而非直接调 clock.now_iso)的原因:本模块自己声明
    不依赖 ContextVar,跟 events 那种带 _instance_channel_var 的模块解耦。
    """
    from domain.lifecycle.clock import now_dt
    return now_dt().isoformat(timespec="milliseconds")


# ─────────────────────────────────────────────────────────────────────────────
# 通道 ID 语义（2026-12-08 从 lifecycle.conversation_log 搬家：通道约定归
# 通道库。通道身份由库自洽定义——输入侧落账定义通道，输出侧跟随）
# ─────────────────────────────────────────────────────────────────────────────

# 语音通道（2026-11-05 zhp 通道抽象定稿）：对话窗口=本通道 IM，与飞书/微信
# IM 通道同族。VOICE_LEGACY_CHANNEL=迁移期前的假通道（3.0 语音旧账）。
VOICE_LEGACY_CHANNEL = "voice_local_speaker"


def voice_channel_chat_id(sender_id: str = "zhp") -> str:
    """语音通道 chat_id 约定（与 /internal/voice/message 入口同构）。"""
    return f"customer:{sender_id}_voice"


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


def is_voice_window_channel(channel: str) -> bool:
    """判定通道是否属于语音窗家族（customer:*，2026-12-12 zhp：语音通道只和
    语音通道有关，会话不可能切到飞书去）。壳的语音窗口只渲染这一家族：
    主人的语音窗（customer:{X}_voice）与客户来电挂的既有窗口（customer:{cid}）
    都在内。语音会话挂载、语音行落账只认这一族——外部 IM 的会话 ID
    （飞书/微信的 oc_、ou_…）与内部群（app:group:*）各有各的房间。

    与 is_voice_channel 的分工：那个答「这条通道的话用嘴说吗」（只认
    _voice 后缀，投递路由用）；这个答「这条通道属于语音窗口吗」（范围）。"""
    return (channel or "").strip().startswith("customer:")


def is_local_window_channel(channel: str) -> bool:
    """判定通道是否是本机自己约定的窗口通道：语音窗家族（customer:*）或
    内部群（app:group:*）。本机的入站落账入口只收这两种——外部 IM 的会话 ID
    是别人家的房间号，不是本机通道（2026-12-12：飞书会话 ID 曾经入口被盖成
    voice 行，会话重启后跟着它挂到了飞书私聊上）。"""
    c = (channel or "").strip()
    return is_voice_window_channel(c) or is_app_group_channel(c)


def channel_chat_type(channel: str) -> str:
    """通道的会话类型是通道属性（单一来源=通道 ID 约定）：
    app:group:* → group，其余单聊窗口 → dm。"""
    return "group" if is_app_group_channel(channel) else "dm"


def channel_platform(channel: str) -> str:
    """落账平台名按通道派生：群通道记 app（群房视图按 platform=app 读），
    其余本机单聊窗口记 voice（与既有语音通道账本同族）。"""
    return "app" if is_app_group_channel(channel) else "voice"


# ─────────────────────────────────────────────────────────────────────────────
# Schema
# ─────────────────────────────────────────────────────────────────────────────

# 可重入锁：懒迁移钩子在 _ensure_schema 尾部会重入本函数（2026-12-08）
_SCHEMA_LOCK = threading.RLock()


def _connect(p):
    """打开 messages 库连接。busy_timeout 是连接级属性，必须每次 connect 都设。"""
    conn = sqlite3.connect(str(p))
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _ensure_schema(instance_id: str | None = None) -> None:
    """幂等创建 messages 表。

    单线程锁保证多实例并发 init 时只跑一次(thr-safe within-process)。
    跨进程多个实例各自 init 各自库,不会冲突。

    当 ``instance_id`` 传入时,对目标实例库建表——master 中转广播用。
    """
    p = messages_db_path(instance_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    with _SCHEMA_LOCK:
        conn = _connect(p)
        try:
            # 表本体先建（新库直带全列；旧库 IF NOT EXISTS 空操作）
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS messages (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts              TEXT NOT NULL,
                    direction       TEXT NOT NULL CHECK (direction IN ('in', 'out')),
                    source          TEXT NOT NULL,
                    chat_id         TEXT NOT NULL,
                    platform_sender TEXT NOT NULL DEFAULT '',
                    sender_name     TEXT NOT NULL DEFAULT '',
                    sender_role     TEXT NOT NULL DEFAULT '',
                    text            TEXT NOT NULL,
                    msg_ref         TEXT NOT NULL DEFAULT '',
                    platform        TEXT NOT NULL DEFAULT '',
                    chat_type       TEXT NOT NULL DEFAULT '',
                    meta_json       TEXT NOT NULL DEFAULT '',
                    format          TEXT NOT NULL DEFAULT '',
                    UNIQUE (source, msg_ref)
                );
            """)
            # 增列迁移：ALTER TABLE ADD COLUMN 没有 IF NOT EXISTS 原生支持，
            # 需要先 PRAGMA table_info 判断（仓库惯例，social/contacts 同款）
            cols = {r[1] for r in conn.execute("PRAGMA table_info(messages)").fetchall()}
            if "attachments_json" not in cols:
                conn.execute(
                    "ALTER TABLE messages ADD COLUMN attachments_json TEXT NOT NULL DEFAULT ''"
                )
            # 通道账本统一（2026-12-08 zhp 拍板：conversation_log 并入本表，
            # 一张账本=签收 UNIQUE(source,msg_ref) + 对话正文 + 渲染元数据）。
            # platform=通道家族（voice/feishu/wechat/app，由写入口显式传——
            # source 不是可靠平台字段：ingress 时序曾致微信行落 source='feishu'）；
            # chat_type=dm|group；meta_json=结构化渲染元数据（静默折叠回放等）；
            # format=作者契约格式（007 切片A：''=存量行、text/markdown）。
            for _col, _ddl in (
                ("platform", "ALTER TABLE messages ADD COLUMN platform TEXT NOT NULL DEFAULT ''"),
                ("chat_type", "ALTER TABLE messages ADD COLUMN chat_type TEXT NOT NULL DEFAULT ''"),
                ("meta_json", "ALTER TABLE messages ADD COLUMN meta_json TEXT NOT NULL DEFAULT ''"),
                ("format", "ALTER TABLE messages ADD COLUMN format TEXT NOT NULL DEFAULT ''"),
            ):
                if _col not in cols:
                    conn.execute(_ddl)
            conn.commit()
            # 索引必须在加列之后建：旧库的新列是 ALTER 补的，先建引用新列的
            # 索引会 no such column 炸掉整个 _ensure_schema（12-08 活库事故：
            # 重启后所有落账静默失败、迁移永不触发、壳输入不渲染）。
            # executescript 非事务性：炸点之前的语句已生效， schema 会停在
            # 半途——顺序即正确性。
            conn.executescript("""
                CREATE INDEX IF NOT EXISTS idx_messages_chat_ts
                    ON messages(chat_id, ts DESC);
                CREATE INDEX IF NOT EXISTS idx_messages_chat_id_ts
                    ON messages(chat_id, id DESC);
                CREATE INDEX IF NOT EXISTS idx_messages_sender_dir
                    ON messages(platform_sender, direction, id DESC);
                CREATE INDEX IF NOT EXISTS idx_messages_platform_chat_ts
                    ON messages(platform, chat_id, ts DESC);
                CREATE INDEX IF NOT EXISTS idx_messages_dir_ts
                    ON messages(direction, ts DESC);
            """)
            # 迁移记账表（conversation_log 回填的幂等 marker，migration.py 用）
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS _ledger_meta (
                    key   TEXT PRIMARY KEY,
                    value TEXT NOT NULL DEFAULT ''
                );
            """)
            conn.commit()
        finally:
            conn.close()
        # 旧对话账本懒回填（幂等，marker 命中即零开销；RLock 可重入）。
        # 挂在模块咽喉点：任何读写首触即补齐存量历史。
        try:
            from domain.messages.migration import maybe_migrate_conversation_log

            maybe_migrate_conversation_log(instance_id)
        except Exception:
            logger.debug("lazy conversation_log migration skipped", exc_info=True)


# ─────────────────────────────────────────────────────────────────────────────
# 读写 API(对外)
# ─────────────────────────────────────────────────────────────────────────────

def record_message(
    *,
    direction: str,
    source: str,
    chat_id: str,
    text: str,
    platform_sender: str = "",
    sender_name: str = "",
    sender_role: str = "other",
    msg_ref: str = "",
    instance_id: str | None = None,
    attachments: list | None = None,
    platform: str = "",
    chat_type: str = "",
    meta_json: str = "",
    format: str = "",
    ts: str = "",
) -> tuple[Optional[int], bool]:
    """写入一条消息，返回 (row_id, inserted)。

    幂等闸门：UNIQUE(source, msg_ref) 冲突时返回 (既有行id, False)；
    空消息返回 (None, False)；落库异常(锁/损坏)返回 (None, False)。
    inserted=True 表示新插入(调用方应继续投递事件)；False 表示重复或
    失败——row_id 区分: >0 重复(跳过投递), None 失败(调用方裁量)。

    通道账本列（2026-12-08 归一）：platform=通道家族（voice/feishu/wechat/
    app，由适配层显式传——source 不是可靠平台字段）；chat_type=dm|group；
    meta_json=结构化渲染元数据；format=作者契约格式（''=纯文本存量行）。
    ts=原账时间戳（迁移搬运唯一合法用途——历史行的时序是事实，盖迁移
    时刻=伪造历史；缺省空=当前时刻）。
    """
    if not chat_id or text is None or not str(text).strip():
        return None, False
    conn = None
    try:
        _ensure_schema(instance_id)
        p = messages_db_path(instance_id)
        if not msg_ref:
            msg_ref = f"local_{direction}_{int(time.time() * 1000)}_{(platform_sender or sender_name or 'x')[:8]}_{_uuid.uuid4().hex[:6]}"
        now = (ts or "").strip() or _now_iso()
        attachments_json = json.dumps(attachments, ensure_ascii=False) if attachments else ""

        conn = _connect(p)
        cursor = conn.execute(
            "INSERT OR IGNORE INTO messages "
            "(ts, direction, source, chat_id, platform_sender, sender_name, "
            " sender_role, text, msg_ref, attachments_json, platform, chat_type, meta_json, format) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (now, direction, source, chat_id, platform_sender, sender_name,
             sender_role, text, msg_ref, attachments_json,
             platform, chat_type, meta_json or "", (format or "").strip()),
        )
        conn.commit()
        if cursor.rowcount > 0:
            return cursor.lastrowid, True
        # 命中 UNIQUE 冲突 → 重复消息。既有行 id 一并返回(调用方可对账)
        row = conn.execute(
            "SELECT id FROM messages WHERE source=? AND msg_ref=?",
            (source, msg_ref),
        ).fetchone()
        return (row[0], False) if row else (None, False)
    except Exception as exc:
        logger.warning("record_message failed (chat=%s dir=%s): %s",
                       chat_id[:16], direction, exc)
        return None, False
    finally:
        if conn is not None:
            conn.close()

def record_inbound(
    *,
    chat_id: str,
    sender_id: str,
    sender_name: str = "",
    text: str,
    msg_id: str = "",
    source: str = "feishu",
    sender_kind: str = "human",
    attachments: list | None = None,
    platform: str = "",
    chat_type: str = "",
    meta_json: str = "",
    format: str = "",
) -> tuple[Optional[int], bool]:
    """记录入站消息。返回 (row_id, inserted)——inserted=False 且 row_id>0
    表示重复(平台重推/广播重放)，调用方应跳过后续事件投递；
    inserted=False 且 row_id=None 表示落库失败，调用方裁量(宁重复不丢失)。"""
    return record_message(
        direction="in",
        source=source,
        chat_id=chat_id,
        platform_sender=sender_id,
        sender_name=sender_name,
        sender_role=sender_kind,
        text=text,
        msg_ref=msg_id,
        attachments=attachments,
        platform=platform,
        chat_type=chat_type,
        meta_json=meta_json,
        format=format,
    )

def record_outbound(
    *,
    chat_id: str,
    self_display_name: str,
    self_instance_id: str,
    text: str,
    msg_id: str = "",
    source: str = "feishu",
    attachments: list | None = None,
    platform: str = "",
    chat_type: str = "",
    meta_json: str = "",
    format: str = "",
) -> tuple[Optional[int], bool]:
    """出站消息:实例自己发群/私聊消息成功后调。返回 (row_id, inserted)。

    self_instance_id 写入 platform_sender, self_display_name 写入 sender_name。
    """
    return record_message(
        direction="out",
        source=source,
        chat_id=chat_id,
        platform_sender=self_instance_id,
        sender_name=self_display_name,
        sender_role="self",
        text=text,
        msg_ref=msg_id,
        attachments=attachments,
        platform=platform,
        chat_type=chat_type,
        meta_json=meta_json,
        format=format,
    )


def record_broadcast_in(
    *,
    chat_id: str,
    from_display_name: str,
    from_instance_id: str,
    text: str,
    msg_ref: str,
    source_platform: str = "feishu",
    instance_id: str | None = None,
    chat_type: str = "group",
    meta_json: str = "",
    format: str = "",
) -> tuple[Optional[int], bool]:
    """接收广播:peer 实例 HTTP POST 过来后,本实例写一行 'in'。

    返回 (row_id, inserted)——inserted=False 且 row_id>0 表示重复广播
    (UNIQUE(source, msg_ref) 命中),调用方必须跳过事件投递,否则 emit 侧
    没有 UNIQUE 约束保护,同一 msg_ref 会投出多份事件。
    source 形如 'broadcast:<from_uuid>',与 (source, msg_ref) 配合做去重。
    sender_role='bot-broadcast' 让模型识别这是兄弟实例说的话。

    source_platform:这条消息原本是哪个平台发的(lark/wechat/dingtalk)——
    2026-12-08 账本归一起同时落 platform 列（不再只是信息保留）。
    instance_id:写入目标实例库。master 进程中转广播时必传——若 master 本身
                 不在 ContextVar 默认值匹配的目标实例上,会写到错误的实例库。
    """
    return record_message(
        direction="in",
        source=f"broadcast:{from_instance_id}",
        chat_id=chat_id,
        sender_name=from_display_name,
        text=text,
        msg_ref=msg_ref,
        platform_sender=from_instance_id,
        sender_role="bot-broadcast",
        instance_id=instance_id,
        platform=source_platform or "",
        chat_type=chat_type,
        meta_json=meta_json,
        format=format,
    )


def list_messages(chat_id: str, limit: int = 30) -> list[dict]:
    """读当前实例 messages.db 里某 chat 的最近消息(按 id DESC,再 reverse 成
    ts ASC)。返回的字典字段保留兼容旧 chat_messages API:

    - id, chat_id, msg_id (= msg_ref), sender_id (= platform_sender),
      sender_name, sender_kind (= sender_role), text, created_at (= ts)
    """
    if not chat_id:
        return []
    _ensure_schema()
    p = messages_db_path()
    conn = _connect(p)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT id, ts, direction, source, chat_id, platform_sender, "
            "       sender_name, sender_role, text, msg_ref, attachments_json "
            "FROM messages WHERE chat_id = ? ORDER BY id DESC LIMIT ?",
            (chat_id, limit),
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            # 兼容旧 API 的字段名(checkout chat_messages 那边的字段):
            # id/chat_id/text 已对齐;另映射几组别名供上层用
            d["msg_id"] = d["msg_ref"]
            d["sender_id"] = d["platform_sender"]
            d["sender_kind"] = d["sender_role"]
            d["created_at"] = d["ts"]
            # 多模态附件 ID 列表（JSON 字符串解析，空 = []）
            att_json = d.pop("attachments_json", "") or ""
            try:
                d["attachments"] = json.loads(att_json) if att_json else []
            except (ValueError, TypeError):
                d["attachments"] = []
            out.append(d)
        out.reverse()  # 时间正序
        return out
    except Exception as exc:
        logger.warning("list_messages failed (chat=%s): %s", chat_id[:16], exc)
        return []
    finally:
        conn.close()


def chat_members(chat_id: str, *, limit: int = 12) -> list[dict]:
    """群成员名册：在该群说话过的身份（platform_sender + 最近显示名 + 最近活跃）。

    用途: social_context 社群段细化（2026-12-01 zhp：群成员 ID/姓名可列，
    权威维护仍在「我的朋友」段）。按最近活跃倒序，cap limit。
    """
    _ensure_schema()
    conn = _connect(messages_db_path())
    try:
        rows = conn.execute(
            """
            SELECT platform_sender, MAX(sender_name), COUNT(*), MAX(ts)
            FROM messages
            WHERE chat_id=? AND platform_sender!=''
            GROUP BY platform_sender
            ORDER BY MAX(ts) DESC LIMIT ?
            """,
            (chat_id, limit),
        ).fetchall()
    except Exception as exc:
        logger.warning("chat_members failed (chat=%s): %s", chat_id[:16], exc)
        return []
    finally:
        conn.close()
    return [
        {"platform_sender": r[0], "sender_name": r[1] or "", "count": r[2], "last_ts": r[3] or ""}
        for r in rows
    ]


def activity_by_chat() -> dict[str, dict]:
    """每个窗口的活跃档案：{chat_id: {"count": 条数, "last_ts": 最后活跃}}。

    用途: social_context 渲染「死口子不展示」——归档里零流量窗口（从未有过
    一条消息）不注入，免得模型对着没用过的口子回话（1201 实证：两个从未
    用过的窗口在注入里冒充门牌）。一次 GROUP BY 全量，毫秒级。
    """
    _ensure_schema()
    conn = _connect(messages_db_path())
    try:
        rows = conn.execute(
            "SELECT chat_id, COUNT(*), MAX(ts) FROM messages GROUP BY chat_id"
        ).fetchall()
    except Exception as exc:
        logger.warning("activity_by_chat failed: %s", exc)
        return {}
    finally:
        conn.close()
    return {r[0]: {"count": r[1], "last_ts": r[2] or ""} for r in rows if r[0]}


def last_inbound_per_sender(senders: list[str]) -> dict[str, dict]:
    """批量查询每个 platform_sender 的最后一条入站消息。

    用途: ContactsTab 展示"这人最近说了啥"——靠最近一条入站消息的内容、时间、
    所在 chat 类型(dm/group) 来辨识联系人。

    实现走单次 self-join (一次 SQL 取 N 个 sender 的 last inbound):
      SELECT m.* FROM messages m JOIN (
        SELECT platform_sender, MAX(id) AS max_id FROM messages
        WHERE direction='in' AND platform_sender IN (?,?,...) GROUP BY platform_sender
      ) latest ON m.id = latest.max_id
    走 idx_messages_sender_dir(platform_sender, direction, id DESC), 毫秒级。

    Args:
        senders: 一批 platform_id (feishu: ou_xxx / on_xxx)。空列表直接返回 {}。

    Returns:
        {platform_id: {id, ts, text, sender_name, chat_id, chat_kind}}.
        chat_kind 从 chats 档案表读真值（group/dm）；无档案为空串（中性）。
        没有 inbound 消息的 sender 不出现在返回 dict 中。
    """
    senders = [s for s in senders if s]
    if not senders:
        return {}
    _ensure_schema()
    p = messages_db_path()
    conn = _connect(p)
    conn.row_factory = sqlite3.Row
    try:
        placeholders = ",".join("?" * len(senders))
        rows = conn.execute(
            f"""
            SELECT m.id, m.ts, m.text, m.sender_name, m.chat_id, m.platform_sender
            FROM messages m JOIN (
                SELECT platform_sender, MAX(id) AS max_id
                FROM messages
                WHERE direction='in' AND platform_sender IN ({placeholders})
                GROUP BY platform_sender
            ) latest ON m.id = latest.max_id
            """,
            senders,
        ).fetchall()
    except Exception:
        return {}
    finally:
        conn.close()

    def _chat_kind(chat_id: str) -> str:
        """窗口类型：只从 chats 档案表读真值，永不从 ID 前缀猜。

        历史教训：oc_→group 的前缀推断把所有私聊窗口误标成群
        （私聊 chat_id 也是 oc_ 开头）——模型据此建立了错误的世界模型。
        无档案 → 空串（中性），调用方按"会话"展示。
        """
        try:
            from domain.contacts import lookup_chat
            ch = lookup_chat(chat_id)
            if ch:
                return ch.get("type") or ""
        except Exception:
            pass
        return ""

    result: dict[str, dict] = {}
    for r in rows:
        pid = r["platform_sender"]
        chat_id = r["chat_id"] or ""
        result[pid] = {
            "id": r["id"],
            "ts": r["ts"],
            "text": r["text"] or "",
            "sender_name": r["sender_name"] or "",
            "chat_id": chat_id,
            "chat_kind": _chat_kind(chat_id),
        }
    return result


def read_channel_history(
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
    """统一通道账本的读投影（conversation_log.read_conversation 的语义承接）。

    多维过滤：platform / conversation_id（=chat_id）/ chat_type / direction /
    query（text LIKE 关键词检索）/ days（最近 N 天窗口）。ORDER BY ts DESC
    LIMIT/OFFSET——调用方自行反转成时间正序。

    Returns:
        [{id, platform, conversation_id, chat_type, direction, text,
          sender_name, created_at, meta, attachments_json, format, ...}, ...]
        （conversation_id/created_at 为 chat_id/ts 的兼容别名；meta 为
         meta_json 的 JSON 解析结果，空=无）
    """
    try:
        from domain.messages.migration import maybe_migrate_conversation_log

        maybe_migrate_conversation_log()
    except Exception:
        logger.debug("conversation_log lazy migration check failed", exc_info=True)
    try:
        _ensure_schema()
        where: list[str] = []
        params: list = []
        if platform:
            where.append("platform=?")
            params.append(platform)
        if conversation_id:
            where.append("chat_id=?")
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
            from datetime import timedelta

            from domain.lifecycle.clock import now_dt

            cutoff = (now_dt() - timedelta(days=float(days))).isoformat(timespec="seconds")
            where.append("ts >= ?")
            params.append(cutoff)

        sql = "SELECT * FROM messages"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY ts DESC LIMIT ? OFFSET ?"
        params.extend([str(limit), str(offset)])

        conn = _connect(messages_db_path())
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(sql, params).fetchall()
        finally:
            conn.close()
        out = []
        for r in rows:
            d = dict(r)
            # conversation_log 时代的字段别名（≈25 个调用点与 ≈20 个测试的
            # 兼容面；批C 清扫后由直连读口消费原生字段）
            d["conversation_id"] = d.get("chat_id", "")
            d["created_at"] = d.get("ts", "")
            mj = d.pop("meta_json", "") or ""
            try:
                d["meta"] = json.loads(mj) if mj else {}
            except Exception:
                d["meta"] = {}
            out.append(d)
        return out
    except Exception as e:
        logger.warning("read_channel_history failed: %s", e)
        return []


# ── 对话正账薄 API（2026-12-08 批B 模块归位：自 lifecycle.conversation_log
#    迁入正家。调用方（≈20 处）直连本模块，不再经旧模块中转）──────────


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
    """写入一条对话记录（出站/旁路写口的薄写口——入站统一走各自通道入口）。

    source=签收身份：出站无平台重推问题，用 ``chlog:<platform>`` 家族+自动
    合成 msg_ref（UNIQUE 稳定不撞）；入站走各自入口的显式 source。
    """
    record_message(
        direction=direction,
        source=f"chlog:{platform or 'internal'}",
        chat_id=conversation_id,
        text=(text or "").strip(),
        sender_name=sender_name or "",
        sender_role="self" if direction == "out" else "human",
        platform=platform or "",
        chat_type=chat_type or "",
        meta_json=meta_json or "",
        format=(format or "").strip() or "text",
        attachments=attachments or None,
    )


# 读投影别名：签名与语义同 read_channel_history（conversation_id/created_at
# 键名同构）。保留旧名 = ≈20 个调用点的直连面，批C 视存量决定是否归一。
read_conversation = read_channel_history


def read_recent_sent_from_db(limit: int = 5) -> str:
    """从统一账本读取最近发出的消息（替代 read_recent_sent MD 版本）。"""
    rows = read_channel_history(direction="out", limit=limit)
    if not rows:
        return "（还没有发送过消息）"
    lines = []
    for r in rows:
        ts = r["created_at"]
        text = r["text"][:200]
        lines.append(f"{ts} | {text}")
    return "\n".join(lines)


def list_plain_text(chat_id: str, limit: int = 30) -> str:
    """格式化成 chat_stream 段渲染需要的纯文本。

    形如::

        张三: hello
        zero: hi

    出站消息用 self 行;广播消息直接显示 from_display_name。
    """
    msgs = list_messages(chat_id, limit=limit)
    lines = []
    for m in msgs:
        role = m.get("sender_role", "")
        name = m.get("sender_name") or "?"
        text = (m.get("text") or "").strip()
        if not text:
            continue
        # 出站消息(sender_role='self')用前缀米以便区分,但仍然显示 display_name
        # 让人/模型理解"这是 zero/alpha 说的"
        prefix = "" if role != "self" else ""  # 暂不加 prefix,保持自然对话流
        line = f"{prefix}{name}：{text}"
        # 多模态附件：每条若有 attachments 列表，行末附 [附件 xxx] 提示——
        # 让 chat_stream 段给模型看到"这里有图，需要用 sense_image 查看"
        atts = m.get("attachments") or []
        if atts:
            # 附件两种形态并存（2026-12-08 账本统一）：business 写 id 串、
            # 通道写 {path,name,kind} 字典——渲染取对双方都有意义的名字
            def _att_label(a):
                if isinstance(a, dict):
                    return str(a.get("name") or a.get("path") or "附件")
                return str(a)

            att_hint = ", ".join(f"[附件 {_att_label(a)}]" for a in atts)
            line += f" {att_hint}"
        lines.append(line)
    return "\n".join(lines)


__all__ = [
    "messages_db_path",
    "_ensure_schema",
    "record_message",
    "record_inbound",
    "record_outbound",
    "record_broadcast_in",
    "read_channel_history",
    "read_conversation",
    "log_conversation",
    "read_recent_sent_from_db",
    "list_messages",
    "list_plain_text",
    "last_inbound_per_sender",
    "voice_channel_chat_id",
    "is_app_group_channel",
    "group_channel_id",
    "group_id_from_channel",
    "is_voice_channel",
    "is_voice_window_channel",
    "is_local_window_channel",
    "channel_chat_type",
    "channel_platform",
]

