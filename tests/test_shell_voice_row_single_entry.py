"""壳页面「账本行上屏单入口」护栏（2026-12-11 zhp：走单入口，语音和打字同一个逻辑）。

实锤：16:58:24「豆包豆包，我有一件事情。」在对话框里出现两个气泡。引擎侧只识别
一次、只投一个事件（5765）、账本只有一行（id=10045）、小满只消费一次——重复发生在
页面：实时帧（event_sent）自己画一遍，3 秒一次的历史轮询又按「已见行号」补画漏发
的行。两条路没有先后保证：账本行 16:58:24.821 落库，帧 21ms 后才到（中位 14ms），
中间轮询恰好拉到这一行就先画了，帧到了再画一遍。

收口（interfaces/web/app-shell/index.html）：
  1. 账本 in 行只由投影的 _histMsgEl 画——重开回放、会话中增量、未连会话增量
     三处同一个函数；打字判定与增量投影对齐（库里说话人记「对方」的打字行
     =「我」+文字样式，此前回放成「对方」+语音样式）；
  2. event_sent 实时帧不画，只 histKick() 催投影立刻跑一轮（时效=多一次本机
     请求，实测中位 14→17ms；只靠 3 秒轮询是 ≈1 秒）；
  3. 投影单飞（_histBusy/_histAgain）：两轮拿同一个游标会把同一行画两遍；
  4. 3 秒轮询保留，是断线漏帧的兜底——同一个入口。

契约（本测试守卫）：
  A. 静态：活帧不渲染、单入口函数只有一个调用面、单飞在位、旧两路零件已退役；
  B. 行为：把页面里真实的 tickHist / histKick / _histMsgEl / _vpRowNote /
     event_sent 分支原样抽进 node，按实锤时序回放——谁先到都只画一次。
"""
from __future__ import annotations

import json
import re
import subprocess
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
INDEX = REPO / "interfaces" / "web" / "app-shell" / "index.html"

SPOKEN = "说话人：豆包豆包，我有一件事情。"
FRAME = {
    "type": "event_sent",
    "text": SPOKEN,
    "speaker": "说话人",
    "row_id": 7,
    "aid": 31,
    "quality": "good",
}


def _html() -> str:
    return INDEX.read_text(encoding="utf-8")


def _event_sent_case(html: str) -> str:
    a = html.index('case "event_sent":{')
    b = html.index('case "draft_state"', a)
    return html[a:b]


# ── A. 静态契约 ──────────────────────────────────────────────────────────

def test_live_frame_does_not_render():
    """event_sent 只催投影：分支体内不得再出现任何上屏调用。"""
    case = _event_sent_case(_html())
    assert "histKick();" in case, "活帧必须催投影（histKick）"
    for banned in ("settleDraft(", "renderSilentFlush(", "addUserMsg("):
        assert banned not in case, f"活帧仍在自己渲染：{banned}"


def test_single_renderer_for_ledger_in_rows():
    """账本 in 行只有 _histMsgEl 一个渲染面：带剥前缀的 addUserMsg 只在它里面，
    会话中增量与未连会话增量都调它。"""
    html = _html()
    assert html.count("addUserMsg(stripWhoPrefix(") == 1, "剥前缀上屏应只剩 _histMsgEl 一处"
    assert "_histMsgEl(it);   // in 行（语音/打字）唯一上屏入口" in html, "会话中增量未走 _histMsgEl"
    assert "for(const it of d.items||[])_histMsgEl(it);" in html, "未连会话增量未走 _histMsgEl"


def test_projection_is_single_flight():
    """投影单飞：跑的路上再被催只记一笔，跑完立刻再来；催的入口只有 histKick 一个。"""
    html = _html()
    assert "let _histBusy=false,_histAgain=false;" in html
    tick = re.search(r"^async function tickHist\(\)\{.*?\n\}", html, re.S | re.M)
    assert tick, "缺 tickHist"
    body = tick.group(0)
    assert body.index("_histBusy=true;") < body.index("try{"), "单飞闸必须在发请求之前"
    assert "if(_histBusy){_histAgain=true;return;}" in body
    assert "if(_histAgain){_histAgain=false;tickHist();return;}" in body, "被催过必须立刻再来一轮"
    assert html.count("function histKick()") == 1 and html.count("histKick();") == 3, \
        "histKick 应只有一处定义、三处催（语音实时帧 1 + 打字发送 2）"
    assert "kickProjection" not in html, "打字路的本地催函数应并入 histKick"


