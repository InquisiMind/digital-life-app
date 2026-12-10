"""通用场景兜底的单元测试：解析、换算、指纹重验、渲染冒烟。不碰真机。"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from desktop_operator.errors import OperatorError
from desktop_operator.scene import Scene, parse_point, parse_spec, sig_similar
from tests.perception_helpers import canvas, make_frame, make_target, rect
from wechat_perception.elements import Element
from wechat_perception.scene_pack import inventory, render_pack


class _FakeFrame:
    """最小 Frame：够 extract/inventory/render_pack 用。"""

    def __init__(self, rgba, target):
        self._rgba = rgba
        self.target = target

    @property
    def scale_x(self):
        return float(self.target.scale)

    @property
    def scale_y(self):
        return float(self.target.scale)

    def pixels(self):
        return self._rgba

    def to_pixels(self, box):
        l, t, r, b = box
        s = self.target.scale
        ox, oy = self.target.bounds[0], self.target.bounds[1]
        return (int(round((l - ox) * s)), int(round((t - oy) * s)), int(round((r - ox) * s)), int(round((b - oy) * s)))


def _element(idx, box, text="", sig="", kind="text", source="ocr"):
    return Element(id=f"e{idx}", box=box, kind=kind, text=text, source=source, confidence=1.0, sig=sig)


def _sig_value(v: float) -> str:
    return "[" + ",".join(str(v) for _ in range(64)) + "]"


def test_parse_point_and_spec():
    assert parse_point("62·88") == (62, 88)
    assert parse_point("63,45") == (63, 45)
    assert parse_point(" 123，45 ") == (123, 45)
    assert parse_spec("e12") == ("element", "e12")
    assert parse_spec("62·88") == ("point", "62·88")
    with pytest.raises(OperatorError):
        parse_point("abc")
    with pytest.raises(OperatorError):
        parse_point("500·10")
    with pytest.raises(OperatorError):
        parse_spec("12")


def test_sig_similar():
    assert sig_similar(_sig_value(10), _sig_value(15))
    assert not sig_similar(_sig_value(10), _sig_value(80))
    assert not sig_similar("", _sig_value(10))
    assert not sig_similar("[1,2]", "[1,2,3]")


def _target_at(width=400.0, height=300.0, origin=(100.0, 100.0), pid=4242):
    from wechat_perception.types import WindowTarget

    return WindowTarget(pid=pid, bundle_id="com.test.app", app_name="微信", window_id=1, title="测试",
                        bounds=(origin[0], origin[1], origin[0] + width, origin[1] + height), scale=2.0, on_screen=True)


def _make_scene(tmp_path, target, extractor=None, pid=4242):
    def resolver():
        return _target_at(width=target.bounds[2] - target.bounds[0], height=target.bounds[3] - target.bounds[1],
                          origin=(target.bounds[0], target.bounds[1]), pid=pid)

    frame = _FakeFrame(canvas(target.bounds[2] - target.bounds[0], target.bounds[3] - target.bounds[1], (240, 240, 240)), target)
    clicks: list[tuple] = []

    def capture(t):
        return frame

    scene = Scene(tmp_path, resolver=resolver, capture=capture,
                  extractor=extractor or (lambda f: [_element(1, (100.0, 100.0, 140.0, 120.0), "按钮", sig=_sig_value(20.0))]),
                  poster=clicks.append, keys=_FakeKeys())
    return scene, clicks


class _FakeKeys:
    def __init__(self):
        self.typed = []
        self.pressed = []

    def post_text(self, pid, text, **kwargs):
        self.typed.append((pid, text))

    def post(self, pid, key, mods=(), **kwargs):
        self.pressed.append((pid, key, tuple(mods)))


def test_take_lists_text_elements_in_plaintext(tmp_path):
    """清单=明文+只收文字元素（12-10 定案：图上标的=清单有的，一比一；icon 不进）。
    掩码已从场景包拆除——包图本身是明文，再打码只是恶心模型。"""
    target = _target_at()
    scene, _ = _make_scene(tmp_path, target,
                           extractor=lambda f: [_element(1, (100.0, 100.0, 140.0, 120.0), "按钮"),
                                                _element(2, (100.0, 130.0, 120.0, 150.0), "", kind="icon", source="blob")])
    out = scene.take()
    assert out["app"] == "微信"
    assert out["elements"] == [{"id": "e1", "kind": "text", "text": "按钮"}]
    assert out["count"] == 1
    assert Path(out["pack"]).exists()


def test_take_skips_phantom_window(tmp_path):
    """最大的那扇是恒黑假窗时（网易云实测），take 要换到有内容的真窗。"""
    from wechat_perception.types import WindowTarget

    def _t(window_id, w, h):
        return WindowTarget(pid=4242, bundle_id="com.test.app", app_name="测试", window_id=window_id,
                            title="", bounds=(100.0, 100.0, 100.0 + w, 100.0 + h), scale=2.0, on_screen=True)

    phantom, real = _t(2, 800.0, 600.0), _t(1, 400.0, 300.0)  # 假窗比真窗大
    real_rgba = canvas(400.0, 300.0, (240, 240, 240))
    rect(real_rgba, (40.0, 40.0, 60.0, 55.0), (20, 20, 20))  # 有内容才不像幽灵
    frames = {phantom.window_id: _FakeFrame(canvas(800.0, 600.0, (5, 5, 5)), phantom),  # 整窗一色 = 幽灵
              real.window_id: _FakeFrame(real_rgba, real)}

    def capture(t):
        return frames[t.window_id]

    scene = Scene(tmp_path, resolver=lambda: phantom, alternates=lambda first: [phantom, real], capture=capture,
                  extractor=lambda f: [_element(1, (100.0, 100.0, 140.0, 120.0), "按钮")], poster=lambda p: None,
                  keys=_FakeKeys())
    out = scene.take()
    assert out["window"]["w"] == 400.0  # 落在真窗上，不是幽灵窗
    assert out["count"] == 1


def test_click_element_revalidates_and_posts(tmp_path):
    target = _target_at()
    scene, clicks = _make_scene(tmp_path, target)
    scene.take()
    res = scene.click("e1")
    assert res["ok"] is True
    # 元素中心 (120,110) 是全局点，直接点它
    assert clicks == [(120.0, 110.0)]
    # 0–400 坐标路：窗口 400x300 @ (100,100)，(100,150) → 全局 (100+100, 100+112.5)
    scene.click("100·150")
    assert clicks[-1] == (200.0, 212.5)


def test_click_refuses_when_element_gone(tmp_path):
    target = _target_at()
    scene, clicks = _make_scene(tmp_path, target)
    scene.take()  # 清单里有 e1
    scene._extract = lambda f: []  # 下一次抽取什么都没有了
    with pytest.raises(OperatorError) as exc:
        scene.click("e1")
    assert exc.value.code == "scene_changed"
    assert clicks == []


def test_click_refuses_when_app_changed(tmp_path):
    target = _target_at()
    scene, _ = _make_scene(tmp_path, target)
    scene.take()
    scene._resolver = lambda: _target_at(pid=9999)
    with pytest.raises(OperatorError) as exc:
        scene.click("e1")
    assert exc.value.code == "app_changed"


def test_click_needs_scene_first(tmp_path):
    target = _target_at()
    scene, _ = _make_scene(tmp_path, target)
    with pytest.raises(OperatorError) as exc:
        scene.click("e1")
    assert exc.value.code == "no_scene"


def test_click_pins_to_scene_window_not_phantom(tmp_path):
    """scene 换到真窗后，click 的回读和坐标也得钉在真窗上（网易云实测：解析器永远先给幽灵窗）。"""
    from wechat_perception.types import WindowTarget

    def _t(window_id, w, h):
        return WindowTarget(pid=4242, bundle_id="com.test.app", app_name="测试", window_id=window_id,
                            title="", bounds=(100.0, 100.0, 100.0 + w, 100.0 + h), scale=2.0, on_screen=True)

    phantom, real = _t(2, 800.0, 600.0), _t(1, 400.0, 300.0)  # 假窗比真窗大
    real_rgba = canvas(400.0, 300.0, (240, 240, 240))
    rect(real_rgba, (40.0, 40.0, 60.0, 55.0), (20, 20, 20))  # 有内容才不像幽灵
    frames = {phantom.window_id: _FakeFrame(canvas(800.0, 600.0, (5, 5, 5)), phantom),
              real.window_id: _FakeFrame(real_rgba, real)}
    grabbed: list[int] = []
    clicks: list[tuple] = []

    def capture(t):
        grabbed.append(t.window_id)
        return frames[t.window_id]

    scene = Scene(tmp_path, resolver=lambda: phantom, alternates=lambda first: [phantom, real], capture=capture,
                  extractor=lambda f: [_element(1, (100.0, 100.0, 140.0, 120.0), "按钮")], poster=clicks.append,
                  keys=_FakeKeys())
    scene.take()  # 主候选是幽灵窗，take 换到真窗 window_id=1
    grabbed.clear()
    scene.click("e1")  # 回读不许再抓幽灵窗（空帧会让守卫误喊「界面变了」）
    assert grabbed == [1]
    assert clicks == [(120.0, 110.0)]  # 元素中心按真窗坐标落点


def test_type_key_scroll(tmp_path):
    target = _target_at()
    scene, _ = _make_scene(tmp_path, target)
    scene.take()
    keys = scene._keys
    scene.type_text("你好")
    assert keys.typed == [(4242, "你好")]
    scene.press("return")
    assert keys.pressed == [(4242, "return", ())]
    scene.press("cmd+a")  # 组合键要拆开投：post 只吃单键名（12-10 微信实弹抓出）
    assert keys.pressed[-1] == (4242, "a", ("cmd",))
    res = scene.scroll(-3)
    assert res["scrolled"] == -3


def test_drag_element_to_point_with_guard(tmp_path):
    """拖动：两端都按 click 的规矩解析，终点出窗拒拖（12-10 补的第六件套）。"""
    target = _target_at()
    scene, _ = _make_scene(tmp_path, target)
    scene.take()
    drags: list[tuple] = []
    scene._drag = lambda a, b: drags.append((a, b))
    res = scene.drag("e1", "180·100")
    assert res["ok"] is True
    assert drags == [((120.0, 110.0), (280.0, 175.0))]  # 元素中心（全局点）+ 0–400 映回全局
    with pytest.raises(OperatorError) as exc:
        scene.drag("e1", "500·100")  # 终点落在窗外（0–400 之外）
    assert exc.value.code == "bad_params"
    assert len(drags) == 1  # 拒拖的那次没出手


def test_render_pack_smoke(tmp_path):
    target = _target_at()
    rgba = canvas(400.0, 300.0, (240, 240, 240))
    rect(rgba, (40.0, 40.0, 60.0, 55.0), (20, 20, 20))
    frame = _FakeFrame(rgba, target)
    els = [_element(1, (140.0, 140.0, 160.0, 155.0), "发送")]
    pack = render_pack(frame, els, mouse_frac=(0.5, 0.5), out_dir=tmp_path, stem="t1")
    assert pack.exists()
    inv = inventory(frame, els, mouse_frac=(0.5, 0.5))
    assert inv["elements"][0] == {"id": "e1", "kind": "text", "text": "发送"}
    assert inv["mouse"]["coord"] == [200, 200]  # 0–400 口径


def test_enter_activates_and_marks_latest_pack(tmp_path):
    """看图操作模式入口：切前台→拍第一张包→落 latest 指针（引擎 deskop 跟随源按它取图）。"""
    target = _target_at()
    scene, _ = _make_scene(tmp_path, target)
    activated: list[str] = []
    scene._activator = lambda app: activated.append(app) or "微信"
    res = scene.enter("微信")
    assert res["ok"] is True and res["front"] == "微信"
    assert activated == ["微信"]
    assert Path(res["pack"]).exists()
    import json
    marker = json.loads((tmp_path / "current-pack.json").read_text())
    assert marker["app"] == "微信" and marker["pack"] == res["pack"]
    # 跟随帧要拼对照清单（12-10 zhp）：指针里带一比一元素清单，引擎按它拼 note
    assert marker["elements"] == [{"id": "e1", "kind": "text", "text": "按钮"}]


def test_enter_refuses_when_wrong_app_front(tmp_path):
    """激活器切完，前台却不是目标应用（被抢前台/没切成）→ 报错不动手。"""
    from wechat_perception.types import WindowTarget

    def _wrong():
        return WindowTarget(pid=4242, bundle_id="com.test.other", app_name="别的应用", window_id=1,
                            title="", bounds=(100.0, 100.0, 500.0, 400.0), scale=2.0, on_screen=True)

    scene, _ = _make_scene(tmp_path, _target_at())
    scene._activator = lambda app: "别的应用"
    scene._resolver = _wrong
    with pytest.raises(OperatorError) as exc:
        scene.enter("微信")
    assert exc.value.code == "app_changed"


def test_enter_osascript_recognizes_process_name(tmp_path, monkeypatch):
    """osascript 激活路（实弹 2026-12-10 三个坑）：or 必须写进 whose 括号；System Events 进程
    类没有 localized name 属性（中文名在 displayed name 上），属性写错直接语法错退出；
    微信进程名是 "WeChat" 不叫 "微信"——脚本要回实际进程名参与核实，只认请求名永远过不了。"""
    import subprocess

    from wechat_perception.types import WindowTarget

    calls: list[list[str]] = []

    def fake_run(argv, capture_output=True, timeout=10):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout=b"WeChat\n", stderr=b"")

    monkeypatch.setattr(subprocess, "run", fake_run)

    def _wechat_front():
        return WindowTarget(pid=4242, bundle_id="com.tencent.xinWeChat", app_name="WeChat", window_id=1,
                            title="", bounds=(100.0, 100.0, 500.0, 400.0), scale=2.0, on_screen=True)

    scene, _ = _make_scene(tmp_path, _target_at())
    scene._resolver = _wechat_front
    res = scene.enter("微信")  # 前台是 "WeChat"，与请求名 "微信" 互不为子串，靠脚本回报名过关
    assert res["ok"] is True and res["front"] == "WeChat"
    script = calls[0][2]
    assert 'whose (name is "微信" or displayed name is "微信")' in script  # 属性名与语法都对
    assert "return name of p" in script  # 要拿回实际进程名


def test_enter_osascript_failure_logged_not_swallowed(tmp_path, monkeypatch):
    """osascript 退出非零（语法错/权限拒）：不能吞掉——记 warning，核实照跑，前台不对就拒。"""
    import subprocess

    def fake_run(argv, capture_output=True, timeout=10):
        return subprocess.CompletedProcess(argv, 1, stdout=b"", stderr="execution error: 语法错误 (-2741)".encode())

    monkeypatch.setattr(subprocess, "run", fake_run)

    def _wrong():
        from wechat_perception.types import WindowTarget
        return WindowTarget(pid=4242, bundle_id="com.test.other", app_name="别的应用", window_id=1,
                            title="", bounds=(100.0, 100.0, 500.0, 400.0), scale=2.0, on_screen=True)

    scene, _ = _make_scene(tmp_path, _target_at())
    scene._resolver = _wrong
    with pytest.raises(OperatorError) as exc:
        scene.enter("微信")
    assert exc.value.code == "app_changed"
