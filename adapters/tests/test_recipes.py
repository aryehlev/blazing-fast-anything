"""The shared recipes (adapters/common/bfa_recipes.py) on programs with functions they must edit and must leave alone.

    python3 adapters/tests/test_recipes.py [language ...] [--show]

Every program in recipes/ has functions whose names begin with ok (an edit is offered) or no (none is), and prints
what they return for values that sets and lists compare differently: NaN, -0, 1 and "1", 1 and 1.0, nil. It is run as
it is and with every edit made, and must print the same. A language whose compiler or interpreter is missing gets its
edits checked, but not run; BFA_TEST_REQUIRE_ALL=1 makes that a failure.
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
sys.path.insert(0, str(HERE.parent / "common"))

import bfa_recipes  # noqa: E402
import bfa_text  # noqa: E402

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
    if lang == "ruby":
        return [["ruby", "-W0", str(path)]] if tool("ruby") else None
    if lang == "go":
        (d / "go.mod").write_text("module shapes\n\ngo 1.21\n")
        return [["go", "vet", "."], ["go", "run", "."]] if tool("go") else None
    if lang == "rust":
        return [["rustc", "--edition", "2021", "-D", "warnings", "-A", "dead_code", "-o", str(d / "shapes"), str(path)],
                [str(d / "shapes")]] if tool("rustc") else None
    if lang == "cpp":
        cxx = tool(os.environ.get("CXX"), "g++", "clang++", "c++")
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
            if os.environ.get("BFA_TEST_REQUIRE_ALL") == "1" and lang != "typescript":
                raise AssertionError(f"no tools to run {lang} programs")
            return None
        for cmd in steps:
            r = subprocess.run(cmd, capture_output=True, cwd=d)
            if r.returncode:
                raise AssertionError(f"{' '.join(cmd)}\n{r.stdout.decode(errors='replace')}{r.stderr.decode(errors='replace')}")
        return re.sub(r" in \S+ on line \d+", "", r.stdout.decode(errors="replace"))


FILES = {"javascript": "shapes.js", "typescript": "shapes.ts", "php": "shapes.php", "go": "shapes.go", "java": "Shapes.java",
         "csharp": "Shapes.cs", "cpp": "shapes.cpp", "rust": "shapes.rs", "ruby": "shapes.rb"}


class Recipes(unittest.TestCase):
    def shapes(self, lang):
        name = FILES[lang]
        src = (HERE / "recipes" / name).read_text(encoding="utf-8")
        t = bfa_text.Text(src, lang)
        wrong, new, offered = [], src, 0
        for qual in [f.qual for f in t.functions]:
            want = re.match(r"(ok|no)(?=[A-Z_])", qual.replace("::", ".").rsplit(".", 1)[-1], re.I)
            text = bfa_text.Text(new, lang)
            f = next(f for f in text.functions if f.qual == qual)
            found = bfa_recipes.find(text, f)
            if found:
                offered += 1
                new = bfa_recipes.apply(text, found)
            if want and bool(found) != (want[1].lower() == "ok"):
                wrong.append(f"{qual}: {found or 'nothing'}")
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
        text = bfa_text.Text(new, lang)
        again = [f.qual for f in text.functions if bfa_recipes.find(text, f)]
        self.assertEqual(again, [])


def add(lang):
    setattr(Recipes, f"test_{lang}", lambda self: self.shapes(lang))


for language in FILES:
    if (HERE / "recipes" / FILES[language]).exists():
        add(language)

if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if a != "--show"]
    unittest.main(argv=[sys.argv[0], *(f"Recipes.test_{a}" if a in FILES else a for a in args)], verbosity=2)
