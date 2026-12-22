"""Python source as bfa_edits wants it: the functions of a file, which of them two versions differ in, planted bugs and
recipes. Read as syntax trees, changed as text, so that comments and layout stay.

Recipe: `growing-list`. A loop asks `x in seen` and appends to the list `seen`, which nobody else can change by then.
Its items are kept a second time, in a set, and those that can't be hashed in a list. Python defines `in` for lists and
sets alike (the same object, or an equal one), so the answer is the same as long as equal values have equal hashes,
which is what Python asks of every type that has a hash.
"""

import ast
import functools
import io
import re
import sys
import textwrap
import tokenize
import warnings

import bfa_replay
from bfa_recipes import Found
from bfa_text import Unreadable

FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
LOOPS = (ast.For, ast.AsyncFor, ast.While)
COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
# Builtins and methods that read a list they are given, and keep nothing of it but its items.
READERS = {"all", "any", "bool", "dict", "enumerate", "filter", "format", "frozenset", "id", "isinstance", "iter", "len", "list",
           "map", "max", "min", "print", "repr", "reversed", "set", "sorted", "str", "sum", "tuple", "type", "zip"}
READING = {"difference", "extend", "intersection", "issubset", "issuperset", "join", "union", "update", "writelines"}
KEEPING = {"copy", "count", "index", "reverse", "sort"}     # methods of a list that leave it with the same items
SEES_LOCALS = {"dir", "eval", "exec", "locals", "vars"}
NEWLINE = re.compile(r"\r\n?|\n")


class Fn:
    def __init__(self, node, qual, nth, up):
        self.node, self.name, self.qual, self.nth, self.up = node, node.name, qual, nth, up


def shape(node):
    """A syntax tree as text, without the functions inside of it, positions and comments."""
    if isinstance(node, ast.AST):
        return f"{type(node).__name__}({','.join(shape(getattr(node, k, None)) for k in node._fields)})"
    if isinstance(node, list):
        return f"[{','.join(shape(x) for x in node if not isinstance(x, FUNCTIONS))}]"
    return repr(node)


def binds(n):
    """The names that this node gives something to, or declares."""
    if isinstance(n, ast.Name):
        return [] if isinstance(n.ctx, ast.Load) else [n.id]
    if isinstance(n, ast.alias):
        return [(n.asname or n.name).split(".")[0]]
    if isinstance(n, (ast.Global, ast.Nonlocal)):
        return n.names
    if isinstance(n, ast.arg):
        return [n.arg]
    # a function, a class, an exception, what a pattern captures, a type parameter
    return [x for x in (getattr(n, "name", None), getattr(n, "rest", None)) if isinstance(x, str)]


def in_strings(text):
    """The numbers of the lines that begin inside of a string: their indentation is part of it."""
    out, depth, begun = set(), 0, 0
    for tok in tokenize.generate_tokens(io.StringIO(text, newline="").readline):
        name = tokenize.tok_name[tok.type]
        if name == "STRING":
            out.update(range(tok.start[0] + 1, tok.end[0] + 1))
        elif name.endswith("STRING_START"):     # an f-string, from Python 3.12 on
            begun = begun if depth else tok.start[0]
            depth += 1
        elif name.endswith("STRING_END"):
            depth -= 1
            if not depth:
                out.update(range(begun + 1, tok.end[0] + 1))
    return out


def split_lines(text):
    """Lines as Python numbers them (str.splitlines ends one at a form feed, too)."""
    ends = [0] + [m.end() for m in NEWLINE.finditer(text)]
    return [text[a:b] for a, b in zip(ends, ends[1:] + [len(text)]) if a < b]


def parse(text):
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")     # "\d", say, which the project knows about
            return ast.parse(text)
    except SyntaxError as e:
        raise Unreadable(f"line {e.lineno}: {e.msg}") from None
    except (ValueError, RecursionError, MemoryError) as e:
        raise Unreadable(str(e)) from None


