"""Edits in a program's own language that take repeated work out of a loop.

    find(text, fn)          [Found]: what can be done in one function (text: bfa_text.Text, fn: one of its functions)
    apply(text, founds)     the file with these edits made

Three recipes, for JavaScript, TypeScript, PHP, Go, Java, C#, C++, Rust and Ruby (Python has its own):

growing-list       a loop searches a list from its first element on before it appends to it: a set beside the
                   list answers the search
fixed-list         a loop searches a list that it does not change: a set made before the loop answers
constant-object    a loop makes the same object from constants every time: it is made once, before the loop

They look at the structure of a function, not at its names, and offer an edit only where they understand every
mention of the list from its creation to its last search: a list that another name, another function or a
callback that runs later could reach is left alone. The set answers by the language's own `==`: where a set
compares differently (NaN, 1 and "1", 1 and 1.0), the edit keeps such values out of it or searches as before.
"""

import re

import bfa_text
from bfa_text import Unreadable
from bfa_tree import Stmt, Tree


class Found:
    def __init__(self, recipe, summary, edits):
        self.recipe, self.summary, self.edits = recipe, summary, edits

    def __repr__(self):
        return f"{self.recipe}: {self.summary}"


class Test:
    """An expression that is true if (`found`) or unless a list has the value of the tokens `value`. `equal`: how it
    compares, where a language has more than one way. A search loop has `loop`, its statement, and `action`, the
    statements that run for a match."""

    def __init__(self, first, end, value, found=True, equal="", loop=None, action=None, uses=(), by_ref=False):
        self.first, self.end, self.value, self.found, self.equal = first, end, value, found, equal
        self.loop, self.action, self.uses, self.by_ref = loop, action, set(uses), by_ref
        self.kind = None        # the type of a search loop's variable


class Append:
    """`list.push(value)`: tokens [first, end)."""

    def __init__(self, first, end, value):
        self.first, self.end, self.value = first, end, value


class No(Exception):
    """Why a recipe does not fit."""


# ------------------------------------------------------------------ languages
class Dialect:
    camel = True            # xSet, or x_set
    semi = ";"
    # Methods that have run their callback for the last time when they return.
    sync = set()
    # Words with which a program reaches variables by their names, or jumps anywhere.
    unknown = {"eval", "goto"}
    interpolates = None     # what a string with code in it looks like
    equal = {"=="}          # operators with the meaning of the list's own search
    size = ()               # what follows a list's name to ask for its size: tuples of tokens
    size_calls = set()      # functions that return the size of their argument
    jumps = {"break", "continue", "return", "throw", "goto", "raise", "next"}

    def __init__(self, t, tree):
        self.t, self.toks, self.mate, self.tree = t, t.toks, t.mate, tree
        self.lang = t.lang

    # -- tokens
    def text(self, i):
        return self.t.text(i)

    def seq(self, i, *texts):
        """Whether the tokens from `i` on read so."""
        return all(self.t.text(i + k) == x for k, x in enumerate(texts))

    def args(self, o):
        """The token ranges between the commas in the brackets at `o`."""
        out, a, k, end = [], o + 1, o + 1, self.mate[o]
        while k < end:
            if self.text(k) == "," and self.toks[k].kind == "op":
                out.append((a, k))
                a = k + 1
            k = self.tree.skip(k)
        if a < end:
            out.append((a, end))
        return out

    def code(self, a, b):
        return self.t.code(a, b)

    fields = True           # `x.y` reads a field (or calls a method)

    def simple(self, a, b):
        """Whether the tokens are one variable or one literal."""
        a += b - a == 2 and self.text(a) == "-" and self.toks[a + 1].kind == "num"
        return a + 1 == b and (self.toks[a].kind in ("num", "word") or self.toks[a].kind == "str" and not self.holes(a))

    def plain(self, a, b):
        """Whether the tokens are a literal or a variable (perhaps with fields and constant indices): reading it
        twice, earlier or not at all makes no difference."""
        if not self.fields:
            return self.simple(a, b)
        t = self.t
        while a < b and (self.text(a) in ("-", "+", "*", "&") and self.toks[a].kind == "op"):
            a += 1
        if a + 1 == b:
            return self.toks[a].kind in ("num", "word") or self.toks[a].kind == "str" and not self.holes(a)
        if a >= b or self.toks[a].kind != "word":
            return False
        k = a + 1
        while k < b:
            if t.text(k) in self.t.syntax.member and self.toks[k].kind == "op" and k + 1 < b and t.is_word(k + 1):
                k += 2
            elif t.text(k) == "[" and self.mate[k] < b and self.plain(k + 1, self.mate[k]):
                k = self.mate[k] + 1
            else:
                return False
        return True

    def holes(self, i):
        """Whether string `i` holds code."""
        return bool(self.interpolates and re.search(self.interpolates, self.text(i)))

    def boundary(self, a, b):
        """Whether the tokens [a, b), an expression with a comparison, stand alone in what is around them."""
        before = a == 0 or self.toks[a].nl and self.t.syntax.newline or self.text(a - 1) in (
            "(", "[", "{", ",", ";", "&&", "||", "?", ":", "=", ":=", "=>", "return", "and", "or", "not", "if", "unless", "while",
            "elsif", "until", "then", "->", "}")
        after = self.text(b) in (")", "]", "}", "{", ",", ";", "&&", "||", "?", ":", "and", "or", "then", "if", "unless", "") or \
            b < len(self.toks) and self.toks[b].nl and self.t.syntax.newline
        return before and after and not (self.text(a - 1) == "!" and self.toks[a - 1].kind == "op")

    def position(self, a, b):
        """An index (or -1) at [a, b) that is compared with -1 or 0: (first, end, found) of the comparison."""
        t = self.text
        minus = t(b + 1) == "-" and t(b + 2) == "1"
        zero = t(b + 1) == "0"
        op = t(b)
        if minus and op in ("==", "===", "!=", "!==", ">") or zero and op in ("<", ">="):
            e = b + (3 if minus else 2)
            return (a, e, op in ("!=", "!==", ">", ">=")) if self.boundary(a, e) else None
        op = t(a - 1)
        if t(a - 2) == "1" and t(a - 3) == "-" and op in ("==", "===", "!=", "!==", "<"):
            return (a - 3, b, op in ("!=", "!==", "<")) if self.boundary(a - 3, b) else None
        return None

    def lambda_test(self, o, arrow):
        """`(v => v == E)` in the brackets at `o`: (a, b) of E, or None."""
        args = self.args(o)
        if len(args) != 1:
            return None
        a, b = args[0]
        if self.text(a) == "(" and self.text(self.mate[a] + 1) == arrow and self.mate[a] == a + 2:
            v, k = self.text(a + 1), a + 4
        elif self.t.is_word(a) and self.text(a + 1) == arrow:
            v, k = self.text(a), a + 2
        else:
            return None
        return self.compared(k, b, lambda i: (self.text(i) == v and i + 1), v)

    def compared(self, a, b, element, name=None):
        """`element == E` or `E == element` in the tokens [a, b): (first, end) of E. `element(i)`: the index after
        the element at `i`, or something false."""
        if self.text(a) == "(" and self.mate[a] == b - 1:
            a, b = a + 1, b - 1
        k, at = a, []
        while k < b:
            if self.toks[k].kind == "op" and self.text(k) in ("==", "===", "!=", "!==", "&&", "||", "?", "<", ">", "<=", ">=", "and", "or"):
                at.append(k)
            k = self.tree.skip(k)
        if len(at) != 1 or self.text(at[0]) not in self.equal:
            return None
        k = at[0]
        for (x, y), (p, q) in (((a, k), (k + 1, b)), ((k + 1, b), (a, k))):
            if element(x) == y and self.plain(p, q) and not any(self.text(i) == name for i in range(p, q)):
                return p, q
        return None

    # -- what a language calls things
    def creations(self, s):
        """[(name, type)] of the empty lists that the simple statement `s` creates: the token with the name and the
        text of the element's type, or None."""
        return []

    def test(self, i):
        """The search of the list named at `i`, if this mention is one."""
        return None

    def append(self, i):
        """The Append to the list named at `i`, if this mention is one."""
        return None

    def element(self, head, name):
        """What a loop with this head calls the element of the list `name` it is at: (its name, a function for
        `compared`, the mentions of the list), or None."""
        return None

    def usable(self, type_, tests, appends):
        """Raises No unless a set of these elements answers like the list."""

    def prepare(self, tests, appends, shared):
        """Look at all of them before anything is written. `shared`: the value is one variable, and one statement holds
        the only search and the only append of it; then the text this returns can set another variable before it."""

    # -- mentions that do not change a list or let go of it
    takes = ()              # what follows a list's name to take one of its elements or a copy: tuples of tokens
    references = False      # whether `list[i]` can be a reference to the place in the list, but not after these words:
    copying = {"return"}
    operators = {"+", "-", "*", "/", "%", "<", ">", "<=", ">=", "==", "===", "!=", "!=="}

    def reads(self, i):
        t = self.text
        for form in self.size:
            if self.seq(i + 1, *form) and t(i + 1 + len(form)) not in ("=", "+=", "-=", "++", "--", "("):
                return True
        for form in self.takes:
            if self.seq(i + 1, *form):
                e = i + 1 + len(form)
                e = self.mate[e - 1] + 1 if form[-1] == "(" else e
                if self.references:
                    return t(e) in self.operators or t(i - 1) in self.operators or t(i - 1) in self.copying
                return form[-1] == "(" or t(e) not in ("(", ".", "=")
        if t(i - 1) == "(" and t(i + 1) == ")" and t(i - 2) in self.size_calls:
            return True
        if t(i + 1) == "[" and t(i - 1) not in ("&", "mut", "++", "--", "delete", "ref", "out", "in"):
            after = t(self.mate[i + 1] + 1)
            if self.references:
                return after in self.operators or t(i - 1) in self.operators or t(i - 1) in self.copying
            return after in self.operators or after in (")", ",", ";", "]", "&&", "||", "?", ":", "}") or self.breaks(self.mate[i + 1] + 1)
        return self.iterates(i)

    def breaks(self, i):
        return i < len(self.toks) and self.t.breaks(i)

    def iterates(self, i):
        """`for (const x of list)`"""
        s = self.tree.around(i)[-1]
        return bool(s.kind == "loop" and s.head and s.head[0] <= i < s.head[1] and self.element(s.head, self.text(i)))

    def key(self, i):
        """Whether the word at `i` names a field or an argument: `{name: value}`."""
        return self.text(i + 1) == ":" and self.text(i - 1) in ("{", ",", "(")

    # -- objects that a loop makes from constants
    def constant(self, i):
        """An expression that begins at `i` and makes an object from constants which never changes, or None: (the index
        after it, a name for the object)."""
        return None

    constant_word = ""      # how the statement begins that gives such an object a name
    new_word = ""           # how the statement begins that gives a value a name

    def literal(self, a, b):
        """Whether the tokens [a, b) are made of constants only."""
        for k in range(a, b):
            if self.toks[k].kind == "word":
                if not (self.key(k) or self.text(k) in ("true", "false", "null", "nil", "undefined")):
                    return False
            elif self.toks[k].kind == "str" and self.holes(k) or self.toks[k].kind == "op" and self.text(k) not in ",:{}[]-+|()":
                return False
        return True

    # -- what the edit writes
    def index(self, name, type_):
        raise NotImplementedError

    def has(self, name, lst, v, found, test):
        raise NotImplementedError

    def add(self, name, lst, value, type_, tests):
        raise NotImplementedError

    def added(self, name, lst, value, type_, tests):
        """`add` as an expression that is true if the value was not in the set, or None if that takes more than the
        search did."""
        return None

    def bare_value(self, value):
        """The variable that a search or an append gets, without what it does to it."""
        return value

    def words(self):
        """The words of the function."""
        return {x.text for x in self.toks[self.tree.root.first:self.tree.root.end] if x.kind == "word"}

    def names(self, base, suffix):
        """A name that the function does not mention: a variable of this name hides nothing it uses."""
        used = self.words()
        pre = "$" if base.startswith("$") else ""
        base = base.lstrip("$")
        snake = "_" in base.strip("_") or not self.camel and not re.search("[a-z][A-Z]", base)
        name = base + ("_" + suffix if snake and suffix else suffix[:1].upper() + suffix[1:])
        if suffix and pre + name in used:
            raise No(f"{base} has a set already")
        n = 2
        while pre + name in used:
            name = re.sub(r"\d*$", "", name) + str(n)
            n += 1
        return pre + name

    def temporary(self):
        """A name for a value that the function does not mention."""
        used = self.words()
        pre = "$" if self.lang == "php" else ""
        return pre + next((x for x in ("value", "item", "element", "entry") if pre + x not in used), self.names("value", "").lstrip("$"))

    def named(self, name, code):
        """The statement that gives the value of `code` a name."""
        return f"{self.new_word}{' ' if self.new_word else ''}{name} = {code}{self.semi}"

    def declared(self, name):
        """The type of a variable or parameter as the function writes it, in one string without spaces, or None."""
        return None


