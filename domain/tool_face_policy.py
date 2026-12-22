"""工具面注意力分层（2026-12-01 zhp 任务5 拍板）。

domain.tool_visibility.assemble 回答"能不能用"（授权面）；本模块在其上
切第二个维度："这场唤醒看得见完整定义吗"（注意力面）：

  - 常驻核心 CORE   ：每场唤醒都可能用到的生命线，全 schema。
  - 动态层          ：近 7 天用过 ≥2 次的高频，全 schema，封顶 DYNAMIC_MAX。
  - 低频索引        ：其余授权工具只在唤醒消息的索引块里留一行
                      （名字+一句话）；要用先 tool_more 拉全 schema——
                      拉进来即授予（tool_visibility.grant_wake），
                      本醒持续有效（注意力面只增不减，保前缀缓存）。

授权与场景出口零新代码：场景工具集（如飞书全接管）走既有
grant_wake(source="scenario:*") → 通行证池 ⊂ 动态层即自动装全 schema。

注入语义与近期经历一致（zhp）：每次新唤醒重新计算注入，同醒去重——
索引块只进唤醒消息一次（agent 每 wake 新建，旗标随实例天然复位）；
tool_more 授予后该工具从索引自然消失，状态本身就是去重。

52 工具实测账本（2026-12-01 wake_2082，10 轮 13 次调用）：工具 schema 占
prompt 31%，54 个工具实际每醒只用 3-6 个——分层把固定面压到常驻+动态
≈20 个，索引块一行 ≈25 字符替一整个 schema ≈300 token。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable

# 常驻核心：每场唤醒都可能用到的生命线（名字是稳定契约，改动要走评审）。
# 2026-12-01 zhp 校准：全历史分派 ≥40 次的基座工具一律常驻（terminal 3245/
# computer 族 890/mcp ddg 361…），场景起伏交给动态层，别把熟手放低频。
# 业务工具（app_*）不进基座清单——走 durable grant 授权机制（分层纪律）。
# 门口 tool_more 必须常驻——索引层的唯一出口。
DEFAULT_CORE_TOOLS = frozenset(
    {
        # 嘴与躯体节律
        "send_message",
        "rest",
        # 待办账本（zhp：以待办为中心做事）
        "todo",
        "todo_note",
        "todo_plan",
        # 认知记忆
        "recall_memory",
        "add_cognition",
        "update_cognition",
        "record_thought",
        # 感知与环境
        "sense_schedule",
        "sense_todos",
        "sense_file",
        "sense_image",
        "sense_status",
        "sense_event_detail",
        "get_latest_input",
        # 电脑操作族（2026-12-21 老七件套退役 → desktopctl 模块工具，走
        # toolset="mcp" 进场；常驻清单与 mcp 组交集自动生效）
        "mcp_desktopctl_screenshot",
        "mcp_desktopctl_click",
        "mcp_desktopctl_type",
        "mcp_desktopctl_key",
        "mcp_desktopctl_scroll",
        "mcp_desktopctl_list_windows",
        "mcp_desktopctl_activate_window",
        # 查资料（MCP ddg 361 次 + SearXNG 聚合版 web_search，2026-12-01 接入）
        "mcp_ddg_search",
        "mcp_ddg_fetch",
        "web_search",
        # 静默值守（62 次）与附件登记（50 次）
        "set_silent_period",
        "register_attachment",
        # 产出与执行（terminal 3245 次=全工具第一，干活的手脚必须常驻——
        # 2026-12-01 zhp 复核纠偏；曾误判低频，模型接续干活首轮就 tool_more 拉 terminal）
        "terminal",
        "write_file",
        "execute_code",
        # 方法论复用
        "skill_view",
        # 低频索引的门口
        "tool_more",
    }
)

# 动态层封顶：高频晋升 + 通行证之外不再扩（防面再次膨胀回 52）。
DYNAMIC_MAX = 12
# 高频判据：近 N 天用过 ≥ M 次（"最近需要"的度量，zhp 拍板）。
RECENT_DAYS = 7
RECENT_MIN_CALLS = 2
# 单工具留存调用记录上限（滚动窗口内足够，防文件增长）。
_USAGE_KEEP = 50


def usage_path(data_dir: Path) -> Path:
    return Path(data_dir) / "tool_usage.json"


def load_usage(data_dir: Path) -> dict[str, list[str]]:
    """读用量账本 {"tool": [iso_ts, ...]}。坏档/缺档返回空——账本是优化
    信号不是事实源，读失败降级为"无高频"，面退回纯核心，不阻断唤醒。"""
    p = usage_path(data_dir)
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        return {str(k): [str(t) for t in v] for k, v in raw.items() if isinstance(v, list)}
    except Exception:
        return {}


def note_usage(data_dir: Path, name: str, now: datetime | None = None) -> None:
    """分派即记账（想用本身就是需求信号，成败不区分）。best-effort：
    记账失败不影响本次调用结果。"""
    try:
        p = usage_path(data_dir)
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            raw = {}
        calls = [str(t) for t in raw.get(name, []) if isinstance(t, str)]
        calls.append((now or datetime.now()).isoformat(timespec="seconds"))
        raw[name] = calls[-_USAGE_KEEP:]
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _recent_in_window(
    face: set[str],
    usage: dict[str, list[str]],
    now: datetime,
) -> dict[str, datetime]:
    """窗口内 ≥RECENT_MIN_CALLS 的工具 → {name: 最近一次时间}（排序用）。"""
    floor = now - timedelta(days=RECENT_DAYS)
    recent: dict[str, datetime] = {}
    for name, calls in usage.items():
        if name not in face:
            continue
        times = []
        for t in calls:
            try:
                d = datetime.fromisoformat(t)
            except ValueError:
                continue
            if d >= floor:
                times.append(d)
        if len(times) >= RECENT_MIN_CALLS:
            recent[name] = max(times)
    return recent


def split_attention(
    face_names: Iterable[str],
    usage: dict[str, list[str]] | None = None,
    core: Iterable[str] | None = None,
    granted: Iterable[str] | None = None,
    now: datetime | None = None,
) -> tuple[set[str], set[str]]:
    """注意力面切分：返回 (full_schema, index_only)。

    - full：常驻核心 ∪ 通行证池（tool_more/场景/预览授予，授权面内）
      ∪ 近期高频（封顶 DYNAMIC_MAX，按最近一次使用时间就近晋升）。
    - index：授权面内其余工具，只在索引块留名字。
    """
    face = set(face_names)
    if not face:
        return set(), set()
    now = now or datetime.now()
    core_eff = (set(core) if core is not None else set(DEFAULT_CORE_TOOLS)) & face
    granted_eff = set(granted or ()) & face
    rest = face - core_eff - granted_eff
    recent = _recent_in_window(rest, usage or {}, now)
    promoted = {
        name
        for name, _ in sorted(recent.items(), key=lambda kv: kv[1], reverse=True)[:DYNAMIC_MAX]
    }
    return core_eff | granted_eff | promoted, rest - promoted
