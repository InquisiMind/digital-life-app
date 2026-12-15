"""召回信号净化与装配回归（2026-12-09 P1/P1.5 落地）。

覆盖 domain.memory.memory.recall.unified.signal 四件事：
- strip_envelope：真实注册表模板反向剥离（净文本 + 事件类型）、未匹配回退、
  纯元数据信封净文本≈空、实例覆写模板注册
- render_tool_intent / sanitize_tool_result：JSON 骨架剥离
- build_recall_signals：role 白名单、信封剥离后过闸、工具信号 0.7/0.5、
  静默清单、INFO 观测日志
- 写入端：index_conversations 落库 text 不带唤醒信封样板
  （假向量接口 fixture 同 test_memory_vector_index_consistency.py）
"""

from __future__ import annotations

import json
import sqlite3
import string
import time
from pathlib import Path
from typing import Any

import pytest

from domain.memory.memory.recall.unified import signal as sig


# ──────────────────── 测试用生产形态信封 ────────────────────


def _render(template: str, ctx: dict[str, Any]) -> str:
    """SafeFormatter 同款渲染（heartbeat._render_template 的测试副本）。"""
    out: list[str] = []
    for lit, field, _spec, _conv in string.Formatter().parse(template):
        out.append(lit or "")
        if field:
            out.append(str(ctx.get(field, "")))
    return "".join(out)


def _wake_envelope(text: str) -> str:
    """用真实注册表模板 + heartbeat wrapper 头尾拼出生产形态的唤醒 user 消息。"""
    from domain.lifecycle.event_registry import resolve_prompt_template

    base = _render(resolve_prompt_template("message") or "", {
        "chat_id": "6891234", "sender_name": "浩普", "sender_id": "wx_haopu",
        "text": text, "spoken_delay_block": "", "attachments_block": "",
    })
    return "\n\n".join([
        "## ── ↓ 当下事件 ↓ ──",
        "⏰ 当前时间：2026-12-09 15:00",
        "\n### 唤醒原因\n\n" + base,
        "── /当下事件 ──",
    ])


# ──────────────────── strip_envelope ────────────────────


def test_strip_envelope_extracts_human_text_from_real_message_template() -> None:
    env = _wake_envelope("帮我把这份报价单发给客户")
    net, tid = sig.strip_envelope(env)
    assert net == "帮我把这份报价单发给客户"
    assert tid == "message"
    assert "💬" not in net and "窗口：" not in net and "当下事件" not in net


def test_strip_envelope_keeps_multiline_human_text() -> None:
    env = _wake_envelope("第一行诉求\n第二行补充细节")
    net, tid = sig.strip_envelope(env)
    assert net == "第一行诉求\n第二行补充细节" and tid == "message"


def test_strip_envelope_unknown_text_falls_back_verbatim() -> None:
    text = "这就是一句普通的话，没有任何信封结构。"
    net, tid = sig.strip_envelope(text)
    assert (net, tid) == (text, None)


def test_strip_envelope_metadata_envelope_yields_empty_net() -> None:
    """纯元数据信封（initiative）：净文本≈空，交给调用方长度闸滤掉。"""
    from domain.lifecycle.event_registry import resolve_prompt_template

    env = _render(resolve_prompt_template("initiative") or "",
                  {"hours_idle": "3"})
    net, tid = sig.strip_envelope(env)
    assert tid == "initiative"
    assert "主动推进" not in net
    assert len(net.strip()) < 8, "净文本应短到过不了 8 字闸"


def test_strip_envelope_tolerates_empty_and_non_string() -> None:
    assert sig.strip_envelope("") == ("", None)
    assert sig.strip_envelope(None) == ("", None)
    net, tid = sig.strip_envelope("   ")
    assert net == "   " and tid is None


