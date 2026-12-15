"""壳页面「页面版本自检」护栏（2026-12-12：线上页面更新了，开着的窗口自己发现）。

实锤：双画修复（单入口）12-11 17:30:21 落到线上，zhp 的窗口最后一次加载是 17:27:02——
在修复之前；之后没有任何一次页面加载（引擎重启只让 ws 重连，不重载页面）。窗口跑的
一直是没有修复的旧页面，第二天测了一晚上以为「修复没生效」。

收口（interfaces/web/app-shell/index.html）：每 60 秒 HEAD /app 取 Last-Modified，和本窗口
加载时的那份（document.lastModified）比。不一样=线上换了新页面——
  · 不在语音会话里、手上也没东西 → 自己重载；
  · 其余一律只提示（右下角一条，点了才重载）。

契约（本测试守卫）：
  A. 静态：版本口径=本窗口加载时的那份；自动重载只有一道闸、闸后只有一处；闸认得
     语音会话/弹窗/设置页/配置面板/输入框/半句话/附件；
  B. 行为：把页面里真实的 pgVerCheck / _pgHandsFree / _pgReloadLoop 和提示条的两个
     点击处理原样抽进 node 回放——会话里永不自重载、手上没东西才自重载、不成环。
"""
from __future__ import annotations

import json
import re
import subprocess
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
INDEX = REPO / "interfaces" / "web" / "app-shell" / "index.html"


def _html() -> str:
    return INDEX.read_text(encoding="utf-8")


def _fn(html: str, sig: str) -> str:
    """取页面上以 sig 开头的整个函数（到行首的 } 为止）。"""
    m = re.search(r"^" + re.escape(sig) + r".*?\n\}", html, re.S | re.M)
    assert m, f"页面缺函数：{sig}"
    return m.group(0)


# ── A. 静态契约 ──────────────────────────────────────────────────────────

def test_version_is_the_document_actually_loaded():
    """比的是「本窗口加载时的那份」（document.lastModified），不是「加载后第一次
    读到的值」——加载与首次自检之间恰好换版的话，后者会把旧页面当成最新。"""
    check = _fn(_html(), "async function pgVerCheck(){")
    assert 'fetch("/app",{method:"HEAD"' in check, "版本自检应是一次 HEAD（不重拉 440KB 页面）"
    assert "Date.parse(document.lastModified" in check
    assert "Date.parse(lm)===mine" in check          # 不等（含线上回滚）都算有更新


def test_auto_reload_has_one_gate_and_one_site():
    """全页只有两处 location.reload()：闸后的自重载、提示条点击。闸=手上没东西且不在重载环里。"""
    html = _html()
    assert html.count("location.reload()") == 2, "多出的重载入口必须过闸"
    check = _fn(html, "async function pgVerCheck(){")
    gate = check.index("if(_pgHandsFree()&&!_pgReloadLoop()){")
    assert check.count("location.reload()") == 1 and check.index("location.reload()") > gate
    assert 'if(_pgDismissed)return;' in check[:gate], "用户收起过提示：不得再自动重载"
    pill = html[html.index('$("pageUpdBar").addEventListener("click"'):]
    assert pill.startswith('$("pageUpdBar").addEventListener("click",()=>location.reload());')


def test_hands_free_refuses_session_panels_and_unsaved_input():
    body = _fn(_html(), "function _pgHandsFree(){")
    for must in ("wantSession||running", ".dlcMask", "#sysOverlay:not([hidden])", "#cfgDrawer.open", "#wizard.on",
                 "#groupWiz.on", "#drawer.open", "#welcome:not([hidden])",
                 "/^(INPUT|TEXTAREA|SELECT)$/", '$("textIn")', "_attFiles.length", ">=60000"):
        assert must in body, f"空闲判据缺一项：{must}"


# ── B. 行为回放 ──────────────────────────────────────────────────────────

_STUBS = r"""
const OUT={reload:0,shown:0,text:"",store:{}};
let wantSession=false,running=false,_attFiles=[];
const HANDLERS={};
const pageUpdBar={classList:{_s:new Set(),add(c){this._s.add(c);OUT.shown++;OUT.text=document.puTxt;},
                             remove(c){this._s.delete(c);}},addEventListener(ev,fn){HANDLERS.bar=fn;}};
const puClose={addEventListener(ev,fn){HANDLERS.close=fn;}};
const document={lastModified:"Fri, 11 Dec 2026 09:30:22 GMT",activeElement:null,composer:"",puTxt:"",
  hit:null,querySelector(sel){return this.hit&&this.hit(sel)?{}:null;},addEventListener(){}};
function $(id){
  if(id==="pageUpdBar")return pageUpdBar;
  if(id==="puClose")return puClose;
  if(id==="puTxt")return {set textContent(v){document.puTxt=v;}};
  if(id==="textIn")return {value:document.composer||""};
  return {addEventListener(){}};
}
let HEAD={ok:true,lm:"Fri, 11 Dec 2026 09:30:22 GMT"};
async function fetch(){return {ok:!!HEAD.ok,headers:{get(k){return k==="last-modified"?HEAD.lm:null;}}};}
const sessionStorage={getItem(k){return OUT.store[k]||null;},setItem(k,v){OUT.store[k]=v;}};
const location={reload(){OUT.reload++;}};
"""

