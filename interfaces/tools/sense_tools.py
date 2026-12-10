"""感官工具集 (Senses) — Agent 主动感知世界与自我。

工具分类：
  状态感知：
    - sense_time: 当前时间与时段（清晨/午后/深夜），含作息建议
    - sense_wake_reason: 为什么醒了（RAS 信号过滤结果）

  事件感知：
    - sense_event_queue: 查看待处理事件摘要（只读不消费）
    - sense_event_detail: 查看单个事件完整明细（查看后标记已消费）

  自我感知：
    - sense_self: 意识残留 + 最近 session 摘要
    - sense_rules: 当前长期行为规则
    - sense_context: 交接上下文
    - sense_lessons: 经验教训

  记忆感知：
    - sense_memory: 长期记忆（关于他/日记/草稿本）
    - recall_memory: 语义搜索历史经历
    - sense_entity: 按实体名查找关联记忆

  工作感知：
    - sense_work: 工作看板
    - sense_goals: 目标列表
    - sense_daily: 每日计划（含定时事件）
    - sense_plans: 长期计划与里程碑
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime
from typing import Any, Dict, List

from domain.memory.memory.consciousness.runtime import (
    read_recent_diary,
    read_about_him,
    read_scratchpad,
    read_goals,
    read_daily,
    read_rules,
    read_plans,
    read_context,
    read_lessons,
    read_insights,
)

from interfaces.tools.registry import registry

logger = logging.getLogger(__name__)


def _j(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


# 事件类型的处理指导
_EVENT_HINTS = {
    "message": {
        "label": "📩 新消息",
        "description": "对方发来了消息",
        "action_hint": "可以用 send_message 回复，或者继续当前任务稍后回复",
    },
    "initiative": {
        "label": "⚡ 主动探索",
        "description": "空闲了一段时间，主动寻找任务或探索新方向",
        "action_hint": "查看任务列表，挑一件想做的事推进",
    },
    "timer": {
        "label": "⏰ 定时器",
        "description": "我设置的闹钟到了",
        "action_hint": "处理定时任务，或稍后处理",
    },
    "task_reminder": {
        "label": "📋 任务提醒",
        "description": "有任务需要关注",
        "action_hint": "检查 sense_work 看具体任务，或继续当前任务",
    },
}


def _peek_pending_summary(limit: int = 5) -> Dict[str, Any]:
    """偷看待处理事件队列（不消费），返回简短清单。

    清单只包含：event_id, kind, display_name, priority, at。
    不返回 payload 内容/preview——查看明细+消费请用 sense_event_detail(event_id)。
    """
    try:
        from domain.lifecycle.events import pop_due_events
        from domain.lifecycle.event_registry import get_event_type

        # pop_due_events 名字误导，实际只读不消费
        events = pop_due_events(limit=20)

        if not events:
            return {"count": 0, "events": []}

        total = len(events)
        sliced = events[:limit]
        result_events = []

        for ev in sliced:
            kind = ev.get("kind", "")
            type_def = get_event_type(kind)
            display_name = type_def.display_name if type_def else kind
            priority = type_def.priority if type_def else 5

            entry = {
                "event_id": ev.get("event_id"),
                "kind": kind,
                "display_name": display_name,
                "priority": priority,
                "at": ev.get("created_at") or ev.get("at", ""),
            }
            payload = ev.get("payload", {}) if isinstance(ev.get("payload"), dict) else {}
            merged_count = payload.get("_merged_count", 1)
            if merged_count > 1:
                entry["merged_count"] = merged_count
            result_events.append(entry)

        out = {
            "count": total,
            "events": result_events,
            "hint": "用 sense_event_detail(event_id) 查看明细并消费该事件。",
        }
        if total > limit:
            out["truncated"] = total - limit
        return out
    except Exception as exc:
        logger.debug("peek pending summary failed: %s", exc)
        return {"count": 0, "events": []}


# ──────────────────────────────── sense_event_queue / sense_event_detail ────────────────────────────────

def _handle_sense_event_queue(args: Dict[str, Any], **_) -> str:
    """查看事件队列摘要（不消费）。"""
    limit = int(args.get("limit") or 5)
    return _j(_peek_pending_summary(limit=limit))


registry.register(
    name="sense_event_queue",
    toolset="senses",
    schema={
        "name": "sense_event_queue",
        "description": "查看待处理事件队列摘要（不消费）。多事件时只显示名称+描述，单事件时附带 preview。要看具体内容请调用 sense_event_detail。",
        "parameters": {
            "type": "object",
            "properties": {"limit": {"type": "integer", "description": "最多返回多少条，默认5"}},
        },
    },
    handler=_handle_sense_event_queue,
    check_fn=lambda: True,
    emoji="📋",
    # 2026-09-10 恢复可见：mid-session 注入的非 message 事件只给 ID+类型，
    # 提示语明确引导「用 sense_event_detail 查看详情」——工具必须可见，
    # 否则模型被指到一个清单里不存在的工具（zero/alpha 8/24 起实证困惑）。
    schema_visible=True,
)


def _handle_sense_event_detail(args: Dict[str, Any], **kwargs) -> str:
    """查看事件完整明细，查看后标记为已消费。

    支持两种调用形态：
    - 单事件（向后兼容）：event_id=123
    - 批量（2026-09-10）：event_ids=[123, 125, 130] —— 多事件积压时一次调用
      全部取出。拼接格式与 mid-session 多事件注入对齐：每事件一个带
      「事件 #id」分隔头的独立块，按优先级降序（高优先级在前），
      模型逐块阅读不混淆归属。上限 10 个/次，超出提示分批——
      防单次 tool result 把上下文挤爆（事件 payload 可能很大）。

    这是事件系统的唯一生产消费入口：
    - 调用后该事件从队列中移除（consumed_at + consumed_by_session_id 被写入 DB）
    - session_id 从 kwargs 中获取（由 dispatch 层传入），用于日历聚合展示
    - 返回事件的完整 payload，供模型决策如何响应
    """
    # ── 参数解析：单 / 批量两种形态 ──
    raw_ids: list = []
    if args.get("event_ids") is not None:
        raw = args.get("event_ids")
        if not isinstance(raw, list):
            return _j({"error": "event_ids 必须是整数数组，如 [123, 125]。"})
        raw_ids = raw
    elif args.get("event_id") is not None:
        raw_ids = [args.get("event_id")]
    else:
        return _j({"error": "缺少 event_id / event_ids。先调用 sense_event_queue 获取列表。"})

    event_ids: list[int] = []
    for v in raw_ids:
        try:
            event_ids.append(int(v))
        except (TypeError, ValueError):
            return _j({"error": f"event_id 必须是整数，收到 {v!r}"})
    if len(event_ids) > 10:
        return _j({
            "error": f"一次最多批量查看 10 个事件（收到 {len(event_ids)} 个）。请分批调用。",
            "hint": "可先按 sense_event_queue 返回的优先级排序，高优先级先看。",
        })
    if len(set(event_ids)) != len(event_ids):
        event_ids = list(dict.fromkeys(event_ids))  # 去重保序

    try:
        from domain.lifecycle.events import pop_due_events, consume_event, list_recent_events
        from domain.lifecycle.event_registry import get_event_type

        due_events = pop_due_events(limit=100)
        recent = list_recent_events(hours=2, include_consumed=True, limit=200)

        blocks: list[str] = []      # 拼接文本块（多事件时）
        consumed_ids: list[int] = []
        missing: list[dict] = []
        # 优先级排序：先解出全部事件再排（高 priority 在前，无定义的按 id 升序垫底）
        resolved: list[tuple[int, dict, bool]] = []  # (priority, match, already_consumed)
        for eid in event_ids:
            match = next((ev for ev in due_events if ev.get("event_id") == eid), None)
            already = False
            if not match:
                match = next((ev for ev in recent if ev.get("event_id") == eid), None)
                if not match:
                    missing.append({"event_id": eid, "error": "不存在或已超过 2 小时窗口（事件清理）"})
                    continue
                already = bool(match.get("consumed_at"))
            tdef = get_event_type(match.get("kind", ""))
            prio = tdef.priority if tdef else -1
            resolved.append((prio, match, already))
        resolved.sort(key=lambda x: (-x[0], x[1].get("event_id", 0)))

        for prio, match, already_consumed in resolved:
            eid = match.get("event_id")
            kind = match.get("kind", "")
            type_def = get_event_type(kind)
            payload = match.get("payload", {})

            if not already_consumed:
                try:
                    consume_event(eid, session_id=kwargs.get("session_id"))
                    consumed_ids.append(eid)
                except Exception:
                    pass

            detail = {
                "event_id": eid,
                "kind": kind,
                "display_name": type_def.display_name if type_def else kind,
                "description": type_def.description if type_def else "",
                "priority": type_def.priority if type_def else 5,
                "payload": payload,
                "created_at": match.get("created_at", ""),
                "fire_at": match.get("fire_at"),
                "consumed": True,
                "auto_consumed_before_session": already_consumed,
                "wake_prompt": type_def.prompt_template if type_def else "",
            }
            # 提示层随消费下发（2026-12-03 zhp 双通道拍板：消费查看与事件触发
            # 是同一语义——多事件合批时各事件的提示在此刻给）。渲染失败不阻断
            # 消费；批量形态下 note 随 detail JSON 进各自事件块。
            try:
                from domain.lifecycle.heartbeat import render_event_note
                _ev_note = render_event_note(
                    kind, [match], session_id=kwargs.get("session_id"))
            except Exception:
                _ev_note = ""
            if _ev_note:
                detail["note"] = _ev_note
            if len(resolved) == 1 and not missing:
                return _j(detail)  # 单事件：旧 JSON 结构原样返回（零破坏），早退
            # 拼接块：分隔头 + 明细 JSON，与 mid-session 多事件注入格式对齐
            blocks.append(
                f"──── 事件 #{eid} · {detail['display_name']}（priority={detail['priority']}）────\n"
                + _j(detail)
            )

        # ── 返回形态（单事件已在循环内早退，这里必然是批量）──
        parts: list[str] = []
        if blocks:
            parts.append("\n\n".join(blocks))
        if consumed_ids:
            parts.append(f"[已消费] 本次新消费 {len(consumed_ids)} 个事件: {sorted(consumed_ids)}")
        else:
            parts.append("[已消费] 本次无新消费（事件此前已消费或查找失败）")
        if missing:
            parts.append("[未找到]\n" + _j(missing))
        parts.append("[提示] 已按优先级降序排列；各事件 payload 相互独立，逐块处理。")
        return "\n\n".join(parts)
    except Exception as exc:
        return _j({"error": f"获取事件明细失败: {exc}"})


def _handle_sense_schedule(args: Dict[str, Any], **kwargs) -> str:
    """查看当前日程：所有未触发的闹钟 + 每日作息。

    用途：设闹钟前先看看已经设了什么，避免重复；或主动了解未来安排。
    """
    days = int(args.get("days_ahead") or 7)
    try:
        from domain.lifecycle.alarms import get_schedule_overview, format_schedule_for_human
        overview = get_schedule_overview(days_ahead=days)
        text = format_schedule_for_human(overview)
        return _j({
            "summary": text,
            "alarms_count": len(overview.get("alarms", [])),
            "next_wake": overview.get("next_wake"),
            "alarms": overview.get("alarms", []),
            "recurring": overview.get("recurring", []),
        })
    except Exception as exc:
        return _j({"error": f"获取日程失败: {exc}"})


registry.register(
    name="sense_schedule",
    toolset="senses",
    schema={
        "name": "sense_schedule",
        "description": "查看当前日程：所有未触发的闹钟 + 每日作息。设闹钟/休息前先看一眼，避免重复设置。",
        "parameters": {
            "type": "object",
            "properties": {"days_ahead": {"type": "integer", "description": "看几天内的安排，默认7"}},
        },
    },
    handler=_handle_sense_schedule,
    check_fn=lambda: True,
    emoji="📅",
)


registry.register(
    name="sense_event_detail",
    toolset="senses",
    schema={
        "name": "sense_event_detail",
        "description": "查看待处理事件的完整明细，**查看后该事件标记为已消费**，不会再次出现在队列里。多事件积压时可用 event_ids 数组批量查看（一次最多 10 个，按优先级降序拼接返回）。",
        "parameters": {
            "type": "object",
            "properties": {
                "event_id": {"type": "integer", "description": "单个事件 ID（由 sense_event_queue 返回）"},
                "event_ids": {"type": "array", "items": {"type": "integer"}, "description": "批量模式：多个事件 ID 数组，最多 10 个/次。与 event_id 二选一"},
            },
        },
    },
    handler=_handle_sense_event_detail,
    check_fn=lambda: True,
    emoji="🔍",
    # 2026-09-10 恢复可见：同 sense_event_queue——mid-session 事件的唯一查看途径
    schema_visible=True,
)


# ──────────────────────────────── sense_wake_reason ────────────────────────────────


# ──────────────────────────────── sense_time ────────────────────────────────

def _period_of_day(dt: datetime) -> str:
    h = dt.hour
    if   5  <= h < 7:  return "清晨（刚醒来）"
    elif 7  <= h < 12: return "上午（适合做事）"
    elif 12 <= h < 14: return "午间（午休时间）"
    elif 14 <= h < 18: return "下午（工作时间）"
    elif 18 <= h < 21: return "傍晚（放松时间）"
    elif 21 <= h or h < 1: return "夜晚（准备睡觉）"
    else: return "深夜（应该睡觉）"

def _daily_rhythm(dt: datetime) -> str:
    h = dt.hour
    if   5  <= h < 7:  return "刚起床，伸个懒腰，查看是否有新消息"
    elif 7  <= h < 12: return "上午适合思考和做事"
    elif 12 <= h < 14: return "午后可以考虑午休 1-2 小时"
    elif 14 <= h < 18: return "下午继续做事"
    elif 18 <= h < 21: return "傍晚放松，处理消息、翻看草稿本"
    elif 21 <= h or h < 1: return "该准备睡觉了——record_thought 留思绪，然后 rest"
    else: return "深夜了，一定要睡觉！record_thought 然后 rest"


# ═══════════════════════════════════════════════════

# ── Registry helpers ──

# ──────────────────────────────── sense_conversation ────────────────────────────────

def _handle_sense_conversation(args: Dict[str, Any], **kwargs) -> str:
    conversation_id = str(args.get("conversation_id") or "")
    n = int(args.get("n") or 20)
    offset = int(args.get("offset") or 0)
    chat_type = str(args.get("chat_type") or "")
    query = str(args.get("query") or "").strip()
    days = float(args.get("days") or 0)

    # 智能默认：不传参数时，根据当前唤醒原因自动确定过滤条件（关键词检索
    # 不收窄到当前对话——找"之前聊过什么"本就该跨对话翻全部历史）
    if not conversation_id and not chat_type and not query:
        try:
            from domain.lifecycle.runtime_context import get_current_wake_reason, get_current_conversation_id
            wake_reason = get_current_wake_reason()
            conv_id = get_current_conversation_id()
            if wake_reason in ("message", "group_message") and conv_id:
                conversation_id = conv_id
                chat_type = "group" if wake_reason == "group_message" else "dm"
        except Exception:
            pass

    try:
        from domain.messages import read_conversation

        kwargs_filter: dict = {"limit": n, "offset": offset}
        if conversation_id:
            kwargs_filter["conversation_id"] = conversation_id
        if chat_type:
            kwargs_filter["chat_type"] = chat_type
        if query:
            kwargs_filter["query"] = query
            kwargs_filter["days"] = days if days > 0 else 30.0   # 检索默认圈 30 天；0=全部要显式传
        elif days > 0:
            kwargs_filter["days"] = days

        rows = read_conversation(**kwargs_filter)
        dialog: list[dict] = []
        for r in rows:
            entry: dict = {
                "role": "human" if r["direction"] == "in" else "me",
                "text": r["text"][:300],
            }
            if r["sender_name"]:
                entry["sender"] = r["sender_name"]
            entry["conversation_id"] = r["conversation_id"]
            entry["at"] = r["created_at"]   # 检索结果必须带时刻（"之前沟通"要能定位）
            dialog.append(entry)
        # Return in chronological order
        dialog.reverse()
        # 模型已主动查看这些通道的历史 → 登记到 channel_views 账本，
        # 供 send_message 发送前校验「目标通道是否看过」。
        try:
            from domain.lifecycle.channel_views import mark_channel_viewed
            for d in dialog:
                cid = d.get("conversation_id") or ""
                if cid:
                    mark_channel_viewed(cid)
        except Exception:
            pass
        return _j({"dialog": dialog, "filter": {"conversation_id": conversation_id, "chat_type": chat_type}})
    except Exception as exc:
        return _j({"error": f"获取对话历史失败: {exc}"})


registry.register(
    name="sense_conversation",
    toolset="senses",
    schema={
        "name": "sense_conversation",
        "description": "查看/检索对话历史——人类说了什么、我回了什么。两种用法：①关键词检索（query=要找的内容，days 圈天数范围）——找「之前聊过什么」一律用 query，跨对话搜全部历史，别翻页；②翻最近（默认当前聊天对象，n 控制条数，offset 翻页）。",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "关键词检索：要找的对话里出现过的词（如\"iPhone 价格\"）。给了 query 就搜全部对话历史，结果带时刻"},
                "days": {"type": "number", "description": "只看最近 N 天（检索默认 30 天；0=不限，翻页模式不传=不限）"},
                "conversation_id": {"type": "string", "description": "聊天对象 ID（飞书 oc_xxx），不填默认为当前对话（检索模式=全部对话）"},
                "chat_type": {"type": "string", "description": "聊天类型：dm 私聊、group 群聊，不填默认根据唤醒原因推断"},
                "n": {"type": "integer", "description": "返回最近几条，默认 20"},
                "offset": {"type": "integer", "description": "翻页偏移"},
            },
        },
    },
    handler=_handle_sense_conversation,
    check_fn=lambda: True,
    emoji="💬",
)


# ──────────────────────────────── sense_memory ────────────────────────────────


def _handle_sense_social_feed(args: Dict[str, Any], **_) -> str:
    """调取 social_feed 表中的真人 IM 消息。

    查看模式:
      1. 默认 (无参数): 跨群混合, 按时间倒序, 最新 N 条
      2. chat_id/chat_name: 拉指定群的消息流(连贯对话上下文)
      3. category/tag: 按 分类/标签 筛选
      4. before="MM-DD HH:MM": 翻页 — 返回该时间之前的消息 (配合上一次返回的最后一条时间)
    """
    limit = int(args.get("limit") or 30)
    category = (args.get("category") or "").strip()
    tag_filter = (args.get("tag") or "").strip()
    chat_id = (args.get("chat_id") or "").strip()
    chat_name = (args.get("chat_name") or "").strip()
    before = (args.get("before") or "").strip()
    after = (args.get("after") or "").strip()
    try:
        import sqlite3 as _sqlite3
        from infrastructure.config import get_app_instance_id, get_runtime_state_db_path
        iid = get_app_instance_id() or ""
        conn = _sqlite3.connect(str(get_runtime_state_db_path()))
        conn.row_factory = _sqlite3.Row

        where_parts: list[str] = []
        params_list: list = []
        # 指定 chat_id/chat_name: 拉该群完整上下文
        if chat_id:
            where_parts.append("chat_id = ?")
            params_list.append(chat_id)
        elif chat_name:
            where_parts.append("chat_name LIKE ?")
            params_list.append(f"%{chat_name}%")
        # V6: 不再用 scanned=0 过滤 — 解耦已读和拉取
        # scanned 只做统计, 不影响查询
        if iid:
            where_parts.append("(instance_id = ? OR instance_id = '')")
            params_list.append(iid)
        # Time filter: 默认最近 7 天, 但 before 翻页时放宽到 30 天
        from datetime import datetime as _dt
        days_back = 30 if (before or after) else 7
        _cutoff_ts = (_dt.now().timestamp() - days_back * 86400) * 1000
        # 如果有 after, 不用默认 cutoff (用户可能查很久之前的)
        if not after:
            where_parts.append("message_ts > ?")
            params_list.append(_cutoff_ts)

        # V6: 时间范围查询 — before/after 支持组合
        def _parse_time(s: str) -> float:
            """解析 'MM-DD HH:MM' 或 ISO → 毫秒时间戳."""
            from domain.lifecycle.clock import beijing_now_dt
            now_bj = beijing_now_dt()
            if "-" in s and ":" in s:
                parts = s.split()
                md = parts[0].split("-")
                hm = parts[1].split(":") if len(parts) > 1 else ["0","0"]
                return now_bj.replace(month=int(md[0]), day=int(md[1]),
                                      hour=int(hm[0]), minute=int(hm[1]), second=0).timestamp() * 1000
            else:
                return _dt.fromisoformat(s).timestamp() * 1000

        if before:
            try:
                _ts = _parse_time(before)  # 先解析后 append，解析失败不碰 where_parts
                where_parts.append("message_ts < ?")
                params_list.append(_ts)
            except Exception:
                pass
        if after:
            try:
                _ts = _parse_time(after)
                where_parts.append("message_ts > ?")
                params_list.append(_ts)
            except Exception:
                pass

        if category:
            where_parts.append("category = ?")
            params_list.append(category)
        if tag_filter:
            where_parts.append("tags LIKE ?")
            params_list.append(f"%{tag_filter}%")
        where_sql = " WHERE " + " AND ".join(where_parts) if where_parts else ""

        # 按 chat 时正序(对话连贯); 默认倒序(最近在前)
        order = "message_ts ASC" if chat_id or chat_name else "message_ts DESC"

        rows = conn.execute(
            f"SELECT id, chat_name, sender_name, text, has_command, at_all, at_me, "
            f"sender_is_app, message_ts, category, tags, message_id, chat_id "
            f"FROM social_feed{where_sql} "
            f"ORDER BY {order} LIMIT ?",
            params_list + [limit],
        ).fetchall()
        conn.close()
        msgs = [dict(r) for r in rows]
        if not msgs:
            mode = f"chat_id={chat_id}" if chat_id else f"chat_name={chat_name}" if chat_name else "all"
            return _j({"messages": [], "note": f"无消息 ({mode}, category={category or 'any'})"})

        # V6: 不再 mark_scanned — 已读标记和拉取解耦
        # 返回最后一条的时间, 供模型翻页用

        # 格式化: 过滤机器人 + 标记
        from datetime import datetime
        cat_emoji = {
            "command": "🔡", "mention": "📌", "work": "💼", "social": "☕",
            "notification": "📢", "system": "🔧", "default": "·",
        }
        lines = ["[社交近况]"]
        for m in msgs:
            if m.get("sender_is_app") and not m.get("at_all") and not m.get("has_command"):
                continue
            ts_raw = m.get("message_ts") or 0
            # 飞书 message_ts 是毫秒; fromtimestamp 需要秒
            from domain.social.store import _format_relative_ts
            ts = _format_relative_ts(ts_raw)
            chat = (m.get("chat_name") or "?")[:15]
            sender = (m.get("sender_name") or "?")[:8]
            text = (m.get("text") or "").replace("\n", " ").strip()[:120]
            cat = m.get("category", "default")
            cat_icon = cat_emoji.get(cat, "·")
            msg_tags = m.get("tags", "")
            tag_str = f" #{msg_tags}" if msg_tags else ""
            lines.append(f"  · {ts} {cat_icon} {chat} | {sender}{tag_str}: {text}")
        lines.append(f"[/社交近况 · {len(msgs)} 条]")
        # V6: 返回时间边界, 供模型双向翻页
        from datetime import datetime as _dt2
        def _fmt_ts(ts_val):
            if not ts_val: return ""
            _ts_sec = ts_val / 1000 if ts_val > 1e12 else ts_val
            return _dt2.fromtimestamp(_ts_sec).strftime("%m-%d %H:%M")
        oldest_str = _fmt_ts(min((m.get("message_ts") or 0) for m in msgs)) if msgs else ""
        newest_str = _fmt_ts(max((m.get("message_ts") or 0) for m in msgs)) if msgs else ""
        hint_parts = []
        if oldest_str:
            hint_parts.append(f'往老翻: sense_social_feed(before="{oldest_str}")')
        if newest_str:
            hint_parts.append(f'往新翻: sense_social_feed(after="{newest_str}")')
        return _j({
            "messages": lines,
            "count": len(msgs),
            "oldest": oldest_str,
            "newest": newest_str,
            "hint": " | ".join(hint_parts) if hint_parts else "",
        })
    except Exception as exc:
        return _j({"error": str(exc)})


registry.register(
    name="sense_social_feed",
    toolset="senses",
    schema={
        "name": "sense_social_feed",
        "description": (
            "查看真人飞书消息 (类 SQL 查询)。\n"
            "1. 不传参数: 跨群最新消息(最近在前)\n"
            "2. chat_id/chat_name: 拉指定群完整对话流\n"
            "3. before/after: 时间范围过滤 (格式 MM-DD HH:MM), 可组合\n"
            "4. category/tag: 分类/标签筛选\n"
            "返回 oldest + newest, 供翻页。\n"
            "示例:\n"
            "  sense_social_feed() — 最新 30 条\n"
            "  sense_social_feed(before='07-30 12:06') — 该时间之前\n"
            "  sense_social_feed(after='07-30 11:00') — 该时间之后\n"
            "  sense_social_feed(chat_name='智赋千行', after='07-30 11:00', before='07-30 12:00') — 指定群+时间段"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "返回条数(默认30)"},
                "before": {"type": "string", "description": "时间上界: 只返回该时间之前的消息 (MM-DD HH:MM)"},
                "after": {"type": "string", "description": "时间下界: 只返回该时间之后的消息 (MM-DD HH:MM)"},
                "category": {"type": "string", "description": "分类: command/mention/work/social/notification/system/default"},
                "tag": {"type": "string", "description": "自定义标签筛选(tags 字段模糊匹配)"},
                "chat_id": {"type": "string", "description": "指定群 chat_id(oc_xxx)"},
                "chat_name": {"type": "string", "description": "按群名模糊匹配"},
            },
            "required": [],
        },
    },
    handler=_handle_sense_social_feed,
    check_fn=lambda: True,
    emoji="📬",
)


# ──────────────────────────────── sense_work (兼容别名) ────────────────────────────────


# ──────────────────────────────── sense_my_projects ────────────────────────────────

def _handle_sense_my_projects(args: Dict[str, Any], **_) -> str:
    """聚合视角：当前实例在所有 active 项目里的角色 + 目标 + KPI + 上下游。

    morning_plan 第一步必调——这是模型纵览全局的入口。
    """
    try:
        from domain.project.snapshot import build_my_portfolio
        portfolio = build_my_portfolio()
        if not portfolio:
            return _j({
                "projects": [],
                "note": "我目前不在任何 active 项目里。可能需要 project 加成员，或 schedule_id 不对。",
            })
        # 紧凑摘要供 prompt 直读，详细字段保留
        summary_lines = []
        for p in portfolio:
            days = p.get("deadline_remaining_days")
            days_str = f"{days:d}" if isinstance(days, int) else "无"
            kpis_n = len(p.get("kpis", []))
            todos_n = len([t for t in p.get("personal_todos", []) if t.get("status") in ("planned", "in_progress")])
            deliv_n = len([d for d in p.get("project_deliverables", []) if d.get("status") in ("planned", "in_progress")])
            sibs = ", ".join([
                f"{s['position']}({s['instance_id'][:8]})"
                for s in p.get("siblings", [])
            ])
            summary_lines.append(
                f"- {p['name']}（{p['project_id']}）| 我的角色:{p['my_position']}{' (经理)' if p['is_manager'] else ''} | "
                f"截止:{days_str}后 | KPI:{kpis_n}条 | 我的有效 todos:{todos_n}条 | 项目级 deliverables（含无主）:{deliv_n}条 | "
                f"同项目实例:{sibs or '—'}"
            )
        return _j({
            "total": len(portfolio),
            "summary": "\n".join(summary_lines),
            "projects": portfolio,
        })
    except Exception as exc:
        return _j({"error": f"build_my_portfolio failed: {exc}"})


registry.register(
    name="sense_my_projects",
    toolset="senses",
    schema={
        "name": "sense_my_projects",
        "description": (
            "聚合视角：当前实例在所有 active 项目里的角色、目标、KPI、工作上游下游。"
            "morning_plan 起手必调——这是完整 portfolio。返回每个项目的 position + responsibilities "
            "+ goal/thesis/kpis + 个人相关 todos + 项目级 deliverables + 同项目兄弟实例。"
            "用 summary 字段做精读，用 projects 字段做 per-project 深挖。"
        ),
        "parameters": {"type": "object", "properties": {}},
    },
    handler=_handle_sense_my_projects,
    check_fn=lambda: True,
    emoji="🗂️",
)


# ──────────────────────────────── sense_goals ────────────────────────────────


# ──────────────────────────────── sense_contacts ────────────────────────────────

def _handle_sense_contacts(args: Dict[str, Any], **_) -> str:
    """社交关系双向查询：不传参 = 全量清单；传 id/name = 反查。

    ID 语义（系统统一口径）：
      OC（oc_ 开头）= 窗口 ID：群窗口和私聊窗口都是它，回复消息填 chat_id 用 OC
      OU（ou_ 开头）= 对方 ID：@ 人 / 识别"谁在说话"用 OU
      群还是私聊是窗口的 type 字段，不从 ID 前缀判断（私聊窗口也是 oc_ 开头）
    """
    query = (args.get("query") or "").strip()

    try:
        from domain.contacts import list_contacts
    except Exception as exc:
        return _j({"ok": False, "error": f"加载联系人失败: {exc}"})

    # ── 反查模式：传了 OU / OC / 名字 ──
    if query:
        result: Dict[str, Any] = {"ok": True, "query": query}
        if query.startswith("ou_"):
            for c in list_contacts() or []:
                for p in (c.get("platform_ids") or []):
                    if (p.get("platform_id") or "") == query:
                        result["match"] = {"type": "user", "name": c.get("name") or "(未命名)",
                                           "kind": c.get("kind"), "ou": query,
                                           "notes": (c.get("notes") or "")[:120]}
                        return _j(result)
            result["match"] = None
            result["note"] = "未知 OU（从未与此实例交互过）"
        elif query.startswith("oc_"):
            from domain.contacts import lookup_chat
            ch = lookup_chat(query)
            result["match"] = ({"type": "chat", "name": ch.get("name") or "(未命名)",
                                "chat_type": ch.get("type") or "未知",
                                "oc": query} if ch else None)
            if not ch:
                result["note"] = "未知 OC（此窗口无档案）"
        else:
            # 按名字搜（人 + 窗口）
            hits: list = []
            for c in list_contacts() or []:
                if query in (c.get("name") or ""):
                    ids = [p.get("platform_id") for p in (c.get("platform_ids") or [])]
                    hits.append({"type": "user", "name": c.get("name"), "kind": c.get("kind"), "ids": ids})
            from domain.contacts import search_chats
            for ch in search_chats(query, limit=5):
                hits.append({"type": "chat", "name": ch.get("name"), "chat_type": ch.get("type"), "id": ch.get("chat_id")})
            result["matches"] = hits[:10]
        return _j(result)

    # ── 全量模式 ──
    cs = list_contacts() or []
    out = []
    for c in cs:
        all_ids = []
        for p in (c.get("platform_ids") or []):
            pf = (p.get("platform") or "").strip()
            pid = (p.get("platform_id") or "").strip()
            if not pid:
                continue
            all_ids.append(f"{pf or 'unknown'}:{pid}")
        out.append({
            "name": c.get("name") or "(未命名)",
            "kind": c.get("kind") or "unknown",
            "ids": all_ids,
            "notes": (c.get("notes") or "").strip()[:80],
            "blocked": bool(c.get("blocked")),
        })
    from domain.contacts import list_chats
    chats = [{"name": ch.get("name") or "(未命名)", "chat_type": ch.get("type") or "",
              "oc": ch.get("chat_id")} for ch in (list_chats(limit=30) or [])]
    summary_hint = (
        f"人 {len(out)} 个 / 窗口 {len(chats)} 个。"
        "ID 语义：OC=窗口 ID（群/私聊都是它，回复填 chat_id 用）；OU=对方 ID（@人/识人用）。"
        "群还是私聊看 chat_type 字段，不从 ID 前缀判断。"
        "传 query 参数可反查：OU→姓名 / OC→窗口名 / 名字→ID。"
    )
    return _j({"ok": True, "contacts": out, "chats": chats, "summary": summary_hint})


registry.register(
    name="sense_contacts",
    toolset="senses",
    schema={
        "name": "sense_contacts",
        "description": (
            "社交关系查询（人 + 窗口）。不传参 = 全量清单；传 query 可反查："
            "OU(ou_…)→姓名、OC(oc_…)→窗口名和类型、名字→ID。"
            "ID 语义：OC=窗口 ID（群/私聊都是 oc_ 开头，回复消息填 chat_id 用它）；"
            "OU=对方 ID（@人、识别发言者）。群/私聊是窗口的类型字段，别从 ID 前缀猜。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "反查目标：ou_xxx / oc_xxx / 名字（留空=全量）"},
            },
        },
    },
    handler=_handle_sense_contacts,
    check_fn=lambda: True,
    emoji="👥",
    schema_visible=False,  # V6 工具精简: 降级
)


# ──────────────────────────────── sense_daily ────────────────────────────────


# ──────────────────────────────── sense_rules ────────────────────────────────


# ──────────────────────────────── sense_plans ────────────────────────────────


# ──────────────────────────────── sense_context ────────────────────────────────


# ──────────────────────────────── sense_lessons ────────────────────────────────


# ──────────────────────────────── recall_memory ────────────────────────────────

def _handle_recall_memory(args: Dict[str, Any], **_) -> str:
    """检索记忆：按语义搜索历史经历。
    P2 (feature 002 User Story 2): 走统一检索 facade,向量 + 词法 + attention 三路融合 + RRF。
    """
    query = args.get("query", "")
    depth = args.get("depth", "digest")  # legacy arg, facade 三路都跑;仍接受但不再单独切分流
    limit = int(args.get("limit", 5))
    # horizon 存续层过滤 (2026-11-15 短/长两层): 'short'/'long'/缺省=两层都查
    horizon = str(args.get("horizon") or "").strip().lower()

    if not query:
        return "请提供搜索关键词。"

    try:
        from domain.memory.memory.recall.unified import (
            unified_recall, render_breadcrumbs,
        )
        # 检索层只排序、不限文本；limit 条由渲染层保证（每条 200 字摘要，文本预算在渲染处一个地方管）
        results = unified_recall(
            query,
            budget_kind="on_demand",
            horizon=horizon if horizon in ("short", "long") else None,
            # P4 时序感知（2026-12-09 补齐，与被动注入路对齐）：此前缺省 None
            # 导致被 supersede 的旧认知照样召回（valid_at/invalid_at 过滤不生效）
            center_time=time.time(),
        )
        breadcrumb = render_breadcrumbs(results, new_entities=None, max_total_chars=max(800, limit * 200), max_items=limit)
        # 负证据出口（2026-12-08，设计稿§2.3 第5步）：明说"已查"而非含糊的"没有找到"，
        # 模型才敢对用户答"应该没有"——静默/含糊会被读成"没查过"或"没这回事"。
        return breadcrumb or "(已查记忆库，未找到相关记忆；可换关键词再试)"
    except Exception as e:
        # 严格降级:fallback 到旧的 recall_memories(保留行为兼容)
        try:
            from domain.memory.memory.summaries.consolidation_runtime import recall_memories
            result = recall_memories(query, depth=depth, limit=limit)
            return result or f"(facade 失败,fallback 亦无结果: {e})"
        except Exception as e2:
            return f"记忆检索失败: facade={e}; legacy={e2}"


registry.register(
    name="recall_memory",
    toolset="senses",
    schema={
        "name": "recall_memory",
        "description": "检索历史记忆。按语义搜索过去的经历、学习笔记、对话内容。depth='digest' 查摘要经历，depth='original' 查原始消息。horizon 可按存续层过滤：'long'=长期记忆(知识/规则/教训)，'short'=短期记忆(现场事实/临时状态)。查不到时结果会明说'已查记忆库，未找到'——此时对用户可以回答'记忆里应该没有'，但不要断言'肯定没有'。",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "搜索关键词，如'北方华创'、'开盘准备'、'英语学习'"},
                "depth": {"type": "string", "description": "'digest'(默认): 查摘要经历 | 'original': 查原始消息片段"},
                "limit": {"type": "integer", "description": "返回条数，默认5"},
                "horizon": {
                    "type": "string",
                    "enum": ["short", "long"],
                    "description": "可选存续层过滤。'long'=只查长期记忆(知识/规则/教训)，'short'=只查短期记忆(现场事实/临时状态)。缺省两层都查。",
                },
            },
            "required": ["query"],
        },
    },
    handler=_handle_recall_memory,
    check_fn=lambda: True,
    emoji="🧠",
)


# ──────────────────────────────── sense_entity ────────────────────────────────


# ──────────────────────────────── merge_entities ────────────────────────────────


# ──────────────────────────────── dedup_lessons ────────────────────────────────


# ──────────────────────────────── check_memory_health ────────────────────────────────


# ──────────────────────────────── Memory governance (conceptual) ────────────────────────────────
# Tools that move the system from "fragment memory" toward "concept memory" —
# entities with structured profiles rather than a pile of consciousness snippets.


# ──────────────────────────────── recall_entity (按需联想) ────────────────────────────────


# ──────────────────────────────── sense_project_detail (按需项目详情) ────────────────────────


__all__ = []


# ──────────────────────────────── 退役工具(handler-only, schema 不暴露) ────────────────────────────────
# 同 action_tools.py 末尾的退役注册: 历史 tool_call 重放仍可 dispatch, 但 schema 不进 system prompt。
# 退役时间: 2026-07-17


# ════════════════════════════════════════════════════════════════
# V6 通用动词 sense 工具 — 合并多个细分 sense_*
# ════════════════════════════════════════════════════════════════


def _handle_sense_file(args: Dict[str, Any], **_) -> str:
    """通用文件读: 只读 memories/ 下三个有机制闭环的活本（2026-12-01 zhp 治理：
    rules/scratchpad/self_knowledge 是 cognition 库诞生前的文件形态残留（rules.md
    三个月没更新、scratchpad 11 字节空、lessons 文件根本不存在——认知/教训的正道
    是 add_cognition + recall_memory），读口下线；文件本体在 archive。"""
    name = str(args.get("name") or "").strip().lower()
    n = int(args.get("n") or 10)
    # name → file 映射
    FILE_MAP = {
        "context": ("CONTEXT.md", "read_context"),
        "insights": ("INSIGHTS.md", "read_insights"),
        "consciousness": ("CONSCIOUSNESS.md", None),
    }
    if name not in FILE_MAP:
        return _j({"ok": False, "reason": f"name 必须是 {list(FILE_MAP.keys())} 之一"})
    fname, reader = FILE_MAP[name]
    try:
        from domain.memory.memory.consciousness.runtime import _get_runtime_home
        fpath = _get_runtime_home() / "memories" / fname
        if not fpath.exists():
            return _j({"ok": True, name: "", "note": f"{fname} 不存在"})
        if reader:
            import importlib
            mod = importlib.import_module("domain.memory.memory.consciousness.runtime")
            fn = getattr(mod, reader)
            if reader == "read_lessons":
                content = fn(n=n)
            elif reader == "read_insights":
                days = int(args.get("days_back") or 7)
                kinds = args.get("kinds")
                content = fn(days_back=days, kinds=kinds)
            else:
                content = fn()
        else:
            content = fpath.read_text(encoding="utf-8")
        return _j({"ok": True, name: content[:4000]})
    except Exception as e:
        return _j({"ok": False, "reason": f"{type(e).__name__}: {e}"})


registry.register(
    name="sense_file",
    toolset="senses",
    schema={
        "name": "sense_file",
        "description": (
            "翻我的三本活笔记本（整读，不搜索——带问题找历史用 recall_memory）："
            "context(交接卡全景), insights(近期灵感/卡点/警示, 默认近 7 天), "
            "consciousness(意识流原文)。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "enum": ["context", "insights", "consciousness"],
                    "description": "要读的笔记本",
                },
                "days_back": {"type": "integer", "description": "insights 回溯天数, 默认 7"},
            },
            "required": ["name"],
        },
    },
    handler=_handle_sense_file,
    check_fn=lambda: True,
    emoji="📄",
)


def _handle_sense_status(args: Dict[str, Any], **_) -> str:
    """合并当前时间 + 唤醒原因 + 下几个闹钟 → 一次返回。"""
    parts = {}
    try:
        from domain.lifecycle.event_registry import get_event_type
        parts["time"] = {"now": __import__("datetime").datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    except Exception:
        pass
    try:
        from infrastructure.config import get_runtime_state_db_path
        import sqlite3
        db = sqlite3.connect(str(get_runtime_state_db_path()))
        db.row_factory = sqlite3.Row
        row = db.execute("SELECT reason FROM affairs WHERE status='RUNNING' LIMIT 1").fetchone()
        parts["wake_reason"] = row["reason"] if row else "idle"
        # next alarm
        import time as _t
        rows = db.execute(
            "SELECT fire_at FROM timers WHERE status='pending' AND fire_at > ? ORDER BY fire_at LIMIT 3",
            (_t.time(),)
        ).fetchall()
        parts["next_alarms"] = [r["fire_at"] for r in rows]
        db.close()
    except Exception:
        pass
    return _j({"ok": True, **parts})


registry.register(
    name="sense_status",
    toolset="senses",
    schema={
        "name": "sense_status",
        "description": "查看当前状态: 时间 + 唤醒原因 + 下几个闹钟。一次调用拿全部。",
        "parameters": {"type": "object", "properties": {}},
    },
    handler=_handle_sense_status,
    check_fn=lambda: True,
    emoji="⚡",
)


def _handle_write_file(args: Dict[str, Any], **_) -> str:
    """通用文件写: 合并 manage_daily/goals/plan/work + update_context/scratchpad + remember_him."""
    name = str(args.get("name") or "").strip().lower()
    mode = str(args.get("mode") or "append").strip().lower()
    text = str(args.get("text") or "")
    FILE_MAP = {
        "context": "CONTEXT.md",
        "scratchpad": "SCRATCHPAD.md",
        "diary": "DIARY.md",
        "him": "HIM.md",
    }
    if name not in FILE_MAP:
        return _j({"ok": False, "reason": f"name 必须是 {list(FILE_MAP.keys())} 之一"})
    if not text and mode != "read":
        return _j({"ok": False, "reason": "text 必填 (除非 mode=read)"})
    try:
        from domain.memory.memory.consciousness.runtime import _get_runtime_home
        fpath = _get_runtime_home() / "memories" / FILE_MAP[name]
        fpath.parent.mkdir(parents=True, exist_ok=True)
        if mode == "read":
            content = fpath.read_text(encoding="utf-8") if fpath.exists() else ""
            return _j({"ok": True, name: content[:4000]})
        elif mode == "replace":
            fpath.write_text(text, encoding="utf-8")
        else:  # append
            existing = fpath.read_text(encoding="utf-8") if fpath.exists() else ""
            fpath.write_text(existing + "\n" + text, encoding="utf-8")
        return _j({"ok": True, "written": FILE_MAP[name], "mode": mode, "chars": len(text)})
    except Exception as e:
        return _j({"ok": False, "reason": f"{type(e).__name__}: {e}"})


registry.register(
    name="write_file",
    toolset="actions",
    schema={
        "name": "write_file",
        "description": (
            "读写记忆文件。name 选: context(交接上下文), scratchpad(草稿), "
            "diary(日记), him(关于对方的记忆). "
            "mode: append(追加) / replace(覆盖) / read(只读)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "enum": ["context", "scratchpad", "diary", "him"],
                    "description": "目标文件",
                },
                "mode": {
                    "type": "string",
                    "enum": ["append", "replace", "read"],
                    "description": "写入模式, 默认 append",
                },
                "text": {"type": "string", "description": "要写的内容 (read 模式可省)"},
            },
            "required": ["name"],
        },
    },
    handler=_handle_write_file,
    check_fn=lambda: True,
    emoji="📝",
)


# ════════════════════════════════════════════════════════════════
# 飞书 API 通用代理 — 读写统管, token 隐藏, 写操作两步确认
# ════════════════════════════════════════════════════════════════


def _handle_feishu_call(args: Dict[str, Any], **_) -> str:
    """通用飞书 API 代理。模型组装 method+path+params+body, 工具内部加 token。

    安全设计:
      - token 在 _api_request 内部获取, 永不返回给模型
      - 写操作 (POST/PUT/PATCH/DELETE) 默认 preview, confirm=true 才真发
      - 返回飞书原始 JSON (含 code/msg), 让模型看清真实错误, 不再误判
    """
    method = str(args.get("method") or "").strip().upper()
    path = str(args.get("path") or "").strip()
    params = args.get("params") or {}
    body = args.get("body")
    confirm = bool(args.get("confirm"))

    if not method or method not in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
        return _j({"ok": False, "reason": "method 必填 (GET/POST/PUT/PATCH/DELETE)"})
    if not path:
        return _j({"ok": False, "reason": "path 必填 (飞书 open-apis 路径, 如 /sheets/v2/spreadsheets/{token}/values_append)"})
    if not isinstance(params, dict):
        return _j({"ok": False, "reason": "params 必须是对象"})
    if body is not None and not isinstance(body, dict):
        return _j({"ok": False, "reason": "body 必须是对象"})

    is_write = method in {"POST", "PUT", "PATCH", "DELETE"}

    # 写操作两步确认: confirm=false → 只 preview, 不发请求
    if is_write and not confirm:
        return _j({
            "ok": True,
            "preview": True,
            "method": method,
            "path": path,
            "params": params,
            "body": body,
            "hint": "这是写操作, 会改真实飞书文档。确认无误后加 confirm=true 再次调用以执行。",
        })

    try:
        from interfaces.social.feishu_docs import _api_request
        result = _api_request(method, path, params=params or None, body=body)
        # 原样返回飞书响应 (含 code/msg/data)
        # 大响应截断, 避免塞爆上下文
        result_str = _j(result)
        if len(result_str) > 20000:
            return _j({
                "ok": True,
                "note": "响应过大已截断, 如需完整数据请缩小查询范围 (如分页/限制行数)",
                "code": result.get("code"),
                "msg": result.get("msg", ""),
                "truncated": True,
                "data_preview": str(result.get("data", ""))[:2000],
            })
        return result_str
    except Exception as e:
        return _j({"ok": False, "reason": f"{type(e).__name__}: {e}"})


registry.register(
    name="feishu_call",
    toolset="actions",
    schema={
        "name": "feishu_call",
        "description": (
            "调用飞书开放平台 API (读写统管)。传入 HTTP method + open-apis 路径, "
            "工具自动以我的 user 身份签名 (token 对我不可见)。返回飞书原始响应 (含 code/msg)。\n"
            "写操作 (POST/PUT/PATCH/DELETE) 默认只返回 preview, 加 confirm=true 才真正执行。\n"
            "API 路径速查调 skill_view('feishu_api')。常用场景:\n"
            "  读表格: GET /sheets/v2/spreadsheets/{token}/values/{sheetId}!A1:Z50\n"
            "  追加行: POST /sheets/v2/spreadsheets/{token}/values_append\n"
            "  改单元格: PUT /sheets/v2/spreadsheets/{token}/values"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "method": {
                    "type": "string",
                    "enum": ["GET", "POST", "PUT", "PATCH", "DELETE"],
                    "description": "HTTP 方法。GET 只读; 其余是写操作 (需两步确认)",
                },
                "path": {
                    "type": "string",
                    "description": "飞书 open-apis 路径 (不含域名), 如 /sheets/v2/spreadsheets/{token}/values_append",
                },
                "params": {
                    "type": "object",
                    "description": "URL query 参数 (可选)",
                },
                "body": {
                    "type": "object",
                    "description": "请求体 JSON (POST/PUT 用, 可选)",
                },
                "confirm": {
                    "type": "boolean",
                    "description": "写操作两步确认: false(默认)=只 preview; true=执行。GET 不需要",
                },
            },
            "required": ["method", "path"],
        },
    },
    handler=_handle_feishu_call,
    check_fn=lambda: _feishu_check_authorized(),
    emoji="🔌",
)


def _feishu_check_authorized() -> bool:
    """feishu_call 可用性检查: 当前实例是否已 OAuth 全接管授权。没授权则隐藏工具。"""
    try:
        from interfaces.social.feishu_docs import is_feishu_authorized
        return is_feishu_authorized()
    except Exception:
        return False


def _handle_feishu_download(args: Dict[str, Any], **_) -> str:
    """下载飞书二进制文件 (PDF/图片/附件) 到本地 attachments。

    当 feishu_call 返回 {code:0, msg:"binary response"} 时, 改用这个工具保存文件。
    文件落到 apps/{iid}/data/attachments/, 入库后 sense_image/前端可见。
    """
    path = str(args.get("path") or "").strip()
    params = args.get("params") or {}
    filename = str(args.get("filename") or "").strip()
    if not path:
        return _j({"ok": False, "reason": "path 必填 (飞书 open-apis 下载路径)"})
    try:
        from interfaces.social.feishu_docs import download_feishu_file
        result = download_feishu_file(path, params=params or None, filename=filename)
        return _j(result)
    except Exception as e:
        return _j({"ok": False, "reason": f"{type(e).__name__}: {e}"})


registry.register(
    name="feishu_download",
    toolset="actions",
    schema={
        "name": "feishu_download",
        "description": (
            "下载飞书二进制文件 (PDF/图片/附件) 到本地。当 feishu_call 返回 "
            "'binary response' 时改用此工具。文件保存到 attachments, 之后可用 "
            "sense_image 查看。token 内部处理, 我看不到。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "飞书 open-apis 下载路径, 如 /drive/v1/medias/{file_token}/download",
                },
                "params": {
                    "type": "object",
                    "description": "URL query 参数 (可选)",
                },
                "filename": {
                    "type": "string",
                    "description": "保存文件名 (可选, 不填按 sha 自动命名)",
                },
            },
            "required": ["path"],
        },
    },
    handler=_handle_feishu_download,
    check_fn=lambda: _feishu_check_authorized(),
    emoji="📥",
)
