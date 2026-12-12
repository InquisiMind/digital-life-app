"""DIGITAL_LIFE_ROOT 根目录重定向 + voice_sense.yaml 缺失自动生成。

全本地架构 M1（specs/local-first-architecture.md）：Mac 单机分发里 .app
bundle 内代码只读，运行数据/配置须落在用户数据根（壳启动前设置
DIGITAL_LIFE_ROOT）。本文件验证 infrastructure.config 的重定向语义：

  1. env 设置 → get_project_root 返回 env 路径（不校验存在）；
  2. env 未设置 → 原仓库根（parents[2]）行为不变；
  3. resolve_runtime_dir / get_instance_data_dir 等数据路径跟随重定向；
  4. config/voice_sense.yaml 缺失时 ensure_voice_sense_config 生成安全默认
     （enabled=false、web_voice.default_instance 空、stream_asr/doubao 空占位）。

env 全部经 monkeypatch 设置/删除，测试间零污染。
"""
from __future__ import annotations

import uuid
from pathlib import Path

import yaml

import infrastructure.config as ic

# tests/ 的上一级即仓库根，与 get_project_root() 未设置时的 parents[2] 等价
_REPO_ROOT = Path(__file__).resolve().parents[1]

# 看起来像实例 UUID 的串：resolve_instance_id 对它走注册表/目录查找，
# 两者都落空时原样返回（测试里 apps/ 为空，路径可精确断言）
_TEST_INSTANCE_ID = str(uuid.uuid4())


# ── ① env 设置 → 重定向 ───────────────────────────────────────────────


def test_env_redirect_returns_env_path(monkeypatch, tmp_path):
    """设置 DIGITAL_LIFE_ROOT 后 get_project_root 返回 env 路径；目录不存在也原样返回。"""
    root = tmp_path / "never-created-root"
    monkeypatch.setenv("DIGITAL_LIFE_ROOT", str(root))
    assert ic.get_project_root() == root


# ── ② env 未设置 → 行为不变 ────────────────────────────────────────────


def test_env_unset_keeps_repo_root(monkeypatch):
    """未设置时保持 parents[2] 仓库根行为；空串视同未设置。"""
    monkeypatch.delenv("DIGITAL_LIFE_ROOT", raising=False)
    assert ic.get_project_root() == _REPO_ROOT
    monkeypatch.setenv("DIGITAL_LIFE_ROOT", "")
    assert ic.get_project_root() == _REPO_ROOT


# ── ③ 数据路径函数跟随重定向 ───────────────────────────────────────────


def test_instance_paths_follow_redirect(monkeypatch, tmp_path):
    """apps/{id}/ 实例数据与全局 config/ 路径都经由重定向后的根解析。"""
    root = tmp_path / "dlroot"
    monkeypatch.setenv("DIGITAL_LIFE_ROOT", str(root))
    apps = root / "apps" / _TEST_INSTANCE_ID
    assert ic.resolve_runtime_dir(_TEST_INSTANCE_ID) == apps
    assert ic.get_instance_dir(_TEST_INSTANCE_ID) == apps
    assert ic.get_instance_data_dir(_TEST_INSTANCE_ID) == apps / "data"
    assert ic.get_instance_config_dir(_TEST_INSTANCE_ID) == apps / "config"
    assert ic.get_global_default_config_path() == root / "config" / "default.yaml"
    assert ic.get_voice_sense_config_path() == root / "config" / "voice_sense.yaml"


def test_instance_paths_unchanged_without_env(monkeypatch):
    """未设置 env 时数据路径回到仓库根布局（回归保护）。"""
    monkeypatch.delenv("DIGITAL_LIFE_ROOT", raising=False)
    apps = _REPO_ROOT / "apps" / _TEST_INSTANCE_ID
    assert ic.resolve_runtime_dir(_TEST_INSTANCE_ID) == apps
    assert ic.get_instance_data_dir(_TEST_INSTANCE_ID) == apps / "data"


# ── ④ voice_sense.yaml 缺失自动生成 ────────────────────────────────────


