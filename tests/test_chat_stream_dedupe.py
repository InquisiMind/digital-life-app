"""chat_stream 流水注入（2026-12-02 建，**2026-12-24 语义重定**）。

2026-12-24 zhp 五条验收（改前是 12-02 的「会话域一次性 + 会话边界」）：
  1. 每次唤醒都刷新本通道流水（不再同 session 只引导一次）；
  2. 必须包含本次会话内（T0 之后）双方的话（不再按会话开始时刻切掉）；
  3. 贴在最新一条事件上方（块 append 在 prev_history 尾、事件最后拼）；
  4. 去重按通道维度（账本 key 仍是 chat-stream:{chat_id}）；
  5. 不与事件重复同一条消息（事件自己带进来的那几句用文本键精确排）。

旧行为被这批测试显式判死：`test_continuation_skips_block` 当年锁的是
「续轮整块跳过」——那正是「她不知道自己刚说过什么」的病灶。
"""
import pytest

from domain.lifecycle import heartbeat as _hb
from domain.lifecycle import scheduler as sched


@pytest.fixture(autouse=True)
def _clear_window_memo():
    _hb._WINDOW_INJECTED.clear()
    yield
    _hb._WINDOW_INJECTED.clear()


def _msgs():
    return [
        {"sender_name": "浩普", "text": "对比一下另外两个效果", "created_at": "2026-12-02T18:54:50+08:00"},
        {"sender_name": "小满", "text": "在呢在呢，优化啥了", "created_at": "2026-12-02T18:54:55+08:00"},
        {"sender_name": "浩普", "text": "说话", "created_at": "2026-12-02T18:55:10+08:00"},
    ]


@pytest.fixture
def env(monkeypatch):
    """流水取数打桩；display_name 固定便于锚点断言。"""
    calls = {"fetch": [], "start": []}
    monkeypatch.setattr(sched, "_fetch_stream_msgs", lambda chat_id, *, limit=10,
                        created_before=0.0, exclude_texts=None: (
        calls["fetch"].append((chat_id, created_before)) or _msgs()))
    monkeypatch.setattr(sched, "_session_started_at",
                        lambda sid: (calls["start"].append(sid) or 0.0))
    monkeypatch.setattr("infrastructure.config.get_instance_display_name",
                        lambda: "小满")
    return calls


def test_bootstrap_injects_full_block(env):
    """首轮：全量引导（含锚点标注），返回 True。"""
    history: list = []
    assert sched._inject_chat_stream_block("customer:zhp_voice", "sessA", history) is True
    assert len(history) == 1
    content = history[0]["content"]
    assert "当前对话近期流水" in content
    for frag in ("对比一下另外两个效果", "在呢在呢，优化啥了", "说话"):
        assert frag in content
    assert history[0]["_sys_tool"] == "chat_stream"


def test_every_wake_refreshes_the_stream(env):
    """**2026-12-24 反转**：同 session 第二次唤醒照旧注入（每次唤醒都刷新）。

    旧锁 test_continuation_skips_block 锁的是「续轮整块跳过」——那让模型在
    同一场长会话里再也看不到流水（zhp 2026-12-23 半夜实测的现象）。
    """
    h1: list = []
    assert sched._inject_chat_stream_block("customer:zhp_voice", "sessA", h1) is True
    h2: list = []
    assert sched._inject_chat_stream_block("customer:zhp_voice", "sessA", h2) is True, \
        "同一 session 的第二次唤醒也必须带流水"
    assert "说话" in h2[0]["content"]


def test_new_session_also_injects(env):
    """换 session 同样注入（不再有「账本域重置」这回事，但行为要一致）。"""
    h1: list = []
    sched._inject_chat_stream_block("customer:zhp_voice", "sessA", h1)
    h2: list = []
    assert sched._inject_chat_stream_block("customer:zhp_voice", "sessB", h2) is True
    assert "说话" in h2[0]["content"]


def test_no_session_boundary_passed_to_fetch(env):
    """**不再把会话开始时刻当流水边界**：取料时不传 created_before。"""
    h: list = []
    sched._inject_chat_stream_block("customer:zhp_voice", "sessA", h)
    assert env["fetch"], "取料必须发生"
    assert all(cb == 0.0 for _, cb in env["fetch"]), \
        f"created_before 必须是 0（不按 T0 切），实际 {env['fetch']}"
    assert env["start"] == [], "不该再去查会话开始时刻"


