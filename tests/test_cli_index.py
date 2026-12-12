"""cli_index 测试：词典×PATH 探测 → 一行索引（元理①「知道有什么」）。"""

from __future__ import annotations

import domain.capability.cli_index as ci
from domain.capability.cli_index import detect_installed_clis, render_cli_index_line


def test_detect_returns_dict_entries(monkeypatch):
    monkeypatch.setattr(ci.shutil, "which", lambda n: "/usr/bin/git" if n == "git" else None)
    found = detect_installed_clis()
    assert found == [("git", "版本管理")]


def test_render_line_format(monkeypatch):
    monkeypatch.setattr(ci.shutil, "which", lambda n: "/usr/bin/x" if n in ("git", "ffmpeg") else None)
    line = render_cli_index_line()
    assert line.startswith("本机 CLI（terminal 直接可用）：")
    assert "git(版本管理)" in line and "ffmpeg(音视频转码/剪辑)" in line


def test_empty_env_returns_empty(monkeypatch):
    monkeypatch.setattr(ci.shutil, "which", lambda n: None)
    assert render_cli_index_line() == ""


def test_cap_limits_line(monkeypatch):
    # 全部词典条目都在 → 输出截到 cap，不超长
    monkeypatch.setattr(ci.shutil, "which", lambda n: "/usr/bin/x")
    found = detect_installed_clis()
    assert len(found) <= ci._INDEX_CAP


def test_scheduler_workspace_block_excludes_cli_line(monkeypatch):
    """2026-12-02 拆分：CLI 索引独立稳块（_sys_tool=cli_index），workspace 不再混装。

    语法面仍然不预注入（靠 --help 现场发现，标准用法不变）。
    """
    from domain.lifecycle import scheduler
    monkeypatch.setattr(ci.shutil, "which", lambda n: "/usr/bin/git" if n == "git" else None)
    out = scheduler._render_workspace_intro("test_instance")
    assert "本机 CLI" not in out
    assert "--help" not in out  # 语法面不预注入


def test_config_entries_merge_and_priority(monkeypatch, tmp_path):
    """配置链（clis 段）：配置条目并入探测、优先于内置词典、同名升格。"""
    import textwrap
    cfg = tmp_path / "local.yaml"
    cfg.write_text(textwrap.dedent("""
        clis:
          lark:
            command: lark-cli
            desc: 飞书 CLI
          pandoc:
            command: pandoc
            desc: 文档转换
    """).strip(), encoding="utf-8")   # 显式 UTF-8：Windows 默认 cp1252/cp936 写中文会炸
    import domain.capability.cli_index as ci
    from infrastructure.config import get_project_root
    monkeypatch.setattr(ci, "configured_clis", lambda: {
        "lark": {"command": "lark-cli", "desc": "飞书 CLI"},
        "pandoc": {"command": "pandoc", "desc": "文档转换"},
    })
    monkeypatch.setattr(ci.shutil, "which", lambda n: "/usr/bin/x" if n in ("lark-cli", "git") else None)
    found = detect_installed_clis(limit=2)
    # 配置条目排最前且被探测到；未装的 pandoc 跳过；内置 git 顶位补齐
    assert found[0] == ("lark-cli", "飞书 CLI")
    assert ("git", "版本管理") in found
    assert all(n != "pandoc" for n, _ in found)  # 探测不到不出现
