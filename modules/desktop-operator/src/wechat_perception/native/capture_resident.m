/*
 * 常驻截图进程：拉起后不再退出，标准输入每行一个请求，截一帧就把
 * 「20 字节头 + 像素」写到标准输出，继续等下一行。
 *
 * 为什么要有它（2026-12-09 深夜定案）：单发截图进程截完就退，但它在 replayd
 * 里的会话要 ~10 秒才散场；同一可执行的下一次截图撞上残留期就得陪上一发的
 * 僵尸等（实测 0.4-4.3s，撞上超时重试就是 6s×3 的 18.5s 大坑）。一个长活
 * 进程 = 一个会话永不散场，自碰撞从根上不存在。权限模型和单发版完全一样
 * （宿主 app 的录屏授权，子进程继承），不多弹任何窗——这是它和当年那个
 * SCStream 常驻流 daemon 的本质区别：daemon 要 "绕过系统无痕浏览窗口选择器"
 * 的新授权且 macOS 26 上每次拉起都重新征询（12-09 实证连弹三次），已删。
 *
 * 走哪条链路：矩形优先 ScreenCaptureKit 的一次性截图（同屏同矩形 CG 卡死
 * 5.2s/3.0s 时 SC 0.03s/0.05s，同为原生 2x）；SC 不行落回 CG 一次性接口。
 * 按窗口 id 截保持 CG——那条语义是连被遮挡的窗口也照拍，SC 给不了。
 * 进程孤儿自灭：父进程死了标准输入就关，fgets 返回 NULL，进程自己退出。
 *
 * 请求：rect:X,Y,W,H（SC 快道 + CG 兜底）| cgrect:X,Y,W,H（纯 CG）|
 *       win:窗口ID（纯 CG）| quit
 * 回包：20 字节头 + 像素；头是魔数 "WXCG"、版本 1、3 个保留字节 0、宽、高、
 *   每行字节数（各 4 字节，大端）；像素 RGBA8（预乘 alpha），行从上到下，
 *   行尾可能有填充。截不到时回 20 字节 "WXER" 全零头，进程继续活着。
 * 退出码：0 正常退出（stdin 关了或收到 quit）；3 启动时没有录屏权限。
 */

#import <Foundation/Foundation.h>
#import <AppKit/AppKit.h>
#import <ScreenCaptureKit/ScreenCaptureKit.h>
#import <CoreGraphics/CoreGraphics.h>
#import <errno.h>
#import <malloc/malloc.h>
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

/* 复用的位图上下文：窗口尺寸不变时每张都重开一个 15MB 的 bitmap，malloc 会把
 * 释放的页留在自己的空闲表里，RSS 单调上涨（12-10 实测每张 +14.8MB，0.5s 轮询
 * 一小时就是几十 GB 的「内存占用」读数）。同尺寸复用一块缓冲，RSS 恒定。 */
static CGContextRef g_context = NULL;
static size_t g_context_w = 0, g_context_h = 0;

static CGContextRef bitmap_context_for(size_t width, size_t height) {
    if (g_context != NULL && g_context_w == width && g_context_h == height) {
        return g_context;
    }
    if (g_context != NULL) {
        CFRelease(g_context);
        g_context = NULL;
        g_context_w = g_context_h = 0;
    }
    CGColorSpaceRef space = CGColorSpaceCreateDeviceRGB();
    g_context = CGBitmapContextCreate(
        NULL, width, height, 8, width * 4, space, (CGBitmapInfo)kCGImageAlphaPremultipliedLast);
    CFRelease(space);
    if (g_context != NULL) {
        g_context_w = width;
        g_context_h = height;
    }
    return g_context;
}

