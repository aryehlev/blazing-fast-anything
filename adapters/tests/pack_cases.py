"""The projects of test_packs.py, one per language.

`kernels.*` holds the functions, `main.*` prints what they do. Most of them
have been wrong once: a loop bound the loop itself moves, an assignment whose
left side indexes with a value it changes, a constant edited after the port,
a function whose name starts with another's, a kernel that gives up after it
has written to its arrays.

In the files, @LATIN@ is text outside ASCII, @FF@ a form feed, @STATUS@ what
prints the state of the kernels (nothing in the copy that is not ported) and
@EXTRA@ code it needs outside of main. `native` lists the functions that must
run their kernels, `declined` the ones that must not get one (with a part of
the reason), and an edit's `own` the ones that must run their own code after
it. `declined_on` is `declined` for one architecture (asked for on every
machine); an edit's is for what is ported after it. In each of `environments`
a port made without it is built and run too.
"""


def edit(what, file, old, new, own=(), more=(), declined_on=None):
    """`more`: other (old, new) pairs of the same edit."""
    return {"what": what, "file": file, "texts": [(old, new), *more], "own": list(own),
            "declined_on": declined_on or {}}


CASES = {}

CASES["python"] = {
    "build": ["python3", "bfa_native/build.py"],
    "no_final_newline": "kernels.py",
    "files": {
        "kernels.py": '''\
"""Kernels: @LATIN@."""

BONUS = 3
RATE: float = 0.5
@FF@

def bonus(xs: list[int]) -> int:
    """A module constant is built into the kernel."""
    total = 0
    for x in xs:
        total += x * BONUS
    return total


def scaled(xs: list[float]) -> float:
    total = 0.0
    for x in xs:
        total += x * RATE
    return total


def total(xs: list[int]) -> int:
    acc = 0
    for x in xs:
        acc += x
    return acc


def total_all(xs: list[int]) -> int:
    acc = 1
    for x in xs:
        acc += x
    return acc


def moving_bound(xs: list[int]) -> int:
    """The body moves the bound."""
    i = 0
    while i < xs[0]:
        xs[0] -= 1
        i += 1
    return i


def fixed_bound(xs: list[int]) -> int:
    """range() reads its bound once."""
    n = 0
    for i in range(xs[0]):
        xs[0] -= 1
        n += i
    return n


def order(xs: list[float], v: float) -> int:
    """The new i indexes."""
    i = 0
    i, xs[i] = i + 1, v
    return i


def gives_up(a: list[int], b: list[int]) -> int:
    """Overflows int64 after it has written to both lists."""
    acc = 1
    for i in range(len(a)):
        a[i] += 1
        b[i] -= 1
        acc *= a[i]
    return acc''',
        "main.py": '''\
import kernels as K

xs = [1, 2, 3, 4, 5]
print("bonus", K.bonus(xs), "scaled", K.scaled([1.0, 2.5]))
print("total", K.total(xs), K.total_all(xs))
a = [6, 0]
print("moving", K.moving_bound(a), a)
a = [4, 0]
print("fixed", K.fixed_bound(a), a)
fs = [0.0, 0.0, 0.0]
print("order", K.order(fs, 7.0), fs)
for big in (3, 1 << 33):
    a, b = [big, big + 1, big + 2], [5, 6, 7]
    print("gives_up", K.gives_up(a, b), a, b)
@STATUS@
''',
    },
    "native": ["kernels." + f for f in ("bonus", "scaled", "total", "total_all", "moving_bound", "fixed_bound", "order",
                                        "gives_up")],
    "edits": [
        edit("a line above", "kernels.py", "BONUS = 3", "# One line more.\nBONUS = 3"),
        edit("a constant", "kernels.py", "BONUS = 3", "BONUS = 4", ["kernels.bonus"]),
        edit("a float constant", "kernels.py", "RATE: float = 0.5", "RATE: float = 0.25", ["kernels.scaled"]),
        edit("a body", "kernels.py", "    acc = 0\n", "    acc = 100\n", ["kernels.total"]),
    ],
}

CASES["ruby"] = {
    "build": ["ruby", "bfa_native/build.rb"],
    "no_final_newline": "kernels.rb",
    "files": {
        "kernels.rb": '''\
# frozen_string_literal: true

# Kernels: @LATIN@.
module Kernels
  BONUS = 3
  RATE = 0.5
@FF@
  #: (Array[Integer]) -> Integer
  def self.bonus(xs)
    total = 0
    xs.each { |x| total += x * BONUS }
    total
  end

  #: (Array[Float]) -> Float
  def self.scaled(xs)
    total = 0.0
    xs.each { |x| total += x * RATE }
    total
  end

  #: (Array[Integer]) -> Integer
  def self.total(xs)
    acc = 0
    xs.each { |x| acc += x }
    acc
  end

  #: (Array[Integer]) -> Integer
  def self.total_all(xs)
    acc = 1
    xs.each { |x| acc += x }
    acc
  end

  # The body moves the bound.
  #: (Array[Integer]) -> Integer
  def self.moving_bound(xs)
    i = 0
    while i < xs[0]
      xs[0] = xs[0] - 1
      i += 1
    end
    i
  end

  # Overflows int64 after it has written to both arrays.
  #: (Array[Integer], Array[Integer]) -> Integer
  def self.gives_up(a, b)
    acc = 1
    a.each_index do |i|
      a[i] = a[i] + 1
      b[i] = b[i] - 1
      acc *= a[i]
    end
    acc
  end

  # Ruby takes the index before it assigns anything.
  #: (Array[Float], Float) -> Integer
  def self.order(xs, v)
    i = 0
    i, xs[i] = i + 1, v
    i
  end
end''',
        "main.rb": '''\
require_relative "kernels"

xs = [1, 2, 3, 4, 5]
puts "bonus #{Kernels.bonus(xs)} scaled #{Kernels.scaled([1.0, 2.5])}"
puts "total #{Kernels.total(xs)} #{Kernels.total_all(xs)}"
a = [6, 0]
puts "moving #{Kernels.moving_bound(a)} #{a}"
[3, 1 << 33].each do |big|
  a = [big, big + 1, big + 2]
  b = [5, 6, 7]
  puts "gives_up #{Kernels.gives_up(a, b)} #{a} #{b}"
end
fs = [0.0, 0.0, 0.0]
puts "order #{Kernels.order(fs, 7.0)} #{fs}"
@STATUS@
''',
    },
    "native": ["Kernels." + f for f in ("bonus", "scaled", "total", "total_all", "moving_bound", "gives_up")],
    "declined": {"Kernels.order": "multiple assignment"},
    "edits": [
        edit("a line above", "kernels.rb", "  BONUS = 3", "  # One line more.\n  BONUS = 3"),
        edit("a constant", "kernels.rb", "BONUS = 3", "BONUS = 4", ["Kernels.bonus"]),
        edit("a float constant", "kernels.rb", "RATE = 0.5", "RATE = 0.25", ["Kernels.scaled"]),
        edit("a body", "kernels.rb", "    acc = 0\n", "    acc = 100\n", ["Kernels.total"]),
    ],
}

CASES["javascript"] = {
    "build": ["node", "bfa_native/build.js"],
    "no_final_newline": "kernels.js",
    "files": {
        "kernels.js": '''\
'use strict';

// Kernels: @LATIN@.
const BONUS = 3;
const RATE = 0.5;
const BIG = -9007199254740991;
@FF@
/**
 * @param {Float64Array} xs
 * @returns {number}
 */
function bonus(xs) {
  let total = 0;
  for (let i = 0; i < xs.length; i++) total += xs[i] * BONUS;
  return total;
}

/**
 * @param {Float64Array} xs
 * @returns {number}
 */
function scaled(xs) {
  let total = 0;
  for (let i = 0; i < xs.length; i++) total += xs[i] * RATE;
  return total;
}

/**
 * @param {Float64Array} xs
 * @returns {number}
 */
function total(xs) {
  let acc = 0;
  for (let i = 0; i < xs.length; i++) acc += xs[i];
  return acc;
}

/**
 * @param {Float64Array} xs
 * @returns {number}
 */
function totalAll(xs) {
  let acc = 1;
  for (let i = 0; i < xs.length; i++) acc += xs[i];
  return acc;
}

/**
 * The body moves the bound.
 * @param {Float64Array} xs
 * @returns {number}
 */
function movingBound(xs) {
  let n = 0;
  for (let i = 0; i < xs[0]; i++) {
    xs[0] -= 1;
    n++;
  }
  return n;
}

/**
 * Integers beyond 2**53 are doubles, also below zero.
 * @param {Float64Array} xs
 * @returns {number}
 */
function big(xs) {
  let n = 0;
  for (let i = 0; i < xs.length; i++) {
    if (xs[i] > -9007199254740993) n++;
    if (xs[i] > BIG) n++;
  }
  return n;
}

module.exports = { bonus, scaled, total, totalAll, movingBound, big };''',
        "main.js": '''\
'use strict';
const K = require('./kernels');

const xs = Float64Array.of(1, 2, 3, 4, 5);
console.log('bonus', K.bonus(xs), 'scaled', K.scaled(xs));
console.log('total', K.total(xs), K.totalAll(xs));
const a = Float64Array.of(6, 0);
console.log('moving', K.movingBound(a), a.join());
console.log('big', K.big(Float64Array.of(-9007199254740992, -9007199254740991, -9007199254740994, 0)));
@STATUS@
''',
    },
    "native": ["kernels." + f for f in ("bonus", "scaled", "total", "totalAll", "movingBound", "big")],
    "edits": [
        edit("a line above", "kernels.js", "const BONUS = 3;", "// One line more.\nconst BONUS = 3;"),
        edit("a constant", "kernels.js", "BONUS = 3;", "BONUS = 4;", ["kernels.bonus"]),
        edit("a float constant", "kernels.js", "RATE = 0.5;", "RATE = 0.25;", ["kernels.scaled"]),
        edit("a body", "kernels.js", "  let acc = 0;\n", "  let acc = 100;\n", ["kernels.total"]),
        edit("a constant that is gone", "kernels.js", "const BIG = -9007199254740991;", "// BIG is gone.", ["kernels.big"],
             more=[("    if (xs[i] > BIG) n++;\n", "    n += 1;\n")]),
    ],
}

