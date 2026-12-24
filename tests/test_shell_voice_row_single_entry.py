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

续篇（2026-12-17 双渲染根治）：TA 的 out 行同样有实时事件（agent_reply）、账本投影
两个来路，此前靠 running 标记二选一——标记只认 hello，页面整页重载后壳里的会话
还在跑、hello 不再来（壳 start_session 对「已在会话中」直接回成功），页面停在
「没在会话中」，两条路同时画=同一条回复两个气泡。收口：
  5. 补握手：voice_start 回成功后向引擎对账（session_state），会话已活着就补一次
     握手（onSessionAlive，与 hello 共用）；
  6. out 行单一事实：两个来路互相认领（_outTake），谁先到都只画一次；agent_reply
     到达即 histKick 催投影当拍对账。

契约（本测试守卫）：
  A. 静态：活帧不渲染、单入口函数只有一个调用面、单飞在位、旧两路零件已退役；
  B. 行为：把页面里真实的 tickHist / histKick / _histMsgEl / _vpRowNote /
     event_sent 分支原样抽进 node，按实锤时序回放——谁先到都只画一次；
  C. out 行：真实的 _outTake / replySetText 一并抽进 node——实时先到、投影先到
     都只画一次；旧历史行同文不认领（认了=新回复丢）。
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
REPLY = "嗯，你是让我看这一周的什么呀？话好像没说完。"   # 2026-12-17 18:13 双画的那一条
MD_SRC = "**连发甲**\n\n第二段"   # markdown 流式：气泡里是渲染后的 HTML，源文在 _mdSrc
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
    assert html.count("function histKick()") == 1 and html.count("histKick();") == 4, \
        "histKick 应只有一处定义、四处催（语音实时帧 1 + TA 回复 1 + 打字发送 2）"
    assert "kickProjection" not in html, "打字路的本地催函数应并入 histKick"


def rule(html: str, head: str) -> str:
    """从 head 起到下一个 } 为止的那条规则正文（含选择器）。"""
    a = html.index(head)
    return html[a:html.index("}", a) + 1]


def test_utter_label_is_a_hover_chip_with_click_menu_and_zero_rest_footprint():
    """话语标注（2026-12-23 小签+菜单版，照 GPT 原型；zhp「不要常驻即可，而是鼠标悬浮」
    「标注按照新的来」——接替 12-21 的悬浮工具条）：
    ① 平时零占地——没标的行整块（小签+菜单）不显示；标过的行只留一枚写着名字的小签；
    ② 悬停这一行浮出「标注」小签；菜单只在点小签后开（.pin），悬停不开菜单；
    ③ 行本体绝对定位贴气泡侧面、padding 桥住空隙，出现/消失不动版面；
    ④ 菜单竖排一条、width:max-content + nowrap + 键 flex:none（12-21 真机教训照旧防着：
       列布局里 wrappable 会被算成窄宽挤成条）；
    ⑤ 悬停/菜单开着的行抬一级，不被后到的消息行盖住（12-21 zhp「会被新消息盖住」）。"""
    html = _html()
    # ① 零占地 + 标过的留签
    assert "#msgs .ulab:not(.on){display:none}" in html, "没标的行：整块默认藏着"
    assert ".ulab-wrap.on .ulab-chip{" in html, "标过的行：小签换强调色常在"
    # ② 悬停出小签、点才开菜单
    assert "#msgs .msg:hover>.col .ulab:not(.on),#msgs .ulab[data-busy]{display:flex}" in html, "悬停这一行 / 存着的当口：小签要现"
    assert ".ulab-pop{display:none;" in html, "菜单默认藏着"
    assert ".ulab-pop.pin{display:flex}" in html, "点小签（.pin）菜单才开"
    assert ".msg:hover .ulab-pop" not in html, "悬停不许直接开菜单（12-23 定：悬停只出小签）"
    assert "#msgs .msg:has(.ulab-pop.pin)>.col .ulab{display:flex}" in html, "菜单开着：鼠标离开这一行也不收"
    # ③ 贴侧面绝对定位，不动版面
    r = rule(html, "#msgs .ulab{position:absolute;")
    assert "right:100%" in r and "padding-right:10px" in r, "我的泡在右→小签悬左，padding 桥住空隙（鼠标挪过去不闪断）"
    assert "#msgs .msg:not(.me)>.col .ulab{right:auto;left:100%;" in html, "TA 的泡在左→小签悬右"
    assert "#msgs .msg:not(.me)>.col .ulab .ulab-pop{right:auto;left:0}" in html, "TA 侧的菜单从小签往右弹"
    # ④ 菜单竖排、不被挤成条
    pop = rule(html, ".ulab-pop{display:none;")
    assert "flex-direction:column;flex-wrap:nowrap" in pop and "width:max-content" in pop and "white-space:nowrap" in pop, \
        "竖排一条：不许换行、不被算成窄宽"
    assert "flex:none" in rule(html, ".ulab-b{font-size:12px;"), "键不许被压扁（flex:none）"
    # ⑤ 悬停/开着的行抬一级
    assert "#msgs>.msg:hover,#msgs>.msg:has(.ulab-pop.pin){z-index:2}" in html, \
        "悬停/开着的行抬一级：不被后到的消息行盖住（#msgs>* 各自 z1、后行盖前行）"
    # 交互骨架：挂点带 .ulab（续批层的钩子认它）；同时只开一个；点外面 / Esc 收；菜单 DOM 悬停才长
    assert 'wrap.className="ulab ulab-wrap"' in html, "挂点带 .ulab：续批层的钩子（data-saved→「不是我」灰底、非常驻收放、贴气泡左）不哑"
    assert 'chip.addEventListener("click",e=>{e.stopPropagation();_ulabToggle(wrap);})' in html, "点小签开/收菜单"
    toggle = re.search(r"^function _ulabToggle\(wrap\)\{.*?\n\}", html, re.S | re.M)
    assert toggle, "缺 _ulabToggle"
    body = toggle.group(0)
    assert body.index("_ulabUnpin();") < body.index('pop.classList.add("pin")'), "先收掉别处开着的再开这处（同时只开一个）"
    assert "pop.classList.toggle(\"down\"," in body, "贴着消息区顶部的行往下弹，免得被裁"
    assert 'if(!e.target.closest(".ulab-wrap"))_ulabUnpin();' in html, "点小签/菜单外面要收起"
    assert 'e.key==="Escape"&&pop.classList.contains("pin")' in html, "Esc 收菜单"
    assert 'el.addEventListener("mouseenter",()=>_ulabPanel(wrap),{once:true})' in html, "菜单的 DOM 悬停这一行才长（历史几百行不白养）"
    assert "#msgs .ulab.on>.ulab-b:not(.sel){display:none}" in html, "层旧规则限定直接子键（>），别藏菜单里的键"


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


# ── A′. 静态契约：out 行单一事实 + 补握手（2026-12-17）────────────────────

def _case(html: str, head: str, nxt: str) -> str:
    a = html.index(head)
    return html[a:html.index(nxt, a)]


def test_out_rows_two_sources_claim_each_other():
    """TA 回复的两个来路必须互相认领：投影画 out 行前先找实时气泡（_outLive），
    agent_reply 新开气泡前先找投影刚画的行（_outProj），到达即催投影当拍对账。"""
    html = _html()
    assert html.count("function _outTake(") == 1, "认领函数应只有一处定义"
    hist = _fn(html, "function _histMsgEl(it){")
    assert "_outTake(_outLive," in hist and "_outProj.push(" in hist, "投影画 out 行未走认领"
    settext = _fn_block(html, "function replySetText(t,fmt,atts){")
    assert "_outTake(_outProj," in settext, "agent_reply 新开气泡前未认领投影已画的行"
    reply_case = _case(html, 'case "agent_reply":', 'case "turn_timing"')
    assert "histKick();" in reply_case, "agent_reply 到达必须催投影立刻对账（不等 3 秒轮询）"


def test_rehandshake_after_page_reload():
    """running 只在 onSessionAlive 里置真；hello 与补握手共用它；voice_start 回成功后
    向引擎对账，会话已活着就补握手（页面整页重载后 hello 不再来的场景）。"""
    html = _html()
    alive = _fn_block(html, "function onSessionAlive(){")
    assert "running=true;" in alive, "onSessionAlive 必须置 running"
    assert html.count("running=true;") == 1, "running=true 应只在 onSessionAlive 一处"
    assert 'case "hello":onSessionAlive();break;' in html, "hello 必须走 onSessionAlive"
    assert "if(!running&&st&&st.active)reattachSession(st);" in html, \
        "voice_start 回成功后未向引擎对账补握手"
    assert "voiceSessionState();" in _fn_block(html, "async function voiceSessionAlive(){"), \
        "对账要先拿到引擎实况（active 之外还有收音态），不能只问活没活"


