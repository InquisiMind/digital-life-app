"""经历流渲染 —— 压缩金字塔的注入消费口。

模块职责（单一归属）：把 messages 表的段原文 + memory_layers 的
segment/slot/day 产物按时间保真度渲染成 wake 上下文。
生产侧（slot/day 生成）在 summaries.consolidation_runtime；本模块只读。
"""
from domain.memory.memory.experience.renderer import (  # noqa: F401
    DAY_SLOTS,
    SESSION_CONTEXT_HARD_LIMIT,
    T0_WINDOW_S,
    T1_ITEM_MAX_CHARS,
    T1_MAX_ITEMS,
    T2_MAX_BLOCKS,
    slot_of_hour,
    slot_period,
    render_experience_stream,
)
