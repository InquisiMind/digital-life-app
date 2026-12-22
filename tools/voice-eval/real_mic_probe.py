# -*- coding: utf-8 -*-
"""真机声纹体检（2026-12-16 zhp：声纹区分「分得开吗」——先量再建）。

回答一个问题：在**日常那台设备的麦克风链路**上，声纹模型能不能把「我」和
「旁人」分开。mech_bench_*.py 在公开数据集上证明的是管线没装错（机制评测）；
这里量的是另一半——实例验收。旧声纹门禁弃用的根因之一，就是阈值从没在
真实采集条件下量过（当时评测的「旁人」是多音色 TTS，不是同一间屋里的真人）。

输入四类录音，每类可给多个文件（按文件名排序当作时间先后）：
  --me      只有我说话（必需）      --other   只有旁人说话（必需）
  --turns   我和旁人轮流说（可选）   --overlap 我和旁人同时说（可选）

录音建议走产品自己的链路：系统设置「语音 · 上行音频留底」（infrastructure/
perception/asr_tap.py，开关落 config/local.yaml 的 perception.stream_asr.tap）
存的就是回声消除之后、真正送去识别的那路声音（16k/16bit/单声道；一条云端流
一串文件，-p001、-p002 … 按时间先后，不自动删）。别的录音也能用：WAV 直接读，
其余格式转码（macOS 用系统自带 afconvert，别处用 ffmpeg）。

做法：Silero VAD 按停顿切句 → 每句提声纹 → 「我」「旁人」各用**前 3 句**建档，
其余句子当考题。每个模型把整套题各做一遍，默认跑产品在用的 ERes2NetV2，
`--model` 可再加对照模型（同一段音频不用重录）。归堆另量：不知道任何人
是谁，只按声音像不像把整场句子分堆（平均连接的凝聚聚类，说话人分段里的
标准做法），外加最朴素的「边听边归」做对照。

产出（--out 目录，缺省 var/eval/real_mic_probe/runs/<时间>/）：
  report.txt   人读的报告（各节口径见 README）
  report.json  全部数字 + 逐句分数
  segments/    切出来的每一句音频——判错的句子可以直接点开听

用法（仓库根目录）：
  .venv/bin/python tools/voice-eval/real_mic_probe.py \\
      --me me-1.wav me-2.wav --other other-1.wav \\
      [--turns turns.wav] [--overlap overlap.wav] \\
      [--model var/eval/real_mic_probe/models/<对照模型>.onnx ...]
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import wave
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

import numpy as np

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

SR = 16000
WINDOW = 512                      # Silero 窗口（32ms @16k），与 perception/vad.py 同
ROLES = ("me", "other", "turns", "overlap")
ROLE_LABEL = {"me": "我", "other": "旁人", "turns": "轮流说", "overlap": "同时说"}
LABELED_ROLES = ("me", "other")
AUDIO_SUFFIXES = (".wav", ".m4a", ".aiff", ".aif", ".mp3", ".flac", ".caf", ".aac")

ENROLL_SIZES = (1, 3, 5)          # 用前几句建档
PRIMARY_ENROLL = 3                # 主口径
MIN_TEST = 10                     # 每边考题少于此数不下结论
PRODUCT_THRESHOLD = 0.45          # 产品旧判定线，仅作参照
MARGIN_BANDS = (0.05, 0.10, 0.15, 0.20)   # 「拿不准」带的宽度（分差绝对值）
DURATION_BUCKETS = ((0.5, 1.5), (1.5, 3.0), (3.0, 6.0), (6.0, float("inf")))
CLUSTER_THETAS = (0.45, 0.55, 0.65)
CLUSTER_DETAIL_THETA = 0.55       # 归堆明细表用这条线（与旧临时聚类同值）
TIMELINE_BAND = 0.10              # 「和两个人的分数差不多」的宽度（分差绝对值）
MAX_LISTED_ERRORS = 20

VERDICT_CLEAR, VERDICT_FAIR, VERDICT_POOR = "分得开", "勉强", "分不开"
VERDICT_RULES = (
    f"判读线（我定的，可议）：和我、和旁人各比一次取更像的那个，判错 ≤5% 且"
    f"我的话被最严线拦 ≤10% = {VERDICT_CLEAR}；判错 ≤15% 且被拦 ≤30% = {VERDICT_FAIR}；"
    f"其余 = {VERDICT_POOR}"
)


class ProbeError(Exception):
    """输入/环境问题：给操作者看的中文说明，不是程序 bug。"""


# ── 数据形状 ───────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Segment:
    """切出来的一句：采样点区间 [start, end)，16k。"""

    role: str
    source: str          # 文件名（不含扩展名）
    index: int           # 该文件内第几句（从 1 起）
    start: int
    end: int
    split: bool          # 长段被等分切开的（边界不是自然停顿）

    @property
    def duration(self) -> float:
        return (self.end - self.start) / SR

    @property
    def tag(self) -> str:
        return f"{ROLE_LABEL[self.role]} {self.source}#{self.index}"

    @property
    def span(self) -> str:
        return f"{_clock(self.start / SR)}~{_clock(self.end / SR)}"

    def wav_name(self) -> str:
        return (f"{self.role}-{self.source}-{self.index:03d}-"
                f"{self.start / SR:.1f}-{self.end / SR:.1f}.wav")


@dataclass(frozen=True)
class Embedded:
    seg: Segment
    emb: np.ndarray


@dataclass(frozen=True)
class Scored:
    """一句考题对着两个档案的分数。a=像我的程度，b=像旁人的程度。"""

    seg: Segment
    a: float
    b: float


@dataclass(frozen=True)
class Run:
    """一次「前 k 句建档、其余当考题」的安排。"""

    k: int
    anchors: dict[str, list[np.ndarray]]          # role → 建档句的指纹
    test: dict[str, list[Scored]]                 # role → 考题


# ── 纯函数（可单测，不碰模型）──────────────────────────────────────────────


def _frames(seconds: float) -> int:
    return max(1, int(round(seconds * SR / WINDOW)))


def merge_regions(flags: np.ndarray, *, gap: int) -> list[tuple[int, int]]:
    """逐帧「是不是人声」→ 人声段 [(起帧, 止帧)]：段间静音不超过 gap 帧就并成一段。"""
    out: list[tuple[int, int]] = []
    start: int | None = None
    last = -1
    for i, on in enumerate(flags):
        if on:
            if start is None:
                start = i
            last = i
        elif start is not None and i - last > gap:
            out.append((start, last + 1))
            start = None
    if start is not None:
        out.append((start, last + 1))
    return out


def cut_regions(
    regions: Sequence[tuple[int, int]], *, min_len: int, max_len: int,
) -> tuple[list[tuple[int, int, bool]], int]:
    """人声段 → (参与打分的句子, 短到被丢弃的段数)。

    句子 = [(起帧, 止帧, 是否等分切开)]。短于 min_len 帧的丢弃——「嗯」「好」
    这类提不出可靠指纹；丢弃数要报出来，真实对话里短应答很多，它们不在考题
    里这件事得让读报告的人知道。长于 max_len 帧的等分成若干段（每段都尽量
    长，不留零头），标 split=True。"""
    out: list[tuple[int, int, bool]] = []
    dropped = 0
    for s, e in regions:
        if e - s < min_len:
            dropped += 1
            continue
        if e - s <= max_len:
            out.append((s, e, False))
            continue
        parts = -(-(e - s) // max_len)
        for j in range(parts):
            a = s + round((e - s) * j / parts)
            b = s + round((e - s) * (j + 1) / parts)
            out.append((a, b, True))
    return out, dropped


def frame_flags(samples: np.ndarray, feed: Callable[[bytes], bool | None]) -> np.ndarray:
    """整段音频按 WINDOW 一窗一窗喂 VAD，返回逐帧人声标记。

    feed = SpeechVAD.feed：返回本窗是否人声；None = VAD 不可用——体检靠它
    切句，不降级（固定窗切句会把停顿混进句子，量出来的不是真实水平）。"""
    out = np.zeros(samples.size // WINDOW, dtype=bool)
    for i in range(out.size):
        flag = feed(samples[i * WINDOW:(i + 1) * WINDOW].tobytes())
        if flag is None:
            raise ProbeError("语音检测不可用（models/vad/silero_vad.onnx 没加载上）")
        out[i] = bool(flag)
    return out


def _unit(v: np.ndarray) -> np.ndarray:
    v = np.asarray(v, dtype=np.float32).flatten()
    n = float(np.linalg.norm(v))
    return v / n if n > 0 else v


def max_cos(emb: np.ndarray, anchors: Sequence[np.ndarray]) -> float:
    """与档案里各句指纹的余弦相似度取最大值（与产品档案 similarity 同口径）。"""
    v = _unit(emb)
    return max(float(np.dot(v, _unit(a))) for a in anchors)


def make_run(me: Sequence[Embedded], other: Sequence[Embedded], k: int) -> Run | None:
    """各用前 k 句建档；任一边没有剩余考题 → None。"""
    if len(me) <= k or len(other) <= k:
        return None
    anchors = {"me": [x.emb for x in me[:k]], "other": [x.emb for x in other[:k]]}
    test = {
        role: [
            Scored(x.seg, max_cos(x.emb, anchors["me"]), max_cos(x.emb, anchors["other"]))
            for x in rows[k:]
        ]
        for role, rows in (("me", me), ("other", other))
    }
    return Run(k=k, anchors=anchors, test=test)


def is_error(s: Scored) -> bool:
    """取更像的那个：我的句子必须 a>b，旁人的句子必须 b>a（平局算错）。"""
    return s.a <= s.b if s.seg.role == "me" else s.b <= s.a


def disc_stats(test_me: Sequence[Scored], test_other: Sequence[Scored]) -> dict[str, Any]:
    """「各比一次取更像的那个」的成绩。margins：对的那一侧为正，判错 ≤0。"""
    rows = list(test_me) + list(test_other)
    margins = [s.a - s.b if s.seg.role == "me" else s.b - s.a for s in rows]
    return {
        "n_me": len(test_me),
        "n_other": len(test_other),
        "err_me": sum(1 for s in test_me if is_error(s)),
        "err_other": sum(1 for s in test_other if is_error(s)),
        "margins": margins,
    }


def verification_stats(test_me: Sequence[Scored], test_other: Sequence[Scored]) -> dict[str, Any]:
    """「只和我的档案比，过线就算我」的成绩（线画在 a 上）。

    strict = 这批旁人考题里最高的 a：线以上的句子里旁人零误收。样本少时
    偏乐观（下一条旁人的话完全可能更高），报告里带这句提醒。"""
    from infrastructure.perception.voice_eval import compute_eer

    genuine = [s.a for s in test_me]
    impostor = [s.a for s in test_other]
    strict = max(impostor) if impostor else None
    eer, eer_threshold = compute_eer(
        genuine + impostor, [1] * len(genuine) + [0] * len(impostor))
    return {
        "strict_threshold": strict,
        "me_blocked_strict": (sum(1 for v in genuine if v < strict)
                              if strict is not None else None),
        # 产品旧判定线上的两边错误数，仅作参照
        "far_product": sum(1 for v in impostor if v >= PRODUCT_THRESHOLD),
        "frr_product": sum(1 for v in genuine if v < PRODUCT_THRESHOLD),
        "eer": eer,
        "eer_threshold": eer_threshold,
    }


def margin_bands(margins: Sequence[float], bands: Sequence[float] = MARGIN_BANDS) -> list[dict[str, Any]]:
    """「拿不准」带：|分差| < band 的句子标成不确定，能盖住多少判错、占多少句子。"""
    errors = [m for m in margins if m <= 0]
    return [
        {
            "band": band,
            "errors_covered": sum(1 for m in errors if abs(m) < band),
            "uncertain": sum(1 for m in margins if abs(m) < band),
        }
        for band in bands
    ]


def duration_rows(test_me: Sequence[Scored], test_other: Sequence[Scored]) -> list[dict[str, Any]]:
    """按时长分档：短句是不是明显变差。"""
    rows = []
    for lo, hi in DURATION_BUCKETS:
        mine = [s for s in test_me if lo <= s.seg.duration < hi]
        theirs = [s for s in test_other if lo <= s.seg.duration < hi]
        rows.append({
            "lo": lo,
            "hi": hi,
            "n_me": len(mine),
            "n_other": len(theirs),
            "me_median": _median([s.a for s in mine]),
            "other_median": _median([s.a for s in theirs]),
            "errors": sum(1 for s in mine + theirs if is_error(s)),
        })
    return rows


def cluster_ahc(embs: Sequence[np.ndarray], theta: float) -> list[int]:
    """整场事后归堆：平均连接的凝聚聚类（说话人分段里的标准做法）。

    每句先自成一堆；反复合并「两堆之间所有句子对的平均相似度」最高且 ≥ theta
    的两堆。要两堆整体都像才并，一句偶然像另一堆不会把两堆粘死。返回每句的
    堆号（按该堆第一句出现的先后，从 1 起）。"""
    n = len(embs)
    if n == 0:
        return []
    unit = np.stack([_unit(e) for e in embs])
    sums = (unit @ unit.T).astype(np.float64)   # sums[i,j] = 两堆间所有句对的相似度之和
    sizes = np.ones(n)
    members: list[list[int] | None] = [[i] for i in range(n)]
    live = list(range(n))
    while len(live) > 1:
        block = sums[np.ix_(live, live)] / np.outer(sizes[live], sizes[live])
        np.fill_diagonal(block, -np.inf)
        p, q = np.unravel_index(int(np.argmax(block)), block.shape)
        if block[p, q] < theta:
            break
        i, j = live[p], live[q]
        if members[j][0] < members[i][0]:      # 并进先出现的那堆，堆号才稳定
            i, j = j, i
        sums[i, :] += sums[j, :]
        sums[:, i] += sums[:, j]
        sizes[i] += sizes[j]
        members[i] = members[i] + members[j]
        members[j] = None
        live.remove(j)
    assign = [0] * n
    kept = sorted((m for m in members if m), key=lambda m: m[0])
    for cid, m in enumerate(kept, 1):
        for t in m:
            assign[t] = cid
    return assign


def cluster_online(embs: Sequence[np.ndarray], theta: float) -> list[int]:
    """最朴素的边听边归：和哪一堆的平均指纹余弦 ≥ theta 就进哪堆，否则新开一堆。

    来一句归一句，平均指纹会随入堆的句子漂。量的是朴素做法的下限，和
    cluster_ahc 对照着看。返回每句的堆号（堆出现的顺序，从 1 起）。"""
    means: list[np.ndarray] = []
    counts: list[int] = []
    assign: list[int] = []
    for emb in embs:
        v = _unit(emb)
        best, hit = 0.0, -1
        for i, m in enumerate(means):
            sim = float(np.dot(v, _unit(m)))
            if sim > best:
                best, hit = sim, i
        if hit < 0 or best < theta:
            means.append(v)
            counts.append(1)
            hit = len(means) - 1
        else:
            counts[hit] += 1
            means[hit] = means[hit] + (v - means[hit]) / counts[hit]
        assign.append(hit + 1)
    return assign


def cluster_purity(assign: Sequence[int], labels: Sequence[str | None]) -> float | None:
    """归堆纯度：有已知身份的句子里，每堆按占多数的身份算「归对」的比例。"""
    pairs = [(a, lab) for a, lab in zip(assign, labels, strict=True) if lab is not None]
    if not pairs:
        return None
    per_cluster: dict[int, Counter[str]] = {}
    for a, lab in pairs:
        per_cluster.setdefault(a, Counter())[lab] += 1
    return sum(c.most_common(1)[0][1] for c in per_cluster.values()) / len(pairs)


def unlabeled_counts(
    rows: Sequence[Scored], strict_me: float, strict_other: float,
    me_low: float | None, other_low: float | None, band: float = TIMELINE_BAND,
) -> dict[str, int]:
    """没录说话人身份的句子（轮流/同时说）分成几类。

    先看「和两个人的分数差多少」：差得少（|a-b| < band）= uncertain，两个人
    声音混在一起时这句话对两个人的分数会掉到中间、彼此接近。差得多再看像
    谁、像得够不够：normal = 过了这个人平时的一成分位（*_low）；degraded =
    像得比平时差（过了最严线但不到一成分位）——混音的另一种表现；neither =
    连最严线都没过。"""
    out = {"uncertain": 0, "me": 0, "me_degraded": 0, "me_neither": 0,
           "other": 0, "other_degraded": 0, "other_neither": 0}
    for s in rows:
        if abs(s.a - s.b) < band:
            out["uncertain"] += 1
        elif s.a > s.b:
            _tally_side(out, "me", s.a, strict_me, me_low)
        else:
            _tally_side(out, "other", s.b, strict_other, other_low)
    return out


def _tally_side(out: dict[str, int], side: str, score: float,
                strict: float, low: float | None) -> None:
    if score < strict:
        out[f"{side}_neither"] += 1
    elif low is None or score >= low:
        out[side] += 1
    else:
        out[f"{side}_degraded"] += 1


def verdict(disc: dict[str, Any], ver: dict[str, Any]) -> str:
    if (disc["n_me"] < MIN_TEST or disc["n_other"] < MIN_TEST
            or ver["me_blocked_strict"] is None):
        return f"样本太少，不下结论（每边考题至少 {MIN_TEST} 句）"
    errors = disc["err_me"] + disc["err_other"]
    err_rate = errors / (disc["n_me"] + disc["n_other"])
    blocked_rate = ver["me_blocked_strict"] / disc["n_me"]
    if err_rate <= 0.05 and blocked_rate <= 0.10:
        return VERDICT_CLEAR
    if err_rate <= 0.15 and blocked_rate <= 0.30:
        return VERDICT_FAIR
    return VERDICT_POOR


def _median(values: Sequence[float]) -> float | None:
    return float(np.median(values)) if len(values) else None


def _percentile(values: Sequence[float], q: float) -> float | None:
    return float(np.percentile(values, q)) if len(values) else None


def _clock(seconds: float) -> str:
    return f"{int(seconds // 60)}:{seconds % 60:04.1f}"


def _bucket_label(lo: float, hi: float) -> str:
    return f"{lo:g}~{hi:g}秒" if hi != float("inf") else f"{lo:g}秒以上"


def _cell(text: str, width: int, *, right: bool = False) -> str:
    """按显示宽度对齐（中文占两格）——报告在终端里才不歪。"""
    shown = sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)
    pad = " " * max(0, width - shown)
    return pad + text if right else text + pad


# ── 一套分析（纯计算，输入已提好指纹的句子）──────────────────────────────


def _pair_stats(left: Sequence[np.ndarray], right: Sequence[np.ndarray]) -> dict[str, Any] | None:
    """两组指纹两两余弦的分布（中位数与一成/九成分位）。同一组时 left is right。"""
    if len(left) < 2 or not right:
        return None
    a = np.stack([_unit(x) for x in left])
    b = a if right is left else np.stack([_unit(x) for x in right])
    sims = (a @ b.T).astype(np.float64)
    if right is left:
        sims = sims[np.triu_indices(len(left), 1)]
    if sims.size == 0:
        return None
    p10, p50, p90 = np.percentile(sims, [10, 50, 90])
    return {"n": int(sims.size), "p10": float(p10), "p50": float(p50), "p90": float(p90)}


def _score_against(rows: Sequence[Embedded], anchors: dict[str, list[np.ndarray]]) -> list[Scored]:
    return [
        Scored(x.seg, max_cos(x.emb, anchors["me"]), max_cos(x.emb, anchors["other"]))
        for x in rows
    ]


def _cross_file_rows(run: Run, by_role: dict[str, list[Embedded]],
                     strict_me: float, strict_other: float) -> list[dict[str, Any]]:
    """跨文件：档案只来自第一个文件，考题只取后面文件里的句子。

    「隔天还认不认得出」的近似——留底文件名就是时间戳，同一个人不同时间
    录的文件自然分开。只有一个文件的角色不出这一行。"""
    rows = []
    for role, strict in (("me", strict_me), ("other", strict_other)):
        own = by_role[role]
        sources = list(dict.fromkeys(x.seg.source for x in own))
        if len(sources) < 2:
            continue
        scored = _score_against([x for x in own if x.seg.source != sources[0]], run.anchors)
        own_score = (lambda s: s.a) if role == "me" else (lambda s: s.b)
        rows.append({
            "role": role,
            "file": sources[0],
            "n": len(scored),
            "errors": sum(1 for s in scored if is_error(s)),
            "blocked": sum(1 for s in scored if own_score(s) < strict),
        })
    return rows


def _timeline(rows: Sequence[Scored]) -> str:
    chars = []
    for s in rows:
        if s.a - s.b >= TIMELINE_BAND:
            chars.append("M")
        elif s.b - s.a >= TIMELINE_BAND:
            chars.append("O")
        else:
            chars.append("?")
    return " ".join("".join(chars[i:i + 30]) for i in range(0, len(chars), 30))


def _error_rows(test_me: Sequence[Scored], test_other: Sequence[Scored],
                strict_me: float | None) -> list[dict[str, Any]]:
    """主口径下判错的句子：认错了人 + 被最严线拦下的我的话（同句只列一次）。"""
    out: dict[tuple[str, int, int], dict[str, Any]] = {}
    for s in test_me + test_other:
        reasons = []
        if is_error(s):
            reasons.append("认成了旁人" if s.seg.role == "me" else "认成了我")
        if s.seg.role == "me" and strict_me is not None and s.a < strict_me:
            reasons.append("被最严线拦下")
        if reasons:
            key = (s.seg.source, s.seg.index, s.seg.start)
            out[key] = {"seg": s.seg, "a": s.a, "b": s.b, "why": "；".join(reasons)}
    ordered = sorted(out.values(), key=lambda r: (r["seg"].role != "me", r["seg"].source,
                                                  r["seg"].start))
    return ordered


def _scored_json(s: Scored) -> dict[str, Any]:
    return {"source": s.seg.source, "index": s.seg.index, "start": round(s.seg.start / SR, 2),
            "end": round(s.seg.end / SR, 2), "split": s.seg.split, "a": round(s.a, 4),
            "b": round(s.b, 4)}


def _cluster_row(assign: Sequence[int], theta: float, roles: Sequence[str],
                 labeled: Sequence[str | None], *, detail: bool) -> dict[str, Any]:
    row: dict[str, Any] = {"theta": theta, "n": len(set(assign)),
                           "purity": cluster_purity(assign, labeled)}
    if detail:
        counts: dict[int, Counter[str]] = {}
        for a, role in zip(assign, roles, strict=True):
            counts.setdefault(a, Counter())[role] += 1
        table = [{"cluster": a, **{role: c[role] for role in ROLES}} for a, c in counts.items()]
        row["detail"] = sorted(
            table, key=lambda r: (-sum(r[role] for role in ROLES), r["cluster"]))[:8]
    return row


def analyze(by_role: dict[str, list[Embedded]]) -> dict[str, Any]:
    """对一个模型跑整套题。by_role：四类录音里提好指纹的句子（可缺后两类）。"""
    me, other = by_role["me"], by_role["other"]
    runs: dict[int, dict[str, Any]] = {}
    for k in ENROLL_SIZES:
        run = make_run(me, other, k)
        if run is None:
            continue
        test_me, test_other = run.test["me"], run.test["other"]
        disc = disc_stats(test_me, test_other)
        ver = verification_stats(test_me, test_other)
        entry: dict[str, Any] = {
            "k": k,
            "n_me": disc["n_me"],
            "n_other": disc["n_other"],
            "n_test": disc["n_me"] + disc["n_other"],
            "err_me": disc["err_me"],
            "err_other": disc["err_other"],
            "errors": disc["err_me"] + disc["err_other"],
            "strict_threshold": ver["strict_threshold"],
            "me_blocked_strict": ver["me_blocked_strict"],
            "verdict": verdict(disc, ver),
        }
        if k == PRIMARY_ENROLL:
            strict_me = ver["strict_threshold"]
            strict_other = max((s.b for s in test_me), default=None)
            # 这两个人平时最差像到什么程度（考题的一成分位）——「像得比平时差」的参照
            me_low = _percentile([s.a for s in test_me], 10)
            other_low = _percentile([s.b for s in test_other], 10)
            unlabeled: dict[str, Any] = {}
            for role in ("turns", "overlap"):
                rows = _score_against(by_role.get(role, []), run.anchors)
                unlabeled[role] = {
                    "timeline": _timeline(rows),
                    "counts": (unlabeled_counts(rows, strict_me, strict_other, me_low, other_low)
                               if rows and strict_me is not None and strict_other is not None
                               else None),
                    "rows": [_scored_json(s) for s in rows],
                }
            entry.update({
                "bands": {"errors": sum(1 for m in disc["margins"] if m <= 0),
                          "rows": margin_bands(disc["margins"])},
                "durations": duration_rows(test_me, test_other),
                "verification": ver,
                "rows": {"me": [_scored_json(s) for s in test_me],
                         "other": [_scored_json(s) for s in test_other]},
                "unlabeled": unlabeled,
                "cross_file": _cross_file_rows(run, by_role, strict_me, strict_other),
                "errors_list": _error_rows(test_me, test_other, strict_me),
            })
        runs[k] = entry

    ordered = [x for role in ROLES for x in by_role.get(role, [])]
    embs = [x.emb for x in ordered]
    roles = [x.seg.role for x in ordered]
    labeled = [r if r in LABELED_ROLES else None for r in roles]
    return {
        "pairwise": {
            "me": _pair_stats([x.emb for x in me], [x.emb for x in me]),
            "other": _pair_stats([x.emb for x in other], [x.emb for x in other]),
            "cross": _pair_stats([x.emb for x in me], [x.emb for x in other]),
        },
        "runs": runs,
        "clusters": {
            "ahc": [_cluster_row(cluster_ahc(embs, t), t, roles, labeled,
                                 detail=(t == CLUSTER_DETAIL_THETA)) for t in CLUSTER_THETAS],
            "online": _cluster_row(cluster_online(embs, CLUSTER_DETAIL_THETA),
                                   CLUSTER_DETAIL_THETA, roles, labeled, detail=False),
        },
    }


# ── 音频进出 ───────────────────────────────────────────────────────────────


def expand_paths(paths: Sequence[str]) -> list[Path]:
    """路径参数 → 音频文件列表（目录=里面全部音频；按文件名排序当作时间先后）。"""
    out: list[Path] = []
    for raw in paths:
        p = Path(raw).expanduser()
        if p.is_dir():
            found = sorted((q for q in p.iterdir() if q.suffix.lower() in AUDIO_SUFFIXES),
                           key=lambda q: q.name)
            if not found:
                raise ProbeError(f"目录里没有音频文件：{p}")
            out.extend(found)
        elif p.exists():
            out.append(p)
        else:
            raise ProbeError(f"找不到音频文件：{p}")
    return sorted(out, key=lambda q: q.name)


def _read_canonical(path: Path) -> np.ndarray | None:
    """读 16k/16bit/单声道 WAV；不是这个规格或读不了 → None（交给转码）。"""
    try:
        with wave.open(str(path), "rb") as w:
            if (w.getnchannels(), w.getsampwidth(), w.getframerate()) != (1, 2, SR):
                return None
            pcm = w.readframes(w.getnframes())
    except (wave.Error, EOFError, OSError):
        return None
    return np.frombuffer(pcm, dtype=np.int16).copy()


def _convert(path: Path) -> np.ndarray:
    """转成 16k/16bit/单声道：macOS 自带 afconvert，否则 ffmpeg。"""
    with tempfile.TemporaryDirectory(prefix="real-mic-probe-") as tmp:
        out = Path(tmp) / "canonical.wav"
        attempts: list[list[str]] = []
        if shutil.which("afconvert"):
            attempts.append(["afconvert", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1",
                             str(path), str(out)])
        if shutil.which("ffmpeg"):
            attempts.append(["ffmpeg", "-y", "-loglevel", "error", "-i", str(path),
                             "-ac", "1", "-ar", str(SR), "-sample_fmt", "s16", str(out)])
        if not attempts:
            raise ProbeError("不认识的音频格式，且本机没有 afconvert / ffmpeg 可转码——"
                             "请先导出成 16k 单声道 WAV")
        last = ""
        for cmd in attempts:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600, check=False)
            data = _read_canonical(out) if out.exists() else None
            if proc.returncode == 0 and data is not None and data.size:
                return data
            last = (proc.stderr or proc.stdout or "").strip()[-300:]
    raise ProbeError(f"转码失败：{path.name}（{last or '没有错误输出'}）")


def load_16k_mono(path: Path) -> np.ndarray:
    data = _read_canonical(path)
    if data is None:
        data = _convert(path)
    if data.size < SR:
        raise ProbeError(f"音频太短（不到 1 秒）：{path.name}")
    return data


def build_vad() -> Callable[[bytes], bool | None]:
    """产品的 Silero VAD（同一模型、同一阈值）——切句口径与线上一致。"""
    from infrastructure.perception.vad import SpeechVAD

    vad = SpeechVAD()
    if not vad.available:
        raise ProbeError("语音检测模型不可用（models/vad/silero_vad.onnx）——体检靠它切句")
    return vad.feed


def product_embedder() -> Callable[[bytes], np.ndarray | None]:
    """产品在用的 ERes2NetV2 + 增益归一（infrastructure/perception/voiceprint.embed）。"""
    from infrastructure.perception.voiceprint import embed

    return embed


def model_embedder(model_path: Path) -> Callable[[bytes], np.ndarray | None]:
    """对照模型：与 voiceprint.embed 同样的提法，只换 ONNX 文件。

    增益归一直接用 voiceprint._normalize_gain（跨模块引私有名：声纹身份不得
    依赖音量这条规矩只能有一个出处，不在工具脚本里抄第二份）。"""
    import sherpa_onnx

    from infrastructure.perception.voiceprint import _normalize_gain

    if not model_path.exists():
        raise ProbeError(f"对照模型不存在：{model_path}")
    try:
        extractor = sherpa_onnx.SpeakerEmbeddingExtractor(
            sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(model_path), num_threads=2),
        )
    except Exception as exc:  # 模型文件坏/不兼容：给操作者看，不是吞掉
        raise ProbeError(f"对照模型加载失败：{model_path.name}（{exc}）") from exc

    def embed(pcm_16k_s16le: bytes) -> np.ndarray | None:
        samples = np.frombuffer(pcm_16k_s16le, dtype=np.int16).astype(np.float32) / 32768.0
        if samples.size < SR // 2:
            return None
        stream = extractor.create_stream()
        stream.accept_waveform(float(SR), _normalize_gain(samples))
        stream.input_finished()
        if not extractor.is_ready(stream):
            return None
        result = extractor.compute(stream)
        return np.asarray(result).flatten() if result is not None else None

    return embed


def embed_all(segs: dict[str, list[Segment]], audio: dict[tuple[str, str], np.ndarray],
              embed: Callable[[bytes], np.ndarray | None], model_name: str,
              ) -> tuple[dict[str, list[Embedded]], int]:
    """每句提指纹。提不出来的（太短）跳过并计数，不悄悄算成 0 分。"""
    out: dict[str, list[Embedded]] = {}
    skipped = 0
    total = sum(len(v) for v in segs.values())
    done = 0
    for role in ROLES:
        rows = []
        for seg in segs.get(role, []):
            samples = audio[(seg.role, seg.source)][seg.start:seg.end]
            emb = embed(samples.tobytes())
            done += 1
            if done % 50 == 0 or done == total:
                print(f"  [{model_name}] 提指纹 {done}/{total}", file=sys.stderr)
            if emb is None:
                skipped += 1
                continue
            rows.append(Embedded(seg, np.asarray(emb, dtype=np.float32).flatten()))
        out[role] = rows
    return out, skipped


# ── 报告 ───────────────────────────────────────────────────────────────────


def _pct(n: int, d: int) -> str:
    return f"{n}/{d}（{100 * n / d:.0f}%）" if d else "0/0"


def _sim_range(row: dict[str, Any] | None) -> str:
    if not row:
        return "句子不够"
    return f"{row['p50']:.2f}（{row['p10']:.2f}~{row['p90']:.2f}）"


def _maybe(value: float | None, spec: str = ".2f") -> str:
    return "—" if value is None else format(value, spec)


def _pure(value: float | None) -> str:
    return "—" if value is None else f"{100 * value:.0f}%"


def _with_degraded(count: int, degraded: int) -> str:
    return f"{count}" + (f"（其中 {degraded} 句像得比平时差）" if degraded else "")


def _render_model(title: str, res: dict[str, Any], out_dir: Path | None) -> list[str]:
    runs = res["runs"]
    main = runs.get(PRIMARY_ENROLL)
    head = main or (next(reversed(runs.values())) if runs else None)
    lines = ["", "━" * 8 + f" {title} " + "━" * 8]
    if head is None:
        lines.append("句子太少：我和旁人各至少要有 2 句才能量。")
        return lines

    lines += [
        f"【结论】{head['verdict']}",
        f"   各比一次取更像的那个 → 判错 {_pct(head['errors'], head['n_test'])}"
        f"（我的话被认成旁人 {head['err_me']}，旁人的话被认成我 {head['err_other']}）",
    ]
    if head["strict_threshold"] is not None:
        lines.append(
            f"   只和我的档案比、取「旁人一句不误收」的最严线 {head['strict_threshold']:.2f}"
            f" → 我的话被拦 {_pct(head['me_blocked_strict'], head['n_me'])}")
    lines.append(f"   （{head['k']} 句建档。{VERDICT_RULES}）")
    ahc = next((c for c in res["clusters"]["ahc"] if c["theta"] == CLUSTER_DETAIL_THETA), None)
    if ahc:
        lines.append(f"   不知道任何人是谁、只按声音分堆（整场事后归堆，线 "
                     f"{CLUSTER_DETAIL_THETA:.2f}）→ 分出 {ahc['n']} 堆，纯度 {_pure(ahc['purity'])}")

    pw = res["pairwise"]
    lines += ["", "像不像（余弦相似度：中位数（一成~九成））：",
              f"   我 vs 我       {_sim_range(pw['me'])}",
              f"   旁人 vs 旁人   {_sim_range(pw['other'])}",
              f"   我 vs 旁人     {_sim_range(pw['cross'])}"]

    lines += ["", "用几句建档差别大吗（判错 / 最严线下我的话被拦）："]
    for k in sorted(runs):
        r = runs[k]
        blocked = "—" if r["me_blocked_strict"] is None else f"{r['me_blocked_strict']}/{r['n_me']}"
        lines.append(f"   前 {k} 句    判错 {r['errors']}/{r['n_test']}   被拦 {blocked}")

    if main is not None:
        n = main["n_test"]
        v = main["verification"]
        lines += ["", "不确定带（把「像我」和「像旁人」分差小于这么多的句子标成不确定）：",
                  "   " + _cell("分差小于", 10) + _cell("盖住的判错", 12) + "会被标成不确定"]
        for b in main["bands"]["rows"]:
            lines.append("   " + _cell(f"{b['band']:.2f}", 10)
                         + _cell(f"{b['errors_covered']}/{main['bands']['errors']}", 12)
                         + _pct(b["uncertain"], n))

        lines += ["", "短句是不是更难认（按时长分档）：",
                  "   " + _cell("时长", 11) + _cell("我的句子", 10, right=True)
                  + _cell("旁人的句子", 12, right=True) + _cell("我像我的程度", 16, right=True)
                  + _cell("旁人像我的程度", 18, right=True) + _cell("判错", 8, right=True)]
        for r in main["durations"]:
            lines.append("   " + _cell(_bucket_label(r["lo"], r["hi"]), 11)
                         + _cell(str(r["n_me"]), 10, right=True)
                         + _cell(str(r["n_other"]), 12, right=True)
                         + _cell(_maybe(r["me_median"]), 16, right=True)
                         + _cell(_maybe(r["other_median"]), 18, right=True)
                         + _cell(str(r["errors"]), 8, right=True))

        lines += ["", "只和我的档案比（产品旧门禁的做法）：",
                  f"   产品现在的线 {PRODUCT_THRESHOLD:.2f}：旁人误收 "
                  f"{_pct(v['far_product'], main['n_other'])}，"
                  f"我的话被拦 {_pct(v['frr_product'], main['n_me'])}"]
        if v["eer"] is not None:
            lines.append(f"   两边错误率相等的点：线 {v['eer_threshold']:.2f}，各错 {100 * v['eer']:.1f}%")

        seen_unlabeled = False
        for role in ("turns", "overlap"):
            block = main["unlabeled"][role]
            label = ROLE_LABEL[role]
            if not block["rows"]:
                lines += ["", f"{label}：没录，跳过"]
                continue
            seen_unlabeled = True
            c = block["counts"]
            lines += ["", f"{label}（{len(block['rows'])} 段；时间线 M=更像我 O=更像旁人 "
                          f"?=和两个人的分数差不多）："]
            for chunk in block["timeline"].split("  "):
                lines.append(f"   {chunk}")
            lines.append(f"   更像我 {_with_degraded(c['me'], c['me_degraded'])} ｜ "
                         f"更像旁人 {_with_degraded(c['other'], c['other_degraded'])} ｜ "
                         f"拿不准 {_pct(c['uncertain'], len(block['rows']))}")
            neither = c["me_neither"] + c["other_neither"]
            if neither:
                lines.append(f"   （另有 {neither} 句更像某一方，但连那个人的最严线都没过——"
                             "更像是谁都不像）")
        if seen_unlabeled:
            lines += ["   读法：两个人同时说，在声纹上有两种常见表现——「拿不准」（和两个人"
                      "的分数差不多），或「像得比平时差」。轮流说时这两样都应该很少；",
                      "         它们有多少，就说明「混在一起了」这件事靠声纹看得出来多少。",
                      "   注意：两人同时说、其中一个人明显更响时，这句话看起来就是那个更响的"
                      "人、像得也不差——声纹看不出来。"]

        if main["cross_file"]:
            lines += ["", "跨文件（档案只来自第一个文件，只考后面文件里的句子）："]
            for r in main["cross_file"]:
                lines.append(f"   {ROLE_LABEL[r['role']]}（建档文件 {r['file']}）："
                             f"后面 {r['n']} 句，认错 {r['errors']}，被最严线拦 {r['blocked']}")

    cl = res["clusters"]
    lines += ["", "归堆（不知道任何人是谁，只按声音像不像分堆）：",
              "   " + _cell("做法", 22) + _cell("归堆线", 8) + _cell("堆数", 8)
              + "纯度（我和旁人的句子里归对堆的比例）"]
    for c in cl["ahc"]:
        lines.append("   " + _cell("整场事后归堆", 22) + _cell(f"{c['theta']:.2f}", 8)
                     + _cell(str(c["n"]), 8) + _pure(c["purity"]))
    on = cl["online"]
    lines.append("   " + _cell("边听边归（最朴素）", 22) + _cell(f"{on['theta']:.2f}", 8)
                 + _cell(str(on["n"]), 8) + _pure(on["purity"]))
    detail = next((c["detail"] for c in cl["ahc"] if c.get("detail")), None)
    if detail:
        lines += [f"   整场事后归堆、归堆线 {CLUSTER_DETAIL_THETA:.2f} 的明细"
                      "（每堆里各类录音各有几句）：",
                  "      " + _cell("堆", 6) + "".join(_cell(ROLE_LABEL[r], 9) for r in ROLES)]
        for r in detail:
            lines.append("      " + _cell(str(r["cluster"]), 6)
                         + "".join(_cell(str(r[role]), 9) for role in ROLES))
    lines += ["   （边听边归=来一句就按平均指纹归堆，一句偶然像另一堆就会把两堆粘死；"
              "整场事后归堆要两堆整体都像才并。理想结果是：堆数=在场人数，纯度接近 100%，",
              "     同时说的句子散在各堆或自成一堆。）"]

    if head is main:
        errs = main["errors_list"]
        lines += ["", f"判错的句子（共 {len(errs)} 句，最多列 {MAX_LISTED_ERRORS} 句；"
                      + ("音频在 segments/ 目录，可以点开听）：" if out_dir else "未存音频）：")]
        for e in errs[:MAX_LISTED_ERRORS]:
            lines.append("   " + _cell(e["seg"].tag, 26) + _cell(e["seg"].span, 14)
                         + _cell(f"{e['seg'].duration:.1f}秒", 8, right=True)
                         + f"   像我 {e['a']:.2f}  像旁人 {e['b']:.2f}  {e['why']}"
                         + (f"  → segments/{e['seg'].wav_name()}" if out_dir else ""))
    return lines


def render_report(meta: dict[str, Any], models: list[tuple[str, dict[str, Any]]],
                  out_dir: Path | None) -> str:
    lines = [f"真机声纹体检  {meta['time']}", ""]
    for role in ROLES:
        info = meta["inputs"][role]
        short = f"（另有 {info['dropped_short']} 段短于 {meta['min_s']:.1f} 秒没算）" \
            if info["dropped_short"] else ""
        lines.append("  " + _cell(ROLE_LABEL[role], 8) + f"{info['files']} 个文件  "
                     f"{_clock(info['seconds'])}  切出 {info['segments']} 句{short}")
    lines += [f"  切句：停顿满 {meta['gap_s']:.2f} 秒成句，长于 {meta['max_s']:.0f} 秒等分切开",
              "  「像我的程度」= 这句的声纹和建档句子的余弦相似度取最大值，1=一模一样，0=无关。",
              "  最严线是按这批旁人句子定的，旁人句子越多越可靠；样本少时偏乐观。"]
    for title, res in models:
        lines += _render_model(title, res, out_dir)
    return "\n".join(lines) + "\n"


def _json_default(value: Any) -> Any:
    if isinstance(value, Segment):
        return {"role": value.role, "source": value.source, "index": value.index,
                "start": round(value.start / SR, 2), "end": round(value.end / SR, 2),
                "split": value.split, "wav": value.wav_name()}
    if isinstance(value, (np.floating, np.integer)):
        return value.item()
    raise TypeError(f"报告里有存不成 JSON 的值：{type(value).__name__}")


def _jsonable(res: dict[str, Any]) -> dict[str, Any]:
    return json.loads(json.dumps(res, default=_json_default))


# ── 主流程 ─────────────────────────────────────────────────────────────────


def collect_roles(
    paths_by_role: dict[str, Sequence[str]], feed: Callable[[bytes], bool | None],
    *, gap_s: float, min_s: float, max_s: float,
) -> tuple[dict[str, list[Segment]], dict[tuple[str, str], np.ndarray], dict[str, dict[str, Any]]]:
    """四类录音 → (切好的句子, 各文件音频, 小结)。

    「我」「旁人」必须给；「轮流说」「同时说」没给就是没录，留空不算错。给了
    文件却一句都没切出来才算错（没人声、全是短应答、留底文件是空的）。"""
    segs: dict[str, list[Segment]] = {role: [] for role in ROLES}
    audio: dict[tuple[str, str], np.ndarray] = {}
    inputs: dict[str, dict[str, Any]] = {}
    for role in ROLES:
        files = expand_paths(paths_by_role.get(role, ()))
        if not files:
            if role in LABELED_ROLES:
                raise ProbeError(f"「{ROLE_LABEL[role]}」的录音必须给")
            inputs[role] = {"files": 0, "seconds": 0.0, "segments": 0, "dropped_short": 0}
            continue
        seconds = 0.0
        dropped_short = 0
        for path in files:
            samples = load_16k_mono(path)
            if (role, path.stem) in audio:
                raise ProbeError(f"「{ROLE_LABEL[role]}」的录音里有同名文件，分不清：{path.stem}")
            seconds += samples.size / SR
            audio[(role, path.stem)] = samples
            regions, dropped = cut_regions(
                merge_regions(frame_flags(samples, feed), gap=_frames(gap_s)),
                min_len=_frames(min_s), max_len=_frames(max_s))
            dropped_short += dropped
            segs[role].extend(
                Segment(role, path.stem, i + 1, s * WINDOW, e * WINDOW, split)
                for i, (s, e, split) in enumerate(regions))
        if not segs[role]:
            names = "、".join(p.name for p in files)
            raise ProbeError(f"「{ROLE_LABEL[role]}」的录音里没切出句子：{names}"
                             "（没人声、全是短于阈值的短应答，或留底文件是空的）")
        inputs[role] = {"files": len(files), "seconds": seconds,
                        "segments": len(segs[role]), "dropped_short": dropped_short}
    return segs, audio, inputs


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="真机声纹体检：在日常设备的麦克风录音上，量声纹能不能把我和旁人分开。")
    ap.add_argument("--me", nargs="+", required=True, help="只有我说话的录音（文件或目录）")
    ap.add_argument("--other", nargs="+", required=True, help="只有旁人说话的录音（文件或目录）")
    ap.add_argument("--turns", nargs="+", default=[], help="我和旁人轮流说的录音（可选）")
    ap.add_argument("--overlap", nargs="+", default=[], help="我和旁人同时说的录音（可选）")
    ap.add_argument("--model", action="append", default=[], metavar="ONNX",
                    help="加跑一个对照声纹模型（可重复；产品在用的那个总会跑）")
    ap.add_argument("--out", help="产出目录（缺省 var/eval/real_mic_probe/runs/<时间>/）")
    ap.add_argument("--gap", type=float, default=0.45, help="停顿多少秒算一句结束（缺省 0.45）")
    ap.add_argument("--min", type=float, default=0.6, help="短于多少秒的句子不算（缺省 0.6）")
    ap.add_argument("--max", type=float, default=8.0, help="长于多少秒的句子等分切开（缺省 8）")
    ap.add_argument("--no-save-segments", action="store_true", help="不把每一句音频存盘")
    return ap.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    started = time.time()
    try:
        out_dir = (Path(args.out).expanduser() if args.out
                   else _REPO_ROOT / "var" / "eval" / "real_mic_probe" / "runs"
                   / time.strftime("%Y%m%d-%H%M%S"))
        segs, audio, inputs = collect_roles(
            {role: getattr(args, role) for role in ROLES}, build_vad(),
            gap_s=args.gap, min_s=args.min, max_s=args.max)
        print(f"切句完成：我 {len(segs['me'])} 句，旁人 {len(segs['other'])} 句，"
              f"轮流 {len(segs['turns'])} 句，同时 {len(segs['overlap'])} 句", file=sys.stderr)

        embedders: list[tuple[str, Callable[[bytes], np.ndarray | None]]] = [
            ("产品在用：ERes2NetV2", product_embedder()),
        ]
        embedders += [(f"对照：{Path(m).stem}", model_embedder(Path(m).expanduser()))
                      for m in args.model]
        models: list[tuple[str, dict[str, Any]]] = []
        report: dict[str, Any] = {"meta": None, "models": {}}
        for title, embed in embedders:
            by_role, skipped = embed_all(segs, audio, embed, title)
            if skipped:
                print(f"  [{title}] {skipped} 句太短提不出指纹，已跳过", file=sys.stderr)
            res = analyze(by_role)
            models.append((title, res))
            report["models"][title] = _jsonable(res) | {"skipped_too_short": skipped}

        if not args.no_save_segments:
            seg_dir = out_dir / "segments"
            seg_dir.mkdir(parents=True, exist_ok=True)
            for rows in segs.values():
                for seg in rows:
                    _write_wav(seg_dir / seg.wav_name(),
                               audio[(seg.role, seg.source)][seg.start:seg.end])
        meta = {"time": time.strftime("%Y-%m-%d %H:%M"), "inputs": inputs,
                "gap_s": args.gap, "min_s": args.min, "max_s": args.max,
                "segments_saved": not args.no_save_segments,
                "seconds_elapsed": round(time.time() - started, 1)}
        text = render_report(meta, models, None if args.no_save_segments else out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "report.txt").write_text(text, encoding="utf-8")
        report["meta"] = meta
        (out_dir / "report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
        print(text)
        print(f"报告：{out_dir / 'report.txt'}", file=sys.stderr)
    except ProbeError as exc:
        print(f"\n体检没跑起来：{exc}", file=sys.stderr)
        return 2
    return 0


def _write_wav(path: Path, samples: np.ndarray) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(samples.astype(np.int16).tobytes())


if __name__ == "__main__":
    sys.exit(main())
