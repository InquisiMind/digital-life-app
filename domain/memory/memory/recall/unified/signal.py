"""召回信号净化与装配（P1 信封剥离 + P1.5 工具信号，2026-12-09 落地）。

设计出处（zhp 2026-12-08~09 拍板的"信号载体"原则）：
- 检索/入库只收净信号：净事实 1.0 / 模型思考 0.8 / 工具净意图 0.7 / 工具净返回 0.5
- 事件模板信封（"💬 新消息/窗口：/发言："）与工具 schema 骨架用"注册制模板
  反向剥离"通用地剥——模板在 event_registry 一处登记，这里反向解析成前缀
  正则把净文本切出来；实例级覆写模板由 heartbeat 渲染时经 register_template 注册
- 哪些信号值得召回由召回引擎判（权重是先验，不是硬闸）

对照实验 results/tool_signal_test.json（experiments/memory-lab）：语音汇报
场景加一行工具净意图即把通道纪律顶到 rank=1；唤醒信封垫字数开闸实锤
（zhp 2026-12-08 点名）。

风格对齐 fts.py：永不抛——剥离失败一律回退原文（检索/入库非阻断点）；
命名 logger + 懒 %s 日志。
"""

from __future__ import annotations

import json
import logging
import re
import string
import threading
from typing import Any

logger = logging.getLogger("domain.memory.recall.unified.signal")

__all__ = [
    "strip_envelope",
    "register_template",
    "render_tool_intent",
    "sanitize_tool_result",
    "build_recall_signals",
]


# ───────────────────── 模板反向剥离（strip_envelope）─────────────────────

# 内容字段优先级：命中即以该字段为净文本起点；全部未命中取整个模板之后
# （纯元数据信封如 initiative/birth 的净文本≈空，正好被调用方的长度闸滤掉）
_CONTENT_FIELDS = ("text", "transcript", "content", "reason", "last_sent_text", "description")

# 净文本捕获后的行级样板：wrapper 头尾与行为指令尾（与 consolidation
# _WAKE_TEMPLATE_FEATURES、experience/renderer._WAKE_DIRECTIVE_MARKERS 同源）
_WRAPPER_MARKERS = (
    "── /当下事件 ──",
    "## ── ↓ 当下事件 ↓ ──",
    "### 唤醒原因",
    "⏰ 当前时间：",
    "如需回应，必须用",
)

# 模板 → type_id 注册表（插入序 = 匹配序）；registry 出厂模板启动时灌入，
# heartbeat 实例覆写经 register_template 运行时追加
_TEMPLATE_TYPE: dict[str, str | None] = {}
_TEMPLATE_LOCK = threading.Lock()
_TEMPLATES_LOADED = False
# 模板 → (前缀正则[含 net 捕获组], 尾部短字面量表)；解析失败缓存 False
_REGEX_CACHE: dict[str, tuple[re.Pattern[str], tuple[str, ...]] | False] = {}

# ── 结构化锚点信封（2026-12-10 傍晚补，评审建议"模板追不上就按锚点识别"）──
# 线上两类高频壳不来自事件注册表（模板循环 0/1534 全失配，见
# memory-module-status.md 2026-12-10 小节）：静默期收集块
# （infrastructure/perception/voice/silent.py WakeSummary）与会话中途注入
# 提示（infrastructure/ai/agent.py _inject_due_db_events）。按固定锚点剥
# scaffolding 留净内容；锚点若再漂移则静默失配回退原文（永不抛）。
_SILENT_PREAMBLE = "（你刚从静默期返回"
_SILENT_DROP_MARKERS = ("调 get_silent_log",)
_SILENT_SECTION_LINES = ("[背景]", "[当前情况]")
_TRIGGER_TAIL = "（←触发句）"
_TRIGGER_TIME = re.compile(r"^\[\d{2}:\d{2}\]\s*")
_INJECT_HEAD = re.compile(r"^\[#\d+ · 新消息到达 - 会话中途注入\]\s*\n?")
_INJECT_META_PREFIXES = ("⏰ 当前时间：", "🕐 发言时间：", "> 注：")


