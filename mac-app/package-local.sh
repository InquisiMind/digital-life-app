#!/bin/bash
# 全本地引擎打包产线（M1 单机版，specs/local-first-architecture.md）
# 产出（tauri bundle.resources 映射进 Contents/Resources）：
#   resources/runtime/python   relocatable cpython3.12（uv 管理的解释器整体拷贝）
#   resources/deps             pip/uv --target 安装的引擎依赖（pyproject 核心 + capabilities）
#   resources/engine           引擎代码（gateway/domain/application/infrastructure/interfaces/config/models）
#   resources/apps-template    空目录（出厂预置=引擎 seed_factory_presets，见 [4/5]）
#   resources/config-template  voice_sense.yaml 默认骨架（清凭据）
#
# 用法：./package-local.sh
set -euo pipefail
cd "$(dirname "$0")"

REPO_ROOT=".."
RES="resources"
export UV_INDEX_URL="https://pypi.tuna.tsinghua.edu.cn/simple"

echo "════════════════════════════════════════════"
echo "  Local engine packaging (M1 all-local)"
echo "════════════════════════════════════════════"

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

# ── a) runtime：uv 管理的 relocatable cpython ──────────────────────────────
echo ""
echo "── [1/5] runtime: relocatable cpython3.12 ──"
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
    echo "❌ 未定位到 uv 管理的 cpython 真身（find=$PYFIND）" >&2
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

# ── b) deps：pyproject 核心 + capabilities extra → --target ────────────────
echo ""
echo "── [2/5] deps: uv pip --target install ──"
rm -rf "$RES/deps"
# --python 显式钉到打包解释器：compile 的目标必须=install 的目标（3.12）。
# 不钉时 uv 解释器 discovery 漂移（2026-11-10 实测打到 3.14）→ speechrecognition
# 的 audioop-lts/standard-aifc（requires-python>=3.13，marker 随目标 python 生效）
# 被选进清单，包内 3.12 安装即炸。钉 3.12 后 marker 正确排除该链。
uv pip compile "$REPO_ROOT/pyproject.toml" --extra capabilities \
    --index-url "$UV_INDEX_URL" \
    --python "$RES/runtime/python/bin/python3" \
    -o "$TMP/reqs.txt" --quiet
# 单机版瘦身排除表（2026-11-04）：逐项都有使用核查证据，砍的都是死重量或
# 有降级安全带的懒加载链。直接砍：
#   torch              — silero-vad 声明的依赖（579MB），引擎只读 onnx 权重从不 import
#   opencv-python      — cv2 全仓（gateway/domain/application/infrastructure/
#                        interfaces）零 import
#   speechrecognition  — 全仓零 import（包内 37M 是 pocketsphinx 数据）
#   sympy/mpmath/networkx/filelock/fsspec/jinja2/markupsafe — torch 专属传递依赖，
#                        引擎零 import；torch 砍后成孤儿，一并排除
#   （lark-oapi 已摘除排除 2026-11-09：当初判断"只有调试路径懒加载"没算到
#    实例 worker 模式——run_instance_gateway→create_adapters_from_config
#    真建 FeishuAdapter，缺包=飞书入站全断（出站裸 HTTP API 不受影响，
#    "zero 能发不能收"实锤）。v1 飞书是三支柱；requests-toolbelt/websockets
#    是其专属依赖一并恢复。）
#   onnxruntime        — 仅 voice_session.py:169 VADSegmenter.__init__ 函数内
#                        懒加载；缺包构造即 ImportError，由语音会话入口兜住，
#                        基础语音走云端 RTASR 不受影响。flatbuffers/protobuf/
#                        packaging 是其传递依赖，随砍。
#   silero-vad         — 引擎从不 import 该包（顶层 import torch 只会崩），
#                        权重已有仓库 models/vad/silero_vad.onnx 兜底路径。
#   sherpa-onnx        — 2026-11-05 转写卡顿复盘后移出排除表（pyproject 已
#                        显式声明，wheel 仅 ~2MB）：此前打包版漏装 → VAD 恒
#                        降级能量门 → 终断锚点被 8s 余晖拖走 → 成句后 8~17s
#                        才出事件。它的"降级安全带"实测不可接受，VAD 必须
#                        真在。sherpa-onnx-core 是其依赖随主包进（--no-deps
#                        按编译清单装，compile 会把它列为传递依赖）。
#   pycryptodome(Crypto) 虽源自 lark-oapi，按必留项保留在清单里；setuptools
#   同理保留（uv compile 把它列为 torch 依赖，但项本身仍在清单中）。
DEPS_EXCLUDE='^(torch==|opencv-python==|speechrecognition==|sympy==|mpmath==|networkx==|filelock==|fsspec==|jinja2==|markupsafe==|onnxruntime==|flatbuffers==|protobuf==|packaging==|silero-vad==)'
grep -vE "$DEPS_EXCLUDE" "$TMP/reqs.txt" > "$TMP/reqs.filtered.txt"
echo "  resolved $(grep -c '==' "$TMP/reqs.filtered.txt") packages（单机版瘦身排除表已应用：torch/cv2/speech_recognition/sympy/onnxruntime/silero-vad 及其孤儿依赖；lark-oapi+websockets 已恢复 2026-11-09，sherpa-onnx 保留）"
# --no-deps 必须：uv 会整单重新解依赖，silero-vad 声明的 torch 会被拉回来；
# 编译产物已含全部传递依赖，--no-deps 恰好按清单安装。
uv pip install --no-deps --python "$RES/runtime/python/bin/python3" \
    --target "$RES/deps" -r "$TMP/reqs.filtered.txt" --quiet
