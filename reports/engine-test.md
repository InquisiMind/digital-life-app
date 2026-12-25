# engine-test @ 371c8dc (engine-windows-test)
- run: https://github.com/InquisiMind/digital-life-app/actions/runs/51710828241

## job/step 结论
```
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
FAILED tests/test_llm_preempt_guard.py::test_shot_lands_when_the_connection_is_up - AssertionError: \u5728\u98de\u8c03\u7528\u6ca1\u88ab\u6390\u65ad\nassert False\n +  where False = wait(3)\n +    where wait = <threading.Event at 0x20614419790: unset>.wait
FAILED tests/test_llm_preempt_guard.py::test_missed_shot_waits_for_the_connection_then_lands - AssertionError: \u6253\u7a7a\u540e\u8c03\u7528\u4e00\u76f4\u6ca1\u7ed3\u675f\uff08\u8001\u884c\u4e3a\uff1a\u5e72\u7b49\u5230\u8bfb\u8d85\u65f6\uff09\nassert False\n +  where False = wait(6)\n +    where wait = <threading.Event at 0x206145a6c30: unset>.wait
FAILED tests/test_llm_preempt_guard.py::test_cancel_flag_cuts_the_in_flight_call - AssertionError: {'done': <threading.Event at 0x206145b2090: unset>}
assert (False)
 +  where False = wait(3)
 +    where wait = <threading.Event at 0x206145b2090: unset>.wait
FAILED tests/test_llm_preempt_guard.py::test_missed_bell_is_caught_by_the_poll - AssertionError: {'done': <threading.Event at 0x206145a4b90: unset>}
assert (False)
 +  where False = wait(3)
 +    where wait = <threading.Event at 0x206145a4b90: unset>.wait
FAILED tests/test_llm_preempt_guard.py::test_shutdown_reports_whether_it_reached_a_socket - AssertionError: {'done': <threading.Event at 0x206145b0770: unset>}
assert (False)
 +  where False = wait(3)
 +    where wait = <threading.Event at 0x206145b0770: unset>.wait
FAILED tests/test_llm_preempt_guard.py::test_chat_cuts_the_in_flight_call_when_someone_calls - AssertionError: \u5728\u98de\u8c03\u7528\u6ca1\u88ab\u6390\u65ad\nassert False\n +  where False = wait(4)\n +    where wait = <threading.Event at 0x206145b34d0: unset>.wait
FAILED tests/test_llm_preempt_guard.py::test_chat_missed_shot_ends_as_soon_as_the_connection_is_up - AssertionError: \u6253\u7a7a\u540e\u8c03\u7528\u4e00\u76f4\u6ca1\u7ed3\u675f\uff08\u8001\u884c\u4e3a\uff1a\u5e72\u7b49\u5230\u8bfb\u8d85\u65f6\uff09\nassert False\n +  where False = wait(8)\n +    where wait = <threading.Event at 0x206144163f0: unset>.wait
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
FAILED tests/test_service_due_index.py::test_orphan_sweep_semantics - ModuleNotFoundError: No module named 'business.consulting.governance'
FAILED tests/test_service_due_index.py::test_state_db_cache_respects_contextvar - AssertionError: assert (False)
 +  where False = <built-in method endswith of str object at 0x0000020618DF2600>('svc-aaa/data/state.db')
 +    where <built-in method endswith of str object at 0x0000020618DF2600> = 'C:\\Users\\runneradmin\\AppData\\Local\\Temp\\pytest-of-runneradmin\\pytest-0\\test_state_db_cache_respects_c0\\apps\\svc-aaa\\data\\state.db'.endswith
FAILED tests/test_speaker_tag.py::test_without_my_voice_the_placeholder_stays_and_it_says_so_once - assert 0 == 1
 +  where 0 = sum(<generator object test_without_my_voice_the_placeholder_stays_and_it_says_so_once.<locals>.<genexpr> at 0x0000020618E620C0>)
FAILED tests/test_tool_yield.py::TestNoGraceFloor::test_arrival_bell_wakes_the_yield_wait_without_polling - assert 2.216949462890625 < 2.0
FAILED tests/test_tool_yield.py::TestBudgets::test_full_background_with_nobody_calling_waits_in_line_then_runs - AssertionError: assert {'c0-0', 'c0-...c0-5', 'c0-6'} == {'c0-0', 'c0-..., 'c0-5', ...}
  
  Extra items in the right set:
  'c0-4'
  'c0-7'
  
  Full diff: (-: missing in left side, +: extra in left side)
    {
        'c0-0',
        'c0-1',
        'c0-2',
        'c0-3',
  -     'c0-4',
        'c0-5',
        'c0-6',
  -     'c0-7',
    }
FAILED tests/test_voice_scenarios.py::test_user_speech_holds_tts_then_releases_after_quiet - AssertionError: assert (['\u7b2c\u4e00\u6bb5'] == []\n  \n  Left contains one more item: '\u7b2c\u4e00\u6bb5'\n  \n  Full diff: (-: missing in left side, +: extra in left side)\n  - []\n  + [\n  +     '\u7b2c\u4e00\u6bb5',\n  + ])
22 failed, 3553 passed, 72 skipped, 1 xpassed, 2 warnings in 472.88s (0:07:52)
```
