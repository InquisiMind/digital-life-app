"""唤醒组装分段计时行为锁（2026-12-08 观测性埋点）。

背景：唤醒组装 2~7s 成串但 payload 仅 12k、零网络调用、纯本地，日志无法
拆归属——_stage 上下文器给 _chat 各段计时，「LLM call」行旁落一行
wake assemble timing（按耗时降序）。零行为变化。
"""
import inspect
import time

import infrastructure.ai.agent as agent_mod
from infrastructure.ai.agent import AIAgent


def test_stage_accumulates_ms():
    """同名段累计毫秒；异常不外漏（finally 兜底吞掉账本故障）。"""
    ag = object.__new__(AIAgent)
    ag._stage_times = {}
    with ag._stage("recall"):
        time.sleep(0.01)
    assert ag._stage_times["recall"] >= 5        # ~10ms 计入（下限留调度余量）
    with ag._stage("recall"):
        pass
    assert ag._stage_times["recall"] >= 5        # 同名段累加而非覆盖
    # 账本缺失时静默不炸（辅助调用者没建账也不受影响）
    ag2 = object.__new__(AIAgent)
    with ag2._stage("x"):
        pass


def test_chat_stage_tripwire():
    """_chat 各段包衰齐全 + 每调用清账 + LLM call 行旁落账 + run_conversation 前置段。"""
    src = inspect.getsource(agent_mod.AIAgent._chat)
    for stage in ("signalled", "due_db", "recall", "prune", "op_recall", "compress",
                  "tools_def", "sanitize", "inline_img", "follow",
                  "tool_index", "customize"):
        assert f'self._stage("{stage}")' in src, stage
    assert "self._stage_times = {}" in src       # 每次调用一份账
    assert "wake assemble timing" in src
    src2 = inspect.getsource(agent_mod.AIAgent.run_conversation)
    assert "_t_entry" in src2 and "_entry_ms" in src2


def test_wake_legs_tripwire():
    """全程毫秒账的接线钉（2026-12-23 zhp「毫秒级的账」）。

    agent 里的四个点（chat/payload/post）与调度侧的打点/落行都在——
    少一个，真机 `wake legs` 那一行就会缺一段，账就断了。"""
    chat = inspect.getsource(agent_mod.AIAgent._chat)
    for mark in ('_wl.mark("chat")', '_wl.mark("payload")', '_wl.mark("post")'):
        assert mark in chat, mark

    import domain.lifecycle.scheduler as sched_mod

    wake = inspect.getsource(sched_mod._wake_digital_life_inner_safe)
    for mark in ('_ledger.mark("begin")', '_ledger.mark("session")',
                 '_ledger.mark("history")', '_ledger.mark("pre")',
                 "_ledger.finish()"):
        assert mark in wake, mark
    assert "_wake_legs.start(" in wake
    assert "_wb.run_blocks(_block_specs" in wake
