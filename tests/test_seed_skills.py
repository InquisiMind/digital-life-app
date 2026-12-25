# -*- coding: utf-8 -*-
"""默认技能播种契约测试（2026-11-10 zhp：作息相关 skill 实例化时自动配置）。

旧账：DEFAULT_SKILLS 只写 app.yaml 声明、从不落盘文件——实例声明了技能
却拿不到内容。收口后声明即供给：init_instance / provision_first_minion
都经 _seed_skills 从内置目录（interfaces/skills/）拷贝，幂等不覆盖实例自改。

2026-12-25 起双清单：BUILTIN_SKILLS 走内置播种；MODULE_SKILLS（模块技能书）
文件随模块出厂、走模块查找链供给（interfaces/skills.get_module_skills_dirs），
不播种——两份名字都进 app.yaml 的 skills: 启用声明。
"""
import sys
from pathlib import Path

import infrastructure.bootstrap.instance as bi


def test_seed_skills_copies_builtin(tmp_path):
    bi._seed_skills(tmp_path)
    skills = tmp_path / "skills"
    for name in bi.BUILTIN_SKILLS:
        assert (skills / name / "SKILL.md").exists(), f"{name} 未播种"
    assert (skills / "daily_planner" / "SKILL.md").read_text(encoding="utf-8"), "内容为空"


def test_module_skills_declared_not_seeded(tmp_path):
    """模块技能书只进启用声明、不播种：文件由模块查找链供给（2026-12-25）。

    播种了反而错——拷进实例 skills/ 会以「实例层」遮住模块链的供给源，模块
    升级换书时实例层永远吃旧版。声明在 app.yaml、内容跟模块走才对。"""
    bi._seed_skills(tmp_path)
    skills = tmp_path / "skills"
    assert bi.MODULE_SKILLS, "模块技能书清单不该为空"
    for name in bi.MODULE_SKILLS:
        assert name in bi.DEFAULT_SKILLS, f"{name} 该进启用声明"
        assert not (skills / name).exists(), f"{name} 不该被播种（内容归模块链供给）"


def test_seed_skills_idempotent_keeps_instance_edits(tmp_path):
    bi._seed_skills(tmp_path)
    # 实例自改版本：改写 daily_planner 内容
    f = tmp_path / "skills" / "daily_planner" / "SKILL.md"
    f.write_text("# 实例自改版\n", encoding="utf-8")
    bi._seed_skills(tmp_path)  # 二次播种
    assert f.read_text(encoding="utf-8") == "# 实例自改版\n", "二次播种覆盖了实例自改"


def test_seed_skills_skips_missing_builtin(tmp_path, monkeypatch):
    monkeypatch.setattr(bi, "DEFAULT_SKILLS", ["__no_such_skill__", "self_review"])
    monkeypatch.setattr(bi, "BUILTIN_SKILLS", ["__no_such_skill__", "self_review"])
    bi._seed_skills(tmp_path)
    assert (tmp_path / "skills" / "self_review" / "SKILL.md").exists()
    assert not (tmp_path / "skills" / "__no_such_skill__").exists(), "缺失内置不得建空目录"
