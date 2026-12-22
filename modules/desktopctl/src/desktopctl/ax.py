"""AX 形态（辅助功能树）：读树 / 找元素 / 按名点 / 读值 / 逐窗关。

解耦规矩（zhp 2026-12-22 统筹方案）：
  - PyObjC 直连 AX C API（原生辅助功能通道）。osascript/JXA 方案被实测否决：
    每个属性一次跨进程调用 ~90ms/元素，Finder 树 8s 超时；C API 69 元素
    0.03s，快三个数量级（2026-12-22 实测）。
  - 窗口寻址用 window_id（list_windows 的 CG id）：按 pid 建 AXUIElement、
    按 AXPosition/AXSize 对 bounds 找 AX 窗口——绕开「显示名≠AX 进程名」
    的坑（飞书的 AX 进程名是 Feishu）。
  - 工具面只暴露读与定点动作，全量命令在这层不存在（close every window
    那类核弹没有入口）。
  - backend 可注入：单测喂假元素树，不碰真 AX。
非 macOS：NotImplementedError（Windows 以后用 UIA 实现同一个面）。
"""
from __future__ import annotations

import time

AX_TIMEOUT_HINT = "AX 查询异常——先 list_windows 核对窗口，或转视觉路"

NODE_BUDGET_TREE = 400     # ax_tree 输出节点预算（防巨型树灌爆上下文）
NODE_BUDGET_SEARCH = 1200  # 搜索预算
MAX_DEPTH_SEARCH = 14
MAX_KIDS_PER_NODE = 40     # 单节点展开子元素上限（巨型列表不灌爆）


