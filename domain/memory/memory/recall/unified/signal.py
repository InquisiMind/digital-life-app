"""召回信号净化与装配（P1 信封剥离 + P1.5 工具信号，2026-12-09 落地）。

设计出处（zhp 2026-12-08~09 拍板的"信号载体"原则）：
- 检索/入库只收净信号：净事实 1.0 / 模型思考 0.8 / 工具净意图 0.7 / 工具净返回 0.5
- 事件模板信封（"💬 新消息/窗口：/发言："）与工具 schema 骨架用"注册制模板
  反向剥离"通用地剥——模板在 event_registry 一处登记，这里反向解析成前缀
  正则把净文本切出来；实例级覆写模板由 heartbeat 渲染时经 register_template 注册；
  退役的上一代出厂模板登记在 _RETIRED_TEMPLATES（存量历史不跟着改措辞）
- 哪些信号值得召回由召回引擎判（权重是先验，不是硬闸）

**改模板措辞会不会剥不掉（zhp 2026-12-11 问）**——三层兜底，不靠人肉记旧文：
  1. 现行措辞：每次启动从 event_registry 现读（+ 实例覆写运行时注册），改 yaml
     即自适应；
  2. 历史措辞：每个见过的模板自动追加进实例盘 append-only 历史
     （recall_template_history.json），重启后照样认得上一代、上上代；
  3. 未来措辞：注册表与历史都没命中时，按通用锚点认信封（"💬/窗口："标志 +
     "发言：…："分行）——改措辞当天就生效，不必等把旧文补进代码。
  _RETIRED_TEMPLATES 只是历史文件丢了/换实例时的种子，不是唯一来源。

对照实验 results/tool_signal_test.json（experiments/memory-lab）：语音汇报
场景加一行工具净意图即把通道纪律顶到 rank=1；唤醒信封垫字数开闸实锤
（zhp 2026-12-08 点名）。

风格对齐 fts.py：永不抛——剥离失败一律回退原文（检索/入库非阻断点）；
命名 logger + 懒 %s 日志。
"""

from __future__ import annotations

import json
import logging
import os
import re
import string
import threading
from typing import Any

logger = logging.getLogger("domain.memory.recall.unified.signal")

__all__ = [
    "strip_envelope",
    "is_wake_envelope",
    "register_template",
    "render_tool_intent",
    "sanitize_tool_result",
    "build_recall_signals",
    "extract_user_net_lines",
]


# ───────────────────── 模板反向剥离（strip_envelope）─────────────────────

# 内容字段优先级：命中即以该字段为净文本起点；全部未命中取整个模板之后
# （纯元数据信封如 initiative/birth 的净文本≈空，正好被调用方的长度闸滤掉）
_CONTENT_FIELDS = ("text", "transcript", "content", "reason", "last_sent_text", "description")

# 净文本捕获后的行级样板：唤醒壳的固定行 + 存量历史里的行为指令尾。
# 字样只在 domain/wake_envelope.py 定义一次（生成侧与读侧同源）；本模块不再抄。
from domain.wake_envelope import (  # noqa: E402
    INJECT_HEAD_PREFIX,
    INJECT_HEAD_TAG,
    LEGACY_INSTRUCTION_TAIL,
    NOW_LINE_PREFIX,
    SCAFFOLD_LINE_PREFIXES,
    SCAFFOLD_LINE_TOKENS,
    SILENT_PREAMBLE,
    SILENT_SECTION_LINES,
    SILENT_TRIGGER_TAIL,
    SPOKEN_TIME_PREFIX,
    WAKE_HEADER,
    WAKE_REASON_HEAD,
    WAKE_TRAILER,
)

# 与 2026-12-11 版逐项相同（行为不变），只是字样改为引用同源常量
_WRAPPER_MARKERS = (WAKE_TRAILER, WAKE_HEADER, WAKE_REASON_HEAD, NOW_LINE_PREFIX,
                    LEGACY_INSTRUCTION_TAIL)

# 模板 → type_id 注册表（插入序 = 匹配序）；registry 出厂模板启动时灌入，
# 退役模板排在其后，heartbeat 实例覆写经 register_template 运行时追加
_TEMPLATE_TYPE: dict[str, str | None] = {}
_TEMPLATE_LOCK = threading.Lock()
_TEMPLATES_LOADED = False
# 模板 → (前缀正则[含 net 捕获组], 尾部短字面量表)；解析失败缓存 False
_REGEX_CACHE: dict[str, tuple[re.Pattern[str], tuple[str, ...]] | False] = {}

