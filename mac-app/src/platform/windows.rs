//! 平台差异收口 · Windows 实现（接口清单见 platform 模块说明）。
//!
//! 每条差异都写明「对应 macOS 的什么」，双端同步时对着看：
//! - 进程隔离：mac=另起进程组（信号可打到整组）；Windows 没有进程组信号 →
//!   CREATE_NEW_PROCESS_GROUP|CREATE_NO_WINDOW + taskkill /T 收树。
//! - 引擎树随壳共存亡：mac=进程组+信号处理器；Windows=Job Object
//!   （KILL_ON_JOB_CLOSE）。壳无论怎么死——正常退出 / 被安装器结束 / 任务管理器
//!   强杀 / 崩溃——系统自动收掉引擎及其全部子孙。2026-12-12 补的缺口：NSIS
//!   升级安装只结束壳进程，旧引擎此前会变孤儿继续跑旧代码，新壳启动还会把它
//!   当遗留引擎收编。
//! - 壳日志：mac=dup2 重定向 stderr；Windows GUI 子系统没有 stderr 句柄
//!   （eprintln 被 Rust std 静默丢弃，壳等于全盲）→ SetStdHandle 指到日志文件。
//!   Rust std 每次写都重新取标准句柄，专门追踪运行中的 SetStdHandle
//!   （rust-lang/rust#40490），所以一处接线管全部 eprintln。
//! - 退出入口：mac=Cmd+Q / Dock 菜单；Windows 没有应用菜单 → 托盘右键菜单给
//!   「显示主窗口 / 退出」，且不建默认菜单栏（WebView2 原生支持 Ctrl+C/V，菜单栏
//!   只是多占一条）。
//! - 单实例：mac=LaunchServices 天然单实例；Windows 双击两次会起两个壳——第二个
//!   把同一个引擎当遗留进程收编，谁先退出都会把引擎带走 → 单实例插件把第二次
//!   启动转成「呼出已有窗口」。
//! - 引擎环境：mac=什么都不补（本就 UTF-8）；Windows=Python UTF-8 模式 + 字节码
//!   缓存挪出安装目录（见 engine_env）。
//! - 页面语音：mac=壳原生语音链；Windows 没有原生链 → 页面走 WebView 链路
//!   （getUserMedia → 引擎 web_voice）。麦克风/自动播放权限由壳直接放行：WebView2
//!   没有系统弹窗可点，不处理就是默认拒绝。

use std::path::{Path, PathBuf};
use std::process::{Child, Command};
use std::sync::OnceLock;

use tauri::{Manager, Runtime, WebviewWindowBuilder};
use tauri::menu::{Menu, MenuEvent, MenuItem};
use tauri::webview::{PermissionKind, PermissionResponse};
use windows_sys::Win32::Foundation::{CloseHandle, HANDLE, STILL_ACTIVE};

/// 窗口标题：Windows 是系统标准标题栏，得有名字（mac 用空标题+透明标题栏）。
pub const WINDOW_TITLE: &str = "Digital Life";

/// 平台解释器相对路径（bundle 内）：Windows 打包布局=embeddable python 平铺
/// （runtime/python/python.exe，见 package 脚本）。
pub const PYTHON_REL: &str = "runtime/python/python.exe";

/// creationflags：独立 Ctrl-C/Ctrl-Break 组 + 不弹控制台黑窗。
const CREATE_NEW_PROCESS_GROUP: u32 = 0x200;
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

const TRAY_SHOW: &str = "dl-tray-show";
const TRAY_QUIT: &str = "dl-tray-quit";

pub fn default_root() -> PathBuf {
    let appdata = std::env::var("APPDATA")
        .unwrap_or_else(|_| std::env::var("USERPROFILE").unwrap_or_default());
    PathBuf::from(appdata).join("DigitalLife").join("root")
}

