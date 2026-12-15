#!/usr/bin/env python3
"""查询侧特征车道（zhp 2026-12-11："对问题进行抽象之后再进行匹配"）。

写入侧（features.extract_features_for_memory / restater 三行协议）把记忆抽成了
「六维点 + 结构边 + 上位」。本模块补上查询侧的另一半：

  用户这句话 → 异步抽特征 → 落待用文件 → 下一轮召回时对撞

为什么必须异步（zhp 的延迟红线："0.3 秒不可接受"）：每句话同步跑一次 LLM 抽
特征会把召回从毫秒拖到秒级。与 refiner 同族——应答后后台跑、产物下一轮用，
联想本来就是背景浮现，一轮陈旧无伤（agent.py 既有契约）。

对撞方式（两条，都是零网络纯本地）：
  1. 特征词混进词法查询——实验室实测有效形态（results/signature_axis_eval.json：
     换实体同操作 10 题，纯字面 0/10，特征词混进查询 6/10）；
  2. 候选 payload 里的记忆特征与查询特征 feature_overlap → final_score 加成
     （结构相似四档见 features.feature_overlap）。

开关：DL_RECALL_FEATURES=1 才启用，默认关=全链零行为（开关由 zhp 亲自拨）。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger("domain.memory.recall.unified.features_lane")

_PENDING_NAME = "pending_query_features.json"
_SPAWN_GUARD = threading.Lock()
_BUSY = False
# 待用查询特征的保质期：设计口径是"下一轮用"，隔了几十分钟的话题早就翻了，
# 再拿旧特征去加权就是拿上上句话干扰这一句。过期即弃（下次唤醒重新抽）。
_MAX_PENDING_AGE_S = 15 * 60


def features_enabled() -> bool:
    """DL_RECALL_FEATURES=1 才启用；默认关=全链零行为（同 refiner/restater 口径）。"""
    return os.environ.get("DL_RECALL_FEATURES") == "1"


def _pending_path() -> Path:
    from infrastructure.config import get_instance_dir  # pragma: no cover - 薄封装

    return Path(get_instance_dir()) / "data" / _PENDING_NAME


def save_pending(features: dict | None, *, source_text: str = "") -> bool:
    """查询特征落实例盘（原子替换）。特征为空 → 不落盘返回 False。"""
    if not features:
        return False
    try:
        path = _pending_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(
            {"features": features, "source_text": (source_text or "")[:200],
             "saved_at": time.time()}, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
        return True
    except Exception:
        logger.warning("features_lane save_pending failed", exc_info=True)
        return False


def consume_pending() -> dict | None:
    """读走并删除待用查询特征（一次性）。无/坏/过期 → None。"""
    try:
        path = _pending_path()
        if not path.exists():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        path.unlink(missing_ok=True)
        feats = data.get("features") if isinstance(data, dict) else None
        if not isinstance(feats, dict) or not feats:
            return None
        saved_at = float(data.get("saved_at") or 0)
        if saved_at and (time.time() - saved_at) > _MAX_PENDING_AGE_S:
            logger.info("features_lane: 待用特征已过期（%.0f 分钟前），弃用",
                        (time.time() - saved_at) / 60)
            return None
        return {"features": feats,
                "source_text": str(data.get("source_text") or ""),
                "saved_at": saved_at}
    except Exception:
        logger.warning("features_lane consume_pending failed", exc_info=True)
        return None


def payload_features(payload: Any) -> dict | None:
    """候选的 payload（str/dict）→ 记忆特征 dict；没有 → None。永不抛。"""
    try:
        if not payload:
            return None
        data = json.loads(payload) if isinstance(payload, str) else payload
        if not isinstance(data, dict):
            return None
        feats = data.get("features")
        return feats if isinstance(feats, dict) and feats else None
    except Exception:
        return None


def feature_rerank(
    candidates: list[dict],
    query_features: dict | None,
    *,
    boost: float = 0.18,
    min_overlap: float = 0.25,
) -> int:
    """候选终排加成：payload 特征与查询特征对撞（原地改 final_score）。

    只在重叠分 ≥ min_overlap 时加，避免 +0.01 级噪声扰动排序。
    返回被加成的候选数（调用方打日志）。永不抛——特征只是加料，失败=零行为。
    """
    if not query_features or not candidates:
        return 0
    try:
        from domain.memory.memory.recall.unified.features import feature_overlap

        boosted = 0
        for c in candidates:
            mem_feats = payload_features(c.get("payload") or c.get("meta_payload"))
            if not mem_feats:
                continue
            ov = feature_overlap(query_features, mem_feats)
            score = float(ov.get("score") or 0.0)
            if score < min_overlap:
                continue
            c["final_score"] = float(c.get("final_score") or 0.0) + boost * score
            c["_feature_overlap"] = score
            c["_feature_matched"] = (ov.get("matched_points") or [])[:5]
            boosted += 1
        if boosted:
            logger.info("features_lane: 特征加成 %d 条（最高重叠 %.2f）",
                        boosted, max(c.get("_feature_overlap", 0) for c in candidates))
        return boosted
    except Exception:
        logger.debug("features_lane rerank failed (fallback zero)", exc_info=True)
        return 0


def spawn_query_features(user_text: str) -> bool:
    """应答后异步抽查询特征（带实例上下文的 daemon 线程；忙时拒新增）。"""
    global _BUSY
    if not features_enabled() or _BUSY or not (user_text or "").strip():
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
            from domain.memory.memory.recall.unified.features import (
                extract_features_for_query,
            )

            feats = extract_features_for_query(user_text)
            if save_pending(feats, source_text=user_text):
                logger.info("features_lane: 查询特征已备（下一轮用）text=%s",
                            (user_text or "")[:40])
            else:
                logger.info("features_lane: 查询抽不出特征（样本留档）text=%s",
                            (user_text or "")[:60])
        except Exception:
            logger.warning("features_lane thread failed", exc_info=True)
        finally:
            reset_current_instance_id(token)
            _BUSY = False

    threading.Thread(target=_run, daemon=True, name="query-features").start()
    return True


def spawn_query_features_if_enabled(agent: Any, messages: list[dict[str, Any]]) -> None:
    """agent 侧触发钩子（与 refiner/restater 同款过滤与单次闸）。"""
    try:
        if not features_enabled() or getattr(agent, "_query_features_spawned", False):
            return
        from domain.memory.memory.recall.unified.signal import extract_user_net_lines

        user_lines = extract_user_net_lines(messages, limit=1)
        if not user_lines:
            return
        agent._query_features_spawned = True
        spawn_query_features(user_lines[-1])
    except Exception:
        logger.debug("features_lane spawn skipped", exc_info=True)


__all__ = [
    "features_enabled",
    "save_pending",
    "consume_pending",
    "payload_features",
    "feature_rerank",
    "spawn_query_features",
    "spawn_query_features_if_enabled",
]
