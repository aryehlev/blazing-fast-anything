#!/usr/bin/env python3
"""BlazinglyFastAnything language adapter for C (protocol v1).

The adapter, front-end (clang's JSON AST), glue generator, runner and port
build are shared with the C++ pack and live in adapters/common/cfamily; this
file only says which language it is.
"""

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "common", "cfamily"))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "common"))

import bfa_host  # noqa: E402
import bfa_cfamily  # noqa: E402


class CAdapter(bfa_cfamily.CFamilyAdapter):
    NAME = "c"
    DISPLAY = "C"
    CXX = False
    EXTS = (".c",)


if __name__ == "__main__":
    bfa_host.serve(CAdapter())
