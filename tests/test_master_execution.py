# -*- coding: utf-8 -*-
"""T013 master 统一执行躯体守卫（004 刀 2）。

验证：DL_MASTER_EXECUTION=1 时 master 进程声明自身为唤醒执行者，
supervisor 不 spawn 子进程——新增实例边际成本 = 配置数据（非 ~250MB 进程）。
"""
from __future__ import annotations

import os
from unittest.mock import patch

import pytest


@pytest.fixture
def _clear_env(monkeypatch):
    monkeypatch.delenv("DL_MASTER_EXECUTION", raising=False)
    yield
    monkeypatch.delenv("DL_MASTER_EXECUTION", raising=False)


def test_supervisor_skips_spawn_in_master_exec_mode(monkeypatch):
    """DL_MASTER_EXECUTION=1 → supervisor.start() 不 spawn 任何子进程。"""
    import asyncio

    from gateway.instance_supervisor import InstanceSupervisor

    monkeypatch.setenv("DL_MASTER_EXECUTION", "1")

    sup = InstanceSupervisor()
    spawns: list[str] = []
    with patch.object(sup, "_spawn", side_effect=lambda iid: spawns.append(iid) or True):
        with patch("gateway.instance_supervisor.read_last_active", return_value=["iid-a", "iid-b"]):
            asyncio.run(sup.start())
    assert spawns == []  # 一个都不 spawn


def test_supervisor_spawns_normally(monkeypatch):
    """默认模式（无环境变量）→ supervisor 照旧 spawn。"""
    import asyncio

    from gateway.instance_supervisor import InstanceSupervisor

    sup = InstanceSupervisor()
    spawns: list[str] = []
    with patch.object(sup, "_spawn", side_effect=lambda iid: spawns.append(iid) or True):
        with patch("gateway.instance_supervisor.read_last_active", return_value=["iid-a"]):
            asyncio.run(sup.start())
    assert "iid-a" in spawns   # 正常 spawn（至少一次；内部去重逻辑可重入）


def test_wake_executor_flag_semantics():
    """set_wake_executor / is_wake_executor 的进程级状态管理。"""
    from domain.lifecycle import executor

    # 默认 False（拒绝——新进程天然无执行权）
    executor.set_wake_executor(False)
    assert executor.is_wake_executor() is False

    # 声明后 True
    executor.set_wake_executor(True)
    assert executor.is_wake_executor() is True

    # 清理
    executor.set_wake_executor(False)
