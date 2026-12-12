"""安装包体检脚本（mac-app/tests/installer_smoke.py）。

体检脚本自己也是「检查问题」的工具，它自己先不能误报/漏报：
- 接口体检：拿一个假引擎（本机回环上的桩服务）验通过/不通过两种走向；
- 页面体检：拿一个假的 WebView2 调试口（HTTP 列表 + WebSocket）验——这段在
  Mac 上没法用真壳验，云端又要靠它判红，先在这里把协议走通；页面晚出来要等、
  等不来的问题不白等；
- 日志体检：一段 Traceback 只算一处、真正的异常行要带上、INFO 里的 error 字样不误伤；
- 进程查询：查失败不能读成「没有」；
- 全流程（装/跑/杀/卸）：Windows 专属，云端 CI 真跑；这里把装/卸/查进程/杀进程
  换成假的，在 Mac 上把控制流走一遍——查不到进程就停、收尾失败不盖结论、
  卸载残留要报、安装路径带空格/中文照常。
标「Windows 专属」的用例只在 Windows 上跑（云端引擎测试 job 会真跑）。
"""
from __future__ import annotations

import base64
import importlib.util
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self

import pytest

REPO = Path(__file__).resolve().parents[1]
PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
PAGE_HTML = "<html><body>" + "页面内容" * 20000 + "</body></html>"
GOOD_SHELL = {"os": "windows", "native_voice": False, "voice_autostart": False}
PASS, FAIL = "pass", "fail"       # 与体检脚本的 Report 同一套状态字（参数表在收集期就要用）


def _json(data) -> str:
    return json.dumps(data, ensure_ascii=False)


def _dead_port() -> int:
    """一个确定没人听的端口（bind 后立刻放掉）。测试里凡是要「调试口没开」都用它——
    写死 9222 的话，本机谁开着调试口，用例就跟着别人的环境走。"""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def smoke() -> Any:
    path = REPO / "mac-app" / "tests" / "installer_smoke.py"
    spec = importlib.util.spec_from_file_location("dl_installer_smoke", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    saved, sys.dont_write_bytecode = sys.dont_write_bytecode, True    # 不在 mac-app 源码目录留 __pycache__
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = saved
    return module


# ──────────────────── 假引擎：本机回环上的桩服务 ────────────────────


class _StubEngine:
    """按路径回放状态码/正文；instances 数量可调（模拟首启预置还没建好）。"""

    def __init__(self, *, health=200, instances=2, app=200, metrics=200) -> None:
        self.routes: dict = {
            "/health": (health, _json({"status": "ok"} if health == 200 else {"status": "down"})),
            "/app": (app, PAGE_HTML if app == 200 else "<html><body>oops</body></html>"),
            "/api/employee/instances": (200, _json({"current": None, "instances": [
                {"id": f"i{n}", "display_name": name}
                for n, name in enumerate(("小满", "小力")[:instances])]})),
            "/api/app/metrics": (metrics, _json({"ok": True, "rss_mb": 123.4, "instances": []})),
        }
        self.counts: dict = {}
        self.lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # http.server 的约定名
                with outer.lock:
                    outer.counts[self.path] = outer.counts.get(self.path, 0) + 1
                    code, body = outer.routes.get(self.path, (404, "{}"))
                self.send_response(code)
                self.send_header("Content-Type", "text/html; charset=utf-8" if self.path == "/app" else "application/json")
                self.end_headers()
                self.wfile.write(body.encode("utf-8"))

            def log_message(self, *args):  # 静音
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def set(self, path: str, code: int, body: str) -> None:
        with self.lock:
            self.routes[path] = (code, body)

    def __enter__(self) -> Self:
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.server.shutdown()
        self.server.server_close()


def _statuses(report) -> dict:
    return {i["name"]: i["status"] for i in report.items}


@pytest.fixture(autouse=True)
def _reset_fake_page_url():
    # 类属性会被用例改写，逐例复位；重试间隔缩到毫秒级（线上 2 秒是给 WebView2 冷启动的）
    _CdpListHandler.page_url = "http://127.0.0.1:8765/app"
    _CdpListHandler.hide_page_calls = 0
    _CdpListHandler.list_calls = 0


# ──────────────────── 接口体检 ────────────────────


def test_probe_passes_end_to_end_when_engine_and_page_are_healthy(smoke, tmp_path, fake_cdp):
    """假引擎 + 假页面调试口：全流程口径下每一项都该绿，截图落盘。"""
    report = smoke.Report("t")
    with _StubEngine() as stub:
        _CdpListHandler.page_url = stub.url + "/app"
        assert smoke.probe(report, stub.url, None, fake_cdp["http"], "windows", boot_timeout=5, strict=True,
                           skip_logs=True, out=tmp_path) is True
    assert _statuses(report) == {
        "引擎健康（/health）": "pass", "出厂预置已建（小满 + 小力）": "pass", "主页面能取（/app）": "pass",
        "指标接口（/api/app/metrics）": "pass", "页面体检（壳的能力声明 + 截图）": "pass"}
    assert (tmp_path / "smoke-app.png").read_bytes() == PNG_1PX
    assert fake_cdp["seen"]["origin"] is None                 # 不带 Origin，否则真调试口会拒连
    # 读状态一次 + 截图一次（截图前会再读一遍状态确认还是那一页）；页面是好的就不该反复等
    assert fake_cdp["seen"]["methods"] == ["Runtime.evaluate", "Runtime.evaluate", "Page.captureScreenshot"]
    assert _CdpListHandler.list_calls == 2


def test_probe_waits_for_factory_presets_then_passes(smoke):
    """首启预置是异步建的：先只看到 1 个，过一会儿才 2 个——要等，不能一枪判死。"""
    report = smoke.Report("t")
    with _StubEngine(instances=1) as stub:
        def _top_up():
            for _ in range(40):
                if stub.counts.get("/api/employee/instances"):
                    break
                threading.Event().wait(0.05)
            stub.set("/api/employee/instances", 200, _json(
                {"current": None, "instances": [{"id": "a", "display_name": "小满"}, {"id": "b", "display_name": "小力"}]}))
        threading.Thread(target=_top_up, daemon=True).start()
        assert smoke.probe(report, stub.url, None, _dead_port(), "windows", boot_timeout=20, strict=False,
                           skip_logs=True) is True
    assert report.items[1]["status"] == "pass" and "小满、小力" in report.items[1]["detail"]


def test_probe_fails_fast_when_engine_never_comes_up(smoke):
    report = smoke.Report("t")
    assert smoke.probe(report, f"http://127.0.0.1:{_dead_port()}", None, _dead_port(), "windows", boot_timeout=0.5,
                       strict=True, skip_logs=True) is False
    assert [i["name"] for i in report.items] == ["引擎健康（/health）"]   # 引擎没起来：后面的检查不白等
    assert "秒内没好" in report.items[0]["detail"]


@pytest.mark.parametrize("path, broken, item", [
    ("/health", {"health": 500}, "引擎健康（/health）"),
    ("/api/employee/instances", {"instances": 0}, "出厂预置已建（小满 + 小力）"),
    ("/api/app/metrics", {"metrics": 500}, "指标接口（/api/app/metrics）"),
])
def test_probe_flags_each_broken_endpoint(smoke, path, broken, item):
    report = smoke.Report("t")
    with _StubEngine(**broken) as stub:
        smoke.probe(report, stub.url, None, _dead_port(), "windows", boot_timeout=0.6, strict=True,
                    skip_logs=True, page_timeout=0)
    assert _statuses(report)[item] == "fail"
    assert report.failed


def test_probe_flags_a_blank_app_page(smoke):
    report = smoke.Report("t")
    with _StubEngine() as stub:
        stub.set("/app", 200, "<html><body>   </body></html>")
        smoke.probe(report, stub.url, None, _dead_port(), "windows", boot_timeout=5, strict=True,
                    skip_logs=True, page_timeout=0)
    assert _statuses(report)["主页面能取（/app）"] == "fail"


# ──────────────────── 页面体检：假的 WebView2 调试口 ────────────────────


class _CdpListHandler(BaseHTTPRequestHandler):
    """假的 /json/list：一个我们的页面 + 一个不相干的页面（验「认对自己那页」）。
    hide_page_calls>0 时前几次回空表——模拟 WebView2 还没起来（窗口没开）。"""
    ws_port = 0
    page_url = "http://127.0.0.1:8765/app"
    hide_page_calls = 0
    list_calls = 0

    def do_GET(self):  # http.server 的约定名
        type(self).list_calls += 1
        if self.hide_page_calls > 0:
            type(self).hide_page_calls -= 1
            body = "[]"
        else:
            body = json.dumps([
                {"type": "page", "url": self.page_url,
                 "webSocketDebuggerUrl": f"ws://127.0.0.1:{self.ws_port}/devtools/page/1"},
                {"type": "page", "url": "about:blank", "webSocketDebuggerUrl": "ws://127.0.0.1:1/x"},
            ])
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *args):  # 静音
        pass


