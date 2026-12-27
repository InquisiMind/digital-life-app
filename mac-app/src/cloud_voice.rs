// 本地语音客户端（原生 I/O）：麦克风采集 → 本地引擎 WS；引擎 TTS 帧 → 原生扬声器。
// 事件桥：转写/回复/明细 → webview（tauri emit "v-ev"）；状态 → "v-st"。
// I/O 全部原生：无 getUserMedia、无 HTTPS 依赖（M1 全本地：ws://127.0.0.1，无访问码）。

use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use cpal::traits::{DeviceTrait, HostTrait, StreamTrait};
use futures_util::{SinkExt, StreamExt};
use serde_json::json;
use tauri::{AppHandle, Emitter};
use tokio::io::{AsyncRead, AsyncWrite};
use tokio_tungstenite::tungstenite::Message;
use tokio_tungstenite::WebSocketStream;

/// 引擎端口（与壳 spawn 引擎同一个 env，保持一致）
fn api_port() -> u16 {
    std::env::var("API_SERVER_PORT")
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(8765)
}

pub static RUNNING: AtomicBool = AtomicBool::new(false);
/// 连接成功代计数（自动重连退避重置判据：外层循环见 tick 变化=刚连上过）
static WS_CONNECTED_TICK: AtomicUsize = AtomicUsize::new(0);
/// 静音源头闸（2026-11-05 zhp：页面 muteBtn 经事件桥同步；true=采集回调直接
/// 丢帧——历史设计"micMuted 时源头丢帧不发"，此前静音只在页面 Web 采集路径
/// 生效，壳 cpal 采集从未收到状态）
pub static MIC_MUTED: AtomicBool = AtomicBool::new(false);
pub static MIC_SENT: AtomicUsize = AtomicUsize::new(0); // 本窗口累计发送字节（诊断用）
pub static MIC_PEAK: std::sync::atomic::AtomicI64 = std::sync::atomic::AtomicI64::new(0); // 本窗口峰值*1000（诊断用）
/// 给页面的实时音量（2026-12-23 zhp：声带在待机时「一直在简单地动、跟我的声音没关系」）。
/// 采集线程每帧（10ms，消回声之后、没静音时）把这一帧的峰值×10000 记进来——只增不减，
/// 由推送线程取走清零。只是读一个数：不碰音频通路；三条采集路径（AEC3 / VPIO / 裸采）都记。
pub static MIC_LVL: std::sync::atomic::AtomicU32 = std::sync::atomic::AtomicU32::new(0);

/// 记一帧的峰值（0~1 → 0~10000；超界夹住）。
fn note_level(peak: f32) {
    let v = (peak.clamp(0.0, 1.0) * 10000.0) as u32;
    MIC_LVL.fetch_max(v, Ordering::Relaxed);
}

/// 取走上一个窗口的峰值（0~1），顺带清零。
fn take_level() -> f32 {
    MIC_LVL.swap(0, Ordering::Relaxed) as f32 / 10000.0
}

/// 音量推送线程：收音期间每 50ms 把这 50ms 内的峰值发给页面（事件 v-lvl，{v:0~1}）。
/// 页面此前只能靠「转写文字到了」顶一下声带——待机不转写，声带就只剩一条跟声音无关的
/// 底噪动画。跟「聆听」走（与 mic_thread 同一个起落），断线重连不打断。
fn level_push_thread(app: AppHandle) {
    set_audio_thread_qos();   // 页面每帧在等这个数：别被 App Nap 拖成一阵一阵的
    log_voice("音量推送线程已启动（50ms 一送）");
    while RUNNING.load(Ordering::SeqCst) {
        std::thread::sleep(Duration::from_millis(50));
        let v = take_level();
        let _ = app.emit("v-lvl", json!({"v": (v * 1000.0).round() / 1000.0}));
    }
    MIC_LVL.store(0, Ordering::Relaxed);
    let _ = app.emit("v-lvl", json!({"v": 0}));   // 收尾归零：页面不留最后一声
    log_voice("音量推送线程退出：聆听结束");
}

// ── 麦流采集自检（2026-12-04：旧流卡死在共享队列锁上被实时回调饿死→麦克风 13 路
// 叠加。实时回调与消费线程全改 try_lock 永不阻塞；2026-12-07 定案后线程不再随连接
// 重建，「有几路麦克风在灌」只认一个物理量：采集线程 5 秒处理的帧数 fed，一路≈500）──
pub static AEC_CB_SAMPLES: AtomicUsize = AtomicUsize::new(0); // 本窗口回调交付原始样本数
pub static AEC_CB_DROP: AtomicUsize = AtomicUsize::new(0); // 回调 try_lock 失败丢弃次数
/// 会话静默态跨重连保持（2026-11-11 zhp「重启之后保持之前的状态」）：下行
/// silent_enter/silent_exit 刷新；重连 URL 带 mode=silent/persist 让引擎新
/// 会话按原状态开局（引擎重启=壳自动重连，静默待机不再被打散成对话）。
/// 用户主动停（stop_session）清零——下次开语音回归对话态由用户意图决定。
static SILENT_ON: AtomicBool = AtomicBool::new(false);
static SILENT_PERSIST: AtomicBool = AtomicBool::new(false);

/// 上行 WS 消息：PCM 音频帧（Binary）与控制帧（TEXT）分开——云端 voice_ws_routes
/// 只认 TEXT JSON 里的 {"type":"stop"}；Binary 一律喂 ASR（2026-11-04 实证修复）
#[derive(Debug)]
pub enum OutMsg {
    /// 麦克风帧。at = 采集线程交出这一帧的时刻（量上行滞留用，见 UPLINK_LAG_MAX_MS）
    Pcm { bytes: Vec<u8>, at: std::time::Instant },
    /// 用户停：会话的最后一条上行，发出后会话循环即收场
    Stop,
    /// 其他 TEXT JSON 控制帧（playback_stopped_at 等；引擎按 type 分支扩展）
    Json(String),
}

impl OutMsg {
    pub fn pcm(bytes: Vec<u8>) -> OutMsg {
        OutMsg::Pcm { bytes, at: std::time::Instant::now() }
    }
}
/// 当前连接的上行队列：连上时登记、收场时撤下。麦克风帧与播放上报都往这里投——
/// 它们的寿命跟「聆听」走（聆听期间一直在产），不跟某一条连接走。
pub static WS_TX: Mutex<Option<tokio::sync::mpsc::UnboundedSender<OutMsg>>> = Mutex::new(None);

/// 把一条上行交给当前连接。false = 此刻没有连接（重连退避中 / 引擎不在 / 会话已
/// 收场），这一条就地丢弃：实时麦克风帧晚到没有价值，攒着只会让新连接一上来先收到
/// 一阵过期音频。此前麦克风线程人手一份连接的发送端、跟着连接一起重建；现在线程
/// 只有一份，每帧来这里找出口。
fn uplink_send(item: OutMsg) -> bool {
    let tx = WS_TX.lock().unwrap_or_else(|e| e.into_inner()).clone();
    match tx {
        Some(tx) => tx.send(item).is_ok(),
        None => false,
    }
}

/// 上行滞留标尺（2026-12-06「播报时转写不出/打断不灵敏」主因定谳：麦克风帧在壳的
/// 发送队列里攒约 1 秒才发出去）。一帧麦克风音频从采集线程入队到会话循环发出的
/// 滞留时长，只留窗口内最大值：会话循环写（取大），采集线程每 5s 读走清零并入
/// 统计行。健康值是个位数毫秒；上了百毫秒 = 上行又被什么拖住了。
static UPLINK_LAG_MAX_MS: AtomicU64 = AtomicU64::new(0);

fn note_uplink_lag(lag: Duration) {
    UPLINK_LAG_MAX_MS.fetch_max(lag.as_millis() as u64, Ordering::Relaxed);
}

// ── 音频设备亲和 ──
// 起因（2026-12-02 zhp 蓝牙抢占问题）：耳机连 Mac 后，下一次语音会话的
// 常驻采集流绑上耳机麦 → 蓝牙进 HFP/SCO 通话链（耳机同时只维持一条活动链）
// → iPhone 抢不回 A2DP 音乐，只有关蓝牙能解。
// 规则（2026-12-07 定稿）：
//   耳朵（采集）钉本机内置设备——不碰耳机麦，蓝牙就不进通话链，耳机留给人。
//   嘴（播放）跟随系统选中的输出设备——人把声音路由到哪，小满就从哪出声
//   （戴着耳机就从耳机听）。12-02 曾把嘴也钉在内置扬声器上，那是顺手带上
//   的（根因链只关采集），副作用=戴着耳机听不到小满（2026-12-07 zhp）。
// 优先级：环境变量显式指定 > 上述规则（内置 / 系统默认）。
const AUDIO_BUILTIN_HINTS: [&str; 3] = ["Built-in", "内建", "MacBook"];

// D2 设备形态判据（2026-12-07 zhp 拍板「蓝牙也分耳机还是音箱」）：喇叭会不会
// 把声音漏进麦克风。耳机形态（戴耳朵上）不外漏 → AEC 参考喂零近端直通；
// 扬声器形态外漏 → 照旧消回声。判据优先级：同名输入设备在（HFP 双向=耳麦）
// > 耳机名 > 扬声器名 > 内置 > 判不出保守按外漏。
const AUDIO_HEADPHONE_HINTS: [&str; 7] =
    ["airpods", "airpod", "headphone", "headset", "earbuds", "耳机", "耳麦"];
const AUDIO_SPEAKER_HINTS: [&str; 8] = [
    "扬声器", "speaker", "音箱", "homepod", "display", "显示器", "hdmi", "airplay",
];

/// 纯名称判据（供测试）：Some(false)=耳机形态不外漏，Some(true)=扬声器形态外漏，
/// None=名称判不出（交给 input 作用域/保守缺省）。
fn leak_name_hint(name_lower: &str) -> Option<bool> {
    if AUDIO_HEADPHONE_HINTS.iter().any(|h| name_lower.contains(h)) {
        return Some(false);
    }
    if AUDIO_SPEAKER_HINTS.iter().any(|h| name_lower.contains(h)) {
        return Some(true);
    }
    None
}

/// 这台输出设备播声音会不会漏进麦克风（决定 AEC 直通还是照旧）。
fn leaks_to_mic(host: &cpal::Host, name: &str) -> bool {
    // ① 同名输入设备存在 = 双向设备（HFP 耳机/USB 耳麦有麦形态）→ 戴着不外漏。
    //    （cpal Device 无 PartialEq，按名字对表；蓝牙耳机 A2DP 纯输出态输入
    //    端点会缺席，落不到这条，由②兜）
    if let Ok(hit) = host
        .input_devices()
        .map(|mut it| it.any(|d| d.name().map(|n| n == name).unwrap_or(false)))
    {
        if hit {
            return false;
        }
    }
    // ②③ 名称判据；④ 内置扬声器必外漏；⑤ 判不出保守按外漏（AEC 照旧，宁多消
    // 不可漏——回声漏进上行是事故，耳机多消一次只是白费）
    leak_name_hint(&name.to_lowercase())
        .or_else(|| {
            if AUDIO_BUILTIN_HINTS.iter().any(|h| name.contains(h)) {
                Some(true)
            } else {
                None
            }
        })
        .unwrap_or(true)
}

fn builtin_device(host: &cpal::Host, output: bool) -> Option<cpal::Device> {
    let hit = |d: &cpal::Device| {
        AUDIO_BUILTIN_HINTS
            .iter()
            .any(|h| d.name().unwrap_or_default().contains(h))
    };
    if output {
        host.output_devices().ok()?.find(hit)
    } else {
        host.input_devices().ok()?.find(hit)
    }
}

fn env_device(host: &cpal::Host, key: &str, output: bool) -> Option<cpal::Device> {
    let want = std::env::var(key).ok()?;
    if want.is_empty() {
        return None;
    }
    let eq = |d: &cpal::Device| d.name().map(|n| n == want).unwrap_or(false);
    if output {
        host.output_devices().ok()?.find(eq)
    } else {
        host.input_devices().ok()?.find(eq)
    }
}

fn pick_input(host: &cpal::Host) -> Option<cpal::Device> {
    env_device(host, "DIGITAL_LIFE_AUDIO_INPUT", false)
        .or_else(|| builtin_device(host, false))
        .or_else(|| host.default_input_device())
}

/// 嘴：环境变量指定的设备 > 系统当前选中的输出设备。系统换了输出会跟着换，
/// 见 follow_output（播放流常驻，设备在段与段之间换）。
fn pick_output(host: &cpal::Host) -> Option<cpal::Device> {
    env_device(host, "DIGITAL_LIFE_AUDIO_OUTPUT", true)
        .or_else(|| host.default_output_device())
}

/// 播放起止回报（2026-11-11 zhp「还有需要修的一起修」）：引擎侧 note_web_playback
/// 据此精确维护 TTS 标记生命周期（is_tts_active 从「合成入队+30s 过期」升级为
/// 「真播出/真播完」），打断/回声判定窗口拿真值。沿用浏览器同款协议 tts_playback。
fn send_playback_state(started: bool) {
    if let Some(tx) = WS_TX.lock().unwrap().as_ref() {
        let _ = tx.send(OutMsg::Json(
            serde_json::json!({"type": "tts_playback",
                               "state": if started { "start" } else { "end" }})
                .to_string(),
        ));
    }
}
pub static INSTANCE: Mutex<String> = Mutex::new(String::new());

static T0: std::sync::OnceLock<std::time::Instant> = std::sync::OnceLock::new();

/// 进程内相对时刻（诊断日志时间戳，如 t=25.3s；与引擎日志对齐看发射时刻）
pub fn tmark() -> String {
    let t = T0.get_or_init(std::time::Instant::now).elapsed().as_secs_f64();
    format!("t={t:.1}s")
}

fn now_ts() -> f64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

// ─────────────────── 语音链路日志（root/var/logs/shell-voice.log）───────────────────
// 断点测试（2026-11-09 zhp"没日志你查个毛"）：stop 到没到壳、play_interrupt 跑没跑、
// 播放线程为什么没停——每段逻辑一行留痕，与引擎日志（shell-engine.log）同目录同
// 时间风格，两边对表直接判案。stderr 会丢（GUI 双击启动），必须落文件。

static LOG_LOCK: Mutex<()> = Mutex::new(());

/// panic hook 专用入口（main.rs 无 microphone 上下文也要能落日志）
pub(crate) fn log_voice_pub(msg: &str) {
    log_voice(msg);
}

fn log_voice(msg: &str) {
    use std::io::Write;
    let _g = LOG_LOCK.lock().unwrap();
    let path = crate::platform::shell_root().join("var/logs/shell-voice.log");
    if let Ok(mut f) = std::fs::OpenOptions::new().create(true).append(true).open(path) {
        let ts = chrono::Local::now().format("%Y-%m-%d %H:%M:%S%.3f");
        let _ = writeln!(f, "{ts} [shell] {msg}");
    }
}

/// AEC 辅助线程 QoS（2026-11-11 回声残留根修）：std::thread 默认 DEFAULT
/// QoS——长播报期间 app 处于"用户在听"静默态，macOS App Nap 对这类线程做
/// 定时器合并，sleep(5ms) 一阵阵被拖到几十 ms → 参考队列积压（实测
/// backlog_peak 1024→11232≈234ms 失配）→ AEC3 重收敛 → 窗口期回声直漏进
/// ASR（引擎 echo gate coverage 0.26-0.40 实证）。USER_INTERACTIVE 不受
/// App Nap 节流；cpal 音频回调本身在 RT 线程不受影响。
fn set_audio_thread_qos() {
    unsafe {
        libc::pthread_set_qos_class_self_np(
            libc::qos_class_t::QOS_CLASS_USER_INTERACTIVE,
            0,
        );
    }
}

/// 事件桥：转发到 webview 渲染（气泡/抽屉/状态）；同步落 stdout 便于诊断
fn emit_ev(app: &AppHandle, ty: &str, text: &str) {
    eprintln!("[v-ev] {ty}: {text}");
    let _ = app.emit("v-ev", json!({"type": ty, "text": text, "ts": now_ts()}));
}

fn emit_raw(app: &AppHandle, v: serde_json::Value) {
    let _ = app.emit("v-ev", v);
}

fn emit_st(app: &AppHandle, text: &str, liv: bool) {
    eprintln!("[v-st] {text} (live={liv})");
    let _ = app.emit("v-st", json!({"text": text, "liv": liv}));
}

// ────────────────────────── WAV 解码（hound，开源）──────────────────────────

/// 播放线程的输入项（主队列 rx）。主队列保持「一个 Clip=一个完整可播单位」：
/// Whole=旧协议整段（本地引擎、流式开关关：完整 WAV 一次到）；
/// StreamStart=B4 流式段开场（分片不进主队列，走 STREAM_* 侧通道——流式段播着
/// 的时候下一段的 StreamStart 可能已在主队列排着，分片混进去会错序）。
enum Clip {
    Whole {
        samples: Vec<f32>,
        rate: u32,
        /// 段号与文本标签（配对自先行到达的 tts_segment JSON；-1=未配对）。
        /// 打断位置回传的材料（2026-11-09 zhp"打断位置事件注入"）。
        seq: i64,
        text: String,
    },
    StreamStart {
        /// 云端合成采样率（24000）
        rate: u32,
        seq: i64,
        text: String,
    },
}

/// B4 流式段的分片与收尾标记（STREAM_* 侧通道）。
enum StreamItem {
    /// 裸 PCM：16bit LE / 单声道 / 云端采样率
    Data(Vec<u8>),
    /// 段收尾（引擎 END 标记；false=合成中断，播到已到的半截为止）。
    /// 这是本段完成的唯一信号——槽位 open 翻 false 后，播到槽底才算完。
    End(bool),
}

/// 在播流式段的分片通道发送端。装上（tts_stream_start）=下行二进制按裸 PCM
/// 分片路由；拆掉（tts_stream_end / 断线清理）=恢复整段 WAV 解码。同一时刻
/// 至多一个 open 段（引擎逐段串行下发），打断后迟到的分片 send 失败即弃。
static STREAM_TX: Mutex<Option<std::sync::mpsc::Sender<StreamItem>>> = Mutex::new(None);
/// 已开场未开播段的分片接收端队列 (seq, rx)：start 到达即入队，播放线程起播
/// 时按段号取自己那份。B4 竞态根修（2026-12-07 21:22 实锤：合成 1s/段、播放
/// 3~5s/段，下一段的 start 赶在上一段开播前到达时，旧全局单通道被顶掉——
/// 上一段音频孤儿化、播放线程的上一段槽位反而取到顶上来的下一段通道，
/// ①→③出声、②整句无声）。通道跟段配对后，start 何时到都偷不走已装通道。
type StreamQueue = std::collections::VecDeque<(i64, std::sync::mpsc::Receiver<StreamItem>)>;
static STREAM_PENDING: Mutex<StreamQueue> = Mutex::new(std::collections::VecDeque::new());

/// 按段号从队列里取本段的分片接收端。先剪掉 seq 更小的陈年残留（打断/丢段时随主
/// 队列一起被弃的段，其通道会滞留在这里），再严格配对：队首段号不符（>
/// 目标=本段通道已不在）→ 原样放回并按无通道处理。
///
/// 配对逻辑只认传进来的队列、不碰全局（2026-12-23 zhp「测试偶尔红看一下为啥」：
/// 此前它直接锁全局 STREAM_PENDING，单测也只能往这个全局里塞——同组两条测试并行跑，
/// 一条的清空 / 入队插进另一条的中间就红，凑一对并行跑 40 遍红 30 遍。逻辑和全局
/// 拆开后，测试各用各的队列，怎么并行都互不相干）。
fn take_channel_from(q: &mut StreamQueue, seq: i64) -> Option<std::sync::mpsc::Receiver<StreamItem>> {
    while let Some((s, _)) = q.front() {
        if *s < seq {
            q.pop_front();
        } else {
            break;
        }
    }
    match q.pop_front() {
        Some((s, rx)) if s == seq => Some(rx),
        Some((s, rx)) => {
            log_voice(&format!("stream 通道错位 seq={s}!={seq}：本段无通道"));
            q.push_front((s, rx));
            None
        }
        None => None,
    }
}

/// 按段号取本段的分片接收端（全局待播队列）。
fn take_stream_channel(seq: i64) -> Option<std::sync::mpsc::Receiver<StreamItem>> {
    let mut q = STREAM_PENDING.lock().unwrap_or_else(|e| e.into_inner());
    take_channel_from(&mut q, seq)
}

/// 按段号摘除本段通道（段被丢弃/张不起嘴时调用）：顺手剪掉更小的陈年残留。
fn drop_stream_channel(seq: i64) {
    let _ = take_stream_channel(seq);
}

fn clear_stream_channels() {
    STREAM_PENDING
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .clear();
}

fn decode_wav(data: &[u8]) -> Result<Clip, String> {
    let cur = std::io::Cursor::new(data.to_vec());
    let mut rdr = hound::WavReader::new(cur).map_err(|e| format!("wav open: {e}"))?;
    let spec = rdr.spec();
    let rate = spec.sample_rate;
    let ch = spec.channels as usize;
    let mut mono: Vec<f32> = Vec::new();
    match spec.sample_format {
        hound::SampleFormat::Int => {
            let max = (1u32 << (spec.bits_per_sample.saturating_sub(1))) as f32;
            for s in rdr.samples::<i32>() {
                match s {
                    Ok(v) => mono.push(v as f32 / max),
                    Err(e) => return Err(format!("wav sample: {e}")),
                }
            }
        }
        hound::SampleFormat::Float => {
            for s in rdr.samples::<f32>() {
                match s {
                    Ok(v) => mono.push(v),
                    Err(e) => return Err(format!("wav sample: {e}")),
                }
            }
        }
    }
    if ch > 1 && !mono.is_empty() {
        mono = mono.chunks(ch).map(|c| c.iter().sum::<f32>() / ch as f32).collect();
    }
    Ok(Clip::Whole { samples: mono, rate, seq: -1, text: String::new() })
}

// ────────────────────────── 原生扬声器播放线程 ───────────────────────────

// 常驻播放会话（2026-11-05 zhp "TTS 只播第一句"根治）：此前每段 clip 重建 cpal
// stream——macOS CoreAudio 在旧 stream drop 后的短窗口内重建同设备 stream 偶发
// 失败，失败被 eprintln 吞掉=该段静默跳过，体感"只播第一句"。现在每段=换共享
// 槽位里的待播数据+等消费完。整路流只在两种情况重开：小满要说话（张嘴）与系统
// 换了输出设备（跟 follow_output，只在段与段之间换）；说完闲 30s 闭嘴。
struct SegSlot {
    data: Vec<f32>,
    pos: usize,
    done: Option<std::sync::mpsc::Sender<()>>,
    seq: i64,
    text: String,
    /// B4 流式段=未收尾（true）：播到槽底只是「等下一片」（回调填静音），
    /// 不是播完。结束标记把它翻 false，播到槽底才算完——瞬时空槽绝不误判
    /// 成段尾（整段模式恒 false，行为与旧版逐字节一致）。
    open: bool,
}

/// 播放回调的槽位推进（提出为纯函数供单测）：填输出、推进游标，返回
/// 「本回调后槽位是否该收（取走+发 done）」。B4 语义：open=true 的流式槽
/// 播到槽底只是等下一片（填静音），不算完；收尾（open=false）播到槽底=完。
fn slot_advance(seg: &mut SegSlot, out: &mut [f32]) -> bool {
    for o in out.iter_mut() {
        if seg.pos < seg.data.len() {
            *o = seg.data[seg.pos];
            seg.pos += 1;
        } else {
            *o = 0.0;
        }
    }
    seg.pos >= seg.data.len() && !seg.open
}
// 播放打断（2026-11-05 zhp "重叠/重播旧句/播前一句"根治）：引擎打断（用户
// 开口→stop_playback）会下发 stop_tts/barge_in，壳此前不处理→排队的旧段照
// 播（=重叠+重播旧句+滞后一拍）。abort 代际+清槽位=当前段静音、等待循环提
// 前退出；rx 积压由 player_thread 收段时代际比对丢弃。
struct PlayShared {
    slot: std::sync::Mutex<Option<SegSlot>>,
    /// 最近放槽的段（seq, text）——打断位置回传材料（正在播/刚播的段）
    last_seg: std::sync::Mutex<(i64, String)>,
    abort: std::sync::atomic::AtomicU64,
}
static PLAY: std::sync::OnceLock<PlayShared> = std::sync::OnceLock::new();
fn play_interrupt() {
    if let Some(p) = PLAY.get() {
        // 同锁原子化（2026-11-09 竞态根治）：旧实现 abort+1 与 player 放槽
        // "取段→重采样→读代际→放槽"赛跑——stop 落在该窗口内被 player 的
        // load 看成"已是新代际没人打断我"→段照播+积压不清=整场打断失效
        // （18:47 实证：引擎三次 stop 全发、壳播报继续）。现在两边都持
        // slot 锁做代际操作：放槽前锁内必见代际变化，窗口归零。
        let (old, seg_at_cut) = {
            let mut g = match p.slot.lock() {
                Ok(g) => g,
                Err(e) => {
                    log_voice(&format!("interrupt! slot 锁中毒 {e}"));
                    return;
                }
            };
            // 空打断判据（2026-12-25 自动静默不触发根治）：槽里有段才算
            // 「掐断了正在播的话」。段播完回调已收槽（slot=None），此刻背景
            // 音连发的 stop_tts 只是清空气槽——不能拿 last_seg 的旧段号冒充
            // 打断位置上行（seq=68 三十多条刷屏、自动静默 90s 永远凑不满）。
            let was_playing = g.is_some();
            let old = p.abort.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            *g = None;   // 当前段立即静音；done 等待循环见代际变化即退
            let seg_at_cut = if was_playing {
                p.last_seg.lock().unwrap().clone()
            } else {
                (-1, String::new())
            };
            (old, seg_at_cut)
        };
        log_voice(&format!("interrupt! abort {}→{}，槽位清空", old, old + 1));
        // 打断位置上行（2026-11-09 zhp"打断位置事件注入"）：被掐断时刻正在
        // 播的段号+文本回传引擎——随用户话事件带出，agent 才知道"自己被打
        // 断在哪一句"（此前只有未播段清单，不知道声停在哪个字）
        if seg_at_cut.0 >= 0 {
            if let Some(tx) = WS_TX.lock().unwrap().as_ref() {
                let msg = json!({"type": "playback_stopped_at",
                                 "seq": seg_at_cut.0, "text": seg_at_cut.1});
                let _ = tx.send(OutMsg::Json(msg.to_string()));
                log_voice(&format!("上行 playback_stopped_at seq={} {}", seg_at_cut.0, seg_at_cut.1));
            }
        }
    } else {
        log_voice("interrupt! PLAY 未初始化（播放线程未启动，无可停）");
    }
}

/// 说话期间多久看一次系统输出设备（变了就跟着换）；也是空闲维护的节拍。
const OUTPUT_DEVICE_POLL: Duration = Duration::from_millis(1000);

/// 一路在跑的播放流 = 小满此刻的「嘴」
struct OutSink {
    name: String,
    /// 设备采样率与声道数：每段放槽前按它重采样、上混（见 to_device）
    rate: u32,
    ch: usize,
    stream: cpal::Stream,
}

/// 单声道音频（src_rate）→ 设备格式（dst_rate、ch 声道交织）。线性插值重采样，
/// 每个声道填同一个值。云端 TTS 是单声道：按设备立体声道直接消费会 2 样本/帧
/// =2 倍速播放（2026-11-04 实锤）。
fn to_device(samples: &[f32], src_rate: u32, dst_rate: u32, ch: usize) -> Vec<f32> {
    let step = src_rate as f64 / dst_rate as f64;
    let mut mono: Vec<f32> =
        Vec::with_capacity((samples.len() as f64 / step) as usize + 8);
    let mut pos = 0.0f64;
    while pos < samples.len() as f64 {
        let i0 = pos as usize;
        let frac = pos - i0 as f64;
        let v = if i0 + 1 < samples.len() {
            samples[i0] * (1.0 - frac as f32) + samples[i0 + 1] * frac as f32
        } else {
            samples[i0]
        };
        mono.push(v);
        pos += step;
    }
    let mut frames: Vec<f32> = Vec::with_capacity(mono.len() * ch);
    for v in mono {
        for _ in 0..ch {
            frames.push(v);
        }
    }
    frames
}

/// 跨分片连续的线性插值重采样器（B4 流式段）：分片边界保留「游标+尾巴」，
/// 下一片接上继续插——分片喂入与一次性喂入逐样本一致（测试锁定）。
/// 吃裸 PCM（16bit LE 单声道，云端采样率），吐设备格式交织帧。
struct StreamResampler {
    /// 源率单声道样本；已消费头部在每次 take 后丢弃（游标归位重算）
    carry: Vec<f32>,
    /// 相对 carry 头部的插值游标（分数）
    pos: f64,
    src_rate: u32,
}

impl StreamResampler {
    fn new(src_rate: u32) -> Self {
        Self { carry: Vec::new(), pos: 0.0, src_rate }
    }

    fn push_pcm(&mut self, pcm: &[u8]) {
        self.carry.reserve(pcm.len() / 2 + 8);
        for c in pcm.chunks_exact(2) {
            self.carry.push(i16::from_le_bytes([c[0], c[1]]) as f32 / 32768.0);
        }
    }

    /// 已缓冲的源样本数（预缓冲判据）
    fn buffered(&self) -> usize {
        self.carry.len()
    }

