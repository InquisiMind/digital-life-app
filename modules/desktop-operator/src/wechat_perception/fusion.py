"""融合服务：对外的几个接口，按"无障碍树 → 像素与本机识别 → 视觉模型"的顺序取结果。

调用方只说要什么，不指定来源。每个接口返回 Result：成不成、数据、来源、置信度、试过哪些来源、耗时。
识流对应的五个能力在这里的落点：布局检测 → layout，未读红点 → unread，消息检测 → read_chat，视觉定位 → ground，
视觉判定 → ask。另有 sessions / input_state / verify_chat / ocr 几个直接面向流程的读法。
"""

from __future__ import annotations

import logging
import sys
import time
from dataclasses import dataclass
from typing import Callable, TypeVar

from wechat_perception import pixels, target as target_module, validate
from wechat_perception.apps.wechat import snapshot
from wechat_perception.apps.wechat.cv_snapshot import WechatCvBackend, chat_blocked
from wechat_perception.apps.wechat.snapshot import InputState, SessionRow
from wechat_perception.ax_provider import AXProvider, NullAXProvider
from wechat_perception.errors import AXError, FrameError, PerceptionError
from wechat_perception.frame import Frame, FrameSource
from wechat_perception.geometry import box_center, box_contains_point, clamp_box
from wechat_perception.ocr_provider import OCRProvider
from wechat_perception.trace import MemoryTrace, TraceSink, trace_event
from wechat_perception.types import (
    Ask,
    Box,
    Ground,
    Layout,
    Observation,
    Result,
    Unread,
    WindowTarget,
    message_fingerprint,
)
from wechat_perception.vlm_provider import VLMConfig, VLMProvider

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