echo "  ✅ deps installed: $(du -sh "$RES/deps" | cut -f1)"

# ── c) engine 代码 ─────────────────────────────────────────────────────────
echo ""
echo "── [3/5] engine code ──"
rm -rf "$RES/engine"
mkdir -p "$RES/engine"
rsync -a --delete \
    --exclude='.venv' --exclude='.git' --exclude='var' \
    --exclude='node_modules' --exclude='__pycache__' \
    --exclude='*.pyc' --exclude='.DS_Store' \
    --exclude='*.bak*' --exclude='*.orig' --exclude='*.rej' \
    --exclude='business' --exclude='specs' --exclude='docs' \
    --exclude='tests' --exclude='mac-app' \
    --exclude='checklists' --exclude='.zcode' \
    --exclude='.specify' --exclude='.agents' \
    --exclude='apps' \
    --exclude='config/local.yaml*' --exclude='config/*.bak*' \
    --exclude='config/voice_sense.yaml' \
    --exclude='config/secrets.env' --exclude='secrets.env' \
    --exclude='config/voiceprint' \
    --exclude='config/perception.yaml' \
    --exclude='.env' \
    "$REPO_ROOT/gateway" \
    "$REPO_ROOT/domain" \
    "$REPO_ROOT/application" \
    "$REPO_ROOT/infrastructure" \
    "$REPO_ROOT/interfaces" \
    "$REPO_ROOT/config" \
    "$REPO_ROOT/scripts" \
    "$RES/engine/"

# models/：VAD 权重等二进制（gitignore 根锚，不入 git）。缺省不炸打包，
# VAD 走 sherpa-onnx 轮内数据兜底（voice_session.py 轮内 data 路径）。
if [[ -d "$REPO_ROOT/models" ]]; then
    rsync -a "$REPO_ROOT/models" "$RES/engine/"
    echo "  models/ 已并入（silero_vad.onnx 等）"
else
    echo "  ⚠️ 仓库无 models/，VAD 权重走轮内兜底"
fi

# 机器相关的 workspace 模板 → 单机版中立路径（打包产物内修改，仓库文件只读）
sed -i '' 's|root_template: ~/Documents/探索项目/工作区/{instance_name}|root_template: ~/Documents/DigitalLife/{instance_name}|' \
    "$RES/engine/config/default.yaml"

# ── 出厂隐藏事件清单：单一来源=仓库 config/event_types_hidden.yaml 原样拷贝。
# 2026-11-10 事件面终态（zhp 逐类批准可见 12 类 + awaiting_reply 也正常）：
# hidden 已清空，打包不再追加任何条目（旧追加 initiative/budget_soft_warning/
# self_iteration 三类与批准可见面冲突，已撤）。
cp "$REPO_ROOT/config/event_types_hidden.yaml" "$RES/engine/config/event_types_hidden.yaml"
echo "  ✅ event_types_hidden.yaml 写入（终态：无出厂隐藏，13 类全部正常）"

