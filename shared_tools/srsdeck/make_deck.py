#!/usr/bin/env python3
"""markdown 大纲 → 16:9 PPTX（汇报/确认材料速生成）。

用法：
    python3 make_deck.py <outline.md> <out.pptx>

大纲规则：
    # 封面标题                    ← 文档里第一个 H1 = 封面标题
    ## 这一页的结论（写结论不写主题）
    - 正文要点一（≤6 行）
    - 正文要点二
    ## 下一页结论
    ...

设计口径（与 srs2-writing/references/genre-deck.md 一致）：
  - 一页一个结论，标题句就是结论
  - 正文最多 6 行，超出时脚本截断并告警
  - 深色卡片风、16:9、中文用苹方/黑体

依赖：python-pptx（生产引擎 venv 已装 1.0.2）
"""
from __future__ import annotations

import sys
from pathlib import Path

from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.text import PP_ALIGN
from pptx.util import Emu, Inches, Pt

# 16:9
PAGE_W, PAGE_H = Inches(13.333), Inches(7.5)

# 配色：深色底 + 亮色强调
BG = RGBColor(0x14, 0x16, 0x1C)
CARD = RGBColor(0x1E, 0x21, 0x2A)
TXT = RGBColor(0xEC, 0xEE, 0xF3)
DIM = RGBColor(0x9A, 0xA1, 0xB2)
ACCENT = RGBColor(0x4D, 0xA3, 0xFF)

FONT = "PingFang SC"

MAX_BULLETS = 6


def _parse(path: Path) -> tuple[str, list[tuple[str, list[str]]]]:
    title = ""
    pages: list[tuple[str, list[str]]] = []
    cur_head: str | None = None
    cur_items: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.rstrip()
        s = line.strip()
        if s.startswith("# ") and not s.startswith("## "):
            if not title:
                title = s[2:].strip()
                continue
        if s.startswith("## "):
            if cur_head is not None:
                pages.append((cur_head, cur_items))
            cur_head = s[3:].strip()
            cur_items = []
            continue
        if s.startswith(("- ", "* ")) and cur_head is not None:
            cur_items.append(s[2:].strip())
        elif s and cur_head is not None and not cur_items:
            # 段落也当要点收
            cur_items.append(s)
    if cur_head is not None:
        pages.append((cur_head, cur_items))
    return title, pages


def _blank(prs: Presentation):
    layout = prs.slide_layouts[6]  # blank
    slide = prs.slides.add_slide(layout)
    bg = slide.shapes.add_shape(
        1, 0, 0, prs.slide_width, prs.slide_height)
    bg.fill.solid()
    bg.fill.fore_color.rgb = BG
    bg.line.fill.background()
    return slide


def _cover(prs: Presentation, title: str):
    slide = _blank(prs)
    box = slide.shapes.add_textbox(
        Inches(1.1), Inches(2.7), PAGE_W - Inches(2.2), Inches(2))
    tf = box.text_frame
    tf.word_wrap = True
    p = tf.paragraphs[0]
    p.text = title or "汇报"
    p.font.size = Pt(40)
    p.font.bold = True
    p.font.color.rgb = TXT
    p.font.name = FONT

    rule = slide.shapes.add_shape(
        1, Inches(1.1), Inches(4.55), Inches(2.2), Pt(4))
    rule.fill.solid()
    rule.fill.fore_color.rgb = ACCENT
    rule.line.fill.background()

    sub = slide.shapes.add_textbox(
        Inches(1.1), Inches(4.9), PAGE_W - Inches(2.2), Inches(1))
    stf = sub.text_frame
    stf.word_wrap = True
    sp = stf.paragraphs[0]
    sp.text = "元理无限 · SRS 编制"
    sp.font.size = Pt(14)
    sp.font.color.rgb = DIM
    sp.font.name = FONT


def _page(prs: Presentation, idx: int, head: str, items: list[str]):
    slide = _blank(prs)

    # 页眉：序号 + 结论标题
    num = slide.shapes.add_textbox(
        Inches(1.0), Inches(0.62), Inches(0.9), Inches(0.5))
    np_ = num.text_frame.paragraphs[0]
    np_.text = f"{idx:02d}"
    np_.font.size = Pt(20)
    np_.font.bold = True
    np_.font.color.rgb = ACCENT
    np_.font.name = FONT

    head_box = slide.shapes.add_textbox(
        Inches(1.75), Inches(0.5), PAGE_W - Inches(2.9), Inches(1.5))
    htf = head_box.text_frame
    htf.word_wrap = True
    hp = htf.paragraphs[0]
    hp.text = head
    hp.font.size = Pt(30)
    hp.font.bold = True
    hp.font.color.rgb = TXT
    hp.font.name = FONT
    hp.alignment = PP_ALIGN.LEFT

    # 分隔线
    line = slide.shapes.add_shape(
        1, Inches(1.75), Inches(2.05), PAGE_W - Inches(2.9), Pt(2))
    line.fill.solid()
    line.fill.fore_color.rgb = RGBColor(0x33, 0x38, 0x44)
    line.line.fill.background()

    # 正文卡片
    body = slide.shapes.add_textbox(
        Inches(1.75), Inches(2.35), PAGE_W - Inches(2.9), Inches(4.4))
    btf = body.text_frame
    btf.word_wrap = True
    shown = items[:MAX_BULLETS]
    for i, it in enumerate(shown):
        p = btf.paragraphs[0] if i == 0 else btf.add_paragraph()
        p.text = f"·  {it}"
        p.font.size = Pt(19)
        p.font.color.rgb = TXT if i == 0 else RGBColor(0xD3, 0xD7, 0xE0)
        p.font.name = FONT
        p.space_after = Pt(14)

    if len(items) > MAX_BULLETS:
        warn = slide.shapes.add_textbox(
            Inches(1.75), Inches(6.85), PAGE_W - Inches(2.9), Inches(0.4))
        wp = warn.text_frame.paragraphs[0]
        wp.text = f"⚠ 本页 {len(items)} 条超出 6 条上限，已截断 {len(items) - MAX_BULLETS} 条——该拆页"
        wp.font.size = Pt(11)
        wp.font.color.rgb = RGBColor(0xFF, 0xA5, 0x5C)
        wp.font.name = FONT


def build(outline: Path, out: Path) -> tuple[int, list[str]]:
    title, pages = _parse(outline)
    prs = Presentation()
    prs.slide_width = Emu(PAGE_W)
    prs.slide_height = Emu(PAGE_H)
    _cover(prs, title)
    warns = []
    for i, (head, items) in enumerate(pages, start=1):
        if len(items) > MAX_BULLETS:
            warns.append(f"第 {i} 页「{head[:20]}」有 {len(items)} 条（上限 {MAX_BULLETS}）")
        _page(prs, i, head, items)
    out.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(out))
    return len(pages) + 1, warns


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__)
        return 2
    src, dst = Path(argv[1]), Path(argv[2])
    if not src.exists():
        print(f"大纲不存在: {src}")
        return 2
    n, warns = build(src, dst)
    print(f"生成 {dst}（{n} 页）")
    for w in warns:
        print("  警告:", w)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
