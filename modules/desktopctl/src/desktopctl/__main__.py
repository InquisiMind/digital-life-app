"""desktopctl 命令行：serve/mcp（MCP 服务）、smoke 冒烟（不点真鼠标）、真动作。"""
from __future__ import annotations

import argparse
import json
import sys


def _ax_text(res, max_lines=45, per_role=3, grep=None):
    """紧凑文本渲染（digest 骨架）：<缩进><role> "<text>" @<path> (n子)

    12-28 浩普：树不是一下子到底——默认只给"能看懂的骨架"：
      · 同一父节点下同名角色兄弟最多 3 个，其余折叠成一行「…同类还有 N 个」
      · 全部行数封顶（max_lines），超了给下钻/搜索的提示
      · --grep 只留命中名（+ 它的祖先链）
    想看某一支：--path 0.0.3 ｜ 找东西：locate 按名字搜 ｜ 全文：ax-read --target
    """
    head = []
    if res.get("trunc"):
        head.append("…预算截断（truncated）：缩小 depth / 用 --path 下钻 / 或 --full")
    out = []            # [(depth, text)] 先攒再用 grep/封顶裁
    skipped = []        # [(depth, role, n)]

    def walk(n, d, parent_name=None):
        if not isinstance(n, dict):
            return
        role = n.get("r") or "?"
        t = n.get("t")
        p = n.get("p")
        kids = [k for k in (n.get("k") or []) if isinstance(k, dict)]
        # 按角色数兄弟（只看"有名字的"，空壳不算）
        cnt = {}
        for k in kids:
            if (k.get("t") or "").strip():
                cnt[k.get("r") or "?"] = cnt.get(k.get("r") or "?", 0) + 1
        seen = {}
        s = " " * d + role
        if t is not None and str(t).strip() != "":
            s += ' "' + str(t).replace("\n", " ⏎ ") + '"'
        s += "  @" + str(p)
        if n.get("c"):
            s += f" ({n['c']})"
        if n.get("cut"):
            s += " ⟨cut⟩"
        dup = (t is not None and str(t).strip() != "" and parent_name is not None
               and str(t).strip() == parent_name and n is not res.get("tree"))
        if dup:
            nd = d          # 子节点名字和父节点一模一样 = 同一句话读了两遍，不占行
        elif (t is not None and str(t).strip() != "") or not kids or n is res.get("tree"):
            out.append((d, s))
            nd = d + 1
        else:
            nd = d          # 无名空壳不占行：只当"通道"，把子节点提上来
        for k in kids:
            r2 = k.get("r") or "?"
            if (k.get("t") or "").strip():
                seen[r2] = seen.get(r2, 0) + 1
                if cnt.get(r2, 0) > per_role and seen[r2] > per_role:
                    continue
            walk(k, nd, (str(t).strip() if t is not None and str(t).strip() != "" else parent_name))
        for r2, tot in cnt.items():
            if tot > per_role:
                skipped.append((d + 1, r2, tot - per_role))

    walk(res.get("tree") or {}, 0)

    if grep:
        g = str(grep)
        keep = set()
        for idx, (d, s) in enumerate(out):
            if g in s:
                keep.add(idx)
                # 祖先链（按缩进深度回溯）
                want = d - 1
                for back in range(idx - 1, -1, -1):
                    if out[back][0] == want:
                        keep.add(back)
                        want -= 1
                        if want < 0:
                            break
        out = [x for i, x in enumerate(out) if i in keep]

    lines = head + [s for _, s in out]
    if len(lines) > max_lines + len(head):
        rest = len(lines) - max_lines - len(head)
        lines = lines[:max_lines + len(head)]
        lines.append(f"…还有 {rest} 行没显示（--grep 词 定点找 / --path 0.0.3 下钻 / --max-lines 200 全看）")
    for d, r2, n in skipped[:12]:
        lines.append(" " * d + f"…{r2} 同类还有 {n} 个")
    lines.append(f"-- {res.get('title') or ''} · folded={res.get('folded', 0)} · {len(out)} 行"
                 + (f" · grep={grep}" if grep else ""))
    return "\n".join(lines)