# ── 退役模板（2026-12-11 补）──
# 唤醒 user 行按当时的模板逐字落库，存量历史不跟着模板改措辞：出厂模板一改字，
# 注册表里就只剩新一代，旧记录的壳从此剥不掉——信封字样被当成原话垫进检索
# query（12-08 点名的病原样复发；改措辞当天的对照实验实测）。
# 下面只是**种子**：每启动一次，注册表里见到的模板 + 实例覆写都会自动追加进
# 实例盘的 recall_template_history.json（append-only），换措辞后重启照样认得
# 上一代；再往外还有 _strip_message_anchor 的通用锚点兜底（从没见过的措辞）。
_RETIRED_TEMPLATES: tuple[tuple[str, str], ...] = (
    # message 上一代（~2026-12-11，「私聊」标注版）
    (
        "💬 新消息（私聊）。\n窗口：{chat_id}（私聊）\n"
        "发言：{sender_name}（{sender_id}）：{text}\n{spoken_delay_block}\n{attachments_block}",
        "message",
    ),
    # group_message 上一代（同期，「群聊」「群」标注版）
    (
        "💬 群聊有新消息。\n窗口：{chat_name}（{chat_id}，群）\n"
        "发言：{sender_name}{sender_position}（{sender_id}）：{text}\n"
        "{spoken_delay_block}\n{_merged_texts_block}\n{attachments_block}",
        "group_message",
    ),
    # perception_signal 上一代（~2026-12-24，头行带「（点名/对话延续）」；
    # zhp 把这套措辞定为出厂新标准时换的，存量会话里全是旧头行）
    (
        "👁️ 语音消息（点名/对话延续）。\n我的听觉信号：{transcript}\n{_merged_texts_block}",
        "perception_signal",
    ),
    # instance_restarted 上一代（~2026-12-24，去掉「（不是我的错误）。原对话
    # 历史已接续加载。」）
    (
        "⏸️→▶️ 系统重启打断了我上一个工作段（不是我的错误）。原对话历史已接续加载。\n"
        "打断时距最后一次动作：{turn_age_s} 秒（中断时刻：{interrupted_at}）",
        "instance_restarted",
    ),
)

# ── 模板历史落盘（2026-12-11 zhp 问"改措辞会不会剥不掉"的第二层）──
# 见过就记住，append-only：今天改 yaml、明天重启，旧措辞仍在表里。
_TEMPLATE_HISTORY_NAME = "recall_template_history.json"


def _history_path() -> Any:
    from pathlib import Path

    from infrastructure.config import get_instance_dir

    return Path(get_instance_dir()) / "data" / _TEMPLATE_HISTORY_NAME


def _load_template_history() -> dict[str, str | None]:
    """读实例盘的模板历史；无/坏 → 空表（永不抛）。"""
    try:
        p = _history_path()
        if not p.exists():
            return {}
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k): (str(v) if v else None) for k, v in data.items()}
    except Exception:
        logger.debug("signal: template history read failed (skip)", exc_info=True)
    return {}


def _remember_template(template: str, type_id: str | None) -> None:
    """模板追加进历史文件（幂等；原子替换）。失败只记 debug——历史丢了还有锚点层。"""
    _remember_templates({template: type_id})


def _remember_templates(entries: dict[str, str | None]) -> None:
    """批量追加进历史文件（一次读改写；调用方已持有一致快照）。

    只在实例目录已存在时落盘：测试/脚本环境没有真实实例目录（get_instance_dir
    回退到某个默认实例），此时静默跳过，不往别人的 data 目录里写文件。
    """
    try:
        p = _history_path()
        if not p.parent.parent.exists():
            return  # 实例目录不存在 = 非真实运行环境，不落盘
        data = _load_template_history()
        added = {t: tid for t, tid in entries.items()
                 if isinstance(t, str) and t.strip() and t not in data}
        if not added:
            return
        data.update(added)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, p)
        logger.info("signal: 模板措辞记入历史 %d 条（现共 %d 条）", len(added), len(data))
    except Exception:
        logger.debug("signal: template history persist failed", exc_info=True)

# ── 通用消息锚点（2026-12-11 zhp 问"改措辞会不会自适应"的第三层）──
# 模板/历史都没命中时（措辞刚改、还没重启、换了个从没见过的措辞）：
# 消息类信封的骨架稳定——"来消息了"的图标行 + 窗口行 + 发言行，发言正文在
# 最后一个"发送人（id）："之后。按骨架认，不比字面。误伤控制：必须同时见到
# 图标行的头和 发言 行，才认定为消息信封。
_MSG_HEADS = ("💬", "📩", "📨", "✉️", "🗨️")
_SPEECH_LINE = re.compile(r"^发言[：:]\s*(?P<who>.+?)[：:]\s*(?P<net>.*)$")


