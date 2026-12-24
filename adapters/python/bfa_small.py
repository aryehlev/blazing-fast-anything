"""Small calls made of recorded ones, for generated test cases to start from.

The arguments of a real call go together: a matrix is a list of `width * height` numbers, a list of positions holds numbers
below the length of another. Values made up from nothing would only show that the function raises. So a recorded call is
shrunk as a whole: every size in it (whole numbers, and the lengths of lists) gets a smaller one, the same for the same, and
one that others explain (`a * b`, `2 * a`, `a + 1`) follows from theirs. Whole numbers in lists that look like positions
stay below the new size. That is a guess; what the function makes of the result tells whether it was a good one.
"""

import array

import bfa_shapes as shapes

SMALL = 4                       # sizes up to this one usually stay
LARGE = 1 << 24                 # no size of anything
ITEMS = 200                     # a recorded call with at most so many numbers is small
QUICK = 0.003                   # seconds: thousands of cases are made of each
FLAT = (bytes, bytearray, array.array)


def explained(s, known):
    """[f]: ways in which the size `s` follows from smaller ones; f takes {size: new size}."""
    out = []
    have = sorted(k for k in known if 1 < k < s)
    there = set(have)
    for a in have:
        if s % a == 0:
            b = s // a
            if b in there and a <= b:
                out.append(lambda m, a=a, b=b: m[a] * m[b])
            elif b <= SMALL:
                out.append(lambda m, a=a, b=b: m[a] * b)
        for d in (1, 2):
            if a > SMALL and s - d == a:
                out.append(lambda m, a=a, d=d: m[a] + d)
        if s == a * (a - 1) // 2:
            out.append(lambda m, a=a: m[a] * (m[a] - 1) // 2)
        if s == a * (a + 1) // 2:
            out.append(lambda m, a=a: m[a] * (m[a] + 1) // 2)
        if s - a in there and a <= s - a and a > SMALL:
            out.append(lambda m, a=a, b=s - a: m[a] + m[b])
        for b in have:
            if a <= b and s == (a + 1) * (b + 1):
                out.append(lambda m, a=a, b=b: (m[a] + 1) * (m[b] + 1))
    return out


class Call:
    """A recorded call: {place: value}, and what sizes and columns of whole numbers it has."""

    def __init__(self, env):
        self.env = env
        self.sizes = set()
        self.columns = {}               # path, with "*" for any item -> [least, greatest, whether they never fall, last]
        self.met = set()
        for place, v in env.items():
            self.walk(v, (place,), False)
        self.ways = {}
        for s in sorted(self.sizes):
            self.ways[s] = explained(s, self.ways)

    def number(self, v, path):
        c = self.columns.get(path)
        if c is None:
            self.columns[path] = [v, v, True, v]
        else:
            c[:] = min(c[0], v), max(c[1], v), c[2] and v >= c[3], v

    def walk(self, v, path, inside):
        t = type(v)
        if t is int:
            if inside:
                self.number(v, path)
            elif v >= 0:
                self.sizes.add(v)
            return
        if t in (bool, float, str) or v is None or id(v) in self.met:
            return
        if t in FLAT or t is list or t is tuple and len(v) > shapes.TUPLE_ITEMS:
            self.met.add(id(v))
            self.sizes.add(len(v))
            path += ("*",)
            if t not in (bytes, bytearray):
                for x in v:
                    self.walk(x, path, True)
        elif t is tuple:
            for k, x in enumerate(v):
                self.walk(x, path + (k,), inside)
        else:
            self.met.add(id(v))
            for a, x in (shapes.attributes(v) or {}).items():
                self.walk(x, path + ("." + a,), inside)


class Smaller:
    """One smaller version of a call."""

    def __init__(self, call, rng):
        self.call, self.rng, self.made = call, rng, {}
        self.to = {}
        for s, ways in call.ways.items():
            self.to[s] = self.size(s, ways)
        self.how = {}
        for path, (low, high, rising, _) in call.columns.items():
            self.how[path] = self.column(low, high, rising)

    def size(self, s, ways=()):
        rng = self.rng
        if ways and rng.random() < 0.9:
            return min(rng.choice(ways)(self.to), LARGE)
        if s <= SMALL and rng.random() < 0.85 or s >= LARGE and rng.random() < 0.5:
            return s
        if s > SMALL and s & (s - 1) == 0:
            return rng.choice([1, 2, 4, 8, 8, 16])
        return rng.randint(0 if rng.random() < 0.1 else 1, min(max(s, SMALL), rng.choice([4, 8, 12])))

    def scalar(self, v):
        if type(v) is int and v >= 0:
            return self.to[v] if self.rng.random() < 0.95 else self.size(v)
        if type(v) is float and abs(v) > 16 and self.rng.random() < 0.15:
            return v / 10 ** self.rng.randrange(1, 4)
        return v

    def column(self, low, high, rising):
        """What becomes of the whole numbers in one place of a list's items: a function, or None if they stay."""
        rng = self.rng
        above = [s for s in self.call.sizes if s >= high and s > 1]
        if low < -1 or not above or rng.random() < 0.1:
            return None
        s = min(above) if rng.random() < 0.7 or min(above) > high else min([x for x in above if x > high], default=high)
        if s > 8 * high + 8:
            return None
        new = self.to[s]
        if rising and rng.random() < 0.8:
            return lambda v: v if v < 0 else v * new // s
        return lambda v: v if v < 0 or not new else v % new

    def picked(self, v, rising):
        """As many items of a sequence as its new length says."""
        rng, n, m = self.rng, len(v), self.to[len(v)]
        if m == n:
            return list(v)
        if not n or m > n:
            return [v[k % n] for k in range(m)] if n else []
        if rising and m > 1:
            return [v[k * (n - 1) // (m - 1)] for k in range(m)]
        if rng.random() < 0.7:
            return list(v[:m])
        return [v[k] for k in sorted(rng.sample(range(n), m))]

    def value(self, v, path, inside=False):
        t = type(v)
        if t is int and inside:
            how = self.how.get(path)
            return how(v) if how else v
        if t is int or t is float and not inside:
            return self.scalar(v)
        if t in (bool, float, str) or v is None:
            return v
        if id(v) in self.made:
            return self.made[id(v)]
        if t in FLAT or t is list or t is tuple and len(v) > shapes.TUPLE_ITEMS:
            path += ("*",)
            how, column = self.how.get(path), self.call.columns.get(path)
            items = self.picked(v, bool(column and column[2]))
            if how and column and not column[2] and self.rng.random() < 0.5:
                below = [x for x in v if how(x) == x]       # a list of every position once stays one
                items = below if len(below) == self.to[len(v)] else items
            if t is list:
                out = self.made[id(v)] = []
                out.extend(self.value(x, path, True) for x in items)
                return out
            try:
                items = [self.value(x, path, True) for x in items]
                out = t(items) if t is not array.array else array.array(v.typecode, items)
            except (ValueError, OverflowError):
                out = v
            self.made[id(v)] = out
            return out
        if t is tuple:
            return tuple(self.value(x, path + (k,), inside) for k, x in enumerate(v))
        attrs = shapes.attributes(v)
        if attrs is None:
            return v
        try:
            out = self.made[id(v)] = object.__new__(t)
        except TypeError:
            return v
        for a, x in attrs.items():
            object.__setattr__(out, a, self.value(x, path + ("." + a,), inside))
        return out

    def env(self):
        """The arguments. What a global name stands for is no part of a call: it mostly stays."""
        return {p: v if p.startswith("@") and self.rng.random() < 0.8 else self.value(v, (p,)) for p, v in self.call.env.items()}


def elements(values):
    return sum(len(v) if hasattr(v, "__len__") else 1 for v in values)


def calls(layout, envs, count, rng, run, more):
    """Up to `count` lists of flat values. `run(values)`: ("ok", "raises" or None if it is too slow or these are no arguments
    at all; seconds); `more()`: whether there is time to try another."""
    out, slow, met, raised = [], [], set(), 0

    def keep(values):
        nonlocal raised
        key = repr(values)
        if key in met:
            return
        met.add(key)
        what, seconds = run(values)
        if what == "raises":
            raised += 1
        if what == "ok" or what == "raises" and raised <= max(1, count // 8):
            if seconds <= QUICK:
                out.append(values)
            else:
                slow.append((seconds, values))
    sources = []
    for env in envs:
        values = layout.case(env)
        if elements(values) <= ITEMS and len(out) < count // 3:
            keep(values)
        if len(sources) < 12:
            sources.append(Call(env))
    for _ in range(25 * count if sources else 0):
        if len(out) >= count or not more():
            break
        try:
            values = layout.case(Smaller(rng.choice(sources), rng).env())
        except shapes.NoFit:
            continue
        if elements(values) <= 20 * ITEMS:
            keep(values)
    enough = max(4, count // 6)
    if len(out) < enough:
        out += [v for _, v in sorted(slow, key=lambda x: x[0])[:enough - len(out)]]
    return out
