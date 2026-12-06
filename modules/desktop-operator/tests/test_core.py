"""不碰 macOS 框架的小零件：谁在前台、点击守卫、用户停手、按键、配置、名单、配额、急停、幂等、独占锁、轨迹。"""

from __future__ import annotations

import json
import os

import pytest

from desktop_operator import click, cli, config, front, idle, keys
from desktop_operator.config import AppsPolicy, Config, EventPolicy, FILE_TRANSFER, ForegroundPolicy, SendPolicy
from desktop_operator.errors import Busy, NeedsConfirmation, NotAllowed, OperatorError, QuotaExceeded, Stopped, Unsupported
from desktop_operator.safety import policy, state


class List:
    """pyobjc 给的数组不是 list：只能迭代，没有 list 的方法。"""

    def __init__(self, items=()) -> None:
        self._items = list(items)

    def __iter__(self):
        return iter(self._items)


def window(pid, layer=0, alpha=1.0, x=0.0, y=0.0, w=800.0, h=600.0, onscreen=True, title="", ident=1):
    return {"kCGWindowNumber": ident, "kCGWindowOwnerPID": pid, "kCGWindowOwnerName": f"app{pid}", "kCGWindowName": title,
            "kCGWindowLayer": layer, "kCGWindowAlpha": alpha, "kCGWindowIsOnscreen": onscreen,
            "kCGWindowBounds": {"X": x, "Y": y, "Width": w, "Height": h}}


# ---- 前台 ----------------------------------------------------------------------------------


def test_frontmost_is_the_first_ordinary_opaque_window_even_when_the_list_is_not_a_list() -> None:
    raw = List([window(1, layer=25), window(2, alpha=0.0), window(3, title="主窗口"), window(4)])
    rows = front.normalize_windows(raw)
    assert front.frontmost(rows) == front.FrontApp(3, "app3")
    assert rows[2] == {"id": 1, "pid": 3, "name": "app3", "title": "主窗口", "layer": 0, "alpha": 1.0, "onscreen": True, "bounds": (0.0, 0.0, 800.0, 600.0)}
    assert front.normalize_windows([{"kCGWindowNumber": "x"}, 7, None]) == []  # 坏行跳过
    assert front.frontmost([]) is None


def test_wait_until_gives_up() -> None:
    ticks = []
    assert front.wait_until(lambda: len(ticks) >= 3, timeout_s=1.0, interval_s=0.1, clock=lambda: 0.1 * len(ticks),
                            sleep=lambda s: ticks.append(s)) == pytest.approx(0.3)
    assert front.wait_until(lambda: False, timeout_s=0.5, interval_s=0.2, clock=lambda: 0.1 * len(ticks),
                            sleep=lambda s: ticks.append(s)) is None


# ---- 点击守卫 ------------------------------------------------------------------------------


@pytest.mark.parametrize(("front_pid", "hit_pid", "role", "roles", "reason"), [
    (5, 5, "AXTextArea", None, ""),
    (5, 5, "AXTextArea", ("AXTextArea", "AXTextField"), ""),
    (9, 5, "AXTextArea", None, "目标应用不在前台"),
    (5, 9, "AXTextArea", None, "这个位置上是别的应用"),
    (5, None, "AXTextArea", None, "这个位置上没有可点的元素"),
    (5, 5, "AXGroup", ("AXTextArea",), "这个位置上的控件类型不对（AXGroup）"),
    (5, 5, None, ("AXTextArea",), "这个位置上的控件类型不对（未知）"),
])
def test_click_guard(front_pid, hit_pid, role, roles, reason) -> None:
    assert click.guard(front_pid, 5, hit_pid, role, expect_roles=roles) == (reason == "", reason)


def test_clicker_does_not_post_when_a_guard_fails() -> None:
    posted = []
    clicker = click.Clicker(front_pid=lambda: 1, hit_test=lambda p: (2, "AXButton", "id"), post=posted.append)
    assert clicker.click((1.0, 2.0), expect_pid=2) == (False, "目标应用不在前台") and posted == []
    clicker._front_pid = lambda: 2  # type: ignore[method-assign]
    assert clicker.click((1.0, 2.0), expect_pid=2, expect_roles=("AXButton",)) == (True, "") and posted == [(1.0, 2.0)]
    assert click.centre((10.0, 20.0, 30.0, 60.0)) == (20.0, 40.0)
    from desktop_operator.errors import OperatorError

    with pytest.raises(OperatorError) as exc:  # 窗口被隐藏/最小化时读不到位置：报业务错误，不再炸成类型错误
        click.centre(None)  # type: ignore[arg-type]
    assert exc.value.code == "no_frame"


# ---- 用户停手 ------------------------------------------------------------------------------


