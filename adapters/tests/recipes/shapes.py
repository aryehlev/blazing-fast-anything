"""Functions the recipe must edit (ok...) and must leave alone (no...), and what they return for awkward values."""

NAN = float("nan")


class Loose:
    """Equal to what has its number, but without a hash."""

    def __init__(self, n):
        self.n = n

    def __eq__(self, other):
        return isinstance(other, Loose) and self.n == other.n or other == self.n

    def __repr__(self):
        return f"Loose({self.n})"


class Row:
    def __init__(self, key, tags=()):
        self.key, self.tags = key, tags

    def __repr__(self):
        return f"Row({self.key!r})"


calls = []


def norm(x):
    calls.append(x)
    return x.lower() if isinstance(x, str) else x


def ok_plain(xs):
    out = []
    for x in xs:
        if x not in out:
            out.append(x)
    return out


def ok_continue(xs):
    """With comments, which stay."""
    seen: list = []  # in the order they came
    # one by one
    for x in xs:
        if x in seen:  # an old one
            continue
        seen.append(x)  # a new one
    else:
        return seen, len(seen)


def ok_typed(xs: list[int]) -> list[int]:
    out: list[int] = list()
    for x in xs:
        if not (x in out): out.append(x); last = x
    return out and out + [last]


def ok_one_line(xs):
    out = []; n = 0
    for x in xs:
        if x not in out: out.append(x)
        else: n += 1; continue
        n += 10
    return out, n


def ok_key(rows):
    keys, out = [], []
    for row in rows:
        if row.key not in keys and row.tags is not None:
            keys.append(row.key)
            out.append(row)
    return out, keys


def ok_call_once(xs):
    out = []
    for x in xs:
        if norm(x) not in out:
            out.append(norm(x))
    n = len(calls)
    calls.clear()
    return out, n


def ok_second_place(xs, skip=None):
    out = []
    for i, x in enumerate(xs):
        if x is not skip and x not in out or i == 3:
            out.append(x)
    return out


def ok_two_lists(pairs):
    lefts, rights = [], []
    for a, b in pairs:
        if a in lefts and b in rights:
            continue
        lefts.append(a)
        rights.insert(0, b)
    return lefts, rights


def ok_one_list_twice(pairs):
    seen = []
    for a, b in pairs:
        if a in seen or b in seen:
            continue
        seen.append(a)
        seen.append(b)
    return seen


def ok_flag(xs):
    out, news = [], 0
    for x in xs:
        new = x not in out
        news += x not in out
        if new:
            out.append(x)
    out.sort(key=repr)
    return out, news


def ok_new_list_every_time(groups):
    result = []
    for group in groups:
        out = []
        for x in group:
            if x not in out:
                out.append(x)
        result.append(out)
    return result


def ok_generator(xs, limit=10):
    seen = []
    for x in xs:
        if len(seen) >= limit:
            return
        if x not in seen:
            seen.append(x)
            yield x


def ok_while(xs):
    out, i = [], 0
    while i < len(xs):
        x = xs[i]
        i += 1
        if x in out:
            pass
        else:
            out.append(x)
    return tuple(out)


def ok_names_taken(xs):
    out, out_set, known = [], "out_set", 0
    for x in xs:
        if x not in out:
            out.append(x)
            known += 1
    return out, out_set, known


def ok_keyword(xs):
    items = []
    for x in xs:
        if x not in items:
            items.append(x)
    return dict(items=items)


def outer(xs):
    def ok_inside(ys):
        out = []
        for y in ys:
            if y not in out:
                out.append(y)
        return out
    return ok_inside(xs)


class Registry:
    names = ["set"]

    def set(self, xs):
        out = []
        for x in xs:
            if x not in out:
                out.append(x)
        text = """
    a string with its own margin
"""
        return out, text

    @staticmethod
    def ok_static(xs):
        out = []
        for x in xs:
            if x not in out:
                out.append(x)
        return out


def no_removed(xs):
    out = []
    for x in xs:
        if x not in out:
            out.append(x)
        if len(out) > 3:
            out.pop(0)
    return out


def no_alias(xs):
    out = []
    mine = out
    for x in xs:
        if x not in out:
            mine.append(x)
    return out


def no_handed_on(xs):
    out = []
    for x in xs:
        if x not in out:
            out.append(x)
        trim(out)
    return out


def trim(xs):
    del xs[3:]


def no_method_taken(xs):
    out = []
    add = out.append
    for x in xs:
        if x not in out:
            add(x)
    return out


def no_closure(xs):
    out = []

    def add(x):
        out.append(x)
    for x in xs:
        if x not in out:
            add(x)
    return out


def no_given(xs, out=[]):
    for x in xs:
        if x not in out:
            out.append(x)
    return out


def no_yielded(xs):
    out = []
    for x in xs:
        if x not in out:
            out.append(x)
        yield out


def no_guarded(rows):
    out = []
    for row in rows:
        if row is not None and row.key not in out:
            out.append(row.key)
    return out


def no_maybe_unset(xs):
    out = []
    for i in range(len(xs)):
        if i > 0 and x not in out:
            out.append(x)
        x = xs[i]
    return out


def no_elif(xs):
    out = []
    for x in xs:
        if x is None:
            continue
        elif x not in out:
            out.append(x)
    return out


def no_locals(xs):
    out = []
    for x in xs:
        if x not in out:
            out.append(x)
    return sorted(locals())


def no_loop(x, y):
    out = []
    out.append(x)
    if y not in out:
        out.append(y)
    return out


def no_finally(xs):
    out = []
    try:
        for x in xs:
            if x not in out:
                out.append(x)
            if x is None:
                return trim(out)
    finally:
        if None in out:
            out.append("end")
        print(out)


def no_nan(xs):
    """Asks with ==, which knows nothing of the same object."""
    out = []
    for x in xs:
        if not any(x == y for y in out):
            out.append(x)
    return out


def main():
    lists = [
        [], [3, 5, 3, 2], [1, 1.0, True, "1", 0, False, -0.0, 0.0], [NAN, NAN, float("nan"), 1], [None, "", None, 0],
        [[1], [2], [1]], [(1, [2]), (1, [2]), (1, 2), (1, 2)], [{1}, frozenset({1}), frozenset({1}), {1}],
        [frozenset({1}), {1}, frozenset({2}), {2}], [Loose(1), 1, Loose(1), 1.0, 2, Loose(2)], [1, Loose(1), 1], ["a", "A", "🎶", "a", b"a"],
    ]
    for xs in lists:
        for f in (ok_plain, ok_continue, ok_typed, ok_one_line, ok_call_once, ok_second_place, ok_flag, ok_while, ok_names_taken, ok_keyword,
                  outer, Registry().set, Registry().ok_static, Registry.ok_static, no_removed, no_alias, no_handed_on, no_method_taken,
                  no_closure, no_given, no_maybe_unset, no_elif, no_locals, no_finally, no_nan):
            try:
                print(f.__name__, f(xs))
            except UnboundLocalError as e:
                print(f.__name__, type(e).__name__)
        print("generator", list(ok_generator(xs)), list(ok_generator(xs, 2)), [len(x) for x in no_yielded(xs)])
        rows = [Row(x) for x in xs]
        print("rows", ok_key(rows), no_guarded(rows + [None]), ok_two_lists(zip(xs, xs[::-1])), ok_one_list_twice(zip(xs, xs[1:])))
        print("groups", ok_new_list_every_time([xs, xs[1:], xs]), [no_loop(x, x) for x in xs])


main()
