//go:build linux || darwin

#include "textflag.h"
#include "funcdata.h"

// func callNative(fn uintptr, arg unsafe.Pointer) int32
//
// Calls fn(arg) with the System V calling convention. The kernel runs on
// this function's own 16 KiB frame (the goroutine stack has been grown to
// hold it by the prologue): the stack pointer moves to the top of the frame,
// 16-byte aligned, and is restored from R12, which System V code preserves,
// as it preserves R14 (g in Go's internal ABI), RBX, RBP, R13 and R15. X15
// is Go's zero register: cleared again before returning.
TEXT ·callNative(SB), 0, $16384-20
	NO_LOCAL_POINTERS
	MOVQ	fn+0(FP), AX
	MOVQ	arg+8(FP), DI
	MOVQ	SP, R12
	LEAQ	16352(SP), SP
	ANDQ	$~15, SP
	CALL	AX
	MOVQ	R12, SP
	XORPS	X15, X15
	MOVL	AX, ret+16(FP)
	RET

// func flushCode(start, end uintptr): x86-64 keeps instruction fetch coherent.
TEXT ·flushCode(SB), NOSPLIT, $0-16
	RET
