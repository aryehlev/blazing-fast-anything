"""Profiling and argument capture for C and C++ (runner side; test scaffolding).

There is no profiler to attach to a C program, and BFA must not edit the
project's build. So the workload runs in an instrumented *copy* of the
project: the body of each function begins with a variable whose attribute
`cleanup` calls the probe again however the function ends (a return, the end
of `main`, an exception). The probe counts and times the call (self and total
ticks: rdtsc on x86-64, the virtual counter on AArch64) and, for capture,
records the arguments of a sample of calls (the first ones and every power of
two). It is a header of static functions, which takes the C library through
assembler names (no #include, so the file's own feature macros keep their
meaning) and writes, at exit, one line per function to the file named by
BFA_PROF_OUT. The workload command is run unchanged in the copy, so whatever
builds the project builds the instrumented code.

Reading the clock twice takes longer than many a function does. Of functions
that take less than 200 ns on average, one call in about 32 is timed and
counts for the others; the others only keep the books right. What the probes
themselves take is measured when the program starts, and the clock that they
read leaves it out.
"""

import json
import os
import random
import re
import shutil
import subprocess
import time

COPY_SKIP = {".git", ".bfa", "_build", "target", "node_modules", "bfa_native", ".cache"}

RUNTIME = r"""/* bfa profiling runtime (instrumented copy for `bfa scan`; never in the project) */
#ifndef BFA_P_RUNTIME
#define BFA_P_RUNTIME 1
#pragma GCC system_header
#if defined(__APPLE__)
#define BFA_P_SYM(x) "_" #x
#define BFA_P_MONO 6
#else
#define BFA_P_SYM(x) #x
#define BFA_P_MONO 1
#endif
#ifdef __cplusplus
extern "C" {
#endif
struct bfa_p_ts { long long s; long ns; };
int bfa_p_clock(int, struct bfa_p_ts *) __asm__(BFA_P_SYM(clock_gettime));
void *bfa_p_fopen(const char *, const char *) __asm__(BFA_P_SYM(fopen));
int bfa_p_fputs(const char *, void *) __asm__(BFA_P_SYM(fputs));
int bfa_p_fclose(void *) __asm__(BFA_P_SYM(fclose));
char *bfa_p_getenv(const char *) __asm__(BFA_P_SYM(getenv));
int bfa_p_getpid(void) __asm__(BFA_P_SYM(getpid));
/* Times are in 1/1024 ticks. */
struct bfa_p_frame { unsigned long long t0, below; int k, up; unsigned weight; unsigned char outer; };
/* Of this thread: the time spent below the innermost frame, what the probes took, and that frame's function (from 1). */
struct bfa_p_state { unsigned long long child, lost; int top; };
__attribute__((weak)) __thread struct bfa_p_state bfa_p_me = {0, 0, 0};
/* Of the program (each shared library may have its own). `sum` to `each` are about a function's inner calls (within
   another call of it) and its outer ones; `since` to `low` about an outer call that is not over. */
struct bfa_p_table {
    unsigned long long calls[@N@ + 1], self[@N@ + 1], total[@N@ + 1], seen[@N@ + 1], kept[@N@ + 1], skip[@N@ + 1];
    unsigned long long sum[2 * @N@ + 2], since[@N@ + 1], low[@N@ + 1], t0, real0, ns0, rand;
    unsigned long long cost[4]; /* of a function's call of itself, of one not timed, of one timed; what that one sees */
    unsigned timed[2 * @N@ + 2], by[@N@ + 1];
    unsigned char open[@N@ + 1], left[2 * @N@ + 2], each[2 * @N@ + 2], done;
    void *cap;
};
__attribute__((weak)) struct bfa_p_table bfa_p;
#ifdef __cplusplus
}
#endif
static __inline__ __attribute__((unused)) unsigned long long bfa_p_ticks(void) {
#if defined(__x86_64__) || defined(__i386__)
    return __builtin_ia32_rdtsc();
#elif defined(__aarch64__)
    unsigned long long v;
    __asm__ __volatile__("mrs %0, cntvct_el0" : "=r"(v));
    return v;
#else
    struct bfa_p_ts t;
    bfa_p_clock(BFA_P_MONO, &t);
    return (unsigned long long)t.s * 1000000000ull + (unsigned long long)t.ns;
#endif
}
static __attribute__((unused)) unsigned long long bfa_p_ns(void) {
    struct bfa_p_ts t;
    bfa_p_clock(BFA_P_MONO, &t);
    return (unsigned long long)t.s * 1000000000ull + (unsigned long long)t.ns;
}
static __inline__ __attribute__((unused)) unsigned long long bfa_p_now(void) {
    return bfa_p_ticks() * 1024 - bfa_p_me.lost;
}
/* How many calls the timed one stands for (17 to 48), and how many there are to the next one. */
static __attribute__((noinline, unused)) unsigned bfa_p_next(int j) {
    unsigned w = bfa_p.each[j];
    bfa_p.rand ^= bfa_p.rand << 13;
    bfa_p.rand ^= bfa_p.rand >> 7;
    bfa_p.rand ^= bfa_p.rand << 17;
    bfa_p.left[j] = bfa_p.each[j] = (unsigned char)(17 + (bfa_p.rand & 31));
    return w;
}
static __inline__ __attribute__((unused)) struct bfa_p_frame bfa_p_enter(int k) {
    struct bfa_p_frame f;
    int j;
    bfa_p.calls[k] += 1;
    f.t0 = 0;
    f.below = bfa_p_me.child;
    f.up = bfa_p_me.top;
    f.weight = 0;
    f.outer = 0;
    f.k = -1;
    if (f.up == k + 1) return f; /* calls itself: the frame it has is enough */
    f.k = k;
    f.outer = !bfa_p.open[k];
    bfa_p.open[k] = 1;
    bfa_p_me.top = k + 1;
    j = 2 * k + f.outer;
    if (!bfa_p.left[j]) f.weight = 1;
    else if (!--bfa_p.left[j]) f.weight = bfa_p_next(j);
    if (!f.weight) return f;
    if (f.outer) {
        bfa_p.by[k] = f.weight;
        bfa_p.low[k] = f.below;
        bfa_p.since[k] = bfa_p_now();
    }
    f.t0 = bfa_p_now();
    return f;
}
static __attribute__((noinline, unused)) void bfa_p_time(const struct bfa_p_frame *f, unsigned long long t1) {
    int k = f->k, j = 2 * k + f->outer;
    unsigned long long dt = t1 - f->t0 - bfa_p.cost[3];
    bfa_p.self[k] += f->weight * (dt - (bfa_p_me.child - f->below));
    bfa_p_me.child = f->below + f->weight * dt;
    if (f->outer) {
        bfa_p.total[k] += f->weight * dt;
        bfa_p.since[k] = 0;
    }
    bfa_p.sum[j] += dt;
    if (++bfa_p.timed[j] % 256 == 0) {
        double mean = (double)(long long)bfa_p.sum[j] / 256 / 1024;
        if (mean * (double)(bfa_p_ns() - bfa_p.ns0) / (double)(bfa_p_ticks() - bfa_p.real0) >= 200) bfa_p.left[j] = 0;
        else if (!bfa_p.left[j]) bfa_p_next(j);
        bfa_p.sum[j] = 0;
    }
    bfa_p_me.lost += bfa_p.cost[2];
}
static __inline__ __attribute__((unused)) void bfa_p_leave(struct bfa_p_frame *f) {
    if (f->k < 0) {
        bfa_p_me.lost += bfa_p.cost[0];
        return;
    }
    if (f->weight) {
        bfa_p_time(f, bfa_p_now());
    } else {
        bfa_p_me.child = f->below; /* those that are timed count for it */
        bfa_p_me.lost += bfa_p.cost[1];
    }
    bfa_p_me.top = f->up;
    if (f->outer) bfa_p.open[f->k] = 0;
}
static __attribute__((unused)) char *bfa_p_dec(char *p, long long v) {
    char tmp[24];
    int n = 0;
    unsigned long long u = v < 0 ? 0ull - (unsigned long long)v : (unsigned long long)v;
    if (v < 0) *p++ = '-';
    do { tmp[n++] = (char)('0' + u % 10); u /= 10; } while (u);
    while (n) *p++ = tmp[--n];
    *p = 0;
    return p;
}
static __attribute__((unused)) char *bfa_p_hex(char *p, unsigned long long v, int digits) {
    int i;
    for (i = digits - 1; i >= 0; i--) *p++ = "0123456789abcdef"[(v >> (4 * i)) & 15];
    *p = 0;
    return p;
}
static __attribute__((unused)) void bfa_p_put(const char *s) {
    if (!bfa_p.cap) {
        const char *path = bfa_p_getenv("BFA_CAP_OUT");
        if (!path) return;
        bfa_p.cap = bfa_p_fopen(path, "a");
        if (!bfa_p.cap) return;
    }
    bfa_p_fputs(s, bfa_p.cap);
}
static __attribute__((unused)) void bfa_p_f64(double x) {
    char b[32], *p = b;
    unsigned long long u;
    __builtin_memcpy(&u, &x, 8);
    *p++ = '{'; *p++ = '"'; *p++ = 'f'; *p++ = '"'; *p++ = ':'; *p++ = '"';
    p = bfa_p_hex(p, u, 16);
    *p++ = '"'; *p++ = '}'; *p = 0;
    bfa_p_put(b);
}
static __attribute__((unused)) void bfa_p_int(long long v) {
    char b[32];
    if (v > 9007199254740992LL || v < -9007199254740992LL) {
        char *p = b;
        *p++ = '{'; *p++ = '"'; *p++ = 'i'; *p++ = '"'; *p++ = ':'; *p++ = '"';
        p = bfa_p_dec(p, v);
        *p++ = '"'; *p++ = '}'; *p = 0;
    } else {
        bfa_p_dec(b, v);
    }
    bfa_p_put(b);
}
static __attribute__((unused)) void bfa_p_bytes(const unsigned char *d, long long n) {
    char b[4];
    long long i;
    bfa_p_put("{\"b\":\"");
    for (i = 0; i < n; i++) { bfa_p_hex(b, d[i], 2); bfa_p_put(b); }
    bfa_p_put("\"}");
}
static __attribute__((unused)) int bfa_p_take(int k, int nslices, const long long *lens) {
    unsigned long long c = ++bfa_p.seen[k];
    int i;
    if (bfa_p.kept[k] >= @CAP@ || !(c <= 8 || (c & (c - 1)) == 0)) return 0;
    for (i = 0; i < nslices; i++) {
        if (lens[i] < 0 || lens[i] > @MAXE@) { bfa_p.skip[k]++; return 0; }
    }
    bfa_p.kept[k]++;
    return 1;
}
/* What a probe takes: the least of some rounds of calls of an empty function, without and with one. In real code the
   processor does more of it at the same time, so half is taken off of calls that are not timed: a function that makes
   very many may seem slower than it is, but not faster. */
static __attribute__((noinline, unused)) void bfa_p_bare(void) { __asm__ __volatile__("" : : : "memory"); }
static __attribute__((noinline, unused)) void bfa_p_empty(void) {
    struct bfa_p_frame f __attribute__((cleanup(bfa_p_leave))) = bfa_p_enter(@N@); /* the table has room for it */
    __asm__ __volatile__("" : : : "memory");
}
static __attribute__((noinline, unused)) void bfa_p_measure(void) {
    unsigned long long cost[4] = {0, 0, 0, 0}, bare = 0;
    struct bfa_p_state was = bfa_p_me;
    int kind, round, i;
    for (kind = -1; kind < 3; kind++) {
        unsigned long long best = ~0ull;
        for (round = 0; round < 16; round++) {
            unsigned long long t;
            bfa_p.self[@N@] = 0;
            bfa_p_me.top = kind ? 0 : @N@ + 1;
            bfa_p.left[2 * @N@ + 1] = kind == 1 ? 255 : 0;
            t = bfa_p_ticks();
            for (i = 0; i < 64; i++) {
                if (kind < 0) bfa_p_bare();
                else bfa_p_empty();
            }
            t = (bfa_p_ticks() - t) * (1024 / 64);
            if (t < best) {
                best = t;
                if (kind == 2) cost[3] = bfa_p.self[@N@] / 64;
            }
        }
        if (kind < 0) bare = best;
        else cost[kind] = best > bare ? (best - bare) / (kind == 2 ? 1 : 2) : 0;
    }
    for (i = 0; i < 4; i++) bfa_p.cost[i] = cost[i];
    bfa_p_me = was;
}
__attribute__((constructor)) static void bfa_p_start(void) {
    if (bfa_p.t0) return;
    bfa_p.rand = 88172645463325252ull;
    bfa_p.real0 = bfa_p_ticks();
    bfa_p.ns0 = bfa_p_ns();
    bfa_p_measure();
    bfa_p.real0 = bfa_p_ticks();
    bfa_p.ns0 = bfa_p_ns();
    bfa_p.t0 = bfa_p_now();
}
/* The outer calls that are not over: exit() was called in them. The latest first: it was called by the others. */
static __attribute__((noinline, unused)) void bfa_p_unfinished(unsigned long long now) {
    unsigned long long child = bfa_p_me.child;
    for (;;) {
        unsigned long long dt;
        int k, last = -1;
        for (k = 0; k < @N@; k++)
            if (bfa_p.open[k] && bfa_p.since[k] && (last < 0 || bfa_p.since[k] > bfa_p.since[last])) last = k;
        if (last < 0) return;
        dt = now - bfa_p.since[last];
        bfa_p.self[last] += bfa_p.by[last] * (dt - (child - bfa_p.low[last]));
        bfa_p.total[last] += bfa_p.by[last] * dt;
        child = bfa_p.low[last] + bfa_p.by[last] * dt;
        bfa_p.since[last] = 0;
    }
}
__attribute__((destructor)) static void bfa_p_dump(void) {
    char line[160], *p;
    int k;
    unsigned long long now = bfa_p_now(), ns = bfa_p_ns() - bfa_p.ns0, real = (bfa_p_ticks() - bfa_p.real0) * 1024 + 1, own;
    const char *path = bfa_p_getenv("BFA_PROF_OUT");
    void *f;
    if (bfa_p.done) return;
    bfa_p.done = 1;
    f = path ? bfa_p_fopen(path, "a") : 0;
    if (bfa_p.cap) bfa_p_fclose(bfa_p.cap);
    bfa_p.cap = 0;
    if (!f) return;
    if (!@JUMPS@) bfa_p_unfinished(now);
    now -= bfa_p.t0;
    own = (unsigned long long)((double)ns * (double)now / (double)real);
    p = line; *p++ = 'L'; *p++ = ' ';
    p = bfa_p_dec(p, bfa_p_getpid()); *p++ = ' ';
    p = bfa_p_dec(p, (long long)own); *p++ = ' ';
    p = bfa_p_dec(p, (long long)now); *p++ = ' ';
    p = bfa_p_dec(p, (long long)(ns - own)); *p++ = '\n'; *p = 0;
    bfa_p_fputs(line, f);
    for (k = 0; k < @N@; k++) {
        if (!bfa_p.calls[k] && !bfa_p.seen[k]) continue;
        p = line; *p++ = 'P'; *p++ = ' ';
        p = bfa_p_dec(p, k); *p++ = ' ';
        p = bfa_p_dec(p, (long long)bfa_p.calls[k]); *p++ = ' ';
        p = bfa_p_dec(p, (long long)bfa_p.self[k]); *p++ = ' ';
        p = bfa_p_dec(p, (long long)bfa_p.total[k]); *p++ = ' ';
        p = bfa_p_dec(p, (long long)bfa_p.skip[k]); *p++ = '\n'; *p = 0;
        bfa_p_fputs(line, f);
    }
    bfa_p_fclose(f);
}
#endif
"""


