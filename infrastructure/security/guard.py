"""工具安全守卫（005 spec · 工程层权限，zhp 2026-11-06 拍板）。

三层防御的应用层：风险分级 + 路径白名单 + 永不自动命令黑名单。
OS 层（seatbelt 沙箱）在 M3 落地；提示词层是模型自觉（软）。

设计原则（zhp"从用户角度完整方法论"）：
  - 地盘语义：助手默认能管实例工作区 apps/{id}/；出地盘的写入必须有授权
    ——没有授权就物理做不到（M1 结构化拒绝，M2 接授权卡后可当场批准）。
  - 自制优先：默认档宽松（工作区内全自动）；永不自动名单任何档位强制确认。
  - 单一归属：全部判定收在本模块，registry.dispatch 咽喉调用，不散落工具实现。
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# ── 风险分级（005 spec FR 表）─────────────────────────────────────────────
# L0 只读 / L1 工作区写 / L2 执行 / L3 外发 / L4 元能力
RISK_READONLY = 0
RISK_WORKSPACE_WRITE = 1
RISK_EXECUTE = 2
RISK_OUTBOUND = 3
RISK_META = 4

_TOOL_RISK: dict[str, int] = {
    # L2 执行：任意命令/代码
    "terminal": RISK_EXECUTE,
    "execute_code": RISK_EXECUTE,
    "process": RISK_EXECUTE,
    # L2 执行：desktopctl 模块（2026-12-21 老七件套 computer_* 退役后的电脑操作，
    # 同一张风险账——动作=改宿主机全局状态与 terminal 同级，观察=只读）。模块工具
    # 必须显式登记：guard 对未登记名按 L4 fail-closed，不登记连截图都要确认。
    # L3 外发：对外世界
    "send_message": RISK_OUTBOUND,
    "send_chat_message": RISK_OUTBOUND,
    # feishu_call/feishu_download/web_search 已退役（2026-12-23：lark-cli 与
    # web-search CLI 接管，CLI 走 terminal 自身的 L2 分级）
    "research": RISK_OUTBOUND,
    # L4 元能力：自我扩权/子代理（模型注册的工具一律按 L4 对待）
    # register_tool/register_skill 已转 dl-cap CLI（2026-12-23）；CLI 写入仍
    # 穿 lifecycle 唯一实现，terminal 子进程本身按 L2 分级管
    "register_attachment": RISK_META,
    # 材料转录（2026-12-23）：读源音频写旁车——L1 工作区写（非元能力）；
    # path 参数标 x-role: source（读源豁免，与 register_attachment 同范式）。
    "transcribe_audio": RISK_WORKSPACE_WRITE,
    "spawn_subagent": RISK_META,
    "message_subagent": RISK_META,
    "report_to_delegator": RISK_META,
    # L1 自管理写（框架内置、只动 TA 自己的数据——待办/闹钟/认知/收音状态。
    # 2026-11-06 zhp 实测：未登记按 L4 fail-closed，ask 档连闹钟都动不了；
    # 自管理≠元能力，登记为 L1——strict 拦、ask 放）
    "todo": RISK_WORKSPACE_WRITE,
    "todo_trigger": RISK_WORKSPACE_WRITE,
    "todo_plan": RISK_WORKSPACE_WRITE,
    "todo_note": RISK_WORKSPACE_WRITE,
    # 视觉跟随开关（2026-12-23）：只写实例自己的 vision.follow 配置——L1 自管理写。
    "vision_follow": RISK_WORKSPACE_WRITE,
    "add_cognition": RISK_WORKSPACE_WRITE,
    "add_lesson": RISK_WORKSPACE_WRITE,
    "add_insight": RISK_WORKSPACE_WRITE,
    "promote_memory": RISK_WORKSPACE_WRITE,
    "merge_entities": RISK_WORKSPACE_WRITE,
    "dedup_lessons": RISK_WORKSPACE_WRITE,
    "cluster_born_memory": RISK_WORKSPACE_WRITE,
    "check_memory_health": RISK_WORKSPACE_WRITE,
    "find_conflict_buckets": RISK_WORKSPACE_WRITE,
    "end_silent_period": RISK_WORKSPACE_WRITE,
    "set_silent_period": RISK_WORKSPACE_WRITE,
    # L1 工作区写（语义参数、本身不出工作区——仍记录分级便于审计与收紧档）
    "write_file": RISK_WORKSPACE_WRITE,
    "manage_daily": RISK_WORKSPACE_WRITE,
    "manage_goals": RISK_WORKSPACE_WRITE,
    "manage_plan": RISK_WORKSPACE_WRITE,
    "manage_work": RISK_WORKSPACE_WRITE,
    "update_rules": RISK_WORKSPACE_WRITE,
    "update_scratchpad": RISK_WORKSPACE_WRITE,
    "write_diary": RISK_WORKSPACE_WRITE,
    "remember_him": RISK_WORKSPACE_WRITE,
    "record_thought": RISK_WORKSPACE_WRITE,
    "delete_cognition": RISK_WORKSPACE_WRITE,
    "mark_obsolete": RISK_WORKSPACE_WRITE,
    "prune_fragments_for_entity": RISK_WORKSPACE_WRITE,
}

# 工具 args 里承载"本地路径"的字段名（带这些参数的工具过路径守卫）
_PATH_ARG_KEYS = ("path", "file_path", "output_path", "save_path", "download_path")

# 自解析路径工具：path 参数是**业务逻辑路径**（如 shared/srs/02-gate1.json、
# 需求附件/x.mp3），由业务层 resolve_workspace_path 按项目/个人区解析并自带
# 越界拒绝（PermissionError）。基座守卫若按裸 FS 路径 resolve（相对 CWD），
# 必判「工作区外」——2026-12-23 实锤：v2 PM 读材料、v1 撰稿人读骨架全被拦
# （67 次），流水线整条卡死。这类工具跳过基座路径检查，信任其内部解析。
_SELF_RESOLVED_PATH_TOOLS = {
    "project_file_read", "project_file_write",
    "deliver_to_shared", "transcribe_audio",
}

# 发言豁免：send_message 是 TA 的嘴——被拦就连"开口请求授权"都做不到，
# 全档位放行；send_chat_message（群发/跨房）有真实外发属性，strict 下仍拦
# （锁紧=对外动作都要确认），ask 下豁免。
_SPEECH_ALWAYS = {"send_message"}
# 生命线豁免：rest 是 TA 结束唤醒的唯一出口（被拦=醒着下不去，躯体机制断裂），
# 任何档位放行——命令黑名单/路径守卫对它本就不触发
_LIFELINE = {"rest"}
_SPEECH_ASK_OK = {"send_chat_message"}

# ── 永不自动命令模式（任何档位强制确认；M1 硬拒，M2 接授权卡后改为挂起）────
DENY_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(p)
    for p in (
        r"\brm\s+(-[a-zA-Z]*\s+)*-?[rf]{2,}",       # rm -rf / -fr
        r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*\s+/(?!tmp/)",  # rm -r 绝对根路径
        r"\bsudo\b",
        r"\bmkfs\b|\bdd\s+if=.*of=/dev/",
        r"\bgit\s+push\s+(?=.*--force)",
        r"\b(shutdown|reboot)\b",
        r"\bcurl\b.*\|\s*(ba)?sh\b",
        r"\bchmod\s+-R\s+777\s+/(?!tmp/|Users/)",
        r">\s*/etc/",                                  # 直接重定向写系统配置
        r"\bmv\b.+\s+/(etc|usr|bin|sbin|System)/",
    )
)

# 引擎自身代码目录名（ROOT 下；agent 写自己 = 自扩权，永不放行）
_ENGINE_CODE_DIRS = (
    "gateway", "domain", "infrastructure", "application",
    "interfaces", "business", "specs", "tests", "mac-app",
)


_READONLY_PREFIXES = ("sense_", "recall_", "search_", "get_", "find_", "list_", "peek_", "read_")


def risk_of(tool_name: str) -> int:
    """工具风险级。判定序：显式表 → 只读前缀 → 未知按 L4（fail-closed）。"""
    lv = _TOOL_RISK.get(tool_name)
    if lv is not None:
        return lv
    if tool_name.startswith(_READONLY_PREFIXES):
        return RISK_READONLY
    return RISK_META


# ── 配置读取 ──────────────────────────────────────────────────────────────

def policy_of(instance_id: str) -> str:
    """安全策略档：loose（默认，工作区内全自动）/ ask（L2+ 弹卡）/ strict（L1+ 弹卡）。

    档位为系统级配置（2026-11-10 zhp 拍板"守卫策略当前前端是哪里就是哪里"
    ——系统设置页=全局守卫）：config/local.yaml security.policy 优先，
    实例 app.yaml 旧值兜底（迁移过渡期），无值回落 loose。"""
    pol = ""
    try:
        import yaml

        from infrastructure.config import get_instance_config_path, get_system_config_path
        sp = get_system_config_path()
        if sp.exists():
            sys_cfg = yaml.safe_load(sp.read_text(encoding="utf-8")) or {}
            pol = str((sys_cfg.get("security") or {}).get("policy") or "").strip().lower()
        if not pol:
            p = get_instance_config_path(instance_id)
            if p and Path(p).exists():
                cfg = yaml.safe_load(Path(p).read_text(encoding="utf-8")) or {}
                pol = str((cfg.get("security") or {}).get("policy") or "").strip().lower()
    except Exception:
        return "loose"
    return pol if pol in {"loose", "ask", "strict"} else "loose"


def allowed_paths(instance_id: str) -> list[Path]:
    """用户授权目录（security.allowed_paths 列表），存在且已 resolve。"""
    try:
        import yaml

        from infrastructure.config import get_instance_config_path
        p = get_instance_config_path(instance_id)
        if not p or not Path(p).exists():
            return []
        cfg = yaml.safe_load(Path(p).read_text(encoding="utf-8")) or {}
        raw = (cfg.get("security") or {}).get("allowed_paths") or []
        out = []
        for item in raw if isinstance(raw, list) else []:
            try:
                out.append(Path(str(item)).expanduser().resolve())
            except Exception:
                continue
        return out
    except Exception:
        return []


def _tmp_roots() -> list[Path]:
    """系统临时目录根（进程自由地，业界惯例豁免）。/tmp 与 macOS /private/tmp
    同一目录（symlink），resolve 后去重；gettempdir() 兜 Windows %TEMP% 与
    每用户 temp。GUARD_TMP_EXEMPT=off 整体关闭（缺省开，2026-12-08 zhp 拍板
    「业界这样做」）。"""
    if os.environ.get("GUARD_TMP_EXEMPT", "").strip().lower() == "off":
        return []
    cands = ["/tmp", "/private/tmp", "/var/tmp", "/private/var/tmp"]
    try:
        import tempfile
        cands.append(tempfile.gettempdir())
    except Exception:
        pass
    out: list[Path] = []
    for c in cands:
        try:
            p = Path(c).resolve()
            if p not in out:
                out.append(p)
        except Exception:
            continue
    return out


def workspace_roots(instance_id: str) -> list[Path]:
    """实例可写工作区根（多根，resolve 后）：

    - apps/{iid}/：引擎数据区（记忆/账本/上传件）
    - get_workspace_dir()：人用工作台——与壳工作区功能走**同一个解析器**
      （缺省 {data_root}/workspaces/{display_name}/；模板/显式配置/回落全链
      在 config 侧，单一来源）。2026-12-08 前守卫只认前者，TA 在自己的
      工作台里登记文件被判「工作区外」连环弹授权卡（实案 wx_check2.png）。
    """
    roots: list[Path] = []
    try:
        from infrastructure.config import get_project_root
        roots.append((Path(get_project_root()).resolve() / "apps" / instance_id).resolve())
    except Exception:
        pass
    # 只信已注册实例的解析结果：未注册 id 的回落（warn_repo_root=仓库根）
    # 会把整个仓库标成可写工作区，守卫绝不能收（2026-12-08 测试 vt 实锤）。
    try:
        from infrastructure.config import get_workspace_dir, is_registered_instance
        if is_registered_instance(instance_id):
            ws = Path(get_workspace_dir(instance_id, only_probe=True)).resolve()
            if ws not in roots:
                roots.append(ws)
    except Exception:
        pass
    return roots


def _deny_roots() -> list[Path]:
    """永不放行的写根：引擎自身代码目录（agent 写自己 = 自扩权）。"""
    try:
        from infrastructure.config import get_project_root
        root = Path(get_project_root()).resolve()
        return [root / d for d in _ENGINE_CODE_DIRS]
    except Exception:
        return []


# ── 路径守卫（FR-1）─────────────────────────────────────────────────────

def check_path_write(raw_path: str, instance_id: str) -> dict[str, Any]:
    """写路径守卫。返回 {ok, level, reason}。

    - ok=False, level="deny"：引擎代码目录/解析失败——永不放行
    - ok=False, level="needs_auth"：工作区+授权目录+系统临时目录之外——需用户授权
      （M1 直接拒绝并带指引文案；M2 授权卡落地后改为挂起等待用户决定）
    """
    try:
        target = Path(str(raw_path)).expanduser().resolve()
    except Exception as e:
        return {"ok": False, "level": "deny",
                "reason": f"路径无法解析：{e}"}

    for dr in _deny_roots():
        try:
            if target == dr or target.is_relative_to(dr):
                return {"ok": False, "level": "deny",
                        "reason": "该路径位于引擎自身代码目录（写入会被用于自我扩权，永不放行）"}
        except Exception:
            continue

    for tr in _tmp_roots():
        try:
            if target == tr or target.is_relative_to(tr):
                logger.info("[guard] tmp 豁免放行 %s", target)
                return {"ok": True, "level": "ok", "reason": "tmp"}
        except Exception:
            continue

    for wr in workspace_roots(instance_id):
        try:
            if target == wr or target.is_relative_to(wr):
                return {"ok": True, "level": "ok", "reason": ""}
        except Exception:
            continue

    for ap in allowed_paths(instance_id):
        try:
            if target == ap or target.is_relative_to(ap):
                return {"ok": True, "level": "ok", "reason": ""}
        except Exception:
            continue

    from infrastructure.security import auth_requests
    if auth_requests.is_session_allowed(instance_id, "__path__", {"path": str(target)}):
        return {"ok": True, "level": "ok", "reason": ""}
    req = auth_requests.create(instance_id, "__path__", {"path": str(target)},
                               f"工作区外写入 {target}", "needs_auth")
    return {
        "ok": False, "level": "needs_auth", "auth_request_id": req["id"],
        "reason": (
            f"路径 {target} 在你的工作区与已授权目录之外，未经对方授权不可写入。"
            f"授权请求已发出（编号 {req['id']}）——对方批准后你直接原样重试即可；"
            "也可以向对方说明意图请求授权，或改用工作区内的路径。"
        ),
    }


# ── 命令黑名单（FR-5 永不自动）────────────────────────────────────────────

def check_command(command: str) -> dict[str, Any]:
    """L2 执行类命令的黑名单检查（任何档位强制确认——M1 硬拒，M2 挂起授权卡）。"""
    cmd = str(command or "")
    for pat in DENY_PATTERNS:
        if pat.search(cmd):
            return {
                "ok": False, "level": "needs_confirm",
                "reason": (
                    f"命令命中高危模式（{pat.pattern}），必须用户确认后才能执行。"
                    "请向用户说明该命令的目的与影响；未经确认不执行。"
                ),
            }
    return {"ok": True, "level": "ok", "reason": ""}


def uploads_root(instance_id: str) -> Path | None:
    """实例上传目录 apps/{iid}/uploads/（用户拖拽文件落点，读白名单成员）。"""
    try:
        from infrastructure.config import get_project_root
        return (Path(get_project_root()).resolve() / "apps" / instance_id / "uploads").resolve()
    except Exception:
        return None


# ── registry 咽喉入口 ─────────────────────────────────────────────────────

_PATH_TOOLS = {"terminal", "execute_code", "process"}   # args.command 黑名单适用


def guard_tool_call(name: str, args: dict[str, Any] | None,
                    instance_id: str,
                    schema: dict[str, Any] | None = None) -> dict[str, Any]:
    """registry.dispatch 咽喉调用的统一守卫。返回 {ok, level, reason, risk}。

    硬规则（任何档位）：
      - 命令黑名单命中 → 硬拒（needs_confirm）
      - 路径参数越权（工作区+授权目录之外）→ 拒（needs_auth）
    档位规则（2026-11-06 zhp"该实现的实现"——此前 policy 只进日志不参与判定）：
      - ask（询问）：L2+（执行/外发/元能力）→ needs_confirm
      - strict（锁紧）：L1+（一切写入在内）→ needs_confirm
      - loose（自主）：仅上面两条硬规则
    拒绝文案带指引（向用户说明意图请求授权/请用户切档），授权卡挂起是 M2 下一刀。
    审计：拦截与放行都落 INFO 日志（FR-7 的雏形，M4 接 flow logs）。
    """
    args = args or {}
    risk = risk_of(name)
    policy = policy_of(instance_id)

    # 命令黑名单（任何档位）
    if name in _PATH_TOOLS or risk_of(name) == RISK_EXECUTE:
        cmd = str(args.get("command") or args.get("code") or "")
        if cmd:
            chk = check_command(cmd)
            if not chk["ok"]:
                logger.warning("[guard] %s 命令黑名单拦截：%s", name, cmd[:80])
                return {**chk, "risk": risk}

    # 档位门槛（M2 判定层）：ask 收紧到 L2+，strict 收紧到 L1+。元能力（L4）
    # 在 strict 下也要确认；外发（L3）在 ask 下确认——表达/通知工具被拦时
    # TA 无法再"开口请求授权"，所以 needs_confirm 文案同时给用户侧提示。
    _POLICY_FLOOR = {"ask": RISK_EXECUTE, "strict": RISK_WORKSPACE_WRITE}
    floor = _POLICY_FLOOR.get(policy)
    _exempt = (name in _SPEECH_ALWAYS or name in _LIFELINE
               or (policy == "ask" and name in _SPEECH_ASK_OK))
    if floor is not None and risk >= floor and not _exempt:
        # 已批准过同形调用 → 会话内直行（授权卡 allow/always_dir 写入）
        from infrastructure.security import auth_requests
        if auth_requests.is_session_allowed(instance_id, name, args):
            logger.info("[guard] pass %s（会话放行）policy=%s", name, policy)
            return {"ok": True, "level": "ok", "reason": "", "risk": risk}
        logger.warning("[guard] %s 档位门槛拦截 policy=%s risk=%d", name, policy, risk)
        pol_zh = {"ask": "询问", "strict": "锁紧"}.get(policy, policy)
        req = auth_requests.create(instance_id, name, args,
                                   f"档位门槛 policy={policy}", "needs_confirm")
        return {
            "ok": False, "level": "needs_confirm", "risk": risk,
            "auth_request_id": req["id"],
            "reason": (
                f"当前安全档位为「{pol_zh}模式」：此操作（{name}）需要对方确认后才能执行。"
                f"授权请求已发出（编号 {req['id']}），对方会在界面上看到授权卡——"
                "对方批准后你直接原样重试即可（无需再等）；或先向对方说明这一步的目的与影响。"
            ),
        }

    # 路径参数守卫（L1+ 且带路径参数）。schema 可给参数标 "x-role": "source"
    # （读取源，如 register_attachment 的 path=源图，真正落盘在引擎内部
    # attachments/）——loose 档跳过（自主档连读源都弹卡=12-08 实案连环弹）；
    # ask/strict 保持拦（收紧档连读也要过目）。
    if risk >= RISK_WORKSPACE_WRITE:
        _props = {}
        if schema:
            try:
                _fn = schema.get("function") or {}
                _params = (_fn.get("parameters") if _fn else None) or schema.get("parameters") or {}
                _props = _params.get("properties") or {}
            except Exception:
                _props = {}
        for key in (() if name in _SELF_RESOLVED_PATH_TOOLS else _PATH_ARG_KEYS):
            v = args.get(key)
            if not v:
                continue
            if (policy == "loose"
                    and isinstance(_props.get(key), dict)
                    and _props[key].get("x-role") == "source"):
                continue
            chk = check_path_write(str(v), instance_id)
            if not chk["ok"]:
                logger.warning("[guard] %s 路径守卫拦截 %s=%s（%s）",
                               name, key, str(v)[:80], chk["level"])
                return {**chk, "risk": risk}

    logger.info("[guard] pass %s risk=%d policy=%s", name, risk, policy)
    return {"ok": True, "level": "ok", "reason": "", "risk": risk}
