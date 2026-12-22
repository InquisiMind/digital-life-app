"""值守本地层（2026-12-08 立项 ASR 降级；12-09 切流落地上机；12-11 改纯关键词待机）。

值守期人声不上云（计费实测 96% 流式音频无产出，12-03，268 分/天）。探测器
两档（perception.standby.detector，缺省 kws）：

- kws：纯关键词检测（sherpa-onnx KeywordSpotter，本模块 KwsDetector）——
  不转写、不上云，命中才由会话回看补喂云端（2026-12-11 zhp 四模式：值守=
  本地只听唤醒词）。模型缺失或构建失败时降 hotword（不聋）。
- hotword：本地流式转写+热词偏置（12-09 切流档，web_voice 侧懒构建
  LocalHotwordASR + StandbyStreamProbe）。

唤醒词 = voice_router.instance_keywords_from_config（与 voice_lane 同源，
三级优先级：perception.wake_words → attention_keywords → display_name）。
"""
from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)


def standby_local_enabled() -> bool:
    """值守本地闸开关（DIGITAL_LIFE_STANDBY_LOCAL，缺省开；0/false/off 关）。

    2026-12-09 zhp 拍板切流：值守期人声不上云——本地 SenseVoice 分段
    转写，含唤醒词才升级云流（质量验证数：CER 1.6%/唤醒召回 8/8）。"""
    v = (os.environ.get("DIGITAL_LIFE_STANDBY_LOCAL") or "1").strip().lower()
    return v not in ("0", "false", "off", "no")


def standby_quiet_end() -> float:
    """句尾静音窗（单一来源：批量收口与流式背景入账共用同一常数）。"""
    try:
        return float(os.environ.get("DIGITAL_LIFE_STANDBY_QUIET_END") or 0.8)
    except Exception:
        return 0.8


def standby_min_rms() -> float:
    """段/句能量地板（单一来源：低于地板=近静音幻觉，喂转写只会出乱码）。"""
    try:
        return float(os.environ.get("DIGITAL_LIFE_STANDBY_MIN_RMS") or 120)
    except Exception:
        return 120.0


def standby_max_utterance_s() -> float:
    """单句强制入账上限（秒）：电视等连续声源永不出现静音窗时，流式
    partial 无界增长、背景账永不落账——到点强制按「一句」入账+重开。
    （与批量档 MAX_SEGMENT_BYTES=30s 同语义，时间制。）"""
    return StandbySegmenter.MAX_SEGMENT_BYTES / 32000.0


def wake_hit_in(text: str, keywords: list[str]) -> str | None:
    """唤醒判定单一入口：同音网优先（voice_router），缺依赖时字面兜底。
    流式探针与批量裁判共用——判定规则只此一份。"""
    try:
        from infrastructure.perception.voice_router import wake_hit_in_text
        return wake_hit_in_text(text, keywords)
    except Exception:
        return next((k for k in keywords or [] if k and str(k) in text), None)


# ── 值守探测器选型（2026-12-11 zhp 四模式：值守=本地只做关键词监听）──────
DETECTOR_KWS = "kws"          # 纯关键词检测（sherpa-onnx KeywordSpotter）：不转写、不上云
DETECTOR_HOTWORD = "hotword"  # 本地流式转写+热词（12-09 切流档）：kws 不可用时的回退


def standby_detector(instance_id: str = "") -> str:
    """值守探测器选型：实例配置 perception.standby.detector（kws|hotword，缺省
    kws）；env DIGITAL_LIFE_STANDBY_DETECTOR 覆盖（测试/排障）。只读配置，不构建。"""
    env = (os.environ.get("DIGITAL_LIFE_STANDBY_DETECTOR") or "").strip().lower()
    if env in (DETECTOR_KWS, DETECTOR_HOTWORD):
        return env
    try:
        from infrastructure.perception.voice_router import read_instance_perception_config

        cfg = read_instance_perception_config(instance_id)
        perc = cfg.get("perception") if isinstance(cfg, dict) else None
        sub = perc.get("standby") if isinstance(perc, dict) else None
        val = str((sub or {}).get("detector") or "").strip().lower() if isinstance(sub, dict) else ""
        if val in (DETECTOR_KWS, DETECTOR_HOTWORD):
            return val
    except Exception as exc:
        logger.debug("standby detector config read failed: %s", exc)
    return DETECTOR_KWS


