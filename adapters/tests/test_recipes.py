"""Edits in a language's own code (adapters/common/bfa_edits.py) on programs with functions that the recipes must edit
and must leave alone.

    python3 adapters/tests/test_recipes.py [language ...] [--show]

Every program in recipes/ has functions whose names begin with ok (an edit is offered) or no (none is), and prints
what they return for values that sets and lists compare differently: NaN, -0, 1 and "1", 1 and 1.0, nil. It is run as
it is and with every edit made, and must print the same. Where a set can answer and keep a value in one step, names with
once and twice say whether the edit must do so. Each function is also taken out of its file and put back,
which must change nothing, and gets bugs planted, which must change this function only. A language whose compiler or
interpreter is missing gets its edits checked, but not run; with BFA_REQUIRE_TOOLS set, as in CI, that is a failure.
"""

import difflib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent / "common"), str(HERE.parent / "python")]

import bfa_edits  # noqa: E402
import bfa_pyedits  # noqa: E402

SHOW = "--show" in sys.argv


def node_runs_types():
    try:
        v = subprocess.run(["node", "--version"], capture_output=True, text=True).stdout.strip().lstrip("v").split(".")
        return (int(v[0]), int(v[1])) >= (22, 18)
    except (OSError, ValueError, IndexError):
        return False


def tool(*names):
    return next((n for n in names if n and shutil.which(n)), None)


CSPROJ = """<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><OutputType>Exe</OutputType><TargetFramework>net8.0</TargetFramework>
<RollForward>Major</RollForward><ImplicitUsings>enable</ImplicitUsings><Nullable>enable</Nullable></PropertyGroup></Project>"""


def commands(lang, path):
    """The commands that build and run the program at `path`, or None without the tools for it."""
    d = path.parent
    if lang == "javascript":
        return [["node", str(path)]] if tool("node") else None
    if lang == "typescript":
        return [["node", str(path)]] if node_runs_types() else None
    if lang == "php":
        return [["php", "-d", "error_reporting=-1", "-d", "display_errors=1", str(path)]] if tool("php") else None
    if lang == "python":
        return [[sys.executable, str(path)]]
    if lang == "ruby":
        return [["ruby", "-W0", str(path)]] if tool("ruby") else None
    if lang == "go":
        (d / "go.mod").write_text("module shapes\n\ngo 1.21\n")
        return [["go", "vet", "."], ["go", "run", "."]] if tool("go") else None
    if lang == "rust":
        return [["rustc", "--edition", "2021", "-D", "warnings", "-A", "dead_code", "-o", str(d / "shapes"), str(path)],
                [str(d / "shapes")]] if tool("rustc") else None
    if lang == "cpp":
        cxx = tool(os.environ.get("CXX"), "c++", "clang++", "g++")
        return [[cxx, "-std=c++17", "-Wall", "-Wextra", "-Werror", "-o", str(d / "shapes"), str(path)], [str(d / "shapes")]] if cxx else None
    if lang == "java":
        return [["javac", "-Xlint:all", "-Werror", "-d", str(d), str(path)], ["java", "-cp", str(d), "Shapes"]] if tool("javac") else None
    if lang == "csharp":
        (d / "shapes.csproj").write_text(CSPROJ)
        return [["dotnet", "run", "-c", "Release", "--project", str(d / "shapes.csproj")]] if tool("dotnet") else None


def run(lang, name, src):
    """What the program prints, or None if it can't be run here."""
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / name
        path.write_text(src, encoding="utf-8")
        steps = commands(lang, path)
        if steps is None:
            if os.environ.get("BFA_REQUIRE_TOOLS") and lang != "typescript":
                raise AssertionError(f"no tools to run {lang} programs")
            return None
        for cmd in steps:
            r = subprocess.run(cmd, capture_output=True, cwd=d)
            if r.returncode:
                raise AssertionError(f"{' '.join(cmd)}\n{r.stdout.decode(errors='replace')}{r.stderr.decode(errors='replace')}")
        return re.sub(r" in \S+ on line \d+", "", r.stdout.decode(errors="replace"))


