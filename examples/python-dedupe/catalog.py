"""Tag handling for an (illustrative) product catalog.

`unique_tags` is the hot path: it keeps tags in first-seen order and drops
duplicates by scanning the output list, which is quadratic. BlazinglyFastAnything's
same-language recipe turns the membership test into a set lookup while keeping
the exact behaviour, including lists of unhashable items.
"""


def normalize(tag):
    return tag.strip().lower()


def unique_tags(tags):
    """Tags in first-seen order, without duplicates."""
    out = []
    for t in tags:
        if t not in out:
            out.append(t)
    return out


def tag_report(products):
    seen = unique_tags([normalize(t) for p in products for t in p["tags"]])
    return {"count": len(seen), "first": seen[:3], "last": seen[-3:]}
