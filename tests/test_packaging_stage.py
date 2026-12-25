"""出包公共模块（mac-app/packaging/stage_common.py）——Mac/Windows 两条产线共用的
「包里带什么、不带什么、怎么清洗、怎么安检」。

守的是四件事（2026-12-12 Windows 适配审计实锤）：
- 构建机的本机状态/凭据面不许进包（module_data 令牌、modules.json、活配置……）；
- 两条产线调的是同一份模块，不许哪一端又把清单抄回脚本里各改各的；
- 出机清洗表只在模块里一处，测试不另抄真名；
- 自检清单里点名的依赖必须是产线真装的那两档（核心 + capabilities）；
- 权重目录只带白名单里的文件（models/ 不过 git 闸，白名单就是它的闸）；
- 「没扫到」不算通过：路径不存在、空目录、读不了的文件、指向包外的软链；
- 自检（verify）三条分支各自真能报错：编译失败 / 关键包 import 不了 / 装了却找不到；
- deps 是 site 目录：靠 PYTHONPATH 指过去的依赖目录不处理 .pth，启动钩子补这一下
  （Windows 上 pywin32 全靠它）——自检走同一条路验，壳的拉法一变就拦。
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
PACKAGING_DIR = REPO / "mac-app" / "packaging"
# 假身份表：全是假值（人名是占位名，IP 用文档保留网段）。测试不依赖构建机的真名，
# 云端 checkout 里没有本机身份表也跑得了。六条的次序有讲究——有用例按下标取
# 「小写登录名」「全大写形态」「最后一条」，改次序要同步改用例。
FAKE_IDENTITY = (
    "# 假身份：只给测试用\n"
    "builderbob\tdlbuild000\n"
    "Builderbob\tDlbuild000\n"
    "BUILDERBOB\tDLBUILD000\n"
    "张三丰\t李四五\n"
    "198.51.100.10\t000.00.000.00\n"
    "192.0.2.1\t000.0.0.0\n"
)


@pytest.fixture(scope="module")
def stage(tmp_path_factory) -> Any:
    path = REPO / "mac-app" / "packaging" / "stage_common.py"
    spec = importlib.util.spec_from_file_location("dl_stage_common", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    saved, sys.dont_write_bytecode = sys.dont_write_bytecode, True    # 不在 mac-app 源码目录留 __pycache__
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = saved
    identity = tmp_path_factory.mktemp("identity") / "identity.local.txt"
    identity.write_text(FAKE_IDENTITY, encoding="utf-8")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(module, "IDENTITY_FILE", identity)
        yield module


def _require_symlinks(tmp_path) -> None:
    """用到软链的用例：这台机器不让建软链就明确跳过。Windows 上建软链要开发者
    模式或管理员权限，没有时报的是一条看不懂的 OSError——那是机器的能力问题，
    不是被测代码的问题，不该记成失败。"""
    probe = tmp_path / "_symlink-probe"
    probe.mkdir()
    try:
        (probe / "link").symlink_to(probe / "target")
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"这台机器不允许建软链（{exc.__class__.__name__}）")


# ──────────────────── 夹具：一个「脏」的仓库根 + 备料目录 ────────────────────

# 仓库里那些不该出厂的东西（相对仓库根 → 一句说明）
PRIVATE_FILES = {
    "gateway/var/log.txt": "运行时状态",
    "gateway/node_modules/x.js": "前端构建产物",
    "gateway/nested/apps/README.md": "实例数据",
    "gateway/sub/__pycache__/x.pyc": "字节码缓存",
    "gateway/sub/.DS_Store": "系统垃圾",
    "gateway/tool.py.bak-20261019": "带时间戳的备份",
    "gateway/patch.rej": "合并残留",
    "gateway/.env": "凭据面",
    "gateway/.env.local": "凭据面",
    "gateway/secrets.env": "凭据面",
    "gateway/.envrc": "凭据面（direnv 导出脚本）",
    "gateway/.netrc": "凭据面",
    "gateway/cert.pem": "私钥/证书",
    "gateway/id_rsa.key": "私钥/证书",
    "business/x.py": "业务包不随基础包",
    "tests/x.py": "测试",
    "docs/x.md": "文档",
    "config/local.yaml": "活配置（含凭据）",
    "config/local.yaml.bak-1": "活配置备份",
    "config/voice_sense.yaml": "语音活配置",
    "config/perception.yaml": "本机感知配置",
    "config/voiceprint/sp.bin": "声纹",
    "config/module_data/demo/connection.json": "模块令牌 + 连接日志",
    "config/module_data/demo/connector.log": "模块令牌 + 连接日志",
    "config/modules.json": "已装模块登记",
    "config/module_event_types.yaml": "模块事件类型",
    "config/secrets.env": "凭据面",
    "config/.env": "凭据面",
}

LIVE_VOICE = """enabled: false
default_instance: iid-top-level
web_voice:
  default_instance: iid-uuid
  barge_sensitivity: mid
  stream_asr:
    provider: iflytek_rtasr
    app_id: real-id
    api_key: real-key
    api_secret: real-secret
  doubao:
    app_id: legacy-id
    access_token: legacy-token
  voxcpm:
    url: ws://10.0.0.9:18083/ws
    api_key: vox-key
    voice: cs_lora_refmix
