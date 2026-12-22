#!/usr/bin/env python3
"""Every pack's profiler on a program whose times are known.

    python3 adapters/tests/test_profiles.py [language ...] [--show]

Each program spins on the clock: for 480 ms in `slow`, a function of its entry file that does its work in a function
literal where the language has them; for 240 ms in `medium`, a function of a library; and for 120 ms in `add`, a
method that then ends the program. Some work only when they are started as the workload says: with an argument, as the
main program. The profile must
name the three with the file and the line they are written in, and with about these shares of the program, in one of five
tries: a profile counts the time a program has the processor, and on a busy machine others take some of it. Then the pack
is asked for the arguments of all three and of a function that does not exist: what it cannot capture has no samples, and
a function of the library has those it was called with.

Four more programs in JavaScript spend their time in functions that V8 inlines into their callers, and counts for them.

A profiler that stops at every call takes longer than a small function does, and one that counts instructions does not see
that one of them can be a call of a C function. Programs in the languages that have such a profiler spend a part of their
time in `busy`, which calls a tiny function very often (in Lua, a slow C function), and the rest in `hot`, a loop. With
the argument `times` they say how long both took without a profiler, and the profile must agree. Where a compiler puts
small functions into their callers, a second program has several of them: two that call each other, one that calls
another, and one that seldom takes long.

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

from test_packs import PACKS, Adapter, Declined, Failure, cc, read, run, write  # noqa: E402

sys.path.insert(0, os.path.join(PACKS, "common"))

import bfa_profile  # noqa: E402

SHOW = "--show" in sys.argv
TIMES = {"slow": 480, "medium": 240, "add": 120}
PAUSES = (1, 3, 9, 27, None)        # seconds before the next try: what kept the machine busy may be over then

PYTHON = {"main.py": '''
import sys
import time
from lib import medium

class Box:
    def add(self, ms):  # @add
        end = time.perf_counter() + ms / 1000
        while time.perf_counter() < end:
            for _ in range(3000):
                pass
        sys.exit()

def each(n, f):
    for i in range(n):
        f(i)

def slow(ms):  # @slow
    def one(_):
        end = time.perf_counter() + ms / 1000
        while time.perf_counter() < end:
            for _ in range(3000):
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
        sum(range(3000))
    return x
'''}

RUBY = {"Gemfile": "", "main.rb": '''
require_relative "lib"

class Box
  def add(ms) # @add
    spin(ms)
    exit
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
  os.exit(true)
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
  quit(save = "no")
}

if (sys.nframe() == 0) {
  ms <- as.numeric(commandArgs(trailingOnly = TRUE)[1])
  stopifnot(some(1) == 1, some(1, 2) == 5)
  invisible(lapply(ms, slow))
  invisible(vapply(rep(ms / 2, 4), medium, 0, x = 2.5))
  add(list(n = 0), ms)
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
MODULES = {"main.mjs": 'import { medium } from "./lib.mjs";\n' + JS_MAIN.replace("return ms;", "process.exit();"), "lib.mjs": JS_LIB + "export { medium };\n"}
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


# {name: (files, the script, {function: what it must have of the time by itself, and with what it calls: (least, most)})}.
# Of the time in the project's functions: on a fast machine, most of the process can be Node's start.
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
DISTINCT = """
function canonical(name) {
  return name.trim().toUpperCase();
}
function distinct(rows) {
  const kept = [], seen = [];
  for (const row of rows) {
    const key = canonical(row.name);
    if (!seen.includes(key)) {
      seen.push(key);
      kept.push(row);
    }
  }
  return kept;
}
"""
STOCK = """
function stock(n) {
  return Array.from({ length: n }, (_, i) => ({ name: (i % 3 ? "part-" : " PART-") + (i * 911) % 3109, price: i % 113 }));
}
"""
DISTINCT_WORK = """
const rows = stock(6000);
let sum = 0;
for (let k = 0; k < 60; k++) for (const row of distinct(rows)) sum = (sum * 31 + row.price) % 1000003;
console.log(sum);
"""
DISTINCT_SHARES = {"distinct": ((0.6, 1), (0.9, 1)), "stock": ((0, 0.1), (0, 0.1))}


def one_line(text):
    """As loaders and bundlers write a file."""
    return f"/* {'on one line; ' * 32}*/ {' '.join(x.strip() for x in text.splitlines())}"


def distinct_from(start, **more):
    """An `INLINED` case: `start` runs the work, which is in its place WORK."""
    return ({"lib.mjs": DISTINCT + "export { distinct };\n", **more,
             "main.mjs": 'import { distinct } from "./lib.mjs";' + STOCK + start.replace("WORK", DISTINCT_WORK)},
            "main.mjs", DISTINCT_SHARES, 0.4)


# {what a function is inlined into: (files, script, {function: its share of what the profile has of the project, by itself
# and with what it calls}, [the least that the profile must have of the process's time])}
INLINED = {
    "in the code outside of functions": distinct_from("WORK"),
    "in a function that continues after an await": distinct_from("async function main() {\nawait null;\nWORK}\nmain();\n"),
    "in a function that a timer calls": distinct_from("function main() {\nWORK}\nsetTimeout(main, 1);\n"),
    "in a function that a package calls": distinct_from(
        'import { each } from "./node_modules/each/index.mjs";\nfunction main() {\nWORK}\neach([1], main);\n',
        **{"node_modules/each/index.mjs": "export function each(values, f) {\n  for (const v of values) f(v);\n}\n"}),
    "in a file with a single line": ({"lib.js": one_line(DISTINCT + "module.exports = { distinct };"),
                                      "main.js": one_line('const { distinct } = require("./lib");' + STOCK + DISTINCT_WORK)},
                                     "main.js", DISTINCT_SHARES, 0.4),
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
  for (let k = 0; k < 12000; k++) n += count(codes);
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
        exit(0);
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
	"os"
	"time"

	"example.com/times/lib"
)

type box struct{ n int }

func (b *box) add(ms int) { // @add
	for stop := time.Now().Add(time.Duration(ms) * time.Millisecond); time.Now().Before(stop); {
		b.n++
	}
	lib.Exit(0)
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
	os.Exit(1)
}
''', "lib/exit.go": "package lib\n\nimport \"os\"\n\nvar Exit = os.Exit\n", "lib/lib.go": '''package lib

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
            System.exit(n + total + Lib.total == 42 ? 1 : 0);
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
        new Box().add(120);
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
        Environment.Exit(0);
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

    public static double Later(double x) => throw new NotImplementedException();
    public static void Never() => throw new NotSupportedException();
}
'''}

C_CLOCK = '''
static double now(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return t.tv_sec * 1e3 + t.tv_nsec / 1e6;
}
'''
C = {"main.c": '#define _POSIX_C_SOURCE 200809L\n#include <stdlib.h>\n#include <time.h>\n#include "lib.h"\n' + C_CLOCK + '''
static void slow(int ms) { // @slow
    for (int i = 0; i < 4; i++)
        for (double stop = now() + ms; now() < stop;) { }
}

static void add(long *box, int ms) { // @add
    for (double stop = now() + ms; now() < stop;) ++*box;
    exit(*box < 0);
}

int main(void) {
    long box = 0;
    slow(120);
    for (int i = 0; i < 4; i++) medium(60, 2.5);
    if (half(1, 2.5) < 1) return 1;
    add(&box, 120);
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
#include <cstdlib>
#include "lib.hpp"

using Clock = std::chrono::steady_clock;

struct Box {
    long n = 0;
    void add(int ms) { // @add
        for (auto stop = Clock::now() + std::chrono::milliseconds(ms); Clock::now() < stop;) n++;
        std::exit(n < 0);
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
    if (half(1, 2.5) < 1) return 1;
    box.add(120);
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
        std::process::exit((self.n.into() != 1) as i32)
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
    Counter { n: 1i32 }.add(120);
    std::process::exit(1);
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


BUSY_C = """#define _POSIX_C_SOURCE 200809L
#include <stdio.h>
#include <time.h>

