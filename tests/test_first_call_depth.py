"""首轮降档（first_call_depth）机制测试。

机制本体（2026-11-29 定）：scheduler 传 first_call_depth=FIRST_CALL_DEPTH，
本 wake 第一次 LLM 调用按它降档，之后的调用回到人的基本档。
2026-12-27 zhp「把 quick 模式关掉，没思考回的话全是垃圾」：FIRST_CALL_DEPTH
改回 "standard"——首轮不再降档速答；机制保留（配置仍可显式给 quick）。
"""
from __future__ import annotations

import pytest

from domain.lifecycle import scheduler
from infrastructure.ai.agent import AIAgent, ChatCancelled
from infrastructure.ai.providers import DeepSeekProvider


def _bare_agent(depth: str, first_call_depth: str = "") -> AIAgent:
    """绕过 __post_init__（工具装载/目录创建），只喂本机制用到的两个属性。"""
    agent = AIAgent.__new__(AIAgent)
    agent.reasoning_config = {"depth": depth}
    agent._first_call_depth_pending = (first_call_depth or "").strip()
    return agent


def test_first_call_quick_then_standard():
    """第一次调用 quick（速答），第二次起回基本档（干活可以思考）。"""
    agent = _bare_agent("standard", first_call_depth="quick")
    first = agent._effective_reasoning_config()
    assert first == {"depth": "quick"}
    second = agent._effective_reasoning_config()
    assert second == {"depth": "standard"}
    third = agent._effective_reasoning_config()
    assert third == {"depth": "standard"}


def test_first_call_quick_then_deep():
    agent = _bare_agent("deep", first_call_depth="quick")
    assert agent._effective_reasoning_config() == {"depth": "quick"}
    assert agent._effective_reasoning_config() == {"depth": "deep"}


def test_no_override_uses_base_depth():
    agent = _bare_agent("deep")
    assert agent._effective_reasoning_config() == {"depth": "deep"}
    assert agent._effective_reasoning_config() == {"depth": "deep"}


def test_override_keeps_depth_map():
    """覆盖只改 depth；配置层的 depth_map（网关值域覆盖）原样保留。"""
    agent = _bare_agent("standard", first_call_depth="quick")
    agent.reasoning_config = {"depth": "standard", "depth_map": {"deep": "max"}}
    out = agent._effective_reasoning_config()
    assert out == {"depth": "quick", "depth_map": {"deep": "max"}}


def test_scheduler_first_call_depth_is_standard_for_every_wake():
    """2026-12-27 zhp 关 quick 档：首轮对所有事件用标准档，不再降档速答。"""
    assert scheduler.FIRST_CALL_DEPTH == "standard"


def _loop_agent(tmp_path, monkeypatch, *, first_call_depth: str) -> tuple[AIAgent, list[str]]:
    """最小可跑的唤醒循环：假 _chat 记下本次拿到的档位；第一次被抢占取消，
    第二次直接抛哨兵异常退出循环。"""
    agent = AIAgent.__new__(AIAgent)
    agent.session_id = ""
    agent.session_db = None
    agent.audit_ctx = None
    agent.session_log_file = tmp_path / "no-session-log.json"
    agent.max_iterations = 3
    agent._provider = DeepSeekProvider()
    agent.reasoning_config = {"depth": "standard"}
    agent._first_call_depth_pending = first_call_depth
    agent._preempt_streak = 0
    agent._preempt_disabled = False
    depths: list[str] = []

    class _Stop(Exception):
        pass

    def fake_chat(_messages):
        depths.append(agent._effective_reasoning_config()["depth"])
        if len(depths) == 1:
            raise ChatCancelled()
        raise _Stop()

    monkeypatch.setattr(agent, "_chat", fake_chat)
    monkeypatch.setattr(agent, "_append_message", lambda *a, **k: None)
    monkeypatch.setattr(agent, "_write_log", lambda *a, **k: None)
    monkeypatch.setattr(agent, "_dump_llm_input", lambda *a, **k: None)
    monkeypatch.setattr(agent, "_can_call_llm", lambda: True)
    with pytest.raises(_Stop):
        agent.run_conversation("在吗")
    return agent, depths


def test_preempt_cancel_rearms_first_call_quick(tmp_path, monkeypatch):
    """首轮调用被抢占取消=这次唤醒还没有完成的调用：重拼后的首答仍是速答。

    速答标记在 _chat 组请求时就被消费；取消后若不复位，重发的首答会带着思考
    出来（「事件首轮不思考」在抢话路径上失效）。"""
    agent, depths = _loop_agent(tmp_path, monkeypatch, first_call_depth="quick")
    assert depths == ["quick", "quick"]
    # 第二次调用同样消费了标记；之后再被取消也只会复位成空（不无限速答）
    assert agent._preempt_streak == 1


def test_preempt_cancel_after_first_completed_call_keeps_base_depth(tmp_path, monkeypatch):
    """非首轮的调用被取消：复位的本来就是空，不会把基本档误降成速答。"""
    _, depths = _loop_agent(tmp_path, monkeypatch, first_call_depth="")
    assert depths == ["standard", "standard"]
