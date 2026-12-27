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

import copy
import json
import logging
import re
import threading
import time
from collections import OrderedDict
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# ── 预算常量（单一事实源；scheduler 的熔断从本模块导入）────────────────

T0_WINDOW_S = 60 * 60            # 流水窗口：最近 60 分钟原文（原文就该在流水里，
                                  # 不靠摘要保管——zhp 2026-12-12 18:00 口径）
T1_MAX_ITEMS = 6                 # 个体折叠封顶（溢出即被 slot 行吸收）
T1_ITEM_MAX_CHARS = 400          # 单条折叠截断
T2_MAX_BLOCKS = 4                # 今天已封时段块数上限
SLOT_BLOCK_MAX_CHARS = 800       # 时段块截断
DAY_BLOCK_MAX_CHARS = 800        # 日块截断
# 原文条数熔断——纯病态防护（2026-12-10 zhp：轮次不是上下文的边界，预算才是）。
# 旧值 160 与已退役的「延续长度闸」同源；当时字符口径量的是 DB 原文（失真），
# 条数当保险。现在字符按交付形态精确计，条数就该退回"防病"角色：一天确实
# 会攒出几百条小消息（voice 逐句一行），而几百条 × 几十字远不到字符水位——
# 拿 160 条砍它们是拿错的尺子。放开到 400，只拦真正的失控。
SESSION_CONTEXT_HARD_LIMIT = 400
# T0 交付预算（2026-12-01 400 事故根修；2026-12-10 zhp 口径重定）：
#   · 事故本体：条数熔断在 token 时代口径失真——167 条 ≈106K tokens（单条
#     巨石 tool 结果可 51K 字）+工具 schema ≈20-30K → 越过 DeepSeek 128K。
#   · 旧口径错在「量 DB 原文」：wake 内的旧工具结果在 agent 层早已被指针化
#     （只改 payload 不动 DB），拿 12.6 万字的原文尺寸去卡 4.2 万字的实际
#     payload → 2026-12-10 19:01 实案：上一段（飞书 73 会话汇总，134 条）被
#     整段降级成一行摘要再砍到 120 字，刚交付的文档/收件人/回读确认全丢，
#     而那段真实进模型的形态才 2.3 万 token，离折叠线还差两倍多。
#   现口径（zhp 拍板四条）：
#     1. 量「压缩后」——_delivery_costs_by_segment 走
#        infrastructure.ai.tool_compaction，镜像 agent 三层工具压缩后的形态
#        再计数，与模型真实负担对齐（口径单一事实源，两边永不各算各的）；
#     2. 水位式——后文长到水位才回头替换前文，没到就让它继续长；
#     3. 保尾——真超预算也只截段头、保留段尾（发出动作/rest 自述都在尾部），
#        绝不整段丢弃；
#     4. 摘要不截断——降级行按 T1 同口径 400 字，不再砍 120。
#   水位取值：80K 交付字符 ≈44K tokens；加工具 schema（≈14K）+ system（≈1.2K）
#   仍远低于 agent 折叠线（76.8K tokens）。T0 只当病态防护，**不该抢在折叠层
#   之前动手**——zhp 口径："宁可它继续长着，长到一定程度才回头替换前文"，
#   那个"一定程度"是折叠层的水位，不是这里。
T0_CHAR_BUDGET = 80000
# 段内保尾后被截掉的头部的标记文案（进 raw_messages 的 user 行；框架口吻，
# 不冒充人类发言）
# 段内「我的话」预留额度上限（见 _trim_segment_tail：保尾前先给发言留一块）
SPEECH_RESERVE_MAX_CHARS = 4000
# 流水里「话」的额度：先预算发言（我的话 + 人的话），工具行用剩下的。
SPEECH_FLOW_SHARE = 0.45          # 最多占流水预算的 45%
SPEECH_FLOW_MAX_CHARS = 40000
SPEECH_FLOW_MAX_ROWS = 240
SPEECH_DIGEST_ITEM_CHARS = 160      # 折叠带里单句发言的上限
SPEECH_DIGEST_TOTAL_CHARS = 6000    # 折叠带里「我说过」的总预算（新→旧分配）
T0_TRIM_NOTE = "（此前 {minutes} 分钟共 {n} 条已压缩省略，原文在库；需要细节调 recall_tool_result / recall_memory 查。）"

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
# 字样与「读侧」同源：domain/wake_envelope.py（2026-12-24 收口，别处不再抄）。
from domain.wake_envelope import LEGACY_DIRECTIVE_MARKERS as _WAKE_DIRECTIVE_MARKERS  # noqa: E402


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


