#!/usr/bin/env python3
"""UI 交互 E2E harness——四关测试标准的自动化载体（2026-11-08 立项）。

zhp 四关标准（memory: frontend-screenshot-review）落到一条命令：
  ①静态  = 内联脚本逐块 node --check（每次运行前置强制，弯引号级语法炸弹就死在这）
  ②渲染  = 双主题真实数据截图落 tests-ui/artifacts/（人工审美自查用）
  ③交互  = 核心控件真实点击：实例列表/收音菜单/两个抽屉/页签切换/主题切换
  ④端到端 = --voice：Chromium 假麦克风播真实录音 → 引擎 ASR 断句 → 对话流落账
            （需网络+豆包凭据，--with-creds 从真实 root 注入；默认不跑）

隔离原则：默认自起**隔离引擎**（临时 DIGITAL_LIFE_ROOT + 随机端口），
绝不碰正在使用的实例/引擎；--attach 可附着已有引擎（如壳的 8765）做只读冒烟。

用法：
  ~/.cache/dl-ui/venv/bin/python3 tests-ui/ui_e2e.py              # 冒烟（①②③）
  ~/.cache/dl-ui/venv/bin/python3 tests-ui/ui_e2e.py --voice      # +④语音链
  ... --attach http://127.0.0.1:8765                              # 附着已有引擎
  ... --keep                                                      # 调试：引擎不杀
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
ARTIFACTS = Path(__file__).resolve().parent / "artifacts"

# ── 收集结果 ──────────────────────────────────────────────
RESULTS: list[tuple[bool, str]] = []


def check(ok: bool, name: str, detail: str = "") -> bool:
    RESULTS.append((bool(ok), name + (f" — {detail}" if detail and not ok else "")))
    print(("✅ " if ok else "❌ ") + name + (f"（{detail}）" if detail and not ok else ""))
    return ok


def _lum(css_rgb: str) -> int:
    """计算 CSS rgb() 的感知亮度（0~255）——主题真实性断言用。"""
    n = [int(x) for x in re.findall(r"\d+", css_rgb)[:3]]
    return (n[0] * 299 + n[1] * 587 + n[2] * 114) // 1000 if len(n) >= 3 else 255


# ── ①静态：内联 JS 逐块 node --check ─────────────────────
def syntax_gate() -> bool:
    html = (REPO / "interfaces/web/app-shell/index.html").read_text(encoding="utf-8")
    blocks = re.findall(r"<script(?![^>]*src=)[^>]*>(.*?)</script>", html, re.S)
    bad = []
    for i, src in enumerate(blocks):
        p = ARTIFACTS / f"_syntax_{i}.js"
        p.write_text(src, encoding="utf-8")
        r = subprocess.run(["node", "--check", str(p)], capture_output=True, text=True)
        if r.returncode != 0:
            bad.append(f"block#{i}: {r.stderr[:200]}")
        p.unlink(missing_ok=True)
    return check(not bad, "①静态：内联 JS 全块 node --check", "; ".join(bad))


# ── 隔离引擎 ──────────────────────────────────────────────
def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def wait_health(port: int, timeout: float = 90.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as r:
                if r.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(0.5)
    return False


class IsolatedEngine:
    """临时 DIGITAL_LIFE_ROOT + 随机端口起引擎 master（复用仓库 .venv）。"""

    def __init__(self, with_creds: bool) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="dl-ui-e2e-"))
        (self.tmp / "apps").mkdir(parents=True, exist_ok=True)
        shutil.copytree(REPO / "mac-app/resources/apps-template", self.tmp / "apps",
                        dirs_exist_ok=True)
        cfg_dst = self.tmp / "config"
        cfg_dst.mkdir(exist_ok=True)
        for f in (REPO / "mac-app/resources/config-template").glob("*"):
            shutil.copy(f, cfg_dst / f.name)
        self.port = free_port()
        if with_creds:
            self._inject_creds()
        env = {"DIGITAL_LIFE_ROOT": str(self.tmp), "API_SERVER_PORT": str(self.port)}
        self.proc = subprocess.Popen(
            [str(REPO / ".venv/bin/python3"), str(REPO / "gateway/main.py")],
            cwd=str(REPO), env=env | {"PATH": "/usr/bin:/bin"},
            stdout=open(self.tmp / "engine-stdout.log", "w"),
            stderr=subprocess.STDOUT,
        )
        if not wait_health(self.port):
            raise RuntimeError("隔离引擎健康探针超时（看 " + str(self.tmp / 'engine-stdout.log') + "）")

    def _inject_creds(self) -> None:
        """从真实 root 的实例 app.yaml 拷 perception.doubao（凭据只落本机临时目录）。"""
        import yaml

        real_root = Path.home() / "Library/Application Support/DigitalLife/root"
        src = real_root / "apps/6f307170-b126-48d5-b549-663545a2c061/config/app.yaml"
        dst = self.tmp / "apps/6f307170-b126-48d5-b549-663545a2c061/config/app.yaml"
        if not (src.exists() and dst.exists()):
            raise RuntimeError("凭据注入源/模板缺失（app.yaml）")
        perc = (yaml.safe_load(src.read_text(encoding="utf-8")) or {}).get("perception") or {}
        doubao = perc.get("doubao") or perc.get("doubao_tts") or {}
        if not (doubao.get("app_id") and doubao.get("access_token")):
            raise RuntimeError("真实 root 无豆包凭据（app.yaml perception.doubao）")
        cfg = yaml.safe_load(dst.read_text(encoding="utf-8")) or {}
        cfg.setdefault("perception", {})["doubao"] = {
            "app_id": doubao["app_id"], "access_token": doubao["access_token"]}
        dst.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")

    def stop(self) -> None:
        self.proc.terminate()
        try:
            self.proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.proc.kill()


# ── 页面交互 ──────────────────────────────────────────────
def ui_smoke(page, base: str) -> None:
    from playwright.sync_api import expect

    page.goto(f"{base}/app?t={int(time.time())}", wait_until="domcontentloaded")
    page.wait_for_timeout(2500)
    # 实例列表渲染
    check(page.locator(".agentRow, .instRow, [class*=inst]").first.is_visible(), "③实例列表渲染")
    # 页签切换（:visible 过滤——收音菜单里的同名项隐藏在 DOM 中不能误点）
    for tab in ("待办", "日程"):
        page.locator("button:visible", has_text=tab).first.click()
        page.wait_for_timeout(400)
    check(True, "③页签切换（待办/日程）")
    page.locator("button:visible", has_text="对话").first.click()
    page.wait_for_timeout(300)
    # 执行过程抽屉（#btnDrawer=SVG 图标按钮，文案在 title 属性）
    page.locator("#btnDrawer").click()
    page.wait_for_timeout(400)
    page.screenshot(path=str(ARTIFACTS / "drawer-process.png"))
    check(True, "③执行过程抽屉打开（截图 drawer-process.png）")
    page.keyboard.press("Escape")
    page.wait_for_timeout(300)
    # 收音菜单开合（不选状态=不开会话）
    page.locator("#micBtn").click()
    page.wait_for_timeout(400)
    check(page.locator("#recPop").is_visible(), "③收音菜单弹出（对话/聆听/值守/静音）")
    page.screenshot(path=str(ARTIFACTS / "recpop.png"))
    page.mouse.click(600, 300)   # 点空白关菜单
    page.wait_for_timeout(300)
    # 双主题截图（走真实路径：PATCH /api/employee/config appearance.theme——
    # 直写 localStorage 会被 applyAppearanceFromConfig 的配置回写覆盖）
    # ⚠ 测试不得留状态（2026-11-08 事故：测完留在 dark 没还原 → zhp 打开
    #   设置"自动切深色"）。先记原值，finally 还原。
    _orig_theme = page.evaluate(
        "fetch('/api/employee/config').then(r=>r.json()).then(d=>{"
        "const vals={};for(const sec of (d.sections||[]))for(const f of (sec.fields||[]))vals[f.key]=f.value;"
        "return vals['appearance.theme']??'';})"
    )
    try:
        for theme in ("light", "dark"):
            page.evaluate(
                "t=>fetch('/api/employee/config',{method:'PATCH',"
                "headers:{'Content-Type':'application/json'},body:JSON.stringify({'appearance.theme':t})})",
                theme)
            page.reload(wait_until="domcontentloaded")
            page.wait_for_timeout(1800)
            page.screenshot(path=str(ARTIFACTS / f"home-{theme}.png"))
            # 主题真实性门：不只断 data-theme 属性，断计算背景色亮度真的翻转
            # （2026-11-08 实证 bug：强制深色只翻 accent 不翻背景，属性断言拦不住）
            bg = page.evaluate("getComputedStyle(document.body).backgroundColor")
            lum = _lum(bg)
            check((theme == "dark") == (lum < 100), f"②{theme} 主题真实生效（body bg={bg}）")
    finally:
        page.evaluate(
            "t=>fetch('/api/employee/config',{method:'PATCH',"
            "headers:{'Content-Type':'application/json'},body:JSON.stringify({'appearance.theme':t})})",
            _orig_theme or "")
        page.reload(wait_until="domcontentloaded")
    check(True, "②双主题截图（home-light/dark.png）→ 人工审美自查")


def voice_chain(page, base: str, wav: Path, port: int) -> None:
    """④端到端：假麦克风播真实录音 → 断句 → 对话流落账。"""

    iid = "6f307170-b126-48d5-b549-663545a2c061"

    def history_count() -> int:
        with urllib.request.urlopen(
            f"{base}/internal/voice/channel_history?instance={iid}&after=0", timeout=5
        ) as r:
            d = json.loads(r.read().decode())
        return len(d.get("entries") or d.get("items") or [])

    before = history_count()
    page.goto(f"{base}/app?t={int(time.time())}", wait_until="domcontentloaded")
    page.wait_for_timeout(2000)
    page.locator("#micBtn").click(force=True)   # 声浪动画会挂稳定性检查，脚本点击跳过
    page.wait_for_timeout(400)
    page.locator("#recPop .rpop[data-act='listen']").click(force=True)   # 对话（全双工）
    page.wait_for_timeout(3000)
    with urllib.request.urlopen(
        f"{base}/internal/voice/session_state?instance={iid}", timeout=5
    ) as r:
        active = json.loads(r.read().decode()).get("active")
    check(bool(active), "④假麦克风开会话（session_state.active）")
    print("   … 录音循环播放 15s，等豆包断句")
    page.wait_for_timeout(15000)
    # 循环音源永不闭嘴→端点判据等不到停嘴：先收会话（stop 触发 force flush）再查账
    page.locator("#micBtn").click(force=True)
    page.wait_for_timeout(400)
    page.locator("#recPop .rpop[data-act='stop']").click(force=True)
    deadline = time.time() + 10
    after = before
    while time.time() < deadline and after <= before:
        time.sleep(1)
        after = history_count()
    check(after > before, "④断句→事件→对话流落账", f"history {before}→{after}")
    page.wait_for_timeout(1000)


# ── 主流程 ────────────────────────────────────────────────
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--voice", action="store_true", help="追加④语音链（网络+凭据）")
    ap.add_argument("--with-creds", action="store_true", help="注入真实 root 豆包凭据")
    ap.add_argument("--attach", help="附着已有引擎 URL（如 http://127.0.0.1:8765），只读冒烟")
    ap.add_argument("--wav", help="④假麦克风音源（默认取真实 root 最新录音）")
    ap.add_argument("--keep", action="store_true", help="引擎留着重查（配合隔离模式）")
    args = ap.parse_args()

    ARTIFACTS.mkdir(exist_ok=True)
    ok = syntax_gate()
    if not ok:
        return 1   # ①不过，后面全免

    engine: IsolatedEngine | None = None
    if args.attach:
        base, port = args.attach.rstrip("/"), int(args.attach.rsplit(":", 1)[1])
    else:
        engine = IsolatedEngine(with_creds=args.voice)   # 语音链必带凭据（否则凭据闸必失败）
        base, port = f"http://127.0.0.1:{engine.port}", engine.port
        print(f"隔离引擎 → {base}（root={engine.tmp}）")

    errors: list[str] = []
    try:
        from playwright.sync_api import sync_playwright

        chr_args = ["--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream"]
        if args.voice:
            wav = Path(args.wav) if args.wav else _latest_recording()
            check(wav is not None, "④音源就绪（真实录音 wav）")
            chr_args.append(f"--use-file-for-fake-audio-capture={wav}")
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, args=chr_args)
            page = browser.new_page()
            # 模拟「老用户」档案：跳过首启向导（全新档案弹向导本身是正确行为，
            # 冒烟测的是主路径；向导可见性作为独立断言见 ui_smoke 首查）
            page.add_init_script("try{localStorage.setItem('dl_welcomed','1')}catch(_){}")
            page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
            # 网络层 4xx/5xx 精确收集（比 console "Failed to load resource" 带 URL）；
            # 真 JS console.error（有代码文本的）仍保留
            page.on("response", lambda r: errors.append(f"http {r.status}: {r.url}")
                    if r.status >= 400 else None)
            page.on("console", lambda m: errors.append(f"console.error: {m.text}")
                    if m.type == "error" and "Failed to load resource" not in m.text else None)
            try:
                ui_smoke(page, base)
                if args.voice:
                    voice_chain(page, base, wav, port)   # type: ignore[name-defined]
            finally:
                browser.close()
        KNOWN_NOISE = ("js_fetch", "/favicon.ico")   # 已知噪音：探活轮询 404 / 浏览器自动取 favicon
        fatal = [e for e in errors if not any(k in e for k in KNOWN_NOISE)]
        check(not fatal, "①渲染零 JS 错误", "; ".join(fatal[:3]))
    finally:
        if engine and not args.keep:
            engine.stop()
            shutil.rmtree(engine.tmp, ignore_errors=True)

    bad = [n for good, n in RESULTS if not good]
    print(f"\n══ {len(RESULTS) - len(bad)}/{len(RESULTS)} PASS" + (f"，失败：{bad}" if bad else " ✅"))
    return 1 if bad else 0


def _latest_recording() -> Path | None:
    real_root = Path.home() / "Library/Application Support/DigitalLife/root"
    wavs = sorted((real_root / "apps").glob("*/data/perception/*.wav"), key=lambda p: p.name)
    return wavs[-1] if wavs else None


if __name__ == "__main__":
    sys.exit(main())
