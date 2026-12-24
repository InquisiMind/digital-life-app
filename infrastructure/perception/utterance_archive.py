# -*- coding: utf-8 -*-
"""话语存档（标注用）：一句话的音频 + 文字留下来，接人工标注，后台出成绩单。

为什么要有它（2026-12-17 zhp「我只管标注，后台自动加工」）：排查「这句话到底
是谁说的」时，线上每句的音频说完就扔（只有旧声纹分支才攒，真机声纹是关的），
想回头听、想改了代码重算都没料。这里自己攒自己存，不动声纹分支。

落在 apps/<实例>/data/perception/utterance_archive/：
  audio/<行号>.wav   这一句的 16k/16bit/单声道音频（行号 = 对话账本行 id）
  index.jsonl        每句一行：行号、时间、文字、线上给的说话人、时长、音量、质量档
  labels.json        人工标注，按行号存：me / mixed / other（或注册成员名）
  reports/latest.txt 最近一次自动算的成绩单（只给人看，不改线上任何判断）

保留期（2026-12-24 zhp 定，此前是 2026-12-17 的「永不自动删」）：音频文件
按标注分流——人工标注过的行**永留**（说话人标注建的声纹注册表每轮重算时
就是回来读这些已标注行的音频当参考样本，注册表本身不存音频副本也不存路
径，所以「被当作运算样本引用的」⊆「标注过的」，按标注保护 = 多保护一层）；
没标注过的音频 1 天后删（env UTTERANCE_AUDIO_RETENTION_DAYS 可调，由
scheduler/retention_gc 定时清，口径在本模块 prune_archive_audio）。文字
记录、标注记录、成绩单（index.jsonl、labels.json、reports/）**永不自动
删**——对话记录本身是产品。

开关：系统设置 → 语音「话语存档（标注用）」，落 config/local.yaml 的
perception.stream_asr.archive，默认关。关着时不存音频，标注照样能存（只是没料可算）。
存的是麦克风里所有人的话，所以默认关。
"""

from __future__ import annotations

import json
import logging
import math
import os
import stat
import threading
import time
import wave
from pathlib import Path
from typing import Any, Iterable, Sequence

import numpy as np
import yaml

from infrastructure.config import get_system_config_path

logger = logging.getLogger(__name__)

RATE = 16000                 # 存档格式：16k / 16bit / 单声道（与上行一致）
BYTES_PER_SAMPLE = 2
_SWITCH_LEAF = ("perception", "stream_asr", "archive")   # config/local.yaml 里的叶子

LABELS = ("me", "mixed", "other")
LABEL_TEXT = {"me": "是我", "mixed": "混", "other": "不是我"}

MIN_SECONDS = 2.0            # 不到 2 秒的句子指纹不可靠（voiceprint.assess_quality 同口径），不算
MIN_SIDE = 10                # 「是我」「不是我」哪边少于这么多句，成绩单不下结论
# 音量分档线（dBFS）。只是麦克风收到的大小：离得远、说得轻、背对着都会小，不等于远近。
_DB_BUCKETS: tuple[tuple[float | None, str], ...] = (
    (-30.0, "≥ -30dB（响）"),
    (-40.0, "-30 ~ -40dB"),
    (None, "< -40dB（轻）"),
)
# 判定只比声纹，不用音量：指纹本身不看音量大小（2026-12-18 实测，所有句子拉平音量再提
# 指纹，像度一模一样）。音量只用来分档给人看——离得远、说得轻的句子对不对。


# ── 开关 ──────────────────────────────────────────────────────────────

_switch_cache: dict[tuple[str, ...], dict[str, Any]] = {}   # {叶子: {"stamp": (mtime_ns, size), "on": bool}}


def switch_on(leaf: tuple[str, ...], what: str = "utterance archive") -> bool:
    """读 config/local.yaml 里一个开关叶子（话语存档和说话人标注 speaker_tag 共用）。
    按配置文件的修改时间缓存——改了设置不用重启；没配、读不了、写的不是开关值 → 关。"""
    try:
        path = get_system_config_path()
        st = path.stat()
    except OSError:
        _switch_cache.clear()
        return False
    stamp = (st.st_mtime_ns, st.st_size)
    cached = _switch_cache.get(leaf)
    if cached and cached.get("stamp") == stamp:
        return bool(cached.get("on"))
    on = False
    try:
        node: Any = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for key in leaf:
            node = node.get(key) if isinstance(node, dict) else None
        on = node is True or str(node).strip().lower() in ("1", "true", "yes", "on")
    except Exception:
        logger.warning("%s switch unreadable → off", what, exc_info=True)
    _switch_cache[leaf] = {"stamp": stamp, "on": on}
    return on


