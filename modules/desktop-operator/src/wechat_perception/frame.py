"""帧采集：把目标窗口截成一张带坐标换算的图，带短缓存，另提供区域差异度。

截图不置前、不激活目标窗口。默认交给"截图助手"——一个独占可执行文件的小程序，截完就把像素经管道交回来、随即退出；
本进程自己不碰截图接口。原因见 _capture_lease。像素原点在左上角；Frame.to_pixels / to_global 负责像素与全局逻辑点互转。
需要"录屏与系统录音"权限。
"""

from __future__ import annotations

import hashlib
import logging
import os
import select
import struct
import subprocess
import sys
import tempfile
import threading
import time
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path

import numpy as np

from wechat_perception.errors import FrameError
from wechat_perception.types import Box, Point, WindowTarget

logger = logging.getLogger(__name__)

DEFAULT_MAX_AGE_MS = 100
"""截图缓存时长，与识流一致。"""

SENT_IMAGE_MAX_SIDE = 900
"""发给视觉模型的图，长边不超过这个像素数。与识流一致。"""

CAPTURE_LOCK_NAME = "wechat-perception-capture.lock"
"""本进程直接截图时的独占锁，放在系统临时目录下的这个文件里。"""

HELPER_LOCK_NAME = "helper.lock"
"""截图助手按次加的锁，放在助手所在的目录里。"""

CAPTURE_WAIT_S = 12.0
"""等别的进程放掉截图的锁，最多等这么久。

12-10 网易云实弹：兜底路（主窗判空→抓备选窗）两连拍背靠背，第一抓超时被杀的
帮手要残留 ~10s（12-09 实证），壳服务又在 2 秒一轮地抢同一把锁——5s 等锁等不到，
直接 FrameError。12s 是 12-09 A/B 实证的绿线：抢不到就排队，慢而不败。"""

# 6 秒：16:28 实证（sample 助手）卡死在 SLSWindowListCreateImageProxying 的信号量上——
# replayd 里这个请求是「卡死」不是「慢」（杀掉重发一次 0.3s 就落地），陪死请求等满 12 秒
# 纯浪费。卡死概率不低（系统里别的截屏客户端抢路），所以超时从 12 降到 6、轮数 2 加到 3。
HELPER_TIMEOUT_S = 6.0
HELPER_ATTEMPTS = 3
HELPER_RETRY_SETTLE_S = 0.25
"""截图助手这么久还没退出就按失败处理。"""

HELPER_DIR_ENV = "WX_PERCEPTION_HELPER_DIR"
"""截图助手编到哪。不设就是 ~/Library/Caches/wechat-perception。"""

HELPER_HEADER = struct.Struct(">4sB3xIII")
"""截图助手输出的头：魔数、版本、3 个保留字节、宽、高、每行字节数。"""

CAPTURE_MODES = ("auto", "helper", "in-process")
"""auto：有助手用助手，编不了再本进程直接截；helper：只用助手，编不了就失败（常驻进程用）；in-process：本进程直接截。"""


def _rgba_context(width: int, height: int):
    import Quartz

    space = Quartz.CGColorSpaceCreateDeviceRGB()
    ctx = Quartz.CGBitmapContextCreate(
        None, width, height, 8, width * 4, space, Quartz.kCGImageAlphaPremultipliedLast
    )
    if ctx is None:
        raise FrameError("无法创建位图上下文")
    return ctx


def cg_image_to_rgba(image) -> np.ndarray:
    """把 CGImage 画进自建的上下文再读出，保证字节序固定为 RGBA8，行序为从上到下。"""
    import Quartz

    width = int(Quartz.CGImageGetWidth(image))
    height = int(Quartz.CGImageGetHeight(image))
    if width <= 1 or height <= 1:
        raise FrameError("图像尺寸无效")
    ctx = _rgba_context(width, height)
    Quartz.CGContextDrawImage(ctx, Quartz.CGRectMake(0, 0, width, height), image)
    data = Quartz.CGBitmapContextGetData(ctx)
    if data is None:
        raise FrameError("位图上下文没有数据")
    buf = data.as_buffer(width * height * 4)
    return np.frombuffer(buf, dtype=np.uint8).reshape((height, width, 4)).copy()


def _resized(image, max_side: int):
    """长边超过 max_side 时等比缩小。返回 (图像, 宽, 高)。"""
    import Quartz

    width = int(Quartz.CGImageGetWidth(image))
    height = int(Quartz.CGImageGetHeight(image))
    factor = min(1.0, max_side / float(max(width, height)))
    if factor >= 1.0:
        return image, width, height
    new_w = max(1, int(round(width * factor)))
    new_h = max(1, int(round(height * factor)))
    ctx = _rgba_context(new_w, new_h)
    Quartz.CGContextSetInterpolationQuality(ctx, Quartz.kCGInterpolationHigh)
    Quartz.CGContextDrawImage(ctx, Quartz.CGRectMake(0, 0, new_w, new_h), image)
    return Quartz.CGBitmapContextCreateImage(ctx), new_w, new_h


