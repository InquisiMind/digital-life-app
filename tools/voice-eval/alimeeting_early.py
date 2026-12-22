# -*- coding: utf-8 -*-
"""用公开数据集看「话刚开口的那几秒」认不认得出人（2026-12-18 zhp「只有我的话能打断」）。

打断不能等整句说完——得在他刚开口那一刻判「是不是我」。可声纹要话说够了才认得出人。
这里在 AliMeeting 上量：每句话只听开头 p 秒（0.6 / 0.8 / 1.0 / 1.2 / 1.5 / 2 / 3 秒，另列整句
6 秒作对照），和「我的声音」有多像。「我的声音」照线上的建法：这个人够长的话（近讲 + 远场）
建；算他自己的话时留一法（不带这一句）。四类句子同 alimeeting_eval.py：
  我·近 / 我·远（他的近讲句 / 远场句）    别人·近 / 别人·远（同场其他人）
另给「边说边判、认出一次就算」的累计口径：听到第 p 秒为止，有没有哪一次过了线
（线上的做法：每多说一会儿判一次，过线一次就打断）。

用法（在仓库根目录）：
  python tools/voice-eval/alimeeting_early.py <解压目录> <输出json> [每类最多句数=12] [远场通道=0]
输出 json 旁边留一份同名 .npz 指纹缓存（键含句数/通道/各档秒数），已有缓存时不重新提指纹。
只比声纹、不看音量。不打印任何转写文字。
"""
from __future__ import annotations

import json
import logging
import sys
import time
import wave
from pathlib import Path

import numpy as np

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parents[1]
for p in (str(_REPO), str(_HERE)):
    if p not in sys.path:
        sys.path.insert(0, p)
logging.disable(logging.CRITICAL)

from infrastructure.perception import utterance_archive as ua  # noqa: E402
from alimeeting_eval import SR, cut, free_ranges, parse_tg, pick  # noqa: E402

PREFIXES = (0.6, 0.8, 1.0, 1.2, 1.5, 2.0, 3.0)   # 只听开头这么久
FULL_S = 6.0                                      # 整句（对照，也是建「我的声音」用的长度）
LENGTHS = PREFIXES + (FULL_S,)
LINES = (0.50, 0.55, 0.60)
CLASSES = (("near", "me_near", "我·近"), ("far", "me_far", "我·远"),
           ("near", "other_near", "别人·近"), ("far", "other_far", "别人·远"))


def extract(data: Path, n_seg: int, far_ch: int, cache: Path) -> tuple[dict, tuple[int, int]]:
    """逐场逐人提指纹：{(会议, 说话人): {"near"|"far": [{p: 单位向量}]}}（每个元素是一句话）。
    返回 (指纹, (会议数, 人数))——没有干净话段的人不在指纹表里，人数单独数。"""
    from infrastructure.perception.voiceprint import embed

    if cache.exists():
        z = np.load(cache, allow_pickle=False)
        meta = json.loads(str(z["meta"]))
        per: dict = {}
        for i, (m, s, key, k, p) in enumerate(meta):
            segs = per.setdefault((m, s), {t: [] for t in ("near", "far")})[key]
            while len(segs) <= k:
                segs.append({})
            segs[k][p] = ua._unit(z["emb"][i])
        n_meetings, n_speakers = (int(z["n_meetings"]), int(z["n_speakers"])) if "n_meetings" in z else (0, 0)
        if not n_meetings:                   # 早先的缓存没存这两个数：回数据目录的标注文件数一遍
            far0 = next(iter(sorted(data.glob("*/*_far/audio_dir"))), None)
            tgs = sorted((far0.parent / "textgrid_dir").glob("*.TextGrid")) if far0 else []
            n_meetings, n_speakers = len(tgs), sum(len(parse_tg(t)) for t in tgs)
        print(f"（用缓存 {cache.name}，没有重新提指纹）")
        return per, (n_meetings, n_speakers)
    far = next(iter(sorted(data.glob("*/*_far/audio_dir"))), None)
    if far is None:
        raise SystemExit(f"{data} 下没找到 */*_far/audio_dir（Eval_Ali / Test_Ali 解压在哪个目录就传哪个）")
    root = far.parents[1]
    near = root / f"{root.name}_near" / "audio_dir"
    if not near.is_dir():
        raise SystemExit(f"没找到近讲录音目录 {near}（近讲和远场要解压在同一个目录下）")
    tg = far.parent / "textgrid_dir"
    per, meta, embs, n_emb = {}, [], [], 0
    n_meetings = n_speakers = 0
    t0 = time.time()
    for tg_path in sorted(tg.glob("*.TextGrid")):
        m = tg_path.stem
        tiers = parse_tg(tg_path)
        spks = sorted(tiers)
        wf = wave.open(str(next(far.glob(f"{m}_*.wav"))))
        wn = {s: wave.open(str(near / f"{m}_N_{s.split('_')[-1]}.wav")) for s in spks}
        try:
            for s in spks:
                others = [iv for o in spks if o != s for iv in tiers[o]]
                clean = free_ranges(tiers[s], others)
                rec = {"near": [], "far": []}
                for key, w, ch in (("near", wn[s], 0), ("far", wf, far_ch)):
                    for a, b in pick(clean, n_seg, FULL_S):
                        x = cut(w, a, min(b, a + FULL_S), ch)
                        seg = {}
                        for p in LENGTHS:
                            n = int(p * SR)
                            if len(x) < n:
                                continue            # 这句不够 p 秒：不进这一档
                            e = embed(x[:n].tobytes())
                            n_emb += 1
                            if e is not None:
                                seg[p] = ua._unit(e)
                        if FULL_S in seg:
                            rec[key].append(seg)
                per[(m, s)] = rec
        finally:
            wf.close()
            for w in wn.values():
                w.close()
        n_meetings, n_speakers = n_meetings + 1, n_speakers + len(spks)
        print(f"  {m}: {len(spks)} 人 " + " ".join(
            f"{s[-7:]}(近{len(per[(m, s)]['near'])}/远{len(per[(m, s)]['far'])})" for s in spks)
            + f"   [{time.time() - t0:.0f}s]", flush=True)
    for (m, s), rec in sorted(per.items()):
        for key in ("near", "far"):
            for k, seg in enumerate(rec[key]):
                for p, e in seg.items():
                    meta.append((m, s, key, k, p))
                    embs.append(e)
    np.savez(cache, emb=np.stack(embs), meta=json.dumps(meta, ensure_ascii=False),
             n_meetings=n_meetings, n_speakers=n_speakers)
    return per, (n_meetings, n_speakers)


