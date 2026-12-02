"""contact_manage — 联系人整理（合并/改名/备注/通道备注）。

2026-12-01 zhp：社交关系块里关系乱了（同人重复建档、重名、备注缺失），
agent 通过 tool_more 召回本工具自行整理。按名字找联系人（agent 看到的是名字）。
"""

from __future__ import annotations

import json
from typing import Any


def _handle_contact_manage(args: dict[str, Any]) -> str:
    from interfaces.tools.registry import tool_error
    from domain.contacts import (
        merge_contacts,
        resolve_contact,
        set_channel_note,
        update_contact,
    )

    action = (args.get("action") or "").strip()
    contact_q = (args.get("contact") or "").strip()

    def _c(q: str):
        c = resolve_contact(q)
        if c is None:
            return None, tool_error(f"找不到联系人「{q}」（重名或不存在的名字）", tool="contact_manage")
        return c, None

    if action == "merge":
        from domain.contacts import get_contact
        primary, err = _c(contact_q)
        if err:
            return err
        dup, err = _c((args.get("duplicate") or "").strip())
        if err:
            return err
        # 拉黑不参与合并（安全门禁不得被整理动作绕过）；既有 merge_contacts 是 bool 契约
        if primary.get("blocked") or dup.get("blocked"):
            return tool_error("拉黑联系人不参与合并（先处理拉黑）", tool="contact_manage")
        if not merge_contacts(dup["id"], primary["id"]):  # source=重复档 → target=主档
            return tool_error("合并失败（联系人可能不存在）", tool="contact_manage")
        kept = get_contact(primary["id"]) or {}
        return json.dumps({
            "ok": True,
            "merged": f"{dup.get('name') or dup['id'][:8]} → {kept.get('name') or primary['id'][:8]}",
            "contact": {"id": kept.get("id"), "name": kept.get("name"),
                        "channels": [p.get("platform_id") for p in kept.get("platform_ids") or []]},
        }, ensure_ascii=False)

    if action == "rename":
        c, err = _c(contact_q)
        if err:
            return err
        name = (args.get("name") or "").strip()
        if not name:
            return tool_error("name 不能为空", tool="contact_manage")
        out = update_contact(c["id"], name=name)
        return json.dumps({"ok": bool(out), "name": name}, ensure_ascii=False)

    if action == "note":
        c, err = _c(contact_q)
        if err:
            return err
        note = (args.get("note") or "").strip()
        out = update_contact(c["id"], notes=note)
        return json.dumps({"ok": bool(out), "notes": note}, ensure_ascii=False)

    if action == "channel_note":
        c, err = _c(contact_q)
        if err:
            return err
        platform = (args.get("platform") or "").strip()
        pid = (args.get("platform_id") or "").strip()
        note = (args.get("note") or "").strip()
        channels = [p for p in (c.get("platform_ids") or [])
                    if (p.get("platform") or "").strip() == platform]
        if not channels:
            return tool_error(f"联系人没有 {platform} 通道", tool="contact_manage")
        if pid:
            target = next((p for p in channels if p.get("platform_id") == pid), None)
        elif len(channels) == 1:
            target = channels[0]
        else:
            return tool_error(
                "多条同平台通道，需给 platform_id 区分：" +
                "；".join(p.get("platform_id", "") for p in channels),
                tool="contact_manage",
            )
        if not target:
            return tool_error("platform_id 不在该联系人名下", tool="contact_manage")
        okc = set_channel_note(c["id"], platform, target["platform_id"], note)
        return json.dumps({"ok": okc, "platform": platform,
                           "platform_id": target["platform_id"], "notes": note}, ensure_ascii=False)

    return tool_error("action 必须是 merge/rename/note/channel_note", tool="contact_manage")


def register(registry=None) -> None:
    from interfaces.tools.registry import registry as reg

    target = registry or reg
    target.register(
        name="contact_manage",
        toolset="senses",
        schema={
            "name": "contact_manage",
            "description": (
                "整理社交关系：merge 合并同一人的重复档案（渠道与窗口一并改绑）、"
                "rename 改显示名、note 写联系人备注、channel_note 写某条私聊通道的备注。"
                "contact 参数用名字（如「小明」），不用 UUID。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["merge", "rename", "note", "channel_note"],
                        "description": "merge=合并重复档案；rename=改显示名；note=联系人备注；channel_note=通道备注",
                    },
                    "contact": {"type": "string", "description": "联系人名字（merge 时=保留的主档）"},
                    "duplicate": {"type": "string", "description": "merge 必填：要并入主档的重复档案名"},
                    "name": {"type": "string", "description": "rename 必填：新显示名"},
                    "note": {"type": "string", "description": "note/channel_note 必填：备注内容"},
                    "platform": {"type": "string", "description": "channel_note 必填：feishu/wechat/voice"},
                    "platform_id": {"type": "string", "description": "channel_note 可选：同平台多条通道时区分"},
                },
                "required": ["action", "contact"],
            },
        },
        handler=_handle_contact_manage,
        check_fn=lambda: True,
        emoji="👥",
        description="联系人整理（合并/改名/备注）",
    )


register()  # import 副作用：随模块装载自动注册（与其他工具模块一致）