def test_register_template_covers_instance_overrides() -> None:
    """heartbeat 实例覆写模板不在出厂注册表 → 注册后才能剥。"""
    custom = "📩 私信来了。\n发送者：{sender}\n正文：{body}\n{extra_block}"
    sig.register_template(custom, "message_custom")
    try:
        env = _render(custom, {"sender": "浩普", "body": "帮我看下服务器日志", "extra_block": ""})
        net, tid = sig.strip_envelope(env)
        assert net == "帮我看下服务器日志" and tid == "message_custom"
        # 幂等：重复注册不炸
        sig.register_template(custom, "message_custom")
    finally:
        sig._TEMPLATE_TYPE.pop(custom, None)
        sig._REGEX_CACHE.pop(custom, None)


# ────────────── 改措辞自适应（zhp 2026-12-11："模板变更之后不会自适应么"）──────────────


def test_template_history_survives_wording_change(tmp_path: Path,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    """第一层：见过的措辞自动进历史文件——换措辞重启后，旧记录仍剥得掉。

    模拟顺序：v1 注册 → 写进历史 → 清空内存表（=重启）→ 只从历史里恢复 →
    v1 的记录照样剥出原话。
    """
    v1 = "🆕 来消息叻。\n窗口：{chat_id}\n发言：{sender_name}：{text}"
    monkeypatch.setattr(sig, "_history_path", lambda: tmp_path / "data/h.json")
    (tmp_path / "apps").mkdir()  # 让 _remember_templates 认为实例目录存在
    sig.register_template(v1, "message")
    try:
        assert v1 in sig._load_template_history()
        # 重启：内存清空，只剩历史文件
        sig._TEMPLATE_TYPE.clear()
        sig._REGEX_CACHE.clear()
        sig._load_template_history.__globals__["_TEMPLATES_LOADED"] = False
        sig._load_registry_templates()
        env = _render(v1, {"chat_id": "c1", "sender_name": "zhp", "text": "在吗"})
        assert sig.strip_envelope(env) == ("在吗", "message")
    finally:
        sig._TEMPLATE_TYPE.pop(v1, None)
        sig._REGEX_CACHE.pop(v1, None)


def test_unseen_wording_stripped_by_message_skeleton() -> None:
    """第二层：从没见过的措辞（刚改 yaml、还没进历史）按骨架认——
    "图标行 + 窗口行 + 发言行"，发言正文在最后一个"发送人："之后。"""
    never_seen = "📨 来信了～\n窗口：#home\n发言：老婆（wx_w）：晚上回来吃饭吗\n"
    net, tid = sig.strip_envelope(never_seen)
    assert net == "晚上回来吃饭吗"
    assert tid is None  # 骨架层不知道事件类型（模板层才知道）


def test_message_skeleton_does_not_strip_plain_speech() -> None:
    """骨架层不能误伤普通话（没有图标行/发言行就不认）。"""
    plain = "今天天气不错，出去走走吧。"
    assert sig.strip_envelope(plain) == (plain, None)
    # 有图标行但没有发言行 → 不认（避免把带 emoji 的普通聊天剥掉）
    emoji_chat = "💬 我觉得这个方案可以"
    assert sig.strip_envelope(emoji_chat) == (emoji_chat, None)


# ──────────────────── 工具信号 ────────────────────


def test_render_tool_intent_strips_json_skeleton() -> None:
    calls = [{
        "id": "call_1", "type": "function",
        "function": {"name": "send_message",
                     "arguments": json.dumps({"channel": "email", "text": "发送报价单给客户"}, ensure_ascii=False)},
    }]
    intent = sig.render_tool_intent(calls)
    assert intent is not None
    assert "send_message" in intent and "发送报价单给客户" in intent
    assert "{" not in intent and "channel" not in intent, "schema 骨架不得残留"


def test_render_tool_intent_survives_garbage_arguments() -> None:
    calls = [{"function": {"name": "terminal", "arguments": "{not-json"}}]
    assert sig.render_tool_intent(calls) == "调用 terminal"
    assert sig.render_tool_intent("not-a-list") is None
    assert sig.render_tool_intent([]) is None


def test_sanitize_tool_result_extracts_values_and_caps() -> None:
    out = sig.sanitize_tool_result("send_message",
                                   json.dumps({"ok": True, "error": "SMTP auth 535 认证错误"}, ensure_ascii=False))
    assert out is not None
    assert "send_message 返回" in out and "SMTP auth 535" in out
    assert "{" not in out

    long = sig.sanitize_tool_result("t", "x" * 500)
    assert long is not None and len(long) <= 200

    assert sig.sanitize_tool_result("t", None) is None
    assert sig.sanitize_tool_result("t", "{}") is None or "{" not in (sig.sanitize_tool_result("t", "{}") or "")


# ──────────────────── build_recall_signals ────────────────────


def test_build_signals_whitelist_and_weights() -> None:
    long_reason = "把报价单邮件发给客户，用 send_message 通道发送并确认回执"  # ≥30 字闸
    messages = [
        {"role": "system", "content": "你是小满，这是很长的系统提示词内容一定要被跳过才行"},  # 白名单外
        {"role": "user", "content": _wake_envelope("帮我把这份报价单发给客户")},       # 信封剥净 + 1.0
        {"role": "assistant", "content": None, "reasoning_content": long_reason,
         "tool_calls": [{"function": {"name": "send_message",
                                      "arguments": json.dumps({"text": "邮件发送报价单给客户"}, ensure_ascii=False)}}]},
        {"role": "tool", "name": "send_message",
         "content": json.dumps({"ok": False, "error": "SMTP auth 535"}, ensure_ascii=False)},
    ]
    queries = sig.build_recall_signals(messages, quiet_tools=set())

    weights = {w for _, w in queries}
    assert weights == {1.0, 0.8, 0.7, 0.5}, f"四类信号权重齐: {queries}"
    by_weight = {w: t for t, w in queries}
    assert by_weight[1.0] == "帮我把这份报价单发给客户", "信封必须剥净再入 query"
    assert long_reason in by_weight[0.8]
    assert "send_message" in by_weight[0.7] and "邮件发送报价单给客户" in by_weight[0.7]
    assert "SMTP auth 535" in by_weight[0.5]
    assert all("你是小满" not in t for t, _ in queries), "system 不得混进 query"


def test_build_signals_gates_and_quiet_tools() -> None:
    messages = [
        {"role": "user", "content": _wake_envelope("在吗")},                      # <8 字闸
        {"role": "tool", "name": "rest", "content": "已休息"},                    # 静默清单
        {"role": "tool", "name": "terminal", "content": "ls -la 输出一堆文件"},    # 正常入
    ]
    queries = sig.build_recall_signals(messages, quiet_tools={"rest"})
    assert queries == [("terminal 返回：ls -la 输出一堆文件", 0.5)]


def test_build_signals_emits_observation_log(caplog: pytest.LogCaptureFixture) -> None:
    messages = [{"role": "user", "content": _wake_envelope("帮我把这份报价单发给客户")}]
    with caplog.at_level("INFO", logger="domain.memory.recall.unified.signal"):
        sig.build_recall_signals(messages, quiet_tools=set())
    infos = [r.getMessage() for r in caplog.records if "recall signals" in r.getMessage()]
    assert infos and "user=1" in infos[0] and "envelopes_stripped=1" in infos[0]


# ──────────────────── 写入端：index_conversations 信封剥离 ────────────────────

DIM = 16


class _FakeResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *exc: Any) -> None:
        return None