def _strip_anchored(text: str) -> str | None:
    """锚点识别两类注册表外信封，剥 scaffolding 留净内容。

    未命中返回 None（strip_envelope 继续走模板循环）；命中返回剥壳文本
    （注入体的 body 可能还套注册表模板，剥后仍需过模板循环）。永不抛。
    """
    try:
        if text.startswith(_SILENT_PREAMBLE):
            out: list[str] = []
            for ln in text.split("\n"):
                s = ln.strip()
                if s.startswith(_SILENT_PREAMBLE) or not s:
                    continue
                if any(mk in ln for mk in _SILENT_DROP_MARKERS):
                    continue
                if s in _SILENT_SECTION_LINES:
                    continue
                if s.endswith(_TRIGGER_TAIL):
                    s = s[: -len(_TRIGGER_TAIL)].rstrip()
                s = _TRIGGER_TIME.sub("", s)
                if s:
                    out.append(s)
            return "\n".join(out).strip()
        head = _INJECT_HEAD.match(text)
        if head:
            out2: list[str] = []
            for ln in text[head.end():].split("\n"):
                if any(ln.strip().startswith(pfx) for pfx in _INJECT_META_PREFIXES):
                    continue
                if ln.strip():
                    out2.append(ln)
            return "\n".join(out2).strip()
        return None
    except Exception:
        logger.debug("signal: anchored strip failed (fallback to raw)", exc_info=True)
        return None


def register_template(template: str, type_id: str | None = None) -> None:
    """注册运行时才出现的模板（heartbeat 实例级 prompts_override 不在出厂
    注册表里——见 heartbeat._resolve_event_template）。幂等。"""
    if not isinstance(template, str) or not template.strip():
        return
    with _TEMPLATE_LOCK:
        if template not in _TEMPLATE_TYPE:
            _TEMPLATE_TYPE[template] = type_id
            logger.info(
                "signal: runtime template registered%s", f" ({type_id})" if type_id else ""
            )


def _load_registry_templates() -> None:
    """出厂模板从 event_registry 灌入（import 时 _register_all 已装好注册表）。

    懒 import 对齐 agent.py 的方法内 import 惯例，避免 domain.lifecycle ↔
    domain.memory 模块级 import 环。
    """
    global _TEMPLATES_LOADED
    if _TEMPLATES_LOADED:
        return
    _TEMPLATES_LOADED = True
    try:
        from domain.lifecycle import event_registry

        for definition in event_registry.list_event_types():
            template = event_registry.resolve_prompt_template(definition.type_id)
            if template:
                with _TEMPLATE_LOCK:
                    _TEMPLATE_TYPE.setdefault(template, definition.type_id)
        logger.info("signal: %d event templates loaded from registry", len(_TEMPLATE_TYPE))
    except Exception as exc:
        logger.debug("signal: event_registry unavailable, envelope strip degraded: %s", exc)


def _known_templates() -> list[str]:
    _load_registry_templates()
    try:
        with _TEMPLATE_LOCK:
            return list(_TEMPLATE_TYPE)
    except Exception:
        return []


def _build_regex(template: str) -> tuple[re.Pattern[str], tuple[str, ...]] | False:
    """模板 → (前缀正则, 尾部短字面量表)。

    策略（2026-12-09 定稿）：不整模板强匹配——模板尾部常有可空 block 字段
    （{spoken_delay_block} 等），渲染后留空白行、外层还有 heartbeat wrapper，
    全匹配太脆。改为"前缀锚定 + 捕获到尾"：净文本 = 内容字段起点到文本尾部，
    尾部 wrapper 行由 _WRAPPER_MARKERS 行级剔除、短尾部字面量（引号类）trim。
    """
    try:
        parts = list(string.Formatter().parse(template))
    except Exception as exc:
        logger.debug("signal: template parse failed (%s…): %s", template[:30], exc)
        return False
    # 内容字段定位：字段所在 part 的 literal 在字段之前，属于前缀锚
    cut = len(parts)
    for cand in _CONTENT_FIELDS:
        for i, chunk in enumerate(parts):
            if chunk[1] == cand:
                cut = i
                break
        if cut < len(parts):
            break
    regex_bits: list[str] = []
    suffix_lits: list[str] = []
    anchor_len = 0  # 前缀里的非空白字面量字符数——反向剥离的锚
    for i, (lit, fname, _spec, _conv) in enumerate(parts):
        if lit:
            seg = r"\s*" if not lit.strip() else re.escape(lit)
            if i <= cut:
                regex_bits.append(seg)
                if lit.strip():
                    anchor_len += len(lit.strip())
            else:
                # 内容字段之后的字面量是尾部样板：中长的做行内替换（如
                # "上一轮留下的备注："），极短的做尾剔除（如 awaiting_reply 的引号）
                s = lit.strip()
                if 5 <= len(s) <= 20:
                    suffix_lits.append("\n" + s)
                elif 0 < len(s) <= 4:
                    suffix_lits.append(s)
        if fname and i < cut:
            regex_bits.append(r".*?")  # 前缀里的元数据字段非贪婪，靠后续字面量锚定
    if anchor_len < 2:
        # 前缀没有字面量锚（如 town.event 的 '{headline}\n\n{body}'）——
        # 正则会匹配任何文本（误剥普通话）。纯字段模板本来就没有信封可剥，
        # 判定不可用、缓存负结果，strip_envelope 走回退。
        logger.debug("signal: template has no literal anchor (%s…), unusable", template[:30])
        return False
    try:
        compiled = re.compile("".join(regex_bits) + r"(?P<net>[\s\S]*)")
    except re.error as exc:
        logger.debug("signal: template regex failed (%s…): %s", template[:30], exc)
        return False
    return compiled, tuple(suffix_lits)


