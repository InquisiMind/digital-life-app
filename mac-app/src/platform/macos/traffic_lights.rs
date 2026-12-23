//! 面板窗口左上角的三颗「红绿灯」：系统那三颗藏起来，换成自己画的小点。
//!
//! 为什么自己画（2026-12-23）：页面的图标栏只有 60px 宽，系统标准窗口按钮 14pt 一颗、默认
//! x = 9/32/55，第三颗伸到 69，压进实例页（zhp：「三个按钮是缩小的，不越界到实例页面的」；
//! 原型 `.traffic`：11px、间距 7、离左 8、离顶 16）。系统按钮的**框**能随便改（frame / 约束），
//! 但里面画的圆点是系统按固定 14pt 画的、不跟框走——真机实测框 11×11、屏幕上仍是 14pt。
//! 所以要 11pt 只能自己画：一个视图挂在窗口最外层视图（NSThemeFrame）上，三颗圆一次画完；
//! 点击转给窗口自己的 `performClose / performMiniaturize / performZoom`（系统按钮干的也是这三件）。
//!
//! 全屏时反过来：系统的三颗归位、小点让位（2026-12-23 zhp「全屏界面里没有缩小相关的按钮」）。
//! 全屏里系统把标题栏整个从窗口上摘掉，换成浮在窗口上方的一条（真机 1710×34）——红绿灯住那一条里，
//! 不在窗口里，自绘的视图够不着，也没必要够：鼠标移到左上角才浮出来、和菜单栏怎么配合，系统自己
//! 做得最好。那一条不压页面，「不越界到实例页」在全屏里不存在。
//!
//! 这个文件不依赖壳的其他部分，只依赖 objc2——Rust 探针把它原样编进去就能截图量像素。
//! 这边的数（大小、间距、离左、离顶）和页面 `app-shell/index.html` 的 `.sideTop` 要一起改。

use std::cell::{Cell, RefCell};

use objc2::rc::Retained;
use objc2::runtime::NSObjectProtocol;
use objc2::{define_class, msg_send, AnyThread, ClassType, DefinedClass, MainThreadMarker, MainThreadOnly};
use objc2_app_kit::{
    NSAutoresizingMaskOptions, NSBezierPath, NSColor, NSEvent, NSLineCapStyle, NSTrackingArea,
    NSTrackingAreaOptions, NSView, NSWindow, NSWindowButton, NSWindowStyleMask,
};
use objc2_foundation::{NSPoint, NSRect, NSSize};

/// 一颗点的大小（pt）、圆心到圆心的间距、第一颗离窗口左边和顶边的距离。照原型 `.traffic`：
/// 11px、间距 7、离左 8、离顶 16——第三颗右缘 55，落在页面 60px 的图标栏里（`--rail-min`）。
pub(super) const LIGHT_DIAMETER: f64 = 11.0;
pub(super) const LIGHT_PITCH: f64 = 18.0;
pub(super) const LIGHT_LEFT: f64 = 8.0;
pub(super) const LIGHT_TOP: f64 = 16.0;

/// 失焦时三颗都是灰的（系统也这样）：一层半透明中灰——浅色纸面上是浅灰、深色纸面上是深灰，
/// 两套主题都看得见。刻意不跟窗口外观走：页面的深浅主题是页面自己定的，和系统外观可以不一致。
const INACTIVE: (f64, f64, f64, f64) = (0.5, 0.5, 0.5, 0.38);
/// 悬停时符号的颜色、按下时压暗的那一层。
const GLYPH: (f64, f64, f64, f64) = (0.0, 0.0, 0.0, 0.55);
const PRESSED: (f64, f64, f64, f64) = (0.0, 0.0, 0.0, 0.14);

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Kind {
    Close,
    Minimize,
    Zoom,
}

const KINDS: [Kind; 3] = [Kind::Close, Kind::Minimize, Kind::Zoom];

impl Kind {
    /// 窗口是主窗时的底色，照原型（#f47b73 / #edbe5b / #79c58b）。
    fn fill(self) -> (f64, f64, f64, f64) {
        match self {
            Kind::Close => (244.0 / 255.0, 123.0 / 255.0, 115.0 / 255.0, 1.0),
            Kind::Minimize => (237.0 / 255.0, 190.0 / 255.0, 91.0 / 255.0, 1.0),
            Kind::Zoom => (121.0 / 255.0, 197.0 / 255.0, 139.0 / 255.0, 1.0),
        }
    }

