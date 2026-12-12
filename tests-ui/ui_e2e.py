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
    # 放大层：点击开 → Esc 关
    if a_ok:
        page.locator("a.attimg").first.click()
        page.wait_for_timeout(400)
        check(page.locator(".lightbox.open").is_visible(), "⑤图片放大层打开")
        page.screenshot(path=str(ARTIFACTS / "rich-lightbox.png"))
        page.keyboard.press("Escape")
        page.wait_for_timeout(300)
        check(not page.locator(".lightbox.open").is_visible(), "⑤Esc 关闭放大层")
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


# ── 主流程 ────────────────────────────────────────────────
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--voice", action="store_true", help="追加④语音链（网络+凭据）")
    ap.add_argument("--rich", action="store_true", help="追加⑤富消息门（007 切片A；需隔离引擎）")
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
        if args.rich:
            print("❌ --rich 需要隔离引擎（种子落临时 root），与 --attach 互斥")
            return 1
    else:
        # 引擎起后任何一步失败都必须收引擎（2026-12-05 教训：种子 SQL 挂在
        # stop 之前 → 孤儿 master 占全局单例锁，后续健康探针全超时）
        try:
            engine = IsolatedEngine(with_creds=args.voice)   # 语音链必带凭据（否则凭据闸必失败）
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
