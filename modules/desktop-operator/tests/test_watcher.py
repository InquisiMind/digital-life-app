"""入站事件：监听、去抖、过滤自己发的、先落盘再投递。"""

from __future__ import annotations

import json

from operator_helpers import FTS, OTHER_CHAT

from desktop_operator.config import EventPolicy
from desktop_operator.events.inbox import Inbox
from desktop_operator.events.ledger import CAPACITY_PER_CHAT, SentLedger
from desktop_operator.events.watcher import Poll, SessionWatcher, fresh_tail, split_sender


class Clock:
    def __init__(self) -> None:
        self.t = 100.0

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def row(name: str, unread: int = 0, preview: str = "", time_text: str = "12:00") -> dict:
    return {"name": name, "unread": unread, "preview": preview, "time_text": time_text}


def build(tmp_path, *, debounce_s: float = 1.5, allowed=(FTS,), baseline: bool = False,
          ledger_path=None):
    clock = Clock()
    state = {"poll": Poll(rows=[], chat=None, messages=[])}
    inbox = Inbox(tmp_path / "inbox.jsonl", clock=clock)
    emitted = []
    ledger = SentLedger(ledger_path)
    watcher = SessionWatcher(lambda: state["poll"], inbox, policy=EventPolicy(debounce_s=debounce_s),
                             allowed=lambda name: name in allowed, on_emit=emitted.append, clock=clock, sleep=clock.advance,
                             baseline_path=tmp_path / "watch_baseline.json" if baseline else None,
                             ledger=ledger)
    return watcher, inbox, state, clock, emitted


def test_first_poll_is_the_baseline(tmp_path) -> None:
    watcher, _, state, _, emitted = build(tmp_path)
    state["poll"] = Poll(rows=[row(FTS, unread=3, preview="早: 早上好")])
    assert watcher.tick() == [] and emitted == []


def test_an_unread_increase_becomes_one_event_after_the_debounce(tmp_path) -> None:
    watcher, inbox, state, clock, emitted = build(tmp_path)
    state["poll"] = Poll(rows=[row(FTS, 3, "早: 早上好")])
    watcher.tick()
    state["poll"] = Poll(rows=[row(FTS, 4, "早: 吃了吗", "12:05")])
    assert watcher.tick() == []  # 还在去抖窗口里
    clock.advance(2.0)
    events = watcher.tick()
    assert len(events) == 1 and events[0] is emitted[0]
    event = events[0]
    assert (event.kind, event.chat, event.unread, event.unread_delta) == ("preview", FTS, 4, 1)
    assert (event.sender, event.text, event.time_text) == ("早", "吃了吗", "12:05")
    assert [e.seq for e in inbox.since(0)] == [1]


def test_a_burst_of_messages_is_merged(tmp_path) -> None:
    watcher, _, state, clock, _ = build(tmp_path)
    state["poll"] = Poll(rows=[row(FTS, 3, "早: 早上好")])
    watcher.tick()
    for unread, preview in ((4, "早: 一"), (5, "早: 二"), (6, "早: 三")):
        state["poll"] = Poll(rows=[row(FTS, unread, preview)])
        watcher.tick()
        clock.advance(0.5)
    clock.advance(2.0)
    events = watcher.tick()
    assert len(events) == 1 and events[0].unread_delta == 3 and events[0].text == "三"


def test_reading_a_chat_or_a_time_tick_is_not_a_new_message(tmp_path) -> None:
    watcher, _, state, clock, emitted = build(tmp_path)
    state["poll"] = Poll(rows=[row(FTS, 3, "早: 早上好")])
    watcher.tick()
    state["poll"] = Poll(rows=[row(FTS, 0, "早: 早上好")])  # 未读被清了
    watcher.tick()
    state["poll"] = Poll(rows=[row(FTS, 0, "早: 早上好", "昨天")])  # 只有时间变
    watcher.tick()
    state["poll"] = Poll(rows=[row(FTS, 0, "我: 好的")])  # 你自己在手机上回了话
    watcher.tick()
    clock.advance(5.0)
    watcher.tick()
    assert emitted == []