class KwsDetector:
    """值守关键词探测器（会话级适配）。

    只回答「这段音频里有没有唤醒词」，不产出转写——唤醒句的转写归云端。
    帧进即检；命中后检测流自行复位（sherpa-onnx 约定：reset 后才能检下一个
    词）。一把锁串起 feed（音频帧道）与 rearm（控制/工具线程）。"""

    def __init__(self, spotter, wake_words: list[str]) -> None:
        self._spotter = spotter
        self._lock = threading.Lock()
        self.wake_words = tuple(str(w) for w in wake_words)

    def feed(self, pcm: bytes) -> str | None:
        """喂一帧 PCM（16k/16bit/单声道）；命中返回命中的唤醒词，否则 None。"""
        import numpy as np

        if len(pcm) < 2:
            return None
        samples = np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype=np.int16)
        with self._lock:
            hit = self._spotter.feed(samples)
        return hit.keyword if hit else None

    def rearm(self) -> None:
        """复位检测流（进值守 / 播报暂停后恢复）：此前攒下的声学上下文作废。"""
        with self._lock:
            self._spotter.reset()


def kws_keywords_path(model_dir: Path, wake_words: list[str]) -> Path:
    """词表文件落点（模型目录+词表内容的摘要做文件名：换词或换模型不串档）。"""
    import hashlib

    tag = hashlib.sha1(
        (str(model_dir) + "\n" + "\n".join(sorted(wake_words))).encode("utf-8")
    ).hexdigest()[:10]
    try:
        from infrastructure.config import get_project_root

        base = Path(get_project_root())
    except Exception:
        base = Path.cwd()
    return base / "var" / "run" / "voice" / "kws" / f"keywords-{tag}.txt"


def kws_streams() -> int:
    """检测流路数：env DIGITAL_LIFE_STANDBY_KWS_STREAMS 覆盖，缺省
    voice_settings.STANDBY_KWS_STREAMS；非法值回缺省，夹在 1~4（1=旧行为）。"""
    try:
        from infrastructure.perception.voice import settings as voice_settings

        default = int(voice_settings.STANDBY_KWS_STREAMS)
    except Exception:
        default = 1
    try:
        return max(1, min(4, int(os.environ.get("DIGITAL_LIFE_STANDBY_KWS_STREAMS") or default)))
    except Exception:
        return default


def build_kws_detector(instance_id: str, wake_words: list[str], *,
                       threshold: float = 0.25, streams: int | None = None) -> KwsDetector | None:
    """构建关键词探测器；模型缺失 / 词表全被剔除 / 起不来 → None（调用方降级）。

    词表由 keywords_file_for 现生成（拼音 token + @原词，逐 token 对照模型
    vocab）。模型目录见 default_model_dir。streams 缺省取 kws_streams()：
    多于 1 路时检测器多开几条检测流错开起步（见 SherpaOnnxKWS 类注），模型
    仍只加载一份。"""
    words = [str(w).strip() for w in (wake_words or []) if str(w).strip()]
    model_dir = default_model_dir()
    if model_dir is None or not words:
        logger.info("standby kws unavailable: model_dir=%s wake_words=%s",
                    model_dir is not None, len(words))
        return None
    try:
        kf = keywords_file_for(words, kws_keywords_path(model_dir, words),
                               tokens_file=model_dir / "tokens.txt")
        if kf is None:
            return None
        from infrastructure.perception.audio_sense.kws import SherpaOnnxKWS

        n = kws_streams() if streams is None else max(1, int(streams))
        spotter = SherpaOnnxKWS(model_dir, kf, keywords_threshold=threshold, streams=n)
        detector = KwsDetector(spotter, words)
        logger.info("standby kws armed: model=%s keywords=%s threshold=%.2f streams=%d",
                    model_dir.name, words, threshold, n)
        return detector
    except Exception as exc:
        logger.info("standby kws build failed: %s", exc)
        return None


