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
  ... --drawer                                                    # +⑥执行过程门
  ... --mode                                                      # +⑦模式切换门
  ... --dup                                                       # +⑧单气泡门（TA 回复不双画）
  ... --label                                                     # +⑨话语标注门（是我/混/不是我）
  ... --keep                                                      # 调试：引擎不杀
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from collections.abc import Callable
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
ARTIFACTS = Path(__file__).resolve().parent / "artifacts"

# ── 静音钳（dl-mute-speaker，2026-12-24 实锤教训）──────────
# Playwright 的 WebKit **即便 headless 也接 CoreAudio 输出**：量小人/声带的探针往页面里
# 塞一段 220Hz 音串假装「她在说话」，Chromium 不出声、WebKit 就从 MacBook 喇叭漏出去
# （值守录音抓到 216Hz 规律脉冲，主频/周期与探针参数逐项对上）。量测只需要分析器「看到」
# 声音，不需要真的放出来，所以把 AudioContext 的输出端换成增益 0 的 GainNode：
# 分析器照常读数、onended 照常按时触发，扬声器一片安静。
# 只影响 Playwright 起的页面（init script），真机页面一个字节不动。
MUTE_SPEAKER_JS = (
    "/*dl-mute-speaker*/ (()=>{const A=window.AudioContext||window.webkitAudioContext;"
    "if(!A)return;const P=function(...a){const c=new A(...a);"
    "try{const m=c.createGain();m.gain.value=0;m.connect(c.destination);"
    "Object.defineProperty(c,'destination',{get(){return m},configurable:true});}catch(_){}return c};"
    "P.prototype=A.prototype;window.AudioContext=P;"
    "if(window.webkitAudioContext)window.webkitAudioContext=P})();"
)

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

    def __init__(self, with_creds: bool, seed: Callable[[Path], None] | None = None) -> None:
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
        if seed:
            seed(self.tmp)   # 引擎起前落种子（不占进程的实例须先于 supervisor 扫描）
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
    check(page.locator("#recPop").is_visible(), "③收音菜单弹出（对话/待机/聆听/静音）")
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


# ── ⑤富消息（007 切片A，2026-12-05）：种子行 + 结构化附件卡 + 放大层 + 真实上传链 ──
def _seed_png_bytes() -> bytes:
    """2×2 红点 PNG（纯标准库合成，无外呼）。"""
    import struct
    import zlib

    def chunk(t: bytes, d: bytes) -> bytes:
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"\x00\xff\x30\x00" * 2))
            + chunk(b"IEND", b""))


def seed_rich_rows(root: Path) -> None:
    """模板实例库落三行种子（引擎起后、开页前直写 state.db）。

    模板带多个实例、页面自动选中的不一定是哪个——**每个实例库都落同一份**，
    断言按文本定位、与实例无关。

    A 存量行带附件——既有 bug 修复面：attachments_json 有账、正文含提示行，
      投影必须带出结构化卡且剥提示行；attachments 表同步登记（raw 端点寻址）。
    B 新格式视频行——uploads 端点 url；假 mp4 头 → 页面应回退文件卡。
    C 纯存量文本行——原路径判据（键省略、正则卡）。
    """
    for app_dir in sorted((root / "apps").iterdir()):
        if not app_dir.is_dir():
            continue
        _seed_one(app_dir)


