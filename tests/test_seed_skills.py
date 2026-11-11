# -*- coding: utf-8 -*-
"""默认技能播种契约测试（2026-11-10 zhp：作息相关 skill 实例化时自动配置）。

旧账：DEFAULT_SKILLS 只写 app.yaml 声明、从不落盘文件——实例声明了技能
却拿不到内容。收口后声明即供给：init_instance / provision_first_minion
都经 _seed_skills 从内置目录（interfaces/skills/）拷贝，幂等不覆盖实例自改。
"""
import sys
from pathlib import Path

import infrastructure.bootstrap.instance as bi


def test_seed_skills_copies_builtin(tmp_path):
    bi._seed_skills(tmp_path)
    skills = tmp_path / "skills"
    for name in bi.DEFAULT_SKILLS:
        assert (skills / name / "SKILL.md").exists(), f"{name} 未播种"
    assert (skills / "daily_planner" / "SKILL.md").read_text(encoding="utf-8"), "内容为空"


def test_seed_skills_idempotent_keeps_instance_edits(tmp_path):
    bi._seed_skills(tmp_path)
    # 实例自改版本：改写 daily_planner 内容
    f = tmp_path / "skills" / "daily_planner" / "SKILL.md"
    f.write_text("# 实例自改版\n", encoding="utf-8")
    bi._seed_skills(tmp_path)  # 二次播种
    assert f.read_text(encoding="utf-8") == "# 实例自改版\n", "二次播种覆盖了实例自改"


def test_seed_skills_skips_missing_builtin(tmp_path, monkeypatch):
    monkeypatch.setattr(bi, "DEFAULT_SKILLS", ["__no_such_skill__", "self_review"])
    bi._seed_skills(tmp_path)
    assert (tmp_path / "skills" / "self_review" / "SKILL.md").exists()
    assert not (tmp_path / "skills" / "__no_such_skill__").exists(), "缺失内置不得建空目录"
