"""本地语音引擎封装（2026-11-07）：LocalTTS（Qwen3-TTS · MLX）+ LocalASR（SenseVoice · sherpa-onnx）。

设计（zhp 拍板："本地=零注册先用；避免影响之前的逻辑；模块能抽离、解耦"）：
- 与云端引擎（豆包/讯飞）完全解耦的单文件模块——主链路只经 voice_output 的 ``qwen3:``
  前缀路由接触 TTS；ASR 侧暂不接实时转写链（那是 V1 分期的事），本模块先作为可独立
  调用的转写能力（离线转写/评测/回环验证）。
- 依赖缺失（未装 mlx-audio / sherpa-onnx）或模型缺失一律 ``available() == False``，
  调用方走既有降级链——**引擎环境没装依赖时行为与今天完全一致**。
- 模型文件落用户缓存（~/.cache/huggingface|modelscope），不进仓库；选型与实测数据见
  specs/voice-base-mechanism.md（0.6B-8bit 热身后 RTF 0.51；SenseVoice int8 RTF≈0.03）。
"""

from __future__ import annotations

import glob
import logging
import os
import tempfile
import threading
import wave

import numpy as np

logger = logging.getLogger(__name__)

_QWEN3_TTS_REPO = "mlx-community/Qwen3-TTS-12Hz-0.6B-CustomVoice-8bit"
_SENSE_VOICE_GLOB = ("~/.cache/huggingface/hub/"
                     "models--csukuangfj--sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/snapshots/*")
_DEFAULT_SPEAKER = "vivian"

# ── 可下载本地模型注册表（唯一来源，2026-11-07 zhp 三档产品：最简/开源/API）──
# files=白名单（SenseVoice 只拉 int8+tokens，不拉 fp16 全量省一半体积）。
# 体积=白名单实际字节数（实测），下载落 HF 缓存=上方探测路径直接生效。
MODELS: dict[str, dict] = {
    "tts_vits": {
        "repo": "csukuangfj/vits-zh-hf-fanchen-C",
        "files": None,   # 全量（onnx+tokens+lexicon+dict）
        "size_mb": 131,
        "label": "本地 TTS · vits 中文（免费）",
    },
    "tts_qwen3": {
        "repo": "mlx-community/Qwen3-TTS-12Hz-0.6B-CustomVoice-8bit",
        "files": None,
        "size_mb": 700,
        "label": "本地 TTS · Qwen3（高质量，需 M 系芯片）",
    },
    "asr_sensevoice": {
        "repo": "csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17",
        "files": ["model.int8.onnx", "tokens.txt"],
        "size_mb": 229,
        "label": "本地 ASR · SenseVoice（免费）",
    },
}


def _hf_cache_dir(repo_id: str) -> str | None:
    """HF 缓存里该 repo 的 snapshot 目录（两个权重都拉齐才算就绪）。"""
    pattern = os.path.expanduser(
        f"~/.cache/huggingface/hub/models--{repo_id.replace('/', '--')}/snapshots/*")
    for d in sorted(glob.glob(pattern), reverse=True):
        if glob.glob(os.path.join(d, "*.safetensors")):
            return d
    return None