@pytest.fixture
def fake_cdp():
    """HTTP /json/list + WebSocket（按 CDP 的 Runtime.evaluate / Page.captureScreenshot 回话）。
    断言客户端连接时不带 Origin——带了会被真的调试口拒掉。
    state 是页面当前状态；script 里排着的状态先出（出完回落到 state）——模拟页面从
    「还在加载」变成「加载完」。"""
    websockets = pytest.importorskip("websockets")
    import asyncio

    box: dict = {"state": {"shell": dict(GOOD_SHELL), "bodyClass": "tauri tauri-windows", "nativeVoice": False,
                           "voiceAutostart": False, "title": "Digital Life", "readyState": "complete",
                           "url": "http://127.0.0.1:8765/app", "textLength": 800},
                 "script": [], "seen": {"origin": "unset", "methods": []}}
    ready = threading.Event()

    async def handler(ws):
        box["seen"]["origin"] = ws.request.headers.get("Origin")
        async for raw in ws:
            msg = json.loads(raw)
            box["seen"]["methods"].append(msg["method"])
            if msg["method"] == "Runtime.evaluate":
                current = box["script"].pop(0) if box["script"] else box["state"]
                result = {"result": {"type": "string", "value": json.dumps(current)}}
            else:
                result = {"data": base64.b64encode(PNG_1PX).decode()}
            await ws.send(json.dumps({"id": msg["id"], "result": result}))

    def run():
        async def main():
            async with websockets.serve(handler, "127.0.0.1", 0) as ws_server:
                _CdpListHandler.ws_port = ws_server.sockets[0].getsockname()[1]
                server = ThreadingHTTPServer(("127.0.0.1", 0), _CdpListHandler)
                box["http"] = server.server_address[1]
                threading.Thread(target=server.serve_forever, daemon=True).start()
                ready.set()
                await asyncio.Event().wait()             # 服务到进程结束（daemon 线程）
        asyncio.run(main())

    threading.Thread(target=run, daemon=True).start()
    assert ready.wait(10), "假调试口没起来"
    return box


def test_page_snapshot_reads_state_and_writes_screenshot(smoke, fake_cdp, tmp_path):
    shot = tmp_path / "shots" / "smoke-app.png"
    ok, state = smoke.page_snapshot(f"http://127.0.0.1:{fake_cdp['http']}", "http://127.0.0.1:8765", shot)

    assert ok is True and state["shell"] == GOOD_SHELL
    assert shot.read_bytes() == PNG_1PX
    assert fake_cdp["seen"]["origin"] is None                 # 不带 Origin，否则真调试口会拒连
    assert fake_cdp["seen"]["methods"] == ["Runtime.evaluate", "Page.captureScreenshot"]


