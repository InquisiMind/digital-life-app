"""对外的那道门：谁能做什么、输出里看得见什么、急停、入站事件怎么进来。底下是假的微信和假的机器事实。"""

from __future__ import annotations

import json
from pathlib import Path

from operator_helpers import FTS, HIDDEN_CHAT, OTHER_CHAT, OTHER_PID, World, fake_operator

from desktop_operator import appops
from desktop_operator.config import AppsPolicy, Config, EventPolicy, ForegroundPolicy, SendPolicy
from desktop_operator.service import mcp_server
from desktop_operator.service.operator import AGENT, HUMAN, TOOLS


def make(tmp_path, world=None, *, send=None, apps_policy=None, auto_release_s=120.0, running=True, watching=True, read_idle=None):
    world = world if world is not None else World(current=FTS)
    config = Config(home=Path(tmp_path), send=send or SendPolicy(), events=EventPolicy(), foreground=ForegroundPolicy(),
                    apps=apps_policy or AppsPolicy(), auto_release_s=auto_release_s)
    operator, world, clock, builds = fake_operator(config, world, running=running, watching=watching, read_idle=read_idle)
    return operator, world, clock, builds


def send(operator, chat, text="你好", **params):
    return operator.dispatch("send_message", {"chat": chat, "text": text, **params}, caller=AGENT)


def code(response) -> str:
    assert response["ok"] is False, response
    return response["error"]["code"]


# ---- 谁能做什么 ------------------------------------------------------------------------------


def test_status_reads_everything_and_touches_nothing(tmp_path) -> None:
    world = World(current=OTHER_CHAT, visible=[FTS, OTHER_CHAT])
    world.unread = {FTS: 2}
    operator, _, _, _ = make(tmp_path, world)
    status = operator.dispatch("status", caller=AGENT)["result"]
    assert status["wechat"] == {"running": True, "pid": 769, "available": True, "problem": "", "version": "4.2.0"}
    assert status["chat"]["open"].startswith("S(2#") and status["chat"]["input_empty"] is True and status["chat"]["pinned"] is None
    assert status["stopped"] is False and status["mode"] == "assist" and status["allowlist"] == [FTS]
    assert status["quota"]["used"] == {"minute": 0, "hour": 0, "day": 0} and status["quota"]["per_day"] == 200
    assert status["events"]["watching"] is True and status["events"]["latest_seq"] == 0
    assert status["foreground"]["front_app"] == "ZCode" and "user_idle" not in status["foreground"]
    assert world.keys == [] and world.clicks == [] and world.activations == 0


def test_the_agent_stays_inside_the_lists_even_when_it_passes_confirm(tmp_path) -> None:
    world = World(current=OTHER_CHAT)
    operator, _, _, _ = make(tmp_path, world)
    response = operator.dispatch("send_message", {"chat": OTHER_CHAT, "text": "在吗", "confirm": True}, caller=AGENT)
    assert code(response) == "needs_confirmation"
    assert response["error"]["detail"]["how"] == "allow" and response["error"]["detail"]["chat"].startswith("S(2#")
    assert world.keys == [] and world.chats[OTHER_CHAT] == [("left", "在吗")]
    assert code(operator.dispatch("read_chat", {"chat": OTHER_CHAT}, caller=AGENT)) == "needs_confirmation"
    for method in ("allow", "disallow", "allow_app", "stop", "resume"):
        assert code(operator.dispatch(method, {"chat": OTHER_CHAT, "app": "Music", "reason": "x"}, caller=AGENT)) == "not_allowed"


def test_a_person_nods_once_or_grants_for_good(tmp_path) -> None:
    world = World(current=OTHER_CHAT)
    operator, _, clock, _ = make(tmp_path, world)
    assert code(operator.dispatch("send_message", {"chat": OTHER_CHAT, "text": "在吗"}, caller=HUMAN)) == "needs_confirmation"
    once = operator.dispatch("send_message", {"chat": OTHER_CHAT, "text": "在吗", "confirm": True}, caller=HUMAN)
    assert once["ok"] and once["result"]["state"] == "sent"
    assert OTHER_CHAT not in operator.policy.granted  # 点头只管那一次
    clock.advance(4)
    assert code(operator.dispatch("send_message", {"chat": OTHER_CHAT, "text": "又"}, caller=HUMAN)) == "needs_confirmation"
    granted = operator.dispatch("allow", {"chat": OTHER_CHAT}, caller=HUMAN)
    assert granted["ok"] and granted["result"] == {"chat": OTHER_CHAT, "granted": True, "mode": "assist"}
    clock.advance(4)
    assert send(operator, OTHER_CHAT, "又")["result"]["state"] == "sent"
    assert [text for _, text in world.chats[OTHER_CHAT]] == ["在吗", "在吗", "又"]
    assert json.loads((tmp_path / "grants.json").read_text(encoding="utf-8")) == {"chats": [OTHER_CHAT], "apps": []}
    assert (tmp_path / "grants.json").stat().st_mode & 0o777 == 0o600


