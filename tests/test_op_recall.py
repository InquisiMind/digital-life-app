"""操作现场的经验联想（钥匙 = 复盘写的「什么时候提醒我」行）——行为测试。

覆盖：一步操作的事实（判成败、报错头）、通用切词、钥匙行提取、打分、
什么时候开口（只在失败之后、第一名够分）、一醒一条只带一次、别的路带过的不再带、
在场经验索引的刷新、侧文件、开关、agent 级接线、复盘产出规范里有触发条件这一行。
零模型调用：全是纯函数、假库和临时目录里的侧文件。
"""
from __future__ import annotations

import json

import pytest

from domain.memory.memory.recall.unified import (
    op_recall,
    op_recall_store,
    restater,
    step_fact,
)

FAIL = '{"error": "vision 调用失败（model=glm-5.3-flash）：云端视觉端点排队超时"}'
LESSON = ("云端视觉（sense_image / sense_media）失败时，不要连续重试——端点排队时改用本机 OCR。\n"
          "什么时候提醒我：当 sense_image 或 sense_media 返回 vision 调用失败时")
DECOY = "腾讯行情 API 可以一次取多个代码，比一轮一轮单查省事。"
OK_CMD = '{"output": "total 0", "exit_code": 0}'


# ── 一步操作的事实 ──

def test_verdict_reads_the_return_structure_not_the_words():
    assert step_fact.verdict(FAIL) == step_fact.FAIL
    assert step_fact.verdict('{"ok": true, "note": "vision 调用成功"}') == step_fact.OK
    assert step_fact.verdict('{"status": "running"}') == step_fact.RUNNING
    assert step_fact.verdict(None, "boom") == step_fact.FAIL
    # terminal 的非零退出是日常：单独出现不算失败
    assert step_fact.verdict('{"error": "Command exited with code 1"}', tool="terminal") == step_fact.OK
    assert step_fact.verdict('{"error": "Permission (denied)"}', tool="terminal") == step_fact.FAIL


def test_error_head_picks_the_informative_part():
    assert step_fact.error_head(FAIL).startswith("vision 调用失败")
    tb = "Traceback (most recent call last)\n  File x\nValueError: bad thing"
    assert step_fact.error_head('{"error": %s}' % json.dumps(tb)) == "ValueError: bad thing"   # JSON 报错取异常那行
    assert "Traceback" in step_fact.error_head(tb)                    # 纯文本：取命中处附近一小段
    assert step_fact.error_head('{"ok": true}') == ""
    assert step_fact.error_head(None, "直接给的一行错") == "直接给的一行错"


# ── 钥匙与打分 ──

def test_key_text_prefers_the_trigger_line():
    assert "vision 调用失败" in op_recall.key_text(LESSON)
    assert "端点排队" not in op_recall.key_text(LESSON)          # 只取触发行，不带正文
    assert "返回失败时" in op_recall.key_text("一条经验。\n- 什么时候提醒我：返回失败时")
    merged = "合并的总账。\n什么时候提醒我：A 时\n什么时候提醒我：B 时"
    assert "A 时" in op_recall.key_text(merged) and "B 时" in op_recall.key_text(merged)
    # 没写触发行 → 退回开头第一句
    assert op_recall.key_text("todo 报必须先 task_note 时：先写再 done。其余。") == "todo 报必须先 task_note 时：先写再 done"
    assert op_recall.key_text("") == ""


def test_tokenize_is_generic():
    assert op_recall.tokenize("sense_image 失败了 400 Bad") == [
        "sense_image", "sense", "image", "失败", "败了", "bad"]
    assert op_recall.tokenize("看图") == ["看图"]
    assert op_recall.tokenize(None) == op_recall.tokenize("") == []


def test_rare_words_weigh_more_than_everywhere_words():
    assert op_recall.idf(0, 0) == 0.0
    assert op_recall.idf(1000, 1) > op_recall.idf(1000, 50) > op_recall.idf(1000, 900) > 0.0


def test_bm25_counts_only_shared_words():
    idf_of = lambda t: 2.0 if t == "a" else 9.0  # noqa: E731
    doc = {"a": 1, "b": 2}
    assert op_recall.bm25(["a", "zzz"], idf_of, doc, 3, 3.0) == pytest.approx(2.0 * op_recall.tf_norm(1, 3, 3.0))


