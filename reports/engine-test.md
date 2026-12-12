# engine-test @ 5566af2 (engine-windows-test)
- run: https://github.com/InquisiMind/digital-life-app/actions/runs/48930549118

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
job: windows-build -> failure
  step: Set up job -> success
  step: Run actions/checkout@v4 -> success
  step: Run astral-sh/setup-uv@v5 -> success
  step: Run actions/setup-node@v4 -> success
  step: Run dtolnay/rust-toolchain@stable -> success
  step: Run swatinem/rust-cache@v2 -> success
  step: Package resources (runtime/deps/engine + 备料自检 + 出机安检) -> failure
  step: Cargo build (release, limited jobs) -> skipped
  step: Shell unit tests (cargo test --release) -> skipped
  step: Built binary carries no builder identity -> skipped
  step: Build NSIS installer -> skipped
  step: Upload installer -> skipped
  step: Install + smoke test（真装真跑，两种安装路径各一遍） -> skipped
  step: Upload smoke report + screenshots -> success
  step: Upload build logs -> success
  step: Publish reports to ci-report branch -> success
  step: Verdict：壳单测有失败 → 这次出的包不可用 -> skipped
  step: Post Run swatinem/rust-cache@v2 -> skipped
  step: Post Run actions/setup-node@v4 -> skipped
  step: Post Run astral-sh/setup-uv@v5 -> skipped
  step: Post Run actions/checkout@v4 -> success
  step: Complete job -> success
```
## 日志尾部（pytest-win.log，最后 150 行）
```
s....................................................................... [  2%]
........s....................ssssssssssss............................... [  5%]
..sssssss............................................................... [  8%]
........................................................................ [ 11%]
............................................s........................... [ 14%]
...................................s.................................... [ 17%]
........................................................................ [ 20%]
........................................................................ [ 23%]
.............................................F.....s.................... [ 26%]
...........sssssssss...................................ss.............s. [ 29%]
........................................................................ [ 32%]
........................................................................ [ 35%]
........................................................................ [ 38%]
........................s...ssss........................................ [ 41%]
.....ss.ss.s...s......s..s...s..s..sssss.s.....F........................ [ 44%]
........................................................................ [ 47%]
........................................................................ [ 50%]
........................................................................ [ 53%]
........................................................................ [ 56%]
........................................................................ [ 59%]
...............................................sssss.................... [ 62%]
........................................................................ [ 65%]
........................................................................ [ 68%]
........................................................................ [ 71%]
........................................................................ [ 74%]
..................ss.................................................... [ 77%]
........................................................................ [ 80%]
........................................................................ [ 83%]
........................................................................ [ 86%]
................................................F....................... [ 89%]
........................................................................ [ 92%]
........................................................................ [ 95%]
.............................................s....X........F............ [ 98%]
..........................                                               [100%]
================================== FAILURES ===================================
__________ test_lifecycle_reports_files_left_behind_after_uninstall ___________
tests\test_installer_smoke.py:732: in test_lifecycle_reports_files_left_behind_after_uninstall
    assert "1 \u4e2a\u6587\u4ef6" in failed[0]["detail"] and "deps/pkg/__pycache__/mod.cpython-312.pyc" in failed[0]["detail"]
