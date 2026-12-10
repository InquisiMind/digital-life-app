# engine-test @ f08e887 (engine-windows-test)
- run: https://github.com/InquisiMind/digital-life-app/actions/runs/48453851348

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
E     
E     Full diff: (-: missing in left side, +: extra in left side)
E     + []
E     - [
E     -     '\u4e00\u53e5\u8bdd\u3002',
E     -     '\u4e24\u53e5\u8bdd\u3002',
E     - ]
_________________ test_customer_voice_target_does_not_disarm __________________
tests\test_tts_early_speak.py:195: in test_customer_voice_target_does_not_disarm
    assert [t for t, _, _ in voice_env] == ["\u9192\u7740\u5462\uff0c\u6d69\u666e\u3002", "\u6709\u4e8b\u513f\u4f60\u8bf4\u3002"]
E   AssertionError: assert [] == ['\u9192\u7740\u5462\uff0c\u6d69\u666e\u3002', '\u6709\u4e8b\u513f\u4f60\u8bf4\u3002']
E     
E     Right contains 2 more items, first extra item: '\u9192\u7740\u5462\uff0c\u6d69\u666e\u3002'
E     
E     Full diff: (-: missing in left side, +: extra in left side)
E     + []
E     - [
E     -     '\u9192\u7740\u5462\uff0c\u6d69\u666e\u3002',
E     -     '\u6709\u4e8b\u513f\u4f60\u8bf4\u3002',
E     - ]
________________ test_non_voice_disarm_keeps_stream_and_ledger ________________
tests\test_tts_early_speak.py:208: in test_non_voice_disarm_keeps_stream_and_ledger
    assert [t for t, _, _ in voice_env] == ["\u5148\u8bb0\u4e0b\u4e86\u3002"]   # text \u5148\u6d41\u51fa\uff0c\u9996\u53e5\u5df2\u63d0\u4ea4
    ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
E   AssertionError: assert [] == ['\u5148\u8bb0\u4e0b\u4e86\u3002']
E     
E     Right contains one more item: '\u5148\u8bb0\u4e0b\u4e86\u3002'
E     
E     Full diff: (-: missing in left side, +: extra in left side)
E     + []
E     - [
E     -     '\u5148\u8bb0\u4e0b\u4e86\u3002',
E     - ]
_______________ test_prespeak_boundary_pushes_reply_delta_only ________________
tests\test_voice_barge_cut.py:318: in test_prespeak_boundary_pushes_reply_delta_only
    assert deltas == ["\u4f60\u597d\u3002", "\u4eca\u5929\u804a\u5f97\u5f00\u5fc3\u3002"]   # \u663e\u793a\u4fe1\u53f7=\u53e5\u5b50\u8fb9\u754c\u5168\u91cf
    ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
E   AssertionError: assert [] == ['\u4f60\u597d\u3002', '\u4eca\u5929\u804a\u5f97\u5f00\u5fc3\u3002']
E     
E     Right contains 2 more items, first extra item: '\u4f60\u597d\u3002'
E     
E     Full diff: (-: missing in left side, +: extra in left side)
E     + []
E     - [
E     -     '\u4f60\u597d\u3002',
E     -     '\u4eca\u5929\u804a\u5f97\u5f00\u5fc3\u3002',
E     - ]
________________ test_floor_rest_of_the_yielded_reply_is_void _________________
tests\test_voice_gates_adapter.py:290: in test_floor_rest_of_the_yielded_reply_is_void
    assert hub.push_tts_audio(IID, b"w", "\u540c\u4e00\u6761\u56de\u590d\u7684\u7b2c\u4e8c\u6bb5", 2, 0.0, reply_ts) is False
