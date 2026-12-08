"""无障碍树的只读访问：按选择器找元素、读值、读框、读焦点。

本模块没有任何写操作：不写属性、不执行动作、不发按键。需要"辅助功能"权限。
"""

from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass
from typing import Any, Iterator

from wechat_perception.errors import AXError
from wechat_perception.types import Box

logger = logging.getLogger(__name__)

SKIPPED_ROLES = frozenset({"AXMenuBar", "AXMenu"})
"""菜单占了树的大半节点，感知用不到，遍历时整支跳过。"""


@dataclass(frozen=True)
class Selector:
    """定位界面元素的方式：首选标识符，回退用标题（可加角色）。给出的条件必须全部满足。"""

    name: str
    identifier: str | None = None
    title: str | None = None
    role: str | None = None


@dataclass(frozen=True)
class ElementInfo:
    """遍历时顺手读到的元素信息，省得之后逐个再读。"""

    element: Any
    identifier: str | None
    title: str | None
    role: str | None


def _satisfies(info: ElementInfo, selector: Selector) -> bool:
    if selector.identifier is not None and info.identifier != selector.identifier:
        return False
    if selector.title is not None and info.title != selector.title:
        return False
    if selector.role is not None and info.role != selector.role:
        return False
    return True


class AXIndex:
    """一次遍历建成的索引。同一次观测里所有选择器都从它取，不必反复遍历。"""

    def __init__(self, entries: list[ElementInfo]) -> None:
        self._entries = entries
        self._by_id: dict[str, list[ElementInfo]] = {}
        self._by_title: dict[str, list[ElementInfo]] = {}
        for info in entries:
            if info.identifier:
                self._by_id.setdefault(info.identifier, []).append(info)
            if info.title:
                self._by_title.setdefault(info.title, []).append(info)

    @property
    def nodes(self) -> int:
        return len(self._entries)

    def infos(self, selector: Selector) -> list[ElementInfo]:
        """满足选择器的全部元素信息，按遍历顺序。"""
        if selector.identifier is not None:
            pool = self._by_id.get(selector.identifier, ())
        elif selector.title is not None:
            pool = self._by_title.get(selector.title, ())
        else:
            pool = self._entries
        return [info for info in pool if _satisfies(info, selector)]

    def get(self, selector: Selector) -> Any | None:
        found = self.infos(selector)
        return found[0].element if found else None

    def all(self, selector: Selector) -> list[Any]:
        return [info.element for info in self.infos(selector)]

    def by_identifier(self, identifier: str) -> list[Any]:
        return [info.element for info in self._by_id.get(identifier, ())]

    def by_title(self, title: str) -> list[Any]:
        return [info.element for info in self._by_title.get(title, ())]


