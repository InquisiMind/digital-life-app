"""budget_soft_warning 提醒语义锁（tests/test_budget_soft_warning_semantics.py）。

2026-12-08 zhp 批 3/3：提醒从「收尾休息」改为「阶段性总结再继续」——
想要的是不要停，而是有意识地总结一下当前情况。模板只写：
  - note 教模型用 record_thought(tag="stage_summary") 写阶段快照
    （该 tag 会被 T-w 阶段纪要直接采用，见 test_wake_digest_fold.py）；
  - 不得再引导收尾/休息/拆任务下次做（硬截断机制才管休息，
    软提醒只管总结）。
"""

from __future__ import annotations

from pathlib import Path

import yaml


def _warning() -> dict:
    root = Path(__file__).resolve().parent.parent
    data = yaml.safe_load((root / "config" / "event_types.yaml").read_text(encoding="utf-8"))
    return data["event_types"]["budget_soft_warning"]


def test_note_teaches_stage_summary_then_continue():
    note = _warning()["note"]
    assert "record_thought" in note and "stage_summary" in note, "教模型写可被纪要直用的阶段快照"
    assert "不要停" in note, "核心语义：总结之后继续，不停"


def test_note_no_longer_tells_to_rest():
    note = _warning()["note"]
    for banned in ("收尾休息", "下次苏醒再做", "收尾"):
        assert banned not in note, f"软提醒不再引导休息（旧语义残留：{banned}）"


def test_display_name_reflects_new_semantics():
    w = _warning()
    assert w["display_name"] == "阶段总结提醒"
    assert "休息" not in w["trigger_description"], "触发描述也不再把休息当出口"


if __name__ == "__main__":
    import pytest

    pytest.main([__file__, "-v"])
