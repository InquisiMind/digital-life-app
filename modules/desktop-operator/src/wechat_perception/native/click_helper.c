/*
 * 点击助手：真移光标 + 显式 HID 事件源发一次点击，随即退出。
 *
 * 为什么要有它：壳（Digital Life.app）拉起的 python 进程，无论用什么写法投合成点击
 * （普通 HID / SessionTap / 显式 HID 源 / 先真移光标，两两组合实测矩阵），微信 4.2 的
 * Qt 都整口吞掉——而同一个进程走截图助手（独占可执行文件路径的编译小程序）就没事。
 * 于是点击也照方抓药：点击交给这个独占路径的小程序，截完即退、不留连接。
 * 用法：click-helper X,Y   （全局逻辑点）
 * 退出码：0 成功；2 参数不对。
 *
 * 12-09 加轨迹（用户点名）：光标从当前位置沿一条随机弯的弧线滑过去，先快后慢，
 * 距离够远时冲过头几像素再退回来（人手过冲修正），步间带抖动。总时长随距离收敛
 * （≤420ms），点击落点和前后的时序不变——Qt 那边看到的还是"光标移到、按下、抬起"。
 */

#include <CoreGraphics/CoreGraphics.h>
#include <math.h>
#include <stdlib.h>
#include <time.h>
#include <unistd.h>

static double frand(void) {
    return (double)rand() / (double)RAND_MAX;
}

/* 二次贝塞尔：P = (1-t)^2*A + 2t(1-t)*C + t^2*B */
static CGPoint bezier(CGPoint a, CGPoint c, CGPoint b, double t) {
    double u = 1.0 - t;
    return CGPointMake(u * u * a.x + 2.0 * t * u * c.x + t * t * b.x,
                       u * u * a.y + 2.0 * t * u * c.y + t * t * b.y);
}

static void post_move(CGEventSourceRef source, CGPoint p) {
    CGEventRef mv = CGEventCreateMouseEvent(source, kCGEventMouseMoved, p, kCGMouseButtonLeft);
    CGEventPost(kCGHIDEventTap, mv);
    CFRelease(mv);
}

static void glide(CGPoint to) {
    CGPoint from = CGEventGetLocation(CGEventCreate(NULL));
    double dx = to.x - from.x, dy = to.y - from.y;
    double dist = sqrt(dx * dx + dy * dy);
    if (dist < 3.0) {
        return; /* 已经在点上，别表演 */
    }
    CGEventSourceRef source = CGEventSourceCreate(kCGEventSourceStateHIDSystemState);
    /* 弧线的弯：中垂线方向随机偏一下，幅度随距离封顶，别甩夸张 */
    double bow = (frand() * 2.0 - 1.0) * fmin(dist * 0.12, 36.0);
    CGPoint ctrl = CGPointMake(from.x + dx * 0.5 - dy / dist * bow,
                               from.y + dy * 0.5 + dx / dist * bow);
    /* 过冲：顺着最后方向冲过头几像素，落点前再退回来 */
    double ov = (dist > 18.0) ? 4.0 + frand() * 7.0 : 0.0;
    CGPoint over = CGPointMake(to.x + dx / dist * ov, to.y + dy / dist * ov);
    int steps = (int)fmin(10.0 + dist / 22.0, 26.0);
    double total_ms = fmin(90.0 + dist * 0.45, 420.0);
    for (int i = 1; i <= steps; i++) {
        double t = (double)i / (double)steps;
        double e = 1.0 - pow(1.0 - t, 1.9); /* 先快后慢 */
        CGPoint p = bezier(from, ctrl, over, e);
        p.x += (frand() * 2.0 - 1.0) * 0.7;
        p.y += (frand() * 2.0 - 1.0) * 0.7;
        post_move(source, p);
        usleep((useconds_t)(total_ms * 1000.0 / steps * (0.7 + frand() * 0.6)));
    }
    /* 回撤修正：从过冲点退回真实落点 */
    int back = (ov > 0.0) ? 2 + (int)(frand() * 2.0) : 1;
    for (int i = 1; i <= back; i++) {
        double t = (double)i / (double)back;
        CGPoint p = CGPointMake(over.x + (to.x - over.x) * t + (frand() * 2.0 - 1.0) * 0.4,
                                over.y + (to.y - over.y) * t + (frand() * 2.0 - 1.0) * 0.4);
        post_move(source, p);
        usleep((useconds_t)(18000 + frand() * 22000));
    }
    CFRelease(source);
}

int main(int argc, char **argv) {
    if (argc != 2 || argv[1][0] == '\0') {
        return 2;
    }
    srand((unsigned)(time(NULL) ^ getpid()));
    char *end = NULL;
    double x = strtod(argv[1], &end);
    if (end == argv[1] || *end != ',') {
        return 2;
    }
    double y = strtod(end + 1, &end);
    if (*end != '\0') {
        return 2;
    }
    CGPoint pt = CGPointMake(x, y);
    glide(pt);
    /* 真移光标：Qt 有的控件按真实光标位置命中 */
    CGAssociateMouseAndMouseCursorPosition(false);
    CGDisplayMoveCursorToPoint(CGMainDisplayID(), pt);
    CGAssociateMouseAndMouseCursorPosition(true);
    usleep(80000);
    CGEventSourceRef source = CGEventSourceCreate(kCGEventSourceStateHIDSystemState);
    CGEventRef move = CGEventCreateMouseEvent(source, kCGEventMouseMoved, pt, kCGMouseButtonLeft);
    CGEventPost(kCGHIDEventTap, move);
    usleep(80000);
    CGEventRef down = CGEventCreateMouseEvent(source, kCGEventLeftMouseDown, pt, kCGMouseButtonLeft);
    CGEventSetIntegerValueField(down, kCGMouseEventClickState, 1);
    CGEventRef up = CGEventCreateMouseEvent(source, kCGEventLeftMouseUp, pt, kCGMouseButtonLeft);
    CGEventSetIntegerValueField(up, kCGMouseEventClickState, 1);
    CGEventPost(kCGHIDEventTap, down);
    usleep(50000);
    CGEventPost(kCGHIDEventTap, up);
    return 0;
}
