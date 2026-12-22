"""AX 面回归——FakeAx 替身测编排层接线，Ax 纯逻辑用假 runner 喂 JSON。"""
from __future__ import annotations

import json
import os

import pytest

os.environ.setdefault("DESKTOPCTL_HOME", "/tmp/desktopctl-test-home")

from desktopctl.actions import Desktopctl          # noqa: E402
from desktopctl.ax import Ax, AxError              # noqa: E402
from desktopctl.config import Config               # noqa: E402


def _ctl(executor, ax) -> Desktopctl:
    cfg = Config()
    return Desktopctl(cfg=cfg, executor=executor, ax=ax)


class FakeAx:
    """替身：记录收到的 pid/bounds/调用；按预置剧本返回。"""

    def __init__(self, tree=None, hits=None, value=None, press_error=None,
                 close_error=None):
        self.tree_result = tree or {"idx": 0, "title": "窗", "trunc": False, "tree": {}}
        self.hits_result = {"idx": 0, "trunc": False, "hits": hits or []}
        self.value_result = value or {"r": "AXButton", "t": "按钮", "v": "内容"}
        self.press_error = press_error
        self.close_error = close_error
        self.calls: list[tuple[str, int, tuple]] = []
        self.pressed: list[str] = []
        self.closed = 0

    def tree(self, pid, bounds, depth=4, budget=400, title=None):
        self.calls.append(("tree", pid, bounds))
        return self.tree_result

    def locate(self, pid, bounds, name, exact=False, budget=1500, title=None):
        self.calls.append(("locate", pid, bounds))
        return self.hits_result

    def read(self, pid, bounds, path, title=None):
        self.calls.append(("read", pid, bounds))
        return self.value_result

    def press(self, pid, bounds, path, title=None):
        self.calls.append(("press", pid, bounds))
        if self.press_error:
            raise self.press_error
        self.pressed.append(path)

    def press_close_button(self, pid, bounds, title=None):
        self.calls.append(("close", pid, bounds))
        if self.close_error:
            raise self.close_error
        self.closed += 1


WIN = {"window_id": 42, "pid": 7, "owner": "Xmind", "title": "未命名",
       "bounds": {"x": 100, "y": 50, "width": 800, "height": 600}}


class OneWinExecutor:
    def list_windows(self, *, on_screen_only=True):
        return [WIN]

    def click(self, x, y, **kw):
        self.clicks = self.clicks if hasattr(self, "clicks") else []
        self.clicks.append((int(x), int(y)))
        return {"ok": True}


def _hit(path="0.1", role="AXButton", title="新建", press=True,
         pos=(100, 50), sz=(60, 24)):
    return {"p": path, "r": role, "t": title, "press": press,
            "pos": list(pos), "sz": list(sz)}


# ── 编排层接线 ────────────────────────────────────────────────────────────────

def test_ax_tree_happy_path():
    ax = FakeAx()
    out = _ctl(OneWinExecutor(), ax).ax_tree({"window_id": 42, "depth": 3})
    assert out["ok"] is True and out["owner"] == "Xmind"
    assert out["ax_title"] == "窗"
    assert ax.calls[0][0] == "tree" and ax.calls[0][1] == 7


def test_ax_tree_requires_window_id():
    out = _ctl(OneWinExecutor(), FakeAx()).ax_tree({})
    assert out["ok"] is False and out["error"] == "bad_args"


def test_ax_tree_window_gone():
    class NoWin(OneWinExecutor):
        def list_windows(self, *, on_screen_only=True):
            return []
    out = _ctl(NoWin(), FakeAx()).ax_tree({"window_id": 99})
    assert out["ok"] is False and out["error"] == "no_window"


def test_ax_click_presses_via_axpress():
    ex = OneWinExecutor()
    ax = FakeAx(hits=[_hit()])
    out = _ctl(ex, ax).ax_click({"target": "新建", "window_id": 42})
    assert out["ok"] is True and out["via"] == "axpress"
    assert out["element"]["path"] == "0.1"
    assert ax.pressed == ["0.1"]
    assert not getattr(ex, "clicks", [])   # 有 AXPress 就不落坐标