def test_page_snapshot_reports_why_it_could_not_read(smoke):
    ok, why = smoke.page_snapshot(f"http://127.0.0.1:{_dead_port()}", "http://127.0.0.1:8765")
    assert ok is False and "远程调试口没开" in why


def test_page_snapshot_ignores_pages_that_are_not_ours(smoke, fake_cdp):
    ok, why = smoke.page_snapshot(f"http://127.0.0.1:{fake_cdp['http']}", "http://127.0.0.1:9999")
    assert ok is False and "没有 http://127.0.0.1:9999 开头的页面" in why


@pytest.mark.parametrize("mutate, expect, needle", [
    (lambda s: s.update(shell={"os": "macos", "native_voice": True}), "fail", "os='macos'"),
    (lambda s: s.update(bodyClass="tauri tauri-macos"), "fail", "窗口样式"),
    (lambda s: s.update(nativeVoice=True), "fail", "不自启收音"),
    (lambda s: s.update(textLength=3), "fail", "白屏"),
    (lambda s: s.update(shell=None), "fail", "没拿到壳的能力声明"),
    (lambda s: None, "pass", "os=windows"),
])
def test_probe_judges_the_page_state_strictly(smoke, tmp_path, fake_cdp, mutate, expect, needle):
    """云端全流程口径：壳声明/窗口样式/语音路由/不白屏，任何一条不对都判红。"""
    mutate(fake_cdp["state"])
    report = smoke.Report("t")
    with _StubEngine() as stub:
        _CdpListHandler.page_url = stub.url + "/app"
        smoke.probe(report, stub.url, None, fake_cdp["http"], "windows", boot_timeout=5, strict=True, skip_logs=True,
                    out=tmp_path, page_timeout=0)
    item = next(i for i in report.items if i["name"].startswith("页面体检"))
    assert item["status"] == expect and needle in item["detail"]
    assert (tmp_path / "smoke-app.png").is_file()


def test_probe_waits_for_the_page_to_show_up_instead_of_failing_a_good_package(smoke, tmp_path, fake_cdp, monkeypatch):
    """好包也会「慢半拍」：壳要等引擎健康才开窗口，WebView2 第一次冷启动还要几秒——
    引擎一通就去读页面，读到的是「调试口里还没页面」或「页面白屏」。这些要等；
    一枪判红的话云端永远过不了。"""
    monkeypatch.setattr(smoke, "_PAGE_RETRY_S", 0.02)
    _CdpListHandler.hide_page_calls = 2                       # 前两次：窗口还没开
    blank = dict(fake_cdp["state"], textLength=0, bodyClass="", shell=None)   # 第三次：页面在了但脚本没跑完
    fake_cdp["script"] = [blank]
    report = smoke.Report("t")
    with _StubEngine() as stub:
        _CdpListHandler.page_url = stub.url + "/app"
        assert smoke.probe(report, stub.url, None, fake_cdp["http"], "windows", boot_timeout=5, strict=True,
                           skip_logs=True, out=tmp_path, page_timeout=10) is True
    assert _statuses(report)["页面体检（壳的能力声明 + 截图）"] == "pass"
    assert _CdpListHandler.list_calls == 5                    # 没页面 ×2 → 加载中 → 好；截图再读一次清单


def test_probe_gives_up_on_a_page_that_never_shows_up(smoke, fake_cdp, monkeypatch):
    monkeypatch.setattr(smoke, "_PAGE_RETRY_S", 0.02)
    _CdpListHandler.hide_page_calls = 10 ** 6                 # 窗口永远不开
    report = smoke.Report("t")
    started = time.monotonic()
    with _StubEngine() as stub:
        _CdpListHandler.page_url = stub.url + "/app"
        assert smoke.probe(report, stub.url, None, fake_cdp["http"], "windows", boot_timeout=5, strict=True,
                           skip_logs=True, page_timeout=0.3) is False
    item = next(i for i in report.items if i["name"].startswith("页面体检"))
    assert item["status"] == "fail" and "调试口里没有" in item["detail"]
    assert time.monotonic() - started < 5, "等过自己的窗口就该收手"


def test_probe_does_not_wait_for_a_problem_that_will_not_fix_itself(smoke, fake_cdp):
    """壳声明不对（旧壳）这种等不来会变好的问题：读到就定性，不白等。"""
    fake_cdp["state"].update(shell={"os": "macos", "native_voice": True})
    report = smoke.Report("t")
    started = time.monotonic()
    with _StubEngine() as stub:
        _CdpListHandler.page_url = stub.url + "/app"
        smoke.probe(report, stub.url, None, fake_cdp["http"], "windows", boot_timeout=5, strict=True,
                    skip_logs=True, page_timeout=60)
    item = next(i for i in report.items if i["name"].startswith("页面体检"))
    assert item["status"] == "fail" and "os='macos'" in item["detail"]
    assert _CdpListHandler.list_calls == 1 and time.monotonic() - started < 5


def test_probe_readonly_mode_only_warns_when_old_shell_declares_nothing(smoke, tmp_path, fake_cdp):
    """本机只读口径：旧壳/浏览器直开拿不到能力声明，只提醒不判红；没开调试口同样只提醒
    （而且不等——只读体检是人对着屏幕跑的，白等一分钟没有意义）。"""
    fake_cdp["state"].update(shell=None)
    report = smoke.Report("t")
    with _StubEngine() as stub:
        _CdpListHandler.page_url = stub.url + "/app"
        assert smoke.probe(report, stub.url, None, fake_cdp["http"], "windows", boot_timeout=5, strict=False,
                           skip_logs=True, out=tmp_path) is True
    assert _statuses(report)["页面体检（壳的能力声明 + 截图）"] == "warn"
    no_cdp = smoke.Report("t")
    started = time.monotonic()
    with _StubEngine() as stub:
        assert smoke.probe(no_cdp, stub.url, None, _dead_port(), "windows", boot_timeout=5, strict=False,
                           skip_logs=True, page_timeout=60) is True
    assert _statuses(no_cdp)["页面体检（壳的能力声明 + 截图）"] == "warn"
    assert time.monotonic() - started < 5


