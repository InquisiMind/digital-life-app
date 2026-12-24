# engine-test @ 1e7ff23 (engine-windows-test)
- run: https://github.com/InquisiMind/digital-life-app/actions/runs/51541182773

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
E       }
============================== warnings summary ===============================
tests/test_attachment_multimodal.py::test_register_attachment_local_png_file
  D:\a\digital-life-app\digital-life-app\interfaces\tools\vision_tool.py:139: DeprecationWarning: 'imghdr' is deprecated and slated for removal in Python 3.13
    import imghdr

tests/test_channel_config_convergence.py::test_gate_runs_before_the_adapter_import
  C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\site-packages\lark_oapi\ws\pb\google\protobuf\internal\well_known_types.py:91: DeprecationWarning: datetime.datetime.utcfromtimestamp() is deprecated and scheduled for removal in a future version. Use timezone-aware objects to represent datetimes in UTC: datetime.datetime.fromtimestamp(timestamp, datetime.UTC).
    _EPOCH_DATETIME_NAIVE = datetime.datetime.utcfromtimestamp(0)

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
=========================== short test summary info ===========================
FAILED tests/test_attachment_gc.py::test_raw_revives_md_inline_copy_from_workspace_original - assert (404 == 200)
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
 +  where False = <built-in method endswith of str object at 0x000001FB9A7F4500>('svc-aaa/data/state.db')
 +    where <built-in method endswith of str object at 0x000001FB9A7F4500> = 'C:\\Users\\runneradmin\\AppData\\Local\\Temp\\pytest-of-runneradmin\\pytest-0\\test_state_db_cache_respects_c0\\apps\\svc-aaa\\data\\state.db'.endswith
FAILED tests/test_speaker_tag.py::test_without_my_voice_the_placeholder_stays_and_it_says_so_once - assert 0 == 1
 +  where 0 = sum(<generator object test_without_my_voice_the_placeholder_stays_and_it_says_so_once.<locals>.<genexpr> at 0x000001FB9A947370>)
FAILED tests/test_tool_yield.py::TestBudgets::test_full_background_with_nobody_calling_waits_in_line_then_runs - AssertionError: assert {'c0-0'} == {'c0-0', 'c0-..., 'c0-5', ...}
  
  Extra items in the right set:
  'c0-2'
  'c0-6'
  'c0-1'
  'c0-3'
  'c0-7'
  'c0-4'
  'c0-5'
  
  Full diff: (-: missing in left side, +: extra in left side)
    {
        'c0-0',
  -     'c0-1',
  -     'c0-2',
  -     'c0-3',
  -     'c0-4',
  -     'c0-5',
  -     'c0-6',
  -     'c0-7',
    }
13 failed, 3498 passed, 72 skipped, 1 xpassed, 2 warnings in 401.46s (0:06:41)
```