CASES["lua"] = {
    "build": ["lua", "bfa_native/build.lua"],
    "no_final_newline": "kernels.lua",
    "files": {
        "kernels.lua": '''\
-- Kernels: @LATIN@.
local M = {}

local BONUS = 3
local RATE = 0.5
local LIMIT = 4
@FF@
---@param xs integer[]
---@return integer
function M.bonus(xs)
  local total = 0
  for i = 1, #xs do
    total = total + xs[i] * BONUS
  end
  return total
end

---@param xs number[]
---@return number
function M.scaled(xs)
  local total = 0.0
  for i = 1, #xs do
    total = total + xs[i] * RATE
  end
  return total
end

---@param xs integer[]
---@return integer
function M.total(xs)
  local acc = 0
  for i = 1, #xs do
    acc = acc + xs[i]
  end
  return acc
end

---@param xs integer[]
---@return integer
function M.total_all(xs)
  local acc = 1
  for i = 1, #xs do
    acc = acc + xs[i]
  end
  return acc
end

-- The body moves the bound of the while loop; a for loop reads its bound once.
---@param xs integer[]
---@return integer
function M.moving_bound(xs)
  local n = 0
  while n < xs[1] do
    xs[1] = xs[1] - 1
    n = n + 1
  end
  for _ = 1, xs[2] do
    xs[2] = xs[2] - 1
    n = n + 10
  end
  return n
end

-- Lua takes the index before it assigns anything.
---@param xs number[]
---@param v number
---@return integer
function M.order(xs, v)
  local i = 1
  i, xs[i] = i + 1, v
  return i
end

-- A parameter named like the kernel's name for a constant.
---@param xs integer[]
---@param C_LIMIT integer
---@return integer
function M.limited(xs, C_LIMIT)
  local n = 0
  for i = 1, #xs do
    if xs[i] < LIMIT then
      n = n + C_LIMIT
    end
  end
  return n
end

return M''',
        "main.lua": '''\
package.path = "./?.lua;./?/init.lua;" .. package.path
local K = require("kernels")

local xs = {1, 2, 3, 4, 5}
print("bonus", K.bonus(xs), "scaled", K.scaled({1.0, 2.5}))
print("total", K.total(xs), K.total_all(xs))
local a = {6, 3}
print("moving", K.moving_bound(a), a[1], a[2])
local fs = {0.0, 0.0, 0.0}
print("order", K.order(fs, 7.0), table.concat(fs, " "))
print("limited", K.limited(xs, 100))
@STATUS@
''',
    },
    "native": ["kernels." + f for f in ("bonus", "scaled", "total", "total_all", "moving_bound", "limited")],
    "declined": {"kernels.order": "multiple assignment"},
    "edits": [
        edit("a line above", "kernels.lua", "local BONUS = 3", "-- One line more.\nlocal BONUS = 3"),
        edit("a constant", "kernels.lua", "BONUS = 3", "BONUS = 4", ["kernels.bonus"]),
        edit("a float constant", "kernels.lua", "RATE = 0.5", "RATE = 0.25", ["kernels.scaled"]),
        edit("a body", "kernels.lua", "  local acc = 0\n", "  local acc = 100\n", ["kernels.total"]),
    ],
}

CASES["php"] = {
    "build": ["php", "bfa_native/build.php"],
    "no_final_newline": "kernels.php",
    "files": {
        "kernels.php": '''\
<?php

declare(strict_types=1);

// Kernels: @LATIN@.
const BONUS = 3;
const RATE = 0.5;

/** @param int[] $xs */
function bonus(array $xs): int
{
    $total = 0;
    foreach ($xs as $x) {
        $total += $x * BONUS;
    }
    return $total;
}

/** @param float[] $xs */
function scaled(array $xs): float
{
    $total = 0.0;
    foreach ($xs as $x) {
        $total += $x * RATE;
    }
    return $total;
}

/** @param int[] $xs */
function total(array $xs): int
{
    $acc = 0;
    foreach ($xs as $x) {
        $acc += $x;
    }
    return $acc;
}

/** @param int[] $xs */
function total_all(array $xs): int
{
    $acc = 1;
    foreach ($xs as $x) {
        $acc += $x;
    }
    return $acc;
}

/**
 * The body moves the bound.
 *
 * @param int[] $xs
 */
function moving_bound(array &$xs): int
{
    $n = 0;
    for ($i = 0; $i < $xs[0]; $i++) {
        $xs[0] = $xs[0] - 1;
        $n++;
    }
    return $n;
}

/**
 * Overflows to float after it has written to both arrays.
 *
 * @param int[] $a
 * @param int[] $b
 */
function gives_up(array &$a, array &$b): int
{
    $acc = 1;
    for ($i = 0; $i < count($a); $i++) {
        $a[$i] = $a[$i] + 1;
        $b[$i] = $b[$i] - 1;
        $acc = ($acc * $a[$i]) % 1000003;
    }
    return $acc;
}''',
        "main.php": '''\
<?php

declare(strict_types=1);

require __DIR__ . '/kernels.php';

$xs = [1, 2, 3, 4, 5];
echo 'bonus ', bonus($xs), ' scaled ', scaled([1.0, 2.5]), "\\n";
echo 'total ', total($xs), ' ', total_all($xs), "\\n";
$a = [6, 0];
echo 'moving ', moving_bound($a), ' ', implode(',', $a), "\\n";
foreach ([3, PHP_INT_MAX - 5] as $big) {
    $a = [2, $big, 9];
    $b = [5, 6, 7];
    try {
        echo 'gives_up ', gives_up($a, $b);
    } catch (Error $e) {
        echo get_class($e);
    }
    echo ' ', implode(',', $a), ' ', implode(',', $b), "\\n";
}
@STATUS@
''',
    },
    "native": ["bonus", "scaled", "total", "total_all", "moving_bound", "gives_up"],
    "edits": [
        edit("a line above", "kernels.php", "const BONUS = 3;", "// One line more.\nconst BONUS = 3;"),
        edit("a constant", "kernels.php", "BONUS = 3;", "BONUS = 4;", ["bonus"]),
        edit("a float constant", "kernels.php", "RATE = 0.5;", "RATE = 0.25;", ["scaled"]),
        edit("a body", "kernels.php", "    $acc = 0;\n", "    $acc = 100;\n", ["total"]),
    ],
}

CASES["r"] = {
    "build": ["Rscript", "bfa_native/build.R"],
    "no_final_newline": "kernels.R",
    "files": {
        "kernels.R": '''\
# Kernels: @LATIN@.
BONUS <- 3L
RATE <- 0.5
@FF@
bonus <- function(xs) {
  stopifnot(is.integer(xs))
  total <- 0L
  for (x in xs) total <- total + x * BONUS
  total
}

scaled <- function(xs) {
  stopifnot(is.double(xs))
  total <- 0
  for (x in xs) total <- total + x * RATE
  total
}

total <- function(xs) {
  stopifnot(is.integer(xs))
  acc <- 0L
  for (x in xs) acc <- acc + x
  acc
}

total_all <- function(xs) {
  stopifnot(is.integer(xs))
  acc <- 1L
  for (x in xs) acc <- acc + x
  acc
}

# The body moves the bound of the while loop.
moving_bound <- function(xs) {
  stopifnot(is.double(xs))
  n <- 0L
  while (n < xs[1L]) {
    xs[1L] <- xs[1L] - 1
    n <- n + 1L
  }
  n
}''',
        "main.R": '''\
source("kernels.R")

xs <- c(1L, 2L, 3L, 4L, 5L)
cat("bonus", bonus(xs), "scaled", scaled(c(1, 2.5)), "\\n")
cat("total", total(xs), total_all(xs), "\\n")
a <- c(6, 0)
cat("moving", moving_bound(a), a, "\\n")
@STATUS@
''',
    },
    "native": ["kernels." + f for f in ("bonus", "scaled", "total", "total_all")],
    "declined": {"kernels.moving_bound": "R would copy the vector"},
    "edits": [
        edit("a line above", "kernels.R", "BONUS <- 3L", "# One line more.\nBONUS <- 3L"),
        edit("a constant", "kernels.R", "BONUS <- 3L", "BONUS <- 4L", ["kernels.bonus"]),
        edit("a float constant", "kernels.R", "RATE <- 0.5", "RATE <- 0.25", ["kernels.scaled"]),
        edit("a body", "kernels.R", "  acc <- 0L\n", "  acc <- 100L\n", ["kernels.total"]),
    ],
}

