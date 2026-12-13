# engine-test @ 2a1ea0a (engine-windows-test)
- run: https://github.com/InquisiMind/digital-life-app/actions/runs/49060982259

## job/step 结论
```
job: engine-windows-test -> in_progress
  step: Set up job -> success
  step: Run actions/checkout@v4 -> success
  step: Run actions/setup-python@v5 -> success
  step: Install engine + capabilities + dev -> success
  step: Run engine test suite -> failure
  step: Engine smoke (/health) -> success
  step: Upload test log -> success
  step: Publish report to ci-report branch -> in_progress
  step: Post Run actions/setup-python@v5 -> pending
  step: Post Run actions/checkout@v4 -> pending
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
  step: Build NSIS installer -> in_progress
  step: Install + smoke test（真装真跑，两种安装路径各一遍） -> pending
  step: Upload installer -> pending
  step: Upload smoke report + screenshots -> pending
  step: Upload build logs -> pending
  step: Publish reports to ci-report branch -> pending
  step: Verdict：壳单测有失败 → 这次出的包不可用 -> pending
  step: Post Run swatinem/rust-cache@v2 -> pending
  step: Post Run actions/setup-node@v4 -> pending
  step: Post Run astral-sh/setup-uv@v5 -> pending
  step: Post Run actions/checkout@v4 -> pending
```
## 日志尾部（pytest-win.log，最后 150 行）
```
s....................................................................... [  2%]
........s....................ssssssssssss............................... [  5%]
..sssssss............................................................... [  8%]
........................................................................ [ 11%]
.............................................s.......................... [ 14%]
....................................s................................... [ 17%]
........................................................................ [ 20%]
...F.................................................................... [ 23%]
..........................................s.................s........... [ 26%]
....................sssssssss...........................sss.....ss...... [ 29%]
.......s................................................................ [ 32%]
........................................................................ [ 35%]
........................................................................ [ 38%]
........................F....................s...ssss................... [ 41%]
..........................ss.ss.s...s...s......s..s...s..s..sssss.s..... [ 44%]
........................................................................ [ 47%]
........................................................................ [ 50%]
........................................................................ [ 53%]
........................................................................ [ 56%]
........................................................................ [ 59%]
........................................................................ [ 62%]
sssss................................................................... [ 65%]
........................................................................ [ 68%]
........................................................................ [ 71%]
........................................................................ [ 74%]
...........................................ss........................... [ 77%]
........................................................................ [ 80%]
........................................................................ [ 82%]
........................................................................ [ 85%]
........................................................................ [ 88%]
........................................................................ [ 91%]
........................................................................ [ 94%]
......................................................................s. [ 97%]
...X..................................................                   [100%]
================================== FAILURES ===================================
_________________ test_t0_budget_counts_compact_form_not_raw __________________
tests\test_experience_renderer.py:407: in test_t0_budget_counts_compact_form_not_raw
    assert not any("\u5df2\u538b\u7f29\u7701\u7565" in (m.get("content") or "") for m in out["raw_messages"]), (
E   AssertionError: \u538b\u7f29\u540e\u5f62\u6001\u6ca1\u8d85\u9884\u7b97\u5c31\u4e0d\u8bb8\u622a\u2014\u2014\u65e7\u53e3\u5f84\u91cf\u539f\u6587\u4f1a\u5728\u8fd9\u91cc\u8bef\u622a
E   assert not True
E    +  where True = any(<generator object test_t0_budget_counts_compact_form_not_raw.<locals>.<genexpr> at 0x000001FBCFF52A40>)
____________ test_verify_flags_a_native_root_that_no_pth_attached _____________
tests\test_packaging_stage.py:795: in test_verify_flags_a_native_root_that_no_pth_attached
    assert rc == 1, out
E   AssertionError:   \u5df2\u628a\u89e3\u91ca\u5668\u81ea\u5e26\u7684 site-packages \u6458\u51fa\u67e5\u627e\u8def\u5f84\uff082 \u9879\uff09\u2014\u2014\u53ea\u8ba4\u5305\u91cc\u7684\u4f9d\u8d56
E       \u539f\u751f\u6269\u5c55 1 \u4e2a\u6838\u5bf9\u901a\u8fc7\uff08\u767b\u8bb0\u7684\u5728\u76d8\u3001\u6839\u5c42\u7684\u53ef\u8fbe\uff09
E       \u5907\u6599\u81ea\u68c0\u901a\u8fc7\uff1a3.12.10\uff0c\u5f15\u64ce 5 \u4e2a\u6587\u4ef6\u7f16\u8bd1\u8fc7\uff0c1 \u4e2a\u4f9d\u8d56\u5305\uff0c19 \u4e2a\u5173\u952e\u5305\u771f import \u8fc7
E     
E   assert 0 == 1
---------------------------- Captured stdout call -----------------------------
  deps \u5df2\u6309 site \u76ee\u5f55\u767b\u8bb0\uff08sitecustomize.py \u5c31\u4f4d\uff1adeps \u91cc\u7684 .pth \u751f\u6548\uff09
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
=========================== short test summary info ===========================
FAILED tests/test_experience_renderer.py::test_t0_budget_counts_compact_form_not_raw - AssertionError: \u538b\u7f29\u540e\u5f62\u6001\u6ca1\u8d85\u9884\u7b97\u5c31\u4e0d\u8bb8\u622a\u2014\u2014\u65e7\u53e3\u5f84\u91cf\u539f\u6587\u4f1a\u5728\u8fd9\u91cc\u8bef\u622a\nassert not True\n +  where True = any(<generator object test_t0_budget_counts_compact_form_not_raw.<locals>.<genexpr> at 0x000001FBCFF52A40>)
FAILED tests/test_packaging_stage.py::test_verify_flags_a_native_root_that_no_pth_attached - AssertionError:   \u5df2\u628a\u89e3\u91ca\u5668\u81ea\u5e26\u7684 site-packages \u6458\u51fa\u67e5\u627e\u8def\u5f84\uff082 \u9879\uff09\u2014\u2014\u53ea\u8ba4\u5305\u91cc\u7684\u4f9d\u8d56\n    \u539f\u751f\u6269\u5c55 1 \u4e2a\u6838\u5bf9\u901a\u8fc7\uff08\u767b\u8bb0\u7684\u5728\u76d8\u3001\u6839\u5c42\u7684\u53ef\u8fbe\uff09\n    \u5907\u6599\u81ea\u68c0\u901a\u8fc7\uff1a3.12.10\uff0c\u5f15\u64ce 5 \u4e2a\u6587\u4ef6\u7f16\u8bd1\u8fc7\uff0c1 \u4e2a\u4f9d\u8d56\u5305\uff0c19 \u4e2a\u5173\u952e\u5305\u771f import \u8fc7\n  \nassert 0 == 1
2 failed, 2357 passed, 70 skipped, 1 xpassed, 3 warnings in 298.38s (0:04:58)
```