def test_query_uses_the_result_not_the_arguments():
    q = op_recall.query_tokens("sense_image", FAIL)
    assert "vision" in q and "sense_image" in q
    assert "tmp" not in op_recall.query_tokens("sense_image", FAIL)        # 参数不进查询
    assert "tmp" in op_recall.weight_tokens("sense_image", FAIL, {"path": "tmp/a.png"})   # 但进词频


def test_render_cue_states_facts_only():
    row = {"chunk_id": 7, "text": LESSON, "source": "lesson", "created_at": 0.0, "horizon": "", "routes": ["vector"]}
    text = op_recall.render_cue("sense_image", "vision 调用失败", [row])
    assert text.startswith("[操作现场 · 框架注入] 刚才「sense_image」失败：vision 调用失败。")
    assert "#7" in text and "什么时候提醒我" in text and "端点排队时改用本机 OCR" in text
    assert op_recall.render_cue("x", "", []) == ""


# ── 账本 ──

class _FakeDb:
    def __init__(self, rows):
        self.rows = rows

    def execute(self, sql, params=()):
        return self

    def fetchall(self):
        return list(self.rows)

    def close(self):
        return None


def _env(monkeypatch, tmp_path, *, on=True, lessons=None):
    """隔离环境：开关 + 侧文件的位置 + 当前实例 + 一份假的记忆库。返回 (账本, 假库)。"""
    op_recall_store.reset_stores()
    if on:
        monkeypatch.setenv(op_recall.SWITCH, "1")
    else:
        monkeypatch.delenv(op_recall.SWITCH, raising=False)
    monkeypatch.setattr(op_recall_store, "sidecar_path", lambda iid: tmp_path / iid / "op_lex.json")
    monkeypatch.setattr("infrastructure.config.get_app_instance_id", lambda explicit=None: "inst-1")
    db = _FakeDb([])
    monkeypatch.setattr(op_recall_store, "_get_db", lambda: db)
    st = op_recall_store.OpRecallStore(tmp_path / "op_lex.json", clock=lambda: 1000.0)
    set_lessons(db, lessons or {})
    return st, db


def set_lessons(db, lessons: dict[int, tuple[str, str]]):
    db.rows = [(cid, text, "lesson", 1.0, "") for cid, (text, state) in lessons.items()
               if state not in step_fact.DEAD_STATES]


def _history(st, n=300):
    """先做一阵子别的事：让「到处都有」的词有足够的出现次数。"""
    for i in range(n):
        st.note("terminal", OK_CMD, {"cmd": f"ls dir{i}"})


def test_note_counts_each_word_once_per_op(monkeypatch, tmp_path):
    st, _db = _env(monkeypatch, tmp_path)
    st.note("terminal", OK_CMD, {"cmd": "ls"})
    st.note("terminal", OK_CMD.replace("total", "total total"), None)
    assert st.n_ops == 2
    assert st._df["exit_code"] == 2 and st._df["total"] == 2


def test_silent_when_the_last_step_did_not_fail(monkeypatch, tmp_path):
    st, _db = _env(monkeypatch, tmp_path, lessons={7: (LESSON, "nascent")})
    _history(st)
    assert st.lookup() == []                      # 还没做过任何事
    st.note("sense_image", '{"ok": true, "note": "vision 调用成功"}')
    assert st.lookup() == []                      # 成功的一步不开口，哪怕钥匙对得上


def test_brings_the_lesson_whose_trigger_matches(monkeypatch, tmp_path):
    st, _db = _env(monkeypatch, tmp_path, lessons={7: (LESSON, "nascent"), 8: (DECOY, "nascent")})
    _history(st)
    st.note("sense_image", FAIL, {"path": "tmp/a.png"})
    rows = st.lookup()
    assert [r["chunk_id"] for r in rows] == [7]   # 第一名是带触发行的 7，不是 8
    assert rows[0]["text"] == LESSON and rows[0]["routes"] == ["vector"]


def test_trigger_beats_a_longer_textbook_match(monkeypatch, tmp_path):
    """钥匙换成的意义：正文很长、只碰巧有共同词的经验，输给触发行点名的经验。"""
    noisy = ("动手前的入口纪律：最大的浪费是没查就做。tmp、total、exit_code 这些词也要出现才公平。"
             "\n什么时候提醒我：当 sense_image 返回 vision 调用失败时")
    st, _db = _env(monkeypatch, tmp_path, lessons={7: (noisy, "nascent"), 8: (DECOY, "nascent")})
    _history(st)
    st.note("sense_image", FAIL)
    assert [r["chunk_id"] for r in st.lookup()] == [7]


