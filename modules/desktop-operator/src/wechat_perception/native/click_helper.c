/*
 * 点击助手：真移光标 + 显式 HID 事件源发一次点击，随即退出。
 *
 * 为什么要有它：壳（Digital Life.app）拉起的 python 进程，无论用什么写法投合成点击
 * （普通 HID / SessionTap / 显式 HID 源 / 先真移光标，两两组合实测矩阵），微信 4.2 的
 * Qt 都整口吞掉——而同一个进程走截图助手（独占可执行文件路径的编译小程序）就没事。
 * 于是点击也照方抓药：点击交给这个独占路径的小程序，截完即退、不留连接。
 * 用法：click-helper X,Y   （全局逻辑点）
 * 退出码：0 成功；2 参数不对。
 */

#include <CoreGraphics/CoreGraphics.h>
#include <unistd.h>

int main(int argc, char **argv) {
    if (argc != 2 || argv[1][0] == '\0') {
        return 2;
    }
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
