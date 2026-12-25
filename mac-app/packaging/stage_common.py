"""出包公共步骤——Mac / Windows 两条产线共用这一份（2026-12-12）。

两条产线的入口脚本（package-local.sh / package-windows.sh）只留各自特有的步骤
（解释器怎么来、依赖怎么装、签名/重封）；凡「包里带什么、不带什么、出机前怎么
清洗和安检」一律调这里——改一处，两端同时生效，不会 Mac 修了 Windows 忘。

子命令（都能单独跑，方便排查）：
  deps-filter   --reqs 编译产物 --out 过滤结果       单机版瘦身排除表
  deps-site     --res 备料目录                       把 deps 登记成 site 目录的启动钩子放进 deps（紧跟依赖安装）
  engine        --repo 仓库根 --res 备料目录 [--with-scripts] [--models-dir 权重目录]
                                                     引擎代码（含出厂配置）拷进 {res}/engine；
                                                     models/ 只带白名单里的权重文件
  templates     --repo 仓库根 --res 备料目录          apps-template 置空 + config-template（语音配置骨架清凭据）
  version       --res 备料目录 [--version X.Y.Z]     VERSION 戳（缺省读 mac-app/tauri.conf.json）
  scrub         --path 路径 [--path ...]             出机清洗：构建机身份同长度置换
  residue       --path 路径 [--path ...]             清洗残留扫描（命中即非零；出机前最后一道闸）
  verify        --res 备料目录                       备料自检：用「包里那个解释器」把引擎编译一遍、依赖真 import 一遍
  check         --repo 仓库根 --res 备料目录 [--python 自带解释器]
                                                     出机安检：隐私/清洗残留/必备文件，有问题非零退出

备料目录里的顺序：deps（装完接 deps-site）→ engine → templates → version → scrub →
verify → check（verify 会真 import 引擎，可能落缓存；check 放最后，顺便把这类落盘
产物拦下来）。整包出机前再对成品（.app / 安装目录 / 主程序二进制）跑一次 scrub + residue。

依赖目录 deps/ 是靠 PYTHONPATH 指给解释器的，不是解释器自己的 site-packages——
里面的 .pth 不会被自动处理。deps-site 放进去的那个启动钩子补的就是这一下
（为什么必须有、靠什么生效：见 deps_sitecustomize.py 开头）。verify 走同一条路验。

verify 必须用包里那个解释器跑（依赖是按它装的）；其余子命令只用标准库，系统
python3 即可（兼容 3.9）。例外是 templates / check 里清点和核对语音骨架要
PyYAML——给解释器配 PYTHONPATH={res}/deps 即可（两条产线都是装完依赖再跑到它）。
"""
from __future__ import annotations

import argparse
import importlib
import importlib.machinery
import importlib.util
import json
import os
import re
import runpy
import shutil
import subprocess
import sys
from pathlib import Path

NUL = bytes((0,))

# ── 清单：包里带什么、不带什么 ────────────────────────────────────────────

# 引擎代码顶层目录（整目录进 {res}/engine）
ENGINE_TOPS = ("gateway", "domain", "application", "infrastructure", "interfaces", "config")
# 本地有才带的顶层目录（models/ 是 gitignore 根锚的二进制权重：VAD/ASR/NS/声纹）
OPTIONAL_TOPS = ("models",)

# 任何层级都不进包的目录名：开发/构建产物、本机私货、文档与规格
EXCLUDE_DIR_NAMES = frozenset({
    ".venv", ".git", "var", "node_modules", "__pycache__",
    "business", "specs", "docs", "tests", "mac-app", "checklists",
    ".zcode", ".specify", ".agents", "apps",
})
OS_JUNK_NAMES = frozenset({".DS_Store", "Thumbs.db"})
# 凭据面文件名（.env 及其 .env.local 之类的变体；.envrc 是 direnv 的导出脚本，
# .netrc/.pypirc/.npmrc/.git-credentials 里是各家的令牌）
SECRET_FILENAMES = frozenset({
    ".env", "secrets.env", ".envrc", ".netrc", ".pypirc", ".npmrc", ".git-credentials",
})
# 私钥/证书库：引擎代码目录里没有任何理由带它们
SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx")
BACKUP_SUFFIXES = (".pyc", ".orig", ".rej")
# config/ 顶层的「本机状态与凭据面」——出厂包一律不带，新装机由引擎按需生成。
# 2026-12-12 审计实锤：此前两条产线都把构建机的 module_data/（含模块令牌与
# 连接日志）、modules.json、module_event_types.yaml 打进了包——新装机首启把它们
# 原样拷进用户数据根，一开机就拿着别人的模块登记去找根本不在包里的模块。
CONFIG_LOCAL_STATE = frozenset({
    "voice_sense.yaml",          # 活配置（含凭据）——出厂用 config-template 里清过凭据的骨架
    "voiceprint",                # 声纹
    "perception.yaml",           # 本机感知配置（设备名等）
    "module_data",               # 外部模块的数据目录（connection.json 令牌 + connector.log）
    "modules.json",              # 已装模块登记（本机状态）
    "module_event_types.yaml",   # 模块注册的事件类型（随 modules.json 生成）
})

# 出厂必备文件（缺一个就是产线断了，不是"少个文件"）：页面/引擎入口/默认配置/升级锚
FACTORY_MUST_HAVE = (
    "VERSION",
    "engine/gateway/main.py",
    "engine/config/default.yaml",
    "engine/config/event_types.yaml",
    "engine/config/event_types_hidden.yaml",
    "engine/interfaces/web/app-shell/index.html",
    "engine/interfaces/web/app-shell/settings.html",
    "config-template/voice_sense.yaml",
)
# 进「忽略文件=本机私货」闸的顶层目录（引擎代码 + macOS 工具集）
GATED_TOPS = ENGINE_TOPS + OPTIONAL_TOPS + ("scripts",)
# 入库但被 gitignore 的路径里，刻意要进包的
ALLOWED_IGNORED_PREFIXES = (
    "models/",                        # 二进制权重，不入库但出厂要带（内容另有权重白名单把关，见下）
    "interfaces/web/voice-panel/",    # 语音调试页（引擎 /voice/panel 路由在服务它）
)
# models/ 进包白名单：引擎真会读的权重文件（按文件名/扩展名）。models/ 整目录不入库，
# 没有 git 闸替它把关——拷贝时按这张表筛，其余一律不带。2026-12-12 审计实锤：本机
# models/ 里躺着一个下载失败的压缩包（4KB 的 "Not Found"），模型自带的示例音频也
# 在里面，之前的产线整目录原样拷、把它们一并打了进包。
# 要带新的权重类型：先确认引擎读它的代码，再加进这两张表（check 会拦白名单之外的）。
MODEL_WEIGHT_SUFFIXES = (".onnx",)
MODEL_WEIGHT_FILENAMES = ("tokens.txt", "bpe.model")     # zipformer 的词表两形态（local_speech.py）

