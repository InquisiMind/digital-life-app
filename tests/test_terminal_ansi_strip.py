"""终端 / 代码执行输出的转义串清洗（两个工具各有一份同形态的正则）。

2026-12-12 复查实锤：重排 terminal_tool 头部时把 OSC 分支的 ``\\x1b]`` 敲成了
``\\x1b[``——macOS 上天天在用的路径（zsh 登录 shell 的终端集成就靠它清掉），
全量两千多条测试却一条都没红。敲错的那版除了清不掉 OSC，还会把「ESC[ 到下一个
BEL」之间的正常输出整段吞掉。这里把「清什么、绝不清什么」写死。
"""
from __future__ import annotations

import pytest

CASES = [
    ("\x1b[31mred\x1b[0m", "red"),            # CSI 颜色
    ("\x1b[2K\x1b[1;1Hcleared", "cleared"),  # 清行 / 光标定位
    ("\x1b]133;A\x07prompt", "prompt"),       # OSC…BEL（zsh 终端集成的命令开始标记）
    ("\x1b]0;title\x07text", "text"),         # OSC 标题
    ("plain output", "plain output"),
    ("中文输出不被动", "中文输出不被动"),
]


@pytest.mark.parametrize("raw, clean", CASES)
def test_strip_ansi_removes_csi_and_osc_sequences(raw, clean):
    from interfaces.tools.code_execution_tool import _strip_ansi as strip_code
    from interfaces.tools.terminal_tool import _strip_ansi

    assert _strip_ansi(raw) == clean
    assert strip_code(raw) == clean


def test_strip_ansi_never_eats_text_between_csi_and_a_bel():
    """敲错的那版会把「ESC[ 到下一个 BEL」整段吞掉——BEL（终端响铃）后面还有正常输出。"""
    from interfaces.tools.terminal_tool import _strip_ansi

    assert _strip_ansi("\x1b[Kkept\x07also kept") == "kept\x07also kept"


def test_both_tools_strip_the_same_sequences():
    """两份正则是同一条：改一处必须改两处（分开写是为了两个工具互不 import）。"""

    from interfaces.tools.code_execution_tool import ANSI_RE as CODE_RE
    from interfaces.tools.terminal_tool import ANSI_RE

    assert CODE_RE.pattern == ANSI_RE.pattern
    assert ANSI_RE.pattern == r"\x1b\[[0-9;]*[a-zA-Z]|\x1b\][^\x07]*\x07"
