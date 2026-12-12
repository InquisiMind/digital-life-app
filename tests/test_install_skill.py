"""install_skill 沙箱：本地 SKILL.md 目录/.md 直链安装 + frontmatter 校验闸。"""

from __future__ import annotations

import textwrap

import pytest

from domain.capability import lifecycle


@pytest.fixture()
def sandbox_root(tmp_path, monkeypatch):
    monkeypatch.setattr("infrastructure.config.get_project_root", lambda: tmp_path)
    return tmp_path


def _write_skill(d, name="demo_skill", desc="演示技能包"):
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(textwrap.dedent(f"""
        ---
        name: {name}
        description: {desc}
        version: 1.0.0
        ---

        # 演示正文
    """).strip(), encoding="utf-8")   # 显式 UTF-8：Windows 默认 cp1252/cp936 写中文会炸


def test_local_dir_install_ok(sandbox_root):
    src = sandbox_root / "pkg" / "demo_skill"
    _write_skill(src)
    out = lifecycle.install_skill_from_source(source=str(src), scope="shared")
    assert out["ok"] is True, out
    installed = sandbox_root / out["file_path"]
    assert installed.is_file()
    text = installed.read_text(encoding="utf-8")
    assert "name: demo_skill" in text  # frontmatter 原样保留


def test_missing_description_rejected(sandbox_root):
    src = sandbox_root / "pkg" / "bad"
    src.mkdir(parents=True)
    (src / "SKILL.md").write_text("---\nname: bad\n---\n\n正文无描述\n", encoding="utf-8")
    out = lifecycle.install_skill_from_source(source=str(src), scope="shared")
    assert out["ok"] is False
    assert "description" in out["reason"]


def test_no_skill_md_rejected(sandbox_root):
    src = sandbox_root / "pkg" / "empty"
    src.mkdir(parents=True)
    (src / "a.txt").write_text("x")
    out = lifecycle.install_skill_from_source(source=str(src), scope="shared")
    assert out["ok"] is False
    assert "SKILL.md" in out["reason"]


def test_single_md_file_dir_accepted(sandbox_root):
    """单 .md 目录宽容：唯一根级 md 顶替 SKILL.md（业界单文件包形态）。"""
    src = sandbox_root / "pkg" / "solo"
    src.mkdir(parents=True)
    (src / "my_skill.md").write_text(
        "---\nname: solo\ndescription: 单文件包\n---\n\n正文\n", encoding="utf-8"
    )
    out = lifecycle.install_skill_from_source(source=str(src), scope="shared")
    assert out["ok"] is True, out


def test_bogus_source_rejected(sandbox_root):
    out = lifecycle.install_skill_from_source(source="/nonexistent/path/xyz", scope="shared")
    assert out["ok"] is False
