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
 * 用法：capture WINDOW_ID | capture rect:X,Y,W,H | capture daemon SOCK_PATH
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

static int emit_image(int fd, CGImageRef image);

/* ==================== 常驻流模式（daemon） ====================
 * 每块在屏显示器各开一条 SCStream 常驻推帧（6fps）+ 本机 socket 应答。为什么：
 * 单发模式每次都要重新建流，建流那一下怕并发（机器上有别的截屏客户端时整段卡死，
 * 16:48 实证）；流建好之后取帧就是内存里裁一段，谁也抢不了。rect 落在哪块屏就从
 * 哪块屏的帧里裁（全局点坐标，原点主屏左上）。
 *
 * 协议（每条连接一问一答，应答完关连接）：
 *   客户端发一行 "rect:X,Y,W,H"   → 应回 WXCG 头+像素（从所在屏最新帧裁出）
 *   客户端发一行别的（按窗 id 等）→ 应回 "NOP\n"（走单发那条路）
 *   客户端发一行 "QUIT"           → 流程退出
 * 180 秒没人来取帧就自己退出，frame.py 下次用时再拉起。 */

static const double DAEMON_IDLE_EXIT_S = 180.0;
static const double DAEMON_STALE_WAIT_S = 0.8;  /* 帧太陈就等新帧，等不到给陈的 */

@interface FrameStore : NSObject <SCStreamOutput>
{
    NSLock *_lock;
    void *_bytes;            /* malloc 的 RGBA 行包 */
    NSUInteger _width, _height, _stride;
    double _stamp;           /* 该帧到达的墙钟秒 */
}
- (void)storeFromSampleBuffer:(CMSampleBufferRef)sample;
@end

@implementation FrameStore
- (instancetype)init {
    if ((self = [super init])) {
        _lock = [[NSLock alloc] init];
        _width = _height = _stride = 0;
        _stamp = 0;
    }
    return self;
}

- (void)dealloc {
    free(_bytes);
}

- (void)storeFromSampleBuffer:(CMSampleBufferRef)sample {
    if (!CMSampleBufferIsValid(sample)) return;
    CVPixelBufferRef pixel = CMSampleBufferGetImageBuffer(sample);
    if (pixel == NULL || CVPixelBufferGetPixelFormatType(pixel) != kCVPixelFormatType_32BGRA) return;
    CVPixelBufferLockBaseAddress(pixel, kCVPixelBufferLock_ReadOnly);
    size_t w = CVPixelBufferGetWidth(pixel);
    size_t h = CVPixelBufferGetHeight(pixel);
    size_t src_stride = CVPixelBufferGetBytesPerRow(pixel);
    const unsigned char *src = CVPixelBufferGetBaseAddress(pixel);
    if (src != NULL && w > 1 && h > 1) {
        size_t dst_stride = w * 4;
        unsigned char *dst = (unsigned char *)malloc(dst_stride * h);
        if (dst != NULL) {
            for (size_t y = 0; y < h; y++) {
                const unsigned char *row = src + y * src_stride;
                unsigned char *out = dst + y * dst_stride;
                for (size_t x = 0; x < w; x++) {
                    /* BGRA（预乘）→ RGBA（预乘），WXCG 协议的排布 */
                    out[x * 4 + 0] = row[x * 4 + 2];
                    out[x * 4 + 1] = row[x * 4 + 1];
                    out[x * 4 + 2] = row[x * 4 + 0];
                    out[x * 4 + 3] = row[x * 4 + 3];
                }
            }
            [_lock lock];
            free(_bytes);
            _bytes = dst;
            _width = w;
            _height = h;
            _stride = dst_stride;
            _stamp = [NSDate date].timeIntervalSince1970;
            [_lock unlock];
        }
    }
    CVPixelBufferUnlockBaseAddress(pixel, kCVPixelBufferLock_ReadOnly);
}

- (void)stream:(SCStream *)stream didOutputSampleBuffer:(CMSampleBufferRef)sampleBuffer ofType:(SCStreamOutputType)type {
    if (type == SCStreamOutputTypeScreen) [self storeFromSampleBuffer:sampleBuffer];
}

