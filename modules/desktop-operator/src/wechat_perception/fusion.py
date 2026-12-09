"""融合服务：对外的几个读法，按"无障碍树 → 截图与本机识别"的顺序取结果。

调用方只说要什么，不指定来源。每个接口返回 Result：成不成、数据、来源、置信度、试过哪些来源、耗时。
主读法：read_chat（消息）、sessions（会话行）、peek（轮询快照）、input_state（输入区）、verify_chat（标题核对）、
ocr（区域文字）。
"""

from __future__ import annotations

import logging
import sys
import time
from dataclasses import dataclass
from typing import Callable, TypeVar

from wechat_perception import target as target_module
from wechat_perception.apps.wechat import snapshot
from wechat_perception.apps.wechat.cv_snapshot import (
    InputState,
    SessionRow,
    WechatCvBackend,
    chat_blocked,
    chat_name_matches,
)
from wechat_perception.ax_provider import AXProvider, NullAXProvider
from wechat_perception.errors import AXError, FrameError, PerceptionError
from wechat_perception.frame import Frame, FrameSource
from wechat_perception.geometry import clamp_box
from wechat_perception.ocr_provider import OCRProvider
from wechat_perception.trace import MemoryTrace, TraceSink, trace_event
from wechat_perception.types import Ask, Box, Observation, Result, WindowTarget, message_fingerprint

logger = logging.getLogger(__name__)

T = TypeVar("T")


@dataclass(frozen=True)
class Peek:
    """一次读到的全部：会话行、输入状态、当前会话露出来的消息。

    blocked=聊天侧被内嵌面板盖住（视频号/小程序半屏）：CV 档的消息列表混着面板文字，
    消费方（监听）该整段跳过消息、基线不动；行在列表面板里，不受影响。
    """

    rows: list[SessionRow]
    state: InputState
    messages: list[snapshot.ChatMessage]
    blocked: bool = False


SCREEN_LOCKED = "屏幕已锁定：解锁后才能感知。锁定后应用的无障碍树不再暴露界面内容，截图也停住了"