def _mask(key: str) -> str:
    return (key[:6] + "***" + key[-4:]) if len(key) > 12 else ("***" if key else "（空）")


def _reflow_frame(info: dict, source: str = "cli:desktopctl:screenshot") -> None:
    """CLI 截图自报 screen_frame（MCP 桥层图片回流的 CLI 等价物）。

    zhp 2026-12-23 定向：desktopctl 转 CLI 后送图不改道——帧照旧经 screen_frame
    事件进下一轮上下文（POST master 内部口子 /internal/events/emit，master 进程
    内 emit_event，防抖/叫醒走队列既有逻辑）。worker 环境带实例 ID；人工/探针
    跑（无 ID）只截图不上报。上报失败不破截图本身——图已落盘，路径在结果里。

    payload 必须带 attachments=[{path,name,kind:"image"}]——vision_inline 只认
    这个字段装图 parts（2026-12-23 发错群事故复盘：首版漏了它，CLI 帧全程只注
    文字不注图，实例整场验收盲操作）。
    source 随调用区分（screenshot / click 落点回证），下游按来源注账。"""
    import os as _os

    iid = (_os.getenv("L4_INSTANCE_ID") or _os.getenv("DIGITAL_LIFE_INSTANCE_ID")
           or "").strip()
    img = str(info.get("image_path") or "")
    if not iid or not img:
        return
    import json as _json
    import urllib.request as _u

    port = _os.getenv("API_SERVER_PORT") or "8765"
    body = _json.dumps({
        "instance": iid, "kind": "screen_frame",
        "payload": {"source": source, "summary": "",
                    "media_path": img,
                    "attachments": [{"path": img, "name": _os.path.basename(img),
                                     "kind": "image"}]},
    }).encode("utf-8")
    req = _u.Request(f"http://127.0.0.1:{port}/internal/events/emit", data=body,
                     headers={"Content-Type": "application/json"})
    try:
        with _u.urlopen(req, timeout=3) as resp:
            _json.loads(resp.read() or b"{}")
    except Exception:
        pass


def _follow_flag_path(instance: str | None = None) -> "object":
    """视觉跟随旗标文件：{引擎根}/apps/{iid}/config/visual_follow。"""
    import os as _os
    from pathlib import Path as _Path

    iid = (instance or _os.getenv("L4_INSTANCE_ID")
           or _os.getenv("DIGITAL_LIFE_INSTANCE_ID") or "").strip()
    if not iid:
        raise SystemExit("follow 需要实例 ID（--instance 或 worker 环境）")
    root = (_os.getenv("DIGITAL_LIFE_ROOT") or _os.getenv("L4_HOME")
            or _os.getcwd())
    return _Path(root) / "apps" / iid / "config" / "visual_follow"