def test_reattach_restores_listening_mode():
    """页面重新接上一个已在跑的会话（壳对「已在会话中」直接回成功，引擎不再发
    silent_enter/hello）：收音态必须跟着会话走——引擎实况给了 silent/persist 以它为准，
    没给（旧引擎）就把这次开会的意图补上。2026-12-23 zhp「显示对话但说不了话——假的
    对话状态」：页面刷新后引擎在待机、页面显示对话，说的话不转写。"""
    html = _html()
    fn = _fn_block(html, "function reattachSession(st){")
    assert "onSessionAlive();" in fn, "重新接上必须走 onSessionAlive（running 只在这里置真）"
    # 意图要在 onSessionAlive 清 _pending 之前记下
    assert fn.index("_pendingSilent") < fn.index("onSessionAlive();"), "先记意图再握手"
    assert 'if(st.silent===undefined){if(wantSilent)setSilentUI(true,_silentKw,wantPersist);}' in fn, \
        "旧引擎（实况不带 silent）：必须把这次开会的意图补上"
    assert "else setSilentUI(wantSilent,_silentKw,wantPersist);" in fn, "引擎实况带了 silent：以它为准"
    st = _fn_block(html, "async function voiceSessionState(){")
    assert 'typeof st.active==="boolean"' in st, "实况没带 ok 也要认（active 是布尔即可）"



def test_band_follows_real_mic_level_and_stays_flat_in_silence():
    """声带跟壳推来的真实音量走（2026-12-23 zhp：待机时波纹「一直在简单地动、跟我的声音
    没关系，效果不好看」）。此前壳模式只能靠转写文字到了顶一下——待机不转写，只剩一条
    跟声音无关的底噪式摆动。① 收 v-lvl → setLiveLevel；② veLoop 里真实音量排在最前，
    300ms 没收到退回老路（旧壳）；③ 没人说话=平线：幅度只来自音量，不许有常数项；
    ④ 待机更小更淡。"""
    html = _html()
    assert 'window.__TAURI__.event.listen("v-lvl"' in html, "没接壳的 v-lvl（真实音量进不来）"
    assert "function setLiveLevel(v){" in html
    ve = _fn_block(html, "function veLoop(){")
    live = "if(_veLiveAt&&now-_veLiveAt<300){"
    assert live in ve, "veLoop 里没有「真实音量优先」这一支"
    assert ve.index(live) < ve.index("_anaNode&&now-_veLastS>100"), "真实音量要排在浏览器 RMS / 转写顶一下之前"
    assert "const amp=power*7.6*calm,t=reduced?0:now;" in html, \
        "没人说话=平线：幅度里不许有常数项（此前 1.3+power*6.4 的 1.3 就是那条假摆动）"
    assert "const calm=duty?.34:listen?.57:1;" in html and 'const duty=band.dataset.mode==="待机";' in html, "待机/聆听的弱幅系数"
    assert "(duty?.6:1)" in html, "待机线更淡"


def test_kid_rests_on_composer_and_rises_only_on_input():
    """声带 = 趴在输入框边的小人（dl-r13 让它只在有输入时起来；dl-r14，2026-12-24 zhp：「没声音输入的时候，
    对话模式，也是立起来的状态……能不能更好」→「好 做」）。锁住这几条规矩：
    ① 平时只有小人、没有线：线只在它起着的时候有，而且只有「有人在说话」才长（你 = 字幕有字；她 = 播放器正出声）；
    ② 起不起不看麦克风音量——真机上屋里的底噪（0.02~0.07）一直压在旧门槛（0.019）上，看音量 = 它永远站着。
       只认四件事：你的话来了（字幕）、她在忙 / 在念、你在输入框里打着字、你的话（或字）投出去了就坐着等她；
       ** 只点进输入框、没打字不算输入（dl-r16，2026-12-24 zhp：「默认就是站起来的样子，当前是待机模式」——
       真机窗口的输入框处在点进去的状态，r14 把它也算输入，它就坐着等、站一天）；
    ③ 读的是页面自己的状态（body 上的 agent-busy、播放器的 currentSource、抽屉时间线、顶部状态行），不再盯对话区；
    ④ 坐着等：她在忙时往上看、慢慢眨眼；状态行 15 秒没换步就打盹（--lid 眼皮搭下来、头沉一点），她换一步 / 一开口就醒；
    ⑤ 她说话时线跟她的声音走：播放器旁边接的是一条静音支路（增益 0），出声的通路一个字节不动，读不到也不碍事；
    ⑥ r13 的规矩不变：只有一张脸、裁头的那一刀钉在输入框上沿、整条绝对定位不占排版、减弱动效直接切。"""
    html = _html()
    band = html[html.index("function draw(now){"):html.index("  /* 「有输入」的来源")]   # 小人的逐帧画法：在 IIFE 里（有缩进），_fn_block 认不了
    rig = html[html.index("/* ① 声带（dl-r13 / dl-r14）"):html.index("/* ② 字幕 / 显隐 */")]
    assert "if(rev<=0||span<40||!wantUp){" in band, "没输入 = 没有线，只有小人：线只在它起着的时候有"
    # ② 起不起不看音量
    assert "const wantUp=typed||!!capText||busy||herVoice||now-sentAt<SENT_WAIT||now-lastWord<HOLD||now-lastHer<HER_HOLD;" in band, \
        "只认四件事：你的话（字幕）/ 她在忙、在念 / 你在打字（框里有字）；投出去了坐着等她，停一会儿才趴"
    assert 'typed=!!(document.getElementById("textIn")||{}).value;' in band, "你在打字 = 输入框里有没发出去的字（每帧现读，不用焦点事件）"
    assert "focus" not in band and 'addEventListener("focus"' not in rig, "只点进输入框不算输入：不许再有焦点当信号的写法"
    assert "const voiced=level>.055;" not in html and "const sound=voiced" not in html, \
        "起不起不许再看麦克风音量（r13 那道 0.055 = 原始 0.019，正好压在真机屋里的底噪上：它永远站着）"
    assert "const power=Math.pow(clamp01(capText?Math.max(level,ampH):ampH),.7);" in band, \
        "你的音量只在字幕有字时才进线的幅度；屋里的动静不算"
    assert "const growing=!!capText||herVoice||now-lastWord<320;" in band, "线只在有人在说话时长：你 = 字幕有字，她 = 正出着声"
    assert "const HOLD=2600,LIFT=12,HER_HOLD=1400,SENT_WAIT=8000,DOZE=15000,DOZE_AGAIN=6000;" in rig, \
        "你的话停 2.6 秒才趴、起来抬 12px、她念完再等 1.4 秒、投出去最多等她 8 秒、忙 15 秒没换步打盹（醒过一次后 6 秒）"
    # ③ 读页面自己的状态，不盯对话区
    assert 'busy=document.body.classList.contains("agent-busy");' in band, "她在忙 = 页面自己的一轮活动标记"
    assert 'typeof currentSource!=="undefined"&&currentSource' in band, "她在念 = 播放器正出着声"
    assert 'const actEl=q("#cSt"),turnsEl=q("#turns");' in rig, "状态行 / 抽屉时间线的选择器带 #"
    assert 'n.classList.contains("turn"))sentAt=performance.now();' in rig, "抽屉时间线追加一块 = 一轮开始了：坐着等她"
    assert "if(key!==actKey){actKey=key;actAt=n;if(n-stirAt>1500)stirAt=n;}" in rig, \
        "她换了一步才算（状态行「 · 」前面那段变了；想着想着字在长不算），至少隔 1.5 秒才抬一下头"
    assert '"#msgs"' not in rig and "MutationObserver" in rig, "不再盯对话区"
    # ④ 坐着等 / 打盹 / 醒
    assert "const waiting=settled&&!capText&&!herVoice&&(busy||now-sentAt<SENT_WAIT||typed);" in band, "坐着等：她在忙 / 你的话投出去了 / 你在打字"
    assert "const dozing=waiting&&busy&&now-actAt>dozeNext;" in band, "她在忙、状态行这么久没换步 → 打盹"
    assert "dozeT=reduced?(dozing?1:0):clamp01(dozeT+(dozing?dt/900:-dt/220));" in band, "打盹 900ms、醒 220ms；减弱动效直接切"
    assert 'kid.style.setProperty("--lid",dozeT.toFixed(3));' in band, "眼皮（--lid）跟着打盹的程度走"
    assert ".dl-kid .eye.open circle{clip-path:inset(calc(var(--lid,0)*62%) 0 0 0)}" in html, "眼皮从上面搭下来"
    assert ".dl-kid.doze .facegrp{animation-duration:6.4s}" in html and ".dl-kid.wait .eye.open circle{transform:translateY(-.5px)}" in html, \
        "打盹呼吸变慢；坐着等时眼睛往上看"
    # ⑤ 她说话时线跟她的声音走：静音支路，不动出声的通路
    tap = "try{src.connect(ttsTap(ctx));}catch(_){"
    assert tap in html and "function ttsTap(ctx){" in html, "播放器旁边接一条旁路给线读她的音量"
    assert "m.gain.value=0;a.connect(m);m.connect(ctx.destination);_ttsTapAna=a;" in html, "旁路必须是静音的（增益 0）"
    assert html.index("src.connect(ctx.destination);") < html.index(tap), "出声的那条通路原样在前，旁路只是多接的一条"
    assert "const ampH=tap?herLv:herPulse*.6;" in band, "读得到她的音量就用它，读不到才拿状态行的节拍顶"
    # ⑥ r13 的规矩
    assert "(now-upAt)/460)" in band and "(now-upAt)/620)" in band, "起来 460ms（蹲 → 弹 → 落回弹）、趴下 620ms"
    assert 'class="pose' not in html and "var(--up" not in html, "只有一张脸：不许两张姿势淡入淡出（重影）"
    assert ".dl-kid .dl-clip{position:absolute;inset:0;overflow:hidden}" in html, "裁头的那一刀要钉在输入框上沿"
    assert html.count('viewBox="0 -12 24 36"') == 2, "头和手两层用同一张坐标纸"
    assert ".dl-band{position:absolute;left:0;right:0;bottom:100%;height:48px;" in html, "铺在输入框上沿外那一条、不占排版"
    assert "width:100%;height:34px;display:block;overflow:visible}" in html, "线的宽度要写死 100%（只写 left/right 按 300px 算）"
    assert "body:has(.dl-band.show) #msgs{padding-bottom:62px}" in html, "会话里消息流底部垫高不变"
    # ⑦ 它为什么立着：全写在声带的 data-why 上，立起 / 趴下各记一笔（真机上没处开检查器——2026-12-24 查「待机里站着」时加的）
    assert "if(why!==lastWhy){lastWhy=why;band.dataset.why=why.trim();}" in band, "为什么立着挂在声带上"
    assert 'const why=(typed?" typed":"")+(capText?" cap":"")+(busy?" busy":"")+(herVoice?" voice":"")' in band, \
        "原因逐个列：typed / cap / busy / voice / sent / word / her"
    assert 'vlog(upTarget?"kid up":"kid down","why="+(why.trim()||"-")+" mode="+(band.dataset.mode||"-"));' in band, "立起 / 趴下各记一笔"
    assert 'cap.classList.toggle("on",!!capText);' in rig, "字幕有字就在"
    assert 'band.dataset.mode=mode;rig.setCaption(' in html and ".dl-band.say" not in html, "有字幕时小人不躲"
    assert "revT=reduced?(growing?1:0)" in band and "if(reduced){hy=wantUp?-LIFT:0;}" in band, "减弱动效：直接切"


