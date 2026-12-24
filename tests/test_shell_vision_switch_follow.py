"""壳页面「视觉跟随按钮回显跟着实际状态走」护栏（2026-12-24 zhp）。

实锤：visual_follow 工具在后台把开关关了（接口已回 enabled=false），顶栏按钮还亮着
「开」——loadVisionSw() 只在页面加载 / 切实例 / 设置页手点开关时读一次，没有轮询。

收口（interfaces/web/app-shell/index.html）：按钮自己周期读（窗口看得见时每 5 秒一次，
回到窗口立刻读一次，与实例列表的刷法同一套）；点开关后以服务器回读为准，不再本地
取反（周期刷新在途时本地取反会闪错）；一次读不到保持上次的显示。

契约（本测试守卫）：
  A. 静态：周期读只有一处、带「窗口看得见」的闸；回窗口即读；点开关后回读、不取反。
  B. 行为：把页面里真实的 loadVisionSw / renderVisionSw / toggleVision 和刷新接线原样
     抽进 node 回放——后台改了状态按钮跟着变、窗口藏起来不发请求、回窗口立刻对上。
"""
from __future__ import annotations

import json
import re
import subprocess
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
INDEX = REPO / "interfaces" / "web" / "app-shell" / "index.html"

_CLICK = '$("visionBtn").addEventListener("click",toggleVision);'
_TICK = 'setInterval(()=>{if(!document.hidden)loadVisionSw();},5000);'
_VIS = 'document.addEventListener("visibilitychange",()=>{if(!document.hidden)loadVisionSw();});'


def _html() -> str:
    return INDEX.read_text(encoding="utf-8")


def _fn(html: str, sig: str) -> str:
    """取页面上以 sig 开头的整个函数（到行首的 } 为止）。"""
    m = re.search(r"^" + re.escape(sig) + r".*?\n\}", html, re.S | re.M)
    assert m, f"页面缺函数：{sig}"
    return m.group(0)


# ── A. 静态契约 ──────────────────────────────────────────────────────────

def test_refresh_is_periodic_gated_and_wired_right_after_the_button():
    html = _html()
    assert html.count(_TICK) == 1, "周期读只应有一处：窗口看得见时每 5 秒读一次"
    assert html.count(_VIS) == 1, "回到窗口应立刻读一次"
    a = html.index(_CLICK)
    assert html.index(_TICK) > a and html.index(_TICK) - a < 900, "周期读应接在按钮接线旁边"


def test_toggle_rereads_from_server_instead_of_flipping_locally():
    toggle = _fn(_html(), "async function toggleVision(){")
    assert "await loadVisionSw();" in toggle, "点开关后应以服务器回读为准"
    assert "_visionOn=!_visionOn" not in toggle, "本地取反会撞上在途的周期读、闪错一拍"


def test_failed_read_keeps_the_last_display():
    load = _fn(_html(), "async function loadVisionSw(){")
    body = load[load.index("}catch("):]
    assert "_visionOn=false" not in body, "周期读途中一次读不到不该把按钮闪成「关」"


# ── B. 行为回放 ──────────────────────────────────────────────────────────

_STUBS = r"""
const HANDLERS={},TICKS={};
const visionBtn={_on:false,classList:{toggle(c,on){if(c==="on")visionBtn._on=!!on;}},title:""};
const document={hidden:false,addEventListener(ev,fn){HANDLERS[ev]=fn;}};
function $(id){return id==="visionBtn"?visionBtn:{addEventListener(){}};}
let selId="i1";
const OUT={toasts:[],gets:0,puts:0,failNext:false};
let SERVER={enabled:false};
async function fetch(url,opts){
  if(opts&&opts.method==="PUT"){OUT.puts++;SERVER={enabled:JSON.parse(opts.body).enabled};return {json:async()=>({ok:true,enabled:SERVER.enabled})};}
  OUT.gets++;
  if(OUT.failNext){OUT.failNext=false;throw new Error("net");}
  return {json:async()=>({ok:true,enabled:SERVER.enabled})};
}
function toast(m){OUT.toasts.push(m);}
function setInterval(fn,ms){TICKS[ms]=fn;}
"""

