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

from desktop_operator import __version__
from desktop_operator.apps.wechat.driver import WeChatDriver
from desktop_operator.audit import Audit
from desktop_operator.config import Config
from desktop_operator.errors import NotAllowed, OperatorError
from desktop_operator.events.engine import (DEFAULT_GATEWAY, ORIGINS, Gateway, GatewayError, clear_sink, register, save_sink)
from desktop_operator.events.transport import EVENT_TYPE, EVENT_TYPE_SEND, WebhookSink, normalize_url, senders_for
from desktop_operator.events.inbox import Inbox
from desktop_operator.events.ledger import SentLedger
from desktop_operator.events.pusher import EventPusher
from desktop_operator.events.watcher import Poll, SessionWatcher
from desktop_operator.queue.agents import Agent, AgentStore
from desktop_operator.queue.send_queue import QUEUED, TERMINAL, SendQueue
from desktop_operator.routing.bindings import BindingStore
from desktop_operator.routing.delivery import RoutedPusher
from desktop_operator.safety.policy import ALLOW, ChatPolicy, Quota, mask
from desktop_operator.safety.state import ExclusiveLock, SendLog, StopToken, Tracer
from desktop_operator.scene import Scene
from wechat_perception.objc_pool import autorelease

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


def _trace_id() -> str:
    """一条链路的编号：提交、排队、执行、通知都用它串起来。"""
    import secrets

    return "t" + secrets.token_hex(6)


VERSION = __version__
HUMAN = "human"
"""命令行里敲命令的人。名单外的会话，他带 confirm 才能动；放行（allow）也只有他能做。"""

AGENT = "agent"
"""智能体（经 MCP）。只能在名单里动，名单外一律返回"要人放行"，confirm 参数对它不起作用。"""

WECHAT_METHODS = frozenset({"sessions", "read_chat", "send_message", "send_file", "release", "allow", "disallow"})
UNLOCKED = frozenset({"ping", "events", "monitor_on", "monitor_off", "send_result", "audit", "bind", "agents", "queue",
                      "send_message", "send_file"})
# ping 免锁：它只是探活，掺进操作队列就会排在十几秒的发送后面，把 CLI 的「服务在不在」
# 探测整个拖死（12-09 实测：CLI 反复报「另一个进程正占着」的真身）。
# events 长等、监控开关要停线程，同理不能被一次正在进行的发送堵住。
# send_result/audit/bind/agents/queue 都不碰微信窗口：只读小文件和队列的内存账。
# send_message/send_file 自己决定要不要占锁：不带 agent 的直发占（和老行为一样），
# 带 agent 的入队不占（队列 worker 去占）。见 QUEUE_METHODS。
"""不碰微信的操作不用占微信的锁。"""

QUEUE_METHODS = frozenset({"send_message", "send_file"})
"""带 agent 身份调的两个发送口：交给发送队列，入队就回话。它们不能占着微信的大锁——
占了之后队列 worker 永远拿不到锁，同步模式会自己等自己（死锁）。不带 agent 时照旧走锁。"""

PROBE_BACKOFF_S = 5.0
QUIET_POLL_S = 2.0
"""没人在等事件时，监听放慢到两秒一次（一次读 10~20 毫秒；半秒一次白占三四个百分点的处理器）。"""
ACTIVE_AFTER_EVENTS_S = 120.0
"""有人来取过事件之后，保持半秒一次这么久。"""
MAINTENANCE_S = 2.0
STANDBY_NOTE = "待命：不盯微信消息，只应付认读和操作。要监听：deskop monitor on，或者在引擎的模块中心打开开关。"


@dataclass(frozen=True)
class Tool:
    description: str
    params: dict[str, str]
    side_effect: bool = False
    human_only: bool = False
    required: tuple[str, ...] = ()


