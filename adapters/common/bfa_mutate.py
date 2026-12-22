"""Planted bugs for any language, by editing tokens of the function's source.

The Python adapter mutates Python ASTs; other adapters use this: a small
tokenizer that knows a language's comments, strings and operators, and the
same catalogue of mutations, chosen the same way (round-robin over kinds,
spread across the function's lines, seeded):

    boundary    <  <= > >= == != flipped (< to <=, == to !=, ...)
    constant    an integer literal n becomes n + 1
    off_by_one  the operand after a range or `<`/`<=` becomes (x - 1)
    arith       + - * swapped (+ to -, - to +, * to +), also in += -= *=
    logic       && || and or swapped; a `!`/`not` dropped
    drop        an assignment statement on its own line removed

A mutant that equals the original is skipped. Mutants that do not parse are
not filtered here: the runner reports them as errors, which replay counts as
caught, so languages should only enable kinds whose edits stay well-formed
(the defaults do for the languages BFA ships).
"""

import random
import re

KINDS = ("boundary", "constant", "off_by_one", "arith", "logic", "drop")


class Lang:
    def __init__(self, line_comments=("#",), block_comments=(), strings=('"', "'"), words_logic=(),
                 not_ops=("!",), extra_ops=(), range_ops=(), assign_re=None, drop_with=""):
        self.line_comments = line_comments
        self.block_comments = block_comments
        self.strings = strings
        self.words_logic = words_logic      # e.g. ("and", "or")
        self.not_ops = not_ops              # e.g. ("!", "not")
        self.range_ops = range_ops          # e.g. ("..", "...")
        ops = ["<<=", ">>=", "**=", "...", "&&", "||", "<=", ">=", "==", "!=", "~=", "+=", "-=", "*=", "/=",
               "%=", "<<", ">>", "**", "..", "::", "->", "=>"] + list(extra_ops)
        self.ops = sorted(set(ops), key=len, reverse=True)
        # a line that is one assignment statement: `name = ...`, `name += ...`, `name[i] = ...`
        self.assign_re = assign_re or re.compile(
            r"^\s*[A-Za-z_$@][\w$@]*(\s*\[[^\]]*\])?\s*(=|\+=|-=|\*=|/=|%=|<<=|>>=|\|=|&=|\^=)(?!=)\s*\S")
        self.drop_with = drop_with          # what replaces a dropped line ("" leaves it blank)


RUBY = Lang(line_comments=("#",), words_logic=("and", "or"), not_ops=("!", "not"), range_ops=("..", "..."))
LUA = Lang(line_comments=("--",), block_comments=(("--[[", "]]"),), words_logic=("and", "or"), not_ops=("not",),
           extra_ops=("//",))
C_LIKE = Lang(line_comments=("//",), block_comments=(("/*", "*/"),), strings=('"', "'", "`"), not_ops=("!",),
              range_ops=("..", "..="), extra_ops=("===", "!==", "&^", ":=", "?.", "??"))
R = Lang(line_comments=("#",), not_ops=("!",), extra_ops=("<-", "%%", "%/%", "&&", "||"),
         assign_re=re.compile(r"^\s*[A-Za-z_.][\w.]*(\s*\[[^\]]*\])?\s*(<-|=)(?!=)\s*\S"))
PHP = Lang(line_comments=("//", "#"), block_comments=(("/*", "*/"),), words_logic=("and", "or"),
           not_ops=("!",), extra_ops=("===", "!==", "<=>", "??", "?->"))
JS = Lang(line_comments=("//",), block_comments=(("/*", "*/"),), strings=('"', "'", "`"), not_ops=("!",),
          extra_ops=("===", "!==", ">>>", ">>>=", "++", "--", "&&=", "||=", "??=", "??", "?.", "**="))
JAVA = Lang(line_comments=("//",), block_comments=(("/*", "*/"),), strings=('"', "'"), not_ops=("!",),
            extra_ops=(">>>=", ">>>", "++", "--", "->", "::", "&=", "|=", "^="))
RUST = Lang(line_comments=("//",), block_comments=(("/*", "*/"),), strings=('"',), not_ops=("!",),
            range_ops=("..", "..="))


