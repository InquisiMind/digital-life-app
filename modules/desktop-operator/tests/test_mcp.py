"""MCP 服务：智能体看到的那一组工具。用真的 FastMCP（它要的可选依赖装在开发环境里），底下是假的常驻服务。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from desktop_operator.config import Config
from desktop_operator.service import ipc, launch, mcp_server


def call(coro):
    """跑一次工具调用，取出结构化的那一份返回。"""
    result = asyncio.run(coro)
    if isinstance(result, tuple):
        return result[1]
    if isinstance(result, dict):
        return result.get("structuredContent") or json.loads(result["content"][0]["text"])
    return json.loads(result[0].text)


@pytest.fixture
def wire(monkeypatch):
    asked: list = []
    answers: dict = {}

    def transport(path, method, params=None, *, caller="human", timeout_s=0.0):
        asked.append((method, params, caller))
        if method not in answers:
            return {"ok": True, "result": {"echo": method}}
        return answers[method]

    monkeypatch.setattr(launch, "ensure_running", lambda config, **_: answers.get("__running", True))
    monkeypatch.setattr(ipc, "call", transport)
    return asked, answers


def build():
    return mcp_server.build(mcp_server.Remote(Config()))


def test_the_agent_sees_exactly_the_safe_subset() -> None:
    tools = {tool.name: tool for tool in build()._tool_manager.list_tools()}
    assert tuple(tools) == mcp_server.TOOL_NAMES
    for name, tool in tools.items():
        assert "confirm" not in tool.parameters.get("properties", {}), name  # 点头的口子不朝智能体开
        assert tool.description.strip()
    send = tools["wechat_send_message"].parameters
    assert send["required"] == ["chat", "text"]
    assert send["properties"]["chat"]["description"].startswith("会话名") and send["properties"]["keep_open"]["default"] is True
    assert tools["wechat_events"].parameters["properties"]["wait_s"]["description"].startswith("最长等几秒")


def test_calls_reach_the_service_as_an_agent_and_never_raise(wire) -> None:
    asked, answers = wire
    mcp = build()
    assert call(mcp.call_tool("wechat_status", {})) == {"ok": True, "result": {"echo": "status"}, "preview": True}  # 调通的标记
    assert asked == [("status", {}, "agent")]
    call(mcp.call_tool("wechat_send_message", {"chat": "文件传输助手", "text": "你好", "client_msg_id": "x1"}))
    assert asked[-1] == ("send_message", {"chat": "文件传输助手", "text": "你好", "client_msg_id": "x1", "keep_open": True}, "agent")
    call(mcp.call_tool("wechat_events", {"since": 3, "wait_s": 20}))
    assert asked[-1] == ("events", {"since": 3, "wait_s": 20.0, "limit": 50}, "agent")
    call(mcp.call_tool("app_press_menu", {"app": "网易云音乐", "menu": "控制", "item": "播放"}))
    assert asked[-1] == ("app_press_menu", {"app": "网易云音乐", "menu": "控制", "item": "播放"}, "agent")


def test_the_preview_marker_only_follows_a_status_that_works(wire) -> None:
    """preview 是宿主"开门工具"约定的调通标记：只跟着调通的 wechat_status 走，服务起不来时不带。"""
    asked, answers = wire
    answers["status"] = {"ok": False, "error": {"code": "service_unavailable", "message": "常驻服务起不来"}}
    assert "preview" not in call(build().call_tool("wechat_status", {}))
    assert "看现状" in build()._tool_manager.list_tools()[0].description


def test_the_declaration_hides_nothing_behind_an_opener() -> None:
    """不设开门工具：11 个工具默认全部可见。

    2026-12-04 壳上实测：设了 open_via 之后，门后的 app_* 智能体找不到（tool_more 只在授权面里找），
    让它看别的应用就改走命令行了。
    """
    import yaml

    declaration = yaml.safe_load((Path(__file__).resolve().parents[1] / "module.yaml").read_text(encoding="utf-8"))
    for server in declaration["tools"]:
        assert "open_via" not in server, server


def test_a_refusal_comes_back_as_data_not_as_an_exception(wire) -> None:
    asked, answers = wire
    answers["send_message"] = {"ok": False, "error": {"code": "needs_confirmation", "message": "这个会话不在发送白名单里", "detail": {"chat": "S(2#ab12cd", "how": "allow"}}}
    payload = call(build().call_tool("wechat_send_message", {"chat": "张三", "text": "在吗"}))
    assert payload["ok"] is False and payload["error"]["code"] == "needs_confirmation"


def test_when_the_service_cannot_be_started_the_tools_say_so(wire, monkeypatch) -> None:
    asked, answers = wire
    answers["__running"] = False
    payload = call(build().call_tool("wechat_status", {}))
    assert payload == {"ok": False, "error": {"code": "service_unavailable", "message": payload["error"]["message"]}}
    assert "service.log" in payload["error"]["message"] and asked == []


def test_a_dropped_connection_is_reported_not_raised(wire, monkeypatch) -> None:
    asked, answers = wire

    def broken(path, method, params=None, *, caller="human", timeout_s=0.0):
        raise BrokenPipeError("断了")

    monkeypatch.setattr(ipc, "call", broken)
    assert call(build().call_tool("wechat_status", {}))["error"]["code"] == "service_unavailable"


def test_building_without_the_optional_dependency_explains_how_to_get_it(monkeypatch) -> None:
    import builtins

    real = builtins.__import__

    def no_fastmcp(name, *args, **kwargs):
        if name.startswith("mcp.server.fastmcp"):
            raise ImportError("no mcp")
        return real(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_fastmcp)
    with pytest.raises(SystemExit) as exc:
        build()
    assert "--extra mcp" in str(exc.value)