def test_agent_copy_bar_sits_at_the_bubble_bottom_right():
    """agent 行的「复制」钉在气泡右下角（dl-r16，2026-12-24 zhp：「为啥 agent 消息的复制，不是右下角，而是在水平的右侧。
    这个在输出内容很多的时候，不好找到复制按钮」）。量出来的改前：它钉在整条消息 50% 的侧面，两屏高的回复
    只看上半截或翻到底，按钮都在窗口外。锁住：右下角那条不上下居中；气泡比可视区还长时钉在看得见那一截的右下角，
    跟着滚动 / 长高走，收条时把监听拆掉；用户行那条（声纹标注）照旧居中。"""
    html = _html()
    assert ".vp-pop.vp-right{left:calc(100% + 8px);top:auto;transform:none}" in html, "右下角那条不上下居中（位置由跟位函数定）"
    assert ".vp-pop{position:absolute;top:50%;transform:translateY(-50%);z-index:30;display:flex;" in html \
        and ".vp-pop.vp-left{right:calc(100% + 8px)}" in html, "用户行那条（气泡左侧）照旧垂直居中"
    assert "function _vpCopyAt(el,pop){" in html, "有跟位函数"
    assert "let y=b.offsetTop+b.offsetHeight-pop.offsetHeight;" in html, "落在气泡自己的右下角"
    assert "if(cut>0)y-=cut;" in html and 'pop.style.top=Math.round(Math.max(y,b.offsetTop))+"px";' in html, \
        "下沿还在窗口外：抬到可视区的底边上，再怎么抬也不出气泡的顶"
    assert 'msgsEl.addEventListener("scroll",fn,{passive:true});vpPlace={fn,ro};fn();' in html \
        and "try{ro.observe(el.querySelector(\".bub\")||el);}catch(_){}" in html, "消息区滚动 / 气泡长高都要重摆"
    assert "function hideVpPop(){cancelHideVpPop();vpPlaceOff();const p=document.getElementById(\"vpPop\");if(p)p.remove();}" in html, \
        "收条时把跟位的监听一起拆掉"


def test_model_input_tree_is_black_and_white():
    """「模型输入」弹窗的 JSON 树是黑白的（dl-r17，2026-12-24 zhp：「那一步的输入……非常难以看出来……这个绿色和白色的底色很难看。
    调一下这个颜色」）。原来写死的是给深底配的语法色：浅色纸面下量过 串 1.71:1 / 数 1.66:1 / 布尔 2.36:1。
    锁住：颜色跟着主题的纸面 / 墨色走（键 = 次级墨色，串 / 数 / 布尔 / null = 墨色，括号 = 弱色），不许再写死色值。"""
    html = _html()
    assert ".jt-key{color:var(--sub)}" in html, "键 = 次级墨色"
    assert ".jt-str,.jt-num,.jt-bool,.jt-null{color:var(--text)}" in html, "串 / 数 / 布尔 / null = 墨色"
    assert ".jt-br{color:var(--muted)}" in html, "括号 = 弱色"
    for gone in ("#8fd19e", "#e5c07b", "#d19a66"):
        assert gone not in html, "给深底配的写死色值还在：" + gone


# ── B. 行为：真实页面函数回放实锤时序 ───────────────────────────────────

# 环境桩：只复刻被测代码用到的上屏/网络契约，不含任何被测逻辑
_STUBS = r"""
'use strict';
const OUT={rows:[],ann:[],ulab:[],fetches:[],agents:[]};
let selGroup=null,running=true,selId="i1",ws={readyState:1};const TAURI_MODE=false,NATIVE_VOICE=false,WebSocket={OPEN:1};   // NATIVE_VOICE：壳未声明原生语音（tickHist 读它判断 in 行是否只由投影上屏）
const msgsEl={scrollTop:0,scrollHeight:1};
function msgsFollow(){OUT.follow=(OUT.follow||0)+1;}   // 对话区滚动规矩（2026-12-23 r12）：上屏后「贴底 / 亮新消息」不归这组回放管，只记一笔
function tickGrp(){}
function esc(s){return String(s==null?"":s);}
function when(){return "12:00";}
function stripWhoPrefix(t,sp){t=String(t||"");if(sp&&t.startsWith(sp+"："))t=t.slice(sp.length+1);else if(t.startsWith("未知说话人："))t=t.slice(6);else if(t.startsWith("说话人："))t=t.slice(4);return t;}
function addUserMsg(text,ts,src,kind){
  const o={text:String(text),ts:ts,kind:kind||"",who:"",dataset:{},classList:{add(){}}};
  o.querySelector=s=>s===".who"?{set innerHTML(v){o.who=v;}}:{set textContent(v){o.text=v;}};
  OUT.rows.push(o);return o;
}
function addAgentMsg(ts){   // TA 气泡： isConnected 恒真（没离开 DOM），.bub 可读写正文
  const bub={textContent:"",classList:{add(){}}};
  const el={ts,isConnected:true,querySelector:s=>s===".bub"?bub:null};
  OUT.agents.push(el);return el;
}
function renderMessageBody(el,view){if(!view)return;el.querySelector(".bub").textContent=String(view.text||"");el.bodyRendered=true;}
function renderSilentQuote(){}
function renderSilentFlush(sm,speaker,ts){OUT.flush=(OUT.flush||0)+1;const el=addUserMsg("silent:"+(sm.trigger||""),ts,null,speaker?"":"tx");el.querySelector(".who").innerHTML=(speaker||"我")+" · "+when(ts);return el;}
function attachVpAnnotate(el,aid,quality){OUT.ann.push({el,aid,quality});}
function attachUtterLabel(el,it){OUT.ulab.push({el,it});return el;}   // 话语标注（2026-12-17）：语音行才挂「是我 / 混 / 不是我」
function pillSay(){}function tlLiveInputDone(){}let _restSeen=false;   // 这一帧不再往时间线末尾写实时块，只把「在飞」的那句话落定稿（2026-12-24 时间线重做）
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
const freshOut=(id,txt)=>({id,direction:"out",text:txt,sender_name:"小满",created_at:new Date().toISOString(),meta:{}});
const agentCount=()=>OUT.agents.length;
function reset(){
  histChAfter=0;_wsLiveAt=Date.now();_histBusy=false;_histAgain=false;
  _voiceRowEl.clear();_vpAnnot.clear();_outLive.length=0;_outProj.length=0;
  closeReply();
  OUT.rows.length=0;OUT.ann.length=0;OUT.ulab.length=0;OUT.fetches.length=0;OUT.agents.length=0;delete OUT.agent;delete OUT.flush;delete OUT.follow;pending.length=0;
}
const R={};
const annOnFirstRow=()=>OUT.ann.length===1&&OUT.ann[0].el===OUT.rows[0]&&OUT.ann[0].aid===31;
const ulabOnFirstRow=()=>OUT.ulab.length===1&&OUT.ulab[0].el===OUT.rows[0]&&OUT.ulab[0].it.id===7;
"""