def build_parser() -> argparse.ArgumentParser:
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
    p_click.add_argument("--target", default=None)
    p_click.add_argument("--button", default="left")
    p_click.add_argument("--count", type=int, default=1)
    p_click.add_argument("--window", type=int, default=None)
    p_click.add_argument("--hold-ms", type=int, default=None,
                         help="长按毫秒（不填=单击；长按语义由 hold-ms 给值触发，默认值见 executor.DEFAULT_HOLD_MS）")
    p_click.add_argument("--dry", action="store_true", help="只定位不点击")
    p_click.add_argument("--x", type=float, default=None,
                         help="屏幕逻辑点坐标（与 --y 同用，配 --shot 换算）：跳过定位，直接点")
    p_click.add_argument("--y", type=float, default=None)
    p_click.add_argument("--shot", default=None,
                         help="--x/--y 取自这张截图时给图片绝对路径，自动换算物理像素→逻辑点")
    p_type = sub.add_parser("type")
    p_type.add_argument("--text", required=True)
    p_type.add_argument("--target", default=None)
    p_type.add_argument("--window", type=int, default=None)
    p_key = sub.add_parser("key")
    p_key.add_argument("--key", required=True)
    p_mdown = sub.add_parser("mouse-down", aliases=["mouse_down", "mdown"],
                            help="按下鼠标不抬（拖拽/长按第一步；不给坐标=在光标当前位置按下）")
    p_mdown.add_argument("--button", default="left")
    p_mdown.add_argument("--x", type=float, default=None)
    p_mdown.add_argument("--y", type=float, default=None)
    p_mdown.add_argument("--shot", default=None)
    p_mup = sub.add_parser("mouse-up", aliases=["mouse_up", "mup"],
                          help="抬起鼠标（拖拽/长按收尾；不给坐标=在光标当前位置抬起）")
    p_mup.add_argument("--button", default="left")
    p_mup.add_argument("--x", type=float, default=None)
    p_mup.add_argument("--y", type=float, default=None)
    p_mup.add_argument("--shot", default=None)
    p_drag = sub.add_parser("drag")
    p_drag.add_argument("--source", default=None)
    p_drag.add_argument("--destination", default=None)
    p_drag.add_argument("--src-x", type=float, default=None)
    p_drag.add_argument("--src-y", type=float, default=None)
    p_drag.add_argument("--dst-x", type=float, default=None)
    p_drag.add_argument("--dst-y", type=float, default=None)
    p_drag.add_argument("--shot", default=None)
    p_drag.add_argument("--window", type=int, default=None)
    p_drag.add_argument("--source-window", type=int, default=None)
    p_drag.add_argument("--destination-window", type=int, default=None)
    p_scroll = sub.add_parser("scroll")
    p_scroll.add_argument("--target", default=None)
    p_scroll.add_argument("--direction", default="down")
    p_scroll.add_argument("--amount", type=int, default=3)
    p_scroll.add_argument("--window", type=int, default=None)
    sub.add_parser("windows", aliases=["list_windows"])   # 实例会猜 MCP 式名字（实战实锤）
    sub.add_parser("front", help="前台应用主窗号（跟随 front 源取景用，只读）")
    p_act = sub.add_parser("activate", aliases=["activate_window"])
    p_act.add_argument("--window", type=int, required=True)
    p_axt = sub.add_parser("ax-tree", aliases=["ax_tree"])
    p_axt.add_argument("--window", type=int, required=True)
    p_axt.add_argument("--depth", type=int, default=32)   # 12-28: 4→14→32；ZCode/ChatGPT 实测深到 31 层，靠节点/字数预算截断，不再用深度硬砍
    p_axt.add_argument("--path", default=None, help="从这一支开始展开（逐层下钻，如 0.0.3.2）")
    p_axt.add_argument("--full", action="store_true", help="全量树（默认骨架：折叠空壳+文本截 240 字）")
    p_axt.add_argument("--text", action="store_true", help="紧凑文本渲染：一行一节点 role \"text\" @path（给人/AI 读，比 JSON 小 3 倍）")
    p_axt.add_argument("--grep", default=None, help="只留名字/角色命中该词的节点 + 它的祖先链（定点找东西，省上下文）")
    p_axt.add_argument("--max-lines", type=int, default=45, help="文本渲染行数封顶（默认 45）")
    p_axc = sub.add_parser("ax-click", aliases=["ax_click"])
    p_axc.add_argument("--target", required=True)
    p_axc.add_argument("--window", type=int, required=True)
    p_axc.add_argument("--exact", action="store_true")
    p_axr = sub.add_parser("ax-read", aliases=["ax_read"])
    p_axr.add_argument("--target", required=True)
    p_axr.add_argument("--window", type=int, required=True)
    p_axr.add_argument("--exact", action="store_true")
    p_close = sub.add_parser("close-window", aliases=["close_window"])
    p_close.add_argument("--window", type=int, required=True)
    p_send = sub.add_parser("send")
    p_send.add_argument("--text", default=None)
    p_send.add_argument("--file", default=None)
    p_send.add_argument("--target", default=None, help="输入框的描述（聚焦用）")
    p_send.add_argument("--window", type=int, default=None)
    p_send.add_argument("--enter", action="store_true", help="粘完按 Return 发送")
    p_rt = sub.add_parser("read-title")
    p_rt.add_argument("--window", type=int, default=None)
    p_rt.add_argument("--expect", default=None, help="期望的会话名（给了就顺便对账）")
    p_rt.add_argument("--region", default=None)
    p_follow = sub.add_parser("follow")
    g = p_follow.add_mutually_exclusive_group(required=True)
    g.add_argument("--on", action="store_true", help="开视觉跟随（截图帧会叫醒我）")
    g.add_argument("--off", action="store_true", help="关视觉跟随（截图只落账不叫醒）")
    p_follow.add_argument("--instance", default=None)
    # 滚动采集（2026-12-24 zhp「视觉跟随…视频帧…当它启动的时候就滚动」）：引擎
    # 开视觉跟随时 ensure，每轮取帧 latest，关跟随 stop。查询类命令不碰
    # Quartz/mss/PIL——它们在每轮请求的路上，要轻。
    p_ring = sub.add_parser("ring", help="滚动采集：视觉跟随「带最近几帧」的取帧源")
    r_sub = p_ring.add_subparsers(dest="ring_cmd", required=True)
    r_sub.add_parser("status")
    p_latest = r_sub.add_parser("latest")
    p_latest.add_argument("--n", type=int, default=4, help="要最近几帧（旧→新）")
    for _name, _help in (("ensure", "不在拍就把它叫起来（立刻返回，不等第一帧）"),
                         ("run", "采集进程本体（ensure 拉起来的就是它）")):
        _p = r_sub.add_parser(_name, help=_help)
        _p.add_argument("--fps", type=float, default=1.0)
        _p.add_argument("--width", type=int, default=1024)
        _p.add_argument("--quality", type=int, default=55)
        _p.add_argument("--keep", type=int, default=8)
        _p.add_argument("--idle-s", type=float, default=1800.0)
        _p.add_argument("--monitor", type=int, default=1)
        _p.add_argument("--source", choices=["desktop", "front"], default="desktop",
                        help="拍什么：desktop=主屏整幅，front=前台应用主窗口")
    r_sub.add_parser("stop")

    # 常驻代理（2026-12-25 zhp「进入到常驻状态，等他长时间没操作的话，进入到
    # 冷却状态」）：重件装一次、操作变 socket 消息；空闲自退=冷却，下发操作
    # 由客户端 ensure 重新拉起。它自管理（run/ensure/stop/status），永不走代理。
    p_daemon = sub.add_parser("daemon", help="常驻代理：热着常驻、闲了冷却")
    d_sub = p_daemon.add_subparsers(dest="daemon_cmd", required=True)
    d_sub.add_parser("status")
    d_run = d_sub.add_parser("run", help="daemon 本体（ensure 拉起的就是它）")
    from .serve import DEFAULT_IDLE_S as _IDLE
    d_run.add_argument("--idle-s", type=float, default=_IDLE)
    d_sub.add_parser("ensure")
    d_sub.add_parser("stop")

    return parser


