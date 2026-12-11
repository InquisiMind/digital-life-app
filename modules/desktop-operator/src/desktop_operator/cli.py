"""deskop：命令行。人在键盘上敲，所以身份是 human。

常驻服务在跑时它是个客户端；没在跑时它自己临时顶上（做完这一条命令就退出）。
带 --agent 可以按智能体的身份调一遍，看看它会看到什么。
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
from pathlib import Path
from typing import Any

from desktop_operator import __version__
from desktop_operator.config import Config, default_home
from desktop_operator.errors import Busy, OperatorError
from desktop_operator.service import ipc, launch
from desktop_operator.service.operator import AGENT, HUMAN, TOOLS, Operator

EXIT_OK, EXIT_FAILED, EXIT_UNAVAILABLE = 0, 1, 2
EXIT_RESTART = 3
KEEPER_POLL_S = 1.0


def make_operator(config: Config) -> Operator:
    """真机上的装配。测试里换掉这一个函数，整套命令行就能在没有 macOS 框架的机器上跑。

    一次性的命令截图用 auto：编不出截图助手就本进程直接截，做完就退，不碍事。常驻服务走 Operator.live 自己的 helper。
    """
    return Operator.live(config, capture="auto")


class Remote:
    """常驻服务在跑：转给它。"""

    def __init__(self, path: Path) -> None:
        self.path = path

    def call(self, method: str, params: dict[str, Any] | None = None, *, caller: str = HUMAN) -> dict[str, Any]:
        try:
            return ipc.call(self.path, method, dict(params or {}), caller=caller, timeout_s=ipc.DEFAULT_TIMEOUT_S + 125.0)
        except (OSError, ValueError) as exc:
            raise OperatorError(f"连不上常驻服务（它可能刚退出）：{exc}", code="service_unavailable") from exc


class Local:
    """没在跑：这一条命令自己做，期间占着独占锁。"""

    def __init__(self, operator: Operator) -> None:
        self.operator = operator

    def call(self, method: str, params: dict[str, Any] | None = None, *, caller: str = HUMAN) -> dict[str, Any]:
        return self.operator.dispatch(method, params, caller=caller)


# ---- 命令 ----------------------------------------------------------------------------------


def cmd_status(args, channel) -> dict:
    return channel.call("status", caller=args.caller)


def cmd_ping(args, channel) -> dict:
    return channel.call("ping", caller=args.caller)


def cmd_sessions(args, channel) -> dict:
    return channel.call("sessions", {"limit": args.limit, "raw": bool(args.raw)}, caller=args.caller)


def cmd_read(args, channel) -> dict:
    return channel.call("read_chat", {"chat": args.chat, "limit": args.limit}, caller=args.caller)


def cmd_send(args, channel) -> dict:
    remote = isinstance(channel, Remote)
    return channel.call("send_message", {"chat": args.chat, "text": args.text, "client_msg_id": args.id,
                                         "keep_open": (not args.release) if remote else bool(args.keep_open),
                                         "confirm": bool(args.yes)}, caller=args.caller)


def cmd_send_file(args, channel) -> dict:
    return channel.call("send_file", {"chat": args.chat, "path": args.path, "client_msg_id": args.id,
                                      "confirm": bool(args.yes)}, caller=args.caller)


def cmd_release(args, channel) -> dict:
    return channel.call("release", caller=args.caller)


def cmd_scene(args, channel) -> dict:
    return channel.call("scene", {"raw": bool(args.raw)}, caller=args.caller)


def cmd_click(args, channel) -> dict:
    return channel.call("click", {"spec": args.spec}, caller=args.caller)


def cmd_type(args, channel) -> dict:
    return channel.call("type", {"text": args.text}, caller=args.caller)


def cmd_key(args, channel) -> dict:
    return channel.call("key", {"spec": args.spec}, caller=args.caller)


def cmd_scroll(args, channel) -> dict:
    return channel.call("scroll", {"clicks": args.clicks, "at": args.at}, caller=args.caller)


def cmd_events(args, channel) -> dict:
    return channel.call("events", {"since": args.since, "wait_s": args.wait, "limit": args.limit}, caller=args.caller)


def cmd_monitor(args, channel) -> dict:
    what = args.monitor_command
    if what == "on":
        kind = "webhook" if getattr(args, "webhook", "") else "engine"
        url = getattr(args, "webhook", "") or args.gateway
        return channel.call("monitor_on", {"kind": kind, "url": url, "token": args.token,
                                          "secret": getattr(args, "secret", "")}, caller=args.caller)
    if what == "off":
        return channel.call("monitor_off", {}, caller=args.caller)
    return channel.call("status", caller=args.caller)


def cmd_allow(args, channel) -> dict:
    return channel.call("allow", {"chat": args.chat}, caller=args.caller)


def cmd_disallow(args, channel) -> dict:
    return channel.call("disallow", {"chat": args.chat}, caller=args.caller)


def cmd_stop(args, channel) -> dict:
    return channel.call("stop", {"reason": " ".join(args.reason)}, caller=args.caller)


def cmd_resume(args, channel) -> dict:
    return channel.call("resume", caller=args.caller)


def cmd_bind(args, channel) -> dict:
    return channel.call("bind", {"action": args.bind_command or "list", "chat": args.chat, "agent": args.to,
                                 "session": args.session, "mode": args.mode, "ref": args.ref}, caller=args.caller)


def cmd_agents(args, channel) -> dict:
    return channel.call("agents", {"action": args.agents_command or "list", "agent": args.name, "chats": args.chats,
                                   "mode": args.mode, "per_minute": args.per_minute, "per_day": args.per_day,
                                   "enabled": args.enabled}, caller=args.caller)


def cmd_queue(args, channel) -> dict:
    return channel.call("queue", {"limit": args.limit}, caller=args.caller)


def cmd_audit(args, channel) -> dict:
    return channel.call("audit", {"trace_id": args.trace, "msg_id": args.msg_id, "since": args.since,
                                  "limit": args.limit}, caller=args.caller)


def cmd_send_result(args, channel) -> dict:
    return channel.call("send_result", {"msg_id": args.msg_id, "wait_s": args.wait}, caller=args.caller)


def cmd_tools(args, channel) -> dict:
    return {"ok": True, "result": {"tools": {name: {"description": tool.description, "params": tool.params, "human_only": tool.human_only}
                                             for name, tool in TOOLS.items()}}}


def cmd_config(args, channel) -> dict:
    config = args.config
    what = args.config_command or "show"
    if what == "path":
        return {"ok": True, "result": {"path": str(config.config_path)}}
    if what == "init":
        path = config.config_path
        if path.exists():
            return {"ok": True, "result": {"path": str(path), "written": False}}
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(_example_config(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return {"ok": True, "result": {"path": str(path), "written": True}}
    return {"ok": True, "result": {"effective": config.to_dict(), "path": str(config.config_path)}}


def cmd_serve(args, config) -> int:
    """当常驻服务。带着订阅方启动（托管凭据，或人开过的 webhook/引擎）就监控；没带就是待命，工具照常。"""
    logging_config()
    from desktop_operator.events.engine import from_env as engine_from_env
    from desktop_operator.events.engine import load_sink

    sink = engine_from_env() or load_sink(config.home)  # 人自己开过监控的（gateway.json）：重启后接着监控
    while True:
        operator = Operator.live(config)
        try:
            operator.lock.acquire()
        except Busy as exc:
            if sink is None or getattr(sink, "origin", "") != "env":
                print(str(exc), file=sys.stderr)
                return EXIT_UNAVAILABLE
            outcome = _stand_in(operator, config, sink)
            operator.close()
            if outcome != "takeover":
                return outcome
            continue  # 待命服务退出了：自己顶上，当引擎监督的那个常驻服务
        try:
            return _run_service(operator, config, sink)
        finally:
            operator.close()


def _run_service(operator, config, sink) -> int:
    """占着锁、开着本地接口，一直应答到被停。"""
    managed = sink is not None and getattr(sink, "origin", "") == "env"
    server = ipc.Server(operator, config.socket_path, shutdown_code=EXIT_RESTART if managed else EXIT_OK)
    try:
        server.open()
    except OperatorError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_UNAVAILABLE
    started = operator.start(sink=sink)

    def bye(*_: Any) -> None:
        server.close()  # 收到停止信号 = 引擎要我们停：退出码 0，引擎不重拉

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, bye)
    print(f"deskop {__version__} 在跑：pid {os.getpid()}，状态目录 {config.home}。"
          + ("监控中：事件名单里的会话来了消息就推给订阅方。" if started["monitoring"] else "待命：不盯微信消息，工具照常能用。")
          + "停掉：deskop stop-service", file=sys.stderr, flush=True)
    try:
        server.serve_forever()
    finally:
        operator.close()
        server.close()
    return server.exit_code


def _stand_in(operator, config, sink) -> int | str:
    """托管方要我们当常驻服务，但已经有一个待命服务在跑（被工具调用拉起来的）。

    不抢它的锁：把"开始监控"连同凭据交给它，自己守在旁边。它退出了，自己顶上（返回 "takeover"）。
    收到停止信号（引擎停了、开关关了）：先把监控从它那里收回来，再退出。
    """
    handed = _hand_over(config, sink)
    print("已有待命服务在跑：监控已交给它，本进程守在旁边；它退出后由本进程接上。", file=sys.stderr, flush=True)
    stopping = threading.Event()

    def bye(*_: Any) -> None:
        stopping.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, bye)
    while not stopping.wait(KEEPER_POLL_S):
        if ipc.is_running(config.socket_path, timeout_s=2.0):
            handed = handed or _hand_over(config, sink)  # 上一次没交成，它还在：再交一次
            continue
        try:
            operator.lock.acquire()
        except Busy:
            continue  # 别的进程抢先了一步（多半又是一个被工具调用拉起来的待命服务）：下一轮把监控交给它
        operator.lock.release()
        return "takeover"
    try:
        ipc.call(config.socket_path, "monitor_off", {"origin": "handover"}, caller=HUMAN, timeout_s=5.0)
    except (OSError, ValueError):
        pass  # 它已经不在了
    return EXIT_OK


def _hand_over(config, sink) -> bool:
    """把监控连同凭据交给在跑的那个服务，交成了返回真。它本身就是托管启动的时候不用交，等它退出就是。"""
    payload = {"kind": getattr(sink, "kind", "engine"), "url": sink.url, "origin": "handover",
               "token": getattr(sink, "token", ""), "secret": getattr(sink, "secret", "")}
    try:
        response = ipc.call(config.socket_path, "monitor_on", payload, caller=HUMAN, timeout_s=15.0)
    except (OSError, ValueError) as exc:
        response = {"ok": False, "error": {"message": str(exc)}}
    error = response.get("error") or {}
    if response.get("ok") or error.get("code") == "already_managed":
        return True
    print(f"监控交不给在跑的服务：{error.get('message', '它没应答')}", file=sys.stderr, flush=True)
    return False


def cmd_start(args, config) -> int:
    if ipc.is_running(config.socket_path):
        print("常驻服务已经在跑。")
        return EXIT_OK
    if args.foreground:
        return cmd_serve(args, config)
    if launch.ensure_running(config):  # 不在跑就拉起来并等它应答（别自己再拉一个：会撞独占锁）
        print(f"常驻服务已启动（日志：{Path(config.home) / 'service.log'}）。")
        return EXIT_OK
    print(f"常驻服务没能起来。看日志：{Path(config.home) / 'service.log'}", file=sys.stderr)
    return EXIT_UNAVAILABLE


def cmd_stop_service(args, config) -> int:
    managed = False
    try:  # 引擎托管的服务停不掉，只能请它重启：先把话说在前面
        monitor = (ipc.call(config.socket_path, "status", timeout_s=5.0).get("result") or {}).get("monitor") or {}
        managed = monitor.get("origin") in ("env", "handover")
    except (OSError, ValueError):
        pass
    if launch.stop_background(config):
        print("已请常驻服务退出。" + ("它由引擎托管着，引擎会把它重新拉起来；要它停，在模块中心关掉开关。" if managed else ""))
        return EXIT_OK
    print("常驻服务没停下来。", file=sys.stderr)
    return EXIT_UNAVAILABLE


def cmd_mcp(args, config) -> int:
    from desktop_operator.service.mcp_server import main as mcp_main

    return mcp_main()


def logging_config() -> None:
    import logging

    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(levelname)s %(name)s %(message)s")


def _example_config() -> dict:
    return {
        "_说明": "键和字段名一一对应；没写的用默认值。改完要重启常驻服务才生效：deskop stop-service（引擎托管的，引擎会把它重新拉起来）",
        "_监控": "监听微信消息并推给订阅方是选接的另一回事，不在这里配：deskop monitor on --webhook URL（或对接引擎），人开的重启后还在",
        "send": {"allowlist": ["文件传输助手"], "mode": "assist", "per_minute": 10, "per_hour": 60, "per_day": 200},
        "events": {"allowlist": ["文件传输助手"], "poll_interval_s": 0.5, "debounce_s": 1.5},
        "foreground": {"allowed": True, "idle_keyboard_s": 1.2, "idle_mouse_s": 0.5},
        "privacy": {"expose_names": False, "trace_text": False},
    }


# ---- 输出 ----------------------------------------------------------------------------------


def emit(args, response: dict) -> int:
    if not response.get("ok"):
        error = response.get("error") or {}
        text = f"✗ {error.get('code', 'error')}：{error.get('message', '')}"
        detail = error.get("detail") or {}
        if detail.get("window") == "per_chat":
            text += f"（{detail['retry_after_s']:g} 秒后可以再发）"
        if args.json:
            print(json.dumps(response, ensure_ascii=False, indent=2))
        else:
            print(text, file=sys.stderr)
        return EXIT_FAILED
    result = response.get("result")
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return EXIT_OK
    print(render(args.command, args, result))
    return EXIT_OK


def render(command: str, args, r: dict) -> str:
    if command == "status":
        return _status(r)
    if command == "sessions":
        return _sessions(r)
    if command == "read":
        return _read(r)
    if command == "send":
        return _send(r)
    if command == "tools":
        return "\n".join(f"{name:<18} {tool['description']}" for name, tool in r["tools"].items())
    if command == "release":
        return "已切回用户原来开着的会话。" if r.get("restored") else f"不用切回：{r.get('reason')}"
    if command == "stop":
        return f"已急停（{r['reason'] or '没写原因'}）：所有会动应用的操作都被拒绝，只读的照常。解除：deskop resume"
    if command == "resume":
        return "已解除急停。"
    if command == "allow":
        return f"已放行「{r['chat']}」：现在智能体也可以给它发消息、读它，重启后仍然有效。收回：deskop disallow {r['chat']}"
    if command == "disallow":
        return f"已收回「{r['chat']}」的放行。" + ("它还在配置的发送名单里，所以照样可以发。" if r.get("still_in_config_allowlist") else "")
    if command == "monitor":
        return _monitor(args.monitor_command, r)
    if command == "bind":
        return _bind(args.bind_command, r)
    if command == "agents":
        return _agents(args.agents_command, r)
    if command == "queue":
        return _queue(r)
    if command == "result":
        return _result(r)
    if command == "audit":
        return _audit(r)
    return json.dumps(r, ensure_ascii=False, indent=2)


def _bind(action: str | None, r: dict) -> str:
    if action == "add" and r.get("binding"):
        item = r["binding"]
        return (f"已绑定：{item['chat']} → {item['agent']}" + (f"（session {item['session']}）" if item["session"] else "")
                + f"，编号 {item['id']}。这个会话的消息会投给它；删：deskop bind rm {item['id']}")
    if action == "rm":
        names = "、".join(item["chat"] for item in r.get("removed") or [])
        return f"已删绑定：{names or '（无）'}"
    rows = r.get("bindings") or []
    if not rows:
        return "还没有绑定：事件按老样子广播给所有订阅的实例。"
    return "\n".join(f"{item['id']:<10} {item['chat']} → {item['agent']}"
                     + (f"（session {item['session']}）" if item["session"] else "")
                     + (f" [默认 {item['mode']}]" if item["mode"] else "") for item in rows)


def _agents(action: str | None, r: dict) -> str:
    if action in ("add", "rotate") and r.get("agent"):
        item = r["agent"]
        scope = "、".join(item.get("chats") or []) or "（只能发全局名单里的）"
        return (f"agent {item['id']}：默认 {item['mode']}，可发：{scope}\n钥匙（只显示这一次，收好）：{r['key']}")
    if action == "rm":
        return f"已删 agent：{(r.get('removed') or {}).get('id', '')}"
    if action == "set" and r.get("agent"):
        item = r["agent"]
        return (f"已更新 {item['id']}：默认 {item['mode']}，可发：{'、'.join(item.get('chats') or []) or '（全局名单）'}，"
                f"{'启用' if item.get('enabled') else '停用'}")
    rows = r.get("agents") or []
    if not rows:
        return "还没有 agent：不带 agent 调发送口就是同步直发（老行为）。"
    return "\n".join(f"{item['id']:<16} {item['mode']:<5} {'启用' if item.get('enabled') else '停用'}  "
                     f"可发：{'、'.join(item.get('chats') or []) or '（全局名单）'}" for item in rows)


def _queue(r: dict) -> str:
    stats = r.get("stats") or {}
    lines = [f"队列：{r.get('pending', 0)} 条在等；累计收下 {stats.get('submitted', 0)}，发出 {stats.get('sent', 0)}，"
             f"没发出 {stats.get('failed', 0)}，结果不明 {stats.get('unknown', 0)}"]
    for item in r.get("recent") or []:
        lines.append(f"{item['msg_id']:<14} {item['state']:<8} {item.get('agent') or '-':<12} {item['chat']}  "
                     f"{item.get('chars', 0)} 字" + (f"  {item.get('reason')}" if item.get("reason") else ""))
    return "\n".join(lines)


def _result(r: dict) -> str:
    return (f"{r['msg_id']}：{r['state']}" + ("（还在队列里）" if r.get("pending") else "")
            + f"，{r.get('agent') or '无 agent'} → {r.get('chat')}，{r.get('chars', 0)} 字"
            + (f"，{r['seconds']}s" if r.get("seconds") else "")
            + (f"\n{r.get('reason')}" if r.get("reason") else ""))


def _audit(r: dict) -> str:
    rows = r.get("records") or []
    if not rows:
        return "没有记录。"
    return "\n".join(f"#{item.get('seq')} {item.get('action')} {item.get('msg_id') or item.get('trace_id') or '-'} "
                     f"{item.get('agent') or '-'} {item.get('chat') or '-'} {item.get('state') or ''}".rstrip() for item in rows)


def _dur(seconds: float) -> str:
    seconds = float(seconds)
    if seconds < 120:
        return f"{seconds:.0f} 秒"
    if seconds < 7200:
        return f"{seconds / 60:.0f} 分钟"
    return f"{seconds / 3600:.1f} 小时"


def _status(r: dict) -> str:
    wechat, chat, quota, front = r["wechat"], r["chat"], r["quota"], r["foreground"]
    events = r.get("events") or {}
    granted = r["granted"] or ["（无）"]
    lines = [
        f"服务：deskop {r['version']}，pid {r['pid']}，已运行 {_dur(r['uptime_s'])}；状态目录 {r['home']}",
        f"微信：{'在跑' if wechat['running'] else '没在跑'}（pid {wechat.get('pid')}，版本 {wechat.get('version') or '未知'}）"
        + ("" if wechat["available"] else f" —— {wechat['problem'] or '界面读不到'}"),
        f"当前打开：{chat.get('open') or '（没有）'}；输入框{'为空' if chat.get('input_empty') else '有内容'}"
        + ("；这是我们切过去的" if chat.get("pinned") else ""),
        f"急停：{'是（' + r['stop_reason'] + '）' if r['stopped'] else '否'}；模式：{r['mode']}；切换后要人 deskop release 才切回",
        f"发送名单：{'、'.join(r['allowlist']) or '（无）'}；已放行：{'、'.join(granted)}；事件名单：{'、'.join(r.get('events_allowlist') or []) or '（无）'}",
        f"配额（已用/上限）：每分钟 {quota['used']['minute']}/{quota['per_minute']}，每小时 {quota['used']['hour']}/{quota['per_hour']}，"
        f"每天 {quota['used']['day']}/{quota['per_day']}；同一会话间隔 {quota['per_chat_min_interval_s']:g} 秒",
        f"机器：前台 {front.get('front_app') or '未知'}；用户{'停手' if front.get('user_idle') else '在用'}；屏幕{'锁定' if front.get('screen_locked') else '未锁'}；"
        f"辅助功能权限{'有' if front.get('ax_trusted') else '没有'}；录屏权限{'有' if front.get('capture_allowed') else '没有'}",
        f"截图：{_capture_line(r.get('capture') or {})}",
    ]
    if events:
        watcher = events.get("watcher") or {}
        lines.append(
            f"事件：最新序号 {events.get('latest_seq')}；监听{'中' if events.get('watching') else '没开'}"
            + (f"（现在每 {events['poll_interval_s']:g} 秒读一次，" if events.get("watching") else "（")
            + f"已出 {watcher.get('emitted', 0)} 条，读失败 {watcher.get('errors', 0)} 次）"
        )
        lines.append(_monitor_line(r))
    return "\n".join(lines)


def _monitor_line(r: dict) -> str:
    """监控那一行：开没开、谁开的、推到哪儿、推了多少。"""
    m = r.get("monitor") or {}
    if not m.get("watching"):
        return "监控：没开（不盯微信消息）" + (f" —— {m['note']}" if m.get("note") else "")
    who = {"env": "引擎托管", "handover": "引擎托管，交给了这个待命服务", "manual": "人在命令行里开的"}.get(m.get("origin"), "不知道谁开的")
    p = m.get("pusher") or {}
    return (f"监控：开着（{who}），推给 {m['gateway']}；已推 {p.get('pushed', 0)} 条，没推出去 {p.get('failed', 0)} 次，"
            f"没人收 {p.get('dropped', 0)} 条，太旧跳过 {p.get('skipped', 0)} 条")


def _monitor(what: str, r: dict) -> str:
    if what == "on":
        return f"监控已开：盯「{'」「'.join(r['chats'])}」这些事件名单里的会话，来了消息就推给订阅方（{r.get('kind', 'engine')}，{r['gateway']}）。"
    if what == "off":
        return "监控已停：不盯微信消息了，服务接着待命。" if r.get("changed") else f"监控本来就没开。{r.get('note', '')}".rstrip()
    return _monitor_line(r)


def _capture_line(capture: dict) -> str:
    """这一个是怎么截图的。常驻服务必须经助手：本进程直接截图会卡到同一个解释器的别的进程。"""
    if capture.get("mode") == "in-process":
        return "本进程直接调系统接口" + ("（没编出截图助手，退而求其次；常驻时不该这样）" if capture.get("capture") == "auto" else "")
    if capture.get("helper_built"):
        return f"经截图助手（{capture.get('helper')}）"
    return f"经截图助手（还没编出来，第一次截图时编：{capture.get('helper')}；要系统的命令行工具）"


def _sessions(r: dict) -> str:
    lines = [f"可见 {r['visible']} 个会话，未读合计 {r['total_unread']}；当前打开：{r.get('current_chat') or '（没有）'}"
             + ("" if r.get("input_empty") else "（输入框里有内容）")]
    for row in r["rows"]:
        marks = (" 免打扰" if row.get("muted") else "") + (" 置顶" if row.get("pinned") else "")
        unread = row.get("unread") or 0
        if not unread and "unread-dot" in (row.get("flags") or []):
            unread = "•"
        lines.append(f"  {unread:>3}  {row['time_text'] or '':<6} {row['name']}{marks}  {row['preview']}")
    return "\n".join(lines)


def _read(r: dict) -> str:
    lines = [f"{r['chat']}（{'刚切过去' if r.get('switched') else '本来就开着'}）："]
    for m in r["messages"]:
        kind = m.get("kind")
        if kind == "time":
            lines.append(f"      —— {m.get('text')} ——")
            continue
        who = {"left": "对方", "right": "我  ", None: "？  "}.get(m.get("role"), m.get("role"))
        what = {"text": m.get("text") or "（空）", "media": "［图片、语音或文件］"}.get(kind, m.get("text") or kind)
        lines.append(f"  {who}：{what}{' …（被挡住一部分）' if m.get('clipped') else ''}")
    if len(lines) == 1:
        lines.append("  （没有可见的消息）")
    if r.get("role_source") == "none":
        lines.append("（？ 表示左右不知道：这一回没截到图——没有录屏权限，或者截图助手编不出来（deskop status 里看“截图”那一行）。只认得出我们自己发过的。）")
    return "\n".join(lines)


def _send(r: dict) -> str:
    head = {"sent": "✓ 已发出并核实", "failed": "✗ 没发出去", "unknown": "? 结果不明"}.get(r["state"], r["state"])
    timeline = r.get("steps") or []
    if timeline and isinstance(timeline[0], dict):
        step_text = " → ".join(f"{s['step']}@{s['at']}(+{s['elapsed_s']}s)" for s in timeline)
    else:
        step_text = " → ".join(r["steps"])
    text = f"{head}：{r['chat']}，{r['chars']} 字，{r['seconds']} 秒，步骤 {step_text}"
    if r.get("replayed"):
        text += f"（{r['reason']}）"
    elif r.get("reason"):
        text += f"。{r['reason']}"
    if r["state"] == "unknown":
        text += "。先 deskop read 看一眼，不要直接重发"
    return text


# ---- 解析 ----------------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="deskop", description="操作这台 Mac 上的微信。默认只对「文件传输助手」动手。")
    parser.add_argument("--json", action="store_true", help="按 JSON 输出")
    parser.add_argument("--raw", action="store_true", help="会话名和预览不给掩码")
    parser.add_argument("--home", help="状态目录（默认 ~/Library/Application Support/desktop-operator）")
    parser.add_argument("--standalone", action="store_true", help="不走常驻服务，这一条命令自己做（做完就退出；常驻服务在跑时要先停掉它）")
    parser.add_argument("--agent", action="store_true", help="按智能体的身份调用，看看它会看到什么")
    parser.set_defaults(caller=HUMAN)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="现状").set_defaults(func=cmd_status)
    sub.add_parser("ping", help="服务在不在").set_defaults(func=cmd_ping)
    p = sub.add_parser("sessions", help="会话列表")
    p.add_argument("--limit", type=int)
    p.set_defaults(func=cmd_sessions)
    p = sub.add_parser("read", help="读一个会话的末尾（省略会话名就是当前打开的）")
    p.add_argument("chat", nargs="?")
    p.add_argument("--limit", type=int, default=10)
    p.set_defaults(func=cmd_read)
    p = sub.add_parser("send", help="发一条文字")
    p.add_argument("chat")
    p.add_argument("text")
    p.add_argument("--id", dest="id", help="去重编号：同一个编号只发一次")
    p.add_argument("--yes", action="store_true", help="名单外的会话，这一次我点头")
    p.add_argument("--release", action="store_true", help="发完立刻切回原来的会话")
    p.add_argument("--keep-open", action="store_true", help="不常驻时也让会话开着")
    p.set_defaults(func=cmd_send)
    p = sub.add_parser("send-file", help="发一个本地文件（图片也走这里）")
    p.add_argument("chat")
    p.add_argument("path", help="文件的绝对路径")
    p.add_argument("--id", dest="id", help="去重编号：同一个编号只发一次")
    p.add_argument("--yes", action="store_true", help="名单外的会话，这一次我点头")
    p.set_defaults(func=cmd_send_file)
    p = sub.add_parser("events", help="取入站事件（要监控开着才有）")
    p.add_argument("--since", type=int, default=0, help="只要素号大于它的")
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--wait", type=float, default=0.0, help="最长等几秒（长等）")
    p.set_defaults(func=cmd_events)
    p = sub.add_parser("monitor", help="监听微信消息并推给订阅方（选接：不接监控，工具照常能用）")
    p.set_defaults(func=cmd_monitor, gateway="", token="")
    inner = p.add_subparsers(dest="monitor_command", required=True)
    q = inner.add_parser("on", help="开始监控：给一个收事件的地址（--webhook），或对接引擎（--gateway，省略 --token 就向引擎登记）")
    q.add_argument("--webhook", default="", help="订阅方的收事件地址：事件以 JSON POST 过去（只带元数据），配 --secret 走 Bearer 鉴权")
    q.add_argument("--secret", default="", help="webhook 的鉴权串（Authorization: Bearer <secret>）")
    q.add_argument("--gateway", default="", help="对接引擎时的地址（默认 http://127.0.0.1:8642，或环境变量 DL_GATEWAY_URL）")
    q.add_argument("--token", default="", help="引擎给的令牌；省略就向引擎换")
    inner.add_parser("off", help="停止监控，服务接着待命")
    inner.add_parser("status", help="看监控现状")
    sub.add_parser("release", help="切回用户原来开着的会话").set_defaults(func=cmd_release)
    p = sub.add_parser("result", help="查一条排队消息的现状（msg_id 从 send 的排队回执里拿）")
    p.add_argument("msg_id")
    p.add_argument("--wait", type=float, default=0.0, help="最长等几秒到终态（0 到 120）")
    p.set_defaults(func=cmd_send_result)
    p = sub.add_parser("queue", help="发送队列现状")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=cmd_queue)
    p = sub.add_parser("audit", help="审计：按链路编号或 msg_id 拉整条链")
    p.add_argument("--trace", default="", help="链路编号 trace_id")
    p.add_argument("--msg-id", dest="msg_id", default="", help="排队消息的编号")
    p.add_argument("--since", type=int, default=0)
    p.add_argument("--limit", type=int, default=100)
    p.set_defaults(func=cmd_audit)
    p = sub.add_parser("bind", help="订阅绑定：哪个会话的消息投给哪个 agent 的哪个 session（只有人）")
    inner = p.add_subparsers(dest="bind_command")
    q = inner.add_parser("add", help="加一条绑定")
    q.add_argument("chat", help="会话名（全匹配）")
    q.add_argument("--to", required=True, help="agent id")
    q.add_argument("--session", default="", help="session id（投递时会带上）")
    q.add_argument("--mode", default="", choices=("", "sync", "async"), help="这个会话投过来后走同步还是异步发送")
    q = inner.add_parser("rm", help="删绑定：给绑定编号，或给会话名删它的全部绑定")
    q.add_argument("ref", help="绑定编号，或会话名")
    inner.add_parser("list", help="列出全部绑定")
    p.set_defaults(func=cmd_bind, chat="", ref="", session="", to="", mode="")
    p = sub.add_parser("agents", help="发消息的 agent 名单和钥匙（只有人）")
    inner = p.add_subparsers(dest="agents_command")
    q = inner.add_parser("add", help="加一个 agent；key 只显示这一次")
    q.add_argument("name", help="agent id：字母数字和 . _ : -")
    q.add_argument("--chats", nargs="*", default=None, help="允许发的会话（空=只能发全局名单里的）")
    q.add_argument("--mode", default="async", choices=("sync", "async"), help="默认同步还是异步")
    q.add_argument("--per-minute", dest="per_minute", type=int, default=None)
    q.add_argument("--per-day", dest="per_day", type=int, default=None)
    q = inner.add_parser("rotate", help="换一把钥匙（旧的立刻失效）")
    q.add_argument("name")
    q = inner.add_parser("rm", help="删一个 agent")
    q.add_argument("name")
    q = inner.add_parser("set", help="改 agent 的配置")
    q.add_argument("name")
    q.add_argument("--chats", nargs="*", default=None)
    q.add_argument("--mode", default="", choices=("", "sync", "async"))
    q.add_argument("--per-minute", dest="per_minute", type=int, default=None)
    q.add_argument("--per-day", dest="per_day", type=int, default=None)
    q.add_argument("--enable", dest="enabled", action="store_true", default=None)
    q.add_argument("--disable", dest="enabled", action="store_false")
    inner.add_parser("list", help="列出全部 agent")
    p.set_defaults(func=cmd_agents, name="", chats=None, mode="", per_minute=None, per_day=None, enabled=None)
    p = sub.add_parser("scene", help="把前台应用拍成场景包（0–200 标尺的图 + 元素清单；通用兜底）")
    p.add_argument("--raw", action="store_true", help="元素文字给原文（默认掩码）")
    p.set_defaults(func=cmd_scene)
    p = sub.add_parser("click", help="按场景包点一下：e12 或 62·88（0–200 坐标）")
    p.add_argument("spec", help="e12 或 62·88")
    p.set_defaults(func=cmd_click)
    p = sub.add_parser("type", help="往前台应用的输入焦点打字")
    p.add_argument("text")
    p.set_defaults(func=cmd_type)
    p = sub.add_parser("key", help="给前台应用按一个键：return / escape / cmd+a")
    p.add_argument("spec", help="键名，可带修饰键")
    p.set_defaults(func=cmd_key)
    p = sub.add_parser("scroll", help="在前台窗口滚轮滚动（正数向下）")
    p.add_argument("clicks", type=int, nargs="?", default=3)
    p.add_argument("--at", default=None, help="滚动位置 x·y（0–200）；省略滚窗口中部")
    p.set_defaults(func=cmd_scroll)
    sub.add_parser("allow", help="放行一个名单外的会话").add_argument("chat")
    sub.choices["allow"].set_defaults(func=cmd_allow)
    sub.add_parser("disallow", help="收回放行").add_argument("chat")
    sub.choices["disallow"].set_defaults(func=cmd_disallow)
    p = sub.add_parser("stop", help="急停")
    p.add_argument("reason", nargs="*")
    p.set_defaults(func=cmd_stop)
    sub.add_parser("resume", help="解除急停").set_defaults(func=cmd_resume)

    sub.add_parser("serve", help="在前台当常驻服务（一般用 start）").set_defaults(func=None)
    p = sub.add_parser("start", help="把常驻服务拉到后台")
    p.add_argument("--foreground", action="store_true", help="不进后台，就在这个终端里跑")
    p.set_defaults(func=None)
    sub.add_parser("stop-service", help="停掉常驻服务").set_defaults(func=None)
    sub.add_parser("mcp", help="当 MCP 服务（stdio），给宿主接").set_defaults(func=None)
    sub.add_parser("tools", help="列出所有操作").set_defaults(func=cmd_tools)
    p = sub.add_parser("config", help="看配置 / 生成一份")
    p.add_argument("config_command", nargs="?", choices=("show", "init", "path"))
    p.set_defaults(func=cmd_config)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    config = Config(home=Path(args.home).expanduser() if args.home else default_home()).load()
    args.caller = AGENT if args.agent else HUMAN
    args.config = config
    if args.command in ("serve", "start"):
        return cmd_serve(args, config) if args.command == "serve" else cmd_start(args, config)
    if args.command == "stop-service":
        return cmd_stop_service(args, config)
    if args.command == "mcp":
        return cmd_mcp(args, config)
    if args.command == "monitor" and args.monitor_command == "on" and not args.standalone and not ipc.is_running(config.socket_path):
        if not launch.ensure_running(config):  # 监控是常驻服务做的事：它不在就先把它拉起来
            print(f"常驻服务起不来。看日志：{Path(config.home) / 'service.log'}", file=sys.stderr)
            return EXIT_UNAVAILABLE
    operator = None
    try:
        # 客户端/本地分岔前多探几轮：服务忙时（一次发送占着队列）一次握手常探不中，
        # 探不中就抢锁会报「另一个进程正占着」，把明明活着的服务晾在一边
        if not args.standalone and ipc.is_running(config.socket_path, retries=4, retry_gap_s=1.0):
            channel: Remote | Local = Remote(config.socket_path)
        else:
            operator = make_operator(config)
            operator.lock.acquire()
            channel = Local(operator)
    except OperatorError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_UNAVAILABLE
    try:
        response = args.func(args, channel)
    except OperatorError as exc:
        response = {"ok": False, "error": {"code": exc.code, "message": str(exc)}}
    finally:
        if operator is not None:
            operator.close()
    return emit(args, response)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
