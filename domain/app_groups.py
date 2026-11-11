"""群聊通道注册表 — data/groups.json 单一来源。

2026-11-06 zhp 定稿：群=通道（app:group:<gid>），复刻单聊通道逻辑。
本模块只管"群目录"这本账：gid、群名、成员（实例 id）清单。消息账本
不在这里——每条群消息经通道统一入口落各成员实例自己的 state.db
（conversation_log, conversation_id=app:group:<gid>, chat_type=group），
群房视图读任一成员库即可拼出全量消息流。

与实例注册表（infrastructure/config _load_registry）同构：小 JSON、
原子写（tmp+rename）、读时容错（文件缺失/损坏返回空，不抛）。
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)


def _groups_file() -> Path:
    from infrastructure.config import get_project_root

    return get_project_root() / "data" / "groups.json"


def list_groups() -> list[dict]:
    try:
        raw = _groups_file().read_text(encoding="utf-8")
        data = json.loads(raw)
        groups = data.get("groups") if isinstance(data, dict) else data
        return [g for g in (groups or []) if isinstance(g, dict) and g.get("gid")]
    except FileNotFoundError:
        return []
    except Exception:
        logger.warning("read groups.json failed", exc_info=True)
        return []


def get_group(gid: str) -> dict | None:
    gid = (gid or "").strip()
    for g in list_groups():
        if g.get("gid") == gid:
            return g
    return None


def create_group(*, name: str, members: list[str], creator: str = "") -> dict:
    """建群并落账。成员做实例注册表校验（防 typo 造出幽灵群），
    缺失成员直接抛 ValueError（调用方展示原因）。"""
    from infrastructure.config import _load_registry

    name = (name or "").strip()
    if not name:
        raise ValueError("群名不能为空")
    registry = _load_registry()
    clean_members: list[str] = []
    for m in members or []:
        m = str(m or "").strip()
        if not m or m in clean_members:
            continue
        if m not in registry:
            raise ValueError(f"成员不是已注册实例: {m}")
        clean_members.append(m)
    if len(clean_members) < 1:
        raise ValueError("群成员至少一个实例")

    group = {
        "gid": uuid.uuid4().hex[:12],
        "name": name,
        "members": clean_members,
        "creator": (creator or "").strip(),
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    groups = list_groups()
    groups.append(group)
    _save(groups)
    return group


def delete_group(gid: str) -> bool:
    gid = (gid or "").strip()
    groups = [g for g in list_groups() if g.get("gid") != gid]
    if len(groups) == len(list_groups()):
        return False
    _save(groups)
    return True


def _save(groups: list[dict]) -> None:
    path = _groups_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps({"groups": groups}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    tmp.replace(path)


def member_context(
    *,
    group: dict,
    channel: str,
    sender_name: str,
    member_id: str,
    text: str,
    reply_how: str = "",
) -> dict:
    """群通道单成员投递上下文（单一来源：人类入口/agent 回群两个广播
    循环共用，@语义只在这定义一次）。

    @成员：文本含 "@<成员显示名>" 即视为点名——该成员 mentioned=True 且
    提示行带"优先接话"；未点名的成员照常收到（群=全员可见），接不接话
    由各自判断。reply_how 由调用方给"怎么回群"的一句话（域层不感知工具名）。
    """
    from infrastructure.config import get_instance_display_name

    names = [get_instance_display_name(str(m)) for m in (group.get("members") or [])]
    my_name = get_instance_display_name(str(member_id))
    mentioned = bool(my_name) and (f"@{my_name}" in (text or ""))
    note = f"这是群聊「{group.get('name') or ''}」里 {sender_name} 的发言"
    if reply_how:
        note += "。" + reply_how
    if mentioned:
        note += " 这条消息@了你，优先接话。"
    return {
        "platform": "app",
        "reply_channel": channel,
        "group_name": group.get("name") or "",
        "group_members": names,
        "mentioned": mentioned,
        "group_note": note,
    }


# ── 群消息响应策略（2026-11-06 zhp：维护在联系人窗口档案 chats.group_policy，
# 每 agent 对每群一份；本模块只提供带实例上下文的读写门面）──────────

def policy_for_member(instance_id: str, gid: str) -> str:
    """读成员对某群的响应策略：all/mentioned/none（空档默认 mentioned）。"""
    from domain.contacts import get_chat_policy
    from domain.lifecycle.conversation_log import group_channel_id
    from infrastructure.config import (
        reset_current_instance_id,
        set_current_instance_id,
    )

    token = set_current_instance_id(instance_id)
    try:
        return get_chat_policy(group_channel_id(gid)) or "mentioned"
    finally:
        reset_current_instance_id(token)


def set_member_policy(instance_id: str, gid: str, policy: str) -> None:
    """写成员对某群的响应策略（写进该成员自己库的窗口档案）。"""
    from domain.contacts import set_chat_policy
    from domain.lifecycle.conversation_log import group_channel_id
    from infrastructure.config import (
        reset_current_instance_id,
        set_current_instance_id,
    )

    token = set_current_instance_id(instance_id)
    try:
        set_chat_policy(group_channel_id(gid), policy)
    finally:
        reset_current_instance_id(token)


def rename_group(gid: str, name: str) -> dict | None:
    """群改名（2026-11-09 群设置面板）。名字非空校验同 create_group。"""
    name = (name or "").strip()
    if not name:
        raise ValueError("群名不能为空")
    groups = list_groups()
    for g in groups:
        if g.get("gid") == gid:
            g["name"] = name
            _save(groups)
            return g
    return None


def add_group_member(gid: str, iid: str) -> dict | None:
    """拉实例进群（注册表校验同 create_group；已在群内幂等返回）。"""
    from infrastructure.config import _load_registry

    iid = str(iid or "").strip()
    if iid not in _load_registry():
        raise ValueError(f"成员不是已注册实例: {iid}")
    groups = list_groups()
    for g in groups:
        if g.get("gid") == gid:
            if iid not in g["members"]:
                g["members"].append(iid)
                _save(groups)
            return g
    return None


def remove_group_member(gid: str, iid: str) -> dict | None:
    """移出成员（保留至少一个成员；不在群内幂等返回）。"""
    groups = list_groups()
    for g in groups:
        if g.get("gid") == gid:
            g["members"] = [m for m in g.get("members") or [] if m != iid]
            if not g["members"]:
                raise ValueError("群至少保留一个成员")
            _save(groups)
            return g
    return None
