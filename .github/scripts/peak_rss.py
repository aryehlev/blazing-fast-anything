"""Peak RSS (KiB) of short Python runs, each the minimum of 5, as `wait4` reports it.

    python3 peak_rss.py LABEL=CODE ...      (CODE runs with `python3 -c`; ENV=1 prefixes set env)
"""
import os
import subprocess
import sys

KIB = 1024 if sys.platform == "darwin" else 1  # macOS reports bytes, Linux KiB


def peak(argv, env):
    best = None
    for _ in range(5):
        p = subprocess.Popen(argv, env=env, stdout=subprocess.DEVNULL)
        _, status, ru = os.wait4(p.pid, 0)
        assert status == 0, (argv, status)
        k = ru.ru_maxrss // KIB
        best = k if best is None else min(best, k)
    return best


base = None
for arg in sys.argv[1:]:
    label, _, code = arg.partition("=")
    env = dict(os.environ)
    if code.startswith("DISABLE "):
        env["BFA_DISABLE"] = "1"
        code = code[len("DISABLE "):]
    argv = [sys.executable, code] if code.endswith(".py") else [sys.executable, "-c", code]
    k = peak(argv, env)
    base = base or k
    print(f"{k:8d} KiB  {100 * (k - base) / base:+6.1f}%  {label}")
