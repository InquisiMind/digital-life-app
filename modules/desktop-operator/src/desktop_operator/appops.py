"""按名字、路径或 bundle id 找磁盘上的应用包。host 用它读微信的版本号。"""

from __future__ import annotations

import plistlib
import subprocess
from dataclasses import dataclass
from pathlib import Path

from desktop_operator.errors import HostUnavailable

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