def _strip_message_anchor(text: str) -> str | None:
    """按消息信封骨架剥净文本；骨架不完整返回 None。永不抛。

    识别的形态（措辞不限，只认骨架）：
        <任意图标行：💬 / 📩 / …>
        <任意窗口行：窗口：…>
        <发言行：发言：发送人（id）：正文>
        [可空 block 行 / wrapper 尾]
    正文之后的其余行原样保留（多条消息合并送达时发言行后面可能还有内容）。
    """
    try:
        lines = text.split("\n")
        head_i = next((i for i, ln in enumerate(lines)
                       if ln.strip().startswith(_MSG_HEADS)), -1)
        if head_i < 0:
            return None
        speech_i = -1
        quoted: list[str] = []
        for i in range(head_i + 1, len(lines)):
            m = _SPEECH_LINE.match(lines[i].strip())
            if m:
                speech_i = i
                quoted.append((m.group("net") or "").strip())
                break
        if speech_i < 0:
            return None
        for ln in lines[speech_i + 1:]:
            if any(mk in ln for mk in _WRAPPER_MARKERS):
                continue
            if ln.strip():
                quoted.append(ln.strip())
        net = "\n".join(q for q in quoted if q).strip()
        return net or None
    except Exception:
        logger.debug("signal: message anchor strip failed (fallback)", exc_info=True)
        return None


# ── 结构化锚点信封（2026-12-10 傍晚补，评审建议"模板追不上就按锚点识别"）──
# 线上两类高频壳不来自事件注册表（模板循环 0/1534 全失配，见
# memory-module-status.md 2026-12-10 小节）：静默期收集块
# （infrastructure/perception/voice/silent.py WakeSummary）与会话中途注入
# 提示（infrastructure/ai/agent.py _inject_due_db_events）。按固定锚点剥
# scaffolding 留净内容；锚点若再漂移则静默失配回退原文（永不抛）。
# 锚点字样与生成方同源：domain/wake_envelope.py（2026-12-24 收口）。
_SILENT_DROP_MARKERS = ("调 get_silent_log",)
_TRIGGER_TIME = re.compile(r"^\[\d{2}:\d{2}\]\s*")
_INJECT_HEAD = re.compile(
    rf"^\[#\d+ · {re.escape(INJECT_HEAD_TAG)}\]\s*\n?")
_INJECT_META_PREFIXES = (NOW_LINE_PREFIX, SPOKEN_TIME_PREFIX, "> 注：")


