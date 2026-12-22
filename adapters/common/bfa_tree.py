"""The statements of a function as a tree, for edits that must know where a
statement begins, what repeats it, and what surrounds it.

    tree = Tree(text, fn)       text: bfa_text.Text, fn: one of its functions
    tree.root                   a Stmt of kind "fn"
    tree.around(i)              the statements around token `i`, outermost first

Expressions stay runs of tokens; only the functions written inside of them
(callbacks) and, in Rust and Ruby, the statements in them are found. Languages:
all that bfa_text reads, but Lua and R.
"""

from bfa_text import Unreadable

HEADS = {"if", "elseif", "while", "for", "foreach", "switch", "with", "using", "lock", "fixed", "synchronized"}
LOOPS = {"while", "for", "foreach", "until", "loop"}


class Stmt:
    """Tokens [first, end). `kind`:

    simple   an expression, a declaration, a jump
    block    { ... }
    with     a block with a keyword in front: `lock (x) { ... }`, `unsafe { ... }`
    if       head: the condition; body: what runs if it holds, then what runs if not
    loop     head: what stands between the keyword and the body
    switch, case, try, catch, label
    class    { ... } of a class: its functions
    macro    Rust: arguments of a macro that are no Rust themselves
    fn       a function; params: the tokens [a, b) of its parameters

    `heads`: the functions written inside of `head`. Those inside of a simple statement are its `body`.
    """
    __slots__ = ("kind", "first", "end", "head", "heads", "body", "up", "word", "params", "modifier", "braces")

    def __init__(self, kind, first, up, word=""):
        self.kind, self.first, self.end, self.up, self.word = kind, first, first, up, word
        self.head, self.heads, self.body, self.params, self.modifier = None, [], [], None, None
        self.braces = False     # fn: whether its body is a block (and not one expression)

    def __repr__(self):
        return f"{self.kind}[{self.first}:{self.end}]"

    @property
    def parts(self):
        return self.heads + self.body

    def walk(self):
        yield self
        for s in self.parts:
            yield from s.walk()


