//go:build linux || darwin

#include "textflag.h"
#include "funcdata.h"

// func callNative(fn uintptr, arg unsafe.Pointer) int32
//
// Calls fn(arg) with the AAPCS64 calling convention. The kernel runs on
// this function's own 16 KiB frame: the stack pointer moves to the top of
// the frame, 16-byte aligned, and is restored from R19, which AAPCS64 code
// preserves, as it preserves R20-R28 (R28 is g) and the low halves of
// F8-F15. The kernel never touches R18 (the platform register).
TEXT ·callNative(SB), 0, $16384-20
	NO_LOCAL_POINTERS
	MOVD	fn+0(FP), R9
	MOVD	arg+8(FP), R0
	MOVD	RSP, R19
	ADD	$16368, R19, R10
	AND	$~15, R10
	MOVD	R10, RSP
	CALL	(R9)
	MOVD	R19, RSP
	MOVW	R0, ret+16(FP)
	RET

// func flushCode(start, end uintptr)
//
// Cleans the data cache and invalidates the instruction cache over
// [start, end), 16 bytes at a time (no cache line is shorter), then
// synchronizes: dc cvau / dsb ish / ic ivau / dsb ish / isb.
TEXT ·flushCode(SB), NOSPLIT, $0-16
	MOVD	start+0(FP), R1
	MOVD	end+8(FP), R2
	MOVD	R1, R0
dloop:
	CMP	R2, R0
	BHS	ddone
	WORD	$0xd50b7b20	// dc cvau, x0
	ADD	$16, R0
	B	dloop
ddone:
	WORD	$0xd5033b9f	// dsb ish
	MOVD	R1, R0
iloop:
	CMP	R2, R0
	BHS	idone
	WORD	$0xd50b7520	// ic ivau, x0
	ADD	$16, R0
	B	iloop
idone:
	WORD	$0xd5033b9f	// dsb ish
	WORD	$0xd5033fdf	// isb
	RET
