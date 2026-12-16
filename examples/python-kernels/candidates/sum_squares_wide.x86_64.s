# Hand-written kernel for kernels.sum_squares: x86-64, System V ABI, AT&T syntax.
#   int32_t bfa_kernels_sum_squares(const int64_t* xs, size_t xs_len, int64_t* out)
#   rdi = xs, rsi = xs_len, rdx = out; returns 0 (BFA_OK) or 1 (BFA_FALLBACK).
#
# The lowering checks for int64 overflow after every multiply and add, which
# keeps its loop scalar. This kernel is exact without per-element branches:
#  - |x| >= 2^32 makes x*x >= 2^64, which cannot fit in int64: the high halves
#    of |x| are ORed together and the kernel falls back once, at the end;
#  - otherwise x*x fits in 64 unsigned bits (pmuludq: 32x32->64). The low and
#    high 32-bit halves of the squares are summed separately: with fewer than
#    2^32 elements neither sum can wrap. The total is recombined in 128 bits,
#    and the kernel falls back if it exceeds INT64_MAX.
# Two elements per iteration with SSE2 (baseline x86-64), then the odd one.
# No assumptions beyond language semantics, so nothing is declared.
	.text
	.globl	bfa_kernels_sum_squares
	.type	bfa_kernels_sum_squares,@function
	.p2align	4
bfa_kernels_sum_squares:
	movq	%rsi, %rax
	shrq	$32, %rax
	jnz	.Lfallback                  # 2^32 elements or more
	pxor	%xmm4, %xmm4                # OR of the high halves of |x|
	pxor	%xmm5, %xmm5                # sum of the low halves of the squares
	pxor	%xmm6, %xmm6                # sum of the high halves of the squares
	pcmpeqd	%xmm7, %xmm7
	psrlq	$32, %xmm7                  # 0x00000000ffffffff in each lane
	xorl	%ecx, %ecx
	movq	%rsi, %r8
	andq	$-2, %r8                    # elements handled in pairs
	jmp	.Lpair_test
	.p2align	4
.Lpair:
	movdqu	(%rdi,%rcx,8), %xmm0        # x
	pshufd	$0xf5, %xmm0, %xmm1         # high dword of each lane, twice
	psrad	$31, %xmm1                  # sign mask per lane
	pxor	%xmm1, %xmm0
	psubq	%xmm1, %xmm0                # a = |x| (INT64_MIN stays 2^63: caught below)
	movdqa	%xmm0, %xmm2
	psrlq	$32, %xmm2
	por	%xmm2, %xmm4                # big |= a >> 32
	pmuludq	%xmm0, %xmm0                # sq = lo32(a) * lo32(a)
	movdqa	%xmm0, %xmm3
	pand	%xmm7, %xmm3
	paddq	%xmm3, %xmm5                # lo += sq & 0xffffffff
	psrlq	$32, %xmm0
	paddq	%xmm0, %xmm6                # hi += sq >> 32
	addq	$2, %rcx
.Lpair_test:
	cmpq	%r8, %rcx
	jb	.Lpair
	pshufd	$0x4e, %xmm4, %xmm0         # fold the two lanes
	por	%xmm0, %xmm4
	movq	%xmm4, %r9                  # big
	pshufd	$0x4e, %xmm5, %xmm0
	paddq	%xmm0, %xmm5
	movq	%xmm5, %r10                 # lo
	pshufd	$0x4e, %xmm6, %xmm0
	paddq	%xmm0, %xmm6
	movq	%xmm6, %r11                 # hi
	cmpq	%rsi, %rcx
	jae	.Lcombine
	movq	(%rdi,%rcx,8), %rax         # the last element when xs_len is odd
	movq	%rax, %r8
	sarq	$63, %r8
	xorq	%r8, %rax
	subq	%r8, %rax                   # a = |x|
	movq	%rax, %r8
	shrq	$32, %r8
	orq	%r8, %r9
	movl	%eax, %eax                  # lo32(a)
	imulq	%rax, %rax                  # < 2^64: exact
	movl	%eax, %r8d
	addq	%r8, %r10
	shrq	$32, %rax
	addq	%rax, %r11
.Lcombine:
	testq	%r9, %r9
	jnz	.Lfallback
	movq	%r11, %r8                   # total = (hi << 32) + lo in r8:rax
	shrq	$32, %r8
	movq	%r11, %rax
	shlq	$32, %rax
	addq	%r10, %rax
	adcq	$0, %r8
	jnz	.Lfallback                  # 2^64 or more
	testq	%rax, %rax
	js	.Lfallback                  # more than INT64_MAX
	movq	%rax, (%rdx)
	xorl	%eax, %eax
	ret
.Lfallback:
	movl	$1, %eax
	ret
	.size	bfa_kernels_sum_squares, .-bfa_kernels_sum_squares
	.section	.note.GNU-stack,"",@progbits
