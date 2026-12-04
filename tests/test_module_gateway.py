"""生态模块机制测试（G1 网关 + G2 归属）。

覆盖 specs/ecosystem-module-mechanism.md 的校验链契约（C10）：
token→启用→授权书→限速→类型已注册→payload schema→emit，
以及 token 生命周期（签发/轮换/撤销）、命名空间强制、事件归属元数据。

模式与 test_system_routes.py 一致：直调 handler 函数 + monkeypatch
project_root 指向 tmp_path，不污染真实 config/。
"""

from __future__ import annotations

import json

import pytest


# ───────────────── fixtures ─────────────────


@pytest.fixture
def isolated_root(monkeypatch, tmp_path):
    """项目根指向 tmp：modules.json / module_event_types.yaml 都落在 tmp/config/。"""
    import infrastructure.config as config_module
    import infrastructure.module_store as store_module

    monkeypatch.setattr(config_module, "get_project_root", lambda: tmp_path)
    # 单例 store 状态清零（否则会吃到真实 config/ 的缓存）
    store_module.STORE._modules = {}
    store_module.STORE._loaded = False
    from application.api import module_routes

    module_routes._RATE_WINDOWS.clear()
    return tmp_path


@pytest.fixture
def stock_module(isolated_root):
    """注册一个股价盯盘模块，返回 (module_id, token)。"""
    from infrastructure.module_store import STORE

    out = STORE.register(
        "stock-watcher",
        ["stock-watcher.price_alert"],
        author="zhp",
        config_schema=[{"key": "watch_price", "type": "number", "default": 200}],
    )
    return out["module_id"], out["token"]


class _FakeRequest:
    """只实现 handler 用到的面：headers / json() / match_info。"""

    def __init__(self, headers=None, body=None, match_info=None):
        self.headers = headers or {}
        self._body = body
        self.match_info = match_info or {}

    async def json(self):
        if isinstance(self._body, (str, bytes)):
            return json.loads(self._body)
        return self._body


async def _post_event(token, body):
    from application.api.module_routes import handle_gateway_event

    headers = {"Authorization": f"Bearer {token}"} if token else {}
    resp = await handle_gateway_event(_FakeRequest(headers=headers, body=body))
    return resp.status, json.loads(resp.text)


# ───────────────── store：token 生命周期 ─────────────────


def test_register_and_verify_roundtrip(isolated_root):
    from infrastructure.module_store import STORE

    out = STORE.register("stock-watcher", ["stock-watcher.price_alert"])
    rec = STORE.verify_token(out["token"])
    assert rec is not None and rec["id"] == "stock-watcher"
    assert rec["events"] == ["stock-watcher.price_alert"]
    assert "token_hash" not in rec  # 明文/哈希都不外泄
    pub = STORE.get("stock-watcher")
    assert pub is not None and "token_hash" not in pub


def test_namespace_enforced(isolated_root):
    from infrastructure.module_store import STORE

    with pytest.raises(ValueError, match="namespaced"):
        STORE.register("my-mod", ["other_module.event"])  # 越命名空间


def test_duplicate_id_rejected(isolated_root):
    from infrastructure.module_store import STORE

    STORE.register("dup-mod", ["dup-mod.e"])
    with pytest.raises(ValueError, match="already exists"):
        STORE.register("dup mod", ["dup-mod.e2"])  # 同名 → 同 id


def test_rotate_invalidates_old_token(isolated_root):
    from infrastructure.module_store import STORE

    out = STORE.register("rot-mod", ["rot-mod.e"])
    assert STORE.verify_token(out["token"]) is not None
    new_token = STORE.rotate("rot-mod")
    assert new_token and new_token != out["token"]
    assert STORE.verify_token(out["token"]) is None  # 旧 token 即死
    assert STORE.verify_token(new_token) is not None


