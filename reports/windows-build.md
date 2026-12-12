# windows-build @ b03d3be (windows-build)
- run: https://github.com/InquisiMind/digital-life-app/actions/runs/49001940831

## job/step 结论
```
job: engine-windows-test -> failure
  step: Set up job -> success
  step: Run actions/checkout@v4 -> success
  step: Run actions/setup-python@v5 -> success
  step: Install engine + capabilities + dev -> success
  step: Run engine test suite -> failure
  step: Engine smoke (/health) -> success
  step: Upload test log -> success
  step: Publish report to ci-report branch -> success
  step: Post Run actions/setup-python@v5 -> skipped
  step: Post Run actions/checkout@v4 -> success
  step: Complete job -> success
job: windows-build -> in_progress
  step: Set up job -> success
  step: Run actions/checkout@v4 -> success
  step: Run astral-sh/setup-uv@v5 -> success
  step: Run actions/setup-node@v4 -> success
  step: Run dtolnay/rust-toolchain@stable -> success
  step: Run swatinem/rust-cache@v2 -> success
  step: Package resources (runtime/deps/engine + 备料自检 + 出机安检) -> success
  step: Cargo build (release, limited jobs) -> success
  step: Shell unit tests (cargo test --release) -> success
  step: Built binary carries no builder identity -> success
  step: Build NSIS installer -> success
  step: Install + smoke test（真装真跑，两种安装路径各一遍） -> failure
  step: Upload installer -> success
  step: Upload smoke report + screenshots -> success
  step: Upload build logs -> success
  step: Publish reports to ci-report branch -> in_progress
  step: Verdict：壳单测有失败 → 这次出的包不可用 -> pending
  step: Post Run swatinem/rust-cache@v2 -> pending
  step: Post Run actions/setup-node@v4 -> pending
  step: Post Run astral-sh/setup-uv@v5 -> pending
  step: Post Run actions/checkout@v4 -> pending
```
## 日志尾部（mac-app/build-nsis.log，最后 400 行）
```
        Info Looking up installed tauri packages to check mismatched versions...
[1m[92m   Compiling[0m digital-life v1.5.30 (D:\a\digital-life-app\digital-life-app\mac-app)
[1m[93mwarning[0m[1m[97m: use of deprecated method `tauri_plugin_shell::Shell::<R>::open`: Use tauri-plugin-opener instead.[0m
   [1m[96m--> [0msrc\main.rs:720:43
    [1m[96m|[0m
[1m[96m720[0m [1m[96m|[0m                 .and_then(|url| h.shell().open(url.as_str(), None).map_err(|e| e.to_string()));
    [1m[96m|[0m                                           [1m[93m^^^^[0m
    [1m[96m|[0m
    [1m[96m= [0m[1m[97mnote[0m: `#[warn(deprecated)]` on by default