def test_idle_needs_both_inputs_quiet_for_long_enough() -> None:
    quiet = ForegroundPolicy(idle_keyboard_s=3.0, idle_mouse_s=0.5)
    assert idle.is_idle(3.0, 0.5, quiet) and not idle.is_idle(2.9, 0.5, quiet) and not idle.is_idle(3.0, 0.4, quiet)
    assert not idle.is_idle(None, 9.0, quiet) and not idle.is_idle(9.0, None, quiet)  # 读不到按没停手处理


def test_wait_for_idle_polls_until_the_person_stops() -> None:
    reads = iter([(0.1, 0.1), (0.2, 0.1), (9.0, 9.0)])
    clock = iter([0.0, 0.2, 0.4, 0.6])
    waited = idle.wait_for_idle(lambda: next(reads), ForegroundPolicy(), timeout_s=10, interval_s=0.2,
                                clock=lambda: next(clock), sleep=lambda s: None)
    assert waited == pytest.approx(0.6, abs=0.01)
    ticks = []
    assert idle.wait_for_idle(lambda: (0.0, 0.0), ForegroundPolicy(), timeout_s=0.3, interval_s=0.2,
                              clock=lambda: 0.2 * len(ticks), sleep=ticks.append) is None and len(ticks) == 2


def test_wait_for_idle_defaults_to_the_policy_timeout() -> None:
    seen = []
    policy_ = ForegroundPolicy(idle_wait_timeout_s=0.0)  # 立刻超时
    assert idle.wait_for_idle(lambda: (0.0, 0.0), policy_, interval_s=0.0, clock=lambda: 0.0, sleep=seen.append) is None


# ---- 按键 ----------------------------------------------------------------------------------


def test_key_specs() -> None:
    assert keys.parse_key("return") == (36, 0)
    assert keys.parse_key("Cmd+Return") == (36, keys.COMMAND)
    assert keys.parse_key("ctrl+shift+left") == (123, keys.CONTROL | keys.SHIFT)
    assert keys.parse_key("alt+delete") == (51, keys.OPTION)
    with pytest.raises(Unsupported):
        keys.parse_key("hyper+x")
    with pytest.raises(Unsupported):
        keys.parse_key("cmd+")
    with pytest.raises(Unsupported):
        keys.key_flags(["win"])
    with pytest.raises(Unsupported):
        keys.keycode("f13")


def test_send_turns_framework_errors_into_reasons() -> None:
    def boom(pid, key, mods):
        raise RuntimeError("投不进去")

    with pytest.raises(OperatorError) as exc:
        keys.send(boom, 7, "return")
    assert exc.value.code == "key_error" and "投不进去" in str(exc.value)
    assert keys.send(lambda *a: None, 7, "return") is None


# ---- 配置 ----------------------------------------------------------------------------------


def test_config_overlay_ignores_unknown_keys_and_normalises_lists(tmp_path) -> None:
    base = Config(home=tmp_path)
    merged = base.overlay({"send": {"allowlist": ["甲", "乙"], "mode": "deny", "nope": 1, "per_minute": 3},
                           "apps": {"allowlist": ["网易云音乐"], "menu": True}, "auto_release_s": "30", "junk": {"x": 1}})
    assert merged.send.allowlist == ("甲", "乙") and merged.send.mode == "deny" and merged.send.per_minute == 3
    assert merged.send.per_hour == 60 and merged.events.allowlist == (FILE_TRANSFER,)
    assert merged.apps == AppsPolicy(allowlist=("网易云音乐",), menu=True) and merged.auto_release_s == 30.0
    assert base.send.allowlist == (FILE_TRANSFER,)  # 原来的没被改
    shown = merged.to_dict()
    assert shown["home"] == str(tmp_path) and shown["send"]["allowlist"] == ["甲", "乙"] and shown["apps"]["menu"] is True


def test_config_load_reads_the_file_and_survives_a_broken_one(tmp_path) -> None:
    assert Config(home=tmp_path).load().send.mode == "assist"
    (tmp_path / "config.json").write_text(json.dumps({"send": {"mode": "deny"}, "privacy": {"expose_names": True}}), encoding="utf-8")
    loaded = Config(home=tmp_path).load()
    assert loaded.send.mode == "deny" and loaded.privacy.expose_names is True and loaded.events.poll_interval_s == 0.5
    for junk in ("{不是 json", "[1, 2]"):
        (tmp_path / "config.json").write_text(junk, encoding="utf-8")
        assert Config(home=tmp_path).load().send.mode == "assist"


