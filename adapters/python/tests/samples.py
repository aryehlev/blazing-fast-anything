"""Functions the assembly lowering is tested on (see test_lowering.py)."""

import math

K = 3
SCALE = 0.5
FLAG = True


def sum_squares(xs: list[int]) -> int:
    total = 0
    for x in xs:
        total += x * x
    return total


def dot(xs: list[float], ys: list[float]) -> float:
    acc = 0.0
    for i in range(len(xs)):
        acc += xs[i] * ys[i]
    return acc


def int_ops(a: int, b: int) -> int:
    return (a // b) + (a % b) * K - (a << 3) + (b >> 2) - (a & b) + (a | 7) ^ ~b


def shifts(a: int, k: int) -> int:
    k = k % 70 - 3
    return (a << k) + (a >> k)


def float_ops(x: float, y: float) -> float:
    return x // y + x % y - x / y + abs(x) * SCALE - (-y)


def int_true_div(a: int, b: int) -> float:
    return a / b


def powers(x: float, n: int) -> float:
    return x ** 3 + float(n ** 5) - x ** 0 + n ** 2


def compares(a: int, x: float, flag: bool) -> bool:
    return (a < x) or (x <= a < 10 and flag) or (a == x) or not (x != x)


def chained(a: int, b: int, c: int) -> int:
    if a < b < c:
        return 1
    if a >= b >= c:
        return 2
    if a == b != c:
        return 3
    return 4


def ifexp(a: int, b: float) -> float:
    return b if a > 0 else b * 2.0


def while_loop(n: int) -> int:
    i = 0
    s = 0
    while i < n:
        i += 1
        if i % 3 == 0:
            continue
        if s > 1000:
            break
        s += i
    return s


def stepped(lo: int, hi: int, step: int) -> int:
    s = 0
    for i in range(lo % 200 - 100, hi % 200 - 100, step % 9 - 4):
        s = s * 3 + i
    return s


def reductions(xs: list[int], ys: list[float]) -> float:
    return float(min(xs) + max(xs) + sum(xs)) + min(ys) - max(ys)


def minmax_args(a: int, b: int, c: int, x: float, y: float) -> float:
    return float(min(a, b, c) - max(a, b)) + min(x, y) * max(y, x)


def scale_inplace(xs: list[float], k: float) -> None:
    for i in range(len(xs)):
        xs[i] = xs[i] * k
    xs[0] += 1.0


def negidx(xs: list[int], i: int) -> int:
    return xs[i] + xs[-1] - xs[i - 1]


def bytes_sum(data: bytes) -> int:
    s = 0
    for b in data:
        s = (s * 31 + b) % 1000003
    return s


def bytes_xor(buf: bytearray, key: int) -> None:
    for i in range(len(buf)):
        buf[i] = buf[i] ^ key


def math_funcs(x: float, n: int) -> float:
    return math.sqrt(x) + math.fabs(x - 3.0) + float(math.floor(x)) + float(math.ceil(x / 3.0)) \
        + float(math.floor(n)) + (1.0 if math.isnan(x) else 0.0) + (2.0 if math.isinf(x) else 0.0) \
        + (4.0 if math.isfinite(x) else 0.0)


def conversions(x: float, n: int, b: bool) -> int:
    return int(x) + int(b) + n + int(float(n)) + (1 if bool(n) else 0)


def maybe_unbound(n: int) -> int:
    if n > 0:
        y = n * 2
    return y


def tuples(a: int, b: int) -> int:
    for _ in range(3):
        a, b = b, a + b
    return a - b


def neg_and_abs(a: int, x: float) -> float:
    return float(-a + abs(a)) - x + abs(-x)


def returns_bool(xs: list[int], t: int) -> bool:
    for x in xs:
        if x == t:
            return True
    return False


def asserts(a: int) -> int:
    assert a != 0
    assert a < 100, "big"
    return 100 // a


def falls_off(a: int) -> int:
    if a > 0:
        return a


def many_live(a: int, b: int, c: int, d: int) -> int:
    e = a + b
    f = b + c
    g = c + d
    h = d + a
    i = a * 2
    j = b * 3
    k = c * 5
    m = d * 7
    n = e + f
    o = g + h
    s = 0
    for t in range(4):
        s += e + f + g + h + i + j + k + m + n + o + t
        e, f, g, h = f, g, h, e
    return s + a + b + c + d


def float_live(a: float, b: float, c: float) -> float:
    x = a + b
    y = b * c
    z = c - a
    w = x * y
    s = 0.0
    for i in range(3):
        s += math.sqrt(abs(x * w)) + y - z + float(i) + x // (y + 1.5) + z % 2.5
    return s


def param_assign(n: int, x: float) -> float:
    n = n % 40
    while n > 0:
        x = x * 1.5
        n -= 1
    return x


def counts(xs: list[float], lo: float) -> int:
    c = 0
    for x in xs:
        if x >= lo and not x > 100.0:
            c += 1
    return c


def histogram(xs: list[int], out: list[int]) -> None:
    for x in xs:
        out[x % len(out)] += 1


def flags_mix(a: bool, b: bool) -> bool:
    return (a & b) | (a ^ FLAG)


# Loop-invariant code motion: what may and may not leave a loop.

def invariant_loads(xs: list[float], ys: list[float], eps: float) -> int:
    """xs[i] and the abs() mask are computed once per inner loop."""
    n = 0
    for i in range(len(xs)):
        for j in range(i + 1, len(ys)):
            if abs(xs[i] - ys[j]) < eps:
                n += 1
    return n


def guarded_load(xs: list[int], i: int, n: int) -> int:
    """An invariant load behind a bounds test must stay behind it (xs may be
    empty, its pointer NULL)."""
    t = 0
    k = i % 9 - 2
    for _ in range(n % 50):
        if 0 <= k < len(xs):
            t += xs[k]
    return t


def store_then_load(xs: list[int]) -> int:
    """A loop that stores must reread: xs[i] changes when j == i."""
    t = 0
    for i in range(len(xs)):
        for j in range(len(xs)):
            t += xs[i]
            xs[j] = t % 1000
    return t


def loop_counter_after(n: int, m: int) -> int:
    """The loop variable keeps its last value after the loop, or its old one
    when the loop does not run; break leaves it where it was."""
    i = -7
    for i in range(n % 20):
        pass
    j = 100
    for j in range(3, m % 20):
        if j * j > m % 50:
            break
    return i * 1000 + j


def variant_math(a: int, b: float, n: int) -> float:
    """abs(b) is not invariant once the loop assigns b."""
    s = 0.0
    m = n % 30
    while m > 0:
        s += abs(b) * 2.0 + float(a % 7)
        m -= 1
        b = -b - 1.0 if m % 3 == 0 else b
    return s


# Vector loops (two f64 lanes per instruction) and branchless increments.

def vcount_nan(xs: list[float], lo: float, hi: float) -> int:
    """NaN-sensitive predicates: !=, not, chained, or, truthiness."""
    n = 0
    for x in xs:
        if (lo < x <= hi or x != x) and not x == 0.5:
            n += 1
    for x in xs:
        if x:
            n += 1
    return n


def vcount_two(xs: list[float], ys: list[float], k: int) -> int:
    """Two lists at the counter (ys may be shorter: IndexError), an int
    compared exactly, and a start other than 0."""
    n = 0
    for i in range(2, len(xs)):
        if xs[i] * 2 - ys[i] > k:
            n += 1
    return n


def vcount_from(xs: list[float], start: int, t: float) -> int:
    """The count is added to a value that may overflow int64."""
    n = start
    for x in xs:
        if -x >= t:
            n += 1
    return n


def vmap(xs: list[float], ys: list[float], k: float, d: float) -> None:
    """Element-wise rewrites; d may be 0.0 (ZeroDivisionError)."""
    for i in range(len(xs)):
        xs[i] = abs(xs[i]) * k - 1.5
    for i in range(len(xs)):
        xs[i] /= d
    for i in range(len(xs)):
        xs[i] = -xs[i] + ys[i]


def vmap_stop(xs: list[float], n: int) -> None:
    """A stop that is not len(xs): negative, or past the end."""
    for i in range(n % 100 - 10):
        xs[i] = xs[i] * 3.0


def vnot_used_after(xs: list[float], t: float) -> float:
    """The loop variable is read after the loop: stays scalar."""
    n = 0
    x = 0.0
    for x in xs:
        if x > t:
            n += 1
    return x + n


def branchless_mix(xs: list[int], t: int, flag: bool) -> int:
    """`if test: n += c` without a branch, for int tests and bool names."""
    n = 0
    for x in xs:
        if x > t and not flag:
            n += 3
        if x % 3 == 0 or x == t:
            n += 1
        if flag:
            n = n + -2
    return n


# Masked arithmetic: only the low bits are needed, so it wraps exactly.

def masked_mix(h: int, a: int, b: int) -> int:
    """Products and sums that overflow int64 but are masked: Python's exact
    result, without a fallback."""
    x = ((h ^ a) * 16777619) & 0xFFFFFFFF
    y = (a * b + (h << 40) - ~b) & 0x7FFFFFFFFFFFFFFF
    z = (-(a * a * a) + b) % 4096
    w = (a * b) & 0xFF00
    return x ^ y ^ z ^ w


def masked_hash(data: bytes, seed: int) -> int:
    h = seed & 0xFFFFFFFF
    for b in data:
        h = ((h ^ b) * 0x01000193) % 2**32
    return h