class Tree:
    def __init__(self, text, fn):
        self.t, self.toks, self.mate, self.lang = text, text.toks, text.mate, text.lang
        family = {"go": "go", "rust": "rust", "ruby": "ruby", "lua": None, "r": None}.get(self.lang, "c")
        if family is None:
            raise Unreadable(f"the statements of {self.lang} are not read")
        self.statement = getattr(self, f"_{family}_statement")
        self.nested = getattr(self, "_nested_" + {"typescript": "javascript", "csharp": "java", "c": "cpp"}.get(self.lang, self.lang))
        self.named = {f.first: f for f in text.functions if f is not fn}
        self.root = self.function(fn, None)

    # -- questions
    def around(self, i):
        out, s = [], self.root
        while s:
            out.append(s)
            s = next((x for x in s.parts if x.first <= i < x.end), None)
        return out

    def skip(self, k):
        """The index after token `k`, or after the brackets it opens."""
        return self.mate[k] + 1 if self.mate.get(k, -1) > k else k + 1

    def find(self, k, hi, *texts):
        """The first of `texts` from `k` on that is in no brackets, or `hi`."""
        while k < hi and not (self.t.text(k) in texts and self.toks[k].kind != "str"):
            k = self.skip(k)
        return min(k, hi)

    def header(self, s, a, b):
        """Set the tokens [a, b) as the head of `s`."""
        s.head = (a, b)
        x = Stmt("simple", a, s)
        self.scan(a, b, x)
        s.heads = x.body
        for f in s.heads:
            f.up = s

    # -- functions
    def function(self, f, up):
        t = self.t
        s = Stmt("fn", f.first, up, f.name)
        s.end = f.last + 1
        s.params = (f.params[0] + 1, f.params[1])
        lo, hi = f.body
        s.braces = t.text(lo) == "{" and self.mate.get(lo) == hi or self.lang == "ruby" and self.mate.get(hi, hi) < hi
        if self.lang == "ruby" and s.braces:
            s.body = self._ruby_body(self.mate[hi], lo + 1, hi, s)
        elif s.braces:
            s.body = self.block(lo + 1, hi, s)
        else:
            s.body = [self.simple(lo + 1, hi, s)]
        return s

    def body_at(self, first, params, k, hi, up, stops=(",", ";")):
        """A function without a name: its body is the block at `k`, or the expression that begins there."""
        s = Stmt("fn", first, up)
        s.params = params
        s.braces = self.t.text(k) == "{"
        if s.braces:
            s.body = self.block(k + 1, self.mate[k], s)
            s.end = self.mate[k] + 1
        else:
            s.body = [self.simple(k, hi, s, stops)]
            s.end = s.body[0].end
        up.body.append(s)
        return s.end

    def members(self, o, up):
        """The class body at `o`: a Stmt of kind "class" that holds the functions in it. Returns the index after it."""
        s = Stmt("class", o, up)
        s.end = self.mate[o] + 1
        if self.lang in ("javascript", "typescript"):
            self.scan(o + 1, self.mate[o], s)
        else:
            s.body = [self.function(f, s) for f in self.t.functions if self.t.up[f.name_at] == o]
        up.body.append(s)
        return s.end

    def scan(self, a, b, s):
        """Add the functions among the tokens [a, b) to `s`."""
        while a < b:
            a = self.nested(a, b, s) or self.contents(a, s)

    # -- statements
    def block(self, lo, hi, up):
        out = []
        while lo < hi:
            if self.t.text(lo) == ";" and self.toks[lo].kind == "op":
                lo += 1
                continue
            s = self.statement(lo, hi, up)
            if s.end <= lo:
                raise Unreadable(f"line {self.toks[lo].line}: no statement")
            out.append(s)
            lo = s.end
        return out

    def braces(self, i, up):
        s = Stmt("block", i, up)
        s.end = self.mate[i] + 1
        s.body = self.block(i + 1, self.mate[i], s)
        return s

    def simple(self, i, hi, up, stops=()):
        """An expression or declaration from `i` on; `stops`: what ends it besides the end of a statement."""
        t, toks = self.t, self.toks
        s = Stmt("simple", i, up)
        k = i
        while k < hi:
            tok = toks[k]
            if tok.kind == "op" and (tok.text == ";" or tok.text in stops):
                k += tok.text not in stops
                break
            if tok.kind in ("pp", "html"):
                if tok.kind == "pp" and k > i:
                    raise Unreadable(f"line {tok.line}: a preprocessor line in a statement")
                k += k == i
                break
            k = self.nested(k, hi, s) or self.contents(k, s)
            if k < hi and t.breaks(k):
                break
        s.end = min(k, hi)
        return s

    def contents(self, k, s):
        """The index after `k`, or after the brackets it opens, with the functions in them added to `s`."""
        end = self.skip(k)
        macro = self.lang == "rust" and end > k + 1 and self.t.text(k - 1) == "!"
        n = len(s.body)
        try:
            self.scan(k + 1, end - 1, s)
        except Unreadable:
            if not macro:
                raise
            x = Stmt("macro", k, s)
            x.end = end
            s.body[n:] = [x]
        return end

    # -- languages with parentheses around conditions
    def _c_statement(self, i, hi, up):
        t, w = self.t, ""
        text = t.text(i)
        if t.is_word(i):
            w = text.lower() if self.lang == "php" else text
        if text == "{" and self.toks[i].kind == "op":
            return self.braces(i, up)
        f = self.named.get(i)
        if f and self.declares(f):
            s = Stmt("simple", i, up)
            s.body = [self.function(f, s)]
            s.end = f.last + 1
            return s
        if w in ("class", "interface", "enum", "namespace", "abstract", "record", "export", "declare", "final", "static", "trait") \
                and self.lang not in ("c", "cpp"):
            k = i
            while t.is_word(k) and t.text(k) in ("abstract", "export", "default", "declare", "final", "static", "readonly", "const"):
                k += 1
            if t.text(k) in ("class", "interface", "enum", "namespace", "record", "trait") and t.is_word(k + 1):
                o = self.find(k, hi, "{", ";")
                if t.text(o) == "{":
                    s = Stmt("simple", i, up)
                    s.end = self.members(o, s)
                    return s
        if w and t.text(i + 1) == ":" and w not in ("case", "default"):
            s = Stmt("label", i, up, w)
            s.body = [self.statement(i + 2, hi, s)]
            s.end = s.body[0].end
            return s
        if w in ("case", "default") and (w == "case" or t.text(i + 1) in (":", "->")):
            s = Stmt("case", i, up, w)
            k, ternary = i + 1, 0
            while k < hi and not (t.text(k) in (":", "->") and not ternary):
                ternary += (t.text(k) == "?") - (t.text(k) == ":")
                k = self.skip(k)
            s.head = (i + 1, k)
            s.end = k + 1
            if t.text(k) == "->":
                s.body = [self.statement(k + 1, hi, s)]
                s.end = s.body[0].end
            return s
        if w == "do":
            s = Stmt("loop", i, up, w)
            s.body = [self.statement(i + 1, hi, s)]
            k = s.body[0].end
            if t.text(k) != "while" or t.text(k + 1) != "(":
                raise Unreadable(f"line {self.toks[i].line}: do without while")
            self.header(s, k + 2, self.mate[k + 1])
            s.end = self.mate[k + 1] + 1
            s.end += t.text(s.end) == ";"
            return s
        if w == "try":
            return self._try(i, hi, up)
        if w in ("checked", "unchecked", "unsafe", "finally", "static") and t.text(i + 1) == "{":
            s = Stmt("with", i, up, w)
            s.body = [self.braces(i + 1, s)]
            s.end = s.body[0].end
            return s
        k = i + (w == "await" and t.text(i + 1) in ("foreach", "using"))
        w = t.text(k).lower() if self.lang == "php" and w else t.text(k) if w else ""
        if w in HEADS:
            j = k + 1
            while t.text(j) in ("await", "constexpr", "consteval", "!"):
                j += 1
            if t.text(j) == "(":
                return self._head(i, w, j, hi, up)
        if w == "else":
            raise Unreadable(f"line {self.toks[i].line}: else without if")
        return self.simple(i, hi, up)

    def _head(self, i, w, p, hi, up):
        t = self.t
        s = Stmt("if" if w in ("if", "elseif") else "loop" if w in LOOPS else "switch" if w == "switch" else "with", i, up, w)
        self.header(s, p + 1, self.mate[p])
        k = self.mate[p] + 1
        if self.lang == "php" and t.text(k) == ":":
            raise Unreadable(f"line {self.toks[i].line}: {w} (...): without braces")
        if k >= hi:
            raise Unreadable(f"line {self.toks[i].line}: {w} without a body")
        if t.text(k) == ";":
            b = Stmt("simple", k, s)
            b.end = k + 1
        else:
            b = self.statement(k, hi, s)
        s.body = [b]
        s.end = b.end
        if s.kind == "if" and s.end < hi and t.is_word(s.end):
            e = t.text(s.end).lower() if self.lang == "php" else t.text(s.end)
            if e == "else" or e == "elseif":
                b = self.statement(s.end + (e == "else"), hi, s)
                s.body.append(b)
                s.end = b.end
        return s

    def _try(self, i, hi, up):
        t = self.t
        s = Stmt("try", i, up)
        k = i + 1
        if t.text(k) == "(":
            k = self.mate[k] + 1
        b = self.statement(k, hi, s)
        s.body, k = [b], b.end
        while k < hi and t.is_word(k) and t.text(k).lower() in ("catch", "finally"):
            c = Stmt("catch", k, s, t.text(k).lower())
            j = k + 1
            if t.text(j) == "(":
                j = self.mate[j] + 1
            if t.text(j) == "when" and t.text(j + 1) == "(":
                j = self.mate[j + 1] + 1
            b = self.statement(j, hi, c)
            c.body, c.end = [b], b.end
            s.body.append(c)
            k = c.end
        s.end = k
        return s

    def declares(self, f):
        """Whether `f` is declared by a statement of its own (and not a value that is set to something)."""
        t = self.t
        if self.lang in ("javascript", "typescript", "php"):
            return any(t.text(k) == "function" for k in range(f.first, f.name_at)) and t.text(f.name_at - 1) != "=" and \
                t.text(f.name_at + 1) not in ("=", ":")
        return self.lang in ("java", "csharp")

    # -- functions inside of expressions
    def _arrow(self, k, hi, arrow, types=False):
        """(first token of the parameters, the one after them, the index of the arrow) of a function at `k`, or None."""
        t = self.t
        if t.text(k) == "<" and types:
            k = t.angles(k)
            if t.text(k) != "(":
                return None
        if t.is_word(k) and t.text(k + 1) == arrow and k + 1 < hi:
            return k, k + 1, k + 1
        if t.text(k) == "(" and self.toks[k].kind == "op":
            m = self.mate[k]
            if t.text(m + 1) == arrow and m + 1 < hi:
                return k + 1, m, m + 1
            if types and t.text(m + 1) == ":" and (self.toks[k - 1].kind == "op" and t.text(k - 1) not in (")", "]", "}")
                                                   or t.text(k - 1) in ("return", "async", "default", "case", "yield", "await")):
                e = t._type_end(m + 2, False)
                if t.text(e) == arrow and e < hi:
                    return k + 1, m, e
        return None

    def _nested_javascript(self, k, hi, s):
        t = self.t
        first = k
        f = self.named.get(k)
        if f and self.mate.get(t.up[k], 0) == hi and t.text(t.up[k]) == "{" and f.body[1] <= hi and t.text(f.name_at + 1) in ("(", "<") \
                and t.text(f.name_at - 1) != "function":
            s.body.append(self.function(f, s))      # a method
            return f.last + 1
        if t.is_member(k):
            return None
        if t.text(k) == "async" and self.toks[k].kind == "word" and not self.toks[k + 1].nl:
            k += 1
        if t.text(k) == "function" and self.toks[k].kind == "word":
            p = k + 1 + (t.text(k + 1) == "*")
            p = t.angles(p + t.is_word(p))
            if t.text(p) != "(":
                return None
            b = self.mate[p] + 1
            if t.text(b) == ":":
                b = t._type_end(b + 1)
            return self.body_at(first, (p + 1, self.mate[p]), b, hi, s) if t.text(b) == "{" else None
        if t.text(k) == "class" and self.toks[k].kind == "word":
            o = self.find(k, hi, "{")
            if o < hi:
                return self.members(o, s)
        if t.text(k) == "{" and self.toks[k].kind == "op" and t.text(k - 1) == ")":     # [name]() { ... }
            return self.body_at(k, (self.mate[k - 1] + 1, k - 1), k, hi, s)
        a = self._arrow(k, hi, "=>", self.lang == "typescript")
        return self.body_at(first, a[:2], a[2] + 1, hi, s) if a else None

    def _nested_php(self, k, hi, s):
        t = self.t
        w = t.text(k).lower() if t.is_word(k) and not t.is_member(k) else ""
        if w in ("function", "fn"):
            p = k + 1 + (t.text(k + 1) == "&")
            if t.text(p) == "(":
                b = self.find(self.mate[p] + 1, hi, "{" if w == "function" else "=>")
                if b < hi:
                    return self.body_at(k, (p + 1, self.mate[p]), b + (w == "fn"), hi, s)
        if w == "class":
            o = self.find(k, hi, "{")
            if o < hi:
                return self.members(o, s)
        return None

    def _nested_go(self, k, hi, s):
        t = self.t
        if t.text(k) == "func" and self.toks[k].kind == "word" and t.text(k + 1) == "(" and t.text(k - 1) not in ("]", "*"):
            b = self.mate[k + 1] + 1
            while b < hi and not t.breaks(b) and (t.text(b) != "{" or t.text(b - 1) in ("interface", "struct")):
                if t.text(b) in (",", ";", "=", ":=", ")"):
                    return None     # a type
                b = self.skip(b)
            if b < hi and t.text(b) == "{" and not t.breaks(b):
                return self.body_at(k, (k + 2, self.mate[k + 1]), b, hi, s)
        return None

    def _nested_java(self, k, hi, s):
        """Java and C#."""
        t, cs = self.t, self.lang == "csharp"
        if t.text(k) == "{" and self.toks[k].kind == "op" and t.text(k - 1) == ")" and not cs and t.text(self.mate[k - 1] - 1) != "switch":
            return self.members(k, s)       # new X() { ... }
        if cs and t.text(k) == "delegate" and t.text(k + 1) in ("(", "{"):
            b = self.mate[k + 1] + 1 if t.text(k + 1) == "(" else k + 1
            return self.body_at(k, (k + 2, b - 1) if b > k + 1 else (k, k), b, hi, s) if t.text(b) == "{" else None
        if t.text(k) == "switch" and not cs and t.text(k + 1) == "(" and t.text(self.mate[k + 1] + 1) == "{" and not t.is_member(k):
            x = self._head(k, "switch", k + 1, hi, s)       # a switch with a value
            s.body.append(x)
            return x.end
        o = t.up[k]
        if o > 0 and (t.text(o - 1) == "switch" or t.text(o - 1) == ")" and t.text(self.mate[o - 1] - 1) == "switch"):
            return None             # a pattern
        a = self._arrow(k, hi, "=>" if cs else "->")
        return self.body_at(k, a[:2], a[2] + 1, hi, s) if a else None

    def _nested_cpp(self, k, hi, s):
        t = self.t
        if t.text(k) != "[" or self.toks[k].kind != "op" or \
                k and (self.toks[k - 1].kind != "op" and t.text(k - 1) not in ("return", "co_return") or t.text(k - 1) in (")", "]")):
            return None
        b = t.angles(self.mate[k] + 1)
        params = (b, b)
        if t.text(b) == "(":
            params, b = (b + 1, self.mate[b]), self.mate[b] + 1
        b = self.find(b, hi, "{", ",", ";", "=")
        return self.body_at(k, params, b, hi, s) if t.text(b) == "{" and b < hi else None

    def _nested_rust(self, k, hi, s):
        t = self.t
        text, word = t.text(k), self.toks[k].kind == "word"
        if word and text in ("if", "match", "loop", "while", "for", "unsafe") and not t.is_member(k) and \
                t.text(k + 1) != "<" and (text != "unsafe" or t.text(k + 1) == "{"):
            x = self._rust_statement(k, hi, s, True)
            s.body.append(x)
            return x.end
        before = t.text(k - 1)
        if text == "{" and self.toks[k].kind == "op" and (before in ("else", "async", "move", "return")
                                                         or self.toks[k - 1].kind == "op" and before not in (">", "]", ")", ">>", "!")):
            x = self.braces(k, s)
            s.body.append(x)
            return x.end
        first = k
        if word and text == "move":
            k += 1
            before, text = "move", t.text(k)
        if text in ("|", "||") and (k == s.first or before in ("(", ",", "=", "{", "=>", "return", ";", "move", "[", "&&", "+=", "else")):
            a = k
            if text == "|":
                a = k + 1
                while a < hi and t.text(a) != "|":
                    a = self.skip(a)
            if a < hi:
                b = a + 1
                if t.text(b) == "->":
                    b = self.find(b, hi, "{")
                return self.body_at(first, (k + 1, a), b, hi, s, (",", ";", "=>")) if b < hi else None
        return None

    # -- Go and Rust: conditions without parentheses
    def header_block(self, k, hi, s):
        """The `{` that ends the header which begins at `k`."""
        t, rust = self.t, self.lang == "rust"
        while k < hi:
            if rust and t.text(k) == "let":
                k = self.find(k, hi, "=")
            if t.text(k) == "{" and self.toks[k].kind == "op" and (rust or not self.go_literal(k)):
                return k
            k = (self.nested(k, hi, s) if not (rust and t.text(k) == "{") else None) or self.contents(k, s)
        raise Unreadable("a header without its block")

    def go_literal(self, o):
        """Whether the `{` at `o` in a header begins a literal or a type: `[]T{...}`, `map[K]V{...}`, `struct{...}`."""
        t, k = self.t, o - 1
        if t.text(k) in ("struct", "interface"):
            return True
        if t.text(k) == "}":
            return t.text(self.mate[k] - 1) in ("struct", "interface")
        if t.text(k) == ")" and t.text(self.mate[k] - 1) == "func":
            k = self.mate[k] - 1        # []func(){...}
        elif not t.is_word(k) or t.text(k) in ("for", "range", "switch", "select", "if"):
            return False
        while t.text(k - 1) == ".":
            k -= 2
        k -= 1
        if t.text(k) != "*":
            return t.text(k) == "]"
        while t.text(k) == "*":
            k -= 1
        if t.text(k) != "]":
            return False
        k = self.mate[k] - 1            # `a[i]*b` is a product, `[]*T` and `map[K]*T` are types
        return t.text(k) in ("map", "range", "]") or not t.is_word(k) and t.text(k) != ")"

    def _go_statement(self, i, hi, up):
        t = self.t
        w = t.text(i) if t.is_word(i) else ""
        if t.text(i) == "{":
            return self.braces(i, up)
        if w and t.text(i + 1) == ":" and w != "default":
            s = Stmt("label", i, up, w)
            s.end = i + 2
            if i + 2 < hi:
                s.body = [self.statement(i + 2, hi, s)]
                s.end = s.body[0].end
            return s
        if w in ("case", "default"):
            s = Stmt("case", i, up, w)
            s.head = (i + 1, self.find(i + 1, hi, ":"))
            s.end = s.head[1] + 1
            return s
        if w in ("if", "for", "switch", "select"):
            s = Stmt({"if": "if", "for": "loop"}.get(w, "switch"), i, up, w)
            o = self.header_block(i + 1, hi, s)
            s.head, s.heads, s.body = (i + 1, o), s.body, [self.braces(o, s)]
            s.end = s.body[0].end
            if w == "if" and s.end < hi and t.text(s.end) == "else":
                s.body.append(self.statement(s.end + 1, hi, s))
                s.end = s.body[-1].end
            return s
        return self.simple(i, hi, up)

    def _rust_statement(self, i, hi, up, value=False):
        t = self.t
        k = i
        while t.text(k) == "#" and t.text(k + 1 + (t.text(k + 1) == "!")) == "[":
            k = self.mate[k + 1 + (t.text(k + 1) == "!")] + 1
        first = k
        while t.is_word(k) and t.text(k) in ("pub", "async", "const", "unsafe", "extern", "default") and t.is_word(k + 1):
            k += 1
        w = t.text(k) if t.is_word(k) else ""
        f = self.named.get(i) or self.named.get(first)
        if w == "fn" and f:
            s = Stmt("simple", i, up)
            s.body = [self.function(f, s)]
            s.end = f.last + 1
            return s
        if w in ("struct", "enum", "impl", "trait", "mod", "union", "macro_rules") and t.text(k + 1) != "(":
            s = Stmt("simple", i, up)
            o = self.find(k, hi, "{", ";")
            s.end = self.members(o, s) if t.text(o) == "{" and w in ("impl", "trait", "mod") else self.skip(o)
            return s
        k = first
        label = ""
        if t.text(k).startswith("'") and t.text(k + 1) == ":":
            label, k = t.text(k), k + 2
        w = t.text(k) if t.is_word(k) else ""
        if t.text(k) == "{" or w == "unsafe" and t.text(k + 1) == "{":
            s = self.braces(k + (w == "unsafe"), up)
            s.first = i
        elif w in ("if", "while", "for", "loop", "match"):
            s = Stmt({"if": "if", "match": "switch"}.get(w, "loop"), i, up, w)
            o = self.header_block(self.find(k + 1, hi, "in") if w == "for" else k + 1, hi, s)
            s.head, s.heads = (k + 1, o), s.body
            s.body = [self.braces(o, s)] if w != "match" else self._arms(o, s)
            s.end = self.mate[o] + 1
            if w == "if" and s.end < hi and t.text(s.end) == "else":
                s.body.append(self._rust_statement(s.end + 1, hi, s, True))
                s.end = s.body[-1].end
        else:
            m = self.simple(i, hi, up)
            if t.is_word(first) and t.text(first + 1) == "!" and t.text(self.find(first + 2, hi, "{", "(", "[")) == "{":
                m.end = min(m.end, self.mate[self.find(first + 2, hi, "{")] + 1)
            return m
        if not value and s.end < hi and t.text(s.end) in (".", "?") and self.toks[s.end].kind == "op":
            x = self.simple(s.end, hi, up)      # `match x { ... }.method()`
            x.first, x.body = i, [s] + x.body
            s.up = x
            return x
        return s

    def _arms(self, o, up):
        out, k, hi = [], o + 1, self.mate[o]
        t = self.t
        while k < hi:
            if t.text(k) == ",":
                k += 1
                continue
            s = Stmt("case", k, up)
            a = self.find(k, hi, "=>")
            s.head = (k, a)
            if a >= hi:
                raise Unreadable(f"line {self.toks[k].line}: an arm without =>")
            b = self.braces(a + 1, s) if t.text(a + 1) == "{" else self.simple(a + 1, hi, s, (",",))
            s.body, s.end = [b], b.end
            out.append(s)
            k = b.end
        return out

    # -- Ruby
    def _nested_ruby(self, k, hi, s):
        t, m = self.t, self.mate.get(k, -1)
        if m < k:
            return None
        w = t.text(k)
        if self.toks[k].kind == "word" and w != "do":
            if k == s.first:
                return None
            x = self._ruby_statement(k, m + 1, s)
            s.body.append(x)
            return m + 1
        before = self.toks[k - 1] if k else None
        if w == "{" and (k == s.first or self.toks[k].nl or not (before.text in (")", "|", "->") or before.kind == "word" and
                                         before.text not in t.syntax.before_operand)):
            return None                     # a hash
        if w not in ("do", "{"):
            return None
        x = Stmt("fn", k, s)
        lo = k + 1
        x.params = (lo, lo)
        if t.text(lo) == "|":
            e = self.find(lo + 1, m, "|")
            x.params = (lo + 1, e)
            lo = e + 1
        elif t.text(lo) == "||":
            lo += 1
        x.body, x.braces = self._ruby_body(k, lo, m, x), True
        x.end = m + 1
        s.body.append(x)
        return x.end

    def _ruby_statement(self, i, hi, up):
        t = self.t
        w, m = (t.text(i) if t.is_word(i) else ""), self.mate.get(i, -1)
        if m <= i or w in ("", "do"):
            return self._modified(self.simple(i, hi, up, ()), i, hi, up)
        s = Stmt({"if": "if", "unless": "if", "case": "switch", "begin": "try"}.get(w, "loop" if w in LOOPS else "simple"), i, up, w)
        s.end = m + 1
        f = self.named.get(i)
        if w == "def" and f:
            s.body = [self.function(f, s)]
        elif w in ("class", "module"):
            self.members(i, s)
        elif w == "case":
            lo = min(self._ruby_clauses(i, i + 1, m, ("when", "in")) or [m])
            self.header(s, i + 1, lo)
            s.body = self._ruby_blocks(i, lo, m, ("when", "in", "else"), s)
        elif w == "begin":
            s.body = self._ruby_blocks(i, i + 1, m, ("rescue", "else", "ensure"), s)
        else:
            lo = self._ruby_header(i + 1, m)
            self.header(s, i + 1, lo - (t.text(lo - 1) in ("then", "do", ";")))
            s.body = self._ruby_blocks(i, lo, m, ("elsif", "else"), s)
        if s.end < hi and self.toks[s.end].text in (".", "&.", "[") and not t.breaks(s.end):
            x = self.simple(s.end, hi, up)          # `if ... end.method`
            x.first, x.body, s.up = i, [s] + x.body, x
            s = x
        return self._modified(s, i, hi, up)

    def _ruby_clauses(self, o, lo, hi, words):
        """Where the clauses of the `begin`, `if` ... at `o` begin that `words` name."""
        t = self.t
        return [k for k in range(lo, hi) if t.up[k] == o and t.is_word(k) and t.text(k) in words and not t.is_member(k)
                and (self.toks[k].nl or t.text(k - 1) in (";", "case") or t.text(k) not in ("rescue", "in"))]

    def _ruby_blocks(self, o, lo, hi, words, up):
        """The parts between these clauses, each a block with the clause's word and condition."""
        out, cuts = [], self._ruby_clauses(o, lo, hi, words)
        for a, b in zip([lo] + cuts, cuts + [hi]):
            x = Stmt("block", a, up)
            x.end = b
            if a in cuts:
                x.word = self.t.text(a)
                a += 1
                if x.word not in ("else", "ensure"):
                    e = self._ruby_header(a, b)
                    self.header(x, a, e - (self.t.text(e - 1) in ("then", "do", ";")))
                    a = e
            elif cuts and a == cuts[0]:
                continue
            x.body = self.block(a, b, x)
            out.append(x)
        return out

    def _ruby_body(self, o, lo, hi, up):
        """The body of a method or a `do` block, which can have `rescue` clauses of its own."""
        if not self._ruby_clauses(o, lo, hi, ("rescue", "ensure")):
            return self.block(lo, hi, up)
        s = Stmt("try", lo, up)
        s.end = hi
        s.body = self._ruby_blocks(o, lo, hi, ("rescue", "else", "ensure"), s)
        return [s]

    def _ruby_header(self, k, hi):
        """The index after the header that begins at `k` (after its `then`, `do` or `;`)."""
        t = self.t
        if k < hi and self.toks[k].nl:
            return k
        while k < hi:
            if t.is_word(k) and t.text(k) in ("then", "do") and self.mate.get(k, -1) < k and not t.is_member(k):
                return k + 1
            if t.text(k) == ";" and self.toks[k].kind == "op":
                return k + 1
            k = self.skip(k)
            if k < hi and t.breaks(k):
                return k
        return hi

    def _modified(self, s, i, hi, up):
        """`statement if condition`: `simple` stops for none of these words, so cut it at the first."""
        t = self.t
        k = s.end if s.kind != "simple" else i
        end = s.end
        if s.kind != "simple":
            if k < hi and not t.breaks(k) and t.text(k) != ";":
                end = self.simple(k, hi, up).end
            else:
                return s
        while k < end:
            if t.is_word(k) and t.text(k) in ("if", "unless", "while", "until", "rescue") and k > i and self.mate.get(k, -1) < k \
                    and not t.is_member(k):
                x = Stmt("if" if t.text(k) in ("if", "unless") else "try" if t.text(k) == "rescue" else "loop", i, up, t.text(k))
                x.modifier = k
                e = self.find(k + 1, end, "if", "unless", "while", "until", "rescue")
                self.header(x, k + 1, e - (t.text(e - 1) == ";"))
                x.end = e
                if s.kind == "simple" and s.end > k:
                    s.end = k
                s.up = x
                x.body = [s]
                s, k = x, e
                continue
            k = self.skip(k)
        if s.end < end and s.kind != "simple":
            s.end = end
        return s
