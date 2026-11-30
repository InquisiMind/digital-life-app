"""实例隔离：记忆库目录跟随实例上下文；实例进程只执行本实例的唤醒。

事故（2026-11-26 实证）：
- 实例进程用 ``set_wake_executor(True)``（= **全部**实例的执行者）声明唤醒执行权。
  小满进程在内部群 @小力 时，发消息工具在小满进程里发出一条给小力的事件，
  执行权闸门因此放行——小满进程就地代跑了小力的唤醒（25 次），而不是敲门
  交给小力自己的进程。
- 记忆模块用进程级 ``_mem_dir_cache`` 钉死 memories 目录。小满进程代跑小力唤醒
  时，状态库/消息库按唤醒上下文落到小力目录，唯独记忆库仍写小满的——小力的
  认知与摘要全部串进小满的库，小力自己的库自 11-17 19:15 再没动过。

锁定：
- 同一进程内切换实例上下文，vector / consolidation 解析出的目录必须随之变化；
- 固化后台线程必须携带派发时刻的实例身份（threading.Thread 不继承 ContextVar）；
- 实例进程只声明本实例的执行权，并注册跨进程敲门钩子。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest


def _memory_modules() -> list[Any]:
    import domain.memory.memory.recall.vector as vec
    import domain.memory.memory.summaries.consolidation_runtime as cons

    return [vec, cons]


def _redirect_instances(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """运行目录 = apps/<当前实例>/；实例身份只看 env / ContextVar。"""
    apps_root = tmp_path / "apps"
    import infrastructure.config as cfg

    monkeypatch.setattr(
        cfg,
        "get_instance_dir",
        lambda iid=None: apps_root / (iid or cfg.get_app_instance_id()),
    )
    for mod in _memory_modules():
        # 修复前存在的进程级缓存：清掉，保证本测试从干净状态起跑
        # （修复后该属性不复存在，raising=False 令这行成为空操作）。
        monkeypatch.setattr(mod, "_mem_dir_cache", None, raising=False)
    return apps_root


def _resolved_paths() -> tuple[Path, Path]:
    import domain.memory.memory.recall.vector as vec
    import domain.memory.memory.summaries.consolidation_runtime as cons

    return vec._get_db_path(), cons._get_db_path()


def test_memory_dir_follows_instance_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    apps_root = _redirect_instances(tmp_path, monkeypatch)

    monkeypatch.setenv("DIGITAL_LIFE_INSTANCE_ID", "inst-a")
    a_vec, a_cons = _resolved_paths()
    assert a_vec == apps_root / "inst-a" / "data" / "memories" / "memory_vectors.db"
    assert a_cons == apps_root / "inst-a" / "data" / "memories" / "memory_layers.db"

    monkeypatch.setenv("DIGITAL_LIFE_INSTANCE_ID", "inst-b")
    b_vec, b_cons = _resolved_paths()
    assert (
        b_vec == apps_root / "inst-b" / "data" / "memories" / "memory_vectors.db"
    ), "vector 模块把首个实例的目录钉死给了整个进程——跨实例串库"
    assert (
        b_cons == apps_root / "inst-b" / "data" / "memories" / "memory_layers.db"
    ), "consolidation 模块把首个实例的目录钉死给了整个进程——跨实例串库"


def test_memory_dir_follows_instance_context_var(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ContextVar 优先于进程级 env——唤醒线程按 ContextVar 切换实例时目录必须跟着走。"""
    apps_root = _redirect_instances(tmp_path, monkeypatch)
    import infrastructure.config as cfg

    monkeypatch.setenv("DIGITAL_LIFE_INSTANCE_ID", "inst-a")
    assert (
        _resolved_paths()[0].parent.parent.parent.name == "inst-a"
    )  # 先在 inst-a 下解析过

    token = cfg.set_current_instance_id("inst-b")
    try:
        b_vec, b_cons = _resolved_paths()
    finally:
        cfg.reset_current_instance_id(token)

    assert (
        b_vec == apps_root / "inst-b" / "data" / "memories" / "memory_vectors.db"
    ), "vector 目录没跟着 ContextVar 走——仍停在先前解析出的实例"
    assert (
        b_cons == apps_root / "inst-b" / "data" / "memories" / "memory_layers.db"
    ), "consolidation 目录没跟着 ContextVar 走——仍停在先前解析出的实例"