def cg_image_to_png_base64(image) -> str:
    import AppKit

    rep = AppKit.NSBitmapImageRep.alloc().initWithCGImage_(image)
    if rep is None:
        raise FrameError("无法把图像编码成 PNG")
    data = rep.representationUsingType_properties_(AppKit.NSBitmapImageFileTypePNG, {})
    if data is None:
        raise FrameError("无法把图像编码成 PNG")
    return str(data.base64EncodedStringWithOptions_(0))


def diff_ratio(a: np.ndarray, b: np.ndarray, *, tol: int = 24) -> float:
    """两张同尺寸 RGBA 图的差异像素占比（0 到 1）。任一颜色通道相差超过 tol 即算差异。"""
    if a.shape != b.shape:
        return 1.0
    d = np.abs(a[..., :3].astype(np.int16) - b[..., :3].astype(np.int16)).max(axis=2)
    return float((d > tol).mean())


def _cg_image_from_rgba(rgba: np.ndarray):
    """把现成的像素包成一张 CGImage（截图助手给的是像素，本机文字识别要的是图）。"""
    import Quartz

    height, width = rgba.shape[0], rgba.shape[1]
    data = Quartz.NSData.dataWithBytes_length_(rgba.tobytes(), width * height * 4)
    provider = Quartz.CGDataProviderCreateWithCFData(data)
    image = Quartz.CGImageCreate(
        width, height, 8, 32, width * 4, Quartz.CGColorSpaceCreateDeviceRGB(),
        Quartz.kCGImageAlphaPremultipliedLast | Quartz.kCGBitmapByteOrderDefault, provider, None, False, Quartz.kCGRenderingIntentDefault,
    )
    if image is None:
        raise FrameError("无法把截到的像素包装成图像")
    return image


@dataclass
class Frame:
    """一帧窗口截图。rgba 是 (高, 宽, 4) 的 uint8：本进程截的图第一次用到时才从 CGImage 转换，助手给的本來就是像素。"""

    frame_id: str
    captured_at: float
    target: WindowTarget
    width: int
    height: int
    cg_image: object | None = None
    rgba: np.ndarray | None = field(default=None, repr=False)
    how: str = "in-process"
    """这一帧怎么来的：helper（截图助手）或 in-process（本进程直接调系统接口）。"""

    @property
    def scale_x(self) -> float:
        return self.width / max(1e-6, self.target.width)

    @property
    def scale_y(self) -> float:
        return self.height / max(1e-6, self.target.height)

    def pixels(self) -> np.ndarray:
        if self.rgba is None:
            if self.cg_image is None:
                raise FrameError("这一帧没有图像数据")
            self.rgba = cg_image_to_rgba(self.cg_image)
        return self.rgba

    def as_cg_image(self):
        """这一帧的 CGImage。本进程截的本来就有；助手给的是像素，第一次要图时才包一张。"""
        if self.cg_image is None:
            self.cg_image = _cg_image_from_rgba(self.pixels())
        return self.cg_image

    def to_pixels(self, box: Box) -> tuple[int, int, int, int]:
        """全局逻辑点的框 → 像素框 (left, top, right, bottom)，右下为开区间，裁到图内。"""
        origin_x, origin_y = self.target.bounds[0], self.target.bounds[1]
        left = int(round((box[0] - origin_x) * self.scale_x))
        top = int(round((box[1] - origin_y) * self.scale_y))
        right = int(round((box[2] - origin_x) * self.scale_x))
        bottom = int(round((box[3] - origin_y) * self.scale_y))
        left, top = max(0, left), max(0, top)
        right, bottom = min(self.width, right), min(self.height, bottom)
        if right <= left or bottom <= top:
            raise FrameError("区域不在窗口截图内")
        return (left, top, right, bottom)

    def to_global(self, px: float, py: float) -> Point:
        """截图像素 → 全局逻辑点。"""
        return (
            px / self.scale_x + self.target.bounds[0],
            py / self.scale_y + self.target.bounds[1],
        )

    def normalized_to_global(self, box: Box, nx: float, ny: float, *, scale: float = 1000.0) -> Point:
        """视觉模型给的千分比坐标（相对 box 这个区域）→ 全局逻辑点。缩放比例在换算里自然抵消。"""
        left, top, right, bottom = self.to_pixels(box)
        px = left + (nx / scale) * (right - left)
        py = top + (ny / scale) * (bottom - top)
        return self.to_global(px, py)

    def crop(self, box: Box) -> np.ndarray:
        """按全局框裁出一块 (高, 宽, 4) 的像素。"""
        left, top, right, bottom = self.to_pixels(box)
        return self.pixels()[top:bottom, left:right]

    def crop_cg(self, box: Box):
        """按全局框裁出一块 CGImage，供本机文字识别用。"""
        left, top, right, bottom = self.to_pixels(box)
        import Quartz

        image = Quartz.CGImageCreateWithImageInRect(
            self.as_cg_image(), Quartz.CGRectMake(left, top, right - left, bottom - top)
        )
        if image is None:
            raise FrameError("裁剪失败")
        return image

    def crop_png_base64(self, box: Box, *, max_side: int = SENT_IMAGE_MAX_SIDE) -> tuple[str, int, int]:
        """按全局框裁剪、缩小、编码，返回 (PNG 的 base64, 宽, 高)。发给视觉模型用。"""
        image, width, height = _resized(self.crop_cg(box), max_side)
        return cg_image_to_png_base64(image), width, height


