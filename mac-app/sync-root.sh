#!/bin/bash
# 单机版开发热更新：仓库引擎代码 → ROOT 同步 + 重启引擎 + 健康探针。
# 用法: ./sync-root.sh            # 同步并重启
#       ./sync-root.sh --no-restart  # 只同步不重启（下次引擎启动生效）
# 原理: 单机版引擎从 ROOT 读代码（非 bundle），覆盖即生效；dmg 重装只是
# 正式分发路径。杀 master 进程后壳的崩溃自动重启会拉起新引擎加载新代码。
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
ROOT="$HOME/Library/Application Support/DigitalLife/root"

echo "── ① 同步引擎代码（排除用户数据与壳 ensure_root 拷入的运行时）"
# 2026-11-05 事故修复：--delete 此前没有排除 runtime/deps/VERSION/*.db/logs
# ——壳 ensure_root 从 bundle 拷进 ROOT 的运行时和升级锚点被反复删除，
# 引擎一重启就 import 崩溃→壳反复拉起→页面反复白屏（"一直在刷新"的真根因）
# 2026-12-04：排除项一律锚定在根目录（/apps 而不是 apps）。不带斜杠的 apps 会连
# modules/<模块>/src/…/apps 这种子目录一起漏掉——deskop 在壳里因此缺了微信适配那一包。
# 2026-12-17 事故修复：/workspaces（实例工作区：小满的脚本/交付物/文档）和 /backup 此前
# 没排除——--delete 把仓库里没有的它们整棵删掉，只剩 .pyc/.db/logs（被排除的类型）。
# 小满日记里 12-07、12-09 两次"源码被清掉"也是它。动 --delete 的排除清单前先想：
# ROOT 顶层还有哪些目录是"运行时数据"而不是"仓库代码镜像"。
# 2026-12-18：① 和 ①b 改用同一份排除清单。此前 ①b 自己抄了一份、漏了 /mac-app、.venv、
# /runtime 等——照原样跑会把仓库里 10G 的 mac-app 和 1.2G 的 .venv 塞进 App 包并破坏
# 签名封印（包内 8.8G target 的来历）。两处要推的是同一棵代码树，清单只能有一份；
# .venv/.ruff_cache/.pytest_cache 是开发机本地产物，ROOT 里也不该有（此前漏排除）；
# node_modules（员工控制台前端依赖）、.zcode/plans（会话计划稿）同理，都不是引擎代码。
EXCLUDES=(
  --exclude '.git' --exclude '__pycache__' --exclude '*.pyc'
  --exclude '.venv' --exclude '.ruff_cache' --exclude '.pytest_cache' --exclude '.DS_Store'
  --exclude 'node_modules' --exclude '/.zcode/plans'
  --exclude '/apps' --exclude '/config' --exclude '/var'
  --exclude '/projects' --exclude '/models' --exclude '/data'
  --exclude '/specs' --exclude '/docs' --exclude '/tests'
  --exclude '/runtime' --exclude '/deps'
  --exclude '/mac-app' --exclude '/experiments'
  --exclude 'VERSION' --exclude '.installed_version' --exclude 'logs'
  --exclude '*.db' --exclude '*.db-journal' --exclude '*.db-shm' --exclude '*.db-wal'
  --exclude '/pypinyin' --exclude '/sherpa_onnx'
  --exclude '/sherpa_onnx-2.0.3.dist-info' --exclude '/sherpa_onnx_core-2.0.3.dist-info'
  --exclude '/workspaces' --exclude '/backup' --exclude '/_quarantine_*'
)
rsync -a --delete "${EXCLUDES[@]}" "$REPO/" "$ROOT/"
echo "  ✓ synced → $ROOT"

# ── ①b 同步 bundle/engine（2026-11-05 关键坑：壳重启 ensure_root 会用
# bundle/engine 覆盖 ROOT——只同步 ROOT 的话，壳一重启代码就回滚到打包版）──
BUNDLE_RES="/Applications/Digital Life.app/Contents/Resources"
[[ -d "$BUNDLE_RES/deps" ]] || BUNDLE_RES="$REPO/mac-app/target/release/bundle/macos/Digital Life.app/Contents/Resources"
if [[ -d "$BUNDLE_RES/engine" ]]; then
  rsync -a --delete "${EXCLUDES[@]}" "$REPO/" "$BUNDLE_RES/engine/"
  echo "  ✓ synced → $BUNDLE_RES/engine（防壳回滚）"
fi

