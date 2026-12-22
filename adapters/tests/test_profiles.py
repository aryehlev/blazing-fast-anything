#!/usr/bin/env python3
"""Every pack's profiler on a program whose times are known.

    python3 adapters/tests/test_profiles.py [language ...] [--show]

Each program spins on the clock: for 480 ms in `slow`, a function of its entry file that does its work in a function
literal where the language has them; for 240 ms in `medium`, a function of a library; and for 120 ms in `add`, a
method. Some work only when they are started as the workload says: with an argument, as the main program. The profile must
name the three with the file and the line they are written in, and with about these shares of the program, in one of three
tries: a profile counts the time a program has the processor, and on a busy machine others take some of it. Then the pack
is asked for the arguments of all three and of a function that does not exist: what it cannot capture has no samples, and
a function of the library has those it was called with.

Four more programs in JavaScript spend their time in functions that V8 inlines into their callers, and counts for them.

A language whose tools are missing is skipped; with BFA_REQUIRE_TOOLS set, as in CI, it fails.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_packs import Adapter, Declined, Failure, cc, read, run, write  # noqa: E402

SHOW = "--show" in sys.argv
TIMES = {"slow": 480, "medium": 240, "add": 120}

PYTHON = {"main.py": '''
import time
from lib import medium

class Box:
    def add(self, ms):  # @add
        end = time.perf_counter() + ms / 1000
        while time.perf_counter() < end:
            pass
        return ms

def each(n, f):
    for i in range(n):
        f(i)

def slow(ms):  # @slow
    def one(_):
        end = time.perf_counter() + ms / 1000
        while time.perf_counter() < end:
            pass
    each(4, one)

if __name__ == "__main__":
    slow(120)
    for _ in range(4):
        medium(60, 2.5)
    Box().add(120)
''', "lib.py": '''
import time

def medium(ms: int, x: float) -> float:  # @medium
    end = time.perf_counter() + ms / 1000
    while time.perf_counter() < end:
        pass
    return x
'''}

RUBY = {"Gemfile": "", "main.rb": '''
require_relative "lib"

class Box
  def add(ms) # @add
    spin(ms)
  end
  eval "def spin(ms) = (t = Time.now + ms / 1000.0; nil while Time.now < t)"
end

def slow(ms) # @slow
  4.times do
    stop = Process.clock_gettime(Process::CLOCK_MONOTONIC) + ms / 1000.0
    nil while Process.clock_gettime(Process::CLOCK_MONOTONIC) < stop
  end
end

# As test frameworks do: the work is done when the program ends.
at_exit { Box.new.add(DATA.read.to_i) }

if $PROGRAM_NAME == __FILE__
  slow(Integer(ARGV.fetch(0)))
  Fiber.new { 2.times { Lib.medium(60, 2.5) } }.resume
  Thread.new { 2.times { Lib.medium(60, 2.5) } }.join
  exit
end
__END__
120
''', "lib.rb": '''
module Lib
  # @param ms [Integer]
  # @param x [Float]
  # @return [Float]
  def self.medium(ms, x) # @medium
    stop = Process.clock_gettime(Process::CLOCK_MONOTONIC) + ms / 1000.0
    nil while Process.clock_gettime(Process::CLOCK_MONOTONIC) < stop
    x
  end
end
'''}

LUA = {"main.lua": '''
local lib = require("lib")

local Box = {}
Box.__index = Box
function Box:add(ms) -- @add
  local stop = os.clock() + ms / 1000
  while os.clock() < stop do end
end

local function each(n, f)
  for i = 1, n do f(i) end
end

local function slow(ms) -- @slow
  each(4, function()
    local stop = os.clock() + ms / 1000
    while os.clock() < stop do end
  end)
end

-- As modules do that are also programs: nothing is above the main chunk of a program.
if not pcall(debug.getlocal, 4, 1) then
  assert(arg[0] == "main.lua")
  slow(tonumber(...))
  local two = coroutine.wrap(function()
    for _ = 1, 2 do lib.medium(60, 2.5) end
    coroutine.yield()
    lib.medium(60, 2.5)
  end)
  two()
  two()
  coroutine.resume(coroutine.create(lib.medium), 60, 2.5)
  setmetatable({}, Box):add(120)
  os.exit(true)
end
''', "lib.lua": '''
local M = {}

---@param ms integer
---@param x number
---@return number
function M.medium(ms, x) -- @medium
  local stop = os.clock() + ms / 1000
  while os.clock() < stop do end
  return x
end

return M
'''}

R_LIB = '''
medium <- function(ms, x) { # @medium
  stopifnot(is.double(ms), length(ms) == 1L, is.double(x), length(x) == 1L)
  stop <- proc.time()[["elapsed"]] + ms / 1000
  while (proc.time()[["elapsed"]] < stop) ms <- ms + 1
  x
}

LIMIT <- 3
some <- function(a, b, n = LIMIT) if (missing(b)) a else b + n
'''

R = {"main.R": '''
rm(list = ls())
source("lib.R")

slow <- function(ms) { # @slow
  for (one in list(1, 2, 3, 4)) (function(i) {
    stop <- proc.time()[["elapsed"]] + ms / 1000
    while (proc.time()[["elapsed"]] < stop) i <- i + 1
  })(one)
}

add <- function(box, ms) { # @add
  stop <- proc.time()[["elapsed"]] + ms / 1000
  while (proc.time()[["elapsed"]] < stop) box$n <- 1
  box
}

if (sys.nframe() == 0) {
  ms <- as.numeric(commandArgs(trailingOnly = TRUE)[1])
  stopifnot(some(1) == 1, some(1, 2) == 5)
  invisible(lapply(ms, slow))
  invisible(vapply(rep(ms / 2, 4), medium, 0, x = 2.5))
  add(list(n = 0), ms)$n
  quit(save = "no")
}
''', "lib.R": R_LIB}

# Asks what there is before it loads the library.
R_ASKS = {"main.R": R["main.R"].replace("rm(list = ls())\nsource", 'if (!exists("medium")) source'), "lib.R": R_LIB}

JS_MAIN = '''
class Box {
  add(ms) { // @add
    const stop = performance.now() + ms;
    while (performance.now() < stop);
    return ms;
  }
}

const each = (n, f) => { for (let i = 0; i < n; i++) f(i); };

function slow(ms) { // @slow
  each(4, () => {
    const stop = performance.now() + ms;
    while (performance.now() < stop);
  });
}

slow(120);
for (let i = 0; i < 4; i++) medium(60, 2.5);
new Box().add(120);
'''
JS_LIB = '''
/**
 * @param {number} ms
 * @param {number} x
 * @returns {number}
 */
function medium(ms, x) { // @medium
  const stop = performance.now() + ms;
  while (performance.now() < stop);
  return x;
}
'''
# The JavaScript, C and C++ packs capture the calls of functions that they can translate only.
JS_HALF = '''
/**
 * @param {number} x
 * @param {number} y
 * @returns {number}
 */
function half(x, y) {
  return x * y / 2;
}
'''
JAVASCRIPT = {"main.js": 'const { medium, half } = require("./lib");\n' + JS_MAIN + "half(1, 2.5);\n",
              "lib.js": JS_LIB + JS_HALF + "module.exports = { medium, half };\n"}
MODULES = {"main.mjs": 'import { medium } from "./lib.mjs";\n' + JS_MAIN, "lib.mjs": JS_LIB + "export { medium };\n"}
TS_MAIN = 'import { medium } from "./lib.ts";\n' + JS_MAIN.replace("(ms)", "(ms: number)").replace(
    "(n, f)", "(n: number, f: (i: number) => void)")
TS_LIB = JS_LIB.replace("(ms, x)", "(ms: number, x: number): number") + "export { medium };\n"
TYPESCRIPT = {"main.ts": TS_MAIN, "lib.ts": TS_LIB, "package.json": '{"type": "module"}\n'}


def vlq(n):
    digits, out = (-n << 1 | 1) if n < 0 else n << 1, ""
    while True:
        digit = digits & 31
        digits >>= 5
        out += "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"[digit | (32 if digits else 0)]
        if not digits:
            return out


# {name: (files, the script, {function: what it must have of the time by itself, and with what it calls: (least, most)})}
VEC = """
exports.dist = function dist(a, b) {
  let s = 0;
  for (let i = 0; i < a.length; i++) {
    const d = a[i] - b[i];
    s += d * d;
  }
  return Math.sqrt(s);
};
"""
VEC_MAIN = """const { dist } = require("./lib");
function main() {
  const p = Array.from({ length: 1800 }, (_, i) => Float64Array.from({ length: 60 }, (_, k) => (i * k) % 17));
  let best = 0;
  for (let i = 0; i < p.length; i++)
    for (let j = 0; j < p.length; j++) {
      best = Math.max(best, dist(p[i], p[j]));
    }
  console.log(best);
}
main();
"""
INLINED = {
    "on the same lines as its caller": ({"lib.js": VEC, "main.js": VEC_MAIN}, "main.js",
                                        {"dist": ((0.4, 1), (0.4, 1)), "main": ((0, 0.25), (0.5, 1))}),
    "of a package": ({"node_modules/vec/index.js": VEC, "main.js": VEC_MAIN.replace("./lib", "vec")}, "main.js",
                     {"main": ((0, 0.25), (0.5, 1))}),
    "that only calls a built-in method": ({"lib.js": """