TOOLS: dict[str, Tool] = {
    "status": Tool("机器、微信、名单、配额现状。什么都不会动。", {}),
    "sessions": Tool("微信可见的会话行：名字、未读、时间。名单外的会话名字和预览是掩码。",
                     {"limit": "最多几行", "raw": "只有人带它才有用：名单外的名字和预览也给原文"}),
    "read_chat": Tool("读一个会话末尾的消息（会先打开它，于是它的未读被清掉）。chat 省略时读当前打开的那个。"
                      "左右按截图判：left 对方、right 自己；截不到图时（role_source 为 none）只有我们自己发过的标成 right，其余是 null。",
                      {"chat": "会话名", "limit": "几条，默认 10"}, required=()),
    "send_message": Tool("往一个会话发一条文字。结果三态：sent 发出并核实；failed 确定没发出去（重试用同编号）；"
                         "unknown 做了动作但核实不了，先 read_chat 看一眼，不要直接重发。"
                         "同一个 client_msg_id 只发一次。切换会话要等用户停手，微信会到前台一两秒。"
                         "带 agent + agent_key 时走发送队列：mode=async 立刻回「排队中」和 msg_id，发完有事件通知；"
                         "mode=sync 等发完再回。不带 agent 时是直发（同步，占着微信）。",
                         {"chat": "会话名", "text": "消息全文", "client_msg_id": "调用方生成的去重编号",
                          "keep_open": "兼容保留，已不起作用", "confirm": "只有人（命令行）带它才有用",
                          "agent": "提交者的 agent id（在 agents.json 里登记的）", "agent_key": "agent 的钥匙",
                          "session": "这条消息属于哪个 session（会塞进事件占位符）", "mode": "sync 或 async；省略跟 agent 配置",
                          "trace_id": "调用方自己的链路编号；省略由模块生成"}),
    "send_file": Tool("往一个会话发一个本地文件（图片也走这里，微信按内容自己定型）。三态结果同 send_message；"
                      "同一个 client_msg_id 只发一次——文件重发就是重复文件。路径必须是本机存在的普通文件。"
                      "带 agent 身份时同样进发送队列，规则同 send_message。",
                      {"chat": "会话名", "path": "文件的绝对路径", "client_msg_id": "调用方生成的去重编号",
                       "confirm": "只有人（命令行）带它才有用",
                       "agent": "提交者的 agent id", "agent_key": "agent 的钥匙", "session": "属于哪个 session",
                       "mode": "sync 或 async", "trace_id": "链路编号"}, side_effect=True),
    "send_result": Tool("查一条排队消息的现状：queued/running/sent/failed/unknown。wait_s 大于 0 时等到终态或超时。",
                        {"msg_id": "排队时拿到的编号", "wait_s": "最长等几秒，0 到 120"}),
    "queue": Tool("发送队列现状：几条在等、最近进出过哪些。", {"limit": "看最近几条"}),
    "audit": Tool("审计：按 trace_id 或 msg_id 拉一条链路的全部记录（入队、开始、完成、通知）。",
                  {"trace_id": "链路的统一编号", "msg_id": "排队消息的编号", "since": "只要序号大于它的",
                   "limit": "最多几条"}),
    "bind": Tool("（只有人）订阅绑定：哪个会话的消息投给哪个 agent 的哪个 session。action=add/rm/list。",
                 {"action": "add / rm / list", "chat": "会话名", "agent": "agent id", "session": "session id（可选）",
                  "mode": "投递后发消息的默认方式 sync/async（可选）", "ref": "要删的绑定编号；rm 时也可用 chat"},
                 human_only=True),
    "agents": Tool("（只有人）发消息的 agent 名单和钥匙。action=add/rotate/rm/set/list。key 只在 add/rotate 时显示一次。",
                   {"action": "add / rotate / rm / set / list", "agent": "agent id",
                    "chats": "允许发的会话列表（空=只能发全局名单里的）", "mode": "默认 sync/async",
                    "per_minute": "每分钟上限，0=不限", "per_day": "每天上限，0=不限", "enabled": "停用/启用"},
                   human_only=True),
    "events": Tool("取入站事件：kind=preview 是某个会话来了新消息（带发送者和开头一段），kind=message 是当前打开的会话里的新消息（带全文）。"
                   "只对事件名单里的会话生成。wait_s 是长等：这秒数内没有新事件才空手返回。",
                   {"since": "只要素号大于它的", "limit": "最多几条", "wait_s": "最长等几秒，0 到 120"}),
    "release": Tool("把我们切过去的会话切回用户原来开着的那个（要等用户停手）。", {}, side_effect=True),
    "enter": Tool("进入「看图操作」模式：把目标应用切到前台并锁定它的窗口，出第一张打标场景包。"
                  "开了视觉跟随（set_vision_follow source=deskop）后，你每轮都会自动收到该应用打过标的"
                  "实时截图（0–200 坐标标尺），按图报坐标用 click/type/key/scroll/drag 操作即可。",
                  {"app": "应用名或 bundle id，如 微信 / com.tencent.xinWeChat"}, side_effect=True),
    "scene": Tool("把前台应用的窗口拍成「场景包」：一张带 0–200 标尺的图（上半全窗口、下半鼠标周边放大）+ 元素清单。"
                  "通用兜底：微信专用工具做不了的界面操作，先 scene 看一眼再动手；它不认识应用，任何窗口都能用。",
                  {"raw": "只有人带它才有用：元素文字给原文"}),
    "click": Tool("按场景包点一下前台应用：spec 填 e编号（清单里的元素，模块点它的精确中心）或 x·y（0–200 坐标，场景图边缘的标尺）。"
                  "点之前会重验界面没变，变了就拒点，要重新 scene。",
                  {"spec": "e12 或 62·88"}, side_effect=True),
    "type": Tool("往前台应用的输入焦点打字（真实按键逐字投给前台进程）。先用 click 点中输入框再打。",
                 {"text": "要打的字"}, side_effect=True),
    "key": Tool("给前台应用按一个键：return、escape、tab、cmd+a 这种写法。", {"spec": "键名，可带修饰键"}, side_effect=True),
    "scroll": Tool("在前台窗口滚轮滚动：正数向下、负数向上，一格约三行。不需要抢前台。",
                   {"clicks": "滚几格", "at": "可选，滚动位置 x·y（0–200）"}, side_effect=True),
    "drag": Tool("按住从起点拖到终点（拖滑块、拖窗、框选）：两个 spec 都按 click 的规矩填（e编号 或 x·y）。",
                 {"fr": "起点 e12 或 62·88", "to": "终点 e13 或 120·88"}, side_effect=True),
    "debug_red": Tool("（只有人）诊断：看一个布局区域里红色连通块在哪，排角标探针用的。", {"region": "布局区域名；省略=整窗"}, human_only=True),
    "debug_ocr": Tool("（只有人）诊断：截一帧，读一个布局区域的原始识别行（每行的文字、位置比例）。排 CV 版式用的，只读。",
                      {"region": "布局区域名（list/search/chat/title/input…）；省略=整窗",
                       "box": "窗口比例框 [x, y, w, h]，排没进档的区域用"}, human_only=True),
    "allow": Tool("（只有人）放行一个名单外的会话，记在状态目录里，重启后还在。", {"chat": "会话名，或它的掩码 S(长度#哈希)"}, human_only=True),
    "disallow": Tool("（只有人）收回放行。", {"chat": "会话名"}, human_only=True),
    "stop": Tool("（只有人）急停：之后所有会动应用的操作都拒绝，只读的照常。", {"reason": "原因"}, human_only=True),
    "resume": Tool("（只有人）解除急停。", {}, human_only=True),
    "ping": Tool("服务在不在。", {}),
    "monitor_on": Tool("（只有人）开始监控：盯事件名单里的会话，来了消息就推给引擎。不带 token 时向引擎登记换取。",
                       {"url": "引擎地址或订阅方 URL", "token": "令牌；省略就向引擎换", "origin": "这一路监控是谁开的（内部用）",
                        "kind": "订阅方种类：engine 或 webhook", "secret": "webhook 的 Bearer 密钥"}, human_only=True),
    "monitor_off": Tool("（只有人）停止监控，常驻服务接着待命。", {"origin": "只收回这一路开的监控"}, human_only=True),
}

