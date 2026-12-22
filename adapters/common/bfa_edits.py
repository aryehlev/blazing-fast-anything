"""Edits in a project's own language: the methods of the adapter protocol under "Same-language edits"
(docs/ADAPTER_PROTOCOL.md).

The engine names a function by its id, its file and a line of its definition; the last two are what counts, so
functions that a pack has no id for (a method of the entry script, a function without types) can be edited too.
Files are read by bfa_text, which knows a language's tokens and definitions but nothing about types. The Python
pack has a `Source` of its own.
"""

import json
import os
import re
import sys
import time

import bfa_mutate
import bfa_recipes
import bfa_text

SKIP_DIRS = {"node_modules", "vendor", "third_party", "bfa_native", "target", "build", "_build", "dist", "out", "bin", "obj",
             "test", "tests", "__tests__", "testing", "spec", "specs", "testdata", "testthat", "coverage", "tmp", "lua_modules",
             "renv", "packrat", "venv", "site-packages"}
# Tests, declarations and files that a program wrote.
SKIP_FILES = re.compile(r"^test_|[._-](?:tests?|specs?)\.\w+$|Tests?\.(?:java|cs|php)$|\.d\.[mc]?ts$|\.min\.[mc]?js$|\.config\.[mc]?[jt]s$"
                        r"|\.pb\.(?:go|cc|h)$|\.(?:g|generated|designer)\.\w+$", re.I)
READ_AS = {"ts": "typescript", "mts": "typescript", "cts": "typescript"}
MAX_BYTES = 2 << 20
# A planted bug may not compile in these: that a program with it fails says nothing.
COMPILED = {"typescript", "go", "java", "csharp", "c", "cpp", "rust"}
MUTATIONS = {"javascript": bfa_mutate.JS, "typescript": bfa_mutate.JS, "ruby": bfa_mutate.RUBY, "php": bfa_mutate.PHP,
             "lua": bfa_mutate.LUA, "r": bfa_mutate.R, "java": bfa_mutate.JAVA, "rust": bfa_mutate.RUST}


def last_name(function):
    """`c` of `a.b.c`, `A::B#c`, `ns\\B::c`, `a.b.c(int,double[])` and `a.c#2`."""
    s = re.sub(r"#\d+$", "", re.sub(r"\(.*\)$", "", function, flags=re.S))
    return re.split(r"[.#:\\]+", s)[-1] or s


Unreadable = bfa_text.Unreadable


# What a function of a compiled language may call and still take a few nanoseconds.
QUICK = {"size", "ssize", "length", "empty", "data", "begin", "end", "cbegin", "cend", "front", "back", "get", "at", "c_str",
         "min", "max", "abs", "fabs", "sqrt", "move", "forward", "static_cast", "const_cast", "reinterpret_cast", "sizeof",
         "alignof", "decltype", "if", "switch", "return", "int", "long", "double", "float", "char", "unsigned", "size_t", "bool",
         "len", "is_empty", "as_str", "as_ref", "as_mut", "as_slice", "as_bytes", "get_mut", "unwrap", "is_some", "is_none",
         "is_ok", "is_err", "unwrap_or", "copied", "is_ascii_digit", "Some", "Ok", "Err", "Self", "match", "borrow", "to_bits", "from_bits", "wrapping_add",
         "wrapping_sub", "wrapping_mul", "size_of"}


def trivial(body):
    """Whether a body in C, C++ or Rust is a few steps without a loop or a call: an accessor, say. To time it would take
    longer than to run it, so its time is left in the functions that call it (where the compiler would put it too)."""
    words = re.findall(r"\w+|[^\w\s]", body)
    return (len(words) <= 60 and not re.search(r"\w!\s*[(\[{]", body)
            and not {"for", "while", "do", "loop", "goto", "asm", "__asm__", "new", "delete", "throw"} & set(words)
            and all(m[1] in QUICK for m in re.finditer(r"(\w+)\s*(?:(?:::\s*)?<[\w\s:*&,]*>\s*)?\(", body)))


