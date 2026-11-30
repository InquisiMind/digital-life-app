"""条件表达式安全求值（FR-002 行动路径 / FR-016 触发事件 / FR-037 状态机）。

语法是 Python 表达式的小子集，用 ast 白名单递归求值——模型产出的条件
永远只读世界状态，不可能有副作用或逃逸。可引用：

  数值名   day / phase / stage / loc / 各世界值 id / 驱动力 / 情绪
  函数     at(地点id)  —— 本人在该地点；flag(旗名) —— 世界旗已立
  运算     and or not  == != < <= > >=  in  算术

条件语义环境（ctx）由 world 层组装，本模块不认识世界结构。
"""

from __future__ import annotations

import ast
from typing import Any

_ALLOWED_NODES = (
    ast.Expression, ast.BoolOp, ast.And, ast.Or, ast.UnaryOp, ast.Not,
    ast.Compare, ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE,
    ast.In, ast.NotIn, ast.BinOp, ast.Add, ast.Sub, ast.Mult, ast.FloorDiv,
    ast.Name, ast.Constant, ast.Call, ast.Load, ast.List, ast.Tuple,
)


def parse(expr: str) -> tuple[bool, str]:
    """语法检查：返回 (ok, 错误说明)。"""
    try:
        tree = ast.parse(str(expr or "").strip(), mode="eval")
    except SyntaxError as exc:
        return False, f"语法错误：{exc.msg}（位置 {exc.offset}）"
    for node in ast.walk(tree):
        if not isinstance(node, _ALLOWED_NODES):
            return False, f"不允许的语法：{type(node).__name__}"
    return True, ""


def evaluate(expr: str, ctx: dict[str, Any]) -> bool:
    """求值；任何异常按 False 处理（条件坏 ≠ 世界停摆），错误由 parse 前置暴露。"""
    ok, _ = parse(expr)
    if not ok:
        return False
    tree = ast.parse(str(expr).strip(), mode="eval")

    def ev(node: ast.AST) -> Any:
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            return ctx.get(node.id, 0)
        if isinstance(node, (ast.List, ast.Tuple)):
            return [ev(e) for e in node.elts]
        if isinstance(node, ast.BoolOp):
            vals = (ev(v) for v in node.values)
            return all(vals) if isinstance(node.op, ast.And) else any(vals)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return not ev(node.operand)
        if isinstance(node, ast.BinOp):
            a, b = ev(node.left), ev(node.right)
            if isinstance(node.op, ast.Add):
                return a + b
            if isinstance(node.op, ast.Sub):
                return a - b
            if isinstance(node.op, ast.Mult):
                return a * b
            if isinstance(node.op, ast.FloorDiv):
                return a // b
        if isinstance(node, ast.Compare):
            left = ev(node.left)
            for op, comp in zip(node.ops, node.comparators):
                right = ev(comp)
                if isinstance(op, ast.Eq):
                    ok_op = left == right
                elif isinstance(op, ast.NotEq):
                    ok_op = left != right
                elif isinstance(op, ast.Lt):
                    ok_op = left < right
                elif isinstance(op, ast.LtE):
                    ok_op = left <= right
                elif isinstance(op, ast.Gt):
                    ok_op = left > right
                elif isinstance(op, ast.GtE):
                    ok_op = left >= right
                elif isinstance(op, ast.In):
                    ok_op = left in right
                elif isinstance(op, ast.NotIn):
                    ok_op = left not in right
                else:
                    return False
                if not ok_op:
                    return False
                left = right
            return True
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            fn = node.func.id
            args = [ev(a) for a in node.args]
            if fn == "at":
                return ctx.get("loc") == (args[0] if args else "")
            if fn == "flag":
                return bool((ctx.get("flags") or {}).get(args[0] if args else ""))
            return False  # 未知函数一律假（parse 层不拦调用名，语义在此收口）
        return False

    try:
        return bool(ev(tree))
    except Exception:  # noqa: BLE001 — 求值异常按条件未满足
        return False