def test_two_path_parts_retired():
    """旧两路的零件退役：活帧自画函数、按帧推进的「已见行号」。"""
    html = _html()
    assert "settleDraft" not in html, "活帧自画函数应已删除"
    assert "_wsSeenIn" not in html, "「ws 帧已见行号」应已删除（游标只在投影手里）"


def test_typed_rows_judged_the_same_everywhere():
    html = _html()
    m = re.search(r"^function _histMsgEl\(it\)\{.*?\n\}", html, re.S | re.M)
    assert m, "缺 _histMsgEl"
    assert 'const isTx=!!(it.meta&&it.meta.media==="text")||sp==="用户"||!sp;' in m.group(0), \
        "_histMsgEl 的打字判定未与增量投影对齐（回放会显示成「对方」+语音样式）"


def test_voiceprint_annotate_handoff_and_instance_switch_reset():
    """账本行不带声纹标注的 aid：帧先到则登记、投影画到这一行时挂上；行 id 是各
    实例库自己的序列，切实例必须清登记。"""
    html = _html()
    assert html.count("_vpRowNote(it,") == 3, "应为「定义 1 处 + _histMsgEl 两个 in 分支各调用 1 处」"
    load = re.search(r"^async function loadHistory\(\)\{.*?\n\}", html, re.S | re.M)
    assert load and "_voiceRowEl.clear();_vpAnnot.clear();" in load.group(0), "切实例未清登记"


# ── B. 行为：真实页面函数回放实锤时序 ───────────────────────────────────

# 环境桩：只复刻被测代码用到的上屏/网络契约，不含任何被测逻辑
_STUBS = r"""
'use strict';
const OUT={rows:[],ann:[],fetches:[]};
let selGroup=null,running=true,selId="i1",ws={readyState:1};const TAURI_MODE=false,NATIVE_VOICE=false,WebSocket={OPEN:1};   // NATIVE_VOICE：壳未声明原生语音（tickHist 读它判断 in 行是否只由投影上屏）
const msgsEl={scrollTop:0,scrollHeight:1};
function tickGrp(){}
function esc(s){return String(s==null?"":s);}
function when(){return "12:00";}
function stripWhoPrefix(t,sp){t=String(t||"");if(sp&&t.startsWith(sp+"："))t=t.slice(sp.length+1);else if(t.startsWith("未知说话人："))t=t.slice(6);else if(t.startsWith("说话人："))t=t.slice(4);return t;}
function addUserMsg(text,ts,src,kind){
  const o={text:String(text),ts:ts,kind:kind||"",who:"",dataset:{},classList:{add(){}}};
  o.querySelector=s=>s===".who"?{set innerHTML(v){o.who=v;}}:{set textContent(v){o.text=v;}};
  OUT.rows.push(o);return o;
}
function addAgentMsg(ts){OUT.agent=(OUT.agent||0)+1;return {ts};}
function renderMessageBody(el){el.bodyRendered=true;}
function renderSilentQuote(){}
function renderSilentFlush(sm,speaker,ts){OUT.flush=(OUT.flush||0)+1;const el=addUserMsg("silent:"+(sm.trigger||""),ts,null,speaker?"":"tx");el.querySelector(".who").innerHTML=(speaker||"我")+" · "+when(ts);return el;}
function attachVpAnnotate(el,aid,quality){OUT.ann.push({el,aid,quality});}
function closeReply(){}function pillSay(){}let curTurn=null,_restSeen=false;
function _isMetaText(){return false;}
globalThis.setTimeout=()=>1;globalThis.clearTimeout=()=>{};
const pending=[];   // 未决的投影请求，按发出顺序；测试给出响应
async function fetch(url){
  OUT.fetches.push(url);let give;const items=new Promise(r=>{give=r;});pending.push(give);
  return {json:async()=>({ok:true,items:await items})};
}
const reply=items=>{const give=pending.shift();if(give)give(items);};   // 没有在途请求时忽略（收口前的页面：帧到达不发请求）
const settle=async()=>{for(let i=0;i<60;i++)await Promise.resolve();};
const lastAfter=()=>OUT.fetches[OUT.fetches.length-1].split("after=")[1];
const voiceRow=(id,txt)=>({id,direction:"in",text:txt,sender_name:"说话人",created_at:"2026-12-11T16:58:24.821+08:00",meta:{}});
const outRow=(id,txt)=>({id,direction:"out",text:txt,sender_name:"小满",created_at:"2026-12-11T16:58:26.687+08:00",meta:{}});
function reset(){
  histChAfter=0;_wsLiveAt=Date.now();_histBusy=false;_histAgain=false;
  _voiceRowEl.clear();_vpAnnot.clear();
  OUT.rows.length=0;OUT.ann.length=0;OUT.fetches.length=0;delete OUT.agent;delete OUT.flush;pending.length=0;
}
const R={};
const annOnFirstRow=()=>OUT.ann.length===1&&OUT.ann[0].el===OUT.rows[0]&&OUT.ann[0].aid===31;
"""