def test_a_row_tail_change_without_badge_growth_still_fires(tmp_path) -> None:
    """手机上正开着会话发消息：已读同步把角标清在出生之前，行变了也要报。"""
    watcher, _, state, clock, emitted = build(tmp_path)
    state["poll"] = Poll(rows=[row(FTS, 3, "旧预览", "11:20")])
    watcher.tick()
    state["poll"] = Poll(rows=[row(FTS, 0, "旧预览", "11:20")])  # 只是被读掉，不报
    watcher.tick()
    state["poll"] = Poll(rows=[row(FTS, 0, "新消息内容", "13:02")])  # 预览+时间一起变
    watcher.tick()
    clock.advance(2.0)
    events = watcher.tick()
    assert len(events) == 1 and events[0] is emitted[0]
    event = events[0]
    assert (event.kind, event.chat, event.unread, event.unread_delta) == ("preview", FTS, 0, 0)
    assert (event.sender, event.text, event.time_text) == ("", "新消息内容", "13:02")


def test_preview_noise_with_the_same_time_is_not_a_message(tmp_path) -> None:
    """CV 识别抖动：只动预览不动时间的不报。"""
    watcher, _, state, clock, emitted = build(tmp_path)
    state["poll"] = Poll(rows=[row(FTS, 0, "原预览", "12:00")])
    watcher.tick()
    state["poll"] = Poll(rows=[row(FTS, 0, "原预览（抖了一字）", "12:00")])
    watcher.tick()
    clock.advance(5.0)
    watcher.tick()
    assert emitted == []


def test_a_garbled_time_is_not_a_message(tmp_path) -> None:
    """新时间读出来不像时间（识别花了）不报，等下一轮读干净了再说。"""
    watcher, _, state, clock, emitted = build(tmp_path)
    state["poll"] = Poll(rows=[row(FTS, 0, "原预览", "12:00")])
    watcher.tick()
    state["poll"] = Poll(rows=[row(FTS, 0, "新预览", "12:0B")])
    watcher.tick()
    clock.advance(5.0)
    watcher.tick()
    assert emitted == []


def test_time_advance_alone_fires_even_if_the_preview_is_stolen(tmp_path) -> None:
    """行的预览会从邻行错拿（两拍拿到同一句错预览），时间前进就算新动静。"""
    watcher, _, state, clock, emitted = build(tmp_path)
    state["poll"] = Poll(rows=[row(FTS, 0, "臧三：［动画表情］", "13:02")])
    watcher.tick()
    state["poll"] = Poll(rows=[row(FTS, 0, "臧三：［动画表情］", "13:11")])
    watcher.tick()
    clock.advance(2.0)
    events = watcher.tick()
    assert len(events) == 1 and events[0].chat == FTS
    assert (events[0].unread, events[0].unread_delta, events[0].time_text) == (0, 0, "13:11")


def test_a_time_going_backwards_or_to_yesterday_is_not_a_message(tmp_path) -> None:
    """午夜翻日（HH:MM → 昨天）和时间倒退（识别抖动）都不算。"""
    watcher, _, state, clock, emitted = build(tmp_path)
    state["poll"] = Poll(rows=[row(FTS, 0, "旧预览", "13:02")])
    watcher.tick()
    state["poll"] = Poll(rows=[row(FTS, 0, "旧预览", "11:20")])  # 时间倒退
    watcher.tick()
    state["poll"] = Poll(rows=[row(FTS, 0, "旧预览", "昨天")])   # 翻日
    watcher.tick()
    clock.advance(5.0)
    watcher.tick()
    assert emitted == []


def test_a_row_tail_change_without_badge_growth_still_fires(tmp_path) -> None:
    """手机上正开着会话发消息：已读同步把角标清在出生之前，行变了也要报。"""
    watcher, _, state, clock, emitted = build(tmp_path)
    state["poll"] = Poll(rows=[row(FTS, 3, "旧预览", "11:20")])
    watcher.tick()
    state["poll"] = Poll(rows=[row(FTS, 0, "旧预览", "11:20")])  # 只是被读掉，不报
    watcher.tick()
    state["poll"] = Poll(rows=[row(FTS, 0, "新消息内容", "13:02")])  # 时间前进
    watcher.tick()
    clock.advance(2.0)
    events = watcher.tick()
    assert len(events) == 1 and events[0] is emitted[0]
    event = events[0]
    assert (event.kind, event.chat, event.unread, event.unread_delta) == ("preview", FTS, 0, 0)
    assert (event.sender, event.text, event.time_text) == ("", "新消息内容", "13:02")


def test_preview_noise_with_the_same_time_is_not_a_message(tmp_path) -> None:
    """CV 识别抖动：只动预览不动时间的不报。"""
    watcher, _, state, clock, emitted = build(tmp_path)
    state["poll"] = Poll(rows=[row(FTS, 0, "原预览", "12:00")])
    watcher.tick()
    state["poll"] = Poll(rows=[row(FTS, 0, "原预览（抖了一字）", "12:00")])
    watcher.tick()
    clock.advance(5.0)
    watcher.tick()
    assert emitted == []


