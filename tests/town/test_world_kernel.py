"""T008：世界内核（T008 对应 tasks Phase 2）——距离/降质/驱动力/情绪/对抗/状态机。

SC-005：同输入降质 100% 一致、模糊档实词保留率 ≤50%、远处内容为 0。
FR-038：对抗同种子同结果。结局优先级：讨伐 > 陷落 > 封印 > 僵持。
"""

import re

from town.spec import loader
import town.world.clock as clock
import town.world.degrade as degrade
import town.world.distance as distance
import town.world.emotions as emotions
import town.world.machine as machine
import town.world.needs as needs
import town.world.rules as rules
import town.world.state as state


def _locations():
    return {loc["id"]: loc for loc in [
        {"id": "square", "name": "中央广场", "x": 0, "y": 0},
        {"id": "tavern", "name": "酒馆", "x": 1.0, "y": 0.2},
        {"id": "graveyard", "name": "墓园", "x": 1.6, "y": 2.2},
        {"id": "forest", "name": "黑森林", "x": 2.4, "y": 1.0},
    ]}


def test_distance_tiers():
    assert distance.clarity(0.5) == "clear"
    assert distance.clarity(2.0) == "fuzzy"
    assert distance.clarity(3.0) == "sound"
    assert distance.clarity(5.0) == "none"
    # 喝喊的阈值 ×1.5（FR-024）：原本 sound 的距离升为 fuzzy、原本 none 升为 sound
    assert distance.clarity(3.0, "shout") == "fuzzy"
    assert distance.clarity(5.0, "shout") == "sound"
    assert distance.clarity(1.4, "shout") == "clear"
    assert distance.clarity(7.0, "shout") == "none"


def test_degrade_deterministic_and_lossy():
    text = "今晚八点在酒馆见，带上线索12"
    a = degrade.degrade(text, 7, "酒馆")
    b = degrade.degrade(text, 7, "酒馆")
    assert a == b                                  # SC-005 同输入 100% 一致
    assert "12" not in a                           # 数字不保留（或占位为「几」）
    kept = re.sub(r"[^一-龥]", "", text)
    ratios = []
    for seq in range(1, 9):
        out = degrade.degrade(text, seq, "酒馆")
        body = out.split("：", 1)[1].split("（走近能听清）")[0]   # 提示语不计入保留率
        kept_out = re.sub(r"[^一-龥]", "", body)
        ratios.append(len(kept_out) / max(1, len(kept)))
    assert sum(ratios) / len(ratios) <= 0.5           # SC-005 实词保留率 ≤50%（多话语平均）
    assert any("几" in degrade.degrade(text, s, "酒馆") for s in range(1, 9))
    assert "隐约听到酒馆" in a and "走近能听清" in a  # FR-022 来处+走近提示
    assert degrade.degrade(text, 8, "酒馆") != a   # 不同话语不同残话


def test_needs_decay_and_success():
    d = dict(state.DRIVE_INIT)
    d2 = needs.apply_decay(d, at_home=True)
    assert d2["satiety"] == d["satiety"] - 8
    assert d2["energy"] == d["energy"] - 6 + needs.REST_ENERGY_BONUS   # 夜里在家回精力
    assert needs.success_probability({"satiety": 10, "energy": 10}) < 0.6   # FR-036


def test_emotions_settle_and_combat_modifier():
    e = emotions.on_combat_result({"joy": 20, "anger": 5, "fear": 5, "sorrow": 5}, won=False)
    assert e["fear"] > 5 and e["anger"] > 5
    e2 = emotions.settle(e)
    assert e2["anger"] == e["anger"] - emotions.SETTLE_STEP
    angry = {"joy": 10, "anger": 70, "fear": 0, "sorrow": 0}
    scared = {"joy": 10, "anger": 0, "fear": 80, "sorrow": 0}
    assert emotions.combat_modifier(angry) == 2       # FR-034 ±2
    assert emotions.combat_modifier(scared) == -2


