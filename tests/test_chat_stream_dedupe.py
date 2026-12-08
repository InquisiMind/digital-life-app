"""chat_stream 流水注入收口测试（2026-12-02 zhp 收口改制）。

改制语义（载体唯一化 + 会话域一次性 + 会话边界）：
  - 事件体内 {recent_context} 窗口块退役，chat_stream sys 块成为唯一流水
    载体（zhp「作为 sys 块注入而非写入事件内部」）
  - 会话边界：只带会话开始前的消息——会话内流水 T0 原始带本就是完整流，
    续轮重带=纯重复（18:55 真机「这不还在嘛」实锤）
  - 注入账本：同一 session 同通道只引导一次（复用 heartbeat 会话域账本），
    新会话首轮全量引导、续轮整块跳过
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
    """流水取数与会话时刻全部打桩；display_name 固定便于锚点断言。"""
    calls = {"fetch": [], "start": []}
    monkeypatch.setattr(sched, "_fetch_stream_msgs", lambda chat_id, *, limit=10, created_before=0.0: (
        calls["fetch"].append((chat_id, created_before)) or _msgs()))
    monkeypatch.setattr(sched, "_session_started_at",
                        lambda sid: (calls["start"].append(sid) or 0.0))
    monkeypatch.setattr("infrastructure.config.get_instance_display_name",
                        lambda: "小满")
    return calls


def test_bootstrap_injects_full_block(env):
    """新会话首轮：全量引导（含锚点标注），登记返回 True。"""
    history: list = []
    assert sched._inject_chat_stream_block("customer:zhp_voice", "sessA", history) is True
    assert len(history) == 1
    content = history[0]["content"]
    assert "当前对话近期流水" in content
    for frag in ("对比一下另外两个效果", "在呢在呢，优化啥了", "说话"):
        assert frag in content
    assert history[0]["_sys_tool"] == "chat_stream"


def test_continuation_skips_block(env):
    """续轮：账本已见 + 会话边界滤尽 → 整块跳过（不再回声刚答完的一轮）。"""
    history1: list = []
    assert sched._inject_chat_stream_block("customer:zhp_voice", "sessA", history1) is True
    history2: list = []
    assert sched._inject_chat_stream_block("customer:zhp_voice", "sessA", history2) is False
    assert history2 == []


def test_new_session_rebootstraps(env):
    """换 session（非续接新会话）→ 账本域重置 → 重新全量引导。"""
    h1: list = []
    sched._inject_chat_stream_block("customer:zhp_voice", "sessA", h1)
    h2: list = []
    assert sched._inject_chat_stream_block("customer:zhp_voice", "sessB", h2) is True
    assert "说话" in h2[0]["content"]


def test_per_chat_ledger_isolated(env):
    """多事件源多 chat：各自独立引导（A 引导过不影响 B 首次引导）。"""
    h: list = []
    assert sched._inject_chat_stream_block("oc_a", "sessA", h) is True
    assert sched._inject_chat_stream_block("oc_b", "sessA", h) is True
    assert sched._inject_chat_stream_block("oc_a", "sessA", h) is False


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
    from domain.lifecycle import conversation_log as cl
    cl._STREAM_DELIVERED.clear()
    yield
    cl._STREAM_DELIVERED.clear()


def test_fetch_excludes_delivered_window_once(monkeypatch, tmp_path):
    """静默期收集随事件送达后：本 wake 流水排除同批行（含触发句）；
    水位一次性消费——下一 wake 拉取回归历史照常引导。"""
    from domain.lifecycle import conversation_log as cl
    from domain.lifecycle.clock import parse_iso
    msgs = [
        {"chat_id": "customer:zhp_voice", "sender_name": "浩普", "text": "旧历史", "created_at": "2026-12-03T16:20:00+08:00"},
        {"chat_id": "customer:zhp_voice", "sender_name": "浩普", "text": "静默期收集行", "created_at": "2026-12-03T16:22:30+08:00"},
        {"chat_id": "customer:zhp_voice", "sender_name": "浩普", "text": "哎，小马在吗？", "created_at": "2026-12-03T16:23:10+08:00"},
    ]
    _seed_ledger(monkeypatch, tmp_path, msgs)
    cl.mark_stream_delivered(
        "customer:zhp_voice", parse_iso("2026-12-03T16:22:30+08:00").timestamp())

    out = sched._fetch_stream_msgs("customer:zhp_voice", limit=10, created_before=0.0)
    texts = [m["text"] for m in out]
    assert "旧历史" in texts
    assert "静默期收集行" not in texts
    assert "哎，小马在吗？" not in texts

    # 水位一次性：消费后再拉，全部回归
    out2 = sched._fetch_stream_msgs("customer:zhp_voice", limit=10, created_before=0.0)
    assert [m["text"] for m in out2] == ["旧历史", "静默期收集行", "哎，小马在吗？"]


def test_mark_watermark_takes_max():
    """重复登记取更大水位（窗口重叠不回退）。"""
    from domain.lifecycle import conversation_log as cl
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
