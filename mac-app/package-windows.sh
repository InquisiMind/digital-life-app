#!/bin/bash
# Digital Life Windows 版备料产线（跑在 Windows runner 的 git-bash / bash 里）
# 产出 mac-app/resources/{runtime,deps,engine,apps-template,config-template,VERSION}
# 之后 `npx tauri build`（tauri.windows.conf.json → NSIS 安装包）
#
# 与 package-local.sh（macOS）的差异只有三处：
#   - runtime=uv 管理的 base CPython 3.12 整目录平铺（python.exe 在根，无 venv 断链）
#   - deps=uv pip install --target（按 Windows wheel 解析：sherpa-onnx/sounddevice
#     自带 PortAudio DLL；pyobjc 有 darwin marker 自动跳过）
#   - 无 otool/codesign 步（Windows 签名后续版本接入）
# 「包里带什么/不带什么/怎么清洗/怎么安检」两端共用 packaging/stage_common.py
# ——改一处，双端同时生效。
#
# 模型权重（models/，VAD/声纹/降噪/唤醒，约 139MB）不入库：云端 checkout 里没有，
# 出包就不带（相关能力走降级兜底）。要带：把权重目录备好后用
# DL_WIN_MODELS_DIR=<目录> 指过来。
set -euo pipefail
export PYTHONUTF8=1   # Windows 默认 cp1252：读 UTF-8 配置（含中文）即炸
cd "$(dirname "$0")"
REPO_ROOT="$(cd .. && pwd)"
# 输出目录可用 DL_WIN_RES_OUT 隔离（本地 mac 干跑验证脚本逻辑时避免覆盖
# macOS 备料产物）；CI/默认=resources/
RES="${DL_WIN_RES_OUT:-$PWD/resources}"
STAGE="packaging/stage_common.py"
# 版本号早失败：VERSION 戳读不到，壳的升级判断就是坏的
grep -q '"version": *"[^"]*"' tauri.conf.json \
    || { echo "FATAL: cannot parse version from tauri.conf.json"; exit 1; }

echo "════════════════════════════════════════════"
echo "  Digital Life Windows packaging"
echo "════════════════════════════════════════════"

echo ""
echo "── [1/6] python runtime (base CPython 3.12, flat layout) ──"
# ⚠️ 不依赖系统 python（R8 实锤：windows runner 可能命中 Microsoft Store stub
# ——command -v 找得到但静默不干活，脚本两行即死）。版本 bash 原生提取；
# 后续各步一律用 [1/6] 备好的自带 runtime 解释器（PY_RUNTIME）。
# ⚠️ 不用 `uv python find`：它可能命中项目 .venv（拷 venv=断链产物）。
# 定向安装到独立目录，再从安装布局里找 base CPython 目录（自足：
# python.exe + DLLs + Lib），拷贝即移植。
export UV_PYTHON_INSTALL_DIR="$RES/.pyinstall"
uv python install 3.12
PYDIR="$(dirname "$(find "$UV_PYTHON_INSTALL_DIR" -maxdepth 3 -path '*cpython-3.12*' \( -name 'python.exe' -o -name 'python3' \) | sort | tail -1)")"
test -n "$PYDIR" || { echo "FATAL: uv-installed CPython 3.12 dir not found"; exit 1; }
# Windows 布局 python.exe 就在安装根；unix 布局（非 Windows 主机干跑）在 bin/ 下，
# 安装根要再上一层——否则拷进去的 runtime 连 Lib/ 都没有
if [[ "$(basename "$PYDIR")" == "bin" ]]; then PYDIR="$(dirname "$PYDIR")"; fi
echo "  base python dir: $PYDIR"
rm -rf "$RES/runtime/python"
mkdir -p "$RES/runtime"
cp -R "$PYDIR" "$RES/runtime/python"
rm -rf "$RES/.pyinstall"
# 剔测试库/工具链死重（Windows 布局有 tools/；unix 布局无）
rm -rf "$RES/runtime/python/tools" "$RES/runtime/python/Scripts" 2>/dev/null || true
WIN_PY="$RES/runtime/python/python.exe"
DRY_RUN=""
if [[ -f "$WIN_PY" ]]; then
    PY_RUNTIME="$WIN_PY"
    echo "  ✅ runtime ready: $("$PY_RUNTIME" --version)"
else
    # 非 Windows 主机干跑（本地验证脚本逻辑）：runtime 是 unix 布局
    DRY_RUN=1
    if [[ -x "$RES/runtime/python/bin/python3" ]]; then
        PY_RUNTIME="$RES/runtime/python/bin/python3"
    else
        PY_RUNTIME="$(command -v python3 || command -v python || true)"
    fi
    test -n "${PY_RUNTIME:-}" || { echo "FATAL: no interpreter for staging steps"; exit 1; }
    echo "  ⚠️ 非 Windows 主机干跑（runtime 是 unix 布局）——CI windows 上为 python.exe"
