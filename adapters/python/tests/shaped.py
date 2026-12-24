"""Functions over objects, tuples, nested lists and arrays, for test_shapes.py. `calls(rng)` below gives each some calls: what
those pass is all that is known of the arguments."""

import array
import math
from math import floor as down

STEP = 0.25
SCALE = 3
WEIGHTS = [0.5, 1.5, -2.0, 4.0]
CORNERS = ((0.0, 0.0), (1.0, 0.0), (0.0, 1.0))


# --------------------------------------------------------------- objects
class Grid:
    """A matrix in one array."""

    def __init__(self, width, height, cells=None):
        self.width, self.height = width, height
        self.cells = array.array("d", cells if cells is not None else [0.0] * (width * height))

    def at(self, x, y):
        if 0 <= x < self.width and 0 <= y < self.height:
            return y * self.width + x
        raise IndexError("outside of the grid")

    def __getitem__(self, xy):
        x, y = xy
        return self.cells[self.at(x, y)]

    def __setitem__(self, xy, v):
        x, y = xy
        self.cells[self.at(x, y)] = v

    @property
    def size(self):
        return self.width * self.height

    @staticmethod
    def mix(a, b):
        return a * 0.75 + b * STEP


def smooth(grid, rounds=2):
    for _ in range(rounds):
        for y in range(1, grid.height - 1):
            for x in range(1, grid.width - 1):
                around = grid[x - 1, y] + grid[x + 1, y] + grid[x, y - 1] + grid[x, y + 1]
                grid[x, y] = grid.mix(grid[x, y], around * STEP)
    return grid.size


def ramp(grid, first, n):
    """Writes n cells of the first row; outside of the grid it raises with some of them written."""
    for x in range(n):
        grid[x, 0] = first + x
    return grid[0, 0]


class Lcg:
    """Pseudo-random numbers: whole-number state that changes, and a flag."""
    FACTOR, MODULUS = 16807, 2147483647

    def __init__(self, seed):
        self.state = seed
        self.count = 0
        self.scaled = False

    def next(self):
        self.state = self.state * self.FACTOR % self.MODULUS
        self.count += 1
        if self.scaled:
            return self.state / self.MODULUS * SCALE
        return self.state / self.MODULUS


def draw(rng, n):
    total = 0.0
    for _ in range(n):
        total += rng.next()
    return total


def inside_circle(n):
    """Makes the object itself."""
    rng = Lcg(113)
    hits = 0
    for _ in range(n):
        x, y = rng.next(), rng.next()
        if x * x + y * y <= 1.0:
            hits += 1
    return 4.0 * hits / n


class Particle:
    __slots__ = ("x", "v", "mass", "hits")

    def __init__(self, x, v, mass):
        self.x, self.v, self.mass, self.hits = x, v, mass, 0


def move(particles, dt, wall):
    """Objects in a list, which change."""
    energy = 0.0
    for p in particles:
        p.x += p.v * dt
        if p.x > wall:
            p.x = 2 * wall - p.x
            p.v = -p.v
            p.hits += 1
        energy += 0.5 * p.mass * p.v * p.v
    return energy


class Node:
    def __init__(self, value, below=None):
        self.value = value
        self.below = below


def nested(node, x):
    """An object in an object."""
    if node.below is None:
        return x
    node.value += node.below.value * x
    return node.value


# --------------------------------------------------------------- what things are
class Shape:
    """Some of what its objects have comes from the class."""
    sides = 0

    def __init__(self, width, label=None, inner=None):
        self.width, self.label, self.inner = width, label, inner

    @property
    def doubled(self):
        return 2

    def __bool__(self):
        return self.width > 0.0


class Square(Shape):
    sides = 4


class Tag:
    __slots__ = ("value", "after")
    WORTH = 5

    def __init__(self, value, after=None):
        self.value, self.after = value, after

    @property
    def cost(self):
        return 7

    def twice(self):
        return 2


def present(shapes, pairs, one):
    """None or something else: objects in a list, parts of tuples, attributes, an argument."""
    n = 0
    for s in shapes:
        if s is not None:
            n += 1
        if s.label is None:
            n += 10
        if s.inner is not None:
            n += 100
    for a, b in pairs:
        if a is None:
            n += 1000
        if b is not None and b.value is not None:
            n += 10000
    return n if one is None else -n


