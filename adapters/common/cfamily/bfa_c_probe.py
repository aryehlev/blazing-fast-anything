"""Profiling and argument capture for C and C++ (runner side; test scaffolding).

There is no profiler to attach to a C program, and BFA must not edit the
project's build. So the workload runs in an instrumented *copy* of the
project: in each source file, every function `f` is renamed
`bfa_prof_impl_<k>` and followed by a wrapper `f` with the same signature
that counts and times the call (self and total ticks: rdtsc on x86-64, the
virtual counter on AArch64) and, for capture, records the arguments of a
sample of calls (the first ones and every power of two). The runtime is a
block of static functions put at the top of each file; it calls the C
library through assembler names (no #include, so the file's own feature
macros keep their meaning) and writes, at exit, one line per function to
the file named by BFA_PROF_OUT. The workload command is run unchanged in
the copy, so whatever builds the project builds the instrumented code.
"""

import json
import os
import random
import re
import shutil
import subprocess
import time

COPY_SKIP = {".git", ".bfa", "_build", "target", "node_modules", "bfa_native", ".cache"}

RUNTIME = r"""/* ---- bfa profiling runtime (instrumented copy for `bfa scan`; never in the project) ---- */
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
__attribute__((weak)) unsigned long long bfa_p_child = 0;
#ifdef __cplusplus
}
#endif
static unsigned long long bfa_p_calls[@N@], bfa_p_self[@N@], bfa_p_total[@N@], bfa_p_seen[@N@], bfa_p_kept[@N@],
    bfa_p_skip[@N@];
static unsigned long long bfa_p_t0, bfa_p_n0;
static void *bfa_p_cap;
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
static __attribute__((unused)) void bfa_p_exit(int k, unsigned long long t0, unsigned long long c0) {
    unsigned long long dt = bfa_p_ticks() - t0;
    bfa_p_calls[k] += 1;
    bfa_p_total[k] += dt;
    bfa_p_self[k] += dt - (bfa_p_child - c0);
    bfa_p_child = c0 + dt;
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
    if (!bfa_p_cap) {
        const char *path = bfa_p_getenv("BFA_CAP_OUT");
        if (!path) return;
        bfa_p_cap = bfa_p_fopen(path, "a");
        if (!bfa_p_cap) return;
    }
    bfa_p_fputs(s, bfa_p_cap);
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
    unsigned long long c = ++bfa_p_seen[k];
    int i;
    if (bfa_p_kept[k] >= @CAP@ || !(c <= 8 || (c & (c - 1)) == 0)) return 0;
    for (i = 0; i < nslices; i++) {
        if (lens[i] < 0 || lens[i] > @MAXE@) { bfa_p_skip[k]++; return 0; }
    }
    bfa_p_kept[k]++;
    return 1;
}
__attribute__((constructor)) static void bfa_p_start(void) {
    bfa_p_t0 = bfa_p_ticks();
    bfa_p_n0 = bfa_p_ns();
}
__attribute__((destructor)) static void bfa_p_dump(void) {
    char line[160], *p;
    int k;
    const char *path = bfa_p_getenv("BFA_PROF_OUT");
    void *f = path ? bfa_p_fopen(path, "a") : 0;
    if (bfa_p_cap) bfa_p_fclose(bfa_p_cap);
    bfa_p_cap = 0;
    if (!f) return;
    p = line; *p++ = 'L'; *p++ = ' ';
    p = bfa_p_dec(p, bfa_p_getpid()); *p++ = ' ';
    p = bfa_p_dec(p, (long long)(bfa_p_ns() - bfa_p_n0)); *p++ = ' ';
    p = bfa_p_dec(p, (long long)(bfa_p_ticks() - bfa_p_t0)); *p++ = '\n'; *p = 0;
    bfa_p_fputs(line, f);
    for (k = 0; k < @N@; k++) {
        if (!bfa_p_calls[k] && !bfa_p_seen[k]) continue;
        p = line; *p++ = 'P'; *p++ = ' ';
        p = bfa_p_dec(p, k); *p++ = ' ';
        p = bfa_p_dec(p, (long long)bfa_p_calls[k]); *p++ = ' ';
        p = bfa_p_dec(p, (long long)bfa_p_self[k]); *p++ = ' ';
        p = bfa_p_dec(p, (long long)bfa_p_total[k]); *p++ = ' ';
        p = bfa_p_dec(p, (long long)bfa_p_skip[k]); *p++ = '\n'; *p = 0;
        bfa_p_fputs(line, f);
    }
    bfa_p_fclose(f);
}
/* ---- end of the bfa profiling runtime ---- */
"""


