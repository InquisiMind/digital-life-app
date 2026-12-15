"""壳前端静默唤醒折叠渲染活/历史同构护栏（2026-11-11 zhp"静默背景渲染总是会
渲染全部到消息中，重启应用才渲染为正确的样子"实锤根修）。

根因（双杀）：
  1. 键名不匹配——引擎 event_sent 下行带 ``silent_meta``（snake，
     web_voice._emit_to_instance），前端活路径读 ``m.silentMeta``（camel）→
     恒 undefined → 恒走"整段原文"分支，四分规格的汇总
     （返回头句+[背景]+[当前情况]+触发句）一坨全进消息流；
  2. 双实现漂移——活（dispatchVoiceEvent）与历史投影（_histMsgEl）各自内联
     一份 clean/renderSilentQuote/触发句剥前缀逻辑，改一处漏一处。

根修：提取共享 renderSilentFlush(sm,speaker,ts)，活帧改读 m.silent_meta，
两条路径调用同一函数=同构有保证。

2026-12-11 再进一步（zhp「走单入口」）：壳页面账本行上屏收成单入口——实时帧
（event_sent）不再自己渲染，只催通道投影；活/历史「两处调用同一函数」收成
「只有 _histMsgEl 一处调用」。折叠的原料也随之改读账本行（落账时随 meta_json
存档、投影端点包在 meta.silent 下），不再依赖帧里的 silent_meta。行为护栏见
test_shell_voice_row_single_entry.py。

契约（本测试守卫）：
  1. 内联 JS 语法完好（node --check，同 test_shell_voice_event_instance_guard）；
  2. 引擎落账把 silent_meta 存进 meta_json、投影端点包到 meta.silent 下、
     页面唯一渲染入口 _histMsgEl 读 it.meta.silent（键闭环，全在账本一侧）；
  3. renderSilentFlush 只有一个调用点（_histMsgEl），活帧不再调，且不再各自
     内联 clean 折叠实现；
  4. 行为一致：同一 silent_meta 喂进 renderSilentFlush——气泡只含
     （近期+触发句）剥前缀/时间戳后的文本，引用块吃背景行，
     返回头句/[背景]/（←触发句）等汇总标记一律不进气泡（用 2026-11-11
     15:05:24 实锤存档 meta 作为 fixture）。
"""
from __future__ import annotations

import json
import re
import subprocess
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
INDEX = REPO / "interfaces" / "web" / "app-shell" / "index.html"
ENGINE = REPO / "infrastructure" / "perception" / "web_voice.py"
ROUTES = REPO / "application" / "api" / "voice_ws_routes.py"

# 2026-11-11 15:05:24 关键词唤醒实锤（实例库 state.db conversation_log id=1452
# meta_json 原文——背景空、触发句单条的 flush）
FIXTURE_TRIGGER_ONLY = {
    "background": [],
    "omitted": False,
    "head": "",
    "recent": [],
    "trigger": "未知说话人：喂，小满，你帮我查一下，去，当前的 iPhone 就是最第二新款的，"
               "它那个东西相比于近近一年的价格，是不是真的是最低价？",
}
# 带背景+近期的 flush（ modeled on id=1450：背景多行 [HH:MM]+前缀，近期连着触发句）
FIXTURE_WITH_BG = {
    "background": [
        "[15:04] 未知说话人：他的钱也不是无限的。",
        "[15:04] 未知说话人：那实习还好吧。",
    ],
    "omitted": False,
    "head": "",
    "recent": ["[15:05] 未知说话人：我操，我真的服了。"],
    "trigger": "未知说话人：小满",
}
SUMMARY_MARKERS = ("（你刚从静默期返回", "[背景]", "[当前情况]", "（←触发句）")


def _html() -> str:
    return INDEX.read_text(encoding="utf-8")


def _extract_flush_fn() -> str:
    m = re.search(r"function renderSilentFlush\(.*?\n\}", _html(), re.S)
    assert m, "缺共享折叠函数 renderSilentFlush"
    return m.group(0)


