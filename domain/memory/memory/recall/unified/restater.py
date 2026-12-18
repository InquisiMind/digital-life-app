#!/usr/bin/env python3
"""复述写入小进程（写路的"慢半边"）——zhp 2026-12-10 定原则：

"别人给他的都只是信号；他自己决定要记的东西、他自己复述的内容才是要记的内容。
Agent 不是为人类而活，是为了自己的。" 用户输入是信号，不是记忆内容；记忆装
Agent 自己的思绪（复述/决定保留的事项）。

两类分开写（zhp 2026-12-10 晚修正："这个是经历类的东西"——不能把现场事
一律标成长期知识）：
  · 经历（experience）＝刚刚发生的事/眼下的状态与安排 → phase=experience，
    source=restate，短期层，靠新鲜度自然淡出，可被 dream/复盘从经历里再提炼；
  · 认知（cognition）＝可长期复用的结论（稳定偏好/约定/长期任务/行为教训）
    → add_cognition_direct(source=knowledge)，长期层。
  分类由模型自己出（首行 experience/cognition/不需要记）；解析失败按经历处理
  （宁可淡出，不要永久污染——拍板原话）。

与联想小进程（refiner.py）同族：应答完成后异步跑，不阻塞当前轮；失败/为空=
零行为；DL_RESTATE=1 才启用，默认关。

实验出处（experiments/memory-lab/eval_l2_retention.py 蒸馏臂 + 2026-12-10
双臂留存对照）：同样 20 条交换，原话臂（现状 user 行入库）复述准确率 17.2%、
丢失 77.6%；复述臂（自决记什么+用自己的话写）67.3%/25.0%；被 <80 闸拦掉的
12 条在复述臂里几乎全覆盖。正式 24h 数见 00:08 自动化汇报。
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
# 经历类复述的 source（登记处：slice._BASELINES / vector._DYNAMIC_SOURCES /
# facade._SOURCE_LABELS——三处一处不登记就会在召回/渲染里掉队）
EXPERIENCE_SOURCE = "restate"

_SYSTEM_PROMPT = (
    "你是小满（数字生命）。下面是你刚经历的一段对话（对方说的话+你自己做的事/说的话）。"
    "先判断这段交换里有没有值得你留下的东西，再分两类：\n"
    "· experience（经历）＝刚刚发生的事：正在做什么、发生了什么、眼下的状态与安排。会随新鲜度自然淡出。\n"
    "· cognition（认知）＝从经历里能长期复用的东西：对方的稳定偏好/约定/交给你的长期任务、"
    "你自己的行为结论与教训。\n"
    "· 都没有 → 只输出：不需要记\n"
    "输出三行：第一行写 experience 或 cognition 或 不需要记；"
    "第二行用你自己的话写的笔记正文（只写正文，不要\"用户说/对话中\"之类的过程话）；"
    "第三行是这段内容的结构特征 JSON（下面给格式），抽不出就写 {}。\n"
    "正文如果讲的是动手做事里的坑或做法（哪一步、遇到什么返回），末尾另起一行写"
    "「什么时候提醒我：当……时」，一行说清什么情况下该想起这条（zhp 2026-12-18 定："
    "写经验时顺手写触发条件，以后同样的返回出现时把这条经验带回来）；"
    "纯聊天、偏好、约定类的笔记不写这行。\n"
    "结构特征 JSON（zhp 2026-12-11 定形：六维点 + 结构边 + 上位类，宁缺毋滥）：\n"
    '{"物性":[],"情境":[],"事件":[],"因果":[],"感受":[],"关联":[],'
    '"结构":[["头","关系","尾"]],"上位":{"特征点":"上位类别"}}\n'
    "六维：物性=它是什么/属性(类别/形状/颜色/功能)；情境=场景条件；事件=发生了什么；"
    "因果=为什么/导致什么；感受=情绪评价；关联=跟什么人/梗/事/物扯上关系。每维 0~3 条，2~12 字短语。\n"
    "结构：点之间的关系三元组（导致/触发/依赖/属于/构成/替代/先于/对照），0~3 条；"
    "抽不出关系留空数组。\n"
    "上位：给重要特征点标上位类别（篮球→球类、判停逻辑→工作机制），0~6 条；"
    "形状/结构属性（圆形→几何形状）也要标。\n"
)

# 笔记规范唯一一份（2026-12-11 合并回顾起）：复述小进程的 system prompt 与
# 记忆巩固的「段回顾」合并 prompt 引用同一段文字——分类口径（experience/
# cognition/不需要记）、三行输出协议、六维特征格式改一处即两处同步。
NOTE_INSTRUCTIONS = _SYSTEM_PROMPT.split("，再分两类：\n", 1)[1]
NOTE_INSTRUCTIONS = "分类与输出协议：\n" + NOTE_INSTRUCTIONS

_KIND_LINE = re.compile(r"^\s*(experience|cognition|经历|认知)\s*$", re.IGNORECASE)


def restater_enabled() -> bool:
    """DL_RESTATE=1 才启用；默认关=全链零行为（退役线同 refiner_enabled）。"""
    return os.environ.get("DL_RESTATE") == "1"


def _strip_fence(text: str) -> str:
    s = (text or "").strip()
    if s.startswith("```"):
        parts = s.split("```")
        if len(parts) >= 2:
            s = parts[1].removeprefix("json").strip()
    return s


def _parse_reply(raw: str) -> tuple[str, str | None, dict | None]:
    """三行输出 → (kind, note, features)。

    kind ∈ {"experience", "cognition", "skip"}。首行不是分类行或没有分类行
    （模型只给了一段笔记）→ 按 experience 处理（zhp 拍板：宁可淡出，不要
    永久污染）。笔记正文 <10 字或声明"不需要记"→ (skip, None, None)。
    第三行起是结构特征 JSON（zhp 12-11 六维+结构+上位）；抽不出 → None，
    笔记照常落库（特征只是加料，不是门槛）。
    """
    s = _strip_fence(raw)
    if not s:
        return ("skip", None, None)
    lines = s.split("\n")
    first = lines[0].strip()
    m = _KIND_LINE.match(first)
    if m:
        token = m.group(1).lower()
        kind = "cognition" if token in ("cognition", "认知") else "experience"
        rest_lines = lines[1:]
    else:
        if "不需要记" in first[:20]:
            return ("skip", None, None)
        kind = "experience"  # 无分类行：整段当经历笔记
        rest_lines = lines

    # 特征 JSON：从后往前找第一个能解析成 dict 的行块（含跨行 JSON）
    feats: dict | None = None
    body_lines: list[str] = []
    rest_text = "\n".join(rest_lines)
    brace = rest_text.find("{")
    if brace >= 0:
        feats = _parse_features_block(rest_text[brace:])
        if feats is not None:
            body_lines = rest_text[:brace].split("\n")
    if feats is None:
        body_lines = rest_lines

    body = "\n".join(body_lines).strip()
    if not body or len(body) < 10 or "不需要记" in body[:20]:
        return ("skip", None, None)
    return (kind, body[:500], feats)


def _parse_features_block(text: str) -> dict | None:
    """把第三行的特征 JSON 解析成标准特征 dict（复用 features.parse_features）。"""
    try:
        from domain.memory.memory.recall.unified.features import parse_features

        return parse_features(text)
    except Exception:
        logger.debug("restater: feature block parse failed (degrade to none)", exc_info=True)
        return None


def _extract_note(text: str) -> str | None:
    """兼容旧接口：只取笔记正文（不分类）。"""
    _kind, note = _parse_reply(text)
    return note


def add_restatement_experience(text: str, *, features: dict | None = None) -> dict:
    """经历类复述入库：phase=experience、source=restate、短期层。

    与认知通道的区别：不进认知白名单（不参与被动联想注入）、靠新鲜度衰减、
    可被 dream/复盘流程从经历里再提炼成认知——与 conversation/digest 同族。
    UNIQUE(source, chunk_hash) 保证同一段笔记原文不会重复入库。永不抛：
    失败返回 {}（调用方按"没落成"处理）。
    """
    try:
        from domain.memory.memory.recall.unified.cognition_store import (
            _embed_text_best_effort,
            _persist_slice,
        )
        from domain.memory.memory.recall.unified.slice import Slice
        from domain.memory.memory.recall.vector import _embedding_to_blob, _get_db

        now = time.time()
        sl = Slice(
            body=text,
            source=EXPERIENCE_SOURCE,
            chunk_hash="",  # _persist_slice 按 md5(source:body) 生成
            phase="experience",
            source_kind=EXPERIENCE_SOURCE,
            horizon="short",
            created_at=now,
            authority=0.5,
            permanence=0.3,
            freshness=1.0,
            cognition_state=None,  # NULL = 经历切片
            provenance=f"restate:{now:.0f}",
            # 特征点（zhp 12-11 六维+结构+上位）：经历也带特征——回忆是特征
            # 对撞，不只是认知对撞；将来概念聚类要跨经历/认知同一套点。
            payload={"features": features} if features else None,
        )
        db = _get_db()
        try:
            cid = _persist_slice(db, sl)
            db.commit()
        finally:
            db.close()
        if not cid:
            return {}
        emb = _embed_text_best_effort(text)
        if emb:
            db = _get_db()
            try:
                db.execute(
                    "UPDATE chunks SET embedding=? WHERE id=?",
                    (_embedding_to_blob(emb), cid),
                )
                db.commit()
            finally:
                db.close()
        return {"chunk_id": cid, "source": EXPERIENCE_SOURCE}
    except Exception:
        logger.warning("restater: 经历类入库失败（降级不落）", exc_info=True)
        return {}


def save_restatement(kind: str, note: str, features: dict | None) -> dict | None:
    """把模型判好类的笔记按道入库（认知→长期层 / 经历→短期层）。

    从 write_restatement 抽出（2026-12-11 合并回顾复用）：巩固的段回顾在
    同一次调用里同时产出叙事与笔记，写库这一步与复述小进程完全同一条路
    ——关键实体补漏、两通道、日志口径都在这里。永不抛；落不成返回 None。
    """
    try:
        text = (note or "").strip()
        if not text:
            return None
        feats = features
        if feats is not None:
            # 关键实体补漏（zhp 12-11）：专名漏进特征点=下次说这个名字对不上。
            from domain.memory.memory.recall.unified.features import ensure_key_entities

            feats = ensure_key_entities(feats, text)
        if kind == "cognition":
            from domain.memory.memory.recall.unified.cognition_store import add_cognition_direct

            payload = {"features": feats} if feats else None
            res = add_cognition_direct(text, source="knowledge", payload=payload) or {}
        else:
            res = add_restatement_experience(text, features=feats) or {}
        cid = res.get("chunk_id") or res.get("new_chunk_id")
        if not cid:
            logger.warning("restater: 入库未返回 id（kind=%s res=%s）", kind, str(res)[:120])
            return None
        logger.info("restater: 笔记入库（%s）chunk_id=%s 特征=%s note=%s",
                    kind, cid, "有" if feats else "无", text[:60])
        return {"kind": kind, "note": text, "chunk_id": cid, "features": feats}
    except Exception:
        logger.warning("restater: 笔记入库失败（降级不落）", exc_info=True)
        return None


def write_restatement(
    context: str,
    *,
    chat_fn: Callable[..., str] | None = None,
    write_fn: Callable[..., dict] | None = None,
    exp_write_fn: Callable[..., dict] | None = None,
) -> dict | None:
    """把一段交换蒸馏成小满自己的笔记，按模型自判的类别分道入库。

    返回 {kind, note, chunk_id}；小满决定不记/失败 → None。chat_fn/write_fn/
    exp_write_fn 供测试注入；产线默认 call_llm（summary 便宜模型位）、
    add_cognition_direct（认知）与 add_restatement_experience（经历）。

    2026-12-11 起产线不再由本函数产出记忆（agent 侧 per-turn 触发已停用）：
    笔记并进记忆巩固的「段回顾」合并调用（consolidation_runtime.review_session
    → save_restatement）。本函数保留给实验/回滚用。
    """
    try:
        if chat_fn is None:
            from infrastructure.ai.llm import call_llm

            def chat_fn(msgs: list[dict[str, str]], **_kw) -> str:  # noqa: N803
                body = "\n\n".join(
                    f"{'小满' if m['role'] == 'assistant' else '对话'}：{(m.get('content') or '').strip()}"
                    for m in msgs if m.get("role") != "system")
                return call_llm(body, system_prompt=_SYSTEM_PROMPT) or ""

        msgs: list[dict[str, str]] = [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": f"这段交换：\n{context}"},
        ]
        raw = chat_fn(msgs, temperature=_RESTATE_TEMPERATURE, max_tokens=700) or ""
        kind, note, feats = _parse_reply(raw)
        if not note:
            logger.info("restater: 小满决定不记（对话无长期价值内容）")
            return None
        if write_fn is None and exp_write_fn is None:
            return save_restatement(kind, note, feats)
        # 注入路径（测试/实验）：沿用调用方给的写函数
        from domain.memory.memory.recall.unified.features import ensure_key_entities

        if feats is not None:
            feats = ensure_key_entities(feats, note or context)
        if kind == "cognition":
            if write_fn is None:
                from domain.memory.memory.recall.unified.cognition_store import (
                    add_cognition_direct as write_fn,  # noqa: N813
                )
            payload = {"features": feats} if feats else None
            res = write_fn(note, source="knowledge", payload=payload) or {}
        else:
            if exp_write_fn is None:
                exp_write_fn = add_restatement_experience
            res = exp_write_fn(note, features=feats) or {}
        cid = res.get("chunk_id") or res.get("new_chunk_id")
        if not cid:
            logger.warning("restater: 入库未返回 id（kind=%s res=%s）", kind, str(res)[:120])
            return None
        logger.info("restater: 笔记入库（%s）chunk_id=%s 特征=%s note=%s",
                    kind, cid, "有" if feats else "无", note[:60])
        return {"kind": kind, "note": note, "chunk_id": cid, "features": feats}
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
        # 与 refiner 共用净发言提取（2026-12-10 晚修：原前缀黑名单抓到的是
        # 会话开场样板行，语音唤醒行被整条跳过——复述上下文从来不是用户原话）
        from domain.memory.memory.recall.unified.signal import extract_user_net_lines

        user_lines = extract_user_net_lines(messages, limit=2)
        if not user_lines:
            return
        context = "\n".join(f"用户：{line}" for line in user_lines)
        context += f"\n小满：{(reply or '').strip()[:400]}"
        agent._restater_spawned = True
        spawn_restater(context)
        logger.info("restater: spawned (context %d chars)", len(context))
    except Exception:
        logger.debug("restater spawn skipped", exc_info=True)


__all__ = ["restater_enabled", "write_restatement", "spawn_restater",
           "spawn_restater_if_enabled"]