_SCENARIOS = r"""
(async()=>{
  // S1 实锤时序：周期轮询的请求先发、响应里已有这一行；实时帧 21ms 后才到
  reset();
  let p=tickHist();reply([voiceRow(7,SPOKEN)]);await p;
  const rowsBeforeFrame=OUT.rows.length;
  await onEventSent(FRAME);
  const fetchesAfterFrame=OUT.fetches.length;reply([]);await settle();
  R.pollFirst={rowsBeforeFrame,rows:OUT.rows.length,ann:OUT.ann.length,annOnRow:annOnFirstRow(),ulab:OUT.ulab.length,ulabOnRow:ulabOnFirstRow(),fetchesAfterFrame,after:lastAfter()};

  // S2 常规时序：帧先到（催出的那一轮拉到这一行），之后的周期轮询只推进游标
  reset();
  await onEventSent(FRAME);
  const fetchesOnFrame=OUT.fetches.length;
  reply([voiceRow(7,SPOKEN)]);await settle();
  const rowsAfterFrame=OUT.rows.length;
  p=tickHist();reply([outRow(8,"好，你说。")]);await p;
  const rowsAfterOut=OUT.rows.length;
  p=tickHist();reply([]);await p;
  R.frameFirst={fetchesOnFrame,rowsAfterFrame,rowsAfterOut,rows:OUT.rows.length,ann:OUT.ann.length,annOnRow:annOnFirstRow(),ulab:OUT.ulab.length,ulabOnRow:ulabOnFirstRow(),agent:agentCount(),after:lastAfter()};

  // S3 帧撞在途轮询：在途请求是落库前发出的（响应里没有这一行）→ 不并发，跑完立刻再来一轮
  reset();
  p=tickHist();
  await onEventSent(FRAME);
  const fetchesAtKick=OUT.fetches.length;
  reply([]);await p;
  const fetchesAfterRun=OUT.fetches.length;
  reply([voiceRow(7,SPOKEN)]);await settle();
  R.kickDuringFlight={fetchesAtKick,fetchesAfterRun,rows:OUT.rows.length,ann:OUT.ann.length,annOnRow:annOnFirstRow(),ulab:OUT.ulab.length,ulabOnRow:ulabOnFirstRow()};

  // S4 断线漏帧：没有实时帧，只剩轮询——行照样上屏，且只上一次
  reset();
  p=tickHist();reply([voiceRow(12,SPOKEN)]);await p;
  p=tickHist();reply([]);await p;
  R.pollOnly={rows:OUT.rows.length};

  // S5 打字行：会话中 / 未连会话 / 重开回放 三处同一个样子
  const typed={id:9,direction:"in",text:"对方：帮我查下天气",sender_name:"对方",created_at:"2026-12-11T17:00:00+08:00",meta:{media:"text"}};
  const look=o=>({kind:o.kind,who:o.who,text:o.text});
  reset();p=tickHist();reply([typed]);await p;const inSession=look(OUT.rows[0]);const ulabIn=OUT.ulab.length;
  reset();running=false;p=tickHist();reply([typed,outRow(10,"好的。")]);await p;
  const idle=Object.assign(look(OUT.rows[0]),{rows:OUT.rows.length,agent:agentCount()});running=true;const ulabIdle=OUT.ulab.length;
  reset();const replay=look(_histMsgEl(typed));
  R.typed={inSession,idle,replay,ulab:ulabIn+ulabIdle+OUT.ulab.length};   // 打字行三处都不挂话语标注

  // S6 静默注入行：折叠原料来自账本 meta.silent
  reset();
  const silent={id:11,direction:"in",text:"说话人：（你刚从静默期返回）",sender_name:"说话人",created_at:"2026-12-11T15:41:22+08:00",
                meta:{silent:{background:[],omitted:false,head:"",recent:[],trigger:"说话人：小满"}}};
  p=tickHist();reply([silent]);await p;
  R.silent={flush:OUT.flush||0,rows:OUT.rows.length,text:OUT.rows[0]&&OUT.rows[0].text,who:OUT.rows[0]&&OUT.rows[0].who};

  // S7 2026-12-17 实锤（18:13，页面重载后 running=false）：agent_reply 先画气泡，
  // 账本行随后落库、被投影拉到——只能有那一个气泡
  reset();running=false;
  replySetText(REPLY,"text",null);
  const liveOnly=agentCount();
  p=tickHist();reply([freshOut(21,REPLY)]);await p;
  p=tickHist();reply([]);await p;
  R.outLiveFirst={liveOnly,agents:agentCount(),text:OUT.agents[0].querySelector(".bub").textContent};
  running=true;

  // S8 投影先到：账本行先被投影画出，agent_reply 后到——认领，不新开
  reset();running=false;
  p=tickHist();reply([freshOut(22,REPLY)]);await p;
  const projOnly=agentCount();
  replySetText(REPLY,"text",null);
  R.outProjFirst={projOnly,agents:agentCount(),curIsDrawn:curReply===OUT.agents[0]};
  running=true;

  // S9 旧历史行同文：回放出来的旧行不得被新回复认领（认了=新回复丢），新回复另起气泡
  reset();running=false;
  p=tickHist();reply([outRow(23,REPLY)]);await p;   // outRow 的 created_at 是 12-11 的旧行
  replySetText(REPLY,"text",null);
  R.outOldRow={agents:agentCount()};
  running=true;

  // S10 markdown 流式：流式段拼气泡（气泡里是渲染后的 HTML，正文≠源文），全文到达
  // 比源文（_mdSrc）→ 原地收拢，不新开
  reset();
  ensureReply();_mdSrc=MD_SRC;
  replySetText(MD_SRC,"markdown",null);
  R.outMdStream={agents:agentCount(),rendered:!!OUT.agents[0].bodyRendered,full:replyFullSet};

  console.log(JSON.stringify(R));
})().catch(e=>{console.error(e&&e.stack||e);process.exit(3);});
"""


def _fn(html: str, sig: str) -> str:
    """取页面上以 sig 开头的整个函数（到行首的 } 为止）。"""
    m = re.search(r"^" + re.escape(sig) + r".*?\n\}", html, re.S | re.M)
    assert m, f"页面缺函数：{sig}"
    return m.group(0)


def _fn_block(html: str, sig: str) -> str:
    """取以 sig 开头的整个函数：按花括号配对截到函数结束（收尾的 } 不独占一行也适用）。
    整行注释不计括号。"""
    m = re.search(r"^" + re.escape(sig), html, re.M)
    assert m, f"页面缺函数：{sig}"
    depth, end = 0, m.start()
    for line in html[m.start():].split("\n"):
        end += len(line) + 1
        code = "" if line.lstrip().startswith("//") else line
        depth += code.count("{") - code.count("}")
        if depth == 0 and "{" in code:
            return html[m.start():end].rstrip("\n")
    raise AssertionError(f"函数括号不平：{sig}")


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
        # out 行单一事实（2026-12-17）：认领零件与实时路三个函数也抽真的
        _decl(html, "let curReply=null,replyFullSet=false;"),
        _decl(html, "let _mdSrc=null,_mdRaf=0;"),
        _decl(html, "const _outLive=[],_outProj=[];"),
        _decl(html, "const _OUT_MATCH_MS="),
        _decl(html, "function _outLiveNote("),
        _fn_block(html, "function _outTake(list,text,ts,hasAtt){"),
        _decl(html, "function closeReply(){"),
        _decl(html, "function ensureReply(){"),
        _fn_block(html, "function replySetText(t,fmt,atts){"),
        "async function onEventSent(m){" + body[:-len("break;}")] + "}",
        "const SPOKEN=" + json.dumps(SPOKEN, ensure_ascii=False) + ";",
        "const FRAME=" + json.dumps(FRAME, ensure_ascii=False) + ";",
        "const REPLY=" + json.dumps(REPLY, ensure_ascii=False) + ";",
        "const MD_SRC=" + json.dumps(MD_SRC, ensure_ascii=False) + ";",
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
    assert out["ulab"] == 1 and out["ulabOnRow"], f"话语标注（是我/混/不是我）应恰好挂一次、挂在那一行：{out}"
    assert out["fetchesAfterFrame"] == 2 and out["after"] == "7", f"帧应催一轮，游标已过这一行：{out}"


