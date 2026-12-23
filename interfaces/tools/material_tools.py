"""材料工具·一次性 ASR 转录（2026-12-23 材料能力包，zhp 两点定调）。

1) 干净解耦：语音会话链（流式 ASR/TTS，perception_tools/voice_tools）是
   语音内部工具，不进业务 agent 工具面、一行不动；本模块只**新增**一个
   agent 可见的批式转录工具。
2) 非实时：transcribe_audio = 整文件一次性提交、等结果返回全文
   （provider 走 perception.file_asr 配置：glm/doubao/custom；批式 HTTP，
   绝不做流式回放）。底层能力在 infrastructure/filesystem/materials.py。

路径口径：与材料提示行词汇一致——传相对路径（如 ``需求附件/rec.mp3``），
在本实例 workspace 与各项目 ``shared/`` 下做候选解析（唯一命中即用；
多处命中返回候选清单请模型指明）；也接受白名单根内的绝对路径。
转写全文同时落 ``<原名>.transcript.md`` 旁车（材料目录可复用）。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict

from interfaces.tools.registry import registry

_SIDECAR = ".transcript.md"
_RETURN_TEXT_CAP = 30_000  # 工具返回文本上限；全文在旁车文件


def _json(data: Dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False)


def _allowed_roots(instance_id: str) -> list[Path]:
    """可读根白名单：本实例 workspace + 任意项目的 shared/（只读用途）。"""
    from infrastructure.config import get_project_root, get_workspace_dir

    roots = [get_workspace_dir(instance_id)]
    projects = get_project_root() / "projects"
    try:
        for pid in projects.iterdir():
            shared = pid / "shared"
            if shared.is_dir():
                roots.append(shared)
    except OSError:
        pass
    return roots


def _resolve_audio_path(raw: str, instance_id: str) -> tuple[Path | None, list[str]]:
    """解析音频路径：相对路径在候选根里唯一命中；绝对路径须落在白名单根内。

    返回 (命中文件 | None, 候选描述列表)——多处命中时 None+候选，交模型指明。
    """
    from infrastructure.config import get_project_root, get_workspace_dir

    rel = (raw or "").strip().strip("/")
    if not rel:
        return None, []
    roots = _allowed_roots(instance_id)
    if rel.startswith(("projects/", )) or raw.startswith(str(get_project_root())):
        # projects/<pid>/shared/... 形式按数据根解析后再验白名单
        cand = (get_project_root() / rel).resolve()
        return (cand if cand.is_file() else None), [str(cand)]

    hits: list[Path] = []
    notes: list[str] = []
    for root in roots:
        cand = (root / rel).resolve()
        notes.append(str(cand))
        if str(cand).startswith(str(root.resolve()) + "/") and cand.is_file():
            hits.append(cand)
    if len(hits) == 1:
        return hits[0], notes
    if len(hits) > 1:
        return None, [f"多处命中（请指明项目）：{', '.join(str(h) for h in hits)}"]
    return None, notes


async def _handle_transcribe_audio(args: Dict[str, Any], **_) -> str:
    import asyncio

    from infrastructure.config import get_app_instance_id
    from infrastructure.filesystem.materials import AUDIO_EXTS, transcribe_audio_file
    from infrastructure.perception.config import load_config

    instance_id = get_app_instance_id() or ""
    raw = str(args.get("path") or "").strip()
    if not raw:
        return _json({"ok": False, "reason": "必须传 path（材料提示行里的相对路径）"})
    target, notes = _resolve_audio_path(raw, instance_id)
    if target is None:
        if any("多处命中" in n for n in notes):
            return _json({"ok": False, "reason": notes[0]})
        return _json({"ok": False,
                      "reason": f"找不到音频文件 {raw}；试过这些位置：{'; '.join(notes)}"})
    if target.suffix.lower() not in AUDIO_EXTS:
        return _json({"ok": False,
                      "reason": f"不支持的音频格式 {target.suffix}（支持 {'/'.join(AUDIO_EXTS)}）"})

    config = load_config(instance_id)
    provider = (config.file_asr_provider or config.asr_provider or "glm").lower()
    try:
        text = await asyncio.to_thread(
            transcribe_audio_file, str(target),
            config=config, instance_id=instance_id)
    except Exception as exc:  # noqa: BLE001 — 转写失败给可解释错误，不炸会话
        return _json({"ok": False, "provider": provider,
                      "reason": f"转写失败：{exc}"})

    sidecar_rel = ""
    if args.get("save_sidecar", True):
        stem = target.name + _SIDECAR
        try:
            (target.parent / stem).write_text(
                f"# 《{target.name}》录音转写（provider={provider}）\n\n{text}",
                encoding="utf-8")
            sidecar_rel = str(target.parent / stem)
        except OSError:
            pass
    return _json({
        "ok": True,
        "provider": provider,
        "path": str(target),
        "chars": len(text),
        "text": text[:_RETURN_TEXT_CAP],
        "truncated": len(text) > _RETURN_TEXT_CAP,
        "sidecar": sidecar_rel or None,
    })


registry.register(
    name="transcribe_audio",
    toolset="senses",
    schema={
        "name": "transcribe_audio",
        "description": (
            "一次性转写一份音频材料（非实时：整文件提交云端识别，等结果返回全文）。"
            "适合客户访谈录音、会议记录等材料处理；与实时语音对话无关。"
            "path 用材料提示行里的相对路径（如 需求附件/interview.mp3）；"
            "转写全文同时落 <原名>.transcript.md 旁车。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "x-role": "source",  # 读源豁免（与 register_attachment 同范式）：工具内自解析白名单根
                    "description": "音频文件路径（相对路径在本 workspace 与各项目 shared/ 下解析）",
                },
                "save_sidecar": {
                    "type": "boolean",
                    "description": "是否写 .transcript.md 旁车（默认 true）",
                },
            },
            "required": ["path"],
        },
    },
    handler=_handle_transcribe_audio,
    is_async=True,  # 转录是分钟级阻塞活——异步 handler 走 run_async 不占 worker 事件环
    check_fn=lambda: True,
    emoji="🎙",
)