# ── 静态契约 ──────────────────────────────────────────────────────────────

def test_inline_js_syntax_intact():
    html = _html()
    blocks = re.findall(r"<script(?![^>]*src=)[^>]*>(.*?)</script>", html, re.S)
    assert blocks, "app-shell index.html 应含内联脚本"
    bad = []
    with tempfile.TemporaryDirectory() as td:
        for i, b in enumerate(blocks):
            p = Path(td) / f"b{i}.js"
            p.write_text(b, encoding="utf-8")
            r = subprocess.run(["node", "--check", str(p)], capture_output=True, text=True)
            if r.returncode != 0:
                bad.append(f"block#{i}: {r.stderr.strip()[:160]}")
    assert not bad, "内联 JS 语法检查失败：" + "; ".join(bad)


def test_engine_still_downlinks_silent_meta():
    """引擎 event_sent 下行仍带 silent_meta（voice-console 等旧调试页在用）；
    落账同一份进了 meta_json——app-shell 的原料是后者（见下一条）。"""
    src = ENGINE.read_text(encoding="utf-8")
    assert '_down["silent_meta"] = silent_meta' in src, "引擎下行缺 silent_meta 键"
    assert "meta_json=(json.dumps(silent_meta" in src, "落账 meta_json 未随 silent_meta 存档"


def test_projection_wraps_meta_under_silent():
    """channel_history 投影把 silent meta 挂在 meta.silent 下（页面唯一渲染入口的读法）。"""
    src = ROUTES.read_text(encoding="utf-8")
    assert '_meta_out["silent"] = _rest' in src


def test_single_renderer_reads_ledger_meta():
    """单入口：折叠原料只读账本行的 meta.silent（_histMsgEl）；活帧不再消费
    m.silent_meta——帧只催投影，不渲染（2026-12-11 zhp「走单入口」）。"""
    html = _html()
    assert "const sm=it.meta&&it.meta.silent;" in html, "_histMsgEl 未读账本行 meta.silent"
    assert "m.silent_meta" not in html, "活帧不应再消费 silent_meta 自己渲染"


def test_shared_flush_fn_has_single_call_site():
    """renderSilentFlush 的调用点只剩 _histMsgEl 一处（定义 + 1 处调用）；活帧
    （dispatchVoiceEvent event_sent）不再调；不再各自内联 clean 折叠实现。"""
    html = _html()
    calls = html.count("renderSilentFlush(sm,")
    assert calls == 2, f"应为「定义 1 处 + _histMsgEl 调用 1 处」，现 {calls} 处"
    hist = html.find("function _histMsgEl(")
    assert hist > 0 and html.find("renderSilentFlush(sm,", hist) > 0, "_histMsgEl 调用点缺失"
    live = html.find('case "event_sent"')
    live_end = html.find('case "draft_state"', live)
    assert 0 < live < live_end and "renderSilentFlush(" not in html[live:live_end], \
        "活帧仍在自己渲染静默注入（单入口被破坏）"
    # 单实现：内联 clean 折叠助手只剩共享函数里那一份
    inline_clean = re.findall(r"const clean=arr=>\(arr\|\|\[\]\)\.map", html)
    assert len(inline_clean) == 1, f"clean 折叠助手应只存在于 renderSilentFlush 内，现 {len(inline_clean)} 份"


# ── 行为一致（活=历史喂同一函数）──────────────────────────────────────────

_STUBS = r"""
function esc(s){return String(s==null?"":s);}
function when(ts){return "12:00";}
let _quote=null;
function renderSilentQuote(sm,speaker){
  // 与真实 renderSilentQuote 同规的行清洗（剥说话人前缀+[HH:MM] 时间戳）——
  // 该函数本身活/历史共享（有 node --check 兜语法），stub 只复刻其上屏契约
  const paint=(sm.background||[]).map(l=>{
    let t=String(l||"");if(speaker)t=t.split(speaker+"：").join("");
    const mm=t.match(/^\[(\d{2}:\d{2})\]\s*(.*)$/);return mm?mm[2]:t;
  });
  _quote={speaker:speaker,bg:paint,omitted:!!sm.omitted,head:sm.head||""};
}
function addUserMsg(text,ts,src,kind){
  const o={text:text,ts:ts,kind:kind||"",whoInner:""};
  o.querySelector=function(sel){
    const self=o;
    if(sel===".who"){return {set innerHTML(v){self.whoInner=v;}};}
    return {set textContent(v){self.text=v;}};
  };
  return o;
}
"""


