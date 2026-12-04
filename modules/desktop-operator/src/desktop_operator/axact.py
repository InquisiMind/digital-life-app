"""无障碍树的写操作，和几个读的辅助。

读的正式实现（按选择器找、建索引）在感知模块的 AXProvider 里；这里只补动作层要用的：写值、设焦点、按一下，
以及不依赖索引的整树遍历（找标题精确匹配的搜索结果、数一个应用的无障碍树有多大）。

pyobjc 读出来的子元素数组不是 Python 的 list，尺寸和位置是 AXValueRef，这里统一转成普通类型。
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from desktop_operator.errors import OperatorError, Unsupported

MENU_ROLES = ("AXMenuBar", "AXMenu")
INPUT_ROLES = ("AXTextArea", "AXTextField", "AXComboBox", "AXSearchField")


def attr(element: Any, name: str) -> Any:
    """读一个属性。读不到返回 None。"""

    import ApplicationServices as AS

    if element is None:
        return None
    err, value = AS.AXUIElementCopyAttributeValue(element, name, None)
    if err != 0 or value is None:
        return None
    return value


def text_attr(element: Any, name: str) -> str:
    value = attr(element, name)
    return value if isinstance(value, str) else ""


def children(element: Any) -> list[Any]:
    value = attr(element, "AXChildren")
    return list(value) if hasattr(value, "__iter__") and not isinstance(value, (str, bytes)) else []


def size(element: Any) -> tuple[float, float] | None:
    """元素尺寸 (宽, 高)，逻辑点。"""

    import ApplicationServices as AS

    raw = attr(element, "AXSize")
    if raw is None:
        return None
    ok, out = AS.AXValueGetValue(raw, AS.kAXValueCGSizeType, None)
    if not ok or out is None:
        return None
    if hasattr(out, "width"):
        return float(out.width), float(out.height)
    try:
        return float(out[0]), float(out[1])
    except (TypeError, ValueError, IndexError):
        return None


def walk(root: Any, *, max_nodes: int = 20000, max_depth: int = 40, skip_menus: bool = True) -> Iterator[Any]:
    """深度优先遍历，带节点数和深度上限。skip_menus 为真时整支跳过菜单栏（菜单占了树的大半）。"""
    stack = [(root, 0)]
    seen = 0
    while stack and seen < max_nodes:
        element, depth = stack.pop()
        seen += 1
        yield element
        if depth >= max_depth:
            continue
        for child in reversed(children(element)):
            if skip_menus and text_attr(child, "AXRole") in MENU_ROLES:
                continue
            stack.append((child, depth + 1))


def find_titled(root: Any, title: str, *, max_nodes: int = 20000) -> list[Any]:
    """标题或值精确等于 title 的全部元素。"""
    return [el for el in walk(root, max_nodes=max_nodes) if text_attr(el, "AXTitle") == title or text_attr(el, "AXValue") == title]


def set_value(element: Any, value: str) -> None:
    """往文本控件里写值。微信在后台时也生效，写完由调用方读回核对。"""
    _set_attribute(element, "AXValue", value)


def set_focused(element: Any, focused: bool = True) -> None:
    """把应用内的键盘焦点挪到这个元素上。不改变哪个应用在前台。"""
    _set_attribute(element, "AXFocused", focused)


def press(element: Any) -> None:
    """执行元素上的"按下"动作（菜单项、按钮）。"""
    import ApplicationServices as AS

    if "AXPress" not in (AS.AXUIElementCopyActionNames(element, None)[1] or []):
        raise Unsupported("这个元素不能按")
    err = AS.AXUIElementPerformAction(element, "AXPress")
    if err != 0:
        raise OperatorError(f"按下失败：无障碍接口返回 {err}", code="ax_error")


def _set_attribute(element: Any, name: str, value: Any) -> None:
    import ApplicationServices as AS

    if element is None:
        raise OperatorError("找不到要写的元素", code="element_missing")
    if not AS.AXUIElementIsAttributeSettable(element, name, None)[1]:
        raise Unsupported(f"这个元素不支持写 {name}")
    err = AS.AXUIElementSetAttributeValue(element, name, value)
    if err != 0:
        raise OperatorError(f"写 {name} 失败：无障碍接口返回 {err}", code="ax_error")


@dataclass(frozen=True)
class MenuItem:
    title: str
    enabled: bool
    shortcut: str
    has_submenu: bool


def app_element(pid: int) -> Any:
    """应用在无障碍树里的根元素。"""
    import ApplicationServices as AS

    return AS.AXUIElementCreateApplication(pid)


def menu_bar(pid: int) -> list[tuple[str, list[MenuItem]]]:
    """菜单栏：[(顶层菜单标题, [菜单项])]。标题为空的分隔线跳过。"""
    out: list[tuple[str, list[MenuItem]]] = []
    for bar in children(app_element(pid)):
        if text_attr(bar, "AXRole") != "AXMenuBar":
            continue
        for top in children(bar):
            if text_attr(top, "AXRole") != "AXMenuBarItem":
                continue
            items = [item for menu in children(top) for item in children(menu)]
            entries = []
            for item in items:
                title = text_attr(item, "AXTitle")
                has_submenu = any(text_attr(child, "AXRole") == "AXMenu" for child in children(item))
                if not title and not has_submenu:
                    continue
                enabled = attr(item, "AXEnabled")
                entries.append(MenuItem(title, bool(enabled) if enabled is not None else True,
                                        text_attr(item, "AXMenuItemCmdChar"), has_submenu))
            out.append((text_attr(top, "AXTitle"), entries))
    return out


def press_menu_item(pid: int, menu_title: str, item_title: str) -> None:
    """按菜单里的某一项。原生应用（AppKit）的菜单项在后台也能按。"""
    for top in children(app_element(pid)):
        if text_attr(top, "AXRole") != "AXMenuBar":
            continue
        for menu_item in children(top):
            if text_attr(menu_item, "AXTitle") != menu_title:
                continue
            for menu in children(menu_item):
                for item in children(menu):
                    if text_attr(item, "AXTitle") == item_title:
                        press(item)
                        return
    raise OperatorError(f"菜单里没有这一项：{menu_title} → {item_title}", code="menu_item_missing")