def test_a_garbled_time_is_not_a_message(tmp_path) -> None:
    """新时间读出来不像时间（识别花了）不报，等下一轮读干净了再说。"""
    watcher, _, state, clock, emitted = build(tmp_path)
    state["poll"] = Poll(rows=[row(FTS, 0, "原预览", "12:00")])
    watcher.tick()
    state["poll"] = Poll(rows=[row(FTS, 0, "新预览", "12:0B")])
    watcher.tick()
    clock.advance(5.0)
    watcher.tick()
    assert emitted == []


def test_a_chat_outside_the_allowlist_is_only_counted(tmp_path) -> None:
    watcher, _, state, clock, emitted = build(tmp_path)
    state["poll"] = Poll(rows=[row(OTHER_CHAT, 5, "张三: 在吗")])
    watcher.tick()
    state["poll"] = Poll(rows=[row(OTHER_CHAT, 6, "张三: 在吗在吗")])
    watcher.tick()
    clock.advance(5.0)
    watcher.tick()
    assert emitted == [] and watcher.stats["ignored_chats"] == 1


def test_our_own_sends_are_not_inbound(tmp_path) -> None:
    watcher, _, state, clock, emitted = build(tmp_path)
    state["poll"] = Poll(rows=[row(FTS, 0, "我: 早")])
    watcher.tick()
    watcher.note_sent(FTS, "自动确认：收到了")
    state["poll"] = Poll(rows=[row(FTS, 0, "我: 自动确认：收到了")])
    watcher.tick()
    state["poll"] = Poll(rows=[row(FTS, 1, "我: 自动确认：收到了")])  # 群里自己发的也可能计数
    watcher.tick()
    clock.advance(5.0)
    watcher.tick()
    assert emitted == [] and watcher.stats["self_filtered"] == 1


def test_a_new_bubble_in_the_open_chat_carries_the_full_text(tmp_path) -> None:
    """新消息来了，尾巴上多一个时间分隔和一个气泡；旧的气泡不重报。"""
    watcher, inbox, state, clock, emitted = build(tmp_path)
    state["poll"] = Poll(chat=FTS, rows=[row(FTS)], messages=[{"kind": "text", "text": "早"}])
    watcher.tick()
    state["poll"] = Poll(chat=FTS, rows=[row(FTS)], messages=[{"kind": "text", "text": "早"}, {"kind": "time", "text": "12:05"},
                                                             {"kind": "text", "text": "晚", "role": None}])
    assert watcher.tick() == []          # 消息路也进去抖队列了：出口归一，静默后才发
    clock.advance(2.0)
    events = watcher.tick()
    assert [(e.kind, e.text) for e in events] == [("message", "晚")] and events[0] is emitted[0]
    assert events[0].time_text == "" and inbox.latest_seq == 1


def test_the_open_chat_must_be_allowlisted_for_full_text(tmp_path) -> None:
    watcher, _, state, _, emitted = build(tmp_path)
    state["poll"] = Poll(chat=OTHER_CHAT, rows=[row(OTHER_CHAT)], messages=[{"kind": "text", "text": "早"}])
    watcher.tick()
    state["poll"] = Poll(chat=OTHER_CHAT, rows=[row(OTHER_CHAT)], messages=[{"kind": "text", "text": "早"}, {"kind": "text", "text": "秘密"}])
    watcher.tick()
    assert emitted == []


def test_switching_chats_resets_the_message_baseline(tmp_path) -> None:
    watcher, _, state, _, emitted = build(tmp_path)
    state["poll"] = Poll(chat=FTS, rows=[row(FTS)], messages=[{"kind": "text", "text": "早"}])
    watcher.tick()
    state["poll"] = Poll(chat=OTHER_CHAT, rows=[row(OTHER_CHAT)], messages=[{"kind": "text", "text": "在吗"}])
    watcher.tick()
    state["poll"] = Poll(chat=FTS, rows=[row(FTS)], messages=[{"kind": "text", "text": "别的会话的第一条"}])
    watcher.tick()
    assert emitted == []