class PySource:
    def __init__(self, src, lang="python"):
        self.src, self.lang = src, lang
        mark = src.startswith("\ufeff")
        self.tree = parse(src[mark:])
        self.starts = [int(mark)] + [m.end() for m in NEWLINE.finditer(src)]
        self.nl = "\r\n" if "\r\n" in src else "\n"
        self.functions = []
        seen = {}

        def walk(node, prefix, up):
            for n in ast.iter_child_nodes(node):
                if isinstance(n, FUNCTIONS):
                    qual = prefix + n.name
                    f = Fn(n, qual, seen.get(qual, 0), up)
                    seen[qual] = f.nth + 1
                    self.functions.append(f)
                    walk(n, qual + ".", f)
                else:
                    walk(n, prefix + n.name + "." if isinstance(n, ast.ClassDef) else prefix, up)
        try:
            walk(self.tree, "", None)
        except RecursionError as e:
            raise Unreadable(str(e)) from None

    # -- places
    def at(self, line, col):
        """The offset of a line and a column of it, which Python counts in bytes."""
        a = self.starts[line - 1]
        text = self.src[a:self.starts[line] if line < len(self.starts) else len(self.src)]
        return a + (col if text.isascii() else len(text.encode()[:col].decode()))

    def span(self, node):
        return self.at(node.lineno, node.col_offset), self.at(node.end_lineno, node.end_col_offset)

    def text(self, node):
        return self.src[slice(*self.span(node))]

    def first_line(self, f):
        return min([f.node.lineno] + [d.lineno for d in f.node.decorator_list])

    def name_line(self, f):
        return f.node.lineno

    def last_line(self, f):
        return f.node.end_lineno

    def at_line(self, line):
        """The innermost function around a line."""
        around = [f for f in self.functions if self.first_line(f) <= line <= self.last_line(f)]
        return max(around, key=self.first_line) if around else None

    # -- one function
    @functools.cached_property
    def fixed(self):
        return in_strings(self.src)

    def source_of(self, f):
        """A function with its decorators, moved to the left margin."""
        a, b = self.first_line(f), self.last_line(f)
        indent = self.src[self.starts[f.node.lineno - 1]:self.at(f.node.lineno, f.node.col_offset)]
        lines = split_lines(self.src[self.starts[a - 1]:])[:b - a + 1]
        return "".join(ln if a + i in self.fixed or not ln.strip() else ln.removeprefix(indent) for i, ln in enumerate(lines))

    def replaced(self, f, source):
        """The file with another text for a function, whose decorators stay unless the text brings its own."""
        body = textwrap.dedent(source) if source[:1].isspace() else source
        body = "".join(NEWLINE.sub(self.nl, ln) for ln in split_lines(body.strip("\r\n")))
        if not any(isinstance(n, FUNCTIONS) for n in parse(body).body):
            raise ValueError("the new text of a function is no function")
        first = self.first_line(f) if body.startswith("@") else f.node.lineno
        a, b = self.starts[first - 1], self.starts[f.node.end_lineno] if f.node.end_lineno < len(self.starts) else len(self.src)
        indent = self.src[self.starts[f.node.lineno - 1]:self.at(f.node.lineno, f.node.col_offset)]
        fixed = in_strings(body)
        new = "".join(ln if i in fixed or not ln.strip() else indent + ln for i, ln in enumerate(split_lines(body), 1))
        return self.src[:a] + new + re.search(r"(?:\r\n?|\n)?\Z", self.src[a:b])[0] + self.src[b:]

    def mutants(self, f, count, seed):
        return [{"kind": m["kind"], "line": m["line"], "description": m["description"], "text": self.replaced(f, m["source"])}
                for m in bfa_replay.plant(self.source_of(f), count, seed, self.first_line(f))]

    def private(self, f):
        return bool(f.up) or f.name.startswith("_") and not f.name.endswith("__")

    # -- two versions
    @functools.cached_property
    def imports(self):
        """The top-level imports of modules that come with Python: {what: the names they bind}."""
        out = {}
        for n in self.tree.body:
            names = [n.module] if isinstance(n, ast.ImportFrom) and not n.level else \
                [x.name for x in n.names] if isinstance(n, ast.Import) else []
            if names and all(x.split(".")[0] in sys.stdlib_module_names and x != "__future__" for x in names):
                out[shape(n)] = {(x.asname or x.name).split(".")[0] for x in n.names}
        return out

    def diff(self, new):
        """What bfa_text.diff says of other languages: an edit may import what comes with Python, by a name that the
        module does not use for something else."""
        def parts(t):
            return {(f.qual, f.nth): shape(f.node) for f in t.functions}

        def rest(t):
            return [s for n in t.tree.body if not isinstance(n, FUNCTIONS) for s in [shape(n)] if s not in t.imports]
        try:
            a, b, rest_a, rest_b = parts(self), parts(new), rest(self), rest(new)
        except RecursionError as e:
            raise Unreadable(str(e)) from None
        around = {}
        for f in self.functions + new.functions:
            up, g = [], f.up
            while g:
                up.append((g.qual, g.nth))
                g = g.up
            around[f.qual, f.nth] = up
        came, gone = sorted(set(b) - set(a)), sorted(set(a) - set(b))
        used = {n.id for n in ast.walk(self.tree) if isinstance(n, ast.Name)} | self.bound
        binds = {x for s, names in new.imports.items() if s not in self.imports for x in names}
        return {"changed": sorted(k for k in set(a) & set(b) if a[k] != b[k]),
                "added": [k for k in came if not any(x in came for x in around[k])],
                "removed": [k for k in gone if not any(x in gone for x in around[k])],
                "around": around,
                "module_changed": rest_a != rest_b or bool(set(self.imports) - set(new.imports)) or bool(binds & used)}

    @functools.cached_property
    def bound(self):
        """The names of the module."""
        out = {x for n in ast.walk(self.tree) if isinstance(n, ast.Global) for x in n.names}

        def walk(node):
            for n in ast.iter_child_nodes(node):
                out.update(binds(n))
                if not isinstance(n, (*FUNCTIONS, ast.ClassDef, ast.Lambda)):
                    walk(n)
        walk(self.tree)
        return out

    # -- recipes
    def recipes(self, f):
        try:
            return Lists(self, f).found()
        except (RecursionError, Unreadable):
            return []

    def applied(self, founds):
        out, last, seen = [], 0, set()
        edits = [e for x in founds for e in x.edits]
        for a, b, new in sorted(edits, key=lambda e: e[:2]):    # those at one place in the order they were made
            if a < b and (a, b) in seen:
                continue
            seen.add((a, b))
            out += [self.src[last:a], new]
            last = b
        return "".join(out) + self.src[last:]