# ── ②b 拉起引擎（2026-11-05：壳不在场时也可用——PYTHONPATH=bundle deps:ROOT）──
# 2026-11-05 时序修正：此段原在 ② 杀进程之前——先拉起再杀掉（拉起白费），
# 且拉起后探针 healthy 会让后续 ③ 探针误判。现在整体挪到 ② 杀完之后由 ③ 兜底。
if ! curl -sf -m 2 http://127.0.0.1:8765/health >/dev/null 2>&1; then
  : # 引擎不健康时不在杀前拉起，交给 ③ 杀完统一探+拉
fi

[ "${1:-}" = "--no-restart" ] && { echo "── 完成（未重启）"; exit 0; }

# ── 语音会话保护（2026-11-05）：zhp 正在语音对话时杀引擎=打断他的通话。
# 探测活跃语音会话（ws 连接存在即跳过重启，代码下次重启自然生效）。
if curl -s -m 3 "http://127.0.0.1:8765/internal/voice/session_control?action=get_latest_input&instance=x" 2>/dev/null | grep -q '"asr_active":true'; then
  echo "  ⚠ 检测到语音会话进行中——跳过重启，代码已同步将在下次重启生效"
  exit 0
fi

echo "── ② 重启引擎（杀 master+worker，壳崩溃自动重启会拉起新进程）"
# master 命令行是短形式 "-s -P gateway/main.py"（不带 ROOT 路径），
# 必须两条模式都杀；且不能裸匹配 gateway/main.py（会误伤 dev 项目 8642 引擎）
pkill -f 'runtime/python/bin/python3 -s -P gateway/main.py' 2>/dev/null || true
pkill -f 'DigitalLife/root/gateway/main.py' 2>/dev/null || true
# 双保险：若壳不在（手动裸跑过引擎），直接拉起壳
if ! pgrep -f '/Applications/Digital Life.app/Contents/MacOS/digital-life' >/dev/null; then
  echo "  · 壳不在运行，直接启动"
  open -a "Digital Life"
fi

echo "── ③ 健康探针（最多等 25s，失败自动拉起）"
ok=""
for i in $(seq 1 25); do
  if curl -s -m 2 http://127.0.0.1:8765/health | grep -q '"ok"'; then ok=1; break; fi
  sleep 1
done
# 2026-11-05 时序修复：② 杀掉引擎后壳可能不自动重启（看门狗窗口），
# ③ 只报错不补拉会留下引擎 down——探针失败时走 ②b 同款手动拉起兜底
if [ -z "$ok" ]; then
  echo "  · 壳未自动拉起，手动补拉 ROOT 引擎"
  BUNDLE_RES="/Applications/Digital Life.app/Contents/Resources"
  [[ -d "$BUNDLE_RES/deps" ]] || BUNDLE_RES="$REPO/mac-app/target/release/bundle/macos/Digital Life.app/Contents/Resources"
  [[ -x "$ROOT/runtime/python/bin/python3" ]] || rsync -a "$BUNDLE_RES/runtime" "$ROOT/"
  (cd "$ROOT" && DIGITAL_LIFE_ROOT="$ROOT" API_SERVER_PORT=8765 API_BIND_ADDR=127.0.0.1 \
    PYTHONPATH="$BUNDLE_RES/deps:$ROOT" nohup "$ROOT/runtime/python/bin/python3" -s -P gateway/main.py \
    >> "$ROOT/var/logs/digital-life.log" 2>&1 &)
  for i in $(seq 1 25); do curl -s -m 2 http://127.0.0.1:8765/health | grep -q '"ok"' && { ok=1; break; }; sleep 1; done
fi
if [ -z "$ok" ]; then
  # 2026-11-05：sync 频繁杀引擎会耗尽壳看门狗的重启预算（防崩溃循环上限），
  # 补拉也失败 = 壳已罢工——重启壳兜底（壳全新启动必 spawn 引擎）
  echo "  · 补拉失败，重启壳兜底"
  pkill -f '/Applications/Digital Life.app/Contents/MacOS/digital-life' 2>/dev/null || true
  sleep 2; open -a "Digital Life"
  ok=""
  for i in $(seq 1 40); do curl -s -m 2 http://127.0.0.1:8765/health | grep -q '"ok"' && { ok=1; break; }; sleep 1; done
fi
[ -n "$ok" ] && echo "  ✓ engine healthy (port 8765)" || { echo "  ✗ engine 未就绪"; exit 1; }

echo "── ④ 实例 worker 就绪探针"
sleep 3
tail -3 "$ROOT/var/logs/digital-life.log" | grep -E 'life affair ensured|warmup|gateway starting' || true
echo "── 完成"
