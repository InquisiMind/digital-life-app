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

# ── 出机清洗：MacOS 目录全部二进制的 panic 路径里的构建机家目录 ──
#   （2026-11-12 终扫主程序 638 处实锤；2026-12-24 v1.5.32 实锤 ws_probe 等
#   新增帮手二进制同样嵌 /Users/<构建机>/.cargo 路径——清洗与后面的全包
#   扫描必须同一口径，来什么二进制洗什么，不能靠清单记名字）
# 清洗表与备料步（package-local.sh）共用 packaging/stage_common.py 的同一份身份置换表
SCRUB_PATHS=()
for bin in "$APP"/Contents/MacOS/*; do
    if [ -f "$bin" ] && [ -x "$bin" ] && file "$bin" | grep -q Mach-O; then
        SCRUB_PATHS+=(--path "$bin")
    fi
done
/usr/bin/python3 packaging/stage_common.py scrub "${SCRUB_PATHS[@]}"
# 清洗后对整个 .app 再扫一遍（备料目录 + 主程序）：有残留就停，不进签名/封 DMG
if /usr/bin/python3 packaging/stage_common.py residue --path "$APP"; then
    echo "  ✅ 整包零真名零路径"
else
    echo "  ❌ 清洗残留——禁止带着构建机身份发布" >&2
    exit 1
fi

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
# 2026-11-30 教训：证书私钥的钥匙串授权弹窗没人点时，codesign 会无限期阻塞
# （11-14 与 11-30 两次构建都卡死在此，且 2>/dev/null 把失败吞掉、留下破封产物）。
# 改为带界重签：120 秒未完成即杀掉、清 .cstemp 残留、退回 adhoc，保证产线总能出包。
resign_app() {
    local sign_id="$1"
    codesign --force --deep --sign "$sign_id" "$APP" &
    local pid=$!
    for _ in $(seq 1 120); do
        kill -0 "$pid" 2>/dev/null || { wait "$pid"; return $?; }
        sleep 1
    done
    kill -9 "$pid" 2>/dev/null
    echo "  ⚠️  证书签名 120 秒未完成（钥匙串授权弹窗待确认？），退回 adhoc —— 本次构建后 TCC 授权会随升级失效"
    return 1
}
find "$APP" -name '*.cstemp*' -delete   # 上次被杀的 codesign 会留孤儿临时文件，卡住下一次重签
if resign_app "$SIGN_ID"; then
    :
else
    find "$APP" -name '*.cstemp*' -delete
    resign_app "-"
fi
find "$APP" -name '*.cstemp*' -delete
if codesign --verify --deep --strict "$APP" 2>&1; then
    echo "  ✅ 签名校验通过"
else
    echo "  ❌ 签名校验失败——出包前必须修复，禁止带着破封产物发布" >&2
    exit 1
fi

# ── 重封 DMG（2026-11-30 产线缺口：tauri 的 DMG 封装发生在本脚本清洗/重签之前，
#    直接发 bundle/dmg 里的产物 = 破封 app；上一版发布即中招）。必须从上面这份
#    清洗+重签过的 .app 重封，zlib-9 压缩。──
APP_VER=$(/usr/bin/python3 -c "import json;print(json.load(open('tauri.conf.json'))['version'])")
DMG_OUT="target/release/bundle/dmg/Digital Life_${APP_VER}_aarch64.dmg"
DMG_STAGE=$(mktemp -d /tmp/dl-dmg-stage.XXXXXX)
cp -R "$APP" "$DMG_STAGE/"
ln -s /Applications "$DMG_STAGE/Applications"
if hdiutil create -volname "Digital Life" -srcfolder "$DMG_STAGE" -format UDZO \
       -imagekey zlib-level=9 -ov -quiet "$DMG_OUT"; then
    echo "  ✅ DMG 已重封: $DMG_OUT ($(du -h "$DMG_OUT" | cut -f1 | tr -d ' '))"
else
    echo "  ❌ DMG 重封失败——禁止发布破封产物" >&2
    rm -rf "$DMG_STAGE"
    exit 1
fi
rm -rf "$DMG_STAGE"
