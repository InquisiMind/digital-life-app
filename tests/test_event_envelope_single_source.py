"""事件壳的「单一事实源」契约（2026-12-24 zhp 拍板）。

他的要求原话：改提示词的人一般是前端配置、改不了代码；所以对应代码的
逻辑应当直接读事件模板，"它那个解耦逻辑不能够使"（不能是「改模板就得改
代码」）。据此定三条锁：

1. **改模板不用改代码**：走真实编辑路径（`set_user_template_override`，
   就是设置页「保存全局」调的同一个函数）改掉事件模板的头行、字段名、
   加一句尾巴之后，判壳（`is_wake_envelope`）与剥壳（`strip_envelope`）
   都还能认出新措辞。
2. **壳的固定字样只写一次**：`domain/wake_envelope.py` 是唯一定义处；
   生成侧（heartbeat）与读侧（signal / consolidation / renderer /
   memory_audit）全部引用它。任何地方都不许再手抄一张句子特征表——
   2026-12-24 实测老代码抄了 8 条，其中「⏰ 你设的闹钟响了」在模板改成
   「我设」之后永久失效。
3. **旧账仍然剥得掉**：存量历史里的老指令尾（不再生成的那两句）只在
   回放旧记录时截断，不许拿去判「是不是壳」。
"""
from __future__ import annotations

import re
import string
from pathlib import Path
from typing import Any

import pytest

from domain.memory.memory.recall.unified import signal as sig
from domain.wake_envelope import (
    FALLBACK_WAKE_HEAD,
    INJECT_HEAD_TAG,
    LEGACY_DIRECTIVE_MARKERS,
    NOW_LINE_PREFIX,
    SILENT_BG_SECTION,
    SILENT_NOW_SECTION,
    SILENT_PREAMBLE,
    SILENT_TRIGGER_TAIL,
    SPOKEN_TIME_PREFIX,
    WAKE_HEADER,
    WAKE_REASON_HEAD,
    WAKE_TRAILER,
    strip_legacy_directives,
)
from domain.lifecycle.heartbeat import render_event_facts

REPO = Path(__file__).resolve().parents[1]


def _render(template: str, ctx: dict[str, Any]) -> str:
    """SafeFormatter 同款渲染（heartbeat._render_template 的测试副本）。"""
    out: list[str] = []
    for lit, field, _spec, _conv in string.Formatter().parse(template):
        out.append(lit or "")
        if field:
            out.append(str(ctx.get(field, "")))
    return "".join(out)


# ── 1. 改模板不用改代码 ────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("case", "template", "utterance"),
    [
        (
            "头行改字",
            "📨 有人给你发消息了。\n窗口：{chat_id}\n发言：{sender_name}（{sender_id}）：{text}\n"
            "{spoken_delay_block}\n{attachments_block}",
            "帮我订个会议室",
        ),
        (
            "字段改名（内容占位符不叫 transcript）",
            "👁️ 我听到你在说话。\n你说的是：{speech}\n{_merged_texts_block}",
            "帮我把表格排一下序",
        ),
        (
            "尾部加一句固定话",
            "💬 新消息。\n窗口：{chat_id}\n发言：{sender_name}（{sender_id}）：{text}\n"
            "{spoken_delay_block}\n{attachments_block}\n以上是对方原话。",
            "帮我订个会议室",
        ),
        (
            # 2026-12-24 深夜 zhp 真的这么改过（perception_signal 尾部 47 字）：
            # 固定尾句不限长度都要剃掉，否则正文后面跟着模板话进记忆
            "尾部加一句很长的固定话（47 字）",
            "👁️ 语音消息。\n我的听觉信号：{transcript}\n{_merged_texts_block}\n\n"
            "如果这句话是和我说的，我必须先调用send_message方法回应他一下，证明我听到了",
            "帮我把表格排一下序",
        ),
    ],
)
def test_hot_template_edit_needs_no_code_change(
    isolated_project_root: Path, case: str, template: str, utterance: str,
) -> None:
    """前端在设置页改完模板，判壳/剥壳自动跟（不需要动任何 .py）。"""
    from domain.lifecycle import event_registry as ER

    kind = "perception_signal" if ("speech" in template or "transcript" in template) else "message"
    assert ER.set_user_template_override(kind, template) is True

    # 真实渲染路径（每次唤醒都走这里）
    payload = {"text": utterance, "speech": utterance, "transcript": utterance,
               "chat_id": "oc_x", "sender_name": "浩普", "sender_id": "u1",
               "spoken_delay_block": "", "attachments_block": ""}
    rendered = render_event_facts(kind, [{"event_id": 1, "kind": kind, "payload": payload}])
    assert utterance in rendered, f"{case}: 渲染丢了正文"

    # 判壳：认得出它是壳
    assert sig.is_wake_envelope(rendered) is True, f"{case}: 改完模板判不出是壳"
    # 剥壳：正文完整留下
    net, etype = sig.strip_envelope(rendered)
    assert utterance in net, f"{case}: 剥完正文丢了（{net!r}）"
    assert etype == kind, f"{case}: 剥出的类型不对（{etype!r}）"
    # 模板自己的固定话不许留在净文本里（否则它跟着原话进记忆）
    for lit in ("以上是对方原话。", "证明我听到了"):
        assert lit not in net, f"{case}: 固定尾句漏进净文本（{net!r}）"