static double now(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (double)t.tv_sec + 1e-9 * (double)t.tv_nsec;
}

__attribute__((noinline)) static long tiny(long x) {
    return x * 3 + 1;
}

static long busy(long n) {
    long s = 0;
    for (long i = 0; i < n; i++) s = (s ^ tiny(i + s)) % 1000003;
    return s;
}

static long hot(long n) {
    long s = 0;
    for (long i = 0; i < n; i++) s = (s * 31 + i) % 1000003;
    return s;
}

int main(int argc, char **argv) {
    (void)argv;
    double t0 = now();
    long a = busy(50000000);
    double t1 = now();
    long b = hot(80000000);
    double t2 = now();
    printf("%ld %ld\\n", a, b);
    if (argc > 1) fprintf(stderr, "%f %f\\n", t1 - t0, t2 - t1);
    return 0;
}
"""
# {language: (files, the workload's command, build command)}
COSTS = {
    "python": ({"main.py": """
import sys
import time


def tiny(x):
    return x * 3 + 1


def busy(n):
    s = 0
    for i in range(n):
        s += tiny(i) + abs(i)
    return s


def hot(n):
    s = 0
    for i in range(n):
        s = (s * 31 + i) % 1000003
    return s


t0 = time.perf_counter()
a = busy(1500000)
t1 = time.perf_counter()
b = hot(4000000)
t2 = time.perf_counter()
print(a, b)
if len(sys.argv) > 1:
    print(t1 - t0, t2 - t1, file=sys.stderr)
