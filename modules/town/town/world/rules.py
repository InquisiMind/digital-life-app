"""行动规则（FR-028/029/031/036/039）：合法性与效果、成功率、对抗判定。

「LLM 提议，规则裁决」：模型只能选择行动，数值变化全在这里发生。
所有随机数以 (镇 id, 记录序号, 参与者) 为种子（FR-038）。
"""

from __future__ import annotations

import random
from typing import Any

import town.spec.conditions as conditions
import town.spec.schema as schema
import town.world.emotions as emotions
import town.world.needs as needs
import town.world.state as state
import town.world.distance as distance

# 驱动力/情绪/特殊名——effects 里这些键直接改对应数值；world.<id> 改世界值；
# 其余键视作个人 stats（如 atk/def/secret_progress）
_SPECIAL_EFFECT_KEYS = set(schema.DRIVES) | set(schema.EMOTIONS) | {"coin"}


def find_action(spec_res: dict, action_id: str) -> dict | None:
    for t in spec_res.get("tools") or []:
        if t.get("id") == action_id:
            return t
    return None


def check_action(world: dict, spec_res: dict, res: dict, action: dict,
                 locations: dict[str, dict]) -> tuple[bool, str]:
    """合法性（FR-031）：地点、条件、精力门槛。返回 (ok, 拒绝原因)。"""
    at = action.get("at") or []
    if at and res.get("loc") not in at:
        names = "、".join(locations.get(a, {}).get("name", a) for a in at)
        return False, f"「{action.get('name')}」要在{names}才能做，你现在的位置做不了"
    ok = conditions.evaluate(action.get("when", ""), state.condition_ctx(world, res))
    if not ok:
        return False, f"现在做不了「{action.get('name')}」（条件不满足）"
    if res["drives"].get("energy", 0) < 20 and action.get("id") != "rest":
        return False, "太累了（精力不足 20），先歇歇或吃点东西"
    return True, ""


def roll_success(world: dict, res: dict, action: dict, seq: int) -> bool:
    """成功率判定（FR-036）：饿/累时成功率下降；种子可复现（FR-038）。"""
    p = needs.success_probability(res["drives"])
    rng = random.Random(f"{world.get('spec_id')}|{seq}|{res.get('rid')}")
    return rng.random() < p


def apply_effects(world: dict, res: dict, action: dict, success: bool) -> tuple[dict, dict]:
    """应用消耗与效果，返回 (new_world, new_res)——不改动传入对象。"""
    w, r = dict(world), dict(res)
    r["drives"] = needs.apply_cost(r.get("drives") or {}, action.get("cost") or {})
    if success:
        for k, v in (action.get("effects") or {}).items():
            try:
                v = int(v)
            except (TypeError, ValueError):
                continue
            if k in _SPECIAL_EFFECT_KEYS:
                if k == "coin":
                    r["coin"] = max(0, r.get("coin", 0) + v)
                elif k in r["drives"]:
                    r["drives"][k] = needs.clamp(r["drives"][k] + v)
                else:
                    emos = r.get("emotions") or {}
                    if k in emos:
                        emos[k] = needs.clamp(emos[k] + v)
                        r["emotions"] = emos
            elif k.startswith("world."):
                sid = k.split(".", 1)[1]
                stats = dict(w.get("stats") or {})
                if sid in stats:
                    stats[sid] = needs.clamp(stats[sid] + v)
                    w["stats"] = stats
            else:
                stats = dict(r.get("stats") or {})
                stats[k] = stats.get(k, 0) + v
                r["stats"] = stats
    return w, r


def attack(world: dict, attacker: dict, defender: dict, seq: int) -> dict[str, Any]:
    """对抗（FR-039）：攻+骰 vs 防+骰，情绪 ±2；双方都收结果；种子可复现。"""
    rng = random.Random(f"{world.get('spec_id')}|{seq}|{attacker.get('rid')}|{defender.get('rid')}")
    a_roll = rng.randint(1, 6)
    d_roll = rng.randint(1, 6)
    a_atk = int(attacker.get("stats", {}).get("atk", 1)) + emotions.combat_modifier(attacker.get("emotions") or {})
    d_def = int(defender.get("stats", {}).get("def", 1)) + max(0, emotions.combat_modifier(defender.get("emotions") or {}))
    a_power, d_power = a_atk + a_roll, d_def + d_roll
    won = a_power > d_power
    result = {
        "attacker": attacker.get("name"), "defender": defender.get("name"),
        "atk_power": a_power, "def_power": d_power,
        "atk_roll": a_roll, "def_roll": d_roll, "won": won,
    }
    if won:
        dmg = 10 + a_power - d_power
        defender = dict(defender)
        defender["drives"] = needs.apply_cost(defender.get("drives") or {}, {"health": -dmg})
        result["damage"] = dmg
    else:
        dmg = 6 + d_power - a_power
        attacker = dict(attacker)
        attacker["drives"] = needs.apply_cost(attacker.get("drives") or {}, {"health": -dmg})
        result["damage"] = dmg   # 反震：败方受伤（胜者未伤）
    result["attacker_state"], result["defender_state"] = attacker, defender
    return result


def move_cost(res: dict, locations: dict[str, dict], from_loc: str, to_loc: str) -> tuple[bool, str]:
    """走（FR-028）：相邻即时到达；更远耗掉本时段（返回 phase_spent 提示语）。"""
    a, b = locations.get(from_loc), locations.get(to_loc)
    if a is None or b is None:
        return False, "要去的地方不存在"
    if from_loc == to_loc:
        return True, "你已经在这里了"
    if distance.adjacent(distance.distance(a, b)):
        return True, ""
    return True, "（这一路很远，走到时这个时段已经过去了）"
