#!/usr/bin/env python3
"""BlazinglyFastAnything language adapter for C++ (protocol v1).

The C pack's adapter with C++ settings: clang parses with `-x c++` at the
project's -std, the reference is built with the project's C++ compiler
(CXX/CXXFLAGS, compile_commands.json or the Makefile), and the front-end
also accepts std::span and std::vector parameters (their size() is the
length), `.size()`, `operator[]`, range-for, namespaces and std:: math. The
shared code lives in adapters/common/cfamily.
"""

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "common", "cfamily"))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "common"))

import bfa_host  # noqa: E402
import bfa_cfamily  # noqa: E402


class CxxAdapter(bfa_cfamily.CFamilyAdapter):
    NAME = "cpp"
    DISPLAY = "C++"
    CXX = True
    EXTS = (".cpp", ".cc", ".cxx", ".hpp")

    def comment(self, s):
        return f"// {s}"


if __name__ == "__main__":
    bfa_host.serve(CxxAdapter())