def _delivery_costs_by_segment(
    segments: List[Tuple[str, int, List[dict]]]
) -> Dict[Tuple[str, int], List[int]]:
    """每行的「交付字符数」（agent 三层工具压缩后的形态），按 (sid, seg) 归段。

    near-end 窗口跨段全局计算——agent 的 _compact_old_tool_messages 数的是
    整个 payload；逐段各算一遍会把每段都当成"最近 depth 条"，全量原文虚高。
    never-throw：估算失败退回 DB 原始尺寸（宁可多算，不可漏算）。
    """
    try:
        from infrastructure.ai.tool_compaction import estimate_segments_delivery_chars

        matrix = estimate_segments_delivery_chars([seg for _sid, _i, seg in segments])
        out: Dict[Tuple[str, int], List[int]] = {}
        for (sid, idx, _seg), costs in zip(segments, matrix):
            out[(sid, idx)] = costs
        return out
    except Exception:
        logger.debug("delivery-cost estimation failed; fallback to raw sizes", exc_info=True)
        return {
            (sid, idx): [len(str(m.get("content") or ""))
                         + len(json.dumps(m.get("tool_calls") or "", ensure_ascii=False))
                         for m in seg]
            for sid, idx, seg in segments
        }


def _seg_to_api_with_costs(
    seg: List[dict], costs: List[int]
) -> Tuple[List[dict], List[int]]:
    """seg_to_api + 与 API 行对齐的交付字符数（system 行两处都跳过）。"""
    out: List[dict] = []
    api_costs: List[int] = []
    for i, m in enumerate(seg):
        if m.get("role") == "system":
            continue
        out.extend(seg_to_api([m], strip_directives=True))
        api_costs.append(costs[i] if i < len(costs) else (
            len(str(m.get("content") or ""))
            + len(json.dumps(m.get("tool_calls") or "", ensure_ascii=False))))
    return out, api_costs


# ── 「我的话」守护（2026-12-12 zhp 口径）────────────────────────────────
# zhp 原话：「你的原话会被动，因为你的原话是工具调用」——但压缩的目标不该是
# 把我说的话抹掉，而是把参数剃掉、把正文留下来。段内保尾只从尾部往前装，
# 于是段头一旦装不下，我说过的整段发言会连行消失（12-12 实测 wake 里出现
# 「此前 10 分钟共 164 条已压缩省略」而其中含我自己的汇报）。故补这一步：
# 被丢掉的段头里，凡是「我的话」/「人的话」都捞回来，预算不够就压成短句
# 摘要并显式标注省略条数（宁可见地少，不可无声消失）。
SPEECH_TOOL_NAMES = frozenset({
    "send_message",        # 对外发言（语音/飞书/微信/群）
    "send_chat_message",   # 兼容旧名
})


def _speech_atom(api: List[dict], i: int) -> Optional[List[int]]:
    """从第 i 行起切一个完整协议原子（assistant 调用 + 它的 tool 结果）。

    不是「我的话」就返回 None。user 行 = 人的话；assistant 带正文 = 我的话；
    assistant 调用发言类工具 = 我说的那句（正文在入参里）。
    """
    m = api[i]
    role = m.get("role")
    if role == "user":
        return [i] if str(m.get("content") or "").strip() else None
    if role != "assistant":
        return None
    tcs = m.get("tool_calls")
    if not tcs:
        return [i] if str(m.get("content") or "").strip() else None
    names = []
    for tc in tcs if isinstance(tcs, list) else []:
        fn = (tc or {}).get("function") or {}
        names.append(str(fn.get("name") or ""))
    if not any(n in SPEECH_TOOL_NAMES for n in names):
        return None
    atom = [i]
    declared = {str((tc or {}).get("id") or "") for tc in tcs if isinstance(tc, dict)}
    j = i + 1
    while j < len(api) and api[j].get("role") == "tool":
        if str(api[j].get("tool_call_id") or "") not in declared:
            break
        atom.append(j)
        j += 1
    return atom


def _slim_speech_row(m: dict) -> dict:
    """发言类调用压成「只留正文」的形态：剃掉 wait_reply/channel/附件等参数。

    仍然是一条合法的 assistant tool_calls（id 不变），所以配对不乱；省下的是
    参数体积，保住的是我到底说了什么。
    """
    tcs = m.get("tool_calls")
    new_tcs = []
    for tc in tcs if isinstance(tcs, list) else []:
        fn = (tc or {}).get("function") or {}
        name = str(fn.get("name") or "")
        if name not in SPEECH_TOOL_NAMES:
            new_tcs.append(dict(tc))
            continue
        try:
            args = json.loads(fn.get("arguments") or "{}")
        except Exception:
            args = {}
        text = str(args.get("text") or args.get("message") or "").strip()
        slim: Dict[str, Any] = {"text": text}
        ch = args.get("channel") or args.get("chat")
        if ch:
            slim["channel"] = ch if isinstance(ch, str) else str(ch)
        new_tcs.append({
            "id": tc.get("id"),
            "type": "function",
            "function": {"name": name,
                         "arguments": json.dumps(slim, ensure_ascii=False)},
        })
    out = dict(m)
    out["tool_calls"] = new_tcs
    return out


