"""Where a Node.js program spends its time, by the functions of its source files.

The workload runs as it is, under Node's own sampling profiler (`node --cpu-prof`), which sees every module: CommonJS,
ES modules, TypeScript that Node runs itself, and the script the program starts with. Each sample is a stack of places in
generated code. A place is looked up in the file's source map if it has one (a program that `tsc` or a bundler built),
and is then in a function of a source file, the innermost one with a name: a callback counts as part of the function
that has it in it.

Two things are put right, by the lines that the samples fell on:

* Built-in methods like `includes` run without a stack frame, and a sample taken in one lacks the function that called
  it: V8 (since Node.js 20) counts it for the caller of that function, at the line of the call. When such a line calls a
  function that calls built-in methods, and the profile has seen it there, the samples are given to it. Where lines say
  nothing (a minified bundle is one line), they are if the caller has no loop, so takes no time itself.
* A function that the compiler inlined is counted for its caller, but at its own lines: at lines, that is, which the
  caller does not have.
"""

import base64
import bisect
import glob
import json
import os
import re
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request

INTERVAL_US = 500
SKIP_DIRS = {"node_modules", "bfa_native", ".git", ".bfa"}
B64 = {c: i for i, c in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/")}


def run(argv, root, timeout=3600):
    """([profile, ...] of the command's Node.js processes and threads, its run time in seconds)."""
    with tempfile.TemporaryDirectory(prefix="bfa-js-") as d:
        d = os.path.realpath(d)
        flags = ["--cpu-prof", f"--cpu-prof-interval={INTERVAL_US}"]

        def start(argv, env):
            t0 = time.perf_counter()
            r = subprocess.run(argv, cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                               timeout=timeout)
            return r.returncode, r.stderr.decode(errors="replace").strip(), time.perf_counter() - t0
        # Through the environment, every Node.js process that the command starts writes a profile (`npx tsx main.ts`).
        options = " ".join([os.environ.get("NODE_OPTIONS", ""), *flags, f'"--cpu-prof-dir={d}"']).strip()
        code, err, wall = start(argv, dict(os.environ, NODE_OPTIONS=options))
        if code and "is not allowed in NODE_OPTIONS" in err:
            if not re.fullmatch(r"node(?:js)?(?:-?\d+)?(?:\.exe)?", os.path.basename(argv[0])):
                raise ValueError(f"this version of Node.js can only profile a `node ...` command (the workload is `{argv[0]} ...`)")
            code, err, wall = start([argv[0], *flags, f"--cpu-prof-dir={d}", *argv[1:]], None)
        found = []
        for path in sorted(glob.glob(os.path.join(glob.escape(d), "*.cpuprofile"))):
            with open(path, encoding="utf-8") as fh:
                found.append(json.load(fh))
        if not found:
            raise ValueError(f"the workload wrote no profile (exit {code}): {err[-1500:]}" if err or code else
                             "the workload wrote no profile: it does not run Node.js, or a signal stopped it")
        return found, wall


def mappings(text):
    """The `mappings` of a source map: for each generated line, [(column, source, line, column there)]."""
    lines = []
    source = line = column = 0
    for group in text.split(";"):
        at, row = 0, []
        for seg in group.split(","):
            values, shift, v = [], 0, 0
            for ch in seg:
                d = B64[ch]
                v |= (d & 31) << shift
                if d & 32:
                    shift += 5
                else:
                    values.append(-(v >> 1) if v & 1 else v >> 1)
                    shift = v = 0
            if values:
                at += values[0]
            if len(values) >= 4:
                source, line, column = source + values[1], line + values[2], column + values[3]
                row.append((at, source, line, column))
        lines.append(row)
    return lines


class File:
    """A script the program ran: its text, and where that came from."""

    def __init__(self, root, path):
        with open(path, encoding="utf-8", newline="") as fh:
            self.text = fh.read()
        self.starts = [0] + [m.end() for m in re.finditer("\r\n|[\n\r\u2028\u2029]", self.text)]
        self.map = None
        m = re.search(r"^//[#@] ?sourceMappingURL=(\S+)\s*\Z", self.text[-(1 << 24):], re.M)
        if m:
            try:
                self.read_map(root, path, m[1])
            except (OSError, ValueError, KeyError, TypeError, IndexError):
                self.map = None

    def read_map(self, root, path, url):
        if url.startswith("data:"):
            head, _, data = url.partition(",")
            raw = base64.b64decode(data) if head.endswith(";base64") else urllib.parse.unquote(data).encode()
            base = os.path.dirname(path)
        else:
            at = os.path.join(os.path.dirname(path), urllib.parse.unquote(url.split("?")[0]))
            with open(at, "rb") as fh:
                raw = fh.read()
            base = os.path.dirname(at)
        j = json.loads(raw)
        sources = []
        for s in j["sources"]:
            s = urllib.parse.unquote(re.sub(r"^file://", "", (j.get("sourceRoot") or "") + (s or "")))
            sources.append(relative(root, os.path.join(base, s)))
        if any(s and os.path.exists(os.path.join(root, s)) for s in sources):
            self.map = mappings(j["mappings"]), sources

    def original(self, line, column):
        """(source file, line, column) of a place, or None without a map."""
        if self.map is None:
            return None
        lines, sources = self.map
        row = lines[line] if 0 <= line < len(lines) else []
        k = bisect.bisect_right(row, (column, 1 << 60)) - 1
        if k < 0 and row:
            k = 0
        return (sources[row[k][1]], row[k][2], row[k][3]) if row else (None, 0, 0)

    def offset(self, line, column):
        """The index in the text of a line and a column (in UTF-16 units), both from 0; None if there is no such place."""
        if not 0 <= line < len(self.starts):
            return None
        a = self.starts[line]
        b = self.starts[line + 1] if line + 1 < len(self.starts) else len(self.text)
        part = self.text[a:b]
        if not part.isascii() and any(ord(c) > 0xFFFF for c in part):
            column = len(part.encode("utf-16-le")[:2 * column].decode("utf-16-le", "replace"))
        return a + column if a + column <= b else None


def relative(root, path):
    """The path of a file of the project from its root, or None for any other."""
    rel = os.path.relpath(os.path.realpath(path), root).replace(os.sep, "/")
    if rel.startswith("../") or os.path.isabs(rel) or SKIP_DIRS & set(rel.split("/")[:-1]):
        return None
    return rel


class Places:
    """What the places of a profile are in. `read(rel)`: the Source (bfa_edits) of a file, or an exception."""

    def __init__(self, root, read):
        self.root, self.read = root, read
        self.files, self.sources, self.known, self.changed = {}, {}, {}, False

    def file(self, url):
        """(path from the root, File) of a script of the project, or None."""
        if url not in self.files:
            f = None
            if url.startswith("file://"):
                path = urllib.request.url2pathname(urllib.parse.urlparse(url).path)
            else:
                path = url if os.path.isabs(url) else ""
            rel = relative(self.root, path) if path else None
            if rel:
                try:
                    f = rel, File(self.root, path)
                except (OSError, UnicodeDecodeError):
                    f = None
            self.files[url] = f
        return self.files[url]

    def source(self, rel):
        if rel not in self.sources:
            try:
                t = self.read(rel)
            except Exception:  # noqa: BLE001 - not a language of this pack, or text it cannot read
                t = None
            self.sources[rel] = t
        return self.sources[rel]

    def add(self, nodes):
        """Reads the frames of a process. A loader may have changed its files before Node.js saw them (tsx does): then
        functions do not begin where the profile says, and only their names count."""
        frames = [n["callFrame"] for n in nodes]
        self.known, self.changed = {}, False
        for f in frames:
            name, hit = last_part(f["functionName"]), self.file(f["url"]) if f["url"] else None
            if name and hit and not hit[1].map and self.source(hit[0]):
                at = hit[1].offset(f["lineNumber"], f["columnNumber"])
                self.changed |= at is None or not begins(hit[1].text, at, name)
        for f in frames:
            self.known[self.key(f)] = self.look(f) if f["url"] else None

    @staticmethod
    def key(frame):
        return frame["url"], frame["lineNumber"], frame["columnNumber"], frame["functionName"]

    def function(self, frame):
        """(file, function) of a frame: the innermost named function, or None for the function at the top level of a
        module. None for what is not the project's, and `CALLBACK` for a function without a name that has no place."""
        return self.known[self.key(frame)]

    def look(self, frame):
        hit = self.file(frame["url"])
        if not hit:
            return None
        rel, f = hit
        line, column, name = frame["lineNumber"], frame["columnNumber"], last_part(frame["functionName"])
        top = not (name or line or column)
        there = None if top else f.original(line, column)
        if there:
            rel, line, column = there
            f = (self.file(os.path.join(self.root, rel)) or (None, None))[1] if rel else None
        t = self.source(rel) if f else None
        if t is None:
            return None
        if top:
            return rel, None
        if self.changed and not there:
            same = [g for g in t.functions if last_part(g.name) == name]
            return CALLBACK if not name else (rel, same[0]) if len(same) == 1 else None
        at, best = f.offset(line, column), None
        if at is None:
            return None
        for g in t.functions:
            if t.toks[g.first].start <= at < t.toks[g.last].end:
                best = g        # in the order of the file: the last one is the innermost
        if there and name:      # a source map may know no more than the line
            best = next((g for g in t.functions if last_part(g.name) == name and line + 1 in
                         (t.toks[g.first].line, t.name_line(g))), best)
        return rel, best

    def line(self, url, line):
        """(script, the text of a line, from 1) if lines of the script tell its functions apart, or None."""
        hit = self.file(url)
        if not hit or self.changed or not 0 < line <= len(hit[1].starts):
            return None
        f = hit[1]
        text = f.text[f.starts[line - 1]:f.starts[line] if line < len(f.starts) else len(f.text)]
        return (f, text) if len(text) <= 400 else None

    def calls(self, url, line):
        """The names called on a line of a script, or None if the line says nothing."""
        hit = self.line(url, line)
        return set(re.findall(r"([\w$]+)\s*(?:\?\.)?\(", hit[1])) if hit else None

    def has_line(self, url, here, line):
        """Whether the function `here` has a line of the script it ran in."""
        hit = self.line(url, line)
        there = hit[0].original(line - 1, 0) if hit else None
        if not hit or there and there[0] != here[0]:
            return False
        if there:
            line = there[1] + 1
        t = self.source(here[0])
        return t.toks[here[1].first].line <= line <= t.last_line(here[1])

    def words(self, here):
        """The words and what is called as a method in the function `here`."""
        t = self.source(here[0])
        a, b = here[1].body
        inside = range(a + 1, b)
        return {t.text(k) for k in inside if t.is_word(k)}, any(t.text(k) in (".", "?.") and t.text(k + 2) == "(" for k in inside)


CALLBACK = "a function without a name"


def last_part(name):
    return re.split(r"[ .]", name)[-1]


def begins(src, at, name):
    """Whether a function called `name` can begin at an index: at its parameters, that is."""
    if not re.match(r"[(\w$\[{]", src[at:at + 1]):
        return False
    before = src[max(0, at - 400):at]
    return bool(re.search(rf"(?<![\w$]){re.escape(name)}(?![\w$])", before) or re.search(r"\b(?:constructor|class)\s*$", before)
                or src.startswith("class", at))


def lost_frames(nodes, own, places):
    """Gives samples back to functions that V8 counts for their callers (see above)."""
    def kids(n):
        for c in n.get("children", ()):
            there = places.function(nodes[c]["callFrame"])
            if there and there is not CALLBACK and there[1]:
                yield c, there
    for n in nodes.values():
        here = places.function(n["callFrame"])
        if not here or here is CALLBACK or not own.get(n["id"]) or not n.get("hitCount"):
            continue
        children = dict(kids(n))
        children.pop(n["id"], None)
        children = {c: there for c, there in children.items() if there != here}
        if not children:
            continue
        names = {c: last_part(nodes[c]["callFrame"]["functionName"]) for c in children}
        methods = {c for c, there in children.items() if own.get(c) and places.words(there)[1]}
        idle = not here[1] or not places.words(here)[0] & {"for", "while", "do"}
        whole, hits = own[n["id"]], n["hitCount"]
        for tick in n.get("positionTicks") or ():
            to = [c for c in children if places.has_line(nodes[c]["callFrame"]["url"], children[c], tick["line"])]
            if not to or here[1] and places.has_line(n["callFrame"]["url"], here, tick["line"]):
                called = places.calls(n["callFrame"]["url"], tick["line"])
                to = [c for c in methods if (idle if called is None else names[c] in called)]
            if to:
                part, all_of = whole * tick["ticks"] / hits, sum(own.get(c, 0) + 1 for c in to)
                for c in to:
                    own[c] = own.get(c, 0) + part * (own.get(c, 0) + 1) / all_of
                own[n["id"]] -= part


def functions(profiles, places):
    """[{file, function, self, total}] in seconds, hottest first."""
    own_s, total_s = {}, {}
    for p in profiles:
        nodes = {n["id"]: n for n in p["nodes"]}
        up = {c: n["id"] for n in p["nodes"] for c in n.get("children", ())}
        places.add(p["nodes"])
        own = {}
        for i, us in zip(p.get("samples", ()), p.get("timeDeltas", ())):
            own[i] = own.get(i, 0) + max(0, us)
        lost_frames(nodes, own, places)
        for i, us in own.items():
            seen, first, k = set(), True, i
            while k is not None:
                frame = nodes[k]["callFrame"]
                here = places.function(frame)
                k = up.get(k)
                if not frame["url"] or here is CALLBACK:
                    continue            # a built-in function is part of the one that calls it
                if here and here[1]:
                    if first:
                        own_s[here] = own_s.get(here, 0) + us / 1e6
                    if here not in seen:
                        seen.add(here)
                        total_s[here] = total_s.get(here, 0) + us / 1e6
                first = False
    rows = [{"file": rel, "function": f, "self": own_s.get((rel, f), 0.0), "total": s} for (rel, f), s in total_s.items()]
    rows.sort(key=lambda r: (-r["self"], -r["total"], r["file"], r["function"].qual))
    return rows