const KNOWN = Array.from({ length: 60 }, (_, i) => `code-${i * 7}`);
function isKnown(code) {
  return KNOWN.includes(code);
}
function count(codes) {
  let n = 0;
  for (const c of codes) if (isKnown(c)) n++;
  return n;
}
module.exports = { isKnown, count };
""", "main.js": """const { count } = require("./lib");
const codes = Array.from({ length: 1000 }, (_, i) => `code-${i}`);
function main() {
  let n = 0;
  for (let k = 0; k < 3000; k++) n += count(codes);
  console.log(n);
}
main();
"""}, "main.js", {"isKnown": ((0.5, 1), (0.5, 1)), "count": ((0, 0.2), (0.5, 1)), "main": ((0, 0.2), (0.5, 1))}),
    "that calls a built-in method in a loop": ({"lib.mjs": """
export function distinct(values) {
  const kept = [];
  for (const v of values) if (!kept.includes(v)) kept.push(v);
  return kept;
}
export function report(rows) {
  let n = 0;
  for (const row of rows) n += distinct(row).length;
  return n;
}
""", "main.mjs": """import { report } from "./lib.mjs";
const rows = Array.from({ length: 3000 }, (_, i) => Array.from({ length: 80 }, (_, k) => (i * k * 7) % 61));
let n = 0;
for (let k = 0; k < 45; k++) n += report(rows);
console.log(n);
"""}, "main.mjs", {"distinct": ((0.4, 1), (0.4, 1)), "report": ((0, 0.2), (0.4, 1))}),
}


def compiled(source, name):
    """What a compiler would write for `source`, a script without types: its lines, two lines further down, and the
    map that says so."""
    lines = source.split("\n")
    maps = ";;" + ";".join(vlq(0) + vlq(0) + vlq(1 if k else 0) + vlq(0) for k in range(len(lines)))
    return ('"use strict";\n// generated\n' + source + f"\n//# sourceMappingURL={name}.js.map\n",
            json.dumps({"version": 3, "file": f"{name}.js", "sourceRoot": "", "sources": [f"../src/{name}.ts"], "names": [],
                        "mappings": maps}))


MAPPED = {"src/main.ts": TS_MAIN, "src/lib.ts": TS_LIB}
MAPPED["dist/main.js"], MAPPED["dist/main.js.map"] = compiled(JAVASCRIPT["main.js"], "main")
MAPPED["dist/lib.js"], MAPPED["dist/lib.js.map"] = compiled(JAVASCRIPT["lib.js"], "lib")

PHP = {"main.php": '''#!/usr/bin/env php
<?php
require __DIR__ . "/lib.php";

final class Box
{
    public function add(int $ms): int // @add
    {
        $stop = hrtime(true) + $ms * 1000000;
        while (hrtime(true) < $stop);
        return $ms;
    }
}

function slow(int $ms): void // @slow
{
    array_map(function ($i) use ($ms) {
        $stop = hrtime(true) + $ms * 1000000;
        while (hrtime(true) < $stop);
        return $i;
    }, [1, 2, 3, 4]);
}

slow(120);
for ($i = 0; $i < 4; $i++) medium(60, 2.5);
(new Box())->add(120);
''', "lib.php": '''<?php
function medium(int $ms, float $x): float // @medium
{
    $stop = hrtime(true) + $ms * 1000000;
    while (hrtime(true) < $stop);
    return $x;
}
'''}

GO = {"go.mod": "module example.com/times\n\ngo 1.21\n", "main.go": '''package main

import (
	"time"

	"example.com/times/lib"
)

type box struct{ n int }

func (b *box) add(ms int) { // @add
	for stop := time.Now().Add(time.Duration(ms) * time.Millisecond); time.Now().Before(stop); {
		b.n++
	}
}

func each(n int, f func(int)) {
	for i := 0; i < n; i++ {
		f(i)
	}
}

func slow(ms int) { // @slow
	each(4, func(int) {
		for stop := time.Now().Add(time.Duration(ms) * time.Millisecond); time.Now().Before(stop); {
		}
	})
}

func main() {
	slow(120)
	for i := 0; i < 4; i++ {
		lib.Medium(60, 2.5)
	}
	(&box{}).add(120)
}
''', "lib/lib.go": '''package lib

import "time"

func Medium(ms int, x float64) float64 { // @medium
	for stop := time.Now().Add(time.Duration(ms) * time.Millisecond); time.Now().Before(stop); {
	}
	return x
}
'''}

# Work between the looks at the clock: Java's sampler does not see a thread that is in System.nanoTime.
JAVA_WORK = "for (int k = 0; k < 5000; k++) n = n * 31 + k;"
JAVA = {"src/Main.java": '''
import java.util.stream.IntStream;

public class Main {
    static class Box {
        long n;
        void add(int ms) { // @add
            for (long stop = System.nanoTime() + ms * 1000000L; System.nanoTime() < stop; ) {
                WORK
            }
        }
    }

    static long total;

    static void slow(int ms) { // @slow
        IntStream.range(0, 4).forEach(i -> {
            long n = i;
            for (long stop = System.nanoTime() + ms * 1000000L; System.nanoTime() < stop; ) {
                WORK
            }
            total += n;
        });
    }

    public static void main(String[] args) {
        slow(120);
        for (int i = 0; i < 4; i++) Lib.medium(60, 2.5);
        Box box = new Box();
        box.add(120);
        if (box.n + total + Lib.total == 42) System.out.println();
    }
}
'''.replace("WORK", JAVA_WORK), "src/Lib.java": '''
public class Lib {
    static long total;

    static double medium(int ms, double x) { // @medium
        long n = ms;
        for (long stop = System.nanoTime() + ms * 1000000L; System.nanoTime() < stop; ) {
            WORK
        }
        total += n;
        return x;
    }
}
'''.replace("WORK", JAVA_WORK)}

CSHARP = {"times.csproj": '''<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><OutputType>Exe</OutputType>
<TargetFramework>net8.0</TargetFramework><RollForward>Major</RollForward><Nullable>enable</Nullable>
<ImplicitUsings>enable</ImplicitUsings></PropertyGroup></Project>
''', "Program.cs": '''
using System.Diagnostics;

class Box
{
    long n;
    public void Add(int ms) // @add
    {
        for (var t = Stopwatch.StartNew(); t.ElapsedMilliseconds < ms;) n++;
    }
}

static class Program
{
    static void Slow(int ms) // @slow
    {
        Array.ForEach(new[] { 1, 2, 3, 4 }, i =>
        {
            for (var t = Stopwatch.StartNew(); t.ElapsedMilliseconds < ms;) { }
        });
    }

    static void Main()
    {
        Slow(120);
        for (int i = 0; i < 4; i++) Lib.Medium(60, 2.5);
        new Box().Add(120);
    }
}
''', "Lib.cs": '''
using System.Diagnostics;

public static class Lib
{
    public static double Medium(int ms, double x) // @medium
    {
        for (var t = Stopwatch.StartNew(); t.ElapsedMilliseconds < ms;) { }
        return x;
    }
}
'''}

C_CLOCK = '''
static double now(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return t.tv_sec * 1e3 + t.tv_nsec / 1e6;
}
'''
C = {"main.c": '#define _POSIX_C_SOURCE 200809L\n#include <time.h>\n#include "lib.h"\n' + C_CLOCK + '''
static void slow(int ms) { // @slow
    for (int i = 0; i < 4; i++)
        for (double stop = now() + ms; now() < stop;) { }
}

static void add(long *box, int ms) { // @add
    for (double stop = now() + ms; now() < stop;) ++*box;
}

int main(void) {
    long box = 0;
    slow(120);
    for (int i = 0; i < 4; i++) medium(60, 2.5);
    add(&box, 120);
    return box < 0 || half(1, 2.5) < 1;
}
''', "lib.h": "double medium(int ms, double x);\ndouble half(double x, double y);\n",
     "lib.c": '#define _POSIX_C_SOURCE 200809L\n#include <time.h>\n#include "lib.h"\n' + C_CLOCK + '''
double medium(int ms, double x) { // @medium
    for (double stop = now() + ms; now() < stop;) { }
    return x;
}

double half(double x, double y) {
    return x * y / 2;
}
'''}

CPP = {"main.cpp": '''#include <chrono>
#include "lib.hpp"

using Clock = std::chrono::steady_clock;

struct Box {
    long n = 0;
    void add(int ms) { // @add
        for (auto stop = Clock::now() + std::chrono::milliseconds(ms); Clock::now() < stop;) n++;
    }
};

template <class F> void each(int n, F f) {
    for (int i = 0; i < n; i++) f(i);
}

static void slow(int ms) { // @slow
    each(4, [&](int) {
        for (auto stop = Clock::now() + std::chrono::milliseconds(ms); Clock::now() < stop;) { }
    });
}

int main() {
    Box box;
    slow(120);
    for (int i = 0; i < 4; i++) medium(60, 2.5);
    box.add(120);
    return box.n < 0 || half(1, 2.5) < 1;
}
''', "lib.hpp": "double medium(int ms, double x);\ndouble half(double x, double y);\n", "lib.cpp": '''#include <chrono>
#include "lib.hpp"

double medium(int ms, double x) { // @medium
    using Clock = std::chrono::steady_clock;
    for (auto stop = Clock::now() + std::chrono::milliseconds(ms); Clock::now() < stop;) { }
    return x;
}

double half(double x, double y) {
    return x * y / 2;
}
'''}

# Functions of a Rust program's own crate (src/main.rs) are not measured: these are its library's.
RUST = {"Cargo.toml": '''[package]
name = "times"
version = "0.1.0"
edition = "2021"
publish = false

[workspace]
''', "src/main.rs": '''use std::time::{Duration, Instant};

struct Counter<T> {
    n: T,
}

impl<T: Copy + Into<i64>> Counter<T> {
    fn add(&self, ms: i64) -> i64 { // @add
        let t = Instant::now();
        while t.elapsed() < Duration::from_millis(ms as u64) {}
        self.n.into()
    }
}

fn slow(ms: i64) { // @slow
    (0..4).for_each(|_| {
        let t = Instant::now();
        while t.elapsed() < Duration::from_millis(ms as u64) {}
    });
}

fn main() {
    slow(120);
    for _ in 0..4 {
        times::lib2::medium(60, 2.5);
    }
    let sum = Counter { n: 1i32 }.add(120);
    std::process::exit((sum != 1) as i32);
}
''', "src/lib.rs": '''pub mod lib2;
''', "src/lib2.rs": '''use std::time::{Duration, Instant};

pub fn medium(ms: i64, x: f64) -> f64 { // @medium
    let t = Instant::now();
    while t.elapsed() < Duration::from_millis(ms as u64) {}
    x
}
'''}

# The same program without Cargo.
RUSTC = {"main.rs": RUST["src/main.rs"].replace("use std", "mod lib2;\nuse std", 1).replace("times::", ""),
         "lib2.rs": RUST["src/lib2.rs"]}


def version(*cmd):
    try:
        return tuple(int(x) for x in subprocess.run(cmd, capture_output=True, text=True).stdout.strip().lstrip("v").split(".")[:2])
    except (OSError, ValueError):
        return (0, 0)


def cases():
    """[(name, language, files, workload's command, build command, what must be on PATH, the name or id of a
    function of two arguments whose calls are captured)]"""
    c, cxx = cc(), cc("CXX", "c++")
    lua = next((x for x in ("lua", "lua5.4") if shutil.which(x)), "lua")
    out = [
        ("python", "python", PYTHON, ["python3", "main.py"], [], "python3", "medium"),
        ("ruby", "ruby", RUBY, ["ruby", "main.rb", "120"], [], "ruby", "medium"),
        ("ruby, bundle exec", "ruby", RUBY, ["bundle", "exec", "ruby", "main.rb", "120"], [], "bundle", "medium"),
        ("lua", "lua", LUA, [lua, "main.lua", "120"], [], lua, "medium"),
        ("r", "r", R, ["Rscript", "main.R", "120"], [], "Rscript", "medium"),
        ("r, vanilla", "r", R_ASKS, ["Rscript", "--vanilla", "main.R", "120"], [], "Rscript", "medium"),
        ("javascript", "javascript", JAVASCRIPT, ["node", "main.js"], [], "node", "lib.half"),
        ("javascript, modules", "javascript", MODULES, ["node", "main.mjs"], [], "node", None),
        ("javascript, compiled", "javascript", MAPPED, ["node", "dist/main.js"], [], "node", None),
        ("php", "php", PHP, ["php", "main.php"], [], "php", "medium"),
        ("go", "go", GO, ["go", "run", "."], [], "go", None),
        ("go, built before", "go", GO, ["./bin/times"], ["go", "build", "-o", "bin/", "."], "go", None),
        ("java", "java", JAVA, ["java", "-cp", "out", "Main"],
         ["javac", "-g", "-d", "out", "src/Main.java", "src/Lib.java"], "javac", "medium"),
        ("csharp", "csharp", CSHARP, ["dotnet", "run", "-c", "Release"], [], "dotnet", "medium"),
        ("c", "c", C, ["./times"], [*c, "-O2", "main.c", "lib.c", "-o", "times"], "clang", "lib.half"),
        ("cpp", "cpp", CPP, ["./times"], [*cxx, "-O2", "-std=c++17", "main.cpp", "lib.cpp", "-o", "times"], "clang", "lib.half"),
        ("rust", "rust", RUST, ["cargo", "run", "--release", "--quiet"], [], "cargo", "medium"),
        ("rust, built before", "rust", RUST, ["target/release/times"], ["cargo", "build", "--release"], "cargo", "medium"),
        ("rust, without cargo", "rust", RUSTC, ["./times"], ["rustc", "-O", "main.rs", "-o", "times"], "rustc", None),
    ]
    if version("node", "--version") >= (22, 18):
        out.insert(6, ("typescript", "javascript", TYPESCRIPT, ["node", "main.ts"], [], "node", None))
    return out


def check(lang, files, argv, build, captured, work):
    root = os.path.join(work, "project")
    where = {}
    for path, text in files.items():
        write(os.path.join(root, path), text)
        for k, line in enumerate(text.split("\n"), 1):
            mark = re.search(r"[/#-] @(\w+)$", line)
            if mark and not path.startswith("dist/"):
                where[mark[1]] = (path, k)
    if lang == "java":      # its workload runs as the build command leaves it
        run(build, root, "the build")
    a = Adapter(lang, root, os.path.join(work, "state"))
    try:
        if lang == "python":
            what = {"script": argv[1], "args": []}
        else:
            what = {"run": argv, **({"build": build} if build else {})}
        for left in (2, 1, 0):
            r = a.call("profile", **what)
            rows = {(f["file"], f["line"]): f for f in r["functions"]}
            errors, ids = [], {}
            if SHOW:
                for f in r["functions"]:
                    print("    ", f["function"], f'{f["file"]}:{f["line"]}', "self %.3f total %.3f" % (f["self"], f["total"]),
                          "%.0f %%" % (100 * f["cum_frac"]), "portable" if f.get("portable") else "")
            for name, at in where.items():
                f = rows.get(at)
                if f is None:
                    errors.append(f"{name} at {at[0]}:{at[1]} is not in the profile: {sorted(rows)}")
                    continue
                ids[name] = f["function"]
                share = f["cum_frac"] * sum(TIMES.values()) / TIMES[name]
                if not 0.5 <= share <= 1.35:
                    errors.append(f"{name} took {TIMES[name]} of {sum(TIMES.values())} ms, and has {100 * f['cum_frac']:.0f} %"
                                  " in the profile")
            if not errors or not left:
                break
            print(f"     {lang}: again, as {'; '.join(errors)[:300]}")
        if captured and not errors:
            captured = ids.get(captured, captured)
            what["functions"] = sorted({*ids.values(), captured, "no.such"})
            try:
                got = a.call("capture", **what)
                cases = got["samples"].get(captured) or []
                if SHOW:
                    print("     captured", {k: len(v) for k, v in got["samples"].items()}, cases[:1])
                if not cases or any(len(case) != 2 for case in cases):
                    errors.append(f"{captured} was called with two arguments; captured: {json.dumps(got)[:600]}")
            except Declined as e:
                errors.append(f"capture failed: {e}")
        return errors
    finally:
        a.close()


def check_inlined(files, script, expected, work):
    root = os.path.join(work, "project")
    for path, text in files.items():
        write(os.path.join(root, path), text)
    a = Adapter("javascript", root, os.path.join(work, "state"))
    try:
        for left in (2, 1, 0):
            rows = {f["name"].rsplit(".", 1)[-1]: f for f in a.call("profile", run=["node", script])["functions"]}
            if SHOW:
                print("    ", ", ".join(f"{k}: self {f['self_frac']:.0%}, total {f['cum_frac']:.0%}" for k, f in rows.items()))
            errors = []
            for name, limits in expected.items():
                f = rows.get(name, {"self_frac": 0, "cum_frac": 0})
                for what, share, (least, most) in zip(("by itself", "with what it calls"), (f["self_frac"], f["cum_frac"]), limits):
                    if not least <= share <= most:
                        errors.append(f"{name} has {share:.0%} of the time {what}, not {least:.0%} to {most:.0%}")
            if not errors or not left:
                return errors
            print(f"     again, as {'; '.join(errors)}")
    finally:
        a.close()


def main():
    wanted = [x for x in sys.argv[1:] if not x.startswith("-")]
    ok = True
    for name, lang, files, argv, build, tool, captured in cases():
        if wanted and lang not in wanted:
            continue
        if not shutil.which(tool):
            print(f"{name}: skipped, no {tool}", flush=True)
            ok = ok and not os.environ.get("BFA_REQUIRE_TOOLS")
            continue
        base = None
        if lang == "csharp":
            base = os.path.join(os.path.expanduser("~"), ".cache")
            os.makedirs(base, exist_ok=True)
        t0 = time.time()
        with tempfile.TemporaryDirectory(prefix="bfa-times-", dir=base) as work:
            try:
                errors = check(lang, files, argv, build, captured, work)
            except (Failure, subprocess.TimeoutExpired) as e:
                errors = [str(e)]
            except Exception:
                errors = [traceback.format_exc()]
        ok = told(name, errors, t0) and ok
    if (not wanted or "javascript" in wanted) and shutil.which("node"):
        for name, (files, script, expected) in INLINED.items():
            t0 = time.time()
            with tempfile.TemporaryDirectory(prefix="bfa-times-") as work:
                try:
                    errors = check_inlined(files, script, expected, work)
                except Exception:
                    errors = [traceback.format_exc()]
            ok = told(f"javascript, an inlined function {name}", errors, t0) and ok
    sys.exit(0 if ok else 1)


def told(name, errors, t0):
    print(f"{name}: {'FAILED' if errors else 'ok'} ({time.time() - t0:.0f} s)", flush=True)
    for e in errors:
        print("   ", e.replace("\n", "\n    ")[:3000], flush=True)
    return not errors


if __name__ == "__main__":
    main()