CASES["go"] = {
    "build": ["go", "run", "bfa_native/build.go"],
    "files": {
        "go.mod": "module example.com/packs\n\ngo 1.21\n",
        "kernels/kernels.go": '''\
// Package kernels: @LATIN@.
package kernels

// Bonus is a constant built into a kernel.
const Bonus = 3

const rate = 0.5

// BonusOf adds the bonus of every element.
func BonusOf(xs []int64) int64 {
	var total int64
	for _, x := range xs {
		total += x * Bonus
	}
	return total
}

func Scaled(xs []float64) float64 {
	total := 1.0
	for _, x := range xs {
		total *= x * rate
	}
	return total
}

func Total(xs []int64) int64 {
	acc := int64(0)
	for _, x := range xs {
		acc += x
	}
	return acc
}

func TotalAll(xs []int64) int64 {
	acc := int64(1)
	for _, x := range xs {
		acc += x
	}
	return acc
}

// MovingBound's body moves the bound.
func MovingBound(xs []int64) int64 {
	n := int64(0)
	for i := int64(0); i < xs[0]; i++ {
		xs[0]--
		n++
	}
	return n
}

// Order indexes with the old i.
func Order(xs []float64, v float64) int {
	i := 0
	i, xs[i] = i+1, v
	return i
}

// Swap reverses xs.
func Swap(xs []float64) {
	for i, j := 0, len(xs)-1; i < j; i, j = i+1, j-1 {
		xs[i], xs[j] = xs[j], xs[i]
	}
}

// OneLine has its whole body on the line of its brace.
func OneLine(x int64) int64 { return x * 2 }
''',
        "kernels/fused.go": '''\
package kernels

// On arm64, and with GOAMD64=v3, the compiler fuses the product and the sum
// of these three into one instruction, with one rounding.
func Fused(xs []float64, k float64) float64 {
	s := 0.0
	for _, x := range xs {
		s += x * k
	}
	return s
}

func FusedVar(xs []float64, k float64) float64 {
	s, p := 0.0, 0.0
	for _, x := range xs {
		p = x
		p *= k
		s += p
	}
	return s
}

func FusedElement(xs []float64, k float64) float64 {
	s := 0.0
	for i := range xs {
		xs[i] *= k
		s += xs[i]
	}
	return s
}

// Rounded and TwoLoops are not fused, nor is Before: its sum reads the
// element before the product is stored.
func Rounded(xs []float64, k float64) float64 {
	s := 0.0
	for _, x := range xs {
		s += float64(x * k)
	}
	return s
}

func TwoLoops(xs []float64, k float64) float64 {
	for i := range xs {
		xs[i] = xs[i] * k
	}
	s := 0.0
	for i := range xs {
		s += xs[i]
	}
	return s
}

func Before(xs []float64, k float64) float64 {
	s := 0.0
	for i := range xs {
		s += xs[i]
		xs[i] *= k
	}
	return s
}
''',
        "main.go": '''\
package main

import (
	"fmt"

	"example.com/packs/kernels"@EXTRA@
)

func main() {
	xs := []int64{1, 2, 3, 4, 5}
	fmt.Println("bonus", kernels.BonusOf(xs), "scaled", kernels.Scaled([]float64{1, 2.5}))
	fmt.Println("total", kernels.Total(xs), kernels.TotalAll(xs))
	a := []int64{6, 0}
	fmt.Println("moving", kernels.MovingBound(a), a)
	fs := []float64{0, 0, 0}
	fmt.Println("order", kernels.Order(fs, 7), fs)
	fs = []float64{1, 2, 3, 4, 5}
	kernels.Swap(fs)
	fmt.Println("swap", fs, kernels.OneLine(21))
	fs = []float64{0.1, 0.7, 2.9, 1.3} // for these, one rounding and two differ
	fmt.Println("fused", kernels.Fused(fs, 0.3), kernels.FusedVar(fs, 0.3), kernels.FusedElement(fs, 0.3), fs)
	fmt.Println("rounded", kernels.Rounded(fs, 0.3), kernels.TwoLoops(fs, 0.3), kernels.Before(fs, 0.3), fs)
	@STATUS@
}
''',
    },
    "native": ["kernels." + f for f in ("BonusOf", "Scaled", "Total", "TotalAll", "MovingBound", "Swap", "Fused",
                                        "FusedVar", "FusedElement", "Rounded", "TwoLoops", "Before")],
    "declined": {"kernels.Order": "separate statements", "kernels.OneLine": ""},
    "declined_on": {"aarch64": {f"kernels.{f}": "fuses" for f in ("Fused", "FusedVar", "FusedElement")}},
    "edits": [
        edit("a line above", "kernels/kernels.go", "const Bonus = 3", "// (One line more.)\nconst Bonus = 3"),
        edit("a constant", "kernels/kernels.go", "const Bonus = 3", "const Bonus = 4", ["kernels.BonusOf"]),
        edit("a float constant", "kernels/kernels.go", "rate = 0.5", "rate = 0.25", ["kernels.Scaled"]),
        edit("a body", "kernels/kernels.go", "\tacc := int64(0)\n", "\tacc := int64(100)\n", ["kernels.Total"]),
        edit("a product no longer rounded", "kernels/fused.go", "s += float64(x * k)", "s += (x * k)",
             ["kernels.Rounded"], declined_on={"aarch64": {"kernels.Rounded": "fuses"}}),
    ],
    # The compiler fuses here too, since Go 1.25.
    "environments": [{"GOAMD64": "v3"}],
}

CASES["java"] = {
    "build": ["java", "bfa_native/Build.java"],
    "no_final_newline": "src/demo/Kernels.java",
    "files": {
        "src/demo/Kernels.java": '''\
package demo;

/** Kernels: @LATIN@. */
public final class Kernels {
    static final int BONUS = 3;
    static final double RATE = 0.5;

    private Kernels() {
    }

    public static long bonus(int[] xs) {
        long total = 0;
        for (int x : xs) {
            total += (long) x * BONUS;
        }
        return total;
    }

    public static double scaled(double[] xs) {
        double total = 0;
        for (double x : xs) {
            total += x * RATE;
        }
        return total;
    }

    public static long total(int[] xs) {
        long acc = 0;
        for (int x : xs) {
            acc += x;
        }
        return acc;
    }

    public static long totalAll(int[] xs) {
        long acc = 1;
        for (int x : xs) {
            acc += x;
        }
        return acc;
    }

    /** The body moves the bound. */
    public static int movingBound(int[] xs) {
        int n = 0;
        for (int i = 0; i < xs[0]; i++) {
            xs[0]--;
            n++;
        }
        return n;
    }

    /** Throws after it has written to both arrays. */
    public static int givesUp(int[] a, int[] b) {
        int n = 0;
        for (int i = 0; i < a.length; i++) {
            a[i] += 1;
            b[i] -= 1;
            n += 100 / a[i];
        }
        return n;
    }
}''',
        "src/demo/Main.java": '''\
package demo;

import java.util.Arrays;

public final class Main {
    public static void main(String[] args) throws Exception {
        int[] xs = {1, 2, 3, 4, 5};
        System.out.println("bonus " + Kernels.bonus(xs) + " scaled " + Kernels.scaled(new double[] {1, 2.5}));
        System.out.println("total " + Kernels.total(xs) + " " + Kernels.totalAll(xs));
        int[] a = {6, 0};
        System.out.println("moving " + Kernels.movingBound(a) + " " + Arrays.toString(a));
        for (int last : new int[] {3, -1}) {
            a = new int[] {1, 2, last, 9};
            int[] b = {5, 6, 7, 8};
            String r;
            try {
                r = "" + Kernels.givesUp(a, b);
            } catch (ArithmeticException e) {
                r = e.getMessage();
            }
            System.out.println("givesUp " + r + " " + Arrays.toString(a) + " " + Arrays.toString(b));
        }
        @STATUS@
    }
}
''',
        "src/demo/KernelsTest.java": '''\
package demo;

/** Tests need a library this project does not have here: nothing may compile them. */
class KernelsTest {
    @org.junit.jupiter.api.Test
    void total() {
    }
}
''',
    },
    "native": ["demo.Kernels." + f for f in ("bonus", "scaled", "total", "totalAll", "movingBound", "givesUp")],
    "edits": [
        edit("a line above", "src/demo/Kernels.java", "    static final int BONUS = 3;",
             "    // One line more.\n    static final int BONUS = 3;"),
        edit("a constant", "src/demo/Kernels.java", "BONUS = 3;", "BONUS = 4;", ["demo.Kernels.bonus"]),
        edit("a float constant", "src/demo/Kernels.java", "RATE = 0.5;", "RATE = 0.25;", ["demo.Kernels.scaled"]),
        edit("a body", "src/demo/Kernels.java", "        long acc = 0;\n", "        long acc = 100;\n",
             ["demo.Kernels.total"]),
    ],
}

CASES["csharp"] = {
    "build": ["sh", "bfa_native/build.sh"],
    "no_final_newline": "Kernels.cs",
    "files": {
        "packs.csproj": '''\
<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <OutputType>Exe</OutputType>
    <TargetFramework>net8.0</TargetFramework>
    <RollForward>Major</RollForward>
    <ImplicitUsings>enable</ImplicitUsings>
    <Nullable>disable</Nullable>
    <InvariantGlobalization>true</InvariantGlobalization>
    <RootNamespace>Packs</RootNamespace>
  </PropertyGroup>
</Project>
''',
        "Kernels.cs": '''\
// Kernels: @LATIN@.
namespace Packs;

public static class Kernels
{
    const int Bonus = 3;
    const double Rate = 0.5;
    static readonly int Fixed = 7;

    public static long BonusOf(int[] xs)
    {
        long total = 0;
        foreach (int x in xs)
        {
            total += x * (long)Bonus;
        }
        return total;
    }

    public static double Scaled(double[] xs)
    {
        double total = 0;
        foreach (double x in xs)
        {
            total += x * Rate;
        }
        return total;
    }

    public static long Total(int[] xs)
    {
        long acc = 0;
        foreach (int x in xs)
        {
            acc += x;
        }
        return acc;
    }

    public static long TotalAll(int[] xs)
    {
        long acc = 1;
        foreach (int x in xs)
        {
            acc += x;
        }
        return acc;
    }

    /// A `static readonly` field can differ from run to run.
    public static long FixedOf(int[] xs)
    {
        long total = 0;
        foreach (int x in xs)
        {
            total += x * (long)Fixed;
        }
        return total;
    }

    /// The body moves the bound.
    public static int MovingBound(int[] xs)
    {
        int n = 0;
        for (int i = 0; i < xs[0]; i++)
        {
            xs[0]--;
            n++;
        }
        return n;
    }

    /// An operand that wraps before the operation that uses it.
    public static int Wraps(int[] xs)
    {
        int h = 0;
        foreach (int x in xs)
        {
            h = ((x * 65599) + 7) % 1000 + (h ^ (x << 5));
        }
        return h;
    }

    /// Throws after it has written to both arrays.
    public static int GivesUp(int[] a, int[] b)
    {
        int n = 0;
        for (int i = 0; i < a.Length; i++)
        {
            a[i] += 1;
            b[i] -= 1;
            n += 100 / a[i];
        }
        return n;
    }
}''',
        "Program.cs": '''\
using Packs;

int[] xs = { 1, 2, 3, 4, 5 };
Console.WriteLine($"bonus {Kernels.BonusOf(xs)} scaled {Kernels.Scaled(new[] { 1, 2.5 })}");
Console.WriteLine($"total {Kernels.Total(xs)} {Kernels.TotalAll(xs)} fixed {Kernels.FixedOf(xs)}");
int[] a = { 6, 0 };
Console.WriteLine($"moving {Kernels.MovingBound(a)} {string.Join(",", a)}");
Console.WriteLine($"wraps {Kernels.Wraps(new[] { 1, 40000, -70000, int.MaxValue, int.MinValue })}");
foreach (int last in new[] { 3, -1 })
{
    a = new[] { 1, 2, last, 9 };
    int[] b = { 5, 6, 7, 8 };
    string r;
    try
    {
        r = Kernels.GivesUp(a, b).ToString();
    }
    catch (DivideByZeroException)
    {
        r = "DivideByZeroException";
    }
    Console.WriteLine($"givesUp {r} {string.Join(",", a)} {string.Join(",", b)}");
}
@STATUS@
''',
    },
    "native": ["Packs.Kernels." + f for f in ("BonusOf", "Scaled", "Total", "TotalAll", "MovingBound", "Wraps", "GivesUp")],
    "declined": {"Packs.Kernels.FixedOf": "Fixed"},
    "edits": [
        edit("a line above", "Kernels.cs", "    const int Bonus = 3;", "    // One line more.\n    const int Bonus = 3;"),
        edit("a constant", "Kernels.cs", "Bonus = 3;", "Bonus = 4;", ["Packs.Kernels.BonusOf"]),
        edit("a float constant", "Kernels.cs", "Rate = 0.5;", "Rate = 0.25;", ["Packs.Kernels.Scaled"]),
        edit("a body", "Kernels.cs", "        long acc = 0;\n", "        long acc = 100;\n", ["Packs.Kernels.Total"]),
    ],
}

