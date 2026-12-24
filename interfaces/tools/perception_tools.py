"""感知观察工具（spec US2 / FR-014/FR-015）。

模型主动发起、同步执行、结果作为工具返回值回到思考流——不产生新事件
（spec FR-015）。内部复用 :mod:`infrastructure.perception` 流水线。

2026-12-23：sense_audio/sense_media 两个注册面摘除（90 天 0 调用），转
dl-sense audio / dl-sense media CLI——handler 保留在本文件供 CLI 直调。
（sense_screen 已废弃删除——2026-09-29；屏幕感知走快捷键触发的 daemon 链路。）
"""
from __future__ import annotations

import json
import logging
import shutil
import time
import wave
from pathlib import Path
from typing import Any, Dict

from infrastructure.config import get_app_instance_id
from interfaces.tools import registry
from infrastructure.perception import run_pipeline
from infrastructure.perception.config import load_config, media_dir
from infrastructure.perception.frames import encode_frame_images, encode_image_file
from infrastructure.perception.video import (
    DEFAULT_BATCH,
    DEFAULT_FRAME_BUDGET,
    VIDEO_SUFFIXES,
)
from infrastructure.perception.vision import call_vision

logger = logging.getLogger(__name__)


# ── 采集原语（可选依赖，缺失降级）─────────────────────────────────────────────


def _record_audio(dest_path: Path, *, seconds: float, sample_rate: int = 16000) -> bool:
    """录一段音频到 dest_path（wav），成功返回 True。需要 sounddevice。"""
    try:
        import sounddevice as sd  # type: ignore
    except ImportError:
        return False
    try:
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        frames = sd.rec(int(seconds * sample_rate), samplerate=sample_rate, channels=1, dtype="int16")
        sd.wait()
        with wave.open(str(dest_path), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(frames.tobytes())
        return True
    except Exception as exc:
        logger.warning("record audio failed: %s", exc)
        return False


# ── sense_audio ──────────────────────────────────────────────────────────────


def _handle_sense_audio(args: Dict[str, Any], **kwargs) -> str:
    """sense_audio —— 录一段麦克风音频，ASR 转写。"""
    iid = get_app_instance_id() or ""
    if not iid:
        return registry.tool_error("无法确定当前实例 ID（ContextVar 未设）")

    cfg = load_config(iid)
    seconds = float(args.get("seconds") or 5)
    seconds = max(1.0, min(seconds, float(cfg.max_capture_seconds)))

    ts = int(time.time())
    audio_path = media_dir(iid) / f"audio_{ts}.wav"
    if not _record_audio(audio_path, seconds=seconds):
        return registry.tool_error(
            "录音失败：缺少 sounddevice 依赖，或未授予麦克风权限。"
            "请 `pip install sounddevice` 并在系统设置中授权。"
        )

    # ASR（单段，seconds ≤ 30 通常够；超长由 transcribe_file 分段）
    from infrastructure.perception.asr import transcribe_file, split_audio_segments

    # 若超过单次上限，切成分段（这里整文件即一段 wav，transcribe_file 内部按 segment_paths 处理）
    duration = min(seconds, float(cfg.max_capture_seconds))
    segs = split_audio_segments(duration)
    # 简化：单文件直接传，ASR 内部若超时由服务端报错（30s 内安全）
    out = transcribe_file(audio_path, config=cfg, segment_paths=None)
    if not out.get("ok"):
        return registry.tool_error(f"ASR 转写失败: {out.get('error')}")
    text = out.get("text", "")
    return json.dumps({
        "ok": True,
        "transcript": text,
        "duration_seconds": seconds,
        "audio_path": str(audio_path),
        "segments_planned": len(segs),
    }, ensure_ascii=False)


# ── sense_media ──────────────────────────────────────────────────────────────


def _handle_sense_media(args: Dict[str, Any], **kwargs) -> str:
    """sense_media —— 回看已落盘的原始媒体文件（快捷键触发时留下的）。"""
    iid = get_app_instance_id() or ""
    media_path = (args.get("media_path") or "").strip()
    if not media_path:
        return registry.tool_error("必须传 media_path（感知事件 payload 里带的路径）")

    p = Path(media_path).expanduser()
    if not p.exists():
        return registry.tool_error(f"媒体文件不存在: {p}")

    question = (args.get("question") or "").strip() or "详细描述这个媒体的内容。"

    # 图片：直接走视觉
    if p.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}:
        cfg = load_config(iid)
        try:
            data_uri = encode_image_file(p, max_width=cfg.frame_max_width)
            vis = call_vision(
                image_data_uris=[data_uri],
                config=cfg,
                instance_id=iid,
                question_prompt=question + "\n直接用中文描述，不要输出 JSON。",
            )
            if vis.get("ok"):
                return vis.get("raw") or "(空)"
            return registry.tool_error(f"视觉模型失败: {vis.get('error')}")
        except Exception as exc:
            return registry.tool_error(f"处理失败: {exc}")

    # 音频：走 ASR
    if p.suffix.lower() in {".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg"}:
        cfg = load_config(iid)
        from infrastructure.perception.asr import transcribe_file

        out = transcribe_file(p, config=cfg, segment_paths=None)
        if out.get("ok"):
            return json.dumps({"ok": True, "transcript": out.get("text", "")}, ensure_ascii=False)
        return registry.tool_error(f"ASR 失败: {out.get('error')}")

    # 视频：探针 → 按预算抽帧 → 批量视觉（累积叙事）→ 音轨转写 → 时间线 sidecar
    if p.suffix.lower() in VIDEO_SUFFIXES:
        return _handle_video(iid, p, question)

    return registry.tool_error(f"不支持的媒体类型: {p.suffix}")


