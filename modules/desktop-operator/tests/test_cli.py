"""命令行：没在跑常驻服务时自己顶上；在跑时当客户端。真的解析、真的输出，底下是假的微信。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from operator_helpers import FTS, HIDDEN_CHAT, OTHER_CHAT, OTHER_PID, World, fake_operator

from desktop_operator import appops, cli
from desktop_operator.config import Config
from desktop_operator.service.operator import AGENT, HUMAN


@pytest.fixture
def rig(tmp_path, monkeypatch, capsys):
    """让命令行用假的微信；状态目录用 pytest 的临时目录。run(*参数) 返回 (退出码, 标准输出, 标准错误)。"""
    world = World(current=OTHER_CHAT, visible=[FTS, OTHER_CHAT, HIDDEN_CHAT])
    made: list = []
    def fake_make(config, watching=False):
        operator = fake_operator(config, world, watching=watching)[0]
        made.append(operator)
        return operator

    monkeypatch.setattr(cli, "make_operator", fake_make)
    monkeypatch.setattr(cli.ipc, "is_running", lambda path, **_: False)

    def run(*argv: str) -> tuple[int, str, str]:
        capsys.readouterr()
        code = cli.main(["--home", str(tmp_path), *argv])
        out = capsys.readouterr()
        return code, out.out, out.err

    yield run, world, tmp_path, made


def test_status_in_words_and_in_json(rig) -> None:
    run, world, _, made = rig
    code, out, err = run("status")
    assert code == 0 and err == ""
    assert "微信：在跑（pid 769，版本 4.2.0）" in out
    assert "当前打开：S(2#" in out and "急停：否" in out and "发送名单：文件传输助手" in out
    assert "监听没开" in out and "监控：没开（不盯微信消息）" in out and "辅助功能权限没有" in out  # 假的机器事实里没报这两项
    assert "截图：经截图助手（/Users/someone/Library/Caches/wechat-perception/capture-0123456789ab）" in out
    assert cli._capture_line({"capture": "helper", "mode": "helper", "helper": "/x/capture-abc", "helper_built": False}).startswith("经截图助手（还没编出来")
    assert cli._capture_line({"capture": "auto", "mode": "in-process"}) == "本进程直接调系统接口（没编出截图助手，退而求其次；常驻时不该这样）"
    assert made[0].lock.held is False  # 做完就把独占锁放了
    code, out, _ = run("--json", "status")
    assert code == 0 and json.loads(out)["wechat"]["version"] == "4.2.0"
    assert world.keys == [] and world.clicks == []


def test_sessions_are_masked_until_a_person_asks_for_raw(rig) -> None:
    run, world, _, _ = rig
    world.previews = {OTHER_CHAT: "在吗"}
    code, out, _ = run("sessions")
    lines = out.splitlines()
    assert code == 0 and lines[0] == "可见 3 个会话，未读合计 0；当前打开：S(2#" + lines[0].split("S(2#", 1)[1]
    assert "文件传输助手" in lines[1] and "S(2#" in lines[2]
    assert "在吗" not in out and "张三" not in out and "李四" not in out
    code, out, _ = run("--raw", "sessions")
    assert "张三  在吗" in out and "李四" in out
    code, out, _ = run("--agent", "--raw", "sessions")
    assert "张三" not in out  # 按智能体的身份：raw 不起作用


def test_send_and_the_answers(rig) -> None:
    run, world, _, _ = rig
    code, out, err = run("send", FTS, "你好", "--release")
    assert code == 0 and err == ""
    assert out.startswith("✓ 已发出并核实：文件传输助手，2 字，")
    # 步骤带墙钟时间戳和累计耗时（卡在哪一步账上直接看），顺序不变
    assert "步骤 open@" in out and "clear-input" in out and "verify" in out
    assert out.index("open@") < out.index("clear-input") < out.index("verify")
    assert world.current == FTS and world.front == OTHER_PID  # 切回=还前台，会话留在目标
    code, out, err = run("--agent", "send", OTHER_CHAT, "在吗")
    assert code == 1 and out == "" and err.strip().startswith("✗ needs_confirmation：")
    assert world.chats[OTHER_CHAT] == [("left", "在吗")]
    code, out, err = run("--agent", "allow", OTHER_CHAT)
    assert code == 1 and out == "" and err.strip().startswith("✗ not_allowed：这个操作只有人能做")
    code, out, _ = run("allow", OTHER_CHAT)
    assert code == 0 and out.strip() == f"已放行「{OTHER_CHAT}」：现在智能体也可以给它发消息、读它，重启后仍然有效。收回：deskop disallow {OTHER_CHAT}"
    code, out, _ = run("--agent", "send", OTHER_CHAT, "在的", "--id", "m1")
    assert code == 0 and out.startswith("✓ 已发出并核实")
    assert world.chats[OTHER_CHAT] == [("left", "在吗"), ("right", "在的")]


def test_send_answers_that_are_not_successes(rig) -> None:
    run, world, _, _ = rig
    world.return_sends = False
    code, out, _ = run("send", FTS, "发不出去", "--release")
    assert code == 0 and out.startswith("✗ 没发出去：文件传输助手") and "没有清空" in out
    world.return_sends = True
    world.send_now = lambda: setattr(world, "input", "")  # type: ignore[method-assign]
    code, out, _ = run("--json", "send", FTS, "会消失的消息", "--release")
    assert code == 0 and json.loads(out)["state"] == "unknown"
    assert cli.render("send", None, json.loads(out)).endswith("先 deskop read 看一眼，不要直接重发")


def test_read_and_events(rig) -> None:
    run, world, tmp_path, _ = rig
    code, out, _ = run("read", FTS, "--limit", "2")
    hint = "（？ 表示左右不知道：这一回没截到图——没有录屏权限，或者截图助手编不出来（deskop status 里看“截图”那一行）。只认得出我们自己发过的。）\n"
    assert code == 0 and out == f"{FTS}（刚切过去）：\n  ？  ：早\n  ？  ：晚\n" + hint  # 假的帧源截不到图：左右留空，末尾明说原因
    drawn = cli.render("read", None, {"chat": FTS, "switched": False, "messages": [
        {"role": None, "kind": "time", "text": "12:00"}, {"role": "right", "kind": "text", "text": "早"},
        {"role": "left", "kind": "text", "text": "晚"}, {"role": "left", "kind": "media", "text": ""}]})
    assert drawn == f"{FTS}（本来就开着）：\n      —— 12:00 ——\n  我  ：早\n  对方：晚\n  对方：［图片、语音或文件］"
    blind = cli.render("read", None, {"chat": FTS, "switched": False, "role_source": "none", "messages": [{"role": None, "kind": "text", "text": "早"}]})
    assert blind.splitlines()[-1].startswith("（？ 表示左右不知道：这一回没截到图")  # 没截到图时明说，不再让人去停服务
    code, out, _ = run("events")
    assert code == 0 and "没在监控" in out
    operator, _, _, _ = fake_operator(Config(home=tmp_path))
    operator.inbox.append(kind="preview", chat=FTS, unread_delta=2, sender="早", text="吃了吗", preview="早: 吃了吗")
    operator.inbox.append(kind="message", chat=FTS, text="在吗")
    code, out, _ = run("events")
    assert "[1] preview  文件传输助手 未读 0(+2) 早: 吃了吗" in out and "[2] message  文件传输助手 在吗" in out
    code, out, _ = run("--json", "events", "--since", "1")
    assert [e["seq"] for e in json.loads(out)["events"]] == [2]


def test_stop_resume_and_release(rig) -> None:
    run, _, _, _ = rig
    assert run("stop", "看看")[0] == 0
    code, _, err = run("send", FTS, "你好")
    assert code == 1 and "stopped" in err
    assert run("release")[0] == 1
    assert run("resume")[0] == 0
    assert run("send", FTS, "你好", "--release")[0] == 0
    code, out, _ = run("release")
    assert code == 0 and out.startswith("不用切回：")
    assert run("stop", "看看")[1].startswith("已急停（看看）") and run("resume")[1].strip() == "已解除急停。"


def test_quota_message_says_when_to_try_again(rig) -> None:
    run, world, _, _ = rig
    world.current = FTS
    assert run("send", FTS, "一")[0] == 0
    code, _, err = run("send", FTS, "二")
    assert code == 1 and "quota_exceeded" in err and "秒后可以再发" in err


def test_config_path_init_show(rig) -> None:
    run, _, tmp_path, _ = rig
    code, out, _ = run("config", "path")
    assert code == 0 and json.loads(out) == {"path": str(tmp_path / "config.json")}
    code, out, _ = run("config", "init")
    assert code == 0 and json.loads(out)["written"] is True
    assert json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))["send"]["allowlist"] == [FTS]
    assert json.loads(run("config", "init")[1])["written"] is False  # 有了就不动
    effective = json.loads(run("--json", "config")[1])["effective"]
    assert effective["send"]["allowlist"] == [FTS] and effective["auto_release_s"] == 120 and effective["apps"] == {"allowlist": [], "menu": False}


def test_tools_lists_everything(rig) -> None:
    run, _, _, _ = rig
    code, out, _ = run("tools")
    assert code == 0 and "send_message" in out and "allow_app" in out and "（只有人）" in out


def test_apps_commands(rig, monkeypatch) -> None:
    run, _, _, _ = rig
    ref = appops.AppRef(path=Path("/Applications/Music.app"), bundle_id="com.apple.Music", executable="Music", version="1.2")
    monkeypatch.setattr(appops, "locate", lambda target: ref)
    monkeypatch.setattr(appops, "launch", lambda target: 501)
    monkeypatch.setattr(appops, "menus", lambda target: {"控制": [appops.axact.MenuItem("播放", True, "Space", False), appops.axact.MenuItem("静音", False, "", True)]})
    monkeypatch.setattr(appops, "fingerprint", lambda target: appops.Fingerprint(pid=501, name="Music", nodes=303, pressable=275))
    assert "Music（pid 501）：303 个元素，275 个能按" in run("apps", "fingerprint", "Music")[1]
    assert "控制：播放[Space]  静音（灰） ▸" in run("apps", "menus", "Music")[1]
    code, _, err = run("--agent", "apps", "launch", "Music")
    assert code == 1 and "needs_confirmation" in err and "deskop allow-app" in err
    code, out, _ = run("apps", "launch", "Music", "--yes")
    assert code == 0 and json.loads(out) == {"app": "Music", "bundle_id": "com.apple.Music", "pid": 501}
    assert "已放行应用「Music」（com.apple.Music）" in run("allow-app", "Music")[1]
    assert run("--agent", "apps", "launch", "Music")[0] == 0


def test_parser_shapes() -> None:
    args = cli.build_parser().parse_args(["send", FTS, "你好", "--id", "x1", "--release"])
    assert (args.chat, args.text, args.id, args.release, args.yes) == (FTS, "你好", "x1", True, False)
    args = cli.build_parser().parse_args(["apps", "press-menu", "Music", "控制", "播放", "--yes"])
    assert (args.command, args.apps_command, args.app, args.menu, args.item, args.yes) == ("apps", "press-menu", "Music", "控制", "播放", True)
    args = cli.build_parser().parse_args(["stop", "先", "停一下"])
    assert args.reason == ["先", "停一下"]
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["send", FTS])  # 少了正文
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["apps"])


def test_with_the_service_running_the_cli_is_just_a_client(tmp_path, monkeypatch, capsys) -> None:
    asked: list = []
    monkeypatch.setattr(cli.ipc, "is_running", lambda path, **_: True)
    status = fake_operator(Config(home=tmp_path))[0].dispatch("status", caller=HUMAN)["result"]

    def fake_call(path, method, params=None, *, caller=HUMAN, timeout_s=0.0):
        asked.append((method, params, caller))
        if method == "status":
            return {"ok": True, "result": status}
        return {"ok": True, "result": {"state": "sent", "chat": params["chat"], "chars": 2, "seconds": 1.5,
                                        "steps": ["open", "write", "return", "verify"], "reason": "", "replayed": False}}

    monkeypatch.setattr(cli.ipc, "call", fake_call)
    monkeypatch.setattr(cli, "make_operator", lambda *a, **k: pytest.fail("服务在跑时不该自己装配"))
    assert cli.main(["--home", str(tmp_path), "send", FTS, "你好"]) == 0
    assert asked[-1] == ("send_message", {"chat": FTS, "text": "你好", "client_msg_id": None, "keep_open": True, "confirm": False}, HUMAN)
    assert cli.main(["--home", str(tmp_path), "send", OTHER_CHAT, "你好", "--release", "--yes"]) == 0
    assert asked[-1][1]["keep_open"] is False and asked[-1][1]["confirm"] is True
    assert cli.main(["--home", str(tmp_path), "--agent", "status"]) == 0 and asked[-1] == ("status", {}, AGENT)
    out = capsys.readouterr().out
    assert "✓ 已发出并核实：文件传输助手" in out and "监听没开" in out  # 服务报什么就显示什么（假的状态里监听没开）
    monkeypatch.setattr(cli.ipc, "call", lambda *a, **k: {"ok": False, "error": {"code": "busy", "message": "你正在用电脑"}})
    assert cli.main(["--home", str(tmp_path), "send", FTS, "你好"]) == 1
    assert "busy" in capsys.readouterr().err


def test_when_something_else_holds_the_lock_the_cli_says_so(tmp_path, monkeypatch, capsys) -> None:
    import fcntl

    other = tmp_path / "wechat.lock"
    holder = open(other, "a+")  # noqa: SIM115
    fcntl.flock(holder, fcntl.LOCK_EX)
    try:
        monkeypatch.setattr(cli.ipc, "is_running", lambda path, **_: False)  # 这台机器上可能真有常驻服务在跑
        monkeypatch.setattr(cli, "make_operator", lambda config, watching=False: fake_operator(config)[0])
        assert cli.main(["--home", str(tmp_path), "sessions"]) == 2
    finally:
        holder.close()
    assert "另一个进程正占着" in capsys.readouterr().err