E   AssertionError: assert ('1 \u4e2a\u6587\u4ef6' in '\u8fd8\u5269 1 \u4e2a\u6587\u4ef6\u30010.0 MB\uff08\u88c5\u5b8c\u65f6 1 \u4e2a\uff09\uff0c\u4f8b\u5982\uff1adeps\\\\pkg\\\\__pycache__\\\\mod.cpython-312.pyc' and 'deps/pkg/__pycache__/mod.cpython-312.pyc' in '\u8fd8\u5269 1 \u4e2a\u6587\u4ef6\u30010.0 MB\uff08\u88c5\u5b8c\u65f6 1 \u4e2a\uff09\uff0c\u4f8b\u5982\uff1adeps\\\\pkg\\\\__pycache__\\\\mod.cpython-312.pyc')
---------------------------- Captured stdout call -----------------------------
  \u2705 \u9759\u9ed8\u5b89\u88c5\u5b8c\u6210\uff08\u4e3b\u7a0b\u5e8f\u5c31\u4f4d\uff09 \u2014\u2014 C:\\Users\\runneradmin\\AppData\\Local\\Temp\\pytest-of-runneradmin\\pytest-0\\test_lifecycle_reports_files_l0\\Users\\\u5f20\u4e09\\AppData\\Local\\Digital Life\\digital-life.exe\uff08\u7b2c 1 \u6b21\u8be2\u95ee\uff09\n  \u2705 \u5f15\u64ce\u5065\u5eb7\uff08/health\uff09 \u2014\u2014 status=ok\uff08\u7b2c 1 \u6b21\u8be2\u95ee\uff09\n  \u2705 \u51fa\u5382\u9884\u7f6e\u5df2\u5efa\uff08\u5c0f\u6ee1 + \u5c0f\u529b\uff09 \u2014\u2014 \u5c0f\u6ee1\u3001\u5c0f\u529b\uff08\u7b2c 1 \u6b21\u8be2\u95ee\uff09\n  \u2705 \u4e3b\u9875\u9762\u80fd\u53d6\uff08/app\uff09 \u2014\u2014 \u72b6\u6001 200\uff0c80,026 \u5b57\u7b26\n  \u2705 \u6307\u6807\u63a5\u53e3\uff08/api/app/metrics\uff09 \u2014\u2014 \u5f15\u64ce\u5e38\u9a7b\u5185\u5b58 123.4 MB\n  \u2705 \u9875\u9762\u4f53\u68c0\uff08\u58f3\u7684\u80fd\u529b\u58f0\u660e + \u622a\u56fe\uff09 \u2014\u2014 os=windows\uff0c\u8bed\u97f3 native=False\uff0c\u53ef\u89c1\u6587\u5b57 800 \u5b57\uff0c\u622a\u56fe smoke-app.png\n  \u2705 shell-stderr.log \u6ca1\u6709\u786c\u4f24 \u2014\u2014 2 \u884c\uff0c\u6ca1\u6709\u5d29\u6e83/\u7f3a\u6a21\u5757/\u7f16\u7801\u9519\n  \u2705 shell-engine.log \u6ca1\u6709\u786c\u4f24 \u2014\u2014 1 \u884c\uff0c\u6ca1\u6709\u5d29\u6e83/\u7f3a\u6a21\u5757/\u7f16\u7801\u9519\n  \u26a0\ufe0f stdout.log \u843d\u76d8 \u2014\u2014 \u5b9e\u4f8b\u8f93\u51fa\u65e5\u5fd7\u8fd8\u6ca1\u6709\u2014\u2014\u6ca1\u6709\u5b9e\u4f8b\u8d77\u8fc7\uff0c\u6216 supervisor \u6ca1\u628a\u8f93\u51fa\u843d\u76d8\n  \u2705 \u58f3\u65e5\u5fd7\u6709\u300c\u2500\u2500 shell start\u300d \u2014\u2014 \u6709\n  \u2705 \u58f3\u65e5\u5fd7\u6709\u300c[engine] spawned pid=\u300d \u2014\u2014 \u6709\n  \u2705 \u786c\u6740\u58f3\u540e\u5f15\u64ce\u6811\u8ddf\u7740\u6536\u6389\uff08\u4e0d\u7559\u5b64\u513f\uff09 \u2014\u2014 \u4e00\u4e2a\u8fdb\u7a0b\u90fd\u4e0d\u5269\uff08\u7b2c 1 \u6b21\u8be2\u95ee\uff09\n  \u2705 \u518d\u6b21\u542f\u52a8\uff1a\u5f15\u64ce\u6062\u590d \u2014\u2014 ok\uff08\u7b2c 1 \u6b21\u8be2\u95ee\uff09\n  \u2705 \u5355\u5b9e\u4f8b\uff1a\u5f00\u7b2c\u4e8c\u4efd\u81ea\u5df1\u9000\u51fa\u3001\u7b2c\u4e00\u4efd\u4e0d\u53d7\u5f71\u54cd \u2014\u2014 \u7b2c\u4e8c\u4efd\u9000\u51fa\u7801 0\uff1b\u7b2c\u4e00\u4efd\u5065\u5728\n  \u2705 \u6536\u5c3e\uff1a\u5f15\u64ce\u6811\u5168\u90e8\u9000\u51fa \u2014\u2014 \u4e00\u4e2a\u8fdb\u7a0b\u90fd\u4e0d\u5269\uff08\u7b2c 1 \u6b21\u8be2\u95ee\uff09\n  \u2705 \u6536\u5c3e\uff1a\u6d4f\u89c8\u5668\u5185\u6838\u8fdb\u7a0b\uff08WebView2\uff09\u4e5f\u9000\u51fa \u2014\u2014 \u6d4f\u89c8\u5668\u5185\u6838\u8fdb\u7a0b\u4e5f\u90fd\u9000\u4e86\uff08\u7b2c 1 \u6b21\u8be2\u95ee\uff09\n  \u2705 shell-stderr.log \u6ca1\u6709\u786c\u4f24\xb7 \u542b\u518d\u6b21\u542f\u52a8 \u2014\u2014 2 \u884c\uff0c\u6ca1\u6709\u5d29\u6e83/\u7f3a\u6a21\u5757/\u7f16\u7801\u9519\n  \u2705 shell-engine.log \u6ca1\u6709\u786c\u4f24\xb7 \u542b\u518d\u6b21\u542f\u52a8 \u2014\u2014 1 \u884c\uff0c\u6ca1\u6709\u5d29\u6e83/\u7f3a\u6a21\u5757/\u7f16\u7801\u9519\n  \u26a0\ufe0f stdout.log \u843d\u76d8\xb7 \u542b\u518d\u6b21\u542f\u52a8 \u2014\u2014 \u5b9e\u4f8b\u8f93\u51fa\u65e5\u5fd7\u8fd8\u6ca1\u6709\u2014\u2014\u6ca1\u6709\u5b9e\u4f8b\u8d77\u8fc7\uff0c\u6216 supervisor \u6ca1\u628a\u8f93\u51fa\u843d\u76d8\n  \u2705 \u58f3\u65e5\u5fd7\u6709\u300c\u2500\u2500 shell start\u300d\xb7 \u542b\u518d\u6b21\u542f\u52a8 \u2014\u2014 \u6709\n  \u2705 \u58f3\u65e5\u5fd7\u6709\u300c[engine] spawned pid=\u300d\xb7 \u542b\u518d\u6b21\u542f\u52a8 \u2014\u2014 \u6709\n  \u2705 \u9759\u9ed8\u5378\u8f7d\u5b8c\u6210\uff08\u4e3b\u7a0b\u5e8f\u79fb\u9664\uff09 \u2014\u2014 \u4e3b\u7a0b\u5e8f\u5df2\u79fb\u9664\uff08\u7b2c 1 \u6b21\u8be2\u95ee\uff09\n  \u274c \u5378\u8f7d\u540e\u5b89\u88c5\u76ee\u5f55\u5df2\u6e05\u7a7a \u2014\u2014 \u8fd8\u5269 1 \u4e2a\u6587\u4ef6\u30010.0 MB\uff08\u88c5\u5b8c\u65f6 1 \u4e2a\uff09\uff0c\u4f8b\u5982\uff1adeps\\pkg\\__pycache__\\mod.cpython-312.pyc\n  \u2705 \u5378\u8f7d\u540e\u6ca1\u6709\u6b8b\u7559\u8fdb\u7a0b \u2014\u2014 \u65e0