class AxError(Exception):
    """AX 子层错误；code 进结果 error 字段，message 给主脑看。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class PyObjCBackend:
    """AX C API 封装。所有调用点可被单测替换（duck-type 即可）。"""

    def __init__(self):
        try:
            from ApplicationServices import (  # noqa: F401
                AXUIElementCopyActionNames,
                AXUIElementCopyAttributeValue,
                AXUIElementCreateApplication,
                AXUIElementPerformAction,
                AXValueGetType,
                AXValueGetValue,
                kAXValueCGPointType,
                kAXValueCGSizeType,
            )
            from ApplicationServices import AXUIElementSetAttributeValue
            self._copy_attr = AXUIElementCopyAttributeValue
            self._copy_actions = AXUIElementCopyActionNames
            self._perform = AXUIElementPerformAction
            self._create_app = AXUIElementCreateApplication
            self._set_attr = AXUIElementSetAttributeValue
            self._value_type = AXValueGetType
            self._value_get = AXValueGetValue
            self._pt_type = kAXValueCGPointType
            self._sz_type = kAXValueCGSizeType
        except ImportError as exc:   # pragma: no cover
            raise AxError("no_platform",
                          "AX 层要 pyobjc（ApplicationServices）；非 macOS 用 UIA 另实现"
                          ) from exc

    # ── 元素访问原语 ──────────────────────────────────────────────────────
    def app_element(self, pid: int):
        return self._create_app(int(pid))

    def attr(self, el, name: str):
        err, val = self._copy_attr(el, name, None)
        return val if err == 0 else None

    def actions(self, el) -> list[str]:
        err, acts = self._copy_actions(el, None)
        return list(acts) if err == 0 and acts else []

    def perform(self, el, action: str) -> None:
        err = self._perform(el, action)
        if err != 0:
            raise AxError("ax_perform_failed", f"AX 动作 {action} 执行失败（err={err}）")

    def children(self, el) -> list:
        kids = self.attr(el, "AXChildren")
        return list(kids) if kids else []

    def enhance(self, app) -> None:
        """Chromium/Electron 系应用（飞书/网易云…）默认不建 AX 树——设两个标准
        开关唤起；建树是异步的，头一两次查询可能仍浅。非 Chromium 应用不认这
        两个属性，设了报错也无害（静默）。2026-12-22 飞书实弹：设完树从 6 元素
        长出 14 组+BrowserUserView。"""
        for name in ("AXManualAccessibility", "AXEnhancedUserInterface"):
            try:
                self._set_attr(app, name, True)
            except Exception:
                pass
        time.sleep(0.5)   # 建树异步——给头一次查询留生长时间

    # ── 几何/标量换算 ─────────────────────────────────────────────────────
    # pyobjc 的 AXValueGetValue 出参直接回 (ok, CGPoint/CGSize)，不用 ctypes 结构体
    def point(self, v) -> tuple[float, float] | None:
        if v is None:
            return None
        try:
            ok, pt = self._value_get(v, self._pt_type, None)
            return (float(pt.x), float(pt.y)) if ok else None
        except Exception:
            return None

    def size(self, v) -> tuple[float, float] | None:
        if v is None:
            return None
        try:
            ok, sz = self._value_get(v, self._sz_type, None)
            return (float(sz.width), float(sz.height)) if ok else None
        except Exception:
            return None

    def scalar(self, v):
        """AXValue/标量统一转人话；数组等复杂值给摘要。"""
        if v is None:
            return None
        if isinstance(v, (str, int, float, bool)):
            return v
        pt = self.point(v)
        if pt is not None:
            return f"({pt[0]:.0f},{pt[1]:.0f})"
        sz = self.size(v)
        if sz is not None:
            return f"[{sz[0]:.0f}×{sz[1]:.0f}]"
        try:
            n = len(v)
        except TypeError:
            return str(v)[:80]
        return f"<{type(v).__name__}×{n}>"


class Ax:
    """AX 逻辑层：树构建/名字匹配/预算/路径寻址。backend 可注入。"""

    def __init__(self, backend=None):
        self._backend = backend
        self._enhanced: set[int] = set()   # 已做过 Chromium AX 唤起的 pid

    @property
    def backend(self):
        if self._backend is None:
            import platform

            if platform.system().lower() != "darwin":
                raise AxError("no_platform",
                              "AX 层只支持 macOS（Windows 走 UIA 另实现）")
            self._backend = PyObjCBackend()
        return self._backend

    # ── 窗口寻址 ──────────────────────────────────────────────────────────
    def _window(self, pid: int, bounds: tuple[int, int, int, int],
                title: str | None = None):
        """pid + CG bounds（+标题消歧）→ (AX 窗口引用, 窗口标题)。bounds 容差 3pt。

        同一进程两扇窗几何完全相同并不罕见（飞书=主窗+水印悬浮层，2026-12-22
        实弹：光按 bounds 永远拿到第一个）。CG 侧的窗口标题能对上 AXTitle 时
        优先选它，消掉歧义。"""
        be = self.backend
        app = be.app_element(pid)
        if pid not in self._enhanced:   # Chromium 系唤起 AX 建树（每 pid 一次）
            be.enhance(app)
            self._enhanced.add(pid)
        wins = be.attr(app, "AXWindows")
        if not wins:
            raise AxError("no_window", "AX 层看不到这个进程的窗口（可能刚被关掉，"
                          "或进程无窗）——先 list_windows 核对")
        cands: list[tuple] = []
        for w in wins:
            pos = be.point(be.attr(w, "AXPosition"))
            size = be.size(be.attr(w, "AXSize"))
            if pos and size and (abs(pos[0] - bounds[0]) <= 3
                                 and abs(pos[1] - bounds[1]) <= 3
                                 and abs(size[0] - bounds[2]) <= 3
                                 and abs(size[1] - bounds[3]) <= 3):
                cands.append((w, be.attr(w, "AXTitle")))
        if not cands:
            raise AxError("no_window",
                          "AX 层找不到匹配 bounds 的窗口（可能刚被关掉或移过位）——"
                          "先 list_windows 核对再试")
        if title:
            for w, t in cands:
                if t and str(t) == str(title):
                    return w, t
        return cands[0]

    def _navigate(self, win, path: str):
        """路径 "w.i.j…" → 元素引用；越界报 no_path。"""
        parts = str(path).split(".")
        el = win
        for i, s in enumerate(parts):
            idx = int(s)
            if i == 0:
                continue   # 第一段=窗口号，已在手
            kids = self.backend.children(el)
            if idx >= len(kids):
                raise AxError("no_path", f"路径 {path} 在第 {i} 段越界——"
                              "树可能变了，重新 ax_tree")
            el = kids[idx]
        return el

    # ── 四个动作 ──────────────────────────────────────────────────────────
    def tree(self, pid: int, bounds: tuple[int, int, int, int],
             depth: int = 4, budget: int = NODE_BUDGET_TREE,
             title: str | None = None) -> dict:
        """读窗口 AX 树：{"idx","title","trunc","tree"}；节点 {"p","r","t","c","k"}。"""
        be = self.backend
        win, title = self._window(pid, bounds, title)
        state = {"count": 0, "trunc": False}
        cap = max(1, min(int(depth), 8))   # 配置上限算一次——递归参数不能遮蔽它

        def node(el, path: str, lvl: int) -> dict:
            state["count"] += 1
            if state["count"] > budget:
                state["trunc"] = True
                return {}
            n: dict = {"p": path,
                       "r": be.attr(el, "AXRole") or "?",
                       "t": be.attr(el, "AXTitle") if be.attr(el, "AXTitle") is not None
                       else be.attr(el, "AXDescription")}
            if n["t"] is not None:
                n["t"] = str(n["t"])
            if lvl >= cap:
                return n
            kids = be.children(el)
            n["c"] = len(kids)
            if kids:
                arr = []
                for i, k in enumerate(kids[:MAX_KIDS_PER_NODE]):
                    child = node(k, f"{path}.{i}", lvl + 1)
                    if state["trunc"]:
                        break
                    if child:
                        arr.append(child)
                if arr:
                    n["k"] = arr
            return n

        tree = node(win, "0", 0)
        if state["trunc"]:
            tree = {**tree, "cut": True}
        return {"idx": 0, "title": str(title) if title else None,
                "trunc": state["trunc"], "tree": tree}

    def locate(self, pid: int, bounds: tuple[int, int, int, int], name: str,
               exact: bool = False, budget: int = NODE_BUDGET_SEARCH,
               title: str | None = None) -> dict:
        """按名找元素：{"idx","trunc","hits":[{p,r,t,press,pos,sz}]}，可点的排前。"""
        be = self.backend
        win, _ = self._window(pid, bounds, title)
        needle = str(name).strip().lower()
        hits: list[dict] = []
        state = {"count": 0, "trunc": False}

        def visit(el, path: str, depth: int) -> None:
            state["count"] += 1
            if state["count"] > budget:
                state["trunc"] = True
                return
            title = be.attr(el, "AXTitle")
            label = title if title is not None else be.attr(el, "AXDescription")
            if label is not None:
                s = str(label).lower()
                if (s == needle) if exact else (needle in s):
                    pos = be.point(be.attr(el, "AXPosition"))
                    size = be.size(be.attr(el, "AXSize"))
                    hits.append({"p": path,
                                 "r": be.attr(el, "AXRole") or "?",
                                 "t": str(label),
                                 "press": "AXPress" in be.actions(el),
                                 "pos": list(pos) if pos else None,
                                 "sz": list(size) if size else None})
            if len(hits) >= 8:
                return
            for i, k in enumerate(be.children(el)):
                visit(k, f"{path}.{i}", depth + 1)
                if len(hits) >= 8 or state["trunc"]:
                    return

        visit(win, "0", 0)
        hits.sort(key=lambda h: 0 if h["press"] else 1)
        return {"idx": 0, "trunc": state["trunc"], "hits": hits}

    def read(self, pid: int, bounds: tuple[int, int, int, int], path: str,
             title: str | None = None) -> dict:
        """按路径读元素：{"r","t","v"}。v 依次试 AXValue/AXHelp。"""
        be = self.backend
        win, _ = self._window(pid, bounds, title)
        el = self._navigate(win, path)
        v = be.scalar(be.attr(el, "AXValue"))
        if v is None:
            v = be.scalar(be.attr(el, "AXHelp"))
        return {"r": be.attr(el, "AXRole") or "?",
                "t": (lambda t: str(t) if t is not None else None)(
                    be.attr(el, "AXTitle")),
                "v": v}

    def press(self, pid: int, bounds: tuple[int, int, int, int], path: str,
              title: str | None = None) -> None:
        """按路径执行 AXPress；元素没有该动作时 AxError(no_press)。"""
        be = self.backend
        win, _ = self._window(pid, bounds, title)
        el = self._navigate(win, path)
        if "AXPress" not in be.actions(el):
            raise AxError("no_press", "这个元素没有 AXPress 动作（不可按名点）——"
                          "改走视觉 click")
        be.perform(el, "AXPress")

    def press_close_button(self, pid: int, bounds: tuple[int, int, int, int],
                           title: str | None = None) -> None:
        """按这扇窗的标准关闭按钮（AXCloseButton→AXPress）。逐窗，无全量入口。"""
        be = self.backend
        win, _ = self._window(pid, bounds, title)
        btn = be.attr(win, "AXCloseButton")
        if btn is None:
            raise AxError("no_close", "这扇窗没有标准关闭按钮（自定义窗框）——"
                          "去界面里找关闭控件")
        if "AXPress" not in be.actions(btn):
            raise AxError("no_press", "关闭按钮没有 AXPress 动作")
        be.perform(btn, "AXPress")