def test_a_scrolled_or_reloaded_list_is_not_guessed(tmp_path) -> None:
    """往上翻了历史、或者列表重载：对不上就不报，重新立基线，之后的尾巴照常。"""
    watcher, _, state, clock, emitted = build(tmp_path)
    state["poll"] = Poll(chat=FTS, rows=[row(FTS)], messages=[{"kind": "text", "text": t} for t in ("一", "二", "三")])
    watcher.tick()
    state["poll"] = Poll(chat=FTS, rows=[row(FTS)], messages=[{"kind": "text", "text": t} for t in ("零", "一", "二", "三")])
    watcher.tick()
    state["poll"] = Poll(chat=FTS, rows=[row(FTS)], messages=[])
    watcher.tick()  # 读空了一次：不动基线
    assert emitted == [] and watcher.stats["resets"] == 1
    state["poll"] = Poll(chat=FTS, rows=[row(FTS)], messages=[{"kind": "text", "text": t} for t in ("零", "一", "二", "三", "四")])
    watcher.tick()
    clock.advance(2.0)
    assert [e.text for e in watcher.tick()] == ["四"]


def test_an_empty_read_after_the_switch_does_not_let_history_through(tmp_path) -> None:
    """刚切过去的那一下读了个空列表：之后读出来的历史不算新消息。"""
    watcher, _, state, _, emitted = build(tmp_path)
    state["poll"] = Poll(chat=FTS, rows=[row(FTS)], messages=[])
    watcher.tick()
    state["poll"] = Poll(chat=FTS, rows=[row(FTS)], messages=[{"kind": "text", "text": "早"}, {"kind": "text", "text": "晚"}])
    watcher.tick()
    assert emitted == []


def test_the_same_text_twice_merges_into_one_event_with_both_lines(tmp_path) -> None:
    """出口归一：同一会话同一静默窗口只出一条事件，两条同文消息合成一行的两行全文。"""
    watcher, _, state, clock, emitted = build(tmp_path)
    state["poll"] = Poll(chat=FTS, rows=[row(FTS)], messages=[{"kind": "text", "text": "好的"}, {"kind": "text", "text": "好的"}])
    watcher.tick()
    state["poll"] = Poll(chat=FTS, rows=[row(FTS)], messages=[{"kind": "text", "text": "好的"}] * 3)
    watcher.tick()
    clock.advance(2.0)
    events = watcher.tick()
    assert len(events) == 1 and events[0] is emitted[0]
    assert events[0].text == "好的"   # 基线里已有两条，新增的是第三条


def test_our_own_bubble_is_filtered_and_media_is_passed_through(tmp_path) -> None:
    watcher, _, state, clock, emitted = build(tmp_path)
    state["poll"] = Poll(chat=FTS, rows=[row(FTS)], messages=[{"kind": "text", "text": "早"}])
    watcher.tick()
    watcher.note_sent(FTS, "自动确认")
    state["poll"] = Poll(chat=FTS, rows=[row(FTS)], messages=[{"kind": "text", "text": "早"}, {"kind": "text", "text": "自动确认"},
                                                             {"kind": "media", "text": ""}])
    watcher.tick()
    clock.advance(2.0)
    events = watcher.tick()
    assert [(e.kind, e.text) for e in events] == [("message", "")] and events[0].preview == ""  # 图片气泡没有文字


def test_a_failed_poll_does_not_kill_the_watcher(tmp_path) -> None:
    watcher, _, state, _, _ = build(tmp_path)
    state["poll"] = None
    assert watcher.tick() == [] and watcher.stats["errors"] == 1


def test_inbox_survives_a_restart_and_keeps_counting(tmp_path) -> None:
    clock = Clock()
    inbox = Inbox(tmp_path / "inbox.jsonl", clock=clock)
    first = inbox.append(kind="preview", chat=FTS, unread_delta=1, text="吃了吗")
    assert (first.seq, inbox.latest_seq) == (1, 1)
    again = Inbox(tmp_path / "inbox.jsonl", clock=clock)
    second = again.append(kind="message", chat=FTS, text="在吗")
    assert second.seq == 2 and [e.text for e in again.since(0)] == ["吃了吗", "在吗"]
    assert again.since(1) == [second] and again.since(0, limit=1) == [again.since(0)[0]]


