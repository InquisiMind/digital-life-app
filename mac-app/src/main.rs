// Digital Life · 桌面壳（全本地，specs/local-first-architecture.md）
// 架构：WebView(渲染) ← 本地引擎（bundle 内置 python + deps + 代码，跑在用户 root）
//   壳职责：首启初始化 root → spawn 引擎 → /health 探活 → 开窗（127.0.0.1:8765/app，单机版独立端口）
//   崩溃重启（5 分钟内最多 3 次）· 壳退出 kill 引擎 · 托盘常驻
// 麦克风/扬声器：WebView 原生媒体栈（localhost=安全上下文，收音放行）
// 声音会话控制：页面 emit "shell-ctl" 事件桥 → 壳 → cloud_voice（ws 连本地引擎）
// 平台（2026-11-13 Windows v0.1）：原生语音链（AEC3/VPIO/cpal）仅 macOS 编译；
//   Windows 走 WebView 页面链路（getUserMedia→引擎 web_voice），cloud_voice 用 stub 门面
// 双端解耦（2026-12-12 zhp）：本文件只写一份主流程，不出现平台分支——
//   进程/日志/窗口/菜单/单实例等差异全部收在 platform 模块（mac/windows 同一套
//   接口各一份实现），语音链差异收在 cloud_voice（原生/stub）。

// Windows：release 构建是窗口程序（无控制台黑窗）。测试构建要排除在外——`cargo test
// --release` 编出来的测试程序若也是窗口程序，就没有控制台可挂：跑了没跑、过没过，
// 外面一概看不见（云端「跑壳单测」这一步会变成没有证据的绿）。
#![cfg_attr(all(not(debug_assertions), not(test)), windows_subsystem = "windows")]

use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use tauri::{Emitter, Manager, WebviewUrl, WebviewWindowBuilder};

#[cfg(target_os = "macos")]
mod cloud_voice;
#[cfg(not(target_os = "macos"))]
#[path = "cloud_voice_stub.rs"]
mod cloud_voice;

mod platform;

const DEFAULT_API_PORT: u16 = 8765;  // 单机版独立端口（dev 项目引擎用 8642）
const ENGINE_MAX_RESTARTS: usize = 3; // 5 分钟窗口内最多重启 3 次
const ENGINE_RESTART_WINDOW_SECS: u64 = 300;
const HEALTH_TIMEOUT_SECS: u64 = 60;

/// 引擎子进程句柄（monitor 线程 spawn/try_wait；退出钩子 kill）。
/// adopt 模式（壳硬杀后的遗留引擎）没有 Child 句柄，只有 pid。
static ENGINE_CHILD: Mutex<Option<std::process::Child>> = Mutex::new(None);
static ENGINE_SHUTDOWN: AtomicBool = AtomicBool::new(false);
/// 当前引擎 master pid（spawn/adopt 都更新）。供 SIGTERM/SIGINT 处理器使用
/// （信号处理器里只允许 async-signal-safe 调用，不能碰 Mutex）
static ENGINE_PID: std::sync::atomic::AtomicU32 = std::sync::atomic::AtomicU32::new(0);

/// 测试/多开：API_SERVER_PORT=<port>（壳读取后同传引擎与页面 URL；
/// 默认 8765（与 dev 项目引擎 8642 分离）；API_SERVER_PORT 可覆盖）
pub(crate) fn api_port() -> u16 {
    std::env::var("API_SERVER_PORT")
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(DEFAULT_API_PORT)
}

/// 首启初始化（root/gateway 不存在时）：bundle 只读，运行数据写 root
///   bundle engine/*         → {ROOT}/（引擎代码平铺，get_project_root()=ROOT）
///   bundle apps-template/*  → {ROOT}/apps/
///   bundle config-template/voice_sense.yaml → {ROOT}/config/voice_sense.yaml
///   runtime 不拷（留在 bundle 直接引用）
/// config/ 升级特例（2026-11-11）：引擎默认白名单覆盖（default.yaml/
/// event_types*.yaml），其余（local.yaml/perception.yaml/示例等用户与
/// 凭据面）只补缺不覆盖；子目录（templates/profiles）已存在即不动。
fn sync_config_defaults(src: &Path, dst: &Path) -> Result<(), String> {
    std::fs::create_dir_all(dst).map_err(|e| format!("mkdir config: {e}"))?;
    const OVERWRITE: &[&str] = &["default.yaml", "event_types.yaml", "event_types_hidden.yaml"];
    for entry in std::fs::read_dir(src).map_err(|e| format!("read config: {e}"))? {
        let entry = entry.map_err(|e| format!("read config entry: {e}"))?;
        let name = entry.file_name();
        let target = dst.join(&name);
        let owned = OVERWRITE.iter().any(|f| &name == f);
        let is_dir = entry.file_type().map_err(|e| format!("config ft: {e}"))?.is_dir();
        if is_dir {
            if !target.exists() {
                copy_dir(&entry.path(), &target)?;   // 子目录只补缺
            }
        } else if !target.exists() || owned {
            std::fs::copy(entry.path(), &target)
                .map_err(|e| format!("copy config {}: {e}", name.to_string_lossy()))?;
        } // 其余已存在文件=用户数据/凭据，严格保留
    }
    Ok(())
}