def capturing() -> bool:
    """话语存档开关（系统设置 → 语音）。"""
    return switch_on(_SWITCH_LEAF)


# ── 存档 ──────────────────────────────────────────────────────────────

def archive_dir(instance_id: str) -> Path:
    """实例的存档目录 apps/<实例>/data/perception/utterance_archive/（不存在会建）。"""
    from infrastructure.perception.config import media_dir

    return media_dir(instance_id) / "utterance_archive"


def _readonly_dir(instance_id: str) -> Path:
    """同一个目录，只算路径、不建目录——给「每 3 秒轮询的历史投影」读标注用，
    不能让一次只读请求在 apps/ 下凭空造出目录。位置以 archive_dir() 为准
    （测试里有对账）。"""
    from infrastructure.config import get_project_root

    return (Path(get_project_root()) / "apps" / instance_id
            / "data" / "perception" / "utterance_archive")


def _wav_path(base: Path, row_id: int) -> Path:
    return base / "audio" / f"{int(row_id)}.wav"


def _level_db(pcm: bytes) -> float:
    """整句的平均响度（dBFS，越接近 0 越响）；全静音记 -99。"""
    x = np.frombuffer(pcm, dtype=np.int16).astype(np.float64)
    rms = float(np.sqrt(np.mean(x * x))) if x.size else 0.0
    return 20 * math.log10(max(rms, 1.0) / 32768.0)