DriverFactory = Callable[[ChatPolicy, Quota, StopToken, SendLog, Tracer], WeChatDriver]


class Operator:
    """流程、安全收在一起。测试里塞进假的流程对象和假的机器事实，不碰任何 macOS 框架。"""

    def __init__(self, config: Config, *, driver_factory: DriverFactory, facts: Callable[[], dict[str, Any]] | None = None,
                 read_idle: Callable[[], tuple[float | None, float | None]] | None = None, clock: Callable[[], float] = time.time,
                 monotonic: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
                 watching: bool = False, send_event: Callable[..., dict[str, Any]] | None = None,
                 send_to_event: Callable[..., dict[str, Any]] | None = None,
                 registrar: Callable[[str], Gateway] = register) -> None:
        self.config = config
        self.home = Path(config.home)
        self._factory = driver_factory
        self._facts = facts or (lambda: {})
        self._read_idle = read_idle or (lambda: (None, None))
        self._clock, self._monotonic, self._sleep = clock, monotonic, sleep
        self.policy = ChatPolicy(send=config.send, events=config.events)
        self.stop_token = StopToken(config.stop_path)
        self.quota = Quota(config.send, clock=clock)
        self.send_log = SendLog(config.sends_path, clock=clock)
        self.tracer = Tracer(config.trace_path, include_text=config.privacy.trace_text, clock=clock)
        self.inbox = Inbox(config.inbox_path, max_pending=config.events.max_pending, clock=clock)
        self.lock = ExclusiveLock(config.lock_path)
        self.bindings = BindingStore(config.bindings_path)
        self.agent_store = AgentStore(config.agents_path)
        self.auditor = Audit(config.audit_path, include_text=config.privacy.trace_text, clock=clock)
        self.send_queue = SendQueue(config.queue_path, executor=self._execute_job, clock=clock,
                                    on_finished=self._notify_send_finished, on_state=self._audit_job_state)
        self._driver: WeChatDriver | None = None
        self._driver_failures = 0
        self._next_probe = 0.0
        self._op = threading.RLock()
        self._started = clock()
        self._events_until = monotonic() + ACTIVE_AFTER_EVENTS_S
        self._load_grants()
        stamps, last = self.send_log.stamps()
        self.quota.restore(stamps, last)
        self._ledger = SentLedger(self.home / "sent_ledger.json")  # 一份实例两处用：监听认自家、读回认右侧
        self.watcher = SessionWatcher(
            self._poll, self.inbox, policy=config.events, allowed=self.policy.allows_events,
            clock=monotonic, sleep=sleep, guard=self._op, interval=self._poll_interval,
            baseline_path=self.home / "watch_baseline.json",
            ledger=self._ledger,
            # 测试通道（FTZ）：人手打的字是干预，本账号发的也照常叫醒；真实会话只认别人
            wake_on_own_chats=frozenset(ch for ch in config.send.allowlist if ch == "文件传输助手"),
        )
        self._sync_event_allowlist()  # 盘上已有的绑定：启动时就把它们的会话并进事件名单
        # 监不监控由启动方式决定，不由构造参数决定：带了引擎凭据启动、人 deskop monitor on、或托管的进程转交过来。
        self._watching = watching
        self._send_event, self._send_to, self._registrar = send_event, send_to_event, registrar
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

    # ---- 现状 ----------------------------------------------------------------------------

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
        try:
            watcher_stats = dict(self.watcher.stats)
        except Exception:  # noqa: BLE001 - 假的 watcher、老版本没有这一项就不报
            watcher_stats = {}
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
            "events_allowlist": self._event_chats(),
            "events": {"latest_seq": self.inbox.latest_seq, "poll_interval_s": round(self._poll_interval(), 2),
                       "debounce_s": conf.events.debounce_s, "watching": self._watching, "watcher": watcher_stats},
            "monitor": self._monitor_facts(),
            "granted": sorted(self.policy.granted),
            "routing": {"bindings": len(self.bindings.all()), "chats": len(self.bindings.chats()),
                        "agents": len(self.agent_store.all())},
            "queue": {"pending": self.send_queue.pending(), "stats": dict(self.send_queue.stats)},
            "quota": {"used": self.quota.snapshot(), "per_minute": conf.send.per_minute, "per_hour": conf.send.per_hour,
                      "per_day": conf.send.per_day, "per_chat_min_interval_s": conf.send.per_chat_min_interval_s},
            "foreground": {"allowed": conf.foreground.allowed, "idle_keyboard_s": conf.foreground.idle_keyboard_s,
                           **{k: facts.get(k) for k in ("user_idle", "front_app", "screen_locked", "ax_trusted", "capture_allowed") if k in facts}},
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
        for message in tail["messages"]:
            # 左右判不出时按台账认领：我们在这个会话里发过这段字就是右侧。台账按会话记
            # 发过的每条字、没有时间窗（旧的 24 小时发送记录窗在跟盲区赛跑，隔夜就认不
            # 回来了）；严格同文才认，标错一侧会骗到读的人，不搞模糊比对。
            if message.get("role") is None and message.get("kind") == "text" and self._ledger.has_exact(name, message.get("text") or ""):
                message["role"], message["role_source"] = "right", "ledger"
        tail["role_source"] = "pixels" if framed else "none"
        return tail

    # ---- 事件 ------------------------------------------------------------------------------

    def events(self, *, since: int = 0, limit: int = 50, wait_s: float = 0.0, caller: str = AGENT) -> dict[str, Any]:
        since = max(0, _int(since, 0))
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
                     confirm: bool = False, caller: str = AGENT, agent: str | None = None, agent_key: str | None = None,
                     session: str | None = None, mode: str | None = None, trace_id: str | None = None) -> dict[str, Any]:
        if agent or agent_key:
            return self._enqueue(kind="text", chat=chat, text=text, client_msg_id=client_msg_id, agent=agent,
                                 agent_key=agent_key, session=session, mode=mode, trace_id=trace_id)
        # 发之前就记发件箱：Return 按下到核验读完有几秒窗，监听轮询会先读到自家气泡，
        # 事后补记赶不上。失败的发送留一条用不上的记录无害（两分钟过期）。
        self.watcher.note_sent(chat, text)
        with self._op, self._one_shot(self.policy.granted, chat, bool(confirm) and caller == HUMAN):
            result = self._require().send_text(chat, text, client_msg_id=client_msg_id or None, keep_open=bool(keep_open))
        return result.to_dict()

    def send_file(self, *, chat: str, path: str, client_msg_id: str | None = None,
                  confirm: bool = False, caller: str = AGENT, agent: str | None = None, agent_key: str | None = None,
                  session: str | None = None, mode: str | None = None, trace_id: str | None = None) -> dict[str, Any]:
        if agent or agent_key:
            return self._enqueue(kind="file", chat=chat, path=path, client_msg_id=client_msg_id, agent=agent,
                                 agent_key=agent_key, session=session, mode=mode, trace_id=trace_id)
        # 文件气泡在监听眼里是媒体消息，正文多半读不出来；万一读出来就是文件名，也记上。
        self.watcher.note_sent(chat, Path(path).name)
        with self._op, self._one_shot(self.policy.granted, chat, bool(confirm) and caller == HUMAN):
            result = self._require().send_file(chat, path, client_msg_id=client_msg_id or None)
        return result.to_dict()

    def release(self, *, caller: str = AGENT) -> dict[str, Any]:
        return self._require().release()

    # ---- 发送队列（带 agent 身份的两个发送口） ----------------------------------------------

    def _enqueue(self, *, kind: str, chat: str, text: str = "", path: str = "", client_msg_id: str | None = None,
                 agent: str | None = None, agent_key: str | None = None, session: str | None = None,
                 mode: str | None = None, trace_id: str | None = None, caller: str = AGENT) -> dict[str, Any]:
        """验身份、验会话范围、入队，然后按同步/异步决定等不等。

        agent 的身份是归属和配额，不是硬边界；但会话范围是硬的：agent.chats 非空时只能发那里面的。
        全局发送名单/放行照旧要过——队列执行时驱动还会再查一遍（执行时环境可能变了）。
        """
        who = self.agent_store.verify(agent, agent_key)
        name = (chat or "").strip()
        if who.id:
            if not who.allows(name):
                raise NotAllowed(f"agent {who.id} 不允许发这个会话", code="chat_not_granted",
                                 detail={"agent": who.id, "chat": self._name(name)})
            if who.per_minute and self.send_queue.count_since(who.id, 60.0) >= who.per_minute:
                raise OperatorError(f"agent {who.id} 这一分钟发得太多了（上限 {who.per_minute} 条）", code="quota_exceeded",
                                    detail={"window": "minute", "limit": who.per_minute, "agent": who.id})
            if who.per_day and self.send_queue.count_since(who.id, 86400.0) >= who.per_day:
                raise OperatorError(f"agent {who.id} 今天发得太多了（上限 {who.per_day} 条）", code="quota_exceeded",
                                    detail={"window": "day", "limit": who.per_day, "agent": who.id})
        effective_mode = (mode or (who.mode if who.id else "") or "async").strip().lower()
        if effective_mode not in ("sync", "async"):
            raise OperatorError("mode 只能是 sync 或 async", code="bad_params")
        trace = (trace_id or "").strip() or _trace_id()
        self.send_queue.start()  # 幂等：常驻服务在 start() 里已经起过；一次性的命令行进程在这里起
        job, replayed = self.send_queue.submit(chat=name, text=text, kind=kind, path=path, agent=who.id,
                                               session=(session or "").strip(), mode=effective_mode,
                                               client_msg_id=(client_msg_id or "").strip(), trace_id=trace,
                                               detail={"caller": caller})
        if replayed:
            return {"state": job.state, "msg_id": job.msg_id, "trace_id": job.trace_id, "chat": self._name(job.chat),
                    "agent": job.agent, "mode": job.mode, "replayed": True,
                    "note": "这个 client_msg_id 之前收过，不重复发"}
        ack: dict[str, Any] = {"state": QUEUED, "msg_id": job.msg_id, "trace_id": trace, "chat": self._name(name),
                               "agent": who.id, "session": job.session, "mode": effective_mode, "replayed": False,
                               "position": self.send_queue.position(job.msg_id),
                               "note": "消息排队中，请稍等" if effective_mode == "async" else "已入队，等发完回话"}
        if effective_mode == "async":
            return ack
        waited = self.send_queue.wait(job.msg_id)
        if waited is None:  # 不该发生：刚交进去
            return ack
        ack.update({"state": waited.state, "result_state": waited.result_state, "seconds": round(waited.seconds, 2),
                    "reason": waited.reason, "steps": list(waited.steps), "finished": waited.state in TERMINAL})
        if waited.state in TERMINAL:
            ack["note"] = "发完了" if waited.state == "sent" else ("没发出去" if waited.state == "failed" else "结果不明，先 read_chat 看一眼")
        else:
            ack["note"] = "还在队列里，稍后用 wechat_send_result 拿结果"
        return ack

    def _execute_job(self, job: Any) -> dict[str, Any]:
        """队列 worker 干的活：拿微信的大锁，记发件箱，调驱动。在 worker 线程里跑。"""
        from wechat_perception.objc_pool import autorelease as _autorelease

        with _autorelease(), self._op:
            self.stop_token.check()
            if job.kind == "file":
                self.watcher.note_sent(job.chat, Path(job.path).name)
                result = self._require().send_file(job.chat, job.path, client_msg_id=job.client_msg_id or None)
            else:
                self.watcher.note_sent(job.chat, job.text)
                result = self._require().send_text(job.chat, job.text, client_msg_id=job.client_msg_id or None, keep_open=True)
            return result.to_dict()

    def _audit_job_state(self, job: Any, state: str) -> None:
        """队列的每次状态变化进审计：入队 / 开始 / 完成。"""
        action = {QUEUED: "submit", "running": "start", "sent": "finish", "failed": "finish", "unknown": "finish",
                  "rejected": "finish", "canceled": "finish"}.get(state, state)
        self.auditor.record(action, trace_id=job.trace_id, msg_id=job.msg_id, agent=job.agent, session=job.session,
                          chat=job.chat, state=state, text=job.text if state == QUEUED else "",
                          detail={"kind": job.kind, "mode": job.mode, "chars": len(job.text or "")})

    def _notify_send_finished(self, job: Any, result: dict[str, Any]) -> None:
        """发完通知提交者：有订阅方且 agent 对得上活跃订阅者时定向推，否则只在审计里留痕。"""
        gateway = self._gateway
        if gateway is None or not job.agent:
            self.auditor.record("notify_skipped", trace_id=job.trace_id, msg_id=job.msg_id, agent=job.agent,
                              chat=job.chat, state=job.state, detail={"why": "no_gateway" if gateway is None else "no_agent"})
            return
        payload = {"msg_id": job.msg_id, "agent_id": job.agent, "session_id": job.session, "chat": job.chat,
                   "state": job.state, "result_state": job.result_state, "kind": job.kind, "chars": len(job.text or ""),
                   "seconds": round(job.seconds, 2), "ts": round(self._clock(), 3)}
        try:
            answer = self._send_to(gateway, payload, job.agent, type_id=EVENT_TYPE_SEND)
        except Exception as exc:  # noqa: BLE001 - 通知发不出去不影响消息本身
            self.auditor.record("notify_failed", trace_id=job.trace_id, msg_id=job.msg_id, agent=job.agent, chat=job.chat,
                              state=job.state, detail={"error": f"{type(exc).__name__}: {exc}"})
            return
        delivered = answer.get("ok") is not False
        event_id = answer.get("event_id")
        if isinstance(event_id, (int, float)) and not isinstance(event_id, bool) and event_id == 0:
            delivered = False
        detail: dict[str, Any] = {"answer": {key: answer.get(key) for key in ("ok", "error", "event_id", "instance")}}
        if not delivered and str(answer.get("error") or "") == "no_active_instance":
            # 投递按实例 id 定向：agent id 得是引擎里那个实例的 id（或它的唯一前缀），随便起个名字送不到
            detail["hint"] = "agent id 要对上引擎里的实例 id（或其唯一前缀）才收得到；对不上就用 wechat_send_result 查结果"
        self.auditor.record("notify" if delivered else "notify_undelivered", trace_id=job.trace_id, msg_id=job.msg_id,
                            agent=job.agent, chat=job.chat, state=job.state, detail=detail)

    def send_result(self, *, msg_id: str, wait_s: float = 0.0, caller: str = AGENT) -> dict[str, Any]:
        """按 msg_id 查一条发送的现状；wait_s > 0 时等到终态或超时。"""
        ident = (msg_id or "").strip()
        if not ident:
            raise OperatorError("要指定 msg_id", code="bad_params")
        wait_s = max(0.0, min(_float(wait_s, 0.0), 120.0))
        job = self.send_queue.get(ident)
        if job is None:
            raise OperatorError(f"没有这条消息：{ident}", code="not_found")
        if wait_s and job.state not in TERMINAL:
            job = self.send_queue.wait(ident, timeout_s=wait_s) or job
        out = job.to_dict(expose_text=False)
        out["chat"] = self._name(job.chat)
        out["pending"] = job.state not in TERMINAL
        if job.state not in TERMINAL:
            out["position"] = self.send_queue.position(ident)
        return out

    def queue(self, *, limit: int = 20, caller: str = AGENT) -> dict[str, Any]:
        """队列现状：几条在等、最近的记账。"""
        return {"pending": self.send_queue.pending(), "stats": dict(self.send_queue.stats), "recent": self.send_queue.recent(limit=_int(limit, 20) or 20)}

    def audit(self, *, trace_id: str = "", msg_id: str = "", since: int = 0, limit: int = 100,
                  caller: str = AGENT) -> dict[str, Any]:
        expose = caller == HUMAN and self.config.privacy.expose_names
        records = self.auditor.query(trace_id=trace_id, msg_id=msg_id, since=_int(since, 0) or 0,
                                   limit=_int(limit, 100) or 100, expose_names=expose)
        out = []
        for record in records:
            item = dict(record)
            name = str(item.pop("chat_name", "") or "")
            if name and not expose:
                item["chat"] = mask(name)
            out.append(item)
        return {"records": out, "latest_seq": self.auditor.latest_seq}

    # ---- 绑定与 agent（只有人） -------------------------------------------------------------

    def bind(self, *, action: str = "list", chat: str = "", agent: str = "", session: str = "", mode: str = "",
             ref: str = "", caller: str = HUMAN) -> dict[str, Any]:
        if action in ("add", "rm", "list"):
            pass
        if action == "add":
            binding = self.bindings.add(chat=chat, agent=agent, session=session, mode=mode)
            self._sync_event_allowlist()
            self._refresh_pusher()
            return {"binding": binding.to_dict(), "bindings": [item.to_dict() for item in self.bindings.all()]}
        if action == "rm":
            gone = self.bindings.remove(ref or chat)
            self._sync_event_allowlist()
            self._refresh_pusher()
            return {"removed": [item.to_dict() for item in gone], "bindings": [item.to_dict() for item in self.bindings.all()]}
        return {"bindings": [item.to_dict() for item in self.bindings.all()]}

    def agents(self, *, action: str = "list", agent: str = "", chats: list[str] | None = None, mode: str = "",
               per_minute: int | None = None, per_day: int | None = None, enabled: bool | None = None,
               caller: str = HUMAN) -> dict[str, Any]:
        if action == "add":
            record, key = self.agent_store.add(agent, chats=tuple(chats or ()), mode=mode or "async",
                                               per_minute=per_minute or 0, per_day=per_day or 0)
            return {"agent": record.public(), "key": key, "note": "key 只显示这一次，收好；丢了就 rotate"}
        if action == "rotate":
            record, key = self.agent_store.rotate(agent)
            return {"agent": record.public(), "key": key, "note": "旧的 key 立刻失效"}
        if action == "rm":
            record = self.agent_store.remove(agent)
            return {"removed": record.public()}
        if action == "set":
            patch: dict[str, Any] = {}
            if chats is not None:
                patch["chats"] = tuple(chats)
            if mode:
                patch["mode"] = mode
            if per_minute is not None:
                patch["per_minute"] = per_minute
            if per_day is not None:
                patch["per_day"] = per_day
            if enabled is not None:
                patch["enabled"] = enabled
            return {"agent": self.agent_store.set(agent, **patch).public()}
        return {"agents": [item.public() for item in self.agent_store.all()]}

    def _sync_event_allowlist(self) -> None:
        """绑定了的会话自动进事件名单：绑了就说明要收它的消息。

        改的是同一个 ChatPolicy 对象里的 events（不换对象）：监听线程绑着这个对象的方法，
        换对象它还在看旧的。
        """
        names = list(self.config.events.allowlist)
        for chat in self.bindings.chats():
            if chat not in names:
                names.append(chat)
        self.policy.events = replace(self.config.events, allowlist=tuple(names))
        self.watcher.policy = self.policy.events

    # ---- 通用场景兜底（不认识应用：对前台窗口出场景包、按模型的话动手） ----------

    def _scene_tool(self) -> "Scene":
        scene = getattr(self, "_scene", None)
        if scene is None:
            scene = self._scene = Scene(self.home / "scene")
        return scene

    def scene(self, *, caller: str = AGENT, raw: bool = False) -> dict[str, Any]:
        """raw 参数兼容保留（CLI --raw 还在传）；场景包文字已一律明文（12-10 定案：
        包图本身就是明文，清单打码只是恶心模型），掩码纪律只在 wechat_* 专用工具上。"""
        return self._scene_tool().take()

    def enter(self, *, caller: str = AGENT, app: str) -> dict[str, Any]:
        return self._scene_tool().enter(app)

    def click(self, *, caller: str = AGENT, spec: str) -> dict[str, Any]:
        return self._scene_tool().click(spec)

    def type(self, *, caller: str = AGENT, text: str) -> dict[str, Any]:
        return self._scene_tool().type_text(text)

    def key(self, *, caller: str = AGENT, spec: str) -> dict[str, Any]:
        return self._scene_tool().press(spec)

    def scroll(self, *, caller: str = AGENT, clicks: int = 3, at: str | None = None) -> dict[str, Any]:
        return self._scene_tool().scroll(int(clicks), at)

    def drag(self, *, caller: str = AGENT, fr: str, to: str) -> dict[str, Any]:
        return self._scene_tool().drag(fr, to)

    def debug_red(self, *, region: str | None = None, caller: str = HUMAN) -> dict[str, Any]:
        return self._require().perceiver.cv_backend().debug_red(region)

    def debug_ocr(self, *, region: str | None = None, box: list[float] | None = None, caller: str = HUMAN) -> dict[str, Any]:
        fractions = tuple(float(v) for v in box) if box else None
        return self._require().perceiver.cv_backend().ocr_lines(region, fractions)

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

    def stop(self, *, reason: str = "", caller: str = HUMAN) -> dict[str, Any]:
        self.stop_token.request(reason)
        return {"stopped": True, "reason": reason}

    def resume(self, *, caller: str = HUMAN) -> dict[str, Any]:
        self.stop_token.clear()
        return {"stopped": False}

    # ---- 内部 --------------------------------------------------------------------------------

    def _require(self) -> WeChatDriver:
        if self._driver is None:
            self._driver = self._factory(self.policy, self.quota, self.stop_token, self.send_log, self.tracer)
        return self._driver

    @staticmethod
    def _unread_signal(row) -> int:
        """行信号量：树给的未读数优先；树不给数时看红点标记。未读数即未读条数（预览变化不重复计）。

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

    def _expose(self, event: dict[str, Any]) -> dict[str, Any]:
        if self._may_see(str(event.get("chat") or "")):
            return event
        hidden = mask(str(event.get("chat") or ""))
        return {**event, "chat": hidden, "sender": "", "text": mask(str(event.get("text") or "")), "preview": ""}

    def _may_see(self, chat: str | None) -> bool:
        return bool(chat) and (self.config.privacy.expose_names or self.policy.decide_read(chat) == ALLOW)

    def _name(self, chat: str | None) -> str | None:
        if chat is None:
            return None
        return chat if self._may_see(chat) else mask(chat)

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

    def _save_grants(self) -> None:
        payload = {"chats": sorted(self.policy.granted)}
        self.config.grants_path.parent.mkdir(parents=True, exist_ok=True)
        self.config.grants_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.chmod(self.config.grants_path, 0o600)

    # ---- 生命周期 ----------------------------------------------------------------------------

    def start(self, *, sink: Any = None) -> dict[str, Any]:
        """常驻服务启动。带了订阅方（引擎凭据或 webhook）就监控（盯消息、推过去）；没带就是待命，只应付认读和操作。"""
        if self._keeper is None:
            self._keep.clear()
            self._keeper = threading.Thread(target=self._maintenance_loop, name="deskop-maintenance", daemon=True)
            self._keeper.start()
        self.send_queue.start()  # 发送队列的 worker：入队就能发，不依赖有没有开监控
        if sink is not None:
            return self._start_monitoring(sink)
        return {"monitoring": False, "origin": "", "gateway": "", "note": self._monitor_note}

    def close(self) -> None:
        self._keep.set()
        if self._keeper is not None:
            self._keeper.join(timeout=2.0)
            self._keeper = None
        with self._monitor_lock:
            self._stop_monitoring()
        self.send_queue.stop()
        self.lock.release()

    # ---- 监控：盯消息、推给订阅方（选接） ----------------------------------------------------

    def monitor_on(self, *, url: str = "", token: str = "", origin: str = "", kind: str = "engine",
                   secret: str = "", caller: str = HUMAN) -> dict[str, Any]:
        """开始监控：盯事件名单里的会话，来了消息就推给订阅方。监控是选接的——不接它，工具照常能用。

        kind=webhook：最通用的订阅，对方给一个收事件的 API 就行（我们只推元数据）。
        kind=engine：对接引擎的适配器；没带令牌就向引擎登记换一把。
        只有能以人的身份调的那一方开得了：人在命令行里（deskop monitor on），或者托管的那个进程转交给待命服务。
        人自己开的记在状态目录里，服务重启后接着监控；托管转交的不记，跟着对接方走。
        """
        origin = origin if origin in ORIGINS else "manual"
        if origin == "handover" and self._monitor_origin == "env":
            raise OperatorError("这个服务本身就是托管启动的，不接转交", code="already_managed")
        if kind == "webhook":
            url = normalize_url(url)
            if not url:
                raise OperatorError("webhook 订阅要给收事件的地址（--webhook URL）", code="bad_params")
            sink = WebhookSink(url, secret=(secret or "").strip(), origin=origin)
        else:
            token = (token or "").strip()
            if token:
                sink = Gateway(url=normalize_url(url) or DEFAULT_GATEWAY, token=token, origin=origin)
            else:
                url = normalize_url(url) or DEFAULT_GATEWAY
                try:
                    sink = replace(self._registrar(url), origin=origin)
                except GatewayError as exc:
                    raise OperatorError(str(exc), code="gateway_unavailable") from exc
        if origin == "manual":
            save_sink(self.home, sink)
        return self._start_monitoring(sink)

    def monitor_off(self, *, origin: str = "", caller: str = HUMAN) -> dict[str, Any]:
        """停止监控：不盯了、不推了，常驻服务接着待命。origin 不空时只收回那一路开的监控，别路开的不动。"""
        with self._monitor_lock:
            if origin and (not self._watching or self._monitor_origin != origin):
                return {"monitoring": self._watching, "changed": False, "origin": self._monitor_origin}
            was = self._monitor_origin
            self._stop_monitoring(note="监控没开：不盯微信消息。")
            if not origin:
                clear_sink(self.home)  # 人说了停：服务重启后也不要自己再开
        return {"monitoring": False, "changed": bool(was), "origin": ""}

    def _start_monitoring(self, sink: Any) -> dict[str, Any]:
        with self._monitor_lock:
            self._stop_monitoring()
            if self._send_event is None or self._send_to is None:
                sink_send, sink_send_to = senders_for(sink)
                self._send_event = self._send_event or sink_send
                self._send_to = self._send_to or sink_send_to
            self._gateway, self._monitor_origin, self._monitor_note = sink, sink.origin, ""
            self._pusher = self._build_pusher(sink)
            self._watching = True
            self._events_until = self._monotonic() + ACTIVE_AFTER_EVENTS_S  # 刚开始盯：先按快的来一阵，不等有人来取事件
            self.watcher.start()
            self._pusher.start()
        logger.info("monitor on origin=%s sink=%s routed=%s", sink.origin, sink.url, isinstance(self._pusher, RoutedPusher))
        return {"monitoring": True, "origin": sink.origin, "kind": getattr(sink, "kind", "engine"), "gateway": sink.url,
                "event_type": EVENT_TYPE, "chats": self._event_chats()}

    def _build_pusher(self, sink: Any) -> EventPusher | RoutedPusher:
        """有绑定就按绑定定向投（每个 agent 各自记进度）；没有绑定就是老行为：一条广播。"""
        if not self.bindings.all():
            return EventPusher(self.inbox, sink, send=self._send_event, on_rejected=self._note_rejected,
                               clock=self._clock, state_path=self.config.push_path)
        return RoutedPusher(self.inbox, sink, self.bindings, send=self._send_event, send_to=self._send_to,
                            on_rejected=self._note_rejected, clock=self._clock,
                            on_delivered=self._note_delivered, on_undelivered=self._note_undelivered,
                            state_path=self.config.deliveries_path)

    def _refresh_pusher(self) -> None:
        """绑定变了：监控开着就换一个按新绑定走的推送线程（各自的进度都在文件里，不丢）。"""
        with self._monitor_lock:
            if not self._watching or self._gateway is None:
                return
            old, self._pusher = self._pusher, None
            if old is not None:
                self._last_pusher = dict(old.stats)
                old.stop()
            self._pusher = self._build_pusher(self._gateway)
            self._pusher.start()

    def _event_chats(self) -> list[str]:
        names = list(self.config.events.allowlist)
        for chat in self.bindings.chats():
            if chat not in names:
                names.append(chat)
        return names

    def _note_delivered(self, event: Any, target: Any) -> None:
        """投出去了，记审计：谁的哪条消息投给了哪个 agent 的哪个 session。"""
        extra = target.extra or {}
        agent = str(extra.get("agent_id") or (target.key if target.key != "*" else ""))
        self.auditor.record("deliver", agent=agent, session=str(extra.get("session_id") or ""),
                            chat=str(getattr(event, "chat", "") or ""), event_seq=getattr(event, "seq", None),
                            state="delivered")

    def _note_undelivered(self, event: Any, target: Any, answer: dict[str, Any]) -> None:
        extra = target.extra or {}
        self.auditor.record("deliver_undelivered", agent=str(extra.get("agent_id") or ""),
                            session=str(extra.get("session_id") or ""), chat=str(getattr(event, "chat", "") or ""),
                            event_seq=getattr(event, "seq", None), state="undelivered",
                            detail={"answer": {key: answer.get(key) for key in ("ok", "error", "event_id")}})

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
        """慢循环，常驻期间一直在：监控被引擎拒收后收干净。"""
        while not self._keep.wait(MAINTENANCE_S):
            try:
                pusher = self._pusher
                if pusher is not None and pusher.rejected and not self._watching:
                    with self._monitor_lock:
                        pusher.stop()
                        self._last_pusher = dict(pusher.stats)
                        self._pusher, self._gateway, self._monitor_origin = None, None, ""
            except Exception:  # noqa: BLE001 - 维护循环不能死
                logger.exception("后台维护出了意外")
