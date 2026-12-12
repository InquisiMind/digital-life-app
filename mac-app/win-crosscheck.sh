#!/bin/bash
# 在 mac 上给 Windows 目标做编译检查（没有 Windows 机器时的本机闸，2026-12-12）
#
#   bash mac-app/win-crosscheck.sh
#
# 做的是：cargo check --target x86_64-pc-windows-msvc --tests
#   - 类型、Windows API 签名、cfg(target_os = "windows") 分支写没写错——都查得出来；
#   - --tests：连只在 Windows 上编译的单测（src/platform/windows.rs 里
#     #[cfg(all(test, target_os = "windows"))]）一起过类型检查，免得它们拖累云端出包；
#   - 只做类型检查，不链接、不产出 exe。真正的 Windows 包在云端出
#     （.github/workflows/windows.yml）。
#
# 查不出来的：逻辑对不对（例：pid_alive 曾把「活着」判成「已退出」，编译照样全绿）。
# Windows 专属代码收尾时要逐行按 Windows 语义读一遍；能写成单测的写成单测，随云端
# 出包跑（cargo test --release）。
#
# 前置：rustup target add x86_64-pc-windows-msvc（缺了脚本会提示）。
# 资源编译器：mac 上没有 Windows 的 rc.exe / llvm-rc，而构建脚本要调它编图标与清单。
# 类型检查不需要它的产物，这里放一个占位（被问版本就答、/fo 指的输出文件建个空的）。
set -euo pipefail
cd "$(dirname "$0")"

TARGET=x86_64-pc-windows-msvc
if ! rustup target list --installed | grep -qx "$TARGET"; then
    echo "缺 Windows 目标：rustup target add $TARGET" >&2
    exit 1
fi

STUB_DIR="$(mktemp -d)"
trap 'rm -rf "$STUB_DIR"' EXIT
cat > "$STUB_DIR/llvm-rc" <<'EOF'
#!/bin/bash
case " $* " in *" /? "*) echo "llvm-rc stub"; exit 0;; esac
prev=""
for a in "$@"; do
    if [ "$prev" = "/fo" ]; then : > "$a"; fi
    prev="$a"
done
exit 0
EOF
chmod +x "$STUB_DIR/llvm-rc"

PATH="$STUB_DIR:$PATH" cargo check --target "$TARGET" --tests
