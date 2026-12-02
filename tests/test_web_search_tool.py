"""web_search 工具测试（2026-12-02 SearXNG 本机聚合版）。

前任博查 API 版（key 门控 + freshness）随实现退役——本文件整代重写：
- 注册契约：research 工具面、check_fn 恒真（无 key 门控，服务不可达走引导性错误）
- 成功路径：SearXNG JSON → 清洗结果（title/url/snippet/engine）+ unresponsive 注记
- num 钳位 1..10、query 必填
- 服务不可达 → 引导性错误（不炸会话，提示回落 mcp_ddg_search）
"""

from __future__ import annotations

import json

import pytest


class _FakeRegistry:
    def __init__(self):
        self.entries = {}

    def register(self, *, name, toolset, schema, handler, check_fn=None, **meta):
        self.entries[name] = {
            "toolset": toolset,
            "schema": schema,
            "handler": handler,
            "check_fn": check_fn,
        }


def test_register_binds_research_toolset():
    import interfaces.tools.web_search_tool as wst

    r = _FakeRegistry()
    wst.register(r)
    assert r.entries["web_search"]["toolset"] == "research"
    assert r.entries["web_search"]["check_fn"]() is True  # 恒可见，无 key 门控
    assert r.entries["web_search"]["schema"]["parameters"]["required"] == ["query"]


def test_query_required():
    from interfaces.tools.web_search_tool import _handle_web_search

    out = _handle_web_search({})
    assert "query" in out.lower()


@pytest.fixture
def searx_env(monkeypatch):
    """no_proxy 兜底（与 watchdog 测试同款系统代理免疫）。

    注意 _SEARXNG_URL 是 import 时读 env 的模块常量，不能用 setenv 改——
    unreachable 用例直接打模块属性。"""
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")


def test_search_formats_results(monkeypatch, searx_env):
    import httpx

    from interfaces.tools.web_search_tool import _handle_web_search

    captured = {}

    def fake_get(url, *, params=None, timeout=None, trust_env=None, **kw):
        captured.update({"url": url, "params": params, "trust_env": trust_env})

        class _R:
            def raise_for_status(self):
                pass

            def json(self):
                return {
                    "results": [
                        {"title": "标题" + str(i) * 60, "url": "https://e.io/" + str(i),
                         "content": "摘要" * 200, "engine": "duckduckgo"}
                        for i in range(8)
                    ],
                    "unresponsive_engines": ["bing"],
                }

        return _R()

    monkeypatch.setattr(httpx, "get", fake_get)
    out = json.loads(_handle_web_search({"query": "某公司 2026 年报", "num": "3"}))
    assert out["ok"] is True and out["count"] == 3
    assert len(out["results"][0]["title"]) <= 120
    assert len(out["results"][0]["snippet"]) <= 220
    assert "bing" in out["note"]
    assert captured["trust_env"] is False  # 本机服务永不过代理
    assert captured["params"]["format"] == "json" and "2026 年报" in captured["params"]["q"]


def test_num_clamped(monkeypatch, searx_env):
    import httpx

    from interfaces.tools.web_search_tool import _handle_web_search

    def fake_get(url, *, params=None, timeout=None, trust_env=None, **kw):
        class _R:
            def raise_for_status(self):
                pass

            def json(self):
                return {"results": [{"title": "t", "url": "u", "content": "c"}] * 99}

        return _R()

    monkeypatch.setattr(httpx, "get", fake_get)
    out = json.loads(_handle_web_search({"query": "x", "num": 99}))
    assert out["count"] == 10  # 上限钳 10
    out2 = json.loads(_handle_web_search({"query": "x", "num": "abc"}))
    assert out2["count"] == 5  # 非法回落 5
    out3 = json.loads(_handle_web_search({"query": "x"}))
    assert out3["count"] == 5  # 缺省 5


def test_unreachable_returns_guiding_error(monkeypatch, searx_env):
    import interfaces.tools.web_search_tool as wst

    monkeypatch.setattr(wst, "_SEARXNG_URL", "http://127.0.0.1:1")  # 指向必拒端口
    out = wst._handle_web_search({"query": "任何词"})
    assert "SearXNG" in out and "mcp_ddg_search" in out
