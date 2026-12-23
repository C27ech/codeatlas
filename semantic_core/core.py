"""Shared semantics. No source language parser, target execution or LLM here."""
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Tuple

from .polynomial import identical

NUM, BOOL = "num", "bool"
RULE = (NUM,)  # A function type lists the arguments. Results are always num.
KINDS = {NUM: NUM, BOOL: BOOL, "rule": RULE}
MODULI = {"int": None, "u32": 2**32}


class Unsupported(ValueError):
    """The input is outside the modeled fragment. Never guess its semantics."""


def require(condition, message):
    if not condition:
        raise Unsupported(message)


@dataclass
class Function:
    params: Dict[str, str]
    body: Any
    line: Optional[int] = None

    @property
    def signature(self):
        return tuple(KINDS[k] for k in self.params.values())


@dataclass
class Program:
    domain: str
    functions: Dict[str, Function]
    assumptions: list = field(default_factory=list)

    def __post_init__(self):
        require(isinstance(self.domain, str) and self.domain in MODULI, "未知数值域")
        require(self.functions, "文件中没有函数")
        for name, fn in self.functions.items():
            require(name.isidentifier(), "无效的函数名")
            for param, kind in fn.params.items():
                require(param.isidentifier() and kind in KINDS, f"{name} 的参数类型不受支持")


@dataclass(frozen=True)
class Term:
    kind: Any
    op: str
    value: Any = None
    args: Tuple["Term", ...] = ()

    def __str__(self):
        if not self.args:
            return str(self.value)
        if self.op == "if":
            cond, yes, no = self.args
            return f"({cond} ? {yes} : {no})"
        left, right = self.args
        return f"({left} {self.op} {right})"


