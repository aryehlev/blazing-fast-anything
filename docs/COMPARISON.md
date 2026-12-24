# BFA and fast-anything on fast-anything's examples

[fast-anything](https://github.com/EL4CTEO/fast-anything) comes with a small
slow program for each language it knows, a TypeScript workspace, and a script
that rebuilds one real case: the numeric enums of the Zod library. This page
has the results of both tools on them. Each tool worked on its own: no model,
no agent, and no hint where to look.

In short: both tools made the same twelve of the fifteen programs faster, and
for nine of them the results differ by six percent or less. fast-anything's is
clearly the faster one for the sum of squares, where it knows a formula, and
for Rust; BFA's is a tenth faster for removing duplicates in Python. In C# the
gain is so close to the noise that chance decides which tool can show it.
Neither found anything for C and R. When ten of the programs are written a
little differently, BFA still finds its edits in all ten. fast-anything's
built-in ones fit two, and it leaves the others to a person or a coding agent.

On 24 programs of pyperformance, which come from neither project, BFA makes six
7 to 21 times faster and does nothing for the other 18. fast-anything has no
edit of its own for any of them ([below](#programs-from-pyperformance)).

## Results

| Example | Original | fast-anything | BFA | BFA's result against fast-anything's |
|---|---|---|---|---|
| Python: remove duplicates | 566 ms | **22.7x** [20.7–23.9], edit | **23.8x** [22.2–25.8], edit, V4 | 1.10x [1.07–1.15] |
| Python: sum of squares | 541 ms | **26.5x** [24.8–28.9], edit | **18.8x** [16.6–20.3], assembly, V4 | 0.65x [0.63–0.71] |
| TypeScript: remove duplicates | 449 ms | **4.84x** [4.65–5.04], edit | **4.74x** [4.64–4.99], edit | 1.00x [0.99–1.02] |
| TypeScript: invoices | 889 ms | **7.86x** [7.76–8.00], 2 edits | **7.98x** [7.82–8.06], 2 edits | 1.01x [1.00–1.02] |
| TypeScript: workspace | 401 ms | **3.61x** [3.48–3.63], edit | **3.52x** [3.48–3.58], edit | 0.98x [0.97–1.00] |
| Ruby | 433 ms | **6.02x** [5.73–6.20], edit | **5.70x** [5.62–5.90], edit, V4 | 0.94x [0.91–0.98] |
| PHP | 536 ms | **16.3x** [15.6–16.9], edit | **15.7x** [15.4–16.5], edit | 0.99x [0.96–1.00] |
| Go | 347 ms | **10.6x** [9.9–12.0], edit | **11.2x** [10.5–12.1], edit | 1.01x [0.99–1.06] |
| Java | 316 ms | **4.99x** [4.77–5.12], edit | **4.70x** [4.55–4.90], edit, V4 | 0.96x [0.92–0.98] |
| C# | 263 ms | inconclusive | **7.15x** [6.90–7.37], edit | |
| C |  | nothing | nothing | |
| C++ | 214 ms | **37.8x** [36.2–39.0], edit | **35.9x** [33.5–38.5], edit | 0.98x [0.89–1.01] |
| Rust | 276 ms | **61.2x** [55.8–65.1], edit | **43.0x** [38.3–45.8], edit | 0.68x [0.66–0.72] |
| R |  | nothing | nothing | |
| Zod 4.6.7: numeric enums | 946 ms | **2.15x** [2.09–2.33], edit | **2.16x** [2.08–2.35], edit | 1.02x [1.00–1.08] |

* Each cell: how many times faster the whole program is with the change that
  the tool verified and installed, the 95% interval, and what kind of change
  it is. V4 means that BFA also replayed the function's own calls.
* "Inconclusive" is a tool's own verdict: it had a change, and could not show
  that the workload gets faster. "Nothing" means that it had none.
* The last column compares the two results with each other. Above 1, BFA's
  is faster.

Where the results differ, or there are none:

* **Python, remove duplicates.** fast-anything's edit first looks at the type
  of every value, so that `dict.fromkeys` can do no other than the list did.
  BFA's loop asks its set straight away.
* **Python, sum of squares.** fast-anything knows the formula for this loop,
  and no loop is as fast as none. BFA has no such edit: its kernel does the
  loop in assembly.
* **Rust.** fast-anything's edit counts with a set alone, which has room for
  all values from the start. BFA keeps the growing list, and a growing set
  beside it.
* **C#.** `dotnet run` takes about two seconds, and the program 0.2 of them.
  So no edit can make the command much more than 1.1 times as fast, and that
  is close to this machine's noise. Both tools have an edit, and which of them
  can show the gain is a matter of chance: in four earlier runs fast-anything
  could once, and BFA never. The figure in the table is for the program alone.
* **C and R.** Neither tool has an edit for these two functions.

## The same programs, written another way

The examples are demonstrations, and fast-anything calls its built-in edits
narrow starters: any other form is for a person or a coding agent. To see how
much depends on the form, ten of the programs were written once more, for this
page and by BFA's side, with the same behaviour and the same output:

* Python: type hints, a docstring, and `if value in seen: continue` before the
  append. Sum of squares: other names.
* TypeScript: `if (!keys.includes(value)) { … }` instead of a `continue`.
  Invoices: a loop instead of `filter`.
* Ruby: `{ … }` for `do … end`, `push` for `<<`, `if !` for `unless`.
* PHP, Java and C++: braces and line breaks where there were none.
* Go: `output := []int{}` for `var output []int`. Rust: the type of the list,
  and `for &x in ids`.

These programs are not in this repository.

| Example | Original | fast-anything | BFA | BFA's result against fast-anything's |
|---|---|---|---|---|
| Python: remove duplicates | 574 ms | nothing | **26.2x** [23.9–28.1], edit, V4 | |
| Python: sum of squares | 562 ms | nothing | **16.8x** [15.5–19.4], assembly, V4 | |
| TypeScript: remove duplicates | 500 ms | **4.90x** [4.56–5.06], edit | **4.80x** [4.48–5.10], edit | 0.97x [0.96–1.00] |
| TypeScript: invoices | 1049 ms | **3.39x** [3.22–3.47], edit: a cache | **7.97x** [7.39–8.33], 2 edits | 2.30x [2.24–2.35] |
| Ruby | 460 ms | nothing | **5.59x** [5.32–6.02], edit, V4 | |
| PHP | 623 ms | nothing | **16.5x** [15.4–18.5], edit | |
| Go | 302 ms | nothing | **9.91x** [9.53–10.09], edit | |
| Java | 316 ms | nothing | **4.60x** [4.47–4.77], edit, V4 | |
| C++ | 255 ms | nothing | **42.7x** [36.2–50.1], edit | |
| Rust | 326 ms | nothing | **45.8x** [40.7–47.3], edit | |

BFA's edits worked on all ten. fast-anything's fit two: the one for
TypeScript, and one of the two in the invoices.

## What each tool changed

| Example | What is slow | fast-anything's edit | BFA's edit |
|---|---|---|---|
| Python, Ruby, PHP, Go, Java, C#, C++, Rust, TypeScript: remove duplicates | a loop searches the list it is building | replaces the function, or a loop of known form, by the language's shortest way to do it: `dict.fromkeys`, `uniq`, `array_fill_keys`, a set | keeps the loop, and a set beside the list answers the search |
| Python: sum of squares | a loop over numbers | the formula n(n-1)(2n-1)/6 | the loop as an assembly kernel |
| TypeScript: invoices | a list searched for every account; a number format made for every value | a set made before the loop, and a cache for the format | the same two |
| TypeScript: workspace | a list of the keys seen so far, searched for every row | a set instead of the list | a set beside the list |
| Zod: numeric enums | a filter searches a list for every key | a set made before the filter | the same |
| C: `mix` | a hash loop in which each step needs the one before | none | none: its numbers are above 2^63, which a kernel hands back to the original code |
| R: edit distance | nested loops over characters | none | none |

fast-anything recognizes these functions by one regular expression for each
language; for TypeScript it works on the syntax tree. BFA's edits go by the
structure of the function in every language: it must understand every mention
of the list, from its creation to its last search.

## Next to the figures that fast-anything publishes

These are for the example's whole command, which for Go, Java and C# also
compiles the program or starts its build tool, and as each tool reported them
itself. fast-anything's published figures
([README](https://github.com/EL4CTEO/fast-anything/blob/main/README.md),
[validation](https://github.com/EL4CTEO/fast-anything/blob/main/docs/validation.md))
are from a Windows machine with an Intel Core i5-10500. Those of its "live
examples" (marked *) are for an edit made for the trial, not a built-in one,
and the one for the sum of squares is from an earlier build.

| Example | fast-anything, published | fast-anything, here | BFA, here |
|---|---|---|---|
| Python: remove duplicates | 8.21x | 21.34x | 27.26x |
| Python: sum of squares | 7.35x | 23.19x | 16.39x |
| TypeScript: remove duplicates | 2.89x | 4.48x | 4.46x |
| TypeScript: invoices | 4.69x, 5.33x * | 7.93x | 7.97x |
| Ruby | 2.72x * | 6.02x | 5.89x |
| PHP | 6.20x * | 15.98x | 17.26x |
| Go | 1.65x * | 3.89x | 3.84x |
| Java | 1.51x * | 1.51x | 1.42x |
| C# | 1.11x * | inconclusive | 1.11x |
| C++ | 4.42x * | 35.65x | 39.60x |
| Rust | 5.92x * | 68.97x | 42.19x |
| R | 1.29x * | nothing | nothing |
| Zod 4.6.7: numeric enums | 1.71x | 1.85x | 2.15x |

Most of fast-anything's figures are higher here than the published ones. These
are short programs, so the time that a language takes to start counts for
much, and it may be longer on Windows. That is a guess: we did not measure
there.

## How this was measured

On 22 December 2026, on a virtual machine with 4 CPUs (Intel Xeon, 2.80 GHz),
15 GB of memory and Linux 6.18. The examples ran with Python 3.13.18, Node.js
22.23.5, Ruby 3.3.6, PHP 8.3.6, Go 1.24.7, OpenJDK 21.0.13, .NET SDK 11.0.101,
GCC 13.3.0, Rust 1.97.0 and R 4.3.3. fast-anything is version 3.0.0 (commit
`77167b9`), its command line with Node.js 26.15.1; BFA is commit `100e537`. The
fifteen examples took fast-anything 11.2 minutes, and BFA 14.5.

The machine is shared with others and its speed changes, so look at the
intervals too. Two earlier runs that day had the same outcome for every
example but C#. Their figures differ from these by up to 27%, and those of
the last column by up to 11%.

`tools/compare_fast_anything.py` copies each example three times. One copy
stays as it is. Each tool optimizes another one, with the example's own
command, tests and number of planted bugs and with 21 timing runs, and
installs what it verified. fast-anything gets the options that its docs
give for the example (`--bundle` for the invoices, for instance), and runs
again without them if it finds nothing that way. Then the script builds the
three programs and times them by turns, in random order, for 61 rounds. All
three must print the same.

So the figures in the first two tables are neither tool's own, and they are
of the program alone: for Go, Java and C# the script builds it first, and the
workspace's program starts without npm.

To repeat it:

```sh
git clone https://github.com/EL4CTEO/fast-anything && (cd fast-anything && npm install && npm run build)
cargo build --release
python3 tools/compare_fast_anything.py fast-anything --runs 21 --rounds 61
```

fast-anything's command line needs Node 24.14 or newer; `--node` names it if
the one in your `PATH` is older. `--examples DIR` takes the programs from
another folder, as for the second table.

## What BFA learned here

The first run of BFA on these programs verified 1 of 14. It looked only at
functions that a kernel could replace, and most of these programs are one
script whose cost is a list searched again and again. The profiles of every
function, the built-in edits in languages other than Python, the types from
observed calls, ES modules and TypeScript, and the comparison of timings by
rounds were all added after that ([PLAN.md](PLAN.md), phase 1h). The first
table is therefore not a test on programs BFA had never seen. The second one
and the tests in `adapters/tests/recipes/` are there because of that.

The later runs still found flaws in how BFA measures:

* The R example works only when R starts it as a program (`if (sys.nframe()
  == 0)`), and BFA had loaded it into a process of its own, where it did
  nothing. R, Ruby and Lua programs are now measured in the processes that
  their command starts.
* C#'s `dotnet run` takes about two seconds, and the program itself runs for
  0.2 of them. BFA promised 75x for a function that takes 99% of those 0.2.
  `scan` now estimates for the whole command (1.1x) and says where the rest of
  the time goes.
* Node's profiler gives the time of a function that V8 has inlined, or that
  spends it in a built-in method like `includes`, to a caller. That can be
  Node.js itself: in the workspace, the function with more than half of the
  time seemed to have a tenth. BFA now runs a JavaScript program twice, with
  and without inlining, and puts the two profiles together.
* A profiler that stops at every call makes a function look slower the more
  often it is called. In a C# program, a loop with 58% of the time seemed to
  have 4%. BFA now measures what its profilers take themselves and leaves it
  out. A timer in a small function also keeps a compiler from inlining it, so
  C, C++, C# and Rust programs with many such calls run a second time without
  those timers.

## Programs from pyperformance

[pyperformance](https://github.com/python/pyperformance) is the Python project's
own benchmark suite. These are 24 of its programs, those that do their work in
Python code of their own and not in a library: number crunching, small
simulations, puzzles, parsers. Their code is as it comes. Only `pyperf`, the
module that times these benchmarks, is replaced by a small one that runs each a
fixed number of times, so that a program takes about half a second to a second.

Seven of them are loops over numbers, which is what BFA's ports are for:

| Program | Ported | Original | With BFA's port | Faster |
|---|---|---|---|---|
| spectral_norm | `part_A_times_u`, `part_At_times_u` | 436 ms | 51 ms | **8.63x** [8.61–8.69] |
| nbody | `advance` | 485 ms | 68 ms | **7.13x** [7.08–7.21] |
| scimark: SOR | `SOR_execute` | 850 ms | 40 ms | **21.3x** [21.2–21.5] |
| scimark: LU | `LU_factor` | 1056 ms | 65 ms | **16.2x** [16.2–16.4] |
| scimark: FFT | `FFT_transform_internal` | 553 ms | 52 ms | **10.7x** [10.5–10.7] |
| scimark: Monte Carlo | `MonteCarlo` | 504 ms | 52 ms | **9.77x** [9.70–9.82] |
| scimark: sparse matrix | nothing | | | |

The times are for the whole program, from start to end. BFA picked the
functions, wrote the kernels and verified all six at V4, without a hint. A
second check, with scripts that are not part of BFA, compared what every single
call of these functions returned and left in its arguments, bit by bit: all the
same.

* **Sparse matrix.** Its hot loop stands in a function that also reads the
  clock. A kernel replaces whole functions, and none can do that.
* **The other 17** stay as they are, and BFA says why. Their time goes into
  methods of objects (barnes_hut, chaos, comprehensions, deltablue, go, mdp,
  raytrace, richards, part of pyflate), lists that grow, shrink or are cut
  (fannkuch, hexiom, the rest of pyflate), generators (generators, nqueens),
  sets, dicts and closures (meteor_contest, bpe_tokeniser), objects made by the
  hundred thousand (float), and numbers of hundreds of digits (pidigits).
* **fast-anything** has no built-in edit for these 24. It prepares a copy in
  which a person or a coding agent can edit the hottest function.

These seven were the test while BFA learned to take such functions
([PLAN.md](PLAN.md), phase 1i): its first run verified none of the 24. So the
table shows what BFA can do with code of this kind, not how often it can.

The programs ran with Python 3.13.18 on the machine described above: original
and ported program by turns, in random order, 31 times each. The interval is
the 95% interval of the median of the ratios. The programs are not in this
repository.

## Where they differ otherwise

* **Replayed calls.** Both tools record calls of the function they change and
  compare what the two versions do with them: fast-anything in Python,
  JavaScript and TypeScript; BFA in Python, Ruby, Lua and R for any plain
  values, and in the other languages for functions with types that a kernel
  can take, but not in ES modules and TypeScript. The results above with V4
  were replayed. BFA's others were judged by what the whole program prints,
  after a bug planted in the function had shown that the output depends on it.
* **Installed packages.** fast-anything's copies of a project have links to
  the packages in `node_modules/`. BFA's have real folders, whose files are
  hard links to a copy made with the snapshot. A package that finds the
  program from its own place, such as `module-alias`, leads through a link to
  the project's own code and not the copy's. In a small project that loads its
  code that way, fast-anything finds no function to work on, and BFA makes the
  same edit as without `module-alias`.
* **Repeated calls.** fast-anything also reports functions that run again and
  again with few different inputs, and offers a cache. BFA does not.
* **Ports.** fast-anything writes a port itself for one pattern, the integer
  loop of its Python example, in C++, Rust or Zig; other ports come from a
  person or an agent. BFA writes its kernels itself, as assembly, for
  functions on numbers and arrays in twelve languages. In Python the numbers
  may lie in objects, tuples and lists of lists.
* **Languages.** fast-anything profiles fifteen languages. Among them are
  Kotlin, Swift, PowerShell and CUDA, for which BFA has no pack. BFA has one
  for Lua, whose functions fast-anything does not profile by itself.

## Not compared

* fast-anything's examples in Kotlin, Swift, PowerShell, CUDA and shell: BFA
  has no pack for these languages.
* Its other two library cases, Vue 3.5.13 and Zod 4.1.12 built from its
  TypeScript source: they need the sources of these projects. The published
  gain for Vue is from an edit made by hand.
* Edits made by a model or an agent. Both tools can drive one and verify what
  it writes.
* Compilers for Python, such as Numba, Cython, mypyc and PyPy. They speed up
  loops over numbers as well.
