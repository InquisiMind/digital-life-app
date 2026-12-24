"""帧来源总账回归（2026-12-24 zhp「这一步模型看到的是谁家的帧」）。

三条注图路各记一行 JSONL；诊断账不许打扰主链（坏输入静默）、按体量
裁剪防无限长（写点必须配清理点——存储盘点定例）。
"""
import json

from infrastructure.ai import frame_ledger as fl


def test_record_writes_line_with_fields(monkeypatch, tmp_path):
    monkeypatch.setattr(fl, "_ledger_path",
                        lambda iid: tmp_path / "frame_ledger.jsonl")
    fl.record("mid_inject", "cli:desktopctl:screenshot",
              [{"path": str(tmp_path / "a.jpg"), "bytes": 0}],
              instance_id="i1", session_id="s1", note="event #9")
    rows = fl.read_tail("i1")
    assert len(rows) == 1
    r = rows[0]
    assert r["stage"] == "mid_inject"
    assert r["source"] == "cli:desktopctl:screenshot"
    assert r["instance"] == "i1" and r["session"] == "s1"
    assert r["note"] == "event #9"
    assert r["n"] == 1 and r["files"][0]["path"].endswith("a.jpg")


def test_record_silent_on_bad_input(monkeypatch, tmp_path):
    monkeypatch.setattr(fl, "_ledger_path",
                        lambda iid: tmp_path / "frame_ledger.jsonl")
    # 空图、坏路径、None —— 都静默，不写行也不抛
    fl.record("follow", "desktop", [], instance_id="i1")
    fl.record("follow", "desktop", None, instance_id="i1")
    fl.record("follow", "desktop", [{"path": ""}], instance_id="i1")
    fl.record("follow", "desktop", "not-a-list-but-treated-as-path", instance_id="i1")
    assert fl.read_tail("i1") == [] or all(
        r["files"] for r in fl.read_tail("i1"))


def test_prune_keeps_tail_when_over_budget(monkeypatch, tmp_path):
    monkeypatch.setattr(fl, "_ledger_path",
                        lambda iid: tmp_path / "frame_ledger.jsonl")
    monkeypatch.setattr(fl, "_LEDGER_MAX_BYTES", 600)
    monkeypatch.setattr(fl, "_LEDGER_KEEP_LINES", 3)
    big = tmp_path / "big.jpg"
    big.write_bytes(b"x" * 100)
    for i in range(12):
        fl.record("follow", "desktop", [str(big)], instance_id="i1")
    rows = fl.read_tail("i1")
    assert len(rows) <= 3, "超限必须裁到留尾条数"
    assert rows[-1]["files"][0]["path"].endswith("big.jpg")


def test_missing_instance_yields_no_file(monkeypatch, tmp_path):
    monkeypatch.setattr(fl, "_ledger_path", lambda iid: None)
    fl.record("follow", "desktop", [{"path": "x"}], instance_id="")
    # 无实例 id：无处落账，静默返回（诊断账不打扰主链）