def test_ax_click_falls_back_to_center_click_when_not_pressable():
    ex = OneWinExecutor()
    ax = FakeAx(hits=[_hit(press=False, pos=(110, 60), sz=(80, 30))])
    out = _ctl(ex, ax).ax_click({"target": "新建", "window_id": 42})
    assert out["ok"] is True and out["via"] == "position_click"
    assert ex.clicks == [(110 + 40, 60 + 15)]   # 元素中心


def test_ax_click_not_found():
    out = _ctl(OneWinExecutor(), FakeAx(hits=[])).ax_click(
        {"target": "不存在", "window_id": 42})
    assert out["ok"] is False and out["error"] == "ax_not_found"
    assert "ax_tree" in out["message"]


def test_ax_click_no_press_no_position():
    out = _ctl(OneWinExecutor(), FakeAx(hits=[{"p": "0.1", "r": "AXGroup",
                                               "t": "x", "press": False,
                                               "pos": None, "sz": None}])).ax_click(
        {"target": "x", "window_id": 42})
    assert out["ok"] is False and out["error"] == "no_press"


def test_ax_read_returns_value():
    ax = FakeAx(hits=[_hit()], value={"r": "AXTextField", "t": "标题", "v": "桌面控制测试"})
    out = _ctl(OneWinExecutor(), ax).ax_read({"target": "标题", "window_id": 42})
    assert out["ok"] is True and out["value"] == "桌面控制测试"
    assert any(c[0] == "read" for c in ax.calls)


def test_close_window_presses_standard_button():
    ax = FakeAx()
    out = _ctl(OneWinExecutor(), ax).close_window({"window_id": 42})
    assert out["ok"] is True and ax.closed == 1


def test_close_window_reports_missing_button():
    out = _ctl(OneWinExecutor(), FakeAx(close_error=AxError("no_close", "没有关闭按钮"))
               ).close_window({"window_id": 42})
    assert out["ok"] is False and out["error"] == "no_close"


# ── Ax 纯逻辑（假 backend 喂假元素树，不碰真 AX）────────────────────────────

class El:
    """假元素：role/title/desc/value + 几何 + 动作 + 子树。"""

    def __init__(self, role, title=None, desc=None, value=None,
                 pos=None, sz=None, actions=(), kids=()):
        self.role, self.title, self.desc = role, title, desc
        self.value, self.pos, self.sz = value, pos, sz
        self.actions = list(actions)
        self.kids = list(kids)


class FakeBackend:
    """按 pid 挂一棵假树；记录 perform。"""

    def __init__(self, pid, window):
        self.pid, self.window = pid, window
        self.performed: list[str] = []

    def app_element(self, pid):
        if int(pid) != self.pid:
            raise AxError("no_window", "pid 不存在")
        return self.window

    def attr(self, el, name):
        return {"AXRole": el.role, "AXTitle": el.title, "AXDescription": el.desc,
                "AXValue": el.value, "AXPosition": el.pos, "AXSize": el.sz,
                "AXCloseButton": None,
                "AXWindows": [self.window]}.get(name)

    def actions(self, el):
        return list(el.actions)

    def perform(self, el, action):
        self.performed.append(action)

    def children(self, el):
        return list(el.kids)

    def enhance(self, app):
        pass   # 与真 backend 同形状；Ax 首查每 pid 调一次

    def point(self, v):
        return v

    def size(self, v):
        return v

    def scalar(self, v):
        return v


def _fake_app(pid=7, extra_kids=()):
    btn = El("AXButton", title="新建", pos=(110, 60), sz=(80, 30), actions=["AXPress"])
    text = El("AXStaticText", title="新建", pos=(0, 0), sz=(10, 10))
    field = El("AXTextField", title="标题", value="桌面控制测试")
    win = El("AXWindow", title="未命名", pos=(100, 50), sz=(800, 600),
             kids=[btn, text, field, *extra_kids])
    return FakeBackend(pid, win), btn, text, field


