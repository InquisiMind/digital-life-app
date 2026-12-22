# -*- coding: utf-8 -*-
"""说话人标注：对话记录里每一句话标上是谁——是我标我的名字，不是标「其他说话人」。

为什么要有它（2026-12-18 zhp）：目标是把实际发生的对话还原出来——谁说了哪句。
线上的每句话本来就带一个「谁说的」字段（存记录、上屏、给模型看都走它），
声纹关着时它一直是占位的「说话人」。这里把这个字段换成真实结论。

做法（公开数据集 AliMeeting 评测集 + 测试集上定的，见 tools/voice-eval/README.md）：
  声纹注册表（2026-12-21 zhp「不能仅针对于浩普，这个应该是一个变量」）= 成员列表：
              标「me」的句子归给主人（名字从声纹库/群聊解析），标了自己名字的句子
              归给那个成员；每个成员够 MIN_REF 句就建一条声纹中心，各带自己的判定线
              （暂都缺省 LINE，攒够数据后各自校）。注册表是唯一事实来源。
  认领        = 这句话的声纹去表里认：最像的成员且过他的线 → 标那个名字；谁都不像
              → 「其他说话人」。只比声纹、不看音量（提声纹时音量已拉平）。
  判不了      = 还没建起来（谁都够 / 正在重算）、这句话不到 MIN_SECONDS、
              声纹模型没起来 → 不标，那一行仍是占位的「说话人」。

只出结论，不碰任何门：别人的话照常送给模型，这里不改拦不拦、不改 is_user。
旧声纹分支（voiceprint_enabled）一行没动；它开着时这里不跑。

打断资格（2026-12-18 zhp「只有我的话能打断」）是同一套结论的另一处消费：她正说着话时
有人开口，这句话是不是我（SpeechProbe，边说边判）。不是我的话不停她的播报——但照常
记成「其他说话人」、照常送给她。喊停 / 叫停词 / 点名不受声纹管（zhp：谁说都算）。

开关：系统设置 → 语音「说话人标注（声纹）」，落 config/local.yaml 的
perception.stream_asr.speaker_tag，默认关。依赖话语存档（参考音频从那里来），
但两个开关各管各的：存档关着时照样能标，只是不再有新的参考音频进来。
"""

from __future__ import annotations

import logging
import math
import threading
from typing import Any

import numpy as np

from domain.contacts import OTHER_SPEAKER_NAME, is_placeholder_speaker_name
from infrastructure.perception import utterance_archive as ua

logger = logging.getLogger(__name__)

LINE = 0.55            # 像度线：到了算认出的成员，不到算别人（成员将来可各带各的线）
MIN_REF = 4            # 每个成员够这么多句才建档（数据集上 4 句已够，8 句更好）
MIN_SECONDS = 1.0      # 不到 1 秒的话不标（这么短的声纹不可靠）
MAX_SECONDS = 20       # 参考句和被判的句都只取末尾这么长（限住提声纹的耗时）
ME, OTHER, PENDING = "me", "other", "pending"   # ME=认出的注册成员（历史口径：单主人的「我」）
FALLBACK_NAME = "我"
_SWITCH_LEAF = ("perception", "stream_asr", "speaker_tag")

# 判不了时的结论（who 为空 = 不标；why 说明为什么判不了，只进日志）
NO_TAG: dict[str, Any] = {"who": "", "name": "", "why": "error", "score": None,
                          "line": LINE, "n_ref": 0, "label": ""}


def enabled() -> bool:
    """说话人标注开关（系统设置 → 语音）。"""
    return ua.switch_on(_SWITCH_LEAF, what="speaker tag")


def owner_name(instance_id: str) -> str:
    """「我」叫什么：声纹库里 role=user 的档案名 > 群聊 Owner 名 > 「我」。绝不抛。"""
    name = ""
    try:
        from infrastructure.perception.speaker_registry import get_speaker_registry

        prof = get_speaker_registry(instance_id).get_user_profile()
        name = str(getattr(prof, "label", "") or "").strip() if prof is not None else ""
        if is_placeholder_speaker_name(name):
            name = ""
    except Exception:
        logger.debug("speaker tag: registry unreadable", exc_info=True)
        name = ""
    if not name:
        try:
            from infrastructure.perception.config import _read_app_yaml

            names = (_read_app_yaml(instance_id).get("group_chat") or {}).get("owner_names")
            if isinstance(names, (list, tuple)) and names:
                name = str(names[0]).strip()
        except Exception:
            logger.debug("speaker tag: app.yaml unreadable", exc_info=True)
            name = ""
    return name[:40] or FALLBACK_NAME


