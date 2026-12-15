"""系统级写入器（config_center._write_sysyaml_updates）段切分契约。

2026-11-11 实锤：旧实现段边界记成 [start, len(lines)]——除首个顶层键外
所有段都是空区间，导致：
1. 每次保存把「更新段」整块追加到文件尾，重复顶层键无限增殖
   （现场 local.yaml 堆到 16 个 perception 段）；
2. 涉及段从空内容合并，「留空保存=保留当前值」失真——只存 app_id
   不带 token 的那次保存把此前存好的 access_token 静默抹掉
   （PyYAML 顶层重复键后者胜），系统级豆包凭据当场残废。
本文件锁定：段边界正确、重复顶层键收敛（后者胜+前者补缺自愈）、
注释保留、secret 留空保留。
"""

from __future__ import annotations

import yaml

from application.console.config_center import ConfigCenterWorkflow


def _sysyaml_path(tmp_path, monkeypatch):
    path = tmp_path / "config" / "local.yaml"
    import application.console.config_center as cc

    monkeypatch.setattr(cc, "get_system_config_path", lambda: path)
    return path


def _wf_update(tmp_path, monkeypatch, values: dict) -> ConfigCenterWorkflow:
    _sysyaml_path(tmp_path, monkeypatch)
    wf = ConfigCenterWorkflow()
    result = wf.update_config(values, employee_id=None)
    assert result.status_code == 200, result.payload
    return wf


def _top_keys(text: str) -> list[str]:
    return [
        ln.split(":", 1)[0].strip()
        for ln in text.splitlines()
        if ln and not ln[0].isspace() and not ln.lstrip().startswith("#")
    ]


def test_repeated_saves_do_not_duplicate_top_level_segments(tmp_path, monkeypatch):
    """连续两次保存后文件不得出现重复顶层键（11-11 现场：16 个 perception 段）。"""
    _wf_update(tmp_path, monkeypatch, {"voice.doubao_api_key": "k-one"})
    _wf_update(tmp_path, monkeypatch, {"voice.doubao_api_key": "k-two"})
    text = (tmp_path / "config" / "local.yaml").read_text(encoding="utf-8")
    keys = _top_keys(text)
    assert keys.count("perception") == 1, keys
    data = yaml.safe_load(text)
    assert data["perception"]["doubao"]["api_key"] == "k-two"


def test_secret_kept_when_omitted_and_existing_segment_merged(tmp_path, monkeypatch):
    """留空保存=保留当前值：带 api_key 存一次、再只存别的叶子，密钥不丢。

    （原契约载体是 app_id/token 两件套；2026-12-12 单钥匙收口后同段叶子
    换 barge_in_scope 演同一件事——secret 不在本次 payload = 保留现值。）"""
    _wf_update(
        tmp_path, monkeypatch,
        {"voice.doubao_api_key": "k-a", "voice.barge_in_scope": "anyone"},
    )
    _wf_update(tmp_path, monkeypatch, {"voice.barge_in_scope": "user"})
    data = yaml.safe_load((tmp_path / "config" / "local.yaml").read_text(encoding="utf-8"))
    assert data["perception"]["doubao"] == {"api_key": "k-a"}
    assert data["perception"]["barge_in_scope"] == "user"


def test_duplicate_segments_collapsed_and_dropped_key_healed(tmp_path, monkeypatch):
    """已被旧写入器写坏的文件自愈：重复 perception 段收敛为一段，
    且最后一次保存丢掉的 api_key 从前段补回（后者胜、前者补缺）。"""
    path = _sysyaml_path(tmp_path, monkeypatch)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "appearance:\n"
        "  theme: light\n"
        "perception:\n"
        "  doubao:\n"
        "    api_key: key-kept\n"
        "  barge_in_scope: registered\n"
        "security:\n"
        "  policy: loose\n"
        "perception:\n"
        "  stream_asr:\n"
        "    provider: volc_sauc\n"
        "  doubao:\n"
        "    app_id: '8021-old'\n"
        "  barge_in_scope: registered\n",
        encoding="utf-8",
    )
    _wf_update(tmp_path, monkeypatch, {"voice.barge_in_scope": "user"})
    text = path.read_text(encoding="utf-8")
    keys = _top_keys(text)
    assert keys.count("perception") == 1, keys
    data = yaml.safe_load(text)
    assert data["perception"]["doubao"]["api_key"] == "key-kept"
    # 前段有、尾段被旧写入器丢掉的 api_key 自愈补回（barge 更新不伤邻段叶子）
    assert data["perception"]["stream_asr"]["provider"] == "volc_sauc"
    assert data["perception"]["barge_in_scope"] == "user"
    assert data["appearance"] == {"theme": "light"}
    assert data["security"] == {"policy": "loose"}


