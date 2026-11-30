"""引擎 HTTP 客户端——标准库 urllib，零新依赖。

模块与基座互不 import，一切系统面操作走这里（模块网关 / 管理面 / MCP 登记）。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any

import town.config as config


class EngineError(RuntimeError):
    """引擎不可达或返回失败。"""


def request(method: str, path: str, body: dict | None = None,
            timeout: float = 20.0, raw: bool = False,
            token: str | None = None) -> Any:
    """一次 JSON 请求。返回解析后的 JSON（raw=True 时返回 bytes）。"""
    url = config.engine_base_url() + path
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = resp.read()
            return payload if raw else json.loads(payload or b"{}")
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:300]
        except Exception:  # noqa: BLE001
            pass
        raise EngineError(f"{method} {path} → HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise EngineError(f"引擎不可达（{config.engine_base_url()}）：{exc.reason}") from exc


def gateway_event(token: str, type_id: str, payload: dict, instance: str) -> dict:
    """向指定实例投递事件（FR：模块网关是模块唯一的发言权出口，Bearer 硬鉴权）。"""
    return request(
        "POST", "/module-gateway/v1/events",
        body={"type": type_id, "payload": payload, "instance": instance},
        timeout=15.0, token=token)