# ── 「我的声音」─────────────────────────────────────────────────────────

_lock = threading.Lock()
_profiles: dict[str, dict[str, Any]] = {}   # {实例: {"stamp", "vec", "n", "building", "done"}}


def _mtime(path: Any) -> int | None:
    try:
        return int(path.stat().st_mtime_ns)
    except OSError:
        return None


def _mtime_size(path: Any) -> tuple[int | None, int | None]:
    try:
        st = path.stat()
        return int(st.st_mtime_ns), int(st.st_size)
    except OSError:
        return None, None


_emb_lock = threading.Lock()
_emb_cache: dict[tuple[str, int, int | None, int | None], Any] = {}   # (实例, 行号, 音频修改时间, 大小) → 单位声纹


def _embed_row(instance_id: str, rid: int, pcm: bytes) -> Any | None:
    """一句「是我」的声纹。同一份音频只提一次：标注每点一下都会重算「我的声音」，
    没变过的句子不该再花时间（2026-12-18 真机：标一下算一遍，十几句就是两三秒）。"""
    from infrastructure.perception.voiceprint import embed

    key = (instance_id, rid, *_mtime_size(ua._wav_path(ua._readonly_dir(instance_id), rid)))
    with _emb_lock:
        hit = _emb_cache.get(key)
    if hit is not None:
        return hit
    v = embed(_tail(pcm))
    if v is None:
        return None
    hit = ua._unit(v)
    with _emb_lock:
        _emb_cache[key] = hit
    return hit


def _stamp(instance_id: str) -> tuple[int | None, int | None, int]:
    """标注文件、索引文件的修改时间 + 标注改动计数——变了就重算「我的声音」。"""
    base = ua._readonly_dir(instance_id)
    return _mtime(base / "labels.json"), _mtime(base / "index.jsonl"), ua._labels_rev


def _tail(pcm: bytes) -> bytes:
    """只取末尾 MAX_SECONDS（限住提声纹的耗时）。"""
    return pcm[-MAX_SECONDS * ua.RATE * ua.BYTES_PER_SAMPLE:]


def _build(instance_id: str, stamp: tuple[int | None, int | None, int]) -> None:
    """建声纹注册表：每个成员各提声纹取中心。只在后台线程里跑。

    成员 = 标「me」的句子归给主人（名字解析传入存档层）+ 标了自己名字的句子。
    谁够 MIN_REF 句谁建档；建的时候标注又变了（stamp 对不上）→ 这一份作废，
    新的一份由发起方另起线程建。
    """
    failed = False
    members: dict[str, dict[str, Any]] = {}
    rows: list[tuple[int, bytes]] = []
    grouped: dict[str, list[tuple[int, bytes]]] = {}
    owner = owner_name(instance_id)
    try:
        grouped = ua.member_reference_audio(instance_id, owner)
        for name in sorted(grouped):
            member_rows = grouped[name]
            rows.extend(member_rows)
            vecs = [v for v in (_embed_row(instance_id, rid, pcm)
                                for rid, pcm in member_rows) if v is not None]
            if len(vecs) >= MIN_REF:
                members[name] = {"vec": ua._unit(np.mean(vecs, axis=0)),
                                 "n": len(vecs), "line": LINE}
    except Exception:
        failed = True   # 不算建完：下一句话再来时重试；上一版先留着用
        logger.warning("speaker registry build failed: %s", instance_id[:8], exc_info=True)
    used = {(instance_id, rid) for rid, _pcm in rows}
    with _emb_lock:     # 不再属于任何成员的句子把缓存让出来
        for key in [k for k in _emb_cache if k[0] == instance_id and (k[0], k[1]) not in used]:
            _emb_cache.pop(key, None)
    row_ids = tuple(rid for rid, _pcm in rows)
    owner_rec = members.get(owner) or {}
    with _lock:
        rec = _profiles.get(instance_id)
        if rec is not None and rec["stamp"] == stamp:
            # 成员那几句没变（只是标了别的行）：不算新闻，只记 debug
            level = logging.DEBUG if rec.get("rows") == row_ids else logging.INFO
            if not failed:
                # vec/n = 主人那一条的镜像（profile() 兼容口）：主人掉到线以下
                # 也要清掉，不能留着上一版冒充还在
                rec.update(members=members, rows=row_ids,
                           vec=owner_rec.get("vec"), n=owner_rec.get("n") or 0)
            rec.update(building=False, done=not failed)
        else:
            level = logging.DEBUG
    # 主人那一条保持旧日志格式（restart.py 等空档的探针和存量测试都认它）
    logger.log(level, "speaker profile built: instance=%s labeled_me=%d usable=%d",
               instance_id[:8], len(grouped.get(owner, [])), owner_rec.get("n") or 0)
    extra = [n for n in sorted(members) if n != owner]
    if extra:
        logger.log(level, "speaker registry: %d more member(s): %s", len(extra),
                   " ".join(f"{n}:{members[n]['n']}" for n in extra))
    elif not members and not failed:
        logger.log(level, "speaker registry empty: instance=%s (each member needs %d+ "
                          "labeled sentences)", instance_id[:8], MIN_REF)


