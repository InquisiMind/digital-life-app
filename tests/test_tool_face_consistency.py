"""工具面一致性守卫：所有 def 声明的工具必须能在注册表解析为定义。

背景（2026-10-16 事故）：web_search 工具加入了 def 的 app.yaml tools 列表，
但工具模块未进 agent worker 的装载清单 → agent 实际看不到该工具，
配置与实际漂移。本测试把"yaml 声明 ⊆ 注册表"固化为结构约束——
今后新增工具模块漏加装载清单时，这里会红。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml

from infrastructure.config import get_project_root


def _load_business_collab_tools() -> bool:
    """装载业务层协作工具（注册副作用）。business/ 是 gitignore 的部署副本，
    可能不在 .venv 安装面里——按本文件位置推仓库根入 path；干净基座检出
    没有它时返回 False（调用方按「业务层不在」跳过对应断言）。"""
    root = Path(__file__).resolve().parents[1]
    if not (root / "business" / "consulting" / "collab_tools.py").is_file():
        return False
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    import business.consulting.collab_tools  # noqa: F401 — 注册副作用

    return True


def _iter_def_tool_faces():
    root = get_project_root()
    for cfg in sorted((root / "apps").glob("*/config/app.yaml")):
        try:
            data = yaml.safe_load(cfg.read_text(encoding="utf-8")) or {}
        except Exception:  # noqa: BLE001
            continue
        tools = data.get("tools")
        if isinstance(tools, list) and tools:
            yield cfg.parent.parent.name, tools


def test_def_tool_declarations_resolve_in_registry():
    from interfaces.tools import ensure_loaded

    ensure_loaded()
    has_business = _load_business_collab_tools()
    from interfaces.tools.registry import registry

    unresolved = []
    for def_id, tools in _iter_def_tool_faces():
        for name in tools:
            if name.startswith("mcp_") or name == "web_search":
                continue  # 外部配置门控类：未配置时按设计不注册
            if registry.get_schema(name) is None:
                if not has_business and name in {
                    # 业务层 collab_tools 独供的协作原语（网关启动时激活；
                    # 基座干净检出没有 business/，跳过不判）
                    "sense_project_peers", "send_chat_message", "deliver_to_shared",
                    "project_file_list", "project_file_read", "project_file_write",
                    "project_todo_create", "project_todo_list", "project_todo_update",
                    "suspend_project", "resume_project", "project_complete",
                }:
                    continue
                unresolved.append(f"{def_id}: {name}")
    assert not unresolved, (
        "以下工具在 def 工具面中声明，但注册表中不存在"
        "（新增工具模块时漏了装载清单？清单唯一来源："
        "interfaces/tools/__init__.py 的 TOOL_MODULES）:\n  " + "\n  ".join(unresolved))


def test_web_search_retired_and_cli_backend_alive():
    """web_search 已退役（2026-12-23：SearXNG 三引擎全哑 0 条结果）；同一份
    检索后端转 web-search CLI（infrastructure/mcp_servers/ddg_search.py），
    必应中国站后端保持可用。"""
    from interfaces.tools import ensure_loaded

    ensure_loaded()
    from interfaces.tools.registry import registry

    assert registry.get_schema("web_search") is None
    assert registry.get_schema("mcp_ddg_search") is None  # 出厂 MCP 面同步摘除

    # CLI 后端离线自检：不联网，只验模块可装载 + search 纯路径存在
    from infrastructure.mcp_servers import ddg_search

    assert callable(ddg_search.search) and callable(ddg_search.fetch)


def test_core_manifest_modules_register_tools():
    """TOOL_MODULES 清单的核心模块装载后都应贡献了工具（防清单项/模块名漂移）。

    例外：domain.project.tools 全部工具在产品裁剪清单（2026-11-10 数据裁决，
    二刀整域裁剪）——模块保留在装载清单是为可逆回装。
    """
    from interfaces.tools import ensure_loaded

    ensure_loaded()
    from interfaces.tools.registry import registry

    names = registry.get_all_tool_names()
    for marker, sample in (
        ("domain.todos.tools", "todo"),
        ("domain.project.tools", "project_todo"),
        ("interfaces.tools.terminal_tool", "terminal"),
        ("interfaces.tools.skills_tool", "skill_"),
    ):
        from interfaces.tools import _PRUNED_TOOLS

        if marker == "domain.project.tools" and not any(
            n.startswith(sample) for n in names):
            assert any(n.startswith(sample) for n in _PRUNED_TOOLS), (
                f"{marker} 工具既未注册也不在裁剪清单——装载清单与产品形态漂移")
            continue
        assert any(n.startswith(sample) for n in names), f"{marker} 未注册任何工具"


def test_pruned_tools_stay_deregistered():
    """反向哨兵（2026-11-10 二刀）：裁剪清单代表产品决断，不得随代码演化悄悄复活。"""
    from interfaces.tools import ensure_loaded, _PRUNED_TOOLS

    ensure_loaded()
    from interfaces.tools.registry import registry

    names = set(registry.get_all_tool_names())
    sample = {"deliver_group_file", "group_todo_create", "send_team_message",
              "create_work_group", "write_diary",
              "sense_daily", "manage_work", "revise_memory", "recall_entity"}
    assert sample <= set(_PRUNED_TOOLS), "裁剪样本名不在清单——清单被漂移"
    leaked = sample & names
    assert not leaked, f"已裁工具重新出现在注册表: {sorted(leaked)}"


def test_collab_primitives_stay_registered():
    """正向哨兵（2026-12-22 哑嘴事故同根第二刀）：协作原语是服务型的唯一
    工具面——12-22 生产实案 project_todo_*/project_file_* 整栈被裁，流水线
    靠 terminal 直写数据库硬撑。这批名字只由业务层 collab_tools 注册（网关
    启动激活），测试显式装载；基座裁剪清单不得再吞它们。"""
    from interfaces.tools import ensure_loaded, _PRUNED_TOOLS

    collab = {"sense_project_peers", "send_chat_message", "deliver_to_shared",
              "project_file_list", "project_file_read", "project_file_write",
              "project_todo_create", "project_todo_list", "project_todo_update",
              "suspend_project", "resume_project", "project_complete"}
    leaked = collab & set(_PRUNED_TOOLS)
    assert not leaked, f"协作原语被裁剪清单吞掉: {sorted(leaked)}"

    ensure_loaded()
    if not _load_business_collab_tools():
        pytest.skip("business 层部署副本不在（基座干净检出）")
    from interfaces.tools.registry import registry

    names = set(registry.get_all_tool_names())
    missing = collab - names
    assert not missing, f"协作原语未注册: {sorted(missing)}"


# 已知刻意不接进任何场景集的 toolset（在所有唤醒路径都不可见）。
# "memory"：002 统一记忆的 2 个内部工具（find_conflict_buckets /
# recall_cognition_by_key），是否对模型开放待该特性拍板，先维持现状。
_KNOWN_HIDDEN_TOOLSETS = {"memory"}


def test_every_registered_toolset_is_wired_into_a_scene_set():
    """注册表里出现的 toolset 必须被某个 L4 场景集覆盖，否则工具在任何唤醒路径
    都不可见（2026-10-19 生产复盘：web_search 注册在 research 未接线，三天 0 调用）。
    """
    from interfaces.tools import ensure_loaded

    ensure_loaded()
    from domain.lifecycle.wake import L4_TASK_TOOLSETS, L4_TOOLSETS
    from interfaces.tools.registry import registry

    covered = set(L4_TOOLSETS) | set(L4_TASK_TOOLSETS)
    registered = set(registry.get_tool_to_toolset_map().values())
    orphans = registered - covered - _KNOWN_HIDDEN_TOOLSETS
    assert not orphans, (
        f"toolset {sorted(orphans)} 未接进任何场景集（domain/lifecycle/wake.py），"
        f"其工具在所有唤醒路径都不可见"
    )
    # research（web_search）必须在消息类唤醒也可见——客户提问即触发检索
    assert "research" in L4_TOOLSETS