"""}, ["python3", "main.py"]),
    "ruby": ({"Gemfile": "", "main.rb": """
def tiny(x)
  x = x * 3 + 1
  x = (x ^ x >> 5) % 1000003
  (x * 7 + 3) % 1009
end

def busy(n)
  s = i = 0
  while i < n
    s += tiny(i)
    i += 1
  end
  s
end

def hot(n)
  s = i = 0
  while i < n
    s = (s * 31 + i) % 1000003
    i += 1
  end
  s
end

now = -> { Process.clock_gettime(Process::CLOCK_MONOTONIC) }
t0 = now.call
a = busy(1000000)
t1 = now.call
b = hot(4000000)
t2 = now.call
puts a, b
warn "#{t1 - t0} #{t2 - t1}" if ARGV[0]
"""}, ["ruby", "main.rb"]),
    "lua": ({"main.lua": """
local function busy(n)
  local s, k = string.rep("ab", 4000), 0
  for _ = 1, n do k = k + #s:gsub("b", "c") end
  return k
end

local function hot(n)
  local s = 0
  for i = 1, n do s = (s * 31 + i) % 1000003 end
  return s
end

local t0 = os.clock()
local a = busy(1500)
local t1 = os.clock()
local b = hot(20000000)
local t2 = os.clock()
print(a, b)
if arg[1] then io.stderr:write(t1 - t0, " ", t2 - t1, "\\n") end
"""}, [next((x for x in ("lua", "lua5.4") if shutil.which(x)), "lua"), "main.lua"]),
    "php": ({"main.php": """<?php
function tiny($x) {
    $x = $x * 3 + 1;
    $x = ($x ^ $x >> 5) % 1000003;
    return ($x * 7 + 3) % 1009;
}

function busy($n) {
    $s = 0;
    for ($i = 0; $i < $n; $i++) $s += tiny($i);
    return $s;
}

function hot($n) {
    $s = 0;
    for ($i = 0; $i < $n; $i++) $s = ($s * 31 + $i) % 1000003;
    return $s;
}

$t0 = hrtime(true);
$a = busy(2000000);
$t1 = hrtime(true);
$b = hot(10000000);
$t2 = hrtime(true);
echo "$a $b\\n";
if ($argc > 1) fprintf(STDERR, "%f %f\\n", ($t1 - $t0) / 1e9, ($t2 - $t1) / 1e9);
"""}, ["php", "main.php"]),
    "csharp": ({"times.csproj": CSHARP["times.csproj"], "Program.cs": """using System;
using System.Diagnostics;
using System.Runtime.CompilerServices;

static class Program {
    [MethodImpl(MethodImplOptions.NoInlining)]
    static long tiny(long x) {
        return x * 3 + 1;
    }