class StandbyStreamProbe:
    """值守真流式探针（12-10）：帧进即解→partial 含唤醒词当下交棒。

    与 StandbySegmenter 同构的纯逻辑内聚类（攒段档的姊妹件）：自持全部
    流式状态，会话只做接线（rms/关键词/命中投递/背景入账四回调注入），
    会话零散装字段。回退档（SenseVoice 非流式）继续走 Segmenter。

    状态机：
    - 全帧喂解码（VAD 与否都进——解码器自带上下文，句头无需 preroll，
      VAD 起振截句首问题整体消失）；语音锚（VAD 人声帧）只管收口/幽灵闸。
    - 命中：partial 含唤醒词且 2s 内有人声 → on_hit；哑火带 5s 防云流
      开流退避期的 partial 重复交棒。
    - 收口：句尾静音 0.8s 或 30s 强制 → 背景入账（能量峰过地板才收，
      近静音幻觉/陈旧 partial 不入账）→ 解码器重开丢上下文。
    - 断流自愈：每帧查活，流死即重开（此前注释吹了没做——流式道会静默
      聋到会话重建，12-10 结构审查补真）。"""

    HIT_MUTE_S = 5.0            # 哑火带：命中后 5s 内不二命中
    HIT_VOICE_WINDOW_S = 2.0    # 命中要求 2s 内有人声（语音锚新鲜）
    STALE_S = 60.0              # partial 陈旧界：语音锚太老不入账

    def __init__(self, stream, *, rms_fn, keywords_fn, on_hit, on_background,
                 on_close=None,
                 quiet_fn=standby_quiet_end, min_rms_fn=standby_min_rms,
                 max_s_fn=standby_max_utterance_s):
        self._stream = stream
        self._rms_fn = rms_fn
        self._keywords_fn = keywords_fn
        self._on_hit = on_hit
        self._on_background = on_background
        # 命中句收口回调（2026-12-10 换 ASR 终稿）：命中只投递本地文本、
        # 解码器继续转同一句；句尾静音收口时回调——会话此刻开云流、rearm
        # 本探针。唤醒句音频整句归本地，云端一句不同时听（零重叠）。
        self._on_close = on_close
        self._quiet_s = quiet_fn
        self._min_rms = min_rms_fn
        self._max_s = max_s_fn
        self.partial = ""
        self.last_voice = 0.0
        self.peak_rms = 0.0
        self.hit_at = 0.0
        self.flush_anchor = 0.0

    @property
    def active(self) -> bool:
        return self._stream.active

    def rearm(self) -> None:
        """值守（再）进入复位：上一轮 partial/能量峰/哑火带全作废。"""
        self._stream.reset()
        self.partial = ""
        self.peak_rms = 0.0
        self.hit_at = 0.0
        now = time.time()
        self.flush_anchor = now
        self.last_voice = now

    def feed(self, pcm: bytes, vad: bool, now: float | None = None) -> None:
        if not self._stream.active and not self._stream.open():
            return   # 断流自愈失败：本帧无处安放，下帧再试
        now = time.time() if now is None else now
        rms = self._rms_fn(pcm)
        if rms > self.peak_rms:
            self.peak_rms = rms
        if vad:
            self.last_voice = now
        text = self._stream.feed(pcm)
        if text and text != self.partial:
            self.partial = text
            if (now - self.hit_at > self.HIT_MUTE_S
                    and now - self.last_voice <= self.HIT_VOICE_WINDOW_S):
                kw = wake_hit_in(text, self._keywords_fn())
                if kw:
                    self.hit_at = now
                    hit_text = text
                    # 命中＝唤醒句归本地：投递本地文本，**解码器不重置**，
                    # 同一句继续本地转（尾巴不能丢），收口时才换云端。
                    logger.info(
                        "standby probe: 唤醒命中 %s（流式 partial %r）→ 唤醒句归本地",
                        kw, hit_text[:20])
                    self._on_hit(hit_text)
                    return
        # 句尾静音收口 / 30s 强制入账（连续声源永不静音的兜底）
        if self.partial and (now - self.last_voice > self._quiet_s()
                             or now - self.flush_anchor > self._max_s()):
            flushed = self.partial
            stale = now - self.last_voice > self.STALE_S
            phantom = self.peak_rms < self._min_rms()
            if self.hit_at and self._on_close is not None:
                # 命中句收口＝换 ASR 的切点，**无条件通知且原样交回**：它
                # 承载「换 ASR」（投递+开云流）与唤醒句本身，都不能挂噪声
                # 判据——phantom 判丢弃=喊了唤醒词没人应（宁误转不漏唤醒；
                # 交空串=会话永远停在等收口态、唤醒永不生效）。
                # stale/phantom 只留痕供取证。
                logger.info("standby probe: 唤醒句收口（%r）→ 交回会话"
                            "（stale=%s phantom=%s）",
                            flushed[:24], stale, phantom)
                self._on_close(flushed)
            elif stale or phantom:
                logger.info(
                    "standby probe flush dropped: stale=%s phantom=%s "
                    "peak_rms=%.0f text=%r",
                    stale, phantom, self.peak_rms, flushed[:20])
            else:
                self._on_background(flushed)
            self._stream.reset()
            self.partial = ""
            self.peak_rms = 0.0
            self.flush_anchor = now
            self.hit_at = 0.0


