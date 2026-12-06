"""播放端口契约（2026-12-06 语音栈重构 B2）。

发声线（voice_output）与会话侧（web_voice）此前互相在函数里延迟 import 对方，
约二十处。现在发声线只认 voice/ports 的播放端口，会话模块导入时自绑为端口
提供方，进程入口（gateway/main.py）负责先加载会话模块。

锁三件事：
  · 未绑定 = "本进程没加载会话侧"：结果与一个没有会话的空 hub 相同——其余四项
    逐项一致，push_tts_audio 都走跨进程交 master 裁决（差别只在扬声器关着时
    空 hub 在本进程就地丢、这里多一跳再丢）
  · 绑定后发声线的调用确实落到端口上；缺省绑定在调用时才取名，所以既有测试
    里 patch web_voice.get_web_voice_hub 的写法照常生效
  · 进程入口的绑定函数：调了就绑上；加载失败只记日志不上抛（语音坏不该拖垮
    引擎其余部分）
"""
from __future__ import annotations

import builtins
import logging

import pytest

from infrastructure.perception import voice_output as vo, web_voice
from infrastructure.perception.voice import ports
from infrastructure.perception.voice.ports import playback_port, playback_port_bound


class _Port:
    """记录调用的端口替身。"""

    def __init__(self, *, push=True, stop=True):
        self.calls: list[tuple] = []
        self._push, self._stop = push, stop

    def push_tts_audio(self, instance_id, wav_bytes, text, seq=-1, t0=0.0, reply_ts=0.0):
        self.calls.append(("push", instance_id, text, seq, t0, reply_ts))
        return self._push

    def drop_tts_from(self, instance_id, ts):
        self.calls.append(("drop", instance_id, ts))
        return ts

    def stop_web_tts(self, instance_id=""):
        self.calls.append(("stop", instance_id))
        return self._stop

    def note_tts_timing(self, instance_id, key, seq=-1):
        self.calls.append(("timing", instance_id, key, seq))

    def push_json_event(self, instance_id, msg):
        self.calls.append(("json", instance_id, msg))


@pytest.fixture
def unbound(monkeypatch):
    """把端口恢复成"本进程从未加载会话侧"。"""
    monkeypatch.setattr(ports, "_provider", None)
    assert playback_port_bound() is False


def test_importing_session_module_binds_port():
    """会话模块导入即自绑；缺省端口就是 master 的全局 hub。"""
    assert playback_port_bound() is True
    assert playback_port() is web_voice.get_web_voice_hub()


def test_unbound_port_matches_hub_without_session(unbound, monkeypatch):
    """未绑定 vs 没有会话的空 hub：扬声器开着时三个有返回值的方法逐项相同。"""
    monkeypatch.setattr(vo, "is_tts_enabled", lambda iid=None: True)
    hub = web_voice.WebVoiceHub()
    assert hub._session is None
    port = playback_port()
    args = ("iid-x", b"wav", "你好")
    assert port.push_tts_audio(*args, seq=1, t0=1.0, reply_ts=2.0) is None
    assert hub.push_tts_audio(*args, seq=1, t0=1.0, reply_ts=2.0) is None
    assert port.drop_tts_from("iid-x", 123.5) == hub.drop_tts_from("iid-x", 123.5) == 123.5
    assert port.drop_tts_from("", 123.5) == 0.0
    assert port.stop_web_tts("iid-x") is False and hub.stop_web_tts("iid-x") is False
    port.note_tts_timing("iid-x", "first_tts")      # 无返回值的两项：不抛即可
    port.push_json_event("iid-x", {"type": "tts_fallback", "engine": "x"})


def test_unbound_port_defers_speaker_off_to_master(unbound, monkeypatch):
    """唯一的路径差别：扬声器关着时空 hub 在本进程就地丢（False），未绑定端口
    不查、交 master 裁决（None）——结果都是不出声。承载发声的进程由网关入口
    绑到真 hub，不走这条路。"""
    monkeypatch.setattr(vo, "is_tts_enabled", lambda iid=None: False)
    assert web_voice.WebVoiceHub().push_tts_audio("iid-x", b"wav", "你好") is False
    assert playback_port().push_tts_audio("iid-x", b"wav", "你好") is None


def test_voice_output_reaches_bound_port(monkeypatch):
    """绑定后：清空动作（设水位+停页面）与计时锚点都落到端口上。"""
    port = _Port()
    monkeypatch.setattr(ports, "_provider", lambda: port)
    vo._notify_turn_anchor("iid-x", "first_tts")
    assert port.calls == [("timing", "iid-x", "first_tts", -1)]

    port.calls.clear()
    p = vo._tts_marker_path("iid-x")
    assert vo.stop_playback(instance_id="iid-x") is True
    kinds = [c[0] for c in port.calls]
    assert kinds == ["drop", "stop"], "先设水位再停页面，且只经端口"
    assert port.calls[0][1] == "iid-x" and port.calls[0][2] > 0


