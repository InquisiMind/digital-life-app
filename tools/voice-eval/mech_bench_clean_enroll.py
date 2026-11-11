# -*- coding: utf-8 -*-
"""通用机制基准（2026-11-02 zhp"评测不该是录我的定制化逻辑"）：

在 3D-Speaker 官方测试集（218+ 说话人、多设备/多距离/多方言、业界标准）上，
同一条嵌入管线双臂对比档案机制——不涉及任何特定用户：
  A 臂（旧机制）：enroll 嵌入求均值 = 单质心（EMA 时代的静态形态）
  B 臂（新机制）：enroll 嵌入全存 = 锚点集（similarity = max over anchors）
协议：每人 enroll 3 句（近距离设备，模拟安静注册）→ 其余句验证 →
跨说话人采样负对。指标：EER / TAR@0.45 / FAR@0.45，按 Distance 分组看远场衰减。
"""
import random
import sys
import time
from collections import defaultdict
from pathlib import Path

import numpy as np

sys.path.insert(0, ".")
from infrastructure.perception.voice_eval import compute_eer, wav_to_pcm16k  # noqa: E402
from infrastructure.perception.voiceprint import embed  # noqa: E402

ROOT = Path("/tmp/voice-eval-data/test")
N_SPK = int(sys.argv[1]) if len(sys.argv) > 1 else 60      # 抽样说话人数
ENROLL_N = 3
VERIFY_MAX = 8
NEG_PER_SPK = 8
random.seed(7)

t0 = time.time()
# ── 收集：每人按（距离, 设备）排序取近场 enroll，其余池验证 ──
spk_utts: dict[str, list[Path]] = defaultdict(list)
for p in sorted(ROOT.rglob("*.wav")):
    spk = p.parent.name
    spk_utts[spk].append(p)
speakers = sorted(spk_utts)[:N_SPK]
print(f"speakers={len(speakers)} total_utts={sum(len(spk_utts[s]) for s in speakers)}")


def _dist(p: Path) -> int:
    try:
        return int(p.stem.split("Distance")[1][:2])
    except Exception:
        return 99


emb_cache: dict[str, np.ndarray] = {}
def get_emb(p: Path):
    key = str(p)
    if key not in emb_cache:
        emb_cache[key] = embed(wav_to_pcm16k(p.read_bytes()))
    return emb_cache[key]

enroll: dict[str, list[np.ndarray]] = {}
verify: dict[str, list[tuple[np.ndarray, int]]] = []  # (emb, distance)
verify = defaultdict(list)
for s in speakers:
    utts = sorted(spk_utts[s], key=_dist)      # 近→远
    en, rest = [], []
    for p in utts:
        if len(en) < ENROLL_N and _dist(p) <= 6:
            e = get_emb(p)
            if e is not None:
                en.append(e / (np.linalg.norm(e) + 1e-9))
        else:
            rest.append(p)
    if len(en) < ENROLL_N:
        continue
    enroll[s] = en
    for p in random.sample(rest, min(VERIFY_MAX, len(rest))):
        e = get_emb(p)
        if e is not None:
            verify[s].append((e / (np.linalg.norm(e) + 1e-9), _dist(p)))
n_utts = sum(len(v) for v in verify.values())
print(f"enrolled={len(enroll)} verify_utts={n_utts} embedded={len(emb_cache)} ({time.time()-t0:.0f}s)")

# ── 双臂档案 ──
def sim_centroid(profile_enrolls, e):
    c = np.mean(np.stack(profile_enrolls), axis=0)
    c /= np.linalg.norm(c) + 1e-9
    return float(np.dot(e, c))

def sim_anchor(profile_enrolls, e):
    return max(float(np.dot(e, a)) for a in profile_enrolls)

all_utts = [(s, e, d) for s, vs in verify.items() for (e, d) in vs]
pool = [(s, e) for s, e, _ in all_utts]

scores = {"centroid": [], "anchor": []}
labels = {"centroid": [], "anchor": []}
by_dist_tar = defaultdict(lambda: {"centroid": [], "anchor": []})

for s, e, dist in all_utts:
    for arm, simfn in (("centroid", sim_centroid), ("anchor", sim_anchor)):
        # 正对
        scores[arm].append(simfn(enroll[s], e)); labels[arm].append(1)
        by_dist_tar[dist][arm].append(simfn(enroll[s], e))
        # 负对：随机抽 8 个他人句
        others = [x for x in random.sample(pool, NEG_PER_SPK) if x[0] != s]
        for _, oe in others:
            scores[arm].append(simfn(enroll[s], oe)); labels[arm].append(0)

# ── 汇总 ──
print("\n═══ 通用机制基准（3D-Speaker test，同管线双臂）═══")
for arm in ("centroid", "anchor"):
    eer, th = compute_eer(scores[arm], labels[arm])
    tar45 = sum(1 for sc, lb in zip(scores[arm], labels[arm]) if lb == 1 and sc >= 0.45) / \
            max(1, sum(1 for lb in labels[arm] if lb == 1))
    far45 = sum(1 for sc, lb in zip(scores[arm], labels[arm]) if lb == 0 and sc >= 0.45) / \
            max(1, sum(1 for lb in labels[arm] if lb == 0))
    print(f"{arm:9s}  EER={eer*100:6.2f}%  EER工作点阈值={th:.3f}  TAR@0.45={tar45:6.1%}  FAR@0.45={far45:6.1%}")

print("\n── 按注册-验证距离差的 TAR@0.45（锚点 vs 质心）──")
groups = sorted(by_dist_tar.items())
for dist, arms in groups:
    line = f"验证距 {dist}m: "
    for arm in ("centroid", "anchor"):
        sims = arms[arm]
        if sims:
            line += f"{arm}={sum(1 for x in sims if x >= 0.45)/len(sims):6.1%}  "
    print(line, f"(n={len(arms['anchor'])})")
print(f"\ntotal {time.time()-t0:.0f}s")
