"""入站事件：监听、去抖、过滤自己发的、先落盘再投递。"""

from __future__ import annotations

from operator_helpers import FTS, OTHER_CHAT

from desktop_operator.config import EventPolicy
from desktop_operator.events.inbox import Inbox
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


def build(tmp_path, *, debounce_s: float = 1.5, allowed=(FTS,)):
    clock = Clock()
    state = {"poll": Poll(rows=[], chat=None, messages=[])}
    inbox = Inbox(tmp_path / "inbox.jsonl", clock=clock)
    emitted = []
    watcher = SessionWatcher(lambda: state["poll"], inbox, policy=EventPolicy(debounce_s=debounce_s),
                             allowed=lambda name: name in allowed, on_emit=emitted.append, clock=clock, sleep=clock.advance)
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
    watcher, _, state, _, emitted = build(tmp_path)
    state["poll"] = Poll(chat=FTS, rows=[row(FTS)], messages=[{"kind": "text", "text": t} for t in ("一", "二", "三")])
    watcher.tick()
    state["poll"] = Poll(chat=FTS, rows=[row(FTS)], messages=[{"kind": "text", "text": t} for t in ("零", "一", "二", "三")])
    watcher.tick()
    state["poll"] = Poll(chat=FTS, rows=[row(FTS)], messages=[])
    watcher.tick()  # 读空了一次：不动基线
    assert emitted == [] and watcher.stats["resets"] == 1
    state["poll"] = Poll(chat=FTS, rows=[row(FTS)], messages=[{"kind": "text", "text": t} for t in ("零", "一", "二", "三", "四")])
    assert [e.text for e in watcher.tick()] == ["四"]


def test_an_empty_read_after_the_switch_does_not_let_history_through(tmp_path) -> None:
    """刚切过去的那一下读了个空列表：之后读出来的历史不算新消息。"""
    watcher, _, state, _, emitted = build(tmp_path)
    state["poll"] = Poll(chat=FTS, rows=[row(FTS)], messages=[])
    watcher.tick()
    state["poll"] = Poll(chat=FTS, rows=[row(FTS)], messages=[{"kind": "text", "text": "早"}, {"kind": "text", "text": "晚"}])
    watcher.tick()
    assert emitted == []


def test_the_same_text_twice_is_two_messages(tmp_path) -> None:
    watcher, _, state, _, emitted = build(tmp_path)
    state["poll"] = Poll(chat=FTS, rows=[row(FTS)], messages=[{"kind": "text", "text": "好的"}, {"kind": "text", "text": "好的"}])
    watcher.tick()
    state["poll"] = Poll(chat=FTS, rows=[row(FTS)], messages=[{"kind": "text", "text": "好的"}] * 3)
    assert [e.text for e in watcher.tick()] == ["好的"]


def test_our_own_bubble_is_filtered_and_media_is_passed_through(tmp_path) -> None:
    watcher, _, state, _, emitted = build(tmp_path)
    state["poll"] = Poll(chat=FTS, rows=[row(FTS)], messages=[{"kind": "text", "text": "早"}])
    watcher.tick()
    watcher.note_sent(FTS, "自动确认")
    state["poll"] = Poll(chat=FTS, rows=[row(FTS)], messages=[{"kind": "text", "text": "早"}, {"kind": "text", "text": "自动确认"},
                                                             {"kind": "media", "text": ""}])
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
