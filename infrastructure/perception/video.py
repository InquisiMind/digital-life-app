"""视频理解：探针 → 按预算抽帧 → 批量视觉 → 音轨转写 → 时间线 sidecar。

2026-12-24 zhp「视频解析单独一个 agent、单独的 sense media 去做」。业界做法
也是同一套：**不把视频整段塞给模型**，而是按时间轴抽稀疏帧（每帧当静态图看）
+ 音轨单独转写，两路在时间线上对齐后交给文本模型写叙事。

抽帧预算（zhp 问「抽帧率怎样比较合理」）：
  - 固定 fps 是错的口径——2fps 看 10 分钟视频要 1200 帧，而 10 秒视频只给 20 帧。
  - 按**帧预算**反推间隔才对：``step = max(1/2fps, duration/budget)``。预算 40 帧
    ≈ 一次视频理解能接受的上限（8 帧/次 × 5 次视觉调用）；短片段自动到 2fps
    （细节足够），长片段按 duration/budget 均摊。**注意不能给 fps 设下限**：
    clamp 到 0.1fps 会让 30 分钟的片子 40 帧只铺满前 6.5 分钟（帧覆盖被截断）；
    预算优先、铺满全片才对（30 分钟 ≈ 每 45 秒一帧）。
  - 帧是"看结构变化"用的，字幕/台词这类细节靠音轨转写补——两路互补，
    所以帧不必密。

本模块只做纯逻辑 + ffmpeg 调用，不碰视觉/ASR 客户端（由调用方注入），
方便单测与在生产无 ffprobe 的静态 ffmpeg 上跑（时长/分辨率都从 banner 解析）。
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

try:                                    # 产品仓有 Windows 适配层，框架仓没有
    from infrastructure.platform_compat import hidden_console_kwargs
except Exception:                       # noqa: BLE001
    def hidden_console_kwargs() -> dict[str, Any]:
        return {}

VIDEO_SUFFIXES = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm"}

# 一次视频理解的帧预算（≈5 次视觉调用 × 8 帧）；zhp 2026-12-24 定口径
DEFAULT_FRAME_BUDGET = 40
DEFAULT_BATCH = 8
FPS_MAX = 2.0


def plan_fps(duration_seconds: float, *, budget: int = DEFAULT_FRAME_BUDGET) -> float:
    """按帧预算反推抽帧率（纯函数）。

    短片段封顶 2fps（再密没有信息增益，只烧 token）；长片段按 duration/budget
    均摊，**不设下限**——预算优先，保证 40 帧铺满全片而不是只覆盖开头。

    >>> plan_fps(10.0)
    2.0
    >>> plan_fps(120.0)
    0.333
    >>> round(plan_fps(1800.0), 4)
    0.0222
    """
    if duration_seconds <= 0 or budget <= 0:
        return FPS_MAX
    return round(min(FPS_MAX, budget / duration_seconds), 3)


def plan_frame_timestamps(
    duration_seconds: float,
    *,
    budget: int = DEFAULT_FRAME_BUDGET,
) -> tuple[float, list[float]]:
    """返回 (fps, 时间戳列表)。时间戳从半帧起、等间隔、不超预算。"""
    fps = plan_fps(duration_seconds, budget=budget)
    if duration_seconds <= 0:
        return fps, []
    step = 1.0 / fps
    stamps: list[float] = []
    t = step / 2.0
    while t < duration_seconds and len(stamps) < budget:
        stamps.append(round(t, 3))
        t += step
    return fps, stamps


def probe_video(ff: str, path: str | Path) -> dict[str, Any]:
    """用 `ffmpeg -i` banner 读时长/分辨率/有无音轨（生产无 ffprobe）。

    返回 ``{"ok", "duration", "width", "height", "has_audio", "error"}``；
    读不出时长（损坏/不支持）时 ok=False，调用方按"读不出"处理。
    """
    try:
        proc = subprocess.run([ff, "-i", str(path)], capture_output=True, timeout=30,
                              **hidden_console_kwargs())
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "duration": 0.0, "width": 0, "height": 0,
                "has_audio": False, "error": f"{type(exc).__name__}: {exc}"}
    text = proc.stderr.decode("utf-8", "replace")
    dur = 0.0
    m = re.search(r"Duration:\s*(\d+):(\d{2}):(\d{2}(?:\.\d+)?)", text)
    if m:
        dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    w = h = 0
    mv = re.search(r"Video:.*?(\d{2,5})x(\d{2,5})", text)
    if mv:
        w, h = int(mv.group(1)), int(mv.group(2))
    has_audio = "Audio:" in text
    if dur <= 0:
        return {"ok": False, "duration": 0.0, "width": w, "height": h,
                "has_audio": has_audio,
                "error": (text.strip().splitlines()[-1] if text.strip() else "无视频流")[:200]}
    return {"ok": True, "duration": dur, "width": w, "height": h,
            "has_audio": has_audio, "error": ""}


def extract_frames(
    ff: str,
    path: str | Path,
    timestamps: list[float],
    out_dir: Path,
    *,
    max_width: int = 1280,
) -> list[dict[str, Any]]:
    """按时间戳抽帧（fast seek），返回 ``[{"ts", "path"}]``（抽失败的跳过）。

    先缩放再抽（-vf scale）以省 CPU：视觉模型本来也会降采样。
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    scale = f"scale='min({int(max_width)},iw)':-2"
    frames: list[dict[str, Any]] = []
    for i, ts in enumerate(timestamps):
        dest = out_dir / f"f_{i:03d}.jpg"
        try:
            subprocess.run(
                [ff, "-y", "-ss", f"{ts:.3f}", "-i", str(path),
                 "-frames:v", "1", "-vf", scale, "-q:v", "3", str(dest)],
                capture_output=True, timeout=60, **hidden_console_kwargs())
        except Exception:  # noqa: BLE001
            continue
        if dest.exists() and dest.stat().st_size > 0:
            frames.append({"ts": ts, "path": dest})
    return frames