def _ensure(instance_id: str, *, wait: bool = False) -> dict[str, Any] | None:
    """注册表的当前一份，标注一变就在后台重算（重算期间用上一版）；wait=True 当场建。"""
    if not instance_id:
        return None
    stamp = _stamp(instance_id)
    start = False
    with _lock:
        rec = _profiles.get(instance_id)
        if rec is None or rec["stamp"] != stamp:
            old = rec or {}
            rec = {"stamp": stamp, "members": old.get("members") or {},
                   "rows": old.get("rows"), "vec": old.get("vec"),
                   "n": old.get("n") or 0, "building": False, "done": False}
            _profiles[instance_id] = rec
        if not rec["done"] and not rec["building"]:
            rec["building"] = True
            start = True
    if start:
        if wait:
            _build(instance_id, stamp)
        else:
            try:
                threading.Thread(target=_build, args=(instance_id, stamp),
                                 name="voice-speaker-profile", daemon=True).start()
            except Exception:
                with _lock:
                    rec = _profiles.get(instance_id)
                    if rec is not None and rec["stamp"] == stamp:
                        rec["building"] = False
                logger.warning("speaker registry thread start failed", exc_info=True)
    with _lock:
        rec = _profiles.get(instance_id)
        return dict(rec) if rec else None


def members(instance_id: str, *, wait: bool = False) -> dict[str, dict[str, Any]]:
    """这个实例的声纹注册表 {成员名: {"vec", "n", "line"}}；还没建起来 → {}。"""
    rec = _ensure(instance_id, wait=wait)
    if not rec:
        return {}
    return dict(rec.get("members") or {})


def profile(instance_id: str, *, wait: bool = False) -> dict[str, Any] | None:
    """主人的声音 {"vec", "n"}；还没建起来 → None。兼容口——注册表不止主人一人后
    judge 直接走 members()，这里只是主人那一条的快捷方式（「是我」= 主人的别名）。"""
    rec = _ensure(instance_id, wait=wait)
    if not rec or rec.get("vec") is None:
        return None
    return {"vec": rec["vec"], "n": rec.get("n") or 0}


def prewarm(instance_id: str) -> None:
    """会话建立时在后台线程里先把「我的声音」建好（声纹模型也随之加载）。绝不抛。"""
    try:
        profile(instance_id, wait=True)
    except Exception:
        logger.warning("speaker tag prewarm failed: %s", (instance_id or "")[:8], exc_info=True)


def on_label_changed(instance_id: str) -> None:
    """存了一条标注之后调用（说话人标注开着才有动作）：后台把「我的声音」重算一遍，
    下一句话就用上新标的——不等下一句话来触发（那一句话自己还是按旧的判）。
    没东西变 / 开关关着 → 什么都不做。绝不抛。"""
    try:
        if enabled():
            threading.Thread(target=prewarm, args=(instance_id,),
                             name="voice-speaker-profile-kick", daemon=True).start()
    except Exception:
        logger.debug("speaker tag label kick skipped", exc_info=True)