class JavaScript(Dialect):
    new_word = "const"
    sync = {"forEach", "map", "filter", "reduce", "reduceRight", "some", "every", "find", "findIndex", "findLast", "findLastIndex",
            "flatMap"}
    unknown = {"eval", "with", "arguments"}
    interpolates = r"`(?s:.*)\$\{"
    equal = {"==="}
    size = ((".", "length"), ("?.", "length"))
    takes = ((".", "join", "("), (".", "at", "("), (".", "slice", "("))
    no_nan = {"string", "boolean", "bigint", "symbol"}
    # Methods that run no code but their callbacks', and change nothing but their receiver.
    pure = sync | {"includes", "indexOf", "lastIndexOf", "slice", "concat", "join", "at", "keys", "values", "entries", "has", "get", "toString",
                   "toFixed", "toLowerCase", "toUpperCase", "trim", "trimStart", "trimEnd", "split", "startsWith", "endsWith", "charAt",
                   "charCodeAt", "codePointAt", "substring", "padStart", "padEnd", "repeat", "format", "isArray", "isInteger", "isNaN",
                   "isFinite", "isSafeInteger", "from", "of", "fromEntries", "abs", "max", "min", "floor", "ceil", "round", "trunc",
                   "sqrt", "imul", "sign", "pow", "hypot", "String", "Number", "Boolean", "BigInt", "parseInt", "parseFloat", "flat"}

    def creations(self, s):
        out, k = [], s.first
        if self.text(k) == "export":
            k += 1
        if self.text(k) not in ("const", "let", "var"):
            return out
        while k < s.end and self.text(k) in ("const", "let", "var", ","):
            n = k + 1
            if not self.t.is_word(n):
                return out
            k, kind = n + 1, None
            if self.text(k) == ":":
                e = self.t._type_end(k + 1)
                kind = (k + 1, e)
                k = e
            if self.text(k) != "=":
                if self.text(k) == ",":
                    continue
                return out
            v = k + 1
            k = self.tree.find(v, s.end, ",", ";")
            made = self.empty(v, k)
            if made is not None:
                out.append((n, self.element_type(kind) if kind else made or None))
        return out

    def empty(self, a, b):
        """The type of the elements of the empty array that [a, b) makes ("" if it says none), or None."""
        kind = ""
        for k in range(a, b):
            if self.text(k) == "as" and self.toks[k].kind == "word" and not self.t.is_member(k):
                kind, b = self.element_type((k + 1, b)) or "", k
                break
        if self.seq(a, "[", "]") and a + 2 == b:
            return kind
        a += self.text(a) == "new"
        if self.text(a) == "Array":
            k = self.t.angles(a + 1)
            if self.seq(k, "(", ")") and k + 2 == b:
                return self.code(a + 2, k - 1) if k > a + 1 else kind
        return None

    def element_type(self, kind):
        """`T` of `T[]`, `readonly T[]`, `Array<T>`."""
        a, b = kind
        a += self.text(a) == "readonly"
        if self.seq(b - 2, "[", "]") and b - 2 > a:
            depth = [k for k in self.t._level(a, b) if self.text(k) in ("|", "&", "=>")]
            return self.code(a, b - 2) if not depth else None
        if self.text(a) in ("Array", "ReadonlyArray") and self.t.angles(a + 1) == b:
            return self.code(a + 2, b - 1)
        return None

    def test(self, i):
        t = self.text
        if self.t.is_member(i) and t(i - 2) != "this" or t(i + 1) not in (".",):
            return None
        first = i - 2 if self.t.is_member(i) else i
        method, o = t(i + 2), i + 3
        if t(o) != "(":
            return None
        end = self.mate[o] + 1
        args = self.args(o)
        if len(args) != 1 or t(args[0][0]) == "...":
            return None
        if method == "includes":
            return Test(first, end, args[0], True, "same", uses={i})
        if method in ("indexOf", "lastIndexOf"):
            p = self.position(first, end)
            if p:
                return Test(p[0], p[1], args[0], p[2], "strict", uses={i})
            if t(first - 1) == "~":
                bang = t(first - 2) == "!"
                if bang and t(first - 3) == "!":
                    return None
                if bang or t(end) in (")", "&&", "||", "?") and t(first - 2) in ("(", "&&", "||"):
                    return Test(first - 1 - bang, end, args[0], not bang, "strict", uses={i})
        if method == "some":
            e = self.lambda_test(o, "=>")
            if e:
                return Test(first, end, e, True, "strict", uses={i})
        return None

    def append(self, i):
        if self.seq(i + 1, ".", "push", "(") and not self.t.is_member(i):
            args = self.args(i + 3)
            if len(args) == 1 and self.text(args[0][0]) != "...":
                return Append(i, self.mate[i + 3] + 1, args[0])
        return None

    def element(self, head, name):
        a, b = head
        t = self.text
        if t(a) in ("const", "let", "var") and self.t.is_word(a + 1) and t(a + 2) == "of" and t(a + 3) == name and a + 4 == b:
            v = t(a + 1)
            return v, lambda i: t(i) == v and i + 1, {a + 3}
        return self.counted(head, name, ("let", "var"), (name, ".", "length"), lambda i, v: self.seq(i, name, "[", v, "]") and i + 4)

    def counted(self, head, name, kinds, size, element):
        """`let i = 0; i < size; i++`"""
        a, b = head
        t = self.text
        k = a + 1 if t(a) in kinds else a
        v = t(k)
        n = k + 7 + len(size)
        if not (self.t.is_word(k) and self.seq(k + 1, "=", "0", ";", v, "<", *size, ";")):
            return None
        if b - n == 2 and (self.seq(n, v, "++") or self.seq(n, "++", v)) or b - n == 3 and self.seq(n, v, "+=", "1"):
            return v, lambda i: element(i, v), {x for x in range(k, n) if t(x) == name}
        return None

    def usable(self, type_, tests, appends):
        if len({x.equal for x in tests}) > 1 and type_ not in self.no_nan:
            raise No("it is searched in two ways that differ for NaN")

    def index(self, name, type_):
        kind = f"<{type_}>" if type_ and self.lang == "typescript" else ""
        return f"const {name} = new Set{kind}();"

    def has(self, name, lst, v, found, test):
        return f"{'' if found else '!'}{name}.has({v})"

    def add(self, name, lst, value, type_, tests):
        if tests[0].equal == "strict" and type_ not in self.no_nan:
            return f"if (!Number.isNaN({value})) {name}.add({value});"      # indexOf and === find no NaN
        return f"{name}.add({value});"

    # -- fixed-list
    strings = {"join", "toString", "toLowerCase", "toUpperCase", "trim", "trimStart", "trimEnd", "replace", "replaceAll", "substring", "padStart",
               "padEnd", "charAt", "repeat", "String", "stringify", "readFileSync"}
    makes = {("Object", "keys"), ("Object", "values"), ("Object", "entries"), ("Array", "from"), ("Array", "of")}
    keeps = {"map", "filter", "flatMap", "slice", "concat", "sort", "reverse", "toSorted", "toReversed", "flat"}

    def array(self, a, b):
        """Whether the expression [a, b) gives an array, whatever its variables are."""
        t = self.text
        if t(a) == "[" and self.toks[a].kind == "op":
            k = self.mate[a] + 1
        elif self.seq(a, "new", "Array") or t(a) == "Array" and t(a + 1) == "(":
            k = self.tree.find(a, b, "(")
            k = self.mate[k] + 1 if k < b else b + 1
        elif (t(a), t(a + 2)) in self.makes and t(a + 1) == "." and t(a + 3) == "(":
            k = self.mate[a + 3] + 1
        else:
            return False
        while k + 2 < b and t(k) == "." and t(k + 1) in self.keeps and t(k + 2) == "(":
            k = self.mate[k + 2] + 1
        return k == b or t(k) == "as" and k < b

    def fixed(self, i, inside):
        """Where the list named at `i` comes from: (the token with the name in its declaration, whether it surely is an
        array, the type of its elements or None). `inside`: the statements around the search."""
        t, name = self.t, self.text(i)
        found = []
        for f in (x for x in inside if x.kind == "fn"):
            for k in range(*f.params):
                if t.text(k) == name and t.is_word(k) and not t.is_member(k):
                    simple = t.text(k - 1) in ("(", ",") and t.up[k] == t.up[f.params[0]] or f.params[1] == f.params[0] + 1
                    found.append((k, f.params, simple))
        for s in self.tree.root.walk():
            if s.kind == "simple" and t.text(s.first + (t.text(s.first) == "export")) in ("const", "let", "var"):
                k = s.first
                while k < s.end:
                    if t.is_word(k) and t.text(k) == name and not t.is_member(k) and t.text(k - 1) in ("const", "let", "var", ","):
                        found.append((k, (k, s.end - (t.text(s.end - 1) == ";")), True))
                    k = self.tree.skip(k)
        if not found:       # a constant of the file
            for k in range(len(self.toks)):
                if t.up[k] == -1 and t.is_word(k) and t.text(k) == name and t.text(k - 1) == "const":
                    e = k
                    while e < len(self.toks) and t.text(e) != ";" and not (e > k and t.breaks(e)):
                        e = self.tree.skip(e)
                    found.append((k, (k, e), True))
        if len(found) != 1 or not found[0][2]:
            raise No("not clear what the list is")
        k, (a, b), _ = found[0]
        e, type_, sure = k + 1, None, False
        if t.text(e) == "?":
            return k, False, None
        if t.text(e) == ":":
            e = t._type_end(e + 1, False)
            kind = self.code(k + 2, e)
            type_ = self.element_type((k + 2, e))
            if kind.strip() in ("string", "number", "String") or re.match(r"(?:Readonly)?(?:Set|Map)\b", kind):
                raise No("not an array")
            sure = type_ is not None
        if t.text(e) == "=" and not sure:
            v = self.tree.find(e + 1, b, ",", ")") if a != k else self.tree.find(e + 1, b, ",", ";")
            if self.toks[e + 1].kind == "str" or t.text(v - 1) == ")" and t.text(self.mate[v - 1] - 1) in self.strings:
                raise No("a string")
            fixed = t.text(k - 1) == "const" or not any(self.sets(x) for x in range(self.tree.root.first, self.tree.root.end)
                                                        if t.text(x) == name and x != k and t.is_word(x) and not t.is_member(x))
            sure = fixed and self.array(e + 1, v) and a == k
        return k, sure, type_

    def sets(self, k):
        t = self.text
        return t(k + 1) in ("=", "++", "--") or t(k + 1).endswith("=") and t(k + 1) not in ("==", "===", "!=", "!==", "<=", ">=", "=>") or \
            t(k - 1) in ("++", "--")

    def quiet(self, a, b, name):
        """Whether the tokens [a, b) cannot change an array that they mention as `name` only to read it: no calls but of
        methods known to do nothing else, and no changes of lists that are not new ones of this function."""
        t = self.text
        for k in range(a, b):
            if self.toks[k].kind == "str" and t(k)[0] == "`" and k > a and (self.t.is_word(k - 1) or t(k - 1) == ")") and not self.toks[k].nl:
                return False                # a tagged template
            if self.t.is_word(k) and t(k) in ("await", "yield", "delete") and not self.t.is_member(k):
                return False
            if t(k) == "(" and self.toks[k].kind == "op" and k > a:
                f = k - 1
                if t(f) == ">":
                    f = self.t.angles_back(f) - 1
                if not self.t.is_word(f) or t(f) in self.t.syntax.control or t(f) in ("return", "typeof", "of", "in", "async", "function", "catch"):
                    if t(f) in (")", "]") and not (self.t.mate.get(f, 0) and t(self.mate[f] - 1) in ("if", "for", "while", "switch", "catch")):
                        return False        # the result of an expression is called
                    continue
                if t(f - 1) == "new":
                    if t(f) not in ("Set", "Map", "Array", "Date", "Intl"):
                        return False
                elif self.t.is_member(f):
                    base = t(f - 2)
                    if t(f) in ("add", "set", "delete", "clear") or t(f) in self.pure or base in ("console", "Math"):
                        continue
                    if self.seq(f - 4, "new", "Intl", ".") or self.seq(f - 3, "Intl", "."):
                        continue
                    if not (t(f) in ("push", "unshift", "pop", "shift", "sort", "reverse", "splice", "fill") and self.own(f - 2) and base != name):
                        return False
                elif t(f) not in self.pure:
                    return False
            if t(k) == "]" and self.toks[k].kind == "op" and (self.sets(k)) and not self.own(self.mate[k] - 1):
                return False
        return True

    def own(self, k):
        """Whether the word at `k` is a list that this function made and calls by this name only."""
        name = self.text(k)
        if not self.t.is_word(k) or self.t.is_member(k):
            return False
        made = [n for s in self.tree.root.walk() if s.kind == "simple" for n, _ in self.creations(s) if self.text(n) == name]
        return len(made) == 1 and all(
            i == made[0] or self.t.is_member(i) or self.key(i) or self.append(i) or self.test(i) or self.reads(i) or self.text(i + 1) == "[" or
            self.text(i - 1) == "return" for i in range(self.tree.root.first, self.tree.root.end) if self.text(i) == name and self.t.is_word(i))

    def fixed_index(self, name, lst, type_, equal, sure):
        nan = equal == "strict" and type_ not in self.no_nan
        made = f"new Set({lst}{'.filter((v) => !Number.isNaN(v))' if nan else ''})"     # indexOf and === find no NaN
        return f"const {name} = {made};" if sure else f"const {name} = Array.isArray({lst}) ? {made} : null;"

    # -- constant-object
    constant_word = "const"
    intl = {"NumberFormat", "DateTimeFormat", "PluralRules", "RelativeTimeFormat", "ListFormat", "Collator", "Segmenter", "DisplayNames"}

    def constant(self, i):
        t = self.text
        if t(i) != "new" or self.toks[i].kind != "word":
            return None
        if self.seq(i + 1, "Intl", ".") and t(i + 3) in self.intl and t(i + 4) == "(":
            args = self.args(i + 4)
            if args and self.literal(i + 5, self.mate[i + 4]):      # without a language the environment decides
                return self.mate[i + 4] + 1, t(i + 3)[0].lower() + t(i + 3)[1:]
        if self.seq(i + 1, "RegExp", "("):
            args = self.args(i + 2)
            flags = self.code(*args[1])[1:-1] if len(args) == 2 else ""
            if args and len(args) < 3 and self.literal(i + 3, self.mate[i + 2]) and self.toks[args[0][0]].kind == "str" and \
                    not set(flags) & set("gy"):             # those remember where they were
                return self.mate[i + 2] + 1, "pattern"
        return None