fn ensure_root(res_dir: &Path) -> Result<PathBuf, String> {
    let root = platform::shell_root();
    // 升级模型（全本地：代码更新=装新包，无热更新通道）：
    // bundle VERSION > ROOT .installed_version → 覆盖代码目录（gateway/domain/…），
    // 用户数据（apps/config/var）严格保留。首启（无标记）全量拷贝。
    let bundle_ver = std::fs::read_to_string(res_dir.join("VERSION"))
        .unwrap_or_default()
        .trim()
        .to_string();
    let installed_ver = std::fs::read_to_string(root.join(".installed_version"))
        .unwrap_or_default()
        .trim()
        .to_string();
    let fresh = !root.join("gateway").is_dir();
    let upgrade = !fresh && !bundle_ver.is_empty() && bundle_ver != installed_ver;
    if fresh {
        eprintln!("[init] first boot → {} (engine {})", root.display(), bundle_ver);
        std::fs::create_dir_all(&root).map_err(|e| format!("mkdir root: {e}"))?;
        copy_dir(&res_dir.join("engine"), &root)?;
    } else if upgrade {
        eprintln!("[init] upgrade engine code {} → {} (用户数据保留)", installed_ver, bundle_ver);
        for entry in std::fs::read_dir(res_dir.join("engine")).map_err(|e| format!("{e}"))? {
            let entry = entry.map_err(|e| format!("{e}"))?;
            let name = entry.file_name();
            if name == "apps" {
                continue; // 实例数据严格保留
            }
            if name == "config" {
                // 2026-11-11：整目录跳过曾让引擎默认（default.yaml/event_types*.yaml）
                // 更新永不达老装机；整目录覆盖又会糊掉用户配置（local.yaml/
                // perception.yaml）。→ 白名单覆盖引擎默认，其余只补缺。
                sync_config_defaults(&entry.path(), &root.join("config"))?;
                continue;
            }
            let dst = root.join(&name);
            if dst.exists() {
                std::fs::remove_dir_all(&dst).map_err(|e| format!("rm {}: {e}", dst.display()))?;
            }
            copy_dir(&entry.path(), &dst)?;
        }
    } else {
        return Ok(root); // 版本一致：不动
    }
    std::fs::write(root.join(".installed_version"), &bundle_ver)
        .map_err(|e| format!("write version: {e}"))?;
    if fresh {
        // 首启：实例模板与语音配置骨架
        let tpl_apps = res_dir.join("apps-template");
        if tpl_apps.is_dir() {
            for entry in std::fs::read_dir(&tpl_apps).map_err(|e| format!("read apps-template: {e}"))? {
                let entry = entry.map_err(|e| format!("read apps-template entry: {e}"))?;
                let dst = root.join("apps").join(entry.file_name());
                copy_dir(&entry.path(), &dst)?;
                eprintln!("[init] instance template → {}", dst.display());
            }
        }
        let tpl_cfg = res_dir.join("config-template/voice_sense.yaml");
        if tpl_cfg.is_file() {
            let dst = root.join("config/voice_sense.yaml");
            std::fs::create_dir_all(dst.parent().unwrap()).map_err(|e| format!("mkdir config: {e}"))?;
            std::fs::copy(&tpl_cfg, &dst).map_err(|e| format!("copy voice_sense.yaml: {e}"))?;
            eprintln!("[init] voice_sense.yaml → {}", dst.display());
        }
        // 模块注册表出厂模板（2026-12-25）：desktopctl/deskop 的登记（相对
        // source_dir 由引擎按数据根解析，无令牌）。首启才放；已装机器的活
        // modules.json 严格保留——升级路径也不碰它（config 白名单不含此名）。
        let tpl_modules = res_dir.join("config-template/modules.json");
        if tpl_modules.is_file() {
            let dst = root.join("config/modules.json");
            if !dst.exists() {
                std::fs::create_dir_all(dst.parent().unwrap())
                    .map_err(|e| format!("mkdir config: {e}"))?;
                std::fs::copy(&tpl_modules, &dst)
                    .map_err(|e| format!("copy modules.json: {e}"))?;
                eprintln!("[init] modules.json → {}", dst.display());
            }
        }
    }
    Ok(root)
}

