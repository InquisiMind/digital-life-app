//! cloud_voice 的 Windows 门面（2026-11-13 Windows v0.1）。
//!
//! 原生语音链（cpal 采集/AEC3 消回声/VPIO/扬声器播放）是 macOS 编译目标专属
//! （sys-voice CoreAudio 后端 + webrtc-audio-processing bundled C++）——Windows
//! 构建不编译它们，语音走 WebView2 页面链路（getUserMedia → 引擎 web_voice，
//! 引擎侧跨平台）。本 stub 提供与 cloud_voice 相同的公开签名：
//! voice_* shell-ctl 命令在 Windows 上回明确错误（页面语音不受影响——它走
//! WebSocket 直连引擎，不经壳）。

/// 采集静音闸（stub 恒 False——无采集回调可丢帧，页面级静音由页面自己管）
pub static MIC_MUTED: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);

/// 语音链路日志时间戳（与 macOS 版同格式，日志对表两平台一致）
pub fn tmark() -> String {
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_millis())
        .unwrap_or(0);
    let secs = now / 1000;
    let ms = now % 1000;
    format!("[{}.{:03}]", secs, ms)
}

/// panic 钩子落日志（Windows：stderr 即壳 stderr，无独立 shell-voice.log）
pub fn log_voice_pub(line: &str) {
    eprintln!("{} [voice] {line}", tmark());
}

/// Windows v0.1 无原生语音会话——页面语音走 WS 直连引擎，此命令仅壳级链路。
pub fn start_session(
    _app: tauri::AppHandle,
    _instance: String,
    _mode: &str,
) -> Result<(), String> {
    Err("native voice session is macOS-only in this build; use the in-page microphone".into())
}

pub fn stop_session(_app: tauri::AppHandle) {}