def test_human_message_is_not_an_envelope() -> None:
    """人话不许被当成壳（判壳靠模板前缀锚定，不是「看着像系统消息」）。"""
    for text in (
        "帮我把明天下午的会改到三点",
        "这个方案我觉得不行，重写",
        "💬 新消息。但这是我手打的一句话，没有窗口行",
    ):
        assert sig.is_wake_envelope(text) is False, f"误判成壳：{text!r}"


def test_code_generated_wrapper_lines_are_envelopes() -> None:
    """代码拼的固定行（不是模板）也认得出是壳——它们的字样在 wake_envelope 里。"""
    row = (
        f"{WAKE_HEADER}\n\n{NOW_LINE_PREFIX}2026-12-24 16:00 Wednesday\n\n"
        f"{WAKE_REASON_HEAD}\n\n💬 新消息。\n窗口：oc_x\n发言：浩普（u1）：在吗\n\n{WAKE_TRAILER}"
    )
    assert sig.is_wake_envelope(row) is True
    # 中途注入头同样是壳
    inject = "[#123 · 新消息到达 - 会话中途注入]\n💬 新消息。\n窗口：oc_x\n发言：浩普：在吗"
    assert sig.is_wake_envelope(inject) is True
    # 静默期汇总块同样是壳
    assert sig.is_wake_envelope("（你刚从静默期返回——以下是你静默期间安静收集的背景。）") is True


# ── 2. 壳的字样只有一个定义处 ──────────────────────────────────────────


# 老代码手抄过、而且**已经失效**的句子：它们不许再作为「判据」出现在代码里。
# 只列真正死掉的——`按优先级排列（仅标题…` 仍由 heartbeat 多事件清单生成，
# `## 记忆体检` 只剩存量历史（memory_audit 扫旧账时仍要认），都不算死规则。
DEAD_HAND_COPIED = (
    "⏰ 你设的闹钟响了",       # 模板早已改成「我设的闹钟响了」
)

# 运行时目录（壳里那份 engine 是构建快照，源头改了下次构建才跟；
# scripts/experiments 是一次性脚本与离线实验，不参与运行时判壳）
_SCAN_ROOTS = ("domain", "infrastructure", "application", "interfaces")


def _code_and_docstring_spans(text: str) -> tuple[list[str], set[int]]:
    """返回 (代码行, docstring 占用的行号集合)。

    注释与 docstring 里写「当初为什么错」是允许的，甚至值得留着；
    要拦的只是**当成判据/常量再用一遍**。
    """
    import ast

    doc_lines: set[int] = set()
    try:
        tree = ast.parse(text)
    except Exception:
        tree = None
    if tree is not None:
        holders = [tree] + [n for n in ast.walk(tree)
                            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
        for node in holders:
            body = getattr(node, "body", None)
            if not body:
                continue
            first = body[0]
            if (isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)
                    and isinstance(first.value.value, str)):
                lo = first.lineno
                hi = getattr(first, "end_lineno", lo) or lo
                doc_lines.update(range(lo, hi + 1))
    lines = []
    for i, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if i in doc_lines:
            continue
        lines.append(re.sub(r"#.*$", "", line))
    return lines, doc_lines


