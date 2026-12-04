"""模块声明读取与校验——module.yaml（+ events.yaml）→ 一份可安装的声明。

specs/ecosystem-module-mechanism.md §0.3（module.yaml 唯一声明）与 §0.7（目录形态）的落点。
只做"读 + 校验 + 归一化"：不 import 模块代码（装前可见），不落盘（登记在 module_store，
拉起在 connector_supervisor，HTTP 面在 application/api/module_routes）。

作者侧目录形态::

    <name>/
    ├── module.yaml     唯一声明
    ├── events.yaml     可选：事件类型定义，与 config/event_types.yaml 同形（event_types: {<id>: {...}}）
    ├── skills/         可选：捆绑技能（<skill>/SKILL.md）
    └── …               连接器程序、MCP server、命令行

module.yaml 字段（§0.3）::

    name / version / author / description
    runtime: {kind: inprocess|external|none, run_mode: managed|manual, run: "<命令>", restart: {max_backoff}}
    events: [<id> …]                 授权书：本模块能提交的事件类型（必填，可空）
    auth: {emit: [...], rate_limit: N}
    config_schema: [{key, type, default, title}]     有则模块详情页自动渲染成配置表单
    tools: [{mcp: <服务名>, transport, command, args, env, open_via, …}]   可选：随模块装的 MCP server
    cli: <命令行路径>                 可选：模块自带的命令行，详情页展示用

相对路径（runtime.run 的首个词、tools[].command、cli）一律相对模块目录，读进来就解析成绝对路径——
监督器的工作目录是模块目录（§0.3 "cwd=模块目录"），数据目录另算。
"""

from __future__ import annotations

import os
import re
import shlex
from pathlib import Path
from typing import Any

import yaml

RUNTIME_KINDS = ("inprocess", "external", "none")
RUN_MODES = ("managed", "manual")
# 第三方模块只允许这两种运行体：inprocess 是 first-party 专属（§5 信任边界）
INSTALLABLE_KINDS = ("external", "none")

# 与系统 MCP 服务名同一条规则（application/api/system_routes::_MCP_NAME_RE）
MCP_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
MODULE_ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,63}$")
_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(ms|s|m|h)?\s*$", re.I)
UNIT_SECONDS = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}

# tools[] 里除 transport/url/headers/command/args/env 之外允许随模块写入 MCP 服务配置的键
ADVANCED_MCP_KEYS = ("open_via", "exclude_tools", "description_notes", "instance_hidden", "service_only")


class ManifestError(ValueError):
    """声明读不出来或校验不过。errors 是给人看的原因列表。"""

    def __init__(self, message: str, *, errors: list[str] | None = None) -> None:
        super().__init__(message)
        self.errors: list[str] = list(errors or [message])


def slugify(name: str) -> str:
    """模块显示名 → 模块 ID（= 事件命名空间）。规则见 module_store._ID_RE。"""
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "").strip().lower()).strip("-")
    if not MODULE_ID_RE.fullmatch(slug):
        raise ValueError(f"cannot derive module id from name: {name!r}")
    return slug


