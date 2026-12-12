#!/bin/bash
# 全本地引擎打包产线（M1 单机版，specs/local-first-architecture.md）
# 产出（tauri bundle.resources 映射进 Contents/Resources）：
#   resources/runtime/python   relocatable cpython3.12（uv 管理的解释器整体拷贝）
#   resources/deps             pip/uv --target 安装的引擎依赖（pyproject 核心 + capabilities）
#   resources/engine           引擎代码（带什么/不带什么见 packaging/stage_common.py 清单）
#   resources/apps-template    空目录（出厂预置=引擎 seed_factory_presets）
#   resources/config-template  voice_sense.yaml 默认骨架（清凭据）
#   resources/VERSION          升级锚（壳比对 .installed_version 决定要不要覆盖代码）
#
# 本脚本只留 macOS 特有的步骤（解释器怎么来、otool 自检）；「包里带什么、
# 不带什么、怎么清洗、怎么安检」与 Windows 产线（package-windows.sh）共用
# packaging/stage_common.py——改一处，两端同时生效。
#
# 用法：./package-local.sh
set -euo pipefail
cd "$(dirname "$0")"

REPO_ROOT=".."
RES="resources"
STAGE="packaging/stage_common.py"
export UV_INDEX_URL="https://pypi.tuna.tsinghua.edu.cn/simple"

echo "════════════════════════════════════════════"
echo "  Local engine packaging (M1 all-local)"
echo "════════════════════════════════════════════"

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

# ── a) runtime：uv 管理的 relocatable cpython ──────────────────────────────
echo ""
echo "── [1/6] runtime: relocatable cpython3.12 ──"
rm -rf "$RES/runtime"
mkdir -p "$RES/runtime/python"

# 先在临时目录建 venv 触发 uv 安装托管解释器，再定位真身
(cd "$TMP" && uv venv --python 3.12 venv >/dev/null)
PYFIND="$(cd "$TMP" && uv python find 3.12)"
# uv 可能返回 安装根、bin/ 或 bin/python3(.12) —— 归一到安装根
case "$PYFIND" in
    */bin/python3.12) PYROOT="${PYFIND%/bin/python3.12}" ;;
    */bin/python3)    PYROOT="${PYFIND%/bin/python3}" ;;
    */bin|*/bin/)     PYROOT="${PYFIND%/bin}"; PYROOT="${PYROOT%/}" ;;
    *)                PYROOT="$PYFIND" ;;
esac
if [[ ! -x "$PYROOT/bin/python3.12" ]]; then
    echo "❌ 未定位到 uv 管理的 cpython 真身（find=${PYFIND}）" >&2
    exit 1
fi
echo "  uv-managed cpython: $PYROOT"

# ⚠️ 必须用 tar 管道做内容级拷贝，不能用 cp -R：
# macOS 26 的 APFS clonefile 让 cp 拷出的可执行文件带"伪链接"元数据
# （/usr/lib/libfakelink），dyld 会把副本解析回原路径——实测拷到 /tmp 后
# sys.prefix 仍指向 uv 数据目录，用户机器上（无原路径）会起不来。
# tar 的 open+write 是全新文件，无 clone 身份，dyld 按新路径加载。
tar -C "$PYROOT" -cf - . | tar -C "$RES/runtime/python" -xf -

# otool 自检：二进制依赖不得指向构建机绝对路径
echo "  otool check ($RES/runtime/python/bin/python3.12):"
BAD=0
while IFS=$'\t' read -r path; do
    case "$path" in
        /System/Library/*|/usr/lib/*|@executable_path/*|@rpath/*|@loader_path/*) ;;
        *) echo "    ⚠️  非系统依赖: $path"; BAD=1 ;;
    esac
done < <(otool -L "$RES/runtime/python/bin/python3.12" | tail -n +2 | sed 's/^[[:space:]]*//' | cut -f1)
# libpython 的 install name（LC_ID_DYLIB）也要查
while IFS=$'\t' read -r path; do
    case "$path" in
        "$RES/runtime/python/"*|@executable_path/*|@rpath/*|@loader_path/*) ;;
        /System/Library/*|/usr/lib/*) ;;
        *) echo "    ⚠️  libpython 记录路径: $path"; BAD=1 ;;
    esac
done < <(otool -D "$RES/runtime/python/lib/libpython3.12.dylib" 2>/dev/null | tail -n +2 | sed 's/^[[:space:]]*//' | cut -f1)
if [[ "$BAD" == 1 ]]; then
    echo "  ⚠️  otool 发现指向构建机的绝对路径（见上）；libpython 的 LC_ID_DYLIB 是"
    echo "      惰性记录（依赖方按 @executable_path rpath 找同目录副本），不影响搬运，如实存档。"