def test_grants_survive_a_restart_and_can_be_taken_back(tmp_path) -> None:
    operator, _, _, _ = make(tmp_path)
    operator.dispatch("allow", {"chat": HIDDEN_CHAT}, caller=HUMAN)
    operator.dispatch("allow", {"chat": OTHER_CHAT}, caller=HUMAN)
    again, _, _, _ = make(tmp_path)
    assert again.dispatch("status", caller=AGENT)["result"]["granted"] == [OTHER_CHAT, HIDDEN_CHAT]
    again.dispatch("disallow", {"chat": OTHER_CHAT}, caller=HUMAN)
    assert again.dispatch("status", caller=AGENT)["result"]["granted"] == [HIDDEN_CHAT]
    kept = again.dispatch("disallow", {"chat": FTS}, caller=HUMAN)["result"]
    assert kept == {"chat": FTS, "granted": False, "still_in_config_allowlist": True}


def test_allow_takes_the_masked_name_the_cli_prints(tmp_path) -> None:
    world = World(current=OTHER_CHAT, visible=[FTS, HIDDEN_CHAT])
    operator, _, _, _ = make(tmp_path, world)
    masked = operator.dispatch("sessions", caller=HUMAN)["result"]["rows"][1]["name"]
    assert masked.startswith("S(2#")
    assert operator.dispatch("allow", {"chat": masked}, caller=HUMAN)["result"]["chat"] == HIDDEN_CHAT
    assert operator.dispatch("allow", {"chat": operator.dispatch("status", caller=HUMAN)["result"]["chat"]["open"]}, caller=HUMAN)["result"]["chat"] == OTHER_CHAT
    response = operator.dispatch("allow", {"chat": "S(9#000000)"}, caller=HUMAN)
    assert code(response) == "not_found"
    assert code(operator.dispatch("allow", {"chat": ""}, caller=HUMAN)) == "bad_params"


def test_stop_freezes_every_side_effect_but_not_reads(tmp_path) -> None:
    world = World(current=FTS)
    operator, _, _, _ = make(tmp_path, world)
    assert operator.dispatch("stop", {"reason": "测试"}, caller=HUMAN)["result"] == {"stopped": True, "reason": "测试"}
    assert (tmp_path / "STOP").read_text(encoding="utf-8") == "测试"
    assert code(operator.dispatch("send_message", {"chat": FTS, "text": "你好"}, caller=HUMAN)) == "stopped"
    assert code(operator.dispatch("release", caller=HUMAN)) == "stopped"
    assert code(operator.dispatch("app_launch", {"app": "Music"}, caller=HUMAN)) == "stopped"
    status = operator.dispatch("status", caller=AGENT)["result"]
    assert status["stopped"] is True and status["stop_reason"] == "测试"
    assert operator.dispatch("sessions", caller=AGENT)["ok"] and operator.dispatch("events", caller=AGENT)["ok"]
    assert operator.dispatch("resume", caller=HUMAN)["result"] == {"stopped": False}
    assert not (tmp_path / "STOP").exists()
    assert send(operator, FTS)["result"]["state"] == "sent"


# ---- 看得见什么 ------------------------------------------------------------------------------


