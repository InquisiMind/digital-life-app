"""电脑控制能力测试（infrastructure/computer + interfaces/tools/computer_tools）。

分层覆盖（2026-11-10 立项"控制这台电脑"）：
  - 驱动纯函数：组合键解析 / 坐标与参数值域校验
  - 工具 handler：参数透传（FakeDriver 注入）/ 权限错误的结构化文案
  - guard 档位闸语义：观察类 L0 通行，动作类 L2 在 ask/strict 弹卡
  - 注册接线：TOOL_MODULES 装载、computer toolset 接进 L4 场景集（web_search 事故守卫同款）

真实权限与 CGEvent 投放不进 pytest（TCC 状态依宿主环境）——冒烟另行执行。
"""

from __future__ import annotations

import json

import pytest

from infrastructure.computer.driver import (
    ComputerActionError,
    MacOSComputerDriver,
    parse_chord,
)


# ── 驱动纯函数：组合键解析 ────────────────────────────────────────────────────


class TestParseChord:
    def test_simple_key(self):
        mods, flags = parse_chord("Return")
        assert mods == [] and flags == 0

    def test_case_normalized(self):
        assert parse_chord("Return") == parse_chord("return") == parse_chord("RETURN")

    def test_chord_with_modifiers(self):
        mods, flags = parse_chord("cmd+shift+a")
        assert mods == ["cmd", "shift"]
        # kCGEventFlagMaskCommand=0x100000 | kCGEventFlagMaskShift=0x020000
        assert flags == 0x120000

    def test_modifier_aliases(self):
        assert parse_chord("ctrl+c")[1] == parse_chord("control+c")[1]
        assert parse_chord("alt+c")[1] == parse_chord("opt+c")[1] == parse_chord("option+c")[1]
        assert parse_chord("super+c")[1] == parse_chord("cmd+c")[1]

    def test_unknown_key(self):
        with pytest.raises(ComputerActionError, match="未知按键"):
            parse_chord("F25")

    def test_unknown_modifier(self):
        with pytest.raises(ComputerActionError, match="未知修饰符"):
            parse_chord("hyper+c")

    def test_empty(self):
        with pytest.raises(ComputerActionError, match="按键为空"):
            parse_chord("")


# ── 驱动参数校验（权限预检 monkeypatch 成通过，专测值域）────────────────────


@pytest.fixture()
def trusted_driver(monkeypatch):
    import infrastructure.computer.driver as drv

    monkeypatch.setattr(drv, "accessibility_trusted", lambda: True)
    monkeypatch.setattr(drv, "screen_recording_trusted", lambda: True)
    return MacOSComputerDriver()


class TestDriverValidation:
    def test_click_rejects_non_integer_coords(self, trusted_driver):
        with pytest.raises(ComputerActionError, match="坐标必须是整数"):
            trusted_driver.click("abc", 10)

    def test_click_rejects_negative_coords(self, trusted_driver):
        with pytest.raises(ComputerActionError, match="坐标不能为负"):
            trusted_driver.click(-1, 10)

    def test_click_rejects_bad_button(self, trusted_driver):
        with pytest.raises(ComputerActionError, match="mouse_button"):
            trusted_driver.click(10, 10, button="double")

    def test_click_rejects_bad_count(self, trusted_driver):
        with pytest.raises(ComputerActionError, match="click_count"):
            trusted_driver.click(10, 10, click_count=9)

    def test_scroll_rejects_bad_direction(self, trusted_driver):
        with pytest.raises(ComputerActionError, match="direction"):
            trusted_driver.scroll(0, 0, "sideways")

    def test_scroll_rejects_bad_amount(self, trusted_driver):
        with pytest.raises(ComputerActionError, match="amount"):
            trusted_driver.scroll(0, 0, "down", amount=99)

    def test_type_rejects_empty_text(self, trusted_driver):
        with pytest.raises(ComputerActionError, match="text 不能为空"):
            trusted_driver.type_text("")

    def test_key_rejects_unknown_chord(self, trusted_driver):
        with pytest.raises(ComputerActionError):
            trusted_driver.press_key("hyper+p")

    def test_accessibility_denied_gives_guidance(self, monkeypatch):
        import infrastructure.computer.driver as drv

        monkeypatch.setattr(drv, "accessibility_trusted", lambda: False)
        driver = MacOSComputerDriver()
        with pytest.raises(ComputerActionError, match="辅助功能"):
            driver.click(10, 10)


# ── 工具 handler：FakeDriver 注入测参数透传与错误文案 ────────────────────────


