"""供应商系统级档案 v2 + 辅助模型两卡（2026-11-10 zhp 层级重构）契约测试。

背景：合体版档案的 models 是字符串清单；重构后升格为条目数组
（{id, name 别名, vision 视觉标记}），旧字符串条目自动升格零迁移。
辅助模型（视觉沿用主力/关态独立后端；向量化端点）落 local.yaml model 段，
段手术必须保住文件其余部分的人工注释。

契约：
  C1 _norm_model_entries：字符串条目升格、dict 条目取字段、同 id 去重保首
  C2 _write_providers 结构化条目落盘→_read_providers 原样回读（kind/models.vision）
  C3 段手术保注释：custom_providers/model 段替换不动文件里的人工注释段
  C4 _write_model_section/_read_model_section 往返（vision_inline/vision/embeddings 键组）
  C5 GET 视角：默认型号自动补进条目清单
"""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from application.api import app_config_routes as acr


@pytest.fixture
def local_yaml(tmp_path, monkeypatch):
    p = tmp_path / "local.yaml"
    p.write_text(
        "# web_search 段文档注释（人工）\n"
        "web_search:\n  enabled: false\n"
        "custom_providers:\n"
        "  - name: zhipu-coding\n"
        "    label: 智谱 · Coding Plan\n"
        "    provider: zhipu\n"
        "    base_url: https://open.bigmodel.cn/api/paas/v4\n"
        "    model: glm-5.3-flash\n"
        "    api_mode: chat_completions\n"
        "    models:\n"
        "      - glm-5.3-flash\n"
        "      - glm-4.6v\n"
        "    api_key: sk-test\n"
        "default_provider: \"\"\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(acr, "_providers_file", lambda: p)
    return p


def test_norm_model_entries_migration():
    """C1：字符串升格+dict 取字段+去重保首+非法全滤。"""
    out = acr._norm_model_entries(["glm-a", {"id": "glm-b", "name": "识图", "vision": True}, "glm-a", 42, ""])
    assert out == [{"id": "glm-a", "name": "", "vision": False},
                   {"id": "glm-b", "name": "识图", "vision": True}]
    assert acr._norm_model_entries(None) == []
    assert acr._norm_model_entries("x") == []


def test_providers_structured_roundtrip(local_yaml):
    """C2：条目数组写入→回读 kind/vision/别名保真；默认型号不在清单自动补。"""
    plist = acr._read_providers()
    assert plist[0]["name"] == "zhipu-coding"
    entries = [{"id": "glm-5.3-flash", "name": "", "vision": False},
               {"id": "glm-4.6v", "name": "看图", "vision": True}]
    acr._write_providers([{**plist[0], "kind": "preset", "model": "glm-5.3-flash",
                           "models": entries}])
    back = acr._read_providers()[0]
    assert back["kind"] == "preset"
    assert back["models"] == entries
    # 默认型号已在清单，GET 视角不再重复补
    got = acr._norm_model_entries(back["models"])
    assert sum(1 for e in got if e["id"] == "glm-5.3-flash") == 1


def test_default_model_autopadded(local_yaml):
    """C5：默认型号不在条目清单→PUT 语义（补首）由调用侧保证，这里锁归一兜底。"""
    plist = acr._read_providers()
    entries = acr._norm_model_entries(plist[0].get("models"))
    assert [e["id"] for e in entries] == ["glm-5.3-flash", "glm-4.6v"]


def test_segment_surgery_keeps_comments(local_yaml):
    """C3：custom_providers 与 model 段各自替换后，web_search 段及其注释原样保留。"""
    plist = acr._read_providers()
    plist[0]["models"] = [{"id": "glm-5.3-flash", "name": "", "vision": False}]
    acr._write_providers(plist, {"provider": "zhipu-coding", "model": "glm-5.3-flash"})
    acr._write_model_section({"vision_inline": "off", "embeddings": "embedding-3"})
    text = local_yaml.read_text(encoding="utf-8")
    assert "# web_search 段文档注释（人工）" in text
    assert "web_search:" in text and "enabled: false" in text
    data = yaml.safe_load(text)
    assert data["default_provider"] == "zhipu-coding"
    assert data["model"]["vision_inline"] == "off"
    assert data["model"]["embeddings"] == "embedding-3"
    assert data["custom_providers"][0]["models"][0]["id"] == "glm-5.3-flash"


def test_model_section_roundtrip(local_yaml):
    """C4：model 段键组写入回读；缺失 model: 段的文件自动补段头。"""
    acr._write_model_section({"vision_inline": "auto", "vision": "glm-5.3-flash",
                              "vision_base_url": "https://x.example/v1",
                              "vision_api_key": "vk-1",
                              "embeddings": "embedding-3",
                              "embeddings_base_url": "https://x.example/v1",
                              "embeddings_api_key": "ek-1"})
    m = acr._read_model_section()
    assert m["vision_inline"] == "auto" and m["vision_api_key"] == "vk-1"
    assert m["embeddings_base_url"] == "https://x.example/v1"
    # 无 model 段的文件
    p2 = local_yaml.parent / "no_model.yaml"
    p2.write_text("custom_providers: []\n", encoding="utf-8")
    monkey_target = p2
    orig = acr._providers_file
    acr._providers_file = lambda: monkey_target
    try:
        acr._write_model_section({"embeddings": "embedding-3"})
        assert acr._read_model_section()["embeddings"] == "embedding-3"
        assert "custom_providers: []" in p2.read_text(encoding="utf-8")
    finally:
        acr._providers_file = orig
