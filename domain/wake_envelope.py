"""唤醒事件壳的固定字样——**只在这里写一次**。

唤醒提示拼出来的「壳」由两类东西组成：
  ① 代码拼的固定行（`## ── ↓ 当下事件 ↓ ──` / `⏰ 当前时间：…` /
    `### 唤醒原因` / `── /当下事件 ──`），生成方见
    `domain.lifecycle.heartbeat.build_wake_prompt`；
  ② 每条事件自己的模板（`config/event_types.yaml` 的 `wake_prompt`），
    由用户在设置页改，变量部分才是内容。

所以「固定字样」只有两类地方该有：生成它的代码（这里）和读它历史的代码
（本模块）。**任何地方都不要再手抄一份句子特征表**——2026-12-24 实测：
`consolidation_runtime` 与 `scripts/memory_audit` 各自抄了一张表，其中
`⏰ 你设的闹钟响了` 在模板改成「我设」之后永久失效，一句都没拦住；同时
另两条（`如需回应，必须用` / `如果上文中出现 [图片`）早就不再生成了。
判断「这一行是不是事件壳」只有一个办法：拿现役/历史模板去比对
（`domain.memory.memory.recall.unified.signal.is_wake_envelope`）。

`LEGACY_DIRECTIVE_MARKERS` 是唯一允许保留的老句子：它们是**存量历史**里
残留的行为指令尾（真机实测 5 + 163 行，已不再生成），只用于回放旧记录时
截断，不参与「是不是壳」的判断，也不再增加新条目。
"""

from __future__ import annotations

# ── ① 代码拼的固定行（生成方 = heartbeat.build_wake_prompt）──────────────

SECTION_HEAD_PREFIX = "## ──"               # 段标题行共用的开头（每个块都一样）
WAKE_HEADER = f"{SECTION_HEAD_PREFIX} ↓ 当下事件 ↓ ──"   # 事件段起点
WAKE_TRAILER = "── /当下事件 ──"           # 事件段终点
WAKE_REASON_HEAD = "### 唤醒原因"          # 事件层前面的小标题
NOW_LINE_PREFIX = "⏰ 当前时间："           # 唤醒时刻行
SPOKEN_TIME_PREFIX = "🕐 发言时间："        # 积压消息的发言时刻行

# 会话中途注入头（生成方 = infrastructure.ai.agent._render_midsession_event）
INJECT_HEAD_PREFIX = "[#"
INJECT_HEAD_TAG = "新消息到达 - 会话中途注入"

# 静默期汇总包裹（生成方 = infrastructure.perception.voice.silent）。
# voice/ 包不许 import domain 层（分层守卫 tests/test_voice_ports.py），所以
# 字样在生成方那份也有一份副本；两边由一条测试逐字比对，不许各漂各的。
SILENT_PREAMBLE = "（你刚从静默期返回"
SILENT_BG_SECTION = "[背景]"
SILENT_NOW_SECTION = "[当前情况]"
SILENT_SECTION_LINES = (SILENT_BG_SECTION, SILENT_NOW_SECTION)
SILENT_TRIGGER_TAIL = "（←触发句）"

# 事件类型没登记/模板渲染不出来时的兜底唤醒句（生成方 = heartbeat.render_event_facts，
# 判「模板渲染成功没有」的一方 = infrastructure.ai.tool_jobs）。两边共用这个头，
# 别各写各的：文案一改，判据就永久失配（跟「⏰ 你设的闹钟响了」同一个病）。
FALLBACK_WAKE_HEAD = "我醒了（唤醒原因："

# ── ② 剥壳后仍可能残留在行首/行内的系统元数据（不是人话）──────────────────# 由上面的固定字样派生，不另抄一份句子表。读侧（signal.extract_user_net_lines）
# 用它们把模板剥不掉的系统行整行淘汰。
SCAFFOLD_LINE_TOKENS = (
    SECTION_HEAD_PREFIX,
    WAKE_REASON_HEAD,
    NOW_LINE_PREFIX,
    SPOKEN_TIME_PREFIX,
    INJECT_HEAD_TAG,
    SILENT_TRIGGER_TAIL,
)
SCAFFOLD_LINE_PREFIXES = (
    SECTION_HEAD_PREFIX,      # "## ──"：段标题族（流水/社交/待办块同款）
    NOW_LINE_PREFIX[:1],      # "⏰"
    SPOKEN_TIME_PREFIX[:1],   # "🕐"
    "###",                    # 更深一级的标题
    WAKE_TRAILER[:2],         # "──"：其它块的收尾行（/社交关系 ── 等）
)

# ── ③ 存量历史里的行为指令尾（不再生成，只用于截断旧记录）────────────────

LEGACY_INSTRUCTION_TAIL = "如需回应，必须用"
LEGACY_IMAGE_TAIL = "如果上文中出现 `[图片"

LEGACY_DIRECTIVE_MARKERS = (
    LEGACY_INSTRUCTION_TAIL,
    WAKE_TRAILER,
    LEGACY_IMAGE_TAIL,
)


def strip_legacy_directives(content: str) -> str:
    """截掉历史 wake prompt 尾部的行为指令段（从首个老标记处截断）。"""
    cut = len(content)
    for marker in LEGACY_DIRECTIVE_MARKERS:
        i = content.find(marker)
        if i != -1:
            cut = min(cut, i)
    return content[:cut].rstrip() if cut < len(content) else content


__all__ = [
    "WAKE_HEADER",
    "WAKE_TRAILER",
    "WAKE_REASON_HEAD",
    "NOW_LINE_PREFIX",
    "SPOKEN_TIME_PREFIX",
    "INJECT_HEAD_PREFIX",
    "INJECT_HEAD_TAG",
    "SILENT_PREAMBLE",
    "SILENT_BG_SECTION",
    "SILENT_NOW_SECTION",
    "SILENT_SECTION_LINES",
    "SILENT_TRIGGER_TAIL",
    "FALLBACK_WAKE_HEAD",
    "SCAFFOLD_LINE_TOKENS",
    "SCAFFOLD_LINE_PREFIXES",
    "LEGACY_DIRECTIVE_MARKERS",
    "strip_legacy_directives",
]
