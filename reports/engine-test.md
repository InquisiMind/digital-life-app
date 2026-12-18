# engine-test @ ce0d9a4 (engine-windows-test)
- run: https://github.com/InquisiMind/digital-life-app/actions/runs/50241727999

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
.........................FFFFF.......................................... [ 72%]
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
================================== FAILURES ===================================
____________________ test_timeline_rows_show_three_states _____________________
tests\test_tool_yield_page.py:223: in test_timeline_rows_show_three_states
    R = _run(_TIMELINE)
        ^^^^^^^^^^^^^^^
tests\test_tool_yield_page.py:107: in _run
    r = subprocess.run(["node", "-"], input=script, capture_output=True, text=True, timeout=60)
        ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\subprocess.py:550: in run
    stdout, stderr = process.communicate(input, timeout=timeout)
                     ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\subprocess.py:1209: in communicate
    stdout, stderr = self._communicate(input, endtime, timeout)
                     ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\subprocess.py:1622: in _communicate
    self._stdin_write(input)
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\subprocess.py:1143: in _stdin_write
    self.stdin.write(input)
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\encodings\cp1252.py:19: in encode
    return codecs.charmap_encode(input,self.errors,encoding_table)[0]
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
E   UnicodeEncodeError: 'charmap' codec can't encode characters in position 2546-2547: character maps to <undefined>
_____________________ test_timeline_reload_can_be_forced ______________________
tests\test_tool_yield_page.py:237: in test_timeline_reload_can_be_forced
    R = _run(_TIMELINE)
        ^^^^^^^^^^^^^^^
tests\test_tool_yield_page.py:107: in _run
    r = subprocess.run(["node", "-"], input=script, capture_output=True, text=True, timeout=60)
        ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\subprocess.py:550: in run
    stdout, stderr = process.communicate(input, timeout=timeout)
                     ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\subprocess.py:1209: in communicate
    stdout, stderr = self._communicate(input, endtime, timeout)
                     ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\subprocess.py:1622: in _communicate
    self._stdin_write(input)
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\subprocess.py:1143: in _stdin_write
    self.stdin.write(input)
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\encodings\cp1252.py:19: in encode
    return codecs.charmap_encode(input,self.errors,encoding_table)[0]
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
E   UnicodeEncodeError: 'charmap' codec can't encode characters in position 2546-2547: character maps to <undefined>
_____ test_live_step_follows_a_background_job_without_clearing_the_header _____
tests\test_tool_yield_page.py:332: in test_live_step_follows_a_background_job_without_clearing_the_header
    R = _run(_LIVE)
        ^^^^^^^^^^^
tests\test_tool_yield_page.py:107: in _run
    r = subprocess.run(["node", "-"], input=script, capture_output=True, text=True, timeout=60)
        ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\subprocess.py:550: in run
    stdout, stderr = process.communicate(input, timeout=timeout)
                     ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\subprocess.py:1209: in communicate
    stdout, stderr = self._communicate(input, endtime, timeout)
                     ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\subprocess.py:1622: in _communicate
    self._stdin_write(input)
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\subprocess.py:1143: in _stdin_write
    self.stdin.write(input)
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\encodings\cp1252.py:19: in encode
    return codecs.charmap_encode(input,self.errors,encoding_table)[0]
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
E   UnicodeEncodeError: 'charmap' codec can't encode characters in position 2546-2547: character maps to <undefined>
____________________ test_live_plain_calls_look_as_before _____________________
tests\test_tool_yield_page.py:342: in test_live_plain_calls_look_as_before
    R = _run(_LIVE)
        ^^^^^^^^^^^
tests\test_tool_yield_page.py:107: in _run
    r = subprocess.run(["node", "-"], input=script, capture_output=True, text=True, timeout=60)
        ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\subprocess.py:550: in run
    stdout, stderr = process.communicate(input, timeout=timeout)
                     ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\subprocess.py:1209: in communicate
    stdout, stderr = self._communicate(input, endtime, timeout)
                     ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\subprocess.py:1622: in _communicate
    self._stdin_write(input)
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\subprocess.py:1143: in _stdin_write
    self.stdin.write(input)
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\encodings\cp1252.py:19: in encode
    return codecs.charmap_encode(input,self.errors,encoding_table)[0]
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
E   UnicodeEncodeError: 'charmap' codec can't encode characters in position 2546-2547: character maps to <undefined>
_______________ test_timeline_kick_is_debounced_and_remembered ________________
tests\test_tool_yield_page.py:350: in test_timeline_kick_is_debounced_and_remembered
    R = _run(_LIVE)
        ^^^^^^^^^^^
tests\test_tool_yield_page.py:107: in _run
    r = subprocess.run(["node", "-"], input=script, capture_output=True, text=True, timeout=60)
        ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\subprocess.py:550: in run
    stdout, stderr = process.communicate(input, timeout=timeout)
                     ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\subprocess.py:1209: in communicate
    stdout, stderr = self._communicate(input, endtime, timeout)
                     ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\subprocess.py:1622: in _communicate
    self._stdin_write(input)
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\subprocess.py:1143: in _stdin_write
    self.stdin.write(input)
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\encodings\cp1252.py:19: in encode
    return codecs.charmap_encode(input,self.errors,encoding_table)[0]
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
E   UnicodeEncodeError: 'charmap' codec can't encode characters in position 2546-2547: character maps to <undefined>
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
FAILED tests/test_tool_yield_page.py::test_timeline_rows_show_three_states - UnicodeEncodeError: 'charmap' codec can't encode characters in position 2546-2547: character maps to <undefined>
FAILED tests/test_tool_yield_page.py::test_timeline_reload_can_be_forced - UnicodeEncodeError: 'charmap' codec can't encode characters in position 2546-2547: character maps to <undefined>
FAILED tests/test_tool_yield_page.py::test_live_step_follows_a_background_job_without_clearing_the_header - UnicodeEncodeError: 'charmap' codec can't encode characters in position 2546-2547: character maps to <undefined>
FAILED tests/test_tool_yield_page.py::test_live_plain_calls_look_as_before - UnicodeEncodeError: 'charmap' codec can't encode characters in position 2546-2547: character maps to <undefined>
FAILED tests/test_tool_yield_page.py::test_timeline_kick_is_debounced_and_remembered - UnicodeEncodeError: 'charmap' codec can't encode characters in position 2546-2547: character maps to <undefined>
5 failed, 2897 passed, 70 skipped, 1 xpassed, 3 warnings in 250.79s (0:04:10)
```
