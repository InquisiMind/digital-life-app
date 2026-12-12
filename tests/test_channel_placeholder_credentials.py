"""占位值不算凭据：init_instance 模板给「还没填」的格子写的示例值，判断「飞书通道
配没配」时要当成没填。

出处只有一个：infrastructure.bootstrap.instance 的占位常量 + is_template_placeholder。
使用点：通道注册表（起不起适配器、热重载签名）、通道状态接口。2026-12-12 按真实
安装摆法模拟全新装机首启抓到——占位值被当成已配置，新实例拿它去连飞书，看门狗
按退避一遍遍重建，实例日志里一直堆连接失败的调用栈，状态还显示「已连接」。
"""
from __future__ import annotations

import sys
import types

APP_ID_PH = "cli_xxxxxxxxx"
SECRET_PH = "你的飞书 App Secret"
REAL_ID = "cli_a1b2c3d4e5f6a7b8"
REAL_SECRET = "sec_real_123"


def test_only_the_template_values_count_as_placeholders():
    from infrastructure.bootstrap.instance import is_template_placeholder

    for value in (APP_ID_PH, f"  {APP_ID_PH} ", "cli_xxxxxxxxxxxxx", SECRET_PH):
        assert is_template_placeholder(value), value
    for value in (REAL_ID, REAL_SECRET, "", None):
        assert not is_template_placeholder(value), value


def test_template_writes_exactly_those_placeholders(tmp_path, monkeypatch):
    """模板照旧写占位值（告诉手工改文件的人这一格填什么）；传了真值就写真值。"""
    from infrastructure.bootstrap import instance as bi

    monkeypatch.setenv("DIGITAL_LIFE_ROOT", str(tmp_path))
    for name, kwargs, app_id in (("未填", {}, f'"{APP_ID_PH}"'), ("已填", {"feishu_app_id": REAL_ID}, REAL_ID)):
        d = tmp_path / name
        (d / "config").mkdir(parents=True)
        bi._gen_config(d, "甲", model="m", **kwargs)
        app = (d / "config" / "app.yaml").read_text(encoding="utf-8")
        env = (d / "config" / "secrets.env").read_text(encoding="utf-8")
        assert f"app_id: {app_id}" in app
        assert f"FEISHU_APP_SECRET={SECRET_PH}" in env


def _fake_feishu_module(monkeypatch) -> list[dict]:
    """不导入真适配器（lark SDK + 模块级读实例配置）：记下构造参数。"""
    built: list[dict] = []

    class FakeAdapter:
        def __init__(self, **kwargs):
            built.append(kwargs)

    fake = types.ModuleType("interfaces.ingress.feishu")
    fake.FeishuAdapter = FakeAdapter
    monkeypatch.setitem(sys.modules, "interfaces.ingress.feishu", fake)
    monkeypatch.delenv("FEISHU_APP_SECRET", raising=False)
    return built


def test_placeholder_credentials_build_no_adapter_and_no_signature(monkeypatch):
    """占位值 = 没配：不起飞书适配器，热重载签名里也没有它。"""
    from interfaces.ingress import registry as reg

    built = _fake_feishu_module(monkeypatch)
    cfg = {"type": "feishu", "app_id": APP_ID_PH}
    secrets = {"FEISHU_APP_SECRET": SECRET_PH}
    assert reg._build_feishu(cfg, secrets) is None
    assert reg.channel_signatures({"channels": {"feishu": cfg}}, secrets) == {}
    assert built == []


def test_real_credentials_still_build_the_adapter(monkeypatch):
    from interfaces.ingress import registry as reg

    built = _fake_feishu_module(monkeypatch)
    cfg = {"type": "feishu", "app_id": REAL_ID, "feishu_domain": "https://open.larksuite.com"}
    secrets = {"FEISHU_APP_SECRET": REAL_SECRET}
    assert reg._build_feishu(cfg, secrets) is not None
    assert built == [{"app_id": REAL_ID, "app_secret": REAL_SECRET, "domain": "https://open.larksuite.com"}]
    assert set(reg.channel_signatures({"channels": {"feishu": cfg}}, secrets)) == {"feishu"}


def test_channel_status_says_unconfigured_while_values_are_placeholders(tmp_path, monkeypatch):
    """状态接口和起适配器那边同源：还占着位就不说「已连接」。"""
    from application.api import system_routes

    monkeypatch.setattr(system_routes, "get_project_root", lambda: tmp_path)
    cfg_dir = tmp_path / "apps" / "i-a" / "config"
    cfg_dir.mkdir(parents=True)

    def status(app_id: str, secret: str) -> str:
        (cfg_dir / "app.yaml").write_text(
            f'display_name: 甲\nchannels:\n  feishu:\n    type: feishu\n    app_id: "{app_id}"\n',
            encoding="utf-8")
        (cfg_dir / "secrets.env").write_text(f"FEISHU_APP_SECRET={secret}\n", encoding="utf-8")
        return system_routes._read_channel_status("i-a")[0]["status"]

    assert status(APP_ID_PH, SECRET_PH) == "unconfigured"
    assert status(APP_ID_PH, REAL_SECRET) == "unconfigured"
    assert status(REAL_ID, SECRET_PH) == "unconfigured"
    assert status(REAL_ID, REAL_SECRET) == "connected"


def test_migration_script_knows_the_same_app_id_placeholders():
    """迁移脚本自己也认占位 App ID——两份名单不许各长各的。"""
    from infrastructure.bootstrap.instance import FEISHU_APP_ID_PLACEHOLDERS
    from scripts.migrate_messenger_to_channels import PLACEHOLDER_APP_IDS

    assert set(PLACEHOLDER_APP_IDS) == set(FEISHU_APP_ID_PLACEHOLDERS)
