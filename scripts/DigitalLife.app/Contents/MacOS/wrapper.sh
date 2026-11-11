#!/bin/bash
# DigitalLife.app launcher —— 在 bundle 上下文里跑 python 脚本（stub → 本脚本）
# REPO 从本脚本位置反推（MacOS→Contents→app→scripts→仓库根），env 可覆盖
REPO="${DIGITAL_LIFE_REPO:-$(cd "$(dirname "$0")/../../../.." && pwd)}"
export PYTHONPATH="$REPO:$PYTHONPATH"
PYTHON="$REPO/.venv/bin/python3"
LOG="$REPO/var/log/digitallife_last.log"
mkdir -p "$(dirname "$LOG")"
exec > >(tee -a "$LOG") 2>&1
echo "=== $(date '+%F %T') DigitalLife.app wrapper 启动, argv=$* ==="
SCRIPT="${1:-request_mic_permission}"
shift 2>/dev/null || true
case "$SCRIPT" in
    --request-permissions|-r)
        exec "$PYTHON" "$REPO/scripts/request_mic_permission.py" "$@"
        ;;
    gateway)
        cd "$REPO"
        exec "$PYTHON" "$REPO/gateway/main.py" "$@"
        ;;
    *)
        exec "$PYTHON" "$REPO/scripts/${SCRIPT}.py" "$@"
        ;;
esac
