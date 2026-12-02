"""LLM 调用墙钟预算「强制执行」看门狗（2026-11-12 61s 卡顿案根修）。

病理：原墙钟预算只在重试间隙「检查」——请求不返回就永远轮不到检查。
生产 stdout.log 实证 6 次黑洞挂死（14914s/15251s/25610s…最长 ≈7h）：
ark 等网关周期性下发心跳字节，httpx read timeout 的计时器被逐字节重置，
360s 读超时从未打响 → 挂死轮次握实例锁几十分钟，后续 wake 全部 skipped，
用户体感「卡死」。

验收：真实黑洞服务器（只 listen 不 accept，请求挂死在 TCP 读上）下，
budget=2s 时调用链必须 ≤10s 自我终结；健康快速响应不得被看门狗误杀。
"""
from __future__ import annotations

import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest


@pytest.fixture
def black_hole_port():
    """只 listen 不 accept 的黑洞端口：connect 落 backlog，read 永久挂死。"""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    port = srv.getsockname()[1]
    yield port
    srv.close()


def _stub_agent(monkeypatch, tmp_path, port: str, budget_s: float):
    """构造只验证网络层的 AIAgent：注入链打桩，端点指到目标端口。"""
    monkeypatch.setenv("DIGITAL_LIFE_LLM_CALL_MAX_DURATION", str(budget_s))
    # 无看门狗时本测要挂满 read timeout 才自我终结——把它调小让
    # 「看门狗缺失」的回归失败得快（60s 而不是 360s）。
    monkeypatch.setenv("DIGITAL_LIFE_API_READ_TIMEOUT", "60")
    # 钉非流式路径（与 11-12 病灶一致：payload stream=None 的挂死）；
    # 桩服务器只回普通 JSON，流式解析会读空。
    monkeypatch.setenv("DIGITAL_LIFE_LLM_STREAM", "0")
    # 系统代理免疫（2026-12-02 实案）：Clash「系统代理」开着时 httpx trust_env
    # 经 urllib.getproxies 回落 macOS sysconf——且 httpx 不读系统 ExceptionsList，
    # 到 127.0.0.1 黑洞的请求改道 Clash 隧道，看门狗 _force_close_client 的私有
    # 链 shutdown 打不穿代理包装，只能等 60s read timeout（预算 2s 断言 10s 必红）。
    # env 里只放 no_proxy：getproxies_environment() 非空即整体胜过 sysconf → 全直连。
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    from infrastructure.config import set_current_instance_id

    tok = set_current_instance_id("test-watchdog")
    # 显式参宽容：get_app_instance_id(explicit) 契约本就支持带参（config 链
    # get_instance_dir 内部即带参调用），stub 只模拟 0 参会炸 _chat 热路径
    # 的路径中枢解析（2026-12-01 工具面 usage 落 data dir 后暴露）。
    monkeypatch.setattr(
        "infrastructure.config.get_app_instance_id", lambda instance_id=None: "test-watchdog"
    )
    from infrastructure.ai.agent import AIAgent

    ag = AIAgent(
        model="test-model",
        base_url=f"http://127.0.0.1:{port}/v1",
        api_key="k",
        session_id="wd-test",
        logs_dir=tmp_path / "sessions",
    )
    ag._inject_signalled_events = lambda m: False
    ag._inject_due_db_events = lambda m: False
    ag._inject_entity_recall = lambda m: None
    ag._prune_orphan_recalls = lambda m: None
    # yield 后置语句在 close()/GC 时会被 GeneratorExit 跳过——ContextVar
    # 复位必须放进生成器内 try/finally（2026-11-14 实案：后置写法从未执行，
    # _instance_id_var 残留 test-watchdog，全量序污染信号池键解析，
    # midsession 两用例连坐假败）。
    try:
        yield ag
    finally:
        from infrastructure.config import reset_current_instance_id

        reset_current_instance_id(tok)


def test_watchdog_enforces_wall_clock_budget(black_hole_port, monkeypatch, tmp_path):
    """黑洞挂死时看门狗必须在预算内强制终结调用链（此前实挂 7 小时）。"""
    ag_gen = _stub_agent(monkeypatch, tmp_path, str(black_hole_port), budget_s=2.0)
    try:
        ag = next(ag_gen)
        t0 = time.monotonic()
        # shutdown 打断产生 RemoteProtocolError（⊂ 生产捕获元组第三项）
        with pytest.raises((httpx.TimeoutException, httpx.NetworkError,
                            httpx.RemoteProtocolError)):
            ag._chat([{"role": "user", "content": "hi"}])
        took = time.monotonic() - t0
        assert took < 10, f"看门狗未在预算内终结挂死调用（耗时 {took:.1f}s）"
    finally:
        # 显式耗尽生成器 → _stub_agent yield 之后的 ContextVar reset 必跑。
        # （2026-11-14 实案：依赖帧退出 GC 兜底，实测 reset 未跑，
        #  _instance_id_var 残留 test-watchdog，污染后续全量序里的
        #  信号池键解析——midsession 两用例连坐假败。）
        ag_gen.close()


def test_watchdog_spares_healthy_calls(black_hole_port, monkeypatch, tmp_path):
    """健康快速响应不得被看门狗误杀（预算远大于正常延迟）。"""
    class _H(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            body = json.dumps(
                {"choices": [{"message": {"content": "ok"}}]}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):  # 静默测试输出
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        ag_gen = _stub_agent(monkeypatch, tmp_path, str(srv.server_address[1]), budget_s=30.0)
        try:
            ag = next(ag_gen)
            t0 = time.monotonic()
            out = ag._chat([{"role": "user", "content": "hi"}])
            assert out["message"]["content"] == "ok"
            assert time.monotonic() - t0 < 10
        finally:
            ag_gen.close()   # ContextVar reset 必跑（帧退出 GC 兜底不可靠）
    finally:
        srv.shutdown()


def test_force_close_client_idempotent():
    """看门狗回调幂等且吞异常：closed client 上再 close 不炸 Timer 线程。"""
    from infrastructure.ai.agent import _force_close_client

    c = httpx.Client()
    _force_close_client(c)
    _force_close_client(c)  # 已关闭再关 = no-op
    _force_close_client(None)  # 异常形态也吞掉
