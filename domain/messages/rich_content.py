"""富消息内容规则（007 切片A）——「一份内容、四个投影」的领域规则层。

投影契约（specs/007-rich-message-rendering/data-model.md §5）：模型回看 /
朗读 / 屏幕 / 通道各自从消息记录派生，互不解析对方的输出。本模块只放纯
函数（不读 HTTP/UI/文件内容）：

- normalize_format：作者契约的格式归一（contracts/send-message-format.md §2）
- compose_attachment_hint / strip_attachment_hint：附件提示行的拼装与确定性
  求逆——提示行是「模型感知投影」（入站正文的一部分，FR-018 不变），
  显示投影按结构化附件把它剥掉（FR-016：不再靠前端正则抠正文）
- attachment_views：附件记录 → 附件视图（url 三级解析，data-model §3；
  页面只按登记结果读取，FR-032）
- local_image_paths / replace_local_image：Markdown 里的本机图片——提取路径
  （发送侧登记用）、把某一处换成别的写法（飞书换成 image_key）。
  contracts/send-message-format.md R-MarkdownImages
"""
from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from urllib.parse import quote, unquote

FORMAT_TEXT = "text"
FORMAT_MARKDOWN = "markdown"

_KNOWN_FORMATS = {FORMAT_TEXT, FORMAT_MARKDOWN}

# `![说明](目标 标题)` 的「目标」有两种写法（markdown 的规矩，页面用的解析器同此）：
#   裸串   —— 不含空白和括号，如 (/abs/a.png)
#   尖括号 —— < > 包住，里面可以带空格、括号，如 (<C:/Users/me/a b.png>)
# 目标按网址的写法做过百分号转义（空格 %20、中文 %E5…），取路径时还原。
_IMG_MD_RE = re.compile(
    r"!\[(?P<alt>[^\]]*)\]\(\s*(?:<(?P<angle>[^<>\n]*)>|(?P<bare>[^\s()<][^\s()]*))"
    r"(?:\s+(?:\"[^\"\n]*\"|'[^'\n]*'|\([^)\n]*\)))?\s*\)"
)
_FENCE_RE = re.compile(r"```.*?```", re.S)
_REMOTE_PREFIXES = ("http://", "https://", "data:", "file:")


def normalize_format(raw) -> tuple[str, str | None]:
    """格式取值归一。返回 (format, note)；note 非空=非法取值已按纯文本处理。

    大小写与首尾空白不敏感；缺省/空 → text。通道矩阵（语音不朗读、微信
    报错、飞书转 md）由各通道投影决定，不在本层。
    """
    v = str(raw or "").strip().lower()
    if not v:
        return FORMAT_TEXT, None
    if v in _KNOWN_FORMATS:
        return v, None
    return FORMAT_TEXT, f"format={raw} 无法识别，已按纯文本发送"


def compose_attachment_hint(atts: list[dict] | None) -> str:
    """附件提示行（模型感知投影）。

    与 submit_voice_channel_message 2026-11-06 起的逐字形态一致，收口到
    此供发送/求逆两侧共用——两侧不同步的求逆会吞正文或留尾巴。
    """
    lines: list[str] = []
    for a in atts or []:
        if not isinstance(a, dict) or not str(a.get("path") or "").strip():
            continue
        aid = str(a.get("attachment_id") or "").strip()
        tip = f"（attachment_id={aid}，调 sense_image 可查看）" if aid else ""
        lines.append(f"[附件·{'图片' if a.get('kind') == 'image' else '文件'}] "
                     f"{a.get('name') or Path(a['path']).name}{tip} → {a['path']}")
    return "\n".join(lines)


def strip_attachment_hint(text: str, atts: list[dict] | None) -> str:
    """提示行的确定性求逆：按结构化附件重新拼出行，正文以它结尾则剥掉。

    不匹配原样返回（绝不模糊正则）；调用方只在带结构化附件的行上调用
    （存量无附件行走原路径，FR-017 存量不变样）。
    """
    hint = compose_attachment_hint(atts)
    if not hint or not text:
        return text
    if text == hint:
        return ""
    suffix = "\n" + hint
    if text.endswith(suffix):
        return text[: -len(suffix)]
    return text