def test_a_row_floating_up_with_unread_counts_as_new(tmp_path) -> None:
    """原来不在可见列表里的会话来了消息，浮到了顶部。"""
    watcher, _, state, clock, emitted = build(tmp_path)
    state["poll"] = Poll(rows=[row(OTHER_CHAT)])
    watcher.tick()
    state["poll"] = Poll(rows=[row(FTS, 2, "到点了"), row(OTHER_CHAT)])
    watcher.tick()
    state["poll"] = Poll(rows=[row("王五", 0, "刚刚发过"), row(FTS, 2, "到点了"), row(OTHER_CHAT)])  # 浮上来但没有未读：不算
    watcher.tick()
    clock.advance(5.0)
    events = watcher.tick()
    assert [(e.kind, e.chat, e.unread_delta, e.preview) for e in events] == [("preview", FTS, 2, "到点了")] and emitted == events


def test_split_sender() -> None:
    assert split_sender("高冷: [视频]") == ("高冷", "[视频]")
    assert split_sender("张三：在吗") == ("张三", "在吗")
    assert split_sender("没有冒号的一句") == ("", "没有冒号的一句")
    assert split_sender("https://example.com/a: 一段链接") == ("", "https://example.com/a: 一段链接")  # 冒号在协议头里
    assert split_sender("早: https://example.com/a") == ("早", "https://example.com/a")
    assert split_sender("a" * 60 + ": 发送者名字太长，不是群消息的格式") == ("", "a" * 60 + ": 发送者名字太长，不是群消息的格式")
    assert split_sender("") == ("", "")
    assert split_sender("  高冷 : 在吗  ") == ("高冷", "在吗")


def test_fresh_tail() -> None:
    assert fresh_tail(["a", "b"], ["a", "b", "c"]) == 2
    assert fresh_tail(["a", "b", "c"], ["b", "c", "d"]) == 2  # 开头被挤掉
    assert fresh_tail(["a", "b", "c", "d"], ["c", "d", "e"]) == 2
    assert fresh_tail(["a"], ["x", "a"]) == 0  # 往上翻出了历史
    assert fresh_tail([], ["a"]) == 0
    assert fresh_tail(["a"], []) == 0


def test_a_message_that_arrived_while_blind_is_caught_after_the_restart(tmp_path) -> None:
    # 换防接续：上一代进程的基线落了盘。盲区/重启期间来的消息，眼睛一恢复就报出来，不当基线吞掉。
    watcher, _, state, _, emitted = build(tmp_path, baseline=True)
    state["poll"] = Poll(chat=FTS, rows=[row(FTS)], messages=[{"kind": "text", "text": "早"}, {"kind": "text", "text": "中午见"}])
    watcher.tick()
    assert emitted == []
    restarted, _, state2, clock2, emitted2 = build(tmp_path, baseline=True)
    state2["poll"] = Poll(chat=FTS, rows=[row(FTS)],
                          messages=[{"kind": "text", "text": "早"}, {"kind": "text", "text": "中午见"},
                                    {"kind": "text", "text": "晚上吃火锅"}])
    assert restarted.tick() == []     # 进去抖队列
    clock2.advance(2.0)
    events = restarted.tick()
    assert [(e.kind, e.text) for e in events] == [("message", "晚上吃火锅")] and events[0] is emitted2[0]


def test_an_unchanged_tail_after_the_restart_does_not_re_report(tmp_path) -> None:
    # 换防后内容没变：什么都别报
    watcher, _, state, _, _ = build(tmp_path, baseline=True)
    state["poll"] = Poll(chat=FTS, rows=[row(FTS)], messages=[{"kind": "text", "text": "早"}])
    watcher.tick()
    restarted, _, state2, _, emitted2 = build(tmp_path, baseline=True)
    state2["poll"] = Poll(chat=FTS, rows=[row(FTS)], messages=[{"kind": "text", "text": "早"}])
    assert restarted.tick() == [] and emitted2 == []


def test_a_stale_baseline_file_is_discarded(tmp_path) -> None:
    # 基线超过一天就当全新开始：几天前的尾巴接着比，会把旧消息当新报
    path = tmp_path / "watch_baseline.json"
    path.write_text('{"chat": "%s", "texts": ["很久以前"], "saved_at": 1000.0}' % FTS, encoding="utf-8")
    watcher, _, state, _, emitted = build(tmp_path, baseline=True)
    state["poll"] = Poll(chat=FTS, rows=[row(FTS)], messages=[{"kind": "text", "text": "很久以前"}, {"kind": "text", "text": "今早"}])
    assert watcher.tick() == [] and emitted == []  # 过期基线被丢：这一轮先立新基线