def test_per_chat_isolated(env):
    """多事件源多 chat：各通道各自注入（互不影响——块按 chat_id 分开）。"""
    h: list = []
    assert sched._inject_chat_stream_block("oc_a", "sessA", h) is True
    assert sched._inject_chat_stream_block("oc_b", "sessA", h) is True
    assert sched._inject_chat_stream_block("oc_a", "sessA", h) is True
    assert len(h) == 3


def test_empty_stream_no_injection(env, monkeypatch):
    monkeypatch.setattr(sched, "_fetch_stream_msgs", lambda *a, **k: [])
    h: list = []
    assert sched._inject_chat_stream_block("oc_x", "sessA", h) is False


def test_boundary_filter_keeps_only_pre_session():
    """会话边界：只留 created_at < 边界；解析失败按会话前保留（宁带勿丢）；
    裁尾 limit。"""
    msgs = [
        {"sender_name": "a", "text": "更早", "created_at": "2026-12-02T18:00:00+08:00"},
        {"sender_name": "b", "text": "边界前", "created_at": "2026-12-02T18:54:59+08:00"},
        {"sender_name": "c", "text": "会话内", "created_at": "2026-12-02T18:55:30+08:00"},
        {"sender_name": "d", "text": "无时间戳", "created_at": ""},
    ]
    # 边界 18:55:00 epoch ≈ 使用固定参照：直接比较 ISO 字符串不可靠，这里
    # 用真实 epoch（2026-12-02 18:55:00 +08:00 = 1796208900）
    out = sched._filter_before(msgs, 1796208900.0, limit=10)
    texts = [m["text"] for m in out]
    assert "更早" in texts and "边界前" in texts
    assert "会话内" not in texts          # 会话内滤掉
    assert "无时间戳" in texts            # 解析失败宁带勿丢


def _seed_ledger(monkeypatch, tmp_path, rows):
    """直插统一账本（messages.db messages 表，固定 ts 供边界测试）。

    2026-12-08 账本归一：流水读口只认 messages.db；桩走
    _INSTANCE_DATA_PATH_OVERRIDE 重定向（monkeypatch 自动还原；布局闸
    保证迁移器不捞真实库）。
    """
    import sqlite3

    import domain.messages as dm

    monkeypatch.setattr(dm, "_INSTANCE_DATA_PATH_OVERRIDE", tmp_path)
    conn = sqlite3.connect(str(tmp_path / "messages.db"))
    conn.execute(
        "CREATE TABLE IF NOT EXISTS messages ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, direction TEXT,"
        " source TEXT, chat_id TEXT, platform_sender TEXT DEFAULT '',"
        " sender_name TEXT DEFAULT '', sender_role TEXT DEFAULT '',"
        " text TEXT, msg_ref TEXT DEFAULT '', platform TEXT DEFAULT '',"
        " chat_type TEXT DEFAULT '', meta_json TEXT DEFAULT '',"
        " attachments_json TEXT DEFAULT '', format TEXT DEFAULT '',"
        " UNIQUE (source, msg_ref))"
    )
    for i, r in enumerate(rows):
        conn.execute(
            "INSERT INTO messages (ts, direction, source, chat_id, sender_name,"
            " text, msg_ref, platform, chat_type) VALUES (?,?,?,?,?,?,?,?,?)",
            (r["created_at"], r.get("direction", "in"), "test",
             r["chat_id"], r["sender_name"], r["text"], f"seed-{i}",
             r.get("platform", ""), r.get("chat_type", "dm")),
        )
    conn.commit()
    conn.close()