_SCENARIOS = r"""
(async()=>{
  const R={};
  const settle=()=>new Promise(r=>setTimeout(r,5));
  await loadVisionSw();
  R.initialOff={on:visionBtn._on,gets:OUT.gets};                 // 服务器是关 → 按钮不亮
  SERVER={enabled:true};
  TICKS[5000]();await settle();                                   // 周期那一拍不回传 Promise：等它落地
  R.backgroundOn={on:visionBtn._on};                             // 后台开了 → 下一拍按钮亮
  SERVER={enabled:false};
  TICKS[5000]();await settle();
  R.backgroundOff={on:visionBtn._on};                            // 后台关了（本次实锤）→ 下一拍按钮灭
  document.hidden=true;const before=OUT.gets;TICKS[5000]();await settle();
  R.hiddenSkips={gets:OUT.gets-before};                          // 窗口藏起来：不发请求
  SERVER={enabled:true};document.hidden=false;HANDLERS.visibilitychange();await settle();
  R.visibleRefresh={on:visionBtn._on,gets:OUT.gets-before};      // 回到窗口：立刻对上
  OUT.failNext=true;await loadVisionSw();
  R.readFailureKeeps={on:visionBtn._on};                         // 一次读不到：保持上次的显示
  SERVER={enabled:false};await loadVisionSw();
  OUT.toasts=[];await HANDLERS.click();
  R.toggle={on:visionBtn._on,puts:OUT.puts,onToast:OUT.toasts.some(m=>m.indexOf("已开")>=0)};  // 点开：以服务器回读为准
  OUT.toasts=[];await HANDLERS.click();
  R.toggleOff={on:visionBtn._on,onToast:OUT.toasts.some(m=>m.indexOf("已关")>=0)};
  selId="";const g=OUT.gets;await loadVisionSw();
  R.noInstance={gets:OUT.gets-g};                                // 没选实例：不读
  console.log(JSON.stringify(R));
})().catch(e=>{console.error(e&&e.stack||e);process.exit(3);});
"""


def _replay(html: str) -> dict:
    a = html.index(_CLICK)
    b = html.index(_TICK, a) + len(_TICK)
    m = re.search(r"^let _visionOn=false;$", html, re.M)
    assert m, "页面缺声明：let _visionOn=false;"
    harness = "\n".join([
        _STUBS,
        m.group(0),
        _fn(html, "async function loadVisionSw(){"),
        _fn(html, "function renderVisionSw(){"),
        _fn(html, "async function toggleVision(){"),
        # 接线那三行：按钮只认「点」这一个事件——把点击那行换成记下处理函数。
        html[a:b].replace(_CLICK, 'Object.assign(HANDLERS,{click:toggleVision});'),
        _SCENARIOS,
    ])
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "harness.js"
        p.write_text(harness, encoding="utf-8")
        r = subprocess.run(["node", str(p)], capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert r.returncode == 0, "页面函数回放失败：" + r.stderr[:400]
    return json.loads(r.stdout)


def test_button_follows_the_real_state():
    out = _replay(_html())
    assert out["initialOff"] == {"on": False, "gets": 1}, out["initialOff"]
    assert out["backgroundOn"]["on"] is True, "后台开了，下一拍按钮应亮"
    assert out["backgroundOff"]["on"] is False, "后台关了，下一拍按钮应灭"
    assert out["hiddenSkips"]["gets"] == 0, "窗口藏起来不该发请求"
    assert out["visibleRefresh"] == {"on": True, "gets": 1}, out["visibleRefresh"]
    assert out["readFailureKeeps"]["on"] is True, "一次读不到应保持上次的显示"
    assert out["noInstance"]["gets"] == 0, "没选实例不该读"


def test_click_takes_the_server_answer():
    out = _replay(_html())
    assert out["toggle"] == {"on": True, "puts": 1, "onToast": True}, out["toggle"]
    assert out["toggleOff"] == {"on": False, "onToast": True}, out["toggleOff"]