@pytest.fixture
def vec_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """隔离实例库 + 假向量接口（只替换 HTTP 一层，准入/落账走真实代码）。"""
    instance_dir = tmp_path / "apps" / "inst-signal"
    (instance_dir / "data" / "memories").mkdir(parents=True)
    import infrastructure.config as cfg
    import urllib.request

    monkeypatch.setenv("DIGITAL_LIFE_INSTANCE_ID", "inst-signal")
    monkeypatch.setattr(cfg, "get_instance_dir", lambda iid=None: instance_dir)

    import domain.memory.memory.recall.vector as vec

    def _fake_provider(req: Any, timeout: int = 0) -> _FakeResponse:
        texts = json.loads(req.data.decode("utf-8"))["input"]
        data = [{"index": i, "embedding": [1.0] * DIM} for i in range(len(texts))]
        return _FakeResponse({"data": data})

    vec._INDEX_DIM_CACHE.clear()
    vec._INDEX_DIM_PERSISTED.clear()
    monkeypatch.setattr(vec, "_get_api_key", lambda: "test-key")
    monkeypatch.setattr(
        vec, "_embed_cfg", lambda: ("test-embedding", "https://example.invalid/v1/embeddings")
    )
    monkeypatch.setattr(urllib.request, "urlopen", _fake_provider)
    yield {"vec": vec, "dir": instance_dir}
    vec._INDEX_DIM_CACHE.clear()
    vec._INDEX_DIM_PERSISTED.clear()


