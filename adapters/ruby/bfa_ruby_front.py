"""Ruby front-end: a Ruby method (as Ripper's S-expression) to the annotated
Python that BFA's lowering reads, keeping Ruby's semantics.

Types come from the method's signature comment, in RBS-inline style

    #: (Array[Float], Float) -> Integer
    def self.count_above(xs, floor)

or YARD tags (`# @param xs [Array<Float>]`, `# @return [Integer]`). Integer
is `bigint` (fallback past int64), Float `f64`, `bool`, Array[Integer] /
Array[Float] slices (mutable when the method assigns elements) and String a
byte slice read with bytesize/getbyte/each_byte; `void` (or `nil`) is a
method whose value is nil. The boundary glue checks every type exactly at
run time, so a wrong signature costs speed, never correctness.

What is translated, and how Ruby differs from Python where it matters:

* Integer `/` and `%` floor like Python; Float `/` is IEEE (x/0.0 is
  Infinity, not an error): `_bfa_div`. Float `%` is declined (Ruby and
  Python differ on the sign of a zero remainder).
* Conditions: only nil and false are false in Ruby, so a number is always
  true (`_bfa_truthy`); `!x` and `&&`/`||` are translated only for booleans.
* The last expression is the method's value (explicit `return` added).
* Blocks: `each`, `each_with_index`, `each_index`, `each_byte`, `times`,
  `upto`, `downto`, ranges `(a...b).each` / `for i in a..b`, `while`,
  `until`, `loop`. A variable first assigned inside a block is fresh in
  every iteration (`_bfa_unset`) and is not visible after it; block
  parameters are renamed so they never clobber an outer variable.
* Calls: abs, to_f, to_i, truncate, floor, ceil, nan?, finite?, zero?,
  even?, odd?, positive?, negative?, size, length, empty?, first, last,
  bytesize, getbyte, Math.sqrt; sum/min/max of Integer arrays (Float
  arrays sum with compensation and compare NaN with an error in Ruby, so
  those stay Ruby).
* Constants: literal Integer/Float constants of the method's module (and
  top-level ones), re-checked by the glue on every call; Float::INFINITY.

Anything else is declined with a reason.
"""

import keyword
import math
import re

PY_RESERVED = set(keyword.kwlist) | {"len", "range", "abs", "min", "max", "int", "float", "bool", "sum", "math"}


class Unsupported(Exception):
    pass


# --------------------------------------------------------------- the tree
def is_node(x, *types):
    return isinstance(x, list) and x and isinstance(x[0], str) and (not types or x[0] in types)


def tok(x):
    """(kind, text, line) of a token leaf like ["@ident", "x", [3, 4]]."""
    if is_node(x) and x[0].startswith("@") and len(x) >= 3:
        return x[0], x[1], x[2][0]
    return None


def first_line(x):
    if is_node(x) and x[0].startswith("@") and len(x) >= 3 and isinstance(x[2], list):
        return x[2][0]
    if isinstance(x, list):
        for y in x:
            ln = first_line(y)
            if ln:
                return ln
    return None


def stmts_of(x):
    """A statement list (Ripper uses bare lists, bodystmt and void_stmt)."""
    if x is None:
        return []
    if is_node(x, "bodystmt"):
        if any(x[2:5]):
            raise Unsupported("rescue/else/ensure in a method body is not supported")
        x = x[1]
    if is_node(x):
        x = [x]
    return [s for s in x if not is_node(s, "void_stmt")]


# ------------------------------------------------------------ signatures
def ruby_type(t):
    """RBS/YARD type text -> BFA type."""
    t = t.strip().replace(" ", "")
    simple = {"Integer": "bigint", "Float": "f64", "bool": "bool", "Boolean": "bool", "TrueClass|FalseClass": "bool",
              "true|false": "bool", "String": "slice<u8>", "void": "void", "nil": "void", "NilClass": "void"}
    if t in simple:
        return simple[t]
    m = re.fullmatch(r"Array[\[<](Integer|Float)[\]>]", t)
    if m:
        return "slice<bigint>" if m.group(1) == "Integer" else "slice<f64>"
    raise Unsupported(f"type `{t}` is not supported (Integer, Float, bool, String, Array[Integer], Array[Float])")


def split_top(s, sep=","):
    out, depth, cur = [], 0, ""
    for c in s:
        if c in "[(<{":
            depth += 1
        elif c in "])>}":
            depth -= 1
        if c == sep and depth == 0:
            out.append(cur)
            cur = ""
        else:
            cur += c
    if cur.strip():
        out.append(cur)
    return out