class Php(Dialect):
    sync = set()
    unknown = {"eval", "goto", "compact", "extract", "get_defined_vars", "parse_str", "include", "require", "$"}
    interpolates = r'^["<](?s:.*)\$'
    equal = {"==="}
    size_calls = {"count", "sizeof"}
    references = True
    copying = {"return", "=", "echo", "."}

    def creations(self, s):
        k = s.first
        if self.t.is_word(k) and self.text(k).startswith("$") and self.text(k + 1) == "=" and \
                (self.seq(k + 2, "[", "]", ";") or self.seq(k + 2, "array", "(", ")", ";")):
            return [(k, None)]
        return []

    def test(self, i):
        o = self.t.up[i]
        name = self.text(o - 1).lower() if o > 0 and self.text(o) == "(" else ""
        if name not in ("in_array", "array_search") or self.t.is_member(o - 1):
            return None
        args = self.args(o)
        if len(args) < 2 or args[1] != (i, i + 1) or len(args) > 3:
            return None
        mode = self.code(*args[2]).lower() if len(args) == 3 else "false"
        if mode not in ("true", "false"):
            return None
        mode = "===" if mode == "true" else "=="
        first = o - 1 - (self.text(o - 2) == "\\")
        end = self.mate[o] + 1
        if name == "in_array":
            return Test(first, end, args[0], True, mode, uses={i})
        if self.text(end) in ("===", "!==") and self.text(end + 1).lower() == "false" and self.boundary(first, end + 2):
            return Test(first, end + 2, args[0], self.text(end) == "!==", mode, uses={i})
        return None

    def append(self, i):
        if self.seq(i + 1, "[", "]", "="):
            e = self.tree.find(i + 4, len(self.toks), ";")
            return Append(i, e, (i + 4, e)) if self.text(i + 4) != "&" else None
        o = self.t.up[i]
        if o > 0 and self.text(o - 1).lower() == "array_push" and self.text(o) == "(":
            args = self.args(o)
            if len(args) == 2 and args[0] == (i, i + 1) and self.text(args[1][0]) != "...":
                return Append(o - 1, self.mate[o] + 1, args[1])
        return None

    def element(self, head, name):
        a, b = head
        t = self.text
        if self.seq(a, name, "as") and a + 3 == b and t(a + 2).startswith("$"):
            v = t(a + 2)
            return v, lambda i: t(i) == v and i + 1, {a}
        return JavaScript.counted(self, head, name, (), ("count", "(", name, ")"), lambda i, v: self.seq(i, name, "[", v, "]") and i + 4)

    def kind(self, a, b):
        """"int" or "string" where the function says so of the variable at [a, b)."""
        t, name = self.t, self.text(a)
        if b != a + 1 or not t.is_word(a):
            return None
        kinds, f = set(), self.tree.root
        for k in range(*f.params):
            if self.text(k) == name:
                kinds.add(self.text(k - 1).lower() if self.text(k - 2) in ("(", ",") else "")
        for k in range(f.params[1], f.end):
            if self.text(k) != name:
                continue
            if self.text(k + 1) == "=" and self.toks[k + 1].kind == "op":
                kinds.add("int" if self.seq(k + 2, "(", "int", ")") else "string" if self.seq(k + 2, "(", "string", ")") else "")
            elif self.text(k + 1) in ("+=", "-=", "*=", "/=", ".=", "??=", "++", "--", "%=", "**=") or self.text(k - 1) in ("as", "=>", "&", "++", "--"):
                kinds.add("")
        return kinds.pop() if len(kinds) == 1 and kinds <= {"int", "string"} else None

    def prepare(self, tests, appends, shared):
        kinds = {self.kind(*x.value) for x in tests + appends}
        self.all_kind = len(kinds) == 1 and None not in kinds and (kinds == {"int"} or all(x.equal == "===" for x in tests))
        self.loose = not self.all_kind and any(x.equal == "==" for x in tests)
        self.shared_key = None
        if shared and not self.all_kind and not self.loose:
            self.shared_key = self.names("$key", "")
            v = self.code(*tests[0].value)
            return f"{self.shared_key} = is_int({v}) ? {v} : (is_string({v}) ? \"s$v\" : null);".replace("$v", v)
        return None

    def index(self, name, type_):
        return f"{name} = [];" + (f"\n{name}All = true;" if self.loose else "")

    def literal_key(self, v, loose):
        """The key of a string or an integer that the file gives, or None."""
        if re.fullmatch(r"\d{1,18}", v):
            return str(int(v)) if v == "0" or v[0] != "0" else None
        return self.string_key(v) if re.fullmatch(r"'[^'\\]*'", v) and not loose else None

    def has(self, name, lst, v, found, test):
        no = "" if found else "!"
        if self.all_kind:
            return f"{no}isset({name}[{v}])"
        key = self.literal_key(v, self.loose)
        if key and not self.loose:
            return f"{no}isset({name}[{key}])"
        old = f"{no}in_array({v}, {lst}{', true' if test.equal == '===' else ''})"
        if self.shared_key:
            return f"({self.shared_key} !== null ? {no}isset({name}[{self.shared_key}]) : {old})"
        if self.loose:      # == is the same as an equal key for integers only
            return f"({name}All && is_int({v}) ? {no}isset({name}[{v}]) : {old})"
        return f"(is_int({v}) ? {no}isset({name}[{v}]) : (is_string({v}) ? {no}isset({name}[{self.string_key(v)}]) : {old}))"

    def add(self, name, lst, value, type_, tests):
        if self.all_kind:
            return f"{name}[{value}] = true;"
        if self.shared_key:
            return f"if ({self.shared_key} !== null) {name}[{self.shared_key}] = true;"
        if self.loose:
            return f"if (is_int({value})) {name}[{value}] = true; else {name}All = false;"
        if self.literal_key(value, False):
            return f"{name}[{self.literal_key(value, False)}] = true;"
        return f"if (is_int({value}) || is_string({value})) {name}[is_int({value}) ? {value} : {self.string_key(value)}] = true;"

    def string_key(self, v):
        """A key that no integer has: PHP makes "1" and 1 the same."""
        return f"\"s{{{v}}}\"" if v.startswith("$") else f"'s{v[1:]}" if v.startswith("'") else f"'s' . {v}"


class Go(Dialect):
    unknown = {"goto", "unsafe", "recover"}
    size_calls = {"len", "cap"}
    basic = {"int", "int8", "int16", "int32", "int64", "uint", "uint8", "uint16", "uint32", "uint64", "uintptr", "byte", "rune", "string",
             "bool", "float32", "float64"}

    def creations(self, s):
        t, k = self.text, s.first
        if t(k) == "var" and self.t.is_word(k + 1):
            n = k + 1
            if self.seq(n + 1, "[", "]"):
                return [(n, self.code(n + 3, s.end))] if self.tree.find(n + 3, s.end, "=") == s.end else []
            if t(n + 1) != "=":
                return []
            k = n + 2
        elif self.t.is_word(k) and t(k + 1) == ":=":
            n, k = k, k + 2
        else:
            return []
        end = s.end - (t(s.end - 1) == ";")
        if self.seq(k, "[", "]") and t(end - 1) == "}" and t(end - 2) == "{":
            return [(n, self.code(k + 2, end - 2))]
        if self.seq(k, "make", "(") and self.mate[k + 1] + 1 == end:
            args = self.args(k + 1)
            a, b = args[0]
            if len(args) in (2, 3) and self.seq(a, "[", "]") and args[1][1] == args[1][0] + 1 and t(args[1][0]) == "0":
                return [(n, self.code(a + 2, b))]
        return []

    def test(self, i):
        o = self.t.up[i]
        if o > 2 and self.text(o) == "(" and self.seq(o - 3, "slices", ".") and self.text(o - 1) in ("Contains", "Index"):
            args = self.args(o)
            if len(args) == 2 and args[0] == (i, i + 1):
                first, end = o - 3, self.mate[o] + 1
                if self.text(o - 1) == "Contains":
                    return Test(first, end, args[1], True, uses={i})
                p = self.position(first, end)
                if p:
                    return Test(p[0], p[1], args[1], p[2], uses={i})
        return None

    def append(self, i):
        name = self.text(i)
        if self.seq(i + 1, "=", "append", "(", name, ","):
            args = self.args(i + 3)
            if len(args) == 2 and self.text(args[1][1] - 1) != "...":
                return Append(i, self.mate[i + 3] + 1, args[1])
        return None

    def element(self, head, name):
        a, b = head
        t = self.text
        if t(a + 1) == "," and self.seq(a + 3, ":=", "range", name) and a + 6 == b and t(a) == "_":
            v = t(a + 2)
            return v, lambda i: t(i) == v and i + 1, {a + 5}
        if self.seq(a + 1, ":=", "range", name) and a + 4 == b:
            v = t(a)
            return v, lambda i: self.seq(i, name, "[", v, "]") and i + 4, {a + 3}
        v = t(a)
        if self.seq(a + 1, ":=", "0", ";", v, "<", "len", "(", name, ")", ";", v, "++") and a + 13 == b:
            return v, lambda i: self.seq(i, name, "[", v, "]") and i + 4, {a + 8}
        return None

    def constant(self, i):
        if self.seq(i, "regexp", ".") and self.text(i + 2) in ("MustCompile", "MustCompilePOSIX") and self.text(i + 3) == "(" and \
                self.literal(i + 4, self.mate[i + 3]) and not self.t.is_member(i):
            return self.mate[i + 3] + 1, "pattern"
        return None

    def comparable(self, type_, depth=0):
        """Whether values of this type are equal exactly if they are the same key of a map (no interfaces)."""
        type_ = type_.strip()
        if type_ in self.basic or type_.startswith("*"):
            return True
        m = re.fullmatch(r"\[[\w\s]+\]\s*(.*)", type_, re.S)
        if m:
            return self.comparable(m[1], depth)
        if not re.fullmatch(r"\w+", type_) or depth > 3:
            return False
        k = next((k for k in range(len(self.toks)) if self.toks[k].nl and self.seq(k, "type", type_) and self.t.up[k] == -1), None)
        if k is None:       # a type parameter that no interface can stand for
            return bool(re.search(rf"\[(?:[^\[\]]*,)?\s*(?:\w+\s*,\s*)*{type_}\s*(?:,\s*\w+\s*)*\s(?:cmp|constraints)\.(?:Ordered|Integer|Signed|Unsigned|Float)\b",
                                  self.t.src[self.toks[self.tree.root.first].start:self.toks[self.tree.root.params[0]].start]))
        k += 2 + (self.text(k + 2) == "=")
        if self.seq(k, "struct", "{"):
            fields = [x for x in re.split(r"[\n;]", re.sub(r"//[^\n]*|/\*.*?\*/|`[^`]*`|\"[^\"]*\"", "", self.code(k + 2, self.mate[k + 1]))) if x.strip()]
            return all(self.comparable(re.sub(r"^\s*\w+(?:\s*,\s*\w+)*\s+", "", x), depth + 1) and len(x.split()) > 1 for x in fields)
        return self.comparable(self.code(k, k + 1), depth + 1) if self.toks[k + 1].nl or k + 1 == len(self.toks) else False

    def usable(self, type_, tests, appends):
        if not type_ or not self.comparable(type_):
            raise No(f"a map with keys of type {type_} may compare differently")

    def named(self, name, code):
        return f"{name} := {code}"

    def index(self, name, type_):
        return f"{name} := map[{type_}]bool{{}}"

    def has(self, name, lst, v, found, test):
        return f"{'' if found else '!'}{name}[{v}]"

    def add(self, name, lst, value, type_, tests):
        return f"{name}[{value}] = true"