class Source(bfa_text.Text):
    """The text of one file and what can be done with its `functions` (each with `name`, `qual` and `nth`: the
    how-manieth of that qualified name)."""

    def first_line(self, f):
        return self.toks[f.first].line

    def name_line(self, f):
        """The line that a definition's name is in: runtimes report this one, or the first."""
        return self.toks[f.first if f.name_at is None else f.name_at].line

    def recipes(self, f):
        return bfa_recipes.find(self, f)

    def applied(self, founds):
        return bfa_recipes.apply(self, founds) if founds else self.src

    def source_of(self, f):
        try:
            return bfa_text.source_of(self, f)
        except Unreadable:      # it shares a line with other code
            return self.code(f.first, f.last + 1) + "\n"

    def replaced(self, f, source):
        return bfa_text.replace(self, f, source)

    def diff(self, new):
        """{changed, added, removed: [(qual, nth)], around: {(qual, nth): those it is inside of}, module_changed}"""
        return bfa_text.diff(self.src, new.src, self.lang)

    def mutants(self, f, count, seed):
        """Planted bugs in the body of a function: [{kind, line, description, text}], `text` the whole file."""
        toks = self.toks
        a, b = toks[f.first].start, toks[f.last].end
        a = self.src.rfind("\n", 0, a) + 1      # with the indentation of the first line
        body = toks[f.body[0]].end - a, min(b, toks[f.body[1]].start if f.body[1] < len(toks) else b) - a
        types = set()           # `List<Integer>` compares nothing
        for k in range(f.first, f.last):
            if self.lang in ("typescript", "java", "csharp", "cpp", "rust") and toks[k].text == "<" \
                    and toks[k - 1].end == toks[k].start:
                types |= {toks[j].start - a + n for j in range(k, self.angles(k)) for n in range(len(toks[j].text))}
        out = bfa_mutate.plant(self.src[a:b], MUTATIONS.get(self.lang, bfa_mutate.C_LIKE), count, seed, toks[f.first].line,
                               body, types)
        return [{"kind": m["kind"], "line": m["line"], "description": m["description"],
                 "text": self.src[:a] + m["source"] + self.src[b:]} for m in out]

    def private(self, f):
        """Whether no other file can call a new function: a helper of an edit."""
        name, lang = last_name(f.name), self.lang
        words = {self.text(k) for k in range(f.first, f.name_at or f.first)}
        if name.startswith("_") or f.name.startswith("#") or f.up or "private" in words:
            return True
        if lang == "ruby":
            return f.first > 0 and self.text(f.first - 1) in ("private", "private_class_method")
        if lang == "go":
            return not name[:1].isupper()
        if lang == "rust":
            return "pub" not in words
        if lang in ("c", "cpp"):
            return "static" in words
        if lang == "lua":
            return "local" in words
        if lang == "csharp":
            return not words & {"public", "internal", "protected"}
        if lang in ("javascript", "typescript"):
            return not words & {"export", "exports"} and "." not in f.qual
        return lang == "r" and name.startswith(".")


