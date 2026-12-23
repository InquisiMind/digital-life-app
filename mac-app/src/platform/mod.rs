//! 壳的平台差异收口（zhp 2026-12-12：双端必须解耦——平台差异收进独立模块，
//! 壳与核心逻辑分开，Mac/Windows 同步改动时不用两头翻）。
//!
//! 分工：
//! - `macos.rs` / `windows.rs`：同一套接口、各写各的实现。函数名、签名、语义
//!   一一对应；要改接口就两端一起改——`main.rs` 只对着这一套接口写，
//!   哪个平台漏了，那个平台的编译就不过（所以主流程不会悄悄分叉）。
//! - `main.rs`：主流程只写一份（首启初始化 / 引擎监护 / 窗口 / 事件桥 / 退出
//!   联动），不出现平台分支。
//!
//! 接口分四组（细节见各函数文档）：
//!   引擎进程：PYTHON_REL · engine_env · configure_engine_command ·
//!             tie_engine_to_shell · pid_alive · recorded_engine_alive ·
//!             stop_engine_tree · kill_engine_tree_now · term_engine_tree ·
//!             install_signal_handlers · exit_now
//!   壳自身：  default_root · redirect_stderr_to_log · resource_dir_fallback
//!   窗口页面：prepare_window · finish_window · on_panel_window_event ·
//!             page_capabilities（实现）+ page_init_script（本文件）· system_settings_url
//!   菜单托盘：app_menu · tray_menu · on_tray_menu_event · prime_builder
//!
//! 页面侧的同款约定：壳不猜页面要什么、页面也不猜自己在哪个系统——壳把能力
//! 声明（page_capabilities）在文档起始注入 `window.__DL_SHELL__`，页面照着
//! 声明选路径。引擎侧的对应收口在 infrastructure/platform_compat.py
//! （跨语言各一份，职责相同：平台分支只出现在那一层）。

#[cfg(target_os = "macos")]
#[path = "macos.rs"]
mod sys;
#[cfg(target_os = "windows")]
#[path = "windows.rs"]
mod sys;
#[cfg(not(any(target_os = "macos", target_os = "windows")))]
compile_error!("桌面壳目前只支持 macOS / Windows（语音链与打包产线均未适配其他平台）");

pub use sys::*;

use std::path::PathBuf;

/// 用户数据根：
///   macOS  $HOME/Library/Application Support/DigitalLife/root
///   Windows %APPDATA%\DigitalLife\root
/// （DL_SHELL_ROOT 覆盖：测试隔离用，两平台同一入口；默认位置见各平台 default_root）
pub(crate) fn shell_root() -> PathBuf {
    if let Ok(p) = std::env::var("DL_SHELL_ROOT") {
        if !p.is_empty() {
            return PathBuf::from(p);
        }
    }
    default_root()
}

/// 握手脚本：在文档起始（页面自己的脚本之前）把能力声明挂到
/// `window.__DL_SHELL__`。注入脚本对 iframe 里的文档同样生效，所以只认本地
/// 引擎源——面板里将来嵌了第三方页面，声明不外漏。声明本体见各平台
/// page_capabilities。
pub(crate) fn page_init_script() -> String {
    format!(
        "if(/^https?:\\/\\/(127\\.0\\.0\\.1|localhost)(:\\d+)?\\//.test(location.href)){{window.__DL_SHELL__={};}}",
        page_capabilities()
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    /// 页面按 os / native_voice / voice_autostart 三个键选路径——声明缺键，页面就
    /// 悄悄回落到「老壳=macOS 原生语音」的假设，在 Windows 上等一个永远不来的
    /// voice_start。加新能力可以，这三个不能少。
    #[test]
    fn page_capabilities_carry_every_key_the_page_routes_on() {
        let caps = page_capabilities();
        for key in ["os", "native_voice", "voice_autostart"] {
            assert!(caps.get(key).is_some(), "能力声明缺键: {key}");
        }
        assert_eq!(caps["os"], if cfg!(target_os = "macos") { "macos" } else { "windows" });
    }

    /// 声明必须跟着实际编进去的语音链走：原生语音链（cloud_voice 真身）只在
    /// macOS 编译，其余平台是 stub——声明却说有原生链，页面就会把 voice_start
    /// 发给一个只会回「macOS-only」的壳。
    #[test]
    fn declared_native_voice_matches_the_compiled_voice_backend() {
        assert_eq!(page_capabilities()["native_voice"], cfg!(target_os = "macos"));
    }

    /// 注入脚本对 iframe 里的文档同样执行：必须带源白名单（只认本地引擎源），
    /// 且声明的就是上面那份能力。
    #[test]
    fn page_init_script_is_origin_guarded_and_carries_the_capabilities() {
        let js = page_init_script();
        assert!(js.starts_with("if("), "缺源白名单守卫: {js}");
        assert!(js.contains("location.href"));
        let expected = format!("window.__DL_SHELL__={};", page_capabilities());
        assert_eq!(js.matches(&expected).count(), 1, "能力声明应恰好出现一次: {js}");
        // 声明是守卫括号里的唯一一步：守卫不成立（第三方页面）就什么都不挂
        assert!(js.ends_with(&format!("{expected}}}")), "声明应是守卫括号里的最后一步: {js}");
    }
}