def test_names_and_previews_are_masked_unless_listed(tmp_path) -> None:
    world = World(current=OTHER_CHAT, visible=[FTS, OTHER_CHAT])
    world.previews = {FTS: "早", OTHER_CHAT: "在吗"}
    operator, _, _, _ = make(tmp_path, world)
    rows = operator.dispatch("sessions", caller=AGENT)["result"]
    assert rows["rows"][0] == {"name": FTS, "unread": None, "time_text": "", "muted": False, "pinned": False, "flags": [], "preview": "早"}
    other = rows["rows"][1]
    assert other["name"] == "S(2#" + other["name"][4:] and other["preview"] == "S(2#" + other["preview"][4:] and other["unread"] is None
    assert rows["current_chat"].startswith("S(2#") and rows["total_unread"] == 0 and rows["visible"] == 2
    assert operator.dispatch("sessions", {"raw": True}, caller=AGENT)["result"]["rows"][1]["name"].startswith("S(")  # 智能体带 raw 也没用
    person = operator.dispatch("sessions", {"raw": True}, caller=HUMAN)["result"]["rows"][1]
    assert person["name"] == OTHER_CHAT and person["preview"] == "在吗"
    limited = operator.dispatch("sessions", {"limit": 1}, caller=HUMAN)["result"]
    assert len(limited["rows"]) == 1 and limited["visible"] == 2


def test_reading_the_open_chat_obeys_the_lists_too(tmp_path) -> None:
    world = World(current=OTHER_CHAT, input_value="没写完的话")
    operator, _, _, _ = make(tmp_path, world)
    assert code(operator.dispatch("read_chat", caller=AGENT)) == "needs_confirmation"
    sessions = operator.dispatch("sessions", caller=HUMAN)["result"]
    assert sessions["input_empty"] is False
    world.current = FTS
    read = operator.dispatch("read_chat", caller=AGENT)["result"]
    assert read["chat"] == FTS and [m["text"] for m in read["messages"]] == ["早", "晚"] and read["switched"] is False


def test_sides_come_from_pixels_and_the_outbox_only_fills_the_gaps(tmp_path) -> None:
    """截图交给截图助手（帧源配的是 helper）。截不到图时左右留空、自己发过的按发送记录标成右侧；截到了就以像素为准。"""
    operator, world, _, _ = make(tmp_path, World(current=FTS))
    driver = operator._require()
    frames = driver.perceiver.frames
    assert frames.describe()["capture"] == "helper"
    send(operator, FTS, "我发的")
    out = operator.dispatch("read_chat", {"limit": 10}, caller=AGENT)["result"]
    assert frames.captures == 1 and out["role_source"] == "none" and "framed" not in out  # 假的帧源截不到，但确实去截了
    assert [(m["text"], m["role"], m["role_source"]) for m in out["messages"]] == [
        ("早", None, ""), ("晚", None, ""), ("我发的", "right", "outbox")]
    world.chats[FTS].append(("left", "我发的"))  # 对方原样回了一句一样的：截不到图就分不出来，也会被认成我们发的
    again = operator.dispatch("read_chat", {"limit": 1}, caller=AGENT)["result"]["messages"]
    assert again[-1]["role"] == "right" and len(again) == 1

    driver.read_tail = lambda name, **kw: {"chat": name, "switched": False, "how": "", "framed": True, "messages": [
        {"role": "left", "kind": "text", "text": "早", "role_source": "pixels", "clipped": False},
        {"role": None, "kind": "text", "text": "我发的", "role_source": "", "clipped": False}]}  # type: ignore[method-assign]
    out = operator.dispatch("read_chat", {"limit": 10}, caller=AGENT)["result"]
    assert out["role_source"] == "pixels"
    assert [(m["role"], m["role_source"]) for m in out["messages"]] == [("left", "pixels"), ("right", "outbox")]
    assert operator.dispatch("status", caller=AGENT)["result"]["capture"]["mode"] == "helper"