_SCENARIOS = r"""
(async()=>{
  // S1 实锤时序：周期轮询的请求先发、响应里已有这一行；实时帧 21ms 后才到
  reset();
  let p=tickHist();reply([voiceRow(7,SPOKEN)]);await p;
  const rowsBeforeFrame=OUT.rows.length;
  await onEventSent(FRAME);
  const fetchesAfterFrame=OUT.fetches.length;reply([]);await settle();
  R.pollFirst={rowsBeforeFrame,rows:OUT.rows.length,ann:OUT.ann.length,annOnRow:annOnFirstRow(),fetchesAfterFrame,after:lastAfter()};

  // S2 常规时序：帧先到（催出的那一轮拉到这一行），之后的周期轮询只推进游标
  reset();
  await onEventSent(FRAME);
  const fetchesOnFrame=OUT.fetches.length;
  reply([voiceRow(7,SPOKEN)]);await settle();
  const rowsAfterFrame=OUT.rows.length;
  p=tickHist();reply([outRow(8,"好，你说。")]);await p;
  const rowsAfterOut=OUT.rows.length;
  p=tickHist();reply([]);await p;
  R.frameFirst={fetchesOnFrame,rowsAfterFrame,rowsAfterOut,rows:OUT.rows.length,ann:OUT.ann.length,annOnRow:annOnFirstRow(),agent:OUT.agent||0,after:lastAfter()};

  // S3 帧撞在途轮询：在途请求是落库前发出的（响应里没有这一行）→ 不并发，跑完立刻再来一轮
  reset();
  p=tickHist();
  await onEventSent(FRAME);
  const fetchesAtKick=OUT.fetches.length;
  reply([]);await p;
  const fetchesAfterRun=OUT.fetches.length;
  reply([voiceRow(7,SPOKEN)]);await settle();
  R.kickDuringFlight={fetchesAtKick,fetchesAfterRun,rows:OUT.rows.length,ann:OUT.ann.length,annOnRow:annOnFirstRow()};

  // S4 断线漏帧：没有实时帧，只剩轮询——行照样上屏，且只上一次
  reset();
  p=tickHist();reply([voiceRow(12,SPOKEN)]);await p;
  p=tickHist();reply([]);await p;
  R.pollOnly={rows:OUT.rows.length};

  // S5 打字行：会话中 / 未连会话 / 重开回放 三处同一个样子
  const typed={id:9,direction:"in",text:"对方：帮我查下天气",sender_name:"对方",created_at:"2026-12-11T17:00:00+08:00",meta:{media:"text"}};
  const look=o=>({kind:o.kind,who:o.who,text:o.text});
  reset();p=tickHist();reply([typed]);await p;const inSession=look(OUT.rows[0]);
  reset();running=false;p=tickHist();reply([typed,outRow(10,"好的。")]);await p;
  const idle=Object.assign(look(OUT.rows[0]),{rows:OUT.rows.length,agent:OUT.agent||0});running=true;
  reset();const replay=look(_histMsgEl(typed));
  R.typed={inSession,idle,replay};

  // S6 静默注入行：折叠原料来自账本 meta.silent
  reset();
  const silent={id:11,direction:"in",text:"说话人：（你刚从静默期返回）",sender_name:"说话人",created_at:"2026-12-11T15:41:22+08:00",
                meta:{silent:{background:[],omitted:false,head:"",recent:[],trigger:"说话人：小满"}}};
  p=tickHist();reply([silent]);await p;
  R.silent={flush:OUT.flush||0,rows:OUT.rows.length,text:OUT.rows[0]&&OUT.rows[0].text,who:OUT.rows[0]&&OUT.rows[0].who};

  console.log(JSON.stringify(R));
})().catch(e=>{console.error(e&&e.stack||e);process.exit(3);});
"""


def _fn(html: str, sig: str) -> str:
    """取页面上以 sig 开头的整个函数（到行首的 } 为止）。"""
    m = re.search(r"^" + re.escape(sig) + r".*?\n\}", html, re.S | re.M)
    assert m, f"页面缺函数：{sig}"
    return m.group(0)


