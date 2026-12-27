"""模块机制补全测试——从目录安装、监督器联动、技能层、open_via、命令行。

覆盖 specs/ecosystem-module-mechanism.md §0.5 对接标准的引擎侧一条线：
module.yaml 读取校验（module_manifest）→ 登记或更新 + 数据目录文件（module_store）
→ 预览/安装/启停/令牌/配置/日志接口（module_routes）→ 托管进程按登记表对齐
（connector_supervisor）→ 捆绑技能进查找链（interfaces.skills）→ MCP 服务
带开门工具（mcp_tools open_via）→ 命令行走同一套接口（cli）。

模式与 test_module_gateway.py 一致：直调 handler + monkeypatch project_root
指向 tmp_path，不碰真实 config/。托管进程用本解释器短脚本，秒级完成。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import stat
import sys
import time
from pathlib import Path

import pytest

# 模块启动脚本按平台出：POSIX=sh 脚本（shebang 直接执行），Windows=批处理
# （CreateProcess 能直接拉起 .cmd）。引擎的模块机制本身平台无关——这里换的
# 只是"模块作者提供的入口文件"形态；断言里凡指向入口文件的名字都走这两个常量。
IS_WINDOWS = sys.platform == "win32"
RUN = "run.cmd" if IS_WINDOWS else "run.sh"
MCP = "mcp.cmd" if IS_WINDOWS else "mcp.sh"


class _FakeRequest:
    """只实现 handler 用到的面：headers / json() / match_info。"""

    def __init__(self, body=None, match_info=None, headers=None):
        self._body = body
        self.match_info = match_info or {}
        self.headers = headers or {}

    async def json(self):
        return json.loads(self._body) if isinstance(self._body, (str, bytes)) else self._body


def _call(handler, body=None, mid=None, headers=None, name=None):
    match = {"mid": mid} if mid else ({"name": name} if name else {})
    resp = asyncio.run(handler(_FakeRequest(body=body, match_info=match, headers=headers)))
    return resp.status, json.loads(resp.text)


def wait_until(fn, timeout=8.0, interval=0.05) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if fn():
            return True
        time.sleep(interval)
    return False


@pytest.fixture
def isolated_root(monkeypatch, tmp_path):
    """项目根指向 tmp；登记表清零；监督器换成独立实例（不碰引擎全局那一个）。"""
    import infrastructure.config as config_module
    import infrastructure.connector_supervisor as cs_module
    import infrastructure.module_store as store_module
    from application.api import module_routes

    monkeypatch.setattr(config_module, "get_project_root", lambda: tmp_path)
    store_module.STORE._modules = {}
    store_module.STORE._loaded = False
    sup = cs_module.ConnectorSupervisor(poll_interval_s=0.05)
    monkeypatch.setattr(cs_module, "SUPERVISOR", sup)
    # 默认不真写 MCP 配置、不真热载：热载会去拉起声明里的服务并等它应答（测试模块的服务只会睡 60 秒）。
    # 要看"写了什么"的测试自己调 _recorder(monkeypatch) 覆盖这一个。
    monkeypatch.setattr(module_routes, "sync_module_mcp_servers", lambda mid, declared: [])
    module_routes._RATE_WINDOWS.clear()
    yield tmp_path
    sup.stop_all()
    store_module.STORE._modules = {}
    store_module.STORE._loaded = False


# ───────────────── 造一个模块目录 ─────────────────


def make_module(root: Path, name="demo", *, version="0.2.0", run_mode="managed",
                run_body: str | None = None, with_server: bool = True) -> Path:
    """一个可直接安装的模块目录：module.yaml + events.yaml + skills/ + 启动脚本。

    启动脚本把自己拿到的三个环境变量落进 <模块目录>/env.txt 再长睡——用来验证
    "凭据经环境注入"和"工作目录是模块目录"两条契约。
    """
    d = root / "mods" / name
    d.mkdir(parents=True, exist_ok=True)  # 再调一次 = 作者改了声明后重装
    if IS_WINDOWS:
        # 批处理版：echo 的值带引号（防路径里的 & ( ) 被 cmd 当语法），读的一侧剥引号。
        # 内容只用 ASCII + CRLF——任何代码页的 cmd 都认。
        body = run_body if run_body is not None else f'"{sys.executable}" -c "import time; time.sleep(60)"'
        (d / RUN).write_text(
            '@echo off\r\n'
            '> "%CD%\\env.txt" echo "%DL_MODULE_TOKEN%"\r\n'
            '>> "%CD%\\env.txt" echo "%DL_GATEWAY_URL%"\r\n'
            '>> "%CD%\\env.txt" echo "%DL_MODULE_DIR%"\r\n'
            + body + "\r\n", encoding="utf-8")
        (d / MCP).write_text("@echo off\r\nping -n 61 127.0.0.1 >nul\r\n", encoding="utf-8")
    else:
        body = run_body if run_body is not None else f'exec "{sys.executable}" -c "import time; time.sleep(60)"'
        (d / RUN).write_text(
            "#!/bin/sh\n"
            "printf '%s\\n%s\\n%s\\n' \"$DL_MODULE_TOKEN\" \"$DL_GATEWAY_URL\" \"$DL_MODULE_DIR\" > \"$PWD/env.txt\"\n"
            + body + "\n", encoding="utf-8")
        (d / RUN).chmod(0o755)
        (d / MCP).write_text("#!/bin/sh\nsleep 60\n", encoding="utf-8")
        (d / MCP).chmod(0o755)
    skill = d / "skills" / f"{name}-skill"
    skill.mkdir(parents=True, exist_ok=True)
    (skill / "SKILL.md").write_text(
        "---\nname: demo-skill\ndescription: 演示技能\n---\n正文\n", encoding="utf-8")
    (d / "events.yaml").write_text(
        "event_types:\n"
        f"  {name}.tick:\n"
        "    display_name: 滴答\n"
        '    payload_schema: {n: "integer"}\n'
        '    wake_prompt: "滴答 {n}"\n', encoding="utf-8")
    tools = ""
    if with_server:
        tools += (f"  - mcp: {name}\n    transport: stdio\n    command: ./{MCP}\n"
                  '    args: ["serve"]\n    open_via: status\n'
                  "  - mcp: existing-elsewhere\n")
    (d / "module.yaml").write_text(f"""
