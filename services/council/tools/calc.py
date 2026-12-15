"""The `calc` client tool (SPEC section 6): arithmetic over data-pack fields.

An agent sends an expression such as

    ratio(mgmt.guidance.margin_hits, mgmt.guidance.margin_targets) * 100

and gets back a value with an id (`calc_1`, `calc_2`, ...) that it can cite as
evidence. Every call is logged. The expression is parsed with `ast` and only a
whitelist is evaluated: field paths, + - * /, and the functions pct_change,
ratio, cagr, mean and median. Nothing is ever passed to eval().

Number literals are restricted so a calc result can't launder an invented
number past the validator: a literal may only be a power of ten used to
multiply or divide (unit and percent conversions), or the whole number of
years in cagr(). Every expression must read at least one pack field.
"""

import ast
import json
import math
import statistics
from dataclasses import dataclass, field
from typing import Any

MAX_EXPRESSION_CHARS = 500
MAX_NODES = 120
POWERS_OF_TEN = {1.0, 10.0, 100.0, 1000.0, 100_000.0, 10_000_000.0}

TOOL_NAME = "calc"
TOOL_DEFINITION: dict[str, Any] = {
    "name": TOOL_NAME,
    "description": (
        "Evaluate arithmetic over data-pack fields and get a result id to cite as "
        '{"type": "calc", "id": ...}. Call this whenever a claim states a number '
        "that is not itself a pack field, such as a percentage, growth rate, ratio "
        "or difference: a derived number without a calc id fails validation. "
        "Refer to fields by their dotted pack path, for example "
        "ratio(mgmt.guidance.margin_hits, mgmt.guidance.margin_targets) * 100. "
        "Allowed: + - * /, pct_change(old, new) in percent, ratio(a, b), "
        "cagr(start, end, years) in percent, mean(...), median(...). Number "
        "literals are allowed only as powers of ten to multiply or divide by, or "
        "as the years in cagr."
    ),
    "strict": True,
    "input_schema": {
        "type": "object",
        "properties": {
            "expression": {"type": "string", "description": "The expression to evaluate"},
        },
        "required": ["expression"],
        "additionalProperties": False,
    },
}


class CalcError(ValueError):
    pass


@dataclass(frozen=True)
class CalcRecord:
    id: str | None  # None when the call failed
    expression: str
    inputs: dict[str, float]
    value: float | None
    error: str | None

    def tool_result(self) -> str:
        if self.error is not None:
            return json.dumps({"error": self.error})
        return json.dumps({"id": self.id, "value": _round(self.value), "inputs": self.inputs})


def _round(x: float | None) -> float | None:
    return None if x is None else float(f"{x:.10g}")


