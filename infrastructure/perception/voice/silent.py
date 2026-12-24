"""静默期策略（2026-12-06 语音栈重构 B2：自会话类剥出，逻辑不动）。

静默期的状态操作（进入/退出/过期、收集、发射）留在会话类；这里只放不碰
会话状态的策略：条目分段、触发句归一与剔重、唤醒汇总的四分编排、自动静默
看门狗的判据、对话余温的判据。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

# 静默期汇总的固定字样。**这里是生成方，所以字样写在这里**；与之同源的
# 读侧常量在 domain/wake_envelope.py（voice/ 包不许 import domain 层——
# tests/test_voice_ports.py 的分层守卫）。两边不许各自漂：
# tests/test_event_envelope_single_source.py 有一条测试逐字比对这两处。
SILENT_PREAMBLE = "（你刚从静默期返回"
SILENT_BG_SECTION = "[背景]"
SILENT_NOW_SECTION = "[当前情况]"
SILENT_TRIGGER_TAIL = "（←触发句）"


def split_entries(entries: list[tuple[float, str]], now_ts: float,
                 gap_s: float = 3.0) -> tuple[list, list]:
    """静默收集分段（2026-11-07 zhp 规格）：从触发时刻往回走，相邻间隔
    ≤gap_s 的连续段归「当前情况」（跟着唤醒句出现），其余归「背景」
    （引用块展示）。返回 (background, recent)，各自按时间正序。"""
    recent_rev: list[tuple[float, str]] = []
    cursor = now_ts
    for ts, text in reversed(entries):
        if cursor - ts <= gap_s:
            recent_rev.append((ts, text))
            cursor = ts
        else:
            break
    recent = list(reversed(recent_rev))
    background = list(entries[:len(entries) - len(recent)])
    return background, recent


_SILENT_PUNCT = str.maketrans("", "", "，。！？,.!?;；:：、\"'“”‘’（）()[]【】 \t\n")


def norm_text(text: str) -> str:
    """触发句比对用归一化：剥「说话人：」前缀+去标点空白（definite 修订
    与 in_progress 收集版常差一个句号/标点，逐字比对会漏）。"""
    s = text.strip()
    if "：" in s:
        head, _, rest = s.partition("：")
        if head and len(head) <= 12 and rest:
            s = rest
    return s.translate(_SILENT_PUNCT)


def is_trigger_dup(entry_text: str, trigger_text: str) -> bool:
    """队尾条目是否即触发句自身（含其 in_progress 分段）：触发句先被收集
    （当时说话人=未知，前缀对不上识别后版本）、flush 再以识别后前缀单独
    成行——zhp 真机截图实锤"最后两条一样，一个未知说话人一个我"。
    仅做尾部连续剔除，停于第一条不匹配（保守，不动真背景）。"""
    ent, trig = norm_text(entry_text), norm_text(trigger_text)
    if not ent or not trig:
        return False
    if ent == trig:
        return True
    # 短碎片（<4 字归一化）只认全等——防误吞"帮我"这类真背景短句
    if len(ent) < 4 or len(trig) < 4:
        return False
    return trig.startswith(ent) or ent.startswith(trig)


@dataclass(frozen=True)
class WakeSummary:
    """唤醒汇总：给模型的正文 + 前端引用块要的结构化部分。"""

    text: str
    background: list[str] = field(default_factory=list)
    recent: list[str] = field(default_factory=list)
    head: str = ""            # 省略提示行；非空=更早的背景被省略


def compose_wake_summary(entries: list[tuple[float, str]], trigger_sentence: str,
                         now: float, *, recent_gap_s: float,
                         summary_max: int) -> WakeSummary:
    """静默期收集 → 一条唤醒汇总（2026-11-07 zhp 四分规格）。

    ①太早省略的背景（只在头部标记条数）②没省略的背景 ③近期背景（间隔
    ≤recent_gap_s 连着触发句，跟唤醒句一起出现）④触发句。省略只作用于背景。
    """
    background, recent = split_entries(entries, now, recent_gap_s)
    fmt = lambda seq: [time.strftime("[%H:%M]", time.localtime(ts)) + " " + t
                       for ts, t in seq]
    bg_lines, recent_lines = fmt(background), fmt(recent)
    head = ""
    if sum(len(t) for _, t in background) > summary_max:
        kept: list[str] = []
        kept_len = 0
        while bg_lines and kept_len < summary_max:
            line = bg_lines.pop()
            kept.insert(0, line)
            kept_len += len(line) + 2
        head = (f"……更早内容已省略（本次共 {len(background)} 条，"
                f"调 get_silent_log 查看全部）")
        bg_lines = kept
    parts = [SILENT_PREAMBLE + "——以下是你静默期间安静收集的背景，"
             "以及紧接触发句的当前情况。）"]
    if bg_lines or head:
        parts.append(SILENT_BG_SECTION + ("\n" + head if head else "")
                     + "\n" + "\n".join(bg_lines))
    parts.append(SILENT_NOW_SECTION)
    if recent_lines:
        parts.append("\n".join(recent_lines))
    parts.append(f"[{time.strftime('%H:%M', time.localtime(now))}] {trigger_sentence}{SILENT_TRIGGER_TAIL}")
    if head:
        parts.append("（以上是静默期全部收集，可调 get_silent_log 查看更多/全部）")
    return WakeSummary(text="\n".join(parts), background=bg_lines,
                       recent=recent_lines, head=head)


def auto_silence_due(*, now: float, last_agent_spoke_at: float, voice_epoch_at: float,
                     dialogue_entered_at: float, threshold_s: float,
                     member_spoke_at: float | None = None) -> bool:
    """自动静默看门狗的判据：本轮对话里，模型是不是已超阈值没出声。

    计时基准=max(模型开口锚, 零活动纪元兜底, 本轮对话起点)。

    「谁说话都算」的对话活动锚不进基准（2026-11-14 zhp 澄清：实案是媒体解说声
    过声纹门被当人说话，锚被连续刷新令静默永不触发）——那时分不清是谁在说。

    member_spoke_at（2026-12-24 zhp「之前是因为识别不出我还是背景音，所以才
    这样了。但如果能识别出来的人，等于已注册声纹人，那就没问题了」）：说话人
    标注在管「是谁」时，传「上一次认出注册成员说话」的时刻，也进基准——认出
    的人在说话，就不是「没有值得听的」。认不出的（别人 / 杂音 / 判不了）不会有
    新时刻传进来，照旧不续窗。声纹没在管「是谁」传 None，判据同 2026-11-14。
    """
    latest = max(last_agent_spoke_at, voice_epoch_at, dialogue_entered_at)
    if member_spoke_at is not None:
        latest = max(latest, member_spoke_at)
    return now - latest >= threshold_s


def dialog_warm(*, now: float, last_agent_spoke_at: float, last_fast_lane_at: float,
                warm_s: float) -> bool:
    """对话惯性事实（voice_lane 判定输入，2026-12-03）：快速通道最近活动是否
    还在余温窗内。锚=max(模型出声锚, 最近快速道投递)。"""
    last = max(last_agent_spoke_at or 0.0, last_fast_lane_at or 0.0)
    return bool(last) and (now - last) <= warm_s