@pytest.mark.parametrize("dead", DEAD_HAND_COPIED)
def test_no_dead_hand_copied_sentences_in_code(dead: str) -> None:
    """失效的手抄句子不许再当判据用（注释/docstring 里讲历史可以）。"""
    hits = []
    for root in _SCAN_ROOTS:
        for p in sorted((REPO / root).rglob("*.py")):
            try:
                text = p.read_text(encoding="utf-8", errors="replace")
            except Exception:
                continue
            lines, _ = _code_and_docstring_spans(text)
            if any(dead in ln for ln in lines):
                hits.append(p.relative_to(REPO).as_posix())
    assert not hits, f"{dead!r} 还当判据抄在 {hits} 里——判壳请用 signal.is_wake_envelope"


# 受这条锁管的字样：壳的每一段固定字（唤醒段头尾/时间行/注入头/静默包裹/兜底句）
WATCHED = (
    WAKE_HEADER, WAKE_TRAILER, WAKE_REASON_HEAD,
    NOW_LINE_PREFIX, SPOKEN_TIME_PREFIX,
    INJECT_HEAD_TAG, SILENT_PREAMBLE, SILENT_TRIGGER_TAIL, FALLBACK_WAKE_HEAD,
)

# 允许自己持有字样的两处：
#   - domain/wake_envelope.py 是唯一事实源本身；
#   - infrastructure/perception/voice/silent.py 是静默期汇总的生成方，
#     而 voice/ 包不许 import domain 层（分层守卫 tests/test_voice_ports.py）。
# 后者的副本由下一条测试逐字比对，不是「各写各的」。
_GENERATOR_OWNED = (
    "domain/wake_envelope.py",
    "infrastructure/perception/voice/silent.py",
)


def test_envelope_constants_are_defined_once() -> None:
    """壳的固定行只在 domain/wake_envelope.py 定义；运行时代码只能引用常量名。

    唯一豁免：`infrastructure/perception/voice/silent.py` 是静默期汇总的**生成方**，
    而 `voice/` 包不许 import domain 层（分层守卫 tests/test_voice_ports.py）——
    所以它自带一份。豁免不是「各写各的」：下一条测试逐字比对这两处。
    """
    literal_defs = []
    for root in _SCAN_ROOTS:
        for p in sorted((REPO / root).rglob("*.py")):
            rel = p.relative_to(REPO).as_posix()
            if rel in _GENERATOR_OWNED:
                continue
            try:
                text = p.read_text(encoding="utf-8", errors="replace")
            except Exception:
                continue
            lines, _ = _code_and_docstring_spans(text)
            for ln in lines:
                for const in WATCHED:
                    if const in ln:
                        literal_defs.append(f"{rel}: {ln.strip()[:70]}")
                        break
    assert not literal_defs, (
        "壳字样被抄进了运行时代码：\n  " + "\n  ".join(literal_defs)
        + "\n请从 domain.wake_envelope 引用常量")


def test_silent_generator_copy_matches_the_reader_side() -> None:
    """静默期汇总的两份字样必须逐字相同（一份在生成方、一份在唯一事实源）。"""
    import importlib

    silent = importlib.import_module("infrastructure.perception.voice.silent")
    pairs = {
        "SILENT_PREAMBLE": SILENT_PREAMBLE,
        "SILENT_BG_SECTION": SILENT_BG_SECTION,
        "SILENT_NOW_SECTION": SILENT_NOW_SECTION,
        "SILENT_TRIGGER_TAIL": SILENT_TRIGGER_TAIL,
    }
    for name, expected in pairs.items():
        actual = getattr(silent, name, None)
        assert actual == expected, (
            f"generator 侧的 {name} 与读侧不一致：{actual!r} != {expected!r}")


