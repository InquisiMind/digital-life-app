"""语音工具跨进程回环测试（2026-11-05 修复"当前没有活跃的语音会话"误报）。

004 进程拆分后：语音工具在 worker 进程执行，WebVoiceSession 挂在 master
的 HTTP server 进程内 → worker 内 hub._session 必空。修复后工具经 HTTP
回环调 master 的 POST /internal/voice/session_control。本文件用 mock httpx
锁定该行为（不起真服务）：

  - worker 进程（带 L4_INSTANCE_ID）无进程内会话 → 回环 POST 端点/载荷正确
  - master 也无会话（code=no_session）→ 工具回落原"无会话"错误文案
  - 非 worker 进程（master）不发起 HTTP，行为与修复前一致
  - master 路由 handler：无会话 / 实例不匹配 → no_session；set 动作真实
    调 enter_silent_period
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from unittest.mock import patch

import pytest

from interfaces.tools.voice_tools import (
    _handle_end_silent_period,
    _handle_get_latest_input,
    _handle_get_silent_log,
    _handle_set_silent_period,
)

_IID = "iid-x"
_ENDPOINT = "http://127.0.0.1:18942/internal/voice/session_control"


def _as_worker(monkeypatch):
    """模拟 worker 进程：实例标记 + 实例上下文 + 进程内 hub 无会话。"""
    monkeypatch.setenv("L4_INSTANCE_ID", _IID)
    monkeypatch.setenv("API_SERVER_PORT", "18942")
    monkeypatch.setattr(
        "infrastructure.config.get_app_instance_id",
        lambda explicit=None: _IID,
    )
    monkeypatch.setattr(
        "infrastructure.perception.web_voice.get_web_voice_hub",
        lambda: SimpleNamespace(_session=None),
    )


def _capture_http(monkeypatch, payload=None, exc: Exception | None = None):
    """mock httpx.post：记录 (url, json) 并回放 payload/异常。"""
    calls: list[dict] = []

    def _fake_post(url, json=None, timeout=None):
        calls.append({"url": url, "json": json})
        if exc is not None:
            raise exc
        return SimpleNamespace(json=lambda: payload)

    import httpx
    monkeypatch.setattr(httpx, "post", _fake_post)
    return calls


def test_set_silent_period_worker_http_loopback(monkeypatch):
    """worker 无进程内会话 → HTTP 回环 master；keywords 已废除不回传
    （2026-11-10 zhp：唤醒词与实例「唤醒词」合体，模型不传词）。
    2026-12-11 zhp 四模式：缺省进待机（persist 回环 True），listen=true
    进聆听（persist 回环 False）——档位随载荷走，master 侧照此选闲置档。"""
    _as_worker(monkeypatch)
    calls = _capture_http(
        monkeypatch, payload={"ok": True, "keywords": ["小满", "注册"]},
    )
    out = json.loads(_handle_set_silent_period({"minutes": 30, "keywords": ["小满"]}))
    assert out["ok"] is True
    assert out["keywords"] == ["小满", "注册"]   # 唤醒词由 master 侧 config/默认决定
    assert "已进入待机" in out["note"] and out["persist"] is True
    assert "90 秒" in out["note"]                # 闲置回档时长取自引擎常量，不另写死
    assert len(calls) == 1
    assert calls[0]["url"] == _ENDPOINT
    assert calls[0]["json"] == {
        "instance": _IID,
        "action": "set_silent_period",
        "params": {"minutes": 30.0, "persist": True},   # keywords 不回传（模型不传词）
    }
    # listen=true → 聆听档
    out = json.loads(_handle_set_silent_period({"minutes": 0, "listen": True}))
    assert "已进入聆听" in out["note"] and out["persist"] is False
    assert calls[1]["json"]["params"] == {"minutes": 0.0, "persist": False}


def test_set_silent_period_in_process_selects_rest_mode():
    """进程内有会话：档位与「选定的闲置档」一起交给会话（rest 与 persist 同值
    ——人选/模型选哪一档，之后对话闲置就回哪一档，2026-12-11 zhp）。"""
    class _S:
        instance_id = _IID
        _silent_keywords = ["小满"]
        calls: list = []

        def enter_silent_period(self, **kw):
            self.calls.append(kw)

    sess = _S()
    patcher = patch("interfaces.tools.voice_tools._voice_session", lambda: sess)
    with patcher:
        out = json.loads(_handle_set_silent_period({}))
        assert json.loads(_handle_set_silent_period({"listen": True}))["persist"] is False
    assert [(c["persist"], c["rest"]) for c in sess.calls] == [(True, True), (False, False)]
    assert out["ok"] is True


def test_set_silent_period_worker_keywords_ignored(monkeypatch):
    """模型传 keywords（字符串/数组）一律忽略：payload 不携带（新契约）。"""
    _as_worker(monkeypatch)
    calls = _capture_http(monkeypatch, payload={"ok": True, "keywords": ["小满"]})
    out = json.loads(_handle_set_silent_period({"minutes": 0, "keywords": "小满，注册"}))
    assert out["ok"] is True
    assert "keywords" not in calls[0]["json"]["params"]


def test_set_silent_period_master_no_session(monkeypatch):
    """worker 回环成功但 master 无会话（code=no_session）→ 原无会话错误文案。"""
    _as_worker(monkeypatch)
    _capture_http(
        monkeypatch,
        payload={"ok": False, "error": "当前没有活跃的语音会话", "code": "no_session"},
    )
    out = json.loads(_handle_set_silent_period({"minutes": 30}))
    assert out["ok"] is False
    assert out["error"] == "当前没有活跃的语音会话"


def test_set_silent_period_transport_failure(monkeypatch):
    """回环传输失败 → 回落无会话错误（不抛异常、agent 可读）。"""
    _as_worker(monkeypatch)
    _capture_http(monkeypatch, exc=ConnectionError("master down"))
    out = json.loads(_handle_set_silent_period({"minutes": 30}))
    assert out["ok"] is False
    assert out["error"] == "当前没有活跃的语音会话"


def test_set_silent_period_master_process_no_http(monkeypatch):
    """非 worker 进程（master 内无会话）→ 不发起 HTTP，行为与修复前一致。"""
    monkeypatch.delenv("L4_INSTANCE_ID", raising=False)
    monkeypatch.delenv("DIGITAL_LIFE_INSTANCE_ID", raising=False)
    monkeypatch.setattr(
        "infrastructure.config.get_app_instance_id",
        lambda explicit=None: _IID,
    )
    monkeypatch.setattr(
        "infrastructure.perception.web_voice.get_web_voice_hub",
        lambda: SimpleNamespace(_session=None),
    )

    import httpx

    def _no_post(*a, **k):  # 任何 HTTP 调用即失败
        raise AssertionError("master 进程不应发起回环 HTTP")

    with patch.object(httpx, "post", _no_post):
        out = json.loads(_handle_set_silent_period({"minutes": 30}))
    assert out["ok"] is False
    assert out["error"] == "当前没有活跃的语音会话"


def test_end_silent_period_worker_loopback(monkeypatch):
    """end 回环：master 返回收集条数；不在静默期 → 原友好文案。"""
    _as_worker(monkeypatch)
    calls = _capture_http(
        monkeypatch, payload={"ok": True, "in_silent": True, "collected": 3},
    )
    out = json.loads(_handle_end_silent_period({}))
    assert out["ok"] is True and "3 条" in out["note"]
    assert calls[0]["json"]["action"] == "end_silent_period"

    _capture_http(monkeypatch, payload={"ok": True, "in_silent": False})
    out = json.loads(_handle_end_silent_period({}))
    assert out == {"ok": True, "note": "当前不在静默期"}

    # master 侧真实异常（非 no_session）→ 如实透传，不假报"不在静默期"
    _capture_http(monkeypatch, payload={"ok": False, "error": "flush failed"})
    out = json.loads(_handle_end_silent_period({}))
    assert out == {"ok": False, "error": "flush failed"}


def test_get_silent_log_worker_loopback(monkeypatch):
    """log 回环：entries/in_silent/total 透传 master 事实。"""
    _as_worker(monkeypatch)
    entries = [{"time": "10:00:00", "text": "李明：小满在吗"}]
    _capture_http(
        monkeypatch,
        payload={"ok": True, "in_silent": True, "total": 1, "entries": entries},
    )
    out = json.loads(_handle_get_silent_log({"last_n": 100}))
    assert out["ok"] is True and out["in_silent"] is True
    assert out["total"] == 1 and out["entries"] == entries


def test_get_latest_input_worker_loopback(monkeypatch):
    """listen 查询回环：快照+attending 组装与直调同构。"""
    _as_worker(monkeypatch)
    snap = {
        "seconds_since_last_speech": 5.0,
        "asr_active": False,
        "done_threshold_s": 3.0,
        "is_done": True,
    }
    _capture_http(
        monkeypatch,
        payload={"ok": True, "snapshot": snap, "attending": "李明", "attention_note": ""},
    )
    out = json.loads(_handle_get_latest_input({}))
    assert out["ok"] is True and out["is_done"] is True
    assert out["attending"] == "李明"
    assert "attention_note" not in out  # 空注释不携带（与直调一致）


# ── master 路由 handler（不起真服务，直接调协程）──

class _FakeRequest:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


class _FakeSession:
    def __init__(self, iid=_IID):
        self.instance_id = iid
        self._silent_keywords: list[str] = []
        self._silent_buf: list[tuple[float, str]] = []
        self.entered: dict | None = None

    def enter_silent_period(self, *, minutes, keywords=None, reason="", persist=False,
                            rest=None, downgraded=False):
        self.entered = {"minutes": minutes, "reason": reason,
                        "persist": persist, "rest": rest, "downgraded": downgraded}
        self._silent_persist = bool(persist)   # ws 路由回包读它
        self._silent_keywords = list(keywords or [])   # None 兼容（新契约不传词）
        self._silent_buf = []


def _run_control(monkeypatch, body, session):
    from application.api.voice_ws_routes import _handle_voice_session_control

    monkeypatch.setattr(
        "infrastructure.perception.web_voice.get_web_voice_hub",
        lambda: SimpleNamespace(_session=session),
    )
    resp = asyncio.run(_handle_voice_session_control(_FakeRequest(body)))
    return json.loads(resp.text)


def test_route_session_control_no_session(monkeypatch):
    """master 无会话 → ok=False + code=no_session（worker 据此回落原文案）。"""
    out = _run_control(
        monkeypatch,
        {"instance": _IID, "action": "set_silent_period", "params": {}},
        session=None,
    )
    assert out["ok"] is False and out["code"] == "no_session"


def test_route_session_control_instance_mismatch(monkeypatch):
    """会话跑在别的实例上 → 同样 no_session（与工具进程内判定同口径）。"""
    out = _run_control(
        monkeypatch,
        {"instance": _IID, "action": "set_silent_period", "params": {}},
        session=_FakeSession(iid="iid-other"),
    )
    assert out["ok"] is False and out["code"] == "no_session"


def test_route_session_control_set_dispatch(monkeypatch):
    """set 动作真实调 enter_silent_period；keywords 不透传（新契约：
    唤醒词归实例配置（perception.wake_words），master 侧不收模型传词）。
    persist 同时作为「选定的闲置档」（rest）传下去——走这个口的都是显式
    选择（页面菜单 / 模型工具），2026-12-11 zhp 四模式。"""
    sess = _FakeSession()
    out = _run_control(
        monkeypatch,
        {"instance": _IID, "action": "set_silent_period",
         "params": {"minutes": 30.0, "keywords": ["小满"], "persist": True}},
        session=sess,
    )
    assert out == {"ok": True, "keywords": [], "persist": True}   # 回包=会话现行词（Fake 未配=空）
    assert sess.entered == {"minutes": 30.0, "reason": "模型设置",
                            "persist": True, "rest": True,
                            "downgraded": False}   # 无 keywords 形参（模型传词被忽略）
    # 不带 persist = 聆听档（旧页面/旧 worker 的缺省）
    out = _run_control(
        monkeypatch,
        {"instance": _IID, "action": "set_silent_period", "params": {"minutes": 0}},
        session=sess,
    )
    assert out["persist"] is False and sess.entered["rest"] is False


def test_route_session_control_unknown_action(monkeypatch):
    sess = _FakeSession()
    out = _run_control(
        monkeypatch,
        {"instance": _IID, "action": "no_such_action", "params": {}},
        session=sess,
    )
    assert out["ok"] is False and "unknown action" in out["error"]


@pytest.mark.parametrize("body", [
    {"action": "set_silent_period", "params": {}},          # 缺 instance
    {"instance": _IID, "params": {}},                        # 缺 action
])
def test_route_session_control_missing_fields(monkeypatch, body):
    out = _run_control(monkeypatch, body, session=_FakeSession())
    assert out["ok"] is False
