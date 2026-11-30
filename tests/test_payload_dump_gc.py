"""LLM payload dump 清理契约测试（时间 + 体量双维度）。

时间维度（12h 窗口）既有；体量维度（2026-11-16 实案补）：语音会话
2671 次循环唤醒当天写 1.5GB+，时间窗未到磁盘先满（30G 盘 100% →
SQLite disk I/O error → 生产 500）——超 max_mb 按 mtime 从最旧删起。
"""

from __future__ import annotations

import os
import time


def _make_agent(tmp_path):
    """最小假 agent：_purge_old_payload_dumps 只用 self 无状态。"""
    from infrastructure.ai.agent import AIAgent

    return object.__new__(AIAgent)


def _mk(dump_dir, name, *, age_s: float, size_kb: int) -> str:
    dump_dir.mkdir(parents=True, exist_ok=True)
    p = dump_dir / name
    p.write_bytes(b"x" * (size_kb * 1024))
    past = time.time() - age_s
    os.utime(p, (past, past))
    return name


def test_purge_by_age(tmp_path):
    """超 12h 的删，窗口内的留（既有时间维度契约）。"""
    a = _make_agent(tmp_path)
    d = tmp_path / "llm_payload_dumps"
    old = _mk(d, "old.json", age_s=13 * 3600, size_kb=1)
    fresh = _mk(d, "fresh.json", age_s=3600, size_kb=1)
    a._purge_old_payload_dumps(d, max_hours=12)
    assert not (d / old).exists()
    assert (d / fresh).exists()


def test_purge_by_size_keeps_newest(tmp_path):
    """体量超限从最旧删起：循环暴量场景下保住最近的诊断窗口。"""
    a = _make_agent(tmp_path)
    d = tmp_path / "llm_payload_dumps"
    # 4 个 × 100KB = 400KB，上限 0.15MB(≈153KB) → 应删最旧 3 个、留最新
    _mk(d, "a1__call_1.json", age_s=1000, size_kb=100)
    _mk(d, "a2__call_2.json", age_s=800, size_kb=100)
    _mk(d, "a3__call_3.json", age_s=600, size_kb=100)
    newest = _mk(d, "a4__call_4.json", age_s=100, size_kb=100)
    a._purge_old_payload_dumps(d, max_hours=12, max_mb=0.15)
    assert not (d / "a1__call_1.json").exists()
    assert not (d / "a2__call_2.json").exists()
    assert not (d / "a3__call_3.json").exists()
    assert (d / newest).exists()


def test_purge_noop_under_limit(tmp_path):
    """未超限一个不删（常态：正常量远低于上限）。"""
    a = _make_agent(tmp_path)
    d = tmp_path / "llm_payload_dumps"
    _mk(d, "keep1.json", age_s=100, size_kb=50)
    _mk(d, "keep2.json", age_s=200, size_kb=50)
    a._purge_old_payload_dumps(d, max_hours=12, max_mb=200)
    assert (d / "keep1.json").exists() and (d / "keep2.json").exists()


def test_purge_bad_dir_silent(tmp_path):
    """目录不存在等异常静默（诊断工具绝不影响 LLM call）。"""
    a = _make_agent(tmp_path)
    a._purge_old_payload_dumps(tmp_path / "nope", max_hours=12)


def _make_agent_with_dumps_dir(tmp_path):
    """_purge_old_dumps 读 self._dumps_dir：假 agent 指到临时目录。"""
    a = _make_agent(tmp_path)
    a._dumps_dir = tmp_path / "sessions_dumps"
    return a


def test_purge_sessions_dumps_by_age(tmp_path):
    """sessions_dumps 时间维度：超 2 天删、窗口内留。"""
    a = _make_agent_with_dumps_dir(tmp_path)
    old = _mk(a._dumps_dir, "old.json", age_s=3 * 86400, size_kb=1)
    fresh = _mk(a._dumps_dir, "fresh.json", age_s=3600, size_kb=1)
    a._purge_old_dumps(max_days=2)
    assert not (a._dumps_dir / old).exists()
    assert (a._dumps_dir / fresh).exists()


def test_purge_sessions_dumps_by_size(tmp_path):
    """sessions_dumps 体量维度：超限从最旧删（同 payload dumps 双维度）。"""
    a = _make_agent_with_dumps_dir(tmp_path)
    _mk(a._dumps_dir, "b1__call_1.json", age_s=2000, size_kb=100)
    _mk(a._dumps_dir, "b2__call_2.json", age_s=1500, size_kb=100)
    newest = _mk(a._dumps_dir, "b3__call_3.json", age_s=100, size_kb=100)
    a._purge_old_dumps(max_days=2, max_mb=0.15)
    assert not (a._dumps_dir / "b1__call_1.json").exists()
    assert (a._dumps_dir / newest).exists()