name: {name}
version: {version}
author: tester
description: 演示模块
runtime:
  kind: external
  run_mode: {run_mode}
  run: ./{RUN}
events: [{name}.tick]
auth: {{rate_limit: 30}}
config_schema:
  - {{key: speed, type: number, default: 2, title: 速度}}
tools:
{tools}cli: ./{RUN}
""", encoding="utf-8")
    return d


def _recorder(monkeypatch):
    """把"声明里的 MCP 服务写配置并热载"换成记录器——测试不碰 local.yaml、不起真 MCP。"""
    from application.api import module_routes

    calls: list[list[dict]] = []
    monkeypatch.setattr(module_routes, "sync_module_mcp_servers",
                        lambda mid, declared: calls.append(list(declared)) and [] or [])
    return calls


def _env_lines(module_dir: Path) -> list[str]:
    """启动脚本落在模块目录里的三个环境变量（文件可能还在写，读不全返回空）。

    批处理版 echo 出来的值带引号，这里统一剥掉——两个平台的启动脚本给回同样的值。
    按行切、不按空白切：值本身可能带空格（模块数据目录在带空格的路径下）。
    """
    path = module_dir / "env.txt"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    return [line.strip().strip('"').strip() for line in text.splitlines() if line.strip()]


# ───────────────── 声明读取与校验 ─────────────────


def test_load_manifest_resolves_relative_paths(isolated_root):
    import shlex

    from infrastructure.module_manifest import load_manifest

    m = load_manifest(make_module(isolated_root))
    d = isolated_root / "mods" / "demo"
    assert m["id"] == "demo" and m["version"] == "0.2.0" and m["dir"] == str(d.resolve())
    # run 是"交给 shell 的命令行"：需要引号的路径（含空格，或 Windows 的反斜杠）
    # 会被 shlex.join 带上引号——期望值按同一规则拼，两端一致
    assert m["runtime"] == {"kind": "external", "run_mode": "managed",
                            "run": shlex.join([str(d.resolve() / RUN)])}
    server, ref = m["tools"]
    assert server == {"mcp": "demo", "transport": "stdio",
                      "command": str((d / MCP).resolve()), "args": ["serve"], "open_via": "status"}
    assert ref == {"mcp": "existing-elsewhere", "ref_only": True}  # 只有名字 = 引用别处的服务
    assert m["cli"] == str(d.resolve() / RUN)
    assert m["events"] == [{"id": "demo.tick", "display_name": "滴答",
                            "payload_schema": {"n": "integer"}, "wake_prompt": "滴答 {n}",
                            "trigger_type": "condition"}]
    assert m["skills"] == ["demo-skill"] and m["rate_limit"] == 30
    assert m["config_schema"] == [{"key": "speed", "type": "number", "default": 2, "title": "速度"}]
    assert m["warnings"] == []


def test_mcp_command_is_a_bare_path_when_the_dir_has_spaces_or_chinese(isolated_root):
    """MCP 的 command 不经 shell、直接执行：路径里有空格或中文也不能带引号。
    run 是交给 shell 的命令行，带引号才对——两个解析分开。真机上栽过：模块放在「探索项目」目录下，
    带引号的 command 找不到文件，工具一个都没装载。"""
    import shlex
    import subprocess

    from infrastructure.module_manifest import load_manifest

    d = make_module(isolated_root / "探索 项目", name="demo")
    m = load_manifest(d)
    server = m["tools"][0]
    program = str((d / MCP).resolve())
    assert server["command"] == program and " " in program  # 裸路径，原样
    assert shlex.split(m["runtime"]["run"]) == [str((d / RUN).resolve())]  # shell 命令行：引号被 shell 剥掉
    with pytest.raises(FileNotFoundError):
        subprocess.run([shlex.join([program])], check=False, timeout=5)  # 带引号的当程序名就是找不到

    base = (d / "module.yaml").read_text(encoding="utf-8")
    (d / "module.yaml").write_text(
        base.replace(f"command: ./{MCP}\n", f"command: ./{MCP} serve --fast\n").replace('    args: ["serve"]\n', ""),
        encoding="utf-8")
    server = load_manifest(d)["tools"][0]
    assert server["command"] == program and server["args"] == ["serve", "--fast"]  # 连参数一起写的：参数归 args


def test_load_manifest_rejects_bad_declarations(isolated_root):
    from infrastructure.module_manifest import ManifestError, load_manifest

    d = make_module(isolated_root)
    base = (d / "module.yaml").read_text(encoding="utf-8")

    def write(text: str) -> None:
        (d / "module.yaml").write_text(text, encoding="utf-8")

    write(base.replace("events: [demo.tick]", "events: [other.tick]"))
    with pytest.raises(ManifestError, match="命名空间"):
        load_manifest(d)  # 越命名空间
    write(base.replace(f"run: ./{RUN}", 'run: ""'))
    with pytest.raises(ManifestError, match="managed"):
        load_manifest(d)  # 托管但没给 run
    write(base.replace("kind: external", "kind: inprocess"))
    with pytest.raises(ManifestError, match="first-party"):
        load_manifest(d)  # 第三方不许 inprocess
    write(base.replace("mcp: existing-elsewhere", "mcp: Bad Name"))
    with pytest.raises(ManifestError, match="mcp 名不合法"):
        load_manifest(d)
    (d / "module.yaml").unlink()
    with pytest.raises(ManifestError, match="module.yaml"):
        load_manifest(d)
    with pytest.raises(ManifestError, match="不存在"):
        load_manifest(isolated_root / "nope")


def test_restart_backoff_ceiling_can_be_declared(isolated_root):
    """runtime.restart.max_backoff：崩溃退避的上限，默认 60 秒。写成什么单位都归一成秒，监督器照它来。"""
    from application.api import module_routes as mr
    from infrastructure import connector_supervisor as cs
    from infrastructure.module_manifest import ManifestError, duration_seconds, load_manifest

    assert duration_seconds(5) == 5.0 and duration_seconds("60s") == 60.0 and duration_seconds("2m") == 120.0
    assert duration_seconds("1.5h") == 5400.0 and duration_seconds("500ms") == 0.5
    assert duration_seconds("soon") is None and duration_seconds(True) is None

    d = make_module(isolated_root, "slow", version="0.3.0")
    base = (d / "module.yaml").read_text(encoding="utf-8")

    def write(runtime_extra: str) -> None:
        (d / "module.yaml").write_text(base.replace(f"  run: ./{RUN}\n", f"  run: ./{RUN}\n" + runtime_extra), encoding="utf-8")

    write("  restart: {max_backoff: 2m}\n")
    assert load_manifest(d)["runtime"]["restart"] == {"max_backoff_s": 120.0}
    write("  restart: {max_backoff: soon}\n")
    with pytest.raises(ManifestError, match="max_backoff"):
        load_manifest(d)

    write("  restart: {max_backoff: 5s}\n")
    manifest = load_manifest(d)
    _call(mr.handle_install_module, {"path": str(d)})
    spec = cs.SUPERVISOR.specs_from_store()[0]
    assert spec.module_id == "slow" and spec.max_backoff_s == 5.0


def test_manifest_allows_empty_events_and_emit_alias(isolated_root):
    """契约必填、内容可空（只供工具的模块）；auth.emit 可顶替 events 当授权书。"""
    import shlex

    from infrastructure.module_manifest import load_manifest

    d = make_module(isolated_root, "quiet")
    (d / "module.yaml").write_text(
        "name: quiet\nruntime: external\nevents: []\n"
        "tools:\n  - mcp: quiet\n    transport: stdio\n    command: ./mcp.sh\n", encoding="utf-8")
    m = load_manifest(d)
    assert m["events"] == [] and m["runtime"] == {"kind": "external"}  # 没有 run：不拉起进程

    (d / "module.yaml").write_text(
        "name: quiet\nruntime:\n  kind: external\n  run_mode: manual\n  run: ./run.sh\n"
        "auth:\n  emit: [quiet.ping]\n", encoding="utf-8")
    m = load_manifest(d)
    assert [e["id"] for e in m["events"]] == ["quiet.ping"]
    # 模块目录在带空格的路径下时，命令串里的路径会被 shell 引号包住（交给 shell 的写法，
    # 是对的）——所以按「解析出来的第一个词」比，不按命令串的结尾比。
    run = shlex.split(m["runtime"]["run"])
    assert m["runtime"]["run_mode"] == "manual" and len(run) == 1 and run[0].endswith("run.sh")


# ───────────────── 登记表：登记或更新 + 数据目录 ─────────────────


def test_store_upsert_first_install_then_reinstall(isolated_root):
    from infrastructure.module_manifest import load_manifest
    from infrastructure.module_store import STORE

    d = make_module(isolated_root, version="0.1.0")
    first = STORE.upsert(load_manifest(d))
    assert first["created"] is True and first["token"].startswith("dlk_")
    rec = first["record"]
    assert rec["source_dir"] == str(d.resolve()) and rec["enabled"] is True and rec["config"] == {}
    assert rec["tools"][1] == {"mcp": "existing-elsewhere", "ref_only": True}  # 引用型标记留着

    # 运行期改过的东西：停用、业务参数、扩过的事件
    STORE.set_enabled("demo", False)
    STORE.set_config("demo", {"speed": 9})
    STORE.update_events("demo", ["demo.extra"])

    second = STORE.upsert(load_manifest(make_module(isolated_root, version="0.3.0")))
    assert second["created"] is False and second["token"] == ""  # 重装不换令牌
    rec = second["record"]
    assert rec["version"] == "0.3.0"                 # 声明字段更新
    assert rec["enabled"] is False and rec["config"] == {"speed": 9}  # 运行期状态不动
    assert rec["events"] == ["demo.tick", "demo.extra"]  # 授权书取并集
    assert STORE.verify_token(first["token"]) is not None


def test_data_dir_files_are_private(isolated_root):
    from infrastructure.module_store import STORE, module_data_dir

    out = STORE.register("priv", ["priv.e"])
    STORE.write_connection("priv", out["token"], "http://127.0.0.1:8642")
    STORE.write_config_file("priv", {"speed": 3})
    conn = module_data_dir("priv") / "connection.json"
    assert json.loads(conn.read_text(encoding="utf-8")) == {
        "token": out["token"], "gateway_url": "http://127.0.0.1:8642", "module_id": "priv"}
    assert json.loads((module_data_dir("priv") / "config.json").read_text(encoding="utf-8")) == {"speed": 3}
    if not IS_WINDOWS:
        # POSIX 权限位。Windows 没有 chmod 权限位语义（只能切只读位）——私密性
        # 由数据目录所在的用户目录 ACL 负责
        for name in ("connection.json", "config.json"):
            mode = stat.S_IMODE((module_data_dir("priv") / name).stat().st_mode)
            assert mode == 0o600  # 明文令牌：只给本用户
    STORE.clear_connection("priv")
    assert not conn.exists() and STORE.clear_connection("priv") is None  # 再清一次不炸


# ───────────────── 接口：预览 / 安装 / 启停 / 令牌 / 配置 / 卸载 ─────────────────


def test_preview_shows_authorization_items_without_installing(isolated_root):
    from application.api import module_routes as mr
    from infrastructure.module_store import STORE

    d = make_module(isolated_root)
    status, body = _call(mr.handle_preview_module, {"path": str(d)})
    assert status == 200 and body["ok"] is True
    mf = body["manifest"]
    assert mf["id"] == "demo" and mf["launch_now"] is True and mf["installed"] is False
    assert [e["id"] for e in mf["events"]] == ["demo.tick"]
    assert mf["server_count"] == 1 and mf["skills"] == ["demo-skill"]
    assert STORE.get("demo") is None  # 预览不落任何东西
    assert STORE.list() == []

    status, body = _call(mr.handle_preview_module, {"path": str(isolated_root / "empty")})
    assert status == 400 and body["ok"] is False and body["errors"]
    assert _call(mr.handle_preview_module, {})[0] == 400


def test_install_launches_managed_process_with_credentials(isolated_root, monkeypatch):
    """安装一个入口装完：登记 → 事件类型 → 凭据文件 → MCP 服务 → 托管立即拉起。"""
    from application.api import module_routes as mr
    from domain.lifecycle.event_registry import get_event_type
    from infrastructure.module_store import STORE, module_data_dir

    mcp_calls = _recorder(monkeypatch)
    d = make_module(isolated_root)
    # conftest._seal_real_master 把 API_SERVER_PORT 钉成 1（单测不得打真机）；
    # 本用例断言出厂默认网关地址，按契约显式自设端口。
    monkeypatch.setenv("API_SERVER_PORT", "8642")
    status, body = _call(mr.handle_install_module, {"path": str(d)})
    assert status == 201 and body["created"] is True
    token = body["token"]
    assert token.startswith("dlk_")
    assert get_event_type("demo.tick") is not None            # 事件类型入注册表
    assert mcp_calls == [[                                 # 声明的服务交给写入器（引用型也在名单里）
        {"mcp": "demo", "transport": "stdio", "command": str((d / MCP).resolve()),
         "args": ["serve"], "open_via": "status"},
        {"mcp": "existing-elsewhere", "ref_only": True}]]
    conn = json.loads((module_data_dir("demo") / "connection.json").read_text(encoding="utf-8"))
    assert conn["token"] == token and conn["gateway_url"].endswith(":8642")
    # 托管进程：拉起、拿到凭据、工作目录是模块目录
    assert wait_until(lambda: _proc_state("demo") == "running")
    assert wait_until(lambda: _env_lines(d) and len(_env_lines(d)) == 3)
    env = _env_lines(d)
    assert env == [token, conn["gateway_url"], str(module_data_dir("demo"))]

    # 重复安装 = 更新声明，令牌不变，进程不重启
    pid_before = _proc_state("demo", "pid")
    make_module(isolated_root, version="0.4.0")
    status, body = _call(mr.handle_install_module, {"path": str(d)})
    assert status == 200 and body["created"] is False and body["token"] == ""
    assert body["record"]["version"] == "0.4.0"
    assert STORE.verify_token(token) is not None
    assert _proc_state("demo", "pid") == pid_before


def test_install_manual_module_registers_but_does_not_launch(isolated_root, monkeypatch):
    from application.api import module_routes as mr
    from infrastructure.connector_supervisor import SUPERVISOR

    _recorder(monkeypatch)
    d = make_module(isolated_root, "solo", run_mode="manual")
    status, body = _call(mr.handle_install_module, {"path": str(d)})
    assert status == 201 and body["process"] is None
    assert SUPERVISOR.status() == {}
    assert not (d / "env.txt").exists()


def test_enable_switch_reconciles_process(isolated_root, monkeypatch):
    from application.api import module_routes as mr
    from infrastructure.connector_supervisor import SUPERVISOR

    _recorder(monkeypatch)
    d = make_module(isolated_root)
    _call(mr.handle_install_module, {"path": d})
    assert wait_until(lambda: _proc_state("demo") == "running")
    pid_on = _proc_state("demo", "pid")

    status, body = _call(mr.handle_patch_module, {"enabled": False}, mid="demo")
    assert status == 200 and body["record"]["enabled"] is False and body["process"] is None
    assert wait_until(lambda: not _pid_alive(pid_on))              # 开关关 = 进程停
    assert SUPERVISOR.status() == {}                                # 且不再归监督器管（不会被重拉）

    status, body = _call(mr.handle_patch_module, {"enabled": True}, mid="demo")
    assert status == 200 and body["record"]["enabled"] is True
    assert wait_until(lambda: _proc_state("demo") == "running")
    assert _proc_state("demo", "pid") != pid_on                     # 开 = 重新拉起


def test_crashed_process_is_restarted(isolated_root, monkeypatch):
    """杀掉托管进程 → 非 0 退出 → 退避后自动重拉。"""
    from application.api import module_routes as mr

    _recorder(monkeypatch)
    _call(mr.handle_install_module, {"path": make_module(isolated_root)})
    assert wait_until(lambda: _proc_state("demo") == "running")
    pid = _proc_state("demo", "pid")
    os_kill(pid)
    assert wait_until(lambda: _proc_state("demo", "restarts") == 1
                      and _proc_state("demo") == "running", timeout=10.0)
    assert _proc_state("demo", "pid") != pid


def test_rotate_restarts_with_new_token(isolated_root, monkeypatch):
    from application.api import module_routes as mr
    from infrastructure.module_store import STORE, module_data_dir

    _recorder(monkeypatch)
    d = make_module(isolated_root)
    _call(mr.handle_install_module, {"path": str(d)})
    assert wait_until(lambda: _proc_state("demo") == "running")
    old = json.loads((module_data_dir("demo") / "connection.json").read_text(encoding="utf-8"))["token"]

    status, body = _call(mr.handle_rotate_token, mid="demo")
    assert status == 200 and body["token"] != old and STORE.verify_token(old) is None
    assert json.loads((module_data_dir("demo") / "connection.json").read_text(encoding="utf-8"))["token"] == body["token"]
    assert wait_until(lambda: (d / "env.txt").exists()
                      and (d / "env.txt").read_text(encoding="utf-8").split()[0].strip('"') == body["token"])


def test_revoke_stops_process_and_blocks_launch(isolated_root, monkeypatch):
    from application.api import module_routes as mr
    from infrastructure.connector_supervisor import SUPERVISOR
    from infrastructure.module_store import STORE, module_data_dir

    _recorder(monkeypatch)
    _call(mr.handle_install_module, {"path": make_module(isolated_root)})
    assert wait_until(lambda: _proc_state("demo") == "running")
    pid = _proc_state("demo", "pid")
    status, _ = _call(mr.handle_revoke_token, mid="demo")
    assert status == 200
    assert not (module_data_dir("demo") / "connection.json").exists()
    assert wait_until(lambda: not _pid_alive(pid))              # 没凭据的托管进程停掉
    assert SUPERVISOR.status() == {}                            # 且不归监督器管
    assert [s.module_id for s in SUPERVISOR.specs_from_store()] == []
    assert STORE.has_token("demo") is False
    # 轮换 = 重新具备拉起条件
    _call(mr.handle_rotate_token, mid="demo")
    assert wait_until(lambda: _proc_state("demo") == "running")


def test_config_save_writes_file_and_restarts(isolated_root, monkeypatch):
    from application.api import module_routes as mr
    from infrastructure.module_store import module_data_dir

    _recorder(monkeypatch)
    _call(mr.handle_install_module, {"path": make_module(isolated_root)})
    assert wait_until(lambda: _proc_state("demo") == "running")
    pid = _proc_state("demo", "pid")

    status, body = _call(mr.handle_put_config, {"config": {"speed": 7}}, mid="demo")
    assert status == 200
    assert json.loads((module_data_dir("demo") / "config.json").read_text(encoding="utf-8")) == {"speed": 7}
    assert wait_until(lambda: _proc_state("demo", "pid") not in (None, pid))  # 托管中：重启生效
    pid2 = _proc_state("demo", "pid")
    status, body = _call(mr.handle_put_config, {"config": {"speed": 7}}, mid="demo")  # 同值再存
    assert _proc_state("demo", "pid") == pid2                            # 不重启
    assert _call(mr.handle_put_config, {"config": "x"}, mid="demo")[0] == 400
    assert _call(mr.handle_put_config, {"config": {}}, mid="nope")[0] == 404


def test_uninstall_cleans_everything(isolated_root, monkeypatch):
    from application.api import module_routes as mr
    from domain.lifecycle.event_registry import get_event_type
    from infrastructure.connector_supervisor import SUPERVISOR
    from infrastructure.module_store import STORE, module_data_dir

    _recorder(monkeypatch)
    _call(mr.handle_install_module, {"path": make_module(isolated_root)})
    assert wait_until(lambda: _proc_state("demo") == "running")
    pid = _proc_state("demo", "pid")
    assert module_data_dir("demo").is_dir()

    status, body = _call(mr.handle_delete_module, mid="demo")
    assert status == 200 and body["ok"] is True
    assert wait_until(lambda: not _pid_alive(pid))            # 先停进程
    assert STORE.get("demo") is None and get_event_type("demo.tick") is None
    assert SUPERVISOR.status() == {} and not module_data_dir("demo").exists()
    assert _call(mr.handle_delete_module, mid="demo")[0] == 404


def test_logs_restart_and_discover_endpoints(isolated_root, monkeypatch):
    from application.api import module_routes as mr

    _recorder(monkeypatch)
    d = make_module(isolated_root)
    # 自带模块目录 = <项目根>/modules/*/module.yaml；发现接口只列带声明的
    builtin = isolated_root / "modules" / "builtin"
    builtin.mkdir(parents=True)
    (builtin / "module.yaml").write_text("name: builtin\nevents: []\n", encoding="utf-8")
    (isolated_root / "modules" / "not-a-module").mkdir()
    (isolated_root / "modules" / "broken").mkdir()
    (isolated_root / "modules" / "broken" / "module.yaml").write_text(
        "name: broken\nruntime:\n  kind: external\n  run_mode: managed\n", encoding="utf-8")

    resp = asyncio.run(mr.handle_discover_modules(_FakeRequest()))
    found = {m["id"]: m for m in json.loads(resp.text)["modules"]}
    assert set(found) == {"builtin", "broken"}
    assert found["builtin"]["installed"] is False and found["builtin"]["error"] == ""
    assert "managed" in found["broken"]["error"]  # 读不通的也列出来并带原因（托管没给 run）

    _call(mr.handle_install_module, {"path": d})
    assert wait_until(lambda: _proc_state("demo") == "running")
    pid = _proc_state("demo", "pid")
    status, body = _call(mr.handle_restart_module, mid="demo")
    assert status == 200
    assert wait_until(lambda: _proc_state("demo", "pid") not in (None, pid))
    status, body = _call(mr.handle_module_logs, mid="demo")
    assert status == 200 and "spawn module=demo" in body["log"]
    assert _call(mr.handle_module_logs, mid="nope")[0] == 404
    assert _call(mr.handle_restart_module, mid="nope")[0] == 404


def test_list_carries_process_state_tool_counts_and_skills(isolated_root, monkeypatch):
    from application.api import module_routes as mr

    _recorder(monkeypatch)
    monkeypatch.setattr(mr, "_tool_counts", lambda servers: {"demo": 11} if servers else {})
    _call(mr.handle_install_module, {"path": make_module(isolated_root)})
    status, body = _call(mr.handle_list_modules)
    row = body["modules"][0]
    assert row["id"] == "demo" and row["tool_counts"] == {"demo": 11}
    assert row["skills"] == ["demo-skill"]
    assert wait_until(lambda: _proc_state("demo") == "running")
    status, body = _call(mr.handle_list_modules)
    assert body["modules"][0]["process"]["state"] == "running"


def test_sync_module_mcp_servers(monkeypatch):
    """声明的服务整份写入并标记归属；不再声明的撤掉；别人配置的不碰；引用型不写。"""
    from application.api import module_routes as mr
    from application.api import system_routes as sr
    import interfaces.tools.mcp_tools as mt

    store = {
        "demo": {"transport": "stdio", "command": "/old", "module": "demo"},
        "gone": {"transport": "http", "url": "http://x/mcp", "module": "demo"},
        "other": {"transport": "http", "url": "http://y/mcp"},
    }
    written: dict = {}
    monkeypatch.setattr(sr, "_read_mcp_servers", lambda: json.loads(json.dumps(store)))
    monkeypatch.setattr(sr, "_write_mcp_servers", lambda s: written.update(s))
    reloaded: list[int] = []
    monkeypatch.setattr(mt, "reload_mcp_tools", lambda: reloaded.append(1) or {"tools": 3, "failed": ["demo"]})
    notes = mr.sync_module_mcp_servers("demo", [
        {"mcp": "demo", "transport": "stdio", "command": "/abs/mcp.sh", "args": ["serve"], "open_via": "status"},
        {"mcp": "other", "ref_only": True},
    ])
    assert written["demo"] == {"transport": "stdio", "command": "/abs/mcp.sh", "args": ["serve"],
                               "open_via": "status", "module": "demo"}
    assert "gone" not in written
    assert written["other"] == store["other"]
    assert reloaded == [1]
    assert any("gone" in n for n in notes) and any("demo" in n for n in notes)  # 撤掉的 + 热载失败的都如实提示
    assert mr.sync_module_mcp_servers("nobody", []) == []        # 名下没有服务、也没有要装的：不写不热载


# ───────────────── 网关：instance="*" ─────────────────


def test_gateway_broadcast_to_subscribed_instances(isolated_root, monkeypatch):
    """广播 = 活跃实例里订阅了该事件类型的才收；和入队闸同一个判定。"""
    import domain.lifecycle.events as events_mod
    import infrastructure.config as config_module
    from application.api.module_routes import register_module_events
    from infrastructure.module_store import STORE

    out = STORE.register("bc", ["bc.tick"])
    register_module_events("bc", [{"id": "bc.tick"}])
    monkeypatch.setattr(config_module, "discover_active_instances",
                        lambda: ["i-sub", "i-none", "i-all"])
    subs = {"i-sub": {"bc.tick"}, "i-none": {"other.kind"}, "i-all": None}  # None = 缺文件，全收
    monkeypatch.setattr(events_mod, "_load_event_subscriptions", lambda iid: subs[iid])
    captured: list[tuple[str, str]] = []

    def fake_emit(kind, payload=None, fire_at=None, channel=None):
        captured.append((kind, events_mod._get_instance_channel()))
        return len(captured)

    monkeypatch.setattr(events_mod, "emit_event", fake_emit)
    headers = {"Authorization": f"Bearer {out['token']}"}

    status, body = _call(_gateway(), {"type": "bc.tick", "payload": {}, "instance": "*"}, headers=headers)
    assert status == 201 and body["instance"] == "*"
    assert body["instances"] == ["i-all", "i-sub"]           # 未订阅的不收；收件人排序后回给模块
    assert body["event_ids"] == {"i-sub": 1, "i-all": 2}     # 每个收件人各入一条账
    assert sorted(captured) == [("bc.tick", "instance:i-all"), ("bc.tick", "instance:i-sub")]

    captured.clear()
    status, body = _call(_gateway(), {"type": "bc.tick", "payload": {}, "instance": "*"}, headers=headers)
    assert status == 201
    subs["i-sub"] = {"other.kind"}
    del subs["i-all"]
    subs["i-all"] = {"other.kind"}
    status, body = _call(_gateway(), {"type": "bc.tick", "payload": {}, "instance": "*"}, headers=headers)
    assert status == 409 and body["error"] == "no_subscribed_instance"


def test_gateway_default_target_unchanged(isolated_root, monkeypatch):
    """不写 instance 仍是原行为：第一个活跃实例。"""
    import domain.lifecycle.events as events_mod
    import infrastructure.config as config_module
    from application.api.module_routes import register_module_events
    from infrastructure.module_store import STORE

    out = STORE.register("one", ["one.tick"])
    register_module_events("one", [{"id": "one.tick"}])
    monkeypatch.setattr(config_module, "discover_active_instances", lambda: ["i-first", "i-second"])
    seen: list[str] = []
    monkeypatch.setattr(events_mod, "emit_event",
                        lambda kind, payload=None, fire_at=None, channel=None:
                        seen.append(events_mod._get_instance_channel()) or 5)
    status, body = _call(_gateway(), {"type": "one.tick", "payload": {}},
                         headers={"Authorization": f"Bearer {out['token']}"})
    assert status == 201 and body["instance"] == "i-first" and body["event_id"] == 5
    assert seen == ["instance:i-first"]


def _gateway():
    from application.api.module_routes import handle_gateway_event

    return handle_gateway_event


# ───────────────── 进程小工具 ─────────────────


def _proc_state(mid: str, key: str = "state"):
    from infrastructure.connector_supervisor import SUPERVISOR

    st = SUPERVISOR.status().get(mid)
    return None if st is None else st.get(key)


def _pid_alive(pid) -> bool:
    """探活走兼容层（Windows 上 os.kill(pid, 0) 是杀进程，不是探活）。"""
    from infrastructure.platform_compat import pid_alive

    return bool(pid) and pid_alive(pid)


def os_kill(pid):
    """硬杀（连子进程）：Windows 上测试模块是 .cmd 包装器，真干活的 python 是它的子进程。"""
    from infrastructure.platform_compat import term_tree

    term_tree(pid, hard=True)


# ───────────────── 技能层：模块捆绑技能进查找链 ─────────────────


def test_module_skills_join_search_chain(isolated_root, monkeypatch):
    import infrastructure.config as config_module
    from infrastructure.module_manifest import load_manifest
    from infrastructure.module_store import STORE
    from interfaces.skills import (
        get_module_skills_dirs, load_skill_metadata, skill_search_bases,
    )

    monkeypatch.setattr(config_module, "get_app_instance_id", lambda instance_id=None: "iid-1")
    assert get_module_skills_dirs() == []  # 没装模块：没有这一层

    d = make_module(isolated_root)
    STORE.upsert(load_manifest(d))
    assert get_module_skills_dirs() == [d.resolve() / "skills"]
    bases = skill_search_bases("iid-1")
    assert [source for source, _ in bases] == ["instance", "system", "module"]
    assert bases[-1][1] == d.resolve() / "skills"
    meta = load_skill_metadata("demo-skill", "iid-1")
    assert meta is not None and meta["description"] == "演示技能"
    assert load_skill_metadata("no-such-skill", "iid-1") is None

    # 同名技能：实例目录里的优先于模块捆绑的
    inst = isolated_root / "apps" / "iid-1" / "skills" / "demo-skill"
    inst.mkdir(parents=True)
    (inst / "SKILL.md").write_text("---\nname: demo-skill\ndescription: 实例版\n---\n", encoding="utf-8")
    assert load_skill_metadata("demo-skill", "iid-1")["description"] == "实例版"

    from interfaces.tools.skills_tool import _find_skill
    assert _find_skill("demo-skill") == inst / "SKILL.md"


# ───────────────── MCP 桥：open_via 工具组 ─────────────────


def _fake_mcp(monkeypatch, tools_by_server: dict[str, list[dict]]):
    import infrastructure.mcp_client as mc
    import interfaces.tools.mcp_tools as mt
    from interfaces.tools.registry import ToolRegistry

    reg = ToolRegistry()
    monkeypatch.setattr(mt, "registry", reg)

    async def fake_list(server):
        return tools_by_server.get(server, [])

    def tool(name):
        return {"name": name, "description": f"tool {name}",
                "inputSchema": {"type": "object", "properties": {}}}

    for server in tools_by_server:
        tools_by_server[server] = [tool(n) for n in tools_by_server[server]]
    monkeypatch.setattr(mc, "list_server_tools", fake_list)
    monkeypatch.setattr(mc, "_server_cfg", lambda s: {"command": "x"})
    return reg, mt


def test_open_via_makes_a_tool_group(monkeypatch):
    """开门工具照常可见并声明 reveals；其余工具授予制，调通开门才放出。"""
    reg, mt = _fake_mcp(monkeypatch, {"demo": ["status", "do_a", "do_b"]})
    assert mt.register_server("demo", open_via="status") == 3
    opener = reg._tools["mcp_demo_status"]
    assert opener.reveals_tools_on == ("mcp_demo_do_a", "mcp_demo_do_b")
    assert not opener.metadata.get("service_only")
    for name in ("mcp_demo_do_a", "mcp_demo_do_b"):
        assert reg._tools[name].metadata["service_only"] is True
        assert reg._tools[name].reveals_tools_on == ()


def test_open_via_missing_tool_is_ignored(monkeypatch):
    reg, mt = _fake_mcp(monkeypatch, {"demo": ["do_a"]})
    mt.register_server("demo", open_via="nope")
    assert not reg._tools["mcp_demo_do_a"].metadata.get("service_only")
    assert reg._tools["mcp_demo_do_a"].reveals_tools_on == ()


def test_configured_server_reads_open_via_from_config(monkeypatch):
    """导入期与热载共用的一条注册路径：open_via 等高级键来自 local.yaml 的服务配置。"""
    reg, mt = _fake_mcp(monkeypatch, {"demo": ["status", "do_a"], "plain": ["x"]})
    mt._register_configured_server("demo", {"transport": "stdio", "command": "x", "open_via": " status "})
    mt._register_configured_server("plain", {"transport": "stdio", "command": "x", "open_via": ""})
    assert reg._tools["mcp_demo_status"].reveals_tools_on == ("mcp_demo_do_a",)
    assert reg._tools["mcp_demo_do_a"].metadata["service_only"] is True
    assert not reg._tools["mcp_plain_x"].metadata.get("service_only")


def test_mcp_server_put_accepts_advanced_keys(monkeypatch):
    """设置页保存 MCP 服务：高级键 body 带了以 body 为准（空值=清除），没带保留原值。"""
    from application.api import system_routes as sr

    current = {"demo": {"transport": "stdio", "command": "/old", "open_via": "status",
                        "module": "demo", "exclude_tools": ["x"]}}
    written: dict = {}
    monkeypatch.setattr(sr, "_read_mcp_servers", lambda: json.loads(json.dumps(current)))
    monkeypatch.setattr(sr, "_write_mcp_servers", lambda s: written.update(s))
    monkeypatch.setattr(sr, "_reload_mcp_tools", lambda: {"tools": 2, "failed": []})
    status, body = _call(sr._handle_mcp_server_put,
                         {"transport": "stdio", "command": "/new", "open_via": "status",
                          "instance_hidden": True}, name="demo")
    assert status == 200 and body["ok"] is True and body["tools"] == 2
    assert written["demo"] == {"transport": "stdio", "command": "/new", "open_via": "status",
                               "instance_hidden": True, "module": "demo", "exclude_tools": ["x"]}
    _call(sr._handle_mcp_server_put,
          {"transport": "stdio", "command": "/new", "open_via": "", "instance_hidden": False}, name="demo")
    assert written["demo"] == {"transport": "stdio", "command": "/new", "instance_hidden": False,
                               "module": "demo", "exclude_tools": ["x"]}


# ───────────────── 命令行：走引擎接口 ─────────────────


def _cli_args(**kw):
    return argparse.Namespace(**{"api_port": None, **kw})


def test_cli_module_commands_talk_to_the_api(monkeypatch, capsys):
    import interfaces.cli.cli as cli

    seen: list[tuple[int, str, str, object]] = []
    record = {"id": "demo", "name": "演示", "version": "0.2.0", "enabled": True,
              "runtime": {"kind": "external", "run_mode": "managed", "run": "/x/run.sh"},
              "events": ["demo.tick"], "tools": [{"mcp": "demo"}], "tool_counts": {"demo": 11},
              "source_dir": "/x", "description": "演示模块", "process": {"state": "running", "pid": 4242}}

    def fake_request(port, method, path, body=None, timeout=90.0):
        seen.append((port, method, path, body))
        if method == "GET" and path == "/api/modules":
            return 200, {"ok": True, "modules": [record]}
        if method == "PATCH":
            return 200, {"ok": True, "record": {**record, "enabled": body["enabled"]},
                         "process": {"state": "running"} if body["enabled"] else None}
        if method == "POST" and path == "/api/modules/install":
            return 201, {"ok": True, "module_id": "demo", "created": True, "token": "dlk_new",
                         "record": record, "process": {"state": "running"}, "notes": ["已写入 MCP 服务：demo"]}
        return 200, {"ok": True}

    monkeypatch.setattr(cli, "_module_request", fake_request)
    monkeypatch.setattr(cli, "_meta_api_port", lambda: None)
    monkeypatch.setenv("API_SERVER_PORT", "8642")

    assert cli._module_list(_cli_args()) == 0
    out = capsys.readouterr().out
    assert "demo" in out and "托管 · 启用 · 进程：运行中 pid=4242" in out and "11 个工具" in out
    assert seen[-1][:3] == (8642, "GET", "/api/modules")

    assert cli._module_install(_cli_args(path="/x")) == 0
    out = capsys.readouterr().out
    assert "dlk_new" in out and "已写入 MCP 服务：demo" in out
    assert "托管 · 启用 · 进程：运行中" in out  # 进程状态取安装回话里带的那份，不是登记记录
    assert seen[-1][2:] == ("/api/modules/install", {"path": "/x"})

    assert cli._module_enable(_cli_args(id="demo"), False) == 0
    out = capsys.readouterr().out
    assert "已停用 · 进程：已停止" in out  # 托管模块开关关着：进程已停，不是"不归引擎管"
    assert seen[-1][2:] == ("/api/modules/demo", {"enabled": False})

    assert cli._module_uninstall(_cli_args(id="demo", yes=True)) == 0
    assert seen[-1][:3] == (8642, "DELETE", "/api/modules/demo")


def test_cli_reports_unreachable_engine(monkeypatch, capsys):
    import interfaces.cli.cli as cli

    monkeypatch.setattr(cli, "_module_request",
                        lambda *a, **k: (0, {"ok": False, "error": "引擎不可达"}))
    assert cli._module_list(_cli_args(api_port=8642)) == 1
    out = capsys.readouterr().out
    assert "连接失败" in out and "digital-life start" in out
