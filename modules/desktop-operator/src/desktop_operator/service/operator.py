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
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from desktop_operator import __version__
from desktop_operator.apps.wechat.driver import WeChatDriver
from desktop_operator.config import Config
from desktop_operator.errors import NotAllowed, OperatorError
from desktop_operator.safety.policy import ALLOW, ChatPolicy, Quota, mask, text_hash
from desktop_operator.safety.state import ExclusiveLock, SendLog, StopToken, Tracer

logger = logging.getLogger(__name__)


def _int(value: Any, default: int | None = None) -> int | None:
    """命令行给的是字符串，MCP 给的是数：都收。"""
    if value is None or value == "":
        return default
    return int(value)


VERSION = __version__
HUMAN = "human"
"""命令行里敲命令的人。名单外的会话，他带 confirm 才能动；放行（allow）也只有他能做。"""

AGENT = "agent"
"""智能体（经 MCP）。只能在名单里动，名单外一律返回"要人放行"，confirm 参数对它不起作用。"""

WECHAT_METHODS = frozenset({"sessions", "read_chat", "send_message", "send_file", "release", "allow", "disallow"})
UNLOCKED = frozenset({"ping"})
# ping 免锁：它只是探活，掺进操作队列就会排在十几秒的发送后面，把 CLI 的「服务在不在」
# 探测整个拖死（12-09 实测：CLI 反复报「另一个进程正占着」的真身）
"""不碰微信的操作不用占微信的锁。"""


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
                         "同一个 client_msg_id 只发一次。切换会话要等用户停手，微信会到前台一两秒。",
                         {"chat": "会话名", "text": "消息全文", "client_msg_id": "调用方生成的去重编号",
                          "keep_open": "兼容保留，已不起作用", "confirm": "只有人（命令行）带它才有用"}),
    "send_file": Tool("往一个会话发一个本地文件（图片也走这里，微信按内容自己定型）。三态结果同 send_message；"
                      "同一个 client_msg_id 只发一次——文件重发就是重复文件。路径必须是本机存在的普通文件。",
                      {"chat": "会话名", "path": "文件的绝对路径", "client_msg_id": "调用方生成的去重编号",
                       "confirm": "只有人（命令行）带它才有用"}, side_effect=True),
    "release": Tool("把我们切过去的会话切回用户原来开着的那个（要等用户停手）。", {}, side_effect=True),
    "clear_draft": Tool("（只有人）清空当前输入框里的草稿。框里可能是没发出去的话，智能体不能清；只清现在开着的会话的输入框，不切会话。",
                        {}, human_only=True, side_effect=True),
    "debug_red": Tool("（只有人）诊断：看一个布局区域里红色连通块在哪，排角标探针用的。", {"region": "布局区域名；省略=整窗"}, human_only=True),
    "debug_ocr": Tool("（只有人）诊断：截一帧，读一个布局区域的原始识别行（每行的文字、位置比例）。排 CV 版式用的，只读。",
                      {"region": "布局区域名（list/search/chat/title/input…）；省略=整窗",
                       "box": "窗口比例框 [x, y, w, h]，排没进档的区域用"}, human_only=True),
    "allow": Tool("（只有人）放行一个名单外的会话，记在状态目录里，重启后还在。", {"chat": "会话名，或它的掩码 S(长度#哈希)"}, human_only=True),
    "disallow": Tool("（只有人）收回放行。", {"chat": "会话名"}, human_only=True),
    "stop": Tool("（只有人）急停：之后所有会动应用的操作都拒绝，只读的照常。", {"reason": "原因"}, human_only=True),
    "resume": Tool("（只有人）解除急停。", {}, human_only=True),
    "ping": Tool("服务在不在。", {}),
}

DriverFactory = Callable[[ChatPolicy, Quota, StopToken, SendLog, Tracer], WeChatDriver]


class Operator:
    """流程、安全收在一起。测试里塞进假的流程对象和假的机器事实，不碰任何 macOS 框架。"""

    def __init__(self, config: Config, *, driver_factory: DriverFactory, facts: Callable[[], dict[str, Any]] | None = None,
                 read_idle: Callable[[], tuple[float | None, float | None]] | None = None, clock: Callable[[], float] = time.time) -> None:
        self.config = config
        self.home = Path(config.home)
        self._factory = driver_factory
        self._facts = facts or (lambda: {})
        self._read_idle = read_idle or (lambda: (None, None))
        self._clock = clock
        self.policy = ChatPolicy(send=config.send)
        self.stop_token = StopToken(config.stop_path)
        self.quota = Quota(config.send, clock=clock)
        self.send_log = SendLog(config.sends_path, clock=clock)
        self.tracer = Tracer(config.trace_path, include_text=config.privacy.trace_text, clock=clock)
        self.lock = ExclusiveLock(config.lock_path)
        self._driver: WeChatDriver | None = None
        self._op = threading.RLock()
        self._started = clock()
        self._load_grants()
        stamps, last = self.send_log.stamps()
        self.quota.restore(stamps, last)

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
            "granted": sorted(self.policy.granted),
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
        known = self.send_log.sent_hashes(since=self._clock() - 86400) if self.send_log is not None else {}
        for message in tail["messages"]:
            if message.get("role") is None and message.get("kind") == "text" and text_hash(message.get("text") or "") in known:
                message["role"], message["role_source"] = "right", "outbox"
        tail["role_source"] = "pixels" if framed else "none"
        return tail

    # ---- 写 ----------------------------------------------------------------------------------

    def send_message(self, *, chat: str, text: str, client_msg_id: str | None = None, keep_open: bool = True,
                     confirm: bool = False, caller: str = AGENT) -> dict[str, Any]:
        with self._one_shot(self.policy.granted, chat, bool(confirm) and caller == HUMAN):
            result = self._require().send_text(chat, text, client_msg_id=client_msg_id or None, keep_open=bool(keep_open))
        return result.to_dict()

    def send_file(self, *, chat: str, path: str, client_msg_id: str | None = None,
                  confirm: bool = False, caller: str = AGENT) -> dict[str, Any]:
        with self._one_shot(self.policy.granted, chat, bool(confirm) and caller == HUMAN):
            result = self._require().send_file(chat, path, client_msg_id=client_msg_id or None)
        return result.to_dict()

    def release(self, *, caller: str = AGENT) -> dict[str, Any]:
        return self._require().release()

    def clear_draft(self, *, caller: str = HUMAN) -> dict[str, Any]:
        return self._require().clear_draft()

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

    def close(self) -> None:
        self.lock.release()
