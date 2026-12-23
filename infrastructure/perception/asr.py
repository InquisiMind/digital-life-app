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


def probe_audio_duration(path: str | Path) -> float:
    """探测音频时长（秒）。需要 ffmpeg；失败返回 0（调用方兜底为"单段"）。"""
    import shutil
    import subprocess

    from infrastructure.platform_compat import hidden_console_kwargs

    ff = shutil.which("ffprobe") or shutil.which("ffmpeg")
    if not ff:
        return 0.0
    try:
        cmd = [
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", str(path),
        ]
        out = subprocess.check_output(
            cmd, stderr=subprocess.DEVNULL, timeout=15, **hidden_console_kwargs()).decode().strip()
        return float(out) if out else 0.0
    except Exception as exc:
        logger.debug("probe duration failed: %s", exc)
        return 0.0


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
    """火山豆包·录音文件识别（**非实时流**，2026-12-23 zhp 定调：工具化场景
    一次性提交整段音频等结果，不是流式协议的文件回放）。

    端点=openspeech 大模型录音文件识别 v3（/api/v3/volc/big_model/recognition），
    HTTP POST 整段 base64；凭据=perception.doubao.api_key 单钥匙（与 TTS/
    流式 ASR 共用，多鉴权头并存——流式走 X-Api-Key 实证，批式文档是
    App-Key/Access-Key 对，全部带上由服务端认）。失败抛 RuntimeError。
    """
    import base64
    import json as _json

    from infrastructure.perception.voice_output import _doubao_tts3_key

    api_key = _doubao_tts3_key(instance_id)
    if not api_key:
        raise RuntimeError("豆包凭据未配置（config/local.yaml perception.doubao.api_key）")
    url = "https://openspeech.bytedance.com/api/v3/volc/big_model/recognition"
    headers = {
        "X-Api-Key": api_key,
        "X-Api-App-Key": api_key,
        "X-Api-Access-Key": api_key,
        "X-Api-Resource-Id": "volc.bigasr.auc.duration",
        "Content-Type": "application/json",
    }
    payload = {
        "user": {"uid": "digital_life_file_asr"},
        "audio": {
            "format": "wav",
            "data": base64.b64encode(audio_bytes).decode(),
        },
        "request": {
            "model_name": "big_model",
            "enable_punct": True,
            "enable_ddc": True,
            "show_utterances": False,
        },
    }
    with httpx.Client(timeout=600.0) as client:
        r = client.post(url, headers=headers, content=_json.dumps(payload))
    if r.status_code != 200:
        raise RuntimeError(f"豆包文件识别 HTTP {r.status_code}: {r.text[:300]}")
    data = r.json() or {}
    # 正常返回 {"result": {"text": ...}}；业务错误在顶层 code/message
    code = data.get("code") or (data.get("result") or {}).get("code")
    text = (data.get("result") or {}).get("text") or data.get("text") or ""
    if code not in (None, 0, "0", 1000, "1000") and not text:
        raise RuntimeError(f"豆包文件识别失败 code={code}: {data.get('message') or ''}")
    if not text.strip():
        raise RuntimeError("豆包文件识别未返回文本")
    return text.strip()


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
