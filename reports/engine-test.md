# engine-test @ 0b519f9 (engine-windows-test)
- run: https://github.com/InquisiMind/digital-life-app/actions/runs/51001049362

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
  step: Upload test log -> success
  step: Publish report to ci-report branch -> in_progress
  step: Post Run actions/setup-python@v5 -> pending
  step: Post Run actions/checkout@v4 -> pending
```
## 日志尾部（pytest-win.log，最后 150 行）
```
E       line-0178
E       line-0179
E       line-0180
E       line-0181
E       line-0182
E       line-0183
E       line-0184
E       line-0185
E       line-0186
E       line-0187
E       line-0188
E       line-0189
E       line-0190
E       line-0191
E       line-0192
E       line-0193
E       line-0194
E       line-0195
E       line-0196
E       line-0197
E       line-0198
E       line-0199
______________________ test_stamp_caps_deep_beyond_limit ______________________
tests\test_mcp_tools_source_stamp.py:60: in test_stamp_caps_deep_beyond_limit
    assert "late.py" not in joined                            # \u8d85\u6df1\u88ab\u622a\u6389
    ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
E   AssertionError: assert 'late.py' not in '.\na\\b\\c\...src\\main.py'
E     
E     'late.py' is contained here:
E       .
E       a\b\c\d\e\f\g\late.py
E     ?               +++++++
E       ctl
E       ctl
E       src\helper.py
E       src\main.py
============================== warnings summary ===============================
tests/test_attachment_multimodal.py::test_register_attachment_local_png_file
  D:\a\digital-life-app\digital-life-app\interfaces\tools\vision_tool.py:139: DeprecationWarning: 'imghdr' is deprecated and slated for removal in Python 3.13
    import imghdr

tests/test_channel_config_convergence.py::test_gate_runs_before_the_adapter_import
  C:\hostedtoolcache\windows\Python\3.12.10\x64\Lib\site-packages\lark_oapi\ws\pb\google\protobuf\internal\well_known_types.py:91: DeprecationWarning: datetime.datetime.utcfromtimestamp() is deprecated and scheduled for removal in a future version. Use timezone-aware objects to represent datetimes in UTC: datetime.datetime.fromtimestamp(timestamp, datetime.UTC).
    _EPOCH_DATETIME_NAIVE = datetime.datetime.utcfromtimestamp(0)

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
=========================== short test summary info ===========================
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
FAILED tests/test_mcp_tools_source_stamp.py::test_stamp_caps_deep_beyond_limit - AssertionError: assert 'late.py' not in '.\na\\b\\c\...src\\main.py'
  
  'late.py' is contained here:
    .
    a\b\c\d\e\f\g\late.py
  ?               +++++++
    ctl
    ctl
    src\helper.py
    src\main.py
2 failed, 3154 passed, 70 skipped, 1 xpassed, 2 warnings in 342.08s (0:05:42)
```