_ALIASES = {"list_windows": "windows", "activate_window": "activate",
            "close_window": "close-window", "ax_tree": "ax-tree",
            "ax_click": "ax-click", "ax_read": "ax-read"}


def _via_daemon(serve_mod, argv: list[str]) -> int | None:
    """热路：发给常驻代理跑。返回 None=没发出去（调用方直跑本发）。

    已发出去（对方可能已执行）之后绝不回退直跑——直跑=二次点击风险；
    超时按 daemon_timeout 报错收场。家族不符=代理拒收、本发没执行过：
    收掉别家代理、按本进程家族重拉，同一发重投是安全的（2026-12-25 改：
    原先直跑浪费一发，重拉重投让家族切换一发达成）。"""
    res = serve_mod.request(argv)
    if res is None:
        started = serve_mod.ensure()
        if not started.get("ok"):
            return None
        res = serve_mod.request(argv)
        if res is None:
            return None
    if int(res.get("exit") or 0) == 5 or res.get("err") == "family_mismatch":
        serve_mod.stop()
        started = serve_mod.ensure()
        if started.get("ok"):
            res = serve_mod.request(argv)
            if res is not None and not (int(res.get("exit") or 0) == 5
                                        or res.get("err") == "family_mismatch"):
                sys.stdout.write(res.get("out") or "")
                sys.stderr.write(res.get("err") or "")
                return int(res.get("exit") or 0)
        return None   # 重拉也没发成（不该发生）→ 直跑保底
    sys.stdout.write(res.get("out") or "")
    sys.stderr.write(res.get("err") or "")
    return int(res.get("exit") or 0)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("serve", "mcp"):
        from .mcp_server import main as serve_main

        return serve_main()

    parser = build_parser()
    args = parser.parse_args(argv)
    # 别名归一：argparse 的 aliases 打进来时 args.cmd 停在别名原样，分发按正名比对
    args.cmd = _ALIASES.get(args.cmd, args.cmd)
    if args.cmd in ("daemon", "ring"):
        return _dispatch(args)          # 自管理命令：永不走代理
    from . import serve as serve_mod
    if serve_mod.serve_enabled():
        via = _via_daemon(serve_mod, argv)
        if via is not None:
            return via
    return _dispatch(args)