# ──────────────────── 日志体检 ────────────────────


def test_scan_log_counts_a_traceback_once_and_keeps_the_exception_line(smoke):
    log = [
        "2026-12-12 10:00:00 INFO engine up",
        "Traceback (most recent call last):",
        '  File "gateway/main.py", line 10, in <module>',
        "    import nope",
        "ModuleNotFoundError: No module named 'nope'",
        "2026-12-12 10:00:01 INFO still here",
        "2026-12-12 10:00:02 - ERROR - feishu adapter not configured",
        "2026-12-12 10:00:03 INFO error_count=0 errors=0",       # INFO 里的 error 字样不算
    ]
    hard, soft = smoke.scan_log(log)
    assert len(hard) == 1 and "ModuleNotFoundError: No module named 'nope'" in hard[0]
    assert soft == ["2026-12-12 10:00:02 - ERROR - feishu adapter not configured"]


@pytest.mark.parametrize("line", [
    "thread 'main' panicked at src/main.rs:1:1:",
    "UnicodeEncodeError: 'gbk' codec can't encode character",
    "[shell] FATAL: root 初始化失败",
    "[engine] WARN: 引擎树未绑到壳（壳被强杀时引擎可能留活；正常退出仍会收树）",
    "[engine] 1s 后重启（第 2 次）",
])
def test_scan_log_treats_shell_and_encoding_failures_as_hard(smoke, line):
    hard, _soft = smoke.scan_log([line])
    assert hard == [line]


def test_check_logs_demands_the_two_shell_markers_on_windows(smoke, tmp_path):
    logs = tmp_path / "root" / "var" / "logs"
    logs.mkdir(parents=True)
    (logs / "shell-stderr.log").write_text(
        "── shell start 2026-12-12 10:00:00 ──\n[init] first boot → C:/x (engine 1.0)\n"
        "[engine] spawned pid=42 port=8765 root=C:/x\n", encoding="utf-8")
    (logs / "shell-engine.log").write_text("[gateway] listening on 127.0.0.1:8765\n", encoding="utf-8")

    good = smoke.Report("t")
    smoke.check_logs(good, tmp_path / "root", "windows")
    # 两个文件没硬伤 + 两个标记都在 + 实例输出日志不在（只提醒）
    assert good.failed == [] and len(good.items) == 5
    assert [i["status"] for i in good.items if "stdout.log" in i["name"]] == [smoke.WARN]

    (logs / "shell-stderr.log").write_text("only this\n", encoding="utf-8")
    bad = smoke.Report("t")
    smoke.check_logs(bad, tmp_path / "root", "windows")
    assert {i["name"] for i in bad.failed} == {"壳日志有「── shell start」", "壳日志有「[engine] spawned pid=」"}

    missing = smoke.Report("t")
    smoke.check_logs(missing, tmp_path / "nowhere", "windows")
    assert missing.items[0]["status"] == "fail"


def test_check_logs_reads_instance_output(smoke, tmp_path):
    """实例进程的输出（stdout.log）必须看：实例里的崩溃只有这里记得到。
    云端全新装机口径判红；本机只读口径（用过的装机，混着 Agent 跑代码的打印）只提醒。"""
    logs = tmp_path / "root" / "var" / "logs"
    logs.mkdir(parents=True)
    (logs / "shell-stderr.log").write_text("── shell start ──\n[engine] spawned pid=1\n", encoding="utf-8")
    (logs / "shell-engine.log").write_text("ok\n", encoding="utf-8")
    crash = ("--- instance ab12cd34 start at 2026-12-12 10:00:00 ---\n"
             "2026-12-12 10:00:01 [ab12cd34] [gateway] INFO Instance gateway starting...\n"
             "Exception in thread x:\nTraceback (most recent call last):\n"
             "  File \"gateway/main.py\", line 1, in <module>\nModuleNotFoundError: No module named 'y'\n")

    (logs / "stdout.log").write_text(crash, encoding="utf-8")
    cloud = smoke.Report("t")
    smoke.check_logs(cloud, tmp_path / "root", "windows")
    assert [i["name"] for i in cloud.failed] == ["stdout.log 没有硬伤"]
    assert "ModuleNotFoundError" in cloud.failed[0]["detail"]
    local = smoke.Report("t")
    smoke.check_logs(local, tmp_path / "root", "windows", strict=False)
    assert local.failed == [] and [i["status"] for i in local.items if "stdout.log 没有硬伤" in i["name"]] == [smoke.WARN]

    (logs / "stdout.log").write_text(
        "--- instance ab12cd34 start at 2026-12-12 10:00:00 ---\n"
        "2026-12-12 10:00:02 [ab12cd34] [Lark] ERROR connect failed, err: 1: app_id is invalid\n", encoding="utf-8")
    report = smoke.Report("t")
    smoke.check_logs(report, tmp_path / "root", "windows")
    assert report.failed == []
    assert [i["name"] for i in report.items if i["status"] == smoke.WARN] == ["stdout.log 的 ERROR 行"]


def test_log_lines_reads_only_the_tail(smoke, tmp_path):
    path = tmp_path / "big.log"
    path.write_text("old\n" * 5000 + "Traceback (most recent call last):\nnew\n", encoding="utf-8")
    lines = smoke._log_lines(path)
    assert len(lines) == smoke._LOG_TAIL_LINES and lines[-2:] == ["Traceback (most recent call last):", "new"]
    small = tmp_path / "small.log"
    small.write_text("a\nb\n", encoding="utf-8")
    assert smoke._log_lines(small) == ["a", "b"]


