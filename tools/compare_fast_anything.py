#!/usr/bin/env python3
"""BFA and fast-anything on fast-anything's own examples: what each finds by itself, and how fast the results are.

    python3 tools/compare_fast_anything.py CHECKOUT [EXAMPLE ...] [--runs 9] [--rounds 15] [--work DIR]

CHECKOUT is a built checkout of https://github.com/EL4CTEO/fast-anything (`npm install && npm run build`). Its CLI needs
Node 24.14 or newer, --node says where that is; the examples run with the `node` in the PATH, for both tools. Without
names, every example is compared whose language BFA has a pack for and whose tools are installed. `zod` is the library of
that name with fast-anything's own benchmark, as its script makes it; this downloads the packages to build and test Zod
with, and `ts-workspace` those it needs to run. --examples DIR takes the programs from another folder: DIR/<example>, with
the same files.

Each example is copied three times. One copy stays as it is; each tool optimizes another one, on its own (no model, no
agent), with the example's own command, checks and planted bugs, and installs what it has verified. Then the three
programs are timed by turns, in random order, and must print the same. That is what the table shows: neither tool's
own measurement, but one that treats all three alike. Where the example's command also compiles the program (`go run`,
`dotnet run`, `java Main.java`) or starts it through npm, this timing runs the program itself.

Nothing outside of DIR is changed (default: a new temporary folder, which stays). results.json in it has every time.
"""
import argparse
import difflib
import json
import os
import platform
import random
import re
import shlex
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# example: the language BFA is told, and what must be installed.
EXAMPLES = {
    "python": ("python", "python"), "kernel": ("python", "python"), "typescript": ("javascript", "node"),
    "ts-invoices": ("javascript", "node"), "ts-workspace": ("javascript", "npm"), "ruby": ("ruby", "ruby"),
    "php": ("php", "php"), "go": ("go", "go"), "java": ("java", "java"), "csharp": ("csharp", "dotnet"), "c": ("c", "gcc"),
    "cpp": ("cpp", "g++"), "rust": ("rust", "rustc"), "r": ("r", "Rscript"), "zod": ("javascript", "npm"),
}
# These have no fast.toml: what builds and runs them, and the command fast-anything gets.
COMPILED = {
    "c": (["gcc", "-O2", "main.c", "-o", "app"], ["./app"], ["gcc", "-O2", "main.c"]),
    "cpp": (["g++", "-O2", "main.cpp", "-o", "app"], ["./app"], ["g++", "-O2", "main.cpp"]),
}
# Their command does more than run the program: what builds it, and what runs it.
BUILT = {
    "ts-workspace": (None, ["node", "--import", "tsx", "apps/report/src/report.ts"]),
    "go": (["go", "build", "-o", "app", "."], ["./app"]),
    "java": (["javac", "-d", "classes", "Main.java"], ["java", "-cp", "classes", "Main"]),
    "csharp": (["dotnet", "build", "-c", "Release", "-o", "app"], ["dotnet", "app/Catalog.dll"]),
}
# As fast-anything's documentation runs them. When nothing comes of it, it runs without: --bundle wants two changes.
OPTIONS = {"ts-invoices": ["--bundle"], "zod": ["--limit", "1"]}
TOOLS = ("fast-anything", "bfa")
# What each tool calls its ways to make a function faster.
WAYS = {"algorithm": "edit", "cache": "edit: a cache", "port-rust": "Rust extension", "port-cpp": "C++ extension",
        "same_recipe": "edit", "port_lowering": "assembly", "port_search": "assembly"}


def run(cmd, cwd, env, limit=1800):
    p = subprocess.run(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=limit)
    return p.returncode, p.stdout.decode(errors="replace"), p.stderr.decode(errors="replace")


def answer(text):
    """The JSON object a tool printed, or what it said instead."""
    try:
        return json.loads(text)
    except ValueError:
        return {"summary": text.strip()[-300:]}


def example_of(folder, name):
    path = folder / "fast.toml"
    conf = tomllib.loads(path.read_text()) if path.exists() else {}
    work = (conf.get("workload") or [{}])[0]
    checks = conf.get("checks", {})
    build, command = checks.get("build"), work.get("run")
    if name in COMPILED:
        build, command = COMPILED[name][:2]
    tests = [c for c in (checks.get("typecheck"), checks.get("test"), *(x["run"] for x in checks.get("extra", []))) if c]
    if len(tests) > 1:
        tests = [["sh", "-c", " && ".join(map(shlex.join, tests))]]
    return {"build": build, "run": command, "test": tests[0] if tests else None, "timeout": work.get("timeout", "120s"),
            "planted_bugs": conf.get("proof", {}).get("planted_bugs")}