    /// 吐出当前能插出的所有设备格式帧。flush=true 时把最后悬着的样本直出
    ///（恰好一枚，段尾精确收口，与 to_device 的尾样本语义一致）。
    fn take_frames(&mut self, dst_rate: u32, ch: usize, flush: bool) -> Vec<f32> {
        let step = self.src_rate as f64 / dst_rate as f64;
        let mut frames = Vec::new();
        loop {
            let i0 = self.pos as usize;
            if i0 + 1 < self.carry.len() {
                let frac = (self.pos - i0 as f64) as f32;
                let v = self.carry[i0] * (1.0 - frac) + self.carry[i0 + 1] * frac;
                for _ in 0..ch {
                    frames.push(v);
                }
                self.pos += step;
            } else if flush && i0 < self.carry.len() {
                let v = self.carry[i0];
                for _ in 0..ch {
                    frames.push(v);
                }
                break;   // flush 只补最后悬着的一枚
            } else {
                break;
            }
        }
        // 扔掉已消费头部：游标减去整段偏移，carry 紧凑化
        let keep_from = self.pos as usize;
        if keep_from > 0 {
            self.carry.drain(..keep_from);
            self.pos -= keep_from as f64;
        }
        frames
    }
}

/// 在指定输出设备上建一路播放流并跑起来。建不成=什么都不留（调用方继续用旧嘴）。
/// `host` 供 D2 设备形态判据（同名输入设备对表）。
fn open_sink(device: cpal::Device, shared: &'static PlayShared, host: &cpal::Host) -> Result<OutSink, String> {
    let name = device.name().unwrap_or_default();
    let cfg: cpal::StreamConfig = match device.default_output_config() {
        Ok(c) => c.config(),
        Err(e) => return Err(format!("{name}: 设备参数 {e}")),
    };
    let rate = cfg.sample_rate.0;
    let ch = cfg.channels as usize;
    // D2（2026-12-07 zhp「都可以做」）：耳机形态不外漏 → AEC 参考喂零近端直通
    // （免双讲期残差抑制的音质代价）；扬声器/判不出 → 照旧消回声。参考照推
    // （只是零），消回声器照样随这张嘴生灭。
    let aec_bypass = !leaks_to_mic(host, &name);
    log_voice(&format!(
        "播放设备 {} AEC={}（D2 形态判据）",
        name,
        if aec_bypass { "直通" } else { "消回声" }
    ));
    // 这张嘴的编号：回调凭它入队参考（只认当前的嘴），流跑起来之后才挂牌
    let mouth = AEC_MOUTH_SEQ.fetch_add(1, Ordering::SeqCst) + 1;
    let s_slot = &shared.slot;
    let stream = device
        .build_output_stream(
            &cfg,
            move |out: &mut [f32], _| {
                let mut g = s_slot.lock().unwrap();
                if let Some(seg) = g.as_mut() {
                    // B4：流式槽（open=true）播到槽底=填静音等下一片，不收；
                    // 收尾（open=false）播到槽底才取槽+发 done
                    if slot_advance(seg, out) {
                        let SegSlot { done, .. } = g.take().unwrap();
                        if let Some(tx) = done {
                            let _ = tx.send(());
                        }
                    }
                } else {
                    for o in out.iter_mut() {
                        *o = 0.0;
                    }
                }
                // AEC3 render 参考（2026-11-10 立项）：壳自持播放流样本直喂 APM
                // reverse——同一份数据既进扬声器又进 APM，完美对齐无需 loopback 采集
                //（软件 AEC 通常最难啃的部分，本壳条件最好）。静音段照推。
                if AEC_ON.load(Ordering::SeqCst) {
                    // D2 直通（耳机形态）：参考喂零——AEC3 见零远端=近端原样通过，
                    // 双讲期不再被残差抑制拉低音质；扬声器形态走下方原路消回声
                    let mono: Vec<f32> = if aec_bypass {
                        vec![0.0f32; out.len() / ch.max(1)]
                    } else {
                        downmix_interleaved(out, ch)
                    };
                    aec_ref_push(mouth, rate, &mono);
                }
            },
            |e| eprintln!("play err: {e}"),
            None,
        )
        .map_err(|e| format!("{name}: 常驻 stream 建失败 {e}"))?;
    stream.play().map_err(|e| format!("{name}: stream 启动 {e}"))?;
    // 新嘴上人：旧嘴的消回声器退役（它学的是旧设备/旧一次开流的回声路径），
    // 再把这一张挂牌。建不成/起不来走不到这里，旧嘴照旧
    aec_mouth_retire();
    aec_mouth_arrive(mouth);
    Ok(OutSink { name, rate, ch, stream })
}

/// 说话期间跟着系统的输出设备走：系统换了输出（戴上/摘下耳机、切到显示器音箱）
/// 或设备参数变了，就换一路播放流。只在段与段之间调——那一刻槽位是空的，新旧
/// 两路回调送进 AEC 参考的都是静音，重叠几十毫秒无害。先建新的、跑起来再停旧的：
/// 任何时刻都有一路在跑（2026-11-05 的坑：停了旧流再建，短窗内重建偶发失败=
/// 段静默跳过）。新的建不起来（设备刚拔、驱动没就绪）就继续用现在这路，下回再看。
fn follow_output(host: &cpal::Host, cur: OutSink, shared: &'static PlayShared) -> OutSink {
    let Some(want) = pick_output(host) else {
        return cur;   // 系统一时给不出默认输出（设备正在切换）：先别动
    };
    let want_name = want.name().unwrap_or_default();
    let cfg = want.default_output_config().map(|c| c.config());
    // cpal 的 Device 没有相等比较（platform 层不带 PartialEq），按名字+参数认：
    // 同名设备罕见；就算同名不同机，代价只是多换一次流，不出声
    if want_name == cur.name
        && matches!(&cfg, Ok(c) if c.sample_rate.0 == cur.rate && c.channels as usize == cur.ch)
    {
        return cur;
    }
    match open_sink(want, shared, host) {
        Ok(next) => {
            let _ = cur.stream.pause();
            log_voice(&format!("播放设备切换 {} → {}", cur.name, next.name));
            next
        }
        Err(e) => {
            eprintln!("playback: 换到 {want_name} 失败（{e}），继续用 {}", cur.name);
            cur
        }
    }
}

/// 放一段（整段模式）进当前嘴的槽位并等它消费完（或被打断）。
/// 返回时这段已经出过声/作废。
fn play_clip(shared: &'static PlayShared, sink: &OutSink, samples: Vec<f32>, rate: u32,
             seq: i64, text: &str, my_gen: &mut u64,
             rx: &std::sync::mpsc::Receiver<Clip>, app: &AppHandle) {
    // 从空闲醒来先消化陈年打断缺口（2026-11-09 19:31 判案）：阻塞开始时
    // rx 必空，此刻取到的段与队列里排着的段均为打断后引擎推送的新段
    // （旧回复尾巴已在 aborted/drop-stale 的清积压分支清净）——不追平会
    // 把空闲期间的打断误算到新段头上：19:31:44.718 实锤，42.9 空闲中
    // 打断 → 44.7 新回复第一句被 drop-stale 误丢=「从第二句开始播报」
    let cur0 = shared.abort.load(std::sync::atomic::Ordering::SeqCst);
    if cur0 != *my_gen {
        log_voice(&format!("空闲期间打断消化 {}→{}", my_gen, cur0));
        *my_gen = cur0;
    }
    log_voice(&format!("play take {} 样本 rate={}", samples.len(), rate));
    let _ = app.emit("v-ev", json!({"type": "tts_audio", "playing": true}));
    // 单声道 → 当前这台设备的格式（采样率、声道数）。设备换了，下一段按新设备的来
    let frames = to_device(&samples, rate, sink.rate, sink.ch);
    // 换槽位 + 等消费完。代际基线语义（2026-11-09 19:19 判案根治）：player 持有
    // my_gen=自我最后一次确认的代际，放槽前锁内比"当前 abort != my_gen"——
    // 旧实现 load 当前值再比当前值恒等恒过，打断落在"取段→读值"窗口内被吞
    // （19:19:23.082 实锤：两次 interrupt 后照放槽续播）。放槽成功才把 my_gen
    // 追平当前值（打断已消化，此后到货段放行）。
    let (done_tx, done_rx) = std::sync::mpsc::channel::<()>();
    {
        let mut g = shared.slot.lock().unwrap();
        let cur = shared.abort.load(std::sync::atomic::Ordering::SeqCst);
        if cur != *my_gen {
            // 取段→放槽窗口内发生过打断：本段丢弃+积压清空，基线追平
            let mut dropped = 0;
            while rx.try_recv().is_ok() { dropped += 1; }
            log_voice(&format!("play drop-stale（取段后发生过打断 {}→{cur}）清积压 {dropped} 段", my_gen));
            *my_gen = cur;
            let _ = app.emit("v-ev", json!({"type": "tts_audio", "playing": false}));
            return;
        }
        *g = Some(SegSlot { data: frames, pos: 0, done: Some(done_tx),
                            seq, text: text.to_string(), open: false });
        *shared.last_seg.lock().unwrap() = (seq, text.to_string());
    }
    log_voice(&format!("play start gen={} seq={} {}", my_gen, seq,
                       text.chars().take(16).collect::<String>()));
    send_playback_state(true);
    let mut aborted = false;
    let mut waited = 0;
    loop {
        if shared.abort.load(std::sync::atomic::Ordering::SeqCst) != *my_gen {
            aborted = true;
            break;
        }
        match done_rx.recv_timeout(std::time::Duration::from_millis(100)) {
            Ok(()) => break,
            Err(std::sync::mpsc::RecvTimeoutError::Timeout) => {
                waited += 100;
                if waited > 120_000 {
                    eprintln!("playback: 段播超时 120s，跳过");
                    log_voice("play 超时 120s 强制跳过");
                    *shared.slot.lock().unwrap() = None;
                    break;
                }
            }
            // 槽被 play_interrupt 清（SegSlot 连 done_tx 一起 drop）=被打断，
            // 立即退出。旧实现误当"正常播完"（aborted=false 不清积压直接
            // 续播下一段）——19:19:23.081 实锤：interrupt 同毫秒"play done"
            // 假象+take 下一段续播=打断不生效主凶
            Err(std::sync::mpsc::RecvTimeoutError::Disconnected) => {
                aborted = true;
                break;
            }
        }
    }
    if aborted {
        let mut dropped = 0;
        while rx.try_recv().is_ok() { dropped += 1; }   // 打断：清空积压旧段
        log_voice(&format!("play aborted（播中被打断）清积压 {dropped} 段"));
        *my_gen = shared.abort.load(std::sync::atomic::Ordering::SeqCst);
        send_playback_state(false);
        let _ = app.emit("v-ev", json!({"type": "tts_audio", "playing": false}));
    } else {
        log_voice("play done（本段播完）");
        // 播完即清（2026-12-25）：last_seg 只代表「正在播/刚被掐断」的段，
        // 留着旧段号=下个空打断拿它冒充打断位置。超时强跳也落这条
        // （aborted 未置位）。
        *shared.last_seg.lock().unwrap() = (-1, String::new());
        send_playback_state(false);
    }
}

// ── B4 流式段播放参数 ──
/// 预缓冲：攒够这么多毫秒的源样本再开槽起播，盖住分片间网络抖动。云端首帧
/// ~0.4s 就到、逐帧渐进（实测 33 帧/2.4s 音频），120ms≈首片+半片——起播仍比
/// 「整段攒完」快一个量级，且槽内总有存货（回调填静音的概率趋近零）。
const STREAM_PREBUF_MS: u64 = 120;
/// 首片迟迟不到的兜底（云断流/极短段已尽）：超时按已有内容开槽
const STREAM_FIRST_WAIT_MS: u64 = 800;
/// 流式中途断供兜底：这么久一片没到，按收尾处理（END 可能已丢，别让槽位挂死）
const STREAM_STALL_MS: u64 = 30_000;
/// 收尾后的播完等待上限（与 play_clip 同款）
const STREAM_DONE_WAIT_MS: u64 = 120_000;

/// B4 流式段播放：预缓冲起播 → 分片边到边补槽 → END 收口。返回时本段已
/// 播完/被打断/半截收尾。分片从本段配对的侧通道取（STREAM_PENDING 按 seq
/// 取走；主队列保持整段单位）。
/// 收货裁决引擎侧在首片已做过（判定一次裁定整段），壳侧逐片直进槽位。
fn play_stream(shared: &'static PlayShared, sink: &OutSink, seg_rate: u32, seg_seq: i64,
               seg_text: &str, my_gen: &mut u64, rx: &std::sync::mpsc::Receiver<Clip>,
               app: &AppHandle) {
    let Some(item_rx) = take_stream_channel(seg_seq) else {
        log_voice("stream 无分片通道（异常）：段丢弃");
        return;
    };
    // 空闲醒来先消化陈年打断缺口（同 play_clip，2026-11-09 判案）
    let cur0 = shared.abort.load(std::sync::atomic::Ordering::SeqCst);
    if cur0 != *my_gen {
        *my_gen = cur0;
    }
    let mut rs = StreamResampler::new(seg_rate);
    let target = (seg_rate as usize * STREAM_PREBUF_MS as usize / 1000).max(1);
    let mut ended = false;
    let mut n_chunks = 0usize;
    let first_wait = std::time::Instant::now();
    let mut last_data = std::time::Instant::now();
    // 预缓冲：攒够再开槽（小段/断流超时就按已有内容走）
    while rs.buffered() < target && !ended {
        if shared.abort.load(std::sync::atomic::Ordering::SeqCst) != *my_gen {
            return;   // 打断落在预缓冲期：接收端随返回丢弃，迟到分片即弃
        }
        match item_rx.recv_timeout(Duration::from_millis(100)) {
            Ok(StreamItem::Data(pcm)) => {
                rs.push_pcm(&pcm);
                n_chunks += 1;
                last_data = std::time::Instant::now();
            }
            Ok(StreamItem::End(_)) => { ended = true; }   // 预缓冲期就收尾=极短段，直接进槽等播完
            Err(std::sync::mpsc::RecvTimeoutError::Timeout) => {
                if first_wait.elapsed() >= Duration::from_millis(STREAM_FIRST_WAIT_MS) {
                    break;
                }
            }
            Err(std::sync::mpsc::RecvTimeoutError::Disconnected) => break,   // 通道被拆（断线清理）
        }
    }
    if rs.buffered() == 0 {
        log_voice(&format!("stream 空段 seq={seg_seq}（零分片）跳过"));
        return;
    }
    let _ = app.emit("v-ev", json!({"type": "tts_audio", "playing": true}));
    // 换槽位 + 等收口后消费完。代际基线语义与 play_clip 同款（放槽前锁内比对）
    let (done_tx, done_rx) = std::sync::mpsc::channel::<()>();
    {
        let mut g = shared.slot.lock().unwrap();
        let cur = shared.abort.load(std::sync::atomic::Ordering::SeqCst);
        if cur != *my_gen {
            let mut dropped = 0;
            while rx.try_recv().is_ok() { dropped += 1; }
            log_voice(&format!("stream drop-stale（取段后发生过打断）清积压 {dropped} 段"));
            *my_gen = cur;
            let _ = app.emit("v-ev", json!({"type": "tts_audio", "playing": false}));
            return;
        }
        *g = Some(SegSlot { data: rs.take_frames(sink.rate, sink.ch, false), pos: 0,
                            done: Some(done_tx), seq: seg_seq, text: seg_text.to_string(),
                            open: !ended });
        *shared.last_seg.lock().unwrap() = (seg_seq, seg_text.to_string());
    }
    log_voice(&format!("play stream start gen={} seq={} {}", my_gen, seg_seq,
                       seg_text.chars().take(16).collect::<String>()));
    send_playback_state(true);
    let mut aborted = false;
    let mut waited = 0u64;
    loop {
        if shared.abort.load(std::sync::atomic::Ordering::SeqCst) != *my_gen {
            aborted = true;
            break;
        }
        if !ended {
            // 收片期：分片边到边补槽；END 翻 open（此后播到槽底=本段完）
            match item_rx.recv_timeout(Duration::from_millis(100)) {
                Ok(StreamItem::Data(pcm)) => {
                    rs.push_pcm(&pcm);
                    n_chunks += 1;
                    last_data = std::time::Instant::now();
                    let frames = rs.take_frames(sink.rate, sink.ch, false);
                    if let Ok(mut g) = shared.slot.lock() {
                        if let Some(seg) = g.as_mut() {
                            seg.data.extend_from_slice(&frames);
                        }
                    }
                }
                Ok(StreamItem::End(e)) => {
                    ended = true;
                    if let Ok(mut g) = shared.slot.lock() {
                        if let Some(seg) = g.as_mut() {
                            seg.open = false;
                        }
                    }
                    if !e {
                        log_voice(&format!("stream 合成中断半截 seq={seg_seq}：播到已到内容为止"));
                    }
                }
                Err(std::sync::mpsc::RecvTimeoutError::Timeout) => {
                    if last_data.elapsed() >= Duration::from_millis(STREAM_STALL_MS) {
                        log_voice(&format!("stream 断供 {}s：按收尾处理", STREAM_STALL_MS / 1000));
                        ended = true;
                        if let Ok(mut g) = shared.slot.lock() {
                            if let Some(seg) = g.as_mut() {
                                seg.open = false;
                            }
                        }
                    }
                }
                // 分片通道被拆（断线清理）：按半截收尾
                Err(std::sync::mpsc::RecvTimeoutError::Disconnected) => {
                    ended = true;
                    if let Ok(mut g) = shared.slot.lock() {
                        if let Some(seg) = g.as_mut() {
                            seg.open = false;
                        }
                    }
                }
            }
            continue;   // 未收尾前不看 done（open 槽不会发 done）
        }
        // 收尾期：等播到槽底（槽位完整消费，与 play_clip 同款等待）
        match done_rx.recv_timeout(Duration::from_millis(100)) {
            Ok(()) => break,
            Err(std::sync::mpsc::RecvTimeoutError::Timeout) => {
                waited += 100;
                if waited > STREAM_DONE_WAIT_MS {
                    eprintln!("playback: 流式段收尾超时，跳过");
                    log_voice("stream 超时强制收口");
                    *shared.slot.lock().unwrap() = None;
                    break;
                }
            }
            // 槽被 play_interrupt 清（done_tx 随 SegSlot drop）=被打断
            Err(std::sync::mpsc::RecvTimeoutError::Disconnected) => { aborted = true; break; }
        }
    }
    if aborted {
        // 打断：主队列积压照旧清（本回复后续段的 StreamStart 一并丢弃）；
        // 分片接收端随本函数返回丢弃，此后迟到的分片在下行侧 send 失败即弃。
        // 待播通道队列一并清空：被弃段的通道不再滞留（不然引擎重启后段号
        // 归零，陈年高段号会在队首毒化配对，后面每段都「通道错位」被丢）
        clear_stream_channels();
        let mut dropped = 0;
        while rx.try_recv().is_ok() { dropped += 1; }
        log_voice(&format!("stream aborted（播中被打断）清积压 {dropped} 段"));
        *my_gen = shared.abort.load(std::sync::atomic::Ordering::SeqCst);
        send_playback_state(false);
        let _ = app.emit("v-ev", json!({"type": "tts_audio", "playing": false}));
    } else {
        log_voice(&format!("stream done（流式段播完）chunks={n_chunks}"));
        // 播完即清（2026-12-25）：同 play_clip——last_seg 留旧段号会被空
        // 打断冒充成打断位置。
        *shared.last_seg.lock().unwrap() = (-1, String::new());
        send_playback_state(false);
    }
}

fn player_thread(rx: std::sync::mpsc::Receiver<Clip>, app: AppHandle) {
    let host = cpal::default_host();
    let shared = PLAY.get_or_init(|| PlayShared {
        slot: std::sync::Mutex::new(None),
        last_seg: std::sync::Mutex::new((-1, String::new())),
        abort: std::sync::atomic::AtomicU64::new(0),
    });
    // 代际基线：player 自我确认的"已消化打断数"。只在放槽成功/打断消化时
    // 追平当前值——判定语义=自我上次确认以来是否发生过打断（不是比当前值）
    let mut my_gen = shared.abort.load(std::sync::atomic::Ordering::SeqCst);
    // 嘴的生命周期（2026-12-07 zhp 定调）：**小满有话说才张嘴，说完闲一阵就闭上**
    // ——平时不占任何输出设备，蓝牙耳机还给人的手机；张嘴那一刻按系统选中的
    // 输出占用它（说的时候抢蓝牙是正常的），说完设备自动回给手机。耳朵不受影响
    // （照旧钉内置麦，不占蓝牙通话链）。
    // 11-05 的教训仍守：不按段重建流（旧流 drop 后短窗内同设备重建偶发失败=段
    // 静默跳过）——一次回复从头到尾同一路；换设备只在段间；闭嘴只在空闲 30s 后。
    const RELEASE_AFTER: Duration = Duration::from_secs(30);
    let mut sink: Option<OutSink> = None;
    let mut idle_since: Option<std::time::Instant> = None;   // 最近一段播完的时刻
    let mut checked = std::time::Instant::now();             // 上次看系统输出设备
    loop {
        let clip = match rx.recv_timeout(OUTPUT_DEVICE_POLL) {
            Ok(c) => Some(c),
            Err(std::sync::mpsc::RecvTimeoutError::Timeout) => None,
            Err(std::sync::mpsc::RecvTimeoutError::Disconnected) => return,
        };
        if let Some(clip) = clip {
            // 张嘴：没有在跑的播放流就按系统此刻选中的输出开一路；开失败丢这一段
            // （语音日志留痕），下一段再试
            if sink.is_none() {
                match pick_output(&host) {
                    Some(d) => match open_sink(d, shared, &host) {
                        Ok(s) => {
                            // 「sink-open」是换装验活的标记（strings 找不到中文）
                            log_voice(&format!("张嘴 sink-open：{}", s.name));
                            sink = Some(s);
                        }
                        Err(e) => {
                            eprintln!("playback: {e}");
                            log_voice(&format!("张嘴失败：{e}"));
                        }
                    },
                    None => eprintln!("playback: 无输出设备"),
                }
            } else if checked.elapsed() >= OUTPUT_DEVICE_POLL {
                // 说话期间段间看一眼系统输出，变了就跟着换
                checked = std::time::Instant::now();
                sink = Some(follow_output(&host, sink.take().unwrap(), shared));
            }
            idle_since = None;
            match clip {
                Clip::Whole { samples, rate, seq, text } => match &sink {
                    Some(s) => play_clip(shared, s, samples, rate, seq, &text,
                                         &mut my_gen, &rx, &app),
                    None => {
                        log_voice("play 丢段（张不起嘴：没有可用的输出设备）");
                        send_playback_state(false);
                    }
                },
                Clip::StreamStart { rate, seq, text } => match &sink {
                    Some(s) => play_stream(shared, s, rate, seq, &text, &mut my_gen, &rx, &app),
                    None => {
                        log_voice("stream 丢段（张不起嘴：没有可用的输出设备）");
                        // 分片通道一并拆：本段的按 seq 摘除，迟到的分片在下行侧 send 失败即弃
                        drop_stream_channel(seq);
                        send_playback_state(false);
                    }
                },
            }
        } else if sink.is_some() {
            // 空闲维护：跟设备 + 闲够了闭嘴（设备还给系统）。recv_timeout 超时
            // 本身就证明队列空了，此刻起算空闲
            if idle_since.is_none() {
                idle_since = Some(std::time::Instant::now());
            }
            if checked.elapsed() >= OUTPUT_DEVICE_POLL {
                checked = std::time::Instant::now();
                sink = Some(follow_output(&host, sink.take().unwrap(), shared));
            }
            if let Some(t) = idle_since {
                if t.elapsed() >= RELEASE_AFTER {
                    let s = sink.take().unwrap();
                    // 嘴闭了，消回声器跟着退：它学的是这张嘴的回声路径，留着只会在
                    // 没有参考的日子里挨饿（见 aec_render_thread）
                    aec_mouth_retire();
                    log_voice(&format!("闭嘴 sink-close：{} 闲了 {}s，设备还给系统",
                                       s.name, RELEASE_AFTER.as_secs()));
                }
            }
        }
    }
}


// ────────────────────────── 软件消回声（WebRTC AEC3）──────────────────────────
// 2026-11-10 zhp 立项：VPIO（VoiceProcessingIO）的系统级 VOIP ducking 会压低
// 本机 TTS 播放音量（实测"降低本地声音太明显"），且系统行为关不掉。根治方案：
// 采集切 cpal 裸采 + webrtc-audio-processing（AEC3）软件消回声，VPIO 降级为回退。
//
// 远端参考对齐（软件 AEC 通常最难啃、本壳条件最好的部分）：播放流由壳自持，
// cpal 播放回调里把即将进扬声器的样本同步喂 APM reverse 通道——同一份数据，
// 天然对齐，无需 loopback 采集。延迟残差靠 AEC3 内建 delay estimator 吸收
//（EchoCanceller::Full { stream_delay_ms: None }）。
//
// 线程模型（对齐仓库 MIC_MUTED/AtomicUsize 风格）：
//   播放回调 → downmix 设备率单声道 → AEC_RENDER_PENDING（Mutex<Vec>，有界）
//   aec_render_thread → 设备率→16k 分数重采样，攒够 160 喂一帧 analyze_render_frame
//   采集回调 → 原始单声道 → AEC_CAPTURE_PENDING（Mutex<Vec>，有界）
//   aec_capture_thread → 连续分数重采样 16k → process_capture_frame → i16 → WS
//
// 消回声器跟着嘴生灭（2026-12-12 回声案根因，见 aec_render_thread）：
//   有参考才有消回声器——这张嘴的第一帧参考到了才建，嘴一闭就退；
//   嘴闭着的期间麦克风原样上行（没有东西在响，也就没有回声可消）。

use webrtc_audio_processing::{Config, Processor};

/// AEC3 模式开关（AEC_PROC 的轻量位；播放回调只读此位，不在音频回调里锁 AEC_PROC）。
/// 采集链聆听期只建一次：开聆听时挂牌，用户停时拆——引擎重启引起的重连不碰它。
static AEC_ON: AtomicBool = AtomicBool::new(false);
/// 当前消回声器（Processor Send+Sync：capture/render 两线程 Arc 共享）。
/// **它跟着嘴走**：Some=有一张嘴正在交付参考；None=嘴闭着（或新嘴还没出声），
/// 麦克风帧原样上行。只在 render 线程里出生（第一帧参考到达时）、换嘴/闭嘴时退役。
static AEC_PROC: Mutex<Option<Arc<Processor>>> = Mutex::new(None);
/// APM 固定 16k/mono/10ms：两个线程按它切帧，不依赖此刻有没有消回声器
const AEC_FRAME: usize = 160;
/// 当前的嘴（一路播放流）的编号，0=没有嘴。张嘴挂牌、闭嘴/换嘴摘牌，见
/// aec_mouth_arrive / aec_mouth_retire。播放回调拿自己建流时领的编号对号入座：
/// 不是当前的嘴，参考一概不收。
static AEC_MOUTH_ID: AtomicU64 = AtomicU64::new(0);
/// 嘴编号发号器（只增，永不为 0）
static AEC_MOUTH_SEQ: AtomicU64 = AtomicU64::new(0);
/// 播放回调塞入的 render 参考样本（设备率单声道，待 render 线程重采样到 16k）
static AEC_RENDER_PENDING: Mutex<Vec<f32>> = Mutex::new(Vec::new());
/// 采集回调塞入的原始样本（设备采样率单声道，待 capture 线程重采样+消回声）
static AEC_CAPTURE_PENDING: Mutex<Vec<f32>> = Mutex::new(Vec::new());

/// render 参考队列上限：16k×1s。render 线程按实时消费，此上限只防时钟漂移/拆除残留
/// render 参考的源采样率=输出设备率（播放回调写入；render 线程按它重采样到
/// 16k。2026-11-10 回声判案：PENDING 原存设备率样本却被按 16k 直接喂=3 倍速
/// 时间轴失真，AEC3 delay estimator 全乱=回声残留主根因）。
static AEC_RENDER_RATE: AtomicUsize = AtomicUsize::new(0);
static AEC_RENDER_DROPPED: AtomicUsize = AtomicUsize::new(0);   // CAP 截断丢弃样本数（回调侧累加，render 统计行消费）
/// capture 原始队列上限：48k×0.5s。防消费线程死掉时无限堆积（正常稳态远小于此）
const AEC_CAPTURE_CAP: usize = 24000;

/// 音频实时回调专用锁：中毒不 panic（poison 恢复）——CoreAudio 回调崩溃=整段音频死
fn aec_lock<T>(m: &Mutex<T>) -> std::sync::MutexGuard<'_, T> {
    m.lock().unwrap_or_else(|e| e.into_inner())
}

/// 多声道交织样本 downmix 为单声道（平均法，同 WAV 解码端）
fn downmix_interleaved(data: &[f32], ch: usize) -> Vec<f32> {
    if ch <= 1 {
        return data.to_vec();
    }
    data.chunks(ch).map(|c| c.iter().sum::<f32>() / ch as f32).collect()
}

/// 当前消回声器（两个线程每帧取一次：取到的是这一帧用的那一个，中途换嘴不串）
fn aec_current() -> Option<Arc<Processor>> {
    aec_lock(&AEC_PROC).clone()
}

/// 新建消回声器：16k 单声道，只开 echo canceller（AEC3 Full，delay estimator 内建）
fn aec_new_processor() -> Result<Arc<Processor>, String> {
    let proc = Processor::new(16000).map_err(|e| format!("APM 初始化: {e}"))?;
    let ec = webrtc_audio_processing::config::EchoCanceller::default();
    // 处理链证据（细项④）：记的是实际传进去的参数，不是文档值——配置真改了证据跟着变
    let ec_desc = format!("{ec:?}");
    proc.set_config(Config {
        echo_canceller: Some(ec),
        ..Default::default()
    });
    aec_dump_event("proc_config", &format!("rate=16000 frame={AEC_FRAME} ec={ec_desc}"));
    Ok(Arc::new(proc))
}

