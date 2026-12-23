/** 仅开发 mock 使用：取自仓库真实样例的原文，供阅读视图演示。 */

export const dispatch_py = `"""The Rule annotation means a callable from one exact int to an exact int."""


def twice(x: int) -> int:
    return x * 2


def bonus(x: int) -> int:
    return x + 10


def add_self(x: int) -> int:
    return x + x


def apply(rule: "Rule", x: int) -> int:
    return rule(x)


def fixed(x: int) -> int:
    return apply(twice, x)


def choice(flag: bool, x: int) -> int:
    selected = twice if flag else bonus
    return apply(selected, x)


def same_result(flag: bool, x: int) -> int:
    return apply(twice if flag else add_self, x)


def external(rule: "Rule", x: int) -> int:
    return apply(rule, x)


def keep_effect(flag: bool, rule: "Rule", x: int) -> int:
    value = rule(x) if flag else 5
    return value * 0


def called_twice(rule: "Rule", x: int) -> int:
    return rule(x) - rule(x)


def called_once(rule: "Rule", x: int) -> int:
    y = rule(x)
    return y - y


def square(flag: bool, x: int) -> int:
    return (x + 1) * (x + 1) if flag else x * x + 2 * x + 1
`;

export const dispatch_c = `// Compare two ways of writing the same dispatch. Compile to LLVM IR only.
// clang -std=c17 -O2 -S -emit-llvm dispatch.c -o -
// Use unsigned arithmetic so x + x and x * 2u agree even on wraparound.
typedef unsigned (*Rule)(unsigned);

static unsigned twice(unsigned x) { return x * 2u; }
static unsigned bonus(unsigned x) { return x + 10u; }
static unsigned sum(unsigned x)   { return x + x; }

static unsigned apply(Rule rule, unsigned x) {
    return rule(x);
}

unsigned fixed(unsigned x) {
    return apply(twice, x);
}

unsigned choice(_Bool flag, unsigned x) {
    return apply(flag ? twice : bonus, x);
}

unsigned external(Rule rule, unsigned x) {
    return apply(rule, x);
}

unsigned same_result(_Bool flag, unsigned x) {
    return apply(flag ? twice : sum, x);
}

unsigned split_choice(_Bool flag, unsigned x) {
    return flag ? apply(twice, x) : apply(bonus, x);
}

unsigned split_same(_Bool flag, unsigned x) {
    return flag ? apply(twice, x) : apply(sum, x);
}
`;