class FakeDriver(MacOSComputerDriver):
    """记录调用的假驱动（继承校验逻辑可复用，动作方法全部重写为记账）。"""

    def __init__(self):
        super().__init__()
        self.calls: list[tuple] = []

    def screenshot(self, out_path, *, window_id=None, monitor=1):
        from pathlib import Path

        Path(out_path).write_bytes(b"png")
        self.calls.append(("screenshot", str(out_path), window_id, monitor))
        return {"path": str(out_path), "width": 100, "height": 80,
                "scale": 1.0, "normalized": True, "window_id": window_id}

    def list_windows(self, *, on_screen_only=True):
        self.calls.append(("list_windows", on_screen_only))
        return [{"window_id": 7, "pid": 42, "owner": "Finder",
                 "title": "下载", "bounds": {"x": 0, "y": 0, "width": 800, "height": 600}}]

    def activate_window(self, window_id):
        self.calls.append(("activate_window", window_id))
        return {"ok": True, "window_id": window_id, "pid": 42}

    def click(self, x, y, *, button="left", click_count=1):
        self.calls.append(("click", x, y, button, click_count))
        return {"ok": True, "x": x, "y": y}

    def type_text(self, text):
        self.calls.append(("type", text))
        return {"ok": True, "chars": len(text)}

    def press_key(self, key, modifiers=None):
        self.calls.append(("key", key, modifiers))
        return {"ok": True, "key": key, "modifiers": modifiers or []}

    def scroll(self, x, y, direction, amount=3):
        self.calls.append(("scroll", x, y, direction, amount))
        return {"ok": True, "direction": direction, "amount": amount}


@pytest.fixture()
def fake_driver(monkeypatch):
    fd = FakeDriver()
    import interfaces.tools.computer_tools as ct

    monkeypatch.setattr(ct, "get_driver", lambda: fd)
    return fd


def _payload(result: str) -> dict:
    data = json.loads(result)
    assert not data.get("error"), f"tool returned error: {data}"
    return data


class TestComputerToolHandlers:
    def test_screenshot_passes_window_and_monitor(self, fake_driver, tmp_path, monkeypatch):
        import interfaces.tools.computer_tools as ct

        monkeypatch.setattr(ct, "_screenshot_dir", lambda: tmp_path)
        out = _payload(ct._handle_computer_screenshot({"window_id": 7, "monitor": 0}))
        assert out["ok"] and out["width"] == 100
        assert fake_driver.calls[0] == ("screenshot", out["path"], 7, 0)

    def test_list_windows_shape(self, fake_driver):
        import interfaces.tools.computer_tools as ct

        out = _payload(ct._handle_computer_list_windows({}))
        assert out["count"] == 1
        assert out["windows"][0]["window_id"] == 7

    def test_activate_requires_window_id(self, fake_driver):
        import interfaces.tools.computer_tools as ct

        result = ct._handle_computer_activate_window({})
        assert "window_id" in json.loads(result)["error"]

    def test_click_passes_args(self, fake_driver):
        import interfaces.tools.computer_tools as ct

        out = _payload(ct._handle_computer_click({"x": 5, "y": 6, "button": "right",
                                                  "click_count": 2}))
        assert out["ok"]
        assert fake_driver.calls[-1] == ("click", 5, 6, "right", 2)

    def test_type_and_key_pass_args(self, fake_driver):
        import interfaces.tools.computer_tools as ct

        _payload(ct._handle_computer_type({"text": "你好\nworld"}))
        _payload(ct._handle_computer_key({"key": "cmd+c"}))
        _payload(ct._handle_computer_key({"key": "c", "modifiers": ["cmd"]}))
        kinds = [c[0] for c in fake_driver.calls]
        assert kinds == ["type", "key", "key"]
        assert fake_driver.calls[0][1] == "你好\nworld"
        assert fake_driver.calls[2][2] == ["cmd"]

    def test_scroll_passes_args(self, fake_driver):
        import interfaces.tools.computer_tools as ct

        out = _payload(ct._handle_computer_scroll({"x": 1, "y": 2,
                                                   "direction": "up", "amount": 5}))
        assert fake_driver.calls[-1] == ("scroll", 1, 2, "up", 5)
        assert out["direction"] == "up"

    def test_computer_action_error_becomes_guidance_text(self, fake_driver, monkeypatch):
        """权限缺失 → 结构化错误文案（带"辅助功能"指引），不是裸异常前缀。

        dispatch 实际调用的是注册点包装后的 handler（_safe），这里同形调用。"""
        import interfaces.tools.computer_tools as ct
        from infrastructure.computer.driver import accessibility_guidance

        def denied_click(x, y, *, button="left", click_count=1):
            raise ComputerActionError(f"无法点击：{accessibility_guidance()}")

        fake_driver.click = denied_click
        registered = ct._safe(ct._handle_computer_click)
        result = registered({"x": 1, "y": 2})
        data = json.loads(result)
        assert data["error"]
        assert "辅助功能" in data["error"]
        assert "系统设置" in data["error"]


# ── guard 档位闸语义 ──────────────────────────────────────────────────────────


@pytest.fixture()
def guard_env(monkeypatch):
    """隔离 guard 的配置面：档位可注入、授权请求 mock 掉（不落盘不弹卡）。"""
    import infrastructure.security.auth_requests as auth
    import infrastructure.security.guard as guard

    holder = {"policy": "loose"}
    monkeypatch.setattr(guard, "policy_of", lambda iid: holder["policy"])
    monkeypatch.setattr(auth, "is_session_allowed", lambda iid, name, args: False)
    monkeypatch.setattr(auth, "create",
                        lambda iid, name, args, why, level: {"id": "req_test"})
    return holder


