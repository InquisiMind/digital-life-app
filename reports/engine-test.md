# engine-test @ 8afb9a0 (engine-windows-test)
- run: https://github.com/InquisiMind/digital-life-app/actions/runs/48509066075

## job/step 结论
```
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
job: windows-build -> success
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
  step: Publish report to ci-report branch -> success
  step: Post Run swatinem/rust-cache@v2 -> success
  step: Post Run actions/setup-node@v4 -> success
  step: Post Run astral-sh/setup-uv@v5 -> success
  step: Post Run actions/checkout@v4 -> success
  step: Complete job -> success
```
## 日志尾部（pytest-win.log）
```
OSError: [WinError 193] %1 is not a valid Win32 application
WARNING  digital_life.connector_supervisor:connector_supervisor.py:297 connector spawn failed: demo
Traceback (most recent call last):
  File "D:\a\digital-life-app\digital-life-app\infrastructure\connector_supervisor.py", line 288, in _spawn
    proc = subprocess.Popen(
           ^^^^^^^^^^^^^^^^^
  File "C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\subprocess.py", line 1026, in __init__
    self._execute_child(args, executable, preexec_fn, close_fds,
  File "C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\subprocess.py", line 1538, in _execute_child
    hp, ht, pid, tid = _winapi.CreateProcess(executable, args,
                       ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
OSError: [WinError 193] %1 is not a valid Win32 application
WARNING  digital_life.connector_supervisor:connector_supervisor.py:297 connector spawn failed: demo
Traceback (most recent call last):
  File "D:\a\digital-life-app\digital-life-app\infrastructure\connector_supervisor.py", line 288, in _spawn
    proc = subprocess.Popen(
           ^^^^^^^^^^^^^^^^^
  File "C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\subprocess.py", line 1026, in __init__
    self._execute_child(args, executable, preexec_fn, close_fds,
  File "C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\subprocess.py", line 1538, in _execute_child
    hp, ht, pid, tid = _winapi.CreateProcess(executable, args,
                       ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
OSError: [WinError 193] %1 is not a valid Win32 application
WARNING  digital_life.connector_supervisor:connector_supervisor.py:297 connector spawn failed: demo
Traceback (most recent call last):
  File "D:\a\digital-life-app\digital-life-app\infrastructure\connector_supervisor.py", line 288, in _spawn
    proc = subprocess.Popen(
           ^^^^^^^^^^^^^^^^^
  File "C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\subprocess.py", line 1026, in __init__
    self._execute_child(args, executable, preexec_fn, close_fds,
  File "C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\subprocess.py", line 1538, in _execute_child
    hp, ht, pid, tid = _winapi.CreateProcess(executable, args,
                       ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
OSError: [WinError 193] %1 is not a valid Win32 application
___________ TestWorkspaceMultiRoot.test_data_root_apps_dir_allowed ____________
tests\test_tool_guard.py:176: in test_data_root_apps_dir_allowed
    assert any(str(r).endswith("apps/iid-x") for r in roots)
E   assert False
E    +  where False = any(<generator object TestWorkspaceMultiRoot.test_data_root_apps_dir_allowed.<locals>.<genexpr> at 0x0000016A69E172A0>)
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
________________ test_floor_rest_of_the_yielded_reply_is_void _________________
tests\test_voice_gates_adapter.py:290: in test_floor_rest_of_the_yielded_reply_is_void
    assert hub.push_tts_audio(IID, b"w", "\u540c\u4e00\u6761\u56de\u590d\u7684\u7b2c\u4e8c\u6bb5", 2, 0.0, reply_ts) is False
E   AssertionError: assert True is False
E    +  where True = push_tts_audio('iid-x', b'w', '\u540c\u4e00\u6761\u56de\u590d\u7684\u7b2c\u4e8c\u6bb5', 2, 0.0, 1796893246.853515)
E    +    where push_tts_audio = <infrastructure.perception.web_voice.WebVoiceHub object at 0x0000016A6DA60620>.push_tts_audio
------------------------------ Captured log call ------------------------------
WARNING  infrastructure.perception.vad:vad.py:73 silero VAD model not found at D:\\a\\digital-life-app\\digital-life-app\\models\\vad\\silero_vad.onnx \u2014 fallback energy gate\nWARNING  infrastructure.perception.voice.ns:ns.py:55 ns denoiser init failed \u2014 \u5265\u79bb\u524d\u7aef\u9000\u56de\u539f\u8def\u5f84\nTraceback (most recent call last):\n  File "D:\\a\\digital-life-app\\digital-life-app\\infrastructure\\perception\\voice\\ns.py", line 45, in init_denoiser\n    den = make()\n          ^^^^^^\n  File "D:\\a\\digital-life-app\\digital-life-app\\infrastructure\\perception\\voice\\ns.py", line 31, in <lambda>\n    lambda: sherpa_onnx.OfflineSpeechDenoiser(\n            ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^\nRuntimeError: Load model from C:\\Users\\runneradmin\\AppData\\Local\\Temp\\pytest-of-runneradmin\\pytest-0\\test_floor_rest_of_the_yielded0\\models\\ns\\gtcrn_simple.onnx failed:Load model C:\\Users\\runneradmin\\AppData\\Local\\Temp\\pytest-of-runneradmin\\pytest-0\\test_floor_rest_of_the_yielded0\\models\\ns\\gtcrn_simple.onnx failed. File doesn't exist
___________________ test_ledger_stuck_ban_once_per_episode ____________________
tests\test_web_voice.py:2227: in test_ledger_stuck_ban_once_per_episode
    assert session._retranscribe_until > first_until
E   assert 1796893276.9406326 > 1796893276.9406326
E    +  where 1796893276.9406326 = <infrastructure.perception.web_voice.WebVoiceSession object at 0x0000016A6D978410>._retranscribe_until
------------------------------ Captured log call ------------------------------
WARNING  infrastructure.perception.vad:vad.py:73 silero VAD model not found at D:\\a\\digital-life-app\\digital-life-app\\models\\vad\\silero_vad.onnx \u2014 fallback energy gate\nWARNING  infrastructure.perception.voice.ns:ns.py:55 ns denoiser init failed \u2014 \u5265\u79bb\u524d\u7aef\u9000\u56de\u539f\u8def\u5f84\nTraceback (most recent call last):\n  File "D:\\a\\digital-life-app\\digital-life-app\\infrastructure\\perception\\voice\\ns.py", line 45, in init_denoiser\n    den = make()\n          ^^^^^^\n  File "D:\\a\\digital-life-app\\digital-life-app\\infrastructure\\perception\\voice\\ns.py", line 31, in <lambda>\n    lambda: sherpa_onnx.OfflineSpeechDenoiser(\n            ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^\nRuntimeError: Load model from C:\\Users\\runneradmin\\AppData\\Local\\Temp\\pytest-of-runneradmin\\pytest-0\\test_ledger_stuck_ban_once_per0\\models\\ns\\gtcrn_simple.onnx failed:Load model C:\\Users\\runneradmin\\AppData\\Local\\Temp\\pytest-of-runneradmin\\pytest-0\\test_ledger_stuck_ban_once_per0\\models\\ns\\gtcrn_simple.onnx failed. File doesn't exist\nWARNING  infrastructure.perception.web_voice:web_voice.py:3965 web-voice STUCK 9.0s: pending=True tail='\u7136\u540e\u5c31\u662f\u7535\u8111\u4e0d\u662f\u6838\u5fc3\u903b\u8f91\uff0c\u662f\u8e6d\u7535\u8111\uff0c\u662f\u73a9\u6e38\u620f' sent=0 conf=0 age=9.0 silence=N/A window=1.00 last_speech=-1.0s_ago hold=1.2 partial_new=-1.0s_ago vad=False tts_suspect=False gate_silence=-1.0 gate_open=0.0\nWARNING  infrastructure.perception.web_voice:web_voice.py:3965 web-voice STUCK 9.0s: pending=True tail='\u7136\u540e\u5c31\u662f\u7535\u8111\u4e0d\u662f\u6838\u5fc3\u903b\u8f91\uff0c\u662f\u8e6d\u7535\u8111\uff0c\u662f\u73a9\u6e38\u620f' sent=0 conf=0 age=9.0 silence=N/A window=1.00 last_speech=-1.0s_ago hold=1.2 partial_new=-1.0s_ago vad=False tts_suspect=False gate_silence=-1.0 gate_open=0.0\nWARNING  infrastructure.perception.web_voice:web_voice.py:3965 web-voice STUCK 9.0s: pending=True tail='\u7136\u540e\u5c31\u662f\u7535\u8111\u4e0d\u662f\u6838\u5fc3\u903b\u8f91\uff0c\u662f\u8e6d\u7535\u8111\uff0c\u662f\u73a9\u6e38\u620f' sent=0 conf=0 age=9.0 silence=N/A window=1.00 last_speech=-1.0s_ago hold=1.2 partial_new=-1.0s_ago vad=False tts_suspect=False gate_silence=-1.0 gate_open=0.0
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

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
=========================== short test summary info ===========================
FAILED tests/test_cli_index.py::test_config_entries_merge_and_priority - UnicodeEncodeError: 'charmap' codec can't encode characters in position 49-50: character maps to <undefined>
FAILED tests/test_connector_supervisor.py::test_a_managed_process_sees_the_engine_interpreter - AssertionError: assert False
 +  where False = wait_until(exists, timeout=6.0)
 +    where exists = WindowsPath('C:/Users/runneradmin/AppData/Local/Temp/pytest-of-runneradmin/pytest-0/test_a_managed_process_sees_th0/seen.txt').exists
FAILED tests/test_doubao_tts.py::test_synth_one_doubao_falls_back_local - RuntimeError: tts \u7ec8\u70b9\u515c\u5e95\u4e0d\u53ef\u7528\uff08say \u7f3a\u5931\u4e14 kokoro \u672a\u8d77\uff09
FAILED tests/test_install_skill.py::test_local_dir_install_ok - UnicodeEncodeError: 'charmap' codec can't encode characters in position 36-40: character maps to <undefined>
FAILED tests/test_install_skill.py::test_missing_description_rejected - UnicodeEncodeError: 'charmap' codec can't encode characters in position 23-27: character maps to <undefined>
FAILED tests/test_install_skill.py::test_single_md_file_dir_accepted - UnicodeEncodeError: 'charmap' codec can't encode characters in position 30-33: character maps to <undefined>
FAILED tests/test_local_speech.py::test_synth_one_qwen3_fallback_when_unavailable - RuntimeError: tts \u7ec8\u70b9\u515c\u5e95\u4e0d\u53ef\u7528\uff08say \u7f3a\u5931\u4e14 kokoro \u672a\u8d77\uff09
FAILED tests/test_local_speech.py::test_synth_one_qwen3_broken_engine_fallback - RuntimeError: tts \u7ec8\u70b9\u515c\u5e95\u4e0d\u53ef\u7528\uff08say \u7f3a\u5931\u4e14 kokoro \u672a\u8d77\uff09
FAILED tests/test_module_install.py::test_load_manifest_resolves_relative_paths - assert {'kind': 'ext...emo\\run.sh'"} == {'kind': 'ext...demo\\run.sh'}
  
  Omitting 2 identical items, use -vv to show
  Differing items:
  {'run': "'C:\\Users\\runneradmin\\AppData\\Local\\Temp\\pytest-of-runneradmin\\pytest-0\\test_load_manifest_resolves_re0\\mods\\demo\\run.sh'"} != {'run': 'C:\\Users\\runneradmin\\AppData\\Local\\Temp\\pytest-of-runneradmin\\pytest-0\\test_load_manifest_resolves_re0\\mods\\demo\\run.sh'}
  
  Full diff: (-: missing in left side, +: extra in left side)
    {
        'kind': 'external',
        'run_mode': 'managed',
  -     'run': 'C:\\Users\\runneradmin\\AppData\\Local\\Temp\\pytest-of-runneradmin\\pytest-0\\test_load_manifest_resolves_re0\\mods\\demo\\run.sh',
  +     'run': "'C:\\Users\\runneradmin\\AppData\\Local\\Temp\\pytest-of-runneradmin\\pytest-0\\test_load_manifest_resolves_re0\\mods\\demo\\run.sh'",
  ?            +                                                                                                                                    +
    }
FAILED tests/test_module_install.py::test_manifest_allows_empty_events_and_emit_alias - assert ('manual' == 'manual'
  
    manual and False)
 +  where False = <built-in method endswith of str object at 0x0000016A6B49E340>('run.sh')
 +    where <built-in method endswith of str object at 0x0000016A6B49E340> = "'C:\\Users\\runneradmin\\AppData\\Local\\Temp\\pytest-of-runneradmin\\pytest-0\\test_manifest_allows_empty_eve0\\mods\\quiet\\run.sh'".endswith
FAILED tests/test_module_install.py::test_data_dir_files_are_private - assert 438 == 384
FAILED tests/test_module_install.py::test_install_launches_managed_process_with_credentials - assert False
 +  where False = wait_until(<function test_install_launches_managed_process_with_credentials.<locals>.<lambda> at 0x0000016A6B51D580>)
FAILED tests/test_module_install.py::test_enable_switch_reconciles_process - assert False
 +  where False = wait_until(<function test_enable_switch_reconciles_process.<locals>.<lambda> at 0x0000016A6B51E5C0>)
FAILED tests/test_module_install.py::test_crashed_process_is_restarted - assert False
 +  where False = wait_until(<function test_crashed_process_is_restarted.<locals>.<lambda> at 0x0000016A6B51F2E0>)
FAILED tests/test_module_install.py::test_rotate_restarts_with_new_token - assert False
 +  where False = wait_until(<function test_rotate_restarts_with_new_token.<locals>.<lambda> at 0x0000016A6B51F060>)
FAILED tests/test_module_install.py::test_revoke_stops_process_and_blocks_launch - assert False
 +  where False = wait_until(<function test_revoke_stops_process_and_blocks_launch.<locals>.<lambda> at 0x0000016A6B51FE20>)
FAILED tests/test_module_install.py::test_config_save_writes_file_and_restarts - assert False
 +  where False = wait_until(<function test_config_save_writes_file_and_restarts.<locals>.<lambda> at 0x0000016A6B51FCE0>)
FAILED tests/test_module_install.py::test_uninstall_cleans_everything - assert False
 +  where False = wait_until(<function test_uninstall_cleans_everything.<locals>.<lambda> at 0x0000016A6B51C900>)
FAILED tests/test_module_install.py::test_logs_restart_and_discover_endpoints - assert False
 +  where False = wait_until(<function test_logs_restart_and_discover_endpoints.<locals>.<lambda> at 0x0000016A6B51D260>)
FAILED tests/test_module_install.py::test_list_carries_process_state_tool_counts_and_skills - assert False
 +  where False = wait_until(<function test_list_carries_process_state_tool_counts_and_skills.<locals>.<lambda> at 0x0000016A6B4EEB60>)
FAILED tests/test_tool_guard.py::TestWorkspaceMultiRoot::test_data_root_apps_dir_allowed - assert False
 +  where False = any(<generator object TestWorkspaceMultiRoot.test_data_root_apps_dir_allowed.<locals>.<genexpr> at 0x0000016A69E172A0>)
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
FAILED tests/test_voice_gates_adapter.py::test_floor_rest_of_the_yielded_reply_is_void - AssertionError: assert True is False\n +  where True = push_tts_audio('iid-x', b'w', '\u540c\u4e00\u6761\u56de\u590d\u7684\u7b2c\u4e8c\u6bb5', 2, 0.0, 1796893246.853515)\n +    where push_tts_audio = <infrastructure.perception.web_voice.WebVoiceHub object at 0x0000016A6DA60620>.push_tts_audio
FAILED tests/test_web_voice.py::test_ledger_stuck_ban_once_per_episode - assert 1796893276.9406326 > 1796893276.9406326
 +  where 1796893276.9406326 = <infrastructure.perception.web_voice.WebVoiceSession object at 0x0000016A6D978410>._retranscribe_until
24 failed, 2092 passed, 49 skipped, 3 warnings in 294.11s (0:04:54)
```
