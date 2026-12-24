"""「前台窗口」的统一事实源——解析规则与按窗直拍，desktopctl 全家共用。

跟谁对齐（2026-12-24 zhp「这个能力应该是个通用能力」）：定位层画幅自动收窄
（actions._auto_window）与 ring front 连拍模式都从这里拿同一份判定，不各自
造第二套 Quartz/NSWorkspace「前台」。

规则一句话：前台 app 的在屏主窗（面积最大一扇）；前台无在屏窗=没有前台。
frontmost_pid / list_windows 都可注入——actions 用 executor 的窗口清单（测试
可替身），ring 用本模块默认的真 Quartz 实现。
"""


def frontmost_pid() -> int:
    """前台 app 的 pid；拿不到（权限/无前台/非 mac）回 0。"""
    try:
        from AppKit import NSWorkspace

        app = NSWorkspace.sharedWorkspace().frontmostApplication()
        return int(app.processIdentifier()) if app is not None else 0
    except Exception:
        return 0


def onscreen_windows() -> list[dict]:
    """在屏正常层窗口清单（逻辑点 bounds；Quartz 直读）。"""
    try:
        import Quartz

        lst = Quartz.CGWindowListCopyWindowInfo(
            Quartz.kCGWindowListOptionOnScreenOnly
            | Quartz.kCGWindowListExcludeDesktopElements,
            Quartz.kCGNullWindowID)
        out = []
        for w in lst or []:
            if int(w.get("kCGWindowLayer", 1)) != 0:
                continue
            b = w.get("kCGWindowBounds", {})
            out.append({
                "window_id": int(w.get("kCGWindowNumber", 0)),
                "pid": int(w.get("kCGWindowOwnerPID", 0)),
                "owner": str(w.get("kCGWindowOwnerName", "")),
                "title": str(w.get("kCGWindowName", "")),
                "bounds": {"x": int(b.get("X", 0)), "y": int(b.get("Y", 0)),
                           "width": int(b.get("Width", 0)),
                           "height": int(b.get("Height", 0))},
            })
        return out
    except Exception:
        return []


def front_window(*, frontmost_pid_fn=None, list_windows_fn=None) -> dict | None:
    """前台 app 的在屏主窗（面积最大一扇）。

    注入点：frontmost_pid_fn() -> int、list_windows_fn() -> [窗口清单]——
    actions 传 executor 的实现（替身测试不打真屏），缺省用本模块真实现。"""
    get_pid = frontmost_pid_fn or frontmost_pid
    pid = get_pid()
    if not pid:
        return None
    get_wins = list_windows_fn or onscreen_windows
    cands = [w for w in get_wins() if int(w.get("pid") or 0) == pid]
    if not cands:
        return None
    return max(cands, key=lambda w: (w.get("bounds") or {}).get("width", 0)
               * (w.get("bounds") or {}).get("height", 0))


def window_image(window_id: int):
    """按窗号直拍窗口内容，转 PIL RGB（物理像素；去阴影边）。

    采集配方与 executor._screenshot_window 同款（kCGWindowImageBoundsIgnore
    Framing）；拍不到（窗口已关/无权限）回 None——连拍进程按「这一拍失败」
    处理，不破循环。"""
    import Quartz
    from PIL import Image

    img_opt = int(getattr(Quartz, "kCGWindowImageBoundsIgnoreFraming", 1))
    cg = Quartz.CGWindowListCreateImage(
        Quartz.CGRectNull,
        Quartz.kCGWindowListOptionIncludingWindow,
        int(window_id),
        img_opt,
    )
    if cg is None:
        return None
    w = int(Quartz.CGImageGetWidth(cg))
    h = int(Quartz.CGImageGetHeight(cg))
    if not w or not h:
        return None
    raw = Quartz.CGDataProviderCopyData(Quartz.CGImageGetDataProvider(cg))
    # 行距必须带：CG 行尾有对齐填充，按 0（紧排）解会整幅拉斜（2026-12-24 实拍斜切花屏）
    bpr = int(Quartz.CGImageGetBytesPerRow(cg))
    img = Image.frombytes("RGBA", (w, h), bytes(raw), "raw", "BGRA", bpr, 1)
    return img.convert("RGB")
