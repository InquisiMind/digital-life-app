"""tool_more —— 低频索引的门口（2026-12-01 zhp 任务5 拍板）。

52 个工具全 schema 常驻（占 prompt 31%）压成 常驻核心+动态高频+低频索引
三层（domain.tool_face_policy）。索引块只给名字——模型要用索引里的工具，
先调本工具拿完整定义；拿到即授予（grant_wake, source="tool_more"），
本醒注意力面只增不减（DeepSeek 前缀缓存友好）。

授权检查与引擎同源：assemble 单一评估点（2026-10-16 铁律），料 =
get_current_wake_reason + enabled_toolsets_for_reason + get_tool_whitelist。
授权面外的名字拒绝并列出授权面内最接近的候选——白名单不能被门口穿透。
"""

from __future__ import annotations

import json
from typing import Any

_TOOLSET = "senses"  # 元工具也属感知面（skill_view 同组）；独立 toolset 会被场景集一致性测试拦


def _authorized_face() -> set[str]:
    """与 agent._enabled_tool_names 同料同源重算授权面（含通行证池）。"""
    from domain import tool_visibility
    from domain.lifecycle.runtime_context import get_current_wake_reason
    from domain.lifecycle.wake import enabled_toolsets_for_reason
    from infrastructure.config import get_app_instance_id, get_tool_whitelist
    from interfaces.tools.registry import registry

    rid = get_app_instance_id() or ""
    return set(
        tool_visibility.assemble(
            base=set(registry.get_all_tool_names()),
            toolsets=enabled_toolsets_for_reason(get_current_wake_reason()),
            whitelist=get_tool_whitelist(rid),
            runtime_id=rid,
        )
    )


def _resolve_queries(queries: list[str], face: set[str]) -> dict[str, list[str]]:
    """精确名优先，唯一子串命中自动采用。返回 granted/unknown/ambiguous/unauthorized。"""
    from interfaces.tools.registry import registry

    all_names = set(registry.get_all_tool_names())
    granted: list[str] = []
    unknown: list[str] = []
    ambiguous: dict[str, list[str]] = {}
    unauthorized: list[str] = []
    for q in queries:
        q = str(q).strip()
        if not q:
            continue
        if q in all_names:
            (granted if q in face else unauthorized).append(q)
            continue
        hits = sorted(n for n in all_names if q in n)
        if not hits:
            unknown.append(q)
        elif len(hits) == 1:
            (granted if hits[0] in face else unauthorized).append(hits[0])
        else:
            ambiguous[q] = hits[:6]
    return {"granted": granted, "unknown": unknown, "ambiguous": ambiguous, "unauthorized": unauthorized}


def register(registry=None) -> None:
    from interfaces.tools.registry import registry as reg, tool_result

    target = registry or reg

    async def tool_more(args: dict[str, Any], **kwargs: Any) -> str:
        from domain import tool_visibility
        from infrastructure.config import get_app_instance_id
        from interfaces.tools.registry import registry as _reg

        raw = args.get("names") or []
        queries = [raw] if isinstance(raw, str) else list(raw)
        face = _authorized_face()
        r = _resolve_queries(queries, face)

        if r["granted"]:
            tool_visibility.grant_wake(
                get_app_instance_id() or "", r["granted"], source="tool_more"
            )

        out: dict[str, Any] = {
            "granted": r["granted"],
            "unknown": r["unknown"],
            "ambiguous": r["ambiguous"],
            "unauthorized": r["unauthorized"],
        }
        if r["granted"]:
            out["definitions"] = _reg.get_definitions(set(r["granted"]), quiet=True)
            out["hint"] = "定义已装载进本醒工具面（下一轮起可见），当轮即可按 parameters 调用目标工具。"
        if r["unauthorized"]:
            # 引导到授权面内的最接近项，而不是裸拒——多数是名字记岔了
            close = sorted(n for n in face if any(q in n for q in r["unauthorized"]))[:6]
            out["hint_auth"] = (
                "这些工具不在我的授权面内（白名单/场景未开放），装不进来。"
                f"授权面内相近的名字：{close}。" if close else
                "这些工具不在我的授权面内（白名单/场景未开放），装不进来。"
            )
        return tool_result(json.dumps(out, ensure_ascii=False))

    target.register(
        "tool_more",
        _TOOLSET,
        {
            "name": "tool_more",
            "description": (
                "获取低频工具的完整定义（参数表）。「我的更多工具」索引里列的工具要用时，"
                "先用本工具拉取完整 schema；拿到即装入本醒工具面。支持精确名或子串"
                "（唯一命中自动采用）。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "names": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "工具名列表（精确名，或子串让系统解析）",
                    }
                },
                "required": ["names"],
            },
        },
        tool_more,
        is_async=True,
        description="获取低频工具完整定义并装入本醒工具面",
    )


register()  # import 副作用：随模块装载自动注册（与其他工具模块一致）
