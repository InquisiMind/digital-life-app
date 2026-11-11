"""火山 ASR + 转写队列 E2E（pytest 可选：真凭据真网络，`pytest tests/e2e -q`）（真 WS 流、真断句/消费、只拦最后事件落库）。

核心断言（zhp："推送过就绝对不推送"）：
  ① 零重复——所有出站事件拼接（剥标点域）无任何内容重叠
  ② 零丢失——拼接 == 原文（剥标点域）
  ③ 句完整——分段事件以句末标点收尾（终断收口事件除外）
  ④ 无垃圾——无纯标点/空事件；turn_done 恰好 0 或 1 次
"""
import subprocess, wave, time, sys
from unittest.mock import patch

import pathlib

# 仓库自锚（2026-11-10 割库修正：原写死老仓绝对路径，把老仓插到 sys.path[0]
# 令整个测试会话的 interfaces/domain/application 解析到老仓旧代码——路径投毒，
# 全量跑时大量产品测试实跑老仓引擎，假象性挂/过双失真）。
_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT))

import pytest, yaml
_CFG = _ROOT / "apps" / "6f307170-b126-48d5-b549-663545a2c061" / "config" / "app.yaml"
pytestmark = pytest.mark.skipif(
    not _CFG.exists(), reason="火山凭据（实例 app.yaml perception.doubao）不存在，跳过真流 E2E")

def say_wav(text):
    subprocess.run(["say", "-v", "Meijia", "-o", "/tmp/e2e.aiff", text], check=True)
    subprocess.run(["afconvert", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1",
                    "/tmp/e2e.aiff", "/tmp/e2e.wav"], check=True)
    with wave.open("/tmp/e2e.wav") as w:
        return w.readframes(10**9)

SIL = lambda s: b"\x00" * int(32000 * s)
IID = "6f307170-b126-48d5-b549-663545a2c061"

from infrastructure.perception.config import PerceptionConfig
from infrastructure.perception.web_voice import WebVoiceSession
from infrastructure.perception import web_voice as wv

def run_scenario(name, audio, expect_text, *, max_events=5, settle=3.0):
    events = []  # (text, in_progress, turn_done)
    pc = PerceptionConfig(asr_provider="glm", stream_asr_provider="volc_sauc",
                          stream_asr_app_id="x", stream_asr_api_key="x",
                          stream_asr_api_secret="x")
    session = WebVoiceSession(IID, config=pc, push_client=lambda m: None, ambient=False)
    with patch.object(wv, "is_tts_active", return_value=False), patch(
        "infrastructure.perception.voice_router.emit_segment_to_instance",
        side_effect=lambda iid, text, path, cfg, **kw: events.append(
            (text, kw.get("extra_payload", {}).get("voice_in_progress"),
             kw.get("extra_payload", {}).get("voice_turn_done"))) or 999):
        if not session.start():
            print(f"[{name}] START FAILED: {session._stream._error}"); return False
        t0 = time.time()
        for i in range(0, len(audio), 1280):
            session.feed_pcm(audio[i:i+1280]); time.sleep(0.04)
        for _ in range(int(settle / 0.04)):          # 停说后静音帧继续（浏览器行为）
            session.feed_pcm(b"\x00" * 1280); time.sleep(0.04)
        session._stream.finish()
    print(f"\n[{name}] {time.time()-t0:.1f}s, {len(events)} 事件:")
    for t, ip, td in events:
        print(f"   in_progress={ip} turn_done={td} {t!r}")
    ok = True
    content = [(t, ip) for t, ip, td in events if not td]
    done = [1 for _, _, td in events if td]
    # ④ 垃圾检查
    for t, ip in content:
        if not t.strip("未知说话人：").strip() or not "".join(
                ch for ch in t if ch not in "，。？！!?；、：: "):
            print(f"   ✗ 垃圾事件: {t!r}"); ok = False
    if len(done) > 1:
        print(f"   ✗ turn_done ×{len(done)}"); ok = False
    # ① 零重复（内容域拼接 == 原文域 → 结构性无重叠）
    joined = "".join(t for t, _ in content)
    strip = lambda s: "".join(ch for ch in s if ch not in "，。？！!?；、：: ")
    got, want = strip(joined.replace("未知说话人：", "")), strip(expect_text)
    if got != want:
        # 定位差异：重叠 = 重复；缺失 = 丢失
        if want in got + got:  # 粗查
            pass
        print(f"   ✗ 内容域不齐:\n     got : {got}\n     want: {want}")
        ok = False
    # ③ 句完整（分段事件句末标点收尾；final 允许尾句无标点）
    for t, ip in content[:-1]:
        if ip and not t.rstrip()[-1] in "。？！!?；":
            print(f"   ✗ 分段切口不在句边界: {t!r}"); ok = False
    if len(events) > max_events:
        print(f"   ✗ 事件过多: {len(events)}"); ok = False
    print(f"   [{'PASS' if ok else 'FAIL'}]")
    return ok


def test_volc_e2e_all():
    # 场景1：安静单句
    ok1 = run_scenario("单句",
        say_wav("帮我查一下明天的天气。") + SIL(3.0),
        "帮我查一下明天的天气。")
    # 场景2：三句带停顿（最严苛：分段+终断+turn_done 全链路）
    ok2 = run_scenario("三句带停顿",
        say_wav("我重新改了一条架构。") + SIL(1.2)
        + say_wav("整条处理链路都要跑一遍。") + SIL(1.2)
        + say_wav("你在跑啥呢？") + SIL(3.0),
        "我重新改了一条架构。整条处理链路都要跑一遍。你在跑啥呢？")
    # 场景3：一句话中途长停顿（同句分段增量）
    ok3 = run_scenario("半句停顿续说",
        say_wav("我觉得这个方案，") + SIL(1.4) + say_wav("还是有点问题的。") + SIL(3.0),
        "我觉得这个方案，还是有点问题的。")

    assert ok1 and ok2 and ok3, "E2E FAIL"