/// 消回声器出生时先预喂多少帧静音（0.3s）。AEC3 刚出生的头几帧是它的初始化期，
/// 一出生就撞上说话学得慢——真实中文语音实测：头 0.8 秒只消 27~35 dB；先过
/// 0.3 秒静音再说话，头 0.8 秒消 57~68 dB（不足 0.2 秒效果减半）。这些帧是
/// 出生那一刻一次性瞬间喂完的：不占真实时间，不给播报加延迟。
const AEC_WARMUP_FRAMES: usize = 30;

/// 消回声器出生：新建 → 预喂静音 → 挂上岗。返回这一帧该用的那一个。
fn aec_birth(mouth: u64) -> Result<Arc<Processor>, String> {
    let born = aec_new_processor()?;
    let zeros = [0.0f32; AEC_FRAME];
    for _ in 0..AEC_WARMUP_FRAMES {
        let mut r = zeros;
        let mut c = zeros;
        if born.analyze_render_frame([&mut r]).is_err()
            || born.process_capture_frame([&mut c]).is_err()
        {
            return Err("预喂静音失败".into());
        }
    }
    *aec_lock(&AEC_PROC) = Some(born.clone());
    log_voice(&format!("aec 消回声器出生 mouth={mouth}：这张嘴的第一帧参考到了（已预喂 {AEC_WARMUP_FRAMES} 帧静音）"));
    aec_dump_event("proc_birth", &format!("mouth={mouth} warmup_frames={AEC_WARMUP_FRAMES}"));
    Ok(born)
}

/// 换嘴的第一步，也是闭嘴：旧消回声器退役、嘴编号收回、参考队列清空。
/// 清队列不是讲究：上一张嘴卡在队列里的尾巴若被喂进下一张嘴的消回声器，新参考
/// 的帧序会整体错开一帧，实测已收敛的 AEC3 遇上这种错位要塌一秒多。
fn aec_mouth_retire() {
    AEC_MOUTH_ID.store(0, Ordering::SeqCst);
    *aec_lock(&AEC_PROC) = None;
    aec_lock(&AEC_RENDER_PENDING).clear();
    aec_dump_event("proc_retire", "");   // 换嘴/闭嘴=旧消回声器退役（细项④：重建即 retire+birth）
}

/// 一路播放流跑起来之后，挂成当前的嘴。建不成/起不来的流不挂牌（旧的照旧）
fn aec_mouth_arrive(mouth: u64) {
    AEC_MOUTH_ID.store(mouth, Ordering::SeqCst);
    aec_dump_event("mouth_arrive", &format!("mouth={mouth}"));
}

/// 播放回调把这一拍即将进扬声器的样本登记成参考。只认当前的嘴：旧嘴的在飞
/// 回调、还没挂牌的新嘴，一概不收——参考队列里只会有「当前这张嘴」的东西。
/// 实时回调铁律：只 try_lock，拿不到就丢这一拍（2026-12-04 泄漏定案）。
fn aec_ref_push(mouth: u64, rate: u32, mono: &[f32]) {
    if AEC_MOUTH_ID.load(Ordering::SeqCst) != mouth {
        return;
    }
    AEC_RENDER_RATE.store(rate as usize, Ordering::Relaxed);
    let Ok(mut pend) = AEC_RENDER_PENDING.try_lock() else {
        AEC_CB_DROP.fetch_add(1, Ordering::Relaxed);
        return;
    };
    pend.extend_from_slice(mono);
    // 容量=1 秒的**设备率**样本（2026-11-10 研判实锤：AEC_RENDER_CAP=16000
    // 是按 16k 假设定的，队列存设备率样本=实际只有 333ms，启动毛刺即丢
    // 参考=延迟对齐断裂反复重新收敛）
    let cap = rate as usize;
    if pend.len() > cap {
        let drop = pend.len() - cap;
        pend.drain(..drop);
        AEC_RENDER_DROPPED.fetch_add(drop, Ordering::Relaxed);
    }
}

// ══ AEC 三路诊断落盘（DIGITAL_LIFE_AEC_DUMP_DIR，默认关闭；2026-12-27 zhp 立项）══
// 判「播报时浩普插话转写出错/丢字」是回声消除把他自己也消掉了、还是云端定稿层的
// 问题——需要**同一时刻**三路音频对比。Python 侧 web_voice.py 只有 AEC 之后的一路
// PCM，消回声前的原始混音只存在于本壳，所以开关落在这里：
//   {前缀}_pre.wav  消回声前的原始近端混音（capture 线程 process_capture_frame 之前）
//   {前缀}_post.wav 消回声后真正上行给 ASR 的那一帧（同一帧之后）——与上行完全同款
//   {前缀}_ref.wav  render 线程喂 analyze_render_frame 的 16k 远端参考（本机播报的声音）
// 三路都 16k/单声道/int16、逐帧 160 样本=10ms；pre/post 是同一循环的前后两拍，天然对齐。
// 侧车（2026-12-27 细项：离线复现基线要复算对齐、要参数证据）：
//   {前缀}_{路}_meta.csv 每帧一行：帧序/累计样本/单调时钟毫秒/距上一帧间隔(>50ms 标缺帧)/峰值
//                        ——ref 与 pre/post 的对齐可复算；闭嘴期、聆听重开、真丢帧在 gap_flag 现形
//   {前缀}_events.csv    生命周期一行一事：线程起停/消回声器建与退与真参数/截断/对齐点
//   wav 头每秒回填一次真尺寸：进程硬杀/直接退出也最多陈旧 1 秒，Python wave 随时可读
//   （细项①的根：此前头只在收口/截断回填，没走到那两步头长就是 0=wave 读成空文件）
// 播放侧证据：播放链路没有任何增益旋钮（全文件 grep 实锤），实际播放音量=ref 帧峰值
//（meta 的 peak 列；analyze 只读不改，ref 就是实际进扬声器的 16k 内容）。
// 铁律：只加开关不改行为——env 未设/空=完全关闭（每帧只多一次 OnceLock 读）；能量门、
// 打断门、AEC 参数一个不碰；落盘只在 aec_capture_thread / aec_render_thread 两个专用
// 线程里做，绝不进 cpal 实时回调；单路写满 5 分钟截断并留痕。

use std::io::{Seek, Write};

/// 单路落盘上限：5 分钟 × 100 帧/秒 × 160 样本/帧
const AEC_DUMP_CAP_SAMPLES: usize = 5 * 60 * 100 * 160;
/// 头回填节拍：每 1 秒（16000 样本）把 WAV 头补成当时的真尺寸——收口/截断之外的第二道保险
const AEC_DUMP_HEADER_TOUCH_SAMPLES: usize = 16000;
/// meta 侧车的缺帧旗：距上一帧超过 50ms（>5 个 10ms 帧窗）=断档（闭嘴期/聆听重开/真丢帧）
const AEC_DUMP_GAP_FLAG_MS: u64 = 50;

/// 标准 44 字节 PCM WAV 头（16k/mono/16bit；samples=数据段样本数，0=开文件时的占位）
fn wav_header_bytes(samples: usize) -> [u8; 44] {
    let data_len = (samples * 2) as u32;
    let mut h = [0u8; 44];
    h[0..4].copy_from_slice(b"RIFF");
    h[4..8].copy_from_slice(&(36 + data_len).to_le_bytes());
    h[8..12].copy_from_slice(b"WAVE");
    h[12..16].copy_from_slice(b"fmt ");
    h[16..20].copy_from_slice(&16u32.to_le_bytes());            // fmt 块长
    h[20..22].copy_from_slice(&1u16.to_le_bytes());             // PCM
    h[22..24].copy_from_slice(&1u16.to_le_bytes());             // 单声道
    h[24..28].copy_from_slice(&16000u32.to_le_bytes());         // 采样率
    h[28..32].copy_from_slice(&16000u32.saturating_mul(2).to_le_bytes()); // 字节率
    h[32..34].copy_from_slice(&2u16.to_le_bytes());             // 块对齐
    h[34..36].copy_from_slice(&16u16.to_le_bytes());            // 位深
    h[36..40].copy_from_slice(b"data");
    h[40..44].copy_from_slice(&data_len.to_le_bytes());
    h
}

fn aec_dump_now_hms() -> String {
    chrono::Local::now().format("%H:%M:%S%.3f").to_string()
}

/// 一路 WAV 的增量写手：开文件时写 44 字节占位头，逐帧追加；收口/截断时回填真尺寸。
/// 回填后游标拨回数据尾——聆听重开再写自然接在原文件后面（同一启动同一前缀）。
struct AecWavDump {
    file: std::fs::File,
    path: std::path::PathBuf,
    /// 已写样本数（跨开闭累计；头里 data 尺寸=2×samples）
    samples: usize,
}

impl AecWavDump {
    fn open(path: &std::path::Path) -> Result<Self, String> {
        let mut file =
            std::fs::File::create(path).map_err(|e| format!("{}: {e}", path.display()))?;
        file.write_all(&wav_header_bytes(0))
            .map_err(|e| format!("{}: {e}", path.display()))?;
        Ok(Self { file, path: path.to_path_buf(), samples: 0 })
    }

    /// 追加一帧 i16（小端）
    fn write_i16(&mut self, data: &[i16]) -> Result<(), String> {
        let mut bytes = Vec::with_capacity(data.len() * 2);
        for v in data {
            bytes.extend_from_slice(&v.to_le_bytes());
        }
        self.file
            .write_all(&bytes)
            .map_err(|e| format!("{}: {e}", self.path.display()))?;
        self.samples += data.len();
        Ok(())
    }

    /// 回填头里的真尺寸（截断/收尾/每秒保险各调一次，幂等），游标拨回数据尾供续写。
    fn finalize(&mut self) -> Result<(), String> {
        let end = (44 + self.samples * 2) as u64;
        self.file
            .seek(std::io::SeekFrom::Start(0))
            .map_err(|e| format!("{}: {e}", self.path.display()))?;
        self.file
            .write_all(&wav_header_bytes(self.samples))
            .map_err(|e| format!("{}: {e}", self.path.display()))?;
        self.file
            .seek(std::io::SeekFrom::Start(end))
            .map_err(|e| format!("{}: {e}", self.path.display()))?;
        Ok(())
    }
}

/// 一条诊断路的账：懒开文件、首帧留痕、写满截断、写失败关闸。
struct AecLane {
    dump: Option<AecWavDump>,
    /// meta 侧车（CSV 每帧一行；写失败只丢 meta 不连坐 wav）
    meta: Option<std::fs::File>,
    /// 帧序号（文件内连续累计，跨聆听重开不归零——对齐复算要看全程）
    frame_idx: usize,
    /// 上一帧的单调毫秒（gap 复算用；None=首帧）
    last_mono_ms: Option<u64>,
    /// 截断或写失败：本轮启动不再写（也不开新文件——同一次启动同一个前缀）
    closed: bool,
    name: &'static str, // "pre" / "post" / "ref"
}

/// 本帧写没写进去（capture 线程拿它当 post 这一拍的闸）
#[derive(Debug, PartialEq, Eq)]
enum LaneWrite {
    /// 写进去了
    Ok,
    /// 本帧触发 5 分钟上限：lane 已截断收口（头已回填）
    Capped,
    /// lane 早已关闭（此前截断/写失败），本帧没动
    Blocked,
}

impl AecLane {
    fn new(name: &'static str) -> Self {
        Self { dump: None, meta: None, frame_idx: 0, last_mono_ms: None, closed: false, name }
    }

    /// 已写到第几秒（每帧 10ms=160 样本）
    fn seconds(&self) -> f64 {
        self.dump.as_ref().map(|d| d.samples as f64 / 16000.0).unwrap_or(0.0)
    }

    /// 有没有已开着的 wav（close 包装口用来决定要不要留事件行）
    fn active(&self) -> bool {
        self.dump.is_some()
    }

    /// 写一帧（f32 → i16 截幅转换，与上行 out16 同款）。首帧开 wav+meta 并留痕。
    /// `mono_ms` = 本启动起算的单调毫秒（记进 meta，ref 与 pre/post 的对齐靠它复算）。
    fn write_frame(
        &mut self,
        dir: &std::path::Path,
        prefix: &str,
        frame: &[f32],
        mono_ms: u64,
    ) -> LaneWrite {
        if self.closed {
            return LaneWrite::Blocked;
        }
        if self.dump.is_none() {
            let path = dir.join(format!("{prefix}_{}.wav", self.name));
            match AecWavDump::open(&path) {
                Ok(d) => {
                    log_voice(&format!(
                        "aec dump [{}] 首帧落盘 {} → {}",
                        self.name,
                        aec_dump_now_hms(),
                        path.display()
                    ));
                    self.dump = Some(d);
                }
                Err(e) => {
                    log_voice(&format!("aec dump [{}] 文件建不出来：{e}，本路停写", self.name));
                    self.closed = true;
                    return LaneWrite::Blocked;
                }
            }
            // meta 侧车同拍开（建不出来只丢 meta，wav 照写）
            let meta_path = dir.join(format!("{prefix}_{}_meta.csv", self.name));
            match std::fs::OpenOptions::new().create(true).append(true).open(&meta_path) {
                Ok(mut f) => {
                    let _ = writeln!(f, "frame_idx,cum_samples,mono_ms,gap_ms,gap_flag,peak");
                    self.meta = Some(f);
                }
                Err(e) => {
                    log_voice(&format!("aec dump [{}] meta 建不出来：{e}（wav 照写）", self.name));
                }
            }
        }
        let samples = self.dump.as_ref().unwrap().samples;
        if samples + frame.len() > AEC_DUMP_CAP_SAMPLES {
            self.seal("写满 5 分钟上限，截断");
            return LaneWrite::Capped;
        }
        let i16s: Vec<i16> =
            frame.iter().map(|v| (v.clamp(-1.0, 1.0) * 32767.0) as i16).collect();
        if let Err(e) = self.dump.as_mut().unwrap().write_i16(&i16s) {
            self.seal(&format!("写失败：{e}"));
            return LaneWrite::Blocked;
        }
        // meta 一帧一行：帧序/累计样本/单调毫秒/距上一帧间隔(缺帧可见)/峰值（0~1）
        self.frame_idx += 1;
        let gap = self.last_mono_ms.map(|m| mono_ms.saturating_sub(m)).unwrap_or(0);
        let gap_flag = u8::from(self.last_mono_ms.is_some() && gap > AEC_DUMP_GAP_FLAG_MS);
        self.last_mono_ms = Some(mono_ms);
        let peak = frame.iter().fold(0.0f32, |m, v| m.max(v.abs()));
        if let Some(f) = self.meta.as_mut() {
            let samples = self.dump.as_ref().unwrap().samples;
            if writeln!(f, "{},{},{},{},{},{:.3}", self.frame_idx, samples, mono_ms, gap, gap_flag, peak)
                .is_err()
            {
                self.meta = None;
                log_voice(&format!(
                    "aec dump [{}] meta 写失败，本路 meta 停记（wav 照写）",
                    self.name
                ));
            }
        }
        // 头每秒回填一次：哪怕进程被硬杀/直接退出，头也最多陈旧 1 秒——Python wave 随时可读
        if self.dump.as_ref().unwrap().samples % AEC_DUMP_HEADER_TOUCH_SAMPLES == 0 {
            let _ = self.dump.as_mut().unwrap().finalize();
        }
        LaneWrite::Ok
    }

    /// 停写并关闸：回填头为当前尺寸、留「最后落盘时刻」。截断/写失败/对齐联停都走这条。
    fn seal(&mut self, why: &str) {
        let sec = self.seconds();
        if let Some(d) = self.dump.as_mut() {
            if let Err(e) = d.finalize() {
                log_voice(&format!("aec dump [{}] 截断回填头失败：{e}", self.name));
            }
            log_voice(&format!(
                "aec dump [{}] 停写（{why}）：已写 {sec:.1}s，最后落盘 {}",
                self.name,
                aec_dump_now_hms(),
            ));
        }
        self.closed = true;
    }

    /// 线程收尾（聆听结束）：只回填头、不关闸——重开聆听续写同一个文件。
    /// 这条日志就是该路「最后一帧落盘时刻」的留痕。
    fn close(&mut self, why: &str) {
        let sec = self.seconds();
        if let Some(d) = self.dump.as_mut() {
            match d.finalize() {
                Ok(()) => log_voice(&format!(
                    "aec dump [{}] 收口（{why}）：已写 {sec:.1}s，最后落盘 {}；重开聆听续写同文件",
                    self.name,
                    aec_dump_now_hms(),
                )),
                Err(e) => log_voice(&format!("aec dump [{}] 收口回填头失败：{e}", self.name)),
            }
        }
    }
}

/// 三路账本（懒建：第一帧/第一条事件要写时才读 env/建目录/定前缀；同一次启动同一前缀）
struct AecDumpLanes {
    dir: std::path::PathBuf,
    prefix: String,
    /// 本启动的单调钟起点：所有 mono_ms 都从这儿起算（同一启动内可比）
    t0: std::time::Instant,
    pre: Mutex<AecLane>,
    post: Mutex<AecLane>,
    far: Mutex<AecLane>, // ref.wav：远端参考（本机播报的声音）
    /// 事件侧车（{前缀}_events.csv）的懒开写手
    events: Mutex<Option<std::fs::File>>,
}

impl AecDumpLanes {
    /// 本启动起第几毫秒（单调钟，不受系统对时影响）
    fn mono_ms(&self) -> u64 {
        self.t0.elapsed().as_millis() as u64
    }

    /// 事件侧车追加一行（懒开文件）。侧车建不出来只丢事件行，wav 不受影响。
    fn event(&self, event: &str, detail: &str) {
        let mut ev = aec_lock(&self.events);
        if ev.is_none() {
            let path = self.dir.join(format!("{}_events.csv", self.prefix));
            match std::fs::OpenOptions::new().create(true).append(true).open(&path) {
                Ok(mut f) => {
                    let _ = writeln!(f, "mono_ms,event,detail");
                    *ev = Some(f);
                }
                Err(e) => {
                    log_voice(&format!("aec dump 事件侧车建不出来：{e}（wav 不受影响）"));
                    return;
                }
            }
        }
        if let Some(f) = ev.as_mut() {
            let _ = writeln!(f, "{},{},{}", self.mono_ms(), event, detail);
        }
    }
}

static AEC_DUMP: std::sync::OnceLock<Option<AecDumpLanes>> = std::sync::OnceLock::new();

/// 开关读取口：DIGITAL_LIFE_AEC_DUMP_DIR 未设/空 → None（与不开完全一致）。
/// 设了 → 目录建好、前缀定死。整个启动期只判这一次。
fn aec_dump() -> Option<&'static AecDumpLanes> {
    AEC_DUMP
        .get_or_init(|| {
            let raw = std::env::var("DIGITAL_LIFE_AEC_DUMP_DIR").unwrap_or_default();
            let dir = raw.trim();
            if dir.is_empty() {
                return None;
            }
            let dir = std::path::PathBuf::from(dir);
            if let Err(e) = std::fs::create_dir_all(&dir) {
                log_voice(&format!(
                    "aec dump 目录建不出来（{}）：{e}，诊断落盘停用",
                    dir.display()
                ));
                return None;
            }
            let prefix = chrono::Local::now().format("%Y%m%d-%H%M%S").to_string();
            log_voice(&format!(
                "aec dump 开启：dir={} 前缀={prefix}（pre/post/ref 三路 16k mono int16 + meta/events 侧车，单路上限 5 分钟）",
                dir.display()
            ));
            let lanes = AecDumpLanes {
                dir,
                prefix,
                t0: std::time::Instant::now(),
                pre: Mutex::new(AecLane::new("pre")),
                post: Mutex::new(AecLane::new("post")),
                far: Mutex::new(AecLane::new("ref")),
                events: Mutex::new(None),
            };
            lanes.event("dump_on", &format!("dir={}", lanes.dir.display()));
            Some(lanes)
        })
        .as_ref()
}

/// 事件侧车的全局口（手里没有 lanes 的地方用：建消回声器/线程起停）。开关关=空操作。
fn aec_dump_event(event: &str, detail: &str) {
    if let Some(l) = aec_dump() {
        l.event(event, detail);
    }
}

/// 采集线程每帧**前拍**：process_capture_frame 之前，帧还是消回声前的原始近端混音。
/// 返回值是 post 这一拍的闸——pre 被闸住/截断=两路同停，两个文件保持逐帧对齐。
fn aec_dump_capture_pre(frame: &[f32]) -> LaneWrite {
    let Some(l) = aec_dump() else { return LaneWrite::Blocked };
    let ms = l.mono_ms();
    let r = aec_lock(&l.pre).write_frame(&l.dir, &l.prefix, frame, ms);
    if r == LaneWrite::Capped {
        let sec = aec_lock(&l.pre).seconds();
        l.event("lane_seal", &format!("lane=pre why=cap sec={sec:.1}"));
    }
    r
}

/// 采集线程每帧**后拍**：process_capture_frame 之后，这一帧就是将要上行给 ASR 的音频本体。
fn aec_dump_capture_post(frame: &[f32], pre: LaneWrite) {
    let Some(l) = aec_dump() else { return };
    match pre {
        LaneWrite::Ok => {
            let ms = l.mono_ms();
            if !matches!(
                aec_lock(&l.post).write_frame(&l.dir, &l.prefix, frame, ms),
                LaneWrite::Ok
            ) {
                // post 出问题（写失败；上限必与 pre 同帧触顶，不会独立触发）：
                // pre 同步停，两个文件从此不再错开
                aec_lock(&l.pre).seal("post 停写，pre 同步停保对齐");
                let sec = aec_lock(&l.pre).seconds();
                l.event("lane_seal", &format!("lane=pre+post why=post_fail sec={sec:.1}"));
            }
        }
        LaneWrite::Capped => {
            // pre 恰在此帧触顶：post 停在同一帧并回填头——两边尺寸一字不差
            aec_lock(&l.post).seal("随 pre 同帧截断");
            let sec = aec_lock(&l.post).seconds();
            l.event("lane_seal", &format!("lane=post why=cap sec={sec:.1}"));
        }
        LaneWrite::Blocked => {}
    }
}

/// 渲染线程每帧：喂 analyze_render_frame 之前——这一帧就是远端参考本体（本机播报）。
fn aec_dump_render_frame(frame: &[f32]) {
    let Some(l) = aec_dump() else { return };
    let ms = l.mono_ms();
    let r = aec_lock(&l.far).write_frame(&l.dir, &l.prefix, frame, ms);
    if r == LaneWrite::Capped {
        let sec = aec_lock(&l.far).seconds();
        l.event("lane_seal", &format!("lane=ref why=cap sec={sec:.1}"));
    }
}

/// 聆听收尾（capture 线程退出点）：pre/post 回填头、留「最后落盘时刻」。
fn aec_dump_capture_close() {
    let Some(l) = aec_dump() else { return };
    for (lane, name) in [(&l.pre, "pre"), (&l.post, "post")] {
        let mut g = aec_lock(lane);
        if g.active() {
            g.close("capture 线程退出");
            let sec = g.seconds();
            l.event("lane_close", &format!("lane={name} sec={sec:.1}"));
        }
    }
}

/// 聆听收尾（render 线程退出点）：ref 回填头、留「最后落盘时刻」。
fn aec_dump_render_close() {
    let Some(l) = aec_dump() else { return };
    let mut g = aec_lock(&l.far);
    if g.active() {
        g.close("render 线程退出");
        let sec = g.seconds();
        l.event("lane_close", &format!("lane=ref sec={sec:.1}"));
    }
}

/// 对齐线索（判案用）：打断时刻 × 三路各写到第几秒。barge_in / stop_tts 各一行
///（shell 日志与 events 侧车各留一份，离线工具只读 dump 目录也能拿到）。
fn aec_dump_log_align(event: &str) {
    let Some(l) = aec_dump() else { return };
    let (pre, post, far) = (aec_lock(&l.pre), aec_lock(&l.post), aec_lock(&l.far));
    log_voice(&format!(
        "aec dump 对齐点 {event} @{}：pre={:.1}s{} post={:.1}s{} ref={:.1}s{}",
        aec_dump_now_hms(),
        pre.seconds(),
        if pre.closed { "(已停)" } else { "" },
        post.seconds(),
        if post.closed { "(已停)" } else { "" },
        far.seconds(),
        if far.closed { "(已停)" } else { "" },
    ));
    l.event(
        "align",
        &format!(
            "{event} pre={:.1} post={:.1} ref={:.1}",
            pre.seconds(),
            post.seconds(),
            far.seconds()
        ),
    );
}

/// render 喂入线程：把 AEC_RENDER_PENDING 里的样本按 10ms 帧喂 APM reverse，
/// 并且是消回声器的**接生员**——这张嘴的第一帧参考到了，才建消回声器
///（嘴一闭由 aec_mouth_retire 退掉，见 open_sink / player_thread）。
///
/// 为什么跟着嘴生灭（2026-12-12 回声案根因）：AEC3 每处理一帧采集都要从参考
/// 缓冲取一帧远端，取不到=欠载，库自己把延迟估计减 1 直到 0 并复位延迟控制器
///（render_delay_buffer.cc PrepareCaptureProcessing 的 RenderUnderrun 分支）。
/// 12-07 起播放流只在说话时存在，而消回声器是开聆听时建、整段聆听共用——嘴
/// 闭着的整段时间它都在挨饿：线上九成时间 delay_ms=0，张嘴后从零重新对齐。
/// 真实中文语音实测（同版 AEC3、直达+两次反射的回声路径）：挨饿后再开口，
/// 会话首句逐 0.4 秒只消 35/28/24/18 dB，闭嘴一阵再开口头 0.4 秒只消 3 dB；
/// 新嘴新建+预喂静音：首句 68/61 dB，重新张嘴 65/66/60/59 dB。
///
/// 为什么不是「闭嘴期补零保住它」：补零保得住收敛态，但每次张嘴都是重开输出
/// 流，流相对采集的相位是随机的——回声路径在 AEC3 眼里偏 4 毫秒，保住的收敛
/// 态头 1.6 秒只消 9~18 dB，比挨饿后再学还糟。学到的回声路径只属于当时那张嘴：
/// 嘴一闭就退，新嘴重新学。
///
/// 退出条件：AEC_ON=false（用户停聆听，由 mic_thread_aec 拆牌）。
fn aec_render_thread(out_rate: u32) {
    set_audio_thread_qos();   // 不受 App Nap 节流（回声残留根修 2026-11-11）
    log_voice(&format!("aec render 线程已启动 out_rate={out_rate}"));
    aec_dump_event("render_start", &format!("out_rate={out_rate}"));   // 细项③：播放侧线程起停入侧车
    // 排水式喂入（2026-11-10 回声判案修复）：消费节奏跟随**设备时钟**——
    // 播放回调恒定入队（静音段照喂），本线程 drain 全部可用
    // 样本→设备率→16k 分数重采样（游标跨 chunk 连续，与 capture 同款）→
    // 攒够 160 才喂。绝不补零、绝不按墙钟匀速——原墙钟版两宗罪：
    // ①PENDING 是设备率样本却按 16k 直喂=3 倍速时间轴失真（主根因）；
    // ②墙钟 sleep 与设备时钟漂移=参考轴抖动，delay estimator 追不上。
    let frame_len = AEC_FRAME; // 160 @ 16k
    let mut pos = 0.0f64; // 连续分数重采样游标
    let mut err_streak = 0usize;
    let mut fed: u64 = 0;
    let mut last_stat = std::time::Instant::now();
    let mut stat_fed: u64 = 0;
    let mut stat_backlog_peak: usize = 0;
    loop {
        if !AEC_ON.load(Ordering::SeqCst) {
            // 日志断点（zhp 排查法）：线程死点必须自己开口
            log_voice("aec render 线程退出：AEC_ON=false");
            aec_dump_render_close();   // 诊断落盘：ref 回填头+最后落盘时刻（开关关=空操作）
            aec_dump_event("render_stop", "");
            return;
        }
        std::thread::sleep(Duration::from_millis(5));
        // 观测：无条件 5s 一条速率对表（嘴开着 fed≈500 帧/5s；嘴闭着 fed=0 属
        // 正常；两个线程的 fed 长期都是 0=采集没走，一眼可见——上一版统计只挂在
        // 队空分支=持续有数据时永不打印，判案盲区）
        if last_stat.elapsed() >= Duration::from_secs(5) {
            let cb_drop = AEC_RENDER_DROPPED.swap(0, Ordering::Relaxed);
            log_voice(&format!(
                "aec render 5s: fed={stat_fed} backlog_peak={stat_backlog_peak} cb_drop={cb_drop}"
            ));
            fed += stat_fed;
            stat_fed = 0;
            stat_backlog_peak = 0;
            last_stat = std::time::Instant::now();
        }
        // 播放率活跟踪（2026-11-10 越界死修复附带）：spawn 时播放流多未启动
        //（兜底 48000），设备真实率可能不同（如 44100）——每轮重读，变化即换档
        let out_rate_now = AEC_RENDER_RATE.load(Ordering::Relaxed) as u32;
        let out_rate_now = if out_rate_now == 0 { out_rate } else { out_rate_now };
        let step = out_rate_now as f64 / 16000.0;
        // 现在是哪张嘴（0=没有嘴）：参考队列里的东西只属于当前这一张
        let mouth = AEC_MOUTH_ID.load(Ordering::SeqCst);
        // 整帧库存门槛（2026-11-10 越界死根因修复）：160 个插值点各需 i0+1 相邻
        // 样本=需 pos+480 左右——原门槛只查 +3，启动瞬队列 32 样本即越界 panic
        // （len=32 index=33），render 线程出生 13ms 必死=回声根治失败的真根因。
        // 与 capture 线程守卫同构。音频线程永不 panic：逐点再设边界带（断点保位）。
        // try_lock（与 capture 线程同款，2026-12-04 泄漏定案）：拿不到立即
        // 回循环顶，线程必能到达顶部的退出检查
        let mut pend = match AEC_RENDER_PENDING.try_lock() {
            Ok(g) => g,
            Err(std::sync::TryLockError::Poisoned(e)) => e.into_inner(),
            Err(std::sync::TryLockError::WouldBlock) => {
                std::thread::sleep(Duration::from_millis(5));
                continue;
            }
        };
        if mouth == 0 {
            // 没有嘴还留着东西=旧嘴的尾巴、在飞的回调：丢掉，不给下一张嘴留残帧
            pend.clear();
            pos = 0.0;
            drop(pend);
            continue;
        }
        let avail = pend.len();
        if avail > stat_backlog_peak {
            stat_backlog_peak = avail;
        }
        let need = (pos as usize) + (frame_len as f64 * step).ceil() as usize + 3;
        if avail < need {
            drop(pend);
            continue;
        }
        let mut frame = vec![0.0f32; frame_len];
        for s in frame.iter_mut() {
            let i0 = pos as usize;
            if i0 + 1 >= pend.len() {
                break; // 边界带：库存意外耗尽时保位停驻（正确门槛下不应触达）
            }
            let frac = (pos - i0 as f64) as f32;
            *s = pend[i0] * (1.0 - frac) + pend[i0 + 1] * frac;
            pos += step;
        }
        let consumed = pos as usize;
        pend.drain(..consumed);
        pos -= consumed as f64;
        drop(pend);
        if AEC_MOUTH_ID.load(Ordering::SeqCst) != mouth {
            continue; // 取帧的工夫嘴换了：这一帧是旧嘴的，丢
        }
        // 消回声器：现役的直接用；没有就出生（见 aec_birth）。建不出来丢这一帧、下轮再试
        let proc = match aec_current() {
            Some(p) => p,
            None => match aec_birth(mouth) {
                Ok(p) => {
                    err_streak = 0;
                    p
                }
                Err(e) => {
                    err_streak += 1;
                    if err_streak == 1 || err_streak % 200 == 0 {
                        log_voice(&format!("aec 消回声器建不出来（连续 {err_streak}）: {e}"));
                        aec_dump_event("proc_birth_fail", &format!("streak={err_streak} err={e}"));
                    }
                    continue;
                }
            },
        };
        // 诊断落盘（DIGITAL_LIFE_AEC_DUMP_DIR）：这一帧就是远端参考本体
        aec_dump_render_frame(&frame);
        // analyze（非 process）：参考只读不改——扬声器实际播出保持原样
        match proc.analyze_render_frame([&mut frame]) {
            Ok(()) => {
                err_streak = 0;
                stat_fed += 1;
            }
            Err(e) => {
                err_streak += 1;
                if err_streak == 1 || err_streak % 200 == 0 {
                    log_voice(&format!("aec render 喂入异常（连续 {err_streak}）: {e}"));
                }
            }
        }
    }
}