def test_the_resident_service_is_wired_to_capture_through_the_helper(tmp_path, monkeypatch) -> None:
    """常驻服务必须经助手截图，一次性的进程可以退回本进程直接截：装配的时候就把这一点定下来。"""
    import wechat_perception.fusion as fusion

    from desktop_operator.apps.wechat import host
    from desktop_operator.service.operator import Operator

    seen: dict = {}
    built: list = []

    class FakePerceiver:
        def __init__(self, *, target, capture, vlm=None) -> None:
            seen.update(target=target, capture=capture)

    class FakeHost(host.Host):
        def __init__(self, config, capture="helper") -> None:
            built.append(capture)
            super().__init__(config, capture)

        def facts(self) -> dict:
            return {}

    monkeypatch.setattr(fusion, "Perceiver", FakePerceiver)
    monkeypatch.setattr(host, "Host", FakeHost)
    monkeypatch.setattr(host, "wechat_pid", lambda: 769)
    monkeypatch.setattr(host, "resolve_window", lambda pid: "target")
    monkeypatch.setattr(host, "MacBackend", lambda pid, foreground=None: object())
    monkeypatch.setattr(host, "MacWrites", lambda pid: object())
    monkeypatch.setattr("desktop_operator.idle.user_idle_seconds", lambda: (0.0, 0.0))
    Operator.live(Config(home=Path(tmp_path)), watching=True)
    Operator.live(Config(home=Path(tmp_path)), watching=False, capture="auto")
    assert built == ["helper", "auto"]
    host.Host(Config(home=Path(tmp_path))).build_driver(None, None, None, None, None)
    assert seen == {"target": "target", "capture": "helper"}
    host.Host(Config(home=Path(tmp_path)), capture="auto").build_driver(None, None, None, None, None)
    assert seen["capture"] == "auto"


def test_expose_names_is_an_explicit_choice(tmp_path) -> None:
    world = World(current=OTHER_CHAT, visible=[FTS, OTHER_CHAT])
    operator, _, _, _ = make(tmp_path, world)
    operator.config = operator.config.overlay({"privacy": {"expose_names": True}})
    assert operator.dispatch("sessions", caller=AGENT)["result"]["rows"][1]["name"] == OTHER_CHAT


# ---- 发、收 ----------------------------------------------------------------------------------


def test_our_own_send_is_not_an_inbound_event(tmp_path) -> None:
    world = World(current=FTS, visible=[FTS])
    operator, _, clock, _ = make(tmp_path, world)
    assert operator.watcher.tick() == []
    result = send(operator, FTS, "自动确认", client_msg_id="abc")
    assert result["result"]["state"] == "sent" and result["result"]["chat"] == FTS and result["result"]["chars"] == 4
    world.previews[FTS] = "我: 自动确认"
    assert operator.watcher.tick() == [] and operator.watcher.stats["self_filtered"] == 1  # 气泡列表里那条是我们发的
    world.unread[FTS] = 1
    clock.advance(5)
    assert operator.watcher.tick() == [] and operator.watcher.stats["self_filtered"] == 2  # 会话行那条也是
    assert operator.dispatch("status", caller=AGENT)["result"]["quota"]["used"]["minute"] == 1


def test_an_unread_increase_becomes_an_event_and_a_long_wait_ends_on_time(tmp_path) -> None:
    world = World(current=OTHER_CHAT, visible=[FTS, OTHER_CHAT])
    world.unread = {FTS: 3, OTHER_CHAT: 5}
    operator, _, clock, _ = make(tmp_path, world)
    assert operator.watcher.tick() == []
    world.unread.update({FTS: 4, OTHER_CHAT: 6})
    world.previews[FTS] = "吃了吗"
    operator.watcher.tick()
    clock.advance(2)
    assert len(operator.watcher.tick()) == 1  # 张三那行只计数
    assert operator.watcher.stats["ignored_chats"] == 1
    got = operator.dispatch("events", {"since": 0}, caller=AGENT)["result"]
    assert [(e["kind"], e["chat"], e["unread"], e["unread_delta"], e["preview"]) for e in got["events"]] == [("preview", FTS, 4, 1, "吃了吗")]
    assert got["latest_seq"] == 1 and got["watching"] is True
    waited = operator.dispatch("events", {"since": 1, "wait_s": 2.0}, caller=AGENT)["result"]
    assert waited["events"] == [] and clock.mono >= 52
    assert operator.dispatch("events", {"since": 0, "limit": 1}, caller=AGENT)["result"]["events"][0]["seq"] == 1


def test_the_watcher_slows_down_when_nobody_is_waiting_for_events(tmp_path) -> None:
    """一次读 10~20 毫秒：没人在等事件时半秒一次是白占处理器。刚启动和有人来取事件之后保持快的。"""
    operator, _, clock, _ = make(tmp_path)
    assert operator._poll_interval() == 0.5
    clock.advance(121)
    assert operator._poll_interval() == 2.0
    assert operator.dispatch("status", caller=AGENT)["result"]["events"]["poll_interval_s"] == 2.0
    operator.dispatch("events", {"wait_s": 30.0}, caller=AGENT)
    assert operator._poll_interval() == 0.5
    clock.advance(150)  # 长等的 30 秒，加之后的两分钟
    assert operator._poll_interval() == 2.0


