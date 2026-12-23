"""dump 后台写行为锁（2026-12-23 zhp「都留，改后台写」）。

两份 JSON（字面输入 + 真实 payload，各约 200KB）是事后溯因用的，请求一秒都
不该等它。锁三件事：
  1. 提交立刻返回（不序列化、不写盘、不清目录）；
  2. 后台线程真的把文件写出来、内容可读；
  3. usage 回填：同一份内存对象改完再排一次队，后写的那份覆盖原稿（队列串行保序）。
"""
from __future__ import annotations

import json

from infrastructure.ai import agent as agent_mod


def _drain(timeout=5.0):
    agent_mod._flush_dumps(timeout)


def test_submit_returns_immediately_and_writes_in_background(tmp_path):
    p = tmp_path / "d.json"
    ok = agent_mod._submit_dump(p, {"a": 1})
    assert ok is True
    _drain()
    assert json.loads(p.read_text(encoding="utf-8"))["a"] == 1


def test_large_object_does_not_block_caller(tmp_path):
    """20 万字符那种体量：提交本身应该毫秒级返回（序列化在后台）。"""
    import time as _t

    big = {"messages": [{"role": "user", "content": "字" * 200_000}]}
    p = tmp_path / "big.json"
    t0 = _t.perf_counter()
    agent_mod._submit_dump(p, big)
    elapsed = _t.perf_counter() - t0
    assert elapsed < 0.05, f"提交阻塞了 {elapsed:.3f}s（应立刻返回）"
    _drain(10.0)
    assert p.exists() and p.stat().st_size > 100_000


def test_requeue_overwrites_earlier_original(tmp_path):
    """usage 回填形状：原稿先排、改同一份对象再排 → 文件里是回填后的版本。"""
    p = tmp_path / "u.json"
    obj = {"call_seq": 1}
    agent_mod._submit_dump(p, obj)
    obj["usage"] = {"prompt_tokens": 7}
    agent_mod._submit_dump(p, obj)
    _drain()
    data = json.loads(p.read_text(encoding="utf-8"))
    assert data["usage"]["prompt_tokens"] == 7


def test_prune_runs_in_background_writer(tmp_path):
    """目录清理也交给后台（不在提交路径做 glob）。"""
    import os
    import time as _t

    d = tmp_path / "dumps"
    d.mkdir()
    old = d / "old.json"
    old.write_text("{}", encoding="utf-8")
    past = _t.time() - 3 * 86400
    os.utime(old, (past, past))
    agent_mod._submit_dump(d / "new.json", {"x": 1}, prune_dir=d,
                           max_age_s=86400, max_mb=200)
    _drain()
    assert not old.exists()
    assert (d / "new.json").exists()
