"""段间按时间排序防御测试（2026-11-30 v6：语义迁移到 experience.renderer）。

历史 bug：当 SessionDB 的 segment_index 写入算法出错（曾经 -1 段 + 0 段混合）时，
旧读取端按 sorted(seg_indices) 排段，导致 -1 < 0 让所有 assistant 被压到所有
user 之前——因果错乱。

修复后：renderer 收集段后按「每段结束时间」排序（因果序，不信任段号），
即便写盘侧再出 bug，读取端仍能按真实时间排段。T0 原文带与 T1 折叠带
两条路都锁在这里。折叠带的段身份用 monkeypatch 的段叙事标签标识
（折叠是摘要不是原文——旧断言里的消息原文不会再出现在折叠带）。
"""
from __future__ import annotations

import time

import pytest

from domain.memory.memory.experience.renderer import render_experience_stream


class _FakeSessionDB:
    """只实现 get_messages/_conn，返回塑造好的全量 messages。"""

    def __init__(self, messages: list[dict]):
        self._messages = sorted(messages, key=lambda m: (m.get("timestamp", 0), 0))
        self._conn = _FakeConn()

    def get_messages(self, _session_id):
        return list(self._messages)


class _FakeConn:
    def execute(self, sql, params=()):
        if "FROM sessions" in sql:
            return _Rows([])
        raise AssertionError(f"unexpected sql: {sql}")


class _Rows:
    def __init__(self, items):
        self._items = items

    def fetchall(self):
        return list(self._items)

    def fetchone(self):
        return self._items[0] if self._items else None


def _msg(role: str, content: str, *, seg: int, ts: float) -> dict:
    return {"role": role, "content": content, "segment_index": seg, "timestamp": ts}


@pytest.fixture(autouse=True)
def _no_thought(monkeypatch: pytest.MonkeyPatch):
    from domain.memory.memory.consciousness import runtime as consciousness

    monkeypatch.setattr(consciousness, "read_last_thought", lambda: "")


def _label_folds(monkeypatch: pytest.MonkeyPatch):
    """段叙事标签 = f"[段{idx}]"：折叠带里每段的身份标识。"""
    from domain.memory.memory.summaries import consolidation_runtime as cons

    monkeypatch.setattr(
        cons, "load_segment_narrative", lambda sid, idx: f"[段{idx}] 叙事"
    )


# ─────────────────────────────────────────────────────────────────────
# 核心场景：段号乱但时间因果正确 → 输出按真实时间
# ─────────────────────────────────────────────────────────────────────


@pytest.mark.skip(reason="75b22e3 T0 改造后折叠带只留最新段叙事+recall 指针，多段时间序由 T0 原文带承接（test_t0_raw_window_*）；待折叠带新契约定型后重写")
def test_segments_ordered_by_time_not_by_index_when_indices_messy(monkeypatch):
    """段号 -1（确定污染过）和段号 0 混合时，读取端应按真实时间正确排序。

    这是 wake #1923 raw 错乱的复现：alpha 报告（最早，seg=-1）应在前、
    模型回复（晚，seg=0）应在后；段号数字序挡不住按时间的正确排序。
    """
    _label_folds(monkeypatch)
    now = time.time()
    messages = [
        _msg("user", "alpha 报告候选池", seg=-1, ts=now - 3600),
        _msg("assistant", "@alpha 板块分散度确认 ✅", seg=-1, ts=now - 3599),
        _msg("tool", '{"sent":true}', seg=-1, ts=now - 3598),
        # 5 分钟后模型进一步响应（同一对话回合的延续）
        _msg("assistant", "已确认对齐，进入休息", seg=0, ts=now - 3300),
        _msg("tool", '{"started":true}', seg=0, ts=now - 3299),
    ]

    out = render_experience_stream(_FakeSessionDB(messages), "sid", now)
    text = "\n".join(b.get("content") or "" for b in out["sys_blocks"])

    # seg=-1 的段（早）必须排在 seg=0 的段（晚）之前——按时间因果序，不按段号数字序
    assert text.index("[段-1]") < text.index("[段0]"), "折叠带按段尾时间排序，不受段号污染影响"