/// 递归目录拷贝（bundle → root；fs::copy 保留权限位；悬空符号链接跳过并记日志）
fn copy_dir(src: &Path, dst: &Path) -> Result<(), String> {
    std::fs::create_dir_all(dst).map_err(|e| format!("mkdir {}: {e}", dst.display()))?;
    for entry in std::fs::read_dir(src).map_err(|e| format!("read {}: {e}", src.display()))? {
        let entry = entry.map_err(|e| format!("entry {}: {e}", src.display()))?;
        let ty = entry.file_type().map_err(|e| format!("filetype: {e}"))?;
        let to = dst.join(entry.file_name());
        if ty.is_dir() {
            copy_dir(&entry.path(), &to)?;
        } else if ty.is_symlink() {
            if std::fs::copy(entry.path(), &to).is_err() {
                eprintln!("[init] skip dangling symlink: {}", entry.path().display());
            }
        } else {
            std::fs::copy(entry.path(), &to)
                .map_err(|e| format!("copy {} → {}: {e}", entry.path().display(), to.display()))?;
        }
    }
    Ok(())
}

/// spawn 引擎：bundle 解释器 + root 代码，cwd={ROOT}
/// env：PYTHONPATH={bundle deps}{sep}{ROOT} · DIGITAL_LIFE_ROOT · API_SERVER_PORT ·
///      API_BIND_ADDR=127.0.0.1 · DIGITAL_LIFE_PARENT_PID（parent_watch Windows 判据）
///      + 平台补充（platform::engine_env）
/// stdout/stderr → {ROOT}/var/logs/shell-engine.log
/// 进程隔离（另起进程组 / creationflags）与「引擎树随壳共存亡」的绑定
/// （platform::tie_engine_to_shell）都是平台的事，这里只管调。
fn spawn_engine(res_dir: &Path, root: &Path, port: u16) -> Result<u32, String> {
    let python = res_dir.join(platform::PYTHON_REL);
    if !python.is_file() {
        return Err(format!("python missing: {}", python.display()));
    }
    let log_dir = root.join("var/logs");
    std::fs::create_dir_all(&log_dir).map_err(|e| format!("mkdir logs: {e}"))?;
    let log = std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(log_dir.join("shell-engine.log"))
        .map_err(|e| format!("open engine log: {e}"))?;
    let err = log.try_clone().map_err(|e| format!("clone engine log: {e}"))?;

    let pythonpath = std::env::join_paths([res_dir.join("deps"), root.to_path_buf()])
        .map(|p| p.display().to_string())
        .map_err(|e| format!("join_paths: {e}"))?;

    let mut cmd = std::process::Command::new(&python);
    cmd.args(["-s", "-P", "gateway/main.py"])
        .current_dir(root)
        .env("PYTHONPATH", pythonpath)
        .env("DIGITAL_LIFE_ROOT", root)
        .env("DIGITAL_LIFE_PARENT_PID", std::process::id().to_string())
        .env("API_SERVER_PORT", port.to_string())
        .env("API_BIND_ADDR", "127.0.0.1")
        .stdout(std::process::Stdio::from(log))
        .stderr(std::process::Stdio::from(err));
    for (k, v) in platform::engine_env() {
        cmd.env(k, v);
    }
    platform::configure_engine_command(&mut cmd);
    let child = cmd.spawn().map_err(|e| format!("spawn engine: {e}"))?;
    let pid = child.id();
    if !platform::tie_engine_to_shell(&child) {
        eprintln!("[engine] WARN: 引擎树未绑到壳（壳被强杀时引擎可能留活；正常退出仍会收树）");
    }
    eprintln!("[engine] spawned pid={pid} port={port} root={}", root.display());
    *ENGINE_CHILD.lock().unwrap() = Some(child);
    ENGINE_PID.store(pid, Ordering::SeqCst);
    Ok(pid)
}

/// root 里是否已有活着的引擎 master（壳被硬杀后的遗留进程）→ 收编（adopt）
/// 而不是再 spawn 一个（后者会撞 pid 文件后立即退出，白烧重启次数）。
/// 「活着」由平台判（platform::recorded_engine_alive）：Windows 上 PID 回收快，
/// 还得核一眼那个号确实是我们的解释器（`python` = bundle 里的解释器路径）。
fn existing_master_pid(root: &Path, python: &Path) -> Option<u32> {
    let pf = root.join("var/run/digital-life-master.pid");
    let pid: u32 = std::fs::read_to_string(&pf).ok()?.trim().parse().ok()?;
    (pid != 0 && platform::recorded_engine_alive(pid, python)).then_some(pid)
}

/// SIGTERM/SIGINT 处理器：只做 async-signal-safe 的事——给引擎进程组发 TERM，
/// 不等收尾（kill_engine_blocking 的秒退版）。
/// 子进程句柄不 wait——壳退出后 zombie 由 launchd 收割。
/// （只有 macOS 真会装它；Windows GUI 子系统没有 SIGTERM/SIGINT，
/// platform::install_signal_handlers 是 no-op——签名统一，调用点不分平台。
/// 处理器正文只许原子读 + 平台的发信号/退出两个调用。）
extern "C" fn on_signal(sig: i32) {
    let pid = ENGINE_PID.load(Ordering::SeqCst);
    if pid != 0 {
        platform::term_engine_tree(pid);
    }
    platform::exit_now(128 + sig)
}