def duration_seconds(value: Any) -> float | None:
    """时长的写法：数字是秒；字符串可以带单位 ms / s / m / h（60、60s、2m 都行）。认不出返回 None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    match = _DURATION_RE.match(str(value))
    if not match:
        return None
    return float(match.group(1)) * UNIT_SECONDS[(match.group(2) or "s").lower()]


def _resolve_command(command: str, module_dir: Path) -> str:
    """shell 命令串的首个词若是模块目录下的相对路径，换成绝对路径；其余情况原样（交给 PATH）。"""
    command = str(command or "").strip()
    if not command:
        return ""
    try:
        parts = shlex.split(command)
    except ValueError:
        parts = command.split()
    if not parts:
        return ""
    head = parts[0]
    if not os.path.isabs(head) and (module_dir / head).exists():
        parts[0] = str((module_dir / head).resolve())
        return shlex.join(parts)
    return command


def _resolve_program(command: str, module_dir: Path) -> tuple[str, list[str]]:
    """直接执行的程序（MCP stdio 服务的 command）：给裸路径，不加引号。

    和 `_resolve_command` 分开：那是交给 shell 的命令行，路径里有中文或空格时 shlex 会带上
    引号；MCP 的 command 不经 shell，引号会成为路径的一部分，找不到文件。
    首个词是模块目录下的相对路径时换成绝对路径。返回（程序, 跟在后面的参数）。
    """
    command = str(command or "").strip()
    if not command:
        return "", []
    try:
        parts = shlex.split(command)
    except ValueError:
        parts = command.split()
    if not parts:
        return "", []
    head = parts[0]
    if not os.path.isabs(head) and (module_dir / head).exists():
        parts[0] = str((module_dir / head).resolve())
    return parts[0], parts[1:]


def _resolve_path(path: str, module_dir: Path) -> str:
    path = str(path or "").strip()
    if not path:
        return ""
    candidate = Path(path).expanduser()
    return str(candidate if candidate.is_absolute() else (module_dir / candidate))


def _load_events_yaml(module_dir: Path, warnings: list[str]) -> dict[str, dict[str, Any]]:
    path = module_dir / "events.yaml"
    if not path.is_file():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ManifestError(f"events.yaml 不是合法 YAML：{exc}") from exc
    if not isinstance(data, dict):
        raise ManifestError("events.yaml 应是一个映射（event_types: {…}）")
    types = data.get("event_types")
    if not isinstance(types, dict) or not types:
        warnings.append("events.yaml 里没有 event_types，已忽略")
        return {}
    return {str(k): dict(v) for k, v in types.items() if isinstance(v, dict)}


def _events(raw: dict[str, Any], module_dir: Path, warnings: list[str]) -> list[dict[str, Any]]:
    """授权书 = module.yaml 的 events（或 auth.emit）；events.yaml 给每个类型补定义。

    events 条目可以是字符串 id，或带定义的映射（同 POST /api/modules 的 events 形态）。
    只声明 events.yaml 而不写 events 时，以 events.yaml 的全部类型为授权书。
    """
    declared = raw.get("events")
    if declared is None and isinstance(raw.get("auth"), dict) and isinstance(raw["auth"].get("emit"), list):
        declared = raw["auth"]["emit"]
    if declared is not None and not isinstance(declared, list):
        raise ManifestError("events 应是一个列表")

    inline: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    if declared is not None:
        for entry in declared:
            if isinstance(entry, str):
                type_id, cfg = entry.strip(), {}
            elif isinstance(entry, dict):
                type_id = str(entry.get("id") or "").strip()
                cfg = {k: v for k, v in entry.items() if k != "id"}
            else:
                warnings.append(f"忽略无法识别的 events 条目：{entry!r}")
                continue
            if not type_id:
                warnings.append("忽略缺少 id 的 events 条目")
                continue
            if type_id not in inline:
                order.append(type_id)
            inline[type_id] = {**inline.get(type_id, {}), **cfg}

    from_file = _load_events_yaml(module_dir, warnings)
    if declared is None:
        order = list(from_file)
        inline = {k: dict(v) for k, v in from_file.items()}
    else:
        for type_id in from_file:
            if type_id not in inline:
                warnings.append(f"events.yaml 里的 {type_id} 不在授权书里，未登记")

    out: list[dict[str, Any]] = []
    for type_id in order:
        cfg = {**from_file.get(type_id, {}), **inline[type_id]}
        cfg.setdefault("trigger_type", "condition")
        cfg.setdefault("display_name", type_id.rsplit(".", 1)[-1])
        out.append({"id": type_id, **cfg})
    return out


def _runtime(raw: dict[str, Any], module_dir: Path) -> tuple[dict[str, Any], list[str]]:
    """runtime 段。兼容两种写法：字符串（§0.3 首例 `runtime: external`）和映射（§0.5）。"""
    errors: list[str] = []
    value = raw.get("runtime")
    if isinstance(value, str):
        runtime: dict[str, Any] = {"kind": value.strip()}
    elif isinstance(value, dict):
        runtime = dict(value)
    elif value is None:
        runtime = {}
    else:
        return {}, [f"runtime 应是字符串或映射，现在是 {type(value).__name__}"]

    kind = str(runtime.get("kind") or "").strip()
    if not kind and (runtime.get("run") or runtime.get("run_mode")):
        kind = "external"
    if kind:
        runtime["kind"] = kind
    run_mode = str(runtime.get("run_mode") or "").strip()
    run = str(runtime.get("run") or "").strip()
    if run:
        if not run_mode:
            run_mode = "manual"  # 没写就按自管：引擎不会替作者决定去拉起一个进程
        runtime["run"] = _resolve_command(run, module_dir)
    if run_mode:
        runtime["run_mode"] = run_mode

    if kind and kind not in RUNTIME_KINDS:
        errors.append(f"runtime.kind 只能是 {'/'.join(RUNTIME_KINDS)}，现在是 {kind}")
    if kind and kind not in INSTALLABLE_KINDS:
        errors.append("第三方模块的 runtime.kind 只能是 external 或 none（inprocess 仅 first-party）")
    if run_mode and run_mode not in RUN_MODES:
        errors.append(f"runtime.run_mode 只能是 {'/'.join(RUN_MODES)}，现在是 {run_mode}")
    if run_mode == "managed" and not run:
        errors.append("托管（run_mode: managed）必须给出 runtime.run")
    restart = runtime.get("restart")
    if restart is not None:
        seconds = duration_seconds(restart.get("max_backoff")) if isinstance(restart, dict) else None
        if seconds is None or seconds <= 0:
            errors.append("runtime.restart 应是 {max_backoff: 时长}，如 {max_backoff: 60s} 或 {max_backoff: 2m}")
        else:
            runtime["restart"] = {"max_backoff_s": seconds}  # 崩溃退避的上限，归一成秒
    return runtime, errors


def _tools(raw: dict[str, Any], module_dir: Path) -> tuple[list[dict[str, Any]], list[str]]:
    """tools 段。`- mcp: 名字` 是引用（服务已在别处配置，安装时不碰）；带启动信息的是随模块装的服务。"""
    errors: list[str] = []
    entries = raw.get("tools")
    if entries is None:
        return [], []
    if not isinstance(entries, list):
        return [], ["tools 应是一个列表"]

    out: list[dict[str, Any]] = []
    for entry in entries:
        if isinstance(entry, str):
            entry = {"mcp": entry}
        if not isinstance(entry, dict):
            errors.append(f"tools 条目应是映射：{entry!r}")
            continue
        name = str(entry.get("mcp") or "").strip()
        if not MCP_NAME_RE.fullmatch(name):
            errors.append(f"tools 的 mcp 名不合法（2–32 位小写字母/数字/-_）：{name!r}")
            continue
        server = {k: v for k, v in entry.items() if k != "mcp"}
        if not server:
            out.append({"mcp": name, "ref_only": True})
            continue
        transport = str(server.get("transport") or "").strip()
        if not transport:
            transport = "http" if server.get("url") else "stdio"
        server["transport"] = transport
        if transport == "stdio":
            program, extra = _resolve_program(str(server.get("command") or ""), module_dir)
            if not program:
                errors.append(f"MCP 服务 {name}：stdio 传输需要 command")
            else:
                server["command"] = program
                if extra:  # command 里连参数一起写的：参数归到 args 前面
                    server["args"] = extra + [str(a) for a in (server.get("args") or [])]
        elif transport == "http":
            if not str(server.get("url") or "").startswith(("http://", "https://")):
                errors.append(f"MCP 服务 {name}：http 传输需要合法 url")
        else:
            errors.append(f"MCP 服务 {name}：transport 只能是 http 或 stdio")
        if "args" in server:
            server["args"] = [str(a) for a in (server["args"] or [])]
        if "env" in server and isinstance(server["env"], dict):
            server["env"] = {str(k): str(v) for k, v in server["env"].items()}
        open_via = server.get("open_via")
        if open_via is not None and (not isinstance(open_via, str) or not open_via.strip()):
            errors.append(f"MCP 服务 {name}：open_via 应是开门工具的裸名")
        out.append({"mcp": name, **server})
    return out, errors


def load_manifest(module_dir: str | Path) -> dict[str, Any]:
    """读一个模块目录，返回归一化后的声明；读不出或校验不过抛 ManifestError。

    返回的映射就是预览接口给用户看的"授权项"：events（授权书）、runtime（跑在哪）、
    tools（随模块装的 MCP 服务）、skills（捆绑技能）、config_schema（业务参数）。
    """
    module_dir = Path(module_dir).expanduser().resolve()
    if not module_dir.is_dir():
        raise ManifestError(f"模块目录不存在：{module_dir}")
    manifest_path = module_dir / "module.yaml"
    if not manifest_path.is_file():
        raise ManifestError(f"模块目录里没有 module.yaml：{module_dir}")
    try:
        raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ManifestError(f"module.yaml 不是合法 YAML：{exc}") from exc
    if not isinstance(raw, dict):
        raise ManifestError("module.yaml 应是一个映射")

    warnings: list[str] = []
    errors: list[str] = []
    name = str(raw.get("name") or "").strip()
    if not name:
        errors.append("缺少 name")
        module_id = ""
    else:
        try:
            module_id = slugify(name)
        except ValueError as exc:
            errors.append(str(exc))
            module_id = ""

    events = _events(raw, module_dir, warnings)
    for event in events:
        if module_id and not str(event["id"]).startswith(f"{module_id}."):
            errors.append(f"事件类型必须以模块命名空间 {module_id}. 开头：{event['id']}")

    runtime, runtime_errors = _runtime(raw, module_dir)
    errors.extend(runtime_errors)
    tools, tool_errors = _tools(raw, module_dir)
    errors.extend(tool_errors)

    cli = _resolve_path(str(raw.get("cli") or ""), module_dir)
    if cli and not os.path.exists(cli):
        warnings.append(f"声明的命令行不存在：{cli}")

    skills_dir = module_dir / "skills"
    skills = sorted(p.parent.name for p in skills_dir.glob("*/SKILL.md")) if skills_dir.is_dir() else []

    config_schema = raw.get("config_schema")
    if config_schema is None:
        config_schema = []
    elif not isinstance(config_schema, list):
        errors.append("config_schema 应是一个列表")
        config_schema = []

    auth = raw.get("auth") if isinstance(raw.get("auth"), dict) else {}
    try:
        rate_limit = int(auth.get("rate_limit") or 60)
    except (TypeError, ValueError):
        errors.append("auth.rate_limit 应是整数")
        rate_limit = 60

    if errors:
        raise ManifestError("；".join(errors), errors=errors)

    return {
        "id": module_id,
        "dir": str(module_dir),
        "name": name,
        "author": str(raw.get("author") or ""),
        "version": str(raw.get("version") or "0.0.0"),
        "description": str(raw.get("description") or ""),
        "runtime": runtime,
        "events": events,
        "rate_limit": rate_limit,
        "config_schema": config_schema,
        "tools": tools,
        "cli": cli,
        "skills": skills,
        "warnings": warnings,
    }
