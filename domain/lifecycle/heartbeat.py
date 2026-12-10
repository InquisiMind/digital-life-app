"""L4 唤醒 prompt 构建。

核心职责：
  1. 根据唤醒原因（reason）和待处理事件构建 action_prompt（要立刻做的事）
  2. 构建 ref_context（参考材料：今日目标、记忆、规则、汇报策略等）
  3. 单事件唤醒：内联事件详情到 prompt，模型可直接回复
  4. 多事件唤醒：只显示清单，让模型逐个 sense_event_detail 消费

唤醒 prompt 结构：
  action_prompt = 唤醒原因 + 消息内容 + 执行要求
  ref_context = 今日目标 + 记忆上下文 + 自审提示 + 汇报策略 + 向量召回 + 事件摘要
"""

from __future__ import annotations

import logging
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger("digital_life.lifecycle.heartbeat")

_repo_root = Path(__file__).resolve().parents[2]
if str(_repo_root) not in sys.path:
    sys.path.insert(0, str(_repo_root))

# 唤醒实体追踪：记录 wake prompt 中 [实体触发记忆] 块已展示的 memory ID
# scheduler 在 prompt 构建后读取这些 ID，传给 AIAgent.mark_memories_presented()
# 防止 mid-session 重复注入相同的记忆
_presented_memory_ids: set[str] = set()

# 唤醒事件追踪：记录 wake prompt 中展示的事件 ID
# cron_lifecycle 在 mid-session 注入时检查这些 ID，避免重复注入已展示的事件
_presented_event_ids: set[int] = set()


def get_presented_memory_ids() -> set[str]:
    """返回并清空本次 wake prompt 中已展示的实体记忆 ID 集合。

    scheduler 在 prompt 构建后调用此方法，将 ID 传给 AIAgent.mark_memories_presented()，
    防止 mid-session 的 _inject_entity_recall 重复注入相同记忆。
    """
    global _presented_memory_ids
    ids = _presented_memory_ids.copy()
    _presented_memory_ids.clear()
    return ids


def get_presented_event_ids() -> set[int]:
    """返回当前 wake prompt 中已展示的事件 ID 集合。

    不清空——同一 session 期间可能多次调用 _inject_events_to_running_session，
    每次都需要检查这批 ID。在下次 build_wake_prompt 时清空并重新记录。
    """
    global _presented_event_ids
    return _presented_event_ids.copy()


from domain.identity import wakeup_prompts  # noqa: E402

def _ctx_policy(reason: str) -> dict:
    """从事件注册表读取 context_policy，未注册事件返回空 dict（全部默认注入）。"""
    defn = _get_event_type(reason)
    return defn.context_policy if defn else {}


def _policy_flag(policy: dict, key: str, default: bool = True) -> bool:
    """读取 context_policy 中的布尔标记，默认 True（向后兼容未配置的事件类型）。"""
    return policy.get(key, default)


