# -*- coding: utf-8 -*-
"""决定性实验：长期冲刷（今早 1296 次量级）。

档案建立后，500 次"漂移流"更新（70% 本人远场/低质量句 + 30% 边缘他人句
——嘈杂环境的真实形态）——旧臂 EMA 无条件吸收，新臂收纳门槛+同模式平均。
验证句=本人近场句（"他正常说话该被认出"）。预期（若今早诊断正确）：
质心 TAR 崩塌、锚点 TAR 保持。
"""
import random
import sys
import time
from collections import defaultdict
from pathlib import Path

import numpy as np

sys.path.insert(0, ".")
from infrastructure.perception.voiceprint import embed  # noqa: E402
from infrastructure.perception.voice_eval import wav_to_pcm16k  # noqa: E402

ROOT = Path("/tmp/voice-eval-data/test")
random.seed(11)
t0 = time.time()

def _tags(p):
    s = p.stem
    return s.split("Device")[1][:2], int(s.split("Distance")[1][:2]), s.split("Dialect")[1][:2]

spk_utts = defaultdict(list)
for p in sorted(ROOT.rglob("*.wav")):
    spk_utts[p.parent.name].append(p)

# distance 组说话人（远场污染源真实存在）
dist_spks = [s for s in spk_utts if len({_tags(p)[1] for p in spk_utts[s]}) > 1]
sel = sorted(dist_spks)[:20]
print(f"speakers={len(sel)} (distance track)")

emb_cache = {}
def get_emb(p):
    k = str(p)
    if k not in emb_cache:
        emb_cache[k] = embed(wav_to_pcm16k(p.read_bytes()))
    return emb_cache[k]
def norm(e): return e / (np.linalg.norm(e) + 1e-9)

UPDATE_N = 500   # 今早 1296 次量级
tar0 = {"centroid": [], "anchor": []}
tarN = {"centroid": [], "anchor": []}

others_pool = [p for s in spk_utts if s not in sel for p in spk_utts[s][:2]]
print(f"impersonator utts={len(others_pool)}")

for s in sel:
    utts = spk_utts[s]
    near = sorted([p for p in utts if _tags(p)[1] <= 4], key=lambda p: p.stem)
    far = [p for p in utts if _tags(p)[1] >= 8]
    if len(near) < 5 or not far:
        continue
    ee = [norm(get_emb(p)) for p in near[:3]]
    if any(x is None for x in ee):
        continue
    ver = [norm(get_emb(p)) for p in near[3:8]]
    if any(x is None for x in ver):
        continue
    c = np.mean(np.stack(ee), axis=0); c /= np.linalg.norm(c) + 1e-9
    anchors = list(ee)
    for arm in ("centroid", "anchor"):
        for e in ver:
            v = float(np.dot(e, c)) if arm == "centroid" else max(float(np.dot(e, a)) for a in anchors)
            tar0[arm].append(1.0 if v >= 0.45 else 0.0)
    # ── 冲刷流 ──
    for i in range(UPDATE_N):
        src = random.choice(far) if random.random() < 0.7 else random.choice(others_pool)
        ue = get_emb(src)
        if ue is None:
            continue
        ue = norm(ue)
        if float(np.dot(ue, c)) >= 0.55:                 # 旧：命中即 EMA
            c = 0.8 * c + 0.2 * ue
            c /= np.linalg.norm(c) + 1e-9
        sims = [float(np.dot(ue, a)) for a in anchors]
        if max(sims) >= 0.60:                             # 新：门槛+同模式平均
            j = int(np.argmax(sims))
            m = anchors[j] + ue
            anchors[j] = m / (np.linalg.norm(m) + 1e-9)
    for arm in ("centroid", "anchor"):
        for e in ver:
            v = float(np.dot(e, c)) if arm == "centroid" else max(float(np.dot(e, a)) for a in anchors)
            tarN[arm].append(1.0 if v >= 0.45 else 0.0)

print(f"\n═══ 长期冲刷 {UPDATE_N} 次（70%本人远场+30%他人）后的 TAR@0.45 ═══")
for arm in ("centroid", "anchor"):
    a, b = np.mean(tar0[arm]), np.mean(tarN[arm])
    print(f"{arm:9s}  冲刷前 {a:6.1%}  →  冲刷后 {b:6.1%}  （Δ{b-a:+.1%}）")
print(f"total {time.time()-t0:.0f}s")
