"""连接器监督器测试（G5）——拉起/崩溃退避/防雪崩/停止/凭据注入。

不依赖引擎启动接线：直接构造 ConnectorSpec（命令用 sys.executable 短脚本），
手动驱动监督循环，秒级完成。
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest


def wait_until(fn, timeout=5.0, interval=0.05) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if fn():
            return True
        time.sleep(interval)
    return False


@pytest.fixture
def isolated_root(monkeypatch, tmp_path):
    import infrastructure.config as config_module

    monkeypatch.setattr(config_module, "get_project_root", lambda: tmp_path)
    return tmp_path


def make_spec(tmp_path, mid, command, max_backoff=60.0) -> "ConnectorSpec":
    from infrastructure.connector_supervisor import ConnectorSpec

    data_dir = tmp_path / "config" / "module_data" / mid
    data_dir.mkdir(parents=True, exist_ok=True)
    return ConnectorSpec(
        module_id=mid, command=command,
        cwd=tmp_path, data_dir=data_dir, max_backoff_s=max_backoff,
    )


def write_credentials(spec: "ConnectorSpec", token="dlk_test") -> None:
    (spec.data_dir / "connection.json").write_text(
        json.dumps({"token": token, "gateway_url": "http://127.0.0.1:18421"}), encoding="utf-8")


def test_specs_from_store_filters_managed(isolated_root):
    from infrastructure.module_store import STORE
    from infrastructure.connector_supervisor import SUPERVISOR

    STORE.register("m-managed", ["m-managed.e"],
                   runtime={"kind": "external", "run_mode": "managed", "run": "echo hi"})
    STORE.register("m-manual", ["m-manual.e"],
                   runtime={"kind": "external", "run_mode": "manual", "run": "echo hi"})
    STORE.register("m-off", ["m-off.e"],
                   runtime={"kind": "external", "run_mode": "managed", "run": "echo hi"})
    STORE.set_enabled("m-off", False)
    STORE.register("m-inproc", ["m-inproc.e"], runtime={"kind": "inprocess"})

    specs = SUPERVISOR.specs_from_store()
    assert [s.module_id for s in specs] == ["m-managed"]  # 只取 managed+enabled+有 run


def test_spawn_run_then_clean_exit(isolated_root):
    from infrastructure.connector_supervisor import ConnectorSupervisor

    sup = ConnectorSupervisor(poll_interval_s=0.05)
    spec = make_spec(isolated_root, "ok-mod",
                     f'"{sys.executable}" -c "import time; time.sleep(0.3)"')
    write_credentials(spec)
    sup.start_all([spec])
    try:
        assert wait_until(lambda: sup.status()["ok-mod"]["state"] == "running")
        # exit 0 = 连接器自己决定停止 → 终态 exited，不重拉
        assert wait_until(lambda: sup.status()["ok-mod"]["state"] == "exited")
        st = sup.status()["ok-mod"]
        assert st["restarts"] == 0 and st["last_exit_code"] == 0
        time.sleep(0.15)
        assert sup.status()["ok-mod"]["state"] == "exited"  # 不被重拉
    finally:
        sup.stop_all()


def test_crash_backoff_until_failed(isolated_root):
    from infrastructure.connector_supervisor import ConnectorSupervisor

    sup = ConnectorSupervisor(poll_interval_s=0.05)
    spec = make_spec(isolated_root, "bad-mod", f'"{sys.executable}" -c "raise SystemExit(3)"')
    write_credentials(spec)
    sup.start_all([spec])
    try:
        assert wait_until(lambda: sup.status()["bad-mod"]["state"] == "crashed")
        # 把退避压到最小，加速观察防雪崩
        st = sup._states["bad-mod"]
        st.backoff_s = 0.02
        assert wait_until(lambda: sup.status()["bad-mod"]["state"] == "failed", timeout=6.0)
        assert sup.status()["bad-mod"]["consecutive_failures"] >= 5
        # failed 后不再拉起
        time.sleep(0.2)
        assert sup.status()["bad-mod"]["state"] == "failed"
    finally:
        sup.stop_all()


def test_stop_terminates_long_runner(isolated_root):
    from infrastructure.connector_supervisor import ConnectorSupervisor

    sup = ConnectorSupervisor(poll_interval_s=0.05)
    spec = make_spec(isolated_root, "long-mod",
                     f'"{sys.executable}" -c "import time; time.sleep(60)"')
    write_credentials(spec)
    sup.start_all([spec])
    try:
        assert wait_until(lambda: sup.status()["long-mod"]["state"] == "running")
        sup.stop("long-mod")
        assert sup.status()["long-mod"]["state"] == "stopped"
    finally:
        sup.stop_all()


def test_no_credentials_state(isolated_root):
    from infrastructure.connector_supervisor import ConnectorSupervisor

    sup = ConnectorSupervisor(poll_interval_s=0.05)
    spec = make_spec(isolated_root, "cred-mod",
                     f'"{sys.executable}" -c "import time; time.sleep(0.2)"')
    sup.start_all([spec])  # 没写 connection.json
    try:
        assert wait_until(lambda: sup.status()["cred-mod"]["state"] == "no_credentials")
    finally:
        sup.stop_all()


def test_connection_env_injection(isolated_root):
    from infrastructure.connector_supervisor import ConnectorSupervisor

    sup = ConnectorSupervisor()
    spec = make_spec(isolated_root, "env-mod", "echo")
    write_credentials(spec, token="dlk_abc")
    env = sup._connection_env(spec)
    assert env == {
        "DL_MODULE_TOKEN": "dlk_abc",
        "DL_GATEWAY_URL": "http://127.0.0.1:18421",
        "DL_MODULE_DIR": str(spec.data_dir),
    }
    missing = make_spec(isolated_root, "env-mod-missing", "echo")
    assert sup._connection_env(missing) is None  # 未配 token → no_credentials 路径
