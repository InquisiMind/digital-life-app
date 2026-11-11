"""日程视图数据层 —— 时间网格视图的"时间段块"单一来源。

设计（specs/mac-app-schedule-feishu-view.md，2026-11-06 zhp 拍板）：
  - 零新账本：session 块=sessions 表、事件块=timers 表、作息块=routines.yaml——
    全部既有账本，本模块只做区间读与统一块形状投影。
  - 零新调度：人类事件=emit_event(fire_at) 同构落 timers（set_alarm kind="timer"），
    到期由既有 fire_due_alarms → emit_event → 唤醒管道消费。
  - 解耦：本模块只输出"时间段块"数据（起止/名称/来源标记），中文命名、着色、
    渲染归视图层；调用方须已设实例上下文（ContextVar），与 alarms 同一舞蹈。

事件时间约定：fire_at/started_at 统一转北京时间 ISO 输出；sessions.started_at
为 epoch REAL，读出时转 ISO，视图层无需知道两种时间制的存在。
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from domain.lifecycle.clock import BEIJING, parse_iso, to_storage_iso

logger = logging.getLogger(__name__)

# 人类事件的来源标记（payload.source）；kind 复用既有 "timer"（已注册，
# heartbeat._event_title 按 payload.reason 出标题）
HUMAN_SOURCE = "human_calendar"


def _conn() -> sqlite3.Connection:
    from domain.lifecycle.affairs.runtime import _conn as _c

    return _c()


def _iso_epoch(ts: Optional[float]) -> Optional[str]:
    """sessions 表的 epoch REAL → 北京 ISO（None 原样返回，进行中的会话）。"""
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(BEIJING).isoformat(timespec="seconds")


# ── 区间读 ────────────────────────────────────────────────────────────────────


def read_sessions_range(start: datetime, end: datetime) -> List[Dict[str, Any]]:
    """[start, end) 区间内有活动（含跨界重叠）的 session 块。

    未结束的 session（ended_at IS NULL）按"进行中"参与匹配，end 置 None
    交由视图层画到当前时刻。
    """
    start_iso = to_storage_iso(start)
    end_iso = to_storage_iso(end)
    try:
        with _conn() as conn:
            rows = conn.execute(
                "SELECT id, source, started_at, ended_at, end_reason, title, "
                "message_count, tool_call_count FROM sessions "
                "WHERE started_at < ? AND (ended_at IS NULL OR ended_at > ?) "
                "ORDER BY started_at ASC",
                (end.timestamp(), start.timestamp()),
            ).fetchall()
    except sqlite3.OperationalError:
        return []   # 新实例还没有 sessions 表（首会话才建）——空视图不是故障
    blocks = []
    for r in rows:
        blocks.append({
            "kind": "session",
            "id": r["id"],
            "source": r["source"],
            "title": r["title"],
            "start": _iso_epoch(r["started_at"]),
            "end": _iso_epoch(r["ended_at"]),
            "end_reason": r["end_reason"],
            "message_count": r["message_count"],
            "tool_call_count": r["tool_call_count"],
        })
    return blocks


def read_timers_range(start: datetime, end: datetime) -> List[Dict[str, Any]]:
    """[start, end] 区间内到期的 timers（含已触发=过去的事实、未触发=承诺）。

    kind=routine 排除：那些行是 routine 调度器逐日展开的实现细节，展示统一
    吃 routine_occurrences()（否则同一作息画两块）；kind=awaiting_reply 排除：
    回复等待旗是内部机制（express_to_human 的重试闹钟），不是日程承诺——
    放出来会把密集日画成砖墙（2026-11-07 zhp："唤醒事件太密集了，堆积要合并"）。
    人可编辑的 timer 本体编辑走 timers 行（改 fire_at=挪本次）。
    """
    start_iso = to_storage_iso(start)
    end_iso = to_storage_iso(end)
    try:
        with _conn() as conn:
            rows = conn.execute(
                "SELECT id, event_kind, fire_at, payload_json, fired_at FROM timers "
                "WHERE fire_at >= ? AND fire_at <= ? "
                "AND event_kind NOT IN ('routine', 'awaiting_reply') "
                "ORDER BY fire_at ASC",
                (start_iso, end_iso),
            ).fetchall()
    except sqlite3.OperationalError:
        return []   # timers 表由 affairs init_db 兜底建——没跑到 init 前读是空视图
    blocks = []
    for r in rows:
        try:
            payload = json.loads(r["payload_json"]) if r["payload_json"] else {}
        except Exception:
            payload = {}
        blocks.append({
            "kind": r["event_kind"],
            "id": r["id"],
            "name": payload.get("name") or payload.get("reason") or "",
            "description": payload.get("description") or "",
            "fire_at": r["fire_at"],
            "pending": r["fired_at"] is None,
            "human": payload.get("source") == HUMAN_SOURCE,
            "schedule_id": payload.get("schedule_id") or "",
        })
    return blocks


def routine_occurrences(start: datetime, end: datetime) -> List[Dict[str, Any]]:
    """区间内作息按各自周期展开成 30 分钟块（既定安排展示，只读）。

    周期随条目 recurrence（daily/weekdays/weekends/monthly/"mon,fri" 自定义），
    与 routine_scheduler._matches_today 同一判断——视图展开和到点触发永不脱节。
    id 带日期后缀保证块 id 唯一（前端点击定位用），schedule_id 保留原身份。
    """
    from domain.lifecycle.routine_scheduler import load_routines

    wd_names = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]

    def _hits(r: Dict[str, Any], day: datetime) -> bool:
        rec = str(r.get("recurrence") or "daily")
        if rec == "daily":
            return True
        w = day.weekday()
        if rec == "weekdays":
            return w < 5
        if rec == "weekends":
            return w >= 5
        if rec == "monthly":
            try:
                return day.day == int(r.get("monthday") or 1)
            except (TypeError, ValueError):
                return False
        return wd_names[w] in [d.strip().lower()[:3] for d in rec.split(",") if d.strip()]

    out: List[Dict[str, Any]] = []
    for r in load_routines():
        if not r.get("enabled", True):
            continue
        t = str(r.get("time") or "")
        if len(t) < 4 or ":" not in t:
            continue
        hh, mm = (int(x) for x in t.split(":", 1))
        day = start.date()
        while day <= end.date():
            occ = datetime(day.year, day.month, day.day, hh, mm, tzinfo=BEIJING)
            if start <= occ <= end and _hits(r, occ):
                out.append({
                    "kind": "routine",
                    "id": f"routine:{r.get('id')}:{day.isoformat()}",
                    "schedule_id": r.get("id") or "",
                    "name": r.get("name") or "",
                    "description": r.get("description") or "",
                    "fire_at": to_storage_iso(occ),
                    "pending": occ >= datetime.now(BEIJING),
                    "human": False,
                    "recurring": True,
                    "recurrence": str(r.get("recurrence") or "daily"),
                    "monthday": r.get("monthday"),
                })
            day += timedelta(days=1)
    out.sort(key=lambda b: b["fire_at"])
    return out


def read_calendar(start: datetime, end: datetime) -> Dict[str, Any]:
    """日程视图数据聚合：sessions + timers + routines 一次出。

    返回块均带 kind 字段，视图层据此分流渲染（session/timer/routine）。
    """
    return {
        "start": to_storage_iso(start),
        "end": to_storage_iso(end),
        "sessions": read_sessions_range(start, end),
        "events": read_timers_range(start, end),
        "routines": routine_occurrences(start, end),
    }


# ── 人类事件写侧（托付表单落点，走既有 timers 管道） ─────────────────────────


def create_human_event(fire_at: str, title: str, note: str = "") -> Dict[str, Any]:
    """人类在日程界面建事件 → timers（kind="timer"，到期 emit_event 唤醒）。

    payload 对齐既有 timer 惯例：reason 是 agent 唤醒时看到的一行话；
    human_calendar 来源标记让事件块在视图上可识别"人的安排"。
    """
    title = str(title or "").strip()
    if not title:
        return {"ok": False, "reason": "标题必填"}
    try:
        dt = parse_iso(str(fire_at))
    except Exception:
        return {"ok": False, "reason": "fire_at 不是合法时间"}

    from domain.lifecycle.alarms import set_alarm

    payload = {
        "reason": f"📌 人的安排：{title}" + (f"——{note.strip()}" if note.strip() else ""),
        "mental_context": "",
        "source": HUMAN_SOURCE,
        "name": title,
        "description": str(note or "").strip(),
    }
    alarm_id = set_alarm("timer", to_storage_iso(dt), payload)
    return {"ok": True, "id": alarm_id}


def update_event(
    timer_id: int,
    fire_at: Optional[str] = None,
    title: Optional[str] = None,
    note: Optional[str] = None,
) -> Dict[str, Any]:
    """改既定事件（zhp 2026-11-06 拍板②：解耦的，本质就是写入内容，都可以改）。

    改 fire_at=挪时间；title/note=改 payload 的 name/description/reason。
    routine 定时器改的是"本次发生"（routine 调度器次日会按原时间重建），
    这个边界由视图层提示文案表达，数据层不拦截——写入就是写入。
    """
    with _conn() as conn:
        row = conn.execute(
            "SELECT event_kind, fire_at, payload_json FROM timers WHERE id = ?",
            (timer_id,),
        ).fetchone()
        if row is None:
            return {"ok": False, "reason": f"事件 #{timer_id} 不存在"}
        try:
            payload = json.loads(row["payload_json"]) if row["payload_json"] else {}
        except Exception:
            payload = {}

        new_fire_at = row["fire_at"]
        if fire_at:
            try:
                new_fire_at = to_storage_iso(parse_iso(str(fire_at)))
            except Exception:
                return {"ok": False, "reason": "fire_at 不是合法时间"}

        title_s = str(title).strip() if title is not None else None
        if title_s is not None and not title_s:
            return {"ok": False, "reason": "标题不能为空"}
        note_s = str(note).strip() if note is not None else None

        if title_s is not None:
            payload["name"] = title_s
        if note_s is not None:
            payload["description"] = note_s
        # reason 是 agent 唤醒时真正读的一行话，跟着改保持账本自洽
        if title_s is not None or note_s is not None:
            base = payload.get("name") or payload.get("reason") or ""
            desc = payload.get("description") or ""
            payload["reason"] = f"📌 人的安排：{base}" + (f"——{desc}" if desc else "") \
                if payload.get("source") == HUMAN_SOURCE else payload.get("reason") or base

        conn.execute(
            "UPDATE timers SET fire_at = ?, payload_json = ? WHERE id = ?",
            (new_fire_at, json.dumps(payload, ensure_ascii=False), timer_id),
        )
    return {"ok": True, "id": timer_id, "fire_at": new_fire_at}


def delete_event(timer_id: int) -> Dict[str, Any]:
    """删既定事件（硬删一行 timers——人创建的定时与 routine 的某日实例都可删；
    routine 调度器次日重建不受影响）。"""
    with _conn() as conn:
        cur = conn.execute("DELETE FROM timers WHERE id = ?", (timer_id,))
        if cur.rowcount == 0:
            return {"ok": False, "reason": f"事件 #{timer_id} 不存在"}
    return {"ok": True, "id": timer_id}


# ── 作息（routines.yaml）写侧 ────────────────────────────────────────────────
# zhp 2026-11-07："新建日程……这个就是一个闹钟事件，或者作息。取决于做了啥，
# 怎么填写的。"——新建表单按"重复=每天"落 routines.yaml，与一次性 timer 并列。


def _refresh_today_routine_timers(schedule_id: str) -> None:
    """作息本体变更后同步今天已生成的 routine timer 行。

    ensure_routine_events 在 tick 时把今天的作息固化为 timers 行——本体改了
    时间/被删，旧行会照旧时间响。做法：清掉该 schedule_id 的未触发行，
    再跑一次幂等的 ensure_routine_events 重建。
    """
    import json as _json

    with _conn() as conn:
        rows = conn.execute(
            "SELECT id, payload_json FROM timers "
            "WHERE event_kind = 'routine' AND fired_at IS NULL"
        ).fetchall()
        ids = []
        for r in rows:
            try:
                p = _json.loads(r["payload_json"] or "{}")
            except Exception:
                continue
            if p.get("schedule_id") == schedule_id:
                ids.append(r["id"])
        if ids:
            conn.executemany(
                "DELETE FROM timers WHERE id = ?", [(i,) for i in ids]
            )

    from domain.lifecycle.routine_scheduler import ensure_routine_events

    ensure_routine_events()


def create_routine(
    title: str,
    time_hhmm: str,
    note: str = "",
    recurrence: str = "daily",
    monthday: Optional[int] = None,
) -> Dict[str, Any]:
    """新建作息 → apps/{iid}/config/routines.yaml（实例上下文必需）。

    recurrence：daily / weekdays / weekends / monthly / "mon,fri" 自定义周几
    （与 routine_scheduler._matches_today 同一语义，zhp 2026-11-07：
    新建日程要"每周或者每月的什么时候"）。monthly 须带 monthday 1-31。
    """
    title = str(title or "").strip()
    t = str(time_hhmm or "").strip()
    if not title:
        return {"ok": False, "reason": "标题必填"}
    if len(t) < 4 or ":" not in t:
        return {"ok": False, "reason": "时间需要 HH:MM"}
    rec = str(recurrence or "daily").strip().lower()
    if rec != "daily" and rec not in ("weekdays", "weekends", "monthly"):
        bad = [d for d in rec.split(",") if d.strip()[:3] not in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")]
        if not rec or bad:
            return {"ok": False, "reason": f"recurrence 非法：{rec}"}
    entry: Dict[str, Any] = {
        "id": f"human_{datetime.now(BEIJING).strftime('%Y%m%d%H%M%S')}",
        "name": title,
        "time": t,
        "description": str(note or "").strip(),
        "enabled": True,
        "recurrence": rec,
    }
    if rec == "monthly":
        try:
            md = int(monthday or 0)
        except (TypeError, ValueError):
            md = 0
        if not 1 <= md <= 31:
            return {"ok": False, "reason": "每月几号需要 1-31"}
        entry["monthday"] = md

    from domain.lifecycle.routine_scheduler import load_routines, save_routines

    routines = load_routines()
    routines.append(entry)
    save_routines(routines)
    _refresh_today_routine_timers(entry["id"])
    return {"ok": True, "id": entry["id"], "recurring": True}


def update_routine(
    schedule_id: str,
    time_hhmm: Optional[str] = None,
    title: Optional[str] = None,
    note: Optional[str] = None,
    recurrence: Optional[str] = None,
    monthday: Optional[int] = None,
) -> Dict[str, Any]:
    """改作息本体（今天已固化的 routine timer 行同步刷新）。"""
    from domain.lifecycle.routine_scheduler import load_routines, save_routines

    routines = load_routines()
    hit = next((r for r in routines if r.get("id") == schedule_id), None)
    if hit is None:
        return {"ok": False, "reason": f"作息 {schedule_id} 不存在"}
    if time_hhmm:
        t = str(time_hhmm).strip()
        if len(t) < 4 or ":" not in t:
            return {"ok": False, "reason": "时间需要 HH:MM"}
        hit["time"] = t
    if title is not None:
        title_s = str(title).strip()
        if not title_s:
            return {"ok": False, "reason": "标题不能为空"}
        hit["name"] = title_s
    if note is not None:
        hit["description"] = str(note).strip()
    if recurrence is not None:
        rec = str(recurrence).strip().lower()
        if rec != "daily" and rec not in ("weekdays", "weekends", "monthly"):
            bad = [d for d in rec.split(",") if d.strip()[:3] not in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")]
            if not rec or bad:
                return {"ok": False, "reason": f"recurrence 非法：{rec}"}
        hit["recurrence"] = rec
    if monthday is not None:
        try:
            md = int(monthday)
        except (TypeError, ValueError):
            return {"ok": False, "reason": "monthday 非法"}
        if not 1 <= md <= 31:
            return {"ok": False, "reason": "每月几号需要 1-31"}
        hit["monthday"] = md
    save_routines(routines)
    _refresh_today_routine_timers(schedule_id)
    return {"ok": True, "id": schedule_id}


def delete_routine(schedule_id: str) -> Dict[str, Any]:
    """删每日作息本体（今天的 routine timer 行一并清掉，不再响）。"""
    from domain.lifecycle.routine_scheduler import load_routines, save_routines

    routines = load_routines()
    kept = [r for r in routines if r.get("id") != schedule_id]
    if len(kept) == len(routines):
        return {"ok": False, "reason": f"作息 {schedule_id} 不存在"}
    save_routines(kept)
    with _conn() as conn:
        rows = conn.execute(
            "SELECT id, payload_json FROM timers "
            "WHERE event_kind = 'routine' AND fired_at IS NULL"
        ).fetchall()
        import json as _json

        ids = []
        for r in rows:
            try:
                p = _json.loads(r["payload_json"] or "{}")
            except Exception:
                continue
            if p.get("schedule_id") == schedule_id:
                ids.append(r["id"])
        if ids:
            conn.executemany("DELETE FROM timers WHERE id = ?", [(i,) for i in ids])
    return {"ok": True, "id": schedule_id}
