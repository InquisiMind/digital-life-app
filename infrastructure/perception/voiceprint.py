"""声纹门禁（2026-10-29 zhp：办公环境过滤同事说话，只转写/注入"你"的声音）。

模型：sherpa-onnx + 3D-Speaker ERes2NetV2 中文声纹嵌入（models/speaker-embed/）。
原理：注册你的声纹（15 秒录音）→ 每句成句后提取该句音频的嵌入向量 → 与注册
声纹比余弦相似度 → 过阈值 = 你说的，注入 agent；不过 = 别人在说，静默丢弃。

设计：
- 嵌入提取器进程级懒加载单例（模型 ~70MB ONNX，首次加载 ~1s）
- 注册声纹存 apps/<iid>/data/voiceprint.npy（numpy 向量）
- web_voice 在 _on_sentence 时用 RTASR 的 bg/ed 时间戳从 PCM 环形缓冲切片
"""
from __future__ import annotations

import logging
import threading
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)

_MODEL_PATH = Path(__file__).resolve().parents[2] / "models" / "speaker-embed" / "eres2netv2_zh.onnx"

# 余弦相似度判定阈值。实测：同一人不同句 ~0.6-0.8，不同人 ~0.1-0.3。
# 取 0.45 偏保守（宁可多过滤也不要误注入——同事的话不该到 agent 那里）。
DEFAULT_THRESHOLD = 0.45

_extractor = None
_extractor_lock = threading.Lock()
_extractor_failed = False  # 模型不可用（未下载/损坏）→ 门禁自动跳过，不阻塞链路


def _get_extractor():
    """懒加载声纹嵌入提取器（进程级单例）。不可用时返回 None（门禁跳过）。"""
    global _extractor, _extractor_failed
    if _extractor_failed:
        return None
    if _extractor is not None:
        return _extractor
    with _extractor_lock:
        if _extractor is not None:
            return _extractor
        if not _MODEL_PATH.exists():
            logger.warning(
                "voiceprint model not found at %s — gate disabled (download it to enable)",
                _MODEL_PATH,
            )
            _extractor_failed = True
            return None
        try:
            import sherpa_onnx

            cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
                model=str(_MODEL_PATH), num_threads=2,
            )
            _extractor = sherpa_onnx.SpeakerEmbeddingExtractor(cfg)
            logger.info("voiceprint extractor loaded (dim=%d)", _extractor.dim)
            return _extractor
        except Exception as exc:
            logger.warning("voiceprint extractor load failed — gate disabled: %s", exc)
            _extractor_failed = True
            return None


_EMBED_TARGET_RMS = 0.05  # -26dBFS：正常说话电平（采集链无 AGC 时的固定基准）
_EMBED_MAX_GAIN = 10.0  # 最多抬 +20dB：纯静音放大只抬噪声底，不越此线

# 送进嵌入模型的音频上限（秒，取末尾）——2026-12-24 内存根因收口。
# onnxruntime 的 CPU arena 按「见过的最大形状」留内存、**永不还**：喂 65 秒的
# TTS 回声 WAV 进去，进程 footprint 一句就从 1.2G 涨到 1.9G，且之后不再回落
# （实测：加载 160MB → 2s 220 → 8s 375 → 30s 940 → 60s 1706 → 整块 120s 3336）。
# 真机 master 常驻 1.5G 的主因就是它（`heap -s` 里 32/64/128/256/512MB 各一块
# 正是 arena 逐级扩容的台阶）。
# 8 秒的依据（真机存档 38 句已标注「我」的音频实测）：整句嵌入 vs 末尾 8 秒嵌入
# 自身 cos 中位 0.964、最差 0.902；对注册中心的相似度无一跨过 0.45 门禁线与
# 0.60 识别线；而内存平台期从 1.9G+ 降到 ~440MB。
# 声纹判据只需要音色，8 秒远远够（业界 speaker embedding 用 2~5 秒）。
_EMBED_MAX_SECONDS = 8.0
_EMBED_RATE = 16000


def _normalize_gain(samples: np.ndarray) -> np.ndarray:
    """增益链不变式（2026-11-12 根修）：声纹身份不得依赖麦克风增益。

    壳 AEC3 换掉 VPIO 后自带 AGC 消失，实时电平漂移 → 实时嵌入与注册锚
    系统性脱锚（本人 sim 0.69~0.94 → 0.27~0.46，attention 门对未知名长句
    成句即吞）。embed() 是全部嵌入的唯一入口（注册/实时门/日常吸锚/评估），
    归一在此一处收口——上游采集链再怎么改，声纹层免疫；旧锚换血走既有
    重录链（begin_enrollment fresh 清锚从零吸收），不动 0.60 吸锚护栏语义。
    """
    rms = float(np.sqrt(np.mean(np.square(samples))))
    if rms <= 1e-4:  # 近乎纯静音：放大只抬噪声底，保持原样
        return samples
    return np.clip(samples * min(_EMBED_TARGET_RMS / rms, _EMBED_MAX_GAIN), -1.0, 1.0)