def capture_code(k, c):
    """The statement recording one call's arguments in contract order."""
    params = c["params"]
    lens, parts = [], []
    for p in params:
        if p["role"] != "slice":
            continue
        if p.get("cxx"):
            lens.append(f"(long long){p['name']}.size()")
        else:
            ln = next(q for q in params if q["role"] == "len" and q["group_first"] == p["group_first"])
            lens.append(f"(long long){ln['name']}")
    first = True
    for p in params:
        if p["role"] == "len":
            continue
        if not first:
            parts.append('bfa_p_put(",");')
        first = False
        nm = p["name"]
        if p["role"] == "slice":
            if p.get("cxx"):
                data, n = f"{nm}.data()", f"(long long){nm}.size()"
            else:
                ln = next(q for q in params if q["role"] == "len" and q["group_first"] == p["group_first"])
                data, n = nm, f"(long long){ln['name']}"
            if p["elem"] == "u8":
                parts.append(f"bfa_p_bytes((const unsigned char *){data}, {n});")
            else:
                fn = "bfa_p_f64" if p["elem"] == "f64" else "bfa_p_int"
                cast = "" if p["elem"] == "f64" else "(long long)"
                parts.append(f'{{ long long bfa_i; bfa_p_put("["); for (bfa_i = 0; bfa_i < {n}; bfa_i++) '
                             f'{{ if (bfa_i) bfa_p_put(","); {fn}({cast}{data}[bfa_i]); }} bfa_p_put("]"); }}')
        else:
            kd = p["kind"]
            if kd == "f64":
                parts.append(f"bfa_p_f64({nm});")
            elif kd == "bool":
                parts.append(f'bfa_p_put({nm} ? "true" : "false");')
            else:
                parts.append(f"bfa_p_int((long long){nm});")
    lens_arr = ", ".join(lens) or "0"
    return (f"{{ long long bfa_l[] = {{{lens_arr}}}; if (bfa_p_take({k}, {len(lens)}, bfa_l)) {{ "
            f'bfa_p_put("C {k} ["); ' + " ".join(parts) + ' bfa_p_put("]\\n"); } }')


