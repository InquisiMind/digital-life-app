"""interfaces.tools.perception_tools 观察工具测试（spec FR-014/FR-015）。

验证（2026-12-23 注册面转 dl-sense CLI 后）：
  - 两个工具不再注册进常驻面（handler-only，dl-sense audio/media 直调）
  - handler 在缺少采集依赖/文件时返回友好错误（不抛异常）

（sense_screen 已废弃删除——2026-09-29，随工具退役其测试。）
"""
from __future__ import annotations

import pytest

from interfaces.tools import registry


# 确保模块已导入（不再有注册副作用）
def _ensure_loaded():
    import interfaces.tools.perception_tools as pt  # noqa: F401

    return pt


_ensure_loaded()


def test_tools_not_registered_handler_only():
    """注册面已摘（2026-12-23 转 dl-sense CLI）：常驻面看不到，handler 还在。"""
    import interfaces.tools.perception_tools as pt

    for name in ("sense_audio", "sense_media"):
        assert registry.get_schema(name) is None, f"{name} 仍注册在常驻面（应已摘）"
        assert callable(getattr(pt, "_handle_sense_audio"))
        assert callable(getattr(pt, "_handle_sense_media"))


def test_sense_media_missing_path_returns_error():
    """sense_media 缺 media_path → 友好错误（dl-sense 直调路径）。"""
    pt = _ensure_loaded()
    result = pt._handle_sense_media({"media_path": ""})
    assert "error" in result or "必须传" in result or "error" in str(result)


def test_sense_media_nonexistent_file_returns_error():
    """sense_media 文件不存在 → 友好错误，不抛异常。"""
    pt = _ensure_loaded()
    result = pt._handle_sense_media({"media_path": "/nonexistent/xxx.png"})
    assert "不存在" in result or "error" in result


def test_sense_audio_missing_deps_returns_error():
    """sense_audio 在无实例上下文时返回友好错误。"""
    pt = _ensure_loaded()
    from infrastructure.config import _instance_id_var

    token = _instance_id_var.set("")
    try:
        result = pt._handle_sense_audio({"seconds": 3})
        assert "实例" in result or "error" in result or "ContextVar" in result
    finally:
        _instance_id_var.reset(token)


def test_perception_tools_in_agent_load_list():
    """perception_tools 装载状态锁定（2026-10 决策：感知热键链路不上生产）。

    历史：spec FR-014 曾要求默认装载；后拍板感知热键/客户私有工具不上生产
    装载清单（按需实例再挂）。本测试锁住"默认不装载"的现状——若未来重新
    默认装载，把断言翻回来即可。
    """
    import inspect

    from infrastructure.ai import agent

    src = inspect.getsource(agent.AIAgent._ensure_tools_loaded)
    assert "interfaces.tools.perception_tools" not in src