class Edits:
    """What an adapter has of it. NAME is the name of the pack's language in bfa_text."""

    EDIT_CAPABILITIES = ["scope", "edits"]
    SOURCE = Source

    # -- files
    def edit_exts(self):
        """The extensions of language.json: what the pack ports, and what it can edit besides (`edit_exts`)."""
        if not hasattr(self, "_edit_exts"):
            here = os.path.dirname(os.path.abspath(sys.modules[type(self).__module__].__file__))
            with open(os.path.join(here, "language.json"), encoding="utf-8") as fh:
                j = json.load(fh)
            self._edit_exts = tuple(j["exts"] + j.get("edit_exts", []))
        return self._edit_exts

    def _reads_as(self, path):
        ext = os.path.splitext(path)[1][1:]
        if ext not in self.edit_exts():
            raise ValueError(f"{path} is not a {self.DISPLAY} source file")
        return READ_AS.get(ext, self.NAME)

    def edit_files(self):
        ends = tuple("." + x for x in self.edit_exts())
        for dirpath, dirnames, names in os.walk(self.root):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith((".", "_")))
            for name in sorted(names):
                if name.endswith(ends) and not SKIP_FILES.search(name):
                    yield os.path.relpath(os.path.join(dirpath, name), self.root).replace(os.sep, "/")

    def _text(self, rel):
        path = os.path.join(self.root, rel)
        st = os.stat(path)
        if st.st_size > MAX_BYTES:
            raise ValueError(f"{rel} is too large to edit")
        cache = self.__dict__.setdefault("_texts", {})
        hit = cache.get(rel)
        if not hit or hit[0] != st.st_mtime_ns:
            with open(path, encoding="utf-8", newline="") as fh:
                hit = cache[rel] = (st.st_mtime_ns, self.SOURCE(fh.read(), self._reads_as(rel)))
        return hit[1]

    # -- functions
    def edit_id(self, rel, t, f):
        """The id of a function that the profile of this pack does not name."""
        name, lang = f.qual.replace("::", "."), self.NAME
        nth = f"#{f.nth + 1}" if f.nth else ""
        if lang == "ruby":
            *owner, last = re.sub(r"\.self\.", ".self::", name).split(".")
            one = last.startswith("self::")
            return "::".join(owner or ["Object"]) + ("." if one else "#") + last.removeprefix("self::") + nth
        if lang in ("php", "java"):
            m = re.search(r"^[ \t]*(?:<\?php\s+)?(?:namespace|package)\s+([\w\\.]+)\s*;", t.src, re.M)
            sep = "\\" if lang == "php" else "."
            if lang == "php" and "." in name:
                name = "::".join(name.rsplit(".", 1))
            return (m[1] + sep if m else "") + name + nth
        if lang == "csharp":
            return name + nth
        stem = os.path.splitext(rel)[0]
        if lang == "go":
            m = re.search(r"^package\s+(\w+)", t.src, re.M)
            return (os.path.dirname(rel) or (m[1] if m else "main")) + "." + name + nth
        if lang == "rust":
            crate, _, inside = ("/" + stem).rpartition("/src/")
            parts = [p for p in inside.split("/") if p not in ("", "main", "lib", "mod")]
            if stem.endswith("src/main") and os.path.exists(os.path.join(self.root, stem[:-4] + "lib.rs")):
                parts = ["main"]        # the program's own functions, and not the library's
            return ".".join([os.path.basename(crate)] * bool(crate) + parts + [name]) + nth
        return stem.replace("/", ".") + "." + re.sub(r"^(?:module\.)?exports\.", "", name) + nth

    def own_id(self, function, file=None):
        """The pack's id of a function that a person only names (`file::name`, or a name that one function has)."""
        if last_name(function) != function:
            return function
        try:
            ids = [f["function"] for f in self.functions()
                   if last_name(f["function"]) == function and file in (None, "", f["file"])]
        except Exception:  # noqa: BLE001 - a project that does not compile, say
            return function
        return ids[0] if len(ids) == 1 else function

    def _in(self, t, function, line=None):
        """The function of a text that an id and a line mean."""
        name = last_name(function)
        named = [f for f in t.functions if last_name(f.name) == name]
        if line:
            at = [f for f in named if t.first_line(f) <= line <= t.last_line(f)]
            if at:              # the one whose name is nearest; of nested ones, the inner
                return min(at, key=lambda f: (abs(t.name_line(f) - line), -t.first_line(f)))
            f = t.at_line(line)
            if f:
                return f
        return named[0] if len(named) == 1 else None

    def _place(self, function, file=None, line=None):
        """(file, text, function) for what the engine names."""
        if not file:
            try:
                file = self._file_of(function)
            except Exception:  # noqa: BLE001 - not a function the pack can port
                file = None
        if file:
            t = self._text(file)
            f = self._in(t, function, line) or next((f for f in t.functions if self.edit_id(file, t, f) == function), None)
            if f is None:
                raise ValueError(f"no function {function!r} in {file}")
            return file, t, f
        for rel in self.edit_files():
            try:
                t = self._text(rel)
            except (OSError, ValueError, Unreadable):
                continue
            for f in t.functions:
                if self.edit_id(rel, t, f) == function:
                    return rel, t, f
        raise ValueError(f"no function {function!r} in the project")

    def _again(self, t, f, file, text):
        """The function `f` of `t` in another version of its file."""
        if text is None or text == t.src:
            return t, f
        t2 = self.SOURCE(text, self._reads_as(file))
        g = next((g for g in t2.functions if (g.qual, g.nth) == (f.qual, f.nth)), None)
        if g is None:
            raise ValueError(f"{f.qual} is no longer in {file}")
        return t2, g

    # -- the protocol
    def edit_targets(self, functions=(), seconds=20, **_):
        """The functions a recipe applies to: of the `functions` of a profile, or without one, of the whole project
        (as far as `seconds` allow)."""
        out, seen, late = [], set(), 0
        until = time.monotonic() + seconds

        def look(fid, rel, t, f):
            if (rel, f.qual, f.nth) in seen:
                return
            seen.add((rel, f.qual, f.nth))
            founds = t.recipes(f)
            if founds:
                out.append({"function": fid or self.edit_id(rel, t, f), "file": rel, "line": t.name_line(f),
                            "recipes": self._named(founds)})
        for row in functions:
            try:
                look(row["function"], *self._place(row["function"], row.get("file"), row.get("line")))
            except (OSError, ValueError, Unreadable):
                continue
        if not functions:
            for rel in self.edit_files():
                if time.monotonic() > until:
                    late += 1
                    continue
                try:
                    t = self._text(rel)
                except (OSError, ValueError, Unreadable):
                    continue
                for f in t.functions:
                    look(None, rel, t, f)
        return {"functions": out, "unread": late}

    @staticmethod
    def _named(founds):
        return [{"recipe": x.recipe, "description": x.summary} for x in founds]

    def apply_recipes(self, function, file=None, line=None, text=None, **_):
        """`text` (a function's file as other edits left it) with every recipe that fits the function."""
        rel, t, f = self._place(function, file, line)
        t, f = self._again(t, f, rel, text)
        founds = t.recipes(f)
        return {"recipes": self._named(founds), "file": rel, "text": t.applied(founds)}

    def edit_source(self, function, file=None, line=None, **_):
        rel, t, f = self._place(function, file, line)
        fid = self.edit_id(rel, t, f) if last_name(function) == function else function
        return {"function": fid, "source": t.source_of(f), "file": rel, "line": t.name_line(f), "end_line": t.last_line(f)}

    def replace_function(self, function, text, source, file=None, line=None, **_):
        rel, t, f = self._place(function, file, line)
        t, f = self._again(t, f, rel, text)
        new = t.replaced(f, source)
        self._again(t, f, rel, new)             # still a file that can be read, with this function in it
        return {"text": new}

    def plant_in_file(self, function, count=3, seed=0, file=None, line=None, **_):
        """Planted bugs for checks that run the whole program: each `text` is the file with one of them."""
        rel, t, f = self._place(function, file, line)
        return {"file": rel, "compiled": t.lang in COMPILED, "mutants": t.mutants(f, count, seed)}

    def diff_scope(self, old, new, file=None, focus=(), **_):
        """Which functions an edit touches. Those in `focus`, and what is inside of them, by their id there."""
        lang = self._reads_as(file or f"x.{self.edit_exts()[0]}")
        try:
            t, u = self.SOURCE(old, lang), self.SOURCE(new, lang)
            d = t.diff(u)
        except Unreadable as e:
            return {"error": str(e)}
        ids = {}
        for x in focus:
            if x.get("file") in (None, "", file):
                f = self._in(t, x["function"], x.get("line"))
                if f:
                    ids[f.qual, f.nth] = x["function"]

        def name(k):
            inside = [ids[x] for x in [k] + d["around"].get(k, []) if x in ids]
            return inside[0] if inside else k[0] + (f"#{k[1] + 1}" if k[1] else "")
        added = [f for f in u.functions if (f.qual, f.nth) in d["added"]]
        return {"changed": sorted({name(k) for k in d["changed"]}
                                  | {name(k) for k in d["added"] + d["removed"] if name(k) in ids.values()}),
                "added": sorted({name((f.qual, f.nth)) for f in added if name((f.qual, f.nth)) not in ids.values()
                                 and not u.private(f)}),
                "removed": sorted({name(k) for k in d["removed"] if name(k) not in ids.values()}),
                "module_changed": d["module_changed"]}