class AXProvider:
    """某个进程的无障碍树访问器。"""

    def __init__(self, pid: int, *, max_nodes: int = 2000, max_depth: int = 40) -> None:
        import ApplicationServices as AS

        if not AS.AXIsProcessTrusted():
            raise AXError("没有辅助功能权限：在“系统设置 → 隐私与安全性 → 辅助功能”里允许运行本模块的程序")
        self.pid = pid
        self._max_nodes = max_nodes
        self._max_depth = max_depth
        self._app = AS.AXUIElementCreateApplication(pid)
        self.reads = 0

    def wake(self) -> None:
        """告诉应用「有辅助客户端在场」，请它把无障碍树建起来（AXEnhancedUserInterface）。

        这是 assistive 客户端的标准约定。有些应用（自绘界面的微信是典型）只有在这个标志
        打开时才构建界面树；树塌了先设一次它（对 Chromium/Electron 系有效，可能有几秒延迟）。
        微信 4.2.0 不认这个标志：救不活就是它那一侧的问题，2026-12-07 实测重启、重登、重启电脑都无效。
        """
        import ApplicationServices as AS
        import CoreFoundation as CF

        AS.AXUIElementSetAttributeValue(self._app, "AXEnhancedUserInterface", CF.kCFBooleanTrue)

    # ---- 单个元素 -----------------------------------------------------------------------

    def attribute(self, element: Any, name: str) -> Any:
        import ApplicationServices as AS

        self.reads += 1
        err, value = AS.AXUIElementCopyAttributeValue(element, name, None)
        if err != 0 or value is None:
            return None
        return value

    def _text_attribute(self, element: Any, name: str) -> str | None:
        value = self.attribute(element, name)
        return str(value) if isinstance(value, str) and value != "" else None

    def role(self, element: Any) -> str | None:
        return self._text_attribute(element, "AXRole")

    def identifier(self, element: Any) -> str | None:
        return self._text_attribute(element, "AXIdentifier")

    def title(self, element: Any) -> str | None:
        return self._text_attribute(element, "AXTitle")

    def value(self, element: Any) -> str | None:
        """元素的值。只有值本身是字符串时才返回。"""
        return self._text_attribute(element, "AXValue")

    def is_enabled(self, element: Any) -> bool | None:
        value = self.attribute(element, "AXEnabled")
        return bool(value) if isinstance(value, bool) else None

    def children(self, element: Any) -> list[Any]:
        value = self.attribute(element, "AXChildren")
        return list(value) if value is not None else []

    def frame(self, element: Any) -> Box | None:
        """元素的全局框 (left, top, right, bottom)，逻辑点。宽高为零或读不到时返回 None。"""
        import ApplicationServices as AS

        position = self._geometry(element, "AXPosition", AS.kAXValueCGPointType)
        size = self._geometry(element, "AXSize", AS.kAXValueCGSizeType)
        if position is None or size is None or size[0] <= 0 or size[1] <= 0:
            return None
        return (position[0], position[1], position[0] + size[0], position[1] + size[1])

    def _geometry(self, element: Any, name: str, value_type: int) -> tuple[float, float] | None:
        import ApplicationServices as AS

        raw = self.attribute(element, name)
        if raw is None:
            return None
        ok, out = AS.AXValueGetValue(raw, value_type, None)
        if not ok or out is None:
            return None
        if hasattr(out, "x"):
            return (float(out.x), float(out.y))
        if hasattr(out, "width"):
            return (float(out.width), float(out.height))
        try:
            return (float(out[0]), float(out[1]))
        except (TypeError, ValueError, IndexError):
            return None

    def focused_element(self) -> Any | None:
        """当前拥有键盘焦点的元素。"""
        return self.attribute(self._app, "AXFocusedUIElement")

    def is_focused(self, element: Any) -> bool | None:
        value = self.attribute(element, "AXFocused")
        return bool(value) if isinstance(value, bool) else None

    @staticmethod
    def same(a: Any, b: Any) -> bool | None:
        """两个无障碍元素引用是否指向同一个界面元素。任一方为空时无法判断，返回 None。"""
        if a is None or b is None:
            return None
        import Quartz

        try:
            return bool(Quartz.CFEqual(a, b))
        except Exception:  # noqa: BLE001 - 不同类型比较时按不相等处理
            return a == b

    # ---- 整棵树 -------------------------------------------------------------------------

    def walk(self, root: Any | None = None) -> Iterator[Any]:
        """广度优先遍历，跳过菜单。节点数与深度有上限，防止异常的树把调用拖死。"""
        queue: deque[tuple[Any, int]] = deque([(root if root is not None else self._app, 0)])
        budget = self._max_nodes
        while queue and budget > 0:
            element, depth = queue.popleft()
            budget -= 1
            yield element
            if depth >= self._max_depth:
                continue
            for child in self.children(element):
                if self.role(child) in SKIPPED_ROLES:
                    continue
                queue.append((child, depth + 1))

    def index(self, root: Any | None = None) -> AXIndex:
        """遍历一次，记下每个元素的标识符、标题、角色。之后所有选择器都查这张表。"""
        entries: list[ElementInfo] = []
        for element in self.walk(root):
            entries.append(
                ElementInfo(element, self.identifier(element), self.title(element), self.role(element))
            )
        return AXIndex(entries)

    def find(self, selector: Selector, root: Any | None = None) -> Any | None:
        """不建索引、边遍历边匹配，找到一个就停。"""
        for element in self.walk(root):
            if self.matches(element, selector):
                return element
        return None

    def find_all(self, selector: Selector, root: Any | None = None) -> list[Any]:
        return [element for element in self.walk(root) if self.matches(element, selector)]

    def matches(self, element: Any, selector: Selector) -> bool:
        return _satisfies(
            ElementInfo(element, self.identifier(element), self.title(element), self.role(element)), selector
        )


class NullAXProvider(AXProvider):
    """没有辅助功能权限时顶位：一切读都空，感知层自然掉 CV 档。

    CV 档读会话、读消息、发消息都不需要界面树；树本来就在的时候这个类不会被用到。
    """

    def __init__(self, pid: int, *, max_nodes: int = 2000, max_depth: int = 40) -> None:
        self.pid = pid
        self._max_nodes = max_nodes
        self._max_depth = max_depth
        self.reads = 0

    def wake(self) -> None:
        pass

    def attribute(self, element: Any, name: str) -> Any:
        return None

    def identifier(self, element: Any) -> str | None:
        return None

    def title(self, element: Any) -> str | None:
        return None

    def value(self, element: Any) -> str | None:
        return None

    def children(self, element: Any) -> list[Any]:
        return []

    def frame(self, element: Any) -> Box | None:
        return None

    def focused_element(self) -> Any | None:
        return None

    def index(self, root: Any | None = None) -> AXIndex:
        return AXIndex([])
