"""server.py 关键注册哨兵（2026-10-30 11:25 被外部覆盖事故的防线）。

当天 server.py 被某外部操作覆盖成旧版：voice_ws 注册块丢失，/voice 404——
服务看起来"正常跑"但能力静默退化。本测试锁住注册必须在/不在源码里，
覆盖再现时 pytest 即刻报警。（哨兵只看源码文本，不起服务。）

2026-11-10 追加反向哨兵：感知热键全链已按 zhp 指令删除（"不需要快捷键
触发了"），若旧版覆盖把热键守护带回来，这里立刻报警。
"""
from __future__ import annotations

from pathlib import Path

_SERVER = Path(__file__).resolve().parents[1] / "infrastructure" / "http" / "server.py"


def test_voice_ws_registration_present():
    src = _SERVER.read_text(encoding="utf-8")
    assert "add_voice_ws_routes" in src, "voice_ws 注册块丢失（网页语音 404）"


def test_hotkey_chain_stays_deleted():
    """热键全链已删（2026-11-10）：守护、路由表、SIGUSR1 barge-in 不得回归。"""
    src = _SERVER.read_text(encoding="utf-8")
    assert "start_hotkey_router_daemon" not in src, "热键路由守护回归（已按 zhp 指令删除）"
    assert "_barge_in_worker" not in src, "master→worker SIGUSR1 barge-in 回归（已删）"
    assert "signal.SIGUSR1" not in src, "SIGUSR1 按键打断通道回归（已删；打断走 voice_ws stop_tts）"


def test_perception_single_guard_not_regressed():
    """感知守护不得以任何形式回回 worker 侧（历史上逐实例启动 = N 个全局监听）。"""
    src = _SERVER.read_text(encoding="utf-8")
    assert "start_perception_daemon(instance_id)" not in src, (
        "逐实例感知守护回归（worker 各自启动 PerceptionDaemon 旧版）"
    )
