"""出站事件（FR-015）：通用事件 → 单一 town.event 载荷 {kind, headline, body}。

模块只登记一种事件类型；kind 区分语义（opening/phase/approached/
world_change/trigger/path/combat/ending/notice），唤醒提示词模板
「{headline}\n\n{body}」对一切 kind 通用（FR-023/计划决策 4）。
"""

from __future__ import annotations

from typing import Any

EVENT_TYPE = "town.event"

PAYLOAD_SCHEMA = {"kind": "string", "headline": "string", "body": "string?"}

WAKE_PROMPT = "{headline}\n\n{body}"


def payload(kind: str, headline: str, body: str = "") -> dict[str, str]:
    return {"kind": kind, "headline": headline, "body": body or ""}


def merge(items: list[dict[str, str]]) -> dict[str, str]:
    """同一人多条文案合并成一次投递（FR-023 收件箱合并，防无限互答）。"""
    if not items:
        return payload("notice", "小镇的钟声敲过", "这个时段没什么事发生。")
    if len(items) == 1:
        return items[0]
    headline = items[0].get("headline", "")
    body = "\n\n".join(
        (f"【{it.get('headline')}】\n{it.get('body')}" if it.get("headline") and it.get("body")
         else (it.get("headline") or it.get("body") or ""))
        for it in items[1:] if it.get("headline") or it.get("body")
    )
    first_body = items[0].get("body", "")
    return payload(items[0].get("kind", "notice"), headline,
                   f"{first_body}\n\n{body}".strip())
