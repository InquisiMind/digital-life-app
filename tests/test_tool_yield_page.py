"""执行过程抽屉「三态」的页面逻辑（spec 008 第二步，FR-015；设置页开关另见 test_tool_jobs_console）。

zhp 2026-12-17 判断小满「卡死」的时候，界面上「卡住了」和「在执行」长得一样：步骤行
不管跑没跑完都是同一个对勾图标，只差一个 ✓；转到后台的那一步等它在后台跑完，晚到的
「结束」还会把页面顶部的「正在…」提示行清掉——她那时多半已经在做别的事。

收口（interfaces/web/app-shell/index.html）：
  1. 时间线「调用」行三态：没有返回行 = 执行中（走秒）；返回是「执行中」回执 = 已转后台，
     结局按任务号查 /sessions/{id}/tool-jobs；有真返回 = 照旧 ✓。太久没动静的写
     「没有返回」，不冒充「执行中」。
  2. 实时步骤行按任务号认：后台任务的步骤事件带任务号，落到自己那一行；转后台 / 结束
     由 tool_job 事件报。
  3. 转到后台那一步晚到的「结束」不动界面（顶部提示行不被清）。
  4. 工具起了 / 转后台 / 结束都催时间线重画（节流；后台任务的结局不落新消息，必须强制）。

测试把页面里真实的函数原样抽进 node 回放；假 DOM 只复刻被测代码用到的那点契约。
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
class El{
  constructor(tag,cls){this.tagName=String(tag).toUpperCase();this.children=[];this.dataset={};this.classList={_s:new Set(cls?[cls]:[]),
    add(...a){a.forEach(x=>this._s.add(x));},remove(...a){a.forEach(x=>this._s.delete(x));},contains(x){return this._s.has(x);}};
    this._html="";this._text="";}
  appendChild(c){this.children.push(c);return c;}
  get lastElementChild(){return this.children[this.children.length-1]||null;}
  set innerHTML(v){this._html=v;this.children.length=0;}
  get innerHTML(){return this._html;}
  set textContent(v){this._text=String(v);}
  get textContent(){return this._text;}
  *walk(){yield this;for(const c of this.children)yield* c.walk();}
  querySelectorAll(sel){
    if(sel===".tsteps")return [...this.walk()].filter(e=>e!==this&&e.classList.contains("tsteps"));
    const m=/\.tsteps span\[data-job="(.*)"\]$/.exec(sel);
    if(m)return [...this.walk()].filter(e=>e.tagName==="SPAN"&&e.dataset.job===m[1]);
    TICK_SELECTORS.push(sel);
    return [...this.walk()].filter(e=>e.classList.contains("tclk")&&e.dataset.t0!==undefined);
  }
  querySelector(sel){return this.querySelectorAll(sel)[0]||null;}
}
const turns=new El("div"),drawer=new El("div");
const IDS={turns,drawer};
const $=id=>{if(!(id in IDS))throw new Error("no #"+id);return IDS[id];};
const document={createElement:tag=>new El(tag),querySelectorAll:sel=>turns.querySelectorAll(sel)};
const CSS={escape:s=>String(s).replace(/"/g,'\\"')};
const ACT=[],LOADS=[],TIMERS=[],TICK_SELECTORS=[],FETCHES=[];
let curTurn=null,dumpIdx=[],sessSelId="s1",_restSeen=false,MSGS=[],JOBS=[],FULLN=0;
globalThis.setInterval=()=>0;
globalThis.setTimeout=(fn,ms)=>{TIMERS.push([fn,ms]);return TIMERS.length;};
function setActLine(t,sp){ACT.push([t,!!sp]);}
function setBusyAnim(){}
function loadSessDetail(sid,force){LOADS.push([sid,!!force]);return Promise.resolve();}
async function fetch(url){
  FETCHES.push(url);
  if(url.endsWith("/full")){FULLN++;return {json:async()=>({messages:MSGS})};}
  if(url.endsWith("/tool-jobs"))return {json:async()=>({jobs:JOBS})};
  throw new Error("unexpected url "+url);
}
async function loadDumpIdx(){return [];}
function dumpForTs(){return null;}
function hhmmssms(){return "12:00:00";}
function _mdLite(s){return esc(String(s||""));}
function turnsSnap(){return null;}
function turnsRestore(){}
"""