def strip_envelope(text: str) -> tuple[str, str | None]:
    """事件模板信封反向剥离：剥掉唤醒样板，返回 (净文本, 事件类型|None)。

    - 匹配任一已知模板（出厂注册表 + heartbeat 注册的实例覆写）
    - 未匹配 / 解析失败 / 空文本 → (原文, None)，永不抛
    - 纯元数据信封（无内容字段）净文本≈空，由调用方长度闸滤掉
    """
    if not isinstance(text, str) or not text.strip():
        return (text or "", None)
    anchored = _strip_anchored(text)
    if anchored is not None:
        logger.debug("signal: anchored envelope stripped (%d→%d chars)",
                     len(text), len(anchored))
        text = anchored  # 锚点剥后继续走模板循环（注入体可能还套注册表壳）
    for template in _known_templates():
        entry = _REGEX_CACHE.get(template)
        if entry is None:
            entry = _build_regex(template)
            _REGEX_CACHE[template] = entry
        if entry is False:
            continue
        regex, suffix_lits = entry
        try:
            m = regex.search(text)
        except Exception:
            continue
        if not m:
            continue
        net = (m.group("net") or "").strip()
        # 行级剔除 wrapper / 指令尾
        net = "\n".join(
            ln for ln in net.split("\n")
            if not any(mk in ln for mk in _WRAPPER_MARKERS)
        ).strip()
        # 尾部字面量处理：中长的行内替换为换行，极短的只在结尾 trim 一次
        for lit in suffix_lits:
            if len(lit) > 4:
                net = net.replace(lit.strip(), "\n")
            elif net.endswith(lit):
                net = net[:-len(lit)].rstrip()
        net = net.strip()
        with _TEMPLATE_LOCK:
            tid = _TEMPLATE_TYPE.get(template)
        if tid:
            logger.debug("signal: envelope stripped (type=%s, %d→%d chars)",
                         tid, len(text), len(net))
        return (net, tid)
    return (text, None)


# ───────────────────── 工具信号（P1.5）─────────────────────

_SIGNAL_CAP = 200
_BRACE_GROUP = re.compile(r"\{[^{}]*\}")


def _json_string_values(data: Any, depth: int = 0) -> list[str]:
    """递归抽取 JSON 里的字符串值（参数语义），深度/条数有界。"""
    out: list[str] = []
    if depth > 4:
        return out
    if isinstance(data, str):
        s = data.strip()
        if s:
            out.append(s)
    elif isinstance(data, dict):
        for v in data.values():
            out.extend(_json_string_values(v, depth + 1))
            if len(out) >= 10:
                break
    elif isinstance(data, (list, tuple)):
        for v in list(data)[:20]:
            out.extend(_json_string_values(v, depth + 1))
            if len(out) >= 10:
                break
    return out[:10]


def render_tool_intent(tool_calls: Any) -> str | None:
    """tool_calls → 净意图行（剥 JSON schema 骨架，只留函数名 + 参数值）。

    "调用 send_message：帮我把报价单发给客户"——与思考同级权重 0.7 入 query。
    空调用/解析失败返回 None，永不抛。
    """
    if not isinstance(tool_calls, (list, tuple)):
        return None
    lines: list[str] = []
    for tc in tool_calls:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function")
        if not isinstance(fn, dict):
            continue
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        args: Any = None
        args_raw = fn.get("arguments")
        if isinstance(args_raw, str) and args_raw.strip():
            try:
                args = json.loads(args_raw)
            except Exception:
                args = None
        elif isinstance(args_raw, dict):
            args = args_raw
        values = _json_string_values(args) if isinstance(args, dict) else []
        rendered = "，".join(values[:6])
        lines.append(f"调用 {name}：{rendered}" if rendered else f"调用 {name}")
        if len(lines) >= 4:
            break
    if not lines:
        return None
    return "；".join(lines)[:_SIGNAL_CAP]