def _path(node: ast.expr) -> str | None:
    """'a.b.c' for a Name/Attribute chain, else None."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


def _pct_change(old: float, new: float) -> float:
    if old == 0:
        raise CalcError("pct_change: the old value is 0")
    return (new - old) / abs(old) * 100


def _ratio(a: float, b: float) -> float:
    if b == 0:
        raise CalcError("ratio: division by 0")
    return a / b


def _cagr(start: float, end: float, years: float) -> float:
    if start <= 0 or end <= 0:
        raise CalcError("cagr: start and end must both be positive")
    growth: float = (end / start) ** (1 / years)
    return (growth - 1) * 100


_FUNCS = {"pct_change": 2, "ratio": 2, "cagr": 3, "mean": None, "median": None}


@dataclass
class Calculator:
    """Evaluates expressions against one data pack's numeric fields and logs every call."""

    values: dict[str, float]
    log: list[CalcRecord] = field(default_factory=list)

    @property
    def results(self) -> dict[str, float]:
        return {r.id: r.value for r in self.log if r.id is not None and r.value is not None}

    def evaluate(self, expression: str) -> CalcRecord:
        inputs: dict[str, float] = {}
        try:
            value = self._evaluate(expression, inputs)
        except CalcError as e:
            record = CalcRecord(None, expression, inputs, None, str(e))
        else:
            n = sum(1 for r in self.log if r.id is not None) + 1
            record = CalcRecord(f"calc_{n}", expression, inputs, value, None)
        self.log.append(record)
        return record

    def _evaluate(self, expression: str, inputs: dict[str, float]) -> float:
        if not isinstance(expression, str) or not expression.strip():
            raise CalcError("empty expression")
        if len(expression) > MAX_EXPRESSION_CHARS:
            raise CalcError(f"expression longer than {MAX_EXPRESSION_CHARS} characters")
        try:
            tree = ast.parse(expression.strip(), mode="eval")
        except SyntaxError as e:
            raise CalcError(f"syntax error: {e.msg}") from None
        if sum(1 for _ in ast.walk(tree)) > MAX_NODES:
            raise CalcError("expression too long")
        value = self._node(tree.body, inputs, literal_ok=False)
        if not inputs:
            raise CalcError("the expression must use at least one data-pack field")
        if not math.isfinite(value):
            raise CalcError("result is not a finite number")
        return value

    def _literal(self, node: ast.expr) -> float | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, int | float):
            if isinstance(node.value, bool):
                return None
            return float(node.value)
        return None

    def _node(self, node: ast.expr, inputs: dict[str, float], *, literal_ok: bool) -> float:
        lit = self._literal(node)
        if lit is not None:
            if not literal_ok or lit not in POWERS_OF_TEN:
                raise CalcError(
                    f"number literal {node.value!r} not allowed here: use pack fields; "  # type: ignore[attr-defined]
                    "literals may only be powers of ten to multiply or divide by"
                )
            return lit
        path = _path(node)
        if path is not None:
            if path not in self.values:
                raise CalcError(f"unknown data-pack field: {path}")
            inputs[path] = self.values[path]
            return self.values[path]
        if isinstance(node, ast.BinOp):
            scaling = isinstance(node.op, ast.Mult | ast.Div)
            if not isinstance(node.op, ast.Add | ast.Sub | ast.Mult | ast.Div):
                raise CalcError(f"operator {type(node.op).__name__} is not allowed")
            if scaling and self._literal(node.left) is not None and isinstance(node.op, ast.Div):
                raise CalcError("a literal can't be divided by a field")
            left = self._node(node.left, inputs, literal_ok=scaling)
            right = self._node(node.right, inputs, literal_ok=scaling)
            if self._literal(node.left) is not None and self._literal(node.right) is not None:
                raise CalcError("an operation needs at least one data-pack value")
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            if right == 0:
                raise CalcError("division by 0")
            return left / right
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub | ast.UAdd):
            inner = self._node(node.operand, inputs, literal_ok=False)
            return -inner if isinstance(node.op, ast.USub) else inner
        if isinstance(node, ast.Call):
            name = node.func.id if isinstance(node.func, ast.Name) else None
            if name not in _FUNCS or node.keywords:
                raise CalcError(f"function not allowed: {ast.unparse(node.func)}")
            arity = _FUNCS[name]
            if arity is not None and len(node.args) != arity:
                raise CalcError(f"{name} takes {arity} arguments")
            if not node.args:
                raise CalcError(f"{name} needs at least one argument")
            if name == "cagr":
                years = self._literal(node.args[2])
                if years is None or not years.is_integer() or not 1 <= years <= 30:
                    raise CalcError("cagr years must be a whole number from 1 to 30")
                start = self._node(node.args[0], inputs, literal_ok=False)
                end = self._node(node.args[1], inputs, literal_ok=False)
                return _cagr(start, end, years)
            args = [self._node(a, inputs, literal_ok=False) for a in node.args]
            if name == "pct_change":
                return _pct_change(*args)
            if name == "ratio":
                return _ratio(*args)
            if name == "mean":
                return statistics.fmean(args)
            return float(statistics.median(args))
        raise CalcError(f"not allowed in an expression: {ast.unparse(node)}")
