"""LLM dump 清单接口行为锁（tests/test_llm_dumps_api.py）。

2026-12-08 zhp 两件：①清单排序=最新在前（旧实现按 (wake,call) 升序把
最旧放顶=查看器打开反着来）；②不带 session=跨会话汇总（哪个 session
一目了然，最新会话在前）。测试不跑 server——直接调 handler + monkeypatch
项目根到 tmp（同 test_system_routes 惯例）。
"""
from __future__ import annotations

import os
from typing import Any

import pytest

from application.api import app_config_routes as api

IID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


@pytest.fixture
def dumps_root(monkeypatch, tmp_path):
    """项目根指向 tmp；预置两会话的 full dump（llm_payload_dumps/）。"""
    import infrastructure.config as config_module

    monkeypatch.setattr(config_module, "get_project_root", lambda: tmp_path)
    dd = tmp_path / "apps" / IID / "data" / "llm_payload_dumps"
    dd.mkdir(parents=True)
    return dd


def _write_dump(dd, sid: str, wake: int, call: int) -> str:
    name = f"{sid}__wake_{wake}__call_{call}__1700000000000.json"
    p = dd / name
    p.write_text(
        '{\n  "model": "m1",\n  "timestamp": "2026-12-08T09:00:00+00:00",\n'
        '  "messages": []\n}\n',
        encoding="utf-8",
    )
    # mtime 拉开先后（同秒写入时 stat 粒度可能相同）
    os.utime(p, (1700000000 + wake * 60 + call, 1700000000 + wake * 60 + call))
    return name


def _req(query: str = ""):
    from aiohttp.test_utils import make_mocked_request

    # 查询串直接进 URL——make_mocked_request 会解析成 req.query
    # （query 是只读缓存属性，事后塞值会炸 cached property is read-only）
    return make_mocked_request(
        "GET", f"/api/app/instances/{IID}/llm-dumps{query}",
        match_info={"instance_id": IID},
    )


def _run(coro):
    import asyncio

    return asyncio.run(coro)


def test_session_list_is_newest_first(dumps_root):
    """清单排序=最新在前：wake 3 的排在最上面（旧实现 wake 1 在顶=反着来）。"""
    for w in (1, 2, 3):
        _write_dump(dumps_root, "tx_timer_1208_0910_x", w, 1)
    resp = _run(api.get_instance_llm_dumps(
        _req("?session=tx_timer_1208_0910_x&source=full")))
    assert resp.status == 200
    body = json_loads(resp)
    wakes = [d["wake"] for d in body["dumps"]]
    assert wakes == [3, 2, 1]


def test_no_session_returns_grouped_sessions(dumps_root):
    """不带 session：按会话分组（条数+最新时刻），最新会话在前。"""
    _write_dump(dumps_root, "tx_a_1", 1, 0)
    _write_dump(dumps_root, "tx_a_1", 2, 0)
    _write_dump(dumps_root, "tx_b_2", 1, 0)
    os.utime(dumps_root / "tx_b_2__wake_1__call_0__1700000000000.json",
             (1700009999, 1700009999))   # tx_b 更新 → 排最前
    resp = _run(api.get_instance_llm_dumps(_req("?source=full")))
    body = json_loads(resp)
    ss = body["sessions"]
    assert [s["session"] for s in ss] == ["tx_b_2", "tx_a_1"]
    by = {s["session"]: s for s in ss}
    assert by["tx_a_1"]["count"] == 2 and by["tx_b_2"]["count"] == 1
    assert "latest" in by["tx_b_2"]


def test_traversal_session_rejected(dumps_root):
    """带路径穿越字符的 session 仍 400（校验语义不变）。"""
    resp = _run(api.get_instance_llm_dumps(_req("?session=..%2Fx&source=full")))
    assert resp.status == 400


def json_loads(resp) -> dict[str, Any]:
    import json

    return json.loads(resp.body.decode("utf-8"))