_C_BODY = '''\
/* A constant from everywhere C has them. */
long bonus(const long *xs, size_t n) {
    long total = 0;
    for (size_t i = 0; i < n; i++) {
        total += xs[i] * BONUS;
    }
    return total;
}

long twice(const long *xs, size_t n) {
    long total = 0;
    for (size_t i = 0; i < n; i++) {
        total += TWICE(xs[i]);
    }
    return total;
}

long capped(const long *xs, size_t n) {
    long total = 0;
    for (size_t i = 0; i < n; i++) {
        total += xs[i] < CAP ? xs[i] : CAP;
    }
    return total;
}

long stepped(const long *xs, size_t n) {
    long total = 0;
    for (size_t i = 0; i < n; i += STEP) {
        total += xs[i];
    }
    return total;
}
@FF@
long total(const long *xs, size_t n) {
    long acc = 0;
    for (size_t i = 0; i < n; i++) {
        acc += xs[i];
    }
    return acc;
}

long total_all(const long *xs, size_t n) {
    long acc = 1;
    for (size_t i = 0; i < n; i++) {
        acc += xs[i];
    }
    return acc;
}

/* The body moves the bound. */
long moving_bound(long *xs, size_t n) {
    long moves = 0;
    if (n == 0) {
        return 0;
    }
    for (long i = 0; i < xs[0]; i++) {
        xs[0]--;
        moves++;
    }
    return moves;
}

/* A project's own type names. */
real drift(const real *xs, size_t n, real start) {
    real s = start;
    for (size_t i = 0; i < n; i++) {
        s += xs[i];
    }
    return s;
}

long spaces(const byte *s, size_t n) {
    long c = 0;
    for (size_t i = 0; i < n; i++) {
        if (s[i] == ' ') {
            c++;
        }
    }
    return c;
}

/* '\\xff' is negative where char is signed. */
int marks(int n) {
    int s = 0;
    for (int i = 0; i < n; i++) {
        s += '\\xff';
    }
    return s;
}

/* k wraps below zero after both arrays were written: the kernel gives up. */
size_t gives_up(double *a, long *b, size_t n, size_t k) {
    for (size_t i = 0; i < n; i++) {
        a[i] += 1.0;
        b[i] -= 1;
        k -= 1;
    }
    return k;
}'''

_C_MAIN = '''\
    long xs[] = {1, 2, 3, 4, 50};
    printf("bonus %ld twice %ld capped %ld stepped %ld\\n", bonus(xs, 5), twice(xs, 5), capped(xs, 5), stepped(xs, 5));
    printf("total %ld %ld marks %d\\n", total(xs, 5), total_all(xs, 5), marks(4));
    double fs[] = {0.1, 0.2, 0.3};
    real rs[] = {(real)1.5, (real)2.5, (real)3.5};
    printf("drift %.17g spaces %ld\\n", (double)drift(rs, 3, (real)fs[0]), spaces((const byte *)"a b c", 5));
    long m[] = {6, 0};
    long moves = moving_bound(m, 2);
    printf("moving %ld %ld %ld\\n", moves, m[0], m[1]);
    for (size_t k = 2; k < 20; k += 10) {
        double a[] = {1, 2, 3, 4};
        long b[] = {5, 6, 7, 8};
        size_t left = gives_up(a, b, 4, k);
        printf("gives_up %zu: %g %g %g %g, %ld %ld %ld %ld\\n", left, a[0], a[1], a[2], a[3], b[0], b[1], b[2], b[3]);
    }
'''

_C_PROTOTYPES = '''\
long bonus(const long *xs, size_t n);
long twice(const long *xs, size_t n);
long capped(const long *xs, size_t n);
long stepped(const long *xs, size_t n);
long total(const long *xs, size_t n);
long total_all(const long *xs, size_t n);
long moving_bound(long *xs, size_t n);
real drift(const real *xs, size_t n, real start);
long spaces(const byte *s, size_t n);
int marks(int n);
size_t gives_up(double *a, long *b, size_t n, size_t k);
'''

_C_FUNCTIONS = ("bonus", "twice", "total", "total_all", "moving_bound", "drift", "spaces", "gives_up")

CASES["c"] = {
    "build": ["python3", "bfa_native/build.py"],
    "no_final_newline": "kernels.c",
    "files": {
        "kernels.h": "#include <stddef.h>\n\n#define CAP 10\ntypedef double real;\ntypedef unsigned char byte;\n\n"
                     + _C_PROTOTYPES,
        "kernels.c": '/* Kernels: @LATIN@. */\n#include "kernels.h"\n\n#define BONUS 3\n#define TWICE(x) ((x) * 2)\n'
                     "enum { STEP = 2 };\n\n" + _C_BODY,
        "main.c": "@EXTRA@#include <stdio.h>\n\n#include \"kernels.h\"\n\nint main(void) {\n" + _C_MAIN
                  + "    @STATUS@\n    return 0;\n}\n",
    },
    "native": ["kernels." + f for f in (*_C_FUNCTIONS, "capped", "marks")],
    "declined": {"kernels.stepped": "enum constant"},
    "edits": [
        edit("a line above", "kernels.c", "#define BONUS 3", "/* One line more. */\n#define BONUS 3"),
        edit("a macro", "kernels.c", "#define BONUS 3", "#define BONUS 4", ["kernels.bonus"]),
        edit("a macro with arguments", "kernels.c", "((x) * 2)", "((x) * 20)", ["kernels.twice"]),
        edit("a macro in a header", "kernels.h", "#define CAP 10", "#define CAP 20", ["kernels.capped"]),
        edit("a typedef in a header", "kernels.h", "typedef double real;", "typedef long real;", ["kernels.drift"]),
        edit("a body", "kernels.c", "    long acc = 0;\n", "    long acc = 100;\n", ["kernels.total"]),
    ],
}

CASES["cpp"] = {
    "build": ["python3", "bfa_native/build.py"],
    "no_final_newline": "kernels.cpp",
    "files": {
        "kernels.hpp": "#include <cstddef>\n#include <vector>\n\ninline constexpr long CAP = 10;\nusing byte = unsigned char;\n"
                       "\nnamespace kern {\nusing real = double;\n"
                       + _C_PROTOTYPES.replace("size_t", "std::size_t")
                       + "double mean(const std::vector<real> &xs);\n}\n",
        "kernels.cpp": '// Kernels: @LATIN@.\n#include "kernels.hpp"\n\n#define BONUS 3\n#define TWICE(x) ((x) * 2)\n'
                       "constexpr std::size_t STEP = 2;\n\nnamespace kern {\n\n"
                       + _C_BODY.replace("size_t", "std::size_t") + '''

double mean(const std::vector<real> &xs) {
    real s = 0;
    for (std::size_t i = 0; i < xs.size(); ++i) {
        s += xs[i];
    }
    return xs.empty() ? 0 : s / static_cast<real>(xs.size());
}

}  // namespace kern''',
        "main.cpp": "@EXTRA@#include <cstdio>\n\n#include \"kernels.hpp\"\n\nusing namespace kern;\n\nint main() {\n"
                    + _C_MAIN.replace("size_t", "std::size_t") + '    std::printf("mean %g\\n", mean({1, (real)2.5, 4}));\n'
                    + "    @STATUS@\n    return 0;\n}\n",
    },
    "native": ["kernels.kern." + f for f in (*_C_FUNCTIONS, "mean")],
    "declined": {"kernels.kern.capped": "not a parameter or a local", "kernels.kern.stepped": "not a parameter or a local",
                 "kernels.kern.marks": "a character outside ASCII"},
    "edits": [
        edit("a line above", "kernels.cpp", "#define BONUS 3", "// One line more.\n#define BONUS 3"),
        edit("a macro", "kernels.cpp", "#define BONUS 3", "#define BONUS 4", ["kernels.kern.bonus"]),
        edit("a macro with arguments", "kernels.cpp", "((x) * 2)", "((x) * 20)", ["kernels.kern.twice"]),
        edit("a type in a header", "kernels.hpp", "using real = double;", "using real = long;",
             ["kernels.kern.drift", "kernels.kern.mean"]),
        edit("a body", "kernels.cpp", "    long acc = 0;\n", "    long acc = 100;\n", ["kernels.kern.total"]),
    ],
}

