"""「还在说」的第二票：响不响（2026-12-23 zhp「VAD 判断什么是停这件事不合理…只有背景音它还说我在说话」）。

silero 只看「这一帧像不像人声」，不看「响不响」——句尾的拖音、气声、房间混响残留，
它照样报人声，于是停嘴锚被拖 0.05~1.04 秒（真机量到，中位 0.35s），投递跟着晚。

这一路只做一件事：拿「最近说话时的响度」当基准，比它低一大截的帧不算「还在说」。
- 基准 = 最近 3 秒里被判人声的帧的响度中位（跟着麦克风增益/房间底噪走，不写死 dB 数）；
- 判定 = 这一小段（近 0.3 秒的中位）掉到基准以下 ≥15dB → 不算人声；
- 两个条件都满足才算「还在说」：silero 说人声 且 响度够。

只用窗口平均（中位）不用峰值：一声「邦」摊不进去，持续噪声才可能骗过它——那时两票都过，
行为与今天一致，不会更糟。本模块不碰任何状态机，只回答「这一帧算不算还在说」。
"""
from __future__ import annotations

import statistics
from collections import deque

# 基准窗口：最近这么多秒的人声帧（响度中位）
LEVEL_WINDOW_S = 3.0
# 判定窗口：这一小段的中位——抗单帧突发，一声响骗不过去
JUDGE_WINDOW_S = 0.3
# 掉到基准以下多少 dB 就算「不是在说话」（离线量过：−15dB 能按住九成的假尾巴）
MARGIN_DB = 15.0
# 基准至少要有这么多帧才可信；不够就一律当「还在说」（失手宁可多等，不少听）
MIN_LEVEL_FRAMES = 8
# 多久没采到「够响」的样本就让基准重新开始（秒）：换麦克风/他压低声音说话，
# 老基准会把新的一声全判成「不在说」——2 秒没样本就无条件接受下一帧并重建基准
STALE_RESET_S = 2.0


class VoiceLevel:
    """一帧一喂：此刻算不算「还在说话」（silero 说人声 ∧ 响度在说话电平上）。"""

    def __init__(self,
                 level_window_s: float = LEVEL_WINDOW_S,
                 judge_window_s: float = JUDGE_WINDOW_S,
                 margin_db: float = MARGIN_DB) -> None:
        self._level: deque[tuple[float, float]] = deque()   # (db, 帧长 ms)
        self._judge: deque[float] = deque()                 # 近 0.3 秒每帧的 db
        self._judge_ms = 0.0
        self._level_window_s = level_window_s
        self._judge_window_s = judge_window_s
        self.margin_db = margin_db
        self.level_db: float | None = None                  # 当前基准（读数用）
        self._since_sample_ms = 0.0                         # 距上次采到样本过了多久

    def _push_level(self, db: float, ms: float) -> None:
        """基准样本带时长：按秒数限窗，不按帧数（帧长不固定）。"""
        self._level.append((db, ms))
        total = sum(m for _d, m in self._level)
        while len(self._level) > 1 and total - self._level[0][1] > self._level_window_s * 1000.0:
            _d, m = self._level.popleft()
            total -= m
        self.level_db = statistics.median(d for d, _m in self._level)
        self._since_sample_ms = 0.0

    def feed(self, db: float, *, is_voice: bool, frame_ms: float) -> bool:
        """喂一帧（db=这一帧的 RMS 响度，is_voice=silero 的判定）。

        返回 True=这一帧算「还在说话」。silero 说不是人声 → 永远 False（本模块只做
        减法，不加新的人声）。
        """
        self._judge.append(db)
        self._judge_ms += frame_ms
        while len(self._judge) > 1 and self._judge_ms - frame_ms > self._judge_window_s * 1000.0:
            self._judge.popleft()
            self._judge_ms -= frame_ms
        if not is_voice:
            return False
        smooth = statistics.median(self._judge)
        ref = self.level_db
        stale = self._since_sample_ms > STALE_RESET_S * 1000.0
        if stale and ref is not None and len(self._level) >= MIN_LEVEL_FRAMES:
            # 太久没采到样本：他压低声音 / 换了输入，老基准不可信——重新开始
            self._level.clear()
            self.level_db = None
            ref = None
        # 够响（或基准还没建起来）→ 这帧既是「还在说」，也是基准的样本
        if ref is None or len(self._level) < MIN_LEVEL_FRAMES or smooth >= ref - self.margin_db:
            self._push_level(db, frame_ms)
            return True
        self._since_sample_ms += frame_ms
        return False

    @property
    def floor_db(self) -> float | None:
        """这一刻的静音地板（基准 − 余量），读数用。"""
        return None if self.level_db is None else self.level_db - self.margin_db


# 每个会话一个；按实例 id 懒建（web_voice 持有，测试替身不必带）
_LEVELS: dict[str, VoiceLevel] = {}


def for_instance(instance_id: str) -> VoiceLevel:
    key = instance_id or ""
    lv = _LEVELS.get(key)
    if lv is None:
        lv = _LEVELS[key] = VoiceLevel()
    return lv


def reset(instance_id: str | None = None) -> None:
    """测试用：清掉某实例（或全部）的基准。"""
    if instance_id is None:
        _LEVELS.clear()
    else:
        _LEVELS.pop(instance_id or "", None)
