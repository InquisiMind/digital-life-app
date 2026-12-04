"""对任意应用都成立的操作：找到它、启动、退出、数它的无障碍树、读它的菜单、按它的菜单项。

这一层不知道微信。内核通不通用的分界就在这里：换一个应用，要写的只是 apps/ 下它的适配，这一层不动。
"""

from __future__ import annotations

import os
import plistlib
import subprocess
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from desktop_operator import axact
from desktop_operator.errors import HostUnavailable
from desktop_operator.front import normalize_windows, terminate

SEARCH_PATHS = (Path.home() / "Applications", Path("/Applications"), Path("/System/Applications"), Path("/System/Applications/Utilities"))


@dataclass(frozen=True)
class AppRef:
    """一个装在磁盘上的应用。"""

    path: Path
    bundle_id: str
    executable: str
    version: str = ""

    @property
    def name(self) -> str:
        return self.path.stem


@dataclass(frozen=True)
class Fingerprint:
    """一个应用的无障碍树好不好用：元素多不多、多少能按、多少带稳定的标识、窗口里有没有内容。"""

    pid: int
    name: str
    nodes: int = 0
    pressable: int = 0
    inputs: int = 0
    identified: int = 0
    menu_items: int = 0
    windows: list[dict] = field(default_factory=list)
    top_roles: dict[str, int] = field(default_factory=dict)
    seconds: float = 0.0
    note: str = ""

    def to_dict(self) -> dict:
        return {
            "pid": self.pid, "name": self.name, "nodes": self.nodes, "pressable": self.pressable,
            "inputs": self.inputs, "identified": self.identified, "menu_items": self.menu_items,
            "windows": [{k: w[k] for k in ("id", "title", "layer", "alpha", "bounds") if k in w} for w in self.windows],
            "top_roles": dict(self.top_roles), "seconds": round(self.seconds, 3), "note": self.note,
        }


def locate(target: str) -> AppRef:
    """按路径、名字或 bundle id 找应用包。"""
    candidates: list[Path] = []
    if "/" in target:
        candidates.append(Path(target).expanduser())
    else:
        want = target if target.endswith(".app") else f"{target}.app"
        candidates.extend(base / want for base in SEARCH_PATHS)
        if not any(c.exists() for c in candidates) and not target.startswith("."):
            # 不在常用目录里（用户自己装的）：让 Spotlight 按名字或 bundle id 找
            query = f"kMDItemCFBundleIdentifier == '{target}'" if "." in target else f"kMDItemFSName == '{want}'"
            out = subprocess.run(["mdfind", query], capture_output=True, text=True, timeout=15, check=False).stdout.splitlines()
            candidates.extend(Path(line.strip()) for line in out if line.strip().endswith(".app"))
    for candidate in candidates:
        if candidate.is_dir():
            return _read_bundle(candidate)
    raise HostUnavailable(f"找不到应用：{target}")


def _read_bundle(path: Path) -> AppRef:
    info = path / "Contents" / "Info.plist"
    try:
        plist = plistlib.loads(info.read_bytes())
    except (OSError, ValueError, plistlib.InvalidFileException) as exc:
        raise HostUnavailable(f"读不了 {path.name} 的 Info.plist：{exc}") from exc
    return AppRef(path=path, bundle_id=str(plist.get("CFBundleIdentifier") or ""), executable=str(plist.get("CFBundleExecutable") or path.stem),
                  version=str(plist.get("CFBundleShortVersionString") or ""))


def _process_table() -> list[tuple[int, str]]:
    """[(pid, 可执行文件)]。用 ps，不用 NSWorkspace（脚本里它是旧值）。"""
    out = subprocess.run(["ps", "-axo", "pid=,comm="], capture_output=True, text=True, timeout=10, check=False).stdout
    table = []
    for line in out.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and parts[0].isdigit():
            table.append((int(parts[0]), os.path.basename(parts[1])))
    return table


