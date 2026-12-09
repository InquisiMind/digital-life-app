#!/usr/bin/env python3
"""ASR 值守层质量评测台（2026-12-09 zhp：切流前先证明质量达标）。

同一批 TTS 合成语料喂两道本地裁判，云端（豆包 sauc）是现任基准不复测：
  - KWS（值守层目标引擎）：唤醒句要命中（召回率）、陷阱句不能命中（误触发 FAR）
  - SenseVoice 本地全量 ASR：转写与参考文本比对 CER（若换全量降级路线的质量证据）

语料三族：
  wake  唤醒句（唤醒词裸喊/带命令/句中）——期望 KWS 命中
  trap  陷阱句（节气「小满」、近似音「马力/蚂蚁」、普通指令）——期望不命中
  silence 纯静音——期望不命中

盲区（诚实列）：TTS 语料比真人干净，数字=上界；真人朗读验证门（安静屋/
嘈杂/音乐/插喊）仍是切流前的独立一道。CER 口径=去标点后字符 Levenshtein。

用法：
  python3 scripts/eval_standby_asr.py            # 合成+跑测
  python3 scripts/eval_standby_asr.py --reuse    # 复用上次合成音频
"""
from __future__ import annotations

import argparse
import asyncio
import glob
import json
import os
import subprocess
import sys
import wave
from pathlib import Path

WORK = Path("/tmp/eval-standby-asr")
EDGE_VOICE = "zh-CN-XiaoxiaoNeural"

# 语料（文本, 目标唤醒词 or None）。唤醒词=小满生产配置真实词表。
CASES = [
    # ── wake：期望命中 ──
    ("小满", "小满"),
    ("小满，帮我看看今天的日程", "小满"),
    ("喂，小满，你在吗", "小满"),
    ("那个方案挺好的，小满你觉得呢", "小满"),
    ("小马，你可以休息了", "小马"),
    ("贝塔，去把那个文件整理一下", "贝塔"),
    ("小满，把客厅的灯关掉", "小满"),
    ("等等，先叫一下小满过来", "小满"),
    # ── trap：期望不命中 ──
    ("二十四节气里的小满在五月份", None),          # 语义陷阱：句中有「小满」
    ("这台车的马力真不错", None),                   # 近似音：马力
    ("小蚂蚁搬家了，好可爱", None),                 # 近似音：小蚂
    ("帮我订一个明天早上八点的闹钟", None),
    ("今天天气真不错啊", None),
    ("把这个文件发给老王", None),
]


def cer(ref: str, hyp: str) -> float:
    """去标点/空白后字符级 Levenshtein / 参考长度。"""
    strip = "，。？！,.?!：:；;、·—…\"\"''「」《》 \t\n"
    r = [c for c in (ref or "") if c not in strip]
    h = [c for c in (hyp or "") if c not in strip]
    if not r:
        return 0.0 if not h else 1.0
    prev = list(range(len(h) + 1))
    for i, rc in enumerate(r, 1):
        cur = [i]
        for j, hc in enumerate(h, 1):
            cur.append(min(prev[j] + 1, cur[-1] + 1, prev[j - 1] + (rc != hc)))
        prev = cur
    return prev[-1] / len(r)


async def synth_corpus(reuse: bool) -> list[dict]:
    """edge-tts 合成 → afconvert 转 16k 单声道 int16 wav。返回
    [{text, target, wav}]。"""
    WORK.mkdir(parents=True, exist_ok=True)
    import edge_tts

    out = []
    for i, (text, target) in enumerate(CASES):
        wav = WORK / f"case{i:02d}.wav"
        if not (reuse and wav.exists()):
            mp3 = WORK / f"case{i:02d}.mp3"
            await edge_tts.Communicate(text, EDGE_VOICE).save(str(mp3))
            subprocess.run(
                ["afconvert", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1",
                 str(mp3), str(wav)],
                check=True, capture_output=True)
            mp3.unlink()
        with wave.open(str(wav)) as w:
            pcm = w.readframes(w.getnframes())
        out.append({"text": text, "target": target, "wav": str(wav), "pcm": pcm})
        print(f"  合成 [{i}] {text}")
    return out


def load_kws():
    """生产同款 KWS：模型= models/kws/ 发现，词表=小满生产词表（同源生成）。"""
    from infrastructure.perception.audio_sense.standby import (
        default_model_dir, keywords_file_for, resolve_wake_words,
    )
    model_dir = default_model_dir()
    if model_dir is None:
        return None, "models/kws 无模型"
    words = resolve_wake_words("6f307170-b126-48d5-b549-663545a2c061") or \
        ["小满", "贝塔", "小马"]
    kf = keywords_file_for(words, WORK / "keywords.txt",
                           tokens_file=model_dir / "tokens.txt")
    if kf is None:
        return None, "词表生成失败"
    from infrastructure.perception.audio_sense.kws import SherpaOnnxKWS
    return SherpaOnnxKWS(model_dir, kf, keywords_threshold=0.5), \
        f"words={words} model={model_dir.name} thr=0.5"


