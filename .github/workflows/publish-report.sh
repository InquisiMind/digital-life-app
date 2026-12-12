#!/bin/bash
# CI 结果回写：把本 job 的报告推到 ci-report 分支（本地 fetch 即读）。
# 用法：publish-report.sh <报告名> <日志文件>
# 输出格式：reports/<报告名>.md = 头部元信息 + job/step 结论 + 日志尾部
# （REPORT_TAIL_LINES 行，默认 150）。
# windows runner 的 checkout 是浅克隆 main——用独立临时 clone 操作报告分支，
# 与工作树零纠缠。
#
# 并发：几个 job 会往同一条分支上各写各的报告。不能「克隆 → 改 → 强推」——后推的
# 会把先推的整份盖掉（它的克隆里没有别人刚写的那份）。做法：克隆时记下分支当时
# 的提交，推送时拿它当租约（--force-with-lease）：期间没人动过才推得上；被拒说明
# 别的 job 刚写过——重取最新的分支、把自己的报告再放上去、再推。每个报告是独立
# 文件，重放不会互相覆盖。
set -euo pipefail
NAME="${1:?report name}"
LOG="${2:?log file}"
TAIL_LINES="${REPORT_TAIL_LINES:-150}"

REPO="https://x-access-token:${GH_TOKEN}@github.com/${GITHUB_REPOSITORY}.git"
WORK="$(mktemp -d)"
BODY="$(mktemp)"
trap 'rm -rf "$WORK" "$BODY"' EXIT

# 报告正文先在临时 clone 之外生成好：重试几轮都是往最新的分支上放同一份
STEPS_SUMMARY="(jobs API 查询失败)"
if [ -n "${GH_TOKEN:-}" ] && [ -n "${GITHUB_API_URL:-}" ]; then
    STEPS_SUMMARY="$(curl -s -H "Authorization: Bearer $GH_TOKEN" \
        "$GITHUB_API_URL/repos/$GITHUB_REPOSITORY/actions/runs/$GITHUB_RUN_ID/jobs?per_page=10" \
        | node -e "
let buf='';process.stdin.on('data',c=>buf+=c).on('end',()=>{
  try{
    const d=JSON.parse(buf);
    for(const j of d.jobs||[]){
      console.log('job:', j.name, '->', j.conclusion||j.status);
      for(const st of j.steps||[]) console.log('  step:', st.name, '->', st.conclusion||st.status);
    }
  }catch(e){console.log('(parse fail:', e.message, ')')}
})" 2>/dev/null || echo "$STEPS_SUMMARY")"
fi
{
    echo "# $NAME @ ${GITHUB_SHA::7} ($GITHUB_JOB)"
    echo "- run: $GITHUB_SERVER_URL/$GITHUB_REPOSITORY/actions/runs/$GITHUB_RUN_ID"
    echo ""
    echo "## job/step 结论"
    echo '```'
    echo "$STEPS_SUMMARY"
    echo '```'
    echo "## 日志尾部（${LOG}，最后 ${TAIL_LINES} 行）"   # 变量带花括号：老 bash 会把紧跟的中文并进变量名
    echo '```'
    tail -n "$TAIL_LINES" "$LOG" 2>/dev/null || echo "(log missing)"
    echo '```'
} > "$BODY"

# 重试 12 次、退避带随机抖动：抢的人多时每轮只成一个，齐步重试会一直撞在同一个节拍上
GIT="git -c user.email=ci@digital-life.local -c user.name=ci-bot"
for attempt in $(seq 1 "${REPORT_PUBLISH_ATTEMPTS:-12}"); do
    rm -rf "$WORK"
    mkdir -p "$WORK"
    if git ls-remote --heads "$REPO" ci-report 2>/dev/null | grep -q ci-report; then
        git clone --quiet --depth 1 --branch ci-report "$REPO" "$WORK"
        BASE="$(git -C "$WORK" rev-parse HEAD)"
    else
        BASE=""    # 分支还不存在：这一推就是建分支
        git clone --quiet --depth 1 "$REPO" "$WORK"
        git -C "$WORK" checkout --quiet --orphan ci-report
        git -C "$WORK" rm -rf -q --ignore-unmatch . >/dev/null 2>&1 || true
    fi
    mkdir -p "$WORK/reports"
    cp "$BODY" "$WORK/reports/$NAME.md"
    $GIT -C "$WORK" add -A
    $GIT -C "$WORK" commit --quiet -m "ci report: $NAME ($GITHUB_SHA)"
    if [ -n "$BASE" ]; then
        # 租约 = 克隆时那个提交：期间别的 job 推过就被拒
        PUSH=(--force-with-lease="refs/heads/ci-report:$BASE")
    else
        PUSH=()    # 建分支用普通推送：别人抢先建了会被拒（非快进），正好进下一轮重试
    fi
    if git -C "$WORK" push --quiet ${PUSH[@]+"${PUSH[@]}"} origin ci-report; then
        echo "report published: reports/$NAME.md on ci-report (attempt $attempt)"
        exit 0
    fi
    echo "publish attempt $attempt rejected (another job wrote first) — retrying on the latest branch" >&2
    sleep "$(( (RANDOM % 4) + attempt ))"
done
echo "report publish failed after ${REPORT_PUBLISH_ATTEMPTS:-12} attempts: reports/$NAME.md" >&2
exit 1
