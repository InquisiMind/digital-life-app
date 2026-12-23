"""Project-owned tool runtime package."""

from .registry import ToolRegistry, registry, tool_error, tool_result

__all__ = ["ToolRegistry", "registry", "tool_error", "tool_result", "TOOL_MODULES", "ensure_loaded"]

# 全部工具模块的唯一清单（single source of truth）。
# 新增工具模块只改这里——agent worker 装载与服务台工具目录都调 ensure_loaded()，
# 杜绝"两份清单各自维护、新增工具只在一边出现"的漂移。
# 业务层扩展模块（business/*/activate.py 声明）由 ensure_loaded() 一并装载。
TOOL_MODULES = [
    "interfaces.tools.sense_tools",
    "interfaces.tools.action_tools",
    "interfaces.tools.skills_tool",
    "interfaces.tools.vision_tool",
    "interfaces.tools.perception_tools",
    "interfaces.tools.memory_cognition_tools",
    "domain.todos.tools",
    "domain.project.tools",
    "interfaces.tools.terminal_tool",
    "interfaces.tools.tool_more_tools",
    "interfaces.tools.contact_tools",  # contact_manage：联系人整理（社交块引导 tool_more 召回）
    "interfaces.tools.code_execution_tool",
    "interfaces.tools.mcp_tools",
    # web_search_tool / capability_tools 已退役（2026-12-23 zhp 拍板清理+CLI 化）：
    #  - web_search：SearXNG 后端三引擎全哑（baidu 解析错/duckduckgo 超时/google
    #    SSL 挂），0 条结果——真正活着的是出厂自带 ddg 的必应中国站后端，已整
    #    体转 web-search CLI（infrastructure/mcp_servers/ddg_search.py，cli_index 登记）。
    #  - capability_tools 五件（register_tool/register_skill/install_skill/
    #    sense_my_tools/sense_capabilities）转 dl-cap CLI（domain/capability/cli.py，
    #    注册写路径仍走 lifecycle 单一实现）；恢复 = git 找回文件 + 恢复本行。
    # computer_tools：2026-12-21 随老七件套整体退役（Quartz 驱动 + computer_*
    # 工具面）——电脑操作移交 modules/desktopctl 模块（MCP 工具面 + 专职定位
    # 模型）。恢复 = git 历史找回 computer_tools.py / driver.py 并恢复本行。
    # vision_follow_sources：2026-12-24 迁 infrastructure/ai/vision_sources.py
    # （源是感知能力不是工具面壳——原址靠 TOOL_MODULES 导入注册，只有 worker
    # 装载、网关表永远空，小满实测破案；现由 vision_inline 消费口惰性自举）
    "interfaces.tools.vision_follow_tool",      # 视觉跟随开关（2026-12-23 zhp：常驻状态做成注册工具）
    "interfaces.tools.voice_tools",
    # material_tools：2026-12-23 材料能力包（zhp 定调）——agent 可见的批式
    # ASR 转录工具（一次性提交非实时）；语音会话链工具不动、不进业务面。
    "interfaces.tools.material_tools",
    # "interfaces.tools.onboarding_tools",  # 2026-11-11 zhp 拍板退役：对话式
    # 出生引导下线（新手引导=壳两页提示卡），show_form_card 工具随模块删除
    # （回滚看 git）。
    # "interfaces.tools.subagent_tools",  # 2026-11-09 zhp 拍板下线：子代理
    # 概念退役——马仔=常驻实例（订阅面只留消息）+内部群派活，spawn/message/
    # report 三工具随概念一并摘除（代码保留，回滚=恢复本行）。
]

_loaded = False

