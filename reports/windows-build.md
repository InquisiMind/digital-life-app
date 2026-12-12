# windows-build @ 5566af2 (windows-build)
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
## 日志尾部（mac-app/build-win.log，最后 400 行）
```
════════════════════════════════════════════
  Digital Life Windows packaging
════════════════════════════════════════════

── [1/6] python runtime (base CPython 3.12, flat layout) ──
Downloading cpython-3.12.16-windows-x86_64-none (download) (21.3MiB)
 Downloaded cpython-3.12.16-windows-x86_64-none (download)
Installed Python 3.12.16 in 1.00s
 + cpython-3.12.16-windows-x86_64-none (python3.12.exe)
warning: `C:\Users\runneradmin\.local\bin` is not on your PATH. To use installed Python executables, run `$env:PATH = "C:\Users\runneradmin\.local\bin;$env:PATH"` or `uv python update-shell`.
  base python dir: /d/a/digital-life-app/digital-life-app/mac-app/resources/.pyinstall/cpython-3.12.16-windows-x86_64-none
  ✅ runtime ready: Python 3.12.16

── [2/6] deps (uv pip compile + --target, Windows wheels) ──
  resolved 65 packages（单机版瘦身排除表已应用，砍掉 15 个）
  ✅ deps installed: 251M

── [3/6] engine code ──
  copied gateway/
  copied domain/
  copied application/
  copied infrastructure/
  copied interfaces/
  copied config/
  ⚠️ 没有 models/（VAD/声纹/降噪/唤醒权重）——相关能力走降级兜底

── [4/6] apps-template / config-template ──
  voice_sense.yaml 骨架就绪（来源 config/voice_sense.example.yaml，凭据已清）

── [5/6] VERSION stamp ──
  VERSION=1.5.31

── [6/6] scrub → verify → check（与 macOS 产线同一套）──
  出机清洗：本机没有身份表（identity.local.txt），这条产线声明了没表是预期的——没洗任何东西。构建机身份有没有进产物，这一步和残留扫描都查不了
  ❌ 备料自检未通过：
     - import 失败 mcp（mcp）: ModuleNotFoundError: No module named 'pywintypes'
  已把解释器自带的 site-packages 摘出查找路径（2 项）——只认包里的依赖
  ⚠️ 1 个包的 RECORD 没登记任何包内文件、无从核对: pypiwin32-223.dist-info
── 阶段结果 ──
(NSIS 步骤未启动)
── 壳单测 ──
(没跑到)
── exe 产物 ──
(无)
── 装包体检 ──

---

## 安装路径场景 plain：体检没跑到（看上面哪一步断了）

---

## 安装路径场景 zh：体检没跑到（看上面哪一步断了）
```
