# -*- coding: utf-8 -*-
"""话语标注接口契约（2026-12-17 zhp「说完话顺手标一下，后台自动加工」）。

  1. POST /internal/voice/utterance_label：主窗口点「是我 / 混 / 不是我」→ 按账本
     行号写进该实例的 utterance_archive/labels.json；空串 = 取消；行号/标签不对 400
  2. GET /internal/voice/channel_history：标过的行带 label，没标的行不带这个键
     （投影形状不变）；标注读失败不影响历史照常返回
  3. 写盘的接口：实例 id 卡形状（不让 ../ 进路径）、实例不存在不写
"""
from __future__ import annotations

import asyncio

import aiohttp
import pytest
from aiohttp import web

import application.api.voice_ws_routes as vwr

_ROWS = [
    {"id": 1, "direction": "in", "text": "说话人：第一句。", "sender_name": "说话人",
     "created_at": "2026-12-17T20:00:00", "meta": {}, "conversation_id": "customer:zhp_voice"},
    {"id": 2, "direction": "in", "text": "说话人：第二句。", "sender_name": "说话人",
     "created_at": "2026-12-17T20:00:05", "meta": {}, "conversation_id": "customer:zhp_voice"},
    {"id": 3, "direction": "in", "text": "说话人：第三句。", "sender_name": "说话人",
     "created_at": "2026-12-17T20:00:09", "meta": {}, "conversation_id": "customer:zhp_voice"},
]


@pytest.fixture
def one_instance(tmp_path, monkeypatch):
    """tmp 数据根 + 一个真实存在的实例（config/app.yaml 在）。"""
    import infrastructure.config as ic

    (tmp_path / "apps" / "i-a" / "config").mkdir(parents=True)
    (tmp_path / "apps" / "i-a" / "config" / "app.yaml").write_text('name: "甲"\n', encoding="utf-8")
    monkeypatch.setattr(ic, "get_project_root", lambda: tmp_path, raising=False)
    return tmp_path


@pytest.fixture
def serve():
    """真端口起「历史投影 + 标签端点」，每个请求起停一次（都在同一个事件循环里）。"""
    async def _query(method: str, path: str, body: dict | None) -> tuple[int, dict]:
        app = web.Application()
        app.router.add_get("/internal/voice/channel_history", vwr._handle_voice_channel_history)
        app.router.add_post("/internal/voice/utterance_label", vwr._handle_voice_utterance_label)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as s:
                async with s.request(method, f"http://127.0.0.1:{port}{path}", json=body) as r:
                    return r.status, await r.json()
        finally:
            await runner.cleanup()

    def get(path: str = "/internal/voice/channel_history?instance=i-a") -> tuple[int, dict]:
        return asyncio.run(_query("GET", path, None))

    def post(body: dict) -> tuple[int, dict]:
        return asyncio.run(_query("POST", "/internal/voice/utterance_label", body))

    return get, post


def _labels(state, rid: int) -> str | None:
    return state["items"][rid - 1].get("label")


def test_label_roundtrip_through_the_endpoint(one_instance, serve, monkeypatch):
    from infrastructure.perception import utterance_archive as ua

    get, post = serve
    monkeypatch.setattr("domain.messages.read_conversation", lambda **kw: list(_ROWS), raising=False)
    assert post({"instance": "i-a", "row_id": 1, "label": "me", "text": "第一句。"}) == (
        200, {"ok": True, "row_id": 1, "label": "me"})
    got = ua.labels_for("i-a")
    assert got[1]["label"] == "me" and got[1]["text"] == "第一句。"
    # 投影带出 label；没标的行不带这个键（投影形状不变）
    status, state = get()
    assert status == 200 and [_labels(state, i) for i in (1, 2, 3)] == ["me", None, None]
    assert "label" not in state["items"][1]
    # 换标签 / 取消
    assert post({"instance": "i-a", "row_id": 1, "label": "mixed"}) == (200, {"ok": True, "row_id": 1, "label": "mixed"})
    assert post({"instance": "i-a", "row_id": "3", "label": "other"})[0] == 200
    assert [_labels(get()[1], i) for i in (1, 2, 3)] == ["mixed", None, "other"]
    assert post({"instance": "i-a", "row_id": 1, "label": ""}) == (200, {"ok": True, "row_id": 1, "label": ""})
    assert [_labels(get()[1], i) for i in (1, 2, 3)] == [None, None, "other"]
    assert set(ua.labels_for("i-a")) == {3}


def test_endpoint_rejects_bad_input_without_writing(one_instance, serve):
    from infrastructure.perception import utterance_archive as ua

    _get, post = serve
    assert post({"instance": "i-a", "row_id": 1, "label": "A" * 41})[0] == 400   # 成员名超长
    assert post({"instance": "i-a", "row_id": 1, "label": "两\n行"})[0] == 400    # 成员名带换行
    assert post({"instance": "i-a", "row_id": "abc", "label": "me"})[0] == 400
    assert post({"instance": "i-a", "label": "me"})[0] == 400                    # 没行号
    assert post({"row_id": 1, "label": "me"})[0] == 400                         # 没实例（也没默认）
    assert post({"instance": "../etc", "row_id": 1, "label": "me"})[0] == 400    # id 卡形状
    assert post({"instance": "i-a/..", "row_id": 1, "label": "me"})[0] == 400
    assert post({"instance": "no-such", "row_id": 1, "label": "me"})[0] == 400   # 实例不存在
    assert ua.labels_for("i-a") == {}
    assert not (one_instance / "apps" / "no-such").exists()


