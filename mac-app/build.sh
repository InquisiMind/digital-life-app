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