def run_command(argv: list[str]) -> tuple[int, str, str]:
    """同一段派发的可捕获形态（daemon 用；CLI 直跑不经过它）。"""
    import contextlib
    import io

    parser = build_parser()
    out_buf, err_buf = io.StringIO(), io.StringIO()
    code = 0
    try:
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            args = parser.parse_args(list(argv))
            args.cmd = _ALIASES.get(args.cmd, args.cmd)
            code = _dispatch(args) or 0
    except SystemExit as exc:            # argparse 报错/help 的退出
        code = int(exc.code) if isinstance(exc.code, int) else (1 if exc.code else 0)
        if isinstance(exc.code, str):
            err_buf.write(str(exc.code) + "\n")
    return code, out_buf.getvalue(), err_buf.getvalue()


def _dispatch(args) -> int:
    if args.cmd == "daemon":
        from . import serve as serve_mod

        if args.daemon_cmd == "run":
            return serve_mod.run(idle_s=args.idle_s)
        if args.daemon_cmd == "status":
            out = serve_mod.status()
        elif args.daemon_cmd == "ensure":
            out = serve_mod.ensure()
        else:
            out = serve_mod.stop()
        print(json.dumps(out, ensure_ascii=False))
        return 0 if out.get("ok", True) else 3
    if args.cmd == "ring":
        from . import ring as ring_mod

        params = ring_mod.RingParams.make(
            fps=getattr(args, "fps", None), width=getattr(args, "width", None),
            quality=getattr(args, "quality", None), keep=getattr(args, "keep", None),
            idle_s=getattr(args, "idle_s", None), monitor=getattr(args, "monitor", None),
            source=getattr(args, "source", None))
        if args.ring_cmd == "status":
            out = ring_mod.status()
        elif args.ring_cmd == "latest":
            out = ring_mod.latest(args.n)
        elif args.ring_cmd == "ensure":
            out = ring_mod.ensure(params)
        elif args.ring_cmd == "stop":
            out = ring_mod.stop()
        else:
            return ring_mod.run(params)
        print(json.dumps(out, ensure_ascii=False))
        return 0 if out.get("ok", True) else 3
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
        info = ctl.screenshot({"window_id": args.window, "monitor": args.monitor})
        _reflow_frame(info)   # CLI 送图：帧照旧经 screen_frame 进下一轮上下文
        print(json.dumps(info, ensure_ascii=False))
        return 0
    if args.cmd == "locate":
        loc = ctl._locate_fresh(args.target, window_id=args.window)
        print(json.dumps(loc, ensure_ascii=False, default=str))
        return 0
    if args.cmd == "click":
        if args.x is not None and args.y is not None:
            out = ctl.click_point(args.x, args.y, button=args.button,
                                  click_count=args.count,
                                  hold_ms=args.hold_ms or 0,
                                  shot=args.shot,
                                  window_id=args.window)
            if out.get("ok") and out.get("image_path"):
                _reflow_frame(out, source="cli:desktopctl:click")
            print(json.dumps(out, ensure_ascii=False))
            return 0
        if args.dry:
            loc = ctl._locate_fresh(args.target, window_id=args.window)
            print(json.dumps(loc, ensure_ascii=False, default=str))
            return 0
        out = ctl.click({"target": args.target, "button": args.button,
                         "click_count": args.count,
                         "window_id": args.window,
                         "hold_ms": args.hold_ms})
        if out.get("ok") and out.get("image_path"):
            # 落点回证送图：点击是否命中，模型下一调用看图核对（2026-12-23）
            _reflow_frame(out, source="cli:desktopctl:click")
        print(json.dumps(out, ensure_ascii=False))
        return 0
    if args.cmd == "type":
        print(json.dumps(ctl.type_text({"text": args.text, "target": args.target,
                                        "window_id": args.window}), ensure_ascii=False))
        return 0
    if args.cmd == "key":
        print(json.dumps(ctl.press_key({"key": args.key}), ensure_ascii=False))
        return 0
    if args.cmd in ("mouse-down", "mouse_down", "mdown"):
        print(json.dumps(ctl.mouse_down(args.x, args.y, button=args.button,
                                        shot=args.shot), ensure_ascii=False))
        return 0
    if args.cmd in ("mouse-up", "mouse_up", "mup"):
        print(json.dumps(ctl.mouse_up(args.x, args.y, button=args.button,
                                      shot=args.shot), ensure_ascii=False))
        return 0
    if args.cmd == "drag":
        print(json.dumps(ctl.drag({"source": args.source,
                                   "destination": args.destination,
                                   "src_x": args.src_x, "src_y": args.src_y,
                                   "dst_x": args.dst_x, "dst_y": args.dst_y,
                                   "shot": args.shot,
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
    if args.cmd == "front":
        print(json.dumps(ctl.front_window({}), ensure_ascii=False))
        return 0
    if args.cmd == "activate":
        print(json.dumps(ctl.activate_window({"window_id": args.window}), ensure_ascii=False))
        return 0
    if args.cmd == "ax-tree":
        res = ctl.ax_tree({"window_id": args.window, "depth": args.depth,
                           "path": args.path, "full": args.full})
        if getattr(args, "text", False):
            print(_ax_text(res, max_lines=int(getattr(args, "max_lines", 45) or 45),
                           grep=getattr(args, "grep", None)))
        else:
            print(json.dumps(res, ensure_ascii=False, default=str))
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
    if args.cmd == "send":
        print(json.dumps(ctl.send({"text": args.text, "file": args.file,
                                   "target": args.target,
                                   "window_id": args.window,
                                   "enter": args.enter}),
                         ensure_ascii=False, default=str))
        return 0
    if args.cmd == "read-title":
        print(json.dumps(ctl.read_title({"window_id": args.window,
                                         "expect": args.expect,
                                         "region": args.region}),
                         ensure_ascii=False, default=str))
        return 0
    if args.cmd == "follow":
        flag = _follow_flag_path(args.instance)
        if args.off:
            flag.parent.mkdir(parents=True, exist_ok=True)
            flag.write_text("off\n", encoding="utf-8")
            print(json.dumps({"ok": True, "follow": "off", "flag": str(flag)},
                             ensure_ascii=False))
        else:
            flag.unlink(missing_ok=True)   # 缺省=跟随开（删旗标即可，免状态漂移）
            print(json.dumps({"ok": True, "follow": "on", "flag": str(flag)},
                             ensure_ascii=False))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