def signature(lines, def_line, names):
    """(param types, return type) from the comment block above line `def_line`."""
    block = []
    i = def_line - 2
    while i >= 0 and lines[i].strip().startswith("#"):
        block.insert(0, lines[i].strip().lstrip("#").strip())
        i -= 1
    for b in block:
        if b.startswith(":"):  # RBS inline: `#: (A, B) -> R`
            m = re.fullmatch(r":\s*\((.*)\)\s*->\s*(.+)", b)
            if not m:
                raise Unsupported(f"cannot read the signature `#{b}`")
            args = [a.strip() for a in split_top(m.group(1))]
            # `Array[Float] xs` names the parameter; the name is optional
            types = [a.rsplit(" ", 1)[0] if " " in a and not a.endswith("]") else a for a in args]
            if len(types) != len(names):
                raise Unsupported(f"the signature has {len(types)} parameter(s), the method {len(names)}")
            return [ruby_type(t) for t in types], ruby_type(m.group(2))
    params, ret = {}, None
    for b in block:
        m = re.match(r"@param\s+(\w+)\s+\[([^\]]+\]?)\]", b) or re.match(r"@param\s+\[([^\]]+\]?)\]\s+(\w+)", b)
        if m and b.split()[1].startswith("["):
            params[m.group(2)] = ruby_type(m.group(1))
        elif m:
            params[m.group(1)] = ruby_type(m.group(2))
        m = re.match(r"@return\s+\[([^\]]+\]?)\]", b)
        if m:
            ret = ruby_type(m.group(1))
    if params or ret:
        missing = [n for n in names if n not in params]
        if missing:
            raise Unsupported(f"no @param type for {', '.join(missing)}")
        return [params[n] for n in names], ret or "void"
    raise Unsupported("no signature: add `#: (Type, ...) -> Type` (RBS inline) or YARD @param/@return "
                      "tags above the method")


# -------------------------------------------------------------- discovery
def defs(sexp, def_ranges):
    """Every method definition: dict(function, owner, name, singleton, private,
    line, end_line, node, namespace)."""
    out = []
    ends = {a: b for a, b in def_ranges}

    def ns_name(ref):
        if is_node(ref, "const_ref"):
            return tok(ref[1])[1]
        if is_node(ref, "const_path_ref"):
            return ns_name(ref[1]) + "::" + tok(ref[2])[1]
        if is_node(ref, "var_ref") and tok(ref[1]):
            return tok(ref[1])[1]
        if is_node(ref, "top_const_ref"):
            return tok(ref[1])[1]
        raise Unsupported("namespace")

    def walk(stmts, ns, singleton_block, state):
        for s in stmts:
            if is_node(s, "module", "class"):
                try:
                    name = ns_name(s[1])
                except Unsupported:
                    continue
                full = "::".join(ns + [name])
                body = s[-1]
                walk(stmts_of_loose(body), full.split("::"), False, {"module_function": False, "private": False})
            elif is_node(s, "sclass") and is_node(s[1], "var_ref") and tok(s[1][1]) and tok(s[1][1])[1] == "self":
                walk(stmts_of_loose(s[2]), ns, True, {"module_function": False, "private": False})
            elif is_node(s, "vcall", "var_ref") and tok(s[1]) and tok(s[1])[1] in ("module_function", "private",
                                                                                        "public"):
                word = tok(s[1])[1]
                state["module_function"] = word == "module_function"
                state["private"] = word == "private"
            elif is_node(s, "def", "defs"):
                if s[0] == "defs":
                    recv = s[1]
                    if not (is_node(recv, "var_ref") and tok(recv[1]) and tok(recv[1])[1] == "self"):
                        continue
                    name_tok = s[3]
                    single = True
                else:
                    name_tok = s[1]
                    single = singleton_block or state["module_function"]
                kind, name, line = tok(name_tok)
                owner = "::".join(ns) if ns else "Object"
                fid = f"{owner}.{name}" if single else f"{owner}#{name}"
                private = (not ns and not single) or (state["private"] and not single)
                out.append({"function": fid, "owner": owner, "name": name, "singleton": single, "private": private,
                            "line": line, "end_line": ends.get(line, line), "node": s})

    def stmts_of_loose(x):
        if is_node(x, "bodystmt"):
            x = x[1]
        if is_node(x):
            x = [x]
        return [s for s in (x or []) if isinstance(s, list)]

    walk(stmts_of_loose(sexp[1]) if is_node(sexp, "program") else [], [], False,
         {"module_function": False, "private": False})
    return out


def module_consts(sexp, owner):
    """Literal constants assigned in module `owner` (and at top level): name -> value."""
    out = {"": {}, owner: {}}

    def walk(stmts, ns):
        for s in stmts:
            if is_node(s, "module", "class"):
                ref = s[1]
                name = tok(ref[1])[1] if is_node(ref, "const_ref") and tok(ref[1]) else None
                if name:
                    body = s[-1]
                    body = body[1] if is_node(body, "bodystmt") else body
                    walk([b for b in (body or []) if isinstance(b, list)], ns + [name])
            elif is_node(s, "assign") and is_node(s[1], "var_field") and tok(s[1][1]) and tok(s[1][1])[0] == "@const":
                key = "::".join(ns)
                if key in out:
                    try:
                        out[key][tok(s[1][1])[1]] = const_value(s[2], out[key], out[""])
                    except Unsupported:
                        pass

    walk([b for b in (sexp[1] or [])], [])
    return out[owner], out[""]


def int_literal(text):
    t = text.replace("_", "")
    if re.fullmatch(r"0[0-7]+", t):
        return int(t[1:], 8)
    if re.fullmatch(r"0[dD]\d+", t):
        return int(t[2:])
    return int(t, 0)