class Perceiver:
    """对着一个微信窗口做感知。可以在构造时注入各项依赖，便于测试。

    capture 说怎么截图：auto（默认，有截图助手就用，编不了再本进程直接截）、helper、in-process。常驻的进程要传 helper：
    本进程直接截过图之后，同一个解释器的别的进程再截图就会卡 30 秒（见 frame._capture_lease）。
    """

    def __init__(
        self,
        *,
        target: WindowTarget | None = None,
        frames: FrameSource | None = None,
        ax: AXProvider | None = None,
        ocr: OCRProvider | None = None,
        trace: TraceSink | None = None,
        refresher: Callable[[WindowTarget], WindowTarget] | None = None,
        screen_locked: Callable[[], bool] | None = None,
        capture: str = "auto",
    ) -> None:
        self.target = target if target is not None else target_module.resolve()
        self.frames = frames if frames is not None else FrameSource(capture=capture)
        if ax is not None:
            self.ax = ax
        else:
            # 没有辅助功能权限（或权限归属失效）时不再硬性失败：用空树顶位，
            # 感知自然掉 CV 档——读会话、读消息、发消息走截图这条路都不需要树。
            try:
                self.ax = AXProvider(self.target.pid)
            except AXError as exc:
                logging.getLogger(__name__).warning("AX 不可用（%s），感知走纯 CV 档", exc)
                self.ax = NullAXProvider(self.target.pid)
        # 引擎属性不能叫 ocr：那会和下面的 ocr() 方法同名
        self.ocr_engine = ocr if ocr is not None else OCRProvider()
        self.trace: TraceSink = trace if trace is not None else MemoryTrace()
        self._refresh = refresher if refresher is not None else target_module.refresh
        # 锁屏检查只在 macOS 上有意义；别的平台（跑测试）恒为未锁定
        if screen_locked is not None:
            self.screen_locked = screen_locked
        else:
            self.screen_locked = target_module.screen_locked if sys.platform == "darwin" else (lambda: False)

    # ---- 内部 ---------------------------------------------------------------------------

    def refresh_target(self) -> None:
        """重新读窗口的位置和尺寸。窗口被挪动或缩放后，之前按旧几何算出的坐标都要作废。"""
        self.target = self._refresh(self.target)

    def frame(self, *, force: bool = False, max_age_ms: int | None = None) -> Frame:
        """force=强拍新帧（动作之后的核验必须用）；否则可按 max_age_ms 复用刚截过的帧
        （None=帧源默认 100ms）。发送链路里连续读状态共用一帧，是压缩时效的主杠杆。"""
        return self.frames.capture(self.target, force=force, max_age_ms=max_age_ms)

    def _measure(self, op: str, body: Callable[[], Result[T]]) -> Result[T]:
        """统一计时、记轨迹、把感知层的异常收成一次失败的返回。"""
        started = time.perf_counter()
        if self.screen_locked():
            result = Result.failure(SCREEN_LOCKED, source="host")
        else:
            try:
                result = body()
            except PerceptionError as exc:
                logger.warning("%s 失败：%s", op, exc)
                result = Result.failure(str(exc))
        result.elapsed_ms = int((time.perf_counter() - started) * 1000)
        self.trace.record(
            trace_event(
                op,
                ok=result.ok,
                source=result.source,
                confidence=round(result.confidence, 3),
                fallbacks=list(result.fallbacks),
                frame_id=result.frame_id,
                elapsed_ms=result.elapsed_ms,
                error=result.error,
                detail=result.detail,
            )
        )
        return result

    # ---- CV 档（界面树被微信收起来时的后路，2026-12-07 起） -------------------------------

    def cv_backend(self) -> WechatCvBackend | None:
        """截一帧交给 CV 后端（微信适配器包着通用元素化）。截不了图时返回 None。"""
        try:
            frame = self.frame()
        except FrameError:
            return None
        return WechatCvBackend(frame, self.ocr_engine)

    # ---- 读法 ---------------------------------------------------------------------------

    def read_chat(self, *, limit: int | None = None, pixels: bool = True) -> Result[Observation]:
        """当前会话可见的消息。文字来自无障碍树，左右来自像素规则。

        pixels 为假时不截图，左右判不出来（role 为 None）。只想省一次截图、或者截图助手不可用的时候用；
        常驻的进程不必靠它——把 capture 设成 helper 就能照常按像素判。
        """

        def body() -> Result[Observation]:
            self.refresh_target()
            idx = self.ax.index()
            state = snapshot.read_input_state(self.ax, idx)
            frame_error = ""
            try:
                frame = self.frame() if pixels else None
            except FrameError as exc:
                frame = None
                frame_error = str(exc)
            messages = snapshot.read_messages(self.ax, idx, frame, chat_name=state.chat_name)
            source = "ax"
            if not messages:
                # 树塌了：CV 档从截图重建消息（左右来自气泡颜色，不再依赖 pixel 规则二次判定）
                cv = self.cv_backend()
                if cv is not None:
                    cv_state = cv.input_state()
                    messages = cv.messages(chat_name=cv_state.chat_name or state.chat_name)
                    source = "cv"
            if limit is not None and limit >= 0:
                messages = _tail(messages, limit)
            real = [m for m in messages if not m.is_time_marker]
            # 最后一条的左右：判不出来就是 None（媒体、系统提示），不能拿更前面那条冒充
            last = real[-1] if real else None
            unknown = sum(1 for m in real if m.role is None)
            confidence = max(0.0, 1.0 - 0.15 * unknown) if real else 0.0
            data = Observation(
                messages=messages,
                last_role=last.role if last is not None else None,
                fingerprint=message_fingerprint(messages, (frame.width, frame.height) if frame is not None else None),
                chat_name=state.chat_name or getattr(messages[0], "chat", None) if messages else state.chat_name,
            )
            return Result(
                ok=bool(real),
                data=data,
                source=source,
                confidence=confidence,
                fallbacks=["pixel:bubble_side"] if frame is not None else [],
                frame_id=frame.frame_id if frame is not None else "",
                error=frame_error or ("" if real else "当前没有可见的消息"),
                detail={"messages": len(real), "role_unknown": unknown, "source": source},
            )

        return self._measure("read_chat", body)

    def ocr(self, *, region: Box) -> Result[str]:
        """读一个区域里的文字（本机识别）。"""

        def body() -> Result[str]:
            self.refresh_target()
            scope = clamp_box(region, self.target.bounds)
            if scope is None:
                return Result.failure("给定区域不在窗口内")
            frame = self.frame()
            lines = self.ocr_engine.recognize(frame, scope)
            confidences = [line.confidence for line in lines] or [0.0]
            return Result(
                ok=bool(lines),
                data="\n".join(line.text for line in lines),
                source="ocr",
                confidence=sum(confidences) / len(confidences),
                frame_id=frame.frame_id,
                detail={"lines": len(lines)},
                error="" if lines else "这个区域里没有识别出文字",
            )

        return self._measure("ocr", body)

    # ---- 面向流程的读法 -------------------------------------------------------------------

    def sessions(self) -> Result[list[SessionRow]]:
        """会话列表的每一行：名称、预览、时间、未读角标。"""

        def body() -> Result[list[SessionRow]]:
            self.refresh_target()
            idx = self.ax.index()
            try:
                frame: Frame | None = self.frame()
            except FrameError:
                frame = None
            rows = snapshot.read_session_rows(self.ax, idx, frame)
            source = "ax"
            fallbacks = ["pixel:red_badge"] if frame is not None else []
            if not rows:
                cv = self.cv_backend()
                if cv is not None:
                    rows = cv.session_rows()
                    source = "cv"
                    fallbacks.append("cv:fallback")
            return Result(
                ok=bool(rows),
                data=rows,
                source=source,
                confidence=1.0 if rows else 0.0,
                fallbacks=fallbacks,
                frame_id=frame.frame_id if frame is not None else "",
                error="" if rows else "没有读到会话列表（树和 CV 档都没读到）",
            )

        return self._measure("sessions", body)

    def peek(self) -> Result[Peek]:
        """轮询用的只读快照：只读无障碍树，不截图，一次 20~80 毫秒。"""

        def body() -> Result[Peek]:
            self.refresh_target()
            idx = self.ax.index()
            state = snapshot.read_input_state(self.ax, idx)
            rows = snapshot.read_session_rows(self.ax, idx, None)
            messages = snapshot.read_messages(self.ax, idx, None, chat_name=state.chat_name)
            source = "ax"
            blocked = False
            ok = bool(rows) or state.chat_name is not None
            if not ok:
                # 树被微信收起来了：掉 CV 档，从同一帧截图重建
                cv = self.cv_backend()
                if cv is not None:
                    state = cv.input_state()
                    rows = cv.session_rows()
                    messages = cv.messages(chat_name=state.chat_name)
                    ok = bool(rows) or state.chat_name is not None
                    source = "cv"
                    blocked = chat_blocked(cv.screen)
            else:
                blocked = False
            return Result(
                ok=ok,
                data=Peek(rows=rows, state=state, messages=messages, blocked=blocked),
                source=source,
                confidence=1.0 if ok else 0.0,
                fallbacks=["cv:fallback"] if source == "cv" else [],
                error="" if ok else "没有读到会话列表，也没有打开的会话（树和 CV 档都没读到）",
                detail={"rows": len(rows), "messages": len(messages)},
            )

        return self._measure("peek", body)

    def input_state(self) -> Result[InputState]:
        """当前会话名、输入框内容、发送按钮是否可用、焦点在哪。"""

        def body() -> Result[InputState]:
            self.refresh_target()
            idx = self.ax.index()
            state = snapshot.read_input_state(self.ax, idx)
            source = "ax"
            ok = state.send_enabled is not None or state.value is not None or state.chat_name is not None
            if not ok:
                cv = self.cv_backend()
                if cv is not None:
                    state = cv.input_state()
                    source = "cv"
                    ok = state.chat_name is not None or state.value is not None
            return Result(
                ok=ok,
                data=state,
                source=source,
                confidence=1.0 if ok else 0.0,
                fallbacks=["cv:fallback"] if source == "cv" else [],
                error="" if ok else "没有读到输入区（树和 CV 档都没读到）",
            )

        return self._measure("input_state", body)

    def verify_chat(self, name: str) -> Result[Ask]:
        """当前打开的会话是不是「name」。识流用视觉模型读标题再比较；这里直接比无障碍树给的标题文字。"""

        def body() -> Result[Ask]:
            self.refresh_target()
            idx = self.ax.index()
            state = snapshot.read_input_state(self.ax, idx)
            source = "ax"
            if state.chat_name is None:
                cv = self.cv_backend()
                if cv is not None:
                    state = cv.input_state()
                    source = "cv"
            if state.chat_name is None:
                return Result.failure("当前没有打开的会话（树和 CV 档都没读到标题）", source=source)
            matched = chat_name_matches(state.chat_name, name)
            return Result(
                ok=True,
                data=Ask(value=matched, raw="1" if matched else "0"),
                source=source,
                confidence=0.98 if source == "ax" else 0.85,
                fallbacks=["cv:fallback"] if source == "cv" else [],
            )

        return self._measure("verify_chat", body)


def _tail(messages: list, limit: int) -> list:
    """保留最后 limit 条真正的消息，连同它们前面的时间分隔。limit 为 0 时返回空。"""
    if limit <= 0:
        return []
    kept: list = []
    real = 0
    for message in reversed(messages):
        if message.is_time_marker:
            if kept and real >= limit:
                kept.append(message)
                break
            kept.append(message)
            continue
        if real >= limit:
            break
        kept.append(message)
        real += 1
    kept.reverse()
    while kept and kept[0].is_time_marker:
        kept.pop(0)
    return kept