# ── d) apps-template：不携带出厂实例（2026-11-11 定案）─────────────────────
# 出厂预置唯一权威=引擎首启 seed_factory_presets（infrastructure/bootstrap/
# instance.py：小满+小力+内部群，follow_default 全配好，幂等闩防老机器复活）。
# 此前模板带「贝塔骨架」→ 新首启注册表非空 → seed 被幂等闩短路 → 新装机只
# 得到贝塔（无 follow_default、无马仔无群），拍板的三预置成死代码。
# 模板目录保留为空：tauri bundle.resources 映射要求路径存在，main.rs 首启
# 拷空目录=no-op。
echo ""
echo "── [4/5] apps-template ──"
rm -rf "$RES/apps-template"
mkdir -p "$RES/apps-template"
echo "  ✅ apps-template 置空——出厂预置归 seed_factory_presets（小满+小力+内部群）"

# ── e) config-template：voice_sense.yaml 骨架（清凭据）────────────────────
echo ""
echo "── [5/5] config-template ──"
rm -rf "$RES/config-template"
mkdir -p "$RES/config-template"
cp "$REPO_ROOT/config/voice_sense.yaml" "$RES/config-template/voice_sense.yaml"
PYTHONPATH="$PWD/$RES/deps" "$RES/runtime/python/bin/python3" - "$RES/config-template/voice_sense.yaml" <<'PYEOF'
import sys, yaml
p = sys.argv[1]
d = yaml.safe_load(open(p, encoding="utf-8"))
wv = d.get("web_voice") or {}
# 开源清洁三连（2026-11-12）：①default_instance=活配置快照带出的实例 UUID
# （小满 iid 泄进出厂模板+新机器指向不存在实例，双坏）②剩余凭据字段 ③
# voiceprint/ambient 等行为字段保留出厂默认
for k in ("default_instance",):
    if k in wv:
        wv[k] = ""
sa = wv.get("stream_asr")
if isinstance(sa, dict):
    for k in ("app_id", "api_key", "api_secret"):
        if k in sa:
            sa[k] = ""
vx = wv.get("voxcpm")
if isinstance(vx, dict):
    vx["url"] = ""
    vx["api_key"] = ""
yaml.safe_dump(d, open(p, "w", encoding="utf-8"), allow_unicode=True, sort_keys=False)
print("  voice_sense.yaml credentials cleared")
PYEOF

# ── e) VERSION：升级模型锚点（ensure_root 比对 .installed_version 决定
#      覆盖代码目录；2026-11-05 事故修复——此前产线从不生成 VERSION，
#      bundle_ver 恒空 → upgrade 恒 False，重装 dmg 后旧 ROOT 代码永不被覆盖）──
APP_VER=$(/usr/bin/python3 -c "import json;print(json.load(open('tauri.conf.json'))['version'])")
printf '%s' "$APP_VER" > "$RES/VERSION"

# ── [6/6] 出机清洗：构建机身份同长度置换（2026-11-12 终扫实锤）─────────────
# 本机源码编译的 python 全树嵌入 /Users/zhanghaopu（runtime 540 文件：stdlib
# pyc/libpython LC 字符串/_sysconfigdata）+ deps/bin shebang 绝对路径 19——
# 开源红线：包内零真名零路径。同长度替换（zhanghaopu=10 → dlbuild000=10）对
# marshal/pyc/Mach-O 字符串表/文本脚本一律安全；出机前统一过闸。
echo "── [6/6] scrub builder identity ──"
/usr/bin/python3 - "$RES" <<'PYSCRUB'
import pathlib, sys
root = pathlib.Path(sys.argv[1])
pats = [(b"zhanghaopu", b"dlbuild000"), (b"Zhanghaopu", b"Dlbuild000"),
        ("张浩普".encode(), "张小明".encode()),  # 张浩普→张小明（兜底）
        (b"115.190.165.99", b"000.000.000.00")]
n = 0
for f in root.rglob("*"):
    if not f.is_file():
        continue
    try:
        data = f.read_bytes()
    except OSError:
        continue
    out = data
    for a, b in pats:
        if a in out:
            out = out.replace(a, b)
    if out != data:
        f.write_bytes(out)
        n += 1
print(f"  scrubbed {n} files")
PYSCRUB
echo "  VERSION → $APP_VER"

# ── 汇总 ──────────────────────────────────────────────────────────────────
echo ""
echo "════════════════════════════════════════════"
for d in runtime deps engine apps-template config-template; do
    printf "  %-16s %s\n" "$d" "$(du -sh "$RES/$d" | cut -f1)"
done
TOTAL=$(du -sh "$RES" 2>/dev/null | cut -f1)
echo "  resources/ 总计: $TOTAL"
echo "════════════════════════════════════════════"
