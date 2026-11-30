"""Derived facts: arithmetic over other facts, recomputed with a safe evaluator.

The expression may use only numbers, fact ids, + - * /, unary minus and parentheses. It is
parsed with Python's ast module and evaluated node by node in Decimal arithmetic, so nothing in
it is ever executed as code and rounding is exact ("F1 / -F5").
"""

from __future__ import annotations

import ast
from decimal import (
    ROUND_HALF_UP,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    localcontext,
)

from bankdesk.brief import FACT_ID

from .values import to_decimal


class ExprError(ValueError):
    pass


_OPS = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.Div: "/"}


def parse_expr(expr: str) -> ast.Expression:
    try:
        tree = ast.parse(expr.strip(), mode="eval")
    except SyntaxError as e:
        raise ExprError(f"expr {expr!r} doesn't parse ({e.msg}).") from None
    for node in ast.walk(tree):
        if isinstance(node, (ast.Expression, ast.Load)) or type(node) in _OPS:
            continue
        if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
            continue
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            continue
        if isinstance(node, ast.USub):
            continue
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            continue
        if isinstance(node, ast.Name) and FACT_ID.match(node.id):
            continue
        what = ast.unparse(node) if hasattr(node, "lineno") else type(node).__name__
        raise ExprError(
            f"expr {expr!r} uses {what!r}, which isn't allowed: derived expressions use only numbers, "
            "fact ids (F1), + - * /, unary minus and parentheses."
        )
    return tree


def names(tree: ast.Expression) -> list[str]:
    return sorted({n.id for n in ast.walk(tree) if isinstance(n, ast.Name)})


def evaluate(tree: ast.Expression, values: dict[str, Decimal]) -> Decimal:
    """Evaluate in Decimal. Raises ZeroDivisionError on division by zero."""

    def ev(node: ast.AST) -> Decimal:
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.Constant):
            return to_decimal(node.value)
        if isinstance(node, ast.Name):
            return values[node.id]
        if isinstance(node, ast.UnaryOp):
            return -ev(node.operand)
        if isinstance(node, ast.BinOp):
            a, b = ev(node.left), ev(node.right)
            op = type(node.op)
            if op is ast.Add:
                return a + b
            if op is ast.Sub:
                return a - b
            if op is ast.Mult:
                return a * b
            if b == 0:
                raise ZeroDivisionError(ast.unparse(node.right))
            return a / b
        raise ExprError(f"unexpected node {type(node).__name__}")

    with localcontext() as ctx:
        ctx.prec = 40
        try:
            return ev(tree)
        except (DivisionByZero, InvalidOperation) as e:
            raise ZeroDivisionError(str(e)) from None


def round_to(v: Decimal, decimals: int) -> Decimal:
    return v.quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_HALF_UP)