CASES["rust"] = {
    "build": None,
    "no_final_newline": "src/kernels.rs",
    "files": {
        "Cargo.toml": '''\
[package]
name = "packs"
version = "0.1.0"
edition = "2021"
publish = false

[dependencies]
more-packs = { path = "crates/more" }

[workspace]
members = ["crates/*"]

[workspace.package]
edition = "2024"

[workspace.lints.rust]
missing_docs = "deny"
''',
        ".cargo/config.toml": "[build]\nrustflags = [\"--cfg\", \"packs\"]\n",
        # a member with its own library, and one that does not build here: the runner leaves it out
        "crates/more/Cargo.toml": '''\
[package]
name = "more-packs"
version = "0.1.0"
edition.workspace = true
publish = false

[lints]
workspace = true
''',
        "crates/more/src/lib.rs": '''\
//! A member of the workspace.

const SCALE: i64 = 5;

/// Its ids start with the library's name.
pub fn scaled_sum(xs: &[i64]) -> i64 {
    let mut total = 0i64;
    for &x in xs {
        total = total.wrapping_add(x.wrapping_mul(SCALE));
    }
    total
}
''',
        "crates/elsewhere/Cargo.toml": "[package]\nname = \"elsewhere\"\nversion = \"0.1.0\"\nedition.workspace = true\n",
        "crates/elsewhere/src/lib.rs": "compile_error!(\"not for this system\");\n",
        "src/lib.rs": '''\
pub mod kernels;

#[cfg(not(packs))]
compile_error!("built without this project's .cargo/config.toml");
''',
        "src/kernels.rs": '''\
//! Kernels: @LATIN@.

const BONUS: i64 = 3;
const RATE: f64 = 0.5;
const STEP: usize = 2;

pub fn bonus(xs: &[i64]) -> i64 {
    let mut total = 0i64;
    for &x in xs {
        total = total.wrapping_add(x.wrapping_mul(BONUS));
    }
    total
}

pub fn scaled(xs: &[f64]) -> f64 {
    let mut total = 0.0;
    for &x in xs {
        total += x * RATE;
    }
    total
}

pub fn stepped(xs: &[i64]) -> i64 {
    let mut total = 0i64;
    let mut i = 0;
    while i < xs.len() {
        total = total.wrapping_add(xs[i]);
        i += STEP;
    }
    total
}

pub fn total(xs: &[i64]) -> i64 {
    let mut acc = 0i64;
    for &x in xs {
        acc = acc.wrapping_add(x);
    }
    acc
}

pub fn total_all(xs: &[i64]) -> i64 {
    let mut acc = 1i64;
    for &x in xs {
        acc = acc.wrapping_add(x);
    }
    acc
}

/// The body moves the bound.
pub fn moving_bound(xs: &mut [i64]) -> i64 {
    let mut n = 0;
    while n < xs[0] {
        xs[0] -= 1;
        n += 1;
    }
    n
}

/// Panics after it has written to both slices.
pub fn gives_up(a: &mut [i64], b: &mut [i64]) -> i64 {
    let mut n = 0i64;
    for i in 0..a.len() {
        a[i] += 1;
        b[i] -= 1;
        n = n.wrapping_add(100 / a[i]);
    }
    n
}''',
        "src/main.rs": '''\
use packs::kernels;

fn main() {
    let xs = [1i64, 2, 3, 4, 5];
    println!("bonus {} scaled {} stepped {}", kernels::bonus(&xs), kernels::scaled(&[1.0, 2.5]), kernels::stepped(&xs));
    println!("total {} {}", kernels::total(&xs), kernels::total_all(&xs));
    println!("scaled_sum {}", more_packs::scaled_sum(&xs));
    let mut a = [6i64, 0];
    println!("moving {} {:?}", kernels::moving_bound(&mut a), a);
    std::panic::set_hook(Box::new(|_| {}));
    for last in [3i64, -1] {
        let (mut a, mut b) = ([1, 2, last, 9], [5i64, 6, 7, 8]);
        let r = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| kernels::gives_up(&mut a, &mut b)));
        println!("gives_up {:?} {:?} {:?}", r.ok(), a, b);
    }
    @STATUS@
}
''',
    },
    "native": ["more_packs.scaled_sum"] + ["kernels." + f for f in (
        "bonus", "scaled", "stepped", "total", "total_all", "moving_bound", "gives_up")],
    "edits": [
        edit("a constant of a member", "crates/more/src/lib.rs", "SCALE: i64 = 5;", "SCALE: i64 = 6;",
             ["more_packs.scaled_sum"]),
        edit("a line above", "src/kernels.rs", "const BONUS: i64 = 3;", "// One line more.\nconst BONUS: i64 = 3;"),
        edit("a constant", "src/kernels.rs", "BONUS: i64 = 3;", "BONUS: i64 = 4;", ["kernels.bonus"]),
        edit("a float constant", "src/kernels.rs", "RATE: f64 = 0.5;", "RATE: f64 = 0.25;", ["kernels.scaled"]),
        edit("a constant step", "src/kernels.rs", "STEP: usize = 2;", "STEP: usize = 3;", ["kernels.stepped"]),
        edit("a body", "src/kernels.rs", "    let mut acc = 0i64;\n", "    let mut acc = 100i64;\n", ["kernels.total"]),
    ],
}


# Two libraries that differ in a constant (@K@: 3 and 4) and are ported one by one, in the folders lib.3 and lib.4,
# and the program beside them that uses both. `run`: how, where RECIPES does not say it. Their names are as equal as
# the language allows.
LIBRARIES = {}

LIBRARIES["python"] = {
    "library": {"kernels.py": '''\
def bonus(xs: list[int]) -> int:
    total = 0
    for x in xs:
        total += x * @K@
    return total
'''},
    "app": {"main.py": '''\
import importlib.util
import os
import sys

sys.setdlopenflags(sys.getdlopenflags() | os.RTLD_GLOBAL)  # as some programs load their extensions


def load(lib):
    spec = importlib.util.spec_from_file_location(f"kernels{lib}", f"../lib.{lib}/kernels.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


print("bonus", load(3).bonus([1, 2, 3]), load(4).bonus([1, 2, 3]))
for name, module in list(sys.modules.items()):
    if name.startswith("bfa:") and name.endswith(".bfa_native"):
        for f, s in module.status().items():
            print("BFA", f, s.get("calls", 0), s.get("fallbacks", 0), s["state"])
'''},
}

LIBRARIES["ruby"] = {
    "library": {"kernels.rb": '''\
module Kernels@K@
  #: (Array[Integer]) -> Integer
  def self.bonus(xs)
    total = 0
    xs.each { |x| total += x * @K@ }
    total
  end
end
'''},
    "app": {"main.rb": '''\
require_relative "../lib.3/kernels"
require_relative "../lib.4/kernels"

puts "bonus #{Kernels3.bonus([1, 2, 3])} #{Kernels4.bonus([1, 2, 3])}"
BfaNative.status.each { |f, s| puts "BFA #{f} #{s["calls"].to_i} #{s["fallbacks"].to_i} #{s["state"]}" }
'''},
}

LIBRARIES["javascript"] = {
    "library": {"kernels.js": '''\
/**
 * @param {Float64Array} xs
 * @returns {number}
 */
function bonus(xs) {
  let total = 0;
  for (let i = 0; i < xs.length; i++) total += xs[i] * @K@;
  return total;
}

module.exports = { bonus };
'''},
    "app": {"main.js": '''\
const [one, two] = [3, 4].map((k) => require(`../lib.${k}/kernels.js`));
const xs = Float64Array.of(1, 2, 3);
console.log('bonus', one.bonus(xs), two.bonus(xs));
for (const k of [3, 4]) {
  const { status } = require(`../lib.${k}/bfa_native/bfa_native.js`);
  for (const [f, s] of Object.entries(status())) console.log('BFA', f, s.calls || 0, s.fallbacks || 0, s.state);
}
'''},
}

LIBRARIES["lua"] = {
    "library": {"kernels.lua": '''\
local M = {}

---@param xs integer[]
---@return integer
function M.bonus(xs)
  local total = 0
  for i = 1, #xs do
    total = total + xs[i] * @K@
  end
  return total
end

return M
'''},
    "app": {"main.lua": '''\
local one, two = dofile("../lib.3/kernels.lua"), dofile("../lib.4/kernels.lua")
print("bonus", one.bonus({1, 2, 3}), two.bonus({1, 2, 3}))
for name, bfa in pairs(package.loaded) do
  if name:find("^bfa_native:") then
    for f, s in pairs(bfa.status()) do
      print("BFA " .. f .. " " .. (s.calls or 0) .. " " .. (s.fallbacks or 0) .. " " .. s.state)
    end
  end
end
'''},
}

LIBRARIES["php"] = {
    "library": {"kernels.php": '''\
<?php

declare(strict_types=1);

namespace Lib@K@;

/** @param int[] $xs */
function bonus(array $xs): int
{
    $total = 0;
    foreach ($xs as $x) {
        $total += $x * @K@;
    }
    return $total;
}
'''},
    "app": {"main.php": '''\
<?php

declare(strict_types=1);

require __DIR__ . '/../lib.3/kernels.php';
require __DIR__ . '/../lib.4/kernels.php';

echo 'bonus ', Lib3\\bonus([1, 2, 3]), ' ', Lib4\\bonus([1, 2, 3]), "\\n";
foreach (BfaNative::status() as $f => $s) {
    echo "BFA $f ", $s["calls"] ?? 0, " ", $s["fallbacks"] ?? 0, " ", $s["state"], "\\n";
}
'''},
}

LIBRARIES["r"] = {
    "library": {"kernels.R": '''\
bonus <- function(xs) {
  stopifnot(is.integer(xs))
  total <- 0L
  for (x in xs) total <- total + x * @K@L
  total
}
'''},
    "app": {"main.R": '''\
one <- new.env()
two <- new.env()
sys.source("../lib.3/kernels.R", one)
source("../lib.4/kernels.R", two)
xs <- c(1L, 2L, 3L)
cat("bonus", one$bonus(xs), two$bonus(xs), "\\n")
for (name in grep("^bfa.native:", names(options()), value = TRUE)) {
  st <- getOption(name)$status_of()
  for (f in names(st)) cat("BFA", f, max(0, st[[f]]$calls), max(0, st[[f]]$fallbacks), st[[f]]$state, "\\n")
}
'''},
}

