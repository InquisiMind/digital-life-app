/*
 * 截图助手：截一个窗口，把原始像素写到标准输出，然后立刻退出。
 *
 * 为什么要有它：macOS 26 上 CGWindowListCreateImage 不再由窗口服务器直接做，而是转给 replayd 代做；replayd 按
 * 可执行文件的路径认客户端，同一个可执行文件的两个进程会互相把对方的连接踢掉（见 frame.py）。常驻的 python 进程只要
 * 自己截过一次图，就会和之后任何用同一个 python 的进程冲突，两边每次截图都卡满 30 秒。所以截图交给这个独占可执行
 * 文件的小程序：截完就退，不留连接；它的路径只有它自己在用，不会踢到别人，也不会被别人踢。
 *
 * 用法：capture WINDOW_ID
 * 标准输出（二进制）：20 字节的头，然后是像素
 *   头：魔数 "WXCG"、版本 1、3 个保留字节 0、宽、高、每行字节数（各 4 字节，大端）
 *   像素：RGBA8（预乘 alpha），行从上到下，行内从左到右，行尾可能有填充
 * 退出码：0 成功；2 用法不对；3 没有录屏权限；4 截图失败；5 内存不够
 */

#include <CoreGraphics/CoreGraphics.h>
#include <CoreFoundation/CoreFoundation.h>
#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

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

int main(int argc, char **argv) {
    if (argc != 2 || argv[1][0] == '\0') {
        fputs("usage: capture WINDOW_ID | capture rect:X,Y,W,H\n", stderr);
        return 2;
    }
    if (!CGPreflightScreenCaptureAccess()) {
        fputs("no screen capture permission\n", stderr);
        return 3;
    }
    /* rect:X,Y,W,H —— 按屏幕矩形截（全局逻辑点，X/Y 是矩形左上角）。合成所有叠在该
     * 区域上的在屏窗口，所以独立悬浮窗（微信搜索下拉）也在图里；按窗口 id 截主窗
     * 是看不见它的。坐标系和 CGWindowBounds 一致：主屏左上角为原点。 */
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
        image = CGWindowListCreateImage(
            CGRectMake(v[0], v[1], v[2], v[3]), kCGWindowListOptionOnScreenOnly, kCGNullWindowID,
            kCGWindowImageBoundsIgnoreFraming | kCGWindowImageBestResolution);
    } else {
        char *end = NULL;
        unsigned long parsed = strtoul(argv[1], &end, 10);
        if (end == NULL || *end != '\0' || parsed == 0 || parsed > 0xFFFFFFFFul) {
            fputs("window id must be a positive integer\n", stderr);
            return 2;
        }
        CGWindowID window_id = (CGWindowID)parsed;
        image = CGWindowListCreateImage(
            CGRectNull, kCGWindowListOptionIncludingWindow, window_id,
            kCGWindowImageBoundsIgnoreFraming | kCGWindowImageBestResolution);
    }
    if (image == NULL) {
        fputs("capture failed: window closed or rect off screen\n", stderr);
        return 4;
    }
    size_t width = CGImageGetWidth(image);
    size_t height = CGImageGetHeight(image);
    if (width < 2 || height < 2) {
        CFRelease(image);
        fputs("window capture has no size\n", stderr);
        return 4;
    }
    CGColorSpaceRef space = CGColorSpaceCreateDeviceRGB();
    CGContextRef context = CGBitmapContextCreate(
        NULL, width, height, 8, width * 4, space, kCGImageAlphaPremultipliedLast);
    CFRelease(space);
    if (context == NULL) {
        CFRelease(image);
        fputs("cannot create bitmap context\n", stderr);
        return 5;
    }
    /* 和 python 那边 cg_image_to_rgba 一样的画法：位图上下文的第一行就是画面最上面一行 */
    CGContextDrawImage(context, CGRectMake(0, 0, width, height), image);
    CFRelease(image);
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