def test_check_logs_reports_several_error_lines_in_full(smoke, tmp_path):
    """ERROR 的全文就是归因材料（报错串常在 200 字开外）：多行、长行都要进报告。"""
    logs = tmp_path / "root" / "var" / "logs"
    logs.mkdir(parents=True)
    (logs / "shell-stderr.log").write_text("── shell start ──\n[engine] spawned pid=1\n", encoding="utf-8")
    (logs / "shell-engine.log").write_text("ok\n", encoding="utf-8")
    long_error = "x" * 350
    (logs / "stdout.log").write_text(
        "1 [a] ERROR first: " + long_error + "\n"
        "2 [b] ERROR second\n"
        "3 [c] ERROR third\n"
        "4 [d] ERROR fourth\n", encoding="utf-8")
    report = smoke.Report("t")
    smoke.check_logs(report, tmp_path / "root", "windows")
    item = next(i for i in report.items if i["name"].startswith("stdout.log 的 ERROR 行"))
    assert item["status"] == smoke.WARN
    assert "4 行；前 3 行" in item["detail"] and long_error in item["detail"] and "second" in item["detail"]
    assert "fourth" not in item["detail"]


def test_collect_logs_copies_the_engine_logs_into_the_artifact(smoke, tmp_path):
    """报告里的行有截断，原始日志要跟着产物走——归因不靠猜。"""
    logs = tmp_path / "root" / "var" / "logs"
    logs.mkdir(parents=True)
    (logs / "shell-stderr.log").write_text("── shell start ──\n", encoding="utf-8")
    (logs / "stdout.log").write_text("a" * 50, encoding="utf-8")
    out = tmp_path / "out"
    smoke._collect_logs(tmp_path / "root", out)
    copied = {p.name for p in (out / "logs").iterdir()}
    assert copied == {"shell-stderr.log", "stdout.log"}
    assert (out / "logs" / "stdout.log").read_text(encoding="utf-8") == "a" * 50


def test_collect_logs_tolerates_a_missing_log_dir(smoke, tmp_path):
    """数据根还没有（首启失败得更早）：安静跳过，不影响体检结论。"""
    smoke._collect_logs(tmp_path / "nowhere", tmp_path / "out")
    assert list((tmp_path / "out" / "logs").iterdir()) == []


# ──────────────────── 调试口连不上时的归因材料 ────────────────────


def test_webview_state_tells_a_missing_kernel_from_a_missing_argument(smoke, monkeypatch):
    """调试口连不上要能分清两种病：内核没起来 / 起来了但参数没传到
    （2026-12-13 云端两个场景 60s 全拒连，当时只有一句 refused 什么都推不出来）。"""
    monkeypatch.setattr(smoke, "IS_WINDOWS", True)
    monkeypatch.setattr(smoke, "processes_under", lambda _needle: [
        {"Name": "msedgewebview2.exe", "ProcessId": 1, "CommandLine": "--remote-debugging-port=9222"},
        {"Name": "msedgewebview2.exe", "ProcessId": 2, "CommandLine": "--type=gpu-process"},
    ])
    assert smoke._webview_state_text() == "内核进程 2 个，命令行带调试口的 1 个"
    monkeypatch.setattr(smoke, "processes_under", lambda _needle: [])
    assert smoke._webview_state_text() == "内核进程 0 个（WebView2 没起来）"
    def broken(_needle):
        raise RuntimeError("PowerShell 没给出结果（退出码 1）：CIM 挂了")
    monkeypatch.setattr(smoke, "processes_under", broken)
    text = smoke._webview_state_text()
    assert "内核进程查不了" in text and "CIM 挂了" in text


def test_webview_state_is_windows_only(smoke):
    if smoke.IS_WINDOWS:
        pytest.skip("Windows 上走真查询——由云端验证")
    assert smoke._webview_state_text() == ""          # 别的平台不硬查（PowerShell 没有）


def test_check_logs_keeps_the_first_and_the_final_scan_apart(smoke, tmp_path):
    """末轮再扫一遍：同一份日志扫两次，条目名要能区分（tag 追加在名字后面）。"""
    logs = tmp_path / "root" / "var" / "logs"
    logs.mkdir(parents=True)
    (logs / "shell-stderr.log").write_text("── shell start ──\n[engine] spawned pid=1\n", encoding="utf-8")
    (logs / "shell-engine.log").write_text("ok\n", encoding="utf-8")
    report = smoke.Report("t")
    smoke.check_logs(report, tmp_path / "root", "windows")
    smoke.check_logs(report, tmp_path / "root", "windows", tag="· 含再次启动")
    assert len(report.items) == 10 and report.failed == []
    assert sum("· 含再次启动" in i["name"] for i in report.items) == 5


# ──────────────────── 报告 ────────────────────


def test_report_lists_failures_and_writes_both_files(smoke, tmp_path):
    report = smoke.Report("体检")
    report.info["安装包"] = "setup.exe（64 MB）"
    report.add("好的一项", smoke.PASS, "细节")
    report.add("提醒一项", smoke.WARN)
    report.add("坏的一项", smoke.FAIL, "原因 A")
    report.wait("等不到的一项", 0, lambda: (False, "空的"))

    out = tmp_path / "out"
    report.write(out)
    text = (out / "smoke-report.md").read_text(encoding="utf-8")
    data = json.loads((out / "smoke-report.json").read_text(encoding="utf-8"))

    assert "❌ 2 项未通过" in text and "通过 1 · 提醒 1 · 失败 2" in text
    assert "## 没通过的项" in text and "**坏的一项**：原因 A" in text
    assert [i["name"] for i in data["items"]] == ["好的一项", "提醒一项", "坏的一项", "等不到的一项"]
    assert [i["name"] for i in report.failed] == ["坏的一项", "等不到的一项"]


def test_report_table_survives_pipes_in_log_lines(smoke):
    """日志行里常有竖线（分隔符、管道），不转义会把 markdown 表拆了。"""
    report = smoke.Report("t")
    report.add("ERROR 行", smoke.WARN, "Cannot load 'a': err | other")
    assert "err \\| other" in report.render_markdown()


