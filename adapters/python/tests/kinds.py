"""Small functions that turn on what kind of thing something is, or on what classes make of an operator, for test_shapes.py.

A kernel is made from what the recorded calls passed. In CASES these come first; then come calls with something else, for
which the kernel has to do what Python does, or leave it to Python. A function may also have no kernel, for a reason."""

from abc import ABC
from array import array

nan = float("nan")


class P:
    K = 3

    def __init__(self, x, y=None):
        self.x, self.y = x, y

    @property
    def dims(self):
        return 3

    def two(self):
        return 2


class Sub(P):
    pass


class S:
    __slots__ = ("x",)
    K = 3

    def __init__(self, x):
        self.x = x

    @property
    def dims(self):
        return 3


class V:
    """Changes in place."""

    def __init__(self, x):
        self.x = x

    def __add__(self, other):
        return self

    def __iadd__(self, other):
        self.x += other.x
        return self


class Asked(type):
    """A class of classes that answers for them."""

    @property
    def K(cls):
        return 100

    def two(cls):
        return 200


class Answered(P, metaclass=Asked):
    K = 4
    M = 5


class Own(type):
    def __getattribute__(cls, name):
        return 7 if name == "M" else type.__getattribute__(cls, name)


class Hidden(P, metaclass=Own):
    M = 6


class Base(ABC):
    M = 8

    def __init__(self, x):
        self.x = x

    @classmethod
    def many(cls):
        return cls.M * 2


class Derived(Base):
    M = 9


class A:
    """Operators that tell which side was asked."""

    def __init__(self, x):
        self.x = x

    def __add__(self, other):
        return self.x + 1.0

    def __lt__(self, other):
        return self.x < 5.0

    def __gt__(self, other):
        return self.x > 100.0

    def __eq__(self, other):
        return self.x == 1.0


class B(A):
    def __radd__(self, other):
        return 1000.0


class R:
    """Python does not ask an object of the same class for its `__radd__`."""

    def __init__(self, x):
        self.x = x

    def __radd__(self, other):
        return self.x


class E:
    """Equal to None; `!=` follows from that."""

    def __init__(self, x):
        self.x = x

    def __eq__(self, other):
        return other is None or self.x == other.x


class N:
    def __init__(self, x):
        self.x = x

    def __eq__(self, other):
        return self.x == other.x


class L:
    def __init__(self, n):
        self.n = n

    def __len__(self):
        return self.n


class T:
    def __init__(self, n):
        self.n = n

    def __bool__(self):
        return self.n


class Value:
    """Its `==` gives no truth value."""

    def __init__(self, x):
        self.x = x

    def __eq__(self, other):
        return self.x


class W:
    """Says that it is a P."""

    def __init__(self, x):
        self.x = x

    @property
    def __class__(self):
        return P


class Set:
    """Has a way of its own to be set, but none to be read."""

    def __set__(self, obj, value):
        obj.__dict__["x"] = value + 100.0


class D:
    x = Set()

    def __init__(self, x):
        self.__dict__["x"] = x


class Returns:
    def __init__(self, x, wrong):
        self.x = x
        if wrong:
            return 1        # a TypeError


class Counter:
    def __init__(self, n):
        self.n = n

    def add(self, by):
        self.n += by
        return self.n


def fun(a):
    return a


# --------------------------------------------------------------- None or not
def count_none(xs):
    n = 0
    for x in xs:
        if x is None:
            n += 1
    return n


def count_some(xs):
    n = 0
    for x in xs:
        if None is not x:
            n += 1
    return n


def second_none(ts):
    n = 0
    for t in ts:
        if t[1] is None:
            n += 1
    return n


def second_always_none(ts):
    n = 0
    for t in ts:
        if t[1] is None and not t[1]:
            n += 1
    return n


def second_mixed(ts):
    n = 0
    for t in ts:
        if t[1] is None:
            n += 1
    return n


def attribute_none(ps):
    n = 0
    for p in ps:
        if p.x is None:
            n += 1
    return n


def argument_none(p, k):
    n = 0
    for _ in range(k):
        if p is None:
            n += 1
    return n


def its_none(p, k):
    n = 0
    for _ in range(k):
        if p.x is None:
            n += 1
    return n


def equal_none(xs):
    n = 0
    for x in xs:
        if x == None:       # noqa: E711
            n += 1
    return n


def not_equal_none(a, k):
    n = 0
    for _ in range(k):
        if a != None:       # noqa: E711
            n += 1
    return n


