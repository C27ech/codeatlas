"""Finite counterexamples for reading views. Only this file's toy programs run.

Run from the workspace root with python3 -m experiments.observations.
The byte, last carry and log are the only outputs of this model. A log is a
single fixed event, so its count also describes the entire event sequence.
"""
from itertools import product
from typing import NamedTuple


class Outcome(NamedTuple):
    value: int
    carry: int
    writes: int


def original(x, p):
    last = ((x + p) % 256) + p
    value = last % 256
    return Outcome(value, last // 256, int(value == 0))


def candidate(x, p):
    last = x + (p + p) % 256
    return Outcome(last % 256, last // 256, 0)


def fixed_stack_program(x, p):
    """Known, private stack. Only ADD changes carry. LOG_ZERO cannot fail."""
    stack = []
    carry = writes = 0
    for op in ("X", "P", "ADD", "P", "ADD", "LOG_ZERO"):
        if op == "X":
            stack.append(x)
        elif op == "P":
            stack.append(p)
        elif op == "ADD":
            total = stack.pop() + stack.pop()
            carry = int(total > 255)
            stack.append(total & 255)
        elif op == "LOG_ZERO":
            writes += int(stack[-1] == 0)
        else:
            raise ValueError(op)
    return Outcome(stack.pop(), carry, writes)


def compare():
    counts = dict(value=0, value_carry=0, value_writes=0, all_outputs=0,
                  stack_vs_original=0, small_sample=0)
    for x, p in product(range(256), repeat=2):
        a, b = original(x, p), candidate(x, p)
        counts["value"] += a.value != b.value
        counts["value_carry"] += (a.value, a.carry) != (b.value, b.carry)
        counts["value_writes"] += (a.value, a.writes) != (b.value, b.writes)
        counts["all_outputs"] += a != b
        counts["stack_vs_original"] += fixed_stack_program(x, p) != a
        if 1 <= x <= 63 and 1 <= p <= 63:
            counts["small_sample"] += a != b
    return counts


def probe_core():
    """A true identity that is not detected by coefficient comparison alone."""
    from semantic_core import analyze
    from semantic_core.frontends.c import parse

    program = parse("""
        unsigned wrapped(_Bool flag, unsigned x) {
            return flag ? 2147483648u * x * (x - 1u) : 0u;
        }
    """)
    return analyze(program, "wrapped")


if __name__ == "__main__":
    print("8 位输入穷举，差异数")
    for observation, count in compare().items():
        total = 63**2 if observation == "small_sample" else 256**2
        print(f"  {observation:<20} {count:>6,} / {total:,}")
    for inputs in [(0, 128), (1, 128), (0, 0)]:
        print(inputs, original(*inputs), candidate(*inputs))
    print("32 位恒等式，现有核心输出", probe_core()["result"])
