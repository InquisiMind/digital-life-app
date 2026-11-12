#!/bin/bash
# Digital Life Windows 版备料产线（跑在 Windows runner 的 git-bash / bash 里）
# 产出 mac-app/resources/{runtime,deps,engine,apps-template,config-template,VERSION}
# 之后 `npx tauri build`（tauri.windows.conf.json → NSIS 安装包）
#
# 与 package-local.sh（macOS）的差异：
#   - runtime=uv 管理的 base CPython 3.12 整目录平铺（python.exe 在根，无 venv 断链）
#   - deps=uv pip install --target（含 Windows wheel：sherpa-onnx/onnxruntime/
#     sounddevice 自带 PortAudio DLL；pyobjc 有 darwin marker 自动跳过）
#   - engine 拷贝用 python shutil（rsync 非_windows 原生），排除 macOS 死重 scripts/
#   - 无 otool/codesign/TCC 步（Windows 签名后续版本接入）
set -euo pipefail
export PYTHONUTF8=1   # Windows 默认 cp1252：读 UTF-8 配置（含中文）即炸
cd "$(dirname "$0")"
REPO_ROOT="$(cd .. && pwd)"
# 输出目录可用 DL_WIN_RES_OUT 隔离（本地 mac 干跑验证脚本逻辑时避免覆盖
# macOS 备料产物）；CI/默认=resources/
RES="${DL_WIN_RES_OUT:-$PWD/resources}"
# ⚠️ 不依赖系统 python（R8 实锤：windows runner 可能命中 Microsoft Store stub
# ——command -v 找得到但静默不干活，脚本两行即死）。版本 bash 原生提取；
# heredoc 一律用 [1/6] 备好的自带 runtime 解释器（PY_RUNTIME）。
APP_VER=$(grep -o '"version": *"[^"]*"' tauri.conf.json | head -1 | sed 's/.*"\([^"]*\)"$/\1/')
test -n "$APP_VER" || { echo "FATAL: cannot parse version from tauri.conf.json"; exit 1; }
WIN_PY="$RES/runtime/python/python.exe"

echo "══════════════════════════════════════════"
echo "  Digital Life Windows packaging (v$APP_VER)"
echo "══════════════════════════════════════════"

echo ""
echo "── [1/6] python runtime (base CPython 3.12, flat layout) ──"
# ⚠️ 不用 `uv python find`：它可能命中项目 .venv（拷 venv=断链产物）。
# 定向安装到独立目录，再从安装布局里找 base CPython 目录（自足：
# python.exe + DLLs + Lib），拷贝即移植。
export UV_PYTHON_INSTALL_DIR="$RES/.pyinstall"
uv python install 3.12
PYDIR="$(dirname "$(find "$UV_PYTHON_INSTALL_DIR" -maxdepth 3 -path '*cpython-3.12*' \( -name 'python.exe' -o -name 'python3' \) | sort | tail -1)")"
test -n "$PYDIR" || { echo "FATAL: uv-installed CPython 3.12 dir not found"; exit 1; }
echo "  base python dir: $PYDIR"
rm -rf "$RES/runtime/python"
mkdir -p "$RES/runtime"
cp -R "$PYDIR" "$RES/runtime/python"
rm -rf "$RES/.pyinstall"
# 剔测试库/工具链死重（Windows 布局有 tools/；unix 布局无）
rm -rf "$RES/runtime/python/tools" "$RES/runtime/python/Scripts" 2>/dev/null || true
if [[ -f "$RES/runtime/python/python.exe" ]]; then
    PY_RUNTIME="$RES/runtime/python/python.exe"
    echo "  ✅ runtime ready: $("$PY_RUNTIME" --version)"
elif [[ -x "$RES/runtime/python/bin/python3" ]]; then
    PY_RUNTIME="$RES/runtime/python/bin/python3"
    echo "  ⚠️ 非 Windows 主机干跑（unix 布局占位）——CI windows 上为 python.exe"
else
    PY_RUNTIME="$(command -v python3 || command -v python || true)"
    echo "  ⚠️ 无自带 runtime（干跑兜底系统解释器）"
fi
test -n "${PY_RUNTIME:-}" || { echo "FATAL: no interpreter for heredoc steps"; exit 1; }

echo ""
echo "── [2/6] deps (uv pip compile + --target, Windows wheels) ──"
if [[ ! -f "$WIN_PY" ]]; then
    # 非 Windows 主机干跑（本地验证脚本逻辑）：runtime 是 mac python，无 python.exe
    echo "  ⚠️ runtime 无 python.exe（非 Windows 主机干跑）——跳过 deps 解析安装"
else
mkdir -p "$RES/deps" "$RES/.pkg"
uv pip compile "$REPO_ROOT/pyproject.toml" --extra capabilities \
    --python "$WIN_PY" \
    -o "$RES/.pkg/reqs.txt" --quiet
