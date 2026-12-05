"""飞书 markdown 投影的纯函数层（007 US7/T046；无 I/O，收口飞书 post 组装）。

30KB 上限出处（2026-12-05 实现时按官方「发送消息」页复核原文）：
  「文本消息请求体最大不能超过 150 KB。」
  「卡片消息、富文本消息请求体最大不能超过 30 KB。」
  —— open.feishu.cn/document/server-docs/im-v1/message/create
富文本 post 的 ``md`` 标签支持 CommonMark 0.31 + GFM 常用语法（表格/任务
列表/删除线/自动链接）与 @、图片扩展（官方《发送消息内容》文档）。

三个纯函数（R-Feishu / FR-027）：
  external_images_to_links(md)      外部图片退化为链接（外图不内嵌、不上传）
  split_markdown_blocks(md, max)    只在围栏代码块外的空行切；单块超限不切，
                                    由调用方报错
  build_markdown_post(md)           msg_type=post 的 content（zh_cn 单 md 段）
"""
from __future__ import annotations

import re

_FENCE_RE = re.compile(r"```.*?```", re.S)
# 外部图片：![alt](http…)（本机路径与 image_key 不匹配 http，天然不受影响）
_EXT_IMG_RE = re.compile(r"!\[([^\]]*)\]\((https?://[^)\s]+)\)")


def external_images_to_links(md: str) -> str:
    """外部图片 `![alt](http…)` → `[alt](http…)`：链接保留，图不内嵌（FR-027）。"""
    return _EXT_IMG_RE.sub(r"[\1](\2)", md or "")


def split_markdown_blocks(md: str, max_bytes: int) -> list[str]:
    """按 UTF-8 字节上限切块：块尽量大、只在围栏外空行处切。

    块间空行剥掉、装箱时补回一个——预算按内容字节精确对齐；
    单个块本身超限 → 原样成为一段不切（T046 契约），调用方负责对超限段报错；
    输入不超限 → 原样单段返回。
    """
    md = md or ""
    if len(md.encode("utf-8")) <= max_bytes:
        return [md]
    spans = [m.span() for m in _FENCE_RE.finditer(md)]

    def _in_fence(i: int) -> bool:
        return any(a <= i < b for a, b in spans)

    blocks: list[str] = []
    last = 0
    for m in re.finditer(r"\n[ \t]*\n", md):
        if _in_fence(m.start()):
            continue
        blocks.append(md[last:m.start()])
        last = m.end()
    blocks.append(md[last:])
    blocks = [b for b in blocks if b.strip()]

    out: list[str] = []
    cur = ""
    for blk in blocks:
        cand = (cur + "\n\n" + blk) if cur else blk
        if len(cand.encode("utf-8")) <= max_bytes:
            cur = cand
            continue
        if cur:
            out.append(cur)
        cur = blk          # 单块超限也照收（不切），超限检查归调用方
    if cur.strip():
        out.append(cur)
    return out if out else [md]


def build_markdown_post(md: str, title: str = "") -> dict:
    """msg_type=post 的 content：zh_cn 单 ``md`` 段（飞书整段吃 CommonMark/GFM）。"""
    return {"zh_cn": {"title": title or "",
                      "content": [[{"tag": "md", "text": md or ""}]]}}