/* 把全局点坐标矩形裁成 WXCG 帧写进 fd。返回：0 写好；1 矩形不在本屏；2 没有可用帧。 */
- (int)writeRect:(CGRect)rectPts bounds:(CGRect)bounds scale:(double)scale fd:(int)fd {
    /* 全局点坐标 → 本屏帧内像素坐标 */
    double rx = rectPts.origin.x - bounds.origin.x;
    double ry = rectPts.origin.y - bounds.origin.y;
    double rw = rectPts.size.width, rh = rectPts.size.height;
    double deadline = [NSDate date].timeIntervalSince1970 + DAEMON_STALE_WAIT_S;
    for (;;) {
        [_lock lock];
        void *bytes = _bytes;
        NSUInteger w = _width, h = _height, stride = _stride;
        double stamp = _stamp;
        [_lock unlock];
        if (bytes != NULL && w > 1 && h > 1) {
            int x0 = (int)lround(rx * scale);
            int y0 = (int)lround(ry * scale);
            int cw = (int)lround(rw * scale);
            int ch = (int)lround(rh * scale);
            if (x0 < 0 || y0 < 0 || cw <= 1 || ch <= 1 ||
                x0 + cw > (int)w || y0 + ch > (int)h) {
                return 1;   /* 矩形不落在本屏帧里 */
            }
            unsigned char header[20];
            memcpy(header, "WXCG", 4);
            header[4] = 1;
            header[5] = header[6] = header[7] = 0;
            put_u32(header + 8, (uint32_t)cw);
            put_u32(header + 12, (uint32_t)ch);
            put_u32(header + 16, (uint32_t)(cw * 4));
            if (!write_all(fd, header, sizeof(header))) return 2;
            unsigned char *row = (unsigned char *)malloc((size_t)cw * 4);
            if (row == NULL) return 2;
            int failed = 0;
            for (int y = 0; y < ch; y++) {
                memcpy(row, (const unsigned char *)bytes + (size_t)(y0 + y) * stride + (size_t)x0 * 4,
                       (size_t)cw * 4);
                if (!write_all(fd, row, (size_t)cw * 4)) { failed = 1; break; }
            }
            free(row);
            return failed ? 2 : 0;
        }
        if ([NSDate date].timeIntervalSince1970 > deadline) {
            fprintf(stderr, "daemon: 屏还没有帧\n");
            return 2;
        }
        [NSThread sleepForTimeInterval:0.05];
        (void)stamp;
    }
}
@end