/// AEC3 采集线程：原始样本 → 连续分数重采样 16k → 160 样本/帧 process_capture_frame
/// （原地消回声）→ i16 40ms 帧交给 `sink`（生产环境=当前连接，见 uplink_send）。
/// 重采样游标跨 chunk 连续（无按 chunk 重采样的边界噪声，对 AEC 对齐友好）。
/// 静音闸（MIC_MUTED）在发送口生效：帧照常过 APM（保持消回声器状态连续），
/// 只是不上行——可观测行为与"源头丢帧"一致（ASR 收不到音频即不转写）。
/// 没连接同理：帧照常过 APM，sink 返回 false 即丢，线程不退——连接回来音频无缝接上。
/// 消回声器跟着嘴走：此刻有就消，没有（嘴闭着）原样透传——没有东西在响，也就
/// 没有回声可消（见 aec_render_thread）。
fn aec_capture_thread<S>(in_rate: u32, mut sink: S)
where
    S: FnMut(OutMsg) -> bool,
{
    set_audio_thread_qos();   // 不受 App Nap 节流（回声残留根修 2026-11-11）
    log_voice(&format!("aec capture 线程已启动 in_rate={in_rate}"));
    aec_dump_event("capture_start", &format!("in_rate={in_rate}"));
    let frame_len = AEC_FRAME; // 160
    let step = in_rate as f64 / 16000.0;
    let mut pos = 0.0f64; // 连续分数重采样游标
    let mut out16: Vec<i16> = Vec::new();
    let mut err_streak = 0usize;
    let mut cap_fed: u64 = 0;
    let mut last_cap_stat = std::time::Instant::now();
    loop {
        if !RUNNING.load(Ordering::SeqCst) || !AEC_ON.load(Ordering::SeqCst) {
            log_voice("aec capture 线程退出：聆听结束");
            // 诊断落盘：pre/post 回填头+最后落盘时刻（开关关=空操作）
            aec_dump_capture_close();
            aec_dump_event("capture_stop", "");
            return; // 用户停了聆听（与 cpal 裸采路径同口径），拆牌归 mic_thread_aec
        }
        // 攒够一帧输入（160 个插值点各需 i0+1 相邻样本；余量保守即可）
        let mut frame = {
            // try_lock：拿不到立即让出回循环顶，每 2ms 必到一次顶部的退出检查
            // （2026-12-04 泄漏定案：旧版阻塞锁=线程被实时回调围困时永远到不了
            // 检查点，12-03 单日 40 次启动只配对 2 次退出）
            let mut pend = match AEC_CAPTURE_PENDING.try_lock() {
                Ok(g) => g,
                Err(std::sync::TryLockError::Poisoned(e)) => e.into_inner(),
                Err(std::sync::TryLockError::WouldBlock) => {
                    std::thread::sleep(Duration::from_millis(2));
                    continue;
                }
            };
            let need = pos as usize + (frame_len as f64 * step) as usize + 3;
            if pend.len() < need {
                drop(pend);
                std::thread::sleep(Duration::from_millis(2));
                continue;
            }
            let mut frame = vec![0.0f32; frame_len];
            for s in frame.iter_mut() {
                let i0 = pos as usize;
                let frac = (pos - i0 as f64) as f32;
                *s = if i0 + 1 < pend.len() {
                    pend[i0] * (1.0 - frac) + pend[i0 + 1] * frac
                } else {
                    pend[i0]
                };
                pos += step;
            }
            let consumed = pos as usize;
            pend.drain(..consumed);
            pos -= consumed as f64;
            frame
        };
        // 诊断落盘前拍（DIGITAL_LIFE_AEC_DUMP_DIR）：此刻还是消回声前的原始近端混音
        let pre_dump = aec_dump_capture_pre(&frame);
        // process_capture 原地消回声；偶发错误=本帧原样透传（等效降级裸采音频），
        // 连续错误限频留痕、不弃会话（APM 固定 16k/mono/160 帧，错误应趋近于零）。
        // 没有消回声器（嘴闭着）=透传，这是常态不是故障。
        if let Some(proc) = aec_current() {
            match proc.process_capture_frame([&mut frame]) {
                Ok(()) => err_streak = 0,
                Err(e) => {
                    err_streak += 1;
                    if err_streak == 1 || err_streak % 200 == 0 {
                        log_voice(&format!("aec capture 处理异常（连续 {err_streak}）: {e}"));
                    }
                }
            }
        }
        // 诊断落盘后拍：这一帧就是将要上行给 ASR 的音频本体（与 pre 同帧前后两拍，天然对齐）
        aec_dump_capture_post(&frame, pre_dump);
        let muted = MIC_MUTED.load(Ordering::SeqCst);
        if !muted {
            let peak = frame.iter().fold(0.0f32, |m, v| m.max(v.abs()));
            MIC_PEAK.fetch_max((peak * 1000.0) as i64, Ordering::Relaxed);
            note_level(peak);   // 给页面的实时音量（三条采集路径都记）
        }
        out16.clear();
        out16.reserve(frame.len());
        for v in &frame {
            out16.push((v.clamp(-1.0, 1.0) * 32767.0) as i16);
        }
        cap_fed += 1;
        if last_cap_stat.elapsed() >= Duration::from_secs(5) {
            // ERLE/ERL/延迟入表（2026-11-11 zhp「回声比刚刚还大」量化）：残留
            // 回声终于有度量值——erle 越高消得越净（贴近 0/负=失配在漏）。
            // 注意 AEC3 自报的 erle/delay 只在嘴开着时有数，而且偏保守（实测
            // 消 60 dB 时它自报十几 dB）——判回声看留底能量，这两个数只作趋势
            let f = |v: &Option<f64>| v.map(|x| format!("{x:.1}")).unwrap_or_else(|| "-".into());
            let fu = |v: &Option<u32>| v.map(|x| x.to_string()).unwrap_or_else(|| "-".into());
            let (erle, erl, delay, aec) = match aec_current() {
                Some(p) => {
                    let s = p.get_stats();
                    (f(&s.echo_return_loss_enhancement), f(&s.echo_return_loss), fu(&s.delay_ms), "on")
                }
                None => ("-".to_string(), "-".to_string(), "-".to_string(), "off"),
            };
            log_voice(&format!(
                "aec capture 5s: fed={cap_fed} erle={erle} erl={erl} delay_ms={delay} aec={aec} uplink_lag_max_ms={}",
                UPLINK_LAG_MAX_MS.swap(0, Ordering::Relaxed),
            ));
            // 一路麦克风恒为 100 帧/秒（每帧 10ms 音频，与设备采样率无关）。
            // 超了 = 另有一路采集在往同一队列里灌：音频变成每小段重复一遍，回声
            // 消除对不上，小满把自己的播报听成对方的话（2026-12-07 定案，此前
            // 12-02 每次重连 +500、12-03 累到 13 路=当天烧 28 小时）。线程数、
            // 流对象个数都数不出它，这个帧率是唯一靠得住的判据。
            if cap_fed > FED_ONE_MIC_MAX {
                log_voice(&format!(
                    "aec 采集超速告警：fed={cap_fed}（一路≈500/5 秒；超了=多路麦克风叠进同一队列）"
                ));
            }
            cap_fed = 0;
            last_cap_stat = std::time::Instant::now();
        }
        for blk in out16.chunks(640) {
            if muted {
                break; // 静音：不过发送口（样本照走 APM，见函数头注释）
            }
            let mut bytes = Vec::with_capacity(blk.len() * 2);
            for v in blk {
                bytes.extend_from_slice(&v.to_le_bytes());
            }
            let blen = bytes.len();
            if sink(OutMsg::pcm(bytes)) {
                MIC_SENT.fetch_add(blen, Ordering::Relaxed);
            }
        }
    }
}

/// 一路麦克风 5 秒应有的采集帧数上限（正常 500；留出启动首窗的抖动）
const FED_ONE_MIC_MAX: u64 = 750;

/// 拆 AEC 全局：AEC_ON 先关（播放回调停止喂参考、两线程见位自退），再清 AEC_PROC
/// 与两队列（Processor 最后释放）。调用前先把采集流停掉（见 MicStream），否则回调
/// 还会往刚清空的队列里塞样本，留给下一次开聆听。
fn teardown_aec(reason: &str) {
    if AEC_ON.swap(false, Ordering::SeqCst) {
        *aec_lock(&AEC_PROC) = None;
        aec_lock(&AEC_RENDER_PENDING).clear();
        aec_lock(&AEC_CAPTURE_PENDING).clear();
        log_voice(&format!("aec3 拆除（{reason}）"));
    }
}

/// 一路已启动的 cpal 采集流，离开作用域时**显式停**。
///
/// 不能指望 cpal 的析构去停硬件：macOS 后端给「非默认设备」装断开监听时
/// （`add_disconnect_listener`），监听闭包持有一份流句柄、监听又存在流对象里面——
/// 引用环，`Stream` drop 了音频单元也不析构，采集回调一直往队列里灌。本壳按名字
/// 选内置麦克风（`input_devices()` 出来的设备一律算非默认），正好落在这条路上。
/// 2026-12-07 定案：此前每条连接各建一路，重连一次旧线程退了、旧流没停，
/// fed 500→1000、回声消除失效；停止聆听再开同样多一路。
struct MicStream(cpal::Stream);

impl Drop for MicStream {
    fn drop(&mut self) {
        if let Err(e) = self.0.pause() {
            log_voice(&format!("麦克风流停止失败（底层采集可能仍在跑）: {e}"));
        }
    }
}

/// AEC3 软件消回声采集入口：cpal 裸采 + webrtc AEC3（2026-11-10 zhp 立项）。
/// 成功 = 阻塞到聆听结束（RUNNING=false 拆牌）；Err = 初始化失败（调用方回退 VPIO）。
/// 只开 AEC（AEC3 Full + 内建 delay estimator），NS/AGC 先不动——最小集，避免
/// 音质再翻车（AGC 动态改增益，ASR 端另有归一化；后续要开再议）。
fn mic_thread_aec() -> Result<(), String> {
    let host = cpal::default_host();
    let dev = pick_input(&host).ok_or("无输入设备")?;
    eprintln!("[mic-aec] 采集设备: {}", dev.name().unwrap_or_default());
    let supported = dev.default_input_config().map_err(|e| format!("输入配置: {e}"))?;
    let in_rate = supported.sample_rate().0;
    let mut cfg: cpal::StreamConfig = supported.config();
    cfg.channels = 1; // 与 cpal 裸采路径同口径：请求单声道输入
    // 1) 消回声器跟着嘴生灭，不在这里建（见 aec_render_thread）。这里试建一次只为
    //    确认这台机器建得出来——建不出现在就知道，照旧回退 VPIO；建出来的随手丢，
    //    留着它就是「没有参考也在挨饿的消回声器」，正是这次的病根
    drop(aec_new_processor().map_err(|e| format!("APM 初始化: {e}"))?);
    // 2) 挂牌。槽位清空起步：上一轮聆听若是在喂参考的半路被拆，可能有迟到的出生
    *aec_lock(&AEC_PROC) = None;
    AEC_ON.store(true, Ordering::SeqCst);
    log_voice(&format!("aec3 模式启动：cpal 裸采 {in_rate}Hz → APM 16k mono（AEC3 软件消回声）"));
    eprintln!("[mic/aec3] cpal 裸采 {in_rate}Hz + WebRTC AEC3 软件消回声");
    // 3) render 喂入线程（reverse 参考 + 消回声器出生；与采集线程分离，互不阻塞）
    {
        let out_rate = AEC_RENDER_RATE.load(Ordering::Relaxed) as u32;
        let out_rate = if out_rate == 0 {
            log_voice("aec render：播放率未知（播放流未先启动？），按 48000 兜底");
            48000
        } else {
            out_rate
        };
        log_voice(&format!("aec render 参考源={out_rate}Hz → 16k 排水式重采样"));
        let _ = std::thread::Builder::new().name("aec-render".into())
            .spawn(move || aec_render_thread(out_rate));
    }
    // 4) 采集线程（重采样 + 消回声 + 发给当前连接）
    {
        let _ = std::thread::Builder::new().name("aec-capture".into())
            .spawn(move || aec_capture_thread(in_rate, uplink_send));
    }
    // 5) cpal 采集流：回调只做 downmix→原始队列（有界），APM 在采集线程做——
    //    回调不碰 APM 内部锁，CoreAudio 实时线程不被反压
    let err_fn = |e| eprintln!("mic/aec3 err: {e}");
    let stream = match dev.build_input_stream(
        &cfg,
        move |data: &[f32], _| {
            // 实时回调铁律：永不阻塞等锁（2026-12-04 泄漏定案）。旧版阻塞锁在
            // 多流叠发时被消费线程反压→回调被拖→队列锁争用雪崩。try_lock 失败
            // 丢本包（~12ms 音频，VAD/ASR 容忍），绝不拖累实时线程。
            AEC_CB_SAMPLES.fetch_add(data.len(), Ordering::Relaxed);
            let mut pend = match AEC_CAPTURE_PENDING.try_lock() {
                Ok(g) => g,
                Err(std::sync::TryLockError::Poisoned(e)) => e.into_inner(),
                Err(std::sync::TryLockError::WouldBlock) => {
                    AEC_CB_DROP.fetch_add(1, Ordering::Relaxed);
                    return;
                }
            };
            let mono = downmix_interleaved(data, 1);
            pend.extend_from_slice(&mono);
            if pend.len() > AEC_CAPTURE_CAP {
                // 兜底：消费线程卡死时丢旧样本，避免无限堆积
                let drop = pend.len() - AEC_CAPTURE_CAP;
                pend.drain(..drop);
            }
        },
        err_fn,
        None,
    ) {
        Ok(s) => MicStream(s),
        Err(e) => {
            teardown_aec("cpal 采集流建失败");
            return Err(format!("采集流: {e}"));
        }
    };
    if let Err(e) = stream.0.play() {
        drop(stream);
        teardown_aec("cpal 采集流启动失败");
        return Err(format!("采集流启动: {e}"));
    }
    // 6) 心跳 + 收尾（RUNNING=false：与 cpal 路径同口径；capture 线程见位自退）
    let (mut ticks, mut sent, mut peak, mut raw, mut cbd) = (0u32, 0usize, 0.0f32, 0usize, 0usize);
    while RUNNING.load(Ordering::SeqCst) {
        std::thread::sleep(Duration::from_millis(300));
        ticks += 1;
        if ticks % 10 != 0 {
            continue; // 3 秒采一次样，30 秒落一笔账
        }
        sent += MIC_SENT.swap(0, Ordering::Relaxed);
        peak = peak.max(MIC_PEAK.swap(0, Ordering::Relaxed) as f32 / 1000.0);
        raw += AEC_CB_SAMPLES.swap(0, Ordering::Relaxed);
        cbd += AEC_CB_DROP.swap(0, Ordering::Relaxed);
        if ticks % 100 != 0 {
            continue;
        }
        // sent=30 秒内交给连接的字节（没连接时为 0 属正常）；peak=峰值；
        // raw=采集回调交付的原始样本数（健康≈设备率×30，翻倍=又多了一路在灌）；
        // cbd=实时回调拿不到队列锁而丢弃的次数（应接近 0）。壳的 stderr 不落盘，
        // 这一笔必须进 voice 日志才查得到。
        log_voice(&format!(
            "aec mic 30s: sent={sent} peak={peak:.3} raw={raw} cbd={cbd} (raw 健康≈{})",
            in_rate as usize * 30
        ));
        (sent, peak, raw, cbd) = (0, 0.0, 0, 0);
    }
    // 先停硬件，再拆全局——顺序反了，采集回调会往刚清空的队列里继续塞样本
    drop(stream);
    teardown_aec("会话结束");
    Ok(())
}

// ────────────────────────── 麦克风采集线程 ───────────────────────────

/// VPIO(AEC) 采集：sys-voice CaptureHandle（VoiceProcessingIO）→ 16k f32 →
/// i16 40ms 帧发 WS。返回 Err = 启动失败（调用方回退 cpal）。
fn mic_thread_vpio() -> Result<(), sys_voice::AecError> {
    // CaptureHandle::new 内部 tokio::spawn —— 需要 runtime 保活，独占一个
    let rt = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(1)
        .enable_all()
        .build()
        .map_err(|e| sys_voice::AecError::BackendError(format!("tokio rt: {e}")))?;
    // CaptureHandle::new 是同步签名，但内部 tokio::spawn 需要运行中的 runtime
    let cap = rt.block_on(async {
        sys_voice::CaptureHandle::new(sys_voice::AecConfig {
            sample_rate: 16000,
            channels: sys_voice::Channels::Mono,
        })
    })?;
    std::thread::spawn(move || {
        let _rt = rt; // 内部重采样任务跑在它上面，必须保活
        while RUNNING.load(Ordering::SeqCst) {
            match cap.recv_blocking() {
                Some(Ok(samples)) => {
                    if MIC_MUTED.load(Ordering::SeqCst) {
                        continue; // 静音=源头丢帧（不采不发）
                    }
                    let peak = samples.iter().fold(0.0f32, |m, v| m.max(v.abs()));
                    MIC_PEAK.fetch_max((peak * 1000.0) as i64, Ordering::Relaxed);
                    note_level(peak);   // 给页面的实时音量（三条采集路径都记）
                    for blk in samples.chunks(640) {
                        let mut bytes = Vec::with_capacity(blk.len() * 2);
                        for v in blk {
                            let i = (v.clamp(-1.0, 1.0) * 32767.0) as i16;
                            bytes.extend_from_slice(&i.to_le_bytes());
                        }
                        let blen = bytes.len();
                        // 没连接=丢这一块；采集不停，连接回来接着送
                        if uplink_send(OutMsg::pcm(bytes)) {
                            MIC_SENT.fetch_add(blen, Ordering::Relaxed);
                        }
                    }
                }
                Some(Err(e)) => {
                    eprintln!("[mic/vpio] stream err: {e:?}");
                }
                None => break, // 采集流关闭
            }
        }
        eprintln!("[mic/vpio] capture closed");
    });
    Ok(())
}

fn mic_thread(app: AppHandle) {
    // 测试通道：DL_VOICE_WAV=<path> 时改读 WAV 注入（走完整 ws/ASR/回复链路，绕过采集）
    // 用途：自动化端到端——裸二进制无 TCC 麦克风授权时 cpal 只会收到全零静音
    if let Ok(path) = std::env::var("DL_VOICE_WAV") {
        if !path.is_empty() {
            eprintln!("[mic] WAV 注入模式: {path}");
            match decode_wav(&std::fs::read(&path).unwrap_or_default()) {
                Ok(Clip::Whole { samples, rate, .. }) => {
                    // 重采样到 16k mono → i16 → 1280B/40ms 帧
                    let step = rate as f64 / 16000.0;
                    let mut out16: Vec<i16> = Vec::with_capacity(samples.len() + 16);
                    let mut pos = 0.0f64;
                    while pos < samples.len() as f64 {
                        let i0 = pos as usize;
                        let frac = pos - i0 as f64;
                        let v = if i0 + 1 < samples.len() {
                            samples[i0] * (1.0 - frac as f32) + samples[i0 + 1] * frac as f32
                        } else {
                            samples[i0]
                        };
                        out16.push((v.clamp(-1.0, 1.0) * 32767.0) as i16);
                        pos += step;
                    }
                    let mut count = 0usize;
                    for blk in out16.chunks(640) {
                        let mut bytes = Vec::with_capacity(blk.len() * 2);
                        for v in blk {
                            bytes.extend_from_slice(&v.to_le_bytes());
                        }
                        // 注入的音频一个字都不能丢：没连接就等，发不出去原地重试
                        while RUNNING.load(Ordering::SeqCst)
                            && !uplink_send(OutMsg::pcm(bytes.clone()))
                        {
                            std::thread::sleep(Duration::from_millis(20));
                        }
                        if !RUNNING.load(Ordering::SeqCst) {
                            return;
                        }
                        MIC_SENT.fetch_add(bytes.len(), Ordering::Relaxed);
                        count += 1;
                        if count % 25 == 0 {
                            std::thread::sleep(Duration::from_millis(1000)); // 按实时节拍（25帧=1s）
                        }
                    }
                    eprintln!("[mic] WAV 注入完成（{} 帧）", count);
                    return;
                }
                Ok(Clip::StreamStart { .. }) => unreachable!("decode_wav 只产整段"),
                Err(e) => {
                    emit_ev(&app, "error", &format!("WAV 注入失败：{e}"));
                    return;
                }
            }
        }
    }
    // ── 回退链（2026-11-10 zhp 立项）：AEC3 软件消回声 → VPIO → cpal 裸采 ──
    // AEC3 默认开（DL_MIC_AEC=0 关）：根治 VPIO 的 VOIP ducking 压低本机 TTS
    // 播放音量（系统行为关不掉）。VPIO 降级为回退（DL_MIC_VPIO=0 可关，A/B 对照用）。
    if std::env::var("DL_MIC_AEC").map(|v| v != "0").unwrap_or(true) {
        match mic_thread_aec() {
            Ok(()) => return, // 会话正常结束（内部已拆牌收尾）
            Err(e) => {
                eprintln!("[mic] AEC3 启动失败（{e}）→ 回退 VPIO");
                log_voice(&format!("AEC3 启动失败，回退 VPIO: {e}"));
                emit_ev(&app, "error", &format!("AEC3 启动失败：{e}，回退系统 VPIO"));
            }
        }
    }
    // ── VPIO 采集（业界标准 AEC，2026-11-05 zhp 拍板"遵循开源方案"；2026-11-10
    //    起降级为 AEC3 回退：其 VOIP ducking 会压低本机 TTS 播放音量，系统行为关不掉）──
    // sys-voice 的 macOS 后端 = CoreAudio VoiceProcessingIO（FaceTime 同款）：
    // 系统级回声消除，扬声器收回的 TTS 在声学层就被消掉，ASR 收不到回声。
    // DL_MIC_VPIO=0 回退 cpal 裸采（对照用）。VPIO 激活时 macOS 会自动压低
    // 其他应用音频（Spotify 等）——系统行为。
    if std::env::var("DL_MIC_VPIO").map(|v| v != "0").unwrap_or(true) {
        eprintln!("[mic] VPIO(AEC) 模式：VoiceProcessingIO → 16k mono");
        match mic_thread_vpio() {
            Ok(()) => {
                // 采集在子线程里，看 RUNNING 收尾；这里只是把线程撑到聆听结束
                while RUNNING.load(Ordering::SeqCst) {
                    std::thread::sleep(Duration::from_millis(3000));
                }
            }
            Err(e) => {
                eprintln!("[mic] VPIO 启动失败（{e:?}）→ 回退 cpal 裸采");
                emit_ev(&app, "error", &format!("VPIO 启动失败：{e:?}，回退普通采集"));
            }
        }
    }
    let host = cpal::default_host();
    let dev = match pick_input(&host) {
        Some(d) => d,
        None => {
            emit_ev(&app, "error", "无输入设备");
            return;
        }
    };
    let supported = match dev.default_input_config() {
        Ok(c) => c,
        Err(e) => {
            eprintln!("mic 输入配置失败: {e}");
            emit_ev(&app, "error", &format!("输入配置：{e}"));
            return;
        }
    };
    let in_rate = supported.sample_rate().0;
    eprintln!("mic 已启动: {} @{}Hz", dev.name().unwrap_or_default(), in_rate);
    let mut cfg: cpal::StreamConfig = supported.config();
    cfg.channels = 1;
    let pending = Arc::new(Mutex::new(Vec::<f32>::new()));
    let p2 = pending.clone();
    let err_fn = move |e| eprintln!("mic err: {e}");
    let stream = match dev.build_input_stream(
        &cfg,
        move |data: &[f32], _| {
            if MIC_MUTED.load(Ordering::SeqCst) {
                return; // 静音=源头丢帧（不采不发，ASR 收不到音频即不转写）
            }
            // 峰值电平统计（诊断麦克风是否收到声音）
            let peak = data.iter().fold(0.0f32, |m, v| m.max(v.abs()));
            MIC_PEAK.fetch_max((peak * 1000.0) as i64, Ordering::Relaxed);
            note_level(peak);   // 给页面的实时音量（三条采集路径都记）
            let mut pend = p2.lock().unwrap();
            pend.extend_from_slice(data);
            let need = (in_rate as f64 * 0.1) as usize;
            if pend.len() < need {
                return;
            }
            let chunk: Vec<f32> = pend.drain(..).collect();
            drop(pend);
            // 线性重采样 → 16k → i16 → 1280B（40ms）分帧
            let mut out16: Vec<i16> = Vec::new();
            let step = in_rate as f64 / 16000.0;
            let mut pos = 0.0f64;
            while pos < chunk.len() as f64 {
                let i0 = pos as usize;
                let frac = pos - i0 as f64;
                let v = if i0 + 1 < chunk.len() {
                    chunk[i0] * (1.0 - frac as f32) + chunk[i0 + 1] * frac as f32
                } else {
                    chunk[i0]
                };
                out16.push((v.clamp(-1.0, 1.0) * 32767.0) as i16);
                pos += step;
            }
            for blk in out16.chunks(640) {
                let mut bytes = Vec::with_capacity(blk.len() * 2);
                for v in blk {
                    bytes.extend_from_slice(&v.to_le_bytes());
                }
                let blen = bytes.len();
                // 交给当前连接；没连接=丢弃（与 AEC3 路径同口径）
                if uplink_send(OutMsg::pcm(bytes)) {
                    MIC_SENT.fetch_add(blen, Ordering::Relaxed);
                }
            }
        },
        err_fn,
        None,
    ) {
        Ok(st) => MicStream(st),
        Err(e) => {
            emit_ev(&app, "error", &format!("麦克风流：{e}"));
            return;
        }
    };
    if stream.0.play().is_err() {
        emit_ev(&app, "error", "麦克风流启动失败");
        return;
    }
    // 聆听期间持续采集（RUNNING 置 false 时收尾，MicStream 析构即停硬件）；每 3s 打一次发送量
    loop {
        std::thread::sleep(Duration::from_millis(3000));
        let n = MIC_SENT.swap(0, Ordering::Relaxed);
        let pk = MIC_PEAK.swap(0, Ordering::Relaxed) as f32 / 1000.0;
        if n > 0 {
            eprintln!("[mic] +{n}B/3s peak={pk:.3}");
        }
        if !RUNNING.load(Ordering::SeqCst) {
            break;
        }
    }
}

// ──────────────────── 会话循环（传输无关，可单测）───────────────────

/// 一条会话怎么收的场
#[derive(Debug, PartialEq, Eq)]
enum SessionEnd {
    /// 用户停：Stop 帧已发出
    Stopped,
    /// 引擎把连接关了
    PeerClosed,
    /// 读写出错；字符串 = 原因
    Failed(String),
    /// 被新连接接管
    Evicted,
}

/// 下行一条处理完之后：接着收 / 本会话被接管
#[derive(Debug, PartialEq, Eq)]
enum Downflow {
    Continue,
    Evict,
}

