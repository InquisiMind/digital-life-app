# windows-shell-tests @ 1e7ff23 (windows-build)
- run: https://github.com/InquisiMind/digital-life-app/actions/runs/51541182773

## job/step 结论
```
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
  step: Install + smoke test（真装真跑，两种安装路径各一遍） -> success
  step: Upload installer -> success
  step: Upload smoke report + screenshots -> success
  step: Upload build logs -> success
  step: Publish reports to ci-report branch -> in_progress
  step: Verdict：壳单测有失败 → 这次出的包不可用 -> pending
  step: Post Run swatinem/rust-cache@v2 -> pending
  step: Post Run actions/setup-node@v4 -> pending
  step: Post Run astral-sh/setup-uv@v5 -> pending
  step: Post Run actions/checkout@v4 -> pending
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
```
## 日志尾部（mac-app/shell-tests.log，最后 400 行）
```
[1m[92m   Compiling[0m digital-life v1.5.30 (D:\a\digital-life-app\digital-life-app\mac-app)
[1m[93mwarning[0m[1m[97m: use of deprecated method `tauri_plugin_shell::Shell::<R>::open`: Use tauri-plugin-opener instead.[0m
   [1m[96m--> [0msrc\main.rs:728:43
    [1m[96m|[0m
[1m[96m728[0m [1m[96m|[0m                 .and_then(|url| h.shell().open(url.as_str(), None).map_err(|e| e.to_string()));
    [1m[96m|[0m                                           [1m[93m^^^^[0m
    [1m[96m|[0m
    [1m[96m= [0m[1m[97mnote[0m: `#[warn(deprecated)]` on by default

[1m[93mwarning[0m[1m[97m: use of deprecated method `tauri_plugin_shell::Shell::<R>::open`: Use tauri-plugin-opener instead.[0m
   [1m[96m--> [0msrc\main.rs:742:33
    [1m[96m|[0m
[1m[96m742[0m [1m[96m|[0m                 match h.shell().open(url.as_str(), None) {
    [1m[96m|[0m                                 [1m[93m^^^^[0m

[1m[93mwarning[0m: `digital-life` (bin "digital-life" test) generated 2 warnings
[1m[93mwarning[0m[1m[97m: unused dependency `chrono`[0m
  [1m[96m--> [0mCargo.toml:27:1
   [1m[96m|[0m
[1m[96m27[0m [1m[96m|[0m chrono = "0.4"
   [1m[96m|[0m [1m[93m^^^^^^^^^^^^^^[0m
   [1m[96m|[0m
   [1m[96m= [0m[1m[97mnote[0m: `cargo::unused_dependencies` is set to `warn` by default
[1m[96mhelp[0m: consider removing the dependency on `chrono`
[1m[93mwarning[0m: `digital-life` (manifest) generated 1 warning
[1m[92m    Finished[0m `release` profile [optimized] target(s) in 4.76s
[1m[92m     Running[0m unittests src\main.rs (target\release\build\digital-life/d230a5e6a2d8415d\out\digital_life-d230a5e6a2d8415d.exe)

running 7 tests
test platform::sys::windows_tests::bytecode_cache_prefix_is_absolute_or_absent ... ok
test platform::sys::windows_tests::panel_browser_args_merge_env_into_wry_defaults ... ok
test platform::tests::declared_native_voice_matches_the_compiled_voice_backend ... ok
test platform::tests::page_capabilities_carry_every_key_the_page_routes_on ... ok
test platform::tests::page_init_script_is_origin_guarded_and_carries_the_capabilities ... ok
test platform::sys::windows_tests::pid_alive_is_true_for_live_and_false_for_exited ... ok
test platform::sys::windows_tests::recorded_engine_alive_rejects_a_foreign_program_on_that_pid ... ok

test result: ok. 7 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.01s

[1m[92m     Running[0m unittests src\bin\ws_probe.rs (target\release\build\digital-life/62ba4f51cbb7a958\out\ws_probe-62ba4f51cbb7a958.exe)

running 0 tests

test result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s

```