def const_value(x, own, top):
    """Value of a constant expression made of literals and earlier constants."""
    if tok(x) and tok(x)[0] == "@int":
        return int_literal(tok(x)[1])
    if tok(x) and tok(x)[0] == "@float":
        return float(tok(x)[1].replace("_", ""))
    if is_node(x, "unary") and x[1] in ("-@", "+@"):
        v = const_value(x[2], own, top)
        return -v if x[1] == "-@" else v
    if is_node(x, "var_ref") and tok(x[1]) and tok(x[1])[0] == "@const":
        n = tok(x[1])[1]
        if n in own:
            return own[n]
        if n in top:
            return top[n]
    if is_node(x, "paren"):
        inner = stmts_of(x[1])
        if len(inner) == 1:
            return const_value(inner[0], own, top)
    if is_node(x, "binary"):
        a, b = const_value(x[1], own, top), const_value(x[3], own, top)
        op = x[2]
        if op in ("+", "-", "*") or (op in ("<<", "|", "&", "^") and type(a) is int and type(b) is int):
            r = {"+": a + b, "-": a - b, "*": a * b}.get(op) if op in ("+", "-", "*") else \
                {"<<": a << b if 0 <= b < 128 else None, "|": a | b, "&": a & b, "^": a ^ b}[op]
            if r is not None:
                return r
    raise Unsupported("not a literal constant")


# ------------------------------------------------------------- translation
INT_ONLY = {m: ("Integer",) for m in ("even?", "odd?", "succ", "pred")}
FLOAT_ONLY = {m: ("Float",) for m in ("nan?",)}
KINDS = {"bigint": "Integer", "f64": "Float", "slice<bigint>": "Integer", "slice<f64>": "Float"}
INT_OPS = {"+": "+", "-": "-", "*": "*", "**": "**", "&": "&", "|": "|", "^": "^", "<<": "<<", ">>": ">>"}
CMP_OPS = {"<", "<=", ">", ">=", "==", "!="}


def body_of(node):
    return node[3] if node[0] == "def" else node[5]


def more_than_read(node):
    """The identifiers that are more than a variable read somewhere: assigned, or a parameter of a block."""
    out, stack = set(), [node]
    while stack:
        x = stack.pop()
        if tok(x):
            out.add(tok(x)[1])
        elif isinstance(x, list) and not is_node(x, "var_ref"):
            stack.extend(x)
    return out