/// 并入引擎进程的环境变量：Python 的 UTF-8 模式 + 字节码缓存挪出安装目录。
///
/// UTF-8 模式：系统默认编码是 cp936/cp1252，引擎里中文日志/配置读写不补这一手
/// 就是乱码或 UnicodeEncodeError。
/// PYTHONPYCACHEPREFIX：Python 默认在每个包旁边写 __pycache__——包按用户安装，
/// 安装目录用户可写，运行期间就一直被写；而卸载器只删安装清单里的文件，这些
/// 缓存卸完留在原地。挪到用户数据区之后安装目录运行期间不被写、卸载即净。
/// 必须是绝对路径（相对的会跟着 cwd 走），拿不到 %LOCALAPPDATA% 就不设。
/// （与引擎侧 infrastructure/platform_compat.py 的 engine_child_env 同一份约定；
/// macOS 什么都不补——见 macos.rs 的同名函数。）
pub fn engine_env() -> Vec<(&'static str, String)> {
    let mut env = vec![("PYTHONUTF8", "1".into()), ("PYTHONIOENCODING", "utf-8".into())];
    if let Some(prefix) = pycache_prefix(std::env::var("LOCALAPPDATA").ok().as_deref()) {
        env.push(("PYTHONPYCACHEPREFIX", prefix));
    }
    env
}

/// 字节码缓存目录 %LOCALAPPDATA%\DigitalLife\cache\bytecode。基目录缺失或空白
/// → None（拼不出绝对路径就不设）。
fn pycache_prefix(local_appdata: Option<&str>) -> Option<String> {
    let base = local_appdata.map(str::trim).filter(|s| !s.is_empty())?;
    Some(format!(r"{}\DigitalLife\cache\bytecode", base.trim_end_matches('\\')))
}

/// 引擎进程隔离：独立 Ctrl 组 + 不弹黑窗（收树语义由 taskkill /T 提供）。
pub fn configure_engine_command(cmd: &mut Command) {
    use std::os::windows::process::CommandExt;
    cmd.creation_flags(CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW);
}

/// 引擎 Job（KILL_ON_JOB_CLOSE）。句柄常驻不关——壳进程结束时系统替它关，
/// 整棵引擎树随之被收。取不到（极罕见）时为 None，退回「只有退出时 taskkill」
/// 的旧语义，不影响启动。
static ENGINE_JOB: OnceLock<Option<usize>> = OnceLock::new();

fn engine_job() -> Option<HANDLE> {
    use windows_sys::Win32::System::JobObjects::{
        CreateJobObjectW, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
        JobObjectExtendedLimitInformation, SetInformationJobObject,
    };
    ENGINE_JOB
        .get_or_init(|| unsafe {
            let job = CreateJobObjectW(std::ptr::null(), std::ptr::null());
            if job.is_null() {
                return None;
            }
            let mut info: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = std::mem::zeroed();
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            let ok = SetInformationJobObject(
                job,
                JobObjectExtendedLimitInformation,
                &info as *const _ as *const _,
                std::mem::size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
            );
            if ok == 0 {
                CloseHandle(job);
                return None;
            }
            Some(job as usize)
        })
        .map(|h| h as HANDLE)
}

/// 把刚 spawn 的引擎 master 放进 Job。master 之后的子孙（实例 worker、外部模块
/// 进程）默认继承 Job 成员资格，所以绑这一个就等于绑了整棵树。
/// 返回 false=没绑上（只记日志，不中断启动——见 ENGINE_JOB 注释）。
pub fn tie_engine_to_shell(child: &Child) -> bool {
    use std::os::windows::io::AsRawHandle;
    use windows_sys::Win32::System::JobObjects::AssignProcessToJobObject;

    let Some(job) = engine_job() else { return false };
    unsafe { AssignProcessToJobObject(job, child.as_raw_handle() as HANDLE) != 0 }
}