def instrument(text, items, header):
    """The file with a probe at the start of the body of each function in items ([(k, item)]); its lines stay."""
    probes = []
    for k, it in items:
        begin = f"bfa_p_enter({k})"
        probes += [(at, f"{k}_{at}", begin) for at in it.get("lambdas") or [] if not it.get("capture")]
        if it.get("capture"):
            begin = f"__extension__ ({{ {capture_code(k, it['c'])} {begin}; }})"
        probes.append((it["open"], k, begin))
    out = text
    for at, name, begin in sorted(probes, key=lambda x: -x[0]):
        out = (out[:at + 1] + f" struct bfa_p_frame bfa_p_here_{name} __attribute__((cleanup(bfa_p_leave), unused)) = {begin};"
               + out[at + 1:])
    return f'#include "{header}"\n#line 1\n' + out


def _copy(root, dst):
    def ignore(d, names):
        return [x for x in names if x in COPY_SKIP or (d == root and x.startswith(".bfa"))]
    shutil.copytree(root, dst, symlinks=True, ignore=ignore)


class NotBuilt(RuntimeError):
    pass


def run_instrumented(r, plan, run, build, capture=False, limit=160, max_elems=1 << 16):
    """The workload in a copy of the project with probes in its functions, built by its own command or by `build`."""
    base = os.path.join(r.cache, f"probe-{os.getpid()}-{int(time.time() * 1000)}")
    proj = os.path.join(base, "project")
    os.makedirs(base)
    try:
        _copy(r.root, proj)
        by_file = {}
        for k, it in enumerate(plan):
            if not it.get("left_out"):
                by_file.setdefault(it["file"], []).append((k, dict(it, capture=True) if capture else it))
        header = os.path.join(base, "bfa_probe.h")
        jumps = False       # functions that the program jumps out of are never over
        for rel, items in by_file.items():
            path = os.path.join(proj, rel)
            with open(path, encoding="latin-1", newline="") as fh:      # its bytes, as the plan counts them
                text = fh.read()
            jumps = jumps or bool(re.search(r"\b(?:_?_?(?:sig)?longjmp|setcontext|swapcontext)\b", text))
            with open(path, "w", encoding="latin-1", newline="") as fh:
                fh.write(instrument(text, items, header))
        with open(header, "w") as fh:
            fh.write(RUNTIME.replace("@N@", str(len(plan))).replace("@CAP@", str(max(2 * limit, 16)))
                     .replace("@MAXE@", str(max_elems)).replace("@JUMPS@", str(int(jumps))))
        prof = os.path.join(base, "profile.txt")
        cap = os.path.join(base, "capture.txt")
        env = dict(os.environ, BFA_PROF_OUT=prof)
        if capture:
            env["BFA_CAP_OUT"] = cap
        env.pop("BFA_RUNNER_FDS", None)
        if build:
            p = subprocess.run(build, cwd=proj, env={k: v for k, v in env.items() if k not in ("BFA_PROF_OUT", "BFA_CAP_OUT")},
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace", timeout=3600)
            if p.returncode != 0:
                raise NotBuilt(f"the build failed in the instrumented copy (exit {p.returncode}):\n" + (p.stderr or p.stdout)[-1500:])
        t0 = time.monotonic()
        p = subprocess.run(run, cwd=proj, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
                           timeout=3600)
        wall = time.monotonic() - t0
        if p.returncode != 0:
            raise (RuntimeError if build else NotBuilt)(f"the workload failed in the instrumented copy (exit {p.returncode}):\n"
                                                        + (p.stderr or p.stdout)[-1500:])
        lines = open(prof).read().splitlines() if os.path.exists(prof) else []
        caps = open(cap).read().splitlines() if capture and os.path.exists(cap) else []
        return wall, lines, caps
    finally:
        shutil.rmtree(base, ignore_errors=True)


def _parse(lines):
    """How long the program ran without its probes, in ns and in ticks, what they took, in ns, and {k: [calls, self, total,
    skipped]}."""
    lives, stats = {}, {}
    for ln in lines:
        f = ln.split()
        if f[0] == "L" and len(f) == 5:     # each shared library of a process may write one
            life = tuple(int(x) for x in f[2:])
            if f[1] not in lives or life[1] > lives[f[1]][1]:
                lives[f[1]] = life
        elif f[0] == "P" and len(f) >= 5:
            k = int(f[1])
            s = stats.setdefault(k, [0, 0, 0, 0])
            s[0] += int(f[2])
            s[1] += int(f[3])
            s[2] += int(f[4])
            s[3] += int(f[5]) if len(f) > 5 else 0
    ns, ticks, lost = (sum(life[i] for life in lives.values()) for i in range(3))
    return ns, ticks, lost, stats


def profile(r, p):
    plan = p["plan"]
    run = p["run"]
    if not run:
        raise ValueError("no workload command")
    try:
        wall, lines, _ = run_instrumented(r, plan, run, p.get("build"))
    except NotBuilt:        # code that does not compile with a probe in it: then only plain functions have one
        plain = [dict(it, left_out=not it.get("plain")) for it in plan]
        if all(it["left_out"] for it in plain) or not any(it["left_out"] for it in plain):
            raise
        wall, lines, _ = run_instrumented(r, plain, run, p.get("build"))
    ns, ticks, lost, stats = _parse(lines)
    if not ticks:
        raise RuntimeError("the instrumented workload wrote no profile: it must be built by its own command or by "
                           "`[checks] build`, and exit through a return from main or exit()")
    per_tick = ns / ticks / 1e9
    funcs = []
    for k, (calls, self_t, total_t, _skip) in stats.items():
        it = plan[k]
        total_t = max(total_t, 0)
        self_t = min(max(self_t, 0), total_t)       # threads: `total` is while any of them was in it
        funcs.append({"function": it["function"], "file": it["file"], "line": it["line"], "calls": calls,
                      "self": self_t * per_tick, "total": total_t * per_tick,
                      "self_frac": min(1.0, self_t / ticks), "cum_frac": min(1.0, total_t / ticks),
                      "portable": bool(it.get("portable", True))})
    funcs.sort(key=lambda f: -f["self"])
    return {"wall_s": max(wall - lost / 1e9, ns / 1e9), "profiled_s": ns / 1e9, "functions": funcs}


def capture(r, p):
    plan = p["plan"]
    wall, lines, caps = run_instrumented(r, plan, p["run"], p.get("build"), capture=True, limit=p.get("limit", 160),
                                         max_elems=p.get("max_elems", 1 << 16))
    stats = _parse(lines)[-1]
    samples, calls, skipped, distinct = {}, {}, {}, {}
    for ln in caps:
        if not ln.startswith("C "):
            continue
        _, k, rest = ln.split(" ", 2)
        try:
            args = json.loads(rest)
        except ValueError:
            continue
        samples.setdefault(plan[int(k)]["function"], []).append(args)
    rng = random.Random(p.get("seed", 0))
    limit = p.get("limit", 160)
    for k, it in enumerate(plan):
        f = it["function"]
        got = samples.get(f, [])
        uniq, seen = [], set()
        for a in got:
            key = json.dumps(a, sort_keys=True)
            if key not in seen:
                seen.add(key)
                uniq.append(a)
        if len(uniq) > limit:
            uniq = rng.sample(uniq, limit)
        samples[f] = uniq
        distinct[f] = len(seen)
        st = stats.get(k)
        calls[f] = st[0] if st else 0
        skipped[f] = st[3] if st else 0
    return {"samples": samples, "calls": calls, "skipped": skipped, "distinct": distinct, "wall_s": wall}