class Java(Dialect):
    sync = {"forEach"}
    unknown = {"parallel", "parallelStream"}
    size = ((".", "size", "(", ")"), (".", "isEmpty", "(", ")"))
    takes = ((".", "get", "("), (".", "getFirst", "("), (".", "getLast", "("))
    new_word = "var"
    values = {"Integer", "Long", "Short", "Byte", "Character", "Boolean", "String", "Double", "Float", "BigInteger", "BigDecimal", "UUID",
              "LocalDate", "LocalDateTime", "Instant"}
    primitive = {"int": "Integer", "long": "Long", "short": "Short", "byte": "Byte", "char": "Character", "boolean": "Boolean"}
    lists = {"List", "ArrayList", "LinkedList", "Collection", "Vector", "Iterable"}
    made = {"ArrayList", "LinkedList", "Vector"}

    def creations(self, s):
        t, k = self.text, s.first
        k += t(k) == "final"
        e = self.t.angles(k + 1)
        if t(k) not in self.lists | {"var"} or not self.t.is_word(e) or t(e + 1) != "=" or t(e + 2) != "new" or t(e + 3) not in self.made:
            return []
        given = self.code(k + 2, e - 1) if e > k + 1 else ""
        o = self.t.angles(e + 4)
        own = self.code(e + 5, o - 1) if o > e + 5 else ""
        end = s.end - (t(s.end - 1) == ";")
        if t(o) != "(" or self.mate[o] + 1 != end or not self.sized(o):
            return []
        return [(e, own or given or None)]

    def sized(self, o):
        """Whether the brackets at `o` hold nothing or a capacity (and not another collection)."""
        args = self.args(o)
        if not args:
            return True
        a, b = args[0]
        return len(args) == 1 and (self.toks[a].kind == "num" and b == a + 1 or self.text(b - 1) in ("length", "Length", "Count") or
                                   self.seq(b - 3, "size", "(", ")") or self.declared(self.code(a, b)) == "int")

    def test(self, i):
        t = self.text
        if t(i + 1) != "." or self.t.is_member(i):
            return None
        m, o = t(i + 2), i + 3
        if m == "stream" and self.seq(o, "(", ")", ".") and t(o + 3) in ("anyMatch", "noneMatch") and t(o + 4) == "(":
            e = self.lambda_test(o + 4, "->")
            return Test(i, self.mate[o + 4] + 1, e, t(o + 3) == "anyMatch", "equals", uses={i}) if e else None
        if t(o) != "(":
            return None
        args, end = self.args(o), self.mate[o] + 1
        if len(args) != 1:
            return None
        if m == "contains":
            return Test(i, end, args[0], True, "equals", uses={i})
        if m == "indexOf":
            p = self.position(i, end)
            return Test(p[0], p[1], args[0], p[2], "equals", uses={i}) if p else None
        return None

    def compared(self, a, b, element, name=None):
        """Also `element.equals(E)`, `E.equals(element)` and `Objects.equals(element, E)`."""
        if self.text(b - 1) == ")" and self.seq(self.mate[b - 1] - 2, ".", "equals"):
            o = self.mate[b - 1]
            args = self.args(o)
            pairs = [((a, o - 2), args[0]), (args[0], (a, o - 2))] if len(args) == 1 else \
                [(args[0], args[1]), (args[1], args[0])] if len(args) == 2 and self.seq(a, "Objects") and a + 1 == o - 2 else []
            for (x, y), (p, q) in pairs:
                if element(x) == y and self.plain(p, q) and not any(self.text(i) == name for i in range(p, q)):
                    self.by = "equals"
                    return p, q
            return None
        self.by = "=="
        return super().compared(a, b, element, name)

    def append(self, i):
        if self.seq(i + 1, ".", "add", "(") and not self.t.is_member(i):
            args = self.args(i + 3)
            if len(args) == 1:
                return Append(i, self.mate[i + 3] + 1, args[0])
        return None

    def element(self, head, name):
        a, b = head
        t = self.text
        a0 = a + (t(a) == "final")
        n = self.t.angles(a0 + 1)
        if self.t.is_word(n) and t(n + 1) == ":" and t(n + 2) == name and n + 3 == b:
            v = t(n)
            self.element_kind = t(a0)
            return v, lambda i: t(i) == v and i + 1, {n + 2}
        self.element_kind = None
        return JavaScript.counted(self, head, name, ("int",), (name, ".", "size", "(", ")"),
                                  lambda i, v: self.seq(i, name, ".", "get", "(", v, ")") and i + 6)

    def declared(self, name):
        """The type before the name where it is declared."""
        t, found = self.t, set()
        f = self.tree.root
        for k in range(f.params[0], f.end):
            if t.text(k) != name or not t.is_word(k) or t.is_member(k):
                continue
            if t.is_word(k - 1) and t.text(k - 1) not in ("return", "new", "throw", "case", "in", "else", "do", "await", "is", "as", "not", "and",
                                                          "or", "yield", "out", "ref", "goto", "when"):
                kind = t.text(k - 1)
                if kind in ("var", "auto"):
                    kind = self.element_of(k) if t.text(k + 1) in (":", "in") else None
                found.add(kind)
            elif t.text(k - 1) in (">", "]", "?") and t.text(k + 1) in ("=", ";", ",", ")", ":", "in"):
                found.add(self.type_before(k))
        return found.pop() if len(found) == 1 else None

    def type_before(self, k):
        """The type that ends before token `k`, without spaces."""
        t, a = self.t, k
        while a > 0:
            x = t.text(a - 1)
            if x in (">", ">>"):
                a = t.angles_back(a - 1)
            elif x == "]":
                a = self.mate[a - 1]
            elif x == "?" or x == "." or t.is_word(a - 1) and (t.text(a) in ("<", "[", "?", ".") or a == k):
                a -= 1
            else:
                break
        return t.join(a, k).replace(" ", "")

    def element_of(self, k):
        """The type of the elements that a loop's `var k : collection` runs over."""
        t = self.t
        end = next((s.head[1] for s in self.tree.root.walk() if s.kind == "loop" and s.head and s.head[0] <= k < s.head[1]), None)
        if end != k + 3 or not t.is_word(k + 2):
            return None
        kind = self.declared(t.text(k + 2)) or ""
        m = re.fullmatch(r"(\w+)\[\]|(?:\w+\.)*\w+<([^<>,]+)>", kind)
        return (m[1] or m[2]) if m else None

    def usable(self, type_, tests, appends):
        if not type_ or not self.value_type(type_):
            raise No(f"elements of type {type_} may have another hash code than their equals says")
        for x in tests:
            if x.equal == "==":
                kind = self.declared(self.code(*x.value))
                if self.primitive.get(kind) != type_ or x.kind not in (None, "var", type_) and self.primitive.get(x.kind) != type_:
                    raise No("== compares objects by identity")

    def constant(self, i):
        if self.seq(i, "Pattern", ".", "compile", "(") and not self.t.is_member(i) and re.search(
                r"^\s*import\s+java\.util\.regex\.(?:\*|Pattern)\s*;", self.t.src, re.M):
            args = self.args(i + 3)
            if args and self.literal(*args[0]) and all(self.toks[k].kind == "op" or self.text(k) == "Pattern" or self.t.is_member(k)
                                                       for x in args[1:] for k in range(*x)):
                return self.mate[i + 3] + 1, "pattern"
        return None

    constant_word = "Pattern"

    def value_type(self, type_):
        if type_ in self.values:
            return True
        k = next((k for k in range(len(self.toks)) if self.text(k) in ("enum", "record") and self.text(k + 1) == type_), None)
        if k is None or self.text(k) == "enum":
            return k is not None
        if self.text(k + 2) != "(":
            return False
        body = self.tree.find(self.mate[k + 2], len(self.toks), "{")
        return not any(f.name == "equals" and body < f.name_at < self.mate.get(body, 0) for f in self.t.functions) and all(
            self.text(a) in self.primitive or self.text(a) in self.values and b == a + 2 for a, b in self.args(k + 2))

    def index(self, name, type_):
        have = {" ".join(m.split()) for m in re.findall(r"^\s*import\s+([\w.*]+)\s*;", self.t.src, re.M)}
        short = "java.util.*" in have
        a = "Set" if short or "java.util.Set" in have else "java.util.Set"
        b = "HashSet" if short or "java.util.HashSet" in have else "java.util.HashSet"
        return f"{a}<{type_}> {name} = new {b}<>();"

    def has(self, name, lst, v, found, test):
        return f"{'' if found else '!'}{name}.contains({v})"

    def add(self, name, lst, value, type_, tests):
        return f"{name}.add({value});"

    def added(self, name, lst, value, type_, tests):
        return self.add(name, lst, value, type_, tests).rstrip(";")


class CSharp(Java):
    sync = {"ForEach"}
    unknown = {"goto", "Parallel", "AsParallel"}
    interpolates = r'^(?:\$@?|@\$)"(?s:.*)\{'
    equal = {"=="}
    size = ((".", "Count"),)
    takes = ((".", "Last", "("), (".", "First", "("))
    values = {"int", "long", "short", "byte", "sbyte", "uint", "ulong", "ushort", "char", "bool", "string", "double", "float", "decimal", "nint",
              "nuint", "String", "Int32", "Int64", "Guid", "DateTime", "DateOnly", "TimeSpan"}
    lists = {"List", "IList", "ICollection", "IEnumerable", "IReadOnlyList"}

    def creations(self, s):
        t, k = self.text, s.first
        e = self.t.angles(k + 1)
        if t(k) not in self.lists | {"var"} or not self.t.is_word(e) or t(e + 1) != "=":
            return []
        given = self.code(k + 2, e - 1) if e > k + 1 else ""
        v, end = e + 2, s.end - (t(s.end - 1) == ";")
        if given and self.seq(v, "[", "]") and v + 2 == end:
            return [(e, given)]
        if t(v) != "new":
            return []
        own, o = given, v + 1
        if t(o) == "List":
            o = self.t.angles(v + 2)
            own = self.code(v + 3, o - 1)
        if t(o) == "(" and self.mate[o] + 1 == end and self.sized(o) or self.seq(o, "{", "}") and o + 2 == end:
            return [(e, own)] if own else []
        return []

    def test(self, i):
        t = self.text
        if t(i + 1) != "." or self.t.is_member(i) or t(i + 3) != "(":
            return None
        m, o = t(i + 2), i + 3
        args, end = self.args(o), self.mate[o] + 1
        if len(args) != 1:
            return None
        if m == "Contains":
            return Test(i, end, args[0], True, "equals", uses={i})
        if m in ("Any", "Exists"):
            e = self.lambda_test(o, "=>")
            return Test(i, end, e, True, self.by, uses={i}) if e else None
        if m == "IndexOf":
            p = self.position(i, end)
            return Test(p[0], p[1], args[0], p[2], "equals", uses={i}) if p else None
        return None

    def compared(self, a, b, element, name=None):
        self.by = "=="
        if self.text(b - 1) == ")" and self.seq(self.mate[b - 1] - 2, ".", "Equals"):
            o = self.mate[b - 1]
            args = self.args(o)
            for (x, y), (p, q) in [((a, o - 2), args[0]), (args[0], (a, o - 2))] if len(args) == 1 else []:
                if element(x) == y and self.plain(p, q) and not any(self.text(i) == name for i in range(p, q)):
                    self.by = "equals"
                    return p, q
            return None
        return Dialect.compared(self, a, b, element, name)

    def append(self, i):
        if self.seq(i + 1, ".", "Add", "(") and not self.t.is_member(i):
            args = self.args(i + 3)
            if len(args) == 1:
                return Append(i, self.mate[i + 3] + 1, args[0])
        return None

    def element(self, head, name):
        a, b = head
        t = self.text
        n = a + 1
        if self.t.is_word(a) and t(a) != "ref":
            n = self.t.angles(n)
            n += t(n) == "?"
            if self.t.is_word(n) and t(n + 1) == "in" and t(n + 2) == name and n + 3 == b:
                v = t(n)
                self.element_kind = self.code(a, n)
                return v, lambda i: t(i) == v and i + 1, {n + 2}
        self.element_kind = None
        return JavaScript.counted(self, head, name, ("int", "var"), (name, ".", "Count"), lambda i, v: self.seq(i, name, "[", v, "]") and i + 4)

    def usable(self, type_, tests, appends):
        kind = (type_ or "").rstrip("?")
        parts = kind[1:-1].split(",") if kind.startswith("(") and kind.endswith(")") else [kind]
        if not type_ or not all(self.value_type(p.split()[0]) for p in parts if p.strip()):
            raise No(f"elements of type {type_} may have another hash code than their Equals says")
        if any(re.search(r"\b(?:double|float)\b", kind) and x.equal == "==" for x in tests):
            raise No("== and a set differ for NaN")
        for x in tests:
            if x.equal == "==" and (self.declared(self.code(*x.value)) != type_ or x.kind not in (None, "var", type_)):
                raise No("== may compare converted values")

    def constant(self, i):
        if self.seq(i, "new", "Regex", "(") and re.search(r"^\s*(?:global\s+)?using\s+System\.Text\.RegularExpressions\s*;", self.t.src, re.M):
            args = self.args(i + 2)
            if args and self.literal(*args[0]) and all(self.toks[k].kind == "op" or self.text(k) == "RegexOptions" or self.t.is_member(k)
                                                       for x in args[1:] for k in range(*x)):
                return self.mate[i + 2] + 1, "pattern"
        return None

    constant_word = "var"

    def value_type(self, type_):
        type_ = type_.rstrip("?")
        if type_ in self.values:
            return True
        k = next((k for k in range(len(self.toks)) if self.text(k) == "enum" and self.text(k + 1) == type_), None)
        return k is not None

    def index(self, name, type_):
        whole = re.search(r"\bSystem\s*\.\s*Collections\s*\.\s*Generic\s*\.\s*List\s*<", self.t.src)
        return f"var {name} = new {'System.Collections.Generic.' if whole else ''}HashSet<{type_}>();"

    def has(self, name, lst, v, found, test):
        return f"{'' if found else '!'}{name}.Contains({v})"

    def add(self, name, lst, value, type_, tests):
        return f"{name}.Add({value});"