class StandbySegmenter:
    """值守本地分段器：人声帧攒段，静音收口（纯逻辑，无 IO）。

    段语义与云路 VAD 门同构：vad_speech 帧进段；短静音（词间停顿）继续
    攒；静音超 QUIET_END_S 收口为一「句」。MIN_SEGMENT_BYTES 以下的收口
    段（呼吸/碰撞噪点）丢弃（b""）。播报期弃权由调用方把关（不喂帧）。

    absorb 返回：None=未收口；bytes=收口段（b""=噪点弃）。"""
    QUIET_END_S = 0.8   # 静音收口（2026-12-09 zhp「反应慢」提速：1.2→0.8，
    #                    词间停顿 0.3~0.6s 不劈句；env 可调免重部署）
    MIN_SEGMENT_BYTES = 3200   # 16k*2B=32KB/s，0.1s 以下不算话
    MAX_SEGMENT_BYTES = 960_000  # 30s 强制收口上限（VAD 持续误跳会把段灌成
    #                            巨段：19:05 实弹 213s/6.8MB，延迟与内存双坑）
    MIN_SEGMENT_RMS = 120      # 能量地板（2026-12-09 实弹：rms=22/55 近静音段
    #                          转写出 'ま。'/'그。' 幻觉；真声实测 262~824；
    #                          env DIGITAL_LIFE_STANDBY_MIN_RMS 可调）

    PREROLL_BYTES = 19200    # 0.6s 回看缓冲：开口首词（唤醒词恰在句首）被
    #                        VAD 起振延迟截掉=重启后第一句小满丢失案（20:36
    #                        实弹「重庆想买你在吗」疑丢句头「小满，」）

    def __init__(self) -> None:
        self.buf = bytearray()
        self.last_speech: float | None = None   # None=无话中（0.0 是合法锚点）
        self.pre = bytearray()          # 开口回看环（恒滚存最近 0.6s）
        self._open_at: float | None = None
        self.last_voice_window: tuple | None = None  # (声音起点, 收口) 供日志
        self.QUIET_END_S = standby_quiet_end()
        self.MIN_SEGMENT_RMS = standby_min_rms()

    def absorb(self, pcm: bytes, vad_speech: bool, now: float):
        if vad_speech:
            if (self.buf and self.last_speech is not None
                    and (now - self.last_speech > self.QUIET_END_S
                         or len(self.buf) >= self.MAX_SEGMENT_BYTES)):
                out = self._close(now)
                self.buf.extend(pcm)
                self._open_at = now
                self.last_speech = now
                return out or None
            if not self.buf:                      # 开段：先垫回看缓冲
                self._open_at = now - len(self.pre) / 32000.0
                self.buf.extend(self.pre)
                self.pre.clear()
            self.buf.extend(pcm)
            self.last_speech = now
            return None
        if (self.buf and self.last_speech is not None
                and (now - self.last_speech > self.QUIET_END_S
                     or len(self.buf) >= self.MAX_SEGMENT_BYTES)):
            return self._close(now) or None
        # 段开着且未到收口：非人声帧也续录。VAD 词中掉线会把尾字截走
        # （18:51 实弹段 0.64s/原声 1.32s 腰斩案），与云路 SPEAK_HOLD
        # 「人声后句尾静音全量放行」同构；计时锚不刷新（last_speech 仍
        # 归最后真声帧），收口窗到点照关。
        if self.buf:
            self.buf.extend(pcm)
        else:
            self._feed_preroll(pcm)               # 无段时滚存回看
        return None

    def _feed_preroll(self, pcm: bytes) -> None:
        self.pre.extend(pcm)
        if len(self.pre) > self.PREROLL_BYTES:
            del self.pre[: len(self.pre) - self.PREROLL_BYTES]

    def _close(self, now: float | None = None) -> bytes:
        out = bytes(self.buf)
        self.buf.clear()
        self.last_speech = None
        self.last_voice_window = (self._open_at, now)
        self._open_at = None
        self.pre.clear()                          # 段尾已含，下段重新滚存
        if len(out) < self.MIN_SEGMENT_BYTES:
            return b""
        # 能量地板：低于地板=近静音/幽灵帧攒的段，喂转写只会出幻觉
        # （'ま。'/'그。' 级乱码+垃圾背景账），宁弃不喂。弃也要留痕——
        # 静默丢弃曾是排查盲区（18:49 实弹播放真声被地板吞、零日志零证据）。
        import array as _array
        import math as _math
        _a = _array.array("h")
        _a.frombytes(out[: len(out) // 2 * 2])
        if _a:
            rms = _math.sqrt(sum(x * x for x in _a) / len(_a))
            if rms < self.MIN_SEGMENT_RMS:
                logger.info("standby segment dropped: rms=%.0f < floor %.0f (%.1fs)",
                            rms, self.MIN_SEGMENT_RMS, len(out) / 32000.0)
                return b""
        return out

    def reset(self) -> None:
        """清段（投递后云流接管后续话，段残留无意义）。"""
        self.buf.clear()
        self.last_speech = None
        self.pre.clear()

    def flush(self) -> bytes:
        """强制收口（会话停止/值守退出时调用）。"""
        if not self.buf:
            return b""
        return self._close()


_INITIALS = ("zh", "ch", "sh", "b", "p", "m", "f", "d", "t", "n", "l",
             "g", "k", "h", "j", "q", "x", "r", "z", "c", "s", "y", "w")


def _pinyin_tokens(syllable: str) -> list[str]:
    """单音节切 [声母, 韵母]；零声母（ài/ěr…）整节一个 token。

    与官方 keywords.txt 同构：`x iǎo ài t óng x ué @小爱同学`——ài 整节。"""
    for ini in _INITIALS:
        if syllable.startswith(ini) and len(syllable) > len(ini):
            return [ini, syllable[len(ini):]]
    return [syllable]


def keywords_file_for(wake_words, out_path, tokens_file) -> Path | None:
    """生成 sherpa-onnx keywords 文件（拼音 token + @原词，官方同构）。

    例：小满 → `x iǎo m ǎn @小满`。逐 token 对照模型 tokens.txt 校验，
    校验不过的词剔除（宁缺毋滥——坏行会让 KeywordSpotter 起不来或漏检）。
    单字唤醒词不进表（伪触发率爆炸）；重复去重；全被剔除返回 None。"""
    try:
        vocab = {
            ln.split()[0]
            for ln in Path(tokens_file).read_text(encoding="utf-8").splitlines()
            if ln.strip()
        }
    except Exception as exc:
        logger.info("standby keywords skip: tokens unreadable (%s)", exc)
        return None

    from pypinyin import lazy_pinyin, Style

    lines: list[str] = []
    seen: set[str] = set()
    for w in wake_words or []:
        w = str(w).strip()
        if not w or w in seen:
            continue
        seen.add(w)
        try:
            sylls = lazy_pinyin(w, style=Style.TONE)
        except Exception:
            continue
        toks: list[str] = []
        ok = True
        for s in sylls:
            for t in _pinyin_tokens(s):
                if t not in vocab:
                    logger.info("standby keywords drop '%s': token '%s' not in model",
                                w, t)
                    ok = False
                    break
                toks.append(t)
            if not ok:
                break
        if not ok or not toks:
            continue
        lines.append(" ".join(toks) + f" @{w}")
    if not lines:
        return None
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_path


def default_model_dir() -> Path | None:
    """模型目录解析：env 覆盖 > models/kws/ 下首个含 tokens.txt 的子目录。"""
    env = (os.environ.get("DIGITAL_LIFE_KWS_MODEL_DIR") or "").strip()
    if env:
        p = Path(env)
        return p if (p / "tokens.txt").is_file() else None
    try:
        from infrastructure.config import get_project_root
        base = Path(get_project_root()) / "models" / "kws"
    except Exception:
        return None
    if not base.is_dir():
        return None
    for child in sorted(base.iterdir()):
        if child.is_dir() and (child / "tokens.txt").is_file():
            return child
    return None


def resolve_wake_words(instance_id: str) -> list[str]:
    """唤醒词 = voice_router 单一来源提取（本模块不另立提取规则）。"""
    try:
        from infrastructure.perception.voice_router import (
            instance_keywords_from_config,
        )
        from infrastructure.config import get_instance_app_config_path
        import yaml

        path = get_instance_app_config_path(instance_id)
        cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return instance_keywords_from_config(cfg)
    except Exception as exc:
        logger.debug("standby wake words resolve failed: %s", exc)
        return []