/// 上行消息 → WS 帧。PCM 走 Binary，控制帧走 TEXT JSON——云端只在 TEXT 分支
/// 认 {"type":"stop"}，Binary 一律喂 ASR。
fn uplink_frame(item: OutMsg) -> Message {
    match item {
        OutMsg::Pcm { bytes, .. } => Message::Binary(bytes),
        OutMsg::Stop => Message::Text(json!({"type": "stop"}).to_string()),
        OutMsg::Json(s) => Message::Text(s),
    }
}

/// 发一条上行；麦克风帧顺带报「在队列里滞留了多久」。Err = 连接已断（一句原因）。
async fn send_uplink<S, D>(
    ws: &mut WebSocketStream<S>,
    item: OutMsg,
    on_pcm_lag: &mut D,
) -> Result<(), String>
where
    S: AsyncRead + AsyncWrite + Unpin,
    D: FnMut(Duration),
{
    if let OutMsg::Pcm { at, .. } = &item {
        on_pcm_lag(at.elapsed());
    }
    ws.send(uplink_frame(item)).await.map_err(|e| format!("发送失败: {e}"))
}

/// 一条 ws 会话的双工循环：上行（麦克风帧、控制帧）和下行（引擎消息）谁先到
/// 就先处理谁。
///
/// 为什么不是「冲一次上行 → 等一条下行」：那种写法里，上行只有下行来了消息或
/// 读超时才有机会发。小满播报时下行安静，麦克风音频就一秒一批地攒着才到引擎
/// ——云端 ASR 拿到的是一阵一阵的音频，插话的第一个字晚一两秒才出转写，打断
/// 跟着迟（2026-12-06「播报时转写不出/打断不灵敏」主因）。语音对话里麦克风
/// 帧到了就该立刻出去，不等任何东西。
///
/// 不拆成读/写两半：futures 的 split 背后是一把 BiLock——读侧等数据时握着锁，
/// 写侧进不去，上行被饿到 1 帧/秒、stop 排在几百帧 PCM 后出不去（2026-11-04
/// 实证）。单任务在同一把 socket 上 select，没有锁。
///
/// 收场只有四种：Stop 发出（用户停；Stop 是会话的最后一条上行，其后入队的
/// 麦克风帧不再发）、引擎关连接、读写出错、被接管。
async fn session_loop<S, F, Fut, D>(
    ws: &mut WebSocketStream<S>,
    uplink: &mut tokio::sync::mpsc::UnboundedReceiver<OutMsg>,
    mut on_downlink: F,
    mut on_pcm_lag: D,
) -> SessionEnd
where
    S: AsyncRead + AsyncWrite + Unpin,
    F: FnMut(Message) -> Fut,
    Fut: std::future::Future<Output = Downflow>,
    D: FnMut(Duration),
{
    loop {
        tokio::select! {
            item = uplink.recv() => {
                let item = match item {
                    Some(item) => item,
                    None => return SessionEnd::Failed("上行通道关闭（采集端全退）".into()),
                };
                let stop = matches!(item, OutMsg::Stop);
                if let Err(reason) = send_uplink(ws, item, &mut on_pcm_lag).await {
                    return SessionEnd::Failed(reason);
                }
                if stop {
                    return SessionEnd::Stopped;
                }
            }
            down = ws.next() => match down {
                // 对端的 Close 帧由循环自己收（连接到此为止），不交给下行处理
                Some(Ok(Message::Close(_))) => return SessionEnd::PeerClosed,
                Some(Ok(msg)) => {
                    if let Downflow::Evict = on_downlink(msg).await {
                        return SessionEnd::Evicted;
                    }
                }
                Some(Err(e)) => return SessionEnd::Failed(format!("读写失败: {e}")),
                None => return SessionEnd::PeerClosed,
            },
        }
    }
}

// ────────────────────────── 会话控制 ───────────────────────────

/// 开场收音意图 → 静默标志。mode 与握手 URL 的 mode= 是同一套词
/// （dialog / silent / persist，引擎 voice_ws_routes 只认这三个）。
/// 新开会话由页面交意图——用户点击是唯一事实源：壳重新启动后进程内的标志
/// 归零，页面记住的聆听/待机只能靠它带回来（2026-11-11「重启之后保持之前
/// 的状态」此前只覆盖引擎重连；整个壳重启、静音下直接选聆听/待机，都开成对话）。
fn start_intent(mode: &str) -> (bool, bool) {
    match mode {
        "persist" => (true, true), // 待机：叫名字应一声，应完继续待机
        "silent" => (true, false), // 聆听：只听不答，唤醒词命中才回对话
        _ => (false, false),       // 对话（没带、带错都按对话）
    }
}

/// 静默标志 → 握手的 mode 参数（start_intent 的逆）：断线重连开新会话时带上
fn mode_param(silent: bool, persist: bool) -> Option<&'static str> {
    match (silent, persist) {
        (true, true) => Some("persist"),
        (true, false) => Some("silent"),
        (false, _) => None,
    }
}

pub fn start_session(app: AppHandle, instance: String, mode: &str) -> Result<(), String> {
    if RUNNING.load(Ordering::SeqCst) {
        return Ok(()); // 已在会话中
    }
    *INSTANCE.lock().unwrap() = instance.clone();
    let (silent, persist) = start_intent(mode);
    SILENT_ON.store(silent, Ordering::SeqCst);
    SILENT_PERSIST.store(persist, Ordering::SeqCst);
    RUNNING.store(true, Ordering::SeqCst);
    MIC_MUTED.store(false, Ordering::SeqCst); // 新会话静音态干净复位
    std::thread::spawn(move || {
        let rt = tokio::runtime::Builder::new_multi_thread()
            .worker_threads(2)
            .enable_all()
            .build()
            .expect("tokio runtime");
        // 播放线程全局一次（2026-11-09 重连改造）：重连不重建 cpal stream——
        // macOS 旧 stream drop 后短窗重建同设备 stream 偶发失败=段静默跳过
        // （110-113 注释同坑）；channel 跨重连复用
        let (ptx, prx) = std::sync::mpsc::channel::<Clip>();
        {
            let app2 = app.clone();
            std::thread::spawn(move || player_thread(prx, app2));
        }
        // 麦克风线程同样全局一次（2026-12-07）：采集链——cpal 采集流、回声消除、
        // render/capture 两线程——跟「聆听」走，不跟连接走。此前每条 ws 连接各起
        // 一套，重连一次就重建一套；旧线程按设计退了，cpal 的 Stream 却停不掉底层
        // 采集（见 MicStream），于是引擎每重启一次就多一路麦克风灌进同一队列：
        // fed 500→1000、回声消除失效、小满把自己的播报听成对方的话。现在连接断了
        // 只重连连接（run_session 只负责换 WS_TX），麦克风与回声消除原样不动。
        {
            let app2 = app.clone();
            std::thread::spawn(move || mic_thread(app2));
        }
        // 音量推送跟麦克风同起落（v-lvl → 页面声带；只是读数，不在音频通路上）
        {
            let app2 = app.clone();
            std::thread::spawn(move || level_push_thread(app2));
        }
        // 断线自动重连（2026-11-09 zhp"每次部署都断壳语音"）：退避 2s 起步
        // 封顶 30s，连接成功过则重置。用户主动停（RUNNING=false）与 evicted
        // （互踢）不重连。
        let mut backoff = 2u64;
        let mut last_tick = WS_CONNECTED_TICK.load(Ordering::SeqCst);
        loop {
            let reconnectable = rt.block_on(run_session(app.clone(), instance.clone(), ptx.clone()));
            if !RUNNING.load(Ordering::SeqCst) || !reconnectable {
                break;
            }
            if WS_CONNECTED_TICK.load(Ordering::SeqCst) != last_tick {
                backoff = 2;   // 刚连上过：引擎活着，快退避重试
                last_tick = WS_CONNECTED_TICK.load(Ordering::SeqCst);
            }
            log_voice(&format!("reconnect in {backoff}s"));
            emit_st(&app, "重连中", false);
            std::thread::sleep(Duration::from_secs(backoff));
            backoff = (backoff * 2).min(30);
        }
        rt.shutdown_background();
    });
    Ok(())
}

pub fn stop_session(app: AppHandle) {
    RUNNING.store(false, Ordering::SeqCst);
    // 用户主动停=清静默记忆（下次开语音由用户意图决定，不带陈旧待机态）
    SILENT_ON.store(false, Ordering::SeqCst);
    SILENT_PERSIST.store(false, Ordering::SeqCst);
    if let Some(tx) = WS_TX.lock().unwrap().take() {
        log_voice("user stop：RUNNING=false，队列发 TEXT {\"type\":\"stop\"}");
        eprintln!("{} [voice] stop: RUNNING=false, 队列发 TEXT {{\"type\":\"stop\"}}", tmark());
        // TEXT 控制帧：云端 voice_ws_routes 只在 WSMsgType.TEXT 分支认 stop
        // （旧实现按 Binary 发——被云端当 PCM 喂 ASR，stop 指令从未生效）
        let _ = tx.send(OutMsg::Stop);
    } else {
        log_voice("user stop：RUNNING=false（无活动 ws 通道）");
        eprintln!("{} [voice] stop: RUNNING=false（无活动 ws 通道）", tmark());
    }
    emit_st(&app, "未连接", false);
}

/// 一条 ws 会话（连接→双工循环→收尾）。返回是否可重连（false=参数错/互踢，
/// 不再重试；true=断线类，外层退避重试）。
async fn run_session(app: AppHandle, instance: String, ptx: std::sync::mpsc::Sender<Clip>) -> bool {
    let port = api_port();
    // ws scheme：tokio-tungstenite 只认 ws://（http:// 会报 URL scheme not supported）
    // 静默态还原（2026-11-11 zhp「重启之后保持之前的状态」）：不带 mode=引擎默认
    // 对话——静默待机被打散。标志的来路有两处：新开会话由页面经 voice_start 交
    // 意图（start_intent），之后引擎下行的 silent_enter / silent_exit 刷新；重连
    // 时原样带回（用户主动停已在 stop_session 清零，不会带出陈旧意图）
    let mode = mode_param(SILENT_ON.load(Ordering::SeqCst), SILENT_PERSIST.load(Ordering::SeqCst));
    let mut url = format!("ws://127.0.0.1:{port}/internal/voice/ws?instance={instance}");
    if let Some(mode) = mode {
        url.push_str("&mode=");
        url.push_str(mode);
    }
    // 自定义 http::Request 时 tungstenite 原样使用，握手头必须自己带全
    // （IntoClientRequest for Request = Ok(self)，缺 key 会被服务端拒）
    let req = match http::Request::builder()
        .method("GET")
        .uri(&url)
        .header("Host", format!("127.0.0.1:{port}"))
        .header("Connection", "Upgrade")
        .header("Upgrade", "websocket")
        .header("Sec-WebSocket-Version", "13")
        .header("Sec-WebSocket-Key", tokio_tungstenite::tungstenite::handshake::client::generate_key())
        .body(())
    {
        Ok(r) => r,
        Err(e) => {
            log_voice(&format!("ws 请求构建失败（持久错误不重连）: {e}"));
            emit_ev(&app, "error", &format!("请求构建失败：{e}"));
            RUNNING.store(false, Ordering::SeqCst);
            return false;
        }
    };
    let (mut ws, _) = match tokio_tungstenite::connect_async(req).await {
        Ok(p) => p,
        Err(e) => {
            // 引擎暂时不在（部署重启窗口）→ 可重连，外层退避重试
            log_voice(&format!("ws 连接失败（可重连）: {e}"));
            emit_st(&app, "引擎连接失败 · 重试中", false);
            return true;
        }
    };
    WS_CONNECTED_TICK.fetch_add(1, Ordering::SeqCst);
    log_voice(&format!("ws 已连接 instance={instance} mode={}", mode.unwrap_or("dialog")));
    eprintln!("{} voice-ws 已连接 instance={instance}", tmark());
    // 就绪信号归属（2026-11-08 zhp“点聆听 0.3s 秒死”根治）：hello 事件只认
    // 【服务端】hello（start_session 完成后才发）。此前这里连接即发本地 hello，
    // 而 dc12dd4 把 start_session 线程化（0.2~3s 窗口）——页面收到本地 hello 就
    // 执行 _pendingSilent→setSilent 的 session_control POST，落在窗口内吃
    // no_session → endSession 亲手杀掉在途会话。这里只发即时状态，不发 hello。
    emit_st(&app, "聆听中", true);

    let (ttx, mut trx) = tokio::sync::mpsc::unbounded_channel::<OutMsg>();
    *WS_TX.lock().unwrap() = Some(ttx.clone());

    // 麦克风线程不在这里起：它跟聆听走（start_session 里起一次），这里只换连接
    // 这条连接的上行出口：麦克风帧、播放上报此后都往这里投
    // 下行 TTS → 原生扬声器：player 线程已由 start_session 全局起一次，
    // 此处直接用传入的 ptx（重连不重建 cpal stream）
    // 段标签队列（2026-11-09 打断位置回传）：tts_segment JSON（seq+text）先
    // 行、audio Binary 后到（引擎同序发送），此处配对后随 Clip 进播放线程——
    // 打断时才知道"正在播的是哪一句"
    let seg_labels: std::sync::Arc<std::sync::Mutex<Vec<(i64, String)>>> =
        std::sync::Arc::new(std::sync::Mutex::new(Vec::new()));
    let on_downlink = |msg| {
        // 三个引用各自拷一份进 async 块（返回的 future 不借用闭包本身）
        let (app, seg_labels, ptx) = (&app, &seg_labels, &ptx);
        async move {
            match msg {
                Message::Binary(b) => {
                    // B4 流式路由：在播流式段（分片通道已装）=裸 PCM 分片走侧通道
                    // 直进播放；否则=旧协议整段 WAV。整段解码留在收包顺序里（每段
                    // 1~3ms）。播放线程靠「进播放队列的顺序 = 到达顺序」区分被打断
                    // 的段：挪成异步，被掐的段会排到打断之后才进队、照播出来。
                    let stream_tx = STREAM_TX
                        .lock()
                        .unwrap_or_else(|e| e.into_inner())
                        .as_ref()
                        .cloned();
                    if let Some(tx) = stream_tx {
                        // 接收端已被 play_stream 取走/打断丢弃=send 失败即弃
                        //（迟到分片零残留，也绝不落进下面的 WAV 解码路径）
                        let _ = tx.send(StreamItem::Data(b.to_vec()));
                    } else {
                        let res = tokio::task::spawn_blocking(move || decode_wav(&b)).await;
                        match res {
                            Ok(Ok(mut clip)) => {
                                // 配对队头段标签（tts_segment JSON 先行到达；保序已由
                                // 引擎发送端 outbox 保证，FIFO 配对无错位）
                                let label = seg_labels.lock().unwrap().pop();
                                if let Clip::Whole { seq, text, .. } = &mut clip {
                                    if let Some((s, t)) = label {
                                        *seq = s;
                                        *text = t;
                                    }
                                }
                                let _ = ptx.send(clip);
                            }
                            Ok(Err(e)) => eprintln!("decode: {e}"),
                            Err(_) => {}
                        }
                    }
                    Downflow::Continue
                }
                Message::Text(txt) => {
                    if let Ok(v) = serde_json::from_str::<serde_json::Value>(&txt) {
                        let ty = v.get("type").and_then(|x| x.as_str()).unwrap_or("").to_string();
                        // 文案兜底 message（2026-11-08：服务端错误文案在 message 字段，
                        // 此前只读 text 被丢成空串——页面永远只显示“出错了”，错误不可见）
                        let text = v.get("text").and_then(|x| x.as_str())
                            .or_else(|| v.get("message").and_then(|x| x.as_str()))
                            .unwrap_or("").to_string();
                        let short: String = text.chars().take(30).collect();
                        log_voice(&format!("recv {ty}: {short}"));
                        match ty.as_str() {
                            // hello=服务端会话就绪的唯一信号：此刻才让页面进 running 态
                            // （_pendingSilent 等后续 HTTP 才能命中已建会话）
                            "hello" => { emit_ev(app, "hello", ""); emit_st(app, "聆听中", true); }
                            "partial" => emit_ev(app, "partial", &text),
                            "sentence" => emit_ev(app, "sentence", &text),
                            // 007 切片A：整包转发（补 ts）——事件可携带 format/
                            // attachments（小满附件在活窗直出的载体）。旧引擎无
                            // 这些键，页面按缺省处理；emit_ev 只组 {type,text,ts}
                            // 会把新字段丢掉，故走 emit_raw。
                            "agent_reply" => {
                                let mut v = v;
                                if v.get("ts").is_none() {
                                    if let Some(obj) = v.as_object_mut() {
                                        obj.insert("ts".to_string(), serde_json::json!(now_ts()));
                                    }
                                }
                                emit_raw(app, v);
                            }
                            "tts_segment" => {
                                // 段标签入队（与后续 audio Binary 配对；打断位置
                                // 回传材料）。seq 缺省 -1=无号段不参与位置回传。
                                // B4 流式段同样先到这里，标签由 tts_stream_start 出队
                                let seq = v.get("seq").and_then(|x| x.as_i64()).unwrap_or(-1);
                                seg_labels.lock().unwrap().push((seq, text.clone()));
                                emit_ev(app, "tts_segment", &text);
                            }
                            // B4 流式段开场：段标签出队 → 装分片通道 → StreamStart 进
                            // 主播放队列（播放线程据此起 play_stream）。通道装上后，
                            // 下行二进制改按裸 PCM 分片路由，不再走 WAV 解码。
                            "tts_stream_start" => {
                                let seq = v.get("seq").and_then(|x| x.as_i64()).unwrap_or(-1);
                                let (label_seq, label_text) = seg_labels
                                    .lock()
                                    .unwrap()
                                    .pop()
                                    .unwrap_or((seq, text.clone()));
                                let (tx, rx) = std::sync::mpsc::channel::<StreamItem>();
                                *STREAM_TX.lock().unwrap() = Some(tx);
                                // 接收端入待播队列跟段配对（不再挂全局单槽——
                                // 下一段 start 顶不掉还没开播的上一段的通道）
                                STREAM_PENDING
                                    .lock()
                                    .unwrap_or_else(|e| e.into_inner())
                                    .push_back((label_seq, rx));
                                let rate = v.get("rate").and_then(|x| x.as_u64()).unwrap_or(24000) as u32;
                                let _ = ptx.send(Clip::StreamStart {
                                    rate,
                                    seq: label_seq,
                                    text: label_text,
                                });
                            }
                            // B4 流式段收尾：拆分片通道（此后迟到的分片 send 失败即弃），
                            // 失败/正常标记随 End 进侧通道；播放线程把 open 翻 false，
                            // 播到槽底才算完——END 是本段完成的唯一信号。
                            "tts_stream_end" => {
                                let ok_end = v.get("ok").and_then(|x| x.as_bool()).unwrap_or(true);
                                let tx = STREAM_TX.lock().unwrap().take();
                                if let Some(tx) = tx {
                                    let _ = tx.send(StreamItem::End(ok_end));
                                }
                            }
                            "barge_in" => { aec_dump_log_align("barge_in"); play_interrupt(); emit_ev(app, "barge_in", ""); }   // 诊断落盘开着时留一行对齐线索
                            "stop_tts" => { aec_dump_log_align("stop_tts"); play_interrupt(); }   // 打断：当前段静音+清积压（2026-11-05 zhp 重叠/旧句重播根治）
                            "evicted" => {   // 会话被新连接接管（2026-11-07 互踢事故）：发事件给页面（收手+提示）并立即断开，不再占槽
                                emit_ev(app, "evicted", &text);
                                return Downflow::Evict;
                            }
                            "error" => emit_ev(app, "error", &text),
                            // 静默态入档（2026-11-11 zhp「重启之后保持之前的状态」）：
                            // 下行刷新原子标志，断线重连时 URL 带 mode 还原；照常
                            // 转发页面（麦克风月亮/静默聆听 chip 靠它）
                            "silent_enter" => {
                                SILENT_ON.store(true, Ordering::SeqCst);
                                SILENT_PERSIST.store(
                                    v.get("persist").and_then(|x| x.as_bool()).unwrap_or(false),
                                    Ordering::SeqCst,
                                );
                                emit_raw(app, v);
                            }
                            "silent_exit" => {
                                SILENT_ON.store(false, Ordering::SeqCst);
                                SILENT_PERSIST.store(false, Ordering::SeqCst);
                                emit_raw(app, v);
                            }
                            _ => emit_raw(app, v),
                        }
                        if ty == "tts_segment" || ty == "agent_reply" {
                            emit_st(app, "小满说话中 · 随时打断", true);
                        }
                    }
                    Downflow::Continue
                }
                _ => Downflow::Continue,
            }
        }
    };
    // 上行与下行谁先到先处理谁（session_loop）；用户停 = Stop 发出即收场
    let end = if RUNNING.load(Ordering::SeqCst) {
        session_loop(&mut ws, &mut trx, on_downlink, note_uplink_lag).await
    } else {
        // 停止落在「连上 → 登记通道」之间（那一刻 Stop 没处投递）：队列里只有
        // 麦克风帧，冲完即收场
        while let Ok(item) = trx.try_recv() {
            if send_uplink(&mut ws, item, &mut |_| {}).await.is_err() {
                break;
            }
        }
        SessionEnd::Stopped
    };
    // 真正发 WS Close 帧（旧实现 abort 直接丢 socket，裸 FIN 无 Close：服务端
    // aiohttp heartbeat=25 要等 ~25-37s 才判死；Close 帧让它立即走 finally 收会话）
    let _ = ws.send(Message::Close(None)).await;
    eprintln!("{} [cycle] ws closed instance={instance}", tmark());
    // 撤下这条连接的上行出口：此后麦克风帧找不到出口即丢，不会排进一条已经死了
    // 的队列，也不会被下一条连接当成新音频收到
    *WS_TX.lock().unwrap_or_else(|e| e.into_inner()) = None;
    // B4：流式分片通道随连接拆——断线半截段此后迟到的分片 send 失败即弃，
    // 不会串到下一条连接被误当成新回复的整段 WAV
    *STREAM_TX.lock().unwrap_or_else(|e| e.into_inner()) = None;
    clear_stream_channels();
    match end {
        SessionEnd::Evicted => {
            // 互踢：置停 + 明确不重连（外层见 RUNNING=false 收摊）
            RUNNING.store(false, Ordering::SeqCst);
            log_voice("evicted：不重连");
            emit_ev(&app, "stopped", "");
            emit_st(&app, "未连接", false);
            false
        }
        SessionEnd::Stopped => {
            log_voice("user stop：Stop 已发出，会话收场");
            true
        }
        SessionEnd::PeerClosed => {
            log_voice("ws 对端关闭（可重连）");
            true
        }
        // 普通断开：不置 RUNNING（自动重连交外层循环；用户停已由 stop_session 置）
        SessionEnd::Failed(reason) => {
            log_voice(&format!("ws 断开（可重连）: {reason}"));
            if RUNNING.load(Ordering::SeqCst) {
                emit_ev(&app, "error", &format!("连接断开：{reason}"));
            }
            true
        }
    }
}

// ────────────────────────── 单元测试 ───────────────────────────

/// 动音频全局（RUNNING / AEC_ON / AEC_PROC / WS_TX）的测试串行跑——它们同进程并行，
/// 不串行会互相把对方的全局位拆掉。
#[cfg(test)]
static TEST_AUDIO_LOCK: Mutex<()> = Mutex::new(());

#[cfg(test)]
mod tests {
    use super::*;
    use webrtc_audio_processing::config::EchoCanceller;

    /// AEC3 冒烟（2026-11-10 验收：mock 帧喂入 APM 正常返回）：16k 单声道 10ms
    /// 帧，reverse（远端参考）与 capture 按各自节奏交替喂入 30 帧，断言每帧 Ok
    /// 且含回声帧被消回声修改。走 bundled C++（meson 构建），首跑编译较慢属预期。
    #[test]
    fn aec3_smoke_process_frames() {
        let proc = Processor::new(16000).expect("APM 初始化");
        proc.set_config(Config {
            echo_canceller: Some(EchoCanceller::default()), // Full AEC3 + 内建 delay estimator
            ..Default::default()
        });
        // 10ms @ 16k = 160 样本（APM 帧长硬约定）
        let n = proc.num_samples_per_frame();
        assert_eq!(n, 160);
        // render=余弦（模拟 TTS 远端参考）；capture=正弦人声 + 0.2×render 回声
        let render: Vec<f32> = (0..n).map(|i| ((i as f32) / 40.0).cos() * 0.4).collect();
        let capture: Vec<f32> = (0..n)
            .map(|i| ((i as f32) / 20.0).sin() * 0.3 + render[i] * 0.2)
            .collect();
        let mut out = capture.clone();
        for _ in 0..30 {
            let mut r = render.clone();
            proc.analyze_render_frame([&mut r]).expect("process_render");
            proc.process_capture_frame([&mut out]).expect("process_capture");
        }
        // 消回声生效：输出帧应明显偏离输入帧（回声分量被削弱）
        let delta: f32 = out.iter().zip(&capture).map(|(a, b)| (a - b).abs()).sum();
        assert!(delta > 0.05, "AEC 未修改含回声 capture 帧（delta={delta}）");
    }

    /// downmix 辅助：立体声交织 → 单声道平均（播放回调 render 参考链路用）
    #[test]
    fn downmix_interleaved_stereo() {
        let st = vec![0.2f32, -0.2, 0.4, 0.0];
        let mono = downmix_interleaved(&st, 2);
        assert_eq!(mono, vec![0.0, 0.2]);
    }

    /// 放槽前的格式转换（嘴跟随系统后，设备采样率/声道数逐段取当前设备的）：
    /// 同采样率立体声=每个样本复制到两个声道，值不变
    #[test]
    fn to_device_same_rate_duplicates_each_sample_per_channel() {
        let out = to_device(&[0.25f32, -0.5, 1.0], 48000, 48000, 2);
        assert_eq!(out, vec![0.25, 0.25, -0.5, -0.5, 1.0, 1.0]);
        assert_eq!(to_device(&[], 48000, 48000, 2).len(), 0);
    }

    /// 升采样 24k→48k：整数位是原样本，中间位是相邻两样本的线性插值，
    /// 末位沿用最后一个样本（不凭空多出静音）
    #[test]
    fn to_device_upsamples_by_linear_interpolation() {
        let out = to_device(&[0.0f32, 1.0, 0.0, -1.0], 24000, 48000, 1);
        assert_eq!(out, vec![0.0, 0.5, 1.0, 0.5, 0.0, -0.5, -1.0, -1.0]);
    }

    /// 非整数倍（44.1k→48k，蓝牙耳机常见）：时长不变——输出帧数≈输入样本数×采样率之比
    #[test]
    fn to_device_keeps_duration_across_rates_and_channels() {
        let n = 44100usize;   // 1 秒
        let src = vec![0.1f32; n];
        let out = to_device(&src, 44100, 48000, 2);
        let frames = out.len() / 2;
        assert!(frames as i64 - 48000 <= 1 && 48000 - frames as i64 <= 1, "frames={frames}");
        assert!(out.iter().all(|v| (v - 0.1).abs() < 1e-6));
    }

    // ── B4 流式下发：壳侧行为锁 ──

    fn pcm_i16_bytes(samples: &[i16]) -> Vec<u8> {
        samples.iter().flat_map(|s| s.to_le_bytes()).collect()
    }

    /// 分片边界连续：分片喂入与一次性喂入逐样本一致（24k→48k 立体声，
    /// 分片大小故意取非整步长——插值游标带分数跨片，最易错位）。
    /// 与 play_clip 的整段 to_device 同为线性插值，整段模式下两者等价。
    #[test]
    fn stream_resampler_chunked_matches_one_shot() {
        // 伪随机源（LCG，测试自足不引依赖）
        let mut st = 12345u64;
        let src_i16: Vec<i16> = (0..1000)
            .map(|_| {
                st = st.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407);
                ((st >> 33) as i64 - (1i64 << 31)) as i16
            })
            .collect();
        // 一次性喂入（含 flush 收尾）
        let mut one = StreamResampler::new(24000);
        one.push_pcm(&pcm_i16_bytes(&src_i16));
        let a = one.take_frames(48000, 2, true);
        assert!(!a.is_empty());
        // 分三片喂入（边界故意错开整数步长）
        let mut many = StreamResampler::new(24000);
        let mut b_all = Vec::new();
        for w in [0usize, 137, 666, src_i16.len()].windows(2) {
            many.push_pcm(&pcm_i16_bytes(&src_i16[w[0]..w[1]]));
            b_all.extend(many.take_frames(48000, 2, false));
        }
        b_all.extend(many.take_frames(48000, 2, true));
        assert_eq!(a.len(), b_all.len(), "分片与整段输出长度一致");
        assert_eq!(&a[..], &b_all[..], "分片与整段逐样本一致");
    }

    /// 槽位收口语义（B4 核心）：流式槽（open=true）播穿槽底=填静音不算完；
    /// END 收口（open=false）后播到槽底才该收——瞬时空槽绝不误判成段尾。
    #[test]
    fn slot_advance_done_only_after_end_marker() {
        let mut seg = SegSlot {
            data: vec![0.5, -0.5, 0.5], pos: 0, done: None,
            seq: 1, text: "t".into(), open: true,
        };
        let mut out = [0f32; 4];   // 一次回调 4 帧 > 3 样本：播穿槽底
        assert!(!slot_advance(&mut seg, &mut out), "流式槽播穿不算完");
        assert_eq!(out, [0.5, -0.5, 0.5, 0.0], "槽底填静音");
        seg.open = false;          // END 收口
        let mut out2 = [0f32; 1];
        assert!(slot_advance(&mut seg, &mut out2), "已收尾且在槽底 → 该收");
    }

    /// 迟到分片零残留：接收端被 play_stream 取走/打断丢弃后，分片 send
    /// 失败即弃（不落 WAV 解码、不进播放队列）。
    #[test]
    fn late_stream_chunks_drop_after_receiver_gone() {
        let (tx, rx) = std::sync::mpsc::channel::<StreamItem>();
        drop(rx);
        assert!(tx.send(StreamItem::Data(vec![1, 2])).is_err());
        assert!(tx.send(StreamItem::End(true)).is_err());
    }

    /// 裸 PCM 16bit LE 解码（i16 → [-1,1) 浮点）与预缓冲判据
    #[test]
    fn stream_resampler_push_pcm_and_buffered() {
        let mut rs = StreamResampler::new(24000);
        assert_eq!(rs.buffered(), 0);
        rs.push_pcm(&pcm_i16_bytes(&[0, 16384, -16384, 32767, -32768]));
        assert_eq!(rs.buffered(), 5);
        // 定点校验：±0.5、满幅
        let v = rs.take_frames(24000, 1, true);
        assert_eq!(v.len(), 5);
        assert_eq!(v[0], 0.0);
        assert!((v[1] - 0.5).abs() < 1e-6 && (v[2] + 0.5).abs() < 1e-6);
        assert!((v[3] - 32767.0 / 32768.0).abs() < 1e-6);
        assert!((v[4] + 1.0).abs() < 1e-6);
    }
}