def sanitize_tool_result(name: str, content: Any) -> str | None:
    """工具返回 → 净化短段（JSON 解值/剥花括号噪声/压空白/截 200）。

    工具返回参与 query 但降权（0.5）：执行结果决定下一步思路（zhp 2026-12-09：
    "不单纯是跳过，跳过就有点怪怪的"），值判别交给召回引擎。空/纯噪声 → None。
    """
    if content is None:
        return None
    if isinstance(content, str):
        text = content
    else:
        try:
            text = json.dumps(content, ensure_ascii=False)
        except Exception:
            text = str(content)
    if not text.strip():
        return None
    stripped = text.strip()
    if stripped[:1] in ("{", "["):
        try:
            values = _json_string_values(json.loads(stripped))
            if values:
                text = "，".join(values)
        except Exception:
            pass
    text = _BRACE_GROUP.sub(" ", text)
    text = " ".join(text.split())
    if not text:
        return None
    label = str(name or "").strip()
    out = f"{label} 返回：{text}" if label else text
    return out[:_SIGNAL_CAP] or None


# ───────────────────── 信号装配（build_recall_signals）─────────────────────

_W_USER_LATEST, _W_USER_PREV, _W_USER_OLD = 1.0, 0.7, 0.5
_W_THINK, _W_INTENT, _W_RESULT = 0.8, 0.7, 0.5
_USER_MIN_CHARS, _THINK_MIN_CHARS, _THINK_KEEP_MIN_CHARS = 8, 30, 20

# 自注入面包屑（agent.py 原 _BREADCRUMB_MARKERS 迁入）：上一轮召回结果混进
# 下一轮 query 会提取到 "rest/闹钟/止损" 等自注入实体 → 回音污染（review
# 2026-07-23 "召回内容场景略有偏差" 的真根因）
_BREADCRUMB_MARKERS = (
    "🎯[", "[联想命中", "[命中:", "命中:", "score=", "[统一召回]", "框架自动注入",
    "[自动联想",  # 2026-12-01 新统一头（旧标记保留：DB 回灌的历史库存仍是旧格式）
    "[Route A", "如需更多调 sense_entity", "如需更多调 recall_memory",
)


def strip_breadcrumbs(text: str) -> str:
    """行级剥离自注入面包屑，抽出纯净对话内容。"""
    if not text:
        return ""
    return "\n".join(
        ln for ln in text.split("\n")
        if not any(mk in ln for mk in _BREADCRUMB_MARKERS)
    ).strip()


def build_recall_signals(new_messages: list[dict[str, Any]], *,
                         quiet_tools: set[str]) -> list[tuple[str, float]]:
    """把新消息批装配成加权多路召回信号（替代 agent 内联扫描）。

    role 白名单：user/assistant/tool；system 与未知角色一律不入 query
    （此前 role=system 落 else 分支，wake 首调时 system prompt 可能混进 query）。
    user 消息先 strip_envelope 再过长度闸——长度闸量的是人话不是信封
    （zhp 2026-12-08 实锤点名）。

    Returns:
        [(query_text, weight), ...]——与 agent._merge_turn_hits 的输入契约一致。
    """
    user_texts: list[str] = []
    think_texts: list[str] = []
    intents: list[str] = []
    results: list[str] = []
    envelopes = 0
    for m in new_messages:
        role = m.get("role")
        if role not in ("user", "assistant", "tool"):
            continue
        if role == "user":
            raw = m.get("content")
            if not isinstance(raw, str) or not raw:
                continue
            net, tid = strip_envelope(raw)
            if tid:
                envelopes += 1
            net = strip_breadcrumbs(net)
            if len(net.strip()) >= _USER_MIN_CHARS:
                user_texts.append(net)
        elif role == "assistant":
            raw = m.get("reasoning_content") or m.get("content") or ""
            if isinstance(raw, str) and raw:
                net = strip_breadcrumbs(raw)
                if len(net.strip()) >= _THINK_MIN_CHARS:
                    think_texts.append(net)
            intent = render_tool_intent(m.get("tool_calls"))
            if intent:
                intents.append(intent)
        else:  # role == "tool"
            name = str(m.get("name") or "")
            if name in quiet_tools:
                continue
            sanitized = sanitize_tool_result(name, m.get("content"))
            if sanitized:
                results.append(sanitized)

    queries: list[tuple[str, float]] = []
    # 三轮分权重联想：早一轮权重更低，让近期焦点真正相关的认知优先浮出
    for i in range(1, min(4, len(user_texts) + 1)):
        weight = _W_USER_LATEST if i == 1 else (_W_USER_PREV if i == 2 else _W_USER_OLD)
        queries.append((user_texts[-i][-500:], weight))
    # 思考只取最后一条：reasoning 是模型的当前关注点，旧轮思考已过时
    if think_texts and len(think_texts[-1].strip()) >= _THINK_KEEP_MIN_CHARS:
        queries.append((think_texts[-1][-500:], _W_THINK))
    queries.extend((s, _W_INTENT) for s in intents)
    queries.extend((s, _W_RESULT) for s in results)
    logger.info(
        "recall signals: user=%d think=%d intent=%d result=%d envelopes_stripped=%d",
        len(user_texts), len(think_texts), len(intents), len(results), envelopes,
    )
    return queries
