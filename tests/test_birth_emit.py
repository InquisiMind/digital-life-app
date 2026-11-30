"""birth 出生事件补发逻辑（2026-11-06"出生即活"修复）契约单测。

根因：创建 API 侧 init_instance 在 master 进程预建 affair 时无实例上下文，
emit 的 birth 是 instance:zero 废事件（实例 cron pop 不到），还抢先建
affair 令子进程 warmup 短路——正确通道的出生永远不发（"初始化事件是假的"）。

修复：出生唯一发源地=实例进程 ensure_life_affair；affair 已存在但
events 表无 birth 记录时补发（has_kind_been_emitted 防重账本）。
"""

from __future__ import annotations

import os
import shutil
import tempfile
from contextlib import contextmanager

import pytest


@pytest.fixture
def inst_env():
    """临时 RUNTIME_HOME + 实例上下文（照 test_alarm_event_system 隔离模式）。"""
    tmp = tempfile.mkdtemp()
    old = dict(os.environ)
    os.environ["DIGITAL_LIFE_RUNTIME_HOME"] = tmp
    iid = "birth-test-inst"
    from domain.lifecycle.events import set_instance_context, reset_instance_context

    tok = set_instance_context(iid)
    yield iid
    reset_instance_context(tok)
    os.environ.clear()
    os.environ.update(old)
    shutil.rmtree(tmp, ignore_errors=True)


@contextmanager
def _no_birth_yet():
    """清掉本测试进程此前 emit 过的 birth 记录（events 表按 RUNTIME_HOME 隔离，
    同一 tmp 内多场景共用时需要显式重置）。"""
    from domain.lifecycle.events import _conn, _get_instance_channel

    with _conn() as conn:
        conn.execute(
            "DELETE FROM events WHERE kind='birth' AND channel LIKE ?",
            (_get_instance_channel() + "%",),
        )
        conn.commit()
    yield


def _affair_exists() -> bool:
    from domain.orchestration.lifecycle_orchestration.bootstrap.runtime import (
        _find_life_affair,
    )
    return _find_life_affair() is not None


def _birth_in_events() -> bool:
    from domain.lifecycle.events import has_kind_been_emitted
    return has_kind_been_emitted("birth")


class TestBirthEmit:
    def test_fresh_create_emits_birth(self, inst_env):
        """全新实例：ensure 建 affair + emit birth（正确实例通道）。"""
        from domain.orchestration.lifecycle_orchestration.bootstrap.runtime import (
            ensure_life_affair,
        )
        with _no_birth_yet():
            ensure_life_affair(skip_birth=False)
            assert _affair_exists()
            assert _birth_in_events(), "新实例出生必须 emit birth 事件"

    def test_skip_birth_emits_nothing(self, inst_env):
        """skip_birth=True（服务型/创建 API 预建）：建 affair 但不发 birth。"""
        from domain.orchestration.lifecycle_orchestration.bootstrap.runtime import (
            ensure_life_affair,
        )
        with _no_birth_yet():
            ensure_life_affair(skip_birth=True)
            assert _affair_exists()
            assert not _birth_in_events(), "skip_birth=True 不得 emit birth"

    def test_prebuilt_affair_gets_birth_supplemented(self, inst_env):
        """补发路径（本次修复核心）：affair 被创建侧预建（无 birth 事件）→
        实例进程 ensure(skip_birth=False) 补发出生。"""
        from domain.orchestration.lifecycle_orchestration.bootstrap.runtime import (
            ensure_life_affair,
        )
        with _no_birth_yet():
            ensure_life_affair(skip_birth=True)  # 模拟 master 侧预建
            assert not _birth_in_events()
            ensure_life_affair(skip_birth=False)  # 实例进程 warmup
            assert _birth_in_events(), "预建 affair 的实例首启必须补发 birth"

    def test_birth_emitted_only_once(self, inst_env):
        """防重：已发过 birth 的实例重启（再次 ensure）不重复出生。"""
        from domain.orchestration.lifecycle_orchestration.bootstrap.runtime import (
            ensure_life_affair,
        )
        from domain.lifecycle.events import _conn, _get_instance_channel

        with _no_birth_yet():
            ensure_life_affair(skip_birth=False)  # 第一次出生
            with _conn() as conn:
                n1 = conn.execute(
                    "SELECT COUNT(*) c FROM events WHERE kind='birth' AND channel LIKE ?",
                    (_get_instance_channel() + "%",),
                ).fetchone()["c"]
            ensure_life_affair(skip_birth=False)  # 重启再次 ensure
            with _conn() as conn:
                n2 = conn.execute(
                    "SELECT COUNT(*) c FROM events WHERE kind='birth' AND channel LIKE ?",
                    (_get_instance_channel() + "%",),
                ).fetchone()["c"]
            assert n1 == 1 and n2 == 1, f"一生只出生一次（{n1}→{n2}）"


def test_first_boot_thought_not_rewritten_when_birth_already_emitted(inst_env, monkeypatch):
    """first_boot 思绪与 birth 同账本（2026-11-30 事故）：

    affair 视图缺失（重建/重定向/抖动）把 ensure_life_affair 打回 create 路径时，
    只要 birth 已发过，就绝不能再写出生思绪——否则它会顶掉 CONSCIOUSNESS 里
    的真思绪，被注入进每一场唤醒。"""
    from domain.orchestration.lifecycle_orchestration.bootstrap import runtime as br

    aid = br.ensure_life_affair(skip_birth=False)
    assert aid
    from domain.lifecycle.events import has_kind_been_emitted
    assert has_kind_been_emitted("birth")

    import domain.memory.memory.consciousness.runtime as consciousness

    def _count_first_boot() -> int:
        text = (consciousness.CONSCIOUSNESS_FILE.read_text(encoding="utf-8")
                if hasattr(consciousness, "CONSCIOUSNESS_FILE")
                else (consciousness._consciousness_path().read_text(encoding="utf-8")))
        return text.count("[first_boot]")

    before = _count_first_boot()

    # affair 视图缺失：查找返回 None → 走 create 路径
    monkeypatch.setattr(br, "_find_life_affair", lambda: None)
    aid2 = br.ensure_life_affair(skip_birth=True)
    assert aid2 and aid2 != aid
    assert _count_first_boot() == before, "birth 已发过，不得再写 first_boot 思绪"
