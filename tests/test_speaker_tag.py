# -*- coding: utf-8 -*-
"""说话人标注契约测试（2026-12-18 zhp：每句标上是谁——是我标名字、不是标「其他说话人」，
只标不拦）。

不变量：
  1. 开关：系统设置 → 语音「说话人标注（声纹）」，落 config/local.yaml，默认关；
     改了设置不用重启；和「话语存档」开关各管各的
  2. 「我的声音」：只认标了「是我」、有音频、够 2 秒的句子；满 4 句才建；
     新标一句就重算，重算期间先用上一版
  3. 判定三态：像度过线 → 我的名字；不到 → 「其他说话人」；判不了 → 不标。
     只比声纹，不看音量
  4. 绝不抛：建不了 / 判不了都只记日志
  5. 钩子（走真实的成句 → 出队）：标上了前缀就换、换了人分成两段、关着一模一样、
     客户会话不标、旧声纹分支不被带起来
  6. 「其他说话人」不是人名：不会被写成联系人名；账本那一行记的就是标注给的名字
  7. 三处对得上：登记的落盘位置 = 运行时读的叶子 = 页面回填/保存的键
  8. 打断资格：小满正说着话时只有我的话能打断（边说边判，认出一次就算）；她没在说时
     谁说话都照旧；喊停 / 叫停词 / 点名不受声纹管；判不了就放行；旧声纹开着归旧声纹
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest

from domain.contacts import OTHER_SPEAKER_NAME, UNKNOWN_SPEAKER_NAME, is_placeholder_speaker_name
from infrastructure.perception import speaker_tag as st
from infrastructure.perception import utterance_archive as ua

_REPO = Path(__file__).resolve().parents[1]
IID = "inst-tag"
_EMBED = "infrastructure.perception.voiceprint.embed"
_REGISTRY = "infrastructure.perception.speaker_registry.get_speaker_registry"


def _tone(seconds: float, amp: int = 6000, tag: int = 1) -> bytes:
    """合成 16k s16le 正弦波；首个样本写成 tag（桩声纹靠它分「是谁」）。"""
    n = int(seconds * ua.RATE)
    x = (amp * np.sin(2 * np.pi * 220 * np.arange(n) / ua.RATE)).astype(np.int16)
    if n:
        x[0] = tag
    return x.tobytes()


_DIRS = {1: (1.0, 0.0), 2: (-1.0, 0.0), 3: (0.55, 0.835), 4: (0.549, 0.836),
         5: (0.46, 0.88792), 6: (0.20, 0.97990), 7: (0.0, -1.0)}   # 5=灰区 6=纯回声 7=张三


def _fake_embed(pcm: bytes) -> np.ndarray:
    """桩声纹：音频第一个样本写着「是谁」，按表给方向——1 我 / 2 旁人 /
    3、4 压在线两侧（0.5501 / 0.5489）。"""
    v = np.zeros(8)
    v[0], v[1] = _DIRS[int(np.frombuffer(pcm[:2], dtype=np.int16)[0])]
    return v / np.linalg.norm(v)


def _bomb(pcm: bytes) -> np.ndarray:
    raise AssertionError("声纹不该被提出来")


class _Registry:
    """声纹库替身：有 / 没有 role=user 的档案。"""

    def __init__(self, label: str = "") -> None:
        self._prof = SimpleNamespace(label=label, role="user") if label else None

    def get_user_profile(self):
        return self._prof


def _named(monkeypatch, label: str = "浩普") -> None:
    monkeypatch.setattr(_REGISTRY, lambda iid: _Registry(label))


@pytest.fixture
def root(tmp_path, monkeypatch):
    """数据根指到 tmp：存档目录、系统设置文件、声纹库、实例目录都落在里面。"""
    monkeypatch.setattr("infrastructure.config.get_project_root", lambda: tmp_path, raising=False)
    monkeypatch.setattr(ua, "get_system_config_path", lambda: tmp_path / "config" / "local.yaml")
    monkeypatch.setattr("infrastructure.config.get_runtime_state_db_path",
                        lambda: tmp_path / "state.db")
    ua._switch_cache.clear()
    st._profiles.clear()
    with st._emb_lock:
        st._emb_cache.clear()
    yield tmp_path
    ua._switch_cache.clear()
    st._profiles.clear()
    with st._emb_lock:
        st._emb_cache.clear()


def _switches(root: Path, *, archive=None, tag=None, batch=None) -> Path:
    """写系统设置里的开关（None = 不写这一项）。"""
    path = root / "config" / "local.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["perception:", "  stream_asr:", "    provider: volc_sauc"]
    lines += [f"    {k}: {str(v).lower()}" for k, v in
              (("archive", archive), ("speaker_tag", tag), ("batch_unknown", batch))
              if v is not None]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _enroll(iid: str = IID, *, me: int = 4, other: int = 2) -> None:
    """存档里放 me 句「是我」+ other 句「不是我」，都带音频、都标好。要先开存档。"""
    for i in range(1, me + 1):
        ua.capture(iid, i, f"我的第{i}句。", "说话人", _tone(2.5 + 0.1 * (i % 5), tag=1),
                   at=1_700_000_000 + i * 60)
        ua.set_label(iid, i, "me")
    for j in range(1, other + 1):
        ua.capture(iid, 100 + j, f"旁人的第{j}句。", "说话人", _tone(2.5 + 0.1 * (j % 5), tag=2),
                   at=1_700_000_100 + j * 60)
        ua.set_label(iid, 100 + j, "other")


def _wait_done(iid: str = IID) -> dict:
    """等后台重算结束，返回那条记录。"""
    deadline = time.time() + 3
    while time.time() < deadline:
        with st._lock:
            rec = dict(st._profiles.get(iid, {}))
        if rec.get("done"):
            return rec
        time.sleep(0.01)
    raise AssertionError("后台重算没结束")


# ── 1. 开关 ─────────────────────────────────────────────────────────────


def test_switch_off_by_default_and_follows_the_settings_file(root):
    assert st.enabled() is False
    _switches(root, tag=False)
    assert st.enabled() is False
    _switches(root, tag=True)
    assert st.enabled() is True               # 没重启，只改了文件
    (root / "config" / "local.yaml").unlink()
    assert st.enabled() is False              # 文件没了 = 关


def test_the_two_switches_are_independent(root):
    _switches(root, archive=True, tag=False)
    assert ua.capturing() is True and st.enabled() is False
    _switches(root, archive=False, tag=True)
    assert ua.capturing() is False and st.enabled() is True


def test_unreadable_settings_mean_off_and_one_warning(root, caplog):
    path = _switches(root, tag=True)
    path.write_text("perception: [unclosed", encoding="utf-8")
    with caplog.at_level("WARNING"):
        assert st.enabled() is False
        assert st.enabled() is False
    assert caplog.text.count("speaker tag switch unreadable") == 1   # 按文件版本只报一次


def test_settings_page_switch_reaches_the_tagger(root, monkeypatch):
    from application.console import config_center as cc
    from application.console.config_center import ConfigCenterWorkflow

    _switches(root, tag=False)
    monkeypatch.setattr(cc, "get_system_config_path", ua.get_system_config_path)
    wf = ConfigCenterWorkflow()

    def page_value() -> bool:
        fields = {f["key"]: f for sec in wf.config(None).payload["sections"] for f in sec["fields"]}
        return fields["voice.speaker_tag"]["value"]

    assert page_value() is False and st.enabled() is False
    assert wf.update_config({"voice.speaker_tag": True}, employee_id=None).status_code == 200
    assert st.enabled() is True and page_value() is True
    assert wf.update_config({"voice.speaker_tag": False}, employee_id=None).status_code == 200
    assert st.enabled() is False and page_value() is False


def test_switch_is_registered_as_a_system_setting_and_wired_on_the_page():
    from application.console import config_center as cc

    field = {f.key: f for f in cc.FIELDS}["voice.speaker_tag"]
    assert (field.source, field.value_type, field.default, field.restart_required) == (
        "sysyaml", "boolean", False, False)
    assert st._SWITCH_LEAF == tuple(field.path.split("."))
    html = (_REPO / "interfaces" / "web" / "app-shell" / "settings.html").read_text(encoding="utf-8")
    assert 'id="vcSpeakerTag"' in html                  # 页面上有这张卡
    assert 'vals["voice.speaker_tag"]' in html          # 打开设置页时回填现值
    assert '"voice.speaker_tag":on' in html             # 拨一下立即保存
    voice = (_REPO / "infrastructure" / "perception" / "web_voice.py").read_text(encoding="utf-8")
    assert "speaker_tag.enabled()" in voice             # 成句处问的就是这个开关


def test_tagging_runs_after_the_subtitle_and_stop_playback_steps():
    """声纹再快也要几十毫秒：字幕上屏、打断停播都不能排在它后面（2026-12-05
    「打断不敏感」的教训）。取结论这一步在它们之后、换人隔断之前（2026-12-23
    起这一步只在有人等结论做决定时才当场算，见 5d）。"""
    voice = (_REPO / "infrastructure" / "perception" / "web_voice.py").read_text(encoding="utf-8")
    body = voice[voice.index("def _on_sentence_impl"):voice.index("def _flush_pending")]
    assert body.index("以下为原有链路（白字上屏") < body.index("self._tag_definite(_arch_pcm)")
    assert body.index("self._tag_definite(_arch_pcm)") < body.index("说话人切换硬隔断")


# ── 2. 「我的声音」────────────────────────────────────────────────────────


def test_my_voice_needs_four_me_sentences_and_only_me_counts(root):
    _switches(root, archive=True)
    _enroll(me=3, other=10)
    # 「混」的、没音频的、太短的「是我」都不算
    ua.capture(IID, 50, "混着说的。", "说话人", _tone(2.5, tag=1))
    ua.set_label(IID, 50, "mixed")
    ua.set_label(IID, 51, "me")                          # 标了但没音频（说的时候存档是关的）
    ua.capture(IID, 52, "太短。", "说话人", _tone(1.0, tag=1))
    ua.set_label(IID, 52, "me")
    with patch(_EMBED, _fake_embed):
        assert st.profile(IID, wait=True) is None                       # 3 句：不建
        assert st.judge(IID, _tone(3.0, tag=1))["why"] == "no_profile"  # → 不标
        ua.capture(IID, 4, "第 4 句。", "说话人", _tone(2.5, tag=1))
        ua.set_label(IID, 4, "me")
        prof = st.profile(IID, wait=True)
    assert prof["n"] == 4
    assert [rid for rid, _pcm in ua.reference_audio(IID, "me")] == [1, 2, 3, 4]
    assert ua.reference_audio(IID, "me")[0][1] == _tone(2.5 + 0.1 * (1 % 5), tag=1)   # 原样读回


def test_my_voice_is_rebuilt_when_a_label_changes(root):
    _switches(root, archive=True)
    _enroll()
    with patch(_EMBED, _fake_embed):
        assert st.profile(IID, wait=True)["n"] == 4
        ua.set_label(IID, 4, "other")                     # 发现标错了：第 4 句其实是旁人的
        assert st.profile(IID, wait=True) is None         # 只剩 3 句 → 不再标
        ua.capture(IID, 5, "补一句。", "说话人", _tone(2.5, tag=1))
        ua.set_label(IID, 5, "me")
        assert st.profile(IID, wait=True)["n"] == 4      # 新标一句就回来，不用重启
    # 标注文件在进程外被改了（手工编辑）：也认
    path = ua._readonly_dir(IID) / "labels.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data.pop("5")
    path.write_text(json.dumps(data), encoding="utf-8")
    os.utime(path, ns=(2_000_000_000_000_000_000, 2_000_000_000_000_000_000))
    with patch(_EMBED, _fake_embed):
        assert st.profile(IID, wait=True) is None


def test_old_voice_is_used_while_the_new_one_is_being_built(root):
    """重算在后台线程里：重算期间这几句话先用上一版判，不等。"""
    _switches(root, archive=True)
    _enroll()
    with patch(_EMBED, _fake_embed):
        st.prewarm(IID)
    gate = threading.Event()

    def _slow(pcm: bytes):
        gate.wait(3)
        return _fake_embed(pcm)

    ua.set_label(IID, 4, "other")                         # 4 → 3 句：重算后会建不出来
    with patch(_EMBED, _slow):
        tag = st.judge(IID, _tone(3.0, tag=1))            # 发起后台重算，当场用旧版判
        assert (tag["who"], tag["n_ref"]) == ("me", 4)
        gate.set()
        rec = _wait_done()
    assert rec["done"] and rec["vec"] is None             # 新版：只剩 3 句，建不出来


def test_reading_the_reference_audio_creates_nothing(root):
    assert ua.reference_audio("nobody", "me") == []
    assert ua.reference_audio(IID, "nonsense") == []
    assert not (root / "apps").exists()


def test_labelling_other_rows_does_not_recompute_my_voice(root, caplog):
    """标「不是我」/「混」/取消：「我的声音」那几句没变 → 重算时一句声纹都不重提，
    日志只记 debug（2026-12-18 真机：标一下算一遍，一分钟七遍）。"""
    _switches(root, archive=True)
    _enroll(me=5)
    with patch(_EMBED, _fake_embed):
        st.prewarm(IID)
        with caplog.at_level("DEBUG", logger="infrastructure.perception.speaker_tag"), \
             patch(_EMBED, _bomb):
            ua.set_label(IID, 101, "mixed")
            ua.set_label(IID, 102, "")
            assert st.profile(IID, wait=True)["n"] == 5
    built = [r for r in caplog.records if "speaker profile built" in r.getMessage()]
    assert [r.levelname for r in built] == ["DEBUG"]
    caplog.clear()
    ua.set_label(IID, 1, "other")                          # 一句「是我」改走：这才是新闻
    with patch(_EMBED, _fake_embed), caplog.at_level("INFO", logger="infrastructure.perception.speaker_tag"):
        assert st.profile(IID, wait=True)["n"] == 4
    assert [r.levelname for r in caplog.records if "speaker profile built" in r.getMessage()] == ["INFO"]
    with st._emb_lock:
        assert sorted(k[1] for k in st._emb_cache) == [2, 3, 4, 5]   # 让出去的不占着


def test_a_new_label_rebuilds_my_voice_right_away(root):
    """标一存下来就重算（on_label_changed），不等下一句话来触发——那一句话自己还是按旧的判。"""
    _switches(root, archive=True)
    _enroll(me=3)
    ua.capture(IID, 4, "第 4 句。", "说话人", _tone(2.5, tag=1))
    with patch(_EMBED, _fake_embed):
        st.prewarm(IID)
        assert st.profile(IID) is None                     # 3 句：还没建起来
        ua.set_label(IID, 4, "me")
        st.on_label_changed(IID)
        deadline = time.time() + 3
        while time.time() < deadline and (st.profile(IID) or {}).get("n") != 4:
            time.sleep(0.01)
        assert st.profile(IID)["n"] == 4                  # 没人说话就已经用上新标的


def test_label_kick_does_nothing_when_off_and_never_raises(root, monkeypatch):
    _switches(root, tag=False)
    st.on_label_changed(IID)
    time.sleep(0.05)
    assert st._profiles == {}                              # 关着：不起线程

    def _broken():
        raise OSError("boom")

    monkeypatch.setattr(st, "enabled", _broken)
    st.on_label_changed(IID)                               # 坏了也不抛


# ── 3. 判定 ─────────────────────────────────────────────────────────────


def test_judge_me_other_and_where_the_line_is(root, monkeypatch):
    _switches(root, archive=True)
    _enroll()
    _named(monkeypatch, "浩普")
    with patch(_EMBED, _fake_embed):
        st.prewarm(IID)
        me = st.judge(IID, _tone(3.0, tag=1))
        assert (me["who"], me["why"], me["label"], me["score"], me["line"], me["n_ref"]) == (
            "me", "", "浩普", 1.0, 0.55, 4)
        other = st.judge(IID, _tone(3.0, amp=60, tag=2))  # 旁人说得很轻：音量不参与判断
        assert (other["who"], other["label"], other["score"]) == ("other", OTHER_SPEAKER_NAME, -1.0)
        assert st.judge(IID, _tone(3.0, tag=3))["who"] == "me"      # 0.5501：过了线
        assert st.judge(IID, _tone(3.0, tag=4))["who"] == "other"   # 0.5489：没过
        assert st.judge(IID, _tone(1.0, tag=2))["who"] == "other"   # 刚够 1 秒也判


def test_judge_says_why_when_it_cannot_tell(root):
    _switches(root, archive=True)
    _enroll()
    with patch(_EMBED, _fake_embed):
        st.prewarm(IID)
        short = st.judge(IID, _tone(0.9, tag=1))
        assert short["who"] == "" and short["why"] == "short"       # 不到 1 秒
        assert st.judge(IID, None)["why"] == "short" and st.judge(IID, b"")["why"] == "short"
    with patch(_EMBED, lambda pcm: None):                 # 声纹模型没起来
        got = st.judge(IID, _tone(3.0, tag=1))
    assert got["who"] == "" and got["why"] == "no_embed"
    assert st.judge("no-such-instance", _tone(3.0))["why"] == "no_profile"
    assert st.judge("", _tone(3.0))["why"] == "no_profile"


def test_owner_name_falls_back_in_order(root, monkeypatch):
    _named(monkeypatch, "浩普")
    assert st.owner_name(IID) == "浩普"                    # 声纹库里我的档案名
    _named(monkeypatch, UNKNOWN_SPEAKER_NAME)
    assert st.owner_name(IID) == "我"                      # 档案名是占位：不算名字
    cfg = root / "apps" / IID / "config"
    cfg.mkdir(parents=True)
    (cfg / "app.yaml").write_text("display_name: 小满\ngroup_chat:\n  owner_names:\n    - 张三\n",
                                  encoding="utf-8")
    assert st.owner_name(IID) == "张三"                    # 声纹库里没名字 → 群聊 Owner 名
    _named(monkeypatch, "浩普")
    assert st.owner_name(IID) == "浩普"

    def _broken(iid):
        raise OSError("disk full")

    monkeypatch.setattr(_REGISTRY, _broken)
    assert st.owner_name(IID) == "张三"                    # 声纹库读不了：照样给得出
    assert st.owner_name("") == "我"


def test_only_the_last_twenty_seconds_go_into_the_voiceprint(root):
    _switches(root, archive=True)
    _enroll()
    seen: list[int] = []
    with patch(_EMBED, _fake_embed):
        st.prewarm(IID)
        with patch(_EMBED, lambda pcm: seen.append(len(pcm)) or _fake_embed(_tone(1.0, tag=1))):
            st.judge(IID, _tone(40.0, tag=1))
    assert seen == [st.MAX_SECONDS * ua.RATE * ua.BYTES_PER_SAMPLE]


def test_failures_never_raise(root, caplog):
    _switches(root, archive=True)
    _enroll()
    with caplog.at_level("WARNING"):
        with patch.object(st, "members", side_effect=RuntimeError("boom")):
            assert st.judge(IID, _tone(3.0)) == st.NO_TAG
        with patch.object(ua, "member_reference_audio", side_effect=OSError("disk full")):
            assert st.prewarm(IID) is None                  # 会话开始时的预建：坏了也不抛
            assert st.profile(IID, wait=True) is None       # 建不出来就是不建
    assert "speaker tag judge failed" in caplog.text
    assert "speaker registry build failed" in caplog.text
    with patch(_EMBED, _fake_embed):                       # 没算建完：下一次会重试
        assert st.profile(IID, wait=True)["n"] == 4


# ── 4b. 声纹注册表（2026-12-21 zhp「不能仅针对于浩普，这个应该是一个变量」）────────


def _enroll_member(iid: str, name: str, start: int, tag: int, n: int = 4) -> None:
    """给成员 name 存 n 句带音频的标注（标注值 = 名字本身）。要先开存档。"""
    for k in range(1, n + 1):
        ua.capture(iid, start + k, f"{name}的第{k}句。", "说话人",
                   _tone(2.5 + 0.1 * (k % 5), tag=tag), at=1_700_000_200 + start + k)
        ua.set_label(iid, start + k, name)


def test_a_named_member_is_registered_and_recognized(root, monkeypatch):
    """标「张三」的句子注册成成员：他的话认领出「张三」，主人的认「浩普」，谁都不像
    的照样「其他说话人」——判定基于注册表，不写死人名（who=me 的意思是「认出的
    注册成员」，名字在 name/label 里）。"""
    _switches(root, archive=True, tag=True)
    _enroll()
    _named(monkeypatch, "浩普")
    _enroll_member(IID, "张三", 200, 7)
    with patch(_EMBED, _fake_embed):
        assert st.profile(IID, wait=True)["n"] == 4            # 主人那一条照旧
        assert set(st.members(IID)) == {"浩普", "张三"}
        mine = st.judge(IID, _tone(3.0, tag=1))
        assert (mine["who"], mine["name"], mine["label"]) == ("me", "浩普", "浩普")
        hers = st.judge(IID, _tone(3.0, tag=7))
        assert (hers["who"], hers["name"], hers["label"]) == ("me", "张三", "张三")
        other = st.judge(IID, _tone(3.0, tag=2))
        assert (other["who"], other["label"]) == ("other", OTHER_SPEAKER_NAME)
    roster = {r["name"]: r for r in st.roster(IID)}
    assert roster["浩普"]["active"] is True and roster["浩普"]["n"] == 4
    assert roster["张三"]["active"] is True and roster["张三"]["n"] == 4
    assert list(roster)[0] == "浩普"                            # 主人排最前


def test_a_member_below_min_ref_is_listed_but_not_recognized(root, monkeypatch):
    """新成员句数不够（< MIN_REF）：名册里列得出（能继续标），认领还认不出他。"""
    _switches(root, archive=True, tag=True)
    _enroll()
    _named(monkeypatch, "浩普")
    _enroll_member(IID, "张三", 200, 7, n=3)
    with patch(_EMBED, _fake_embed):
        st.profile(IID, wait=True)
        assert set(st.members(IID)) == {"浩普"}
        tag = st.judge(IID, _tone(3.0, tag=7))
        assert (tag["who"], tag["label"]) == ("other", OTHER_SPEAKER_NAME)
    roster = {r["name"]: r for r in st.roster(IID)}
    assert roster["张三"]["n"] == 3 and roster["张三"]["active"] is False


def test_unlabeling_the_last_rows_retires_a_member(root, monkeypatch):
    """成员的标注全取消 → 他的档案从注册表里退场（成员随标注生灭，不是永久占位）。"""
    _switches(root, archive=True, tag=True)
    _enroll()
    _named(monkeypatch, "浩普")
    _enroll_member(IID, "张三", 200, 7)
    with patch(_EMBED, _fake_embed):
        assert set(st.members(IID, wait=True)) == {"浩普", "张三"}
        for rid in range(201, 205):
            ua.set_label(IID, rid, "")
        assert set(st.members(IID, wait=True)) == {"浩普"}


# ── 5. 钩子：成句 → 出队（声纹关着 = 真机现状）────────────────────────────


@pytest.fixture
def voice(root, monkeypatch):
    """裸会话（跳过 ASR 连接）；声纹强制关。返回 (造会话的函数, 真的 start)。"""
    from infrastructure.perception import web_voice
    from infrastructure.perception.config import PerceptionConfig

    monkeypatch.setattr(web_voice, "_project_root_for_test", root, raising=False)
    monkeypatch.setenv("DL_VOICEPRINT_OFF", "1")
    real_start = web_voice.WebVoiceSession.start
    pushed: list[dict] = []

    def make(customer: str = ""):
        with patch.object(web_voice.WebVoiceSession, "start", return_value=True):
            return web_voice.WebVoiceSession(
                IID, push_client=pushed.append, customer=customer,
                config=PerceptionConfig(enabled=True, asr_provider="glm",
                                        stream_asr_provider="volc_sauc"))

    return make, real_start


def _ring(s, *tags: int, seconds: float = 3.0) -> list[int]:
    """环里按顺序放几段音频，每段 seconds 秒、开头样本写着 tag。返回各段起点 ms。"""
    s._pcm_ring = bytearray(b"".join(_tone(seconds, tag=t) for t in tags))
    s._pcm_dropped = 0
    s._stream_zero_ring_byte = 0
    return [i * int(seconds * 1000) for i in range(len(tags))]


def _say(s, calls: list, text: str, bg_ms: int, ed_ms: int, *, flush: bool = True) -> None:
    """一句话成句（→ 出队）：通道入口收到的参数记进 calls。"""
    from infrastructure.perception import web_voice

    with patch("domain.lifecycle.voice_channel.submit_voice_channel_message",
               lambda **k: calls.append(k) or {"inserted": True, "event_id": 7, "row_id": len(calls)}), \
         patch.object(web_voice, "is_tts_active", return_value=False):
        s._on_sentence(text, bg_ms=bg_ms, ed_ms=ed_ms)
        if flush:
            s._flush_pending(force=True)


def _ready(voice, root, monkeypatch):
    """开关开着、「我的声音」建好、声纹库里我叫浩普；返回会话。"""
    _switches(root, archive=True, tag=True)
    _enroll()
    _named(monkeypatch, "浩普")
    s = voice[0]()
    with patch(_EMBED, _fake_embed):
        st.prewarm(IID)
    return s


def test_switch_off_leaves_the_voice_path_untouched(voice, root, monkeypatch):
    _switches(root, archive=True, tag=False)
    _enroll()
    _named(monkeypatch, "浩普")
    s = voice[0]()
    start = _ring(s, 1)[0]
    calls: list[dict] = []
    with patch(_EMBED, _bomb):                            # 关着：一次声纹都不提
        _say(s, calls, "帮我查个东西。", start, start + 3000)
    assert len(calls) == 1 and calls[0]["speaker_label"] == UNKNOWN_SPEAKER_NAME
    assert calls[0]["text"] == "说话人：帮我查个东西。"    # 和以前一模一样
    assert s._current_speaker_tag == {}


def test_my_sentence_goes_out_under_my_name(voice, root, monkeypatch):
    s = _ready(voice, root, monkeypatch)
    start = _ring(s, 1)[0]
    calls: list[dict] = []
    with patch(_EMBED, _fake_embed):
        _say(s, calls, "帮我查个东西。", start, start + 3000, flush=False)
        _settle(s)                                          # 判完（投出前就绪）
        _flush_drafts(s, calls)
    assert len(calls) == 1
    assert (calls[0]["speaker_label"], calls[0]["text"]) == ("浩普", "浩普：帮我查个东西。")
    assert s._current_speaker_tag["who"] == "me"
    assert s._pending_speaker_tag == {}                   # 出队后归属槽清空
    # 只加不改：旧声纹分支的东西一个没碰
    assert s._current_speaker_id == "" and s._annotatables == {} and s._utt_pcm_chunks == []


def test_someone_else_goes_out_as_other_speaker_and_is_still_delivered(voice, root, monkeypatch):
    """结论在投出前就绪（说话过程中已判好）→ 投出只取现成的：别人的话标「其他说话人」、
    照常送到（不拦）。"""
    s = _ready(voice, root, monkeypatch)
    start = _ring(s, 2)[0]
    calls: list[dict] = []
    with patch(_EMBED, _fake_embed):
        _say(s, calls, "帮我查个东西。", start, start + 3000, flush=False)   # 成句：声纹后台判
        _settle(s)                                                          # 判完（投出前就绪）
        _flush_drafts(s, calls)
    assert len(calls) == 1                                 # 不拦：照常送到
    assert (calls[0]["speaker_label"], calls[0]["text"]) == (OTHER_SPEAKER_NAME, "其他说话人：帮我查个东西。")
    assert s._current_speaker_tag == {
        "who": "other", "name": "", "why": "", "score": -1.0, "line": 0.55,
        "n_ref": 4, "label": OTHER_SPEAKER_NAME}


def test_a_mixture_during_her_playback_is_tagged_mixed_not_other(voice, root, monkeypatch):
    """她播报的余音混进这句话（像度落灰区 0.40~0.55）：不冤标成「其他说话人」，
    按实情标「混」（2026-12-19 早实弹：他在麦前的话 0.538~0.549，差 0.012 没过线）。"""
    s = _ready(voice, root, monkeypatch)
    start = _ring(s, 5)[0]                                # 0.46：灰区
    calls: list[dict] = []
    s._last_playback_signal_at = time.time()              # 她刚推过流：回声嫌疑窗内
    with patch(_EMBED, _fake_embed):
        _say(s, calls, "我在她说话时插一句。", start, start + 3000, flush=False)
        _settle(s)                                                          # 判完（投出前就绪）
        _flush_drafts(s, calls)
    assert len(calls) == 1                                 # 只标不拦：照常送到
    assert (calls[0]["speaker_label"],
            calls[0]["text"]) == (st.MIXED_SPEAKER_NAME, f"{st.MIXED_SPEAKER_NAME}：我在她说话时插一句。")
    assert s._current_speaker_tag["who"] == "mixed"


def test_a_mixture_score_without_playback_stays_other(voice, root, monkeypatch):
    """同样的像度但她没在播报：没有「余音混进来」这回事，照旧标「其他说话人」。"""
    s = _ready(voice, root, monkeypatch)
    start = _ring(s, 5)[0]
    calls: list[dict] = []
    with patch(_EMBED, _fake_embed):
        _say(s, calls, "她没说话时的一句。", start, start + 3000, flush=False)
        _settle(s)                                                          # 判完（投出前就绪）
        _flush_drafts(s, calls)
    assert (calls[0]["speaker_label"],
            calls[0]["text"]) == (OTHER_SPEAKER_NAME, "其他说话人：她没说话时的一句。")


def test_a_change_of_speaker_splits_the_utterance(voice, root, monkeypatch):
    s = _ready(voice, root, monkeypatch)
    a, b = _ring(s, 1, 2)
    calls: list[dict] = []
    with patch(_EMBED, _fake_embed):
        _say(s, calls, "我说的一句。", a, a + 3000, flush=False)      # 只成句：积压着（声纹在后台判）
        _settle(s)                                                   # 判完 → 它就是这段话的结论
        assert s._pending_speaker_tag["who"] == "me"
        _say(s, calls, "旁人接的一句。", b, b + 3000)                  # 成句时发现换了人
    assert [(c["speaker_label"], c["text"]) for c in calls] == [
        ("浩普", "浩普：我说的一句。"), (OTHER_SPEAKER_NAME, "其他说话人：旁人接的一句。")]


def test_a_mixture_stands_between_my_sentences_as_its_own_message(voice, root, monkeypatch):
    """zhp 2026-12-21「有背景声音的时候，我也说话……两个句子分开的是最好的」：
    我 → 混 → 我 三连句同一轮连续来，混句单独成一条消息，
    不跟前后任何一边并成一条。"""
    s = _ready(voice, root, monkeypatch)
    a, m, b = _ring(s, 1, 5, 1)                    # 1=我（0.88+），5=灰区（0.46）
    calls: list[dict] = []
    s._last_playback_signal_at = time.time()       # 她刚推过流：灰区判「混」
    with patch(_EMBED, _fake_embed):
        _say(s, calls, "我说前一句。", a, a + 3000, flush=False)    # 积压：浩普
        _say(s, calls, "混进来的半句。", m, m + 3000, flush=False)  # 换人 → 我那条先出
        _say(s, calls, "我接着说。", b, b + 3000)                   # 换人 → 混那条自己出
    assert [(c["speaker_label"], c["text"]) for c in calls] == [
        ("浩普", "浩普：我说前一句。"),
        (st.MIXED_SPEAKER_NAME, f"{st.MIXED_SPEAKER_NAME}：混进来的半句。"),
        ("浩普", "浩普：我接着说。"),
    ]


def test_two_mixtures_in_a_row_stay_one_message(voice, root, monkeypatch):
    """同一场播报里连着两句混：同一场混音合成一条，不拆成两条小的。"""
    s = _ready(voice, root, monkeypatch)
    a, b = _ring(s, 5, 5)
    calls: list[dict] = []
    s._last_playback_signal_at = time.time()
    with patch(_EMBED, _fake_embed):
        _say(s, calls, "混进来半句。", a, a + 3000, flush=False)
        _say(s, calls, "混进来又半句。", b, b + 3000)
    assert len(calls) == 1 and calls[0]["speaker_label"] == st.MIXED_SPEAKER_NAME
    assert "混进来又半句。" in calls[0]["text"]


# ── 别人话的攒批（2026-12-21 zhp「多句话能说在一起，避免形成多个事件」）────────


def test_unknown_chatter_is_batched_into_one_message(voice, root, monkeypatch):
    """旁人连着几句攒成一个事件；他一开口，攒着的先合条送出、他的紧跟着秒到。"""
    s = _ready(voice, root, monkeypatch)
    _switches(root, archive=True, tag=True, batch=True)   # _ready 里那次不带攒批，补上
    a, b, c = _ring(s, 2, 2, 1)                    # 旁人、旁人、我
    calls: list[dict] = []
    with patch(_EMBED, _fake_embed):
        _say(s, calls, "旁人一句。", a, a + 3000, flush=False)
        _settle(s)                                                  # 判完（投出前就绪）
        _flush_drafts(s, calls)
        assert len(calls) == 0 and s._batch_queue().pending() == 1    # 攒着，没送
        _say(s, calls, "旁人又一句。", b, b + 3000, flush=False)
        _settle(s)
        _flush_drafts(s, calls)
        assert len(calls) == 0 and s._batch_queue().pending() == 2
        _say(s, calls, "我插一句。", c, c + 3000, flush=False)
        _settle(s)
        _flush_drafts(s, calls)
    assert len(calls) == 2                                          # 合条 + 我的
    assert calls[0]["text"] == "其他说话人：旁人一句。\n旁人又一句。"   # 只留一个抬头
    assert calls[0]["speaker_label"] == OTHER_SPEAKER_NAME
    assert calls[1]["text"] == "浩普：我插一句。"


def test_batch_off_means_untouched(voice, root, monkeypatch):
    """开关关着（缺省）：和现在一模一样，一句一投。"""
    _switches(root, archive=True, tag=True, batch=False)
    _enroll()
    _named(monkeypatch, "浩普")
    s = voice[0]()
    a, b = _ring(s, 2, 2)
    calls: list[dict] = []
    with patch(_EMBED, _fake_embed):
        _say(s, calls, "旁人一句。", a, a + 3000)
        _say(s, calls, "旁人又一句。", b, b + 3000)
    assert len(calls) == 2 and s._batch_queue().pending() == 0


def test_gray_and_named_sentences_are_never_held(voice, root, monkeypatch):
    """灰区（可能是他离远的软话）和点名的话永不攒；判不了的短句按认不出攒。"""
    s = _ready(voice, root, monkeypatch)
    _switches(root, archive=True, tag=True, batch=True)   # _ready 里那次不带攒批，补上
    a, b = _ring(s, 5, 5)                          # 0.46：灰区
    calls: list[dict] = []
    s._last_playback_signal_at = time.time()       # 她刚推过流：灰区判「混」
    with patch(_EMBED, _fake_embed):
        _say(s, calls, "灰区的一句。", a, a + 3000, flush=False)
        _settle(s)                                                  # 判完（投出前就绪）
        _flush_drafts(s, calls)
        assert len(calls) == 1 and s._batch_queue().pending() == 0    # 秒到
    with patch(_EMBED, _fake_embed), \
            patch.object(s, "_interrupt_triggered", return_value=True):
        _say(s, calls, "小满，听到的帮我记一下。", b, b + 3000, flush=False)
        _settle(s)
        _flush_drafts(s, calls)
        assert len(calls) == 2 and s._batch_queue().pending() == 0    # 点名不攒


def test_batch_never_engages_without_the_tagger(voice, root, monkeypatch):
    """说话人标注关着：分不出类就一个都不攒（哪怕攒批开关开着）。"""
    _switches(root, archive=True, tag=False, batch=True)
    _enroll()
    _named(monkeypatch, "浩普")
    s = voice[0]()
    a = _ring(s, 2)[0]
    calls: list[dict] = []
    with patch(_EMBED, _bomb):                     # 标注关着连声纹都不提
        _say(s, calls, "旁人一句。", a, a + 3000)
    assert len(calls) == 1                         # 照旧逐句投递


def test_the_same_speaker_keeps_one_utterance(voice, root, monkeypatch):
    s = _ready(voice, root, monkeypatch)
    a, b = _ring(s, 1, 1)
    calls: list[dict] = []
    with patch(_EMBED, _fake_embed):
        _say(s, calls, "我说的一句。", a, a + 3000, flush=False)
        _say(s, calls, "我又说一句。", b, b + 3000)
    assert len(calls) == 1                                 # 同一个人连着说：不隔断
    assert calls[0]["speaker_label"] == "浩普"
    assert calls[0]["text"].startswith("浩普：我说的一句。") and "我又说一句。" in calls[0]["text"]


def test_a_sentence_too_short_to_judge_joins_the_open_utterance(voice, root, monkeypatch):
    s = _ready(voice, root, monkeypatch)
    a, b = _ring(s, 1, 2)
    calls: list[dict] = []
    with patch(_EMBED, _fake_embed):
        _say(s, calls, "我说的一句。", a, a + 3000, flush=False)
        _say(s, calls, "嗯。", b, b + 400)                   # 0.4 秒：切不出可判的音频
        assert s._current_speaker_tag["why"] == "short"
    assert len(calls) == 1 and calls[0]["speaker_label"] == "浩普"   # 跟着积压走


def test_customer_sessions_are_not_tagged(voice, root, monkeypatch):
    _switches(root, archive=True, tag=True)
    _enroll()
    _named(monkeypatch, "浩普")
    s = voice[0](customer="c1")
    start = _ring(s, 1)[0]
    calls: list[dict] = []
    with patch(_EMBED, _bomb):                             # 客户匿名会话：连声纹都不提
        _say(s, calls, "帮我查个东西。", start, start + 3000)
    assert len(calls) == 1 and calls[0]["speaker_label"] == UNKNOWN_SPEAKER_NAME
    assert s._current_speaker_tag == {}


def test_without_my_voice_the_placeholder_stays_and_it_says_so_once(voice, root, caplog):
    """「是我」还不够 4 句：不标，仍是「说话人」；日志里提醒一次，不刷屏。"""
    _switches(root, archive=False, tag=True)
    s = voice[0]()
    a, b = _ring(s, 1, 1)
    calls: list[dict] = []
    with caplog.at_level("INFO"), patch(_EMBED, _fake_embed):
        _say(s, calls, "第一句。", a, a + 3000)
        _say(s, calls, "第二句。", b, b + 3000)
    assert [c["speaker_label"] for c in calls] == [UNKNOWN_SPEAKER_NAME] * 2
    assert sum("speaker tag: no profile yet" in r.getMessage() for r in caplog.records) == 1


def test_a_tagging_failure_never_breaks_delivery(voice, root, monkeypatch, caplog):
    s = _ready(voice, root, monkeypatch)
    start = _ring(s, 1)[0]
    calls: list[dict] = []
    with caplog.at_level("WARNING"), patch.object(st, "judge", side_effect=RuntimeError("boom")):
        _say(s, calls, "帮我查个东西。", start, start + 3000, flush=False)
        _settle(s)                                          # 后台那一刀出错（判不了）
        _flush_drafts(s, calls)
    assert len(calls) == 1 and calls[0]["speaker_label"] == UNKNOWN_SPEAKER_NAME   # 话照常送到
    assert "web-voice speaker tag failed" in caplog.text


def test_tagging_steps_aside_when_the_old_voiceprint_branch_is_on(voice, root, monkeypatch):
    """旧声纹分支开着 = 归它管，说话人标注不插手（只加不改）。"""
    from infrastructure.perception import web_voice

    s = _ready(voice, root, monkeypatch)
    monkeypatch.delenv("DL_VOICEPRINT_OFF")
    monkeypatch.setattr(web_voice, "_voiceprint_disabled_by_cfg", lambda: False)
    start = _ring(s, 1)[0]
    calls: list[dict] = []
    with patch.object(web_voice.WebVoiceSession, "_tag_speaker") as tag, \
         patch(_EMBED, lambda pcm: None):
        _say(s, calls, "帮我查个东西。", start, start + 3000)
    tag.assert_not_called()
    assert s._current_speaker_tag == {}


def test_session_start_builds_my_voice_in_the_background(voice, root, monkeypatch):
    make, real_start = voice
    _switches(root, archive=True, tag=True)
    _enroll()
    s = make()
    s._cloud_lazy, s._doubao_ready = True, True
    with patch(_EMBED, _fake_embed):
        assert real_start(s) is True
        assert _wait_done()["n"] == 4                      # 还没说话就建好了


def test_session_start_does_nothing_when_the_switch_is_off(voice, root, monkeypatch):
    make, real_start = voice
    _switches(root, archive=True, tag=False)
    _enroll()
    s = make()
    s._cloud_lazy, s._doubao_ready = True, True
    with patch(_EMBED, _bomb):
        assert real_start(s) is True
        time.sleep(0.2)
    assert st._profiles == {}


# ── 6. 「其他说话人」不是人名 ─────────────────────────────────────────────


def test_other_speaker_is_not_a_name_and_never_becomes_one(root, monkeypatch):
    assert is_placeholder_speaker_name(OTHER_SPEAKER_NAME)
    from domain.contacts import get_contact, get_or_create_stub
    from domain.lifecycle.voice_channel import _register_voice_contact

    monkeypatch.setattr(_REGISTRY, lambda iid: _Registry(""))
    stub = get_or_create_stub("voice", "zhp", kind="human")
    _register_voice_contact(IID, "zhp", OTHER_SPEAKER_NAME, "")       # 旁人的一句话
    assert (get_contact(stub["id"])["name"] or "") == ""              # 没被写成联系人名
    _register_voice_contact(IID, "zhp", "浩普", "")                    # 我的一句话：补上名字
    assert get_contact(stub["id"])["name"] == "浩普"
    _register_voice_contact(IID, "zhp", OTHER_SPEAKER_NAME, "")       # 之后旁人再说话
    assert get_contact(stub["id"])["name"] == "浩普"                  # 名字不被占位刷掉


def test_the_ledger_row_carries_the_name_the_tagger_gave(root, monkeypatch):
    from domain.lifecycle.voice_channel import record_voice_inbound
    from domain.messages import messages_db_path

    _named(monkeypatch, "浩普")
    row_me, ins_me = record_voice_inbound(instance_id=IID, text="浩普：帮我查个东西。",
                                          speaker_label="浩普", sender_id="zhp", sender_name="对方")
    row_other, ins_other = record_voice_inbound(instance_id=IID, text="其他说话人：旁人的一句。",
                                                speaker_label=OTHER_SPEAKER_NAME,
                                                sender_id="zhp", sender_name="对方")
    assert ins_me and ins_other and row_me and row_other
    conn = sqlite3.connect(messages_db_path(IID))
    try:
        rows = dict(conn.execute("SELECT sender_name, text FROM messages ORDER BY id").fetchall())
    finally:
        conn.close()
    assert rows == {"浩普": "帮我查个东西。", OTHER_SPEAKER_NAME: "旁人的一句。"}   # 前缀剥掉、名字留在行上


# ── 8. 打断资格：只有我的话能打断（2026-12-18 zhp）────────────────────────
# 打断要在他刚开口那一刻判，而声纹要话说够了才认得出人：边说边判，认出一次就定论。


def _end_tag(pcm: bytes, tag: int) -> bytes:
    """把这段音频最后一个样本改写成 tag（给「按最后一个样本分是谁」的桩用）。"""
    return pcm[:-2] + np.int16(tag).tobytes()


def _last_sample_embed(pcm: bytes) -> np.ndarray:
    """桩声纹（按最后一个样本分是谁）：演「开头不像我、说着说着像了」。"""
    v = np.zeros(8)
    v[0], v[1] = _DIRS[int(np.frombuffer(pcm[-2:], dtype=np.int16)[0])]
    return v / np.linalg.norm(v)


def _chunks(seconds: float, tag: int) -> bytes:
    """每半秒一段、每段开头都写着 tag 的音频（任何半秒边界开头的窗口都认得出是谁）。"""
    return b"".join(_tone(0.5, tag=tag) for _ in range(int(seconds * 2)))


class _Counter:
    """记 embed 被调了几次、每次拿到多长的音频。"""

    def __init__(self, fn=_fake_embed) -> None:
        self.fn, self.sizes = fn, []

    def __call__(self, pcm: bytes) -> np.ndarray:
        self.sizes.append(len(pcm))
        return self.fn(pcm)


_RATE_B = ua.RATE * ua.BYTES_PER_SAMPLE


def test_the_probe_waits_until_there_is_enough_speech(voice, root, monkeypatch):
    s = _ready(voice, root, monkeypatch)
    counter = _Counter()
    probe = st.SpeechProbe()
    with patch(_EMBED, counter):
        assert probe.feed(IID, _tone(0.4, tag=1)) == st.PENDING       # 才 0.4 秒：先不判
        assert probe.feed(IID, _tone(0.59, tag=1)) == st.PENDING
        assert counter.sizes == []                                    # 一次声纹都没提
        assert probe.feed(IID, _tone(0.6, tag=1)) == st.ME            # 够 0.6 秒：认出来了
    assert counter.sizes == [int(0.6 * _RATE_B)] and probe.decided
    assert st.EARLY_MIN_SECONDS == 0.6 and st.MIN_SECONDS == 1.0      # 标注仍要 1 秒，只有抢话可以更短


def test_recognised_once_is_final_and_costs_one_voiceprint(voice, root, monkeypatch):
    s = _ready(voice, root, monkeypatch)
    counter = _Counter()
    probe = st.SpeechProbe()
    with patch(_EMBED, counter):
        assert probe.feed(IID, _tone(1.0, tag=1)) == st.ME
        assert probe.feed(IID, _tone(2.0, tag=2)) == st.ME            # 之后声音变了也不再判
    assert len(counter.sizes) == 1


def test_the_probe_keeps_listening_while_it_does_not_recognise_me_yet(voice, root, monkeypatch):
    s = _ready(voice, root, monkeypatch)
    counter = _Counter(_last_sample_embed)
    probe = st.SpeechProbe()
    other_then_me = _end_tag(_tone(1.0, tag=2), 2) + _end_tag(_tone(0.5, tag=1), 1)
    with patch(_EMBED, counter):
        assert probe.feed(IID, other_then_me[:32000]) == st.OTHER     # 头 1 秒不像我：先不停
        assert not probe.decided
        assert probe.feed(IID, other_then_me[:38400]) == st.OTHER     # 才多 0.2 秒：沿用，不重算
        assert len(counter.sizes) == 1
        assert probe.feed(IID, other_then_me) == st.ME                # 1.5 秒：认出来了
    assert len(counter.sizes) == 2 and probe.decided


def test_the_probe_gives_up_after_four_seconds(voice, root, monkeypatch):
    s = _ready(voice, root, monkeypatch)
    counter = _Counter()
    probe = st.SpeechProbe()
    with patch(_EMBED, counter):
        for seconds in (1.0, 1.5, 2.0, 2.5, 3.0, 3.5):
            assert probe.feed(IID, _chunks(seconds, 2)) == st.OTHER
            assert not probe.decided
        assert probe.feed(IID, _chunks(4.0, 2)) == st.OTHER            # 说满 4 秒：定论不是我
        assert probe.feed(IID, _chunks(5.0, 1)) == st.OTHER            # 之后不再看
    assert len(counter.sizes) == 7


def test_the_probe_only_listens_to_the_last_three_seconds(voice, root, monkeypatch):
    s = _ready(voice, root, monkeypatch)
    counter = _Counter()
    probe = st.SpeechProbe()
    with patch(_EMBED, counter):
        assert probe.feed(IID, _chunks(3.5, 1)) == st.ME
    assert counter.sizes == [3 * _RATE_B]                             # 限住提声纹的耗时


def test_the_probe_says_cannot_judge_without_my_voice(voice, root, monkeypatch):
    _switches(root, archive=True, tag=True)                            # 一句「是我」都没标
    s = voice[0]()
    counter = _Counter(_bomb)
    probe = st.SpeechProbe()
    with patch(_EMBED, counter):
        assert probe.feed(IID, _tone(1.0, tag=2)) is None              # 「我的声音」还没建起来
        assert probe.feed(IID, _tone(1.5, tag=2)) is None
        assert probe.feed(IID, _tone(2.0, tag=2)) is None              # 两次判不了：不再试
    assert counter.sizes == []


def test_at_sentence_end_the_whole_sentence_is_judged_once_more(voice, root, monkeypatch):
    s = _ready(voice, root, monkeypatch)
    counter = _Counter()
    probe = st.SpeechProbe()
    with patch(_EMBED, counter):
        assert probe.feed(IID, _tone(1.0, tag=2)) == st.OTHER          # 开头不像我
        assert probe.feed(IID, _tone(6.0, tag=1), final=True) == st.ME  # 说完了：拿整句再判一次
    assert counter.sizes[-1] == 6 * _RATE_B and probe.decided
    other = st.SpeechProbe()
    with patch(_EMBED, counter):
        assert other.feed(IID, _tone(0.5, tag=2), final=True) is None   # 说完了还不够长：判不了
    assert other.decided is False and len(counter.sizes) == 2          # 太短的那次一声纹都没提


def test_the_probe_never_raises(voice, root, monkeypatch, caplog):
    _ready(voice, root, monkeypatch)

    def _broken(iid, pcm):
        raise RuntimeError("boom")

    probe = st.SpeechProbe()
    with patch.object(st, "judge", _broken):
        assert probe.feed(IID, _tone(1.5, tag=1)) is None
    assert "speaker early judge failed" in caplog.text


def _speaking(s) -> None:
    """小满正拿着发言权（正在播报）。判定门切到发言权模型（真机就是它管：web_voice.gates=floor）。"""
    s._set_gates("floor")
    s._core.segment_sent(0, "小满正在念的一段话。")
    assert s._core.playback(True).blocked is False
    assert s._core.holder.value == "agent"


def test_anyone_can_interrupt_when_the_scope_says_anyone(voice, root, monkeypatch):
    s = _ready(voice, root, monkeypatch)
    _speaking(s)
    _ring(s, 2)
    s._barge_scope = "anyone"
    with patch(_EMBED, _bomb):                                         # 不判声纹
        assert s._other_allowed("旁人随口说的一句", bg_ms=0, bg_abs=0) is True


def test_while_she_is_not_speaking_anyone_can_take_the_floor(voice, root, monkeypatch):
    s = _ready(voice, root, monkeypatch)
    _ring(s, 2)
    assert s._core.holder.value == "nobody"
    with patch(_EMBED, _bomb):                                         # 她没在说：不判
        assert s._other_allowed("旁人随口说的一句", bg_ms=0, bg_abs=0) is True


def test_my_speech_qualifies_to_interrupt_and_someone_elses_does_not(voice, root, monkeypatch):
    s = _ready(voice, root, monkeypatch)
    _speaking(s)
    with patch(_EMBED, _fake_embed):
        _ring(s, 1)
        assert s._other_allowed("我来说两句", bg_ms=0, bg_abs=0) is True
        s._speech_probe = None
        _ring(s, 2)
        assert s._other_allowed("旁人随口说的一句", bg_ms=0, bg_abs=0) is False


def test_registered_scope_means_only_me_on_this_line(voice, root, monkeypatch):
    s = _ready(voice, root, monkeypatch)
    _speaking(s)
    s._barge_scope = "registered"
    with patch(_EMBED, _fake_embed):
        _ring(s, 2)
        assert s._other_allowed("旁人随口说的一句", bg_ms=0, bg_abs=0) is False


def test_too_early_to_tell_means_wait_not_allow(voice, root, monkeypatch):
    s = _ready(voice, root, monkeypatch)
    _speaking(s)
    s._pcm_ring = bytearray(_tone(0.4, tag=2))                         # 才开口 0.4 秒
    s._pcm_dropped, s._stream_zero_ring_byte = 0, 0
    with patch(_EMBED, _bomb):
        assert s._other_allowed("旁人", bg_ms=0, bg_abs=0) is False    # 先不停，等判出来
    s._pcm_ring = bytearray()                                          # 刚开口、音频还没进环
    with patch(_EMBED, _bomb):
        assert s._other_allowed("旁人", bg_ms=0, bg_abs=0) is False    # 同样先不停（不是放行）


def test_stop_words_and_calling_her_name_bypass_the_voiceprint(voice, root, monkeypatch):
    s = _ready(voice, root, monkeypatch)
    _speaking(s)
    _ring(s, 2)                                                        # 明明是旁人的声音
    s._agent_names = ("小满",)
    with patch(_EMBED, _bomb):                                         # 一声纹都不提
        assert s._other_allowed("停一下", bg_ms=0, bg_abs=0) is True
        assert s._other_allowed("别说了", bg_ms=0, bg_abs=0) is True
        assert s._other_allowed("等一下", bg_ms=0, bg_abs=0) is True
        assert s._other_allowed("小满", bg_ms=0, bg_abs=0) is True


def test_without_my_voice_or_audio_it_falls_back_to_allowed(voice, root, monkeypatch):
    _switches(root, archive=True, tag=True)                            # 「我的声音」没建起来
    s = voice[0]()
    _speaking(s)
    _ring(s, 2)
    with patch(_EMBED, _bomb):
        assert s._other_allowed("旁人", bg_ms=0, bg_abs=0) is True     # 判不了 = 放行
        assert s._other_allowed("旁人") is True                        # 对不上开口起点


def test_when_the_tag_line_is_off_the_gate_is_off(voice, root, monkeypatch):
    _switches(root, archive=True, tag=False)
    _enroll()
    s = voice[0]()
    _speaking(s)
    _ring(s, 2)
    with patch(_EMBED, _bomb):
        assert s._other_allowed("旁人", bg_ms=0, bg_abs=0) is True     # 和从前一样：谁都能打断


def test_the_old_voiceprint_stays_in_charge_when_it_is_on(voice, root, monkeypatch):
    s = _ready(voice, root, monkeypatch)
    _speaking(s)
    _ring(s, 2)
    monkeypatch.delenv("DL_VOICEPRINT_OFF")
    with patch("infrastructure.perception.web_voice._voiceprint_disabled_by_cfg", return_value=False), \
            patch(_EMBED, _bomb), patch.object(s, "_speaker_is_user_now", return_value=False) as old:
        assert s._other_allowed("旁人", bg_ms=0, bg_abs=0) is False     # 旧声纹说了算
        old.return_value = None
        assert s._other_allowed("旁人", bg_ms=0, bg_abs=0) is True


def _pushed(s) -> list[dict]:
    """会话推给页面的下行事件（voice 夹具把 push_client 接在一个列表上）。"""
    events = s._push_client.__self__
    assert isinstance(events, list)
    return events


def _no_real_stop() -> tuple:
    """把停播 / 收声闸换成只记账：停播记进返回的列表。"""
    from infrastructure.perception import voice_output

    stops: list[str] = []
    return stops, patch.object(voice_output, "stop_playback",
                               side_effect=lambda **k: stops.append("stop") or True), \
        patch.object(voice_output, "arm_cut_signal", lambda *a, **k: None)


def test_her_speech_is_not_stopped_by_someone_else(voice, root, monkeypatch):
    s = _ready(voice, root, monkeypatch)
    _speaking(s)
    starts = _ring(s, 2)
    stops, stop_patch, arm_patch = _no_real_stop()
    with patch(_EMBED, _fake_embed), stop_patch, arm_patch:
        s._on_partial("旁人随口说的一句", key=starts[0])
    assert stops == [] and s._core.holder.value == "agent"              # 她接着说
    assert not [e for e in _pushed(s) if e.get("type") == "barge_in"]
    assert [e for e in _pushed(s) if e.get("type") == "partial"]        # 转写照常有（只标不拦）


def test_her_speech_stops_when_i_speak(voice, root, monkeypatch):
    s = _ready(voice, root, monkeypatch)
    _speaking(s)
    starts = _ring(s, 1)
    stops, stop_patch, arm_patch = _no_real_stop()
    with patch(_EMBED, _fake_embed), stop_patch, arm_patch:
        s._on_partial("我来说两句", key=starts[0])
    assert stops == ["stop"] and s._core.holder.value == "other"        # 停了，发言权到我
    assert [e for e in _pushed(s) if e.get("type") == "barge_in"]


def test_i_can_still_interrupt_after_a_slow_start(voice, root, monkeypatch):
    """头 1 秒没认出来 → 先不停；说到 1.5 秒认出来了 → 这时候停。"""
    s = _ready(voice, root, monkeypatch)
    _speaking(s)
    s._pcm_ring = bytearray(_end_tag(_tone(1.0, tag=2), 2))             # 开头不像我
    s._pcm_dropped, s._stream_zero_ring_byte = 0, 0
    stops, stop_patch, arm_patch = _no_real_stop()
    with patch(_EMBED, _last_sample_embed), stop_patch, arm_patch:
        s._on_partial("我来说两句", key=0)
        assert stops == [] and s._core.holder.value == "agent"
        s._pcm_ring += _end_tag(_tone(0.5, tag=1), 1)                  # 又说了半秒，像我了
        s._on_partial("我来说两句啊", key=0)
    assert stops == ["stop"] and s._core.holder.value == "other"


def test_a_short_utterance_still_interrupts_once_it_ends(voice, root, monkeypatch):
    """不到 0.6 秒的话判不了：说完了照旧打断（判不了 = 放行），只是晚一点。"""
    s = _ready(voice, root, monkeypatch)
    _speaking(s)
    s._pcm_ring = bytearray(_tone(0.5, tag=2))
    s._pcm_dropped, s._stream_zero_ring_byte = 0, 0
    calls: list[dict] = []
    stops, stop_patch, arm_patch = _no_real_stop()
    with patch(_EMBED, _bomb), stop_patch, arm_patch:                   # 太短：一声纹都不提
        _say(s, calls, "好的。", 0, 500)                                 # 两个字才够资格抢话
    # 两次停播：成句时打断门停一次，投出时再按「投出即停」作废旧内容一次
    # （2026-12-23 zhp「我说了新的一句话之后，之前投递的内容都不该再播」）。
    assert stops == ["stop", "stop"] and len(calls) == 1                  # 停了，话也照常送到


def test_the_gate_never_breaks_the_voice_path(voice, root, monkeypatch, caplog):
    s = _ready(voice, root, monkeypatch)
    _speaking(s)
    _ring(s, 2)
    calls: list[dict] = []
    stops, stop_patch, arm_patch = _no_real_stop()

    def _broken(iid, pcm):
        raise RuntimeError("boom")

    with patch.object(st.SpeechProbe, "feed", _broken), stop_patch, arm_patch:
        assert s._other_allowed("旁人", bg_ms=0, bg_abs=0) is True     # 出错 = 放行


def test_a_mixed_voice_still_interrupts_during_playback(voice, root, monkeypatch):
    """她播报的余音混在话里：像度到不了 0.55 但明显高于纯回声（灰区 0.40~0.55）
    → 算「可能是我」放行（2026-12-18 晚实弹：混音 0.37~0.54 全被线挡住，
    六次插话一次没打断成）。"""
    s = _ready(voice, root, monkeypatch)
    _speaking(s)
    stops, stop_patch, arm_patch = _no_real_stop()
    with patch(_EMBED, _fake_embed), stop_patch, arm_patch:
        _ring(s, 5)                              # 0.46：灰区
        assert s._other_allowed("让我说一句", bg_ms=0, bg_abs=0) is not False
        s._speech_probe = None
        _ring(s, 1)                              # 0.55 过线：照旧直接放行
        assert s._other_allowed("我插一句啊", bg_ms=0, bg_abs=0) is True


def test_pure_tts_residue_does_not_interrupt(voice, root, monkeypatch):
    """她自己的播报余音成的句（像度 ≤0.25）不算「可能是我」：不许自打断。"""
    s = _ready(voice, root, monkeypatch)
    _speaking(s)
    with patch(_EMBED, _fake_embed):
        _ring(s, 6)                              # 0.20：纯回声
        assert s._other_allowed("", bg_ms=0, bg_abs=0) is False
        s._speech_probe = None
        _ring(s, 2)                              # 纯旁人（≈0）：照旧挡住
        assert s._other_allowed("", bg_ms=0, bg_abs=0) is False


# ── 5b. 钩子：草稿先投（2026-12-23 zhp「声纹转写不准」实为没标）──────────────
# 「说完了」快路（人停+字停）把草稿先投出去、定稿后到：判「是谁」原先只挂在
# 定稿到达处，走这条路的句子就永远没判（真机 27 条里 15 条还显示「说话人」，
# 小满看到的前缀也是占位）。投出前补：停嘴静默满 0.25s 就在后台先算（提声纹
# 60~120ms，算在 0.5s 等待里），投出时同一句的结果在就用，不在才现算。


def _draft_feed(s, text: str, bg: int) -> None:
    """一段话还在转写（只有草稿、没定稿）：草稿入队（bg=环内开口字节位）。"""
    s._buf.feed_partial(text, bg=bg)


def _draft_flush(s, calls: list, text: str, bg: int) -> None:
    """一段话还在转写（只有草稿、没定稿）就被投出去：草稿入队 → 出队。
    通道入口收到的参数记进 calls。"""
    _draft_feed(s, text, bg)
    _flush_drafts(s, calls)


def _flush_drafts(s, calls: list) -> None:
    """把在等的草稿投出去。"""
    from infrastructure.perception import web_voice

    with patch("domain.lifecycle.voice_channel.submit_voice_channel_message",
               lambda **k: calls.append(k) or {"inserted": True, "event_id": 7, "row_id": len(calls)}), \
         patch.object(web_voice, "is_tts_active", return_value=False):
        s._flush_pending(force=True)


_PRE_ME = {"who": "me", "name": "浩普", "label": "浩普", "why": "", "score": 0.8, "line": 0.55, "n_ref": 4}


def test_a_draft_comes_out_with_whatever_is_ready_not_a_new_judgement(voice, root, monkeypatch):
    """纯草稿先投：投出时绝不现算（2026-12-23 zhp「绝不串着它」）。停嘴预算算好了
    就用它；一句话都还没判过 → 占位名照投，不占投递。"""
    s = _ready(voice, root, monkeypatch)
    _ring(s, 1)
    calls: list[dict] = []
    with patch(_EMBED, _bomb):                            # 投出时现算就炸
        _draft_flush(s, calls, "帮我查个东西", bg=0)
    assert len(calls) == 1
    assert (calls[0]["speaker_label"], calls[0]["text"]) == (
        UNKNOWN_SPEAKER_NAME, "说话人：帮我查个东西")


def test_a_draft_uses_the_speech_end_budget_when_it_has_one(voice, root, monkeypatch):
    """停嘴预算算过这句（在本句开始等之后）→ 投出直接用，不提声纹。"""
    s = _ready(voice, root, monkeypatch)
    _ring(s, 1)
    _draft_feed(s, "帮我查个东西", bg=0)
    s._tag_pre = {"bg": 0, "tag": dict(_PRE_ME), "at": time.time()}
    calls: list[dict] = []
    with patch(_EMBED, _bomb):
        _flush_drafts(s, calls)
    assert (calls[0]["speaker_label"], calls[0]["text"]) == ("浩普", "浩普：帮我查个东西")


def test_someone_elses_draft_goes_out_as_other_speaker(voice, root, monkeypatch):
    s = _ready(voice, root, monkeypatch)
    _ring(s, 2)
    _draft_feed(s, "旁人的一句话", bg=0)
    with patch(_EMBED, _fake_embed):
        s._pre_tag_speaker()                               # 停嘴预算：这句是别人
        s._tag_pre_th.join(timeout=3)
    calls: list[dict] = []
    with patch(_EMBED, _bomb):
        _flush_drafts(s, calls)
    assert len(calls) == 1                                 # 只标不拦：照常送到
    assert calls[0]["speaker_label"] == OTHER_SPEAKER_NAME and s._current_speaker_tag["who"] == "other"


def test_the_tag_the_definite_just_made_is_reused(voice, root, monkeypatch, caplog):
    """最常见的一种（2026-12-23 真机实测）：定稿先到、那一刻已经判过「是我」，草稿
    还在等 → 投出时直接用那次的结论，不再提声纹。此前每句都在投出时又算一遍，
    60~120ms 白压在投递路上。"""
    s = _ready(voice, root, monkeypatch)
    _ring(s, 1)
    _draft_feed(s, "帮我查个东西", bg=0)
    s._adopt_tag(dict(_PRE_ME))                            # 定稿路的判定（在这句开始等之后）
    assert s._current_speaker_tag_at >= s._buf.first_pending_at
    calls: list[dict] = []
    with patch(_EMBED, _bomb), caplog.at_level(logging.INFO):   # 再提一次声纹就炸
        _flush_drafts(s, calls)
    assert calls[0]["speaker_label"] == "浩普"
    assert "web-voice speaker tag at flush: source=definite" in caplog.text


def test_an_unjudged_sentence_carries_the_previous_name_instead_of_waiting(voice, root, monkeypatch):
    """这句还没判出来 → 沿用上一句的身份（zhp 2026-12-23：「0.5 秒之内没判出来，
    就认为跟上回上一个保持一致」）。投出一步不等、不现算。"""
    s = _ready(voice, root, monkeypatch)
    _ring(s, 1, 2)
    s._adopt_tag(dict(_PRE_ME))                            # 上一句判过：是我
    calls: list[dict] = []
    with patch(_EMBED, _bomb):
        _draft_flush(s, calls, "旁人接的话", bg=96000)
    assert calls[0]["speaker_label"] == "浩普"              # 沿用的，不是现算的


def test_the_result_precomputed_at_speech_end_is_used_without_recomputing(voice, root, monkeypatch, caplog):
    """停嘴时后台算好的同一句结果直接用：投出那一刻不再提声纹（不占投递时间）。
    认「是不是同一句」看时间——算在这句开始等之后才算数；不看开口起点：定稿到达时
    云端会微调句子起点，按起点认真机上 0 次命中。"""
    s = _ready(voice, root, monkeypatch)
    _ring(s, 1)
    _draft_feed(s, "帮我查个东西", bg=0)
    s._tag_pre = {"bg": 0, "tag": dict(_PRE_ME), "at": time.time()}
    calls: list[dict] = []
    with patch(_EMBED, _bomb), caplog.at_level(logging.INFO):   # 再提一次声纹就炸
        _flush_drafts(s, calls)
    assert calls[0]["speaker_label"] == "浩普" and s._current_speaker_tag["who"] == "me"
    assert "source=speech-end" in caplog.text and "(judged at speech end)" in caplog.text


def test_a_precomputed_result_from_before_the_wait_is_not_used(voice, root, monkeypatch):
    """上一句的预判结果不许安到下一句头上（它不是上一句的「结论」）。这句没有
    别的结论 → 占位名照投，绝不拿别人的判定顶。"""
    s = _ready(voice, root, monkeypatch)
    _ring(s, 1, 2)                                         # 前 3 秒是我，后 3 秒是旁人
    judged_at = time.time() - 0.05                         # 停嘴时给「我的那段」判的，很新
    s._tag_pre = {"bg": 0, "tag": dict(_PRE_ME), "at": judged_at}
    _draft_feed(s, "旁人接的话", bg=96000)                   # 这句从第二段开口（3s × 32000 字节），才开始等
    assert judged_at < s._buf.first_pending_at
    calls: list[dict] = []
    with patch(_EMBED, _bomb):
        _flush_drafts(s, calls)
    assert calls[0]["speaker_label"] == UNKNOWN_SPEAKER_NAME


def test_a_precomputed_result_that_is_too_old_is_not_used(voice, root, monkeypatch):
    """停了很久才投：预判太旧也不用（中间可能又说过话）。现算也判不了 → 保持占位。"""
    s = _ready(voice, root, monkeypatch)
    _draft_feed(s, "帮我查个东西", bg=0)
    s._tag_pre = {"bg": 0, "tag": dict(_PRE_ME), "at": time.time() - 60}
    s._pcm_ring = bytearray()                              # 环里没音频了 = 现算也判不了
    calls: list[dict] = []
    with patch(_EMBED, _bomb):
        _flush_drafts(s, calls)
    assert calls[0]["speaker_label"] == UNKNOWN_SPEAKER_NAME


def test_an_in_flight_background_judgement_is_not_waited_for_nor_recomputed(voice, root, monkeypatch):
    """预算那一刀还在算：投出一步不等（声纹不许占投递），也不另起一刀（重算排在它后面、
    只会更慢）——这句先带占位名走，晚到的结论不追改。"""
    s = _ready(voice, root, monkeypatch)
    _ring(s, 1)
    _draft_feed(s, "帮我查个东西", bg=0)
    gate, seen = threading.Event(), []

    def _slow_embed(pcm: bytes) -> np.ndarray:
        seen.append(1)
        gate.wait(3)
        return _fake_embed(pcm)

    calls: list[dict] = []
    with patch(_EMBED, _slow_embed):
        s._pre_tag_speaker()
        assert s._tag_pre_th is not None
        _flush_drafts(s, calls)
    assert (calls[0]["speaker_label"], calls[0]["text"]) == (UNKNOWN_SPEAKER_NAME, "说话人：帮我查个东西")
    assert len(seen) == 1                                  # 没有第二刀


def test_speech_end_starts_the_background_judgement(voice, root, monkeypatch):
    """停嘴静默满 0.25s：队列里有在等的话 → 后台把它判了，结果记下判定的时刻；
    后台线程只写结果，不碰会话别的状态。"""
    s = _ready(voice, root, monkeypatch)
    _ring(s, 1)
    t0 = time.time()
    _draft_feed(s, "帮我查个东西", bg=0)
    with patch(_EMBED, _fake_embed):
        s._pre_tag_speaker()
        th = s._tag_pre_th
        assert th is not None and th.name == "voice-speaker-tag-pre"
        th.join(timeout=3)
    assert s._tag_pre["tag"]["who"] == "me" and s._tag_pre["at"] >= t0
    assert s._current_speaker_tag == {}
    assert getattr(s, "_current_speaker_label", UNKNOWN_SPEAKER_NAME) == UNKNOWN_SPEAKER_NAME


def test_nothing_to_judge_means_no_thread(voice, root, monkeypatch):
    s = _ready(voice, root, monkeypatch)
    _ring(s, 1)
    with patch(_EMBED, _bomb):
        s._pre_tag_speaker()                               # 队列空：没东西可判
        assert s._tag_pre_th is None
        _draft_feed(s, "帮我查个东西", bg=0)
        _switches(root, archive=True, tag=False)           # 标注线关着：一次声纹都不提
        s._pre_tag_speaker()
    assert s._tag_pre_th is None


def test_a_failed_judgement_never_breaks_a_draft(voice, root, monkeypatch):
    """提声纹出错（停嘴预算那一刀炸了）= 这句没结论 → 占位名照投。"""
    s = _ready(voice, root, monkeypatch)
    _ring(s, 1)
    _draft_feed(s, "帮我查个东西", bg=0)
    calls: list[dict] = []
    with patch(_EMBED, _bomb):
        s._pre_tag_speaker()
        s._tag_pre_th.join(timeout=3)
        _flush_drafts(s, calls)
    assert len(calls) == 1                                 # 照常送到，占位名
    assert (calls[0]["speaker_label"], calls[0]["text"]) == (UNKNOWN_SPEAKER_NAME, "说话人：帮我查个东西")
    assert not s._current_speaker_tag.get("who")          # 判不了就是没标


def test_the_draft_path_stays_untouched_when_the_tag_line_is_off(voice, root, monkeypatch):
    _switches(root, archive=True, tag=False)
    _enroll()
    _named(monkeypatch, "浩普")
    s = voice[0]()
    _ring(s, 1)
    calls: list[dict] = []
    with patch(_EMBED, _bomb):
        _draft_flush(s, calls, "帮我查个东西", bg=0)
    assert (calls[0]["speaker_label"], calls[0]["text"]) == (UNKNOWN_SPEAKER_NAME, "说话人：帮我查个东西")


# ── 5c. 投出取证：哪道判断在拖（2026-12-23 zhp「你要看一下到底是哪个判断的问题」）──
# 「utterance final」那行只写最后是哪道判断放的行，不写其余几道当时读了多少——
# 「人停+字停」这类句子到底哪口钟在拖，光看它说不清。投出记一行五口钟的读数
# （VAD 静默 / 声学门静默 / 停嘴静默 / 字没变 / 云没动静）+ 云端认的句子结束点
# 对照；等的时候每 0.5s 记一行。都只有数字，不带正文。


_CLOCK_KEYS = ("vad静默=", "声学门静默=", "停嘴静默=", "字没变=", "云没动静=", "草稿没新字=",
               "定稿静默=", "待投=", "闸放行→出队=", "云末距到达=", "云末→人声末=")


def test_each_delivery_logs_what_every_clock_read(voice, root, monkeypatch, caplog):
    s = _ready(voice, root, monkeypatch)
    _ring(s, 1)
    calls: list[dict] = []
    with patch(_EMBED, _fake_embed), caplog.at_level(logging.INFO):
        _draft_flush(s, calls, "帮我查个东西", bg=0)
    line = next(r.getMessage() for r in caplog.records if "web-voice flush clocks:" in r.getMessage())
    for key in _CLOCK_KEYS:
        assert key in line, key
    assert "待投=0." in line                                 # 这句等了多久（出队前取的，不是 N/A）
    assert "帮我查个东西" not in line and "浩普" not in line  # 正文、名字都不进这一行


def _stopped_recently(s, *, quiet: float, cloud_idle: float) -> None:
    """把五口钟拨到指定读数：声学上人已停了 quiet 秒，云端 cloud_idle 秒没动静、字也没变。"""
    now = time.time()
    s._vad = SimpleNamespace(available=True)
    s._last_vad_speech_at = now - quiet
    s._last_gate_open_at = now - quiet
    s._last_speech_at = now - quiet
    s._last_asr_activity_at = now - cloud_idle
    s._last_text_change_at = now - cloud_idle


def test_waiting_with_the_person_stopped_says_the_text_is_what_is_holding(voice, root, monkeypatch, caplog):
    """人已经停了、字还在来：记「人已停·等字」和四口钟读数，一看就知道在等哪一口。"""
    s = voice[0]()
    _draft_feed(s, "还在转写的半句", bg=0)
    _stopped_recently(s, quiet=0.7, cloud_idle=0.1)
    with caplog.at_level(logging.INFO):
        s._flush_pending(force=False)
        assert "还在转写的半句" not in caplog.text
    line = next(r.getMessage() for r in caplog.records if "web-voice wait clocks:" in r.getMessage())
    assert "人已停·等字" in line and "vad静默=0.7" in line and "云没动静=0.1" in line and "字没变=0.1" in line
    assert "还在转写" not in line
    caplog.clear()                                          # 0.5s 内不重复记
    s._flush_pending(force=False)
    assert "web-voice wait clocks:" not in caplog.text


def test_waiting_with_the_text_stopped_says_the_acoustics_are_what_is_holding(voice, root, monkeypatch, caplog):
    """字停了（云 ≥1s 没吐）、声学上还没静满：记「字已停·等声学」。"""
    s = voice[0]()
    _draft_feed(s, "转写停了的半句", bg=0)
    _stopped_recently(s, quiet=0.3, cloud_idle=1.1)
    with caplog.at_level(logging.INFO):
        s._flush_pending(force=False)
    line = next(r.getMessage() for r in caplog.records if "web-voice wait clocks:" in r.getMessage())
    assert "字已停·等声学" in line and "声学门静默=0.3" in line and "字没变=1.1" in line and "云没动静=1.1" in line


def test_no_wait_line_while_someone_is_still_talking(voice, root, monkeypatch, caplog):
    """正常说话中（人没停、字也没停）不记。"""
    s = voice[0]()
    _draft_feed(s, "正在说的半句", bg=0)
    _stopped_recently(s, quiet=0.2, cloud_idle=0.3)
    with caplog.at_level(logging.INFO):
        s._flush_pending(force=False)
    assert "web-voice wait clocks:" not in caplog.text and "web-voice flush clocks:" not in caplog.text


def test_the_readings_logged_are_the_ones_the_decision_used(voice, root, monkeypatch):
    """判和记同源：deliver.clocks 就是 decide 用的那五口钟。"""
    from infrastructure.perception.voice.gates import deliver

    s = voice[0]()
    _stopped_recently(s, quiet=0.8, cloud_idle=0.2)
    c = deliver.clocks(s)
    assert [round(c[k], 1) for k in ("vad", "gate", "idle", "text", "asr")] == [0.8, 0.8, 0.8, 0.2, 0.2]
    assert "c = clocks(session)" in Path(deliver.__file__).read_text(encoding="utf-8")


def test_no_stuck_warning_while_someone_is_still_talking(voice, root, monkeypatch, caplog):
    """长句说到一半不算滞留（2026-12-23 zhp「都改」）：人在说、在等是正常的——
    此前在等过 3s 就响（真机 13:02:24 他还在说就 STUCK），还会开 0.5s 禁手窗、
    赶在句尾把投出往后推。"""
    s = voice[0]()
    _draft_feed(s, "还在说的半句", bg=0)
    s._buf.first_pending_at = time.time() - 9.0
    s._last_emit_at = time.time() - 30.0
    _stopped_recently(s, quiet=0.2, cloud_idle=0.3)
    with caplog.at_level(logging.WARNING):
        s._log_stuck_if_any()
    assert "web-voice STUCK" not in caplog.text and s._stuck_ban_used is False
    assert s._retranscribe_until == 0.0


def test_stuck_warning_only_once_the_person_has_stopped(voice, root, monkeypatch, caplog):
    """说完了还挂着才算滞留：人才静 0.8s 不算，静满 1s 才告警、才开窗。"""
    s = voice[0]()
    _draft_feed(s, "说完了还挂着的半句", bg=0)
    s._buf.first_pending_at = time.time() - 9.0
    s._last_emit_at = time.time() - 30.0
    with caplog.at_level(logging.WARNING):
        _stopped_recently(s, quiet=0.8, cloud_idle=0.3)
        s._log_stuck_if_any()
        assert "web-voice STUCK" not in caplog.text and s._stuck_ban_used is False
        _stopped_recently(s, quiet=1.2, cloud_idle=0.3)
        s._log_stuck_if_any()
    assert "web-voice STUCK" in caplog.text and s._stuck_ban_used is True and s._retranscribe_until > 0.0


def test_a_definite_that_only_confirms_the_draft_leaves_the_text_clock_alone(voice, root):
    """「字没变」钟：定稿只是确认草稿（一个字没改）不算字变了——它只是云的动静。"""
    s = voice[0]()
    a = _ring(s, 1)[0]
    _draft_feed(s, "你回的太慢了。", bg=0)
    changed = time.time() - 0.8
    s._last_text_change_at = changed
    s._on_sentence("你回的太慢了。", bg_ms=a, ed_ms=a + 3000)
    assert s._last_asr_activity_at > changed                 # 定稿到了：云有动静
    assert s._last_text_change_at == changed                 # 字没变


def test_a_definite_that_rewrites_the_draft_restarts_the_text_clock(voice, root):
    s = voice[0]()
    a = _ring(s, 1)[0]
    _draft_feed(s, "你回的太慢了", bg=0)
    changed = time.time() - 0.8
    s._last_text_change_at = changed
    s._on_sentence("你回的太慢啦。", bg_ms=a, ed_ms=a + 3000)
    assert s._last_text_change_at > changed                  # 定稿改了字 = 字变了


def test_the_cloud_sentence_end_is_logged_against_the_last_voice(voice, root, monkeypatch, caplog):
    """对照读数：云端认的句子结束点换算到墙上时间，和 VAD 认的最后一丝人声比——
    量「VAD 尾巴」有多大（修后 9 句最后等的都是声学钟，就差这个数）。"""
    s = _ready(voice, root, monkeypatch)
    _ring(s, 1)                                              # 环里 3 秒音频
    s._stream = SimpleNamespace(accepts_ring_abs=True, ring_abs_at=lambda ms: ms * 32)
    s._vad = SimpleNamespace(available=True)
    s._last_vad_speech_at = time.time() - 0.5                # VAD：最后一丝人声在 0.5 秒前
    calls: list[dict] = []
    with patch(_EMBED, _fake_embed), caplog.at_level(logging.INFO):
        _say(s, calls, "帮我查个东西。", 0, 2000)              # 云端认这句话结束在第 2 秒 = 离现在 1 秒
    assert abs(s._cloud_end_gap - 1.0) < 0.05
    line = next(r.getMessage() for r in caplog.records if "web-voice flush clocks:" in r.getMessage())
    assert "云末距到达=1.00" in line and "云末→人声末=0.50" in line


def test_a_draft_only_delivery_does_not_borrow_the_previous_sentence_definite(voice, root, monkeypatch, caplog):
    """纯草稿投出：这一段话还没有定稿——「定稿静默」「云端结束点」记 N/A，不借用上一句的
    （14:05 那段 15 句草稿投出全被读成「定稿后等了 9 秒」，其实 0.6 秒就投了）。"""
    s = _ready(voice, root, monkeypatch)
    a, b = _ring(s, 1, 1)
    calls: list[dict] = []
    with patch(_EMBED, _fake_embed), caplog.at_level(logging.INFO):
        _say(s, calls, "第一段话。", a, a + 3000)              # 有定稿
        _draft_flush(s, calls, "第二段话。", bg=b * 32)        # 只有草稿
    final = [r.getMessage() for r in caplog.records if "web-voice utterance final (" in r.getMessage()]
    clocks = [r.getMessage() for r in caplog.records if "web-voice flush clocks:" in r.getMessage()]
    assert "definite→出队 0." in final[0] and "definite→出队 N/A" in final[1]
    assert "定稿静默=0." in clocks[0] and "定稿静默=N/A" in clocks[1]
    assert "云末距到达=N/A" in clocks[1] and "云末→人声末=N/A" in clocks[1]


def test_the_cloud_sentence_end_is_simply_absent_when_the_stream_keeps_no_account(voice, root, monkeypatch):
    """流没记账（本地档 / 别的 provider）→ 换算不出来，记 N/A，不猜。"""
    s = voice[0]()
    s._stream = SimpleNamespace()                            # 没有 accepts_ring_abs 的声明
    s._note_cloud_end(2000)
    assert s._cloud_end_gap is None
    s._stream = None
    s._note_cloud_end(0)
    assert s._cloud_end_gap is None


# ── 5d. 定稿路的声纹不再排在入队前面（2026-12-23 zhp「都改」）─────────────────
# 此前定稿一到就当场提声纹（按句子长短 40~400ms），定稿要等它算完才进队列——
# 定稿来得晚的那几句把投出往后推（真机 0.06~0.40s）。现在：停嘴时预算过的直接用；
# 没人等这个结论做决定就丢后台、投出时取；要判「换人了没有」才当场判。


def _settle(s) -> None:
    """等后台那一刀判完、让会话把结论记上（线上是下一拍 _flush_pending 做的）。"""
    th = getattr(s, "_tag_def_th", None)
    if th is not None:
        th.join(timeout=3)
    s._adopt_bg_tag()


def test_a_definite_is_not_held_up_by_the_voiceprint(voice, root, monkeypatch):
    """定稿立刻入队（不等声纹），声纹在后台算；后台判完（投出前就绪）再投出时取用它的
    结论，只提一次声纹、不现算。"""
    s = _ready(voice, root, monkeypatch)
    a = _ring(s, 1)[0]
    gate, seen = threading.Event(), []

    def _slow_embed(pcm: bytes) -> np.ndarray:
        seen.append(1)
        gate.wait(3)
        return _fake_embed(pcm)

    calls: list[dict] = []
    with patch(_EMBED, _slow_embed):
        s._on_sentence("帮我查个东西。", bg_ms=a, ed_ms=a + 3000)    # 成句
        assert s._buf.has_unflushed()                              # 已经在队里了——没等声纹
        assert s._tag_def_th is not None and s._tag_def_th.is_alive()
        assert s._pending_speaker_tag == {}                        # 这一刻还没有结论
        gate.set()                                                 # 后台判完
        _settle(s)
        _flush_drafts(s, calls)
    assert calls[0]["speaker_label"] == "浩普" and s._current_speaker_tag["who"] == "me"
    assert len(seen) == 1                                          # 只提了一次声纹


def test_the_background_result_becomes_the_label_of_the_pending_utterance(voice, root, monkeypatch):
    """后台判完、这句还在队里：它就是这段话的结论（主线程记，后台线程只写结果）。"""
    s = _ready(voice, root, monkeypatch)
    a = _ring(s, 1)[0]
    with patch(_EMBED, _fake_embed):
        s._on_sentence("帮我查个东西。", bg_ms=a, ed_ms=a + 3000)
        assert s._pending_speaker_tag == {}
        _settle(s)
    assert s._pending_speaker_tag["who"] == "me" and s._pending_speaker_label == "浩普"
    assert s._current_speaker_tag["who"] == "me"


def test_a_definite_reuses_what_speech_end_already_judged(voice, root, monkeypatch):
    s = _ready(voice, root, monkeypatch)
    a = _ring(s, 1)[0]
    _draft_feed(s, "帮我查个东西。", bg=0)
    s._tag_pre = {"bg": 0, "tag": dict(_PRE_ME), "at": time.time()}
    calls: list[dict] = []
    with patch(_EMBED, _bomb):                                     # 再提一次声纹就炸
        s._on_sentence("帮我查个东西。", bg_ms=a, ed_ms=a + 3000)
        _flush_drafts(s, calls)
    assert calls[0]["speaker_label"] == "浩普"
    assert s._tag_def_th is None                                   # 连后台线程都没起


def test_a_speaker_change_is_still_decided_when_the_next_sentence_arrives(voice, root, monkeypatch):
    """前一句在后台还没判完、后一句就到了：只等它一小会儿；等到了就当场判后一句、
    照旧隔断。"""
    s = _ready(voice, root, monkeypatch)
    a, b = _ring(s, 1, 2)
    calls: list[dict] = []
    with patch(_EMBED, _fake_embed):
        _say(s, calls, "我说的一句。", a, a + 3000, flush=False)      # 后台判
        _settle(s)
        assert s._pending_speaker_tag["who"] == "me"
        _say(s, calls, "旁人接的一句。", b, b + 3000)                  # 成句时发现换了人
    assert [(c["speaker_label"], c["text"]) for c in calls] == [
        ("浩普", "浩普：我说的一句。"), (OTHER_SPEAKER_NAME, "其他说话人：旁人接的一句。")]


def test_a_definite_after_an_unjudged_sentence_is_judged_at_once(voice, root, monkeypatch):
    """前一句的后台结论还没回来、后一句就到了：后一句当场判（队里还有上一句没投，要判
    「换人了没有」，这个结论得在后一句进队列之前有）；上一句晚到的结论不许盖到后一句头上。"""
    s = _ready(voice, root, monkeypatch)
    a, b = _ring(s, 1, 2)
    seen: list[int] = []
    release = threading.Event()

    def _first_is_slow(pcm: bytes) -> np.ndarray:
        seen.append(1)
        if len(seen) == 1:
            release.wait(3)
        return _fake_embed(pcm)

    with patch(_EMBED, _first_is_slow):
        s._on_sentence("我说的一句。", bg_ms=a, ed_ms=a + 3000)        # 队里没别人：后台算、卡着
        first = s._tag_def_th
        s._on_sentence("旁人接的一句。", bg_ms=b, ed_ms=b + 3000)      # 队里还有上一句：当场判
        assert s._current_speaker_tag["who"] == "other"
        assert s._tag_def_th is first                                  # 没另起后台刀
        release.set()
        first.join(timeout=3)
        _settle(s)
    assert s._current_speaker_tag["who"] == "other"                 # 记的是后一句的结论


def test_a_result_that_outlives_its_own_sentence_is_dropped(voice, root, monkeypatch):
    """第一句的后台结论没算完就到投出：那句原样投走（占位名，不等、不现算）；它回来时
    队里等着的已经是下一段话（只有草稿：没人另起一刀，编号对得上）。结论带着「属于哪
    一段话」的代号，对不上就丢——不许给下一段话当名字。"""
    from infrastructure.perception import web_voice

    s = _ready(voice, root, monkeypatch)
    a, b = _ring(s, 2, 1)                                           # 前一段旁人、后一段我
    seen: list[int] = []
    release = threading.Event()

    def _first_is_slow(pcm: bytes) -> np.ndarray:
        seen.append(1)
        if len(seen) == 1:
            release.wait(3)
        return _fake_embed(pcm)

    calls: list[dict] = []
    with patch(_EMBED, _first_is_slow):
        _say(s, calls, "旁人接的一句。", a, a + 3000)                 # 后台算、卡着；投出不等待，原样投
        _draft_feed(s, "下一段话还在转写。", bg=b * 32)                # 新的一段话在等（从第二段开口：字节位）
        release.set()
        _settle(s)                                                  # 晚到的结论回来了（代号对不上 → 丢）
        _flush_drafts(s, calls)
    # 第二段同样没有就绪的结论：占位名照投，绝不为它现算（zhp「绝不串着它」）
    assert [(c["speaker_label"], c["text"]) for c in calls] == [
        (UNKNOWN_SPEAKER_NAME, "说话人：旁人接的一句。"),
        (UNKNOWN_SPEAKER_NAME, "说话人：下一段话还在转写。")]
    assert len(seen) == 1          # 只有第一句后台那一刀：投出时一刀都没起


def test_giving_up_delivers_the_sentence_as_is_without_a_second_try(voice, root, monkeypatch):
    """后台还没算完就到投出：这段话原样投（占位名），不再现算占投递；它之后算完了也不落给
    下一段话。"""
    from infrastructure.perception import web_voice

    s = _ready(voice, root, monkeypatch)
    a = _ring(s, 1)[0]
    gate, seen = threading.Event(), []

    def _stuck_embed(pcm: bytes) -> np.ndarray:
        seen.append(1)
        gate.wait(3)
        return _fake_embed(pcm)

    calls: list[dict] = []
    with patch(_EMBED, _stuck_embed):
        s._on_sentence("帮我查个东西。", bg_ms=a, ed_ms=a + 3000)
        _flush_drafts(s, calls)
        assert [(c["speaker_label"], c["text"]) for c in calls] == [(UNKNOWN_SPEAKER_NAME, "说话人：帮我查个东西。")]
        assert len(seen) == 1                                           # 没有第二刀
        gate.set()
        _settle(s)
    assert s._pending_speaker_tag == {}                                 # 那段话已经投走了


def test_the_two_background_paths_never_judge_the_same_utterance_twice(voice, root, monkeypatch):
    """停嘴预算和定稿路算的是同一段话：一刀在算，另一刀就不起（两刀同时算只会互相拖慢——
    13:56:48 那句两刀都起了，各算了一秒多）。"""
    s = _ready(voice, root, monkeypatch)
    a, b = _ring(s, 1, 1)
    gate, seen = threading.Event(), []

    def _slow_embed(pcm: bytes) -> np.ndarray:
        seen.append(1)
        gate.wait(3)
        return _fake_embed(pcm)

    calls: list[dict] = []
    with patch(_EMBED, _slow_embed):
        s._on_sentence("帮我查个东西。", bg_ms=a, ed_ms=a + 3000)        # 定稿路起了后台刀
        s._pre_tag_speaker()                                            # 停嘴预算：不另起
        assert s._tag_pre_th is None
        gate.set()
        _settle(s)
        _flush_drafts(s, calls)
    assert len(seen) == 1 and calls[0]["speaker_label"] == "浩普"      # 这段话一共只提了一次声纹
    gate2, seen2 = threading.Event(), []

    def _slow2(pcm: bytes) -> np.ndarray:
        seen2.append(1)
        gate2.wait(3)
        return _fake_embed(pcm)

    with patch(_EMBED, _slow2):
        _draft_feed(s, "第二段话", bg=b * 32)                            # 新的一段话（只有草稿）
        s._pre_tag_speaker()                                            # 停嘴预算先起了刀
        pre = s._tag_pre_th
        assert pre is not None and pre.is_alive()
        s._on_sentence("第二段话。", bg_ms=b, ed_ms=b + 3000)            # 定稿到了：不另起刀
        assert s._tag_def_th is None or not s._tag_def_th.is_alive()
        gate2.set()
        pre.join(timeout=3)
        _flush_drafts(s, calls)
    assert len(seen2) == 1 and calls[1]["speaker_label"] == "浩普"


def test_the_readings_can_never_cost_a_sentence(voice, root, monkeypatch):
    """取证是旁枝：读数、记行自己出了错，话照投、名照标。记读数那步夹在「出队」和
    「投出」中间——往外抛，这句已经出队的话就没了。"""
    from infrastructure.perception import web_voice

    def _boom(*args):
        raise RuntimeError("forensics broke")

    s = _ready(voice, root, monkeypatch)
    a = _ring(s, 1)[0]
    calls: list[dict] = []
    channel = "domain.lifecycle.voice_channel.submit_voice_channel_message"
    with patch(_EMBED, _fake_embed), \
         patch.object(web_voice.deliver, "clocks", _boom), \
         patch.object(s, "_log_flush_clocks", _boom), \
         patch(channel, lambda **k: calls.append(k) or {"inserted": True, "event_id": 7, "row_id": len(calls)}), \
         patch.object(web_voice, "is_tts_active", return_value=False):
        _say(s, calls, "帮我查个东西。", a, a + 3000, flush=False)
        _settle(s)                                                  # 判完（投出前就绪）
        _flush_drafts(s, calls)
        assert calls[0]["text"] == "浩普：帮我查个东西。"
        with patch.object(s, "_trace_waiting", _boom):
            _draft_feed(s, "还在转写的一句。", bg=a)                  # 这一拍判「先不投」
            s._flush_pending(force=False)
    assert len(calls) == 1                                          # 不抛、也没多投


def test_the_definite_path_goes_back_to_judging_on_the_spot_if_its_own_setup_fails(voice, root, monkeypatch):
    """后台这条路自己出了错（起不了线程）：退回老路当场判——宁可多花一次，不能没标。"""
    from infrastructure.perception import web_voice

    real_thread = threading.Thread

    def _no_background_thread(*args, **kwargs):
        if kwargs.get("name") == "voice-speaker-tag-def":
            raise RuntimeError("cannot start new thread")
        return real_thread(*args, **kwargs)

    s = _ready(voice, root, monkeypatch)
    a = _ring(s, 1)[0]
    calls: list[dict] = []
    with patch(_EMBED, _fake_embed), patch.object(web_voice.threading, "Thread", _no_background_thread):
        _say(s, calls, "帮我查个东西。", a, a + 3000)
    assert calls[0]["speaker_label"] == "浩普"


def test_the_hooks_sit_where_they_must():
    """接线位置：停嘴那一刀紧跟「语末断点」日志；投出那一刀在出队和加前缀之前
    （晚了名字就拼不进正文）。"""
    voice = (Path(__file__).resolve().parents[1]
             / "infrastructure/perception/web_voice.py").read_text(encoding="utf-8")
    i = voice.index('"[vad-tl] speech end: quiet0.25 at %.3f true_stop=%.3f last_voice=%.3f",')
    assert 0 < voice.index("self._pre_tag_speaker()", i) - i < 400
    body = voice[voice.index("def _flush_pending"):voice.index("def _log_stuck_if_any")]
    k = body.index("self._tag_pending_for_flush(_flush_label)")
    assert k < body.index("text = buf.consume(force=True)")
    assert k < body.index('text = f"{_flush_label}：{text}"')



# ── 说话中持续判（2026-12-23 zhp「它一会算一次一会算一次，投递时用上一次的结果」）──


def test_the_voiceprint_is_judged_while_he_is_still_talking(voice, root, monkeypatch):
    """开口够 2 秒就在后台判一刀；投出时取那次结论，投出一步不算。"""
    s = _ready(voice, root, monkeypatch)
    _ring(s, 1)
    calls: list[dict] = []
    seen: list[int] = []

    def _count(pcm: bytes) -> np.ndarray:
        seen.append(1)
        return _fake_embed(pcm)

    s._live_tag_utt_start = time.time() - 2.5          # 已经说了 2.5 秒
    s._pcm_ring = bytearray(_tone(3.0, tag=1))          # 环里存着这段音频
    _draft_feed(s, "帮我查个东西", bg=0)                  # 队列里有这段话（开口位置已知）
    with patch(_EMBED, _count):
        s._live_tag_tick()                              # 说话中那一刀
        s._live_tag_th.join(timeout=3)
        assert seen == [1]                              # 判了一次
        _draft_flush(s, calls, "帮我查个东西", bg=0)
    assert calls[0]["speaker_label"] == "浩普"           # 投出用的是现成的
    assert len(seen) == 1                               # 投出时一次都没再算


def test_it_does_not_judge_before_two_seconds(voice, root, monkeypatch):
    s = _ready(voice, root, monkeypatch)
    with patch(_EMBED, _bomb):
        s._live_tag_utt_start = time.time() - 1.0
        s._live_tag_tick()                              # 才说 1 秒：不判
    assert getattr(s, "_live_tag_th", None) is None      # 一刀都没起
    assert getattr(s, "_live_tag_result", None) is None


def test_it_stops_judging_once_it_recognises_me(voice, root, monkeypatch):
    """认出是我、像度高出线一截 → 定论，不再每秒重算（长句也不白烧）。"""
    s = _ready(voice, root, monkeypatch)
    seen: list[int] = []

    def _count(pcm: bytes) -> np.ndarray:
        seen.append(1)
        return _fake_embed(pcm)

    s._live_tag_utt_start = time.time() - 3.0
    s._pcm_ring = bytearray(_tone(3.0, tag=1))
    _draft_feed(s, "帮我查个东西", bg=0)
    with patch(_EMBED, _count):
        s._live_tag_tick()
        s._live_tag_th.join(timeout=3)
        assert len(seen) == 1
        s._live_tag_at = time.time() - 5.0              # 过了好几拍
        s._live_tag_tick()                              # 已认定：不再判
    assert len(seen) == 1


def test_the_live_judgement_never_blocks_the_frame_path(voice, root, monkeypatch):
    """判声纹自己出错：帧路径照走，最多这一次没结论。"""
    s = _ready(voice, root, monkeypatch)
    s._live_tag_utt_start = time.time() - 2.5
    s._pcm_ring = bytearray(_tone(3.0, tag=1))
    _draft_feed(s, "帮我查个东西", bg=0)
    with patch(_EMBED, _bomb):
        s._live_tag_tick()
        s._live_tag_th.join(timeout=3)
    assert getattr(s, "_live_tag_result", None) is None


# ── 投出即停（2026-12-23 zhp「我说了新的一句话之后，之前投递的内容都不该再播」）──
# 此前停播只挂在打断门（要等云端吐字对账：他开口→她真被停 中位 3s、最长 24s）
# 和发言权让位两处；投出这一步从不停播 → 「这句已经交给她了，她还在放更早的
# 东西」在两道门都没判到时漏掉。定下的规则：投出这一句的那一刻，比它更早的
# 播报一律作废；投出之后才 armed 的新回复照常播。


def test_delivering_a_sentence_stops_older_playback(voice, root, monkeypatch):
    """这一句真要投出去 → 停一次播、作废水位抬到此刻。"""
    s = _ready(voice, root, monkeypatch)
    _ring(s, 1)
    before = time.time()
    calls: list[dict] = []
    stops, stop_patch, arm_patch = _no_real_stop()
    with patch(_EMBED, _bomb), stop_patch, arm_patch:
        _draft_flush(s, calls, "帮我查个东西", bg=0)
    assert len(calls) == 1                          # 话照常投出
    assert stops == ["stop"]                        # 旧播报被停
    assert s._void_reply_ts >= before               # 比它早的回复全作废


def test_older_replies_are_voided_and_new_ones_still_play(voice, root, monkeypatch):
    """投出后按 armed 时刻分新旧：早于投出的回复段不播；晚于它的照常播。"""
    s = _ready(voice, root, monkeypatch)
    _ring(s, 1)
    calls: list[dict] = []
    stops, stop_patch, arm_patch = _no_real_stop()
    with patch(_EMBED, _bomb), stop_patch, arm_patch:
        _draft_flush(s, calls, "帮我查个东西", bg=0)
    t_deliver = s._void_reply_ts
    s._set_gates("floor")
    assert s.speak_floor_verdict("旧回复剩下的段", 1, t_deliver - 30) is False
    assert s.speak_floor_verdict("投出之后的新回复", 2, t_deliver + 1) is True


def test_a_broken_stop_never_swallows_the_sentence(voice, root, monkeypatch):
    """停播出错不能伤投递：旁枝自己出错只记一条，这句话照投。"""
    from infrastructure.perception import voice_output

    s = _ready(voice, root, monkeypatch)
    _ring(s, 1)
    calls: list[dict] = []
    with patch(_EMBED, _bomb), \
         patch.object(voice_output, "stop_playback", side_effect=RuntimeError("boom")):
        _draft_flush(s, calls, "帮我查个东西", bg=0)
    assert len(calls) == 1
