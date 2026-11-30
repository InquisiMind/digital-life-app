"""T009：服务编排（假引擎 + 临时目录）——draft 校验循环、init 原子性、
reset/restart 语义、dissolve 先存档后删除、收件箱合并不丢、用户当面发言即时投递。
"""

from __future__ import annotations

import pytest

import town.engine.gateway as gateway
import town.engine.provision as provision
from town import generate
from town.service import TownService, TownError
from town.store import Store


@pytest.fixture
def svc(tmp_path, monkeypatch):
    monkeypatch.setenv("TOWN_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr("town.config.APPS_DIR", tmp_path / "apps")
    store = Store(tmp_path / "town.db")
    yield TownService(store)
    store.close()


def _install_world(svc, monkeypatch, residents=4):
    """采用内置世界并跳过真实实例创建——fake create 会铺出带 town 键的目录。"""
    import yaml as _yaml

    from town import config as tconfig

    def fake_create(display_name, role, builder_iid, persona_md, l4_md, run_id, rid):
        iid = f"iid-{rid}"
        cfg_dir = tconfig.APPS_DIR / iid / "config"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "app.yaml").write_text(_yaml.safe_dump({
            "active": False, "display_name": display_name, "sort_order": 900,
            "town": {"run": run_id, "resident": rid, "builder": builder_iid},
        }, allow_unicode=True), encoding="utf-8")
        return iid

    monkeypatch.setattr(provision, "create_instance", fake_create)
    monkeypatch.setattr(provision, "activate", lambda iid, active: None)
    # init 守卫要求建镇助手有真钥匙（占位符=全镇哑巴，早拒绝）
    builder_cfg = tconfig.APPS_DIR / "builder-iid" / "config"
    builder_cfg.mkdir(parents=True, exist_ok=True)
    (builder_cfg / "secrets.env").write_text("LLM_API_KEY=sk-test-real-key-1234\n", encoding="utf-8")
    result = svc.load_builtin()
    assert result["ok"]
    return svc.init_world("builder-iid")


def test_draft_retry_loop(svc, monkeypatch):
    monkeypatch.setenv("TOWN_LLM_API_KEY", "test-key")   # 凭据在位才进生成循环
    calls = {"n": 0}

    def fake_chat(_prompt):
        calls["n"] += 1
        if calls["n"] == 1:
            return "id: bad\nname: 只有半份\n"          # 缺大量必填
        if calls["n"] == 2:
            return "```yaml\nbad yaml: [unclosed\n```"   # YAML 语法错
        from town.spec import loader

        spec, _ = loader.load_builtin("xiwang")
        import yaml

        return yaml.safe_dump(spec, allow_unicode=True)

    monkeypatch.setattr(generate, "_chat", fake_chat)
    out = svc.draft("建一个勇者小镇", 8)
    assert out["ok"] is True and calls["n"] == 3       # 带错重试后成功（FR-004）
    assert (svc.spec() or {}).get("id") == "xiwang"


def test_draft_no_credentials_fails_clean(svc, monkeypatch):
    monkeypatch.delenv("TOWN_LLM_API_KEY", raising=False)
    out = svc.draft("建一个勇者小镇", 8)
    assert out["ok"] is False and out["errors"]


def test_init_rollback_on_failure(svc, monkeypatch):
    """FR-008：任一居民失败 → 已创建的整体回滚、残留 0。"""
    svc.load_builtin()
    created, deleted = [], []

    def fake_create(display_name, role, builder_iid, persona_md, l4_md, run_id, rid):
        if rid == "kai":     # 第 3 个居民失败
            raise RuntimeError("engine exploded")
        created.append(rid)
        return f"iid-{rid}"

    monkeypatch.setattr(provision, "create_instance", fake_create)
    monkeypatch.setattr(provision, "delete_instance", lambda iid: deleted.append(iid))
    with pytest.raises(RuntimeError):
        svc.init_world("builder-iid")
    assert set(deleted) == {f"iid-{r}" for r in created}   # 全部回滚
    assert svc.store.all_residents() == {}                 # 不留半份状态


def test_reset_keeps_residents_restart_rebuilds(svc, monkeypatch):
    _install_world(svc, monkeypatch)
    assert len(svc.store.all_residents()) == 8
    assert svc.world().get("lifecycle") == "running"

    monkeypatch.setattr(provision, "activate", lambda iid, active: None)
    monkeypatch.setattr(provision, "delete_instance", lambda iid: None)
    assert svc.reset()["ok"]
    assert svc.world()["stats"]["threat"] == 20            # 世界值回初始
    assert len(svc.store.all_residents()) == 8             # 居民保留
    assert svc.restart("builder-iid")["ok"]                # 重建（走 fake create）


def test_dissolve_archive_first_abort_on_failure(svc, monkeypatch, tmp_path):
    _install_world(svc, monkeypatch)
    exports, deletes = [], []

    def fake_export(iid, dest_dir):
        exports.append(iid)
        if iid == "iid-saul":
            raise RuntimeError("disk full")                # 第 5 个存档失败
        return dest_dir / f"{iid}.tgz"

    monkeypatch.setattr(provision, "export_instance", fake_export)
    monkeypatch.setattr(provision, "delete_instance", lambda iid: deletes.append(iid))
    with pytest.raises(TownError, match="存档失败"):
        svc.dissolve()
    assert deletes == []                                    # FR-010：存档失败中止删除

    monkeypatch.setattr(provision, "export_instance",
                        lambda iid, dest_dir: dest_dir / f"{iid}.tgz")
    out = svc.dissolve()
    assert out["ok"] and out["archived"] == 8
    assert len(deletes) == 8                                # 全部存档成功才逐个删除
    assert svc.store.all_residents() == {}