export const asm_arm64_O0_s = `	.build_version macos, 13, 0	sdk_version 27, 2
	.section	__TEXT,__text,regular,pure_instructions
	.globl	_fixed                          ; -- Begin function fixed
	.p2align	2
_fixed:                                 ; @fixed
	.cfi_startproc
; %bb.0:
	sub	sp, sp, #32
	stp	x29, x30, [sp, #16]             ; 16-byte Folded Spill
	add	x29, sp, #16
	.cfi_def_cfa w29, 16
	.cfi_offset w30, -8
	.cfi_offset w29, -16
	stur	w0, [x29, #-4]
	ldur	w1, [x29, #-4]
	adrp	x0, _twice@PAGE
	add	x0, x0, _twice@PAGEOFF
	bl	_apply
	ldp	x29, x30, [sp, #16]             ; 16-byte Folded Reload
	add	sp, sp, #32
	ret
	.cfi_endproc
                                        ; -- End function
	.p2align	2                               ; -- Begin function apply
_apply:                                 ; @apply
	.cfi_startproc
; %bb.0:
	sub	sp, sp, #32
	stp	x29, x30, [sp, #16]             ; 16-byte Folded Spill
	add	x29, sp, #16
	.cfi_def_cfa w29, 16
	.cfi_offset w30, -8
	.cfi_offset w29, -16
	str	x0, [sp, #8]
	str	w1, [sp, #4]
	ldr	x8, [sp, #8]
	ldr	w0, [sp, #4]
	blr	x8
	ldp	x29, x30, [sp, #16]             ; 16-byte Folded Reload
	add	sp, sp, #32
	ret
	.cfi_endproc
                                        ; -- End function
	.p2align	2                               ; -- Begin function twice
_twice:                                 ; @twice
	.cfi_startproc
; %bb.0:
	sub	sp, sp, #16
	.cfi_def_cfa_offset 16
	str	w0, [sp, #12]
	ldr	w8, [sp, #12]
	lsl	w0, w8, #1
	add	sp, sp, #16
	ret
	.cfi_endproc
                                        ; -- End function
	.globl	_choice                         ; -- Begin function choice
	.p2align	2
_choice:                                ; @choice
	.cfi_startproc
; %bb.0:
	sub	sp, sp, #32
	stp	x29, x30, [sp, #16]             ; 16-byte Folded Spill
	add	x29, sp, #16
	.cfi_def_cfa w29, 16
	.cfi_offset w30, -8
	.cfi_offset w29, -16
	sturb	w0, [x29, #-1]
	str	w1, [sp, #8]
	ldurb	w10, [x29, #-1]
	adrp	x9, _bonus@PAGE
	add	x9, x9, _bonus@PAGEOFF
	adrp	x8, _twice@PAGE
	add	x8, x8, _twice@PAGEOFF
	and	w10, w10, #0x1
	ands	w10, w10, #0x1
	csel	x0, x8, x9, ne
	ldr	w1, [sp, #8]
	bl	_apply
	ldp	x29, x30, [sp, #16]             ; 16-byte Folded Reload
	add	sp, sp, #32
	ret
	.cfi_endproc
                                        ; -- End function
	.p2align	2                               ; -- Begin function bonus
_bonus:                                 ; @bonus
	.cfi_startproc
; %bb.0:
	sub	sp, sp, #16
	.cfi_def_cfa_offset 16
	str	w0, [sp, #12]
	ldr	w8, [sp, #12]
	add	w0, w8, #10
	add	sp, sp, #16
	ret
	.cfi_endproc
                                        ; -- End function
	.globl	_external                       ; -- Begin function external
	.p2align	2
_external:                              ; @external
	.cfi_startproc
; %bb.0:
	sub	sp, sp, #32
	stp	x29, x30, [sp, #16]             ; 16-byte Folded Spill
	add	x29, sp, #16
	.cfi_def_cfa w29, 16
	.cfi_offset w30, -8
	.cfi_offset w29, -16
	str	x0, [sp, #8]
	str	w1, [sp, #4]
	ldr	x0, [sp, #8]
	ldr	w1, [sp, #4]
	bl	_apply
	ldp	x29, x30, [sp, #16]             ; 16-byte Folded Reload
	add	sp, sp, #32
	ret
	.cfi_endproc
                                        ; -- End function
	.globl	_same_result                    ; -- Begin function same_result
	.p2align	2
_same_result:                           ; @same_result
	.cfi_startproc
; %bb.0:
	sub	sp, sp, #32
	stp	x29, x30, [sp, #16]             ; 16-byte Folded Spill
	add	x29, sp, #16
	.cfi_def_cfa w29, 16
	.cfi_offset w30, -8
	.cfi_offset w29, -16
	sturb	w0, [x29, #-1]
	str	w1, [sp, #8]
	ldurb	w10, [x29, #-1]
	adrp	x9, _sum@PAGE
	add	x9, x9, _sum@PAGEOFF
	adrp	x8, _twice@PAGE
	add	x8, x8, _twice@PAGEOFF
	and	w10, w10, #0x1
	ands	w10, w10, #0x1
	csel	x0, x8, x9, ne
	ldr	w1, [sp, #8]
	bl	_apply
	ldp	x29, x30, [sp, #16]             ; 16-byte Folded Reload
	add	sp, sp, #32
	ret
	.cfi_endproc
                                        ; -- End function
	.p2align	2                               ; -- Begin function sum
_sum:                                   ; @sum
	.cfi_startproc
; %bb.0:
	sub	sp, sp, #16
	.cfi_def_cfa_offset 16
	str	w0, [sp, #12]
	ldr	w8, [sp, #12]
	ldr	w9, [sp, #12]
	add	w0, w8, w9
	add	sp, sp, #16
	ret
	.cfi_endproc
                                        ; -- End function
	.globl	_split_choice                   ; -- Begin function split_choice
	.p2align	2
_split_choice:                          ; @split_choice
	.cfi_startproc
; %bb.0:
	sub	sp, sp, #32
	stp	x29, x30, [sp, #16]             ; 16-byte Folded Spill
	add	x29, sp, #16
	.cfi_def_cfa w29, 16
	.cfi_offset w30, -8
	.cfi_offset w29, -16
	sturb	w0, [x29, #-1]
	str	w1, [sp, #8]
	ldurb	w8, [x29, #-1]
	tbz	w8, #0, LBB8_2
	b	LBB8_1
LBB8_1:
	ldr	w1, [sp, #8]
	adrp	x0, _twice@PAGE
	add	x0, x0, _twice@PAGEOFF
	bl	_apply
	str	w0, [sp, #4]                    ; 4-byte Folded Spill
	b	LBB8_3
LBB8_2:
	ldr	w1, [sp, #8]
	adrp	x0, _bonus@PAGE
	add	x0, x0, _bonus@PAGEOFF
	bl	_apply
	str	w0, [sp, #4]                    ; 4-byte Folded Spill
	b	LBB8_3
LBB8_3:
	ldr	w0, [sp, #4]                    ; 4-byte Folded Reload
	ldp	x29, x30, [sp, #16]             ; 16-byte Folded Reload
	add	sp, sp, #32
	ret
	.cfi_endproc
                                        ; -- End function
	.globl	_split_same                     ; -- Begin function split_same
	.p2align	2
_split_same:                            ; @split_same
	.cfi_startproc
; %bb.0:
	sub	sp, sp, #32
	stp	x29, x30, [sp, #16]             ; 16-byte Folded Spill
	add	x29, sp, #16
	.cfi_def_cfa w29, 16
	.cfi_offset w30, -8
	.cfi_offset w29, -16
	sturb	w0, [x29, #-1]
	str	w1, [sp, #8]
	ldurb	w8, [x29, #-1]
	tbz	w8, #0, LBB9_2
	b	LBB9_1
LBB9_1:
	ldr	w1, [sp, #8]
	adrp	x0, _twice@PAGE
	add	x0, x0, _twice@PAGEOFF
	bl	_apply
	str	w0, [sp, #4]                    ; 4-byte Folded Spill
	b	LBB9_3
LBB9_2:
	ldr	w1, [sp, #8]
	adrp	x0, _sum@PAGE
	add	x0, x0, _sum@PAGEOFF
	bl	_apply
	str	w0, [sp, #4]                    ; 4-byte Folded Spill
	b	LBB9_3
LBB9_3:
	ldr	w0, [sp, #4]                    ; 4-byte Folded Reload
	ldp	x29, x30, [sp, #16]             ; 16-byte Folded Reload
	add	sp, sp, #32
	ret
	.cfi_endproc
                                        ; -- End function
.subsections_via_symbols
`;