class Lists:
    """The recipe for the lists of one function."""

    def __init__(self, t, f):
        self.t, self.fn = t, f.node
        self.parent = {}
        self.uses, self.others = {}, set()      # Names, and what is bound by something else
        self.inner = set()                      # the names used in functions and classes inside
        self.names = set()
        stack = [(self.fn, False)]
        while stack:
            p, inner = stack.pop()
            inner = inner or p is not self.fn and isinstance(p, (*FUNCTIONS, ast.ClassDef, ast.Lambda))
            for field, value in ast.iter_fields(p):
                for i, n in enumerate(value if isinstance(value, list) else [value]):
                    if isinstance(n, ast.AST):
                        self.parent[n] = p, field, i
                        stack.append((n, inner))
            if isinstance(p, ast.Name):
                self.uses.setdefault(p.id, []).append(p)
                if inner:
                    self.inner.add(p.id)
            elif p is not self.fn:
                self.others.update(binds(p))
        self.names = {*self.uses, *self.others}
        whole = f
        while whole.up:
            whole = whole.up
        # A builtin is one only where nobody has given its name to something else.
        self.bound = t.bound.union(*map(binds, ast.walk(whole.node)))

    def found(self):
        if self.names & SEES_LOCALS or self.bound & {"set", "TypeError"}:
            return []
        out = []
        for n in ast.walk(self.fn):
            pairs = []
            if isinstance(n, ast.Assign) and len(n.targets) == 1:
                target = n.targets[0]
                if isinstance(target, ast.Name):
                    pairs = [(target, n.value)]
                elif isinstance(target, (ast.Tuple, ast.List)) and isinstance(n.value, (ast.Tuple, ast.List)) \
                        and len(target.elts) == len(n.value.elts):
                    pairs = list(zip(target.elts, n.value.elts))
            elif isinstance(n, ast.AnnAssign) and n.value:
                pairs = [(n.target, n.value)]
            for name, value in pairs:
                empty = isinstance(value, ast.List) and not value.elts or isinstance(value, ast.Call) and not value.args \
                    and not value.keywords and isinstance(value.func, ast.Name) and value.func.id == "list" and "list" not in self.bound
                if isinstance(name, ast.Name) and empty:
                    try:
                        x = self.growing(name.id, n)
                    except Unreadable:
                        continue
                    if x:
                        out.append(x)
        return sorted(out, key=lambda x: x.edits[0][0])

    # -- what happens to a list
    def use(self, n):
        """What a place that reads the variable does with the list: read, search, grow, change or leak it."""
        p, field, i = self.parent[n]
        if isinstance(p, ast.Compare):
            return "search" if field == "comparators" and len(p.ops) == 1 and isinstance(p.ops[0], (ast.In, ast.NotIn)) else "read"
        if isinstance(p, ast.Attribute):
            call, place, _ = self.parent[p]
            if not (isinstance(call, ast.Call) and place == "func"):
                return "change"         # `add = seen.append`
            if p.attr in KEEPING:
                return "read"
            args = {"append": 1, "insert": 2}.get(p.attr)
            plain = len(call.args) == args and not call.keywords and not any(isinstance(a, ast.Starred) for a in call.args)
            return "grow" if plain and isinstance(self.parent[call][0], ast.Expr) else "change"
        if isinstance(p, ast.Subscript) and field == "value":
            return "read" if isinstance(p.ctx, ast.Load) else "change"
        if isinstance(p, ast.Call) and field == "args":
            if isinstance(p.func, ast.Name) and p.func.id in READERS and p.func.id not in self.bound:
                return "read"
            return "read" if isinstance(p.func, ast.Attribute) and p.func.attr in READING else "leak"
        if isinstance(p, (ast.BinOp, ast.UnaryOp, ast.Starred, ast.FormattedValue, ast.Expr, ast.If, ast.While, ast.Assert)):
            return "read"
        if isinstance(p, (ast.For, ast.AsyncFor, ast.comprehension)) and field == "iter":
            return "read"
        if isinstance(p, ast.IfExp) and field == "test":
            return "read"
        if isinstance(p, (ast.BoolOp, ast.IfExp)):      # `seen or None` is the list itself
            return {"search": "read", "grow": "change"}.get(how := self.use(p), how)
        return "leak"

    def loops(self, n):
        """The loops that a node is run in again and again."""
        out = set()
        while n is not self.fn:
            p, field, _ = self.parent[n]
            if isinstance(p, LOOPS) and (field == "body" or field == "test"):
                out.add(p)
            n = p
        return out

    def statement(self, n):
        while not isinstance(n, ast.stmt):
            n = self.parent[n][0]
        return n

    def growing(self, name, made):
        """The recipe for the list `name`, which the statement `made` makes."""
        uses = self.uses[name]
        if name in self.others or name in self.inner or any(isinstance(n.ctx, ast.Del) for n in uses) \
                or sum(isinstance(n.ctx, ast.Store) for n in uses) != 1:
            return None
        kinds = {n: self.use(n) for n in uses if isinstance(n.ctx, ast.Load)}
        if "change" in kinds.values():
            return None
        home = self.loops(made)
        grown = [self.statement(n) for n, k in kinds.items() if k == "grow"]
        found = [(self.parent[n][0], how) for n, k in kinds.items() if k == "search"
                 for how in [self.early(self.parent[n][0])] if how]
        if not any(self.loops(s) - home for s, _ in found) or \
                not any(self.loops(g) - home and not self.rescues(g) for g in grown):
            return None
        for n in (n for n, k in kinds.items() if k == "leak"):
            for s, _ in found:      # nothing is searched once somebody else has the list
                if isinstance(self.statement(n), ast.Return):
                    if any(getattr(x, "finalbody", None) for x in self.around(s)):
                        return None
                elif (s.lineno, s.col_offset) > (n.lineno, n.col_offset) or self.loops(s) & self.loops(n) - home:
                    return None
        index, rest, known = self.fresh(name + "_set"), self.fresh(name + "_rest"), []
        kind = made.annotation if isinstance(made, ast.AnnAssign) else None
        of = self.t.text(kind.slice) if isinstance(kind, ast.Subscript) and ast.unparse(kind.value) in ("list", "List") else None
        edits, unit, searches = [], self.unit, {}
        self.after(made, edits, f"{index}{f': set[{of}]' if of else ''} = set()  # the items of {name} that can be hashed",
                   f"{rest}{f': {self.t.text(kind)}' if of else ''} = []  # and the others")
        for s, how in sorted(found, key=lambda x: (x[0].lineno, x[0].col_offset)):
            st = self.statement(s)
            nth = searches[st] = searches.get(st, 0) + 1
            if len(known) < nth:
                known.append(self.fresh("known"))
            it, item, lines = known[nth - 1], self.t.text(s.left), []
            if how == "once":       # it does something: once, as before
                lines, item = [f"{self.fresh('item')} = {item}"], self.last
            self.before(st, edits, *lines, "try:", f"{unit}{it} = {item} in {index} or {item} in {rest}",
                        "except TypeError:", f"{unit}{it} = {item} in {name}")
            edits.append((*self.t.span(s), it if isinstance(s.ops[0], ast.In) else f"not {it}"))
        for g in grown:
            args = g.value.args
            if not self.plain(args[-1]) and len(args) > 1:
                return None
            item = self.t.text(args[-1]) if self.plain(args[-1]) else f"{name}[-1]"
            self.after(g, edits, "try:", f"{unit}{index}.add({item})", "except TypeError:", f"{unit}{rest}.append({item})")
        lines = sorted({s.lineno for s, _ in found})
        return Found("growing-list", f"a set beside {name} answers the search{'es' if len(found) > 1 else ''} in line "
                     + " and ".join(map(str, lines)), edits)

    def around(self, n):
        """Every node of the function that this one is part of."""
        out = set()
        while n is not self.fn:
            n = self.parent[n][0]
            out.add(n)
        return out

    def rescues(self, n):
        """Whether a node is what happens after an error, as the searches of this very recipe are."""
        return any(isinstance(x, ast.ExceptHandler) for x in self.around(n))

    def fresh(self, name):
        n = 2
        base = name
        while name in self.names:
            name, n = f"{base}{n}", n + 1
        self.names.add(name)
        self.last = name
        return name

    # -- a search before its statement
    def plain(self, n):
        """Whether an expression can be worked out twice: no calls, nothing that waits."""
        return all(isinstance(x, (ast.Name, ast.Attribute, ast.Constant, ast.Subscript, ast.Slice, ast.Tuple, ast.BinOp, ast.UnaryOp,
                                  ast.JoinedStr, ast.FormattedValue, ast.expr_context, ast.operator, ast.unaryop)) for x in ast.walk(n))

    def early(self, s):
        """Whether the search can be made before the statement it is in: "twice" (its item is an expression without side
        effects), "once", or None."""
        st = self.statement(s)
        if self.rescues(st):
            return None
        if isinstance(st, ast.If):
            if self.src_at(st).startswith("elif"):
                return None
        elif not isinstance(st, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Expr)):
            return None
        if any(isinstance(n, ast.NamedExpr) for n in ast.walk(st.test if isinstance(st, ast.If) else st)):
            return None
        n, first = s, not isinstance(st, ast.AugAssign)
        while n is not st:
            p, field, i = self.parent[n]
            if isinstance(p, (*COMPREHENSIONS, ast.comprehension, ast.Lambda, ast.JoinedStr)):
                return None
            if p is st:
                if field not in ("test", "value"):
                    return None
            elif not (isinstance(p, ast.UnaryOp) or isinstance(p, ast.BoolOp) and i == 0 or isinstance(p, ast.IfExp) and field == "test"
                      or isinstance(p, (ast.Compare, ast.BinOp)) and field == "left"):
                first = False
            n = p
        if first:
            return "twice" if self.plain(s.left) else "once"
        return "twice" if isinstance(s.left, ast.Constant) or isinstance(s.left, ast.Name) and self.set_here(s.left.id, s) else None

    def set_here(self, name, n):
        """Whether a variable has a value wherever node `n` is: a parameter, or what a loop around it runs over."""
        uses = self.uses.get(name, [])
        if any(isinstance(x.ctx, ast.Del) for x in uses):
            return False
        a = self.fn.args
        if name in {x.arg for x in [*a.posonlyargs, *a.args, *a.kwonlyargs, *filter(None, (a.vararg, a.kwarg))]}:
            return True
        return any(isinstance(x, (ast.For, ast.AsyncFor)) and name in {y.id for y in ast.walk(x.target) if isinstance(y, ast.Name)}
                   for x in self.loops(n))

    # -- text
    def src_at(self, n):
        return self.t.src[self.t.span(n)[0]:]

    @functools.cached_property
    def unit(self):
        """One step of indentation, as the function has it."""
        a, b = (self.t.src[self.t.starts[n.lineno - 1]:self.t.span(n)[0]] for n in (self.fn, self.fn.body[0]))
        return b[len(a):] if not b.strip() and len(b) > len(a) and b.startswith(a) else "    "

    def alone(self, st, edits):
        """Puts every statement beside `st` on a line of its own. Returns the text that begins a line there."""
        t = self.t
        p, field, i = self.parent[st]
        if not hasattr(p, "lineno"):
            raise Unreadable("a `case`")
        a, b = t.span(st)
        margin = t.src[t.starts[st.lineno - 1]:a]
        inline = getattr(p, field)
        crowded = margin.strip() or i + 1 < len(inline) and inline[i + 1].lineno == st.end_lineno
        if not crowded:
            return t.nl + margin
        first = inline[0]
        lead = t.src[t.starts[first.lineno - 1]:t.span(first)[0]]
        if lead.strip():            # after the colon
            pad = t.nl + t.src[t.starts[p.lineno - 1]:t.span(p)[0]] + self.unit
            a = t.span(first)[0]
            edits.append((len(t.src[:a].rstrip(" \t")), a, pad))
        else:
            pad = t.nl + lead
        for x, y in zip(inline, inline[1:]):
            if y.lineno == x.end_lineno:
                edits.append((t.span(x)[1], t.span(y)[0], pad))
        return pad

    def before(self, st, edits, *lines):
        """An edit that puts these lines before a statement."""
        pad = self.alone(st, edits)
        a = self.t.span(st)[0]
        edits.append((a, a, "".join(ln + pad for ln in lines)))

    def after(self, st, edits, *lines):
        """And one that puts them behind a simple statement and its comment."""
        pad = self.alone(st, edits)
        b = self.t.span(st)[1]
        if not any(x[0] == b and x[1] > b for x in edits):
            b += re.compile(r"[ \t;]*(?:#[^\r\n]*)?").match(self.t.src[b:]).end()
        edits.append((b, b, "".join(pad + ln for ln in lines)))
