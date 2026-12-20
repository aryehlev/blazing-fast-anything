#!/bin/sh
# Compile the project into target/classes when a source is newer than the
# last build, then run a main class:
#   sh run.sh                  # build only ([checks] build)
#   sh run.sh demo.Workload    # build if needed, then run
set -e
out=target/classes
if [ ! -f "$out/.stamp" ] || [ -n "$(find src bfa_native -name '*.java' -newer "$out/.stamp" 2>/dev/null)" ]; then
  mkdir -p "$out"
  javac -nowarn -encoding UTF-8 -d "$out" $(find src bfa_native -name '*.java' 2>/dev/null)
  touch "$out/.stamp"
fi
if [ $# -gt 0 ]; then
  exec java -cp "$out" "$@"
fi
