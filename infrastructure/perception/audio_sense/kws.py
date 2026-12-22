"""L4 唤醒词检测 —— sherpa-onnx KeywordSpotter 封装。

持续接收 PCM 流，检测唤醒词（zero/alpha 的中文近似音）。
命中时触发回调，由 router 决定后续状态转换。

可插拔设计：WakeWordDetector 接口抽象，sherpa-onnx 是本期实现。
后续可替换为专用唤醒词模型（openWakeWord 等），router 层零改动。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import numpy as np

logger = logging.getLogger(__name__)

SAMPLE_RATE = 16000


@dataclass
class KeywordHit:
    """唤醒词命中结果。"""

    keyword: str        # 命中的关键词原文（如 "塞罗" = zero 的近似音）
    raw_text: str       # sherpa-onnx 返回的原始文本


class WakeWordDetector(Protocol):
    """唤醒词检测器接口（可插拔）。

    所有实现提供统一的 feed 接口：喂 PCM 块，返回命中或 None。
    router 层不关心底层是 sherpa-onnx 还是其他模型。
    """

    def feed(self, pcm: np.ndarray) -> KeywordHit | None:
        """喂一个 PCM 块（int16 或 float32），返回命中或 None。"""
        ...

    def reset(self) -> None:
        """重置检测器状态（状态转换时调，清空累积的音频上下文）。"""
        ...


class _Lane:
    """一条检测流。同一个 KeywordSpotter 可以开多条流，各流独立累积音频
    上下文——多路错开（见 SherpaOnnxKWS）靠的是这个，模型只加载一份。"""

    __slots__ = ("stream", "skip", "last")

    def __init__(self, stream) -> None:
        self.stream = stream
        self.skip = 0     # 复位后还要让过的字节数（错开期这一路不吃）
        self.last = ""    # 这条流记住的上次结果（同一次命中不重复报）


class SherpaOnnxKWS:
    """sherpa-onnx KeywordSpotter 封装。

    本期实现：基于 zipformer-wenetspeech 中文 KWS 模型（int8，~5MB）。
    持续接收 PCM 流，检测 keywords.txt 里配置的唤醒词。

    性能（实测）：1 秒音频 ~22ms 处理（2.2% CPU），噪声不误触发。

    多路错开（2026-12-18 zhp「唤醒词两路，没有其他问题就 OK」）：这个模型
    的节拍是固定周期（BEAT_S），同一段唤醒词落在节拍的哪个相位上决定响不响
    ——相位=「上一次复位到开口隔了多久」，等于碰运气，调阈值救不回（实录 7 次
    成功唤醒重放 427 个相位：一路漏 11.7%，最差的读音 43%）。streams=N 时开
    N 条检测流，复位后第 i 路晚起步 i×(BEAT_S/N)，任一路响就算（三路 0.9%）。
    模型只有一份：加载时间、内存同一路；CPU 随路数（每路约 2%）。每一帧每
    一路都喂——某一路命中也不跳过其余路，相位关系不漂。"""

    BEAT_S = 1.6            # 检测器节拍周期（秒）：漏检相位按它重复（离线实测）
    _BYTES_PER_S = 32000    # 16k/16bit 单声道

    def __init__(
        self,
        model_dir: str | Path,
        keywords_file: str | Path,
        *,
        use_int8: bool = True,
        num_threads: int = 1,
        keywords_threshold: float = 0.5,
        keywords_score: float = 1.0,
        streams: int = 1,
    ) -> None:
        """Args:
            model_dir: KWS 模型目录（含 encoder/decoder/joiner/tokens）。
            keywords_file: 关键词文件（拼音 token + @原词 格式）。
            use_int8: 用 int8 量化模型（更小更快，精度略低）。
            num_threads: ONNX 推理线程数（1 够用，避免抢 CPU）。
            keywords_threshold: 触发阈值（越高越严格，默认 0.5）。
            keywords_score: 关键词 boost 分数（提高关键词 vs 非关键词的概率）。
            streams: 检测流路数（1=旧行为；见类注「多路错开」）。
        """
        import sherpa_onnx

        self._sherpa_onnx = sherpa_onnx
        model_dir = Path(model_dir)
        # 官方示例：encoder/joiner 用 int8（快），decoder 用 fp32（精度）。
        # 全 int8 在某些模型上检测率低。
        enc_suffix = "int8." if use_int8 else ""
        joi_suffix = "int8." if use_int8 else ""
        enc = _find_model_file(model_dir, "encoder", enc_suffix)
        dec = _find_model_file(model_dir, "decoder", "")  # decoder 用 fp32
        joi = _find_model_file(model_dir, "joiner", joi_suffix)
        tok = model_dir / "tokens.txt"

        self._kws = sherpa_onnx.KeywordSpotter(
            encoder=str(enc),
            decoder=str(dec),
            joiner=str(joi),
            tokens=str(tok),
            keywords_file=str(keywords_file),
            num_threads=num_threads,
            provider="cpu",
            keywords_threshold=keywords_threshold,
            keywords_score=keywords_score,
        )
        self._stream = self._kws.create_stream()
        self._last_result = ""
        self._lanes = [_Lane(self._kws.create_stream()) for _ in range(max(0, int(streams) - 1))]
        self._stagger()
        logger.info("SherpaOnnxKWS loaded: model=%s keywords=%s streams=%d",
                    model_dir.name, keywords_file, len(self._lanes) + 1)

    @property
    def streams(self) -> int:
        return len(getattr(self, "_lanes", ())) + 1

    def _stagger(self) -> None:
        """各路重新错开起步：第 i 路让过 i×(节拍周期/路数) 的音频。"""
        step = self.BEAT_S / self.streams
        for i, lane in enumerate(getattr(self, "_lanes", ()), start=1):
            lane.skip = int(i * step * self._BYTES_PER_S)
            lane.last = ""

    def _reset_lane(self, stream):
        """复位一条检测流（sherpa-onnx 约定：reset 后才能检下一个词）；
        某些版本没有 reset_stream → 重建流。返回以后该用的流对象。"""
        try:
            self._kws.reset_stream(stream)
            return stream
        except Exception:
            return self._kws.create_stream()

    def _feed_lane(self, stream, audio: np.ndarray, last: str):
        """喂一条检测流。返回 (以后该用的流对象, 命中, 这条流记住的结果)。"""
        stream.accept_waveform(SAMPLE_RATE, audio)
        while self._kws.is_ready(stream):
            self._kws.decode_stream(stream)

        result = self._kws.get_result(stream)
        if not result:
            # 流已清空（命中后的 reset_stream 生效）：上次命中的词随之作废。
            # 此前只在命中时记、从不清——同一个唤醒词第二次出现会被「与上次
            # 结果相同」吞掉（2026-12-11 复核发现；值守一晚上只会醒一次）。
            return stream, None, ""
        if result == last:
            return stream, None, last   # 同一次命中的结果在后续帧重复报出（流没复位干净）
        # 命中后重置 stream（sherpa-onnx 推荐：reset 后才能检测下一个词）
        keyword = result.strip()
        logger.info("KWS hit: %s", result)
        return self._reset_lane(stream), KeywordHit(keyword=keyword, raw_text=keyword), result

    def feed(self, pcm: np.ndarray) -> KeywordHit | None:
        """喂 PCM 块（int16 或 float32），返回命中或 None。

        sherpa-onnx 要求 float32 输入；int16 自动转换。
        """
        # int16 → float32
        if pcm.dtype == np.int16:
            audio = pcm.astype(np.float32) / 32768.0
        else:
            audio = pcm.astype(np.float32)

        self._stream, hit, self._last_result = self._feed_lane(
            self._stream, audio, self._last_result)
        n_bytes = pcm.nbytes if pcm.dtype == np.int16 else pcm.size * 2
        for lane in getattr(self, "_lanes", ()):
            if lane.skip > 0:
                lane.skip -= n_bytes      # 这一路还在错开期：这一帧不吃
                continue
            lane.stream, got, lane.last = self._feed_lane(lane.stream, audio, lane.last)
            if hit is None:
                hit = got
        return hit

    def reset(self) -> None:
        """重置检测状态：每条流都复位，各路重新错开起步。"""
        self._stream = self._reset_lane(self._stream)
        for lane in getattr(self, "_lanes", ()):
            lane.stream = self._reset_lane(lane.stream)
        self._last_result = ""
        self._stagger()


def _find_model_file(model_dir: Path, component: str, suffix: str) -> Path:
    """在模型目录里找指定组件（encoder/decoder/joiner）的 onnx 文件。

    兼容不同版本文件名模式：
      encoder-epoch-12-avg-2-chunk-16-left-64.int8.onnx
      encoder-epoch-12-avg-2-chunk-16-kws-fp32.onnx
    """
    pattern = f"{component}-*{suffix}onnx"
    matches = list(model_dir.glob(pattern))
    if not matches:
        # 回退：不限定 suffix
        matches = list(model_dir.glob(f"{component}-*.onnx"))
        # 排除非 suffix 版本（如果 use_int8=True 但只有 fp32，用 fp32）
    if not matches:
        raise FileNotFoundError(f"找不到 {component} 模型文件 in {model_dir}")
    return matches[0]