export const asm_arm64_O2_s = `	.build_version macos, 13, 0	sdk_version 27, 2
	.section	__TEXT,__text,regular,pure_instructions
	.globl	_fixed                          ; -- Begin function fixed
	.p2align	2
_fixed:                                 ; @fixed
	.cfi_startproc
; %bb.0:
	lsl	w0, w0, #1
	ret
	.cfi_endproc
                                        ; -- End function
	.p2align	2                               ; -- Begin function twice
_twice:                                 ; @twice
	.cfi_startproc
; %bb.0:
	lsl	w0, w0, #1
	ret
	.cfi_endproc
                                        ; -- End function
	.globl	_choice                         ; -- Begin function choice
	.p2align	2
_choice:                                ; @choice
	.cfi_startproc
; %bb.0:
Lloh0:
	adrp	x8, _bonus@PAGE
Lloh1:
	add	x8, x8, _bonus@PAGEOFF
Lloh2:
	adrp	x9, _twice@PAGE
Lloh3:
	add	x9, x9, _twice@PAGEOFF
	cmp	w0, #0
	csel	x2, x9, x8, ne
	mov	x0, x1
	br	x2
	.loh AdrpAdd	Lloh2, Lloh3
	.loh AdrpAdd	Lloh0, Lloh1
	.cfi_endproc
                                        ; -- End function
	.p2align	2                               ; -- Begin function bonus
_bonus:                                 ; @bonus
	.cfi_startproc
; %bb.0:
	add	w0, w0, #10
	ret
	.cfi_endproc
                                        ; -- End function
	.globl	_external                       ; -- Begin function external
	.p2align	2
_external:                              ; @external
	.cfi_startproc
; %bb.0:
	mov	x2, x0
	mov	x0, x1
	br	x2
	.cfi_endproc
                                        ; -- End function
	.globl	_same_result                    ; -- Begin function same_result
	.p2align	2
_same_result:                           ; @same_result
	.cfi_startproc
; %bb.0:
Lloh4:
	adrp	x8, _sum@PAGE
Lloh5:
	add	x8, x8, _sum@PAGEOFF
Lloh6:
	adrp	x9, _twice@PAGE
Lloh7:
	add	x9, x9, _twice@PAGEOFF
	cmp	w0, #0
	csel	x2, x9, x8, ne
	mov	x0, x1
	br	x2
	.loh AdrpAdd	Lloh6, Lloh7
	.loh AdrpAdd	Lloh4, Lloh5
	.cfi_endproc
                                        ; -- End function
	.p2align	2                               ; -- Begin function sum
_sum:                                   ; @sum
	.cfi_startproc
; %bb.0:
	lsl	w0, w0, #1
	ret
	.cfi_endproc
                                        ; -- End function
	.globl	_split_choice                   ; -- Begin function split_choice
	.p2align	2
_split_choice:                          ; @split_choice
	.cfi_startproc
; %bb.0:
	lsl	w8, w1, #1
	add	w9, w1, #10
	cmp	w0, #0
	csel	w0, w8, w9, ne
	ret
	.cfi_endproc
                                        ; -- End function
	.globl	_split_same                     ; -- Begin function split_same
	.p2align	2
_split_same:                            ; @split_same
	.cfi_startproc
; %bb.0:
	lsl	w0, w1, #1
	ret
	.cfi_endproc
                                        ; -- End function
.subsections_via_symbols
`;

