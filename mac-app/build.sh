#!/bin/bash
# Digital Life Mac App 构建脚本（M1 全本地）
# 产线：package-local.sh（runtime/deps/engine/模板 → resources/）→ cargo tauri build → TCC 注入
# 用法：./build.sh [--debug]

set -euo pipefail
cd "$(dirname "$0")"

MODE="${1:---release}"
BUNDLE_FLAGS=""
if [[ "$MODE" == "--debug" ]]; then
    BUNDLE_FLAGS="--debug"
fi

echo "══════════════════════════════════════════"
echo "  Digital Life Mac App Builder (local-first M1)"
echo "══════════════════════════════════════════"

# ── Step 1: 引擎资源打包（runtime/deps/engine/apps-template/config-template）──
echo ""
echo "── [1/2] Packaging local engine resources..."
./package-local.sh

# ── Step 2: Tauri bundle（.app + .dmg）──
echo ""
echo "── [2/2] Building tauri bundle..."
source ~/.cargo/env
cargo tauri build $BUNDLE_FLAGS

echo ""
echo "══════════════════════════════════════════"
echo "  ✅ Build complete!"
echo "  Output: target/release/bundle/dmg/"
echo "══════════════════════════════════════════"
ls -lh target/release/bundle/dmg/*.dmg 2>/dev/null || echo "  (check target/release/bundle/ for output)"

# ── 打包后注入 TCC 用途声明（麦克风/摄像头）——缺了 WKWebView 收音会被系统静默拒绝 ──
APP="target/release/bundle/macos/Digital Life.app"
/usr/libexec/PlistBuddy -c "Add :NSMicrophoneUsageDescription string 'Digital Life 需要使用麦克风进行语音对话'" "$APP/Contents/Info.plist" 2>/dev/null || true
/usr/libexec/PlistBuddy -c "Add :NSCameraUsageDescription string 'Digital Life 可能需要使用摄像头进行视觉理解'" "$APP/Contents/Info.plist" 2>/dev/null || true

# ── 出机清洗：主二进制 panic 路径里的构建机家目录（2026-11-12 终扫 638 处实锤）──
/usr/bin/python3 - "$APP/Contents/MacOS/digital-life" <<'PYSCRUB'
import pathlib, sys
f = pathlib.Path(sys.argv[1])
data = f.read_bytes()
out = (data.replace(b"zhanghaopu", b"dlbuild000")
           .replace(b"Zhanghaopu", b"Dlbuild000")
           .replace("张浩普".encode(), "张小明".encode())   # 中文名兜底（2026-11-12）
           .replace(b"115.190.165.99", b"000.000.000.00"))
if out != data:
    f.write_bytes(out)
    print("  binary scrubbed: builder identity replaced")
else:
    print("  binary clean")
PYSCRUB

# ── 重签（TCC 授权稳定性的根，2026-11-11 判案）────────────────────────────
# 病根：tauri 签名发生在前，上面 PlistBuddy 改 Info.plist 在后 → 封套被打破
# （codesign 报 Info.plist=not bound / Sealed Resources=none）。TCC 按代码身份
# 键控授权（辅助功能/屏幕录制），裸签名+每次重打包 cdhash 变 → 系统设置里
# 勾过的权限在下次升级后静默失效，"os 授权总有问题"即此。
# 修两层：
#   1) 必做：PlistBuddy 后整包重签，签名封套自洽；
#   2) 升级免疫：钥匙串里建一次自签代码签名证书（名称 DigitalLifeLocal，
#      钥匙串访问→证书助理→创建证书→类型=代码签名），本脚本自动选用——
#      身份稳定后 TCC 授权跨重装/升级存活。无证书自动退回 adhoc。
SIGN_ID="-"
if security find-identity -v -p codesigning 2>/dev/null | grep -q "DigitalLifeLocal"; then
    SIGN_ID="DigitalLifeLocal"
    echo "── 重签：使用固定身份证书 DigitalLifeLocal（TCC 授权跨升级存活）──"
else
    echo "── 重签：adhoc（提示：钥匙串建一次 DigitalLifeLocal 代码签名证书，授权不再随升级丢失）──"
fi
codesign --force --deep --sign "$SIGN_ID" "$APP" 2>/dev/null
codesign --verify --deep --strict "$APP" && echo "  ✅ 签名校验通过"
