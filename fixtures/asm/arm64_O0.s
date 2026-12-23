	.build_version macos, 13, 0	sdk_version 27, 2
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
