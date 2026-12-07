#!/bin/bash
# 壳换装签名收尾（2026-12-07 根修，配合 swap 类脚本在落盘后调用）：
#
#   bash mac-app/swap-resign.sh            # 默认签 /Applications/Digital Life.app
#   bash mac-app/swap-resign.sh /path/to/Digital\ Life.app
#
# 病根（勿回退）：只重签 Contents/MacOS 两件 MachO 会炸 TCC——
#   ① 裸签 identifier 缺省=文件名 digital-life，整包 sign-app.sh 签的是
#      CFBundleIdentifier com.inquisimind.digital-life；每翻一次，
#      TCC csreq 比对失败 → 屏幕录制/辅助功能授权作废（zhp 12-07 晚实证）。
#   ② 只换件不重封 → 包封印（CodeResources）坏，系统同样判无效签名。
#   ③ 备份件（*.bak-pair）留在 Contents/MacOS 会被封印当子组件验死。
#
# 正确顺序：MachO 带 --identifier 签 → 备份件出包 → 整包重封（不 --deep，
# 嵌套件原签名还在；哈希全部 Resources ≈53s，免不掉）→ --verify 必须绿。
set -euo pipefail
APP="${1:-/Applications/Digital Life.app}"
BIN="$APP/Contents/MacOS"
IDENTITY="DigitalLifeLocal"
BUNDLE_ID="$(defaults read "$APP/Contents/Info.plist" CFBundleIdentifier)"
BACKUPS="$HOME/Library/Application Support/DigitalLife/backups"

# ① 主程序按包标识签（TCC csreq 逐字比对这一行）；辅助 MachO 按文件名签
codesign --force --sign "$IDENTITY" --identifier "$BUNDLE_ID" --timestamp=none "$BIN/digital-life"
for b in "$BIN"/*; do
  base="$(basename "$b")"
  [ "$base" = "digital-life" ] && continue
  case "$base" in *.bak-pair*) continue ;; esac
  [ -x "$b" ] && file "$b" | grep -q Mach-O && codesign --force --sign "$IDENTITY" --timestamp=none "$b" || true
done

# ② 备份件出包（封印把包内每个文件都当子组件验）
mkdir -p "$BACKUPS"
for bak in "$BIN"/*.bak-pair; do
  [ -e "$bak" ] || continue
  mv "$bak" "$BACKUPS/$(basename "$bak")-$(date +%m%d-%H%M)"
done

# ③ 整包重封 + 验封
codesign --force --sign "$IDENTITY" "$APP"
codesign --verify "$APP"
codesign -d -r- "$BIN/digital-life" 2>&1 | grep designated
echo "✅ 换装签名收尾完成——TCC 授权跨换装保持"