def scores(per: dict) -> dict[float, list[dict]]:
    """每一档「只听开头 p 秒」：每句话和「我的声音」的像度。「我的声音」= 这个人所有整句
    （近讲 + 远场）的中心；算他自己的某一句时不带那一句（留一法）。"""
    out: dict[float, list[dict]] = {p: [] for p in LENGTHS}
    for (m, s), rec in sorted(per.items()):
        full = [(key, k, seg[FULL_S]) for key in ("near", "far") for k, seg in enumerate(rec[key]) if FULL_S in seg]
        if len(full) < 2:
            continue
        queries = []          # (说话人, 哪一路, 第几句, 类别)
        for key, cls in (("near", "me_near"), ("far", "me_far")):
            queries += [(s, key, k, cls) for k in range(len(rec[key]))]
        for (m2, o) in sorted(per):
            if m2 == m and o != s:
                for key, cls in (("near", "other_near"), ("far", "other_far")):
                    queries += [(o, key, k, cls) for k in range(len(per[(m2, o)][key]))]
        for spk, key, k, cls in queries:
            seg = per[(m, spk)][key][k]
            rest = [e for kk, i, e in full if not (spk == s and kk == key and i == k)]
            for p in LENGTHS:
                if p in seg:
                    out[p].append({"m": m, "who": s, "spk": spk, "key": key, "k": k, "cls": cls,
                                   "score": ua._cos_to(seg[p], rest)})
    return out


def cumulative(sc: dict[float, list[dict]]) -> dict[float, list[dict]]:
    """「边说边判、认出一次就算」：同一句话在到这一档为止的各档里像度的最大值
    （不够这一档长的句子不进这一档，和单独看时口径一致）。"""
    best: dict[tuple, float] = {}
    out: dict[float, list[dict]] = {}
    for p in PREFIXES:                       # 从短到长：走到这一档为止见过的最高像度
        for r in sc[p]:
            k = (r["m"], r["who"], r["spk"], r["key"], r["k"])
            best[k] = max(best.get(k, -1.0), r["score"])
        out[p] = [dict(r, score=best[(r["m"], r["who"], r["spk"], r["key"], r["k"])]) for r in sc[p]]
    return out


def table(sc: dict[float, list[dict]], title: str) -> dict:
    def vals(cls: str, p: float) -> list[float]:
        return [r["score"] for r in sc[p] if r["cls"] == cls]

    print(f"\n【{title}】线 0.55（另列 0.50 / 0.60）；漏 = 我的话没认出，进 = 别人的话被当成我")
    print("     只听     我·近 漏        我·远 漏        别人·近 进       别人·远 进")
    res = {}
    for p in sc:
        row = {}
        for line in LINES:
            row[line] = {cls: (sum(1 for v in vals(cls, p) if (v < line if cls.startswith("me_") else v >= line)),
                               len(vals(cls, p))) for _k, cls, _n in CLASSES}
        res[p] = row
        c = row[0.55]
        print(f"   {p:>4.1f} 秒   " + "   ".join(f"{c[cls][0]:4d}/{c[cls][1]:<5d}" for _k, cls, _n in CLASSES)
              + "    | 0.50: " + " ".join(f"{row[0.50][cls][0]}" for _k, cls, _n in CLASSES)
              + "   0.60: " + " ".join(f"{row[0.60][cls][0]}" for _k, cls, _n in CLASSES))
    return res


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print(__doc__)
        return 2
    data, out = Path(argv[1]).expanduser(), Path(argv[2]).expanduser()
    n_seg = int(argv[3]) if len(argv) > 3 else 12
    far_ch = int(argv[4]) if len(argv) > 4 else 0
    cache = out.with_name(f"{out.stem}.n{n_seg}-early-c{far_ch}.npz")
    per, (meetings, speakers) = extract(data, n_seg, far_ch, cache)
    print(f"\nAliMeeting（{data.name}）：{meetings} 场会议、{speakers} 个人（{len(per)} 个有干净的话段）；每人每类最多 {n_seg} 句；"
          f"远场第 {far_ch + 1} 通道；只取说话时没有别人同时开口的片段；「我的声音」= 整句（近讲 + 远场）建，留一法")
    sc = scores(per)
    single = table(sc, "每一档单独看：只听开头这么久，判一次")
    cum = table(cumulative(sc), "边说边判、认出一次就算：听到这一秒为止，有没有哪一次过了线")
    out.write_text(json.dumps({"meetings": meetings, "speakers": speakers, "with_segments": len(per),
                               "n_seg": n_seg, "far_ch": far_ch,
                               "single": {str(p): {str(l): v for l, v in row.items()} for p, row in single.items()},
                               "cumulative": {str(p): {str(l): v for l, v in row.items()} for p, row in cum.items()}},
                              ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n写了 {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