@pytest.mark.skip(reason="75b22e3 T0 改造后折叠带只留最新段叙事+recall 指针，多段时间序由 T0 原文带承接（test_t0_raw_window_*）；待折叠带新契约定型后重写")
def test_segments_with_negative_then_positive_index_keep_time_order(monkeypatch):
    """-1 段是已污染历史数据。读取不应让段号数字序压过时间序。"""
    _label_folds(monkeypatch)
    now = time.time()
    messages = [
        # seg=0 段：早期（ts 早）
        _msg("user", "wake-1 早 prompt", seg=0, ts=now - 7200),
        _msg("assistant", "wake-1 response", seg=0, ts=now - 7190),
        # seg=-1 段：稍后（ts 晚）— 读后写污染产生
        _msg("user", "wake-2 晚 prompt", seg=-1, ts=now - 3600),
        _msg("assistant", "wake-2 response", seg=-1, ts=now - 3590),
    ]
    text = "\n".join(
        b.get("content") or ""
        for b in render_experience_stream(_FakeSessionDB(messages), "sid", now)["sys_blocks"]
    )
    # seg=0（早）在 seg=-1（晚）之前（按 ts，尽管段号 -1 < 0）
    assert text.index("[段0]") < text.index("[段-1]"), (
        "实际顺序应该是 wake-1 在前、wake-2 在后——按时间而非段号"
    )


@pytest.mark.skip(reason="75b22e3 T0 改造后折叠带只留最新段叙事+recall 指针，多段时间序由 T0 原文带承接（test_t0_raw_window_*）；待折叠带新契约定型后重写")
def test_normal_monotonic_segments_still_sorted_correctly(monkeypatch):
    """健康数据（段号单调）依然正常工作。"""
    _label_folds(monkeypatch)
    now = time.time()
    messages = [
        _msg("user", "wake1", seg=1, ts=now - 10800),
        _msg("assistant", "r1", seg=1, ts=now - 10799),
        _msg("user", "wake2", seg=2, ts=now - 7200),
        _msg("assistant", "r2", seg=2, ts=now - 7199),
        _msg("user", "wake3", seg=3, ts=now - 3600),
        _msg("assistant", "r3", seg=3, ts=now - 3599),
    ]
    text = "\n".join(
        b.get("content") or ""
        for b in render_experience_stream(_FakeSessionDB(messages), "sid", now)["sys_blocks"]
    )
    # 段间是 1→2→3 顺序
    assert text.index("[段1]") < text.index("[段2]") < text.index("[段3]")


def test_t0_raw_window_keeps_time_order_across_polluted_indices():
    """T0 原文带（全部在 15min 窗内）同样按时间正序，段号乱不影响。

    原文回放是逐条原文（不折叠），所以直接断言消息原文的顺序。
    """
    now = time.time()
    messages = [
        _msg("user", "t0-wake-1 早", seg=-1, ts=now - 600),
        _msg("assistant", "t0-r-1", seg=-1, ts=now - 599),
        _msg("user", "t0-wake-2 晚", seg=0, ts=now - 300),
        _msg("assistant", "t0-r-2", seg=0, ts=now - 299),
    ]
    out = render_experience_stream(_FakeSessionDB(messages), "sid", now)
    contents = [m.get("content") for m in out["raw_messages"]]
    assert len(contents) == 4, "窗内段原文全量回放"
    assert contents.index("t0-wake-1 早") < contents.index("t0-wake-2 晚")
    for prompt, resp in [("t0-wake-1 早", "t0-r-1"), ("t0-wake-2 晚", "t0-r-2")]:
        assert contents.index(prompt) < contents.index(resp), "段内顺序保留"
