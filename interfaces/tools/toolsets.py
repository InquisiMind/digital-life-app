"""Digital Life toolset definitions.

注: 2026-07-17 工具治理后以下工具已退役(handler 保留, schema 不再注入):
  sense_work / sense_goals / sense_plans / sense_daily
  manage_work / manage_goals / manage_plan / manage_daily / remember_him
迁移目标见 commit 注释。这些列表不应再列已退役工具。
"""

from __future__ import annotations


CORE_TOOLS = [
    # 写入
    "add_cognition", "record_thought",
    # 召回（覆盖/删除/实体查已随 _PRUNED_TOOLS 退役——update_cognition +
    # 认知状态机制覆盖；recall_memory + search_history 承载召回）
    "recall_memory", "search_history",
    # 感知（conversation/my_projects/my_tools 三件低频读 2026-12-23 转 dl-sense/
    # dl-cap CLI；schedule/social_feed 高频保留为常驻）
    "sense_file", "sense_status",
    "sense_social_feed", "sense_schedule", "sense_image",
    # 文件
    "write_file",
    # 飞书 API 代理已退役（2026-12-23：feishu_call/feishu_download 全零调用、
    # schema 是 2 字符残桩，lark-cli 全覆盖；恢复 = git 找回 sense_tools 两段）
    # 行动
    "send_message", "rest", "terminal", "execute_code", "process",
    "register_attachment",
    # register_tool/register_skill 转 dl-cap CLI（2026-12-23 zhp 拍板 CLI 化）
    # 技能（skills_list 转 dl-cap skills；skill_view=tier2 加载口保留）
    "skill_view",
]


TOOLSETS = {
    "senses": {
        "description": "Digital Life sense tools for time, state, events, and memory",
        "tools": [
            "sense_status",   # time+alarms+wake_reason 三合一（sense_time/wake_reason 已退役）
            "sense_event_queue",
            "sense_event_detail",
            "sense_todos",
            "sense_todos",
            "sense_contacts",
            "contact_manage",  # 联系人整理（merge/rename/note）
            "skill_view",
            "recall_tool_result",
        ],
        "includes": [],
    },
    "actions": {
        "description": "Digital Life action tools for expression, journaling, thoughts, and rest",
        "tools": [
            "send_message",
            "record_thought",
            "rest",
            "terminal",
            "execute_code",
            "process",
            "vision_follow",   # 视觉跟随开关（2026-12-23：常驻状态注册工具）
        ],
        "includes": [],
    },
    "tasks": {
        "description": "Digital Life todo execution tools for assigned work",
        "tools": [
            "sense_todos",
            "todo",
            "todo_note",
            "todo_plan",
            "todo_trigger",
        ],
        "includes": [],
    },
}


def extend(*, toolsets: dict, core_tools: list[str]) -> None:
    for tool_name in CORE_TOOLS:
        if tool_name not in core_tools:
            core_tools.append(tool_name)
    toolsets.update(TOOLSETS)