def text_none(mode, k):
    n = 0
    for _ in range(k):
        if mode is None:
            n += 1
    return n


def same_object(p, q, k):
    n = 0
    for _ in range(k):
        if p is q:
            n += 1
    return n


# --------------------------------------------------------------- truth, length, classes
def true_items(xs):
    n = 0
    for x in xs:
        if x:
            n += 1
    return n


def item_lengths(ts):
    n = 0
    for t in ts:
        n += len(t)
    return n


def true_argument(p, k):
    n = 0
    for _ in range(k):
        if p:
            n += 1
    return n


def length(a, k):
    n = 0
    for _ in range(k):
        n += len(a)
    return n


def instances(xs):
    n = 0
    for x in xs:
        if isinstance(x, P):
            n += 1
    return n


def types_of(xs):
    n = 0
    for x in xs:
        if type(x) is P:
            n += 1
    return n


def is_instance(p, k):
    n = 0
    for _ in range(k):
        if isinstance(p, P):
            n += 1
    return n


def is_instance_of_liar(p, k):
    n = 0
    for _ in range(k):
        if isinstance(p, P):
            n += 1
    return n


def is_int(p, k):
    n = 0
    for _ in range(k):
        if isinstance(p, int):
            n += 1
    return n


def is_float(xs):
    n = 0
    for x in xs:
        if isinstance(x, float):
            n += 1
    return n


# --------------------------------------------------------------- what classes have, and what is not used
def properties(ps):
    n = 0
    for p in ps:
        n += p.dims
    return n


def constants(ps):
    n = 0
    for p in ps:
        n += p.K
    return n


def methods(ps):
    n = 0
    for p in ps:
        n += p.two()
    return n


def unused_attribute(ps):
    n = 0
    for p in ps:
        p.y
        n += 1
    return n


def unused_of_argument(p, k):
    n = 0
    for _ in range(k):
        p.y
        n += 1
    return n


def unpacked(ts):
    n = 0
    for a, b in ts:
        n += 1
    return n


def only_counted(xs, k):
    n = 0
    for _ in range(k):
        n += len(xs)
    return n


# --------------------------------------------------------------- operators
def in_place(a, b, k):
    for _ in range(k):
        a += b
    return a.x


def in_place_item(vs, b):
    t = 0.0
    for v in vs:
        v += b
        t += v.x
    return t


def add(a, b, k):
    t = 0.0
    for _ in range(k):
        t += a + b
    return t


def add_same_class(a, b, k):
    t = 0.0
    for _ in range(k):
        t += a + b
    return t


def add_items(ps, b):
    t = 0.0
    for p in ps:
        t += p + b
    return t


def less(a, b, k):
    n = 0
    for _ in range(k):
        if a < b:
            n += 1
    return n


def equal(a, b, k):
    n = 0
    for _ in range(k):
        if a == b:
            n += 1
    return n


def equal_number(a, b, k):
    n = False
    for _ in range(k):
        n = a == b
    return n


def equal_value(a, b, k):
    n = 0
    for _ in range(k):
        n = a == b
    return n


def within(a, b, k):
    n = 0
    for _ in range(k):
        if a in (a, b):
            n += 1
    return n


def pairs_equal(a, b, k):
    n = 0
    for _ in range(k):
        if (a, 1) == (b, 1):
            n += 1
    return n


def set_own_way(d, k):
    for i in range(k):
        d.x = 1.0 * i
    return d.x


def init_returns(k, wrong):
    t = 0.0
    for _ in range(k):
        t += Returns(1.0, wrong).x
    return t


# --------------------------------------------------------------- what is known about values
def held_over_a_call(c, k):
    """The first value is taken before the second call changes the attribute that it came from."""
    t = 0
    for _ in range(k):
        t += c.add(0) - c.add(2)
    return t


def chained(c, k):
    """The second comparison is always true; that says nothing about the first."""
    n = 0
    for _ in range(k):
        if c.n < 1.0 <= 2:
            n += 1
        else:
            n += 10
        if not c.n < 1.0 <= 0:
            n += 100
        else:
            n += 1000
        there = c.n < 1.0 <= 2
        n += 10000 if there else 20000
    return n


def constants_as(c, k):
    """One constant as an int, a float and a bool."""
    a, b, d = int(False), float(True), bool(2)
    for _ in range(k):
        c.add(a)
    return a, b, d, int(True), +True, abs(True)


