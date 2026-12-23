"""dl-sense —— 环境感知读 CLI（低频 sense 工具的 terminal 门面）。

2026-12-23 zhp 拍板「业界都在转全部 CLI 化」后，六个低频读工具退役（90 天
用量与省的 schema 一并见 tools/__init__.py 注释），terminal 走本 CLI：

  - sense_conversation（≈936 tok，90 天 1 次）  → dl-sense conversation
  - sense_my_projects（≈424 tok，7 次）        → dl-sense my-projects
  - sense_media（≈673 tok，0 次）              → dl-sense media
  - sense_audio（≈416 tok，0 次）              → dl-sense audio

高频 sense（schedule 46 次 / social_feed 50+ 封顶 / event_queue·event_detail·
status·file·image·todos 每天在用）保留为常驻工具——它们是她的「眼睛」，数据
把低用判据推翻了，不迁。

实现：薄参数搬运，正文复用原 handler（interfaces.tools.sense_tools /
perception_tools），不复制读逻辑；handler 未注册进常驻面，注册表由
TOOL_MODULES 决定。子命令内才 import（CLI 起步不拉视觉/ASR 重量级）。
"""

from __future__ import annotations

import json
import sys


def _emit(text: str) -> int:
    """handler 返回的就是 JSON 字符串，原样打印；失败 JSON → 退出码 1。"""
    print(text)
    try:
        data = json.loads(text)
        if isinstance(data, dict) and data.get("ok") is False:
            return 1
    except Exception:  # noqa: BLE001 — 非 JSON 输出按成功打
        pass
    return 0


def cmd_conversation(args: Any) -> int:
    from interfaces.tools.sense_tools import _handle_sense_conversation

    return _emit(_handle_sense_conversation({
        "conversation_id": args.conversation_id or "",
        "n": args.n,
        "offset": args.offset,
        "chat_type": args.chat_type or "",
        "query": args.query or "",
        "days": args.days,
    }))


def cmd_my_projects(args: Any) -> int:
    from interfaces.tools.sense_tools import _handle_sense_my_projects

    return _emit(_handle_sense_my_projects({}))


def cmd_media(args: Any) -> int:
    from interfaces.tools.perception_tools import _handle_sense_media

    return _emit(_handle_sense_media({
        "media_path": args.media_path,
        "question": args.question or "",
    }))


def cmd_audio(args: Any) -> int:
    from interfaces.tools.perception_tools import _handle_sense_audio

    return _emit(_handle_sense_audio({"seconds": args.seconds}))


def build_parser() -> Any:
    import argparse

    parser = argparse.ArgumentParser(
        prog="dl-sense",
        description="环境感知读 CLI：回看对话/项目全景/落盘媒体/周围声音"
        "（sense_conversation/sense_my_projects/sense_media/sense_audio 四个"
        "低频 sense 工具的 terminal 门面；高频 sense 仍是常驻工具）",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("conversation", help="回看会话消息（缺省=当前会话最近 20 条）")
    p.add_argument("conversation_id", nargs="?", default="",
                   help="会话 id；省略时若在消息唤醒里自动用当前会话")
    p.add_argument("-n", type=int, default=20, help="条数（缺省 20）")
    p.add_argument("--offset", type=int, default=0, help="往前翻页偏移")
    p.add_argument("--chat-type", default="", help="按平台类型筛（wechat/feishu/...）")
    p.add_argument("--query", default="", help="正文关键字筛")
    p.add_argument("--days", type=float, default=0, help="只看最近 N 天")
    p.set_defaults(fn=cmd_conversation)

    p = sub.add_parser("my-projects", help="我在所有 active 项目里的角色/目标/KPI/上下游全景")
    p.set_defaults(fn=cmd_my_projects)

    p = sub.add_parser("media", help="回看已落盘的媒体文件（图片→视觉描述，音频→ASR 转写）")
    p.add_argument("media_path", help="媒体文件绝对路径（事件 payload 的 media_path）")
    p.add_argument("--question", default="", help="对图片提的问题（音频忽略）")
    p.set_defaults(fn=cmd_media)

    p = sub.add_parser("audio", help="录一段麦克风音频并转写成文字")
    p.add_argument("--seconds", type=float, default=5, help="录音时长秒（1~30，缺省 5）")
    p.set_defaults(fn=cmd_audio)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.fn(args))
    except Exception as exc:  # noqa: BLE001 — CLI 层兜底：模型要看到可读错误
        print(json.dumps({"ok": False, "reason": f"{type(exc).__name__}: {exc}"},
                         ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
