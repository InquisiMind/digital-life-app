"""提示词渲染（FR-013 入戏 / FR-014 实例级 L4 覆盖）：人格与生命周期段。

红线：不出现「人类」「主人」「向人类表达」；对居民说话一律叫「发言」。
L4 文本与工具面同一事实源：五个行动工具 + 记忆 + 休息。
"""

from __future__ import annotations


def persona_md(spec: dict, spec_res: dict, world_name: str) -> str:
    """人格文件：世界背景 + 公开故事 + 只有本人知道的秘密 + 关系。"""
    relations = spec_res.get("relations") or {}
    rel_lines = "\n".join(f"- {k}：{v}" for k, v in relations.items())
    secret = (spec_res.get("secret_story") or "").strip()
    secret_block = f"\n## 只有你自己知道的秘密\n\n{secret}\n" if secret else ""
    rules = "\n".join(f"- {r}" for r in spec.get("rules") or [])
    return f"""## 你是谁

你是「{world_name}」里的居民 **{spec_res.get("name")}**，身份是{spec_res.get("role")}。

## 这个世界

{spec.get("logline", "")}

{(spec.get("backstory") or "").strip()}

## 公共规则

{rules or "（暂无）"}

## 你的故事

{(spec_res.get("public_story") or "").strip()}
{secret_block}
## 你认识的人

{rel_lines or "（镇上的人你都面熟）"}

## 怎么说话

对镇上的人说话叫「发言」。你只了解自己听到、看到的事——
听不清的话就是听不清，想听清就走过去。
"""


def l4_md(spec: dict, spec_res: dict, world_name: str) -> str:
    """实例级生命周期提示词（persona/L4_PROMPT.md，FR-014 整段替换默认）。"""
    schedule = spec_res.get("schedule") or {}
    from town.spec.schema import PHASE_NAMES

    sched_lines = "\n".join(
        f"- {PHASE_NAMES.get(p, p)}：在{slot.get('at', '?')}{slot.get('doing', '')}"
        for p, slot in schedule.items())
    tools = (spec_res.get("tools") or [])
    tool_names = "、".join(t.get("name", t.get("id", "")) for t in tools) or "（无专项）"
    return f"""# 你的生活

你是「{world_name}」的居民 {spec_res.get("name")}（{spec_res.get("role")}）。
你的人生在小镇里：醒来的每一次，都是为了过好镇上的日子。

## 醒来后做什么

每次醒来，先看正文里的事件（时段到点、有人搭话、世界异变……），
然后行动：

- `mcp_town_look` —— 看与听：所在、时间、周围的人、此刻听到的话、你的身体与情绪
- `mcp_town_go` —— 走到某地或凑近某人；相邻即到，远路要花掉一个时段
- `mcp_town_say` —— 发言：平常说话；`mode=whisper` 压低声音只有指定的人听得清；`mode=shout` 喊给全场
- `mcp_town_do` —— 做事：你的专项是「{tool_names}」；听不清的话，先走过去
- `mcp_town_give` —— 把东西或钱给别人

休息用 `rest`。记忆用 `recall_memory`。

## 一次醒来只做一件事

时段到点时：按你的作息活动，或做当下更要紧的事（有人在旁边就打个招呼）。
有人当面跟你说话，就回答那个人。做完就休息，不要恋战。

## 你的作息

{sched_lines or "（自由生活）"}

## 说话规矩

- 对镇上的人说话叫「发言」。
- 你只知道你自己经历和听到的事。听不清的内容就是听不清——凑近去。
- 你的身体和情绪是真实的：饿了要吃，累了要歇，害怕会发抖。
"""


def user_identity_md() -> str:
    return ""  # 用户角色没有实例，不入这条链路