def test_right_bubbles_never_wake_anywhere_including_the_test_chat(tmp_path) -> None:
    """本账号发的（right，任何来源——人手打、手机、模块）任何会话都不叫醒。

    曾给 FTZ 留「测试通道」例外：人手打的字照常叫醒。12-14 实证它是持续的
    噪声源——主人在 FTS 里发的三条长文被当事件重复推给 agent（自己看到的
    「自己发送的消息被重复显示」）。摘掉例外：right 一律不报，left 照报。"""
    watcher, _, state, clock, emitted = build(tmp_path)
    state["poll"] = Poll(chat=FTS, rows=[row(FTS)], messages=[{"kind": "text", "text": "早"}])
    watcher.tick()
    state["poll"] = Poll(chat=FTS, rows=[row(FTS)],
                         messages=[{"kind": "text", "text": "早"}, {"kind": "text", "text": "手机上发的", "role": "right"},
                                   {"kind": "text", "text": "对方说的", "role": "left"}])
    watcher.tick()
    clock.advance(2.0)
    events = watcher.tick()
    assert [(e.kind, e.text) for e in events] == [("message", "对方说的")]
    assert watcher.stats["own_bubble_filtered"] >= 1


def test_right_bubbles_in_a_real_chat_never_wake(tmp_path) -> None:
    watcher, _, state, clock, emitted = build(tmp_path)  # 没有测试通道
    state["poll"] = Poll(chat="张三群", rows=[row("张三群")], messages=[{"kind": "text", "text": "早"}])
    watcher.tick()
    state["poll"] = Poll(chat="张三群", rows=[row("张三群")],
                         messages=[{"kind": "text", "text": "早"}, {"kind": "text", "text": "我在群里说的", "role": "right"}])
    watcher.tick()
    clock.advance(2.0)
    assert watcher.tick() == [] and emitted == []


def test_own_preview_without_my_prefix_passes_the_raw_text_to_the_ledger(tmp_path) -> None:
    """FTZ 行预览不带「我：」，split_sender 会从正文冒号剁开；原始预览必须也进台账比对（12-09 seq123 实漏）。"""
    watcher, _, state, clock, emitted = build(tmp_path)
    state["poll"] = Poll(rows=[row(FTS, 0, "早")])
    watcher.tick()
    watcher.note_sent(FTS, "托管稳态：这轮看真实速度")
    state["poll"] = Poll(rows=[row(FTS, 0, "托管稳态：这轮看真实速度", "12:05")])
    watcher.tick()
    state["poll"] = Poll(rows=[row(FTS, 1, "托管稳态：这轮看真实速度", "12:05")])
    watcher.tick()
    clock.advance(5.0)
    watcher.tick()
    assert emitted == [] and watcher.stats["self_filtered"] >= 1


def test_own_truncated_preview_with_ellipsis_still_matches(tmp_path) -> None:
    """长消息的行预览带 … 截断；去省略号后互相包含要认得（12-09 seq124 实漏）。"""
    watcher, _, state, clock, emitted = build(tmp_path)
    state["poll"] = Poll(rows=[row(FTS, 0, "早")])
    watcher.tick()
    sent = "收到，速度测一下：我这条从被叫醒到发出去用了大约 20秒，主要是读会话、核状态的时间。"
    watcher.note_sent(FTS, sent)
    state["poll"] = Poll(rows=[row(FTS, 0, "收到，速度测一下：我这条从被叫醒到发出去用…", "12:05")])
    watcher.tick()
    clock.advance(5.0)
    watcher.tick()
    assert emitted == [] and watcher.stats["self_filtered"] >= 1


def test_own_preview_cut_without_ellipsis_still_matches_by_head(tmp_path) -> None:
    """OCR 掉尾连省略号都没有（「清空.）：按前缀相似度认（12-09 seq125 实漏）。"""
    watcher, _, state, clock, emitted = build(tmp_path)
    state["poll"] = Poll(rows=[row(FTS, 0, "早")])
    watcher.tick()
    watcher.note_sent(FTS, "拆开看：工具内部一共 24.5秒，大头是「清空输入框」11.7秒——那会儿输入框本来是空的，还在慢慢清。")
    state["poll"] = Poll(rows=[row(FTS, 0, "拆开看：工具内部一共 24.5秒，大头是「清空.", "12:05")])
    watcher.tick()
    clock.advance(5.0)
    watcher.tick()
    assert emitted == [] and watcher.stats["self_filtered"] >= 1


