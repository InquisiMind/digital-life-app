#!/usr/bin/env bash
# 用仓库 .venv 启动小镇沙盒模块（-m town 需以模块目录为工作目录）
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"
exec "$DIR/../../.venv/bin/python" -m town "$@"
