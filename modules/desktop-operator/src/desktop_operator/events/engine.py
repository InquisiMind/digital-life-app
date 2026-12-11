"""对接 digital-life 这类引擎的订阅适配器：拿凭据、按引擎的网关契约推事件。

这是可插拔运输里「刚好对接了引擎」的那一份。对接由引擎侧完成，模块不主动找引擎：
- 引擎托管启动常驻服务时经环境变量注入：DL_MODULE_TOKEN、DL_GATEWAY_URL。带着令牌启动 = 监控。
- 人自己开监控（deskop monitor on --gateway）：向引擎登记换来令牌，记在状态目录的
  gateway.json 里，服务重启后还在。

对模块其余部分，这里只是 push / push_to 两个回调加一个带 url/origin 的对象——
推送线程（pusher.py）按 transport.py 的三态契约办事，不知道对面是引擎。

引擎的回话分四种：
- 收下了（2xx，回话里 event_id 非零）。
- 拒收（401、403、404、422）：令牌不对、模块被停用、这个事件类型没登记或没授权、数据不合格。
  再推也没用，监控停下，原因留给 deskop status。
- 这会儿不行（连不上、429、5xx）：过一会儿接着推，事件留在收件箱里不丢。
- 没人收（409）：没有订阅这个类型的实例在线。这一条跳过，不堵着后面的。
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from desktop_operator.events.transport import (
    BROADCAST,
    EVENT_TYPE,
    EVENT_TYPE_SEND,
    Rejected,
    SinkError,
    Unreachable,
    normalize_url,
)

MODULE_ID = "deskop"
DEFAULT_GATEWAY = "http://127.0.0.1:8642"
"""引擎适配器的默认地址，只在对接引擎时用（别的运输不走这里）。别的环境用 DL_GATEWAY_URL
或 deskop monitor on --gateway 指定。"""
EVENTS_PATH = "/module-gateway/v1/events"
TOKEN_ENV = "DL_MODULE_TOKEN"
URL_ENV = "DL_GATEWAY_URL"
ORIGINS = ("env", "handover", "manual")
"""监控是谁开的：引擎托管启动时给的；托管的那个进程转交给待命服务的；人在命令行里开的。"""
REJECTED_STATUSES = (401, 403, 404, 422)
NOBODY_STATUSES = (409,)

GatewayError = SinkError
"""旧名字。错误类的根在 transport.py。"""

FALLBACK_EVENT = {
    "id": EVENT_TYPE, "display_name": "微信来消息",
    "payload_schema": {"kind": "string", "chat": "string", "sender": "string", "text": "string", "preview": "string",
                       "seq": "integer", "ts": "number"},
    "wake_prompt": "微信「{chat}」来消息了：{text}",
    "note": "这是事件名单里的会话发来的。先判断要不要回、该不该由你来回；要回就用 wechat_send_message，拿不准就告诉用户。",
}
"""找不到模块目录里的 events.yaml 时的退路。内容和那一份保持一致。"""


@dataclass(frozen=True)
class Gateway:
    """往哪个引擎推、用什么身份。token 是密钥：不进日志、不进给智能体看的结果。"""

    url: str
    token: str
    origin: str = "env"

    @property
    def kind(self) -> str:
        return "engine"

    @property
    def events_url(self) -> str:
        return self.url + EVENTS_PATH

    def push(self, payload: dict[str, Any], *, timeout_s: float = 10.0) -> dict[str, Any]:
        """订阅方形状的回调：广播。推送线程只认这两个方法，不认识对面是引擎。"""
        return push_event(self, payload, timeout_s=timeout_s)

    def push_to(self, payload: dict[str, Any], target: str, *, type_id: str = EVENT_TYPE,
                timeout_s: float = 10.0) -> dict[str, Any]:
        """订阅方形状的回调：定向给一个实例（agent id，引擎按 id 或前缀找）。"""
        return push_event_to(self, payload, target, type_id=type_id, timeout_s=timeout_s)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Gateway | None":
        token = str((data or {}).get("token") or "").strip()
        if not token:
            return None
        return cls(url=normalize_url(str((data or {}).get("url") or "")) or DEFAULT_GATEWAY,
                   token=token, origin=str(data.get("origin") or "manual"))


def from_env(environ: dict[str, str] | None = None) -> Gateway | None:
    """引擎托管启动时给的凭据。没有令牌就不是监控模式，返回 None（待命）。"""
    env = os.environ if environ is None else environ
    token = (env.get(TOKEN_ENV) or "").strip()
    if not token:
        return None
    return Gateway(url=normalize_url(env.get(URL_ENV) or "") or DEFAULT_GATEWAY, token=token, origin="env")


# ---- 订阅凭据落盘：gateway.json 存任何一种订阅方（kind 分流） -------------------------------


def sink_path(home: Path) -> Path:
    return Path(home) / "gateway.json"


def save_sink(home: Path, sink: Any) -> None:
    path = sink_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(sink.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def load_sink(home: Path) -> Any:
    """人自己开监控时记下的订阅方。没有 kind 字段的老文件按引擎凭据读（向后兼容）。"""
    try:
        data = json.loads(sink_path(home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if str(data.get("kind") or "engine") == "webhook":
        from desktop_operator.events.transport import WebhookSink

        return WebhookSink(normalize_url(str(data.get("url") or "")), secret=str(data.get("secret") or ""),
                           origin=str(data.get("origin") or "manual"))
    return Gateway.from_dict(data)


def clear_sink(home: Path) -> None:
    try:
        sink_path(home).unlink()
    except FileNotFoundError:
        pass


# ---- 推事件 ----------------------------------------------------------------------------------


def push_event(gateway: Gateway, payload: dict[str, Any], *, timeout_s: float = 10.0) -> dict[str, Any]:
    """推一条事件（广播给所有订阅了这个类型的实例）。收下了返回引擎的回话（至少带 ok）；
    没人收（409）返回 ok 为假的回话，不抛。拒收抛 Rejected，这会儿不行抛 Unreachable。"""
    return _post(gateway, EVENT_TYPE, payload, BROADCAST, timeout_s=timeout_s)


def push_event_to(gateway: Gateway, payload: dict[str, Any], instance: str, *, type_id: str = EVENT_TYPE,
                  timeout_s: float = 10.0) -> dict[str, Any]:
    """推给指定的一个实例（instance 填 agent id，引擎按 id 或前缀找活跃实例）。

    和广播同一种回话：收下 201（回话里 event_id 非零），没人收 409（no_active_instance /
    rejected_by_pipeline），拒收抛 Rejected，连不上抛 Unreachable。
    注意：定向投递也要过实例的订阅闸——实例没订阅这个类型时引擎回 409 rejected_by_pipeline，
    不是 201。所以调用方不能把 201 当唯一「送到」的依据，要同时看 event_id。
    """
    return _post(gateway, type_id, payload, instance or BROADCAST, timeout_s=timeout_s)


def _post(gateway: Gateway, type_id: str, payload: dict[str, Any], instance: str, *, timeout_s: float) -> dict[str, Any]:
    body = json.dumps({"type": type_id, "payload": payload, "instance": instance}, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(  # noqa: S310 - 地址是本机引擎的网关，不是用户数据
        gateway.events_url, data=body, method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {gateway.token}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as response:  # noqa: S310
            return _answer(response.read())
    except urllib.error.HTTPError as exc:
        answer = _read_error(exc)
        if exc.code in NOBODY_STATUSES:
            return answer  # 没人收（没有订阅的实例在线）：这一条跳过，不算失败
        raise _http_error(exc.code, answer, gateway.url) from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise Unreachable(f"连不上引擎网关（{gateway.url}）：{exc}", code="unreachable") from exc


def _read_error(exc: urllib.error.HTTPError) -> dict[str, Any]:
    try:
        return _answer(exc.read())
    except Exception:  # noqa: BLE001 - 读不出回话就只按状态码说
        return {}


def _answer(raw: bytes) -> dict[str, Any]:
    data = json.loads(raw or b"{}")
    return data if isinstance(data, dict) else {"ok": True}


def _http_error(status: int, answer: dict[str, Any], url: str) -> SinkError:
    reason = str(answer.get("error") or "")
    tag = f"HTTP {status}" + (f" {reason}" if reason else "")
    if status in REJECTED_STATUSES:
        return Rejected(f"引擎拒收：{_reason(status, reason)}（{tag}）", code=f"http_{status}", status=status)
    return Unreachable(f"引擎网关这会儿不行（{url}，{tag}）", code=f"http_{status}", status=status)


def _reason(status: int, reason: str) -> str:
    return {
        401: "令牌无效，被撤销或轮换过了",
        403: "模块被停用，或者这个事件类型没授权",
        404: "引擎里没有登记这个事件类型，先在模块中心从目录安装本模块",
        422: "事件的内容不合格，这是模块自己的毛病，要改代码",
    }.get(status, reason)


# ---- 自管监控：向引擎登记 ----------------------------------------------------------------------


def register(url: str, *, timeout_s: float = 10.0) -> Gateway:
    """向引擎登记本模块，换一把令牌（deskop monitor on --gateway 不带令牌时用）。引擎里已经登记过就轮换。"""
    url = normalize_url(url) or DEFAULT_GATEWAY
    listing = _call("GET", url + "/api/modules", timeout_s=timeout_s)
    known = any(str(rec.get("id") or rec.get("name") or "") == MODULE_ID for rec in listing.get("modules") or [])
    answer = _call("POST", f"{url}/api/modules/{MODULE_ID}/rotate" if known else url + "/api/modules",
                   body=None if known else declaration(), timeout_s=timeout_s)
    token = str(answer.get("token") or "")
    if not token:
        raise SinkError(f"引擎没有给令牌（{url}）", code="no_token")
    return Gateway(url=url, token=token, origin="manual")


def _call(method: str, url: str, *, body: dict[str, Any] | None = None, timeout_s: float) -> dict[str, Any]:
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=data, method=method,  # noqa: S310 - 本机引擎的管理接口
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as response:  # noqa: S310
            return _answer(response.read())
    except urllib.error.HTTPError as exc:
        answer = _read_error(exc)
        if exc.code in (401, 403, 404):
            raise Rejected(f"引擎的管理接口拒绝（HTTP {exc.code} {answer.get('error', '')}）".rstrip(), code=f"http_{exc.code}",
                           status=exc.code) from exc
        raise Unreachable(f"引擎的管理接口这会儿不行（{url}，HTTP {exc.code}）", code=f"http_{exc.code}", status=exc.code) from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise Unreachable(f"连不上引擎（{url}）：{exc}", code="unreachable") from exc


def declaration() -> dict[str, Any]:
    """自管监控时登记用的最小声明：模块是谁、哪一个事件类型。内容和模块目录里的 module.yaml、events.yaml 是同一份。"""
    root = Path(__file__).resolve().parents[3]
    manifest = _yaml(root / "module.yaml")
    kinds = [{"id": type_id, **(definition or {})} for type_id, definition in (_yaml(root / "events.yaml").get("event_types") or {}).items()]
    return {
        "name": MODULE_ID,
        "author": str(manifest.get("author") or ""),
        "version": str(manifest.get("version") or ""),
        "description": str(manifest.get("description") or ""),
        "events": kinds or [dict(FALLBACK_EVENT)],
        "rate_limit": int((manifest.get("auth") or {}).get("rate_limit") or 60),
    }


def _yaml(path: Path) -> dict[str, Any]:
    try:
        import yaml

        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - 没装 yaml、文件不在、读不通：都按"没有"处理，退到内置的那一份
        return {}
    return data if isinstance(data, dict) else {}