fi
# 不落字节码缓存：备料目录只放源码，verify 真 import 引擎后也不留 __pycache__
export PYTHONDONTWRITEBYTECODE=1
stage() { "$PY_RUNTIME" "$STAGE" "$@"; }

echo ""
echo "── [2/6] deps (uv pip compile + --target, Windows wheels) ──"
# 目标平台：真跑按自带解释器来；干跑（非 Windows 主机，没有 python.exe）显式指定
# Windows + 同个大版本号——解析、下载的仍然是 Windows wheel。干跑也真装依赖：借本机
# 旧备料目录里的包来「跑通后面的步骤」是假通过（旧目录哪天不在就断，验的也不是这次
# 的依赖清单；2026-12-12 干净检出模拟实锤）。
if [[ -n "$DRY_RUN" ]]; then
    UV_TARGET=(--python-platform windows
        --python-version "$("$PY_RUNTIME" -c 'import sys; print("%d.%d" % sys.version_info[:2])')")
else
    UV_TARGET=(--python "$WIN_PY")
fi
# 从零装：上一次备料剩下的依赖不清掉，被换掉/被瘦身表砍掉的旧包会一直留在 deps 里
rm -rf "$RES/deps"
mkdir -p "$RES/deps" "$RES/.pkg"
uv pip compile "$REPO_ROOT/pyproject.toml" --extra capabilities "${UV_TARGET[@]}" \
    -o "$RES/.pkg/reqs.txt" --quiet
# 单机版瘦身排除表（逐项都有使用核查证据）——单一来源在 stage_common.py 的 DEPS_EXCLUDE
stage deps-filter --reqs "$RES/.pkg/reqs.txt" --out "$RES/.pkg/reqs.filtered.txt"
# --no-deps：编译产物已含全部传递依赖，整单重解会把 silero-vad 的 torch 拉回来
uv pip install --no-deps "${UV_TARGET[@]}" \
    --target "$RES/deps" -r "$RES/.pkg/reqs.filtered.txt" --quiet
rm -rf "$RES/.pkg"
echo "  ✅ deps installed: $(du -sh "$RES/deps" | cut -f1)"
# deps 靠 PYTHONPATH 指给解释器，.pth 不会被自动处理——放进启动钩子，按 site 目录登记
# （Windows 上 pywin32 全靠 .pth，不补这一步 mcp 都导入不了；见 packaging/deps_sitecustomize.py）
# 干跑（非 Windows 主机）时后面每一步开头会多一段 pywin32.pth 的 Error processing line：
# pywin32 是 Windows 专属依赖，它的 .pth 里写的是反斜杠目录，在 mac 上引导不起来——
# 这正说明钩子在干活；云端 Windows 上没有这一段
stage deps-site --res "$RES"
# 清语音骨架、核对凭据要 PyYAML：依赖装好了才找得到
export PYTHONPATH="$RES/deps"

echo ""
echo "── [3/6] engine code ──"
stage engine --repo "$REPO_ROOT" --res "$RES" ${DL_WIN_MODELS_DIR:+--models-dir "$DL_WIN_MODELS_DIR"}
echo ""
echo "── [4/6] apps-template / config-template ──"
# 语音骨架来源：本机有 config/voice_sense.yaml 用它，没有（云端干净 checkout）
# 用入库的出厂基线 config/voice_sense.example.yaml——两条产线同一个规则
stage templates --repo "$REPO_ROOT" --res "$RES"
echo ""
echo "── [5/6] VERSION stamp ──"
stage version --res "$RES"

echo ""
echo "── [6/6] scrub → verify → check（与 macOS 产线同一套）──"
# 出机清洗：身份表（packaging/identity.local.txt）不入库，云端 checkout 里没有——
# --allow-missing 明确声明「这条产线上没表是预期的」：跳过，并在日志里写明没洗。
# 不带这个参数，scrub 没表就报错（macOS 产线保持那样：本机出包丢了表必须停下来）。
# 哪天换到有身份表的机器上出 Windows 包，表在就照常洗。
stage scrub --path "$RES" --allow-missing
CHECK_ARGS=(check --repo "$REPO_ROOT" --res "$RES")
if [[ -n "$DRY_RUN" ]]; then
    echo "  ⚠️ 干跑——跳过备料自检（没有 Windows 依赖可验；云端 CI 会跑）"
else
    stage verify --res "$RES"
    CHECK_ARGS+=(--python "$WIN_PY")
fi
stage "${CHECK_ARGS[@]}"

echo ""
echo "════ ✅ Windows 备料完成 → npx tauri build（tauri.windows.conf.json → NSIS）"