class Translator:
    def __init__(self, d, params, types, consts, lines):
        self.d = d
        self.types = dict(zip(params, types))
        self.consts = consts           # ruby name -> value
        self.used_consts = {}          # python name -> value
        self.core = set()              # ("Integer#+", ...) core methods relied on
        self.unsure = more_than_read(body_of(d["node"]))
        self.out = []                  # (indent, text, ruby line)
        self.lines = lines
        self.counter = 0
        self.scopes = [{"vars": set(params), "renames": {}}]
        self.params = params
        self.mutated = set()
        self.loop_depth = 0

    def fail(self, node, msg):
        ln = first_line(node)
        raise Unsupported(f"line {ln}: {msg}" if ln else msg)

    def emit(self, indent, text, line):
        self.out.append((indent, text, line))

    # -- variables and scopes
    def fresh(self, base):
        self.counter += 1
        return f"{base}__b{self.counter}"

    def pyname(self, ruby):
        for sc in reversed(self.scopes):
            if ruby in sc["renames"]:
                return sc["renames"][ruby]
        return ruby + "_" if ruby in PY_RESERVED or ruby.startswith("_bfa") else ruby

    def known(self, ruby):
        return any(ruby in sc["vars"] or ruby in sc["renames"] for sc in self.scopes)

    def assign_target(self, name, node):
        """A local being assigned: declared in the current scope if new."""
        if not self.known(name):
            sc = self.scopes[-1]
            if len(self.scopes) > 1:
                py = self.fresh(name)
                sc["renames"][name] = py
                sc.setdefault("fresh", []).append(py)
            sc["vars"].add(name)
        if name in self.params and self.types[name].startswith("slice"):
            self.fail(node, f"rebinding the array parameter `{name}`")
        return self.pyname(name)

    # -- statements
    def body(self, stmts, indent, value):
        """Statements; with `value`, the last one is the block's value and is returned."""
        stmts = list(stmts)
        if not stmts:
            if value:
                self.emit(indent, "return None", None)
            else:
                self.emit(indent, "pass", None)
            return
        for i, s in enumerate(stmts):
            last = value and i == len(stmts) - 1
            self.stmt(s, indent, last)

    def stmt(self, s, ind, ret=False):
        t = s[0]
        ln = first_line(s)
        if t in ("assign", "opassign"):
            self.assignment(s, ind)
            if ret:
                self.emit(ind, f"return {self.target_expr(s[1])}", ln)
            return
        if t in ("if", "unless", "if_mod", "unless_mod"):
            self.if_stmt(s, ind, ret)
            return
        if t in ("while", "until", "while_mod", "until_mod"):
            if t.endswith("_mod") and is_node(s[2], "begin"):
                self.fail(s, "`begin ... end while` loops are not supported")
            cond = self.cond(s[1])
            if t.startswith("until"):
                cond = f"not ({cond})"
            self.emit(ind, f"while {cond}:", ln)
            self.loop(stmts_of(s[2]) if not t.endswith("_mod") else [s[2]], ind + 1, [])
            if ret:
                self.emit(ind, "return None", ln)
            return
        if t == "for":
            self.for_stmt(s, ind)
            if ret:
                self.fail(s, "a `for` loop as the method's value (it returns the collection); end with `nil` "
                             "or a value")
            return
        if t == "method_add_block":
            self.block_call(s, ind)
            if ret:
                self.fail(s, "an iterator as the method's last expression returns its receiver; end the method "
                             "with `nil` (or the value) to port it")
            return
        if t == "return":
            vals = s[1][1] if is_node(s[1], "args_add_block") else s[1]
            if len(vals) != 1:
                self.fail(s, "`return a, b` returns an array; not supported")
            self.emit(ind, f"return {self.expr(vals[0])}", ln)
            return
        if t == "return0":
            self.emit(ind, "return None", ln)
            return
        if t == "break":
            if s[1] and (s[1] != [] and not (is_node(s[1], "args_add_block") and not s[1][1])):
                self.fail(s, "`break value` is not supported")
            self.emit(ind, "break", ln)
            return
        if t == "next":
            if s[1] and (s[1] != [] and not (is_node(s[1], "args_add_block") and not s[1][1])):
                self.fail(s, "`next value` is not supported")
            self.emit(ind, "continue", ln)
            if ret:
                self.fail(s, "`next` as the method's value")
            return
        if t == "var_ref" and tok(s[1]) and tok(s[1])[1] == "nil":
            self.emit(ind, "return None" if ret else "pass", ln)
            return
        if t == "massign":
            self.fail(s, "multiple assignment is not supported")
        if ret:
            self.emit(ind, f"return {self.expr(s)}", ln)
            return
        self.fail(s, f"`{t}` as a statement is not supported")

    def assignment(self, s, ind):
        ln = first_line(s)
        target = s[1]
        if s[0] == "opassign":
            op = tok(s[2])[1]
            if op in ("||=", "&&="):
                self.fail(s, f"`{op}` is not supported")
            base = op[:-1]
            value_src = self.binop(base, target_as_read(target), s[3], s)
        else:
            value_src = self.expr(s[2])
        if is_node(target, "var_field"):
            k = tok(target[1])
            if not k or k[0] != "@ident":
                self.fail(s, "only local variables and array elements can be assigned")
            name = self.assign_target(k[1], s)
            self.emit(ind, f"{name} = {value_src}", ln)
            return
        if is_node(target, "aref_field"):
            arr = target[1]
            if not (is_node(arr, "var_ref", "vcall") and tok(arr[1]) and tok(arr[1])[1] in self.params
                    and self.types[tok(arr[1])[1]].startswith("slice<") and self.types[tok(arr[1])[1]] != "slice<u8>"):
                self.fail(s, "only elements of Array parameters can be assigned")
            self.mutated.add(tok(arr[1])[1])
            self.core.add("Array#[]=")
            idx = self.index_args(target[2], s)
            self.emit(ind, f"{self.pyname(tok(arr[1])[1])}[{idx}] = {value_src}", ln)
            return
        self.fail(s, "unsupported assignment target")

    def target_expr(self, target):
        if is_node(target, "var_field"):
            return self.pyname(tok(target[1])[1])
        arr = target[1]
        return f"{self.pyname(tok(arr[1])[1])}[{self.index_args(target[2], target)}]"

    def if_stmt(self, s, ind, ret, kw="if"):
        t = s[0]
        ln = first_line(s)
        cond = self.cond(s[1])
        if t.startswith("unless"):
            cond = f"not ({cond})"
        if t.endswith("_mod"):
            self.emit(ind, f"{kw} {cond}:", ln)
            self.scoped(lambda: self.stmt(s[2], ind + 1, ret))
            if ret:
                self.emit(ind, "else:", ln)
                self.emit(ind + 1, "return None", ln)
            return
        self.emit(ind, f"{kw} {cond}:", ln)
        self.scoped(lambda: self.body(stmts_of(s[2]), ind + 1, ret))
        rest = s[3] if len(s) > 3 else None
        if is_node(rest, "elsif"):
            self.if_stmt(["if"] + rest[1:], ind, ret, kw="elif")
        elif is_node(rest, "else"):
            self.emit(ind, "else:", ln)
            self.scoped(lambda: self.body(stmts_of(rest[1]), ind + 1, ret))
        elif ret:
            self.emit(ind, "else:", ln)
            self.emit(ind + 1, "return None", ln)

    def scoped(self, fn):
        """if/else bodies share the method's scope in Ruby: no new scope."""
        fn()

    # -- loops
    def loop(self, stmts, ind, fresh_vars):
        self.loop_depth += 1
        try:
            self.body(stmts, ind, False)
        finally:
            self.loop_depth -= 1

    def block_scope(self, params, stmts, ind, header, before=()):
        """A Ruby block: its parameters and first-assigned locals are its own."""
        sc = {"vars": set(), "renames": {}}
        self.scopes.append(sc)
        try:
            names = []
            for p in params:
                py = self.fresh(p)
                sc["renames"][p] = py
                sc["vars"].add(p)
                names.append(py)
            self.emit(ind, header(names), None)
            start = len(self.out)
            for line in before:
                self.emit(ind + 1, line(names), None)
            self.loop(stmts, ind + 1, [])
            fresh = sc.get("fresh", [])
            if fresh:
                # Ruby makes them anew each iteration: nothing carries over.
                self.out.insert(start, (ind + 1, f"_bfa_unset({', '.join(fresh)})", None))
        finally:
            self.scopes.pop()

    def block_params(self, blk):
        bv = blk[1]
        if bv is None or bv is False:
            return []
        params = bv[1]
        if not is_node(params, "params") or any(params[2:]):
            self.fail(blk, "block parameters must be plain names")
        return [tok(p)[1] for p in (params[1] or [])]

    def block_call(self, s, ind):
        call, blk = s[1], s[2]
        if not is_node(blk, "do_block", "brace_block"):
            self.fail(s, "unsupported block")
        params = self.block_params(blk)
        stmts = stmts_of(blk[2]) if is_node(blk, "do_block") else stmts_of(blk[2])
        recv, meth, args = self.call_parts(call)
        if recv is None:
            if meth == "loop" and not args and not params:
                self.core.add("Kernel#loop")
                self.block_scope([], stmts, ind, lambda n: "while True:")
                return
            self.fail(s, f"`{meth}` with a block is not supported")
        ln = first_line(s)

        def need(n):
            if len(params) != n:
                self.fail(s, f"`{meth}` takes {n} block parameter(s) here")
        rng = self.range_of(recv)
        if meth == "each" and rng is not None:
            lo, hi = rng
            if len(params) > 1:
                self.fail(s, "one block parameter")
            ps = params or ["_"]
            self.block_scope(ps, stmts, ind, lambda n: f"for {n[0]} in range({lo}, {hi}):")
            return
        if meth in ("each", "each_byte") and not args:
            arr = self.seq_name(recv, s, bytes_ok=(meth == "each_byte"))
            if meth == "each" and self.types[arr] == "slice<u8>":
                self.fail(s, "use each_byte to iterate a String's bytes")
            self.core.add("String#each_byte" if meth == "each_byte" else "Array#each")
            need(1)
            self.block_scope(params, stmts, ind, lambda n: f"for {n[0]} in {self.pyname(arr)}:")
            return
        if meth == "each_with_index" and not args:
            arr = self.seq_name(recv, s)
            self.core.update(("Array#each_with_index", "Array#each"))
            need(2)
            a = self.pyname(arr)
            self.block_scope(params, stmts, ind, lambda n: f"for {n[1]} in range(len({a})):",
                             before=[lambda n: f"{n[0]} = {a}[{n[1]}]"])
            return
        if meth == "each_index" and not args:
            arr = self.seq_name(recv, s)
            self.core.add("Array#each_index")
            need(1)
            self.block_scope(params, stmts, ind, lambda n: f"for {n[0]} in range(len({self.pyname(arr)})):")
            return
        if meth == "times" and not args:
            n_src = f"_bfa_int({self.expr(recv)})"
            self.core.add("Integer#times")
            if len(params) > 1:
                self.fail(s, "one block parameter")
            self.block_scope(params or ["_"], stmts, ind, lambda n: f"for {n[0]} in range({n_src}):")
            return
        if meth in ("upto", "downto") and len(args) == 1:
            lo = f"_bfa_int({self.expr(recv)})"
            hi = f"_bfa_int({self.expr(args[0])})"
            self.core.add(f"Integer#{meth}")
            if len(params) > 1:
                self.fail(s, "one block parameter")
            header = (lambda n: f"for {n[0]} in range({lo}, {hi} + 1):") if meth == "upto" else \
                (lambda n: f"for {n[0]} in range({lo}, {hi} - 1, -1):")
            self.block_scope(params or ["_"], stmts, ind, header)
            return
        self.fail(s, f"`.{meth}` with a block is not supported")
        _ = ln

    def for_stmt(self, s, ind):
        var = s[1]
        if not is_node(var, "var_field") or not tok(var[1]) or tok(var[1])[0] != "@ident":
            self.fail(s, "`for` needs one loop variable")
        name = self.assign_target(tok(var[1])[1], s)
        it = s[2]
        rng = self.range_of(it)
        if rng is not None:
            header = f"for {name} in range({rng[0]}, {rng[1]}):"
        else:
            arr = self.seq_name(it, s)
            self.core.add("Array#each")
            header = f"for {name} in {self.pyname(arr)}:"
        self.emit(ind, header, first_line(s))
        self.loop(stmts_of(s[3]), ind + 1, [])

    def range_of(self, x):
        """(lo, hi) Python range bounds for `(a...b)` / `(a..b)`, else None."""
        while is_node(x, "paren"):
            inner = stmts_of(x[1])
            if len(inner) != 1:
                return None
            x = inner[0]
        if is_node(x, "dot2", "dot3"):
            if x[1] is None or x[2] is None:
                self.fail(x, "endless ranges are not supported")
            lo, hi = f"_bfa_int({self.expr(x[1])})", f"_bfa_int({self.expr(x[2])})"
            self.core.add("Range#each")
            return lo, (hi if x[0] == "dot3" else f"{hi} + 1")
        return None

    def seq_name(self, x, node, bytes_ok=False):
        if is_node(x, "var_ref", "vcall") and tok(x[1]) and tok(x[1])[1] in self.params:
            n = tok(x[1])[1]
            t = self.types[n]
            if t.startswith("slice<") and (t != "slice<u8>" or bytes_ok):
                return n
        self.fail(node, "only Array parameters can be iterated" + (" (String parameters with each_byte)"
                                                                   if bytes_ok else ""))

    # -- expressions
    def cond(self, x):
        if self.is_bool(x):
            return self.expr(x)
        return f"_bfa_truthy({self.expr(x)})"

    def is_bool(self, x):
        while is_node(x, "paren") and len(stmts_of(x[1])) == 1:
            x = stmts_of(x[1])[0]
        if is_node(x, "binary") and (x[2] in CMP_OPS or x[2] in ("&&", "||", "and", "or")):
            return True
        if is_node(x, "unary") and x[1] in ("!", "not"):
            return True
        if is_node(x, "var_ref") and tok(x[1]) and tok(x[1])[1] in ("true", "false"):
            return True
        if is_node(x, "call") and tok(x[3]) and tok(x[3])[1] in ("nan?", "finite?", "zero?", "even?", "odd?",
                                                                    "positive?", "negative?", "empty?"):
            return True
        n = self.local_of(x)
        return n is not None and self.types.get(n) == "bool"

    def kind(self, x):
        """"Integer" or "Float" for a value that is surely one, else None."""
        while is_node(x, "paren") and len(stmts_of(x[1])) == 1:
            x = stmts_of(x[1])[0]
        if tok(x):
            return {"@int": "Integer", "@float": "Float"}.get(tok(x)[0])
        n = self.local_of(x[1] if is_node(x, "aref") else x)
        if n is not None:
            return KINDS.get(self.types[n]) if n in self.params and n not in self.unsure else None
        if is_node(x, "unary") and x[1] in ("-@", "+@"):
            return self.kind(x[2])
        if is_node(x, "binary") and x[2] in ("+", "-", "*", "/"):
            both = {self.kind(x[1]), self.kind(x[3])}
            return "Float" if "Float" in both else "Integer" if both == {"Integer"} else None
        if is_node(x, "call") and tok(x[3]) and tok(x[3])[1] in ("abs", "magnitude"):
            return self.kind(x[1])
        return None

    def local_of(self, x):
        if is_node(x, "var_ref", "vcall") and tok(x[1]) and tok(x[1])[0] == "@ident":
            return tok(x[1])[1]
        return None

    def expr(self, x):
        if x is None:
            self.fail(x, "missing expression")
        k = tok(x)
        if k:
            kind, text, _ = k
            if kind == "@int":
                return str(int_literal(text))
            if kind == "@float":
                v = float(text.replace("_", ""))
                return repr(v) if math.isfinite(v) else "1e999"
            self.fail(x, f"literal {text!r} is not supported")
        t = x[0]
        if t == "paren":
            inner = stmts_of(x[1])
            if len(inner) != 1:
                self.fail(x, "a parenthesised sequence of statements")
            return f"({self.expr(inner[0])})"
        if t in ("var_ref", "vcall"):
            kind, name, _ = tok(x[1])
            if kind == "@kw":
                if name in ("true", "false"):
                    return name.capitalize()
                self.fail(x, f"`{name}` is not supported in a kernel")
            if kind == "@ident":
                if not self.known(name):
                    self.fail(x, f"`{name}` is a method call; only local variables and parameters are supported")
                return self.pyname(name)
            if kind == "@const":
                return self.const_ref(name, x)
            if kind in ("@ivar", "@gvar", "@cvar"):
                self.fail(x, f"`{name}` reads state outside the method")
            self.fail(x, f"`{name}` is not supported")
        if t == "const_path_ref":
            base, name = x[1], tok(x[2])[1]
            if is_node(base, "var_ref") and tok(base[1]) and tok(base[1])[1] == "Float" and name == "INFINITY":
                return "1e999"
            self.fail(x, f"constant path `{name}` is not supported")
        if t == "unary":
            op = x[1]
            if op in ("!", "not"):
                if not self.is_bool(x[2]):
                    self.fail(x, "`!` on a value that may not be a boolean (Ruby: only nil and false are false)")
                return f"(not {self.expr(x[2])})"
            if op == "-@":
                self.numeric("-@", of=x[2])
                return f"(-{self.expr(x[2])})"
            if op == "+@":
                self.numeric("+@", of=x[2])
                return f"(+{self.expr(x[2])})"
            if op == "~":
                self.numeric("~", classes=("Integer",))
                return f"(~_bfa_int({self.expr(x[2])}))"
            self.fail(x, f"unary {op}")
        if t == "binary":
            return self.binop(x[2], x[1], x[3], x)
        if t == "ifop":
            if not self.is_bool(x[1]):
                c = f"_bfa_truthy({self.expr(x[1])})"
            else:
                c = self.expr(x[1])
            return f"({self.expr(x[2])} if {c} else {self.expr(x[3])})"
        if t == "aref":
            arr = x[1]
            n = self.local_of(arr)
            if n is None or n not in self.params or not self.types[n].startswith("slice<") \
                    or self.types[n] == "slice<u8>":
                self.fail(x, "only Array parameters can be indexed (String bytes: getbyte)")
            self.core.add("Array#[]")
            return f"{self.pyname(n)}[{self.index_args(x[2], x)}]"
        if t in ("call", "method_add_arg"):
            return self.method_call(x)
        if t == "dot2" or t == "dot3":
            self.fail(x, "a range is only supported as a loop's range")
        if t == "string_literal":
            self.fail(x, "strings are not supported in a kernel")
        self.fail(x, f"`{t}` is not supported")

    def const_ref(self, name, node):
        if name not in self.consts:
            self.fail(node, f"constant `{name}` is not a literal Integer or Float constant of this module")
        v = self.consts[name]
        py = "C_" + name
        self.used_consts[py] = (name, v)
        return py

    def index_args(self, args, node):
        vals = args[1] if is_node(args, "args_add_block") else args
        if not isinstance(vals, list) or len(vals) != 1:
            self.fail(node, "one index")
        return f"_bfa_int({self.expr(vals[0])})"

    def numeric(self, *methods, classes=("Integer", "Float"), of=None):
        """The kernel relies on these methods, called on the value `of`."""
        kind = self.kind(of) if len(classes) > 1 else None
        self.core.update(f"{c}#{m}" for c in ((kind,) if kind else classes) for m in methods)

    def binop(self, op, left, right, node):
        a = self.expr(left) if not isinstance(left, str) else left
        b = self.expr(right)
        if op in CMP_OPS:
            self.numeric(*(("==", "!=") if op == "!=" else (op,)), of=left)
        elif op in ("&", "|", "^", "<<", ">>"):
            self.numeric(op, classes=("Integer",))
        elif op in ("+", "-", "*", "/", "%", "**"):
            self.numeric(op, of=left)
        if op in CMP_OPS:
            return f"({a} {op} {b})"
        if op in ("&&", "and", "||", "or"):
            if not (self.is_bool(left) if not isinstance(left, str) else True) or not self.is_bool(right):
                self.fail(node, f"`{op}` on values that may not be booleans (Ruby returns an operand)")
            return f"({a} {'and' if op in ('&&', 'and') else 'or'} {b})"
        if op == "/":
            return f"_bfa_div({a}, {b})"
        if op == "%":
            return f"_bfa_imod({a}, {b})"
        if op == "**":
            if not (tok(right) and tok(right)[0] == "@int"):
                self.fail(node, "`**` only with a literal Integer exponent")
            return f"({a} ** {b})"
        if op in ("&", "|", "^", "<<", ">>"):
            return f"({a} {op} {b})"
        if op in INT_OPS:
            return f"({a} {op} {b})"
        self.fail(node, f"operator `{op}` is not supported")

    def call_parts(self, x):
        """(receiver node or None, method name, [argument nodes])."""
        args = []
        if is_node(x, "method_add_arg"):
            paren = x[2]
            inner = paren[1] if is_node(paren, "arg_paren") else paren
            if inner is not None:
                vals = inner[1] if is_node(inner, "args_add_block") else inner
                if is_node(inner, "args_add_block") and inner[2]:
                    self.fail(x, "block arguments (&blk) are not supported")
                args = list(vals or [])
            x = x[1]
        if is_node(x, "call"):
            period = tok(x[2]) if x[2] and not isinstance(x[2], str) else None
            if period and period[1] == "&.":
                self.fail(x, "`&.` is not supported")
            name = tok(x[3])[1] if tok(x[3]) else None
            if name is None:
                self.fail(x, "unsupported call")
            return x[1], name, args
        if is_node(x, "fcall") or is_node(x, "vcall"):
            return None, tok(x[1])[1], args
        if is_node(x, "command_call", "command"):
            self.fail(x, "calls without parentheses taking arguments are not supported; use parentheses")
        self.fail(x, "unsupported call")

    def method_call(self, x):
        recv, m, args = self.call_parts(x)
        if recv is None:
            self.fail(x, f"call to `{m}` (only methods of numbers, arrays and Math are supported)")
        if is_node(recv, "var_ref") and tok(recv[1]) and tok(recv[1])[1] == "Math":
            if m == "sqrt" and len(args) == 1:
                self.core.add("Math.sqrt")
                return f"math.sqrt({self.expr(args[0])})"
            self.fail(x, f"Math.{m} is not supported")
        n = self.local_of(recv)
        seq = n if n is not None and n in self.params and self.types[n].startswith("slice<") else None
        if seq is not None:
            t = self.types[seq]
            p = self.pyname(seq)
            if t == "slice<u8>":
                if m == "bytesize" and not args:
                    self.core.add("String#bytesize")
                    return f"len({p})"
                if m == "getbyte" and len(args) == 1:
                    self.core.add("String#getbyte")
                    return f"{p}[_bfa_int({self.expr(args[0])})]"
                self.fail(x, f"String#{m} is not supported (bytesize, getbyte, each_byte)")
            if m in ("size", "length") and not args:
                self.core.add(f"Array#{m}")
                return f"len({p})"
            if m == "empty?" and not args:
                self.core.add("Array#empty?")
                return f"(len({p}) == 0)"
            if m == "first" and not args:
                self.core.add("Array#first")
                return f"{p}[0]"
            if m == "last" and not args:
                self.core.add("Array#last")
                return f"{p}[-1]"
            if m in ("sum", "min", "max") and not args:
                if t != "slice<bigint>":
                    self.fail(x, f"Array#{m} of Floats is not lowered (Ruby compensates sums and raises comparing "
                                 "NaN)")
                self.core.add(f"Array#{m}")
                self.numeric("+" if m == "sum" else "<=>", classes=("Integer",))
                return f"{m}({p})"
            self.fail(x, f"Array#{m} is not supported")
        if args and m not in ("fdiv", "div", "modulo", "pow"):
            self.fail(x, f"`.{m}(...)` is not supported")
        v = self.expr(recv)
        simple = {
            "abs": lambda: f"abs({v})", "magnitude": lambda: f"abs({v})",
            "to_f": lambda: f"float({v})",
            "to_i": lambda: f"_bfa_trunc({v})", "to_int": lambda: f"_bfa_trunc({v})",
            "truncate": lambda: f"_bfa_trunc({v})",
            "floor": lambda: f"math.floor({v})", "ceil": lambda: f"math.ceil({v})",
            "nan?": lambda: f"math.isnan(_bfa_float({v}))", "finite?": lambda: f"math.isfinite(_bfa_float({v}))",
            "zero?": lambda: f"({v} == 0)", "positive?": lambda: f"({v} > 0)", "negative?": lambda: f"({v} < 0)",
            "even?": lambda: f"(_bfa_imod(_bfa_int({v}), 2) == 0)",
            "odd?": lambda: f"(_bfa_imod(_bfa_int({v}), 2) == 1)",
            "succ": lambda: f"(_bfa_int({v}) + 1)", "pred": lambda: f"(_bfa_int({v}) - 1)",
        }
        if m in simple and not args:
            self.numeric(m, classes=INT_ONLY.get(m, FLOAT_ONLY.get(m, ("Integer", "Float"))), of=recv)
            return simple[m]()
        if m == "fdiv" and len(args) == 1:
            self.numeric("fdiv", of=recv)
            return f"_bfa_fdiv(float({v}), float({self.expr(args[0])}))"
        if m == "div" and len(args) == 1:
            self.numeric("div", classes=("Integer",))
            return f"_bfa_div(_bfa_int({v}), _bfa_int({self.expr(args[0])}))"
        if m == "modulo" and len(args) == 1:
            self.numeric("modulo", of=recv)
            return f"_bfa_imod({v}, {self.expr(args[0])})"
        self.fail(x, f"`.{m}` is not supported")


