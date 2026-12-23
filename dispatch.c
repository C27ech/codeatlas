// Compare two ways of writing the same dispatch. Compile to LLVM IR only.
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