def test_comments_of_untouched_segments_preserved(tmp_path, monkeypatch):
    """未涉及段的原文（含段头注释）逐字保留。"""
    path = _sysyaml_path(tmp_path, monkeypatch)
    path.parent.mkdir(parents=True, exist_ok=True)
    original = (
        "# custom_providers：自定义供应商档案（手工维护区）\n"
        "custom_providers:\n"
        "  - name: provider-x\n"
        "    api_key: sk-x\n"
        "\n"
        "# 外观：跟随系统\n"
        "appearance:\n"
        "  theme: light\n"
    )
    path.write_text(original, encoding="utf-8")
    _wf_update(tmp_path, monkeypatch, {"voice.doubao_api_key": "k-c"})
    text = path.read_text(encoding="utf-8")
    assert "# custom_providers：自定义供应商档案（手工维护区）" in text
    assert "custom_providers:\n  - name: provider-x\n    api_key: sk-x" in text
    assert "# 外观：跟随系统" in text
    data = yaml.safe_load(text)
    assert data["perception"]["doubao"]["api_key"] == "k-c"


def test_new_top_level_key_appended_once(tmp_path, monkeypatch):
    """新顶层键只追加一次，不重复。"""
    _wf_update(tmp_path, monkeypatch, {"voice.doubao_api_key": "k-d"})
    _wf_update(tmp_path, monkeypatch, {"security.policy": "ask"})
    text = (tmp_path / "config" / "local.yaml").read_text(encoding="utf-8")
    keys = _top_keys(text)
    assert keys.count("perception") == 1 and keys.count("security") == 1
    data = yaml.safe_load(text)
    assert data["security"] == {"policy": "ask"}


def test_col0_list_section_survives_unrelated_save(tmp_path, monkeypatch):
    """顶格列表值段（custom_providers 卡清单）过无关保存不丢卡。

    2026-11-11 实锤：`- name:` 顶格书写被键行扫描当顶层键切碎段，一次
    设置保存把三张供应商卡删剩一张（zhp 现场）。"""
    _sysyaml_path(tmp_path, monkeypatch)
    f = tmp_path / "config" / "local.yaml"
    f.parent.mkdir(parents=True, exist_ok=True)   # 夹具只 patch 不建目录
    f.write_text(
        "custom_providers:\n"
        "- name: deepseek-official\n"
        "  api_key: k1\n"
        "- name: provider-zuqi\n"
        "  api_key: k2\n"
        "default_provider: provider-zuqi\n"
        "appearance:\n"
        "  theme: dark\n",
        encoding="utf-8",
    )
    ConfigCenterWorkflow._write_sysyaml_updates({"appearance.theme": "light"}, f)
    names = [c["name"] for c in yaml.safe_load(f.read_text(encoding="utf-8"))["custom_providers"]]
    assert names == ["deepseek-official", "provider-zuqi"]


def test_duplicated_list_section_folds_by_name(tmp_path, monkeypatch):
    """未触碰的重复列表段按 name 逐项合并（前段补缺、后段同名胜）。

    老写入器年代的重复段残留里，卡清单可能分散在前后段——折叠必须保
    全集，不能用首段原文丢弃后段（另一处现场丢卡根因）。"""
    _sysyaml_path(tmp_path, monkeypatch)
    f = tmp_path / "config" / "local.yaml"
    f.parent.mkdir(parents=True, exist_ok=True)   # 夹具只 patch 不建目录
    f.write_text(
        "custom_providers:\n"
        "- name: zhipu-coding\n"
        "appearance:\n"
        "  theme: dark\n"
        "custom_providers:\n"
        "- name: deepseek-official\n"
        "- name: provider-zuqi\n",
        encoding="utf-8",
    )
    ConfigCenterWorkflow._write_sysyaml_updates({"appearance.theme": "light"}, f)
    names = [c["name"] for c in yaml.safe_load(f.read_text(encoding="utf-8"))["custom_providers"]]
    assert set(names) == {"zhipu-coding", "deepseek-official", "provider-zuqi"}
    # 反向：后段同名卡更新胜出，前段其余卡保留
    f.write_text(
        "custom_providers:\n"
        "- name: a\n"
        "  api_key: old\n"
        "- name: b\n"
        "appearance:\n"
        "  theme: dark\n"
        "custom_providers:\n"
        "- name: a\n"
        "  api_key: new\n",
        encoding="utf-8",
    )
    ConfigCenterWorkflow._write_sysyaml_updates({"appearance.theme": "light"}, f)
    cards = {c["name"]: c.get("api_key") for c in yaml.safe_load(f.read_text(encoding="utf-8"))["custom_providers"]}
    assert cards == {"a": "new", "b": None}
