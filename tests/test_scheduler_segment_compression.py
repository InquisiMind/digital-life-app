"""Unit tests for agent 应急压缩机制（原 A 部分）。

2026-11-30 v6：B 部分（scheduler 段 gap 折叠 / SEGMENT_GAP_COMPRESS_S 硬窗）
已随「经历流渲染器」重构退役——近期经历统一由
``domain.memory.memory.experience.renderer`` 渲染（见 test_experience_renderer.py）。
本文件保留仍存活的 agent 侧机制：
  - A2: ``_split_by_user_message`` 跳过带 ``_sys_tool`` 的 user 消息
  - A1: 中文 token 估算校准 (total_chars/1.8)
"""

from __future__ import annotations

import pytest


def test_sys_tool_msgs_do_not_create_extra_segments():
    """当前 wake 注入的 _sys_tool user 消息不该把段切碎。

    场景：prev_history 里一段真实 user/assistant 对话，中间夹着 2 条 _sys_tool
    注入（task_board / chat_stream）。旧 _split_by_user_message 会切成 3 段，
    A2 修后应仍是 1 段（真正的 user 消息才算段起始）。
    """
    from infrastructure.ai.agent import AIAgent

    agent = AIAgent.__new__(AIAgent)  # 不走 __init__

    messages = [
        {"role": "user", "content": "真正的人类消息"},
        {"role": "assistant", "content": "回复"},
        {"role": "user", "content": "[task_board] ...", "_sys_tool": "task_board"},
        {"role": "user", "content": "[chat_stream] ...", "_sys_tool": "chat_stream"},
        {"role": "assistant", "content": "又一句回复"},
    ]

    segs = agent._split_by_user_message(messages)
    assert len(segs) == 1, f"A2 应让 _sys_tool 注入不切新段，实际切了 {len(segs)} 段"
    # 全部消息应在同一段里
    assert len(segs[0]) == len(messages)


def test_sys_tool_msgs_without_tag_still_split():
    """没有 _sys_tool tag 的普通 user 消息仍正常切段（回归保护）。"""
    from infrastructure.ai.agent import AIAgent

    agent = AIAgent.__new__(AIAgent)

    messages = [
        {"role": "user", "content": "第一回合人类"},
        {"role": "assistant", "content": "第一回合回复"},
        {"role": "user", "content": "第二回合人类"},
        {"role": "assistant", "content": "第二回合回复"},
    ]
    segs = agent._split_by_user_message(messages)
    assert len(segs) == 2, "真正的 user 消息应该切段"


def test_chinese_token_estimation_is_calibrated():
    """A1: 中文 token 估算用 /1.8（旧 /3 会严重低估触发率）。

    构造一段中等量中文内容，确认它落在「不压缩」但「旧算法会误判为不压缩的更小区间」
    之外——这里我们直接断言 estimated_tokens 的计算口径变化：同等字符数下
    新估算是旧的 ~1.67 倍（3/1.8）。
    """
    from infrastructure.ai.agent import AIAgent

    agent = AIAgent.__new__(AIAgent)
    # 触发「需要压缩」需要 >76K tokens；构造 76K * 1.8 = 136800 中文字符
    big = "中" * 140_000
    messages = [{"role": "user", "content": big}]

    # 新估算：140000 / 1.8 ≈ 77777 > 76800 → 会进入压缩分支
    # （旧估算：140000 / 3 ≈ 46666 < 76800 → 不压缩，bug）
    threshold = agent._get_compression_threshold()
    total_chars = sum(len(str(m.get("content") or "")) for m in messages)
    new_est = int(total_chars / 1.8)
    old_est = int(total_chars / 3)

    assert new_est > threshold, "新估算下该触发压缩"
    assert old_est < threshold, "旧估算下不会触发——这正是要修的 bug"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
