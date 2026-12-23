"""dl-cap —— 能力扩展 CLI（register/register_skill/... 工具面的 terminal 门面）。

2026-12-23 zhp 拍板「业界都在转全部 CLI 化」后，五个常驻工具退役，能力全部
从 terminal 走本 CLI：

  - register_tool（≈1261 tok schema）  → dl-cap tool-register
  - register_skill（≈621 tok）        → dl-cap skill-register
  - install_skill（≈590 tok）         → dl-cap skill-install
  - skills_list（≈236 tok）           → dl-cap skills
  - task_skill（≈318 tok）            → dl-cap skill-task
  - sense_my_tools（≈200 tok）        → dl-cap my-tools
  - sense_capabilities（≈217 tok）    → dl-cap capabilities

写路径全部穿过 domain.capability.lifecycle（安全校验/manifest/app.yaml 回填/
热加载的唯一实现），本文件只做参数搬运——壳与核心解耦，不复制注册逻辑。

生效时机（与常驻工具的差别，输出 note 里也会说）：
  - skill：下次 wake 的 skill_index 自动出现（app.yaml/manifest 已回填）。
  - tool：执行进程下一拍唤醒对账后可见（infrastructure.registry_sync 的
    app 工具对账，manifest 变了就 load_registered_tools）。

实例解析：--instance 显式传 → ContextVar → DIGITAL_LIFE_INSTANCE_ID →
L4_INSTANCE_ID（执行进程 terminal 子进程继承到的就是它）→ 缺省实例。
"""

from __future__ import annotations

import json
import sys
from typing import Any


def _emit(result: Any) -> int:
    """打印 JSON 并按 ok 决定退出码（模型读 stdout；非 0 = 失败）。"""
    if isinstance(result, str):
        print(result)
        return 0
    print(json.dumps(result, ensure_ascii=False, indent=2))
    ok = result.get("ok", True) if isinstance(result, dict) else True
    return 0 if ok else 1


def _resolve_instance(args: Any) -> str:
    if getattr(args, "instance", None):
        return str(args.instance).strip()
    import os

    os.environ.setdefault("DIGITAL_LIFE_INSTANCE_ID", os.environ.get("L4_INSTANCE_ID", ""))
    from infrastructure.config import get_app_instance_id

    try:
        return get_app_instance_id() or ""
    except Exception:  # noqa: BLE001 — 配置坏了也允许显式 --instance 继续走
        return os.environ.get("DIGITAL_LIFE_INSTANCE_ID", "")


def _read_text_arg(source_file: str, inline: str, stdin_flag: bool, what: str) -> str:
    """--file F / --stdin / --code 字面 三选一取正文。"""
    if source_file:
        with open(source_file, encoding="utf-8") as fh:
            return fh.read()
    if stdin_flag:
        return sys.stdin.read()
    if inline:
        return inline
    raise SystemExit(f"缺少 {what}：--file <路径> / --stdin（管道喂入） / --code <字面> 三选一")


# ── 子命令 ───────────────────────────────────────────────────────────────────


def cmd_tool_register(args: Any) -> int:
    from domain.capability import lifecycle

    code = _read_text_arg(args.code_file, args.code, args.stdin, "handler 代码")
    result = lifecycle.register_tool(
        name=args.name.strip(),
        description=args.desc.strip(),
        parameters=json.loads(args.parameters) if args.parameters else {"type": "object", "properties": {}},
        code=code,
        scope=args.scope,
        project_id=args.project or "",
        emoji=args.emoji,
        instance_id=_resolve_instance(args),
    )
    return _emit(result)


def cmd_skill_register(args: Any) -> int:
    from domain.capability import lifecycle

    content = _read_text_arg(args.file, args.content, args.stdin, "skill 正文")
    result = lifecycle.register_skill(
        name=args.name.strip(),
        content=content,
        scope=args.scope,
        project_id=args.project or "",
        instance_id=_resolve_instance(args),
    )
    return _emit(result)


def cmd_skill_install(args: Any) -> int:
    from domain.capability import lifecycle

    result = lifecycle.install_skill_from_source(
        source=args.source.strip(),
        scope=args.scope,
        project_id=args.project or "",
        instance_id=_resolve_instance(args),
    )
    return _emit(result)


def cmd_skills(args: Any) -> int:
    """skills 等价：已注册 skill 的 name+description（tier 1）。"""
    from interfaces.tools.skills_tool import _handle_skills_list

    return _emit(_handle_skills_list({}))


def cmd_skill_task(args: Any) -> int:
    """task_skill 等价：待办 task.type→执行方法论全文。"""
    from domain.todos import resolve_skill_for_task_type

    task_type = ""
    todo_id = (args.todo_id or "").strip()
    if todo_id:
        from domain.todos import get_task

        d = get_task(todo_id)
        if d is None:
            return _emit({"ok": False, "reason": f"待办 {todo_id} 不存在"})
        task_type = d.get("type") or (d.get("task") or {}).get("type") or ""
    else:
        from domain.todos import list_tasks

        tasks = list_tasks(status_filter="in_progress")
        if tasks:
            task_type = tasks[0].get("type") or ""
    return _emit({
        "ok": True,
        "task_type": task_type or "(默认 todo_execution 通用方法论)",
        "methodology": resolve_skill_for_task_type(task_type).strip(),
    })


