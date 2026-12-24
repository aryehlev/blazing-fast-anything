# BFA adapter protocol v1

A language adapter is a process that speaks line-delimited JSON-RPC 2.0 on
stdin/stdout (one request or response per line). The engine starts it with
a checkout as working directory, sends `initialize`, and restarts it after a
crash or timeout (a timed-out adapter is killed). Adapters write logs to
stderr only.

The engine starts several adapters, each rooted in its own directory. The
lab adapter runs in the session's lab checkout. During `bfa verify` there
is one adapter per checkout: original, control and trial. Each loads the
code of its own checkout, so a replay compares two real installations, not
two functions in one process. Candidate kernels first run in a separate
guard-page harness process, and only then inside an adapter.

An adapter runs with the variables the project's workloads set (`env` in
`bfa.toml`), because they can decide what the code is (`PYTHONPATH`) and does.
To profile a workload or capture its calls, it is started again with exactly
that workload's.

A project may already be ported. The reference is always its own code, so an
adapter that profiles, captures or runs the original is started with
`BFA_DISABLE=1` in its environment, and `discover`, `inspect` and `lower` must
read a function as if its hook were not there.

The built-in adapters are language packs, one directory per language under
`adapters/` (`python/`, `ruby/`, ...), embedded in the `bfa` binary;
[LANGUAGES.md](LANGUAGES.md) explains how to write one. Packs whose code runs
in another runtime share `adapters/common/bfa_host.py`, which implements
this protocol on top of a small runner process in that runtime. To use an
adapter that is not built in, set `[project] language = "<command line>"`.

## Values

Two encodings are used.

**Kernel values**, for native-kernel corpora (`load_corpus`, `execute`,
`bench`):

| Type | JSON |
|---|---|
| int (any size) | JSON number with all digits (no rounding) |
| float | `{"f": <u64 IEEE-754 bit pattern>}`, exact, covers NaN payloads and -0.0 |
| bytes | `{"b": "<hex>"}` |
| bool / null | `true` / `false` / `null` |
| list | JSON array |

**General values**, for captured calls and replay (`capture` with
`general`, `load_cases`, `run_cases`): the kernel encoding plus

| Type | JSON |
|---|---|
| str | JSON string |
| bytearray | `{"ba": "<hex>"}` |
| tuple | `{"t": [...]}` |
| dict | `{"d": [[key, value], ...]}`, compared order-insensitively |
| set / frozenset | `{"set": [...]}` / `{"fset": [...]}`, compared order-insensitively |
| object with attributes | `{"o": "module.Type", "a": [[name, value], ...]}` |
| anything else | `{"r": "<repr without addresses>", "ty": "module.Type"}`; compared by repr, never replayed as an argument |

An **outcome** of one call is
`{"ret": value, "mut": [arguments after the call], "error": "ExceptionTypeName" | null, "fallback": bool, "timeout": bool}`.

## Kernel types and ABI

Portable parameter types: scalars `bigint i64 i32 u64 u32 u8 f64 f32 bool`,
`slice<T>` and `mut_slice<T>`; return types are a scalar or `void`.
Kernel ABI v1 is defined at the level of registers, because kernels are
assembly. The kernel is a global symbol `bfa_<symbol>` (`_bfa_<symbol>` in
Mach-O). Its arguments, in order, are:

* one value per scalar parameter;
* for each `slice<T>` / `mut_slice<T>`: the address of the first element
  (it may be NULL when the length is 0), then the element count;
* the address to store the result to, unless the return type is `void`.

`bigint` crosses as a 64-bit integer, and the glue falls back when a value
does not fit. A `bool` has only its low byte defined, and narrower integers
only their low bits. Integers, addresses and lengths go in the integer
registers in order: `rdi rsi rdx rcx r8 r9` on x86-64, `x0`–`x7` on AArch64.
Floats go in `xmm0`–`xmm7` or `d0`–`d7` (`f32` in the low 32 bits). A
contract that needs more registers is not ported, unless it says
`"block": true`. Its kernel then gets one argument, in the first integer
register: the address of a read-only block with one 8-byte word for each
argument above, in the same order (an `f64` as its bits).
The status comes back in `eax`/`w0`: 0 is `BFA_OK` (the result is stored),
1 is `BFA_FALLBACK` (the original runs). The callee-saved registers of the
platform convention (System V AMD64, AAPCS64) must be preserved, and the
guard harness checks them. `bfa contract F` prints this for one function,
register by register, and the same text heads every port's `kernel.s`.