def tokenize(src, lang):
    """[(kind, text, start, line)]: kind is word, num, op, str, comment, ws."""
    toks = []
    i, n, line = 0, len(src), 1
    while i < n:
        c = src[i]
        start = i
        if c == "\n" or c.isspace():
            j = i
            while j < n and src[j].isspace():
                j += 1
            kind = "ws"
        elif any(src.startswith(b, i) for b, _ in lang.block_comments):
            b, e = next((b, e) for b, e in lang.block_comments if src.startswith(b, i))
            j = src.find(e, i + len(b))
            j = n if j < 0 else j + len(e)
            kind = "comment"
        elif any(src.startswith(p, i) for p in lang.line_comments):
            j = src.find("\n", i)
            j = n if j < 0 else j
            kind = "comment"
        elif c in lang.strings:
            j = i + 1
            while j < n and src[j] != c:
                j += 2 if src[j] == "\\" else 1
            j = min(n, j + 1)
            kind = "str"
        elif c.isdigit():
            m = re.match(r"0[xX][0-9a-fA-F_]+|0[bB][01_]+|\d[\d_]*(\.\d[\d_]*)?([eE][+-]?\d+)?[a-zA-Z]*", src[i:])
            j = i + len(m.group(0))
            kind = "num"
        elif c.isalpha() or c in "_$@":
            j = i + 1
            while j < n and (src[j].isalnum() or src[j] in "_$@?!"):
                j += 1
            # `?`/`!` end a Ruby method name, not a variable followed by `!=`
            while j > i + 1 and src[j - 1] in "?!" and j < n and src[j] == "=":
                j -= 1
            kind = "word"
        else:
            op = next((o for o in lang.ops if src.startswith(o, i)), c)
            j = i + len(op)
            kind = "op"
        text = src[start:j]
        toks.append((kind, text, start, line))
        line += text.count("\n")
        i = j
    return toks


def _int_literal(text):
    t = text.replace("_", "")
    if re.fullmatch(r"\d+", t):
        return int(t)
    return None


def _significant(toks, k, step):
    k += step
    while 0 <= k < len(toks) and toks[k][0] in ("ws", "comment"):
        k += step
    return toks[k] if 0 <= k < len(toks) else None


# Calls that say yes or no.
ASKS = {"includes", "contains", "Contains", "include?", "in_array", "has", "some", "every", "any", "any?", "all?", "none?", "key?",
        "member?", "containsKey", "ContainsKey", "contains_key", "array_key_exists", "is_empty", "isEmpty", "empty?", "anyMatch",
        "allMatch", "noneMatch", "Any", "All", "test", "matches", "match?", "preg_match", "equals", "Equals", "startsWith", "endsWith",
        "StartsWith", "EndsWith", "starts_with", "ends_with", "start_with?", "end_with?", "str_contains", "is_some", "is_none"}
# A line that is one call and nothing else: `x.add(y);`, `x << y`.
CALL = re.compile(r"^\s*(?!(?:return|throw|raise|new|await|yield|super|this|if|while|for|switch|else)\b)[\w$@][\w$@.:?>-]*(?:\(.*\)|\s*<<\s*[\w$@.]+)\s*;?\s*$")


def _receiver(toks, k):
    """The token that `a.b(c).name` begins with, for the one of `name`."""
    while k > 1 and toks[k - 1][1] in (".", "?.", "->", "?->", "::"):
        k -= 2
        while toks[k][1] in (")", "]"):
            depth = 0
            while k > 0:
                depth += (toks[k][1] in (")", "]")) - (toks[k][1] in ("(", "["))
                if not depth:
                    break
                k -= 1
            k -= 1 if k and toks[k - 1][0] == "word" or k and toks[k - 1][1] in (")", "]") else 0
    return k - 2 if k > 1 and toks[k - 1][0] == "ws" and toks[k - 2][1] == "new" else k