pub fn pid_alive(pid: u32) -> bool {
    // Windows 无信号探活——OpenProcess+GetExitCodeProcess（STILL_ACTIVE 判活）
    // （windows-sys 0.59：HANDLE=*mut c_void 用 is_null 判；STILL_ACTIVE 在
    //   Foundation 且为 i32——探针仓实证，CI cargo 失败的真因之一）
    use windows_sys::Win32::System::Threading::{
        GetExitCodeProcess, OpenProcess, PROCESS_QUERY_LIMITED_INFORMATION,
    };
    unsafe {
        let h = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid);
        if h.is_null() {
            return false;
        }
        let mut code: u32 = 0;
        let ok = GetExitCodeProcess(h, &mut code);
        CloseHandle(h);
        // STILL_ACTIVE(259)=还没退。方向别写反：返回「已退出」的话，收编遗留引擎
        // 这条路会把活的判成死的（2026-12-12 复查抓出来的笔误，本机永远走不到
        // 这一行，只有 Windows 单测能拦）。
        ok != 0 && code == STILL_ACTIVE as u32
    }
}

/// 进程映像全路径（QueryFullProcessImageNameW）；进程不在/查不到 → None。
fn process_image_path(pid: u32) -> Option<PathBuf> {
    use windows_sys::Win32::System::Threading::{
        OpenProcess, QueryFullProcessImageNameW, PROCESS_QUERY_LIMITED_INFORMATION,
    };
    unsafe {
        let h = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid);
        if h.is_null() {
            return None;
        }
        let mut buf = [0u16; 1024];
        let mut len = buf.len() as u32;
        let ok = QueryFullProcessImageNameW(h, 0, buf.as_mut_ptr(), &mut len);
        CloseHandle(h);
        if ok == 0 {
            return None;
        }
        Some(PathBuf::from(String::from_utf16_lossy(&buf[..len as usize])))
    }
}

/// 两个路径指向同一个文件吗（大小写、8.3 短名、斜杠方向都不敏感）。
fn same_file(a: &Path, b: &Path) -> bool {
    match (std::fs::canonicalize(a), std::fs::canonicalize(b)) {
        (Ok(x), Ok(y)) => x == y,
        _ => a.to_string_lossy().eq_ignore_ascii_case(&b.to_string_lossy()),
    }
}

/// pid 文件里登记的引擎 master 还活着吗（收编遗留引擎的判据）。
///
/// 只看「活着」不够：Windows 的 PID 回收很快——壳被强杀后引擎树随 Job 一起死、
/// pid 文件却留着，下次启动那个号很可能已经被别的进程（甚至新壳自己）占用。
/// 认错了就会把无关进程当引擎「收编」，从此不再拉引擎，面板一直连不上。所以
/// 再核一眼进程映像：得是 bundle 里那个解释器（``python``）。
/// 查不到映像一律按「不是」处理——Job 机制下引擎不会比壳活得久，宁可重新拉。
pub fn recorded_engine_alive(pid: u32, python: &Path) -> bool {
    if !pid_alive(pid) {
        return false;
    }
    process_image_path(pid).is_some_and(|image| same_file(&image, python))
}

#[cfg(all(test, target_os = "windows"))]
mod windows_tests {
    use super::*;

    /// 探活方向：自己必活；刚拉起的子进程判活；已退出但句柄还在父进程手里
    /// （进程对象没销毁、退出码读得到）的子进程必判死——收编遗留引擎靠的就是
    /// 这一判。只连着跑的 Windows 上才有意义，macOS 上整个模块不编译。
    ///
    /// 子进程故意用「不叫它就不退」的：拿「起来就退」的进程判活是在和调度赛跑——
    /// runner 一忙，查的时候它已经退了，这条就偶发红（它挂在「包可不可用」的判定里）。
    #[test]
    fn pid_alive_is_true_for_live_and_false_for_exited() {
        use std::os::windows::process::CommandExt;
        assert!(pid_alive(std::process::id()), "本进程总该判活");
        let mut child = std::process::Command::new("ping")
            .args(["-n", "60", "127.0.0.1"])
            .stdin(std::process::Stdio::null())
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .creation_flags(CREATE_NO_WINDOW)
            .spawn()
            .expect("spawn ping");
        let pid = child.id();
        assert!(pid_alive(pid), "刚拉起的子进程应判活");
        child.kill().expect("kill ping");
        child.wait().expect("wait ping");
        assert!(!pid_alive(pid), "已退出的子进程（句柄未关）应判死");
        // 句柄关掉之后不再拿这个号判死：号已经还回系统，随时可能分给别的进程。
        // 「号根本不存在」这一路由一个系统永远不会用的号来验。
        drop(child);
        assert!(!pid_alive(u32::MAX), "不存在的号应判死");
    }

