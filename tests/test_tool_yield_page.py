"""执行过程抽屉的页面逻辑（spec 008 第二步，FR-015 的三态；2026-12-24 时间线重做成一套画法）。

zhp 2026-12-17 判断小满「卡死」的时候，界面上「卡住了」和「在执行」长得一样；2026-12-24 又说
「执行过程的渲染有的时候会跳…有的时候会乱序」→「只要保证详细的执行过程能体现出来、实时更新、
我滑到上面的时候不需要跳到最下面」。隔离引擎里重放一遍量到：原来是两条画路在抢同一块地方——
实时帧往末尾追加轻量块，每 2 秒又把整段 innerHTML 推倒按库里那份重画，实时块一被抹掉，
后面的实时更新就写进了不在页面上的孤儿块；没钉住会话时永远跟着最新的一场。

收口（interfaces/web/app-shell/index.html）：
  1. 调用行三态不变：没有返回行 = 执行中（走秒）；返回是「执行中」回执 = 已转后台，结局按任务号
     查 /sessions/{id}/tool-jobs；有真返回 = 照旧 ✓。太久没动静的写「没有返回」，不冒充「执行中」。
  2. 库里那份是唯一的画家（sessBlocks / sessBlockHtml）；块带稳定的键，tlMount 没变的不碰、
     变了的只换这一块（点开的行跟着键留着）。
  3. 实时帧只喂「在飞尾巴」（tlLive*）：听到半句 / 正在想 / 正在回，样式同落库后；库里一有了
     对应的行就撤掉。
  4. 滚动一条规矩：在底部 = 跟随；往上翻了 = 原地不动 + 亮「新内容」，来了新的一场会话也不切走。
  5. 转到后台那一步晚到的「结束」不动界面（顶部提示行不被清）；工具起了 / 收尾 / 转后台 / 结束
     都催时间线对上库里那一行（节流；后台任务的结局不落新消息，必须强制）。

测试把页面里真实的函数原样抽进 node 回放；假 DOM 只复刻被测代码用到的那点契约
（键控挂载要摸的那几样：孩子清单、按键找块、块内步骤行 / 可展开的章、位置与高度）。
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SHELL = REPO / "interfaces" / "web" / "app-shell"
INDEX = SHELL / "index.html"
SETTINGS = SHELL / "settings.html"


def _html() -> str:
    return INDEX.read_text(encoding="utf-8")


def _between(html: str, start: str, end: str) -> str:
    a = html.index(start)
    return html[a:html.index(end, a)]


# ── 环境桩：只复刻被测代码用到的 DOM / 网络契约，不含任何被测逻辑 ──────────
_STUBS = r"""
'use strict';
const esc=(s)=>String(s).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
class ClassList{
  constructor(list){this._s=new Set(list||[]);}
  add(...a){a.forEach(x=>this._s.add(x));}remove(...a){a.forEach(x=>this._s.delete(x));}
  contains(x){return this._s.has(x);}toggle(x){this._s.has(x)?this._s.delete(x):this._s.add(x);}
}
class El{
  constructor(tag,cls){this.tagName=String(tag).toUpperCase();this.children=[];this.dataset={};this.parentElement=null;
    this.classList=new ClassList(cls?String(cls).split(/\s+/).filter(Boolean):[]);this.hidden=false;this.style={};
    this.scrollTop=0;this.scrollHeight=0;this.clientHeight=0;this._html="";this._text="";}
  get className(){return [...this.classList._s].join(" ");}
  set className(v){this.classList=new ClassList(String(v).split(/\s+/).filter(Boolean));}
  appendChild(c){return this.insertBefore(c,null);}
  insertBefore(c,ref){if(c.parentElement===this){const k=this.children.indexOf(c);if(k>=0)this.children.splice(k,1);}   // 真 DOM 里是挪，不是复制
    const i=ref?this.children.indexOf(ref):-1;c.parentElement=this;
    if(i<0)this.children.push(c);else this.children.splice(i,0,c);return c;}
  remove(){const p=this.parentElement;if(p){const i=p.children.indexOf(this);if(i>=0)p.children.splice(i,1);}this.parentElement=null;}
  addEventListener(){}
  replaceChildren(...cs){this.children.length=0;cs.forEach(c=>this.appendChild(c));}
  get lastElementChild(){return this.children[this.children.length-1]||null;}
  /* 位置 = 按孩子在清单里的次序累加高度（章 40、轮 100、别的 20）再减去滚动位置——够挂载逻辑找锚块用 */
  get offsetHeight(){return this._html.includes('class="trn"')?100:this._html.includes('class="trc')?40:20;}
  getBoundingClientRect(){
    if(this===turns)return {top:0,height:this.clientHeight};
    let top=this.parentElement===turns?-turns.scrollTop:0;
    for(const c of this.parentElement?this.parentElement.children:[]){if(c===this)break;top+=c.offsetHeight;}
    return {top,height:this.offsetHeight};}
  /* innerHTML：记下原文，并解析出挂载逻辑会摸到的两样——步骤行（带标签）、可展开的章 */
  set innerHTML(v){this._html=String(v);this.children.length=0;
    for(const m of this._html.matchAll(/<div class="step ([^"]*)"[^>]*>\s*<div class="k">([^<]*)<\/div>/g)){
      const s=new El("div","step "+m[1]),k=new El("div","k");k.textContent=m[2];s.appendChild(k);s.parentElement=this;this.children.push(s);}
    for(const m of this._html.matchAll(/<div class="(trc[^"]*)"/g)){const c=new El("div",m[1]);c.parentElement=this;this.children.push(c);}}
  get innerHTML(){return this._html;}
  set textContent(v){this._text=String(v);}get textContent(){return this._text;}
  *walk(){yield this;for(const c of this.children)yield* c.walk();}
  querySelectorAll(sel){
    if(sel==="#turns .tclk[data-t0]"){TICK_SELECTORS.push(sel);return [...this.walk()].filter(e=>e.classList.contains("tclk")&&e.dataset.t0!==undefined);}
    const m=/^\.([\w-]+)(?:\.([\w-]+))?$/.exec(sel);   // ".step" / ".step.exp" / ".trc" / ".k"
    if(m)return [...this.walk()].filter(e=>e!==this&&e.classList.contains(m[1])&&(!m[2]||e.classList.contains(m[2])));
    throw new Error("fake DOM 不认识的选择器 "+sel);}
  querySelector(sel){return this.querySelectorAll(sel)[0]||null;}
}
const turns=new El("div"),drawer=new El("div"),pill=new El("button"),stListen=new El("div"),stLText2=new El("div");
stListen.appendChild(new El("span","st"));
const IDS={turns,drawer,turnsNew:pill,stListen,stLText2};
const $=id=>{if(!(id in IDS))throw new Error("no #"+id);return IDS[id];};
const document={createElement:tag=>new El(tag),querySelectorAll:sel=>turns.querySelectorAll(sel),body:new El("body")};
const ACT=[],LOADS=[],TIMERS=[],TICK_SELECTORS=[],FETCHES=[],RAF=[];
let sessSelId="s1",sessList=[],sessPinned=false,sessStick="",calBlockById={},_restSeen=false,dumpIdx=[];
let _evTypes=[{kind:"wake_signal",label:"注入"}];
let _postStop=false,replyFullSet=false,_mdSrc=null,curReply=null,_pendingSegSeq=-1;
const _voiceRowEl=new Map(),_vpAnnot=new Map();
let MSGS=[],JOBS=[],SESS=[],FULLN=0,RENDERS=0;
globalThis.setInterval=()=>0;
globalThis.setTimeout=(fn,ms)=>{TIMERS.push([fn,ms]);return TIMERS.length;};
globalThis.requestAnimationFrame=fn=>{RAF.push(fn);return RAF.length;};
const flushFrames=()=>{while(RAF.length)RAF.shift()();};   // tlPaint 合帧后排进来的重画，跑完
function setActLine(t,sp){ACT.push([t,!!sp]);}
function setBusyAnim(){}
function renderLivePill(){}function veKick(){}function closeReply(){}function histKick(){}function pillSay(){}
function replySetText(){}function replyAddDeltaMd(){}function replyAddDelta(){}
function attachVpAnnotate(){}function int0(v){return v|0;}
function renderSessList(){RENDERS++;}
function sessStickRow(sid){return {id:sid};}
function loadSessDetail(sid,force){LOADS.push([sid,!!force]);return Promise.resolve();}   // 抽屉节流催的那一个；真函数在下面另起名
async function fetch(url){
  FETCHES.push(url);
  if(url.endsWith("/full")){FULLN++;return {json:async()=>({messages:MSGS})};}
  if(url.endsWith("/tool-jobs"))return {json:async()=>({jobs:JOBS})};
  if(url.startsWith("/api/employee/sessions?"))return {json:async()=>({sessions:SESS})};
  throw new Error("unexpected url "+url);}