LIBRARIES["go"] = {
    "library": {
        "go.mod": "module example.com/lib@K@\n\ngo 1.21\n",
        "kernels.go": '''\
package kernels

func BonusOf(xs []int64) int64 {
	var total int64
	for _, x := range xs {
		total += x * @K@
	}
	return total
}
'''},
    "app": {
        "go.mod": '''\
module example.com/app

go 1.21

require (
	example.com/lib3 v0.0.0
	example.com/lib4 v0.0.0
)

replace (
	example.com/lib3 => ../lib.3
	example.com/lib4 => ../lib.4
)
''',
        "main.go": '''\
package main

import (
	"fmt"

	one "example.com/lib3"
	native1 "example.com/lib3/bfa_native"
	two "example.com/lib4"
	native2 "example.com/lib4/bfa_native"
)

func main() {
	xs := []int64{1, 2, 3}
	fmt.Println("bonus", one.BonusOf(xs), two.BonusOf(xs))
	for _, status := range []map[string]map[string]interface{}{native1.Status(), native2.Status()} {
		for f, s := range status {
			fmt.Println("BFA", f, s["calls"], s["fallbacks"], s["state"])
		}
	}
}
'''},
}

LIBRARIES["java"] = {
    "library": {"src/lib@K@/Kernels.java": '''\
package lib@K@;

public final class Kernels {
    public static long bonus(int[] xs) {
        long total = 0;
        for (int x : xs) {
            total += (long) x * @K@;
        }
        return total;
    }
}
'''},
    "app": {"src/app/Main.java": '''\
package app;

public final class Main {
    public static void main(String[] args) throws Exception {
        int[] xs = {1, 2, 3};
        System.out.println("bonus " + lib3.Kernels.bonus(xs) + " " + lib4.Kernels.bonus(xs));
        for (String lib : new String[] {"lib3", "lib4"}) {
            var runtime = Class.forName(lib + ".Kernels$BfaKernels").getDeclaredField("runtime");
            runtime.setAccessible(true);
            Class<?> found = (Class<?>) runtime.get(null);
            System.out.println("BFA " + found.getMethod("status").invoke(null));
        }
    }
}
'''},
    "run": "for d in ../lib.3 ../lib.4; do mkdir -p $d/target; javac -d $d/target $d/src/*/*.java; done; mkdir -p target; "
           "javac -cp ../lib.3/target:../lib.4/target -d target src/app/Main.java; "
           "java -cp ../lib.3/target:../lib.4/target:target app.Main",
}

_CSPROJ = '''\
<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <TargetFramework>net8.0</TargetFramework>
    <ImplicitUsings>enable</ImplicitUsings>
@MORE@</Project>
'''

LIBRARIES["csharp"] = {
    "library": {
        "Lib@K@.csproj": _CSPROJ.replace("@MORE@", "  </PropertyGroup>\n"),
        "Kernels.cs": '''\
namespace Lib@K@;

public static class Kernels
{
    public static long BonusOf(int[] xs)
    {
        long total = 0;
        foreach (int x in xs)
        {
            total += (long)x * @K@;
        }
        return total;
    }
}
'''},
    "app": {
        "app.csproj": _CSPROJ.replace("@MORE@", '''\
    <OutputType>Exe</OutputType>
    <RollForward>Major</RollForward>
    <InvariantGlobalization>true</InvariantGlobalization>
  </PropertyGroup>
  <ItemGroup>
    <ProjectReference Include="../lib.3/Lib3.csproj" />
    <ProjectReference Include="../lib.4/Lib4.csproj" />
  </ItemGroup>
'''),
        "Program.cs": '''\
using System.Reflection;

int[] xs = { 1, 2, 3 };
Console.WriteLine($"bonus {Lib3.Kernels.BonusOf(xs)} {Lib4.Kernels.BonusOf(xs)}");
foreach (Type t in new[] { typeof(Lib3.Kernels), typeof(Lib4.Kernels) })
{
    var status = t.Assembly.GetType("BfaNative.Runtime")
        .GetMethod("Status", BindingFlags.Static | BindingFlags.Public | BindingFlags.NonPublic);
    Console.WriteLine("BFA " + status.Invoke(null, null));
}
'''},
}

# Built with the warnings that strict projects turn into errors.
for _lang, _ext, _cc, _extern in (("c", "c", "${CC:-cc}", ""), ("cpp", "cpp", "${CXX:-c++} -std=c++20 -Wold-style-cast", 'extern "C" ')):
    LIBRARIES[_lang] = {
        "library": {
            f"kernels.{_ext}": '''\
#include <stddef.h>

static size_t bonus(const long *xs, size_t n) {
    size_t total = 0;
    for (size_t i = 0; i < n; i++) {
        if (xs[i] > 0) {
            total += (i + 1) * @K@;
        }
    }
    return total;
}

@EXTERN@size_t bonus_@K@(const long *xs, size_t n);
@EXTERN@size_t bonus_@K@(const long *xs, size_t n) {
    return bonus(xs, n);
}
'''.replace("@EXTERN@", _extern),
            f"status.{_ext}": f'''\
#include <stdio.h>
#if __has_include("bfa_native/_build/kernels_{_ext}.h")
#include "bfa_native/_build/kernels_{_ext}.h"
{_extern}void status_@K@(void) {{
    long long o[3] = {{0, 0, 0}};
    bfa_stats_bfa_kernels_bonus(o);
    printf("BFA kernels.bonus %lld %lld %s\\n", o[0], o[1], o[2] == 2 ? "disabled" : "native");
}}
#endif
'''},
        "app": {f"main.{_ext}": f'''\
#include <stddef.h>
#include <stdio.h>

{_extern}size_t bonus_3(const long *xs, size_t n);
{_extern}size_t bonus_4(const long *xs, size_t n);
{_extern}void status_3(void);
{_extern}void status_4(void);

int main(void) {{
    long xs[] = {{1, 2, 3}};
    printf("bonus %zu %zu\\n", bonus_3(xs, 3), bonus_4(xs, 3));
    status_3();
    status_4();
}}
'''},
        "run": f"{_cc} -O2 -Wall -Wextra -Wpedantic -Wshadow -Wconversion -Wsign-conversion -Werror -o main.exe "
               f"main.{_ext} ../lib.3/*.{_ext} ../lib.4/*.{_ext} -lm; ./main.exe",
    }

# Two versions of one crate.
LIBRARIES["rust"] = {
    "library": {
        "Cargo.toml": '[package]\nname = "kern"\nversion = "0.@K@.0"\nedition = "2021"\npublish = false\n',
        "src/lib.rs": "pub mod kernels;\n",
        "src/kernels.rs": '''\
pub fn bonus(xs: &[i64]) -> i64 {
    let mut total = 0i64;
    for &x in xs {
        total = total.wrapping_add(x.wrapping_mul(@K@));
    }
    total
}
'''},
    "app": {
        "Cargo.toml": '''\
[package]
name = "app"
version = "0.1.0"
edition = "2021"
publish = false

[dependencies]
one = { package = "kern", path = "../lib.3" }
two = { package = "kern", path = "../lib.4" }
''',
        "src/main.rs": '''\
fn main() {
    let xs = [1i64, 2, 3];
    println!("bonus {} {}", one::kernels::bonus(&xs), two::kernels::bonus(&xs));
    for (f, state, calls, fallbacks) in one::kernels::bfa_native::status() {
        println!("BFA {f} {calls} {fallbacks} {state}");
    }
    for (f, state, calls, fallbacks) in two::kernels::bfa_native::status() {
        println!("BFA {f} {calls} {fallbacks} {state}");
    }
}
'''},
}


# One ported library (in the folder lib) that a program beside it loads twice, and then gives one copy other
# constants, where the language can: every copy answers for itself. `want`: what the program prints.
COPIES = {}
CONSTANTS = ["18 18", "24 18", "18 24"]  # in copy 1 and copy 2: 3 and 3, 4 and 3, 3 and 4

COPIES["python"] = {
    "library": {"kernels.py": '''\
BONUS = 3


def bonus(xs: list[int]) -> int:
    total = 0
    for x in xs:
        total += x * BONUS
    return total
'''},
    "app": {"main.py": '''\
import importlib.util
import os
import sys

os.symlink("../lib", "link")


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


a, b = load("a", "../lib/kernels.py"), load("b", "link/kernels.py")
for a.BONUS, b.BONUS in ((3, 3), (4, 3), (3, 4)):
    print(a.bonus([1, 2, 3]), b.bonus([1, 2, 3]))
for f, s in sys.modules["bfa_native"].status().items():
    print("BFA", f, s["calls"], s["fallbacks"], s["state"])
'''},
    "want": CONSTANTS,
}

COPIES["ruby"] = {
    "library": {"kernels.rb": '''\
module Kernels
  BONUS = 3

  #: (Array[Integer]) -> Integer
  def self.bonus(xs)
    total = 0
    xs.each { |x| total += x * BONUS }
    total
  end
end
'''},
    "app": {"main.rb": '''\
require_relative "../lib/kernels"
one = Object.send(:remove_const, :Kernels)
load File.expand_path("../lib/kernels.rb", __dir__)
[[3, 3], [4, 3], [3, 4]].each do |ks|
  [one, Kernels].zip(ks) do |m, k|
    m.send(:remove_const, :BONUS)
    m.const_set(:BONUS, k)
  end
  puts [one, Kernels].map { |m| m.bonus([1, 2, 3]) }.join(" ")
end
BfaNative.status.each { |f, s| puts "BFA #{f} #{s["calls"].to_i} #{s["fallbacks"].to_i} #{s["state"]}" }
'''},
    "want": CONSTANTS,
}