    /// 悬停时圆里的符号：×、一横、缩放的两个小三角。
    fn draw_glyph(self, circle: NSRect) {
        let (cx, cy) = (circle.origin.x + circle.size.width / 2.0, circle.origin.y + circle.size.height / 2.0);
        fill(GLYPH);
        match self {
            Kind::Close => {
                stroke_line(NSPoint::new(cx - 2.5, cy - 2.5), NSPoint::new(cx + 2.5, cy + 2.5));
                stroke_line(NSPoint::new(cx - 2.5, cy + 2.5), NSPoint::new(cx + 2.5, cy - 2.5));
            }
            Kind::Minimize => stroke_line(NSPoint::new(cx - 2.8, cy), NSPoint::new(cx + 2.8, cy)),
            Kind::Zoom => {
                fill_triangle(
                    NSPoint::new(cx - 0.6, cy + 0.6),
                    NSPoint::new(cx - 0.6, cy + 3.6),
                    NSPoint::new(cx - 3.6, cy + 0.6),
                );
                fill_triangle(
                    NSPoint::new(cx + 0.6, cy - 0.6),
                    NSPoint::new(cx + 0.6, cy - 3.6),
                    NSPoint::new(cx + 3.6, cy - 0.6),
                );
                stroke_line(NSPoint::new(cx - 3.9, cy + 3.9), NSPoint::new(cx + 3.9, cy - 3.9));
            }
        }
    }
}

fn fill(colour: (f64, f64, f64, f64)) {
    let (r, g, b, a) = colour;
    NSColor::colorWithSRGBRed_green_blue_alpha(r, g, b, a).setFill();
}

fn stroke_line(from: NSPoint, to: NSPoint) {
    let path = NSBezierPath::bezierPath();
    path.moveToPoint(from);
    path.lineToPoint(to);
    path.setLineWidth(1.2);
    path.setLineCapStyle(NSLineCapStyle::Round);
    path.stroke();
}

fn fill_triangle(a: NSPoint, b: NSPoint, c: NSPoint) {
    let path = NSBezierPath::bezierPath();
    path.moveToPoint(a);
    path.lineToPoint(b);
    path.lineToPoint(c);
    path.closePath();
    path.fill();
}

/// 三颗点合占的一块「位」（窗口最外层视图的坐标系：原点在左下，``window_height`` 是它的高度）：
/// 从第一颗圆的左上方半个间距起，宽 = 3 × 间距、高 = 间距，每颗圆在自己的小格子里居中。
/// 鼠标在这块位里（含点与点之间的缝）都算悬停，符号不会在点与点之间闪进闪出；
/// 缝里的点击不算点（见 ``hit_test``），落到下面的标题栏去拖窗口。
pub(super) fn slot_frame(window_height: f64) -> NSRect {
    let inset = (LIGHT_PITCH - LIGHT_DIAMETER) / 2.0;
    NSRect::new(
        NSPoint::new(LIGHT_LEFT - inset, window_height - LIGHT_TOP - LIGHT_DIAMETER - inset),
        NSSize::new(LIGHT_PITCH * KINDS.len() as f64, LIGHT_PITCH),
    )
}

/// 第 ``index`` 颗圆在位自己的坐标系里的位置（原点在位左下）。
fn circle_in_slot(index: usize) -> NSRect {
    let inset = (LIGHT_PITCH - LIGHT_DIAMETER) / 2.0;
    NSRect::new(
        NSPoint::new(inset + index as f64 * LIGHT_PITCH, inset),
        NSSize::new(LIGHT_DIAMETER, LIGHT_DIAMETER),
    )
}

/// 三颗圆在窗口里的位置（最外层视图的坐标系），按左、中、右排。只有单测拿它核对落点。
#[cfg(test)]
pub(super) fn circle_frames(window_height: f64) -> [NSRect; 3] {
    let slot = slot_frame(window_height);
    [0, 1, 2].map(|index| {
        let circle = circle_in_slot(index);
        NSRect::new(
            NSPoint::new(slot.origin.x + circle.origin.x, slot.origin.y + circle.origin.y),
            circle.size,
        )
    })
}