def attachment_views(atts: list[dict] | None, instance_id: str) -> list[dict]:
    """附件记录 → 附件视图（显示投影的附件部分，data-model §3）。

    url 三级解析：
    1. 已登记 attachment_id → 附件 raw 端点（FileResponse，支持 Range）；
       id 含 ``:``/``/``，URL 编码后进路径（quote safe=''）；
    2. 无 id 但路径在本实例 uploads/ 内 → uploads 只读回显端点；
    3. 其余 → ""（卡片不可点，显示「文件已不在本地」）。

    页面只消费 url，不按 path 拼地址（FR-032 范围守卫在后端）。
    """
    from infrastructure.config import get_project_root

    root = Path(str(get_project_root()))
    uploads_root = (root / "apps" / (instance_id or "") / "uploads").resolve()
    out: list[dict] = []
    for a in atts or []:
        if not isinstance(a, dict):
            continue
        aid = str(a.get("attachment_id") or "").strip()
        path = str(a.get("path") or "").strip()
        url = ""
        if aid:
            url = f"/api/app/attachments/{quote(aid, safe='')}/raw"
        elif path:
            try:
                p = Path(path).expanduser().resolve()
                p.relative_to(uploads_root)
                url = (f"/internal/voice/uploads?instance={quote(instance_id or '', safe='')}"
                       f"&p={quote(str(p), safe='')}")
            except Exception:
                url = ""
        out.append({
            "attachment_id": aid,
            "name": str(a.get("name") or (Path(path).name if path else "文件")),
            "kind": a.get("kind") if a.get("kind") in ("image", "video", "audio", "file") else "file",
            "size": int(a.get("size") or 0),
            "url": url,
            # 007 US2（T029）：markdown 内联本机图按 path 命中本条附件记录——
            # 页面只拿它做匹配，地址仍一律用 url（FR-032：不得按 path 拼地址）
            "path": path,
        })
    return out


def _iter_local_images(markdown: str):
    """→ (整处匹配, 还原后的路径)，只给本机图片：围栏代码块里的、外链的都不算。"""
    text = markdown or ""
    fenced = [m.span() for m in _FENCE_RE.finditer(text)]
    for m in _IMG_MD_RE.finditer(text):
        target = m.group("angle") if m.group("angle") is not None else m.group("bare")
        if not target or target.lower().startswith(_REMOTE_PREFIXES):
            continue
        if any(a <= m.start() < b for a, b in fenced):
            continue
        yield m, unquote(target)


def local_image_paths(markdown: str) -> list[str]:
    """Markdown 里的本机图片路径（发送侧登记为附件后以附件卡显示）。

    围栏代码块内不取（代码示例不是图片）；http(s)/data:/file: 不算本机
    路径（外链按纯文本走，FR-027 外链图片不内嵌）。路径带空格或括号时得写成
    尖括号包住的 `![说明](<C:/Users/me/a b.png>)`——裸串里出现空白就不算图片，
    这是 markdown 的规矩，页面用的解析器也不会把它当图片。
    """
    out: list[str] = []
    for _m, path in _iter_local_images(markdown):
        if path and path not in out:
            out.append(path)
    return out


def replace_local_image(markdown: str, path: str, make: Callable[[str], str]) -> str:
    """把 Markdown 里指向 ``path`` 的本机图片（整处 ``![说明](…)``）换成 ``make(说明)``。

    只换对得上的图片引用本身，别的一个字不动：围栏里的、别的路径的、外链的都不碰。
    """
    text = markdown or ""
    edits = [(m.span(), make(m.group("alt"))) for m, p in _iter_local_images(text) if p == path]
    for (start, end), new in reversed(edits):
        text = text[:start] + new + text[end:]
    return text