# 出机清洗：构建机身份置换。本机源码编译的 python 全树会嵌入家目录
# （runtime 数百个文件：stdlib pyc/libpython 字符串表/_sysconfigdata），deps/bin
# 的 shebang 也是绝对路径——开源红线：包内零真名零路径。
# 每条都必须等长置换（tests/test_packaging_stage.py 守着）：pyc 的 marshal 字符串
# 带长度前缀、Mach-O 字符串表按地址引用，改了长度会错位。等长替换对这些格式
# 一律安全；出机前统一过闸（2026-11-12）。
# 大小写三形态都要列：同长度置换要保住大小写形态，不能图省事做成「不分大小写」
# （全大写在 Windows 的路径/环境变量里常见）。
#
# 身份值不入库（2026-12-12）：这个文件会推到公开仓，表里却是构建机的真名和地址。
# 源码只留机制，值放本机的 identity.local.txt（gitignore；格式见 identity.example.txt）。
# 云端的 checkout 里没有这个文件——那条产线的 scrub 带 --allow-missing（跳过并写明
# 没洗），residue 少掉「构建机身份」这一类规则，其余规则照常。
IDENTITY_FILE = Path(__file__).resolve().with_name("identity.local.txt")


class IdentityTableError(ValueError):
    """身份表文件本身有问题（格式/等长/重复）。信息只含行号和原因，不含表里的内容。"""


def load_identity(path: Path | None = None) -> tuple[tuple[bytes, bytes], ...]:
    """读身份表：每行「原串<TAB>占位串」，# 开头是注释。文件不存在 → 空表。

    校验：两栏都非空、等长、原串不重复、原串≠占位串。「等长」要同时满足 UTF-8 字节数
    和 UTF-16 码元数——同一条表还要生成 UTF-16LE 形态，两个长度都得保住。"""
    file = IDENTITY_FILE if path is None else Path(path)
    try:
        lines = file.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return ()
    except (OSError, UnicodeDecodeError) as exc:
        raise IdentityTableError(f"身份表 {file.name} 读不了（{exc.__class__.__name__}）") from exc
    table, seen, problems = [], {}, []
    for n, line in enumerate(lines, 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) != 2 or not all(p.strip() for p in parts):
            problems.append(f"第 {n} 行：要写成「原串<TAB>占位串」两栏，用制表符隔开")
            continue
        old, new = (p.strip().encode("utf-8") for p in parts)
        if len(old) != len(new):
            problems.append(f"第 {n} 行：两栏字节数不等（{len(old)} 对 {len(new)}）——等长置换才安全")
        elif len(old.decode("utf-8").encode("utf-16-le")) != len(new.decode("utf-8").encode("utf-16-le")):
            problems.append(f"第 {n} 行：两栏的 UTF-16 长度不等——Windows 二进制按 UTF-16 存路径")
        elif old == new:
            problems.append(f"第 {n} 行：两栏相同，等于没洗")
        elif old in seen:
            problems.append(f"第 {n} 行：原串与第 {seen[old]} 行重复")
        else:
            seen[old] = n
            table.append((old, new))
    if problems:
        raise IdentityTableError(f"{file.name} 有问题（内容不回显）：\n     - " + "\n     - ".join(problems))
    return tuple(table)


def identity_scrub(path: Path | None = None) -> tuple[tuple[bytes, bytes], ...]:
    """身份表 + 同一张表的 UTF-16LE 形态：Windows 二进制（调试信息、资源、宽字符串）
    按 UTF-16 存路径，按 UTF-8 字节找找不到。load_identity 已保证每条在两种编码下
    都等长，所以 UTF-16 形态的置换同样安全。"""
    base = load_identity(path)
    return base + tuple(
        (old.decode("utf-8").encode("utf-16-le"), new.decode("utf-8").encode("utf-16-le"))
        for old, new in base
    )


def _identity_table(scope: str | None) -> tuple[tuple[bytes, bytes], ...] | None:
    """命令入口取身份表。文件有问题 → 当场报错并返回 None（调用方按失败处理）；
    文件不存在 → 空表；此时若给了 scope，打一行说明哪一类规则因此不查。"""
    try:
        table = identity_scrub()
    except IdentityTableError as exc:
        _report_failed("身份表读取", [str(exc)])
        return None
    if not table and scope:
        _log(f"{scope}：本机没有身份表（identity.local.txt），「构建机身份」这一类规则不查，其余规则照常")
    return table

# 单机版瘦身排除表（2026-11-04）：逐项都有使用核查证据，砍的都是死重量或有
# 降级安全带的懒加载链。直接砍：
#   torch              — silero-vad 声明的依赖（579MB），引擎只读 onnx 权重从不 import
#   opencv-python      — cv2 全仓（gateway/domain/application/infrastructure/
#                        interfaces）零 import
#   speechrecognition  — 全仓零 import（包内 37M 是 pocketsphinx 数据）
#   sympy/mpmath/networkx/filelock/fsspec/jinja2/markupsafe — torch 专属传递依赖，
#                        引擎零 import；torch 砍后成孤儿，一并排除
#   onnxruntime        — 仅 voice_session.py VADSegmenter.__init__ 函数内懒加载；
#                        缺包构造即 ImportError，由语音会话入口兜住，基础语音走
#                        云端 RTASR 不受影响。flatbuffers/protobuf/packing 是其
#                        传递依赖，随砍。
#   silero-vad         — 引擎从不 import 该包（顶层 import torch 只会崩），
#                        权重走仓库 models/vad/silero_vad.onnx。
#   sherpa-onnx        — 不在排除表（2026-11-05 转写卡顿复盘移出：打包版漏装 →
#                        VAD 恒降级能量门 → 成句后 8~17s 才出事件，降级安全带
#                        实测不可接受）。sherpa-onnx-core 随主包进。
#   lark-oapi          — 不在排除表（2026-11-09 恢复：实例 worker 模式真建
#                        FeishuAdapter，缺包=飞书入站全断）。requests-toolbelt/
#                        websockets 是其专属依赖一并恢复。
#   pycryptodome(Crypto) 虽源自 lark-oapi，按必留项保留在清单里；setuptools
#   同理保留（uv compile 把它列为 torch 依赖，但项本身仍在清单中）。
DEPS_EXCLUDE = re.compile(
    r"^(torch==|opencv-python==|speechrecognition==|sympy==|mpmath==|networkx=="
    r"|filelock==|fsspec==|jinja2==|markupsafe==|onnxruntime==|flatbuffers=="
    r"|protobuf==|packaging==|silero-vad==)"
)

# 备料自检里「必须真能 import」的包 = pyproject 核心 + capabilities 里瘦身表没砍的
# 原生/关键包（两条产线装的正是这两档）。瘦身表砍错东西、平台 wheel 缺 DLL
# （sherpa-onnx/sounddevice 自带 PortAudio）、解释器版本对不上、新加的依赖没进
# 清单——都在这里当场现形，不用等 20 分钟编完壳才发现起不来。
# 不含 documents 档（pdfminer/docx/…）：只有业务包 business/consulting、
# business/teamwork 用，业务包不随基础包出。
CRITICAL_IMPORTS = (
    # pyproject 核心
    ("httpx", "httpx"), ("aiohttp", "aiohttp"), ("requests", "requests"), ("PyYAML", "yaml"),
    ("prometheus_client", "prometheus_client"), ("lark-oapi", "lark_oapi"), ("qrcode", "qrcode"),
    ("pillow", "PIL"), ("websocket-client", "websocket"), ("websockets", "websockets"),
    # capabilities（lark-oapi 入站与 MCP 都要 websockets，一并点名）
    ("numpy", "numpy"), ("pyttsx3", "pyttsx3"), ("sounddevice", "sounddevice"),
    ("edge-tts", "edge_tts"), ("sherpa-onnx", "sherpa_onnx"), ("pypinyin", "pypinyin"),
    ("mss", "mss"), ("mcp", "mcp"), ("ddgs", "ddgs"),
)
# 引擎一方顶层包（import 即把主干依赖链拉一遍）
ENGINE_PACKAGES = ("gateway", "domain", "application", "infrastructure", "interfaces")

