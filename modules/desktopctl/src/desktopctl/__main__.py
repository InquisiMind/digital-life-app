"""desktopctl 命令行：serve/mcp（MCP 服务）、smoke 冒烟（不点真鼠标）、真动作。"""
from __future__ import annotations

import argparse
import json
import sys


def _mask(key: str) -> str:
    return (key[:6] + "***" + key[-4:]) if len(key) > 12 else ("***" if key else "（空）")


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("serve", "mcp"):
        from .mcp_server import main as serve_main

        return serve_main()

    parser = argparse.ArgumentParser(prog="desktopctl")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    p_shot = sub.add_parser("screenshot")
    p_shot.add_argument("--window", type=int, default=None)
    p_shot.add_argument("--monitor", type=int, default=1)
    p_loc = sub.add_parser("locate")
    p_loc.add_argument("--target", required=True)
    p_loc.add_argument("--window", type=int, default=None)
    p_click = sub.add_parser("click")
    p_click.add_argument("--target", required=True)
    p_click.add_argument("--button", default="left")
    p_click.add_argument("--count", type=int, default=1)
    p_click.add_argument("--window", type=int, default=None)
    p_click.add_argument("--hold-ms", type=int, default=0, help="长按毫秒")
    p_click.add_argument("--dry", action="store_true", help="只定位不点击")
    p_type = sub.add_parser("type")
    p_type.add_argument("--text", required=True)
    p_type.add_argument("--target", default=None)
    p_type.add_argument("--window", type=int, default=None)
    p_key = sub.add_parser("key")
    p_key.add_argument("--key", required=True)
    p_drag = sub.add_parser("drag")
    p_drag.add_argument("--source", required=True)
    p_drag.add_argument("--destination", required=True)
    p_drag.add_argument("--window", type=int, default=None)
    p_drag.add_argument("--source-window", type=int, default=None)
    p_drag.add_argument("--destination-window", type=int, default=None)
    p_scroll = sub.add_parser("scroll")
    p_scroll.add_argument("--target", default=None)
    p_scroll.add_argument("--direction", default="down")
    p_scroll.add_argument("--amount", type=int, default=3)
    p_scroll.add_argument("--window", type=int, default=None)
    sub.add_parser("windows")
    p_act = sub.add_parser("activate")
    p_act.add_argument("--window", type=int, required=True)
    p_axt = sub.add_parser("ax-tree")
    p_axt.add_argument("--window", type=int, required=True)
    p_axt.add_argument("--depth", type=int, default=4)
    p_axc = sub.add_parser("ax-click")
    p_axc.add_argument("--target", required=True)
    p_axc.add_argument("--window", type=int, required=True)
    p_axc.add_argument("--exact", action="store_true")
    p_axr = sub.add_parser("ax-read")
    p_axr.add_argument("--target", required=True)
    p_axr.add_argument("--window", type=int, required=True)
    p_axr.add_argument("--exact", action="store_true")
    p_close = sub.add_parser("close-window")
    p_close.add_argument("--window", type=int, required=True)

    args = parser.parse_args(argv)
    from .actions import Desktopctl
    from .config import Config

    ctl = Desktopctl(Config.load())
    if args.cmd == "status":
        cfg = ctl.cfg
        info = {
            "grounding": {"model": cfg.grounding.model, "base_url": cfg.grounding.base_url,
                          "domain": ctl.domain, "api_key": _mask(cfg.grounding.api_key)},
            "revalidate": cfg.revalidate,
            "state_home": str(__import__("desktopctl.config", fromlist=["state_home"]).state_home()),
        }
        try:
            from .executor import accessibility_trusted, screen_recording_trusted

            info["tcc"] = {"accessibility": accessibility_trusted(),
                           "screen_recording": screen_recording_trusted()}
        except Exception as exc:
            info["tcc"] = f"probe failed: {exc}"
        print(json.dumps(info, ensure_ascii=False, indent=1))
        return 0
    if args.cmd == "screenshot":
        print(json.dumps(ctl.screenshot({"window_id": args.window, "monitor": args.monitor}),
                         ensure_ascii=False))
        return 0
    if args.cmd == "locate":
        loc = ctl._locate_fresh(args.target, window_id=args.window)
        print(json.dumps(loc, ensure_ascii=False, default=str))
        return 0
    if args.cmd == "click":
        if args.dry:
            loc = ctl._locate_fresh(args.target, window_id=args.window)
            print(json.dumps(loc, ensure_ascii=False, default=str))
            return 0
        print(json.dumps(ctl.click({"target": args.target, "button": args.button,
                                    "click_count": args.count,
                                    "window_id": args.window,
                                    "hold_ms": args.hold_ms}), ensure_ascii=False))
        return 0
    if args.cmd == "type":
        print(json.dumps(ctl.type_text({"text": args.text, "target": args.target,
                                        "window_id": args.window}), ensure_ascii=False))
        return 0
    if args.cmd == "key":
        print(json.dumps(ctl.press_key({"key": args.key}), ensure_ascii=False))
        return 0
    if args.cmd == "drag":
        print(json.dumps(ctl.drag({"source": args.source,
                                   "destination": args.destination,
                                   "window_id": args.window,
                                   "source_window": args.source_window,
                                   "destination_window": args.destination_window}),
                         ensure_ascii=False))
        return 0
    if args.cmd == "scroll":
        print(json.dumps(ctl.scroll({"target": args.target, "direction": args.direction,
                                     "amount": args.amount,
                                     "window_id": args.window}), ensure_ascii=False))
        return 0
    if args.cmd == "windows":
        print(json.dumps(ctl.list_windows({}), ensure_ascii=False))
        return 0
    if args.cmd == "activate":
        print(json.dumps(ctl.activate_window({"window_id": args.window}), ensure_ascii=False))
        return 0
    if args.cmd == "ax-tree":
        print(json.dumps(ctl.ax_tree({"window_id": args.window, "depth": args.depth}),
                         ensure_ascii=False, default=str))
        return 0
    if args.cmd == "ax-click":
        print(json.dumps(ctl.ax_click({"target": args.target, "window_id": args.window,
                                       "exact": args.exact}), ensure_ascii=False, default=str))
        return 0
    if args.cmd == "ax-read":
        print(json.dumps(ctl.ax_read({"target": args.target, "window_id": args.window,
                                      "exact": args.exact}), ensure_ascii=False, default=str))
        return 0
    if args.cmd == "close-window":
        print(json.dumps(ctl.close_window({"window_id": args.window}),
                         ensure_ascii=False, default=str))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
