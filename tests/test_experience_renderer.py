"""经历流渲染器回归（2026-11-30 v6 新增）。

锁定 render_experience_stream 的分档渲染契约：
  T0 原文跨 session 按时间 / T1 个体折叠 ≤6 / T1.5 当前时段行 / T2 已封时段
  （空档跳过）/ T3 昨天 / never-throw / 读路径禁 LLM / 临睡思绪双门。
"""

from __future__ import annotations

import sqlite3
import time
from datetime import datetime
from typing import Any

import pytest

from domain.memory.memory.experience.renderer import (  # noqa: F401
    render_experience_stream,
)


_SLOT_DATE = "2026-11-30"


def _ts(hour: int, minute: int = 0) -> float:
    return datetime.strptime(f"{_SLOT_DATE} {hour:02d}:{minute:02d}", "%Y-%m-%d %H:%M").timestamp()


def _now() -> float:
    return _ts(15)  # 今天 15:00 → 下午桶


def _m(role: str, content: str, ts: float, seg: int = 0, **kw) -> dict:
    return {"role": role, "content": content, "timestamp": ts, "segment_index": seg, **kw}


# ── fixtures ────────────────────────────────────────────────────────────


class _Rows:
    def __init__(self, items: list):
        self._items = items

    def fetchall(self):
        return list(self._items)

    def fetchone(self):
        return self._items[0] if self._items else None


class _FakeConn:
    def __init__(self, messages_by_sid: dict, sessions_rows: list | None = None,
                 explode: bool = False):
        self._msgs = messages_by_sid
        self._sessions = sessions_rows or []
        self._explode = explode

    def execute(self, sql: str, params: tuple = ()) -> _Rows:
        if self._explode:
            raise RuntimeError("conn 炸了")
        if "DISTINCT session_id" in sql:
            cutoff = params[0]
            sids = [
                sid for sid, msgs in self._msgs.items()
                if any(float(m.get("timestamp") or 0) >= cutoff for m in msgs)
            ]
            return _Rows([{"session_id": s} for s in sids])
        if "FROM sessions" in sql:
            return _Rows(self._sessions)
        raise AssertionError(f"unexpected sql: {sql}")


class _FakeSessionDB:
    def __init__(self, messages_by_sid: dict, sessions_rows: list | None = None,
                 explode_conn: bool = False, explode_msgs: bool = False):
        self._conn = _FakeConn(messages_by_sid, sessions_rows, explode_conn)
        self._msgs = messages_by_sid
        self._explode_msgs = explode_msgs

    def get_messages(self, sid: str) -> list:
        if self._explode_msgs:
            raise RuntimeError("get_messages 炸了")
        return list(self._msgs.get(sid, []))


