"""只读自检：对本机微信把各个接口跑一遍，输出经过掩码的报告。

不写、不点、不发。文字一律掩码（长度加短哈希），只有界面固定标签、时间、数字原样显示；每行会话和消息另附一张字符画，
只画"哪里有内容、哪里有红色"，用来人工核对像素规则。默认不调用视觉模型；加 --vlm 才调，那时会把截图的局部发给模型。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
import sys
import time

from wechat_perception import pixels, validate
from wechat_perception.errors import PerceptionError
from wechat_perception.fusion import Perceiver
from wechat_perception.geometry import box_size
from wechat_perception.trace import MemoryTrace

CHROME = set(
    "微信 通讯录 收藏 朋友圈 小程序 搜一搜 视频号 看一看 手机 设置 退出微信 发送 文件传输助手 聊天信息 搜索 消息 "
    "微信 Mac 版 取消 确定 保存 发送给朋友 收藏夹".split()
)
TIME_RE = re.compile(r"^\d{1,2}:\d{2}$")
DAY_RE = re.compile(r"^(昨天|前天|星期[一二三四五六日天]|周[一二三四五六日天]|\d{1,2}月\d{1,2}日)$")
NUM_RE = re.compile(r"^\d{1,3}\+?$")


def mask(text: object) -> str | None:
    """掩码：界面标签、时间、天数、数字保留类别，其余只留长度和短哈希。"""
    if text is None:
        return None
    text = str(text)
    if text == "":
        return ""
    if text in CHROME:
        return f"[{text}]"
    if TIME_RE.match(text):
        return "[time]"
    if DAY_RE.match(text):
        return "[day]"
    if NUM_RE.match(text):
        return f"[n={text}]"
    digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:6]
    return f"S({len(text)}#{digest})"


def shape(text: str) -> str:
    """结构形状：字母记 a、数字记 9、汉字记 c，其余原样。用来看标志段长什么样而不暴露内容。"""
    out = []
    for ch in text:
        if ch.isdigit():
            out.append("9")
        elif ch.isalpha() and ord(ch) < 128:
            out.append("a")
        elif "\u4e00" <= ch <= "\u9fff":
            out.append("c")
        else:
            out.append(ch)
    return re.sub(r"(.)\1{2,}", lambda m: m.group(1) + "*" + str(len(m.group(0))), "".join(out))


def box_text(box) -> str:
    if box is None:
        return "无"
    left, top = box[0], box[1]
    width, height = box_size(box)
    return f"({left:.0f},{top:.0f} {width:.0f}x{height:.0f})"


def result_text(result) -> str:
    state = "成功" if result.ok else "失败"
    parts = [state, f"来源 {result.source or '-'}", f"置信 {result.confidence:.2f}", f"{result.elapsed_ms} 毫秒"]
    if result.fallbacks:
        parts.append("经过 " + "、".join(result.fallbacks))
    if result.error:
        parts.append("原因：" + result.error)
    return "，".join(parts)


class Report:
    """同时攒一份给人看的文本和一份给程序读的 JSON。JSON 里的文字同样经过掩码。"""

    def __init__(self, *, sketch: bool = True) -> None:
        self.sketch = sketch
        self.lines: list[str] = []
        self.data: dict = {}
        self.failed: list[str] = []

    def section(self, title: str) -> None:
        self.lines.append("")
        self.lines.append(f"== {title}")

    def line(self, text: str = "") -> None:
        self.lines.append(text)

    def put(self, key: str, value) -> None:
        self.data[key] = value

    def note_failure(self, name: str) -> None:
        self.failed.append(name)

    def text(self) -> str:
        return "\n".join(self.lines)


def _sketch_of(rgba, *, cols: int, rows: int) -> str:
    if rgba is None or rgba.size == 0:
        return "（无像素）"
    return " | ".join(pixels.ascii_mask(rgba, cols=cols, rows=rows))


def _try(report: Report, name: str, work):
    try:
        return work()
    except PerceptionError as exc:
        report.line(f"{name}：异常 {exc}")
        report.note_failure(name)
        return None


def run(perceiver: Perceiver, *, use_vlm: bool = False, limit: int = 12, sketch: bool = True) -> Report:
    report = Report(sketch=sketch)
    target = perceiver.target

    report.section("目标")
    report.put("target", {"pid": target.pid, "window_id": target.window_id, "bounds": list(target.bounds), "scale": target.scale})
    report.line(f"进程 {target.pid}，窗口 {target.window_id}，{'在屏' if target.on_screen else '不在屏'}，"
                f"位置 {box_text(target.bounds)}，缩放 {target.scale}")
    locked = perceiver.screen_locked()
    report.put("screen_locked", locked)
    report.line(f"屏幕：{'已锁定（下面的每一项都会失败，解锁后再跑）' if locked else '未锁定'}")

    report.section("截图")
    frame = _try(report, "截图", lambda: perceiver.frame(force=True))
    if frame is None:
        return report
    report.put("frame", {"width": frame.width, "height": frame.height, "scale_x": frame.scale_x, "scale_y": frame.scale_y})
    report.line(f"{frame.width}x{frame.height} 像素，对应 {target.width:.0f}x{target.height:.0f} 点，"
                f"缩放 x={frame.scale_x:.3f} y={frame.scale_y:.3f}")
    return _run_with_frame(perceiver, report, frame, use_vlm=use_vlm, limit=limit)


def _run_with_frame(perceiver: Perceiver, report: Report, frame, *, use_vlm: bool, limit: int) -> Report:
    window = perceiver.target.bounds

    report.section("布局")
    layout_result = _try(report, "布局", perceiver.layout)
    layout = layout_result.data if layout_result is not None else None
    if layout_result is not None:
        report.line(result_text(layout_result))
        report.put("layout_result", {"ok": layout_result.ok, "source": layout_result.source,
                                     "confidence": layout_result.confidence, "elapsed_ms": layout_result.elapsed_ms,
                                     "detail": layout_result.detail})
        if not layout_result.ok:
            report.note_failure("布局")
    if layout is not None:
        checks = {
            "search_bar": ("搜索框", layout.search_bar, lambda b: validate.is_valid_search_bar(b, window)),
            "chat_entrance": ("聊天入口", layout.chat_entrance, lambda b: validate.is_valid_chat_entrance(b, window)),
            "input_area": ("输入区", layout.input_area, lambda b: validate.is_valid_input_area(b, window)),
            "header": ("标题栏", layout.header, lambda b: validate.is_valid_header(b, layout.input_area, window)),
            "chat_main": ("聊天主区", layout.chat_main, None),
            "session_list": ("会话列表", layout.session_list, None),
        }
        table = {}
        for key, (label, box, rule) in checks.items():
            mark = ""
            if box is not None and rule is not None:
                mark = "  校验通过" if rule(box) else "  校验不过"
                if not rule(box):
                    report.note_failure(f"布局.{key}")
            report.line(f"{label:<6} {box_text(box)}{mark}")
            table[key] = list(box) if box is not None else None
        report.line(f"会话行 {len(layout.session_rows)} 个；状态 {layout.state}；当前标题 {mask(layout.chat_name)}")
        report.put("layout", table)
        report.put("layout_state", layout.state)

    report.section("坐标自检（无障碍树的框换算到截图上，对不对）")
    ocr_header = _try(report, "标题识别", lambda: perceiver.ocr(region=layout.header) if layout is not None and layout.header else None)
    if ocr_header is not None:
        same = layout is not None and layout.chat_name is not None and layout.chat_name in (ocr_header.data or "")
        report.line(f"标题栏本机识别：{result_text(ocr_header)}")
        report.line(f"识别结果包含无障碍树给的标题：{'是' if same else '否'}")
        report.put("ocr_header_matches", same)
        if not same:
            report.note_failure("坐标自检")
    for key, label, box in (
        ("input", "输入区", layout.input_area if layout else None),
        ("entrance", "聊天入口", layout.chat_entrance if layout else None),
    ):
        if box is None:
            continue
        try:
            ratio = pixels.content_ratio(frame.crop(box))
        except PerceptionError as exc:
            report.line(f"{label}：{exc}")
            continue
        report.line(f"{label}里和底色不同的像素占 {ratio * 100:.1f}%")
        report.put(f"content_ratio_{key}", round(ratio, 4))

    report.section("会话")
    sessions = _try(report, "会话", perceiver.sessions)
    rows = sessions.data if sessions is not None else None
    if sessions is not None:
        report.line(result_text(sessions))
        if not sessions.ok:
            report.note_failure("会话")
    rows_data = []
    if rows:
        for index, row in enumerate(rows):
            flags = "、".join(row.flags) or "无"
            if row.badge is None:
                dot = "未查"
            elif row.badge.present:
                dot = f"有（{row.badge.pixels} 像素，置信 {row.badge.confidence:.2f}）"
            else:
                dot = "无"
            disagrees = row.badge is not None and bool(row.unread) != row.badge.present
            report.line(
                f"#{index:02d} {mask(row.name)}  未读 {row.unread_text or '无'}  时间 {mask(row.time_text) or '-'}  "
                f"标记 {flags}  圆点 {dot}  行框 {box_text(row.frame)}{'  ← 条数与圆点对不上' if disagrees else ''}"
            )
            if report.sketch and (row.unread or (row.badge is not None and row.badge.present)):
                # 只画头像所在的那一角：圆点应当压在头像右上
                try:
                    crop = frame.crop(row.frame)
                    report.line(f"     头像一角：{_sketch_of(crop[:, : int(crop.shape[1] * 0.34)], cols=48, rows=8)}")
                except PerceptionError:
                    pass
            rows_data.append({
                "name": mask(row.name), "time": mask(row.time_text),
                "flags": list(row.flags), "muted": row.muted, "pinned": row.pinned,
                "unread": row.unread, "unread_text": row.unread_text or None,
                "dot": None if row.badge is None else row.badge.present,
            })
        report.put("sessions", rows_data)

    report.section("消息")
    chat = _try(report, "消息", lambda: perceiver.read_chat(limit=limit))
    messages = chat.data.messages if chat is not None and chat.data is not None else None
    if chat is not None:
        report.line(result_text(chat))
        report.line(f"最后一条的左右：{chat.data.last_role if chat.data else '-'}")
        if not chat.ok:
            report.note_failure("消息")
    messages_data = []
    if messages:
        for index, message in enumerate(messages):
            text = mask(message.text) or "-"
            if message.is_time_marker:
                report.line(f"#{index:02d} 时间分隔 {text}  行框 {box_text(message.bbox)}")
                messages_data.append({"kind": "time", "text": text})
                continue
            role = {"left": "左", "right": "右"}.get(message.role or "", "看不出")
            marks = []
            if getattr(message, "kind", "text") != "text":
                marks.append({"media": "媒体", "system": "系统提示"}.get(message.kind, message.kind))
            if getattr(message, "clipped", False):
                marks.append("部分被遮挡")
            suffix = f"  （{'、'.join(marks)}）" if marks else ""
            report.line(f"#{index:02d} {role}  置信 {message.role_confidence:.2f}  来源 {message.role_source or '-'}  "
                        f"文字 {text}  时间 {mask(getattr(message, 'time_text', None)) or '-'}  行框 {box_text(message.bbox)}{suffix}")
            if report.sketch:
                try:
                    report.line(f"     {_sketch_of(frame.crop(message.bbox), cols=80, rows=3)}")
                except PerceptionError:
                    pass
            messages_data.append({"kind": "message", "role": message.role, "confidence": round(message.role_confidence, 3),
                                  "role_source": message.role_source, "text": text})
        report.put("messages", messages_data)

    report.section("未读")
    unread = _try(report, "未读", perceiver.unread)
    if unread is not None:
        report.line(result_text(unread))
        if unread.data is not None:
            u = unread.data
            report.line(f"有未读：{u.has_unread}；共 {u.total if u.total is not None else '?'} 条；有未读的行 {len(u.row_badges)} 个；"
                        f"聊天入口有角标：{u.entrance_badged}")
            if u.dot_missing:
                report.line(f"有条数却没找到圆点的行：{u.dot_missing}")
            if u.dot_only:
                report.line(f"没条数却看到圆点的行：{u.dot_only}")
        report.put("unread", None if unread.data is None else {
            "has_unread": unread.data.has_unread,
            "entrance_badged": unread.data.entrance_badged,
            "total": unread.data.total,
            "rows_with_badge": len(unread.data.row_badges),
            "dot_missing": unread.data.dot_missing,
            "dot_only": unread.data.dot_only,
        })
        if not unread.ok:
            report.note_failure("未读")

    report.section("输入状态")
    state_result = _try(report, "输入状态", perceiver.input_state)
    if state_result is not None:
        report.line(result_text(state_result))
        state = state_result.data
        if state is not None:
            report.line(f"当前标题 {mask(state.chat_name)}；输入框已输入 {len(state.value or '')} 个字；"
                        f"发送按钮可用 {state.send_enabled}；输入框有焦点 {state.input_focused}；搜索框有焦点 {state.search_focused}")
        report.put("input_state", None if state is None else {
            "chat_name": mask(state.chat_name), "value_len": len(state.value or ""),
            "send_enabled": state.send_enabled, "input_focused": state.input_focused,
            "search_focused": state.search_focused,
        })

    report.section("定位与判定")
    verify = _try(report, "会话核对", lambda: perceiver.verify_chat(layout.chat_name) if layout is not None and layout.chat_name else None)
    if verify is not None:
        report.line(f"核对当前会话（应通过）：{result_text(verify)}")
        if not (verify.ok and verify.data is not None and verify.data.value is True):
            report.note_failure("会话核对")
    ground = _try(report, "定位", lambda: perceiver.ground("微信", region=(
        window[0], window[1], window[0] + 0.30 * (window[2] - window[0]), window[1] + 0.50 * (window[3] - window[1]))))
    if ground is not None:
        point = ground.data.points.get("target") if ground.data else None
        report.line(f"定位「微信」按钮：{result_text(ground)}，点 {None if point is None else (round(point[0]), round(point[1]))}")
    if use_vlm:
        ask = _try(report, "视觉判定", lambda: perceiver.ask("只看这张图里的标题文字，它是不是当前聊天窗口的名称？", region=layout.header) if layout is not None and layout.header else None)
        if ask is not None:
            report.line(f"视觉判定（示意）：{result_text(ask)}")
    else:
        report.line("未调用视觉模型（加 --vlm 才调）")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="wechat-perception", description="微信桌面端感知服务的只读自检")
    parser.add_argument("--json", action="store_true", help="输出机器可读的 JSON（文字仍然掩码）")
    parser.add_argument("--no-sketch", action="store_true", help="不画字符画")
    parser.add_argument("--limit", type=int, default=12, help="最多显示多少条消息")
    parser.add_argument("--vlm", action="store_true", help="同时调用视觉模型做一次判定（需要环境变量，会把标题栏截图发给模型）")
    parser.add_argument("--trace", action="store_true", help="末尾附上每次调用的轨迹")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")

    started = time.perf_counter()
    try:
        perceiver = Perceiver.with_env_vlm(trace=MemoryTrace())
    except PerceptionError as exc:
        print(f"启动失败：{exc}", file=sys.stderr)
        return 2
    report = run(perceiver, use_vlm=args.vlm, limit=args.limit, sketch=not args.no_sketch)
    report.put("elapsed_ms", int((time.perf_counter() - started) * 1000))
    report.put("failed", report.failed)
    if args.trace:
        report.section("轨迹")
        for event in perceiver.trace.events:  # type: ignore[attr-defined]
            report.line(json.dumps({k: v for k, v in event.items() if k != "ts"}, ensure_ascii=False, default=str))
    if args.json:
        print(json.dumps(report.data, ensure_ascii=False, indent=2, default=str))
    else:
        print(report.text())
        print()
        print("结论：" + ("全部通过" if not report.failed else "未通过 " + "、".join(report.failed)))
    return 0 if not report.failed else 1


if __name__ == "__main__":
    sys.exit(main())