def split_params(s):
    """Top-level comma split of a parameter list."""
    out, depth, cur = [], 0, ""
    for ch in s:
        if ch in "(<[":
            depth += 1
        elif ch in ")>]":
            depth -= 1
        if ch == "," and depth == 0:
            out.append(cur)
            cur = ""
        else:
            cur += ch
    if cur.strip():
        out.append(cur)
    return [x.strip() for x in out]


def param_names(plist):
    plist = plist.strip()
    if plist in ("", "void"):
        return []
    names = []
    for p in split_params(plist):
        if p == "..." or "=" in p:
            return None
        m = re.search(r"\(\s*[*&]\s*(\w+)\s*\)", p)
        if m:
            names.append(m.group(1))
            continue
        p = re.sub(r"\[[^\]]*\]", "", p).strip()
        m = re.search(r"(\w+)\s*$", p)
        if not m or m.group(1) in ("int", "double", "char", "long", "short", "unsigned", "signed", "float", "void",
                                   "const", "size_t", "bool", "_Bool"):
            return None
        names.append(m.group(1))
    return names


def capture_code(k, c, names):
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


def instrument(text, items, n, cxx, cap=320, max_elems=1 << 16):
    """The file with each function in items ([(k, item)]) renamed and wrapped."""
    from bfa_c_front import blank_code
    code = blank_code(text)
    edits = []  # (offset, remove_len, insert)
    done = 0
    for k, it in items:
        if "#" in text[it["start"]:it["open"]]:
            continue
        head = code[it["start"]:it["open"]]
        name = it["name"]
        if it.get("qual", name) == "main":
            continue  # main returns 0 by falling off its end, which a renamed copy may not do
        rel = it["name_pos"] - it["start"]
        if head[rel:rel + len(name)] != name:
            continue
        before = head[:rel]
        m = re.match(r"\s*\((.*)\)([^()]*)$", head[rel + len(name):], re.S)
        if not m:
            continue
        names = param_names(m.group(1))
        if names is None or (not cxx and "inline" in before and "static" not in before):
            continue
        if re.search(r"\b(template|operator)\b", head):
            continue
        is_void = bool(re.search(r"\bvoid\s*$", re.sub(r"\b(static|inline|extern|__inline__|__inline)\b", "", before)))
        impl = f"bfa_prof_impl_{k}"
        args = ", ".join(names)
        cap_stmt = capture_code(k, it["c"], names) if it.get("c") and it.get("capture") else ""
        call = f"{impl}({args})"
        if is_void:
            body = f"{call};\n    bfa_p_exit({k}, bfa_t0, bfa_c0);"
        else:
            decl = f"auto &&bfa_r = {call};" if cxx else f"__typeof__({call}) bfa_r = {call};"
            body = f"{decl}\n    bfa_p_exit({k}, bfa_t0, bfa_c0);\n    return bfa_r;"
        wrapper = (f"\n{head.rstrip()};\n{head.rstrip()} {{\n"
                   f"    unsigned long long bfa_c0 = bfa_p_child, bfa_t0;\n"
                   + (f"    {cap_stmt}\n" if cap_stmt else "")
                   + f"    bfa_t0 = bfa_p_ticks();\n    {body}\n}}\n")
        edits.append((it["name_pos"], len(name), impl))
        edits.append((it["close"] + 1, 0, wrapper))
        done += 1
    if not done:
        return None
    out = text
    for at, rm, ins in sorted(edits, key=lambda e: e[0], reverse=True):
        out = out[:at] + ins + out[at + rm:]
    rt = RUNTIME.replace("@N@", str(max(n, 1))).replace("@CAP@", str(cap)).replace("@MAXE@", str(max_elems))
    # Once per translation unit: a source file and the headers it includes may all be instrumented.
    return "#ifndef BFA_P_RUNTIME\n#define BFA_P_RUNTIME 1\n" + rt + "#endif\n#line 1\n" + out


