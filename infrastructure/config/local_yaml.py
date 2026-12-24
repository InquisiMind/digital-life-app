"""config/local.yaml 的段级读写（保注释，机器文件与人手注释混排）。

local.yaml 是人工注释 + 机器生成的混合文件（供应商档案、perception 凭据、
testers 席位都在里面，且带手写说明注释）。整文件 `yaml.safe_dump` 会把注释
全部抹光（2026-11-10 实锤），所以写入口一律走「按顶层键切段、只重写涉及段、
未触及段原文逐字保留」。

在用的写入口两处（同一种段替换逻辑不再各写一份然后漂移）：
  - application/api/app_config_routes.py      （辅助模型：视觉/向量/转写）
  - business/consulting/agent_admin_routes.py （业务台「模型配置」页）

例外：application/console/config_center.py 有自己的一份 `_write_sysyaml_updates`，
因为它的列表段按 item["name"] 合并（custom_providers 卡清单），语义比这里的
顺序拼接更细；两份不要互相替代。

语义约定：
  - `deep_merge`  逐叶合并，override 的叶值胜，dict 递归下沉，list/标量后者胜。
                  稀疏更新（一次只写几个叶子）不会冲掉同级已存凭据。
  - `prune_nulls` 合并之后按补丁里的 None 删叶子。深合并只能加/改，删不掉
                  旧键；「清空回默认」在语义上就是删键，靠 None 表达。
  - 顶层键重复时收敛为一段（后段叶子胜、前段补缺）——旧写入器年代留下的
                  重复段不能因为一次无关保存就丢内容。
  - 两段之间的顶格注释跟着「后面那个键」走：人手常把 `# 语音凭据` 写在
                  `perception:` 上方，按行切开时它落在前一段尾部；不搬移的话
                  前一段一旦重写就把这条注释吃了。空行保留在前一段尾部做视觉分隔。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """逐叶合并：override 的叶值胜，base 补齐 override 缺的子键。"""
    merged = dict(base or {})
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def prune_nulls(merged: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """按补丁里的 None 删叶子；子字典删空后整键去掉（不留空壳）。"""
    out = dict(merged or {})
    for key, value in (patch or {}).items():
        if value is None:
            out.pop(key, None)
        elif isinstance(value, dict) and isinstance(out.get(key), dict):
            sub = prune_nulls(out[key], value)
            if sub:
                out[key] = sub
            else:
                out.pop(key, None)
    return out


def read_section(path: Path, key: str) -> dict[str, Any]:
    """读某个顶层键的映射内容；文件缺失/解析失败/值非 dict 一律回 {}。"""
    if not path.exists():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:  # noqa: BLE001 — 读不到就当空，写入口自会新建
        return {}
    seg = data.get(key) if isinstance(data, dict) else None
    return seg if isinstance(seg, dict) else {}


def _split_segments(lines: list[str]) -> tuple[list[str], list[str], dict[str, Any], dict[str, list[str]]]:
    """把文件切成 file_head + 顶层键顺序 + 折叠内容 + 各段原文。

    顶层键行 = 顶格、非注释、非 `- ` 列表项的行。同一顶层键出现多次时：
    dict 段逐叶合并（后段胜、前段补缺），list 段顺序拼接，段位置取首次出现。

    顶格注释归属：紧贴在某个顶层键上方的那几行注释（中间允许一个空行）属于
    该键，不留在前一段尾部——否则重写前一段时会把它吃掉。段原文（raw）因此
    以注释块开头，重写该段时原样搬回。
    """
    key_idxs = [
        i for i, ln in enumerate(lines)
        if ln and not ln[0].isspace() and not ln.lstrip().startswith("#")
        and not ln.startswith(("- ", "-\t"))
    ]
    # 每个键「真正」的起点：向上吃掉紧贴的注释块（中间允许一个空行）
    starts: list[tuple[int, int]] = []          # [(段起点, 键行下标)]
    prev_start = -1
    for start in key_idxs:
        s = start
        while s - 1 >= 0 and s - 1 > prev_start:
            prev = lines[s - 1]
            if prev.startswith("#"):
                s -= 1
                continue
            if not prev.strip() and s - 2 >= 0 and s - 2 > prev_start \
                    and lines[s - 2].startswith("#"):
                s -= 2
                continue
            break
        starts.append((s, start))
        prev_start = s
    file_head = lines[:starts[0][0]] if starts else list(lines)
    order: list[str] = []
    content: dict[str, Any] = {}
    raw: dict[str, list[str]] = {}
    for si, (start, key_line) in enumerate(starts):
        end = starts[si + 1][0] if si + 1 < len(starts) else len(lines)
        key = lines[key_line].split(":", 1)[0].strip()
        try:
            seg = yaml.safe_load("\n".join(lines[key_line + 1:end]))
        except Exception:  # noqa: BLE001 — 坏段当空，不阻塞其它段
            seg = None
        seg = seg if isinstance(seg, (dict, list)) else {}
        if key not in content:
            order.append(key)
            content[key] = seg
            raw[key] = lines[start:end]
        elif isinstance(content[key], dict) and isinstance(seg, dict):
            content[key] = deep_merge(content[key], seg)
        elif isinstance(content[key], list) and isinstance(seg, list):
            content[key] = content[key] + seg
        else:
            content[key] = seg
    return file_head, order, content, raw


def _segment_prefix(raw_seg: list[str]) -> list[str]:
    """段原文里键行之前的注释块（含其后的空行）——重写段时原样搬回。"""
    for i, ln in enumerate(raw_seg):
        if ln and not ln[0].isspace() and not ln.lstrip().startswith("#") \
                and not ln.startswith(("- ", "-\t")):
            return raw_seg[:i]
    return []


def write_sections(path: Path, updates: dict[str, Any]) -> None:
    """按顶层段写：只重写 updates 涉及的键，其余段原文逐字保留。

    updates 的值是该段的**补丁**（不是整段）：dict 段走 deep_merge + prune_nulls，
    所以稀疏写入不丢同级已存值，显式 None 表示删这个叶子。新顶层键追加尾部。
    段上方的顶格注释块随段一起保留（它们讲的是这一段）。
    """
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    file_head, order, content, raw = _split_segments(lines)
    out: list[str] = list(file_head)
    for key in order:
        if key not in updates:
            out.extend(raw[key])
            continue
        prefix = _segment_prefix(raw[key])
        out.extend(prefix)
        merged = updates[key]
        if isinstance(content[key], dict) and isinstance(merged, dict):
            merged = prune_nulls(deep_merge(content[key], merged), updates[key])
        out.extend(yaml.safe_dump({key: merged}, sort_keys=False,
                                  allow_unicode=True).rstrip("\n").splitlines())
    for key, seg in updates.items():
        if key in content:
            continue
        if out and out[-1].strip():
            out.append("")
        out.extend(yaml.safe_dump({key: seg}, sort_keys=False,
                                  allow_unicode=True).rstrip("\n").splitlines())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(out).rstrip("\n") + "\n", encoding="utf-8")


__all__ = ["deep_merge", "prune_nulls", "read_section", "write_sections"]
