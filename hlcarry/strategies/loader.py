"""Loads your own strategy files (strategies/user/*.py) with an import guard.

A user strategy may only import from a short allow-list (maths, data structures,
dates and the strategy base class). Network, file, process and order code is
refused before the file runs: no `requests`, `socket`, `os`, `subprocess`,
`hlcarry.api`, `open(...)`, `eval`/`exec`, or dunder tricks. The only way to
trade is through `ctx`, which goes to the paper executor and risk engine.

This is a guard against mistakes and copy-pasted code reaching the network, not
a security sandbox for hostile code: only run files you wrote or read.
"""
from __future__ import annotations

import ast
import builtins
import importlib
from pathlib import Path

from .base import Strategy

ALLOWED_MODULES = {"math", "statistics", "collections", "dataclasses", "typing", "itertools", "functools",
                   "datetime", "random", "bisect", "heapq", "enum", "decimal", "fractions",
                   "hlcarry.strategies", "hlcarry.strategies.base"}
BANNED_NAMES = {"open", "eval", "exec", "compile", "__import__", "globals", "locals", "vars", "getattr", "setattr",
                "delattr", "breakpoint", "input", "memoryview", "help", "exit", "quit"}
SAFE_BUILTINS = {k: getattr(builtins, k) for k in (
    "abs", "all", "any", "bool", "dict", "divmod", "enumerate", "filter", "float", "frozenset", "int", "isinstance",
    "issubclass", "iter", "len", "list", "map", "max", "min", "next", "pow", "print", "range", "repr", "reversed",
    "round", "set", "slice", "sorted", "str", "sum", "tuple", "zip", "Exception", "ValueError", "KeyError",
    "IndexError", "ZeroDivisionError", "TypeError", "ArithmeticError", "RuntimeError", "StopIteration",
    "NotImplementedError", "object", "property", "staticmethod", "classmethod", "super", "hasattr", "callable",
    "id", "hash", "format", "chr", "ord", "bin", "hex", "True", "False", "None")}


class StrategyRejected(Exception):
    pass


def check_source(src: str, filename: str = "<strategy>") -> None:
    """Raise StrategyRejected with a readable reason if the code uses anything outside the allow-list."""
    try:
        tree = ast.parse(src, filename)
    except SyntaxError as e:
        raise StrategyRejected(f"syntax error on line {e.lineno}: {e.msg}") from None
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name not in ALLOWED_MODULES and a.name.split(".")[0] not in ALLOWED_MODULES - {"hlcarry"}:
                    raise StrategyRejected(f"line {node.lineno}: import {a.name} isn't allowed in a strategy")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level or (mod not in ALLOWED_MODULES and mod.split(".")[0] not in ALLOWED_MODULES - {"hlcarry"}):
                raise StrategyRejected(f"line {node.lineno}: from {mod or '.'} import … isn't allowed in a strategy")
        elif isinstance(node, ast.Name) and node.id in BANNED_NAMES:
            raise StrategyRejected(f"line {node.lineno}: {node.id}() isn't allowed in a strategy")
        elif isinstance(node, ast.Attribute) and node.attr.startswith("__") and node.attr not in ("__init__", "__name__"):
            raise StrategyRejected(f"line {node.lineno}: attribute {node.attr} isn't allowed in a strategy")
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            raise StrategyRejected(f"line {node.lineno}: global/nonlocal isn't allowed; keep state in ctx.state")


def _guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
    if level or (name not in ALLOWED_MODULES and name.split(".")[0] not in ALLOWED_MODULES - {"hlcarry"}):
        raise ImportError(f"import {name} isn't allowed in a strategy")
    mod = importlib.import_module(name)
    return mod if fromlist else importlib.import_module(name.split(".")[0])


def load_file(path: str | Path) -> tuple[type, dict]:
    """Return (Strategy subclass, BOOK dict) from a user file. BOOK = {"name", "capital", "params", "limits"}."""
    path = Path(path)
    src = path.read_text()
    check_source(src, str(path))
    env_builtins = dict(SAFE_BUILTINS)
    env_builtins["__import__"] = _guarded_import
    env_builtins["__build_class__"] = builtins.__build_class__
    ns = {"__builtins__": env_builtins, "__name__": f"user_strategy_{path.stem}"}
    exec(compile(src, str(path), "exec"), ns)  # noqa: S102 - source passed check_source and runs with restricted builtins
    classes = [v for v in ns.values() if isinstance(v, type) and issubclass(v, Strategy) and v is not Strategy]
    if not classes:
        raise StrategyRejected("no class that extends Strategy was found")
    book = ns.get("BOOK") or {}
    if not isinstance(book, dict):
        raise StrategyRejected("BOOK must be a dict like {'name': 'my-idea', 'capital': 10000}")
    return classes[-1], book


def book_meta(path: str | Path) -> dict:
    """Read the BOOK dict without running the file (used by the dashboard and the book list)."""
    src = Path(path).read_text()
    check_source(src, str(path))
    for node in ast.parse(src).body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "BOOK" for t in node.targets):
            try:
                v = ast.literal_eval(node.value)
            except ValueError:
                raise StrategyRejected("BOOK must be a plain dict of numbers and strings") from None
            if not isinstance(v, dict):
                raise StrategyRejected("BOOK must be a dict")
            return v
    return {}


def user_dir(root: str | Path = ".") -> Path:
    return Path(root) / "strategies" / "user"


def discover(root: str | Path = ".") -> list[Path]:
    d = user_dir(root)
    return sorted(p for p in d.glob("*.py") if not p.name.startswith("_")) if d.exists() else []


TEMPLATE = '''"""My strategy (paper only).

Runs as its own paper book. Edit and save: the paper loop reloads it within a
minute. If it raises, only this book is disabled (see the Activity log).
Allowed imports: math, statistics, collections, dataclasses, typing, itertools,
functools, datetime, random and hlcarry.strategies. Trade only through ctx.
"""
from hlcarry.strategies import Strategy

BOOK = {"name": "{name}", "capital": 10000, "params": {"coin": "HYPE", "notional_usd": 1000, "entry_apr": 0.20},
        "limits": {"max_daily_loss_usd": 100}}


class MyStrategy(Strategy):
    name = "{name}"
    label = "Short the perp when funding is high (example)"
    timer_s = 60

    def on_timer(self, ctx):
        coin = self.p("coin", "HYPE")
        apr = ctx.funding_apr(coin, "8h")          # annualised; + means longs pay shorts
        mid = ctx.mid(coin)
        if apr is None or mid is None:
            return
        pos = ctx.position(coin)
        if pos == 0 and apr > self.p("entry_apr", 0.20):
            r = ctx.place_market(coin, "sell", self.p("notional_usd", 1000) / mid, tag="entry")
            if r["status"] == "filled":
                ctx.event("entry", coin=coin, why=f"8h funding {apr:.0%} APR")
        elif pos < 0 and apr < self.p("entry_apr", 0.20) / 2:
            ctx.place_market(coin, "buy", -pos, tag="exit")
            ctx.event("exit", coin=coin, why=f"8h funding fell to {apr:.0%} APR")
'''


def new_strategy(name: str, root: str | Path = ".") -> Path:
    import re
    if not re.fullmatch(r"[a-z][a-z0-9-]{1,39}", name):
        raise ValueError("name: 2-40 chars, lowercase letters, digits and dashes, starting with a letter")
    d = user_dir(root)
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{name.replace('-', '_')}.py"
    if p.exists():
        raise FileExistsError(f"{p} already exists")
    p.write_text(TEMPLATE.replace("{name}", name))
    return p
