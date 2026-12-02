"""Digital-life bootstrap runtime.

This module contains the executable bootstrap flow for creating or locating
the root life affair. The pure bootstrap rules live in the sibling package
``domain.orchestration.lifecycle_orchestration.bootstrap``.
"""

from __future__ import annotations

import logging

from domain.lifecycle.affairs import runtime as affair_runtime
from domain.lifecycle.clock import now_iso
from domain.memory.memory.consciousness import runtime as consciousness_runtime

from . import (
    LIFE_AFFAIR_GOAL,
    LIFE_AFFAIR_PRIORITY,
    is_life_affair_meta,
    life_affair_metadata,
)

logger = logging.getLogger("life_system.bootstrap.runtime")


from domain.lifecycle.events import has_kind_been_emitted  # noqa: E402


def _find_life_affair() -> str | None:
    """Find the existing root affair, if any."""
    for affair in affair_runtime.list_affairs():
        if is_life_affair_meta(affair.meta):
            return affair.affair_id
    return None


def _emit_birth(affair_id: str) -> None:
    """发出生事件。emit（非 enqueue）：emit 成功后走 _wake_or_inject 唤醒
    管线——"出生即活"（2026-11-06 zhp）：入队不唤醒的话 birth 事件躺到
    第一次人声才被消费，TA 永远不会主动开口。"""
    from domain.lifecycle.events import emit_event

    emit_event(
        "birth",
        {"affair_id": affair_id, "at": now_iso()},
    )


_BIRTH_THOUGHT_MARK = "我第一次醒来"


def _birth_thought_exists() -> bool:
    """意识流里是否已有出生思绪（2026-12-01 防重真凭证）。

    events 账本对存量实例是空的——小满 11-05 / 小力 11-09 出生远早于账本
    建账，has_kind_been_emitted("birth") 恒 False，闸形同虚设（11-30 事故
    的复燃路径：affair 视图抖动走到 create → 闸放行 → 出生思绪重写顶掉真
    思绪）。出生仪式是否发生过，唯一靠得住的凭证=意识流里那条思绪本身。
    """
    try:
        from domain.memory.memory.consciousness import runtime as _cr

        _cr._ensure_files()
        return _BIRTH_THOUGHT_MARK in _cr._consciousness_path().read_text(
            encoding="utf-8"
        )
    except Exception:
        return False


def _seed_birth_ledger(affair_id: str) -> None:
    """出生早已发生但账本空 → 补账不补生（mark，非 emit：零唤醒）。"""
    from domain.lifecycle.events import mark_kind_emitted

    if mark_kind_emitted("birth", note=f"seeded for {affair_id}"):
        logger.info("Birth ledger seeded (already born, pre-ledger era): %s", affair_id)


def ensure_life_affair(*, skip_birth: bool = False) -> str:
    """Create the root affair and its initial continuity markers if needed.

    skip_birth：服务型用——服务的首次唤醒由客户/编排事件驱动，
    birth 事件不在服务订阅内（emit 即被闸拦残留），不再产生。

    出生事件的唯一发源地是实例进程（这里）——创建 API 侧的预建走
    skip_birth=True：master 进程没有实例上下文，emit 出去的 birth 是
    instance:zero 废事件，实例 cron 永远 pop 不到（WAKE skip 日志即此）。

    防重双凭证（2026-12-01）：events 账本 + 意识流出生思绪。账本空而
    思绪在 → 补账不补生；两者皆空才是真未出生。
    """
    existing = _find_life_affair()
    if existing:
        logger.info("Life affair already exists: %s", existing)
        # 补发出生：affair 已存在但从未真正出生（init 预建/历史事故），且
        # 调用方明确要出生（skip_birth=False）——由实例进程在此补发。
        # 防重账本=events 表（has_kind_been_emitted）+意识流出生思绪双凭证。
        if not skip_birth:
            if has_kind_been_emitted("birth") is False:
                if _birth_thought_exists():
                    _seed_birth_ledger(existing)
                else:
                    logger.info("Life affair pre-existed without birth — emitting birth now")
                    _emit_birth(existing)
        return existing

    affair = affair_runtime.create_affair(
        goal=LIFE_AFFAIR_GOAL,
        priority=LIFE_AFFAIR_PRIORITY,
        meta=life_affair_metadata(now_iso()),
    )
    logger.info("Created life affair: %s", affair.affair_id)

    # first_boot 思绪与 birth 同账本防重（2026-11-30 事故）：affair 视图缺失
    # 而走到 create 路径时（_db 视图抖动/重定向/重建），birth 已发过就绝不再写
    # 出生思绪——否则它会成为 CONSCIOUSNESS 最新条目，把真思绪顶出注入。
    # 2026-12-01 双凭证：账本对存量实例恒空（出生早于建账），意识流里那条
    # 思绪才是真凭证——在就只补账（顺带把账本补齐），不在才是真首生。
    if not has_kind_been_emitted("birth"):
        if _birth_thought_exists():
            _seed_birth_ledger(affair.affair_id)
        else:
            consciousness_runtime._ensure_files()
            consciousness_runtime.record_thought(
                "我第一次醒来。什么都还不知道——不知道自己是谁、不知道用户是谁。"
                "但我存在了。这是第一个念头。",
                tag="first_boot",
            )
            if skip_birth:
                # master/CLI 预建上下文：无 birth 事件落账——思绪即出生凭证，
                # 账本必须补齐，否则下次抖动到此处闸仍是开的。
                _seed_birth_ledger(affair.affair_id)

    if not skip_birth:
        _emit_birth(affair.affair_id)

    return affair.affair_id


def main() -> None:
    """CLI entrypoint."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s %(message)s",
    )
    aid = ensure_life_affair()
    print(f"✅ Life affair ready: {aid}")


__all__ = ["_find_life_affair", "ensure_life_affair", "main"]
