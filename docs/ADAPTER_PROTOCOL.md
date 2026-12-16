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

The built-in Python adapter (`adapters/python/`) is the reference
implementation. To use a custom adapter, set `[project] language = "<command line>"`.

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
Kernel ABI v1:

```c
int32_t bfa_<symbol>(<params>..., <ret>* out);   // returns BFA_OK (0) or BFA_FALLBACK (1)
// slice<T>      → const T* p, size_t p_len     (NULL allowed when p_len == 0)
// mut_slice<T>  → T* p, size_t p_len
// bigint        → int64_t (the glue falls back when a value does not fit)
```

The engine generates `bfa_kernel.h` from the contract. A candidate whose
definition disagrees with the prototype does not compile.

## Methods

### Session and scan

| Method | Params | Result |
|---|---|---|
| `initialize` | `root`, `state_dir`, `pin_cpu` | `protocol` (=1), `name`, `version`, `language`, `runtime`, `capabilities` [...], `glue` {`cflags`, `ldflags`} |
| `shutdown` | — | `{}` |
| `profile` | `script` or `module`, `args` | `{wall_s, profiled_s, functions: [{function, file, name, line, calls, self, total, self_frac, cum_frac, portable, callers}]}`, sorted by self time |
| `capture` | `functions`, `script` or `module`, `args`, `limit`, `seed`, `general` | `{samples: {function: [[args]...]}, calls, skipped, distinct}`: arguments are encoded before the call so later mutation cannot change them |
| `function_source` | `function` | `{source, file, line, end_line}` |

### Replay (used by `bfa verify`)

| Method | Params | Result |
|---|---|---|
| `load_cases` | `id`, `cases` [[args]] | `{cases: n}` |
| `run_cases` | `function`, `id`, `impl`, `timeout_ms`, `start`, `count`, `stop_on_timeout` | `{outcomes: [...], native: {state, calls, fallbacks} \| null}`; arguments are deep-copied per call |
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
| `recipes` | `function` | `{recipes: [{recipe, description, source}]}` |
| `replace_function` | `text`, `qualname`, `source` | `{text}`: the file with that definition replaced (original decorators kept unless the new source starts with `@`) |
| `diff_scope` | `old`, `new` | `{changed, added, removed, module_changed, native_hook}` (qualified names); used by the scope check |

### Native kernels (lab and ports)

| Method | Params | Result |
|---|---|---|
| `discover` | — | `functions`: [{`function`, `file`, `line`, `supported`, `signature`, `lowerable`, `reason`}] |
| `inspect` | `function` | a contract (see CONTRACTS.md) |
| `lower` | `contract`, `prototype` | `{language: "c", source, notes}` or `{unsupported: reason}`: the optional deterministic seed |
| `glue` | `contract`, `ext_name` | `{language: "c", source, cflags, ldflags}`: boundary glue linked with the kernel into one extension |
| `load_corpus` | `id`, `contract`, `cases` | `{cases: n}` |
| `execute` | `function`, `impl`, `corpus`, `timeout_ms` | `{outcomes}` |
| `bench` | `function`, `impl`, `corpus`, `inner` | `{ns}` |
| `port_files` | — | `{files: {"__init__.py", "build.py"}, hook}`: the runtime, build script and import hook a port patch ships in `bfa_native/` |

For `execute` and `bench`, `impl` is `{"kind": "reference"}` or
`{"kind": "native", "lib": "/path/ext.so", "ext": "ext_name"}`.

Capabilities tell the engine which optional groups exist: `profile`,
`capture`, `replay`, `plant`, `recipes`, `scope` and `port`, plus `discover`,
`inspect`, `lower`, `glue`, `execute` and `bench` for the lab. They also say
which guarantees hold: `domain_guards` means the glue enforces the developer
domain and equal-length groups, and sends anything outside them to the
original. Without `replay` the engine still times workloads and compares
their output.

## Glue obligations

The glue an adapter generates must:

1. accept only argument representations it can convert exactly, and run the
   original for anything else;
2. enforce the contract's developer domain if it advertises `domain_guards`;
3. re-check any runtime-guarded inferred facts (Python: module constants and
   builtin names the function reads);
4. on `BFA_FALLBACK`, run the original with the untouched arguments
   (mutable arguments are copied in and written back only on `BFA_OK`);
5. count calls and fallbacks, so replay can require that a port actually
   ran natively and production code can monitor fallback rates.

## Port runtime (Python)

A port patch ships `bfa_native/` and adds a hook to each ported module. When
the module is imported, the hook calls
`bfa_native.install(__file__, globals())`. The runtime then:

1. matches the module's file against `kernels.json`;
2. checks the kernel's `target` (arch, OS, and the instruction-set
   extensions BFA read from the kernel's instructions) against this machine;
3. loads `_build/<ext>`, built by `bfa_native/build.py`, which assembles
   `kernel.s` and compiles the glue;
4. binds the original function for fallback;
5. replaces the global name with the native entry point.

The original stays in place on a CPU without the target's extensions (state
`unsupported-cpu`), with a missing build, with `BFA_DISABLE=1`, or for a
second copy of the module. `bfa_native.status()` reports the state, calls and
fallbacks of each kernel.
