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

/* SC 等不及就算失败（外层还有 CG 兜底）。SC 正常几十毫秒；2.5 秒够宽裕。 */
static const double SC_TIMEOUT_S = 2.5;

static CGImageRef sc_capture_rect(CGRect rect) {
    /* 只用 captureImageInRect：26 系的 captureScreenshotWithRect 实测要么回 0x0
     * 要么段错误（半成品接口），不碰。captureImageInRect 实测 2572x1650 原生 2x、
     * 0.02-0.05s。光标按系统默认会画进去（CG 老路不画），一个小箭头 OCR 容得下。 */
    if (@available(macOS 15.2, *)) {
        __block CGImageRef result = NULL;
        dispatch_semaphore_t done = dispatch_semaphore_create(0);
        [SCScreenshotManager captureImageInRect:rect
                              completionHandler:^(CGImageRef image, NSError *error) {
            if (error == nil && image != NULL) result = image;
            dispatch_semaphore_signal(done);
        }];
        if (dispatch_semaphore_wait(done, dispatch_time(DISPATCH_TIME_NOW, (int64_t)(SC_TIMEOUT_S * NSEC_PER_SEC))) != 0) {
            return NULL;
        }
        return result;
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

static int emit_image(CGImageRef image) {
    if (image == NULL) {
        fputs("capture failed: window closed or rect off screen\n", stderr);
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
    int ok = write_all(STDOUT_FILENO, header, sizeof(header)) &&
             write_all(STDOUT_FILENO, data, stride * height);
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
            if (image == NULL) {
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
        return emit_image(image);
    }
}