def test_voice_sense_autogenerate_safe_default(monkeypatch, tmp_path):
    """数据根缺 voice_sense.yaml → 生成安全默认：enabled=false、凭据全空。"""
    root = tmp_path / "dlroot"
    monkeypatch.setenv("DIGITAL_LIFE_ROOT", str(root))
    assert not (root / "config" / "voice_sense.yaml").exists()

    p = ic.ensure_voice_sense_config()
    assert p == root / "config" / "voice_sense.yaml"
    assert p.is_file()

    cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
    assert cfg["enabled"] is False
    wv = cfg["web_voice"]
    assert wv["default_instance"] == ""
    # stream_asr / doubao 空占位结构存在且凭据值为空（provider 等非凭据
    # 字段照抄骨架，不清空）
    assert set(wv["stream_asr"]) >= {"provider", "app_id", "api_key", "api_secret"}
    assert all(
        wv["stream_asr"][k] == "" for k in ("app_id", "api_key", "api_secret")
    )
    assert set(wv["doubao"]) >= {"app_id", "access_token"}
    assert wv["doubao"]["app_id"] == ""
    assert wv["doubao"]["access_token"] == ""
    assert wv["voxcpm"]["url"] == ""
    assert wv["voxcpm"]["api_key"] == ""
    # 骨架照抄仓库模板：非凭据字段保留（本仓 config/voice_sense.yaml 存在）
    assert wv["attention"]
    assert isinstance(wv["ambient"], bool)


def test_voice_sense_example_fallback_when_live_config_absent(monkeypatch, tmp_path):
    """bundle 里只有入库的出厂基线副本（voice_sense.example.yaml，没有活配置——
    干净 checkout / 云端出包就是这个形态）→ 骨架照抄它，凭据清空。
    此前第二候选的文件名写成 voice_sense.yaml.example（仓库里没有），这一层
    兜底是死的，直接掉到内置骨架。"""
    root = tmp_path / "dlroot"
    monkeypatch.setenv("DIGITAL_LIFE_ROOT", str(root))
    code_root = tmp_path / "bundle"
    (code_root / "config").mkdir(parents=True)
    (code_root / "config" / "voice_sense.example.yaml").write_text(
        "enabled: true\nweb_voice:\n  default_instance: iid-from-example\n  attention: user\n"
        "  stream_asr:\n    provider: iflytek_rtasr\n    app_id: placeholder-id\n"
        "  voxcpm:\n    url: ws://internal/ws\n    api_key: placeholder-key\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(ic, "_code_root", lambda: code_root)

    cfg = yaml.safe_load(ic.ensure_voice_sense_config().read_text(encoding="utf-8"))
    assert cfg["enabled"] is False                       # 永不自启语音采集
    wv = cfg["web_voice"]
    assert wv["attention"] == "user" and wv["stream_asr"]["provider"] == "iflytek_rtasr"
    assert wv["default_instance"] == ""                  # 实例绑定不照抄
    assert wv["stream_asr"]["app_id"] == "" and wv["voxcpm"] == {"url": "", "api_key": ""}


def test_voice_sense_builtin_fallback_without_templates(monkeypatch, tmp_path):
    """bundle 模板都不在时退内置骨架，字段结构与仓库模板对齐。"""
    root = tmp_path / "dlroot"
    monkeypatch.setenv("DIGITAL_LIFE_ROOT", str(root))
    monkeypatch.setattr(ic, "_code_root", lambda: tmp_path / "no-templates")

    p = ic.ensure_voice_sense_config()
    cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
    assert cfg["enabled"] is False
    wv = cfg["web_voice"]
    assert wv["default_instance"] == ""
    assert wv["stream_asr"] == {"provider": "", "app_id": "", "api_key": "", "api_secret": ""}
    assert wv["doubao"] == {"app_id": "", "access_token": ""}
    # 顶层结构键与仓库模板一致
    assert set(cfg) >= {"enabled", "kws", "asr", "dialog", "focus", "quiet_hours", "default_instance", "web_voice"}


def test_voice_sense_never_overwrites_existing(monkeypatch, tmp_path):
    """已存在的 voice_sense.yaml 原样返回，永不覆写。"""
    root = tmp_path / "dlroot"
    target = root / "config" / "voice_sense.yaml"
    target.parent.mkdir(parents=True)
    target.write_text(
        "enabled: false\nweb_voice:\n  default_instance: keep-me\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("DIGITAL_LIFE_ROOT", str(root))

    assert ic.ensure_voice_sense_config() == target
    cfg = yaml.safe_load(target.read_text(encoding="utf-8"))
    assert cfg["web_voice"]["default_instance"] == "keep-me"


def test_voice_sense_explicit_path(monkeypatch, tmp_path):
    """显式传 path 时不经重定向根，直接对指定文件生效。"""
    explicit = tmp_path / "elsewhere" / "voice_sense.yaml"
    monkeypatch.setenv("DIGITAL_LIFE_ROOT", str(tmp_path / "dlroot"))

    p = ic.ensure_voice_sense_config(explicit)
    assert p == explicit
    assert explicit.is_file()
    assert yaml.safe_load(explicit.read_text(encoding="utf-8"))["enabled"] is False