def _rescue_head_speech(
    api: List[dict], costs: List[int], head_end: int, budget: int, rows_left: int
) -> Tuple[List[dict], List[int]]:
    """把被丢段头里的「话」捞回来，返回 (行, 成本)。预算/条数都不超。"""
    if budget <= 0 or rows_left <= 0 or head_end <= 0:
        return [], []
    picked: List[dict] = []
    used = 0
    i = 0
    while i < head_end:
        atom = _speech_atom(api, i)
        if not atom:
            i += 1
            continue
        i = atom[-1] + 1
        cand: List[dict] = []
        est = 0
        for idx in atom:
            row = api[idx]
            if row.get("role") == "assistant" and row.get("tool_calls"):
                row = _slim_speech_row(row)
                c = len(json.dumps(row, ensure_ascii=False))
            elif row.get("role") == "tool":
                body = str(row.get("content") or "")
                # 结果行只留成败与编号，正文不必占位（原文在库可按 id 召回）
                row = {"role": "tool",
                       "tool_call_id": row.get("tool_call_id"),
                       "name": row.get("name"),
                       "content": body[:24]}
                c = len(body[:24])
            else:
                c = costs[idx] if idx < len(costs) else len(str(row.get("content") or ""))
            cand.append(row)
            est += c
        if used + est > budget or len(picked) + len(cand) > rows_left:
            continue  # 这一句装不下：宁可少装，不超预算（标记行交代省略条数）
        used += est
        picked.extend(cand)
    if not picked:
        return [], []
    return picked, [len(json.dumps(r, ensure_ascii=False)) for r in picked]


def _slim_atom_rows(api: List[dict], atom: List[int]) -> Tuple[List[Tuple[int, dict]], int]:
    """把一个发言原子压成最省的行：正文保留，工具结果只留前 24 字。

    返回 [(行下标, 行), ...] 与总估算成本。
    """
    rows: List[Tuple[int, dict]] = []
    est = 0
    for idx in atom:
        row = api[idx]
        if row.get("role") == "assistant" and row.get("tool_calls"):
            row = _slim_speech_row(row)
            est += len(json.dumps(row, ensure_ascii=False))
        elif row.get("role") == "tool":
            body = str(row.get("content") or "")
            row = {
                "role": "tool",
                "tool_call_id": row.get("tool_call_id"),
                "name": row.get("name"),
                "content": body[:24],
            }
            est += len(body[:24]) + 48
        else:
            row = dict(row)
            est += len(str(row.get("content") or ""))
        rows.append((idx, row))
    return rows, est