export const asm_x86_64_O0_s = `	.build_version macos, 13, 0	sdk_version 27, 2
	.section	__TEXT,__text,regular,pure_instructions
	.globl	_fixed                          ## -- Begin function fixed
	.p2align	4
_fixed:                                 ## @fixed
	.cfi_startproc
## %bb.0:
	pushq	%rbp
	.cfi_def_cfa_offset 16
	.cfi_offset %rbp, -16
	movq	%rsp, %rbp
	.cfi_def_cfa_register %rbp
	subq	$16, %rsp
	movl	%edi, -4(%rbp)
	movl	-4(%rbp), %esi
	leaq	_twice(%rip), %rdi
	callq	_apply
	addq	$16, %rsp
	popq	%rbp
	retq
	.cfi_endproc
                                        ## -- End function
	.p2align	4                               ## -- Begin function apply
_apply:                                 ## @apply
	.cfi_startproc
## %bb.0:
	pushq	%rbp
	.cfi_def_cfa_offset 16
	.cfi_offset %rbp, -16
	movq	%rsp, %rbp
	.cfi_def_cfa_register %rbp
	subq	$16, %rsp
	movq	%rdi, -8(%rbp)
	movl	%esi, -12(%rbp)
	movq	-8(%rbp), %rax
	movl	-12(%rbp), %edi
	callq	*%rax
	addq	$16, %rsp
	popq	%rbp
	retq
	.cfi_endproc
                                        ## -- End function
	.p2align	4                               ## -- Begin function twice
_twice:                                 ## @twice
	.cfi_startproc
## %bb.0:
	pushq	%rbp
	.cfi_def_cfa_offset 16
	.cfi_offset %rbp, -16
	movq	%rsp, %rbp
	.cfi_def_cfa_register %rbp
	movl	%edi, -4(%rbp)
	movl	-4(%rbp), %eax
	shll	%eax
	popq	%rbp
	retq
	.cfi_endproc
                                        ## -- End function
	.globl	_choice                         ## -- Begin function choice
	.p2align	4
_choice:                                ## @choice
	.cfi_startproc
## %bb.0:
	pushq	%rbp
	.cfi_def_cfa_offset 16
	.cfi_offset %rbp, -16
	movq	%rsp, %rbp
	.cfi_def_cfa_register %rbp
	subq	$16, %rsp
	movb	%dil, %al
	andb	$1, %al
	movb	%al, -1(%rbp)
	movl	%esi, -8(%rbp)
	movb	-1(%rbp), %cl
	leaq	_bonus(%rip), %rdi
	leaq	_twice(%rip), %rax
	testb	$1, %cl
	cmovneq	%rax, %rdi
	movl	-8(%rbp), %esi
	callq	_apply
	addq	$16, %rsp
	popq	%rbp
	retq
	.cfi_endproc
                                        ## -- End function
	.p2align	4                               ## -- Begin function bonus
_bonus:                                 ## @bonus
	.cfi_startproc
## %bb.0:
	pushq	%rbp
	.cfi_def_cfa_offset 16
	.cfi_offset %rbp, -16
	movq	%rsp, %rbp
	.cfi_def_cfa_register %rbp
	movl	%edi, -4(%rbp)
	movl	-4(%rbp), %eax
	addl	$10, %eax
	popq	%rbp
	retq
	.cfi_endproc
                                        ## -- End function
	.globl	_external                       ## -- Begin function external
	.p2align	4
_external:                              ## @external
	.cfi_startproc
## %bb.0:
	pushq	%rbp
	.cfi_def_cfa_offset 16
	.cfi_offset %rbp, -16
	movq	%rsp, %rbp
	.cfi_def_cfa_register %rbp
	subq	$16, %rsp
	movq	%rdi, -8(%rbp)
	movl	%esi, -12(%rbp)
	movq	-8(%rbp), %rdi
	movl	-12(%rbp), %esi
	callq	_apply
	addq	$16, %rsp
	popq	%rbp
	retq
	.cfi_endproc
                                        ## -- End function
	.globl	_same_result                    ## -- Begin function same_result
	.p2align	4
_same_result:                           ## @same_result
	.cfi_startproc
## %bb.0:
	pushq	%rbp
	.cfi_def_cfa_offset 16
	.cfi_offset %rbp, -16
	movq	%rsp, %rbp
	.cfi_def_cfa_register %rbp
	subq	$16, %rsp
	movb	%dil, %al
	andb	$1, %al
	movb	%al, -1(%rbp)
	movl	%esi, -8(%rbp)
	movb	-1(%rbp), %cl
	leaq	_sum(%rip), %rdi
	leaq	_twice(%rip), %rax
	testb	$1, %cl
	cmovneq	%rax, %rdi
	movl	-8(%rbp), %esi
	callq	_apply
	addq	$16, %rsp
	popq	%rbp
	retq
	.cfi_endproc
                                        ## -- End function
	.p2align	4                               ## -- Begin function sum
_sum:                                   ## @sum
	.cfi_startproc
## %bb.0:
	pushq	%rbp
	.cfi_def_cfa_offset 16
	.cfi_offset %rbp, -16
	movq	%rsp, %rbp
	.cfi_def_cfa_register %rbp
	movl	%edi, -4(%rbp)
	movl	-4(%rbp), %eax
	addl	-4(%rbp), %eax
	popq	%rbp
	retq
	.cfi_endproc
                                        ## -- End function
	.globl	_split_choice                   ## -- Begin function split_choice
	.p2align	4
_split_choice:                          ## @split_choice
	.cfi_startproc
## %bb.0:
	pushq	%rbp
	.cfi_def_cfa_offset 16
	.cfi_offset %rbp, -16
	movq	%rsp, %rbp
	.cfi_def_cfa_register %rbp
	subq	$16, %rsp
	movb	%dil, %al
	andb	$1, %al
	movb	%al, -1(%rbp)
	movl	%esi, -8(%rbp)
	testb	$1, -1(%rbp)
	je	LBB8_2
## %bb.1:
	movl	-8(%rbp), %esi
	leaq	_twice(%rip), %rdi
	callq	_apply
	movl	%eax, -12(%rbp)                 ## 4-byte Spill
	jmp	LBB8_3
LBB8_2:
	movl	-8(%rbp), %esi
	leaq	_bonus(%rip), %rdi
	callq	_apply
	movl	%eax, -12(%rbp)                 ## 4-byte Spill
LBB8_3:
	movl	-12(%rbp), %eax                 ## 4-byte Reload
	addq	$16, %rsp
	popq	%rbp
	retq
	.cfi_endproc
                                        ## -- End function
	.globl	_split_same                     ## -- Begin function split_same
	.p2align	4
_split_same:                            ## @split_same
	.cfi_startproc
## %bb.0:
	pushq	%rbp
	.cfi_def_cfa_offset 16
	.cfi_offset %rbp, -16
	movq	%rsp, %rbp
	.cfi_def_cfa_register %rbp
	subq	$16, %rsp
	movb	%dil, %al
	andb	$1, %al
	movb	%al, -1(%rbp)
	movl	%esi, -8(%rbp)
	testb	$1, -1(%rbp)
	je	LBB9_2
## %bb.1:
	movl	-8(%rbp), %esi
	leaq	_twice(%rip), %rdi
	callq	_apply
	movl	%eax, -12(%rbp)                 ## 4-byte Spill
	jmp	LBB9_3
LBB9_2:
	movl	-8(%rbp), %esi
	leaq	_sum(%rip), %rdi
	callq	_apply
	movl	%eax, -12(%rbp)                 ## 4-byte Spill
LBB9_3:
	movl	-12(%rbp), %eax                 ## 4-byte Reload
	addq	$16, %rsp
	popq	%rbp
	retq
	.cfi_endproc
                                        ## -- End function
.subsections_via_symbols
`;