def _unified_layer_stats() -> tuple[str, list[str]]:
    """统一切片层体检: 查 chunks 表得 phase / cognition_state / freshness 取代链数。
    返回 (additional_lines, additional_warning_items) — 由 caller 拼到面板尾部。
    失败时返回 ([], []) 不阻塞。
    """
    try:
        from domain.memory.memory.recall.vector import _get_db_path
        import sqlite3 as _sqlite3
        db_path = _get_db_path()
        if not db_path.exists():
            return ([], [])
        conn = _sqlite3.connect(str(db_path)); conn.row_factory = _sqlite3.Row
        warn_items: list[str] = []
        lines: list[str] = []
        try:
            # phase 分布
            phase_rows = conn.execute(
                "SELECT phase, COUNT(*) AS n FROM chunks GROUP BY phase ORDER BY n DESC"
            ).fetchall()
            phase_str = " / ".join(f"{r['phase']}={r['n']}" for r in phase_rows if r["phase"])
            total_chunks = sum(r["n"] for r in phase_rows)
            if total_chunks:
                lines.append(f"  · 切片层 {total_chunks} 条 ({phase_str})")

            # cognition_state 分布(active / replaced / reinforced / archived / nascent / higher)
            state_rows = conn.execute("""
                SELECT cognition_state, COUNT(*) AS n
                FROM chunks WHERE phase='cognition'
                GROUP BY cognition_state ORDER BY n DESC
            """).fetchall()
            if state_rows:
                state_str = " / ".join(
                    f"{r['cognition_state'] or 'active-no-state'}={r['n']}"
                    for r in state_rows
                )
                lines.append(f"  · 认知状态 {state_str}")

            # 取代链 + 诞生链计数
            chain = conn.execute("""
                SELECT
                  SUM(CASE WHEN supersede_by IS NOT NULL THEN 1 ELSE 0 END) AS superseded,
                  SUM(CASE WHEN derived_from IS NOT NULL AND derived_from NOT IN ('', '[]') THEN 1 ELSE 0 END) AS derived
                FROM chunks
            """).fetchone()
            if chain and (chain["superseded"] or chain["derived"]):
                lines.append(
                    f"  · 取代链 {chain['superseded'] or 0} / 诞生链 {chain['derived'] or 0}"
                )

            # freshness 平均 + 陈旧率 < 0.1 占比 (推断归档趋势)
            try:
                avg_row = conn.execute(
                    "SELECT AVG(freshness) AS avg_fresh, "
                    "SUM(CASE WHEN freshness < 0.1 THEN 1 ELSE 0 END) AS stale_n, "
                    "COUNT(*) AS total FROM chunks WHERE freshness IS NOT NULL"
                ).fetchone()
                if avg_row and avg_row["total"]:
                    avg_fresh = avg_row["avg_fresh"] or 0
                    stale_n = avg_row["stale_n"] or 0
                    total = avg_row["total"]
                    lines.append(f"  · freshness avg={avg_fresh:.2f} · 陈旧(<0.1) {stale_n}/{total}")
                    if stale_n / max(1, total) > 0.3:
                        warn_items.append(f"切片层陈旧率 {stale_n/max(1,total):.0%}(>30% — 应考虑清理或归档)")
            except Exception:
                pass

            # 内存告警: cognition 总数过低(认知空白) 或 experience 泛滥
            cog_n = sum(r["n"] for r in state_rows)
            exp_n = sum(
                r["n"] for r in phase_rows if r["phase"] == "experience"
            )
            if cog_n and exp_n:
                ratio = exp_n / max(1, cog_n)
                if ratio > 50:
                    warn_items.append(
                        f"经历:认知 = {ratio:.0f}:1 过高(memory_hygiene 应做 promote)"
                    )
        finally:
            conn.close()
        return (lines, warn_items)
    except Exception as e:
        import logging
        logging.getLogger(__name__).debug("unified_layer_stats failed: %s", e)
        return ([], [])


_RECENT_LESSONS_LIMIT = 3
_RECENT_LESSONS_LINE_CHARS = 150
_RECENT_LESSONS_TOTAL_CHARS = 400


def _recent_lessons_block(limit: int = _RECENT_LESSONS_LIMIT) -> str:
    """「近期教训」常驻块：认知库里**最近**写入的存活教训，新的在前。

    V6 起 LESSONS 注入从 .md 迁到认知库，但此前是拿一句固定查询
    （"近期教训 经验 反思"）做语义检索取前三——选出来的是最像"经验/反思"
    这几个词的教训，不是最近的，每次唤醒一字不变（2026-11-26 活库 dump
    实证）。"近期"是新近度语义，用确定性的按时间倒序查询，不依赖嵌入接口。
    """
    try:
        from domain.memory.memory.recall.vector import latest_structured

        lessons = latest_structured(["lesson", "lessons"], limit=limit)
    except Exception:
        # fallback: 认知库不可用 (冷启动 / 库损坏) 时读 LESSONS.md 兜底
        lessons = []
        try:
            from domain.memory.memory.consciousness.runtime import read_lessons
            text = read_lessons(n=limit)
            if text and text.strip():
                return f"## 近期教训\n\n{text.strip()}"
        except Exception:
            pass
    lines: list[str] = []
    used = 0
    for h in lessons:
        t = (h.get("text") or "").strip().replace("\n", " ")
        if not t:
            continue
        line = f"- {t[:_RECENT_LESSONS_LINE_CHARS]}"
        if lines and used + len(line) > _RECENT_LESSONS_TOTAL_CHARS:
            break
        lines.append(line)
        used += len(line)
    return "## 近期教训\n\n" + "\n".join(lines) if lines else ""