def test_frame_first_renders_once_and_out_rows_stay_with_ws():
    out = _replay(_html())["frameFirst"]
    assert out["fetchesOnFrame"] == 1, f"帧一到就该发出投影请求：{out}"
    assert out["rowsAfterFrame"] == 1 and out["rowsAfterOut"] == 1 and out["rows"] == 1, out
    assert out["ann"] == 1 and out["annOnRow"], out
    assert out["ulab"] == 1 and out["ulabOnRow"], out
    assert out["agent"] == 0, "会话中 out 行由 ws 回复流渲染，投影不应再画一份"
    assert out["after"] == "8", out


def test_kick_during_in_flight_tick_is_serialized():
    out = _replay(_html())["kickDuringFlight"]
    assert out["fetchesAtKick"] == 1, f"在途时被催不得并发第二轮：{out}"
    assert out["fetchesAfterRun"] == 2, "在途那一轮跑完必须立刻再来一轮（不等 3 秒）"
    assert out["rows"] == 1 and out["ann"] == 1 and out["annOnRow"], out
    assert out["ulab"] == 1 and out["ulabOnRow"], out


def test_poll_alone_still_renders_missed_rows_once():
    assert _replay(_html())["pollOnly"] == {"rows": 1}


def test_typed_rows_look_the_same_live_idle_and_replay():
    want = {"kind": "tx", "who": "我 · 12:00", "text": "帮我查下天气"}
    out = _replay(_html())["typed"]
    assert out["inSession"] == want and out["replay"] == want, out
    assert out["idle"]["kind"] == want["kind"] and out["idle"]["who"] == want["who"] \
        and out["idle"]["text"] == want["text"], out
    assert out["idle"]["rows"] == 1 and out["idle"]["agent"] == 1, "未连会话时 out 行才由投影上屏"
    assert out["ulab"] == 0, f"打字行不该挂话语标注（会话中/未连会话/重开三处都是）：{out}"


def test_silent_flush_row_folds_from_ledger_meta():
    out = _replay(_html())["silent"]
    assert out == {"flush": 1, "rows": 1, "text": "silent:说话人：小满", "who": "说话人 · 12:00"}, out


# ── C. 行为：out 行两个来路互相认领（2026-12-17 双渲染）──────────────────

def test_out_row_live_first_renders_once():
    """18:13 实锤：页面没在会话中（running=false），agent_reply 先画、账本行后被投影
    拉到——只能有那一个气泡。"""
    out = _replay(_html())["outLiveFirst"]
    assert out["liveOnly"] == 1, out
    assert out["agents"] == 1, f"投影把同一条回复又画了一遍（双渲染）：{out}"
    assert out["text"] == REPLY, out


def test_out_row_projection_first_renders_once():
    """账本行先被投影画出、agent_reply 后到：认领投影那个气泡（curReply 指向它）。"""
    out = _replay(_html())["outProjFirst"]
    assert out["projOnly"] == 1 and out["agents"] == 1, f"实时事件又开了一个气泡：{out}"
    assert out["curIsDrawn"], out


def test_out_old_history_row_is_not_claimed():
    """回放出来的旧行与新回复同文：不能被认领——新回复另起气泡（否则新回复丢）。"""
    out = _replay(_html())["outOldRow"]
    assert out["agents"] == 2, out


def test_markdown_stream_full_text_converges_in_place():
    """流式段已拼出气泡（正文=渲染后的 HTML，≠源文），全文到达要比源文：原地收拢。"""
    out = _replay(_html())["outMdStream"]
    assert out == {"agents": 1, "rendered": True, "full": True}, out


def test_kid_lip_flap_follows_her_voice_only():
    """她出声时小人叭叭嘴（dl-r18，2026-12-24 zhp：「他在说话的时候，那个小人，那个小孩能不能叭叭嘴呀？」）。
    改前：嘴 = 笑线竖着放大 1~2.8 倍，连描边一起是一团黑东西在涨缩，而且你的音量也驱动它。
    锁住：① 嘴是一张图形（上沿 = 笑线，下沿往下开），开多大 = --mo；② 描边不跟着缩放走（合着时和原来的笑线一样粗）；
    ③ --mo 只由她的声音来（分贝、跟她自己的峰值比），不再看你的音量和字幕；④ 减弱动效下钉在合着。"""
    html = _html()
    assert '<path class="ln mouth" d="M10.9 19.4q1.1 1 2.2 0v.3a1.1 2.4 0 0 1-2.2 0z"/>' in html
    assert (".dl-kid .mouth{fill:currentColor;vector-effect:non-scaling-stroke;stroke-width:1.75px;transform-box:fill-box;"
            "transform-origin:center top;transform:scaleX(calc(1 + var(--mo,0) * .2)) scaleY(calc(.185 + var(--mo,0) * .815))}") in html
    assert "scaleY(calc(1 + var(--lv) * 1.8))" not in html, "旧的「笑线竖着放大」还在：那是一团东西涨缩，不是嘴开合"
    assert "if(r2>1e-4)mdb=20*Math.log10(r2);" in html, "响度按分贝算"
    assert "clamp01((mdb-(moPeak-16))/16)" in html, "跟她这一阵子的峰值比"
    assert 'kid.style.setProperty("--mo",moT.toFixed(3));' in html
    assert "moT=reduced?0:" in html
    assert "const mouth=capText?Math.max(level,herLv*.8):herLv*.8;" not in html, "你的音量不再驱动嘴和身子"
    assert "const lift=herVoice?herLv*.8:0;" in html
    assert ".dl-kid .mouth{transform:scaleY(.185)!important}" in html, "减弱动效：嘴钉在合着（跟着 transform:none 就等于永远全开）"


def test_kid_eye_enlarges_in_place_on_stir():
    """她换一步时眼珠「睁大一下」是原地放大（dl-r19，2026-12-24 zhp：「动不动眼睛就往右下撇……眼珠子都离开他的脸了」）。
    改前：圆的缩放原点缺省在整张图的原点上——.stir 放大 1.3 倍时右眼被甩到脸心外 10.9px（脸半径 9px）、左眼掉到嘴边，300ms 后弹回。
    锁住：眼珠的缩放原点在它自己身上。"""
    html = _html()
    assert (".dl-kid .eye.open circle{fill:currentColor;stroke:none;transition:transform 140ms ease;"
            "transform-box:fill-box;transform-origin:center}") in html, "眼珠的缩放原点要在圆心"
    assert ".dl-kid.stir .eye.open circle{transform:translateY(-.6px) scale(1.3)}" in html

def test_pill_names_the_mode_without_zhong_and_idle_differs_from_listen():
    """状态牌只写档位名、待机与聆听各一色（2026-12-24 zhp：「上面是待机中，聆听，对话。我觉得调整为
    待机即可」+「待机和聆听，似乎颜色没区别。你看一下是否要调整色系」）。

    改前：待机档写「待机中」（同行其余三个都是裸档名）、和聆听共用 .sil 一类，实测浅深两套主题
    下背景/前景/描边三项逐字节相同——四态里有两态分不出来。锁住：
      ① 徽标文字 = 档位名本身；
      ② 聆听有自己的类 ear，待机仍是 sil，两档的像素颜色不许相同；
      ③ 状态色是恒定变量（不随配色方案变），浅深各一套；麦按钮的 sil/ear 同样分家。"""
    html = _html()
    pill = _fn_block(html, "function setVoiceStatePill(){")
    assert 'bd.textContent="待机";' in pill, "待机档的徽标要写「待机」，不带「中」"
    assert 'bd.textContent="待机中";' not in pill, "「待机中」还在"
    assert 'bd.classList.add("ear");' in pill and 'bd.classList.add("sil");' in pill, \
        "两档要各戴一个类（sil=待机 / ear=聆听）"
    # 颜色：语义变量分三色，浅深各一套
    assert "--st-run:" in html and "--st-ear:" in html and "--st-idle:" in html, "四态语义色没定义"
    assert "#recBadge.sil{background:color-mix(in srgb,var(--st-idle)" in html, "待机牌用 --st-idle"
    assert "#recBadge.ear{background:color-mix(in srgb,var(--st-ear)" in html, "聆听牌用 --st-ear"
    assert "8b7cf8" not in html.split("#recBadge{")[1].split("@keyframes")[0], \
        "状态牌还在用写死的紫色（那正是两档同色的来路）"
    assert "#micBtn.run.ear" in html and "#micBtn.ear" in html, "麦按钮的聆听也要分出来"
    # 麦克风的类跟状态牌同步（否则麦还是两档同色）
    silent_ui = _fn_block(html, "function setSilentUI(on,kws,persist){")
    assert 'b.classList.toggle("ear",_silentOn&&!_silentPersist);' in silent_ui, \
        "setSilentUI 没给麦按钮挂 ear（聆听时麦会留在待机的颜色上）"


