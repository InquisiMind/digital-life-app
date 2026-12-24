"""会话中途投递时流水要重画（2026-12-24 zhp）。

旧行为：流水只在唤醒那一刻画一次；会话中途来新话，只把这句话追加进去、
从不重画流水——她上下文里还是几分钟前那版（09:15 实况：中途注入三条，
流水块一直是唤醒开头那份）。

本文件锁 `_refresh_chat_stream` 三条：
  1. 已有旧块 → **原地替换**（只有一块、位置不变、内容最新）；
  2. 没有旧块 → 贴到尾部（紧跟其后 append 的就是这条事件 = 贴在事件正上方）；
  3. 非对话通道（无 chat_id / 系统通道）→ 一个字都不加。
"""
from __future__ import annotations

import pytest

from infrastructure.ai.agent import AIAgent


def _agent():
    agent = AIAgent.__new__(AIAgent)
    agent.instance_id = "iid-stream-refresh"
    agent.session_id = "sess-refresh"
    agent.model = ""
    return agent


@pytest.fixture
def fake_render(monkeypatch):
    """拦掉真账本：渲染返回带序号的正文，便于断言「换成了新的那份」。"""
    calls: list[str] = []
    import domain.lifecycle.chat_stream as cs

    def _render(chat_id, session_id=None, **kw):
        calls.append(chat_id)
        return f"## ── 当前对话近期流水 ──\n（语音对话）\n浩普：第 {len(calls)} 版\n## ── /当前对话近期流水 ──"

    monkeypatch.setattr(cs, "render_stream_text", _render)
    return calls


def test_replaces_existing_block_in_place(fake_render):
    """旧块原地替换：位置不变、只一块、内容是新的。"""
    agent = _agent()
    messages = [
        {"role": "user", "content": "## ── 当前对话近期流水 ──\n旧版", "_sys_tool": "chat_stream"},
        {"role": "user", "content": "事件一"},
        {"role": "assistant", "content": ""},
    ]
    agent._refresh_chat_stream(messages, "customer:zhp_voice")
    assert len(messages) == 3, "不许新增块"
    assert messages[0]["_sys_tool"] == "chat_stream"
    assert "第 1 版" in messages[0]["content"], "内容必须刷新"
    assert "事件一" in str(messages[1]["content"]), "位置不变，事件还在块后面"


def test_appends_block_when_absent(fake_render):
    """没有旧块 → 贴到当前尾部（随后 append 的事件就在它正下方）。"""
    agent = _agent()
    messages = [{"role": "user", "content": "事件一"}]
    agent._refresh_chat_stream(messages, "customer:zhp_voice")
    assert len(messages) == 2
    assert messages[-1]["_sys_tool"] == "chat_stream"


def test_skips_when_no_chat_id(fake_render):
    """无 chat_id（定时/自驱唤醒的事件）→ 不刷、不加。"""
    agent = _agent()
    messages: list = []
    agent._refresh_chat_stream(messages, "")
    assert messages == []
    assert fake_render == [], "不该读账本"


def test_skips_system_channel(fake_render):
    """系统通道（非对话地址）→ 不刷。"""
    agent = _agent()
    messages: list = []
    agent._refresh_chat_stream(messages, "system:internal")
    assert messages == []
    assert fake_render == []


def test_empty_render_adds_nothing(fake_render, monkeypatch):
    """渲染返回空串（通道里没话）→ 不加空块。"""
    import domain.lifecycle.chat_stream as cs
    monkeypatch.setattr(cs, "render_stream_text", lambda *a, **k: "")
    agent = _agent()
    messages: list = []
    agent._refresh_chat_stream(messages, "customer:zhp_voice")
    assert messages == []


def test_multiple_refreshes_keep_single_block(fake_render):
    """连刷三次仍然只有一块、内容是最新那版（不堆叠）。"""
    agent = _agent()
    messages: list = []
    for _ in range(3):
        agent._refresh_chat_stream(messages, "customer:zhp_voice")
        messages.append({"role": "user", "content": "新事件"})
    blocks = [m for m in messages if m.get("_sys_tool") == "chat_stream"]
    assert len(blocks) == 1, f"应有且只有一块，实际 {len(blocks)}"
    assert "第 3 版" in blocks[0]["content"]
