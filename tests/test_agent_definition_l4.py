"""FR-014（006 小镇沙盒，2026-11-29 zhp 拍板）：普通实例按实例覆盖 L4 提示词。

- apps/{iid}/persona/L4_PROMPT.md 存在 → read_l4 整段返回文件内容；
- 缺失 → 回退 None（引擎用默认生命周期提示词），与改动前一致；
- 服务 id 的 overlay/定义层分支不受影响，实例分支不劫持服务。
"""

from __future__ import annotations

from domain.identity import agent_definition

IID = "11111111-1111-4111-8111-111111111111"
DEF_ID = "22222222-2222-4222-8222-222222222222"


def test_instance_l4_override(monkeypatch, tmp_path):
    monkeypatch.setattr("infrastructure.config.get_project_root", lambda: tmp_path)
    monkeypatch.setattr(
        "infrastructure.persistence.services_registry.resolve_service_def",
        lambda _sid: None,
    )

    # 无覆盖文件 → None（引擎回退默认提示词，行为不变）
    assert agent_definition.read_l4(IID) is None

    # 写入实例级覆盖 → 整段替换
    f = tmp_path / "apps" / IID / "persona" / "L4_PROMPT.md"
    f.parent.mkdir(parents=True)
    f.write_text("你是曦望镇的居民，天黑前回到旅店。", encoding="utf-8")
    assert agent_definition.read_l4(IID) == "你是曦望镇的居民，天黑前回到旅店。"


def test_service_overlay_unchanged_and_wins(monkeypatch, tmp_path):
    sid = "svc-l4-check"
    monkeypatch.setattr("infrastructure.config.get_project_root", lambda: tmp_path)
    monkeypatch.setattr(
        "infrastructure.persistence.services_registry.resolve_service_def",
        lambda _sid: DEF_ID,
    )
    overlay = tmp_path / "apps" / DEF_ID / "services" / sid / "persona"
    overlay.mkdir(parents=True)
    (overlay / "L4_PROMPT.md").write_text("服务覆盖", encoding="utf-8")
    monkeypatch.setattr(
        "infrastructure.config.resolve_runtime_dir",
        lambda _sid: tmp_path / "apps" / DEF_ID / "services" / sid,
    )

    # 服务走 overlay 分支；即使存在与服务同名的实例式目录也不被劫持
    stray = tmp_path / "apps" / sid / "persona"
    stray.mkdir(parents=True)
    (stray / "L4_PROMPT.md").write_text("不应被读到", encoding="utf-8")
    assert agent_definition.read_l4(sid) == "服务覆盖"