def by_class(shapes, tags):
    """Takes everything from the classes: no look at any of the objects."""
    total = 0
    for s in shapes:
        total += s.sides * s.doubled
    for t in tags:
        total += t.WORTH * t.cost + t.twice()
    return total


def sorts(shapes, pairs, one):
    """Classes, truth and lengths."""
    n = 0
    for s in shapes:
        if isinstance(s, Shape):
            n += 1
        if type(s) is Square:
            n += 10
        if s:
            n += 100
    for p in pairs:
        n += 1000 * len(p)
        if p:
            n += 10000
    return -n if isinstance(one, float) else n


def left_alone(pairs, shapes, one):
    """Gets what it does not use."""
    n = 0
    for a, b in pairs:
        n += 1
    for s in shapes:
        inner = s.inner         # noqa: F841
        n += 1
    spare = one.label           # noqa: F841
    return n


class Length:
    """Operators in a class ..."""

    def __init__(self, m):
        self.m = m

    def __add__(self, other):
        return Length(self.m + other.m)

    def __radd__(self, other):
        return Length(other - self.m)

    def __mul__(self, k):
        return Length(self.m * k)

    __rmul__ = __mul__

    def __eq__(self, other):
        return self.m == other.m

    def __lt__(self, other):
        return self.m < other.m

    def __len__(self):
        return 3


class Exact(Length):
    """... and in one made of it: its own way to be added goes first."""

    def __radd__(self, other):
        return Length(other.m * 100.0 + self.m)


def operators(a, b, k):
    total = 0.0
    for _ in range(k):
        total += (a + b).m + (b + a).m + (2.0 * a).m
        if a != a * 1.0:
            total += 0.5
        if a < a * 2.0:
            total += len(b)
    return total


# --------------------------------------------------------------- lists in lists, tuples
def eliminate(m):
    """Gaussian elimination with row swaps on a list of rows; returns the determinant."""
    n = len(m)
    det = 1.0
    for k in range(n):
        best = k
        for i in range(k + 1, n):
            if abs(m[i][k]) > abs(m[best][k]):
                best = i
        if best != k:
            m[k], m[best] = m[best], m[k]
            det = -det
        pivot = m[k][k]
        det *= pivot
        if pivot == 0.0:
            return 0.0
        top = m[k]
        for i in range(k + 1, n):
            row = m[i]
            f = row[k] / pivot
            for j in range(k, n):
                row[j] -= f * top[j]
    return det


def rows_total(rows):
    """Whole numbers in rows of different lengths, the same row more than once perhaps."""
    total = 0
    for i, row in enumerate(rows):
        for x in row:
            total += x * (i + 1)
    return total


def bump_rows(rows, by):
    """Changes rows through one name and reads them through another."""
    for row in rows:
        for k in range(len(row)):
            row[k] += by
    first = rows[0]
    return sum(first) + len(rows)


def pull(bodies, pairs, dt):
    """Tuples of lists and a number, in two lists that share the lists."""
    for (p1, v1, m1), (p2, v2, m2) in pairs:
        dx = p1[0] - p2[0]
        dy = p1[1] - p2[1]
        mag = dt * (dx * dx + dy * dy + 0.01) ** -1.5
        v1[0] -= dx * m2 * mag
        v1[1] -= dy * m2 * mag
        v2[0] += dx * m1 * mag
        v2[1] += dy * m1 * mag
    for p, v, _ in bodies:
        p[0] += dt * v[0]
        p[1] += dt * v[1]


def weighted(points):
    """A list of tuples of different kinds of numbers."""
    total, most = 0.0, 0
    for index, value, on in points:
        if on:
            total += value * index
        most = max(most, index)
    return total + most


def limits(xs):
    """Returns a tuple."""
    low, high, where = xs[0], xs[0], 0
    for i, x in enumerate(xs):
        if x < low:
            low = x
        if x > high:
            high, where = x, i
    return (low, high), where


def distance(p, q):
    (a, b), (c, d) = p, q
    return math.sqrt((a - c) ** 2 + (b - d) ** 2)


def path_length(points, closed=True):
    """Calls a helper, with a default."""
    total = 0.0
    for i in range(1, len(points)):
        total += distance(points[i - 1], points[i])
    if closed:
        total += distance(points[-1], points[0])
    return total


