#!/bin/bash
# CI 结果回写：把本 job 的报告 force-push 到 ci-report 分支（本地 fetch 即读）。
# 用法：publish-report.sh <报告名> <日志文件>
# 输出格式：reports/<报告名>.md = 头部元信息 + 日志尾部 150 行。
# windows runner 的 checkout 是浅克隆 main——用独立临时 clone 操作报告分支，
# 与工作树零纠缠。
set -euo pipefail
NAME="${1:?report name}"
LOG="${2:?log file}"

REPO="https://x-access-token:${GH_TOKEN}@github.com/${GITHUB_REPOSITORY}.git"
WORK="$(mktemp -d)"

# 报告分支存在则取它，不存在则从空根起步（--orphan 语义）
if git ls-remote --heads "$REPO" ci-report 2>/dev/null | grep -q ci-report; then
    git clone --depth 1 --branch ci-report "$REPO" "$WORK" 2>/dev/null
else
    git clone --depth 1 "$REPO" "$WORK" 2>/dev/null
    cd "$WORK"
    git checkout --orphan ci-report
    git rm -rf --quiet . 2>/dev/null || true
    cd - >/dev/null
fi

mkdir -p "$WORK/reports"
{
    echo "# $NAME @ ${GITHUB_SHA::7} ($GITHUB_JOB)"
    echo "- run: $GITHUB_SERVER_URL/$GITHUB_REPOSITORY/actions/runs/$GITHUB_RUN_ID"
    echo "- 结论见日志尾部（pytest 末行 passed/failed 汇总）"
    echo ""
    echo '```'
    tail -150 "$LOG" 2>/dev/null || echo "(log missing)"
    echo '```'
} > "$WORK/reports/$NAME.md"

cd "$WORK"
git config user.email "ci@digital-life.local"
git config user.name "ci-bot"
git add -A
git commit -m "ci report: $NAME ($GITHUB_SHA)" --quiet
git push --force origin ci-report 2>&1 | tail -2
cd - >/dev/null
rm -rf "$WORK"
echo "report published: reports/$NAME.md on ci-report"