def test_endpoint_takes_member_names(one_instance, serve):
    """2026-12-21 zhp「标注应该是这个人是声纹的某个人」：标注值=成员名，接口照收，
    原样落盘（名字不大小写归一）。"""
    from infrastructure.perception import utterance_archive as ua

    _get, post = serve
    assert post({"instance": "i-a", "row_id": 1, "label": "张三"})[0] == 200
    assert post({"instance": "i-a", "row_id": 2, "label": "Zhang"})[0] == 200
    assert ua.labels_for("i-a")[1]["label"] == "张三"
    assert ua.labels_for("i-a")[2]["label"] == "Zhang"
    assert not (one_instance / "apps" / "etc").exists()


def test_history_without_any_labels_keeps_its_shape(one_instance, serve, monkeypatch):
    get, _post = serve
    monkeypatch.setattr("domain.messages.read_conversation", lambda **kw: list(_ROWS), raising=False)
    status, state = get()
    assert status == 200 and [it["id"] for it in state["items"]] == [1, 2, 3]
    assert all("label" not in it for it in state["items"])
    # 只读的轮询不在实例目录下造任何东西
    assert not (one_instance / "apps" / "i-a" / "data").exists()


def test_history_survives_a_label_lookup_failure(one_instance, serve, monkeypatch, caplog):
    get, _post = serve
    monkeypatch.setattr("domain.messages.read_conversation", lambda **kw: list(_ROWS), raising=False)

    def _boom(*a, **k):
        raise OSError("disk full")

    with caplog.at_level("WARNING"), monkeypatch.context() as m:
        m.setattr("infrastructure.perception.utterance_archive.labels_for", _boom)
        status, state = get()
    assert status == 200 and len(state["items"]) == 3
    assert all("label" not in it for it in state["items"])
    assert "utterance labels lookup failed" in caplog.text


def test_endpoint_write_error_is_reported_not_swallowed(one_instance, serve, monkeypatch):
    _get, post = serve

    def _boom(*a, **k):
        raise RuntimeError("boom")

    with monkeypatch.context() as m:
        m.setattr("infrastructure.perception.utterance_archive.set_label", _boom)
        status, body = post({"instance": "i-a", "row_id": 1, "label": "me"})
    assert status == 500 and body["ok"] is False and body["error"] == "RuntimeError"


def test_saving_a_label_tells_the_speaker_tagger(one_instance, serve, monkeypatch):
    """存下一条标注 → 通知说话人标注重算「我的声音」（2026-12-18）；没存下就不通知。"""
    from infrastructure.perception import speaker_tag as st

    kicks: list[str] = []
    monkeypatch.setattr(st, "on_label_changed", lambda iid: kicks.append(iid))
    _get, post = serve
    assert post({"instance": "i-a", "row_id": 1, "label": "me", "text": "第一句。"})[0] == 200
    assert kicks == ["i-a"]
    assert post({"instance": "i-a", "row_id": 0, "label": "me"})[0] == 400   # 行号不对：没存下
    assert kicks == ["i-a"]


def test_roster_endpoint_serves_the_registry(one_instance, monkeypatch):
    """GET /internal/voice/speaker_roster（2026-12-21 成员制标注面板）：注册表名册
    原样给出去（主人带 owner 标，前端不再把主人列成成员键）；实例 id 卡形状。"""
    from infrastructure.perception import speaker_tag as st

    seen: list[str] = []
    fake = [{"name": "浩普", "n": 9, "line": 0.55, "active": True, "owner": True},
            {"name": "张三", "n": 4, "line": 0.55, "active": True, "owner": False}]

    def _roster(iid: str):
        seen.append(iid)
        return fake

    monkeypatch.setattr(st, "roster", _roster)

    async def _query(path: str) -> tuple[int, dict]:
        app = web.Application()
        app.router.add_get("/internal/voice/speaker_roster", vwr._handle_voice_speaker_roster)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as s:
                async with s.get(f"http://127.0.0.1:{port}{path}") as r:
                    return r.status, await r.json()
        finally:
            await runner.cleanup()

    status, body = asyncio.run(_query("/internal/voice/speaker_roster?instance=i-a"))
    assert status == 200 and body == {"ok": True, "instance": "i-a", "members": fake}
    assert seen == ["i-a"]

    status, body = asyncio.run(_query("/internal/voice/speaker_roster?instance=../x"))
    assert status == 400 and body["ok"] is False and seen == ["i-a"]   # 形状不对不往下走
