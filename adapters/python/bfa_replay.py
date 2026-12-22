"""Replay support for the BFA Python adapter.

* a general value codec (str, tuple, dict, set, objects, ...) for capturing
  real calls and comparing results;
* planted bugs: small, seeded AST mutations of a function, used to check that
  a replay corpus, or the project's own checks, can tell a wrong
  implementation from the right one.
"""

import ast
import copy
import random
import re
import struct
import types

MAX_DEPTH = 24
_ADDR = re.compile(r" at 0x[0-9a-fA-F]+")


class NotReplayable(Exception):
    pass


# ------------------------------------------------------------------ codec
def _tyname(v):
    t = type(v)
    return f"{t.__module__}.{t.__qualname__}"


def genc(v, depth=0):
    """Encode any value; values that cannot be rebuilt become {"o"} / {"r"}."""
    t = type(v)
    if v is None or t is bool or t is int or t is str:
        return v
    if t is float:
        return {"f": struct.unpack("<Q", struct.pack("<d", v))[0]}
    if depth > MAX_DEPTH:
        return {"r": "<too deep>", "ty": _tyname(v)}
    d = depth + 1
    if t is bytes:
        return {"b": v.hex()}
    if t is bytearray:
        return {"ba": bytes(v).hex()}
    if t is list:
        return [genc(x, d) for x in v]
    if t is tuple:
        return {"t": [genc(x, d) for x in v]}
    if t is dict:
        return {"d": [[genc(k, d), genc(x, d)] for k, x in v.items()]}
    if t is set:
        return {"set": [genc(x, d) for x in v]}
    if t is frozenset:
        return {"fset": [genc(x, d) for x in v]}
    attrs = getattr(v, "__dict__", None)
    if isinstance(attrs, dict) and not callable(v) and not isinstance(v, types.ModuleType):
        return {"o": _tyname(v), "a": [[k, genc(x, d)] for k, x in sorted(attrs.items())]}
    slots = getattr(t, "__slots__", None)
    if slots and not callable(v):
        names = [slots] if isinstance(slots, str) else list(slots)
        return {"o": _tyname(v), "a": [[n, genc(getattr(v, n, None), d)] for n in sorted(names)]}
    try:
        r = repr(v)
    except Exception:  # noqa: BLE001
        r = "<unrepresentable>"
    return {"r": _ADDR.sub("", r)[:300], "ty": _tyname(v)}


def gdec(j):
    if j is None or isinstance(j, (bool, int, str)):
        return j
    if isinstance(j, list):
        return [gdec(x) for x in j]
    if isinstance(j, dict):
        if "f" in j:
            return struct.unpack("<d", struct.pack("<Q", int(j["f"])))[0]
        if "b" in j:
            return bytes.fromhex(j["b"])
        if "ba" in j:
            return bytearray.fromhex(j["ba"])
        if "t" in j:
            return tuple(gdec(x) for x in j["t"])
        if "d" in j:
            return {gdec(k): gdec(v) for k, v in j["d"]}
        if "set" in j:
            return {gdec(x) for x in j["set"]}
        if "fset" in j:
            return frozenset(gdec(x) for x in j["fset"])
        if "o" in j or "r" in j:
            raise NotReplayable(j.get("o") or j.get("ty"))
    raise ValueError(f"cannot decode {j!r}")


def replayable(j):
    if isinstance(j, list):
        return all(replayable(x) for x in j)
    if isinstance(j, dict):
        if "o" in j or "r" in j:
            return False
        for k in ("t", "set", "fset"):
            if k in j:
                return all(replayable(x) for x in j[k])
        if "d" in j:
            return all(replayable(k) and replayable(v) for k, v in j["d"])
    return True


def size_of(v, cap=1 << 20):
    """Rough element count (stops early past cap)."""
    n = 0
    stack = [v]
    while stack and n <= cap:
        x = stack.pop()
        n += 1
        if isinstance(x, (list, tuple, set, frozenset)):
            stack.extend(x)
        elif isinstance(x, dict):
            stack.extend(x.keys())
            stack.extend(x.values())
        elif isinstance(x, (str, bytes, bytearray)):
            n += len(x) // 8
    return n


def fresh_args(args):
    return copy.deepcopy(args)


# ---------------------------------------------------------- planted bugs
KINDS = ["boundary", "constant", "off_by_one", "arith", "logic", "drop"]
_FLIP = {ast.Lt: ast.LtE, ast.LtE: ast.Lt, ast.Gt: ast.GtE, ast.GtE: ast.Gt, ast.Eq: ast.NotEq, ast.NotEq: ast.Eq,
         ast.In: ast.NotIn, ast.NotIn: ast.In, ast.Is: ast.IsNot, ast.IsNot: ast.Is}
_ARITH = {ast.Add: ast.Sub, ast.Sub: ast.Add, ast.Mult: ast.Add, ast.FloorDiv: ast.Mult, ast.Mod: ast.FloorDiv,
          ast.BitAnd: ast.BitOr, ast.BitOr: ast.BitAnd, ast.BitXor: ast.BitOr, ast.LShift: ast.RShift,
          ast.RShift: ast.LShift, ast.Div: ast.Mult, ast.Pow: ast.Mult}
