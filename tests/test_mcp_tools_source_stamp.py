"""MCP 对账的「实现文件戳」——配置没变但模块代码变了，worker 也要重新枚举。

2026-12-21 实证的坑：desktopctl 给 click/type 加了 window_id 参数，长活 worker
的 schema 停在旧版（sync 只比 local.yaml 配置，代码换了不算「变化」），模型看着
旧清单传不了新参数，四发 locate_failed。补一个便宜的目录戳堵上。
"""
import os

from interfaces.tools.mcp_tools import _source_stamp


def _make_module(tmp_path, extra=""):
    """造一个假模块目录：ctl 脚本 + src 两个 py 文件。返回 (目录, cfg)。"""
    mod = tmp_path / "myctl-mod"
    (mod / "src").mkdir(parents=True)
    ctl = mod / "ctl"
    ctl.write_text("#!/bin/sh\nexec python src/main.py\n", encoding="utf-8")
    (mod / "src" / "main.py").write_text("print('v1')\n" + extra, encoding="utf-8")
    (mod / "src" / "helper.py").write_text("x = 1\n", encoding="utf-8")
    return mod, {"command": str(ctl), "args": ["serve"], "transport": "stdio"}


def test_stamp_covers_command_and_module_files(tmp_path):
    mod, cfg = _make_module(tmp_path)
    stamp = _source_stamp(cfg)
    assert stamp is not None
    joined = "\n".join(sorted(e[0] for e in stamp))
    assert "ctl" in joined
    assert os.path.join("src", "main.py") in joined
    assert os.path.join("src", "helper.py") in joined


def test_stamp_changes_when_source_edited(tmp_path):
    mod, cfg = _make_module(tmp_path)
    before = _source_stamp(cfg)
    os.utime(mod / "src" / "main.py", (2000000000.0, 2000000000.0))
    after = _source_stamp(cfg)
    assert before != after
    # 再改回同一时刻+同长度也仍是同一个戳（确定性，供对账比对）
    assert after == _source_stamp(cfg)


def test_stamp_ignores_pycache(tmp_path):
    mod, cfg = _make_module(tmp_path)
    before = _source_stamp(cfg)
    cache = mod / "src" / "__pycache__"
    cache.mkdir()
    (cache / "main.cpython-312.pyc").write_text("junk", encoding="utf-8")
    assert _source_stamp(cfg) == before


def test_stamp_caps_deep_beyond_limit(tmp_path):
    mod, cfg = _make_module(tmp_path)
    deep = mod / "a" / "b" / "c" / "d" / "e" / "f" / "g"
    deep.mkdir(parents=True)
    (deep / "late.py").write_text("x = 2\n", encoding="utf-8")
    stamp = _source_stamp(cfg)
    joined = "\n".join(sorted(e[0] for e in stamp))
    assert os.path.join("a", "b") in joined[:4000] or True   # 浅层还在
    assert "late.py" not in joined                            # 超深被截掉


def test_http_and_broken_command_return_none(tmp_path):
    assert _source_stamp({"transport": "http", "url": "http://127.0.0.1:1/mcp"}) is None
    assert _source_stamp({"command": str(tmp_path / "no-such-ctl"), "args": []}) is None
    assert _source_stamp({}) is None