E   AssertionError: assert True is False
E    +  where True = push_tts_audio('iid-x', b'w', '\u540c\u4e00\u6761\u56de\u590d\u7684\u7b2c\u4e8c\u6bb5', 2, 0.0, 1796868799.0681372)
E    +    where push_tts_audio = <infrastructure.perception.web_voice.WebVoiceHub object at 0x0000023F8C04DA00>.push_tts_audio
------------------------------ Captured log call ------------------------------
WARNING  infrastructure.perception.vad:vad.py:73 silero VAD model not found at D:\\a\\digital-life-app\\digital-life-app\\models\\vad\\silero_vad.onnx \u2014 fallback energy gate\nWARNING  infrastructure.perception.voice.ns:ns.py:55 ns denoiser init failed \u2014 \u5265\u79bb\u524d\u7aef\u9000\u56de\u539f\u8def\u5f84\nTraceback (most recent call last):\n  File "D:\\a\\digital-life-app\\digital-life-app\\infrastructure\\perception\\voice\\ns.py", line 45, in init_denoiser\n    den = make()\n          ^^^^^^\n  File "D:\\a\\digital-life-app\\digital-life-app\\infrastructure\\perception\\voice\\ns.py", line 31, in <lambda>\n    lambda: sherpa_onnx.OfflineSpeechDenoiser(\n            ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^\nRuntimeError: Load model from C:\\Users\\runneradmin\\AppData\\Local\\Temp\\pytest-of-runneradmin\\pytest-0\\test_floor_rest_of_the_yielded0\\models\\ns\\gtcrn_simple.onnx failed:Load model C:\\Users\\runneradmin\\AppData\\Local\\Temp\\pytest-of-runneradmin\\pytest-0\\test_floor_rest_of_the_yielded0\\models\\ns\\gtcrn_simple.onnx failed. File doesn't exist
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
 +  where False = <built-in method endswith of str object at 0x0000023F8B77CF50>('run.sh')
 +    where <built-in method endswith of str object at 0x0000023F8B77CF50> = "'C:\\Users\\runneradmin\\AppData\\Local\\Temp\\pytest-of-runneradmin\\pytest-0\\test_manifest_allows_empty_eve0\\mods\\quiet\\run.sh'".endswith
FAILED tests/test_module_install.py::test_data_dir_files_are_private - assert 438 == 384
FAILED tests/test_module_install.py::test_install_launches_managed_process_with_credentials - assert False
 +  where False = wait_until(<function test_install_launches_managed_process_with_credentials.<locals>.<lambda> at 0x0000023F8B6E7E20>)
FAILED tests/test_module_install.py::test_enable_switch_reconciles_process - assert False
 +  where False = wait_until(<function test_enable_switch_reconciles_process.<locals>.<lambda> at 0x0000023F8B711A80>)
FAILED tests/test_module_install.py::test_crashed_process_is_restarted - assert False
 +  where False = wait_until(<function test_crashed_process_is_restarted.<locals>.<lambda> at 0x0000023F8B712700>)
FAILED tests/test_module_install.py::test_rotate_restarts_with_new_token - assert False
 +  where False = wait_until(<function test_rotate_restarts_with_new_token.<locals>.<lambda> at 0x0000023F8B710680>)
FAILED tests/test_module_install.py::test_revoke_stops_process_and_blocks_launch - assert False
 +  where False = wait_until(<function test_revoke_stops_process_and_blocks_launch.<locals>.<lambda> at 0x0000023F8B6E7A60>)
FAILED tests/test_module_install.py::test_config_save_writes_file_and_restarts - assert False
 +  where False = wait_until(<function test_config_save_writes_file_and_restarts.<locals>.<lambda> at 0x0000023F8B712520>)
FAILED tests/test_module_install.py::test_uninstall_cleans_everything - assert False
 +  where False = wait_until(<function test_uninstall_cleans_everything.<locals>.<lambda> at 0x0000023F8B712200>)
FAILED tests/test_module_install.py::test_logs_restart_and_discover_endpoints - assert False
 +  where False = wait_until(<function test_logs_restart_and_discover_endpoints.<locals>.<lambda> at 0x0000023F8B711800>)
FAILED tests/test_module_install.py::test_list_carries_process_state_tool_counts_and_skills - assert False
 +  where False = wait_until(<function test_list_carries_process_state_tool_counts_and_skills.<locals>.<lambda> at 0x0000023F8B7107C0>)
FAILED tests/test_rich_message_stream.py::test_agent_sniffs_format_before_text - AssertionError: []
assert []
 +  where [] = <test_rich_message_stream._FakeHub object at 0x0000023F8BA2D1C0>.events
FAILED tests/test_rich_message_stream.py::test_agent_no_format_key_when_absent - assert ([])
 +  where [] = <test_rich_message_stream._FakeHub object at 0x0000023F8BA2C8F0>.events
FAILED tests/test_rich_message_stream.py::test_agent_no_format_misfire_from_body - assert ([])
 +  where [] = <test_rich_message_stream._FakeHub object at 0x0000023F8BAB9790>.events
FAILED tests/test_rich_message_stream.py::test_agent_streaming_across_fragments - AssertionError: assert [] == ['\u7b2c\u4e00\u6bb5\u3002', '\\n', '\\n']\n  \n  Right contains 3 more items, first extra item: '\u7b2c\u4e00\u6bb5\u3002'\n  \n  Full diff: (-: missing in left side, +: extra in left side)\n  + []\n  - [\n  -     '\u7b2c\u4e00\u6bb5\u3002',\n  -     '\\n',\n  -     '\\n',\n  - ]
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
FAILED tests/test_tts_early_speak.py::test_first_submit_per_sentence_and_ledger - AssertionError: assert [] == [('\u4f60\u597d\u3002', 'dou...test', '+0%')]\n  \n  Right contains 2 more items, first extra item: ('\u4f60\u597d\u3002', 'doubao:vtest', '+0%')\n  \n  Full diff: (-: missing in left side, +: extra in left side)\n  + []\n  - [\n  -     (\n  -         '\u4f60\u597d\u3002',\n  -         'doubao:vtest',\n  -         '+0%',\n  -     ),\n  -     (\n  -         '\u7b2c\u4e8c\u53e5\u3002',\n  -         'doubao:vtest',\n  -         '+0%',\n  -     ),\n  - ]
FAILED tests/test_tts_early_speak.py::test_retry_dedup_skips_covered_prefix - assert 0 == 7
 +  where 0 = <[AttributeError("'AIAgent' object has no attribute 'logs_dir'") raised in repr()] AIAgent object at 0x23f89b2dac0>._voice_prespeak_chars
FAILED tests/test_tts_early_speak.py::test_dispatch_writeback_covered_retry_silent - assert 0 == 12
 +  where 0 = <[AttributeError("'AIAgent' object has no attribute 'logs_dir'") raised in repr()] AIAgent object at 0x23f8c03a510>._voice_prespeak_chars
FAILED tests/test_tts_early_speak.py::test_submit_fail_stops_and_keeps_offset - assert 0 == 1
FAILED tests/test_tts_early_speak.py::test_cap_stops_submits - AssertionError: assert [] == ['\u4e00\u53e5\u8bdd\u3002', '\u4e24\u53e5\u8bdd\u3002']\n  \n  Right contains 2 more items, first extra item: '\u4e00\u53e5\u8bdd\u3002'\n  \n  Full diff: (-: missing in left side, +: extra in left side)\n  + []\n  - [\n  -     '\u4e00\u53e5\u8bdd\u3002',\n  -     '\u4e24\u53e5\u8bdd\u3002',\n  - ]
FAILED tests/test_tts_early_speak.py::test_customer_voice_target_does_not_disarm - AssertionError: assert [] == ['\u9192\u7740\u5462\uff0c\u6d69\u666e\u3002', '\u6709\u4e8b\u513f\u4f60\u8bf4\u3002']\n  \n  Right contains 2 more items, first extra item: '\u9192\u7740\u5462\uff0c\u6d69\u666e\u3002'\n  \n  Full diff: (-: missing in left side, +: extra in left side)\n  + []\n  - [\n  -     '\u9192\u7740\u5462\uff0c\u6d69\u666e\u3002',\n  -     '\u6709\u4e8b\u513f\u4f60\u8bf4\u3002',\n  - ]
FAILED tests/test_tts_early_speak.py::test_non_voice_disarm_keeps_stream_and_ledger - AssertionError: assert [] == ['\u5148\u8bb0\u4e0b\u4e86\u3002']\n  \n  Right contains one more item: '\u5148\u8bb0\u4e0b\u4e86\u3002'\n  \n  Full diff: (-: missing in left side, +: extra in left side)\n  + []\n  - [\n  -     '\u5148\u8bb0\u4e0b\u4e86\u3002',\n  - ]
FAILED tests/test_voice_barge_cut.py::test_prespeak_boundary_pushes_reply_delta_only - AssertionError: assert [] == ['\u4f60\u597d\u3002', '\u4eca\u5929\u804a\u5f97\u5f00\u5fc3\u3002']\n  \n  Right contains 2 more items, first extra item: '\u4f60\u597d\u3002'\n  \n  Full diff: (-: missing in left side, +: extra in left side)\n  + []\n  - [\n  -     '\u4f60\u597d\u3002',\n  -     '\u4eca\u5929\u804a\u5f97\u5f00\u5fc3\u3002',\n  - ]
FAILED tests/test_voice_gates_adapter.py::test_floor_rest_of_the_yielded_reply_is_void - AssertionError: assert True is False\n +  where True = push_tts_audio('iid-x', b'w', '\u540c\u4e00\u6761\u56de\u590d\u7684\u7b2c\u4e8c\u6bb5', 2, 0.0, 1796868799.0681372)\n +    where push_tts_audio = <infrastructure.perception.web_voice.WebVoiceHub object at 0x0000023F8C04DA00>.push_tts_audio
34 failed, 2023 passed, 49 skipped, 3 warnings in 292.34s (0:04:52)
```
