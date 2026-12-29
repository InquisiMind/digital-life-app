"""单次模型请求观测流水（append-only JSONL；只观测，不改行为）。

2026-12-29 首轮延迟/缓存命中率排查（zhp 任务书 A「补观测」）的配套落点。
每条 = 一次发出的模型请求（含被服务端拒绝前的重试耗时），一行 JSON。

口径（2026-12-29 Codex 评审 4 条，逐条落实）：
1. 存逐请求原始值，不在写侧预聚合（p50/p95 查询时再算）。
2. 首增量按 文本 / 推理 / 工具调用 三类分记；某类没出现记 null（不是 0）——
   工具轮没有正文不算超时。
3. 缓存命中以服务端返回为准：响应没带 prompt_tokens_details.cached_tokens
   时 cache_read_tokens 记 null（unknown），不当零；cache_miss_tokens 只在
   两边都拿到时相减（prompt_tokens 即输入总量，OpenAI 兼容口径）。
4. 指纹覆盖最终请求的 system / tools / messages 三部分；first_diff_* 与
   「同实例上一请求」比较（跨 wake 也比——那正是缓存断裂的主要现场），
   标注差异块（system / tools / messages[i]）。消息级差异位置**不**折算成
   缓存失效 token 数——两者不是一回事，别在查询侧混用。

落盘：`get_project_root()/var/logs/llm_turn_metrics.jsonl`。长期留存、无轮转
（当前量级 ~0.2MB/天 ≈ 70MB/年；llm_payload_dumps 只留 12h，本文件是长期账）。
任何异常静默吞掉——这是旁路账本，绝不影响主流程。
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from typing import Any

_WRITE_LOCK = threading.Lock()

# 请求参数白名单：payload 里抽样/推理相关、对延迟归因有用的键。
_PARAM_KEYS = (
    "temperature",
    "top_p",
    "max_tokens",
    "thinking",
    "reasoning_effort",
    "stream",
    "seed",
    "frequency_penalty",
    "presence_penalty",
)


def _metrics_path() -> str:
    from infrastructure.config import get_project_root

    d = os.path.join(str(get_project_root()), "var", "logs")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "llm_turn_metrics.jsonl")


def _sha(obj: Any) -> str:
    try:
        s = json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:
        s = repr(obj)
    return hashlib.sha1(s.encode("utf-8", "replace")).hexdigest()[:12]


def fingerprint_request(payload: dict) -> dict:
    """对最终请求 payload 做三段指纹：system / tools / messages。

    messages 指纹列表**包含** system（下标 0），保持与 payload.messages 的
    下标一一对应；差异判定的优先序是 system → tools → messages，
    所以 system 变化报 first_diff_block="system"，不会误报成 messages[0]。
    """
    msgs = payload.get("messages") or []
    tools = payload.get("tools") or []
    system_fp = _sha(msgs[0]) if msgs and msgs[0].get("role") == "system" else None
    return {
        "system_fp": system_fp,
        "tools_fp": _sha(tools),
        "messages_fps": [_sha(m) for m in msgs],
        "n_messages": len(msgs),
        "n_tools": len(tools),
    }


def compare_fingerprints(prev: dict | None, cur: dict) -> dict:
    """与上一请求的指纹比，返回 {first_diff_block, first_diff_index,
    prefix_identical_count}。prev 为 None（实例首请求）时全部记 null/0，
    调用方据此知道「没有可比对象」而不是「完全相同」。"""
    out = {
        "first_diff_block": None,
        "first_diff_index": None,
        "prefix_identical_count": 0,
    }
    if not prev:
        return out
    if prev.get("system_fp") != cur.get("system_fp"):
        out["first_diff_block"] = "system"
        return out
    if prev.get("tools_fp") != cur.get("tools_fp"):
        out["first_diff_block"] = "tools"
        return out
    p = prev.get("messages_fps") or []
    c = cur.get("messages_fps") or []
    i = 0
    while i < min(len(p), len(c)) and p[i] == c[i]:
        i += 1
    if i < max(len(p), len(c)):
        # 前缀在此断裂：i 可能是中段改写，也可能是上一请求长度处的纯追加。
        out["first_diff_block"] = "messages"
        out["first_diff_index"] = i
        out["prefix_identical_count"] = i
    else:
        out["prefix_identical_count"] = min(len(p), len(c))
    return out


def _ms(t0: float | None, at: float | None) -> float | None:
    if t0 is None or at is None:
        return None
    return round(max(0.0, (at - t0) * 1000.0), 1)


def _enabled() -> bool:
    """开关：环境变量 DL_TURN_METRICS（缺省开）。=0/off/false/no 关。
    关掉后整条旁路直接返回（连指纹都不算），进程级生效，重启生效。"""
    return os.environ.get("DL_TURN_METRICS", "").strip().lower() not in (
        "0", "off", "false", "no")


def emit_turn_metrics(agent: Any, raw_response: dict | None) -> None:
    """从 agent 实例收齐本轮观测，落一行 JSONL。任何失败静默。

    暂存字段由 agent.py 的 [观测] 插入点维护：
    - ``_tm_t0``          调用起点（time.monotonic，_chat 重试循环之前）
    - ``_tm_first``       {"text"/"reasoning"/"tool": 首非空增量时刻}
    - ``_tm_retry_429`` / ``_tm_retry_net``   本轮 429 / 网络重试次数
    - ``_tm_voice_wake``  最近一次 voice 拾取所在的 wake_id
    - ``_tm_prev_fp``     上一请求指纹（同实例跨请求比较的状态）
    - ``_last_payload_dump_obj``   最终请求 payload（与 dump 同源）
    """
    if not _enabled():
        return
    usage = (raw_response or {}).get("usage") or {}
    if not isinstance(usage, dict):
        usage = {}

    # ── token（口径 3：缺 = null，不是 0）────────────────────────────
    def _num(*keys: str) -> int | None:
        for k in keys:
            v = usage.get(k)
            if v is not None:
                try:
                    return int(v)
                except (ValueError, TypeError):
                    return None
        return None

    prompt_t = _num("prompt_tokens", "input_tokens")
    completion_t = _num("completion_tokens", "output_tokens")
    details = usage.get("prompt_tokens_details")
    cached_raw = details.get("cached_tokens") if isinstance(details, dict) else None
    try:
        cached_t = int(cached_raw) if cached_raw is not None else None
    except (ValueError, TypeError):
        cached_t = None
    miss_t = (
        prompt_t - cached_t
        if (prompt_t is not None and cached_t is not None)
        else None
    )

    # ── 最终请求 payload（与 dump 同源）──────────────────────────────
    dump_obj = getattr(agent, "_last_payload_dump_obj", None)
    payload = (dump_obj or {}).get("payload") or {}
    params = {k: payload[k] for k in _PARAM_KEYS if k in payload}
    params["messages"] = len(payload.get("messages") or [])
    params["tools"] = len(payload.get("tools") or [])

    cur_fp = fingerprint_request(payload) if payload else None
    prev_fp = getattr(agent, "_tm_prev_fp", None)
    if cur_fp is not None:
        cmp = compare_fingerprints(prev_fp, cur_fp)
        agent._tm_prev_fp = dict(cur_fp, wake_id=(dump_obj or {}).get("wake_id"))
    else:
        cmp = {"first_diff_block": None, "first_diff_index": None,
               "prefix_identical_count": 0}

    # ── 时序（口径 2：三类首增量，缺失 null）────────────────────────
    t0 = getattr(agent, "_tm_t0", None)
    first = getattr(agent, "_tm_first", None) or {}
    first_text = _ms(t0, first.get("text"))
    first_reason = _ms(t0, first.get("reasoning"))
    first_tool = _ms(t0, first.get("tool"))
    present = [v for v in (first_text, first_reason, first_tool) if v is not None]

    wake_id = (dump_obj or {}).get("wake_id")
    voice_wake = getattr(agent, "_tm_voice_wake", None)
    turn_index = (dump_obj or {}).get("call_seq")
    is_voice_first: bool | None = None
    if wake_id is not None and turn_index == 0:
        is_voice_first = voice_wake is not None and voice_wake == wake_id

    choices = (raw_response or {}).get("choices") or [{}]
    entry = {
        "ts": _dt_now_iso(),
        "iid": _instance_id(),
        "session_id": (dump_obj or {}).get("session_id") or getattr(agent, "session_id", None),
        "wake_id": wake_id,
        "turn_index": turn_index,
        "model": (raw_response or {}).get("model") or payload.get("model") or getattr(agent, "model", None),
        "request_params": params,
        "prompt_tokens": prompt_t,
        "cache_read_tokens": cached_t,
        "cache_miss_tokens": miss_t,
        "completion_tokens": completion_t,
        "first_text_delta_ms": first_text,
        "first_reasoning_delta_ms": first_reason,
        "first_tool_delta_ms": first_tool,
        "first_delta_ms": min(present) if present else None,
        "total_ms": _ms(t0, time.monotonic()),
        "is_voice_first": is_voice_first,
        "retry_429": getattr(agent, "_tm_retry_429", None),
        "retry_net": getattr(agent, "_tm_retry_net", None),
        "finish_reason": choices[0].get("finish_reason") if choices else None,
        "prefix": {
            "first_diff_block": cmp["first_diff_block"],
            "first_diff_index": cmp["first_diff_index"],
            "prefix_identical_count": cmp["prefix_identical_count"],
            "prev_messages": (prev_fp or {}).get("n_messages"),
            "messages": cur_fp["n_messages"] if cur_fp else None,
            "prev_wake_id": (prev_fp or {}).get("wake_id"),
        },
    }
    _append_line(entry)


def _dt_now_iso() -> str:
    import datetime as _dt

    return _dt.datetime.now().astimezone().isoformat(timespec="milliseconds")


def _instance_id() -> str | None:
    try:
        from infrastructure.config import get_app_instance_id

        return get_app_instance_id() or None
    except Exception:
        return None


def _append_line(entry: dict) -> None:
    line = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
    with _WRITE_LOCK:
        with open(_metrics_path(), "a", encoding="utf-8") as f:
            f.write(line + "\n")