def _decl(html: str, head: str, fallback: str = "") -> str:
    """取以 head 开头的一行声明；没有就用 fallback（兼容收口前的页面，用来验证本测试锁得住）。"""
    m = re.search(r"^" + re.escape(head) + r"[^\n]*$", html, re.M)
    return m.group(0) if m else fallback


def _replay(html: str) -> dict:
    case = _event_sent_case(html)
    body = case[len('case "event_sent":{'):].rstrip()
    assert body.endswith("break;}"), "event_sent 分支应以 break;} 收尾"
    harness = "\n".join([
        _STUBS,
        _decl(html, "let histChAfter=0"),
        _decl(html, "let _histBusy=", "let _histBusy=false,_histAgain=false;"),
        _decl(html, "const _voiceRowEl=", "const _voiceRowEl=new Map(),_vpAnnot=new Map();"),
        _fn(html, "function _vpRowNote(it,el){") if "function _vpRowNote(it,el){" in html
        else "function _vpRowNote(it,el){return el;}",
        _fn(html, "function settleDraft(body,speaker,isUser){") if "function settleDraft(" in html else "",
        _fn(html, "function _histMsgEl(it){"),
        _fn(html, "async function tickHist(){"),
        _fn(html, "function histKick(){") if "function histKick(){" in html else "function histKick(){}",
        _decl(html, "function int0(v){"),
        "async function onEventSent(m){" + body[:-len("break;}")] + "}",
        "const SPOKEN=" + json.dumps(SPOKEN, ensure_ascii=False) + ";",
        "const FRAME=" + json.dumps(FRAME, ensure_ascii=False) + ";",
        _SCENARIOS,
    ])
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "harness.js"
        p.write_text(harness, encoding="utf-8")
        r = subprocess.run(["node", str(p)], capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert r.returncode == 0, "页面函数回放失败：" + r.stderr[:400]
    return json.loads(r.stdout)


def test_poll_wins_the_race_renders_once():
    """16:58:24 实锤：轮询先画、帧后到——只能有一个气泡；声纹标注挂到那一个上。"""
    out = _replay(_html())["pollFirst"]
    assert out["rowsBeforeFrame"] == 1, out
    assert out["rows"] == 1, f"帧后到又画了一遍（双渲染）：{out}"
    assert out["ann"] == 1 and out["annOnRow"], f"声纹标注应恰好挂一次、挂在那一行：{out}"
    assert out["fetchesAfterFrame"] == 2 and out["after"] == "7", f"帧应催一轮，游标已过这一行：{out}"


def test_frame_first_renders_once_and_out_rows_stay_with_ws():
    out = _replay(_html())["frameFirst"]
    assert out["fetchesOnFrame"] == 1, f"帧一到就该发出投影请求：{out}"
    assert out["rowsAfterFrame"] == 1 and out["rowsAfterOut"] == 1 and out["rows"] == 1, out
    assert out["ann"] == 1 and out["annOnRow"], out
    assert out["agent"] == 0, "会话中 out 行由 ws 回复流渲染，投影不应再画一份"
    assert out["after"] == "8", out


def test_kick_during_in_flight_tick_is_serialized():
    out = _replay(_html())["kickDuringFlight"]
    assert out["fetchesAtKick"] == 1, f"在途时被催不得并发第二轮：{out}"
    assert out["fetchesAfterRun"] == 2, "在途那一轮跑完必须立刻再来一轮（不等 3 秒）"
    assert out["rows"] == 1 and out["ann"] == 1 and out["annOnRow"], out


def test_poll_alone_still_renders_missed_rows_once():
    assert _replay(_html())["pollOnly"] == {"rows": 1}


def test_typed_rows_look_the_same_live_idle_and_replay():
    want = {"kind": "tx", "who": "我 · 12:00", "text": "帮我查下天气"}
    out = _replay(_html())["typed"]
    assert out["inSession"] == want and out["replay"] == want, out
    assert out["idle"]["kind"] == want["kind"] and out["idle"]["who"] == want["who"] \
        and out["idle"]["text"] == want["text"], out
    assert out["idle"]["rows"] == 1 and out["idle"]["agent"] == 1, "未连会话时 out 行才由投影上屏"


def test_silent_flush_row_folds_from_ledger_meta():
    out = _replay(_html())["silent"]
    assert out == {"flush": 1, "rows": 1, "text": "silent:说话人：小满", "who": "说话人 · 12:00"}, out