def test_report_wait_records_a_broken_check_as_a_failure_of_that_item(smoke):
    """检查手段自己出错（查进程的接口挂了）= 这一项没验成，记在它名下；
    不能炸穿整条流程——那样报告里只剩「脚本出错了」，前面验过什么全丢。"""
    report = smoke.Report("t")
    report.add("前面验过的一项", smoke.PASS)
    calls = []

    def probe():
        calls.append(1)
        raise RuntimeError("PowerShell 没给出结果（退出码 1）：CIM 挂了")

    assert report.wait("硬杀壳后引擎树跟着收掉（不留孤儿）", 30, probe) is False
    assert calls == [1]                                     # 出错不重试：接口坏了等多久都一样
    assert [i["name"] for i in report.failed] == ["硬杀壳后引擎树跟着收掉（不留孤儿）"]
    assert "检查时出错" in report.failed[0]["detail"] and "CIM 挂了" in report.failed[0]["detail"]
    assert report.items[0]["status"] == smoke.PASS          # 前面的结论还在


# ──────────────────── 进程查询：查不到 ≠ 没有 ────────────────────


def test_processes_under_reads_the_real_list_and_never_guesses_one(smoke, monkeypatch):
    """「一个进程都没有」只能来自查询结果本身（空表）；查询失败/没输出/不是 JSON
    都得抛错——被读成「没有残留进程」的假绿，比红更坏事。"""
    seen: dict = {}
    mine = {"ProcessId": 4242, "Name": "python.exe", "CommandLine": r'"C:\dl\app\runtime\python\python.exe" gateway/main.py'}

    def fake_powershell(script: str) -> str:
        seen["script"] = script
        return seen.get("out", "[]")

    monkeypatch.setattr(smoke, "_powershell", fake_powershell)
    assert smoke.processes_under("C:\\dl\\app") == []
    seen["out"] = json.dumps([mine, {"ProcessId": 7, "Name": "python.exe", "CommandLine": "C:\\other\\python.exe"}])
    assert smoke.processes_under("c:\\DL\\app") == [mine]     # 路径比较不分大小写
    for bad in ("", "   ", "Get-CimInstance : 拒绝访问", '{"ProcessId": 1}'):
        seen["out"] = bad
        with pytest.raises(RuntimeError):
            smoke.processes_under("C:\\dl\\app")
    # 清单必须是 JSON 列表（空也要是 []）：所以查询要先把结果兜成数组再序列化
    assert "@(Get-CimInstance" in seen["script"] and "ConvertTo-Json -InputObject $p -Compress" in seen["script"]


def test_installer_command_line_keeps_a_spaced_path_unquoted(smoke, monkeypatch):
    """NSIS 规定 /D= 和 _?= 必须是最后一个参数、不能带引号——路径里的空格靠「之后
    整段都算路径」保住。列表形式会给带空格的参数自动加引号，NSIS 反而不认；而默认
    安装目录本来就带空格（"Digital Life"），这条路必须能走。"""
    seen: list = []
    monkeypatch.setattr(subprocess, "run", lambda args, **kw: seen.append(args))
    installer = Path("/tmp/dl/digital-life_1.0.0_x64-setup.exe")
    target = Path("/Users/张三/Library/Application Support/Digital Life")   # 空格 + 中文，照真实路径

    smoke._run_installer(installer, target)
    smoke._run_uninstaller(target)

    assert seen == [f'"{installer}" /S /D={target}', f'"{target / smoke.UNINSTALLER}" /S _?={target}']
    assert all(isinstance(s, str) for s in seen)             # 手工拼的命令行，不走列表转义


@pytest.mark.parametrize("left, status, needle", [
    ([], PASS, "只剩卸载器自己"),
    (["deps/pkg/__pycache__/mod.cpython-312.pyc", "runtime/python/__pycache__/x.pyc"], FAIL, "mod.cpython-312.pyc"),
])
def test_leftover_install_tolerates_only_the_uninstaller_itself(smoke, tmp_path, left, status, needle):
    install_dir = tmp_path / "Digital Life"
    install_dir.mkdir()
    (install_dir / smoke.UNINSTALLER).write_bytes(b"MZ")
    for rel in left:
        p = install_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"cache")
    report = smoke.Report("t")
    smoke._leftover_install(report, install_dir, installed_count=9000)
    assert report.items[0]["status"] == status and needle in report.items[0]["detail"]

    gone = smoke.Report("t")
    smoke._leftover_install(gone, tmp_path / "not-there", installed_count=9000)
    assert gone.items[0]["status"] == PASS


def test_kill_survives_a_taskkill_timeout(smoke, monkeypatch, capsys):
    """收尾杀进程卡住不能把整条流程带走——打个招呼继续。"""
    def stuck(args, **kw):
        raise subprocess.TimeoutExpired(args, 60)
    monkeypatch.setattr(subprocess, "run", stuck)
    smoke._kill([111, 222], tree=True)
    assert "taskkill pid=111 没成" in capsys.readouterr().out


def test_lifecycle_stops_before_touching_anything_when_processes_cannot_be_listed(smoke, monkeypatch, tmp_path):
    """查不到进程清单就没法保证收尾：一上来明说并停住，什么都不装。"""
    installer = tmp_path / "setup.exe"
    installer.write_bytes(b"MZ")

    def broken(_needle):
        raise RuntimeError("PowerShell 没给出结果（退出码 1）：拒绝访问")
    monkeypatch.setattr(smoke, "processes_under", broken)
    monkeypatch.setattr(smoke, "_run_installer",
                        lambda *_a: pytest.fail("查不到进程就不该开始装"))
    a = SimpleNamespace(installer=str(installer), install_dir=str(tmp_path / "app"), port=8765,
                        cdp_port=9222, out=str(tmp_path / "out"), boot_timeout=5)
    report = smoke.Report("t")
    assert smoke.lifecycle(a, report) is False
    assert [(i["name"], i["status"]) for i in report.items] == [("能查到进程清单（PowerShell）", smoke.FAIL)]
    assert "拒绝访问" in report.items[0]["detail"]


