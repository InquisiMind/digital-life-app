"""desktopctl MCP 服务（stdio）——宿主把它当子进程拉起，看到的是一组带说明的工具。

教学全写在 INSTRUCTIONS 和工具说明里（这是工具手册，不是系统提示——不塞引擎
system prompt，zhp 2026-12-18 规矩）。模型只给"目标描述"，坐标由内置定位件解，
主脑不背定位职责（grounding 对照实验 2026-12-21 定案）。
"""
from __future__ import annotations

import json
import logging
import sys

from .actions import Desktopctl
from .config import Config

logger = logging.getLogger(__name__)

SERVER_NAME = "desktopctl"

INSTRUCTIONS = """操作这台 Mac 的电脑（截图/点击/打字/按键/滚动/窗口）。规矩：
- 动作全收「target」= 一句能在屏幕上找到目标的完整描述（带上位置、颜色、邻居元素，越具体越准），
  坐标由内置定位模型解决——你自己不要报坐标。
- **操作某个窗口内的目标前，先 list_windows 拿到该窗口的 window_id，click/type/scroll 都带上**：
  定位帧就只截该窗口。整桌面画幅下空白/纯色目标（聊天输入框、地址栏）定位模型没有东西可看、
  很容易点偏——带上 window_id 这类目标从碰运气变必中。
- 反过来，右键菜单、下拉菜单这类**弹出后超出窗口边界**的东西，窗口帧里根本看不见——
  点这类菜单项时不带 window_id（用整桌面帧定位）。
- 空白/纯色目标再补一招：把 target 说成区域内的具体可见物——占位提示文字、框内图标、
  紧邻的按钮/边缘，例如点输入框就描述「输入框里『长按鼠标 语音输入』这行灰色提示文字的位置」。
  打完字 screenshot 复核一下字是否真进框，没进就换锚点重新点。
- 干活前先 screenshot 看一眼；关键一步做完可再 screenshot 复核。
- 点完出现不是你预期的弹窗（文件选择器、确认框、对话框）就按 Esc 关掉再继续——
  别留着它，残留弹窗会干扰后续截图和定位，甚至把你带偏。
- click 结果三态：ok 正常；locate_failed = 没找到目标（换更具体的说法，或先 screenshot 看现状）；
  scene_changed = 画面在动（等一两秒重试）。no_api_key/grounding_http = 定位模型没配好或调用失败，如实转告对方。
- **能点名的界面元素（按钮/菜单项/列表项/链接/输入框）优先走 AX 路：ax_tree 看这扇窗
  有什么、ax_click 按名字点、ax_read 读内容**——比截图定位快好几倍，而且按元素寻址，
  不存在「字落到别的窗口」这种事。AX 树里没有的东西（画布、自由图形）才走视觉 click。
- 关窗一律 close_window（一次一扇，走标准关闭按钮）。**绝不要用终端 osascript 去
  close every window / quit 应用这类全量命令**——那会把别人开着的窗口连未保存内容一起扔掉。
- 输入文本前确保输入框已聚焦：type 带 target 参数会先点进去再打字。\\n 会按回车键处理。
- 组合键 mac 用 cmd（如 cmd+c；Windows 习惯的 ctrl 在 mac 上对应 cmd）。
- type/key/scroll/click/activate 会改变系统状态，安全档位 ask/strict 下要对方确认后再动。
"""


