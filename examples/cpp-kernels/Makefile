# The project's own build: bfa reads CXX and CXXFLAGS from here (or from
# compile_commands.json), and verifies kernels against code compiled with them.
# CXX is make's own (g++) unless the environment sets it.
CXXFLAGS ?= -O2 -std=c++20
OUT = _build
NATIVE = $(wildcard bfa_native/_build/*.h)

all: $(OUT)/workload $(OUT)/test_kernels

$(OUT)/workload: workload.cpp kernels.cpp kernels.hpp $(NATIVE)
	@mkdir -p $(OUT)
	$(CXX) $(CXXFLAGS) -o $@ workload.cpp kernels.cpp

$(OUT)/test_kernels: tests/test_kernels.cpp kernels.cpp kernels.hpp $(NATIVE)
	@mkdir -p $(OUT)
	$(CXX) $(CXXFLAGS) -I. -o $@ tests/test_kernels.cpp kernels.cpp

run: $(OUT)/workload
	@./$(OUT)/workload

test: $(OUT)/test_kernels
	@./$(OUT)/test_kernels

clean:
	rm -rf $(OUT)

.PHONY: all run test clean
