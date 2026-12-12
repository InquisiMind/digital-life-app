# windows-smoke @ 5566af2 (windows-build)
- run: https://github.com/InquisiMind/digital-life-app/actions/runs/48930549118

## job/step 结论
```
job: engine-windows-test -> in_progress
  step: Set up job -> success
  step: Run actions/checkout@v4 -> success
  step: Run actions/setup-python@v5 -> success
  step: Install engine + capabilities + dev -> in_progress
  step: Run engine test suite -> pending
  step: Engine smoke (/health) -> pending
  step: Upload test log -> pending
  step: Publish report to ci-report branch -> pending
  step: Post Run actions/setup-python@v5 -> pending
  step: Post Run actions/checkout@v4 -> pending
job: windows-build -> in_progress
  step: Set up job -> success
  step: Run actions/checkout@v4 -> success
  step: Run astral-sh/setup-uv@v5 -> success
  step: Run actions/setup-node@v4 -> success
  step: Run dtolnay/rust-toolchain@stable -> success
  step: Run swatinem/rust-cache@v2 -> success
  step: Package resources (runtime/deps/engine + 备料自检 + 出机安检) -> failure
  step: Cargo build (release, limited jobs) -> skipped
  step: Shell unit tests (cargo test --release) -> skipped
  step: Built binary carries no builder identity -> skipped
  step: Build NSIS installer -> skipped
  step: Upload installer -> skipped
  step: Install + smoke test（真装真跑，两种安装路径各一遍） -> skipped
  step: Upload smoke report + screenshots -> success
  step: Upload build logs -> success
  step: Publish reports to ci-report branch -> in_progress
  step: Verdict：壳单测有失败 → 这次出的包不可用 -> pending
  step: Post Run swatinem/rust-cache@v2 -> pending
  step: Post Run actions/setup-node@v4 -> pending
  step: Post Run astral-sh/setup-uv@v5 -> pending
  step: Post Run actions/checkout@v4 -> pending
```
## 日志尾部（smoke-combined.md，最后 400 行）
```

---

## 安装路径场景 plain：体检没跑到（看上面哪一步断了）

---

## 安装路径场景 zh：体检没跑到（看上面哪一步断了）
```