_lease_guard = threading.Lock()
_lease_fh = None
"""本进程直接截图时的独占租约。拿到后一直持有到进程退出，由系统回收。"""


@contextmanager
def _file_lock(path: str, *, wait_s: float, busy: str) -> Iterator[None]:
    """按次加的文件锁：进去时拿，出来时放；等不到就带着 busy 这句话失败。没有 fcntl 的平台直接放行。"""
    try:
        import fcntl
    except ImportError:
        yield
        return
    try:
        fh = open(path, "a+")
    except OSError as exc:
        raise FrameError(f"拿不到截图的锁（{path}）：{exc}") from None
    deadline = time.monotonic() + wait_s
    try:
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise FrameError(busy) from None
                time.sleep(0.05)
        yield
    finally:
        fh.close()


@contextmanager
def _capture_lease(*, lock_path: str | None = None, wait_s: float = CAPTURE_WAIT_S) -> Iterator[None]:
    """本进程直接截图时的进程级独占租约：先拿到的进程一直持有到退出，后来的进程等一小会儿，等不到就带着原因失败。

    实测（macOS 26.4.1）在这台机器上 CGWindowListCreateImage 被转给 replayd 代做，replayd 按**可执行文件的路径**认客户端：
    同一个可执行文件的两个进程只要都截过图，就会互相把对方的连接踢掉、各自自动重连，直到其中一个退出；后截的那个每次都要
    卡满 30 秒才返回失败。不同可执行文件的进程之间没事。所以同一个解释器跑出来的进程（比如常驻服务和一次性的命令）
    不能各截各的，这就是这把锁的用处；想彻底绕开它就用截图助手（见 helper_root）。
    """
    global _lease_fh
    if _lease_fh is not None:
        yield
        return
    try:
        import fcntl
    except ImportError:
        yield
        return
    with _lease_guard:
        if _lease_fh is None:
            fh = open(lock_path or os.path.join(tempfile.gettempdir(), CAPTURE_LOCK_NAME), "a+")
            deadline = time.monotonic() + wait_s
            while True:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        fh.close()
                        raise FrameError(
                            "本进程不再直接截图：同一个解释器的另一个进程正在截图（比如常驻的监听）。"
                            "两边都截的话每次都要卡 30 秒；想让两边并存，给常驻的那个用截图助手"
                        ) from None
                    time.sleep(0.05)
            _lease_fh = fh  # 故意不释放
    yield


def _capture_window(window_id: int):
    """本进程直接调系统的截图接口。常驻的进程不要走这里，见 _capture_lease。"""
    import Quartz

    if not Quartz.CGPreflightScreenCaptureAccess():
        raise FrameError("没有录屏权限：在“系统设置 → 隐私与安全性 → 录屏与系统录音”里允许运行本模块的程序")
    with _capture_lease(), warnings.catch_warnings():
        # CGWindowListCreateImage 自 macOS 15 的 SDK 起标为废弃（建议改用 ScreenCaptureKit），但 pyobjc 仍可调，26.x 上可用。
        warnings.simplefilter("ignore", DeprecationWarning)
        image = Quartz.CGWindowListCreateImage(
            Quartz.CGRectNull,
            Quartz.kCGWindowListOptionIncludingWindow,
            window_id,
            Quartz.kCGWindowImageBoundsIgnoreFraming | Quartz.kCGWindowImageBestResolution,
        )
    if image is None:
        raise FrameError("窗口截图失败：窗口可能已最小化或隐藏")
    return image


# ---- 截图助手 ---------------------------------------------------------------------------
#
# 一个自己独占可执行文件的小程序（native/capture.c）：截一个窗口，把像素写到标准输出，随即退出。它不会和任何
# python 进程互踢（路径不同），也不在 python 进程里留下截图连接，所以常驻进程用它截图就不再有上面那个 30 秒的问题。
# 第一次用到时用系统的命令行工具编译，编到用户缓存目录。


