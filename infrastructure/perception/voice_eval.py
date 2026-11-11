# -*- coding: utf-8 -*-
"""声纹评测集（2026-11-02 zhp："要构建评测集，对比效果到什么程度了，而不是
做了就做了"）——声纹门禁/注意力门的量化验收，不是"修了就算好"。

数据集（var/eval/voiceprint/，运行数据不入 git）：
- user_clean.raw   本人语音（页面"录本人样本"念固定文本 ~35s）
- noise.raw        环境噪声（可选，炒菜/电视 ~15s；缺省用冒充者人声当干扰）
- impostors.json   多音色 TTS 合成的旁人句（服务端生成）

评测口径（与线上判定同源）：
- TAR  True Accept Rate   本人句 sim ≥ 阈值（注意力门放行）比例
- FAR  False Accept Rate  冒充者句 sim ≥ 阈值（误放行）比例
- SNR 梯度（20/10/5/0 dB）量化嘈杂环境衰减——今早事故（本人 sim 0.15-0.42
  全 UNKNOWN）就是 0-10dB 区间的形态
- 旧机制对比：单质心（=锚点均值，EMA 时代的静态形态）vs 锚点集 max——
  同一数据双跑。EMA 时间冲刷无法离线重演，静态差值是保守下界。

档案只读：直接 profile.similarity()，绝不走 identify（有锚点收纳副作用，
评测不能污染真实档案）。
"""
from __future__ import annotations

import io
import json
import logging
import threading
import time
import wave
from pathlib import Path
from typing import Any, Callable

import numpy as np

logger = logging.getLogger(__name__)

_SR = 16000  # 评测音频统一 16k/16bit/mono（与 embed 同源）

# ── 数据集 ──

# 本人录音提词（约 35s，10 句上下——切句后样本量够统计）
EVAL_SCRIPT_USER = (
    "你好小满，我现在录一段声纹评测样本。"
    "今天天气不错，我把窗户开了一会儿。"
    "中午吃了饺子，是白菜猪肉馅的。"
    "下午我打算把那份报告再改一遍。"
    "项目进度还算顺利，就是接口联调慢了一点。"
    "晚上想看点书，最近在读一本讲系统的书。"
    "对了，明天早上九点有个会，记得提醒我。"
    "我觉得这个方案还可以再优化一下。"
    "北京的秋天很短，一转眼就冷了。"
    "好了，就说这么多，我去忙了。"
)

# 冒充者句表（贴真实场景：旁边有人在聊工作/日常）
EVAL_SCRIPT_IMPOSTOR = [
    "你看到那个新发的框架了吗？",
    "这个流程跑下来大概要十分钟。",
    "我觉得接口还是有点慢，得再压一压。",
    "中午去哪家吃？老地方还是换一个？",
    "把整体的结果发到我飞书上面去，好吧？",
    "这个数据昨天就已经出库了。",
    "下周三之前应该能上线第一版。",
    "你把联络关系给我理清楚，行不行？",
]

# 冒充者音色（多音色=多个"不同的人"；合成失败自动跳过）
IMPOSTOR_VOICES = (
    "doubao:zh_female_cancan_uranus_bigtts",
)

# 阈值扫描表（工作点校准用；0.45=线上现行）
THRESHOLDS = (0.30, 0.35, 0.40, 0.45, 0.50, 0.55, 0.60)
# SNR 梯度（dB）：干净 + 噪声混合衰减曲线
SNR_STEPS_DB = (20.0, 10.0, 5.0, 0.0)


def eval_dir() -> Path:
    from infrastructure.config import get_project_root

    return get_project_root() / "var" / "eval" / "voiceprint"


# ── 纯函数（全部可单测） ─────────────────────────────────────────


def wav_to_pcm16k(wav_bytes: bytes) -> bytes:
    """WAV → 16k/16bit/mono PCM（任意采样率线性重采样）。

    与 web_voice.push_tts_audio 的回声基准同款逻辑（24k 当 16k 喂会把
    基频扭曲成内容噪声的坑，见 2026-11-01 实测）。
    """
    with wave.open(io.BytesIO(wav_bytes)) as w:
        rate = w.getframerate()
        pcm = w.readframes(w.getnframes())
    x = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
    if rate != _SR and x.size:
        n = int(len(x) * _SR / rate)
        x = np.interp(np.linspace(0, len(x) - 1, n), np.arange(len(x)), x)
    return x.astype(np.int16).tobytes()