export const asm_x86_64_O2_s = `	.build_version macos, 13, 0	sdk_version 27, 2
	.section	__TEXT,__text,regular,pure_instructions
	.globl	_fixed                          ## -- Begin function fixed
	.p2align	4
_fixed:                                 ## @fixed
	.cfi_startproc
## %bb.0:
	pushq	%rbp
	.cfi_def_cfa_offset 16
	.cfi_offset %rbp, -16
	movq	%rsp, %rbp
	.cfi_def_cfa_register %rbp
                                        ## kill: def $edi killed $edi def $rdi
	leal	(%rdi,%rdi), %eax
	popq	%rbp
	retq
	.cfi_endproc
                                        ## -- End function
	.p2align	4                               ## -- Begin function twice
_twice:                                 ## @twice
	.cfi_startproc
## %bb.0:
	pushq	%rbp
	.cfi_def_cfa_offset 16
	.cfi_offset %rbp, -16
	movq	%rsp, %rbp
	.cfi_def_cfa_register %rbp
                                        ## kill: def $edi killed $edi def $rdi
	leal	(%rdi,%rdi), %eax
	popq	%rbp
	retq
	.cfi_endproc
                                        ## -- End function
	.globl	_choice                         ## -- Begin function choice
	.p2align	4
_choice:                                ## @choice
	.cfi_startproc
## %bb.0:
	pushq	%rbp
	.cfi_def_cfa_offset 16
	.cfi_offset %rbp, -16
	movq	%rsp, %rbp
	.cfi_def_cfa_register %rbp
	leaq	_twice(%rip), %rax
	leaq	_bonus(%rip), %rcx
	testl	%edi, %edi
	cmovneq	%rax, %rcx
	movl	%esi, %edi
	popq	%rbp
	jmpq	*%rcx                           ## TAILCALL
	.cfi_endproc
                                        ## -- End function
	.p2align	4                               ## -- Begin function bonus
_bonus:                                 ## @bonus
	.cfi_startproc
## %bb.0:
	pushq	%rbp
	.cfi_def_cfa_offset 16
	.cfi_offset %rbp, -16
	movq	%rsp, %rbp
	.cfi_def_cfa_register %rbp
                                        ## kill: def $edi killed $edi def $rdi
	leal	10(%rdi), %eax
	popq	%rbp
	retq
	.cfi_endproc
                                        ## -- End function
	.globl	_external                       ## -- Begin function external
	.p2align	4
_external:                              ## @external
	.cfi_startproc
## %bb.0:
	pushq	%rbp
	.cfi_def_cfa_offset 16
	.cfi_offset %rbp, -16
	movq	%rsp, %rbp
	.cfi_def_cfa_register %rbp
	movq	%rdi, %rax
	movl	%esi, %edi
	popq	%rbp
	jmpq	*%rax                           ## TAILCALL
	.cfi_endproc
                                        ## -- End function
	.globl	_same_result                    ## -- Begin function same_result
	.p2align	4
_same_result:                           ## @same_result
	.cfi_startproc
## %bb.0:
	pushq	%rbp
	.cfi_def_cfa_offset 16
	.cfi_offset %rbp, -16
	movq	%rsp, %rbp
	.cfi_def_cfa_register %rbp
	leaq	_twice(%rip), %rax
	leaq	_sum(%rip), %rcx
	testl	%edi, %edi
	cmovneq	%rax, %rcx
	movl	%esi, %edi
	popq	%rbp
	jmpq	*%rcx                           ## TAILCALL
	.cfi_endproc
                                        ## -- End function
	.p2align	4                               ## -- Begin function sum
_sum:                                   ## @sum
	.cfi_startproc
## %bb.0:
	pushq	%rbp
	.cfi_def_cfa_offset 16
	.cfi_offset %rbp, -16
	movq	%rsp, %rbp
	.cfi_def_cfa_register %rbp
                                        ## kill: def $edi killed $edi def $rdi
	leal	(%rdi,%rdi), %eax
	popq	%rbp
	retq
	.cfi_endproc
                                        ## -- End function
	.globl	_split_choice                   ## -- Begin function split_choice
	.p2align	4
_split_choice:                          ## @split_choice
	.cfi_startproc
## %bb.0:
	pushq	%rbp
	.cfi_def_cfa_offset 16
	.cfi_offset %rbp, -16
	movq	%rsp, %rbp
	.cfi_def_cfa_register %rbp
                                        ## kill: def $esi killed $esi def $rsi
	leal	(%rsi,%rsi), %ecx
	leal	10(%rsi), %eax
	testl	%edi, %edi
	cmovnel	%ecx, %eax
	popq	%rbp
	retq
	.cfi_endproc
                                        ## -- End function
	.globl	_split_same                     ## -- Begin function split_same
	.p2align	4
_split_same:                            ## @split_same
	.cfi_startproc
## %bb.0:
	pushq	%rbp
	.cfi_def_cfa_offset 16
	.cfi_offset %rbp, -16
	movq	%rsp, %rbp
	.cfi_def_cfa_register %rbp
                                        ## kill: def $esi killed $esi def $rsi
	leal	(%rsi,%rsi), %eax
	popq	%rbp
	retq
	.cfi_endproc
                                        ## -- End function
.subsections_via_symbols
`;