def test_paths_hang_off_the_home(tmp_path, monkeypatch) -> None:
    conf = Config(home=tmp_path)
    assert [conf.config_path.name, conf.stop_path.name, conf.lock_path.name, conf.inbox_path.name, conf.sends_path.name,
            conf.trace_path.name, conf.grants_path.name] == ["config.json", "STOP", "wechat.lock", "inbox.jsonl", "sends.jsonl", "trace.jsonl", "grants.json"]
    path = conf.socket_path
    assert len(os.fsencode(str(path))) < 100 and path.name == f"deskop-{os.getuid()}.sock"
    monkeypatch.setenv("TMPDIR", "/nonexistent")  # 不跟着环境变量走：宿主拉起的子进程里往往没有它
    assert config.socket_path() == path and config.user_temp_dir() == str(path.parent)
    monkeypatch.setenv("DESKOP_HOME", "/tmp/zzz-deskop")
    assert config.default_home() == config.Path("/tmp/zzz-deskop")
    assert cli._example_config()["send"]["allowlist"] == [FILE_TRANSFER]


# ---- 名单与配额 ------------------------------------------------------------------------------


def test_chat_lists() -> None:
    chats = policy.ChatPolicy(send=SendPolicy(), events=EventPolicy())
    assert chats.decide(FILE_TRANSFER) == policy.ALLOW and chats.decide_read(FILE_TRANSFER) == policy.ALLOW
    assert chats.decide("张三") == policy.CONFIRM and chats.decide("  ") == policy.DENY
    assert chats.decide_read("张三") == policy.CONFIRM and not chats.allows_events("张三")
    with pytest.raises(NeedsConfirmation):
        chats.check_send("张三")
    with pytest.raises(NeedsConfirmation):
        chats.check_read("张三")
    chats.grant("张三")
    assert chats.decide(" 张三 ") == policy.ALLOW and chats.decide_read("张三") == policy.ALLOW and not chats.allows_events("张三")
    chats.revoke("张三")
    strict = policy.ChatPolicy(send=SendPolicy(mode="deny"), events=EventPolicy())
    with pytest.raises(NotAllowed):
        strict.check_send("张三")
    with pytest.raises(NotAllowed):
        strict.check_read("张三")
    assert strict.decide_read(FILE_TRANSFER) == policy.ALLOW
    events_only = policy.ChatPolicy(send=SendPolicy(mode="deny"), events=EventPolicy(allowlist=("群",)))
    assert events_only.decide_read("群") == policy.ALLOW and events_only.decide("群") == policy.DENY


def test_app_lists() -> None:
    apps = policy.AppPolicy(apps=AppsPolicy(allowlist=("网易云音乐", "com.apple.Music"), menu=False))
    assert apps.decide(("Music", "com.apple.Music")) == policy.ALLOW
    assert apps.decide(("Music", "com.apple.Music"), menu=True) == policy.CONFIRM  # 按菜单项另有一把锁
    with pytest.raises(NeedsConfirmation) as locked:
        apps.check(("Music", "com.apple.Music"), menu=True, action="在")
    assert locked.value.detail == {"app": ["Music", "com.apple.Music"], "how": "apps.menu"}
    with pytest.raises(NeedsConfirmation) as outside:
        apps.check(("Finder", "com.apple.finder"), action="启动")
    assert outside.value.detail == {"app": ["Finder", "com.apple.finder"], "how": "allow-app"} and "deskop allow-app" in str(outside.value)
    apps.granted.add("com.apple.finder")  # 放行时记的是应用名，这里按 bundle id 也要对得上
    assert apps.decide(("", "com.apple.finder")) == policy.ALLOW and apps.decide(("", None), menu=True) == policy.CONFIRM
    assert policy.AppPolicy(apps=AppsPolicy(menu=True)).decide(("X",), menu=True) == policy.CONFIRM


def test_quota_windows() -> None:
    now = [1000.0]
    quota = policy.Quota(SendPolicy(per_chat_min_interval_s=3, per_minute=2, per_hour=3, per_day=4), clock=lambda: now[0])
    quota.acquire("甲")
    with pytest.raises(QuotaExceeded) as too_soon:
        quota.check("甲")
    assert too_soon.value.detail == {"window": "per_chat", "retry_after_s": 3.0}
    quota.check("乙")  # 别的会话不受同一个间隔限制
    now[0] += 3
    quota.acquire("乙")
    with pytest.raises(QuotaExceeded) as too_many:
        quota.check("甲")
    assert too_many.value.detail == {"window": "minute", "limit": 2, "used": 2}
    assert quota.snapshot() == {"minute": 2, "hour": 2, "day": 2}
    now[0] += 61
    quota.acquire("甲")
    now[0] += 3550
    assert quota.snapshot() == {"hour": 1, "day": 3, "minute": 0}  # 一小时的窗口刚滑过前两条
    now[0] += 3600 * 24
    assert quota.snapshot() == {"minute": 0, "hour": 0, "day": 0}