def test_composer_row_is_four_icons_only():
    """dl-r20：输入框底下一行只留四个图标（收音状态 / 添加文件 / 视觉跟随 / 安全档位）。
    发送键左边的「聆听中 / 静默聆听」小条、麦克风后面的模式小字、右上角的视觉跟随钮都删了；
    安全档位只剩盾牌（档位名进悬停提示）；输入框边那只眼睛关着时必须是划线的那只。"""
    html = _html()
    assert 'id="asrChip"' not in html and "setAsrChip" not in html and "asrPulse" not in html
    assert "dl-mode" not in html and "modeEl" not in html and "MODE_TXT" not in html
    assert 'id="visionSw"' not in html and "visionSw" not in html
    assert '$("visionBtn").addEventListener("click",toggleVision);' in html
    assert '<span id="secPillTx">' not in html and "pcaret" not in html
    assert "#secPill{display:flex;align-items:center;justify-content:center;width:26px;height:26px;border-radius:50%;" in html
    assert 'pill.title="安全档位："+SEC_ZH[pol]+' in html
    assert "#secPill svg{width:15px;height:15px;flex-shrink:0}" in html
    # 视觉跟随的两只眼：没开藏睁眼那只、开了藏划线那只
    assert "#visionBtn svg#visionBtnOn{display:none!important}" in html and "#visionBtn.on svg.icoff{display:none!important}" in html


def test_rec_menu_check_sits_after_label():
    """dl-r21：收音菜单当前项的对勾排在文字后面的固定槽里，文字里不再拼「✓ 」——
    四行字站同一条线，切换只换对勾的显隐、不重写文字（zhp：「对勾能放在后面么，这样切换选项不移动文字」）。"""
    html = _html()
    assert '${it.cur?"✓ ":' not in html and 'lb.textContent=(cur?"✓ ":"")' not in html and "data-lb=" not in html
    assert '<span class="lb">${it.label}</span><span class="ck" aria-hidden="true">${IC_CHECK}</span></button>' in html
    assert 'class="rpop${it.cur?" cur":""}' in html      # 当前项的高亮底色照旧
    assert ".rpop .ck{width:14px;height:14px;margin-left:auto;flex-shrink:0;display:flex;align-items:center;justify-content:center;" in html
    assert ".rpop.cur .ck{opacity:1}" in html and ".rpop .ck svg{width:14px;height:14px}" in html
    i = html.index("function syncRecPopChecks(){")
    sync = html[i:html.index("\n}\n", i)]
    assert 'b.classList.toggle("cur",!!curOf[b.dataset.act]);' in sync and "textContent" not in sync, \
        "原地同步又去重写文字了（字会动）"


def test_composer_row_order_is_mic_vision_sec_attach():
    """dl-r22：输入框底行四个图标的顺序 = 收音状态 → 视觉状态 → 安全状态 → 添加文件，发送键在最右（zhp：「文件添加放到最右侧」）。"""
    html = _html()
    assert html.count('<div class="crow">') == 1
    row = html[html.index('<div class="crow">'):]
    row = row[:row.index('<button id="sendBtn"')]
    order = [row.index(x) for x in ('<div id="micWrap"', '<button id="visionBtn" ', '<div id="secWrap"', '<button id="attBtn" ', '<input id="attInput"')]
    assert order == sorted(order), "底行顺序变了：%s" % order


def _rule(html, head, end="}"):
    """从 head 开头的那条规则取到第一个 end 为止。"""
    i = html.index(head)
    return html[i:html.index(end, i)]


def test_settings_dialog_shares_the_instance_config_shell():
    """dl-r24：系统设置 / 配置指南的浮层外壳 = 实例配置弹窗那一套（zhp 2026-12-24：「这个设置。。有点太丑了。。
    你看实例配置就还好呀」）。上一版 dl-r23 让卡片躲页眉、图标栏单独亮着，结果是一张又矮又宽的卡片，
    压暗的页眉、亮着的图标栏、卡片三层深浅摞在一起。现在卡片和 #cfgDrawer 是同一张：
      ① 整窗一层淡压暗（色值同 #cfgBackdrop），宽高 / 圆角同 #cfgDrawer，窗口里居中、上下各留 14；
      ② 卡片不进图标栏：宽的上限 = 窗口宽 − 2 ×（图标栏宽 + 14）——壳画在三颗红绿灯（x 8~55、离顶 16）
         上的那一块永远碰不到（dl-r23 立的规矩，接着守）；
      ③ 图标栏看着一起压暗，但照常可点（zhp 2026-11-10「点具体对话应直接走过去，面板不该挡路」）：
         浮层本体不接点击，压暗画在不接点击的 ::before 上，接「点外面」的 ::after 从图标栏右缘起铺。"""
    html = _html()
    drawer = _rule(html[html.rindex("#cfgDrawer{width:min("):], "#cfgDrawer{width:min(")   # 最后一条才是现在生效的宽高
    m = re.search(r"width:min\((\d+)px,calc\(100vw - \d+px\)\);height:min\((\d+)px,calc\(100vh - (\d+)px\)\)", drawer)
    assert m, "实例配置弹窗的宽高规则变了，系统设置的卡片要跟着对：%s" % drawer[:120]
    w, h, gap = (int(x) for x in m.groups())      # gap = 窗口高 − 卡片高 的余量，上下平分
    pad = gap // 2
    assert pad * 2 == gap, gap
    rgba = re.search(r"background:(rgba\([\d,]+,\.\d+\))", _rule(html, "#cfgBackdrop{")).group(1)
    dim = "rgb(%s/%s)" % tuple(rgba[5:-1].replace(",", " ", 2).rsplit(",", 1))   # rgba(10,10,14,.34) → rgb(10 10 14/.34)
    radius = re.search(r"border-radius:(\d+px)", _rule(html, "#cfgDrawer{")).group(1)
    # 浮层本体：满窗、不接点击、上下各留 pad（卡片居中靠它）
    ov = _rule(html, "#sysOverlay{position:fixed;inset:0;z-index:41;")
    assert "background:none;pointer-events:none;padding:%dpx 0;" % pad in ov, ov
    # ① 压暗：整窗一层，画在不接点击的 ::before 上，只画这一处
    assert _rule(html, "#sysOverlay::before{") == '#sysOverlay::before{content:"";position:absolute;inset:0;background:%s' % dim
    assert html.count("background:%s" % dim) == 1
    # ③ 接「点外面」的是 ::after，从图标栏右缘起；图标栏展开时跟着挪；抽屉压在下面时铺满整窗
    assert _rule(html, "#sysOverlay::after{") == '#sysOverlay::after{content:"";position:absolute;inset:0;left:var(--rail-min);pointer-events:auto'
    assert 'body:not(.rail-min) #sysOverlay::after{left:var(--rail-full)}' in html
    assert html.count("#sysOverlay.dl-over-drawer::after{left:0}") == 1
    assert html.count("#sysOverlay::before{") == 2 and html.count("#sysOverlay::after{") == 2, "压暗 / 接点击各只定义一次（深色那一条另算）"
    # ① 卡片 = 实例配置那张：宽高同一套，窗口里居中、上下各留 pad，圆角同
    # ② 宽的上限带着图标栏宽：窗口不够宽 / 图标栏展开时按同一式子收窄，左沿至少在图标栏右缘外 pad
    card = ("width:min(%dpx,calc(100vw - (var(--rail-min) + %dpx)*2))!important;"
            "height:min(%dpx,calc(100vh - %dpx))!important;" % (w, pad, h, gap))
    assert html.count(card) == 1, card
    assert ('body:not(.rail-min) #sysOverlay>iframe{width:min(%dpx,calc(100vw - (var(--rail-full) + %dpx)*2))!important}' % (w, pad)) in html
    assert 'border:1px solid var(--edge)!important;border-radius:%s;background:var(--surface);' % radius in html
    # dl-r23 那套撤干净：不再让页眉，也不再「打开时量页眉下沿」
    for gone in ("--sys-top", "--band", "dl-r23", "calc(100vw - var(--rail-min) - 28px)", "rgb(35 31 25/.29)", "/* 卡片从页眉下沿起"):
        assert gone not in html, "dl-r23 的东西没撤干净：" + gone