def target_as_read(target):
    """`x += 1`: the target as an expression node."""
    if is_node(target, "var_field"):
        return ["var_ref", target[1]]
    if is_node(target, "aref_field"):
        return ["aref", target[1], target[2]]
    return target


def translate(d, src_lines, consts):
    """(python source, contract pieces) for one method definition `d`."""
    node = d["node"]
    params_node = node[2] if node[0] == "def" else node[4]
    if is_node(params_node, "paren"):
        params_node = params_node[1]
    if not is_node(params_node, "params"):
        raise Unsupported("unexpected parameter list")
    if any(params_node[2:]):
        raise Unsupported("only plain positional parameters are supported (no defaults, splats, keywords or "
                          "blocks)")
    names = [tok(p)[1] for p in (params_node[1] or [])]
    types, ret = signature(src_lines, d["line"], names)
    tr = Translator(d, names, types, consts, src_lines)
    stmts = stmts_of(body_of(node))
    tr.body(stmts, 1, ret != "void")
    if ret == "void":
        # A void method's value must be nil: Ruby returns the last expression.
        last = stmts[-1] if stmts else None
        is_nil = last is None or (is_node(last, "var_ref") and tok(last[1]) and tok(last[1])[1] == "nil") \
            or is_node(last, "return0", "while", "until", "while_mod", "until_mod")
        if not is_nil:
            raise Unsupported("a method typed `void` must end with `nil` (Ruby returns its last expression)")
    params = []
    for n, t in zip(names, types):
        if t.startswith("slice<") and n in tr.mutated:
            t = "mut_" + t
        params.append({"name": n, "type": t})
    pynames = {n: tr.pyname(n) for n in names}
    lines = [f"def {re.sub(r'[^A-Za-z0-9_]', '_', d['name'])}({', '.join(pynames[n] for n in names)}):"]
    line_map = {1: d["line"]}
    for ind, text, ln in tr.out:
        lines.append("    " * ind + text)
        if ln:
            line_map[len(lines)] = ln
    py = "\n".join(lines) + "\n"
    # The lowering knows the parameters by the contract's names.
    for n in names:
        if pynames[n] != n:
            raise Unsupported(f"parameter name `{n}` is reserved in the lowering")
    consts_json = {}
    for py_name, (_rname, v) in tr.used_consts.items():
        consts_json[py_name] = {"float": float(v).hex()} if isinstance(v, float) else v
    return py, params, ret, consts_json, {k: v for k, v in sorted(tr.used_consts.items())}, sorted(tr.core), line_map