def test_index_conversations_skips_user_rows_with_ledger(
    vec_store: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """写入分离（zhp 2026-12-11「开始」退役原话臂第一步）：user 行=外部信号，
    不再入库；assistant 结论行照常入库。漏斗账 drop_user_signal 可读。"""
    from domain.memory.memory.summaries import consolidation_runtime as cr

    human = ("主人交代一件事：把本周的数据拉取进展整理成文档，包含每天拉取的条数和份数，"
             "并在文档末尾附上每一天的明细表格和异常说明，方便会上直接过一遍，"
             "明天上午开会前发到项目群，文档命名按项目周报模板来。")
    assert len(human) >= 80
    envelope_row = _wake_envelope(human)
    assistant_conclusion = (
        "结论：本周数据拉取共 7 天、合计 43 份文件，其中第 3 天缺 2 份已补齐，"
        "第 5 天的异常说明写在文档末尾的附表里，整份周报已按模板命名并发出，"
        "项目群里已确认收到，无遗留待办事项，下周一重新开始新一周的统计。")

    state_path = vec_store["dir"] / "data" / "state.db"
    db = sqlite3.connect(str(state_path))
    db.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY)")
    db.execute(
        "CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT, "
        "timestamp REAL)"
    )
    db.execute("INSERT INTO sessions (id) VALUES ('sess-signal')")
    base = time.time() - 300
    db.execute("INSERT INTO messages (session_id, role, content, timestamp) VALUES (?, ?, ?, ?)",
               ("sess-signal", "user", envelope_row, base + 1))
    db.execute("INSERT INTO messages (session_id, role, content, timestamp) VALUES (?, ?, ?, ?)",
               ("sess-signal", "user", human, base + 2))
    db.execute("INSERT INTO messages (session_id, role, content, timestamp) VALUES (?, ?, ?, ?)",
               ("sess-signal", "assistant", assistant_conclusion, base + 3))
    db.commit()
    db.close()
    monkeypatch.setattr(cr, "get_runtime_state_db_path", lambda: state_path)

    with caplog.at_level("INFO", logger="domain.memory.summaries.consolidation"):
        written = cr.index_conversations(max_age_hours=1.0)

    assert written == 1, "只有 assistant 结论行入库"
    vec = vec_store["vec"]
    conn = vec._get_db()
    try:
        rows = conn.execute("SELECT text FROM chunks WHERE source='conversation'").fetchall()
    finally:
        conn.close()
    assert len(rows) == 1
    assert "把本周的数据拉取进展" not in rows[0]["text"], "user 原话不得入库"
    assert "结论：本周数据拉取共 7 天" in rows[0]["text"]
    line = [r.getMessage() for r in caplog.records
            if "conversation index funnel" in r.getMessage()][-1]
    assert "drop_user_signal=2" in line and "written=1" in line


# ──────────────────── 结构化锚点信封（2026-12-10 傍晚补）────────────────────


def _silent_block(trigger: str, bg_lines: list[str]) -> str:
    """按 voice/silent.py WakeSummary 的拼接形态造静默期收集块。"""
    parts = ["（你刚从静默期返回——以下是你静默期间安静收集的背景，"
             "以及紧接触发句的当前情况。）"]
    parts.append("[背景]\n" + "\n".join(bg_lines))
    parts.append("[当前情况]")
    parts.append(f"[11:41] {trigger}（←触发句）")
    return "\n".join(parts)