def read_wav16k(path: str):
    with wave.open(path) as w:
        assert w.getframerate() == 16000 and w.getnchannels() == 1, path
        return w.readframes(w.getnframes())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--reuse", action="store_true", help="复用上次合成音频")
    args = ap.parse_args()

    import numpy as np
    print("== 合成语料 ==")
    corpus = asyncio.run(synth_corpus(args.reuse))

    print("== KWS 裁判 ==")
    kws, kws_note = load_kws()
    print(f"  {kws_note if kws is None else 'loaded'}")

    print("== SenseVoice 裁判 ==")
    from infrastructure.perception.local_speech import LocalSenseVoiceASR
    sv = LocalSenseVoiceASR()
    sv_on = sv.available()
    print(f"  {'loaded' if sv_on else '模型未装机，跳过 CER'}")

    print("== 热词版 transducer 裁判（2026-12-09 本地热词正解）==")
    from infrastructure.perception.local_speech import LocalHotwordASR
    hw = LocalHotwordASR(wake_words=["小满"])
    hw_on = hw.available()
    print(f"  {'loaded' if hw_on else '模型未装机，跳过'}")

    kws_rows, sv_rows, hw_rows = [], [], []
    for c in corpus:
        pcm = c["pcm"]
        hit = None
        if kws is not None:
            kws.reset()
            h = kws.feed(np.frombuffer(pcm, dtype=np.int16))
            hit = h.keyword if h else None
        hyp = sv.transcribe(pcm, 16000) if sv_on else ""
        kws_rows.append({"text": c["text"], "target": c["target"],
                         "hit": hit, "ok": (hit == c["target"]) if c["target"]
                         else (hit is None)})
        if sv_on:
            sv_rows.append({"text": c["text"], "cer": round(cer(c["text"], hyp), 3),
                            "hyp": hyp[:40]})
        if hw_on:
            import time as _t
            _t0 = _t.time()
            hw_hyp = hw.transcribe(pcm, 16000)
            _dt = _t.time() - _t0
            hw_rows.append({"text": c["text"], "cer": round(cer(c["text"], hw_hyp), 3),
                            "hyp": hw_hyp[:40], "sec": round(_dt, 2)})
        flag = "✓" if kws_rows[-1]["ok"] else "✗"
        print(f"  [{flag}] {c['text']}  目标={c['target'] or '—'} KWS命中={hit or '—'}"
              + (f"  CER={sv_rows[-1]['cer']}" if sv_on else ""))

    print("\n== 汇总 ==")
    wake = [r for r in kws_rows if r["target"]]
    trap = [r for r in kws_rows if not r["target"]]
    recall = sum(1 for r in wake if r["ok"]) / max(len(wake), 1)
    far = sum(1 for r in trap if not r["ok"]) / max(len(trap), 1)
    print(f"KWS 唤醒词召回: {recall:.0%} ({sum(1 for r in wake if r['ok'])}/{len(wake)})")
    print(f"KWS 误触发 FAR: {far:.0%} ({sum(1 for r in trap if not r['ok'])}/{len(trap)})")
    if sv_rows:
        sv_wake_ok = sum(1 for r, c in zip(sv_rows, kws_rows)
                         if c["target"] and c["target"] in r["hyp"])
        sv_trap_ok = sum(1 for r, c in zip(sv_rows, kws_rows)
                         if not c["target"]
                         and not any(w in r["hyp"] for w in ("小满", "贝塔", "小马")))
        print(f"SenseVoice 兼任唤醒判定: 召回 {sv_wake_ok}/{len(wake)}"
              f"，陷阱误判 {len(trap) - sv_trap_ok}/{len(trap)}")
    if sv_rows:
        avg = sum(r["cer"] for r in sv_rows) / len(sv_rows)
        worst = max(sv_rows, key=lambda r: r["cer"])
        print(f"SenseVoice CER 均值: {avg:.1%}（最差: {worst['text']} → {worst['cer']:.0%}）")
        print(f"  hyp 样例: {json.dumps(sv_rows[:3], ensure_ascii=False)}")
    if hw_rows:
        avg = sum(r["cer"] for r in hw_rows) / len(hw_rows)
        wrote = sum(1 for r, c in zip(hw_rows, kws_rows)
                    if c["target"] == "小满" and "小满" in r["hyp"])
        hw_wake_cases = sum(1 for c in kws_rows if c["target"] == "小满")
        total_t = sum(r["sec"] for r in hw_rows)
        print(f"热词版 transducer: CER 均值 {avg:.1%}；唤醒句写出「小满」"
              f" {wrote}/{hw_wake_cases}（热词效果核心指标）")
        print(f"  转写耗时合计 {total_t:.1f}s；hyp 样例: "
              f"{json.dumps(hw_rows[:4], ensure_ascii=False)}")
    (WORK / "report.json").write_text(json.dumps(
        {"kws": kws_rows, "sensevoice": sv_rows, "hotword": hw_rows},
        ensure_ascii=False, indent=1),
        encoding="utf-8")
    print(f"明细: {WORK / 'report.json'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