export const asm_arm64_O0_lst = `fixtures/asm/arm64_O0.o:
(__TEXT,__text) section
_fixed:
0000000000000000	sub	sp, sp, #0x20
0000000000000004	stp	x29, x30, [sp, #0x10]
0000000000000008	add	x29, sp, #0x10
000000000000000c	stur	w0, [x29, #-0x4]
0000000000000010	ldur	w1, [x29, #-0x4]
0000000000000014	adrp	x0, 0 ; 0x0
0000000000000018	add	x0, x0, #0x0
000000000000001c	bl	0x1c
0000000000000020	ldp	x29, x30, [sp, #0x10]
0000000000000024	add	sp, sp, #0x20
0000000000000028	ret
_apply:
000000000000002c	sub	sp, sp, #0x20
0000000000000030	stp	x29, x30, [sp, #0x10]
0000000000000034	add	x29, sp, #0x10
0000000000000038	str	x0, [sp, #0x8]
000000000000003c	str	w1, [sp, #0x4]
0000000000000040	ldr	x8, [sp, #0x8]
0000000000000044	ldr	w0, [sp, #0x4]
0000000000000048	blr	x8
000000000000004c	ldp	x29, x30, [sp, #0x10]
0000000000000050	add	sp, sp, #0x20
0000000000000054	ret
_twice:
0000000000000058	sub	sp, sp, #0x10
000000000000005c	str	w0, [sp, #0xc]
0000000000000060	ldr	w8, [sp, #0xc]
0000000000000064	lsl	w0, w8, #1
0000000000000068	add	sp, sp, #0x10
000000000000006c	ret
_choice:
0000000000000070	sub	sp, sp, #0x20
0000000000000074	stp	x29, x30, [sp, #0x10]
0000000000000078	add	x29, sp, #0x10
000000000000007c	sturb	w0, [x29, #-0x1]
0000000000000080	str	w1, [sp, #0x8]
0000000000000084	ldurb	w10, [x29, #-0x1]
0000000000000088	adrp	x9, 0 ; 0x0
000000000000008c	add	x9, x9, #0x0
0000000000000090	adrp	x8, 0 ; 0x0
0000000000000094	add	x8, x8, #0x0
0000000000000098	and	w10, w10, #0x1
000000000000009c	ands	w10, w10, #0x1
00000000000000a0	csel	x0, x8, x9, ne
00000000000000a4	ldr	w1, [sp, #0x8]
00000000000000a8	bl	0xa8
00000000000000ac	ldp	x29, x30, [sp, #0x10]
00000000000000b0	add	sp, sp, #0x20
00000000000000b4	ret
_bonus:
00000000000000b8	sub	sp, sp, #0x10
00000000000000bc	str	w0, [sp, #0xc]
00000000000000c0	ldr	w8, [sp, #0xc]
00000000000000c4	add	w0, w8, #0xa
00000000000000c8	add	sp, sp, #0x10
00000000000000cc	ret
_external:
00000000000000d0	sub	sp, sp, #0x20
00000000000000d4	stp	x29, x30, [sp, #0x10]
00000000000000d8	add	x29, sp, #0x10
00000000000000dc	str	x0, [sp, #0x8]
00000000000000e0	str	w1, [sp, #0x4]
00000000000000e4	ldr	x0, [sp, #0x8]
00000000000000e8	ldr	w1, [sp, #0x4]
00000000000000ec	bl	0xec
00000000000000f0	ldp	x29, x30, [sp, #0x10]
00000000000000f4	add	sp, sp, #0x20
00000000000000f8	ret
_same_result:
00000000000000fc	sub	sp, sp, #0x20
0000000000000100	stp	x29, x30, [sp, #0x10]
0000000000000104	add	x29, sp, #0x10
0000000000000108	sturb	w0, [x29, #-0x1]
000000000000010c	str	w1, [sp, #0x8]
0000000000000110	ldurb	w10, [x29, #-0x1]
0000000000000114	adrp	x9, 0 ; 0x0
0000000000000118	add	x9, x9, #0x0
000000000000011c	adrp	x8, 0 ; 0x0
0000000000000120	add	x8, x8, #0x0
0000000000000124	and	w10, w10, #0x1
0000000000000128	ands	w10, w10, #0x1
000000000000012c	csel	x0, x8, x9, ne
0000000000000130	ldr	w1, [sp, #0x8]
0000000000000134	bl	0x134
0000000000000138	ldp	x29, x30, [sp, #0x10]
000000000000013c	add	sp, sp, #0x20
0000000000000140	ret
_sum:
0000000000000144	sub	sp, sp, #0x10
0000000000000148	str	w0, [sp, #0xc]
000000000000014c	ldr	w8, [sp, #0xc]
0000000000000150	ldr	w9, [sp, #0xc]
0000000000000154	add	w0, w8, w9
0000000000000158	add	sp, sp, #0x10
000000000000015c	ret
_split_choice:
0000000000000160	sub	sp, sp, #0x20
0000000000000164	stp	x29, x30, [sp, #0x10]
0000000000000168	add	x29, sp, #0x10
000000000000016c	sturb	w0, [x29, #-0x1]
0000000000000170	str	w1, [sp, #0x8]
0000000000000174	ldurb	w8, [x29, #-0x1]
0000000000000178	tbz	w8, #0x0, 0x198
000000000000017c	b	0x180
0000000000000180	ldr	w1, [sp, #0x8]
0000000000000184	adrp	x0, 0 ; 0x0
0000000000000188	add	x0, x0, #0x0
000000000000018c	bl	0x18c
0000000000000190	str	w0, [sp, #0x4]
0000000000000194	b	0x1b0
0000000000000198	ldr	w1, [sp, #0x8]
000000000000019c	adrp	x0, 0 ; 0x0
00000000000001a0	add	x0, x0, #0x0
00000000000001a4	bl	0x1a4
00000000000001a8	str	w0, [sp, #0x4]
00000000000001ac	b	0x1b0
00000000000001b0	ldr	w0, [sp, #0x4]
00000000000001b4	ldp	x29, x30, [sp, #0x10]
00000000000001b8	add	sp, sp, #0x20
00000000000001bc	ret
_split_same:
00000000000001c0	sub	sp, sp, #0x20
00000000000001c4	stp	x29, x30, [sp, #0x10]
00000000000001c8	add	x29, sp, #0x10
00000000000001cc	sturb	w0, [x29, #-0x1]
00000000000001d0	str	w1, [sp, #0x8]
00000000000001d4	ldurb	w8, [x29, #-0x1]
00000000000001d8	tbz	w8, #0x0, 0x1f8
00000000000001dc	b	0x1e0
00000000000001e0	ldr	w1, [sp, #0x8]
00000000000001e4	adrp	x0, 0 ; 0x0
00000000000001e8	add	x0, x0, #0x0
00000000000001ec	bl	0x1ec
00000000000001f0	str	w0, [sp, #0x4]
00000000000001f4	b	0x210
00000000000001f8	ldr	w1, [sp, #0x8]
00000000000001fc	adrp	x0, 0 ; 0x0
0000000000000200	add	x0, x0, #0x0
0000000000000204	bl	0x204
0000000000000208	str	w0, [sp, #0x4]
000000000000020c	b	0x210
0000000000000210	ldr	w0, [sp, #0x4]
0000000000000214	ldp	x29, x30, [sp, #0x10]
0000000000000218	add	sp, sp, #0x20
000000000000021c	ret
`;