# 语音配置骨架的来源：仓库根 config/ 下，按优先级取第一个存在的。
# - voice_sense.yaml：本机活配置（gitignore，含凭据）——本机出包时的出厂基线
# - voice_sense.example.yaml：入库的出厂基线副本——云端出包（干净 checkout 没有
#   活配置）靠它。两份不一致 = 云端包和本机包的出厂语音参数不一样，check 会提示。
VOICE_TEMPLATE_SOURCES = ("voice_sense.yaml", "voice_sense.example.yaml")
# 语音配置里按凭据处理的键：任何层级、只要是标量就清空。与引擎自己的口径同表
# （infrastructure/config/__init__.py 的 _VOICE_SENSE_CREDENTIAL_KEYS：voxcpm.url
# 含内网地址同样算凭据）。另加 default_instance——它是机器本地的实例绑定，换台
# 机器就指向不存在的实例。
VOICE_CREDENTIAL_KEYS = frozenset({"app_id", "api_key", "api_secret", "access_token", "url"})
VOICE_MACHINE_LOCAL_KEYS = frozenset({"default_instance"})
# check 判断「example 是否落后」时，在这几个引擎目录的源码里找键名有没有被读
VOICE_KEY_READERS = ("infrastructure", "application", "interfaces")


# ── 小工具 ────────────────────────────────────────────────────────────────


def _log(msg: str) -> None:
    print(f"  {msg}")


def _die(msg: str) -> int:
    print(f"  ❌ {msg}", file=sys.stderr)
    return 1


def _report_failed(title: str, problems: list) -> int:
    print(f"  ❌ {title}未通过：", file=sys.stderr)
    for p in problems:
        print(f"     - {p}", file=sys.stderr)
    return 1


def _iter_files(root: Path):
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            p = Path(dirpath) / name
            if p.is_symlink() or not p.is_file():
                continue
            yield p


def _iter_links(root: Path):
    """root 下的软链（文件/目录都算；不跟进软链目录）。"""
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            p = Path(dirpath) / name
            if p.is_symlink():
                yield p


def _collect_files(paths: list) -> tuple[list, list]:
    """→ (要扫的普通文件, 不存在的路径)。路径不存在不是「空目录」：多半是上一步
    没产出或路径写错了——交回调用方报错，不能静默当成「零文件、零残留」。"""
    files, missing = [], []
    for p in paths:
        if p.is_file():                      # 含「路径本身就是个软链」——那是点名要扫的
            files.append(p)
        elif p.is_dir():
            files.extend(_iter_files(p))
        else:
            missing.append(p)
    return files, missing


def _link_escapes(link: Path, root: Path) -> bool:
    """软链指向 root 之外吗（绝对路径，或相对路径解析后落在 root 外）。"""
    target = Path(os.readlink(link))
    if target.is_absolute():
        return True
    try:
        resolved, base = link.resolve(), root.resolve()
    except OSError:
        return True
    return resolved != base and base not in resolved.parents


def _scrub_bytes(data: bytes, table) -> tuple[bytes, int]:
    hits = 0
    for old, new in table:
        n = data.count(old)
        if n:
            data = data.replace(old, new)
            hits += n
    return data, hits


def _scan_residue(files: list, links: list = (), unreadable: list | None = None,
                 table: tuple = ()) -> dict:
    """{文件: [命中的身份规则序号]}——只报位置和序号，不回显真名的任何部分
    （报告会推到公开分支）。

    links：软链本身存的就是一段路径文本——指向构建机的链接既是残留，到用户机器上
    也是断链，所以按链接目标扫。读不了的记进 unreadable，由调用方决定怎么处置：
    「没扫到」不等于「没有」。"""
    hits = {}
    for f in files:
        try:
            data = f.read_bytes()
        except OSError as exc:
            if unreadable is not None:
                unreadable.append(f"{f}（{exc.__class__.__name__}）")
            continue
        found = [i for i, (old, _new) in enumerate(table, 1) if old in data]
        if found:
            hits[f] = found
    for link in links:
        try:
            data = os.readlink(link).encode("utf-8", "surrogateescape")
        except OSError as exc:
            if unreadable is not None:
                unreadable.append(f"{link}（{exc.__class__.__name__}）")
            continue
        found = [i for i, (old, _new) in enumerate(table, 1) if old in data]
        if found:
            hits[link] = found
    return hits


# ── engine ─────────────────────────────────────────────────────────────────


def _make_ignore(repo: Path, top: str):
    """shutil.copytree 的 ignore：拷贝时按清单过滤（规则见文件头「清单」）。"""
    config_top = repo / "config"

    def _ignore(dir_path: str, names: list) -> list:
        here = Path(dir_path)
        at_config_top = top == "config" and here == config_top
        dropped = []
        for name in names:
            # junk/备份/凭据面文件；被排除的目录；
            # config/ 顶层的 local.yaml*（含时间戳备份）与本机状态——
            # local.example.yaml 不以 local.yaml 开头，保留
            if (name in OS_JUNK_NAMES or name in SECRET_FILENAMES or name.startswith(".env.")
                    or name.endswith(BACKUP_SUFFIXES) or name.endswith(SECRET_SUFFIXES) or ".bak" in name
                    or ((here / name).is_dir() and name in EXCLUDE_DIR_NAMES)
                    or (at_config_top and (name.startswith("local.yaml") or name in CONFIG_LOCAL_STATE))):
                dropped.append(name)
        return dropped

    return _ignore


def is_model_weight(name: str) -> bool:
    return name in MODEL_WEIGHT_FILENAMES or name.endswith(MODEL_WEIGHT_SUFFIXES)


def _models_ignore(dir_path: str, names: list) -> list:
    """models/ 拷贝过滤：目录原样走，文件只带白名单里的（见 MODEL_WEIGHT_*）。"""
    return [name for name in names
            if not (Path(dir_path) / name).is_dir() and not is_model_weight(name)]


# modules/ 出厂只带这两个（2026-12-25 zhp 批「搞」）：电脑操作 + 微信操作。
# town 是 zhp 的沙盒项目不出厂；模块代码是 gitignore 本地件（与 models/ 同摆法）。
MODULE_TOPS = ("desktopctl", "desktop-operator")


def _modules_ignore(dir_path: str, names: list) -> list:
    """modules/<mod> 拷贝过滤：开发/构建产物与安装包不入包（模块本体只在源码树）。"""
    out = []
    for name in names:
        if (Path(dir_path) / name).is_dir():
            if name in EXCLUDE_DIR_NAMES or name in ("dist", "build", "docs"):
                out.append(name)
        else:
            if name in OS_JUNK_NAMES or name.endswith((".tar.gz", ".tgz", ".zip", ".pyc")):
                out.append(name)
    return out


