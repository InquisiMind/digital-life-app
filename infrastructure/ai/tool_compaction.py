"""工具上下文压缩 —— 单一事实源（agent 执行侧 + 经历流预算侧共用）。

分层（2026-12-08 zhp 梯度分层）：
  近端 ≤depth 轮      全量（args 全文 + 结果真身）
  中段 depth~mid 轮   结果 {CMP} 指针 + 入参摘要指针
  远端 >mid 轮        指针海卷行 + 历史 sys 注入过期标记

为什么单独成模块（2026-12-10 zhp 拍板）：经历流渲染器的 T0 预算曾按
**DB 原文**计数，而真实进模型的形态是压缩后的 payload——同一条 wake
原文 12.6 万字、压缩后 4.2 万字，被 5 万字的闸整段降级成一行摘要，
刚交付的文档/收件人/回读确认全丢。预算数学必须和压缩侧用同一把尺子，
否则两处各自演化、下次还会错配。这里只放纯函数，不持有状态、不 import
agent（agent 反向 import 本模块）。
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Sequence

# 真实 LLM tool_call_id 白名单（厂商格式正则）——与 _is_fake 标记双门校验。
_REAL_TOOL_ID_PATTERNS = (
    re.compile(r"^call_"),
    re.compile(r"^chatcmpl-"),
)

# tool_calls 入参不压缩白名单：这些工具的入参对 agent 回看有持续价值
# （发了什么消息、写了什么认知、留了什么 mental_context）。压了会丢失
# "我之前做过什么"。不在白名单的（execute_code/terminal/feishu_call/
# sense_* 等）入参执行完即过期，压成指针即可。
TOOL_CALLS_COMPACT_WHITELIST: frozenset = frozenset({
    # ── sys 环境注入 (每轮重新注入, 旧值有参考价值) ──
    "my_context", "social_context", "experience_stream", "entity_recall",
    "wake_signal", "schedule", "workspace", "social_feed",
    "system_context", "sense_status", "sense_schedule",
    # ── 写操作 (agent 要回看"我做了什么") ──
    "send_message", "rest", "add_cognition", "record_thought",
    "update_cognition", "register_tool", "register_skill",
})

# 历史 sys 环境注入过期标记（已退役，2026-12-11 zhp）：
# 旧 L3 曾把 >mid 轮的 sys 注入标成"已过期省略"，但它匹配到的是本轮自己的
# 唯一一份注入（slow_ctx 自 R1 起不落库），等于打掉工作面板。保留常量只为
# 兼容外部引用，语义已是"永不使用"。
SYS_INJECT_KEEP_CHARS = 600

# 结果指针 / 入参指针的形态参数（与 render_* 同源，估算直接调用渲染）
DEFAULT_FULL_DEPTH = 10
DEFAULT_MID_DEPTH = 20
DEFAULT_MIN_CHARS = 100


def resolve_depths() -> tuple[int, int, int]:
    """三层压缩的当前生效参数 (full, mid, min_chars)——env 可调，单一事实源。

    agent 的执行侧与经历流的估算侧都走这里：两边读同一个 env、同一个默认，
    否则预算数学会和实际交付形态错位（2026-12-10 zhp：压缩一定要算指针之后
    的长度，不是压缩前的原文）。
    """
    import os

    def _int(name: str, dflt: int) -> int:
        try:
            return max(0, int(os.environ.get(name, str(dflt))))
        except Exception:
            return dflt

    return (
        _int("DIGITAL_LIFE_TOOL_HISTORY_DEPTH", DEFAULT_FULL_DEPTH),
        _int("DIGITAL_LIFE_TOOL_MID_DEPTH", DEFAULT_MID_DEPTH),
        _int("DIGITAL_LIFE_TOOL_COMPACT_MIN_CHARS", DEFAULT_MIN_CHARS),
    )


def _tool_name(m: Dict[str, Any]) -> str:
    """工具名（API 行用 name，DB 行用 tool_name——两处都认）。"""
    return str(m.get("name") or m.get("tool_name") or "")


def is_real_tool_call(m: Dict[str, Any]) -> bool:
    """双门与逻辑：tool_call_id 命中厂商格式 且 无 _is_fake 标记。"""
    if m.get("_is_fake") is True:
        return False
    tid = str(m.get("tool_call_id") or "")
    if not tid:
        return False
    return any(p.match(tid) for p in _REAL_TOOL_ID_PATTERNS)


def render_tool_pointer(name: str, content: str, tid: str) -> str:
    """tool 结果指针（原文约 70-110 字符，含头部 preview）。

    单行紧凑：``{CMP} name=X id=Y pv="…" → recall_tool_result(ID)``。
    preview 固定 ``content[:40]``：send_message 的头部是 sent 状态、
    terminal 是命令输出头——足够模型粗判语义，不必都拉原文。
    """
    preview = str(content or "")[:40].replace("\n", " ").strip()
    return f"{{CMP}} name={name} id={tid} pv={preview!r} → recall_tool_result({tid})"


def has_live_tool_result(
    messages: Sequence[Dict[str, Any]],
    *,
    needle: str,
    name: str | None = None,
) -> bool:
    """模型可见上下文里，是否还有一条「没被压缩」的工具结果包含 ``needle``。

    "还看得到"的判据：``role == "tool"`` 行（可选再按工具名过滤）、正文含
    needle、且不是压缩产物——``{CMP}`` 指针只留原文前 40 字，正文里的内容
    模型已看不到。``recall_tool_result`` 取回的原文是一等工具行，命中即算
    看得到。
    """
    for m in messages:
        if not isinstance(m, dict) or m.get("role") != "tool":
            continue
        if name is not None and _tool_name(m) != name:
            continue
        content = str(m.get("content") or "")
        if content.startswith("{CMP}"):
            continue
        if needle in content:
            return True
    return False


def render_tool_call_args_pointer(name: str, args_str: str) -> str:
    """tool 入参指针：``{"_cmp": "name key1=val1 key2=val2"}``。

    hint 按工具类型提取关键字段（execute_code 取 import/def/URL、terminal
    取命令前缀、feishu_call 取 method+path 尾），不是无脑取第一个。
    """
    try:
        args = json.loads(args_str) if args_str else {}
    except Exception:
        args = {}
    if not isinstance(args, dict):
        args = {}

    def _short(s: Any, n: int = 30) -> str:
        return str(s)[:n].replace("\n", " ").strip()

    hint = ""
    if name == "execute_code":
        code = str(args.get("code") or "")
        imports = re.findall(r'(?:import|from)\s+(\S+)', code)[:3]
        defs = re.findall(r'def\s+(\w+)|class\s+(\w+)', code)[:2]
        urls = re.findall(r'https?://\S+', code)[:1]
        parts = []
        if urls:
            parts.append(_short(urls[0], 40))
        if imports:
            parts.append(",".join(imports))
        if defs:
            parts.append("/".join(d[0] or d[1] for d in defs))
        hint = " ".join(parts) if parts else f"~{len(code)}c"
    elif name == "terminal":
        cmd = str(args.get("command") or "")
        first_word = cmd.split()[0] if cmd.split() else ""
        hint = _short(first_word + " " + " ".join(cmd.split()[1:3]), 40)
    elif name == "feishu_call":
        method = args.get("method", "")
        path = str(args.get("path") or "")
        path_tail = path.rstrip("/").split("/")[-1] if path else ""
        hint = f"{method} {path_tail}".strip()
    elif name in ("recall_memory", "search_history"):
        query_fields = []
        for k in ("query", "subject", "predicate", "keyword"):
            if args.get(k):
                query_fields.append(f"{k}={_short(args[k], 25)}")
        hint = " ".join(query_fields)
    else:
        parts = []
        for k, v in args.items():
            if v:
                parts.append(f"{k}={_short(v, 25)}")
            if len(parts) >= 2:
                break
        hint = " ".join(parts)

    return json.dumps({"_cmp": f"{name} {hint}".strip()}, ensure_ascii=False)


def _row_full_chars(m: Dict[str, Any]) -> int:
    total = len(str(m.get("content") or ""))
    if m.get("tool_calls"):
        total += len(json.dumps(m["tool_calls"], ensure_ascii=False))
    return total


def estimate_segments_delivery_chars(
    segments: Sequence[Sequence[Dict[str, Any]]],
    *,
    depth: int | None = None,
    mid_depth: int | None = None,
    min_chars: int | None = None,
) -> List[List[int]]:
    """估算每行在「agent 三层压缩之后」真正占多少字符（与渲染执行同口径）。

    返回与 segments 同形的字符数矩阵。near-end 窗口跨段全局计算（agent 的
    ``_compact_old_tool_messages`` 也是在整个 payload 上数的），所以经历流
    按段估算必须把全部段一起传进来，不能逐段调。

    只估不压：不返回改写后的消息，调用方仍按原样回放。估算忽略远端的
    指针海卷行（只会更小，属保守方向）与 sys_tool 注入转对的少量开销。
    """
    if depth is None or mid_depth is None or min_chars is None:
        _d, _m, _c = resolve_depths()
        depth = _d if depth is None else depth
        mid_depth = _m if mid_depth is None else mid_depth
        min_chars = _c if min_chars is None else min_chars
    flat: List[tuple] = []  # (seg_i, row_i, message)
    for si, seg in enumerate(segments):
        for mi, m in enumerate(seg):
            flat.append((si, mi, m))

    real_idx = [
        k for k, (_, _, m) in enumerate(flat)
        if m.get("role") == "tool" and is_real_tool_call(m)
    ]
    candidates = set(real_idx[:-depth]) if depth > 0 else set(real_idx)

    compressible_ids: set = set()
    for k in candidates:
        m = flat[k][2]
        tid = str(m.get("tool_call_id") or "")
        name = _tool_name(m)
        if tid and name and name not in TOOL_CALLS_COMPACT_WHITELIST:
            compressible_ids.add(tid)

    costs: List[List[int]] = [[] for _ in segments]
    for k, (si, _mi, m) in enumerate(flat):
        role = m.get("role")
        content = str(m.get("content") or "")
        is_sys_inject = (role == "tool"
                         and str(m.get("tool_call_id") or "").startswith("sys_"))
        if is_sys_inject:
            # sys 环境注入（slow_ctx）永不压缩、永不省略（2026-12-11 zhp）：
            # 它们是本轮唯一一份工作面板，不落库、也没有原文可召回。
            cost = _row_full_chars(m)
        elif role == "tool" and k in candidates:
            if len(content) <= min_chars:
                cost = _row_full_chars(m)
            else:
                cost = len(render_tool_pointer(
                    _tool_name(m), content,
                    str(m.get("tool_call_id") or "")))
        elif role == "assistant" and m.get("tool_calls"):
            cost = len(content)
            for tc in m["tool_calls"]:
                if not isinstance(tc, dict):
                    continue
                tid = str(tc.get("id") or "")
                fn = tc.get("function") or {}
                if tid in compressible_ids:
                    cost += len(render_tool_call_args_pointer(
                        str(fn.get("name") or ""), fn.get("arguments") or ""))
                else:
                    cost += len(json.dumps(tc, ensure_ascii=False))
        else:
            cost = _row_full_chars(m)
        costs[si].append(cost)
    return costs
