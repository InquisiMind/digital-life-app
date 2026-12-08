"""对外只有一个门：dispatch()。命令行、本地接口、MCP 都走这里。

每个操作进来先过三道：谁能调（人，还是智能体）、急停令牌在不在、名单里有没有它；过了才交给流程。
输出里的会话名和内容默认只对名单里的会话给原文，别的一律掩码。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from desktop_operator import __version__, appops, system_audio
from desktop_operator.apps.wechat.driver import SENT, UNKNOWN, WeChatDriver
from desktop_operator.config import Config
from desktop_operator.errors import NotAllowed, OperatorError
from desktop_operator.events.gateway import (DEFAULT_GATEWAY, EVENT_TYPE, ORIGINS, Gateway, GatewayError, clear_gateway,
                                             normalize_url, push_event, register, save_gateway)
from desktop_operator.events.inbox import Inbox
from desktop_operator.events.pusher import EventPusher
from desktop_operator.events.watcher import Poll, SessionWatcher
from desktop_operator.idle import is_idle
from desktop_operator.safety.policy import ALLOW, AppPolicy, ChatPolicy, Quota, mask, text_hash
from desktop_operator.safety.state import ExclusiveLock, SendLog, StopToken, Tracer

logger = logging.getLogger(__name__)


def _int(value: Any, default: int | None = None) -> int | None:
    """命令行给的是字符串，MCP 给的是数：都收。"""
    if value is None or value == "":
        return default
    return int(value)


def _float(value: Any, default: float = 0.0) -> float:
    if value is None or value == "":
        return default
    return float(value)


VERSION = __version__
HUMAN = "human"
"""命令行里敲命令的人。名单外的会话，他带 confirm 才能动；放行（allow）也只有他能做。"""

AGENT = "agent"
"""智能体（经 MCP）。只能在名单里动，名单外一律返回"要人放行"，confirm 参数对它不起作用。"""

AUTO_RELEASE_RETRY_S = 30.0
PROBE_BACKOFF_S = 5.0
QUIET_POLL_S = 2.0
"""没人在等事件时，监听放慢到两秒一次（一次读 10~20 毫秒；半秒一次白占三四个百分点的处理器）。"""
ACTIVE_AFTER_EVENTS_S = 120.0
"""有人来取过事件之后，保持半秒一次这么久。"""
MAINTENANCE_S = 2.0
"""后台维护多久看一眼：我们切过去的会话到时间了没有、监控是不是被引擎拒收了。"""
WECHAT_METHODS = frozenset({"sessions", "read_chat", "send_message", "release", "allow", "disallow"})
UNLOCKED = frozenset({"events", "monitor_on", "monitor_off", "system_volume"})
"""不碰微信的操作不用占微信的锁（监听不会因此停摆）。"""
"""这几个不走大锁：events 长等，监控开关要停线程，都不能被一次正在进行的发送堵住。"""
STANDBY_NOTE = "待命：不盯微信消息，只应付认读和操作。要监听：deskop monitor on，或者在引擎的模块中心打开开关。"


@dataclass(frozen=True)
class Tool:
    description: str
    params: dict[str, str]
    side_effect: bool = False
    human_only: bool = False
    required: tuple[str, ...] = ()


TOOLS: dict[str, Tool] = {
    "status": Tool("机器、微信、名单、配额、监听现状。什么都不会动。", {}),
    "sessions": Tool("微信可见的会话行：名字、未读、时间。名单外的会话名字和预览是掩码。",
                     {"limit": "最多几行", "raw": "只有人带它才有用：名单外的名字和预览也给原文"}),
    "read_chat": Tool("读一个会话末尾的消息（会先打开它，于是它的未读被清掉）。chat 省略时读当前打开的那个。"
                      "左右按截图判：left 对方、right 自己；截不到图时（role_source 为 none）只有我们自己发过的标成 right，其余是 null。",
                      {"chat": "会话名", "limit": "几条，默认 10"}, required=()),
    "send_message": Tool("往一个会话发一条文字。结果三态：sent 发出并核实；failed 确定没发出去，可以重试；"
                         "unknown 做了动作但核实不了，先 read_chat 看一眼，不要直接重发。"
                         "同一个 client_msg_id 只发一次。切换会话要等用户停手，微信会到前台一两秒。",
                         {"chat": "会话名", "text": "消息全文", "client_msg_id": "调用方生成的去重编号",
                          "keep_open": "发完是否让这个会话开着（默认 true；之后由 auto_release 切回）", "confirm": "只有人（命令行）带它才有用"}),
    "events": Tool("取入站事件：kind=preview 是某个会话来了新消息（带发送者和开头一段），kind=message 是当前打开的会话里的新消息（带全文）。"
                   "只对事件名单里的会话生成。wait_s 是长等：这秒数内没有新事件才空手返回。",
                   {"since": "只要素号大于它的", "limit": "最多几条", "wait_s": "最长等几秒，0 到 120"}),
    "release": Tool("把我们切过去的会话切回用户原来开着的那个（要等用户停手）。", {}, side_effect=True),
        "debug_red": Tool("（只有人）诊断：看一个布局区域里红色连通块在哪，排角标探针用的。", {"region": "布局区域名；省略=整窗"}, human_only=True),
"clear_draft": Tool("（只有人）清空当前输入框里的草稿。框里可能是没发出去的话，智能体不能清；只清现在开着的会话的输入框，不切会话。",
                        {}, human_only=True, side_effect=True),
    "debug_ocr": Tool("（只有人）诊断：截一帧，读一个布局区域的原始识别行（每行的文字、位置比例）。排 CV 版式用的，只读，不进事件。",
                      {"region": "布局区域名（list/search/chat/title/input…）；省略=整窗",
                       "box": "窗口比例框 [x, y, w, h]，排没进档的区域用"}, human_only=True),
    "debug_frame": Tool("（只有人）诊断：服务自己这一帧的缩放、每行未读探针计数和整帧 JPEG（base64），排「服务看到的画面和我看到的不一样」用的。",
                        {}, human_only=True),
    "allow": Tool("（只有人）放行一个名单外的会话，记在状态目录里，重启后还在。", {"chat": "会话名，或它的掩码 S(长度#哈希)"}, human_only=True),
    "disallow": Tool("（只有人）收回放行。", {"chat": "会话名"}, human_only=True),
    "allow_app": Tool("（只有人）放行一个微信之外的应用：可以启动、退出。", {"app": "应用名或 bundle id"}, human_only=True),
    "disallow_app": Tool("（只有人）收回对应用的放行。", {"app": "应用名或 bundle id"}, human_only=True),
    "stop": Tool("（只有人）急停：之后所有会动应用的操作都拒绝，只读的照常。", {"reason": "原因"}, human_only=True),
    "resume": Tool("（只有人）解除急停。", {}, human_only=True),
    "app_fingerprint": Tool("一个应用的无障碍树好不好用：多少元素、多少能按、窗口里有没有内容。只读。", {"app": "应用名、路径或 bundle id"}),
    "app_menus": Tool("一个应用的菜单栏有哪些菜单项（带快捷键）。只读。", {"app": "应用名、路径或 bundle id"}),
    "app_launch": Tool("启动一个应用（或在它已经开着时把它调到前台）。", {"app": "应用名、路径或 bundle id", "confirm": "只有人带它才有用"},
                       side_effect=True),
    "app_quit": Tool("请一个应用正常退出（等同 ⌘Q，不强杀）。", {"app": "应用名、路径或 bundle id", "confirm": "只有人带它才有用"},
                     side_effect=True),
    "app_press_menu": Tool("按一个应用菜单栏里的一项（在后台按，不抢前台）。按菜单项等于执行那条命令，名单外的要人放行。",
                           {"app": "应用名、路径或 bundle id", "menu": "菜单名", "item": "菜单项的名字", "confirm": "只有人带它才有用"},
                           side_effect=True),
    "system_volume": Tool("系统音量：读当前值、调大调小、静音。不经过任何应用，和急停无关。",
                          {"action": "get / up / down / set / mute / unmute", "level": "action=set 时要设的 0-100"}),
    "ping": Tool("服务在不在。", {}),
    "monitor_on": Tool("（只有人）开始监控：盯事件名单里的会话，来了消息就推给引擎。不带 token 时向引擎登记换取。",
                       {"url": "引擎地址", "token": "令牌；省略就向引擎换", "origin": "这一路监控是谁开的（内部用）"}, human_only=True),
    "monitor_off": Tool("（只有人）停止监控，常驻服务接着待命。", {"origin": "只收回这一路开的监控"}, human_only=True),
}

DriverFactory = Callable[[ChatPolicy, Quota, StopToken, SendLog, Tracer], WeChatDriver]


class Operator:
    """把流程、安全、事件收在一起。测试里塞进假的流程对象和假的机器事实，不碰任何 macOS 框架。"""

    def __init__(self, config: Config, *, driver_factory: DriverFactory, facts: Callable[[], dict[str, Any]] | None = None,
                 read_idle: Callable[[], tuple[float | None, float | None]] | None = None, clock: Callable[[], float] = time.time,
                 monotonic: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
                 watching: bool = False, send_event: Callable[..., dict[str, Any]] = push_event,
                 registrar: Callable[[str], Gateway] = register) -> None:
        self.config = config
        self.home = Path(config.home)
        self._factory = driver_factory
        self._facts = facts or (lambda: {})
        self._read_idle = read_idle or (lambda: (None, None))
        self._clock, self._monotonic, self._sleep = clock, monotonic, sleep
        self.policy = ChatPolicy(send=config.send, events=config.events)
        self.app_policy = AppPolicy(apps=config.apps)
        self.stop_token = StopToken(config.stop_path)
        self.quota = Quota(config.send, clock=clock)
        self.send_log = SendLog(config.sends_path, clock=clock)
        self.tracer = Tracer(config.trace_path, include_text=config.privacy.trace_text, clock=clock)
        self.inbox = Inbox(config.inbox_path, max_pending=config.events.max_pending, clock=clock)
        self.lock = ExclusiveLock(config.lock_path)
        self._driver: WeChatDriver | None = None
        self._driver_failures = 0
        self._next_probe = 0.0
        self._op = threading.RLock()
        self._started = clock()
        self._release_tried = 0.0
        self._events_until = monotonic() + ACTIVE_AFTER_EVENTS_S
        self._load_grants()
        stamps, last = self.send_log.stamps()
        self.quota.restore(stamps, last)
        self.watcher = SessionWatcher(
            self._poll, self.inbox, policy=config.events, allowed=self.policy.allows_events,
            clock=monotonic, sleep=sleep, guard=self._op, interval=self._poll_interval,
            baseline_path=self.home / "watch_baseline.json",
            # 测试通道（FTZ）：人手打的字是干预，本账号发的也照常叫醒；真实会话只认别人
            wake_on_own_chats=frozenset(ch for ch in config.send.allowlist if ch == "文件传输助手"),
        )
        # 监不监控由启动方式决定，不由构造参数决定：带了引擎凭据启动、人 deskop monitor on、或托管的进程转交过来。
        self._watching = watching
        self._send_event, self._registrar = send_event, registrar
        self._gateway: Gateway | None = None
        self._pusher: EventPusher | None = None
        self._monitor_origin = ""
        self._monitor_note = STANDBY_NOTE
        self._last_pusher: dict[str, int] = {}
        self._monitor_lock = threading.RLock()
        self._keep = threading.Event()
        self._keeper: threading.Thread | None = None

    @classmethod
    def live(cls, config: Config | None = None, **kwargs: Any) -> "Operator":
        """真机上的装配。capture 说感知怎么截图，默认 helper（常驻服务必须这样，见 apps.wechat.host.Host）。"""
        from desktop_operator.apps.wechat.host import Host

        config = (config or Config()).load()
        host = Host(config, capture=kwargs.pop("capture", "helper"))
        from desktop_operator.idle import user_idle_seconds

        return cls(config, driver_factory=host.build_driver, facts=host.facts, read_idle=user_idle_seconds, **kwargs)

    # ---- 对外的门 ----------------------------------------------------------------------------

    def dispatch(self, method: str, params: dict[str, Any] | None = None, *, caller: str = AGENT) -> dict[str, Any]:
        started = time.perf_counter()
        params = {k: v for k, v in (params or {}).items() if v is not None}
        tool = TOOLS.get(method)
        if tool is None:
            return self._fail(started, OperatorError(f"没有这个操作：{method}", code="unknown_method", detail={"methods": sorted(TOOLS)}), method)
        if tool.human_only and caller != HUMAN:
            return self._fail(started, NotAllowed("这个操作只有人能做（在命令行里用 deskop）", detail={"method": method}), method)
        missing = [name for name in tool.required if name not in params]
        if missing:
            return self._fail(started, OperatorError(f"缺少参数：{', '.join(missing)}", code="bad_params"), method)
        extra = [name for name in params if name not in tool.params]
        if extra:
            return self._fail(started, OperatorError(f"不认识的参数：{', '.join(extra)}", code="bad_params", detail={"allowed": sorted(tool.params)}), method)
        try:
            if tool.side_effect:
                self.stop_token.check()
            with nullcontext() if method in UNLOCKED else self._op:
                result = getattr(self, method)(caller=caller, **params)
        except OperatorError as exc:
            return self._fail(started, exc, method)
        except (TypeError, ValueError) as exc:
            return self._fail(started, OperatorError(f"参数不对：{exc}", code="bad_params"), method)
        except Exception as exc:  # noqa: BLE001 - 感知层或系统接口的任何异常都不能把调用方挂住
            logger.exception("%s 出了意外", method)
            if method in WECHAT_METHODS:
                self._driver = None  # 多半是窗口没了或应用重启了：下次重新找
            return self._fail(started, OperatorError(f"{type(exc).__name__}: {mask(str(exc))}", code="internal"), method)
        seconds = time.perf_counter() - started
        self.tracer.log(method, ok=True, seconds=seconds)
        return {"ok": True, "result": result, "seconds": round(seconds, 3)}

    def _fail(self, started: float, exc: OperatorError, method: str) -> dict[str, Any]:
        seconds = time.perf_counter() - started
        self.tracer.log(method, ok=False, seconds=seconds, code=exc.code)
        error = {"code": exc.code, "message": str(exc)}
        if exc.detail:
            error["detail"] = exc.detail
        return {"ok": False, "error": error, "seconds": round(seconds, 3)}

    # ---- 现状 --------------------------------------------------------------------------------

    def ping(self, *, caller: str = AGENT) -> dict[str, Any]:
        return {"pong": True, "pid": os.getpid(), "version": VERSION}

    def status(self, *, caller: str = AGENT) -> dict[str, Any]:
        try:
            facts = dict(self._facts())
        except Exception:  # noqa: BLE001 - status 不因为一项事实读不到而失败
            facts = {}
        driver, problem = self._driver, ""
        chat: dict[str, Any] = {"open": None, "input_empty": None, "pinned": None}
        if facts.get("screen_locked"):
            # 锁屏后应用的无障碍树只剩窗口壳，读不出任何东西：明说原因，别让调用方以为是微信的问题
            driver, problem = None, "屏幕锁定：解锁之后才能读写微信"
        elif driver is None:
            try:
                driver = self._require()
            except OperatorError as exc:
                problem = str(exc)
        if driver is not None:
            try:
                snap = driver.sessions(limit=0)
                chat = {"open": self._name(snap.current_chat), "input_empty": not (snap.input_value or "").strip(),
                        "send_enabled": snap.send_enabled, "pinned": self._name(driver.pinned_chat) if driver.switched_by_us else None}
            except Exception:  # noqa: BLE001 - status 不因为一次读失败而失败
                logger.exception("status 里读微信现状失败")
                self._driver = None
                problem = "读不到微信界面（没有辅助功能权限，或窗口刚变）"
        conf = self.config
        capture: dict[str, Any] = {}
        if driver is not None:
            try:
                capture = driver.perceiver.frames.describe()
            except Exception:  # noqa: BLE001 - 假的帧源、老版本没有这一项就不报
                capture = {}
        return {
            "version": VERSION,
            "pid": os.getpid(),
            "uptime_s": round(self._clock() - self._started, 1),
            "wechat": {"running": facts.get("wechat_pid") is not None, "pid": facts.get("wechat_pid"),
                       "available": driver is not None, "problem": problem, "version": facts.get("wechat_version", "")},
            "chat": chat,
            "capture": capture,
            "stopped": self.stop_token.requested(),
            "stop_reason": self.stop_token.reason() if self.stop_token.requested() else "",
            "mode": conf.send.mode,
            "allowlist": list(conf.send.allowlist),
            "events_allowlist": list(conf.events.allowlist),
            "granted": sorted(self.policy.granted),
            "apps": {"allowlist": list(conf.apps.allowlist), "menu": conf.apps.menu, "granted": sorted(self.app_policy.granted)},
            "quota": {"used": self.quota.snapshot(), "per_minute": conf.send.per_minute, "per_hour": conf.send.per_hour,
                      "per_day": conf.send.per_day, "per_chat_min_interval_s": conf.send.per_chat_min_interval_s},
            "auto_release_s": conf.auto_release_s,
            "foreground": {"allowed": conf.foreground.allowed, "idle_keyboard_s": conf.foreground.idle_keyboard_s,
                           **{k: facts.get(k) for k in ("user_idle", "front_app", "screen_locked", "ax_trusted", "capture_allowed") if k in facts}},
            "events": {"latest_seq": self.inbox.latest_seq, "poll_interval_s": round(self._poll_interval(), 2),
                       "debounce_s": conf.events.debounce_s, "watching": self._watching, "watcher": dict(self.watcher.stats)},
            "monitor": self._monitor_facts(),
            "home": str(conf.home),
        }

    # ---- 读 ----------------------------------------------------------------------------------

    def sessions(self, *, limit: int | None = None, raw: bool = False, caller: str = AGENT) -> dict[str, Any]:
        snap = self._require().sessions(limit=_int(limit))
        expose = bool(raw) and caller == HUMAN
        rows = []
        for row in snap.rows:
            known = expose or self._may_see(row["name"])
            rows.append({"name": row["name"] if known else mask(row["name"]), "unread": row["unread"], "time_text": row["time_text"],
                         "muted": row["muted"], "pinned": row["pinned"], "flags": row.get("flags") or [],
                         "preview": row["preview"] if known else mask(row["preview"])})
        return {"rows": rows, "visible": snap.visible, "total_unread": snap.total_unread,
                "current_chat": self._name(snap.current_chat) if not expose else snap.current_chat,
                "input_empty": not (snap.input_value or "").strip()}

    def read_chat(self, *, chat: str | None = None, limit: int = 10, caller: str = AGENT) -> dict[str, Any]:
        driver = self._require()
        name = (chat or "").strip() or driver.current_chat()
        if not name:
            raise OperatorError("微信当前没有打开任何会话", code="no_chat")
        # 左右按像素判，截图交给截图助手：常驻的 python 进程自己不碰截图接口（见 wechat_perception.frame._capture_lease）。
        # 这一回没截到图（没有录屏权限、助手编不出来）时左右留空，自己发过的再按发送记录标成右侧。
        tail = driver.read_tail(name, limit=_int(limit, 10), pixels=True)
        framed = bool(tail.pop("framed", False))
        known = self.send_log.sent_hashes(since=self._clock() - 86400) if self.send_log is not None else {}
        for message in tail["messages"]:
            if message.get("role") is None and message.get("kind") == "text" and text_hash(message.get("text") or "") in known:
                message["role"], message["role_source"] = "right", "outbox"
        tail["role_source"] = "pixels" if framed else "none"
        return tail

    def events(self, *, since: int = 0, limit: int = 50, wait_s: float = 0.0, caller: str = AGENT) -> dict[str, Any]:
        since = max(0, _int(since))
        limit = max(1, min(_int(limit, 50), 500))
        wait_s = max(0.0, min(_float(wait_s), 120.0))
        # 有人等着事件：监听保持快的，长等期间和之后一段时间都不放慢
        self._events_until = max(self._events_until, self._monotonic() + wait_s + ACTIVE_AFTER_EVENTS_S)
        deadline = self._monotonic() + wait_s
        while True:
            found = self.inbox.since(since, limit=limit)
            if found or self._monotonic() >= deadline:
                break
            self._sleep(0.2)
        return {"events": [self._expose(e.to_dict()) for e in found], "since": since, "latest_seq": self.inbox.latest_seq,
                "watching": self._watching}

    # ---- 写 ----------------------------------------------------------------------------------

    def send_message(self, *, chat: str, text: str, client_msg_id: str | None = None, keep_open: bool = True,
                     confirm: bool = False, caller: str = AGENT) -> dict[str, Any]:
        # 发之前就记发件箱：Return 按下到核验读完有几秒窗，监听轮询会先读到自家气泡，
        # 事后补记赶不上。失败的发送留一条用不上的记录无害（两分钟过期）。
        self.watcher.note_sent(chat, text)
        with self._one_shot(self.policy.granted, chat, bool(confirm) and caller == HUMAN):
            result = self._require().send_text(chat, text, client_msg_id=client_msg_id or None, keep_open=bool(keep_open))
        return result.to_dict()

    def release(self, *, caller: str = AGENT) -> dict[str, Any]:
        return self._require().release()

    def clear_draft(self, *, caller: str = HUMAN) -> dict[str, Any]:
        return self._require().clear_draft()

    def debug_ocr(self, *, region: str | None = None, box: list[float] | None = None, caller: str = HUMAN) -> dict[str, Any]:
        fractions = tuple(float(v) for v in box) if box else None
        return self._require().perceiver.cv_backend().ocr_lines(region, fractions)

    def debug_red(self, *, region: str | None = None, caller: str = HUMAN) -> dict[str, Any]:
        return self._require().perceiver.cv_backend().debug_red(region)

    def debug_frame(self, caller: str = HUMAN) -> dict[str, Any]:
        """服务视角的一帧：缩放、逐行未读探针的红像素计数、整帧 JPEG。排像素路问题用。"""
        import base64
        import io

        from PIL import Image as PILImage
        from wechat_perception.apps.wechat.cv_snapshot import is_red

        backend = self._require().perceiver.cv_backend()
        screen = backend.screen
        frame = screen.frame
        rows = backend.session_rows()
        left, top, right, bottom = screen.win
        width, height = right - left, bottom - top
        probes = []
        for row in rows:
            cy = (row.frame[1] + row.frame[3]) / 2
            probe = (left + screen.profile.num("badge_red_x0", 0.060) * width,
                     cy - screen.profile.num("badge_red_dy0", 0.030) * height,
                     left + screen.profile.num("badge_red_x1", 0.145) * width,
                     cy - screen.profile.num("badge_red_dy1", -0.002) * height)
            probes.append({"unread": row.unread, "dot": "unread-dot" in (row.flags or ()),
                           "red": screen.count_where(probe, is_red)})
        img = PILImage.fromarray(frame.pixels()).convert("RGB")
        img = img.resize((img.width // 2, img.height // 2))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=70)
        return {"scale_x": round(frame.scale_x, 3), "scale_y": round(frame.scale_y, 3),
                "size": [frame.width, frame.height], "how": frame.how,
                "row_cy_pt": [round((r.frame[1] + r.frame[3]) / 2, 1) for r in rows],
                "probes": probes, "jpeg": base64.b64encode(buf.getvalue()).decode("ascii")}

    def allow(self, *, chat: str, caller: str = HUMAN) -> dict[str, Any]:
        name = self._resolve_chat(chat)
        self.policy.grant(name)
        self._save_grants()
        return {"chat": name, "granted": True, "mode": self.config.send.mode}

    def disallow(self, *, chat: str, caller: str = HUMAN) -> dict[str, Any]:
        name = self._resolve_chat(chat)
        self.policy.revoke(name)
        self._save_grants()
        still = any(name.strip() == item.strip() for item in self.config.send.allowlist)
        return {"chat": name, "granted": False, "still_in_config_allowlist": still}

    def allow_app(self, *, app: str, caller: str = HUMAN) -> dict[str, Any]:
        ref = appops.locate(app)
        self.app_policy.granted.add(ref.name)
        self._save_grants()
        return {"app": ref.name, "bundle_id": ref.bundle_id, "granted": True, "menu": self.config.apps.menu}

    def disallow_app(self, *, app: str, caller: str = HUMAN) -> dict[str, Any]:
        self.app_policy.granted.discard(app.strip())
        self._save_grants()
        return {"app": app.strip(), "granted": False}

    def stop(self, *, reason: str = "", caller: str = HUMAN) -> dict[str, Any]:
        self.stop_token.request(reason)
        return {"stopped": True, "reason": reason}

    def resume(self, *, caller: str = HUMAN) -> dict[str, Any]:
        self.stop_token.clear()
        return {"stopped": False}

    # ---- 别的应用 ------------------------------------------------------------------------------

    def app_fingerprint(self, *, app: str, caller: str = AGENT) -> dict[str, Any]:
        return appops.fingerprint(app).to_dict()

    def app_menus(self, *, app: str, caller: str = AGENT) -> dict[str, Any]:
        return {title: [{"title": item.title, "enabled": item.enabled, "shortcut": item.shortcut, "submenu": item.has_submenu} for item in items]
                for title, items in appops.menus(app).items()}

    def app_launch(self, *, app: str, confirm: bool = False, caller: str = AGENT) -> dict[str, Any]:
        ref = appops.locate(app)
        self._check_app(ref, menu=False, confirm=bool(confirm) and caller == HUMAN, action="启动")
        return {"app": ref.name, "bundle_id": ref.bundle_id, "pid": appops.launch(app)}

    def app_quit(self, *, app: str, confirm: bool = False, caller: str = AGENT) -> dict[str, Any]:
        ref = appops.locate(app)
        self._check_app(ref, menu=False, confirm=bool(confirm) and caller == HUMAN, action="退出")
        left = appops.quit(app)
        return {"app": ref.name, "bundle_id": ref.bundle_id, "quit": not left, "left_pids": left}

    def app_press_menu(self, *, app: str, menu: str, item: str, confirm: bool = False, caller: str = AGENT) -> dict[str, Any]:
        ref = appops.locate(app)
        self._check_app(ref, menu=True, confirm=bool(confirm) and caller == HUMAN, action="在")
        appops.press_menu(app, menu, item)
        return {"app": ref.name, "bundle_id": ref.bundle_id, "menu": menu, "item": item, "pressed": True}

    def _check_app(self, ref: appops.AppRef, *, menu: bool, confirm: bool, action: str) -> None:
        """confirm 只有人才带得进来（调用处已经按身份算过）：他点了头，这一次就放行。"""
        identities = (ref.name, ref.bundle_id)
        if confirm or self.app_policy.decide(identities, menu=menu) == ALLOW:
            return
        self.app_policy.check(identities, menu=menu, action=action)

    def system_volume(self, *, action: str = "get", level: int | None = None, caller: str = AGENT) -> dict[str, Any]:
        """系统音量。机器层面的动静，不是哪个应用的动作：急停不停它，名单也管不着它。"""
        if action == "get":
            return system_audio.read()
        if action == "up":
            return system_audio.adjust(system_audio.STEP)
        if action == "down":
            return system_audio.adjust(-system_audio.STEP)
        if action == "set":
            if level is None:
                raise OperatorError("action=set 要带 level（0 到 100）", code="bad_params")
            return system_audio.set_volume(int(level))
        if action == "mute":
            return system_audio.set_muted(True)
        if action == "unmute":
            return system_audio.set_muted(False)
        raise OperatorError(f"不认识的 action：{action}", code="bad_params")

    # ---- 内部 --------------------------------------------------------------------------------

    def _require(self) -> WeChatDriver:
        if self._driver is None:
            self._driver = self._factory(self.policy, self.quota, self.stop_token, self.send_log, self.tracer)
        return self._driver

    @staticmethod
    def _unread_signal(row) -> int:
        """监听触发用的未读信号：树给条数用条数；CV 档没有条数，红点在就算 1。

        红点从无到有 → 0 到 1，增量触发；红点一直在（人没去读）不重复触发。
        """
        if row.unread is not None:
            return row.unread
        return 1 if "unread-dot" in (row.flags or ()) else 0

    def _poll(self) -> Poll | None:
        """监听线程的一次读。读不到就计数，连着几次读不到就丢掉流程对象，下一轮重新找微信。"""
        try:
            if self._driver is None and self._monotonic() < self._next_probe:
                return None  # 微信不在：隔几秒再找一次，别每半秒起一个 pgrep
            driver = self._require()
            result = driver.perceiver.peek()
            if not result.ok or result.data is None:
                raise OperatorError(result.error or "没读到", code="peek_failed")
        except Exception:  # noqa: BLE001
            if self._driver is None:
                self._next_probe = self._monotonic() + PROBE_BACKOFF_S
            self._driver_failures += 1
            if self._driver_failures >= 5:
                self._driver, self._driver_failures = None, 0
            return None
        self._driver_failures = 0
        peek = result.data
        return Poll(
            rows=[{"name": row.name, "unread": self._unread_signal(row), "preview": row.preview or "", "time_text": row.time_text or ""} for row in peek.rows],
            chat=peek.state.chat_name,
            messages=[{"kind": m.kind, "text": m.text or "", "role": m.role, "time_text": m.time_text or ""} for m in peek.messages],
            blocked=peek.blocked,
        )

    def _poll_interval(self) -> float:
        fast = self.config.events.poll_interval_s
        return fast if self._monotonic() < self._events_until else max(fast, QUIET_POLL_S)

    def _auto_release(self) -> None:
        """我们切过去的会话，用户多少秒没再让我们动它，就找个他停手的空档切回去。

        后台维护循环调它，和监听开不开无关：待命的时候不盯消息，但我们切过去的会话照样要切回去。
        """
        limit = self.config.auto_release_s
        driver = self._driver
        if limit <= 0 or driver is None or driver.pinned_chat is None:
            return
        now = self._monotonic()
        if now - driver.last_operation < limit or now - self._release_tried < AUTO_RELEASE_RETRY_S:
            return
        if not is_idle(*self._read_idle(), self.config.foreground):
            return  # 用户正在用电脑：不碰
        self._release_tried = now
        try:
            outcome = driver.release()
        except OperatorError as exc:
            outcome = {"restored": False, "reason": str(exc)}
        self.tracer.log("auto_release", ok=bool(outcome.get("restored")), how=outcome.get("reason", ""))

    def _may_see(self, chat: str | None) -> bool:
        return bool(chat) and (self.config.privacy.expose_names or self.policy.decide_read(chat) == ALLOW)

    def _name(self, chat: str | None) -> str | None:
        if chat is None:
            return None
        return chat if self._may_see(chat) else mask(chat)

    def _expose(self, event: dict[str, Any]) -> dict[str, Any]:
        if self._may_see(str(event.get("chat") or "")):
            return event
        hidden = mask(str(event.get("chat") or ""))
        return {**event, "chat": hidden, "sender": "", "text": mask(str(event.get("text") or "")), "preview": ""}

    def _resolve_chat(self, ref: str) -> str:
        """会话可以写名字，也可以写命令行里看到的掩码（不用把中文名打出来）。"""
        name = (ref or "").strip()
        if not name.startswith("S("):
            if not name:
                raise OperatorError("要指定会话", code="bad_params")
            return name
        names: list[str] = []
        try:
            snap = self._require().sessions()
            names = [str(row["name"]) for row in snap.rows]
            if snap.current_chat:
                names.append(str(snap.current_chat))
        except OperatorError:
            pass
        for candidate in names:
            if mask(candidate) == name:
                return candidate
        raise OperatorError(f"当前可见的会话里没有 {name} 这一行", code="not_found")

    @contextmanager
    def _one_shot(self, granted: set, key, ok: bool):
        """人带着 confirm 来的一次性放行：这一次调用期间算名单里的，完了就收回。"""
        if not ok or key in granted:
            yield
            return
        granted.add(key)
        try:
            yield
        finally:
            granted.discard(key)

    def _load_grants(self) -> None:
        try:
            data = json.loads(self.config.grants_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        for name in data.get("chats") or []:
            self.policy.grant(str(name))
        for name in data.get("apps") or []:
            self.app_policy.granted.add(str(name))

    def _save_grants(self) -> None:
        payload = {"chats": sorted(self.policy.granted), "apps": sorted(self.app_policy.granted)}
        self.config.grants_path.parent.mkdir(parents=True, exist_ok=True)
        self.config.grants_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.chmod(self.config.grants_path, 0o600)

    # ---- 生命周期 ----------------------------------------------------------------------------

    def start(self, *, gateway: Gateway | None = None) -> dict[str, Any]:
        """常驻服务启动。带了引擎凭据就监控（盯消息、推给引擎）；没带就是待命，只应付认读和操作。"""
        if self._keeper is None:
            self._keep.clear()
            self._keeper = threading.Thread(target=self._maintenance_loop, name="deskop-maintenance", daemon=True)
            self._keeper.start()
        if gateway is not None:
            return self._start_monitoring(gateway)
        return {"monitoring": False, "origin": "", "gateway": "", "note": self._monitor_note}

    def close(self) -> None:
        self._keep.set()
        if self._keeper is not None:
            self._keeper.join(timeout=2.0)
            self._keeper = None
        with self._monitor_lock:
            self._stop_monitoring()
        self.lock.release()

    # ---- 监控：盯消息、推给引擎 -------------------------------------------------------------

    def monitor_on(self, *, url: str = "", token: str = "", origin: str = "", caller: str = HUMAN) -> dict[str, Any]:
        """开始监控：盯事件名单里的会话，来了消息就推给引擎。

        只有能以人的身份调的那一方开得了：人在命令行里（deskop monitor on），或者引擎托管的那个进程转交给待命服务。
        没带令牌就向引擎登记换一把。人自己开的记在状态目录里，服务重启后接着监控；托管转交的不记，跟着引擎走。
        """
        origin = origin if origin in ORIGINS else "manual"
        if origin == "handover" and self._monitor_origin == "env":
            raise OperatorError("这个服务本身就是引擎托管的，不接转交", code="already_managed")
        token = (token or "").strip()
        if token:
            gateway = Gateway(url=normalize_url(url) or DEFAULT_GATEWAY, token=token, origin=origin)
        else:
            url = normalize_url(url) or DEFAULT_GATEWAY
            try:
                gateway = replace(self._registrar(url), origin=origin)
            except GatewayError as exc:
                raise OperatorError(str(exc), code="gateway_unavailable") from exc
        if origin == "manual":
            save_gateway(self.home, gateway)
        return self._start_monitoring(gateway)

    def monitor_off(self, *, origin: str = "", caller: str = HUMAN) -> dict[str, Any]:
        """停止监控：不盯了、不推了，常驻服务接着待命。origin 不空时只收回那一路开的监控，别路开的不动。"""
        with self._monitor_lock:
            if origin and (not self._watching or self._monitor_origin != origin):
                return {"monitoring": self._watching, "changed": False, "origin": self._monitor_origin}
            was = self._monitor_origin
            self._stop_monitoring(note="监控没开：不盯微信消息。")
            if not origin:
                clear_gateway(self.home)  # 人说了停：服务重启后也不要自己再开
        return {"monitoring": False, "changed": bool(was), "origin": ""}

    def _start_monitoring(self, gateway: Gateway) -> dict[str, Any]:
        with self._monitor_lock:
            self._stop_monitoring()
            self._gateway, self._monitor_origin, self._monitor_note = gateway, gateway.origin, ""
            self._pusher = EventPusher(self.inbox, gateway, send=self._send_event, on_rejected=self._note_rejected,
                                       clock=self._clock, state_path=self.config.push_path)
            self._watching = True
            self._events_until = self._monotonic() + ACTIVE_AFTER_EVENTS_S  # 刚开始盯：先按快的来一阵，不等有人来取事件
            self.watcher.start()
            self._pusher.start()
        logger.info("monitor on origin=%s gateway=%s", gateway.origin, gateway.url)
        return {"monitoring": True, "origin": gateway.origin, "gateway": gateway.url, "event_type": EVENT_TYPE,
                "chats": list(self.config.events.allowlist)}

    def _stop_monitoring(self, *, note: str = "") -> None:
        """收掉监控。调用方拿着 _monitor_lock。先停监听（不再产生新事件），再停推送。"""
        self._watching = False
        self.watcher.stop()
        pusher, self._pusher = self._pusher, None
        if pusher is not None:
            self._last_pusher = dict(pusher.stats)
            pusher.stop()
        self._gateway, self._monitor_origin = None, ""
        self._monitor_note = note or self._monitor_note  # 没给新说法就留着原来的（服务收摊时上次的原因还有用）

    def _note_rejected(self, reason: str) -> None:
        """推送线程里调的：引擎说了不要（令牌无效、模块停用、类型没授权）。监听立刻停，不让收件箱继续攒。"""
        logger.warning("gateway rejected our events, monitoring stops: %s", reason)
        self._monitor_note = f"监控已停，{reason}"
        self._watching = False
        self.watcher.stop()

    def _monitor_facts(self) -> dict[str, Any]:
        pusher = self._pusher
        return {"watching": self._watching, "origin": self._monitor_origin,
                "gateway": self._gateway.url if self._gateway is not None else "",
                "event_type": EVENT_TYPE, "pushed_seq": pusher.cursor if pusher is not None else None,
                "pusher": dict(pusher.stats) if pusher is not None else dict(self._last_pusher),
                "note": self._monitor_note}

    def _maintenance_loop(self) -> None:
        """慢循环，常驻期间一直在，和监听开不开无关：我们切过去的会话到时间了切回去；监控被引擎拒收后收干净。"""
        while not self._keep.wait(MAINTENANCE_S):
            try:
                with self._op:
                    self._auto_release()
                pusher = self._pusher
                if pusher is not None and pusher.rejected and not self._watching:
                    with self._monitor_lock:
                        pusher.stop()
                        self._last_pusher = dict(pusher.stats)
                        self._pusher, self._gateway, self._monitor_origin = None, None, ""
            except Exception:  # noqa: BLE001 - 维护循环不能死
                logger.exception("后台维护出了意外")
