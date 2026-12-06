"""降噪剥离判据（2026-12-06 语音栈重构 B2：自会话类剥出，逻辑不动）。

GTCRN(sherpa-onnx 同族) 分块剥离 + 调严 VAD 做第二意见，只回答一个问题：
"把噪声剥掉之后，还有人声吗？"只服务于睡着期的开流裁决（见
WebVoiceSession.feed_pcm）；对话中零干预，上云内容恒为原始音频。
剥离器缺失（模型没装/构造失败）时 feed 恒返回 None，调用方退回原始判据。
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

# 判据刷新周期：0.25s @16k/16bit
BLOCK_B = 8000


def init_denoiser() -> Any:
    """GTCRN 降噪剥离器（sherpa-onnx 同族，16kHz）。模型缺失/失败 → None。

    版本间构造形态有差（嵌套层级/provider 位置），逐形态试探。"""
    try:
        import sherpa_onnx
        from infrastructure.config import get_project_root

        model = str(get_project_root() / "models" / "ns" / "gtcrn_simple.onnx")
        g = sherpa_onnx.OfflineSpeechDenoiserGtcrnModelConfig(model=model)
        attempts = (
            # 形态A（2.0.x）：provider/threads 在外层 ModelConfig
            lambda: sherpa_onnx.OfflineSpeechDenoiser(
                config=sherpa_onnx.OfflineSpeechDenoiserConfig(
                    model=sherpa_onnx.OfflineSpeechDenoiserModelConfig(
                        gtcrn=g, num_threads=1, provider="cpu"))),
            # 形态B（官方文档）：gtcrn 直接作 Denoiser 参数
            lambda: sherpa_onnx.OfflineSpeechDenoiser(gtcrn=g, provider="cpu"),
            # 形态C：Config 包裹且 provider 内置
            lambda: sherpa_onnx.OfflineSpeechDenoiser(
                config=sherpa_onnx.OfflineSpeechDenoiserConfig(
                    model=sherpa_onnx.OfflineSpeechDenoiserModelConfig(gtcrn=g))),
        )
        den = None
        for make in attempts:
            try:
                den = make()
                break
            except TypeError:
                continue
        if den is None:
            logger.warning("ns denoiser init failed — 无匹配构造形态")
            return None
        logger.info("ns denoiser ready (gtcrn_simple)")
        return den
    except Exception:
        logger.warning("ns denoiser init failed — 剥离前端退回原路径", exc_info=True)
        return None


class DenoiseGate:
    """降噪剥离判据器：自带块缓冲与上次判定。"""

    def __init__(self, denoiser: Any, vad: Any) -> None:
        self.denoiser = denoiser   # None=剥离器缺失（模型没装/构造失败）
        self.vad = vad             # 剥离后音频的第二 VAD（比主 VAD 严）
        self._block = bytearray()  # 还没凑满一块（0.25s）的采样
        self._last: bool | None = False   # 上次判定；块没满时沿用

    @property
    def available(self) -> bool:
        return self.denoiser is not None

    def feed(self, pcm: bytes) -> bool | None:
        """降噪剥离判据链：分块剥离 → 剥离后 VAD(0.6/0.4s)。

        判据每 0.25s 刷新；未满块沿用上次判定；剥离器缺失返回 None
        （调用方退回原始判据）。单块剥离失败退回原块（不判死）。"""
        if self.denoiser is None:
            return None
        self._block.extend(pcm)
        if len(self._block) < BLOCK_B:
            return self._last
        block = bytes(self._block[:BLOCK_B])
        del self._block[:BLOCK_B]
        try:
            import numpy as np
            den = self.denoiser.run(
                np.frombuffer(block, dtype=np.int16).astype(np.float32) / 32768.0,
                16000)
            cleaned = np.clip(
                np.asarray(den.samples) * 32768.0, -32768, 32767
            ).astype(np.int16).tobytes()
        except Exception:
            logger.debug("ns run failed — 本块退回原样", exc_info=True)
            cleaned = block
        v = self.vad.feed(cleaned) if self.vad is not None else None
        if v is None:
            return None
        self._last = v
        return v
