# engine-test @ d93afd9 (engine-windows-test)
- run: https://github.com/InquisiMind/digital-life-app/actions/runs/52489379568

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
  step: Upload test log -> success
  step: Publish report to ci-report branch -> in_progress
  step: Post Run actions/setup-python@v5 -> pending
  step: Post Run actions/checkout@v4 -> pending
```
## 日志尾部（pytest-win.log，最后 150 行）
```
    assert sum("speaker tag: no profile yet" in r.getMessage() for r in caplog.records) == 1
E   assert 0 == 1
E    +  where 0 = sum(<generator object test_without_my_voice_the_placeholder_stays_and_it_says_so_once.<locals>.<genexpr> at 0x000001F8D4BEF9F0>)
------------------------------ Captured log call ------------------------------
WARNING  infrastructure.perception.vad:vad.py:73 silero VAD model not found at D:\\a\\digital-life-app\\digital-life-app\\models\\vad\\silero_vad.onnx \u2014 fallback energy gate\nWARNING  infrastructure.perception.voice.ns:ns.py:55 ns denoiser init failed \u2014 \u5265\u79bb\u524d\u7aef\u9000\u56de\u539f\u8def\u5f84\nTraceback (most recent call last):\n  File "D:\\a\\digital-life-app\\digital-life-app\\infrastructure\\perception\\voice\\ns.py", line 45, in init_denoiser\n    den = make()\n          ^^^^^^\n  File "D:\\a\\digital-life-app\\digital-life-app\\infrastructure\\perception\\voice\\ns.py", line 31, in <lambda>\n    lambda: sherpa_onnx.OfflineSpeechDenoiser(\n            ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^\nRuntimeError: Load model from C:\\Users\\runneradmin\\AppData\\Local\\Temp\\pytest-of-runneradmin\\pytest-0\\test_without_my_voice_the_plac0\\models\\ns\\gtcrn_simple.onnx failed:Load model C:\\Users\\runneradmin\\AppData\\Local\\Temp\\pytest-of-runneradmin\\pytest-0\\test_without_my_voice_the_plac0\\models\\ns\\gtcrn_simple.onnx failed. File doesn't exist\nINFO     infrastructure.perception.web_voice:web_voice.py:4913 web-voice void watermark raised 0.00 \u2192 1798536191.21 (first confirmed text, sid=inst-tag:1798536191:1:1798536191206731900)\nINFO     infrastructure.perception.web_voice:web_voice.py:5506 web-voice utterance owner set: '' label='\u8bf4\u8bdd\u4eba' att=False\nINFO     infrastructure.perception.voice.transcript:transcript.py:103 [buf-trace] definite in='\u7b2c\u4e00\u53e5\u3002' bg=0 ed=96000 -> enqueue queue='\u7b2c\u4e00\u53e5\u3002' done=1\nINFO     infrastructure.perception.web_voice:web_voice.py:5681 [asr-perf] sentence done: provider=volc_sauc partial_n=0 \u9996\u5b57\u2192\u6210\u53e5=0.00s text=\u7b2c\u4e00\u53e5\u3002\nINFO     infrastructure.perception.web_voice:web_voice.py:1204 web-voice speaker tag at flush: source=gave-up took=0ms\nINFO     infrastructure.perception.web_voice:web_voice.py:6058 web-voice flush as '\u8bf4\u8bdd\u4eba' (id='')\nINFO     infrastructure.perception.voice.transcript:transcript.py:103 [buf-trace] consume force=True unc=False REMOVED='\u7b2c\u4e00\u53e5\u3002' -> left done=0 live=''\nINFO     infrastructure.perception.web_voice:web_voice.py:1138 web-voice speaker tag bg: kind=def took=1ms audio=3.0s who=-\nINFO     infrastructure.perception.speaker_tag:speaker_tag.py:188 speaker profile built: instance=inst-tag labeled_me=0 usable=0\nINFO     infrastructure.perception.speaker_tag:speaker_tag.py:195 speaker registry empty: instance=inst-tag (each member needs 4+ labeled sentences)\nINFO     infrastructure.perception.web_voice:web_voice.py:5963 web-voice deliver-stop: older playback revoked (void=1798536191.21)\nINFO     infrastructure.perception.web_voice:web_voice.py:6113 web-voice utterance final (\u505c\u5634\u2192\u51fa\u961f N/A \uff5c definite\u2192\u51fa\u961f 0.00s \uff5c force(\u4f1a\u8bdd\u505c/\u8bf4\u8bdd\u4eba\u5207\u6362)): \u8bf4\u8bdd\u4eba\uff1a\u7b2c\u4e00\u53e5\u3002\nINFO     infrastructure.perception.web_voice:web_voice.py:5992 web-voice flush clocks: at=1798536191.208 vad\u9759\u9ed8=N/A \u58f0\u5b66\u95e8\u9759\u9ed8=N/A \u505c\u5634\u9759\u9ed8=0.00 \u5b57\u6ca1\u53d8=0.00 \u4e91\u6ca1\u52a8\u9759=0.00 \u8349\u7a3f\u6ca1\u65b0\u5b57=N/A \u5b9a\u7a3f\u9759\u9ed8=0.00 \u5f85\u6295=0.00 \u95f8\u653e\u884c\u2192\u51fa\u961f=2ms \u4e91\u672b\u8ddd\u5230\u8fbe=N/A \u4e91\u672b\u2192\u4eba\u58f0\u672b=N/A\nINFO     infrastructure.perception.web_voice:web_voice.py:4913 web-voice void watermark raised 1798536191.21 \u2192 1798536191.21 (first confirmed text, sid=inst-tag:1798536191:2:1798536191211810300)\nINFO     infrastructure.perception.web_voice:web_voice.py:5506 web-voice utterance owner set: '' label='\u8bf4\u8bdd\u4eba' att=False\nINFO     infrastructure.perception.voice.transcript:transcript.py:103 [buf-trace] definite in='\u7b2c\u4e8c\u53e5\u3002' bg=96000 ed=192000 -> enqueue queue='\u7b2c\u4e8c\u53e5\u3002' done=1\nINFO     infrastructure.perception.web_voice:web_voice.py:5681 [asr-perf] sentence done: provider=volc_sauc partial_n=0 \u9996\u5b57\u2192\u6210\u53e5=0.00s text=\u7b2c\u4e8c\u53e5\u3002\nINFO     infrastructure.perception.web_voice:web_voice.py:1204 web-voice speaker tag at flush: source=gave-up took=0ms\nINFO     infrastructure.perception.web_voice:web_voice.py:6058 web-voice flush as '\u8bf4\u8bdd\u4eba' (id='')\nINFO     infrastructure.perception.voice.transcript:transcript.py:103 [buf-trace] consume force=True unc=False REMOVED='\u7b2c\u4e8c\u53e5\u3002' -> left done=0 live=''\nINFO     infrastructure.perception.web_voice:web_voice.py:1138 web-voice speaker tag bg: kind=def took=1ms audio=3.0s who=-\nINFO     infrastructure.perception.web_voice:web_voice.py:5963 web-voice deliver-stop: older playback revoked (void=1798536191.21)\nINFO     infrastructure.perception.web_voice:web_voice.py:6113 web-voice utterance final (\u505c\u5634\u2192\u51fa\u961f N/A \uff5c definite\u2192\u51fa\u961f 0.00s \uff5c force(\u4f1a\u8bdd\u505c/\u8bf4\u8bdd\u4eba\u5207\u6362)): \u8bf4\u8bdd\u4eba\uff1a\u7b2c\u4e8c\u53e5\u3002\nINFO     infrastructure.perception.web_voice:web_voice.py:5992 web-voice flush clocks: at=1798536191.212 vad\u9759\u9ed8=N/A \u58f0\u5b66\u95e8\u9759\u9ed8=N/A \u505c\u5634\u9759\u9ed8=0.00 \u5b57\u6ca1\u53d8=0.00 \u4e91\u6ca1\u52a8\u9759=0.00 \u8349\u7a3f\u6ca1\u65b0\u5b57=N/A \u5b9a\u7a3f\u9759\u9ed8=0.00 \u5f85\u6295=0.00 \u95f8\u653e\u884c\u2192\u51fa\u961f=2ms \u4e91\u672b\u8ddd\u5230\u8fbe=N/A \u4e91\u672b\u2192\u4eba\u58f0\u672b=N/A
============================== warnings summary ===============================
tests/test_attachment_multimodal.py::test_register_attachment_local_png_file
  D:\a\digital-life-app\digital-life-app\interfaces\tools\vision_tool.py:47: DeprecationWarning: 'imghdr' is deprecated and slated for removal in Python 3.13
    import imghdr

tests/test_channel_config_convergence.py::test_gate_runs_before_the_adapter_import
  C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\site-packages\lark_oapi\ws\pb\google\protobuf\internal\well_known_types.py:91: DeprecationWarning: datetime.datetime.utcfromtimestamp() is deprecated and scheduled for removal in a future version. Use timezone-aware objects to represent datetimes in UTC: datetime.datetime.fromtimestamp(timestamp, datetime.UTC).
    _EPOCH_DATETIME_NAIVE = datetime.datetime.utcfromtimestamp(0)

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
=========================== short test summary info ===========================
FAILED tests/test_attachment_gc.py::test_raw_revives_md_inline_copy_from_workspace_original - assert (404 == 200)
FAILED tests/test_llm_preempt_guard.py::test_shot_lands_when_the_connection_is_up - AssertionError: \u5728\u98de\u8c03\u7528\u6ca1\u88ab\u6390\u65ad\nassert False\n +  where False = wait(3)\n +    where wait = <threading.Event at 0x1f8d00ef560: unset>.wait
FAILED tests/test_llm_preempt_guard.py::test_missed_shot_waits_for_the_connection_then_lands - AssertionError: \u6253\u7a7a\u540e\u8c03\u7528\u4e00\u76f4\u6ca1\u7ed3\u675f\uff08\u8001\u884c\u4e3a\uff1a\u5e72\u7b49\u5230\u8bfb\u8d85\u65f6\uff09\nassert False\n +  where False = wait(6)\n +    where wait = <threading.Event at 0x1f8d00ec0b0: unset>.wait
FAILED tests/test_llm_preempt_guard.py::test_cancel_flag_cuts_the_in_flight_call - AssertionError: {'done': <threading.Event at 0x1f8d009fb90: unset>}
assert (False)
 +  where False = wait(3)
 +    where wait = <threading.Event at 0x1f8d009fb90: unset>.wait
FAILED tests/test_llm_preempt_guard.py::test_missed_bell_is_caught_by_the_poll - AssertionError: {'done': <threading.Event at 0x1f8d009d070: unset>}
assert (False)
 +  where False = wait(3)
 +    where wait = <threading.Event at 0x1f8d009d070: unset>.wait
FAILED tests/test_llm_preempt_guard.py::test_shutdown_reports_whether_it_reached_a_socket - AssertionError: {'done': <threading.Event at 0x1f8d00ecdd0: unset>}
assert (False)
 +  where False = wait(3)
 +    where wait = <threading.Event at 0x1f8d00ecdd0: unset>.wait
FAILED tests/test_llm_preempt_guard.py::test_chat_cuts_the_in_flight_call_when_someone_calls - AssertionError: \u5728\u98de\u8c03\u7528\u6ca1\u88ab\u6390\u65ad\nassert False\n +  where False = wait(4)\n +    where wait = <threading.Event at 0x1f8d00faf90: unset>.wait
FAILED tests/test_llm_preempt_guard.py::test_chat_missed_shot_ends_as_soon_as_the_connection_is_up - AssertionError: \u6253\u7a7a\u540e\u8c03\u7528\u4e00\u76f4\u6ca1\u7ed3\u675f\uff08\u8001\u884c\u4e3a\uff1a\u5e72\u7b49\u5230\u8bfb\u8d85\u65f6\uff09\nassert False\n +  where False = wait(8)\n +    where wait = <threading.Event at 0x1f8d00ec110: unset>.wait
FAILED tests/test_llm_transport.py::test_chat_does_not_resend_at_once_when_cut_mid_response - AssertionError: \u56de\u4e86\u4e00\u534a\u624d\u65ad\uff1a\u5185\u5bb9\u53ef\u80fd\u5df2\u7ecf\u51fa\u58f0\uff0c\u8d70\u539f\u6765\u7684\u9000\u907f\u91cd\u8bd5\nassert [] == [10.0]\n  \n  Right contains one more item: 10.0\n  \n  Full diff: (-: missing in left side, +: extra in left side)\n  + []\n  - [\n  -     10.0,\n  - ]
FAILED tests/test_log_gc.py::test_rotate_keeps_only_tail_of_oversized_file - AssertionError: assert 'line-0118\nl...\nline-0199\n' == 'line-0110\nl...\nline-0199\n'
  
  - line-0110
  - line-0111
  - line-0112
  - line-0113
  - line-0114
  - line-0115
  - line-0116
  - line-0117
    line-0118
    line-0119
    line-0120
    line-0121
    line-0122
    line-0123
    line-0124
    line-0125
    line-0126
    line-0127
    line-0128
    line-0129
    line-0130
    line-0131
    line-0132
    line-0133
    line-0134
    line-0135
    line-0136
    line-0137
    line-0138
    line-0139
    line-0140
    line-0141
    line-0142
    line-0143
    line-0144
    line-0145
    line-0146
    line-0147
    line-0148
    line-0149
    line-0150
    line-0151
    line-0152
    line-0153
    line-0154
    line-0155
    line-0156
    line-0157
    line-0158
    line-0159
    line-0160
    line-0161
    line-0162
    line-0163
    line-0164
    line-0165
    line-0166
    line-0167
    line-0168
    line-0169
    line-0170
    line-0171
    line-0172
    line-0173
    line-0174
    line-0175
    line-0176
    line-0177
    line-0178
    line-0179
    line-0180
    line-0181
    line-0182
    line-0183
    line-0184
    line-0185
    line-0186
    line-0187
    line-0188
    line-0189
    line-0190
    line-0191
    line-0192
    line-0193
    line-0194
    line-0195
    line-0196
    line-0197
    line-0198
    line-0199
FAILED tests/test_materials_extract.py::test_resolve_audio_path_candidates - assert (None is not None)
FAILED tests/test_mcp_tools_source_stamp.py::test_stamp_caps_deep_beyond_limit - AssertionError: assert 'late.py' not in '.\na\\b\\c\...src\\main.py'
  
  'late.py' is contained here:
    .
    a\b\c\d\e\f\g\late.py
  ?               +++++++
    ctl
    ctl
    src\helper.py
    src\main.py
FAILED tests/test_member_state_labels.py::test_busy_without_alarm_is_flagged - ModuleNotFoundError: No module named 'business.consulting.status'
FAILED tests/test_member_state_labels.py::test_busy_with_alarm_is_not_flagged - ModuleNotFoundError: No module named 'business.consulting.status'
FAILED tests/test_member_state_labels.py::test_resting_shows_wake_time - ModuleNotFoundError: No module named 'business.consulting.status'
FAILED tests/test_member_state_labels.py::test_idle_without_work_is_plain_idle - ModuleNotFoundError: No module named 'business.consulting.status'
FAILED tests/test_member_state_labels.py::test_working_is_reported - ModuleNotFoundError: No module named 'business.consulting.status'
FAILED tests/test_project_reopen_notify.py::test_board_shows_who_blocked_is_waiting_for - ImportError: cannot import name 'team_context' from 'business.consulting' (unknown location)
FAILED tests/test_service_due_index.py::test_orphan_sweep_semantics - ModuleNotFoundError: No module named 'business.consulting.governance'
FAILED tests/test_service_due_index.py::test_state_db_cache_respects_contextvar - AssertionError: assert (False)
 +  where False = <built-in method endswith of str object at 0x000001F8D4C594D0>('svc-aaa/data/state.db')
 +    where <built-in method endswith of str object at 0x000001F8D4C594D0> = 'C:\\Users\\runneradmin\\AppData\\Local\\Temp\\pytest-of-runneradmin\\pytest-0\\test_state_db_cache_respects_c0\\apps\\svc-aaa\\data\\state.db'.endswith
FAILED tests/test_speaker_tag.py::test_without_my_voice_the_placeholder_stays_and_it_says_so_once - assert 0 == 1
 +  where 0 = sum(<generator object test_without_my_voice_the_placeholder_stays_and_it_says_so_once.<locals>.<genexpr> at 0x000001F8D4BEF9F0>)
21 failed, 3708 passed, 73 skipped, 1 xpassed, 2 warnings, 5 errors in 449.44s (0:07:29)
```