class TestGuardLevels:
    def test_observe_tools_are_readonly(self):
        from infrastructure.security.guard import RISK_READONLY, risk_of

        assert risk_of("computer_screenshot") == RISK_READONLY
        assert risk_of("computer_list_windows") == RISK_READONLY

    def test_action_tools_are_execute_level(self):
        from infrastructure.security.guard import RISK_EXECUTE, risk_of

        for name in ("computer_click", "computer_type", "computer_key",
                     "computer_scroll", "computer_activate_window"):
            assert risk_of(name) == RISK_EXECUTE, name

    def test_loose_allows_actions_without_confirm(self, guard_env):
        from infrastructure.security.guard import guard_tool_call

        res = guard_tool_call("computer_click", {"x": 1, "y": 2}, "iid")
        assert res["ok"] and res["risk"] == 2

    def test_ask_gates_actions(self, guard_env):
        from infrastructure.security.guard import guard_tool_call

        guard_env["policy"] = "ask"
        res = guard_tool_call("computer_click", {"x": 1, "y": 2}, "iid")
        assert not res["ok"] and res["level"] == "needs_confirm"
        assert res["auth_request_id"] == "req_test"
        # 文案要人类能懂（指引对方批准/说明意图）
        assert "确认" in res["reason"]

    def test_strict_gates_actions(self, guard_env):
        from infrastructure.security.guard import guard_tool_call

        guard_env["policy"] = "strict"
        res = guard_tool_call("computer_type", {"text": "hi"}, "iid")
        assert not res["ok"] and res["level"] == "needs_confirm"

    def test_observe_passes_in_strict(self, guard_env):
        """只读观察在锁紧档也放行（同 sense 定级）。"""
        from infrastructure.security.guard import guard_tool_call

        guard_env["policy"] = "strict"
        for name in ("computer_screenshot", "computer_list_windows"):
            res = guard_tool_call(name, {}, "iid")
            assert res["ok"], (name, res)


# ── 注册接线（web_search 事故守卫同款）───────────────────────────────────────


class TestRegistration:
    def test_all_seven_tools_registered(self):
        from interfaces.tools import ensure_loaded
        from interfaces.tools.registry import registry

        ensure_loaded()
        names = {n for n in registry.get_all_tool_names() if n.startswith("computer_")}
        assert names == {
            "computer_screenshot", "computer_list_windows", "computer_activate_window",
            "computer_click", "computer_type", "computer_key", "computer_scroll",
        }
        assert all(registry.get_tool_to_toolset_map()[n] == "computer"
                   for n in names)

    def test_toolset_wired_into_scene_sets(self):
        """漏接场景集=所有唤醒路径不可见（2026-10-19 web_search 事故）。"""
        from domain.lifecycle.wake import L4_TASK_TOOLSETS, L4_TOOLSETS
        from interfaces.tools import ensure_loaded
        from interfaces.tools.registry import registry

        ensure_loaded()
        covered = set(L4_TOOLSETS) | set(L4_TASK_TOOLSETS)
        assert "computer" in covered
        registered = set(registry.get_tool_to_toolset_map().values())
        assert not (registered - covered - {"memory"})

    def test_toolset_availability_check(self):
        """check_fn 挂驱动依赖探测——本机应可用（mac + Quartz/mss）。"""
        import sys

        from interfaces.tools.registry import registry

        if sys.platform != "darwin":
            pytest.skip("non-mac host")
        assert registry.is_toolset_available("computer")


# ── 总闸（2026-11-10 zhp：系统设置配置面）——config/local.yaml computer.enabled ──

def test_computer_gate_default_on(monkeypatch, tmp_path):
    """local.yaml 无 computer 段 → 默认开启，computer 工具集在。"""
    import importlib

    import infrastructure.config as icfg
    p = tmp_path / "local.yaml"
    p.write_text("appearance:\n  theme: light\n", encoding="utf-8")
    monkeypatch.setattr(icfg, "get_system_config_path", lambda: p)
    wake = importlib.import_module("domain.lifecycle.wake")
    wake._computer_gate[0] = 0.0
    assert wake.computer_enabled() is True
    assert "computer" in wake.enabled_toolsets_for_reason("user")


def test_computer_gate_off_removes_toolset_only(monkeypatch, tmp_path):
    """enabled: false → computer 全场景剔除；其余工具集不误伤。"""
    import importlib

    import infrastructure.config as icfg
    p = tmp_path / "local.yaml"
    p.write_text("computer:\n  enabled: false\n", encoding="utf-8")
    monkeypatch.setattr(icfg, "get_system_config_path", lambda: p)
    wake = importlib.import_module("domain.lifecycle.wake")
    wake._computer_gate[0] = 0.0
    assert wake.computer_enabled() is False
    assert "computer" not in wake.enabled_toolsets_for_reason("user")
    assert "computer" not in wake.enabled_toolsets_for_reason("task_reminder")
    assert "actions" in wake.enabled_toolsets_for_reason("user")
    assert "terminal" in wake.enabled_toolsets_for_reason("task_reminder")