def cmd_my_tools(args: Any) -> int:
    """sense_my_tools 等价：我自己和所在项目注册过的工具+技能。"""
    from domain.capability.store import list_my_tools_and_skills
    from interfaces.tools import ensure_loaded
    from interfaces.tools.registry import registry

    ensure_loaded()
    inv = list_my_tools_and_skills(_resolve_instance(args))
    registry_names = set(registry.get_all_tool_names(include_retired=True))
    for tool in inv.get("tools", []):
        full_name = f"app_{tool.get('name', '')}"
        tool["loaded"] = full_name in registry_names
        if not tool["loaded"]:
            tool["note"] = "⚠️未加载(重启后丢失?) — dl-cap tool-register 重新注册即可恢复"
    return _emit(inv)


def cmd_capabilities(args: Any) -> int:
    """sense_capabilities 等价：本机可订阅能力盘点（CLI/MCP 清单）。"""
    from domain.capability import lifecycle

    return _emit(lifecycle.sense_capabilities())


# ── argparse 组装 ────────────────────────────────────────────────────────────


def _add_common(p: Any, *, scope_default: str) -> None:
    p.add_argument("--instance", default="", help="实例 id（缺省按 env/ContextVar 解析）")
    p.add_argument("--scope", default=scope_default,
                   choices=["personal", "project", "shared"], help=f"作用域（缺省 {scope_default}）")
    p.add_argument("--project", default="", help="project scope 时的项目 id")


def build_parser() -> Any:
    import argparse

    parser = argparse.ArgumentParser(
        prog="dl-cap",
        description="能力扩展 CLI：注册自己的工具/技能、看能力清单"
        "（register_tool/register_skill/install_skill/skills_list/task_skill/"
        "sense_my_tools/sense_capabilities 七个常驻工具的 terminal 门面）",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("tool-register", help="注册我自己写的新工具（写完下拍唤醒可调）")
    p.add_argument("--name", required=True, help="工具名（系统自动加 app_ 前缀防撞名）")
    p.add_argument("--desc", required=True, help="一句话描述（进 schema，写清什么时候调）")
    p.add_argument("--code", default="", help="handler 函数体字面（不含 def 行；大段建议 --file/--stdin）")
    p.add_argument("--file", dest="code_file", default="", help="handler 代码文件路径")
    p.add_argument("--stdin", action="store_true", help="handler 代码从 stdin 读入")
    p.add_argument("--parameters", default="", help="OpenAI-style JSON schema（JSON 字面或省略=无参）")
    p.add_argument("--emoji", default="🔧")
    _add_common(p, scope_default="personal")
    p.set_defaults(fn=cmd_tool_register)

    p = sub.add_parser("skill-register", help="注册方法论 skill（markdown，下次 wake 进 skill_index）")
    p.add_argument("--name", required=True, help="skill 名")
    p.add_argument("--content", default="", help="markdown 正文（大段建议 --file/--stdin）")
    p.add_argument("--file", default="", help="markdown 文件路径")
    p.add_argument("--stdin", action="store_true", help="正文从 stdin 读入")
    _add_common(p, scope_default="personal")
    p.set_defaults(fn=cmd_skill_register)

    p = sub.add_parser("skill-install", help="安装外部 SKILL.md 技能包（git 仓库/.md 直链/本地路径）")
    p.add_argument("--source", required=True, help="git URL / SKILL.md 直链 / 本地路径")
    _add_common(p, scope_default="shared")
    p.set_defaults(fn=cmd_skill_install)

    p = sub.add_parser("skills", help="列出已注册 skill（name+description）")
    p.set_defaults(fn=cmd_skills)

    p = sub.add_parser("skill-task", help="取待办的执行方法论全文（task.type→skill 映射；缺省=当前 in_progress）")
    p.add_argument("todo_id", nargs="?", default="", help="待办 id（可选）")
    p.add_argument("--instance", default="")
    p.set_defaults(fn=cmd_skill_task)

    p = sub.add_parser("my-tools", help="看我自己和所在项目注册过的全部工具和技能")
    p.add_argument("--instance", default="")
    p.set_defaults(fn=cmd_my_tools)

    p = sub.add_parser("capabilities", help="盘点本机可订阅能力（CLI 内置+配置、MCP server 清单）")
    p.add_argument("--instance", default="")
    p.set_defaults(fn=cmd_capabilities)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.fn(args))
    except SystemExit as exc:  # _read_text_arg 的缺参提示
        if isinstance(exc.code, str):
            print(exc.code, file=sys.stderr)
            return 2
        raise
    except FileNotFoundError as exc:
        print(json.dumps({"ok": False, "reason": f"文件不存在: {exc.filename or exc}"},
                         ensure_ascii=False))
        return 1
    except Exception as exc:  # noqa: BLE001 — CLI 层兜底：模型要看到可读错误
        print(json.dumps({"ok": False, "reason": f"{type(exc).__name__}: {exc}"},
                         ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