def fast_anything(o, name, folder, env):
    cli = [o.node, str(o.checkout / "dist" / "cli.js")]
    said = ["--json", "--cwd", str(folder)]
    own = ["--", *COMPILED[name][2]] if name in COMPILED else []
    for options in ([OPTIONS[name], []] if name in OPTIONS else [[]]):
        _, out, err = run([*cli, "go", "--auto", "--runs", str(o.runs), *options, *said, *own], folder, env)
        d = answer(out or err)
        won = next((a for a in d.get("attempts") or [] if a.get("id") == d.get("winner")), None)
        if won:
            break
    r = {"outcome": d.get("outcome") or "nothing", "says": d.get("summary") or d.get("error") or ""}
    if won:
        way = won.get("choice", {}).get("strategy", "")
        r["how"] = WAYS.get(way, way)
        r["measured"] = won["result"]["timing"]["speedup"]
        code, out, err = run([*cli, "apply", "--session", d["session"], "--attempt", won["id"], *said], folder, env)
        if code:
            raise RuntimeError(f"fast-anything apply: {out}{err}")
    return r


def bfa(o, name, folder, env):
    e = example_of(folder, name)
    lines = ["[project]", f'name = "{name}"', f'language = "{EXAMPLES[name][0]}"', "", "[[workload]]", 'name = "main"',
             f"run = {json.dumps(e['run'])}", f'timeout = "{e["timeout"]}"', "", "[checks]"]
    lines += [f"{k} = {json.dumps(e[k])}" for k in ("build", "test") if e[k]]
    lines += ["", "[proof]", f"runs = {o.runs}"]
    lines += [f"planted_bugs = {e['planted_bugs']}"] if e["planted_bugs"] is not None else []
    lines += ["", "[ai]", 'provider = "none"', ""]
    (folder / "bfa.toml").write_text("\n".join(lines))
    d = {}
    for cmd in (["scan"], ["go", "--auto", "--runs", str(o.runs)]):
        code, out, err = run([str(o.bfa), *cmd, "--json", "-q"], folder, env)
        d = answer(out or err)
        if code:
            break
    r = {"outcome": d.get("outcome") or "nothing", "says": d.get("summary") or ""}
    won = next((a for a in d.get("data", {}).get("attempts", []) if a["id"] == d.get("attempt")), None)
    if won:
        r["how"] = ", ".join(filter(None, (WAYS.get(won["strategy"], won["strategy"]), won["level"])))
        r["measured"] = won["timings"][0]["gain"]
        code, out, err = run([str(o.bfa), "apply", "--attempt", won["id"], "-q"], folder, env)
        if code:
            raise RuntimeError(f"bfa apply: {out}{err}")
    return r


def edited(before, after):
    """{file: lines added and removed} by a tool, without what it only needs for itself."""
    skip = {".bfa", "bfa.toml", ".gitignore", "_build", "__pycache__", "target", "bin", "obj", "node_modules", "dist"}
    texts = {}
    for side, top in enumerate((before, after)):
        for path in sorted(top.rglob("*")):
            rel = path.relative_to(top)
            if path.is_file() and not skip & set(rel.parts):
                texts.setdefault(str(rel), [[], []])[side] = path.read_text(errors="replace").splitlines()
    out = {}
    for name, (a, b) in texts.items():
        changed = [line for line in difflib.unified_diff(a, b, lineterm="", n=0) if line[0] in "+-"][2:]
        if changed:
            out[name] = [sum(line[0] == "+" for line in changed), sum(line[0] == "-" for line in changed)]
    return out


def times(copies, command, rounds, env):
    """Seconds of every run of the program in each of `copies`, by turns and in random order; they must print the same."""
    taken = {k: [] for k in copies}
    want, order, rng = None, list(copies), random.Random(1)
    for i in range(rounds + 1):
        rng.shuffle(order)
        for k in order:
            start = time.perf_counter()
            p = subprocess.run(command, cwd=copies[k], env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=600)
            spent = time.perf_counter() - start
            if p.returncode:
                raise RuntimeError(f"{k}: {command} failed: {p.stderr.decode(errors='replace')[-500:]}")
            want = p.stdout if want is None else want
            if p.stdout != want:
                raise RuntimeError(f"{k}: the program prints something else than the others")
            if i:       # the first round only warms up
                taken[k].append(spent)
    return taken


def ratio(slow, fast):
    """How many times faster: the median of the rounds' own ratios, with its 95% interval (bootstrap)."""
    r = [a / b for a, b in zip(slow, fast)]
    rng = random.Random(1)
    drawn = sorted(statistics.median(rng.choices(r, k=len(r))) for _ in range(2000))
    return [statistics.median(r), drawn[49], drawn[1949]]


