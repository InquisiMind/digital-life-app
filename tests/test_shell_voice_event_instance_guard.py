"""壳前端语音事件多实例归属护栏（2026-11-11 zhp"小满说话、小力窗口渲染小满输出"串台实锤）。

机制：语音会话绑定实例与当前视图解耦（切视图不动语音，switchInstance 既定设计），
但 ws.onmessage / 壳 v-ev 两个入口把会话事件无条件 dispatchVoiceEvent——渲染归属
=当前选中实例（addAgentMsg 用 selId 查名），于是 A 说话、B 的窗口渲染 A 的输出。
引擎读侧无责（channel_history 实测实例隔离；写侧落账各归各库）。

契约：
  1. 两个事件入口（ws.onmessage、TAURI v-ev）都过 voiceEvForView 护栏；
  2. 护栏判据=绑定实例（壳 voiceBoundInst / 浏览器 ws._inst）≠ 当前 selId 时，
     非 CONTROL 类事件不上屏；控制类（hello/stopped/evicted/error 等）放行，
     会话生命周期（挂断复位、被踢收手）不受视图影响；
  3. connectWS 必须把握手实例落档 ws._inst（护栏浏览器模式判据，此前恒缺）；
  4. loadHistory 切实例必须重置 histChAfter（id=各实例库自增序列，跨实例沿用
     旧游标会永久过滤新落账=消息不上屏，15:10:11 日志 after=1453 实锤）。
"""
from __future__ import annotations

import re
import subprocess
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
INDEX = REPO / "interfaces" / "web" / "app-shell" / "index.html"


def _html() -> str:
    return INDEX.read_text(encoding="utf-8")


def test_inline_js_syntax_intact():
    """改动落在内联脚本里：全块 node --check 防弯引号级语法炸弹（同 tests-ui ①静态关）。"""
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


def test_voice_event_guard_exists_at_both_entries():
    html = _html()
    assert "function voiceEvForView(" in html, "缺护栏函数 voiceEvForView"
    entries = html.count("if(!voiceEvForView(m))return;")
    assert entries >= 2, f"两个事件入口（ws.onmessage / v-ev）都须过护栏，现仅 {entries} 处"


def test_guard_allowlist_keeps_lifecycle_events():
    """控制类放行：stopped/evicted/error 是挂断复位与被踢收手的唯一通道，不能被护栏吞掉。"""
    m = re.search(r"VOICE_CTRL_EVTS=new Set\(\[([^\]]*)\]\)", _html())
    assert m, "缺 VOICE_CTRL_EVTS 白名单"
    for ev in ("hello", "stopped", "evicted", "error"):
        assert f'"{ev}"' in m.group(1), f"控制事件 {ev} 必须在白名单"


def test_connect_ws_records_bound_instance():
    html = _html()
    assert re.search(r"ws\._inst=selId", html), "connectWS 须落档 ws._inst（浏览器模式护栏判据）"


def test_load_history_resets_cursor_per_instance():
    """切实例必须重置 histChAfter：id 是各实例库自增序列，跨实例沿用=永久过滤。"""
    html = _html()
    m = re.search(r"async function loadHistory\(\)\{.*?\n", html, re.S)
    assert m, "缺 loadHistory"
    body = html[m.start():m.start() + 600]
    assert "histChAfter=0" in body, "loadHistory 未重置 histChAfter（跨实例游标污染）"