def test_settings_page_follows_the_instance_config_dialog():
    """dl-r24：设置页里面照实例配置弹窗的排法（同一条 zhp 2026-12-24）。12-23 那层「纸面皮肤」是竖排图标导航 +
    一行大页标题，和实例配置（轻标题行、顶上横排下划线页签、内容占满）不是一套话。在那一层里就地改
    （<style id="dl-paper-settings">，不在后面再叠一层；别的会话给语音 / 模型 / 模块几页做的内部排版不动）：
      ① 标题行做轻（同 .dhead：min-height 52、padding 0 20、15 号 650、不带图标），关闭键靠右；
      ② 左侧竖排导航 → 顶上横排下划线页签（同 .cfgtabs / .ctab：一行不折、间距 18、下沿发丝线；
         选中 = 墨色 650 + 强调色下划线）；
      ③ 页里不再重复一行大页标题（页名在页签上）；
      ④ 内容占满、和页签左缘对齐（不再 680 居中）；用量方块固定四列。"""
    html = INDEX.with_name("settings.html").read_text(encoding="utf-8")
    a = html.index('<style id="dl-paper-settings">')
    layer = html[a:html.index("</style>", a)]
    assert layer.count("dl-r24") == 1, "这一层里没有 dl-r24 的改动（或写了两遍）"
    for rule in (
        ".syshead{gap:0;min-height:52px;box-sizing:border-box;padding:0 20px;background:transparent}",
        ".syshead>.pref-icon,.sysnavitem>.pref-icon{display:none}",
        ".syshead>#sysClose{margin-left:auto}",
        ".sysbody{flex-direction:column}",
        ".sysnavitem.on{color:var(--text);background:none;font-weight:650;border-bottom-color:var(--acc)}",
        ".syscontent{background:transparent;padding:3px 20px 15px;",
        ".sysStats{display:grid;grid-template-columns:repeat(4,minmax(0,1fr))}",
        ".syspage{width:100%;max-width:none;margin-inline:0;box-sizing:border-box}",
        '.syspage[data-sp="registry"]>div:first-child>div:first-child{display:none}',
    ):
        assert html.count(rule) == 1 and rule in layer, "这条规则应当正好一处、且在这一层里：%s（%d 处）" % (rule, html.count(rule))
    nav = _rule(layer, ".sysnav{")
    assert "flex-direction:row;flex-wrap:nowrap" in nav and "padding:0 20px;" in nav and "border-bottom:1px solid var(--hairline)" in nav, nav
    assert "border-bottom:2px solid transparent" in _rule(layer, ".sysnavitem{")
    # ② 页签和页一一对上（七个）；页签行在内容区上面
    tabs = re.findall(r'<button class="sysnavitem[^"]*" data-sp="([a-z]+)">', html)
    assert tabs == ["general", "models", "voice", "computer", "security", "modules", "registry"], tabs
    assert sorted(re.findall(r'<div[^>]*class="syspage"[^>]*data-sp="([a-z]+)"', html)) == sorted(tabs), "页签和页没对上"
    body = html[html.index('<div class="sysbody">'):]
    assert body.index('<div class="sysnav">') < body.index('<div class="syscontent">')
    # 旧的竖排导航 / 大页标题撤干净
    for gone in ("width:178px", ".sysnavitem.on::before{", ".sysnav::after{", ".syspage{width:100%;max-width:680px",
                 "clamp(20px,3vw,25px) !important"):
        assert gone not in html, "竖排导航 / 大页标题的旧规则还在：" + gone

def test_rail_plus_opens_one_menu_for_new_instance_and_new_group():
    """dl-r25：侧栏顶上那一行 = 展开开关（左）+「＋」（右）；点「＋」开一张小菜单：新增实例 / 新建群聊
    （zhp 2026-12-24：「展开状态下……把这个按钮放到展开收起那一行的最右侧……有个加号，加号下拉可选择是新增实例
    还是新建群聊」）。列表底下那两行「＋ 新增实例 / 新建群聊」撤了。收起态栏只有 60 宽、一行放不下两个 34，
    这一行拆开：开关留顶上，「＋」落到图标列表底下、系统设置上面（不跟列表滚），点开的是同一张菜单——
    原先收起时建不了群。
      ① 顶上一行 #railBar：开关和「＋」都是 34，两端对齐，样子同一套；
      ② 收起态的拆法 = 这一行自己不占位（display:contents），两个键各自参与侧栏的排；「收起只留头像」那条规则、
         「会话列表占满剩余高度」那条规则原样还在——后两条是这一刀自己踩过的坑：改一行注释漏了收尾符，
         下一条规则整条被吞进注释，「系统设置」就离开了窗口底部、首行上挪 2px；
      ③ 菜单只有这两项，分别走向导 / 建群小面板；小面板贴着「＋」开（原来写死在窗口左上角，离按钮老远）；
         点外面、Esc、切展开收起都会把菜单收掉；
      ④ 旧的两行按钮和它们的监听撤干净——不留会空指针的 $("btnNewTop")。"""
    html = _html()
    # ① ②
    for rule in (
        "#railBar{display:flex;align-items:center;justify-content:space-between;height:34px;margin:0 0 8px}",
        "#railPin,#railAdd{width:34px;height:34px;border:none;",
        "#railPin:hover,#railAdd:hover,#railAdd.on{",
        "body.rail-min #railBar{display:contents}",
        "body.rail-min #railAdd{order:1;margin:8px auto 2px}",
        "nav#side .sadd#btnSys{order:2}",
        "body.rail-min nav#side #convList .ci-main,body.rail-min nav#side #convList .tghead{display:none!important}",
        "#railScroll{flex:1 1 0;min-height:0;",
        "#railMenu[hidden]{display:none}",
        "#recPop,#railMenu,.vp-pop,.ulab-pop,#v2Tip{",      # 菜单的纸白小卡 + 软阴影走录音菜单同一条
    ):
        assert html.count(rule) == 1, "这条规则应当正好一处（现在 %d）：%s" % (html.count(rule), rule)
    assert "#railPin{width:34px" not in html, "开关自己那条规则没并进「开关 / ＋」这一条"
    # ③ 菜单只有这两项；两项各走各的（dl-r27：行改成开菜单时现装，两项装在 PLUS 这张清单里）
    inst = '{label:"新增实例",icon:avSvg("plus"),act:()=>{$("wizard").classList.add("on");$("wzName").focus();wzApplyTpl();}}'
    group = '{label:"新建群聊",icon:avSvg("users"),act:()=>openGroupWiz(add)},'
    assert html.count(inst) == 1 and html.count(group) == 1, "菜单项不是正好这两项"
    assert html.count("const PLUS=[") == 1 and html.count("menu.innerHTML=list.map(") == 1, "菜单行不是开的时候现装"
    assert html.count("async function openGroupWiz(anchor){") == 1 and html.count("function placeGroupWiz(anchor){") == 1
    assert "getBoundingClientRect" in _rule(html, "function placeGroupWiz(anchor){"), "小面板没有跟着触发它的「＋」定位"
    assert html.count("placeGroupWiz(anchor);") == 2, "小面板打开时贴一次、清单填进来再贴一次"
    for wire in (
        'const bar=document.createElement("div");bar.id="railBar";bar.append(pin,add);',
        "side.prepend(bar);",
        "document.body.append(menu);",        # 挂在 body 上：侧栏自己 overflow:hidden
        'add.addEventListener("click",e=>{e.stopPropagation();$("groupWiz").classList.remove("on");menu.hidden?openMenu(PLUS):closeMenu();});',
        'if(e.key==="Escape"){e.stopPropagation();const b=back;closeMenu();if(b&&b.isConnected)b.focus();return;}',
        'document.addEventListener("click",e=>{if(!menu.hidden&&!menu.contains(e.target)&&!add.contains(e.target))closeMenu();});',
        'pin.title=pinned?"收起成图标栏":"展开侧栏";closeMenu();',
    ):
        assert html.count(wire) == 1, "这处接线应当正好一处（现在 %d）：%s" % (html.count(wire), wire[:70])
    # 建群小面板的「点外面关」不再认旧按钮，改认菜单和「＋」（点菜单项那一一下不能把它又关上）
    assert '!e.target.closest("#railMenu,#railAdd"))w.classList.remove("on");' in html and 'e.target.id!=="btnNewGroup"' not in html
    # ④ 旧的两行撤干净
    for gone in ("btnNewTop", "btnNewGroup", "dl-new", "nav#side #newInstForm"):
        assert gone not in html, "旧按钮的东西没撤干净：" + gone