async function loadDumpIdx(){return [];}
function dumpForTs(){return null;}
function hhmmssms(){return "12:00:00";}
function _mdLite(s){return esc(String(s||""));}
"""


def _page_code(html: str) -> str:
    """页面里真实的几段：调用行三态、时间线一整段（组装 / 在飞尾巴 / 键控挂载 / 装载）、会话清单跟随规矩、
    后台任务通知与催重画、计时、实时事件分支。"""
    states = _between(html, "/* 调用行三态（spec 008 第二步，FR-015）", "/* ══ 执行过程时间线")
    timeline = _between(html, "/* ══ 执行过程时间线", "async function pollDetail(){")
    timeline = timeline.replace("async function loadSessDetail(sid,force){",
                                "async function realLoadSessDetail(sid,force){", 1)
    chips = _between(html, "async function loadSessChips(){", "/* 跳转用的伪清单行")
    chips = chips.replace("async function loadSessChips(){", "async function realLoadSessChips(){", 1)
    kick = _between(html, "const _bgJobs=new Set();", "/* 前端异常上报")
    hide = _between(html, "function hideDrawer(){", "/* 步骤三态（spec 008 第二步，FR-015）的样子归时间线")
    tick = _between(html, "function fmtElapsed(ms){", "setInterval(tickElapsed,1000);")
    head = _between(html, '  case "partial":{', '  case "draft_state":{')
    tail = _between(html, '  case "agent_reply":', '  case "enroll_progress":{')
    return "\n".join([
        states, timeline, chips, kick, tick, "let detailTimer=null;function drawerDiag(){}", hide,
        "function onVoice(m){switch(m.type){" + head + tail + "}}",
    ])


def _run(code: str) -> dict:
    script = _STUBS + "\n" + _page_code(_html()) + "\n" + code + "\n"
    # encoding 必须显式：Windows 缺省 charmap 编不了脚本里的中文（云端 CI 5 条红）
    r = subprocess.run(["node", "-"], input=script, capture_output=True, text=True,
                       encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr[:2000]
    return json.loads(r.stdout.strip().splitlines()[-1])


# ── 静态契约 ──────────────────────────────────────────────────────────────

def test_live_branches_are_wired_once():
    html = _html()
    assert html.count('case "tool_job":stepJobNote(m);drawerKick(true);break;') == 1, "后台任务通知应只有一个入口"
    case = _between(html, '  case "agent_step":{const tn=', '  case "tool_job":')
    guard = case.index("if(!running&&m.job_id&&_bgJobs.has(String(m.job_id)))break;")
    assert guard < case.index("if(!running)drawerKick();"), "晚到的「结束」必须在催时间线之前就拦下"
    assert guard < case.index("setActLine(null,false)"), "拦下之后不能再走到清顶部提示行"


def test_one_painter_replaced_the_two():
    """两条画路并成一条：实时帧不再自己画（只喂在飞尾巴），旧零件和只给它们用的样式撤干净。"""
    html = _html()
    for dead in ("drawerLive(", "drawerAdd(", "curTurn?", "curTurn.querySelector(", "turnInput(", "turnStep(", "renderStepLine(",
                 "stepByJob(", "turnOut(", "turnThinking(", "turnThinkingEnd(", "turnsSnap(", "turnsRestore(", "TOOL_LABELS",
                 "STEP_ICON_", "toolLabel(", "t.innerHTML=h2", ".tsteps", 'className="turn"', 'class="tq"', "rbadge"):
        assert dead not in html, f"旧画路的零件还在：{dead}"
    for once in ("function sessBlocks(msgs){", "function sessBlockHtml(b,chipHtml,foldStep,jobs,nowMs){",
                 "function tlMount(t,items,sid){", "function tlRender(){", "function tlPaint(){",
                 'if(m.text)tlLiveInput(m.text,"语音",true);', "    tlLiveInputDone(body);",
                 'case "thinking_delta":_restSeen=false;tlLiveThink(m.text);',
                 'case "thinking_end":tlLiveThinkEnd(m.text);setActLine(null,false);break;',
                 "tlLiveOut(m.text);setActLine(", "tlLiveOutSet(m.text);", ".trc.tl-live{", ".trn.tl-live{"):
        assert html.count(once) == 1, f"应当正好一处：{once}"


def test_typed_sends_feed_the_tail_and_take_it_back_on_failure():
    """打字发送：尾巴先出「输入」一章（两处发送路径各一）；没发出去的四种情形都撤掉；发出去的标「已发出」。"""
    html = _html()
    send = _between(html, "function sendText(){", '$("sendBtn").addEventListener("click",sendText);')
    assert send.count('tlLiveInput(text||"（附件）","文字");') == 2, "两条发送路径都要先出「输入」一章"
    assert send.count("tlLiveDrop()") == 4 and send.count("tlLiveInputDone()") == 2, "没发出去撤掉 ×4、发出去了标已发出 ×2"
    group = _between(send, 'fetch("/api/app/groups/', "return;\n  }")
    assert "tlLive" not in group, "群聊消息不进这一场的执行过程"


def test_step_clock_only_touches_the_clock():
    """计时刷新只选计时小字：步骤行自己也带起跑时刻，选宽了会把整行冲掉。"""
    html = _html()
    tick = _between(html, "function tickElapsed(){", "setInterval(tickElapsed,1000);")
    assert 'querySelectorAll("#turns .tclk[data-t0]")' in tick
    assert 'querySelectorAll("#turns [data-t0]")' not in tick


def test_state_chips_have_styles():
    html = _html()
    for cls in (".tstate.run{", ".tstate.bg{", ".tstate.done{", ".tstate.fail{", ".hl .rok.bad{"):
        assert html.count(cls) == 1, f"缺样式 {cls}"


def test_rows_with_a_state_chip_stay_on_one_line():
    """带状态标的调用行：工具名 + 状态占一行，入参摘要放不下就省略。760 宽实测，不这么定的话
    摘要被挤到第二行（行高 32→44，还拖一条孤尾巴）；不带状态标的行照旧。"""
    html = _html()
    assert html.count(".st-tool .hl:has(.tstate) .prev{") == 1
    head = _between(html, ".st-tool .hl:has(.tstate) .prev{", "\n")
    for rule in ("flex:1", "min-width:0", "overflow:hidden", "text-overflow:ellipsis", "white-space:nowrap"):
        assert rule in head, f"摘要没有让位/省略：缺 {rule}"


def test_settings_page_has_the_switch():
    page = SETTINGS.read_text(encoding="utf-8")
    assert page.count('id="tySw"') == 1, "开关应只有一处"
    assert 'JSON.stringify({"response_policy.tool_yield":on})' in page, "开关没写配置中心的键"
    general = _between(page, '<div class="syspage" data-sp="general">', "<!-- /syspage general -->")
    assert 'id="tySw"' in general, "开关应放在「通用」页"


# ── 行为：时间线「调用」行三态（库里那份的组装，逐字没动）────────────────

_TIMELINE = r"""
(async()=>{
  const R={};
  const now=Math.round(Date.now()/1000);
  const user=ts=>({role:"user",content:"帮我看一下日志",ts,tool_calls:""});
  const asst=(ts,calls)=>({role:"assistant",content:"",reasoning:"",ts,
    tool_calls:JSON.stringify(calls.map(c=>({id:c.id,function:{name:c.name,arguments:c.args||JSON.stringify({cmd:"sleep 40"})}})))});
  const tool=(id,name,content,ts)=>({role:"tool",content,ts,tool_call_id:id,tool_name:name,tool_calls:""});
  const call=(id,name,args)=>({id,name,args});
  const RECEIPT=JSON.stringify({status:"running",job_id:"tj1",note:"这个工具比较慢，已转到后台继续执行",queued:false});
  const has=(h,s)=>h.includes(s);
  drawer.classList.add("open");
  const run=async(msgs,jobs,fresh,force)=>{MSGS=msgs;JOBS=jobs||[];FETCHES.length=0;if(fresh!==false)delete turns.dataset.sig;
    await realLoadSessDetail("s1",!!force);return tlDB.items.map(i=>i.html).join("");};
  const jobsFetches=()=>FETCHES.filter(u=>u.endsWith("/tool-jobs")).length;

  // P1 起跑后还没有返回：执行中，走秒
  const p1=await run([user(now-5),asst(now,[call("c1","terminal")])]);
  R.p1={run:has(p1,'<b class="tn">terminal</b><i class="tstate run" title="正在执行">执行中<span class="tclk" data-t0="'+now*1000+'"></span></i>'),
        noCheck:!has(p1,'<i class="rok">'),body:has(p1,"（还没有返回）"),jobsFetch:jobsFetches()};
  // P2 同一轮两个调用都没返回：前一个在执行，后一个等前一步
  const p2=await run([user(now-5),asst(now,[call("c1","terminal"),call("c2","file_read")])]);
  R.p2={first:has(p2,'>执行中<span class="tclk"'),second:has(p2,'>等前一步<span class="tclk"')};
  // P3 转到后台、还在跑（标上的秒数从转后台那一刻起算——回执行的落账时刻，不是工具起跑）
  const p3=await run([user(now-5),asst(now,[call("c1","terminal")]),tool("c1","terminal",RECEIPT,now+2)],
                     [{job_id:"tj1",status:"running",status_label:"执行中"}]);
  R.p3={chip:has(p3,'>已转后台<span class="tclk" data-t0="'+(now+2)*1000+'"></span></i>'),
        notStart:!has(p3,'data-t0="'+now*1000+'"'),waiting:has(p3,"还在后台跑，结局回来后显示在这里"),raw:has(p3,esc(RECEIPT)),fetch:jobsFetches()};
  // P4 转到后台、跑完了
  const p4=await run([user(now-5),asst(now,[call("c1","terminal")]),tool("c1","terminal",RECEIPT,now+2)],
                     [{job_id:"tj1",status:"ok",status_label:"成功",duration_s:40,queue_wait_s:3,
                       result:"done: 12 lines",truncated:true,result_file:"/tmp/out.txt"}]);
  R.p4={mark:has(p4,'<i class="rok">✓</i>'),chip:has(p4,'<i class="tstate done"'),done:has(p4,">已结束</i>"),
        result:has(p4,"done: 12 lines"),time:has(p4,"后台用时 40 秒，其中排队 3 秒"),
        trunc:has(p4,"完整内容在文件：/tmp/out.txt"),noClock:!has(p4,"tclk")};
  // P5 转到后台、被打断
  const p5=await run([user(now-5),asst(now,[call("c1","terminal")]),tool("c1","terminal",RECEIPT,now+2)],
                     [{job_id:"tj1",status:"interrupted",status_label:"被重启打断，没有结果",result:""}]);
  R.p5={mark:has(p5,'<i class="rok bad">✗</i>'),chip:has(p5,'<i class="tstate fail" title="在后台跑完了（被重启打断，没有结果）'),
        label:has(p5,">被重启打断，没有结果</i>"),none:has(p5,"（没有结果）")};
  // P6 有真返回：照旧，不查后台任务
  const p6=await run([user(now-5),asst(now,[call("c1","terminal")]),tool("c1","terminal",'{"output":"ok","exit_code":0}',now+2)]);
  R.p6={mark:has(p6,'<i class="rok">✓</i>'),
        result:has(p6,"返回结果</i><pre>{&quot;output&quot;:&quot;ok&quot;,&quot;exit_code&quot;:0}</pre>"),
        noChip:!has(p6,"tstate"),jobsFetch:jobsFetches()};
  // P7 太久没动静：不冒充「执行中」
  const old=now-7200;
  const p7a=await run([user(old),asst(old,[call("c1","terminal")])]);
  const p7b=await run([user(old),asst(old,[call("c1","terminal")]),tool("c1","terminal",RECEIPT,old+2)],
                      [{job_id:"tj1",status:"running"}]);
  R.p7={stale:has(p7a,'<i class="tstate">没有返回</i>')&&!has(p7a,"tclk")&&!has(p7a,"执行中"),
        bgStale:has(p7b,"已转后台</i>")&&has(p7b,"没有等到结局")&&!has(p7b,"tclk")};
  // P8 发言类调用转到了后台：不再走「发言」卡（那张卡不显示状态），按通用调用行显示
  const p8=await run([user(now-5),asst(now,[call("c1","send_message",JSON.stringify({text:"你好",chat_id:"u1"}))]),
                      tool("c1","send_message",RECEIPT,now+2)],[{job_id:"tj1",status:"running"}]);
  R.p8={tool:has(p8,'class="step st-tool fold"'),bg:has(p8,">已转后台"),notSay:!has(p8,'class="step st-say')};
  // P9 签名没变不重组（页面要先拉一次才知道变没变，所以数的是重组次数）；强制则重组
  const msgs9=[user(now-5),asst(now,[call("c1","terminal")])];
  await run(msgs9);
  const painted=async(msgs,fresh,force)=>{tlDB={sid:"s1",items:[{key:"x",html:"SENTINEL"}]};
    await run(msgs,[],fresh,force);return tlDB.items.length===1&&tlDB.items[0].html==="SENTINEL"?0:1;};
  R.skipped=await painted(msgs9,false,false);   // 期望 0：签名没变
  R.forced=await painted(msgs9,false,true);     // 期望 1：强制重组
  console.log(JSON.stringify(R));
})();
"""


def test_timeline_rows_show_three_states():
    R = _run(_TIMELINE)
    assert R["p1"] == {"run": True, "noCheck": True, "body": True, "jobsFetch": 0}
    assert R["p2"] == {"first": True, "second": True}
    assert R["p3"] == {"chip": True, "notStart": True, "waiting": True, "raw": True, "fetch": 1}
    assert R["p4"] == {"mark": True, "chip": True, "done": True, "result": True, "time": True,
                       "trunc": True, "noClock": True}
    assert R["p5"] == {"mark": True, "chip": True, "label": True, "none": True}
    assert R["p6"] == {"mark": True, "result": True, "noChip": True, "jobsFetch": 0}
    assert R["p7"] == {"stale": True, "bgStale": True}
    assert R["p8"] == {"tool": True, "bg": True, "notSay": True}


def test_timeline_reload_can_be_forced():
    """后台任务的结局不往对话记录里落新消息，按签名感知不到——必须能强制重组。"""
    R = _run(_TIMELINE)
    assert R["skipped"] == 0, "签名没变不该重组"
    assert R["forced"] == 1, "强制重组应重组一次"


# ── 行为：实时事件 ────────────────────────────────────────────────────────

_LIVE = r"""
(async()=>{
  const R={};
  const now=Math.round(Date.now()/1000);
  const live=()=>{ACT.length=0;LOADS.length=0;TIMERS.length=0;tlLive.length=0;_bgJobs.clear();_drawerKickT=null;_drawerKickF=false;
    drawer.classList.add("open");sessSelId="s1";sessList=[{id:"s1"}];};
  const flush=()=>{while(TIMERS.length)TIMERS.shift()[0]();};
  const has=(h,s)=>h.includes(s);

  // L1 实锤时序：起跑 → 转后台（排队）→ 她开始想别的 → 晚到的「结束」→ 后台报结局
  live();
  onVoice({type:"agent_step",phase:"start",name:"terminal",args:"sleep 40",job_id:"tj1"});
  flush();
  R.l1a={act:ACT.slice(-1)[0],kicked:LOADS.slice()};
  onVoice({type:"tool_job",phase:"yield",job_id:"tj1",tool:"terminal",args:"sleep 40",queued:true,started_at:now,ts:now+3});
  flush();
  R.l1b={jobs:[..._bgJobs],kicked:LOADS.slice(-1)[0]};
  setActLine("思考中",true);ACT.length=0;
  onVoice({type:"agent_step",phase:"end",name:"terminal",result:"all done",job_id:"tj1"});   // 晚到的结束
  R.l1c={actTouched:ACT.length,loads:LOADS.length};   // 期望还是 2：晚到的「结束」不该再多催一次
  onVoice({type:"tool_job",phase:"end",job_id:"tj1",tool:"terminal",status:"ok",label:"成功",
           summary:"all done",duration_s:40});
  flush();
  R.l1d={forced:LOADS.filter(l=>l[1]).length};

  // L3 不转后台的普通调用：起了催一次（顶部提示行照旧），收尾再催一次、清提示行
  live();
  onVoice({type:"agent_step",phase:"start",name:"file_read",args:"a.txt"});flush();
  R.l3a={act:ACT.slice(-1)[0],loads:LOADS.length};
  onVoice({type:"agent_step",phase:"end",name:"file_read",result:"ok"});flush();
  R.l3b={loads:LOADS.length,act:ACT.slice(-1)[0]};

  // L8 实时帧只喂尾巴：半句 → 投出（定稿、标已发出）→ 想的增量 + 收尾全文 → 回的增量 + 配音同步 + 全文
  live();
  onVoice({type:"partial",text:"把周报"});onVoice({type:"partial",text:"把周报核对一下"});
  onVoice({type:"event_sent",text:"浩普：把周报核对一下",speaker:"浩普"});
  onVoice({type:"thinking_delta",text:"先想"});onVoice({type:"thinking_end",text:"先想一想再回"});
  onVoice({type:"reply_delta",text:"回你"});onVoice({type:"tts_segment",text:"回你",seq:0});
  onVoice({type:"agent_reply",text:"回你啦"});
  R.l8={n:tlLive.length,sent:tlLive[0].sent,text:tlLive[0].text,streaming:tlLive[0].streaming,
        think:tlLive[1].text,done:tlLive[1].done,out:tlLive[2].text,queued:RAF.length};
  flushFrames();
  R.l9={keys:turns.children.map(c=>c.dataset.key.split(":").slice(0,2).join(":")),kinds:tlLive.map(i=>i.kind)};

  // L6 催重画：节流成一次、强制被记住；抽屉没开 / 没选会话不催
  live();
  drawerKick();drawerKick(true);drawerKick();
  R.l6a={timers:TIMERS.length,ms:TIMERS[0]&&TIMERS[0][1]};
  flush();
  R.l6b={loads:LOADS.slice()};
  drawer.classList.remove("open");drawerKick(true);
  R.l6c={closed:TIMERS.length};
  drawer.classList.add("open");sessSelId="";drawerKick(true);
  R.l6d={noSess:TIMERS.length};
  sessSelId="s1";

  // L7 计时刷新只动计时小字
  const clk=new El("span","tclk"),row=new El("span");clk.dataset.t0=String(Date.now()-5000);row.dataset.t0=String(Date.now()-5000);
  row.innerHTML="terminal 执行中";turns.appendChild(clk);turns.appendChild(row);
  TICK_SELECTORS.length=0;tickElapsed();
  R.l7={sel:TICK_SELECTORS.slice(),clk:clk.textContent,row:row.innerHTML+row.textContent};
  console.log(JSON.stringify(R));
})();
"""


def test_live_step_follows_a_background_job_without_clearing_the_header():
    R = _run(_LIVE)
    assert R["l1a"] == {"act": ["调用 terminal…", True], "kicked": [["s1", False]]}
    assert R["l1b"] == {"jobs": ["tj1"], "kicked": ["s1", True]}
    assert R["l1c"] == {"actTouched": 0, "loads": 2}, "晚到的「结束」动了界面（提示行被清 / 多催了一次）"
    assert R["l1d"] == {"forced": 2}, "后台任务的两条通知（转后台 / 结束）应各催一次强制重画"


def test_live_plain_calls_kick_the_timeline():
    R = _run(_LIVE)
    assert R["l3a"] == {"act": ["调用 file_read…", True], "loads": 1}
    assert R["l3b"] == {"loads": 2, "act": [None, False]}


def test_live_frames_feed_the_tail_and_paint_once_per_frame():
    R = _run(_LIVE)
    assert R["l8"] == {"n": 3, "sent": True, "text": "把周报核对一下", "streaming": False,
                       "think": "先想一想再回", "done": True, "out": "回你啦", "queued": 1}
    assert R["l9"] == {"keys": ["head", "live:input", "live:think", "live:out"], "kinds": ["input", "think", "out"]}


def test_timeline_kick_is_debounced_and_remembered():
    R = _run(_LIVE)
    assert R["l6a"] == {"timers": 1, "ms": 150}
    assert R["l6b"] == {"loads": [["s1", True]]}, "先到的普通催不该把后面的强制挤掉"
    assert R["l6c"] == {"closed": 0} and R["l6d"] == {"noSess": 0}
    assert R["l7"] == {"sel": ["#turns .tclk[data-t0]"], "clk": " 05 秒", "row": "terminal 执行中"}


# ── 行为：在飞尾巴 ────────────────────────────────────────────────────────

_TAIL = r"""
(async()=>{
  const R={};
  sessSelId="s1";sessList=[{id:"s1"},{id:"s0"}];drawer.classList.add("open");tlLive.length=0;
  const has=(h,s)=>h.includes(s);
  // T1 半句：同一句的后续 partial 往同一项里写；挂着最新那场；标「转写中」
  tlLiveInput("把周报","语音",true);tlLiveInput("把周报核对","语音",true);
  const h1=tlLiveHtml(tlLive[0]);
  R.t1={n:tlLive.length,text:tlLive[0].text,streaming:tlLive[0].streaming,sid:tlLive[0].sid,
        html:has(h1,"转写中")&&!has(h1,"已发出")&&has(h1,'class="trc evc tl-live"')};
  // T2 语音句投出：那一项落定稿、标「已发出」；不带半句的下一句单起一项，不并进上一句
  tlLiveInputDone("把周报核对一下");
  const h2=tlLiveHtml(tlLive[0]);
  tlLiveInputDone("还有一件事");
  R.t2={n:tlLive.length,first:tlLive[0].text,sent:tlLive[0].sent,second:tlLive[1].text,
        html:has(h2,">已发出</i>")&&!has(h2,"转写中")&&has(h2,"wt-mid")};
  // T3 打字发的：连发两条各算一项，发出去了各标各的；没发出去的那条撤掉
  tlLive.length=0;
  tlLiveInput("第一件事","文字");tlLiveInput("第二件事","文字");
  const n3=tlLive.length;
  tlLiveInputDone();tlLiveInputDone();
  const s3=tlLive.map(i=>i.sent).join();
  tlLiveInput("发不出去的","文字");tlLiveDrop();
  R.t3={n3,s3,n:tlLive.length,text:tlLive.map(i=>i.text).join("|")};
  // T4 撤的条件（纯规则）：过期 / 库里有了对应的行 / 库里已经有了这段内容
  const keep=(it,blocks,now)=>tlLiveKeep(it,blocks,now);
  const unsent={kind:"input",since:100,at:100,sent:false},sent={kind:"input",since:100,at:100,sent:true};
  const think={kind:"think",since:200,at:200,text:"甲乙丙丁戊己庚辛壬癸子丑寅卯",done:true};
  R.t4={
    unsent44:keep(unsent,null,144000),unsent46:!keep(unsent,null,146000),          // 转写中的半句 45 秒没下文就不等了
    unsentLanded:!keep(unsent,[{k:"event",ts:101}],101000),                          // 话落库了（不管发没发出去）
    sentWait:keep(sent,[],600000),sentOld:keep(sent,[{k:"event",ts:99}],200000),   // 已发出的等库里那一章：时刻更早的章不算
    sentLanded:!keep(sent,[{k:"event",ts:101}],200000),                            // 这一章的时刻在它诞生之后 = 落库了
    thinkByTs:!keep(think,[{k:"turn",ts:200,think:"别的"}],201000),                 // 这一轮的时刻在它诞生之后 = 落库了
    thinkByTxt:!keep(think,[{k:"turn",ts:199,think:"甲乙丙丁戊己庚辛壬癸子丑寅卯，接着往下想"}],201000),   // 行比增量先落库：按内容认
    thinkOld:keep(think,[{k:"turn",ts:199,think:"早先想过别的"}],201000),          // 早先的轮不含这段 = 还没落库
    outFresh:keep({kind:"out",since:300,at:300},[],307000),outDone:!keep({kind:"out",since:300,at:300},[],309000),   // 增量停了 8 秒 = 说完了
    ttl:!keep({kind:"think",since:0,at:600.1},null,601000)};
  // T5 话落库：尾巴撤掉，原位（末尾）换成落库的那一章
  tlLive.length=0;turns.children.length=0;delete turns.dataset.viewSid;delete turns.dataset.sig;pill.hidden=false;
  tlLiveInput("帮我看看日志","文字");tlLiveInputDone();
  const t0=Math.round(Date.now()/1000)+1;
  turns.scrollHeight=800;turns.clientHeight=300;
  flushFrames();
  const before=turns.children.map(c=>c.dataset.key);
  MSGS=[{role:"user",content:"唤醒原因\n帮我看看日志",ts:t0,tool_calls:""}];JOBS=[];
  await realLoadSessDetail("s1",false);
  R.t5={before:before.map(k=>k.split(":")[0]+(k.startsWith("live")?":input":"")),after:turns.children.map(c=>c.dataset.key),
        live:tlLive.length,pillHidden:pill.hidden,scroll:turns.scrollTop};
  // T6 早先的轮不含这段：想的尾巴留着
  tlLive.length=0;tlLiveThink("先想想这件事再决定");tlLiveThinkEnd("先想想这件事再决定怎么办");
  MSGS=[{role:"assistant",content:"旧的回复",reasoning:"早先想过别的",ts:Math.round(Date.now()/1000)-60,tool_calls:"[]"}];
  await realLoadSessDetail("s1",true);
  R.t6={live:tlLive.map(i=>i.kind+":"+i.text)};
  // T7 库里有了含这段话的那一轮（时刻更早也认）：撤
  MSGS=[{role:"assistant",content:"旧的回复",reasoning:"先想想这件事再决定怎么办，分两步走",ts:Math.round(Date.now()/1000)-60,tool_calls:"[]"}];
  await realLoadSessDetail("s1",true);
  R.t7={live:tlLive.length};
  // T8 别的场的在飞内容不在这一场里显示
  tlLive.length=0;tlLive.push({kind:"out",sid:"s0",since:Date.now()/1000,at:Date.now()/1000,text:"别的那场的话"});
  flushFrames();
  const inS1=turns.children.map(c=>c.dataset.key).join("|");
  sessSelId="s0";tlPaint();flushFrames();   // 切到另一场看（真实的切换会走装载，装载完重画）
  R.t8={inS1,inS0:turns.children.map(c=>c.dataset.key).join("|")};
  sessSelId="s1";
  // T9 实锤顺序（语音回复）：带全文的那一行比增量先落库 → 之后到的增量不另起一行在飞的（否则同一句话并排两行）
  tlLive.length=0;RAF.length=0;
  const said="OUTMARK 周报口径核对完了，有两处要改：一是统计的时间窗。";
  MSGS=[{role:"assistant",content:"",ts:Math.round(Date.now()/1000)-3,tool_calls:JSON.stringify([{id:"c9",type:"function",
         function:{name:"send_message",arguments:JSON.stringify({text:said,chat_id:"u1"})}}])}];JOBS=[];
  await realLoadSessDetail("s1",true);
  tlLiveOut("OUTMARK 周报口径核对完了，有两处要改");flushFrames();
  R.t9={live:tlLive.length,rows:turns.children.map(c=>c.dataset.key).join("|"),said:has(tlDB.items.map(i=>i.html).join(""),"周报口径核对完了")};
  console.log(JSON.stringify(R));
})();
"""


def test_live_tail_state_and_rules():
    R = _run(_TAIL)
    assert R["t1"] == {"n": 1, "text": "把周报核对", "streaming": True, "sid": "s1", "html": True}
    assert R["t2"] == {"n": 2, "first": "把周报核对一下", "sent": True, "second": "还有一件事", "html": True}
    assert R["t3"] == {"n3": 2, "s3": "true,true", "n": 2, "text": "第一件事|第二件事"}
    assert R["t4"] == {"unsent44": True, "unsent46": True, "unsentLanded": True, "sentWait": True, "sentOld": True, "sentLanded": True,
                       "thinkByTs": True, "thinkByTxt": True, "thinkOld": True, "outFresh": True, "outDone": True, "ttl": True}


def test_live_tail_yields_to_the_ledger():
    R = _run(_TAIL)
    assert R["t5"]["before"] == ["head", "live:input"] and R["t5"]["live"] == 0, R["t5"]
    assert R["t5"]["after"][0] == "head" and R["t5"]["after"][1].startswith("event:") and len(R["t5"]["after"]) == 2, R["t5"]
    assert R["t5"]["pillHidden"] is True and R["t5"]["scroll"] == 800, "换到这一场的头一回：定位到最新、不亮提示"
    assert R["t6"] == {"live": ["think:先想想这件事再决定怎么办"]}, "早先的轮不该把想的尾巴撤掉"
    assert R["t7"] == {"live": 0}, "库里已经有了这段思考，尾巴该撤"
    assert "live:out" not in R["t8"]["inS1"] and "live:out" in R["t8"]["inS0"], R["t8"]
    t9 = R["t9"]   # 只剩库里那一行发言，没有并排在飞的一行
    assert t9["live"] == 0 and t9["said"] is True and t9["rows"].startswith("head|turn:") and t9["rows"].count("|") == 1, t9


# ── 行为：键控挂载 + 滚动规矩 ─────────────────────────────────────────────

_MOUNT = r"""
(async()=>{
  const R={};
  sessSelId="s1";sessList=[{id:"s1"}];tlLive.length=0;drawer.classList.add("open");
  const t=turns;
  const reset=()=>{t.children.length=0;delete t.dataset.viewSid;t.scrollTop=500;t.scrollHeight=1000;t.clientHeight=500;pill.hidden=true;};
  const A='<div class="trn"><div class="step st-tool fold" onclick="x"><div class="k">调用</div><div class="x"></div></div></div>';
  const B='<div class="trc evc"><div class="trc-h">章一</div></div>';
  const A2=A+'<div class="trn-ts">12:00:01</div>',B2=B.replace("章一","章二");
  // M1 没变的块一个不碰
  reset();tlMount(t,[{key:"a",html:A},{key:"b",html:B}],"s1");
  const a=t.children[0],b=t.children[1];let setB=0;
  Object.defineProperty(b,"innerHTML",{get(){return b._html;},set(v){setB++;b._html=v;},configurable:true});
  tlMount(t,[{key:"a",html:A},{key:"b",html:B}],"s1");
  R.m1={same:a===t.children[0]&&b===t.children[1],rewritten:setB,n:t.children.length,view:t.dataset.viewSid};
  // M2 变了的只换这一块：点开的步骤跟着键留着、展开的章留着；没变的照旧不碰
  a.children[0].classList.add("exp");b.children[0].classList.add("open");
  tlMount(t,[{key:"a",html:A2},{key:"b",html:B}],"s1");
  R.m2={kept:a===t.children[0]&&b===t.children[1],html:a.innerHTML===A2,exp:a.children[0].classList.contains("exp"),
        open:b.children[0].classList.contains("open"),rewritten:setB};
  tlMount(t,[{key:"a",html:A2},{key:"b",html:B2}],"s1");
  R.m2b={rewritten:setB,open:b.children[0].classList.contains("open"),notExp:!b.children[0].classList.contains("exp")};
  // M3 键不在清单里 = 该走的；顺序按清单摆（中间插一块、先后换过来）
  reset();tlMount(t,[{key:"a",html:A},{key:"b",html:B},{key:"c",html:A}],"s1");
  tlMount(t,[{key:"c",html:A},{key:"x",html:B},{key:"a",html:A}],"s1");
  R.m3={keys:t.children.map(e=>e.dataset.key).join("|")};
  // M4 首次 / 换会话 → 到底、不亮提示
  reset();pill.hidden=false;tlMount(t,[{key:"a",html:A}],"s1");
  R.m4={scroll:t.scrollTop,pill:pill.hidden};
  // M5 在底部 = 跟随最新（新内容垫高后贴到底），不亮提示
  t.scrollHeight=1400;pill.hidden=false;
  tlMount(t,[{key:"a",html:A},{key:"b",html:B}],"s1");
  R.m5={scroll:t.scrollTop,pill:pill.hidden};
  // M6 往上翻了 → 原地不动：上面插了一块（或行长高了），正在看的锚块回到原位、亮「新内容」
  reset();t.clientHeight=100;t.scrollHeight=240;          // 视口 100 高；a、b、c 一共 240 高，离顶 60
  tlMount(t,[{key:"a",html:A},{key:"b",html:B},{key:"c",html:A}],"s1");
  t.scrollTop=60;const seen=t.children[0].getBoundingClientRect().top;   // 第一个露出的是 a
  tlMount(t,[{key:"x",html:B},{key:"a",html:A},{key:"b",html:B},{key:"c",html:A}],"s1");
  R.m6={before:seen,after:t.children[1].getBoundingClientRect().top,scroll:t.scrollTop,pill:pill.hidden,keys:t.children.map(e=>e.dataset.key).join("|")};
  // M7 新内容接在下面（视线外）：视线不动、亮提示；跟着只是块内容变了（没有新增）→ 不亮提示、视线照旧
  t.scrollHeight=400;pill.hidden=true;
  tlMount(t,[{key:"x",html:B},{key:"a",html:A},{key:"b",html:B},{key:"c",html:A},{key:"y",html:B}],"s1");
  const hold=t.children[1].getBoundingClientRect().top,shown=!pill.hidden;
  pill.hidden=true;
  tlMount(t,[{key:"x",html:B},{key:"a",html:A},{key:"b",html:B2},{key:"c",html:A},{key:"y",html:B}],"s1");
  R.m7={shown,pill:pill.hidden,still:hold===t.children[1].getBoundingClientRect().top,scroll:t.scrollTop};
  // M8 关抽屉：块一并清掉——下次打开是干净视图（点开的行不跟着键留到下次）
  sessPinned=true;sessSelId="s1";sessStick="x";calBlockById={k:1};pill.hidden=false;t.dataset.viewSid="s1";
  hideDrawer();
  R.m8={children:t.children.length,items:tlDB.items.length,pill:pill.hidden,view:t.dataset.viewSid===undefined,sig:t.dataset.sig===undefined,
        pin:sessPinned,sel:sessSelId,stick:sessStick,cal:Object.keys(calBlockById).length,open:drawer.classList.contains("open")};
  console.log(JSON.stringify(R));
})();
"""


def test_keyed_mount_touches_only_what_changed():
    R = _run(_MOUNT)
    assert R["m1"] == {"same": True, "rewritten": 0, "n": 2, "view": "s1"}
    assert R["m2"] == {"kept": True, "html": True, "exp": True, "open": True, "rewritten": 0}
    assert R["m2b"] == {"rewritten": 1, "open": True, "notExp": True}, "换过的块：章还开着、没点开的不跟着开"
    assert R["m3"] == {"keys": "c|x|a"}


def test_scroll_follows_at_bottom_and_holds_when_reading():
    R = _run(_MOUNT)
    assert R["m4"] == {"scroll": 1000, "pill": True}
    assert R["m5"] == {"scroll": 1400, "pill": True}
    assert R["m6"] == {"before": -60, "after": -60, "scroll": 100, "pill": False, "keys": "x|a|b|c"}, R["m6"]
    assert R["m7"] == {"shown": True, "pill": True, "still": True, "scroll": 100}, "没有新增就不该亮提示；视线照旧不动"
    assert R["m8"] == {"children": 0, "items": 0, "pill": True, "view": True, "sig": True,
                       "pin": False, "sel": "", "stick": "", "cal": 0, "open": False}, "关抽屉要清干净：块、选中、钉住、提示都复位"


# ── 行为：会话清单的跟随规矩 ─────────────────────────────────────────────

_CHIPS = r"""
(async()=>{
  const R={};
  sessList=[];sessSelId="";sessPinned=false;sessStick="";drawer.classList.remove("open");
  SESS=[{id:"A"},{id:"B"}];await realLoadSessChips();
  R.c1={sel:sessSelId,pin:sessPinned};                       // 头一回拉到清单：跟最新那场
  // C2 贴在底部：来了新的一场 → 跟过去；在飞的东西挪到新的一场
  drawer.classList.add("open");turns.scrollHeight=1000;turns.scrollTop=500;turns.clientHeight=500;
  SESS=[{id:"N"},{id:"A"},{id:"B"}];tlLive.length=0;tlLive.push({kind:"out",sid:"A"});
  await realLoadSessChips();
  R.c2={sel:sessSelId,pin:sessPinned,live:tlLive[0].sid};
  // C3 往上翻着看 A：来了新的一场 → 不切走，按钉住处理；在飞的东西照样挪到新的一场
  sessSelId="A";sessPinned=false;turns.scrollTop=100;       // 离底 400px
  SESS=[{id:"N2"},{id:"N"},{id:"A"},{id:"B"}];tlLive.length=0;tlLive.push({kind:"out",sid:"N"});
  await realLoadSessChips();
  R.c3={sel:sessSelId,pin:sessPinned,live:tlLive[0].sid};
  // C4 钉住的那场掉出清单 → 回落跟随最新
  SESS=[{id:"N2"},{id:"N"}];await realLoadSessChips();
  R.c4={sel:sessSelId,pin:sessPinned};
  // C5 抽屉没开着（没人在看）→ 照常跟最新
  sessSelId="A";sessPinned=false;drawer.classList.remove("open");turns.scrollTop=100;
  SESS=[{id:"N3"},{id:"N2"},{id:"A"}];await realLoadSessChips();
  R.c5={sel:sessSelId,pin:sessPinned};
  console.log(JSON.stringify(R));
})();
"""


def test_session_list_holds_when_the_viewer_is_reading():
    """zhp 2026-12-24：滑到上面的时候不要跳走——来了新的一场会话不切走，只给最新那场标「新」。"""
    html = _html()
    assert "const fresh=s.id===sessList[0].id&&s.id!==sessSelId;" in html, "最新那场不是正在看的这场 = 标「新」"
    R = _run(_CHIPS)
    assert R["c1"] == {"sel": "A", "pin": False}
    assert R["c2"] == {"sel": "N", "pin": False, "live": "N"}
    assert R["c3"] == {"sel": "A", "pin": True, "live": "N2"}, "翻着看的时候被新的一场切走了"
    assert R["c4"] == {"sel": "N2", "pin": False}
    assert R["c5"] == {"sel": "N3", "pin": False}