def inverted(c, k):
    n = 0
    for _ in range(k):
        n += ~(c.n > 0)
    return n


def least_of_copy(k):
    t = 0.0
    for i in range(k):
        v = list(FLOATS)
        v[i % 3] = 0.25 * i
        t += min(v) - max(v)
    return min(v)


def byte_there(p, n):
    return n in p.x


def bytes_of_array(p, n):
    """The bytes of the numbers, not the numbers."""
    return bytearray(p.x)[n]


def array_of_bytes(p, n):
    return array("i", p.x)[n]


def bytes_of_bytes(p, n):
    return bytearray(p.x)[n] + array("B", p.x)[n]


def swapped(p, n):
    p.x, p.y = p.y, p.x
    return p.x[n]


def least_of_mixed(xs, k):
    """A list of floats that gets an int."""
    for i in range(k):
        v = list(xs)
        v[i % len(v)] = i
    return min(v), max(v)


def class_answers(p, k):
    """A property in the class of a class goes before what the class has."""
    t = p.x
    for _ in range(k):
        t += Answered.K
    return t


def class_has_it(p, k):
    """A method there comes after it."""
    t = p.x
    for _ in range(k):
        t += Answered.M + Answered.two(p)
    return t


def class_hides(p, k):
    t = p.x
    for _ in range(k):
        t += Hidden.M
    return t


def abstract(p, k):
    """Abstract classes are like others, but for making objects."""
    t = p.x
    for _ in range(k):
        t += Base.M * 100 + Derived.many() + p.many()
    return t


def makes_abstract(p, k):
    return Derived(p.x).x * k