"""


def _write(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _make_repo(tmp_path: Path, *, live_voice: bool = True) -> Path:
    repo = tmp_path / "repo"
    for rel in (
        "gateway/__init__.py", "gateway/main.py", "domain/__init__.py", "application/__init__.py",
        "infrastructure/__init__.py", "interfaces/__init__.py", "scripts/maint.sh",
        "config/default.yaml", "config/event_types.yaml", "config/event_types_hidden.yaml",
        "config/local.example.yaml", "config/profiles/a.yaml",
        "interfaces/web/app-shell/index.html", "interfaces/web/app-shell/settings.html",
    ):
        _write(repo, rel, "x: 1\n" if rel.endswith(".yaml") else "")
    for rel, text in PRIVATE_FILES.items():
        if rel == "config/voice_sense.yaml":
            continue          # 活配置按 live_voice 单独决定在不在
        _write(repo, rel, text + "\n")
    if live_voice:
        _write(repo, "config/voice_sense.yaml", LIVE_VOICE)
    _write(repo, "config/voice_sense.example.yaml", LIVE_VOICE.replace("real-", "example-"))
    # 模块出厂注册表（2026-12-25）：cmd_templates 必需件——干净（相对 source_dir、
    # 无令牌哈希），与真仓 config/modules.factory.json 同一摆法的最小形。
    _write(repo, "config/modules.factory.json",
           '{"modules": {"desktopctl": {"id": "desktopctl", "source_dir": '
           '"modules/desktopctl", "enabled": false}}}')
    return repo


def _stage_all(stage: Any, repo: Path, res: Path) -> None:
    """走一遍完整备料（engine → templates → version），得到一份「干净」的备料目录。"""
    assert stage.cmd_engine(repo, res, False) == 0
    assert stage.cmd_templates(repo, res) == 0
    assert stage.cmd_version(res, "9.9.9") == 0


# ──────────────────── engine：清单与从零重建 ────────────────────


def test_engine_staging_keeps_factory_files_and_drops_everything_local(stage, tmp_path):
    repo, res = _make_repo(tmp_path), tmp_path / "res"
    # 上一次备料留下的旧文件：现在被排除的东西不许「清不掉」
    _write(res, "engine/gateway/old_stale.py", "")
    _write(res, "engine/config/voice_sense.yaml", "stale\n")

    assert stage.cmd_engine(repo, res, False) == 0

    engine = res / "engine"
    for rel in ("gateway/__init__.py", "gateway/main.py", "domain/__init__.py", "application/__init__.py",
                "infrastructure/__init__.py", "interfaces/__init__.py", "interfaces/web/app-shell/index.html",
                "config/default.yaml", "config/event_types.yaml", "config/event_types_hidden.yaml",
                "config/local.example.yaml", "config/profiles/a.yaml"):
        assert (engine / rel).is_file(), f"出厂文件没进包: {rel}"
    leaked = sorted(rel for rel in PRIVATE_FILES if (engine / rel).exists())
    assert leaked == [], f"本机私货进了包: {leaked}"
    assert not (engine / "gateway" / "old_stale.py").exists(), "从零重建：旧文件要清掉"
    assert not (engine / "scripts").exists(), "scripts/ 是 macOS 工具集，缺省不带"
    assert not (engine / "models").exists(), "没有权重目录就不带"


def test_engine_with_scripts_and_external_models(stage, tmp_path):
    repo, res = _make_repo(tmp_path), tmp_path / "res"
    weights = tmp_path / "weights"
    _write(weights, "vad/silero.onnx", "x")

    assert stage.cmd_engine(repo, res, True, weights) == 0

    assert (res / "engine" / "scripts" / "maint.sh").is_file()
    assert (res / "engine" / "models" / "vad" / "silero.onnx").is_file()


def test_engine_ships_only_weight_files_from_models(stage, tmp_path, capsys):
    """models/ 整目录不入库、不过 git 闸——拷贝时按白名单筛。实锤过的真事：本机
    models/ 里躺着一个下载失败的压缩包（4KB 的 "Not Found"），之前的产线原样打进包。"""
    repo, res = _make_repo(tmp_path), tmp_path / "res"
    weights = tmp_path / "weights"
    _write(weights, "vad/silero_vad.onnx", "w")
    _write(weights, "asr/zipformer/encoder.int8.onnx", "w")
    _write(weights, "asr/zipformer/tokens.txt", "w")
    _write(weights, "asr/zipformer/bpe.model", "w")                 # 引擎按 BPE 词表形态读它（local_speech.py）
    _write(weights, "kws.tar.bz2", "Not Found")                     # 下载失败的残留
    _write(weights, "asr/zipformer/DEV_T0000000000.wav", "RIFF")    # 模型自带的示例音频
    _write(weights, "README.md", "x")

    assert stage.cmd_engine(repo, res, False, weights) == 0

    models = res / "engine" / "models"
    assert sorted(p.relative_to(models).as_posix() for p in stage._iter_files(models)) == [
        "asr/zipformer/bpe.model", "asr/zipformer/encoder.int8.onnx", "asr/zipformer/tokens.txt",
        "vad/silero_vad.onnx"]
    out = capsys.readouterr().out
    assert "4 个权重文件" in out and "没带 3 个非权重文件" in out


def test_engine_dereferences_model_links_so_the_package_is_self_contained(stage, tmp_path):
    """权重目录拿软链备的（指向共享的权重仓）：按内容拷，包里不留指向构建机的链。"""
    _require_symlinks(tmp_path)
    repo, res = _make_repo(tmp_path), tmp_path / "res"
    shared, weights = tmp_path / "shared", tmp_path / "weights"
    _write(shared, "eres2net.onnx", "w")
    (weights / "speaker-embed").mkdir(parents=True)
    (weights / "speaker-embed" / "eres2net.onnx").symlink_to(shared / "eres2net.onnx")

    assert stage.cmd_engine(repo, res, False, weights) == 0

    shipped = res / "engine" / "models" / "speaker-embed" / "eres2net.onnx"
    assert shipped.is_file() and not shipped.is_symlink() and shipped.read_text() == "w"


def test_config_local_state_rules_only_apply_at_config_top(stage, tmp_path):
    """子目录里同名文件不是本机状态（如 config/templates/ 下的模板），不能误伤。"""
    repo, res = _make_repo(tmp_path), tmp_path / "res"
    _write(repo, "config/templates/modules.json", "{}\n")

    assert stage.cmd_engine(repo, res, False) == 0

    assert (res / "engine" / "config" / "templates" / "modules.json").is_file()
    assert not (res / "engine" / "config" / "modules.json").exists()


# ──────────────────── deps-filter ────────────────────


def test_deps_filter_applies_the_slim_table(stage, tmp_path):
    reqs = tmp_path / "reqs.txt"
    reqs.write_text(
        "# resolved\n"
        "torch==2.5.1\n"
        "silero-vad==5.1.2\n"
        "numpy==2.1.0\n"
        "sherpa-onnx==1.10.30\n"
        "aiohttp==3.10.5\n"
        "    # via lark-oapi\n",
        encoding="utf-8",
    )
    out = tmp_path / "reqs.filtered.txt"

    assert stage.cmd_deps_filter(reqs, out) == 0

    lines = out.read_text(encoding="utf-8").splitlines()
    assert "numpy==2.1.0" in lines and "sherpa-onnx==1.10.30" in lines and "aiohttp==3.10.5" in lines
    assert not any(line.startswith(("torch==", "silero-vad==")) for line in lines)


# ──────────────────── templates：语音骨架清凭据 ────────────────────


@pytest.mark.parametrize("live_voice", [True, False], ids=["本机活配置在", "云端干净checkout只有example"])
def test_voice_template_is_scrubbed_whichever_source(stage, tmp_path, live_voice):
    repo, res = _make_repo(tmp_path, live_voice=live_voice), tmp_path / "res"
    # 上次的模板目录里有残留实例骨架：必须清空
    _write(res, "apps-template/beta/config/app.yaml", "x: 1\n")

    assert stage.cmd_templates(repo, res) == 0

    tpl = res / "config-template" / "voice_sense.yaml"
    raw = tpl.read_text(encoding="utf-8")
    for leaked in ("real-", "example-", "legacy-", "10.0.0.9", "iid-"):
        assert leaked not in raw, f"语音骨架带着 {leaked}"
    wv = yaml.safe_load(raw)["web_voice"]
    assert wv["default_instance"] == "" and yaml.safe_load(raw)["default_instance"] == ""
    assert wv["stream_asr"] == {"provider": "iflytek_rtasr", "app_id": "", "api_key": "", "api_secret": ""}
    assert wv["doubao"] == {"app_id": "", "access_token": ""}      # 旧全局兜底字段同样按凭据清
    assert wv["voxcpm"] == {"url": "", "api_key": "", "voice": "cs_lora_refmix"}
    assert wv["barge_sensitivity"] == "mid"                          # 出厂默认原样保留
    assert tpl.is_file() and (res / "apps-template").is_dir()
    assert list((res / "apps-template").iterdir()) == [], "apps-template 必须置空（出厂预置归引擎 seed）"


def test_voice_template_fails_loudly_without_any_source(stage, tmp_path):
    repo, res = _make_repo(tmp_path, live_voice=False), tmp_path / "res"
    (repo / "config" / "voice_sense.example.yaml").unlink()

    assert stage.cmd_templates(repo, res) == 1
    assert not (res / "config-template" / "voice_sense.yaml").exists()


# ──────────────────── version ────────────────────


def test_version_reads_tauri_conf_by_default(stage, tmp_path):
    res = tmp_path / "res"
    expected = json.loads((REPO / "mac-app" / "tauri.conf.json").read_text(encoding="utf-8"))["version"]

    assert stage.cmd_version(res, None) == 0
    assert (res / "VERSION").read_text(encoding="utf-8") == expected
    assert stage.cmd_version(res, "1.2.3") == 0
    assert (res / "VERSION").read_text(encoding="utf-8") == "1.2.3"


# ──────────────────── scrub / residue：清洗表单点真 ────────────────────


def test_identity_table_is_same_length_replacement(stage):
    """同长度置换对 pyc/Mach-O 字符串表才安全——表本身必须守这条。"""
    for old, new in stage.identity_scrub():
        assert len(old) == len(new) and old != new


def test_scrub_replaces_and_residue_catches(stage, tmp_path):
    old, new = stage.identity_scrub()[0]
    target = tmp_path / "deep" / "nested" / "blob.bin"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"prefix-" + old + b"-middle-" + old + b"-suffix")

    assert stage.cmd_residue([tmp_path]) == 1, "清洗前必须报残留"

    assert stage.cmd_scrub([tmp_path]) == 0
    assert stage.cmd_residue([tmp_path]) == 0
    assert target.read_bytes() == b"prefix-" + new + b"-middle-" + new + b"-suffix"


def test_residue_report_never_echoes_the_identity(stage, tmp_path, capsys):
    old, _new = stage.identity_scrub()[-1]
    (tmp_path / "x.bin").write_bytes(b"xx" + old + b"yy")

    assert stage.cmd_residue([tmp_path / "x.bin"]) == 1
    err = capsys.readouterr().err
    assert old.decode() not in err and "x.bin" in err
    assert "命中规则 #" in err, "按规则序号报，别打码回显"
    for rule_old, _new in stage.identity_scrub():                     # 任何一条规则的任何一部分都不该出现
        assert rule_old.decode("utf-8", "replace")[:1] + "***" not in err


def test_scrub_handles_uppercase_and_utf16_forms(stage, tmp_path):
    """Windows 二进制里的路径有全大写、也有按 UTF-16 存的——UTF-8 小写形态扫不到它们。"""
    upper_old, upper_new = stage.load_identity()[2]
    utf16_old, utf16_new = stage.identity_scrub()[len(stage.load_identity())]    # 第一条规则的 UTF-16LE 形态
    assert b"\x00" in utf16_old and len(utf16_old) == 2 * len(stage.load_identity()[0][0])
    blob = tmp_path / "blob.bin"
    blob.write_bytes(b"<" + upper_old + b">" + utf16_old)

    assert stage.cmd_residue([blob]) == 1
    assert stage.cmd_scrub([blob]) == 0
    assert blob.read_bytes() == b"<" + upper_new + b">" + utf16_new
    assert stage.cmd_residue([blob]) == 0


def test_scrub_and_residue_refuse_a_path_that_does_not_exist(stage, tmp_path, capsys):
    """路径不存在 ≠ 没东西可扫：上一步没产出（或路径写错）时，「零残留」只是没看见。"""
    ghost = tmp_path / "not-built-yet"
    assert stage.cmd_scrub([ghost]) == 1
    assert "要清洗的路径不存在" in capsys.readouterr().err
    assert stage.cmd_residue([ghost]) == 1
    assert "要扫描的路径不存在" in capsys.readouterr().err
    (tmp_path / "empty").mkdir()
    assert stage.cmd_residue([tmp_path / "empty"]) == 1
    assert "一个文件都没扫到" in capsys.readouterr().err


def test_residue_fails_when_a_file_cannot_be_read(stage, tmp_path, monkeypatch, capsys):
    (tmp_path / "a.bin").write_bytes(b"ok")
    (tmp_path / "b.bin").write_bytes(b"xx")
    real = Path.read_bytes

    def broken(self):
        if self.name == "b.bin":
            raise PermissionError(13, "Permission denied")
        return real(self)
    monkeypatch.setattr(Path, "read_bytes", broken)

    assert stage.cmd_residue([tmp_path]) == 1
    err = capsys.readouterr().err
    assert "读不了、没扫到: " in err and "b.bin" in err
    assert stage.cmd_scrub([tmp_path]) == 1                         # 清洗同理：读不了的等于没清洗
    assert "没清洗成" in capsys.readouterr().err


def test_residue_scans_symlink_targets_and_check_flags_links_pointing_outside(stage, clean, tmp_path, capsys):
    """软链本身存的就是一段路径文本：指向构建机的链接既是残留、到用户机器上也是断链。
    指向包内的相对链接是正常的（.app / runtime 里有一堆），不能误伤。"""
    _require_symlinks(tmp_path)
    repo, res = clean
    old, _new = stage.load_identity()[0]
    (res / "runtime").mkdir()
    (res / "runtime" / "lib.dylib").write_bytes(b"MZ")
    leak = res / "runtime" / "lib.1.dylib"
    leak.symlink_to(Path("/Users") / old.decode() / "real/lib.dylib")

    assert stage.cmd_residue([res]) == 1
    assert "命中规则 #" in capsys.readouterr().err
    err = _check_fails(stage, capsys, repo, res)
    assert "清洗残留（构建机身份还在）: runtime/lib.1.dylib" in err
    assert "软链指向包外" in err and "runtime/lib.1.dylib" in err

    leak.unlink()
    inside = res / "runtime" / "lib.1.dylib"
    inside.symlink_to("lib.dylib")
    assert stage.cmd_residue([res]) == 0
    assert stage.cmd_check(repo, res) == 0


# ──────────────────── check：出机安检 ────────────────────


@pytest.fixture
def clean(stage, tmp_path, monkeypatch):
    """一份能通过安检的备料目录；git 闸默认判「没有忽略文件」。"""
    repo, res = _make_repo(tmp_path), tmp_path / "res"
    _stage_all(stage, repo, res)
    monkeypatch.setattr(stage, "_git_ignored", lambda repo, rels: ([], None))
    return repo, res


def _check_fails(stage, capsys, *args) -> str:
    code = stage.cmd_check(*args)
    assert code == 1
    return capsys.readouterr().err


def test_check_passes_on_a_clean_staging(stage, clean, capsys):
    assert stage.cmd_check(*clean) == 0
    assert "出机安检通过" in capsys.readouterr().out


def test_check_flags_git_ignored_files_unless_deliberately_shipped(stage, clean, monkeypatch, capsys):
    repo, res = clean
    monkeypatch.setattr(stage, "_git_ignored", lambda repo, rels: (
        ["models/vad/silero.onnx", "interfaces/web/voice-panel/index.html"], None))
    assert stage.cmd_check(repo, res) == 0          # 刻意带的两个前缀：放行

    monkeypatch.setattr(stage, "_git_ignored", lambda repo, rels: (["gateway/private_token.json"], None))
    err = _check_fails(stage, capsys, repo, res)
    assert "本机私货进了包" in err and "gateway/private_token.json" in err


def test_check_flags_config_local_state_even_without_git(stage, clean, capsys):
    """git 不可用时（②跳过）这条还在兜底。"""
    repo, res = clean
    _write(res, "engine/config/modules.json", "[]\n")
    _write(res, "engine/config/local.yaml", "x: 1\n")

    err = _check_fails(stage, capsys, repo, res)
    assert "config/ 带了本机状态或凭据面: modules.json" in err
    assert "config/ 带了本机状态或凭据面: local.yaml" in err


def test_check_flags_credentials_left_in_voice_template(stage, clean, capsys):
    repo, res = clean
    _write(res, "config-template/voice_sense.yaml",
           "web_voice:\n  stream_asr:\n    api_key: leaked\n  default_instance: iid-1\n")

    err = _check_fails(stage, capsys, repo, res)
    assert "web_voice.stream_asr.api_key" in err and "web_voice.default_instance" in err


def test_check_flags_identity_residue_anywhere_in_resources(stage, clean, capsys):
    repo, res = clean
    old, _new = stage.identity_scrub()[0]
    (res / "runtime").mkdir()
    (res / "runtime" / "lib.bin").write_bytes(old)

    assert "清洗残留" in _check_fails(stage, capsys, repo, res)


def test_check_flags_non_weight_files_in_models(stage, clean, capsys):
    repo, res = clean
    _write(res, "engine/models/vad/silero_vad.onnx", "w")
    _write(res, "engine/models/kws.tar.bz2", "Not Found")

    err = _check_fails(stage, capsys, repo, res)
    assert "白名单之外的文件" in err and "engine/models/kws.tar.bz2" in err


def test_check_flags_bytecode_caches_written_into_the_staging_dir(stage, clean, capsys):
    """deps/ 与 engine/ 只放源码。2026-12-10 的本机产物里留了 74 个带构建机身份的缓存
    文件——备料中途有解释器带着它们跑过、没关字节码缓存，当时没有闸拦。"""
    repo, res = clean
    _write(res, "engine/gateway/__pycache__/main.cpython-312.pyc", "")
    _write(res, "deps/yaml/__pycache__/scanner.cpython-312.pyc", "")
    (res / "runtime").mkdir()
    _write(res, "runtime/python/lib/__pycache__/os.cpython-312.pyc", "")   # 解释器自带的：不在此列

    err = _check_fails(stage, capsys, repo, res)
    assert "落盘缓存进了备料目录" in err
    assert "engine/gateway/__pycache__/main.cpython-312.pyc" in err
    assert "deps/yaml/__pycache__/scanner.cpython-312.pyc" in err
    assert "runtime/" not in err.split("落盘缓存")[1].split("\n")[0]


def test_check_flags_missing_factory_file_and_missing_interpreter(stage, clean, capsys):
    repo, res = clean
    (res / "VERSION").unlink()

    err = _check_fails(stage, capsys, repo, res, res / "runtime" / "python" / "python.exe")
    assert "缺出厂必备文件: VERSION" in err and "自带解释器不在" in err


def test_git_ignored_uses_real_gitignore_rules(stage):
    """对真实仓库只读核对：活配置/权重被判忽略，入库文件不判。"""
    if shutil.which("git") is None:
        pytest.skip("git 不在")
    ignored, note = stage._git_ignored(REPO, [
        "config/voice_sense.yaml", "gateway/main.py",
        "models/vad/silero_vad.onnx", "mac-app/packaging/stage_common.py",
    ])
    assert note is None
    assert ignored == ["config/voice_sense.yaml", "models/vad/silero_vad.onnx"]


# ──────────────────── 出厂基线：云端包 == 本机包 ────────────────────


def test_voice_template_drift_counts_value_changes_and_engine_read_keys_only(stage, tmp_path):
    live = {"web_voice": {"barge_sensitivity": "mid", "forward_min_s": 12.0, "app_id": "k",
                          "stream_asr": {"provider": "iflytek_rtasr", "pace_mode": "enforce", "app_id": "k"}}}
    tracked = {"web_voice": {"barge_sensitivity": "high", "app_id": "",
                             "stream_asr": {"provider": "", "app_id": ""}}}
    (tmp_path / "config").mkdir()
    for name, data in (("voice_sense.yaml", live), ("voice_sense.example.yaml", tracked)):
        (tmp_path / "config" / name).write_text(yaml.safe_dump(data), encoding="utf-8")
    # 引擎源码里只读 pace_mode：forward_min_s 是本机闲置键，不算 example 落后
    _write(tmp_path, "engine/infrastructure/perception/x.py", 'mode = cfg.get("pace_mode")\n')

    drift = stage.voice_template_drift(tmp_path, tmp_path / "engine")

    assert sum("barge_sensitivity" in d for d in drift) == 1
    assert sum("stream_asr.provider" in d for d in drift) == 1
    assert sum("stream_asr.pace_mode" in d for d in drift) == 1
    assert len(drift) == 3                                     # forward_min_s / 清过的 app_id 都不报


def test_voice_template_drift_quiet_when_only_one_side_exists(stage, tmp_path):
    (tmp_path / "config").mkdir()
    _write(tmp_path, "config/voice_sense.example.yaml", "web_voice: {}\n")
    assert stage.voice_template_drift(tmp_path, tmp_path) == []   # 云端干净 checkout：无从比较


# ──────────────────── 两条产线不许走岔 ────────────────────


@pytest.mark.parametrize("script", ["package-local.sh", "package-windows.sh"])
def test_packaging_scripts_delegate_to_the_shared_module(stage, script):
    text = (REPO / "mac-app" / script).read_text(encoding="utf-8")
    for step in ("deps-filter", "deps-site", "engine", "templates", "version", "scrub", "verify", "check"):
        assert step in text, f"{script} 没走公共步骤 {step}"
    # deps-site 紧跟依赖安装（deps 从零装，钩子每轮都要重新放）、赶在自检之前
    # （verify 发现 deps 没登记会直接判失败）。比的是「真正调用那一行」的位置：
    # 脚本开头的大段注释里也提这些名字，按子串找会找串。

    def called_at(step: str) -> int:
        m = re.search(rf'(?:\$STAGE"|\bstage) {re.escape(step)}(?![\w-])', text)
        assert m, f"{script} 里没有真正调用 {step} 的那一行"
        return m.start()

    assert called_at("deps-filter") < called_at("deps-site") < called_at("verify")
    assert text.index("--target") < called_at("deps-site")
    # 清洗表只住模块一处，而且值不入库；脚本里再出现构建机身份 = 又有人把表抄回脚本
    for old, _new in stage.load_identity(PACKAGING_DIR / "identity.local.txt"):
        assert old.decode("utf-8", "replace") not in text


def test_build_script_scrubs_and_gates_the_finished_app():
    text = (REPO / "mac-app" / "build.sh").read_text(encoding="utf-8")
    assert "stage_common.py scrub" in text and "stage_common.py residue" in text


def test_critical_imports_never_name_packages_the_pipelines_do_not_ship(stage):
    """自检点名的包必须属于产线真装的两档（核心 + capabilities）或其传递依赖——
    点名 documents 档的包会让每条产线都红（只有业务包用，不随基础包出）。"""
    pyproject = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    project = pyproject["project"]
    extras = project["optional-dependencies"]

    def norm(dep: str) -> str:
        return dep.lower().replace("_", "-").split(";")[0].strip()

    shipped = {norm(d) for d in project["dependencies"] + extras["capabilities"]}
    not_shipped = {norm(d) for d in extras["documents"] + extras["dev"]} - shipped

    for dist_name, _mod in stage.CRITICAL_IMPORTS:
        assert norm(dist_name) not in not_shipped, f"{dist_name} 不随基础包出，不该点名"


def test_factory_must_have_engine_files_are_tracked(stage):
    """必备清单里点名 engine/ 下的文件必须入库——点名一个 gitignore 的文件，云端出包永远红。"""
    if shutil.which("git") is None:
        pytest.skip("git 不在")
    for rel in stage.FACTORY_MUST_HAVE:
        if rel.startswith("engine/"):
            r = subprocess.run(["git", "-C", str(REPO), "ls-files", "--error-unmatch", rel[len("engine/"):]],
                               capture_output=True, check=False)
            assert r.returncode == 0, f"{rel} 没入库"


def test_exclude_dir_names_miss_no_runtime_dir_in_the_repo(stage):
    """排除名单按目录名在任何层级生效——仓库里不许有同名却要出厂的目录。"""
    prune = {"node_modules", "__pycache__", ".venv", ".git"}
    hit = []
    for top in stage.ENGINE_TOPS + ("scripts",):
        for dirpath, dirnames, _files in os.walk(REPO / top):
            for name in list(dirnames):
                if name in prune:
                    dirnames.remove(name)
                elif name in stage.EXCLUDE_DIR_NAMES:
                    hit.append(str((Path(dirpath) / name).relative_to(REPO)))
    assert hit == [], f"这些目录会被出包清单误伤: {hit}"


# ──────────────────── verify：备料自检的三条分支 ────────────────────


def _dist(res: Path, name: str, record: str, top_level: str | None = None) -> None:
    d = res / "deps" / f"{name}-1.0.dist-info"
    d.mkdir(parents=True)
    (d / "RECORD").write_text(record, encoding="utf-8")
    if top_level is not None:
        (d / "top_level.txt").write_text(top_level, encoding="utf-8")


def test_dist_toplevels_reads_record_and_top_level(stage, tmp_path):
    res = tmp_path / "res"
    _write(res, "deps/foo.py", "")
    _write(res, "deps/pkg/__init__.py", "")
    _write(res, "deps/pkg/sub.py", "")
    _write(res, "deps/data/model.onnx", "")
    _write(res, "deps/single.py", "")
    _dist(res, "foo", "foo.py,,\npkg/__init__.py,,\npkg/sub.py,,\ndata/model.onnx,,\n"
                      "foo-1.0.dist-info/METADATA,,\n../bin/foo-cli,,\n")

    tops, listed, present = stage._dist_toplevels(res / "deps" / "foo-1.0.dist-info")
    # 登记了 4 个包内文件、全在盘上；包外的 ../bin 与 dist-info 自己的文件不登记
    assert tops == {"foo", "pkg"} and (listed, present) == (4, 4)

    _dist(res, "single", "nothing_here.py,,\n", top_level="single\n")
    assert stage._dist_toplevels(res / "deps" / "single-1.0.dist-info") == ({"single"}, 1, 0)

    _dist(res, "bare", "bare-1.0.dist-info/METADATA,,\n")
    assert stage._dist_toplevels(res / "deps" / "bare-1.0.dist-info") == (set(), 0, 0)


def _fake_res_for_verify(stage: Any, tmp_path: Path, *, syntax_error=False, drop=None, broken_dist=False,
                         site_hook=True) -> Path:
    """一份够跑 verify 的备料目录：引擎一方顶层包 + 关键包都放空壳模块（只验「找得到、
    import 得动」）。drop=拿掉某个关键包；broken_dist=装了个 RECORD 里有、盘上没有的包；
    site_hook=False=deps-site 那一步没跑（deps 里没有启动钩子）。"""
    res = tmp_path / "res"
    for mod in stage.ENGINE_PACKAGES:
        _write(res, f"engine/{mod}/__init__.py", "")
    for _dist_name, mod in stage.CRITICAL_IMPORTS:
        if mod != drop:
            _write(res, f"deps/{mod}/__init__.py", "")
    _dist(res, "foo", "foo.py,,\nfoo-1.0.dist-info/METADATA,,\n")
    _write(res, "deps/foo.py", "")
    if broken_dist:
        _dist(res, "bar", "bar.py,,\nbar-1.0.dist-info/METADATA,,\n")   # 没有 bar.py
    if syntax_error:
        _write(res, "engine/gateway/broken.py", "def (:\n")
    if site_hook:
        assert stage.cmd_deps_site(res) == 0
    return res


def _run_verify(res: Path) -> tuple[int, str]:
    """在隔离的解释器里跑 verify（-I：不带本机 site-packages / 环境变量）——备料目录里
    有什么就只能 import 什么，不会被测试环境自己的依赖顶上。"""
    code = (
        "import importlib.util, sys\n"
        "spec = importlib.util.spec_from_file_location('dl_stage_common', sys.argv[1])\n"
        "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
        "sys.exit(m.main(['verify', '--res', sys.argv[2]]))\n"
    )
    # -B：隔离模式（-I）会忽略 PYTHONDONTWRITEBYTECODE，不给这个开关就会在源码目录留下 __pycache__
    r = subprocess.run([sys.executable, "-I", "-B", "-c", code,
                        str(REPO / "mac-app" / "packaging" / "stage_common.py"), str(res)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
                       check=False)
    return r.returncode, r.stdout + r.stderr


def test_verify_passes_when_everything_imports(stage, tmp_path):
    rc, out = _run_verify(_fake_res_for_verify(stage, tmp_path))
    assert rc == 0, out
    assert "备料自检通过" in out


def test_verify_flags_engine_code_that_does_not_compile(stage, tmp_path):
    rc, out = _run_verify(_fake_res_for_verify(stage, tmp_path, syntax_error=True))
    assert rc == 1 and "引擎代码编译失败 gateway/broken.py" in out


def test_verify_flags_an_installed_package_whose_files_are_missing(stage, tmp_path):
    rc, out = _run_verify(_fake_res_for_verify(stage, tmp_path, broken_dist=True))
    assert rc == 1 and "装了但文件一个都不在盘上（包装坏了/装错位置）: bar-1.0.dist-info" in out


def test_verify_names_a_dist_whose_declared_top_level_module_is_missing(stage, tmp_path):
    """文件在盘上、top_level.txt 点名的模块却不在（装了一半 / 元数据与内容对不上）。"""
    res = _fake_res_for_verify(stage, tmp_path)
    _dist(res, "stray", "stray_data/model.bin,,\n", top_level="stray\n")   # 没有 stray.py / stray/
    _write(res, "deps/stray_data/model.bin", "")

    rc, out = _run_verify(res)
    assert rc == 1 and "装了却找不到顶层模块（包装坏了/装错位置）: stray-1.0.dist-info" in out


def test_verify_ignores_packages_the_interpreter_itself_has_installed(stage, tmp_path):
    """跑自检的解释器自己装过 numpy（本机开发环境就是这样）：包里缺了 numpy 也必须
    报出来——解释器自带的 site-packages 不能顶替包里的依赖。"""
    res = _fake_res_for_verify(stage, tmp_path, drop="numpy")

    rc, out = _run_verify(res)
    assert rc == 1 and "import 失败 numpy（numpy）" in out


def test_verify_refuses_an_incomplete_staging_dir(stage, tmp_path, capsys):
    assert stage.cmd_verify(tmp_path / "nope") == 1
    assert "备料目录不完整" in capsys.readouterr().err


def test_drop_site_packages_also_drops_pth_injected_subdirs(stage, monkeypatch, tmp_path):
    """site 的 .pth 会把 site-packages 的子目录挂上查找路径（pywin32.pth 挂的
    win32/、win32/lib/ 就是）——只摘 site 目录本身的话，那些子目录里的真依赖会
    顶替包里缺的/坏的（2026-12-13 云端实证：runner 装着真 pywin32，verify 的
    「win32api 可达」验的是 runner 的，不是包里的）。"""
    import site as site_mod

    fake_sp = tmp_path / "site-packages"
    injected = fake_sp / "win32like"
    injected.mkdir(parents=True)
    for entry in (str(fake_sp), str(injected)):
        monkeypatch.syspath_prepend(entry)      # 摆成「启动时 site 已经挂上」的样子
    monkeypatch.setattr(site_mod, "getsitepackages", lambda: [str(fake_sp)])
    monkeypatch.setattr(site_mod, "ENABLE_USER_SITE", False)

    dropped = stage._drop_site_packages()

    assert dropped == 2, "site 目录和它 .pth 注进来的子目录都要摘掉"
    assert str(fake_sp) not in sys.path and str(injected) not in sys.path


# ──────────────────── 原生扩展（.pyd/.so）逐个核对 ────────────────────
# 顶层模块核对（③）看不见这一层：Windows 上 pycryptodome 的报错就出在子模块
# （Crypto.Util._cpuid_c），顶层 Crypto 一直是好的。两个半边：RECORD 登记的
# 原生文件必须真在盘上（装坏/截断）；盘上的必须按模块路径定位得到（摆错位置）。


def _ext_suffix() -> str:
    import importlib.machinery

    return importlib.machinery.EXTENSION_SUFFIXES[0]


def test_verify_passes_with_well_placed_native_extensions(stage, tmp_path):
    """Crypto 形状的包：原生扩展在包层级里（包内层不做可达性核对——find_spec 会
    import 父包，pyobjc/sherpa_onnx 那些真实摆法会误伤）→ 通过。"""
    res = _fake_res_for_verify(stage, tmp_path)
    _write(res, "deps/cryptopkg/__init__.py", "")
    _write(res, "deps/cryptopkg/Util/__init__.py", "")
    _write(res, f"deps/cryptopkg/Util/_cpuid_c{_ext_suffix()}", "fake native bytes")

    rc, out = _run_verify(res)
    assert rc == 0, out
    assert "原生扩展 1 个核对通过" in out


def test_verify_flags_a_root_level_native_extension_nobody_can_reach(stage, tmp_path):
    """「根层」的原生扩展（所在目录不是包、也不在查找路径上）→ 红：这些模块永远
    加载不了。报错里带文件相对路径，一眼看到该修哪。"""
    res = _fake_res_for_verify(stage, tmp_path)
    _write(res, f"deps/lostpkg/_hidden{_ext_suffix()}", "fake")   # lostpkg 不是包：
    # deps 根上没有 _hidden.*，lostpkg 又没有 .pth 挂进来 → 定位不到

    rc, out = _run_verify(res)
    assert rc == 1, out
    assert "原生扩展定位不到（1/1）" in out
    assert f"_hidden <- lostpkg/_hidden{_ext_suffix()}" in out


def test_verify_passes_a_pth_attached_root_of_native_extensions(stage, tmp_path):
    """pywin32 形状：win32/ 不是包，靠 .pth 挂进查找路径——挂上了就可达，不误伤
    （deps 里的 .pth 由 deps-site 的启动钩子在本轮自检里生效）。"""
    res = _fake_res_for_verify(stage, tmp_path)
    _write(res, f"deps/win32/win32api{_ext_suffix()}", "fake")
    _write(res, "deps/zz-test.pth", "win32\n")           # .pth 一行一个目录，相对 deps

    rc, out = _run_verify(res)
    assert rc == 0, out


def test_verify_flags_a_native_root_that_no_pth_attached(stage, tmp_path):
    """同一摆法、.pth 没了：win32/ 不在查找路径上，那些原生模块永远加载不了——
    必须红。这正是 2026-12-12 云端「import 缺 pywintypes」的家族：顶层包都在，
    靠 .pth 挂的目录不可达。"""
    res = _fake_res_for_verify(stage, tmp_path)          # deps 已按 site 目录登记，里面没有 .pth
    _write(res, f"deps/win32/win32api{_ext_suffix()}", "fake")

    rc, out = _run_verify(res)
    assert rc == 1, out
    assert f"win32api <- win32/win32api{_ext_suffix()}" in out


def test_verify_flags_a_record_claimed_native_file_that_is_missing(stage, tmp_path):
    """RECORD 登记了原生扩展、盘上没有（装了一半/截断）→ 红。顶层核对看不见它：
    顶层 .py 都在，包照样「找得到」。"""
    res = _fake_res_for_verify(stage, tmp_path)
    _write(res, "deps/partialpkg/__init__.py", "")
    _dist(res, "partial", f"partialpkg/__init__.py,,\n"
                          f"partialpkg/_core{_ext_suffix()},,\n"
                          f"partial-1.0.dist-info/METADATA,,\n")

    rc, out = _run_verify(res)
    assert rc == 1, out
    assert f"RECORD 登记的原生扩展不在盘上（1 个）: partial-1.0.dist-info: partialpkg/_core{_ext_suffix()}" in out


def test_native_module_name_walks_package_dirs_but_treats_path_roots_as_roots(stage, tmp_path):
    """pywin32 形状：win32/ 不是包（没有 __init__.py），是 .pth 挂的 sys.path 根——
    它下面的扩展按顶层模块名算，不能拼成 win32.win32api 这种不存在的路径。"""
    res = tmp_path / "res"
    _write(res, f"deps/win32/win32api{_ext_suffix()}", "fake")
    _write(res, "deps/realpkg/__init__.py", "")
    _write(res, "deps/realpkg/sub/__init__.py", "")
    _write(res, f"deps/realpkg/sub/_thing{_ext_suffix()}", "fake")

    assert stage._native_module_name(res / "deps" / f"win32/win32api{_ext_suffix()}",
                                     res / "deps") == "win32api"
    assert stage._native_module_name(res / "deps" / f"realpkg/sub/_thing{_ext_suffix()}",
                                     res / "deps") == "realpkg.sub._thing"
    # __init__ 本体不当扩展算
    assert stage._native_module_name(res / "deps" / f"realpkg/__init__{_ext_suffix()}",
                                     res / "deps") is None


# ──────────────────── deps 是 site 目录：.pth 要生效 ────────────────────
# 包里的依赖装在 deps/ 一个目录、靠 PYTHONPATH 指给解释器——PYTHONPATH 上的目录不处理
# .pth。Windows 上的 pywin32 全靠 .pth 才能用，不补这一下，mcp 一导入就报缺 pywintypes
# （2026-12-12 云端出包实锤）。deps-site 步骤放进 deps 的启动钩子补的就是这一下。


def _hide_pkg_behind_a_pth(res: Path, mod: str) -> None:
    """把 deps/{mod} 挪进子目录，由 deps/zz.pth 把子目录挂上查找路径——这个包从此
    只能经 .pth 找到（同 pywin32 的形状：包文件都在盘上，不走 .pth 就是导入不了）。"""
    (res / "deps" / "lib_extra").mkdir(parents=True, exist_ok=True)
    shutil.move(str(res / "deps" / mod), str(res / "deps" / "lib_extra" / mod))
    (res / "deps" / "zz_extra.pth").write_text("lib_extra\n", encoding="utf-8")


def test_deps_site_puts_the_startup_hook_into_deps(stage, tmp_path, capsys):
    res = tmp_path / "res"
    (res / "deps").mkdir(parents=True)
    assert stage.cmd_deps_site(res) == 0
    # 源文件原样拷进去：钩子只有一份，改就改源文件那一份
    assert (res / "deps" / "sitecustomize.py").read_bytes() \
        == (PACKAGING_DIR / "deps_sitecustomize.py").read_bytes()
    # 依赖还没装：点名「先装依赖」，不凭空造出一个空的 deps 让后面以为装过了
    missing = tmp_path / "not-yet"
    assert stage.cmd_deps_site(missing) == 1 and not (missing / "deps").exists()
    assert "deps 目录不在" in capsys.readouterr().err


def test_verify_names_a_deps_dir_that_is_not_a_site_dir(stage, tmp_path):
    """deps-site 那一步没跑：自检当场点名缺什么，而不是留到 import 失败时报一句
    看不出所以然的「No module named …」。"""
    res = _fake_res_for_verify(stage, tmp_path, site_hook=False)
    rc, out = _run_verify(res)
    assert rc == 1 and "deps 没按 site 目录登记：缺 sitecustomize.py（deps-site 这一步没跑）" in out


def test_verify_does_not_cry_wolf_over_a_dependency_alias_package(stage, tmp_path):
    """只声明依赖、自己不带文件的包（pypiwin32：pyttsx3 在 Windows 上带进来的旧式别名）
    是正常形状——不进 ⚠️（每轮出包都亮一次的警告，久了就没人看了）。连依赖声明都没有
    的，才提示「无从核对」。两种都不算失败：没有可核对的模块，不等于有模块找不到。"""
    res = _fake_res_for_verify(stage, tmp_path)
    alias = res / "deps" / "pypiwin32-223.dist-info"
    alias.mkdir()
    (alias / "RECORD").write_text("pypiwin32-223.dist-info/METADATA,,\n", encoding="utf-8")
    (alias / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: pypiwin32\nRequires-Dist: pywin32\n", encoding="utf-8")
    _dist(res, "mystery", "mystery-1.0.dist-info/METADATA,,\n")     # 没文件，也没写依赖谁

    rc, out = _run_verify(res)
    assert rc == 0, out
    assert "1 个包只声明依赖、自己不带文件（无需核对）: pypiwin32-223.dist-info" in out
    assert "⚠️ 1 个包的 RECORD 没登记任何包内文件、无从核对: mystery-1.0.dist-info" in out


def test_verify_goes_through_the_startup_hook_so_pth_takes_effect(stage, tmp_path):
    """关键包只能经 .pth 找到：自检必须靠「启动钩子那一条路」把它验成能导入——只把
    deps 塞进查找路径不算验过（2026-12-12 的坏包就是这么漏过去的：文件都在盘上）。"""
    res = _fake_res_for_verify(stage, tmp_path)
    _hide_pkg_behind_a_pth(res, "mcp")
    rc, out = _run_verify(res)
    assert rc == 0, out
    (res / "deps" / "sitecustomize.py").unlink()
    rc, out = _run_verify(res)
    assert rc == 1 and "import 失败 mcp（mcp）" in out


def test_bundled_interpreter_registers_deps_as_a_site_dir_at_startup(stage, tmp_path):
    """按壳拉引擎的原样起一个**真**解释器（PYTHONPATH=deps、-s -P）：deps 里有启动钩子
    时 .pth 生效，没有时不生效——后者就是那个坏包，前者是修好的样子。"""
    res = tmp_path / "res"
    _write(res, "deps/lib_extra/via_pth.py", "VALUE = 1\n")
    _write(res, "deps/zz_extra.pth", "lib_extra\n")
    probe = "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('via_pth') else 1)"
    env = {**os.environ, "PYTHONPATH": str(res / "deps"), "PYTHONDONTWRITEBYTECODE": "1"}

    def launches_with_pth_active() -> bool:
        r = subprocess.run([sys.executable, "-s", "-P", "-c", probe], env=env,
                           capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=120, check=False)
        assert r.returncode in (0, 1), r.stderr
        return r.returncode == 0

    # 对照：没有钩子时 .pth 确实不生效。这条不成立，后面的「生效」就证明不了是钩子的功劳
    assert not launches_with_pth_active()
    assert stage.cmd_deps_site(res) == 0
    assert launches_with_pth_active()


def test_shell_launch_recipe_is_what_the_startup_hook_relies_on():
    """启动钩子靠两件事成立：壳把 deps 放进 PYTHONPATH；解释器启动照常走 site（不带
    -S / -E / -I——带了，PYTHONPATH 或 sitecustomize 就被忽略了，deps 的 .pth 静默失效，
    又是一个装不出来的包）。壳哪天改拉法，在这里当场拦下。"""
    src = (REPO / "mac-app" / "src" / "main.rs").read_text(encoding="utf-8")
    spawn = src[src.index("fn spawn_engine("):]
    spawn = spawn[: spawn.index("\n}\n")]
    assert 'res_dir.join("deps")' in spawn and '.env("PYTHONPATH"' in spawn
    assert '"-s", "-P"' in spawn
    for flag in ('"-S"', '"-E"', '"-I"'):
        assert flag not in spawn, f"壳拉引擎带了 {flag}：deps 的启动钩子会失效"


# ──────────────────── 身份表：值不入库，机制才入库 ────────────────────
# 这个模块和三个产线脚本都会推到公开仓，表里却是构建机的真名和地址——所以值只住
# 本机的 identity.local.txt（gitignore），源码里连一张内置的表都不许有。


def _without_table(tmp_path):
    """一个不存在的身份表路径（= 云端 checkout、新机器的样子）。"""
    return tmp_path / "no-such" / "identity.local.txt"


def test_scrub_refuses_to_run_without_an_identity_table(stage, tmp_path, capsys):
    """「没表」不能当成「没东西可洗」：没有身份表，出机清洗必须停——否则换台机器
    出包，产物带着那台机器的家目录照样「清洗成功」。"""
    old = stage.load_identity()[0][0]
    blob = tmp_path / "blob.bin"
    blob.write_bytes(b"/Users/" + old + b"/x")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(stage, "IDENTITY_FILE", _without_table(tmp_path))
        assert stage.cmd_scrub([blob]) == 1
    assert blob.read_bytes() == b"/Users/" + old + b"/x", "没洗成就不许动文件"
    err = capsys.readouterr().err
    assert "identity.local.txt" in err and "identity.example.txt" in err


def test_residue_and_check_without_a_table_say_which_rules_were_skipped(stage, clean, tmp_path, capsys):
    """扫描不因为没表而失败（云端就是这样），但必须说清楚「构建机身份」这一类没查。"""
    repo, res = clean
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(stage, "IDENTITY_FILE", _without_table(tmp_path))
        assert stage.cmd_residue([res]) == 0
        assert stage.cmd_check(repo, res) == 0
    assert capsys.readouterr().out.count("没有身份表") == 2


@pytest.mark.parametrize("bad, reason", [
    ("alice\tbob", "不等"),                       # 5 对 3 字节
    ("abc\t张", "UTF-16"),                         # 字节数相等（3 对 3），UTF-16 长度不等
    ("alice\talice", "相同"),
    ("alice\taaaaa\nAlice\tAaaaa\nAlice\tbbbbb", "重复"),
    ("alice aaaaa", "两栏"),
    ("alice", "两栏"),
])
def test_identity_file_problems_name_the_line_and_never_echo_the_content(stage, tmp_path, capsys, bad, reason):
    """表本身有问题（不等长/重复/格式不对）就不能带着跑：清洗会错位，或者等于没洗。
    报错只给行号和原因——终端输出会进云端日志。"""
    path = tmp_path / "identity.local.txt"
    path.write_text("# 表头\n" + bad + "\n", encoding="utf-8")
    with pytest.raises(stage.IdentityTableError) as caught:
        stage.load_identity(path)
    msg = str(caught.value)
    assert reason in msg and "第 " in msg
    for token in bad.replace("\t", " ").split():
        assert token not in msg, "报错不许回显表里的内容"
    # 走命令入口也一样：报错、非零退出，不带着半张表继续
    (tmp_path / "blob.bin").write_bytes(b"alice")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(stage, "IDENTITY_FILE", path)
        assert stage.cmd_residue([tmp_path / "blob.bin"]) == 1
    err = capsys.readouterr().err
    assert reason in err and "alice" not in err


def test_identity_values_live_outside_the_published_sources(stage):
    """会推到公开仓的几个文件里：不许有内置的身份表，不许出现本机的家目录路径。
    身份值只住 identity.local.txt（不入库），模板只放假值。"""
    published = [PACKAGING_DIR / "stage_common.py", PACKAGING_DIR / "identity.example.txt"] + [
        REPO / "mac-app" / name for name in ("build.sh", "package-local.sh", "package-windows.sh")]
    home = str(Path.home()).replace("\\", "/")
    for p in published:
        assert p.is_file(), p
        text = p.read_text(encoding="utf-8").replace("\\", "/")
        assert home not in text, f"{p.name} 里出现了本机家目录路径"
    assert not hasattr(stage, "_IDENTITY_BASE"), "模块里不许再内置身份表（值只住本机文件）"
    # 表的唯一来源是文件：指到不存在的路径就是空表；模板里的示例全是注释，读出来也是空表
    assert stage.identity_scrub(PACKAGING_DIR / "no-such-identity") == ()
    assert stage.load_identity(PACKAGING_DIR / "identity.example.txt") == ()


@pytest.mark.parametrize("must_be_ignored", [
    "mac-app/packaging/identity.local.txt",     # 构建机真名/地址
    "experiments/anything/at/all",              # 本地实验与活钥匙
])
def test_safety_net_paths_are_really_ignored(must_be_ignored):
    """忽略名单写错一个字母，防线就整条失效（2026-12-12 实锤：experiments/ 曾被写成
    eperiments/，注释写着「永不入库」、规则却没生效）。所以直接拿 git 问。"""
    r = subprocess.run(["git", "-C", str(REPO), "check-ignore", "-q", must_be_ignored],
                       check=False, capture_output=True, timeout=60)
    assert r.returncode == 0, f"{must_be_ignored} 没有被 gitignore——会被提交、被推上公开仓"


def test_identity_template_is_not_ignored():
    """入库的是模板：它被忽略的话，别的机器就不知道身份表该怎么写。"""
    r = subprocess.run(["git", "-C", str(REPO), "check-ignore", "-q",
                        "mac-app/packaging/identity.example.txt"], check=False, capture_output=True, timeout=60)
    assert r.returncode == 1


@pytest.mark.skipif(not (PACKAGING_DIR / "identity.local.txt").exists(),
                    reason="本机没有身份表（云端 checkout 就是这样）——这条只管本机出包")
def test_local_identity_table_covers_the_current_login(stage):
    """本机出包靠这张表洗掉家目录：当前登录名的三种大小写都得在表里，少一种，
    那一种写法就洗不掉、留进产物。换机器/改用户名后这张表不会自己跟上。"""
    import getpass

    login = getpass.getuser()
    originals = {old for old, _new in stage.load_identity(PACKAGING_DIR / "identity.local.txt")}
    for form in (login, login.capitalize(), login.upper()):
        assert form.encode("utf-8") in originals, f"本机身份表缺登录名的一种大小写形态（{len(form)} 个字符）"


def test_scrub_allow_missing_is_an_opt_in_that_says_it_scrubbed_nothing(stage, tmp_path, capsys):
    """「没表可以跳过」只能由调用方明确声明（云端产线：构建机没有个人身份）。声明了
    就跳过，但日志里要写明没洗；没声明照旧报错。表在的时候，带不带这个参数都照常洗。"""
    old, new = stage.load_identity()[0]
    blob = tmp_path / "blob.bin"
    blob.write_bytes(b"/Users/" + old + b"/x")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(stage, "IDENTITY_FILE", _without_table(tmp_path))
        assert stage.main(["scrub", "--path", str(blob)]) == 1
        assert blob.read_bytes() == b"/Users/" + old + b"/x"
        capsys.readouterr()
        assert stage.main(["scrub", "--path", str(blob), "--allow-missing"]) == 0
        out = capsys.readouterr().out
        assert "没洗任何东西" in out and "identity.local.txt" in out
        assert blob.read_bytes() == b"/Users/" + old + b"/x"
    assert stage.main(["scrub", "--path", str(blob), "--allow-missing"]) == 0     # 表在：照常洗
    assert blob.read_bytes() == b"/Users/" + new + b"/x"


def test_only_the_cloud_pipeline_may_scrub_without_an_identity_table():
    """Windows 产线在云端出包，checkout 里没有身份表——它必须带 --allow-missing，
    否则最后一步必红。macOS 两条脚本在本机出包，不许带：丢了身份表就得停下来。"""
    def scrub_lines(name):
        text = (REPO / "mac-app" / name).read_text(encoding="utf-8")
        # 两种真实形态都算「清洗调用行」：逐个 --path 的直写式，与 build.sh 的
        # SCRUB_PATHS 数组整把递（2026-12-25 清洗口径扩到 MacOS 全部二进制）。
        return [line for line in text.splitlines()
                if ("scrub --path" in line or "scrub \"${SCRUB_PATHS[@]}\"" in line)
                and not line.lstrip().startswith("#")]

    windows = scrub_lines("package-windows.sh")
    assert windows and all("--allow-missing" in line for line in windows)
    for name in ("build.sh", "package-local.sh"):
        lines = scrub_lines(name)
        assert lines and all("--allow-missing" not in line for line in lines), name


def test_windows_dry_run_installs_real_dependencies_instead_of_borrowing_local_ones():
    """干跑（非 Windows 主机）曾经跳过装依赖、去借本机旧备料目录里的包——旧目录在就
    「通过」，不在就断，验的也不是这次的清单。干跑必须真解析、真下载（按 Windows 平台）。"""
    text = (REPO / "mac-app" / "package-windows.sh").read_text(encoding="utf-8")
    assert "resources/deps" not in text and "跳过依赖解析安装" not in text
    assert "--python-platform windows" in text