def test_fetch_stream_msgs_boundary(monkeypatch, tmp_path):
    """_fetch_stream_msgs 会话边界：底层多取 3 倍回填，过滤后裁尾 limit。"""
    many = [{"chat_id": "oc_a", "sender_name": f"u{i}", "text": f"旧{i}",
             "created_at": f"2026-12-02T1{i % 8}:0{i % 9}:00+08:00"}
            for i in range(30)]
    many.append({"chat_id": "oc_a", "sender_name": "浩普", "text": "会话内新话",
                 "created_at": "2026-12-02T18:55:30+08:00"})
    _seed_ledger(monkeypatch, tmp_path, many)
    out = sched._fetch_stream_msgs("oc_a", limit=10, created_before=1796208900.0)
    assert len(out) == 10
    assert all(m["text"] != "会话内新话" for m in out), "会话内行必须被边界滤掉"
    # 不过滤（新会话无边界）→ 全量取尾
    out2 = sched._fetch_stream_msgs("oc_a", limit=10, created_before=0.0)
    assert len(out2) == 10
    assert any(m["text"] == "会话内新话" for m in out2), "无边界时不滤"


def test_session_started_at_missing_db_returns_zero(monkeypatch, tmp_path):
    """查不到会话/库异常 → 0（不设边界=全量引导）。"""
    from infrastructure.config import get_instance_state_db_path
    monkeypatch.setattr(
        "infrastructure.config.get_instance_state_db_path",
        lambda: tmp_path / "no-such.db")
    assert sched._session_started_at("nope") == 0.0
    assert sched._session_started_at("") == 0.0


# ── 语音投递水位：流水不含当前（2026-12-03 zhp）────────────────────────


@pytest.fixture(autouse=True)
def _clear_delivered_watermark():
    from domain.lifecycle import voice_channel as cl
    cl._STREAM_DELIVERED.clear()
    yield
    cl._STREAM_DELIVERED.clear()


def test_watermark_no_longer_cuts_the_stream(monkeypatch, tmp_path):
    """**2026-12-24**：投递水位不再当流水边界（zhp 验收第⑤条）。

    旧行为（test_fetch_excludes_delivered_window_once）把水位抬成
    created_before，于是静默期那批连同之后的行一起被排出流水——语音通道的
    「刚才说过什么」就这么丢的。现在水位不进读口；去重改由事件携带文本
    （exclude_texts）精确做，见下一个用例。
    """
    from domain.lifecycle import voice_channel as cl
    from domain.lifecycle.clock import parse_iso
    msgs = [
        {"chat_id": "customer:zhp_voice", "sender_name": "浩普", "text": "旧历史", "created_at": "2026-12-03T16:20:00+08:00"},
        {"chat_id": "customer:zhp_voice", "sender_name": "浩普", "text": "静默期收集行", "created_at": "2026-12-03T16:22:30+08:00"},
        {"chat_id": "customer:zhp_voice", "sender_name": "浩普", "text": "哎，小马在吗？", "created_at": "2026-12-03T16:23:10+08:00"},
    ]
    _seed_ledger(monkeypatch, tmp_path, msgs)
    cl.mark_stream_delivered(
        "customer:zhp_voice", parse_iso("2026-12-03T16:22:30+08:00").timestamp())

    out = sched._fetch_stream_msgs("customer:zhp_voice", limit=10)
    assert [m["text"] for m in out] == ["旧历史", "静默期收集行", "哎，小马在吗？"], \
        "水位不得再切流水"


def test_event_carried_texts_are_excluded_exactly(monkeypatch, tmp_path):
    """事件自己带进来的那几句不进流水（不重复同一条消息）。"""
    msgs = [
        {"chat_id": "customer:zhp_voice", "sender_name": "浩普", "text": "先看第一版效果", "created_at": "2026-12-24T00:10:00+08:00"},
        {"chat_id": "customer:zhp_voice", "sender_name": "小满", "text": "第一版好了，你看", "created_at": "2026-12-24T00:10:05+08:00"},
        {"chat_id": "customer:zhp_voice", "sender_name": "浩普", "text": "对比一下另外两个效果", "created_at": "2026-12-24T00:10:10+08:00"},
    ]
    _seed_ledger(monkeypatch, tmp_path, msgs)
    carried = sched._event_carried_texts([
        {"payload": {"transcript": "对比一下另外两个效果"}},
    ])
    out = sched._fetch_stream_msgs("customer:zhp_voice", limit=10,
                                   exclude_texts=carried)
    texts = [m["text"] for m in out]
    assert "对比一下另外两个效果" not in texts, "事件带的这句不能再进流水"
    assert "第一版好了，你看" in texts and "先看第一版效果" in texts, \
        "其余行照常规矩在流里"