export const asm_arm64_O2_lst = `fixtures/asm/arm64_O2.o:
(__TEXT,__text) section
_fixed:
0000000000000000	lsl	w0, w0, #1
0000000000000004	ret
_twice:
0000000000000008	lsl	w0, w0, #1
000000000000000c	ret
_choice:
0000000000000010	adrp	x8, 0 ; 0x0
0000000000000014	add	x8, x8, #0x0
0000000000000018	adrp	x9, 0 ; 0x0
000000000000001c	add	x9, x9, #0x0
0000000000000020	cmp	w0, #0x0
0000000000000024	csel	x2, x9, x8, ne
0000000000000028	mov	x0, x1
000000000000002c	br	x2
_bonus:
0000000000000030	add	w0, w0, #0xa
0000000000000034	ret
_external:
0000000000000038	mov	x2, x0
000000000000003c	mov	x0, x1
0000000000000040	br	x2
_same_result:
0000000000000044	adrp	x8, 0 ; 0x0
0000000000000048	add	x8, x8, #0x0
000000000000004c	adrp	x9, 0 ; 0x0
0000000000000050	add	x9, x9, #0x0
0000000000000054	cmp	w0, #0x0
0000000000000058	csel	x2, x9, x8, ne
000000000000005c	mov	x0, x1
0000000000000060	br	x2
_sum:
0000000000000064	lsl	w0, w0, #1
0000000000000068	ret
_split_choice:
000000000000006c	lsl	w8, w1, #1
0000000000000070	add	w9, w1, #0xa
0000000000000074	cmp	w0, #0x0
0000000000000078	csel	w0, w8, w9, ne
000000000000007c	ret
_split_same:
0000000000000080	lsl	w0, w1, #1
0000000000000084	ret
`;

export const asm_x86_64_O0_lst = `fixtures/asm/x86_64_O0.o:
(__TEXT,__text) section
_fixed:
0000000000000000	pushq	%rbp
0000000000000001	movq	%rsp, %rbp
0000000000000004	subq	$0x10, %rsp
0000000000000008	movl	%edi, -0x4(%rbp)
000000000000000b	movl	-0x4(%rbp), %esi
000000000000000e	leaq	_twice(%rip), %rdi
0000000000000015	callq	_apply
000000000000001a	addq	$0x10, %rsp
000000000000001e	popq	%rbp
000000000000001f	retq
_apply:
0000000000000020	pushq	%rbp
0000000000000021	movq	%rsp, %rbp
0000000000000024	subq	$0x10, %rsp
0000000000000028	movq	%rdi, -0x8(%rbp)
000000000000002c	movl	%esi, -0xc(%rbp)
000000000000002f	movq	-0x8(%rbp), %rax
0000000000000033	movl	-0xc(%rbp), %edi
0000000000000036	callq	*%rax
0000000000000038	addq	$0x10, %rsp
000000000000003c	popq	%rbp
000000000000003d	retq
000000000000003e	nop
_twice:
0000000000000040	pushq	%rbp
0000000000000041	movq	%rsp, %rbp
0000000000000044	movl	%edi, -0x4(%rbp)
0000000000000047	movl	-0x4(%rbp), %eax
000000000000004a	shll	%eax
000000000000004c	popq	%rbp
000000000000004d	retq
000000000000004e	nop
_choice:
0000000000000050	pushq	%rbp
0000000000000051	movq	%rsp, %rbp
0000000000000054	subq	$0x10, %rsp
0000000000000058	movb	%dil, %al
000000000000005b	andb	$0x1, %al
000000000000005d	movb	%al, -0x1(%rbp)
0000000000000060	movl	%esi, -0x8(%rbp)
0000000000000063	movb	-0x1(%rbp), %cl
0000000000000066	leaq	_bonus(%rip), %rdi
000000000000006d	leaq	_twice(%rip), %rax
0000000000000074	testb	$0x1, %cl
0000000000000077	cmovneq	%rax, %rdi
000000000000007b	movl	-0x8(%rbp), %esi
000000000000007e	callq	_apply
0000000000000083	addq	$0x10, %rsp
0000000000000087	popq	%rbp
0000000000000088	retq
0000000000000089	nopl	_fixed(%rax)
_bonus:
0000000000000090	pushq	%rbp
0000000000000091	movq	%rsp, %rbp
0000000000000094	movl	%edi, -0x4(%rbp)
0000000000000097	movl	-0x4(%rbp), %eax
000000000000009a	addl	$0xa, %eax
000000000000009d	popq	%rbp
000000000000009e	retq
000000000000009f	nop
_external:
00000000000000a0	pushq	%rbp
00000000000000a1	movq	%rsp, %rbp
00000000000000a4	subq	$0x10, %rsp
00000000000000a8	movq	%rdi, -0x8(%rbp)
00000000000000ac	movl	%esi, -0xc(%rbp)
00000000000000af	movq	-0x8(%rbp), %rdi
00000000000000b3	movl	-0xc(%rbp), %esi
00000000000000b6	callq	_apply
00000000000000bb	addq	$0x10, %rsp
00000000000000bf	popq	%rbp
00000000000000c0	retq
00000000000000c1	nopw	%cs:_fixed(%rax,%rax)
_same_result:
00000000000000d0	pushq	%rbp
00000000000000d1	movq	%rsp, %rbp
00000000000000d4	subq	$0x10, %rsp
00000000000000d8	movb	%dil, %al
00000000000000db	andb	$0x1, %al
00000000000000dd	movb	%al, -0x1(%rbp)
00000000000000e0	movl	%esi, -0x8(%rbp)
00000000000000e3	movb	-0x1(%rbp), %cl
00000000000000e6	leaq	_sum(%rip), %rdi
00000000000000ed	leaq	_twice(%rip), %rax
00000000000000f4	testb	$0x1, %cl
00000000000000f7	cmovneq	%rax, %rdi
00000000000000fb	movl	-0x8(%rbp), %esi
00000000000000fe	callq	_apply
0000000000000103	addq	$0x10, %rsp
0000000000000107	popq	%rbp
0000000000000108	retq
0000000000000109	nopl	_fixed(%rax)
_sum:
0000000000000110	pushq	%rbp
0000000000000111	movq	%rsp, %rbp
0000000000000114	movl	%edi, -0x4(%rbp)
0000000000000117	movl	-0x4(%rbp), %eax
000000000000011a	addl	-0x4(%rbp), %eax
000000000000011d	popq	%rbp
000000000000011e	retq
000000000000011f	nop
_split_choice:
0000000000000120	pushq	%rbp
0000000000000121	movq	%rsp, %rbp
0000000000000124	subq	$0x10, %rsp
0000000000000128	movb	%dil, %al
000000000000012b	andb	$0x1, %al
000000000000012d	movb	%al, -0x1(%rbp)
0000000000000130	movl	%esi, -0x8(%rbp)
0000000000000133	testb	$0x1, -0x1(%rbp)
0000000000000137	je	0x14d
0000000000000139	movl	-0x8(%rbp), %esi
000000000000013c	leaq	_twice(%rip), %rdi
0000000000000143	callq	_apply
0000000000000148	movl	%eax, -0xc(%rbp)
000000000000014b	jmp	0x15f
000000000000014d	movl	-0x8(%rbp), %esi
0000000000000150	leaq	_bonus(%rip), %rdi
0000000000000157	callq	_apply
000000000000015c	movl	%eax, -0xc(%rbp)
000000000000015f	movl	-0xc(%rbp), %eax
0000000000000162	addq	$0x10, %rsp
0000000000000166	popq	%rbp
0000000000000167	retq
0000000000000168	nopl	_fixed(%rax,%rax)
_split_same:
0000000000000170	pushq	%rbp
0000000000000171	movq	%rsp, %rbp
0000000000000174	subq	$0x10, %rsp
0000000000000178	movb	%dil, %al
000000000000017b	andb	$0x1, %al
000000000000017d	movb	%al, -0x1(%rbp)
0000000000000180	movl	%esi, -0x8(%rbp)
0000000000000183	testb	$0x1, -0x1(%rbp)
0000000000000187	je	0x19d
0000000000000189	movl	-0x8(%rbp), %esi
000000000000018c	leaq	_twice(%rip), %rdi
0000000000000193	callq	_apply
0000000000000198	movl	%eax, -0xc(%rbp)
000000000000019b	jmp	0x1af
000000000000019d	movl	-0x8(%rbp), %esi
00000000000001a0	leaq	_sum(%rip), %rdi
00000000000001a7	callq	_apply
00000000000001ac	movl	%eax, -0xc(%rbp)
00000000000001af	movl	-0xc(%rbp), %eax
00000000000001b2	addq	$0x10, %rsp
00000000000001b6	popq	%rbp
00000000000001b7	retq
`;

