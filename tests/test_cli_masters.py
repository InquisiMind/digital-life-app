"""CLI 找「本仓库在跑的 master」：不依赖 ps（Windows 没有），清单走兼容层。"""
from __future__ import annotations

import interfaces.cli.cli as cli


def _rows():
    root = str(cli.ROOT / "gateway" / "main.py")
    return [
        (111, f"python {root}"),                          # master：算
        (222, f"python {root} --instance iid-1"),         # worker：不算
        (333, "python /elsewhere/gateway/main.py"),       # 别的仓库：不算
        (444, f'python "{root}" --verbose'),              # 带引号、带参数的 master：算
    ]


def test_find_running_masters_matches_this_repo_and_skips_workers(monkeypatch):
    import infrastructure.platform_compat as pc

    monkeypatch.setattr(pc, "iter_process_command_lines", _rows)
    assert cli._find_running_masters() == [111, 444]


def test_find_running_masters_is_empty_when_the_list_is_unavailable(monkeypatch):
    import infrastructure.platform_compat as pc

    monkeypatch.setattr(pc, "iter_process_command_lines", list)
    assert cli._find_running_masters() == []


def test_find_running_masters_never_shells_out_to_ps(monkeypatch):
    calls = []
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: calls.append(a))
    import infrastructure.platform_compat as pc

    monkeypatch.setattr(pc, "iter_process_command_lines", _rows)
    assert cli._find_running_masters() == [111, 444]
    assert calls == []