class Analysis:
    """Track the return expression separately from required opaque calls."""

    def __init__(self, program):
        self.program = program
        self.modulus = MODULI[program.domain]
        self.effects = []
        self.steps = []
        self.sources = {}

    def note(self, step):
        if step not in self.steps:
            self.steps.append(step)

    def constant(self, n):
        return Term(NUM, "literal", n % self.modulus if self.modulus else n)

    def same_value(self, a, b):
        if a == b:
            return True
        if a.kind == b.kind == NUM and identical(a, b, self.modulus):
            self.note("多项式规范化后各项系数相同")
            return True
        return False

    def arithmetic(self, op, a, b):
        require(a.kind == b.kind == NUM, "运算需要两个数值")
        if a.op == b.op == "literal":
            self.note("常量折叠")
            x, y = a.value, b.value
            return self.constant({"+": x + y, "-": x - y, "*": x * y}[op])
        if a == b and op == "+":
            self.note("同一个值相加等于乘二")
            return self.arithmetic("*", a, self.constant(2))
        if op == "-" and self.same_value(a, b):
            self.note("同一个值相减等于零")
            return self.constant(0)
        if op in ("*", "+") and a.op == "literal":
            a, b = b, a
        if (op in ("+", "-") and b == self.constant(0)) or (op == "*" and b == self.constant(1)):
            self.note("消去加减零或乘一")
            return a
        if op == "*" and b == self.constant(0):
            self.note("乘零只消去对值的依赖，保留求值中的未知调用")
            return b
        return Term(NUM, op, args=(a, b))

    def branch(self, cond, arm, guards):
        require(cond.kind == BOOL, "条件必须是布尔值")
        if cond.op == "literal":
            return arm(cond.value, guards)
        for test, expected in guards:
            if cond == test:
                return arm(expected, guards)
        yes = arm(True, guards + ((cond, True),))
        no = arm(False, guards + ((cond, False),))
        require(yes.kind == no.kind, "两个分支的类型不同")
        if self.same_value(yes, no):
            self.note("两个分支返回相同的值，条件仍适用于各自的副作用")
            return min((yes, no), key=lambda t: len(str(t)))
        return Term(yes.kind, "if", args=(cond, yes, no))

    def call(self, target, args, stack, guards):
        require(target.kind == tuple(a.kind for a in args), f"{target} 的调用签名不匹配")
        if target.op == "if":
            cond, a, b = target.args
            self.note("把候选函数展开为带条件的结果")
            return self.branch(cond, lambda yes, path: self.call(
                a if yes else b, args, stack, path), guards)
        name = target.value
        if target.op == "param" or name in stack:
            # Never identify two invocations by their text. They may differ.
            token = f"$r{len(self.effects) + 1}"
            self.effects.append({
                "result": token,
                "call": f"{name}({', '.join(map(str, args))})",
                "when": [str(c) if b else f"!{c}" for c, b in guards],
                "reason": "外部回调" if target.op == "param" else "递归调用",
                "path": list(stack),
            })
            return Term(NUM, "result", token)
        fn = self.program.functions[name]
        self.sources[name] = fn.line
        if stack:
            self.note(f"展开 {name}")
        env = dict(zip(fn.params, args))
        result = self.evaluate(fn.body, env, stack + (name,), guards)
        require(result.kind == NUM, f"{name} 的返回类型应为数值")
        return result

    def evaluate(self, expr, env, stack, guards):
        if type(expr) is bool:
            return Term(BOOL, "literal", expr)
        if type(expr) is int:
            return self.constant(expr)
        if isinstance(expr, str):
            if expr in env:
                return env[expr]
            require(expr in self.program.functions, f"未绑定的名称 {expr}")
            return Term(self.program.functions[expr].signature, "fn", expr)
        require(isinstance(expr, list) and expr, "表达式不符合中间表示")
        op, *args = expr

        def visit(arg):
            return self.evaluate(arg, env, stack, guards)

        if op in ("+", "-", "*") and len(args) == 2:
            return self.arithmetic(op, visit(args[0]), visit(args[1]))
        if op == "if" and len(args) == 3:
            return self.branch(visit(args[0]), lambda yes, path: self.evaluate(
                args[1 if yes else 2], env, stack, path), guards)
        if op == "call" and args:
            return self.call(visit(args[0]), tuple(map(visit, args[1:])), stack, guards)
        if op == "let" and len(args) == 3:
            name, value, body = args
            require(isinstance(name, str) and name.isidentifier(), "非法局部名称")
            bound = visit(value)
            return self.evaluate(body, {**env, name: bound}, stack, guards)
        if op == "unknown" and len(args) == 1:
            raise Unsupported(f"{stack[-1]} 中有未建模的语义，{args[0]}")
        raise Unsupported(f"不支持的操作或参数个数 {op}")


def analyze(program, entry, bindings=None):
    """Bindings denote explicit assumptions, never facts inferred from observations."""
    require(entry in program.functions, f"找不到入口 {entry}")
    fn = program.functions[entry]
    bindings = bindings or {}
    require(set(bindings) <= set(fn.params), "绑定名称必须是入口的参数")
    session = Analysis(program)
    assumptions = list(program.assumptions)
    args = []
    for p, kind in fn.params.items():
        if p not in bindings:
            args.append(Term(KINDS[kind], "param", p))
            continue
        name = bindings[p]
        require(kind == "rule" and name in program.functions and
                program.functions[name].signature == RULE, f"{p} 需要一元数值函数")
        assumptions.append(f"假设入口参数 {p} 始终指向 {name}")
        args.append(Term(RULE, "fn", name))
    target = Term(fn.signature, "fn", entry)
    report = dict(entry=entry, domain=program.domain, assumptions=assumptions,
                  sources=session.sources, effects=session.effects, steps=session.steps)
    try:
        result = session.call(target, tuple(args), (), ())
        report.update(status="partial" if session.effects else "modeled",
                      result=str(result))
    except (Unsupported, RecursionError) as error:
        report.update(status="unknown", result=None, reason=str(error),
                      effects=[], steps=[])
    return report