# 产品版裁剪清单（2026-11-10 zhp：独立产品仓，内部/实验工具取消注册）。
# 装载后按名注销。2026-11-30 起清单内工具的注册块与实现代码已从仓里删除
# （全仓零引用核验后清理）；恢复某工具 = git 历史找回实现后从本清单删名。
_PRUNED_TOOLS = {
    # memory 工具组·内部健康/冲突检测件：toolset=memory 恒隐藏（模型永不可见），
    # 域内代码直调 domain 函数不经 registry——纯注册面死重（11-10 盘点）
    "recall_cognition_by_key", "find_conflict_buckets",
    "check_memory_health", "dedup_lessons", "merge_entities",
    "prune_fragments_for_entity", "sense_entity_index_health",
    "sense_insights", "sense_lessons",
    # 注册外全仓零引用（11-10 盘点）
    "tag_social_message",
    # ── 二刀·数据裁决（2026-11-10 zhp"按照你的来，死件都删了"）──
    # 依据：六库+生产115 十二万+真实调用行聚合（桌面判定 Excel），
    # 全部为取消注册（代码保留），存量生产零影响。
    # [retired] 历史别名（描述自称 retired，模型从未调用）
    "manage_daily", "manage_goals", "manage_plan", "manage_work", "remember_him",
    "sense_daily", "sense_goals", "sense_plans", "sense_work",
    # 工作组多 agent 栈：本地+生产双零调用
    "create_work_group", "close_group", "sense_work_group", "sense_work_groups",
    "send_group_message", "send_team_message", "sense_employee_catalog",
    "group_todo_create", "group_todo_list", "group_todo_update",
    "group_file_list", "group_file_read", "group_file_write",
    # 项目栈：11-10 按「调用极少，产品无此场景」整域裁剪——判据已被咨询服务
    # 平台推翻（2026-12-22 生产实证：协作原语就是服务型的唯一工具面，PM 靠
    # terminal 直写数据库硬撑）。以下 12 件协作原语恢复注册（def yaml 全线
    # 声明、collab_tools 注册 service_only、授权走 apply_role_face）：
    # sense_project_peers / send_chat_message / deliver_to_shared（12-22 上午
    # 已恢复）/ project_file_list-read-write / project_todo_create-list-update /
    # suspend_project / resume_project / project_complete。
    # 其余 instance 侧项目栈（project_bootstrap/project_deliver/project_info/
    # project_todo/sense_projects/sense_project_detail/sense_project_todos/
    # task_from_deliverable）无 def 声明，维持裁剪。
    "project_bootstrap", "project_deliver", "project_info",
    "project_todo",
    "sense_projects", "sense_project_detail",
    "sense_project_todos", "task_from_deliverable",
    # 自我文本细分口：write_file 万能口 1078 次在用，细分读写 12 件全零
    "update_context", "update_rules", "update_scratchpad",
    "write_diary", "sense_context", "sense_rules", "sense_scratchpad",
    "sense_memory", "sense_time", "sense_wake_reason",
    # 认知写冗余变体：add/update 在用，其余变体全零
    "delete_cognition", "mark_obsolete", "promote_memory", "cluster_born_memory",
    "revise_memory", "supersede_memory", "set_entity_profile",
    # 实体查：机制层注入（entity_recall）已覆盖，主动查询工具全零
    "recall_entity", "sense_entity",
    # 业务发送口曾计划由 express 统一，但 express 未注册（12-21 老七件套
    # 退役时随模块消失）——裁旧未装新曾把咨询全线 67 个 def 的嘴裁没
    # （12-22 生产实案：PM 找不到 send_chat_message 判 unknown，客户得不到
    # 任何回复）。send_chat_message/deliver_to_shared 由 def yaml 全线声明、
    # collab_tools 注册、带发送前关卡，恢复注册；deliver_group_file 无 def
    # 声明维持裁剪。
    "deliver_group_file",
    # 灵感/教训写口零调用（沉淀走 add_cognition/record_thought；机制注入保留）
    "add_insight", "add_lesson",
    # ── 电脑操作族（2026-12-04 曾按名注销）——2026-12-21 实现随老七件套整体
    # 退役（tools 模块不在 TOOL_MODULES，注册面不存在），从裁剪清单摘名。
}


def ensure_loaded() -> None:
    """装载全部工具模块（幂等）：核心清单 + 业务扩展模块 + 产品裁剪清单。

    工具注册是 import 副作用；重复调用为缓存命中，无开销。
    """
    global _loaded
    if _loaded:
        return
    import importlib

    for module_name in TOOL_MODULES:
        try:
            importlib.import_module(module_name)
        except Exception:  # noqa: BLE001 — 单模块装载失败不拦其余
            import logging

            logging.getLogger(__name__).warning(
                "Tool module load failed: %s", module_name, exc_info=True)
    try:
        from infrastructure import extension

        for module_name in extension.tool_modules():
            try:
                importlib.import_module(module_name)
            except Exception:  # noqa: BLE001
                import logging

                logging.getLogger(__name__).warning(
                    "Tool module load failed: %s", module_name, exc_info=True)
    except Exception:  # noqa: BLE001 — 扩展点不可用按核心清单
        pass
    for _name in _PRUNED_TOOLS:
        try:
            registry.deregister(_name)
        except Exception:  # noqa: BLE001 — 名字不存在=已裁/未注册，跳过
            pass
    _loaded = True