COPIES["lua"] = {
    "library": {"kernels.lua": '''\
local M = {}
local BONUS = 3

---@param xs integer[]
---@return integer
function M.bonus(xs)
  local total = 0
  for i = 1, #xs do
    total = total + xs[i] * BONUS
  end
  return total
end

function M.set(k) BONUS = k end

return M
'''},
    "app": {"main.lua": '''\
local one, two = dofile("../lib/kernels.lua"), dofile("../lib/kernels.lua")
for _, k in ipairs({{3, 3}, {4, 3}, {3, 4}}) do
  one.set(k[1])
  two.set(k[2])
  print(one.bonus({1, 2, 3}) .. " " .. two.bonus({1, 2, 3}))
end
for f, s in pairs(require("bfa_native").status()) do
  print("BFA " .. f .. " " .. (s.calls or 0) .. " " .. (s.fallbacks or 0) .. " " .. s.state)
end
'''},
    "want": CONSTANTS,
}

COPIES["r"] = {
    "library": {"kernels.R": '''\
BONUS <- 3L

bonus <- function(xs) {
  stopifnot(is.integer(xs))
  total <- 0L
  for (x in xs) total <- total + x * BONUS
  total
}
'''},
    "app": {"main.R": '''\
one <- new.env()
two <- new.env()
sys.source("../lib/kernels.R", one)
sys.source("../lib/kernels.R", two)
xs <- c(1L, 2L, 3L)
for (k in list(c(3L, 3L), c(4L, 3L), c(3L, 4L))) {
  one$BONUS <- k[1L]
  two$BONUS <- k[2L]
  cat(one$bonus(xs), " ", two$bonus(xs), "\\n", sep = "")
}
st <- getOption("bfa.native")$status_of()
for (f in names(st)) cat("BFA", f, max(0, st[[f]]$calls), max(0, st[[f]]$fallbacks), st[[f]]$state, "\\n")
'''},
    "want": CONSTANTS,
}

COPIES["javascript"] = {
    "library": {"kernels.js": '''\
const BONUS = 3;

/**
 * @param {Float64Array} xs
 * @returns {number}
 */
function bonus(xs) {
  let total = 0;
  for (let i = 0; i < xs.length; i++) total += xs[i] * BONUS;
  return total;
}

module.exports = { bonus };
'''},
    "app": {"main.js": '''\
const vm = require('vm');
const file = require.resolve('../lib/kernels.js');
const text = `(function (module, require, __filename) {${require('fs').readFileSync(file, 'utf8')}\\n})`;

// Every copy in a context of its own, as test runners do it: errors are of the context's own classes.
function load() {
  const context = vm.createContext({});
  const module = { exports: {} };
  vm.runInContext(text, context)(module, require('module').createRequire(file), file);
  return [module.exports.bonus, vm.runInContext('TypeError', context)];
}

const copies = [load(), load()];
console.log(copies.map(([bonus]) => bonus(Float64Array.of(1, 2, 3))).join(' '));
console.log(copies.map(([bonus, error]) => {
  try {
    return bonus(null);
  } catch (e) {
    return e instanceof error;
  }
}).join(' '));
for (const [f, s] of Object.entries(require('../lib/bfa_native/bfa_native.js').status())) {
  console.log('BFA', f, s.calls || 0, s.fallbacks || 0, s.state);
}
'''},
    "want": ["18 18", "true true"],
}


# What a program does with functions other than calling them: ask what they are, send them to other processes,
# save them. The program prints what it prints with the library as it was written.
VALUES = {}

VALUES["python"] = {
    "library": {"kernels.py": '''\
def bonus(xs: list[int], k: int) -> int:
    """Each times k — the sum."""
    total = 0
    for x in xs:
        total += x * k
    return total
'''},
    "app": {"main.py": '''\
import functools
import inspect
import multiprocessing
import pickle
import subprocess
import sys

sys.path.insert(0, "../lib")

ELSEWHERE = """
import pickle, sys
sys.path.insert(0, "../lib")
f = pickle.loads(bytes.fromhex(sys.argv[1]))
print(f([1, 2, 3], 3), *(s["state"] for s in sys.modules["bfa_native"].status().values()))
"""

if __name__ == "__main__":
    import kernels

    f = kernels.bonus
    print(f.__module__, f.__name__, f.__qualname__, list(inspect.signature(f).parameters), f.__doc__)
    print(functools.partial(f, k=3)([1, 2, 3]), functools.wraps(f)(lambda: 0).__name__)
    print(subprocess.run([sys.executable, "-c", ELSEWHERE, pickle.dumps(f).hex()], text=True, stdout=-1).stdout.strip())
    for how in ("fork", "spawn"):
        with multiprocessing.get_context(how).Pool(1) as pool:
            print(pool.starmap(f, [([1], 3), ([2], 3)]))
    for f, s in sys.modules["bfa_native"].status().items():
        print("BFA", f, s["calls"], s["fallbacks"], s["state"])
'''},
    "want": ["kernels bonus bonus ['xs', 'k'] Each times k — the sum.", "18 bonus", "18 native", "[3, 6]", "[3, 6]"],
}

VALUES["ruby"] = {
    "library": {"kernels.rb": '''\
module Kernels
  #: (Array[Integer], Integer) -> Integer
  def self.bonus(xs, k)
    total = 0
    xs.each { |x| total += x * k }
    total
  end
end
'''},
    "app": {"main.rb": '''\
require_relative "../lib/kernels"
f = Kernels.method(:bonus)
puts [f.name, f.arity, f.parameters.map(&:first), f.to_proc.arity].join(" ")
puts [f.curry[[1, 2, 3]][3], (f >> :-@.to_proc).call([1, 2, 3], 3), *[[1, 2, 3]].each.with_index(3).map(&f)].join(" ")
begin
  Kernels.bonus([1])
rescue ArgumentError => e
  puts e.message
end
BfaNative.status.each { |f, s| puts "BFA #{f} #{s["calls"].to_i} #{s["fallbacks"].to_i} #{s["state"]}" }
'''},
    "want": ["bonus 2 req req 2", "18 -18 18", "wrong number of arguments (given 1, expected 2)"],
}

VALUES["javascript"] = {
    "library": {"kernels.js": '''\
/**
 * @param {Float64Array} xs
 * @param {number} k
 * @returns {number}
 */
function bonus(xs, k) {
  let total = 0;
  for (let i = 0; i < xs.length; i++) total += xs[i] * k;
  return total;
}
bonus.unit = 'points';

module.exports = { bonus, rename(unit) { bonus.unit = unit; } };
'''},
    "app": {"main.js": '''\
const { bonus, rename } = require('../lib/kernels.js');
const xs = Float64Array.of(1, 2, 3);
console.log(bonus.name, bonus.length, bonus.unit, Object.keys(bonus).join());
rename('cents');
console.log(bonus.unit, bonus.call(null, xs, 3), bonus.bind(null, xs)(3));
console.log(new Function(`return (${bonus})`)()(xs, 3));  // as those do who run a function in a worker
for (const [f, s] of Object.entries(require('../lib/bfa_native/bfa_native.js').status())) {
  console.log('BFA', f, s.calls || 0, s.fallbacks || 0, s.state);
}
'''},
    "want": ["bonus 2 points unit", "cents 18 18", "18"],
}

VALUES["r"] = {
    "library": {"kernels.R": '''\
bonus <- function(xs, r) {
  stopifnot(is.double(xs), is.double(r), length(r) == 1L)
  total <- 0
  for (x in xs) total <- total + x * r
  total
}
'''},
    "app": {"main.R": '''\
source("../lib/kernels.R")
xs <- c(1, 2, 3)
state <- function() getOption("bfa.native")$status_of()[[1L]]$state
cat(names(formals(bonus)), bonus(r = 3, xs = xs), do.call(bonus, list(xs, 3)), "\\n")
cat(bonus(c(1, NA), 3), bonus(c(1, NaN), 3), bonus(xs, NaN), "\\n")
cat(tryCatch(bonus(xs), error = conditionMessage), "\\n")
cat(unserialize(serialize(bonus, NULL))(xs, 3), "\\n")
save(bonus, xs, state, file = "saved.RData")
file <- if (.Platform$OS.type == "windows") "Rscript.exe" else "Rscript"
there <- c("-e", shQuote("load('saved.RData'); cat(bonus(xs, 3), state())"))
cat(system2(file.path(R.home("bin"), file), there, stdout = TRUE), "\\n")
st <- getOption("bfa.native")$status_of()
for (f in names(st)) cat("BFA", f, max(0, st[[f]]$calls), max(0, st[[f]]$fallbacks), st[[f]]$state, "\\n")
'''},
    "want": ["xs r 18 18 ", "NA NaN NaN ", 'argument "r" is missing, with no default ', "18 ", "18 native "],
}


# What a kernel takes for granted by a name, replaced while the program runs, and put back. Each line the program
# prints is what was replaced, the function's result and whether its kernel ran; all but the last must be what the
# program prints with its kernels switched off.
REPLACED = {}

REPLACED["python"] = {
    "library": {"kernels.py": """\
import math


def probe(xs: list[float], n: int) -> float:
    s = 0.0
    for i in range(n):
        s += abs(xs[i])
    for x in xs:
        s += math.sqrt(max(x, 0.0))
    return float(math.floor(s))
"""},
    "app": {"main.py": """\
import builtins
import math
import sys
import types

sys.path.insert(0, "../lib")
import kernels

bfa = sys.modules.get("bfa_native")


def counts():
    s = bfa.status().get("kernels.probe", {}) if bfa else {}
    return s.get("calls", 0) - s.get("fallbacks", 0)


def say(what):
    ran = counts()
    got = kernels.probe([1.0, -4.0, 9.0], 2)
    print(what, got, "kernel" if counts() > ran else "own")


say("first")
other = types.SimpleNamespace(sqrt=lambda x: 50.0, floor=lambda x: 7)
for owner, name, new in ((builtins, "range", lambda n: [0]), (builtins, "abs", lambda x: 100.0), (builtins, "max", lambda a, b: 4.0),
                         (builtins, "float", int), (kernels, "abs", lambda x: 200.0), (math, "sqrt", lambda x: 10.0), (math, "floor", lambda x: 8),
                         (kernels, "math", other)):
    kept = vars(owner).get(name)
    setattr(owner, name, new)
    say(f"{owner.__name__}.{name}")
    if kept is None:
        delattr(owner, name)
    else:
        setattr(owner, name, kept)
say("last")
if bfa:
    for f, s in bfa.status().items():
        print("BFA", f, s["calls"], s["fallbacks"], s["state"])
"""},
    "want": ["first 9.0 kernel", "builtins.range 5.0 own", "builtins.abs 204.0 own", "builtins.max 11.0 own", "builtins.float 9 own",
             "kernels.abs 404.0 own", "math.sqrt 35.0 own", "math.floor 8.0 own", "kernels.math 7.0 own", "last 9.0 kernel"],
}

