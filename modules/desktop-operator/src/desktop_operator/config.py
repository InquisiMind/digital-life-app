"""配置：一个 JSON 文件，外加目录位置。所有会带来副作用的开关都在这里，默认值取最克制的那一档。"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

FILE_TRANSFER = "文件传输助手"
"""微信里人人都有、只连着自己手机的会话。默认只允许对它动手。"""


@dataclass(frozen=True)
class SendPolicy:
    """发消息的口子。allowlist 里的会话直接发；外面的按 mode：assist 返回"要人放行"，deny 直接拒绝。"""

    allowlist: tuple[str, ...] = (FILE_TRANSFER,)
    mode: str = "assist"
    per_chat_min_interval_s: float = 3.0
    per_minute: int = 10
    per_hour: int = 60
    per_day: int = 200
    fallback_command_return: bool = True
    """回车没发出去时，退一步试 ⌘回车。"""


@dataclass(frozen=True)
class EventPolicy:
    """入站事件。只对 allowlist 里的会话生成事件，别的会话只计数。"""

    allowlist: tuple[str, ...] = (FILE_TRANSFER,)
    poll_interval_s: float = 0.5
    debounce_s: float = 1.5
    max_pending: int = 500


@dataclass(frozen=True)
class ForegroundPolicy:
    """切会话要让微信到前台一两秒。只有用户一段时间没碰键盘鼠标时才动；allowed 为 False 时完全不抢前台。"""

    allowed: bool = True
    idle_keyboard_s: float = 1.2
    """停键多久算「停手」。3 秒时人打字的句间停顿根本够不着门槛；1.5 秒在你连续打字时
    也会让发送干等十几秒（12-09 实测 21.9s 里 18s 是等空档），1.2 秒是你拍板的时效点。"""
    idle_mouse_s: float = 0.5
    idle_wait_timeout_s: float = 12.0
    """等停手空档的上限。等不到就不抢前台、快速报「你正忙」，调用方可稍后重试
    （12-09 你拍板：从 60 秒压到 12 秒，宁可快速失败也不让你干等）。"""


@dataclass(frozen=True)
class AppsPolicy:
    """微信之外的应用。allowlist（名字或 bundle id）里的可以启动、退出；按菜单项默认一律要人来，menu 为真时名单里的也可以。"""

    allowlist: tuple[str, ...] = ()
    menu: bool = False


@dataclass(frozen=True)
class PrivacyPolicy:
    """输出里给不给原文。expose_names 为 False 时，白名单外的会话名一律掩码。"""

    expose_names: bool = False
    trace_text: bool = False


@dataclass(frozen=True)
class VisionPolicy:
    """视觉模型（OpenAI 兼容的 chat/completions + 图片输入）。搜索下拉里"选哪条是
    目标会话"这类看图判断交给它；三项任一缺省 = 不用视觉模型，走 OCR 规则兜底。"""

    base_url: str = ""
    api_key: str = ""
    model: str = ""
    options_json: str = ""
    """随请求附带的额外字段（JSON 文本）。智谱的思考模型要给 {"thinking": {"type": "disabled"}}，不然思考吃光输出。"""


@dataclass(frozen=True)
class Config:
    home: Path = field(default_factory=lambda: default_home())
    send: SendPolicy = field(default_factory=SendPolicy)
    events: EventPolicy = field(default_factory=EventPolicy)
    foreground: ForegroundPolicy = field(default_factory=ForegroundPolicy)
    privacy: PrivacyPolicy = field(default_factory=PrivacyPolicy)
    apps: AppsPolicy = field(default_factory=AppsPolicy)
    vlm: VisionPolicy = field(default_factory=VisionPolicy)
    auto_release_s: float = 120.0
    """切到别的会话后，多少秒没再操作就切回用户原来开着的那个（要等用户停手）。0 表示不自动切回，只认显式的 release。"""

    @property
    def config_path(self) -> Path:
        return self.home / "config.json"

    @property
    def stop_path(self) -> Path:
        return self.home / "STOP"

    @property
    def lock_path(self) -> Path:
        return self.home / "wechat.lock"

    @property
    def socket_path(self) -> Path:
        return socket_path()

    @property
    def inbox_path(self) -> Path:
        return self.home / "inbox.jsonl"

    @property
    def push_path(self) -> Path:
        """事件推给引擎推进到哪儿了（push.json）。服务重启后接着推，不重发。"""
        return self.home / "push.json"

    @property
    def sends_path(self) -> Path:
        return self.home / "sends.jsonl"

    @property
    def trace_path(self) -> Path:
        return self.home / "trace.jsonl"

    @property
    def grants_path(self) -> Path:
        return self.home / "grants.json"

    def load(self) -> "Config":
        """读 home 下的 config.json 叠在默认值上。没有文件、文件坏了都退回默认值。"""
        path = self.config_path
        if not path.is_file():
            return self
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return self
        if not isinstance(data, dict):
            return self
        return self.overlay(data)

    def overlay(self, data: dict) -> "Config":
        """把一段字典（键就是各字段的名字）叠到当前配置上。不认识的键忽略。"""

        def merge(current, patch):
            if not isinstance(patch, dict):
                return current
            names = {f for f in getattr(current, "__dataclass_fields__", {})}
            values = {}
            for key, value in patch.items():
                if key not in names:
                    continue
                if isinstance(value, list) and key.endswith("allowlist"):
                    value = tuple(str(v) for v in value)
                values[key] = value
            return replace(current, **values) if values else current

        return replace(
            self,
            send=merge(self.send, data.get("send")),
            events=merge(self.events, data.get("events")),
            foreground=merge(self.foreground, data.get("foreground")),
            privacy=merge(self.privacy, data.get("privacy")),
            apps=merge(self.apps, data.get("apps")),
            vlm=merge(self.vlm, data.get("vlm")),
            **({"auto_release_s": float(data["auto_release_s"])} if "auto_release_s" in data else {}),
        )

    def to_dict(self) -> dict:
        out = asdict(self)
        out["home"] = str(self.home)
        for section in ("send", "events", "apps"):
            out[section]["allowlist"] = list(out[section]["allowlist"])
        return out


def default_home() -> Path:
    """状态目录。环境变量 DESKOP_HOME 优先；macOS 上放在 Application Support，别处放在 XDG state home。"""
    env = os.environ.get("DESKOP_HOME")
    if env:
        return Path(env).expanduser()
    if os.uname().sysname == "Darwin":
        return Path.home() / "Library" / "Application Support" / "desktop-operator"
    base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    return Path(base) / "desktop-operator"


def user_temp_dir() -> str:
    """系统分给这个用户的临时目录。

    故意不读环境变量 TMPDIR：宿主拉起子进程（比如 MCP 服务）时给的环境里常常没有它，两边就会算出不同的路径，
    一边以为常驻服务没在跑。macOS 上问系统（getconf），别的平台退回 tempfile 的判断。
    """
    if os.uname().sysname == "Darwin":
        try:
            out = subprocess.run(["/usr/bin/getconf", "DARWIN_USER_TEMP_DIR"], capture_output=True, text=True, timeout=5, check=False).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            out = ""
        if out.startswith("/") and os.path.isdir(out):
            return out.rstrip("/") or "/"
    return tempfile.gettempdir()


def socket_path() -> Path:
    """本地接口的套接字文件。按用户区分；路径必须短（上限 104 字节），所以不放状态目录里。"""
    path = Path(user_temp_dir()) / f"deskop-{os.getuid()}.sock"
    if len(os.fsencode(str(path))) >= 100:
        path = Path(tempfile.gettempdir()) / f"deskop-{os.getuid()}.sock"
    return path