def test_masks_keep_length_and_a_short_hash_only() -> None:
    assert policy.mask("张三").startswith("S(2#") and len(policy.mask("张三")) == 11
    assert policy.mask("") == "" and policy.mask(None) == ""
    assert policy.mask("张三") == policy.mask("张三") and policy.mask("张三") != policy.mask("李四")
    assert policy.text_hash("早") == policy.text_hash("早") and len(policy.text_hash("早")) == 12


# ---- 状态文件 ------------------------------------------------------------------------------


def test_stop_token(tmp_path) -> None:
    stop = state.StopToken(tmp_path / "STOP")
    stop.check()
    stop.request("去吃饭了")
    with pytest.raises(Stopped) as exc:
        stop.check()
    assert "去吃饭了" in str(exc.value) and exc.value.detail == {"reason": "去吃饭了"}
    stop.clear()
    stop.check()
    stop.request()
    assert stop.reason() == "" and stop.requested()
    stop.clear()
    stop.clear()  # 重复清不报错


def test_send_log_drives_idempotency_and_quota_restore(tmp_path) -> None:
    now = [500.0]
    log = state.SendLog(tmp_path / "sends.jsonl", clock=lambda: now[0])
    first = log.record(chat="张三", state="sent", client_msg_id="a1", text="在吗", seconds=1.5, mode="silent")
    assert first["chat"] == policy.mask("张三") and first["text_hash"] == policy.text_hash("在吗") and first["chars"] == 2
    assert "在吗" not in json.dumps(first, ensure_ascii=False)  # 正文只留哈希；会话原名留着，重启后按会话恢复配额要用
    assert log.lookup("a1")["state"] == "sent" and log.lookup(None) is None
    now[0] += 10
    log.record(chat="张三", state="failed", client_msg_id="a2", text="又")
    log.record(chat="李四", state="unknown", client_msg_id="a3", text="三")
    again = state.SendLog(tmp_path / "sends.jsonl")
    assert again.lookup("a2")["state"] == "failed" and again.sent() == [again.lookup("a1")] and again.sent(since=505) == []
    stamps, last = again.stamps()  # 只有真正发出去的算进配额
    assert stamps == [500.0] and last == {"张三": 500.0}
    quota = policy.Quota(SendPolicy(), clock=lambda: now[0])
    quota.restore(stamps, last)
    assert quota.snapshot()["day"] == 1


def test_jsonl_log_skips_broken_lines(tmp_path) -> None:
    log = state.JsonlLog(tmp_path / "x.jsonl")
    log.append({"a": 1})
    log.path.write_text(log.path.read_text() + "{坏了\n\n[1]\n{\"b\": 2}\n", encoding="utf-8")
    assert log.read() == [{"a": 1}, {"b": 2}]


def test_exclusive_lock_is_one_process_at_a_time_and_names_the_holder(tmp_path) -> None:
    lock = state.ExclusiveLock(tmp_path / "wechat.lock")
    assert lock.held is False and lock.acquire() < 0.05 and lock.held is True
    assert lock.acquire(wait_s=0.0) < 0.05  # 自己再拿一次是空操作
    other = state.ExclusiveLock(tmp_path / "wechat.lock")
    with pytest.raises(Busy) as busy:
        other.acquire(wait_s=0.1, sleep=lambda s: None)
    assert busy.value.detail == {"lock": str(tmp_path / "wechat.lock")} and "另一个进程正占着" in str(busy.value)
    lock.release()
    assert lock.held is False
    with other.holding():
        assert other.held is True
    assert other.held is False and other.release() is None


def test_tracer_masks_text_unless_asked(tmp_path) -> None:
    quiet = state.Tracer(tmp_path / "trace.jsonl", clock=lambda: 1.0)
    row = quiet.log("wechat.send", ok=True, seconds=0.5, code="sent", chat="张三", chars=2, why="x")
    assert row == {"ts": 1.0, "action": "wechat.send", "ok": True, "seconds": 0.5, "code": "sent", "chat": policy.mask("张三"), "chars": 2,
                   "why": policy.mask("x")}
    loud = state.Tracer(tmp_path / "trace2.jsonl", include_text=True, clock=lambda: 1.0)
    assert loud.log("x", chat="张三")["chat"] == "张三"


def test_errors_carry_a_stable_code() -> None:
    assert Stopped("停").to_dict() == {"ok": False, "code": "stopped", "error": "停"}
    assert NotAllowed("不", code="x", detail={"a": 1}).to_dict() == {"ok": False, "code": "x", "error": "不", "detail": {"a": 1}}
    assert OperatorError("默认").code == "error"


