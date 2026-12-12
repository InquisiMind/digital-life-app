"""Terminal tool — execute shell commands locally.

"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import uuid
from typing import Any

from infrastructure.platform_compat import hidden_console_kwargs, kill_child, shell_command

logger = logging.getLogger(__name__)

MAX_OUTPUT_CHARS = 50_000
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]|\x1b\][^\x07]*\x07")   # CSI 序列 + OSC…BEL（终端集成/标题类）
# 用哪个 shell、输出怎么解码、退出码怎么回传——见 shell_command（平台差异
# 只住兼容层：POSIX=zsh -l 登录态；Windows=PowerShell+UTF-8 声明+退出码带回）


def _strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


# ── Background process tracking ──

_bg_processes: dict[str, subprocess.Popen] = {}
_bg_lock = __import__("threading").Lock()


def _start_cleanup() -> None:
    """Remove finished background processes."""
    with _bg_lock:
        finished = [sid for sid, p in _bg_processes.items() if p.poll() is not None]
        for sid in finished:
            _bg_processes.pop(sid, None)


def terminal_tool(
    command: str,
    background: bool = False,
    timeout: int | None = None,
    workdir: str | None = None,
) -> str:
    """Execute a shell command locally.

    Args:
        command: The shell command to run.
        background: If True, start in background and return session_id.
        timeout: Seconds to wait (default 180, max 600 for foreground).
        workdir: Working directory for this command.
    """
    try:
        if not isinstance(command, str):
            return json.dumps({
                "output": "",
                "exit_code": -1,
                "error": f"Invalid command: expected string, got {type(command).__name__}",
            }, ensure_ascii=False)

        effective_timeout = timeout or 180
        cwd = workdir or os.getcwd()

        if background:
            _start_cleanup()
            session_id = uuid.uuid4().hex[:12]
            # 后台进程的输出不回收（只报状态），保持二进制管道；Windows 上要的是
            # 「不弹黑窗」这一项（hidden_console_kwargs），解码参数用不上
            proc = subprocess.Popen(
                shell_command(command)[0],
                cwd=cwd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                **hidden_console_kwargs(),
            )
            with _bg_lock:
                _bg_processes[session_id] = proc
            return json.dumps({
                "output": "Background process started",
                "session_id": session_id,
                "pid": proc.pid,
                "exit_code": 0,
            }, ensure_ascii=False)

        # Foreground: reject excessive timeout
        if effective_timeout > 600:
            return json.dumps({
                "error": f"Foreground timeout {effective_timeout}s exceeds 600s max. Use background=true.",
            }, ensure_ascii=False)

        argv, decode_kwargs = shell_command(command)
        # 不用 subprocess.run(timeout=…)：它超时后只杀直接子进程、再无上限地读管道——
        # Windows 上命令经 PowerShell 包装，真占着管道的是孙进程（ping/git/服务器…），
        # 子进程杀了、孙进程还在，这里就永久挂住。改成：超时 → kill_child 连树收掉 → 只等
        # 直接子进程落定（POSIX 的收尾行为与此前一致：杀直接子进程、不等管道关）
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            **decode_kwargs,
        )
        try:
            stdout, _ = proc.communicate(timeout=effective_timeout)
        except subprocess.TimeoutExpired:
            kill_child(proc)
            _reap(proc)
            return json.dumps({
                "output": "",
                "exit_code": 124,
                "error": f"Command timed out after {effective_timeout}s",
            }, ensure_ascii=False)

        output = stdout or ""
        exit_code = proc.returncode

        # Truncate
        if len(output) > MAX_OUTPUT_CHARS:
            head = output[: int(MAX_OUTPUT_CHARS * 0.4)]
            tail = output[-int(MAX_OUTPUT_CHARS * 0.6):]
            omitted = len(output) - len(head) - len(tail)
            output = (
                head
                + f"\n\n... [OUTPUT TRUNCATED — {omitted} chars omitted "
                f"out of {len(output)} total] ...\n\n"
                + tail
            )

        output = _strip_ansi(output)

        result_dict = {
            "output": output.strip(),
            "exit_code": exit_code,
        }
        if exit_code != 0:
            result_dict["error"] = f"Command exited with code {exit_code}"

        return json.dumps(result_dict, ensure_ascii=False)

    except subprocess.TimeoutExpired:
        return json.dumps({
            "output": "",
            "exit_code": 124,
            "error": f"Command timed out after {effective_timeout}s",
        }, ensure_ascii=False)
    except Exception as e:
        logger.error("terminal_tool exception: %s", e, exc_info=True)
        return json.dumps({
            "output": "",
            "exit_code": -1,
            "error": f"Failed to execute command: {e}",
        }, ensure_ascii=False)


def _reap(proc: subprocess.Popen) -> None:
    """收直接子进程的退出状态（已 kill 之后调用）。带上限：万一没杀掉也不能挂住。"""
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        logger.warning("terminal_tool: killed process pid=%s did not exit within 10s", proc.pid)


def _bg_process_status(session_id: str) -> dict | None:
    """Poll status of a background process."""
    with _bg_lock:
        proc = _bg_processes.get(session_id)
    if proc is None:
        return None
    rc = proc.poll()
    if rc is not None:
        with _bg_lock:
            _bg_processes.pop(session_id, None)
        return {"status": "completed", "exit_code": rc, "session_id": session_id}
    return {"status": "running", "pid": proc.pid, "session_id": session_id}


def process_tool(
    action: str = "poll",
    session_id: str = "",
) -> str:
    """Manage background processes: poll, kill, or wait."""
    if action == "poll":
        if not session_id:
            with _bg_lock:
                running = [
                    {"session_id": sid, "pid": p.pid, "status": "running"}
                    for sid, p in _bg_processes.items()
                    if p.poll() is None
                ]
            return json.dumps({"processes": running, "count": len(running)}, ensure_ascii=False)
        status = _bg_process_status(session_id)
        if status is None:
            return json.dumps({"error": f"No process with session_id {session_id}"}, ensure_ascii=False)
        return json.dumps(status, ensure_ascii=False)

    elif action == "kill":
        if not session_id:
            return json.dumps({"error": "session_id is required for kill"}, ensure_ascii=False)
        with _bg_lock:
            proc = _bg_processes.pop(session_id, None)
        if proc is None:
            return json.dumps({"error": f"No process with session_id {session_id}"}, ensure_ascii=False)
        try:
            kill_child(proc)
            return json.dumps({"status": "killed", "session_id": session_id}, ensure_ascii=False)
        except Exception as e:
            return json.dumps({"error": str(e)}, ensure_ascii=False)

    elif action == "wait":
        if not session_id:
            return json.dumps({"error": "session_id is required for wait"}, ensure_ascii=False)
        with _bg_lock:
            proc = _bg_processes.get(session_id)
        if proc is None:
            return json.dumps({"error": f"No process with session_id {session_id}"}, ensure_ascii=False)
        try:
            rc = proc.wait(timeout=300)
            with _bg_lock:
                _bg_processes.pop(session_id, None)
            return json.dumps({"status": "completed", "exit_code": rc, "session_id": session_id}, ensure_ascii=False)
        except subprocess.TimeoutExpired:
            return json.dumps({"status": "still_running", "session_id": session_id}, ensure_ascii=False)

    else:
        return json.dumps({"error": f"Unknown action: {action}. Use poll, kill, or wait."}, ensure_ascii=False)


# ── Task context helper ──

def _get_task_workspace_for_tool() -> tuple[str | None, str | None]:
    """获取当前 active todo 的 workspace（如果有）。

    没有 active todo 时 fallback 到 **实例的 workspace 目录**
    ``apps/<instance_id>/workspace/``，而不是项目根。

    理由：terminal 是模型的"双手"，不应该被强制绑到 todo 才能用
    （2026-06-14 wake 841 bug 反馈）；但默认 cwd 也不能是项目根——否则
    模型 ad-hoc 写盘会落到根顶层（如 7/5 贝塔把文章写到根 articles/ 越界）。
    实例 workspace 是天然的 sandbox：本实例的产出物应在这里，跨实例不冲突。

    若 instance_id 解析失败（如外部直调未设 ContextVar），再降级回项目根，
    不阻断工具调用。
    """
    # 1. 优先：active todo 的 workspace
    try:
        from domain.todos._infra import get_active_task_workspace
        task_id, ws = get_active_task_workspace()
        if task_id and ws:
            return task_id, str(ws)
    except Exception:
        pass
    # 2. 默认：引擎统一解析（设计书 v0.2 §8.2）：注册实例 → app.yaml
    # workspace_root / 全局模板；未注册 → unregistered_fallback 三档（默认
    # warn_repo_root，行为与 9/17 影子目录补丁 d88811d 一致）。
    # reject 档必须穿透：绝不允许被"最后降级"兜底吞掉静默落到项目根，
    # 否则防护形同虚设（9/17 回归测试实测咬过一次）。
    from infrastructure.config import get_workspace_dir
    from infrastructure.config import WorkspaceRefusedError
    try:
        ws = get_workspace_dir()
    except WorkspaceRefusedError as e:
        # 抛错让工具层把明确原因返回给模型，agent 可自查 env/注册态。
        raise RuntimeError(
            f"reject 模式：实例未注册，拒绝解析工作区（{e}）。"
            "请检查 DIGITAL_LIFE_INSTANCE_ID / L4_AGENT_ID / app.yaml。"
        ) from e
    except Exception:
        pass
    else:
        return None, str(ws)
    # 3. 最后降级：项目根（ContextVar 未设或异常时）
    from pathlib import Path
    repo_root = Path(__file__).resolve().parents[2]
    return None, str(repo_root)


# ── Handler wrappers for registry ──

def _handle_terminal(args: dict, **kw: Any) -> str:
    # 不再强制 todo 上下文。没 active todo 时 fallback 到 repo 根目录。
    _task_id, task_ws = _get_task_workspace_for_tool()

    workdir = args.get("workdir")
    if not workdir:
        workdir = str(task_ws)

    result = terminal_tool(
        command=args.get("command", ""),
        background=args.get("background", False),
        timeout=args.get("timeout"),
        workdir=workdir,
    )
    return result


def _handle_process(args: dict, **kw: Any) -> str:
    return process_tool(
        action=args.get("action", "poll"),
        session_id=args.get("session_id", ""),
    )


# ── Registry ──

from interfaces.tools.registry import registry

registry.register(
    name="terminal",
    toolset="actions",
    schema={
        "name": "terminal",
        "description": (
            "Execute shell commands on the local machine. "
            "Do NOT use cat/head/tail to read files — use file tools instead. "
            "Do NOT use grep/rg/find to search — use search tools instead. "
            "Do NOT use sed/awk to edit files — use patch instead. "
            "Foreground (default): Returns INSTANTLY when done. Set timeout=300 for long builds. "
            "Background: Set background=true to get a session_id, use process(action='poll') to check progress."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "The shell command to execute.",
                },
                "background": {
                    "type": "boolean",
                    "description": "Run in background. Returns session_id for process() polling.",
                    "default": False,
                },
                "timeout": {
                    "type": "integer",
                    "description": "Max seconds to wait (default 180, max 600 foreground).",
                    "minimum": 1,
                },
                "workdir": {
                    "type": "string",
                    "description": "Working directory (absolute path).",
                },
            },
            "required": ["command"],
        },
    },
    handler=_handle_terminal,
    emoji="💻",
    max_result_size_chars=100_000,
)

registry.register(
    name="process",
    toolset="actions",
    schema={
        "name": "process",
        "description": (
            "Manage background processes started by terminal. "
            "action='poll': list all or check one by session_id. "
            "action='kill': kill a process. "
            "action='wait': block until process completes (max 5 min)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "description": "poll, kill, or wait",
                    "enum": ["poll", "kill", "wait"],
                },
                "session_id": {
                    "type": "string",
                    "description": "The session_id returned by terminal with background=true.",
                },
            },
            "required": ["action"],
        },
    },
    handler=_handle_process,
    emoji="🔧",
)
