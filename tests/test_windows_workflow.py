"""云端 Windows 流程（.github/workflows/windows.yml）的守卫（2026-12-12）。

流程文件在本机跑不起来，能守的是几条「改坏了要多花一轮云端运行才发现」的结构：

- 打包工具（npm 上的 tauri 命令行）锁的是确切版本，而且和工程里的框架（Cargo.lock
  的 tauri）是同一个大.小版本。此前写的是 @latest：npm 上的「最新」已经比框架新了
  一个小版本，新大版本的预览版也在排队——哪天它变成「最新」，云端会在打安装包那
  一步红。
- 两处「红一步不挡后面」：引擎测试红了，开发态引擎的冒烟照跑；壳单测红了，出包和
  体检照跑。这两处是第一次在 Windows 上真跑、最可能红的地方，红了要一次看全。
- 该红的时候仍然红：这两处没有把失败吞掉（引擎测试那一步不许「失败也继续」；
  壳单测的结论必须由 job 的最后一步接回去；装包体检那一步不许「失败也继续」）。
- 产物名说实话：壳单测没过、或装包体检没过的安装包，产物名写明不可用和原因——
  所以安装包要在体检之后才传。
- 每段 run 脚本都是合法的 bash。
"""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "windows.yml"


def _jobs() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]


def _by_id(steps: list, step_id: str) -> dict:
    for step in steps:
        if step.get("id") == step_id:
            return step
    raise AssertionError(f"流程里没有 id={step_id} 的步骤")


def _named(steps: list, fragment: str) -> dict:
    for step in steps:
        if fragment in step.get("name", ""):
            return step
    raise AssertionError(f"流程里没有名字含「{fragment}」的步骤")


def _framework_version() -> str:
    """工程锁定的框架版本：Cargo.lock 里 tauri 那一项。"""
    lines = (REPO_ROOT / "mac-app" / "Cargo.lock").read_text(encoding="utf-8").splitlines()
    for i, line in enumerate(lines):
        if line.strip() == 'name = "tauri"':
            return lines[i + 1].split('"')[1]
    raise AssertionError("Cargo.lock 里找不到 tauri")


def test_installer_tool_is_pinned_to_the_framework_version():
    """打包工具不许跟 npm 的「最新」、不写版本范围，版本号要和框架同一个大.小版本。"""
    text = WORKFLOW.read_text(encoding="utf-8")
    pinned = re.findall(r"@tauri-apps/cli@([\w.\-]+)", text)
    assert pinned, "流程里找不到 @tauri-apps/cli@<版本>"
    assert "cli@latest" not in text, "打包工具不能跟随 npm 的「最新」——要锁版本"
    framework = _framework_version().split(".")
    for version in pinned:
        assert re.fullmatch(r"\d+\.\d+\.\d+", version), f"要写确切版本号，不写范围：{version}"
        assert version.split(".")[:2] == framework[:2], (
            f"打包工具 {version} 和框架 {'.'.join(framework)} 不是同一个大.小版本"
            "（框架升级时这里要跟着改）")


def test_shell_tests_do_not_hide_the_stages_after_them():
    """壳单测红了：后面的出包、体检照跑（不许挂依赖它成功的条件）；结论由 job 的
    最后一步接回去；没过的那份安装包，产物名写明不可用。"""
    steps = _jobs()["windows-build"]["steps"]
    tests = _by_id(steps, "shell_tests")
    assert tests.get("continue-on-error") is True, "壳单测失败会把后面全部挡掉"
    after = steps[steps.index(tests) + 1:]
    for fragment in ("Built binary carries no builder identity", "Build NSIS installer",
                     "Upload installer", "Install + smoke test"):
        # 「上传安装包」只许带「没被取消就传」这一个条件（体检失败了，那一份正要拿来看
        # 问题）；其余步骤不许挂任何条件
        allowed = ("!cancelled()",) if fragment == "Upload installer" else ()
        cond = str(_named(after, fragment).get("if", ""))
        assert cond == "" or (allowed and all(a in cond for a in allowed)), \
            f"「{fragment}」挂了条件，壳单测红了就不跑了"
    upload = _named(after, "Upload installer")
    assert "steps.shell_tests.outcome == 'failure'" in upload["with"]["name"], (
        "壳单测没过的安装包，产物名要和能用的那个区分开")
    verdict = after[-1]
    # 条件取成字符串再比：YAML 会把裸写的 true/false 读成布尔值
    verdict_if = str(verdict.get("if", ""))
    assert "always()" in verdict_if and "steps.shell_tests.outcome == 'failure'" in verdict_if, (
        "job 的最后一步没有接回壳单测的结论——壳单测红了 job 也会是绿的")


def test_installer_artifact_name_tells_when_the_smoke_test_did_not_pass():
    """装包体检没过的安装包，产物名同样写明不可用——而且要排在体检之后才传，不然
    名字里写不出体检的结论（2026-12-12 复查：此前排在体检前，体检没过的照样叫
    「可用」的名字）。体检失败不许被「失败也继续」吞掉：它自己就让 job 红。"""
    steps = _jobs()["windows-build"]["steps"]
    smoke = _by_id(steps, "smoke")
    assert not smoke.get("continue-on-error"), "装包体检失败必须让 job 红"
    upload = _named(steps, "Upload installer")
    assert steps.index(upload) > steps.index(smoke), "安装包要在体检之后才传"
    # 取成字符串再比：YAML 对 ${{ … }} 里的引号、竖线很敏感，裸读会变样
    cond = str(upload.get("if", ""))
    assert "!cancelled()" in cond and "success" not in cond, (
        "体检失败时安装包也要传上去（那一份正是要拿来看问题的）：条件只能是「没被取消就传」")
    name = str(upload["with"]["name"])
    assert "steps.smoke.outcome != 'success'" in name, (
        "体检的结论没有进产物名——按「没明确通过」算，没跑到的也不许叫可用的名字")
    assert "UNUSABLE-smoke-not-passed" in name and "'digital-life-windows-x64'" in name


def test_engine_smoke_runs_even_when_tests_fail():
    """引擎测试红了，开发态引擎的冒烟照跑；但测试失败本身不许被「失败也继续」吞掉。"""
    steps = _jobs()["engine-windows-test"]["steps"]
    assert not _named(steps, "Run engine test suite").get("continue-on-error"), (
        "引擎测试有失败必须让 job 红")
    _by_id(steps, "deps")                     # 冒烟的条件引用它：这个 id 得在
    condition = str(_named(steps, "Engine smoke").get("if", ""))
    assert "!cancelled()" in condition and "steps.deps.outcome == 'success'" in condition


def test_every_run_block_is_valid_bash():
    """每段 run 脚本过一遍 bash -n：流程里的脚本写错一个字符，要到云端才发现。"""
    bash = shutil.which("bash")
    if not bash:
        pytest.skip("这台机器没有 bash")
    for job_name, job in _jobs().items():
        for step in job["steps"]:
            if not step.get("run"):
                continue
            r = subprocess.run([bash, "-n"], input=step["run"].encode("utf-8"), capture_output=True)
            assert r.returncode == 0, (
                f"{job_name} / {step.get('name')} 的脚本语法不对:\n"
                + r.stderr.decode("utf-8", "replace"))