def cmd_engine(repo: Path, res: Path, with_scripts: bool, models_dir: Path | None = None) -> int:
    repo = repo.resolve()
    out = res / "engine"
    # 从零重建：逐目录同步不会清「现在被排除、以前拷进去」的旧文件，清空重拷才干净
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    # 旧产线在这一步还有两处改写，现在都是空操作故不保留：
    #   - default.yaml 的 root_template 置换——入库值已是中立的
    #     {data_root}/workspaces/{instance_name}；
    #   - 重拷 event_types_hidden.yaml——本就是整目录原样拷贝。
    for top in ENGINE_TOPS + (("scripts",) if with_scripts else ()):
        src = repo / top
        if not src.is_dir():
            continue
        shutil.copytree(src, out / top, ignore=_make_ignore(repo, top), symlinks=True)
        _log(f"copied {top}/")
    # models/：VAD 等二进制权重（gitignore 根锚，不入 git）。缺省不炸打包——
    # VAD 走 sherpa-onnx 轮内数据兜底（voice_session.py 轮内 data 路径）。
    # --models-dir：云端 checkout 里没有 models/ 时，从别处备好的目录并入。
    weights = models_dir if models_dir is not None else repo / "models"
    if weights.is_dir():
        # symlinks=False：权重目录若是拿软链备的（比如指向共享的权重仓），按内容拷——
        # 包里不留指向构建机的链
        shutil.copytree(weights, out / "models", ignore=_models_ignore)
        skipped = sorted(p.relative_to(weights).as_posix() for p in _iter_files(weights)
                         if not is_model_weight(p.name))
        kept = sum(1 for _ in _iter_files(out / "models"))
        _log(f"models/ 已并入（来源 {weights}）：{kept} 个权重文件"
             + (f"；没带 {len(skipped)} 个非权重文件（{'、'.join(skipped[:3])}"
                f"{'…' if len(skipped) > 3 else ''}）" if skipped else ""))
    else:
        _log("⚠️ 没有 models/（VAD/声纹/降噪/唤醒权重）——相关能力走降级兜底")
    # modules/：电脑操作/微信操作两个外挂模块随包出厂（2026-12-25 开箱审计
    # 收口，zhp 批「搞」）。壳首启把 engine/ 整份铺进数据根，模块从此就在
    # <root>/modules/——引擎按固定路径找（vision_sources/cli_shims），模块
    # 技能走登记表 source_dir 解析。缺省不炸打包（与 models/ 同摆法）。
    mods_src = repo / "modules"
    if mods_src.is_dir():
        copied = []
        for name in MODULE_TOPS:
            src = mods_src / name
            if not src.is_dir():
                continue
            shutil.copytree(src, out / "modules" / name,
                            ignore=_modules_ignore, symlinks=True)
            copied.append(name)
        missing = [n for n in MODULE_TOPS if n not in copied]
        if copied:
            _log(f"modules/ 已并入：{'、'.join(copied)}（town 不出厂）")
        if missing:
            _log(f"⚠️ modules/ 缺 {('、'.join(missing))}——对应能力出厂缺席")
    else:
        _log("⚠️ 没有 modules/——电脑操作/微信操作出厂缺席（技能书与 CLI 都不在）")
    return 0


# ── deps-filter ────────────────────────────────────────────────────────────


def cmd_deps_filter(reqs: Path, out: Path) -> int:
    kept, dropped = [], []
    for line in reqs.read_text(encoding="utf-8").splitlines():
        (dropped if DEPS_EXCLUDE.match(line) else kept).append(line)
    out.write_text("\n".join(kept) + "\n", encoding="utf-8")
    _log(f"resolved {sum(1 for l in kept if '==' in l)} packages（单机版瘦身排除表已应用，"
         f"砍掉 {sum(1 for l in dropped if '==' in l)} 个）")
    return 0


# ── deps-site：把 deps 登记成 site 目录 ────────────────────────────────────

# 启动钩子的源文件（与 stage_common.py 同目录）；出包时拷成 deps/sitecustomize.py
DEPS_SITECUSTOMIZE = Path(__file__).resolve().with_name("deps_sitecustomize.py")


def cmd_deps_site(res: Path) -> int:
    """把「deps 按 site 目录登记」的启动钩子放进 {res}/deps（紧跟依赖安装之后跑）。

    依赖装在 deps/ 一个目录里、由壳用 PYTHONPATH 指给解释器——PYTHONPATH 上的目录
    不处理 .pth。pywin32 这类全靠 .pth 才能用的依赖，不补这一步整个不可导入。
    钩子 = deps/sitecustomize.py，解释器启动时由 site 模块自动导入（为什么必须有、
    靠什么生效：见 deps_sitecustomize.py 开头）。每轮出包 deps 都是重装的，这一步
    也每轮都要跑。"""
    deps = (res / "deps").resolve()
    if not deps.is_dir():
        return _die(f"deps 目录不在：{deps}（先装依赖，再跑 deps-site）")
    if not DEPS_SITECUSTOMIZE.is_file():
        return _die(f"缺 {DEPS_SITECUSTOMIZE.name}（应与 stage_common.py 同目录）")
    target = deps / "sitecustomize.py"
    shutil.copyfile(DEPS_SITECUSTOMIZE, target)
    _log(f"deps 已按 site 目录登记（{target.name} 就位：deps 里的 .pth 生效）")
    return 0


# ── templates ──────────────────────────────────────────────────────────────


def _load_yaml(path: Path):
    import yaml  # 延迟导入：只有语音骨架这几步需要

    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not data:
        raise ValueError(f"{path} 不是一份非空的 YAML 映射")
    return data


def _dump_yaml(data) -> str:
    import yaml

    return yaml.safe_dump(data, allow_unicode=True, sort_keys=False)


def scrub_voice_sense_data(data):
    """清凭据（开源清洁三连，2026-11-12）：①default_instance=活配置快照带出的
    实例 UUID（新机器指向不存在实例）②ASR/TTS 凭据 ③保留其余出厂默认。
    按键名递归处理（dict/list 结构原样保留）——以后配置里新增一处凭据字段，
    不用回来改这里。"""
    if isinstance(data, dict):
        return {
            key: ("" if str(key) in VOICE_CREDENTIAL_KEYS | VOICE_MACHINE_LOCAL_KEYS
                  and not isinstance(value, (dict, list))
                  else scrub_voice_sense_data(value))
            for key, value in data.items()
        }
    if isinstance(data, list):
        return [scrub_voice_sense_data(item) for item in data]
    return data


def _voice_template_source(repo: Path) -> Path | None:
    for name in VOICE_TEMPLATE_SOURCES:
        if (repo / "config" / name).is_file():
            return repo / "config" / name
    return None