#[cfg(test)]
mod echo_regression_tests {
    /// 断点测试（zhp 2026-11-10 研判路线）：受控环境验证"AEC3 本体+壳的喂法"
    /// 能不能把回声消掉。capture=纯回声（render 延迟复制，无近端人声）。
    /// 断言：收敛后残余能量 / 回声期望能量 < 0.10，否则喂法或用法有问题。
    use super::*;
    use webrtc_audio_processing::config::EchoCanceller;

    #[test]
    fn aec3_pure_echo_suppression() {
        std::env::set_var("DL_SHELL_ROOT", "/tmp/dl-test-logs"); // 不污染真实日志
        let proc = Processor::new(16000).expect("APM 初始化");
        proc.set_config(Config {
            echo_canceller: Some(EchoCanceller::Full { stream_delay_ms: None }),
            ..Default::default()
        });
        let n = proc.num_samples_per_frame();
        // render = 包络调制的伪语声（非纯音）
        let render_frame: Vec<f32> = (0..n).map(|i| {
            let t = i as f32 / 16000.0;
            0.5 * (2.0 * std::f32::consts::PI * 340.0 * t).sin()
                * (0.6 + 0.4 * (2.0 * std::f32::consts::PI * 3.0 * t).sin())
        }).collect();
        let delay_frames = 3usize; // 30ms 声学路径延迟
        let gain = 0.6f32;
        let frames = 300usize; // 3s 给足收敛
        let half = frames / 2;
        let mut hist: Vec<Vec<f32>> = Vec::new();
        let mut pre_tail = 0.0f64;   // 尾段喂进去的回声能量（消前）
        let mut post_tail = 0.0f64;  // 尾段消后残余能量
        for f in 0..frames {
            let mut r = render_frame.clone();
            proc.analyze_render_frame([&mut r]).expect("analyze");
            let echo: Vec<f32> = if f >= delay_frames {
                hist[f - delay_frames].iter().map(|v| v * gain).collect()
            } else {
                vec![0.0; n]
            };
            hist.push(r);
            let mut cap = echo.clone();
            let e_pre: f64 = cap.iter().map(|v| (*v as f64) * (*v as f64)).sum();
            proc.process_capture_frame([&mut cap]).expect("process");
            let e_post: f64 = cap.iter().map(|v| (*v as f64) * (*v as f64)).sum();
            if f >= half {
                pre_tail += e_pre;
                post_tail += e_post;
            }
        }
        let ratio = post_tail / pre_tail.max(1e-12);
        println!("纯回声断点：尾段残余/回声 = {ratio:.4}");
        assert!(ratio < 0.10,
            "AEC3 纯回声未消净：残余比 {ratio:.4}（>=0.10 = 喂法或 AEC3 用法有问题）");
    }

    /// 断点测试②（复刻运行时拓扑）：mic_thread_aec 的真实结构——全局挂牌
    /// （AEC_ON）+ render/capture 双线程各自检查退出条件 + 模拟播放
    /// 回调按 10ms 节拍推 48k 样本。跑 6s 后判 render 线程死活：
    /// 活 = 队列被持续消费（dropped≈0）；死 = 队列顶满 1s CAP 后 dropped 疯涨。
    /// 复现壳内"render 零统计零异常"死法 → 在此受控环境里二分定位。
    #[test]
    fn aec3_runtime_topology_render_thread_alive() {
        let _serial = TEST_AUDIO_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        // —— 复刻 mic_thread_aec 挂牌顺序（开聆听时没有消回声器，见 aec_render_thread）——
        aec_mouth_retire();
        AEC_ON.store(true, Ordering::SeqCst);
        // 播放率未知兜底路径（与壳 10:09/10:24 两会话一致）
        let out_rate = {
            let r = AEC_RENDER_RATE.load(Ordering::Relaxed);
            if r == 0 { 48000 } else { r as u32 }
        };
        RUNNING.store(true, Ordering::SeqCst);
        let render = std::thread::spawn(move || aec_render_thread(out_rate));
        // capture 线程：收端留在本地（不 ws）；采集生产者按 10ms 推 48k 回声
        let (tx, _rx_keepalive) = tokio::sync::mpsc::unbounded_channel::<OutMsg>();
        let capture = std::thread::spawn(move || {
            aec_capture_thread(48000, move |item| tx.send(item).is_ok())
        });
        // 模拟播放回调：10ms 一拍、每拍 480 样本（48k 设备率），恒定入队含静音拍。
        // 凭嘴的编号入队（与 open_sink 的回调同走 aec_ref_push）
        let mouth = AEC_MOUTH_SEQ.fetch_add(1, Ordering::SeqCst) + 1;
        aec_mouth_arrive(mouth);
        let stop_prod = Arc::new(std::sync::atomic::AtomicBool::new(false));
        let stop2 = stop_prod.clone();
        let prod = std::thread::spawn(move || {
            let mut phase = 0.0f32;
            while !stop2.load(Ordering::SeqCst) {
                let mut mono = Vec::with_capacity(480);
                for _ in 0..480 {
                    phase += 2.0 * std::f32::consts::PI * 340.0 / 48000.0;
                    mono.push(0.4 * phase.sin());
                }
                aec_ref_push(mouth, 48000, &mono);
                std::thread::sleep(Duration::from_millis(10));
            }
        });
        // 采集生产者：与 render 同源延迟复制（纯回声），48k 10ms 节拍
        let stop_cap = Arc::new(std::sync::atomic::AtomicBool::new(false));
        let stop3 = stop_cap.clone();
        let echo_src: std::sync::Mutex<Vec<f32>> = std::sync::Mutex::new(Vec::new());
        let echo_src = Arc::new(echo_src);
        let es2 = echo_src.clone();
        let prod_cap = std::thread::spawn(move || {
            let mut phase = 0.0f32;
            while !stop3.load(Ordering::SeqCst) {
                let mut src = es2.lock().unwrap();
                let mut echo = Vec::with_capacity(480);
                for _ in 0..480 {
                    phase += 2.0 * std::f32::consts::PI * 340.0 / 48000.0;
                    let s = 0.4 * phase.sin();
                    src.push(s);
                }
                // 取 3 帧前（30ms 声学路径延迟）的样本做回声
                if src.len() >= 480 * 4 {
                    echo.extend(src.drain(..480).map(|v| v * 0.6));
                }
                drop(src);
                let mut pend = aec_lock(&AEC_CAPTURE_PENDING);
                pend.extend_from_slice(&echo);
                std::thread::sleep(Duration::from_millis(10));
            }
        });
        // ── 字段死亡序列回归锁定（2026-11-10 越界死）：启动毛刺——先只喂 32 个
        // 样本（旧代码：门槛只查 +3，插值到 index 33 即 panic，render 出生即死），
        // 停 50ms 再进正常 10ms 节拍。修复后 render 必须存活且零丢弃。
        {
            let mut pend = aec_lock(&AEC_RENDER_PENDING);
            pend.extend_from_slice(&[0.3f32; 32]);
        }
        std::thread::sleep(Duration::from_millis(50));
        // 跑 6s 后判死活：render 活 = dropped≈0；死 = dropped 疯涨
        std::thread::sleep(Duration::from_secs(6));
        let dropped = AEC_RENDER_DROPPED.load(Ordering::Relaxed);
        let qlen = aec_lock(&AEC_RENDER_PENDING).len();
        stop_prod.store(true, Ordering::SeqCst);
        stop_cap.store(true, Ordering::SeqCst);
        aec_mouth_retire();
        AEC_ON.store(false, Ordering::SeqCst);
        RUNNING.store(false, Ordering::SeqCst);
        let _ = render.join();
        let _ = capture.join();
        let _ = prod.join();
        let _ = prod_cap.join();
        println!("拓扑测试：6s dropped={dropped} 队列余={qlen}（dropped≈0=render 活；>10 万=死）");
        assert!(dropped < 5000,
            "render 线程在运行时拓扑中死亡：6s 丢弃 {dropped} 样本（队列顶满后疯涨）");
    }

    /// 参考只认当前的嘴（aec_ref_push）：没有嘴、还没挂牌的新嘴、已经不是当前的那张
    /// （换设备后在飞的旧回调），一概不收；闭嘴/换嘴时队列清空。
    #[test]
    fn reference_push_only_from_the_current_mouth() {
        let _serial = TEST_AUDIO_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        std::env::set_var("DL_SHELL_ROOT", "/tmp/dl-test-logs"); // 不污染真实日志
        aec_mouth_retire();
        aec_ref_push(1, 48000, &[0.5, 0.5]); // 没有嘴
        assert!(aec_lock(&AEC_RENDER_PENDING).is_empty(), "没有嘴不该收参考");
        let mouth = AEC_MOUTH_SEQ.fetch_add(1, Ordering::SeqCst) + 1;
        aec_ref_push(mouth, 48000, &[0.1]); // 建了流、还没跑起来（还没挂牌）
        assert!(aec_lock(&AEC_RENDER_PENDING).is_empty(), "还没挂牌的嘴不该收参考");
        aec_mouth_arrive(mouth);
        aec_ref_push(mouth, 48000, &[0.1, 0.2]);
        assert_eq!(*aec_lock(&AEC_RENDER_PENDING), vec![0.1, 0.2], "当前的嘴：照收");
        aec_ref_push(mouth + 1, 48000, &[9.0]); // 别的嘴（换设备后在飞的旧回调）
        assert_eq!(*aec_lock(&AEC_RENDER_PENDING), vec![0.1, 0.2], "不是当前的嘴：不收");
        aec_mouth_retire();
        assert!(aec_lock(&AEC_RENDER_PENDING).is_empty(), "闭嘴/换嘴：参考队列清空");
    }

    /// 伪语声发生器（状态=噪声种子与低通记忆）：48k 低通噪声 × 音节包络，经线程
    /// 3 取 1 进 16k（混叠后偏宽带的噪声语声）。选它是有意的：这种信号上「新建但
    /// 不预喂静音」的消回声器整句卡在 17dB（实测），预喂后头 0.4s 就消 60dB——
    /// 预喂那一刀有没有，这个测试量得出来。纯周期信号不行（延迟估计会认错延迟）。
    struct SpeechGen {
        state: u64,
        lp: f32,
    }

    impl SpeechGen {
        fn new(seed: u64) -> Self {
            SpeechGen {
                state: seed.wrapping_mul(0x9E37_79B9_7F4A_7C15) | 1,
                lp: 0.0,
            }
        }

        fn next(&mut self, t: f64) -> f32 {
            self.state = self
                .state
                .wrapping_mul(6364136223846793005)
                .wrapping_add(1442695040888963407);
            let white = ((self.state >> 33) as f32 / 2147483648.0) * 2.0 - 1.0;
            self.lp += 0.35 * (white - self.lp); // 一阶低通：频谱像人声，偏低频
            let syll = 0.45 + 0.55 * (std::f64::consts::TAU * 3.3 * t).sin().abs();
            0.2 * syll as f32 * self.lp
        }
    }

    /// 断点测试③（2026-12-12 回声案）：消回声器跟着嘴生灭——张嘴不冷启动。
    /// 真实 render/capture 双线程 + 生产同款节拍（48k 播放率 / 48k 采集），嘴的
    /// 开合走生产同一套函数（open_sink / player_thread 里的那几个），四幕：
    ///   开场嘴闭 1s（刚开聆听，小满还没开口）→ 张嘴说第一句 2.5s → 闭嘴 2s
    ///   （播放流不存在，麦克风里只有底噪）→ 再张嘴说另一句 3.5s。
    /// 量两句回声各消掉多少 dB：头 0.12~0.48s 对本句后段。
    /// 改前（消回声器开聆听时建、整段共用，嘴闭期没有参考）：它整段时间在挨饿，
    /// AEC3 把延迟估计磨到 0，张嘴后头 0.4 秒自己的播报原样漏进麦克风（线上留底：
    /// 被转写成「智能」、把自己的嘴打断）。
    #[test]
    fn aec3_canceller_is_born_with_the_mouth() {
        let _serial = TEST_AUDIO_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        std::env::set_var("DL_SHELL_ROOT", "/tmp/dl-test-logs"); // 不污染真实日志
        // —— 与 mic_thread_aec 同序挂牌：开聆听时没有消回声器 ——
        aec_mouth_retire();
        aec_lock(&AEC_CAPTURE_PENDING).clear();
        AEC_RENDER_RATE.store(48000, Ordering::Relaxed);
        AEC_ON.store(true, Ordering::SeqCst);
        RUNNING.store(true, Ordering::SeqCst);
        let render = std::thread::spawn(|| aec_render_thread(48000));
        // 收端：capture 线程交出的每个上行块记能量（i16 域）。上行块=一个 10ms
        // 处理帧（线程里 out16 是单帧缓冲，chunks(640) 实际切出 160 样本）。
        // 块按序到达、不丢，块 b = 第 b 拍，直接按序对回节拍号
        let blocks: Arc<std::sync::Mutex<Vec<f64>>> = Arc::new(std::sync::Mutex::new(Vec::new()));
        let blocks_c = blocks.clone();
        let capture = std::thread::spawn(move || {
            aec_capture_thread(48000, move |item| {
                if let OutMsg::Pcm { bytes, .. } = &item {
                    let e: f64 = bytes
                        .chunks_exact(2)
                        .map(|b| {
                            let v = i16::from_le_bytes([b[0], b[1]]) as f64 / 32768.0;
                            v * v
                        })
                        .sum();
                    blocks_c.lock().unwrap_or_else(|e| e.into_inner()).push(e);
                }
                true
            })
        });

        // —— 信号与时钟：测试线程同一拍推进两条队列（互不漂移）——
        const TICK: usize = 480;     // 48k × 10ms，与生产回调节拍同量级
        const ECHO_DELAY: usize = 7; // 回声路径 7 拍（70ms）
        const ECHO_GAIN: f32 = 0.32;
        const NOISE: f32 = 4e-5;     // 麦克风底噪
        let (n_pre, n_conv, n_idle, n_res) = (100usize, 250usize, 200usize, 350usize);
        let s0 = n_pre;                  // 第一句开口的那一拍
        let e0 = s0 + n_conv;            // 闭嘴的那一拍
        let c0 = e0 + n_idle;            // 再张嘴的那一拍
        let total = c0 + n_res;
        // 这一拍播放流在不在（在=有回调推参考）/ 是不是在出声（第一句末尾留 0.2s
        // 静音=一段播完、嘴还开着）
        let mouth = |t: usize| (t >= s0 && t < e0) || t >= c0;
        let voiced = |t: usize| (t >= s0 && t < e0 - 20) || t >= c0;
        // 每拍的回声能量（16k 域：capture 线程每 3 个样本取 1，这里按同口径数）
        let pre: Arc<std::sync::Mutex<Vec<f64>>> = Arc::new(std::sync::Mutex::new(vec![0.0; total]));
        let pre_p = pre.clone();
        let mut ring = vec![0.0f32; ECHO_DELAY * TICK];
        let mut ri = 0usize;
        let mut rng_state = 0x2545F4914F6CDD1Du64; // 麦克风底噪
        let (mut gen1, mut gen3) = (SpeechGen::new(1), SpeechGen::new(77)); // 两句内容不同
        // 消回声器的生灭留证：闭嘴期两处抓「该没有」，两句说到一半各抓「该有一个」
        let mut closed_has_canceller = false;
        let mut idle_queue_leftover = 0usize;
        let mut proc1: Option<Arc<Processor>> = None;
        let mut proc2: Option<Arc<Processor>> = None;
        let mut cur_mouth = 0u64;
        let mut next = std::time::Instant::now();
        for t in 0..total {
            // 嘴的开关，与生产同序。张嘴=open_sink：旧嘴退役再挂新牌；闭嘴=player_thread
            if t == s0 || t == c0 {
                cur_mouth = AEC_MOUTH_SEQ.fetch_add(1, Ordering::SeqCst) + 1;
                aec_mouth_retire();
                aec_mouth_arrive(cur_mouth);
            }
            if t == e0 {
                aec_mouth_retire();
                cur_mouth = 0;
            }
            if t == s0 - 1 || t == c0 - 1 {
                closed_has_canceller |= aec_current().is_some();
            }
            if t == c0 - 1 {
                idle_queue_leftover = aec_lock(&AEC_RENDER_PENDING).len();
            }
            if t == s0 + 40 {
                proc1 = aec_current();
            }
            if t == c0 + 40 {
                proc2 = aec_current();
            }
            let first = t >= s0 && t < e0;
            let local_t = (if first { t - s0 } else { t.saturating_sub(c0) }) as f64 * 0.01;
            let gen: &mut SpeechGen = if first { &mut gen1 } else { &mut gen3 };
            let mut push_far = [0.0f32; TICK];
            let mut mic = [0.0f32; TICK];
            let mut e_pre = 0.0f64;
            for (k, m) in mic.iter_mut().enumerate() {
                let s = if voiced(t) { gen.next(local_t + k as f64 / 48000.0) } else { 0.0 };
                let d = ring[ri];
                ring[ri] = s;
                ri = (ri + 1) % ring.len();
                rng_state = rng_state
                    .wrapping_mul(6364136223846793005)
                    .wrapping_add(1442695040888963407);
                let v = d * ECHO_GAIN + NOISE * (((rng_state >> 33) as f32 / 2147483648.0) * 2.0 - 1.0);
                *m = v;
                if mouth(t) {
                    push_far[k] = s;
                }
                if k % 3 == 0 {
                    e_pre += (v as f64) * (v as f64);
                }
            }
            pre_p.lock().unwrap_or_else(|e| e.into_inner())[t] = e_pre;
            aec_lock(&AEC_CAPTURE_PENDING).extend_from_slice(&mic);
            // 播放回调入队参考：嘴闭着=播放流不存在，没有回调
            if mouth(t) {
                aec_ref_push(cur_mouth, 48000, &push_far);
            }
            next += Duration::from_millis(10);
            std::thread::sleep(next.saturating_duration_since(std::time::Instant::now()));
        }
        std::thread::sleep(Duration::from_millis(200)); // 让尾巴处理完
        aec_mouth_retire();
        AEC_ON.store(false, Ordering::SeqCst);
        RUNNING.store(false, Ordering::SeqCst);
        let _ = render.join();
        let _ = capture.join();

        // —— 生灭 ——
        assert!(!closed_has_canceller,
            "嘴闭着（刚开聆听还没开口 / 闭嘴期）却有消回声器：它正没有参考可喂");
        assert_eq!(idle_queue_leftover, 0, "闭嘴后参考队列里还留着上一张嘴的东西");
        let (p1, p2) = (proc1.expect("第一句说到一半，消回声器该出生了"),
                        proc2.expect("第二句说到一半，消回声器该出生了"));
        assert!(!Arc::ptr_eq(&p1, &p2),
            "换了嘴却还在用上一张嘴的消回声器（它学的是旧的回声路径）");
        assert!(aec_current().is_none() && aec_lock(&AEC_RENDER_PENDING).is_empty(),
            "闭嘴后消回声器该退、参考队列该空");

        // —— 回声消得干不干净 ——
        let blocks = blocks.lock().unwrap_or_else(|e| e.into_inner()).clone();
        let pre = pre.lock().unwrap_or_else(|e| e.into_inner()).clone();
        assert!(blocks.len() + 2 >= total,
            "收端只收到 {} 个块（应≈{}）：采集线程没跑全，测试自身没成立",
            blocks.len(), total);
        // 消了多少 dB：区间内 回声能量 / 处理后残余能量
        let erle = |from: usize, to: usize| -> f64 {
            let e_pre: f64 = pre[from..to].iter().sum();
            let e_post: f64 = blocks[from..to].iter().sum();
            10.0 * (e_pre / e_post.max(1e-20)).log10()
        };
        // 头段取 0.12~0.40s：回声从 0.07s 起到，留一点线程抖动
        let first_head = erle(s0 + 12, s0 + 40);
        let first_steady = erle(s0 + 150, s0 + 228); // 第一句后段（还没进结尾静音）
        let head = erle(c0 + 12, c0 + 40);
        let steady = erle(c0 + 150, c0 + 340);
        println!("会话首句：头 0.12~0.40s 消 {first_head:.1} dB，后段 {first_steady:.1} dB");
        println!("闭嘴 {n_idle} 拍后再张嘴：头 0.12~0.40s 消 {head:.1} dB，后段 {steady:.1} dB");
        for (name, base, n) in [("第一句", s0, n_conv), ("第二句", c0, n_res)] {
            let trace: Vec<String> = (0..n / 40)
                .map(|w| format!("{:.1}", erle(base + w * 40, base + (w + 1) * 40)))
                .collect();
            println!("  {name}逐 0.4s：{}", trace.join(" "));
        }
        // 稳态不如预期时给出定位线索：逐 0.1s 的 回声→残余（dBFS）与消声
        if first_steady < 50.0 || steady < 50.0 {
            for (name, base, n) in [("第一句", s0, n_conv), ("第二句", c0, n_res)] {
                let trace: Vec<String> = (0..n / 10)
                    .filter(|w| base + w * 10 + 10 <= blocks.len())
                    .map(|w| {
                        let p: f64 = pre[base + w * 10..base + w * 10 + 10].iter().sum::<f64>() / 10.0;
                        let q: f64 = blocks[base + w * 10..base + w * 10 + 10].iter().sum::<f64>() / 10.0;
                        format!("{:.0}→{:.0}", 10.0 * p.max(1e-30).log10(), 10.0 * q.max(1e-30).log10())
                    })
                    .collect();
                println!("  {name}逐 0.1s 回声→残余 dBFS：{}", trace.join(" "));
            }
        }
        assert!(first_steady >= 30.0 && steady >= 30.0,
            "稳态都只消了 第一句 {first_steady:.1} / 第二句 {steady:.1} dB：拓扑本身没收敛，\
             先查喂法/线程，这个测试的结论不成立");
        // 「没有冷启动」的判据=头一段与同一句的后段一样消得净（留 10dB 余量给线程
        // 抖动）。改前：挨饿的消回声器张嘴后头 0.4s 只消十来 dB、后段六十多 dB；
        // 新建但不预喂静音：这句信号上整句卡在 17dB 左右（稳态那一条就拦住）。
        assert!(first_head >= first_steady - 10.0,
            "会话刚启动的第一句，头 0.12~0.40s 回声只消了 {first_head:.1} dB\
             （后段 {first_steady:.1} dB）= 冷启动：嘴闭期消回声器没有参考可喂（2026-12-12 回声案）");
        assert!(head >= steady - 10.0,
            "嘴闭了一会儿再张嘴，头 0.12~0.40s 回声只消了 {head:.1} dB（后段 {steady:.1} dB）\
             = 冷启动整段漏：嘴闭期消回声器没有参考可喂（2026-12-12 回声案）");
    }

    /// 空打断不冒充打断位置（2026-12-25 自动静默不触发根治）：段播完后槽已
    /// 空，背景音连发的 stop_tts 只该清空气槽——不能拿 last_seg 的旧段号上行
    /// playback_stopped_at（seq=68 三十多条刷屏的根源）；槽里真有段在播时照常
    /// 上行。PLAY 是进程级单例，本测试独占初始化（无其他测试动它）。
    #[test]
    fn play_interrupt_uplinks_only_when_slot_holds_a_segment() {
        let _serial = TEST_AUDIO_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel::<OutMsg>();
        *WS_TX.lock().unwrap_or_else(|e| e.into_inner()) = Some(tx);

        let shared = PlayShared {
            slot: std::sync::Mutex::new(None),
            // 旧段还挂在 last_seg（播完不清的旧病）：空打断必须拿不出它
            last_seg: std::sync::Mutex::new((68, "已播完的旧段".to_string())),
            abort: std::sync::atomic::AtomicU64::new(0),
        };
        assert!(PLAY.set(shared).is_ok(), "PLAY 只能本测试独占初始化");

        play_interrupt();   // 空槽 + 陈年 last_seg=68：不该上行
        assert!(rx.try_recv().is_err(), "空槽的 stop_tts 不该上行 playback_stopped_at");

        // 槽里真有段在播（放槽时 last_seg 同步挂上，与真实流一致）：照常上行
        {
            let p = PLAY.get().unwrap();
            *p.slot.lock().unwrap() = Some(SegSlot {
                data: vec![0.0; 480], pos: 10, done: None, seq: 68,
                text: "正在播的这句".to_string(), open: false,
            });
            *p.last_seg.lock().unwrap() = (68, "正在播的这句".to_string());
        }
        play_interrupt();
        let got = rx.try_recv().expect("播中打断该上行 playback_stopped_at");
        let OutMsg::Json(s) = got else { panic!("只该有控制帧: {got:?}") };
        let v: serde_json::Value = serde_json::from_str(&s).unwrap();
        assert_eq!(v["type"], "playback_stopped_at");
        assert_eq!(v["seq"], 68);
        assert_eq!(v["text"], "正在播的这句");

        *WS_TX.lock().unwrap_or_else(|e| e.into_inner()) = None;
    }
}

#[cfg(test)]
mod uplink_tests {
    //! 麦克风与连接解耦的行为锁（2026-12-07「明显回声」定案）。不碰音频设备：
    //! 采集线程的出口用闭包注入，连接用本地通道模拟。
    use super::*;
    use tokio::sync::mpsc::{unbounded_channel, UnboundedReceiver, UnboundedSender};

    /// 模拟「当前连接」：可以随时撤下、换新——对应 run_session 连上时登记、收场时撤下
    #[derive(Clone, Default)]
    struct Link(Arc<Mutex<Option<UnboundedSender<OutMsg>>>>);

    impl Link {
        fn sink(self) -> impl FnMut(OutMsg) -> bool {
            move |item| match self.0.lock().unwrap().as_ref() {
                Some(tx) => tx.send(item).is_ok(),
                None => false,
            }
        }
    }

    /// 登记 / 撤下「当前连接」。只在这把锁里改槽位，不跨着 uplink_send 持有它
    /// （同一把锁不可重入，持着再调就是死锁）。
    fn set_slot(tx: Option<UnboundedSender<OutMsg>>) {
        *WS_TX.lock().unwrap_or_else(|e| e.into_inner()) = tx;
    }

    fn frames(rx: &mut UnboundedReceiver<OutMsg>) -> usize {
        let mut n = 0;
        while let Ok(item) = rx.try_recv() {
            assert!(matches!(item, OutMsg::Pcm { .. }), "只该有麦克风帧");
            n += 1;
        }
        n
    }

    /// 出口只认「当前连接」：没连接=丢；换了连接=新的收；旧连接死了=发不出去，
    /// 也不会留在任何队列里等下一条连接。
    #[test]
    fn uplink_follows_the_current_connection_only() {
        let _serial = TEST_AUDIO_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        set_slot(None);
        assert!(!uplink_send(OutMsg::pcm(vec![1; 4])), "没连接应当丢弃");

        let (t1, mut r1) = unbounded_channel::<OutMsg>();
        set_slot(Some(t1.clone()));
        assert!(uplink_send(OutMsg::pcm(vec![2; 4])));
        assert_eq!(frames(&mut r1), 1);

        // 重连：登记新连接。此后帧只去新连接
        let (t2, mut r2) = unbounded_channel::<OutMsg>();
        set_slot(Some(t2));
        assert!(uplink_send(OutMsg::pcm(vec![3; 4])));
        assert_eq!(frames(&mut r2), 1, "新连接收到帧");
        assert_eq!(frames(&mut r1), 0, "旧连接不再收到帧");

        // 旧连接已收场（接收端没了）而出口还指着它：发不出去就是丢，不排队
        drop(r1);
        set_slot(Some(t1));
        assert!(!uplink_send(OutMsg::pcm(vec![4; 4])), "死连接应当丢弃");

        set_slot(None);
    }

    /// 真硬件验证（要麦克风设备，默认不跑：`cargo test --ignored -- --nocapture`）。
    /// A 段只打印：裸 cpal `Stream` 在按名字选的设备上 drop 之后，采集回调还跑不跑
    /// （跑=cpal 0.15.3 的引用环实锤，也是 2026-12-07 之前「停聆听再开就多一路」的病根）。
    /// B 段断言：`MicStream` drop 之后回调必须停。
    #[test]
    #[ignore = "需要麦克风设备"]
    fn mic_stream_really_stops_on_drop() {
        let host = cpal::default_host();
        let dev = pick_input(&host).expect("输入设备");
        let supported = dev.default_input_config().expect("输入配置");
        let mut cfg: cpal::StreamConfig = supported.config();
        cfg.channels = 1;
        let rate = cfg.sample_rate.0 as usize;
        fn counter(c: Arc<AtomicUsize>) -> impl FnMut(&[f32], &cpal::InputCallbackInfo) + Send + 'static {
            move |d: &[f32], _| {
                c.fetch_add(d.len(), Ordering::Relaxed);
            }
        }
        let quiet = |c: &AtomicUsize| -> usize {
            std::thread::sleep(Duration::from_millis(400));
            let a = c.load(Ordering::Relaxed);
            std::thread::sleep(Duration::from_millis(400));
            c.load(Ordering::Relaxed).saturating_sub(a)
        };