class Cpp(Java):
    sync = set()
    unknown = {"goto", "setjmp", "longjmp", "asm", "__asm__", "decltype"}
    equal = {"=="}
    size = ((".", "size", "(", ")"), (".", "empty", "(", ")"), (".", "reserve", "("))
    takes = ((".", "front", "("), (".", "back", "("), (".", "at", "("))
    references = True
    new_word = "auto"
    lists = {"vector", "deque", "list"}
    names_ = {"bool", "char", "int", "unsigned", "signed", "short", "long", "float", "double", "size_t", "wchar_t", "char16_t", "char32_t",
              "string"} | {f"{u}int{n}_t" for u in ("", "u") for n in (8, 16, 32, 64)} | {"intptr_t", "uintptr_t", "ptrdiff_t"}

    def __init__(self, t, tree):
        super().__init__(t, tree)
        # x_set, unless the function writes names likeThis
        words = {self.text(k) for k in range(tree.root.first, tree.root.end) if t.is_word(k) and self.text(k - 1) != "::"}
        self.camel = not any("_" in w.strip("_") and not w.endswith("_t") for w in words) and any(re.match(r"[a-z]+[A-Z]", w) for w in words)

    def creations(self, s):
        t, k = self.text, s.first
        k += 2 * self.seq(k, "std", "::")
        if t(k) not in self.lists or t(k + 1) != "<":
            return []
        e = self.t.angles(k + 1)
        end = s.end - (t(s.end - 1) == ";")
        if not self.t.is_word(e) or not (e + 1 == end or self.seq(e + 1, "{", "}") and e + 3 == end or self.seq(e + 1, "=", "{", "}") and e + 4 == end):
            return []
        return [(e, " ".join(self.code(k + 2, e - 1).split()))]

    def span(self, a, b, name):
        """`name.begin(), name.end()` in the arguments a and b."""
        def is_end(x, which):
            p, q = x
            return self.seq(p, name, ".") and self.text(p + 2) in (which, "c" + which) and self.seq(p + 3, "(", ")") and p + 5 == q or \
                self.seq(p, "std", "::", which, "(", name, ")") and p + 6 == q
        return is_end(a, "begin") and is_end(b, "end")

    def test(self, i):
        t, name = self.text, self.text(i)
        o = self.t.up[i]
        if o > 0 and t(o - 1) in ("begin", "cbegin") and self.seq(o - 3, "std", "::"):
            o = self.t.up[o]
        if o < 1 or t(o) != "(":
            return None
        f = t(o - 1)
        first = o - 1
        while t(first - 1) == "::":
            first -= 2
        spelled = self.t.join(first, o).replace(" ", "")
        args, end = self.args(o), self.mate[o] + 1
        uses = {k for k in range(first, end) if t(k) == name}
        if spelled in ("std::find", "std::count", "find", "count") and len(args) == 3 and self.span(args[0], args[1], name) and i == min(uses):
            if f == "count":
                if t(end) in ("==", "!=", ">") and t(end + 1) == "0" and self.boundary(first, end + 2):
                    return Test(first, end + 2, args[2], t(end) != "==", uses=uses)
                return None
            for a, b in ((end + 1, end), (first - 6, first - 1)):
                if t(b) in ("==", "!=") and self.seq(a, name, ".") and t(a + 2) in ("end", "cend") and self.seq(a + 3, "(", ")"):
                    p, q = min(first, a), max(end, a + 5)
                    if self.boundary(p, q):
                        return Test(p, q, args[2], t(b) == "!=", uses=uses | {a})
            return None
        if spelled in ("std::ranges::contains", "ranges::contains") and len(args) == 2 and args[0] == (i, i + 1):
            return Test(first, end, args[1], True, uses=uses)
        if spelled in ("std::ranges::find", "ranges::find") and len(args) == 2 and args[0] == (i, i + 1) and t(end) in ("==", "!=") and \
                self.seq(end + 1, name, ".", "end", "(", ")") and self.boundary(first, end + 6):
            return Test(first, end + 6, args[1], t(end) == "!=", uses=uses | {end + 1})
        return None

    def append(self, i):
        if self.t.is_member(i) or self.text(i + 1) != "." or self.text(i + 2) not in ("push_back", "emplace_back") or self.text(i + 3) != "(":
            return None
        args = self.args(i + 3)
        return Append(i, self.mate[i + 3] + 1, args[0]) if len(args) == 1 else None

    def compared(self, a, b, element, name=None):
        self.by = "=="
        return Dialect.compared(self, a, b, element, name)

    def element(self, head, name):
        a, b = head
        t = self.text
        if t(b - 1) == name and t(b - 2) == ":" and self.t.is_word(b - 3):
            v = t(b - 3)
            words = [t(k) for k in range(a, b - 3)]
            if "&" in words and "const" not in words or "&&" in words:
                return None
            self.element_kind = self.bare(self.code(a, b - 3))
            return v, lambda i: t(i) == v and i + 1, {b - 1}
        self.element_kind = None
        k = next((k for k in range(a, b) if t(k) == "="), a)
        return JavaScript.counted(self, (k - 1, b), name, (), (name, ".", "size", "(", ")"), lambda i, v: self.seq(i, name, "[", v, "]") and i + 4) \
            if k > a else None

    def declared(self, name):
        """The type of a variable without const and &."""
        t, found, f = self.t, set(), self.tree.root
        for k in range(f.params[0], f.end):
            if t.text(k) != name or not t.is_word(k) or t.is_member(k) or t.text(k + 1) not in ("=", ";", ",", ")", ":", "{"):
                continue
            a = k
            while a > f.params[0]:
                x = t.text(a - 1)
                if x in (">", ">>"):
                    a = t.angles_back(a - 1)
                elif x in ("&", "*", "::", "&&") or t.is_word(a - 1) and x not in ("return", "case", "else", "throw", "new", "delete", "goto"):
                    a -= 1
                else:
                    break
            words = [t.text(j) for j in range(a, k)]
            if not any(self.t.is_word(j) for j in range(a, k)) or t.text(a) == "&" or t.text(a) == "*":
                continue
            if a > f.params[0] and t.text(a - 1) not in ("(", ",", ";", "{", "}", ")") and not (t.text(a - 1) in ("<", ">")):
                continue
            if "auto" in words and "*" not in words:
                found.add(self.element_of(k) if t.text(k + 1) == ":" else None)
            else:
                found.add(self.bare(t.code(a, k)))
        return found.pop() if len(found) == 1 else None

    @staticmethod
    def bare(kind):
        kind = re.sub(r"\b(?:const|constexpr|static|volatile|std::|register)\b(?!::)|std::|&", " ", kind)
        return re.sub(r" ?([<>,*]) ?", r"\1", " ".join(kind.split()))

    def element_of(self, k):
        end = next((s.head[1] for s in self.tree.root.walk() if s.kind == "loop" and s.head and s.head[0] <= k < s.head[1]), None)
        if end != k + 3 or not self.t.is_word(k + 2):
            return None
        m = re.fullmatch(r"(?:vector|span|deque|list|set|initializer_list)<(.+)>", self.declared(self.text(k + 2)) or "")
        return m[1] if m else None

    def constant(self, i):
        """`std::regex(...)`: matching does not change it."""
        return None

    def usable(self, type_, tests, appends):
        kind = self.bare(type_ or "")
        words = kind.replace("*", " ").split()
        if not kind or not (kind.endswith("*") or all(w in self.names_ for w in words)):
            raise No(f"std::hash may not know {type_}")
        for x in tests + appends:
            a, b = self.unmoved(x.value)
            if self.declared(self.code(a, b)) != kind and not (kind in ("int", "string") and self.literal_kind(a, b) == kind):
                raise No(f"{self.code(*x.value)} may have another type than the elements ({type_})")
        if any(x.loop and x.kind not in (None, "auto", kind) for x in tests):
            raise No("the search compares converted values")

    def literal_kind(self, a, b):
        return "int" if self.simple(a, b) and re.fullmatch(r"\d{1,9}", self.text(b - 1)) else None

    def unmoved(self, value):
        """`x` of `std::move(x)`"""
        a, b = value
        return (a + 4, b - 1) if self.seq(a, "std", "::", "move", "(") and self.mate[a + 3] == b - 1 else value

    def index(self, name, type_):
        return f"std::unordered_set<{type_}> {name};"

    def has(self, name, lst, v, found, test):
        return f"{name}.count({v}) {'!=' if found else '=='} 0"

    def add(self, name, lst, value, type_, tests):
        return f"{name}.insert({value});"

    def added(self, name, lst, value, type_, tests):
        return f"{name}.insert({value}).second"

    bare_value = unmoved

    def whole(self, src):
        """The file with the header that the edit needs."""
        if re.search(r"^[ \t]*#[ \t]*include[ \t]*<unordered_set>", src, re.M):
            return src
        have = list(re.finditer(r"^[ \t]*#[ \t]*include[ \t]*<[\w/.]+>[^\n]*\n", src, re.M))
        if not have:
            m = re.search(r"^[ \t]*#[ \t]*include[^\n]*\n", src, re.M)
            at = m.end() if m else 0
        else:
            at = next((m.start() for m in have if m[0].split("<")[1] > "unordered_set>"), have[-1].end())
            depth = lambda k: len(re.findall(r"^[ \t]*#[ \t]*if", src[:k], re.M)) - len(re.findall(r"^[ \t]*#[ \t]*endif", src[:k], re.M))  # noqa: E731
            at = next((k for k in [at] + [m.end() for m in have] if depth(k) <= depth(have[0].start())), at)
        return src[:at] + "#include <unordered_set>\n" + src[at:]


class Rust(Dialect):
    camel = False
    sync = {"for_each"}
    unknown = set()
    equal = {"=="}
    size = ((".", "len", "(", ")"), (".", "is_empty", "(", ")"), (".", "reserve", "("))
    takes = ((".", "iter", "(", ")"), (".", "first", "("), (".", "last", "("), (".", "get", "("))
    new_word = "let"
    copies = {"bool", "char", "usize", "isize"} | {f"{s}{n}" for s in "iu" for n in (8, 16, 32, 64, 128)}

    def creations(self, s):
        t, k = self.text, s.first
        if not self.seq(k, "let", "mut") or not self.t.is_word(k + 2):
            return []
        n, e, kind = k + 2, k + 3, None
        end = s.end - (t(s.end - 1) == ";")
        if t(e) == ":":
            e = self.tree.find(e, end, "=")
            m = re.fullmatch(r"(?:std::vec::)?Vec<(.+)>", self.code(k + 4, e), re.S)
            if not m:
                return []
            kind = m[1] if m[1] != "_" else None
        if t(e) != "=":
            return []
        v = self.code(e + 1, end)
        m = re.fullmatch(r"Vec::(?:<(.+)>::)?(?:new\(\)|with_capacity\(.*\))|vec!\s*(?:\[\s*\]|\(\s*\))", v, re.S)
        return [(n, kind or m[1])] if m else []

    def test(self, i):
        t = self.text
        if t(i + 1) != "." or self.t.is_member(i):
            return None
        m, o = t(i + 2), i + 3
        if m == "contains" and t(o) == "(":
            args = self.args(o)
            return Test(i, self.mate[o] + 1, args[0], True, uses={i}, by_ref=True) if len(args) == 1 else None
        if m == "iter" and self.seq(o, "(", ")", ".", "any", "("):
            o += 4
            args = self.args(o)
            if len(args) != 1:
                return None
            a, b = args[0]
            ref = t(a + 1) == "&"
            if not (t(a) == "|" and self.t.is_word(a + 1 + ref) and t(a + 2 + ref) == "|"):
                return None
            v = t(a + 1 + ref)
            e = self.pattern(a + 3 + ref, b, v, ref)
            return Test(i, self.mate[o] + 1, e[0], True, uses={i}, by_ref=e[1]) if e else None
        return None

    def pattern(self, a, b, v, ref):
        """`v == E` with v an element (`ref`) or a reference to one: (E, whether E is a reference)."""
        for deref in (False, True):
            e = self.compared(a, b, lambda i: (self.seq(i, "*", v) and i + 2) if deref else self.text(i) == v and i + 1, v)
            if e:
                p, q = e
                by_ref = not ref and not deref
                if not by_ref and self.text(p) == "*" and self.toks[p].kind == "op":
                    return (p + 1, q), True
                return e, by_ref
        return None

    def append(self, i):
        if self.seq(i + 1, ".", "push", "(") and not self.t.is_member(i):
            args = self.args(i + 3)
            if len(args) == 1:
                return Append(i, self.mate[i + 3] + 1, args[0])
        return None

    def element(self, head, name):
        a, b = head
        t = self.text
        ref = t(a) == "&"
        n = a + ref
        if not (self.t.is_word(n) and t(n + 1) == "in"):
            return None
        k = n + 2
        if self.seq(k, "&", name) and k + 2 == b or self.seq(k, name, ".", "iter", "(", ")") and k + 5 == b:
            v = t(n)
            self.element_ref = ref
            return v, lambda i: t(i) == v and i + 1, {x for x in range(k, b) if t(x) == name}
        return None

    def usable(self, type_, tests, appends):
        if type_ in ("f32", "f64"):
            raise No("floating-point numbers have no hash")

    def index(self, name, type_):
        known = re.search(r"^\s*use\s+std::collections::(?:HashSet|\*|\{[^}]*\bHashSet\b[^}]*\})\s*;", self.t.src, re.M)
        kind = f"::<{type_}>" if type_ and "'" not in type_ else ""
        return f"let mut {name} = {'' if known else 'std::collections::'}HashSet{kind}::new();"

    def has(self, name, lst, v, found, test):
        return f"{'' if found else '!'}{name}.contains({'' if test.by_ref else '&'}{v})"

    def add(self, name, lst, value, type_, tests):
        return f"{name}.insert({self.owned(value, type_)});"

    def added(self, name, lst, value, type_, tests):
        # A clone for every value would cost more than a second look at the new ones.
        return f"{name}.insert({value})" if self.owned(value, type_) == value else None

    def bare_value(self, value):
        a, b = value
        while a < b and self.text(a) in ("&", "*") and self.toks[a].kind == "op":
            a += 1
        return a, b

    constant_word = "let"

    def constant(self, i):
        k = i
        while self.t.is_word(k) and self.text(k + 1) == "::":
            k += 2
        if self.text(k) == "new" and self.text(k - 2) == "Regex" and self.text(k + 1) == "(" and self.literal(k + 2, self.mate[k + 1]) and \
                self.seq(self.mate[k + 1] + 1, ".", "unwrap", "(", ")") and not self.t.is_member(i):
            return self.mate[k + 1] + 5, "pattern"
        return None

    def owned(self, value, type_):
        """The value once more: a copy, or a clone where it would be moved."""
        if type_ in self.copies or (type_ or "").startswith("&") and "mut" not in type_ or not re.fullmatch(r"\w+(?:\.\w+)*", value) or \
                re.fullmatch(r"\d\w*(?:\.\d+)?", value):
            return value
        t, f = self.t, self.tree.root
        for k in range(f.first, f.end) if "." not in value else ():
            if t.text(k) == value and t.is_word(k):
                head = next((s.head for s in f.walk() if s.kind == "loop" and s.word == "for" and s.head[0] <= k < s.head[1]), None)
                if head and t.text(k - 1) == "&" and k < self.tree.find(*head, "in"):
                    return value                        # for &x in list, for (i, &x) in list.iter().enumerate()
                if t.text(k + 1) == "in" and t.text(k - 1) == "for" and self.element_copies(k + 2):
                    return value
                break
        return value + ".clone()"

    def element_copies(self, k):
        """Whether the loop over the tokens from `k` on gives references or numbers."""
        end = next((s.head[1] for s in self.tree.root.walk() if s.kind == "loop" and s.head and s.head[0] <= k < s.head[1]), k)
        if self.text(k) == "&" or self.seq(end - 4, ".", "iter", "(", ")"):
            return True
        name, f = self.text(k), self.tree.root
        for j in range(*f.params):
            if self.seq(j, name, ":") and end == k + 1:
                kind = self.code(j + 2, self.tree.find(j + 2, f.params[1], ",")).rstrip(") ")
                return kind.startswith("&") or bool(re.fullmatch(r"Vec<(\w+)>", kind)) and kind[4:-1] in self.copies
        return False