    /// 字节码缓存挪出安装目录（卸载才卸得净）：基目录带不带尾斜杠都拼出同一个
    /// 绝对路径；拼不出绝对路径就不设——相对的缓存目录会跟着 cwd 走，比留在安装
    /// 目录里更糟。
    #[test]
    fn bytecode_cache_prefix_is_absolute_or_absent() {
        assert_eq!(pycache_prefix(Some(r"C:\Users\u\AppData\Local")).as_deref(),
                   Some(r"C:\Users\u\AppData\Local\DigitalLife\cache\bytecode"));
        assert_eq!(pycache_prefix(Some(r"C:\Users\u\AppData\Local\")).as_deref(),
                   Some(r"C:\Users\u\AppData\Local\DigitalLife\cache\bytecode"));
        assert_eq!(pycache_prefix(Some("   ")), None);
        assert_eq!(pycache_prefix(None), None);
    }

    /// pid 文件里的号得是「我们那个解释器」才算自己人：另一个程序占着同一个号，
    /// 活着也不能当引擎收编（PID 回收快，壳被强杀后重开时真会发生）。这里拿
    /// 测试进程自己的映像当「解释器」——判据只看「映像是不是同一个文件」。
    #[test]
    fn recorded_engine_alive_rejects_a_foreign_program_on_that_pid() {
        use std::os::windows::process::CommandExt;
        let python = std::env::current_exe().expect("current_exe");
        assert!(recorded_engine_alive(std::process::id(), &python), "映像对得上：应判活");
        let mut foreign = std::process::Command::new("cmd")
            .args(["/C", "ping", "-n", "60", "127.0.0.1"])
            .stdin(std::process::Stdio::null())
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .creation_flags(CREATE_NO_WINDOW)
            .spawn()
            .expect("spawn cmd");
        let pid = foreign.id();
        assert!(pid_alive(pid), "前提：这个无关进程得活着");
        assert!(!recorded_engine_alive(pid, &python), "活着但不是我们的解释器：不是自己人");
        let _ = foreign.kill();
        foreign.wait().expect("wait cmd");
        assert!(!recorded_engine_alive(pid, &python), "已退出：判死");
    }

    /// 环境变量型浏览器参数必须并进 wry 的默认串，而不是裸传环境值——裸传会
    /// 丢掉 wry 加的两条 disable-features。没有变量/空白 → None（不接管）。
    #[test]
    fn panel_browser_args_merge_env_into_wry_defaults() {
        const WRY_DEFAULT: &str = "--disable-features=msWebOOUI,msPdfOOUI,msSmartScreenProtection";
        assert_eq!(panel_browser_args(None), None);
        assert_eq!(panel_browser_args(Some("   ")), None);
        let merged = panel_browser_args(Some("--remote-debugging-port=9222")).unwrap();
        assert!(merged.starts_with(WRY_DEFAULT), "wry 的默认串必须保留: {merged}");
        assert!(merged.ends_with("--remote-debugging-port=9222"), "环境值必须在末尾: {merged}");
        assert_eq!(panel_browser_args(Some("  --remote-debugging-port=9222  ")).unwrap(), merged,
                   "前后空白要剪掉");
    }
}

/// 收树：taskkill /T /F（数据全部实时落盘——事件/记忆/sqlite WAL 崩溃安全；
/// macOS 的 0.5s TERM 优雅窗在 Windows 无进程组信号等价物，一步硬收）。
fn kill_tree(pid: u32) {
    use std::os::windows::process::CommandExt;
    let _ = Command::new("taskkill")
        .args(["/PID", &pid.to_string(), "/T", "/F"])
        .creation_flags(CREATE_NO_WINDOW)
        .output();
}

/// Windows 没有「优雅停」这一档：``exited`` 回查用不上，直接收树
/// （调用方随后自己 wait 收割 Child 句柄）。
pub fn stop_engine_tree(pid: u32, _exited: &dyn Fn() -> bool) {
    kill_tree(pid);
}

/// 秒退版停引擎树（RunEvent::Exit）。
pub fn kill_engine_tree_now(pid: u32) {
    kill_tree(pid);
    eprintln!("[shell] exit → taskkill /T engine tree pid={pid} (detached)");
}

/// 只发 TERM 的等价物：同样是收树（Windows 上此路径不可达，见
/// install_signal_handlers——留着只为与 macOS 接口对齐）。
pub fn term_engine_tree(pid: u32) {
    kill_tree(pid);
}

pub fn exit_now(code: i32) -> ! {
    std::process::exit(code)
}

/// Windows：GUI 子系统无 SIGTERM/SIGINT（无控制台），清理全走
/// RunEvent::Exit → kill_engine_tree_now。no-op 保持调用点零分支。
pub fn install_signal_handlers(_on_signal: extern "C" fn(i32)) {}

/// 面板 WebView2 的浏览器参数（开窗时并进 additional_browser_args）。
///
/// wry 是无条件显式传参的（不传它也塞自己的默认），WebView2 装载器于是不会
/// 再读 `WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS`——而这份文档承诺的覆盖口正是
/// 调试/自动化接 CDP 的正路（提权运行的应用还明文忽略环境变量型标志，微软
/// 「WebView2 browser flags」文档）。壳自己把这段语义补回来：带了变量就把值
/// 并进参数，同时保留 wry 的默认串——那两条 disable-features 是 wry 为修
/// tauri#1345 / wry#535 加的，不能丢。没带变量 → None（wry 原样默认，行为
/// 不变）。2026-12-13：装包体检的 CDP 调试口两个场景 60s 全连不上，就是它。
/// 默认串与 wry 0.57.1 一致；升级 wry 时对一眼 wry/src/webview2/mod.rs。
pub fn panel_browser_args(env_value: Option<&str>) -> Option<String> {
    let value = env_value.map(str::trim).filter(|s| !s.is_empty())?;
    Some(format!(
        "--disable-features=msWebOOUI,msPdfOOUI,msSmartScreenProtection {value}"
    ))
}

pub fn panel_browser_args_from_env() -> Option<String> {
    let env = std::env::var("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS").ok();
    panel_browser_args(env.as_deref())
}

/// 壳自身 stderr → {ROOT}/var/logs/shell-stderr.log（与 macOS 同一文件名，
/// 排障入口两端一致）。失败静默保持原样（排障通道不能反过来变成启动故障）。
pub fn redirect_stderr_to_log(root: &Path) {
    use std::os::windows::io::AsRawHandle;
    use windows_sys::Win32::System::Console::{SetStdHandle, STD_ERROR_HANDLE};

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
    // 句柄常驻到进程结束：放进堆上不回收（File 一旦析构，后面的 eprintln 全丢）
    let f = Box::leak(Box::new(f));
    unsafe {
        if SetStdHandle(STD_ERROR_HANDLE, f.as_raw_handle() as HANDLE) == 0 {
            return;
        }
    }
    eprintln!("── shell start {} ──", crate::chrono_like_ts());
}

/// 资源目录兜底：Windows 安装布局=资源与 exe 同目录（NSIS）。
/// ``exe`` 为已 canonicalize 的可执行文件路径。
pub fn resource_dir_fallback(exe: &Path) -> Result<PathBuf, String> {
    let res = exe
        .parent()
        .map(|c| c.to_path_buf())
        .ok_or_else(|| "exe 无父目录".to_string())?;
    if res.is_dir() {
        Ok(res)
    } else {
        Err(format!("资源目录不存在: {}", res.display()))
    }
}

/// 面板窗口的平台样式：标准标题栏 + 页面权限放行。
///
/// 页面在 Windows 上走 WebView 链路收音/放音（见模块说明），WebView2 的权限请求
/// 没有系统弹窗，不主动放行就是默认拒绝——麦克风getUserMedia 直接 NotAllowedError。
/// 只放这两样，其余保持 WebView2 默认。
pub fn prepare_window<'a, R: Runtime, M: Manager<R>>(
    b: WebviewWindowBuilder<'a, R, M>,
) -> WebviewWindowBuilder<'a, R, M> {
    b.title(WINDOW_TITLE).on_permission_request(|_w, kind| match kind {
        PermissionKind::Microphone | PermissionKind::Autoplay => PermissionResponse::Allow,
        _ => PermissionResponse::Default,
    })
}

