# -*- coding: utf-8 -*-
"""用公开数据集验证声纹「是不是凭声音认人、离远还认不认得」
（2026-12-18 zhp「找一些开源的评测集来验证效果」）。

数据：AliMeeting（OpenSLR 119，CC BY-SA 4.0，中文真实会议）。同一个人同一时刻录了两路——
耳机近讲（near）+ 房间里 8 麦阵列远场（far）。官方分三份：训练集 212 场（我们用不上，声纹
模型是预训练好的）、评测集 Eval_Ali.tar.gz（3.4GB，8 场 25 人）、测试集 Test_Ali.tar.gz
（9.6GB，20 场 60 人），三份的说话人不重复。线在评测集上定，拿到测试集上验——测试集的人
在定线时一个都没见过。把一份解压到一个空目录（近讲、远场解压在同一个目录下），再传进来。

做法：对每场会议的每个人 S，把 S 当成「我」，再比四类句子和「我的声音」多像：
  我·近     S 的近讲句（留一法，不拿自己比自己）       —— 我坐在电脑前说话
  我·远     S 的远场句                               —— 我离远说话（刚进门喊它）
  别人·近   同场其他人的近讲句                        —— 别人凑近说
  别人·远   同场其他人的远场句                        —— 别人离远说
「我的声音」用两种建法各算一遍（线上是拿所有标了「是我」的话建的）：
  只用近讲    —— 我的声纹只见过我在近处说的话
  近讲+远场   —— 我离远说的话也标了「是我」、一起建进去
另算四样：
  线画在哪   —— 线从 0.40 到 0.70 扫一遍：漏掉多少我的话、放进多少别人的话
  某一个人当我 —— 把某一个具体的人当成「我」，其余所有人、不分哪场会议，全算别人（线上的形状）
  认人       —— 在全部人里挑最像的那个；每人一半的话建声纹、另一半来认，近处和离远分开算
  拿几句建   —— 声纹只拿 2 / 4 / 6 / 8 / 12 句建（近讲、远场各一半），其余的话当考题
只取说话时没有别人同时开口的片段，每句截到 seg_s 秒。指纹走线上同一个函数
infrastructure.perception.voiceprint.embed，分得开程度用成绩单同一个 separability / verdict。
只比声纹、不看音量。不打印任何转写文字（标注文件里有文字，只取起止时间）。

用法（在仓库根目录）：
  python tools/voice-eval/alimeeting_eval.py <解压目录> <输出json> [每类最多句数=12] [每句秒数=6] [远场通道=0]
输出 json 旁边会留一份同名 .npz 指纹缓存；已有缓存时不重新提指纹（键含句数/秒数/通道）。
"""
from __future__ import annotations

import json
import logging
import math
import re
import sys
import wave
from pathlib import Path

import numpy as np

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))
logging.disable(logging.CRITICAL)

from infrastructure.perception import utterance_archive as ua  # noqa: E402

SR = 16000
MIN_S = 3.0                 # 不到 3 秒的干净片段不要
KEYS = ("near", "far", "mixed_near", "mixed_far")
REF_MODES = ("near", "near+far")     # 「我的声音」怎么建
LINES = (0.40, 0.45, 0.50, 0.55, 0.60, 0.65, 0.70)      # 「是不是我」的线扫一遍
MAIN_LINES = (0.50, 0.55, 0.60)       # 认人 / 声纹拿几句建的表里报这三条线
ENROLL_NS = (2, 4, 6, 8, 12)          # 声纹只拿几句建
_IV_RE = re.compile(r'xmin = ([\d.eE+-]+)\s*\n\s*xmax = ([\d.eE+-]+)\s*\n\s*text = "((?:[^"]|"")*)"', re.S)


def parse_tg(path: Path) -> dict[str, list[tuple[float, float]]]:
    """每个说话人的说话区间（只要起止时间，不要文字）。"""
    tiers: dict[str, list[tuple[float, float]]] = {}
    for block in path.read_text(encoding="utf-8").split('class = "IntervalTier"')[1:]:
        name = re.search(r'name = "([^"]+)"', block).group(1)
        ivs = []
        for m in _IV_RE.finditer(block):
            a, b, text = float(m.group(1)), float(m.group(2)), m.group(3).replace('""', '"').strip()
            if text and text != "<eps>" and b - a > 0.2:
                ivs.append((a, b))
        tiers[name] = ivs
    return tiers


