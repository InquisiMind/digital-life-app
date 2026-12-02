"""经历流渲染器 —— 压缩金字塔的注入消费口（2026-11-30 系统性重构）。

一条经历流，按时间保真度分档渲染进 wake 上下文（取代旧的
「会话内 gap 折叠 + [我的最近经历] session 摘要注入」两套碎片机制）：

  T0   原文        最近 T0_WINDOW_S 的段原文（跨 session 按时间取——流认时间，不认 session）
  T1   个体折叠    最新 ≤T1_MAX_ITEMS 条未吸收的段折叠
  T1.5 当前时段至今 当前时段的 slot 行（进行时态；滚动版→终版原地覆盖，非独立留存物）
  T2   已封时段    今天已过界的 slot 行（≤T2_MAX_BLOCKS 块；空档无行自然跳过）
  T3   昨天        昨天 day 行 1 块
收尾「更早经历用 recall_memory 查」+ 临睡思绪（新鲜度门）。

铁律：
- 读路径永不调 LLM——折叠原料只读库（rest 自述 → 段叙事 → 规则头）；
  段叙事/时段摘要由 consolidation 后台异步生成
- never-throw：任何异常退回当前 session 全量原文（热路径绝不抛）
- 不变式：经历部分上下文 ≈ 恒定 2-3k 字，与 wake 频率无关；
  一个 fold 一生：个体 → 被 slot 行吸收 → 被日行吸收 → 退役，只换形态不删除，
  原文永在 messages 表
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# ── 预算常量（单一事实源；scheduler 的熔断从本模块导入）────────────────

T0_WINDOW_S = 15 * 60            # 工作集：最近 15 分钟原文
T1_MAX_ITEMS = 6                 # 个体折叠封顶（溢出即被 slot 行吸收）
T1_ITEM_MAX_CHARS = 400          # 单条折叠截断
T2_MAX_BLOCKS = 4                # 今天已封时段块数上限
SLOT_BLOCK_MAX_CHARS = 800       # 时段块截断
DAY_BLOCK_MAX_CHARS = 800        # 日块截断
SESSION_CONTEXT_HARD_LIMIT = 160  # 原文条数熔断（与延续长度闸同一数字）
# T0 字符预算（2026-12-01 zhp"一直没处理事情"事故根修）：条数熔断在 token
# 时代口径失真——167 条 ≈106K tokens（单条巨石 tool 结果可 51K 字）+工具
# schema ≈20-30K → 越过 DeepSeek 128K，每场 wake 400 全灭。T0 是上下文的
# 大头，直接按字符封顶：50K 字 ≈33K tokens，加上工具/系统/提示词余量充足。
# 超预算的最旧原文段降级为紧凑行（与条数熔断同一出口）。
T0_CHAR_BUDGET = 50000

THOUGHT_MAX_AGE_S = 6 * 3600     # 思绪新鲜度：超过 6 小时视为陈旧
THOUGHT_EXCLUDED_TAGS = ("first_boot", "trading_wait", "system_wait", "final_status")

# 人类认知对齐的时段桶（zhp 2026-11-30 拍板）：空档不产生 slot 行，
# 渲染跳过、检索返回空，绝不硬凑。
DAY_SLOTS: Tuple[Tuple[str, int, int], ...] = (
    ("深夜", 0, 6),
    ("上午", 6, 12),
    ("中午", 12, 14),
    ("下午", 14, 18),
    ("晚上", 18, 24),
)

_SEGMENT_WINDOW_S = 36 * 3600    # 参与渲染的段回看窗口（覆盖今天 + 昨晚）

# 历史 wake prompt 尾部的行为指令（从 scheduler 收编）：出现在几小时后的
# 上下文里会误导模型对旧消息再次响应，原文回放前必须剥离。
_WAKE_DIRECTIVE_MARKERS = (
    "如需回应，必须用",
    "── /当下事件 ──",
    "如果上文中出现 `[图片",
)


def slot_of_hour(hour: int) -> Optional[Tuple[str, int, int]]:
    for name, lo, hi in DAY_SLOTS:
        if lo <= hour < hi:
            return (name, lo, hi)
    return None


def slot_period(date_str: str, slot_name: str) -> str:
    return f"{date_str}#{slot_name}"


# ── 段级小工具（从 scheduler 收编）──────────────────────────────────


def strip_wake_prompt_directives(content: str) -> str:
    """剥掉历史 wake prompt 里残留的行为指令段（从首个 marker 处截断）。"""
    cut = len(content)
    for marker in _WAKE_DIRECTIVE_MARKERS:
        i = content.find(marker)
        if i != -1:
            cut = min(cut, i)
    return content[:cut].rstrip() if cut < len(content) else content


def seg_start_ts(messages: List[dict]) -> float:
    for m in messages:
        ts = m.get("timestamp")
        try:
            if ts is not None:
                return float(ts)
        except (TypeError, ValueError):
            continue
    return 0.0


def seg_end_ts(messages: List[dict]) -> float:
    for m in reversed(messages):
        ts = m.get("timestamp")
        try:
            if ts is not None:
                return float(ts)
        except (TypeError, ValueError):
            continue
    return 0.0


def seg_to_api(messages: List[dict], *, strip_directives: bool = False) -> List[dict]:
    """段 DB message → API message（原文回放；system 行不入历史）。"""
    out: List[dict] = []
    for m in messages:
        role = m.get("role")
        if role == "system":
            continue
        if role == "tool":
            out.append({"role": "tool", "tool_call_id": m.get("tool_call_id"),
                        "name": m.get("tool_name"), "content": m.get("content") or ""})
        elif role == "assistant":
            item: Dict[str, Any] = {"role": "assistant", "content": m.get("content") or ""}
            if m.get("tool_calls"):
                item["tool_calls"] = m["tool_calls"]
            out.append(item)
        elif role == "user":
            content = m.get("content") or ""
            if strip_directives:
                content = strip_wake_prompt_directives(content)
            out.append({"role": "user", "content": content})
        else:
            out.append({"role": role, "content": m.get("content") or ""})
    return out


def segment_rest_digest(segment: List[dict]) -> str:
    """段内最后一次未被 revoke 的 rest mental_context（模型自写的段总结，零成本最优）。

    revoked rest（被新事件打断）的 mc 是"打算休息时"的过时状态——打断后的
    工作不在其中，跳过（result 带 __revoked__ 标记，经 tool_call_id 配对识别）。
    """
    revoked_ids: set = set()
    for m in segment:
        if m.get("role") != "tool" or m.get("tool_name") != "rest":
            continue
        content = m.get("content")
        if not content:
            continue
        try:
            data = json.loads(content) if isinstance(content, str) else content
        except Exception:
            continue
        if isinstance(data, dict) and data.get("__revoked__"):
            tcid = str(m.get("tool_call_id") or "")
            if tcid:
                revoked_ids.add(tcid)
    for m in reversed(segment):
        if m.get("role") != "assistant" or not m.get("tool_calls"):
            continue
        tcs = m["tool_calls"]
        if isinstance(tcs, str):
            try:
                tcs = json.loads(tcs)
            except Exception:
                continue
        for tc in tcs if isinstance(tcs, list) else []:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") or {}
            if fn.get("name") != "rest" or str(tc.get("id") or "") in revoked_ids:
                continue
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except Exception:
                continue
            mc = str(args.get("mental_context") or "").strip()
            if mc:
                return mc
    return ""


def segment_rule_head(segment: List[dict]) -> str:
    """无 rest 自述、无段叙事时的规则头（时间 + 动作计数，宁糙勿空）。"""
    counts: Dict[str, int] = {}
    for m in segment:
        tcs = m.get("tool_calls")
        if isinstance(tcs, str):
            try:
                tcs = json.loads(tcs)
            except Exception:
                tcs = []
        for tc in tcs if isinstance(tcs, list) else []:
            if isinstance(tc, dict):
                name = (tc.get("function") or {}).get("name") or ""
                if name:
                    counts[name] = counts.get(name, 0) + 1
    top = ", ".join(f"{k}×{v}" for k, v in sorted(counts.items(), key=lambda x: -x[1])[:4])
    return f"{len(segment)} 条消息" + (f"：{top}" if top else "")


def fold_of_segment(segment: List[dict], session_id: str, seg_idx: int) -> str:
    """折叠原料降级链（只读库，绝不现场生成 LLM）：
    rest 自述 → 段叙事（后台异步产物，可能尚未生成）→ 规则头。
    """
    body = segment_rest_digest(segment)
    if not body:
        try:
            from domain.memory.memory.summaries.consolidation_runtime import load_segment_narrative
            body = load_segment_narrative(session_id, seg_idx) or ""
        except Exception:
            body = ""
    if not body:
        body = segment_rule_head(segment)
    return body.strip()[:T1_ITEM_MAX_CHARS]


def split_monolith_segment(segment: List[dict], *, gap_seconds: float = 600.0) -> List[List[dict]]:
    """存量巨石段虚拟切段（段号 bug 遗留数据防御，不改 DB）。

    锚点优先级：wake_signal 消息边界 > 时间间隙（rest 停顿）；碎段（≤6 条）并入前一段。
    """
    if len(segment) <= 8:
        return [segment]
    splits: List[List[dict]] = []
    cur: List[dict] = []
    anchored = False
    for m in segment:
        if m.get("tool_name") == "wake_signal" and cur:
            splits.append(cur)
            cur = [m]
            anchored = True
            continue
        if cur and not anchored:
            prev_ts = seg_end_ts(cur)
            ts = m.get("timestamp")
            try:
                ts_f = float(ts) if ts is not None else None
            except (TypeError, ValueError):
                ts_f = None
            if prev_ts and ts_f and (ts_f - prev_ts) > gap_seconds:
                splits.append(cur)
                cur = [m]
                continue
        cur.append(m)
    if cur:
        splits.append(cur)
    if len(splits) > 1:
        merged: List[List[dict]] = [splits[0]]
        for seg in splits[1:]:
            if len(seg) <= 6:
                merged[-1].extend(seg)
            else:
                merged.append(seg)
        splits = merged
    return splits if splits else [segment]


def _gated_thought(prev_session_started_at: float, now_ts: float) -> str:
    """临睡思绪（读侧双门）：排除标签（first_boot 等）+ 新鲜度。

    2026-11-30 事故：affair 重建把出生文案写成最新条目，顶掉真思绪注入了
    每一场。修复 = 标签排除 + 时间门（思绪时间晚于上一场开始，或 ≤6h）。
    """
    try:
        from domain.memory.memory.consciousness.runtime import read_last_thought
        text = (read_last_thought() or "").strip()
        if not text:
            return ""
        # 条目以 "---" 分隔符开头，header 不一定是第一行：逐行找 `## 时间 [tag]`
        header = next(
            (ln for ln in text.splitlines() if re.match(r"^##\s+\S+\s+\[\w+\]", ln)),
            "",
        )
        m = re.match(r"^##\s+(\S+)\s+\[(\w+)\]", header)
        if not m:
            return ""  # 无法解析时间/标签的条目不可信，宁缺勿滥（14:43 出生文案事故门）
        if m:
            tag = m.group(2)
            if tag in THOUGHT_EXCLUDED_TAGS:
                return ""
            try:
                thought_ts = datetime.fromisoformat(m.group(1)).timestamp()
            except Exception:
                return ""
            fresh_by_age = (now_ts - thought_ts) <= THOUGHT_MAX_AGE_S
            fresh_by_session = bool(prev_session_started_at) and thought_ts >= prev_session_started_at
            if not (fresh_by_age or fresh_by_session):
                return ""
        return text
    except Exception:
        return ""


# ── 主渲染 ───────────────────────────────────────────────────────────


def render_experience_stream(session_db, current_session_id: str, now_ts: float) -> Dict[str, List[dict]]:
    """渲染经历流。返回 {"raw_messages": [...], "sys_blocks": [...]}。

    raw_messages：T0 原文（直接作为 prev_history 开头的对话轮次）
    sys_blocks：  折叠档位块（_sys_tool=experience_stream，追加在轮次之后）
    """
    try:
        return _render(session_db, current_session_id, now_ts)
    except Exception:
        logger.warning("experience stream render failed, falling back to verbatim", exc_info=True)
        try:
            return {"raw_messages": fallback_raw(session_db, current_session_id), "sys_blocks": []}
        except Exception:
            return {"raw_messages": [], "sys_blocks": []}


def _render(session_db, current_session_id: str, now_ts: float) -> Dict[str, List[dict]]:
    # 1. 收集最近段：跨 session 按时间（36h 窗覆盖今天 + 昨晚）
    segments: List[Tuple[str, int, List[dict]]] = []  # (session_id, seg_idx, messages)
    try:
        rows = session_db._conn.execute(
            "SELECT DISTINCT session_id FROM messages WHERE timestamp >= ?",
            (now_ts - _SEGMENT_WINDOW_S,),
        ).fetchall()
        sids: List[str] = []
        for r in rows:
            sid = r["session_id"] if not isinstance(r, dict) else r.get("session_id")
            if sid:
                sids.append(sid)
    except Exception:
        sids = []
    if current_session_id and current_session_id not in sids:
        sids.append(current_session_id)

    for sid in sids:
        try:
            msgs = session_db.get_messages(sid)
        except Exception:
            continue
        if not msgs:
            continue
        by_idx: Dict[int, List[dict]] = {}
        for m in msgs:
            try:
                idx = int(m.get("segment_index") or 0)
            except (TypeError, ValueError):
                idx = 0
            by_idx.setdefault(idx, []).append(m)
        # 存量巨石段防御（单段但消息多、跨时长）
        if len(by_idx) == 1:
            only = next(iter(by_idx.values()))
            span = seg_end_ts(only) - seg_start_ts(only)
            if len(only) > 12 and span > 30 * 60:
                virtual = split_monolith_segment(only)
                if len(virtual) > 1:
                    by_idx = {i: seg for i, seg in enumerate(virtual, start=1)}
        for idx, seg in by_idx.items():
            if seg:
                segments.append((sid, idx, seg))

    # 按段尾时间排序（因果序，不信任段号）
    segments.sort(key=lambda s: seg_end_ts(s[2]) or seg_start_ts(s[2]))

    # 2. 分档：T0 工作集 vs 折叠带
    raw_segments: List[Tuple[str, int, List[dict]]] = []
    fold_segments: List[Tuple[str, int, List[dict]]] = []
    for entry in segments:
        end_ts = seg_end_ts(entry[2])
        if end_ts and end_ts >= now_ts - T0_WINDOW_S:
            raw_segments.append(entry)
        else:
            fold_segments.append(entry)

    # 3. T0 原文（新→旧扫描，条数+字符双熔断：超限的最旧原文段降级为紧凑行）
    raw_messages: List[dict] = []
    burst_lines: List[str] = []
    used_chars = 0
    for sid, idx, seg in reversed(raw_segments):
        api = seg_to_api(seg, strip_directives=True)
        seg_chars = sum(
            len(str(m.get("content") or ""))
            + len(json.dumps(m.get("tool_calls") or "", ensure_ascii=False))
            for m in api
        )
        if (
            len(raw_messages) + len(api) > SESSION_CONTEXT_HARD_LIMIT
            or used_chars + seg_chars > T0_CHAR_BUDGET
        ):
            st = datetime.fromtimestamp(seg_start_ts(seg) or now_ts)
            et = datetime.fromtimestamp(seg_end_ts(seg) or now_ts)
            burst_lines.append(
                f"{st.strftime('%H:%M')}-{et.strftime('%H:%M')} {fold_of_segment(seg, sid, idx)[:120]}"
            )
            continue
        raw_messages = api + raw_messages  # 保持时间正序
        used_chars += seg_chars
    burst_lines.reverse()

    # 4. 折叠带：T1 个体（最新 ≤6）+ 其余由 slot 行吸收
    folds: List[dict] = []
    for sid, idx, seg in fold_segments:
        folds.append({
            "key": f"{sid}#{idx}",
            "end_ts": seg_end_ts(seg) or seg_start_ts(seg),
            "body": fold_of_segment(seg, sid, idx),
        })
    folds.sort(key=lambda f: f["end_ts"])
    t1_folds = folds[-T1_MAX_ITEMS:] if folds else []

    t1_entries: List[str] = []
    for f in t1_folds:
        tr = datetime.fromtimestamp(f["end_ts"]).strftime("%H:%M") if f["end_ts"] else ""
        t1_entries.append(f"── {tr} ──\n{f['body']}")

    # 5. slot 档位：T1.5 当前时段 + T2 已封时段
    now_dt = datetime.fromtimestamp(now_ts)
    today = now_dt.strftime("%Y-%m-%d")
    cur_slot = slot_of_hour(now_dt.hour)
    t15_block = ""
    t2_blocks: List[str] = []
    try:
        from domain.memory.memory.summaries.consolidation_runtime import _get_db
        db = _get_db()
        try:
            slot_rows = db.execute(
                "SELECT period, llm_summary, digest FROM memory_layers "
                "WHERE layer='slot' AND period LIKE ? ORDER BY period",
                (f"{today}#%",),
            ).fetchall()
        finally:
            db.close()
        cur_period = slot_period(today, cur_slot[0]) if cur_slot else ""
        for r in slot_rows or []:
            row = dict(r) if not isinstance(r, dict) else r
            period = row.get("period") or ""
            body = (row.get("llm_summary") or row.get("digest") or "").strip()
            if not body:
                continue
            slot_name = period.split("#", 1)[-1]
            if period == cur_period:
                t15_block = _clip(body, SLOT_BLOCK_MAX_CHARS)
            else:
                t2_blocks.append(f"── 今天{slot_name} ──\n{_clip(body, SLOT_BLOCK_MAX_CHARS)}")
        t2_blocks = t2_blocks[-T2_MAX_BLOCKS:]
    except Exception:
        logger.debug("slot rows unavailable", exc_info=True)

    # 6. T3 昨天
    t3_block = ""
    try:
        from domain.memory.memory.summaries.consolidation_runtime import _get_db
        yday = (now_dt - timedelta(days=1)).strftime("%Y-%m-%d")
        db = _get_db()
        try:
            row = db.execute(
                "SELECT llm_summary, digest FROM memory_layers WHERE layer='day' AND period=?",
                (yday,),
            ).fetchone()
        finally:
            db.close()
        if row:
            r = dict(row) if not isinstance(row, dict) else row
            body = (r.get("llm_summary") or r.get("digest") or "").strip()
            if body:
                t3_block = f"── 昨天 ──\n{_clip(body, DAY_BLOCK_MAX_CHARS)}"
    except Exception:
        logger.debug("day row unavailable", exc_info=True)

    # 7. 组块（时间序：昨天 → 已封时段 → 当前时段至今 → 个体折叠 → 突发压缩 → 思绪）
    sections: List[str] = []
    if t3_block:
        sections.append(t3_block)
    sections.extend(t2_blocks)
    if t15_block and cur_slot:
        sections.append(f"── 今天{cur_slot[0]}至今 ──\n{t15_block}")  # slot 行进行时态
    sections.extend(t1_entries)
    if burst_lines:
        sections.append("── 突发窗口压缩 ──\n" + "\n".join(burst_lines))

    prev_session_start = _prev_session_started_at(session_db, current_session_id)
    thought = _gated_thought(prev_session_start, now_ts)
    if thought:
        sections.append(f"── 临睡前留下的思绪 ──\n{thought}")

    sys_blocks: List[dict] = []
    if sections:
        content = (
            "[我的最近经历]\n\n"
            + "\n\n".join(sections)
            + "\n\n更早的经历用 recall_memory 查询。\n[/我的最近经历]"
        )
        sys_blocks.append({
            "role": "user",
            "content": content,
            "_sys_tool": "experience_stream",
        })

    return {"raw_messages": raw_messages, "sys_blocks": sys_blocks}


def _clip(text: str, limit: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit] + "…"


def _prev_session_started_at(session_db, current_session_id: str) -> float:
    """当前场之外、最近一场 session 的开始时间（思绪新鲜度门用）。"""
    try:
        rows = session_db._conn.execute(
            "SELECT started_at FROM sessions WHERE id != ? AND started_at IS NOT NULL "
            "ORDER BY started_at DESC LIMIT 1",
            (current_session_id or "",),
        ).fetchall()
        for r in rows:
            v = r["started_at"] if not isinstance(r, dict) else r.get("started_at")
            try:
                return float(v)
            except (TypeError, ValueError):
                continue
    except Exception:
        pass
    return 0.0


def fallback_raw(session_db, current_session_id: str) -> List[dict]:
    """兜底：当前 session 全量原文（旧 _load_prior_messages 语义）。"""
    if not session_db or not current_session_id:
        return []
    msgs = session_db.get_messages(current_session_id)
    return seg_to_api(msgs or [])