def test_silent_when_nothing_matches_well_enough(monkeypatch, tmp_path):
    st, _db = _env(monkeypatch, tmp_path, lessons={8: (DECOY, "nascent")})
    _history(st)
    st.note("sense_image", FAIL)
    assert st.lookup() == []                      # 库里只有不相干的经验：宁可不说
    set_lessons(_db, {7: (LESSON, "nascent")})
    monkeypatch.setattr(op_recall, "MIN_SCORE", 10_000.0)
    st.refresh()
    assert st.lookup() == []                      # 分数不够门槛也不说


def test_stays_silent_while_the_history_is_too_short(monkeypatch, tmp_path):
    """权重是数出来的：刚开始没几步操作，「少见」称不出分量，分数不够就不说（不硬凑）。"""
    st, _db = _env(monkeypatch, tmp_path, lessons={7: (LESSON, "nascent")})
    _history(st, 5)
    st.note("sense_image", FAIL)
    assert st.lookup() == []


def test_once_per_wake_and_new_wake_starts_over(monkeypatch, tmp_path):
    st, _db = _env(monkeypatch, tmp_path, lessons={7: (LESSON, "nascent")})
    st.begin_wake("w1")
    _history(st)
    st.note("sense_image", FAIL)
    assert [r["chunk_id"] for r in st.lookup()] == [7]
    st.note("sense_image", FAIL)                  # 同一醒又失败一次：同一条不再带
    assert st.lookup() == []
    st.begin_wake("w2")
    assert st.last_op is None and st.lookup() == []
    st.note("sense_image", FAIL)
    assert [r["chunk_id"] for r in st.lookup()] == [7]


def test_skips_what_another_lane_already_injected(monkeypatch, tmp_path):
    st, _db = _env(monkeypatch, tmp_path, lessons={7: (LESSON, "nascent"), 12: (LESSON + " 补充一句。", "nascent")})
    _history(st)
    st.note("sense_image", FAIL)
    assert st.lookup(exclude={7}) == []                  # 第一名别的路刚带过：不说话，不退而带第二名


def test_index_follows_the_memory_library(monkeypatch, tmp_path):
    st, db = _env(monkeypatch, tmp_path, lessons={7: (LESSON, "nascent")})
    _history(st)
    st.note("sense_image", FAIL)
    assert [r["chunk_id"] for r in st.lookup()] == [7]
    # 库变了：7 被取代，出了个新版 10。还没到刷新时间 → 还认旧账
    set_lessons(db, {7: (LESSON, "replaced"), 10: (LESSON + "（新版）", "active")})
    assert 7 in st._docs and 10 not in st._docs
    st.refresh()                                   # 刷新后：被取代的 7 不在了，新版 10 在
    assert 7 not in st._docs and 10 in st._docs
    st.begin_wake("w9")
    st.note("sense_image", FAIL)
    assert [r["chunk_id"] for r in st.lookup()] == [10]


def test_bad_memory_library_does_not_break_lookup(monkeypatch, tmp_path):
    st, _db = _env(monkeypatch, tmp_path, lessons={7: (LESSON, "nascent")})

    def boom():
        raise RuntimeError("库打不开")
    monkeypatch.setattr(op_recall_store, "_get_db", boom)
    _history(st, 5)
    st.note("sense_image", FAIL)
    assert st.lookup() == []                       # 读不到经验：安静地不说，不抛


def test_sidecar_round_trip_and_bad_file(monkeypatch, tmp_path):
    st, _db = _env(monkeypatch, tmp_path)
    _history(st, 3)
    st.flush()
    path = tmp_path / "op_lex.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["n"] == 3 and data["df"]["exit_code"] == 3
    assert set(data) == {"v", "n", "df"}            # 侧文件里只有词和次数，没有任何操作内容
    assert all(isinstance(v, int) for v in data["df"].values())
    again = op_recall_store.OpRecallStore(path)
    assert again.n_ops == 3 and again._df["exit_code"] == 3
    path.write_text("{not json", encoding="utf-8")
    assert op_recall_store.OpRecallStore(path).n_ops == 0
    path.write_text(json.dumps({"v": 1, "n": "x", "df": {"a": 2, "b": "bad", "c": 0}}), encoding="utf-8")
    broken = op_recall_store.OpRecallStore(path)
    assert broken.n_ops == 0 and broken._df == {"a": 2}


