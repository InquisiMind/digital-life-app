"""执行进程跟上登记变更：装了模块、改了配置之后，别的进程不重启也看得见。

引擎是「主进程 + 每个实例一个执行进程」，工具表、事件类型表每个进程各一份、启动时按文件装。
主进程改完自己的表就完了，执行进程在每一拍唤醒前对一次账（infrastructure.registry_sync）：
- 工具表（mcp_tools.sync_mcp_tools）：按 local.yaml 现状增量对齐，没动的 server 不重连；
- 事件类型表（event_registry.sync_event_types）：重放模块事件文件和全局模板覆写两层。
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

# ───────────────── 工具表 ─────────────────


class McpRig:
    """一份假的 local.yaml（servers）+ 假的 server 枚举，记账从零开始。"""

    def __init__(self, monkeypatch, root: Path) -> None:
        import infrastructure.mcp_client as mc
        import interfaces.tools.mcp_tools as mt
        from interfaces.tools.registry import ToolRegistry

        self.root, self.mc, self.mt = root, mc, mt
        self.reg = ToolRegistry()
        monkeypatch.setattr(mt, "registry", self.reg)
        for name in ("_loaded_servers", "_failed_servers", "_fail_streak", "_failed_at", "_server_tools"):
            monkeypatch.setattr(mt, name, {})
        monkeypatch.setattr(mt, "_local_stamp", None)
        self.now = 1000.0
        monkeypatch.setattr(mt, "_now", lambda: self.now)  # 时钟由测试拨
        self.servers: dict[str, dict] = {}
        self.offered: dict[str, list[str]] = {}
        self.broken: set[str] = set()
        self.listed: list[str] = []
        monkeypatch.setattr(mc, "mcp_servers_config", lambda: self.servers)
        monkeypatch.setattr(mc, "_server_cfg", self._cfg)

        async def fake_list(server):
            self.listed.append(server)
            if server in self.broken:
                raise RuntimeError(f"{server} 起不来")
            return [{"name": n, "description": f"tool {n}",
                     "inputSchema": {"type": "object", "properties": {}}} for n in self.offered.get(server, [])]

        monkeypatch.setattr(mc, "list_server_tools", fake_list)

    def _cfg(self, server):
        cfg = self.servers.get(server)
        return {**cfg, "transport": "stdio"} if cfg else None

    def add(self, server: str, tools: list[str], **extra) -> dict:
        cfg = {"command": "x", **extra}
        self.servers[server] = cfg
        self.offered[server] = tools
        return self._cfg(server)

    def touch_local_yaml(self) -> None:
        (self.root / "config").mkdir(exist_ok=True)
        (self.root / "config" / "local.yaml").write_text("# 改过一次\n" * (len(self.listed) + 1), encoding="utf-8")


@pytest.fixture
def mcp(monkeypatch, tmp_path):
    import infrastructure.config as config_module

    monkeypatch.setattr(config_module, "get_project_root", lambda: tmp_path)  # local.yaml 的印记也看 tmp
    return McpRig(monkeypatch, tmp_path)


def test_sync_registers_a_server_added_after_startup(mcp):
    """启动之后别的进程往 local.yaml 加了一个 server：对账时枚举它，原来不动。"""
    mcp.mt._register_configured_server("a", mcp.add("a", ["x"]))
    mcp.add("b", ["y"])
    assert mcp.mt.sync_mcp_tools() is True
    assert "mcp_b_y" in mcp.reg._tools and "mcp_a_x" in mcp.reg._tools
    assert mcp.listed == ["a", "b"]  # a 没有重连


def test_sync_removes_a_deleted_server_and_nothing_else(mcp):
    mcp.mt._register_configured_server("a", mcp.add("a", ["x"]))
    mcp.reg.register(name="mcp_other_thing", toolset="mcp", schema={"name": "mcp_other_thing"}, handler=lambda a: "{}")
    del mcp.servers["a"]
    assert mcp.mt.sync_mcp_tools() is True
    assert "mcp_a_x" not in mcp.reg._tools
    assert "mcp_other_thing" in mcp.reg._tools  # 别处登记的 mcp_ 名字不归对账管
    assert mcp.mt._loaded_servers == {} and mcp.mt._server_tools == {}


def test_sync_reregisters_only_the_changed_server(mcp):
    """server 改了配置：只重连它；它不再提供的工具跟着撤。"""
    mcp.mt._register_configured_server("a", mcp.add("a", ["status", "x"]))
    mcp.mt._register_configured_server("b", mcp.add("b", ["y"]))
    mcp.listed.clear()
    mcp.add("a", ["status", "z"], open_via="status")
    assert mcp.mt.sync_mcp_tools() is True
    assert mcp.listed == ["a"]
    assert "mcp_a_z" in mcp.reg._tools and "mcp_a_x" not in mcp.reg._tools
    assert mcp.reg._tools["mcp_a_status"].reveals_tools_on == ("mcp_a_z",)
    assert mcp.mt.sync_mcp_tools() is False
    assert mcp.listed == ["a"]  # 没再动


def test_a_failing_server_is_retried_after_a_backoff(mcp):
    """起不来的 server 记一笔：同一份配置不每拍重试。隔一分钟再试，连着失败一次比一次稀。"""
    mcp.add("b", ["y"])
    mcp.broken.add("b")
    assert mcp.mt.sync_mcp_tools() is False
    assert "mcp_b_y" not in mcp.reg._tools and "b" in mcp.mt._failed_servers
    mcp.broken.clear()
    mcp.now += 30
    assert mcp.mt.sync_mcp_tools() is False and mcp.listed == ["b"]  # 没到一分钟：不试
    mcp.now += 30
    assert mcp.mt.sync_mcp_tools() is True  # 到点了，它也好了
    assert "mcp_b_y" in mcp.reg._tools
    assert mcp.mt._failed_servers == {} and mcp.mt._fail_streak == {} and mcp.mt._failed_at == {}


def test_each_consecutive_failure_doubles_the_wait_up_to_five_minutes(mcp):
    mcp.add("b", ["y"])
    mcp.broken.add("b")
    mcp.mt.sync_mcp_tools()  # 第 1 次失败：等 1 分钟
    for step, wait in enumerate((60, 120, 240), start=2):
        mcp.now += wait - 1
        assert mcp.mt.sync_mcp_tools() is False and len(mcp.listed) == step - 1  # 差一秒也不试
        mcp.now += 1
        assert mcp.mt.sync_mcp_tools() is False and len(mcp.listed) == step  # 第 step 次失败
        assert mcp.mt._fail_streak["b"] == step
    mcp.now += 240
    assert mcp.mt.sync_mcp_tools() is False and len(mcp.listed) == 4  # 第 4 次失败后等 5 分钟，不再翻倍
    mcp.now += 60
    assert mcp.mt.sync_mcp_tools() is False and len(mcp.listed) == 5
    assert mcp.mt._retry_delay(99) == mcp.mt._RETRY_MAX_S


def test_a_file_change_makes_a_failed_server_retry_at_once(mcp):
    """管理面又保存了一次（local.yaml 变了）：不等退避，马上重试。"""
    mcp.add("b", ["y"])
    mcp.broken.add("b")
    assert mcp.mt.sync_mcp_tools() is False
    mcp.broken.clear()
    mcp.now += 5
    mcp.touch_local_yaml()
    assert mcp.mt.sync_mcp_tools() is True and mcp.listed == ["b", "b"]
    assert "mcp_b_y" in mcp.reg._tools


def test_a_failed_server_taken_out_of_the_config_is_forgotten(mcp):
    mcp.add("b", ["y"])
    mcp.broken.add("b")
    assert mcp.mt.sync_mcp_tools() is False
    del mcp.servers["b"]
    assert mcp.mt.sync_mcp_tools() is False
    assert mcp.mt._failed_servers == {} and mcp.mt._fail_streak == {} and mcp.mt._failed_at == {}
    mcp.broken.clear()
    mcp.add("b", ["y"])  # 之后又装回来：当新的对待，当场枚举
    assert mcp.mt.sync_mcp_tools() is True and "mcp_b_y" in mcp.reg._tools


def test_full_reload_clears_the_books(mcp):
    """整体重载（管理面保存后主进程调的那个）之后，记账和注册表一致。"""
    mcp.mt._register_configured_server("a", mcp.add("a", ["x"]))
    mcp.add("b", ["y"])
    assert mcp.mt.reload_mcp_tools() == {"tools": 2, "failed": []}
    assert set(mcp.mt._loaded_servers) == {"a", "b"}
    assert mcp.mt.sync_mcp_tools() is False


# ───────────────── 事件类型表 ─────────────────

FACTORY = {
    "syncbase.ping": {"display_name": "出厂类型", "wake_prompt": "出厂模板", "note": "出厂提示", "priority": 5},
}


def _write(path: Path, types: dict) -> None:
    import yaml

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"event_types": types}, allow_unicode=True), encoding="utf-8")


@pytest.fixture
def events(monkeypatch, tmp_path):
    """项目根指向 tmp（出厂文件只带一个测试类型）；两张层文件按空起步；注册表用完还原。"""
    import infrastructure.config as config_module
    from domain.lifecycle import event_registry as er

    monkeypatch.setattr(config_module, "get_project_root", lambda: tmp_path)
    monkeypatch.setattr(config_module, "_code_root", lambda: tmp_path)
    _write(tmp_path / "config" / "event_types.yaml", FACTORY)
    er._registry._definitions["syncbase.ping"] = er._entry_from_cfg("syncbase.ping", dict(FACTORY["syncbase.ping"]))
    monkeypatch.setattr(er, "_module_types_layer", {})
    monkeypatch.setattr(er, "_override_layer", {})
    saved = dict(er._registry._definitions)
    yield er
    er._registry._definitions.clear()
    er._registry._definitions.update(saved)


def _module_file(root: Path) -> Path:
    return root / "config" / "module_event_types.yaml"


def _override_file(root: Path) -> Path:
    return root / "config" / "event_templates_override.yaml"


def test_sync_picks_up_module_types_registered_by_another_process(events, tmp_path):
    _write(_module_file(tmp_path), {"syncdemo.tick": {"display_name": "演示", "wake_prompt": "{chat} 来消息了",
                                                     "payload_schema": {"chat": "string"}}})
    assert events.sync_event_types() is True
    entry = events.get_event_type("syncdemo.tick")
    assert entry is not None and entry.module == "syncdemo"
    assert events.resolve_prompt_template("syncdemo.tick") == "{chat} 来消息了"
    assert events.resolve_allowed_tools("syncdemo.tick") == ()
    assert events.sync_event_types() is False  # 文件没再动：什么都不做


def test_sync_follows_module_type_updates_and_unregistration(events, tmp_path):
    _write(_module_file(tmp_path), {"syncdemo.tick": {"wake_prompt": "一版"}})
    events.sync_event_types()
    _write(_module_file(tmp_path), {"syncdemo.tick": {"wake_prompt": "二版", "priority": 8}})
    assert events.sync_event_types() is True
    assert events.resolve_prompt_template("syncdemo.tick") == "二版"
    assert events.get_event_type("syncdemo.tick").priority == 8
    _write(_module_file(tmp_path), {})
    assert events.sync_event_types() is True
    assert events.get_event_type("syncdemo.tick") is None


def test_sync_applies_and_withdraws_a_template_override(events, tmp_path):
    """主进程改了全局唤醒模板：执行进程跟过去；撤了，回到出厂。"""
    _write(_override_file(tmp_path), {"syncbase.ping": {"wake_prompt": "自定义模板"}})
    assert events.sync_event_types() is True
    assert events.resolve_prompt_template("syncbase.ping") == "自定义模板"
    _write(_override_file(tmp_path), {"syncbase.ping": {"wake_prompt": "换过一次"}})
    assert events.sync_event_types() is True
    assert events.resolve_prompt_template("syncbase.ping") == "换过一次"
    _override_file(tmp_path).unlink()
    assert events.sync_event_types() is True
    assert events.resolve_prompt_template("syncbase.ping") == "出厂模板"


def test_sync_also_follows_the_note_layer(events, tmp_path):
    """提示层（note）和事件层同构：注册表带 note_template 时，对账也跟着文件走。"""
    from dataclasses import fields

    if "note_template" not in {f.name for f in fields(events.get_event_type("syncbase.ping"))}:
        pytest.skip("这个注册表还没有提示层")
    _write(_override_file(tmp_path), {"syncbase.ping": {"wake_prompt": "自定义模板", "note": "自定义提示"}})
    assert events.sync_event_types() is True
    assert events.resolve_prompt_template("syncbase.ping") == "自定义模板"
    assert events.get_event_type("syncbase.ping").note_template == "自定义提示"
    _write(_override_file(tmp_path), {"syncbase.ping": {"note": "只留提示"}})
    assert events.sync_event_types() is True
    assert events.resolve_prompt_template("syncbase.ping") == "出厂模板"
    assert events.get_event_type("syncbase.ping").note_template == "只留提示"
    _override_file(tmp_path).unlink()
    assert events.sync_event_types() is True
    assert events.get_event_type("syncbase.ping").note_template == "出厂提示"


def test_a_factory_type_wins_over_a_module_type_with_the_same_id(events, tmp_path):
    """模块类型只补缺（启动时就这样）：出厂已有同名的，重放也不抢。"""
    before = events.get_event_type("syncbase.ping")
    _write(_module_file(tmp_path), {"syncbase.ping": {"wake_prompt": "想盖出厂的"}, "syncdemo.tick": {"wake_prompt": "x"}})
    events.sync_event_types()
    assert events.get_event_type("syncbase.ping") == before
    assert events.get_event_type("syncdemo.tick") is not None


def test_an_override_for_an_unknown_type_is_ignored_and_types_from_elsewhere_untouched(events, tmp_path):
    from dataclasses import replace

    elsewhere = replace(events._entry_from_cfg("elsewhere.thing", {"wake_prompt": "别处登记的"}), module="ext")
    events._registry._definitions["elsewhere.thing"] = elsewhere
    _write(_override_file(tmp_path), {"elsewhere.thing": {"wake_prompt": "想改别处的"}, "ghost.type": {"wake_prompt": "没有的类型"}})
    assert events.sync_event_types() is False
    assert events.get_event_type("elsewhere.thing") == elsewhere
    assert events.get_event_type("ghost.type") is None


def test_an_unreadable_file_skips_this_tick(events, tmp_path):
    _module_file(tmp_path).write_text("event_types: [坏的", encoding="utf-8")
    assert events.sync_event_types() is False
    _write(_module_file(tmp_path), {"syncdemo.tick": {"wake_prompt": "好了"}})
    assert events.sync_event_types() is True
    assert events.get_event_type("syncdemo.tick") is not None


# ───────────────── 合起来，挂在 tick 循环上 ─────────────────


def test_sync_registries_runs_both_and_survives_one_failing(monkeypatch):
    import infrastructure.registry_sync as rs
    import interfaces.tools as tools
    from interfaces.tools import mcp_tools as mt

    calls: list[str] = []
    monkeypatch.setattr(tools, "_loaded", True)
    monkeypatch.setattr(rs, "_sync_app_tools", lambda: calls.append("app") or False)

    def boom():
        raise RuntimeError("枚举炸了")

    monkeypatch.setattr(mt, "sync_mcp_tools", boom)
    monkeypatch.setattr(rs, "_sync_events", lambda: calls.append("events") or True)
    assert rs.sync_registries() == {"mcp": False, "app_tools": False, "events": True}
    monkeypatch.setattr(mt, "sync_mcp_tools", lambda: calls.append("mcp") or True)
    assert rs.sync_registries() == {"mcp": True, "app_tools": False, "events": True}
    assert calls == ["app", "events", "mcp", "app", "events"]


def test_registries_are_not_touched_before_tools_are_loaded(monkeypatch):
    """工具还没装载的进程：装载时自然按现在的文件装，对账不用先跑一遍。"""
    import infrastructure.registry_sync as rs
    import interfaces.tools as tools
    from interfaces.tools import mcp_tools as mt

    monkeypatch.setattr(tools, "_loaded", False)
    monkeypatch.setattr(mt, "sync_mcp_tools", lambda: pytest.fail("不该对账"))
    # app 工具对账的同层闸在 _sync_app_tools 内部（_loaded 短路）——
    # 真函数照跑，但底层重载必须不被触发
    monkeypatch.setattr("domain.capability.lifecycle.load_registered_tools",
                        lambda *a, **kw: pytest.fail("不该重载 app 工具"))
    monkeypatch.setattr(rs, "_sync_events", lambda: False)
    assert rs.sync_registries() == {"mcp": False, "app_tools": False, "events": False}


def test_instance_cron_loop_syncs_before_every_tick(monkeypatch):
    """实例进程的每一拍：先对账，再唤醒。"""
    import infrastructure.registry_sync as rs
    import infrastructure.scheduler.cron_lifecycle as cron
    from infrastructure.http import server

    order: list[str] = []
    stop = threading.Event()

    def tick(**_):
        order.append("tick")
        if len(order) >= 4:
            stop.set()

    monkeypatch.setattr(rs, "sync_registries", lambda: order.append("sync"))
    monkeypatch.setattr(cron, "run_l4_tick", tick)
    monkeypatch.setenv("L4_CRON_INTERVAL", "1")
    knock = threading.Event()
    thread = threading.Thread(target=server._instance_cron_loop, args=("iid-sync", stop, knock), daemon=True)
    thread.start()
    try:
        for _ in range(200):
            if len(order) >= 4 or not thread.is_alive():
                break
            knock.set()  # 敲门让下一拍马上来，不用等满一拍
            knock.clear()
            thread.join(0.05)
        assert order == ["sync", "tick"] * 2
    finally:
        stop.set()
        knock.set()
        thread.join(5)