def test_events_collected_while_nobody_watch_are_still_readable(tmp_path) -> None:
    operator, _, _, _ = make(tmp_path, watching=False)
    operator.inbox.append(kind="message", chat=FTS, text="早")
    fresh, _, _, _ = make(tmp_path, watching=False)  # 常驻服务记下的，下一次开进程还在
    result = fresh.dispatch("events", caller=AGENT)["result"]
    assert [e["text"] for e in result["events"]] == ["早"] and result["watching"] is False


# ---- 自动切回 ------------------------------------------------------------------------------


def test_auto_release_switches_back_after_a_quiet_period(tmp_path) -> None:
    world = World(current=OTHER_CHAT)
    operator, _, clock, _ = make(tmp_path, world, auto_release_s=60)
    send(operator, FTS)
    assert world.current == FTS and operator.dispatch("status", caller=AGENT)["result"]["chat"]["pinned"] == FTS
    clock.advance(30)
    operator._auto_release()
    assert world.current == FTS
    clock.advance(31)
    operator._auto_release()
    assert world.current == OTHER_CHAT and world.front == OTHER_PID
    assert operator.dispatch("status", caller=AGENT)["result"]["chat"]["pinned"] is None
    assert any(r["action"] == "auto_release" and r["ok"] for r in operator.tracer._log.read())


def test_auto_release_waits_for_the_person_to_stop_using_the_computer_and_can_be_off(tmp_path) -> None:
    world = World(current=OTHER_CHAT)
    operator, _, clock, _ = make(tmp_path, world, auto_release_s=60, read_idle=lambda: (0.4, 99.0))
    send(operator, FTS)
    clock.advance(100)
    operator._auto_release()
    assert world.current == FTS  # 键盘还在动：不碰
    operator._read_idle = lambda: (99.0, 99.0)
    operator._auto_release()
    assert world.current == OTHER_CHAT
    off, world2, clock2, _ = make(tmp_path / "off", World(current=OTHER_CHAT), auto_release_s=0)
    send(off, FTS)
    clock2.advance(1000)
    off._auto_release()
    assert world2.current == FTS


# ---- 微信不在、读不到 ------------------------------------------------------------------------


def test_a_locked_screen_is_named_as_the_reason(tmp_path) -> None:
    world = World(current=FTS)
    operator, _, _, _ = make(tmp_path, world)
    operator._facts = lambda: {"wechat_pid": 769, "screen_locked": True}
    status = operator.dispatch("status", caller=AGENT)["result"]
    assert status["wechat"]["available"] is False and status["wechat"]["problem"] == "屏幕锁定：解锁之后才能读写微信"
    assert status["chat"] == {"open": None, "input_empty": None, "pinned": None} and status["foreground"]["screen_locked"] is True
    assert world.keys == []


def test_without_wechat_the_door_says_so_instead_of_hanging(tmp_path) -> None:
    operator, _, _, _ = make(tmp_path, running=False)
    assert code(send(operator, FTS)) == "host_unavailable"
    status = operator.dispatch("status", caller=AGENT)["result"]
    assert status["wechat"]["available"] is False and status["wechat"]["problem"] == "微信没有在运行"
    assert status["chat"] == {"open": None, "input_empty": None, "pinned": None}


def test_the_watcher_backs_off_while_wechat_is_away(tmp_path) -> None:
    operator, _, clock, builds = make(tmp_path, running=False)
    assert operator._poll() is None and len(builds) == 1
    assert operator._poll() is None and len(builds) == 1  # 五秒内不再找
    clock.advance(6)
    assert operator._poll() is None and len(builds) == 2


def test_after_repeated_read_failures_the_driver_is_rebuilt(tmp_path) -> None:
    operator, world, _, builds = make(tmp_path)
    assert operator._poll() is not None and len(builds) == 1
    original = world.tree
    world.tree = lambda: (_ for _ in ()).throw(RuntimeError("窗口没了"))  # type: ignore[method-assign]
    for _ in range(5):
        assert operator._poll() is None
    assert operator._driver is None
    world.tree = original  # type: ignore[method-assign]
    assert operator._poll() is not None and len(builds) == 2


