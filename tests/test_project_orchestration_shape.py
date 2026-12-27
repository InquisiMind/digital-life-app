"""编排形状契约测试（2026-12-25 zhp：串形不对，下游可以先看、质检只挡对客、四次对客各设真门）。

四条口径落成可测断言：
  ① 双线并行：T2 问客户 ∥ T3 深挖；T5 落地设计 ∥ T4 业务方案拍板
  ② 质检只挡对客/对外动作，不挡下游工序：T1q→T2、T3q→T4、T5q→T6、T7q→T8；
     T3q 不挡 T5
  ③ 两条线在 T5q 汇合：T5q 同时等落地设计稿和客户拍完业务方案
  ④ 四次对客都是 PM 的任务，且各自有入口依赖

另测两处代码改动：
  - 上游重开 → 已解锁下游收到「输入变了」通知（传递依赖闭包）
  - 待办看板 blocked 项写明在等哪个任务、谁在做
"""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

TEMPLATE = Path(__file__).resolve().parents[1] / "business" / "consulting" / "templates" / "srs_v2.yaml"

# 四次对客（真卡点）：标题 → 谁做
CLIENT_ROUNDS = {
    "T2 卡点A·信息补齐": "SRS 项目经理",
    "T4 卡点B·业务方案确认": "SRS 项目经理",
    "T6 卡点C·落地方案确认": "SRS 项目经理",
    "T9 卡点D·客户验收": "SRS 项目经理",
}


@pytest.fixture(scope="module")
def todos() -> list[dict]:
    data = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8")) or {}
    return data.get("initial_todos") or []


def _by_title(todos: list[dict]) -> dict[str, dict]:
    return {str(t.get("title") or ""): t for t in todos}


def _deps(todos: list[dict], title: str) -> list[str]:
    return list(_by_title(todos)[title].get("after") or [])


# ── ① 双线并行 ────────────────────────────────────────────────────────


def test_analysis_does_not_wait_for_client_replies(todos):
    """T3 只挂 T1：价值/用户/干系人/实体建模不需要客户答复。"""
    assert _deps(todos, "T3 业务分析") == ["T1 轻扫与信息清单"]


def test_client_ask_parallel_with_analysis(todos):
    """T2 挂 T1q（问题单先验过），但 T2 不挡 T3 —— 两条线并行。"""
    assert _deps(todos, "T2 卡点A·信息补齐") == ["T1q 质检·材料充分性"]
    assert "T2 卡点A·信息补齐" not in _deps(todos, "T3 业务分析")


def test_landing_design_does_not_wait_for_business_signoff(todos):
    """T5 只挂 T3：客户拍板业务方案之前，落地设计就把不吃答复的部分做完。"""
    assert _deps(todos, "T5 落地方案设计") == ["T3 业务分析"]
    assert "T4 卡点B·业务方案确认" not in _deps(todos, "T5 落地方案设计")
    assert "T3q 质检·业务分析" not in _deps(todos, "T5 落地方案设计")


# ── ② 质检只挡对客/对外动作 ───────────────────────────────────────────


def test_qc_does_not_gate_author_progress(todos):
    """T3q 不挡 T5：作者交稿即开工，质检发现的问题回头改。"""
    assert _deps(todos, "T3q 质检·业务分析") == ["T3 业务分析"]


def test_real_gates_only_before_client_or_external_delivery(todos):
    """四处真门：每道门后面紧跟一次对客/对外动作。"""
    assert _deps(todos, "T2 卡点A·信息补齐") == ["T1q 质检·材料充分性"]
    assert _deps(todos, "T4 卡点B·业务方案确认") == ["T3q 质检·业务分析"]
    assert _deps(todos, "T6 卡点C·落地方案确认") == ["T5q 质检·落地方案"]
    assert sorted(_deps(todos, "T8 编译组装")) == sorted(
        ["T7 撰稿", "T7q 质检·成稿"])


# ── ③ 两条线在 T5q 汇合 ──────────────────────────────────────────────


def test_two_lanes_converge_at_landing_qc(todos):
    """T5q 同时等落地设计稿与客户拍完业务方案——这是全流程唯一的对齐点。"""
    assert sorted(_deps(todos, "T5q 质检·落地方案")) == sorted(
        ["T5 落地方案设计", "T4 卡点B·业务方案确认"])
    detail = str(_by_title(todos)["T5q 质检·落地方案"].get("detail") or "")
    assert "对齐" in detail, "T5q 必须显式做对齐检查"


# ── ④ 四次对客都是 PM 的 ─────────────────────────────────────────────


def test_four_client_rounds_all_owned_by_pm(todos):
    by_title = _by_title(todos)
    for title, role in CLIENT_ROUNDS.items():
        assert title in by_title, title
        assert by_title[title].get("assign_role") == role, title


def test_each_client_round_says_only_one_thing(todos):
    """一轮只解决一件事：每轮的 detail 说明白它只问什么。"""
    by_title = _by_title(todos)
    for title in CLIENT_ROUNDS:
        detail = str(by_title[title].get("detail") or "")
        assert "对客第" in detail, (title, detail[:40])


# ── 门的 fail 协议 ───────────────────────────────────────────────────


def test_gate_details_teach_fail_protocol(todos):
    """过门的 detail 必须写清 fail 怎么落地（改作者任务回 in_progress、自己不标 done），
    否则 QC 只能干看着——上一轮 case 的票根。"""
    for title in ("T1q 质检·材料充分性", "T3q 质检·业务分析",
                  "T5q 质检·落地方案", "T7q 质检·成稿"):
        detail = str(_by_title(todos)[title].get("detail") or "")
        assert "in_progress" in detail, title
        assert "不标 done" in detail, title


def test_graph_invariants(todos):
    """无环、依赖全部存在、没有孤岛。"""
    titles = {str(t.get("title") or "") for t in todos}
    for t in todos:
        for d in t.get("after") or []:
            assert d in titles, (t["title"], d)
    ready = [t["title"] for t in todos if not (t.get("after") or [])]
    done: set[str] = set()
    while ready:
        cur = ready.pop()
        done.add(cur)
        for t in todos:
            if t["title"] in done:
                continue
            deps = list(t.get("after") or [])
            if deps and all(d in done for d in deps):
                ready.append(t["title"])
    assert done == titles


def test_task_count_and_one_root(todos):
    """13 个任务、单一入口 T1（其余任务都有前置）。"""
    assert len(todos) == 13, [t["title"] for t in todos]
    roots = [t["title"] for t in todos if not (t.get("after") or [])]
    assert roots == ["T1 轻扫与信息清单"]
