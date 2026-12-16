"""Example hot paths from an (illustrative) real-time bidding service.

Plain, annotated Python. BlazinglyFastAnything treats this file as the
reference implementation: native kernels must reproduce its observable
behaviour exactly, including arbitrary-precision ints and exceptions.
"""

import math

FNV_OFFSET = 0x811C9DC5
FNV_PRIME = 0x01000193
MASK32 = 0xFFFFFFFF


def sum_squares(xs: list[int]) -> int:
    """Sum of squares. Python ints never overflow; the native kernel must
    detect int64 overflow and fall back."""
    acc = 0
    for x in xs:
        acc += x * x
    return acc


def count_eligible_bids(prices: list[float], floor: float) -> int:
    """Bid filtering: how many bids clear the floor price."""
    n = 0
    for p in prices:
        if p >= floor and p == p:
            n += 1
    return n


def dot(a: list[float], b: list[float]) -> float:
    """Feature dot product. Raises IndexError when b is shorter than a."""
    s = 0.0
    for i in range(len(a)):
        s += a[i] * b[i]
    return s


def collatz_steps(n: int) -> int:
    """Steps for n to reach 1 (ValueError-free; n <= 0 loops forever in
    theory, so the contract restricts the domain in bfa.toml)."""
    steps = 0
    while n != 1:
        if n % 2 == 0:
            n = n // 2
        else:
            n = 3 * n + 1
        steps += 1
    return steps


def fnv1a32(data: bytes) -> int:
    """32-bit FNV-1a hash of a request key."""
    h = FNV_OFFSET
    for b in data:
        h = ((h ^ b) * FNV_PRIME) & MASK32
    return h


def scale_in_place(xs: list[float], k: float) -> None:
    """Apply a bid multiplier in place."""
    for i in range(len(xs)):
        xs[i] = xs[i] * k


def close_pairs(xs: list[float], eps: float) -> int:
    """O(n^2) duplicate-bid detection: pairs closer than eps."""
    n = 0
    for i in range(len(xs)):
        for j in range(i + 1, len(xs)):
            if abs(xs[i] - xs[j]) < eps:
                n += 1
    return n


def rms(xs: list[float]) -> float:
    """Root mean square. Raises ZeroDivisionError on empty input."""
    s = 0.0
    for x in xs:
        s += x * x
    return math.sqrt(s / len(xs))


def mean(xs: list[float]) -> float:
    """Uses sum() over floats, which CPython computes with compensated
    summation, so the deterministic lowering declines it (an AI or
    hand-written candidate may still implement it exactly)."""
    return sum(xs) / len(xs)


def bid_histogram(prices: list[float]) -> dict:
    """Returns a dict: no native ABI for this signature (reported, skipped)."""
    out = {}
    for p in prices:
        out[int(p)] = out.get(int(p), 0) + 1
    return out
