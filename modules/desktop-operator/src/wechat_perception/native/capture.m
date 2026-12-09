/*
 * 截图助手：截一个窗口或屏幕矩形，把原始像素写到标准输出，然后立刻退出。
 *
 * 为什么要有它：python 进程自己截图会留连接，和之后任何用同一个 python 的进程互踢
 * （见 frame.py）。截图交给这个独占可执行文件的小程序：截完就退，不留连接。
 *
 * 走哪条链路（12-09 定的）：矩形优先走 ScreenCaptureKit 的一次性截图——macOS 26 上
 * 老接口 CGWindowListCreateImage 每拍一张都转给 replayd 代理，机器上别的截屏客户端
 * 一忙，请求会整段卡死（sample 实证：卡在 SLSWindowListCreateImageProxying 的信号量
 * 上，杀掉重发一次 0.3s 就落地）。SC 的一次性接口不排这个队：实测同屏同矩形
 * CG 5.2s/3.0s 卡死，SC 0.03s/0.05s，且同为原生 2x（2572x1650）。
 * SC 不行（接口不可用/超时 2.5s/返回失败）就落回 CG 老路；按窗口 id 截保持 CG
 * ——那条语义是连被遮挡的窗口也照拍，SC 给不了。
 *
 * 曾经有过常驻流模式（daemon，每屏一条 SCStream + socket 应答）：快但 macOS 26 的
 * "绕过系统无痕浏览窗口选择器"授权对每次 daemon 拉起都重新征询（12-09 实证连弹三次），
 * 弹窗期间系统挡住一切截屏，连锁造成三连贴事故。已整个删除；授权持久化搞清楚之前
 * 不再回来，速度走"少拍帧"。
 *
 * 用法：capture WINDOW_ID | capture rect:X,Y,W,H
 * 标准输出（二进制）：20 字节的头，然后是像素
 *   头：魔数 "WXCG"、版本 1、3 个保留字节 0、宽、高、每行字节数（各 4 字节，大端）
 *   像素：RGBA8（预乘 alpha），行从上到下，行内从左到右，行尾可能有填充
 * 退出码：0 成功；2 用法不对；3 没有录屏权限；4 截图失败；5 内存不够
 */

#import <Foundation/Foundation.h>
#import <AppKit/AppKit.h>
#import <ScreenCaptureKit/ScreenCaptureKit.h>
#import <CoreGraphics/CoreGraphics.h>
#import <errno.h>
#import <stdint.h>
#import <stdio.h>
#import <stdlib.h>
#import <string.h>
#import <unistd.h>
#import <signal.h>

static int write_all(int fd, const void *buffer, size_t length) {
    const unsigned char *p = (const unsigned char *)buffer;
    while (length > 0) {
        ssize_t written = write(fd, p, length);
        if (written < 0) {
            if (errno == EINTR) continue;
            return 0;
        }
        p += written;
        length -= (size_t)written;
    }
    return 1;
}

static void put_u32(unsigned char *p, uint32_t value) {
    p[0] = (unsigned char)(value >> 24);
    p[1] = (unsigned char)(value >> 16);
    p[2] = (unsigned char)(value >> 8);
    p[3] = (unsigned char)value;
}

/* SC 单次等待：正常几十毫秒；1.2 秒还没回就当这一轮败了，换下轮。 */
static const double SC_TIMEOUT_S = 1.2;
/* SC 总共试几轮、轮间隔：并发撞车（两个进程同时 SC 会双双卡住，实测）时快速
 * 让位再试，通常一两轮内拿到。全败就退出 4，让上层整帧重试——绝不落回 CG：
 * CG 在并发下是 30 秒级互卡的大病（replayd 实证），不能当兜底。 */
static const int SC_ATTEMPTS = 3;
static const double SC_RETRY_SETTLE_S = 0.3;
/* 全程预算：3 轮 ×（1.2s 等待 + 0.3s 换气）≈ 4.5s，留余量给进程收尾，
 * 别撞外层 python 的 6s 刀（撞上就是白等一整轮）。 */