fn contains(rect: NSRect, point: NSPoint) -> bool {
    point.x >= rect.origin.x && point.x <= rect.origin.x + rect.size.width
        && point.y >= rect.origin.y && point.y <= rect.origin.y + rect.size.height
}

struct Ivars {
    /// 鼠标在三颗圆那块位里：三颗一起亮出符号（和系统一样，悬停一组出三个）。
    hover: Cell<bool>,
    /// 按着的那一颗（``u8::MAX`` = 没按）。
    pressed: Cell<u8>,
    tracking: RefCell<Option<Retained<NSTrackingArea>>>,
}

define_class!(
    // SAFETY: 父类 NSView 没有子类化要求；这个类不实现 Drop（实例变量的释放由宏生成）。
    #[unsafe(super(NSView))]
    #[thread_kind = MainThreadOnly]
    #[name = "DLTrafficLights"]
    #[ivars = Ivars]
    struct TrafficLights;

    impl TrafficLights {
        #[unsafe(method(drawRect:))]
        fn draw_rect(&self, _dirty: NSRect) {
            // 失焦变灰——照系统的样子
            let key = self.window().is_some_and(|window| window.isKeyWindow());
            let hover = self.ivars().hover.get();
            let pressed = self.ivars().pressed.get();
            for (index, kind) in KINDS.iter().enumerate() {
                let circle = circle_in_slot(index);
                let oval = NSBezierPath::bezierPathWithOvalInRect(circle);
                fill(if key { kind.fill() } else { INACTIVE });
                oval.fill();
                if pressed == index as u8 {
                    fill(PRESSED);
                    oval.fill();
                }
                if hover {
                    kind.draw_glyph(circle);
                }
            }
        }

        #[unsafe(method(isOpaque))]
        fn is_opaque(&self) -> bool {
            false
        }

        /// 整块位一个跟踪区：只在主窗里生效（系统的红绿灯也是主窗才出符号）。
        #[unsafe(method(updateTrackingAreas))]
        fn update_tracking_areas(&self) {
            if let Some(old) = self.ivars().tracking.borrow_mut().take() {
                self.removeTrackingArea(&old);
            }
            let options =
                NSTrackingAreaOptions::MouseEnteredAndExited | NSTrackingAreaOptions::ActiveInKeyWindow | NSTrackingAreaOptions::InVisibleRect;
            // SAFETY: 初始化器配 ``alloc()``；owner 是自己（比跟踪区活得久），不带 user info。
            let area = unsafe {
                NSTrackingArea::initWithRect_options_owner_userInfo(
                    NSTrackingArea::alloc(),
                    self.bounds(),
                    options,
                    Some(self),
                    None,
                )
            };
            self.addTrackingArea(&area);
            *self.ivars().tracking.borrow_mut() = Some(area);
        }

        #[unsafe(method(mouseEntered:))]
        fn mouse_entered(&self, _event: &NSEvent) {
            self.ivars().hover.set(true);
            self.setNeedsDisplay(true);
        }

        #[unsafe(method(mouseExited:))]
        fn mouse_exited(&self, _event: &NSEvent) {
            self.ivars().hover.set(false);
            self.ivars().pressed.set(u8::MAX);
            self.setNeedsDisplay(true);
        }

        /// 窗口不是主窗时，第一下点击也直接生效（系统按钮一样）
        #[unsafe(method(acceptsFirstMouse:))]
        fn accepts_first_mouse(&self, _event: Option<&NSEvent>) -> bool {
            true
        }

        #[unsafe(method(mouseDownCanMoveWindow))]
        fn mouse_down_can_move_window(&self) -> bool {
            false
        }

        /// 只有圆的那 11×11 才算「点得到」；位里其余地方放行给标题栏。
        /// （这个宏只转方法的最后一个表达式，函数体里不能提前 return。）
        #[unsafe(method_id(hitTest:))]
        fn hit_test(&self, point: NSPoint) -> Option<Retained<NSView>> {
            // 这个点在父视图的坐标系里（不是窗口坐标）：按自己的位置换算过来
            let origin = self.frame().origin;
            let local = NSPoint::new(point.x - origin.x, point.y - origin.y);
            let hit = KINDS.iter().enumerate().any(|(index, _)| contains(circle_in_slot(index), local));
            hit.then(|| Retained::from(self as &NSView))
        }

        #[unsafe(method(mouseDown:))]
        fn mouse_down(&self, event: &NSEvent) {
            if let Some(index) = self.light_at(event) {
                self.ivars().pressed.set(index as u8);
                self.setNeedsDisplay(true);
            }
        }

        /// 按下后松手还在同一颗圆里才触发；中途挪出去就作废（系统按钮一样）。
        #[unsafe(method(mouseUp:))]
        fn mouse_up(&self, event: &NSEvent) {
            let pressed = self.ivars().pressed.replace(u8::MAX);
            self.setNeedsDisplay(true);
            let Some(index) = self.light_at(event) else { return };
            if index as u8 != pressed {
                return;
            }
            let Some(window) = self.window() else { return };
            match KINDS[index] {
                Kind::Close => window.performClose(None),
                Kind::Minimize => window.performMiniaturize(None),
                Kind::Zoom => window.performZoom(None),
            }
        }
    }

    unsafe impl NSObjectProtocol for TrafficLights {}
);

