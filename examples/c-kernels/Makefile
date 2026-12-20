# The project's own build: bfa reads CC and CFLAGS from here (or from
# compile_commands.json), and verifies kernels against code compiled with them.
CC ?= cc
CFLAGS ?= -O2
OUT = _build
NATIVE = $(wildcard bfa_native/_build/*.h)

all: $(OUT)/workload $(OUT)/test_kernels

$(OUT)/workload: workload.c kernels.c kernels.h $(NATIVE)
	@mkdir -p $(OUT)
	$(CC) $(CFLAGS) -o $@ workload.c kernels.c -lm

$(OUT)/test_kernels: tests/test_kernels.c kernels.c kernels.h $(NATIVE)
	@mkdir -p $(OUT)
	$(CC) $(CFLAGS) -I. -o $@ tests/test_kernels.c kernels.c -lm

run: $(OUT)/workload
	@./$(OUT)/workload

test: $(OUT)/test_kernels
	@./$(OUT)/test_kernels

clean:
	rm -rf $(OUT)

.PHONY: all run test clean