def test_event_carried_texts_covers_merged_batches():
    """合批的逐句也要能被排掉（_merged_texts）。"""
    carried = sched._event_carried_texts([
        {"payload": {"_merged_texts": [{"text": "第一句完整的话"}, {"text": "第二句完整的话"}]}},
    ])
    assert "第一句完整的话"[:40] in carried
    assert "第二句完整的话"[:40] in carried


def test_event_carried_texts_strips_speaker_prefix():
    """**真机实测补的**：事件 transcript 带「说话人：」前缀、账本正文不带，
    不剥前缀两边永远对不上，事件那句会在流水里再出现一遍。"""
    carried = sched._event_carried_texts([
        {"payload": {"transcript": "说话人：表示，现在就表示。"}},
    ])
    assert "表示，现在就表示。" in carried
    # 账本里不带前缀的那一行要被认出来
    assert sched._carried_hit("表示，现在就表示。", carried) is True
    # 另一句不能被误判
    assert sched._carried_hit("来吃，兄弟们，奥利给！", carried) is False


def test_strip_speaker_prefix_keeps_short_or_colonless_text():
    """没有前缀/冒号太靠后的原样返回（不能把「6:30 开会」这类切坏）。"""
    assert sched._strip_speaker_prefix("没有前缀的一句话") == "没有前缀的一句话"
    assert sched._strip_speaker_prefix("6:30 开会") == "6:30 开会"


def test_event_carried_texts_ignores_tiny_fragments():
    """太短的（<6 字）不认作键——否则会误伤别的短句。"""
    carried = sched._event_carried_texts([{"payload": {"transcript": "好"}}])
    assert carried == set()


def test_silent_summary_rows_never_enter_the_stream(monkeypatch, tmp_path):
    """静默期汇总复合行（整段背景+当前情况）不是一句对话，不进流水。"""
    msgs = [
        {"chat_id": "customer:zhp_voice", "sender_name": "浩普",
         "text": "（你刚从静默期返回——以下是你静默期间安静收集的背景……）", "created_at": "2026-12-24T00:20:00+08:00"},
        {"chat_id": "customer:zhp_voice", "sender_name": "浩普", "text": "你好呀小满", "created_at": "2026-12-24T00:21:00+08:00"},
    ]
    _seed_ledger(monkeypatch, tmp_path, msgs)
    out = sched._fetch_stream_msgs("customer:zhp_voice", limit=10)
    assert [m["text"] for m in out] == ["你好呀小满"]


def test_mark_watermark_takes_max():
    """重复登记取更大水位（窗口重叠不回退）。"""
    from domain.lifecycle import voice_channel as cl
    cl.mark_stream_delivered("c:x", 100.0)
    cl.mark_stream_delivered("c:x", 50.0)
    assert cl.pop_stream_delivered("c:x") == 100.0
    assert cl.pop_stream_delivered("c:x") == 0.0


# ── 007 切片A：写入侧去截断后，读侧只对 voice/app 行截（FR-018/019）──


def test_fetch_stream_msgs_read_side_truncates_voice_app_rows(monkeypatch, tmp_path):
    """账本存全文后，chat_stream 流水对 voice/app 行读取时截到 2000
    （旧行为=写入时截，模型回看字数不变）；其余平台从不截。"""
    long = "长" * 3000
    _seed_ledger(monkeypatch, tmp_path, [
        {"chat_id": "customer:zhp_voice", "sender_name": "小满", "text": f"{long}{plat}",
         "created_at": f"2026-12-05T10:0{i}:00", "platform": plat, "direction": "out"}
        for i, plat in enumerate(("voice", "app", "feishu"))
    ])

    out = sched._fetch_stream_msgs("customer:zhp_voice", limit=10, created_before=0.0)
    # feishu 行未截 → 文本以 "feishu" 结尾可精确定位；voice/app 行被截到 2000
    feishu = next(m for m in out if m["text"].endswith("feishu"))
    assert len(feishu["text"]) == 3000 + len("feishu"), "feishu 行不得截断"
    truncated = [m for m in out if len(m["text"]) == 2000]
    assert len(truncated) == 2, f"恰好 voice 与 app 两行读取时截到 2000：{[len(m['text']) for m in out]}"