[1m[93mwarning[0m[1m[97m: use of deprecated method `tauri_plugin_shell::Shell::<R>::open`: Use tauri-plugin-opener instead.[0m
   [1m[96m--> [0msrc\main.rs:734:33
    [1m[96m|[0m
[1m[96m734[0m [1m[96m|[0m                 match h.shell().open(url.as_str(), None) {
    [1m[96m|[0m                                 [1m[93m^^^^[0m

[1m[93mwarning[0m: `digital-life` (bin "digital-life") generated 2 warnings
[1m[92m    Finished[0m `release` profile [optimized] target(s) in 1m 06s
       Built application at: D:\a\digital-life-app\digital-life-app\mac-app\target\release\digital-life.exe
        Info Patching D:\a\digital-life-app\digital-life-app\mac-app\target\release\digital-life.exe with bundle type information: nsis
        Info Verifying NSIS package
 Downloading https://github.com/tauri-apps/binary-releases/releases/download/nsis-3.13/nsis-3.13.zip
        Info validating hash
        Info extracting NSIS
 Downloading https://github.com/tauri-apps/nsis-tauri-utils/releases/download/nsis_tauri_utils-v0.5.3/nsis_tauri_utils.dll
        Info validating hash
        Info Target: x64
     Running makensis to produce D:\a\digital-life-app\digital-life-app\mac-app\target\release\bundle\nsis\Digital Life_1.5.31_x64-setup.exe
    Finished 1 bundle at:
        D:\a\digital-life-app\digital-life-app\mac-app\target\release\bundle\nsis\Digital Life_1.5.31_x64-setup.exe (63.83 MiB)

── 阶段结果 ──
NSIS_OK
── 壳单测 ──
test result: ok. 6 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.01s
test result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s
SHELL_TEST_OK
── exe 产物 ──
total 65368
drwxr-xr-x 1 runneradmin 197121        0 Dec 12 17:17 .
drwxr-xr-x 1 runneradmin 197121        0 Dec 12 17:15 ..
-rwxr-xr-x 1 runneradmin 197121 66933139 Dec 12 17:17 Digital Life_1.5.31_x64-setup.exe
── 装包体检 ──

---

# Digital Life 安装包体检 · lifecycle · 路径场景 plain · Windows 2025Server

**结论：❌ 1 项未通过**（通过 25 · 提醒 2 · 失败 1）

## 基本信息

- 安装包：Digital Life_1.5.31_x64-setup.exe（64 MB）
- 安装路径：D:\a\_temp\dl-smoke\plain
- 数据根：C:\Users\runneradmin\AppData\Roaming\DigitalLife\root
- 运行时间：2026-12-12 17:17:32
- 安装目录：19,189 个文件，308 MB

## 逐项

| 结果 | 检查项 | 说明 |
| --- | --- | --- |
| ✅ | 静默安装完成（主程序就位） | D:\a\_temp\dl-smoke\plain\digital-life.exe（第 1 次询问） |
| ✅ | 引擎健康（/health） | status=ok（第 2 次询问） |
| ✅ | 出厂预置已建（小满 + 小力） | 小力、小满（第 1 次询问） |
| ✅ | 主页面能取（/app） | 状态 200，391,302 字符 |
| ✅ | 指标接口（/api/app/metrics） | 引擎常驻内存 72 MB |
| ❌ | 页面体检（壳的能力声明 + 截图） | 远程调试口没开（http://127.0.0.1:9222/json/list 状态 None，URLError: <urlopen error [WinError 10061] No connection could be made because the target machine actively refused it>）；未截图 |
| ✅ | shell-stderr.log 没有硬伤 | 6 行，没有崩溃/缺模块/编码错 |
| ✅ | shell-engine.log 没有硬伤 | 172 行，没有崩溃/缺模块/编码错 |
| ✅ | digital-life.log 没有硬伤 | 171 行，没有崩溃/缺模块/编码错 |
| ✅ | stdout.log 没有硬伤 | 26 行，没有崩溃/缺模块/编码错 |
| ⚠️ | stdout.log 的 ERROR 行 | 1 行；第一行：2026-12-12 17:17:58 [e6bcbf2b-1617-4536-bf1a-d421211406d6] [digital_life.ingress.registry] ERROR Failed to create adapter for channel 'feishu' (type=feishu): Cannot load native module 'Crypto.Util._cp |
| ✅ | 壳日志有「── shell start」 | 有 |
| ✅ | 壳日志有「[engine] spawned pid=」 | 有 |
| ✅ | 硬杀壳后引擎树跟着收掉（不留孤儿） | 一个进程都不剩（第 1 次询问） |
| ✅ | 再次启动：引擎恢复 | ok（第 2 次询问） |
| ✅ | 单实例：开第二份自己退出、第一份不受影响 | 第二份退出码 0；第一份健在 |
| ✅ | 收尾：引擎树全部退出 | 一个进程都不剩（第 1 次询问） |
| ✅ | 收尾：浏览器内核进程（WebView2）也退出 | 浏览器内核进程也都退了（第 1 次询问） |
| ✅ | shell-stderr.log 没有硬伤· 含再次启动 | 10 行，没有崩溃/缺模块/编码错 |
| ✅ | shell-engine.log 没有硬伤· 含再次启动 | 192 行，没有崩溃/缺模块/编码错 |
| ✅ | digital-life.log 没有硬伤· 含再次启动 | 190 行，没有崩溃/缺模块/编码错 |
| ✅ | stdout.log 没有硬伤· 含再次启动 | 48 行，没有崩溃/缺模块/编码错 |
| ⚠️ | stdout.log 的 ERROR 行· 含再次启动 | 2 行；第一行：2026-12-12 17:17:58 [e6bcbf2b-1617-4536-bf1a-d421211406d6] [digital_life.ingress.registry] ERROR Failed to create adapter for channel 'feishu' (type=feishu): Cannot load native module 'Crypto.Util._cp |
| ✅ | 壳日志有「── shell start」· 含再次启动 | 有 |
| ✅ | 壳日志有「[engine] spawned pid=」· 含再次启动 | 有 |
| ✅ | 静默卸载完成（主程序移除） | 主程序已移除（第 1 次询问） |
| ✅ | 卸载后安装目录已清空 | 只剩卸载器自己（静默卸载的正常现象） |
| ✅ | 卸载后没有残留进程 | 无 |

## 没通过的项

- **页面体检（壳的能力声明 + 截图）**：远程调试口没开（http://127.0.0.1:9222/json/list 状态 None，URLError: <urlopen error [WinError 10061] No connection could be made because the target machine actively refused it>）；未截图

---

# Digital Life 安装包体检 · lifecycle · 路径场景 zh · Windows 2025Server

**结论：❌ 1 项未通过**（通过 25 · 提醒 2 · 失败 1）

## 基本信息

- 安装包：Digital Life_1.5.31_x64-setup.exe（64 MB）
- 安装路径：D:\a\_temp\dl-smoke\张三 的电脑\AppData\Local\Digital Life
- 数据根：D:\a\_temp\dl-smoke\张三 的电脑\AppData\Roaming\DigitalLife\root
- 运行时间：2026-12-12 17:19:20
- 安装目录：19,189 个文件，308 MB

## 逐项

| 结果 | 检查项 | 说明 |
| --- | --- | --- |
| ✅ | 静默安装完成（主程序就位） | D:\a\_temp\dl-smoke\张三 的电脑\AppData\Local\Digital Life\digital-life.exe（第 1 次询问） |
| ✅ | 引擎健康（/health） | status=ok（第 2 次询问） |
| ✅ | 出厂预置已建（小满 + 小力） | 小力、小满（第 1 次询问） |
| ✅ | 主页面能取（/app） | 状态 200，391,302 字符 |
| ✅ | 指标接口（/api/app/metrics） | 引擎常驻内存 72 MB |
| ❌ | 页面体检（壳的能力声明 + 截图） | 远程调试口没开（http://127.0.0.1:9223/json/list 状态 None，URLError: <urlopen error [WinError 10061] No connection could be made because the target machine actively refused it>）；未截图 |
| ✅ | shell-stderr.log 没有硬伤 | 6 行，没有崩溃/缺模块/编码错 |
| ✅ | shell-engine.log 没有硬伤 | 218 行，没有崩溃/缺模块/编码错 |
| ✅ | digital-life.log 没有硬伤 | 217 行，没有崩溃/缺模块/编码错 |
| ✅ | stdout.log 没有硬伤 | 22 行，没有崩溃/缺模块/编码错 |
| ⚠️ | stdout.log 的 ERROR 行 | 1 行；第一行：2026-12-12 17:19:37 [c609b34f-0ceb-4bf7-9c7b-7c3bbd7e1bfc]2026-12-12 17:19:37 [3bc741d8-da70-4aed-95f4-204bd74db584] [gateway.pa2026-12-12 17:19:37 [c609b34f-0ceb-4bf7-9c7b-7c3bbd7e1bfc]2026-12-12 17: |
| ✅ | 壳日志有「── shell start」 | 有 |
| ✅ | 壳日志有「[engine] spawned pid=」 | 有 |
| ✅ | 硬杀壳后引擎树跟着收掉（不留孤儿） | 一个进程都不剩（第 1 次询问） |
| ✅ | 再次启动：引擎恢复 | ok（第 1 次询问） |
| ✅ | 单实例：开第二份自己退出、第一份不受影响 | 第二份退出码 0；第一份健在 |
| ✅ | 收尾：引擎树全部退出 | 一个进程都不剩（第 1 次询问） |
| ✅ | 收尾：浏览器内核进程（WebView2）也退出 | 浏览器内核进程也都退了（第 1 次询问） |
| ✅ | shell-stderr.log 没有硬伤· 含再次启动 | 10 行，没有崩溃/缺模块/编码错 |
| ✅ | shell-engine.log 没有硬伤· 含再次启动 | 237 行，没有崩溃/缺模块/编码错 |
| ✅ | digital-life.log 没有硬伤· 含再次启动 | 235 行，没有崩溃/缺模块/编码错 |
| ✅ | stdout.log 没有硬伤· 含再次启动 | 41 行，没有崩溃/缺模块/编码错 |
| ⚠️ | stdout.log 的 ERROR 行· 含再次启动 | 2 行；第一行：2026-12-12 17:19:37 [c609b34f-0ceb-4bf7-9c7b-7c3bbd7e1bfc]2026-12-12 17:19:37 [3bc741d8-da70-4aed-95f4-204bd74db584] [gateway.pa2026-12-12 17:19:37 [c609b34f-0ceb-4bf7-9c7b-7c3bbd7e1bfc]2026-12-12 17: |
| ✅ | 壳日志有「── shell start」· 含再次启动 | 有 |
| ✅ | 壳日志有「[engine] spawned pid=」· 含再次启动 | 有 |
| ✅ | 静默卸载完成（主程序移除） | 主程序已移除（第 1 次询问） |
| ✅ | 卸载后安装目录已清空 | 只剩卸载器自己（静默卸载的正常现象） |
| ✅ | 卸载后没有残留进程 | 无 |

## 没通过的项

- **页面体检（壳的能力声明 + 截图）**：远程调试口没开（http://127.0.0.1:9223/json/list 状态 None，URLError: <urlopen error [WinError 10061] No connection could be made because the target machine actively refused it>）；未截图
```