def _assemble_rows(
    api: List[dict],
    costs: List[int],
    budget_left: int,
    max_rows: int,
    must_keep: set,
) -> Tuple[List[dict], List[int], int]:
    """在预算内挑行：必保行（我的话/人的话）优先装，余量再从段尾往前装。

    返回 (保留行, 每行成本, 丢弃条数)。协议配对强制收拢——孤儿 tool 结果会让
    OpenAI 报 400，缺了 tool 结果的 assistant 调用同样非法。
    """
    if not api or budget_left <= 0 or max_rows <= 0:
        return [], [], len(api)
    chosen: Dict[int, dict] = {}
    chosen_cost: Dict[int, int] = {}
    used = 0
    # 1) 必保发言（瘦身后成本极小，先占额度）
    for start in sorted(must_keep):
        atom = _speech_atom(api, start) or [start]
        rows, est = _slim_atom_rows(api, atom)
        if len(chosen) + len(rows) > max_rows or used + est > budget_left:
            continue
        per = max(est // max(len(rows), 1), 1)
        for i, row in rows:
            chosen[i] = row
            chosen_cost[i] = per
        used += est
    # 2) 余量：段尾往前装满（段尾是刚做完的事）
    for i in range(len(api) - 1, -1, -1):
        if i in chosen:
            continue
        c = costs[i] if i < len(costs) else len(str(api[i].get("content") or ""))
        if len(chosen) + 1 > max_rows or used + c > budget_left:
            continue
        chosen[i] = api[i]
        chosen_cost[i] = c
        used += c
    if not chosen:
        return [], [], len(api)
    # 3) 配对收拢
    parent: Dict[str, int] = {}
    for i, m in enumerate(api):
        if m.get("role") == "assistant" and m.get("tool_calls"):
            tcs = m["tool_calls"]
            if isinstance(tcs, str):
                try:
                    tcs = json.loads(tcs)
                except Exception:
                    tcs = []
            for tc in tcs if isinstance(tcs, list) else []:
                cid = str((tc or {}).get("id") or "")
                if cid:
                    parent[cid] = i
    changed = True
    while changed:
        changed = False
        tool_ids = {
            str(api[j].get("tool_call_id") or "")
            for j in chosen
            if api[j].get("role") == "tool"
        }
        for i in list(chosen):
            m = api[i]
            drop = False
            if m.get("role") == "tool":
                p = parent.get(str(m.get("tool_call_id") or ""))
                if p is not None and p not in chosen:
                    drop = True
            elif m.get("role") == "assistant" and m.get("tool_calls"):
                tcs = m["tool_calls"]
                if isinstance(tcs, str):
                    try:
                        tcs = json.loads(tcs)
                    except Exception:
                        tcs = []
                ids = [str((tc or {}).get("id") or "") for tc in tcs if isinstance(tc, dict)]
                if any(cid and cid not in tool_ids for cid in ids):
                    drop = True
            if drop:
                chosen.pop(i, None)
                chosen_cost.pop(i, None)
                changed = True
    if not chosen:
        return [], [], len(api)
    order = sorted(chosen)
    return [chosen[i] for i in order], [chosen_cost[i] for i in order], len(api) - len(chosen)


def _trim_segment_tail(
    api: List[dict], costs: List[int], budget_left: int, *, max_rows: int | None = None
) -> Tuple[List[dict], List[int], int]:
    """段内保尾：在本段预算内从尾部往前装，返回 (保留行, 保留行成本, 丢弃条数)。

    保留集合永远从段尾取——刚做完的事（发出动作、rest 自述）在尾部；
    头部被丢弃的条数进标记行。tool 配对被撞断时向前收拢到 assistant 调用行，
    防止孤儿 tool 结果（协议 400）。
    """
    if budget_left <= 0 or not api:
        return [], [], len(api)
    limit = len(api) if max_rows is None else min(len(api), max(max_rows, 0))
    if limit <= 0:
        return [], [], len(api)
    # 「我的话」预备额度：保尾只从尾部往前装，预算被工具结果吃满时段头的发言
    # 一句都捞不回来（实测 24K 预算下 rescue 颗粒无收）。故先划出一小块给发言，
    # 尾部让出这部分——宁可少留两条工具结果，也不让我说过的话无声消失。
    reserve = min(budget_left // 5, SPEECH_RESERVE_MAX_CHARS)
    tail_budget = max(budget_left - reserve, 0)
    keep_from = len(api)
    used = 0
    for i in range(len(api) - 1, len(api) - 1 - limit, -1):
        if i < 0:
            break
        c = costs[i] if i < len(costs) else 0
        if used + c > tail_budget:
            break
        used += c
        keep_from = i
    if keep_from >= len(api):
        return [], [], len(api)
    # 配对整理：保留区首行若是 tool 结果，它的 assistant 父行落在被截区 →
    # 要么把父行带进来（有配额时），要么把这行孤儿结果丢掉。OpenAI 协议
    # 要求 tool 结果有父 assistant 调用，残缺配对直接 400。
    floor = len(api) - limit
    while keep_from > floor and api[keep_from].get("role") == "tool":
        keep_from -= 1
    while keep_from < len(api) and api[keep_from].get("role") == "tool":
        keep_from += 1
    if keep_from >= len(api):
        return [], [], len(api)
    kept = api[keep_from:]
    kept_costs = [costs[i] if i < len(costs) else 0
                  for i in range(keep_from, len(api))]
    # 段头被丢弃的部分里，把「我的话 / 人的话」捞回来（预算与条数共享）
    rescue_rows, rescue_costs = _rescue_head_speech(
        api, costs, keep_from, budget_left - used, limit - len(kept))
    if rescue_rows:
        kept = rescue_rows + kept
        kept_costs = rescue_costs + kept_costs
        return kept, kept_costs, max(keep_from - len(rescue_rows), 0)
    return kept, kept_costs, keep_from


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
        out = _render(session_db, current_session_id, now_ts)
        # 段正文可能是缓存里只读共享的（见 _SegmentStore）：交出去的保留行深拷
        # 一份，下游怎么改（补配对、转工具对、就地压缩）都碰不到缓存。
        out["raw_messages"] = copy.deepcopy(out["raw_messages"])
        return out
    except Exception:
        logger.warning("experience stream render failed, falling back to verbatim", exc_info=True)
        try:
            return {"raw_messages": fallback_raw(session_db, current_session_id), "sys_blocks": []}
        except Exception:
            return {"raw_messages": [], "sys_blocks": []}


# ── 段正文保温（2026-12-25 zhp 点头「经历流改增量」）─────────────────────
# 按段取料（12-23）解决的是「不读无关的段」；还剩一层浪费：读过的段每次唤醒
# 都重新取。T0 窗 60 分钟、对话十几秒一句——窗里早已封口的段每次原样重取
# （真机库时钟拨回 12-24 20:00 重放：一次取 8,400 行，83% 在封口段里，只有
# ~320 行真进上下文；离线 136ms，安静的下午 1,800 行只要 22ms）。
#
# 做法：按段记住「取回来的行」。段的身份 = (session, 段号)；新鲜度 = 段清单
# 里的 (条数, 首行号, 末行号)——messages 只增不改（唯一的 UPDATE 是迁移补
# platform 字段，渲染不读它），这三个数没变 = 行没变，直接用上次取的；变了
# （被清理删过行）就重取并覆盖。只保温**封口段**（同场里后面还有更新的段号
# = 不会再长；还在长的当前段每次都变，占位不划算）。清单查得出来这三个数才
# 保温，查不出来（老库/替身）照常每次取。
#
# 行对象只读共享：渲染期间谁都不改它们，交出去的保留行在
# render_experience_stream 里深拷一份。占用的行数有上限：一轮要保温的量超过
# 上限就整轮不保温（边放边挤=每轮都白取，比不保温还差）；闲置超过
# SEGMENT_CACHE_IDLE_S 没被用到的段自动丢掉，内存不常驻。

SEGMENT_CACHE_MAX_ROWS = 12000
SEGMENT_CACHE_IDLE_S = 15 * 60


class _SegmentStore:
    """一个库一份的段正文保温。线程安全：取料在并行池线程里跑。"""

    __slots__ = ("_lock", "_entries", "_rows")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # (sid, idx) → [stamp, rows, 上次用到时刻]；OrderedDict = 最久没用的在前面
        self._entries: "OrderedDict[Tuple[str, int], list]" = OrderedDict()
        self._rows = 0

    def begin(self, planned_rows: int) -> bool:
        """一次渲染开头：这一轮要保温的行数超过上限 → 清空并返回 False（这一轮不保温）。"""
        with self._lock:
            if planned_rows > SEGMENT_CACHE_MAX_ROWS:
                self._entries.clear()
                self._rows = 0
                return False
            return True

    def get(self, key: Tuple[str, int], stamp: tuple, now: float) -> Optional[List[dict]]:
        """新鲜度戳对得上 → 上次取的行（同一批对象，调用方只许读）；对不上 None。"""
        with self._lock:
            hit = self._entries.get(key)
            if hit is None or hit[0] != stamp:
                return None
            hit[2] = now
            self._entries.move_to_end(key)
            return list(hit[1])

    def put(self, key: Tuple[str, int], stamp: tuple, rows: List[dict], now: float) -> bool:
        """记下一段的行。行与戳对不上（条数/首末行号不一致）或单段超过上限不记。"""
        if not rows or len(rows) != stamp[0] or len(rows) > SEGMENT_CACHE_MAX_ROWS:
            return False
        try:
            ids = [int(r.get("id")) for r in rows]
        except (TypeError, ValueError, AttributeError):
            return False
        if min(ids) != stamp[1] or max(ids) != stamp[2]:
            return False
        with self._lock:
            old = self._entries.pop(key, None)
            if old is not None:
                self._rows -= len(old[1])
            self._entries[key] = [stamp, tuple(rows), now]
            self._rows += len(rows)
        return True

    def sweep(self, max_idle_s: float, now: float) -> None:
        """渲染收尾：闲置超过 max_idle_s 没被用到的段丢掉。"""
        with self._lock:
            for key in [k for k, e in self._entries.items() if now - e[2] > max_idle_s]:
                _s, rows, _t = self._entries.pop(key)
                self._rows -= len(rows)

    def rows_cached(self) -> int:
        with self._lock:
            return self._rows


def _segment_store(session_db) -> Optional[_SegmentStore]:
    """取这个库的保温池（没有就挂一个）；挂不上属性的库对象返回 None＝不保温。"""
    store = getattr(session_db, "_experience_segment_store", None)
    if type(store) is _SegmentStore:
        return store
    store = _SegmentStore()
    try:
        session_db._experience_segment_store = store  # type: ignore[attr-defined]
    except Exception:
        return None
    return store


def _segment_stamp(meta: Any) -> Optional[tuple]:
    """段的新鲜度戳 (条数, 首行号, 末行号)；清单行缺项返回 None。"""
    if not isinstance(meta, dict):
        return None
    try:
        n, lo, hi = int(meta.get("n") or 0), meta.get("lo"), meta.get("hi")
    except (TypeError, ValueError):
        return None
    if lo is None or hi is None:
        return None
    try:
        return (n, int(lo), int(hi))
    except (TypeError, ValueError):
        return None


def _collect_segments(
    session_db, current_session_id: str, now_ts: float
) -> List[Tuple[str, int, List[dict]]]:
    """收集参与渲染的段 (session_id, seg_idx, messages)。

    2026-12-23（zhp「组装 0.5 秒以内都不可接受」）：以前是「列出窗内 session →
    每场全量拉正文」。36 小时里 26 场 / 1.7 万条，而真正进上下文的只有 T0 窗
    内十几段 + 最新 6 条折叠摘要——其余 1.7 万条只是为了算一句摘要就被读了一遍。
    现在按段取料：先查段清单（聚合查询），再只把**要进上下文**的段正文取回来
    （T0 窗内的段 + 最新 ≤T1_MAX_ITEMS 条折叠段 + 需要虚拟切段的巨石段）。
    渲染结果逐字不变；任何异常退回旧的整场读取（never-throw 兜底）。

    2026-12-25：取回的段正文按段保温（见 _SegmentStore）——段清单里
    (条数, 首行号, 末行号) 没变的段不再重取，只重取还在长的那一段。
    """
    try:
        return _collect_segments_selective(session_db, current_session_id, now_ts)
    except Exception:
        logger.debug("selective segment collect failed; full fetch fallback", exc_info=True)
        return _collect_segments_full(session_db, current_session_id, now_ts)


def _rows_as_dicts(rows) -> List[dict]:
    out: List[dict] = []
    for r in rows or []:
        if isinstance(r, dict):
            out.append(r)
            continue
        try:
            out.append(dict(r))
        except Exception:
            out.append({})
    return out


def _collect_segments_selective(
    session_db, current_session_id: str, now_ts: float
) -> List[Tuple[str, int, List[dict]]]:
    conn = session_db._conn
    window_start = now_ts - _SEGMENT_WINDOW_S
    rows = conn.execute(
        "SELECT DISTINCT session_id FROM messages WHERE timestamp >= ?",
        (window_start,),
    ).fetchall()
    sids: List[str] = []
    for d in _rows_as_dicts(rows):
        sid = d.get("session_id")
        if sid:
            sids.append(sid)
    if current_session_id and current_session_id not in sids:
        sids.append(current_session_id)
    if not sids:
        return []

    # 与旧路径同语义：这些 session 的段号若本实例没记着就从库里恢复。
    # 这是「跨实例冷启动恢复」的唯一入口（advance_segment 依赖它，见
    # SessionDB._restore_segment_index 注释）——按段取料不能把这个副作用弄丢。
    for sid in sids:
        try:
            session_db._restore_segment_index(sid)
        except Exception:
            pass

    placeholders = ",".join("?" * len(sids))
    # 清单顺带量出每段的首末行号：和条数一起当「这段的行变没变」的新鲜度戳
    # （行号 = rowid，清单本来就逐行走到，不多读一页）。
    meta = _rows_as_dicts(conn.execute(
        "SELECT session_id AS sid, CAST(COALESCE(segment_index, 0) AS INTEGER) AS idx, "
        "COUNT(*) AS n, MIN(timestamp) AS st, MAX(timestamp) AS et, "
        "MIN(id) AS lo, MAX(id) AS hi "
        f"FROM messages WHERE session_id IN ({placeholders}) "
        "GROUP BY sid, idx",
        tuple(sids),
    ).fetchall())
    meta_by_sid: Dict[str, List[dict]] = {}
    meta_by_key: Dict[Tuple[str, int], dict] = {}
    for m in meta:
        meta_by_sid.setdefault(str(m.get("sid") or ""), []).append(m)
        try:
            meta_by_key[(str(m.get("sid") or ""), int(m.get("idx") or 0))] = m
        except (TypeError, ValueError):
            continue
    # 封口段 = 同场里后面还有更新的段号（段号只往前走，封了口的不会再长）
    last_idx = {
        sid: max(int(m.get("idx") or 0) for m in segs)
        for sid, segs in meta_by_sid.items()
        if sid
    }

    # 该取正文的段：T0 窗内（原文进上下文）+ 最新 ≤T1_MAX_ITEMS 条折叠段
    # （折叠摘要的第一档原料是段内 rest 自述，要正文）+ 可能要虚拟切段的巨石段。
    need: List[Tuple[str, int]] = []
    t0_start = now_ts - T0_WINDOW_S
    fold_meta: List[Tuple[float, str, int]] = []
    for sid, segs in meta_by_sid.items():
        if not sid:
            continue
        for m in segs:
            idx = int(m.get("idx") or 0)
            end_ts = m.get("et") or m.get("st") or 0.0
            n = int(m.get("n") or 0)
            span = float(m.get("et") or 0.0) - float(m.get("st") or 0.0)
            if end_ts and end_ts >= t0_start:
                need.append((sid, idx))
            else:
                fold_meta.append((float(end_ts or 0.0), sid, idx))
            # 单段 session 的巨石段防御（同旧路径条件，先用元数据判，避免白读）
            if len(segs) == 1 and n > 12 and span > 30 * 60:
                need.append((sid, idx))
    fold_meta.sort(key=lambda x: x[0])
    for _end, sid, idx in fold_meta[-T1_MAX_ITEMS:]:
        need.append((sid, idx))

    # 先问保温池：清单戳没变的封口段直接用上次取的行，其余（还在长的当前段、
    # 变过的段）才真去库里取。
    now = time.monotonic()
    store = _segment_store(session_db)
    keep = {(sid, idx) for sid, idx in dict.fromkeys(need) if idx < last_idx.get(sid, idx)}
    over_cap = False
    if store is not None:
        planned = sum(int((meta_by_key.get(k) or {}).get("n") or 0) for k in keep)
        if not store.begin(planned):
            over_cap = True
            store = None      # 这一轮要保温的量超过上限：整轮不保温，别边放边挤
    bodies: Dict[Tuple[str, int], List[dict]] = {}
    missing = 0
    fetched_rows = 0
    warm_rows = 0
    for sid, idx in dict.fromkeys(need):
        key = (sid, idx)
        stamp = _segment_stamp(meta_by_key.get(key))
        warm = store is not None and stamp is not None and key in keep
        rows = store.get(key, stamp, now) if warm else None
        if rows is None:
            try:
                rows = session_db.get_segment_messages(sid, idx)
            except Exception:
                rows = []
                missing += 1
            fetched_rows += len(rows)
            if warm and rows:
                store.put(key, stamp, rows, now)
        else:
            warm_rows += len(rows)
        bodies[key] = rows
    if store is not None:
        store.sweep(SEGMENT_CACHE_IDLE_S, now)
    if need:
        logger.info(
            "experience stream segments: need=%d keep=%d fetched_rows=%d warm_rows=%d "
            "cached_rows=%d%s",
            len(need), len(keep), fetched_rows, warm_rows,
            store.rows_cached() if store is not None else 0,
            " cache=off(over_cap)" if over_cap else "",
        )
    # 按段取料整体不可用（老库/假库没有这个方法）→ 退回旧全量路径，
    # 别静默渲染成空（正文进不了上下文 = 失忆，比慢严重得多）。
    if missing and not any(bodies.values()):
        raise RuntimeError("segment-wise fetch unavailable")

    segments: List[Tuple[str, int, List[dict]]] = []
    for sid, segs in meta_by_sid.items():
        if not sid:
            continue
        if len(segs) == 1:
            m = segs[0]
            body = bodies.get((sid, int(m.get("idx") or 0))) or []
            # 存量巨石段防御（单段但消息多、跨时长）——虚拟切段只在正文到手时做
            if body and len(body) > 12:
                span = seg_end_ts(body) - seg_start_ts(body)
                if span > 30 * 60:
                    virtual = split_monolith_segment(body)
                    if len(virtual) > 1:
                        for i, seg in enumerate(virtual, start=1):
                            segments.append((sid, i, seg))
                        continue
            if body:
                segments.append((sid, int(m.get("idx") or 0), body))
            continue
        for m in segs:
            idx = int(m.get("idx") or 0)
            body = bodies.get((sid, idx))
            if body:
                segments.append((sid, idx, body))
    return segments


def _collect_segments_full(
    session_db, current_session_id: str, now_ts: float
) -> List[Tuple[str, int, List[dict]]]:
    """旧路径：窗内 session 逐个全量拉正文（选择路径失败时的兜底）。"""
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
    return segments


def _render(session_db, current_session_id: str, now_ts: float) -> Dict[str, List[dict]]:
    # 1. 收集最近段：跨 session 按时间（36h 窗覆盖今天 + 昨晚）——按段取料，见
    #    _collect_segments（2026-12-23：只读要进上下文的段正文）。
    segments: List[Tuple[str, int, List[dict]]] = _collect_segments(
        session_db, current_session_id, now_ts)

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

    # 3. T0 流水（新→旧扫描；条数熔断 + 交付字符水位）。
    #    预算口径（zhp 2026-12-10 四条）：量压缩后的交付形态（工具结果按 agent
    #    指针化后的尺寸算，见 infrastructure.ai.tool_compaction）、水位式触发、
    #    超了只截段头保段尾（截断处留标记行，绝不整段丢弃）、降级摘要不截断。
    #    外加一条硬约束（zhp 2026-12-12 18:00）：流水先保「话」——我的话和人的
    #    话是原文里最不该丢的部分，工具行才是可牺牲的噪音。摘要只写「这段发生了
    #    什么」，不替原文保管逐句内容。
    raw_messages: List[dict] = []
    burst_lines: List[str] = []
    used_chars = 0
    # 预算口径是「整条经历流的交付尺寸」，near-end 窗口必须跨段全局数
    # （agent._compact_old_tool_messages 也是数整个 payload）——所以先把该窗口
    # 内全部段的原始消息摊平，一次估算出每行的交付尺寸。
    costs_by_seg = _delivery_costs_by_segment(raw_segments)
    seg_api: List[Tuple[str, int, List[dict], List[int]]] = []
    for sid, idx, seg in reversed(raw_segments):  # 新→旧
        api, api_costs = _seg_to_api_with_costs(seg, costs_by_seg.get((sid, idx)) or [])
        seg_api.append((sid, idx, api, api_costs))

    # 3a. 发言预占（跨段全局，新→旧）：每段哪些「话」必须留成原文行
    speech_budget = min(int(T0_CHAR_BUDGET * SPEECH_FLOW_SHARE), SPEECH_FLOW_MAX_CHARS)
    speech_used_chars = 0
    speech_rows = 0
    must_keep: Dict[Tuple[str, int], set] = {}
    reserved_cost: Dict[Tuple[str, int], int] = {}
    reserved_rows: Dict[Tuple[str, int], int] = {}
    for sid, idx, api, api_costs in seg_api:
        keep_here: set = set()
        cost_here = 0
        rows_here = 0
        i = 0
        while i < len(api):
            atom = _speech_atom(api, i)
            if not atom:
                i += 1
                continue
            i = atom[-1] + 1
            rows, est = _slim_atom_rows(api, atom)
            if speech_used_chars + est > speech_budget:
                continue
            if speech_rows + len(rows) > SPEECH_FLOW_MAX_ROWS:
                continue
            keep_here.add(atom[0])
            cost_here += est
            rows_here += len(rows)
            speech_used_chars += est
            speech_rows += len(rows)
        must_keep[(sid, idx)] = keep_here
        reserved_cost[(sid, idx)] = cost_here
        reserved_rows[(sid, idx)] = rows_here
    # 还没轮到的旧段，它们预占的额度必须先从预算里扣出来，否则新段段尾
    # 会把老段的话挤掉（预占就成了一句空话）。
    remaining_reserved_cost = sum(reserved_cost.values())
    remaining_reserved_rows = sum(reserved_rows.values())

    for sid, idx, api, api_costs in seg_api:
        remaining_reserved_cost -= reserved_cost.get((sid, idx), 0)
        remaining_reserved_rows -= reserved_rows.get((sid, idx), 0)
        seg_chars = sum(api_costs)
        if len(raw_messages) + len(api) <= SESSION_CONTEXT_HARD_LIMIT and (
            used_chars + seg_chars + remaining_reserved_cost <= T0_CHAR_BUDGET
        ):
            raw_messages = api + raw_messages  # 保持时间正序
            used_chars += seg_chars
            continue
        # 超预算：保尾截头（不是整段丢弃）。段尾是刚做完的事——发出动作、
        # rest 自述都在这里。头部换成一行标记，正文永在 DB。
        # 标记行自己占 1 条配额，先扣掉，条数熔断才守得住。
        rows_left = max(
            SESSION_CONTEXT_HARD_LIMIT - len(raw_messages) - 1 - remaining_reserved_rows, 0)
        budget_left = max(T0_CHAR_BUDGET - used_chars - remaining_reserved_cost, 0)
        kept_api, kept_costs, dropped_n = _assemble_rows(
            api, api_costs, budget_left, rows_left, must_keep.get((sid, idx)) or set())
        if kept_api:
            st = datetime.fromtimestamp(seg_start_ts(seg) or now_ts)
            et = datetime.fromtimestamp(seg_end_ts(seg) or now_ts)
            note = T0_TRIM_NOTE.format(
                minutes=max(int((seg_end_ts(seg) - seg_start_ts(seg)) // 60), 1),
                n=dropped_n,
            )
            # 不加 _sys_tool：这是历史里的一行框架说明，保持 user 原样即可
            # （打 tag 会被 _convert_user_to_tool 转成假工具对，等于凭空多一个
            # 工具名教模型去调）。
            head_row = {"role": "user", "content": note}
            raw_messages = [head_row, *kept_api] + raw_messages
            used_chars += sum(kept_costs) + len(note)
            # 不另写「突发窗口压缩」折叠行：段尾原文已带记忆，再加一条同段
            # 摘要等于同一段内容出现两遍（重复=噪音，浪费 token）。
            logger.info(
                "T0 tail-keep: segment %s#%s kept=%d dropped_head=%d "
                "(delivered=%s chars, budget_left=%s)",
                sid, idx, len(kept_api), dropped_n, seg_chars, budget_left,
            )
            continue
        # 预算被前文吃光 / 条数已满：整段进折叠带，摘要只说「这一段发生了什么」。
        # 我的话不靠摘要保管——流水窗口内已保成原文行（见 3a 发言预占），
        # 这里若再贴逐句清单就是把同一批话以「摘要」的名义复述一遍
        # （zhp 2026-12-12 18:00 明确否掉这个形状）。
        st = datetime.fromtimestamp(seg_start_ts(seg) or now_ts)
        et = datetime.fromtimestamp(seg_end_ts(seg) or now_ts)
        block = (
            f"{st.strftime('%H:%M')}-{et.strftime('%H:%M')} "
            f"{fold_of_segment(seg, sid, idx)}"
        )
        # 整块 append（含换行）：外层按块 reverse，拆两行会把顺序倒过来
        burst_lines.append(block)
    # 新增：窗口里丢掉的话，兜底再补一轮（预占被条数/预算卡掉时）
    burst_lines.reverse()

    # 4. 折叠带：T1 个体（最新 ≤6）+ 其余由 slot 行吸收
    folds: List[dict] = []
    for sid, idx, seg in fold_segments:
        folds.append({
            "key": f"{sid}#{idx}",
            "end_ts": seg_end_ts(seg) or seg_start_ts(seg),
            "body": fold_of_segment(seg, sid, idx),
            "seg": seg,   # 供「我说过」原文行使用（正文在入参里，摘要读不到）
        })
    folds.sort(key=lambda f: f["end_ts"])
    t1_folds = folds[-T1_MAX_ITEMS:] if folds else []

    t1_entries: List[str] = []
    for f in t1_folds:
        tr = datetime.fromtimestamp(f["end_ts"]).strftime("%H:%M") if f["end_ts"] else ""
        body = f["body"]
        # 摘要=经历（这一段发生了什么），不替原文记账——我的原话归近期对话流水
        # 保原文，见 T0 段（zhp 2026-12-12 18:00 口径：「原文应该维护在近期对话
        # 流水，那里应该是这一段里比较重要的事、比较重要的经历」）。
        t1_entries.append(f"── {tr} ──\n{body}")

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