impl TrafficLights {
    /// 建一块视图（先放好实例变量，再走父类的 ``initWithFrame:``）。
    fn new(frame_rect: NSRect) -> Retained<Self> {
        let main_thread = MainThreadMarker::new().expect("MainThreadOnly 类的方法只在主线程上调");
        let this = Self::alloc(main_thread).set_ivars(Ivars {
            hover: Cell::new(false),
            pressed: Cell::new(u8::MAX),
            tracking: RefCell::new(None),
        });
        unsafe { msg_send![super(this), initWithFrame: frame_rect] }
    }

    /// 这一记鼠标事件落在哪颗圆上（窗口坐标 → 位自己的坐标）。
    fn light_at(&self, event: &NSEvent) -> Option<usize> {
        let local = self.convertPoint_fromView(event.locationInWindow(), None);
        KINDS.iter().enumerate().find_map(|(index, _)| contains(circle_in_slot(index), local).then_some(index))
    }
}

/// 窗口最外层视图（NSThemeFrame）：标题栏和内容视图都在它里面，三颗小点挂在它上面，盖在网页之上。
fn theme_view(ns_window: &NSWindow) -> Option<Retained<NSView>> {
    ns_window.contentView().and_then(|content| unsafe { content.superview() })
}

fn find(theme: &NSView) -> Option<Retained<TrafficLights>> {
    let found = theme
        .subviews()
        .iter()
        .find(|sub| std::ptr::eq(sub.class(), TrafficLights::class()))?;
    // SAFETY: 刚按类对象比过，它就是我们这个类的实例；theme 持有着它，这里借用期间不会消失。
    Some(unsafe { Retained::retain(Retained::as_ptr(&found).cast_mut().cast())? })
}

/// 给面板窗口装上三颗自绘小点，并把系统那三颗藏起来。幂等：装过就只重摆位置。
///
/// 窗口尺寸变化、拿到/失去焦点、进出全屏之后要再调一次（见 ``macos.rs`` 的
/// ``finish_window`` / ``on_panel_window_event``——窗口库在进/出全屏走完之后各发一次尺寸变化）：
/// 位置按窗口高度重算，顺带重画一遍颜色。全屏时反过来——系统那三颗归位（见文件头），小点藏起来。
/// 只能在主线程上调。
pub(super) fn apply(ns_window: &NSWindow) {
    let Some(theme) = theme_view(ns_window) else { return };
    let full_screen = ns_window.styleMask().contains(NSWindowStyleMask::FullScreen);
    for kind in [
        NSWindowButton::CloseButton,
        NSWindowButton::MiniaturizeButton,
        NSWindowButton::ZoomButton,
    ] {
        if let Some(button) = ns_window.standardWindowButton(kind) {
            button.setHidden(!full_screen);
        }
    }
    let view = match find(&theme) {
        Some(view) => view,
        None => {
            let view = TrafficLights::new(slot_frame(theme.frame().size.height));
            // 窗口变高变矮时贴着顶边走；横向位置不变
            view.setAutoresizingMask(NSAutoresizingMaskOptions::ViewMinYMargin);
            theme.addSubview(&view);
            view
        }
    };
    view.setFrame(slot_frame(theme.frame().size.height));
    view.setHidden(full_screen);
    view.setNeedsDisplay(true);
}