def build() -> "object":
    """装出 FastMCP 服务对象。mcp 是可选依赖，缺了给人类能懂的指引。"""
    try:
        from mcp.server.fastmcp import FastMCP
    except ImportError as exc:  # pragma: no cover
        raise SystemExit("MCP 服务要装可选依赖：pip install 'mcp'（引擎解释器自带）") from exc

    mcp = FastMCP(SERVER_NAME, instructions=INSTRUCTIONS)
    ctl = Desktopctl(Config.load())

    @mcp.tool()
    def screenshot(window_id: int | None = None, monitor: int = 1) -> str:
        """截取这台电脑的屏幕（默认主屏，可指定窗口）。返回带 image_path 的结果，
        画面会自动送达你面前（下一条消息带图）。操作前先看、动作后复核都用它。"""
        return _json(ctl.screenshot({"window_id": window_id, "monitor": monitor}))

    @mcp.tool()
    def click(target: str, button: str = "left", click_count: int = 1,
              window_id: int | None = None, hold_ms: int = 0) -> str:
        """点击屏幕上由「target」描述的元素（一句完整描述，如"右上角的搜索放大镜图标"）。
        内部自动截屏→定位→复验→点击。button=left/right/middle；click_count=2 是双击。
        hold_ms>0 是长按（按住那么久再抬，如朋友圈发纯文字要长按相机图标），与连击互斥。
        window_id（来自 list_windows）给出时定位帧只截该窗口——点空白区域
        （聊天输入框、地址栏等）务必带上，整桌面画幅下这类目标容易点偏。
        结果三态见服务说明。"""
        return _json(ctl.click({"target": target, "button": button,
                                "click_count": click_count, "window_id": window_id,
                                "hold_ms": hold_ms}))

    @mcp.tool()
    def type(text: str, target: str | None = None, window_id: int | None = None) -> str:
        """投放一段文本（真实键盘事件，\\n=回车）。target 给出时先点击聚焦那个输入框
        （如"搜索框的输入区域"）再打字；不给则打给当前焦点。
        点空白输入框聚焦时把 window_id 也带上（见 click 说明）。"""
        return _json(ctl.type_text({"text": text, "target": target,
                                    "window_id": window_id}))

    @mcp.tool()
    def drag(source: str, destination: str, window_id: int | None = None,
             source_window: int | None = None,
             destination_window: int | None = None) -> str:
        """按住鼠标左键，把「source」描述的东西拖到「destination」描述的位置再松手。
        典型场景：把桌面/访达里的文件拖进聊天窗口发文件、拖滑块、移动文件。
        两端各自自动截屏→定位。window_id 两端共用；跨窗口拖拽时用
        source_window / destination_window 分别指定两端所在窗口（来自 list_windows）。
        结果三态见服务说明。拖完建议 screenshot 复核东西真到位了。"""
        return _json(ctl.drag({"source": source, "destination": destination,
                               "window_id": window_id,
                               "source_window": source_window,
                               "destination_window": destination_window}))

    @mcp.tool()
    def key(key: str) -> str:
        """按键或组合键（"Return"、"Escape"、"cmd+c"、"alt+Left"）。
        修饰符用 + 连接：cmd / control / option / shift / fn。"""
        return _json(ctl.press_key({"key": key}))

    @mcp.tool()
    def scroll(target: str | None = None, direction: str = "down", amount: int = 3,
               window_id: int | None = None) -> str:
        """滚动（direction=up/down/left/right，amount=格数 1~10）。target 给出时滚到那个
        元素上（如"文件列表区域"）；不给则在当前鼠标位置滚。窗口内目标可带 window_id。"""
        return _json(ctl.scroll({"target": target, "direction": direction,
                                 "amount": amount, "window_id": window_id}))

    @mcp.tool()
    def list_windows(on_screen_only: bool = True) -> str:
        """列出这台电脑当前的窗口（window_id/pid/app 名/标题/位置大小），只读不改状态。"""
        return _json(ctl.list_windows({"on_screen_only": on_screen_only}))

    @mcp.tool()
    def activate_window(window_id: int) -> str:
        """请求把指定窗口带到前台（window_id 来自 list_windows）。macOS 14+ 对后台
        程序化激活有系统限制——要确保窗口在前台，最可靠是 click 点它的标题栏。"""
        return _json(ctl.activate_window({"window_id": window_id}))

    @mcp.tool()
    def ax_tree(window_id: int, depth: int = 4) -> str:
        """读一个窗口的辅助功能（AX）元素树：每个元素带 p=路径、r=角色、t=名字、
        c=子节点数。按钮/菜单/列表项这类「能点名」的元素用它最快——先看树里有什么，
        再 ax_click 按名字动手。树太大被截断时提高 depth 逐层看，或转视觉路。
        window_id 来自 list_windows。"""
        return _json(ctl.ax_tree({"window_id": window_id, "depth": depth}))

    @mcp.tool()
    def ax_click(target: str, window_id: int, exact: bool = False) -> str:
        """按名字点 AX 树里的元素（target=按钮文字/菜单项/链接名等）。内部按元素
        寻址后执行 AXPress；元素不可按（无按压动作）则退到其位置中心点击。
        比「截图→视觉定位→点击」快数倍，且不会把键盘事件落到别的窗口。
        找不到元素会返回 ax_not_found——先 ax_tree 看看，或换视觉路。
        window_id 来自 list_windows。"""
        return _json(ctl.ax_click({"target": target, "window_id": window_id,
                                   "exact": exact}))

    @mcp.tool()
    def ax_read(target: str, window_id: int, exact: bool = False) -> str:
        """读 AX 元素的值（输入框当前内容、标签文本、状态值）。target=元素名字。
        配合 ax_tree 的路径使用；读输入框内容比截图 OCR 靠谱得多。
        window_id 来自 list_windows。"""
        return _json(ctl.ax_read({"target": target, "window_id": window_id,
                                  "exact": exact}))

    @mcp.tool()
    def close_window(window_id: int) -> str:
        """关掉一扇窗（按它的标准关闭按钮，一次一扇）。window_id 来自 list_windows。
        关自己开的窗之前先想一下有没有没保存的东西；绝不要用终端 osascript
        全量关窗（close every window / quit）——那会连别人开着的窗一起扔。"""
        return _json(ctl.close_window({"window_id": window_id}))

    return mcp


def main() -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    build().run(transport="stdio")
    return 0


def _json(data) -> str:
    return json.dumps(data, ensure_ascii=False)
