"""安装包体检：装上 → 启动 → 接口/页面/日志 → 收尾不留孤儿 → 单实例 → 卸载 → 一份 ✅/❌ 报告。

为什么要有它（2026-12-12 Windows 适配）：编译能过、单测能绿，都不代表装到一台
干净 Windows 上能起来——壳被硬杀后引擎树收不收得掉、开第二个会不会起两份、
壳日志落不落盘、出厂预置建没建，这些只有「真装真跑」才现形。脚本把它们逐项
体检，写成大白话报告；哪项红了直接看那一行。

用法：
  installer_smoke.py probe     --url http://127.0.0.1:8765 --out <目录> [--skip-logs]
                               只读体检一个已经在跑的实例（Mac/Windows 都行，不动任何进程）
  installer_smoke.py lifecycle --installer <setup.exe> --scenario plain|zh --base-dir <目录> --out <目录>
                               全流程，仅 Windows：静默安装 → 启动 → probe → 硬杀壳查孤儿
                               → 再启动查单实例 → 卸载 → 查卸载残留。云端 CI 两个场景各跑一遍：
                               plain=纯英文路径；zh=中文用户名（安装目录带空格+中文，数据根/
                               缓存/临时目录也带中文）——默认安装目录本来就带空格（"Digital
                               Life"），中文用户名下整条路径带中文，这两样要照实测。
                               也可以用 --install-dir <目录> 自己指定装到哪。

两种模式都产出 {out}/smoke-report.md、smoke-report.json 和截图；有任何 ❌ 退出码 1。

只用标准库；页面体检（读壳的能力声明、截图）用 websocket-client 走 WebView2 的
远程调试口——包里的 deps 自带，PYTHONPATH=<备料>/deps 即可。

命令行约定取自 tauri-bundler 2.x 的 NSIS 模板：/S 静默装（不会自动启动应用），
/D=<目录> 指定安装目录；卸载器 uninstall.exe /S _?=<目录> 是同步执行（不带 _?=
它会把自己拷到临时目录后立刻返回）。/D= 和 _?= 都必须是最后一个参数、不能带
引号（路径里的空格靠「参数之后整段都算路径」保住）。
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import platform
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

APP_EXE = "digital-life.exe"
UNINSTALLER = "uninstall.exe"
CREATE_NO_WINDOW = 0x08000000
IS_WINDOWS = sys.platform == "win32"

# 页面里与壳能力握手相关的几个量（interfaces/web/app-shell/index.html 顶层 const）
PAGE_STATE_JS = """JSON.stringify({
  shell: window.__DL_SHELL__ || null,
  bodyClass: document.body ? String(document.body.className) : null,
  nativeVoice: typeof NATIVE_VOICE === "undefined" ? null : NATIVE_VOICE,
  voiceAutostart: typeof VOICE_AUTOSTART === "undefined" ? null : VOICE_AUTOSTART,
  title: document.title, readyState: document.readyState, url: location.href,
  textLength: (document.body && document.body.innerText || "").length
})"""

# 日志里的「硬伤」：出现即 ❌（崩溃、缺模块、编码炸、壳自己报致命错、引擎中途退出过）
# 「1s 后重启」也算：这是干净首启，引擎退出一次就是崩过一次（自愈了也不该放行）。
HARD_MARKERS = (
    "traceback (most recent call last)",
    "panicked at",
    "modulenotfounderror",
    "no module named",
    "unicodeencodeerror",
    "unicodedecodeerror",
    "[shell] fatal",
    "[engine] spawn failed",
    "[engine] 1s 后重启",
    "[engine] warn: 引擎树未绑到壳",   # Windows：引擎树没绑进 Job Object → 硬杀壳会留孤儿
)
# 正常启动应当在壳日志里出现的两行（Windows 上验证 stderr 重定向确实生效、引擎确实拉起）
SHELL_OK_MARKERS = ("── shell start", "[engine] spawned pid=")

PASS, WARN, FAIL = "pass", "warn", "fail"
_PAGE_RETRY_S = 2.0            # 页面没出来时多久再看一眼（测试会把它缩到毫秒级）
_ICON = {PASS: "✅", WARN: "⚠️", FAIL: "❌"}

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # 回环地址不走代理


# ── 报告 ──────────────────────────────────────────────────────────────────


class Report:
    def __init__(self, title: str) -> None:
        self.title = title
        self.info: dict = {}
        self.items: list = []

    def add(self, name: str, status: str, detail: str = "") -> bool:
        self.items.append({"name": name, "status": status, "detail": detail})
        print(f"  {_ICON[status]} {name}" + (f" —— {detail}" if detail else ""), flush=True)
        return status != FAIL

    def wait(self, name: str, timeout: float, probe, interval: float = 2.0) -> bool:
        """反复问 probe() 直到它说好了或超时。probe → (好了没, 这次看到的情况)。

        probe() 自己抛异常 = 这项检查没验成（例：查进程的系统接口坏了）——按失败
        记在这一项名下。不能让它炸穿整条流程：那样报告里只剩「脚本出错了」，
        到底是哪一项、前面验过什么全丢了。"""
        deadline, seen, last = time.monotonic() + timeout, 0, ""
        while True:
            try:
                ok, last = probe()
            except Exception as exc:  # noqa: BLE001 — 检查手段本身出错的任何形态都算这项没过
                return self.add(name, FAIL, f"检查时出错（这项没验成，不能算过）：{exc.__class__.__name__}: {exc}")
            seen += 1
            if ok:
                return self.add(name, PASS, f"{last}（第 {seen} 次询问）")
            if time.monotonic() >= deadline:
                return self.add(name, FAIL, f"{timeout:.0f} 秒内没好——最后一次看到：{last}")
            time.sleep(interval)

    @property
    def failed(self) -> list:
        return [i for i in self.items if i["status"] == FAIL]

    @staticmethod
    def _cell(text: str) -> str:
        """进 markdown 表格的格子：日志行里常有竖线，不转义就把表拆了。"""
        return str(text).replace("|", "\\|")

    def render_markdown(self) -> str:
        counts = {s: sum(1 for i in self.items if i["status"] == s) for s in (PASS, WARN, FAIL)}
        head = "✅ 全部通过" if not counts[FAIL] else f"❌ {counts[FAIL]} 项未通过"
        lines = [f"# {self.title}", "",
                 f"**结论：{head}**（通过 {counts[PASS]} · 提醒 {counts[WARN]} · 失败 {counts[FAIL]}）", ""]
        if self.info:
            lines += ["## 基本信息", ""] + [f"- {k}：{self._cell(v)}" for k, v in self.info.items()] + [""]
        lines += ["## 逐项", "", "| 结果 | 检查项 | 说明 |", "| --- | --- | --- |"]
        lines += [f"| {_ICON[i['status']]} | {self._cell(i['name'])} | {self._cell(i['detail'])} |"
                  for i in self.items]
        if self.failed:
            lines += ["", "## 没通过的项", ""] + [f"- **{self._cell(i['name'])}**：{self._cell(i['detail'])}"
                                                  for i in self.failed]
        return "\n".join(lines) + "\n"

    def write(self, out: Path) -> None:
        out.mkdir(parents=True, exist_ok=True)
        (out / "smoke-report.md").write_text(self.render_markdown(), encoding="utf-8")
        (out / "smoke-report.json").write_text(
            json.dumps({"title": self.title, "info": self.info, "items": self.items}, ensure_ascii=False, indent=2),
            encoding="utf-8")


# ── HTTP ──────────────────────────────────────────────────────────────────


def http_get(url: str, timeout: float = 6.0):
    """→ (状态码, 正文)；连不上/超时 → (None, 原因)。"""
    try:
        with _OPENER.open(url, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, ""
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return None, f"{exc.__class__.__name__}: {exc}"


def get_json(url: str):
    """→ (好了没, 数据或原因)。"""
    code, text = http_get(url)
    if code != 200:
        return None, f"接口 {url} 没通（状态 {code}，{text}）"
    try:
        return json.loads(text), "ok"
    except ValueError:
        return None, f"接口 {url} 返回的不是 JSON"


# ── 页面体检（WebView2 远程调试口）──────────────────────────────────────────


def _cdp_call(ws, msg_id: int, method: str, params: dict) -> dict:
    ws.send(json.dumps({"id": msg_id, "method": method, "params": params}))
    while True:
        msg = json.loads(ws.recv())
        if msg.get("id") == msg_id:
            return msg


def page_snapshot(cdp_base: str, url_prefix: str, shot_path: Path | None = None):
    """→ (好了没, 页面状态 dict 或 原因)。读不到不算异常，交回给调用方判红。"""
    try:
        code, text = http_get(f"{cdp_base}/json/list", timeout=5)
        if code != 200:
            detail = f"远程调试口没开（{cdp_base}/json/list 状态 {code}，{text}）"
            wv = _webview_state_text()
            if wv:
                detail += f"；{wv}"     # 内核起没起、参数有没有带到位，一并说清
            return False, detail
        targets = json.loads(text)
        pages = [t for t in targets if t.get("type") == "page" and str(t.get("url", "")).startswith(url_prefix)]
        if not pages:
            return False, f"调试口里没有 {url_prefix} 开头的页面（现有：{[t.get('url') for t in targets]}）"
        import websocket  # websocket-client：连接时不带 Origin，否则会被调试口拒掉

        ws = websocket.create_connection(pages[0]["webSocketDebuggerUrl"], timeout=20, suppress_origin=True)
        try:
            state = json.loads(_cdp_call(ws, 1, "Runtime.evaluate",
                                         {"expression": PAGE_STATE_JS, "returnByValue": True})["result"]["result"]["value"])
            if shot_path is not None:
                shot = _cdp_call(ws, 2, "Page.captureScreenshot", {"format": "png"})
                shot_path.parent.mkdir(parents=True, exist_ok=True)
                shot_path.write_bytes(base64.b64decode(shot["result"]["data"]))
        finally:
            ws.close()
        return True, state
    except Exception as exc:  # noqa: BLE001 — 调试口的任何问题都是「页面这项没验成」
        return False, f"读页面失败：{exc.__class__.__name__}: {exc}"


# ── 日志体检 ──────────────────────────────────────────────────────────────


def scan_log(lines: list):
    """→ (硬伤, 提醒行)。硬伤带上下文：Traceback 往后找到真正的异常行，一段只算一处。"""
    hard, soft = [], []
    i = 0
    while i < len(lines):
        line, low = lines[i], lines[i].lower()
        if any(m in low for m in HARD_MARKERS):
            shown = [line.strip()]
            if "traceback" in low:
                i += 1
                while i < len(lines) and lines[i][:1] in (" ", "\t"):
                    shown.append(lines[i].strip())
                    i += 1
                if i < len(lines):
                    shown.append(lines[i].strip())     # 异常行本身（ModuleNotFoundError: …）
            hard.append(" ↵ ".join(s for s in shown if s)[-400:])
        else:
            up = line.strip().upper()
            # 三种日志格式：标准 logging 的「 - ERROR - 」、行首 ERROR / [ERROR]、
            # 实例进程的「[logger] ERROR …」（stdout.log）
            if (" - ERROR - " in line or up.startswith(("ERROR", "[ERROR]"))
                    or "] ERROR " in line or "] CRITICAL " in line or "[CRITICAL]" in line):
                soft.append(line.strip()[:400])
        i += 1
    return hard, soft


_LOG_TAIL_LINES = 4000          # 每个日志只看最后这么多行（见 _log_lines）
_LOG_TAIL_BYTES = 4 * 1024 * 1024


def _log_lines(path: Path) -> list[str]:
    """日志的最后 _LOG_TAIL_LINES 行。体检看的是这次启动前后的状态；
    shell-engine.log / stdout.log 只追加不轮转，用过一阵的装机上能有几十 MB。"""
    with path.open("rb") as f:
        f.seek(max(0, path.stat().st_size - _LOG_TAIL_BYTES))
        data = f.read()
    return data.decode("utf-8", errors="replace").splitlines()[-_LOG_TAIL_LINES:]


def check_logs(report: Report, root: Path, expect_os: str, tag: str = "", strict: bool = True) -> None:
    """strict=True（云端全流程：全新装机）：实例输出里的调用栈判红。
    strict=False（本机只读：用过一阵的装机）：实例输出混着 Agent 跑代码的打印，
    有调用栈不一定是程序自己崩了——只提醒。"""
    logs = root / "var" / "logs"
    if not logs.is_dir():
        report.add("数据根下的日志目录在", FAIL, f"{logs} 不存在")
        return
    shell_text = ""
    for name in ("shell-stderr.log", "shell-engine.log", "digital-life.log", "stdout.log"):
        path = logs / name
        if not path.is_file():
            if name == "stdout.log":
                # 实例进程的输出全汇在这（instance_supervisor 落盘）：实例里的崩溃、
                # 缺模块、编码错只有这里看得到。不在 = 还没有实例起过，或没落盘
                report.add(f"{name} 落盘{tag}", WARN, "实例输出日志还没有——没有实例起过，或 supervisor 没把输出落盘")
            elif name != "digital-life.log":              # 引擎自己的日志按需才有；壳日志必须有
                report.add(f"{name} 落盘", FAIL, "壳日志没落盘")
            continue
        lines = _log_lines(path)
        if name == "shell-stderr.log":
            shell_text = "\n".join(lines)
        hard, soft = scan_log(lines)
        if hard and name == "stdout.log" and not strict:
            verdict = WARN
        else:
            verdict = FAIL if hard else PASS
        report.add(f"{name} 没有硬伤{tag}", verdict,
                   f"{len(hard)} 处；第一处：{hard[0]}" if hard else f"{len(lines)} 行，没有崩溃/缺模块/编码错")
        if soft:
            # ERROR 的全文就是归因材料（报错串常在 200 字开外），多放几行进报告；
            # 产物里的 logs/ 目录另有原始日志兜底
            shown = "；".join(soft[:3])
            report.add(f"{name} 的 ERROR 行{tag}", WARN,
                       f"{len(soft)} 行；前 {min(len(soft), 3)} 行：{shown}")

    if expect_os == "windows":
        for marker in SHELL_OK_MARKERS:
            report.add(f"壳日志有「{marker}」{tag}", PASS if marker in shell_text else FAIL,
                       "有" if marker in shell_text else "没有——stderr 重定向或引擎拉起这两步有问题")


# ── 只读体检：一个已在跑的实例 ─────────────────────────────────────────────


def page_problems(state: dict, expect_os: str) -> list:
    """页面状态哪里不对（空表 = 没问题）。"""
    shell = state.get("shell") or {}
    bad = []
    if not shell:
        bad.append("页面没拿到壳的能力声明（旧壳或浏览器直开）")
    elif shell.get("os") != expect_os:
        bad.append(f"壳声明 os={shell.get('os')!r}，应为 {expect_os!r}")
    if f"tauri-{expect_os}" not in (state.get("bodyClass") or ""):
        bad.append(f"页面没按 {expect_os} 走窗口样式（body class={state.get('bodyClass')!r}）")
    if expect_os == "windows" and (state.get("nativeVoice") is not False or state.get("voiceAutostart") is not False):
        bad.append(f"Windows 上语音应走网页链路且不自启收音（nativeVoice={state.get('nativeVoice')} "
                   f"autostart={state.get('voiceAutostart')}）")
    if (state.get("textLength") or 0) < 50:
        bad.append(f"页面几乎是空的（可见文字 {state.get('textLength')} 字）——可能白屏")
    return bad


def _page_still_loading(state: dict, expect_os: str) -> bool:
    """读到了页面但页面自己的脚本还没跑完（白屏、平台样式类没挂上）——这种等一等会好。"""
    if (state.get("textLength") or 0) < 50:
        return True
    return bool(state.get("shell")) and f"tauri-{expect_os}" not in (state.get("bodyClass") or "")


def _read_page(cdp_base: str, base_url: str, expect_os: str, strict: bool, page_timeout: float):
    """读页面状态，带重试。→ (读到没, 状态或原因)。

    为什么要重试：壳要等引擎 /health 通了才开窗口，WebView2 第一次冷启动还要再花
    几秒（建用户目录、起浏览器进程）——引擎一通就去读，读到的是「页面还没出来」，
    好包会被判红。所以给它一段稳定时间：
      - 没读到页面、或页面还在加载 → 每 2 秒再试，直到 page_timeout；
      - 读到了但声明不对（旧壳）这种等不来的问题 → 不白等，立刻定性；
      - 本机只读口径下调试口根本没开 → 也不等（用户没开就是没开）。
    """
    deadline, got, state, why = time.monotonic() + page_timeout, False, None, ""
    while True:
        got, payload = page_snapshot(cdp_base, base_url)
        if got:
            state, why = payload, "；".join(page_problems(payload, expect_os))
            if not why or not _page_still_loading(payload, expect_os):
                break
        else:
            why = str(payload)
            if not strict and why.startswith("远程调试口没开"):
                break
        if time.monotonic() >= deadline:
            break
        time.sleep(_PAGE_RETRY_S)
    return got, (state if got else why)


def probe(report: Report, base_url: str, root: Path | None, cdp_port: int, expect_os: str,
          boot_timeout: float, strict: bool, skip_logs: bool, out: Path | None = None,
          page_timeout: float = 60.0) -> bool:
    """接口 + 页面（+ 日志）。strict=True（云端全流程）：拿不到壳的能力声明直接判红；
    strict=False（本机只读）：旧壳/浏览器直开拿不到声明只提醒。"""
    def health():
        data, why = get_json(f"{base_url}/health")
        return data is not None and data.get("status") == "ok", (f"status={data.get('status')}" if data else why)

    def instances():
        data, why = get_json(f"{base_url}/api/employee/instances")
        items = (data.get("instances") or []) if data else []
        names = "、".join(str(i.get("display_name")) for i in items)
        return len(items) >= 2, names or why

    if not report.wait("引擎健康（/health）", boot_timeout, health):
        if root is not None and not skip_logs:
            check_logs(report, root, expect_os, strict=strict)   # 没起来更要看日志
        return False
    report.wait("出厂预置已建（小满 + 小力）", min(boot_timeout, 180.0), instances)

    code, html = http_get(f"{base_url}/app")
    ok = code == 200 and "<html" in html.lower() and len(html) > 50_000
    report.add("主页面能取（/app）", PASS if ok else FAIL,
               f"状态 {code}，{len(html):,} 字符" if ok else f"状态 {code}，{len(html):,} 字符，开头：{html[:120]!r}")

    data, why = get_json(f"{base_url}/api/app/metrics")
    rss = data.get("rss_mb") if data else None
    report.add("指标接口（/api/app/metrics）", PASS if isinstance(rss, (int, float)) else FAIL,
               f"引擎常驻内存 {rss} MB" if isinstance(rss, (int, float)) else why)

    cdp_base = f"http://127.0.0.1:{cdp_port}"
    got, state = _read_page(cdp_base, base_url, expect_os, strict, page_timeout)
    shot = (out / "smoke-app.png") if out else None
    if got and shot is not None:
        page_snapshot(cdp_base, base_url, shot)       # 页面稳定了再拍
    if not got:
        report.add("页面体检（壳的能力声明 + 截图）", FAIL if strict else WARN, f"{state}；未截图")
    else:
        shell = state.get("shell") or {}
        bad = page_problems(state, expect_os)
        detail = "；".join(bad) or (f"os={shell.get('os')}，语音 native={state.get('nativeVoice')}，"
                                   f"可见文字 {state.get('textLength')} 字，截图 smoke-app.png")
        # 只差「页面没拿到壳的能力声明」这一条：本机只读口径（旧壳/浏览器直开）提醒不判红，
        # 云端全流程口径照旧判红
        only_missing_decl = (not strict) and len(bad) == 1 and not shell
        report.add("页面体检（壳的能力声明 + 截图）", WARN if only_missing_decl else (FAIL if bad else PASS), detail)

    if root is not None and not skip_logs:
        check_logs(report, root, expect_os, strict=strict)
    return not report.failed


def _collect_logs(root: Path, out: Path) -> None:
    """把引擎/壳日志的尾部收进体检产物：报告里的行有截断，真要归因时
    （尤其 stdout.log 里 ERROR 的完整报错串）没有原始日志就只能猜。
    收不进不改变体检结论——这是归因材料，不是结论依据。"""
    logs_dir = out / "logs"
    try:
        logs_dir.mkdir(parents=True, exist_ok=True)
        for name in ("shell-stderr.log", "shell-engine.log", "digital-life.log", "stdout.log"):
            path = root / "var" / "logs" / name
            if not path.is_file():
                continue
            text = path.read_bytes()[-_LOG_TAIL_BYTES:].decode("utf-8", "replace")
            (logs_dir / name).write_text(text, encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        print(f"  ⚠️ 日志没收进产物（{exc.__class__.__name__}: {exc}）", flush=True)


# ── 全流程（仅 Windows）：装 → 跑 → 杀 → 再跑 → 卸 ─────────────────────────


# PowerShell 公共前缀。查询失败必须报错：调用方要的是「查询结果」，系统接口
# 吐了错却返回空，读起来就是「没有残留进程」——假的绿比红的更坏事。
# 输出编码按 UTF-8：默认走控制台代码页，中文路径/命令行会解错。
_PS_PREFIX = (
    "$ErrorActionPreference='Stop'; "
    "try { [Console]::OutputEncoding=[System.Text.Encoding]::UTF8 } catch {}; "
)


def _powershell(script: str) -> str:
    """→ PowerShell 的 stdout（UTF-8）。失败、没输出、超时都抛错——没有「查不到算没有」。"""
    r = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", _PS_PREFIX + script],
                       capture_output=True, timeout=180, creationflags=CREATE_NO_WINDOW, check=False)
    out = r.stdout.decode("utf-8", "replace").lstrip("\ufeff")     # PS 5.1 重定向场景会带 BOM
    if r.returncode != 0 or not out.strip():
        err = r.stderr.decode("utf-8", "replace").strip()[-300:]
        raise RuntimeError(f"PowerShell 没给出结果（退出码 {r.returncode}）：{err or '没有任何输出'}")
    return out


def processes_under(needle: str) -> list:
    """命令行里带 needle 的进程（一个都没有 → 空表）。查询本身失败会抛错。

    候选范围：壳、引擎（python.exe）、壳的浏览器内核（msedgewebview2.exe——它的
    命令行里带宿主程序名 --webview-exe-name=digital-life.exe，但不含安装目录）。
    所以按「安装目录」筛 = 壳 + 引擎；按「主程序文件名」筛 = 再加上浏览器内核。"""
    out = _powershell(
        "$p=@(Get-CimInstance Win32_Process "
        "-Filter \"Name='python.exe' OR Name='digital-life.exe' OR Name='msedgewebview2.exe'\" "
        "| Select-Object ProcessId,ParentProcessId,Name,CommandLine); "
        "ConvertTo-Json -InputObject $p -Compress")
    try:
        data = json.loads(out)
    except ValueError as exc:
        raise RuntimeError(f"进程清单不是 JSON（开头：{out[:120]!r}）") from exc
    if not isinstance(data, list):
        raise RuntimeError(f"进程清单不是列表（开头：{out[:120]!r}）")
    low = needle.lower()
    return [p for p in data if low in str(p.get("CommandLine") or "").lower()]


def _names(procs: list) -> str:
    return "、".join(f"{p['Name']}({p['ProcessId']})" for p in procs)


def _webview_state_text() -> str:
    """浏览器内核（msedgewebview2）简报：起没起、命令行里带没带调试口。
    调试口连不上时这一句话就能分清「内核没起来」「起来了但参数没传到」两种病。
    仅 Windows 有意义（PowerShell 查询），其余平台返回空串。"""
    if not IS_WINDOWS:
        return ""
    try:
        procs = processes_under("msedgewebview2")
    except Exception as exc:  # noqa: BLE001 — 简报拿不到就明说，别让页面体检的红少一块信息
        return f"内核进程查不了（{exc.__class__.__name__}: {exc}）"
    if not procs:
        return "内核进程 0 个（WebView2 没起来）"
    with_port = sum(1 for p in procs
                    if "remote-debugging-port" in str(p.get("CommandLine") or ""))
    return f"内核进程 {len(procs)} 个，命令行带调试口的 {with_port} 个"


def _kill(pids, tree: bool = False) -> None:
    for pid in pids:
        args = ["taskkill", "/PID", str(pid), "/F"] + (["/T"] if tree else [])
        try:
            subprocess.run(args, capture_output=True, timeout=60, creationflags=CREATE_NO_WINDOW, check=False)
        except (subprocess.TimeoutExpired, OSError) as exc:
            print(f"  ⚠️ taskkill pid={pid} 没成（{exc.__class__.__name__}）", flush=True)


def _dir_size(path: Path):
    total = count = 0
    for dirpath, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += (Path(dirpath) / name).stat().st_size
                count += 1
            except OSError:
                pass
    return total, count


def _leftover_files(path: Path) -> list:
    """目录下还剩哪些文件（相对路径，最多列 5 个）+ 总数。"""
    found = []
    for dirpath, _dirs, files in os.walk(path):
        for name in files:
            found.append(str((Path(dirpath) / name).relative_to(path)))
    return sorted(found)


def _leftover_install(report: Report, install_dir: Path, installed_count: int) -> None:
    """卸载后安装目录该空。只允许剩卸载器自己：静默卸载带 _?= 参数时它是从安装目录
    里运行的，Windows 不让运行中的程序删自己（用户手动卸载不走这条路，能删干净）。
    其余任何文件都是「装进去之后被程序写出来的」或「卸载器漏删」——正常不该有。"""
    if not install_dir.exists():
        return report.add("卸载后安装目录已清空", PASS, "目录已移除")
    left = [p for p in _leftover_files(install_dir) if p.lower() != UNINSTALLER]
    if not left:
        return report.add("卸载后安装目录已清空", PASS, "只剩卸载器自己（静默卸载的正常现象）")
    size, _count = _dir_size(install_dir)     # 只剩零星缓存还是整包没卸，看体量最快
    report.add("卸载后安装目录已清空", FAIL,
               f"还剩 {len(left):,} 个文件、{size / 1048576:.1f} MB（装完时 {installed_count:,} 个），"
               f"例如：{'、'.join(left[:5])}")


def _launch(install_dir: Path, port: int, cdp_port: int) -> subprocess.Popen:
    env = os.environ.copy()
    env["API_SERVER_PORT"] = str(port)
    env["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = f"--remote-debugging-port={cdp_port}"
    return subprocess.Popen([str(install_dir / APP_EXE)], env=env, cwd=str(install_dir))


def _run_installer(installer: Path, install_dir: Path) -> None:
    """静默安装到 install_dir。命令行手工拼、不走列表形式：NSIS 规定 /D= 必须是最后
    一个参数且不能带引号（路径里的空格靠「/D= 之后整段都算路径」保住）——列表形式
    会给带空格的参数自动加引号，NSIS 反而不认。默认安装目录本来就带空格
    （"Digital Life"），这条路必须能走。"""
    subprocess.run(f'"{installer}" /S /D={install_dir}', timeout=1200, check=False,
                   creationflags=CREATE_NO_WINDOW)


def _run_uninstaller(install_dir: Path) -> None:
    """静默卸载，同步等它做完。_?= 同样必须是最后一个参数、不能带引号（道理同安装）。"""
    subprocess.run(f'"{install_dir / UNINSTALLER}" /S _?={install_dir}', timeout=900, check=False,
                   creationflags=CREATE_NO_WINDOW)


# 两种安装场景（lifecycle --scenario），对应两类真实用户。装到哪、数据放哪，只在这张表里定义：
#   plain —— 纯英文、不带空格的短路径：最省事的环境，也是先前一直在测的那种
#   zh    —— 中文用户名的电脑：默认安装目录本来就带空格（"Digital Life"），中文
#            用户名下整条路径都带中文。数据根/缓存/临时目录跟着用户目录走，
#            所以这几样也一并放到带中文的路径下——照这类用户机器的真实样子测
SCENARIOS = {
    "plain": {"dir": "plain", "env": {}},
    "zh": {
        "dir": "张三 的电脑/AppData/Local/Digital Life",
        "env": {
            "APPDATA": "张三 的电脑/AppData/Roaming",              # 壳/引擎的数据根在这下面
            "LOCALAPPDATA": "张三 的电脑/AppData/Local",            # 字节码缓存（PYTHONPYCACHEPREFIX）在这下面
            "TEMP": "张三 的电脑/AppData/Local/Temp",               # 子进程的临时文件
            "TMP": "张三 的电脑/AppData/Local/Temp",
        },
    },
}


def scenario(name: str, base: Path) -> tuple[Path, dict[str, str]]:
    """→ (安装目录, 要覆盖的环境变量)，并把环境变量指向的目录建好。

    只覆盖「程序自己会去读的那几个用户目录变量」。Windows 的系统接口（已知文件夹）
    不认这些变量——安装器建的快捷方式/注册表项仍落在当前用户自己的目录里，不受影响；
    而壳和引擎读的正是这几个变量（数据根、缓存、临时目录），所以它们会照「中文
    用户名」那条路走。

    这个场景**覆盖不到**的一样：浏览器内核（WebView2）的数据目录。它由壳的框架经
    系统接口（已知文件夹）定位，不看 LOCALAPPDATA——真中文用户名的电脑上它在
    中文路径下，这里仍在当前用户自己的目录里。这一条只能真机看。"""
    spec = SCENARIOS[name]
    base = base.resolve()
    env = {}
    for key, rel in spec["env"].items():
        path = base / rel
        path.mkdir(parents=True, exist_ok=True)
        env[key] = str(path)
    return (base / spec["dir"]).resolve(), env


def lifecycle(a, report: Report) -> bool:
    install_dir, installer = Path(a.install_dir).resolve(), Path(a.installer).resolve()
    base_url = f"http://127.0.0.1:{a.port}"
    root = Path(os.environ.get("APPDATA", "")) / "DigitalLife" / "root"
    needle = str(install_dir)
    procs: list = []
    report.info.update({"安装包": f"{installer.name}（{installer.stat().st_size / 1048576:.0f} MB）",
                        "安装路径": str(install_dir), "数据根": str(root),
                        "运行时间": time.strftime("%Y-%m-%d %H:%M:%S")})

    def gone():
        left = processes_under(needle)
        return not left, ("还在：" + _names(left) if left else "一个进程都不剩")

    def uninstalled():                   # 说明文字跟着结论走：成了写「已移除」，别恒写一句「还在」
        gone_exe = not (install_dir / APP_EXE).exists()
        return gone_exe, "主程序已移除" if gone_exe else "主程序还在"

    def webviews_gone():
        # 浏览器内核不归引擎的 Job 管：壳没了它要自己退。退不干净的话用户关掉应用后
        # 任务管理器里还挂着十几个 msedgewebview2——顺带会占着调试口，搅黄下一轮体检
        left = [p for p in processes_under(APP_EXE) if p["Name"].lower() != APP_EXE]
        return not left, ("还在：" + _names(left) if left else "浏览器内核进程也都退了")

    # 查不到进程清单 = 后面「不留孤儿」各项都没法验，而且万一炸在半路也没法收尾——
    # 一开始就把话说明白，别带着一个瞎掉的眼睛往下跑
    try:
        leftovers = processes_under(needle) + processes_under(APP_EXE)
    except Exception as exc:  # noqa: BLE001
        return report.add("能查到进程清单（PowerShell）", FAIL, f"查不到就没法保证收尾，体检中止：{exc}")
    # 上一轮/上一次运行留下的（引擎、壳、浏览器内核）：连树一起收干净再开始
    _kill([p["ProcessId"] for p in leftovers], tree=True)
    try:
        _run_installer(installer, install_dir)
        if not report.wait("静默安装完成（主程序就位）", 120.0,
                           lambda: ((install_dir / APP_EXE).is_file(), str(install_dir / APP_EXE))):
            return False
        size, count = _dir_size(install_dir)
        report.info["安装目录"] = f"{count:,} 个文件，{size / 1048576:.0f} MB"

        procs.append(_launch(install_dir, a.port, a.cdp_port))
        probe(report, base_url, root, a.cdp_port, "windows", a.boot_timeout, strict=True, skip_logs=False,
              out=Path(a.out))
        booted = any(i["name"].startswith("引擎健康") and i["status"] == PASS for i in report.items)

        # 硬杀壳（不走退出钩子）：引擎树必须跟着走——这是 Job Object 的账
        _kill([procs[0].pid])
        report.wait("硬杀壳后引擎树跟着收掉（不留孤儿）", 40.0, gone)

        if booted:
            first = _launch(install_dir, a.port, a.cdp_port)
            procs.append(first)

            def health():
                data, why = get_json(f"{base_url}/health")
                return data is not None and data.get("status") == "ok", why
            if report.wait("再次启动：引擎恢复", a.boot_timeout, health):
                second = _launch(install_dir, a.port, a.cdp_port)
                procs.append(second)
                try:
                    code = second.wait(timeout=60)
                    first_ok = first.poll() is None and get_json(f"{base_url}/health")[0] is not None
                    report.add("单实例：开第二份自己退出、第一份不受影响", PASS if first_ok else FAIL,
                               f"第二份退出码 {code}；第一份{'健在' if first_ok else '受影响了'}")
                except subprocess.TimeoutExpired:
                    report.add("单实例：开第二份自己退出、第一份不受影响", FAIL, "第二份 60 秒都没退——单实例没拦住")
        else:
            report.add("再次启动：引擎恢复", FAIL, "上一步引擎就没起来，跳过单实例检查")

        _kill([p.pid for p in procs if p.poll() is None])
        report.wait("收尾：引擎树全部退出", 40.0, gone)
        report.wait("收尾：浏览器内核进程（WebView2）也退出", 40.0, webviews_gone)
        # 末轮再扫一遍日志：首轮体检只扫到当时为止，之后「硬杀 → 再启动」那一段新出的崩不抓就漏了
        check_logs(report, root, "windows", tag="· 含再次启动")
        _collect_logs(root, Path(a.out))
        _run_uninstaller(install_dir)
        report.wait("静默卸载完成（主程序移除）", 180.0, uninstalled)
        _leftover_install(report, install_dir, count)
        try:
            left = processes_under(needle) + processes_under(APP_EXE)
        except Exception as exc:  # noqa: BLE001
            return report.add("卸载后没有残留进程", FAIL, f"没验成：{exc}")
        report.add("卸载后没有残留进程", PASS if not left else FAIL, "无" if not left else _names(left))
    finally:
        # 无论中途哪步炸了，都别把进程留给 runner。这里的失败只打一行、不往外抛：
        # finally 里往外抛会盖掉上面真正的结论（Python 就是这么吞返回值的）
        try:
            _kill([p["ProcessId"] for p in processes_under(needle) + processes_under(APP_EXE)], tree=True)
        except Exception as exc:  # noqa: BLE001
            print(f"  ⚠️ 收尾清理没做成（{exc}）——这台机器上可能留有进程", flush=True)
    return not report.failed


# ── 入口 ──────────────────────────────────────────────────────────────────


def main(argv: list | None = None) -> int:
    ap = argparse.ArgumentParser(description="Digital Life 安装包体检")
    sub = ap.add_subparsers(dest="mode", required=True)

    p = sub.add_parser("probe", help="只读体检一个已在跑的实例")
    p.add_argument("--url", required=True)
    p.add_argument("--out", required=True, type=Path)
    p.add_argument("--root", type=Path, help="数据根（给了才查日志）")
    p.add_argument("--cdp-port", type=int, default=9222, help="WebView2 远程调试口（没开就不查页面）")
    p.add_argument("--expect-os", default="windows" if IS_WINDOWS else "macos", choices=("windows", "macos"))
    p.add_argument("--boot-timeout", type=float, default=240.0)
    p.add_argument("--skip-logs", action="store_true")

    p = sub.add_parser("lifecycle", help="全流程：装 → 跑 → 杀 → 再跑 → 卸（仅 Windows）")
    p.add_argument("--installer", required=True, type=Path)
    p.add_argument("--install-dir", type=Path, help="装到哪（可以带空格/中文）；不给则要 --scenario")
    p.add_argument("--scenario", choices=tuple(SCENARIOS),
                   help="按预设场景装（见脚本里的 SCENARIOS：plain 纯英文路径 / zh 中文用户名）")
    p.add_argument("--base-dir", type=Path, help="--scenario 的目录都建在这下面")
    p.add_argument("--out", required=True, type=Path)
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--cdp-port", type=int, default=9222)
    p.add_argument("--boot-timeout", type=float, default=300.0)

    a = ap.parse_args(argv)
    if a.mode == "lifecycle":
        if a.scenario:
            a.install_dir, env = scenario(a.scenario, a.base_dir or Path("."))
        else:
            if not a.install_dir:
                ap.error("lifecycle 要么给 --scenario（配 --base-dir），要么给 --install-dir")
            env = {}
        # 场景的环境覆盖写进本进程：之后拉起的安装器/壳/引擎/PowerShell 全都继承
        os.environ.update(env)
    # Windows 控制台默认按代码页（GBK/cp1252）编码输出，报告里的中文和 ✅❌ 编不出来
    # 就是乱码或直接 UnicodeEncodeError——自己这头的输出先按 UTF-8 走
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    os_name = "Windows" if IS_WINDOWS else "macOS"
    where = f" · 路径场景 {a.scenario}" if getattr(a, "scenario", None) else ""
    report = Report(f"Digital Life 安装包体检 · {a.mode}{where} · {os_name} {platform.release()}")
    if a.mode == "lifecycle" and not IS_WINDOWS:
        print("lifecycle 只能在 Windows 上跑（装包/杀进程/卸载都是 Windows 专属）；Mac 用 probe", file=sys.stderr)
        return 2
    if a.mode == "probe":
        url = a.url.rstrip("/")
        report.info.update({"实例": url, "说明": "只读体检：没有装/杀/卸任何东西"})
    try:
        if a.mode == "probe":
            probe(report, url, a.root, a.cdp_port, a.expect_os, a.boot_timeout, strict=False,
                  skip_logs=a.skip_logs, out=a.out)
        else:
            lifecycle(a, report)
    except Exception as exc:  # noqa: BLE001 — 体检脚本自己炸了也要把报告留下
        report.add("体检脚本自己出错了", FAIL, f"{exc.__class__.__name__}: {exc}")
    report.write(Path(a.out))
    print()
    print(report.render_markdown())
    return 1 if report.failed else 0


if __name__ == "__main__":
    sys.exit(main())