def test_strip_envelope_anchored_silent_block() -> None:
    block = _silent_block("你在吗", ["[11:35] 说话人：浩普：帮我把周报模板发群里"])
    net, _etype = sig.strip_envelope(block)
    assert "你刚从静默期返回" not in net
    assert "get_silent_log" not in net
    assert "[背景]" not in net and "[当前情况]" not in net
    assert "（←触发句）" not in net
    assert "帮我把周报模板发群里" in net
    assert "你在吗" in net
    assert not net.startswith("[11:41]"), "触发行的时间戳前缀应剥掉"


def test_strip_envelope_anchored_inject_notice() -> None:
    body = ("💬 新消息来自微信窗口「产品讨论群」：\n\n"
            "浩普：晚上把评测集补完")
    text = ("[#5481 · 新消息到达 - 会话中途注入]\n"
            "⏰ 当前时间：2026-12-10 14:20\n"
            f"{body}\n"
            "> 注：消息已自动标记为已读，不强制即时回复。")
    net, _etype = sig.strip_envelope(text)
    assert "新消息到达" not in net.split("💬")[0] or "💬" in net
    assert "新消息到达 - 会话中途注入" not in net
    assert "⏰ 当前时间" not in net
    assert "已自动标记为已读" not in net
    assert "晚上把评测集补完" in net


def test_strip_envelope_anchored_miss_falls_back_verbatim() -> None:
    human = "浩普：明天上午十点开会，带上周的数据。" * 3
    net, _etype = sig.strip_envelope(human)
    assert net == human and _etype is None


def test_index_conversations_emits_funnel_ledger(
    vec_store: dict[str, Any], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """写入账：每轮索引留一条可查计数（读/剥/各闸拦/落库）。"""
    from domain.memory.memory.summaries import consolidation_runtime as cr

    human = ("主人交代一件事：把本周的数据拉取进展整理成文档，包含每天拉取的条数和份数，"
             "并在文档末尾附上每一天的明细表格和异常说明，方便会上直接过一遍，"
             "明天上午开会前发到项目群，文档命名按项目周报模板来。")
    state_path = vec_store["dir"] / "data" / "state.db"
    db = sqlite3.connect(str(state_path))
    db.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY)")
    db.execute(
        "CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT, "
        "timestamp REAL)"
    )
    db.execute("INSERT INTO sessions (id) VALUES ('sess-funnel')")
    base = time.time() - 300
    rows = [
        ("sess-funnel", "user", "好的", base + 1),                    # <5 字（user 行本轮起只计 drop_user_signal）
        ("sess-funnel", "user", "嗯帮我看看那个那个事情咋样了", base + 2),   # user 信号
        ("sess-funnel", "user", _wake_envelope(human), base + 3),     # user 信号（信封）
        ("sess-funnel", "assistant",
         "让我看看当前的进展如何，先把上周的记录都翻出来对照一遍，再检查每一个环节的时间戳和输出文件，确认没有遗漏任何一处细节，顺手把异常项也标出来，全部核对无误之后再向你汇报结果", base + 4),  # 过程话闸（≥80 才能走到过程闸）
        ("sess-funnel", "user", human, base + 5),                     # user 信号
        ("sess-funnel", "assistant",
         "结论：本周数据拉取共 7 天、合计 43 份文件，其中第 3 天缺 2 份已补齐，"
         "第 5 天的异常说明写在文档末尾的附表里，整份周报已按模板命名并发出，"
         "项目群里已确认收到，无遗留待办事项，下周一重新开始新一周的统计。", base + 6),  # 结论行入库
    ]
    for r in rows:
        db.execute("INSERT INTO messages (session_id, role, content, timestamp) VALUES (?,?,?,?)", r)
    db.commit()
    db.close()
    monkeypatch.setattr(cr, "get_runtime_state_db_path", lambda: state_path)

    with caplog.at_level("INFO", logger="domain.memory.summaries.consolidation"):
        written = cr.index_conversations(max_age_hours=1.0)

    assert written == 1, "user 行退役后只有 assistant 结论行入库"
    ledgers = [r.getMessage() for r in caplog.records if "conversation index funnel" in r.getMessage()]
    assert ledgers, "漏斗账 INFO 必须存在"
    line = ledgers[-1]
    assert "read=6" in line and "written=1" in line
    # <5 字暗闸仍在 user 分流之前（"好的"计 drop_lt5），其余 user 行计信号分流
    assert "drop_lt5=1" in line
    assert "drop_user_signal=3" in line, "user 行按写入分离计数（不被质量闸分类）"
    assert "drop_assist_process=1" in line