static const double SC_OVERALL_BUDGET_S = 4.2;

/* SC 试过且全败（并发撞车）：上层快速放弃这帧，别去碰 CG。 */
static int tried_and_failed = 0;

static CGImageRef sc_capture_rect(CGRect rect) {
    /* 只用 captureImageInRect：26 系的 captureScreenshotWithRect 实测要么回 0x0
     * 要么段错误（半成品接口），不碰。captureImageInRect 实测 2572x1650 原生 2x、
     * 0.02-0.05s。光标按系统默认会画进去（CG 老路不画），一个小箭头 OCR 容得下。
     *
     * 调用必须丢进独立队列：captureImageInRect 的同步段（内部建流授权）在机器上
     * 有别的截屏客户端抢路时会无限阻塞，信号量限时只管它返回之后的等待，管不了
     * 调用本身——16:48 实证主线程直呼被卡死，进程被外层 6s 刀连砍三轮。工作线程
     * 卡了就整个抛弃（下轮换新队列），进程很快退出，不留拖累。 */
    if (@available(macOS 15.2, *)) {
        double deadline = [NSDate date].timeIntervalSince1970 + SC_OVERALL_BUDGET_S;
        for (int attempt = 0; attempt < SC_ATTEMPTS; attempt++) {
            if (attempt) {
                [NSThread sleepForTimeInterval:SC_RETRY_SETTLE_S];
            }
            if ([NSDate date].timeIntervalSince1970 > deadline) {
                fprintf(stderr, "sc: 预算用完，不再试\n");
                break;
            }
            __block CGImageRef result = NULL;
            __block NSString *sc_err = nil;
            dispatch_semaphore_t done = dispatch_semaphore_create(0);
            dispatch_queue_t work = dispatch_queue_create("wechat-capture-sc", DISPATCH_QUEUE_SERIAL);
            double t0 = [NSDate date].timeIntervalSince1970;
            dispatch_async(work, ^{
                [SCScreenshotManager captureImageInRect:rect
                                      completionHandler:^(CGImageRef image, NSError *error) {
                    if (error == nil && image != NULL) result = image;
                    else sc_err = error.localizedDescription;
                    dispatch_semaphore_signal(done);
                }];
            });
            long wait = dispatch_semaphore_wait(done, dispatch_time(DISPATCH_TIME_NOW, (int64_t)(SC_TIMEOUT_S * NSEC_PER_SEC)));
            double dt = [NSDate date].timeIntervalSince1970 - t0;
            if (wait != 0) {
                fprintf(stderr, "sc: 超时 %.2fs\n", dt);
                continue;
            }
            if (result == NULL) {
                fprintf(stderr, "sc: 失败 %.2fs %s\n", dt, sc_err.UTF8String ?: "空图");
                continue;
            }
            if (attempt) fprintf(stderr, "sc: ok %.2fs（第 %d 轮）\n", dt, attempt + 1);
            return result;
        }
        tried_and_failed = 1;
        return NULL;
    }
    return NULL;
}

static CGImageRef cg_capture_rect(CGRect rect) {
    return CGWindowListCreateImage(
        rect, kCGWindowListOptionOnScreenOnly, kCGNullWindowID,
        kCGWindowImageBoundsIgnoreFraming | kCGWindowImageBestResolution);
}

static CGImageRef cg_capture_window(CGWindowID window_id) {
    return CGWindowListCreateImage(
        CGRectNull, kCGWindowListOptionIncludingWindow, window_id,
        kCGWindowImageBoundsIgnoreFraming | kCGWindowImageBestResolution);
}

