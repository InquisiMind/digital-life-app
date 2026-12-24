# -*- coding: utf-8 -*-
"""念出来之前的符号处理契约（2026-12-24 zhp：「TTS 调整一下，可跳过各种符号」）。

不变量：
  1. 引擎念得难听的符号被跳过：箭头、井号、贴着字的下划线、英文路径里的斜杠、
     !=、网址、键帽表情、№ § ㊙——每条的依据见
     infrastructure/perception/voice/speech_text.py 模块头（都是真机引擎实测）
  2. 引擎念得好的原样留：汉字、字母数字、句读、换行、百分之、+ - = ≥ × ÷ ≈ ± ≠、
     范围的 ~、句尾的 ～、括号引号书名号、日期 12/24、「公交/地铁」、邮箱里的 @、
     ℃ ° ‰、C++
  3. 乘式里的 * 不被 markdown 斜体规则吃掉
  4. 所有出声走 speak() 一个口：_clean_text_for_tts 里带上这一步
全部纯函数，不碰仓库 apps/，不碰网络。
"""
from __future__ import annotations

import pytest

import infrastructure.perception.voice_output as vo
from infrastructure.perception.voice.speech_text import skip_symbols

# ── 1. 念得难听的：跳过去 ────────────────────────────────────────────────────

SKIP_CASES = [
    ("箭头（念「箭头」）", "先备份 → 再重启 → 最后核对", "先备份 再重启 最后核对"),
    ("箭头贴字", "先备份→再重启", "先备份 再重启"),
    ("上箭头（念「上箭头」）", "价格 ↑", "价格"),
    ("双箭头 / 长箭头", "甲 ⇒ 乙，丙 ⟶ 丁", "甲 乙，丙 丁"),
    ("ASCII 箭头", "A -> B，输入 => 输出", "A B，输入 输出"),
    ("井号（念「井号」）", "话题是 #1 优先，问题#1已修", "话题是 1 优先，问题1已修"),
    ("全角井号", "＃今日安排", "今日安排"),
    ("贴字的下划线（念「下划线」）", "这是 _重点内容_ 请看", "这是 重点内容 请看"),
    ("名字里的下划线", "调用 send_message 工具，改 __init__ 就行", "调用 send message 工具，改 init 就行"),
    ("数字间的下划线", "编号 3_500", "编号 3 500"),
    ("英文路径里的斜杠（念「斜杠」）", "文件在 apps/demo/config/app.yaml 里", "文件在 apps demo config app.yaml 里"),
    ("全角竖线", "结果｜状态", "结果 状态"),
    ("感叹号等于（念「感叹号等于」）", "判断 a != b", "判断 a ≠ b"),
    ("网址只念域名", "详见 https://example.com/a/b?x=1 这页", "详见 example.com 这页"),
    ("网址在句末", "打开 https://example.com。", "打开 example.com。"),
    ("没有域名的网址整串不念", "在 file:///Users/demo/a.txt 里", "在 里"),
    ("网址后面贴着汉字（别吞）", "打开https://example.com这页", "打开example.com这页"),
    ("网页转义符还原成字", "甲&amp;乙&nbsp;丙&#39;s &#169;", "甲&乙 丙's ©"),
    ("键帽表情别吞数字", "1️⃣ 打开设置 2️⃣ 点击按钮", "1 打开设置 2 点击按钮"),
    ("表情 / 警告牌 / 勾", "⚠️ 注意\n✅ 已完成\n我下来啦👇\n😄好的", "注意\n已完成\n我下来啦\n好的"),
    ("画线符 / 树形图", "├─ 第一步\n│  └─ 第二步\n────\n● 已办", "第一步\n第二步\n已办"),
    ("圆点当条目", "• 第一点 • 第二点", "第一点 第二点"),
    ("№ § ㊙（念成怪词）", "第 №3 号，见 §2，㊙ 秘密", "第 3 号，见 2， 秘密"),   # 标点后面的空格是原文的，留
    ("带圈数字", "①第一步 ②第二步 ⑴甲 ⒈乙 ⓪丙 ⑳丁 ㉑戊", "1第一步 2第二步 1甲 1.乙 0丙 20丁 21戊"),
    ("带圈字母", "Ⓐ甲 ⓑ乙", "A甲 b乙"),
    ("反引号残留", "参数是 follow_frames`", "参数是 follow frames"),
    ("点名用的 @（念「艾特」）", "@浩普 你看一下这份文档", "浩普 你看一下这份文档"),
    ("点名用的全角 @", "＠浩普 看一下", "浩普 看一下"),
    ("字面的 \\n 转义", "第一行\\n第二行", "第一行\n第二行"),
    ("转义的引号", '他说\\"好\\"', '他说"好"'),
    ("换行标签 / 其他标签 / 实体", "第一行<br>第二行<br/>把 <b>加粗</b> 去掉，甲&nbsp;乙", "第一行\n第二行\n把 加粗 去掉，甲 乙"),
    ("Windows 路径", "在 C:\\Users\\demo 里", "在 C: Users demo 里"),
    ("零宽字符 / 变体选择符", "甲\u200d乙\u200b丙\ufe0f丁", "甲乙丙丁"),
]