def _run_flush(sm: dict, speaker: str, ts) -> dict:
    harness = _STUBS + "\n" + _extract_flush_fn() + """
const sm=JSON.parse(process.argv[2]);
const speaker=process.argv[3];
const tsArg=process.argv[4]==="null"?null:Number(process.argv[4]);
const el=renderSilentFlush(sm,speaker,tsArg);
console.log(JSON.stringify({el:el?{text:el.text,ts:el.ts,kind:el.kind,who:el.whoInner}:null,quote:_quote}));
"""
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "harness.js"
        p.write_text(harness, encoding="utf-8")
        r = subprocess.run(
            ["node", str(p), json.dumps(sm, ensure_ascii=False), speaker,
             "null" if ts is None else str(ts)],
            capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert r.returncode == 0, "renderSilentFlush 运行失败：" + r.stderr[:200]
    return json.loads(r.stdout)


def test_trigger_only_flush_bubble_is_clean():
    """实锤 fixture（id=1452）：只有触发句——气泡=触发句剥前缀，汇总标记零泄漏。"""
    out = _run_flush(FIXTURE_TRIGGER_ONLY, "未知说话人", None)
    el = out["el"]
    assert el is not None, "触发句单条也必须有气泡（重开投影现状即如此）"
    expected = "喂，小满，你帮我查一下，去，当前的 iPhone 就是最第二新款的，" \
               "它那个东西相比于近近一年的价格，是不是真的是最低价？"
    assert el["text"] == expected, "气泡文本应为剥前缀后的触发句原文"
    for marker in SUMMARY_MARKERS:
        assert marker not in el["text"], f"汇总标记泄漏进气泡：{marker}"


def test_bg_flush_folds_background_into_quote_block():
    """带背景 fixture（id=1450 同构）：背景进引用块（剥前缀/时间戳），气泡=近期+触发句。"""
    out = _run_flush(FIXTURE_WITH_BG, "未知说话人", None)
    el = out["el"]
    assert el is not None
    assert el["text"] == "我操，我真的服了。\n小满", "气泡应只含近期+触发句（剥前缀/时间戳）"
    for marker in SUMMARY_MARKERS:
        assert marker not in el["text"]
    assert "未知说话人：" not in el["text"] and "[15:0" not in el["text"]
    q = out["quote"]
    assert q is not None, "有背景必须渲染引用块"
    assert q["bg"] == ["他的钱也不是无限的。", "那实习还好吧。"], "引用块行应为剥前缀/时间戳后的背景"
    assert q["speaker"] == "未知说话人"


def test_history_projection_same_output_with_ts_and_tx_kind():
    """历史投影同参（带库行时间戳）：无说话人→tx 文字样式；输出气泡与活路径同文本。"""
    out_live = _run_flush(FIXTURE_WITH_BG, "未知说话人", None)
    ts = 1794381124000
    out_hist = _run_flush(FIXTURE_WITH_BG, "未知说话人", ts)
    assert out_hist["el"]["text"] == out_live["el"]["text"], "活/历史同函数同参必须同文本"
    assert out_hist["el"]["ts"] == ts
    assert out_hist["el"]["kind"] == "", "有说话人=语音行样式（非 tx）"
    out_notx = _run_flush(FIXTURE_TRIGGER_ONLY, "", ts)
    assert out_notx["el"]["kind"] == "tx", "无说话人→tx 文字样式（历史投影原行为）"
    assert out_notx["el"]["who"].startswith("我 · "), "无说话人 who 行回落「我」"