def test_scaffold_filter_derives_from_the_same_constants() -> None:
    """「哪些行是系统脚手架」也由同一批常量派生，不再另抄一份句子表。"""
    from domain.wake_envelope import SCAFFOLD_LINE_PREFIXES, SCAFFOLD_LINE_TOKENS

    assert WAKE_REASON_HEAD in SCAFFOLD_LINE_TOKENS
    assert NOW_LINE_PREFIX in SCAFFOLD_LINE_TOKENS
    assert INJECT_HEAD_TAG in SCAFFOLD_LINE_TOKENS
    assert NOW_LINE_PREFIX[:1] in SCAFFOLD_LINE_PREFIXES
    # 段落标题「## ── … ──」整族都算（流水/社交/待办块同款），前缀由 WAKE_HEADER 派生
    assert WAKE_HEADER[:5] in SCAFFOLD_LINE_PREFIXES



# ── 3. 旧账仍剥得掉（历史指令尾只做截断，不参与判壳）────────────────────


def test_legacy_directives_are_kept_for_history_only() -> None:
    """存量历史里的老指令尾还在表里（真机实测 5 + 163 行），但不进判壳依据。"""
    assert "如需回应，必须用" in LEGACY_DIRECTIVE_MARKERS
    assert "如果上文中出现 `[图片" in LEGACY_DIRECTIVE_MARKERS
    # 只截断、不判壳
    raw = "人类消息原文\n如需回应，必须用 send_message 工具。\n── /当下事件 ──"
    assert strip_legacy_directives(raw) == "人类消息原文"
    # 一句普通的、只是碰巧带老句子的话不会被判成壳
    assert sig.is_wake_envelope("如需回应，必须用 send_message 吗？我想确认下") is False


def test_tool_result_envelope_and_json_both_filtered() -> None:
    """后台工具结局：壳按模板认、长 JSON 按开头认，两道都还在。"""
    from domain.memory.memory.summaries.consolidation_runtime import _is_noise_content

    # 真实渲染（跟唤醒注入同一份模板），不是手打的近似文本
    rendered = render_event_facts("tool_result", [{
        "event_id": 1, "kind": "tool_result",
        "payload": {"started_at": "2026-12-24 16:00", "arguments": "command: ls",
                    "result_block": "a\nb"},
    }])
    assert _is_noise_content(rendered) is True
    assert _is_noise_content('{"output": "..."}') is True
    assert _is_noise_content('[{"a": 1}]') is True      # 合法 JSON 数组（`[{...}]` 本来就不是 JSON）
    assert _is_noise_content("结论：这三个方案里第二个最稳，理由有两条。") is False


@pytest.fixture()
def isolated_project_root(tmp_path, monkeypatch) -> Path:
    """项目根指向 tmp：模板覆写（config/event_templates_override.yaml）落在那里。

    `set_user_template_override` 除了落盘还会**就地热应用**到进程内的注册表
    （`_registry._definitions`）——那是全局可变状态，不还原就会漏给后面的测试
    （实测：改完 perception_signal 的字段名后，别的测试渲染只剩空壳）。
    """
    import infrastructure.config as config_module

    monkeypatch.setattr(config_module, "get_project_root", lambda: tmp_path)
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    # 出厂模板要能被读到（不改它，只读）
    src = REPO / "config" / "event_types.yaml"
    (tmp_path / "config" / "event_types.yaml").write_text(
        src.read_text(encoding="utf-8"), encoding="utf-8")
    import domain.lifecycle.event_registry as ER

    monkeypatch.setattr(ER, "_override_layer", None)
    definitions = ER._registry._definitions
    snapshot = dict(definitions)
    # 模板注册表与「已加载」标志都要还原：本测试首次触发加载时项目根指向 tmp，
    # 若把标志留在 True，后面的测试就再也不会从真注册表装了（实测：strip_envelope
    # 之后一律返回 (原文, None)）。
    loaded_before = sig._TEMPLATES_LOADED
    templates = dict(sig._TEMPLATE_TYPE)
    yield tmp_path
    definitions.clear()
    definitions.update(snapshot)
    sig._TEMPLATES_LOADED = loaded_before
    with sig._TEMPLATE_LOCK:
        sig._TEMPLATE_TYPE.clear()
        sig._TEMPLATE_TYPE.update(templates)
    sig._REGEX_CACHE.clear()