def test_an_unexpected_exception_is_a_structured_error(tmp_path) -> None:
    operator, world, _, builds = make(tmp_path)
    world.tree = lambda: (_ for _ in ()).throw(RuntimeError("窗口没了"))  # type: ignore[method-assign]
    response = operator.dispatch("sessions", caller=AGENT)
    assert code(response) == "internal" and "RuntimeError" in response["error"]["message"] and "窗口没了" not in response["error"]["message"]
    assert operator._driver is None


def test_bad_calls_are_structured_too(tmp_path) -> None:
    operator, _, _, _ = make(tmp_path)
    assert operator.dispatch("nope", caller=AGENT)["error"]["code"] == "unknown_method"
    assert operator.dispatch("send_message", {"chat": FTS}, caller=AGENT)["error"]["code"] == "bad_params"
    assert operator.dispatch("sessions", {"limit": "abc"}, caller=AGENT)["error"]["code"] == "bad_params"
    assert operator.dispatch("sessions", {"nope": 1}, caller=AGENT)["error"]["code"] == "bad_params"
    assert operator.dispatch("ping", caller=AGENT)["result"]["pong"] is True


# ---- 别的应用 ------------------------------------------------------------------------------


class FakeApps:
    def __init__(self, monkeypatch) -> None:
        self.ref = appops.AppRef(path=Path("/Applications/Music.app"), bundle_id="com.apple.Music", executable="Music", version="1.2")
        self.launched: list[str] = []
        self.pressed: list[tuple[str, str, str]] = []
        monkeypatch.setattr(appops, "locate", lambda target: self.ref)
        monkeypatch.setattr(appops, "launch", lambda target: self.launched.append(target) or 501)
        monkeypatch.setattr(appops, "quit", lambda target: [])
        monkeypatch.setattr(appops, "press_menu", lambda target, menu, item: self.pressed.append((target, menu, item)))
        monkeypatch.setattr(appops, "menus", lambda target: {"控制": [appops.axact.MenuItem("播放", True, "Space", False), appops.axact.MenuItem("静音", False, "", True)]})
        monkeypatch.setattr(appops, "fingerprint", lambda target: appops.Fingerprint(pid=501, name="Music", nodes=303, pressable=275))


def test_apps_outside_the_list_need_a_person(tmp_path, monkeypatch) -> None:
    fake = FakeApps(monkeypatch)
    operator, _, _, _ = make(tmp_path)
    menus = operator.dispatch("app_menus", {"app": "Music"}, caller=AGENT)["result"]
    assert menus == {"控制": [{"title": "播放", "enabled": True, "shortcut": "Space", "submenu": False}, {"title": "静音", "enabled": False, "shortcut": "", "submenu": True}]}
    assert operator.dispatch("app_fingerprint", {"app": "Music"}, caller=AGENT)["result"]["pressable"] == 275
    refused = operator.dispatch("app_launch", {"app": "Music", "confirm": True}, caller=AGENT)
    assert code(refused) == "needs_confirmation" and refused["error"]["detail"] == {"app": ["Music", "com.apple.Music"], "how": "allow-app"}
    assert fake.launched == []
    assert operator.dispatch("app_launch", {"app": "Music", "confirm": True}, caller=HUMAN)["result"] == {"app": "Music", "bundle_id": "com.apple.Music", "pid": 501}
    assert operator.dispatch("allow_app", {"app": "Music"}, caller=HUMAN)["result"] == {"app": "Music", "bundle_id": "com.apple.Music", "granted": True, "menu": False}
    assert operator.dispatch("app_launch", {"app": "Music"}, caller=AGENT)["ok"] is True
    assert operator.dispatch("app_quit", {"app": "Music"}, caller=AGENT)["result"] == {"app": "Music", "bundle_id": "com.apple.Music", "quit": True, "left_pids": []}
    # 放行了启动和退出，不等于放行了按菜单项
    still = operator.dispatch("app_press_menu", {"app": "Music", "menu": "控制", "item": "播放"}, caller=AGENT)
    assert code(still) == "needs_confirmation" and still["error"]["detail"] == {"app": ["Music", "com.apple.Music"], "how": "apps.menu"}
    pressed = operator.dispatch("app_press_menu", {"app": "Music", "menu": "控制", "item": "播放", "confirm": True}, caller=HUMAN)
    assert pressed["result"]["pressed"] is True and fake.pressed == [("Music", "控制", "播放")]
    assert operator.dispatch("disallow_app", {"app": "Music"}, caller=HUMAN)["result"] == {"app": "Music", "granted": False}