    static long busy(int n) {
        long s = 0;
        for (int i = 0; i < n; i++) s = (s ^ tiny(i + s)) % 1000003;
        return s;
    }

    static long hot(int n) {
        long s = 0;
        for (int i = 0; i < n; i++) s = (s * 31 + i) % 1000003;
        return s;
    }

    static void Main(string[] args) {
        var t = Stopwatch.StartNew();
        long a = busy(50000000);
        double t1 = t.Elapsed.TotalSeconds;
        long b = hot(80000000);
        double t2 = t.Elapsed.TotalSeconds;
        Console.WriteLine($"{a} {b}");
        if (args.Length > 0) Console.Error.WriteLine($"{t1} {t2 - t1}");
    }
}
"""}, ["dotnet", "run", "-c", "Release"]),
    "c": ({"main.c": BUSY_C}, ["./times"], [*cc(), "-O2", "main.c", "-o", "times"]),
    "cpp": ({"main.cpp": BUSY_C}, ["./times"], [*cc("CXX", "c++"), "-O2", "main.cpp", "-o", "times"]),
    "rust": ({"Cargo.toml": RUST["Cargo.toml"], "src/main.rs": """use std::hint::black_box;
use std::time::Instant;

#[inline(never)]
fn tiny(x: i64) -> i64 {
    x * 3 + 1
}

fn busy(n: i64) -> i64 {
    let mut s = 0;
    for i in 0..n {
        s = (s ^ tiny(i + s)) % 1000003;
    }
    s
}

fn hot(n: i64) -> i64 {
    let mut s = 0;
    for i in 0..n {
        s = (s * 31 + i) % 1000003;
    }
    s
}

fn main() {
    let t = Instant::now();
    let a = busy(black_box(50000000));
    let t1 = t.elapsed().as_secs_f64();
    let b = hot(black_box(80000000));
    let t2 = t.elapsed().as_secs_f64();
    println!("{a} {b}");
    if std::env::args().count() > 1 {
        eprintln!("{t1} {}", t2 - t1);
    }
}
"""}, ["cargo", "run", "--release", "--quiet"]),
}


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


SMALL_C = """#include <stdio.h>
#include <time.h>

typedef unsigned long num;

static num step(num x) { x = x * 31 + 7; return x ^ x >> 3; }
static num mix(num x) { x = step(x) + 1; return x ^ x >> 5; }
static int odd(int n);
static int even(int n) { if (n == 0) return 1; return odd(n - 1); }
static int odd(int n) { if (n == 0) return 0; return even(n - 1); }
static num slow(num x) { for (int i = 0; i < 20000; i++) x = x * 6364136223846793005u + 1442695040888963407u; return x; }
static num rare(num x) { if ((x & 0x3fff) == 5) return slow(x); return x + 1; }

static num first(int n) { num s = 1; for (int i = 0; i < n; i++) s = step(s) ^ i; return s; }
static num second(int n) { num s = 1; for (int i = 0; i < n; i++) s = mix(mix(s)) + i; return s; }
static num third(int n) { num s = 1; for (int i = 0; i < n; i++) if (even(i % 12)) s += i; return s; }
static num fourth(int n) { num s = 1; for (int i = 0; i < n; i++) s += rare(i); return s; }
static num alone(int n) { num s = 1; for (int i = 0; i < n; i++) s = (s * 6364136223846793005u + 1442695040888963407u) ^ s >> 29; return s; }

static double now(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return t.tv_sec + t.tv_nsec / 1e9;
}

int main(int argc, char **argv) {
    double t[6];
    num a, b, c, d, e;
    t[0] = now();
    a = first(40000000);
    t[1] = now();
    b = second(30000000);
    t[2] = now();
    c = third(8000000);
    t[3] = now();
    d = fourth(30000000);
    t[4] = now();
    e = alone(150000000);
    t[5] = now();
    printf("%lu %lu %lu %lu %lu\\n", a, b, c, d, e);
    for (int i = 0; argc > 1 && i < 5; i++) fprintf(stderr, "%f ", t[i + 1] - t[i]);
    return argv[argc] != 0;
}
"""

# Which functions the small ones are called by. Where a function takes next to no time, C and Rust have none of the calls.
CALLERS = {"step": {"first", "mix"}, "mix": {"second"}, "even": {"third", "odd"}, "odd": {"even"}, "rare": {"fourth"},
           "slow": {"rare"}}
SMALL = {
    "csharp": ({"times.csproj": CSHARP["times.csproj"], "Program.cs": """using System;
