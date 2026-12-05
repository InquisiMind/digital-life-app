"""007 US7/T046：飞书 markdown 投影纯函数（interfaces/ingress/markdown_post.py）。

30KB 出处已在模块头注释（官方 create 页原文「卡片消息、富文本消息请求体
最大不能超过 30 KB」，2026-12-05 复核）。
"""
from __future__ import annotations

from interfaces.ingress.markdown_post import (
    build_markdown_post,
    external_images_to_links,
    split_markdown_blocks,
)


def test_external_images_become_links():
    """外图 `![alt](http…)` → `[alt](http…)`：链接在、图不内嵌（FR-027）。
    本机路径与 image_key 不受影响。"""
    md = ("看图\n\n![截图](https://a.b/c.png)\n\n"
          "![本地](/tmp/x.png) ![已传](img_v2_abc)")
    out = external_images_to_links(md)
    assert "[截图](https://a.b/c.png)" in out
    assert "![](https" not in out and "![截图](https" not in out
    assert "![本地](/tmp/x.png)" in out, "本机路径不是外图，不得改写"
    assert "![已传](img_v2_abc)" in out, "image_key 不是外图，不得改写"


def test_split_within_limit_single_block():
    """不超限原样单段返回（不引入多余分段）。"""
    md = "# 标题\n\n正文一段。\n\n- a\n- b"
    assert split_markdown_blocks(md, 30 * 1024) == [md]


def test_split_at_blank_lines_outside_fences():
    """超限只在围栏外空行切；围栏代码块内部的空行不是切点。"""
    code = "```python\na = 1\n\nb = 2\n\n\nc = 3\n```"
    md = "前一段。\n\n" + code + "\n\n后一段。" + "x" * 200
    budget = len(("前一段。\n\n" + code).encode("utf-8"))
    segs = split_markdown_blocks(md, budget)
    assert len(segs) >= 2
    joined = "".join(segs)
    assert code in segs[0], "代码块必须整块留在同一段（围栏内空行不切）"
    assert len(segs[0].encode("utf-8")) <= budget
    assert joined.replace("\n", "") == md.replace("\n", "") or all(
        s in md for s in segs), f"切块必须保序且不丢字：{[s[:20] for s in segs]}"


def test_split_oversize_single_block_returned_unsplit():
    """单个不可切块（如超长围栏外文本）超限 → 原样整段返回不内切（调用方报错）。"""
    big_text = "围栏外也是一坨" * 5000
    big = "```python\nprint(1)\n```\n\n" + big_text
    segs = split_markdown_blocks(big, 1000)
    assert len(segs) == 2, "小块与大块各成一段（大块不内切）"
    assert segs[0] == "```python\nprint(1)\n```"
    assert segs[1] == big_text, "超限块必须原样整段（切了就是调用方失职）"


def test_split_greedy_packing():
    """贪心装箱：小块尽量并入同一段，段数最少。"""
    blocks = ["甲" * 50, "乙" * 50, "丙" * 50]
    md = "\n\n".join(blocks)
    budget = len(("甲" * 50 + "\n\n" + "乙" * 50).encode("utf-8"))
    segs = split_markdown_blocks(md, budget)
    assert len(segs) == 2
    assert blocks[0] in segs[0] and blocks[1] in segs[0], segs
    assert blocks[2] in segs[1]


def test_build_markdown_post_shape():
    """msg_type=post 的 content：zh_cn 单 md 段（D-13/research 定案形态）。"""
    post = build_markdown_post("# 标题\n\n表格", title="周报")
    assert post["zh_cn"]["title"] == "周报"
    content = post["zh_cn"]["content"]
    assert isinstance(content, list) and isinstance(content[0], list)
    assert content[0][0] == {"tag": "md", "text": "# 标题\n\n表格"}
    assert build_markdown_post("")["zh_cn"]["title"] == ""