# ──────────────────── 全流程干跑：装/卸/查进程/杀进程全是假的 ────────────────────


class _FakeProc:
    """够用的假壳进程：pid 是 nobody 区段（真杀也杀不到谁）、wait 立刻返回、poll 永远「还在」。"""
    _next = 999_000_001

    def __init__(self) -> None:
        type(self)._next += 1
        self.pid = type(self)._next

    def poll(self):
        return None

    def wait(self, timeout=None):
        return 0


@pytest.fixture
def dry_lifecycle(smoke, monkeypatch, tmp_path, fake_cdp):
    """在 Mac 上把 lifecycle 的控制流走一遍。安装路径照真实默认路径的样子：
    带空格 + 中文。"""
    install_dir = tmp_path / "Users" / "张三" / "AppData" / "Local" / "Digital Life"
    installer = tmp_path / "digital-life_1.0.0_x64-setup.exe"
    installer.write_bytes(b"MZ" * 1024)
    logs = tmp_path / "roaming" / "DigitalLife" / "root" / "var" / "logs"
    logs.mkdir(parents=True)
    (logs / "shell-stderr.log").write_text(
        "── shell start ──\n[engine] spawned pid=42 port=8765\n", encoding="utf-8")
    (logs / "shell-engine.log").write_text("[gateway] listening on 127.0.0.1:8765\n", encoding="utf-8")
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    # broke_after_uninstall：卸载之后第几次查进程开始报错（卸载后要查四次：残留检查两次
    # [安装目录 + 主程序名]、兜底清理两次）。1=「卸载后有没有残留进程」那项检查本身没验成；
    # 3=检查是好的、只有 finally 里的兜底清理挂了
    # webview_left：按主程序名查时，前几次还能查到一个浏览器内核进程（壳没了它晚几步才退）
    state: dict = {"alive": False, "launched": False, "calls": [], "leave": [], "broke_after_uninstall": 0,
                   "queries": 0, "webview_left": 0}

    def fake_processes(needle):
        if "uninstall" in state["calls"]:
            state["queries"] += 1
            if state["broke_after_uninstall"] and state["queries"] >= state["broke_after_uninstall"]:
                raise RuntimeError("PowerShell 没给出结果（退出码 1）：模拟卸载后接口挂了")
        procs = [{"Name": "digital-life.exe", "ProcessId": 4242,
                  "CommandLine": f'"{install_dir.resolve()}\\digital-life.exe"'}] if state["alive"] else []
        # 只在「壳拉起过、现在已不在」之后才冒出来（开工前的清点不该看到它）
        if needle == smoke.APP_EXE and state["launched"] and not state["alive"] and state["webview_left"] > 0:
            state["webview_left"] -= 1
            procs.append({"Name": "msedgewebview2.exe", "ProcessId": 5,
                          "CommandLine": r'...\EBWebView --webview-exe-name=digital-life.exe --type=gpu-process'})
        return procs

    def fake_install(_installer, target):
        state["calls"].append("install")
        target.mkdir(parents=True, exist_ok=True)
        (target / smoke.APP_EXE).write_bytes(b"MZ fake exe")

    def fake_uninstall(target):
        state["calls"].append("uninstall")
        (target / smoke.APP_EXE).unlink()
        (target / smoke.UNINSTALLER).write_bytes(b"MZ fake uninstaller")    # 真实场景：它自己留在原地
        for rel in state["leave"]:
            p = target / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"cache")

    def fake_kill(pids, tree=False):
        state["calls"].append(("kill", tuple(pids), tree))
        state["alive"] = False

    def fake_launch(*_a, **_k):
        state["alive"] = state["launched"] = True
        return _FakeProc()

    monkeypatch.setattr(smoke, "processes_under", fake_processes)
    monkeypatch.setattr(smoke, "_run_installer", fake_install)
    monkeypatch.setattr(smoke, "_run_uninstaller", fake_uninstall)
    monkeypatch.setattr(smoke, "_kill", fake_kill)
    monkeypatch.setattr(smoke, "_launch", fake_launch)

    def run():
        with _StubEngine() as stub:
            _CdpListHandler.page_url = stub.url + "/app"
            a = SimpleNamespace(installer=str(installer), install_dir=str(install_dir),
                                port=int(stub.url.rsplit(":", 1)[1]), cdp_port=fake_cdp["http"],
                                out=str(tmp_path / "out"), boot_timeout=5)
            report = smoke.Report("dry")
            result = smoke.lifecycle(a, report)
        box.report, box.result = report, result
        return box

    box = SimpleNamespace(state=state, install_dir=install_dir, run=run)
    return box


def test_lifecycle_is_all_green_when_everything_works(dry_lifecycle):
    box = dry_lifecycle.run()
    report = box.report
    assert box.result is True and report.failed == []
    names = [i["name"] for i in report.items]
    for name in ("静默安装完成（主程序就位）", "硬杀壳后引擎树跟着收掉（不留孤儿）", "再次启动：引擎恢复",
                 "单实例：开第二份自己退出、第一份不受影响", "收尾：引擎树全部退出",
                 "收尾：浏览器内核进程（WebView2）也退出", "静默卸载完成（主程序移除）",
                 "卸载后安装目录已清空", "卸载后没有残留进程"):
        assert name in names and _statuses(report)[name] == "pass"
    assert "shell-stderr.log 没有硬伤· 含再次启动" in names          # 末轮日志扫过了
    steps = [c if isinstance(c, str) else c[0] for c in box.state["calls"]]
    assert steps == ["kill", "install", "kill", "kill", "uninstall", "kill"]
    assert box.state["calls"][0][2] and box.state["calls"][-1][2]    # 开工前清残留、收尾兜底：都连树一起收
    assert "张三" in report.info["安装路径"] and "Digital Life" in report.info["安装路径"]   # 带空格/中文照常走完


