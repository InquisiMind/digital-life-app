# -*- coding: utf-8 -*-
"""业务扩展装载总闸测试（2026-11-10 zhp 政策：取消注册而非删除）。

business/* 代码原样保留（AI 战略咨询相关工具不删），config/local.yaml
business.enabled 默认 false = 不激活（25 个业务工具/路由/定时任务全部
不注册）。支撑项目（老仓）是独立代码不受影响；置 true 即整线回装。
"""
import sys
from pathlib import Path

import pytest

import infrastructure.extension as ext


def _write_local_yaml(root: Path, enabled: bool) -> Path:
    cfg = root / "config"
    cfg.mkdir(parents=True, exist_ok=True)
    p = cfg / "local.yaml"
    p.write_text(f"business:\n  enabled: {str(enabled).lower()}\n", encoding="utf-8")
    return p


def _fake_business(root: Path) -> Path:
    """造一个假业务包：activate() 落 marker 文件。"""
    biz = root / "business"
    pkg = biz / "foo"
    pkg.mkdir(parents=True)
    (biz / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "activate.py").write_text(
        "from pathlib import Path\n"
        "def activate():\n"
        "    Path(__file__).parent.parent.with_name('marker').write_text('on')\n",
        encoding="utf-8",
    )
    return biz


@pytest.fixture(autouse=True)
def _purge_business_modules():
    """清掉测试期间 import 的 business 包缓存（2026-11-16 实案：gate 测试
    importlib.import_module('business.foo.activate') 时 tmp_path 在 sys.path
    最前，business 包以 tmp 为 __path__ 固化进 sys.modules 且 undo 不清——
    之后任何运行期 import business.* 的测试撞 ModuleNotFoundError）。"""
    yield
    import sys as _sys

    for name in [n for n in list(_sys.modules)
                 if n == "business" or n.startswith("business.")]:
        _sys.modules.pop(name, None)


def test_gate_off_by_default(tmp_path, monkeypatch):
    """无 business 配置段 → 默认不激活（产品仓缺省形态）。"""
    _write_local_yaml(tmp_path, enabled=False) if False else (tmp_path / "config").mkdir()
    monkeypatch.setattr("infrastructure.config.get_system_config_path",
                        lambda: tmp_path / "config" / "local.yaml")
    assert ext._business_enabled() is False


def test_gate_on_with_config(tmp_path, monkeypatch):
    _write_local_yaml(tmp_path, enabled=True)
    monkeypatch.setattr("infrastructure.config.get_system_config_path",
                        lambda: tmp_path / "config" / "local.yaml")
    assert ext._business_enabled() is True


def test_load_extensions_gate_off_skips_activation(tmp_path, monkeypatch):
    biz = _fake_business(tmp_path)
    monkeypatch.setattr(ext, "_business_root", lambda: biz)
    monkeypatch.setattr("infrastructure.config.get_system_config_path",
                        lambda: tmp_path / "config" / "local.yaml")
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / "local.yaml").write_text("business:\n  enabled: false\n", encoding="utf-8")
    monkeypatch.setattr(ext, "_loaded", False)
    monkeypatch.syspath_prepend(str(tmp_path))
    ext.load_extensions()
    assert not (tmp_path / "marker").exists(), "总闸关闭时不得激活业务包"
    assert ext._loaded is True


def test_load_extensions_gate_on_activates(tmp_path, monkeypatch):
    biz = _fake_business(tmp_path)
    monkeypatch.setattr(ext, "_business_root", lambda: biz)
    monkeypatch.setattr("infrastructure.config.get_system_config_path",
                        lambda: tmp_path / "config" / "local.yaml")
    _write_local_yaml(tmp_path, enabled=True)
    monkeypatch.setattr(ext, "_loaded", False)
    monkeypatch.syspath_prepend(str(tmp_path))
    ext.load_extensions()
    assert (tmp_path / "marker").exists(), "总闸开启时应激活业务包"