def judge(instance_id: str, pcm: bytes | None, *, min_seconds: float = MIN_SECONDS) -> dict[str, Any]:
    """这句话是谁说的——拿注册表认领：最像的成员过了他的线就是他，谁都不像 = 别人。

    返回 {"who": "me"(认出的注册成员) | "other" | "", "name": 成员名, "score": 像度,
    "line"（那位成员的线）, "n_ref", "label"}；who 为空 = 判不了 → 不标，why 写原因
    （short 太短 / no_profile 注册表还没建起来 / no_embed 这句提不出声纹 / error 出错）。
    绝不抛：标注是旁路，出错等于判不了。
    min_seconds：不到这么长不判——标注用缺省的 1 秒；边说边判（打断资格）用更短的。
    """
    out = dict(NO_TAG)
    try:
        if not pcm or len(pcm) < min_seconds * ua.RATE * ua.BYTES_PER_SAMPLE:
            out["why"] = "short"
            return out
        ms = members(instance_id)
        if not ms:
            out["why"] = "no_profile"
            return out
        from infrastructure.perception.voiceprint import embed

        emb = embed(_tail(pcm))
        if emb is None:
            out["why"] = "no_embed"
            return out
        u = ua._unit(emb)
        best_name, best_score, best = "", None, None
        for name in sorted(ms):
            score = float(np.dot(u, ms[name]["vec"]))
            if math.isfinite(score) and (best_score is None or score > best_score):
                best_name, best_score, best = name, score, ms[name]
        if best is None or best_score is None or not math.isfinite(best_score):
            out["why"] = "bad_score"
            return out
        line = float(best.get("line") or LINE)
        if best_score >= line:
            return {"who": ME, "name": best_name, "label": best_name,
                    "why": "", "score": round(best_score, 3),
                    "line": line, "n_ref": best.get("n") or 0}
        return {"who": OTHER, "name": "", "label": OTHER_SPEAKER_NAME,
                "why": "", "score": round(best_score, 3),
                "line": line, "n_ref": best.get("n") or 0}
    except Exception:
        logger.warning("speaker tag judge failed: %s", (instance_id or "")[:8], exc_info=True)
        return dict(NO_TAG)


def roster(instance_id: str) -> list[dict[str, Any]]:
    """成员名册（给标注面板列成员用）：[{"name", "n"(已标句数), "line", "active", "owner"}]。

    主人排最前且带 owner=True（面板已有「是我」键，不再把主人列成成员键）；
    active=声纹档案已建起来（够 MIN_REF 句）——没建起来也能标、能显示，
    只是认领还认不出他。绝不抛。
    """
    try:
        owner = owner_name(instance_id)
        counts = ua.member_label_counts(instance_id, owner)
        ms = members(instance_id)
        names = sorted(set(counts) | set(ms), key=lambda n: (n != owner, n))
        return [{"name": n, "n": counts.get(n, 0),
                 "line": float((ms.get(n) or {}).get("line") or LINE),
                 "active": n in ms, "owner": n == owner} for n in names]
    except Exception:
        logger.debug("speaker tag roster failed: %s", (instance_id or "")[:8], exc_info=True)
        return []