def helper_root() -> Path:
    custom = os.environ.get(HELPER_DIR_ENV)
    if custom:
        return Path(custom)
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "wechat-perception"
    return Path(tempfile.gettempdir()) / f"wechat-perception-{os.getuid()}"


def helper_source() -> Path:
    return Path(__file__).with_name("native") / "capture.m"


def helper_path(source: Path | None = None, *, role: str = "") -> Path:
    """助手的可执行文件路径。名字里带源码的指纹：源码一改就是另一个文件，旧的不影响正在用它的进程。

    role 非空时是另一个可执行路径（capture-<指纹>-<role>）：系统对并发截图按可执行
    路径配对，同路径撞上就互卡 ~30 秒（replayd 实证）；给高频路和低频路各发一个名字，
    永不配对。"""
    src = source if source is not None else helper_source()
    digest = hashlib.sha256(src.read_bytes()).hexdigest()[:12]
    return helper_root() / (f"capture-{digest}-{role}" if role else f"capture-{digest}")


def helper_available(*, role: str = "") -> bool:
    try:
        return os.access(helper_path(role=role), os.X_OK)
    except OSError:
        return False


def build_helper(*, runner=subprocess.run, selector=subprocess.run, role: str = "") -> Path | None:
    """编译截图助手，返回可执行文件的路径。编不了就返回 None，不抛。

    先问 xcode-select 有没有命令行工具：没有的时候直接调 cc，系统的垫片会弹出"要不要安装"的窗口。
    """
    try:
        source = helper_source()
        if not source.is_file():
            return None
        if selector(["/usr/bin/xcode-select", "-p"], capture_output=True, timeout=10).returncode != 0:
            return None
        target = helper_path(source, role=role)
        target.parent.mkdir(parents=True, exist_ok=True)
        staging = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        if source.suffix == ".m":
            # ObjC：矩形快道走 ScreenCaptureKit（12-09），其余框架同前
            command = [
                "/usr/bin/cc", "-O2", "-fobjc-arc", "-mmacosx-version-min=14.0", "-Wno-deprecated-declarations",
                "-framework", "Foundation", "-framework", "AppKit", "-framework", "ScreenCaptureKit",
                "-framework", "CoreGraphics", "-framework", "CoreFoundation",
                "-framework", "CoreMedia", "-framework", "CoreVideo",
                "-o", str(staging), str(source),
            ]
        else:
            command = [
                "/usr/bin/cc", "-O2", "-std=c11", "-mmacosx-version-min=14.0", "-Wno-deprecated-declarations",
                "-framework", "CoreGraphics", "-framework", "CoreFoundation", "-o", str(staging), str(source),
            ]
        proc = runner(command, capture_output=True, timeout=120)
        if proc.returncode != 0 or not staging.is_file():
            staging.unlink(missing_ok=True)
            logger.warning("截图助手编译失败（返回 %s）：%s", proc.returncode, proc.stderr.decode("utf-8", "replace")[-400:])
            return None
        os.chmod(staging, 0o755)
        os.replace(staging, target)
        # 清旧指纹的助手（别的进程下次用到会自动重编，删是安全的）；同指纹的其他
        # 角色副本留着——那是别的路（高频轮询/操作流）正在用的可执行路径
        digest_prefix = f"capture-{hashlib.sha256(source.read_bytes()).hexdigest()[:12]}"
        for old in target.parent.glob("capture-*"):
            if old == target or old.name.startswith(digest_prefix):
                continue
            old.unlink(missing_ok=True)
        return target
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("截图助手没编成：%s", exc)
        return None


def ensure_helper(*, role: str = "") -> Path | None:
    """助手在就用，不在就编。编不了返回 None。"""
    if helper_available(role=role):
        return helper_path(role=role)
    return build_helper(role=role)


def helper_lock_path(role: str = "") -> Path:
    """助手的按次锁。不同角色的助手是不同可执行路径，可以真并发，所以各用各的锁。"""
    return helper_root() / (f"helper-{role}.lock" if role else HELPER_LOCK_NAME)