/// 面板窗口建成后的平台收尾。Windows 是系统标准标题栏，窗口按钮不归页面管——无事可做
/// （mac=把系统的红绿灯换成自绘小点、收回图标栏，见 macos.rs 同名函数）。
pub fn finish_window(_window: &tauri::WebviewWindow) {}

/// 面板窗口事件的平台侧处理（mac=尺寸变化、焦点变化后把自绘的红绿灯重摆）；Windows 没有这一步。
pub fn on_panel_window_event(_window: &tauri::WebviewWindow, _event: &tauri::WindowEvent) {}

/// 页面能力声明（壳→页面的握手内容，页面照它选路径，不自己猜系统）。
pub fn page_capabilities() -> serde_json::Value {
    serde_json::json!({
        "os": "windows",
        "native_voice": false,    // 无壳原生语音链，页面走 WebView 链路（引擎 web_voice）
        "voice_autostart": false, // 首版不在启动时自动开收音：等真机验过 WebView2 的
                                 // 收音/放音再放开（放开=改这一个常量）
    })
}

/// 系统设置页地址。Windows 没有逐项的辅助功能/屏幕录制授权页（也没有这类
/// 授权门槛）——统一开「隐私」总面板，target 不区分。
pub fn system_settings_url(_target: &str) -> Result<String, String> {
    Ok("ms-settings:privacy".to_string())
}