class Ruby(Dialect):
    camel = False
    semi = ""
    fields = False
    sync = {"each", "each_with_index", "each_with_object", "each_slice", "each_cons", "each_pair", "each_key", "each_value", "each_char",
            "each_line", "each_byte", "each_entry", "reverse_each", "each_index", "map", "collect", "flat_map", "select", "filter", "reject",
            "filter_map", "times", "upto", "downto", "step", "inject", "reduce", "sum", "count", "find", "detect", "any?", "all?", "none?",
            "find_index", "partition", "group_by", "sort_by", "min_by", "max_by", "to_h", "loop", "tap", "then"}
    unknown = {"eval", "binding", "instance_eval", "class_eval", "instance_exec", "local_variable_get", "local_variable_set", "ObjectSpace", "callcc",
               "redo", "retry"}
    interpolates = r"#\{"
    size = ((".", "size"), (".", "length"), (".", "empty?"), (".", "count"))
    takes = ((".", "first"), (".", "last"), (".", "join"))
    # Methods that leave a string as it is.
    pure = sync | {"include?", "member?", "push", "append", "size", "length", "empty?", "puts", "print", "p", "to_s", "to_i", "to_sym", "upcase", "downcase",
                   "strip", "split", "join", "index", "key?", "nil?", "is_a?", "start_with?", "end_with?", "first", "last", "Integer", "String",
                   "chomp", "freeze", "dup", "hash", "eql?", "equal?", "zero?", "even?", "odd?", "abs", "round"}

    def creations(self, s):
        k = s.first
        if self.t.is_word(k) and self.text(k + 1) == "=" and (self.seq(k + 2, "[", "]") and s.end - (self.text(s.end - 1) == ";") == k + 4 or
                                                               self.seq(k + 2, "Array", ".", "new") and s.end == k + 5):
            return [(k, None)] if re.match(r"[a-z_]", self.text(k)) else []
        return []

    def call(self, i):
        """The one argument of the call of the method at `i`, with or without brackets: (a, b, end) or None."""
        t = self.text
        if t(i + 1) == "(" and self.toks[i + 1].start == self.toks[i].end:
            args = self.args(i + 1)
            return (*args[0], self.mate[i + 1] + 1) if len(args) == 1 and t(args[0][0]) not in ("*", "&", "**") else None
        k = i + 1
        if k >= len(self.toks) or self.toks[k].nl or t(k) in ("*", "&"):
            return None
        while k < len(self.toks) and not self.toks[k].nl and t(k) not in (")", "]", "}", ";", ",", "&&", "||", "?", ":", "then", "if", "unless",
                                                                           "while", "until", "and", "or", "do", "{", "end", "=", "==", "!=", "+", "-"):
            k = self.tree.skip(k)
        return (i + 1, k, k) if k > i + 1 and t(k) != "," else None

    def test(self, i):
        t = self.text
        if t(i + 1) != "." or self.t.is_member(i):
            return None
        m = t(i + 2)
        if m in ("include?", "member?"):
            c = self.call(i + 2)
            return Test(i, c[2], c[:2], True, uses={i}) if c else None
        if m in ("index", "find_index"):
            c = self.call(i + 2)
            if c and t(i + 3) == "(" and self.seq(c[2], ".", "nil?"):
                return Test(i, c[2] + 2, c[:2], False, uses={i})
        if m in ("any?", "none?") and t(i + 3) == "{" and self.seq(i + 4, "|") and self.t.is_word(i + 5) and t(i + 6) == "|":
            v, end = t(i + 5), self.mate[i + 3]
            e = self.compared(i + 7, end, lambda k: t(k) == v and k + 1, v)
            return Test(i, end + 1, e, m == "any?", uses={i}) if e else None
        return None

    def append(self, i):
        t = self.text
        if self.t.is_member(i):
            return None
        s = self.tree.around(i)[-1]
        end = s.end - (t(s.end - 1) == ";")
        if t(i + 1) == "<<" and s.first == i and s.kind == "simple":
            return Append(i, end, (i + 2, end))
        if t(i + 1) == "." and t(i + 2) in ("push", "append"):
            c = self.call(i + 2)
            return Append(i, c[2], c[:2]) if c else None
        return None

    def prepare(self, tests, appends, shared):
        """Strings can be values of the set only if nothing can change them while the list is searched."""
        f = self.tree.root
        self.strings = True
        for k in range(f.first, f.end):
            if self.t.is_word(k) and (self.t.is_member(k) or self.text(k + 1) == "(") and not self.harmless(k) and k != self.name_at() or \
                    self.text(k) == "<<" and not any(x.first == k - 1 for x in appends) and not self.array(k - 1) or self.text(k) == "yield" or \
                    self.text(k) == "]" and self.text(k + 1).endswith("=") and self.text(k + 1) not in ("==", "!=", "<=", ">=", "==="):
                self.strings = False
        self.shared_key = None
        if shared:
            self.shared_key = self.names("plain", "")
            return f"{self.shared_key} = {self.kinds(self.code(*tests[0].value))}"
        return None

    def array(self, k):
        """Whether the word at `k` is a variable that only ever is an array made here."""
        name, made = self.text(k), 0
        if not self.t.is_word(k) or self.t.is_member(k) or any(self.text(j) == name for j in range(*self.tree.root.params)):
            return False
        for j in range(self.tree.root.first, self.tree.root.end):
            if self.text(j) == name and self.t.is_word(j) and not self.t.is_member(j):
                if self.text(j - 1) in ("|", ",", "for") or self.text(j + 1) == "," or self.text(j + 1).endswith("=") and self.text(j + 1) not in ("=", "==", "!=", "<=", ">="):
                    return False
                if self.text(j + 1) == "=":
                    if not (self.seq(j + 2, "[", "]") or self.seq(j + 2, "Array", ".", "new")):
                        return False
                    made += 1
        return made > 0

    def harmless(self, k):
        """Whether the call of the method at `k` leaves every string as it is: one that is known to, or one without
        arguments that looks like an attribute."""
        w = self.text(k)
        if w in self.pure or w == "new" and self.text(k - 2) in ("Array", "Hash", "Set", "String", "Struct"):
            return True
        return self.t.is_member(k) and w[-1] not in "!=" and w not in ("clear", "call") and (
            k + 1 == len(self.toks) or self.toks[k + 1].nl or self.text(k + 1) in (")", "]", "}", ",", ";", ".", "&.", "?", ":", "&&", "||", "==", "!=", "+", "-",
                                                                                   "<", ">", "<=", ">=", "if", "unless", "and", "or", "then", "do"))

    def name_at(self):
        return next((k for k in range(self.tree.root.first, self.tree.root.end) if self.text(k) == self.tree.root.word), -1)

    def kinds(self, v):
        return " || ".join(f"{k} === {v}" for k in ("Integer", "Symbol", "String")[:2 + self.strings])

    def index(self, name, type_):
        return f"{name} = {{}}\n{name}_all = true"

    def has(self, name, lst, v, found, test):
        plain = self.shared_key or f"({self.kinds(v)})"
        a, b = test.value
        o = "" if self.t.up[a] != self.t.up[test.first] else "("        # `list.include? x`
        old = (self.code(test.first, a).rstrip() + o if o else self.t.src[self.toks[test.first].start:self.toks[a].start]) + v + self.t.src[self.toks[b - 1].end:self.toks[test.end - 1].end] + (")" if o else "")
        return f"({name}_all && {plain} ? {'' if found else '!'}{name}.key?({v}) : {old})"

    def add(self, name, lst, value, type_, tests):
        return f"{self.shared_key or self.kinds(value)} ? {name}[{value}] = true : {name}_all = false"


DIALECTS = {"javascript": JavaScript, "typescript": JavaScript, "php": Php, "go": Go, "java": Java, "csharp": CSharp, "cpp": Cpp, "rust": Rust,
            "ruby": Ruby}


# ------------------------------------------------------------------- writing
class Writer:
    """Makes edits that fit the way the file is written."""

    def __init__(self, d):
        self.d, self.t, self.toks, self.src = d, d.t, d.toks, d.t.src
        self.eol = "\r\n" if "\r\n" in self.src else "\n"
        self.edits = []

    def indent(self, i):
        """The white space before the line of token `i`."""
        at = self.src.rfind("\n", 0, self.toks[i].start) + 1
        return re.match(r"[ \t]*", self.src[at:]).group(0)

    @property
    def unit(self):
        """One step of indentation."""
        steps = {}
        last = ""
        for m in re.finditer(r"^([ \t]*)\S", self.src, re.M):
            if len(m[1]) > len(last) and m[1].startswith(last):
                step = m[1][len(last):]
                steps[step] = steps.get(step, 0) + 1
            last = m[1]
        return max(steps, key=steps.get) if steps else "    "

    def put(self, start, end, new):
        self.edits.append((start, end, new))

    def lines(self, code, indent):
        return (self.eol + indent).join(code.replace("\r\n", "\n").split("\n"))

    def after(self, s, code):
        """Run `code` after the statement `s` of a block."""
        last = self.toks[s.end - 1]
        rest = re.compile(r"[^\n]*").match(self.src, last.end)
        more = s.end < len(self.toks) and self.toks[s.end].start < rest.end()
        if more or "/*" in rest[0]:
            if self.d.lang == "ruby":
                raise No("the list's creation shares its line")
            self.put(last.end, last.end, " " + self.lines(code, self.indent(s.first)))
        else:
            at = rest.end() - rest[0].endswith("\r")
            self.put(at, at, self.eol + self.indent(s.first) + self.lines(code, self.indent(s.first)))

    def before(self, s, code):
        """Run `code` right before the statement `s`."""
        up, first = s.up, self.toks[s.first]
        ind = self.indent(s.first)
        ruby = self.d.lang == "ruby"
        if up.kind == "block" or up.kind == "fn" and up.braces:
            if first.nl:
                self.put(first.start, first.start, self.lines(code, ind) + self.eol + ind)
            else:
                self.put(first.start, first.start, code.replace("\n", "; " if ruby else " ") + ("; " if ruby or self.d.lang == "go" else " "))
        elif ruby and up.modifier is not None:
            self.unfold(s, up, code)
        elif up.kind == "fn" and self.d.lang in ("javascript", "typescript"):
            self.block_body(s, code)
        elif up.kind in ("if", "loop", "with") and self.d.lang not in ("ruby", "rust", "go"):
            self.braces(s, code)
        else:
            raise No("no place for a statement")

    def braces(self, s, code):
        """`if (x) s` -> `if (x) { code s }`"""
        prev = self.toks[s.first - 1]
        ind, unit = self.indent(s.up.first), self.unit
        last = self.toks[s.end - 1].end
        gap = self.src[prev.end:self.toks[s.first].start]
        if gap.strip():
            raise No("a comment between a condition and its statement")
        inner = self.eol + ind + unit
        self.put(prev.end, self.toks[s.first].start, " {" + inner + self.lines(code, ind + unit) + inner)
        self.put(last, last, self.eol + ind + "}")

    def block_body(self, s, code):
        """`x => s` -> `x => { code return s; }`"""
        a, b = self.toks[s.first].start, self.toks[s.end - 1].end
        ind, unit = self.indent(s.up.first), self.unit
        inner = self.eol + ind + unit
        self.put(a, a, "{" + inner + self.lines(code, ind + unit) + inner + "return ")
        self.put(b, b, ";" + self.eol + ind + "}")

    def unfold(self, s, up, code):
        """`s if x` -> `if x; code; s; end`"""
        a, b = self.toks[up.first].start, self.toks[up.end - 1].end
        head = self.toks[up.head[0]].start, self.toks[up.head[1] - 1].end
        body = self.toks[s.first].start, self.toks[s.end - 1].end
        ind, unit = self.indent(up.first), self.unit
        own = self.toks[up.first].nl and (up.end >= len(self.toks) or self.toks[up.end].nl)
        inner = self.eol + ind + unit
        if own:
            self.put(a, b, lambda sub: f"{up.word} {sub(*head)}{inner}{self.lines(code, ind + unit)}{inner}{sub(*body)}{self.eol}{ind}end")
        else:
            flat = "; ".join(code.split("\n"))
            self.put(a, b, lambda sub: f"({flat}; {sub(*body)}) {up.word} {sub(*head)}")

    def rendered(self, a, b, edits=None):
        """The text [a, b) with the edits in it made."""
        edits = sorted(self.edits if edits is None else edits, key=lambda e: (e[0], e[1] > e[0], -e[1]))
        out, k, i = [], a, 0
        while i < len(edits):
            start, end, new = edits[i]
            j = i + 1
            while j < len(edits) and edits[j][1] <= end and edits[j][0] < end:
                j += 1
            inside, i = edits[i + 1:j], j
            if start < a or end > b:
                continue
            if start < k:
                raise No("two edits overlap")
            if callable(new):
                new = new(lambda x, y, inside=inside: self.rendered(x, y, inside))
            elif inside:
                raise No("two edits overlap")
            out += [self.src[k:start], new]
            k = end
        return "".join(out) + self.src[k:b]