def embed(pcm_16k_s16le: bytes) -> np.ndarray | None:
    """提取一段 PCM 的声纹嵌入向量。失败返回 None。

    送模型的音频**只取末尾 `_EMBED_MAX_SECONDS` 秒**（见该常量处的原因）：
    嵌入只需要音色，而 onnxruntime 的 arena 会按见过的最大形状长期占内存。
    截断放在这里=所有调用方（注册/实时门/吸锚/TTS 回声档/存档/评估）一处收口。
    """
    ext = _get_extractor()
    if ext is None:
        return None
    samples = np.frombuffer(pcm_16k_s16le, dtype=np.int16).astype(np.float32) / 32768.0
    if len(samples) < 16000 * 0.5:  # <0.5 秒不足以提取可靠嵌入
        return None
    cap = int(_EMBED_RATE * _EMBED_MAX_SECONDS)
    if len(samples) > cap:
        samples = samples[-cap:]      # 末尾（成句的收尾最像本人在说话）
    samples = _normalize_gain(samples)
    try:
        # sherpa-onnx 2.x 是流式接口（v1 的 ext.extract(samples) 已不存在，
        # 2026-10-30 注册"成功却无声纹"的无感知失败就是它 AttributeError 被吞）
        stream = ext.create_stream()
        try:
            stream.accept_waveform(16000.0, samples)
        except TypeError:  # 旧版绑定无采样率参数
            stream.accept_waveform(samples)
        stream.input_finished()
        if not ext.is_ready(stream):
            logger.warning("voiceprint embed: stream not ready (audio too short?)")
            return None
        # sherpa-onnx compute 返回 list 包一层数组——统一摊平成 (192,) ndarray
        # （2026-11-01：list 直接拿来点积形状不兼容，异常被上层吞=门禁静默
        # 失效，已咬两次；契约在此处收口）
        result = ext.compute(stream)
        return np.asarray(result).flatten() if result is not None else None
    except Exception:
        # warning 而非 debug：提取失败=注册/门禁静默失效，必须可见
        logger.warning("voiceprint embed failed", exc_info=True)
        return None


def voiceprint_path(instance_id: str) -> Path:
    """注册声纹文件路径。"""
    from infrastructure.config import get_project_root

    return get_project_root() / "apps" / instance_id / "data" / "voiceprint.npy"


def is_enrolled(instance_id: str) -> bool:
    """该实例是否已注册声纹。"""
    return voiceprint_path(instance_id).exists()


def enroll(instance_id: str, pcm_16k_s16le: bytes) -> bool:
    """注册声纹（15 秒左右音频 → 存嵌入向量）。成功返回 True。"""
    emb = embed(pcm_16k_s16le)
    if emb is None:
        return False
    path = voiceprint_path(instance_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    np.save(path, emb)
    logger.info("voiceprint enrolled for %s (dim=%d)", instance_id[:8], len(emb))
    return True


def clear(instance_id: str) -> None:
    """清除注册声纹（门禁随之关闭）。"""
    try:
        voiceprint_path(instance_id).unlink(missing_ok=True)
    except Exception:
        pass


def verify(instance_id: str, pcm_16k_s16le: bytes, threshold: float = DEFAULT_THRESHOLD) -> float | None:
    """验证一段音频是否是注册用户的声音。返回相似度分数。

    - 返回 None = 无法验证（模型不可用/音频太短/未注册）→ 调用方应放行
    - 返回分数 ≥ threshold = 用户本人
    - 返回分数 < threshold = 他人
    """
    if not is_enrolled(instance_id):
        return None
    enrolled = np.load(voiceprint_path(instance_id))
    emb = embed(pcm_16k_s16le)
    if emb is None or enrolled is None:
        return None
    sim = float(np.dot(emb, enrolled) / (np.linalg.norm(emb) * np.linalg.norm(enrolled)))
    return sim


def assess_quality(pcm_16k_s16le: bytes) -> str:
    """语音段质量评估（2026-11-09 日常标注入样的质量门，zhp"仅建议标注
    干净的语音"）：嵌入可靠性的代理判据，不追求精确 SNR。

    - "short"：<2s——切片嵌入已知崩坏（极短句 sim 是纯噪声，0.07-0.09）
    - "noisy"：语音能量占比 <35%（100ms 帧 RMS 对 20 分位噪声底 3 倍判
      语音帧；绝对下限 150 防纯静音底全过）——嘈杂句嵌入漂 0.3x
    - "good"：其余
    """
    total = len(pcm_16k_s16le) // 2   # 16bit 样本数
    if total < 32000:                 # <2 秒（16000 样本/秒）
        return "short"
    samples = np.frombuffer(pcm_16k_s16le[: (total // 1600) * 3200],
                            dtype=np.int16).astype(np.float32)
    frames = samples.reshape(-1, 1600)   # 100ms @16k
    rms = np.sqrt((frames ** 2).mean(axis=1) + 1e-9)
    floor = float(np.percentile(rms, 20))
    # 噪声底 3 倍判语音帧；绝对下限 150 防纯静音底全过；上限 800 防连续
    # 无停顿语音把底抬到语音量级后全判噪（合成/连续朗读场景实证）
    hi = min(max(floor * 3.0, 150.0), 800.0)
    return "good" if float((rms > hi).mean()) >= 0.35 else "noisy"
