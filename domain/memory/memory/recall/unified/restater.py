#!/usr/bin/env python3
"""复述写入小进程（写路的"慢半边"）——zhp 2026-12-10 定原则：

"别人给他的都只是信号；他自己决定要记的东西、他自己复述的内容才是要记的内容。
Agent 不是为人类而活，是为了自己的。" 用户输入是信号，不是记忆内容；记忆装
Agent 自己的思绪（复述/决定保留的事项），走产线认知通道 add_cognition_direct
入库——与联想小进程（refiner.py）同族：应答完成后异步跑，不阻塞当前轮；
失败/为空=零行为；DL_RESTATE=1 才启用，默认关。

实验出处（experiments/memory-lab/eval_l2_retention.py 蒸馏臂 + 2026-12-10
双臂留存对照）：同样 20 条交换，原话臂（现状 user 行入库）复述准确率 17.2%、
丢失 77.6%；复述臂（自决记什么+用自己的话写+认知通道）67.3%/25.0%；被
<80 闸拦掉的 12 条在复述臂里几乎全覆盖。正式 24h 数见 00:08 自动化汇报。
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from typing import Any, Callable

logger = logging.getLogger("domain.memory.recall.unified.restater")

_RESTATE_TEMPERATURE = 0.0
_SPAWN_GUARD = threading.Lock()
_BUSY = False

_SYSTEM_PROMPT = (
    "你是小满（数字生命）。下面是你刚经历的一段对话（对方说的话+你自己做的事/说的话）。"
    "用你自己的话写一条你决定永久记住的内部笔记——只记对你自己有长期价值的内容"
    "（对方的事实/约定/偏好/交给你的任务/你得到的结论），不要复述过程性的话。"
    "如果这段交换没有任何值得长期记住的内容，只输出：不需要记。只输出笔记正文。"
)


def restater_enabled() -> bool:
    """DL_RESTATE=1 才启用；默认关=全链零行为（退役线同 refiner_enabled）。"""
    return os.environ.get("DL_RESTATE") == "1"


def _extract_note(text: str) -> str | None:
    """清洗模型输出：拒绝"不需要记"，去掉围栏与前后缀说明。"""
    s = (text or "").strip()
    if s.startswith("```"):
        s = s.split("```")[1].removeprefix("json").strip()
    if not s or len(s) < 10 or "不需要记" in s[:20]:
        return None
    return s[:500]


def write_restatement(
    context: str,
    *,
    chat_fn: Callable[..., str] | None = None,
    write_fn: Callable[..., dict] | None = None,
) -> dict | None:
    """把一段交换蒸馏成小满自己的笔记并走认知通道入库。

    返回 {note, chunk_id}；小满决定不记/失败 → None。chat_fn/write_fn 供
    测试注入；产线默认 call_llm（summary 便宜模型位）与 add_cognition_direct。
    """
    try:
        if chat_fn is None:
            from infrastructure.ai.llm import call_llm

            def chat_fn(msgs: list[dict[str, str]], **_kw) -> str:  # noqa: N803
                body = "\n\n".join(
                    f"{'小满' if m['role'] == 'assistant' else '对话'}：{(m.get('content') or '').strip()}"
                    for m in msgs if m.get("role") != "system")
                return call_llm(body, system_prompt=_SYSTEM_PROMPT) or ""
        if write_fn is None:
            from domain.memory.memory.recall.unified.cognition_store import add_cognition_direct as write_fn  # noqa: N813

        msgs: list[dict[str, str]] = [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": f"这段交换：\n{context}"},
        ]
        raw = chat_fn(msgs, temperature=_RESTATE_TEMPERATURE, max_tokens=300) or ""
        note = _extract_note(raw)
        if not note:
            logger.info("restater: 小满决定不记（对话无长期价值内容）")
            return None
        res = write_fn(note, source="knowledge") or {}
        cid = res.get("chunk_id") or res.get("new_chunk_id")
        if not cid:
            logger.warning("restater: add_cognition_direct 未落 id（res=%s）", str(res)[:120])
            return None
        logger.info("restater: 笔记入库 chunk_id=%s note=%s", cid, note[:60])
        return {"note": note, "chunk_id": cid}
    except Exception:
        logger.warning("restater run failed (degrade to baseline)", exc_info=True)
        return None


def spawn_restater(context: str) -> bool:
    """应答后异步起复述写入（带实例上下文的 daemon 线程；忙时拒新增）。"""
    global _BUSY
    if not restater_enabled() or _BUSY:
        return False
    with _SPAWN_GUARD:
        if _BUSY:
            return False
        _BUSY = True
    from infrastructure.config import (
        get_app_instance_id,
        reset_current_instance_id,
        set_current_instance_id,
    )

    instance_id = get_app_instance_id()

    def _run() -> None:
        global _BUSY
        token = set_current_instance_id(instance_id)
        try:
            result = write_restatement(context)
            if result:
                logger.info("restater: saved ids=%s note=%s",
                            result["chunk_id"], result["note"][:50])
            # 不记=无产物，无文件态（与 refiner 的待注入不同，复述当轮即落库）
        except Exception:
            logger.warning("restater thread failed", exc_info=True)
        finally:
            reset_current_instance_id(token)
            _BUSY = False

    threading.Thread(target=_run, daemon=True, name="write-restater").start()
    return True


def spawn_restater_if_enabled(agent: Any, messages: list[dict[str, Any]], reply: str) -> None:
    """agent 侧触发钩子（与 _spawn_refiner_if_needed 同款过滤与单次闸）。"""
    try:
        from domain.memory.memory.recall.unified.restater import restater_enabled

        if not restater_enabled() or getattr(agent, "_restater_spawned", False):
            return
        user_lines: list[str] = []
        for m in reversed(messages):
            if m.get("role") != "user":
                continue
            text = (m.get("content") or "").strip()
            if text and not text.startswith(("⚠️", "[自动联想", "## ──", "🧠")):
                user_lines.append(text[:400])
            if len(user_lines) >= 2:
                break
        if not user_lines:
            return
        context = "\n".join(f"用户：{line}" for line in reversed(user_lines))
        context += f"\n小满：{(reply or '').strip()[:400]}"
        agent._restater_spawned = True
        spawn_restater(context)
        logger.info("restater: spawned (context %d chars)", len(context))
    except Exception:
        logger.debug("restater spawn skipped", exc_info=True)


__all__ = ["restater_enabled", "write_restatement", "spawn_restater",
           "spawn_restater_if_enabled"]
