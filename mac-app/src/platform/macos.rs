//! 平台差异收口 · macOS 实现（接口清单见 platform 模块说明）。
//!
//! 这里的一切都是从 main.rs 原样搬过来的——「macOS 路径行为不变」是这次拆分
//! 的红线（2026-12-12）：搬的是位置，不是逻辑。

use std::path::{Path, PathBuf};
use std::process::{Child, Command};
use std::time::{Duration, Instant};

/// 窗口标题：空标题 + 透明标题栏（Overlay），标题区由页面自绘（红绿灯叠在其上）。
pub const WINDOW_TITLE: &str = "";

/// 平台解释器相对路径（bundle 内）：macOS=uv venv 布局。
pub const PYTHON_REL: &str = "runtime/python/bin/python3";

pub fn default_root() -> PathBuf {
    let home = std::env::var("HOME").unwrap_or_else(|_| "/tmp".into());
    PathBuf::from(home).join("Library/Application Support/DigitalLife/root")
}

/// 并入引擎进程的环境变量。macOS 本就是 UTF-8 区域，无需补——空表。
pub fn engine_env() -> Vec<(&'static str, String)> {
    Vec::new()
}

/// 引擎进程隔离：另起进程组（壳被硬杀时信号处理器可 kill(-pgid) 端整树）。
pub fn configure_engine_command(cmd: &mut Command) {
    use std::os::unix::process::CommandExt;
    cmd.process_group(0);
}

/// 引擎树随壳共存亡的绑定。macOS 不用额外绑：进程组（configure_engine_command）
/// + SIGTERM/SIGINT 处理器（install_signal_handlers）已经覆盖；壳被 SIGKILL 时
/// 引擎留活是设计内（下次启动 adopt 收编，不白烧重启次数）。
pub fn tie_engine_to_shell(_child: &Child) -> bool {
    true
}

pub fn pid_alive(pid: u32) -> bool {
    // kill(pid, 0)：0=存活（含未 reap 的 zombie，zombie 由 try_wait 收割）
    unsafe { libc::kill(pid as libc::pid_t, 0) == 0 }
}

/// pid 文件里登记的引擎 master 还活着吗（收编遗留引擎的判据）。
///
/// macOS 上引擎在壳被 SIGKILL 后留活是设计内，pid 文件就是准的——只看存活，
/// 与拆分前 main.rs 的判据一字不差（Windows 上 PID 回收快，那边还要核进程映像，
/// 见 windows.rs 同名函数）。
pub fn recorded_engine_alive(pid: u32, _python: &Path) -> bool {
    pid_alive(pid)
}

/// 优雅停引擎整棵树（阻塞）：进程组 TERM → 有界等 0.5s → SIGKILL。
/// ``exited`` 回查 master 是否已退（spawn 模式查 Child 句柄，adopt 模式查 pid）。
pub fn stop_engine_tree(pid: u32, exited: &dyn Fn() -> bool) {
    // -pgid：master + supervisor 的 instance worker 一起收
    unsafe {
        libc::kill(-(pid as libc::pid_t), libc::SIGTERM);
    }
    // zhp 2026-11-06："退出应该 1 秒"——数据全部实时落盘，TERM 只给 0.5s
    // sqlite flush 余地，到点 SIGKILL；窗口先藏（RunEvent::ExitRequested），
    // 用户体感秒退。
    let deadline = Instant::now() + Duration::from_millis(500);
    loop {
        if exited() {
            break; // 已退出
        }
        if Instant::now() >= deadline {
            unsafe {
                libc::kill(-(pid as libc::pid_t), libc::SIGKILL);
            }
            eprintln!("[shell] engine SIGKILL after 0.5s");
            break;
        }
        std::thread::sleep(Duration::from_millis(50));
    }
}

/// 秒退版停引擎树（RunEvent::Exit）：SIGKILL 进程组，不等收尾。
pub fn kill_engine_tree_now(pid: u32) {
    unsafe {
        libc::kill(-(pid as libc::pid_t), libc::SIGKILL);
    }
    eprintln!("[shell] exit → SIGKILL engine group pid={pid} (detached)");
}

/// 只发 TERM（信号处理器路径：让 aiohttp/supervisor 自己收尾）。
pub fn term_engine_tree(pid: u32) {
    unsafe {
        libc::kill(-(pid as libc::pid_t), libc::SIGTERM);
    }
}

/// 立即退出进程（信号处理器里不能走正常析构）。
pub fn exit_now(code: i32) -> ! {
    unsafe { libc::_exit(code) }
}

/// SIGTERM/SIGINT 处理器注册。处理器里只允许 async-signal-safe 的调用
/// （原子读 + kill + _exit），所以 ``on_signal`` 的正文也必须守这条。
pub fn install_signal_handlers(on_signal: extern "C" fn(libc::c_int)) {
    unsafe {
        let mut sa: libc::sigaction = std::mem::zeroed();
        sa.sa_sigaction = on_signal as *const () as libc::sighandler_t;
        sa.sa_flags = libc::SA_RESTART;
        libc::sigaction(libc::SIGTERM, &sa, std::ptr::null_mut());
        libc::sigaction(libc::SIGINT, &sa, std::ptr::null_mut());
    }
}

