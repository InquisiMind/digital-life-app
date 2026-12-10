#!/usr/bin/env python3
"""后台联想小进程（慢路）——「快的先行、慢的后行」的慢半边（zhp 2026-12-10 定形）。

应答完成后异步运行：带本轮上下文自主检索记忆库（最多 3 次、换角度）、
读过候选后终审「哪些认知真正相关 + 一句为什么」，存为待注入；
下一轮唤醒的消费点把它作为「后台联想」块并入上下文（走既有同文去重账本，
用完即清）。全过程不阻塞当前轮（触发=应答后线程，消费=下一轮装配时读文件）；
失败/为空 = 今天的行为，零牵连。

实验出处（experiments/memory-lab/eval_signature_refiner.py，第 4 轮）：
换实体同操作 10 题命中 6（快路 5），控制组 4 题仅 1 次半相关抓取、3 次干净
「没找到」，每条注入带蒸馏说明。判别力来自「读候选」而非槽位打分——前 3 轮
所有提槽错/类内淹没在此形态下全部治愈。契约：{"search": 检索词} / {"answer":
{ids, digest}}，检索走产线 unified_recall（passive, cognition_only——与实验
验证口径一致；放宽到经历池属后续开关）。

开关：环境变量 DL_RECALL_REFINER=1 才启用，默认关（关=全链零行为，可退回；
带退役线，soak 后删）。检索宽 top8、终审空 ids 重试一次（浩普 2026-12-10 批）。
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger("domain.memory.recall.unified.refiner")

_MAX_SEARCHES = 3
_TOPK = 8
_REFINE_TEMPERATURE = 0.0

_SYSTEM_PROMPT = (
    "你是记忆库联想小进程，后台运行，不赶时间，可以多想一步。"
    "给你一段最近对话，任务：找出记忆库里跟这段对话当前情形真正相关的已有认知"
    "（规则/教训/知识，宁缺毋滥）。\n"
    "你每轮只能输出一个 JSON，二选一：\n"
    '  {"search": "检索词"}  —— 检索记忆库，我会回喂候选列表；可以换角度多查，'
    "比如换同义说法、从'这类事该注意什么'的角度查\n"
    '  {"answer": {"ids": [chunk_id 数组], "digest": "一句话说明为什么相关；没找到就写没找到"}}\n'
    "最多检索 3 次，然后必须给 answer。ids 只能从候选里选。"
)

_PENDING_NAME = "pending_refiner.json"
_SPAWN_GUARD = threading.Lock()
_BUSY = False


def refiner_enabled() -> bool:
    """DL_RECALL_REFINER=1 才启用；默认关=全链零行为（退役线同 _early_speak_enabled）。"""
    return os.environ.get("DL_RECALL_REFINER") == "1"


def _pending_path() -> Path:
    from infrastructure.config import get_instance_dir  # pragma: no cover - 薄封装

    return Path(get_instance_dir()) / "data" / _PENDING_NAME


def _extract_json(text: str) -> dict | None:
    text = (text or "").strip()
    if text.startswith("```"):
        text = text.split("```")[1].removeprefix("json").strip()
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001
        return None


def _render_prompt(msgs: list[dict[str, str]]) -> str:
    """多轮循环 → 单轮文本（产线 call_llm 只收字符串 prompt；2026-12-10 实锤：
    直接把消息列表塞给 prompt 位，模型收到的是列表字面量，必回不出 JSON）。"""
    parts: list[str] = []
    for m in msgs:
        role = m.get("role", "")
        if role == "system":
            continue  # system 经 call_llm(system_prompt=...) 单独注入
        who = "小进程" if role == "assistant" else "任务"
        parts.append(f"{who}：{(m.get('content') or '').strip()}")
    return "\n\n".join(parts)


def _prod_chat_fn():
    """产线默认 chat：call_llm（summary 便宜模型位）+ 压平适配。"""
    from infrastructure.ai.llm import call_llm

    def _chat(msgs: list[dict[str, str]], **_kw) -> str:
        return call_llm(_render_prompt(msgs), system_prompt=_SYSTEM_PROMPT) or ""

    return _chat


def run_refiner(
    context: str,
    *,
    chat_fn: Callable[..., str] | None = None,
    recall_fn: Callable[..., list[dict]] | None = None,
    max_searches: int = _MAX_SEARCHES,
    topk: int = _TOPK,
) -> dict | None:
    """跑一轮联想循环。返回 {ids, digest, results, searches}；失败/没找到 → None。

    chat_fn/recall_fn 供测试注入；产线默认 call_llm（走 summary 便宜模型位，
    经 _render_prompt 压平适配——循环内部仍维护 msgs 逻辑骨架）与
    unified_recall(passive, cognition_only)——与第 4 轮实验验证口径一致。
    """
    try:
        if chat_fn is None:
            chat_fn = _prod_chat_fn()
        if recall_fn is None:
            from domain.memory.memory.recall.unified import unified_recall as recall_fn  # noqa: N813

        msgs: list[dict[str, str]] = [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": f"对话上下文：\n{context}\n\n请开始。"},
        ]
        seen: dict[int, dict] = {}
        searches = 0
        for _ in range(max_searches + 2):
            raw = chat_fn(msgs, temperature=_REFINE_TEMPERATURE, max_tokens=200) or ""
            step = _extract_json(raw)
            if step is None:
                return None
            answer = step.get("answer")
            if isinstance(answer, dict):
                ids = [int(i) for i in (answer.get("ids") or []) if str(i).lstrip("-").isdigit()]
                ids = [i for i in ids if i in seen]
                if not ids and searches > 0:
                    # 终审空 ids 重试一次（浩普 2026-12-10 批——第 4 轮联系人题的教训）
                    retry = chat_fn(
                        msgs + [{"role": "user", "content":
                                 "你上一步的 answer 里 ids 为空。若确实无相关认知，"
                                 '输出 {"answer": {"ids": [], "digest": "没找到…"}}；'
                                 "若有，请从已见候选里给出 ids。只输出 JSON。"}],
                        temperature=_REFINE_TEMPERATURE, max_tokens=200) or ""
                    step2 = _extract_json(retry)
                    answer = (step2 or {}).get("answer") if isinstance((step2 or {}).get("answer"), dict) else answer
                    ids = [int(i) for i in (answer.get("ids") or []) if str(i).lstrip("-").isdigit()]
                    ids = [i for i in ids if i in seen]
                if not ids:
                    logger.info("refiner: negative evidence after %d searches", searches)
                    return None
                return {"ids": ids,
                        "digest": str(answer.get("digest") or "").strip(),
                        "results": [seen[i] for i in ids],
                        "searches": searches}
            query = str(step.get("search") or "").strip()
            if not query:
                return None
            searches += 1
            try:
                hits = recall_fn(query, attention_tokens=[], budget_kind="passive",
                                 cognition_only=True, center_time=time.time()) or []
            except Exception as exc:
                logger.warning("refiner search failed (degrade): %s", exc)
                hits = []
            for h in hits[:topk]:
                cid = h.get("chunk_id")
                if isinstance(cid, int) and cid >= 0:
                    seen[cid] = {"chunk_id": cid, "text": h.get("text") or "",
                                 "source": h.get("source") or ""}
            listing = "\n".join(f"  #{c['chunk_id']} [{c['source']}] {c['text'][:90]}"
                                for c in seen.values()) or "  （无结果）"
            msgs.append({"role": "assistant", "content": raw.strip()[:400]})
            msgs.append({"role": "user", "content": f"检索「{query}」的候选：\n{listing}\n\n继续。"})
        return None
    except Exception:
        logger.warning("refiner run failed (degrade to baseline)", exc_info=True)
        return None


def save_pending(result: dict) -> bool:
    """终审结果落实例盘（原子替换）；失败=False，消费侧自然回基线。"""
    try:
        path = _pending_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({**result, "saved_at": time.time()},
                                  ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
        return True
    except Exception:
        logger.warning("refiner save_pending failed", exc_info=True)
        return False


def consume_pending() -> dict | None:
    """读走并删除待注入（一次性）。无/异常 → None。"""
    try:
        path = _pending_path()
        if not path.exists():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        path.unlink(missing_ok=True)
        return data if isinstance(data, dict) and data.get("ids") else None
    except Exception:
        logger.warning("refiner consume_pending failed", exc_info=True)
        return None


def render_pending_block(pending: dict, seen_hashes: set[str]) -> str:
    """待注入 → 上下文块；同文去重后为空则返回空串（消费即弃）。"""
    import hashlib

    try:
        fresh = []
        for r in pending.get("results") or []:
            th = hashlib.md5("".join((r.get("text") or "").split()).encode()).hexdigest()
            if th not in seen_hashes:
                fresh.append(r)
                seen_hashes.add(th)
        if not fresh:
            return ""
        from domain.memory.memory.recall.unified import render_breadcrumbs

        # 与常规注入同形态（zhp 2026-12-10：联想就是注入，只是时机晚一轮，
        # 不单挂牌子不蒸馏头）——渲染层只出面包屑，同文去重后为空即弃。
        return render_breadcrumbs(fresh[:2])
    except Exception:
        logger.warning("refiner render failed", exc_info=True)
        return ""


def spawn_refiner(context: str) -> bool:
    """应答后异步起小进程（带实例上下文的 daemon 线程；忙时拒新增）。"""
    global _BUSY
    if not refiner_enabled() or _BUSY:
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
            result = run_refiner(context)
            if result:
                save_pending(result)
                logger.info("refiner: pending saved ids=%s digest=%s",
                            result["ids"], result["digest"][:50])
            else:
                logger.info("refiner: nothing found (baseline behavior)")
        except Exception:
            logger.warning("refiner thread failed", exc_info=True)
        finally:
            reset_current_instance_id(token)
            _BUSY = False

    threading.Thread(target=_run, daemon=True, name="recall-refiner").start()
    return True


__all__ = ["refiner_enabled", "run_refiner", "spawn_refiner",
           "save_pending", "consume_pending", "render_pending_block"]
