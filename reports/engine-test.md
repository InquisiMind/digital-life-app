# engine-test @ 4987ecc (engine-windows-test)
- run: https://github.com/InquisiMind/digital-life-app/actions/runs/46796123434

## job/step 结论
```
job: windows-build -> in_progress
  step: Set up job -> success
  step: Run actions/checkout@v4 -> success
  step: Run astral-sh/setup-uv@v5 -> success
  step: Run actions/setup-node@v4 -> success
  step: Run dtolnay/rust-toolchain@stable -> success
  step: Run swatinem/rust-cache@v2 -> success
  step: Package resources (runtime/deps/engine) -> success
  step: Cargo build (release, limited jobs) -> success
  step: Build NSIS installer -> in_progress
  step: Upload installer -> pending
  step: Publish report to ci-report branch -> pending
  step: Post Run swatinem/rust-cache@v2 -> pending
  step: Post Run actions/setup-node@v4 -> pending
  step: Post Run astral-sh/setup-uv@v5 -> pending
  step: Post Run actions/checkout@v4 -> pending
job: engine-windows-test -> in_progress
  step: Set up job -> success
  step: Run actions/checkout@v4 -> success
  step: Run actions/setup-python@v5 -> success
  step: Install engine + capabilities + dev -> success
  step: Run engine test suite -> success
  step: Engine smoke (/health) -> success
  step: Publish report to ci-report branch -> in_progress
  step: Post Run actions/setup-python@v5 -> pending
  step: Post Run actions/checkout@v4 -> pending
```
## 日志尾部（pytest-win.log）
```
s....................................................................... [  4%]
..........s....................ssssssssssss............................s [  9%]
ssssss.................................................................. [ 13%]
........................................................................ [ 18%]
.s...........................................................F.......... [ 22%]
........................................................................ [ 27%]
........................................................................ [ 31%]
....................................ssssssssssssss...................... [ 36%]
................FF.......s.............................................. [ 40%]
........................................................................ [ 45%]
............................................ssss........................ [ 49%]
.....................ss.ss.s...s........................................ [ 54%]
........................................................................ [ 58%]
........................................................................ [ 63%]
..........................................................sssss......... [ 67%]
........................................................................ [ 72%]
...................................................F.................... [ 76%]
........................................................................ [ 81%]
.....ss................................................................. [ 85%]
........................................................................ [ 90%]
........................................................................ [ 94%]
........................................................................ [ 99%]
..........                                                               [100%]
================================== FAILURES ===================================
___________________ test_synth_one_doubao_falls_back_local ____________________
tests\test_doubao_tts.py:346: in boom
    raise RuntimeError("doubao down")
E   RuntimeError: doubao down

During handling of the above exception, another exception occurred:
tests\test_doubao_tts.py:351: in test_synth_one_doubao_falls_back_local
    data, ext = vo._synth_one("\u4f60\u597d", "doubao:x", "+0%", "iid")
                ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
infrastructure\perception\voice_output.py:1304: in _synth_one
    return _terminal_fallback(text)
           ^^^^^^^^^^^^^^^^^^^^^^^^
infrastructure\perception\voice_output.py:1782: in _terminal_fallback
    raise RuntimeError("tts \u7ec8\u70b9\u515c\u5e95\u4e0d\u53ef\u7528\uff08say \u7f3a\u5931\u4e14 kokoro \u672a\u8d77\uff09")
E   RuntimeError: tts \u7ec8\u70b9\u515c\u5e95\u4e0d\u53ef\u7528\uff08say \u7f3a\u5931\u4e14 kokoro \u672a\u8d77\uff09
------------------------------ Captured log call ------------------------------
WARNING  infrastructure.perception.voice_output:voice_output.py:1297 doubao synth failed: doubao down (\u4f60\u597d) \u2014 fallback local\nWARNING  infrastructure.perception.voice_output:voice_output.py:210 TTS engine fallback: doubao -> local (iid=iid)
_______________ test_synth_one_qwen3_fallback_when_unavailable ________________
tests\test_local_speech.py:97: in test_synth_one_qwen3_fallback_when_unavailable
    data, ext = vo._synth_one("\u5728\u5462", "qwen3:vivian", "", "iid-x")
                ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
infrastructure\perception\voice_output.py:1347: in _synth_one
    return _terminal_fallback(text)
           ^^^^^^^^^^^^^^^^^^^^^^^^
infrastructure\perception\voice_output.py:1782: in _terminal_fallback
    raise RuntimeError("tts \u7ec8\u70b9\u515c\u5e95\u4e0d\u53ef\u7528\uff08say \u7f3a\u5931\u4e14 kokoro \u672a\u8d77\uff09")
E   RuntimeError: tts \u7ec8\u70b9\u515c\u5e95\u4e0d\u53ef\u7528\uff08say \u7f3a\u5931\u4e14 kokoro \u672a\u8d77\uff09
------------------------------ Captured log call ------------------------------
WARNING  infrastructure.perception.voice_output:voice_output.py:1334 qwen3-tts \u4e0d\u53ef\u7528\uff08\u7f3a mlx-audio \u6216\u6a21\u578b\uff09\u2014 fallback local
_________________ test_synth_one_qwen3_broken_engine_fallback _________________
tests\test_local_speech.py:114: in test_synth_one_qwen3_broken_engine_fallback
    data, ext = vo._synth_one("\u5728\u5462", "qwen3:", "", "iid-x")
                ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
infrastructure\perception\voice_output.py:1347: in _synth_one
    return _terminal_fallback(text)
           ^^^^^^^^^^^^^^^^^^^^^^^^
infrastructure\perception\voice_output.py:1782: in _terminal_fallback
    raise RuntimeError("tts \u7ec8\u70b9\u515c\u5e95\u4e0d\u53ef\u7528\uff08say \u7f3a\u5931\u4e14 kokoro \u672a\u8d77\uff09")
E   RuntimeError: tts \u7ec8\u70b9\u515c\u5e95\u4e0d\u53ef\u7528\uff08say \u7f3a\u5931\u4e14 kokoro \u672a\u8d77\uff09
------------------------------ Captured log call ------------------------------
WARNING  infrastructure.perception.voice_output:voice_output.py:1340 qwen3 synth failed: model load failed (\u5728\u5462) \u2014 fallback local
_____________ test_dangling_import_checker_catches_the_real_case ______________
tests\test_tool_modules_import.py:181: in test_dangling_import_checker_catches_the_real_case
    assert found == ["domain/capability_tools.py:1 from domain.sense_tools import _burn"], found
E   AssertionError: ['domain\\capability_tools.py:1 from domain.sense_tools import _burn']
E   assert ['domain\\cap...import _burn'] == ['domain/capa...import _burn']
E     
E     At index 0 diff: 'domain\\capability_tools.py:1 from domain.sense_tools import _burn' != 'domain/capability_tools.py:1 from domain.sense_tools import _burn'
E     
E     Full diff: (-: missing in left side, +: extra in left side)
E       [
E     -     'domain/capability_tools.py:1 from domain.sense_tools import _burn',
E     ?            ^
E     +     'domain\\capability_tools.py:1 from domain.sense_tools import _burn',
E     ?            ^^
E       ]
============================== warnings summary ===============================
tests/test_attachment_multimodal.py::test_register_attachment_local_png_file
  D:\a\digital-life-app\digital-life-app\interfaces\tools\vision_tool.py:138: DeprecationWarning: 'imghdr' is deprecated and slated for removal in Python 3.13
    import imghdr

tests/test_channel_config_convergence.py::test_build_feishu_reads_app_id_from_channels
  C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\site-packages\lark_oapi\ws\pb\google\protobuf\internal\well_known_types.py:91: DeprecationWarning: datetime.datetime.utcfromtimestamp() is deprecated and scheduled for removal in a future version. Use timezone-aware objects to represent datetimes in UTC: datetime.datetime.fromtimestamp(timestamp, datetime.UTC).
    _EPOCH_DATETIME_NAIVE = datetime.datetime.utcfromtimestamp(0)

tests/test_channel_config_convergence.py::test_build_feishu_reads_app_id_from_channels
  C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\site-packages\lark_oapi\ws\client.py:35: DeprecationWarning: There is no current event loop
    loop = asyncio.get_event_loop()

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
=========================== short test summary info ===========================
FAILED tests/test_doubao_tts.py::test_synth_one_doubao_falls_back_local - RuntimeError: tts \u7ec8\u70b9\u515c\u5e95\u4e0d\u53ef\u7528\uff08say \u7f3a\u5931\u4e14 kokoro \u672a\u8d77\uff09
FAILED tests/test_local_speech.py::test_synth_one_qwen3_fallback_when_unavailable - RuntimeError: tts \u7ec8\u70b9\u515c\u5e95\u4e0d\u53ef\u7528\uff08say \u7f3a\u5931\u4e14 kokoro \u672a\u8d77\uff09
FAILED tests/test_local_speech.py::test_synth_one_qwen3_broken_engine_fallback - RuntimeError: tts \u7ec8\u70b9\u515c\u5e95\u4e0d\u53ef\u7528\uff08say \u7f3a\u5931\u4e14 kokoro \u672a\u8d77\uff09
FAILED tests/test_tool_modules_import.py::test_dangling_import_checker_catches_the_real_case - AssertionError: ['domain\\capability_tools.py:1 from domain.sense_tools import _burn']
assert ['domain\\cap...import _burn'] == ['domain/capa...import _burn']
  
  At index 0 diff: 'domain\\capability_tools.py:1 from domain.sense_tools import _burn' != 'domain/capability_tools.py:1 from domain.sense_tools import _burn'
  
  Full diff: (-: missing in left side, +: extra in left side)
    [
  -     'domain/capability_tools.py:1 from domain.sense_tools import _burn',
  ?            ^
  +     'domain\\capability_tools.py:1 from domain.sense_tools import _burn',
  ?            ^^
    ]
4 failed, 1536 passed, 55 skipped, 3 warnings in 164.02s (0:02:44)
```