def split_sentences(pcm: bytes, *, min_s: float = 0.8, max_s: float = 6.0,
                    gap_s: float = 0.4) -> list[bytes]:
    """按 VAD 把长录音切成评测句（≥min_s 的人声段；段间 <gap_s 合并；
    >max_s 截断）。VAD 不可用回退固定 3s 窗。"""
    samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
    if samples.size < _SR:
        return []
    from infrastructure.perception.vad import SpeechVAD

    vad = SpeechVAD()
    win = 512
    segs: list[tuple[int, int]] = []
    start: int | None = None
    silence_run = 0
    for i in range(0, samples.size - win + 1, win):
        is_speech = vad.feed((samples[i:i + win] * 32768).astype(np.int16).tobytes())
        if is_speech is None:  # VAD 不可用 → 固定窗
            step = 3 * _SR
            return [pcm[o:o + step * 2] for o in range(0, len(pcm) - step * 2, step * 2)]
        if is_speech:
            if start is None:
                start = i
            silence_run = 0
        elif start is not None:
            silence_run += win
            if silence_run >= gap_s * _SR:
                segs.append((start, i + win - silence_run))
                start = None
    if start is not None:
        segs.append((start, samples.size))
    out: list[bytes] = []
    for s, e in segs:
        e = min(e, s + int(max_s * _SR))
        if e - s >= int(min_s * _SR):
            out.append((samples[s:e] * 32768).astype(np.int16).tobytes())
    return out


def mix_noise(pcm: bytes, noise: bytes, snr_db: float, *, seed: int = 7) -> bytes:
    """按目标 SNR 把噪声混进语音（噪声循环铺满、随机相位起点）。"""
    x = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
    n = np.frombuffer(noise, dtype=np.int16).astype(np.float32)
    if x.size == 0:
        return pcm
    if n.size == 0:
        return pcm
    rng = np.random.default_rng(seed)
    if n.size < x.size:
        reps = int(np.ceil(x.size / n.size))
        n = np.tile(n, reps)
    off = int(rng.integers(0, max(1, n.size - x.size + 1)))
    n = n[off:off + x.size]
    px = float(np.mean(x ** 2)) or 1e-9
    pn = float(np.mean(n ** 2)) or 1e-9
    target = px / (10 ** (snr_db / 10.0))
    n = n * float(np.sqrt(target / pn))
    y = x + n
    peak = float(np.max(np.abs(y)))
    if peak > 32767:
        y = y * (32767.0 / peak)
    return y.astype(np.int16).tobytes()


def cosine(a: "np.ndarray", b: "np.ndarray") -> float:
    a = np.asarray(a, dtype=np.float32).flatten()
    b = np.asarray(b, dtype=np.float32).flatten()
    na, nb = float(np.linalg.norm(a)), float(np.linalg.norm(b))
    if na <= 0 or nb <= 0:
        return 0.0
    return float(np.dot(a, b) / (na * nb))


# ── 标准评测集（业界标尺，L0 层） ────────────────────────────────
#
# trial 文件通用格式（VoxCeleb veri_test2 / CN-Celeb eval protocol /
# 3D-Speaker test 同构）：每行 "label path1 path2"（label 1=同人 0=异人）。
# 音频放 var/eval/voiceprint/trials/data/<path>，trial 表放
# var/eval/voiceprint/trials/trial.txt → 跑评测自动附带 L0 节：
# 我们的 embed 管线在该标准集上的 EER vs 论文官方数字——管线装没装错
# 一测便知（sherpa-onnx ONNX 推理/采样率/余弦任何一环错都会 EER 爆表）。
#
# 论文基线（ERes2NetV2，3D-Speaker 官方结果表 2024）：
STANDARD_REFERENCES = {
    "cnceleb": "6.14%", "3d-speaker": "6.52%", "voxceleb1-o": "0.61%",
}


