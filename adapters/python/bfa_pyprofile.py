"""The times of a cProfile run, by the functions written in Python and without what the profiler itself took.

cProfile stops the program at the start and at the end of every call, of built-in functions too. Its work there counts
partly for the function that is called and partly for the caller. That is a tenth of a microsecond and more, so a small
function that is called very often seems to take a multiple of its time, and everything else a smaller share than it has.

What it takes is measured on empty calls, before the program and after it, and taken off for every call that the profile
counted. A machine's speed can change in between. The smaller of the two results counts, so that a function that is called
very often may seem slower than it is, but does not vanish from the profile.

The time of a built-in function (`sorted`, `list.count`) is part of the function that called it, like that of `x in y`.

Python 3.11 runs its instructions one by one, without its usual shortcuts, while a profiler is on. There a whole program
takes up to three times as long, but for the time that it spends in built-in functions. Later versions do not do that.
"""

import cProfile
import statistics
import time

CALLS, ROUNDS = 1000, 9


def _nothing():
    pass


def _bare(n):
    for _ in range(n):
        pass


def _python(n):
    for _ in range(n):
        _nothing()


def _builtin(n):
    f, x = len, ()
    for _ in range(n):
        f(x)


def _method(n):
    x = ""
    for _ in range(n):
        x.isdigit()


def kind(function):
    """How the profiler is called for a function, by its key in the statistics: (file, line, name)."""
    if function[0] != "~" or function[1]:
        return "python"
    return "method" if function[2].startswith("<method ") else "builtin"


def costs():
    """{kind: (what the profiler takes within a call of the function, and in the caller around it)}, in seconds: the middle
    of some rounds."""
    def plain(loop):
        t0 = time.perf_counter()
        loop(CALLS)
        return (time.perf_counter() - t0) / CALLS

    def profiled(loop):
        """The self time of what the loop calls, and of the loop itself, for each call."""
        p = cProfile.Profile()
        p.enable()
        loop(CALLS)
        p.disable()
        p.create_stats()
        times = {f[2] == loop.__name__: x[2] / CALLS for f, x in p.stats.items() if f[2] == loop.__name__ or x[1] == CALLS}
        return times.get(False, 0.0), times.get(True, 0.0)

    out = {}
    for name, loop in (("python", _python), ("builtin", _builtin), ("method", _method)):
        rounds = []
        for _ in range(ROUNDS):
            bare = plain(_bare)
            call = max(0.0, plain(loop) - bare)     # the call itself: half of it on each side
            inside, around = profiled(loop)
            rounds.append((inside - call / 2, around - bare - call / 2))
        out[name] = tuple(max(0.0, statistics.median(x)) for x in zip(*rounds))
    return out


def least(a, b):
    """The smaller figures of two results of `costs`."""
    return {name: tuple(map(min, a[name], b[name])) for name in a}


def settled(stats, cost):
    """The statistics of cProfile ({function: (primitive calls, calls, self, total, callers)}) without its own time, and
    with that of built-in functions in those that called them."""
    calls = {f: [] for f in stats}      # what a function calls: [(function, how often, for how long)]
    for g, (_cc, _nc, _tt, _ct, callers) in stats.items():
        for f, (n, _primitive, _tt, ct) in callers.items():
            if f in calls:
                calls[f].append((g, n, ct))
    own = {}        # what the profiler took of a function's own time
    for f, (_cc, nc, tt, _ct, _callers) in stats.items():
        own[f] = min(tt, nc * cost[kind(f)][0] + sum(n * cost[kind(g)][1] for g, n, _ in calls[f]))
    # ... and of its whole time: the same share of a call as of all calls of that function. Callees mostly come first when
    # they are in the order of their times, so a few rounds are enough.
    whole = dict(own)
    order = sorted(stats, key=lambda f: stats[f][3])
    for _ in range(50):
        moved = 0.0
        for f in order:
            now = own[f] + sum(whole[g] * min(1.0, ct / stats[g][3]) for g, _, ct in calls[f] if g != f and stats[g][3] > 0)
            now = min(now, stats[f][3])
            moved = max(moved, abs(now - whole[f]))
            whole[f] = now
        if moved < 1e-6:
            break
    left = {f: tt - own[f] for f, (_cc, _nc, tt, _ct, _callers) in stats.items()}
    for g, (_cc, _nc, _tt, _ct, callers) in stats.items():
        if kind(g) != "python":
            for f, (n, _primitive, tt, _ct) in callers.items():
                part = min(left[g], max(0.0, tt - n * cost[kind(g)][0]))
                if f in left and f != g:
                    left[g] -= part
                    left[f] += part
    return {f: (cc, nc, left[f], max(left[f], ct - whole[f]), callers) for f, (cc, nc, _tt, ct, callers) in stats.items()}
