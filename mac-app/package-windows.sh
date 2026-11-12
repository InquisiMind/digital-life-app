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
cd "$(dirname "$0")"
REPO_ROOT="$(cd .. && pwd)"
RES="$PWD/resources"
APP_VER=$(python -c "import json;print(json.load(open('tauri.conf.json'))['version'])")
WIN_PY=resources/runtime/python/python.exe

echo "══════════════════════════════════════════"
echo "  Digital Life Windows packaging (v$APP_VER)"
echo "══════════════════════════════════════════"

echo ""
echo "── [1/6] python runtime (base CPython 3.12, flat layout) ──"
uv python install 3.12
PYROOT="$(uv python find 3.12)"
echo "  base python: $PYROOT"
rm -rf "$RES/runtime/python"
mkdir -p "$RES/runtime"
# base CPython 目录自足（python.exe + DLLs + Lib），拷贝即可移植；剔测试库/工具链死重
cp -r "$PYROOT" "$RES/runtime/python"
rm -rf "$RES/runtime/python/tools" "$RES/runtime/python/Scripts" 2>/dev/null || true
test -f "$RES/runtime/python/python.exe" || { echo "FATAL: python.exe missing in runtime copy"; exit 1; }
echo "  ✅ runtime ready: $("$RES/runtime/python/python.exe" --version)"

echo ""
echo "── [2/6] deps (uv pip compile + --target, Windows wheels) ──"
mkdir -p "$RES/deps" "$RES/.pkg"
uv pip compile "$REPO_ROOT/pyproject.toml" --extra capabilities \
    --python "$RES/runtime/python/python.exe" \
    -o "$RES/.pkg/reqs.txt" --quiet
# 单机版瘦身排除表（与 package-local.sh 同表同证据；Windows 侧无差异项）
DEPS_EXCLUDE='^(torch==|opencv-python==|speechrecognition==|sympy==|mpmath==|networkx==|filelock==|fsspec==|jinja2==|markupsafe==|onnxruntime==|flatbuffers==|protobuf==|packaging==|silero-vad==)'
grep -vE "$DEPS_EXCLUDE" "$RES/.pkg/reqs.txt" > "$RES/.pkg/reqs.filtered.txt"
# py3.12 stdlib 移除 audioop（mac 侧同坑）——防御性追加，重复安装无害
grep -q '^audioop-lts' "$RES/.pkg/reqs.filtered.txt" || echo "audioop-lts" >> "$RES/.pkg/reqs.filtered.txt"
echo "  resolved $(grep -c '==' "$RES/.pkg/reqs.filtered.txt" || true) packages"
uv pip install --no-deps --python "$RES/runtime/python/python.exe" \
    --target "$RES/deps" -r "$RES/.pkg/reqs.filtered.txt" --quiet
echo "  ✅ deps installed"

echo ""
echo "── [3/6] engine code (shutil copy, macOS 死重排除) ──"
rm -rf "$RES/engine"
python - "$REPO_ROOT" "$RES/engine" <<'PYCOPY'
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
            or (n.startswith("local.yaml")) ]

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
python - "$REPO_ROOT/config" "$RES/config-template" <<'PYCFG'
import shutil, sys
from pathlib import Path
src, dst = Path(sys.argv[1]), Path(sys.argv[2])
dst.mkdir(parents=True, exist_ok=True)
SKIP = {"local.yaml", "voice_sense.yaml", "secrets.env", "voiceprint"}
for item in src.iterdir():
    if item.name in SKIP or item.name.endswith(".bak"):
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
python - "$RES" <<'PYSCRUB'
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