# ── 边说边判（打断资格）────────────────────────────────────────────────
# 打断要在人刚开口那一刻判「是不是我」，可声纹要话说够了才认得出人：只听头 1 秒，
# 真机标注 27 句里 8 句认不出，头 3 秒只剩 1 句；公开数据集上同样（见
# tools/voice-eval/README.md）。所以不能等够了再判（那要两三秒）、也不能只判一次
# （头一秒漏两三成）——边说边判，认出一次就定论。
# 起判点和步长是公开数据集上量的（AliMeeting 测试集，alimeeting_early.py，线 0.55）：
# 别人的话 712 句，听到 0.6 / 0.8 / 1.0 秒被当成我的都是 0 句——起判点放在 0.6 秒
# （提声纹最少要 0.5 秒）不多放进一句别人的话，却让我·近场 44% 的话 0.6 秒就认出。
EARLY_MIN_SECONDS = 0.6     # 开口不满这么长不判
EARLY_STEP_SECONDS = 0.5    # 之后每多说这么长判一次
EARLY_MAX_SECONDS = 4.0     # 说满这么长还没认出就不再判（这句话 = 不是我）
EARLY_WINDOW_SECONDS = 3.0  # 每次只听最近这么长（限住提声纹的耗时）
EARLY_MAX_FAILURES = 2      # 判不了这么多次（没建起「我的声音」/ 出错）：这句话不再试
# 打断灰区（2026-12-18 晚真机实弹）：她播报时你插话，你的话里混着她扬声器的余音
# （壳上回声消除只消掉一部分），整句像度到不了 0.55——当晚 6 次插话落在
# 0.37~0.54，全被线挡住、一次没打断成；纯回声自己成句的像度 ≤0.25。中间这段
# （≥ 此值、< 0.55）算「可能是你」：只在「仅我」门槛和发言权门里放行，不碰标注
# （标注仍按 0.55 标谁说的）。
PLAYBACK_MAYBE_ME = 0.40
# 她播报的余音混进这句话时的自动标注（像度落灰区 + 她正在播报）：不用「其他说话人」
# 冤枉它，也不虚标「浩普」——按实情标「混」，zhp 手工标注的同款词（2026-12-19）。
MIXED_SPEAKER_NAME = "混"


class SpeechProbe:
    """一句话从开口起，边说边判「是不是我」。一句话一个（开口起点换了，调用方换新的）。

    feed(这句话从开口到现在的音频) 返回：
      "me"      认出了，是我——定论，之后不再判
      "other"   到现在为止不像我；说满 EARLY_MAX_SECONDS 或 final=True 之后是定论
      "pending" 还不够长，没判（final=True 时不返回：一句说完了还不够长 = 判不了）
      None      判不了（「我的声音」还没建起来 / 提不出声纹 / 出错）——调用方保守放行
    final=True = 这句话说完了，pcm 是整句：还没定论的再拿整句判最后一次（和标注同一
    句音频、同一把尺——抢到话的和记成「我」的是同一批）。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.who: str | None = None     # 定论："me" / "other"
        self.last_score: float | None = None
        self._judged_bytes = 0          # 已经判到多少音频
        self._failures = 0

    @property
    def decided(self) -> bool:
        return self.who is not None

    def feed(self, instance_id: str, pcm: bytes | None, *, final: bool = False) -> str | None:
        try:
            n = 0 if not pcm else len(pcm)
            rate = ua.RATE * ua.BYTES_PER_SAMPLE
            with self._lock:
                if self.who is not None:
                    return self.who
                if self._failures >= EARLY_MAX_FAILURES:
                    return None
                if n < EARLY_MIN_SECONDS * rate:
                    return None if final else PENDING
                if not final and n - self._judged_bytes < EARLY_STEP_SECONDS * rate:
                    return OTHER if self._judged_bytes else PENDING      # 没多少新音频：沿用上一次
                window = pcm if final else pcm[-int(EARLY_WINDOW_SECONDS * rate):]
                seconds = n / rate
                tag = judge(instance_id, window, min_seconds=EARLY_MIN_SECONDS)
                if tag["who"] == ME:
                    self.who, self.last_score = ME, tag["score"]
                    logger.info("speaker early judge: me score=%s line=%s n_ref=%s audio=%.1fs%s",
                                tag["score"], tag["line"], tag["n_ref"], seconds, " (sentence end)" if final else "")
                    return ME
                if tag["who"] == OTHER:
                    self.last_score = tag["score"]
                    self._judged_bytes = n
                    if final or n >= EARLY_MAX_SECONDS * rate:
                        self.who = OTHER
                        logger.info("speaker early judge: other (final) score=%s line=%s n_ref=%s audio=%.1fs%s",
                                    tag["score"], tag["line"], tag["n_ref"], seconds,
                                    " (sentence end)" if final else "")
                    else:
                        logger.debug("speaker early judge: other so far score=%s audio=%.1fs", tag["score"], seconds)
                    return OTHER
                # 判不了：不计进度，下一点新音频再试；连续判不了就不再试（= 判不了，放行）
                self._failures += 1
                logger.debug("speaker early judge: undecidable (%s) audio=%.1fs", tag.get("why"), seconds)
                return None
        except Exception:
            logger.warning("speaker early judge failed: %s", (instance_id or "")[:8], exc_info=True)
            return None
