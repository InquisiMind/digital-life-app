# windows-build @ 041d1f9 (windows-build)
- run: https://github.com/InquisiMind/digital-life-app/actions/runs/46376353325

## job/step 结论
```
job: engine-windows-test -> success
  step: Set up job -> success
  step: Run actions/checkout@v4 -> success
  step: Run actions/setup-python@v5 -> success
  step: Install engine + capabilities + dev -> success
  step: Run engine test suite -> success
  step: Engine smoke (/health) -> success
  step: Publish report to ci-report branch -> success
  step: Post Run actions/setup-python@v5 -> success
  step: Post Run actions/checkout@v4 -> success
  step: Complete job -> success
job: windows-build -> in_progress
  step: Set up job -> success
  step: Run actions/checkout@v4 -> success
  step: Run astral-sh/setup-uv@v5 -> success
  step: Run actions/setup-node@v4 -> success
  step: Run dtolnay/rust-toolchain@stable -> success
  step: Run swatinem/rust-cache@v2 -> success
  step: Package resources (runtime/deps/engine) -> success
  step: Cargo build (release, limited jobs) -> success
  step: Build NSIS installer -> success
  step: Upload installer -> success
  step: Publish report to ci-report branch -> in_progress
  step: Post Run swatinem/rust-cache@v2 -> pending
  step: Post Run actions/setup-node@v4 -> pending
  step: Post Run astral-sh/setup-uv@v5 -> pending
  step: Post Run actions/checkout@v4 -> pending
```
## 日志尾部（mac-app/build-nsis.log）
```
        Info Looking up installed tauri packages to check mismatched versions...
[1m[93mwarning[0m[1m[97m: variable does not need to be mutable[0m
   [1m[96m--> [0msrc\main.rs:544:9
    [1m[96m|[0m
[1m[96m544[0m [1m[96m|[0m     let mut builder = WebviewWindowBuilder::new(
    [1m[96m|[0m         [1m[96m----[0m[1m[93m^^^^^^^[0m
    [1m[96m|[0m         [1m[96m|[0m
    [1m[96m|[0m         [1m[96mhelp: remove this `mut`[0m
    [1m[96m|[0m
    [1m[96m= [0m[1m[97mnote[0m: `#[warn(unused_mut)]` (part of `#[warn(unused)]`) on by default

[1m[93mwarning[0m[1m[97m: function `chrono_like_ts` is never used[0m
   [1m[96m--> [0msrc\main.rs:642:4
    [1m[96m|[0m
[1m[96m642[0m [1m[96m|[0m fn chrono_like_ts() -> String {
    [1m[96m|[0m    [1m[93m^^^^^^^^^^^^^^[0m
    [1m[96m|[0m
    [1m[96m= [0m[1m[97mnote[0m: `#[warn(dead_code)]` (part of `#[warn(unused)]`) on by default

[1m[93mwarning[0m: `digital-life` (bin "digital-life") generated 2 warnings (run `cargo fix --bin "digital-life" -p digital-life` to apply 1 suggestion)
[1m[92m    Finished[0m `release` profile [optimized] target(s) in 0.44s
       Built application at: D:\a\digital-life-app\digital-life-app\mac-app\target\release\digital-life.exe
        Info Patching D:\a\digital-life-app\digital-life-app\mac-app\target\release\digital-life.exe with bundle type information: nsis
 Downloading https://github.com/tauri-apps/binary-releases/releases/download/nsis-3.13/nsis-3.13.zip
        Info validating hash
        Info extracting NSIS
 Downloading https://github.com/tauri-apps/nsis-tauri-utils/releases/download/nsis_tauri_utils-v0.6.1/nsis_tauri_utils.zip
        Info validating hash
        Info Target: x64
     Running makensis to produce D:\a\digital-life-app\digital-life-app\mac-app\target\release\bundle\nsis\Digital Life_1.5.27_x64-setup.exe
    Finished 1 bundle at:
        D:\a\digital-life-app\digital-life-app\mac-app\target\release\bundle\nsis\Digital Life_1.5.27_x64-setup.exe (62.14 MiB)

── 阶段结果 ──
NSIS_OK
── exe 产物 ──
total 63636
drwxr-xr-x 1 runneradmin 197121        0 Nov 30 07:52 .
drwxr-xr-x 1 runneradmin 197121        0 Nov 30 07:50 ..
-rwxr-xr-x 1 runneradmin 197121 65160032 Nov 30 07:52 Digital Life_1.5.27_x64-setup.exe
```
