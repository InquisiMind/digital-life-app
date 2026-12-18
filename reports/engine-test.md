# engine-test @ a796a48 (engine-windows-test)
- run: https://github.com/InquisiMind/digital-life-app/actions/runs/50244713488

## job/step 结论
```
job: engine-windows-test -> in_progress
  step: Set up job -> success
  step: Run actions/checkout@v4 -> success
  step: Run actions/setup-python@v5 -> success
  step: Install engine + capabilities + dev -> success
  step: Run engine test suite -> success
  step: Engine smoke (/health) -> success
  step: Upload test log -> in_progress
  step: Publish report to ci-report branch -> pending
  step: Post Run actions/setup-python@v5 -> pending
  step: Post Run actions/checkout@v4 -> pending
job: windows-build -> success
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
  step: Publish reports to ci-report branch -> success
  step: Verdict：壳单测有失败 → 这次出的包不可用 -> skipped
  step: Post Run swatinem/rust-cache@v2 -> success
  step: Post Run actions/setup-node@v4 -> success
  step: Post Run astral-sh/setup-uv@v5 -> success
  step: Post Run actions/checkout@v4 -> success
  step: Complete job -> success
```
## 日志尾部（pytest-win.log，最后 150 行）
```
s....................................................................... [  2%]
..........s....................ssssssssssss............................. [  4%]
....sssssss............................................................. [  7%]
........................................................................ [  9%]
....................................................s................... [ 12%]
........................................................................ [ 14%]
........................................................................ [ 16%]
........................................................................ [ 19%]
...........................................................s............ [ 21%]
.....s...............................sssssssss.......................... [ 24%]
.sss.....ss................s............................................ [ 26%]
........................................................................ [ 29%]
........................................................................ [ 31%]
........................................................................ [ 33%]
................................s...ssss..........s..................... [ 36%]
.................ss.ss.s...s...s......s..s...s..s..sssss.s.............. [ 38%]
........................................................................ [ 41%]
........................................................................ [ 43%]
........................................................................ [ 46%]
........................................................................ [ 48%]
........................................................................ [ 50%]
........................................................................ [ 53%]
........................................................................ [ 55%]
........................................................................ [ 58%]
..................................sssss................................. [ 60%]
........................................................................ [ 62%]
........................................................................ [ 65%]
........................................................................ [ 67%]
........................................................................ [ 70%]
........................................................................ [ 72%]
........................................................................ [ 75%]
..............................ss........................................ [ 77%]
........................................................................ [ 79%]
........................................................................ [ 82%]
........................................................................ [ 84%]
........................................................................ [ 87%]
........................................................................ [ 89%]
........................................................................ [ 92%]
........................................................................ [ 94%]
........................................................................ [ 96%]
................................s....X.................................. [ 99%]
.....................                                                    [100%]
============================== warnings summary ===============================
tests/test_attachment_multimodal.py::test_register_attachment_local_png_file
  D:\a\digital-life-app\digital-life-app\interfaces\tools\vision_tool.py:139: DeprecationWarning: 'imghdr' is deprecated and slated for removal in Python 3.13
    import imghdr

tests/test_channel_config_convergence.py::test_gate_runs_before_the_adapter_import
  C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\site-packages\lark_oapi\ws\pb\google\protobuf\internal\well_known_types.py:91: DeprecationWarning: datetime.datetime.utcfromtimestamp() is deprecated and scheduled for removal in a future version. Use timezone-aware objects to represent datetimes in UTC: datetime.datetime.fromtimestamp(timestamp, datetime.UTC).
    _EPOCH_DATETIME_NAIVE = datetime.datetime.utcfromtimestamp(0)

tests/test_channel_config_convergence.py::test_gate_runs_before_the_adapter_import
  C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\site-packages\lark_oapi\ws\client.py:35: DeprecationWarning: There is no current event loop
    loop = asyncio.get_event_loop()

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
2902 passed, 70 skipped, 1 xpassed, 3 warnings in 372.68s (0:06:12)
```