def extract_audio(ff: str, path: str | Path, dest: Path) -> bool:
    """抽音轨为 16k 单声道 wav（ASR 链路统一吃这个）；无音轨/失败返回 False。"""
    try:
        subprocess.run(
            [ff, "-y", "-i", str(path), "-vn", "-ac", "1", "-ar", "16000", str(dest)],
            capture_output=True, timeout=600, **hidden_console_kwargs())
    except Exception:  # noqa: BLE001
        return False
    return dest.exists() and dest.stat().st_size > 44


def fmt_ts(seconds: float) -> str:
    """秒 → ``mm:ss``（sidecar 里给人看的时间戳）。"""
    s = max(0, int(round(seconds)))
    return f"{s // 60:02d}:{s % 60:02d}"


def build_timeline_markdown(
    *,
    source: str | Path,
    probe: dict[str, Any],
    fps: float,
    frames: list[dict[str, Any]],
    batches: list[dict[str, Any]],
    transcript: str = "",
    transcript_error: str = "",
) -> str:
    """把两路结果拼成一份时间线 sidecar（markdown，人可读、下游可引用）。"""
    lines: list[str] = [
        f"# 视频理解：{Path(source).name}",
        "",
        f"- 时长：{fmt_ts(probe.get('duration') or 0)}（{float(probe.get('duration') or 0):.1f}s）",
        f"- 分辨率：{probe.get('width') or '?'}×{probe.get('height') or '?'}",
        f"- 抽帧：{len(frames)} 帧 @ {fps} fps（预算 40 帧反推）",
        f"- 音轨：{'有' if probe.get('has_audio') else '无'}",
        "",
        "## 画面时间线",
        "",
    ]
    for b in batches:
        head = f"### {fmt_ts(b['start'])}–{fmt_ts(b['end'])}（{len(b['timestamps'])} 帧）"
        lines.append(head)
        lines.append("")
        text = (b.get("narrative") or "").strip()
        if text:
            lines.extend(text.splitlines())
        else:
            lines.append(f"（这一段视觉调用失败：{b.get('error') or '未知原因'}）")
        lines.append("")
    lines.append("## 音轨转写")
    lines.append("")
    if transcript.strip():
        lines.extend(transcript.strip().splitlines())
    elif transcript_error:
        lines.append(f"（转写失败：{transcript_error}）")
    else:
        lines.append("（无音轨或无语音内容）")
    lines.append("")
    return "\n".join(lines)