def test_instance_row_context_menu_is_chinese_and_offers_config_and_toggle():
    """dl-r27（zhp 2026-12-24：「列表栏的实例进行右键……只有实例配置吧……删除启用实例和停用实例吧，删除的话……
    我最好在实例里面去做」）：侧栏行右键从系统自带的英文菜单 Back / Reload 换成中文菜单——
      ① 实例行 = 实例配置 / 停用（启用）实例，按当前状态二选一；群聊行 = 群聊设置；空白处 = 「＋」那两项；
      ② 开关 / 系统设置这些键上右键不弹；侧栏里的输入框（建群面板的名字框）不拦，剪切复制粘贴照旧走系统菜单；
         侧栏外面（对话、输入框）一律不动——页面里接右键的地方只有三处（菜单自己 / 文档级收菜单 / 侧栏）；
      ③ 右键只对准那一行，不把当前实例切过去；「实例配置」在别的实例上 = 先切过去再开它的配置；
      ④ 启用 / 停用收成一个入口 setInstanceActive，配置里的开关和右键菜单走同一个口；
      ⑤ 菜单还是那一张（同一时刻页面上只有一份），Esc / Tab 收起时焦点回到开它的那一行。"""
    html = _html()
    # ① 三种落点
    assert 'if(c&&c.type==="direct"){const it=instances.find(i=>i.id===c.id)||{id:c.id};e.preventDefault();' in html
    for row in ('{label:"实例配置",icon:avSvg("cfg"),', '{label:"停用实例",icon:avSvg("pause"),', '{label:"启用实例",icon:avSvg("play"),'):
        assert html.count(row) == 1, "实例行的菜单项不对：" + row
    assert html.count('{label:"群聊设置",icon:avSvg("users"),') == 1
    assert 'it.active!==false?{label:"停用实例"' in html and ':({label:"启用实例"' not in html
    # ② 边界：输入框放行、按键不弹、只有侧栏接
    assert 'if(e.target.closest("input,textarea,[contenteditable]:not([contenteditable=\'false\'])"))return;' in html
    assert 'if(e.target.closest("button")&&!add.contains(e.target)){e.preventDefault();return;}' in html
    assert html.count('addEventListener("contextmenu"') == 3, "接右键的地方应当正好 3 处（菜单自己 / 文档级收菜单 / 侧栏）"
    assert 'side.addEventListener("contextmenu",e=>{' in html
    # ③ 不切实例：右键和 openMenu 之间没有 switch（只有「实例配置」那一下才切）
    rule = _rule(html, "  side.addEventListener(\"contextmenu\",e=>{", end="\n  });")
    assert "switchInstance" not in rule.split('label:"实例配置"')[0], "右键就把实例切走了"
    assert 'act:async()=>{if(selGroup||it.id!==selId)await switchInstance(it);openCfg();}' in html
    # ④ 启用 / 停用单入口
    assert html.count("async function setInstanceActive(id,want){") == 1
    assert html.count("if(!await setInstanceActive(selId,want)){e.target.checked=!want;cfgActiveStateText();}") == 1
    assert html.count('fetch("/api/employee/instances/"+id+"/active"') == 1, "停用请求应当只有一处（都在 setInstanceActive 里）"
    assert html.count('fetch("/api/employee/instances/"+selId+"/active"') == 0, "配置开关那支还留着自己发请求——没走同一个口"
    # ⑤ 一张菜单 + 焦点回去
    assert html.count("let items=[],back=null;") == 1 and html.count("const openMenu=(list,pos,from)=>{items=list;back=from||add;") == 1
    assert "function closeMenu(){if(menu.hidden)return;menu.hidden=true;back=null;" in html or "const closeMenu=()=>{if(menu.hidden)return;menu.hidden=true;back=null;" in html
    assert 'if(b&&b.isConnected)b.focus();return;}' in html
    # 菜单自己上面点右键：不收、也不弹系统菜单
    assert 'menu.addEventListener("contextmenu",e=>e.preventDefault());' in html
    assert 'document.addEventListener("contextmenu",e=>{if(!menu.hidden&&!menu.contains(e.target))closeMenu();},true);' in html



def test_drop_anywhere_and_open_attachments_with_system_app():
    """dl-r28（zhp 2026-12-24 两个需求）：
    ①「从文档拖拽文件到对话框里面，无法实现文档或图片……它要支持拖拽输入」——拖进来的要跟点「＋」
      选进来的一样。落点收全窗（一层提示 #dropVeil，拖文件进来才亮），松手进 addAttFiles（8 个上限、
      图片/视频各自体积档、预览芯片都在原处）；只认带文件的拖拽，纯文字/链接不拦；文件夹说一声。
      壳侧同一件事：Tauri 默认的拖拽处理会在 macOS 上把文件落窗接走（网页的 drop 根本不来），
      main.rs 的窗口构造里要关掉它（disable_drag_drop_handler）。
    ②「图片查看……最好用本地的预览打开，而不是你做的弹窗……我看了图片，我无法再看对话内容」——
      附件（图片缩略图 / 文件卡 / md 内联图）点了都走 POST /internal/voice/attachment_open 交给系统
      默认应用打开；页内灯箱整套退役（样式、六个函数、动画都不留），卡片上不再有会开 webview 标签页的
      href / target=_blank。"""
    html = _html()
    # ① 拖拽：整窗落点、同一条附件管线、只认文件
    assert "const zone=$(\"msgs\");" not in html and "msgsDrop" not in html, "拖拽落点还是只有消息区那一条"
    assert html.count('veil.id="dropVeil"') == 1 and html.count("#dropVeil{position:fixed;inset:0;z-index:") == 1
    assert 'const hasFiles=(e)=>{try{return !!(e.dataTransfer&&Array.prototype.indexOf.call(e.dataTransfer.types||[],"Files")>=0);}catch(_){return false;}};' in html
    drop = _rule(html, '  document.addEventListener("drop",(e)=>{', end="\n  });")
    assert "addAttFiles(files)" in drop, "松手没进点「＋」那条管线"
    assert "文件夹拖不进来" in drop, "文件夹应当明确说一声"
    assert "e.preventDefault();hide();" in drop
    # 撤掉的原件：不再有另一套上传/预览实现
    assert html.count("function addAttFiles(files){") == 1 and html.count("async function uploadAtt(a,instanceId){") == 1
    # 壳：Tauri 的拖拽处理关掉（macOS 上它把文件接走了，网页的 drop 不来）
    shell = (REPO / "mac-app" / "src" / "main.rs").read_text(encoding="utf-8")
    assert shell.count(".disable_drag_drop_handler()") == 1, "壳没关掉 Tauri 自带的拖拽处理（拖拽仍然不会落到页面上）"
    # ② 附件打开：一个口、交给系统应用
    assert html.count('"/internal/voice/attachment_open"') == 1, "打开附件的请求应当只有一处（_openAttLocal 里）"
    assert "function _openAttLocal(a){" in html and "function _bindAttOpen(root){" in html
    assert "function _attOf(el){return {attachment_id:el.dataset.aid||\"\",path:el.dataset.apath||\"\",instance:el.dataset.aiid||\"\"};}" in html
    # 灯箱整套退役：样式 / 动画 / 六个函数 / 状态一个不留
    for gone in ("class=\"lightbox\"", ".lightbox{position:fixed", "@keyframes lbIn", "@keyframes lbImg",
                 "function _lbOpen(list,idx){", "function _lbKey(e){", "function _lbZoom(v){",
                 "function _lbPaint(){", "function _lbClose(){", "_lbImgs", "_lbScale"):
        assert gone not in html, "灯箱的旧件还在：" + gone
    # 卡片不再自己开 webview 标签页（href / target=_blank），点了走统一绑定
    assert 'target="_blank" rel="noopener" title="${esc(name)}（点击' not in html
    assert 'a.href=hit.url' not in html, "md 内联图还挂着 href（点开会在窗口里开标签页）"
    assert 'a.setAttribute("data-att","1");   // 点了交给系统看图（dl-r28）' in html
    assert "_bindAttOpen(bub);" in html and "_bindAttOpen(grid);" in html
    # md 内联图带实例（attachment_open 的 instance 就是它）；渲染入口把 iid 传下去
    assert "function _mdImages(bub,atts,iid){" in html and "_mdImages(bub,atts,iid);" in html
    assert "_mdImages(bub,null,selId);_bindAttOpen(bub);" in html
    # 视频 / 音频仍留窗内播（点播放键不该弹出播放器）
    assert '<span class="attcard vid" data-name="${esc(name)}" data-url="${esc(u)}">' in html
    assert '<span class="attcard aud"><audio controls preload="metadata" src="${esc(u)}"></audio>' in html