FILES = {"javascript": "shapes.js", "typescript": "shapes.ts", "php": "shapes.php", "go": "shapes.go", "java": "Shapes.java",
         "csharp": "Shapes.cs", "cpp": "shapes.cpp", "rust": "shapes.rs", "ruby": "shapes.rb", "python": "shapes.py"}


# A condition that adds to the set.
AT_ONCE = {"java": r"if \(.*Set\.add\(", "csharp": r"if \(.*Set\.Add\(", "cpp": r"if \(.*_set\.insert\(", "rust": r"if .*_set\.insert\("}


def source(src, lang):
    return bfa_pyedits.PySource(src) if lang == "python" else bfa_edits.Source(src, lang)


def one(t, f):
    """The function `f` of another version of its file."""
    return next(g for g in t.functions if (g.qual, g.nth) == (f.qual, f.nth))


class Recipes(unittest.TestCase):
    def shapes(self, lang):
        name = FILES[lang]
        src = (HERE / "recipes" / name).read_text(encoding="utf-8")
        t = source(src, lang)
        wrong, new, offered = [], src, 0
        for f in t.functions:
            want = re.match(r"(ok|no)(?=[A-Z_])", f.qual.replace("::", ".").rsplit(".", 1)[-1], re.I)
            text = source(new, lang)
            g = one(text, f)
            found = text.recipes(g)
            if found:
                offered += 1
                edited = text.applied(found)
                after = source(edited, lang)
                self.only(text, g, after, "the recipe")
                new = edited
                steps = re.match(r"ok_?(once|twice)", f.qual.replace("::", ".").rsplit(".", 1)[-1], re.I)
                if steps:
                    self.assertEqual(bool(re.search(AT_ONCE[lang], after.source_of(one(after, g)))), steps[1].lower() == "once", f.qual)
            if want and bool(found) != (want[1].lower() == "ok"):
                wrong.append(f"{f.qual}: {found or 'nothing'}")
            try:
                self.assertEqual(t.replaced(f, t.source_of(f)), src, f"{f.qual} taken out and put back")
            except bfa_edits.Unreadable as e:
                self.assertIn("shares a line with other code", str(e))
                self.assertIn(t.source_of(f).strip(), src)
                self.assertFalse(found, f"{f.qual} cannot be put back")
            mutants = t.mutants(f, 4, 1)
            self.assertTrue(mutants or not found, f"no bug can be planted in {f.qual}")
            for m in mutants:
                self.assertTrue(t.first_line(f) <= m["line"] <= t.last_line(f), f"{f.qual}: {m['line']}")
                self.only(t, f, source(m["text"], lang), m["description"])
        if SHOW:
            sys.stdout.writelines(difflib.unified_diff(src.splitlines(True), new.splitlines(True), name, name, n=1))
        self.assertEqual(wrong, [], "\n".join(wrong))
        self.assertGreater(offered, 5)
        before = run(lang, name, src)
        if before is None:
            self.skipTest(f"no tools to run {lang} programs")
        self.assertGreater(len(before), 100)
        after = run(lang, name, new)
        self.assertEqual(before, after, "".join(difflib.unified_diff(before.splitlines(True), after.splitlines(True), "before", "after", n=0)))
        # Edited once, nothing is left to do.
        text = source(new, lang)
        self.assertEqual([f.qual for f in text.functions if text.recipes(f)], [])

    def only(self, old, f, new, what):
        """That two versions of a file differ in one function, or in what is inside of it."""
        d = old.diff(new)
        for k in d["changed"]:
            self.assertIn((f.qual, f.nth), [k, *d["around"][k]], f"{what} in {f.qual} changed {k}")
        self.assertTrue(d["changed"], f"{what} in {f.qual} changed nothing")
        self.assertEqual((d["added"], d["removed"], d["module_changed"]), ([], [], False), f"{what} in {f.qual}")


def add(lang):
    setattr(Recipes, f"test_{lang}", lambda self: self.shapes(lang))


for language in FILES:
    if (HERE / "recipes" / FILES[language]).exists():
        add(language)

if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if a != "--show"]
    unittest.main(argv=[sys.argv[0], *(f"Recipes.test_{a}" if a in FILES else a for a in args)], verbosity=2)
