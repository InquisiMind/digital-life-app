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


class LocalHotwordASR:
    """流式 zipformer transducer（sherpa-onnx int8）+ 热词偏置——值守本地
    ASR 的热词版（2026-12-09 zhp「本地的模型肯定也需要热词表」）。

    因为：SenseVoice 是 CTC 型模型，sherpa-onnx 热词偏置只支持 transducer
    解码器（上游 issue #981）——SenseVoice 没有热词注入口。所以=开源标准
    路：换 transducer 模型，hotwords_file 从唤醒词生成（字符级词表直写
    汉字；BPE 词表走 sentencepiece 编码），modified_beam_search 解码生效。
    模型落 models/asr/<dir>/（tokens.txt+encoder/decoder/joiner 四件套），
    缺一不可；缺失→available() False，调用方回退 SenseVoice（宁降级不聋）。

    已知盲区（诚实列）：modified_beam_search 比 greedy 慢一档；热词偏置
    会抬升唤醒词的转写占比（「有点小忙」类同音串的误写率待基准观察）。"""

    MODEL_DIR_ENV = "DIGITAL_LIFE_ASR_MODEL_DIR"
    streamable = True   # 能力声明：可开真流式探针（StandbyStreamProbe 接线判据）

    def __init__(self, wake_words: list[str] | None = None) -> None:
        self._wake_words = [w for w in (wake_words or []) if str(w).strip()]
        self._asr = None
        self._broken = False
        self._hotwords_path: str | None = None

    # ── 模型发现 ─────────────────────────────────────────────────────

    def _model_dir(self) -> str | None:
        env = (os.environ.get(self.MODEL_DIR_ENV) or "").strip()
        if env:
            return env if os.path.exists(os.path.join(env, "tokens.txt")) else None
        try:
            from infrastructure.config import get_project_root
            base = os.path.join(get_project_root(), "models", "asr")
        except Exception:
            return None
        if not os.path.isdir(base):
            return None
        for child in sorted(os.listdir(base)):
            d = os.path.join(base, child)
            if not os.path.exists(os.path.join(d, "tokens.txt")):
                continue
            if (glob.glob(os.path.join(d, "encoder*.onnx"))
                    and glob.glob(os.path.join(d, "decoder*.onnx"))
                    and glob.glob(os.path.join(d, "joiner*.onnx"))):
                return d
        return None

    # ── 热词文件 ─────────────────────────────────────────────────────

    def _ensure_hotwords(self, d: str) -> str | None:
        """唤醒词→热词文件（sherpa-onnx piece 空格分隔+`:boost`）。

        词表两形态都接：字符级（字=token 直写）与 BPE（bpe.model 在场时
        sentencepiece 编码出 piece）。缺字的词剔除，宁缺毋滥；缺编码依赖
        只告警不炸（模型零偏置可用，但「小马写不出小满」会回来）。"""
        if not self._wake_words:
            return None
        vocab = {}
        try:
            with open(os.path.join(d, "tokens.txt"), encoding="utf-8") as f:
                for ln in f:
                    parts = ln.rstrip("\n").split()
                    if parts:
                        vocab[parts[0]] = True
        except Exception as exc:
            logger.info("hotword asr skip: tokens unreadable (%s)", exc)
            return None

        def _pieces(w: str) -> list[str] | None:
            chars = [c for c in str(w).strip() if not c.isspace()]
            if chars and all(c in vocab for c in chars):
                return chars   # 字符级词表：字即 piece
            bpe = os.path.join(d, "bpe.model")
            if not os.path.exists(bpe):
                return None
            try:
                import sentencepiece as spm
                sp = spm.SentencePieceProcessor(model_file=bpe)
                ps = sp.encode(str(w).strip(), out_type=str)
                return ps if ps and all(p in vocab for p in ps) else None
            except Exception as exc:
                logger.info("hotword bpe encode failed (%s): %s", w, exc)
                return None

        lines: list[str] = []
        for w in self._wake_words:
            ps = _pieces(w)
            if not ps:
                logger.info("hotword drop %r: pieces missing", w)
                continue
            try:
                _boost = os.environ.get("DIGITAL_LIFE_ASR_HOTWORD_BOOST") or "1.0"
            except Exception:
                _boost = "1.0"
            lines.append(" ".join(ps) + " :" + _boost)
        if not lines:
            _warn_hotword_off_once("hotwords empty after encode")
            return None
        try:
            from infrastructure.config import get_project_root
            run_dir = os.path.join(get_project_root(), "var", "run", "asr")
        except Exception:
            run_dir = os.path.join(os.environ.get("L4_HOME", "."), "var", "run", "asr")
        os.makedirs(run_dir, exist_ok=True)
        path = os.path.join(run_dir, "hotwords.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        return path

    def available(self) -> bool:
        if self._broken:
            return False
        try:
            import sherpa_onnx  # noqa: F401
        except Exception:
            return False
        d = self._model_dir()
        if not d:
            return False
        self._hotwords_path = self._ensure_hotwords(d)
        return True

    def _ensure_model(self):
        if self._asr is None:
            import sherpa_onnx
            d = self._model_dir()
            enc = sorted(glob.glob(os.path.join(d, "encoder*.onnx")))
            dec = sorted(glob.glob(os.path.join(d, "decoder*.onnx")))
            join = sorted(glob.glob(os.path.join(d, "joiner*.onnx")))
            # int8 优先（体积/速度；无 int8 变体时回落唯一在场文件）
            enc = [x for x in enc if "int8" in x] or enc
            join = [x for x in join if "int8" in x] or join
            self._asr = sherpa_onnx.OnlineRecognizer.from_transducer(
                tokens=os.path.join(d, "tokens.txt"),
                encoder=enc[0], decoder=dec[0], joiner=join[0],
                decoding_method="modified_beam_search",   # 热词偏置要求
                hotwords_file=self._hotwords_path or "",
                hotwords_score=2.0,
            )
        return self._asr

    def transcribe(self, pcm: bytes | np.ndarray, sr: int) -> str:
        """整段 PCM（int16 bytes 或 float ndarray）→ 文本。

        坑账（2026-12-09 四轮实测定谳，全组合矩阵见当日会话）：流式
        transducer 收尾**必须补 0.66s 尾静音**（官方示例同款）——无尾巴
        尾词重出（「小满满满」）；分块小步 accept 与模型解码 chunk 错位
        →帧重叠叠字；须 sherpa_onnx>=2.0.3（2.0.1 单数 decode_stream
        不消费帧会 CHECK 崩）。"""
        if not self.available():
            return ""
        try:
            if isinstance(pcm, (bytes, bytearray)):
                x = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
            else:
                x = np.asarray(pcm, dtype=np.float32)
            if sr != 16000:
                n = int(len(x) * 16000 / sr)
                idx = np.linspace(0, len(x) - 1, n)
                x = np.interp(idx, np.arange(len(x)), x).astype(np.float32)
                sr = 16000
            asr = self._ensure_model()
            stream = asr.create_stream()
            stream.accept_waveform(sr, x)
            while asr.is_ready(stream):
                asr.decode_stream(stream)
            stream.accept_waveform(sr, np.zeros(int(0.66 * 16000), dtype=np.float32))
            stream.input_finished()
            while asr.is_ready(stream):
                asr.decode_stream(stream)
            return asr.get_result(stream)
        except Exception as exc:
            self._broken = True
            logger.warning("hotword asr transcribe failed: %s", str(exc)[:120])
            return ""


class LocalHotwordStream:
    """值守真流式探针：帧进→partial 即出（2026-12-09 zhp「ASR 一秒都不能卡」）。

    因为：LocalHotwordASR 底下本就是 sherpa OnlineRecognizer（流式模型），
    此前按「攒段→停嘴 0.8s→批量转写」用——说完到上屏 1.8s（20:51 实弹账：
    收口 0.8+转写 0.3+门链 0.7），唤醒判定被收口节奏拖住。真流式=帧进即解，
    partial 含唤醒词当下交棒（边说边上屏+提交）；批量 transcribe 只留给
    SenseVoice 回退档。排干 is_ready 与批量配方同款——分块小步 accept 必须
    每帧排干，否则与解码 chunk 错位叠字。"""

    def __init__(self, asr: "LocalHotwordASR") -> None:
        self._asr = asr
        self._recognizer = None
        self._stream = None
        # 解码器时钟（2026-12-10 唤醒交棒切割点）：已喂本流的总采样数 +
        # 当前 partial 末字的起点时间戳（秒，音频内坐标）。切点用它换算——
        # "这句话本地已经转写到音频第几秒"，云端从那之后的静音处接。
        self.fed_samples = 0
        self.last_token_end_s = 0.0

    def open(self) -> bool:
        """建流（引擎已在 _standby_local_active 探明可用；失败返回 False）。"""
        try:
            self._recognizer = self._asr._ensure_model()
            self._stream = self._recognizer.create_stream()
            return True
        except Exception as exc:
            logger.info("hotword stream open failed: %s", str(exc)[:120])
            self._stream = None
            return False

    @property
    def active(self) -> bool:
        return self._stream is not None

    def feed(self, pcm: bytes) -> str:
        """一帧 int16 PCM 进解码器，返回当前 partial 文本（异常断流返回空串，
        调用方下次 gate 懒重开）。"""
        if self._stream is None:
            return ""
        try:
            x = np.frombuffer(pcm[: len(pcm) // 2 * 2],
                              dtype=np.int16).astype(np.float32) / 32768.0
            if len(x):
                self._stream.accept_waveform(16000, x)
                self.fed_samples += len(x)
                while self._recognizer.is_ready(self._stream):
                    self._recognizer.decode_stream(self._stream)
            # 附带末字时间戳（tokens/timestamps 走 get_result_all；实测时间戳
            # =该字起点，末字终点按 +0.3s/字 估算偏保守——只用于切点，不用
            # 于计费/对账）
            try:
                res = self._recognizer.get_result_all(self._stream)
                toks = list(res.timestamps) if res is not None else []
                if toks:
                    self.last_token_end_s = float(max(toks))
                return (res.text if res is not None else "") or ""
            except Exception:
                return self._recognizer.get_result(self._stream) or ""
        except Exception as exc:
            logger.info("hotword stream feed failed: %s", str(exc)[:120])
            self._stream = None
            return ""

    def reset(self) -> None:
        """丢上下文重开（交棒/背景入账后调用：防旧词残留、partial 无界）。"""
        if self._recognizer is not None:
            try:
                self._stream = self._recognizer.create_stream()
            except Exception:
                self._stream = None
            self.fed_samples = 0
            self.last_token_end_s = 0.0


def _warn_hotword_off_once(reason: str) -> None:
    """热词偏置不可用一次性告警（拦了要告出来；模型本身仍可用）。"""
    global _hotword_off_warned
    if _hotword_off_warned:
        return
    _hotword_off_warned = True
    try:
        logger.warning("local hotword off: %s", reason)
        from infrastructure.observability.alerts import report_alert
        report_alert("standby_hotword_off",
                     f"值守本地热词偏置不可用（{reason}）——转写可能写不出"
                     "正式唤醒词（小马≠小满），唤醒判定层同音网仍在兜底")
    except Exception:
        pass


_hotword_off_warned = False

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
