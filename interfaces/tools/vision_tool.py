"""Vision tool — sense_image + register_attachment。

设计：vision 作为独立工具，主模型（文本）不感知多模态。
  - sense_image(attachment_id, question): 拉 attachment 字节 → base64 → 调 vision 模型 → 返回中文描述
  - register_attachment(path, description?): 把本地图片登记为 attachment，便于 sense_image 查看

视觉后端由 infrastructure/ai/vision_backend.py 统一解析（2026-12-24 zhp：
「基于沿用的主力模型是啥来决定」——主力带视觉就整套跟主力，不再三个槽位
各解各的；主力不带视觉才用视觉卡，卡没配齐报人话不裸 404）。
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import shutil
import time
from pathlib import Path
from typing import Any, Dict

import httpx

from interfaces.tools import registry
from infrastructure.config import get_app_instance_id

logger = logging.getLogger(__name__)


# ── vision 模型配置读取（统一走 vision_backend 解析器）────────────────────────


def _resolve_backend():
    """当前实例的视觉后端（VisionBackend；ok=False 时 message 是人话原因）。"""
    from infrastructure.ai.vision_backend import resolve_vision_backend

    return resolve_vision_backend(get_app_instance_id())


# ── MIME 探测 ─────────────────────────────────────────────────────────────────


def _probe_mime(path: Path) -> str:
    """探测文件 MIME 类型（用 +++imghdr+++ 或 mimetypes）。"""
    try:
        import imghdr
        kind = imghdr.what(str(path))
        if kind:
            return f"image/{kind}"
    except Exception:
        pass
    # fallback: mimetypes
    import mimetypes
    mt, _ = mimetypes.guess_type(str(path))
    return mt or "application/octet-stream"


# ── vision LLM 调用 ───────────────────────────────────────────────────────────


def _call_vision_llm(
    backend, data_uri: str, question: str, *, timeout: float = 120.0,
) -> str:
    """调视觉模型（VisionBackend 整套：模型名+端点+Key 同源），OpenAI 兼容协议。

    Args:
        backend: vision_backend.VisionBackend（ok=True 的解析结果）
        data_uri: `data:image/jpeg;base64,/9j/...`
        question: 用户提问

    Returns:
        vision 模型的中文描述（str）。
    """
    payload = {
        "model": backend.model,
        "messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": data_uri}},
            {"type": "text", "text": question},
        ]}],
        "max_tokens": 800,
    }
    if not backend.api_key:
        raise RuntimeError("视觉后端没有 Key（vision_backend 解析结果不完整）")

    r = httpx.post(
        f"{backend.base_url}/chat/completions",
        json=payload,
        headers={
            "Authorization": f"Bearer {backend.api_key}",
            "Content-Type": "application/json",
        },
        timeout=timeout,
    )
    r.raise_for_status()
    data = r.json()
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError(f"vision 调用无 choices 响应: {data}")
    return choices[0].get("message", {}).get("content", "").strip()


# ── sense_image handler ───────────────────────────────────────────────────────


def _shrink_image(img_bytes: bytes, mime: str, max_side: int = 1280) -> tuple:
    """长边超限时等比缩小并转 JPEG——newapi 转发上游 vision 对大图读超时率
    高（2026-11-06 生产实锤：190KB 大图与 22KB 小图都超时，主因是端点慢，
    缩图降低单次请求耗时）。PIL 不可用或缩图失败一律原样返回。"""
    try:
        import io

        from PIL import Image

        im = Image.open(io.BytesIO(img_bytes))
        w, h = im.size
        if max(w, h) <= max_side:
            return img_bytes, mime
        ratio = max_side / float(max(w, h))
        im = im.resize((max(1, int(w * ratio)), max(1, int(h * ratio))))
        buf = io.BytesIO()
        im.convert("RGB").save(buf, format="JPEG", quality=85)
        shrunk = buf.getvalue()
        if len(shrunk) < len(img_bytes):
            return shrunk, "image/jpeg"
        return img_bytes, mime
    except Exception:
        return img_bytes, mime


def _handle_sense_image(args: Dict[str, Any], **kwargs) -> str:
    """sense_image —— 查看附件图片并提问，返回视觉模型中文描述。"""
    att_id = (args.get("attachment_id") or "").strip()
    if not att_id:
        return registry.tool_error("必须传 attachment_id（如 feishu:img_v3_xxx）")
    # 双前缀双向兼容（2026-11-10 044/今日实测复盘）：DB 存量是 local:local:xxx
    # （登记层曾重复拼前缀），11-06 的无条件归一反而把模型原样传回的正确 ID
    # 改坏。现在先原样查，miss 再试归一单前缀、再加前缀变体——三种形态都命中
    question = (args.get("question") or "").strip() or "详细描述这张图片的内容"

    # 1. 查 attachment
    from infrastructure.persistence.instance.attachments import get_attachment
    att = get_attachment(att_id)
    if not att:
        norm = re.sub(r"^(local:)+", "local:", att_id)
        for variant in (norm, f"local:{norm}") if norm != att_id else (f"local:{att_id}",):
            if variant and variant != att_id:
                att = get_attachment(variant)
                if att:
                    break
    if not att:
        # 实话实说（2026-12-24 附件回收上线）：本机产生的画面有保留期，过期的
        # 已经被清掉——不再是「附件不会过期」。
        from infrastructure.scheduler.attachment_gc import retention_days

        return registry.tool_error(
            f"附件 {att_id} 不存在——要么 ID 传错/从未登记成功，要么是本机产生的图片"
            f"已过保留期被清理（本机截图/登记的图保留 {retention_days()} 天；"
            f"人发来的图片不会清理）。请确认 register_attachment 的返回，"
            f"或重新截图/登记后再 sense_image。")

    # 2. 仅 image mime 才走 vision
    if not att.mime.startswith("image/"):
        return registry.tool_error(
            f"该附件是 {att.mime}（{att.kind}），sense_image 仅支持图片。"
            f"音频/文件请用其它方式处理（如 OCR / transcript）。"
        )

    # 3. 读 bytes → base64 data URI
    try:
        p = Path(att.local_path)
        if not p.is_file():
            return registry.tool_error(f"附件文件不存在（可能已清掉）: {att.local_path}")
        img_bytes = p.read_bytes()
    except Exception as exc:
        return registry.tool_error(f"读取附件失败: {exc}")

    # 大小限制：GLM 单图 ≤ 10MB（data URI 会 ≈ 1.33x 原始）
    if len(img_bytes) > 10 * 1024 * 1024:
        return registry.tool_error(
            f"图片太大（{len(img_bytes) // 1024 // 1024}MB），超过 GLM vision 上限 10MB。"
            f"可考虑先压缩或裁剪后用 register_attachment 再 sense_image。"
        )
    data_uri = f"data:{att.mime};base64,{base64.b64encode(img_bytes).decode()}"

    # 3.5 长边 >1280 先缩——降低单次请求耗时，减少网关读超时
    eff_bytes, eff_mime = _shrink_image(img_bytes, att.mime)
    if eff_bytes is not img_bytes:
        data_uri = f"data:{eff_mime};base64,{base64.b64encode(eff_bytes).decode()}"

    # 4. 解析视觉后端（2026-12-24 起统一走 vision_backend：主力带视觉整套跟
    # 主力；没配齐报人话，不发起注定 404 的请求）再调模型（失败自动重试一次：
    # newapi 转发上游偶发排队，22KB 小图也会读超时；间隔重试常直接过）
    backend = _resolve_backend()
    if not backend.ok:
        return registry.tool_error(f"视觉后端没配好，图片暂时看不了：{backend.message}")
    last_exc: Exception | None = None
    for attempt in (1, 2):
        try:
            return _call_vision_llm(backend, data_uri, question)
        except Exception as exc:
            last_exc = exc
            if attempt == 1:
                time.sleep(2)
    return registry.tool_error(
        f"vision 调用失败（model={backend.model}, size={len(img_bytes)}B，已自动重试 1 次仍失败）: {last_exc}"
        f"。端点慢/排队所致，建议：改用更小的局部截图，或稍后再试；同一问题重试 2 次即止，记录卡点换思路。"
    )


# ── register_attachment handler ───────────────────────────────────────────────


def _handle_register_attachment(args: Dict[str, Any], **kwargs) -> str:
    """register_attachment —— 把本地图片文件登记为附件。

    模型经常用 terminal / execute_code 下载或 matplotlib / pyecharts 生成图，
    登记到 attachment registry 才能用 sense_image 查看。
    """
    path_str = (args.get("path") or "").strip()
    if not path_str:
        return registry.tool_error("必须传 path（本地图片绝对路径）")
    p = Path(path_str).expanduser()
    if not p.is_file():
        return registry.tool_error(f"文件不存在: {p}")

    description = (args.get("description") or "").strip()

    iid = get_app_instance_id() or ""
    if not iid:
        return registry.tool_error("无法确定当前实例 ID（ContextVar 未设）")

    # 读 bytes + 探测 mime
    try:
        data = p.read_bytes()
    except Exception as exc:
        return registry.tool_error(f"读取文件失败: {exc}")
    mime = _probe_mime(p)
    sha = hashlib.sha256(data).hexdigest()

    # 落盘到 attachments/ 目录（按 sha256 去重——同图可以多 source_key 复用同一文件）
    from infrastructure.persistence.instance.attachments import (
        attachments_dir, ext_from_mime, register_attachment,
    )
    ext = ext_from_mime(mime)
    dest = attachments_dir(iid) / f"{sha[:16]}.{ext}"
    if not dest.exists() and str(p.resolve()) != str(dest.resolve()):
        try:
            shutil.copy2(p, dest)
        except Exception as exc:
            return registry.tool_error(f"复制到附件目录失败: {exc}")

    # register（source_key = local:{sha[:12]} 避免不同路径但同图冲突）
    source_key = sha[:12]  # 不带 local: 前缀——attachments 层会拼 f"{source}:{source_key}"，
    # 重复拼曾产出 local:local:xxx 双前缀 id（2026-11-10 044/今日实测：登记返回
    # 双前缀、模型原样传回后命中不了单前缀查询）
    att = register_attachment(
        instance_id=iid, source="local", source_key=source_key,
        mime=mime, local_path=str(dest), size_bytes=len(data), sha256=sha,
    )

    note_extra = f"（{description}）" if description else ""
    return json.dumps({
        "ok": True,
        "attachment_id": att.attachment_id,
        "mime": mime,
        "size_bytes": len(data),
        "note": f"附件已登记{note_extra}。调 sense_image(attachment_id=\"{att.attachment_id}\") "
                f"可让 vision 模型查看并生成描述。",
    }, ensure_ascii=False)


# ── registry 注册 ─────────────────────────────────────────────────────────────


registry.register(
    name="sense_image",
    toolset="actions",
    schema={
        "name": "sense_image",
        "description": (
            "查看一张图片附件并提问，返回视觉模型（如 glm-4.6v）生成的中文描述。\n"
            "\n"
            "什么时候调：\n"
            "  - wake prompt / chat_stream / 新消息里出现 `[图片 xxx]` 时——不要凭 ID 猜图内容，主动调取。\n"
            "  - 自己用 matplotlib 等生成了图，调 register_attachment 登记后用本工具查看效果。\n"
            "\n"
            "参数建议：\n"
            "  - 默认 question=\"详细描述这张图片的内容\"——拿到基础描述\n"
            "  - 若我想看具体细节（图里的数字、代码截图、走势对比），question 改成精确的提问\n"
            "  - 一次调用 return ≤ 800 token，复杂图表可拆多次方问不同部分"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "attachment_id": {
                    "type": "string",
                    "description": "附件 ID，形如 feishu:img_v3_xxx 或 local:abc12345",
                },
                "question": {
                    "type": "string",
                    "description": "向视觉模型提的问题。空时默认「详细描述这张图片」。"
                                   "例：「图里出现的数字」「这张截图里的报错信息」「这张走势图的趋势如何」",
                    "default": "",
                },
            },
            "required": ["attachment_id"],
        },
    },
    handler=_handle_sense_image,
    check_fn=lambda: True,
    emoji="👁️",
)


registry.register(
    name="register_attachment",
    toolset="actions",
    schema={
        "name": "register_attachment",
        "description": (
            "把本地图片文件登记为附件（attachment_id），以便用 sense_image 查看。\n"
            "\n"
            "场景：\n"
            "  - 用 matplotlib / pyecharts 等生成了图，想用 vision 模型描述给上下文\n"
            "  - 用 terminal 下载了一张图（apps/<id>/workspace/...），想看内容\n"
            "  - 截图 or 本地图片想快速拿到 vision 描述\n"
            "\n"
            "注意：路径必须是**绝对路径**且**当前实例可读**。"
            "建议优先放在 apps/<id>/workspace/ 下（terminal / execute_code 默认 cwd）。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "本地图片绝对路径（apps/<id>/workspace/...）",
                    # 参数语义声明（2026-12-08 守卫消费）：path=读取源（真正落盘
                    # 在引擎内部 attachments/ 按 sha 去重）——loose 档路径守卫
                    # 跳过读源参数，不再弹「工作区外写入」授权卡。
                    "x-role": "source",
                },
                "description": {
                    "type": "string",
                    "description": "可选：备注（如「7/14 候选池走势图」）。仅存档，不影响处理。",
                    "default": "",
                },
            },
            "required": ["path"],
        },
    },
    handler=_handle_register_attachment,
    check_fn=lambda: True,
    emoji="📎",
)