class ModelDownloader:
    """本地模型后台下载器（zhp 产品：选中档→右侧下载按钮+预计体积→完成自动生效）。

    单任务互斥（同 kind 幂等）；进度存内存 dict {kind: {status, pct, error}}；
    下载走 HF mirror（国内直连），白名单文件按需拉，落点=HF 缓存（探测函数
    原地生效，无需搬移）。重启后已下载的模型自然跳过。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._progress: dict[str, dict] = {}

    def status(self, kind: str) -> dict:
        with self._lock:
            p = dict(self._progress.get(kind) or {})
        if p.get("status") != "downloading":
            p["installed"] = self.installed(kind)
        return p

    def installed(self, kind: str) -> bool:
        m = MODELS.get(kind)
        if not m:
            return False
        if kind == "asr_sensevoice":
            d = glob.glob(os.path.expanduser(_SENSE_VOICE_GLOB))
            return bool(d) and os.path.exists(os.path.join(d[0], "model.int8.onnx"))
        if kind == "tts_qwen3":
            return _hf_cache_dir(m["repo"]) is not None
        if kind == "tts_vits":
            d = glob.glob(os.path.expanduser(
                "~/.cache/huggingface/hub/models--csukuangfj--vits-zh-hf-fanchen-C/snapshots/*"))
            return bool(d) and any(glob.glob(os.path.join(x, "*.onnx")) for x in d)
        return False

    def start(self, kind: str) -> dict:
        if kind not in MODELS:
            return {"ok": False, "error": f"未知模型 kind：{kind}"}
        if self.installed(kind):
            return {"ok": True, "status": "installed"}
        with self._lock:
            cur = self._progress.get(kind) or {}
            if cur.get("status") == "downloading":
                return {"ok": True, "status": "downloading"}
            self._progress[kind] = {"status": "downloading", "pct": 0}
        threading.Thread(target=self._run, args=(kind,), daemon=True,
                         name=f"dl-{kind}").start()
        return {"ok": True, "status": "downloading"}

    def _run(self, kind: str) -> None:
        m = MODELS[kind]
        try:
            os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
            from huggingface_hub import snapshot_download
            def _done():
                with self._lock:
                    self._progress[kind] = {"status": "done", "pct": 100}
            if m["files"]:
                # 白名单逐文件（HF 的 resume_download 断点续传自带进度粒度）
                from huggingface_hub import hf_hub_download
                n = len(m["files"])
                for i, f in enumerate(m["files"]):
                    hf_hub_download(m["repo"], f)
                    with self._lock:
                        self._progress[kind] = {"status": "downloading",
                                                "pct": int((i + 1) / n * 100)}
                _done()
            else:
                snapshot_download(m["repo"])
                _done()
            logger.info("local model %s downloaded (%s)", kind, m["repo"])
        except Exception as exc:
            logger.warning("local model %s download failed: %s", kind, str(exc)[:160])
            with self._lock:
                self._progress[kind] = {"status": "error", "pct": 0,
                                        "error": str(exc)[:200]}


_downloader = ModelDownloader()


def get_model_downloader() -> ModelDownloader:
    return _downloader


class LocalQwen3TTS:
    """Qwen3-TTS 0.6B（mlx-audio，M 系 GPU）——懒加载常驻，24k WAV 出料。

    speed 实测（M 系，specs/voice-base-mechanism.md）：热身后 RTF 0.51（两倍实时）；
    torch MPS 路线 RTF 1.29+ 已弃。speaker 用官方预置表（vivian/uncle_fu/serena…）。
    """

    def __init__(self) -> None:
        self._ready = False
        self._broken = False

    def available(self) -> bool:
        if self._broken:
            return False
        try:
            import mlx_audio  # noqa: F401
        except Exception:
            return False
        return _hf_cache_dir(_QWEN3_TTS_REPO) is not None

    def synthesize(self, text: str, speaker: str = _DEFAULT_SPEAKER,
                   lang: str = "zh") -> bytes:
        """合成一段文本为 WAV 字节（24k）。失败抛异常，由调用方降级。"""
        if not self.available():
            raise RuntimeError("local qwen3-tts 不可用（缺 mlx-audio 或模型未下载）")
        outdir = tempfile.mkdtemp(prefix="qwen3tts-")
        t0 = __import__("time").time()
        try:
            from mlx_audio.tts.generate import generate_audio
            generate_audio(text=text, model=_QWEN3_TTS_REPO, voice=speaker,
                           lang_code=lang, output_path=outdir, verbose=False)
            wavs = sorted(glob.glob(os.path.join(outdir, "*.wav")))
            if not wavs:
                raise RuntimeError("qwen3-tts 无音频输出")
            with open(wavs[-1], "rb") as f:
                data = f.read()
            logger.info("qwen3-tts synth %.2fs (%d 字)", __import__("time").time() - t0, len(text))
            return data
        except Exception as exc:
            self._broken = True   # 一次失败即熔断本进程（防每句白试拖慢，同 voxcpm 惯例）
            raise


class LocalSenseVoiceASR:
    """SenseVoice-small int8（sherpa-onnx，CPU 即可）——离线整段转写，带标点。

    speed 实测：6.6s 音频 decode 0.21s（RTF≈0.03）；load 0.5s。中文标点/时间戳齐。
    """

    def __init__(self) -> None:
        self._asr = None
        self._broken = False

    def available(self) -> bool:
        if self._broken:
            return False
        try:
            import sherpa_onnx  # noqa: F401
        except Exception:
            return False
        d = glob.glob(os.path.expanduser(_SENSE_VOICE_GLOB))
        return bool(d) and os.path.exists(os.path.join(d[0], "model.int8.onnx"))

    def _ensure_model(self):
        if self._asr is None:
            import sherpa_onnx
            d = glob.glob(os.path.expanduser(_SENSE_VOICE_GLOB))[0]
            self._asr = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=os.path.join(d, "model.int8.onnx"),
                tokens=os.path.join(d, "tokens.txt"),
                use_itn=True,
            )
        return self._asr

    def transcribe(self, pcm: bytes | np.ndarray, sr: int) -> str:
        """整段 PCM（int16 bytes 或 float ndarray）转写为带标点文本。失败返回空串。"""
        if not self.available():
            return ""
        try:
            if isinstance(pcm, (bytes, bytearray)):
                x = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
            else:
                x = np.asarray(pcm, dtype=np.float32)
            if sr != 16000:   # 线性重采样到 16k（SenseVoice 期望 16k，同 voiceprint 惯例）
                n = int(len(x) * 16000 / sr)
                idx = np.linspace(0, len(x) - 1, n)
                x = np.interp(idx, np.arange(len(x)), x).astype(np.float32)
                sr = 16000
            asr = self._ensure_model()
            stream = asr.create_stream()
            stream.accept_waveform(sr, x)
            asr.decode_stream(stream)
            return stream.result.text
        except Exception as exc:
            self._broken = True
            logger.warning("sensevoice transcribe failed: %s", str(exc)[:120])
            return ""


_local_tts = LocalQwen3TTS()
_local_asr = LocalSenseVoiceASR()


class LocalVitsTTS:
    """vits 中文（sherpa-onnx，115MB，CPU 即时）——零新依赖（sherpa 栈内第五件）。

    实测：load 0.3s、热身后 RTF 0.51、16k 出料；sid=说话人（fanchen 多音色）。
    回环验证逐字还原+标点还原（specs/voice-base-mechanism.md §3.5）。
    """

    def __init__(self) -> None:
        self._tts = None
        self._broken = False

    def available(self) -> bool:
        if self._broken:
            return False
        try:
            import sherpa_onnx  # noqa: F401
        except Exception:
            return False
        d = glob.glob(os.path.expanduser(
            "~/.cache/huggingface/hub/models--csukuangfj--vits-zh-hf-fanchen-C/snapshots/*"))
        return bool(d) and any(glob.glob(os.path.join(x, "*.onnx")) for x in d)

    def _ensure_model(self):
        if self._tts is None:
            import sherpa_onnx
            d = [x for x in glob.glob(os.path.expanduser(
                "~/.cache/huggingface/hub/models--csukuangfj--vits-zh-hf-fanchen-C/snapshots/*"))
                if glob.glob(os.path.join(x, "*.onnx"))][0]
            self._tts = sherpa_onnx.OfflineTts(
                sherpa_onnx.OfflineTtsConfig(
                    model=sherpa_onnx.OfflineTtsModelConfig(
                        vits=sherpa_onnx.OfflineTtsVitsModelConfig(
                            model=os.path.join(d, "vits-zh-hf-fanchen-C.onnx"),
                            tokens=os.path.join(d, "tokens.txt"),
                            lexicon=os.path.join(d, "lexicon.txt"),
                            dict_dir=os.path.join(d, "dict"),
                        ),
                    ),
                ))
        return self._tts

    def synthesize(self, text: str, sid: int = 2) -> bytes:
        """合成一段文本为 WAV 字节（16k）。失败抛异常，由调用方降级。"""
        if not self.available():
            raise RuntimeError("local vits-tts 不可用（缺 sherpa-onnx 或模型未下载）")
        try:
            audio = self._ensure_model().generate(text or "。", sid=int(sid) if str(sid).isdigit() else 2,
                                                  speed=1.0)
            buf = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
            w = wave.open(buf, "wb")
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(audio.sample_rate)
            w.writeframes((np.clip(audio.samples, -1, 1) * 32767).astype(np.int16).tobytes())
            w.close()
            with open(buf.name, "rb") as f:
                return f.read()
        except Exception as exc:
            self._broken = True
            raise


class LocalSenseVoiceStream:
    """本地 ASR 流适配——与 VolcSaucStream 接口同构（start/feed/stop），

    但语义是"终断后整段转写"（specs/voice-base-mechanism.md 功能损伤表）：
    feed 只累积本轮 PCM；会话层 VAD 真声过门时 mark_speech_start() 重开
    本轮缓冲；终断（flush 钩子静默超窗）调 finalize_turn() → 整段转写 →
    无 partial 草稿（前端说完直接出全文蓝字），下游 on_sentence 零改动。
    """

    def __init__(self, session) -> None:  # noqa: ANN001 —— 持 session 反查时间戳
        self._session = session
        self._pcm = bytearray()          # 本轮语音 PCM（16k int16）
        self._start_monotonic = 0.0      # 缓冲首帧时刻（毫秒锚点换算用）
        self._started = False

    # ── VolcSaucStream 同构面 ──
    def start(self) -> bool:
        return True

    def stop(self) -> None:
        self._pcm.clear()

    def finish(self) -> None:
        """VolcSaucStream 接口同构别名（会话 stop 统一调 finish）。"""
        self.stop()

    def feed(self, pcm: bytes) -> None:
        if not self._started:
            return
        self._pcm.extend(pcm)

    # ── 本地档扩展 ──
    def mark_speech_start(self) -> None:
        """VAD 真声过门：清上一轮残段，重开本轮缓冲（防跨轮混音）。"""
        if self._pcm:
            self._pcm.clear()
        self._started = True

    def has_turn_audio(self) -> bool:
        return len(self._pcm) >= 16000 * 2 * 1   # ≥1 秒才值得转写

    def finalize_turn(self) -> tuple[str, int, int]:
        """整段转写本轮缓冲 → (text, bg_ms, ed_ms)，无语音返回空串。

        bg/ed 用会话内毫秒偏移（与 PCM 环同一坐标系，声纹切片可复用）。
        """
        import time as _t
        ed_ms = int(round((_t.time() - self._session.started_at) * 1000))
        bg_ms = ed_ms - int(len(self._pcm) / 32.0)   # 32 B/ms（16k int16 mono）
        pcm = bytes(self._pcm)
        self._pcm.clear()
        self._started = False
        from infrastructure.perception.local_speech import get_local_asr
        text = get_local_asr().transcribe(pcm, 16000)
        return text, bg_ms, ed_ms


_local_vits = LocalVitsTTS()


def get_local_tts() -> LocalQwen3TTS:
    return _local_tts


def get_local_vits() -> LocalVitsTTS:
    return _local_vits


def get_local_asr() -> LocalSenseVoiceASR:
    return _local_asr


def get_local_stream(session):  # noqa: ANN001
    """本地 ASR 流工厂（web_voice provider=sensevoice 分支用）。"""
    return LocalSenseVoiceStream(session)