# ------------------------------------------------------------------- recipes
class Work:
    """One function under consideration."""

    def __init__(self, t, f):
        self.t, self.toks, self.f = t, t.toks, f
        self.tree = Tree(t, f)
        self.d = DIALECTS[t.lang](t, self.tree)
        self.root = self.tree.root
        words = {x.text for x in self.toks[f.first:f.last + 1] if x.kind == "word"} | \
            {x.text for x in self.toks[f.first:f.last + 1] if x.kind == "op" and x.text == "$"}
        if words & self.d.unknown:
            raise No(f"{sorted(words & self.d.unknown)[0]} in the function")
        if any(x.kind in ("pp", "html") for x in self.toks[f.first:f.last + 1]):
            raise No("a preprocessor line in the function")

    def simple(self):
        return [s for s in self.root.walk() if s.kind == "simple"]

    def mentions(self, name):
        d = self.d
        return [i for i in range(self.root.first, self.root.end)
                if self.toks[i].kind == "word" and self.toks[i].text == name and not self.t.is_member(i) and not d.key(i)]

    def synchronous(self, fn):
        """Whether the callback `fn` has run for the last time when the call it is an argument of returns."""
        t = self.t
        if self.t.lang == "ruby":
            k = fn.first - 1
            if t.text(k) == ")":
                k = self.t.mate[k] - 1
            return t.text(k) in self.d.sync or t.is_word(k) and t.text(k - 1) != "." and k > 0 and self.ruby_receiver(k)
        o = t.up[fn.first]
        return o > 0 and t.text(o) == "(" and t.text(o - 1) in self.d.sync and t.text(o - 2) in self.t.syntax.member

    def ruby_receiver(self, k):
        return False

    def path(self, i, inside):
        """The statements around token `i` below the statement `inside`, outermost first."""
        around = self.tree.around(i)
        return around[around.index(inside) + 1:]

    def repeated(self, path):
        return any(s.kind == "loop" or s.kind == "fn" for s in path)

    # -- search loops
    def search_loop(self, s, name):
        """`for (x of name) if (x == E) { action; break }`: a Test, or None."""
        d, t = self.d, self.t
        if s.kind != "loop" or s.word not in ("for", "foreach") or not s.head or len(s.body) != 1:
            return None
        e = d.element(s.head, name)
        if not e:
            return None
        v, element, uses = e
        kind = getattr(d, "element_kind", None)
        test = s.body[0]
        if test.kind == "block":
            if len(test.body) != 1:
                return None
            test = test.body[0]
        if test.kind != "if" or len(test.body) != 1 or not test.head:
            return None
        if t.lang == "rust":
            value = d.pattern(*test.head, v, d.element_ref)
            value, by_ref = value if value else (None, False)
        else:
            value, by_ref = d.compared(*test.head, element, v), False
        if not value:
            return None
        body = test.body[0]
        action = body.body if body.kind == "block" else [body]
        if not action:
            return None
        inside = range(body.first, body.end)
        uses = uses | {i for i in range(*test.head) if t.text(i) == name}
        if any(self.toks[i].text == v and self.toks[i].kind == "word" and not t.is_member(i) for i in inside):
            return None
        # The variable must not be seen after the loop.
        if any(self.toks[i].text == v and self.toks[i].kind == "word" and not t.is_member(i) and not s.first <= i < s.end
               for i in range(self.root.first, self.root.end)) and t.lang in ("php", "javascript", "typescript") and \
                t.text(s.head[0]) not in ("const", "let"):
            return None
        last = action[-1]
        words = [t.text(k) for k in range(last.first, last.end) if t.text(k) != ";"]
        r = Test(s.first, s.end, value, True, "strict" if t.lang in ("javascript", "typescript") else "===" if t.lang == "php" else
                 getattr(d, "by", "=="), s, action, uses, by_ref)
        r.kind, r.body = kind, body
        r.stops = words == ["break"]
        for a in action[:-1] if last.kind == "simple" and (r.stops or words[:1] in (["return"], ["throw"], ["continue"], ["break"])) else action:
            for x in a.walk():
                if x.kind not in ("simple", "block", "if") or x.kind == "simple" and t.text(x.first) in d.jumps:
                    return None
        if not r.stops and words[:1] in (["return"], ["throw"]):
            return r
        if not r.stops and words[:1] in (["continue"], ["break"]):
            if len(words) != 2:
                return None         # `continue` of the search loop itself
            r.level = t.lang == "php"
            return r if not r.level or words[1].isdigit() and int(words[1]) > 1 else None
        if not r.stops and not all(self.constant(a) for a in action):
            return None             # runs once for every match
        return r

    def constant(self, a):
        """`found = true;`"""
        ks = [k for k in range(a.first, a.end) if self.t.text(k) != ";"]
        return a.kind == "simple" and len(ks) == 3 and self.t.text(ks[1]) == "=" and self.toks[ks[2]].kind in ("num", "word") and \
            self.t.text(ks[2]).lower() in ("true", "false", "1", "0")

    # -- growing-list
    def growing(self):
        out = []
        for s in self.simple():
            for n, kind in self.d.creations(s):
                try:
                    out.append(self.grown(s, n, kind))
                except No:
                    pass
        return out

    def siblings(self, s):
        """(the statement whose block holds `s`, the statements of that block, the index of `s`)"""
        up = s.up
        if up is None or not (up.kind == "block" or up.kind == "fn" and up.braces):
            raise No("the list is created under a condition")
        return up, up.body, up.body.index(s)

    def grown(self, s, n, kind):
        d, t, name = self.d, self.t, self.t.text(n)
        block, body, at = self.siblings(s)
        uses = [i for i in self.mentions(name) if i != n]
        if any(i < n for i in uses) or any(self.toks[i].text == name for i in range(*self.root.params)):
            raise No("the list has other uses before")
        tests, appends, rest = [], [], []
        loops = [x for x in self.root.walk() if x.kind == "loop"]
        for x in loops:
            r = self.search_loop(x, name)
            if r:
                tests.append(r)
        claimed = set().union(*(r.uses for r in tests)) if tests else set()
        for i in uses:
            r = d.test(i) if i not in claimed else None
            if r:
                tests.append(r)
                claimed |= r.uses
        for i in uses:
            a = d.append(i) if i not in claimed else None
            if a:
                appends.append(a)
                claimed |= {k for k in uses if a.first <= k < a.value[0]}      # list = append(list, x)
            elif i not in claimed:
                rest.append(i)
        if not tests or not appends:
            raise No("no search and append")
        where = lambda i: next((k for k, x in enumerate(body) if x.first <= i < x.end), None)   # noqa: E731
        spots = [where(x.first) for x in tests + appends]
        if None in spots or min(spots) <= at:
            raise No("the list is used outside of the block that creates it")
        last = max(where(x.first) for x in tests)           # what comes after the last search does not matter
        appends = [x for x in appends if where(x.first) <= last]
        if not appends:
            raise No("no append before a search")
        if any(x.kind == "case" for x in body[at:last + 1]):
            raise No("the list is created in one case of a switch")
        if not any(self.repeated(self.path(x.first, block)) for x in tests):
            raise No("the search is not repeated")
        for i in [x.first for x in tests + appends] + rest:
            path = self.path(i, block)
            if i >= body[last].end and not (t.lang in ("javascript", "typescript") and any(
                    x.kind == "fn" and x.up.kind == "simple" and t.text(x.up.first) in ("function", "async") for x in path)):
                continue        # (a JavaScript function can be called before the statement that declares it)
            if any(x.kind in ("class", "macro") for x in path) or not all(self.synchronous(x) for x in path if x.kind == "fn"):
                raise No("a function that may run later uses the list")
        for i in rest:
            if i < body[last].end and not d.reads(i) and not self.returns(i):
                raise No(f"line {self.toks[i].line}: {name} may change or be known by another name")
        if d.interpolates or t.lang == "csharp":
            word = re.compile(rf"(?<!\w){re.escape(name)}(?!\w)")
            if any(self.toks[k].kind == "str" and d.holes(k) and word.search(self.toks[k].text) for k in range(n, body[last].end)):
                raise No("a string mentions the list")
        d.usable(kind, tests, appends)
        shared = self.shared(tests, appends)
        first = d.prepare(tests, appends, shared is not None)
        set_ = d.names(name, "set")
        w = Writer(d)
        w.after(s, d.index(set_, kind))
        if first:
            w.before(shared, first)
        if not self.at_once(w, tests, appends, set_, name, kind):
            for x in tests:
                self.answer(w, x, self.has(w, x, set_, name))
            for x in appends:
                self.mirror(w, x, set_, name, kind, tests)
        lines = sorted({self.toks[x.first].line for x in tests})
        return Found("growing-list", f"a set beside {name} answers the search{'es' if len(tests) > 1 else ''} in line "
                     + ", ".join(map(str, lines)), w)

    def has(self, w, x, set_, name):
        """The set's answer to a search. Where the answer mentions the value more than once, a value that is computed
        gets a name first."""
        d, t = self.d, self.t
        a, b = x.value
        if t.lang not in ("php", "ruby") or d.plain(a, b):
            return d.has(set_, name, d.code(a, b), x.found, x)
        s = self.tree.around(x.first)[-1]
        k = s.head[0] if s.kind == "if" and s.head else s.first
        while k < x.first and (t.text(k) in ("(", "!", "not") or s.kind == "simple" and (t.text(k + 1) == "=" or t.text(k) == "=")):
            k += 1
        if k != x.first or s.kind not in ("if", "simple"):
            raise No("something else is computed before the value")
        value = d.temporary()
        w.before(s, d.named(value, d.code(a, b)))
        return d.has(set_, name, value, x.found, x)

    def at_once(self, w, tests, appends, set_, name, kind):
        """Let one insertion into the set answer the only search and keep the value of the only append, where a value
        that is new is appended before anything else happens: `if (set.add(x)) list.add(x);`"""
        d, t = self.d, self.t
        if len(tests) != 1 or len(appends) != 1:
            return False
        x, y = tests[0], appends[0]
        (a, b), (p, q) = d.bare_value(x.value), d.bare_value(y.value)
        if t.join(a, b) != t.join(p, q) or not d.plain(a, b):
            return False
        code = d.added(set_, name, d.code(p, q) if t.lang == "cpp" else d.code(*y.value), kind, tests)
        if not code:
            return False
        s, first, known, only = x.loop, x.first, True, True
        if not s:
            s, known = self.tree.around(x.first)[-1], x.found
            if s.kind != "if" or not s.head or s.head[1] != x.end:
                return False
            if t.text(first - 1) == "!" and first > s.head[0]:
                first, known = first - 1, not known
            # `A && new` and `A || known` ask only where the value would be appended.
            only = first == s.head[0]
            level = {t.text(k) for k in t._level(s.head[0], first) if self.toks[k].kind == "op"} & {"&&", "||", "?", ":", "=", "->", "=>"}
            if not only and (t.text(first - 1) not in ("&&", "||") or level != {"||" if known else "&&"}):
                return False
        branch = s.body[1:2] if known else s.body[:1]
        if known and not branch:
            up = s.up
            if not (up.kind == "block" or up.kind == "fn" and up.braces) or not only and not self.leaves(s.body[0]):
                return False
            at = up.body.index(s) + 1
            branch = up.body[at:at + 1]
        while branch and branch[0].kind == "block":
            branch = branch[0].body[:1]
        if not branch or branch[0].kind != "simple" or branch[0].first != y.first or branch[0].end - (t.text(branch[0].end - 1) == ";") != y.end:
            return False
        code = "!" * known + code
        if x.loop:
            self.answer(w, x, code)
        else:
            w.put(self.toks[first].start, self.toks[x.end - 1].end, code)
        return True

    def leaves(self, s):
        """Whether the statement ends with a jump."""
        while s.kind == "block" and s.body:
            s = s.body[-1]
        return s.kind == "simple" and self.t.text(s.first) in self.d.jumps

    # -- where something can be made once
    def outermost(self, i, fits):
        """The outermost loop around token `i`, or statement with a callback around it, that a statement can stand
        before and that `fits`: what the statement needs is there, and stays the same while the loop runs."""
        around = self.tree.around(i)
        for r, s in enumerate(around):
            below = around[r:]
            if not (s.kind == "loop" and (not s.head or not s.head[0] <= i < s.head[1] or self.each_time(s, i)) or
                    s.kind != "fn" and below[1:2] and below[1].kind == "fn"):
                continue
            if any(x.kind in ("class", "macro") for x in below) or not all(self.synchronous(x) for x in below if x.kind == "fn"):
                continue
            at = r              # outwards from an `else if`
            while at and not self.holds(around[at]):
                at -= 1
            if around[at].kind != "fn" and self.holds(around[at]) and fits(around[at]):
                return around[at]
        return None

    def each_time(self, s, i):
        """Whether the head of the loop `s` evaluates token `i` for every pass."""
        t = self.t
        if s.word in ("while", "until", "do"):
            return True
        semi = [k for k in range(*s.head) if t.text(k) == ";" and t.up[k] == t.up[s.head[0]]]
        return bool(semi) and i > semi[0]

    def holds(self, s):
        """Whether a statement can be put before `s`."""
        up = s.up
        if up is None or s.kind == "block" and up.kind != "block" and not (up.kind == "fn" and up.braces):
            return False
        if up.kind == "block" or up.kind == "fn" and up.braces:
            return True
        return up.kind == "fn" and self.t.lang in ("javascript", "typescript") or up.kind in ("if", "with") and s in up.body and \
            self.t.lang not in ("ruby", "rust", "go")

    # -- fixed-list
    def fixed(self):
        d, t, out = self.d, self.t, []
        if not hasattr(d, "fixed"):
            return out
        groups = {}
        grown = {t.text(n) for s in self.simple() for n, _ in d.creations(s)}
        for i in range(self.root.first, self.root.end):
            if not t.is_word(i) or t.is_member(i) or t.text(i) in grown or d.key(i):
                continue
            x = d.test(i)
            if not x:
                continue
            try:
                n, sure, type_ = d.fixed(i, self.tree.around(i))
                s = self.outermost(i, lambda s: self.unchanged(s, n, t.text(i)))
            except No:
                continue
            if s:
                groups.setdefault((t.text(i), s.first, x.equal), (s, sure, type_, []))[3].append(x)
        names = set()
        for (name, _, equal), (s, sure, type_, tests) in groups.items():
            try:
                w = Writer(d)
                set_ = self.fresh(d.names(name, "set"), names)
                w.before(s, d.fixed_index(set_, name, type_, equal, sure))
                for x in tests:
                    has = d.has(set_, name, d.code(*x.value), x.found, x)
                    if not sure:
                        has = f"({set_} ? {has} : {d.code(x.first, x.end)})"
                    self.answer(w, x, has)
                lines = sorted({self.toks[x.first].line for x in tests})
                out.append(Found("fixed-list", f"a set of {name}, made once, answers the search{'es' if len(tests) > 1 else ''} in line "
                                 + ", ".join(map(str, lines)), w))
            except No:
                pass
        return out

    def unchanged(self, s, n, name):
        """Whether the list `name`, declared at token `n`, is known before the statement `s` and stays the same in it."""
        d, t = self.d, self.t
        if not n < s.first or s.first <= n < s.end:
            return False
        holder = next((x for x in reversed(self.tree.around(n)) if x.kind in ("fn", "block")), self.root)
        if n >= self.root.first and holder not in self.tree.around(s.first):
            return False            # not in scope
        here = [i for i in self.mentions(name) if s.first <= i < s.end]
        if any(not d.test(i) and not d.reads(i) for i in here):
            return False
        return d.quiet(s.first, s.end, name) or self.hidden(n, s, name)

    def hidden(self, n, s, name):
        """Whether nothing but this function knows the list, and it only grows before `s`."""
        d, t = self.d, self.t
        decl = next((x for x in reversed(self.tree.around(n)) if x.kind == "simple"), None) if n >= self.root.first else None
        if decl is None or t.text(decl.first) not in ("const", "let", "var"):
            return False
        e = self.tree.find(n, decl.end, "=")
        if not d.array(e + 1, decl.end - (t.text(decl.end - 1) == ";")):
            return False
        return all(d.test(i) or d.reads(i) or d.append(i) and i < s.first for i in self.mentions(name) if i != n and i < s.end) and \
            all(self.synchronous(x) for i in self.mentions(name) if n < i < s.end for x in self.tree.around(i) if x.kind == "fn" and x.first > n)

    # -- constant-object
    def constants(self):
        d, t, out = self.d, self.t, []
        same = {}
        for i in range(self.root.first, self.root.end):
            c = d.constant(i)
            if not c:
                continue
            end, base = c
            s = self.tree.around(i)[-1]
            named = self.named(s, i, end)
            if not named and t.text(end) not in (".", "?."):
                continue
            place = self.outermost(i, lambda s: True)
            if place:
                same.setdefault((d.code(i, end), place.first, bool(named)), (place, base, []))[2].append((i, end, s, named))
        names = set()
        for (code, _, _), (place, base, uses) in same.items():
            try:
                w = Writer(d)
                if uses[0][3]:      # `const f = new X();` in the loop: the statement moves
                    if len(uses) > 1:
                        continue
                    i, end, s, named = uses[0]
                    if not self.toks[s.first].nl or s.end < len(self.toks) and not self.toks[s.end].nl or s is place:
                        continue
                    w.before(place, re.sub(rf"\n{re.escape(w.indent(s.first))}", "\n", d.code(s.first, s.end)))
                    line = w.src.rfind("\n", 0, self.toks[s.first].start) + 1
                    w.put(line, re.compile(r"[^\n]*\n?").match(w.src, self.toks[s.end - 1].end).end(), "")
                else:
                    name = self.fresh(d.names(base, ""), names)
                    w.before(place, f"{d.constant_word + ' ' if d.constant_word else ''}{name} {'=' if d.constant_word else ':='} {code}{d.semi if t.lang != 'go' else ''}")
                    for i, end, _, _ in uses:
                        w.put(self.toks[i].start, self.toks[end - 1].end, name)
                line = self.toks[uses[0][0]].line
                out.append(Found("constant-object", f"what line {line} makes from constants every time is made once", w))
            except No:
                pass
        return out

    def fresh(self, name, names):
        """`name`, or with another number at its end if it is one of `names`; adds it to them."""
        while name in names:
            name = re.sub(r"\d*$", "", name) + str(int(re.search(r"\d*$", name)[0] or 1) + 1)
        names.add(name)
        return name

    def named(self, s, i, end):
        """The name in `const name = <the object at [i, end)>;` if it is only used through its methods, else None."""
        t = self.t
        stop = s.end - (t.text(s.end - 1) == ";")
        if s.kind != "simple" or end != stop or t.text(i - 1) not in ("=", ":=") or i - 2 - s.first > 2:
            return None
        n = i - 2
        name = t.text(n)
        uses = [k for k in self.mentions(name) if k != n]
        if not all(t.text(k + 1) in (".", "?.") for k in uses) or not uses:
            return None
        return name

    def pure(self, value):
        return self.t.lang == "rust" and re.fullmatch(r"\*?\w+(?:\.\w+)*\.(?:clone|to_string|to_owned)\(\)|String::from\(\w+\)", self.d.code(*value))

    def shared(self, tests, appends):
        """The statement of a block that holds the only search and the only append of one variable, which it does not
        set to anything, or None."""
        if len(tests) != 1 or len(appends) != 1 or tests[0].loop:
            return None
        (a, b), (p, q) = tests[0].value, appends[0].value
        if b != a + 1 or q != p + 1 or self.t.text(a) != self.t.text(p) or not self.t.is_word(a):
            return None
        around = self.tree.around(appends[0].first)
        s = next((x for x in reversed(self.tree.around(a)) if x in around and x.up and (x.up.kind == "block" or x.up.kind == "fn" and x.up.braces)), None)
        if s is None or any(x.kind in ("fn", "loop") for x in self.path(a, s) + self.path(p, s)) or s.kind == "loop":
            return None
        return s if all(k in (a, p) for k in range(s.first, s.end) if self.t.text(k) == self.t.text(a) and self.assigned(k)) else None

    def assigned(self, k):
        """Whether the variable at `k` may get another value here."""
        t = self.t
        return t.text(k + 1) in ("=", "++", "--", "<<", "[", ",") or t.text(k + 1).endswith("=") and t.text(k + 1) not in ("==", "===", "!=", "!==", "<=", ">=") \
            or t.text(k - 1) in ("&", "++", "--", "as", "=>", ",", "|")

    def returns(self, i):
        """`return list;` or `return list.length;` of the function itself."""
        around = self.tree.around(i)
        s = around[-1]
        if [x for x in around if x.kind == "fn"] != [self.root] or self.t.text(s.first) != "return" or i != s.first + 1:
            return False
        return i + 1 >= s.end or self.t.text(i + 1) == ";" or self.d.reads(i)

    def answer(self, w, x, has):
        """Put the set's answer in the place of a search."""
        toks, t = self.toks, self.t
        around = self.tree.around(x.first)[-1]
        alone = t.text(x.first - 1) == "(" and t.mate[x.first - 1] == x.end or around.head == (x.first, x.end) and t.lang == "ruby"
        if (x.loop or alone) and has.startswith("(") and self.closes(has):
            has = has[1:-1]
        if not x.loop:
            w.put(toks[x.first].start, toks[x.end - 1].end, has)
            return
        s, action = x.loop, x.action
        drop = action[-1] if x.stops else None
        keep = action[:-1] if x.stops else action
        if not keep:
            raise No("the search does nothing")
        # `found = false; for (...) if (...) { found = true; break; }` -> `found = <has>`
        up = s.up.body if s.up.kind == "block" or s.up.kind == "fn" and s.up.braces else []
        k = up.index(s) if s in up else 0
        if k and len(keep) == 1 and self.constant(keep[0]) and self.flag(up[k - 1], t.text(keep[0].first)) is not None and \
                t.text(keep[0].first + 2).lower() == "true":
            v = self.flag(up[k - 1], t.text(keep[0].first))
            w.put(toks[v].start, toks[v].end, has)
            if t.lang == "rust" and t.text(up[k - 1].first + 1) == "mut" and \
                    len([i for i in self.mentions(t.text(keep[0].first)) if t.text(i + 1) in ("=", "|=", "&=", "^=")]) == 2:
                m = up[k - 1].first + 1
                w.put(toks[m].start, toks[m + 1].start, "")
            line = w.src.rfind("\n", 0, toks[s.first].start) + 1
            end = re.compile(r"[ \t]*\r?\n?").match(w.src, toks[s.end - 1].end)
            if toks[s.first].nl and end[0].endswith("\n"):
                w.put(line, end.end(), "")
            else:
                w.put(toks[s.first].start, toks[s.end - 1].end, "")
            return
        body = x.body
        a, b = toks[body.first].start, toks[body.end - 1].end
        ind, inner = w.indent(s.first), w.indent(body.up.first)
        word = "if (" if t.lang not in ("go", "rust") else "if "
        close = ")" if word == "if (" else ""
        level = getattr(x, "level", False)
        if level:           # PHP: `continue 2` leaves one loop less
            n = action[-1].first + 1
            less = int(t.text(n)) - 1
            w.put(toks[n - 1].end, toks[n].end, f" {less}" if less > 1 else "")
        if drop:
            line = w.src.rfind("\n", 0, toks[drop.first].start) + 1
            end = re.compile(r"[ \t]*\r?\n").match(w.src, toks[drop.end - 1].end)
            if toks[drop.first].nl and end:
                w.put(line, end.end(), "")
            else:
                w.put(re.compile(r"[ \t]*$").search(w.src, 0, toks[drop.first].start).start(), toks[drop.end - 1].end, "")

        def write(sub):
            text = sub(a, b)
            if inner != ind and inner.startswith(ind):
                text = re.sub(rf"(?m)^{re.escape(inner)}", ind, text)
            return f"{word}{has}{close} {text}"
        w.put(toks[s.first].start, toks[s.end - 1].end, write)

    @staticmethod
    def closes(code):
        """Whether the bracket that begins `code` is closed by the one that ends it."""
        depth = 0
        for k, c in enumerate(code):
            depth += (c == "(") - (c == ")")
            if not depth:
                return k == len(code) - 1
        return False

    def flag(self, s, name):
        """The token `false` of the statement `let name = false;`, or None."""
        t = self.t
        end = s.end - (t.text(s.end - 1) == ";")
        if s.kind == "simple" and end - s.first <= 5 and t.text(end - 1).lower() == "false" and t.text(end - 2) in ("=", ":=") and \
                t.text(end - 3) == name and all(t.text(k) in ("let", "var", "mut", "bool", "boolean") for k in range(s.first, end - 3)):
            return end - 1
        return None

    def mirror(self, w, x, set_, name, kind, tests):
        """Put a value into the set before it is appended to the list."""
        d, t, toks = self.d, self.t, self.toks
        s = self.tree.around(x.first)[-1]
        a, b = d.unmoved(x.value) if hasattr(d, "unmoved") else x.value
        value = d.code(a, b)
        whole = s.kind == "simple" and s.first == x.first and s.end - (t.text(s.end - 1) == ";") == x.end
        name_it = None
        if not d.plain(a, b) and not self.pure(x.value):
            if not whole or t.lang == "cpp":
                raise No("the appended value is computed")
            name_it = d.temporary()
            if t.lang == "rust":
                value, code = name_it, d.named(name_it, value) + "\n" + d.add(set_, name, name_it + ".clone()", kind, tests)
            else:
                value, code = name_it, d.named(name_it, value) + "\n" + d.add(set_, name, name_it, kind, tests)
            w.before(s, code)
            w.put(toks[x.value[0]].start, toks[x.value[1] - 1].end, name_it)
            return
        code = d.add(set_, name, value, kind, tests)
        if whole and not (t.lang in ("javascript", "typescript") and s.up.kind == "fn" and not s.up.braces):
            if t.lang in ("javascript", "typescript") and t.text(s.end - 1) != ";":
                code = code.rstrip(";")
            w.before(s, code)
        elif t.lang in ("javascript", "typescript"):
            m = re.fullmatch(r"if \((.*)\) (\S+);", code)
            code = f"{m[1]} && {m[2]}" if m else code.rstrip(";")
            w.put(toks[x.first].start, toks[x.first].start, f"({code}, ")
            w.put(toks[x.end - 1].end, toks[x.end - 1].end, ")")
        else:
            raise No("the append is part of an expression")