p, q, twin = P(1.5), P(2.5), N(nan)
FLOATS = [1.0, 2.0, 3.0]
# name: (recorded calls, other calls, whether it has a kernel)
CASES = {
    "count_none": ([([p, q],), ([p] * 5,)], [([p, None, None],), ([None],), ([Sub(1.0), None],), ([1, 2],), ([],)], True),
    "count_some": ([([(1, 2.0), (3, 4.0)],)], [([(1, 2.0), None],), ([None],), ([[1, 2.0]],), ([(1, 2.0, 3)],)], True),
    "second_none": ([([(1, p), (3, p)],)], [([(1, p), (3, None)],), ([(1, None)] * 4,), ([(1, p), (3,)],), ([(1, 2.0)],)], True),
    "second_always_none": ([([(1, None), (3, None)],)], [([(1, 2.0), (3, None)],), ([(1, None)] * 4,), ([(1, p)],)], True),
    "second_mixed": ([([(1, 2.0), (3, None)],)], [([(1, p)],)], False),
    "attribute_none": ([([P(p), P(q)],)], [([P(None), P(p)],), ([P(None)],), ([S(None)],)], True),
    "argument_none": ([(p, 3)], [(None, 3), (Sub(1.0), 3), (1, 3)], True),
    "its_none": ([(P(FLOATS), 3)], [(P(None), 3), (P(FLOATS), 3), (P(1.0), 3)], True),
    "equal_none": ([([p, q],)], [([p, None, None],), ([None],)], True),
    "not_equal_none": ([(E(1.0), 3)], [(E(2.0), 3), (N(2.0), 3)], True),
    "text_none": ([("abc", 3)], [(None, 3), ("", 3)], True),
    "same_object": ([(p, q, 3), (p, p, 3)], [(p, p, 3), (p, q, 3), (None, None, 3)], False),
    "true_items": ([([p, q],)], [([p, None, None],), ([None],), ([0],)], True),
    "item_lengths": ([([(p, p), (p, q)],)], [([(p, p), (p,)],), ([None],), ([(p, p, p)],), ([()],)], True),
    "true_argument": ([(T(True), 3)], [(T(1), 3), (T(False), 3), (None, 3)], True),
    "length": ([(L(1), 3)], [(L(-1), 3), (L(5), 3), (L(True), 3), ([1, 2], 3)], True),
    "instances": ([([p, q],)], [([p, None, None],), ([None],), ([Sub(1.0), 1],)], True),
    "types_of": ([([p, q],)], [([p, None, None],), ([Sub(1.0)],)], True),
    "is_instance": ([(p, 3)], [(None, 3), (Sub(1.0), 3), (1, 3)], True),
    "is_int": ([(fun, 3)], [(fun, 3), (1, 3), (p, 3)], True),
    "is_float": ([([1.0, 2.0],)], [([1.0, 2],), ([None],)], True),
    "properties": ([([S(1.0)] * 3,)], [([S(1.0), None],), ([p],), ([None],)], True),
    "constants": ([([S(1.0)] * 3,)], [([S(1.0), None],), ([p],)], True),
    "methods": ([([p] * 3,)], [([p, None],), ([Sub(1.0)],)], True),
    "unused_attribute": ([([P(1.0, "a"), P(1.0, 2)],)], [([P(1.0, q), None],), ([S(1.0)],), ([P(1.0)],)], True),
    "unused_of_argument": ([(P(1.0, "a"), 3)], [(None, 3), (S(1.0), 3), (P(1.0), 3)], True),
    "unpacked": ([([(p, p), (p, q)],)], [([(p, p), (p,)],), ([None],), ([(p, p, p)],), ([[p, p]],)], True),
    "only_counted": ([([p, q], 3)], [([None, 3, "x"], 3), ((1, 2, 3), 3)], True),
    "in_place": ([(V(1.0), V(2.0), 3)], [(V(5.0), V(2.0), 4)], False),
    "in_place_item": ([([V(1.0), V(2.0)], V(2.0))], [([V(5.0)], V(2.0))], False),
    "add": ([(A(1.0), B(2.0), 3)], [(A(5.0), B(2.0), 4), (A(5.0), A(1.0), 4), (A(5.0), None, 4)], True),
    "add_items": ([([A(1.0), A(3.0)], A(2.0))], [([A(5.0)], B(2.0)), ([A(1.0)], None), ([B(1.0)], A(1.0))], True),
    "less": ([(A(1.0), B(2.0), 3)], [(A(1.0), B(200.0), 3), (A(1.0), A(200.0), 3)], False),
    "equal": ([(A(1.0), B(2.0), 3)], [(A(1.0), B(1.0), 3), (A(1.0), A(200.0), 3)], False),
    "equal_number": ([(Value(1), Value(2), 3)], [], False),
    "equal_value": ([(Value(1.0), Value(2.0), 3)], [(Value(5.0), Value(2.0), 3)], False),
    "within": ([(N(1.0), N(2.0), 3)], [(twin, N(2.0), 3)], False),
    "pairs_equal": ([(N(1.0), N(2.0), 3)], [(twin, twin, 3)], False),
    "set_own_way": ([(D(1.0), 3)], [(D(2.0), 1)], False),
    "init_returns": ([(3, False), (1, False)], [(3, True), (0, True)], False),
    "is_instance_of_liar": ([(W(1.0), 3)], [(W(2.0), 3), (p, 3)], False),
    "add_same_class": ([(P(1.0), R(2.0), 3)], [(R(1.0), R(2.0), 3), (None, R(2.0), 3)], True),
    "held_over_a_call": ([(Counter(5), 3)], [(Counter(0), 0), (Counter(1 << 62), 4), (Counter(1.5), 2)], True),
    "chained": ([(Counter(0), 3), (Counter(2), 3)], [(Counter(1), 1), (Counter(nan), 2), (Counter(True), 2)], True),
    "constants_as": ([(Counter(1), 2)], [(Counter(0), 0)], True),
    "inverted": ([(Counter(1), 2)], [], False),
    "least_of_copy": ([(3,), (8,)], [(1,), (0,)], True),
    "byte_there": ([(P(b"abc"), 97), (P(b"abc"), 5)], [(P(b"abc"), -1), (P(b"abc"), 256), (P(b"abc"), 1 << 70), (P(b""), 97)], True),
    "bytes_of_array": ([(P(array("q", [3, 1, 2])), 1)], [], False),
    "array_of_bytes": ([(P(b"abcdefgh"), 1)], [], False),
    "bytes_of_bytes": ([(P(b"abcd"), 1), (P(b"abc"), 2)], [(P(b"abcd"), 4), (P(b""), 0)], True),
    "swapped": ([(P([1, 2], [3, 4]), 1)], [], False),
    "least_of_mixed": ([([1.5, 2.5, -3.0], 2), ([4.0, 5.5], 5)], [], False),
    "class_answers": ([(P(1.0), 3)], [], False),
    "class_has_it": ([(P(1.0), 3)], [(S(1.0), 3), (P(1), 3)], True),
    "class_hides": ([(P(1.0), 3)], [], False),
    "abstract": ([(Derived(1.0), 3)], [(Derived(nan), 3), (Base(1.0), 3), (P(1.0), 3)], True),
    "makes_abstract": ([(P(1.0), 3)], [], False),
}