## Methods

### Session and scan

| Method | Params | Result |
|---|---|---|
| `initialize` | `root`, `state_dir`, `pin_cpu`, `types` | `protocol` (=1), `name`, `version`, `language`, `runtime`, `capabilities` [...], `glue` {`ldflags`}. `types` is `{function: {parameter: type}}`: what `capture` reported earlier, as it was |
| `shutdown` | — | `{}` |
| `profile` | the workload: `run`, its command line (Python: `script` or `module`, and `args`); `build`, the command of `[checks] build` if there is one | `{wall_s, profiled_s, functions: [{function, file, name, line, calls, self, total, self_frac, cum_frac, portable, why, callers, from}]}`, sorted by self time. A pack that measures a changed copy of the sources runs `build` in it first. `portable: false`: the function takes time, but a port cannot replace it where it is; `why` (optional) is the reason, for people. `from` (optional) is `{function: share}`: which part of the function's time each of its callers caused. With it the engine ports the outermost function that has the others built in, instead of each of them |
| `capture` | `functions`, the workload as for `profile`, `limit`, `seed`, `general`, `types` | `{samples: {function: [[args]...]}, calls, skipped, distinct, types}`: arguments are encoded before the call so later mutation cannot change them. `types` is optional: `{function: {parameter: type or null}}`, for parameters whose type the source does not say, the one that every call passed (`null`: they differ, or no kernel takes it). A type is whatever the pack makes of it (in Python: a shape, see below); the engine keeps it and hands it back to `initialize`, and to the `capture` of the next workload, which joins both. A function that cannot be captured has no samples; it does not make the call fail |
| `function_source` | `function`, `file`, `line` | `{function, source, file, line, end_line}` |

A function is named by its id. `file` and `line` are sent with it where the
engine knows them, and then they decide: a profile or an edit may name a
function that the pack cannot port and has no id of its own for (a method of
the entry script, say). `function` in the answer is the id to use from then
on.

### Replay (used by `bfa verify`)

| Method | Params | Result |
|---|---|---|
| `load_cases` | `id`, `cases` [[args]] | `{cases: n}` |
| `run_cases` | `function`, `id`, `impl`, `timeout_ms`, `budget_ms`, `start`, `count`, `stop_on_timeout` | `{outcomes: [...], native: {state, calls, fallbacks} \| null}`; arguments are deep-copied per call. Each call may take `timeout_ms`, and all of them together `budget_ms`: cases not reached by then have `timeout: true` |
| `native_status` | — | `{present, imported, kernels: {function: {state, calls, fallbacks}}}` |
| `plant` | `function`, `count`, `seed` | `{mutants: [{kind, line, description, source}]}`: planted bugs, round-robin over kinds `boundary constant off_by_one arith logic drop`, spread across lines, no-op mutants dropped |
| `drop_corpus` | `id` | `{}`; also drops cases loaded under `id` |

`impl` for `run_cases` is `{"kind": "current"}` (the function as the
checkout defines it, ports included) or
`{"kind": "source", "source": "...", "label": "..."}` (a replacement
definition executed in the function's module namespace: used for planted
bugs).

### Same-language edits

| Method | Params | Result |
|---|---|---|
| `edit_targets` | `functions`: [{`function`, `file`, `line`}] | `{functions: [{function, file, line, recipes: [{recipe, description}]}], unread}`: those of the given functions that a built-in recipe applies to; with an empty list, of the whole project (`unread`: files it had no time for) |
| `apply_recipes` | `function`, `file`, `line`, `text` | `{recipes: [{recipe, description}], file, text}`: the file with every recipe applied that fits the function. `text` is the file as edits of other functions left it (default: as it is on disk) |
| `replace_function` | `function`, `file`, `line`, `text`, `source` | `{text}`: `text` with that definition replaced by `source`, at its indentation; an error if the result cannot be read |
| `diff_scope` | `old`, `new`, `file`, `focus`: [{`function`, `file`, `line`}] | `{changed, added, removed, module_changed}`, or `{error}` when a text cannot be read: the functions that differ, by their id for those in `focus` and for what is inside of them. New functions that no other file can call are not listed: they are helpers of the edit. The engine compares this with the attempt's focus |
| `plant_in_file` | `function`, `file`, `line`, `count`, `seed` | `{file, compiled, mutants: [{kind, line, description, text}]}`: each `text` is the whole file with one planted bug in that function. `compiled`: a bug may be one that the compiler refuses, which says nothing about the checks |