static int emit_image(int fd, CGImageRef image) {
    if (image == NULL) {
        if (tried_and_failed) {
            fputs("capture failed: 截屏并发撞车，SC 三轮没拿到（稍后重试通常立刻就好）\n", stderr);
        } else {
            fputs("capture failed: window closed or rect off screen\n", stderr);
        }
        return 4;
    }
    size_t width = CGImageGetWidth(image);
    size_t height = CGImageGetHeight(image);
    if (width < 2 || height < 2) {
        fputs("window capture has no size\n", stderr);
        return 4;
    }
    CGColorSpaceRef space = CGColorSpaceCreateDeviceRGB();
    CGContextRef context = CGBitmapContextCreate(
        NULL, width, height, 8, width * 4, space, (CGBitmapInfo)kCGImageAlphaPremultipliedLast);
    CFRelease(space);
    if (context == NULL) {
        fputs("cannot create bitmap context\n", stderr);
        return 5;
    }
    /* 和 python 那边 cg_image_to_rgba 一样的画法：位图上下文的第一行就是画面最上面一行 */
    CGContextDrawImage(context, CGRectMake(0, 0, width, height), image);
    const unsigned char *data = CGBitmapContextGetData(context);
    size_t stride = CGBitmapContextGetBytesPerRow(context);
    if (data == NULL) {
        CFRelease(context);
        fputs("bitmap context has no data\n", stderr);
        return 5;
    }
    unsigned char header[20];
    memcpy(header, "WXCG", 4);
    header[4] = 1;
    header[5] = header[6] = header[7] = 0;
    put_u32(header + 8, (uint32_t)width);
    put_u32(header + 12, (uint32_t)height);
    put_u32(header + 16, (uint32_t)stride);
    int ok = write_all(fd, header, sizeof(header)) && write_all(fd, data, stride * height);
    CFRelease(context);
    if (!ok) {
        fputs("cannot write pixels\n", stderr);
        return 5;
    }
    return 0;
}

int main(int argc, char **argv) {
    if (argc != 2 || argv[1][0] == '\0') {
        fputs("usage: capture WINDOW_ID | capture rect:X,Y,W,H\n", stderr);
        return 2;
    }
    if (!CGPreflightScreenCaptureAccess()) {
        fputs("no screen capture permission\n", stderr);
        return 3;
    }
    @autoreleasepool {
        CGImageRef image = NULL;
        if (strncmp(argv[1], "rect:", 5) == 0) {
            char *p = argv[1] + 5;
            char *end = NULL;
            double v[4];
            for (int i = 0; i < 4; i++) {
                v[i] = strtod(p, &end);
                if (end == p) {
                    fputs("rect needs four numbers: rect:X,Y,W,H\n", stderr);
                    return 2;
                }
                p = end;
                if (i < 3) {
                    if (*p != ',') {
                        fputs("rect numbers must be comma separated\n", stderr);
                        return 2;
                    }
                    p++;
                }
            }
            if (*p != '\0' || !(v[2] > 0 && v[3] > 0)) {
                fputs("rect must have positive width and height\n", stderr);
                return 2;
            }
            /* rect 按屏幕矩形截（全局逻辑点，主屏左上角为原点），合成叠在该区域上的
             * 在屏窗口，独立悬浮窗（微信搜索下拉）也在图里。先走 SC 快道。 */
            CGRect rect = CGRectMake(v[0], v[1], v[2], v[3]);
            image = sc_capture_rect(rect);
            if (image == NULL && !tried_and_failed) {
                /* 只有「系统没有 SC 接口」才走 CG；SC 试过全败绝不落回 CG */
                image = cg_capture_rect(rect);
            }
        } else {
            char *end = NULL;
            unsigned long parsed = strtoul(argv[1], &end, 10);
            if (end == NULL || *end != '\0' || parsed == 0 || parsed > 0xFFFFFFFFul) {
                fputs("window id must be a positive integer\n", stderr);
                return 2;
            }
            /* 按窗口 id 截主窗：连被遮挡的也照拍，这条语义只有 CG 给得了，不走 SC */
            image = cg_capture_window((CGWindowID)parsed);
        }
        return emit_image(STDOUT_FILENO, image);
    }
}
