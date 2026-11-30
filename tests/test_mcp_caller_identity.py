"""FR-046（006 小镇沙盒，2026-11-29 zhp 拍板）：MCP 工具调用附带调用者身份。

- caller_headers：空 caller 不带头；
- mcp handler：从实例上下文取 current_instance_id() 随调用转发，模型不填写；
- _with_session：身份头叠加在 server 配置头之上；二者皆空时 headers=None
  （与改动前逐参数一致）；
- 无实例上下文（ContextVar 未设、env 未设）→ caller 为空、不带头。
"""

from __future__ import annotations

import asyncio

import pytest

from infrastructure import mcp_client


class _Stop(Exception):
    """在 streamablehttp_client 被调用处掐断，只观察参数。"""


def test_caller_headers():
    assert mcp_client.caller_headers("") == {}
    assert mcp_client.caller_headers("r1") == {"X-DL-Instance": "r1"}


def test_with_session_merges_and_omits(monkeypatch):
    captured: dict = {}

    def _fake_client(url, headers=None, **_kw):
        captured["url"] = url
        captured["headers"] = headers
        raise _Stop()

    monkeypatch.setattr(
        "mcp.client.streamable_http.streamablehttp_client", _fake_client)
    cfg = {"transport": "http", "url": "http://127.0.0.1:1/mcp",
           "headers": {"Authorization": "Bearer t"}}

    # 配置头 + 身份头叠加
    with pytest.raises(_Stop):
        asyncio.run(mcp_client._with_session(
            cfg, lambda s: None, mcp_client.caller_headers("r1")))
    assert captured["headers"] == {
        "Authorization": "Bearer t", "X-DL-Instance": "r1"}

    # 无任何头 → headers=None，与改动前完全一致
    with pytest.raises(_Stop):
        asyncio.run(mcp_client._with_session(
            {"transport": "http", "url": "http://127.0.0.1:1/mcp"},
            lambda s: None, {}))
    assert captured["headers"] is None


def test_handler_forwards_current_instance(monkeypatch):
    from infrastructure.config import (
        reset_current_instance_id,
        set_current_instance_id,
    )
    import interfaces.tools.mcp_tools as mt

    seen: dict = {}

    async def _fake_call(server, tool, args, caller=""):
        seen["caller"] = caller
        return "ok"

    monkeypatch.setattr(mcp_client, "call_server_tool", _fake_call)
    for var in ("DIGITAL_LIFE_INSTANCE_ID", "L4_AGENT_ID",
                "DIGITAL_LIFE_EMPLOYEE_ID"):
        monkeypatch.delenv(var, raising=False)
    handler = mt._make_handler("town", "look")

    token = set_current_instance_id("11111111-1111-4111-8111-111111111111")
    try:
        assert asyncio.run(handler({"x": 1})) == "ok"
    finally:
        reset_current_instance_id(token)
    assert seen["caller"] == "11111111-1111-4111-8111-111111111111"

    # 无上下文 → 空 caller（server 侧不带头）
    assert asyncio.run(handler({})) == "ok"
    assert seen["caller"] == ""