        let raw = Arc::new(AtomicUsize::new(0));
        {
            let s = dev.build_input_stream(&cfg, counter(raw.clone()), |_| {}, None).expect("建裸流");
            s.play().expect("启动裸流");
        } // 裸 Stream 在此 drop
        let raw_after = quiet(&raw);
        println!("裸 Stream drop 之后 0.4 秒内回调样本数 = {raw_after}（设备率≈{rate}；>0 = drop 停不掉采集）");

        let mine = Arc::new(AtomicUsize::new(0));
        {
            let s = MicStream(dev.build_input_stream(&cfg, counter(mine.clone()), |_| {}, None).expect("建流"));
            s.0.play().expect("启动");
            std::thread::sleep(Duration::from_millis(300));
        } // MicStream 在此 drop：显式 pause
        assert!(quiet(&mine) == 0, "MicStream drop 之后采集回调还在跑");
    }

    /// 采集线程跨一次「断开→重连」不重启：断开期间不出帧也不退，连上后音频立刻
    /// 接到新连接，且新连接一帧积压都没有（旧实现=新连接自己重建采集链）。
    #[test]
    fn capture_thread_outlives_a_reconnect() {
        std::env::set_var("DL_SHELL_ROOT", "/tmp/dl-test-logs"); // 不污染真实日志
        let _serial = TEST_AUDIO_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        RUNNING.store(true, Ordering::SeqCst);
        AEC_ON.store(true, Ordering::SeqCst);
        aec_mouth_retire(); // 嘴闭着起步：这一段只验帧流，不验消回声
        aec_lock(&AEC_CAPTURE_PENDING).clear();
        MIC_SENT.store(0, Ordering::SeqCst); // 全局累计值，别的测试留过底

        let link = Link::default(); // 一开始就没连接
        let capture = {
            let sink = link.clone().sink();
            std::thread::spawn(move || aec_capture_thread(48000, sink))
        };
        // 采集生产者：48k 静音，10ms 一拍（与设备回调同节奏）
        let stop_prod = Arc::new(std::sync::atomic::AtomicBool::new(false));
        let stop2 = stop_prod.clone();
        let prod = std::thread::spawn(move || {
            while !stop2.load(Ordering::SeqCst) {
                aec_lock(&AEC_CAPTURE_PENDING).extend(std::iter::repeat(0.0f32).take(480));
                std::thread::sleep(Duration::from_millis(10));
            }
        });

        // 断开 300ms：线程活着，一帧都没发出去
        std::thread::sleep(Duration::from_millis(300));
        assert!(!capture.is_finished(), "没连接不是退出理由");
        assert_eq!(MIC_SENT.load(Ordering::Relaxed), 0, "没连接不该发出任何字节");

        // 连上：帧立刻有
        let (t1, mut r1) = unbounded_channel::<OutMsg>();
        *link.0.lock().unwrap() = Some(t1);
        std::thread::sleep(Duration::from_millis(300));
        let got1 = frames(&mut r1);
        assert!(got1 >= 10, "连上后应有帧（10ms 一帧，300ms 至少 10 帧），实得 {got1}");

        // 重连：换一条连接，采集线程还是那一个
        *link.0.lock().unwrap() = None;
        drop(r1);
        std::thread::sleep(Duration::from_millis(100));
        let (t2, mut r2) = unbounded_channel::<OutMsg>();
        *link.0.lock().unwrap() = Some(t2);
        std::thread::sleep(Duration::from_millis(300));
        assert!(!capture.is_finished(), "重连不该让采集线程退出");
        let got2 = frames(&mut r2);
        assert!(got2 >= 10, "新连接应持续收到帧，实得 {got2}");
        assert!(got2 <= 60, "新连接不该先收到断开期间攒下的旧帧，实得 {got2}");

        // 用户停聆听：线程自己收场
        stop_prod.store(true, Ordering::SeqCst);
        RUNNING.store(false, Ordering::SeqCst);
        AEC_ON.store(false, Ordering::SeqCst);
        for _ in 0..100 {
            if capture.is_finished() {
                break;
            }
            std::thread::sleep(Duration::from_millis(20));
        }
        assert!(capture.is_finished(), "聆听结束后采集线程应收场");
        let _ = prod.join();
    }
}

#[cfg(test)]
mod session_loop_tests {
    //! 会话循环的行为锁（2026-12-06 上行攒批定谳）。内存里建一条真 WS——
    //! tokio::io::duplex 一端当壳、一端当引擎——不碰全局、不碰音频设备。
    use super::*;
    use tokio::io::duplex;

    /// 下行安静时，上行从入队到引擎端读到的时限。旧循环（读下行带 1s 超时）
    /// 稳定超过 1s；这里卡在它的一半。
    const PROMPT: Duration = Duration::from_millis(500);
    /// 防挂死：循环没收场时的兜底等待
    const HANG: Duration = Duration::from_secs(10);

    type Ws = WebSocketStream<tokio::io::DuplexStream>;
    type Ledger<T> = Arc<Mutex<Vec<T>>>;

    async fn paired(buf: usize) -> (Ws, Ws) {
        let (shell_io, engine_io) = duplex(buf);
        let (shell, engine) = tokio::join!(
            tokio_tungstenite::client_async("ws://127.0.0.1/internal/voice/ws", shell_io),
            tokio_tungstenite::accept_async(engine_io),
        );
        (shell.expect("壳端握手").0, engine.expect("引擎端握手"))
    }

    /// 起一条会话循环。下行只记账（text:<原文> / bin:<字节数>），文本带 evicted
    /// 报接管；麦克风帧的滞留另记一本。跑完把壳端连接交还调用方做收尾。
    fn spawn_loop(
        shell: Ws,
        uplink: tokio::sync::mpsc::UnboundedReceiver<OutMsg>,
        seen: Ledger<String>,
        lags: Ledger<Duration>,
    ) -> tokio::task::JoinHandle<(SessionEnd, Ws)> {
        tokio::spawn(async move {
            let mut shell = shell;
            let mut uplink = uplink;
            let end = session_loop(
                &mut shell,
                &mut uplink,
                |msg| {
                    let seen = seen.clone();
                    async move {
                        match &msg {
                            Message::Text(t) => {
                                seen.lock().unwrap().push(format!("text:{t}"));
                                if t.contains("evicted") { Downflow::Evict } else { Downflow::Continue }
                            }
                            Message::Binary(b) => {
                                seen.lock().unwrap().push(format!("bin:{}", b.len()));
                                Downflow::Continue
                            }
                            other => {
                                seen.lock().unwrap().push(format!("{other:?}"));
                                Downflow::Continue
                            }
                        }
                    }
                },
                |lag| lags.lock().unwrap().push(lag),
            )
            .await;
            (end, shell)
        })
    }

    async fn wait_for<T>(mut pred: impl FnMut() -> Option<T>) -> T {
        loop {
            if let Some(v) = pred() {
                return v;
            }
            tokio::task::yield_now().await;
        }
    }

    /// 等循环跑到稳态（停在「等下一件事」上）：引擎发一条下行探针，处理方记到账
    /// 才算。不然入队的上行可能正好撞上循环头一次冲刷，量的不是稳态。
    async fn settle(engine: &mut Ws, seen: &Ledger<String>) {
        engine.send(Message::Text("ready?".into())).await.expect("引擎端发探针");
        tokio::time::timeout(HANG, wait_for(|| {
            seen.lock().unwrap().iter().any(|m| m == "text:ready?").then_some(())
        }))
        .await
        .expect("循环没起来（探针下行没人处理）");
    }

    /// 引擎端逐条读到 Close 为止
    async fn read_until_close(engine: &mut Ws) -> Vec<Message> {
        let mut got = Vec::new();
        loop {
            let msg = tokio::time::timeout(HANG, engine.next())
                .await.expect("引擎端等不到后续帧").expect("连接在").expect("读成功");
            let closing = matches!(msg, Message::Close(_));
            got.push(msg);
            if closing {
                return got;
            }
        }
    }