static int run_daemon(const char *path) {
    if (@available(macOS 12.3, *)) {
        /* 1) 枚举在屏显示器，每块屏各起一条流。枚举/开流怕并发（建流都要过窗口服务
         * 器），一次不行歇 1 秒再来——这条只在进程开头走一次，值得等。 */
        __block SCShareableContent *content = nil;
        for (int round = 0; round < 8 && content == nil; round++) {
            if (round) [NSThread sleepForTimeInterval:1.0];
            dispatch_semaphore_t got = dispatch_semaphore_create(0);
            [SCShareableContent getShareableContentExcludingDesktopWindows:NO onScreenWindowsOnly:YES
                                                         completionHandler:^(SCShareableContent *c, NSError *error) {
                if (error == nil) content = c;
                dispatch_semaphore_signal(got);
            }];
            dispatch_semaphore_wait(got, dispatch_time(DISPATCH_TIME_NOW, 6 * NSEC_PER_SEC));
            if (content == nil) fprintf(stderr, "daemon: 枚举第 %d 轮失败，再试\n", round + 1);
        }
        if (content == nil) {
            fputs("daemon: 枚举可截内容失败\n", stderr);
            return 4;
        }
        NSMutableArray *streams = [NSMutableArray array];
        NSMutableArray *stores = [NSMutableArray array];
        NSMutableArray *boundsList = [NSMutableArray array];
        NSMutableArray *scales = [NSMutableArray array];
        for (SCDisplay *display in content.displays) {
            if (streams.count >= 4) break;   /* 多屏机器别没边 */
            CGRect bounds = CGDisplayBounds(display.displayID);
            double pts_w = bounds.size.width;
            double px_w = (double)CGDisplayPixelsWide(display.displayID);
            double scale = pts_w > 0 ? px_w / pts_w : 1.0;
            if (scale <= 0) scale = 1.0;
            SCContentFilter *filter = [[SCContentFilter alloc] initWithDisplay:display excludingWindows:@[]];
            SCStreamConfiguration *config = [[SCStreamConfiguration alloc] init];
            config.width = (NSInteger)(pts_w * scale);
            config.height = (NSInteger)(bounds.size.height * scale);
            config.minimumFrameInterval = CMTimeMake(1, 6);   /* 6fps：够新鲜、不费电 */
            config.queueDepth = 2;
            config.showsCursor = NO;
            config.pixelFormat = kCVPixelFormatType_32BGRA;
            FrameStore *store = [[FrameStore alloc] init];
            SCStream *stream = [[SCStream alloc] initWithFilter:filter configuration:config delegate:nil];
            dispatch_queue_t frames = dispatch_queue_create("wechat-capture-frames", DISPATCH_QUEUE_SERIAL);
            NSError *add_err = nil;
            if (![stream addStreamOutput:store type:SCStreamOutputTypeScreen sampleHandlerQueue:frames error:&add_err] || add_err != nil) {
                fprintf(stderr, "daemon: 屏 %u 挂输出失败 %s\n", display.displayID,
                        add_err.localizedDescription.UTF8String ?: "?");
                continue;
            }
            __block NSError *start_err = nil;
            dispatch_semaphore_t started = dispatch_semaphore_create(0);
            [stream startCaptureWithCompletionHandler:^(NSError *error) {
                start_err = error;
                dispatch_semaphore_signal(started);
            }];
            if (dispatch_semaphore_wait(started, dispatch_time(DISPATCH_TIME_NOW, 6 * NSEC_PER_SEC)) != 0 || start_err != nil) {
                fprintf(stderr, "daemon: 屏 %u 流没起来 %s\n", display.displayID,
                        start_err.localizedDescription.UTF8String ?: "超时");
                [NSThread sleepForTimeInterval:1.0];
                /* 开流失败重试一次（建流怕并发，撞上就让路再试） */
                start_err = nil;
                dispatch_semaphore_t again = dispatch_semaphore_create(0);
                [stream startCaptureWithCompletionHandler:^(NSError *error) {
                    start_err = error;
                    dispatch_semaphore_signal(again);
                }];
                if (dispatch_semaphore_wait(again, dispatch_time(DISPATCH_TIME_NOW, 6 * NSEC_PER_SEC)) != 0 || start_err != nil) {
                    fprintf(stderr, "daemon: 屏 %u 重开也没起来\n", display.displayID);
                    continue;
                }
            }
            [streams addObject:stream];
            [stores addObject:store];
            [boundsList addObject:[NSValue valueWithRect:bounds]];
            [scales addObject:@(scale)];
            fprintf(stderr, "daemon: 屏 %u 就绪 %.0fx%.0f@%.1fx\n", display.displayID,
                    bounds.size.width, bounds.size.height, scale);
        }
        if (streams.count == 0) {
            fputs("daemon: 一条流都没起来\n", stderr);
            return 4;
        }

        /* 2) socket 服务 */
        int fd = socket(AF_UNIX, SOCK_STREAM, 0);
        if (fd < 0) { perror("daemon socket"); return 5; }
        unlink(path);
        struct sockaddr_un addr;
        memset(&addr, 0, sizeof(addr));
        addr.sun_family = AF_UNIX;
        strncpy(addr.sun_path, path, sizeof(addr.sun_path) - 1);
        if (bind(fd, (struct sockaddr *)&addr, sizeof(addr)) != 0 || listen(fd, 8) != 0) {
            perror("daemon bind/listen");
            return 5;
        }
        fcntl(fd, F_SETFL, fcntl(fd, F_GETFL) | O_NONBLOCK);
        signal(SIGPIPE, SIG_IGN);   /* 客户端提前断开别把流程带走 */

        double last_client = [NSDate date].timeIntervalSince1970;
        for (;;) {
            if ([NSDate date].timeIntervalSince1970 - last_client > DAEMON_IDLE_EXIT_S) {
                fprintf(stderr, "daemon: 没人来取帧，自己退出\n");
                unlink(path);
                return 0;
            }
            int client = accept(fd, NULL, NULL);
            if (client < 0) {
                [NSThread sleepForTimeInterval:0.05];
                continue;
            }
            last_client = [NSDate date].timeIntervalSince1970;
            /* BSD 上 accept 出来的口继承监听口的 O_NONBLOCK，大块像素写入会被
             * EAGAIN 打断；接进来就转回阻塞写。 */
            fcntl(client, F_SETFL, 0);
            char request[128];
            ssize_t n = read(client, request, sizeof(request) - 1);
            if (n <= 0) { close(client); continue; }
            request[n] = '\0';
            char *nl = strchr(request, '\n');
            if (nl) *nl = '\0';
            if (strcmp(request, "QUIT") == 0) {
                fputs("daemon: 收到 QUIT\n", stderr);
                close(client);
                unlink(path);
                return 0;
            }
            if (strncmp(request, "rect:", 5) == 0) {
                double v[4];
                char *p = request + 5, *end = NULL;
                int ok = 1;
                for (int i = 0; i < 4; i++) {
                    v[i] = strtod(p, &end);
                    if (end == p) { ok = 0; break; }
                    p = end;
                    if (i < 3 && *p == ',') p++;
                }
                int rc = 1;
                if (ok && v[2] > 0 && v[3] > 0) {
                    CGRect rect = CGRectMake(v[0], v[1], v[2], v[3]);
                    for (NSUInteger i = 0; i < streams.count; i++) {
                        CGRect bounds = [boundsList[i] rectValue];
                        /* 矩形原点落在哪块屏就从哪块屏裁 */
                        if (rect.origin.x >= bounds.origin.x - 0.5 &&
                            rect.origin.y >= bounds.origin.y - 0.5 &&
                            rect.origin.x < bounds.origin.x + bounds.size.width &&
                            rect.origin.y < bounds.origin.y + bounds.size.height) {
                            rc = [stores[i] writeRect:rect bounds:bounds scale:[scales[i] doubleValue] fd:client];
                            break;
                        }
                    }
                }
                if (rc == 0) {
                    close(client);
                    continue;
                }
                /* 裁不出来：让调用方走单发 */
                write_all(client, "NOP\n", 4);
                close(client);
                continue;
            }
            write_all(client, "NOP\n", 4);
            close(client);
        }
    }
    return 4;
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
    if ((argc != 2 && argc != 3) || argv[1][0] == '\0') {
        fputs("usage: capture WINDOW_ID | capture rect:X,Y,W,H | capture daemon SOCK_PATH\n", stderr);
        return 2;
    }
    if (!CGPreflightScreenCaptureAccess()) {
        fputs("no screen capture permission\n", stderr);
        return 3;
    }
    @autoreleasepool {
        if (argc == 3 && strcmp(argv[1], "daemon") == 0) {
            return run_daemon(argv[2]); /* path 透传 */
        }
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