def test_a_real_reply_that_resembles_our_text_is_not_swallowed(tmp_path) -> None:
    """别人的消息不许被发件箱误吞：内容不同就不要认成自己发的。"""
    watcher, _, state, clock, emitted = build(tmp_path)
    state["poll"] = Poll(rows=[row(FTS, 0, "早")])
    watcher.tick()
    watcher.note_sent(FTS, "帮我看看这个报错是怎么回事")
    state["poll"] = Poll(rows=[row(FTS, 1, "张三: 收到了，我看看这个报错", "12:05")])
    watcher.tick()
    clock.advance(5.0)
    watcher.tick()
    assert len(emitted) == 1 and watcher.stats["self_filtered"] == 0


# ---- 台账：自家发送按会话记账，无时间窗；重启不丢（12-10 T4：服务重拉后自家气泡被当入站推给小满）----

def test_ledger_survives_watcher_restart(tmp_path) -> None:
    ledger_path = tmp_path / "sent_ledger.json"
    first, _, _, _, _ = build(tmp_path, ledger_path=ledger_path)
    first.note_sent(OTHER_CHAT, "稳定性矩阵 T4：连发第二发，请忽略")
    second, _, _, _, _ = build(tmp_path, ledger_path=ledger_path)  # 模拟服务重拉：全新实例、空内存
    assert second._is_own(OTHER_CHAT, "稳定性矩阵 T4：连发第二发，请忽略") is True
    assert second._is_own(OTHER_CHAT, "别人真的来的消息") is False


def test_ledger_is_bounded_per_chat(tmp_path) -> None:
    """台账按容量界（每会话 64 条），不按时间：最老的挤出去，是给误标留的逃生口。"""
    ledger_path = tmp_path / "sent_ledger.json"
    watcher, _, _, _, _ = build(tmp_path, ledger_path=ledger_path)
    for i in range(CAPACITY_PER_CHAT + 16):
        watcher.note_sent(OTHER_CHAT, f"批量测试 {i:03d}")
    assert watcher._is_own(OTHER_CHAT, f"批量测试 {CAPACITY_PER_CHAT + 15:03d}") is True
    assert watcher._is_own(OTHER_CHAT, "批量测试 000") is False


def test_own_send_that_outlives_a_long_blind_gap_never_wakes(tmp_path) -> None:
    """盲区（窗口被盖住/锁屏）跨过自家发送：行状态停在发送前，恢复可读的第一拍
    time_forward 门重新武装，把自家旧消息当新动静。台账没有时间窗，隔多久都认得
    （12-11 实证：02:47 自家测试消息，10:25 窗口重新可读后被当 preview 叫醒了 agent，
    隔了 7.6 小时——旧发件箱两分钟就过期，拦不住）。"""
    watcher, _, state, clock, emitted = build(tmp_path)
    state["poll"] = Poll(rows=[row(FTS, 0, "昨晚的消息", "昨天")])
    watcher.tick()  # 盲区前最后一次可读：行状态停在昨天
    watcher.note_sent(FTS, "三处修复部署后的回归一发，请忽略")
    clock.advance(7.6 * 3600)  # 盲区 7.6 小时（实测的间隔）
    state["poll"] = Poll(rows=[row(FTS, 0, "三处修复部署后的回归一发，请忽略", "02:47")])
    assert watcher.tick() == [] and emitted == []
    assert watcher.stats["self_filtered"] >= 1
    # 盲区里真来的别人消息照常报：台账只答"是谁的"，不许吞真消息
    state["poll"] = Poll(rows=[row(FTS, 2, "张三: 早", "10:26")])
    watcher.tick()          # 进去抖队列
    clock.advance(3.0)
    events = watcher.tick()  # 过了静默窗口，放行
    assert len(events) == 1 and events[0].kind == "preview" and "早" in events[0].text


def test_a_same_text_repeat_is_swallowed_on_the_row_leg(tmp_path) -> None:
    """行路同文即吞，角标涨了也不放行——群里自己发的也可能计数（12-09 实测）。
    宁可漏一次同文真消息（气泡路 left 会兜住），不可把自家回声叫醒所有 agent。"""
    watcher, _, state, clock, emitted = build(tmp_path)
    state["poll"] = Poll(rows=[row(FTS, 0, "早")])
    watcher.tick()
    watcher.note_sent(FTS, "收到")
    state["poll"] = Poll(rows=[row(FTS, 1, "收到", "12:05")])
    watcher.tick()
    clock.advance(3.0)
    assert watcher.tick() == [] and emitted == [] and watcher.stats["self_filtered"] == 1