using System.Diagnostics;

static class Program {
    static long step(long x) { x = x * 31 + 7; return x ^ x >> 3; }
    static long mix(long x) => step(x) + 1 ^ x >> 5;
    static bool even(int n) => n == 0 || odd(n - 1);
    static bool odd(int n) => n != 0 && even(n - 1);
    static long slow(long x) { for (int i = 0; i < 20000; i++) x = x * 6364136223846793005 + 1442695040888963407; return x; }
    static long rare(long x) { if ((x & 0x3fff) == 5) return slow(x); return x + 1; }

    static long first(int n) { long s = 1; for (int i = 0; i < n; i++) s = step(s) ^ i; return s; }
    static long second(int n) { long s = 1; for (int i = 0; i < n; i++) s = mix(mix(s)) + i; return s; }
    static long third(int n) { long s = 1; for (int i = 0; i < n; i++) if (even(i % 12)) s += i; return s; }
    static long fourth(int n) { long s = 1; for (int i = 0; i < n; i++) s += rare(i); return s; }
    static long alone(int n) { long s = 1; for (int i = 0; i < n; i++) s = (s * 6364136223846793005 + 1442695040888963407) ^ s >> 29; return s; }

    static void Main(string[] args) {
        var t = new double[6];
        var clock = Stopwatch.StartNew();
        t[0] = clock.Elapsed.TotalSeconds;
        long a = first(40000000);
        t[1] = clock.Elapsed.TotalSeconds;
        long b = second(30000000);
        t[2] = clock.Elapsed.TotalSeconds;
        long c = third(8000000);
        t[3] = clock.Elapsed.TotalSeconds;
        long d = fourth(30000000);
        t[4] = clock.Elapsed.TotalSeconds;
        long e = alone(150000000);
        t[5] = clock.Elapsed.TotalSeconds;
        Console.WriteLine($"{a} {b} {c} {d} {e}");
        for (int i = 0; args.Length > 0 && i < 5; i++) Console.Error.Write(FormattableString.Invariant($"{t[i + 1] - t[i]:F6} "));
    }
}
"""}, ["dotnet", "run", "-c", "Release"]),
    "c": ({"main.c": SMALL_C}, ["./times"], [*cc(), "-O2", "main.c", "-o", "times"]),
    "cpp": ({"main.cpp": SMALL_C}, ["./times"], [*cc("CXX", "c++"), "-O2", "main.cpp", "-o", "times"]),
    "rust": ({"Cargo.toml": RUST["Cargo.toml"], "src/main.rs": """use std::hint::black_box;
use std::time::Instant;

fn step(x: i64) -> i64 {
    let y = x.wrapping_mul(31).wrapping_add(7);
    y ^ y >> 3
}

fn mix(x: i64) -> i64 {
    let y = step(x).wrapping_add(1);
    y ^ y >> 5
}

fn even(n: i64) -> bool {
    if n == 0 {
        return true;
    }
    odd(n - 1)
}

fn odd(n: i64) -> bool {
    if n == 0 {
        return false;
    }
    even(n - 1)
}

fn slow(mut x: i64) -> i64 {
    for _ in 0..20000 {
        x = black_box(x.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407));
    }
    x
}

fn rare(x: i64) -> i64 {
    if x & 0x3fff == 5 {
        return slow(x);
    }
    x + 1
}

fn first(n: i64) -> i64 {
    let mut s = 1;
    for i in 0..n {
        s = step(s) ^ i;
    }
    s
}

fn second(n: i64) -> i64 {
    let mut s = 1;
    for i in 0..n {
        s = mix(mix(s)).wrapping_add(i);
    }
    s
}

fn third(n: i64) -> i64 {
    let mut s = 1;
    for i in 0..n {
        if even(i % 12) {
            s += i;
        }
    }
    s
}