def _strip_anchored(text: str) -> str | None:
    """锚点识别两类注册表外信封，剥 scaffolding 留净内容。

    未命中返回 None（strip_envelope 继续走模板循环）；命中返回剥壳文本
    （注入体的 body 可能还套注册表模板，剥后仍需过模板循环）。永不抛。
    """
    try:
        if text.startswith(SILENT_PREAMBLE):
            out: list[str] = []
            for ln in text.split("\n"):
                s = ln.strip()
                if s.startswith(SILENT_PREAMBLE) or not s:
                    continue
                if any(mk in ln for mk in _SILENT_DROP_MARKERS):
                    continue
                if s in SILENT_SECTION_LINES:
                    continue
                if s.endswith(SILENT_TRIGGER_TAIL):
                    s = s[: -len(SILENT_TRIGGER_TAIL)].rstrip()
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
    注册表里——见 heartbeat._resolve_event_template）。幂等。

    除了进内存表，还追加进实例盘历史：实例覆写一改，上一代措辞仍能从历史里
    兜住存量记录（2026-12-11）。
    """
    if not isinstance(template, str) or not template.strip():
        return
    new = False
    with _TEMPLATE_LOCK:
        if template not in _TEMPLATE_TYPE:
            _TEMPLATE_TYPE[template] = type_id
            new = True
            logger.info(
                "signal: runtime template registered%s", f" ({type_id})" if type_id else ""
            )
    if new:
        _remember_template(template, type_id)


def _load_registry_templates() -> None:
    """出厂模板从 event_registry 灌入（import 时 _register_all 已装好注册表）。

    懒 import 对齐 agent.py 的方法内 import 惯例，避免 domain.lifecycle ↔
    domain.memory 模块级 import 环。

    三层来源（2026-12-11 zhp 问"改措辞会不会剥不掉"）：
      出厂注册表现读 → 退役种子 _RETIRED_TEMPLATES → 实例盘历史文件。
    现读打头保证"现行措辞优先命中"；历史里还留着上一代/上上代，重启不会丢。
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
            # 退役模板排在出厂模板之后：现行措辞优先命中，旧记录兜底仍剥得掉
            with _TEMPLATE_LOCK:
                for retired, type_id in _RETIRED_TEMPLATES:
                    _TEMPLATE_TYPE.setdefault(retired, type_id)
        # 历史文件（appended by _remember_template）——再往后排
        for template, type_id in _load_template_history().items():
            with _TEMPLATE_LOCK:
                _TEMPLATE_TYPE.setdefault(template, type_id)
        logger.info("signal: %d event templates loaded from registry",
                    len(_TEMPLATE_TYPE))
        # 把本次见到的全部措辞一次性写进历史（现读的、退役的、历史的都在里面）
        with _TEMPLATE_LOCK:
            known = dict(_TEMPLATE_TYPE)
        _remember_templates(known)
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
    尾部 wrapper 行由 _WRAPPER_MARKERS 行级剔除、模板自己的固定尾字面量
    （短的引号类 trim、长的整句替换成换行）一律剃掉，不限长度。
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
                # 内容字段之后的字面量是模板的固定样板：全都要剃掉，**不限长度**。
                # 短的做尾部 trim（如 awaiting_reply 的引号）；5 字以上的作为整句
                # 固定话，在净文本里替换成换行——包括很长的一句（例如 2026-12-24
                # 深夜 zhp 给 perception_signal 加的那句「如果这句话是和我说的…」，
                # 47 字）。以前 5~20 字之外的一律不管，等于「固定模板不看长度」这条
                # 只对短句成立；他写长尾句时正文就跟着进了记忆。
                # 保险：字面量是模板自己写的固定话，真人几乎不可能逐字撞上。
                s = lit.strip()
                if len(s) >= 5:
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

    三层（zhp 2026-12-11："模板变更之后不会自适应么？"）：
      1. 模板循环——现行注册表措辞 + 实例覆写 + 实例盘历史措辞；
      2. 消息骨架锚点——措辞从没见过的消息信封，按"图标行 + 发言："认；
      3. 结构化锚点——静默块 / 会话中途注入块。
    全都没命中 → (原文, None) 原样返回，永不抛。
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
    # 第三层：措辞没见过（刚改 yaml 还没重启 / 历史文件缺条目）→ 按骨架认
    net = _strip_message_anchor(text)
    if net is not None:
        logger.info("signal: 未登记措辞按消息骨架剥出净文本（建议检查模板历史）")
        return (net, None)
    return (text, None)


# ── 判「这一行是不是事件壳」（2026-12-24 zhp：模板改了代码就得跟着改=风险）──
# 判据只有两种，都不抄句子：
#   ① 以代码拼的固定行开头（domain/wake_envelope.py，生成侧同源）；
#   ② 以某份现役/历史事件模板的字面开头命中（_build_regex 的前缀锚）。
# 用户改模板（改头行、改字段名、加句尾）不需要动这里——模板一变，判据跟着变。
# 反面教材（2026-12-24 实测）：`consolidation_runtime` 与 `scripts/memory_audit`
# 各抄了一张 8 条句子特征表，抄的是「⏰ 你设的闹钟响了」而模板早改成「我设」，
# 这条永久失效；另两条抄的老句子早就不生成，等于三条死规则。
def is_wake_envelope(text: str) -> bool:
    """这一行是不是系统拼出来的事件壳（不是人的话）。永不抛。"""
    if not isinstance(text, str) or not text.strip():
        return False
    s = text.lstrip()
    if s.startswith((WAKE_HEADER, INJECT_HEAD_PREFIX, SILENT_PREAMBLE)):
        return True
    # 注入了「[#N · …]」头的行，先摘掉头再比模板
    bare = _INJECT_HEAD.sub("", s)
    for template in _known_templates():
        entry = _REGEX_CACHE.get(template)
        if entry is None:
            entry = _build_regex(template)
            _REGEX_CACHE[template] = entry
        if entry is False:
            continue
        try:
            if entry[0].match(bare) or entry[0].match(s):
                return True
        except Exception:
            continue
    return False


# ───────────────── 用户净发言提取（订阅钩子共用，2026-12-10 晚）─────────────────