/// 面板浏览器参数（对齐 Windows 的 panel_browser_args 接口）：WKWebView 没有
/// 这套环境变量/浏览器参数语义，恒 None——开窗处不接管。
pub fn panel_browser_args(_env_value: Option<&str>) -> Option<String> {
    None
}

pub fn panel_browser_args_from_env() -> Option<String> {
    None
}

/// 壳自身 stderr → {ROOT}/var/logs/shell-stderr.log（1.5.9 zhp"壳崩溃排障无门"）
/// dup2 整体重定向：一处接线管全部 eprintln（Rust panic 钩子/系统库 stderr 同落），
/// 失败静默保持原样（排障通道不能反过来变成启动故障）。
pub fn redirect_stderr_to_log(root: &Path) {
    let log_dir = root.join("var/logs");
    if std::fs::create_dir_all(&log_dir).is_err() {
        return;
    }
    let Ok(f) = std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(log_dir.join("shell-stderr.log"))
    else {
        return;
    };
    use std::os::unix::io::AsRawFd;
    unsafe {
        libc::dup2(f.as_raw_fd(), 2);
    }
    eprintln!("── shell start {} ──", crate::chrono_like_ts());
}

/// 资源目录兜底（tauri 的 resource_dir 在启动路径含符号链接祖先时会拒绝——
/// 其 STARTING_BINARY 出于安全对 macOS 拒 symlink，如直接运行 /tmp/… 而 /tmp 是
/// /private/tmp 的软链）：按 bundle 布局从 exe 位置手动解析。
/// ``exe`` 为已 canonicalize 的可执行文件路径。
pub fn resource_dir_fallback(exe: &Path) -> Result<PathBuf, String> {
    let res = exe
        .parent()
        .and_then(|c| c.parent())
        .map(|c| c.join("Resources"))
        .ok_or_else(|| "exe 不在 Contents/MacOS 下".to_string())?;
    if res.is_dir() {
        Ok(res)
    } else {
        Err(format!("Resources 不存在: {}", res.display()))
    }
}

/// 面板窗口的平台样式。macOS：透明标题栏（红绿灯叠在页面自绘的标题区上）。
pub fn prepare_window<'a, R: tauri::Runtime, M: tauri::Manager<R>>(
    b: tauri::WebviewWindowBuilder<'a, R, M>,
) -> tauri::WebviewWindowBuilder<'a, R, M> {
    b.title(WINDOW_TITLE).title_bar_style(tauri::TitleBarStyle::Overlay)
}

// 本文件是 mod.rs 用 `#[path]` 挂进来的，子模块默认也去 platform/ 根下找——路径照样写明，
// 文件才能归在 macos/ 目录里（本文件只在 macOS 上编译，这个模块也就只进 macOS）。
#[path = "macos/traffic_lights.rs"]
mod traffic_lights;

/// 面板窗口建成后的平台收尾：把左上角系统的三颗窗口按钮换成自绘的 11pt 小点、收回图标栏
/// （为什么不在系统那三颗上改，见 ``traffic_lights``）。
///
/// 窗口尺寸变化、进出全屏、焦点变化之后还要再调一次（``on_panel_window_event``）：位置按窗口
/// 高度重算，顺带按主窗/非主窗重画颜色；全屏时反过来——系统那三颗归位、小点藏起来（见 ``traffic_lights``）。
/// AppKit 的窗口视图只能在主线程上动，而建窗的调用方不一定在主线程——丢回主线程做。
pub fn finish_window(window: &tauri::WebviewWindow) {
    let Ok(raw) = window.ns_window() else { return };
    // 闭包要能跨线程（Send）：裸指针带着走不了，按整数带过去。
    let raw = raw as usize;
    let _ = window.run_on_main_thread(move || {
        // 面板窗口只建一次、关窗=隐藏（main.rs open_panel），主线程上借用期间它不会消失。
        let ns_window = unsafe { &*(raw as *const objc2_app_kit::NSWindow) };
        traffic_lights::apply(ns_window);
    });
}

/// 面板窗口事件的平台侧处理：尺寸变化（含进出全屏——窗口库在进/出全屏走完之后各发一次，
/// 趁这一下把系统三颗和自绘小点对调）和焦点变化（主窗/非主窗颜色不同）之后重摆一次 ``finish_window``。
pub fn on_panel_window_event(window: &tauri::WebviewWindow, event: &tauri::WindowEvent) {
    match event {
        tauri::WindowEvent::Resized(_) | tauri::WindowEvent::Focused(_) => finish_window(window),
        _ => {}
    }
}

