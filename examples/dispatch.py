"""The Rule annotation means a callable from one exact int to an exact int."""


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