def test_system_volume_dispatches_and_stays_out_of_the_emergency_stop(tmp_path, monkeypatch) -> None:
    """音量是机器层面的动静：不占微信的锁，急停也不停它。"""
    from desktop_operator.service import operator as operator_module

    seen: list[tuple[str, int | None]] = []
    fake = {"volume": 40}

    def fake_adjust(delta: int) -> dict:
        seen.append(("adjust", delta))
        fake["volume"] = max(0, min(100, fake["volume"] + delta))
        return {"volume": fake["volume"], "muted": False}

    monkeypatch.setattr(operator_module.system_audio, "read", lambda: {"volume": fake["volume"], "muted": False})
    monkeypatch.setattr(operator_module.system_audio, "adjust", fake_adjust)
    monkeypatch.setattr(operator_module.system_audio, "set_volume", lambda level: {"volume": level, "muted": False})
    monkeypatch.setattr(operator_module.system_audio, "set_muted", lambda muted: {"volume": 40, "muted": muted})
    operator, _, _, _ = make(tmp_path)
    assert operator.dispatch("system_volume", {"action": "get"}, caller=AGENT)["result"]["volume"] == 40
    assert operator.dispatch("system_volume", {"action": "up"}, caller=AGENT)["result"]["volume"] == 40 + operator_module.system_audio.STEP
    assert operator.dispatch("system_volume", {"action": "down"}, caller=AGENT)["result"]["volume"] == 40  # 加了再减，回到 40
    assert seen == [("adjust", operator_module.system_audio.STEP), ("adjust", -operator_module.system_audio.STEP)]
    assert operator.dispatch("system_volume", {"action": "set", "level": 12}, caller=AGENT)["result"]["volume"] == 12
    assert operator.dispatch("system_volume", {"action": "mute"}, caller=AGENT)["result"]["muted"] is True
    bad = operator.dispatch("system_volume", {"action": "set"}, caller=AGENT)
    assert code(bad) == "bad_params"
    bad = operator.dispatch("system_volume", {"action": "loud"}, caller=AGENT)
    assert code(bad) == "bad_params"
    # 急停开着时照样可用（side_effect=False，分发不查急停）
    operator.dispatch("stop", {"reason": "演练"}, caller=HUMAN)
    assert operator.dispatch("system_volume", {"action": "up"}, caller=AGENT)["ok"] is True


def test_menu_items_can_be_opened_up_in_the_config(tmp_path, monkeypatch) -> None:
    FakeApps(monkeypatch)
    operator, _, _, _ = make(tmp_path, apps_policy=AppsPolicy(allowlist=("com.apple.Music",), menu=True))
    assert operator.dispatch("app_press_menu", {"app": "Music", "menu": "控制", "item": "播放"}, caller=AGENT)["ok"]
    assert operator.dispatch("status", caller=AGENT)["result"]["apps"] == {"allowlist": ["com.apple.Music"], "menu": True, "granted": []}


# ---- MCP 暴露的那一组 ------------------------------------------------------------------------


def test_the_mcp_tools_are_a_subset_that_an_agent_may_call() -> None:
    for name in mcp_server.EXPOSED:
        assert name in TOOLS and not TOOLS[name].human_only, name
    assert not {"allow", "stop", "resume", "allow_app", "clear_draft"} & set(mcp_server.EXPOSED)


def test_only_a_human_may_clear_a_draft(tmp_path) -> None:
    operator, world, _, _ = make(tmp_path, world=World(current=FTS, input_value="打了一半没发的话"))
    denied = operator.dispatch("clear_draft", caller=AGENT)
    assert not denied["ok"] and denied["error"]["code"] == "not_allowed"
    assert world.input == "打了一半没发的话"  # 拒绝时草稿原样留着
    done = operator.dispatch("clear_draft", caller=HUMAN)
    assert done["ok"], done
    assert done["result"]["cleared"] is True and done["result"]["had_draft"] is True
    assert world.input == ""