# ───────────── 用户净发言提取（refiner/restater 钩子共用，2026-12-10 晚）─────────────

def test_extract_user_net_lines_skips_boilerplate_opener() -> None:
    """线上实案：钩子原前缀黑名单抓到的是会话开场样板行（62 字符），
    30/69 次 refiner 上下文全是它。修后样板行剥壳即空、被淘汰。"""
    from domain.memory.memory.recall.unified.signal import extract_user_net_lines

    msgs = [
        {"role": "user", "content": "（会话开场：以下先是我的稳定背景快照——技能/工具/日程/待办等系统注入，不用逐条回应；待处理的事件在最后。）"},
        {"role": "assistant", "content": "好。"},
    ]
    assert extract_user_net_lines(msgs) == []


def test_extract_user_net_lines_peels_voice_event() -> None:
    """语音唤醒行：剥壳→说话人前缀→只留真话；纯静音标记（哼/嗯）不触发。"""
    from domain.memory.memory.recall.unified.signal import extract_user_net_lines

    long_voice = (
        "## ── ↓ 当下事件 ↓ ──\n\n⏰ 当前时间：2026-12-10 11:51 Thursday\n\n"
        "### 唤醒原因\n\n👁️ 语音消息（点名/对话延续）。\n"
        "我的听觉信号：说话人：是你要看他，我，可我唤醒他那一句，那一附近的对话，"
        "他有一次发送消息发送失败了，你看看这个是啥？小满这个我不是跟你说"
    )
    out = extract_user_net_lines([{"role": "user", "content": long_voice}])
    assert out and out[0].startswith("是你要看他")
    assert "说话人：" not in out[0] and "当前时间" not in out[0]

    noise = (
        "## ── ↓ 当下事件 ↓ ──\n\n⏰ 当前时间：2026-12-10 22:14 Thursday\n\n"
        "### 唤醒原因\n\n👁️ 语音消息（点名/对话延续）。\n"
        "我的听觉信号：（你刚从静默期返回——以下是你静默期间安静收集的背景，"
        "以及紧接触发句的当前情况。）\n[背景]\n[22:14] 说话人：哼\n"
        "[当前情况]\n[22:14] 说话人：小满（←触发句）"
    )
    assert extract_user_net_lines([{"role": "user", "content": noise}]) == []


def test_extract_user_net_lines_mid_session_inject_and_plain_text() -> None:
    """中途注入块："发言：对方（zhp）：你先休息" → 只留"你先休息"；
    普通打字原文原样返回（不过 8 字闸，钩子侧短句也有判断价值）。"""
    from domain.memory.memory.recall.unified.signal import extract_user_net_lines

    inject = (
        "[#5437 · 新消息到达 - 会话中途注入]\n\n⏰ 当前时间：2026-12-10 11:53 Thursday\n"
        "💬 新消息（私聊）。\n窗口：customer:zhp_voice（私聊）\n"
        "发言：对方（zhp）：你先休息\n> 注：消息已自动标记为已读，不强制即时回复。"
    )
    out = extract_user_net_lines([{"role": "user", "content": inject}])
    assert out == ["你先休息"]

    plain = [{"role": "user", "content": "把这句删掉"},
             {"role": "assistant", "content": "好"}]
    assert extract_user_net_lines(plain) == ["把这句删掉"]


def test_extract_user_net_lines_order_and_dedup() -> None:
    """多行按时间正序返回；同句回灌重复只留一次。"""
    from domain.memory.memory.recall.unified.signal import extract_user_net_lines

    msgs = [
        {"role": "user", "content": "第一句话请记下来"},
        {"role": "assistant", "content": "好。"},
        {"role": "user", "content": "第二句话也要记住"},
        {"role": "assistant", "content": "行。"},
    ]
    out = extract_user_net_lines(msgs, limit=2)
    assert out == ["第一句话请记下来", "第二句话也要记住"]