def compute_eer(scores: list[float], labels: list[int]) -> tuple[float | None, float]:
    """标准 EER（等错误率）+ 对应工作点阈值。scores/labels 空 → (None, 0)。

    实现：按唯一分数值降序扫阈值（同分样本同桶一起过线——逐样本走会把
    同分拆成多步造成假交点），FAR（异人过线）与 FRR（同人没过线）的交点
    线性插值——NIST/VoxSRC 报 EER 的通行算法。
    """
    if not scores or not labels or len(scores) != len(labels):
        return None, 0.0
    n_tgt = sum(1 for x in labels if x)
    n_non = len(labels) - n_tgt
    if n_tgt == 0 or n_non == 0:
        return None, 0.0
    srt = sorted(zip(scores, labels), key=lambda x: -x[0])
    tp = 0
    fp = 0
    prev_fpr, prev_fnr, prev_th = 0.0, 1.0, float(srt[0][0]) + 1e-9
    i = 0
    n = len(srt)
    while i < n:
        th = float(srt[i][0])
        while i < n and float(srt[i][0]) == th:
            if srt[i][1]:
                tp += 1
            else:
                fp += 1
            i += 1
        fpr = fp / n_non
        fnr = 1 - tp / n_tgt
        if fpr >= fnr:
            if fpr == fnr:
                return fpr, th
            d_prev = prev_fnr - prev_fpr   # 上一步 FRR-FAR > 0
            d_now = fpr - fnr              # 本步 FAR-FRR >= 0
            t = d_prev / (d_prev + d_now) if (d_prev + d_now) > 0 else 0.0
            eer = prev_fpr + t * (fpr - prev_fpr)
            return eer, prev_th + t * (th - prev_th)
        prev_fpr, prev_fnr, prev_th = fpr, fnr, th
    return prev_fpr, prev_th


def run_standard_trials(instance_id: str, progress: "Callable[[str], None]" = lambda m: None
                        ) -> dict[str, Any] | None:
    """L0 业界标尺：官方 trial 对 → 我们的 embed 管线 → EER。

    目录约定 var/eval/voiceprint/trials/{trial.txt, data/...}。
    每条音频只 embed 一次（trial 对共享 utterance，缓存复用）。
    """
    root = eval_dir() / "trials"
    trial_file = root / "trial.txt"
    if not trial_file.exists():
        return None
    from infrastructure.perception.voiceprint import embed

    pairs: list[tuple[int, str, str]] = []
    for line in trial_file.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) != 3:
            continue
        lab = 1 if parts[0] in ("1", "target") else 0
        pairs.append((lab, parts[1], parts[2]))
    if not pairs:
        return None

    cache: list[tuple[str, "np.ndarray"]] = []

    def get_emb(rel: str):
        for k, v in cache:
            if k == rel:
                return v
        path = root / "data" / rel
        if not path.exists():
            path = root / rel  # 允许 trial 表里直接写相对 trials/ 的路径
        if not path.exists():
            return None
        wav = path.read_bytes()
        if wav[:2] == b"RIFF":
            wav = wav_to_pcm16k(wav)
        emb = embed(wav)
        if emb is not None and len(cache) < 20000:
            cache.append((rel, emb))
        return emb

    scores: list[float] = []
    labels: list[int] = []
    done = 0
    for lab, p1, p2 in pairs:
        done += 1
        if done % 200 == 0:
            progress(f"标准 trial {done}/{len(pairs)}")
        a, b = get_emb(p1), get_emb(p2)
        if a is None or b is None:
            continue  # 音频缺失的对跳过（报告里给实际参与数）
        scores.append(cosine(a, b))
        labels.append(lab)
    if len(scores) < 50:
        return {"error": f"有效 trial 对仅 {len(scores)}（音频缺失或 trial 表空）"}
    eer, th = compute_eer(scores, labels)
    return {
        "n_trials": len(scores),
        "n_missing": len(pairs) - len(scores),
        "eer": round(eer, 4) if eer is not None else None,
        "eer_threshold": round(th, 3),
        # 参考基线（ERes2NetV2 官方数字；CN-Celeb/3D-Speaker 中文野外
        # 最强模型也有 ~6% EER——0.45 工作点按此校准期望）
        "reference": STANDARD_REFERENCES,
    }


def rate_at(sims: list[float], threshold: float) -> float:
    """sim ≥ threshold 的比例（TAR/FAR 共用）。空列表返回 0。"""
    if not sims:
        return 0.0
    return sum(1 for s in sims if s >= threshold) / len(sims)


# ── 数据集构建与评测流程 ─────────────────────────────────────────


def dataset_status() -> dict[str, Any]:
    d = eval_dir()
    user = d / "user_clean.raw"
    noise = d / "noise.raw"
    other = d / "other.raw"
    imp = d / "impostors.json"
    out: dict[str, Any] = {
        "user_samples": 0, "user_seconds": 0.0,
        "has_noise": noise.exists(), "impostor_count": 0,
        "has_other": other.exists(), "other_seconds": 0.0,
        "labels": 0,
    }
    if user.exists():
        raw = user.read_bytes()
        out["user_seconds"] = round(len(raw) / (_SR * 2), 1)
        try:
            out["user_samples"] = len(split_sentences(raw))
        except Exception:
            out["user_samples"] = 0
    if other.exists():
        out["other_seconds"] = round(other.stat().st_size / (_SR * 2), 1)
    if imp.exists():
        try:
            out["impostor_count"] = len(json.loads(imp.read_text(encoding="utf-8")))
        except Exception:
            pass
    lab = d / "labels.jsonl"
    if lab.exists():
        out["labels"] = sum(1 for _ in lab.open(encoding="utf-8"))
    return out


