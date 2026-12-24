"""建实例必须建在「数据根」下，不是引擎代码所在的目录。

实例发现只认 get_project_root()（= DIGITAL_LIFE_ROOT，没设就是代码根）下的
apps/<uuid>/config/app.yaml。init_instance 里写配置、建表、建 affair、配套
马仔本来就都按数据根解析，唯独实例目录以前按代码根拼。两个根是同一个目录时
（仓库里开发、装机首启后壳把代码平铺进数据根）没差别；另指数据根时（页面
e2e 的隔离引擎、带 DIGITAL_LIFE_ROOT 的开发启动）实例就建到了代码目录下——
名单里不出现，出厂预置的小满因此不可见、小力的内部群组不起来，代码目录的
apps/ 里还多出测试残留（2026-12-12 移植复查抓到）。
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

import infrastructure.config as ic


@pytest.fixture
def fresh_root(tmp_path, monkeypatch) -> Path:
    """全新的数据根：中文 + 空格，照真实用户目录的形态。"""
    root = tmp_path / "数据 根"
    root.mkdir()
    monkeypatch.setenv("DIGITAL_LIFE_ROOT", str(root))
    # init_instance 会直接改进程级的 DIGITAL_LIFE_INSTANCE_ID。monkeypatch.delenv 对「本来
    # 就没有」的变量不留还原记录——得自己记、自己还，不然这个实例身份会带到后面的
    # 测试里（实测：别的测试按「当前实例」写文件，写到了仓库自己的 apps/ 下）
    had = "DIGITAL_LIFE_INSTANCE_ID" in os.environ
    was = os.environ.get("DIGITAL_LIFE_INSTANCE_ID")
    # 注册表缓存是进程级的，同样记下原值、测完还原
    monkeypatch.setattr(ic, "_REGISTRY_CACHE", ic._REGISTRY_CACHE)
    monkeypatch.setattr(ic, "_REGISTRY_CACHE_FP", ic._REGISTRY_CACHE_FP)
    yield root
    if had:
        os.environ["DIGITAL_LIFE_INSTANCE_ID"] = was
    else:
        os.environ.pop("DIGITAL_LIFE_INSTANCE_ID", None)


def _code_root_apps() -> set[str]:
    apps = ic._code_root() / "apps"
    return {p.name for p in apps.iterdir()} if apps.is_dir() else set()


def test_new_instance_is_created_under_the_data_root(fresh_root):
    from infrastructure.bootstrap.instance import init_instance

    root = fresh_root
    before = _code_root_apps()

    inst_dir = init_instance("测试实例")

    assert inst_dir == root / "apps" / inst_dir.name
    assert ic._load_registry().get(inst_dir.name, {}).get("display_name") == "测试实例"
    assert _code_root_apps() == before, "实例被建到了引擎代码目录下"


def test_factory_presets_on_a_fresh_data_root_are_both_listed(fresh_root):
    """全新装机首启的出厂预置：小满 + 小力都进名单、内部群两个成员都在。"""
    from domain.app_groups import list_groups
    from infrastructure.bootstrap.instance import seed_factory_presets

    root = fresh_root
    before = _code_root_apps()

    seeded = seed_factory_presets()

    assert seeded, "出厂预置没建出来"
    owner, minion = seeded["owner_iid"], seeded["minion_iid"]
    assert seeded.get("group_gid"), "内部群没建起来"
    registry = ic._load_registry()
    assert registry[owner]["display_name"] == "小满"
    assert registry[minion]["display_name"] == "小力"
    for iid in (owner, minion):
        assert (root / "apps" / iid / "config" / "app.yaml").is_file()
    group = next(g for g in list_groups() if g["name"] == "内部群")
    assert set(group["members"]) == {owner, minion}
    assert seed_factory_presets() is None    # 闩已写：下次启动不重建
    assert _code_root_apps() == before, "出厂预置被建到了引擎代码目录下"


def test_owner_preset_persona_is_the_factory_standard(fresh_root):
    """出厂人设 = zhp 2026-12-24 定的那一版（他改完小满的人设后说「后续都采用我这一版本」）。

    锁四段的标题字：换措辞是产品决定，得连这条测试一起改，不能悄悄退回旧模板。
    """
    from infrastructure.bootstrap.instance import OWNER_PRESET_PERSONA, seed_factory_presets

    for section in ("## 唤醒", "## 回应", "## 开口的时候", "## 干活的方式：我是响应者，不是苦工"):
        assert section in OWNER_PRESET_PERSONA

    seeded = seed_factory_presets()
    assert seeded
    written = (fresh_root / "apps" / seeded["owner_iid"] / "persona" / "LIFE_PERSONA.md").read_text(encoding="utf-8")
    assert written == OWNER_PRESET_PERSONA
