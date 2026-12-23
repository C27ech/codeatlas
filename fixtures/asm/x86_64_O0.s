	.build_version macos, 13, 0	sdk_version 27, 2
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
