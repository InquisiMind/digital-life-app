"""MCP 工具桥 — 把 MCP Server 的工具注册进本平台工具注册表。

加载时机：agent 工具装载期（agent._ensure_tools 的模块清单里含本模块）。
对本机 local.yaml 里每个 mcp.servers 条目：
  1. 连接 server 枚举工具（失败仅告警跳过——server 挂了不拖垮整个 agent）；
  2. 每个工具注册为 mcp_<server>_<tool>（toolset="mcp"，异步），
     schema 由 MCP inputSchema 映射为 OpenAI parameters；
  3. 工具面（def app.yaml tools 列表）按名引用即可配给任意角色——
     未配置对应 server 时名字自动不出现（get_definitions 跳过）。

注册是幂等的（registry.register 覆盖同名），多实例/多 worker 重复加载安全。

配置变了之后（管理面保存、装模块）：收到请求的那个进程调 reload_mcp_tools 整体重载；
别的执行进程各有一份注册表，由 sync_mcp_tools 在每拍唤醒前对账，只动有变化的 server。
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

logger = logging.getLogger("digital_life.mcp_tools")

registry = None  # import 时注入（见 _ensure_registry）

_loaded_servers: dict[str, dict[str, Any]] = {}
"""装进注册表的 server 和当时的配置。对账（sync_mcp_tools）拿它比出谁是新的、谁改过。"""
_failed_servers: dict[str, dict[str, Any]] = {}
"""枚举失败过的 server 和当时的配置：同一份配置不每拍重试，隔一会儿再试。"""
_fail_streak: dict[str, int] = {}
"""连续失败了几次，决定隔多久再试。"""
_failed_at: dict[str, float] = {}
"""上次失败的时刻（monotonic）。"""
_server_tools: dict[str, set[str]] = {}
"""每个 server 注册出来的工具名。server 从配置里删掉时只注销这些。"""
_local_stamp: tuple | None = None
"""上次对账时 local.yaml 的文件印记。文件又变过（比如管理面再保存了一次），失败的马上重试。"""
_sync_lock = threading.Lock()
_RETRY_FIRST_S = 60.0
_RETRY_MAX_S = 300.0
"""失败后先隔 1 分钟再试，连着失败就翻倍，最长 5 分钟一次。"""
_now = time.monotonic
"""读时钟的口子（测试里替掉）。"""


def _ensure_registry():
    global registry
    if registry is None:
        from interfaces.tools.registry import registry as _r

        registry = _r
    return registry


def _openai_schema(tool: dict) -> dict:
    """MCP inputSchema（JSON Schema）→ OpenAI function schema（扁平形态）。

    tool["_note"] 非空时以 [使用注意] 后缀附加且保证不被截断——server 自带
    描述可能超长被截（reader 最长 1804 字符）甚至主动推荐有坑的用法
    （如"用 local_key 下载"），平台侧补注纠偏。
    """
    params = tool.get("inputSchema") or {"type": "object", "properties": {}}
    if not isinstance(params, dict) or params.get("type") != "object":
        params = {"type": "object", "properties": {}, **(
            {"required": params["required"]} if isinstance(params, dict) and params.get("required") else {})}
    base = tool.get("description") or f"MCP tool {tool['name']}"
    note = tool.get("_note") or ""
    suffix = f"\n[使用注意] {note}" if note else ""
    description = (base[:max(200, 800 - len(suffix))] + suffix)[:800]
    return {
        "name": tool["_reg_name"],
        "description": description,
        "parameters": {
            "type": "object",
            "properties": params.get("properties") or {},
            **({"required": params["required"]} if params.get("required") else {}),
        },
    }


def _make_handler(server: str, tool: str):
    async def _handler(args: dict, **_) -> str:
        from infrastructure import mcp_client

        # 调用者身份随调用转发（FR-046，006 小镇沙盒）——与发言工具的发送者
        # 标注同模式：引擎从实例上下文取，模型不填写。无上下文则不带头。
        try:
            from infrastructure.config import current_instance_id

            caller = current_instance_id()
        except Exception:  # noqa: BLE001 — 身份缺失不拦工具，server 侧自行兜底
            caller = ""
        return await mcp_client.call_server_tool(
            server, tool, args or {}, caller=caller)
    return _handler


def register_server(server: str, exclude: frozenset[str] = frozenset(),
                    instance_hidden: bool = False,
                    service_only: bool = False,
                    description_notes: dict[str, str] | None = None,
                    open_via: str | None = None) -> int:
    """枚举并注册某 MCP server 的全部工具。返回注册数；失败抛异常。

    exclude：按裸名排除（如 dongjian_auth 这类"授权引导"工具——授权失败时
    业务工具结果自带 authorizationUrl，自愈不需要它， agent 面上不出现）。
    instance_hidden：服务型专属 server——实例默认面排除（工具可见性引擎旗标）。
    service_only：岗位授予制 server——从一切默认面排除，显式授予才可见
    （服务侧发放走岗位面清单，见业务层 tool_face）。
    description_notes：裸工具名 → [使用注意] 补注，附加到描述末尾且保证可见
    （local.yaml mcp.servers 段 description_notes 键）。
    open_via：开门工具的裸名（如 <服务名>_<工具名> 里的工具名）——"工具组"形态：只有开门工具
    进默认面，本服务其余工具一律授予制（service_only）；开门工具调通并返回
    preview=true 时，经 V6 条件暴露（reveals_tools_on）放出其余工具，本场唤醒内
    可用。开门工具不在本服务的工具清单里时，按没配 open_via 处理并告警。
    """
    from infrastructure import mcp_client
    from interfaces.tools.async_utils import run_async

    reg = _ensure_registry()
    # 走平台唯一 sync→async 桥：master/worker 常驻循环内也能安全枚举
    tools = run_async(mcp_client.list_server_tools(server), timeout=60.0)
    kept = [t for t in tools if t.get("name") not in exclude]
    opener_reg = ""
    if open_via:
        opener_reg = mcp_client.sanitize_tool_name(server, open_via)
        if not any(mcp_client.sanitize_tool_name(server, t["name"]) == opener_reg for t in kept):
            logger.warning("MCP server %s: open_via %r not in tool list, ignored", server, open_via)
            opener_reg = ""
    grouped = [t for t in kept
               if opener_reg and mcp_client.sanitize_tool_name(server, t["name"]) != opener_reg]
    group_names = tuple(mcp_client.sanitize_tool_name(server, t["name"]) for t in grouped)
    count = 0
    names: set[str] = set()
    for t in kept:
        entry = {**t, "_reg_name": mcp_client.sanitize_tool_name(server, t["name"]),
                 "_note": (description_notes or {}).get(t.get("name") or "", "")}
        is_opener = bool(opener_reg) and entry["_reg_name"] == opener_reg
        reg.register(
            name=entry["_reg_name"],
            toolset="mcp",
            schema=_openai_schema(entry),
            handler=_make_handler(server, t["name"]),
            check_fn=lambda s=server: mcp_client._server_cfg(s) is not None,
            is_async=True,
            emoji="🔌",
            max_result_size_chars=16_000,
            instance_hidden=instance_hidden,
            # 服务级 service_only 之外：工具组里除开门工具外一律授予制
            service_only=service_only or (bool(opener_reg) and not is_opener),
            reveals_tools_on=group_names if is_opener else None,
        )
        names.add(entry["_reg_name"])
        count += 1
    _server_tools[server] = names
    logger.info("MCP tools registered server=%s tools=%d open_via=%s",
                server, count, opener_reg or "-")
    return count


def _register_configured_server(server: str, cfg: dict[str, Any]) -> int:
    """按一条 local.yaml mcp.servers 配置注册一个 server（导入期、热载、对账共用）。"""
    exclude = frozenset(str(x).strip() for x in (cfg.get("exclude_tools") or []))
    notes = {str(k): str(v) for k, v in (cfg.get("description_notes") or {}).items()}
    count = register_server(
        server, exclude=exclude,
        instance_hidden=bool(cfg.get("instance_hidden")),
        service_only=bool(cfg.get("service_only")),
        description_notes=notes or None,
        open_via=str(cfg.get("open_via") or "").strip() or None)
    _loaded_servers[server] = dict(cfg)
    _forget_failure(server)
    return count


def _note_failed(server: str, cfg: dict[str, Any]) -> None:
    """记一次枚举失败：留着配置、连败次数和时刻，对账时据此决定隔多久再试。"""
    _failed_servers[server] = cfg
    _fail_streak[server] = _fail_streak.get(server, 0) + 1
    _failed_at[server] = _now()


def _forget_failure(server: str) -> None:
    _failed_servers.pop(server, None)
    _fail_streak.pop(server, None)
    _failed_at.pop(server, None)


def _retry_delay(streak: int) -> float:
    return min(_RETRY_FIRST_S * 2 ** (max(streak, 1) - 1), _RETRY_MAX_S)


def _deregister_server(server: str) -> int:
    """注销一个 server 注册出来的工具，并对清它的记账。"""
    reg = _ensure_registry()
    names = _server_tools.pop(server, ())
    for name in names:
        try:
            reg.deregister(name)
        except Exception:  # noqa: BLE001 — 已不在表中也算清干净
            pass
    _loaded_servers.pop(server, None)
    _forget_failure(server)
    return len(names)


def reload_mcp_tools() -> dict[str, Any]:
    """注销全部 mcp_ 工具后按当前 local.yaml 重新枚举（管理面保存后，在收到请求的进程里调）。

    别的执行进程各有一份注册表，由 sync_mcp_tools 在下一拍唤醒前对齐。
    返回 {"tools": N, "failed": [server...]}。
    """
    from infrastructure import mcp_client

    with _sync_lock:
        reg = _ensure_registry()
        for name in list(reg.get_all_tool_names()):
            if name.startswith("mcp_"):
                try:
                    reg.deregister(name)
                except Exception:  # noqa: BLE001 — 已不在表中也算清干净
                    pass
        _loaded_servers.clear()
        _failed_servers.clear()
        _fail_streak.clear()
        _failed_at.clear()
        _server_tools.clear()
        loaded = 0
        failed: list[str] = []
        for server in mcp_client.mcp_servers_config():
            cfg_v = mcp_client._server_cfg(server)
            if cfg_v is None:
                continue
            try:
                loaded += _register_configured_server(server, cfg_v)
            except Exception as exc:  # noqa: BLE001 — 单 server 失败不拦其余
                failed.append(server)
                _note_failed(server, cfg_v)
                logger.warning("MCP reload server %s failed: %s", server, exc)
        logger.info("MCP tools reloaded: tools=%d failed=%s", loaded, failed)
        return {"tools": loaded, "failed": failed}


def sync_mcp_tools() -> bool:
    """让注册表里的 mcp_ 工具和 local.yaml 现在写的保持一致，只动有变化的 server。

    引擎是「主进程 + 每个实例一个执行进程」，工具注册表每个进程各一份：管理面保存、装模块
    改的是 local.yaml，热载只改了收到请求的那个进程。执行进程每拍唤醒前调这里对账：
    新加的、改过的 server 重新枚举；从配置里删掉的 server 注销工具；没动的一个都不碰，
    不重连。枚举失败的 server 记一笔，同一份配置不每拍重试：隔一分钟再试，连着失败就
    一次比一次稀（最长五分钟），文件再变过马上重试——模块比引擎起得慢、中途停过一会儿，
    都能自己跟上来，不用人去重启实例。
    返回注册表动没动。
    """
    global _local_stamp
    from infrastructure import mcp_client

    with _sync_lock:
        stamp = _stamp_local_yaml()
        retry_failed = stamp != _local_stamp
        _local_stamp = stamp
        now = _now()
        current: dict[str, dict[str, Any]] = {}
        for server in mcp_client.mcp_servers_config():
            cfg = mcp_client._server_cfg(server)
            if cfg is not None:
                current[server] = cfg
        reg = _ensure_registry()
        touched = False
        failed: list[str] = []
        for server, cfg in current.items():
            if _loaded_servers.get(server) == cfg:
                continue
            failed_at = _failed_at.get(server)
            if (_failed_servers.get(server) == cfg and not retry_failed and failed_at is not None
                    and now - failed_at < _retry_delay(_fail_streak.get(server, 1))):
                continue
            before = set(_server_tools.get(server, ()))
            try:
                _register_configured_server(server, cfg)
            except Exception as exc:  # noqa: BLE001 — 单 server 失败不拦其余
                _note_failed(server, cfg)
                failed.append(server)
                logger.warning("MCP sync server %s failed: %s", server, exc)
                continue
            for name in before - _server_tools[server]:  # server 改过之后不再提供的工具
                try:
                    reg.deregister(name)
                except Exception:  # noqa: BLE001 — 已不在表中也算清干净
                    pass
            touched = True
        for server in [s for s in _loaded_servers if s not in current]:
            if _deregister_server(server):
                touched = True
        for server in [s for s in _failed_servers if s not in current]:
            _forget_failure(server)
        if touched or failed:
            logger.info("MCP tools synced: servers=%s failed=%s", sorted(current), failed)
        return bool(touched)


def _stamp_local_yaml() -> tuple | None:
    try:
        from infrastructure.config import get_project_root

        st = (get_project_root() / "config" / "local.yaml").stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size, st.st_ino)


try:
    from infrastructure import mcp_client as _mcp_client

    for _server in _mcp_client.mcp_servers_config():
        _cfg_v = _mcp_client._server_cfg(_server)
        if _cfg_v is None:
            continue  # 配置不完整（缺 url/command/key 位）——静默跳过
        try:
            _register_configured_server(_server, _cfg_v)
        except Exception as exc:  # noqa: BLE001 — 单 server 失败不拖垮工具装载
            logger.warning("MCP server %s tool listing failed: %s",
                           _server, exc)
except Exception:  # noqa: BLE001
    logger.warning("MCP tools module init failed", exc_info=True)
