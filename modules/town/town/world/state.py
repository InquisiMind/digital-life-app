"""世界状态结构——普通 dict，由规格初始化（FR-018 可初始化可重置）。

全部字段可 JSON 序列化（SQLite 存 JSON blob）；内核函数收 dict 返回 dict，
不做类继承树——这是刻意选择：状态跨进程持久、跨版本可读、diff 好排查。
"""

from __future__ import annotations

from typing import Any

from town.spec import schema

DRIVE_INIT = {"satiety": 80, "energy": 80, "health": 100, "social": 60}
EMOTION_INIT = {"joy": 20, "anger": 5, "fear": 5, "sorrow": 5}


def resident_defaults(spec_res: dict, iid: str) -> dict[str, Any]:
    """一个居民的初始状态（spec 条目 + 实例 id + 驱动力/情绪默认值）。"""
    drives, emotions = dict(DRIVE_INIT), dict(EMOTION_INIT)
    for k, v in (spec_res.get("drives") or {}).items():
        if k in drives:
            drives[k] = int(v)
    st = {
        "iid": iid,
        "rid": spec_res.get("id", ""),
        "name": spec_res.get("name", ""),
        "role": spec_res.get("role", ""),
        "loc": spec_res.get("home", ""),
        "doing": "",
        "stats": dict(spec_res.get("stats") or {}),
        "path_idx": 0,
        "inventory": {},
        "coin": 20,
        "drives": drives,
        "emotions": emotions,
    }
    st["stats"].update({k: int(v) for k, v in (spec_res.get("combat") or {}).items()})
    return st


def user_defaults(name: str, identity: str, home: str) -> dict[str, Any]:
    """用户角色（FR-041）：没有实例，由页面驱动；数值与居民同构。"""
    st = resident_defaults({"id": "user", "name": name, "role": identity, "home": home}, "user")
    st["identity"] = identity
    return st


def world_from_spec(spec: dict) -> dict[str, Any]:
    """规格 → 世界运行态初值（FR-007/FR-018：事件状态初始化）。"""
    stats = {st["id"]: int(st.get("init", 50)) for st in spec.get("stats") or []}
    return {
        "spec_id": spec.get("id", ""),
        "name": spec.get("name", ""),
        "stats": stats,
        "stage": "",
        "day": 1,
        "phase": schema.PHASES[0],
        "lifecycle": "idle",   # idle → running → paused → ended
        "ending": None,
        "flags": {},           # 世界旗（flag(x) 条件用；如 boss_revealed）
        "user": None,          # user_defaults(...) 或 None（未进入）
        "seq": 0,              # 判定序号——随机种子成分之一（FR-038）
    }


def condition_ctx(world: dict, res: dict | None) -> dict[str, Any]:
    """给 conditions.evaluate 的语义环境：世界值 + 天/时段 + 个人数值。"""
    ctx: dict[str, Any] = {
        "day": world.get("day", 1),
        "phase": world.get("phase", ""),
        "stage": world.get("stage", ""),
        "loc": (res or {}).get("loc", ""),
        "flags": world.get("flags") or {},
    }
    ctx.update(world.get("stats") or {})
    if res:
        ctx.update(res.get("drives") or {})
        ctx.update(res.get("emotions") or {})
        ctx.update(res.get("stats") or {})
        ctx["coin"] = res.get("coin", 0)
    return ctx
