# -*- coding: utf-8 -*-
"""机制基准第二版：锚点集主场的两个场景 + track 分组。

场景 B 多环境 enroll：注册 3 句来自不同 Device×Distance（模拟嘈杂环境
逐步入档）→ 验证句任意环境。质心被多环境拉平 vs 锚点各存一模式。

场景 C 污染韧性（今早事故复现）：干净建档 → 30 次"漂移流"更新
（本人远场句 + 边缘 sim 他人句）——旧臂=EMA(0.8/0.2) 无条件（sim≥0.55）；
新臂=锚点收纳门槛 0.60+同模式平均。测 TAR 退化。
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
random.seed(7)
t0 = time.time()


def _tags(p: Path):
    stem = p.stem
    dev = stem.split("Device")[1][:2]
    dist = int(stem.split("Distance")[1][:2])
    dial = stem.split("Dialect")[1][:2]
    return dev, dist, dial


spk_utts: dict[str, list[Path]] = defaultdict(list)
for p in sorted(ROOT.rglob("*.wav")):
    spk_utts[p.parent.name].append(p)


def track_of(spk: str) -> str:
    dists = {_tags(p)[1] for p in spk_utts[spk]}
    devs = {_tags(p)[0] for p in spk_utts[spk]}
    dials = {_tags(p)[2] for p in spk_utts[spk]}
    if len(dials) > 1:
        return "dialect"
    if len(dists) > 1:
        return "distance"
    if len(devs) > 1:
        return "device"
    return "plain"


tracks: dict[str, list[str]] = defaultdict(list)
for s in spk_utts:
    tracks[track_of(s)].append(s)
print({k: len(v) for k, v in tracks.items()})

emb_cache: dict[str, np.ndarray] = {}
def get_emb(p: Path):
    k = str(p)
    if k not in emb_cache:
        emb_cache[k] = embed(wav_to_pcm16k(p.read_bytes()))
    return emb_cache[k]


def norm(e):
    return e / (np.linalg.norm(e) + 1e-9)


def sim_c(c, e):
    return float(np.dot(e, c))


def sim_a(anchors, e):
    return max(float(np.dot(e, a)) for a in anchors)


def tar_at(pairs, th=0.45):
    if not pairs:
        return None
    return sum(1 for s in pairs if s >= th) / len(pairs)


def run_scenario(name, speakers, enroll_pick, update_stream=None):
    """enroll_pick(spk_utts) -> (enroll_paths, verify_paths)"""
    stats = {"centroid": {"tar": [], "far": []}, "anchor": {"tar": [], "far": []}}
    pool = []
    for s in speakers:
        ep, vp = enroll_pick(spk_utts[s])
        ee = [get_emb(p) for p in ep]
        ee = [norm(x) for x in ee if x is not None]
        if len(ee) < 3:
            continue
        pool.append((s, ep, vp, ee))
    neg_pool = [(s, norm(get_emb(p))) for s, ep, vp, _ in pool for p in vp
                if get_emb(p) is not None]

    for s, ep, vp, ee in pool:
        c = np.mean(np.stack(ee), axis=0); c /= np.linalg.norm(c) + 1e-9
        anchors = list(ee)
        # 场景 C：污染流更新（旧=EMA 无条件 / 新=门槛收纳）
        if update_stream is not None:
            for ue in update_stream(s, vp):
                ue = norm(ue)
                if float(np.dot(ue, c)) >= 0.55:            # 旧：命中即 EMA
                    c = 0.8 * c + 0.2 * ue
                    c /= np.linalg.norm(c) + 1e-9
                best = max(float(np.dot(ue, a)) for a in anchors)
                if best >= 0.60:                             # 新：高置信才收纳
                    i = int(np.argmax([float(np.dot(ue, a)) for a in anchors]))
                    m = anchors[i] + ue
                    anchors[i] = m / (np.linalg.norm(m) + 1e-9)
        for p in vp:
            e = get_emb(p)
            if e is None:
                continue
            e = norm(e)
            stats["centroid"]["tar"].append(sim_c(c, e))
            stats["anchor"]["tar"].append(sim_a(anchors, e))
        others = [x for x in random.sample(neg_pool, min(8, len(neg_pool))) if x[0] != s]
        for _, oe in others:
            stats["centroid"]["far"].append(sim_c(c, oe))
            stats["anchor"]["far"].append(sim_a(anchors, oe))
    print(f"\n── {name} ──")
    for arm in ("centroid", "anchor"):
        sc = stats[arm]["tar"] + stats[arm]["far"]
        lb = [1] * len(stats[arm]["tar"]) + [0] * len(stats[arm]["far"])
        eer, th = compute_eer(sc, lb)
        print(f"{arm:9s} EER={eer*100:6.2f}%  TAR@0.45={tar_at(stats[arm]['tar']):6.1%}"
              f"  FAR@0.45={tar_at(stats[arm]['far']):6.1%}")


# ── 场景 B：多环境 enroll（Device×Distance 组合各取一句）──
def pick_multi_env(utts):
    seen, ep, vp = set(), [], []
    for p in utts:
        dev, dist, _ = _tags(p)
        key = (dev, dist)
        if key not in seen and len(ep) < 3:
            seen.add(key); ep.append(p)
        else:
            vp.append(p)
    random.shuffle(vp)
    return ep, vp[:8]


for tr, spks in tracks.items():
    sel = sorted(spks)[:25]
    run_scenario(f"B 多环境 enroll · {tr}组", sel, pick_multi_env)

# ── 场景 C：干净建档 → 漂移流污染（今早事故机制复现）──
# 漂移流 = 本人远场句（嵌入漂移形态）+ 10% 他人句（边缘命中）
def make_drift_stream(spk, vp):
    utts = spk_utts[spk]
    far = [p for p in utts if _tags(p)[1] >= 8]
    others = [p for q in spk_utts if q != spk for p in spk_utts[q][:1]]
    stream = []
    for i in range(30):
        if far and i % 10 == 9 and others:
            stream.append(get_emb(random.choice(others)))
        elif far:
            stream.append(get_emb(random.choice(far)))
        elif vp:
            stream.append(get_emb(random.choice(vp)))
    return [x for x in stream if x is not None]


def pick_clean(utts):
    near = sorted([p for p in utts if _tags(p)[1] <= 4], key=lambda p: p.stem)
    return near[:3], [p for p in utts if p not in near[:3]][:8]


for tr, spks in tracks.items():
    if tr == "dialect":
        continue  # 方言组距离单一，漂移流构造不适用
    sel = sorted(spks)[:25]
    run_scenario(f"C 干净建档+漂移污染 · {tr}组", sel, pick_clean, make_drift_stream)

print(f"\ntotal {time.time()-t0:.0f}s")