/// 引擎监护线程：spawn（或收编遗留 master）→ 等退出 → 崩溃重启（5 分钟窗口最多 3 次）
fn engine_monitor(res_dir: PathBuf, root: PathBuf, port: u16) {
    let mut restarts: std::collections::VecDeque<Instant> = Default::default();
    loop {
        if ENGINE_SHUTDOWN.load(Ordering::SeqCst) {
            return;
        }
        if let Some(pid) = existing_master_pid(&root, &res_dir.join(platform::PYTHON_REL)) {
            // adopt 模式：无 Child 句柄，轮询存活
            eprintln!("[engine] adopt existing master pid={pid}");
            ENGINE_PID.store(pid, Ordering::SeqCst);
            loop {
                std::thread::sleep(Duration::from_millis(500));
                if ENGINE_SHUTDOWN.load(Ordering::SeqCst) {
                    return;
                }
                if !platform::pid_alive(pid) {
                    break;
                }
            }
            ENGINE_PID.store(0, Ordering::SeqCst);
            if ENGINE_SHUTDOWN.load(Ordering::SeqCst) {
                return;
            }
            eprintln!("[engine] adopted master exited");
        } else {
            if let Err(e) = spawn_engine(&res_dir, &root, port) {
                eprintln!("[engine] spawn failed: {e}");
                return;
            }
            // 等退出（try_wait 顺带收割 zombie）
            loop {
                std::thread::sleep(Duration::from_millis(500));
                if ENGINE_SHUTDOWN.load(Ordering::SeqCst) {
                    return;
                }
                let mut g = ENGINE_CHILD.lock().unwrap();
                match g.as_mut() {
                    Some(ch) => match ch.try_wait() {
                        Ok(Some(st)) => {
                            eprintln!("[engine] exited: {st}");
                            break;
                        }
                        Ok(None) => {}
                        Err(e) => {
                            eprintln!("[engine] wait error: {e}");
                            break;
                        }
                    },
                    None => break, // 句柄被退出钩子拿走处理
                }
            }
            let mut g = ENGINE_CHILD.lock().unwrap();
            if let Some(mut ch) = g.take() {
                let _ = ch.wait(); // reap
            }
            drop(g);
            ENGINE_PID.store(0, Ordering::SeqCst);
            if ENGINE_SHUTDOWN.load(Ordering::SeqCst) {
                return;
            }
        }
        let now = Instant::now();
        while restarts
            .front()
            .is_some_and(|t| now.duration_since(*t) > Duration::from_secs(ENGINE_RESTART_WINDOW_SECS))
        {
            restarts.pop_front();
        }
        if restarts.len() >= ENGINE_MAX_RESTARTS {
            eprintln!(
                "[engine] FATAL: {} 分钟内已退出 {} 次，放弃重启（查看 {}）",
                ENGINE_RESTART_WINDOW_SECS / 60,
                restarts.len(),
                root.join("var/logs/shell-engine.log").display()
            );
            return;
        }
        restarts.push_back(now);
        eprintln!("[engine] 1s 后重启（第 {} 次）", restarts.len());
        std::thread::sleep(Duration::from_secs(1));
    }
}

/// 壳退出联动（阻塞版，体感秒退）：先藏窗由调用方管（RunEvent::ExitRequested），
/// 这里优雅停引擎树——TERM→有界等→KILL 的节奏各平台自己定
/// （platform::stop_engine_tree），收完再收割 Child 句柄。
/// spawn 模式有 Child 句柄（try_wait 收割）；adopt 模式只有 pid（回查存活）。
fn kill_engine_blocking() {
    ENGINE_SHUTDOWN.store(true, Ordering::SeqCst);
    let owned = ENGINE_CHILD.lock().unwrap().as_ref().map(|c| c.id());
    let pid = owned.or_else(|| {
        let p = ENGINE_PID.load(Ordering::SeqCst);
        (p != 0).then_some(p)
    });
    let Some(pid) = pid else { return };
    eprintln!("[shell] exit → stopping engine pid={pid}");
    platform::stop_engine_tree(pid, &|| {
        let mut g = ENGINE_CHILD.lock().unwrap();
        match g.as_mut() {
            Some(ch) => ch.try_wait().map(|s| s.is_some()).unwrap_or(false),
            None => !platform::pid_alive(pid),
        }
    });
    let mut g = ENGINE_CHILD.lock().unwrap();
    if let Some(mut ch) = g.take() {
        let _ = ch.wait();
    }
    ENGINE_PID.store(0, Ordering::SeqCst);
    eprintln!("[shell] engine stopped");
}