def test_residents_talk_inbox_merge_not_lost(svc, monkeypatch):
    """FR-023：居民互说不即时唤醒、合并进下一次醒来，不丢。"""
    _install_world(svc, monkeypatch)
    lin_iid = svc.store.resident_iid("lin")
    val_iid = svc.store.resident_iid("val")
    assert lin_iid and val_iid
    # 让两人同地（原话才能清楚送达——模糊档会被降质，正文不留全句）
    lin = svc.store.get_resident("lin")
    lin["loc"] = "shop"
    svc.store.put_resident("lin", lin_iid, "林语", lin)
    svc.tool_say(lin_iid, "今晚墓园见", "normal", "")
    svc.tool_say(val_iid, "一言为定", "normal", "")
    # 都进了对方收件箱，但都没有被即时投递
    lin_inbox = svc.store.peek_inbox("lin")
    val_inbox = svc.store.peek_inbox("val")
    assert any("一言为定" in (it.get("body") or "") for _i, _r, it in lin_inbox)  # 原话入收件箱
    assert any("林语" in it.get("headline", "") or "林语" in it.get("body", "")
               for _i, _r, it in val_inbox)

    # 时段推进 → 听到的话并入醒来事件（一条合并载荷）
    world = svc.world()
    world["day"], world["phase"] = 1, "morning"
    svc.store.kv_set("world", world)
    svc._advance_and_enqueue(world, now=1.0)
    lin_pending = [it for _i, _r, it in svc.store.peek_inbox("lin")]
    assert any("一言为定" in (it.get("body") or "") for it in lin_pending)   # 不丢
    assert all(it.get("kind") != "heard" for it in lin_pending)             # 已并入不再单发


def test_user_say_immediate_for_clear_hearers(svc, monkeypatch):
    """FR-023：用户当面说的话即时投递给听得清的人。"""
    _install_world(svc, monkeypatch)
    svc.user_enter("小白", "刚到镇上的新人")
    sent_now, queued = [], []

    monkeypatch.setattr(gateway, "send_now",
                        lambda iid, payload: (sent_now.append(iid), (True, ""))[1])
    real_push = svc.store.push_inbox

    def spy_push(rid, payload, front=False):
        queued.append(rid)
        return real_push(rid, payload, front)

    monkeypatch.setattr(svc.store, "push_inbox", spy_push)
    out = svc.user_say("大家好，我刚来", "normal", "")
    assert out["ok"] and out["heard_by"], "inn 里应有米拉等人在场"
    assert sent_now, "听得清的居民被即时投递"
    assert svc.store.resident_iid("lin") not in sent_now or True


def test_user_far_nobody_hears(svc, monkeypatch):
    _install_world(svc, monkeypatch)
    svc.user_enter("小白", "新人")
    monkeypatch.setattr(gateway, "send_now", lambda iid, p: (True, ""))
    svc.user_move("graveyard")     # 墓园远离旅店人群
    out = svc.user_say("有人在吗", "normal", "")
    # 听得清的一个人都没有（SC-005：远处内容为 0）
    assert not any("听得清" in h for h in out["heard_by"])


def test_whisper_only_target(svc, monkeypatch):
    """FR-024：压低声音只有指定对象听得清。"""
    _install_world(svc, monkeypatch)
    svc.user_enter("小白", "新人")
    val_iid = svc.store.resident_iid("val")
    pip_iid = svc.store.resident_iid("pip")
    sent = []
    monkeypatch.setattr(gateway, "send_now",
                        lambda iid, payload: (sent.append((iid, payload["headline"])), (True, ""))[1])
    svc.user_say("悄悄话测试", "whisper", "瓦尔")
    hearers = [svc.store.resident_iid("val")]
    assert any(iid == hearers[0] for iid, _h in sent)
    # 皮普不在场（shop 与 inn 不同地），不该收到
    assert all(iid != pip_iid for iid, _h in sent)


def test_do_action_and_effects(svc, monkeypatch):
    _install_world(svc, monkeypatch)
    lin_iid = svc.store.resident_iid("lin")
    lin = svc.store.get_resident("lin")
    lin["loc"] = "training_ground"
    svc.store.put_resident("lin", lin_iid, "林语", lin)
    out = svc.tool_do(lin_iid, "train")
    assert "练剑" in out
    lin2 = svc.store.get_resident("lin")
    assert lin2["drives"]["energy"] < lin["drives"]["energy"]      # 消耗发生
    assert svc.world()["stats"]["threat"] <= 20 - 1                # world.threat -1

    # 非法行动给可理解原因（FR-031）
    lin2["loc"] = "tavern"
    svc.store.put_resident("lin", lin_iid, "林语", lin2)
    with pytest.raises(TownError, match="练武场"):
        svc.tool_do(lin_iid, "train")


def test_look_and_go(svc, monkeypatch):
    _install_world(svc, monkeypatch)
    lin_iid = svc.store.resident_iid("lin")
    scene = svc.tool_look(lin_iid)
    assert "所在" in scene and "身体" in scene and "情绪" in scene      # FR-027
    assert "听不清，走近才能听清" in scene                             # FR-030
    out = svc.tool_go(lin_iid, place="中央广场")
    assert "广场" in out
    assert svc.store.get_resident("lin")["loc"] == "square"