/// 应用菜单栏：不建（见模块说明「退出入口」）。
pub fn app_menu(_app: &tauri::AppHandle) -> tauri::Result<Option<Menu<tauri::Wry>>> {
    Ok(None)
}

/// 托盘右键菜单：显示主窗口 / 退出（关窗=隐藏到托盘是双端一致的行为，Windows
/// 没有 Cmd+Q，这里就是正牌退出入口）。
pub fn tray_menu(app: &tauri::AppHandle) -> tauri::Result<Option<Menu<tauri::Wry>>> {
    let show = MenuItem::with_id(app, TRAY_SHOW, "显示主窗口", true, None::<&str>)?;
    let quit = MenuItem::with_id(app, TRAY_QUIT, "退出", true, None::<&str>)?;
    Ok(Some(Menu::with_items(app, &[&show, &quit])?))
}

pub fn on_tray_menu_event(app: &tauri::AppHandle, event: &MenuEvent, port: u16) {
    match event.id().as_ref() {
        TRAY_SHOW => crate::show_panel(app, port),
        TRAY_QUIT => app.exit(0), // 走 RunEvent::Exit → 引擎树照常收掉
        _ => {}
    }
}

/// 启动期平台插件：单实例。必须排在所有插件最前面（插件按注册顺序初始化：
/// 第二个实例要在壳的其余初始化——拉引擎——之前就退出）。
/// 第二个实例把控制权交给第一个之后自己退出；第一个在这里被叫醒，呼出面板。
pub fn prime_builder(b: tauri::Builder<tauri::Wry>) -> tauri::Builder<tauri::Wry> {
    b.plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| {
        // 用户又点了一次图标 = 想看到窗口。回调在主线程窗口过程里，窗口操作
        // 丢回事件循环做（与健康探针线程同一手法）
        let h = app.clone();
        let _ = app.run_on_main_thread(move || crate::show_panel(&h, crate::api_port()));
    }))
}
