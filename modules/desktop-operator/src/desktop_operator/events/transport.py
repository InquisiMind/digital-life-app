"""事件投递的中立契约：订阅方给一个收事件的 API，模块把元数据推过去。

模块对外只有两种关系：工具调用（操作入，MCP/CLI），和事件订阅（事件出）。订阅的
运输方式是可插拔的——本文件只定义契约和最通用的一种（webhook），对接哪一个宿主、
宿主给什么地址，都是配置的事（engine.py 是「对接了 digital-life」时的那一份适配器）。

推送线程（pusher/delivery）不认识任何具体订阅方，只拿两个回调：

    send(sink, payload)                      # 广播
    send_to(sink, payload, target, *, type_id)   # 定向给一个订阅者

回话统一三态，调用方（pusher）照着办：
- ok=True：订阅方收下了。
- ok=False（不抛）：这会儿没人收（订阅方明说没有在线的订阅者）。这一条跳过，不堵后面。
- 抛 Rejected：对方拒收且再推也没用（凭据不对、类型没登记）。推送线程自己收摊。
- 抛 Unreachable：这会儿不行（连不上、限速、5xx）。事件留在收件箱，稍后补推。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any

EVENT_TYPE = "deskop.wechat_message"
EVENT_TYPE_SEND = "deskop.send_finished"
"""一条消息发完（或确定没发成）后，通知提交它的那个 agent。"""

BROADCAST = "*"
"""target 填它：广播给所有订阅了这个类型的订阅方，模块不记具体编号。"""

NOBODY_STATUSES = (404, 410)
"""对方明说没有这个接收点：这一条跳过。"""


class SinkError(Exception):
    """投递出了错。code 说清是哪一种。"""

    def __init__(self, message: str, *, code: str = "sink_error", status: int | None = None) -> None:
        super().__init__(message)
        self.code, self.status = code, status


class Rejected(SinkError):
    """对方拒收，再推也没用：凭据无效、订阅点不存在、内容不合格。"""


class Unreachable(SinkError):
    """这会儿推不过去：连不上、限速、对方自己出了错。稍后再试。"""


class WebhookSink:
    """最通用的订阅方：一个 URL。事件以 JSON POST 过去，只带元数据。

    请求体：{"type": 事件类型, "payload": {chat, sender, text, preview, seq, ts, …}, "target": 订阅者}
    鉴权：配置了 secret 时带 `Authorization: Bearer <secret>`。
    回话按 HTTP 状态码判：2xx 收下；404/410 没人；401/403/422 拒收（停下）；其余和连不上都是稍后重试。
    """

    def __init__(self, url: str, *, secret: str = "", origin: str = "manual", timeout_s: float = 10.0) -> None:
        self.url = (url or "").strip()
        self.secret = secret
        self.origin = origin

    @property
    def kind(self) -> str:
        return "webhook"

    def to_dict(self) -> dict[str, Any]:
        return {"kind": "webhook", "url": self.url, "secret": self.secret, "origin": self.origin}

    def push(self, payload: dict[str, Any], *, timeout_s: float = 10.0) -> dict[str, Any]:
        return self.deliver(EVENT_TYPE, payload, BROADCAST, timeout_s=timeout_s)

    def push_to(self, payload: dict[str, Any], target: str, *, type_id: str = EVENT_TYPE,
                timeout_s: float = 10.0) -> dict[str, Any]:
        return self.deliver(type_id, payload, target or BROADCAST, timeout_s=timeout_s)

    def deliver(self, type_id: str, payload: dict[str, Any], target: str, *, timeout_s: float = 10.0) -> dict[str, Any]:
        body = json.dumps({"type": type_id, "payload": payload, "target": target}, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.secret:
            headers["Authorization"] = f"Bearer {self.secret}"
        request = urllib.request.Request(self.url, data=body, method="POST", headers=headers)  # noqa: S310 - 订阅方自己配的地址
        try:
            with urllib.request.urlopen(request, timeout=timeout_s) as response:  # noqa: S310
                return {"ok": True, "status": response.status}
        except urllib.error.HTTPError as exc:
            if exc.code in NOBODY_STATUSES:
                return {"ok": False, "status": exc.code, "error": "nobody"}
            if exc.code in (401, 403, 422):
                raise Rejected(f"订阅方拒收（HTTP {exc.code}，{self.url}）", code=f"http_{exc.code}", status=exc.code) from exc
            raise Unreachable(f"订阅方这会儿不行（HTTP {exc.code}，{self.url}）", code=f"http_{exc.code}", status=exc.code) from exc
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise Unreachable(f"连不上订阅方（{self.url}）：{exc}", code="unreachable") from exc


def senders_for(sink: Any) -> tuple[Any, Any]:
    """一个订阅方对应的一对回调，形状是推送线程的契约：(sink, payload) / (sink, payload, target, type_id=)。
    推送线程只认这对回调，不认识 sink 是谁。"""
    return (lambda s, p: s.push(p)), (lambda s, p, t, **kw: s.push_to(p, t, **kw))


def normalize_url(url: str) -> str:
    url = (url or "").strip()
    if url and "://" not in url:
        url = "http://" + url
    return url.rstrip("/")