def test_a_left_bubble_repeating_our_text_still_wakes_but_a_right_one_does_not(tmp_path) -> None:
    """气泡路同文碰撞：明确是对方（left）就报；right 或判不出就按台账当自家回声。"""
    watcher, _, state, clock, emitted = build(tmp_path)
    state["poll"] = Poll(chat=FTS, rows=[row(FTS)], messages=[{"kind": "text", "text": "早"}])
    watcher.tick()
    watcher.note_sent(FTS, "好的，就这么办")
    # 判不出左右（CV 常态）：台账说发过 → 不叫醒
    state["poll"] = Poll(chat=FTS, rows=[row(FTS)],
                         messages=[{"kind": "text", "text": "早"}, {"kind": "text", "text": "好的，就这么办", "role": None}])
    watcher.tick()
    clock.advance(3.0)
    assert watcher.tick() == [] and emitted == []
    # 明确是对方（left）：同文也照报
    state["poll"] = Poll(chat=FTS, rows=[row(FTS)],
                         messages=[{"kind": "text", "text": "早"},
                                   {"kind": "text", "text": "好的，就这么办", "role": None},
                                   {"kind": "text", "text": "好的，就这么办", "role": "left"}])
    watcher.tick()
    clock.advance(3.0)
    events = watcher.tick()
    assert any("好的，就这么办" in e.text for e in events)


def test_a_noisy_reread_of_the_same_message_never_refires(tmp_path) -> None:
    """同一条消息的下一帧 OCR 有字符噪声时，不再重报一遍（12-14 双报实证）。

    主人在 FTS 发了一条 307 字长文，10 秒后同一文本又出树一遍：中间某拍的
    噪声让列表精确对不上，走 resets 路，而旧的模糊比对（0.88 原文比）认不出
    「自己的上一帧」。归一化（大小写/空白/标点）后再比才对准噪声形态。"""
    watcher, _, state, clock, emitted = build(tmp_path)
    first = "Codex CLI 接入 AIHubMix·第3页/共3页--四、验证：终端执行 codex（引号里随便一句话），能回答即通。参考：docs.aihubmix.com 的 Codex-CLI 页。"
    state["poll"] = Poll(chat=FTS, rows=[row(FTS)], messages=[{"kind": "text", "text": "早"}])
    watcher.tick()
    state["poll"] = Poll(chat=FTS, rows=[row(FTS)],
                         messages=[{"kind": "text", "text": "早"}, {"kind": "text", "text": first, "role": "left"}])
    watcher.tick()          # 第一帧：新消息，进去抖队列
    clock.advance(3.0)
    watcher.tick()
    assert len(emitted) == 1
    noisy = "Cadex CLI 接入 AIHubMIx·第3页/共3页--四、验证：终端执行 codex（引 号里随便 一句话），能回答即通。参考：docs.aihuomix.com 的 Coslex-CLI 页。"
    state["poll"] = Poll(chat=FTS, rows=[row(FTS)],
                         messages=[{"kind": "text", "text": "早".replace("早", "Early")}, {"kind": "text", "text": noisy, "role": "left"}])
    watcher.tick()
    clock.advance(3.0)
    watcher.tick()
    assert len(emitted) == 1 and emitted[0].seq == 1  # 噪声帧不再出第二条
    assert watcher.stats["resets"] >= 1               # 确实走的 resets 路（对不上一帧才靠记忆拦）


def test_badge_noise_never_becomes_a_message(tmp_path) -> None:
    # 文件卡片徽标 + OCR 抖动变体：不管长什么样都不进事件（12-10 深夜反复叫醒的源头）
    watcher, _, state, clock, emitted = build(tmp_path)
    state["poll"] = Poll(chat=FTS, rows=[], messages=[
        {"kind": "text", "text": "•微信电脑版", "role": None},
        {"kind": "text", "text": ". 微信电脑版", "role": None},
        {"kind": "text", "text": "：微信电脑版\n•微信电脑版", "role": None},
    ])
    for _ in range(3):
        watcher.tick()
    assert emitted == []
    # 尾巴对不上走重置回退时，真消息不因含「微信电脑版」字样被发件箱/模糊比对误吞
    state["poll"] = Poll(chat=FTS, rows=[], messages=[
        {"kind": "text", "text": "别人发来的真消息，请查收", "role": "left"},
    ])
    watcher.tick()          # 进去抖队列
    clock.advance(3.0)      # 过去静默窗口
    watcher.tick()          # 放行
    assert any("别人发来的真消息" in e.text for e in emitted)
    assert all("微信电脑版" not in e.text for e in emitted)