def sites(src, lang, within=None, skip=()):
    """(kind, start, end, replacement, line, description) for every edit; the
    function's first line (its signature) and last line are never edited.

    For checks that run the whole program: nothing outside of the part
    `within`: (start, end), nor at the offsets `skip`, but calls are dropped
    too, those that say yes or no are negated, and `unless` becomes `if`."""
    toks = tokenize(src, lang)
    last_line = src.rstrip().count("\n") + 1

    def outside(line, start):
        return not within[0] <= start < within[1] if within else line in (1, last_line)
    out = []
    flip = {"<": "<=", "<=": "<", ">": ">=", ">=": ">", "==": "!=", "!=": "==", "~=": "==", "===": "!==",
            "!==": "==="}
    arith = {"+": "-", "-": "+", "*": "+", "+=": "-=", "-=": "+=", "*=": "+="}
    for k, (kind, text, start, line) in enumerate(toks):
        if outside(line, start) or kind in ("ws", "comment", "str") or start in skip:
            continue
        end = start + len(text)
        prev = _significant(toks, k, -1)
        nxt = _significant(toks, k, 1)
        if kind == "op" and text in flip:
            out.append(("boundary", start, end, flip[text], line, f"{text} -> {flip[text]}"))
        if kind == "num":
            v = _int_literal(text)
            if v is not None and not (prev and prev[1] == "." and prev[0] == "op"):
                out.append(("constant", start, end, str(v + 1), line, f"{v} -> {v + 1}"))
        if kind in ("word", "num") and prev and prev[0] == "op" and (prev[1] in lang.range_ops or prev[1] in ("<", "<=")) \
                and not (nxt and nxt[1] in (".", "(", "[")):
            out.append(("off_by_one", start, end, f"({text} - 1)", line, f"{text} -> {text} - 1"))
        if kind == "op" and text in arith:
            unary = prev is None or (prev[0] == "op" and prev[1] not in (")", "]", "}")) or \
                (prev[0] == "word" and prev[1] in ("return", "and", "or", "not", "if", "then", "else", "in"))
            if not unary:       # nor is a `*` there a product: it follows a pointer
                out.append(("arith", start, end, arith[text], line, f"{text} -> {arith[text]}"))
        if kind == "op" and text in ("&&", "||"):
            other = "||" if text == "&&" else "&&"
            out.append(("logic", start, end, other, line, f"{text} -> {other}"))
        if kind == "word" and text in lang.words_logic:
            other = {"and": "or", "or": "and"}.get(text)
            if other:
                out.append(("logic", start, end, other, line, f"{text} -> {other}"))
        if text in lang.not_ops and kind in ("op", "word") and not (nxt and nxt[1] == "="):
            out.append(("logic", start, end, "", line, f"drop `{text}`"))
        if within and lang is RUBY and kind == "word" and text == "unless":
            out.append(("logic", start, end, "if", line, "unless -> if"))
        if within and kind == "word" and text in ASKS and nxt and nxt[1] == "(":
            j = _receiver(toks, k)
            before = _significant(toks, j, -1)
            if toks[j][2] >= within[0] and not (before and before[1] in lang.not_ops):
                out.append(("logic", toks[j][2], toks[j][2], "!", line, f"negate {text}()"))
    lines = src.split("\n")
    pos = 0
    for i, text in enumerate(lines):
        ln = i + 1
        if 1 < ln < last_line and not outside(ln, pos) and (lang.assign_re.match(text) or within and CALL.match(text)):
            body = text.strip()
            indent = text[: len(text) - len(text.lstrip())]
            out.append(("drop", pos, pos + len(text), indent + lang.drop_with, ln, f"drop `{body[:40]}`"))
        pos += len(text) + 1
    return out


def plant(src, lang, count=3, seed=0, first_line=1, within=None, skip=()):
    """Up to `count` mutants: [{kind, line, description, source}] (line in
    the file, counting from `first_line`)."""
    rng = random.Random(seed)
    all_sites = sites(src, lang, within, skip)
    by_kind = {k: [s for s in all_sites if s[0] == k] for k in KINDS}
    for k in by_kind:
        rng.shuffle(by_kind[k])
    chosen_lines, out, rounds = [], [], 0
    while len(out) < count and any(by_kind.values()) and rounds < 64:
        rounds += 1
        for kind in KINDS:
            if len(out) >= count:
                break
            cand = by_kind[kind]
            if not cand:
                continue
            best = max(cand, key=lambda s: min([abs(s[4] - ln) for ln in chosen_lines] or [1 << 30]))
            cand.remove(best)
            _, a, b, rep, line, desc = best
            text = src[:a] + rep + src[b:]
            if text == src or any(m["source"] == text for m in out):
                continue
            chosen_lines.append(line)
            out.append({"kind": kind, "line": line + first_line - 1, "description": f"{kind}: {desc}",
                        "source": text})
    return out
