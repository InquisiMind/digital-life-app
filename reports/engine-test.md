# engine-test @ cd38aac (engine-windows-test)
- run: https://github.com/InquisiMind/digital-life-app/actions/runs/49448441542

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
  step: Install + smoke test（真装真跑，两种安装路径各一遍） -> in_progress
  step: Upload installer -> pending
  step: Upload smoke report + screenshots -> pending
  step: Upload build logs -> pending
  step: Publish reports to ci-report branch -> pending
  step: Verdict：壳单测有失败 → 这次出的包不可用 -> pending
  step: Post Run swatinem/rust-cache@v2 -> pending
  step: Post Run actions/setup-node@v4 -> pending
  step: Post Run astral-sh/setup-uv@v5 -> pending
  step: Post Run actions/checkout@v4 -> pending
job: engine-windows-test -> in_progress
  step: Set up job -> success
  step: Run actions/checkout@v4 -> success
  step: Run actions/setup-python@v5 -> success
  step: Install engine + capabilities + dev -> success
  step: Run engine test suite -> failure
  step: Engine smoke (/health) -> success
  step: Upload test log -> in_progress
  step: Publish report to ci-report branch -> pending
  step: Post Run actions/setup-python@v5 -> pending
  step: Post Run actions/checkout@v4 -> pending
```
## 日志尾部（pytest-win.log，最后 150 行）
```
          ^^^^^^^^^^^^^^^^^^
E   AttributeError: module 'infrastructure.perception.voice_output' has no attribute '_doubao_creds'