__________________ test_posix_names_really_absent_on_windows __________________
tests\test_platform_compat_boundary.py:231: in test_posix_names_really_absent_on_windows
    with pytest.raises(ModuleNotFoundError):
         ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
E   Failed: DID NOT RAISE ModuleNotFoundError
__________________________ test_stage_accumulates_ms __________________________
tests\test_wake_assemble_timing.py:20: in test_stage_accumulates_ms
    assert ag._stage_times["recall"] >= 5        # ~10ms \u8ba1\u5165\uff08\u4e0b\u9650\u7559\u8c03\u5ea6\u4f59\u91cf\uff09
    ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
E   assert 0.0 >= 5
_________________ TestAdopt.test_stop_instance_kills_adopted __________________
tests\test_worker_adopt.py:114: in test_stop_instance_kills_adopted
    assert proc.poll() is not None  # \u5df2\u9000\u51fa
    ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
E   AssertionError: assert None is not None
E    +  where None = poll()
E    +    where poll = <Popen: returncode: None args: ['C:\\hostedtoolcache\\windows\\Python\\3.12....>.poll
============================== warnings summary ===============================
tests/test_attachment_multimodal.py::test_register_attachment_local_png_file
  D:\a\digital-life-app\digital-life-app\interfaces\tools\vision_tool.py:139: DeprecationWarning: 'imghdr' is deprecated and slated for removal in Python 3.13
    import imghdr

tests/test_channel_config_convergence.py::test_build_feishu_reads_app_id_from_channels
  C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\site-packages\lark_oapi\ws\pb\google\protobuf\internal\well_known_types.py:91: DeprecationWarning: datetime.datetime.utcfromtimestamp() is deprecated and scheduled for removal in a future version. Use timezone-aware objects to represent datetimes in UTC: datetime.datetime.fromtimestamp(timestamp, datetime.UTC).
    _EPOCH_DATETIME_NAIVE = datetime.datetime.utcfromtimestamp(0)

tests/test_channel_config_convergence.py::test_build_feishu_reads_app_id_from_channels
  C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\site-packages\lark_oapi\ws\client.py:35: DeprecationWarning: There is no current event loop
    loop = asyncio.get_event_loop()

tests/test_platform_compat_boundary.py::test_posix_names_really_absent_on_windows
  C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\importlib\__init__.py:90: DeprecationWarning: 'pipes' is deprecated and slated for removal in Python 3.13
    return _bootstrap._gcd_import(name[level:], package, level)

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
=========================== short test summary info ===========================
FAILED tests/test_installer_smoke.py::test_lifecycle_reports_files_left_behind_after_uninstall - AssertionError: assert ('1 \u4e2a\u6587\u4ef6' in '\u8fd8\u5269 1 \u4e2a\u6587\u4ef6\u30010.0 MB\uff08\u88c5\u5b8c\u65f6 1 \u4e2a\uff09\uff0c\u4f8b\u5982\uff1adeps\\\\pkg\\\\__pycache__\\\\mod.cpython-312.pyc' and 'deps/pkg/__pycache__/mod.cpython-312.pyc' in '\u8fd8\u5269 1 \u4e2a\u6587\u4ef6\u30010.0 MB\uff08\u88c5\u5b8c\u65f6 1 \u4e2a\uff09\uff0c\u4f8b\u5982\uff1adeps\\\\pkg\\\\__pycache__\\\\mod.cpython-312.pyc')
FAILED tests/test_platform_compat_boundary.py::test_posix_names_really_absent_on_windows - Failed: DID NOT RAISE ModuleNotFoundError
FAILED tests/test_wake_assemble_timing.py::test_stage_accumulates_ms - assert 0.0 >= 5
FAILED tests/test_worker_adopt.py::TestAdopt::test_stop_instance_kills_adopted - AssertionError: assert None is not None
 +  where None = poll()
 +    where poll = <Popen: returncode: None args: ['C:\\hostedtoolcache\\windows\\Python\\3.12....>.poll
4 failed, 2332 passed, 65 skipped, 1 xpassed, 4 warnings in 335.67s (0:05:35)
```