def _page_code(html: str) -> str:
    """页面里真实的几段：标签映射、步骤行三态、调用行三态、时间线装载、实时事件分支。"""
    label = _between(html, "const TOOL_LABELS=", "/* 步骤三态（spec 008 第二步，FR-015）")
    step = _between(html, "/* 步骤三态（spec 008 第二步，FR-015）", "function turnOut(text){")
    helpers = _between(html, "/* 调用行三态（spec 008 第二步，FR-015）", "async function loadSessDetail(sid,force){")
    loader = _between(html, "async function loadSessDetail(sid,force){", "/* ── 时间线视图状态")
    loader = loader.replace("async function loadSessDetail(sid,force){",
                            "async function realLoadSessDetail(sid,force){", 1)
    events = _between(html, '  case "agent_step":{const tn=', '  case "thinking_delta":')
    return "\n".join([
        label, step, helpers, loader,
        "function onEvent(m){switch(m.type){" + events + "}}",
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
    assert guard < case.index("turnStep(null,tn,"), "晚到的「结束」必须在画步骤之前就拦下"
    assert guard < case.index("setActLine(null,false)"), "拦下之后不能再走到清顶部提示行"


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


# ── 行为：时间线「调用」行三态 ────────────────────────────────────────────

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
  const run=async(msgs,jobs,fresh,force)=>{MSGS=msgs;JOBS=jobs||[];FETCHES.length=0;if(fresh!==false)delete turns.dataset.sig;
    await realLoadSessDetail("s1",!!force);return turns.innerHTML;};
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
  // P9 签名没变不重画（页面要先拉一次才知道变没变，所以数的是重画次数）；强制则重画
  const msgs9=[user(now-5),asst(now,[call("c1","terminal")])];
  const painted=async(msgs,fresh,force)=>{turns.innerHTML="SENTINEL";const h=await run(msgs,[],fresh,force);return h==="SENTINEL"?0:1;};
  await run(msgs9);R.skipped=await painted(msgs9,false,false);   // 期望 0：签名没变
  R.forced=await painted(msgs9,false,true);                     // 期望 1：强制重画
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
    """后台任务的结局不往对话记录里落新消息，按签名感知不到——必须能强制重画。"""
    R = _run(_TIMELINE)
    assert R["skipped"] == 0, "签名没变不该重画"
    assert R["forced"] == 1, "强制重画应重画一次"


# ── 行为：实时事件 ────────────────────────────────────────────────────────

_LIVE = r"""
(async()=>{
  const R={};
  const now=Math.round(Date.now()/1000);
  const live=()=>{turns.innerHTML="";curTurn=turns.appendChild(new El("div","turn"));drawer.classList.add("open");
    curTurn.appendChild(new El("div","tsteps"));ACT.length=0;LOADS.length=0;TIMERS.length=0;
    _bgJobs.clear();_drawerKickT=null;_drawerKickF=false;};
  const lines=()=>curTurn.querySelector(".tsteps").children.map(e=>e.innerHTML);
  const flush=()=>{while(TIMERS.length)TIMERS.shift()[0]();};
  const has=(h,s)=>h.includes(s);

  // L1 实锤时序：起跑 → 转后台（排队）→ 她开始想别的 → 晚到的「结束」→ 后台报结局
  live();
  onEvent({type:"agent_step",phase:"start",name:"terminal",args:"sleep 40",job_id:"tj1"});
  flush();
  R.l1a={n:lines().length,run:has(lines()[0],'"tstate run"')&&has(lines()[0],"执行中")&&has(lines()[0],"sleep 40"),
         act:ACT.slice(-1)[0],kicked:LOADS.slice()};
  onEvent({type:"tool_job",phase:"yield",job_id:"tj1",tool:"terminal",args:"sleep 40",queued:true,started_at:now,ts:now+3});
  flush();
  R.l1b={n:lines().length,bg:has(lines()[0],'"tstate bg"')&&has(lines()[0],"已转后台 · 排队中"),
         clk:has(lines()[0],'data-t0="'+(now+3)*1000+'"'),kicked:LOADS.slice(-1)[0]};
  setActLine("思考中",true);ACT.length=0;
  onEvent({type:"agent_step",phase:"end",name:"terminal",result:"all done",job_id:"tj1"});   // 晚到的结束
  R.l1c={stillBg:has(lines()[0],'"tstate bg"'),noEnd:!has(lines()[0],'class="tstate done"'),actTouched:ACT.length};
  onEvent({type:"tool_job",phase:"end",job_id:"tj1",tool:"terminal",status:"ok",label:"成功",
           summary:"all done",duration_s:40});
  R.l1d={done:has(lines()[0],'class="tstate done"'),okIcon:has(lines()[0],STEP_ICON_OK),summary:has(lines()[0]," · all done"),
         noClock:!has(lines()[0],"tclk"),n:lines().length};
  flush();
  R.l1e={forced:LOADS.filter(l=>l[1]).length};

  // L2 后台跑失败：✗ + 失败的说法
  live();
  onEvent({type:"agent_step",phase:"start",name:"terminal",args:"x",job_id:"tj2"});
  onEvent({type:"tool_job",phase:"yield",job_id:"tj2",tool:"terminal",started_at:now});
  onEvent({type:"tool_job",phase:"end",job_id:"tj2",status:"timeout",label:"超过最长运行时间"});
  R.l2={fail:has(lines()[0],'"tstate fail"')&&has(lines()[0],"超过最长运行时间"),badIcon:has(lines()[0],STEP_ICON_BAD)};

  // L3 不转后台的普通调用：照旧（✓、连续同名聚合），没有状态小标
  live();
  onEvent({type:"agent_step",phase:"start",name:"file_read",args:"a.txt"});
  R.l3a={run:has(lines()[0],"执行中")&&!has(lines()[0],'class="rok')};
  onEvent({type:"agent_step",phase:"end",name:"file_read",result:"ok"});
  onEvent({type:"agent_step",phase:"start",name:"file_read",args:"b.txt"});
  onEvent({type:"agent_step",phase:"end",name:"file_read",result:"ok"});
  R.l3b={n:lines().length,two:has(lines()[0],"file read ×2"),check:has(lines()[0]," ✓"),noChip:!has(lines()[0],"tstate")};

  // L4 让路通知比「起跑」先到：只立一行，起跑到了只补入参
  live();
  onEvent({type:"tool_job",phase:"yield",job_id:"tj9",tool:"terminal",args:"",started_at:now});
  onEvent({type:"agent_step",phase:"start",name:"terminal",args:"sleep 9",job_id:"tj9"});
  R.l4={n:lines().length,bg:has(lines()[0],"已转后台"),args:has(lines()[0],"sleep 9")};

  // L5 同名的前后两次调用：A 转后台、B 正常跑完，B 的结束不碰 A
  live();
  onEvent({type:"agent_step",phase:"start",name:"terminal",args:"a1",job_id:"tjA"});
  onEvent({type:"tool_job",phase:"yield",job_id:"tjA",tool:"terminal",started_at:now});
  onEvent({type:"agent_step",phase:"start",name:"terminal",args:"a2",job_id:"tjB"});
  const mid=lines();
  onEvent({type:"agent_step",phase:"end",name:"terminal",job_id:"tjB"});
  const after=lines();
  R.l5={n:mid.length,aBg:has(mid[0],"已转后台"),bRun:has(mid[1],"执行中"),
        aSame:after[0]===mid[0],bDone:has(after[1]," ✓")&&!has(after[1],"tstate")};

  // L6 催重画：节流成一次、强制被记住；抽屉没开 / 没选会话不催
  live();drawer.classList.add("open");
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
  live();
  const clk=new El("span","tclk"),row=new El("span");clk.dataset.t0=String(Date.now()-5000);row.dataset.t0=String(Date.now()-5000);
  row.innerHTML="terminal 执行中";curTurn.appendChild(clk);curTurn.appendChild(row);
  TICK_SELECTORS.length=0;tickElapsed();
  R.l7={sel:TICK_SELECTORS.slice(),clk:clk.textContent,row:row.innerHTML+row.textContent};
  console.log(JSON.stringify(R));
})();
"""


def test_live_step_follows_a_background_job_without_clearing_the_header():
    R = _run(_LIVE)
    assert R["l1a"] == {"n": 1, "run": True, "act": ["调用 terminal…", True], "kicked": [["s1", False]]}
    assert R["l1b"] == {"n": 1, "bg": True, "clk": True, "kicked": ["s1", True]}
    assert R["l1c"] == {"stillBg": True, "noEnd": True, "actTouched": 0}, "晚到的「结束」动了界面"
    assert R["l1d"] == {"done": True, "okIcon": True, "summary": True, "noClock": True, "n": 1}
    assert R["l1e"] == {"forced": 2}, "后台任务的两条通知（转后台 / 结束）应各催一次强制重画"
    assert R["l2"] == {"fail": True, "badIcon": True}


def test_live_plain_calls_look_as_before():
    R = _run(_LIVE)
    assert R["l3a"] == {"run": True}
    assert R["l3b"] == {"n": 1, "two": True, "check": True, "noChip": True}
    assert R["l4"] == {"n": 1, "bg": True, "args": True}
    assert R["l5"] == {"n": 2, "aBg": True, "bRun": True, "aSame": True, "bDone": True}


def test_timeline_kick_is_debounced_and_remembered():
    R = _run(_LIVE)
    assert R["l6a"] == {"timers": 1, "ms": 150}
    assert R["l6b"] == {"loads": [["s1", True]]}, "先到的普通催不该把后面的强制挤掉"
    assert R["l6c"] == {"closed": 0} and R["l6d"] == {"noSess": 0}
    assert R["l7"] == {"sel": ["#turns .tclk[data-t0]"], "clk": " 05 秒", "row": "terminal 执行中"}