# 单机版瘦身排除表（与 package-local.sh 同表同证据；Windows 侧无差异项）
DEPS_EXCLUDE='^(torch==|opencv-python==|speechrecognition==|sympy==|mpmath==|networkx==|filelock==|fsspec==|jinja2==|markupsafe==|onnxruntime==|flatbuffers==|protobuf==|packaging==|silero-vad==)'
grep -vE "$DEPS_EXCLUDE" "$RES/.pkg/reqs.txt" > "$RES/.pkg/reqs.filtered.txt"
echo "  resolved $(grep -c '==' "$RES/.pkg/reqs.filtered.txt" || true) packages"
uv pip install --no-deps --python "$WIN_PY" \
    --target "$RES/deps" -r "$RES/.pkg/reqs.filtered.txt" --quiet
echo "  ✅ deps installed"
fi

echo ""
echo "── [3/6] engine code (shutil copy, macOS 死重排除) ──"
rm -rf "$RES/engine"
"$PY_RUNTIME" - "$REPO_ROOT" "$RES/engine" <<'PYCOPY'
import shutil, sys
from pathlib import Path

src_root, dst_root = Path(sys.argv[1]), Path(sys.argv[2])
COPY_TOPS = ["gateway", "domain", "application", "infrastructure",
             "interfaces", "config", "models"]
EXCLUDE_NAMES = {".venv", ".git", "var", "node_modules", "__pycache__",
                 ".DS_Store", "Thumbs.db", "business", "specs", "docs",
                 "tests", "mac-app", "checklists", ".zcode", ".specify",
                 ".agents", "apps", ".env",
                 # Windows 死重：scripts/ 整目录是 macOS 工具集（.app wrapper/
                 # TCC 探针/sync-root），引擎运行时零 import
                 "scripts"}

def ignore(dir_path, names):
    return [n for n in names if n in EXCLUDE_NAMES
            or n.endswith(".pyc") or n.endswith(".bak")
            or n.endswith(".orig") or n.endswith(".rej")
            or ".bak" in n
            or n.startswith("local.yaml")]  # local.yaml* 含时间戳备份（凭据面）

for top in COPY_TOPS:
    src = src_root / top
    if not src.is_dir():
        continue
    shutil.copytree(src, dst_root / top, ignore=ignore, dirs_exist_ok=True)
    print(f"  copied {top}/")
# 凭据面严格排除（引擎 config/ 内的用户/凭据文件，同 mac 排除语义）
for sensitive in ["voice_sense.yaml", "secrets.env", "voiceprint"]:
    s = dst_root / "config" / sensitive
    if s.exists():
        shutil.rmtree(s, ignore_errors=True) if s.is_dir() else s.unlink()
        print(f"  scrubbed config/{sensitive}")
PYCOPY

echo ""
echo "── [4/6] apps-template / config-template ──"
rm -rf "$RES/apps-template" "$RES/config-template"
# 实例模板置空（首启实例数据由引擎建），目录占位保留
mkdir -p "$RES/apps-template"
"$PY_RUNTIME" - "$REPO_ROOT/config" "$RES/config-template" <<'PYCFG'
import shutil, sys
from pathlib import Path
src, dst = Path(sys.argv[1]), Path(sys.argv[2])
dst.mkdir(parents=True, exist_ok=True)
SKIP = {"voice_sense.yaml", "secrets.env", "voiceprint"}
def _skip(name: str) -> bool:
    return (name in SKIP or ".bak" in name
            or name.startswith("local.yaml"))  # local.yaml* 含时间戳备份（凭据面）
for item in src.iterdir():
    if _skip(item.name):
        continue
    if item.is_dir() and _skip(item.name):
        continue
    if item.is_dir():
        shutil.copytree(item, dst / item.name, dirs_exist_ok=True)
    else:
        shutil.copy2(item, dst / item.name)
print("  config-template ready")
PYCFG

echo ""
echo "── [5/6] VERSION stamp ──"
printf '%s' "$APP_VER" > "$RES/VERSION"
echo "  VERSION=$APP_VER"

echo ""
echo "── [6/6] 出机清洗闸（同长度字节置换，构建机身份零泄漏）──"
"$PY_RUNTIME" - "$RES" <<'PYSCRUB'
import pathlib, sys
res = pathlib.Path(sys.argv[1])
pats = [
    (b"zhanghaopu", b"dlbuild000"),
    (b"Zhanghaopu", b"Dlbuild000"),
    ("张浩普".encode(), "张小明".encode()),
    (b"115.190.165.99", b"000.000.000.00"),
]
hits = 0
for f in res.rglob("*"):
    if not f.is_file():
        continue
    try:
        data = f.read_bytes()
    except OSError:
        continue
    out = data
    for old, new in pats:
        if old in out:
            out = out.replace(old, new)
    if out != data:
        f.write_bytes(out)
        hits += 1
print(f"  scrubbed files: {hits}")
PYSCRUB
rm -rf "$RES/.pkg"
echo ""
echo "════ ✅ Windows 备料完成 → npx tauri build（tauri.windows.conf.json → NSIS）"