def capture(instance_id: str, row_id: int | None, text: str, speaker_label: str,
            pcm: bytes, *, at: float | None = None) -> bool:
    """留下一句话（开关开才做），返回是否真的存了。

    row_id = 对话账本行 id（标注按它挂回来）。绝不抛：存档是旁路，不能拖累
    语音链路；出错只记一行警告。同一行只存第一次送来的音频。
    """
    if not capturing():
        return False
    try:
        rid = int(row_id or 0)
    except (TypeError, ValueError):
        return False
    pcm = bytes(pcm or b"")
    pcm = pcm[: len(pcm) // BYTES_PER_SAMPLE * BYTES_PER_SAMPLE]
    if rid <= 0 or not instance_id or len(pcm) < 320:   # 没行号 / 没实例 / 不到 10ms
        return False
    try:
        base = archive_dir(instance_id)
        wav = _wav_path(base, rid)
        wav.parent.mkdir(parents=True, exist_ok=True)
        if not wav.exists():
            tmp = wav.with_name(f"{rid}.{os.getpid()}.tmp")
            with wave.open(str(tmp), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(BYTES_PER_SAMPLE)
                w.setframerate(RATE)
                w.writeframes(pcm)
            os.replace(tmp, wav)   # 先落临时文件再换名：读的一方永远看不到半个文件
        try:
            from infrastructure.perception.voiceprint import assess_quality

            quality = str(assess_quality(pcm) or "")
        except Exception:
            logger.debug("assess_quality failed", exc_info=True)
            quality = ""
        rec = {
            "row_id": rid,
            "ts": float(at) if at else time.time(),
            "text": str(text or "")[:500],
            "speaker": str(speaker_label or "")[:40],
            "dur": round(len(pcm) / (RATE * BYTES_PER_SAMPLE), 2),
            "db": round(_level_db(pcm), 1),
            "quality": quality,
        }
        with (base / "index.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return True
    except Exception:
        logger.warning("utterance archive capture failed row=%s", rid, exc_info=True)
        return False


def load_index(instance_id: str) -> dict[int, dict[str, Any]]:
    """读索引：{行号: 记录}（同一行号出现多次取最后一次）。没有/读不了 → 空。"""
    path = archive_dir(instance_id) / "index.jsonl"
    out: dict[int, dict[str, Any]] = {}
    try:
        with path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                    rid = int(rec["row_id"])
                except (ValueError, KeyError, TypeError):
                    continue   # 半行（写到一半）跳过，不影响其余
                rec["row_id"] = rid
                out[rid] = rec
    except FileNotFoundError:
        pass
    except Exception:
        logger.warning("utterance index unreadable: %s", path, exc_info=True)
    return out


# ── 保留期（只清未标注的音频）─────────────────────────────────────────

def prune_archive_audio(base: Path, *, max_age_s: float,
                        now: float | None = None,
                        min_age_s: float = 60) -> tuple[int, int, int] | None:
    """按保留期清 audio/ 里不受保护的音频，返回 (删除份数, 释放字节, 受保护份数)。

    保护集 = labels.json 里有人工标注的行号（读法与 labels_for 同源）。说话人
    标注的参考样本就是「已标注行」的 audio/<行号>.wav，按标注保护必把运算样本
    全盖住。labels.json 读出来是坏的 → 返回 None、整个实例本轮跳过：宁可这一
    轮不删，也别在人还在修标注文件时把可能要恢复的参考集误删（下轮再试）。
    只认 audio/ 直层的 <纯数字>.wav（capture 写的名字）和 capture 落了一半的
    <纯数字>.<pid>.tmp，其余名字一律不碰；不递归、不碰 audio/ 之外的任何东西。

    时间判定用文件 mtime：capture 一次写入、落盘即定，与 index.jsonl 的 ts 是
    同一刻；比解析索引稳，也兜得住「wav 写了但索引行没写上」的残句。
    min_age_s 是保险丝：新落盘的绝不碰，时钟略歪也不误删。删失败的留着下轮
    再试。绝不抛。
    """
    audio = base / "audio"
    labels, broken = _read_labels_file(base / "labels.json")
    if broken:
        logger.warning("utterance prune skip: labels unreadable: %s", base)
        return None
    protected = set(labels)   # 键 = 行号的十进制字符串（与 wav 文件名主干同形）
    now_ts = time.time() if now is None else now
    removed = freed = kept = 0
    try:
        entries = sorted(audio.iterdir())
    except FileNotFoundError:
        return 0, 0, 0   # 没存过音频：常态
    except OSError:
        logger.warning("utterance prune: audio dir unreadable: %s", audio, exc_info=True)
        return 0, 0, 0
    for p in entries:
        name = p.name
        stem = name[:-4]   # 去掉 ".wav" / ".tmp" 的主干
        parts = stem.split(".")
        is_row_wav = name.endswith(".wav") and stem.isdigit()
        is_capture_tmp = (name.endswith(".tmp") and len(parts) == 2
                          and all(x.isdigit() for x in parts))   # <行号>.<pid>.tmp
        if not is_row_wav and not is_capture_tmp:
            continue   # 不认识的名字（备份、别的工具放的）一律不动
        try:
            st = p.stat()
            if not stat.S_ISREG(st.st_mode):
                continue
            age = now_ts - st.st_mtime
            if age < max_age_s or age < min_age_s:
                continue
            if is_row_wav and stem in protected:
                kept += 1
                continue
            size = st.st_size
            p.unlink()
        except OSError:
            logger.warning("utterance prune failed: %s", p, exc_info=True)
            continue
        removed += 1
        freed += size
    return removed, freed, kept


# ── 标注 ──────────────────────────────────────────────────────────────

_labels_lock = threading.Lock()   # 读-改-写 labels.json 全程持锁：两次点击不互相盖
_labels_rev = 0   # 标注改动计数：进程里每写一次 +1。说话人标注靠它知道「我的声音」该重算——
                  # 只看文件修改时间不够（有的文件系统粒度粗，连着两次写看不出变化）


def _is_member_label(val: Any) -> bool:
    """成员名字的标注值：非保留值的非空短字符串（和 set_label 的写入规则一致）。"""
    return (isinstance(val, str) and bool(val.strip()) and len(val.strip()) <= 40
            and "\n" not in val and "\r" not in val)


def _read_labels_file(path: Path) -> tuple[dict[str, dict[str, Any]], bool]:
    """返回 (标注表, 文件是否坏了)。没有文件 → ({}, False)。"""
    try:
        with path.open("r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}, False
    except Exception:
        logger.warning("utterance labels unreadable: %s", path, exc_info=True)
        return {}, True
    out: dict[str, dict[str, Any]] = {}
    if isinstance(data, dict):
        for key, val in data.items():
            if isinstance(val, dict) and (val.get("label") in LABELS
                                          or _is_member_label(val.get("label"))):
                try:
                    out[str(int(key))] = val
                except (TypeError, ValueError):
                    continue
    return out, False


def set_label(instance_id: str, row_id: int | str | None, label: str,
              *, text: str = "") -> bool:
    """记一条人工标注。空串 = 取消这一行的标注。

    标注值三类（2026-12-21 zhp「标注应该是这个人是声纹的某个人」——成员是变量，
    不只浩普一个）：保留值 me / mixed / other（大小写不敏感，存成小写）；
    其余非空值 = 注册成员的名字，原样存（不大小写归一）。名字超长或带换行 → False。
    行号不对 → False（什么都不写）。按行号存，永不自动删。
    """
    global _labels_rev
    raw = str(label or "").strip()
    low = raw.lower()
    if low in LABELS:
        want = low                          # 保留值归一小写
    elif raw:
        want = raw
        if len(want) > 40 or "\n" in want or "\r" in want:
            return False
    else:
        want = ""
    try:
        rid = int(str(row_id).strip())
    except (TypeError, ValueError):
        return False
    if rid <= 0 or not instance_id:
        return False
    try:
        base = archive_dir(instance_id)
        path = base / "labels.json"
        with _labels_lock:
            data, broken = _read_labels_file(path)
            if broken:
                # 坏文件挪到一边留证，不覆盖：标注是人工一个一个点出来的
                os.replace(path, base / f"labels.corrupt-{time.strftime('%Y%m%d-%H%M%S')}.json")
                data = {}
            if want:
                data[str(rid)] = {"label": want, "at": round(time.time(), 3),
                                  "text": str(text or "")[:500]}
            else:
                data.pop(str(rid), None)
            base.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f"labels.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, path)
            _labels_rev += 1
        return True
    except Exception:
        logger.warning("utterance label write failed row=%s", rid, exc_info=True)
        return False


def labels_for(instance_id: str, row_ids: Iterable[int | str] | None = None) -> dict[int, dict[str, Any]]:
    """读标注：{行号: {"label":…, "at":…, "text":…}}。传 row_ids 只取这些行。

    只读：没有标注文件就返回空，不建任何目录（历史投影每几秒就会来问一次）。
    """
    if not instance_id:
        return {}
    path = _readonly_dir(instance_id) / "labels.json"
    if not path.is_file():
        return {}
    keys: set[str] | None = None
    if row_ids is not None:
        keys = set()
        for rid in row_ids:
            try:
                keys.add(str(int(rid)))
            except (TypeError, ValueError):
                continue
        if not keys:
            return {}
    with _labels_lock:
        data, _broken = _read_labels_file(path)
    out: dict[int, dict[str, Any]] = {}
    for key, val in data.items():
        if keys is None or key in keys:
            out[int(key)] = val
    return out


# ── 成绩单（纯计算部分全部可单测）──────────────────────────────────────

def separability(me_scores: Sequence[float], other_scores: Sequence[float]) -> dict[str, Any]:
    """"只和我的声音比"的分得开程度。

    me_scores    每句「是我」和其余「是我」有多像（留一法：算这句时不带它自己）
    other_scores 每句「不是我」和「我的声音」有多像
    线画在相似度上：过线算「是我」。判错 = 我的话没过线 + 不是我的话过了线。
      line     判错最少的一条线（样本全分开时落在两类之间）
      strict   最严的一条线：不是我的话里最高的那个相似度——线画在这儿，旁人一句不误收
      blocked  我的话掉到最严线以下的句数（代价：漏掉的我）
    哪边没样本 → 相应项为 None。
    """
    me = [float(s) for s in me_scores]
    other = [float(s) for s in other_scores]
    out: dict[str, Any] = {
        "n_me": len(me), "n_other": len(other),
        "strict": max(other) if other else None,
        "blocked": None, "line": None, "errors": None,
        "err_me": None, "err_other": None, "eer": None,
    }
    if not me or not other:
        return out
    out["blocked"] = sum(1 for v in me if v < out["strict"])
    points = sorted(set(me + other))
    cands = [points[0] - 1e-6]
    cands += [(a + b) / 2 for a, b in zip(points, points[1:])]
    cands.append(points[-1] + 1e-6)
    best: tuple[int, int, int, float] | None = None
    for t in cands:
        err_me = sum(1 for v in me if v < t)
        err_other = sum(1 for v in other if v >= t)
        if best is None or err_me + err_other < best[0]:
            best = (err_me + err_other, err_me, err_other, t)
    assert best is not None
    out.update(errors=best[0], err_me=best[1], err_other=best[2], line=best[3])
    try:
        from infrastructure.perception.voice_eval import compute_eer

        eer, _th = compute_eer(me + other, [1] * len(me) + [0] * len(other))
        out["eer"] = eer
    except Exception:
        logger.debug("compute_eer unavailable", exc_info=True)
    return out


def verdict(stats: dict[str, Any]) -> str:
    """一句话结论，口径与 tools/voice-eval/real_mic_probe.py 的体检一致。"""
    n_me, n_other = stats.get("n_me") or 0, stats.get("n_other") or 0
    if n_me < MIN_SIDE or n_other < MIN_SIDE or stats.get("errors") is None:
        return f"样本太少，不下结论（「是我」「不是我」各至少 {MIN_SIDE} 句够长的才算）"
    err_rate = stats["errors"] / (n_me + n_other)
    blocked_rate = (stats.get("blocked") or 0) / n_me
    if err_rate <= 0.05 and blocked_rate <= 0.10:
        return "分得开"
    if err_rate <= 0.15 and blocked_rate <= 0.30:
        return "勉强"
    return "分不开"


def bucket_of(db: float) -> str:
    for edge, name in _DB_BUCKETS:
        if edge is None or db >= edge:
            return name
    return _DB_BUCKETS[-1][1]


def _bucket_table(rows: Sequence[dict[str, Any]], stats: dict[str, Any]) -> list[str]:
    """按音量分档：每档里是我 / 不是我各几句、按总的那条线判错几句。"""
    line = stats.get("line")
    groups: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        groups.setdefault(bucket_of(r.get("db", -99.0)), []).append(r)
    lines = []
    for _edge, name in _DB_BUCKETS:
        items = groups.get(name)
        if not items:
            continue
        n_me = sum(1 for r in items if r["label"] == "me")
        n_other = sum(1 for r in items if r["label"] == "other")
        n_mixed = sum(1 for r in items if r["label"] == "mixed")
        # 「混」两头都沾，不算判错，只报句数
        judged = [r for r in items if r["label"] in ("me", "other")]
        errs = (sum(1 for r in judged if (r["label"] == "me") != (r["score"] >= line))
                if line is not None else None)
        cell = f"判错 {errs}" if errs is not None else "判错 -"
        lines.append(f"   {name}    是我 {n_me}   不是我 {n_other}   "
                     f"混 {n_mixed}   {cell}")
    return lines


def _clock(ts: float | None) -> str:
    return time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else "-"


def _read_wav(path: Path) -> bytes | None:
    try:
        with wave.open(str(path), "rb") as w:
            if w.getnchannels() != 1 or w.getsampwidth() != BYTES_PER_SAMPLE or w.getframerate() != RATE:
                return None
            return w.readframes(w.getnframes())
    except Exception:
        logger.warning("archive wav unreadable: %s", path, exc_info=True)
        return None


def _unit(vec: Any) -> Any:
    v = np.asarray(vec, dtype=np.float64).reshape(-1)
    return v / max(float(np.linalg.norm(v)), 1e-9)


def _cos_to(vec: Any, pool: Sequence[Any]) -> float | None:
    """vec 和一组向量的中心有多像；pool 空 → None。"""
    if not pool:
        return None
    return float(np.dot(vec, _unit(np.mean([_unit(p) for p in pool], axis=0))))


def reference_audio(instance_id: str, label: str) -> list[tuple[int, bytes]]:
    """标了 label、有音频、够 MIN_SECONDS 的句子 → [(行号, pcm)]，按行号排。

    只读、不建目录。没音频的行直接跳过、不吭声——标的时候存档开关是关的就会这样，
    很常见，不算错。label 是保留值（me/mixed/other）或成员名字都行；给说话人标注
    （speaker_tag）取参考音频用。
    """
    if not instance_id or not (label or "").strip():
        return []
    base = _readonly_dir(instance_id)
    out: list[tuple[int, bytes]] = []
    want = label.strip().lower()
    for rid, lab in sorted(labels_for(instance_id).items()):
        if str(lab.get("label") or "").strip().lower() != want:
            continue
        wav = _wav_path(base, rid)
        if not wav.is_file():
            continue
        pcm = _read_wav(wav)
        if pcm is not None and len(pcm) >= MIN_SECONDS * RATE * BYTES_PER_SAMPLE:
            out.append((rid, pcm))
    return out


def member_reference_audio(instance_id: str, owner_name: str) -> dict[str, list[tuple[int, bytes]]]:
    """按成员归堆的参考音频：{成员名: [(行号, pcm)]}，各成员内部按行号排。

    2026-12-21 zhp「标注应该是这个人是声纹的某个人……判断都基于已注册声纹」：
    标「me」的归给主人（owner_name 由调用方解析传入，本模块不认人）；
    「mixed」/「other」不进任何成员；其余标注值 = 成员名，原样当名字。
    只读、不建目录。谁不到 speaker_tag.MIN_REF 句由调用方管，这里不筛。
    """
    if not instance_id:
        return {}
    base = _readonly_dir(instance_id)
    out: dict[str, list[tuple[int, bytes]]] = {}
    for rid, lab in sorted(labels_for(instance_id).items()):
        val = str(lab.get("label") or "").strip()
        low = val.lower()
        if low == "me":
            name = (owner_name or "").strip()
            if not name:
                continue
        elif low in ("mixed", "other") or not val:
            continue
        else:
            name = val
        wav = _wav_path(base, rid)
        if not wav.is_file():
            continue
        pcm = _read_wav(wav)
        if pcm is not None and len(pcm) >= MIN_SECONDS * RATE * BYTES_PER_SAMPLE:
            out.setdefault(name, []).append((rid, pcm))
    return out


def member_label_counts(instance_id: str, owner_name: str) -> dict[str, int]:
    """每个成员名下标了多少句（不看有没有音频）：{成员名: 句数}，名字按序。
    给标注面板列成员用——档案还没建起来（句数不够）也要能列出来。"""
    if not instance_id:
        return {}
    out: dict[str, int] = {}
    for _rid, lab in sorted(labels_for(instance_id).items()):
        val = str(lab.get("label") or "").strip()
        low = val.lower()
        if low == "me":
            name = (owner_name or "").strip()
        elif low in ("mixed", "other") or not val:
            continue
        else:
            name = val
        if name:
            out[name] = out.get(name, 0) + 1
    return out


def report(instance_id: str) -> str | None:
    """算一张成绩单，写 reports/latest.txt 并返回文本。

    读「有音频且已标注」的句子提指纹算数字。一句标注都没有 → None（不写文件）。
    """
    base = archive_dir(instance_id)
    index = load_index(instance_id)
    with _labels_lock:
        raw, _broken = _read_labels_file(base / "labels.json")
    if not raw:
        return None
    items: list[dict[str, Any]] = []
    for key, lab in raw.items():
        rid = int(key)
        row = index.get(rid)
        wav = _wav_path(base, rid) if row else None
        items.append({
            "row_id": rid, "label": lab["label"], "at": lab.get("at"),
            "text": lab.get("text") or (row or {}).get("text") or "",
            "row": row,
            "db": float((row or {}).get("db", -99.0) or -99.0),
            "wav": wav if (wav is not None and wav.exists()) else None,
        })
    counts = {k: sum(1 for x in items if x["label"] == k) for k in LABELS}
    no_audio = [x for x in items if x["wav"] is None]
    with_audio = [x for x in items if x["wav"] is not None]
    usable: list[dict[str, Any]] = []
    too_short = 0
    embed_failed = 0
    embedder_missing = False
    for x in with_audio:
        pcm = _read_wav(x["wav"])
        if pcm is None or len(pcm) < MIN_SECONDS * RATE * BYTES_PER_SAMPLE:
            too_short += 1
            continue
        try:
            from infrastructure.perception.voiceprint import embed

            vec = embed(pcm)
        except Exception:
            logger.warning("archive embed failed row=%s", x["row_id"], exc_info=True)
            vec = None
        if vec is None:
            embed_failed += 1
            continue
        x["emb"] = _unit(vec)
        usable.append(x)
    if with_audio and not usable and too_short < len(with_audio):
        embedder_missing = True   # 够长的句子一句指纹都提不出：声纹模型没装或没加载起来

    me_pool = [x["emb"] for x in usable if x["label"] == "me"]
    for x in usable:
        if x["label"] == "me":
            pool = [e for e in me_pool if e is not x["emb"]]
            x["score"] = _cos_to(x["emb"], pool)   # 留一法：不拿自己和比自己
        else:
            x["score"] = _cos_to(x["emb"], me_pool)
    scored = [x for x in usable if x.get("score") is not None]
    me_rows = [x for x in scored if x["label"] == "me"]
    other_rows = [x for x in scored if x["label"] == "other"]
    me_s = [x["score"] for x in me_rows]
    stats = separability(me_s, [x["score"] for x in other_rows])

    def _n(label: str) -> int:
        return sum(1 for x in scored if x["label"] == label)

    now = time.time()
    lines = [
        f"话语存档成绩单  {time.strftime('%Y-%m-%d %H:%M', time.localtime(now))}"
        f"  实例 {instance_id[:8]}",
        "（只给人看，不改线上的任何判断）",
        "",
        f"已标注 {len(items)} 句：{LABEL_TEXT['me']} {counts['me']} / "
        f"{LABEL_TEXT['mixed']} {counts['mixed']} / {LABEL_TEXT['other']} {counts['other']}",
    ]
    if items:
        stamps = [x["at"] for x in items if x.get("at")]
        if stamps:
            lines.append(f"标注的时间：{_clock(min(stamps))} ~ {_clock(max(stamps))}")
    if no_audio:
        lines.append(f"另有 {len(no_audio)} 句标了但没有音频（说的时候存档开关是关的）")
    lines.append(f"够长能算的（{MIN_SECONDS:g} 秒以上、提出了指纹）："
                 f"{LABEL_TEXT['me']} {_n('me')} / {LABEL_TEXT['other']} {_n('other')}；"
                 f"太短没算 {too_short} 句")
    if embed_failed:
        lines.append(f"指纹提不出来的 {embed_failed} 句（没算）")
    lines += ["", f"「{LABEL_TEXT['me']}」和「{LABEL_TEXT['other']}」按声音分不分得开："
              + ("算不了" if embedder_missing else verdict(stats))]   # 模型都没起来，别赖样本少
    if stats["errors"] is not None:
        lines.append(f"   判错 {stats['errors']} 句"
                     f"（{LABEL_TEXT['me']} {stats['err_me']} / {LABEL_TEXT['other']} {stats['err_other']}），"
                     f"最合适的一条线在 {stats['line']:.2f}")
        lines.append(f"   最严的一条线 {stats['strict']:.2f}（比它高的「{LABEL_TEXT['other']}」一句都没有）："
                     f"我的话有 {stats['blocked']} 句掉到线以下")
        if stats.get("eer") is not None:
            lines.append(f"   两类互相像到分不开的比例（等错误率）{stats['eer'] * 100:.0f}%")
    elif embedder_missing:
        lines.append("   声纹模型没装或没加载起来")
    if counts["mixed"]:
        over = (sum(1 for x in scored if x["label"] == "mixed" and x["score"] >= stats["strict"])
                if stats["strict"] is not None else None)
        tail = f"，过最严线的 {over} 句" if over is not None else ""
        lines.append(f"   「{LABEL_TEXT['mixed']}」{counts['mixed']} 句{tail}")
    if scored:
        lines += ["", "按音量分档（音量 = 麦克风收到的大小，离得远、说得轻都会小，不等于远近）："]
        lines += _bucket_table(scored, stats)
    text = "\n".join(lines) + "\n"
    try:
        reports = base / "reports"
        reports.mkdir(parents=True, exist_ok=True)
        tmp = reports / f"latest.{os.getpid()}.tmp"
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, reports / "latest.txt")
    except Exception:
        logger.warning("utterance report write failed: %s", instance_id, exc_info=True)
    return text