/// 壳退出联动（秒退版，RunEvent::Exit）：直接硬杀引擎树，不等收尾。
/// 只认 ENGINE_PID——spawn/adopt 两种模式都成立。杀法的平台差异与日志措辞
/// 见 platform::kill_engine_tree_now。
fn kill_engine_detached() {
    ENGINE_SHUTDOWN.store(true, Ordering::SeqCst);
    let pid = ENGINE_PID.load(Ordering::SeqCst);
    if pid != 0 {
        platform::kill_engine_tree_now(pid);
    }
}

/// 健康探针：GET /health 直到 200（raw TCP，HTTP/1.0+Connection: close 读首行即断）
fn health_ok(port: u16) -> bool {
    use std::net::TcpStream;
    let addr = format!("127.0.0.1:{port}");
    let mut s = match TcpStream::connect(&addr) {
        Ok(s) => s,
        Err(_) => return false,
    };
    let _ = s.set_read_timeout(Some(Duration::from_secs(2)));
    let req = format!("GET /health HTTP/1.1\r\nHost: {addr}\r\nConnection: close\r\n\r\n");
    if s.write_all(req.as_bytes()).is_err() {
        return false;
    }
    let mut buf = [0u8; 512];
    let n = match s.read(&mut buf) {
        Ok(n) => n,
        Err(_) => return false,
    };
    let head = String::from_utf8_lossy(&buf[..n]);
    head.starts_with("HTTP/1.1 200") || head.starts_with("HTTP/1.0 200")
}

fn open_panel(app: &tauri::AppHandle, port: u16) {
    if let Some(win) = app.get_webview_window("panel") {
        let _ = win.show();
        let _ = win.set_focus();
        return;
    }
    // t= 时间戳破缓存：WebKit 对 no-store 之外的缓存语义兜底不可控，
    // 页面更新后旧壳缓存会渲染旧版（2026-11-04 E2E 实证）。无 ?ac=（本地无访问码）。
    let ts = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    let url = format!("http://127.0.0.1:{port}/app?t={ts}");
    let builder = platform::prepare_window(
        WebviewWindowBuilder::new(
            app,
            "panel",
            WebviewUrl::External(url.parse().unwrap()),
        )
        .inner_size(980.0, 680.0)
        .min_inner_size(760.0, 560.0)
        .resizable(true)
        .visible(true)
        // 文件拖拽交给网页（2026-12-24 zhp「从文档拖拽文件到对话框里面……要支持拖拽输入」）：
        // Tauri 默认装自己的拖拽处理，macOS 上文件一落到窗口就被它接走（wry 回 Copy/YES），
        // 网页的 drop 事件根本不来——页面里的拖拽区因此形同虚设。关掉它，文件落进页面走
        // HTML5 拖拽；Windows 上 WebView2 的同名处理器也是 HTML5 拖拽的前置条件。
        .disable_drag_drop_handler(),
    );
    // 环境变量型浏览器参数（调试/自动化接 CDP 的正路）由平台函数并进
    // additional_browser_args——wry 无条件显式传参会让装载器无视该变量。
    let builder = match platform::panel_browser_args_from_env() {
        Some(args) => builder.additional_browser_args(&args),
        None => builder,
    };
    builder
        // 壳→页面能力握手：页面照 window.__DL_SHELL__ 的声明选语音路径/窗口样式
        .initialization_script(platform::page_init_script())
        .build()
        .expect("panel window");
    // 关窗=隐藏（进程常驻托盘；点托盘图标重新呼出）
    if let Some(w) = app.get_webview_window("panel") {
        let w2 = w.clone();
        w.on_window_event(move |event| {
            platform::on_panel_window_event(&w2, event);
            if let tauri::WindowEvent::CloseRequested { api, .. } = event {
                api.prevent_close();
                let _ = w2.hide();
            }
        });
        platform::finish_window(&w);
    }
}

/// 资源目录（bundle 内 engine/runtime/deps 所在；各平台布局见
/// platform::resource_dir_fallback）。
/// tauri 的 resource_dir 在启动路径含符号链接祖先时会拒绝（其 STARTING_BINARY
/// 出于安全对 macOS 拒 symlink，如直接运行 /tmp/… 而 /tmp 是 /private/tmp 的
/// 软链）——这里手动从 exe 位置解析兜底。
fn resource_dir(app: &tauri::AppHandle) -> Result<PathBuf, String> {
    if let Ok(p) = app.path().resource_dir() {
        return Ok(p);
    }
    let exe = std::env::current_exe()
        .map_err(|e| format!("current_exe: {e}"))?
        .canonicalize()
        .map_err(|e| format!("canonicalize exe: {e}"))?;
    platform::resource_dir_fallback(&exe)
}