# --------------------------------------------------------------- arrays, bytes
def histogram(data, table):
    """bytes, and an array of whole numbers that changes."""
    for b in data:
        table[b % len(table)] += 1
    return table[0]


def small_ints(xs, ys):
    """32-bit items: what does not fit raises OverflowError in Python."""
    for i in range(len(xs)):
        xs[i] = xs[i] * 3 + ys[-1 - i]
    return xs[0]


def flip(data, key):
    """A bytearray."""
    n = len(data)
    for i in range(n // 2):
        data[i], data[n - 1 - i] = data[n - 1 - i] ^ key, data[i] ^ key
    return n


# --------------------------------------------------------------- control flow, helpers, globals
def halves(n):
    """How often an even number can be halved."""
    if n <= 0:
        raise ValueError(f"not positive: {n}")
    k = 0
    while n % 2 == 0:
        n //= 2
        k += 1
    return k


def butterflies(n, data, sign):
    """Calls helpers, one of which raises; writes before it does."""
    if n != len(data):
        raise ValueError("the length")
    steps = halves(n)
    span = 1
    for step in range(steps):
        w = math.cos(sign * math.pi / (2 * span)) + math.sin(step)
        for a in range(0, n, 2 * span):
            for b in range(a, a + span):
                t = w * data[b + span]
                data[b + span] = data[b] - t
                data[b] += t
        span *= 2


def globals_used(xs, k):
    """A list, a number and tuples that are globals, and a function of math by another name."""
    total = 0.0
    for i, x in enumerate(xs):
        total += x * WEIGHTS[i % len(WEIGHTS)] * SCALE
    a, b = CORNERS[1]
    return total + a * down(k) + b


def with_default(xs, state=[0, 2]):     # noqa: B006 - on purpose: a default that calls change
    """A default that keeps something between calls."""
    state[0] += len(xs)
    return state[0] * state[1]


def search(rows, x):
    """Two loops, `else`, `break` and `continue`."""
    seen = 0
    for i, row in enumerate(rows):
        for y in row:
            if y < 0:
                continue
            seen += 1
            if y == x:
                break
        else:
            continue
        return i * 1000 + seen
    return -seen


def big_numbers(xs):
    """Leaves the range of 64-bit numbers for some of its calls."""
    p = 1
    for x in xs:
        p = p * x + 1
    return p


def zipped(a, b, c):
    total = 0
    for x, (y, z) in zip(a, b):
        total += x * y - (z if z > 0 else -z)
    return total / (1 + abs(c))


def neighbours(points, xs):
    """Indexes that are negative, go around, or past the end."""
    total = 0.0
    n = len(xs)
    for i in range(n):
        total += xs[i - 1] * xs[(i + 1) % n] - xs[i % -3]
    for i, (a, b) in enumerate(points):
        total += a * xs[i + 1] - b
    return total


def ratios(pairs):
    """Whole numbers divided: the quotient is rounded once, however large they are."""
    total = 0.0
    for a, b in pairs:
        total += a / b
    return total


def after_loops(rows, by):
    """The variables of loops when those are over, one of them as an index."""
    total, i = 0, -1
    for row in rows:
        for i in range(len(row)):
            total += row[i] * i
        total += i
        i += by
        total += row[i]
    j = 5
    for j in range(3, 4 + len(rows), 4):
        total -= j
    return total * j + i


def one_more(xs, more):
    """The counter of a loop is no index of the same list once it has been changed."""
    total, i = 0.0, 0
    for i in range(len(xs)):
        total += xs[i]
    if more:
        i += 1
        total += xs[i]
    return total


def running(xs, rows):
    """A number that is an int until the first float comes; a list that is always empty."""
    total = 0
    for x in xs:
        total += x
    for _ in [0.0] * 0:
        total += 1.0
    rows[0][0] = total
    return len(rows)


def whole_or_not(points):
    """Returns an int or a float."""
    total = 0
    for index, value, on in points:
        if on:
            total += value * index
    return total


def strides(bounds, step):
    """Counters whose next value is no 64-bit number."""
    start, stop = bounds
    n = 0
    for k in range(start, stop, step):
        n += k % 7 + 1
    for k in range(start, stop, 1 << 62):
        n += k % 5 + 1
    return n


def add_to_rows(rows, xs, by):
    """A list, and rows it may be one of."""
    for row in rows:
        for k in range(min(len(row), len(xs))):
            row[k] += xs[k] * by
    return xs[0]


def windows(pairs, width):
    """Memory of its own, of sizes that nothing says before, made again in each round."""
    total = 0.0
    for start, factor in pairs:
        if start + width > 1000:
            break
        window = [0.0] * (width + start)
        for k in range(len(window)):
            window[k] = factor * k
        again = list(window)
        marks = bytearray(start)
        marks[-1] = 7
        again[0] += marks[-1] + len(array.array("q", [1]) * start)
        total += again[0] - window[-1]
    return total


class Switch:
    def __init__(self, level, on):
        self.level, self.on = level, on


def switches(panel, xs, limit):
    """Flags that change: of an object, and of those in a list."""
    n = 0
    for x in xs:
        if x.level > limit and not x.on:
            x.on = True
            n += 1
        elif x.on:
            x.on = x.level == limit
    panel.on = n > 1 and not panel.on
    return panel.on


def area(corner, width=2.0, height=3.0):
    """Two defaults."""
    x, y = corner
    return (width - x) * (height - y)


# --------------------------------------------------------------- names
def clamp(x, *, low=-4.0, high=4.0):
    return low if x < low else high if x > high else x


def one_way(x):
    return x


def other_way(x):
    return -x


def by_name(shapes, x):
    """What is not one of its arguments it finds by a name, which a program can give to something else."""
    t = 0.0
    for s in shapes:
        t += clamp(abs(s.width) * x) + math.sqrt(s.sides)
        if isinstance(s, Shape):
            t += 1.0 if one_way is other_way else 2.0
    return t


# --------------------------------------------------------------- calls
def calls(rng):
    """{function: [its arguments, ...]}."""
    def fs(n, scale=10.0):
        return [rng.uniform(-scale, scale) for _ in range(n)]

    def ints(n, m=50):
        return [rng.randint(-m, m) for _ in range(n)]

    def grid(w, h):
        return Grid(w, h, fs(w * h))

    def bodies(n):
        found = [(fs(2), fs(2, 1.0), rng.uniform(0.1, 5.0)) for _ in range(n)]
        return found, [(found[i], found[j]) for i in range(n) for j in range(i + 1, n)]

    def lcg(scaled=False):
        r = Lcg(rng.randint(1, 1 << 30))
        r.scaled = scaled
        return r

    def shared_rows():
        rows = [ints(n) for n in (3, 0, 5, 2)]
        return [rows[0], rows[1], rows[0], rows[2], rows[3], rows[2]]

    return {
        "smooth": [(grid(5, 6),), (grid(9, 4), 3), (grid(2, 2), 1), (grid(3, 3), 0)],
        "ramp": [(grid(5, 2), 1.5, 5), (grid(4, 4), -1.0, 2), (grid(3, 1), 0.0, 4), (grid(2, 2), 1.0, 0)],
        "draw": [(lcg(), 10), (lcg(True), 5), (lcg(), 0), (lcg(True), 33)],
        "inside_circle": [(20,), (1,), (300,), (0,)],
        "move": [([Particle(x, v, 1.0 + i) for i, (x, v) in enumerate(zip(fs(n), fs(n)))], 0.5, 6.0) for n in (4, 1, 0, 9)],
        "nested": [(Node(1.5, Node(2.5)), 2.0), (Node(-1.0, Node(0.5)), 0.0)],
        "present": [([Shape(x, None, Tag(1)) for x in fs(n)], [(None, Tag(1.5))] * n, None) for n in (3, 1, 0, 4)],
        "by_class": [([Square(x) for x in fs(n)], [Tag(1)] * n) for n in (3, 1, 0, 4)],
        "sorts": [([Square(x) for x in fs(n)], [(Tag(1), None, 2)] * n, 2.5) for n in (3, 1, 0, 4)],
        "left_alone": [([(Tag(1), "a")] * n, [Square(x, inner=Tag(2)) for x in fs(n)], Shape(1.0, "b")) for n in (3, 1, 0, 4)],
        "operators": [(Length(x), Exact(y), n) for x, y, n in zip(fs(4), fs(4), (3, 1, 0, 9))],
        "eliminate": [([fs(n) for _ in range(n)],) for n in (1, 3, 4, 6)] + [([[0.0, 0.0], [0.0, 0.0]],)],
        "rows_total": [([ints(n) for n in (3, 0, 5)],), (shared_rows(),), ([],), ([[]],)],
        "bump_rows": [([ints(n) for n in (3, 1, 5)], 2), (shared_rows(), -7), ([[1]], 5)],
        "pull": [(*bodies(n), 0.01) for n in (2, 3, 5, 1)],
        "weighted": [([(i, x, i % 3 == 0) for i, x in enumerate(fs(n))],) for n in (4, 7, 0, 1)],
        "limits": [(fs(n),) for n in (4, 1, 17)] + [([2.0, 2.0],), ([],)],
        "path_length": [([tuple(fs(2)) for _ in range(n)],) for n in (4, 2, 1)] + [([(0.0, 1.0), (1.0, 1.0)], False)],
        "histogram": [(bytes(rng.randrange(256) for _ in range(n)), array.array("q", [0] * m)) for n, m in ((40, 7), (0, 1), (99, 256))],
        "small_ints": [(array.array("i", ints(n)), array.array("i", ints(n))) for n in (4, 9, 1)],
        "flip": [(bytearray(rng.randrange(256) for _ in range(n)), 90) for n in (5, 0, 16)],
        "butterflies": [(n, array.array("d", fs(n)), s) for n, s in ((8, 1), (16, -1), (1, 1), (6, 1), (4, -1))],
        "globals_used": [(fs(n), 2.75) for n in (5, 1, 0, 8)],
        "with_default": [(fs(3),), (fs(1),), (fs(2), [1, 5]), ([],)],
        "search": [([ints(4), [5, 6], ints(3)], 6), ([[1, 2], [3]], 9), ([], 1), ([[-1, 4]], 4)],
        "big_numbers": [([3, 4, 5],), ([1 << 40, 1 << 30],), ([],), ([-7] * 12,)],
        "neighbours": [([(1.0, 2.0)] * m, fs(n)) for n, m in ((5, 4), (3, 0), (2, 1), (4, 4))],
        "ratios": [([(a, b) for a, b in zip(ints(n), ints(n)) if b],) for n in (9, 3, 0)] + [([((1 << 62) + 12345, 3), (1 << 53, -7)],), ([(1, 0)],)],
        "after_loops": [([ints(n) for n in (3, 5, 2)], 0), ([ints(4), ints(6)], -2), ([ints(3)], 1), ([], 0)],
        "one_more": [(array.array("d", fs(n)), more) for n, more in ((4, False), (3, True), (1, False), (0, False), (0, True))],
        "running": [(fs(n), [fs(2)]) for n in (3, 1, 6, 0)],
        "whole_or_not": [([(i, x, on and i % 2 == 0) for i, x in enumerate(fs(n))],) for n, on in ((5, True), (3, True), (4, False), (0, True), (9, True))],
        "strides": [((0, 10), 3), ((0, (1 << 63) - 1), 1 << 62), ((10, -5), -4), ((-(1 << 63), 5), 1 << 62), ((3, 3), 1), ((0, 5), 0)],
        "add_to_rows": [([ints(n) for n in (3, 1, 5)], ints(4), 2), ([ints(2)], ints(2), -1), ([], [5], 1)],
        "windows": [([(k, x) for k, x in enumerate(fs(n), 1)], w) for n, w in ((3, 2), (1, 40), (0, 1), (5, 0))] + [([(1, 2.0), (0, 1.0)], 3)],
        "switches": [(Switch(0.0, n > 2), [Switch(x, i % 3 == 0) for i, x in enumerate(fs(n))], 0.5) for n in (6, 2, 0, 1, 9)],
        "area": [((0.5, 1.0),), ((0.0, 0.0), 5.0), ((1.0, 2.0), 1.5, 2.5)],
        "zipped": [(ints(4), [(x, -x) for x in ints(5)], 2.5), ([], [], 0.0), (ints(2), [(1, 2), (3, 4)], -1.0)],
        "by_name": [([Square(x) for x in fs(n)], 0.5) for n in (3, 1, 0, 4)],
    }


NAMES = sorted(calls(__import__("random").Random(1)))
