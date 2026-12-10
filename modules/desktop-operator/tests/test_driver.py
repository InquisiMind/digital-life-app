"""微信流程：发消息、打开会话、读尾部、恢复原状。重点在每一种"不该发"的情况上。"""

from __future__ import annotations

import random

import pytest
from operator_helpers import FTS, HIDDEN_CHAT, OTHER_CHAT, OTHER_PID, WX_PID, FakeBackend, FakeWrites, World, make_perceiver

from desktop_operator.apps.wechat.driver import WeChatDriver
from desktop_operator.config import ForegroundPolicy, SendPolicy
from desktop_operator.errors import (
    Busy, ChatChanged, NeedsConfirmation, NotAllowed, OperatorError, QuotaExceeded, Stopped,
    SwitchFailed, VerificationFailed,
)
from desktop_operator.safety.policy import ChatPolicy, Quota
from desktop_operator.safety.state import SendLog, StopToken


class Clock:
    def __init__(self, start: float = 1_000_000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def build(world: World, tmp_path, *, send: SendPolicy | None = None, foreground: ForegroundPolicy | None = None,
          granted: tuple[str, ...] = (), clock: Clock | None = None) -> tuple[WeChatDriver, StopToken, SendLog, Clock]:
    clock = clock or Clock()
    send = send or SendPolicy()
    policy = ChatPolicy(send=send)
    for name in granted:
        policy.grant(name)
    stop = StopToken(tmp_path / "STOP")
    send_log = SendLog(tmp_path / "sends.jsonl", clock=clock)
    driver = WeChatDriver(
        make_perceiver(world), FakeBackend(world), FakeWrites(world), policy=policy, quota=Quota(send, clock=clock),
        stop=stop, send_log=send_log, foreground=foreground or ForegroundPolicy(), send_policy=send,
        sleep=clock.advance, clock=clock,
    )
    return driver, stop, send_log, clock


# ---- 发消息 --------------------------------------------------------------------------------


def test_send_in_the_open_chat_is_silent(tmp_path) -> None:
    """会话已经开着：不激活、不点击，只写值和回车。"""
    world = World(current=FTS)
    driver, _, send_log, _ = build(world, tmp_path)
    result = driver.send_text(FTS, "你好")
    # readback/press-return 是细分埋点：读回循环、按键各记一步，「卡在哪」能对到 2 秒以内。
    # 12-10 zhp 定调：核对就两条（框里=原文、头顶=目标会话），都在 return 前核完，事后不加读
    assert result.state == "sent" and result.steps == [
        "open", "clear-input", "write", "readback", "press-return", "return", "verify"]
    assert world.chats[FTS][-1] == ("right", "你好") and world.input == ""
    assert world.activations == 0 and world.clicks == [] and world.front == OTHER_PID
    assert [r["state"] for r in send_log._log.read()] == ["sent"]


def test_send_to_a_hidden_chat_goes_through_search_and_gives_the_front_back(tmp_path) -> None:
    """会话不在可见列表里：等停手 → 提前台 → 点搜索框 → 写名字 → 点结果 → 还前台 → 后台写和发。"""
    world = World(current=OTHER_CHAT, visible=[OTHER_CHAT], chats={HIDDEN_CHAT: [], OTHER_CHAT: [("left", "在吗")]})
    driver, _, _, _ = build(world, tmp_path, granted=(HIDDEN_CHAT,))
    result = driver.send_text(HIDDEN_CHAT, "在的")
    assert result.state == "sent"
    roles = [c[2] for c in world.clicks]
    assert roles[0] == ("AXTextArea", "AXTextField", "AXComboBox", "AXSearchField") and roles[1] is None
    assert world.front == OTHER_PID and world.give_backs == [OTHER_PID]
    assert world.chats[HIDDEN_CHAT] == [("right", "在的")] and world.search == ""


def test_chat_outside_the_allowlist_needs_a_human(tmp_path) -> None:
    world = World(current=OTHER_CHAT)
    driver, _, _, _ = build(world, tmp_path)
    with pytest.raises(NeedsConfirmation):
        driver.send_text(OTHER_CHAT, "在吗")
    strict, _, _, _ = build(World(current=OTHER_CHAT), tmp_path, send=SendPolicy(mode="deny"))
    with pytest.raises(NotAllowed):
        strict.send_text(OTHER_CHAT, "在吗")
    assert world.keys == [] and world.chats[OTHER_CHAT] == [("left", "在吗")]


def test_stop_token_blocks_every_side_effect(tmp_path) -> None:
    world = World(current=FTS)
    driver, stop, _, _ = build(world, tmp_path)
    stop.request("测试")
    with pytest.raises(Stopped):
        driver.send_text(FTS, "你好")
    assert world.keys == [] and world.chats[FTS] == [("right", "早"), ("left", "晚")]


def test_send_clears_whatever_is_in_the_input_first(tmp_path) -> None:
    """发送是工具，清输入框是它的内务：框里有残留（人的半句/幻影读数）也照发，不再报 draft_conflict。"""
    world = World(current=FTS, input_value="没写完的话")
    driver, _, _, _ = build(world, tmp_path)
    result = driver.send_text(FTS, "你好")
    assert result.state == "sent"   # 不再报 draft_conflict
    assert world.chats[FTS][-1] == ("right", "你好")   # 发出去的是新话，不是「没写完的话你好」


def test_no_switch_while_the_user_is_working(tmp_path) -> None:
    world = World(current=OTHER_CHAT, user_busy=True)
    driver, _, _, _ = build(world, tmp_path)
    with pytest.raises(Busy):
        driver.send_text(FTS, "你好")
    assert world.activations == 0 and world.current == OTHER_CHAT


def test_foreground_can_be_forbidden(tmp_path) -> None:
    world = World(current=OTHER_CHAT)
    driver, _, _, _ = build(world, tmp_path, foreground=ForegroundPolicy(allowed=False))
    with pytest.raises(SwitchFailed):
        driver.send_text(FTS, "你好")
    assert world.activations == 0
    open_world = World(current=FTS)
    open_driver, _, _, _ = build(open_world, tmp_path, foreground=ForegroundPolicy(allowed=False))
    assert open_driver.send_text(FTS, "你好").state == "sent"


def test_quota_limits_the_rate_per_chat_and_per_minute(tmp_path) -> None:
    clock = Clock()
    world = World(current=FTS)
    # 间隔给 20s：假时钟跟着流程里的 sleep 走，发送内部 sleep 总和远到不了 20s，
    # 断言就不会被流程耗时漂移顶穿（0.2→0.6 的重绘等待曾把 3s 间隔顶穿）
    driver, _, _, _ = build(world, tmp_path,
                            send=SendPolicy(per_minute=2, per_chat_min_interval_s=20.0), clock=clock)
    assert driver.send_text(FTS, "一").state == "sent"
    with pytest.raises(QuotaExceeded) as too_soon:
        driver.send_text(FTS, "二")
    assert too_soon.value.detail["window"] == "per_chat"
    clock.advance(21)
    assert driver.send_text(FTS, "二").state == "sent"
    clock.advance(21)
    with pytest.raises(QuotaExceeded) as too_many:
        driver.send_text(FTS, "三")
    assert too_many.value.detail == {"window": "minute", "limit": 2, "used": 2}
    assert len(world.chats[FTS]) == 4


def test_the_same_client_msg_id_is_sent_once(tmp_path) -> None:
    world = World(current=FTS)
    driver, _, _, clock = build(world, tmp_path)
    first = driver.send_text(FTS, "只发一次", client_msg_id="abc")
    clock.advance(10)
    again = driver.send_text(FTS, "只发一次", client_msg_id="abc")
    assert first.state == again.state == "sent" and again.replayed is True
    assert [text for _, text in world.chats[FTS]] == ["早", "晚", "只发一次"]


def test_a_failed_attempt_does_not_block_the_retry(tmp_path) -> None:
    """上次明确没发出去的，同一个编号重来要真的再试。"""
    clock = Clock()
    world = World(current=FTS, return_sends=False)
    driver, _, _, _ = build(world, tmp_path, clock=clock)
    assert driver.send_text(FTS, "再试", client_msg_id="abc").state == "failed"
    assert world.input == ""
    clock.advance(10)
    world.return_sends = True
    assert driver.send_text(FTS, "再试", client_msg_id="abc").state == "sent"


def test_when_return_does_not_send_the_state_is_failed_and_our_text_is_cleared(tmp_path) -> None:
    world = World(current=FTS, return_sends=False)
    driver, _, send_log, _ = build(world, tmp_path)
    result = driver.send_text(FTS, "发不出去")
    assert result.state == "failed" and "没有清空" in result.reason and result.steps[-1] == "verify"
    assert world.input == "" and [k for k, _ in world.keys if k == "return"] == ["return", "return"]
    assert [mods for key, mods in world.keys if key == "return"] == [(), ("cmd",)]  # 第二下是 ⌘+return
    assert send_log._log.read()[0]["state"] == "failed"


def test_box_cleared_is_sent_without_post_return_reads(tmp_path) -> None:
    """return 后不加读（12-10 zhp 定调：核对就两条，都在 return 前核完）。
    输入框被微信清空＝应用亲口的回执，直接 sent——气泡/行核那几拍额外截图，
    每一拍都是一次误读机会（12-10 同事机假阴性事故），砍掉。"""
    world = World(current=FTS)
    world.send_now = lambda: setattr(world, "input", "")  # type: ignore[method-assign]
    driver, _, send_log, _ = build(world, tmp_path)
    result = driver.send_text(FTS, "会消失的消息")
    assert result.state == "sent"
    assert "title-check" not in result.steps and "bubble-check" not in result.steps
    assert send_log._log.read()[0]["state"] == "sent"


def test_writing_into_the_wrong_chat_is_caught_before_sending(tmp_path) -> None:
    """打字途中用户切了会话：守门在段与段之间拦下，不按键，落进别人输入框的字清掉。"""
    world = World(current=FTS)
    driver, _, _, _ = build(world, tmp_path)
    backend = driver.backend

    def switch_after_typing(_pid: int, _text: str) -> None:
        world.current = OTHER_CHAT
        world.input = ""

    backend.post_text = switch_after_typing  # type: ignore[method-assign]
    driver._rng_factory = lambda: random.Random(2)  # 播种：保证多块，守门必然在段间触发
    with pytest.raises(ChatChanged):
        driver.send_text(FTS, "你好，这是一条测试消息")
    assert not any(key == "return" for key, _ in world.keys) and world.input == "" and world.current == OTHER_CHAT


def test_paste_landed_accepts_two_char_names() -> None:
    """粘贴读回判据：框里出现目标名就算粘上，不看长度。

    回归 19:20 李四轮：_read_is_ours 的 3 字下限把 2 字名永远判假，
    再贴不清框，叠成 李四李四李四（帧在案）。"""
    from desktop_operator.apps.wechat.driver import _paste_landed

    assert _paste_landed("李四", "李四")
    assert _paste_landed("搜索李四", "李四")       # 占位符连着读出来也算
    assert _paste_landed("李四李四李四", "李四")   # 框里只会有我们粘的内容
    assert not _paste_landed("", "李四")
    assert not _paste_landed("文件传输助手", "李四")
    assert not _paste_landed("李四", "")


def test_search_click_point_uses_panel_reference() -> None:
    """搜索框点位按列表面板参照：面板自检成功时落点在真搜索框横带内（面板左半、窗顶）。"""
    from desktop_operator.apps.wechat.driver import _search_click_point

    bounds = (50.0, 100.0, 1224.0, 925.0)     # 2026-12-08 拉宽后的实窗
    panel = (50.0, 100.0, 447.0, 925.0)       # 面板自检实测 win_list
    x, y = _search_click_point(bounds, panel, 397.0)
    assert 150.0 <= x <= 330.0 and 110.0 <= y <= 145.0


def test_search_click_point_falls_back_to_fixed_panel() -> None:
    """自检失败退整窗时按固定面板宽兜底：宽窗上不再被整窗比例算进聊天工具栏
    （回归 20:4x 李四轮：整窗硬算点在 (604,128)，浮层永远出不来）。"""
    from desktop_operator.apps.wechat.driver import _search_click_point

    bounds = (50.0, 100.0, 1224.0, 925.0)
    x, y = _search_click_point(bounds, bounds, 397.0)   # win_list 退成了整窗
    assert 150.0 <= x <= 360.0 and 110.0 <= y <= 145.0  # 落点回到搜索框横带


def test_candidate_line_matches_merged_section_headers() -> None:
    """候选行认法：段落头和名字被 OCR 连成一行（「功能文件传输助手」）也认得出
    （回归 10:06 FTZ 轮：候选就在最顶上，同长比对三轮全空）。
    12-09 定调（张三/张三丰）：严格同名——整名包含不再算候选，联系人
    不能靠包含关系吃进 联系人张三三；找不到就报错让调用方改参数。"""
    from desktop_operator.apps.wechat.driver import _candidate_line_matches

    assert _candidate_line_matches("功能文件传输助手", "文件传输助手")   # 段落头连行（唯一例外）
    assert _candidate_line_matches("最近在搜文件传输助手", "文件传输助手")  # 另一个已知分区头连行
    assert _candidate_line_matches("文件传输助手", "文件传输助手")        # 干净行
    assert _candidate_line_matches("文仹传输助手", "文件传输助手")        # 同长错一字
    assert not _candidate_line_matches("文件传输助手京东购物", "文件传输助手")  # 名后缀杂质：不再吃进
    assert not _candidate_line_matches("联系人张三三", "联系人")          # 别名扩展：正是要堵的张三/张三丰
    assert not _candidate_line_matches("欢迎大家", "文件传输助手")        # 不相干
    assert not _candidate_line_matches("联系人张三三联系人", "联系人")     # 头连行也不认：前缀不是已知分区头
    assert not _candidate_line_matches("", "文件传输助手") and not _candidate_line_matches("文件传输助手", "")


def test_candidate_elements_numbered_top_down_with_sections() -> None:
    """元素表协议的表：自上而下编 e1..eN，按分区如实标段（联系人区/聊天记录区/网页建议区），
    分区头不入表、单字符杂点不入表——模型选条只许引用 id，框由这张表给出；
    分区语义是教给模型的（prompt），表只负责如实标段，不替模型裁剪。"""
    from desktop_operator.apps.wechat.driver import _candidate_elements

    class Line:
        def __init__(self, text, box):
            self.text, self.box = text, box

    # 12-09 李四轮的真实分区结构：最常使用 → 聊天记录 → 搜索网络结果
    lines = [
        Line("文件传输助手京东购物", (136.0, 416.0, 253.0, 430.0)),   # 网页建议区（乱序给，验证按 y 排）
        Line("李四 我是李四 10/25", (134.0, 254.0, 260.0, 268.0)),    # 聊天记录区：如实入表，选不选归模型
        Line("最常使用", (134.0, 100.0, 190.0, 114.0)),               # 分区头：不入表
        Line("李四", (134.0, 154.0, 162.0, 168.0)),                   # 联系人区
        Line("聊天记录", (134.0, 200.0, 196.0, 214.0)),               # 分区头：不入表
        Line("搜索网络结果", (134.0, 400.0, 210.0, 414.0)),           # 分区头：不入表
        Line("功", (134.0, 350.0, 139.0, 364.0)),                     # 5pt 宽：杂点不入表
    ]
    table = _candidate_elements(lines)
    assert [eid for eid, _line, _section in table] == ["e1", "e2", "e3"]
    assert [section for _eid, _line, section in table] == ["联系人区", "聊天记录区", "网页建议区"]
    assert table[0][1].text == "李四"

    # 没有「聊天记录」头时（OCR 漏了标题）：网络结果以上按联系人区如实标，
    # 分区语义靠教给模型的常识兜底，不在代码里猜
    lines_no_record = [
        Line("文件传输助手", (134.0, 154.0, 200.0, 168.0)),
        Line("搜索网络结果", (134.0, 300.0, 210.0, 314.0)),
        Line("文件传输助手京东购物", (136.0, 316.0, 253.0, 330.0)),
    ]
    table2 = _candidate_elements(lines_no_record)
    assert [section for _eid, _line, section in table2] == ["联系人区", "网页建议区"]


def test_typing_guard_passes_when_the_chat_is_still_the_target(tmp_path) -> None:
    """守门：会话没变就放行（急停和读层都不触发多余动作）。

    像素 diff 快路已随盲打改造删除（band_ref 白付一次整窗截图，最坏 18.5s，
    33.33s 联系人轮实证）；守门只剩 OCR 路，留给树写路。"""
    world = World(current=FTS)
    driver, _, _, _ = build(world, tmp_path)
    driver._typing_guard(FTS, "你好")()
    assert world.keys == []


def test_a_foreign_draft_in_the_switched_to_chat_is_not_touched(tmp_path) -> None:
    """守门发现会话被切走时，框里不是我们打的字就不清——那是别人的草稿。"""
    world = World(current=OTHER_CHAT)
    world.input = "别人正在打的草稿"
    driver, _, _, _ = build(world, tmp_path)
    with pytest.raises(ChatChanged):
        driver._typing_guard(FTS, "你好")()
    assert world.input == "别人正在打的草稿"


def test_switch_after_return_is_not_detected_by_design(tmp_path) -> None:
    """return 之后的切走按设计不检测（12-10 zhp 定调：核对只有 return 前那两条）。
    输入框被清空＝微信回了执，直接 sent——拿 UNKNOWN 的保守换掉额外截图与误读面，
    这个取舍是拍过板的。"""
    world = World(current=FTS)
    driver, _, send_log, _ = build(world, tmp_path)
    real_post_key = driver.backend.post_key

    def post_key(pid: int, key: str, mods: tuple[str, ...] = ()) -> None:
        real_post_key(pid, key, mods)
        if key == "return":
            world.current = OTHER_CHAT

    driver.backend.post_key = post_key  # type: ignore[method-assign]
    result = driver.send_text(FTS, "发完被切走的一条")
    assert result.state == "sent"
    assert send_log._log.read()[0]["state"] == "sent"


def test_unreliable_readback_keeps_the_box(tmp_path) -> None:
    """读回读不到内容＝读不可靠（12-10 同事机实弹：读取偏下一行漏掉第一行，
    假阴性触发清框把打对的字撤了）。验证不了≠没打上：报失败但不清框，字留着；
    上层重试时发送前的无条件清框自会了结残留。"""
    from types import SimpleNamespace

    world = World(current=FTS)
    driver, _, _, _ = build(world, tmp_path)
    real_observe = driver._observe

    def blind_observe(*args, **kwargs):
        idx, state = real_observe(*args, **kwargs)
        return idx, SimpleNamespace(**{**getattr(state, "__dict__", {}), "value": None})

    driver._observe = blind_observe  # type: ignore[method-assign]
    with pytest.raises(VerificationFailed) as exc:
        driver.send_text(FTS, "你好")
    assert "读不到" in str(exc.value)
    assert (getattr(exc.value, "detail", None) or {}).get("reliable") is False
    assert world.input == "你好"  # 框没被清


def test_empty_text_and_stopped_service_are_refused(tmp_path) -> None:
    driver, _, _, _ = build(World(current=FTS), tmp_path)
    from desktop_operator.errors import OperatorError

    with pytest.raises(OperatorError):
        driver.send_text(FTS, "   ")


def test_a_collapsed_wechat_tree_is_woken_once_then_reported(tmp_path) -> None:
    """窗口在但界面树没暴露：先按标准约定唤醒一次；救不活报 ax_unavailable，如实说问题在微信那侧、重启没用。"""
    world = World(current=FTS)
    world.collapsed = True
    driver, _, _, _ = build(world, tmp_path)
    with pytest.raises(OperatorError) as exc:
        driver.sessions()
    assert exc.value.code == "ax_unavailable" and "界面树没暴露" in str(exc.value) and "告诉人" in str(exc.value)
    assert "重启微信（" not in str(exc.value)  # 实测重启、重登、重启电脑都恢复不了，不再给这个建议
    assert driver.perceiver.ax.wakes == 1
    assert not any(key == "return" for key, _ in world.keys)  # 一路上没碰过任何键


def test_wake_that_revives_the_tree_lets_the_send_proceed(tmp_path) -> None:
    """唤醒有效：设完辅助客户端标志树回来了，发送照常走完。"""
    world = World(current=FTS)
    world.collapsed = True
    world.wake_fixes = True
    driver, _, _, _ = build(world, tmp_path)
    driver._rng_factory = lambda: random.Random(7)
    result = driver.send_text(FTS, "唤醒之后照常发")
    assert result.state == "sent" and driver.perceiver.ax.wakes == 1


def test_when_keystrokes_do_not_land_it_still_sends_by_setting_the_value(tmp_path) -> None:
    """微信不认投给它的字符键：第一次读回对不上就换分段写值，一次发送里自愈。"""
    world = World(current=FTS, keystrokes_work=False)
    driver, _, _, _ = build(world, tmp_path)
    driver._rng_factory = lambda: random.Random(5)
    result = driver.send_text(FTS, "换条路也要送到")
    assert result.state == "sent" and world.input == ""
    assert "delete" not in [k for k, _ in world.keys]  # 写值的路不按删除键


def test_emergency_stop_during_typing_leaves_nothing_behind(tmp_path) -> None:
    """急停在段与段之间生效：已打的前缀被清掉，一个键都没按。"""
    import random as _random

    from desktop_operator.errors import OperatorError

    world = World(current=FTS)
    driver, _, _, _ = build(world, tmp_path)
    driver._rng_factory = lambda: _random.Random(11)
    calls = {"n": 0}
    real_check = driver.stop.check

    def check() -> None:
        calls["n"] += 1
        if calls["n"] > 1:  # 第一段落框之后就喊停
            real_check()
            raise OperatorError("急停中", code="stopped")

    driver.stop.check = check  # type: ignore[method-assign]
    with pytest.raises(OperatorError):
        driver.send_text(FTS, "打了一半被急停喊停的一段测试文字")
    assert world.input == ""  # 前缀清掉了
    assert not any(key == "return" for key, _ in world.keys)  # 没按过发送


def test_a_message_with_a_newline_is_refused_before_anything_is_typed(tmp_path) -> None:
    """逐段输入会把回车当成发送：带换行的文字直接拒收，一个字都不动。"""
    from desktop_operator.errors import OperatorError

    world = World(current=FTS)
    driver, _, _, _ = build(world, tmp_path)
    with pytest.raises(OperatorError):
        driver.send_text(FTS, "第一行\n第二行")
    assert world.input == "" and world.keys == []


# ---- 打开、读、恢复 ----------------------------------------------------------------------------


def test_open_chat_by_clicking_its_row(tmp_path) -> None:
    world = World(current=OTHER_CHAT)
    driver, _, _, _ = build(world, tmp_path)
    record = driver.open_chat(FTS)
    assert record.switched is True and record.how == "row"
    # 自动切走已删（12-09 定调）：点完前台留在微信，切回只由人显式触发
    assert world.current == FTS and world.front == WX_PID and len(world.clicks) == 1
    assert driver.open_chat(FTS).switched is False and len(world.clicks) == 1


def test_a_search_without_an_exact_match_does_not_click(tmp_path) -> None:
    world = World(current=OTHER_CHAT, visible=[OTHER_CHAT], search_results=False)
    driver, _, _, _ = build(world, tmp_path)
    with pytest.raises(SwitchFailed):
        driver.open_chat(FTS)
    assert len(world.clicks) == 1 and world.current == OTHER_CHAT and world.search == "" and world.front == WX_PID


def test_release_restores_the_chat_the_user_had_open(tmp_path) -> None:
    """发送把会话留在目标上、2 秒后只还前台；显式 release 才把会话切回去。"""
    world = World(current=OTHER_CHAT)
    driver, _, _, _ = build(world, tmp_path)
    driver.send_text(FTS, "你好", keep_open=False)
    assert world.current == FTS and world.front == OTHER_PID   # 会话留在目标，前台已还
    restored = driver.release()
    assert restored["restored"] is True and world.current == OTHER_CHAT   # 显式切回仍可用


def test_release_on_a_chat_that_was_already_open_does_nothing(tmp_path) -> None:
    """会话本来就开着：发送不动会话，2 秒后只把拿过的前台还回去。"""
    world = World(current=FTS)
    driver, _, _, _ = build(world, tmp_path)
    driver.send_text(FTS, "你好")
    assert world.current == FTS and driver.pinned_chat == FTS
    assert world.front == OTHER_PID   # 前台还给了原来的人
    assert driver.release() == {"restored": False, "reason": "这个会话本来就开着，不是我们切过去的，不用切回"}


def test_send_success_switches_back_after_two_seconds(tmp_path) -> None:
    """12-09 定调：发送成功后 2 秒把微信切到后台（前台还给原应用）；微信会话不动。"""
    world = World(current=OTHER_CHAT, visible=[OTHER_CHAT, FTS])
    driver, _, _, clock = build(world, tmp_path)
    result = driver.send_text(FTS, "你好")
    assert result.state == "sent"
    assert world.current == FTS and world.front == OTHER_PID   # 会话留在目标，前台已还
    assert clock.t - 1_000_000.0 >= 2.0   # sleep(2) 走的是注入时钟


def test_send_never_captures(tmp_path) -> None:
    world = World(current=FTS)
    driver, _, _, _ = build(world, tmp_path)
    driver.perceiver.frames.captures = 0
    assert driver.send_text(FTS, "你好").state == "sent"
    assert driver.perceiver.frames.captures == 0  # 核实靠的是文字、顺序和输入框清空，不靠像素


def test_release_leaves_the_users_own_switch_alone(tmp_path) -> None:
    world = World(current=OTHER_CHAT)
    driver, _, _, _ = build(world, tmp_path)
    driver.open_chat(FTS)
    clicks = len(world.clicks)
    world.current = "王五"
    assert driver.release()["restored"] is False
    assert world.current == "王五" and len(world.clicks) == clicks


def test_read_tail_and_its_allowlist(tmp_path) -> None:
    world = World(current=OTHER_CHAT)
    driver, _, _, _ = build(world, tmp_path)
    tail = driver.read_tail(FTS, keep_open=False)
    assert [m["text"] for m in tail["messages"]] == ["早", "晚"] and tail["switched"] is True
    assert tail["framed"] is False and all(m["role"] is None for m in tail["messages"])  # 截不到图：如实说没截到，左右不编
    assert world.current == FTS   # 读不自动切回（12-09 删光；切回只在发送成功后 2 秒或显式 release）
    with pytest.raises(NeedsConfirmation):
        driver.read_tail(HIDDEN_CHAT)
    strict, _, _, _ = build(World(current=OTHER_CHAT), tmp_path, send=SendPolicy(mode="deny"))
    with pytest.raises(NotAllowed):
        strict.read_tail(OTHER_CHAT)


def test_sessions_snapshot_counts_unread(tmp_path) -> None:
    world = World(current=OTHER_CHAT, visible=[FTS, OTHER_CHAT, HIDDEN_CHAT])
    driver, _, _, _ = build(world, tmp_path)
    snap = driver.sessions()
    assert [r["name"] for r in snap.rows] == [FTS, OTHER_CHAT, HIDDEN_CHAT]
    assert snap.current_chat == OTHER_CHAT and snap.visible == 3
    limited = driver.sessions(limit=1)
    assert len(limited.rows) == 1 and limited.visible == 3


def test_wait_chat_accepts_the_picked_full_name(tmp_path) -> None:
    """简称搜索点中的是全名行：核验认原名或选中行识别文本任一（12-09 联系人→联系人张三三实证，
    长度门 6 字 vs 3 字永远判假，白烧三轮重搜）。"""
    world = World(current="联系人张三三", visible=[FTS])
    driver, _, _, _ = build(world, tmp_path)
    assert driver._wait_chat("联系人", timeout_s=1.0, alt="联系人张三三")
    assert not driver._wait_chat("联系人", timeout_s=0.2)


def test_wait_chat_accepts_truncated_prefix_read(tmp_path) -> None:
    """标题带 OCR 截断（大视频卡让「李四」只读出「李」）：alt 认读回是全名的非空前缀。
    邻名不误放：别的会话读全名，不是目标的前缀。"""
    world = World(current="李四")
    driver, _, _, _ = build(world, tmp_path)
    assert driver._wait_chat("李四", timeout_s=1.0, alt="李四")      # 精确
    world.current = "李"
    assert driver._wait_chat("李四", timeout_s=1.0, alt="李四")      # 截断读
    world.current = "李四霄"
    assert not driver._wait_chat("李四", timeout_s=0.3, alt="李四")  # 邻名全名，不认


def test_already_open_accepts_prefix_title_when_unique(tmp_path) -> None:
    """标题带截断（李四读出「李」）+ 可见列表里没有别人也叫「李」：认「已开着」，不进搜索。"""
    from types import SimpleNamespace
    world = World(current="李四", visible=["李四", FTS])
    world.current = "李"
    driver, _, _, _ = build(world, tmp_path)
    driver._cv = lambda: SimpleNamespace(session_rows=lambda: [SimpleNamespace(name="李四"), SimpleNamespace(name=FTS)])
    record = driver.open_chat("李四")
    assert record.switched is False and record.how == "already"
    assert len(world.clicks) == 0


def test_already_open_rejects_ambiguous_prefix(tmp_path) -> None:
    """「李」也可能是别人（李五）：前缀归属有歧义就别赌，走点击/搜索把人切过去。"""
    from types import SimpleNamespace
    world = World(current="李四", visible=["李四", FTS])
    world.current = "李"
    driver, _, _, _ = build(world, tmp_path)
    driver._cv = lambda: SimpleNamespace(session_rows=lambda: [SimpleNamespace(name="李五"), SimpleNamespace(name="李四")])
    record = driver.open_chat("李四")
    assert record.switched is True and record.how == "row"
    assert world.current == "李四" and len(world.clicks) == 1


def test_already_open_full_mismatch_fails_fast(tmp_path) -> None:
    """读到的是别的完整名字：不是没读全，是真没开——不重读不空等，直接走切换。"""
    world = World(current=OTHER_CHAT, visible=[OTHER_CHAT, FTS])
    driver, _, _, _ = build(world, tmp_path)
    record = driver.open_chat(FTS)
    assert record.switched is True and record.how == "row"


def test_already_open_trusts_selection_when_title_is_unreadable(tmp_path) -> None:
    """标题带读不出（空）时，行选中态是权威判据：选中=开着，不点不搜。"""
    from types import SimpleNamespace

    world = World(current="", collapsed=True)   # 树不给会话名，走 CV 档
    driver, _, _, _ = build(world, tmp_path)
    stub = SimpleNamespace(input_state=lambda input_box=None: SimpleNamespace(chat_name=None))
    driver._cv = lambda *a, **k: stub           # _observe 每次按这个重算 _cv_mode
    driver._row_selected = lambda name: name == FTS
    record = driver.open_chat(FTS)
    assert record.how == "already" and len(world.clicks) == 0


def test_wait_chat_accepts_selected_row_when_title_lags(tmp_path) -> None:
    """点击后标题 OCR 还读不出，但目标行已经是选中态：算开成了。"""
    from types import SimpleNamespace

    world = World(current="", collapsed=True)
    driver, _, _, _ = build(world, tmp_path)
    stub = SimpleNamespace(input_state=lambda input_box=None: SimpleNamespace(chat_name=None))
    driver._cv = lambda *a, **k: stub
    driver._row_selected = lambda name: name == FTS
    assert driver._wait_chat(FTS, timeout_s=0.5)


# ---- 发文件 ---------------------------------------------------------------------------------


# ---- 发文件：剪贴板粘贴路（12-10 拍板，替掉点按钮→打开面板的长链） ------------------------------


def _script_paste(driver, *, card_lands: bool):
    """第二次 _observe（⌘V 之后那读）的 send_enabled 按 card_lands 给：AX 读不到文件卡片，
    流程认发送按钮亮不亮。第一次观察照旧走真身（要拿输入框元素）。"""
    real = driver._observe
    calls = {"n": 0}

    def scripted(*args, **kwargs):
        calls["n"] += 1
        idx, state = real(*args, **kwargs)
        if calls["n"] == 1:
            return idx, state
        from dataclasses import replace

        return idx, replace(state, send_enabled=card_lands)

    driver._observe = scripted


def test_send_file_pastes_and_verifies(tmp_path) -> None:
    """文件引用进剪贴板 → ⌘V 成卡片 → 回车发送 → 气泡认出文件名；剪贴板发完就还。"""
    world = World(current=FTS)
    driver, _, send_log, _ = build(world, tmp_path)
    doc = tmp_path / "季度报告.pdf"
    doc.write_bytes(b"%PDF-1.4 tiny")
    _script_paste(driver, card_lands=True)
    result = driver.send_file(FTS, str(doc), client_msg_id="f-1")
    assert result.state == "sent" and result.replayed is False
    assert result.steps == ["open", "front", "clear-input", "clipboard", "paste", "press-return", "verify"]
    assert world.clipboard_file is None and world.clipboard_restores == 1   # 用完即还
    assert world.clicks == []                                               # 一点都不用点
    assert ("v", ("cmd",)) in world.keys and ("return", ()) in world.keys
    entry = [r for r in send_log._log.read() if r.get("mode") == "file"][-1]
    assert entry["state"] == "sent" and entry["client_msg_id"] == "f-1"
    # 还原凭据的变更号必须是「我们自己写完之后」的（12-10 实弹：拿写之前拍的号，
    # 变更号必然对不上 → 剪贴板永远不还，用户剪贴板被文件引用占住）
    assert world.clipboard_restore_token is not None
    assert world.clipboard_restore_token[0] == world.clipboard_writes + 100  # 假后端的写后变更号


def test_send_file_same_id_never_resends(tmp_path) -> None:
    """同一个 client_msg_id 再发，直接回上一次的结果——文件重发就是重复文件。"""
    world = World(current=FTS)
    driver, _, send_log, _ = build(world, tmp_path)
    doc = tmp_path / "a.txt"
    doc.write_text("x")
    _script_paste(driver, card_lands=True)
    first = driver.send_file(FTS, str(doc), client_msg_id="same")
    second = driver.send_file(FTS, str(doc), client_msg_id="same")
    assert first.state == "sent" and second.state == "sent" and second.replayed is True
    assert world.clipboard_saves == 1   # 重放不发第二遍：剪贴板只动过一次
    assert len([r for r in send_log._log.read() if r.get("mode") == "file"]) == 1


def test_send_file_rejects_missing_and_oversized_before_touching_wechat(tmp_path) -> None:
    """文件不存在 / 超大小上限：在碰微信之前就拒，剪贴板都不许动。"""
    world = World(current=FTS)
    driver, _, _, _ = build(world, tmp_path)
    with pytest.raises(OperatorError) as exc:
        driver.send_file(FTS, str(tmp_path / "没有.pdf"))
    assert exc.value.code == "file_missing" and world.clipboard_saves == 0
    big = tmp_path / "big.bin"
    big.write_bytes(b"\0" * 4096)
    driver2, _, _, _ = build(world, tmp_path, send=SendPolicy(max_file_mb=0.001))
    with pytest.raises(OperatorError) as exc:
        driver2.send_file(FTS, str(big))
    assert exc.value.code == "file_too_large" and world.clipboard_saves == 0


def test_send_file_paste_no_effect_restores_and_reports(tmp_path) -> None:
    """⌘V 之后输入框还是空的（前台或焦点被人动了）：不按回车、报 failed、还剪贴板、还前台。"""
    world = World(current=FTS)
    driver, _, send_log, _ = build(world, tmp_path)
    doc = tmp_path / "x.txt"
    doc.write_text("x")
    _script_paste(driver, card_lands=False)   # 卡片没进去
    with pytest.raises(OperatorError) as exc:
        driver.send_file(FTS, str(doc))
    assert exc.value.code == "paste_no_effect"
    assert ("return", ()) not in world.keys    # 一记回车都不能按
    assert world.clipboard_restores == 1       # 剪贴板还了
    assert world.give_backs                    # 前台还了
    entry = [r for r in send_log._log.read() if r.get("mode") == "file"][-1]
    assert entry["state"] == "failed" and entry["reason"] == "paste_no_effect"


def test_send_file_unknown_when_bubble_never_shows(tmp_path) -> None:
    """回车后聊天区一直读不到文件名：unknown，不盲目重发。"""
    world = World(current=FTS)
    driver, _, _, _ = build(world, tmp_path)
    doc = tmp_path / "y.txt"
    doc.write_text("y")
    _script_paste(driver, card_lands=True)
    world.return_sends = False   # 这台"微信"回车不出去：卡片发了但气泡一直不出现
    result = driver.send_file(FTS, str(doc))
    assert result.state == "unknown" and "文件名" in result.reason
    assert world.clipboard_restores == 1       # unknown 也一样还剪贴板


# ---- 窗悬出屏先贴回（12-10 T5：窗悬出屏底 ~340pt，感知读得到但屏外点击落不了地）----

def test_nearest_visible_position_fully_on_screen_is_none():
    from desktop_operator.apps.wechat.driver import nearest_visible_position

    screens = [(0.0, 40.0, 1710.0, 1023.0)]
    assert nearest_visible_position((61.0, 123.0, 951.0, 948.0), screens) is None


def test_nearest_visible_position_clamps_hanging_bottom():
    from desktop_operator.apps.wechat.driver import nearest_visible_position

    # 12-10 现场：(-172,625)-(849,1450)，屏底 1023——底部悬出 340pt；x 悬进左侧屏但中心在主屏
    screens = [(-1920.0, 32.0, 0.0, 1080.0), (0.0, 40.0, 1710.0, 1023.0)]
    pos = nearest_visible_position((-172.0, 625.0, 849.0, 1450.0), screens)
    assert pos is not None
    x, y = pos
    assert y == pytest.approx(1023.0 - (1450.0 - 625.0))  # 贴屏底：ny = 屏底 - 窗高
    assert x == pytest.approx(0.0)  # 中心在主屏（cx=338）→ 贴回主屏左缘，不再跨屏


def test_nearest_visible_position_center_offscreen_picks_nearest():
    from desktop_operator.apps.wechat.driver import nearest_visible_position

    screens = [(0.0, 40.0, 1710.0, 1023.0)]
    pos = nearest_visible_position((2000.0, 100.0, 2800.0, 900.0), screens)  # 整窗在主屏右侧外
    assert pos is not None
    assert pos[0] == pytest.approx(1710.0 - 800.0)


def test_driver_repositions_before_send(tmp_path):
    from types import SimpleNamespace

    world = World(chats={FTS: [], OTHER_CHAT: []})
    driver, _, _, _ = build(world, tmp_path, granted=(FTS,))
    driver._screens_fn = lambda: [(0.0, 40.0, 1710.0, 1400.0)]  # 屏底 1400
    moved: list[tuple] = []
    driver._window_mover = lambda pos, origin, pid: moved.append((pos, origin, pid)) or True
    driver.perceiver.target = SimpleNamespace(
        pid=WX_PID, bounds=(100.0, 700.0, 1100.0, 1525.0), window_id=1)  # 底部悬出 125pt
    driver.perceiver.refresh_target = lambda: None
    note = driver._ensure_window_visible()
    assert "贴回" in note
    assert moved and moved[0][0] == (100.0, 1400.0 - 825.0)  # 贴屏底：ny = 屏底 - 窗高
    assert moved[0][1] == (100.0, 700.0)  # 原位置：挪窗按它匹配


def test_driver_skips_reposition_when_fully_visible(tmp_path):
    from types import SimpleNamespace

    world = World(chats={FTS: [], OTHER_CHAT: []})
    driver, _, _, _ = build(world, tmp_path, granted=(FTS,))
    driver._screens_fn = lambda: [(0.0, 40.0, 1710.0, 1023.0)]
    driver._window_mover = lambda pos, origin, pid: pytest.fail("不该挪")
    driver.perceiver.target = SimpleNamespace(
        pid=WX_PID, bounds=(100.0, 200.0, 1100.0, 900.0), window_id=1)
    driver.perceiver.refresh_target = lambda: None
    assert driver._ensure_window_visible() == ""


# ---- 名字比对：全匹配（12-10 王超/王雷 实弹教训，zhp 定调）------------------------------


def test_name_read_matches_is_exact(tmp_path) -> None:
    """联系人维护绝对正确的名字，比对必须全匹配：同长差一字就是另一个人
    （王超/王雷），绝不容错；读不上落搜索路，搜索路有严格核验。空格是版面噪声。"""
    world = World(current=FTS)
    driver, _, _, _ = build(world, tmp_path)
    driver._cv_mode = True  # CV 档（树收起时的比对路径）
    assert driver._name_read_matches("王雷", "王雷")
    assert not driver._name_read_matches("王超", "王雷")  # 同长差一字 = 另一个人
    assert not driver._name_read_matches("王雷啦", "王雷")  # 长度不同不混
    assert driver._name_read_matches("王 雷", "王雷")  # 空格不算字差
    driver._cv_mode = False  # 树档本来就精确
    assert driver._name_read_matches("王雷", "王雷")
    assert not driver._name_read_matches("王超", "王雷")


# ---- 剪贴板读回（12-10 zhp：OCR 把 cool 读成 CoOI，读回退役）--------------------------


def test_clipboard_draft_read_trusts_only_real_copies(tmp_path) -> None:
    """可信=变更号前进（cmd+C 真的落地）。焦点不在输入框时复制不发生，
    剪贴板里是存档旧内容——读到什么都不许信，宁报读不可靠不撤字。"""
    world = World(current=FTS)
    driver, _, _, _ = build(world, tmp_path)
    driver._sleep = lambda *_: None  # type: ignore[method-assign]
    driver.backend.post_key = lambda *a, **k: None  # type: ignore[method-assign]

    # 复制没落地：前后变更号都是 0
    driver.backend.pasteboard_save = lambda: (0, [])  # type: ignore[method-assign]
    driver.backend.clipboard_read = lambda: "cool"  # type: ignore[method-assign]
    read, trusted = driver._read_draft_via_clipboard()
    assert trusted is False

    # 复制落地：变更号 3→5，读到的内容可信
    counts = iter([3, 5])
    driver.backend.pasteboard_save = lambda: (next(counts), [])  # type: ignore[method-assign]
    read, trusted = driver._read_draft_via_clipboard()
    assert trusted is True and read == "cool"
