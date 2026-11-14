"""图片直传判定与装载（2026-11-06 · ⑤图片直传）。

zhp 定稿：图片直传得看模型类型——有的模型支持识图（图文一起给），
有的不支持（走 sense_image 工具兜底）。本模块是"哪些图、哪些模型"
的唯一判定归属，agent._chat 咽喉调用；不散落到事件/调度器侧。

三态配置 model.vision_inline（app.yaml）：
  auto（默认）——按型号名单自动判定（下表）
  on          ——强制直传（用户确知模型支持）
  off         ——永不直传（纯 sense_image 兜底）

直传形态：OpenAI 兼容 image_url content-parts（data:image/...;base64），
GLM 实测接受（vision_tool.py 同款形态已在视觉端点验证）。
"""

from __future__ import annotations

import base64
import logging
import mimetypes
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# 每条消息直传图片的硬顶（条数/单文件字节）——base64 膨胀 ~1.33x，
# 超限的图不直传（prompt 提示行仍在，agent 可 sense_image 兜底）。
MAX_INLINE_IMAGES = 3
MAX_IMAGE_BYTES = 2 * 1024 * 1024

# 已知支持识图的型号（小写子串匹配）。fail-safe 方向：拿不准=不支持
# （sense_image 兜底永远可用，误判漏直传只是多一次工具调用）。
_VISION_NAME_MARKERS = (
    "glm-4v", "glm-4.5v", "glm-4.6v", "glm-5v",
    "glm-5.3-flash",     # zhp 实测：coding 端点带视觉
    "vision", "-vl",
    "gpt-4o", "gpt-5",
    "claude-3", "claude-4",
    "gemini",
    "doubao-vision", "doubao-seed-1",
    # DeepSeek vision（2026-11-14 调研：官方 vision guide——input_image 仅限
    # user/system/developer role，tool role 收不了图；"-vl" 已覆盖 deepseek-vl
    # 系列。V4.1-Flash=多模态 MoE，原生视觉理解、官方支持 text+image 输入
    # （zhp 实配后被漏：型号名不含下方任何旧子串，补 "v4.1-flash"）
    "deepseek-vl", "deepseek-flash", "v4.1-flash",
)

_ALLOWED_EXTS = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                 ".webp": "image/webp", ".gif": "image/gif"}


def _inline_mode(instance_id: str) -> str:
    try:
        import yaml

        from infrastructure.config import get_instance_config_path
        p = get_instance_config_path(instance_id)
        if not p or not Path(p).exists():
            return "auto"
        cfg = yaml.safe_load(Path(p).read_text(encoding="utf-8")) or {}
        raw = str(((cfg.get("model") or {}).get("vision_inline")) or "auto").strip().lower()
        return raw if raw in {"auto", "on", "off"} else "auto"
    except Exception:
        return "auto"


def supports_inline_vision(model: str) -> bool:
    m = (model or "").lower()
    return any(marker in m for marker in _VISION_NAME_MARKERS)


def should_inline(model: str, instance_id: str) -> bool:
    mode = _inline_mode(instance_id)
    if mode == "on":
        return True
    if mode == "off":
        return False
    return supports_inline_vision(model) or _declared_vision_capable(instance_id)


def _declared_vision_capable(instance_id: str) -> bool:
    """实例配置 model.vision_capable 显式声明（2026-11-14 zhp：判定第一层
    是前端配置，后端名单只是 auto 兜底）——配置清单勾「视觉」的型号随实例
    选型落此键；键存在且真值即 True，未配置走名单。"""
    try:
        import yaml

        from infrastructure.config import get_instance_config_path
        p = get_instance_config_path(instance_id)
        if not p or not Path(p).exists():
            return False
        cfg = yaml.safe_load(Path(p).read_text(encoding="utf-8")) or {}
        return bool((cfg.get("model") or {}).get("vision_capable"))
    except Exception:
        return False


def build_event_images_user_message(
    payload: dict[str, Any] | None, model: str, instance_id: str,
    label: str = "（本条消息附带的屏幕画面）",
) -> dict[str, Any] | None:
    """事件带本地图时构造临时 user 消息（wire 层注入，不落库）——视觉直达。

    图不走 tool 消息：DS/OpenAI 的 tool content 仅收 string，GLM 兼容层
    tool 带图有报错实案；user content parts 四家全支持（2026-11-14 调研）。
    模型不具备视觉 / 无本地图 / 图全部超限不可读 → None（调用方零注入，
    模型靠事件文本里的 hint 走 sense_image 老路）。"""
    atts = (payload or {}).get("attachments") or []
    images = [a for a in atts
              if isinstance(a, dict) and a.get("kind") == "image" and a.get("path")]
    if not images or not should_inline(model, instance_id):
        return None
    parts, hints = load_image_parts(images)
    if not parts:
        return None
    hint_text = ("\n" + "\n".join(hints)) if hints else ""
    return {"role": "user", "content": [
        {"type": "text", "text": label + hint_text}, *parts]}


def load_image_parts(att_images: list[dict[str, Any]]) -> tuple[list[dict[str, str]], list[str]]:
    """把事件携带的图片附件读成 image_url content-parts。

    att_images：[{path, name, kind}]（runtime_context 事件图片，path 为
    本地绝对路径；feishu:img_xxx 类远端 key 无本地文件 → 跳过留兜底）。

    Returns:
        (parts, skipped_hints)——parts 为 [{"type": "image_url", ...}]；
        skipped_hints 为追加进文本段的中文提示（过大/读不到/非图片）。
    """
    parts: list[dict[str, str]] = []
    hints: list[str] = []
    for a in (att_images or [])[:MAX_INLINE_IMAGES + 2]:
        if not isinstance(a, dict):
            continue
        p = Path(str(a.get("path") or "").strip())
        # 图片性判定：path 后缀优先，name 后缀兜底（feishu:img_xxx 这类远端
        # key 无后缀，但 name 是 xxx.png——要让它落到"无本地文件"提示，
        # agent 才知道走 feishu_download/sense_image 去拉）
        mime = ""
        for cand in (p.suffix.lower(),
                     Path(str(a.get("name") or "")).suffix.lower()):
            mime = _ALLOWED_EXTS.get(cand) or (mimetypes.types_map.get(cand) or "")
            if mime.startswith("image/"):
                break
        if not mime.startswith("image/"):
            continue
        if not p.is_absolute() or not p.is_file():
            # 远端 key（feishu:img_xxx）或文件已清理——不直传，sense_image 兜底
            hints.append(f"（图片 {a.get('name') or p.name} 无本地文件，未直传）")
            continue
        try:
            data = p.read_bytes()
        except Exception as exc:
            hints.append(f"（图片 {p.name} 读取失败：{exc}）")
            continue
        if len(data) > MAX_IMAGE_BYTES:
            hints.append(f"（图片 {p.name} 过大 {len(data) // 1024 // 1024}MB 未直传，"
                         "可调 sense_image 查看）")
            continue
        if len(parts) >= MAX_INLINE_IMAGES:
            hints.append(f"（图片 {p.name} 超出单条直传上限 {MAX_INLINE_IMAGES} 张，"
                         "可调 sense_image 逐张查看）")
            continue
        b64 = base64.b64encode(data).decode("ascii")
        parts.append({"type": "image_url",
                      "image_url": {"url": f"data:{mime};base64,{b64}"}})
    return parts, hints