def _build_memory_context(reason: str = "", extra: str = "", events_text: str = "", policy: dict | None = None) -> str:
    """构建记忆上下文 — 只放「近期教训」。

    实体召回功能已从 system_context 移除,完全交给两条独立链路:
      - memory_recall 工具: 模型主动思考"我需要哪些记忆"时手动调用
      - 自动 entity_recall (mid-session): 每轮推理后自动联想注入,不依赖 wake 时预抓

    历史问题(2026-07 修复): wake 时塞入 `## 实体触发记忆` 与「每轮自动 entity_recall」
    功能完全重叠——同一份 unified_recall 召回会在两个地方各跑一次,造成 token 浪费 + 跨路径
    内容不一致。system_context 应放静态/低频变化的指令类上下文,不放动态记忆召回结果。

    RULES / CONTEXT / SCRATCHPAD 不再注入,模型按需通过 sense 工具查询。
    CONSCIOUSNESS 由 scheduler._load_prev_session_summary() 以 conversation_history 承载。

    V6: LESSONS 注入从 read_lessons(.md 文件) 迁移到 recall_memory(认知库).
    认知库是唯一真相源, .md 文件只留作人类参考.
    """
    parts = []

    block = _recent_lessons_block()
    if block:
        parts.append(block)

    return "\n\n---\n\n".join(parts) if parts else ""
from domain.lifecycle.event_registry import get_event_type as _get_event_type  # noqa: E402

wakeup_prompts.configure_runtime_hooks(
    get_event_type=_get_event_type,
)


# 注入会话域账本（2026-12-02 zhp 去重改制收口）：一次性引导语义的统一
# 事实源——语音模式提示（mode-note:{chat}）与近期流水 sys 块
# （chat-stream:{chat}，scheduler _inject_chat_stream_block 调用）都经它
# 按 session 域记账：同 session 只带一次（进 T0 即常驻可见，逐轮重带=纯
# 重复，150 语音轮×2K≈40 万字符顶爆 DeepSeek 128K→400 当日实锤）；
# session 域切换（非续接新会话）→ 重置=新会话首轮重新引导。
# 事件体内 {recent_context} 窗口块同日退役：流水载体唯一化归 chat_stream
# sys 块（zhp「作为 sys 块注入而非写入事件内部」+18:55「这不还在嘛」）。
_WINDOW_INJECTED: dict[str, dict] = {}


def _window_memo_seen(chat_key: str, lines: list[str],
                      session_id: str | None = None) -> list[str]:
    """返回未注入过的新行，并把新行记入 memo（每窗口上限 400 行，FIFO 淘汰）。

    session_id 变化（新会话）即重置该窗口 memo——新会话 T0 为空，需要整块
    窗口引导；同 session 连续轮共享 seen 集合。
    """
    entry = _WINDOW_INJECTED.get(chat_key)
    if not isinstance(entry, dict) or entry.get("sid") != session_id:
        entry = {"sid": session_id, "lines": {}}
        _WINDOW_INJECTED[chat_key] = entry
    seen = entry["lines"]
    novel = [l for l in lines if l not in seen]
    for l in novel:
        seen[l] = None
    while len(seen) > 400:
        _k = next(iter(seen), None)
        if _k is None:
            break
        seen.pop(_k)
    return novel


def _render_backlog_block(exclude_ids: set) -> str:
    """未消费事件库存块（2026-11-06 zhp 注入改制）。

    wake 过一次仍未消费的事件不再重复驱动唤醒，退为库存；每轮唤醒注入
    此清单让模型持续可见、按需消费。空库存返回空串（不注入）。
    """
    try:
        from domain.lifecycle.events import list_unconsumed_backlog
        rows = list_unconsumed_backlog(limit=20)
    except Exception:
        return ""
    rows = [dict(r) for r in rows]
    rows = [r for r in rows if int(r.get("event_id") or 0) not in exclude_ids]
    if not rows:
        return ""

    from domain.lifecycle.event_registry import get_event_type

    lines = []
    for r in rows:
        eid = r.get("event_id")
        kind = r.get("kind", "")
        et = get_event_type(kind)
        label = (getattr(et, "label", "") or kind) if et else kind
        created = str(r.get("created_at") or "")[:16].replace("T", " ")
        payload = r.get("payload", {}) if isinstance(r.get("payload"), dict) else {}
        hint = (payload.get("text") or payload.get("content") or payload.get("description")
                or payload.get("title") or payload.get("prompt") or "").strip()
        n = int(r.get("resurrect_count") or 0)
        lines.append(f"- #{eid} {label} · {created} · 曾唤醒{n}次" + (f" · {hint[:60]}" if hint else ""))
    body = (
        "以下事件曾唤醒过你但未被消费——它们**不会再次唤醒你**，只在这里每轮提醒，直到你消费。\n"
        "逐条用 sense_event_detail(<id>) 查看详情并处理（查看即消费）；"
        "若整批已无意义，说明一句理由即可，会话结束时系统会按类型清理。\n\n"
        + "\n".join(lines)
    )
    return body