def _video_batch_prompt(*, index: int, total: int, start: float, end: float,
                        duration: float, prior: str, question: str) -> str:
    """视频分批视觉指令：只描述这一段、承接上一段、中文纯文本（不要求 JSON）。"""
    from infrastructure.perception.video import fmt_ts

    parts = [
        "我在逐段看一段视频（不是屏幕截图流），下面这批画面按时间顺序排列，"
        f"覆盖 {fmt_ts(start)}–{fmt_ts(end)}（全片 {fmt_ts(duration)}，第 {index}/{total} 批）。",
    ]
    if prior:
        parts.append("上一段我看到的是：\n" + prior[-1200:])
    if question.strip():
        parts.append("我关心的是：" + question.strip())
    parts.append(
        "请只用中文纯文本（不要 JSON、不要 markdown 标题）写这一段发生了什么："
        "场景与人物/物体、动作与变化、画面上的关键文字（字幕/标题/表格数值，逐字照抄）、"
        "以及这一段相对上一段有没有转折。看不出就写看不出，不要编。150 字以内。"
    )
    return "\n\n".join(parts)


def _handle_video(iid: str, p: Path, question: str) -> str:
    """视频理解（zhp 2026-12-24：单独一个 sense 去做）。

    口径（业界同法）：不整段塞模型。按**帧预算**反推 fps 抽稀疏帧，每批 8 帧
    调一次视觉并在下一批带上一批的叙事（累积上下文），音轨单独转写后与画面
    在时间线上对齐，落一份 markdown sidecar；返回摘要 + sidecar 路径。
    """
    from infrastructure.perception import video as vmod

    ff = shutil.which("ffmpeg")
    if not ff:
        return registry.tool_error(
            "视频理解需要 ffmpeg（本机未找到）。音频文件仍可直接用 ASR 转写。")

    cfg = load_config(iid)
    probe = vmod.probe_video(ff, p)
    if not probe["ok"]:
        return registry.tool_error(f"读不出视频（时长/流信息缺失）：{probe.get('error')}")

    fps, stamps = vmod.plan_frame_timestamps(probe["duration"], budget=DEFAULT_FRAME_BUDGET)
    # 抽帧/转码都落在实例媒体目录下，按文件名+时间戳建独立工作区（便于事后复查）
    work = media_dir(iid) / f"{p.stem[:40]}_{int(time.time())}"
    frames = vmod.extract_frames(ff, p, stamps, work, max_width=cfg.frame_max_width)
    if not frames:
        return registry.tool_error(
            f"抽帧失败（时长 {probe['duration']:.1f}s / fps {fps}）：ffmpeg 无输出，"
            "文件可能损坏或编码不支持。")

    audio_path = work / "audio.wav"
    has_audio = bool(probe.get("has_audio")) and vmod.extract_audio(ff, p, audio_path)

    batches: list[dict[str, Any]] = []
    narrative_so_far = ""
    for bi in range(0, len(frames), DEFAULT_BATCH):
        group = frames[bi:bi + DEFAULT_BATCH]
        uris = encode_frame_images([f["path"] for f in group], max_width=cfg.frame_max_width)
        prompt = _video_batch_prompt(
            index=bi // DEFAULT_BATCH + 1,
            total=(len(frames) + DEFAULT_BATCH - 1) // DEFAULT_BATCH,
            start=group[0]["ts"],
            end=group[-1]["ts"] + 1.0 / fps,
            duration=probe["duration"],
            prior=narrative_so_far,
            question=question,
        )
        res = call_vision(image_data_uris=uris, config=cfg, instance_id=iid,
                          question_prompt=prompt, timeout=180.0)
        text = (res.get("raw") or "").strip() if res.get("ok") else ""
        batches.append({
            "start": group[0]["ts"],
            "end": group[-1]["ts"] + 1.0 / fps,
            "timestamps": [f["ts"] for f in group],
            "narrative": text,
            "error": "" if res.get("ok") else str(res.get("error") or "视觉调用失败"),
        })
        if text:
            narrative_so_far = text

    transcript, terr = "", ""
    if has_audio:
        from infrastructure.filesystem.materials import transcribe_audio_file
        try:
            transcript = transcribe_audio_file(audio_path, config=cfg, instance_id=iid)
        except Exception as exc:  # noqa: BLE001 — 转写失败不毁整份 sidecar
            terr = f"{type(exc).__name__}: {exc}"

    sidecar = work / "视频理解.md"
    sidecar.write_text(vmod.build_timeline_markdown(
        source=p, probe=probe, fps=fps, frames=frames, batches=batches,
        transcript=transcript, transcript_error=terr,
    ), encoding="utf-8")

    overall = "\n\n".join(b["narrative"] for b in batches if b["narrative"]).strip()
    return json.dumps({
        "ok": True,
        "duration": round(probe["duration"], 1),
        "resolution": f"{probe['width']}x{probe['height']}",
        "fps": fps,
        "frames": len(frames),
        "batches": len(batches),
        "transcript_chars": len(transcript),
        "audio": bool(transcript),
        "sidecar": str(sidecar),
        "narrative": overall or "(视觉模型未返回内容，见 sidecar)",
    }, ensure_ascii=False)


# ── 注册面（已摘）─────────────────────────────────────────────────────────────
# sense_audio/sense_media 曾在此注册常驻（2026-12-23 转 dl-sense CLI 摘除，
# handler 在上，dl-sense 直调；恢复 = git 找回本段注册块）。