def test_lifecycle_reports_files_left_behind_after_uninstall(dry_lifecycle):
    """卸载器只删安装清单里的文件；程序运行时写进安装目录的东西（字节码缓存之类）
    会留下——必须报到，不能当成「卸干净了」。"""
    dry_lifecycle.state["leave"] = ["deps/pkg/__pycache__/mod.cpython-312.pyc"]
    box = dry_lifecycle.run()
    assert box.result is False
    failed = box.report.failed
    assert [i["name"] for i in failed] == ["卸载后安装目录已清空"]
    # 残留路径按本平台的写法报（Windows 上是反斜杠）——对照的那条也按本平台拼
    left = str(Path("deps") / "pkg" / "__pycache__" / "mod.cpython-312.pyc")
    assert "1 个文件" in failed[0]["detail"] and left in failed[0]["detail"]


def test_lifecycle_cleanup_failure_does_not_cover_the_verdict(dry_lifecycle, capsys):
    """finally 里的兜底清理自己失败：打一行就算，结论照常是上面的结论。"""
    dry_lifecycle.state["broke_after_uninstall"] = 3
    box = dry_lifecycle.run()
    assert box.result is True and box.report.failed == []
    assert "收尾清理没做成" in capsys.readouterr().out


def test_lifecycle_waits_for_the_browser_kernel_to_exit_after_the_shell_is_gone(dry_lifecycle):
    """浏览器内核不归引擎的 Job 管，壳没了要等它自己退（晚几步是正常的）。
    它不退的话：用户关掉应用后任务管理器里还挂着进程，还会占着调试口搅黄下一轮体检。"""
    dry_lifecycle.state["webview_left"] = 1
    box = dry_lifecycle.run()
    assert box.result is True
    row = next(i for i in box.report.items if i["name"] == "收尾：浏览器内核进程（WebView2）也退出")
    assert row["status"] == "pass" and "第 2 次询问" in row["detail"]      # 第一次还在、第二次退了


def test_lifecycle_says_so_when_the_post_uninstall_process_check_cannot_be_done(dry_lifecycle):
    """「卸载后没有残留进程」这项查不出来：必须写成「没验成」并判红，不能默认是好的。"""
    dry_lifecycle.state["broke_after_uninstall"] = 1
    box = dry_lifecycle.run()
    assert box.result is False
    assert [i["name"] for i in box.report.failed] == ["卸载后没有残留进程"]
    assert "没验成" in box.report.failed[0]["detail"]


def test_scenarios_cover_a_plain_path_and_a_chinese_username(smoke, tmp_path):
    """plain：纯英文、不带空格、不动环境。zh：照中文用户名机器的样子——安装目录带
    空格 + 中文（默认安装目录 "Digital Life" 本来就带空格），数据根/缓存/临时目录
    也都落在带中文的路径下；全都建在 base 下面，跑完收拾得了。"""
    plain_dir, plain_env = smoke.scenario("plain", tmp_path)
    assert plain_dir == tmp_path.resolve() / "plain" and plain_env == {}

    zh_dir, zh_env = smoke.scenario("zh", tmp_path)
    assert zh_dir.name == "Digital Life" and " " in str(zh_dir) and "张三" in str(zh_dir)
    assert set(zh_env) == {"APPDATA", "LOCALAPPDATA", "TEMP", "TMP"}
    for value in zh_env.values():
        path = Path(value)
        assert path.is_dir() and path.is_relative_to(tmp_path.resolve()) and "张三" in value


def test_lifecycle_needs_a_place_to_install(smoke, tmp_path, capsys):
    """既没给场景也没给目录：明说缺什么（而不是装到某个猜出来的地方）。"""
    with pytest.raises(SystemExit) as exc:
        smoke.main(["lifecycle", "--installer", "x.exe", "--out", str(tmp_path / "out")])
    assert exc.value.code == 2
    assert "--scenario" in capsys.readouterr().err


def test_lifecycle_refuses_to_run_off_windows(smoke, tmp_path, capsys):
    """装/杀/卸只在 Windows 跑：别的平台明说不行，且什么都不碰。"""
    if smoke.IS_WINDOWS:
        pytest.skip("Windows 上 lifecycle 是真流程——由云端 CI 跑")
    target = tmp_path / "app"
    code = smoke.main(["lifecycle", "--installer", "x.exe", "--install-dir", str(target),
                       "--out", str(tmp_path / "out")])
    assert code == 2
    assert "只能在 Windows 上跑" in capsys.readouterr().err
    assert not target.exists() and not (tmp_path / "out").exists()


# ──────────────────── Windows 专属：真的 PowerShell ────────────────────


@pytest.mark.skipif(os.name != "nt", reason="PowerShell 进程查询是 Windows 专属")
def test_processes_under_finds_only_matching_processes(smoke):
    assert smoke.processes_under("definitely-not-a-real-path-xyz") == []
    ours = smoke.processes_under("")                            # 空 needle = 全部 python.exe / 壳
    assert any(p["ProcessId"] == os.getpid() for p in ours), "连自己（这个 python.exe）都查不到"
    assert all({"ProcessId", "Name", "CommandLine"} <= set(p) for p in ours)


@pytest.mark.skipif(os.name != "nt", reason="PowerShell 进程查询是 Windows 专属")
def test_powershell_returns_utf8_and_raises_instead_of_returning_nothing(smoke):
    """输出编码、查询失败这两件事只能在真 PowerShell 上验——云端引擎测试 job 会跑。"""
    assert smoke._powershell("[Console]::Write('中文路径 ok')") == "中文路径 ok"
    with pytest.raises(RuntimeError, match="没有任何输出"):
        smoke._powershell("Write-Output ''")
    with pytest.raises(RuntimeError, match="boom"):
        smoke._powershell("throw 'boom'")
    # 查询本身报错（筛选语句不合法）= 没有结果，不能读成空清单
    with pytest.raises(RuntimeError, match="PowerShell 没给出结果"):
        smoke._powershell('Get-CimInstance Win32_Process -Filter "this is not a wql filter"')