    /// 核心行为：下行安静（小满播报中、没人说话……引擎不发东西）时上行照样立刻
    /// 出去。旧循环在这一步要等满 1s 读超时——麦克风音频因此一秒一批。
    #[tokio::test]
    async fn uplink_goes_out_while_downlink_is_quiet() {
        let (shell, mut engine) = paired(1 << 16).await;
        let (tx, uplink) = tokio::sync::mpsc::unbounded_channel::<OutMsg>();
        let seen: Ledger<String> = Arc::default();
        let lags: Ledger<Duration> = Arc::default();
        let looper = spawn_loop(shell, uplink, seen.clone(), lags);
        settle(&mut engine, &seen).await;

        let t0 = std::time::Instant::now();
        tx.send(OutMsg::pcm(vec![1, 2, 3, 4])).expect("上行通道在");
        let got = tokio::time::timeout(HANG, engine.next())
            .await.expect("上行没发出去").expect("连接在").expect("读成功");
        let waited = t0.elapsed();
        assert_eq!(got, Message::Binary(vec![1, 2, 3, 4]));
        assert!(waited < PROMPT, "麦克风帧在壳里滞留了 {waited:?}：下行安静不该拖住上行");

        // 控制帧走同一条队：播放起止 / 打断位置上报也是到了就发
        tx.send(OutMsg::Json(r#"{"type":"tts_playback","state":"end"}"#.into()))
            .expect("上行通道在");
        let got = tokio::time::timeout(PROMPT, engine.next())
            .await.expect("控制帧没立刻发出").expect("连接在").expect("读成功");
        assert_eq!(got, Message::Text(r#"{"type":"tts_playback","state":"end"}"#.into()));

        // 收场：引擎关连接
        engine.send(Message::Close(None)).await.expect("引擎发 Close");
        let (end, _) = tokio::time::timeout(HANG, looper)
            .await.expect("引擎关闭没让循环收场").expect("循环任务不崩");
        assert_eq!(end, SessionEnd::PeerClosed);
    }

    /// 用户停：Stop 是最后一条上行——排它前面的照发、排它后面的不再发，发出即收场。
    #[tokio::test]
    async fn stop_is_the_last_frame_and_ends_the_session() {
        let (shell, mut engine) = paired(1 << 16).await;
        let (tx, uplink) = tokio::sync::mpsc::unbounded_channel::<OutMsg>();
        let (seen, lags): (Ledger<String>, Ledger<Duration>) = (Arc::default(), Arc::default());
        let looper = spawn_loop(shell, uplink, seen, lags);
        tx.send(OutMsg::pcm(vec![9; 1280])).expect("上行通道在");
        tx.send(OutMsg::Json(r#"{"type":"playback_stopped_at","seq":5}"#.into()))
            .expect("上行通道在");
        tx.send(OutMsg::Stop).expect("上行通道在");
        tx.send(OutMsg::pcm(vec![7; 1280])).expect("上行通道在");
        let (end, mut shell) = tokio::time::timeout(HANG, looper)
            .await.expect("Stop 没让循环收场").expect("循环任务不崩");
        assert_eq!(end, SessionEnd::Stopped);
        // 调用方接着关连接（run_session 的收尾）。引擎端此前的三条按序到达，
        // Close 紧随其后——排在 Stop 之后的那帧没来
        shell.send(Message::Close(None)).await.expect("壳端发 Close");
        assert_eq!(read_until_close(&mut engine).await, vec![
            Message::Binary(vec![9; 1280]),
            Message::Text(r#"{"type":"playback_stopped_at","seq":5}"#.into()),
            Message::Text(r#"{"type":"stop"}"#.into()),
            Message::Close(None),
        ]);
    }

    /// 下行按到达顺序交给处理方；收到「被接管」当场收场，其后的下行不再处理。
    #[tokio::test]
    async fn downlink_reaches_the_handler_in_order_and_evict_ends_the_session() {
        let (shell, mut engine) = paired(1 << 16).await;
        let (_tx, uplink) = tokio::sync::mpsc::unbounded_channel::<OutMsg>();
        let (seen, lags): (Ledger<String>, Ledger<Duration>) = (Arc::default(), Arc::default());
        let looper = spawn_loop(shell, uplink, seen.clone(), lags);
        for msg in [
            Message::Text(r#"{"type":"tts_segment","seq":1}"#.into()),
            Message::Binary(vec![0; 3]),
            Message::Text(r#"{"type":"partial","text":"你好"}"#.into()),
            Message::Text(r#"{"type":"evicted"}"#.into()),
            Message::Text(r#"{"type":"partial","text":"接管之后"}"#.into()),
        ] {
            // 最后一条可能在壳端收场之后才发出去，发不出去不算错
            let _ = engine.send(msg).await;
        }
        let (end, mut shell) = tokio::time::timeout(HANG, looper)
            .await.expect("接管没让循环收场").expect("循环任务不崩");
        assert_eq!(end, SessionEnd::Evicted);
        assert_eq!(*seen.lock().unwrap(), vec![
            r#"text:{"type":"tts_segment","seq":1}"#,
            "bin:3",
            r#"text:{"type":"partial","text":"你好"}"#,
            r#"text:{"type":"evicted"}"#,
        ]);
        shell.send(Message::Close(None)).await.expect("壳端发 Close");
    }

    /// 引擎没了（没发 Close 就断）：算出错，调用方据此重连、报错。
    #[tokio::test]
    async fn broken_transport_ends_as_failed() {
        let (shell, engine) = paired(1 << 16).await;
        let (tx, uplink) = tokio::sync::mpsc::unbounded_channel::<OutMsg>();
        let (seen, lags): (Ledger<String>, Ledger<Duration>) = (Arc::default(), Arc::default());
        let looper = spawn_loop(shell, uplink, seen, lags);
        tx.send(OutMsg::pcm(vec![5; 1280])).expect("上行通道在");
        drop(engine);
        let (end, _) = tokio::time::timeout(HANG, looper)
            .await.expect("断线没让循环收场").expect("循环任务不崩");
        match end {
            SessionEnd::Failed(reason) => assert!(!reason.is_empty()),
            other => panic!("断线应算 Failed，实际 {other:?}"),
        }
    }

    /// 上行再没有生产者（采集端全退）也是收场，不是干等。
    #[tokio::test]
    async fn closed_uplink_ends_the_session() {
        let (shell, _engine) = paired(1 << 16).await;
        let (tx, uplink) = tokio::sync::mpsc::unbounded_channel::<OutMsg>();
        let (seen, lags): (Ledger<String>, Ledger<Duration>) = (Arc::default(), Arc::default());
        let looper = spawn_loop(shell, uplink, seen, lags);
        drop(tx);
        let (end, _) = tokio::time::timeout(HANG, looper)
            .await.expect("上行关闭没让循环收场").expect("循环任务不崩");
        assert_eq!(end, SessionEnd::Failed("上行通道关闭（采集端全退）".into()));
    }

    /// 麦克风帧报「入队到发出」的滞留时长；控制帧不报。
    #[tokio::test]
    async fn pcm_lag_is_reported_per_mic_frame() {
        let (shell, _engine) = paired(1 << 16).await;
        let (tx, uplink) = tokio::sync::mpsc::unbounded_channel::<OutMsg>();
        let (seen, lags): (Ledger<String>, Ledger<Duration>) = (Arc::default(), Arc::default());
        let looper = spawn_loop(shell, uplink, seen, lags.clone());
        let queued_long_ago = std::time::Instant::now()
            .checked_sub(Duration::from_millis(150))
            .expect("往回推 150ms");
        tx.send(OutMsg::Pcm { bytes: vec![0; 4], at: queued_long_ago }).expect("上行通道在");
        tx.send(OutMsg::Json("{\"type\":\"x\"}".into())).expect("上行通道在");
        tx.send(OutMsg::Stop).expect("上行通道在");
        let (end, _) = tokio::time::timeout(HANG, looper)
            .await.expect("Stop 没让循环收场").expect("循环任务不崩");
        assert_eq!(end, SessionEnd::Stopped);
        let lags = lags.lock().unwrap().clone();
        assert_eq!(lags.len(), 1, "只有麦克风帧报滞留：{lags:?}");
        assert!(lags[0] >= Duration::from_millis(150), "滞留量少了：{}", lags[0].as_millis());
    }

    /// 双工互不阻塞：缓冲故意开小（= 引擎读得慢、壳也读得慢，两个方向都会写满），
    /// 上行和下行仍都走得通，各自保序。
    #[tokio::test]
    async fn both_directions_progress_under_backpressure() {
        const N: usize = 300;
        let (shell, engine) = paired(4096).await;
        let (tx, uplink) = tokio::sync::mpsc::unbounded_channel::<OutMsg>();
        let (seen, lags): (Ledger<String>, Ledger<Duration>) = (Arc::default(), Arc::default());
        let looper = spawn_loop(shell, uplink, seen.clone(), lags.clone());
        // 引擎端：一边灌下行 N 条，一边收上行 N 条，收齐了才关连接。
        //（这一端是测试自己的泵，拆成读/写两个任务；被测的壳端不拆）
        let (engine_tx, mut engine_rx) = engine.split();
        let all_up = Arc::new(tokio::sync::Notify::new());
        let all_up_reader = all_up.clone();
        let reader = tokio::spawn(async move {
            let mut up = Vec::new();
            while up.len() < N {
                match engine_rx.next().await {
                    Some(Ok(Message::Binary(b))) => up.push(b),
                    other => panic!("引擎端收到意料之外的上行: {other:?}"),
                }
            }
            all_up_reader.notify_one();
            up
        });
        let writer = tokio::spawn(async move {
            let mut engine_tx = engine_tx;
            for _ in 0..N {
                engine_tx.send(Message::Binary(vec![0; 1024])).await.expect("引擎端写失败");
            }
            all_up.notified().await;
            engine_tx.send(Message::Close(None)).await.expect("引擎端发 Close");
        });
        // 上行：N 帧麦克风（帧头带序号，引擎端校验保序）
        let mut sent_up = Vec::new();
        for i in 0..N {
            let mut b = (i as u32).to_le_bytes().to_vec();
            b.resize(1280, 0);
            sent_up.push(b.clone());
            tx.send(OutMsg::Pcm { bytes: b, at: std::time::Instant::now() })
                .expect("上行通道在");
        }
        let (end, _) = tokio::time::timeout(HANG, looper)
            .await.expect("背压下循环没收场").expect("循环任务不崩");
        assert_eq!(end, SessionEnd::PeerClosed);
        let up = tokio::time::timeout(HANG, reader)
            .await.expect("引擎端没收齐上行").expect("引擎读任务不崩");
        tokio::time::timeout(HANG, writer).await.expect("引擎写任务没收场").expect("引擎写任务不崩");
        assert_eq!(up, sent_up, "上行应按序到达且一帧不少");
        let seen = seen.lock().unwrap().clone();
        assert_eq!(seen.len(), N, "下行应一条不少");
        assert!(seen.iter().all(|m| m == "bin:1024"), "下行应全到处理方: {}…", seen[0]);
        let lags = lags.lock().unwrap().clone();
        assert_eq!(lags.len(), N, "每帧麦克风各报一次滞留");
    }
}

#[cfg(test)]
mod session_control_tests {
    //! 开场意图与握手 mode= 的往返（2026-12-06 壳重启丢待机判案）
    use super::*;

    #[test]
    fn start_intent_covers_every_mode_and_round_trips() {
        assert_eq!(start_intent("dialog"), (false, false));
        assert_eq!(start_intent("silent"), (true, false));
        assert_eq!(start_intent("persist"), (true, true));
        // 没带 / 带错：对话，绝不悄悄进待机
        assert_eq!(start_intent(""), (false, false));
        assert_eq!(start_intent("Persistent"), (false, false));
        for mode in ["silent", "persist"] {
            let (silent, persist) = start_intent(mode);
            assert_eq!(mode_param(silent, persist), Some(mode), "{mode} 重连时原样带回");
        }
        assert_eq!(mode_param(false, false), None, "对话不带 mode");
    }
}

mod stream_channel_tests {
    //! 流通道跟段配对（2026-12-07 B4 竞态根修判案锁）：
    //! 21:22 实锤——合成 1s/段、播放 3~5s/段，下一段的 tts_stream_start 赶在
    //! 上一段开播前到达时，旧全局单通道被顶掉：上一段音频孤儿化（②整句无声）、
    //! 播放线程的上一段槽位反而取到顶上来的下一段通道（①→③出声）。
    //!
    //! 2026-12-23 zhp「测试偶尔红看一下为啥」：这两条原先各自往全局 STREAM_PENDING
    //! 里塞再取，测试并行跑，另一条的清空 / 入队插进来就红（凑一对并行 40 遍红 30 遍）。
    //! 根修不是给测试加锁串行，是把配对逻辑从全局上拆下来（take_channel_from），
    //! 每条测试用自己的队列——顺带把「取完队列里剩什么」也锁住了。
    use super::*;

    fn queue(seqs: &[i64]) -> StreamQueue {
        seqs.iter()
            .map(|&s| {
                let (_tx, rx) = std::sync::mpsc::channel::<StreamItem>();
                (s, rx)
            })
            .collect()
    }

    #[test]
    fn channels_pair_by_seq_and_never_steal() {
        // 下一通道已装上（22/23 在队），21 照样取到自己的那份——顶不掉
        let mut q = queue(&[21, 22, 23]);
        assert!(take_channel_from(&mut q, 21).is_some());
        assert!(take_channel_from(&mut q, 22).is_some());
        assert!(take_channel_from(&mut q, 23).is_some());
        assert!(take_channel_from(&mut q, 24).is_none());   // 无通道=丢弃路径
        assert!(q.is_empty());
    }

    #[test]
    fn stale_low_seq_pruned_and_future_seq_preserved() {
        let mut q = queue(&[21, 25]);   // 打断残留的陈旧低段号 / 未来段的通道
        // 取 22：21 被剪，25≠22 → 本段无通道（25 必须原样留队）
        assert!(take_channel_from(&mut q, 22).is_none());
        assert!(matches!(q.front(), Some((25, _))), "未来段的通道被弄丢了");
        assert!(q.len() == 1);
        assert!(take_channel_from(&mut q, 25).is_some());
        assert!(q.is_empty());
    }
}

#[cfg(test)]
mod device_leak_tests {
    //! D2 设备形态判据锁（2026-12-07 zhp「蓝牙也分耳机还是音箱」）：
    //! 耳机形态（AirPods/有线耳机/USB 耳麦）不外漏=AEC 直通；扬声器形态
    //! （内置/蓝牙音箱/HDMI）外漏=AEC 照旧；判不出保守按外漏。
    use super::leak_name_hint;

    #[test]
    fn headphone_names_do_not_leak() {
        assert_eq!(leak_name_hint("xiaoming的airpods pro"), Some(false));
        assert_eq!(leak_name_hint("耳机"), Some(false));
        assert_eq!(leak_name_hint("usb headset"), Some(false));
        assert_eq!(leak_name_hint("蓝牙耳麦"), Some(false));
    }

    #[test]
    fn speaker_names_leak() {
        assert_eq!(leak_name_hint("内置扬声器"), Some(true));
        assert_eq!(leak_name_hint("macbook pro speakers"), Some(true));
        assert_eq!(leak_name_hint("小米音箱"), Some(true));
        assert_eq!(leak_name_hint("dell u2723qe display"), Some(true));
        assert_eq!(leak_name_hint("living room homepod"), Some(true));
    }

    #[test]
    fn unknown_names_stay_unclassified_conservative_default_leaks() {
        assert_eq!(leak_name_hint("USB PnP Audio Device"), None);
        assert_eq!(leak_name_hint("竟未知设备"), None);
    }
}

#[cfg(test)]
mod level_tests {
    //! 给页面的实时音量（2026-12-23）：只是读数——窗口内取最大、取走即清零、超界夹住。
    //! 两个用例共用一张静态表，并成一条、串着跑（不并行抢表）。
    use std::sync::atomic::Ordering;

    use super::{note_level, take_level, MIC_LVL};

    #[test]
    fn level_keeps_the_loudest_frame_of_the_window_and_resets_on_take() {
        MIC_LVL.store(0, Ordering::Relaxed);
        note_level(0.050);
        note_level(0.012);   // 后一帧更轻：窗口里留最大
        note_level(0.170);
        assert!((take_level() - 0.170).abs() < 1e-4);
        assert_eq!(take_level(), 0.0, "取走即清零：下一窗从零起算");
        note_level(-0.3);
        assert_eq!(take_level(), 0.0, "负数=静音");
        note_level(1.9);
        assert!((take_level() - 1.0).abs() < 1e-4, "超界夹到满幅");
    }
}

#[cfg(test)]
mod aec_dump_tests {
    //! AEC 三路诊断落盘（DIGITAL_LIFE_AEC_DUMP_DIR，默认关闭）：只验纯文件账本——
    //! WAV 头声明与真尺寸、5 分钟截断、收口续写、每秒头回填（细项①）、meta 侧车的
    //! 帧序/gap/峰值（细项②③）、events 侧车（细项④）。线程侧 pre/post 前后两拍的
    //! 闸与对齐都靠同一条 AecLane 契约；AEC_DUMP 是 env 懒建单例，单测不碰静态表。

    use super::{
        wav_header_bytes, AecDumpLanes, AecLane, LaneWrite, AEC_DUMP_CAP_SAMPLES,
        AEC_DUMP_HEADER_TOUCH_SAMPLES,
    };

    fn tmp_dir(tag: &str) -> std::path::PathBuf {
        let d = std::env::temp_dir().join(format!("dl-aec-dump-test-{}-{tag}", std::process::id()));
        let _ = std::fs::remove_dir_all(&d);
        std::fs::create_dir_all(&d).unwrap();
        d
    }

    /// 一帧 160 样本（10ms），幅值 v/32767（f32↔i16 往返不削顶）
    fn frame(v: f32) -> Vec<f32> {
        vec![v / 32767.0; 160]
    }

    fn data_len(path: &std::path::Path) -> usize {
        let b = std::fs::read(path).unwrap();
        u32::from_le_bytes(b[40..44].try_into().unwrap()) as usize
    }

    fn file_len(path: &std::path::Path) -> usize {
        std::fs::metadata(path).unwrap().len() as usize
    }

    #[test]
    fn wav_header_declares_16k_mono_int16_and_true_sizes() {
        let h = wav_header_bytes(0);
        assert_eq!(&h[0..4], b"RIFF");
        assert_eq!(&h[8..12], b"WAVE");
        assert_eq!(u16::from_le_bytes(h[20..22].try_into().unwrap()), 1, "PCM");
        assert_eq!(u16::from_le_bytes(h[22..24].try_into().unwrap()), 1, "单声道");
        assert_eq!(u32::from_le_bytes(h[24..28].try_into().unwrap()), 16000);
        assert_eq!(u16::from_le_bytes(h[34..36].try_into().unwrap()), 16, "位深");
        assert_eq!(u32::from_le_bytes(h[40..44].try_into().unwrap()), 0, "空头也是合法 WAV");
        let h = wav_header_bytes(1000);
        assert_eq!(u32::from_le_bytes(h[40..44].try_into().unwrap()), 2000);
        assert_eq!(u32::from_le_bytes(h[4..8].try_into().unwrap()), 36 + 2000);
    }

    #[test]
    fn lane_caps_at_five_minutes_and_patches_the_header() {
        let dir = tmp_dir("cap");
        let mut lane = AecLane::new("pre");
        let f = frame(500.0);
        let total = AEC_DUMP_CAP_SAMPLES / 160;
        let mut capped_at = None;
        for i in 0..(total + 5) {
            if !matches!(lane.write_frame(&dir, "t", &f, (i as u64) * 10), LaneWrite::Ok) {
                capped_at = Some(i);
                break;
            }
        }
        assert_eq!(capped_at, Some(total), "恰好写满 5 分钟（第 30000 帧）才截断");
        assert!(lane.closed, "截断后关闸");
        assert_eq!(
            lane.write_frame(&dir, "t", &f, u64::MAX),
            LaneWrite::Blocked,
            "截断后再喂绝不落盘"
        );
        let path = dir.join("t_pre.wav");
        assert_eq!(data_len(&path), AEC_DUMP_CAP_SAMPLES * 2, "头里 data 尺寸=真样本数");
        assert_eq!(file_len(&path), 44 + AEC_DUMP_CAP_SAMPLES * 2);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn close_then_more_frames_appends_and_header_stays_true() {
        let dir = tmp_dir("append");
        let mut lane = AecLane::new("ref");
        let f = frame(-800.0);
        let mut ms = 0u64;
        for _ in 0..10 {
            assert!(matches!(lane.write_frame(&dir, "t", &f, ms), LaneWrite::Ok));
            ms += 10;
        }
        lane.close("测试收口");
        let path = dir.join("t_ref.wav");
        assert_eq!(data_len(&path), 10 * 160 * 2, "收口即回填真尺寸");
        // 聆听重开：接着写同一个文件，头跟着长；meta 的 gap 也要如实记下断档
        let meta_before = std::fs::read_to_string(dir.join("t_ref_meta.csv")).unwrap().lines().count();
        ms += 3_000; // 3 秒空档（聆听停了一阵）
        for _ in 0..5 {
            assert!(matches!(lane.write_frame(&dir, "t", &f, ms), LaneWrite::Ok));
            ms += 10;
        }
        lane.close("测试收口二");
        assert_eq!(data_len(&path), 15 * 160 * 2);
        assert_eq!(file_len(&path), 44 + 15 * 160 * 2);
        let text = std::fs::read_to_string(dir.join("t_ref_meta.csv")).unwrap();
        assert_eq!(text.lines().count(), meta_before + 5, "续写帧继续追加 meta");
        let reopen_line = text.lines().nth(11).expect("重开后的第一帧在 meta 第 12 行");
        let parts: Vec<&str> = reopen_line.split(',').collect();
        assert_eq!(parts[3], "3010", "重开断档 gap=上一帧 90ms → 3100ms：{reopen_line}");
        assert_eq!(parts[4], "1", "重开断档帧 gap_flag=1：{reopen_line}");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// 细项②③：meta 每帧一行——帧序/累计样本/单调毫秒/距上帧间隔/峰值。
    #[test]
    fn meta_csv_rows_track_frames_gaps_and_peaks() {
        let dir = tmp_dir("meta");
        let mut lane = AecLane::new("ref");
        let f = frame(16000.0); // 峰值 16000/32767≈0.488
        assert!(matches!(lane.write_frame(&dir, "t", &f, 100), LaneWrite::Ok));
        assert!(matches!(lane.write_frame(&dir, "t", &f, 110), LaneWrite::Ok));
        assert!(matches!(lane.write_frame(&dir, "t", &f, 500), LaneWrite::Ok));
        let text = std::fs::read_to_string(dir.join("t_ref_meta.csv")).unwrap();
        let lines: Vec<&str> = text.lines().collect();
        assert_eq!(lines[0], "frame_idx,cum_samples,mono_ms,gap_ms,gap_flag,peak");
        assert_eq!(lines[1], "1,160,100,0,0,0.488", "首帧 gap=0、旗不立");
        assert_eq!(lines[2], "2,320,110,10,0,0.488", "相邻帧 gap=10ms、旗不立");
        assert_eq!(lines[3], "3,480,500,390,1,0.488", "断档 390ms > 50ms：缺帧旗立起");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// 细项①：头每秒回填——没收口没截断，进程硬杀后头也合法（Python wave 能读）。
    #[test]
    fn header_backfills_each_second_even_if_process_dies() {
        let dir = tmp_dir("touch");
        let mut lane = AecLane::new("pre");
        let f = frame(300.0);
        for i in 0..150u64 {
            assert!(matches!(lane.write_frame(&dir, "t", &f, i * 10), LaneWrite::Ok));
        }
        let path = dir.join("t_pre.wav");
        assert_eq!(
            data_len(&path),
            AEC_DUMP_HEADER_TOUCH_SAMPLES * 2,
            "第 100 帧（=1 秒）时头已回填，之后没再触发也没关系"
        );
        assert_eq!(file_len(&path), 44 + 150 * 160 * 2, "数据一字不少");
        lane.close("测试收口");
        assert_eq!(data_len(&path), 150 * 160 * 2, "收口后头=真全量");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// 细项④：events 侧车一行一事（mono_ms,event,detail），懒开文件。
    #[test]
    fn events_sidecar_appends_lines() {
        let dir = tmp_dir("events");
        let lanes = AecDumpLanes {
            dir: dir.clone(),
            prefix: "t".into(),
            t0: std::time::Instant::now(),
            pre: std::sync::Mutex::new(AecLane::new("pre")),
            post: std::sync::Mutex::new(AecLane::new("post")),
            far: std::sync::Mutex::new(AecLane::new("ref")),
            events: std::sync::Mutex::new(None),
        };
        lanes.event("dump_on", "dir=x");
        lanes.event("align", "barge_in pre=1.0 post=1.0 ref=1.0");
        let text = std::fs::read_to_string(dir.join("t_events.csv")).unwrap();
        let mut lines = text.lines();
        assert_eq!(lines.next(), Some("mono_ms,event,detail"));
        let first = lines.next().unwrap();
        assert!(first.ends_with(",dump_on,dir=x"), "got {first}");
        let second = lines.next().unwrap();
        assert!(
            second.ends_with(",align,barge_in pre=1.0 post=1.0 ref=1.0"),
            "got {second}"
        );
        assert!(
            second.split(',').next().unwrap().parse::<u64>().is_ok(),
            "mono_ms 列是数字"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }
}

/// ── 离线复现 harness（小力 2026-12-27，D 阶段基线；只读三路 dump，不改任何线上行为）──
/// 复刻线上喂法：aec_birth 预喂 30 帧静音（analyze+process 双路）→
/// 参考帧按对齐偏移到达后 analyze_render_frame → 同帧 pre 走 process_capture_frame。
/// 参考对齐：pre 时间轴上，ref 第 0 帧出现在 74.979s（互相关实测，含分数样本插值）。
#[cfg(test)]
mod offline_baseline_tests {
    use super::*;
    use std::f64;

    fn replay_base_offset_s() -> f64 { std::env::var("AEC_REPLAY_BASE_OFFSET_S").ok().and_then(|v| v.parse().ok()).unwrap_or(74.9795) } // ref→pre 对齐偏移（秒，默认老 batch；env 可覆盖）

    fn read_dump(path: &str) -> Vec<f32> {
        let raw = std::fs::read(path).expect("读 dump wav");
        raw[44..]
            .chunks(2)
            .map(|c| i16::from_le_bytes([c[0], c[1]]) as f32 / 32768.0)
            .collect()
    }

    // 决定性对照：合成回声（无近端）。若这里能深消，harness 喂法没问题，问题在 dump 数据。
    #[test]
    #[ignore]
    fn aec3_real_ref_synth_echo_check() {
        // 真实 ref 频谱做合成回声：capture = 0.3 * ref(delay 7 frames)
        let dir = std::env::var("AEC_DUMP_DIR").expect("设 AEC_DUMP_DIR");
        let stem = std::env::var("AEC_DUMP_STEM").unwrap_or_else(|_| "20261227-101323".into());
        let refv = read_dump(&format!("{dir}/{stem}_ref.wav"));
        let n = refv.len() / 160 * 160;
        let proc = aec_new_processor().expect("aec processor");
        for _ in 0..30 { let mut r = [0.0f32; 160]; let mut c = [0.0f32; 160]; let _ = proc.analyze_render_frame([&mut r]); let _ = proc.process_capture_frame([&mut c]); }
        let mut ratio_sum = 0.0f32; let mut segs = 0usize;
        let f0 = 40usize;
        let mut f = f0;
        while (f + 1) * 160 <= n {
            let a = f * 160; let b = a + 160;
            let mut r = [0.0f32; 160]; r.copy_from_slice(&refv[a..b]);
            let mut c = [0.0f32; 160];
            for t in 0..160 { c[t] = 0.3 * refv[a + t - 7 * 160]; }
            let _ = proc.analyze_render_frame([&mut r]).expect("render");
            let _ = proc.process_capture_frame([&mut c]).expect("capture");
            let pre_rms = { let s: f32 = c.iter().map(|x| x * x).sum(); (s / 160.0).sqrt() };
            let post_rms = { let s: f32 = c.iter().map(|x| x * x).sum(); (s / 160.0).sqrt() };
            if pre_rms > 0.005 { ratio_sum += post_rms / pre_rms; segs += 1; }
            f += 1;
        }
        println!("realref-synth: frames_with_echo={segs} mean post/pre ratio={:.3}", ratio_sum / segs.max(1) as f32);
        // 细看：前 200 帧逐帧 pre/post RMS + ref RMS；延迟/gain 扫描
        let g = 0.3f32; let dl = 7usize;
        let proc2 = aec_new_processor().expect("aec processor 2");
        for _ in 0..30 { let mut r = [0.0f32; 160]; let mut c = [0.0f32; 160]; let _ = proc2.analyze_render_frame([&mut r]); let _ = proc2.process_capture_frame([&mut c]); }
        let mut f = 40usize;
        let mut shown = 0;
        while (f + 1) * 160 <= n && shown < 200 {
            let a = f * 160;
            let mut r = [0.0f32; 160]; r.copy_from_slice(&refv[a..a + 160]);
            let mut c = [0.0f32; 160];
            for t in 0..160 { c[t] = g * refv[a + t - dl * 160]; }
            let rr = { let s: f32 = r.iter().map(|x| x * x).sum(); (s / 160.0).sqrt() };
            let pre = { let s: f32 = c.iter().map(|x| x * x).sum(); (s / 160.0).sqrt() };
            let _ = proc2.analyze_render_frame([&mut r]).expect("render");
            let _ = proc2.process_capture_frame([&mut c]).expect("capture");
            let post = { let s: f32 = c.iter().map(|x| x * x).sum(); (s / 160.0).sqrt() };
            if pre > 0.001 && shown % 10 == 0 { println!("  f={f} ref={rr:.4} pre={pre:.4} post={post:.4}"); }
            if pre > 0.001 { shown += 1; }
            f += 1;
        }
        for &dl2 in &[0usize, 3, 7, 12] {
            for &g2 in &[0.004f32, 0.01, 0.05] {
                let proc3 = aec_new_processor().expect("aec processor 3");
                for _ in 0..30 { let mut r = [0.0f32; 160]; let mut c = [0.0f32; 160]; let _ = proc3.analyze_render_frame([&mut r]); let _ = proc3.process_capture_frame([&mut c]); }
                let mut rs = 0.0f32; let mut sg = 0usize;
                let mut f2 = 60usize;
                while (f2 + 1) * 160 <= n {
                    let a = f2 * 160;
                    let mut r = [0.0f32; 160]; r.copy_from_slice(&refv[a..a + 160]);
                    let mut c = [0.0f32; 160];
                    for t in 0..160 { c[t] = g2 * refv[a + t - dl2 * 160]; }
                    let pre = { let s: f32 = c.iter().map(|x| x * x).sum(); (s / 160.0).sqrt() };
                    let _ = proc3.analyze_render_frame([&mut r]).expect("render");
                    let _ = proc3.process_capture_frame([&mut c]).expect("capture");
                    let post = { let s: f32 = c.iter().map(|x| x * x).sum(); (s / 160.0).sqrt() };
                    if pre > 0.0005 { rs += post / pre; sg += 1; }
                    f2 += 1;
                }
                println!("  sweep dl={dl2} g={g2}: segs={sg} mean_ratio={:.3}", rs / sg.max(1) as f32);
            }
        }
    }

    #[test]
    #[ignore]
    fn aec3_offline_baseline_replay() {
        let dir = std::env::var("AEC_DUMP_DIR").expect("设 AEC_DUMP_DIR 指向三路 dump 目录");
        let stem = std::env::var("AEC_DUMP_STEM").unwrap_or_else(|_| "20261227-101323".into());
        let pre = read_dump(&format!("{dir}/{stem}_pre.wav"));
        let ref16 = read_dump(&format!("{dir}/{stem}_ref.wav"));
        let post_real = read_dump(&format!("{dir}/{stem}_post.wav"));
        let frame_len = AEC_FRAME; // 160
        let n_frames = pre.len() / frame_len;
        let pace_realtime = std::env::var("AEC_REPLAY_REALTIME_PACE").ok().map(|v| v == "1").unwrap_or(false);
        let t0 = std::time::Instant::now();
        let off_samples = replay_base_offset_s() * 16000.0
            + std::env::var("AEC_REPLAY_REF_DELAY_FRAMES").ok().and_then(|v| v.parse::<i64>().ok()).unwrap_or(0) as f64
                * frame_len as f64;

        let mut proc = aec_new_processor().expect("APM 初始化");
        // 实验：已知延迟提示（线上 None=盲估计；Some(ms)=模拟 set_stream_delay_ms 每帧提示）
        if let Ok(ms) = std::env::var("AEC_REPLAY_STREAM_DELAY_MS") {
            if let Ok(ms) = ms.parse::<u16>() {
                proc.set_config(webrtc_audio_processing::config::Config {
                    echo_canceller: Some(webrtc_audio_processing::config::EchoCanceller::Full { stream_delay_ms: Some(ms) }),
                    ..Default::default()
                });
                println!("== 已设 stream_delay_ms={ms}");
            }
        }
        let warm_rounds = std::env::var("AEC_REPLAY_WARM_ROUNDS").ok().and_then(|v| v.parse::<usize>().ok()).unwrap_or(0);
        // 预热轮：模拟线上处理器在 dump 开始前已有的适应史（整遍静默喂一遍，只改状态不留输出）
        for _ in 0..warm_rounds {
            let mut next_ref = 0usize;
            let mut born = false;
            for f in 0..n_frames {
                let cap_t = (f * frame_len) as f64;
                let avail = if cap_t + frame_len as f64 > off_samples { (((cap_t + frame_len as f64) - off_samples) / 10.0).floor() as usize * frame_len } else { 0 };
                while next_ref + frame_len <= avail && next_ref + frame_len <= ref16.len() {
                    if !born {
                        let zeros = [0.0f32; 160];
                        for _ in 0..AEC_WARMUP_FRAMES {
                            let mut r = zeros; let mut c = zeros;
                            proc.analyze_render_frame([&mut r]).ok(); proc.process_capture_frame([&mut c]).ok();
                        }
                        born = true;
                    }
                    let mut r = ref16[next_ref..next_ref + frame_len].to_vec();
                    proc.analyze_render_frame([&mut r]).ok();
                    next_ref += frame_len;
                }
                let mut cap = pre[f * frame_len..(f + 1) * frame_len].to_vec();
                if born { proc.process_capture_frame([&mut cap]).ok(); }
            }
        }
        let mut born = false;
        let mut next_ref_sample = 0usize; // ref 已喂到哪个样本（线上游标式，一次一整帧）

        // meta 消费端：AEC_REPLAY_ORDER_FILE 指向 JSON 操作序列 [{"op":"render","samples":160}|{"op":"capture","frame":f},...]
        // 由离线工具从 _meta.csv/ref_meta.csv 还原真实调用顺序生成；设置后忽略时刻表推 ref，严格按序列喂。
        let export_path = std::env::var("AEC_REPLAY_EXPORT_CALLS").ok();
        let order_path = std::env::var("AEC_REPLAY_ORDER_FILE").ok();
        let order_ops: Option<Vec<(u8, usize)>> = order_path.as_ref().and_then(|p| {
            let txt = std::fs::read_to_string(p).ok()?;
            let arr: serde_json::Value = serde_json::from_str(&txt).ok()?;
            let mut ops = Vec::new();
            for item in arr.as_array()? {
                let op = item.get("op")?.as_str()?;
                match op {
                    "render" => ops.push((0u8, item.get("samples")?.as_u64()? as usize)),
                    "capture" => ops.push((1u8, item.get("frame")?.as_u64()? as usize)),
                    "warmup" => ops.push((2u8, item.get("frames")?.as_u64()? as usize)),
                    _ => {}
                }
            }
            Some(ops)
        });
        if let Some(ops) = &order_ops {
            println!("== ORDER_FILE 模式：{} 个操作（render/capture 真实交错）", ops.len());
            let mut out2 = vec![0.0f32; pre.len()];
            let mut born_o = false;
            let mut ref_pos = 0usize;
            let mut n_render = 0usize; let mut n_capture = 0usize;
            for (op, arg) in ops {
                match op {
                    0 => { // render
                        if ref_pos + frame_len <= ref16.len() {
                            if !born_o {
                                let zeros = [0.0f32; 160];
                                for _ in 0..AEC_WARMUP_FRAMES {
                                    let mut r = zeros; let mut c = zeros;
                                    proc.analyze_render_frame([&mut r]).ok(); proc.process_capture_frame([&mut c]).ok();
                                }
                                born_o = true;
                            }
                            let mut r = ref16[ref_pos..ref_pos + frame_len].to_vec();
                            proc.analyze_render_frame([&mut r]).ok();
                            ref_pos += frame_len; n_render += 1;
                        }
                    }
                    2 => { // warmup: arg=帧数, 静音双路预喂（与基线 aec_birth 等价）
                        let zeros = [0.0f32; 160];
                        for _ in 0..*arg {
                            let mut r = zeros; let mut c = zeros;
                            proc.analyze_render_frame([&mut r]).ok(); proc.process_capture_frame([&mut c]).ok();
                        }
                        born_o = true;
                    }
                    1 => { // capture: arg=帧号
                        let f = *arg;
                        if f * frame_len + frame_len <= pre.len() {
                            let mut cap = pre[f * frame_len..(f + 1) * frame_len].to_vec();
                            if born_o { proc.process_capture_frame([&mut cap]).ok(); }
                            out2[f * frame_len..(f + 1) * frame_len].copy_from_slice(&cap);
                            n_capture += 1;
                        }
                    }
                    _ => {}
                }
            }
            println!("== ORDER_FILE 完成：render {n_render} 帧 capture {n_capture} 帧");
            let n2 = out2.len().min(post_real.len());
            let d2: Vec<f64> = (0..n2).map(|i| (out2[i] - post_real[i]) as f64).collect();
            let rms2 = |x: &[f64]| (x.iter().map(|v| v * v).sum::<f64>() / x.len().max(1) as f64).sqrt();
            println!("ORDER_FILE 全段: rms(post_real)={:.1} rms(replay)={:.1} rms(diff)={:.1}",
                rms2(&post_real[..n2].iter().map(|v| *v as f64).collect::<Vec<_>>()) * 1000.0,
                rms2(&out2[..n2].iter().map(|v| *v as f64).collect::<Vec<_>>()) * 1000.0,
                rms2(&d2) * 1000.0);
            std::fs::write("/tmp/aec_replay_order_post.wav", {
                let mut b = vec![0u8; 44 + n2 * 2];
                b[0..4].copy_from_slice(b"RIFF");
                b[4..8].copy_from_slice(&(36 + (n2 * 2) as u32).to_le_bytes());
                b[8..12].copy_from_slice(b"WAVE");
                b[12..16].copy_from_slice(b"fmt ");
                b[16..20].copy_from_slice(&16u32.to_le_bytes());
                b[20..22].copy_from_slice(&1u16.to_le_bytes());
                b[22..24].copy_from_slice(&1u16.to_le_bytes());
                b[24..28].copy_from_slice(&16000u32.to_le_bytes());
                b[28..32].copy_from_slice(&32000u32.to_le_bytes());
                b[32..34].copy_from_slice(&2u16.to_le_bytes());
                b[34..36].copy_from_slice(&16u16.to_le_bytes());
                b[36..40].copy_from_slice(b"data");
                b[40..44].copy_from_slice(&((n2 * 2) as u32).to_le_bytes());
                for k in 0..n2 { let v = (out2[k].clamp(-1.0, 1.0) * 32767.0) as i16; let p = 44 + k * 2; b[p..p + 2].copy_from_slice(&v.to_le_bytes()); }
                b
            }).ok();
            println!("ORDER_FILE 重放已写 /tmp/aec_replay_order_post.wav；主循环跳过");
            return;
        }

        let mut out = vec![0.0f32; pre.len()];
        let mut trace: Vec<(u8, usize)> = Vec::new(); // (0=render,1=capture,2=warmup) 实际 AEC 调用边界记录
        for f in 0..n_frames {
            let cap_t = (f * frame_len) as f64;
            // 这一刻 render 线程已能喂出的参考帧数（按对齐时刻表）
            let avail_ref_samples = if cap_t + frame_len as f64 > off_samples {
                (((cap_t + frame_len as f64) - off_samples) / 10.0).floor() as usize
                    * frame_len
            } else {
                0
            };
            while next_ref_sample + frame_len <= avail_ref_samples && next_ref_sample + frame_len <= ref16.len() {
                if !born {
                    // aec_birth：30 帧静音 analyze+process 双路预喂
                    let zeros = [0.0f32; 160];
                    for _ in 0..AEC_WARMUP_FRAMES {
                        let mut r = zeros;
                        let mut c = zeros;
                        proc.analyze_render_frame([&mut r]).expect("预热 analyze");
                        proc.process_capture_frame([&mut c]).expect("预热 process");
                    }
                    born = true;
                    trace.push((2, AEC_WARMUP_FRAMES));
                }
                let mut r = ref16[next_ref_sample..next_ref_sample + frame_len].to_vec();
                proc.analyze_render_frame([&mut r]).expect("analyze");
                trace.push((0, next_ref_sample));
                next_ref_sample += frame_len;
            }
            if pace_realtime {
                let ahead_ms = t0.elapsed().as_millis() as i64 - ((f * 10) as i64);
                if ahead_ms < 0 { std::thread::sleep(std::time::Duration::from_millis((-ahead_ms) as u64)); }
            }
            let mut cap = pre[f * frame_len..(f + 1) * frame_len].to_vec();
            // AEC_REPLAY_REBIRTH_FRAMES：到帧位时丢弃 proc 按 aec_birth 重建（默认关，不设 env 行为不变）
            if let Ok(rf) = std::env::var("AEC_REPLAY_REBIRTH_FRAMES") {
                let pts: Vec<usize> = rf.split(',').filter_map(|s| s.trim().parse::<usize>().ok()).collect();
                if pts.contains(&f) {
                    proc = aec_new_processor().expect("APM 重建");
                    if let Ok(ms) = std::env::var("AEC_REPLAY_STREAM_DELAY_MS") {
                        if let Ok(ms) = ms.parse::<u16>() {
                            proc.set_config(webrtc_audio_processing::config::Config {
                                echo_canceller: Some(webrtc_audio_processing::config::EchoCanceller::Full { stream_delay_ms: Some(ms) }),
                                ..Default::default()
                            });
                        }
                    }
                    let zeros = [0.0f32; 160];
                    for _ in 0..AEC_WARMUP_FRAMES {
                        let mut r = zeros; let mut c = zeros;
                        proc.analyze_render_frame([&mut r]).ok();
                        proc.process_capture_frame([&mut c]).ok();
                    }
                    println!("== rebirth @ frame {f} ({}s)", f as f64 * 0.01);
                }
            }
            if born {
                proc.process_capture_frame([&mut cap]).expect("process");
            } // 没消回声器（前 75s 无参考）= 透传，与线上一致
            trace.push((1, f)); // born 前也记录（透传帧），保证 ORDER 重放覆盖完整
            out[f * frame_len..(f + 1) * frame_len].copy_from_slice(&cap);
        }

        // 全段 + barge-in 段 + 空隙段误差
        let n = out.len().min(post_real.len());
        let rms = |x: &[f64]| (x.iter().map(|v| (v * v)).sum::<f64>() / x.len().max(1) as f64).sqrt();
        let d: Vec<f64> = (0..n).map(|i| (out[i] - post_real[i]) as f64).collect();
        println!("全段: rms(post_real)={:.1} rms(replay)={:.1} rms(diff)={:.1}", rms(&post_real[..n].iter().map(|v| *v as f64).collect::<Vec<_>>()) * 1000.0, rms(&out[..n].iter().map(|v| *v as f64).collect::<Vec<_>>()) * 1000.0, rms(&d[..n]) * 1000.0);
        let seg = |a: f64, b: f64| {
            let i = (a * 16000.0) as usize; let j = (b * 16000.0) as usize;
            let d2: Vec<f64> = (i..j.min(n)).map(|k| (out[k] - post_real[k]) as f64).collect();
            println!("  [{a:.1}s,{b:.1}s] rms real={:.1} replay={:.1} diff={:.1} corr(ratio)={:.3}",
                rms(&post_real[i..j.min(n)].iter().map(|v| *v as f64).collect::<Vec<_>>()) * 1000.0, rms(&out[i..j.min(n)].iter().map(|v| *v as f64).collect::<Vec<_>>()) * 1000.0, rms(&d2) * 1000.0,
                { let pr = rms(&post_real[i..j.min(n)].iter().map(|v| *v as f64).collect::<Vec<_>>()); let rp = rms(&out[i..j.min(n)].iter().map(|v| *v as f64).collect::<Vec<_>>()); if pr > 0.0 { rp / pr } else { 0.0 } });
        };
        seg(89.5, 91.5);   // barge_in 1
        seg(121.3, 123.3); // barge_in 2
        seg(96.0, 98.0);   // 空隙说话 1
        seg(137.0, 138.5); // 空隙说话 2
        seg(80.0, 89.0);   // 纯播放段 1（ref 有、无人声）
        seg(100.0, 120.0); // 纯播放段 2
        seg(126.0, 136.0); // 纯播放段 3
        seg(144.0, 150.0); // 纯播放段 4
        // 每秒粒度 CSV：t, rms(pre), rms(real), rms(replay)
        let mut csv = String::from("t,rms_pre,rms_real,rms_replay\n");
        let sec = 16000usize;
        let pre_f: Vec<f64> = pre.iter().map(|v| *v as f64).collect();
        let real_f: Vec<f64> = post_real.iter().map(|v| *v as f64).collect();
        let out_f: Vec<f64> = out.iter().map(|v| *v as f64).collect();
        for t in 0..(n / sec) {
            let i = t * sec; let j = i + sec;
            let r = |x: &Vec<f64>| (x[i..j].iter().map(|v| v * v).sum::<f64>() / (j - i) as f64).sqrt();
            csv.push_str(&format!("{},{:.1},{:.1},{:.1}\n", t, r(&pre_f), r(&real_f), r(&out_f)));
        }
        std::fs::write("/tmp/aec_replay_persec.csv", &csv).ok();
        std::fs::write("/tmp/aec_replay_post.wav", {
            let mut b = vec![0u8; 44 + n * 2];
            b[0..4].copy_from_slice(b"RIFF");
            b[4..8].copy_from_slice(&(36 + (n * 2) as u32).to_le_bytes());
            b[8..12].copy_from_slice(b"WAVE");
            b[12..16].copy_from_slice(b"fmt ");
            b[16..20].copy_from_slice(&16u32.to_le_bytes());
            b[20..22].copy_from_slice(&1u16.to_le_bytes());
            b[22..24].copy_from_slice(&1u16.to_le_bytes());
            b[24..28].copy_from_slice(&16000u32.to_le_bytes());
            b[28..32].copy_from_slice(&32000u32.to_le_bytes());
            b[32..34].copy_from_slice(&2u16.to_le_bytes());
            b[34..36].copy_from_slice(&16u16.to_le_bytes());
            b[36..40].copy_from_slice(b"data");
            b[40..44].copy_from_slice(&((n * 2) as u32).to_le_bytes());
            for k in 0..n { let v = (out[k].clamp(-1.0, 1.0) * 32767.0) as i16; let p = 44 + k * 2; b[p..p + 2].copy_from_slice(&v.to_le_bytes()); }
            b
        }).ok();
        println!("重放 post 已写 /tmp/aec_replay_post.wav");

        if let Some(ep) = &export_path {
            let arr: Vec<serde_json::Value> = trace.iter().map(|(op, arg)| match op {
                0 => serde_json::json!({"op":"render","samples":arg}),
                1 => serde_json::json!({"op":"capture","frame":arg}),
                _ => serde_json::json!({"op":"warmup","frames":arg}),
            }).collect();
            std::fs::write(ep, serde_json::to_string(&arr).unwrap()).ok();
            let n_r = trace.iter().filter(|(o,_)| *o==0).count();
            let n_c = trace.iter().filter(|(o,_)| *o==1).count();
            let n_w = trace.iter().filter(|(o,_)| *o==2).map(|(_,a)| *a).sum::<usize>();
            println!("== 调用边界已导出 {}: render {} capture {} warmup {} 共 {} 条", ep, n_r, n_c, n_w, trace.len());
        }

        // 实验 PASS2：同一处理器不重置，整段再喂一遍——区分「慢收敛」vs「永不收敛」
        if std::env::var("AEC_REPLAY_PASS2").is_ok() {
            println!("== PASS2：同一处理器，不重置，整段重喂");
            let mut out2 = vec![0.0f32; pre.len()];
            let mut born = false;
            let mut next_ref_sample = 0usize;
            for f in 0..n_frames {
                let cap_t = (f * frame_len) as f64;
                if !born && cap_t + frame_len as f64 > off_samples {
                    let zeros = [0.0f32; 160];
                    for _ in 0..AEC_WARMUP_FRAMES {
                        let mut r = zeros; let mut c = zeros;
                        proc.analyze_render_frame([&mut r]).ok();
                        proc.process_capture_frame([&mut c]).ok();
                    }
                    born = true;
                }
                let avail_ref_samples = if cap_t + frame_len as f64 > off_samples { (((cap_t + frame_len as f64) - off_samples) / 10.0).floor() as usize * frame_len } else { 0 };
                while next_ref_sample + frame_len <= avail_ref_samples && next_ref_sample + frame_len <= ref16.len() {
                    let mut r = ref16[next_ref_sample..next_ref_sample + frame_len].to_vec();
                    proc.analyze_render_frame([&mut r]).ok();
                    next_ref_sample += frame_len;
                }
                let mut cap = pre[f * frame_len..(f + 1) * frame_len].to_vec();
                if born { proc.process_capture_frame([&mut cap]).ok(); }
                out2[f * frame_len..(f + 1) * frame_len].copy_from_slice(&cap);
            }
            let rms = |x: &[f64]| (x.iter().map(|v| (v * v)).sum::<f64>() / x.len().max(1) as f64).sqrt();
            let to_f = |v: &Vec<f32>| v.iter().map(|x| *x as f64).collect::<Vec<f64>>();
            let n = out2.len().min(post_real.len());
            let (a, b) = (to_f(&post_real), to_f(&out2));
            println!("PASS2 全段: rms(post_real)={:.1} rms(replay)={:.1}", rms(&a[..n]) * 1000.0, rms(&b[..n]) * 1000.0);
            let seg = |label: &str, x: f64, y: f64| {
                let i = (x * 16000.0) as usize; let j = (y * 16000.0) as usize;
                println!("  PASS2 [{label}] [{x:.1},{y:.1}] real={:.1} replay={:.1} ratio={:.3}",
                    rms(&a[i..j]) * 1000.0, rms(&b[i..j]) * 1000.0, if rms(&a[i..j]) > 0.0 { rms(&b[i..j]) / rms(&a[i..j]) } else { 0.0 });
            };
            seg("纯播1", 80.0, 89.0); seg("纯播2", 100.0, 120.0); seg("纯播3", 126.0, 136.0); seg("纯播4", 144.0, 150.0);
            seg("空隙1", 96.0, 98.0); seg("空隙2", 137.0, 138.5); seg("插话1", 89.5, 91.5); seg("插话2", 121.3, 123.3);
        }
    }
}