The above exception was the direct cause of the following exception:
tests\test_voice_gates_adapter.py:906: in test_hub_setting_change_switches_mode_on_the_live_session
    monkeypatch.setattr("infrastructure.perception.voice_output._doubao_creds",
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\site-packages\_pytest\monkeypatch.py:109: in derive_importpath
    annotated_getattr(target, attr, ann=module)
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\site-packages\_pytest\monkeypatch.py:97: in annotated_getattr
    raise AttributeError(
E   AttributeError: 'module' object at infrastructure.perception.voice_output has no attribute '_doubao_creds'
____ test_session_alerts_for_live_stream_error_but_not_for_close_handshake ____
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\site-packages\_pytest\monkeypatch.py:95: in annotated_getattr
    obj = getattr(obj, name)
          ^^^^^^^^^^^^^^^^^^
E   AttributeError: module 'infrastructure.perception.voice_output' has no attribute '_doubao_creds'

The above exception was the direct cause of the following exception:
tests\test_volc_sauc.py:624: in test_session_alerts_for_live_stream_error_but_not_for_close_handshake
    monkeypatch.setattr(
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\site-packages\_pytest\monkeypatch.py:109: in derive_importpath
    annotated_getattr(target, attr, ann=module)
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\site-packages\_pytest\monkeypatch.py:97: in annotated_getattr
    raise AttributeError(
E   AttributeError: 'module' object at infrastructure.perception.voice_output has no attribute '_doubao_creds'
______________ test_session_builds_volc_stream_from_doubao_creds ______________
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\site-packages\_pytest\monkeypatch.py:95: in annotated_getattr
    obj = getattr(obj, name)
          ^^^^^^^^^^^^^^^^^^
E   AttributeError: module 'infrastructure.perception.voice_output' has no attribute '_doubao_creds'

The above exception was the direct cause of the following exception:
tests\test_volc_sauc.py:720: in test_session_builds_volc_stream_from_doubao_creds
    monkeypatch.setattr(
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\site-packages\_pytest\monkeypatch.py:109: in derive_importpath
    annotated_getattr(target, attr, ann=module)
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\site-packages\_pytest\monkeypatch.py:97: in annotated_getattr
    raise AttributeError(
E   AttributeError: 'module' object at infrastructure.perception.voice_output has no attribute '_doubao_creds'
______________ test_hub_volc_validation_passes_with_doubao_creds ______________
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\site-packages\_pytest\monkeypatch.py:95: in annotated_getattr
    obj = getattr(obj, name)
          ^^^^^^^^^^^^^^^^^^
E   AttributeError: module 'infrastructure.perception.voice_output' has no attribute '_doubao_creds'

The above exception was the direct cause of the following exception:
tests\test_volc_sauc.py:738: in test_hub_volc_validation_passes_with_doubao_creds
    monkeypatch.setattr(
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\site-packages\_pytest\monkeypatch.py:109: in derive_importpath
    annotated_getattr(target, attr, ann=module)
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\site-packages\_pytest\monkeypatch.py:97: in annotated_getattr
    raise AttributeError(
E   AttributeError: 'module' object at infrastructure.perception.voice_output has no attribute '_doubao_creds'
_____________ test_hub_volc_validation_fails_without_doubao_creds _____________
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\site-packages\_pytest\monkeypatch.py:95: in annotated_getattr
    obj = getattr(obj, name)
          ^^^^^^^^^^^^^^^^^^
E   AttributeError: module 'infrastructure.perception.voice_output' has no attribute '_doubao_creds'

The above exception was the direct cause of the following exception:
tests\test_volc_sauc.py:766: in test_hub_volc_validation_fails_without_doubao_creds
    monkeypatch.setattr(
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\site-packages\_pytest\monkeypatch.py:109: in derive_importpath
    annotated_getattr(target, attr, ann=module)
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\site-packages\_pytest\monkeypatch.py:97: in annotated_getattr
    raise AttributeError(
E   AttributeError: 'module' object at infrastructure.perception.voice_output has no attribute '_doubao_creds'
_____________________ test_hub_new_connection_evicts_old ______________________
tests\test_web_voice.py:249: in test_hub_new_connection_evicts_old
    ), patch(
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\unittest\mock.py:1467: in __enter__
    original, local = self.get_original()
                      ^^^^^^^^^^^^^^^^^^^
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\unittest\mock.py:1437: in get_original
    raise AttributeError(
E   AttributeError: <module 'infrastructure.perception.voice_output' from 'D:\\a\\digital-life-app\\digital-life-app\\infrastructure\\perception\\voice_output.py'> does not have the attribute '_doubao_creds'
_____ test_start_session_eviction_flush_records_history_without_deadlock ______
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\site-packages\_pytest\monkeypatch.py:95: in annotated_getattr
    obj = getattr(obj, name)
          ^^^^^^^^^^^^^^^^^^
E   AttributeError: module 'infrastructure.perception.voice_output' has no attribute '_doubao_creds'

The above exception was the direct cause of the following exception:
tests\test_web_voice.py:1792: in test_start_session_eviction_flush_records_history_without_deadlock
    monkeypatch.setattr(
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\site-packages\_pytest\monkeypatch.py:109: in derive_importpath
    annotated_getattr(target, attr, ann=module)
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\site-packages\_pytest\monkeypatch.py:97: in annotated_getattr
    raise AttributeError(
E   AttributeError: 'module' object at infrastructure.perception.voice_output has no attribute '_doubao_creds'
------------------------------ Captured log call ------------------------------
WARNING  infrastructure.perception.vad:vad.py:73 silero VAD model not found at D:\\a\\digital-life-app\\digital-life-app\\models\\vad\\silero_vad.onnx \u2014 fallback energy gate\nWARNING  infrastructure.perception.voice.ns:ns.py:55 ns denoiser init failed \u2014 \u5265\u79bb\u524d\u7aef\u9000\u56de\u539f\u8def\u5f84\nTraceback (most recent call last):\n  File "D:\\a\\digital-life-app\\digital-life-app\\infrastructure\\perception\\voice\\ns.py", line 45, in init_denoiser\n    den = make()\n          ^^^^^^\n  File "D:\\a\\digital-life-app\\digital-life-app\\infrastructure\\perception\\voice\\ns.py", line 31, in <lambda>\n    lambda: sherpa_onnx.OfflineSpeechDenoiser(\n            ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^\nRuntimeError: Load model from C:\\Users\\runneradmin\\AppData\\Local\\Temp\\pytest-of-runneradmin\\pytest-0\\test_start_session_eviction_fl0\\models\\ns\\gtcrn_simple.onnx failed:Load model C:\\Users\\runneradmin\\AppData\\Local\\Temp\\pytest-of-runneradmin\\pytest-0\\test_start_session_eviction_fl0\\models\\ns\\gtcrn_simple.onnx failed. File doesn't exist\nWARNING  infrastructure.perception.web_voice:web_voice.py:545 sensevoice \u6a21\u578b\u672a\u4e0b\u8f7d\u2014\u2014\u672c\u4f1a\u8bdd\u65e0\u8f6c\u5199\uff0c\u8bf7\u5230\u8bbe\u7f6e\u9875\u4e0b\u8f7d
_____________ test_start_session_credential_gate_follows_provider _____________
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\site-packages\_pytest\monkeypatch.py:95: in annotated_getattr
    obj = getattr(obj, name)
          ^^^^^^^^^^^^^^^^^^
E   AttributeError: module 'infrastructure.perception.voice_output' has no attribute '_doubao_creds'

The above exception was the direct cause of the following exception:
tests\test_web_voice.py:1871: in test_start_session_credential_gate_follows_provider
    monkeypatch.setattr(
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\site-packages\_pytest\monkeypatch.py:109: in derive_importpath
    annotated_getattr(target, attr, ann=module)
C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\site-packages\_pytest\monkeypatch.py:97: in annotated_getattr
    raise AttributeError(
E   AttributeError: 'module' object at infrastructure.perception.voice_output has no attribute '_doubao_creds'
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
FAILED tests/test_doubao_tts.py::test_doubao_creds_instance_layer_retired - AttributeError: module 'infrastructure.perception.voice_output' has no attribute '_doubao_creds'
FAILED tests/test_doubao_tts.py::test_doubao_creds_legacy_section_name_still_works - AttributeError: module 'infrastructure.perception.voice_output' has no attribute '_doubao_creds'
FAILED tests/test_doubao_tts.py::test_doubao_creds_instance_ignored_falls_to_global - AttributeError: module 'infrastructure.perception.voice_output' has no attribute '_doubao_creds'
FAILED tests/test_doubao_tts.py::test_doubao_creds_nothing_configured - AttributeError: module 'infrastructure.perception.voice_output' has no attribute '_doubao_creds'
FAILED tests/test_doubao_tts.py::test_doubao_creds_none_resolves_global - AttributeError: module 'infrastructure.perception.voice_output' has no attribute '_doubao_creds'
FAILED tests/test_doubao_tts.py::test_written_creds_beat_stale_instance_section - AttributeError: module 'infrastructure.perception.voice_output' has no attribute '_doubao_creds'
FAILED tests/test_doubao_tts.py::test_system_layer_absent_no_instance_fallback - AttributeError: module 'infrastructure.perception.voice_output' has no attribute '_doubao_creds'
FAILED tests/test_doubao_tts.py::test_system_layer_partial_falls_to_voice_sense - AttributeError: module 'infrastructure.perception.voice_output' has no attribute '_doubao_creds'
FAILED tests/test_doubao_tts.py::test_written_creds_flow_roundtrip - AttributeError: module 'infrastructure.perception.voice_output' has no attribute '_doubao_creds'
FAILED tests/test_doubao_tts.py::test_doubao_synth_frame_layout_and_wav - AttributeError: <module 'infrastructure.perception.voice_output' from 'D:\\a\\digital-life-app\\digital-life-app\\infrastructure\\perception\\voice_output.py'> has no attribute '_doubao_creds'
FAILED tests/test_doubao_tts.py::test_doubao_synth_error_frame_raises - AttributeError: <module 'infrastructure.perception.voice_output' from 'D:\\a\\digital-life-app\\digital-life-app\\infrastructure\\perception\\voice_output.py'> has no attribute '_doubao_creds'
FAILED tests/test_doubao_tts.py::test_doubao_synth_session_failed_raises - AttributeError: <module 'infrastructure.perception.voice_output' from 'D:\\a\\digital-life-app\\digital-life-app\\infrastructure\\perception\\voice_output.py'> has no attribute '_doubao_creds'
FAILED tests/test_doubao_tts.py::test_doubao_synth_no_audio_raises - AttributeError: <module 'infrastructure.perception.voice_output' from 'D:\\a\\digital-life-app\\digital-life-app\\infrastructure\\perception\\voice_output.py'> has no attribute '_doubao_creds'
FAILED tests/test_doubao_tts.py::test_doubao_synth_missing_creds_raises - AttributeError: <module 'infrastructure.perception.voice_output' from 'D:\\a\\digital-life-app\\digital-life-app\\infrastructure\\perception\\voice_output.py'> has no attribute '_doubao_creds'
FAILED tests/test_doubao_tts.py::test_rate_to_doubao_speech_rate - AttributeError: module 'infrastructure.perception.voice_output' has no attribute '_rate_to_doubao_speech_rate'. Did you mean: '_rate_to_tts3_speech_rate'?
FAILED tests/test_doubao_tts.py::test_synth_one_doubao_routes - AttributeError: <module 'infrastructure.perception.voice_output' from 'D:\\a\\digital-life-app\\digital-life-app\\infrastructure\\perception\\voice_output.py'> has no attribute '_doubao_synth'
FAILED tests/test_doubao_tts.py::test_written_creds_flow_into_doubao_creds - AttributeError: module 'infrastructure.perception.voice_output' has no attribute '_doubao_creds'
FAILED tests/test_doubao_tts.py::test_doubao_synth_section_id_in_payload - AttributeError: <module 'infrastructure.perception.voice_output' from 'D:\\a\\digital-life-app\\digital-life-app\\infrastructure\\perception\\voice_output.py'> has no attribute '_doubao_creds'
FAILED tests/test_doubao_tts.py::test_doubao_synth_no_section_id_omits_field - AttributeError: <module 'infrastructure.perception.voice_output' from 'D:\\a\\digital-life-app\\digital-life-app\\infrastructure\\perception\\voice_output.py'> has no attribute '_doubao_creds'
FAILED tests/test_voice_gates_adapter.py::test_hub_setting_reaches_new_sessions - AttributeError: 'module' object at infrastructure.perception.voice_output has no attribute '_doubao_creds'
FAILED tests/test_voice_gates_adapter.py::test_hub_setting_change_switches_mode_on_the_live_session - AttributeError: 'module' object at infrastructure.perception.voice_output has no attribute '_doubao_creds'
FAILED tests/test_volc_sauc.py::test_session_alerts_for_live_stream_error_but_not_for_close_handshake - AttributeError: 'module' object at infrastructure.perception.voice_output has no attribute '_doubao_creds'
FAILED tests/test_volc_sauc.py::test_session_builds_volc_stream_from_doubao_creds - AttributeError: 'module' object at infrastructure.perception.voice_output has no attribute '_doubao_creds'
FAILED tests/test_volc_sauc.py::test_hub_volc_validation_passes_with_doubao_creds - AttributeError: 'module' object at infrastructure.perception.voice_output has no attribute '_doubao_creds'
FAILED tests/test_volc_sauc.py::test_hub_volc_validation_fails_without_doubao_creds - AttributeError: 'module' object at infrastructure.perception.voice_output has no attribute '_doubao_creds'
FAILED tests/test_web_voice.py::test_hub_new_connection_evicts_old - AttributeError: <module 'infrastructure.perception.voice_output' from 'D:\\a\\digital-life-app\\digital-life-app\\infrastructure\\perception\\voice_output.py'> does not have the attribute '_doubao_creds'
FAILED tests/test_web_voice.py::test_start_session_eviction_flush_records_history_without_deadlock - AttributeError: 'module' object at infrastructure.perception.voice_output has no attribute '_doubao_creds'
FAILED tests/test_web_voice.py::test_start_session_credential_gate_follows_provider - AttributeError: 'module' object at infrastructure.perception.voice_output has no attribute '_doubao_creds'
28 failed, 2708 passed, 71 skipped, 1 xpassed, 3 warnings, 4 errors in 294.08s (0:04:54)
```