def test_revoke_disables_auth(isolated_root):
    from infrastructure.module_store import STORE

    out = STORE.register("rev-mod", ["rev-mod.e"])
    assert STORE.revoke("rev-mod") is True
    assert STORE.verify_token(out["token"]) is None  # 撤销后 401
    assert STORE.revoke("rev-mod") is True  # 幂等
    assert STORE.revoke("no-such") is False


def test_disabled_module_flag(isolated_root):
    from infrastructure.module_store import STORE

    STORE.register("dis-mod", ["dis-mod.e"])
    assert STORE.set_enabled("dis-mod", False) is True
    assert STORE.is_enabled(STORE.get("dis-mod")) is False


# ───────────────── payload schema 校验 ─────────────────


def test_payload_schema_validation():
    from application.api.module_routes import check_payload_schema

    schema = {"symbol": "string", "price": "number", "count": "integer?", "hot": "boolean"}
    assert check_payload_schema(schema, {"symbol": "AAPL", "price": 199.5, "hot": True}) == []
    errs = check_payload_schema(schema, {"price": 199.5, "hot": True})
    assert any("symbol" in e for e in errs)  # 缺必填
    errs = check_payload_schema(schema, {"symbol": 123, "price": "x", "hot": True})
    assert len(errs) == 2  # 类型错
    assert check_payload_schema({"brief": "string?"}, {}) == []  # 可选可缺（? 后缀在类型值上，与 teamwork events.yaml 同约定）
    assert check_payload_schema({"n": "integer"}, {"n": True}) != []  # bool 不是 integer


def test_rate_limit_window():
    from application.api.module_routes import check_rate_limit

    for t in (1.0, 2.0):
        assert check_rate_limit("m", 2, now=t) is True
    assert check_rate_limit("m", 2, now=3.0) is False  # 窗口满
    assert check_rate_limit("m", 2, now=70.0) is True  # 60s 滑窗过期放行


# ───────────────── G2：事件类型动态注册 + 归属元数据 ─────────────────


def test_module_event_type_registration(isolated_root):
    from application.api.module_routes import register_module_events
    from domain.lifecycle.event_registry import get_event_type, module_of_event_type

    register_module_events("stock-watcher", [
        {"id": "stock-watcher.price_alert",
         "display_name": "股价异动",
         "payload_schema": {"symbol": "string", "price": "number"},
         "wake_prompt": "📉 {symbol} 现价 {price}。"}
    ])
    entry = get_event_type("stock-watcher.price_alert")
    assert entry is not None
    assert entry.module == "stock-watcher"  # 全归属元数据
    assert entry.payload_schema == {"symbol": "string", "price": "number"}
    assert module_of_event_type("stock-watcher.price_alert") == "stock-watcher"
    assert module_of_event_type("nonexistent.kind") == "base"
    # 持久化：重启（重新加载）也能从 config/module_event_types.yaml 读回
    persisted = (isolated_root / "config" / "module_event_types.yaml").read_text(encoding="utf-8")
    assert "stock-watcher.price_alert" in persisted


def test_registration_survives_an_empty_event_types_table(isolated_root):
    """文件里写着 `event_types: null`（注销过模块的引擎就是这副样子）也得能登记。

    2026-12-04 壳上实锤：第一次装模块就报"事件类型登记失败"——登记函数往空值里写。
    """
    import yaml

    from application.api.module_routes import register_module_events
    from domain.lifecycle.event_registry import get_event_type, unregister_module_events

    path = isolated_root / "config" / "module_event_types.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("event_types: null\n", encoding="utf-8")
    try:
        register_module_events("fresh-mod", [
            {"id": "fresh-mod.ping", "display_name": "通了", "payload_schema": {"n": "integer"}, "wake_prompt": "{n}"}
        ])
        assert get_event_type("fresh-mod.ping") is not None
        table = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert isinstance(table["event_types"], dict) and "fresh-mod.ping" in table["event_types"]
    finally:
        unregister_module_events("fresh-mod")


