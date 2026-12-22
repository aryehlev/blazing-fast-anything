"""Where a Node.js program spends its time, by the functions of its source files.

The workload runs as it is, under Node's own sampling profiler (`node --cpu-prof`), which sees every module: CommonJS,
ES modules, TypeScript that Node runs itself, and the script the program starts with. Each sample is a stack of places in
generated code. A place is looked up in the file's source map if it has one (a program that `tsc` or a bundler built),
and is then in a function of a source file, the innermost one with a name: a callback counts as part of the function
that has it in it.

V8 leaves two kinds of functions out of its stacks, and counts their samples for others:

* A function that the compiler inlined into its caller (until V8 of Node.js 26 or so): its samples are its caller's, but
  at its own lines. A small function in a hot loop can be missing altogether.
* A function that calls a built-in method like `includes`, which has no stack frame: samples taken in the method count for
  the caller of that function (since Node.js 20), at the line of the call. If the function is itself inlined, they
  count for the caller of its caller. That can be a library, or the part of Node.js that runs modules, timers and what
  comes after an `await`; or nothing at all, which the profile calls "(program)".

So the workload runs twice. The first run says how much time each line takes. In the second one nothing is inlined
(frames.cjs), which changes the times but shows whose lines they are, and who calls whom. The time that the first run
has for a function is then taken as a mixture of its own lines and those of the functions below it, and each gets the
part that explains the lines best. Time that a caller has only in the first run, and between two samples of the same
function that it calls, was spent in built-in methods below that function.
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
FRAMES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "frames.cjs")
DEEP = 5                    # so many functions are inlined into each other at most, about
SKIP_DIRS = {"node_modules", "bfa_native", ".git", ".bfa"}
B64 = {c: i for i, c in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/")}


def run(argv, root, timeout=3600, inline=True):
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
        load = [] if inline else ["--require", FRAMES]
        quoted = ['"%s"' % x.replace("\\", "\\\\").replace('"', '\\"') for x in (*load, f"--cpu-prof-dir={d}")]
        options = " ".join([os.environ.get("NODE_OPTIONS", ""), *flags, *quoted]).strip()
        code, err, wall = start(argv, dict(os.environ, NODE_OPTIONS=options))
        if code and "is not allowed in NODE_OPTIONS" in err:
            if not re.fullmatch(r"node(?:js)?(?:-?\d+)?(?:\.exe)?", os.path.basename(argv[0])):
                raise ValueError(f"this version of Node.js can only profile a `node ...` command (the workload is `{argv[0]} ...`)")
            code, err, wall = start([argv[0], *flags, *load, f"--cpu-prof-dir={d}", *argv[1:]], None)
        found = []
        for path in sorted(glob.glob(os.path.join(glob.escape(d), "*.cpuprofile"))):
            with open(path, encoding="utf-8") as fh:
                found.append(json.load(fh))
        if not found:
            raise ValueError(f"the workload wrote no profile (exit {code}): {err[-1500:]}" if err or code else
                             "the workload wrote no profile: it does not run Node.js, or a signal stopped it")
        return found, wall


def run_again(argv, root, wall):
    """The profiles of a second run, in which nothing is inlined. None of them if the program cannot run twice, or is a
    great deal slower that way: the first run then says what V8 makes of it."""
    try:
        return run(argv, root, timeout=30 + 10 * wall, inline=False)[0]
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return []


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

    def calls(self, url, line):
        """The names called on a line of a script (from 1), or None if the line says nothing."""
        hit = self.file(url)
        if not hit or self.changed or not 0 < line <= len(hit[1].starts):
            return None
        f = hit[1]
        text = f.text[f.starts[line - 1]:f.starts[line] if line < len(f.starts) else len(f.text)]
        return set(re.findall(r"([\w$]+)\s*(?:\?\.)?\(", text)) if len(text) <= 400 else None

    def owner(self, frame):
        """Whose time a frame's is: (file, function), (file, None) for the top level of a module, (None, ...) for a function
        that is not the project's; and None for the frame's caller, whose part a built-in function or a callback is."""
        if not frame["url"]:
            return None
        here = self.function(frame)
        return None if here is CALLBACK else here or (None, self.key(frame))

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


BUILT_IN = 0                # the "line" of what a function did in built-in methods


class Tree:
    """One profile: its nodes, whose they are, and the time that was spent in each, or for each in built-in methods."""

    def __init__(self, profile, places):
        self.places = places
        places.add(profile["nodes"])
        self.nodes = {n["id"]: n for n in profile["nodes"]}
        self.up = {c: n["id"] for n in profile["nodes"] for c in n.get("children", ())}
        self.owners = {i: places.owner(n["callFrame"]) for i, n in self.nodes.items()}
        self.own, self.built_in, self.when = {}, {}, {}
        nowhere = {i for i, n in self.nodes.items() if n["callFrame"]["functionName"] in ("(garbage collector)", "(program)")
                   and not n["callFrame"]["url"]}
        self.runs = []          # [node, time] of the samples that follow each other
        for k, (i, us) in enumerate(zip(profile.get("samples", ()), profile.get("timeDeltas", ()))):
            us = max(0, us)
            self.own[i] = self.own.get(i, 0) + us
            self.when.setdefault(i, []).append(k)
            if self.runs and self.runs[-1][0] == i:
                self.runs[-1][1] += us
            else:
                self.runs.append([i, us])
        self.program = next((i for i in nowhere if self.nodes[i]["callFrame"]["functionName"] == "(program)"), None)
        self.garbage = nowhere - {self.program}
        # Node.js itself takes next to no time where it runs a program's code.
        for i in list(self.own):
            f = self.nodes[i]["callFrame"]
            if not self.of_project(i) and (f["url"].startswith("node:") or not f["url"] and not self.below_project(i)):
                for c, us in self.between(i).items():
                    self.built_in[c] = self.built_in.get(c, 0) + us
                    self.own[i] -= us

    def of_project(self, i):
        return bool((self.owners[i] or (None,))[0])

    def below_project(self, i):
        while i in self.up:
            i = self.up[i]
            if self.of_project(i):
                return True
        return False

    def between(self, i):
        """{node: time}: what node `i` has between two samples of the same function of the project that it calls (or, for
        "(program)", that nothing calls), or of what that one calls."""
        calls = self.nodes[self.up.get(i, i) if i == self.program else i].get("children", ())
        under = {n: c for c in calls if self.of_project(c) for n in self.subtree(c)}
        out = {}
        if under:
            skip = self.garbage if i == self.program else self.garbage | {self.program}
            last, mine = None, 0
            for n, us in self.runs:
                if n == i:
                    mine += us
                elif n not in skip:
                    c = under.get(n)
                    if mine and c is not None and c == last:
                        out[c] = out.get(c, 0) + mine
                    last, mine = c, 0
        return out

    def subtree(self, c):
        nodes = [c]
        for n in nodes:
            nodes.extend(self.nodes[n].get("children", ()))
        return nodes

    def nearest(self, i, below):
        """{key: the part of node `i`'s time that is its}, for `below`: {key: a node below `i`, or None}. Each sample is of
        what was sampled closest to it in time."""
        if len(below) < 2:
            return dict.fromkeys(below, 1.0)
        times = {key: sorted(k for n in ([] if c is None else self.subtree(c)) for k in self.when.get(n, ()))
                 for key, c in below.items()}
        votes = dict.fromkeys(below, 0)
        for k in self.when.get(i, ()):
            far = {}
            for key, at in times.items():
                n = bisect.bisect(at, k)
                far[key] = min((abs(k - x) for x in at[max(0, n - 1):n + 1]), default=1 << 60)
            votes[min(far, key=far.get)] += 1
        every = sum(votes.values())
        return {key: n / every if every else 1 / len(below) for key, n in votes.items()}

    def top_down(self):
        out = [i for i in self.nodes if i not in self.up]
        for i in out:
            out.extend(self.nodes[i].get("children", ()))
        return out

    def around(self, i):
        """[(node, function, way)] from node `i` outwards: what it is in, and the functions from there down to it. Not
        beyond a function that is on the way already."""
        way, last = (), None
        while i is not None:
            f = self.owners[i]
            if f:
                if last and f != last:
                    way = (last, *way)
                if f in way or len(way) > DEEP:
                    return
                last = f
                yield i, f, way
            i = self.up.get(i)

    def lines(self, i):
        """{line: time} of a node."""
        ticks, out = self.nodes[i].get("positionTicks") or (), {}
        for x in ticks:             # a line can be there several times, once for each column
            out[x["line"]] = out.get(x["line"], 0) + x["ticks"]
        hits = sum(out.values())
        return {line: self.own.get(i, 0) * n / hits for line, n in out.items()}

    def called(self, i):
        """{function: (its node, its name)} for the project's functions that node `i` calls."""
        out = {}
        for c in self.nodes[i].get("children", ()):
            f = self.owners[c]
            if f and f[0] and f[1] and f != self.owners[i]:
                out[f] = c, last_part(self.nodes[c]["callFrame"]["functionName"])
        return out

    def in_built_ins(self, i, line, called):
        """The functions among `called` that time on a line of node `i` is of, if it was spent in a built-in method."""
        if not called:
            return []
        here = self.owners[i]
        names = self.places.calls(self.nodes[i]["callFrame"]["url"], line)
        if names is None and here[1] and self.places.words(here)[0] & {"for", "while", "do"}:
            return []               # the line says nothing, and the caller may take the time itself
        return [f for f, (_, name) in called.items() if names is None or name in names]


class Exact:
    """What a run says in which nothing was inlined: on which lines each function's time is, which functions run below it
    and for how long, and what those that it calls itself are called."""

    def __init__(self, profiles, places):
        self.lines, self.below, self.names, self.time, self.frames = {}, {}, {}, 0, {}
        for p in profiles:
            tree = Tree(p, places)
            self.time += sum(tree.own.values()) + sum(tree.built_in.values())
            for i, f in tree.owners.items():
                frame = self.frames.setdefault(places.key(tree.nodes[i]["callFrame"]), {})
                for line, us in (tree.lines(i) if tree.of_project(i) else {None: tree.own.get(i, 0)}).items():
                    frame[line] = frame.get(line, 0) + us
                if not f:
                    continue
                called = tree.called(i) if f[0] else {}
                self.names.setdefault(f, {}).update({g: name for g, (_, name) in called.items()})
                if i in tree.built_in:
                    self.count(tree, i, (), f, BUILT_IN, tree.built_in[i])
                for line, us in tree.lines(i).items():
                    self.count(tree, i, (), f, line, us)
                    to = {g: called[g][0] for g in tree.in_built_ins(i, line, called) if places.words(g)[1]}
                    for g, part in tree.nearest(i, to).items():
                        self.count(tree, i, (g,), g, BUILT_IN, us * part)

    def count(self, tree, i, call, f, line, us):
        mine = self.lines.setdefault(f, {})
        mine[line] = mine.get(line, 0) + us
        for here, way in {(here, (*way, *call)) for _, here, way in tree.around(i)}:
            if way and here not in way:
                below = self.below.setdefault(here, {})
                below[way] = below.get(way, 0) + us

    def calls_built_ins(self, f):
        """Whether a function calls built-in methods, or one does that may be inlined into it."""
        return any(BUILT_IN in self.lines[g] for g in [f, *(way[-1] for way in self.below.get(f, ()))] if g in self.lines)


def mixture(lines, parts, guess):
    """{(line, way): time}: whose the time on each of `lines` is most likely. `parts` has the lines of each way's function in
    the exact run. `guess` is how much time each would take by that run, and counts as much as what the lines say:
    inlined code can have its samples on other lines."""
    size, given, weight = {way: sum(c.values()) for way, c in parts.items()}, {}, guess
    for _ in range(40):
        given = {}
        for line, us in lines.items():
            odds = {way: weight[way] * c[line] / size[way] for way, c in parts.items() if c.get(line)}
            every = sum(odds.values())
            for way, x in odds.items():
                given[line, way] = us * x / every
        weight = {way: guess[way] for way in parts}
        for (_, way), us in given.items():
            weight[way] += us
    return given


def settled(tree, exact):
    """[(node, way, time)]: all time of a profile, by the node that has it and the functions below that it belongs to."""
    own, built_in, out = {}, {}, []
    found = {i: {} for i in tree.nodes}         # what each function below a node has of its own there

    def add(i, us):
        own[i] = own.get(i, 0) + us
        for k, _, way in tree.around(i):
            found[k][way] = found[k].get(way, 0) + us

    def move(i, c, us):
        """Time of node `i` was spent in built-in methods below node `c`."""
        add(i, -us)
        add(c, us)
        built_in[c] = built_in.get(c, 0) + us

    def surplus(i, lines):
        """Moves what a node has on some lines, and the exact run does not have there, to the functions that it calls."""
        if not exact.time:
            return
        known = exact.frames.get(tree.places.key(tree.nodes[i]["callFrame"]), {})
        more = 0
        for line, us in lines.items():
            usual = known.get(line, 0) * every / exact.time
            more += us - usual if us > 3 * usual else 0
        if more > every / 1000:
            between = tree.between(i)
            for c, us in between.items():
                move(i, c, us * min(1, more / sum(between.values())))

    for i, us in tree.own.items():
        add(i, us)
    for i, us in tree.built_in.items():
        add(i, us)
        built_in[i] = us
    every = sum(own.values())
    for i in tree.top_down():
        here = tree.owners[i]
        if own.get(i, 0) < every / 1000:
            continue
        if not tree.of_project(i):
            surplus(i, {None: own[i]})
            continue
        lines = tree.lines(i)
        # Functions that were inlined into this one.
        below, mine = exact.below.get(here, {}), exact.lines.get(here, {})
        if i in built_in:
            lines[BUILT_IN] = built_in[i]
        parts = {way: exact.lines[way[-1]] for way in below if any(exact.lines[way[-1]].get(x) for x in lines)}
        if parts:
            scale = sum(found[i].values()) / (sum(mine.values()) + sum(below.values()) or 1)
            guess = {way: max(below[way] * scale - found[i].get(way, 0), 1) for way in parts}
            parts = {way: parts[way] for way in sorted(parts, key=lambda way: -guess[way])[:40]}
            if mine:
                parts[()], guess[()] = mine, max(sum(mine.values()) * scale, 1)
            for (line, way), us in mixture(lines, parts, guess).items():
                if way:
                    lines[line] -= us
                    own[i] -= us
                    out.append((i, way, us))
        # Built-in methods, called by functions that this one calls.
        called = {g: (None, name) for g, name in exact.names.get(here, {}).items()}
        called.update(tree.called(i))
        for line, us in lines.items():
            to = tree.in_built_ins(i, line, called) if line != BUILT_IN and us > 0 else []
            to = {g: called[g][0] for g in to if exact.calls_built_ins(g) or tree.places.words(g)[1]}
            known = {g: exact.lines.get(g, {}).get(BUILT_IN, 0) for g in to}
            parts = {g: x / sum(known.values()) for g, x in known.items()} if any(known.values()) else tree.nearest(i, to)
            for g, part in parts.items():
                lines[line] -= us * part
                if to[g] is None:
                    own[i] -= us * part
                    out.append((i, (g,), us * part))
                else:
                    move(i, to[g], us * part)
        surplus(i, {line: us for line, us in lines.items() if line != BUILT_IN and us > 0})
    return out + [(i, (), max(us, 0.0)) for i, us in own.items()]


def functions(profiles, places, exact=()):
    """[{file, function, self, total}] in seconds, hottest first. `exact`: the profiles of a run without inlining."""
    own_s, total_s = {}, {}
    exact = Exact(exact, places)
    for p in profiles:
        tree = Tree(p, places)
        for i, way, us in settled(tree, exact):
            seen, first, k = set(), True, i
            above = list(reversed(way))
            while above or k is not None:
                if above:
                    here = above.pop(0)
                else:
                    here, k = tree.owners[k], tree.up.get(k)
                    if not here:
                        continue            # a built-in function is part of the one that calls it
                if here[0] and here[1]:
                    if first:
                        own_s[here] = own_s.get(here, 0) + us / 1e6
                    if here not in seen:
                        seen.add(here)
                        total_s[here] = total_s.get(here, 0) + us / 1e6
                first = False
    rows = [{"file": rel, "function": f, "self": own_s.get((rel, f), 0.0), "total": s} for (rel, f), s in total_s.items()]
    rows.sort(key=lambda r: (-r["self"], -r["total"], r["file"], r["function"].qual))
    return rows