def _copy(root, dst):
    def ignore(d, names):
        return [x for x in names if x in COPY_SKIP or (d == root and x.startswith(".bfa"))]
    shutil.copytree(root, dst, symlinks=True, ignore=ignore)


def run_instrumented(r, plan, run, capture=False, limit=160, max_elems=1 << 16):
    base = os.path.join(r.cache, f"probe-{os.getpid()}-{int(time.time() * 1000)}")
    proj = os.path.join(base, "project")
    os.makedirs(base)
    try:
        _copy(r.root, proj)
        by_file = {}
        for k, it in enumerate(plan):
            if capture:
                it = dict(it, capture=True)
            by_file.setdefault(it["file"], []).append((k, it))
        cxx = r.lang == "c++"
        for rel, items in by_file.items():
            path = os.path.join(proj, rel)
            with open(path, encoding="utf-8", errors="replace") as fh:
                text = fh.read()
            new = instrument(text, items, len(plan), cxx, cap=max(2 * limit, 16), max_elems=max_elems)
            if new is not None:
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(new)
        prof = os.path.join(base, "profile.txt")
        cap = os.path.join(base, "capture.txt")
        env = dict(os.environ, BFA_PROF_OUT=prof)
        if capture:
            env["BFA_CAP_OUT"] = cap
        env.pop("BFA_RUNNER_FDS", None)
        t0 = time.monotonic()
        p = subprocess.run(run, cwd=proj, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
                           timeout=3600)
        wall = time.monotonic() - t0
        if p.returncode != 0:
            raise RuntimeError(f"the workload failed in the instrumented copy (exit {p.returncode}):\n"
                               + (p.stderr or p.stdout)[-1500:])
        lines = open(prof).read().splitlines() if os.path.exists(prof) else []
        caps = open(cap).read().splitlines() if capture and os.path.exists(cap) else []
        return wall, lines, caps
    finally:
        shutil.rmtree(base, ignore_errors=True)


def _parse(plan, lines):
    life_ns, life_ticks = {}, {}
    stats = {}
    for ln in lines:
        f = ln.split()
        if f[0] == "L" and len(f) == 4:
            pid = f[1]
            if int(f[3]) > life_ticks.get(pid, -1):
                life_ns[pid], life_ticks[pid] = int(f[2]), int(f[3])
        elif f[0] == "P" and len(f) >= 5:
            k = int(f[1])
            s = stats.setdefault(k, [0, 0, 0, 0])
            s[0] += int(f[2])
            s[1] += int(f[3])
            s[2] += int(f[4])
            s[3] += int(f[5]) if len(f) > 5 else 0
    ns = sum(life_ns.values())
    ticks = sum(life_ticks.values())
    return ns, ticks, stats


def profile(r, p):
    plan = p["plan"]
    run = p["run"]
    if not run:
        raise ValueError("no workload command")
    wall, lines, _ = run_instrumented(r, plan, run)
    ns, ticks, stats = _parse(plan, lines)
    if not ticks:
        raise RuntimeError("the instrumented workload wrote no profile (does it exit normally, through "
                           "return from main or exit()?)")
    per_tick = ns / ticks / 1e9
    funcs = []
    for k, (calls, self_t, total_t, _skip) in stats.items():
        it = plan[k]
        funcs.append({"function": it["function"], "file": it["file"], "line": it["line"], "calls": calls,
                      "self": self_t * per_tick, "total": total_t * per_tick,
                      "self_frac": self_t / ticks, "cum_frac": total_t / ticks,
                      "portable": bool(it.get("portable", True))})
    funcs.sort(key=lambda f: -f["self"])
    return {"wall_s": wall, "profiled_s": ns / 1e9, "functions": funcs}


def capture(r, p):
    plan = p["plan"]
    wall, lines, caps = run_instrumented(r, plan, p["run"], capture=True, limit=p.get("limit", 160),
                                         max_elems=p.get("max_elems", 1 << 16))
    _, _, stats = _parse(plan, lines)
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
