"""Representative workload: its stdout must stay identical."""

import random

import catalog


def main():
    rng = random.Random(7)
    vocab = [f"Tag-{i:04d} " for i in range(450)]
    count = 0
    checksum = 0
    for _ in range(160):
        products = [{"tags": [rng.choice(vocab) for _ in range(6)]} for _ in range(110)]
        r = catalog.tag_report(products)
        count += r["count"]
        checksum = (checksum * 131 + sum(map(ord, "".join(r["first"] + r["last"])))) % 1_000_000_007
    print("unique", count, "checksum", checksum)


if __name__ == "__main__":
    main()
