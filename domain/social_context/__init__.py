"""Social context — 给模型的社交关系总览（人为纲，通道化）。

实体关系（2026-12-01 zhp 定稿）：
- 我的朋友 = 人 → **私聊通道**（每平台一条：地址 + 通道备注）。
  数字生命应用内：发送地址=活语音窗（customer:*），声纹 ID 只是身份不是地址。
- 社群 = 群 → 成员名册（在群里说话过的身份；权威维护在「我的朋友」段）。
- 死口子不展示（归档零流量窗不注入）；subagent: 服务窗=自我会话不属社交。
- 完整 ID 必须保留——模型原样填回 express_to_human(channel=...)，截断即废字符串。
- 关系乱了 → tool_more 召回 contact_manage 整理（合并/改名/备注）。

每次 wake 注入到 prompt 里（_sys_tool=social_context）。
"""

from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)

# 机器注册留下的化石备注（老库里已存在）：渲染时跳过
_STUB_NOTE = "auto-registered stub"
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_PLATFORM_LABEL = {"feishu": "飞书", "wechat": "微信", "voice": "数字生命"}


def _member_roster(chat_id: str, people: list[dict]) -> str:
    """群成员行：身份 → 认识的名字；不认识的给最近显示名。"""
    try:
        from domain.messages import chat_members
        members = chat_members(chat_id, limit=8)
    except Exception as exc:
        logger.debug("social_context roster failed: %s", exc)
        return ""
    if not members:
        return ""
    # platform_sender → 认识的联系人（身份 ID 精确匹配）
    by_pid = {}
    for c in people:
        for p in (c.get("platform_ids") or []):
            pid = (p.get("platform_id") or "").strip()
            if pid:
                by_pid[pid] = c
    parts: list[str] = []
    for m in members:
        pid = m.get("platform_sender") or ""
        c = by_pid.get(pid)
        cname = (c.get("name") or "").strip() if c is not None else ""
        # 认识的人用备注名；否则用群里最近的显示名（归档）；再否则裸 ID
        label = cname or (m.get("sender_name") or "").strip() or pid or "(未知)"
        parts.append(label)
    return "成员：" + "、".join(parts)