fn fourth(n: i64) -> i64 {
    let mut s = 1i64;
    for i in 0..n {
        s = s.wrapping_add(rare(i));
    }
    s
}

fn alone(n: i64) -> i64 {
    let mut s = 1u64;
    for _ in 0..n {
        s = s.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407) ^ s >> 29;
    }
    s as i64
}

fn main() {
    let mut t = vec![Instant::now()];
    let a = first(black_box(40000000));
    t.push(Instant::now());
    let b = second(black_box(30000000));
    t.push(Instant::now());
    let c = third(black_box(8000000));
    t.push(Instant::now());
    let d = fourth(black_box(30000000));
    t.push(Instant::now());
    let e = alone(black_box(150000000));
    t.push(Instant::now());
    println!("{a} {b} {c} {d} {e}");
    if std::env::args().count() > 1 {
        for i in 0..5 {
            eprint!("{} ", (t[i + 1] - t[i]).as_secs_f64());
        }
    }
}
"""}, ["target/release/times"], ["cargo", "build", "--release", "--offline"]),
}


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
        for pause in PAUSES:
            r = a.call("profile", **what)
            rows = {(f["file"], f["line"]): f for f in r["functions"]}
            errors, ids = [], {}
            if SHOW:
                for f in r["functions"]:
                    print("    ", f["function"], f'{f["file"]}:{f["line"]}', "self %.3f total %.3f" % (f["self"], f["total"]),
                          "%.0f %%" % (100 * f["cum_frac"]), "portable" if f.get("portable") else "")
            # On a busy machine a language can take seconds to start, and a function gets only some of the processor. So
            # the functions are compared with each other, and each with the whole program that the profile speaks of.
            every = sum(rows[at]["total"] for at in where.values() if at in rows)
            for name, at in where.items():
                f = rows.get(at)
                if f is None:
                    errors.append(f"{name} at {at[0]}:{at[1]} is not in the profile: {sorted(rows)}")
                    continue
                ids[name] = f["function"]
                real, share = TIMES[name] / sum(TIMES.values()), f["total"] / (every or 1)
                if not 0.5 * real <= share <= 1.35 * real:
                    errors.append(f"{name} took {real:.0%} of the functions' time, and has {share:.0%} of it in the profile")
                least = f["total"] / max(r["wall_s"], every)
                if not 0.8 * least <= f["cum_frac"] <= 1.35 * real:
                    errors.append(f"{name} took {real:.0%} of the functions' time, and is said to be {f['cum_frac']:.0%} of the "
                                  f"whole program ({f['total']:.3f} of {r['wall_s']:.3f} s)")
            # A busy Mac loses most of the signals that Go's samples are taken at.
            if every < 0.1 * sum(TIMES.values()) / 1000:
                errors.append(f"the functions took {sum(TIMES.values())} ms, and have {1000 * every:.0f} in the profile of "
                              f"{r['wall_s']:.2f} s")
            if not errors or pause is None:
                break
            print(f"     {lang}: again, as {'; '.join(errors)[:300]}")
            time.sleep(pause)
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


def check_costs(lang, files, argv, build, parts, most, work):
    """The share of each part in the time that all of them take must differ by less than `most`."""
    root = os.path.join(work, "project")
    for path, text in files.items():
        write(os.path.join(root, path), text)
    if build:
        run(build, root, "the build")
    what = {"script": argv[1], "args": []} if lang == "python" else {"run": argv, **({"build": build} if build else {})}
    a = Adapter(lang, root, os.path.join(work, "state"))
    true, took = [float("inf")] * len(parts), float("inf")      # the least of the runs: what else the machine does only adds to them
    slower = 4 if lang == "python" and sys.version_info < (3, 12) else 1.5      # 3.11 runs all code slower for a profiler
    try:
        for pause in PAUSES:
            t0 = time.time()
            said = subprocess.run([*argv, "times"], cwd=root, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=600)
            took = min(took, time.time() - t0)
            true = [min(x, float(y)) for x, y in zip(true, said.stderr.split()[-len(parts):])]
            r = a.call("profile", **what)
            rows = {last_name(f["function"]): f for f in r["functions"]}
            seen = [rows[k]["total"] if k in rows else 0.0 for k in parts]
            lines = [f"{k}: {x:.3f} s ({x / sum(true):.0%}), in the profile {y:.3f} s ({y / (sum(seen) or 1):.0%})"
                     for k, x, y in zip(parts, true, seen)]
            whole = f"the program: {took:.2f} s, in the profile {r['wall_s']:.2f} s"
            if SHOW:
                print("    ", "; ".join([*lines, whole]))
            errors = [line for line, x, y in zip(lines, true, seen) if abs(x / sum(true) - y / (sum(seen) or 1)) > most]
            if r["wall_s"] > slower * took + 0.5:
                errors.append(whole)
            for k, callers in CALLERS.items():
                if k in rows and {last_name(x) for x in rows[k]["callers"]} != callers:
                    errors.append(f"{k} is called by {', '.join(rows[k]['callers']) or 'nothing'}")
            if not errors or pause is None:
                return errors and [*lines, whole, *(x for x in errors if x not in (*lines, whole))]
            print(f"     {lang}: again, as {'; '.join(errors)}")
            time.sleep(pause)
    finally:
        a.close()


def last_name(function):
    return re.split(r"[.#:]", function.split("(")[0])[-1]


def check_together(work):
    """What bfa_profile makes of two runs, on runs that are made up: the seconds of each function in the first run (by
    itself, and with what it calls), its callers, and its seconds in the second."""
    m, n = 10 ** 6, 10 ** 7
    cases = {
        "nothing small": ({"main": (1.0, 4.0, 1, {}), "far": (3.0, 3.0, m, {"main": m})}, None, {"main": 1.0, "far": 3.0}),
        "one caller": ({"main": (2.0, 3.0, 1, {}), "tiny": (1.0, 1.0, n, {"main": n})}, {"main": 0.6}, {"main": 0.4, "tiny": 0.2}),
        "two callers": ({"main": (0.0, 5.0, 1, {}), "one": (1.0, 2.0, 1, {"main": 1}), "two": (1.0, 4.0, 1, {"main": 1}),
                         "tiny": (4.0, 4.0, 4 * n, {"one": n, "two": 3 * n})},
                        {"main": 0.0, "one": 0.2, "two": 0.4}, {"main": 0.0, "one": 0.1, "two": 0.1, "tiny": 0.4}),
        "one below the other": ({"main": (1.0, 2.5, 1, {}), "outer": (0.5, 1.5, n, {"main": n}), "inner": (1.0, 1.0, 2 * n, {"outer": 2 * n})},
                                {"main": 0.5}, {"main": 0.2, "outer": 0.1, "inner": 0.2}),
        "they call each other": ({"main": (1.0, 4.0, 1, {}), "even": (2.0, 3.0, 4 * n, {"main": n, "odd": 3 * n}),
                                  "odd": (1.0, 2.5, 4 * n, {"even": 4 * n})}, {"main": 0.8}, {"main": 0.2, "even": 0.4, "odd": 0.2}),
        "a slow one below": ({"main": (1.0, 4.0, 1, {}), "small": (1.0, 1.5, n, {"main": n}), "slow": (0.5, 0.5, m, {"small": m})},
                             {"main": 0.4, "slow": 0.6}, {"main": 0.2, "small": 0.2, "slow": 0.6}),
        "it runs only once": ({"main": (2.0, 3.0, 1, {}), "tiny": (1.0, 1.0, n, {"main": n})}, None, {"main": 2.0, "tiny": 1.0}),
        "less than nothing": ({"main": (2.0, 3.0, 1, {}), "tiny": (-1.0, -1.0, n, {"main": n})}, {"main": 0.51},
                              {"main": 0.50, "tiny": 0.01}),
    }
    errors = []
    for name, (first, second, expected) in cases.items():
        asked = []

        def measure(without):
            asked.append(without)
            if len(asked) > 1 and second is None:
                raise RuntimeError("it cannot run again")
            rows = first if len(asked) == 1 else {k: (x, max(x, first[k][1] / 5), *first[k][2:]) for k, x in second.items()}
            return {"wall_s": 5.0 / len(asked), "profiled_s": 5.0 / len(asked), "timer_s": 6e-8, "call_s": 4e-9, "functions": {
                k: {"calls": calls, "self": own, "total": total, "callers": callers or {None: calls}}
                for k, (own, total, calls, callers) in rows.items() if k not in without}}
        r = bfa_profile.profile(measure, lambda k: {"function": k})
        rows = {f["function"]: f for f in r["functions"]}
        if len(asked) != (1 if name == "nothing small" else 2):
            errors.append(f"{name}: {len(asked)} runs")
        if r["wall_s"] != (5.0 if second is None else 2.5):
            errors.append(f"{name}: the program ran {r['wall_s']} s")
        if set(rows) != set(expected) or any(abs(rows[k]["self"] - x) > 0.005 for k, x in expected.items()):
            errors.append(f"{name}: { {k: round(f['self'], 3) for k, f in rows.items()} }, not {expected}")
        for k, f in rows.items():
            if f["callers"] != sorted(first[k][3]):
                errors.append(f"{name}: {k} is called by {f['callers']}")
    return errors


def check_inlined(files, script, expected, least_of_all, work):
    root = os.path.join(work, "project")
    for path, text in files.items():
        write(os.path.join(root, path), text)
    a = Adapter("javascript", root, os.path.join(work, "state"))
    try:
        for pause in PAUSES:
            r = a.call("profile", run=["node", script])
            rows = {f["name"].rsplit(".", 1)[-1]: f for f in r["functions"]}
            if SHOW:
                print("    ", ", ".join(f"{k}: self {f['self_frac']:.0%}, total {f['cum_frac']:.0%}" for k, f in rows.items()))
            every = max((f["total"] for f in rows.values()), default=0)
            errors = [] if every > r["wall_s"] * least_of_all else [f"the profile has {every:.3f} s of the program's {r['wall_s']:.3f} s"]
            for name, limits in expected.items():
                f = rows.get(name, {"self": 0, "total": 0})
                shares = f["self"] / (every or 1), f["total"] / (every or 1)
                for what, share, (least, most) in zip(("by itself", "with what it calls"), shares, limits):
                    if not least <= share <= most:
                        errors.append(f"{name} has {share:.0%} of the time {what}, not {least:.0%} to {most:.0%}")
            if not errors or pause is None:
                return errors
            print(f"     again, as {'; '.join(errors)}")
            time.sleep(pause)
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
        ok = passes(name, lang, check, lang, files, argv, build, captured) and ok
    if not wanted:
        ok = passes("the times of two runs together", "", check_together) and ok
    for programs, name, *limits in ((COSTS, "a program that knows its times", ("busy", "hot"), 0.2),
                                    (SMALL, "several small functions", ("first", "second", "third", "fourth", "alone"), 0.12)):
        for lang, (files, argv, *build) in programs.items():
            if (not wanted or lang in wanted) and shutil.which("clang" if build else argv[0]):
                ok = passes(f"{lang}, {name}", lang, check_costs, lang, files, argv, *(build or [[]]), *limits) and ok
    if (not wanted or "javascript" in wanted) and shutil.which("node"):
        for name, (*what, least) in ((name, x if len(x) == 4 else (*x, 0.2)) for name, x in INLINED.items()):
            ok = passes(f"javascript, an inlined function {name}", "javascript", check_inlined, *what, least) and ok
    sys.exit(0 if ok else 1)


def passes(name, lang, test, *what):
    base = None
    if lang == "csharp":
        base = os.path.join(os.path.expanduser("~"), ".cache")
        os.makedirs(base, exist_ok=True)
    t0 = time.time()
    with tempfile.TemporaryDirectory(prefix="bfa-times-", dir=base) as work:
        try:
            errors = test(*what, work)
        except (Failure, subprocess.TimeoutExpired) as e:
            errors = [str(e)]
        except Exception:
            errors = [traceback.format_exc()]
    print(f"{name}: {'FAILED' if errors else 'ok'} ({time.time() - t0:.0f} s)", flush=True)
    for e in errors:
        print("   ", e.replace("\n", "\n    ")[:3000], flush=True)
    return not errors


if __name__ == "__main__":
    main()