/* image 的所有权归这里：进入即接管，所有出口都 CGImageRelease。
 * 12-10 事故：最初没释放，常驻进程每拍一张漏一整张全分辨率图（2316x1650x4≈15MB），
 * 同事机监听 0.5s 一轮（界面树关着时每轮都走截图路）累计吃了几十 GB 内存。
 * 单发版进程截完即退，同样的写法没事；常驻版必须逐张释放。 */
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
        CGImageRelease(image);
        return 4;
    }
    CGContextRef context = bitmap_context_for(width, height);
    if (context == NULL) {
        fputs("cannot create bitmap context\n", stderr);
        CGImageRelease(image);
        return 5;
    }
    /* 和 python 那边 cg_image_to_rgba 一样的画法：位图上下文的第一行就是画面最上面一行 */
    CGContextDrawImage(context, CGRectMake(0, 0, width, height), image);
    CGImageRelease(image);
    const unsigned char *data = CGBitmapContextGetData(context);
    size_t stride = CGBitmapContextGetBytesPerRow(context);
    if (data == NULL) {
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
    /* 每张把 malloc 空闲页还给系统：大图释放后页留在空闲表里，RSS 读数只涨不落
     * （12-10 实测 120 张后 RSS 停在 ~500MB，footprint 只有 20MB）。还给系统后
     * RSS 跟 footprint 一个量级。 */
    malloc_zone_pressure_relief(NULL, 0);
    if (!ok) {
        fputs("cannot write pixels\n", stderr);
        return 5;
    }
    return 0;
}


/* 常驻版主循环：stdin 每行一个请求，输出带 WXCG 头（宽/高/步长自描述），
 * 客户端按头读像素。请求：rect:X,Y,W,H（SC 快道+CG 兜底）/ cgrect:（纯 CG）/
 * win:窗口ID（纯 CG）/ quit。进程活着 = 一个 replayd 会话不散场，
 * 单发版"死一次留 ~10s 僵尸会话"的自碰撞从此不存在（2026-12-09 深夜定案）。 */
static int parse_rect(const char *s, CGRect *out) {
    char *p = (char *)s, *end = NULL;
    double v[4];
    for (int i = 0; i < 4; i++) {
        v[i] = strtod(p, &end);
        if (end == p) return 2;
        p = end;
        if (i < 3) {
            if (*p != ',') return 2;
            p++;
        }
    }
    if (*p != '\0' && *p != '\n' && *p != '\r') return 2;
    if (!(v[2] > 0 && v[3] > 0)) return 2;
    *out = CGRectMake(v[0], v[1], v[2], v[3]);
    return 0;
}

static void emit_fail(void) {
    unsigned char header[20];
    memcpy(header, "WXER", 4);
    memset(header + 4, 0, 16);
    write_all(STDOUT_FILENO, header, sizeof(header));
}

int main(void) {
    if (!CGPreflightScreenCaptureAccess()) {
        fputs("no screen capture permission\n", stderr);
        return 3;
    }
    /* 每轮一个 autorelease pool：进程长活，系统接口里的 autorelease 对象
     * （错误串、dispatch 包装）不按轮清就会一直涨（12-10 内存暴涨事故同源项）。 */
    char line[256];
    while (fgets(line, sizeof line, stdin)) {
        @autoreleasepool {
            size_t n = strlen(line);
            while (n && (line[n-1] == '\n' || line[n-1] == '\r')) line[--n] = '\0';
            if (n == 0) continue;
            if (strncmp(line, "quit", 4) == 0) break;
            CGImageRef image = NULL;
            if (strncmp(line, "rect:", 5) == 0) {
                CGRect rect;
                if (parse_rect(line + 5, &rect) != 0) {
                    fputs("bad rect\n", stderr);
                    emit_fail();
                    continue;
                }
                image = sc_capture_rect(rect);
                if (image == NULL && !tried_and_failed) {
                    image = cg_capture_rect(rect);
                }
            } else if (strncmp(line, "cgrect:", 7) == 0) {
                CGRect rect;
                if (parse_rect(line + 7, &rect) != 0) {
                    fputs("bad cgrect\n", stderr);
                    emit_fail();
                    continue;
                }
                image = cg_capture_rect(rect);
            } else if (strncmp(line, "win:", 4) == 0) {
                unsigned long id = strtoul(line + 4, NULL, 10);
                if (id == 0) {
                    fputs("bad win id\n", stderr);
                    emit_fail();
                    continue;
                }
                image = cg_capture_window((CGWindowID)id);
            } else {
                fputs("unknown request\n", stderr);
                emit_fail();
                continue;
            }
            if (emit_image(STDOUT_FILENO, image) != 0) {
                emit_fail();
            }
            fflush(stdout);
        }
    }
    return 0;
}
