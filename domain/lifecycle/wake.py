"""Adapter-neutral wake session planning helpers."""

from __future__ import annotations

import uuid
from datetime import datetime


# 场景工具集（按 wake reason 选组）。新注册的 toolset 必须接进这里，否则在
# 任何唤醒路径都不可见——2026-10-19 生产复盘：web_search(bocha) 注册在
# "research" 却未接线，三天 0 调用，agent 全靠自注册的 Bing 爬虫 app_web_search
# 搜索。tests/test_tool_face_consistency.py 有守卫，漏接线 CI 变红。
L4_TOOLSETS = ["actions", "senses", "research", "mcp", "computer"]
L4_TASK_TOOLSETS = ["actions", "senses", "tasks", "web", "terminal", "research", "mcp", "computer"]

# 电脑控制总闸（2026-11-10 zhp：系统能力要有系统设置配置面）——
# config/local.yaml computer.enabled（默认 true）。关 = 所有实例的 computer
# 工具集整体下线（模块机制"橙色停用"同语义：订了也不跑）。懒读缓存 30s。
_computer_gate: list[float | bool] = [0.0, True]   # [monotonic 时间戳, 生效值]；30s 懒缓存


def computer_enabled() -> bool:
    import time

    now = time.monotonic()
    if now - _computer_gate[0] > 30.0:
        try:
            import yaml

            from infrastructure.config import get_system_config_path
            p = get_system_config_path()
            v = str(((yaml.safe_load(p.read_text(encoding="utf-8")) or {}).get("computer") or {}).get("enabled"))
            _computer_gate[0] = now
            _computer_gate[1] = v.lower() not in ("0", "false", "no", "off") if v else True
        except Exception:
            _computer_gate[0] = now
            _computer_gate[1] = True
    return bool(_computer_gate[1])


def enabled_toolsets_for_reason(reason: str) -> list[str]:
    sets = L4_TASK_TOOLSETS if reason == "task_reminder" else L4_TOOLSETS
    if not computer_enabled():
        sets = [s for s in sets if s != "computer"]
    return sets


def make_wake_session_id(reason: str, now: datetime | None = None) -> str:
    from domain.lifecycle import clock as _clock
    timestamp = (now or _clock.now_dt()).strftime("%m%d_%H%M")
    reason_slug = "".join(ch if ch.isalnum() else "_" for ch in reason.lower()).strip("_")
    reason_slug = reason_slug or "wake"
    return f"tx_{reason_slug}_{timestamp}_{uuid.uuid4().hex[:6]}"


def make_wake_session_log_filename(session_id: str) -> str:
    return f"{session_id}.json"


__all__ = [
    "L4_TASK_TOOLSETS",
    "L4_TOOLSETS",
    "enabled_toolsets_for_reason",
    "make_wake_session_id",
    "make_wake_session_log_filename",
]
