"""对话区的滚动规矩（2026-12-23 r12）：翻着聊天记录看时，新话不来拽视线（zhp：「理论上它应该跟微信一样丝滑」）。

页面测试 = 读页面文本：规矩本体在、原来 9 处无条件「滚到最底」都改走规矩、旧的三套「贴底」拆干净、
往前翻页有锚点、回到最新的三个入口在、「↓ 新消息」按钮挂在输入框那一栏里。"""
import re
from pathlib import Path

PAGE = Path(__file__).resolve().parents[1] / "interfaces/web/app-shell/index.html"


def _page() -> str:
    return PAGE.read_text(encoding="utf-8")


def _policy(text: str) -> str:
    start = text.index("/* ═══ 对话区的滚动规矩")
    return text[start:text.index("function selectMainTab(name){", start)]


def test_policy_body_carries_the_rules():
    policy = _policy(_page())
    for needle in (
        "const MSGS_STICK_PX=48;",                 # 在不在底部只认上次滚动停在哪
        'msgsEl.addEventListener("scroll"',
        "new ResizeObserver(",                      # 消息区自己变高变矮：贴底的继续贴底
        "function msgsFollow(){",                  # 新内容落地之后
        "function msgsJump(){",                    # 回到最新
        "function msgsAnchor(){", "function msgsRestore(a){",   # 动上方结构前后包一层
    ):
        assert needle in policy, needle


def test_no_unconditional_scroll_to_bottom_outside_the_policy():
    text = _page()
    hits = [m.start() for m in re.finditer(r"msgsEl\.scrollTop\s*=\s*msgsEl\.scrollHeight", text)]
    start = text.index("/* ═══ 对话区的滚动规矩")
    end = text.index("function selectMainTab(name){", start)
    assert hits, "规矩本体里得有贴底的那一下"
    strays = [text.count("\n", 0, h) + 1 for h in hits if not start < h < end]
    assert not strays, f"规矩本体之外还有无条件滚到底：行 {strays}"
    for leftover in ("stickUntil", "m.scrollTop=m.scrollHeight", "M.scrollTop=M.scrollHeight", "<120;"):
        assert leftover not in text, f"旧的「贴底」没拆干净：{leftover}"


def test_every_landed_message_follows_the_policy():
    text = _page()
    # 我的话 / 静默引用块 / TA 的话 / 系统行 / markdown 流式 / 逐句流式 / 被打断标记 / 认领投影行 / 全文收拢
    assert text.count("msgsFollow();") == 9


def test_back_to_latest_at_the_three_entry_points():
    text = _page()
    assert text.count("msgsJump();") == 3   # 打字发出一条 / 换会话与首次打开 / 进群房
    send = text.index("async function sendText(){")
    assert "msgsJump();" in text[send:text.index('if(selGroup){', send)]


def test_older_history_keeps_the_row_you_are_reading():
    text = _page()
    body = text[text.index("function renderOlderHist(){"):text.index("async function loadHistory(){")]
    assert body.index("msgsAnchor()") < body.index("for(const it of batch)_histMsgEl(it);") < body.index("msgsRestore(anchor);")


def test_new_messages_button_floats_on_the_composer_and_starts_hidden():
    text = _page()
    at = text.index('<button type="button" id="msgsNew" hidden')
    assert text.index("<footer>") < at < text.index("</footer>")
    assert "#msgsNew[hidden]{display:none}" in text and "#msgsNew{position:absolute;" in text
    assert 'b.hidden=!(_msgsNewOn&&!_msgsStick);' in _policy(text)