def find(t, f):
    """What can be done in the function `f` of the text `t`."""
    if t.lang not in DIALECTS:
        return []
    try:
        w = Work(t, f)
        found = w.growing() + w.fixed() + w.constants()
    except (No, Unreadable):
        return []
    return [x for x in found if ok(t, f, [x])]


def ok(t, f, founds):
    """Whether the edits give a file that differs in this function only."""
    try:
        new = apply(t, founds)
        d = bfa_text.diff(t.src, new, t.lang)
    except (No, Unreadable):
        return False
    return d["changed"] == [(f.qual, f.nth)] and not d["added"] and not d["removed"] and not d["module_changed"]


def apply(t, founds):
    """The file with all of these edits made."""
    w = Writer(founds[0].edits.d)
    seen = set()
    for x in founds:
        for start, end, new in x.edits.edits:
            if not callable(new) and (start, end, new) in seen and start < end:
                continue
            seen.add((start, end, new) if not callable(new) else None)
            w.edits.append((start, end, new))
    src = w.rendered(0, len(t.src))
    d = founds[0].edits.d
    if hasattr(d, "whole"):
        src = d.whole(src)
    if t.lang == "go" and re.search(r"\bslices\b", t.src) and not re.search(r"\bslices\s*\.", re.sub(r"//[^\n]*", "", src)):
        src = re.sub(r'(?m)^import[ \t]+"slices"[ \t]*\n\n?|^[ \t]*"slices"[ \t]*\n', "", src, count=1)
    return src


__all__ = ["find", "apply", "Found", "Stmt"]