def _event_render_ctx(reason: str, ev: dict, session_id: str | None = None) -> dict:
    """构造单事件渲染上下文：payload 副本 + 计算块（事实层/提示层共用）。

    计算块是从事件环境推导的可读事实（发言延迟/合并明细/附件清单）——
    两个渲染层基于同一份上下文各取所需，保证「一次事件读取、两种渲染」。
    """
    payload = ev.get("payload", {}) if isinstance(ev.get("payload"), dict) else {}
    ctx = dict(payload)  # copy 避免污染原 payload

    # 发言时刻延迟标注（2026-09-10 zhp 反馈）：消息事件积压时（实例忙/停摆
    # 恢复），wake prompt 只有唤醒时刻，模型会把几小时前的发言当"刚发生"。
    # payload["at"] 是入站时刻，延迟 >2min 渲染 spoken_delay_block。
    ctx["spoken_delay_block"] = ""
    _at_raw = str(payload.get("at") or "").strip()
    if _at_raw and reason in ("message", "group_message"):
        try:
            from .clock import beijing_now_dt, parse_iso as _pi
            _delay_s = (beijing_now_dt() - _pi(_at_raw)).total_seconds()
            if _delay_s > 120:
                _mins = int(_delay_s // 60)
                _human = f"{_mins}分钟" if _mins < 60 else f"{_mins // 60}小时{_mins % 60}分"
                _st = _pi(_at_raw).strftime("%m-%d %H:%M")
                ctx["spoken_delay_block"] = (
                    f"⏳ 该发言发生于 {_st}（{_human}前），非刚发生——回应时注意时序。"
                )
        except Exception:
            ctx["spoken_delay_block"] = ""

    # accumulate 合并明细块：batched wake 里看到窗口内多条消息。逐条时间标注
    # （2026-10-30 语音合批）；无 at 的老条目（群消息存量）保持原样不带时间。
    ctx["_merged_texts_block"] = ""
    mc = payload.get("_merged_count", 1)
    mt = payload.get("_merged_texts", [])
    if isinstance(mc, int) and mc > 1 and isinstance(mt, list) and mt:
        lines = [f"  之前合并的 {mc-1} 条消息（合并窗口内陆续到达）:"]
        for item in mt:
            if isinstance(item, dict):
                item_at = str(item.get("at") or "").strip()
                at_tag = ""
                if item_at:
                    try:
                        from .clock import parse_iso as _pi_mt
                        at_tag = f"{_pi_mt(item_at).strftime('%H:%M:%S')} "
                    except Exception:
                        at_tag = ""
                sender = item.get("sender") or ""
                text_i = str(item.get("text", ""))[:200]
                body = f"{sender}：{text_i}" if sender else text_i
                lines.append(f"    {at_tag}{body}")
            elif isinstance(item, str):
                lines.append(f"    {item[:200]}")
        ctx["_merged_texts_block"] = "\n".join(lines)

    # 多模态附件清单块：形如 [图片 feishu:img_v3_xxx (image/png)]
    ctx["attachments_block"] = ""
    atts = payload.get("attachments") or []
    if isinstance(atts, list) and atts:
        kind_emoji = {"image": "🖼️", "file": "📄", "audio": "🎙️", "video": "🎬"}
        att_lines = ["  附件（调 sense_image(attachment_id) 或按需处理）:"]
        for a in atts:
            if not isinstance(a, dict):
                continue
            aid = a.get("attachment_id", "?")
            kind = a.get("kind", "file")
            mime = a.get("mime", "")
            emoji = kind_emoji.get(kind, "📎")
            att_lines.append(f"    {emoji} [{kind} {aid} ({mime})]")
        ctx["attachments_block"] = "\n".join(att_lines)

    # 提示层专用槽：payload["notes"]（模块随事件投递的提示数据）
    ctx["notes_block"] = render_notes_block(payload)
    return ctx


def render_notes_block(payload: dict) -> str:
    """payload["notes"] → 可读提示块（提示层专用，事件层模板绝不引用）。

    notes 是模块随事件投递的提示数据（打断三件套/模式纪律/联系人备注等
    临时语境）——只进提示通道，不落会话历史；同类型事件下次出现时旧提示
    随旧轮自然消失。各段自带语义头，直接拼接。
    """
    notes = payload.get("notes")
    if not isinstance(notes, dict):
        return ""
    frags = [str(v or "").strip() for v in notes.values()]
    return "\n".join(f for f in frags if f)


def _render_template(template: str, ctx: dict) -> str:
    """SafeFormatter 渲染：缺失字段返回空串，布尔转是/否。

    保证 LLM 看到的总是清理过的文本，不会出现裸 {xxx} 占位符。
    """
    import string
    fmt = string.Formatter()
    out_parts = []
    for literal_text, field_name, format_spec, conversion in fmt.parse(template):
        out_parts.append(literal_text or "")
        if not field_name:
            continue
        val = ctx.get(field_name, "")
        if val is None:
            val = ""
        if isinstance(val, bool):
            val = "是" if val else "否"
        out_parts.append(str(val))
    return "".join(out_parts)


def _resolve_event_template(reason: str, attr: str) -> str:
    """解析某事件类型的某层模板（attr = prompt_template | note_template）。

    用户改过的全局模板（event_templates_override.yaml）在注册表加载时已
    折进 definition；实例级覆写（app.yaml prompts_override）渲染时读——
    只覆盖事件层（prompt_template），提示层暂不开放实例覆写。
    """
    from .event_registry import get_event_type

    definition = get_event_type(reason)
    template = ""
    if definition:
        template = getattr(definition, attr, "") or ""
    if attr == "prompt_template":
        try:
            from .event_registry import get_instance_template_override
            _inst_ov = get_instance_template_override(None, reason)
            if _inst_ov.strip():
                template = _inst_ov
        except Exception:
            pass
        # P1 信封剥离钩子（2026-12-09）：实例级覆写模板不在出厂注册表里，
        # 渲染处注册给召回信号模块（domain.memory...unified.signal），
        # 反向剥离才匹配得到覆写后的信封。幂等，失败不影响渲染。
        if template:
            try:
                from domain.memory.memory.recall.unified.signal import register_template
                register_template(template, reason)
            except Exception:
                pass
    return template


def _pick_event(reason: str, pending_events: list | None) -> dict | None:
    """从本批事件里取该类型的第一条（单事件/短休息承接场景）。"""
    for ev in (pending_events or []):
        if ev.get("kind") == reason:
            return ev
    return None


def render_event_facts(reason: str, pending_events: list | None = None,
                       session_id: str | None = None) -> str:
    """事件层渲染（2026-12-03 zhp 双通道拍板）：元数据+必要信息+完整环境。

    结果随唤醒 user 消息逐字落会话历史——所以只放事件事实，不放行为引导
    （引导走 render_event_note 提示层）。模板解析失败/无 payload 时清理掉
    未替换占位符，保证 LLM 看到的总是清理过的文本。
    """
    template = _resolve_event_template(reason, "prompt_template")
    if not template:
        # 事件类型未注册或无模板——给诚实的中性唤醒。不再借 birth 模板：
        # "第一次醒来"会让任务/治理类唤醒的模型完全误判处境
        # （2026-10-08 实测：todo_assigned 唤醒显示"第一次醒来"）。
        return (
            f"我醒了（唤醒原因：{reason}。先 sense_status 看时间，"
            "sense_todos 看待办，然后继续推进。"
        )
    ev = _pick_event(reason, pending_events)
    if ev is None:
        import re
        return re.sub(r"\{[a-zA-Z_][a-zA-Z0-9_]*\}", "", template)
    return _render_template(template, _event_render_ctx(reason, ev, session_id))


def render_event_note(reason: str, pending_events: list | None = None,
                      session_id: str | None = None) -> str:
    """提示层渲染：per-kind 行为引导 + {notes_block}（随事件投递的临时数据）。

    返回空串=该类型无提示。结果只进本轮注入（装配时现算），不落会话历史
    ——同类型事件下次出现，旧提示随旧轮自然消失，跨类型互不去重。
    提示层模板缺字段同样渲染空串（与事件层同一 SafeFormatter 纪律）。
    """
    template = _resolve_event_template(reason, "note_template")
    if not template:
        return ""
    ev = _pick_event(reason, pending_events)
    if ev is not None:
        ctx = _event_render_ctx(reason, ev, session_id)
    else:
        ctx = {"notes_block": ""}
    return _render_template(template, ctx).strip()


_MULTI_EVENT_NOTE = (
    "**一个一个做**：按优先级顺序调 `sense_event_detail(event_id)`——调用会消费该事件"
    "并展示完整 payload 与随事件提示。处理完一件接着调下一件，不要批量拉取详情。"
    "处理完清单，不需要每件结束 rest。如果中途因 rest 中断，未消费的事件会自动"
    "在下次醒来时重新进入清单。"
)


def _event_priority(ev: Dict[str, Any]) -> int:
    """从注册表获取事件的优先级，默认 5。"""
    kind = ev.get("kind", "")
    try:
        type_def = _get_event_type(kind)
        return type_def.priority if type_def else 5
    except Exception:
        return 5


def _build_multi_event_base(
    pending_events: List[Dict[str, Any]],
) -> tuple[str, List[Dict[str, Any]]]:
    """返回 (清单文本, 剩余事件) — 多事件清单=事件层（仅标题事实，不内联详情）。

    产品语义(与用户对齐过):
    - 清单 = 仅"通知模型这一醒有哪些事在排队"，不展示任何详情
    - 清单单条格式: `[eid] [类型名] - [标题]`(标题来自 name/reason/text 一句话)
    - 清单展示**不消费**任何事件 → covered_event_ids = []
    - 模型按优先级调 sense_event_detail(event_id) → 这一刻才消费 + 看到完整
      payload + 该事件的提示层（render_event_note）
    - 消费节奏等行为引导不进清单（事件层只放事实）——走提示层 _MULTI_EVENT_NOTE
    - 如果中途 rest 了(忘了处理),未消费的事件保持 due,下次醒来自然进入新一轮清单

    历史 BUG: 旧版清单会把每条事件的 summary 截到 120 字内联,prompt 长度被噪音占满
    之外,还把"清单已展示"误等价于"事件已处理",触发 batch auto-consume——
    结果 routine 的完整流程指引被吞了,模型既看不到也调不出详情。
    """
    sorted_events = sorted(pending_events, key=_event_priority, reverse=True)
    if not sorted_events:
        # ⚠ BUG D 修复：0 事件被误当多事件处理时，绝不能输出"多个事件同时触发了"
        # —— 那是对模型的纯误导（#1220 整条链根因之一）。空队列意味着这轮 wake
        # 没有任何事要做，给模型诚实信号："没事，可以 rest / 或感知下自己状态"。
        # 注意：理论上不该走到这里——wake_digital_life 在 BUG B 修复后已经
        # event_id<=0 时不再启动 wake。这里只是兜底防御性输出。
        return (
            "事件队列是空的，本轮没有需要处理的事件。",
            [],
        )

    lines: list[str] = ["有多个事件同时触发了，按优先级排列（仅标题，查看详情用 sense_event_detail）："]
    for ev in sorted_events:
        eid = ev.get("event_id", "?")
        kind = ev.get("kind", "")
        type_def = _get_event_type(kind)
        display = type_def.display_name if type_def else kind
        priority = type_def.priority if type_def else 5
        title = _event_title(ev)
        line = f"- [#{eid}] **{display}** (priority={priority}) — {title}" if title \
               else f"- [#{eid}] **{display}** (priority={priority})"
        lines.append(line)

    return "\n".join(lines), sorted_events


def _event_title(ev: Dict[str, Any]) -> str:
    """提炼一句话标题(≤40 字)——只用于清单一行展示，不是完整 payload。

    不同 kind 的关键字段不同：routine→name, timer→reason/mental/manage_daily 文案,
    message→sender_name, task_todo_due→todo_id, task_reminder→content, initiative→hours_idle。
    """
    payload = ev.get("payload") or {}
    if not isinstance(payload, dict):
        return ""
    kind = ev.get("kind", "")

    if kind == "routine":
        return str(payload.get("name") or payload.get("description") or "").strip()[:40]
    if kind in ("timer", "awaiting_reply"):
        # timer 含三种来源(rest / UNTIL / manage_daily 计划项),都用 reason 作为标题
        return str(payload.get("reason") or payload.get("mental_context") or "").strip()[:40]
    if kind in ("group_message", "message"):
        sender = str(payload.get("sender_name") or "").strip()
        text_head = str(payload.get("text") or "").strip()[:30]
        return f"from {sender}: {text_head}" if sender else text_head
    if kind == "task_todo_due":
        return f"todo #{payload.get('todo_id', '?')}"
    if kind == "task_reminder":
        return str(payload.get("content") or "").strip()[:40]
    if kind == "initiative":
        # payload 的键是 hours_idle（此前读的是不存在的 elapsed_hours，恒显示 0.0h）
        return f"空闲 {float(payload.get('hours_idle') or 0):.1f}h"
    return str(payload.get("reason") or payload.get("text") or payload.get("name") or "").strip()[:40]


def build_wake_prompt(
    reason: str,
    extra: str = "",
    pending_events: Optional[List[Dict[str, Any]]] = None,
    sleep_minutes: float = 0,
    status: str = "BLOCKED",
    session_id: str | None = None,
) -> tuple[str, str, list, str]:
    """构建唤醒 prompt，返回 (action_prompt, ref_context, covered_event_ids, note_block) 四元组。

    action_prompt — 要立刻处理的事：
      唤醒原因（事件层渲染 render_event_facts：元数据+必要信息+完整环境，
      随唤醒 user 消息落会话历史）

    ref_context — 参考材料：
      近期教训 → 实体触发记忆 → 未消费库存
      其余上下文（规则/交接/草稿本/发送记录）模型按需通过 sense 工具查询。

    note_block — 提示层（2026-12-03 zhp 双通道拍板）：per-kind 行为引导 +
      payload.notes 随带提示（打断三件套等）。装配时现算，不落会话历史；
      同类型事件下次出现旧提示自然消失。单事件 → 该事件提示；多事件 →
      合批引导（各事件提示随消费面下发）；无提示 → 空串。
      （历史包袱 task_prompt 已随 task_board 退役删除，本槽位复用。）

    covered_event_ids — prompt 内联了完整内容的事件 ID 列表。
      调度层对此列表做 auto-consume，LLM 失败时回退。
      单事件/短休息 → 事件 ID；多事件（仅清单展示）→ 空列表。
    """
    pending_events = pending_events or []

    # Re-query the DB only when no explicit events were passed (cron path).
    # When events are explicitly passed (message handler path), trust them —
    # re-querying would catch stale unconsumed events from past sessions.
    if not pending_events:
        try:
            from domain.lifecycle.events import pop_due_events
            pending_events = pop_due_events(limit=20, fresh_only=True)   # 只取从未 wake 过的
        except Exception:
            pending_events = []

    is_single_event = len(pending_events) == 1
    _multi_remaining: List[Dict[str, Any]] = []  # events not auto-consumed in multi-event mode

    # 记录展示的事件 ID，防止 mid-session 重复注入
    global _presented_event_ids
    _presented_event_ids.clear()
    for ev in pending_events:
        eid = ev.get("event_id")
        if eid is not None:
            _presented_event_ids.add(eid)

    # 展示即触发（2026-11-06 zhp 注入改制）：本轮渲染进 prompt 的事件
    # resurrect_count+1，从触发队列退出——未消费转库存（每轮注入清单），
    # 不再重复驱动唤醒，根治「每分钟重复触发同一批历史事件」。
    try:
        from domain.lifecycle.events import mark_events_woken
        mark_events_woken(pending_events)
    except Exception:
        pass

    if status == "BLOCKED" and not is_single_event:
        base, _multi_remaining = _build_multi_event_base(pending_events)
        # 多事件：清单是事实层；消费节奏引导进提示层；各事件自身的提示
        # 随 sense_event_detail 消费面下发（多事件合批也是事件模版族成员）。
        note_block = _MULTI_EVENT_NOTE
        if not pending_events:
            note_block = (
                "如果刚发完消息发现什么都没发生，那是 wake 误触——本轮没有要处理的事。"
                "可以 `sense_status` 看看状态，或直接 `rest`。"
            )
    else:
        base = render_event_facts(reason, pending_events, session_id=session_id)
        note_block = render_event_note(reason, pending_events, session_id=session_id)

    action_parts: list[str] = []
    ref_parts: list[str] = []

    # 从事件注册表读取 context_policy，控制哪些上下文段落被注入
    policy = _ctx_policy(reason)

    # ── Build action_parts: what to do NOW ──────────────────────

    # 当前时间——让模型不需要调 sense_time 就知道"今天是几号、几点"
    # 避免在 morning_plan 等场景下编造"昨天的对话"等幻觉
    try:
        from domain.lifecycle import clock as _clk_now
        _now_dt = _clk_now.beijing_now_dt()
        _now_str = _now_dt.strftime("%Y-%m-%d %H:%M %A")
    except Exception:
        _now_str = ""

    action_parts.append("## \u2500\u2500 \u2193 \u5f53\u4e0b\u4e8b\u4ef6 \u2193 \u2500\u2500")

    if _now_str:
        action_parts.append(f"\u23f0 \u5f53\u524d\u65f6\u95f4\uff1a{_now_str}")

    action_parts.append(f"\n### \u5524\u9192\u539f\u56e0\n\n{base}")

    # ── Build ref_parts: reference materials ──────────────────

    def _ref(title: str, body: str) -> str:
        return f"## {title}\n\n{body}"

    # 今日目标已移除 — DAILY.md 已退役(manage_daily → todo type=daily),
    # 今日计划就是待办面板里 type=daily 的 todo, 不再单独注入

    # 自我迭代档案注入已退役（2026-12-02 zhp：语义模糊——能力笔记归技能、
    # 名字归身份配置、教训归认知库，整卷 SELF_KNOWLEDGE.md 注入是渠道正交
    # 前的混装袋）。仍有价值的行为纪律已于当日迁入认知库（lesson 通道，
    # chunk 17200/17201），经「近期教训」有界块照常注入；档案文件保留为
    # 自省工作流的自用草稿，不再整卷进 payload。
    # 记忆上下文（近期教训始终注入，实体触发记忆按 policy 控制）
    try:
        events_text_parts = []
        for ev in (pending_events or [])[:5]:
            p = ev.get("payload", {}) if isinstance(ev.get("payload"), dict) else {}
            t = (p.get("text") or p.get("description") or "").strip()
            if t:
                events_text_parts.append(t[:200])
        events_text = " ".join(events_text_parts)
        ctx = _build_memory_context(reason=reason, extra=extra, events_text=events_text, policy=policy)
        if ctx:
            ref_parts.append(ctx)
    except Exception:
        pass

    # 未消费事件库存（2026-11-06 注入改制）：每轮唤醒注入，agent 按需消费
    try:
        _bl = _render_backlog_block(exclude_ids=set(_presented_event_ids))
        if _bl:
            ref_parts.append(_ref("📋 未消费事件库存", _bl))
    except Exception:
        pass

    if extra:
        ref_parts.append(f"\n\n{extra}")

    action_parts.append("\n\u2500\u2500 /\u5f53\u4e0b\u4e8b\u4ef6 \u2500\u2500")

    # 计算 prompt 内联覆盖了哪些事件：
    # - 真正的单事件 wake → 完整内容已 inline,直接消费
    # - 短休息承接(<15min)的 timer,且只有这一件(#1367 等) → 同上
    # - 多事件 wake → **清单只列标题**,事件保持待消费,模型按优先级自己调
    #   sense_event_detail 去消费,查看一个处理一个
    #
    # 历史 BUG: 短休息 + timer 条件与多事件叠加,导致"短 timer + 多事件同时到"也
    # 全量 batch consume。06-12 wake 251 就是这样:routine 完整 prompt_template
    # 还没被模型调 sense_event_detail 看过就已经被消费,然后下一轮再也拉不到。
    if is_single_event or (0 < sleep_minutes < 15 and reason == "timer" and len(pending_events) == 1):
        covered_event_ids = [ev.get("event_id") for ev in pending_events if ev.get("event_id")]
    else:
        covered_event_ids = []

    return "\n\n".join(action_parts), "\n\n".join(ref_parts), covered_event_ids, note_block


__all__ = ["build_wake_prompt", "render_event_facts", "render_event_note",
           "render_notes_block", "get_presented_memory_ids", "get_presented_event_ids"]