# 线上实测（refiner 今日 69 次 spawned 里 30 次 context=62 字符）：钩子原来只按
# 前缀过滤样板行，抓到的是 scheduler 的会话开场导读
# "（会话开场：以下先是我的稳定背景快照——…）"——两次都命中，去重后只剩它，
# 真实用户发言被挤掉。语音唤醒行（"## ── ↓ 当下事件 ↓ ──"）同样被前缀过滤
# 整条跳过，而它剥壳后才是用户原话。修法：所有 user 行统一过 strip_envelope，
# 双层壳多剥一轮，再按锚点行判净文本是否真有内容；样板/元数据行剥完即空，
# 自然淘汰，不再靠前缀黑名单。
_BOILERPLATE_HINTS = (
    "会话开场",
    "稳定背景快照",
    "调 get_silent_log",
    "▲阴",
)
# 剥壳后仍残留的系统脚手架（routine/timer 事件块没有模板可剥，原样返回）：
# 这些行是系统事件描述（"到了晚间例行时间"），不是用户发言，必须整行淘汰。
# 字样由 domain/wake_envelope.py 派生（2026-12-24 收口，别处不再手抄）；
# 只在下面这一段加「壳以外」的本地标记（状态/整理类系统行）。
_SCAFFOLD_TOKENS = SCAFFOLD_LINE_TOKENS
_SCAFFOLD_PREFIXES = tuple(SCAFFOLD_LINE_PREFIXES) + (
    "✅ 事件", "> 注：", "⚠️", "🧠", "[自动联想",
)
_NET_LINE_MIN = 4  # "说话人：哼" 剥到只剩 3 字噪声不值得进记忆上下文
# 说话人包装："说话人：小满" / "对方（zhp）：你先休息" / "窗口：浩普"——
# 只剥"xxx："前缀拿发言正文；正文为空（纯说话人标记）即丢。
_SPEAKER_PREFIX = re.compile(r"^[^\s：:]{1,12}(（[^）]{1,16}）)?[：:]\s*")
# 静默块的静音标记（哼/嗯/啊/…）没有记忆价值，剥完说话人只剩这些即丢
_NOISE_UTTERANCE = re.compile(r"^[哼嗯啊哦呃额唉哎哈呵嘿哟诶欸噢喔嘞啦嘛吧。，…、！？?!.\s]{0,8}$")


def extract_user_net_lines(
    messages: list[dict[str, Any]], *, limit: int = 2, cap: int = 400,
) -> list[str]:
    """从会话历史倒序提取真实用户净发言（剥壳后的原话）。

    与 build_recall_signals 的 user 路同源同过滤器（strip_envelope），
    但不过 8 字长度闸——钩子拿它是为了让下游模型判断"要不要记/要不要联想"，
    短句（"把这句删掉"）也有判断价值。返回按时间正序（最早在前）。
    永不抛：任何异常回退为空列表（调用方退基线）。
    """
    try:
        out: list[str] = []
        for m in reversed(messages):
            if m.get("role") != "user":
                continue
            raw = str(m.get("content") or "").strip()
            if not raw:
                continue
            net, _etype = strip_envelope(raw)
            if net and _strip_anchored(net) is not None:
                # 双层壳（注入提示套事件模板）：再剥一轮拿净内容
                net = _strip_anchored(net) or net
            lines: list[str] = []
            for ln in (net or "").split("\n"):
                s = ln.strip()
                if not s or any(h in s for h in _BOILERPLATE_HINTS):
                    continue
                if any(tok in s for tok in _SCAFFOLD_TOKENS):
                    continue
                if s.startswith(_SCAFFOLD_PREFIXES):
                    continue
                # 说话人包装 → 只留发言正文（" erklärt：xxx" / "对方（zhp）：xxx"）
                bare = _SPEAKER_PREFIX.sub("", s, count=1) if s.count("：") + s.count(":") else s
                if bare != s:
                    s = bare.strip()
                    if _NOISE_UTTERANCE.match(s):
                        continue  # 纯静音标记（哼/嗯）没有记忆价值
                elif _NOISE_UTTERANCE.match(s):
                    continue
                if len(s) < _NET_LINE_MIN:
                    continue
                lines.append(s)
            txt = "\n".join(lines).strip()
            if len(txt) < _NET_LINE_MIN:
                continue
            # 多轮里重复的同一句（回灌/重放）只留一次
            if any(txt == prev for prev in out):
                continue
            out.append(txt[:cap])
            if len(out) >= limit:
                break
        return list(reversed(out))
    except Exception:
        logger.debug("extract_user_net_lines failed (fallback empty)", exc_info=True)
        return []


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
