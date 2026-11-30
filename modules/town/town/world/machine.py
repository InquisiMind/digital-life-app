"""状态机（FR-037/FR-040）：时段推进、剧情阶段、行动路径步进、结局判定。

advance 是唯一的"世界往前走一格"入口：输入当前世界与居民，输出新世界
与每人该收到的事件文案。纯函数——持久化由 service.py 做。
"""

from __future__ import annotations

from typing import Any

import town.spec.conditions as conditions
import town.spec.schema as schema
import town.world.emotions as emotions
import town.world.needs as needs
import town.world.state as state


def current_stage(spec: dict, world: dict) -> str:
    """依序求值，首个满足者为当前阶段（阶段顺序即语义）。"""
    for st in spec.get("stages") or []:
        if conditions.evaluate(st.get("when", ""), state.condition_ctx(world, None)):
            return st.get("id", "")
    return (spec.get("stages") or [{}])[0].get("id", "")


def check_ending(spec: dict, world: dict) -> dict | None:
    """数组顺序 = 优先级（多个同时满足取最前，FR 边缘）。"""
    for ending in spec.get("endings") or []:
        if conditions.evaluate(ending.get("when", ""), state.condition_ctx(world, None)):
            return ending
    return None


def advance(spec: dict, world: dict, residents: dict[str, dict],
            locations: dict[str, dict]) -> tuple[dict, dict[str, dict], dict[str, list[dict]]]:
    """推进一个时段（FR-015 时段到点 / FR-016 触发 / FR-040 阶段·路径·结局）。

    返回 (new_world, new_residents, payloads)；
    payloads: {rid: [事件 dict {kind, headline, body}]}——同人的多条文案
    由 service 合并成一次投递（FR-023 收件箱合并）。
    """
    w = dict(world)
    rs = {rid: dict(r) for rid, r in residents.items()}
    w["day"], w["phase"] = _day_phase_of_advance(w)
    payloads: dict[str, list[dict]] = {rid: [] for rid in rs}

    for rid, r in rs.items():
        spec_res = _spec_resident(spec, rid)
        if spec_res is None:
            continue
        # 作息移动（FR-017）：未另行行动时按作息回默认地点
        slot = (spec_res.get("schedule") or {}).get(w["phase"]) or {}
        home_loc = slot.get("at") or spec_res.get("home", r["loc"])
        if home_loc in locations:
            r["loc"] = home_loc
        r["doing"] = slot.get("doing", "")
        # 身体与情绪（FR-032/033）
        r["drives"] = needs.apply_decay(r.get("drives") or {}, w["phase"] == "night" and r["loc"] == spec_res.get("home"))
        r["emotions"] = emotions.settle(r.get("emotions") or {})
        r["emotions"] = emotions.from_body(r.get("emotions") or {}, r.get("drives") or {})
        # 上下文正文（FR-035）
        payloads[rid].append({
            "kind": "phase",
            "headline": f"第{w['day']}天·{schema.PHASE_NAMES.get(w['phase'], w['phase'])}",
            "body": _phase_body(w, spec_res, r),
        })
        # 触发事件（FR-016：条件到提示，只通知本人）
        ctx = state.condition_ctx(w, r)
        for tg in spec_res.get("triggers") or []:
            if conditions.evaluate(tg.get("when", ""), ctx):
                payloads[rid].append({
                    "kind": "trigger",
                    "headline": tg.get("headline", ""),
                    "body": tg.get("body", ""),
                })
        # 行动路径步进（FR-040）：满足当前步条件 → 前进并通知本人意图
        path = spec_res.get("path") or []
        idx = int(r.get("path_idx", 0))
        if idx < len(path):
            step = path[idx]
            if conditions.evaluate(step.get("when", ""), ctx):
                r["path_idx"] = idx + 1
                payloads[rid].append({
                    "kind": "path",
                    "headline": "内心的声音",
                    "body": f"（只有你自己知道）{step.get('intent', '')}",
                })

    # 剧情阶段（FR-040：越阈值 → 全体通知）
    new_stage = current_stage(spec, w)
    if new_stage and new_stage != w.get("stage"):
        w["stage"] = new_stage
        st_def = next((s for s in spec.get("stages") or [] if s.get("id") == new_stage), {})
        headline = f"世界异变：{st_def.get('name', new_stage)}"
        body = st_def.get("announce") or "小镇的空气变了。"
        for rid in payloads:
            payloads[rid].append({"kind": "world_change", "headline": headline, "body": body})

    # 结局判定（FR-040）
    ending = check_ending(spec, w)
    if ending is not None and w.get("lifecycle") == "running":
        w["lifecycle"] = "ended"
        w["ending"] = ending.get("id")
        for rid in payloads:
            payloads[rid].append({
                "kind": "ending",
                "headline": f"一局终了：{ending.get('name', '')}",
                "body": "这一局到此为止。页面可以重开一局。",
            })
    return w, rs, payloads


def _day_phase_of_advance(world: dict) -> tuple[int, str]:
    """advance 被调用即表示时钟跨过了一个时段边界——由 service 把 day/phase 写入后调用。

    这里防御式兜底：若调用方未更新，就保持原值（纯函数不做隐藏推进）。
    """
    return int(world.get("day", 1)), str(world.get("phase", schema.PHASES[0]))


def _spec_resident(spec: dict, rid: str) -> dict | None:
    for r in spec.get("residents") or []:
        if r.get("id") == rid:
            return r
    return None


def _phase_body(world: dict, spec_res: dict, res: dict) -> str:
    """FR-035：按「身体、情绪、所在与所听、故事进度」组织。"""
    loc = spec_res.get("schedule", {}).get(world.get("phase"), {}).get("at", res.get("loc"))
    loc_name = loc or res.get("loc", "")
    doing = res.get("doing") or "按自己的习惯做事"
    story_hint = ""
    path = spec_res.get("path") or []
    idx = int(res.get("path_idx", 0))
    if idx < len(path):
        story_hint = f"你心里记挂着一件事：{path[idx].get('intent', '')}"
    return (
        f"你在{loc_name}{doing}。\n"
        f"身体：{needs.describe(res.get('drives') or {})}\n"
        f"情绪：{emotions.describe(res.get('emotions') or {})}\n"
        + (f"{story_hint}\n" if story_hint else "")
        + "用 look 看看四周，或直接行动（say/go/do/give）。"
    )