export const asm_x86_64_O2_lst = `fixtures/asm/x86_64_O2.o:
(__TEXT,__text) section
_fixed:
0000000000000000	pushq	%rbp
0000000000000001	movq	%rsp, %rbp
0000000000000004	leal	_fixed(%rdi,%rdi), %eax
0000000000000007	popq	%rbp
0000000000000008	retq
0000000000000009	nopl	_fixed(%rax)
_twice:
0000000000000010	pushq	%rbp
0000000000000011	movq	%rsp, %rbp
0000000000000014	leal	_fixed(%rdi,%rdi), %eax
0000000000000017	popq	%rbp
0000000000000018	retq
0000000000000019	nopl	_fixed(%rax)
_choice:
0000000000000020	pushq	%rbp
0000000000000021	movq	%rsp, %rbp
0000000000000024	leaq	_twice(%rip), %rax
000000000000002b	leaq	_bonus(%rip), %rcx
0000000000000032	testl	%edi, %edi
0000000000000034	cmovneq	%rax, %rcx
0000000000000038	movl	%esi, %edi
000000000000003a	popq	%rbp
000000000000003b	jmpq	*%rcx
000000000000003d	nopl	_fixed(%rax)
_bonus:
0000000000000040	pushq	%rbp
0000000000000041	movq	%rsp, %rbp
0000000000000044	leal	0xa(%rdi), %eax
0000000000000047	popq	%rbp
0000000000000048	retq
0000000000000049	nopl	_fixed(%rax)
_external:
0000000000000050	pushq	%rbp
0000000000000051	movq	%rsp, %rbp
0000000000000054	movq	%rdi, %rax
0000000000000057	movl	%esi, %edi
0000000000000059	popq	%rbp
000000000000005a	jmpq	*%rax
000000000000005c	nopl	(%rax)
_same_result:
0000000000000060	pushq	%rbp
0000000000000061	movq	%rsp, %rbp
0000000000000064	leaq	_twice(%rip), %rax
000000000000006b	leaq	_sum(%rip), %rcx
0000000000000072	testl	%edi, %edi
0000000000000074	cmovneq	%rax, %rcx
0000000000000078	movl	%esi, %edi
000000000000007a	popq	%rbp
000000000000007b	jmpq	*%rcx
000000000000007d	nopl	_fixed(%rax)
_sum:
0000000000000080	pushq	%rbp
0000000000000081	movq	%rsp, %rbp
0000000000000084	leal	_fixed(%rdi,%rdi), %eax
0000000000000087	popq	%rbp
0000000000000088	retq
0000000000000089	nopl	_fixed(%rax)
_split_choice:
0000000000000090	pushq	%rbp
0000000000000091	movq	%rsp, %rbp
0000000000000094	leal	_fixed(%rsi,%rsi), %ecx
0000000000000097	leal	0xa(%rsi), %eax
000000000000009a	testl	%edi, %edi
000000000000009c	cmovnel	%ecx, %eax
000000000000009f	popq	%rbp
00000000000000a0	retq
00000000000000a1	nopw	%cs:_fixed(%rax,%rax)
_split_same:
00000000000000b0	pushq	%rbp
00000000000000b1	movq	%rsp, %rbp
00000000000000b4	leal	_fixed(%rsi,%rsi), %eax
00000000000000b7	popq	%rbp
00000000000000b8	retq
`;