_LOG_CALLS = {"print", "log", "debug", "info", "warning", "warn", "error", "exception", "critical"}


def _is_log_call(stmt):
    if not isinstance(stmt, ast.Expr) or not isinstance(stmt.value, ast.Call):
        return False
    f = stmt.value.func
    name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
    return name in _LOG_CALLS


def _sites(fn):
    """(kind, path, line, description) for every mutable site in `fn`."""
    sites = []
    for node in ast.walk(fn):
        line = getattr(node, "lineno", fn.lineno)
        if isinstance(node, ast.Compare):
            for i, op in enumerate(node.ops):
                if type(op) in _FLIP:
                    sites.append(("boundary", node, i, line, f"{type(op).__name__} -> {_FLIP[type(op)].__name__}"))
        elif isinstance(node, ast.Constant) and type(node.value) is int and not isinstance(node.value, bool):
            sites.append(("constant", node, None, line, f"{node.value} -> {node.value + 1}"))
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "range" and node.args:
            sites.append(("off_by_one", node, None, line, "range end - 1"))
        elif isinstance(node, (ast.BinOp, ast.AugAssign)) and type(node.op) in _ARITH:
            sites.append(("arith", node, None, line, f"{type(node.op).__name__} -> {_ARITH[type(node.op)].__name__}"))
        elif isinstance(node, ast.BoolOp):
            sites.append(("logic", node, None, line, "and <-> or"))
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            sites.append(("logic", node, None, line, "drop `not`"))
    for node in ast.walk(fn):
        for field in ("body", "orelse"):
            stmts = getattr(node, field, None)
            if node is fn or not isinstance(stmts, list):
                continue
            for i, st in enumerate(stmts):
                if isinstance(st, (ast.Assign, ast.AugAssign, ast.Expr)) and not _is_log_call(st) and len(stmts) > 0:
                    sites.append(("drop", node, (field, i), st.lineno, f"drop statement on line {st.lineno}"))
    for i, st in enumerate(fn.body):
        if isinstance(st, (ast.Assign, ast.AugAssign, ast.Expr)) and not _is_log_call(st) \
                and not (isinstance(st, ast.Expr) and isinstance(st.value, ast.Constant)):
            sites.append(("drop", fn, ("body", i), st.lineno, f"drop statement on line {st.lineno}"))
    return sites


def _apply(kind, node, extra):
    if kind == "boundary":
        node.ops[extra] = _FLIP[type(node.ops[extra])]()
    elif kind == "constant":
        node.value = node.value + 1
    elif kind == "off_by_one":
        last = node.args[-1] if len(node.args) <= 2 else node.args[1]
        idx = node.args.index(last)
        node.args[idx] = ast.BinOp(left=last, op=ast.Sub(), right=ast.Constant(1))
    elif kind == "arith":
        node.op = _ARITH[type(node.op)]()
    elif kind == "logic":
        if isinstance(node, ast.BoolOp):
            node.op = ast.Or() if isinstance(node.op, ast.And) else ast.And()
        else:
            return "unary"
    elif kind == "drop":
        field, i = extra
        getattr(node, field)[i] = ast.Pass()


def _unwrap_not(tree, target):
    class T(ast.NodeTransformer):
        def visit_UnaryOp(self, n):
            self.generic_visit(n)
            return n.operand if n is target else n
    return T().visit(tree)


def plant(source, count=3, seed=0, first_line=1):
    """Seeded mutants of the function, whose source begins in `first_line` of
    its file: catalogue order, round-robin over kinds, spread across the
    function, no-op mutants dropped."""
    def parsed():
        tree = ast.parse(source)
        return ast.increment_lineno(tree, first_line - 1)
    base_tree = parsed()
    fn = base_tree.body[0]
    reference = ast.unparse(base_tree)
    rng = random.Random(seed)
    sites = _sites(fn)
    by_kind = {k: [i for i, s in enumerate(sites) if s[0] == k] for k in KINDS}
    for k in by_kind:
        rng.shuffle(by_kind[k])
    chosen_lines = []
    out = []
    rounds = 0
    while len(out) < count and any(by_kind.values()) and rounds < 64:
        rounds += 1
        for kind in KINDS:
            if len(out) >= count:
                break
            cand = by_kind[kind]
            if not cand:
                continue
            # farthest from already chosen lines; seeded ties (shuffled order)
            best = max(cand, key=lambda i: min([abs(sites[i][3] - ln) for ln in chosen_lines] or [1 << 30]))
            cand.remove(best)
            tree = parsed()
            msites = _sites(tree.body[0])
            if best >= len(msites):
                continue
            k, node, extra, line, desc = msites[best]
            if _apply(k, node, extra) == "unary":
                tree = _unwrap_not(tree, node)
            ast.fix_missing_locations(tree)
            try:
                text = ast.unparse(tree)
                compile(text, "<mutant>", "exec")
            except Exception:  # noqa: BLE001
                continue
            if text == reference or any(m["source"] == text for m in out):
                continue
            chosen_lines.append(line)
            out.append({"kind": kind, "line": line, "description": f"{kind}: {desc}", "source": text})
    return out