def test_unregistering_everything_leaves_a_table_the_next_module_can_write_to(isolated_root):
    """注销不该把文件写成 `event_types: null`：那之后任何模块都登记不上。"""
    import yaml

    from application.api.module_routes import register_module_events
    from domain.lifecycle.event_registry import get_event_type, unregister_module_events

    def one(mid: str) -> None:
        register_module_events(mid, [
            {"id": f"{mid}.ping", "display_name": "通了", "payload_schema": {"n": "integer"}, "wake_prompt": "{n}"}
        ])

    path = isolated_root / "config" / "module_event_types.yaml"
    try:
        one("first-mod")
        one("second-mod")
        unregister_module_events("first-mod")
        unregister_module_events("second-mod")
        assert (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("event_types") == {}
        one("third-mod")  # 都注销了之后，下一个模块照样登记得上
        assert get_event_type("third-mod.ping") is not None
    finally:
        for mid in ("first-mod", "second-mod", "third-mod"):
            unregister_module_events(mid)


# ───────────────── 网关校验链（C10 契约） ─────────────────


def test_gateway_full_chain(isolated_root, stock_module, monkeypatch):
    """合法 token+授权类型 → 入账；越权 403；错 token 401；schema 违规 422。"""
    import asyncio

    import domain.lifecycle.events as events_mod
    import infrastructure.config as config_module
    from application.api.module_routes import register_module_events

    module_id, token = stock_module
    register_module_events(module_id, [{
        "id": f"{module_id}.price_alert",
        "payload_schema": {"symbol": "string", "price": "number"},
    }])

    captured: list[tuple] = []
    monkeypatch.setattr(events_mod, "emit_event",
                        lambda kind, payload=None, fire_at=None, channel=None: captured.append((kind, payload)) or 42)
    monkeypatch.setattr(config_module, "discover_active_instances", lambda: ["6f307170"])

    # ① 合法：授权类型 + schema 通过 → 201，事件进基座链
    status, body = asyncio.run(_post_event(token, {
        "type": "stock-watcher.price_alert",
        "payload": {"symbol": "AAPL", "price": 199.5},
    }))
    assert status == 201 and body["ok"] is True and body["event_id"] == 42
    assert captured and captured[0][0] == "stock-watcher.price_alert"

    # ② 错 token → 401
    status, _ = asyncio.run(_post_event("dlk_wrong", {"type": f"{module_id}.price_alert", "payload": {}}))
    assert status == 401

    # ③ 越权类型（不在授权书）→ 403
    status, body = asyncio.run(_post_event(token, {"type": "stock-watcher.other", "payload": {}}))
    assert status == 403

    # ④ 授权书在注册表之前——越权类型即使已注册也 403
    register_module_events(module_id, [{"id": f"{module_id}.other"}])
    from infrastructure.module_store import STORE
    STORE._get_internal(module_id)["events"] = [f"{module_id}.price_alert", f"{module_id}.other"]
    status, _ = asyncio.run(_post_event(token, {"type": "other-module.type", "payload": {}}))
    assert status == 403

    # ⑤ schema 违规 → 422（缺必填 symbol）
    status, body = asyncio.run(_post_event(token, {"type": f"{module_id}.price_alert", "payload": {"price": 1}}))
    assert status == 422 and any("symbol" in e for e in body["errors"])

    # ⑥ 停用（总闸）→ 403 disabled
    STORE.set_enabled(module_id, False)
    status, body = asyncio.run(_post_event(token, {"type": f"{module_id}.price_alert", "payload": {"symbol": "A", "price": 1}}))
    assert status == 403 and body["error"] == "module_disabled"


def test_gateway_rate_limited(isolated_root, monkeypatch):
    import asyncio

    import domain.lifecycle.events as events_mod
    import infrastructure.config as config_module
    from application.api.module_routes import register_module_events
    from infrastructure.module_store import STORE

    out = STORE.register("fast-mod", ["fast-mod.e"], rate_limit=2)
    register_module_events("fast-mod", [{"id": "fast-mod.e"}])
    monkeypatch.setattr(events_mod, "emit_event", lambda *a, **k: 1)
    monkeypatch.setattr(config_module, "discover_active_instances", lambda: ["i1"])

    token = out["token"]
    assert (asyncio.run(_post_event(token, {"type": "fast-mod.e"})))[0] == 201
    assert (asyncio.run(_post_event(token, {"type": "fast-mod.e"})))[0] == 201
    status, body = asyncio.run(_post_event(token, {"type": "fast-mod.e"}))
    assert status == 429 and body["error"] == "rate_limited"


# ───────────────── 管理面 handler ─────────────────


def test_management_handlers(isolated_root):
    import asyncio

    from application.api.module_routes import (
        handle_get_config,
        handle_list_modules,
        handle_patch_module,
        handle_put_config,
        handle_register_module,
        handle_revoke_token,
        handle_rotate_token,
    )

    resp = asyncio.run(handle_register_module(_FakeRequest(body={
        "name": "watch-mod", "events": ["watch-mod.e"], "author": "zhp",
        "config_schema": [{"key": "threshold", "type": "number", "default": 1}],
    })))
    assert resp.status == 201
    issued = json.loads(resp.text)
    mid = issued["module_id"]
    assert issued["token"].startswith("dlk_")

    resp = asyncio.run(handle_list_modules(_FakeRequest()))
    rows = json.loads(resp.text)["modules"]
    assert [r["id"] for r in rows] == ["watch-mod"]
    assert "token_hash" not in rows[0]

    resp = asyncio.run(handle_patch_module(_FakeRequest(body={"enabled": False}, match_info={"mid": mid})))
    assert json.loads(resp.text)["record"]["enabled"] is False

    resp = asyncio.run(handle_put_config(_FakeRequest(body={"config": {"threshold": 5}}, match_info={"mid": mid})))
    assert resp.status == 200
    resp = asyncio.run(handle_get_config(_FakeRequest(match_info={"mid": mid})))
    assert json.loads(resp.text)["config"] == {"threshold": 5}

    resp = asyncio.run(handle_rotate_token(_FakeRequest(match_info={"mid": mid})))
    assert json.loads(resp.text)["token"].startswith("dlk_")
    resp = asyncio.run(handle_revoke_token(_FakeRequest(match_info={"mid": mid})))
    assert json.loads(resp.text)["ok"] is True


# ───────── 删除（2026-11-10 zhp：模块中心可删；dict 语义回归）─────────


def test_delete_removes_record_and_persists(isolated_root):
    """删除=记录整体移除+落盘；list 式误写会把 dict 打烂（键字符串混入）。"""
    from infrastructure.module_store import STORE

    STORE.register("ui-test-mod", ["ui-test-mod.ping"])
    assert STORE.get("ui-test-mod") is not None
    assert STORE.delete("ui-test-mod") is True
    assert STORE.get("ui-test-mod") is None
    # 落盘文件仍是 dict 形态
    import json

    data = json.loads((isolated_root / "config" / "modules.json").read_text(encoding="utf-8"))
    assert isinstance(data["modules"], dict) and "ui-test-mod" not in data["modules"]
    assert STORE.delete("ui-test-mod") is False   # 二次删=not_found


def test_store_recovers_from_corrupted_modules_json(isolated_root):
    """历史损坏文件（modules 值含字符串条目）加载即自愈，不炸后续操作。"""
    import json

    cfg = isolated_root / "config"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "modules.json").write_text(
        json.dumps({"modules": ["legacy-string-entry"]}), encoding="utf-8")

    import infrastructure.module_store as store_module
    from infrastructure.module_store import STORE

    store_module.STORE._modules = {}
    store_module.STORE._loaded = False
    try:
        assert STORE.list() == []   # 坏条目被滤掉，不抛
        out = STORE.register("fresh-mod", ["fresh-mod.ping"])
        assert out["module_id"] == "fresh-mod"
        assert STORE.delete("fresh-mod") is True   # 删除链在自愈后可用
    finally:
        store_module.STORE._modules = {}
        store_module.STORE._loaded = False