else
    echo "  ✅ 全部为系统框架 / @executable_path 相对依赖"
fi

# 后续各步统一用包里这个解释器跑（备料自检必须是它；其余步骤只用标准库）。
# 不落字节码缓存：备料目录只放源码，verify 真 import 引擎后也不留 __pycache__。
PY="$RES/runtime/python/bin/python3"
export PYTHONDONTWRITEBYTECODE=1

# ── b) deps：pyproject 核心 + capabilities extra → --target ────────────────
echo ""
echo "── [2/6] deps: uv pip --target install ──"
rm -rf "$RES/deps"
# --python 显式钉到打包解释器：compile 的目标必须=install 的目标（3.12）。
# 不钉时 uv 解释器 discovery 漂移（2026-11-10 实测打到 3.14）→ speechrecognition
# 的 audioop-lts/standard-aifc（requires-python>=3.13，marker 随目标 python 生效）
# 被选进清单，包内 3.12 安装即炸。钉 3.12 后 marker 正确排除该链。
uv pip compile "$REPO_ROOT/pyproject.toml" --extra capabilities \
    --index-url "$UV_INDEX_URL" \
    --python "$PY" \
    -o "$TMP/reqs.txt" --quiet
# 单机版瘦身排除表（逐项都有使用核查证据）——单一来源在 stage_common.py 的 DEPS_EXCLUDE
"$PY" "$STAGE" deps-filter --reqs "$TMP/reqs.txt" --out "$TMP/reqs.filtered.txt"
# --no-deps 必须：uv 会整单重新解依赖，silero-vad 声明的 torch 会被拉回来；
# 编译产物已含全部传递依赖，--no-deps 恰好按清单安装。
uv pip install --no-deps --python "$PY" \
    --target "$RES/deps" -r "$TMP/reqs.filtered.txt" --quiet
echo "  ✅ deps installed: $(du -sh "$RES/deps" | cut -f1)"
# deps 靠 PYTHONPATH 指给解释器，.pth 不会被自动处理——放进启动钩子，按 site 目录登记
# （Windows 上 pywin32 全靠 .pth；为什么必须有见 packaging/deps_sitecustomize.py）
"$PY" "$STAGE" deps-site --res "$RES"
# 清语音骨架、核对凭据要 PyYAML：依赖装好了才找得到
export PYTHONPATH="$PWD/$RES/deps"

# ── c) 引擎代码 + 出厂模板 + VERSION ───────────────────────────────────────
echo ""
echo "── [3/6] engine code ──"
"$PY" "$STAGE" engine --repo "$REPO_ROOT" --res "$RES" --with-scripts
echo ""
echo "── [4/6] apps-template / config-template ──"
"$PY" "$STAGE" templates --repo "$REPO_ROOT" --res "$RES"
echo ""
echo "── [5/6] VERSION ──"
"$PY" "$STAGE" version --res "$RES"

# ── 出机清洗 + 自检 + 安检（与 Windows 产线同一套）────────────────────────
# [6/6] 出机清洗：构建机身份同长度置换（2026-11-12 终扫实锤）——本机源码编译的
# python 全树嵌入家目录（runtime 540 文件：stdlib pyc/libpython LC 字符串表/
# _sysconfigdata）+ deps/bin shebang 绝对路径；开源红线：包内零真名零路径。
# 同长度替换对 marshal/pyc/Mach-O 字符串表/文本脚本一律安全。
echo ""
echo "── [6/6] scrub → verify → check ──"
"$PY" "$STAGE" scrub --path "$RES"
"$PY" "$STAGE" verify --res "$RES"
"$PY" "$STAGE" check --repo "$REPO_ROOT" --res "$RES" --python "$PY"

# ── 汇总 ──────────────────────────────────────────────────────────────────
echo ""
echo "════════════════════════════════════════════"
for d in runtime deps engine apps-template config-template; do
    printf "  %-16s %s\n" "$d" "$(du -sh "$RES/$d" | cut -f1)"
done
TOTAL=$(du -sh "$RES" 2>/dev/null | cut -f1)
echo "  resources/ 总计: $TOTAL"
echo "════════════════════════════════════════════"
