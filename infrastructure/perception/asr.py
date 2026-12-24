"""ASR 语音转写（glm-asr-2512，spec FR-005）。

官方约束（调研确认）：
  - endpoint: ``POST {base_url}/audio/transcriptions``
  - 单次 ≤ 30s、≤ 25MB；格式 wav/mp3
  - 支持 ``prompt``（上文，长音频分段时保持连贯）、``hotwords``（领域热词）

本模块负责：
  - 把一段音频文件按 30s 分段
  - 逐段调 ASR，把上一段结果作为下一段的 ``prompt``
  - 拼接成完整转写文本

分段调度是纯函数（:func:`split_audio_segments`），可独立单测；
真实切分音频文件需要 ffmpeg，daemon 层负责切，这里只规划时间戳。
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import httpx

from infrastructure.perception.config import ASR_SEGMENT_SECONDS, PerceptionConfig

logger = logging.getLogger(__name__)


def split_audio_segments(duration_seconds: float, *, segment_seconds: float = ASR_SEGMENT_SECONDS) -> list[tuple[float, float]]:
    """把音频时长切成 [(start, end), ...] 分段，每段 ≤ segment_seconds。

    纯函数，可独立单测。最后一段可能短于 segment_seconds。

    >>> split_audio_segments(75.0)
    [(0.0, 30.0), (30.0, 60.0), (60.0, 75.0)]
    """
    if duration_seconds <= 0 or segment_seconds <= 0:
        return []
    segs: list[tuple[float, float]] = []
    t = 0.0
    while t < duration_seconds:
        end = min(t + segment_seconds, duration_seconds)
        segs.append((round(t, 3), round(end, 3)))
        t = end
    return segs


def _ffmpeg_duration(ff: str, path: str | Path) -> float:
    """没有 ffprobe 时解析 `ffmpeg -i` banner 里的 Duration 行。

    生产只有 ffmpeg 静态包（无 ffprobe，2026-12-24 实查），只认 ffprobe 会让
    「按真实时长切段 / 按真实时长做抽帧预算」的逻辑静默退化成单段或 0。
    """
    import re
    import subprocess

    from infrastructure.platform_compat import hidden_console_kwargs

    try:
        proc = subprocess.run([ff, "-i", str(path)], capture_output=True, timeout=20,
                              **hidden_console_kwargs())
    except Exception as exc:  # noqa: BLE001
        logger.debug("ffmpeg banner probe failed: %s", exc)
        return 0.0
    text = proc.stderr.decode("utf-8", "replace")
    m = re.search(r"Duration:\s*(\d+):(\d{2}):(\d{2}(?:\.\d+)?)", text)
    if not m:
        return 0.0
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))


def probe_audio_duration(path: str | Path) -> float:
    """探测音频/视频时长（秒）。ffprobe 优先，没有就解析 ffmpeg banner；失败返回 0。"""
    import shutil
    import subprocess

    from infrastructure.platform_compat import hidden_console_kwargs

    probe = shutil.which("ffprobe")
    if probe:
        try:
            cmd = [
                probe, "-v", "error", "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1", str(path),
            ]
            out = subprocess.check_output(
                cmd, stderr=subprocess.DEVNULL, timeout=15, **hidden_console_kwargs()).decode().strip()
            if out:
                return float(out)
        except Exception as exc:  # noqa: BLE001
            logger.debug("probe duration via ffprobe failed: %s", exc)
    ff = shutil.which("ffmpeg")
    return _ffmpeg_duration(ff, path) if ff else 0.0


def _transcribe_segment(
    audio_bytes: bytes,
    *,
    filename: str,
    config: PerceptionConfig,
    prompt: str = "",
) -> str:
    """调一次 ASR endpoint，返回该段文本。失败抛异常（调用方捕获）。

    ``config.asr_provider`` → ``glm``（默认）：智谱 glm-asr-2512，HTTP API。
    """
    return _transcribe_segment_glm(audio_bytes, filename=filename, config=config, prompt=prompt)


def _transcribe_segment_glm(
    audio_bytes: bytes,
    *,
    filename: str,
    config: PerceptionConfig,
    prompt: str = "",
) -> str:
    """智谱 GLM ASR 转写（HTTP API，OpenAI Whisper 兼容）。"""
    url = f"{config.base_url}/audio/transcriptions"
    data: dict[str, str] = {
        "model": config.asr_model,
        "stream": "false",
    }
    if prompt:
        data["prompt"] = prompt
    if config.asr_hotwords:
        # hotwords 是 JSON 数组字符串
        import json as _json

        data["hotwords"] = _json.dumps(list(config.asr_hotwords), ensure_ascii=False)

    files = {"file": (filename, audio_bytes, "audio/wav")}
    headers = {"Authorization": f"Bearer {config.api_key}"}
    with httpx.Client(timeout=120.0) as client:
        r = client.post(url, data=data, files=files, headers=headers)
        r.raise_for_status()
        data_resp = r.json()
    # 智谱 ASR 返回 {"text": "..."}（OpenAI Whisper 兼容）
    return (data_resp.get("text") or "").strip()


def transcribe_segment(
    audio_bytes: bytes, *, filename: str, config: PerceptionConfig, prompt: str = "",
) -> str:
    """公开单段转写（live 增量转写路径用）。失败抛异常（调用方捕获）。"""
    return _transcribe_segment(audio_bytes, filename=filename, config=config, prompt=prompt)


def _transcribe_segment_doubao(
    audio_bytes: bytes, *, filename: str, config: PerceptionConfig,
    instance_id: str | None = None,
) -> str:
    """火山豆包·非流式整段识别（sauc ``bigmodel_nostream`` 变体）。

    2026-12-23 zhp 定调：工具化场景一次性提交全量音频、等整段结果返回，
    不做逐句实时回传。与流式语音链共用同一把 perception.doubao 单钥匙、
    同一 Seed-ASR 2.0 资源与帧协议，只是端点换 nostream（>15s 或收末帧后
    才回一次全量结果，准确率优先；audio 经 materials 层转 16k 单声道）。
    失败抛 RuntimeError。
    """
    import io
    import time as _time
    import wave as _wave

    import websocket as _wslib

    from infrastructure.perception.volc_sauc import (
        FRAME_SIZE,
        RESOURCE_ID,
        _HDR_AUDIO,
        _HDR_AUDIO_LAST,
        _HDR_FULL_CLIENT,
        full_request,
        make_frame,
        parse_response,
    )
    from infrastructure.perception.voice_output import _doubao_tts3_key

    api_key = _doubao_tts3_key(instance_id)
    if not api_key:
        raise RuntimeError("豆包凭据未配置（config/local.yaml perception.doubao.api_key）")
    try:
        with _wave.open(io.BytesIO(audio_bytes)) as w:
            frames = w.readframes(w.getnframes())
    except Exception:  # noqa: BLE001 — 裸 PCM 兜底
        frames = audio_bytes

    endpoint = "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_nostream"
    try:
        ws = _wslib.create_connection(endpoint, timeout=10, header={
            "X-Api-Key": api_key,
            "X-Api-Resource-Id": RESOURCE_ID,
        })
        ws.settimeout(30.0)
    except Exception as exc:
        raise RuntimeError(f"豆包非流式连接失败: {exc}") from exc

    def _read(max_wait: float):
        ws.settimeout(max_wait)
        while True:
            msg = ws.recv()
            if msg:
                return parse_response(msg if isinstance(msg, bytes) else bytes(msg))

    try:
        ws.send_binary(make_frame(_HDR_FULL_CLIENT, full_request("")))
        ack = _read(20)
        if "_error" in ack:
            raise RuntimeError(
                f"豆包非流式握手失败 code={ack['_error']}: {str(ack.get('message'))[:200]}")
        if not frames:
            frames = b"\x00" * FRAME_SIZE  # 空音频补一帧静音走完协议
        for i in range(0, len(frames), FRAME_SIZE):
            chunk = frames[i:i + FRAME_SIZE]
            hdr = _HDR_AUDIO_LAST if i + FRAME_SIZE >= len(frames) else _HDR_AUDIO
            ws.send_binary(make_frame(hdr, chunk))
        text = ""
        deadline = _time.time() + min(600.0, 60.0 + len(frames) / 16000.0 * 2.0)
        while _time.time() < deadline:
            data = _read(30)
            if "_error" in data:
                raise RuntimeError(
                    f"豆包非流式识别失败 code={data['_error']}: {str(data.get('message'))[:200]}")
            text = (data.get("result") or {}).get("text") or text
            if (data.get("_flags") or 0) & 0x2:  # 末帧标志（与流式同义）
                break
        return (text or "").strip()
    finally:
        try:
            ws.close()
        except Exception:  # noqa: BLE001
            pass


def _transcribe_segment_custom(
    audio_bytes: bytes, *, filename: str, config: PerceptionConfig, prompt: str = "",
) -> str:
    """自定义远程 ASR 端点（OpenAI Whisper 兼容形状：multipart file → {"text"}）。

    凭据=file_asr.custom_token（Bearer 头，可空=匿名）；custom_url 必配。
    返回体解析 {"text"}，非 JSON 则当纯文本。失败抛异常。
    """
    if not config.file_asr_custom_url:
        raise RuntimeError("file_asr.custom_url 未配置")
    data: dict[str, str] = {"stream": "false"}
    if config.file_asr_custom_model:
        data["model"] = config.file_asr_custom_model
    if prompt:
        data["prompt"] = prompt
    files = {"file": (filename, audio_bytes, "audio/wav")}
    headers: dict[str, str] = {}
    if config.file_asr_custom_token:
        headers["Authorization"] = f"Bearer {config.file_asr_custom_token}"
    with httpx.Client(timeout=120.0) as client:
        r = client.post(config.file_asr_custom_url, data=data,
                        files=files, headers=headers)
        r.raise_for_status()
    try:
        return (r.json() or {}).get("text", "").strip()
    except ValueError:
        return r.text.strip()


def transcribe_file(
    audio_path: str | Path,
    *,
    config: PerceptionConfig,
    segment_paths: list[str] | None = None,
) -> dict[str, Any]:
    """转写音频文件，返回 ``{"text": 全文, "ok": bool, "error": str, "segments": n}``。

    Args:
        audio_path: 原始音频文件（若 segment_paths 给定则忽略其内容）。
        config: 感知配置。
        segment_paths: daemon 已切好的分段 wav 文件列表（每段 ≤ 30s）。
            为空时降级为"整文件单次转写"（超时长会失败，但保留兜底）。

    分段间用上一段结果作为下一段的 ``prompt``，保持连贯（spec FR-005）。
    """
    # 凭据检查：LLM_API_KEY（glm-asr 走智谱同一把 key）
    if not config.api_key:
        return {"ok": False, "error": "LLM_API_KEY 未配置", "text": "", "segments": 0}

    paths = segment_paths or [str(audio_path)]
    full_text_parts: list[str] = []
    prev = ""
    failures = 0
    for i, p in enumerate(paths):
        try:
            seg_bytes = Path(p).read_bytes()
            chunk = _transcribe_segment(
                seg_bytes,
                filename=f"seg-{i:03d}.wav",
                config=config,
                prompt=prev,
            )
            if chunk:
                full_text_parts.append(chunk)
                prev = chunk  # 作为下一段 prompt
        except Exception as exc:
            logger.warning("ASR segment %d failed: %s", i, exc)
            failures += 1

    text = "\n".join(t for t in full_text_parts if t).strip()
    if not text and failures == len(paths):
        return {"ok": False, "error": f"全部 {failures} 段转写失败", "text": "", "segments": len(paths)}
    return {
        "ok": bool(text),
        "error": "" if text else "转写结果为空",
        "text": text,
        "segments": len(paths),
        "segment_failures": failures,
    }