`edit_targets`, `apply_recipes` and `plant_in_file` come with the capability
`edits`, `diff_scope` with `scope`. The packs share them
(`adapters/common/bfa_edits.py`): a reader that knows each language's tokens,
statements and definitions, and recipes written once for all of them. Python
has its own, on Python's syntax trees.

A function that is edited in its own language and whose calls cannot be
replayed is judged by what the program does. The engine then plants bugs in
the original with `plant_in_file`, and runs the workloads and tests on them:
an edit of a function that the program's output does not depend on is not
verified.

### Native kernels (lab and ports)

| Method | Params | Result |
|---|---|---|
| `discover` | — | `functions`: [{`function`, `file`, `line`, `supported`, `signature`, `lowerable`, `reason`}] |
| `inspect` | `function` | a contract (see CONTRACTS.md) |
| `lower` | `contract`, `target` {`arch`, `os`, optional `simd`} | `{language: "asm", source, notes}` or `{unsupported: reason}`: the optional deterministic seed, an assembly file for that target. The lab asks a second time with `simd: "avx2"` where this CPU and `[native] cpu` allow AVX2; an adapter declines when it has nothing wider to offer |
| `glue` | `contract`, `ext_name`, `target` {`arch`, `os`} | `{language: "asm", source, ldflags}`: the boundary glue, as assembly for that target, assembled and linked with the kernel into one extension |
| `flatten` | `contract`, `cases` [[args]], `count`, `seed` | `{cases: [[value]... or null...], small: [[value]...]}`: captured calls (general values) as calls of the kernel, `null` where it would not get them; and up to `count` small calls made of them, most of which the function takes. Only for contracts with `adapter.layout` |
| `unflatten` | `contract`, `cases` [[value]] | `{cases: [[args]... or null...]}`: the way back, for a replay of the function itself. `null`: these values are no arguments |
| `load_corpus` | `id`, `contract`, `cases` | `{cases: n}` |
| `execute` | `function`, `impl`, `corpus`, `timeout_ms`, `budget_ms`, `made_up` | `{outcomes}`; the limits as for `run_cases`. `made_up`: the cases are generated, so one that takes long can be given up early. An outcome with the error `BFA:NotACase` says that the values are no arguments of the function: the engine leaves that case out |
| `bench` | `function`, `impl`, `corpus`, `inner` | `{ns}` |
| `port_files` | — | `{files: {name: text}, hook, build}`: the runtime and build script a port patch ships in `bfa_native/` (Python: `__init__.py`, `build.py`), the hook text, and which file is the build script. Without the `port_hook` capability, the engine adds the hook to the end of the source file, or before Python's `if __name__ == "__main__":`, with `{up}` in it replaced by `../` for each folder the file is below the project's root |
| `port_hook` | `text`, `hook`, `contract`, `file`, `target` {`arch`, `os`, `features`} | `{text, function?, files?}`: the source file with the hook for this kernel placed (adapters with the `port_hook` capability; called once per ported function, and again when the function is ported again, so it must replace its own earlier block). `function` is the function as the hooked file reads, when the hook is inside it; it becomes `function.txt` (default: the contract's source). `files` are more files for the kernel's directory, `{name: text}` (Java and C#: `code.txt`, hashes of the compiled function). Without the `scope` capability, removing every `bfa:native` block and the blank line before each must give back the original file |

For `execute` and `bench`, `impl` is `{"kind": "reference"}` or
`{"kind": "native", "lib": "/path/ext.so", "ext": "ext_name"}`.

Capabilities tell the engine which optional groups exist: `profile`,
`capture`, `replay`, `plant`, `edits`, `scope` and `port`, plus `discover`,
`inspect`, `lower`, `glue`, `execute` and `bench` for the lab. They also say
which guarantees hold: `domain_guards` means the glue enforces the developer
domain and equal-length groups, and sends anything outside them to the
original. `flatten` means that a kernel may take parts of the function's
arguments instead of the arguments themselves (next section).
`static_kernel` means a port is assembled into the project's own
program (Rust): its `kernel.s` must not export its symbol, which only the glue
next to it calls, because the program may hold another version of the same
library. Without `replay` the engine still times workloads and compares
their output.

## Functions whose arguments are not numbers

A kernel gets numbers and arrays of numbers. A Python function may take
objects, tuples, lists of lists and `array`s. The contract of such a function
describes a kernel that takes the numbers in them:

    the function's arguments, as the workload's calls passed them:
    (omega: float, G: Array2D(data: array('d'), height: int, width: int), cycles: int)

    the kernel's:
    omega: f64, G_data: mut_slice<f64>, G_height: bigint, G_width: bigint, cycles: bigint

`params` are the kernel's. `adapter.layout` says where in the arguments each
of them comes from. Four things follow for the engine, which reads nothing
of the layout itself:

* captured calls go through `flatten` before the lab uses them, and generated
  ones through `unflatten` before a replay does. `execute` and `bench` take
  the kernel's values, and the adapter builds arguments of them for the
  original;
* `structure` in the contract names the parameters that say how the arguments
  hang together (where each row lies, how many items there are). Random
  values for those are no arguments at all, so generated cases keep them from
  calls that exist, and vary the rest;
* `sizes` in the contract names the parameters that decide how much memory the
  kernel makes, and how large a made-up number for them may be
  (CONTRACTS.md). An adapter that lowers functions which make memory has to
  say so: the original runs on the generated cases, too;
* `adapter.called_with` is the signature that `scan` and `context` show.

What such a kernel takes for granted beyond its arguments is in
`adapter.links`: the functions and methods worked in place, each with its
text, and what global names and class attributes stood for. The glue checks
all of it on every call.

## Glue obligations

Kernels and glue are both assembly: the engine only assembles and links
(`cc -c file.s`, then `cc -shared`), and compiles nothing. The engine rejects
a `lower` or `glue` answer in any other language. The glue an adapter
generates must:

1. accept only argument representations it can convert exactly, and run the
   original for anything else;
2. enforce the contract's developer domain if it advertises `domain_guards`;
3. re-check any runtime-guarded inferred facts. For Python these are the
   module constants the function reads, the builtins and functions of `math`
   it calls, and the functions, methods and classes that a kernel has built
   in. A program can replace any of them while it runs, and tests that compare
   the kernel with the original do not see a check that is missing;
4. on `BFA_FALLBACK`, run the original with the untouched arguments
   (mutable arguments are copied in and written back only on `BFA_OK`, and
   there only the items that are different: everything else stays the same
   object);
5. count calls and fallbacks, so replay can require that a port actually
   ran natively and production code can monitor fallback rates.

The glue serves the function it was verified for and no other text of it: the
port's runtime or hook makes sure of that before the first call
([LANGUAGES.md](LANGUAGES.md#a-kernel-stands-for-one-text-of-its-function)).

## Port runtime (Python)

A port patch ships `bfa_native/` and adds a hook to each ported module, in a
script before its `if __name__ == "__main__":`. When the module is imported or
the script started, the hook imports the runtime from the project's own
`bfa_native/`, found from the module's file and not through `sys.path`, so a
program can use several ported projects. It then calls
`install(__file__, globals())`, and the runtime:

1. matches the module's file against `kernels.json`;
2. checks the kernel's `target` (arch, OS, and the instruction-set
   extensions BFA read from the kernel's instructions) against this machine;
3. compares the function's compiled code with that of `function.txt`, the
   text the kernel was verified for;
4. loads `_build/<ext>`, built by `bfa_native/build.py`, which assembles
   `kernel.s` and `glue.s` and links them;
5. binds the original function for fallback, together with the names the glue
   has to look up on every call: which namespace, which name, and what Python
   itself has there. Has the program replaced one of those already, the
   original stays;
6. replaces the global name with the native entry point.

A kernel with other functions built in needs one step more, which has to wait
until the program has defined them. At the first call its glue asks
`_links.py` for the live objects. That compares each function's code and
defaults with the text the kernel was verified with, and each constant with
its value. The glue keeps the objects, and before every later call it checks
that the names still mean them, that the functions still have that code, and
that no class was changed (`tp_version_tag`, which CPython renews with a class
and all that inherit from it). When something differs the original runs, and
`_links.py` is asked again, at most 16 times in a process.

The original stays in place when the function was edited, on a CPU without the
target's extensions (state `unsupported-cpu`), with a missing or outdated
build, with `BFA_DISABLE=1`, or for a second copy of the module.
`bfa_native.status()` reports the state, calls and fallbacks of each kernel.