def test_nothing_is_written_until_there_is_something_to_save(monkeypatch, tmp_path):
    st, _db = _env(monkeypatch, tmp_path)
    assert not (tmp_path / "op_lex.json").exists()   # 开着开关、还没动手：不建文件


def test_get_store_follows_the_switch(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path, on=False)
    assert op_recall_store.get_store("inst-1") is None
    assert op_recall_store.get_store("") is None
    _env(monkeypatch, tmp_path, on=True)
    st = op_recall_store.get_store("inst-1")
    assert st is not None and op_recall_store.get_store("inst-1") is st
    assert not (tmp_path / "inst-1" / "op_lex.json").exists()


def test_review_protocol_carries_the_trigger_line():
    """复盘产出规范（唯一一份口径）里有「什么时候提醒我」这一行的要求。"""
    assert "什么时候提醒我" in restater.NOTE_INSTRUCTIONS
    assert "另起一行" in restater.NOTE_INSTRUCTIONS


def test_add_cognition_schema_tells_the_model_to_write_the_line():
    """现场写经验走的工具（add_cognition）的说明里也有同一行格式——不然当场写的经验没有钥匙。"""
    from interfaces.tools import memory_cognition_tools  # noqa: F401  # 导入即注册
    from interfaces.tools.registry import registry

    schema = registry.get_schema("add_cognition")
    assert schema, "add_cognition 应在工具注册表里"
    desc = schema["parameters"]["properties"]["text"]["description"]
    assert "什么时候提醒我" in desc


# ── agent 级 ──

def _agent(tmp_path):
    from infrastructure.ai.agent import AIAgent

    ag = AIAgent(model="test-model", base_url="http://127.0.0.1:9/v1", api_key="k",
                 logs_dir=tmp_path / "sessions")
    ag.session_db = None
    ag.audit_ctx = None
    ag.instance_id = "inst-1"
    ag.session_id = "sess-1"
    ag._append_message = lambda *a, **k: None
    return ag


def test_agent_op_recall_is_noop_when_off(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path, on=False, lessons={7: (LESSON, "nascent")})
    ag = _agent(tmp_path)
    messages = [{"role": "user", "content": "帮我看看这张图"}]
    ag._note_op_step("sense_image", FAIL, {"path": "tmp/a.png"})
    ag._inject_op_recall(messages)
    assert messages == [{"role": "user", "content": "帮我看看这张图"}]
    assert not (tmp_path / "inst-1").exists()


def test_agent_brings_the_matching_lesson_after_a_failure_then_stops(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path, lessons={7: (LESSON, "nascent"), 8: (DECOY, "nascent")})
    ag = _agent(tmp_path)
    messages = [{"role": "user", "content": "帮我看看这张图"}]
    ag._last_scanned_msg_count = len(messages)
    for i in range(300):
        ag._note_op_step("terminal", OK_CMD, {"cmd": f"ls {i}"})

    ag._note_op_step("terminal", OK_CMD, {"cmd": "ls"})    # 成功的一步：不说话
    ag._inject_op_recall(messages)
    assert len(messages) == 1

    ag._note_op_step("sense_image", FAIL, {"path": "tmp/a.png"})
    ag._inject_op_recall(messages)
    assert len(messages) == 3
    assert messages[1]["tool_calls"][0]["function"]["name"] == "entity_recall"
    body = messages[2]["content"]
    assert body.startswith("[操作现场 · 框架注入] 刚才「sense_image」失败")
    assert "#7" in body and "#8" not in body
    assert ag._last_scanned_msg_count == 3          # 这一对不再被文字道当新消息扫
    assert "7" in ag._injected_memory_ids

    ag._inject_op_recall(messages)
    assert len(messages) == 3                       # 同一条经验本醒不重复带


def test_agent_does_not_bring_what_another_lane_already_did(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path, lessons={7: (LESSON, "nascent")})
    ag = _agent(tmp_path)
    messages = [{"role": "user", "content": "帮我看看这张图"}]
    ag._last_scanned_msg_count = len(messages)
    ag._injected_memory_ids = {"7"}                 # 文字道刚带过
    for i in range(300):
        ag._note_op_step("terminal", OK_CMD, {"cmd": f"ls {i}"})
    ag._note_op_step("sense_image", FAIL)
    ag._inject_op_recall(messages)
    assert len(messages) == 1
