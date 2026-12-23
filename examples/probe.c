/* 32 位无符号域内 x(x-1)·2^31 恒为零，但现有系数比较规则尚不能证明。
 * 这是特意保留的回归样例：不得把未证明说成不等价，也不得声称已证恒等。 */
unsigned probe_core(_Bool flag, unsigned x) {
    return flag ? 2147483648u * x * (x - 1u) : 0u;
}