def render_social_context(instance_id: str) -> str:
    """渲染给 LLM 看的社交关系文本。空时返回空字符串。"""
    lines: list[str] = ["## ── 我的社交关系 ──"]

    try:
        from domain.contacts import list_chats, list_contacts
        cs = list_contacts() or []
        chats = list_chats(limit=30) or []

        activity: dict = {}
        try:
            from domain.messages import activity_by_chat
            activity = activity_by_chat() or {}
        except Exception as exc:
            logger.debug("social_context activity failed: %s", exc)

        # 活窗口（语音通道取地址用）；subagent 服务窗是自我会话，不属社交
        live = [
            ch for ch in chats
            if ch.get("chat_id")
            and not ch["chat_id"].startswith("subagent:")
            and (activity.get(ch["chat_id"]) or {}).get("count", 0) > 0
        ]

        people = [c for c in cs if (c.get("kind") or "human") in ("human", "agent", "bot")]
        groups = [
            ch for ch in live
            if ch.get("type") == "group" or ch["chat_id"].startswith("app:group:")
        ]

        # ─── 我的朋友：人是人，通道只是名下属性 ───
        # 朋友=我认识的人（有备注，或有私聊窗口往来）。纯群发言人只是名册上的
        # 身份（1202 模拟实证：无名 stub 曾以 (待识别) 冒充朋友），不占朋友位。
        live_dm_by_contact: dict[str, int] = {}
        for ch in live:
            if ch.get("type") != "group" and ch.get("contact_id"):
                live_dm_by_contact[ch["contact_id"]] = live_dm_by_contact.get(ch["contact_id"], 0) + 1
        friends = [
            c for c in people
            if (c.get("notes") or "").strip() not in ("", _STUB_NOTE)
            or live_dm_by_contact.get(c.get("id"))
        ]
        if friends:
            lines.append("\n我的朋友：")
            for c in friends:
                kind = (c.get("kind") or "human").strip()
                name = (c.get("name") or "").strip() or "(待识别)"
                kind_tag = "" if kind == "human" else f"〔{kind}〕"
                note = (c.get("notes") or "").strip()
                if note and note != _STUB_NOTE:
                    cut = note[:60]
                    note_part = f"备注：{cut}…" if len(note) > len(cut) else f"备注：{note}"
                else:
                    note_part = ""
                head = f"  · {name}{kind_tag}" + (f"（{note_part}）" if note_part else "")
                lines.append(head)

                # 名下的私聊通道（属性，不是这个人的定义）；没有通道也照常立档
                channel_lines: list[str] = []
                # 名下的活语音窗（数字生命通道地址=活窗；声纹 ID 只是身份）
                voice_windows = [
                    ch for ch in live
                    if ch.get("contact_id") == c.get("id")
                    and ch["chat_id"].startswith(("customer:", "voice:"))
                ]
                for p in c.get("platform_ids") or []:
                    pf = (p.get("platform") or "").strip()
                    pid = (p.get("platform_id") or "").strip()
                    if not pid:
                        continue
                    cn = ((p.get("notes") or "") or "").strip()
                    note_suf = f"（备注：{cn}）" if cn else ""
                    if pf == "feishu":
                        channel_lines.append(f"    - 飞书私聊 feishu:dm:{pid}{note_suf}")
                    elif pf == "wechat":
                        channel_lines.append(f"    - 微信私聊 wechat:{pid}{note_suf}")
                    elif pf == "voice":
                        if _UUID_RE.match(pid):
                            # 实例间语音：voice:<实例ID> 即通道
                            channel_lines.append(f"    - 数字生命私聊 voice:{pid}{note_suf}")
                        elif voice_windows:
                            ch = voice_windows[0]
                            channel_lines.append(
                                f"    - 数字生命私聊 {ch['chat_id']}（声纹身份 voice:{pid}）{note_suf}"
                            )
                        else:
                            channel_lines.append(f"    - 数字生命声纹身份 voice:{pid}（暂无私聊窗）{note_suf}")
                    else:
                        channel_lines.append(f"    - {pf}通道 {pf}:{pid}{note_suf}")
                if channel_lines:
                    lines.extend(channel_lines)
                else:
                    lines.append("    （还没记录到他的私聊通道）")

        # ─── 社群 ───
        if groups:
            lines.append("\n社群：")
            for ch in groups:
                name = (ch.get("name") or "").strip() or "(未命名群)"
                lines.append(f"  · {name} {ch['chat_id']}")
                roster = _member_roster(ch["chat_id"], people)
                if roster:
                    lines.append(f"    - {roster}")

        # ─── 未识别归属的活窗口（先弄清是谁，别瞎发）───
        group_ids = {ch["chat_id"] for ch in groups}
        people_ids = {c.get("id") for c in people}
        bound_ids = {ch["chat_id"] for ch in live if ch.get("contact_id") in people_ids}
        orphans = [ch for ch in live if ch["chat_id"] not in group_ids and ch["chat_id"] not in bound_ids]
        if orphans:
            lines.append("\n未识别归属的窗口（发之前先弄清对面是谁）：")
            for ch in orphans:
                t = ch.get("type") or ""
                t_label = {"group": "群", "dm": "私聊"}.get(t, "会话")
                name = (ch.get("name") or "").strip() or "(未命名)"
                lines.append(f"  · {name} {ch['chat_id']}（{t_label}）")

        if not (friends or groups or orphans):
            return ""  # 空社交图不输出光秃教学块

        lines.append(
            "\n提示：朋友名下的通道行与社群地址就是私聊地址，可直接填 "
            "express_to_human 的 channel；群内 @人 直接在文本写 @名字"
            "（飞书群自动转成正式 @；内部群按成员显示名点名，被点名者优先接话）；"
            "识别谁在说话用括注的声纹身份 ID；"
            "关系乱了（重名、同人重复建档、备注缺失）→ 用 tool_more 召回 "
            "contact_manage 整理（merge 合并 / rename 改名 / note 备注 / channel_note 通道备注）。"
        )
    except Exception as exc:
        logger.debug("social_context render failed: %s", exc)
        return ""

    lines.append("\n## ── /社交关系 ──")
    return "\n".join(lines)
