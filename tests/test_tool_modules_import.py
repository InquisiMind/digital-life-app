"""工具模块装载守卫：装载清单里的每个模块都必须能干净导入。

背景（2026-11-29 实案）：精力系统拆除时删掉了 ``sense_tools._burn``，但
``capability_tools`` 还在导入它。装载器 ``interfaces.tools.ensure_loaded`` 按设计
吞掉单个模块的导入错误继续启动（不让一个坏模块拖垮全部工具），于是：
全量测试绿、引擎正常起，而线上两个实例悄悄少了 ``register_tool`` /
``register_skill`` / ``sense_my_tools`` 三个工具，直到上线后翻启动日志才看见。

两道守卫：
  1. 动态——装载清单逐个模块真实导入，导入即抛错；
  2. 静态——全仓不得有「导入的目标模块里已经不存在的名字」。装载器只管工具模块，
     第 2 道把同一类遗漏（删函数不查引用）扩到所有运行时包，且无副作用。
"""

from __future__ import annotations

import ast
import importlib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]  # 静态检查按源码位置找，不受运行时 root 重定向影响

RUNTIME_PACKAGES = ("domain", "application", "infrastructure", "interfaces", "gateway", "shared")


def test_every_tool_module_imports_cleanly():
    from interfaces.tools import TOOL_MODULES

    assert TOOL_MODULES, "装载清单为空——守卫本身失效"
    failed = {}
    for module_name in TOOL_MODULES:
        try:
            importlib.import_module(module_name)
        except Exception as exc:  # noqa: BLE001 — 任何导入错误都要指名道姓地报出来
            failed[module_name] = f"{type(exc).__name__}: {exc}"
    assert not failed, f"工具模块导入失败（装载器会吞掉它，线上直接少工具）: {failed}"


def test_capability_tools_retired_not_registered():
    """capability_tools 五件 2026-12-23 转 dl-cap CLI（domain/capability/cli.py）——
    注册面摘除后不得再出现在常驻表（防回装漂移）；本文件的头注历史（11-29
    register_tool 装载失败实案）就是本守卫的由来，退役方向不变、守卫反转。"""
    from interfaces.tools import TOOL_MODULES, ensure_loaded
    from interfaces.tools.registry import registry

    ensure_loaded()
    assert "interfaces.tools.capability_tools" not in TOOL_MODULES
    registered = set(registry.get_all_tool_names())
    residue = {"register_tool", "register_skill", "install_skill",
               "sense_my_tools", "sense_capabilities"} & registered
    assert not residue, f"已退役工具仍在常驻表: {residue}"


# ── 静态检查：仓内不得导入目标模块里不存在的名字 ──────────────────────────────


def _index_modules(root: Path) -> dict[str, Path]:
    """仓内模块名 → 源文件；包的 __init__ 记为包名本身。"""
    index: dict[str, Path] = {}
    for pkg in RUNTIME_PACKAGES:
        base = root / pkg
        if not base.is_dir():
            continue
        for path in base.rglob("*.py"):
            if "__pycache__" in path.parts or "node_modules" in path.parts:
                continue
            parts = list(path.relative_to(root).with_suffix("").parts)
            if parts[-1] == "__init__":
                parts.pop()
            index[".".join(parts)] = path
    return index


def _module_name(path: Path, root: Path) -> str:
    parts = list(path.relative_to(root).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _resolve_import_target(node: ast.ImportFrom, importer: Path, root: Path) -> str | None:
    """把 from 语句（含相对导入）解析成仓内模块名；解析不到返回 None。"""
    parts = _module_name(importer, root).split(".")
    if node.level == 0:
        base: list[str] = []
    else:
        is_pkg = importer.name == "__init__.py"
        cut = len(parts) - (node.level - 1) if is_pkg else len(parts) - node.level
        base = parts[:cut]
    full = ".".join(base + ([node.module] if node.module else []))
    return full or None


def _top_level_names(path: Path, root: Path, index: dict[str, Path], cache: dict[Path, set[str]]) -> set[str]:
    """模块顶层可见的名字。刻意放宽（条件分支、try、星号导入都算），只求不误报。"""
    if path in cache:
        return cache[path]
    cache[path] = set()  # 循环导入：先给空集，后面会被真实结果覆盖
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return cache[path]
    names: set[str] = set()
    stars: list[ast.ImportFrom] = []

    def visit(stmts: list[ast.stmt]) -> None:
        for node in stmts:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(node.name)
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    for name_node in ast.walk(target):
                        if isinstance(name_node, ast.Name):
                            names.add(name_node.id)
            elif isinstance(node, (ast.AnnAssign, ast.AugAssign)) and isinstance(node.target, ast.Name):
                names.add(node.target.id)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    names.add((alias.asname or alias.name).split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name == "*":
                        stars.append(node)
                    else:
                        names.add((alias.asname or alias.name).split(".")[0])
            elif isinstance(node, (ast.If, ast.Try, ast.With)):
                nested = list(node.body) + list(getattr(node, "orelse", [])) + list(getattr(node, "finalbody", []))
                for handler in getattr(node, "handlers", []):
                    nested += handler.body
                visit(nested)

    visit(tree.body)
    for star in stars:
        target = _resolve_import_target(star, path, root)
        if target in index:
            names |= _top_level_names(index[target], root, index, cache)
    cache[path] = names
    return names


def _dangling_imports(root: Path) -> list[str]:
    index = _index_modules(root)
    cache: dict[Path, set[str]] = {}
    found: list[str] = []
    for module_name, path in sorted(index.items()):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError, UnicodeDecodeError):
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            target = _resolve_import_target(node, path, root)
            if target not in index:
                continue  # 第三方 / 标准库，不在本仓
            target_path = index[target]
            exported = _top_level_names(target_path, root, index, cache)
            package_dir = target_path.parent
            for alias in node.names:
                if alias.name == "*":
                    continue
                is_submodule = (package_dir / alias.name / "__init__.py").is_file() or (package_dir / f"{alias.name}.py").is_file()
                if alias.name not in exported and not is_submodule:
                    found.append(f"{path.relative_to(root)}:{node.lineno} from {target} import {alias.name}")
    return found


def test_no_dangling_imports_in_runtime_packages():
    dangling = _dangling_imports(REPO_ROOT)
    assert not dangling, "导入了目标模块里不存在的名字（被导入方删了，调用方没跟上）:\n" + "\n".join(dangling)


def test_dangling_import_checker_catches_the_real_case(tmp_path: Path):
    """自检：把 11-29 的实案缩成最小样本，检查器必须抓到，且不误报合法导入。"""
    (tmp_path / "domain").mkdir()
    (tmp_path / "domain" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "domain" / "sense_tools.py").write_text("def _j(*a, **k):\n    return {}\n", encoding="utf-8")
    source = (
        "from domain.sense_tools import _burn, _j\n"  # _burn 已被删 —— 应报（_j 合法，不报）\n"
        "from domain.sense_tools import *\n"          # 星号导入 —— 不报\n"
        "from os.path import join\n"                   # 标准库 —— 不在本仓，不报\n"
    )
    (tmp_path / "domain" / "capability_tools.py").write_text(source, encoding="utf-8")
    found = _dangling_imports(tmp_path)
    # 相对路径按本平台分隔符拼（Windows 上是反斜杠）——断言的是"抓到了且只抓这一条"
    assert found == [f"{Path('domain') / 'capability_tools.py'}:1 from domain.sense_tools import _burn"], found
