"""合取定位的纯函数用例（12-10 zhp 定调：定位不许靠单一元素，条件要清晰稳定）。"""

from wechat_perception.cv_provider import AnchorCandidate, conjunctive_pick

CONDS = [("文字", lambda c: "搜索" in c.meta.get("text", "")),
         ("白框", lambda c: c.meta.get("white", False)),
         ("右邻", lambda c: c.meta.get("plus", False))]


def _cand(**meta) -> AnchorCandidate:
    return AnchorCandidate(box=(10.0, 10.0, 60.0, 24.0), meta=meta)


def test_two_conditions_accept_and_return_verdicts():
    cand, verdicts = conjunctive_pick([_cand(text="搜索", white=True, plus=False)], CONDS, require=2)
    assert verdicts == {"文字": True, "白框": True, "右邻": False}
    assert cand.box == (10.0, 10.0, 60.0, 24.0)


def test_single_condition_refused():
    """只有文字命中（灰底、无邻居）——正是 12-10 用户点破的假阳性形态，必须拒绝。"""
    assert conjunctive_pick([_cand(text="搜索")], CONDS, require=2) is None


def test_first_passing_candidate_wins():
    a, b = _cand(text="搜索"), _cand(text="搜索", white=True)
    cand, _ = conjunctive_pick([a, b], CONDS, require=2)
    assert cand is b


def test_all_refused_returns_none():
    assert conjunctive_pick([_cand(text="搜索", white=False, plus=False)], CONDS, require=2) is None
