"""壳的托盘只能有一个出处（两端共用；只读文件，不依赖平台）。

Tauri 对托盘图标是「来一个建一个、不去重」：tauri.conf.json 里声明了 app.trayIcon，
框架就先建一枚（没写 id 就是 "main"）；壳代码里 TrayIconBuilder::with_id("main") 再建
一枚。两枚并存 → 菜单栏/通知区出两个图标，配置那枚没有菜单也没有点击处理（Windows
上右键不出「退出」，而那是正牌退出入口）。2026-11-11 两端一起带进来，2026-12-12
Windows 移植复查抓到。配置文件是 JSON、写不了注释，所以「为什么不能写」记在壳代码
建托盘的地方（mac-app/src/main.rs），这里只守结果。
"""
from __future__ import annotations

import json
from pathlib import Path

MAC_APP = Path(__file__).resolve().parents[1] / "mac-app"


def _tray_declared_in_config() -> list[str]:
    """主配置 + 各平台的覆盖文件（tauri.<platform>.conf.json，和主配置是合并关系）。"""
    names = []
    for path in [MAC_APP / "tauri.conf.json", *sorted(MAC_APP.glob("tauri.*.conf.json"))]:
        conf = json.loads(path.read_text(encoding="utf-8"))
        if conf.get("app", {}).get("trayIcon") is not None:
            names.append(path.name)
    return names


def test_tray_comes_from_exactly_one_place():
    declared = _tray_declared_in_config()
    built_in_code = "TrayIconBuilder::" in (MAC_APP / "src" / "main.rs").read_text(encoding="utf-8")
    assert not (declared and built_in_code), (
        f"托盘有两处出处：配置文件 {declared} 声明了一枚，壳代码（mac-app/src/main.rs）又建了一枚"
        "——两端会各出两个图标，其中配置那枚点了没反应。删掉配置里的 app.trayIcon。"
    )