def _seed_one(app_dir: Path) -> None:
    iid = app_dir.name
    up = app_dir / "uploads" / "seed"
    up.mkdir(parents=True, exist_ok=True)
    png, mp4 = up / "seed-g.png", up / "seed-clip.mp4"
    # 真实图片（仓库图标 1024²）——审美自查需要真实观感，2×2 点阵看不出效果
    shutil.copy(REPO / "mac-app/icon_1024.png", png)
    mp4.write_bytes(b"\x00\x00\x00\x20ftypmp42isomiso2avc1mp41")
    # 行 E 的第二张本机图：路径带空格和中文（Windows 上用户名带空格、中文用户名都会这样）。
    # 源码里要用尖括号包住才合规；页面拿到的地址是转义过的，还原后才对得上附件记录
    png_sp = up / "带 空格 图.png"
    shutil.copy(png, png_sp)
    db = app_dir / "data" / "state.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    import sqlite3
    conn = sqlite3.connect(str(db))
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS conversation_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            platform TEXT NOT NULL DEFAULT 'voice',
            conversation_id TEXT NOT NULL,
            chat_type TEXT NOT NULL DEFAULT 'dm',
            direction TEXT NOT NULL,
            text TEXT NOT NULL,
            sender_name TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            meta_json TEXT NOT NULL DEFAULT '',
            attachments_json TEXT NOT NULL DEFAULT '[]',
            format TEXT NOT NULL DEFAULT '');
        CREATE TABLE IF NOT EXISTS attachments (
            attachment_id TEXT PRIMARY KEY,
            instance_id TEXT NOT NULL,
            source TEXT NOT NULL,
            source_key TEXT NOT NULL,
            mime TEXT NOT NULL,
            local_path TEXT NOT NULL,
            sha256 TEXT,
            size_bytes INTEGER,
            created_at TEXT NOT NULL,
            UNIQUE(source, source_key));
    """)
    # 提示行=compose_attachment_hint 的逐字形态（剥行求逆按它对账）
    hint = f"[附件·图片] seed-g.png（attachment_id=local:seedabc，调 sense_image 可查看） → {png}"
    att = [{"attachment_id": "local:seedabc", "name": "seed-g.png",
            "path": str(png), "kind": "image", "size": png.stat().st_size}]
    conn.execute(
        "INSERT INTO attachments (attachment_id, instance_id, source, source_key,"
        " mime, local_path, sha256, size_bytes, created_at)"
        " VALUES ('local:seedabc', ?, 'local', 'seedabc', 'image/png', ?, 'seedsha', ?,"
        " '2026-12-05T10:00:00')",
        (iid, str(png), png.stat().st_size))
    # US2/T031：markdown 内联本机图的登记行（path 与行 E 源码逐字一致，前端按 path 对表）
    att_img = [{"attachment_id": "local:seedimg", "name": "seed-g.png",
                "path": str(png), "kind": "image", "size": png.stat().st_size},
               {"attachment_id": "local:seedimg2", "name": png_sp.name,
                "path": str(png_sp), "kind": "image", "size": png_sp.stat().st_size}]
    conn.execute(
        "INSERT INTO attachments (attachment_id, instance_id, source, source_key,"
        " mime, local_path, sha256, size_bytes, created_at)"
        " VALUES ('local:seedimg', ?, 'local', 'seedimg', 'image/png', ?, 'seedsha2', ?,"
        " '2026-12-05T10:00:04')",
        (iid, str(png), png.stat().st_size))
    conn.execute(
        "INSERT INTO attachments (attachment_id, instance_id, source, source_key,"
        " mime, local_path, sha256, size_bytes, created_at)"
        " VALUES ('local:seedimg2', ?, 'local', 'seedimg2', 'image/png', ?, 'seedsha3', ?,"
        " '2026-12-05T10:00:04')",
        (iid, str(png_sp), png_sp.stat().st_size))
    rows = [
        ("out", "看看这张\n" + hint, "小满", "2026-12-05T10:00:00",
         json.dumps(att, ensure_ascii=False), ""),
        ("out", "这条带视频", "小满", "2026-12-05T10:00:01",
         json.dumps([{"attachment_id": "", "name": "seed-clip.mp4", "path": str(mp4),
                      "kind": "video", "size": mp4.stat().st_size}], ensure_ascii=False),
         "text"),
        ("in", "打字来的普通一行", "对方", "2026-12-05T10:00:02", "[]", ""),
        # D 行（007 切片B/US1）：markdown 行——标题/表格/代码/链接/坏链齐上，
        # 坏链 javascript: 必须退化成纯文本（FR-031：内容永不可执行）
        ("out", "# 周报\n\n要点：\n\n- 附件已传\n- 数据见下表\n\n"
                "| 项 | 值 |\n|---|---|\n| A | 1 |\n| B | 2 |\n\n"
                "```python\nprint(\"hello\")\n```\n\n"
                "[好链](https://example.com) 和 [坏链](javascript:alert(1))",
         "小满", "2026-12-05T10:00:03", "[]", "markdown"),
        # E 行（007 US2/T031）：markdown 内联图片三态——本机已登记（直出）、
        # 外链（折叠，点击前零请求；.invalid 永不解析→点击后退化链接）、
        # 未登记本机路径（占位）
        ("out", f"图片三态\n\n![本地图]({png})\n\n![带空格图](<{png_sp}>)\n\n"
                "![外链图](https://e2e-invalid.invalid/cat.png)\n\n"
                "![幽灵图](/nonexistent/ghost.png)",
         "小满", "2026-12-05T10:00:04",
         json.dumps(att_img, ensure_ascii=False), "markdown"),
    ]
    for direction, text, sender, ts, atts, fmt in rows:
        conn.execute(
            "INSERT INTO conversation_log (platform, conversation_id, chat_type,"
            " direction, text, sender_name, created_at, meta_json, attachments_json, format)"
            " VALUES ('voice', 'customer:zhp_voice', 'dm', ?, ?, ?, ?, '', ?, ?)",
            (direction, text, sender, ts, atts, fmt))
    conn.commit()
    conn.close()
    # 对话账本 2026-12-08 起并进 messages.db（一张账本）；页面投影读的是它。
    # 上面那份 conversation_log 只是老形态（state.db 本地残留），种子必须同时落进
    # messages.db——否则引擎启动时懒迁移已记过 done，页面一条也看不到（⑤A–E 全红，
    # 2026-12-24 实证）。同形同源：source=chlog、msg_ref=seed_<n>。
    mdb = app_dir / "data" / "messages.db"
    mconn = sqlite3.connect(str(mdb))
    mconn.executescript("""
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            direction TEXT NOT NULL CHECK (direction IN ('in', 'out')),
            source TEXT NOT NULL,
            chat_id TEXT NOT NULL,
            platform_sender TEXT NOT NULL DEFAULT '',
            sender_name TEXT NOT NULL DEFAULT '',
            sender_role TEXT NOT NULL DEFAULT '',
            text TEXT NOT NULL,
            msg_ref TEXT NOT NULL DEFAULT '',
            platform TEXT NOT NULL DEFAULT '',
            chat_type TEXT NOT NULL DEFAULT '',
            meta_json TEXT NOT NULL DEFAULT '',
            format TEXT NOT NULL DEFAULT '',
            attachments_json TEXT NOT NULL DEFAULT '',
            UNIQUE (source, msg_ref));
        CREATE TABLE IF NOT EXISTS _ledger_meta (
            key TEXT PRIMARY KEY, value TEXT NOT NULL DEFAULT '');
    """)
    for n, (direction, text, sender, ts, atts, fmt) in enumerate(rows):
        mconn.execute(
            "INSERT OR IGNORE INTO messages (ts, direction, source, chat_id, sender_name,"
            " sender_role, text, msg_ref, attachments_json, platform, chat_type, meta_json, format)"
            " VALUES (?, ?, 'chlog', 'customer:zhp_voice', ?, ?, ?, ?, ?, 'voice', 'dm', '', ?)",
            (ts, direction, sender, "self" if direction == "out" else "human", text,
             f"seed_{n}", atts if atts != "[]" else "", fmt))
    mconn.commit()
    mconn.close()


def rich_gate(page, base: str) -> None:
    """⑤富消息门：存量不变样 + 结构化附件卡（bug 面）+ 放大层 + 真实上传发送链。"""
    page.goto(f"{base}/app?t={int(time.time())}", wait_until="domcontentloaded")
    page.wait_for_timeout(2500)
    # A 行：图片卡出现（等投影，别硬睡）；提示行剥净；缩略图真加载
    try:
        page.wait_for_selector("a.attimg img", timeout=12000, state="visible")
        a_ok = True
    except Exception:
        a_ok = False
    check(a_ok, "⑤A 存量行带附件出图片卡（既有 bug 修复面）")
    if a_ok:
        bub = page.locator(".msg.agent .bub", has_text="看看这张").first
        check((bub.text_content() or "").strip() == "看看这张", "⑤A 行提示行剥净（显示=投影 FR-016）")
        check(page.locator("a.attimg img").first.evaluate("i=>i.naturalWidth>0") is True,
              "⑤图片缩略图真实加载（raw 端点 200）")
    # B 行：视频附件上窗（假 mp4 → error/超时回退文件卡，两种形态都算上窗）
    check(page.locator(".bub", has_text="seed-clip.mp4").count() >= 1,
          "⑤B 视频附件上窗（内嵌播放器或回退文件卡）")
    # C 行：纯存量文本原样
    check(page.locator(".bub", has_text="打字来的普通一行").count() >= 1,
          "⑤C 纯存量文本行原样渲染（FR-017）")
    # D 行（007 切片B/US1）：markdown 排版渲染——标题/表格/代码+复制/链接白名单
    try:
        page.wait_for_selector(".bub.md h1", timeout=8000, state="visible")
        md_ok = True
    except Exception:
        md_ok = False
    check(md_ok, "⑤D markdown 行按排版渲染（h1 出现）")
    if md_ok:
        md_bub = page.locator(".bub.md", has_text="周报").first
        check(md_bub.locator("table").count() >= 1, "⑤D 表格成表（th/td 结构）")
        check(md_bub.locator("table th").first.text_content().strip() == "项",
              "⑤D 表头正确（不是竖线文本）")
        check(md_bub.locator("pre code").count() >= 1, "⑤D 代码块渲染")
        check(md_bub.locator("pre .md-copy").count() >= 1, "⑤D 代码块带复制按钮")
        check(md_bub.locator("a[href='https://example.com']").count() == 1,
              "⑤D http 链接保留（新窗口打开属性）")
        check(md_bub.locator("a[href^='javascript']").count() == 0
              and "坏链" in (md_bub.text_content() or ""),
              "⑤D javascript: 链接退化成纯文本（FR-031 内容永不可执行）")
        # 点击 http 链接不得在 shell 里打开（TAURI 拦截/新窗）——只验证不崩页
        md_bub.locator("a[href='https://example.com']").click()
        page.wait_for_timeout(300)
    # E 行（US2/T031）：markdown 内联图片三态 + 外链点击前零网络请求（FR-011）
    try:
        page.wait_for_selector("a.md-inimg img", timeout=8000, state="visible")
        img_ok = True
    except Exception:
        img_ok = False
    check(img_ok, "⑤E markdown 本机图按附件 url 直出")
    if img_ok:
        e_bub = page.locator(".bub.md", has_text="图片三态").first
        check(e_bub.locator("a.md-inimg").count() == 2
              and "/api/app/attachments/" in
              (e_bub.locator("a.md-inimg img").first.get_attribute("src") or ""),
              "⑤E 内联图寻址走附件 raw 端点（不落本机路径）")
        check((e_bub.locator("a.md-inimg img").nth(1).get_attribute("src") or "")
              == "/api/app/attachments/local%3Aseedimg2/raw",
              "⑤E 带空格、中文路径的内联图也对得上附件（转义后的地址还原再比）")
        check(e_bub.locator(".md-imgph").count() == 1,
              "⑤E 未登记本机图落占位（src 不进 DOM）")
        fold = e_bub.locator(".md-imgfold")
        check(fold.count() == 1
              and e_bub.locator("img[src*='e2e-invalid']").count() == 0,
              "⑤E 外链图折叠块（DOM 无 img src）")
        before = page.evaluate(
            "performance.getEntriesByType('resource')"
            ".filter(r=>r.name.includes('e2e-invalid')).length")
        check(before == 0, "⑤E 点击前外链零网络请求（FR-011）")
        fold.first.click()
        try:
            page.wait_for_selector(".bub :text('图片加载失败')", timeout=12000)
            deg_ok = True
        except Exception:
            deg_ok = False
        check(deg_ok, "⑤E 外图加载失败退化为可点链接（.invalid 永不解析）")
        page.screenshot(path=str(ARTIFACTS / "rich-images.png"), full_page=True)
    page.screenshot(path=str(ARTIFACTS / "rich-markdown.png"), full_page=True)
    # 消息滚动在 #msgs 容器内，full_page 够不着——滚到顶拍附件卡全家福
    page.eval_on_selector("#msgs", "el=>el.scrollTop=0")
    page.wait_for_timeout(400)
    page.screenshot(path=str(ARTIFACTS / "rich-cards.png"), full_page=True)
    page.eval_on_selector("#msgs", "el=>el.scrollTop=99999")
    page.wait_for_timeout(300)
    # 打开附件（dl-r28，zhp 2026-12-24「最好用本地的预览打开，而不是你做的弹窗」）：
    # 点图片缩略图 = POST /internal/voice/attachment_open（交给系统看图打开，窗口不被盖住）；
    # 页内灯箱整套退役。这一枪拦在浏览器层回 ok——探针里不许真开预览。
    opened = []

    def _hold_open(route):
        try:
            opened.append(route.request.post_data_json)
        except Exception:
            opened.append({})
        route.fulfill(status=200, content_type="application/json", body='{"ok":true,"path":"x"}')

    page.route(re.compile(r"/internal/voice/attachment_open(\?.*)?$"), _hold_open)
    if a_ok:
        page.locator("a.attimg").first.click()
        page.wait_for_timeout(500)
        check(bool(opened) and opened[0].get("attachment_id") == "local:seedabc",
              "⑤点图片 = 交给系统看图打开（attachment_open 带登记号）")
        check(page.locator(".lightbox").count() == 0,
              "⑤页内灯箱已退役（看完图窗口还在，能接着说）")
        page.screenshot(path=str(ARTIFACTS / "rich-open.png"))
    # 真实发送链：用户路径 setInputFiles → sendText → 上传落账 → 投影出卡。
    # 等待锚=刚发那句话的气泡（种子卡会抢先满足 .attcard.img，不能拿它当信号）
    up_png = ARTIFACTS / "_rich-upload.png"
    shutil.copy(REPO / "mac-app/icon_1024.png", up_png)
    page.locator("#attInput").set_input_files(str(up_png))
    page.wait_for_timeout(300)
    page.fill("#textIn", "这是我刚发的图")
    page.locator("#sendBtn").click()
    try:
        page.wait_for_selector(".bub:has-text('这是我刚发的图')", timeout=15000)
        up_ok = page.locator(".msg.me:has-text('这是我刚发的图') a.attimg").count() >= 1
    except Exception:
        up_ok = False
    check(up_ok, "⑤上传→消息→窗口出卡（真实发送链）")
    page.screenshot(path=str(ARTIFACTS / "rich-sent.png"), full_page=True)
    # dark 主题附件卡证据（zhp 常用暗色；CSS 走主题变量，截图实证不靠推理）
    page.evaluate("fetch('/api/employee/config',{method:'PATCH',"
                  "headers:{'Content-Type':'application/json'},"
                  "body:JSON.stringify({'appearance.theme':'dark'})})")
    page.reload(wait_until="domcontentloaded")
    page.wait_for_timeout(2500)
    check(page.locator("a.attimg").first.is_visible(), "⑤dark 主题附件卡渲染")
    page.screenshot(path=str(ARTIFACTS / "rich-cards-dark.png"), full_page=True)
    page.evaluate("fetch('/api/employee/config',{method:'PATCH',"
                  "headers:{'Content-Type':'application/json'},"
                  "body:JSON.stringify({'appearance.theme':''})})")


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


# ── ⑥执行过程门（2026-12-11）：思考行上窗 + 看旧内容时新消息不拽走 ──────────────
DRAWER_IID = "11111111-1111-4111-8111-111111111e2e"
DRAWER_SID = "tx_message_1211_1400_e2edrawer"
DRAWER_TURNS = 14   # 折叠态每轮两行≈80px：14 轮保证时间线在 720p 视口里可滚


def _think_text(k: int) -> str:
    """第 3 轮一篇长思考（>1500 字，压旧截断线），其余短思考；都带空行分段。"""
    if k == 2:
        paras = [f"第{i}段：把刷新逻辑再推演一遍——锚行回原位、展开态不丢、"
                 f"在底部时继续跟随最新。" for i in range(40)]
        return "\n\n".join(paras)
    return f"这一轮先想 {k}：\n\n- 要不要调工具\n- 调完怎么回"


def _append_turns(db, start: int, n: int) -> None:
    """n 轮「思考→调用→结果」——与 agent 落库同形（assistant 行自带
    reasoning+tool_calls，tool 行回结果）。"""
    for k in range(start, start + n):
        cid = f"call_e2e_{k}"
        db.append_message(DRAWER_SID, "assistant", None, tool_calls=[{
            "id": cid, "type": "function",
            "function": {"name": "terminal",
                         "arguments": json.dumps({"cmd": f"echo 第{k}步"}, ensure_ascii=False)}}],
            reasoning=_think_text(k), chat_id="")
        db.append_message(DRAWER_SID, "tool", f"第{k}步 结果 ok",
                          tool_name="terminal", tool_call_id=cid, chat_id="")


def _drawer_db(root: Path):
    """经仓库自己的 SessionDB 写隔离 root 的实例库（与线上写入同形）。

    只在 --seed-drawer 子进程里调：harness 自己的 venv 只有 Playwright、没有
    引擎依赖，SessionDB 得换仓库解释器跑（见 _run_seed）。
    """
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    os.environ["DIGITAL_LIFE_ROOT"] = str(root)   # config 解析全落隔离 root，不读不写真实实例数据
    from infrastructure.ai.session_db import SessionDB

    return SessionDB(root / "apps" / DRAWER_IID / "data" / "state.db")


def _seed_drawer_cli(root: Path, start: str, n: int) -> None:
    """--seed-drawer 的执行体：start=init 建「不占进程的实例+会话」，否则从第 start 轮追加。"""
    if start != "init":
        db = _drawer_db(root)
        try:
            _append_turns(db, int(start), n)
        finally:
            db._conn.close()
        return
    app_dir = root / "apps" / DRAWER_IID
    (app_dir / "config").mkdir(parents=True, exist_ok=True)
    # apps-template 为空也能跑：实例发现的唯一事实源是 apps/<uuid>/config/app.yaml
    # 含 display_name。active: false——supervisor 不拉起进程，只借它的库给页面读。
    (app_dir / "config" / "app.yaml").write_text(
        f"display_name: 抽屉测试\nactive: false\n", encoding="utf-8")
    db = _drawer_db(root)
    try:
        db.create_session(DRAWER_SID, "e2e")
        db.append_message(DRAWER_SID, "user", content="唤醒原因\n把执行过程抽屉修好")
        _append_turns(db, 0, n)
    finally:
        db._conn.close()


def _run_seed(root: Path, start: str, n: int) -> None:
    """换仓库解释器跑 --seed-drawer（引擎起前建库 / 页面开着时追加都走这里）。"""
    r = subprocess.run(
        [str(REPO / ".venv/bin/python3"), str(Path(__file__).resolve()), "--seed-drawer",
         str(root), start, str(n)],
        cwd=str(REPO), env=os.environ | {"DIGITAL_LIFE_ROOT": str(root)},
        capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError("抽屉种子写入失败：" + r.stderr[-400:])


def _append_drawer_turns(root: Path, start: int, n: int) -> None:
    """页面开着的时候往库里追加——模拟「唤醒还在跑、新消息不断来」。"""
    _run_seed(root, str(start), n)


def _seed_drawer_init(root: Path) -> None:
    """IsolatedEngine 的 seed 钩子：引擎起前落不占进程的实例 + 一段带思考的会话。"""
    _run_seed(root, "init", DRAWER_TURNS)


def _turns_gap(page) -> float:
    """时间线距底部多少像素（0=贴底）。"""
    return float(page.evaluate(
        "()=>{const t=document.getElementById('turns');"
        "return t.scrollHeight-t.scrollTop-t.clientHeight;}"))


def _wait_turns(page, n: int) -> bool:
    try:
        page.wait_for_function(
            "n=>document.querySelectorAll('#turns .trn').length>=n", arg=n, timeout=12000)
        return True
    except Exception:
        return False


def drawer_gate(page, base: str, root: Path) -> None:
    """⑥执行过程门：思考行上窗且给全文；看旧内容时新消息不拽视线、展开不丢。

    2026-12-11 zhp 两问：①展开旧步骤在看，新消息一来就跳到底 ②思考过程看不到。
    ②的根因在接口存档路径漏带 reasoning（pytest 锁：tests/test_console_session_full_payload.py）
    ——隔离引擎的 /full 存档查找按代码根解析、恒走 DB 回落，所以这里守的是页面侧
    「拿到 reasoning 就画、画全文」；①守页面侧视图状态。
    """
    page.goto(f"{base}/app?t={int(time.time())}", wait_until="domcontentloaded")
    page.wait_for_timeout(2500)
    page.locator("#btnDrawer").click()
    try:
        page.wait_for_selector("#turns .st-think", timeout=12000)
        opened = True
    except Exception:
        opened = False
    check(opened, "⑥A 执行过程出「思考」行")
    if not opened:
        return
    n_think = page.locator("#turns .st-think").count()
    check(n_think == DRAWER_TURNS, f"⑥A 思考行数=带思考的轮数（{DRAWER_TURNS}）", f"实际 {n_think}")
    check(_turns_gap(page) <= 48, "⑥C 打开即定位到最新", f"距底 {_turns_gap(page):.0f}px")
    # B：长思考点开给全文（旧上限 1500 字截断）、分段保留
    think = page.locator("#turns .st-think").nth(2)
    think.click()
    full = think.locator(".full")
    got = full.text_content() or ""
    want = _think_text(2)
    check(len(want) > 1500 and got == want, "⑥B 思考全文不截断", f"{len(got)}/{len(want)} 字")
    check(full.evaluate("el=>getComputedStyle(el).whiteSpace") == "pre-wrap",
          "⑥B 思考分段保留（换行不折成一行）")
    page.screenshot(path=str(ARTIFACTS / "drawer-think.png"))
    # D/E：往上翻、点开早先一步 → 执行还在跑（库追加）→ 视线不动、展开不丢、亮提示
    first_tool = page.locator("#turns .st-tool").first
    page.eval_on_selector("#turns", "el=>el.scrollTop=0")
    page.wait_for_timeout(200)
    first_tool.click()
    first_tool.evaluate("el=>el.dataset.probe='old'")   # 重画探针：DOM 换新后它必消失
    top0 = first_tool.evaluate("el=>el.getBoundingClientRect().top")
    n0 = page.locator("#turns .trn").count()
    _append_drawer_turns(root, DRAWER_TURNS, 2)
    check(_wait_turns(page, n0 + 2), "⑥D 新内容已上时间线", f"{n0}→{page.locator('#turns .trn').count()} 轮")
    top1 = first_tool.evaluate("el=>el.getBoundingClientRect().top")
    # 2026-12-24 时间线一套画法：没变的块不碰——新内容到了（上一条已核），正在看的这一块还是原来那个节点
    check(first_tool.evaluate("el=>el.dataset.probe") == "old", "⑥D 没变的块原节点还在（没变的不碰）")
    check("exp" in (first_tool.get_attribute("class") or ""), "⑥D 重画后点开的行还开着")
    check(abs(top1 - top0) <= 1, "⑥D 重画后视线不动（正在看的行停在原位）", f"挪了 {top1 - top0:.1f}px")
    shown = page.locator("#turnsNew").is_visible()
    check(shown, "⑥E 没跟随时亮「新内容」提示")
    if shown:   # 提示没亮就别点（点了只会超时崩掉，后面的失败项就报不出来）
        page.screenshot(path=str(ARTIFACTS / "drawer-new-pill.png"))
        page.locator("#turnsNew").click()
        page.wait_for_timeout(200)
    check(_turns_gap(page) <= 48, "⑥E 点提示回到最新", f"距底 {_turns_gap(page):.0f}px")
    check(not page.locator("#turnsNew").is_visible(), "⑥E 回到底部后提示收起")
    # F：在底部=跟随最新，不亮提示；跟随态重画同样不清展开态
    n1 = page.locator("#turns .trn").count()
    _append_drawer_turns(root, DRAWER_TURNS + 2, 1)
    check(_wait_turns(page, n1 + 1), "⑥F 新内容已上时间线（在底部时）")
    check(_turns_gap(page) <= 48, "⑥F 在底部时跟随最新", f"距底 {_turns_gap(page):.0f}px")
    check(not page.locator("#turnsNew").is_visible(), "⑥F 跟随态不亮提示")
    check(page.locator("#turns .step.exp").count() == 2, "⑥F 跟随态重画不清展开态",
          f"展开 {page.locator('#turns .step.exp').count()} 行")
    # G：关了再开=重新定位到最新、干净视图（这次的展开/滚动位不跨开合保留）
    page.locator("#drawerClose").click()
    page.wait_for_timeout(300)
    page.locator("#btnDrawer").click()
    try:
        page.wait_for_function("()=>document.querySelectorAll('#turns .step.exp').length===0",
                               timeout=12000)
        fresh = True
    except Exception:
        fresh = False
    check(fresh and _turns_gap(page) <= 48, "⑥G 关了再开=定位到最新", f"距底 {_turns_gap(page):.0f}px")
    page.locator("#drawerClose").click()


# ── ⑦模式切换门（2026-12-12）：待机/聆听换位 + 双击对话⇄待机 ──────────────────
MIC_ORDER = ["对话", "待机", "聆听", "静音"]
# (running, _silentOn, _silentPersist, micMuted) → 双击去向；只有「正在对话」翻到待机
MIC_DBL_TABLE = [
    ("对话", (True, False, False, False), "persist"),
    ("待机", (True, True, True, False), "listen"),
    ("聆听", (True, True, False, False), "listen"),
    ("静音（底下是对话）", (True, False, False, True), "listen"),
    ("静音（底下是待机）", (True, True, True, True), "listen"),
    ("未开启", (False, False, False, False), "listen"),
]
_MIC_MOON = '#micIco svg path[d^="M20.5 14.5"]'   # IC_PERSIST（待机=月亮）的首段路径
_MIC_MIC = '#micIco svg path[d="M5 10v1a7 7 0 0 0 14 0v-1"]'   # IC_LISTEN（对话=麦克风）


def _mic_state(page, st: tuple) -> None:
    page.evaluate("([r,s,p,m])=>{running=r;_silentOn=s;_silentPersist=p;micMuted=m;}", list(st))


def _mic_dbl(page) -> None:
    """真双击。连续双击之间不用拿别的点击去隔（有对话内容的页面上乱点会点到
    东西、盖住按钮）：⑦B 断言恰好触发一次，串出第二次会直接报失败。"""
    page.locator("#micBtn").dblclick(force=True)   # .run 态有声浪动画，跳过稳定性检查
    page.wait_for_timeout(300)


def _mic_view(page) -> dict:
    return page.evaluate(
        "()=>({silent:_silentOn,persist:_silentOn&&_silentPersist,muted:micMuted,"
        "cls:document.getElementById('micBtn').className,"
        "badge:document.getElementById('recBadge').textContent,"
        "bcls:document.getElementById('recBadge').className,"
        "bcolor:getComputedStyle(document.getElementById('recBadge')).backgroundColor,"
        "moon:!!document.querySelector('" + _MIC_MOON + "'),"
        "mic:!!document.querySelector('" + _MIC_MIC + "'),"
        "mode:localStorage.getItem('dl_voice_mode')})")


def _toast_seen(page, text: str) -> bool:
    return page.locator("#main > div.sys", has_text=text).count() > 0


def _is_listen(v: dict) -> bool:
    return (not v["silent"]) and (not v["muted"]) and v["badge"] == "对话" \
        and "sil" not in v["cls"] and v["mic"] and (not v["moon"]) and v["mode"] == "listen"


def _last_action(ctrl: list[dict]) -> object:
    """最近一条发给引擎的指令名；一条都没发（坏页面）返回 None——门要报失败，不能崩。"""
    return ctrl[-1].get("action") if ctrl else None


def mode_gate(page, base: str) -> None:
    """⑦模式切换门：菜单顺序（待机在聆听前）+ 双击 micBtn 的去向与真实切换链。

    2026-12-12 zhp 两问：①待机和聆听位置互换；②双击=对话⇄待机，其余状态回对话。
    ⑦B 把 recPopPick 换成桩，只验「当前状态 → 去哪」的判定和双击事件真接上了
    （不开会话）；⑦C 还原真函数、拦两个 HTTP 端点，走真实 setSilent 链验徽标/
    图标/提示/记忆/发给引擎的指令。会话状态是页面内伪造的，不碰引擎的语音会话。
    """
    # ⑦A 菜单顺序（从干净页面开始：前面的门可能留着抽屉/放大层，会盖住麦克风按钮）
    page.goto(f"{base}/app?t={int(time.time())}", wait_until="domcontentloaded")
    page.wait_for_timeout(2500)
    page.locator("#micBtn").hover()
    page.wait_for_timeout(300)
    labels = page.evaluate(
        "Array.from(document.querySelectorAll('#recPop .rpop .lb'))"
        ".map(el=>el.textContent.replace('✓ ','').trim())")
    check(labels == MIC_ORDER, "⑦A 收音菜单顺序：对话/待机/聆听/静音", "/".join(labels))
    page.screenshot(path=str(ARTIFACTS / "mode-menu.png"))
    page.mouse.move(600, 300)   # 移开鼠标收起悬停菜单（不点击——点到什么因页面内容而异）
    page.wait_for_timeout(300)

    # ⑦B 去向表（桩：只记录去向，不动会话）
    page.evaluate("""()=>{
      window.__micPicks=[];
      window.__realRecPopPick=recPopPick;
      recPopPick=async act=>{window.__micPicks.push(act);};
    }""")
    titles_ok = True
    for name, st, want in MIC_DBL_TABLE:
        _mic_state(page, st)
        titles_ok = titles_ok and ("双击" in (page.evaluate("()=>micBtnTitle()") or ""))
        page.evaluate("()=>{window.__micPicks=[];}")
        _mic_dbl(page)
        picks = page.evaluate("()=>window.__micPicks")
        check(picks == [want], f"⑦B 双击去向：{name} → {want}", str(picks))
    check(titles_ok, "⑦B 各状态悬停提示都写明双击去向")
    _mic_state(page, (True, False, False, False))
    page.evaluate("()=>{window.__micPicks=[];}")
    page.locator("#micBtn").click(force=True)   # 单击照旧不做事——选状态走悬停菜单
    page.wait_for_timeout(300)
    picks = page.evaluate("()=>window.__micPicks")
    check(picks == [], "⑦B 单击不切状态", str(picks))

    # ⑦C 真实切换链（还原真函数；两个 HTTP 端点拦在页面侧）
    page.reload(wait_until="domcontentloaded")
    page.wait_for_timeout(1800)
    ctrl: list[dict] = []

    def on_ctrl(route) -> None:
        ctrl.append(json.loads(route.request.post_data or "{}"))
        route.fulfill(status=200, content_type="application/json", body='{"ok":true}')

    page.route("**/internal/voice/session_control", on_ctrl)
    page.route("**/internal/voice/session_state*",
               lambda r: r.fulfill(status=200, content_type="application/json",
                                   body='{"active":true}'))
    page.evaluate("()=>{running=true;setMic(true);setVoiceStatePill();}")   # 对话态（会话在跑；不开真 WS）
    page.wait_for_timeout(100)
    v = _mic_view(page)
    check(_is_listen(v), "⑦C 起点=对话态", json.dumps(v, ensure_ascii=False))

    _mic_dbl(page)   # 对话 → 待机
    v = _mic_view(page)
    check(v["persist"] and v["badge"] == "待机" and "sil" in v["cls"] and v["moon"]
          and v["mode"] == "silent_persist",
          "⑦C 对话 → 待机（徽标/月亮图标/记忆）", json.dumps(v, ensure_ascii=False))
    check("ear" not in v["bcls"], "⑦C 待机的状态牌不戴聆听的类（两档各一色，2026-12-24）",
          json.dumps(v, ensure_ascii=False))
    idle_bg = v["bcolor"]
    last = ctrl[-1] if ctrl else {}
    check(last.get("action") == "set_silent_period"
          and (last.get("params") or {}).get("persist") is True,
          "⑦C 发给引擎：进入待机（persist=true）", json.dumps(last, ensure_ascii=False))
    check(_toast_seen(page, "已切到待机"), "⑦C 切换有面上提示")
    page.screenshot(path=str(ARTIFACTS / "mode-persist.png"))

    # ⑦D 待机 ≠ 聆听：状态牌必须是两种颜色（zhp 2026-12-24「似乎颜色没区别」——
    # 此前两档共用 .sil，实测背景/前景/描边三项逐字节相同）
    page.evaluate("()=>{setSilentUI(true,[],false);}")   # 聆听态
    page.wait_for_timeout(150)
    v = _mic_view(page)
    check(v["badge"] == "聆听" and "ear" in v["bcls"] and "ear" in v["cls"],
          "⑦D 聆听态戴 ear 类（状态牌与麦克风）", json.dumps(v, ensure_ascii=False))
    check(v["bcolor"] != idle_bg, "⑦D 待机和聆听的状态牌颜色不同",
          f"待机 {idle_bg} / 聆听 {v['bcolor']}")
    page.screenshot(path=str(ARTIFACTS / "mode-ear.png"))
    page.evaluate("()=>{setSilentUI(true,[],true);}")   # 还原待机：下一步要验「待机 → 对话」

    _mic_dbl(page)   # 待机 → 对话
    v = _mic_view(page)
    check(_is_listen(v), "⑦C 待机 → 对话", json.dumps(v, ensure_ascii=False))
    check(_last_action(ctrl) == "end_silent_period", "⑦C 发给引擎：退出待机",
          json.dumps(ctrl[-1], ensure_ascii=False) if ctrl else "没发请求")
    check(_toast_seen(page, "已切回对话"), "⑦C 切回有面上提示")

    page.evaluate("()=>{setSilentUI(true,[],false);}")   # 聆听态（只置界面状态，不发请求）
    _mic_dbl(page)   # 聆听 → 对话
    check(_is_listen(_mic_view(page)) and _last_action(ctrl) == "end_silent_period",
          "⑦C 聆听 → 对话")

    page.evaluate("()=>{setSilentUI(true,[],true);setMicMuted(true);}")   # 静音（底下是待机）
    page.wait_for_timeout(100)
    _mic_dbl(page)   # 静音 → 恢复收音并回对话
    v = _mic_view(page)
    check(_is_listen(v) and _toast_seen(page, "已恢复收音"),
          "⑦C 静音 → 恢复收音并回对话", json.dumps(v, ensure_ascii=False))

    page.evaluate("()=>{setMicMuted(true);}")   # 静音（底下是对话）：只恢复收音，不发静默指令
    page.wait_for_timeout(100)
    n_ctrl = len(ctrl)
    _mic_dbl(page)
    check(_is_listen(_mic_view(page)) and len(ctrl) == n_ctrl
          and _toast_seen(page, "已恢复收音"),
          "⑦C 静音（底下是对话）→ 只恢复收音")

    page.unroute("**/internal/voice/session_control", on_ctrl)
    page.unroute("**/internal/voice/session_state*")
    page.reload(wait_until="domcontentloaded")   # 页面状态是伪造的：重载归零，不留给后面的门


# ── 主流程 ────────────────────────────────────────────────
# ── ⑧单气泡门（2026-12-17 双渲染根治）：TA 回复的两个来路只画一次 ────────────────
def _bub_count(page, text: str) -> int:
    """消息区里正文恰好等于 text 的 TA 气泡数——认领对了恒为 1。"""
    return int(page.evaluate(
        "t=>[...document.querySelectorAll('.msg.agent .bub')].filter(b=>b.textContent===t).length",
        text))


def _append_out_rows(root: Path, rows: list[tuple[str, str]]) -> None:
    """给每个实例的通道账本（messages.db）追加 voice 通道 out 行。

    rows=(text, ts)。页面自动选中的实例不确定——逐库都落，断言按文本定位、与实例
    无关。引擎在跑时直写安全：读侧每请求新连接（同 seed_rich_rows）。
    """
    import sqlite3

    for app_dir in sorted((root / "apps").iterdir()):
        db = app_dir / "data" / "messages.db"
        if not (app_dir.is_dir() and db.exists()):
            continue
        conn = sqlite3.connect(str(db), timeout=5)
        try:
            for text, ts in rows:
                # msg_ref 必须逐行唯一（UNIQUE(source, msg_ref) 签收约束）
                conn.execute(
                    "INSERT INTO messages (ts, direction, source, chat_id, sender_name, text,"
                    " msg_ref, attachments_json, platform, chat_type, meta_json, format)"
                    " VALUES (?, 'out', 'e2e:dup', 'customer:zhp_voice', '小满', ?, ?, '[]',"
                    " 'voice', 'dm', '', '')",
                    (ts, text, f"e2e-dup-{time.time_ns()}"))
            conn.commit()
        finally:
            conn.close()


def dup_gate(page, base: str, root: Path) -> None:
    """⑧单气泡门：TA 的一条回复有实时事件、账本投影两个来路，谁先到都只画一次。

    真机事故（2026-12-17 18:13）：页面整页重载后壳里的语音会话还在跑、hello 不再
    来，页面停在"没在会话中"——投影走离线分支把 out 行再画一遍，叠在 agent_reply
    的实时气泡上=同一条回复两个气泡。网页模式没有壳，这里直接摆出同一种状态
    （running=false，事件照样进 dispatchVoiceEvent）验认领逻辑本身。

    A 实时先到（真机顺序）  B 投影先到  C 旧行不认（认了=新回复丢）
    D 连发不同文各归各      E markdown 流式全文原地收拢  F hello 入口重构冒烟
    """
    import datetime as dt

    tok = str(int(time.time()) % 100000)
    t1, t2, t3, t4, t5 = (f"{name}·{tok}" for name in
                          ("实时先到", "投影先到", "旧历史行", "连发甲", "连发乙"))

    def now_iso(offset_s: float = 0.0) -> str:
        return (dt.datetime.now().astimezone()
                + dt.timedelta(seconds=offset_s)).isoformat(timespec="milliseconds")

    page.goto(f"{base}/app?t={int(time.time())}", wait_until="domcontentloaded")
    page.wait_for_timeout(2500)
    # A：agent_reply 先画 → 账本行随后落库 → 等一轮 3 秒投影（不催，走自然轮询这条兜底路）
    page.evaluate("t=>dispatchVoiceEvent({type:'agent_reply',text:t})", t1)
    check(_bub_count(page, t1) == 1, "⑧A 实时事件上屏 1 个气泡")
    _append_out_rows(root, [(t1, now_iso())])
    page.wait_for_timeout(4200)
    n = _bub_count(page, t1)
    check(n == 1, "⑧A 实时先到：投影认领同一气泡，不双画", f"气泡数={n}")
    # B：账本行先被投影画出 → agent_reply 后到
    _append_out_rows(root, [(t2, now_iso())])
    page.evaluate("histKick()")
    page.wait_for_timeout(700)
    check(_bub_count(page, t2) == 1, "⑧B 投影上屏 1 个气泡")
    page.evaluate("t=>dispatchVoiceEvent({type:'agent_reply',text:t})", t2)
    page.wait_for_timeout(300)
    n = _bub_count(page, t2)
    check(n == 1, "⑧B 投影先到：实时事件认领同一气泡，不双画", f"气泡数={n}")
    # C：两天前的历史行与新回复同文——历史行不能被认领，新回复必须另起气泡
    _append_out_rows(root, [(t3, now_iso(-2 * 86400))])
    page.evaluate("histKick()")
    page.wait_for_timeout(700)
    check(_bub_count(page, t3) == 1, "⑧C 旧历史行上屏 1 个气泡")
    page.evaluate("t=>dispatchVoiceEvent({type:'agent_reply',text:t})", t3)
    page.wait_for_timeout(300)
    n = _bub_count(page, t3)
    check(n == 2, "⑧C 旧行不认领：新回复另起气泡（防丢消息）", f"气泡数={n}")
    # D：连发两句不同文——各归各，不能被误并
    for t in (t4, t5):
        page.evaluate("t=>dispatchVoiceEvent({type:'agent_reply',text:t})", t)
    page.wait_for_timeout(300)
    check(_bub_count(page, t4) == 1 and _bub_count(page, t5) == 1,
          "⑧D 连发两句不同文：各 1 个气泡")
    # E：markdown 流式——reply_delta 拼气泡，agent_reply 全文到达原地收拢（比源文不比渲染文本）。
    # 先来一帧 event_sent 把上一条回复闭合（真机上新一轮回复必有人先说话；不闭合=replyFullSet
    # 仍为真，流式段本就不进气泡，这项会假过）
    page.evaluate("dispatchVoiceEvent({type:'event_sent',text:'接着说',speaker:''})")
    parts = [f"**{t4}**\n\n", "第二段"]
    page.evaluate(
        "ps=>{for(const s of ps)dispatchVoiceEvent({type:'reply_delta',text:s,format:'markdown'});}",
        parts)
    page.wait_for_timeout(200)
    streamed = int(page.evaluate(
        "t=>[...document.querySelectorAll('.msg.agent .bub.md')].filter(b=>b.textContent.includes(t)).length",
        t4))
    check(streamed == 1, "⑧E 流式段已拼出 1 个 markdown 气泡（前提成立）", f"气泡数={streamed}")
    page.evaluate(
        "t=>dispatchVoiceEvent({type:'agent_reply',text:t,format:'markdown'})", "".join(parts))
    page.wait_for_timeout(300)
    n = int(page.evaluate(
        "t=>[...document.querySelectorAll('.msg.agent .bub.md')].filter(b=>b.textContent.includes(t)).length",
        t4))
    check(n == 1, "⑧E markdown 流式全文到达：原地收拢成 1 个气泡", f"气泡数={n}")
    # F：hello 入口重构成 onSessionAlive（补握手与它共用）——网页模式下走一遍不炸、running 置真
    page.evaluate("running=false;dispatchVoiceEvent({type:'hello'})")
    alive = page.evaluate("running")
    check(alive is True, "⑧F hello → onSessionAlive：running 置真")
    page.evaluate("endSession(false,true)")   # 复位，不留状态


def _iso_now(offset_s: float = 0.0) -> str:
    import datetime as dt

    return (dt.datetime.now().astimezone()
            + dt.timedelta(seconds=offset_s)).isoformat(timespec="milliseconds")


def _append_in_rows(root: Path, rows: list[tuple[str, str, str]]) -> None:
    """给每个实例的通道账本（messages.db）追加 voice 通道 in 行。rows=(text, sender_name, meta_json)。

    页面自动选中的实例不确定——逐库都落，断言按文本定位（同 _append_out_rows）。
    """
    import sqlite3

    for app_dir in sorted((root / "apps").iterdir()):
        db = app_dir / "data" / "messages.db"
        if not (app_dir.is_dir() and db.exists()):
            continue
        conn = sqlite3.connect(str(db), timeout=5)
        try:
            for text, sender, meta in rows:
                conn.execute(
                    "INSERT INTO messages (ts, direction, source, chat_id, sender_name, text,"
                    " msg_ref, attachments_json, platform, chat_type, meta_json, format)"
                    " VALUES (?, 'in', 'e2e:label', 'customer:zhp_voice', ?, ?, ?, '[]',"
                    " 'voice', 'dm', ?, '')",
                    (_iso_now(), sender, text, f"e2e-label-{time.time_ns()}", meta))
            conn.commit()
        finally:
            conn.close()


def _row_id(root: Path, needle: str) -> int:
    """账本行 id（标注按它存）：哪库里有这句就取哪库的。"""
    import sqlite3

    for app_dir in sorted((root / "apps").iterdir()):
        db = app_dir / "data" / "messages.db"
        if not (app_dir.is_dir() and db.exists()):
            continue
        conn = sqlite3.connect(str(db), timeout=5)
        try:
            row = conn.execute(
                "SELECT id FROM messages WHERE text LIKE ? ORDER BY id DESC LIMIT 1",
                (f"%{needle}%",)).fetchone()
        finally:
            conn.close()
        if row:
            return int(row[0])
    return 0


def label_gate(page, base: str, root: Path) -> None:
    """⑨话语标注门（2026-12-17 zhp「说完话顺手标一下，后台自动加工」；2026-12-21 悬浮
    工具条版）：悬停我说的话气泡旁浮出「是我 / 混 / 不是我 / ＋新成员」横条，点了立刻存
    （POST /internal/voice/utterance_label，按账本行号），标过的行留一枚小签、重开页面
    选中态还在；打字行、TA 的消息不挂。

    A 语音行挂标签行，打字行/TA 消息不挂     B 点「是我」→ 请求体对 + 真落 labels.json + 选中态
    C 重开页面选中态还在                     D 换标签 / 再点一下取消
    E 存失败：选中态回弹，不留下假选中
    """
    tok = str(int(time.time()) % 100000)
    t_voice, t_typed = f"这句是我说的吗·{tok}", f"这句是打字的·{tok}"
    _append_in_rows(root, [(f"说话人：{t_voice}", "说话人", ""),
                           (t_typed, "对方", '{"media": "text"}')])

    def load() -> None:
        page.goto(f"{base}/app?t={int(time.time())}", wait_until="domcontentloaded")
        page.wait_for_timeout(2500)
        page.evaluate("histKick()")
        page.wait_for_timeout(700)

    def row_of(text: str) -> dict | None:
        # on = 这一行「标过」：认 .ulab-wrap 自己的 .on（小签常在靠它）。12-23 起没标的行也带着一枚
        # 写着「标注」的小签（悬停才现），不能再拿「有没有 .ulab-chip」当标过。
        return page.evaluate(
            "t=>{const b=[...document.querySelectorAll('.msg.me .bub')].find(x=>x.textContent===t);"
            "if(!b)return null;const m=b.closest('.msg');m.dispatchEvent(new MouseEvent('mouseenter'));"
            "const s=m.querySelector('.ulab-pop .ulab-b.sel');"
            "return {tx:m.classList.contains('tx'),on:!!m.querySelector('.ulab-wrap.on'),"
            "chips:[...m.querySelectorAll('.ulab-pop .ulab-b')].map(x=>x.textContent),sel:s?s.dataset.l:''};}",
            text)

    def click(text: str, label: str) -> None:
        page.evaluate(
            "([t,l])=>{const b=[...document.querySelectorAll('.msg.me .bub')].find(x=>x.textContent===t);"
            "const m=b.closest('.msg');m.dispatchEvent(new MouseEvent('mouseenter'));"
            "m.querySelector(`.ulab-b[data-l=\"${l}\"]`).click();}", [text, label])
        page.wait_for_timeout(600)

    def shown(d: dict | None) -> str:
        return json.dumps(d, ensure_ascii=False) if d is not None else "没找到这一行"

    load()
    v, ty = row_of(t_voice), row_of(t_typed)
    check(v is not None and v["chips"] == ["是我", "混", "不是我", "＋新成员"] and not v["tx"],
          "⑨A 语音行悬停浮出「是我 / 混 / 不是我 / ＋新成员」工具条", shown(v))
    check(ty is not None and ty["tx"] and ty["chips"] == [] and not ty["on"], "⑨A 打字行不挂标注", shown(ty))
    check(page.evaluate("document.querySelectorAll('.msg.agent .ulab-wrap').length") == 0,
          "⑨A TA 的消息不挂标注")
    posts: list[dict] = []
    page.on("request", lambda r: posts.append(r.post_data_json)
            if r.url.endswith("/internal/voice/utterance_label") else None)
    inst = str(page.evaluate("selId"))
    rid = _row_id(root, t_voice)
    labels_path = root / "apps" / inst / "data" / "perception" / "utterance_archive" / "labels.json"

    def saved() -> dict:
        return json.loads(labels_path.read_text(encoding="utf-8")) if labels_path.exists() else {}

    # B：点「是我」
    click(t_voice, "me")
    check(posts[-1:] == [{"instance": inst, "row_id": rid, "label": "me", "text": t_voice}],
          "⑨B 点「是我」→ 请求体 = 实例 + 账本行号 + me + 这句话", json.dumps(posts[-1:], ensure_ascii=False))
    check(saved().get(str(rid), {}).get("label") == "me",
          "⑨B 真落盘：labels.json 里这一行 = me", str(labels_path))
    v = row_of(t_voice)
    check(v is not None and v["sel"] == "me" and v["on"], "⑨B 页面立刻显示选中「是我」", shown(v))
    # ②截图自查（选中态 + 悬停态——标签行平时半透明，鼠标移上去才清楚）。主题走真实
    # 路径（PATCH 配置 + 重开），先记原值 finally 还原——测试不得留状态（同 ui_smoke）
    def shot() -> None:
        page.evaluate(
            "t=>{const b=[...document.querySelectorAll('.msg.me .bub')].find(x=>x.textContent===t);"
            "b.closest('.msg').scrollIntoView({block:'center'});}", t_voice)
        page.wait_for_timeout(300)
        page.locator(".msg.me", has_text=t_voice).first.hover()
        page.wait_for_timeout(350)
        name = page.evaluate("document.documentElement.dataset.theme") or "light"
        page.screenshot(path=str(ARTIFACTS / f"label-{name}.png"))

    def theme(t: str) -> None:
        page.evaluate(
            "t=>fetch('/api/employee/config',{method:'PATCH',"
            "headers:{'Content-Type':'application/json'},body:JSON.stringify({'appearance.theme':t})})", t)

    _orig = page.evaluate(
        "fetch('/api/employee/config').then(r=>r.json()).then(d=>{"
        "const vals={};for(const sec of (d.sections||[]))for(const f of (sec.fields||[]))vals[f.key]=f.value;"
        "return vals['appearance.theme']??'';})")
    try:
        for t in ("light", "dark"):
            theme(t)
            load()
            shot()
        check(True, "②标签行双主题截图（label-light/dark.png）→ 人工审美自查")
    finally:
        theme(_orig or "")
    # C：重开
    load()
    v = row_of(t_voice)
    check(v is not None and v["sel"] == "me" and v["on"], "⑨C 重开页面：选中态还在", shown(v))
    # D：换标签，再点一下取消
    click(t_voice, "other")
    check(posts[-1]["label"] == "other" and row_of(t_voice)["sel"] == "other", "⑨D 换成「不是我」")
    click(t_voice, "other")
    check(posts[-1]["label"] == "" and row_of(t_voice)["sel"] == "" and str(rid) not in saved(),
          "⑨D 再点一下 = 取消：页面清掉、文件里也删掉这一行", json.dumps(posts[-1:], ensure_ascii=False))
    load()
    check(row_of(t_voice)["sel"] == "", "⑨D 重开页面：没有残留选中")
    # E：存失败 → 回弹
    page.route("**/internal/voice/utterance_label", lambda route: route.abort())
    click(t_voice, "mixed")
    v = row_of(t_voice)
    check(v is not None and v["sel"] == "" and not v["on"], "⑨E 存失败：选中态回弹，不留假选中", shown(v))
    check(page.evaluate("[...document.querySelectorAll('.sys')].some(x=>x.textContent.includes('标注没存上'))"),
          "⑨E 存失败：提示「标注没存上」")
    page.unroute("**/internal/voice/utterance_label")


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "--seed-drawer":   # 内部子命令，见 _run_seed
        _seed_drawer_cli(Path(sys.argv[2]), sys.argv[3], int(sys.argv[4]))
        return 0
    ap = argparse.ArgumentParser()
    ap.add_argument("--voice", action="store_true", help="追加④语音链（网络+凭据）")
    ap.add_argument("--rich", action="store_true", help="追加⑤富消息门（007 切片A；需隔离引擎）")
    ap.add_argument("--drawer", action="store_true", help="追加⑥执行过程门（思考行+看旧内容不被拽走；需隔离引擎）")
    ap.add_argument("--mode", action="store_true", help="追加⑦模式切换门（菜单顺序+双击对话⇄待机；需隔离引擎）")
    ap.add_argument("--dup", action="store_true", help="追加⑧单气泡门（TA 回复实时/投影两路只画一次；需隔离引擎）")
    ap.add_argument("--label", action="store_true", help="追加⑨话语标注门（是我/混/不是我：点了就存、重开还在；需隔离引擎）")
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
        if args.rich or args.drawer or args.mode or args.dup or args.label:
            print("❌ --rich/--drawer/--mode/--dup/--label 需要隔离引擎（种子落临时 root），与 --attach 互斥")
            return 1
    else:
        # 引擎起后任何一步失败都必须收引擎（2026-12-05 教训：种子 SQL 挂在
        # stop 之前 → 孤儿 master 占全局单例锁，后续健康探针全超时）
        try:
            engine = IsolatedEngine(with_creds=args.voice,   # 语音链必带凭据（否则凭据闸必失败）
                                    seed=(_seed_drawer_init if args.drawer else None))
            base, port = f"http://127.0.0.1:{engine.port}", engine.port
            print(f"隔离引擎 → {base}（root={engine.tmp}）")
            if args.rich:
                seed_rich_rows(engine.tmp)   # 开页前落种子（引擎起后直写 state.db 安全：读侧每请求新连接）
        except Exception:
            if engine:
                engine.stop()
                shutil.rmtree(engine.tmp, ignore_errors=True)
            raise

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
            # 静音钳：--voice 会拿到真 TTS 音频，别让它真的从机器喇叭放出来
            page.add_init_script(MUTE_SPEAKER_JS)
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
                if args.rich:
                    rich_gate(page, base)
                if args.drawer:
                    drawer_gate(page, base, engine.tmp)
                if args.mode:
                    mode_gate(page, base)
                if args.dup:
                    dup_gate(page, base, engine.tmp)   # type: ignore[arg-type]
                if args.label:
                    label_gate(page, base, engine.tmp)   # type: ignore[arg-type]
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
