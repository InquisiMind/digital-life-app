"""L4 调度器 — 事件驱动唤醒入口。

被 cron/scheduler.py 的 tick() 调用：
  cron tick → 检查唤醒事件 → wake_digital_life(affair_id, reason) → 启动 agent

不再有"心跳"概念。唤醒完全由事件驱动。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
import contextvars
from contextvars import copy_context
from typing import Any, Dict, List, Optional


# NOTE: 原本从 wakeup_policy 引入 next_retry_delay_minutes / retry_intent_meta，
# 用于 _rollback_to_blocked 里基于 WaitIntent 的「失败指数退避」。
# 该机制已废弃——失败退避改为事件自驱（events.delay_pending_events），
# 闹钟不再为 failure recovery 服务（设计文档 5.5 / 22.1）。
import importlib
from domain.lifecycle.heartbeat import build_wake_prompt
from domain.lifecycle.response_policy import load_preempt_kinds
from domain.lifecycle.runtime_context import set_current_affair
from domain.lifecycle.affairs.runtime import (
    init_db, clear_wait_intent, update_affair, record_heartbeat,
    get_affair,
)
from domain.lifecycle.state_machine import AffairStatus
from domain.lifecycle.wake import (
    L4_TASK_TOOLSETS,
    L4_TOOLSETS,
    enabled_toolsets_for_reason,
    make_wake_session_id,
    make_wake_session_log_filename,
)

logger = logging.getLogger("digital_life.lifecycle.scheduler")

# Per-instance concurrency guards — each instance can wake independently.
_wake_locks: dict[str, threading.Lock] = {}
_wake_in_progress: dict[str, float] = {}  # instance_id -> wake 开始时间(unix epoch)
# 失败连续计数（instance_id → 连续失败次数），成功释放清零。控制失败释放后
# 「立即重驱」的次数上限（防 429 风暴型快速失败无限重演 6/14 疯狂重试）。
_wake_fail_streak: dict[str, int] = {}
_WAKE_FAIL_REDRIIVE_MAX = 3
# 僵尸 wake 自动释放阈值。历史 BUG: alpha wake_seq=223 卡 8 小时 几十个 LLM 调用都
# 超时 + 退避,lock 一直没释放,后续 8 小时所有 wake 全部 skipped_concurrent。
# 超过此阈值的 wake 视为僵尸,允许新 wake 抢占 lock。
WAKE_ZOMBIE_SECONDS = float(os.environ.get("DIGITAL_LIFE_WAKE_ZOMBIE_SECONDS", "600"))  # 10 分钟

# 每次唤醒第一次 LLM 调用的档位（2026-11-29 zhp「事件首轮不思考，后续执行要
# 思考」）：固定速答——先应一声，之后的调用回到人的基本档（agent.reasoning_depth）。
# 2026-10-28 的语音会话例外（事件 payload 带 quick_first_reply）由此扩到所有事件。
FIRST_CALL_DEPTH = "quick"

# 短间隔唤醒延续：记录每个实例上一轮 session 的结束时间。
# 上轮结束 <15min 内的下一次唤醒复用同一 session（接上对话，而非新建）。
_last_session_end: dict[str, dict] = {}  # instance_id → {"session_id": str, "at": datetime}
CONTINUATION_WINDOW_S = 15 * 60

# 接续只看时间窗（2026-12-10 zhp 两连拍板）：轮次长度闸已退役（「C 端
# session 不设上限闸」）；/new 翻篇指令已整体退役（「/new 这个逻辑也可以
# 退役了」——user_reset 终态与 handler 解析块全删，"翻篇"语义交还给对话
# 本身）。SESSION_CONTEXT_HARD_LIMIT 常量仍归经历流渲染器（其自身原文
# 条数熔断用）：上下文预算由压缩层管（CMP 后判定/T-w 纪要单行道），轮次
# 与指令都不是上下文的边界。旧的「gap>30min 折叠 + 30min 硬窗丢弃 +
# recap 总量窗」已退役（2026-11-30 系统性重构）：经历按时间保真度分档
# 渲染（T0 原文/T1 个体折叠/T1.5 当前时段 slot 行/T2 已封时段/T3 昨天日块），
# 见 domain/memory/memory/experience/renderer.py。

# 实例级连续 wake 失败计数 —— 偶发超时是常态（GLM 偶尔抽风），不报健康异常；
# 持续失败到阈值才写 flow_event error 事件，让健康检查（system_routes 的
# health_state）亮 error 并显示原因。成功一次即清零（健康自动恢复）。
WAKE_FAILURE_HEALTH_THRESHOLD = 3
_consecutive_wake_failures: dict[str, int] = {}  # instance_id → 连续失败次数


def _record_wake_health_failure(instance_id: str, error_text: str, *, is_429: bool) -> None:
    """连续 wake 失败到阈值 → 写一条 flow_event error，触发实例健康变 error。

    设计要点：
    - GLM 偶发超时/429 是常态，单次失败不当健康异常兇（避免频繁误报）；
    - 达阈值才报，让健康检查能看到"持续故障"；
    - 429（配额耗尽）单独标注，因为这才是真正需要人介入的；
    - 写完即重置计数，避免每轮重复写多条（最新一条反映最新错误即可）。
    """
    key = instance_id or "_global"
    n = _consecutive_wake_failures.get(key, 0) + 1
    _consecutive_wake_failures[key] = n
    if n < WAKE_FAILURE_HEALTH_THRESHOLD:
        return
    _consecutive_wake_failures[key] = 0  # 重置，避免重复刷 error 事件

    reason = "429_token_quota_exhausted" if is_429 else "agent_failed"
    summary = (
        f"GLM API 持续失败（连续 {n} 次，最近: {reason}）：{error_text[:160]}"
        if is_429 or "timeout" in str(error_text).lower() or "timed out" in str(error_text).lower()
        else f"实例连续 {n} 次 wake 失败（{reason}）：{error_text[:160]}"
    )
    try:
        from domain.flow_event_log.core.events import FlowEvent, new_flow_event_id
        from infrastructure.config import get_runtime_state_db_path
        from infrastructure.persistence.repositories import SQLiteFlowEventLogRepository
        repo = SQLiteFlowEventLogRepository(get_runtime_state_db_path())
        repo.append_event(FlowEvent(
            run_id=f"health_{key}",
            id=new_flow_event_id(),
            type="WakeHealthFailure",
            layer="orchestration",
            source="scheduler.wake",
            employee_id=instance_id,
            summary=summary,
            severity="error",
            payload={"reason": reason, "consecutive": n, "error": error_text[:500]},
        ))
        logger.warning("Health alert written: %s", summary)
    except Exception as exc:
        logger.debug("Failed to record wake health failure: %s", exc)


def _clear_wake_health_failure(instance_id: str) -> None:
    """成功 wake 一次即清零连续失败计数 —— 复用 system_routes 第 350 行的
    "最近一次成功 turn = 自动恢复" 机制，无需额外处理 error 事件清除。"""
    _consecutive_wake_failures.pop(instance_id or "_global", None)


def _get_instance_lock(instance_id: str) -> threading.Lock:
    if instance_id not in _wake_locks:
        _wake_locks[instance_id] = threading.Lock()
    return _wake_locks[instance_id]


def _is_wake_in_progress(instance_id: str) -> bool:
    return bool(_wake_in_progress.get(instance_id, 0))


def _check_continuation(instance_id: str):
    """上轮 session 结束 <15min → 返回可复用的 session_id，否则 None。

    接续资格 = 上轮结束距 now < 窗口（2026-12-10 起唯一判据）。

    ⚠ 两个旧判据均已退役（zhp 拍板）：轮次长度闸（「C 端 session 不设
    上限闸」——当年防上下文膨胀的职责已由压缩层接管，CMP 后判定/T-w
    纪要/价值密度梯度，b680367…5a23a21——预算才是上下文的边界，轮次
    不是）；user_reset 翻篇终态（/new 指令整体退役）。end_reason 仅存
    留档不再参与判定。

    先查内存 _last_session_end，丢失时（进程重启）回退 DB 查询 sessions 表。
    """
    from domain.lifecycle.clock import now_dt

    prev = _last_session_end.get(instance_id or "")
    if prev:
        try:
            in_window = (now_dt() - prev["at"]).total_seconds() <= CONTINUATION_WINDOW_S
            if in_window:
                return prev["session_id"]
        except Exception:
            pass

    # 内存状态丢失（如进程重启），回退到 DB 查询最近结束的 session
    try:
        from infrastructure.ai.session_db import SessionDB
        db = SessionDB()
        row = db._conn.execute(
            "SELECT id, ended_at FROM sessions "
            "WHERE ended_at IS NOT NULL ORDER BY ended_at DESC LIMIT 1"
        ).fetchone()
        if row:
            from datetime import datetime, timezone
            ended_dt = datetime.fromtimestamp(row["ended_at"], tz=timezone.utc)
            if (now_dt() - ended_dt).total_seconds() <= CONTINUATION_WINDOW_S:
                logger.debug("Continuation session recovered from DB: %s", row["id"])
                _last_session_end[instance_id or ""] = {
                    "session_id": row["id"], "at": ended_dt,
                }
                return row["id"]
    except Exception:
        pass
    return None


def _enabled_toolsets_for_reason(reason: str) -> list[str]:
    return enabled_toolsets_for_reason(reason)


# ── 唤醒前缀带的取料函数（2026-12-23 zhp「很多查询可以并行去查」）─────────
# 每个函数只做一件事：取料、返回文本。失败往上报（由 wake_blocks 逐块兜底：
# 一块炸只丢它自己），这里不吞异常——吞了账上就看不出这块是空还是坏了。

def _render_social_block(instance_id: str) -> str:
    """联系人+群+岗位：决定回哪发哪。"""
    from domain.social_context import render_social_context

    return render_social_context(instance_id)


def _render_schedule_block() -> str:
    """近期日程+作息：闹钟带 id，方便 rest 时 reuse。"""
    from domain.lifecycle.alarms import format_schedule_for_human, get_schedule_overview

    return format_schedule_for_human(get_schedule_overview(days_ahead=7))


def _render_my_board_block(instance_id: str = "") -> str:
    """待办面板＝唯一待办面（task_board 已随 task_prompt 退役删除）。"""
    from domain.lifecycle import clock
    from domain.todos.board import render_my_board
    from infrastructure.config import get_app_instance_id

    iid = instance_id or get_app_instance_id() or ""
    return render_my_board(iid, clock.now_dt()) if iid else ""


def _patch_dangling_tool_calls(messages: list[dict]) -> list[dict]:
    """末尾悬空 tool_calls 清洗（2026-09-10，instance_restarted 续跑配套）。

    进程被硬停（SIGTERM/重启）可能打在「assistant 已落库 tool_calls、
    tool result 未落库」之间——历史回灌后下一次 LLM 调用直接 400
    (每 tool_call 必须紧跟 tool result)。对所有接续路径生效。

    处理：末尾连续的带 tool_calls 的 assistant 消息若缺对应 tool result，
    补占位 result（内容声明结果未落盘、已执行的操作勿重复执行）。
    """
    if not messages:
        return messages
    i = len(messages) - 1
    # 从尾往前找第一段连续 assistant(tool_calls) / tool 消息块
    while i >= 0 and messages[i]["role"] == "tool":
        i -= 1
    if i < 0 or messages[i]["role"] != "assistant" or not messages[i].get("tool_calls"):
        return messages  # 尾部正常（非 assistant 结尾或无 tool_calls）
    dangling = messages[i]
    answered = {m.get("tool_call_id") for m in messages[i + 1:] if m["role"] == "tool"}
    missing = [tc for tc in dangling["tool_calls"]
               if tc.get("id") and tc.get("id") not in answered]
    if not missing:
        return messages
    patched = list(messages)
    placeholder = "[系统重启中断：该工具调用的结果未落盘。若该操作实际已执行，勿重复执行；不确定就先查证（sense/search）再决定。]"
    for tc in missing:
        patched.append({
            "role": "tool",
            "tool_call_id": tc["id"],
            "name": (tc.get("function") or {}).get("name") or "",
            "content": placeholder,
        })
    logger.warning(
        "DANGLING_TOOL_CALLS_PATCHED session-history tail: %d missing tool result(s) got placeholder",
        len(missing),
    )
    return patched


def _fetch_stream_msgs(chat_id: str, *, limit: int = 10,
                       created_before: float = 0.0) -> list[dict]:
    """读一条对话流的近期消息（单一来源：messages.db 统一通道账本）。

    2026-12-08 账本归一（zhp 拍板）：conversation_log 并入 messages.db，
    一张账本=签收+对话正文+渲染元数据。本读口的历史（12-02 双库缝合→
    12-08 读口倒置→归一）到此收口：只有一个源，「优先谁/兜底谁」的问题
    随单一来源消失。

    返回 dict 含 sender_name / text / created_at。

    created_before（epoch 秒，0=不限）：会话边界过滤（2026-12-02 zhp 收口
    改制）——只取会话开始前的消息，会话内流水由 T0 原始带承载，续轮重带
    =纯重复。另叠加语音投递水位（2026-12-03 zhp：流水不含当前——静默期
    收集随唤醒事件整块送达，同批行不由流水重复携带）。过滤后回填取满
    limit（多取 3 倍再裁尾）。
    """
    try:
        from domain.lifecycle.voice_channel import pop_stream_delivered
        _wm = pop_stream_delivered(chat_id)
        if _wm > created_before:
            created_before = _wm
    except Exception:
        logger.debug("stream delivered watermark lookup failed", exc_info=True)

    try:
        import sqlite3 as _sql

        from domain.messages import _ensure_schema, messages_db_path

        _ensure_schema()  # 咽喉点：首触触发旧 conversation_log 存量回填
        conn = _sql.connect(str(messages_db_path()))
        conn.row_factory = _sql.Row
        rows = conn.execute(
            """SELECT platform, direction, sender_name, text, ts AS created_at
               FROM messages WHERE chat_id = ? ORDER BY id DESC LIMIT ?""",
            (chat_id, limit * 3 if created_before else limit),
        ).fetchall()
        conn.close()
        # 倒序取出 → 反转成时间正序；007 切片A（FR-018/019）：写入侧存全文，
        # 模型回看的 2000 裁剪在本读取侧——只对 voice/app 行截（飞书等外部
        # 平台从未截过），字数与旧行为持平。
        return _filter_before(
            [{"sender_name": r["sender_name"],
              "text": (r["text"][:2000]
                       if (r["platform"] or "") in ("voice", "app") else r["text"]),
              "created_at": r["created_at"]} for r in reversed(rows)],
            created_before, limit)
    except Exception:
        logger.debug("stream msgs from channel ledger failed", exc_info=True)
    return []


def _filter_before(msgs: list[dict], created_before: float,
                   limit: int) -> list[dict]:
    """会话边界过滤：只留 created_at < created_before 的消息（epoch 秒比较，
    ISO 串先 parse_iso；解析失败按会话前保留——宁带勿丢）。裁尾 limit。"""
    if not created_before:
        return msgs[-limit:] if limit else msgs
    from domain.lifecycle.clock import parse_iso
    kept = []
    for m in msgs:
        try:
            ts = parse_iso(str(m.get("created_at") or "")).timestamp()
        except Exception:
            ts = 0.0
        if not ts or ts < created_before:
            kept.append(m)
    return kept[-limit:] if limit else kept


def _session_started_at(session_id: str) -> float:
    """会话开始时刻（epoch 秒）。查不到/异常返回 0=不设边界（全量引导）。"""
    if not session_id:
        return 0.0
    try:
        import sqlite3 as _sql
        from infrastructure.config import get_instance_state_db_path
        conn = _sql.connect(str(get_instance_state_db_path()))
        row = conn.execute(
            "SELECT started_at FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
        conn.close()
        return float(row[0]) if row and row[0] else 0.0
    except Exception:
        return 0.0


def _recent_traffic_chats(*, hours: float = 24.0, cap: int = 5) -> list[str]:
    """近 N 小时内有真实往来的通道（按最后活跃倒序，封顶 cap 条）。

    单一来源=messages.db 统一通道账本（与 _fetch_stream_msgs 同源）。
    「真实往来」=有落账消息的 chat_id，双向都算——上次播报过的通道再次
    播报同样合理（12-14 施工单二：timer/routine/initiative 唤醒装配时
    预载近期往来流水，播报首条不再白挨关卡二一拦）。ts 是本地 tz-aware
    ISO 串（_now_iso），字符串 cutoff 比较沿用本模块既有惯例（同偏移量
    同格式=字典序即时间序）。
    """
    try:
        from domain.lifecycle.clock import now_dt
        from datetime import timedelta as _td
        import sqlite3 as _sql

        from domain.messages import _ensure_schema, messages_db_path

        _ensure_schema()
        cutoff = (now_dt() - _td(hours=hours)).isoformat(timespec="seconds")
        conn = _sql.connect(str(messages_db_path()))
        rows = conn.execute(
            """SELECT chat_id, MAX(ts) AS last_ts FROM messages
               WHERE chat_id != '' AND ts >= ?
               GROUP BY chat_id ORDER BY last_ts DESC LIMIT ?""",
            (cutoff, cap),
        ).fetchall()
        conn.close()
        return [r[0] for r in rows if r[0]]
    except Exception:
        logger.debug("recent traffic chats lookup failed", exc_info=True)
    return []


def _inject_recent_traffic_chats(reason: str, session_id: str,
                                 history: list) -> None:
    """无事件源 chat 唤醒（timer/routine/initiative）装配近期往来流水。

    2026-12-14 施工单二（zhp 拍板变体 A）：这类 session 天生什么都没看过，
    模型一发播报必白挨关卡二一拦（12-14 实证：技术报首条被拦、重写重发
    才过——设计内兜底的结构性误伤）。注入走既有 _inject_chat_stream_block，
    展示即 mark_channel_viewed=真看过不是假账本；关卡二语义不动：近期
    往来通道自然通过，冷目标通道仍被拦（「第一条就应该失败」对冷目标保留）。

    WAKE_INJECT_RECENT=off|shadow|on：缺省 shadow 只记日志不注入（影子
    先行收数，转正后 on）；off=现状。WAKE_INJECT_RECENT_HOURS 控时间窗
    （缺省 24h；封顶/限幅在 _recent_traffic_chats 与
    _inject_chat_stream_block 各自的 limit）。
    """
    mode = (os.environ.get("WAKE_INJECT_RECENT") or "shadow").strip().lower()
    if mode == "off":
        return
    try:
        hours = float(os.environ.get("WAKE_INJECT_RECENT_HOURS") or 24.0)
    except ValueError:
        hours = 24.0
    chats = _recent_traffic_chats(hours=hours)
    logger.info("WAKE_INJECT_RECENT mode=%s reason=%s hours=%.0f chats=%s",
                mode, reason, hours, [c[:16] for c in chats])
    if mode != "on" or not chats:
        return
    for chat in chats:
        try:
            if _inject_chat_stream_block(chat, session_id, history):
                from domain.lifecycle.channel_views import mark_channel_viewed
                mark_channel_viewed(chat)
        except Exception as exc:
            logger.debug("recent-chat stream injection failed for %s: %s",
                         chat[:16], exc)


def _inject_chat_stream_block(chat_id: str, session_id: str,
                              history: list, *, limit: int = 10) -> bool:
    """注入单通道近期流水 sys 块（会话域一次性，2026-12-02 zhp 收口改制）。

    流水载体唯一化：事件体内 {recent_context} 窗口块退役，chat_stream sys
    块成为唯一载体，加两道会话域语义：
      1. 会话边界：只带会话开始前的消息——会话内流水 T0 原始带本就是完整
         流，续轮重带=纯重复（18:55 真机「这不还在嘛」实锤：窗口块缩到
         2 行仍回声刚答完的一轮）
      2. 注入账本：同一 session 同通道只引导一次（复用心跳层统一会话域
         账本 _window_memo_seen），见过的行不重注
    新会话首轮 → 全量引导；续轮 → 账本已见/会话边界滤尽 → 整块跳过。
    返回是否注入（调用方据此登记 channel_views 已看账本）。
    """
    start = _session_started_at(session_id)
    msgs = _fetch_stream_msgs(chat_id, limit=limit, created_before=start)
    if not msgs:
        return False
    # 增量锚点：本实例在流里最后一次发言的位置（引导块标注用）
    from infrastructure.config import get_instance_display_name
    _me_name = (get_instance_display_name() or "").strip()
    anchor_idx = -1
    if _me_name:
        for i in range(len(msgs) - 1, -1, -1):
            if (msgs[i].get("sender_name") or "").strip() == _me_name:
                anchor_idx = i
                break
    lines = []
    for i, m in enumerate(msgs):
        text = (m.get("text") or "").strip()
        if not text:
            continue
        sender = (m.get("sender_name") or "").strip() or "未知"
        marker = " ▶" if i == anchor_idx else ""
        lines.append(f"{sender}{marker}：{text}")
    if not lines:
        return False
    from domain.lifecycle.heartbeat import _window_memo_seen
    novel = _window_memo_seen(f"chat-stream:{chat_id}", lines,
                              session_id=session_id)
    if not novel:
        return False

    snippet_lines = ["## ── 当前对话近期流水 ──",
                     f"（{_stream_display_name(chat_id)}）"]
    if anchor_idx >= 0:
        new_after = len(msgs) - 1 - anchor_idx
        if new_after > 0:
            snippet_lines.append(
                f"↓ 我（{_me_name}）上次的发言在下面 ↓（其后有 {new_after} 条新消息，从那里接着看）")
        else:
            snippet_lines.append(
                f"↓ 我（{_me_name}）上次的发言是这条流里最新的一条 —— 之后没有任何新消息。")
    snippet_lines.extend(lines)
    snippet_lines.append("## ── /当前对话近期流水 ──")
    history.append({
        "role": "user",
        "content": "\n".join(snippet_lines),
        "_sys_tool": "chat_stream",
    })
    return True


def _stream_display_name(chat_id: str) -> str:
    """对话流的人类可读名（注入块的标注）。私聊/语音有语义名，群回退短 id。"""
    if chat_id == "voice_local_speaker":
        return "语音对话"
    if chat_id.startswith("ou_"):
        return "私聊"
    try:
        import sqlite3 as _sql

        from domain.messages import _ensure_schema, messages_db_path

        _ensure_schema()
        conn = _sql.connect(str(messages_db_path()))
        row = conn.execute(
            "SELECT chat_type FROM messages WHERE chat_id = ? LIMIT 1",
            (chat_id,),
        ).fetchone()
        conn.close()
        if row and row["chat_type"] == "dm":
            return "私聊"
    except Exception:
        pass
    return chat_id[:16]


def _redrive_or_backoff_after_failure(instance_id: str, affair_id: str) -> None:
    """wake 失败释放后的决策：有限次立即重驱，超过上限转事件指数退避。

    2026-11-12 61s 卡顿案收尾：原状=失败释放后 due 事件只能等 60s 网格
    tick（当晚实锤——knock 早 tick 撞在锁释放前 2 秒上，1617 干等 61s），
    且每 60s 无退避地重试。规则两级：
      - 连续失败 ≤3：立即重驱（本人开口撞上失败释放的 race 时此刻重驱=秒回；
        快速失败型被 3 次上限封死）
      - 超过 3：接线 delay_pending_events（设计文档 5.5/22.1 的失败退避，
        函数 11-06 建成起生产零接线——「每分钟重试」的既定修法在此落地）
        → 指数退避 2/4/8…60min，fire_at SQL 守卫令退避窗口对 cron 隐身，
        网格 tick 到期自然捞起；本人再开口=新事件→knock→立即唤醒。
    成功释放即清零计数（见调用方）。
    """
    try:
        from domain.lifecycle.events import pop_due_events, delay_pending_events
        due = pop_due_events(limit=20)
        if not due:
            return
        streak = _wake_fail_streak.get(instance_id, 0)
        if streak < _WAKE_FAIL_REDRIIVE_MAX:
            logger.info(
                "wake failed: redrive %d/%d due=%d for %s",
                streak + 1, _WAKE_FAIL_REDRIIVE_MAX, len(due), instance_id,
            )
            # instance_id 通过 ContextVar(已 set) 传递,无需显式 kwarg
            wake_digital_life(affair_id, reason=due[0].get("kind", "timer"),
                              pending_events=due)
        else:
            n = delay_pending_events(due)
            logger.info(
                "wake failed x%d: %d due events -> exponential backoff for %s",
                streak, n, instance_id,
            )
    except Exception as exc:
        logger.debug("wake failure redrive/backoff scan failed: %s", exc)


def wake_digital_life(
    affair_id: str,
    reason: str,
    extra: str = "",
    pending_events: Optional[List[Dict[str, Any]]] = None,
) -> dict:
    """唤醒 digital life：设置状态 + 构建 prompt + 启动 agent。

    Args:
        affair_id: 生命 affair ID
        reason: 唤醒原因 (timer/routine/message/initiative/boredom)
        extra: 额外提示信息
        pending_events: 当前所有待处理事件列表
    """
    global _wake_in_progress

    # 优先取 ContextVar（fan_out 跨实例生成事件时已 set_current_instance_id）；
    # fallback 到 env。历史上只用 os.environ，导致 fan_out 调 wake_digital_life 时
    # 持有的是 sender 进程的 env（而非 target），inst_lock 锁错对象、信号也写错队列。
    try:
        from infrastructure.config import get_app_instance_id
        instance_id = get_app_instance_id() or ""
    except Exception:
        instance_id = os.environ.get("DIGITAL_LIFE_INSTANCE_ID", "")
    inst_lock = _get_instance_lock(instance_id)

    if not inst_lock.acquire(blocking=False):
        # 僵尸 wake 检测:已有 wake 跑了 WAKE_ZOMBIE_SECONDS 还没释放 → 抢占 lock。
        # 防止一次 GLM 异常拖住整实例 N 小时(历史 alpha 8 小时卡死案例)。
        started_at = _wake_in_progress.get(instance_id, 0)
        now = time.time()
        if started_at and (now - started_at) > WAKE_ZOMBIE_SECONDS:
            logger.warning(
                "wake_digital_life: existing wake for %s appears stuck (%.0fs > %ds) — hijacking lock",
                instance_id, now - started_at, int(WAKE_ZOMBIE_SECONDS),
            )
            try:
                inst_lock.release()
            except RuntimeError:
                pass  # 已被其他持有者释放,忽略
        else:
            logger.warning("wake_digital_life skipped — another wake is in progress for %s", instance_id)
            return {"woke": False, "reason": "skipped_concurrent"}

    _wake_in_progress[instance_id] = time.time()
    logger.info(
        "WAKE_LOCK_ACQUIRED instance=%s affair=%s reason=%s zombie_seconds=%d",
        instance_id, affair_id[:8], reason, int(WAKE_ZOMBIE_SECONDS),
    )
    _wake_result_ok: bool | None = None
    try:
        result = _wake_digital_life_inner(affair_id, reason, extra, instance_id=instance_id, pending_events=pending_events)
        _wake_result_ok = not (isinstance(result, dict) and result.get("error"))
        return result
    except Exception as exc:
        _wake_result_ok = False
        raise
    except BaseException as exc:
        # 错误契约补全（2026-12-05 僵尸会话案）：取消类异常（BaseException 族）
        # 不在 Exception 捕获面内——旧行为 result_ok=None 且全程零 traceback，
        # turn 死得无声无息，会话对一切新输入装死。这里只记录不吞：判败进
        # 红驱 + 留全栈，异常原样上抛维持语义。
        _wake_result_ok = False
        logger.exception(
            "wake_digital_life: non-Exception escape (%s) — turn died silently, "
            "affair kept RUNNING until liveness rollback",
            type(exc).__name__,
        )
        raise
    finally:
        _wake_in_progress.pop(instance_id, None)
        inst_lock.release()
        logger.info(
            "WAKE_LOCK_RELEASED instance=%s affair=%s result_ok=%s",
            instance_id, affair_id[:8], _wake_result_ok,
        )
        # Fast-path: wake 刚释放 lock,可能有被 skipped_concurrent 的 immediate 消息
        # 留在 due 队列里。立刻扫一次 due 队列把延迟从"60s cron tick"降到"几秒"。
        # 软消息已被 debounce 累积成 30s batch event,这里只会 pick up 立刻到期的。
        # 防止 recursive wake 无限循环:hover guard 一次扫完就清,不再触发新 fast-path。
        #
        # 失败分支（2026-11-12 61s 卡顿案改制）：失败不再是"什么都不做等网格"，
        # 由 _redrive_or_backoff_after_failure 接管——≤3 连败立即重驱（用户开口
        # 撞上失败释放 race 时秒回），超限接线 delay_pending_events 指数退避。
        # （旧注释"退避 timer 已设"的前提不成立——_rollback_to_blocked 的
        # WaitIntent 退避已废弃，delay_pending_events 此前生产零接线。）
        if _wake_result_ok is not True:
            _wake_fail_streak[instance_id] = _wake_fail_streak.get(instance_id, 0) + 1
            logger.debug("wake fast-path skipped (wake failed) for %s", instance_id)
            _redrive_or_backoff_after_failure(instance_id, affair_id)
        else:
            _wake_fail_streak.pop(instance_id, None)
            try:
                from domain.lifecycle.events import pop_due_events
                due_after = pop_due_events(limit=3)
                if due_after:
                    logger.info("wake fast-path: %d due events after release, re-waking for %s",
                                len(due_after), instance_id)
                    # instance_id 通过 ContextVar(已 set) 传递,无需显式 kwarg
                    wake_digital_life(affair_id, reason=due_after[0].get("kind", "timer"),
                                      pending_events=due_after)
            except Exception as exc:
                logger.debug("wake fast-path scan failed: %s", exc)


def _render_workspace_intro(instance_id: str, my_projects: list | None = None) -> str:
    """Render the "your workspace" prompt section.

    精简版（2026-12-01，768→~380 字符）：一个用途一行、绝对路径只出现一次
    （默认产出目录——跨工具传文件需要它，其余全相对）、三层概念一行、
    项目只在真有项目时展开（空态不输出「还没参与」占位行）。
    子目录结构模型用 terminal ls 自查（实测已熟练）。
    """
    try:
        from domain.project.loader import load_all_projects
        all_projects = load_all_projects()
        mine = []
        if not my_projects:
            for pid, cfg in all_projects.items():
                if cfg.status != "active":
                    continue
                if cfg.get_position_for_instance(instance_id):
                    mine.append((pid, cfg))
        else:
            mine = my_projects if my_projects and isinstance(my_projects[0], tuple) else []

        # 只读展示（设计书 v0.2 §8.3）：only_probe=True 只解析不 mkdir，
        # wake 注入不应有文件系统副作用，也不能抢跑 tool 层建目录。
        from infrastructure.config import get_workspace_dir
        _ws = get_workspace_dir(instance_id, only_probe=True)
        ws_display = str(_ws)

        lines = [
            "### 我的工作空间\n",
            f"产出目录（terminal/execute_code 默认 cwd）：`{ws_display}`"
            "——产出物都写这里；下方相对路径以根＝本目录上两级为基准",
        ]
        if mine:
            # 项目层规则只在真参与项目时出现（1201 zhp：没项目的实例教项目层=怪）
            lines.append(
                "参与的项目：" + "、".join(f"`projects/{pid}/`（{cfg.name}）" for pid, cfg in mine)
                + "——项目产出进对应 `projects/<pid>/`（code/docs/memory/skills），跨项目通用资产放 `shared/`"
            )
        lines.append(
            "约束：不写 domain/infrastructure/config 源码、不新建顶层目录；"
            "装工具/技能走 register_tool/register_skill"
        )
        lines.append("参考（只读）：docs/architecture/、CLAUDE.md")
        # 本机 CLI 索引已拆独立稳块（_sys_tool=cli_index，见 wake 组装稳区），
        # 不再混入 workspace——身份/能力/状态三层各自成块。
        return "\n".join(lines)
    except Exception:
        return ""


def _wake_digital_life_inner(
    affair_id: str,
    reason: str,
    extra: str = "",
    instance_id: str = "",
    pending_events: Optional[List[Dict[str, Any]]] = None,
) -> dict:
    # 设置线程级实例上下文 FIRST（B根治 #3627 系列, 2026-09-18）：
    # load_runtime_dotenv 的路径解析（_get_instance_secrets_path）依赖实例上下文。
    # 旧顺序先加载后设上下文 → 每次唤醒都用"环境继承的旧实例"凭据 FORCE 覆写共享
    # os.environ，多实例交错时 FEISHU_APP_SECRET（末写者赢）与 FEISHU_APP_ID
    #（setdefault 首写者粘住）来源不同步 → app_id(A)+secret(B) 错配（40013）。
    _ctx_token = None
    if instance_id:
        try:
            from infrastructure.config import set_current_instance_id, reset_current_instance_id
            _ctx_token = set_current_instance_id(instance_id)
        except Exception:
            pass

    # 确保环境变量已加载（后台线程可能晚于主进程加载）。
    # 必须在实例上下文设置之后：加载的才是"当前唤醒实例"自己的 secrets.env。
    try:
        from infrastructure.config import get_runtime_env_path, get_runtime_home
        from infrastructure.ai import load_runtime_dotenv

        load_runtime_dotenv(runtime_home=get_runtime_home(), project_env=get_runtime_env_path())
    except Exception:
        pass

    try:
        return _wake_digital_life_inner_safe(affair_id, reason, extra, pending_events, instance_id=instance_id)
    finally:
        if _ctx_token is not None:
            try:
                from infrastructure.config import reset_current_instance_id
                reset_current_instance_id(_ctx_token)
            except Exception:
                pass


def _wake_digital_life_inner_safe(
    affair_id: str,
    reason: str,
    extra: str = "",
    pending_events: Optional[List[Dict[str, Any]]] = None,
    *,
    instance_id: str = "",
) -> dict:
    # ⚠ 诊断日志[wake入口]：群消息穿透排查用。零行为变更。
    # 这里能看到 wake 收到的 pending_events 长度（实例下 _route_to_life / tick / fast-path 不同源）
    _pct = len(pending_events) if isinstance(pending_events, list) else None
    logger.info(
        "WAKE_BEGIN affair=%r reason=%s instance=%s pending_events=%s "
        "pending_event_ids=%s",
        affair_id, reason, instance_id,
        _pct if _pct is not None else "None",
        [e.get("event_id") for e in pending_events] if isinstance(pending_events, list) else None,
    )

    # 毫秒账开账（2026-12-23 zhp「毫秒级的账，没有日志没法去优化」）：从认出这件事
    # 开始记，一段一段往下记，最后在 `wake legs` 一行里落全。
    from . import wake_legs as _wake_legs
    _ledger = _wake_legs.start(
        instance_id,
        event_ids=[e.get("event_id") for e in (pending_events or [])
                   if isinstance(e, dict) and e.get("event_id")],
        event_ts=_wake_legs.earliest_event_ts(pending_events),
    )

    init_db()

    # 收尾段引用的审计句柄必须在任何早退路径前就绑定（2026-11-16 实案：
    # 零凭据分支在 wake_ctx/_wake_id_token/_session_id_token 赋值前
    # return summary → finally 段 `if wake_ctx is not None` 等直接
    # UnboundLocalError，worker exit=1 崩溃循环——服务 worker 每 10s
    # 拉起重炸一遍）。
    wake_ctx = None
    _wake_id_token = None
    _session_id_token = None

    # P0-2 fix: scheduler 启动初期(每 tick first-run 用 once-flag)强制跑 backfill。
    # 之前 backfill 只在 unified_recall 内部首次调用时跑; 如果某次 tick 没有
    # 触发 recall(比如纯定时器唤醒), 旧切片的 authority/phase/permanence 就不会
    # 被修正(rules authority 一直 0.5 不是 1.0)。
    try:
        from domain.memory.memory.recall.unified.migration import (
            backfill_slice_fields_if_needed,
        )
        backfill_slice_fields_if_needed()
    except Exception:
        pass  # 启动期间 backfill 失败不阻塞 tick

    # 重置 exec 调用计数器
    try:
        from interfaces.tools.code_execution_tool import reset_exec_counter
        reset_exec_counter()
    except Exception:
        pass

    # 设置群聊回复上下文 + conversation_id 上下文（如果是因为消息唤醒）
    try:
        import importlib
        action_tools = importlib.import_module("interfaces.tools.action_tools")
        set_group_reply_context = action_tools.set_group_reply_context
        set_dm_reply_context = action_tools.set_dm_reply_context
        # 清掉 reply context，避免上轮 wake 残留污染本轮
        # set_*_reply_context("") 通过 _REPLY_CONTEXT[iid][*]="" 显式标记"无"
        # 读取层用 .get() or _*_REPLY_CHAT_ID，空串会被 fallback 吃掉，
        # 因此同时把全局变量也清空（per-instance 隔离在另一个 dict key）
        if reason in ("message", "group_message") and pending_events:
            for ev in pending_events:
                if ev.get("kind") in ("message", "group_message"):
                    chat_id = ev.get("payload", {}).get("chat_id", "")
                    if chat_id:
                        if reason == "group_message":
                            set_group_reply_context(chat_id)
                            set_dm_reply_context("")  # 清 DM 污染
                            action_tools._DM_REPLY_CHAT_ID = None
                            logger.info("Set group reply context: chat_id=%s (dm cleared)", chat_id)
                        else:
                            set_dm_reply_context(chat_id)
                            set_group_reply_context("")  # 清 group 污染
                            action_tools._GROUP_REPLY_CHAT_ID = None
                            logger.info("Set DM reply context: chat_id=%s (group cleared)", chat_id)
                        try:
                            from domain.lifecycle.runtime_context import set_current_conversation_id
                            set_current_conversation_id(chat_id)
                            logger.debug("Set conversation_id context: %s", chat_id)
                        except Exception:
                            pass
                    break
    except Exception:
        pass

    # 三态收条-态 2: wake 真正启动 → 撤所有 ✅ 加 🤔
    # 不在 emit_event 后立即调(那时还没真跑 LLM,切换太快),在 wake_inner 入口调。
    if reason in ("message", "group_message"):
        try:
            from application.ingress.reaction_state import mark_all_processing_sync
            mark_all_processing_sync()
        except Exception:
            pass

    # 记录心跳（维持时间戳，供自然醒等逻辑参考）
    try:
        record_heartbeat(
            woke_affair_id=affair_id,
            notes=f"wake_reason={reason}",
        )
    except Exception as e:
        logger.debug("Failed to record heartbeat: %s", e)

    # 打点：开场杂项（init_db/backfill/reply context/心跳）走完——
    # 剩下的 begin 段就是「续接判定 + 提示词渲染」，两段分开才看得出该压谁。
    _ledger.mark("ctx")

    # 计算睡眠时长，传给 prompt 构建器区分"深度睡眠醒来"和"短暂休息继续"
    sleep_minutes = 0
    previous_wait_intent = None
    try:
        from domain.lifecycle.affairs.runtime import get_wait_intent
        _intent = get_wait_intent(affair_id)
        previous_wait_intent = _intent
        if _intent and _intent.blocked_at:
            from domain.lifecycle.clock import now_dt, parse_iso
            elapsed = (now_dt() - parse_iso(_intent.blocked_at)).total_seconds()
            sleep_minutes = max(0, elapsed / 60)
    except Exception:
        pass

    # 构建唤醒 prompt（先构建，不更新状态——agent 失败时不留副作用）
    # 窗口 memo 的 session 域键（2026-12-02 去重改制）：prompt 构建先于 session
    # 定案，这里提前判一次续接——续接沿用旧 id（memo 跨轮去重生效）；非续接给
    # 一次性新键（memo 重置=新会话首轮整块窗口引导）。
    # 2026-12-23：一次唤醒只判一次续接，结果往下传（原来这里判一次、下面定
    # session 又判一次——每次都要摸一遍内存表 + 兜底 DB 查询）。
    try:
        prev_sid = _check_continuation(instance_id)
    except Exception:
        prev_sid = None
    try:
        _memo_sid = prev_sid or f"fresh:{time.time_ns()}"
    except Exception:
        _memo_sid = None
    action_prompt, ref_context, covered_event_ids, note_block = build_wake_prompt(reason, extra=extra, pending_events=pending_events,
                                    sleep_minutes=sleep_minutes, status="BLOCKED",
                                    session_id=_memo_sid)
    _pe_n = len(pending_events) if isinstance(pending_events, list) else 0
    _branch = (
        "single_event_inline" if _pe_n == 1
        else ("multi_event_list" if _pe_n >= 2 else "ZERO_EVENTS_pseudo_multi")
    )
    logger.info(
        "WAKE_PROMPT_BUILT reason=%s sleep_minutes=%.1f pending_events=%d "
        "branch=%s covered_event_ids=%s action_prompt_head=%r",
        reason, sleep_minutes, _pe_n, _branch, list(covered_event_ids),
        (action_prompt[:100] + "…") if len(action_prompt) > 100 else action_prompt,
    )
    _ledger.mark("begin")      # 打点：认领→提示词搭好
    logger.info("Waking digital life: reason=%s, affair=%s", reason, affair_id)
    # 设置事务上下文
    set_current_affair(affair_id)
    try:
        from domain.lifecycle.runtime_context import set_current_wake_reason
        set_current_wake_reason(reason)
    except Exception:
        pass

    # 设置当前事件来源 chat_id（消息事件 payload 携带；非消息事件为空）
    # agent._append_message 自动读此 ContextVar 并写入 messages.chat_id 列
    # send_message 在模型未显式指定 chat_id 时用它做 fallback
    # ⚠ 多事件挤压时收集**全部去重后的 chat**（如 [群消息, 私聊, 私聊]
    # → {群, 私聊}）——chat_stream 会为每个事件源 chat 注入流水，
    # 否则私聊语境缺失、回复时被关卡二拦一轮。
    _wake_chat_ids: list[str] = []
    _seen_chat_ids: set[str] = set()
    if pending_events:
        for ev in pending_events:
            payload = ev.get("payload") or {}
            cid = payload.get("chat_id") or ""
            # Fallback: awaiting_reply 类无 chat_id 但有 channel
            # 形如 "feishu:dm:oc_xxx" / "lark:group:oc_xxx" → 抽尾部 oc_xxx
            # （同时认现用 feishu: 与历史存量 lark: 前缀）
            if not cid:
                chan = payload.get("channel") or ""
                if chan.startswith(("feishu:", "lark:")):
                    parts = chan.split(":", 2)
                    if len(parts) >= 3 and parts[2].startswith("oc_"):
                        cid = parts[2]
            if cid and cid not in _seen_chat_ids:
                _seen_chat_ids.add(cid)
                _wake_chat_ids.append(cid)
    _wake_chat_id = _wake_chat_ids[0] if _wake_chat_ids else ""
    _chat_token = None
    _platform_token = None
    # 收集本 wake 的图片附件（2026-11-06 ⑤图片直传）：消息事件 payload 的
    # attachments 里 kind=image 且带本地 path 的条目。是否真直传由
    # agent._chat 按型号支持度判定（vision_inline.should_inline）；
    # 不支持时这里收了也不影响——事件文字提示行照旧，sense_image 兜底。
    _images_token = None
    try:
        _wake_images: list[dict] = []
        for ev in pending_events:
            for _att in ((ev.get("payload") or {}).get("attachments") or []):
                if (isinstance(_att, dict) and _att.get("kind") == "image"
                        and str(_att.get("path") or "").strip()
                        and _att not in _wake_images):
                    _wake_images.append(_att)
        if _wake_images:
            from domain.lifecycle.runtime_context import set_current_event_images
            _images_token = set_current_event_images(_wake_images)
    except Exception:
        pass
    try:
        from domain.lifecycle.runtime_context import set_current_event_chat_id, reset_current_event_chat_id
        _chat_token = set_current_event_chat_id(_wake_chat_id)
    except Exception:
        pass

    # 检测 reply_channel：快捷键来源的 perception_signal 带 reply_channel=voice，
    # 表示回复应走本地 TTS（而非飞书）。设 event_platform=voice 让 send_message
    # 默认 channel 路由到 voice:speaker。
    if pending_events:
        for ev in pending_events:
            _payload = ev.get("payload") or {}
            _rc = _payload.get("reply_channel") or ""
            if _rc == "voice":
                try:
                    from domain.lifecycle.runtime_context import set_current_event_platform
                    _platform_token = set_current_event_platform("voice")
                except Exception:
                    pass
                # voice wake 启动：旧管道残留作废已收口 master（2026-11-09 播报
                # 体系收口）——worker 队列/代数退役，用户开口的打断（barge-in/
                # speech-start）已设 master 清空水位，旧 turn 在飞段在收货点
                # 丢弃；本 turn speak 之后入队天然越过水位。
                break

    # 启动 AIAgent
    summary = {
        "woke": True,
        "reason": reason,
        "affair_id": affair_id,
    }
    _session_db = None
    session_id = ""
    try:
        from infrastructure.ai import AIAgent, SessionDB, load_runtime_config, parse_reasoning_depth, resolve_runtime_provider

        # load_runtime_config() 内部自动解析到当前实例的 apps/<id>/config/app.yaml
        # 不要传 get_runtime_config_path()——那是已废弃的 data/config.yaml 路径，
        # 实例配置迁移到 config/app.yaml 后该文件不再存在，传进去会让实例层被跳过、model 解析为空。
        try:
            _cfg = load_runtime_config()
        except Exception as e:
            logger.warning("Failed to load runtime config: %s", e)
            _cfg = {}

        model_cfg = _cfg.get("model", {})
        if isinstance(model_cfg, str):
            model = model_cfg
        elif isinstance(model_cfg, dict):
            model = model_cfg.get("name") or model_cfg.get("default") or ""
        else:
            model = ""

        # Provider 解析
        _ledger.mark("session:cfg")   # 细分点：配置读表 → provider 解析
        try:
            runtime = resolve_runtime_provider(
                requested=os.getenv("DIGITAL_LIFE_INFERENCE_PROVIDER"),
                config=_cfg,
            )
        except Exception as exc:
            logger.error("Failed to resolve runtime provider: %s", exc)
            summary["error"] = str(exc)
            _rollback_to_blocked(affair_id)
            return summary

        # 这个人的思考深度（agent.reasoning_depth，三层合并）——首轮速答之后的
        # 每次调用就按它
        reasoning_config = parse_reasoning_depth(_cfg)

        # 来自实例 app.yaml 的 agent.max_turns（ConfigCenter「实例配置 → 任务策略」编辑）；
        # 没配置时默认 200——90 会让"一页制作+检查"型长任务频繁撞上限截断
        # （2026-11-06 生产实锤：042 制作师 3h40min 被截断 4 次，每次续跑都要
        # 重新确认进度，截断本身成了最大的时间浪费）。
        max_iterations = int(_cfg.get("agent", {}).get("max_turns") or 200)

        # 主动探索的空闲锚 = 事务最近一次状态变化（下面的 update_affair 会刷新
        # updated_at），不再另有"醒来即标记活动"一步（2026-11-27 精力系统拆除）。
        _ledger.mark("session:affair")   # 细分点：配置/provider/max_turns 走完
        clear_wait_intent(affair_id)
        update_affair(affair_id, status=AffairStatus.RUNNING)
        logger.info(
            "AFFAIR_TRANSITION affair=%s instance=%s BLOCKED→RUNNING reason=%s",
            affair_id[:8], instance_id, reason,
        )

        # 事务 ID：延续（上轮结束 <15min）则复用上轮 session；否则新建。
        # 续接判定沿用上面 prompt 构建前那一次的结果（同一 wake 判一次就够）。
        is_continuation = bool(prev_sid)
        session_id = prev_sid if is_continuation else make_wake_session_id(reason)
        logger.info(
            "WAKE_SESSION instance=%s session_id=%s is_continuation=%s",
            instance_id, session_id, is_continuation,
        )
        from infrastructure.config import set_current_session_id
        _session_id_token = set_current_session_id(session_id)

        # 睡前提示卡不再在这里重新武装（2026-12-12 zhp）：弹不弹卡改由 rest 自己看
        # 「模型可见上下文里有没有卡」判定（action_tools._should_show_pre_rest_card）。

        # Auto-consume events that the wake prompt inlines or resolves.
        # heartbeat returns covered_event_ids: the events whose content was inlined
        # into the prompt. Consume them now; roll back on LLM failure.
        auto_consumed_eids: list[int] = []
        for eid in covered_event_ids:
            try:
                from domain.lifecycle.events import consume_event
                consume_event(eid, session_id=session_id)
                auto_consumed_eids.append(eid)
                logger.info(
                    "WAKE_AUTO_CONSUME event_id=%d session_id=%s caller=covered_event_ids",
                    eid, session_id,
                )
            except Exception:
                pass

        # Session DB
        try:
            _session_db = SessionDB()
        except Exception:
            pass

        # 人设：LIFE_PERSONA.md 作为 identity layer
        # 生命周期提示通过 ephemeral_system_prompt 注入（API-call 时追加）
        # 「我的嘴」一句按运行体工具面渲染（实例=send_message，服务型=
        # 业务注册的发言工具）——提示词与工具面同一事实源。
        _l4_lifecycle = ""
        try:
            from domain.identity.system_prompts import render_l4_lifecycle
            from infrastructure.extension import resolve_speech_tool

            _l4_lifecycle = render_l4_lifecycle(
                resolve_speech_tool(instance_id or "", "send_message")
            )
        except Exception:
            pass
        # 服务级 L4 覆盖（存在则整段替换引擎默认）
        if instance_id:
            try:
                from domain.identity.agent_definition import read_l4
                _l4_override = read_l4(instance_id)
                if _l4_override and _l4_override.strip():
                    _l4_lifecycle = _l4_override
            except Exception:
                pass
        _persona = ""
        try:
            from domain.memory.context.selectors.persona import load_life_persona, MISSING_LIFE_PERSONA
            raw = load_life_persona(instance_id or None).strip()
            if raw and raw != MISSING_LIFE_PERSONA:
                _persona = raw
        except Exception:
            pass

        # 技能缩印 / CLI 索引 / 工作空间介绍：三块都是「读一堆文件、跑一堆 which」
        # 的只读取料，彼此无依赖。2026-12-23 zhp「很多查询可以并行去查，查完一起
        # 组装」——不再在这里当场算，改成把取料函数交给下面的并行池，
        # 和经历流/社交/日程/待办一起扇出（原来串行算，光技能索引就要读 N 个
        # SKILL.md、CLI 索引要跑 20 次 which）。
        def _skill_block(_ctx) -> str:
            # 技能缩印：独立稳块注入（不再拼入 system prompt）——2026-12-02 zhp 拍板：
            # system prompt 只留身份层（L4+人格+附加指令），能力索引各自独立 sys 块。
            try:
                from interfaces.skills import render_skill_index
                return render_skill_index(instance_id)
            except Exception:
                return ""

        def _cli_block(_ctx) -> str:
            # 本机 CLI 索引（元理①「知道有什么」）：语法面仍靠 --help 现场发现。
            try:
                from domain.capability.cli_index import render_cli_index_line
                return render_cli_index_line()
            except Exception:
                return ""

        def _workspace_block(_ctx) -> str:
            return _render_workspace_intro(instance_id or "")

        # 项目职责已从 SYS prompt 移除 —— 合并到 todos 面板渲染(render_my_board 注入
        # 项目分组头时附带「岗位 / 协作者 / 目标」一行)。语义更干净:
        #   项目存在 ⟺ 待办里有它的任务; 没待办 = 项目"结项" → 职责/目标也从 prompt 消失
        # 完整项目档案(论断/KPI/节奏)按需调 sense_project_detail。

        # 服务级附加指令（overlay EXTRA_PROMPT.md）——存在则追加到 system prompt 尾部
        _extra_prompt = ""
        try:
            from domain.identity.agent_definition import read_extra_prompt
            _extra_prompt = read_extra_prompt(instance_id or "")
        except Exception:
            pass

        # 工作空间介绍 — 不再拼入 _full_system，改走并行池取料、按 sys_tool 注入
        # （取料函数见上 _workspace_block）。

        # _full_system = 纯身份层：L4 + persona (+ 服务级附加指令)。
        # 技能缩印/CLI 索引已拆独立稳块（见下方稳区注入）。
        _full_system = "\n\n".join(
            p for p in [_l4_lifecycle, _persona, _extra_prompt] if p
        )

        # 工具让路策略（spec 008 慢工具让路）：与 LLM 节点抢占共用
        # response_policy.preempt_kinds；读失败不拦唤醒（读取点自身兜底）。
        # 这个功能不动系统提示（zhp 2026-12-18）：回执和结局消息自己说清楚。
        _tool_yield_policy = None
        try:
            from domain.lifecycle.response_policy import load_tool_yield_policy

            _tool_yield_policy = load_tool_yield_policy(instance_id or "")
        except Exception:
            logger.debug("tool yield policy load failed", exc_info=True)

        # 零凭据体验兜底（2026-11-10 体验走查 B 群实锤）：跳过引导的普通用户
        # 发消息会石沉大海（无回复/无错误/无指路）——不发起注定失败的 LLM 调用。
        # 2026-11-11 zhp「新手引导=两页提示卡」定稿：对话式出生引导（序章直出
        # 出生语+brain_form 卡）整体退役——壳首启改挂提示卡指路系统设置，这里
        # 只在「人类说了话」（message/group_message）时以 TA 口吻诚实回一句
        # （不假装智能）；系统性唤醒（birth 等）静默收权回滚，开场白是提示卡的活。
        # 走 resolve 失败同款 summary+rollback 收尾。
        if not str((runtime or {}).get("api_key") or "").strip():
            if reason in ("message", "group_message"):
                try:
                    from domain.lifecycle.onboarding import honest_no_brain

                    honest_no_brain(instance_id or "")
                except Exception:
                    logger.warning("no-credential onboarding reply failed", exc_info=True)
            summary["error"] = "model credentials missing"
            _rollback_to_blocked(affair_id)
            return summary

        # 型号接线（2026-11-11 实锤根修）：跟随系统默认的实例 model_cfg.name
        # 恒空（型号在解析结果 runtime["model"] 里）——只看原始配置会让
        # _can_call_llm 误判「未配置模型」，实测端点明明全通。显式配置优先，
        # 空则落解析结果。
        model = model or str(runtime.get("model") or "")

        # L4 需要精简工具集，避免模型被48个工具淹没而只发文字
        from infrastructure.config import get_tool_whitelist
        agent = AIAgent(
            model=model,
            api_key=runtime.get("api_key"),
            base_url=runtime.get("base_url"),
            provider=runtime.get("provider"),
            api_mode=runtime.get("api_mode"),
            max_iterations=max_iterations,
            reasoning_config=reasoning_config,
            first_call_depth=FIRST_CALL_DEPTH,
            quiet_mode=True,
            platform="l4_wake",
            session_id=session_id,
            session_db=_session_db,
            enabled_toolsets=_enabled_toolsets_for_reason(reason),
            tool_whitelist=get_tool_whitelist(instance_id),
            skip_memory=True,
            instance_id=instance_id,
            # LLM 节点抢占仅单事件链路启用（zhp：多事件批量唤醒的合批/风暴
            # 延后本就是其调度语义，不抢占）；清单来自 response_policy 配置。
            preempt_kinds=(
                load_preempt_kinds(instance_id)
                if pending_events and len(pending_events) == 1
                else []
            ),
            # 工具让路不受「单事件」闸限制（spec 008）：那道闸是为「不掐断批量
            # 唤醒的在飞思考」设的；让路不掐任何调用，只是不再干等。
            tool_yield_policy=_tool_yield_policy,
        )
        # 抢占合并（2026-12-02 zhp 定案）：单事件抢占链路把本 wake 源事件挂到
        # agent——LLM 思考阶段被取消重拼时，与新到同类事件合并为一条重新投递
        # （合并在取消点完成，零延迟；合批窗退役的老问题=按时间窗等，不复辟）。
        agent._wake_source_event = (
            pending_events[0]
            if pending_events and len(pending_events) == 1
            else None
        )
        try:
            agent.session_log_file = agent.logs_dir / make_wake_session_log_filename(session_id)
        except Exception:
            pass

        # Start a new audit wake (dual-write alongside legacy session_db).
        # 把 _full_system(L4_LIFECYCLE_PROMPT + persona + skill_index)全文
        # 直接放进 audit meta system_prompt_text,
        # 而非依赖 agent.py record_system_prompt(那个只在 system_message 非空时跑,
        # continuation session 走 system_for_agent=None 会跳过,导致前端"完整输入"
        # 只能走 persona_loader fallback,而后者只读 LIFE_PERSONA.md 文件不含 L4
        # 生命周期说明 → 用户看到"system prompt 没拼生命周期说明")。
        # 直接存全文:前端回放永远和 model 实际看到的一致。
        wake_ctx = None
        _wake_id_token = None
        try:
            from infrastructure.persistence.instance import get_audit
            from infrastructure.persistence.instance.wake_context import WakeContext
            audit_meta: dict[str, Any] = {
                "trigger_type": reason,
                "trigger_chat_id": _wake_chat_id or "",
                "model_id": model or "",
                "system_prompt_ref": f"instance:{instance_id}",
                "system_prompt_text": _full_system or "",
            }
            wake_ctx = WakeContext.start(get_audit(instance_id), meta=audit_meta, session_id=session_id)
            agent.audit_ctx = wake_ctx
            agent.wake_id = wake_ctx.wake_id
            # 把当前 wake_id 挂到 contextvar —— mid-session 注入靠它精确归属到本 wake，
            # 而不是靠 ended_at IS NULL 猜（失败 wake 的 ended_at 曾因异常被吞而留 NULL，
            # 导致下一条消息的注入错挂到上一组失败 wake 上）。
            from domain.lifecycle.runtime_context import set_current_wake_id
            _wake_id_token = set_current_wake_id(str(wake_ctx.wake_id))
            logger.info("WakeContext started: instance=%s wake_id=%d seq=%d",
                        instance_id, wake_ctx.wake_id, wake_ctx.wake_seq)
        except Exception:
            logger.debug("Failed to start WakeContext — audit DB unavailable, continuing without", exc_info=True)

        # Mark wake entity recall memories as presented so mid-session
        # _inject_entity_recall doesn't re-inject them.
        try:
            from domain.lifecycle.heartbeat import get_presented_memory_ids
            wake_recall_ids = get_presented_memory_ids()
            if wake_recall_ids:
                agent.mark_memories_presented(wake_recall_ids)
        except Exception:
            pass

        agent_result = {}
        agent_error = None
        # 仪表:agent.run_conversation 是否真正启动过。一旦启动过,
        # auto_consumed_eids 的事件就已经 inline 进 prompt 被模型看见过了,
        # 失败回退不该 unconsume —— 否则在 "agent 跑了 55 轮 LLM 然后崩溃"
        # 这种场景下,事件被夺回 → 下次 wake 又 pop 出来 → 模型又看到了 → 又不
        # 回应 → 又崩溃 → 又夺回 ... 形成事实上的死循环 (awaiting_reply
        # 事件 1421 在 19:09-19:34 之间被复活 2 次, akka 1107 / 1109 两次 wake
        # 都是它,实测)。
        _agent_started = False
        # prev_history 策略（2026-11-30 经历流渲染器统一，取代旧的
        # 「continuation 拉 gap 折叠 + 新 session 空历史 + [我的最近经历] 注入」三套碎片）：
        #   经历流按时间保真度分档：T0 原文（跨 session，流认时间不认 session——
        #   跨场切断的衔接天然连贯）/ T1 个体折叠 / T1.5 当前时段 slot 行 /
        #   T2 已封时段 / T3 昨天日块，见 domain/memory/memory/experience/renderer.py。
        #
        # 2026-12-23 zhp「很多查询可以并行去查，查完一起组装」：前缀带各块都是一次
        # 只读取料（读文件/查库/跑 provider），彼此没有依赖——原来登记一块算一块，
        # 总耗时=相加（今天实测这里 1~2 秒）。现在统一进 wake_blocks 并行池：
        # 先扇出取料、再按**声明的顺序**拼（顺序=前缀缓存的稳定性，不能乱）。
        from . import wake_blocks as _wb
        from . import wake_legs as _legs

        _ledger.mark("session")     # 打点：会话/agent/审计就绪 → 开始取料
        _cur_ledger = _legs.for_current()
        _blk_ctx = _wb.BlockContext(
            instance_id=instance_id, session_id=session_id, reason=reason,
            session_db=_session_db,
        )

        def _exp_stream(_ctx) -> Any:
            import time as _time
            from domain.memory.memory.experience.renderer import render_experience_stream
            return render_experience_stream(_session_db, session_id, _time.time())

        def _ext_blocks(_ctx) -> list:
            from infrastructure import extension as _extension
            return list(_extension.run_wake_context_providers(instance_id, reason))

        _block_specs = [
            # (tag, 取料函数)；tag 空 = 只取料不注入（经历流的结果要拼进 T0 前）
            _wb.Block(note="experience_stream", render=_exp_stream),
            _wb.Block(tag="skill_index", render=_skill_block),
            _wb.Block(tag="cli_index", render=_cli_block),
            _wb.Block(tag="workspace", render=_workspace_block),
            _wb.Block(tag="social_context",
                      render=lambda c: _render_social_block(c.instance_id)),
            _wb.Block(tag="schedule", render=lambda _c: _render_schedule_block()),
            # 扩展 provider 可能给多块，按返回的 sys_tool 各自成块（保持 provider 顺序）
            _wb.Block(note="ext_context", render=_ext_blocks),
            _wb.Block(tag="my_context",
                      render=lambda c: _render_my_board_block(c.instance_id)),
        ]
        with (_cur_ledger.leg("assemble") if _cur_ledger is not None
              else _legs.leg("assemble")):
            _blk_results = _wb.run_blocks(_block_specs, _blk_ctx, ledger=_cur_ledger)
        _blk_by_note = {r.note or r.tag: r for r in _blk_results}
        _exp = _blk_by_note.get("experience_stream")
        exp = (_exp.body if _exp is not None and isinstance(_exp.body, dict)
               else {"raw_messages": [], "sys_blocks": []})
        prev_history = _patch_dangling_tool_calls(list(exp.get("raw_messages") or []))
        if is_continuation and not prev_history:
            is_continuation = False
            prev_history = []
        # 2026-11-01 修复：续轮也带 system。旧设计 None 的前提是
        # "历史里已有"——但 agent 组装 payload 时会剔除历史 system
        # （captured in wake meta, not as a turn），两个设计打架 →
        # 续轮 payload 从此没有人设/规则（dump 实证 0 条 system，
        # 行为漂移的隐藏根源）。重发一遍 system，历史旧 system 行
        # 组装时本来就被跳过，不会重复。
        system_for_agent = _full_system or None
        if is_continuation and prev_history:
            logger.info("Continuing session %s (%d prior messages)", session_id, len(prev_history))

        # ── 前缀带（铺在 T0 原文之前）：阅读序＝身份→环境→快照→压缩时间线→
        # 原文→事件。每块每 wake 只渲染一次、session 内恒定——占认知顶部
        # （primacy 注意区），又让逐轮增长的历史吃到完整前缀缓存。
        # 取料已在上面并行做完，这里只按声明顺序拼（顺序不变=前缀缓存不受影响）。
        _pre_ctx: list = []

        def _append_block(tag: str, body: Any) -> None:
            """按顺序拼一块：空内容跳过；content 必须是 str（扩展 provider 给 list 的另走）。"""
            if not body:
                return
            text = body if isinstance(body, str) else str(body)
            if not text.strip():
                return
            _pre_ctx.append({"role": "user", "content": text.strip(), "_sys_tool": tag})

        # 拼装按声明顺序走一遍（顺序就是上面 _block_specs 的次序，和改造前逐字一致：
        # 技能→CLI→工作区→社交→日程→扩展 provider→待办面板）。
        for _r in _blk_results:
            if _r.note == "experience_stream":
                continue                      # 经历流的结果要拼 T0 前，见下
            if _r.note == "ext_context":
                # 扩展唤醒上下文：业务层注册的 provider（tag 由 provider 自带）。
                # 语义不变——"本次唤醒的快照"，按 wake_seq 记账，查看器按事件回放。
                for _blk in (_r.body if isinstance(_r.body, list) else []):
                    try:
                        _content = str(_blk.get("content") or "").strip()
                        if not _content:
                            continue
                        _pre_ctx.append({
                            "role": "user",
                            "content": _content,
                            "_sys_tool": str(_blk.get("sys_tool") or "ext_context"),
                        })
                    except Exception as exc:
                        logger.debug("wake context provider block failed: %s", exc)
                continue
            if _r.tag:
                _append_block(_r.tag, _r.body)

        # ── 前缀带尾：现状参考 + 压缩时间线。经历流本质是「时间的压缩」，
        # 紧贴 T0 原文之上——昨天/时段/折叠（压缩）→ 原文（刚刚）→ 事件，
        # 时间梯度连续；ref_context（教训/实体记忆/未消费库存）属现状快照。
        # slow_ctx 不落 messages 表（agent._convert_user_to_tool R1：只进
        # audit），随 prev_history 仅存在于当轮 payload。
        if ref_context:
            _pre_ctx.append({"role": "user", "content": ref_context, "_sys_tool": "system_context"})
        _pre_ctx.extend(exp["sys_blocks"])
        # 协议头（2026-12-02 源头化）：前缀带经 _convert_user_to_tool 全转为
        # assistant/tool 对（缓存稳定形态），而 OpenAI/DeepSeek 协议要求非
        # system 首条必须 user——过去靠 agent 头守卫每次运行时插合成
        # 「接续」行（实例日志一天 240 次 WARNING，稳态意外）。改为组装期
        # 有意放置的稳定 opener：位置逐字恒定=前缀缓存顶部；工具索引块
        # （_inject_tool_index 找第一条 user）也稳定落这里。文案=一行真实
        # 导读（2026-12-02 zhp：原「接续上一段工作」无内容价值——告诉模型
        # 后面是系统注入的快照、事件在最后，才有用）。
        _pre_ctx.insert(0, {"role": "user",
                            "content": "（会话开场：以下先是我的稳定背景快照——技能/工具/日程/待办等系统注入，不用逐条回应；待处理的事件在最后。）"})
        prev_history[:0] = _pre_ctx

        # chat_stream：注入**全部事件源对话**的近期流水（去重）。
        #
        # 设计原则（2026-08-18 定稿）：注入跟随事件源，发送靠拦截兜底。
        #   - 消息类事件（message/group_message/perception_signal）唤醒：
        #     每个 pending 事件涉及的 chat（去重）各注入一块——多事件挤压
        #     （如群消息+私聊同时到）时两条流的语境都在，回复不被拦
        #   - awaiting_reply 唤醒：回复目标通道明确 → 注入该通道
        #   - timer/routine/initiative 唤醒：**无事件源 chat → 不注入**。
        #     模型要发消息时由 check_before_send 关卡二拦截（没看过的通道
        #     拦下来加载流水再发）——拦截机制本就是为这个场景设计的，
        #     注入侧不越权、不猜测（旧版 fallback 随机挑项目群冒充
        #     "当前对话"，反而绕过了 viewed 校验，已废）。
        #   - 数据源统一：messages.db（群）+ conversation_log（私聊/语音，
        #     旧实现只读 messages.db，私聊在数据源里为 0——已修复）
        # chat_stream：注入**全部事件源对话**的近期流水（去重）。
        #
        # 设计原则（2026-08-18 定稿）：注入跟随事件源，发送靠拦截兜底。
        #   - 消息类事件（message/group_message/perception_signal）唤醒：
        #     每个 pending 事件涉及的 chat（去重）各注入一块
        #   - awaiting_reply 唤醒：回复目标通道明确 → 注入该通道
        #   - timer/routine/initiative 唤醒：**无事件源 chat → 不注入**。
        #     （拦截机制 check_before_send 关卡二兜底，注入侧不越权不猜测）
        #   2026-12-02 zhp 收口改制：载体唯一化+会话域一次性+会话边界
        #   （会话内流水 T0 本就是完整流；实现与账本见
        #   _inject_chat_stream_block / _fetch_stream_msgs）。
        for _stream_chat_id in _wake_chat_ids:
            try:
                if _inject_chat_stream_block(_stream_chat_id, session_id, prev_history):
                    # 展示过 → 登记「本 session 已查看」（关卡二的 viewed 账本；
                    # session 续接继承桶，跳过注入的续轮无需重登）
                    try:
                        from domain.lifecycle.channel_views import mark_channel_viewed
                        mark_channel_viewed(_stream_chat_id)
                    except Exception:
                        logger.debug("channel_views mark failed for chat %s", _stream_chat_id[:16], exc_info=True)
            except Exception as exc:
                logger.debug("chat_stream injection failed for %s: %s", _stream_chat_id[:16], exc)

        # 无事件源 chat 的唤醒（timer/routine/initiative）：装配时注入本实例
        # 近期有真实往来的通道流水（2026-12-14 施工单二，zhp 拍板变体 A，
        # 机制与开关见 _inject_recent_traffic_chats）。
        if not _wake_chat_ids and reason in ("timer", "routine", "initiative"):
            try:
                _inject_recent_traffic_chats(reason, session_id, prev_history)
            except Exception:
                logger.debug("WAKE_INJECT_RECENT recent-chat injection failed",
                             exc_info=True)

        # social_feed: zhp 的近况(社交接管拉取的消息摘要) — 不触发 wake, 只是上下文
        try:
            from domain.social.store import render_social_feed
            from infrastructure.config import get_app_instance_id
            _iid_sf = get_app_instance_id() or ""
            sf_text = render_social_feed(_iid_sf, limit=30) if _iid_sf else ""
            if sf_text:
                prev_history.append({
                    "role": "user",
                    "content": sf_text,
                    "_sys_tool": "social_feed",
                })
        except Exception as exc:
            logger.debug("social_feed injection failed: %s", exc)

        # Persist continuation history to audit (real prior turns, only those
        # not tagged with _sys_tool — those are captured separately as
        # slow_ctx injections via agent._convert_user_to_tool).
        if wake_ctx is not None:
            try:
                real_continuation = []
                for m in prev_history:
                    if m.get("_sys_tool"):
                        continue  # slow_ctx, recorded separately
                    real_continuation.append(m)
                if real_continuation:
                    wake_ctx.record_continuation(real_continuation)
            except Exception:
                logger.debug("Failed to record continuation in audit", exc_info=True)

        _ledger.mark("history")     # 打点：经历流取料完 → 历史与上下文拼好

        def _run_agent():
            nonlocal agent_result, agent_error
            nonlocal _agent_started   # ← 关键仪表:agent 是否真正启动过
            try:
                _agent_started = True   # 标记:从这一行起,事件已被 inline 进 prompt
                _ledger.mark("pre")     # 打点：组装完 → 进 run_conversation（pre 段起点）
                agent_result = agent.run_conversation(
                    action_prompt,
                    system_message=system_for_agent,
                    conversation_history=prev_history or None,
                    is_continuation=is_continuation,
                    wake_reason=reason,
                    note_block=note_block,
                )
            except Exception as e:
                agent_error = e

        context = copy_context()
        # 2026-12-23：这里原来建了个 max_workers=1 的线程池，却从没 submit 过
        # （context.run 直接在调用线程上跑），是个空壳——删掉，别让人以为这里并行。
        try:
            context.run(_run_agent)
        except Exception as e:
            agent_error = e

        if agent_error:
            raise agent_error

        final_resp = agent_result.get("final_response") or ""
        if not final_resp.strip():
            logger.warning("Wake agent returned empty response — rolling back")
            summary["error"] = "empty_response"
            # ⚠ 2026-11-05 zhp 拍板：**事件消费回退整体取消**（一次机会语义）——
            # wake 抓到的事件（无论 agent 启动与否）失败后不再 unconsume、不再
            # delay 退避复活。事件已 auto-consume=终态，留在 events 表历史；
            # 「别老是重新拿出来消费」。历史背景：此前 unconsume+指数退避曾造成
            # 同一事件复活多轮空转烧 LLM（awaiting_reply 1421 假警报、重投 7 次）。
            # budget-gate 的 +5min 推迟保留——那是「还没投出」（限流），不是「投出失败」。
            if auto_consumed_eids:
                logger.info(
                    "wake failed (empty_response) — events NOT rolled back "
                    "(one-shot delivery, zhp 2026-11-05): %d event(s) stay consumed in history",
                    len(auto_consumed_eids),
                )
            _rollback_to_blocked(affair_id, reason="empty_response")
            return summary

        summary["agent_response"] = final_resp[:200]
        logger.info("Wake agent completed: reason=%s, %s", reason, summary["agent_response"][:80])
        # 健康监控：本轮 agent 成功 → 清零连续失败计数（健康自动恢复 ok）。
        try:
            _clear_wake_health_failure(instance_id)
        except Exception:
            pass

        # Agent 没显式调 rest() → 退出 RUNNING，但不再自动塞兜底 timer。
        # rest() 是 agent 的主动职责；这里只把状态归位，下一轮事件到来时
        # （消息/闹钟/作息）再自然 wake。系统不替 agent 做节奏决策。
        try:
            aff = get_affair(affair_id)
            if aff and aff.status == AffairStatus.RUNNING.value:
                update_affair(affair_id, status=AffairStatus.BLOCKED)
                logger.info("Agent ended without rest() — closing session, BLOCKED (no fallback timer)")
        except Exception:
            pass

    except Exception as e:
        # 429 / 网络 / agent crash：失败 → 事件放回队列 + 每个事件自带指数退避
        # （设计文档 5.5 / 22.1：闹钟只管「到没到点」，事件只管「有没有待处理」，
        # failure recovery 不是闹钟的事）。
        # auto-consumed 的事件先 unconsume，然后把所有 pending_events 按各自
        # resurrect_count 推到未来（首发 2 min，2/4/8/.../60 min），靠
        # pop_due_events 的 `fire_at <= now` 守卫让它们在退避窗口内对 cron 不可见。
        # 这从结构上杜绝「每分钟重复触发」——无论 429、网络断、LLM 抽风。
        is_llm_429 = "429" in str(e) or "Too Many Requests" in str(e)
        if is_llm_429:
            logger.warning(
                "Wake agent failed with 429 (token quota exhausted). Affair=%s — "
                "pending events will back off with per-event exponential delay",
                affair_id,
            )
        else:
            logger.exception("Wake agent failed: %s", e)

        summary["error"] = str(e)
        # 健康监控：连续失败到阈值才写 error flow event，让健康检查亮异常 + 显示原因。
        # GLM 偶发超时/429 是常态，单次不当告警；成功一次即清零（下次成功自动恢复）。
        try:
            _record_wake_health_failure(instance_id, str(e), is_429=is_llm_429)
        except Exception:
            pass
        # ⚠ 2026-11-05 zhp 拍板（与 empty_response 分支同步）：事件消费回退整体
        # 取消——失败不再 unconsume、不再 delay 退避复活（一次机会语义，历史
        # 留痕）。429/网络/崩溃都不再回队列重投。
        if auto_consumed_eids:
            logger.info(
                "wake failed (%s) — events NOT rolled back "
                "(one-shot delivery, zhp 2026-11-05): %d event(s) stay consumed in history",
                "429_quota" if is_llm_429 else "exception", len(auto_consumed_eids),
            )
        rollback_reason = "429_quota_exhausted" if is_llm_429 else "agent_failed"
        _rollback_to_blocked(affair_id, reason=rollback_reason)
    finally:
        # 记录本轮 session 结束时间，供下一次唤醒判断是否延续。
        if _session_db and session_id:
            try:
                from domain.lifecycle.clock import now_dt
                # error 回滚路径的终态（completed 路径在 end_session 处登记）
                _last_session_end[instance_id or ""] = {
                    "session_id": session_id, "at": now_dt(),
                }
            except Exception:
                pass
        if _chat_token is not None:
            try:
                from domain.lifecycle.runtime_context import reset_current_event_chat_id
                reset_current_event_chat_id(_chat_token)
            except Exception:
                pass
        if _platform_token is not None:
            try:
                from domain.lifecycle.runtime_context import reset_current_event_platform
                reset_current_event_platform(_platform_token)
            except Exception:
                pass
        if _images_token is not None:
            try:
                from domain.lifecycle.runtime_context import reset_current_event_images
                reset_current_event_images(_images_token)
            except Exception:
                pass
        try:
            if _session_db and session_id:
                end_reason = "completed"
                if summary.get("error"):
                    end_reason = f"error:{summary['error']}"
                # 把本 session 实际累计的 token 用量回写到 sessions 表
                # （只在本进程同一作用域能拿到 agent 实例时传）
                _in_t = getattr(agent, "session_input_tokens", None)
                _out_t = getattr(agent, "session_output_tokens", None)
                if _in_t is not None and _out_t is not None:
                    _session_db.end_session(
                        session_id, end_reason,
                        input_tokens=_in_t, output_tokens=_out_t,
                    )
                else:
                    _session_db.end_session(session_id, end_reason)
                # 终态实体登记（接续判定读这里；end_reason 已退役为纯存档，
                # 2026-12-10 /new 退役后接续只看时间窗）
                from domain.lifecycle.clock import now_dt as _now_dt
                _last_session_end[instance_id or ""] = {
                    "session_id": session_id, "at": _now_dt(),
                }
        except Exception as e:
            logger.debug("Failed to mark wake session ended: %s", e)
        # End the audit wake (mirror legacy end_session for the new audit DB).
        if wake_ctx is not None:
            try:
                audit_end_reason = "error" if summary.get("error") else "normal"
                _in_t = getattr(agent, "session_input_tokens", 0)
                _out_t = getattr(agent, "session_output_tokens", 0)
                wake_ctx.end(
                    end_reason=audit_end_reason,
                    input_tokens=_in_t,
                    output_tokens=_out_t,
                )
            except Exception as e:
                # ⚠ bug1 修复：原来这里只 logger.debug 静默吞，导致 ended_at 永远 NULL。
                # 下一条消息的 mid-session 注入靠 ended_at IS NULL 选归属 wake，
                # 就会把消息错挂到这条失败 wake 的 id 上（前端按 wake_id 分组 → 归到上一组）。
                # 兜底：直接 UPDATE 强写 ended_at，确保本 wake 行不会留着 NULL 误导后续注入。
                logger.warning("WakeContext.end failed, force-marking ended_at: %s", e)
                try:
                    from infrastructure.persistence.instance import get_audit
                    from domain.lifecycle.clock import now_iso
                    get_audit(instance_id).execute(
                        "UPDATE wake SET ended_at = COALESCE(ended_at, ?) WHERE id = ?",
                        (now_iso(), wake_ctx.wake_id),
                    )
                except Exception as ee:
                    logger.error("Force-mark ended_at also failed for wake %s: %s",
                                 getattr(wake_ctx, "wake_id", "?"), ee)
        # reset current_wake_id：本 wake 作用域结束，注入归属回到"不在 wake 内"
        if _wake_id_token is not None:
            try:
                from domain.lifecycle.runtime_context import reset_current_wake_id
                reset_current_wake_id(_wake_id_token)
            except Exception:
                pass
        # 记忆收尾记账：session 结束后写 digest 骨架（无模型调用）——后台线程，
        # 不占唤醒锁（2026-12-11 zhp：收尾里的辅助工作必须是异步的）。模型回顾
        # （认知裁判 + 段叙事/笔记金字塔）归实例进程的定时回顾 daemon，每半小时
        # 扫已安静的 session 做一次（见 consolidation_runtime.start_review_daemon）。
        try:
            if _session_db and session_id:
                _spawn_post_wake_consolidation(_session_db, session_id)
        except Exception as e:
            logger.warning("Memory consolidation spawn failed for %s: %s", session_id, e)

        # P3 T039 的项目/待办自动切片 re-index 已下线（zhp 2026-11-06 拍板：
        # 项目信息不是认知——系统把 projects/ 灌进认知相是未设计好的机制，
        # 认知只应来自 TA 主动沉淀 add_cognition/add_lesson；项目语义访问走
        # sense_projects 结构化工具面，待办有待办 tab。重新设计后再启用，
        # normalizers.index_projects_and_todos 保留但不再被调用）。

        # Session-end cleanup: consume ALL pending events that weren't consumed
        # during the session. Only do this on success — on failure events were
        # already rolled back so they can be re-popped on retry.
        if pending_events and not summary.get("error"):
            consumed_set = set(auto_consumed_eids)
            for ev in pending_events:
                eid = ev.get("event_id")
                if eid and eid not in consumed_set:
                    try:
                        from domain.lifecycle.events import consume_event
                        consume_event(eid, session_id=session_id or "")
                    except Exception:
                        pass
        # ── exit sweep：内存池 signalled 残留扫尾（止血, 见模块头注释）──
        # 注意上面 pending_events 段只处理 POP_DUE 拉出的；mid-session
        # signal 进内存池（_pending_inject）的残留只在这里兜。DB 事件本身
        # 仍 unconsumed，kick 的新 wake 会经 POP_DUE 重新带走。
        try:
            from domain.lifecycle.session_events import peek_signalled_events
            _left = peek_signalled_events(instance_id=instance_id) if instance_id else []
            if _left:
                _ids = [int(e.get("event_id", 0)) for e in _left if e.get("event_id")]
                logger.warning(
                    "EXIT_SWEEP: %d signalled-but-undelivered at session end "
                    "(instance=%s ids=%s kinds=%s) - kicking redelivery",
                    len(_left), instance_id, _ids[:10], [e.get("kind") for e in _left][:10],
                )
                for _eid in _ids:
                    _exit_sweep_kick(_eid)
        except Exception as exc:
            logger.warning("EXIT_SWEEP failed: %s", exc)

        set_current_affair(None)
        from infrastructure.config import reset_current_session_id
        reset_current_session_id(_session_id_token)

        # 毫秒账落行（含异常/早退路径——没发出去的唤醒也要知道自己慢在哪一段）；
        # 只落一次，正常路径上最后一个点就是 post=请求已发出。
        try:
            _ledger.finish()
        except Exception:
            pass
        from . import wake_legs as _wl_clear
        _wl_clear.clear()

    return summary


# 收尾记忆巩固的在途串行锁与线程表（见 _spawn_post_wake_consolidation）。
_post_wake_consolidation_lock = threading.Lock()
_post_wake_consolidation_threads: List[threading.Thread] = []


def _spawn_post_wake_consolidation(session_db: Any, session_id: str) -> threading.Thread:
    """唤醒收尾只做记账（record_session_digest，无模型调用），丢后台线程不占唤醒锁。

    2026-12-11 两次定调叠加：
      · zhp 第一刀：模型休息之后，收尾里的辅助工作必须是异步的，不能卡住
        后面的输入（此前 consolidate_after_session 同步跑在 finally 里，带着
        30s 封顶的认知裁判——36 轮唤醒里 17 轮收尾 31s，语音事件等了 12~30s）；
      · zhp 第二刀（定时回顾）：「这个跑的（模型回顾）可以滞后」——收尾只剩
        记账（session 骨架行/向量/欠账补齐/旧摘要清理），认知裁判与经历金字塔
        全部归 consolidation_runtime.start_review_daemon 每半小时扫已安静的
        session 做一次（每 session 只回顾一次，不再每醒一次重跑）。

    - 上下文整份拷贝（copy_context）：线程里看到的实例/会话上下文与派发时一致。
    - 记账之间串行（_post_wake_consolidation_lock）：FTS/旧摘要清理不互踩；
      毫秒级，不挡任何路径。
    - 失败只记日志：后台收尾不能反过来影响已经结束的唤醒。
    """
    from domain.memory.memory.summaries.consolidation_runtime import record_session_digest

    context = copy_context()

    def _run() -> None:
        with _post_wake_consolidation_lock:
            try:
                context.run(record_session_digest, session_db, session_id)
            except Exception as e:
                logger.warning("Memory digest record failed for %s: %s", session_id, e)

    _post_wake_consolidation_threads[:] = [
        t for t in _post_wake_consolidation_threads if t.is_alive()
    ]
    t = threading.Thread(target=_run, name="wake-consolidation", daemon=True)
    _post_wake_consolidation_threads.append(t)
    t.start()
    return t


def _wait_post_wake_consolidation(timeout: float = 10.0) -> None:
    """等在途的后台巩固跑完（测试排空与停机排空用；超时即返回，不抛）。"""
    for t in list(_post_wake_consolidation_threads):
        if t is not threading.current_thread():
            t.join(timeout)


def _rollback_to_blocked(affair_id: str, reason: str = "unknown") -> None:
    """agent 失败时回退到 BLOCKED 状态。

    设计原则（设计文档 5.5 / 22.1）：闹钟只管「到没到时间」，事件队列只管
    「有没有待处理的」。failure recovery 不归属闹钟——闹钟只为真实的未来
    时间点服务（作息、回复等待、deadline、agent 主动 rest）。

    因此本函数：
      - 把 affair 状态置回 BLOCKED
      - **不再注册 retry alarm**

    真正的退避由事件自己负责：调用方在失败后调用 delay_pending_events()
    把 pending_events 推到未来，靠 pop_due_events 的 `fire_at <= now` 守卫
    让它们在退避窗口内对 cron 不可见。这从结构上杜绝「每分钟重复触发」。

    `reason` 仅用于日志，不再参与退避计算（429 vs 普通 失败的区分对事件
    语义没意义——同一次 wake 失败就是同一次失败，看不到下次是否还是 429）。
    """
    try:
        from domain.lifecycle.affairs.runtime import update_affair
        from domain.lifecycle.state_machine import AffairStatus

        update_affair(affair_id, status=AffairStatus.BLOCKED)
        logger.warning("Rollback: set affair %s to BLOCKED (reason=%s)", affair_id, reason)
    except Exception as e:
        logger.exception("Rollback failed for affair %s: %s", affair_id, e)


# ── exit sweep 止血（trio §2 B / 认知 #46390）─────────────────────────────
# 8/27 实测：mid-session signalled 的事件若本会话未消费（如 4322：13:51 EMIT
# → 14:00 exit → 悬空 187min → 16:58 才被消费），DB 里事件 unconsumed 但
# 只能等"下一轮任意 wake"兜底；wake 空窗 + cron tick 静默窗口内无限期滞留
# （tick 停摆根因另查，trio §C / Alpha）。止血：会话统一收尾点扫尾内存池
# 残留 → WARN 可见 + 主动 kick 重投（_wake_or_inject BLOCKED 分支拉新会话）。
_EXIT_SWEEP_COUNTS: dict[int, int] = {}  # event_id -> 已 kick 次数


def _exit_sweep_kick(event_id: int) -> None:
    """对残留事件主动触发一次重投（决策表 BLOCKED 分支自动拉新 wake）。

    同一 event_id 最多 kick 2 次：防 exit→wake→（仍未消费）→exit 紧循环。
    计数存 master 内存，重启清零（重启本身也是新一轮兜底，可接受）。
    """
    n = _EXIT_SWEEP_COUNTS.get(event_id, 0)
    if n >= 2:
        return
    _EXIT_SWEEP_COUNTS[event_id] = n + 1
    from domain.lifecycle.events import _wake_or_inject
    _wake_or_inject(event_id)


def main():
    """CLI 入口点（向后兼容）。"""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s %(message)s",
    )
    print("L4 scheduler now uses event-driven wake. Use cron tick() instead.")


if __name__ == "__main__":
    main()