BOUNDS = (100, 50, 800, 600)


def test_ax_tree_builds_nodes_with_path_role_title():
    be, *_ = _fake_app()
    out = Ax(backend=be).tree(7, BOUNDS, depth=2)
    root = out["tree"]
    assert root["p"] == "0" and root["r"] == "AXWindow" and root["t"] == "未命名"
    assert root["c"] == 3 and root["k"][0]["p"] == "0.0"
    assert root["k"][0]["t"] == "新建" and root["k"][0]["press" if False else "r"] == "AXButton"
    assert out["trunc"] is False and out["title"] == "未命名"


def test_ax_tree_budget_truncates():
    wide = [El("AXButton", title=f"b{i}") for i in range(30)]
    be, *_ = _fake_app(extra_kids=wide)
    out = Ax(backend=be).tree(7, BOUNDS, depth=2, budget=5)
    assert out["trunc"] is True


def test_ax_locate_ranks_pressable_first_and_matches_contains():
    be, *_ = _fake_app()
    hits = Ax(backend=be).locate(7, BOUNDS, "新建")["hits"]
    assert hits[0]["press"] is True and hits[0]["p"] == "0.0"
    assert hits[1]["p"] == "0.1"
    assert hits[0]["pos"] == [110, 60] and hits[0]["sz"] == [80, 30]


def test_ax_locate_exact_filters():
    be, *_ = _fake_app(extra_kids=[El("AXButton", title="新建导图", actions=["AXPress"])])
    hits = Ax(backend=be).locate(7, BOUNDS, "新建", exact=True)["hits"]
    assert [h["p"] for h in hits] == ["0.0", "0.1"]   # 「新建导图」不算


def test_ax_locate_budget_truncates():
    deep = El("AXGroup", kids=[El("AXGroup", kids=[El("AXGroup", kids=[
        El("AXButton", title="深埋")])])])
    be, *_ = _fake_app(extra_kids=[deep])
    out = Ax(backend=be).locate(7, BOUNDS, "找不到的", budget=3)
    assert out["trunc"] is True and out["hits"] == []


def test_ax_read_by_path_returns_value():
    be, *_ = _fake_app()
    out = Ax(backend=be).read(7, BOUNDS, "0.2")
    assert out["v"] == "桌面控制测试" and out["r"] == "AXTextField"


def test_ax_press_performs_and_ranks():
    be, btn, *_ = _fake_app()
    Ax(backend=be).press(7, BOUNDS, "0.0")
    assert be.performed == ["AXPress"]


def test_ax_press_without_action_raises_no_press():
    be, _, text, _ = _fake_app()
    with pytest.raises(AxError) as ei:
        Ax(backend=be).press(7, BOUNDS, "0.1")
    assert ei.value.code == "no_press"


def test_ax_press_out_of_range_path():
    be, *_ = _fake_app()
    with pytest.raises(AxError) as ei:
        Ax(backend=be).press(7, BOUNDS, "0.9.9")
    assert ei.value.code == "no_path"


def test_ax_window_bounds_mismatch_is_no_window():
    be, *_ = _fake_app()
    with pytest.raises(AxError) as ei:
        Ax(backend=be).tree(7, (0, 0, 100, 100))
    assert ei.value.code == "no_window"


def test_ax_close_button_pressed():
    class WithClose(FakeBackend):
        def attr(self, el, name):
            if name == "AXCloseButton" and el is self.window:
                return self._close_btn
            return super().attr(el, name)

    be, *_ = _fake_app()
    fake = WithClose(be.pid, be.window)
    fake._close_btn = El("AXButton", title="关闭", actions=["AXPress"])
    Ax(backend=fake).press_close_button(7, BOUNDS)
    assert fake.performed == ["AXPress"]


def test_ax_close_without_button_raises_no_close():
    be, *_ = _fake_app()
    with pytest.raises(AxError) as ei:
        Ax(backend=be).press_close_button(7, BOUNDS)
    assert ei.value.code == "no_close"
