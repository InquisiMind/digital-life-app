"""值守本地层影子观察员（2026-12-08 zhp 拍板：ASR 降级——静默期音频不上云）。

为什么存在：计费实测 96% 的流式音频无产出（12-03，268 分/天），大头是
值守期的环境音——值守语义本只要「听到唤醒词」。终态=值守期关云流、本地
KWS 盯唤醒词，命中才升级云 ASR。本模块是第一步（shadow）：与云 ASR 并行
听同一路 uplink 音频，只记命中日志、零行为改变，为切流拍板拿召回实数。

事实源复用（不新造清单）：
  - 唤醒词 = voice_router.instance_keywords_from_config（与 voice_lane 同源，
    三级优先级：perception.wake_words → attention_keywords → display_name）
  - 检测器 = audio_sense.kws.SherpaOnnxKWS（既有封装，int8 ~5MB，~2.2% CPU）
  - 模型落点 = get_project_root()/models/kws/<模型子目录>（与 ns/vad 同惯例）
开关 = DIGITAL_LIFE_KWS_SHADOW（缺省开；模型缺失自动降级 no-op，绝不炸主链）。
"""
from __future__ import annotations

import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)


def _env_on() -> bool:
    v = (os.environ.get("DIGITAL_LIFE_KWS_SHADOW") or "1").strip().lower()
    return v not in ("0", "false", "off", "no")


def standby_local_enabled() -> bool:
    """值守本地闸开关（DIGITAL_LIFE_STANDBY_LOCAL，缺省开；0/false/off 关）。

    2026-12-09 zhp 拍板切流：值守期人声不上云——本地 SenseVoice 分段
    转写，含唤醒词才升级云流（质量验证数：CER 1.6%/唤醒召回 8/8）。"""
    v = (os.environ.get("DIGITAL_LIFE_STANDBY_LOCAL") or "1").strip().lower()
    return v not in ("0", "false", "off", "no")


class StandbySegmenter:
    """值守本地分段器：人声帧攒段，静音收口+段内部分判定（纯逻辑，无 IO）。

    段语义与云路 VAD 门同构：vad_speech 帧进段；短静音（词间停顿）继续
    攒；静音超 QUIET_END_S 收口为一「句」。收口早延迟大（1.2s+转写），
    故段内每攒满 PARTIAL_EVERY_BYTES 出一次「部分段」——边说边判，唤醒词
    一出口（约 0.5s 音频）即触发升级，不等说完（zhp 2026-12-09 延迟纠偏）。
    MIN_SEGMENT_BYTES 以下的收口段（呼吸/碰撞噪点）丢弃。播报期弃权由
    调用方把关（不喂帧）。

    absorb 返回：None=未收口未出部分；("partial", bytes)=段内部分判定
    （全段）；("final", bytes)=静音收口（b""=噪点弃）。"""
    QUIET_END_S = 1.2
    MIN_SEGMENT_BYTES = 3200    # 16k*2B=32KB/s，0.1s 以下不算话
    PARTIAL_MIN_BYTES = 16000   # 0.5s 起判——「小满」两个字约 0.5s
    PARTIAL_EVERY_BYTES = 25600   # 部分判定节拍（0.8s 新音频出一次）

    def __init__(self) -> None:
        self.buf = bytearray()
        self.last_speech: float | None = None   # None=无话中（0.0 是合法锚点）
        self._partial_mark: int = 0             # 已部分判定过的字节数

    def absorb(self, pcm: bytes, vad_speech: bool, now: float):
        if vad_speech:
            if (self.buf and self.last_speech is not None
                    and now - self.last_speech > self.QUIET_END_S):
                out = self._close()
                self.buf.extend(pcm)
                self.last_speech = now
                return ("final", out) if out else None
            self.buf.extend(pcm)
            self.last_speech = now
            # 部分判定节拍：首判 0.5s 起（「小满」约 0.5s 音频），之后每
            # 0.8s 新音频再判一次（边说边判，命中即提前升级）
            step = (self.PARTIAL_MIN_BYTES if self._partial_mark == 0
                    else self.PARTIAL_EVERY_BYTES)
            if (len(self.buf) >= self.PARTIAL_MIN_BYTES
                    and len(self.buf) - self._partial_mark >= step):
                self._partial_mark = len(self.buf)
                return ("partial", bytes(self.buf))
            return None
        if (self.buf and self.last_speech is not None
                and now - self.last_speech > self.QUIET_END_S):
            out = self._close()
            return ("final", out) if out else None
        return None

    def _close(self) -> bytes:
        out = bytes(self.buf)
        self.buf.clear()
        self.last_speech = None
        self._partial_mark = 0
        return out if len(out) >= self.MIN_SEGMENT_BYTES else b""

    def reset(self) -> None:
        """升弃段（升级成功后云流接管，段残留无意义）。"""
        self.buf.clear()
        self.last_speech = None
        self._partial_mark = 0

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


class StandbyShadow:
    """值守 KWS 影子：feed(pcm) 即喂，命中只记日志。模型缺失=永久 no-op。"""

    def __init__(self, instance_id: str) -> None:
        self.instance_id = instance_id
        self.hits = 0
        self.available = False
        self._detector = None
        self._err_logged = False
        try:
            model_dir = default_model_dir()
            if model_dir is None:
                logger.info("standby shadow off: no KWS model under models/kws")
                return
            words = resolve_wake_words(instance_id)
            try:
                from infrastructure.config import get_project_root
                run_dir = Path(get_project_root()) / "var" / "run" / "kws"
            except Exception:
                run_dir = Path(os.environ.get("L4_HOME", ".")) / "var" / "run" / "kws"
            kf = keywords_file_for(
                words, run_dir / f"keywords_{instance_id[:8]}.txt",
                tokens_file=model_dir / "tokens.txt")
            if kf is None:
                logger.info("standby shadow off: empty wake words (instance=%s)",
                            instance_id[:8])
                return
            from infrastructure.perception.audio_sense.kws import SherpaOnnxKWS
            self._detector = SherpaOnnxKWS(model_dir, kf, keywords_threshold=0.5)
            self.available = True
            logger.info("standby shadow armed: instance=%s words=%s model=%s",
                        instance_id[:8], words, model_dir.name)
        except Exception as exc:
            logger.info("standby shadow off: %s", exc)

    def feed(self, pcm: bytes) -> None:
        """喂 16k int16 PCM 块。任何异常吞掉并一次性记日志（影子绝不炸主链）。"""
        if not self.available or not pcm:
            return
        try:
            import numpy as np
            hit = self._detector.feed(np.frombuffer(pcm, dtype=np.int16))
            if hit is not None:
                self.hits += 1
                logger.info("kws shadow: hit '%s' (instance=%s, hits=%d)",
                            hit.keyword, self.instance_id[:8], self.hits)
        except Exception as exc:
            if not self._err_logged:
                self._err_logged = True
                logger.info("standby shadow feed error (suppressed): %s", exc)


def build_standby_shadow(instance_id: str) -> "StandbyShadow | None":
    """env 开关闸（DIGITAL_LIFE_KWS_SHADOW，缺省开；0/false/off 关）。"""
    if not _env_on():
        return None
    try:
        return StandbyShadow(instance_id)
    except Exception as exc:
        logger.debug("standby shadow build failed: %s", exc)
        return None
