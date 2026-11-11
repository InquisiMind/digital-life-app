#!/bin/bash
# UI 测试工具链 bootstrap：Playwright + Chromium 装到仓库外的独立 venv。
#
# 为什么不放仓库 .venv：package-local.sh 打包排除列表只认 '.venv'，引擎安装包
# 不能被测试依赖撑大 150MB+；放 ~/.cache 也保证 git 永远看不到它。
# 用法：tests-ui/bootstrap.sh   （幂等，可重复跑）
set -euo pipefail
cd "$(dirname "$0")"

VENV="${DL_UI_VENV:-$HOME/.cache/dl-ui/venv}"

if [[ ! -x "$VENV/bin/python3" ]]; then
  echo "── 创建独立 venv → $VENV"
  python3 -m venv "$VENV"
fi
echo "── 安装 playwright + pyyaml"
"$VENV/bin/python3" -m pip install -q --upgrade pip
"$VENV/bin/python3" -m pip install -q playwright pyyaml
echo "── 下载 Chromium（~150MB，一次性）"
"$VENV/bin/python3" -m playwright install chromium
echo "✅ UI 测试工具链就绪：$VENV/bin/python3"