def test_consolidation_threads_carry_dispatch_instance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """后台线程不继承 ContextVar：必须显式带上派发时刻的实例身份，
    否则线程内的路径解析回落到进程级 env（最后被唤醒的那个实例）。"""
    import infrastructure.config as cfg
    from domain.memory.memory.summaries import consolidation_runtime as cons

    monkeypatch.delenv("DIGITAL_LIFE_INSTANCE_ID", raising=False)
    seen: dict[str, str] = {}

    def _record_segment(session_db: Any, session_id: str, db_path: str) -> None:
        seen["segment"] = cfg.get_app_instance_id()

    def _record_summary(session_db: Any, session_id: str, db_path: str) -> None:
        seen["summary"] = cfg.get_app_instance_id()

    monkeypatch.setattr(cons, "_generate_segment_narratives_worker", _record_segment)
    monkeypatch.setattr(cons, "_llm_summary_worker", _record_summary)

    token = cfg.set_current_instance_id("inst-a")
    try:
        t1 = cons._generate_segment_narratives_async(None, "s1")
        t2 = cons.dispatch_llm_summary(None, "s1")
    finally:
        cfg.reset_current_instance_id(token)

    assert t1 is not None and t2 is not None, "派发函数应返回线程句柄（可 join）"
    t1.join(timeout=5)
    t2.join(timeout=5)
    assert seen == {"segment": "inst-a", "summary": "inst-a"}


# ── 唤醒执行权：实例进程只执行本实例 ──────────────────────────────────────


def test_instance_process_declares_only_itself_as_wake_executor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from domain.lifecycle import executor
    from infrastructure.http.server import declare_instance_wake_executor

    monkeypatch.setattr(executor, "_wake_executor_ids", set())
    monkeypatch.setattr(executor, "_knock_hook", None)

    declare_instance_wake_executor("inst-a")

    assert executor.is_wake_executor_for("inst-a"), "本实例的事件仍就地唤醒"
    assert not executor.is_wake_executor_for(
        "inst-b"
    ), "实例进程声明成了全部实例的执行者——会就地代跑其它实例的唤醒"


def test_instance_process_knocks_owner_process_via_master(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """实例进程没有 supervisor：给别的实例发事件后经 master 的 knock 端点交棒。"""
    import urllib.request

    from domain.lifecycle import executor
    from infrastructure.http.server import declare_instance_wake_executor

    monkeypatch.setattr(executor, "_wake_executor_ids", set())
    monkeypatch.setattr(executor, "_knock_hook", None)
    monkeypatch.setenv("DIGITAL_LIFE_GATEWAY_PORT", "8765")

    posted: list[str] = []

    class _Resp:
        def __enter__(self) -> "_Resp":
            return self

        def __exit__(self, *exc: Any) -> None:
            return None

        def read(self) -> bytes:
            return json.dumps({"ok": True}).encode()

    def _fake_urlopen(req: Any, timeout: int = 0) -> _Resp:
        posted.append(req.full_url)
        return _Resp()

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)

    declare_instance_wake_executor("inst-a")
    assert executor.knock_executor("inst-b") is True
    assert posted == ["http://127.0.0.1:8765/api/system/instances/inst-b/knock"]


def test_knock_via_master_reports_failure_without_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from infrastructure.knock import knock_via_master

    monkeypatch.delenv("DIGITAL_LIFE_GATEWAY_PORT", raising=False)
    assert knock_via_master("inst-b") is False
