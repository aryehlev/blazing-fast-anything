# BFA adapter protocol v1

A language adapter is a process that speaks line-delimited JSON-RPC 2.0 on
stdin/stdout (one request or response per line). The engine starts it with
the project root as working directory, sends `initialize`, and restarts it
after any crash or timeout (a timed-out adapter is killed). Adapters write
logs to stderr only. Candidate code runs inside the adapter process, which is
why the engine first runs every candidate in a separate guard-page harness.

The built-in Python adapter (`adapters/python/`) is the reference
implementation. A custom adapter is configured with
`[project] adapter = "<command line>"`.

## Value encoding

| Type | JSON |
|---|---|
| int (any size) | JSON number with all digits (no rounding), e.g. `123456789012345678901234567890` |
| float | `{"f": <u64 IEEE-754 bit pattern>}` — exact, covers NaN payloads and -0.0 |
| bytes | `{"b": "<hex>"}` |
| bool / null | `true` / `false` / `null` |
| list | JSON array |

An **outcome** of one call: `{"ret": value, "mut": [values of mutable params after the call], "error": "ExceptionTypeName" | null, "fallback": bool, "timeout": bool}`.

## Types and ABI

Portable parameter types: scalars `bigint i64 i32 u64 u32 u8 f64 f32 bool`,
`slice<T>` and `mut_slice<T>`; return types are a scalar or `void`.
Kernel ABI v1:

```c
int32_t bfa_<symbol>(<params>..., <ret>* out);   // returns BFA_OK (0) or BFA_FALLBACK (1)
// slice<T>      → const T* p, size_t p_len     (NULL allowed when p_len == 0)
// mut_slice<T>  → T* p, size_t p_len
// bigint        → int64_t (the glue falls back when a value does not fit)
```

The engine generates `bfa_kernel.h` from the contract; a candidate whose
definition disagrees with the prototype does not compile.

## Methods

| Method | Params | Result |
|---|---|---|
| `initialize` | `root`, `state_dir`, `pin_cpu` | `protocol` (=1), `name`, `version`, `language`, `runtime`, `capabilities` [...], `glue` {`cflags`, `ldflags`} |
| `shutdown` | — | `{}` |
| `discover` | — | `functions`: [{`function`, `file`, `line`, `supported`, `signature`, `lowerable`, `reason`}] |
| `inspect` | `function` | a contract (see CONTRACTS.md): `function`, `language`, `symbol`, `params` [{`name`, `type`}], `returns`, `facts`, `source`, `adapter` (opaque, adapter-private) |
| `lower` | `contract`, `prototype` | `{language: "c", source, notes}` or `{unsupported: reason}` — optional deterministic seed candidate |
| `glue` | `contract`, `ext_name` | `{language: "c", source, cflags, ldflags}` — boundary glue linked with the kernel into one shared library |
| `load_corpus` | `id`, `contract`, `cases` [[args]] | `{cases: n}` — corpora are loaded once and referenced by id |
| `drop_corpus` | `id` | `{}` |
| `execute` | `function`, `impl`, `corpus`, `timeout_ms` | `outcomes` [outcome per case] |
| `bench` | `function`, `impl`, `corpus`, `inner` | `{ns}` — total time for `inner` passes over the corpus |
| `profile` | `script`, `args` | `{wall_s, functions: [{function, self_frac, cum_frac, calls, ...}]}` |
| `capture` | `script`, `functions`, `limit`, `args` | `{samples: {function: [[args]...]}}` — real arguments from a workload run |
| `test_env` | `overrides` [{`function`, `ext`, `lib`}] | `{env: {...}}` — environment that installs candidates into a test/replay run |
| `emit` | `kernels` [{`function`, `ext`, `lib`}], `out_dir` | `{module, files, usage}` — the drop-in artifact |

`impl` is `{"kind": "reference"}` (the original function) or
`{"kind": "native", "lib": "/path/bfa_ext_xxx.so", "ext": "bfa_ext_xxx"}`.

Capabilities tell the engine which optional methods exist (`lower`,
`profile`, `capture`, `test_env`, `emit`) and which guarantees hold:
`domain_guards` means the glue enforces the developer domain and equal-length
groups, sending anything outside them to the original.

## Glue obligations

The glue an adapter generates must:

1. accept only argument representations it can convert exactly, and run the
   original for anything else;
2. enforce the contract's developer domain if it advertises `domain_guards`;
3. re-check any runtime-guarded inferred facts (Python: module constants and
   builtin names the function reads);
4. on `BFA_FALLBACK`, run the original with the untouched arguments
   (mutable arguments are copied in and written back only on `BFA_OK`);
5. count calls and fallbacks so `execute` can report `fallback` per case and
   production code can monitor fallback rates.