_SCENARIOS = r"""
(async()=>{
  const R={};
  const NEW="Fri, 12 Dec 2026 01:40:00 GMT";
  const reset=()=>{wantSession=false;running=false;_attFiles=[];document.hit=null;document.composer="";
    document.activeElement=null;document.puTxt="";OUT.store={};OUT.reload=0;OUT.shown=0;OUT.text="";
    pageUpdBar.classList._s.clear();_pgStale=false;_pgDismissed=false;_pgLastAct=Date.now()-120000;
    HEAD={ok:true,lm:"Fri, 11 Dec 2026 09:30:22 GMT"};};
  reset();await pgVerCheck();
  R.same={reload:OUT.reload,shown:OUT.shown};                                     // 线上还是这一版
  reset();HEAD.lm=NEW;await pgVerCheck();
  R.handsFree={reload:OUT.reload,shown:OUT.shown,marked:!!OUT.store.dlPgReload};  // 没在会话、手上没东西
  await pgVerCheck();
  R.loopGuard={reload:OUT.reload,shown:OUT.shown};                                // 刚自重载过、线上仍不是这一版
  reset();wantSession=true;HEAD.lm=NEW;await pgVerCheck();
  R.inSession={reload:OUT.reload,shown:OUT.shown,text:OUT.text};                  // 语音会话里
  wantSession=false;await pgVerCheck();
  R.afterSession={reload:OUT.reload};                                             // 会话结束、空闲满 1 分钟
  const busy={composer:()=>{document.composer="打了一半";},
    settings:()=>{document.hit=s=>s.includes("sysOverlay");},
    confirm:()=>{document.hit=s=>s.includes("dlcMask");},
    config:()=>{document.hit=s=>s.includes("cfgDrawer");},
    welcome:()=>{document.hit=s=>s.includes("#welcome");},
    wizard:()=>{document.hit=s=>s.includes("#wizard.on");},
    execDrawer:()=>{document.hit=s=>s.includes("#drawer.open");},
    focused:()=>{document.activeElement={tagName:"TEXTAREA"};},
    attachment:()=>{_attFiles=[{}];},
    justTouched:()=>{_pgLastAct=Date.now()-10000;},
    reconnecting:()=>{wantSession=true;}};
  R.busy={};
  for(const [k,setup] of Object.entries(busy)){reset();HEAD.lm=NEW;setup();await pgVerCheck();
    R.busy[k]={reload:OUT.reload,shown:OUT.shown};}
  reset();wantSession=true;HEAD.lm=NEW;await pgVerCheck();
  HANDLERS.close({stopPropagation(){}});
  wantSession=false;await pgVerCheck();
  R.dismissed={reload:OUT.reload,shown:OUT.shown,barShown:pageUpdBar.classList._s.has("show")};
  HANDLERS.bar();
  R.pillClick=OUT.reload;
  reset();HEAD.ok=false;await pgVerCheck();
  R.headFail={reload:OUT.reload,shown:OUT.shown};                                 // 引擎重启窗口：没问到
  reset();HEAD.lm=null;await pgVerCheck();
  R.noHeader={reload:OUT.reload,shown:OUT.shown};
  reset();HEAD.lm="Fri, 11 Dec 2026 09:00:00 GMT";await pgVerCheck();
  R.rollback={reload:OUT.reload};                                                 // 线上回滚成更早的版本
  console.log(JSON.stringify(R));
})().catch(e=>{console.error(e&&e.stack||e);process.exit(3);});
"""


def _decl(html: str, head: str) -> str:
    m = re.search(r"^" + re.escape(head) + r"[^\n]*$", html, re.M)
    assert m, f"页面缺声明：{head}"
    return m.group(0)


def _replay(html: str) -> dict:
    a = html.index('$("pageUpdBar").addEventListener("click"')
    b = html.index("setInterval(pgVerCheck,60000)", a)
    harness = "\n".join([
        _STUBS,
        _decl(html, "let _pgStale=false,_pgDismissed=false,_pgLastAct=Date.now();"),
        _decl(html, '["pointerdown","keydown","wheel"].forEach(ev=>document.addEventListener('),
        _fn(html, "function _pgHandsFree(){"),
        _fn(html, "function _pgReloadLoop(){"),
        _fn(html, "async function pgVerCheck(){"),
        html[a:b],
        _SCENARIOS,
    ])
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "harness.js"
        p.write_text(harness, encoding="utf-8")
        r = subprocess.run(["node", str(p)], capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert r.returncode == 0, "页面函数回放失败：" + r.stderr[:400]
    return json.loads(r.stdout)


def test_same_version_is_silent_and_new_version_reloads_when_hands_free():
    out = _replay(_html())
    assert out["same"] == {"reload": 0, "shown": 0}, out["same"]
    assert out["handsFree"] == {"reload": 1, "shown": 0, "marked": True}, out["handsFree"]


def test_reload_never_loops():
    """刚为这件事自重载过、线上仍不是这一版（对不上版本的那类异常）：只提示，不再重载。"""
    out = _replay(_html())
    assert out["loopGuard"] == {"reload": 1, "shown": 1}, out["loopGuard"]


def test_voice_session_only_gets_a_hint_until_it_ends():
    out = _replay(_html())
    assert out["inSession"] == {"reload": 0, "shown": 1, "text": "界面有更新 · 空闲时点此刷新"}, out["inSession"]
    assert out["afterSession"]["reload"] == 1, "会话结束、空闲后应自己重载"


def test_anything_in_hands_blocks_auto_reload():
    out = _replay(_html())
    for name, got in out["busy"].items():
        assert got == {"reload": 0, "shown": 1}, f"{name} 时不得自重载：{got}"


def test_dismiss_click_failed_head_and_rollback():
    out = _replay(_html())
    assert out["dismissed"] == {"reload": 0, "shown": 1, "barShown": False}, out["dismissed"]
    assert out["pillClick"] == 1, "点提示条应重载"
    assert out["headFail"] == {"reload": 0, "shown": 0} and out["noHeader"] == {"reload": 0, "shown": 0}
    assert out["rollback"]["reload"] == 1, "线上回滚成更早版本也要换过去"
