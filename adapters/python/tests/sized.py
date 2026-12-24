"""Small functions that make something as long as their arguments say, for test_shapes.py.

Tests make up arguments, and a made-up size can take all the memory there is. SIZES has for each function what may be made
up for the parameters of its kernel: {parameter: (the largest number, whether ones too large for any memory do as well)},
and {parameter: what of it stays as it was in real calls}, where the size grows with it in a loop. CASES is as in kinds.py;
the numbers in the other calls are small, or so large that Python fails at once."""

HUGE = 1 << 62


class S:
    def __init__(self, n=3, k=2, x=4.5):
        self.n, self.k, self.x = n, k, x


def direct(s, n):
    t = [0.0] * n
    return len(t) + s.x


def constant(s, n):
    t = [0.0] * 800
    t[7] = s.x
    return len(t) + n + t[7]


def product(s, n):
    t = bytearray(s.n * n + 5)
    return len(t) + s.k


def power(s, n):
    t = [0] * (1 << s.k)
    return len(t) + n


def of_float(s, n):
    t = [n] * int(s.x)
    return len(t) + s.k


def bins(s, low, high):
    counts = [0] * ((high - low) // s.k + 1)
    counts[0] = 3
    return len(counts) + counts[0]


def tenth(s, n):
    t = [0] * (n // 10 + 1)
    return len(t) + s.k


def high_bits(s, n):
    t = [0] * (n >> 40)
    return len(t) + s.k


def first(xs, s):
    t = [0] * xs[0]
    return len(t) + s.k


def changed(xs, s, n):
    xs[1] = n
    t = [0] * xs[1]
    return len(t) + s.k


def of_rows(rows, k):
    c = 0
    for a, b in rows:
        t = [1.5] * b
        c += len(t) * a
    return c + k


def total(sizes, s):
    size = 0
    for d in sizes:
        size += d
    t = [0.0] * size
    return len(t) + s.k


def by_way(s, n):
    """The size goes through a list of its own."""
    small = [0, 0, 0]
    small[1] = s.n
    t = [0] * small[1]
    return len(t) + n


def many(a, b, c, d, e, s):
    t = [0] * (c + s.n)
    return len(t) + a + b + d + e + s.k


def triangle(s, n):
    """Python takes time for all the shorter ones first."""
    c = 0
    for i in range(n):
        t = [i] * i
        c += len(t)
    return c + s.k


def other_loop(s, n, m):
    p = 1
    for _ in range(m):
        p = p * 3 % 1000003
    t = [0] * n
    return len(t) + p + s.k


def all_dims(dims, s):
    size = 1
    for d in dims:
        size *= d
    t = [0.0] * size
    return len(t) + s.k


def tree(xs, s):
    size = 1
    while size < len(xs):
        size *= 2
    t = [0] * (2 * size)
    return len(t) + s.k


def doubled(s, n):
    size = 1
    for _ in range(n):
        size += size
    t = [0] * size
    return len(t) + s.k


def fibonacci(s, n):
    a, b = 0, 1
    for _ in range(n):
        a, b = b, a + b
    t = [0] * a
    return len(t) + s.k


NUMBERS = [(S(), 0), (S(), -3), (S(), 64), (S(), HUGE), (S(), -HUGE), (S(), 2 * HUGE - 1), (S(), 2 * HUGE)]
CASES = {
    "direct": ([(S(), 5)], NUMBERS, True),
    "constant": ([(S(), 5)], NUMBERS, True),
    "product": ([(S(), 5)], NUMBERS + [(S(HUGE), 0), (S(HUGE), 2), (S(HUGE), HUGE), (S(-HUGE), -4)], True),
    "power": ([(S(), 5)], [(S(k=0), 5), (S(k=-1), 5), (S(k=12), 5), (S(k=HUGE), 5)], True),
    "of_float": ([(S(), 5)], [(S(x=-1.5), 5), (S(x=1e300), 5), (S(x=float("inf")), 5), (S(x=float("nan")), 5)], True),
    "bins": ([(S(), 1, 7)], [(S(), 7, 1), (S(k=0), 1, 7), (S(k=-2), 1, 7), (S(), -HUGE, HUGE), (S(), 0, HUGE)], True),
    "tenth": ([(S(), 5)], NUMBERS, True),
    "high_bits": ([(S(), 5)], [(S(), 1 << 45), (S(), -1)], True),
    "first": ([([3, 4], S())], [([0, 4], S()), ([-1], S()), ([HUGE, 4], S()), ([], S())], True),
    "changed": ([([3, 4], S(), 5)], [([3, 4], S(), 0), ([3, 4], S(), HUGE), ([3], S(), 5)], True),
    "of_rows": ([([(1, 2), (3, 4)], 7)], [([(1, 0), (3, -4)], 7), ([(1, 2), (3, HUGE)], 7), ([], 7)], True),
    "total": ([([3, 4], S())], [([], S()), ([HUGE, 1], S()), ([HUGE, HUGE, HUGE], S()), ([5, -9], S())], True),
    "by_way": ([(S(), 5)], [(S(0), 5), (S(HUGE), 5)], True),
    "many": ([(1, 2, 3, 4, 5, S())], [(1, 2, -3, 4, 5, S()), (1, 2, HUGE, 4, 5, S())], True),
    "triangle": ([(S(), 5)], [(S(), 0), (S(), 30)], True),
    "other_loop": ([(S(), 5, 6)], [(S(), HUGE, 6), (S(), 0, 0)], True),
    "all_dims": ([([3, 4], S())], [([], S()), ([5, 0, 7], S()), ([HUGE, 3, 5], S()), ([-2, 3], S())], True),
    "tree": ([([3, 4], S())], [([], S()), ([1] * 9, S())], True),
    "doubled": ([(S(), 5)], [(S(), 0), (S(), 62), (S(), 70)], True),
    "fibonacci": ([(S(), 5)], [(S(), 0), (S(), 20), (S(), 95)], True),
}
SIZES = {
    "direct": ({"n": (64, True)}, {}),
    "constant": ({}, {}),
    "product": ({"s_n": (64, True), "n": (64, True)}, {}),
    "power": ({"s_k": (12, True)}, {}),
    "of_float": ({"s_x": (64, True)}, {}),
    "bins": ({"s_k": (64, False), "low": (64, False), "high": (64, False)}, {}),
    "tenth": ({"n": (64, True)}, {}),
    "high_bits": ({"n": (64, False)}, {}),
    "first": ({"xs": (64, True)}, {}),
    "changed": ({"xs": (64, True), "n": (64, True)}, {}),
    "of_rows": ({"rows_i": (64, True)}, {"rows_n": "all", "rows_i": "length"}),
    "total": ({"sizes": (64, True)}, {}),
    "by_way": ({"s_n": (64, True)}, {}),
    "many": ({"c": (64, True), "s_n": (64, True)}, {}),
    "triangle": ({}, {}),
    "other_loop": ({"n": (64, True)}, {}),
    "all_dims": ({}, {"dims": "all"}),
    "tree": ({}, {"xs": "length"}),
    "doubled": ({}, {"n": "all"}),
    "fibonacci": ({}, {"n": "all"}),
}