def running(ref: AppRef, table: Callable[[], list[tuple[int, str]]] | None = None) -> list[int]:
    """这个应用当前在跑的主进程。"""
    rows = (table or _process_table)()
    return [pid for pid, name in rows if name == ref.executable]


def launch(target: str, *, timeout_s: float = 25.0, sleep: Callable[[float], None] = time.sleep,
           clock: Callable[[], float] = time.monotonic, runner: Callable[..., None] | None = None) -> int:
    """启动应用（或把它调到前台），返回主进程 pid。已经在跑时直接返回现有的 pid。"""
    ref = locate(target)
    existing = running(ref)
    if existing:
        return existing[0]
    subprocess.run(["open", "-a", str(ref.path)], capture_output=True, timeout=30, check=False) if runner is None else runner(ref)
    start = clock()
    while clock() - start < timeout_s:
        pids = running(ref)
        if pids:
            return pids[0]
        sleep(0.25)
    raise HostUnavailable(f"{ref.name} 启动了，但 {timeout_s:g} 秒内没看到它的进程")


def quit(target: str, *, timeout_s: float = 6.0) -> list[int]:
    """请应用正常退出，不强杀。返回没能退掉的 pid。"""
    ref = locate(target)
    left = []
    for pid in running(ref):
        if not terminate(pid, timeout_s=timeout_s):
            left.append(pid)
    return left


def windows(pid: int, *, all_windows: bool = False) -> list[dict]:
    import Quartz

    option = Quartz.kCGWindowListOptionAll if all_windows else Quartz.kCGWindowListOptionOnScreenOnly
    rows = normalize_windows(Quartz.CGWindowListCopyWindowInfo(option, Quartz.kCGNullWindowID))
    return [row for row in rows if row["pid"] == pid]


def fingerprint(target: str | int, *, max_nodes: int = 20000, clock: Callable[[], float] = time.monotonic) -> Fingerprint:
    """数一个应用的无障碍树。target 是应用名、路径、bundle id，或者直接是 pid。"""
    pid = resolve_pid(target)
    ref = locate(str(target)) if not isinstance(target, int) else None
    name = ref.name if ref else str(pid)
    start = clock()
    counts = Counter()
    roles: Counter = Counter()
    for element in axact.walk(axact.app_element(pid), max_nodes=max_nodes, skip_menus=False):
        role = axact.text_attr(element, "AXRole")
        roles[role] += 1
        counts["pressable"] += "AXPress" in (_actions(element) or [])
        counts["inputs"] += role in axact.INPUT_ROLES
        counts["identified"] += bool(axact.text_attr(element, "AXIdentifier"))
        counts["menu_items"] += role == "AXMenuItem"
    fp = Fingerprint(pid=pid, name=name, nodes=sum(roles.values()), top_roles=dict(roles.most_common(8)),
                     windows=windows(pid, all_windows=True), seconds=clock() - start, **counts)
    return fp if fp.nodes else _replace_note(fp, "无障碍树是空的：没有窗口，或者这个应用不暴露")


def _replace_note(fp: Fingerprint, note: str) -> Fingerprint:
    from dataclasses import replace

    return replace(fp, note=note)


def menus(target: str | int) -> dict[str, list[axact.MenuItem]]:
    pid = resolve_pid(target)
    return {title: items for title, items in axact.menu_bar(pid)}


def press_menu(target: str | int, menu_title: str, item_title: str) -> None:
    """按应用菜单里的某一项。不需要前台。只对原生菜单管用；网页界面应用（如网易云音乐）的菜单也是原生的。"""
    axact.press_menu_item(resolve_pid(target), menu_title, item_title)


def resolve_pid(target: str | int) -> int:
    if isinstance(target, int):
        return target
    pids = running(locate(target))
    if not pids:
        raise HostUnavailable(f"{target} 没在运行")
    return pids[0]


def _actions(element) -> list[str]:
    import ApplicationServices as AS

    return list(AS.AXUIElementCopyActionNames(element, None)[1] or [])