CHAT_ENTRANCE_QUERY = "左侧导航栏里的聊天按钮"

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
        vlm: VLMProvider | None = None,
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
        self.vlm = vlm
        # 引擎属性不能叫 ocr：那会和下面的 ocr() 方法同名
        self.ocr_engine = ocr if ocr is not None else OCRProvider()
        self.trace: TraceSink = trace if trace is not None else MemoryTrace()
        self._refresh = refresher if refresher is not None else target_module.refresh
        # 锁屏检查只在 macOS 上有意义；别的平台（跑测试）恒为未锁定
        if screen_locked is not None:
            self.screen_locked = screen_locked
        else:
            self.screen_locked = target_module.screen_locked if sys.platform == "darwin" else (lambda: False)

    @classmethod
    def with_env_vlm(cls, **kwargs: object) -> "Perceiver":
        """视觉模型兜底按环境变量 WX_PERCEPTION_VISION_* 配置；没配就不启用。"""
        config = VLMConfig.from_env()
        return cls(vlm=VLMProvider(config) if config is not None else None, **kwargs)  # type: ignore[arg-type]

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

    def _vlm_unavailable(self) -> str:
        return "没有配置视觉模型（环境变量 WX_PERCEPTION_VISION_BASE_URL / _API_KEY / _MODEL）"

    # ---- CV 档（界面树被微信收起来时的后路，2026-12-07 起） -------------------------------

    def cv_backend(self) -> WechatCvBackend | None:
        """截一帧交给 CV 后端（微信适配器包着通用元素化）。截不了图时返回 None。"""
        try:
            frame = self.frame()
        except FrameError:
            return None
        return WechatCvBackend(frame, self.ocr_engine)

    def snapshot_input_any(self) -> tuple[InputState, str]:
        """当前输入状态，树读得出用树，读不出掉 CV。来源一并返回（"ax"/"cv"）。"""
        idx = self.ax.index()
        state = snapshot.read_input_state(self.ax, idx)
        if state.chat_name is not None or state.value is not None:
            return state, "ax"
        cv = self.cv_backend()
        if cv is None:
            return state, "ax"
        return cv.input_state(), "cv"

    def snapshot_rows_any(self) -> list[SessionRow]:
        """会话行，树读得出用树，读不出掉 CV。"""
        idx = self.ax.index()
        rows = snapshot.read_session_rows(self.ax, idx)
        if rows:
            return rows
        cv = self.cv_backend()
        return cv.session_rows() if cv is not None else []

    # ---- 五个接口 -----------------------------------------------------------------------

    def layout(self) -> Result[Layout]:
        """各个区域在哪。来源是无障碍树；缺"聊天入口"且配了视觉模型时，用它补一个点。"""

        def body() -> Result[Layout]:
            self.refresh_target()
            idx = self.ax.index()
            layout = snapshot.read_layout(self.ax, idx)
            source = "ax"
            fallbacks: list[str] = []
            frame: Frame | None = None
            if layout.chat_main is None and layout.input_area is None and not layout.session_rows:
                # 树塌了：CV 档按固定比例重建布局
                cv = self.cv_backend()
                if cv is not None:
                    layout = cv.layout()
                    source = "cv"
                    fallbacks.append("cv:fallback")
            problems = validate.layout_problems(layout, self.target.bounds)
            if layout.chat_entrance is None and self.vlm is not None:
                frame = self.frame()
                window = self.target.bounds
                region: Box = (
                    window[0],
                    window[1],
                    window[0] + 0.30 * (window[2] - window[0]),
                    window[1] + 0.50 * (window[3] - window[1]),
                )
                grounded = self.vlm.ground(frame, region, CHAT_ENTRANCE_QUERY)
                if grounded.ok and grounded.data is not None:
                    point = grounded.data.points.get("target")
                    if point is not None and validate.is_valid_chat_entrance_point(point, window):
                        layout.chat_entrance = (point[0] - 8, point[1] - 8, point[0] + 8, point[1] + 8)
                        fallbacks.append("vlm:chat_entrance")
                        logger.info("聊天入口由视觉模型补出：%s", point)
            confidence = 1.0
            if fallbacks:
                confidence = 0.6
            if problems:
                confidence = min(confidence, 0.5)
            return Result(
                ok=True,
                data=layout,
                source=source,
                confidence=confidence,
                fallbacks=fallbacks,
                frame_id=frame.frame_id if frame is not None else "",
                detail={
                    "problems": problems,
                    "missing": validate.missing(
                        layout, ("searchBar", "chatEntrance", "messageInput", "header", "chatMain")
                    ),
                    "ax_nodes": idx.nodes,
                },
            )

        return self._measure("layout", body)

    def unread(self) -> Result[Unread]:
        """有没有未读。首选无障碍树给的未读条数（会话行标题里的"[N条]"），截图里的红色圆点只做交叉校验。"""

        def body() -> Result[Unread]:
            self.refresh_target()
            idx = self.ax.index()
            try:
                frame: Frame | None = self.frame()
            except FrameError:
                frame = None
            rows = snapshot.read_session_rows(self.ax, idx, frame)
            if not rows:
                return Result.failure("没有读到会话列表", source="ax")
            counted = [i for i, row in enumerate(rows) if row.unread]
            checked = [i for i, row in enumerate(rows) if row.badge is not None]
            dotted = [i for i, row in enumerate(rows) if row.badge is not None and row.badge.present]
            missing = [i for i in counted if i in checked and i not in dotted]
            only = [i for i in dotted if i not in counted]
            flagged = sorted(set(counted) | set(only))
            layout = snapshot.read_layout(self.ax, idx)
            entrance: bool | None = None
            if frame is not None and layout.chat_entrance is not None:
                try:
                    entrance = pixels.red_badge(frame.crop(layout.chat_entrance), scale=frame.scale_x).present
                except FrameError:
                    entrance = None
            # 有条数却没看到圆点，多半是列表正在滚动、行框落后于像素。连截两帧确认一下
            moving = False
            if missing and frame is not None:
                moving = self.frames.is_changing(self.target, layout.session_list or self.target.bounds)
            if flagged:
                by_count = bool(counted)
                # 条数是文字，最可靠；只有圆点没有条数时来源存疑（可能是头像上的红色图形），压低置信；
                # 没有截图、没法用圆点交叉校验时也略低
                confidence = (0.97 if checked else 0.9) if by_count else 0.5
                if missing and not moving:
                    confidence -= 0.15
                if only:
                    confidence -= 0.1
                data = Unread(
                    has_unread=True,
                    entrance_badged=entrance,
                    row_badges=[rows[i].frame for i in flagged],
                    total=sum(rows[i].unread or 0 for i in counted) if by_count else None,
                    dot_missing=missing,
                    dot_only=only,
                )
                source = "ax" if by_count else "pixel"
            else:
                data = Unread(has_unread=False, entrance_badged=entrance, row_badges=[], total=0)
                source = "ax"
                confidence = 0.95 if checked else 0.9
            return Result(
                ok=True,
                data=data,
                source=source,
                confidence=round(max(0.0, confidence), 2),
                fallbacks=["pixel:red_badge"] if checked else [],
                frame_id=frame.frame_id if frame is not None else "",
                detail={
                    "rows": len(rows),
                    "rows_checked": len(checked),
                    "unread_rows": len(counted),
                    "dot_rows": len(dotted),
                    "moving": moving,
                },
            )

        return self._measure("unread", body)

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

    def ground(self, target: str, *, region: Box | None = None) -> Result[Ground]:
        """某个东西在哪个点。先在无障碍树里按标题找，找不到才让视觉模型看图。"""

        def body() -> Result[Ground]:
            self.refresh_target()
            idx = self.ax.index()
            scope = clamp_box(region, self.target.bounds) if region is not None else self.target.bounds
            if scope is None:
                return Result.failure("给定区域不在窗口内")
            for element in idx.by_title(target):
                box = self.ax.frame(element)
                if box is None:
                    continue
                center = box_center(box)
                if box_contains_point(scope, center):
                    return Result(
                        ok=True,
                        data=Ground(points={"target": center}),
                        source="ax",
                        confidence=0.95,
                        detail={"box": [round(v, 1) for v in box]},
                    )
            if self.vlm is None:
                return Result.failure(
                    f"无障碍树里没有标题为「{target}」的元素；{self._vlm_unavailable()}", source="ax"
                )
            frame = self.frame()
            result = self.vlm.ground(frame, scope, target)
            result.fallbacks = ["ax"]
            return result

        return self._measure("ground", body)

    def ask(self, question: str, *, region: Box | None = None) -> Result[Ask]:
        """是非判定，只能由视觉模型回答。回答必须严格是 1 或 0。"""

        def body() -> Result[Ask]:
            self.refresh_target()
            if self.vlm is None:
                return Result.failure(self._vlm_unavailable())
            scope = clamp_box(region, self.target.bounds) if region is not None else self.target.bounds
            if scope is None:
                return Result.failure("给定区域不在窗口内")
            return self.vlm.ask(self.frame(), scope, question)

        return self._measure("ask", body)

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
            matched = snapshot.chat_name_matches(state.chat_name, name)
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