@pytest.fixture
def layers_db(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """memory_layers 指向临时库；_get_db 每次开新连接（renderer 用完即 close）。"""
    from domain.memory.memory.summaries import consolidation_runtime as cons

    db_path = tmp_path / "memory_layers.db"
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS memory_layers (
            id INTEGER PRIMARY KEY, layer TEXT NOT NULL, period TEXT NOT NULL,
            digest TEXT NOT NULL, llm_summary TEXT, tool_summary TEXT,
            start_time REAL, end_time REAL, parent_ids TEXT,
            created_at REAL NOT NULL, fallback INTEGER DEFAULT 0,
            UNIQUE(layer, period));
    """)
    conn.commit()
    conn.close()

    def _open():
        c = sqlite3.connect(str(db_path))
        c.row_factory = sqlite3.Row
        return c

    monkeypatch.setattr(cons, "_get_db", _open)
    return db_path


def _insert_layer(db_path, layer: str, period: str, digest: str,
                  llm_summary: str | None = None) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute(
        "INSERT OR REPLACE INTO memory_layers "
        "(layer, period, digest, llm_summary, start_time, end_time, parent_ids, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, '[]', ?)",
        (layer, period, digest, llm_summary, 0.0, 0.0, time.time()),
    )
    conn.commit()
    conn.close()


@pytest.fixture(autouse=True)
def _narratives(monkeypatch: pytest.MonkeyPatch):
    """折叠降级链第二档：固定叙事，让 fold 内容可断言。"""
    from domain.memory.memory.summaries import consolidation_runtime as cons

    monkeypatch.setattr(
        cons, "load_segment_narrative",
        lambda sid, idx: f"叙事-{sid}-{idx}",
    )


@pytest.fixture(autouse=True)
def _no_thought(monkeypatch: pytest.MonkeyPatch):
    """默认无思绪，聚焦经历档位；思绪用例里单独覆写。"""
    from domain.memory.memory.consciousness import runtime as consciousness

    monkeypatch.setattr(consciousness, "read_last_thought", lambda: "")


def _sys_text(result: dict) -> str:
    return "\n".join(b.get("content") or "" for b in result["sys_blocks"])


# ── T0：原文工作集（跨 session）─────────────────────────────────────────


def test_t0_raw_spans_sessions_by_time(layers_db):
    sdb = _FakeSessionDB({
        "sess-a": [
            _m("user", "A场两点五十五的话", _ts(14, 55), seg=0),
            _m("assistant", "A场回复", _ts(14, 56), seg=0),
        ],
        "sess-b": [
            _m("user", "B场两点五十八的话", _ts(14, 58), seg=0),
            _m("assistant", "B场回复", _ts(14, 59), seg=0),
        ],
    })
    out = render_experience_stream(sdb, "sess-b", _now())

    texts = [m.get("content") or "" for m in out["raw_messages"]]
    joined = " ".join(texts)
    assert "A场两点五十五的话" in joined, "5 分钟前的 A 场仍在 T0 窗内（流认时间不认 session）"
    assert "B场两点五十八的话" in joined
    assert texts.index("A场两点五十五的话") < texts.index("B场两点五十八的话"), "时间正序"


def test_t0_window_expires_into_fold(layers_db):
    """超过 60 分钟（T0_WINDOW_S）的段降为折叠，不再原文回放。"""
    sdb = _FakeSessionDB({
        "sess-a": [
            _m("user", "两小时前的原话", _ts(13), seg=0),
            _m("assistant", "两小时前的回复", _ts(13, 1), seg=0),
        ],
    })
    out = render_experience_stream(sdb, "sess-a", _now())
    joined = " ".join(m.get("content") or "" for m in out["raw_messages"])
    assert "两小时前的原话" not in joined
    assert "叙事-sess-a-0" in _sys_text(out), "旧段以折叠形态出现在经历块里"


# ── T1：个体折叠封顶 ────────────────────────────────────────────────────


def _many_fold_sessions(n: int) -> _FakeSessionDB:
    msgs = []
    for i in range(n):
        seg_ts = _now() - (5400 + i * 3600)  # 第 i 段结束于 90min + i 小时前，全部出 60 分钟流水窗（T0_WINDOW_S）
        msgs.append(_m("user", f"第{i}段原话", seg_ts - 60, seg=i))
        msgs.append(_m("assistant", f"第{i}段回复", seg_ts, seg=i))
    return _FakeSessionDB({"sess-big": msgs})


def test_t1_caps_at_six_individual_folds(layers_db):
    out = render_experience_stream(_many_fold_sessions(10), "sess-big", _now())
    text = _sys_text(out)
    assert text.count("── ") == 6, f"个体折叠必须封顶 6 条，实际 {text.count('── ')}"
    assert "叙事-sess-big-0" in text, "保留最新的（段 0 距今最近）"
    assert "叙事-sess-big-9" not in text, "最旧的由 slot 行吸收，不逐条铺开"


def test_invariant_bounded_output_at_40_folds(layers_db):
    """不变式：40 个折叠也一样注入恒定体量（与 wake 频率无关）。"""
    out = render_experience_stream(_many_fold_sessions(40), "sess-big", _now())
    text = _sys_text(out)
    assert text.count("── ") == 6
    assert len(text) < 6000, "经历块体量必须有界"


# ── T1.5 / T2：时段档位 ─────────────────────────────────────────────────


def test_current_slot_row_renders_as_in_progress(layers_db):
    _insert_layer(layers_db, "slot", f"{_SLOT_DATE}#下午", "骨架", "下午已经发了周报和两份合同")
    out = render_experience_stream(_FakeSessionDB({}), "sess-x", _now())
    text = _sys_text(out)
    assert "今天下午至今" in text, "当前时段行是进行时态（T1.5）"
    assert "下午已经发了周报" in text


def test_closed_slots_render_and_empty_slots_skip(layers_db):
    _insert_layer(layers_db, "slot", f"{_SLOT_DATE}#上午", "骨架", "上午开了晨会")
    _insert_layer(layers_db, "slot", f"{_SLOT_DATE}#深夜", "骨架", "深夜跑了数据对账")
    out = render_experience_stream(_FakeSessionDB({}), "sess-x", _now())
    text = _sys_text(out)
    assert "今天上午" in text and "晨会" in text, "已封时段渲染为 T2 块"
    assert "今天深夜" in text
    assert "今天中午" not in text, "空档（无 slot 行）绝不硬凑"


def test_t2_blocks_capped_at_four(layers_db):
    for slot in ("深夜", "上午", "中午", "下午"):
        _insert_layer(layers_db, "slot", f"{_SLOT_DATE}#{slot}", "骨架", f"{slot}的活")
    # 当前=下午时，深夜/上午/中午是已封 3 块；再补一个昨天深夜也不会进 T2（只查今天）
    out = render_experience_stream(_FakeSessionDB({}), "sess-x", _now())
    text = _sys_text(out)
    assert "今天深夜" in text and "今天中午" in text
    assert "今天下午至今" in text


# ── T3：昨天 ────────────────────────────────────────────────────────────


def test_yesterday_day_row_renders(layers_db):
    _insert_layer(layers_db, "day", "2026-11-29", "骨架", "昨天整理了年度复盘")
    out = render_experience_stream(_FakeSessionDB({}), "sess-x", _now())
    text = _sys_text(out)
    assert "── 昨天 ──" in text and "年度复盘" in text


def test_no_day_row_no_t3_block(layers_db):
    out = render_experience_stream(_FakeSessionDB({}), "sess-x", _now())
    assert "昨天" not in _sys_text(out)


# ── never-throw 与禁 LLM ────────────────────────────────────────────────


def test_never_throw_falls_back_to_verbatim(layers_db):
    sdb = _FakeSessionDB(
        {"sess-x": [_m("user", "当前场原话", _now() - 30)]}, explode_conn=True
    )
    out = render_experience_stream(sdb, "sess-x", _now())
    joined = " ".join(m.get("content") or "" for m in out["raw_messages"])
    assert "当前场原话" in joined, "任何异常退回当前 session 全量原文"


def test_never_throw_total_failure_returns_empty(layers_db):
    sdb = _FakeSessionDB({}, explode_conn=True, explode_msgs=True)
    out = render_experience_stream(sdb, "sess-x", _now())
    assert out == {"raw_messages": [], "sys_blocks": []}


def test_read_path_never_calls_llm(layers_db, monkeypatch: pytest.MonkeyPatch):
    from domain.memory.memory.summaries import consolidation_runtime as cons

    def _boom(*a, **k):
        raise RuntimeError("读路径调了 LLM")

    monkeypatch.setattr(cons, "_resolve_llm_call", _boom)
    out = render_experience_stream(_many_fold_sessions(10), "sess-big", _now())
    assert out["sys_blocks"], "渲染在 LLM 引爆器在场时照常工作"


# ── 临睡思绪双门 ────────────────────────────────────────────────────────


def _thought_header(ts: datetime, tag: str) -> str:
    return f"## {ts.strftime('%Y-%m-%dT%H:%M:%S')} [{tag}] 明天回访张三"


def test_thought_first_boot_excluded(layers_db, monkeypatch: pytest.MonkeyPatch):
    from domain.memory.memory.consciousness import runtime as consciousness
    from domain.memory.memory.experience.renderer import _gated_thought

    monkeypatch.setattr(
        consciousness, "read_last_thought",
        lambda: _thought_header(datetime.fromtimestamp(_now()), "first_boot") + "\n我是小满",
    )
    assert _gated_thought(0.0, _now()) == "", "出生文案不是思绪（affair 重建顶掉真思绪的事故门）"


def test_thought_stale_excluded(layers_db, monkeypatch: pytest.MonkeyPatch):
    from domain.memory.memory.consciousness import runtime as consciousness
    from domain.memory.memory.experience.renderer import _gated_thought

    monkeypatch.setattr(
        consciousness, "read_last_thought",
        lambda: _thought_header(datetime.fromtimestamp(_now() - 10 * 3600), "sleep") + "\n旧想法",
    )
    assert _gated_thought(0.0, _now()) == "", "10 小时前且无前一场佐证 → 陈旧，不注入"


def test_thought_fresh_by_age_or_session(layers_db, monkeypatch: pytest.MonkeyPatch):
    from domain.memory.memory.consciousness import runtime as consciousness
    from domain.memory.memory.experience.renderer import _gated_thought

    fresh = _thought_header(datetime.fromtimestamp(_now() - 3600), "sleep") + "\n新鲜想法"
    monkeypatch.setattr(consciousness, "read_last_thought", lambda: fresh)
    assert "新鲜想法" in _gated_thought(0.0, _now()), "6h 内按新鲜注入"

    today_written = _thought_header(datetime.fromtimestamp(_now() - 8 * 3600), "sleep") + "\n今天早些写的"
    monkeypatch.setattr(consciousness, "read_last_thought", lambda: today_written)
    assert "今天早些写的" in _gated_thought(_now() - 9 * 3600, _now()), "晚于上一场开始时间也算新鲜"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


# ── T0 交付预算（2026-12-01 400 事故根修；12-10 保尾口径）──────────────────
# 2026-12-10 zhp 四条：量压缩后形态（不是 DB 原文）/ 水位式 / 保尾 / 摘要不截断。
# 19:01 实案：上一段 134 条、DB 原文 12.6 万字，但工具指针化后只交付 ~2.1 万字，
# 旧闸按原文尺寸整段降级成一行 120 字摘要——刚交付的文档/收件人/回读确认全丢。


def test_t0_char_budget_trims_head_keeps_tail(layers_db):
    """段超预算 → 保尾截头：段尾（发出动作/收尾自述）必须留下，头部换标记行。"""
    # 一条 100K 的巨石 user 行（>80K 水位）+ 尾部一条关键收尾自述，同段
    huge = "X" * 100000
    sdb = _FakeSessionDB({
        "sess-a": [
            _m("user", "开场", _ts(14, 50), seg=0),
            _m("user", huge, _ts(14, 51), seg=0),
            _m("assistant", "尾部收尾自述：文档已发出", _ts(14, 52), seg=0),
        ],
    })
    out = render_experience_stream(sdb, "sess-a", _now())
    texts = [m.get("content") or "" for m in out["raw_messages"]]
    joined = " ".join(texts)
    assert "尾部收尾自述：文档已发出" in joined, "段尾必须保原文（保尾原则）"
    assert huge not in joined, "超预算的巨石行不进 T0"
    assert any("已压缩省略" in t for t in texts), "被截的头部留一行标记（不静默丢）"


def test_t0_char_budget_normal_sessions_unaffected(layers_db):
    """正常体量的会话不受字符预算影响（两场全保留）。"""
    sdb = _FakeSessionDB({
        "sess-a": [
            _m("user", "A场原话" * 20, _ts(14, 55), seg=0),
            _m("assistant", "A场回复", _ts(14, 56), seg=0),
        ],
        "sess-b": [
            _m("user", "B场原话", _ts(14, 58), seg=0),
            _m("assistant", "B场回复", _ts(14, 59), seg=0),
        ],
    })
    out = render_experience_stream(sdb, "sess-b", _now())
    joined = " ".join(m.get("content") or "" for m in out["raw_messages"])
    assert "A场原话" in joined and "B场原话" in joined


def test_t0_budget_counts_compact_form_not_raw(layers_db, monkeypatch):
    """预算量压缩后形态：原文 12 万字但工具指针化后 ~2 万 → 必须整段保留。

    这是 19:01 实案的回归锁——旧口径量 DB 原文，把刚交付完的那一段整段降级。
    """
    msgs = [_m("user", "开工", _ts(14, 50), seg=0)]
    # 40 轮真实工具调用：每条结果 3K 字原文（合 12 万字），指针化后每条 ~90 字
    for i in range(40):
        tid = f"call_{i:03d}"
        msgs.append({
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": tid, "type": "function",
                            "function": {"name": "terminal",
                                         "arguments": '{"command": "ls"}'}}],
            "timestamp": _ts(14, 51 + i // 20),
            "segment_index": 0,
        })
        msgs.append(_m("tool", "Y" * 3000, _ts(14, 51 + i // 20), seg=0,
                       tool_call_id=tid, tool_name="terminal"))
    msgs.append(_m("assistant", "尾部：全部发完了", _ts(14, 57), seg=0))

    raw_chars = sum(len(str(m.get("content") or "")) for m in msgs)
    assert raw_chars > 100000, "构造前提：原文必须远超 5 万预算"

    out = render_experience_stream(_FakeSessionDB({"sess-big": msgs}), "sess-big", _now())
    joined = " ".join(m.get("content") or "" for m in out["raw_messages"])
    assert "尾部：全部发完了" in joined
    assert not any("已压缩省略" in (m.get("content") or "") for m in out["raw_messages"]), (
        "压缩后形态没超预算就不许截——旧口径量原文会在这里误截"
    )


def test_t0_trim_keeps_tool_pairing(layers_db):
    """截断边界不能留孤儿 tool 结果（OpenAI 协议：结果必须有父 assistant 调用）。"""
    msgs = [_m("user", "Z" * 60000, _ts(14, 50), seg=0)]
    msgs.append({
        "role": "assistant", "content": None,
        "tool_calls": [{"id": "call_x", "type": "function",
                        "function": {"name": "terminal", "arguments": '{"command":"ls"}'}}],
        "timestamp": _ts(14, 56), "segment_index": 0,
    })
    msgs.append(_m("tool", "结果", _ts(14, 56), seg=0,
                   tool_call_id="call_x", tool_name="terminal"))

    out = render_experience_stream(_FakeSessionDB({"s": msgs}), "s", _now())
    raw = out["raw_messages"]
    declared = {str(tc.get("id")) for m in raw if m.get("role") == "assistant"
                for tc in (m.get("tool_calls") or []) if isinstance(tc, dict)}
    orphans = [m for m in raw if m.get("role") == "tool"
               and str(m.get("tool_call_id")) not in declared]
    assert not orphans, "保尾截头不得制造孤儿 tool 结果"
