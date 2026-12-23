	.build_version macos, 13, 0	sdk_version 27, 2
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