fn chrono_like_ts() -> String {
    // 不引 chrono（依赖克制）：epoch 秒足够排障对账（引擎日志同样 epoch 秒横行）
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    format!("[epoch={now}]")
}

fn main() {
    // 线程 panic 无痕死（GUI stderr 丢失）——2026-11-10 render 线程排查立法：
    // 任何线程 panic 必落 shell-voice.log，带线程名与 panic 内容
    std::panic::set_hook(Box::new(|info| {
        let th = std::thread::current().name().unwrap_or("<unnamed>").to_string();
        let loc = info.location().map(|l| format!("{}:{}:{}", l.file(), l.line(), l.column()))
            .unwrap_or_else(|| "?".into());
        let msg = if let Some(m) = info.payload().downcast_ref::<&str>() { (*m).to_string() }
            else if let Some(m) = info.payload().downcast_ref::<String>() { m.clone() }
            else { "<non-str payload>".into() };
        cloud_voice::log_voice_pub(&format!("PANIC thread={th} at {loc}: {msg}"));
    }));
    platform::install_signal_handlers(on_signal);
    // 先于一切：首启/升级 eprintln 也要有去处（macOS=dup2；Windows=SetStdHandle）
    platform::redirect_stderr_to_log(&platform::shell_root());
    platform::prime_builder(tauri::Builder::default())
        .plugin(tauri_plugin_shell::init())
        .plugin(tauri_plugin_autostart::init(
            tauri_plugin_autostart::MacosLauncher::LaunchAgent,
            None,
        ))
        .setup(|app| {
            let res_dir = match resource_dir(app.handle()) {
                Ok(p) => p,
                Err(e) => {
                    eprintln!("[shell] FATAL: resource_dir 不可用: {e}");
                    return Err(e.into());
                }
            };
            let port = api_port();

            // 应用菜单栏：macOS 建默认菜单（2026-11-14 粘贴根修：Tauri 2 不再自动
            // 建——无 Edit 菜单则 Cmd+C/V/X/A/Z 加速器到不了 WKWebView，输入框粘贴
            // 全废）；Windows 不建（WebView2 原生支持，菜单栏白占一条）——见 platform
            if let Some(menu) = platform::app_menu(app.handle())? {
                app.set_menu(menu)?;
            }

            // 关窗=隐藏（菜单栏应用：进程常驻托盘，点托盘图标重新呼出）
            // （panel 此刻尚不存在，等健康探针通过后开窗；关闭钩子在 open_panel 里挂）

            // 首启初始化 → 引擎监护线程
            let root = match ensure_root(&res_dir) {
                Ok(r) => r,
                Err(e) => {
                    eprintln!("[shell] FATAL: root 初始化失败: {e}");
                    return Err(e.into());
                }
            };
            {
                let res = res_dir.clone();
                let r = root.clone();
                std::thread::spawn(move || engine_monitor(res, r, port));
            }

            // 托盘（双端一致：左键点击呼出/收起面板；右键菜单有无、给什么项
            // 由平台决定——Windows 没有 Cmd+Q，菜单里的「退出」就是正牌退出入口）。
            // 托盘只在这里建：tauri.conf.json 里不再声明 app.trayIcon——框架是
            // 「来一个建一个、不去重」，配置里那枚（id 默认也是 "main"）会和这里
            // 这枚并存，菜单栏/通知区出两个图标，配置那枚没有菜单也没有点击处理
            // （2026-12-12 移植复查抓到；tests/test_shell_tray.py 守着）。
            let mut tray = tauri::tray::TrayIconBuilder::with_id("main")
                .icon(app.default_window_icon().unwrap().clone())
                .tooltip("Digital Life")
                .on_menu_event(move |tray_app, event| {
                    platform::on_tray_menu_event(tray_app, &event, port)
                })
                .on_tray_icon_event(move |tray, event| {
                    if let tauri::tray::TrayIconEvent::Click {
                        button: tauri::tray::MouseButton::Left,
                        button_state: tauri::tray::MouseButtonState::Up,
                        ..
                    } = event
                    {
                        toggle_panel(tray.app_handle(), port);
                    }
                });
            if let Some(menu) = platform::tray_menu(app.handle())? {
                // 左键保留「呼出/收起面板」，菜单只在右键弹出
                tray = tray.menu(&menu).show_menu_on_left_click(false);
            }
            let _tray = tray.build(app)?;
            let _ = _tray;

            // 健康探针线程：/health 200 后开窗（窗口创建必须在主线程）
            {
                let h = app.handle().clone();
                std::thread::spawn(move || {
                    let deadline = Instant::now() + Duration::from_secs(HEALTH_TIMEOUT_SECS);
                    loop {
                        if health_ok(port) {
                            eprintln!("[shell] engine healthy → open panel");
                            let h2 = h.clone();
                            let _ = h.run_on_main_thread(move || open_panel(&h2, port));
                            return;
                        }
                        if Instant::now() >= deadline {
                            eprintln!(
                                "[shell] FATAL: engine /health {}s 超时（查看 root/var/logs/shell-engine.log）",
                                HEALTH_TIMEOUT_SECS
                            );
                            // 仍开窗：页面显示连接失败，引擎恢复后刷新即可
                            let h2 = h.clone();
                            let _ = h.run_on_main_thread(move || open_panel(&h2, port));
                            return;
                        }
                        std::thread::sleep(Duration::from_millis(500));
                    }
                });
            }

            // 页面是 remote URL：invoke 自定义命令被 ACL 拦（"not allowed by ACL"），
            // 改走事件桥——页面 event.emit("shell-ctl") → 这里处理 → emit("shell-ack")
            // 回执（event emit/listen 在 core:event:default 内，remote 可用）。
            {
                use tauri::Listener;
                let h = app.handle().clone();
                app.listen("shell-ctl", move |ev| {
                    handle_shell_ctl(&h, ev.payload());
                });
            }
            // 端到端自测钩子：DL_VOICE_CYCLE=<实例id>
            // 与页面完全一致的事件桥路径：AppHandle::emit("shell-ctl") → 上面的
            // app.listen 处理体（tauri 2.12 manager.emit→listeners.emit 为无 filter
            // 分发，EventTarget::App 的 Rust listener 会命中壳自发事件）。
            // 时序：启动 10s → emit voice_start；再 15s → emit voice_stop；再 5s → exit(0)
            if let Ok(cyc) = std::env::var("DL_VOICE_CYCLE") {
                if !cyc.is_empty() {
                    let h = app.handle().clone();
                    std::thread::spawn(move || {
                        eprintln!("{} [cycle] hook armed instance={cyc}", cloud_voice::tmark());
                        std::thread::sleep(std::time::Duration::from_secs(10));
                        eprintln!("{} [cycle] emit start", cloud_voice::tmark());
                        let _ = h.emit(
                            "shell-ctl",
                            serde_json::json!({"cmd": "voice_start", "instance": cyc, "req": "cycle"}),
                        );
                        std::thread::sleep(std::time::Duration::from_secs(15));
                        eprintln!("{} [cycle] emit stop", cloud_voice::tmark());
                        let _ = h.emit(
                            "shell-ctl",
                            serde_json::json!({"cmd": "voice_stop", "req": "cycle"}),
                        );
                        std::thread::sleep(std::time::Duration::from_secs(5));
                        eprintln!("{} [cycle] exit(0)", cloud_voice::tmark());
                        kill_engine_blocking();
                        std::process::exit(0);
                    });
                }
            }
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("error while building tauri application")
        .run(|_app, event| {
            match event {
                // macOS Dock 图标点击 / Finder 重新打开 → 唤回面板窗口（2026-11-06 zhp
                // "没有最小化"补齐：关窗=hide 后 Dock 点击原本无反应，只能靠托盘小图标）
                // （这个事件类型本身只在 macOS 存在——Tauri 的 API 就是按平台 cfg 的，
                // 所以这一处 cfg 留在主流程里，不另起平台函数）
                #[cfg(target_os = "macos")]
                tauri::RunEvent::Reopen { .. } => {
                    if let Some(w) = _app.get_webview_window("panel") {
                        let _ = w.show();
                        let _ = w.set_focus();
                    }
                }
                // Cmd+Q / 托盘退出：先藏窗（体感秒退），引擎随后台安静收尾，进程才真正退出
                tauri::RunEvent::ExitRequested { .. } => {
                    for (_, w) in _app.webview_windows() {
                        let _ = w.hide();
                    }
                }
                // Dock 右键退出/Cmd+Q：SIGKILL 引擎进程组（异步信号不等收尾）+
                // 壳立即 exit——图标秒消失，与飞书等强退同体感（2026-11-06 zhp 拍板）。
                // 数据全部实时落盘（事件/记忆/sqlite WAL 崩溃安全），强杀无损；
                // 唯一残留风险是 agent 工具写文件半截，已由基座 atomic_write_text
                // （tmp+rename 原子替换）在记忆/配置写热点根治。
                tauri::RunEvent::Exit => {
                    kill_engine_detached();
                    std::process::exit(0);
                }
                _ => {}
            }
        });
}

/// shell-ctl 事件桥处理体（页面 emit 与 DL_VOICE_CYCLE 自测钩子共用）
/// 页面/壳 emit("shell-ctl") → app.listen 回调进入这里 → 处理 → emit("shell-ack") 回执
fn handle_shell_ctl(h: &tauri::AppHandle, payload: &str) {
    #[derive(serde::Deserialize)]
    struct Ctl {
        cmd: String,
        #[serde(default)]
        instance: String,
        #[serde(default)]
        enable: Option<bool>,
        #[serde(default)]
        target: String,
        #[serde(default)]
        url: String,
        #[serde(default)]
        req: String,
        /// 开场收音意图（voice_start 用）：dialog / silent / persist，与握手 mode= 同一套词
        #[serde(default)]
        mode: String,
    }
    let parsed: Option<Ctl> = serde_json::from_str(payload).ok();
    let Some(c) = parsed else { return };
    eprintln!("[shell-ctl] cmd={}", c.cmd);
    let req = c.req.clone();
    let ack = |ok: bool, extra: serde_json::Value| {
        let mut m = serde_json::Map::new();
        m.insert("req".into(), serde_json::Value::String(req.clone()));
        m.insert("ok".into(), serde_json::Value::Bool(ok));
        if let serde_json::Value::Object(o) = extra {
            for (k, v) in o {
                m.insert(k, v);
            }
        }
        let _ = h.emit("shell-ack", serde_json::Value::Object(m));
    };
    match c.cmd.as_str() {
        "voice_start" => match cloud_voice::start_session(h.clone(), c.instance, &c.mode) {
            Ok(()) => ack(true, serde_json::json!({})),
            Err(e) => ack(false, serde_json::json!({"err": e})),
        },
        "voice_stop" => {
            cloud_voice::stop_session(h.clone());
            ack(true, serde_json::json!({}));
        }
        "voice_mute" => {
            // 页面 muteBtn 同步（2026-11-05 静音源头闸）：true=采集回调丢帧
            cloud_voice::MIC_MUTED.store(c.enable.unwrap_or(true), Ordering::SeqCst);
            ack(true, serde_json::json!({}));
        }
        "autostart_status" => {
            use tauri_plugin_autostart::ManagerExt;
            let enabled = h.autolaunch().is_enabled().unwrap_or(false);
            ack(true, serde_json::json!({"enabled": enabled}));
        }
        "autostart_set" => {
            use tauri_plugin_autostart::ManagerExt;
            let al = h.autolaunch();
            let r = if c.enable.unwrap_or(false) {
                al.enable()
            } else {
                al.disable()
            };
            match r {
                Ok(()) => ack(
                    true,
                    serde_json::json!({"enabled": al.is_enabled().unwrap_or(false)}),
                ),
                Err(e) => ack(false, serde_json::json!({"err": e.to_string()})),
            }
        }
        // 电脑控制 TCC 授权引导：直开对应系统设置面板（2026-11-11 zhp"类似
        // zcode 引导用户赋权"）。target=screen(屏幕录制)|ax(辅助功能)|privacy；
        // 面板地址按平台给（platform::system_settings_url），打开动作两端同一份
        "open_system_settings" => {
            use tauri_plugin_shell::ShellExt;
            let opened = platform::system_settings_url(&c.target)
                .and_then(|url| h.shell().open(url.as_str(), None).map_err(|e| e.to_string()));
            match opened {
                Ok(()) => ack(true, serde_json::json!({})),
                Err(e) => ack(false, serde_json::json!({"err": e})),
            }
        }
        // 打开外部链接（系统默认浏览器；WebView 内 window.open 无效——
        // 2026-12-02 飞书用户授权引导实锤，与 open_system_settings 同机制）
        "open_url" => {
            use tauri_plugin_shell::ShellExt;
            let url = c.url.trim().to_string();
            if !url.starts_with("https://") && !url.starts_with("http://") {
                ack(false, serde_json::json!({"err": "url 需 http(s)"}));
            } else {
                match h.shell().open(url.as_str(), None) {
                    Ok(_) => ack(true, serde_json::json!({})),
                    Err(e) => ack(false, serde_json::json!({"err": e.to_string()})),
                }
            }
        }
        _ => ack(false, serde_json::json!({"err": "unknown cmd"})),
    }
}

/// 呼出面板：已有窗口=显示并聚焦；没有=新建。
/// （托盘菜单「显示主窗口」、单实例回调经 platform 模块调它——那边是「用户想看窗口」，
/// 不做隐藏。macOS 目前没有调用方：Dock 重开走上面的 RunEvent::Reopen，且只在
/// 窗口已存在时唤回——引擎还没起来就开窗，用户只会看到连接失败页。）
#[allow(dead_code)]
pub(crate) fn show_panel(app: &tauri::AppHandle, port: u16) {
    if let Some(win) = app.get_webview_window("panel") {
        let _ = win.show();
        let _ = win.set_focus();
    } else {
        open_panel(app, port);
    }
}

fn toggle_panel(app: &tauri::AppHandle, port: u16) {
    if let Some(win) = app.get_webview_window("panel") {
        if win.is_visible().unwrap_or(false) {
            let _ = win.hide();
        } else {
            let _ = win.show();
            let _ = win.set_focus();
        }
    } else {
        open_panel(app, port);
    }
}