def add_label(payload: dict[str, Any]) -> bool:
    """线上标注回流（L3 标准答案的唯一来源）：对话流里的纠错按钮写入。

    每条 = 真实会话的一句判定 + 用户人工确认"到底是谁说的"。报告的
    online_feedback 节据此算真实误拦率/识别不准率——合成数据算不出的数。
    """
    rec = {
        "ts": time.time(),
        "text": str(payload.get("text") or "")[:200],
        "sim": payload.get("sim"),
        "speaker": str(payload.get("speaker") or "")[:40],
        "judged": str(payload.get("judged") or ""),   # blocked | passed_unknown
        "is_user": bool(payload.get("is_user")),
    }
    if not rec["text"]:
        return False
    d = eval_dir()
    d.mkdir(parents=True, exist_ok=True)
    with (d / "labels.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return True


def _online_feedback_section() -> dict[str, Any] | None:
    """从 labels.jsonl 算线上真实指标（无标注返回 None）。"""
    lab = eval_dir() / "labels.jsonl"
    if not lab.exists():
        return None
    rows: list[dict[str, Any]] = []
    for line in lab.read_text(encoding="utf-8").splitlines():
        try:
            rows.append(json.loads(line))
        except Exception:
            continue
    if not rows:
        return None
    blocked = [r for r in rows if r.get("judged") == "blocked"]
    passed = [r for r in rows if r.get("judged") == "passed_unknown"]
    # 误拦：被拦的其实是用户（注意力门最痛的错误——他不喊名字就没反应）
    wrongly_blocked = [r for r in blocked if r.get("is_user")]
    # 用户未被认出：进对话了但被判"未知"（识别不准；靠点名/anyone 模式进来的）
    user_unrecognized = [r for r in passed if r.get("is_user")]
    user_sims = [float(r["sim"]) for r in rows
                 if r.get("is_user") and isinstance(r.get("sim"), (int, float))]
    other_sims = [float(r["sim"]) for r in rows
                  if not r.get("is_user") and isinstance(r.get("sim"), (int, float))]
    return {
        "n_labeled": len(rows),
        "n_blocked": len(blocked), "n_passed_unknown": len(passed),
        "wrongly_blocked": len(wrongly_blocked),
        "wrongly_blocked_rate": round(len(wrongly_blocked) / len(blocked), 3) if blocked else None,
        "user_unrecognized": len(user_unrecognized),
        "user_unrecognized_rate": round(len(user_unrecognized) / len(passed), 3) if passed else None,
        "user_sim_mean": round(sum(user_sims) / len(user_sims), 3) if user_sims else None,
        "other_sim_mean": round(sum(other_sims) / len(other_sims), 3) if other_sims else None,
    }


def _synth_impostors(instance_id: str, progress: Callable[[str], None]) -> list[dict]:
    """多音色合成冒充者句（服务端直拿 WAV → 16k PCM，不走播放队列）。"""
    from infrastructure.perception.voice_output import _synth_one

    out: list[dict] = []
    for vi, voice in enumerate(IMPOSTOR_VOICES):
        for text in EVAL_SCRIPT_IMPOSTOR:
            try:
                wav, _ext = _synth_one(text, voice, "+0%", 2, instance_id or "")
                pcm = wav_to_pcm16k(wav)
                if len(pcm) >= _SR:  # ≥1s
                    out.append({"voice": voice, "text": text, "pcm_b64_len": len(pcm)})
                    with (eval_dir() / "impostors.raw").open("ab") as f:
                        f.write(pcm)
                else:
                    out.append({"voice": voice, "text": text, "pcm_b64_len": 0})
            except Exception as exc:
                logger.warning("eval impostor synth failed (%s): %s", voice, exc)
        progress(f"冒充者合成 {vi + 1}/{len(IMPOSTOR_VOICES)} 音色")
    return out


class VoiceprintEvaluator:
    """一次评测 = 读数据集 → 变体生成 → 逐句嵌入 → 双机制指标 → 报告。

    线程模型：start() 拉后台线程；report() 随时可查（progress/report 字段）。
    """

    def __init__(self, instance_id: str) -> None:
        self.instance_id = instance_id
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self.state = "idle"  # idle | running | done | error
        self.progress = ""
        self.error = ""
        self.report: dict[str, Any] | None = None
        self._started_at = 0.0

    def start(self, *, regenerate_impostors: bool = False) -> bool:
        with self._lock:
            if self.state == "running":
                return False
            self.state = "running"
            self.progress = "启动…"
            self.error = ""
            self.report = None
            self._started_at = time.time()
        self._thread = threading.Thread(
            target=self._run, args=(regenerate_impostors,), daemon=True
        )
        self._thread.start()
        return True

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "state": self.state,
                "progress": self.progress,
                "error": self.error,
                "elapsed_s": round(time.time() - self._started_at, 1)
                if self._started_at else 0.0,
                "report": self.report,
            }

    # ── 内部 ──

    def _set(self, **kw: Any) -> None:
        with self._lock:
            for k, v in kw.items():
                setattr(self, k, v)

    def _run(self, regenerate: bool) -> None:
        try:
            self._run_inner(regenerate)
            self._set(state="done", progress="完成")
        except Exception as exc:
            logger.exception("voiceprint eval failed")
            self._set(state="error", error=str(exc)[:300])
        finally:
            self._set(progress=f"{self.progress}（{round(time.time() - self._started_at, 1)}s）")

    def _run_inner(self, regenerate: bool) -> None:
        from infrastructure.perception.speaker_registry import get_speaker_registry
        from infrastructure.perception.voiceprint import embed

        d = eval_dir()
        d.mkdir(parents=True, exist_ok=True)

        # ① 档案（只读；未重建时 anchors=[旧质心]——报告会带档案体检）
        reg = get_speaker_registry(self.instance_id)
        prof = reg.get_user_profile()
        if prof is None or not prof.anchors:
            raise RuntimeError("用户声纹档案不存在——先喊「注册」重建档案再评测")
        anchors = [np.asarray(a, dtype=np.float32) for a in prof.anchors]
        centroid = np.asarray(prof.centroid, dtype=np.float32) if prof.centroid is not None else None
        self._set(progress="档案就绪")

        # ② 本人样本先查（快速失败：合成冒充者要 1-2 分钟，别白跑）
        user_raw = (d / "user_clean.raw").read_bytes() if (d / "user_clean.raw").exists() else b""
        if not user_raw:
            raise RuntimeError("缺本人样本——设置抽屉「录本人样本」（念提词 ~35s）")
        user_sents = split_sentences(user_raw)
        if len(user_sents) < 3:
            raise RuntimeError(f"本人样本切句仅 {len(user_sents)} 句（要 ≥3）——重录，念满提词")

        # ③ 冒充者（首次/重生成时合成；否则复用）
        imp_raw = d / "impostors.raw"
        if regenerate or not imp_raw.exists():
            imp_raw.write_bytes(b"")
            # 清旧 manifest
            (d / "impostors.json").unlink(missing_ok=True)
            manifest = _synth_impostors(self.instance_id, lambda m: self._set(progress=m))
            (d / "impostors.json").write_text(
                json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        imp_pcm = imp_raw.read_bytes()
        noise_raw = (d / "noise.raw").read_bytes() if (d / "noise.raw").exists() else imp_pcm
        if not noise_raw:
            raise RuntimeError("缺噪声源——录环境噪声，或先生成冒充者人声")

        def sims_of(segments: list[bytes]) -> tuple[list[float], list[float]]:
            """逐句嵌入 → (锚点集 max 相似度, 质心相似度) 两组。"""
            sa: list[float] = []
            sc: list[float] = []
            for seg in segments:
                e = embed(seg)
                if e is None:
                    continue
                sa.append(max(float(np.dot(
                    e / (np.linalg.norm(e) + 1e-9), a)) for a in anchors))
                if centroid is not None:
                    sc.append(cosine(e, centroid))
            return sa, sc

        self._set(progress="评测本人句（干净）")
        rows_snr: list[dict[str, Any]] = []
        tar_clean_a, tar_clean_c = sims_of(user_sents)
        rows_snr.append({
            "snr_db": None, "n": len(tar_clean_a),
            "tar_anchor": round(rate_at(tar_clean_a, 0.45), 3),
            "tar_centroid": round(rate_at(tar_clean_c, 0.45), 3),
            "mean_sim_anchor": round(float(np.mean(tar_clean_a)), 3) if tar_clean_a else 0,
            "mean_sim_centroid": round(float(np.mean(tar_clean_c)), 3) if tar_clean_c else 0,
        })
        for snr in SNR_STEPS_DB:
            self._set(progress=f"评测本人句（{snr:g}dB 嘈杂）")
            variants = [mix_noise(s, noise_raw, snr, seed=i) for i, s in enumerate(user_sents)]
            va, vc = sims_of(variants)
            rows_snr.append({
                "snr_db": snr, "n": len(va),
                "tar_anchor": round(rate_at(va, 0.45), 3),
                "tar_centroid": round(rate_at(vc, 0.45), 3),
                "mean_sim_anchor": round(float(np.mean(va)), 3) if va else 0,
                "mean_sim_centroid": round(float(np.mean(vc)), 3) if vc else 0,
            })

        # ④ 冒充者：真人（other.raw，L2 真数据）+ TTS（L1 受控）
        self._set(progress="评测冒充者句")
        imp_sents = split_sentences(imp_pcm) or [imp_pcm[i:i + 4 * _SR * 2]
                                                 for i in range(0, len(imp_pcm) - 4 * _SR * 2, 4 * _SR * 2)]
        far_clean_a, _ = sims_of(imp_sents)
        far_noise_a, _ = sims_of(
            [mix_noise(s, noise_raw, 10.0, seed=100 + i) for i, s in enumerate(imp_sents)])
        # 真人冒充者（真分布——TTS 冒充者偏干净规整，FAR 会偏乐观）
        other_raw = (d / "other.raw").read_bytes() if (d / "other.raw").exists() else b""
        other_sents = split_sentences(other_raw) if other_raw else []
        far_real_a, _ = sims_of(other_sents) if other_sents else ([], [])

        # ⑤ 阈值扫描（干净 + 10dB 合并的本人/冒充者分布）
        user_noisy_a: list[float] = []
        for snr in (10.0, 5.0):
            user_noisy_a.extend(
                sims_of([mix_noise(s, noise_raw, snr, seed=200 + i)
                         for i, s in enumerate(user_sents)])[0])
        th_rows = []
        for th in THRESHOLDS:
            th_rows.append({
                "threshold": th,
                "tar_clean": round(rate_at(tar_clean_a, th), 3),
                "tar_noisy": round(rate_at(user_noisy_a, th), 3),
                "far": round(rate_at(far_clean_a, th), 3),
            })

        # ⑥ 结论
        verdict = (
            f"锚点集：干净 TAR {rows_snr[0]['tar_anchor']:.0%}，0dB TAR "
            f"{rows_snr[-1]['tar_anchor']:.0%}，冒充者 FAR "
            f"{rate_at(far_clean_a, 0.45):.0%}（阈值 0.45）；"
            f"旧质心同数据 TAR {rows_snr[0]['tar_centroid']:.0%}/"
            f"{rows_snr[-1]['tar_centroid']:.0%}"
        )
        self.report = {
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "instance": self.instance_id,
            "profile": {
                "speaker_id": prof.speaker_id, "label": prof.label,
                "anchors": len(anchors), "count": prof.count,
                "note": "anchors=1 多为旧质心迁移档，建议喊「注册」重建后再评",
            },
            "dataset": dataset_status(),
            "snr_curve": rows_snr,
            "threshold_scan": th_rows,
            "impostor": {
                "n_tts": len(far_clean_a),
                "far_clean@0.45": round(rate_at(far_clean_a, 0.45), 3),
                "far_noisy10db@0.45": round(rate_at(far_noise_a, 0.45), 3),
                "n_real": len(far_real_a),
                "far_real@0.45": round(rate_at(far_real_a, 0.45), 3)
                if far_real_a else None,
                "note": "far_real=真人冒充者（缺则只测了 TTS 冒充者，FAR 偏乐观）",
            },
            "online_feedback": _online_feedback_section(),
            "standard_benchmark": run_standard_trials(
                self.instance_id, lambda m: self._set(progress=m)),
            "verdict": verdict,
        }


_evaluators: dict[str, VoiceprintEvaluator] = {}
_eval_lock = threading.Lock()


def get_evaluator(instance_id: str) -> VoiceprintEvaluator:
    with _eval_lock:
        if instance_id not in _evaluators:
            _evaluators[instance_id] = VoiceprintEvaluator(instance_id)
        return _evaluators[instance_id]
