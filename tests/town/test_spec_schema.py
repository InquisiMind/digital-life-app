"""T007：世界规格校验（FR-001/002/004）——内置世界必须通过；坏规格给可读错误。"""

from town.spec import conditions, loader, schema


def test_builtin_xiwang_passes():
    spec, errors = loader.load_builtin("xiwang")
    assert spec is not None
    assert errors == []
    assert len(spec["residents"]) == 8
    for r in spec["residents"]:
        # FR-002 四要素：故事（公开）、工具/触发（至少其一路径）、作息
        assert r.get("public_story")
        assert set(r["schedule"].keys()) == set(schema.PHASES)
    # 魔王有行动路径（FR-005）
    val = next(r for r in spec["residents"] if r["id"] == "val")
    assert val.get("path"), "魔王必须有行动路径"


def test_missing_required_reported_readably():
    bad = "id: bad\nname: 坏世界\nlogline: 缺好多必填\n"
    spec, errors = loader.validate_text(bad)
    assert spec is None
    assert errors and all(isinstance(e, str) for e in errors)
    assert any("residents" in e for e in errors)


def test_semantic_errors():
    text = """
id: bad2
name: 坏世界
logline: 地点写错和条件写错都要被抓出来
backstory: 这是一个为了测试语义校验而写的足够长的背景故事。
locations:
  - {id: a, name: 甲地, x: 0, y: 0}
  - {id: b, name: 乙地, x: 1, y: 0}
stats:
  - {id: power, name: 力量, init: 50}
stages:
  - {id: s1, name: 一, when: "pwoer >= 10"}
endings:
  - {id: e1, name: 终, when: "day >= 2"}
residents:
  - id: r1
    name: 张三
    role: 路人
    home: nowhere
    public_story: 这是一个够长的公开故事。
    schedule:
      dawn: {at: a, doing: 发呆}
      morning: {at: zz, doing: 发呆}
      afternoon: {at: a, doing: 发呆}
      dusk: {at: a, doing: 发呆}
      night: {at: a, doing: 休息}
"""
    _spec, errors = loader.validate_text(text)
    joined = "\n".join(errors)
    assert "home" in joined and "nowhere" in joined
    assert "zz" in joined
    assert "pwoer" in joined   # 拼错的世界值名必须暴露


def test_conditions_subset_and_eval():
    ok, err = conditions.parse("threat >= 40 and at('square')")
    assert ok, err
    ctx = {"threat": 50, "loc": "square", "day": 2, "flags": {"x": 1}}
    assert conditions.evaluate("threat >= 40 and at('square')", ctx)
    assert not conditions.evaluate("at('graveyard')", ctx)
    assert conditions.evaluate("flag('x') and day in [1, 2]", ctx)
    # 副作用语法被拒（parse 返回 (ok, err)，ok 必须为 False）
    assert conditions.parse("__import__('os').system('rm -rf /')")[0] is False
    assert conditions.parse("[].append(1)")[0] is False
    # 未知函数一律假
    assert not conditions.evaluate("evil()", ctx)