REPLACED["ruby"] = {
    "library": {"kernels.rb": """\
module Kernels
  #: (Array[Float], Integer) -> Float
  def self.probe(xs, n)
    s = 0.0
    n.times { |i| s += xs[i].abs }
    xs.each { |x| s += Math.sqrt(x) }
    s += 1.0 if n.even?
    s += xs.first
    loop do
      s += 1000.0
      break if s > 2000.0
    end
    s
  end
end
"""},
    "app": {"main.rb": """\
require_relative "../lib/kernels"

def counts
  s = defined?(BfaNative) && BfaNative.status["Kernels.probe"] || {}
  s["calls"].to_i - s["fallbacks"].to_i
end

def say(what)
  ran = counts
  got = Kernels.probe([1.0, 4.0, 9.0], 2)
  puts "#{what} #{got} #{counts > ran ? "kernel" : "own"}"
end

say "first"
changes = [[Integer, :times, proc { |&b| b.call(0) }], [Float, :abs, proc { 100.0 }], [Array, :each, proc { |&b| b.call(self[0]) }],
           [Integer, :even?, proc { false }], [Array, :first, proc { 50.0 }], [Float, :+, proc { |x| self - -x - 0.25 }],
           [Math.singleton_class, :sqrt, proc { |x| 10.0 }], [Kernel, :loop, proc { |&b| b.call }]]
for cls, name, new in changes
  kept = cls.instance_method(name)
  cls.define_method(name, &new)
  say "#{cls}##{name}"
  cls.define_method(name, kept)
end
say "put back"
Kernels.define_singleton_method(:loop) { |&b| 3.times(&b) }
say "Kernels.loop"
Kernels.singleton_class.remove_method(:loop)
Kernels.const_set(:Math, Module.new { def self.sqrt(x) = 30.0 })
say "Kernels::Math"
Kernels.send(:remove_const, :Math)
# Puts methods written in Ruby, but Ruby's own, in the place of some.
RubyVM::YJIT.enable if defined?(RubyVM::YJIT) && RubyVM::YJIT.respond_to?(:enable)
say "last"
BfaNative.status.each { |f, s| puts "BFA #{f} #{s["calls"].to_i} #{s["fallbacks"].to_i} #{s["state"]}" } if defined?(BfaNative)
"""},
    "want": ["first 2013.0 kernel", "Integer#times 2009.0 own", "Float#abs 2208.0 own", "Array#each 2008.0 own", "Integer#even? 2012.0 own",
             "Array#first 2062.0 own", "Float#+ 2010.75 own", "#<Class:Math>#sqrt 2037.0 own", "Kernel#loop 1013.0 own", "put back 2013.0 kernel",
             "Kernels.loop 2013.0 own", "Kernels::Math 2097.0 own", "last 2013.0 kernel"],
}

REPLACED["lua"] = {
    "library": {"kernels.lua": """\
local M = {}

---@param xs number[]
---@param n integer
---@return number
function M.probe(xs, n)
  local s = 0.0
  for i = 1, n do
    s = s + math.abs(xs[i])
  end
  for _, x in ipairs(xs) do
    s = s + math.sqrt(math.max(x, 0.0))
  end
  return s
end

return M
"""},
    "app": {"main.lua": """\
local kernels = dofile("../lib/kernels.lua")
local bfa = package.loaded.bfa_native

local function counts()
  local s = bfa and select(2, next(bfa.status())) or {}
  return (s.calls or 0) - (s.fallbacks or 0)
end

local function say(what)
  local ran = counts()
  local got = kernels.probe({1.0, -4.0, 9.0}, 2)
  print(what .. " " .. got .. " " .. (counts() > ran and "kernel" or "own"))
end

say("first")
local changes = {
  {"math.abs", math, "abs", function() return 100.0 end}, {"math.sqrt", math, "sqrt", function() return 10.0 end},
  {"math.max", math, "max", function() return 4.0 end}, {"ipairs", _G, "ipairs", (function(own) return function(xs) return own({xs[1]}) end end)(ipairs)},
  {"math", _G, "math", {abs = math.abs, max = math.max, sqrt = function() return 50.0 end}},
}
for _, c in ipairs(changes) do
  local what, owner, name, new = table.unpack(c)
  local kept = owner[name]
  owner[name] = new
  say(what)
  owner[name] = kept
end
say("last")
if bfa then
  for f, s in pairs(bfa.status()) do
    print("BFA " .. f .. " " .. (s.calls or 0) .. " " .. (s.fallbacks or 0) .. " " .. s.state)
  end
end
"""},
    "want": ["first 9.0 kernel", "math.abs 204.0 own", "math.sqrt 35.0 own", "math.max 11.0 own", "ipairs 6.0 own", "math 155.0 own",
             "last 9.0 kernel"],
}

REPLACED["javascript"] = {
    "library": {"kernels.js": """\
/**
 * @param {Float64Array} xs
 * @param {number} n
 * @returns {number}
 */
function probe(xs, n) {
  let s = 0;
  for (let i = 0; i < n; i++) s += Math.abs(xs[i]);
  for (let i = 0; i < xs.length; i++) s += Math.sqrt(Math.abs(xs[i]));
  return Math.floor(s);
}

module.exports = { probe };
"""},
    "app": {"main.js": """\
const { probe } = require('../lib/kernels.js');
const file = Object.keys(require.cache).find((f) => f.endsWith('bfa_native.js'));
const bfa = file && require(file);

function counts() {
  const [s] = bfa ? Object.values(bfa.status()) : [];
  return s ? (s.calls || 0) - (s.fallbacks || 0) : 0;
}

function say(what) {
  const ran = counts();
  const got = probe(Float64Array.of(1, -4, 9), 2);
  console.log(what, got, counts() > ran ? 'kernel' : 'own');
}

say('first');
const { abs, floor } = Math;
const changes = [
  ['Math.abs', Math, 'abs', () => 100], ['Math.sqrt', Math, 'sqrt', () => 10], ['Math.floor', Math, 'floor', (x) => x + 0.5],
  ['Math', globalThis, 'Math', { abs, floor, sqrt: () => 50 }],
];
for (const [what, owner, name, to] of changes) {
  const kept = owner[name];
  owner[name] = to;
  say(what);
  owner[name] = kept;
}
say('last');
for (const [f, s] of Object.entries(bfa ? bfa.status() : {})) {
  console.log('BFA', f, s.calls || 0, s.fallbacks || 0, s.state);
}
"""},
    "want": ["first 11 kernel", "Math.abs 230 own", "Math.sqrt 35 own", "Math.floor 11.5 own", "Math 155 own", "last 11 kernel"],
}

REPLACED["php"] = {
    "library": {"kernels.php": """\
<?php

namespace Demo;

/** @param list<float> $xs */
function probe(array $xs, int $n): float
{
    $s = 0.0;
    for ($i = 0; $i < $n; $i++) {
        $s += abs($xs[$i]);
    }
    foreach ($xs as $x) {
        $s += sqrt(max($x, 0.0));
    }
    return $s;
}
"""},
    "app": {"main.php": """\
<?php

require __DIR__ . '/../lib/kernels.php';

function counts(): int
{
    $s = class_exists('BfaNative', false) ? current(BfaNative::status()) : [];
    return ($s['calls'] ?? 0) - ($s['fallbacks'] ?? 0);
}

if (($argv[1] ?? '') === '') {
    // PHP looks a function of the namespace up when it is first called: each in a program of its own.
    foreach (['nothing', 'abs', 'sqrt', 'max'] as $name) {
        echo shell_exec(PHP_BINARY . ' ' . escapeshellarg(__FILE__) . ' ' . $name);
    }
    exit;
}
if ($argv[1] !== 'nothing') {
    eval("namespace Demo; function $argv[1](...\\$xs) { return 100.0; }");
}
$ran = counts();
$got = Demo\\probe([1.0, -4.0, 9.0], 2);
echo $argv[1], ' ', $got, ' ', counts() > $ran ? 'kernel' : 'own', "\\n";
"""},
    "want": ["nothing 9 kernel", "abs 204 own", "sqrt 305 own", "max 35 own"],
}

REPLACED["r"] = {
    "library": {"kernels.R": """\
probe <- function(xs, n) {
  stopifnot(is.double(xs), is.integer(n), length(n) == 1L)
  s <- 0
  for (i in seq_len(n)) s <- s + abs(xs[i])
  for (x in xs) s <- s + sqrt(max(x, 0))
  floor(s)
}
"""},
    "app": {"main.R": """\
source("../lib/kernels.R")
state <- getOption("bfa.native")
counts <- function() {
  s <- if (is.null(state)) list() else state$status_of()[[1L]]
  max(0, s$calls) - max(0, s$fallbacks)
}
say <- function(what) {
  ran <- counts()
  got <- probe(c(1, -4, 9), 2L)
  cat(paste(what, got, if (counts() > ran) "kernel" else "own"), "\\n", sep = "")
}
say("first")
changes <- list(abs = function(x) 100, sqrt = function(x) 10, max = function(...) 4, floor = function(x) x + 0.5,
                seq_len = function(n) 1L)
for (name in names(changes)) {
  assign(name, changes[[name]], globalenv())
  say(name)
  rm(list = name, envir = globalenv())
}
say("last")
if (!is.null(state)) {
  st <- state$status_of()
  for (f in names(st)) cat("BFA", f, max(0, st[[f]]$calls), max(0, st[[f]]$fallbacks), st[[f]]$state, "\\n")
}
"""},
    "want": ["first 9 kernel", "abs 204 own", "sqrt 35 own", "max 11 own", "floor 9.5 own", "seq_len 5 own", "last 9 kernel"],
}
