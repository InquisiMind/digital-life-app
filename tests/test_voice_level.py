"""第二票「响不响」：离线量过的行为钉进测试（2026-12-23 zhp「只有背景音它还说我在说话」）。

离线（他标「是我」的 38 句存档音频、与线上同参数的 silero）：
  参照 true_end = 最后一个 ≥（人声 75 分位 −15dB）的帧，不看 silero 同不同意
  余量 −15dB：把 silero 认的最后一声提前 中位 336ms、最大 800ms；
              切过头（比真说完更早）中位 −160ms、最大 −96ms —— 一句都没切进真声音里
  余量 −10dB：提前 432ms，但有 1 句切过头 160ms
  余量 −25dB：提前降到 208ms
→ 取 −15dB。这里把结论背后的行为钉住：只做减法、突发声骗不过、掉下去很快停、
  基准跟着电平走、长时间没样本就重来。
"""
from __future__ import annotations

from infrastructure.perception.voice import level as level_mod

FR = 32.0          # 32ms 一帧（16k/16bit mono）
SETTLE_FRAMES = 6  # 判定窗口 0.3s 是中位：掉下去后约 0.15s（5 帧）内翻面，留 6 帧余量


def _feed(lv: level_mod.VoiceLevel, dbs: list[float], *, voice: bool = True) -> list[bool]:
    return [lv.feed(d, is_voice=voice, frame_ms=FR) for d in dbs]


def _settled(votes: list[bool]) -> bool:
    """掉下去之后是否已经停住：等判定窗口平滑完，剩下的都不算「还在说」。"""
    tail = votes[SETTLE_FRAMES:]
    return bool(tail) and not any(tail)


def test_it_only_subtracts_never_adds():
    """silero 说不是人声 → 永远不算「还在说」（本模块只做减法）。"""
    lv = level_mod.VoiceLevel()
    assert _feed(lv, [-30.0] * 40, voice=False) == [False] * 40


def test_a_quiet_tail_stops_counting_as_speech():
    """句尾掉到说话电平以下一大截：平滑过后不算「还在说」——被按住的就是这截尾巴。"""
    lv = level_mod.VoiceLevel()
    loud = _feed(lv, [-30.0] * 40)                      # 说话（先把基准建起来）
    assert all(loud[level_mod.MIN_LEVEL_FRAMES:])
    quiet = _feed(lv, [-60.0] * 20)                     # 只剩背景（低 30dB）
    assert _settled(quiet)


def test_background_chatter_below_the_floor_does_not_hold_the_clock():
    """背景里有像人声的纹理、但比说话电平低很多：silero 点头也不算。"""
    lv = level_mod.VoiceLevel()
    _feed(lv, [-30.0] * 40)
    assert _settled(_feed(lv, [-52.0] * 20))            # 低 22dB > 余量 15


def test_speech_at_the_same_level_keeps_counting():
    """正常说话一直算——第二票不是把声音挡在外面。"""
    lv = level_mod.VoiceLevel()
    assert all(_feed(lv, [-30.0] * 60))


def test_a_single_loud_bang_cannot_win_the_judgement():
    """一声「邦」（单帧很响）骗不过判定窗口：它是中位，不是峰值。"""
    lv = level_mod.VoiceLevel()
    _feed(lv, [-30.0] * 40)
    assert _settled(_feed(lv, [-60.0] * 20))            # 静下来了
    lv.feed(-5.0, is_voice=True, frame_ms=FR)           # 插一帧极响
    assert not lv.feed(-60.0, is_voice=True, frame_ms=FR)   # 之后照旧不算


def test_the_reference_follows_the_microphone_level():
    """基准跟着电平走：整体提高 12dB（换了麦克风/调了增益）也照样认。"""
    lv = level_mod.VoiceLevel()
    _feed(lv, [-40.0] * 40)
    assert all(_feed(lv, [-28.0] * 60))                 # 高了 12dB：仍是说话
    assert lv.level_db is not None and lv.level_db > -38.0   # 基准跟着上移了


def test_a_long_silence_lets_a_quieter_voice_start_over():
    """两秒多没有样本（他压低声音/换了输入）：老基准作废，下一句算说话。"""
    lv = level_mod.VoiceLevel()
    _feed(lv, [-30.0] * 40)
    _feed(lv, [-60.0] * 80)                             # 2.5 秒静音
    assert lv.feed(-52.0, is_voice=True, frame_ms=FR)   # 比老基准低 22dB，也算


def test_the_margin_is_the_offline_measured_one():
    """余量就是离线定的 15dB（提前 336ms / 不切声），改它要重新跑离线。"""
    assert level_mod.MARGIN_DB == 15.0


def test_reset_clears_the_reference():
    level_mod.reset("i-x")
    lv1 = level_mod.for_instance("i-x")
    _feed(lv1, [-30.0] * 40)
    assert lv1.level_db is not None
    level_mod.reset("i-x")
    lv2 = level_mod.for_instance("i-x")
    assert lv2 is not lv1 and lv2.level_db is None


def test_the_reference_is_a_median_of_recent_frames():
    """基准是最近 3 秒的中位：一两帧异常拉不动它。"""
    lv = level_mod.VoiceLevel()
    _feed(lv, [-30.0] * 90)                             # 3 秒的稳定电平
    base = lv.level_db
    lv.feed(-90.0, is_voice=True, frame_ms=FR)          # 偶尔一帧很轻
    assert lv.level_db is not None and base is not None and abs(lv.level_db - base) < 6.0
