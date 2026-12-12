# engine-test @ b03d3be (engine-windows-test)
- run: https://github.com/InquisiMind/digital-life-app/actions/runs/49001940831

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
s....................................................................... [  2%]
........s....................ssssssssssss............................... [  5%]
..sssssss............................................................... [  8%]
........................................................................ [ 11%]
............................................s........................... [ 14%]
...................................s.................................... [ 17%]
........................................................................ [ 20%]
........................................................................ [ 23%]
...................................................s.................... [ 26%]
...........sssssssss...................................ss.............s. [ 29%]
........................................................................ [ 32%]
........................................................................ [ 35%]
........................................................................ [ 38%]
..............................s...ssss.................................. [ 41%]
...........ss.ss.s...s...s......s..s...s..s..sssss.s.................... [ 44%]
........................................................................ [ 47%]
........................................................................ [ 50%]
........................................................................ [ 53%]
........................................................................ [ 56%]
........................................................................ [ 59%]
.........................................................sssss.......... [ 62%]
........................................................................ [ 65%]
........................................................................ [ 68%]
........................................................................ [ 71%]
.................F...................................................... [ 74%]
............................ss.......................................... [ 77%]
........................................................................ [ 80%]
........................................................................ [ 83%]
........................................................................ [ 86%]
........................................................................ [ 89%]
........................................................................ [ 92%]
........................................................................ [ 95%]
.......................................................s....X........... [ 98%]
.......................................                                  [100%]
================================== FAILURES ===================================
_____________________ test_master_endpoint_passes_payload _____________________
tests\test_tts_master_submit.py:155: in test_master_endpoint_passes_payload
    assert captured == {"text": "\u4f60\u597d", "voice": "doubao:x", "rate": "+20%",
E   AssertionError: assert {'voice': 'do...s': 42.5, ...} == {'text': '\u4f60\u597d'...'iid-b5', ...}
E     
E     Omitting 5 identical items, use -vv to show
E     Left contains 1 more item:
E     {'local_master': True}
E     
E     Full diff: (-: missing in left side, +: extra in left side)
E       {
E     -     'text': '\u4f60\u597d',
E           'voice': 'doubao:x',
E           'rate': '+20%',
E           'instance_id': 'iid-b5',
E           'reply_ts': 42.5,
E     +     'local_master': True,
E     +     'text': '\u4f60\u597d',
E       }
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
FAILED tests/test_tts_master_submit.py::test_master_endpoint_passes_payload - AssertionError: assert {'voice': 'do...s': 42.5, ...} == {'text': '\u4f60\u597d'...'iid-b5', ...}\n  \n  Omitting 5 identical items, use -vv to show\n  Left contains 1 more item:\n  {'local_master': True}\n  \n  Full diff: (-: missing in left side, +: extra in left side)\n    {\n  -     'text': '\u4f60\u597d',\n        'voice': 'doubao:x',\n        'rate': '+20%',\n        'instance_id': 'iid-b5',\n        'reply_ts': 42.5,\n  +     'local_master': True,\n  +     'text': '\u4f60\u597d',\n    }
1 failed, 2347 passed, 66 skipped, 1 xpassed, 3 warnings in 242.68s (0:04:02)
```