def compare(o, name, env):
    copies = {k: o.work / name / k for k in ("original", *TOOLS)}
    source = (o.examples or o.checkout / "examples") / name
    if name == "zod" and not source.exists():
        source = copies["original"]
        code, out, err = run([o.node, str(o.checkout / "scripts" / "qa" / "zod.mjs"), str(source)], o.checkout, env)
        if code:
            raise RuntimeError(f"fast-anything's Zod project was not made: {out}{err}")
    if name == "ts-workspace":      # as its documentation says; `init` writes the command and the checks into fast.toml
        shutil.copytree(source, copies["original"], symlinks=True)
        source = copies["original"]
        for cmd in (["npm", "install", "--ignore-scripts", "--no-audit", "--no-fund"],
                    [o.node, str(o.checkout / "dist" / "cli.js"), "init", "--script", "bench", "--workspace", "apps/report"]):
            code, out, err = run(cmd, source, env)
            if code:
                raise RuntimeError(f"{cmd} failed: {out}{err}")
    for path in copies.values():
        if path != source:
            shutil.copytree(source, path, symlinks=True)
    result = {"example": name}
    for tool, optimize in zip(TOOLS, (fast_anything, bfa)):
        start = time.perf_counter()
        result[tool] = optimize(o, name, copies[tool], env)
        result[tool]["seconds"] = round(time.perf_counter() - start, 1)
        changed = result[tool]["edited"] = edited(copies["original"], copies[tool])
        if len(changed) > 1 and result[tool].get("how", "").startswith("edit"):     # a bundle, called what its last part is
            result[tool]["how"] = re.sub("^edit(: a cache)?", f"{len(changed)} edits", result[tool]["how"])
        print(f"{name}: {tool} ({result[tool]['seconds']} s): {result[tool]['says']}", file=sys.stderr, flush=True)
    done = {k: v for k, v in copies.items() if k == "original" or result[k]["edited"]}
    e = example_of(copies["original"], name)
    build, command = BUILT.get(name, (e["build"], e["run"]))
    if len(done) > 1:
        for path in done.values():
            code, out, err = run(build, path, env) if build else (0, "", "")
            if code:
                raise RuntimeError(f"{build} failed in {path}: {out}{err}")
        taken = result["times"] = times(done, command, o.rounds, env)
        for tool in TOOLS:
            if tool in done:
                result[tool]["faster"] = ratio(taken["original"], taken[tool])
        if len(done) == 3:
            result["bfa against fast-anything"] = ratio(taken["fast-anything"], taken["bfa"])
    return result


def table(results):
    def cell(r):
        if "faster" in r:
            return f"**{r['faster'][0]:.2f}x** [{r['faster'][1]:.2f}–{r['faster'][2]:.2f}], {r['how']}"
        # Both ask for an edit by hand where they find none themselves.
        return {"needs-input": "nothing", "needs-edit": "nothing"}.get(r["outcome"], r["outcome"])

    lines = ["| Example | Original | fast-anything | BFA | BFA's result against fast-anything's |", "|---|---|---|---|---|"]
    for r in results:
        if "error" in r:
            lines.append(f"| {r['example']} | {r['error'].splitlines()[0]} | | | |")
            continue
        before = f"{1e3 * statistics.median(r['times']['original']):.0f} ms" if "times" in r else ""
        both = r.get("bfa against fast-anything")
        lines.append(f"| {r['example']} | {before} | {cell(r['fast-anything'])} | {cell(r['bfa'])} | "
                     + (f"{both[0]:.2f}x [{both[1]:.2f}–{both[2]:.2f}] |" if both else "|"))
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("checkout", type=Path, help="a built checkout of fast-anything")
    ap.add_argument("example", nargs="*", help=f"of {', '.join(EXAMPLES)}")
    ap.add_argument("--runs", type=int, default=9, help="runs each tool measures its candidates with (default 9)")
    ap.add_argument("--rounds", type=int, default=15, help="rounds of the timing afterwards (default 15)")
    ap.add_argument("--node", default="node", help="the Node that runs fast-anything (default: the one in the PATH)")
    ap.add_argument("--examples", type=Path, help="a folder with these examples in another form")
    ap.add_argument("--bfa", type=Path, default=ROOT / "target" / "release" / "bfa", help="the bfa program")
    ap.add_argument("--work", type=Path, help="folder for the copies and results.json (default: a new one)")
    o = ap.parse_args()
    o.checkout, o.bfa = o.checkout.resolve(), o.bfa.resolve()
    o.examples = o.examples and o.examples.resolve()
    for path in (o.checkout / "dist" / "cli.js", o.examples or o.checkout / "examples", o.bfa):
        if not path.exists():
            ap.error(f"{path} does not exist")
    unknown = [n for n in o.example if n not in EXAMPLES]
    if unknown:
        ap.error(f"no such example: {', '.join(unknown)}")
    o.work = (o.work or Path(tempfile.mkdtemp(prefix="bfa-compare-"))).resolve()
    o.work.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, FAST_ANYTHING_HOME=str(o.work / "home-fast-anything"), BFA_HOME=str(o.work / "home-bfa"))
    results = []
    for name in o.example or EXAMPLES:
        missing = None if shutil.which(EXAMPLES[name][1], path=env["PATH"]) else f"there is no {EXAMPLES[name][1]}"
        if o.examples and not (o.examples / name).exists():
            missing = f"{o.examples} has none"
        if not o.example and missing:
            print(f"{name}: skipped, {missing}", file=sys.stderr)
            continue
        shutil.rmtree(o.work / name, ignore_errors=True)
        try:
            results.append(compare(o, name, env))
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
            results.append({"example": name, "error": str(e)})
        (o.work / "results.json").write_text(json.dumps({
            "machine": f"{platform.system()} {platform.machine()}, {os.cpu_count()} CPUs", "results": results}, indent=1) + "\n")
    print(table(results))
    print(f"\nThe copies and every time: {o.work}", file=sys.stderr)


if __name__ == "__main__":
    main()