def cmd_templates(repo: Path, res: Path) -> int:
    # apps-template 置空（2026-11-11 定案）：出厂预置唯一权威=引擎首启
    # seed_factory_presets（小满+小力+内部群）。此前模板带「贝塔骨架」→ 新首启
    # 注册表非空 → seed 被幂等闩短路。目录保留为空：tauri bundle.resources
    # 映射要求路径存在，壳首启拷空目录=no-op。
    apps = res / "apps-template"
    if apps.exists():
        shutil.rmtree(apps)
    apps.mkdir(parents=True)

    ct = res / "config-template"
    if ct.exists():
        shutil.rmtree(ct)
    ct.mkdir(parents=True)
    src = _voice_template_source(repo)
    if src is None:
        return _die("缺少语音配置骨架来源：config/" + " 或 config/".join(VOICE_TEMPLATE_SOURCES) + " 都不在")
    dst = ct / "voice_sense.yaml"
    try:
        data = scrub_voice_sense_data(_load_yaml(src))
    except ImportError:
        return _die("清语音配置骨架需要 PyYAML——给解释器配 PYTHONPATH={res}/deps 再跑")
    except Exception as exc:  # noqa: BLE001 — 读不了的来源文件就是问题本身
        return _die(f"语音配置骨架来源读不了（config/{src.name}）: {exc}")
    dst.write_text(_dump_yaml(data), encoding="utf-8")
    _log(f"voice_sense.yaml 骨架就绪（来源 config/{src.name}，凭据已清）")

    # modules.json 出厂注册表（2026-12-25）：config/ 顶层的活登记表被 12-12
    # 审计明令不进包（里面是构建机的令牌哈希与绝对路径）——出厂走这张干净的
    # factory 表（相对 source_dir、无令牌、双模块 enabled=false），壳首启补拷
    # 成 root/config/modules.json（已装机器的活登记表严格保留）。不是这张表
    # 的 modules.json 一律不许进 config-template。
    factory = repo / "config" / "modules.factory.json"
    if factory.is_file():
        import json as _json

        body = _json.loads(factory.read_text(encoding="utf-8"))
        leaked = [k for k, v in body.get("modules", {}).items()
                  if "token_hash" in v or str(v.get("source_dir", "")).startswith("/")]
        if leaked:
            return _die(f"modules.factory.json 不干净（{'、'.join(leaked)}）："
                        "出厂表不许带令牌哈希或绝对 source_dir")
        (ct / "modules.json").write_text(
            _json.dumps(body, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        _log("modules.json 出厂注册表就绪（相对 source_dir、无令牌）")
    else:
        return _die("缺少模块出厂注册表来源：config/modules.factory.json 不在")
    return 0


def _flatten(data, pre: str = ""):
    """嵌套 dict 摊平成 (点路径, 值)；空 dict 记为 {}。"""
    if isinstance(data, dict) and data:
        for key, value in data.items():
            yield from _flatten(value, f"{pre}.{key}" if pre else str(key))
    else:
        yield pre, data


def _engine_sources(engine: Path) -> str:
    """引擎里读语音配置的那几个目录的全部源码（文本），用来查某个键名有没有被读。"""
    chunks = []
    for top in VOICE_KEY_READERS:
        base = engine / top
        if not base.is_dir():
            continue
        for p in base.rglob("*.py"):
            try:
                chunks.append(p.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
    return "\n".join(chunks)


def voice_template_drift(repo: Path, engine: Path) -> list:
    """本机 voice_sense.yaml（mac 出包基线）与入库 example（云端出包基线）的漂移。
    只看引擎真会读的键——本机配置里引擎不读的闲置键，不算 example 落后。"""
    live = repo / "config" / VOICE_TEMPLATE_SOURCES[0]
    tracked = repo / "config" / VOICE_TEMPLATE_SOURCES[1]
    if not (live.is_file() and tracked.is_file()):
        return []
    try:
        local = dict(_flatten(scrub_voice_sense_data(_load_yaml(live))))
        shipped = dict(_flatten(scrub_voice_sense_data(_load_yaml(tracked))))
    except ImportError:
        return []
    except Exception as exc:  # noqa: BLE001
        return [f"语音配置读不了，判不了 example 是否落后: {exc}"]
    drift = [f"{key}（本机 {local[key]!r} / example {shipped[key]!r}）"
             for key in local if key in shipped and local[key] != shipped[key]]
    missing = [key for key in local if key not in shipped]
    if missing:
        sources = _engine_sources(engine)
        for key in missing:
            leaf = key.rsplit(".", 1)[-1]
            if f'"{leaf}"' in sources or f"'{leaf}'" in sources:
                drift.append(f"{key}（本机有、example 没有）")
    return drift


# ── version ────────────────────────────────────────────────────────────────


def cmd_version(res: Path, version: str | None) -> int:
    if not version:
        conf = Path(__file__).resolve().parents[1] / "tauri.conf.json"
        try:
            version = str(json.loads(conf.read_text(encoding="utf-8"))["version"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            return _die(f"读不到版本号（{conf}）: {exc}")
    if not version.strip():
        return _die("版本号为空")
    # 升级模型锚点（壳 ensure_root 比对 .installed_version 决定是否覆盖代码目录；
    # 2026-11-05 事故修复——此前产线从不生成 VERSION，升级永不生效）
    res.mkdir(parents=True, exist_ok=True)
    (res / "VERSION").write_text(version, encoding="utf-8")
    _log(f"VERSION={version}")
    return 0


# ── scrub ──────────────────────────────────────────────────────────────────


def cmd_scrub(paths: list, allow_missing: bool = False) -> int:
    table = _identity_table(None)
    if table is None:
        return 1
    if not table:
        if allow_missing:
            _log("出机清洗：本机没有身份表（identity.local.txt），这条产线声明了没表是预期的——"
                 "没洗任何东西。构建机身份有没有进产物，这一步和残留扫描都查不了")
            return 0
        return _die("本机没有身份表——出机清洗不知道要洗掉谁，「没表」不能当成「没东西可洗」。\n"
                    f"       把这台构建机的身份表放到 {IDENTITY_FILE}"
                    "（格式照抄同目录的 identity.example.txt）")
    files, missing = _collect_files(paths)
    if missing:
        return _die("要清洗的路径不存在（上一步没产出，或路径写错了）: "
                    + "、".join(str(p) for p in missing))
    hits, stuck = 0, []
    for f in files:
        try:
            data = f.read_bytes()
            out, n = _scrub_bytes(data, table)
            if n:
                f.write_bytes(out)
                hits += n
        except OSError as exc:              # 读不了/写不了：这个文件等于没清洗
            stuck.append(f"{f}（{exc.__class__.__name__}）")
    if stuck:
        return _report_failed("出机清洗", [f"{len(stuck)} 个文件读不了或写不了、没清洗成: "
                               + "、".join(stuck[:5])])
    _log(f"出机清洗：{len(files)} 个文件，置换 {hits} 处构建机身份")
    return 0


def cmd_residue(paths: list) -> int:
    """清洗残留扫描，命中即非零。出机前最后一道闸：能扫 .app、安装目录、单个二进制。

    「没扫到」一律不算通过：路径不存在、一个文件都没有、有文件读不了——这三种
    情况下的「零残留」只是没看见。"""
    files, missing = _collect_files(paths)
    if missing:
        return _die("要扫描的路径不存在（上一步没产出，或路径写错了）: "
                    + "、".join(str(p) for p in missing))
    table = _identity_table("清洗残留扫描")
    if table is None:
        return 1
    links = [link for p in paths if p.is_dir() and not p.is_symlink() for link in _iter_links(p)]
    unreadable: list = []
    hits = _scan_residue(files, links, unreadable, table)
    problems = [f"{p}: 命中规则 {', '.join(f'#{i}' for i in found)}" for p, found in hits.items()]
    if not files and not links:
        problems.append("一个文件都没扫到（路径是空的？）——没扫不等于零残留")
    if unreadable:
        problems.append(f"{len(unreadable)} 个文件/软链读不了、没扫到: " + "、".join(unreadable[:5]))
    if problems:
        return _report_failed("清洗残留扫描", problems)
    _log(f"清洗残留扫描：{len(files)} 个文件（另 {len(links)} 个软链），零残留")
    return 0


# ── check（出机安检）────────────────────────────────────────────────────────


def _git_ignored(repo: Path, rels: list) -> tuple[list, str | None]:
    """rels 里被 gitignore 判为忽略的路径（= 本机私货）。git 不可用时第二项说明。"""
    if not rels:
        return [], None
    try:
        r = subprocess.run(
            ["git", "-C", str(repo), "check-ignore", "--stdin", "-z"],
            input=NUL.join(rel.encode("utf-8") for rel in rels) + NUL,
            capture_output=True, text=False, check=False, timeout=300,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return [], f"git 不可用（{exc.__class__.__name__}），跳过「忽略文件」闸"
    if r.returncode not in (0, 1):  # 0=有忽略项 1=全都不忽略
        return [], "git check-ignore 失败，跳过「忽略文件」闸：" + r.stderr.decode("utf-8", "replace").strip()[:200]
    return [p.decode("utf-8", "replace") for p in r.stdout.split(NUL) if p], None


def cmd_check(repo: Path, res: Path, python: Path | None = None) -> int:
    repo = repo.resolve()
    problems: list = []
    engine = res / "engine"

    # ① 出厂必备文件
    for rel in FACTORY_MUST_HAVE:
        if not (res / rel).is_file():
            problems.append(f"缺出厂必备文件: {rel}")
    if python is not None and not python.is_file():
        problems.append(f"自带解释器不在: {python}")

    # ② git 忽略文件 = 本机私货：一个都不许进包（刻意带的那几个前缀除外）
    staged = []
    if engine.is_dir():
        for p in _iter_files(engine):
            rel = p.relative_to(engine).as_posix()
            if rel.split("/", 1)[0] in GATED_TOPS:
                staged.append(rel)
    ignored, note = _git_ignored(repo, staged)
    problems += [f"本机私货进了包（gitignore 却被拷进来）: engine/{rel}"
                 for rel in ignored if not rel.startswith(ALLOWED_IGNORED_PREFIXES)]
    if staged and note:
        _log(f"⚠️ {note}（下面第 ③ 条仍在兜底 config/）")

    # ③ config/ 顶层不许有本机状态/凭据面（②的兜底：git 不可用时这条还在）
    cfg = engine / "config"
    if cfg.is_dir():
        for name in sorted(os.listdir(cfg)):
            if ((name.startswith("local.yaml") and name != "local.example.yaml")
                    or name in CONFIG_LOCAL_STATE or ".bak" in name):
                problems.append(f"config/ 带了本机状态或凭据面: {name}")

    # ④ 语音配置骨架：凭据与本机绑定必须是空的
    tpl = res / "config-template" / "voice_sense.yaml"
    if tpl.is_file():
        try:
            data = _load_yaml(tpl)
        except ImportError:
            _log("⚠️ 没有 PyYAML，跳过语音骨架凭据核对")
        except Exception as exc:  # noqa: BLE001 — 坏文件就是问题本身
            problems.append(f"语音配置骨架读不了: {exc}")
        else:
            problems += [f"语音配置骨架带着非空的凭据/本机绑定: {path}"
                         for path, value in _flatten(data)
                         if path.rsplit(".", 1)[-1] in VOICE_CREDENTIAL_KEYS | VOICE_MACHINE_LOCAL_KEYS
                         and value not in ("", None)]

    # ⑤ 清洗残留：真名/内网 IP 一个字节都不许剩（与 scrub 同一张表）；软链按链接
    #    目标扫。读不了的文件、指向包外的软链都算问题——前者的「没残留」只是没看见，
    #    后者到用户机器上是断链、还带着构建机路径
    table = _identity_table("出机安检")
    if table is None:
        return 1
    unreadable: list = []
    links = list(_iter_links(res)) if res.is_dir() else []
    residue = _scan_residue(_collect_files([res])[0], links, unreadable, table)
    problems += [f"清洗残留（构建机身份还在）: {p.relative_to(res).as_posix()}"
                 for p in list(residue)[:20]]
    if len(residue) > 20:
        problems.append(f"…清洗残留共 {len(residue)} 个文件（只列前 20 个）")
    if unreadable:
        problems.append(f"{len(unreadable)} 个文件/软链读不了、没扫到: " + "、".join(unreadable[:5]))
    problems += [f"包里的软链指向包外（到用户机器上是断链，还带着构建机路径）: "
                 f"{link.relative_to(res).as_posix()}"
                 for link in links if _link_escapes(link, res)]

    # ⑥ 权重目录只许有白名单里的文件：models/ 不过 git 闸，白名单就是它的闸
    models = engine / "models"
    if models.is_dir():
        problems += [f"models/ 里有白名单之外的文件（先确认引擎读它，再加进 MODEL_WEIGHT_*）: "
                     f"engine/{p.relative_to(engine).as_posix()}"
                     for p in _iter_files(models) if not is_model_weight(p.name)]

    # ⑦ 落盘缓存不许进备料目录：deps/ 和 engine/ 只放源码。出现 __pycache__ 说明备料
    #    中途有解释器带着它们跑过、却没关字节码缓存——缓存里嵌的是构建机路径
    #    （2026-12-10 的本机产物里就这样留下了 74 个带身份的缓存文件，当时没有闸拦）。
    #    runtime/ 不在此列：解释器自带的标准库缓存是它发行时就有的。
    caches = sorted(p.relative_to(res).as_posix()
                    for top in ("deps", "engine") if (res / top).is_dir()
                    for p in _iter_files(res / top) if p.suffix == ".pyc")
    if caches:
        problems.append("落盘缓存进了备料目录（deps/ 与 engine/ 只放源码；跑解释器要带 "
                        "PYTHONDONTWRITEBYTECODE=1）: " + "、".join(caches[:5])
                        + (f"…共 {len(caches)} 个" if len(caches) > 5 else ""))

    if problems:
        return _report_failed("出机安检", problems)
    _log(f"出机安检通过（引擎侧 {len(staged)} 个文件）")
    drift = voice_template_drift(repo, engine)
    if drift:
        print("  ⚠️ 入库的 config/voice_sense.example.yaml 落后于本机 voice_sense.yaml——"
              "云端出的包出厂语音参数会和本机包不一样。把下面这些键手工补进 example：", file=sys.stderr)
        for item in drift:
            print(f"     - {item}", file=sys.stderr)
    return 0


# ── verify（备料自检）────────────────────────────────────────────────────────


def _dist_toplevels(dist_info: Path) -> tuple[set, int, int]:
    """一个已安装包的（顶层模块名, RECORD 登记的包内文件数, 其中真在盘上的个数）。

    顶层模块名来自 top_level.txt + RECORD 里真落了盘的 .py / 包目录。后两个数是给
    「整个包的文件都不在盘上」这种情况准备的：那时顶层名集合是空的，光看它反而
    放过（2026-12-12 复查抓出来的死角）。在不在盘上按登记的每个文件核对——只认
    包目录的话，只放数据文件的包（Windows 上有这种依赖）会被误判成全丢。"""
    tops: set = set()
    listed = present = 0
    tl = dist_info / "top_level.txt"
    if tl.is_file():
        tops |= {line.strip() for line in tl.read_text(encoding="utf-8").splitlines() if line.strip()}
    record = dist_info / "RECORD"
    if record.is_file():
        for line in record.read_text(encoding="utf-8", errors="replace").splitlines():
            rel = line.split(",", 1)[0].strip()
            first = rel.split("/", 1)[0]
            if not first or first.startswith("..") or first == dist_info.name:
                continue
            listed += 1
            present += (dist_info.parent / rel).exists()
            if first.endswith(".py") and (dist_info.parent / first).is_file():
                tops.add(first[:-3])
            elif (dist_info.parent / first / "__init__.py").is_file():
                tops.add(first)
    return {t for t in tops if t and t.replace("_", "a").isalnum()}, listed, present


def _declares_dependencies(dist_info: Path) -> bool:
    """这个包自己不带文件，只在元数据里声明了对别的包的依赖（纯依赖别名包）。"""
    try:
        metadata = (dist_info / "METADATA").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return any(line.startswith("Requires-Dist:") for line in metadata.splitlines())


def _is_native_ext(path: Path) -> bool:
    """是不是「当前这个解释器」认得的原生扩展（后缀清单两端不同：Windows .pyd、
    macOS .so）。只认认得的后缀，找得到与否的判定才和 import 同一套规矩。"""
    return any(path.name.endswith(s) for s in importlib.machinery.EXTENSION_SUFFIXES)


def _in_package(pyd: Path, deps: Path) -> bool:
    """祖先链（deps 以内）里有没有任何一层是包（有 __init__.py）。"""
    rel = pyd.relative_to(deps).parts
    return any((deps.joinpath(*rel[: i + 1]) / "__init__.py").is_file()
               for i in range(len(rel) - 1))


def _native_module_name(pyd: Path, deps: Path) -> str | None:
    """盘上一个原生扩展 → 它的模块路径（只定位不执行）。父目录链里有 __init__.py
    的才算包的层级；没有的（pywin32 的 win32/、win32/lib/ 是 .pth 挂的 sys.path 根，
    不是包）就按「该根下的顶层模块」算。__init__ 本体当扩展的极罕见，跳过。"""
    rel = pyd.relative_to(deps).parts
    stem = rel[-1].split(".")[0]
    if not stem or stem.startswith("__init__"):
        return None
    comps: list[str] = []
    for i in range(len(rel) - 1):
        if (deps.joinpath(*rel[: i + 1]) / "__init__.py").is_file():
            comps.append(rel[i])
        else:
            comps.clear()
    return ".".join([*comps, stem])


def _native_find_gaps(deps: Path) -> tuple[list[str], int]:
    """盘上原生扩展的「找得到吗」核对 → (定位不到的, 总数)。

    只核「根层」的（祖先链里没有任何包）：它的目录必须是查找路径上的一根
    （deps 本身，或 .pth 挂进来的——pywin32 的 win32/），find_spec 按模块名
    定位得到才算数；定位不到 = 那些原生模块永远加载不了。
    包内层的（祖先里有一层是包）跳过不查：find_spec 对带点路径会先 import 父包
    ——pyobjc 那种一拉一串框架的重导入、sherpa_onnx 从非包子目录自己加载的
    摆法都会误伤（2026-12-13 拿真实 mac deps 撞出来的）。包内原生文件「在不在」
    由 _native_record_gaps 核对，「OS 加载得动吗」只能真机 import，归运行时的
    体检报告管。"""
    gaps: list[str] = []
    total = 0
    for pyd in sorted(p for p in deps.rglob("*")
                      if p.is_file() and _is_native_ext(p)):
        total += 1
        if _in_package(pyd, deps):
            continue                      # 包内层的不查（理由见 docstring）
        dotted = _native_module_name(pyd, deps)
        if dotted is None:
            continue
        try:
            ok = importlib.util.find_spec(dotted) is not None
        except (ImportError, ValueError, OSError):
            ok = False
        if not ok:
            gaps.append(f"{dotted} <- {pyd.relative_to(deps).as_posix()}")
    return gaps, total


def _native_record_gaps(dists: list) -> list[str]:
    """RECORD 里登记的原生扩展，盘上必须真的有 → 缺的（「包名: 相对路径」）。
    装坏了/截断了的原生部分，光看顶层模块是看不见的。"""
    gaps: list[str] = []
    for dist_info in dists:
        record = dist_info / "RECORD"
        if not record.is_file():
            continue
        for line in record.read_text(encoding="utf-8", errors="replace").splitlines():
            rel = line.split(",", 1)[0].strip()
            if not rel or rel.startswith("..") or not _is_native_ext(Path(rel)):
                continue
            if not (dist_info.parent / rel).exists():
                gaps.append(f"{dist_info.name}: {rel}")
    return gaps


def _drop_site_packages() -> int:
    """把解释器自带的 site-packages 从查找路径里摘掉，→ 摘掉了几项。

    只摘 site 目录本身不够：site 的 .pth 还会往查找路径里注 site-packages 的
    子目录（pywin32.pth 挂的 win32/、win32/lib/ 就是），那些子目录里的真依赖
    会顶替包里缺的/坏的——2026-12-13 云端实证：runner 装着真 pywin32，verify
    的「win32api 可达」验的是 runner 的，不是包里的。所以 site-packages 的
    子目录一并摘；site 目录本身照旧（prefix/DLLs/标准库不动，不然连解释器
    自己都凑不齐）。"""
    try:
        import site

        site_dirs = set(site.getsitepackages())
        if site.ENABLE_USER_SITE:
            site_dirs.add(site.getusersitepackages())
    except (ImportError, AttributeError, OSError):
        return 0
    real = {os.path.normcase(os.path.realpath(d)) for d in site_dirs}
    # site-packages 形状的目录才是「里面可能被 .pth 注了子目录」的根。prefix
    # 也常在 getsitepackages() 里，但 prefix 下挂着 DLLs/标准库——拿它当根会把
    # 解释器自己摘没，只认目录名收口的这两类。
    sp_roots = {r for r in real
                if r.replace("\\", "/").rstrip("/").lower()
                .endswith(("site-packages", "dist-packages"))}

    def _is_site(entry: str) -> bool:
        if not entry:
            return False
        rp = os.path.normcase(os.path.realpath(entry))
        if rp in real:
            return True
        return any(rp == root or rp.startswith(root + os.sep) for root in sp_roots)

    before = len(sys.path)
    sys.path[:] = [entry for entry in sys.path if not _is_site(entry)]
    return before - len(sys.path)


def _register_deps_site(deps: Path) -> list[str]:
    """补上「解释器启动那一刻 deps/sitecustomize.py 做的事」；→ 问题描述（空=没问题）。

    壳拉引擎：deps 在 PYTHONPATH 上 → 解释器启动时 site 自动导入 deps 里的
    sitecustomize.py → 它把 deps 登记成 site 目录，deps 里的 .pth 这才生效（Windows 上
    pywin32 全靠它，见 deps_sitecustomize.py）。本进程是起来之后才接手验的，那一下没
    发生——在这里补跑同一个文件，不另抄一份逻辑。文件不在就是备料断了，直接点名：
    少了它，靠 .pth 的依赖在这里会报成一句看不出所以然的「import 失败」。"""
    hook = deps / "sitecustomize.py"
    if not hook.is_file():
        return [f"deps 没按 site 目录登记：缺 {hook.name}（deps-site 这一步没跑）——"
                "deps 里的 .pth 不生效，靠它才能用的依赖整个不可导入（如 Windows 上的 pywin32）"]
    try:
        runpy.run_path(str(hook), run_name="sitecustomize")
    except Exception as exc:  # noqa: BLE001 — .pth 里有执行不了的行，等于依赖起不来
        return [f"deps 的 {hook.name} 执行出错（deps 里的 .pth 有问题）: {exc.__class__.__name__}: {exc}"]
    return []


def cmd_verify(res: Path) -> int:
    res = res.resolve()
    deps, engine = res / "deps", res / "engine"
    for d in (deps, engine):
        if not d.is_dir():
            return _die(f"备料目录不完整，缺 {d}")
    # 与壳拉引擎时同一条导入路径：PYTHONPATH={bundle deps}{sep}{ROOT}。解释器自带的
    # site-packages 先摘掉——否则本机装过的包会顶替包里缺的那个，「import 成功」验的
    # 就不是包了（拿错解释器跑这一步时尤其如此）。
    dropped = _drop_site_packages()
    if dropped:
        _log(f"已把解释器自带的 site-packages 摘出查找路径（{dropped} 项）——只认包里的依赖")
    sys.path[:0] = [str(deps), str(engine)]
    importlib.invalidate_caches()
    problems: list = _register_deps_site(deps)

    # ① 引擎代码用包里这个解释器全量编译一遍（只编译不执行）
    count = 0
    for p in engine.rglob("*.py"):
        count += 1
        try:
            compile(p.read_bytes(), str(p), "exec", dont_inherit=True)
        except (SyntaxError, ValueError) as exc:
            problems.append(f"引擎代码编译失败 {p.relative_to(engine).as_posix()}: {exc}")

    # ② 引擎一方顶层包 + 关键三方包：真 import（顺带把原生 DLL 加载一遍）
    for label, mod in tuple((m, m) for m in ENGINE_PACKAGES) + CRITICAL_IMPORTS:
        try:
            importlib.import_module(mod)
        except Exception as exc:  # noqa: BLE001 — 任何异常都是"起不来"
            problems.append(f"import 失败 {label}（{mod}）: {exc.__class__.__name__}: {exc}")

    # ③ 清单里每个装进来的包，至少有一个顶层模块找得到（只定位不执行）
    dists = sorted(deps.glob("*.dist-info"))
    no_module, absent, empty, alias_only = [], [], [], []
    for dist_info in dists:
        tops, listed, present = _dist_toplevels(dist_info)
        if not listed:
            # 自己不带文件、只在元数据里声明依赖的包是正常形状（pypiwin32：pyttsx3 在
            # Windows 上带进来的旧式依赖别名），没什么可核对；连依赖声明都没有才是
            # 「装了却无从核对」——每轮出包都亮一次的⚠️，久了就没人看了
            (alias_only if _declares_dependencies(dist_info) else empty).append(dist_info.name)
            continue
        if not present:
            absent.append(dist_info.name)            # 登记的文件盘上一个都没有
            continue
        found = False
        for t in tops:
            try:
                found = importlib.util.find_spec(t) is not None
            except (ImportError, ValueError):
                found = False
            if found:
                break
        if not found:
            no_module.append(dist_info.name)
    if absent:
        problems.append("装了但文件一个都不在盘上（包装坏了/装错位置）: " + ", ".join(absent))
    if no_module:
        problems.append("装了却找不到顶层模块（包装坏了/装错位置）: " + ", ".join(no_module))
    if empty:
        _log(f"⚠️ {len(empty)} 个包的 RECORD 没登记任何包内文件、无从核对: " + ", ".join(empty[:8]))
    if alias_only:
        _log(f"{len(alias_only)} 个包只声明依赖、自己不带文件（无需核对）: " + ", ".join(alias_only[:8]))

    # ④ 原生扩展（.pyd/.so）核对：RECORD 登记的必须在盘上（装坏/截断——顶层模块
    # 核对③看不见这一层）；盘上「根层」的必须在查找路径上定位得到（目录得真的
    # 是一根，.pth 没生效就会在这现形）。
    record_gaps = _native_record_gaps(dists)
    if record_gaps:
        problems.append(f"RECORD 登记的原生扩展不在盘上（{len(record_gaps)} 个）: "
                        + ", ".join(record_gaps[:10]))
    find_gaps, native_total = _native_find_gaps(deps)
    if find_gaps:
        problems.append(f"原生扩展定位不到（{len(find_gaps)}/{native_total}）: "
                        + ", ".join(find_gaps[:10]))
    else:
        _log(f"原生扩展 {native_total} 个核对通过（登记的在盘、根层的可达）")

    if problems:
        return _report_failed("备料自检", problems)
    _log(f"备料自检通过：{sys.version.split()[0]}，引擎 {count} 个文件编译过，"
         f"{len(dists)} 个依赖包，{len(CRITICAL_IMPORTS)} 个关键包真 import 过")
    return 0


# ── 入口 ──────────────────────────────────────────────────────────────────


def main(argv: list | None = None) -> int:
    # Windows 上包里的解释器默认按代码页输出：提示里的中文和 ❌ 编不出来就是乱码或
    # 直接 UnicodeEncodeError——安检的输出要是读不了的，等于没安检
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Digital Life 出包公共步骤（Mac/Windows 共用）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("deps-filter", help="应用单机版瘦身排除表")
    p.add_argument("--reqs", required=True, type=Path)
    p.add_argument("--out", required=True, type=Path)

    p = sub.add_parser("deps-site", help="把 deps 登记成 site 目录的启动钩子放进 deps（紧跟依赖安装）")
    p.add_argument("--res", required=True, type=Path)

    p = sub.add_parser("engine", help="拷引擎代码进 {res}/engine")
    p.add_argument("--repo", required=True, type=Path)
    p.add_argument("--res", required=True, type=Path)
    p.add_argument("--with-scripts", action="store_true", help="连带 scripts/（macOS 工具集）")
    p.add_argument("--models-dir", type=Path, help="权重目录（缺省用 {repo}/models）")

    p = sub.add_parser("templates", help="apps-template 置空 + config-template 清凭据")
    p.add_argument("--repo", required=True, type=Path)
    p.add_argument("--res", required=True, type=Path)

    p = sub.add_parser("version", help="写 VERSION 戳")
    p.add_argument("--res", required=True, type=Path)
    p.add_argument("--version", help="缺省读 mac-app/tauri.conf.json")

    p = sub.add_parser("scrub", help="出机清洗（构建机身份同长度置换）")
    p.add_argument("--path", required=True, action="append", type=Path)
    p.add_argument("--allow-missing", action="store_true",
                   help="没有本机身份表时跳过并说明没洗（只给云端产线用：构建机没有个人身份）")

    p = sub.add_parser("residue", help="清洗残留扫描（命中即非零；可扫 .app / 安装目录 / 二进制）")
    p.add_argument("--path", required=True, action="append", type=Path)

    p = sub.add_parser("verify", help="备料自检（要用自带解释器跑）")
    p.add_argument("--res", required=True, type=Path)

    p = sub.add_parser("check", help="出机安检")
    p.add_argument("--repo", required=True, type=Path)
    p.add_argument("--res", required=True, type=Path)
    p.add_argument("--python", type=Path, help="自带解释器路径（顺带核对它在）")

    a = ap.parse_args(argv)
    if a.cmd == "deps-filter":
        return cmd_deps_filter(a.reqs, a.out)
    if a.cmd == "deps-site":
        return cmd_deps_site(a.res)
    if a.cmd == "engine":
        return cmd_engine(a.repo, a.res, a.with_scripts, a.models_dir)
    if a.cmd == "templates":
        return cmd_templates(a.repo, a.res)
    if a.cmd == "version":
        return cmd_version(a.res, a.version)
    if a.cmd == "scrub":
        return cmd_scrub(a.path, a.allow_missing)
    if a.cmd == "residue":
        return cmd_residue(a.path)
    if a.cmd == "verify":
        return cmd_verify(a.res)
    if a.cmd == "check":
        return cmd_check(a.repo, a.res, a.python)
    return 2


if __name__ == "__main__":
    sys.exit(main())