def test_voice_output_without_bound_port_is_no_session(unbound, monkeypatch):
    """未绑定（实例 worker 那条路径）：清空动作不报错、视为没东西可停。"""
    assert vo.stop_playback(instance_id="iid-x") is False
    vo._notify_turn_anchor("iid-x", "first_tts")    # no-op，不抛


def test_default_binding_resolves_hub_at_call_time(monkeypatch, unbound):
    """缺省绑定每次调用时才取 hub：既有测试 patch get_web_voice_hub 的写法照常生效。"""
    from unittest.mock import patch

    monkeypatch.setattr(ports, "_provider", lambda: web_voice.get_web_voice_hub())
    port = _Port(stop=True)
    with patch.object(web_voice, "get_web_voice_hub", return_value=port):
        assert vo.stop_playback(instance_id="iid-x") is True
    assert [c[0] for c in port.calls] == ["drop", "stop"]


def test_gateway_bind_function_binds_port(monkeypatch):
    """入口显式绑定：不靠"恰好第一次导入"——会话模块已在 sys.modules 里缓存
    （再 import 不会重跑模块体）时，照样把端口接上。"""
    import sys

    from gateway import main as gateway_main

    assert "infrastructure.perception.web_voice" in sys.modules, "本用例要在'已导入过'的前提下才有意义"
    monkeypatch.setattr(ports, "_provider", None)
    gateway_main._bind_playback_port()
    assert playback_port_bound() is True
    assert playback_port() is web_voice.get_web_voice_hub()


def test_gateway_bind_function_survives_import_failure(monkeypatch, caplog):
    """会话模块加载失败：记一条带堆栈的错误，不上抛——引擎其余部分照常启动。"""
    from gateway import main as gateway_main

    monkeypatch.setattr(ports, "_provider", None)
    real_import = builtins.__import__

    def _blocked(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "infrastructure.perception" and fromlist and "web_voice" in fromlist:
            raise ImportError("voice session module broken（测试注入）")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", _blocked)
    with caplog.at_level(logging.ERROR, logger="gateway"):
        gateway_main._bind_playback_port()          # 不抛
    assert playback_port_bound() is False
    errors = [r for r in caplog.records if r.levelname == "ERROR" and r.name == "gateway"]
    assert len(errors) == 1 and "voice session module broken" in caplog.text, (
        "必须带堆栈记下来，不能静默吞掉")


def test_downlink_never_imports_session_module():
    """环 1 不复发：发声线任何深度都不 import 会话模块（只认端口）。"""
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(vo))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module != "infrastructure.perception.web_voice"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name != "infrastructure.perception.web_voice"


def test_voice_package_stays_out_of_session_and_domain_layers():
    """环 2 与分层：voice/ 包运行时不 import 会话模块 / 发声线 / domain 层；
    会话模块顶层不 import domain 层（通道由应用层解析后传入）。"""
    import ast
    import pathlib

    pkg = pathlib.Path(ports.__file__).parent
    banned = ("infrastructure.perception.web_voice", "infrastructure.perception.voice_output")

    def _runtime_imports(tree):
        type_checking = [n for n in ast.walk(tree)
                         if isinstance(n, ast.If) and isinstance(n.test, ast.Name)
                         and n.test.id == "TYPE_CHECKING"]

        def _inside(node):
            return any(block is not node and any(child is node for child in ast.walk(block))
                       for block in type_checking)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and not _inside(node):
                yield node.module
            elif isinstance(node, ast.Import) and not _inside(node):
                for alias in node.names:
                    yield alias.name

    for path in sorted(pkg.rglob("*.py")):
        for module in _runtime_imports(ast.parse(path.read_text(encoding="utf-8"))):
            assert not module.startswith(banned), f"{path.name} 运行时 import 了 {module}"
            assert not module.startswith("domain."), f"{path.name} 运行时 import 了 domain 层 {module}"
    web_voice_src = pathlib.Path(web_voice.__file__).read_text(encoding="utf-8")
    web_voice_tree = ast.parse(web_voice_src)
    for node in web_voice_tree.body:                 # 顶层（会话内部既有延迟 import 不在本批范围）
        if isinstance(node, ast.ImportFrom):
            assert not node.module.startswith("domain."), f"web_voice 顶层 import 了 {node.module}"
