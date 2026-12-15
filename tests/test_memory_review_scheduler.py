"""记忆回顾从「每醒一次重跑」改成「定时回顾已安静的 session」（2026-12-11 zhp）。

实锤（`tx_perception_signal_1211_1656_8a2d5d`）：一轮 9 次唤醒派出 9 个巩固
worker 同时跑同一个 session（唤醒尾每醒一次都派发，彼此不知道对方在跑）；
每段在调模型前查「写过没有」→ 9 个都看到没写 → 同一段被 4~7 个 worker
重复生成，写库 INSERT OR REPLACE 只留一份 → 白跑约 31 次生成；串行闸把 9
路压成 1 路后排队的是 4~5 倍重复活 → 尾巴 46 分钟、17.5 万 token、末尾 11 次 429。

定调（zhp 原话）：
  · 「确实不应该重复跑这件事……它不需要那么及时，可能每半个小时或每多长时间，
     对之前的某个节点已经完全确定下来的 session 做一次回顾就好了」；
  · 「跑的时候那几个 prompt 咱就是可以合并的，包括抽象，包括整理之类的内容」；
  · 「它的上下文是 400 字吗？我倒不必吧，它跟压缩是一样的……全量的也无所谓，
     session 太大的话分成几段去做也行」。

契约（本测试守卫）：
  1. 候选 = 已 ended、安静超过 QUIET、LOOKBACK 内、水位未覆盖的 session；
  2. 水位：回顾成功后同 ended_at 不再进候选；ended_at 前进（续接再收尾）重新进；
  3. 单飞：上一轮扫描未跑完，这一拍直接返回 0；worker 就地跑（不再起野线程）；
  4. 失败不记水位：某段 429 → review_session 返回 False，下轮扫描仍在候选；
  5. 合并协议：===笔记=== 分隔行缺失 → 整段判失败（两样都不写）；
     笔记「不需要记」→ 只有叙事行；cognition 笔记 → 叙事 + 认知 chunk 各一；
  6. 段超长（> 8000 字）走分块 map-reduce，每步都经串行闸。
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import pytest


# ── 夹具：临时实例库（memory_layers + memory_vectors + state.db）──────────


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    instance_dir = tmp_path / "apps" / "inst-review"
    (instance_dir / "data" / "memories").mkdir(parents=True)

    import infrastructure.config as cfg

    monkeypatch.setenv("DIGITAL_LIFE_INSTANCE_ID", "inst-review")
    monkeypatch.setattr(cfg, "get_instance_dir", lambda iid=None: instance_dir)

    import domain.memory.memory.recall.vector as vec
    from domain.memory.memory.summaries import consolidation_runtime as cons

    # 不打真嵌入
    monkeypatch.setattr(
        vec, "_embed_single", lambda text: [0.1, 0.2, 0.3] if (text or "").strip() else None
    )
    monkeypatch.setattr(vec, "_embed_texts", lambda texts: [[0.1, 0.2, 0.3] for _ in texts])
    # 默认 LLM：返回空数组（认知裁判「没结论」），避免真调用
    monkeypatch.setattr(cons, "_llm_call_hook", _fake_judge_llm)
    monkeypatch.setattr(cons, "_on_session_end_hook", lambda session_id, digest: None)
    monkeypatch.setattr(cons, "_index_digest_to_vectors", lambda *a, **k: None)

    # 扫描用的 SessionDB() 无参构造 → 指向本夹具的 state.db（不是真实实例库）
    import infrastructure.ai.session_db as session_db_mod

    state_path = tmp_path / "state.db"
    monkeypatch.setattr(session_db_mod, "get_runtime_state_db_path", lambda: state_path)

    # 回顾起始线：本夹具里的 session 都是「过去结束」的，预置成不设线（=从无穷早开始）；
    # 冷启动语义单独由 test_cold_start_does_not_replay_history 守。
    monkeypatch.setenv("MEMORY_REVIEW_FLOOR_TS", "0")

    # 记忆库此刻就要建出来（worker 直接 sqlite.connect，不负责建表）
    cons._get_db().close()

    return {
        "cons": cons,
        "vec": vec,
        "tmp_path": tmp_path,
        "layers": instance_dir / "data" / "memories" / "memory_layers.db",
        "vectors": instance_dir / "data" / "memories" / "memory_vectors.db",
        "state": state_path,
    }


def _fake_judge_llm(prompt: str, *, timeout: float = 60, **_) -> str:
    """认知裁判的假回答（JSON 数组，空=全部 neutral）。"""
    return "[]"


def _make_session(store: dict[str, Any], session_id: str, *, ended_at: float | None,
                  segment: int = 0) -> Any:
    """建一个会话：有信息量的段（≥30s、≥3 次工具调用、助手说过话）。"""
    from infrastructure.ai.session_db import SessionDB

    sdb = SessionDB(store["state"])
    sdb.create_session(session_id, source="test")
    sdb.advance_segment(session_id)   # 段号 1 是本 wake 的工作段（0 是开场空段）
    first = sdb.append_message(session_id, "user", content="帮我把周报整理一下")
    sdb.append_message(
        session_id, "assistant", content="我先把周报发给你",
        tool_calls=[{"function": {"name": "send_message",
                                  "arguments": json.dumps({"text": "周报已发"})}}],
    )
    sdb.append_message(session_id, "tool", content="ok", tool_name="send_message")
    sdb._conn.execute("UPDATE messages SET timestamp = timestamp - 60 WHERE id = ?", (first,))
    sdb._conn.execute("UPDATE sessions SET tool_call_count = 3 WHERE id = ?", (session_id,))
    if ended_at is not None:
        sdb._conn.execute("UPDATE sessions SET ended_at = ? WHERE id = ?", (ended_at, session_id))
    sdb._conn.commit()
    return sdb


_NARRATIVE = ("## 别人说了什么\n- 对方：帮我把周报整理一下\n\n## 干了什么\n发了周报\n\n"
              "## 踩坑与修复\n无\n\n## 重要新事实\n无\n\n## 没做完\n无")


def test_review_settled_sessions_reviews_once(store: dict[str, Any],
                                              monkeypatch: pytest.MonkeyPatch) -> None:
    """候选进一轮、回顾成功记水位；同一 ended_at 不再进候选。"""
    cons = store["cons"]
    now = time.time()
    sid = "tx_message_1211_0900_rev001"
    sdb = _make_session(store, sid, ended_at=now - 3600)

    calls: list[str] = []

    def _review(session_db, session_id, *, ended_at):
        calls.append(session_id)
        # 仿真实路径：回顾成功即记水位
        db = cons._get_db()
        try:
            cons._save_review_watermark(db, session_id, ended_at)
        finally:
            db.close()
        return True

    monkeypatch.setattr(cons, "review_session", _review)

    reviewed = cons.review_settled_sessions(now_ts=now)
    assert reviewed == 1 and calls == [sid]
    assert cons._settled_sessions(now) == [], "回顾成功后不该再进候选"

    # 第二轮：没有新候选
    assert cons.review_settled_sessions(now_ts=now) == 0

    # 会话续接后再收尾（ended_at 前进、且已过安静窗）→ 重新进候选
    sdb._conn.execute("UPDATE sessions SET ended_at = ? WHERE id = ?", (now - 660, sid))
    sdb._conn.commit()
    cands = cons._settled_sessions(now)
    assert [c["session_id"] for c in cands] == [sid], "ended_at 前进必须重新进候选"


def test_settled_candidates_respect_quiet_window_and_lookback(store: dict[str, Any]) -> None:
    """未 ended 的不进；刚结束（<QUIET）的不进；超 LOOKBACK 的老 session 不进。"""
    cons = store["cons"]
    now = time.time()
    _make_session(store, "tx_message_1211_0900_open01", ended_at=None)
    _make_session(store, "tx_message_1211_0900_fresh1", ended_at=now - 30)
    _make_session(store, "tx_message_1211_0900_old001", ended_at=now - 49 * 3600)
    _make_session(store, "tx_message_1211_0900_ok0001", ended_at=now - 3600)

    cands = cons._settled_sessions(now)
    assert [c["session_id"] for c in cands] == ["tx_message_1211_0900_ok0001"]


def test_review_sweep_is_single_flight(store: dict[str, Any],
                                       monkeypatch: pytest.MonkeyPatch) -> None:
    """上一轮还在跑（闸被占）：这一拍直接返回 0，绝不叠第二轮。"""
    cons = store["cons"]
    now = time.time()
    _make_session(store, "tx_message_1211_0900_sf0001", ended_at=now - 3600)
    monkeypatch.setattr(cons, "review_session", lambda *a, **k: True)

    held = threading.Event()

    def _hold():
        cons._REVIEW_RUNNING.acquire()
        held.wait(5)
        cons._REVIEW_RUNNING.release()

    t = threading.Thread(target=_hold, daemon=True)
    t.start()
    time.sleep(0.05)
    try:
        assert cons.review_settled_sessions(now_ts=now) == 0, "闸被占时必须跳过"
    finally:
        held.set()
        t.join(3)


def test_failed_review_keeps_session_in_candidates(store: dict[str, Any],
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    """段失败（429/超时/格式不符）→ 不记水位 → 下一轮扫描仍在候选。"""
    cons = store["cons"]
    now = time.time()
    sid = "tx_message_1211_0900_fail01"
    _make_session(store, sid, ended_at=now - 3600)

    # 让模型失败：段回顾拿不到 LLM → _review_segment_llm 返回 None → failed=1
    monkeypatch.setattr(cons, "_llm_call_hook", None)
    monkeypatch.setitem(__import__("sys").modules, "infrastructure.ai.llm", None)

    assert cons.review_settled_sessions(now_ts=now) == 1
    assert [c["session_id"] for c in cons._settled_sessions(now)] == [sid], \
        "失败的 session 必须留在候选里重试"


def test_review_writes_narrative_and_note_in_one_call(store: dict[str, Any],
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    """合并协议：一次调用产出叙事 + cognition 笔记 → 段叙事行 + 认知 chunk 各一条。"""
    cons = store["cons"]
    sid = "tx_message_1211_0900_note01"
    sdb = _make_session(store, sid, ended_at=None)
    prompts: list[str] = []

    def _llm(prompt: str, *, timeout: float = 60, **_):
        prompts.append(prompt)
        if "你是小满" in prompt:  # 认知裁判（不该出现在回顾标注为 checkpoint 的段里）
            return "[]"
        return (_NARRATIVE + "\n===笔记===\n"
                "cognition\n对方固定要求：周报要在周五下班前发出。\n"
                '{"物性":["周报"],"情境":[],"事件":[],"因果":[],"感受":[],"关联":[],'
                '"结构":[],"上位":{"周报":"文档"}}')

    monkeypatch.setattr(cons, "_llm_call_hook", _llm)

    saved: list[dict] = []

    def _fake_save(kind, text, features):
        saved.append({"kind": kind, "text": text, "features": features})
        return {"chunk_id": 4242, "kind": kind, "note": text, "features": features}

    from domain.memory.memory.recall.unified import restater
    monkeypatch.setattr(restater, "save_restatement", _fake_save)

    assert cons.review_session(sdb, sid, ended_at=time.time()) is True

    db = cons._get_db()
    try:
        row = db.execute(
            "SELECT llm_summary FROM memory_layers WHERE layer='segment' AND period=?",
            (f"{sid}#1",),
        ).fetchone()
    finally:
        db.close()
    assert row and row["llm_summary"] == _NARRATIVE, "叙事应原样落段折叠（不含 ===笔记===）"
    assert saved and saved[0]["kind"] == "cognition"
    assert "周五" in saved[0]["text"]
    assert saved[0]["features"]["物性"] == ["周报"]
    review_prompts = [p for p in prompts if "===笔记===" in p]
    assert review_prompts, "合并 prompt 必须把笔记协议带进同一次调用"


def test_review_rejects_output_without_note_separator(store: dict[str, Any],
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    """缺 ===笔记=== 分隔行 → 整段判失败：叙事与笔记都不落，session 留候选。"""
    cons = store["cons"]
    sid = "tx_message_1211_0900_bad001"
    sdb = _make_session(store, sid, ended_at=None)
    monkeypatch.setattr(cons, "_llm_call_hook", lambda prompt, **k: _NARRATIVE)  # 无分隔行

    assert cons.review_session(sdb, sid, ended_at=time.time()) is False
    db = cons._get_db()
    try:
        assert db.execute(
            "SELECT COUNT(*) FROM memory_layers WHERE layer='segment'"
        ).fetchone()[0] == 0, "协议不符不该落任何东西"
    finally:
        db.close()


def test_review_note_can_decline(store: dict[str, Any],
                                 monkeypatch: pytest.MonkeyPatch) -> None:
    """笔记段「不需要记」 → 只有叙事行，不走写库。"""
    cons = store["cons"]
    sid = "tx_message_1211_0900_decl01"
    sdb = _make_session(store, sid, ended_at=None)
    monkeypatch.setattr(
        cons, "_llm_call_hook",
        lambda prompt, **k: _NARRATIVE + "\n===笔记===\n不需要记",
    )
    from domain.memory.memory.recall.unified import restater

    called: list = []
    monkeypatch.setattr(restater, "save_restatement",
                        lambda *a, **k: called.append(a) or {"chunk_id": 1})

    assert cons.review_session(sdb, sid, ended_at=time.time()) is True
    assert called == [], "「不需要记」不得触达写库"


def test_long_segment_goes_through_chunked_map_reduce(store: dict[str, Any],
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    """段超 8000 字 → 分块小结 + 合并，每步串行（同一时刻 1 路）。"""
    cons = store["cons"]
    sid = "tx_message_1211_0900_long01"
    sdb = _make_session(store, sid, ended_at=None)
    # 追加够长的内容，让段超过 8000 字
    for i in range(6):
        sdb.append_message(sid, "user", content=f"第{i}段" + "甲" * 3000)
        sdb.append_message(sid, "assistant", content=f"好，第{i}段收到")

    inflight = {"now": 0, "peak": 0}
    lock = threading.Lock()
    kinds: list[str] = []

    def _llm(prompt: str, *, timeout: float = 60, **_):
        with lock:
            inflight["now"] += 1
            inflight["peak"] = max(inflight["peak"], inflight["now"])
        try:
            time.sleep(0.01)
            # 注意先判合并（合并 prompt 里嵌着各块小结原文，含「一块」字样）
            if "各块小结" in prompt:
                kinds.append("reduce")
                return _NARRATIVE + "\n===笔记===\n不需要记"
            if "以下是同一场对话按时间顺序的一个切片" in prompt:
                kinds.append("map")
                return "这一块的小结"
            kinds.append("single")
            return _NARRATIVE + "\n===笔记===\n不需要记"
        finally:
            with lock:
                inflight["now"] -= 1

    monkeypatch.setattr(cons, "_llm_call_hook", _llm)
    assert cons.review_session(sdb, sid, ended_at=time.time()) is True
    assert "map" in kinds and "reduce" in kinds, f"超长段必须走分块+合并：{kinds}"
    assert inflight["peak"] == 1, "分块小结/合并全部经巩固串行闸"


def test_record_session_digest_does_not_call_model(store: dict[str, Any],
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    """收尾记账：不调模型（认知裁判跳过），只写 session 骨架行。"""
    cons = store["cons"]
    sid = "tx_message_1211_0900_rec001"
    sdb = _make_session(store, sid, ended_at=time.time())
    calls: list[str] = []
    monkeypatch.setattr(cons, "_llm_call_hook",
                        lambda prompt, **k: calls.append(prompt) or "[]")

    assert cons.record_session_digest(sdb, sid) is not None
    assert calls == [], "收尾记账不得调模型（裁判归定时回顾）"
    db = cons._get_db()
    try:
        assert db.execute(
            "SELECT COUNT(*) FROM memory_layers WHERE layer='session' AND period=?", (sid,)
        ).fetchone()[0] == 1
    finally:
        db.close()


def test_cold_start_does_not_replay_history(store: dict[str, Any],
                                            monkeypatch: pytest.MonkeyPatch) -> None:
    """冷启动不回补历史：起始线之前结束的 session 不进候选；起始线持久化、重启不重置。

    实账（2026-12-11 上线前）：升级前两天里积着 76 个没写成叙事的旧段、67 万字。
    没有这条线，第一次启动会把它们全当「待回顾」回放一遍。
    """
    cons = store["cons"]
    monkeypatch.delenv("MEMORY_REVIEW_FLOOR_TS", raising=False)
    now = time.time()
    _make_session(store, "tx_message_1211_0900_old001", ended_at=now - 3600)  # 升级前就结束了

    assert cons._settled_sessions(now) == [], "冷启动不得把历史 session 当待回顾回放"

    floor = cons._ensure_review_floor()
    assert abs(floor - now) < 30, "第一次启动记下当时时刻"
    assert cons._ensure_review_floor() == floor, "重启不重置起始线"
    db = cons._get_db()
    try:
        assert db.execute("SELECT COUNT(*) FROM consolidation_review_meta").fetchone()[0] == 1
    finally:
        db.close()

    # 起始线之后才结束的 session 照常进候选（过了安静窗）
    _make_session(store, "tx_message_1211_0900_new001", ended_at=floor + 60)
    later = floor + 60 + cons.MEMORY_REVIEW_QUIET_S + 1
    assert [c["session_id"] for c in cons._settled_sessions(later)] == ["tx_message_1211_0900_new001"]


def test_review_floor_env_override_opens_history(store: dict[str, Any],
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    """显式指定起始线（MEMORY_REVIEW_FLOOR_TS）= 按需回补历史。"""
    cons = store["cons"]
    now = time.time()
    _make_session(store, "tx_message_1211_0900_hist01", ended_at=now - 7200)
    monkeypatch.setenv("MEMORY_REVIEW_FLOOR_TS", str(now - 48 * 3600))

    assert [c["session_id"] for c in cons._settled_sessions(now)] == ["tx_message_1211_0900_hist01"]


def test_review_daemon_runs_sweep_in_instance_context(store: dict[str, Any],
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    """daemon 启动路径（产线唯一入口）：线程名/实例上下文对、走完一轮记水位、stop 能收。

    这条路径此前没测试——线程里那几个上下文函数名写错的话，线上表现是
    「静默不起、永远不回顾」。
    """
    cons = store["cons"]
    now = time.time()
    sid = "tx_message_1211_0900_daem01"
    _make_session(store, sid, ended_at=now - 3600)
    seen: dict[str, Any] = {}

    def _llm(prompt: str, *, timeout: float = 60, **_):
        import threading

        import infrastructure.ai.session_db as session_db_mod
        from infrastructure.config import current_instance_id

        seen["thread"] = threading.current_thread().name
        seen["instance"] = current_instance_id()
        seen["state_db"] = str(session_db_mod.get_runtime_state_db_path())
        if "你是小满" in prompt:
            return "[]"
        return _NARRATIVE + "\n===笔记===\n不需要记"

    monkeypatch.setattr(cons, "_llm_call_hook", _llm)

    stop = threading.Event()
    t = cons.start_review_daemon(stop, first_delay_s=0.2, interval_s=3600)
    assert t.name == "memory-review" and t.daemon
    try:
        deadline = time.time() + 10
        row = None
        while time.time() < deadline:
            db = cons._get_db()
            try:
                row = db.execute(
                    "SELECT ended_at FROM consolidation_review WHERE session_id=?", (sid,)
                ).fetchone()
            finally:
                db.close()
            if row:
                break
            time.sleep(0.1)
        assert row is not None, "daemon 没在首扫里完成回顾（水位没写）"
    finally:
        stop.set()
        t.join(5)
    assert not t.is_alive(), "stop_event 之后 daemon 必须退出"
    assert seen["thread"] == "memory-review"
    assert seen["instance"] == "inst-review", "线程里必须带实例上下文（路径按实例解析）"
    assert seen["state_db"] == str(store["state"])


def test_review_cadence_defaults_are_five_minutes(store: dict[str, Any]) -> None:
    """节拍缺省=安静 5 分钟、每 5 分钟扫一次（2026-12-11 晚 zhp）：每轮扫描只是一次查询，
    空转零 token；首扫延迟与安静窗口对齐。"""
    cons = store["cons"]
    assert cons.MEMORY_REVIEW_QUIET_S == 300.0
    assert cons.MEMORY_REVIEW_INTERVAL_S == 300.0
    assert cons.MEMORY_REVIEW_FIRST_DELAY_S == cons.MEMORY_REVIEW_QUIET_S