# ── 2. 念得好的：原样留 ──────────────────────────────────────────────────────

KEEP_CASES = [
    ("纯中文", "明天三点在二楼开会，记得带电脑。"),
    ("中英混排", "先看 followFrames 这个参数，再调用 sendMessage"),
    ("换行是停顿", "第一件事是买菜\n第二件事是取快递\n\n另起一段"),
    ("数学符号引擎念得好", "完成度 85%，宽 = 320，版本 ≥ 2.0，3×4 等于 12，8÷2 等于 4，耗时 ≈ 2 秒，误差 ±0.5，9 − 4，a ≠ b"),
    ("范围的波浪号 / 句尾的 ～", "大概三～五个，大概 3~5 分钟，好哒～我这就去办～"),
    ("括号 / 引号 / 书名号只停顿", "我明天去（如果不下雨），这叫「让路」，他说“好”，见《红楼梦》"),
    ("日期里的斜杠", "日期 12/24，2024/12/24，第1/2页"),
    ("中文之间的斜杠（引擎念「或」）", "可以走公交/地铁，甲／乙／丙"),
    ("邮箱里的 @（引擎念 at）", "发到 someone@example.com"),
    ("单位符号", "室温 25℃，角度 90°，误差 5‰，花了 $12，共 ¥99"),
    ("C++ / 版本号", "用 C++ 写的，版本 v1.2.3-beta"),
    ("省略号 / 破折号 / 冒号", "等等……再看看，我——想了想，注意:这是重点"),
    ("乘式里的星号（引擎念「乘」）", "3*4 等于 12，2 * 3 * 4 等于 24"),
    ("英文", "Open the file and check the result before you call me."),
    ("间隔点", "时间 · 地点 · 人物"),
]


@pytest.mark.parametrize(("raw", "want"), [c[1:] for c in SKIP_CASES], ids=[c[0] for c in SKIP_CASES])
def test_symbols_the_engine_reads_badly_are_skipped(raw, want):
    assert skip_symbols(raw) == want


@pytest.mark.parametrize(("raw", ), [c[1:] for c in KEEP_CASES], ids=[c[0] for c in KEEP_CASES])
def test_symbols_the_engine_reads_well_are_left_alone(raw):
    assert skip_symbols(raw) == raw


def test_skip_symbols_is_idempotent_and_never_touches_empty():
    for raw, want in [c[1:] for c in SKIP_CASES]:
        assert skip_symbols(want) == want          # 再过一遍不会继续变
    assert skip_symbols("") == ""


# ── 3 / 4. 接进出声口之后 ─────────────────────────────────────────────────────

def test_multiplication_survives_markdown_italic_strip():
    """以前 2 * 3 * 4 被当成一对斜体标记吃成「234」（2026-12-24 实测）。"""
    assert vo._strip_markdown("2 * 3 * 4 等于 24") == "2 * 3 * 4 等于 24"
    assert vo._strip_markdown("3*4*5") == "3*4*5"
    # 真斜体照旧剥掉
    assert vo._strip_markdown("这是 *重点* 请看") == "这是 重点 请看"
    assert vo._clean_text_for_tts("2 * 3 * 4 等于 24") == "2 * 3 * 4 等于 24"


def test_speech_gate_applies_markdown_then_symbols():
    """所有出声都走 speak() → _clean_text_for_tts：先剥 markdown，再跳过难听的符号。"""
    assert vo._clean_text_for_tts("**方案**：甲 → 乙（`x_y`）#1") == "方案：甲 乙（x y）1"
    # 半角竖线早就由 _strip_markdown 转成逗号（表格内外都一样），这一步不动它
    assert vo._clean_text_for_tts("用 cat a.txt | wc 数行数") == "用 cat a.txt， wc 数行数"
    # 表格行的空格和空行是 _strip_markdown 原来的样子，这一步不动它
    assert vo._clean_text_for_tts("| 名称 | 数值 |\n|---|---|\n| 甲 | 9 |") == "名称， 数值\n\n甲， 9"
    assert vo._clean_text_for_tts('先看 [文档](https://example.com/a)，再打开 https://example.com/b。') == (
        "先看 文档，再打开 example.com。")
    assert vo._clean_text_for_tts("<at user_id=\"u1\"></at>@浩普 明天 **三点** 开会～") == "浩普 明天 三点 开会～"


def test_cleaned_text_never_ends_up_empty_when_the_line_had_words():
    """跳过符号不能把有字的一句清空（空句会被 speak 当成没话说）。"""
    assert vo._clean_text_for_tts("✅ → #1 已完成 ①️") == "1 已完成 1"