def free_ranges(ivs, others, min_s: float = MIN_S) -> list[tuple[float, float]]:
    """S 的话段里，没有别人同时说话、够长的部分。"""
    out = []
    for a, b in ivs:
        cuts = sorted((max(a, c), min(b, d)) for c, d in others if c < b and d > a)
        cur = a
        for c, d in cuts:
            if c > cur and c - cur >= min_s:
                out.append((cur, c))
            cur = max(cur, d)
        if b > cur and b - cur >= min_s:
            out.append((cur, b))
    return out


def overlap_ranges(ivs, others, min_s: float = MIN_S) -> list[tuple[float, float]]:
    """S 和别人同时说话、够长的部分。"""
    return [(max(a, c), min(b, d)) for a, b in ivs for c, d in others if min(b, d) - max(a, c) >= min_s]


def cut(w: wave.Wave_read, a: float, b: float, ch: int) -> np.ndarray:
    """从 wav 里截 [a, b) 秒；多通道的取第 ch 通道。"""
    w.setpos(int(a * SR))
    nch = w.getnchannels()
    x = np.frombuffer(w.readframes(int((b - a) * SR)), dtype=np.int16)
    if nch > 1:
        x = x[: len(x) // nch * nch].reshape(-1, nch)[:, ch]
    return x


def pick(ranges, n: int, seg_s: float) -> list[tuple[float, float]]:
    """按时间摊开取 n 段，每段最多 seg_s 秒。"""
    ranges = sorted(ranges)
    if not ranges:
        return []
    step = max(1, len(ranges) // n)
    return [(a, min(b, a + seg_s)) for a, b in ranges[::step][:n]]


def level_db(x: np.ndarray) -> float:
    v = x.astype("float64")
    rms = float(np.sqrt(np.mean(v * v))) if v.size else 0.0
    return 20 * math.log10(max(rms, 1.0) / 32768.0)


def extract(data: Path, n_seg: int, seg_s: float, far_ch: int, cache: Path):
    """逐场逐人提指纹。返回 ({(会议, 说话人): {类: [单位向量…], "db_类": [dB…]}}, 会议数)。"""
    from infrastructure.perception.voiceprint import embed

    if cache.exists():
        z = np.load(cache, allow_pickle=False)
        meta = json.loads(str(z["meta"]))
        per = {}
        for i, (m, s, key, d) in enumerate(meta):
            rec = per.setdefault((m, s), {k: [] for k in KEYS + tuple(f"db_{k}" for k in KEYS)})
            rec[key].append(ua._unit(z["emb"][i]))
            rec[f"db_{key}"].append(d)
        print(f"（用缓存 {cache.name}，没有重新提指纹）")
        return per, len({m for m, _s in per})
    far = next(iter(sorted(data.glob("*/*_far/audio_dir"))), None)
    if far is None:
        raise SystemExit(f"{data} 下没找到 */*_far/audio_dir（Eval_Ali / Test_Ali 解压在哪个目录就传哪个）")
    root = far.parents[1]                       # Eval_Ali / Test_Ali
    near = root / f"{root.name}_near" / "audio_dir"
    if not near.is_dir():
        raise SystemExit(f"没找到近讲录音目录 {near}（近讲和远场要解压在同一个目录下）")
    tg = far.parent / "textgrid_dir"
    per = {}
    for tg_path in sorted(tg.glob("*.TextGrid")):
        m = tg_path.stem
        tiers = parse_tg(tg_path)
        spks = sorted(tiers)
        wf = wave.open(str(next(far.glob(f"{m}_*.wav"))))
        wn = {}
        for s in spks:
            p = near / f"{m}_N_{s.split('_')[-1]}.wav"
            if not p.exists():
                raise SystemExit(f"没找到 {m} 里 {s} 的近讲录音 {p}")
            wn[s] = wave.open(str(p))
        try:
            for s in spks:
                others = [iv for o in spks if o != s for iv in tiers[o]]
                clean, mixed = free_ranges(tiers[s], others), overlap_ranges(tiers[s], others)
                rec: dict[str, list] = {}
                for key, w, ch, ranges, cap in (
                    ("near", wn[s], 0, clean, n_seg), ("far", wf, far_ch, clean, n_seg),
                    ("mixed_near", wn[s], 0, mixed, max(4, n_seg // 3)),
                    ("mixed_far", wf, far_ch, mixed, max(4, n_seg // 3)),
                ):
                    embs, dbs = [], []
                    for a, b in pick(ranges, cap, seg_s):
                        x = cut(w, a, b, ch)
                        e = embed(x.tobytes())
                        if e is None:
                            continue
                        embs.append(ua._unit(e))
                        dbs.append(level_db(x))
                    rec[key], rec[f"db_{key}"] = embs, dbs
                per[(m, s)] = rec
        finally:
            wf.close()
            for w in wn.values():
                w.close()
        print(f"  {m}: {len(spks)} 人 " + " ".join(
            f"{s[-7:]}(近{len(per[(m, s)]['near'])}/远{len(per[(m, s)]['far'])})" for s in spks), flush=True)
    meta = [(m, s, key, d) for (m, s), rec in sorted(per.items()) for key in KEYS for d in rec[f"db_{key}"]]
    np.savez(cache, emb=np.stack([e for (_m, _s), rec in sorted(per.items()) for key in KEYS for e in rec[key]]),
             meta=json.dumps(meta, ensure_ascii=False))
    return per, len(list(tg.glob("*.TextGrid")))


def build_rows(per, ref_mode: str) -> list[dict]:
    """每人当一次「我」：我的话留一法，别人的话和「我的声音」的整个中心比。"""
    rows = []
    for (m, s), rec in sorted(per.items()):
        pool = rec["near"] + (rec["far"] if ref_mode == "near+far" else [])
        if len(pool) < 2:
            continue
        for key, cls in (("near", "me_near"), ("far", "me_far"), ("mixed_near", "mixed_near"), ("mixed_far", "mixed_far")):
            for e, d in zip(rec[key], rec[f"db_{key}"]):
                rest = [p for p in pool if p is not e]
                rows.append({"m": m, "who": s, "cls": cls, "db": d, "score": ua._cos_to(e, rest) if rest else None})
        for o in sorted(k[1] for k in per if k[0] == m and k[1] != s):
            for key, cls in (("near", "other_near"), ("far", "other_far")):
                for e, d in zip(per[(m, o)][key], per[(m, o)][f"db_{key}"]):
                    rows.append({"m": m, "who": s, "cls": cls, "db": d, "score": ua._cos_to(e, pool)})
    return rows


def summarize(rows: list[dict], title: str) -> dict:
    def vals(cls: str) -> list[float]:
        return [r["score"] for r in rows if r["cls"] == cls and r["score"] is not None]

    print(f"\n【{title}】")
    print("四类句子和「我的声音」的像度（每个数字都是一个人的一句）：")
    for cls, name in (("me_near", "我·近  "), ("me_far", "我·远  "), ("other_near", "别人·近"), ("other_far", "别人·远")):
        v, d = sorted(vals(cls)), [r["db"] for r in rows if r["cls"] == cls and r["score"] is not None]
        print(f"  {name}  {len(v):3d} 句   中位 {np.median(v):.2f}   最低 {v[0]:.2f}   最高 {v[-1]:.2f}"
              f"   | 音量中位 {np.median(d):.0f}dB")
    stats = {}
    for pos, neg, label in (("me_near", "other_near", "我·近   vs 别人·近"), ("me_near", "other_far", "我·近   vs 别人·远"),
                            ("me_far", "other_near", "我·远   vs 别人·近"), ("me_far", "other_far", "我·远   vs 别人·远")):
        st = ua.separability(vals(pos), vals(neg))
        stats[f"{pos}|{neg}"] = st
        if st["errors"] is not None:
            print(f"  {label}：判错 {st['errors']}/{st['n_me'] + st['n_other']}（我 {st['err_me']} / 别人 {st['err_other']}），"
                  f"最合适的线 {st['line']:.2f} → {ua.verdict(st)}")
    print("线画在不同位置：线以下算别人（我的话被扔掉 = 漏），"
          "线以上算我（别人的话被当成我说的 = 进）")
    print("     线    我·近 漏    我·远 漏     别人·近 进   别人·远 进    合计判错")
    lines_out = {}
    n_all = sum(len(vals(cls)) for cls in ("me_near", "me_far", "other_near", "other_far"))
    for t in LINES:
        c = {cls: sum(1 for v in vals(cls) if (v < t if cls.startswith("me_") else v >= t)) for cls in
             ("me_near", "me_far", "other_near", "other_far")}
        lines_out[t] = c
        bad = sum(c.values())
        print(f"   {t:.2f}   {c['me_near']:3d}/{len(vals('me_near')):<4d} {c['me_far']:4d}/{len(vals('me_far')):<5d}"
              f"      {c['other_near']:3d}/{len(vals('other_near')):<4d}  {c['other_far']:3d}/{len(vals('other_far')):<5d}"
              f"   {bad:4d}/{n_all}（{bad / max(n_all, 1) * 100:.2f}%）")
    for key, name in (("mixed_near", "近讲里混进别人"), ("mixed_far", "远场里混进别人")):
        v = vals(key)
        if v:
            print(f"  {name}：{len(v)} 句，过 0.45 的 {sum(1 for x in v if x >= 0.45)} 句，"
                  f"过 0.40 的 {sum(1 for x in v if x >= 0.40)} 句")
    return {"stats": stats, "lines": lines_out}


def one_vs_all(per) -> list[dict]:
    """把某一个具体的人当成「我」（他的近讲 + 远场一起建声纹），其余所有人、不分哪场会议，
    全算别人。线上就是这个形状：只有一个「我」，其余都是别人。"""
    out = []
    for (m, s), rec in sorted(per.items()):
        pool = rec["near"] + rec["far"]
        if len(pool) < 2:
            continue
        me = [ua._cos_to(e, [p for p in pool if p is not e]) for e in pool]
        oth = [ua._cos_to(e, pool) for (_m, s2), r in per.items() if s2 != s for key in ("near", "far") for e in r[key]]
        st = ua.separability(me, oth)
        out.append({"m": m, "who": s, "n_me": len(me), "n_other": len(oth), "errors": st["errors"],
                    "err_me": st["err_me"], "err_other": st["err_other"], "line": st["line"], "eer": st["eer"],
                    # 每条线一行：[线, 我漏, 我的句数, 别人进, 别人的句数]
                    "at": [[t, sum(1 for v in me if v < t), len(me), sum(1 for v in oth if v >= t), len(oth)] for t in MAIN_LINES],
                    "me_min": min(me), "other_max": max(oth)})
    return out


def summarize_one_vs_all(rows: list[dict]) -> dict:
    print("\n【把某一个具体的人当成「我」：他的近讲 + 远场一起建声纹，其余所有人全算别人】")
    print("  逐个人（只列有错的）：会议 说话人  最合适的一条线下判错(我漏/别人进)  " + "  ".join(
        f"线 {t:.2f}：我漏/别人进" for t in MAIN_LINES) + "  我的最低  别人的最高")
    for r in rows:
        if r["errors"] == 0 and all(a[1] == 0 and a[3] == 0 for a in r["at"]):
            continue
        print(f"  {r['m'].split('_')[0]} {r['who'][-5:]}   {r['errors']}（{r['err_me']}/{r['err_other']}）"
              + "   " + "   ".join(f"{a[1]}/{a[3]}" for a in r["at"])
              + f"   {r['me_min']:.2f}   {r['other_max']:.2f}")
    clean = sum(1 for r in rows if r["errors"] == 0)
    print(f"  {len(rows)} 个人里，最合适的一条线下一句不错的 {clean} 个。")
    for j, t in enumerate(MAIN_LINES):
        miss, n_me = sum(r["at"][j][1] for r in rows), sum(r["at"][j][2] for r in rows)
        inn, n_oth = sum(r["at"][j][3] for r in rows), sum(r["at"][j][4] for r in rows)
        per_head = sorted(r["at"][j][3] for r in rows)
        print(f"  线画 {t:.2f}：我漏 {miss}/{n_me}，别人进 {inn}/{n_oth}（{inn / max(n_oth, 1) * 100:.3f}%）；"
              f"单看每个人，别人进得最多的那个进了 {per_head[-1]} 句")
    return {"rows": rows, "clean": clean}


def enroll_size(per, draws: int = 20) -> list[dict]:
    """声纹只拿 N 句建（近讲、远场交替、各一半），这个人的其余话当考题，同场别人的话当旁人。
    每人重复 draws 次随机抽。回答「要标几句话才够用」。"""
    rng = np.random.default_rng(20261218)
    by_meeting: dict[str, list] = {}
    for k in per:
        by_meeting.setdefault(k[0], []).append(k)
    need = max(ENROLL_NS) // 2
    spks = sorted(k for k, v in per.items() if len(v["near"]) >= need and len(v["far"]) >= need)
    out = []
    for n in ENROLL_NS:
        cnt = {t: {c: [0, 0] for c in ("me_near", "me_far", "other_near", "other_far")} for t in MAIN_LINES}   # [错数, 句数]
        for k in spks:
            r = per[k]
            for _ in range(draws):
                order = {key: list(rng.permutation(len(r[key]))) for key in ("near", "far")}
                prof = []
                for j in range(n):
                    key = ("near", "far")[j % 2]
                    prof.append(r[key][order[key][j // 2]])
                c = ua._unit(np.mean(prof, axis=0))
                for key in ("near", "far"):
                    for i in order[key][n // 2:]:
                        v = float(np.dot(r[key][i], c))
                        for t in MAIN_LINES:
                            cnt[t][f"me_{key}"][1] += 1
                            cnt[t][f"me_{key}"][0] += v < t
                for k2 in by_meeting[k[0]]:
                    if k2 == k:
                        continue
                    for key in ("near", "far"):
                        for e in per[k2][key]:
                            v = float(np.dot(e, c))
                            for t in MAIN_LINES:
                                cnt[t][f"other_{key}"][1] += 1
                                cnt[t][f"other_{key}"][0] += v >= t
        out.append({"n": n, "people": len(spks), "draws": draws,
                    "cells": {str(t): {c: v for c, v in cnt[t].items()} for t in MAIN_LINES}})
    return out


def summarize_enroll(res: list[dict]) -> None:
    if not res or not res[0]["people"]:
        print("\n【声纹只拿几句建】没有人的近讲、远场各够 6 句，这项不算")
        return
    print(f"\n【声纹只拿 N 句建：近讲、远场各一半，这个人的其余话当考题】"
          f"（{res[0]['people']} 个人，每人随机抽 {res[0]['draws']} 遍）")
    print("  拿几句    " + "    ".join(f"线 {t:.2f}：我漏（近 / 远）   同场别人进（近 / 远）" for t in MAIN_LINES))

    def pct(cell: dict, prefix: str, fmt: str) -> str:
        tot = cell[f"{prefix}_near"][1] + cell[f"{prefix}_far"][1]
        bad = cell[f"{prefix}_near"][0] + cell[f"{prefix}_far"][0]
        return (f"{bad / max(tot, 1) * 100:{fmt}}%（{cell[f'{prefix}_near'][0] / max(cell[f'{prefix}_near'][1], 1) * 100:{fmt}} / "
                f"{cell[f'{prefix}_far'][0] / max(cell[f'{prefix}_far'][1], 1) * 100:{fmt}}）")

    for r in res:
        print(f"   {r['n']:2d} 句    " + "    ".join(
            f"{pct(r['cells'][str(t)], 'me', '.1f')}   {pct(r['cells'][str(t)], 'other', '.2f')}" for t in MAIN_LINES))


def identify(per, lines=MAIN_LINES) -> dict:
    """认人：在全部人里挑最像的那个。

    每个人的话对半分（按奇偶），一半建声纹（近讲 + 远场一起），另一半拿来认；两半互换
    再跑一遍，每句话都被认一次。另按线报「是不是我」：和自己声纹的像度不到 line =
    我的话被扔掉；别人里最像的那个到了 line = 别人的话被当成我。只比声纹，不看音量。"""
    spks = sorted(k for k, v in per.items() if len(v["near"]) >= 4 and len(v["far"]) >= 4)
    skipped = [{"m": k[0], "who": k[1], "near": len(v["near"]), "far": len(v["far"])} for k, v in per.items() if k not in spks]
    tries = {"near": [], "far": []}
    for parity in (0, 1):
        prof = {k: ua._unit(np.mean([e for key in ("near", "far")
                                     for i, e in enumerate(per[k][key]) if i % 2 == parity], axis=0))
                for k in spks}
        for k in spks:
            for key in ("near", "far"):
                for i, e in enumerate(per[k][key]):
                    if i % 2 == parity:
                        continue
                    sims = sorted((float(np.dot(e, p)), kk) for kk, p in prof.items())
                    tries[key].append({"true": k, "pred": sims[-1][1], "ok": sims[-1][1] == k,
                                       "own": float(np.dot(e, prof[k])), "other_max": sims[-2][0] if sims[-2][1] != k else sims[-3][0]})
    out: dict[str, object] = {"people": len(spks)}
    for key in ("near", "far"):
        r = tries[key]
        out[key] = {"n": len(r), "correct": sum(x["ok"] for x in r),
                    "at": [[t, sum(1 for x in r if x["own"] < t), sum(1 for x in r if x["other_max"] >= t)] for t in lines]}
    conf: dict[str, int] = {}
    for r in tries.values():
        for x in r:
            if not x["ok"]:
                k = f"{x['true'][1]}→{x['pred'][1]}"       # 说话人编号在整套数据里唯一
                conf[k] = conf.get(k, 0) + 1
    out["confusion"] = conf
    # 逐人：他近处的话、离远说的话各认对几句（说话人编号在整套数据里唯一）
    per_person = {k[1]: {key: [0, 0] for key in ("near", "far")} for k in spks}
    for key in ("near", "far"):
        for x in tries[key]:
            pp = per_person[x["true"][1]][key]
            pp[0] += int(x["ok"])
            pp[1] += 1
    out["per_person"] = per_person
    out["skipped"] = skipped
    return out


def summarize_identify(res: dict) -> None:
    print(f"\n【认人：在 {res['people']} 个人里挑最像的那个。"
          f"每个人一半的话建声纹（近 + 远），另一半拿来认】")
    if not res["people"]:
        print("  没有人的干净的话够 4 句，这一项不算")
        return
    if res.get("skipped"):
        print(f"  （另有 {len(res['skipped'])} 个人干净的话不够 4 句，没进这一项："
              + "，".join(f"{x['who']} 近{x['near']}/远{x['far']}" for x in res["skipped"]) + "）")
    for key, name in (("near", "近处的话"), ("far", "离远说的话")):
        r = res[key]
        print(f"  {name}：认对 {r['correct']}/{r['n']}（{r['correct'] / r['n'] * 100:.1f}%）")
    if res["confusion"]:
        print("  认错的（谁的 → 被认成谁，次数）：" + "；".join(
            f"{k.replace('→', ' → ')}（{n}）" for k, n in sorted(res["confusion"].items(), key=lambda kv: -kv[1])))
    all_right = sorted(k for k, pp in res["per_person"].items() if all(a == b for a, b in pp.values()))
    print(f"  逐个人看：{len(all_right)}/{res['people']} 个人近处、离远说的话全部认对")
    for k in sorted(res["per_person"]):
        pp = res["per_person"][k]
        if k not in all_right:
            print(f"    {k}：" + "，".join(f"{name} {a}/{b}" for (a, b), name in zip(
                (pp["near"], pp["far"]), ("近处", "离远")) if a != b))
    for j, row in enumerate(res["near"]["at"]):
        t = row[0]
        miss = row[1] + res["far"]["at"][j][1]
        fa = row[2] + res["far"]["at"][j][2]
        n_all = res["near"]["n"] + res["far"]["n"]
        print(f"  另按「是不是我」的线 {t:.2f}：我的话被扔掉 {miss}/{n_all}；"
              f"别人的话被当成「某个人」 {fa}/{n_all}"
              f"（全部 {res['people']} 个人都登了记才有这一项；只登记一个「我」时看上一节）")


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print(__doc__)
        return 2
    data, out = Path(argv[1]), Path(argv[2])
    n_seg = int(argv[3]) if len(argv) > 3 else 12
    seg_s = float(argv[4]) if len(argv) > 4 else 6.0
    far_ch = int(argv[5]) if len(argv) > 5 else 0
    per, n_meetings = extract(data, n_seg, seg_s, far_ch, out.with_suffix(f".n{n_seg}-s{seg_s:g}-c{far_ch}.npz"))
    result: dict[str, object] = {"n_seg": n_seg, "seg_s": seg_s, "far_ch": far_ch, "meetings": n_meetings,
                                 "people": len(per)}
    print(f"\nAliMeeting（{data.name}）：{n_meetings} 场会议、{len(per)} 个人；"
          f"每句最多 {seg_s:g} 秒，每类每人最多 {n_seg} 句；"
          f"远场第 {far_ch + 1} 通道；只取说话时没有别人同时开口的片段")
    for ref_mode in REF_MODES:
        rows = build_rows(per, ref_mode)
        how = "只用近讲建" if ref_mode == "near" else "近讲 + 我离远说的话一起建"
        result[ref_mode] = {"rows": rows, **summarize(rows, f"我的声音：{how}")}
    result["one_vs_all"] = summarize_one_vs_all(one_vs_all(per))
    ident = identify(per)
    summarize_identify(ident)
    result["identify"] = ident
    result["enroll"] = enroll_size(per)
    summarize_enroll(result["enroll"])
    out.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