def test_attack_deterministic_with_seed():
    atk = {"rid": "lin", "name": "林语", "stats": {"atk": 6, "def": 5},
           "drives": dict(state.DRIVE_INIT), "emotions": dict(state.EMOTION_INIT)}
    dfn = {"rid": "val", "name": "瓦尔", "stats": {"atk": 8, "def": 6},
           "drives": dict(state.DRIVE_INIT), "emotions": dict(state.EMOTION_INIT)}
    world = {"spec_id": "xiwang"}
    r1 = rules.attack(world, atk, dfn, 42)
    r2 = rules.attack(world, dict(atk), dict(dfn), 42)
    assert r1["atk_roll"] == r2["atk_roll"] and r1["won"] == r2["won"]   # FR-038
    assert r1["atk_power"] == 6 + r1["atk_roll"]


def test_stage_and_ending_priority():
    spec, errors = loader.load_builtin("xiwang")
    assert errors == []
    world = {"spec_id": "xiwang", "stats": {"seal": 70, "stability": 60, "threat": 20},
             "day": 1, "phase": "dawn", "stage": "", "lifecycle": "running", "flags": {}}
    assert machine.current_stage(spec, world) == "calm"
    world["stats"]["threat"] = 50
    assert machine.current_stage(spec, world) == "omen"
    # 陷落 + 封印重铸同时满足 → 取「陷落」（数组顺序=优先级）
    world["stats"].update({"stability": 3, "seal": 95})
    ending = machine.check_ending(spec, world)
    assert ending["id"] == "fall"


def test_advance_moves_and_notifies():
    spec, errors = loader.load_builtin("xiwang")
    world = {"spec_id": "xiwang", "stats": {"seal": 70, "stability": 60, "threat": 20},
             "day": 1, "phase": "dawn", "stage": "calm", "lifecycle": "running", "flags": {}, "seq": 0}
    lin = state.resident_defaults(spec["residents"][0], "iid-lin")
    val = state.resident_defaults(spec["residents"][1], "iid-val")
    w, rs, payloads = machine.advance(spec, world, {"lin": lin, "val": val}, _locations())
    assert w["phase"] == "dawn"
    assert "phase" in payloads["lin"][0]["kind"]
    assert "身体" in payloads["lin"][0]["body"]      # FR-035 组织结构
    # 路径步进：第 2 天林语收到自己路径意图（FR-040：只有本人知道）
    world["day"] = 2
    w2, _rs2, p2 = machine.advance(spec, world, {"lin": lin, "val": val}, _locations())
    lin_path = [it for it in p2["lin"] if it["kind"] == "path"]
    assert lin_path and "墓园" in lin_path[0]["body"] + lin_path[0]["headline"]
    assert lin_path[0]["body"].startswith("（只有你自己知道）")


def test_clock_pause_and_speed():
    clk = clock.new_clock(now=1000.0)
    day, phase = clock.game_day_phase(clk, 1000.0 + 10)
    assert (day, phase) == (1, "dawn")
    clk2 = clock.new_clock(now=1000.0)
    clock.pause(clk2, 2000.0)                       # 暂停 1000 秒
    d, _p = clock.game_day_phase(clk2, 99999.0)
    assert d == 1                                    # 暂停期时间冻结
    clock.resume(clk2, 5000.0)                       # 从暂停处接着走
    d2, _p2 = clock.game_day_phase(clk2, 5000.0 + clock.PHASE_SECONDS + 1)
    assert d2 == 1
    crossed = clock.phases_crossed(clk2, 5000.0 + clock.PHASE_SECONDS + 1, 0.0)
    assert crossed == [(1, "morning")]               # 跨过 1 个边界
    clk3 = clock.new_clock(now=0.0)
    clock.set_speed(clk3, 100.0, 10.0)               # 调速 10 倍
    d3, _p3 = clock.game_day_phase(clk3, 100.0 + 220)
    assert d3 == 1