def decode_helper_output(data: bytes) -> tuple[np.ndarray, int, int]:
    """把助手的输出解成 (像素, 宽, 高)。像素是 (高, 宽, 4) 的 uint8，行从上到下。"""
    if len(data) < HELPER_HEADER.size:
        raise FrameError("截图助手没有返回数据")
    magic, version, width, height, stride = HELPER_HEADER.unpack_from(data)
    if magic != b"WXCG" or version != 1:
        raise FrameError("截图助手返回的格式不对")
    if width < 2 or height < 2 or stride < width * 4 or stride % 4:
        raise FrameError("截图助手返回的尺寸无效")
    expected = stride * height
    if len(data) - HELPER_HEADER.size < expected:
        raise FrameError("截图助手返回的像素不完整")
    rows = np.frombuffer(data, dtype=np.uint8, count=expected, offset=HELPER_HEADER.size).reshape((height, stride // 4, 4))
    return np.ascontiguousarray(rows[:, :width]), width, height


HELPER_NO_PERMISSION = "没有录屏权限：在“系统设置 → 隐私与安全性 → 录屏与系统录音”里允许运行本模块的程序"
HELPER_UNAVAILABLE = "截图助手不可用：需要系统的命令行工具来编译它（xcode-select --install），或者改用本进程直接截图"
_HELPER_ERRORS = {
    2: "截图助手的调用参数不对",
    3: HELPER_NO_PERMISSION,
    4: "窗口截图失败：窗口可能已最小化或隐藏",
    5: "截图助手内存不够",
}


# 常驻流（SCStream daemon）快道已删：macOS 26 的「绕过系统无痕浏览窗口选择器」
# 授权对每次 daemon 拉起都重新征询（12-09 实证连弹三次），弹窗期间系统挡住一切
# 截屏，连锁造成三连贴事故。常驻的是下面这个"单帧"进程：用的是和单发版完全一样
# 的一次性截图接口（同权限模型、不多弹窗），只是进程不退——根治 12-09 深夜定案的
# 「单发截图进程死后 replayd 会话残留 ~10 秒、下一次同路径截图陪僵尸等」的自碰撞。


def _capture_window_via_helper(
    spec: str, *, helper: Path | None = None, runner=subprocess.run, lock_path: str | None = None, wait_s: float = CAPTURE_WAIT_S,
) -> tuple[np.ndarray, int, int]:
    """让截图助手截一个窗口（"窗口id"）或屏幕矩形（"rect:X,Y,W,H"），返回 (像素, 宽, 高)。
    助手是同一个可执行文件，同时跑两个会互踢，所以按次加锁。"""
    path = helper if helper is not None else ensure_helper()
    if path is None:
        raise FrameError(HELPER_UNAVAILABLE)
    path.parent.mkdir(parents=True, exist_ok=True)
    # 卡死就杀掉重发：16:28 sample 实证请求卡死在 replayd 代理的信号量上，重发一次
    # 通常立刻落地（0.3s）——所以超时设短、轮数设多，别陪一个死请求等满全程。
    # 14:21 FTZ 轮（三轮读回各 12.4s）就是这个病。
    last_timeout: Exception | None = None
    import logging
    import time as _time

    _t0 = _time.perf_counter()
    _lock_wait = 0.0
    _runs: list[float] = []
    for attempt in range(HELPER_ATTEMPTS):
        if attempt:
            _time.sleep(HELPER_RETRY_SETTLE_S)
        _lock_at = _time.perf_counter()
        with _file_lock(lock_path or str(path.parent / HELPER_LOCK_NAME), wait_s=wait_s, busy="另一个进程正在用截图助手，本进程等不到它"):
            _lock_wait += _time.perf_counter() - _lock_at
            try:
                _run_at = _time.perf_counter()
                proc = runner([str(path), spec], capture_output=True, timeout=HELPER_TIMEOUT_S)
                _runs.append(round(_time.perf_counter() - _run_at, 2))
                last_timeout = None
                break
            except subprocess.TimeoutExpired as exc:
                _runs.append(round(_time.perf_counter() - _run_at, 2))
                last_timeout = exc
            except (OSError, subprocess.SubprocessError) as exc:
                raise FrameError(f"截图助手跑不起来：{exc}") from None
    if _time.perf_counter() - _t0 > 1.0:
        # 秒表（12-09 治单次发送中途卡顿）：慢在「等锁」（有人在抢助手）还是「助手本身」
        # （系统截图服务排队），两种病两个方子，账要分开记。
        logging.getLogger(__name__).warning(
            "截图慢：总 %.1fs = 等锁 %.1fs + 助手 %s", _time.perf_counter() - _t0, _lock_wait, _runs)
    if last_timeout is not None:
        raise FrameError(f"截图助手 {HELPER_TIMEOUT_S:.0f} 秒内没有返回") from last_timeout
    if proc.returncode != 0:
        message = _HELPER_ERRORS.get(proc.returncode, f"截图助手异常退出（返回 {proc.returncode}）")
        detail = proc.stderr.decode("utf-8", "replace").strip()
        raise FrameError(f"{message}：{detail}" if proc.returncode not in _HELPER_ERRORS and detail else message)
    return decode_helper_output(proc.stdout)


RESIDENT_DISABLE_ENV = "DESKOP_RESIDENT_CAPTURE"
"""常驻截图进程的总开关。设 0 关掉（诊断/测试用），不设就是开着。"""

RESIDENT_TIMEOUT_S = 6.0
"""常驻进程单次回包的上限：正常 9-53ms，给 SC 慢路（三轮预算 ~4.2s）留余量。
超了就当这个进程坏了，杀掉重拉一次。"""


def resident_source() -> Path:
    return Path(__file__).with_name("native") / "capture_resident.m"


def resident_path() -> Path:
    """常驻进程的可执行路径。名字带源码指纹：源码一改就是另一个文件，旧进程不影响新代码。"""
    digest = hashlib.sha256(resident_source().read_bytes()).hexdigest()[:12]
    return helper_root() / f"capture-resident-{digest}"


def build_resident(*, runner=subprocess.run, selector=subprocess.run) -> Path | None:
    """编译常驻截图进程，返回可执行文件路径。编不了返回 None，不抛。

    编译参数与单发助手一致；不做旧指纹清理——单发助手和常驻进程是并存的两个
    二进制，互不删。"""
    try:
        source = resident_source()
        if not source.is_file() or source.suffix != ".m":
            return None
        if selector(["/usr/bin/xcode-select", "-p"], capture_output=True, timeout=10).returncode != 0:
            return None
        target = resident_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        staging = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        command = [
            "/usr/bin/cc", "-O2", "-fobjc-arc", "-mmacosx-version-min=14.0", "-Wno-deprecated-declarations",
            "-framework", "Foundation", "-framework", "AppKit", "-framework", "ScreenCaptureKit",
            "-framework", "CoreGraphics", "-framework", "CoreFoundation",
            "-framework", "CoreMedia", "-framework", "CoreVideo",
            "-o", str(staging), str(source),
        ]
        proc = runner(command, capture_output=True, timeout=120)
        if proc.returncode != 0 or not staging.is_file():
            staging.unlink(missing_ok=True)
            logger.warning("常驻截图进程编译失败（返回 %s）：%s", proc.returncode, proc.stderr.decode("utf-8", "replace")[-400:])
            return None
        os.chmod(staging, 0o755)
        os.replace(staging, target)
        return target
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("常驻截图进程没编成：%s", exc)
        return None


class _ResidentRestart(Exception):
    """传输层坏了（超时/断流/头不认识）：杀掉常驻进程重拉一次再试；
    再坏就抛 FrameError，让调用方落回单发助手路。"""


class _ResidentCapture:
    """常驻截图进程的客户端：第一次用时拉起，之后每张帧走 stdin 请求。

    失败语义：传输层坏（_ResidentRestart）杀掉重拉一次，两轮都坏才放弃；
    请求本身没截到（WXER 回包）直接 FrameError——单发路截同一个东西也会以
    同样的方式失败，不值得再花一次尝试。进程孤儿自灭：父进程死了 stdin 就关，
    助手 fgets 到 NULL 自己退出。"""

    def __init__(self, *, timeout_s: float = RESIDENT_TIMEOUT_S) -> None:
        self._timeout_s = timeout_s
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None

    def capture(self, spec: str) -> tuple[np.ndarray, int, int]:
        if os.environ.get(RESIDENT_DISABLE_ENV) == "0":
            raise FrameError("常驻截图进程被关闭（DESKOP_RESIDENT_CAPTURE=0）")
        last: Exception | None = None
        with self._lock:
            for _ in range(2):
                proc = self._ensure()
                if proc is None:
                    raise FrameError("常驻截图进程不可用（编译不了）")
                try:
                    return self._roundtrip(proc, spec)
                except _ResidentRestart as exc:
                    last = exc
                    self._kill()
            raise FrameError(f"常驻截图进程连续两轮没成：{last}") from last

    def _ensure(self) -> subprocess.Popen | None:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        path = resident_path()
        if not os.access(path, os.X_OK) and build_resident() is None:
            return None
        self._proc = subprocess.Popen(
            [str(path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        return self._proc

    def _kill(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass

    def _roundtrip(self, proc: subprocess.Popen, spec: str) -> tuple[np.ndarray, int, int]:
        stdin, stdout = proc.stdin, proc.stdout
        if stdin is None or stdout is None:
            raise _ResidentRestart("管道没接上")
        deadline = time.monotonic() + self._timeout_s
        try:
            stdin.write(f"{spec}\n".encode())
            stdin.flush()
        except (OSError, ValueError):
            raise _ResidentRestart("请求写不进去") from None
        header = self._read_exact(stdout.fileno(), HELPER_HEADER.size, deadline)
        magic = header[:4]
        if magic == b"WXER":
            raise FrameError("常驻截图进程没截到：窗口可能已最小化或矩形不在屏上")
        if magic != b"WXCG":
            raise _ResidentRestart(f"返回的头不认识（{magic!r}）")
        _, version, width, height, stride = HELPER_HEADER.unpack_from(header)
        if version != 1 or width < 2 or height < 2 or stride < width * 4 or stride % 4:
            raise FrameError("常驻截图进程返回的尺寸无效")
        body = self._read_exact(stdout.fileno(), stride * height, deadline)
        rows = np.frombuffer(body, dtype=np.uint8).reshape((height, stride // 4, 4))
        return np.ascontiguousarray(rows[:, :width]), width, height

    def _read_exact(self, fd: int, n: int, deadline: float) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            remain = deadline - time.monotonic()
            if remain <= 0:
                raise _ResidentRestart(f"{self._timeout_s:.0f} 秒没等到回包")
            ready, _, _ = select.select([fd], [], [], remain)
            if not ready:
                raise _ResidentRestart(f"{self._timeout_s:.0f} 秒没等到回包")
            chunk = os.read(fd, n - len(buf))
            if not chunk:
                raise _ResidentRestart("进程把输出关了")
            buf += chunk
        return bytes(buf)


_RESIDENT = _ResidentCapture()
"""模块级单例：整个进程共用一个常驻截图进程，会话不散场。"""


def _cg_image_size(image) -> tuple[int, int]:
    import Quartz

    return int(Quartz.CGImageGetWidth(image)), int(Quartz.CGImageGetHeight(image))


def _capture_region_inprocess(bounds: Box):
    """本进程直接按屏幕矩形截（CGWindowListCreateImage 合成区域上所有在屏窗口）。

    常驻进程别常用这条路（见 _capture_lease 的 30 秒互踢），它是 helper 不可用时的兜底：
    截图模式一旦掉进 in-process 就回不去了，矩形截取不能因此变成永远失败。"""
    import Quartz

    if not Quartz.CGPreflightScreenCaptureAccess():
        raise FrameError(HELPER_NO_PERMISSION)
    l, t, r, b = bounds
    with _capture_lease(), warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        image = Quartz.CGWindowListCreateImage(
            Quartz.CGRectMake(float(l), float(t), float(r) - float(l), float(b) - float(t)),
            Quartz.kCGWindowListOptionOnScreenOnly,
            Quartz.kCGNullWindowID,
            Quartz.kCGWindowImageBoundsIgnoreFraming | Quartz.kCGWindowImageBestResolution,
        )
    if image is None:
        raise FrameError("区域截图失败：矩形可能不在任何屏幕上")
    return image


class FrameSource:
    """截帧并做短缓存。同一个窗口、同一个几何、在时限内的帧直接复用。

    capture 是截图的办法：auto（默认，有助手用助手）、helper（只用助手，常驻的进程用这个）、in-process（本进程直接截）。
    """

    def __init__(self, *, max_age_ms: int = DEFAULT_MAX_AGE_MS, capture: str = "auto") -> None:
        if capture not in CAPTURE_MODES:
            raise ValueError(f"不认识的截图办法：{capture}")
        self._max_age_ms = max_age_ms
        self._capture = capture
        self._mode = ""
        """实际走的路，第一次截图时定下来。"""
        self._last: Frame | None = None
        self._seq = 0

    @property
    def last(self) -> Frame | None:
        return self._last

    @property
    def mode(self) -> str:
        """实际怎么截图：helper 或 in-process。还没截过时说的是打算怎么办。"""
        if self._mode:
            return self._mode
        if self._capture == "in-process":
            return "in-process"
        return "helper"

    def describe(self) -> dict[str, object]:
        """给外部看的样子：配的是哪种、实际走哪条、助手编出来没有。"""
        try:
            resident_built = os.access(resident_path(), os.X_OK)
        except OSError:
            resident_built = False
        return {"capture": self._capture, "mode": self.mode, "helper": str(helper_path()),
                "helper_built": helper_available(), "resident_built": resident_built}

    def _grab(self, window_id: int) -> tuple[np.ndarray | None, object | None]:
        """截一张，返回 (像素, CGImage)，二者必有其一。auto 下编不出助手就退回本进程直接截，之后不再试。"""
        if self._capture != "in-process" and self._mode != "in-process":
            # 常驻进程优先：一个会话不散场，单发版"陪自己上一发僵尸"的自碰撞不存在
            # （2026-12-09 定案）。它坏了/没编出来就原样落回单发助手，权限模型一样。
            try:
                rgba, _, _ = _RESIDENT.capture(f"win:{int(window_id)}")
                self._mode = "helper"
                return rgba, None
            except FrameError:
                pass
            helper = ensure_helper()
            if helper is not None:
                self._mode = "helper"
                rgba, _, _ = _capture_window_via_helper(str(window_id), helper=helper)
                return rgba, None
            if self._capture == "helper":
                raise FrameError(HELPER_UNAVAILABLE)
        self._mode = "in-process"
        return None, _capture_window(window_id)

    def capture(self, target: WindowTarget, *, max_age_ms: int | None = None, force: bool = False) -> Frame:
        limit = self._max_age_ms if max_age_ms is None else max_age_ms
        last = self._last
        now = time.monotonic()
        if (
            not force
            and last is not None
            and last.target.window_id == target.window_id
            and last.target.geometry == target.geometry
            and (now - last.captured_at) * 1000.0 <= limit
        ):
            return last
        rgba, image = self._grab(target.window_id)
        if image is not None:
            width, height = _cg_image_size(image)
        else:
            height, width = rgba.shape[0], rgba.shape[1]  # type: ignore[union-attr]
        if width <= 1 or height <= 1:
            raise FrameError("窗口截图尺寸无效：窗口可能已最小化")
        # 缩放比以实际图像为准
        actual = replace(target, scale=width / max(1e-6, target.width))
        self._seq += 1
        frame = Frame(
            frame_id=f"{time.time_ns() // 1_000_000:x}-{self._seq:x}",
            captured_at=now,
            target=actual,
            width=width,
            height=height,
            cg_image=image,
            rgba=rgba,
            how=self._mode,
        )
        self._last = frame
        return frame

    def capture_region(self, bounds: Box, *, fresh: bool = False) -> Frame:
        """按屏幕矩形截一帧（全局逻辑点，图里合成该区域上所有在屏窗口）。优先截图助手。

        微信 4.2 的搜索下拉是独立悬浮窗：按窗口 id 截主窗看不见它，壳的窗口清单又
        不给多数窗口吐在屏标记（按窗口找悬浮窗不靠谱）；全屏矩形里它就在。这帧不进
        短缓存——_last 是窗口帧的，区域帧不和它混。截图模式掉进 in-process 时走
        本进程直截兜底，矩形截取不能因为模式锁死而永远失败。

        区域帧走独立角色（"-region"）的助手二进制和锁：搜索切换一轮要用 3-6 张区域
        帧，和高频轮询的主路径分道走，replayd 按可执行路径配对就永远配不上——同名
        并发一撞就是 30 秒互卡（2026-12-08 深夜实测：李四切换一轮吃 8-10 秒卡顿）。
        区域帧同样优先走常驻进程（12-09：它连角色都不用分——一个会话永不散场就
        永不配对）；fresh 参数保留（动作后的核验将来仍要强拍新帧的语义锚点）。"""
        l, t, r, b = bounds
        rgba = None
        image = None
        if self._capture != "in-process" and self._mode != "in-process":
            # 常驻进程优先（理由同 _grab）；坏了原样落回单发区域助手。
            try:
                rgba, _, _ = _RESIDENT.capture(f"rect:{l:.1f},{t:.1f},{r - l:.1f},{b - t:.1f}")
                self._mode = "helper"
            except FrameError:
                rgba = None
            if rgba is None:
                helper = ensure_helper(role="region")
                if helper is not None:
                    self._mode = "helper"
                    rgba, _, _ = _capture_window_via_helper(
                        f"rect:{l:.1f},{t:.1f},{r - l:.1f},{b - t:.1f}", helper=helper,
                        lock_path=str(helper_lock_path("region")))
                elif self._capture == "helper":
                    raise FrameError(HELPER_UNAVAILABLE)
        if rgba is None:
            self._mode = "in-process"
            image = _capture_region_inprocess(bounds)
            width, height = _cg_image_size(image)
        else:
            height, width = rgba.shape[0], rgba.shape[1]
        if width <= 1 or height <= 1:
            raise FrameError("区域截图尺寸无效")
        target = WindowTarget(pid=0, bundle_id="", app_name="", window_id=0, title="屏幕区域",
                              bounds=(float(l), float(t), float(r), float(b)),
                              scale=width / max(1e-6, float(r) - float(l)), on_screen=True)
        self._seq += 1
        return Frame(
            frame_id=f"{time.time_ns() // 1_000_000:x}-{self._seq:x}",
            captured_at=time.monotonic(),
            target=target,
            width=width,
            height=height,
            cg_image=image,
            rgba=rgba,
            how=self._mode,
        )

    def region_changed(self, target: WindowTarget, region: Box, *, threshold: float = 0.002) -> bool:
        """强制截一张新帧，和上一帧比这个区域。差异像素占比超过 threshold（默认千分之二）算变了。"""
        previous = self._last
        current = self.capture(target, force=True)
        if previous is None or previous.target.geometry != current.geometry:
            return True
        return diff_ratio(previous.crop(region), current.crop(region)) > threshold

    def is_changing(self, target: WindowTarget, region: Box, *, gap_ms: int = 50, threshold: float = 0.002) -> bool:
        """这块区域此刻是不是正在变（列表在滚动、窗口在动）。连截两帧隔 gap_ms 比一比；截不到按"在变"处理。

        界面在动的时候，无障碍树给的行框和截图里的像素会错开：实测锁屏动画进行到一半时错开约 14 点。
        """
        try:
            before = self.capture(target, force=True).crop(region)
            time.sleep(gap_ms / 1000.0)
            after = self.capture(target, force=True).crop(region)
        except FrameError:
            return True
        if before.shape != after.shape:
            return True
        return diff_ratio(before, after) > threshold
