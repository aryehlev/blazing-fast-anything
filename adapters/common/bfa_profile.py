"""Profiles of programs that are measured with a timer in each function (C, C++, C#, Rust).

A timer takes longer than many a small function, and it keeps the compiler from
putting that function into its callers. The packs leave out what the timers
take, as well as that can be known. Where small functions are called so often
that their timers take a good part of the time, this is not enough: then the
program runs again without those timers. The second run says how long each
function takes together with the small ones that it calls, and the first one how
they share that time.
"""

SMALL = 200e-9      # seconds: a function that takes less is a small one
OFTEN = 256         # calls
ROUNDS = 200        # small functions may call each other


def profile(measure, about):
    """The profile of a program, as the adapter protocol has it.

    `measure(without)` runs the program with a timer in each function but those
    `without`, and says:

        wall_s      how long the program ran, without what the timers took
        profiled_s  the time that the functions' shares are of
        timer_s     what the timer takes in a call that is not timed itself
        call_s      what a call of a function takes that does nothing
        functions   {key: {"calls", "self", "total" (in seconds), "callers"}}

    `callers` is {key of a function, or None for all other code: calls}.
    `about(key)` says which function that is: a row of the profile without
    its times.
    """
    seen = _run(measure, frozenset())
    small = {k for k, f in seen["functions"].items() if f["calls"] >= OFTEN and f["total"] < SMALL * f["calls"]}
    if seen["timer_s"] * sum(seen["functions"][k]["calls"] for k in small) > seen["wall_s"] / 10:
        try:
            second = _run(measure, frozenset(small))
        except Exception:       # a program that runs only once: the first run has to do
            second = None
        if second:
            seen = {**second, "functions": together(seen["functions"], second["functions"], small)}
    whole = max(seen["profiled_s"], 1e-9)
    rows = [{**about(k), "calls": f["calls"], "self": f["self"], "total": f["total"], "self_frac": min(1.0, f["self"] / whole),
             "cum_frac": min(1.0, f["total"] / whole),
             "callers": sorted({about(c)["function"] for c in f["callers"] if c is not None and c != k})[:8]}
            for k, f in seen["functions"].items()]
    return {"wall_s": seen["wall_s"], "profiled_s": seen["profiled_s"], "functions": sorted(rows, key=lambda f: -f["self"])}


def _run(measure, without):
    seen = measure(without)
    for f in seen["functions"].values():
        least = f["calls"] * seen["call_s"]         # no call takes less than one that does nothing
        f["total"] = max(f["total"], least)
        f["self"] = min(max(f["self"], least), f["total"])
    return seen


def together(first, second, small):
    """The functions of two runs, the second one without timers in those that are `small`."""
    called = {}         # {caller: [(a small function, the part of its calls that are from there)]}
    parts = {}
    for k in small:
        callers = first[k]["callers"] or {None: 1}
        every = sum(callers.values())
        parts[k] = {c: n / every for c, n in callers.items()}
        for c, part in parts[k].items():
            called.setdefault(c, []).append((k, part))
    whole = {k: first[k]["self"] for k in small}        # with the small functions that it calls

    def below(k):
        return sum(whole[s] * part for s, part in called.get(k, ()))
    _settle(whole, lambda k: first[k]["self"] + below(k))

    scale = {}
    found = {}
    for k, f in second.items():
        found[k] = f
        if k in first:
            was = first[k]["self"]
            scale[k] = f["self"] / max(was + below(k), 1e-12)
            found[k] = {**f, "self": was * scale[k], "callers": first[k]["callers"]}
    ratio = dict.fromkeys(small, 1.0)
    _settle(ratio, lambda k: sum(part * (ratio[c] if c in ratio else scale.get(c, 1.0)) for c, part in parts[k].items()))
    for k in small:
        found[k] = {**first[k], "self": first[k]["self"] * ratio[k], "total": first[k]["total"] * ratio[k]}
    return found


def _settle(values, value):
    for _ in range(ROUNDS):
        moved = 0.0
        for k, was in list(values.items()):
            values[k] = value(k)
            moved = max(moved, abs(values[k] - was) / max(abs(was), 1e-12))
        if moved < 1e-4:
            return