/// 页面能力声明（壳→页面的握手内容，页面照它选路径，不自己猜系统）。
pub fn page_capabilities() -> serde_json::Value {
    serde_json::json!({
        "os": "macos",
        "native_voice": true,     // 语音由壳原生链承担（cpal/AEC3/VPIO）
        "voice_autostart": true,  // 启动即可自动恢复上次收音状态（原生链不受浏览器手势限制）
    })
}

/// 系统设置页地址：电脑控制 TCC 授权引导（target=screen 屏幕录制 | ax 辅助功能 |
/// 其余=隐私总面板）。
pub fn system_settings_url(target: &str) -> Result<String, String> {
    Ok(match target {
        "screen" => "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture",
        "ax" => "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
        _ => "x-apple.systempreferences:com.apple.preference.security?Privacy",
    }
    .to_string())
}

/// 应用菜单栏。macOS 必须建默认菜单（2026-11-14 粘贴根修：Tauri 2 不再自动建——
/// 无 Edit 菜单则 Cmd+C/V/X/A/Z 加速器到不了 WKWebView，输入框粘贴文本全废；
/// Menu::default 即 macOS 全套标准项）。
pub fn app_menu(app: &tauri::AppHandle) -> tauri::Result<Option<tauri::menu::Menu<tauri::Wry>>> {
    Ok(Some(tauri::menu::Menu::default(app)?))
}

/// 托盘右键菜单。macOS 不挂（左键点击呼出/收起面板；退出走 Cmd+Q / Dock 菜单）。
pub fn tray_menu(_app: &tauri::AppHandle) -> tauri::Result<Option<tauri::menu::Menu<tauri::Wry>>> {
    Ok(None)
}

pub fn on_tray_menu_event(_app: &tauri::AppHandle, _event: &tauri::menu::MenuEvent, _port: u16) {}

/// 启动期平台插件。macOS 无需（单实例由 LaunchServices 保证）——原样返回。
pub fn prime_builder(b: tauri::Builder<tauri::Wry>) -> tauri::Builder<tauri::Wry> {
    b
}

#[cfg(all(test, target_os = "macos"))]
mod traffic_light_tests {
    use super::traffic_lights::{circle_frames, slot_frame, LIGHT_DIAMETER, LIGHT_PITCH, LIGHT_TOP};

    /// 页面图标栏的宽度（index.html 的 `--rail-min`）：量「第三颗有没有伸出图标栏」用的真值。
    const RAIL_WIDTH: f64 = 60.0;

    /// 三颗圆整体落在页面的图标栏里（第三颗右缘 ≤ 栏宽）、等距不重叠，离窗顶正好 LIGHT_TOP；
    /// 鼠标那块「位」正好包住三颗圆、也不出栏——栏宽跟着 index.html 的 `--rail-min` 走，两边一起改。
    #[test]
    fn lights_stay_inside_the_rail() {
        let window_height = 680.0;
        let frames = circle_frames(window_height);
        for (i, f) in frames.iter().enumerate() {
            assert!((f.size.width - LIGHT_DIAMETER).abs() < 1e-9);
            assert!((f.size.height - LIGHT_DIAMETER).abs() < 1e-9);
            assert!(f.origin.x >= 0.0 && f.origin.x + f.size.width <= RAIL_WIDTH,
                    "第 {i} 颗伸出图标栏: {f:?}");
            let top = window_height - (f.origin.y + f.size.height);
            assert!((top - LIGHT_TOP).abs() < 1e-9, "第 {i} 颗离窗顶 {top}，应为 {LIGHT_TOP}");
        }
        let pitch = frames[1].origin.x - frames[0].origin.x;
        assert!((pitch - LIGHT_PITCH).abs() < 1e-9 && pitch >= LIGHT_DIAMETER, "间距 {pitch} 让两颗叠上了");
        let slot = slot_frame(window_height);
        assert!(slot.origin.x >= 0.0 && slot.origin.x + slot.size.width <= RAIL_WIDTH,
                "悬停的那块位伸出图标栏: {slot:?}");
        for f in &frames {
            let inside = f.origin.x >= slot.origin.x
                && f.origin.x + f.size.width <= slot.origin.x + slot.size.width
                && f.origin.y >= slot.origin.y
                && f.origin.y + f.size.height <= slot.origin.y + slot.size.height;
            assert!(inside, "圆 {f:?} 没有落进位 {slot:?} 里");
        }
    }

    /// 窗口变高变矮：三颗贴着顶边走，横向不动。
    #[test]
    fn lights_follow_the_top_edge() {
        let tall = circle_frames(680.0);
        let short = circle_frames(500.0);
        for (a, b) in tall.iter().zip(short.iter()) {
            assert_eq!(a.origin.x, b.origin.x);
            assert!((a.origin.y - b.origin.y - 180.0).abs() < 1e-9);
        }
    }
}
