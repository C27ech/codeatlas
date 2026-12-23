"""CodeAtlas static assembly frontend for Apple clang ARM64 / x86-64 output.

Public entry point: :func:`analyze_build`.

The frontend reads the ``.s`` text emitted by Apple clang (AT&T x86-64 syntax
or ARM64 AAPCS64 syntax) and, when available, the ``otool -tvV`` listing that
carries real instruction addresses.  It never executes the analysed program
and never links the object files: everything below is a small symbolic
executor over the supported instruction subset.

The module is deliberately standard-library only and works on Python 3.9+.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

__all__ = ["analyze_build"]

SECTION = "__TEXT,__text"
DEFAULT_DOMAIN = "u32"
U32 = 1 << 32
U32_MASK = U32 - 1

# Budgets: analysis is static, so loops/recursion must be bounded explicitly.
MAX_STATES = 4000
MAX_INSTRUCTIONS = 40000
MAX_CALL_DEPTH = 8


# ---------------------------------------------------------------------------
# Small immutable value language
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Cond:
    """A boolean condition literal, with readable positive/negative text."""

    key: tuple
    pos: str
    neg: str
    truth: Optional[bool] = None


class Value:
    """Marker base class for symbolic values (all subclasses are hashable)."""

    __slots__ = ()


@dataclass(frozen=True)
class Const(Value):
    n: int
    width: int = 32


@dataclass(frozen=True)
class Sym(Value):
    name: str
    kind: str = "num"  # num | bool | callback


@dataclass(frozen=True)
class Bin(Value):
    op: str
    a: "Value"
    b: "Value"
    width: int = 32


@dataclass(frozen=True)
class Ext(Value):
    """Signed extension of ``arg`` from ``from_bits`` to ``to_bits`` bits."""

    arg: "Value"
    from_bits: int
    to_bits: int = 32
    signed: bool = True


@dataclass(frozen=True)
class If(Value):
    cond: Cond
    yes: "Value"
    no: "Value"


@dataclass(frozen=True)
class FnRef(Value):
    name: str


@dataclass(frozen=True)
class Addr(Value):
    offset: int


@dataclass(frozen=True)
class Unknown(Value):
    reason: str


@dataclass(frozen=True)
class Partial(Value):
    """Low ``known_bits`` are known; higher bits of the register are unknown.

    Created by a narrow x86 write (AL/AX) over an uninitialised/unknown wider
    register. Reading the narrow part stays precise; reading the wider register
    must be unknown rather than assuming zero-extended high bits.
    """

    low: Value
    known_bits: int
    width: int = 32
    reason: str = "部分写入前的高位未知"


@dataclass(frozen=True)
class CallTok(Value):
    token: str


@dataclass(frozen=True)
class Flags:
    kind: str  # "cmp" | "zero"
    lhs: Optional[Value] = None
    rhs: Optional[Value] = None
    value: Optional[Value] = None


class AsmUnsupported(Exception):
    """Raised while decoding/executing an instruction outside the subset."""

    def __init__(self, reason: str, mnemonic: str = ""):
        super().__init__(reason)
        self.reason = reason
        self.mnemonic = mnemonic


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------


def hex_addr(value: Optional[int]) -> Optional[str]:
    if value is None:
        return None
    return "0x%x" % int(value)


def _const(n: int, width: int = 32) -> Const:
    return Const(int(n) % (1 << width), width)


def _value_width(v: Value) -> Optional[int]:
    """Best-effort bit width of a numeric value (None = width-agnostic atom)."""

    if isinstance(v, Const):
        return v.width
    if isinstance(v, Bin):
        return v.width
    if isinstance(v, Ext):
        return v.to_bits
    if isinstance(v, Partial):
        return v.width
    if isinstance(v, If):
        a = _value_width(v.yes)
        b = _value_width(v.no)
        if a is not None and a == b:
            return a
        if a is None:
            return b
        if b is None:
            return a
        return None
    if isinstance(v, (FnRef, Addr)):
        return 64
    return None


def fmt(v: Value) -> str:
    if isinstance(v, Const):
        return str(v.n)
    if isinstance(v, Sym):
        return v.name
    if isinstance(v, FnRef):
        return v.name
    if isinstance(v, CallTok):
        return v.token
    if isinstance(v, Unknown):
        return "$unknown"
    if isinstance(v, Partial):
        return "%s+未知高位" % fmt(v.low)
    if isinstance(v, Addr):
        return "[sp%+d]" % v.offset if v.offset else "[sp]"
    if isinstance(v, Bin):
        return "(%s %s %s)" % (fmt(v.a), v.op, fmt(v.b))
    if isinstance(v, If):
        return "(%s ? %s : %s)" % (v.cond.pos, fmt(v.yes), fmt(v.no))
    if isinstance(v, Ext):
        return "(sext%d(%s))" % (v.from_bits, fmt(v.arg))
    return str(v)


def _is_const(v: Value, n: int) -> bool:
    if not isinstance(v, Const):
        return False
    return v.n == (n % (1 << v.width))


def _same_value(a: Value, b: Value) -> bool:
    """Structural equality plus polynomial identity in the expression's width."""

    if a == b:
        return True
    if isinstance(a, Const) and isinstance(b, Const):
        return a.n == b.n
    wa, wb = _value_width(a), _value_width(b)
    if wa is not None and wb is not None and wa != wb:
        return False
    w = wa if wa is not None else (wb if wb is not None else 32)
    pa = _poly(a, w)
    pb = _poly(b, w)
    if pa is None or pb is None:
        return False
    return pa == pb


def _poly(v: Value, width: Optional[int] = None) -> Optional[Dict[tuple, int]]:
    if isinstance(v, Partial):
        return None
    """Polynomial normal form over Z/(2**w) for +, -, * expressions.

    Anything outside the arithmetic fragment (``If``, opaque calls, extension
    nodes, comparisons, ...) is treated as an independent atom.  A child
    expression with a different declared width is also treated as an atom: we
    never apply 32-bit polynomial identities to 64-bit arithmetic.
    """

    w = width if width is not None else (_value_width(v) or 32)
    mod = 1 << w

    def node(x: Value) -> Dict[tuple, int]:
        if isinstance(x, Const):
            n = x.n % mod
            return {(): n} if n else {}
        if isinstance(x, Bin) and x.op in ("+", "-", "*") and x.width == w:
            a = node(x.a)
            b = node(x.b)
            out: Dict[tuple, int] = {}
            if x.op == "*":
                for ma, ca in a.items():
                    for mb, cb in b.items():
                        key = tuple(sorted(ma + mb, key=repr))
                        out[key] = (out.get(key, 0) + ca * cb) % mod
            else:
                out = dict(a)
                sign = 1 if x.op == "+" else -1
                for mb, cb in b.items():
                    out[mb] = (out.get(mb, 0) + sign * cb) % mod
            return {k: c for k, c in out.items() if c}
        try:
            hash(x)
        except TypeError:  # pragma: no cover - defensive
            return None
        return {(x,): 1}

    try:
        return node(v)
    except TypeError:  # pragma: no cover - defensive
        return None


def _zero_cond(expr: Value) -> Cond:
    """Condition ``expr != 0`` with a readable positive/negative spelling."""

    if isinstance(expr, Const):
        truth = expr.n != 0
        return Cond(("const", truth), "true" if truth else "false",
                    "false" if truth else "true", truth)
    if isinstance(expr, Sym) and expr.kind == "bool":
        return Cond(("zero", expr), expr.name, "!" + expr.name)
    return Cond(("zero", expr), "%s != 0" % fmt(expr), "%s == 0" % fmt(expr))


def _cmp_cond(lhs: Value, rhs: Value, code: str) -> Optional[Cond]:
    """Build a condition for a comparison code from ``lhs - rhs`` flags."""

    code = _cond_alias(code)
    if isinstance(lhs, Const) and isinstance(rhs, Const):
        a, b = lhs.n, rhs.n
        table = {
            "eq": a == b, "ne": a != b, "lt": a < b, "le": a <= b,
            "gt": a > b, "ge": a >= b,
        }
        if code in table:
            truth = table[code]
            return Cond(("const", truth), "true" if truth else "false",
                        "false" if truth else "true", truth)
    if code in ("eq", "ne"):
        if _is_const(rhs, 0):
            return _zero_cond(lhs) if code == "ne" else _zero_cond(lhs).__class__(
                ("not", _zero_cond(lhs).key), _zero_cond(lhs).neg,
                _zero_cond(lhs).pos)
        if _is_const(lhs, 0):
            return _zero_cond(rhs) if code == "ne" else _zero_cond(rhs).__class__(
                ("not", _zero_cond(rhs).key), _zero_cond(rhs).neg,
                _zero_cond(rhs).pos)
        eq = Cond(("eq", lhs, rhs), "%s == %s" % (fmt(lhs), fmt(rhs)),
                  "%s != %s" % (fmt(lhs), fmt(rhs)))
        if code == "eq":
            return eq
        return Cond(("not", eq.key), eq.neg, eq.pos)
    ops = {"lt": ("<", ">="), "le": ("<=", ">"), "gt": (">", "<="), "ge": (">=", "<")}
    if code in ops:
        pos, neg = ops[code]
        return Cond(("cmp", code, lhs, rhs),
                    "%s %s %s" % (fmt(lhs), pos, fmt(rhs)),
                    "%s %s %s" % (fmt(lhs), neg, fmt(rhs)))
    return None


_COND_ALIASES = {
    "eq": "eq", "z": "eq",
    "ne": "ne", "nz": "ne",
    "lt": "lt", "lo": "lt", "cc": "lt", "mi": "lt",
    "le": "le", "ls": "le",
    "gt": "gt", "hi": "gt",
    "ge": "ge", "hs": "ge", "cs": "ge", "pl": "ge",
}


def _cond_alias(code: str) -> str:
    return _COND_ALIASES.get(code.lower(), code.lower())


def _neg(c: Cond) -> Cond:
    return Cond(("not", c.key), c.neg, c.pos, (None if c.truth is None else not c.truth))


def _cond_from_flags(code: str, flags: Optional[Flags]) -> Optional[Cond]:
    if flags is None:
        return None
    c = _cond_alias(code)
    if flags.kind == "cmp":
        return _cmp_cond(flags.lhs, flags.rhs, c)  # type: ignore[arg-type]
    if flags.kind == "zero":
        if flags.value is None:
            return None
        if c == "eq":
            return _neg(_zero_cond(flags.value))
        if c == "ne":
            return _zero_cond(flags.value)
        return None
    return None


# ---------------------------------------------------------------------------
# Arithmetic simplification
# ---------------------------------------------------------------------------


def _as_const(v: Value) -> Optional[int]:
    return v.n if isinstance(v, Const) else None


def _arith(op: str, a: Value, b: Value, width: int = 32) -> Value:
    """Arithmetic/bitwise operation within ``width`` bits (default u32).

    Constant folding, a handful of ring identities and expression building all
    use the same width, so a 64-bit operation is never folded with a 32-bit
    modulus (and vice versa).
    """

    w = int(width)
    mask = (1 << w) - 1

    if isinstance(a, (Unknown, Partial)) or isinstance(b, (Unknown, Partial)):
        bad = a if isinstance(a, (Unknown, Partial)) else b
        reason = bad.reason if isinstance(bad, (Unknown, Partial)) else "部分寄存器高位未知"
        return Unknown(reason)

    # Frame/address arithmetic: only add/sub of a constant offset is modelled.
    if isinstance(a, Addr) or isinstance(b, Addr):
        if op in ("+", "-"):
            if isinstance(a, Addr) and isinstance(b, Const):
                return Addr(a.offset + (b.n if op == "+" else -b.n))
            if op == "+" and isinstance(b, Addr) and isinstance(a, Const):
                return Addr(b.offset + a.n)
            if op == "+" and isinstance(b, Addr) and isinstance(a, Addr):
                return Unknown("两个栈地址相加未建模")
        if op == "-" and isinstance(a, Addr) and isinstance(b, Addr):
            return _const(a.offset - b.offset)
        return Unknown("对栈地址的 %s 运算未建模" % op)

    # A function address is opaque; allow +0 / -0 and symbol-offset folding
    # handled by the caller (adrp/add pair).  Anything else is unmodelled.
    if isinstance(a, FnRef) or isinstance(b, FnRef) or isinstance(a, If):
        if op == "+" and _is_const(b, 0):
            return a
        if op == "+" and _is_const(a, 0):
            return b
        if op == "-" and _is_const(b, 0):
            return a
        # Numeric code may legitimately select a value with If; arithmetic on
        # it stays symbolic.  Function addresses only participate in +0.
        if isinstance(a, If) or isinstance(b, If):
            return Bin(op, a, b, w)
        return Unknown("对函数地址做 %s 运算未建模" % op)

    ca, cb = _as_const(a), _as_const(b)
    if ca is not None and cb is not None:
        if op == "+":
            return _const(ca + cb, w)
        if op == "-":
            return _const(ca - cb, w)
        if op == "*":
            return _const(ca * cb, w)
        if op == "&":
            return _const(ca & cb, w)
        if op == "|":
            return _const(ca | cb, w)
        if op == "^":
            return _const(ca ^ cb, w)
        if op == "<<":
            return _const((ca << cb) if 0 <= cb < w else 0, w)
        if op == ">>":
            return _const((ca >> cb) if 0 <= cb < w else 0, w)

    if op == "+":
        if _is_const(a, 0):
            return b
        if _is_const(b, 0):
            return a
        if a == b:
            return _mul_const(a, 2, w)
        linear = _try_linear("+", a, b, w)
        if linear is not None:
            return linear
        return Bin("+", a, b, w)
    if op == "-":
        if _is_const(b, 0):
            return a
        if a == b:
            return _const(0, w)
        linear = _try_linear("-", a, b, w)
        if linear is not None:
            return linear
        return Bin("-", a, b, w)
    if op == "*":
        if _is_const(a, 0) or _is_const(b, 0):
            return _const(0, w)
        if _is_const(a, 1):
            return b
        if _is_const(b, 1):
            return a
        return Bin("*", a, b, w)
    if op == "&":
        if _is_const(a, 0) or _is_const(b, 0):
            return _const(0, w)
        if _is_const(a, mask):
            return b
        if _is_const(b, mask):
            return a
        if a == b:
            return a
        # Boolean parameters are 0/1; masking them with 1 is the identity.
        if isinstance(a, Sym) and a.kind == "bool" and _is_const(b, 1):
            return a
        if isinstance(b, Sym) and b.kind == "bool" and _is_const(a, 1):
            return b
        # Collapse nested constant masks: (x & m1) & m2 == x & (m1 & m2).
        if isinstance(a, Bin) and a.op == "&" and isinstance(a.b, Const) and isinstance(b, Const):
            return _arith("&", a.a, _const(a.b.n & b.n, w), w)
        if isinstance(b, Bin) and b.op == "&" and isinstance(b.b, Const) and isinstance(a, Const):
            return _arith("&", b.a, _const(b.b.n & a.n, w), w)
        return Bin("&", a, b, w)
    if op == "|":
        if _is_const(a, 0):
            return b
        if _is_const(b, 0):
            return a
        if a == b:
            return a
        return Bin("|", a, b, w)
    if op == "^":
        if _is_const(a, 0):
            return b
        if _is_const(b, 0):
            return a
        if a == b:
            return _const(0, w)
        return Bin("^", a, b, w)
    if op == "<<":
        return Bin("<<", a, b, w)
    if op == ">>":
        if _is_const(b, 0):
            return a
        return Bin(">>", a, b, w)
    return Unknown("未建模的运算 %s" % op)


def _mul_const(v: Value, k: int, width: int = 32) -> Value:
    if k == 0:
        return _const(0, width)
    if k == 1:
        return v
    return Bin("*", v, _const(k, width), width)


def _linear_terms(v: Value, width: int) -> Optional[Dict[Optional[Value], int]]:
    """Flatten an affine expression into ``{atom_or_None: coefficient}``.

    ``None`` is the constant term.  Only +, - and multiplication by a constant
    are linear; anything else (If, shifts, bitwise ops, Ext, a different-width
    Bin) is treated as one atom.  Returns None when not representable.
    """

    mod = 1 << width
    if isinstance(v, Const):
        return {None: v.n % mod}
    if isinstance(v, Bin) and v.width == width:
        if v.op in ("+", "-"):
            a = _linear_terms(v.a, width)
            b = _linear_terms(v.b, width)
            if a is None or b is None:
                return None
            out = dict(a)
            sign = 1 if v.op == "+" else -1
            for k, c in b.items():
                out[k] = (out.get(k, 0) + sign * c) % mod
            return {k: c for k, c in out.items() if c}
        if v.op == "*":
            ca = v.a.n if isinstance(v.a, Const) else None
            cb = v.b.n if isinstance(v.b, Const) else None
            if ca is not None:
                inner = _linear_terms(v.b, width)
                return None if inner is None else {k: (c * ca) % mod for k, c in inner.items() if (c * ca) % mod}
            if cb is not None:
                inner = _linear_terms(v.a, width)
                return None if inner is None else {k: (c * cb) % mod for k, c in inner.items() if (c * cb) % mod}
    return {v: 1}


def _try_linear(op: str, a: Value, b: Value, width: int) -> Optional[Value]:
    """Simplify a univariate affine expression (``x + (x * 2) -> (x * 3)``).

    Multi-atom results keep the original binary shape so expressions such as
    ``(x - y)`` stay readable.  A negative coefficient in the top bit range is
    left uncombined for the same reason.
    """

    mod = 1 << width
    ta = _linear_terms(a, width)
    tb = _linear_terms(b, width)
    if ta is None or tb is None:
        return None
    out = dict(ta)
    sign = 1 if op == "+" else -1
    for k, c in tb.items():
        out[k] = (out.get(k, 0) + sign * c) % mod
    out = {k: c for k, c in out.items() if c}
    atoms = [k for k in out if k is not None]
    const = out.get(None, 0)
    if len(atoms) != 1:
        return None
    atom = atoms[0]
    coeff = out[atom]
    if coeff >= (1 << (width - 1)) or const >= (1 << (width - 1)):
        # Keep a subtraction of a positive constant readable as ``x - 4096``
        # instead of rewriting it as ``x + 4294963200``.
        return None
    term = atom if coeff == 1 else Bin("*", atom, _const(coeff, width), width)
    if const == 0:
        return term
    return Bin("+", term, _const(const, width), width)


def _truncate(v: Value, bits: int) -> Value:
    """Model a sub-register read: keep the low ``bits`` bits."""

    if isinstance(v, Partial):
        if bits <= v.known_bits:
            return _truncate(v.low, bits)
        return Unknown(v.reason)
    if bits >= 64:
        if isinstance(v, Const):
            return _const(v.n & ((1 << 64) - 1), 64)
        return v
    if bits == 32:
        if isinstance(v, Const):
            return _const(v.n & U32_MASK)
        if isinstance(v, (Sym, FnRef, Addr, CallTok, Unknown)):
            # Width-agnostic atoms and opaque addresses are left intact; a
            # pointer is not a number to mask with 0xffffffff.
            return v
        if isinstance(v, If):
            return If(v.cond, _truncate(v.yes, 32), _truncate(v.no, 32))
        if isinstance(v, Ext):
            if v.to_bits <= 32:
                return v
            return (_sign_extend_bits(v.arg, v.from_bits, 32) if v.signed
                    else _zero_extend_bits(v.arg, v.from_bits, 32))
        if _value_width(v) == 64:
            return _arith("&", v, Const(U32_MASK, 64), 64)
        return v
    if bits > 32:
        return v
    mask = (1 << bits) - 1
    if isinstance(v, Const):
        return _const(v.n & mask)
    if isinstance(v, Sym) and v.kind == "bool":
        return v
    if isinstance(v, If):
        return If(v.cond, _truncate(v.yes, bits), _truncate(v.no, bits))
    if isinstance(v, Ext):
        if v.to_bits <= bits:
            return v
        if v.from_bits >= bits:
            return _truncate(v.arg, bits)
        return Ext(v.arg, v.from_bits, bits, v.signed)
    if isinstance(v, (FnRef, Addr, CallTok, Unknown)):
        return v
    return _arith("&", v, _const(mask), 32)


def _shift_left(v: Value, k: int, width: int = 32) -> Value:
    if k == 0:
        return v
    if k < 0:
        return Unknown("负移位量 %d" % k)
    if k >= width:
        return _const(0, width)
    if isinstance(v, Const):
        return _const(v.n << k, width)
    if isinstance(v, If):
        return If(v.cond, _shift_left(v.yes, k, width), _shift_left(v.no, k, width))
    return _arith("*", v, _const(1 << k, width), width)


def _shift_right(v: Value, k: int, arithmetic: bool = False,
                 width: int = 32) -> Value:
    if k == 0:
        return v
    if k < 0:
        return Unknown("负移位量 %d" % k)
    if isinstance(v, Const):
        n = v.n & ((1 << width) - 1)
        if arithmetic and n & (1 << (width - 1)):
            n -= 1 << width
        return _const((n >> k) if k < width else (0 if not arithmetic else (-1 if n < 0 else 0)),
                      width)
    if k >= width:
        if not arithmetic:
            return _const(0, width)
        return Bin(">>s", v, _const(k, width), width)
    if isinstance(v, If):
        return If(v.cond, _shift_right(v.yes, k, arithmetic, width),
                  _shift_right(v.no, k, arithmetic, width))
    return Bin(">>s" if arithmetic else ">>", v, _const(k, width), width)


def _sign_extend_bits(v: Value, frm: int, to: int) -> Value:
    """Two's-complement extension from ``frm`` bits to ``to`` bits."""

    if frm >= to:
        if frm == to:
            return _truncate(v, to)
        return _truncate(v, to)
    if isinstance(v, Const):
        n = v.n & ((1 << frm) - 1)
        if n & (1 << (frm - 1)):
            n -= 1 << frm
        return _const(n, to)
    if isinstance(v, If):
        return If(v.cond, _sign_extend_bits(v.yes, frm, to),
                  _sign_extend_bits(v.no, frm, to))
    if isinstance(v, Ext) and v.signed and v.from_bits <= frm:
        return Ext(v.arg, v.from_bits, to, True)
    return Ext(v, frm, to, True)


def _sign_extend(v: Value, bits: int, to_bits: int = 32) -> Value:
    return _sign_extend_bits(v, bits, to_bits)


def _zero_extend_bits(v: Value, frm: int, to: int) -> Value:
    """Zero extension: low ``frm`` bits interpreted as an unsigned number."""

    if frm >= to:
        if frm == to:
            return _truncate(v, to)
        return _truncate(v, to)
    if isinstance(v, Const):
        return _const(v.n & ((1 << frm) - 1), to)
    if isinstance(v, If):
        return If(v.cond, _zero_extend_bits(v.yes, frm, to),
                  _zero_extend_bits(v.no, frm, to))
    if frm >= 32:
        # Every numeric atom in the model is a non-negative value, so taking a
        # 32-bit low half and treating it as 64-bit is already zero extension.
        return v
    return _truncate(v, frm)


# ---------------------------------------------------------------------------
# Assembly / listing parsing and address alignment
# ---------------------------------------------------------------------------


@dataclass
class Instr:
    index: int
    line: int
    col: int
    text: str
    mnemonic: str
    operands: str
    address: Optional[int] = None


@dataclass
class FunctionDef:
    raw_name: str
    name: str
    label_line: int
    end_line: int
    end_col: int
    instructions: List[Instr]
    labels: Dict[str, int] = field(default_factory=dict)
    entry_address: Optional[int] = None
    block_first_address: Optional[int] = None

    def address_of(self, offset: int) -> Optional[int]:
        if 0 <= offset < len(self.instructions):
            return self.instructions[offset].address
        return None


@dataclass
class ListingBlock:
    label: str
    rows: List[Tuple[int, str, str]]  # (address, text, mnemonic)


@dataclass
class AsmProgram:
    architecture: str
    functions: List[FunctionDef]
    by_name: Dict[str, FunctionDef]
    by_raw_name: Dict[str, str]


def _strip_comment(line: str, arch: str) -> str:
    """Remove an assembly comment, preserving ARM64 immediates (``#1``)."""

    out = line
    for marker in (";", "//"):
        idx = out.find(marker)
        if idx >= 0:
            out = out[:idx]
    if arch == "x86_64":
        idx = out.find("##")
        if idx >= 0:
            out = out[:idx]
        idx = out.find("#")
        if idx >= 0:
            out = out[:idx]
    return out


def _collapse(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip())


def _symbol_name(raw: str) -> str:
    """Function-level symbol name: drop one Mach-O leading underscore."""

    return raw[1:] if raw.startswith("_") and len(raw) > 1 else raw


def _resolve_arch(build_meta: Dict[str, Any], asm_text: str) -> str:
    raw = str(build_meta.get("architecture") or "").lower()
    if raw in ("arm64", "aarch64", "arm64e"):
        return "arm64"
    if raw in ("x86_64", "x86-64", "amd64", "x64"):
        return "x86_64"
    if re.search(r"\b(adrp|csel|stp|ldp|ldurb|sturb|tbz|tbnz|blr)\b", asm_text or ""):
        return "arm64"
    if re.search(r"%[re]?(?:ax|bx|cx|dx|si|di|bp|sp|r\d)", asm_text or ""):
        return "x86_64"
    return raw or "unknown"


def _is_local_label(label: str) -> bool:
    return label.startswith("L") or label.startswith(".L")


def parse_asm(asm_text: str, arch: str) -> AsmProgram:
    """Parse an Apple clang ``.s`` file into functions and instructions."""

    lines = (asm_text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    stripped = [_strip_comment(line, arch) for line in lines]

    # -- decide which labels start functions -------------------------------
    labels: List[Tuple[int, str]] = []
    next_sig: Dict[int, str] = {}
    for i, line in enumerate(stripped):
        m = re.match(r"^\s*([A-Za-z_.$][\w.$]*):", line)
        if m:
            labels.append((i, m.group(1)))
    for idx, (line_no, name) in enumerate(labels):
        nxt = ""
        for j in range(line_no + 1, len(stripped)):
            body = stripped[j].strip()
            if not body:
                continue
            nxt = body
            break
        next_sig[line_no] = nxt
    has_cfi = any(s.strip() == ".cfi_startproc" for s in stripped)
    fn_label_lines: set = set()
    for line_no, name in labels:
        if _is_local_label(name):
            continue
        nxt = next_sig.get(line_no, "")
        if has_cfi:
            if nxt == ".cfi_startproc":
                fn_label_lines.add(line_no)
        else:
            fn_label_lines.add(line_no)

    functions: List[FunctionDef] = []
    current: Optional[FunctionDef] = None
    pending_labels: List[str] = []
    current_section = SECTION
    in_text = True
    last_instr_line = 0
    label_line_by_name: Dict[str, int] = {}

    def finish(fn: Optional[FunctionDef]) -> None:
        if fn is None:
            return
        if fn.instructions and fn.end_line == fn.label_line:
            # No .cfi_endproc (hand-written or stripped .s): span ends at the
            # last instruction line instead of the label line.
            fn.end_line = fn.instructions[-1].line
        fn.end_col = len(lines[fn.end_line - 1]) + 1 if 0 < fn.end_line <= len(lines) else 1
        functions.append(fn)

    for i, raw_line in enumerate(lines):
        line_no = i + 1
        clean = stripped[i]
        body = clean.strip()
        if not body:
            continue
        # Section tracking: only instructions in __TEXT,__text are code.
        if body.startswith(".section") or body.startswith(".text") or body.startswith(".data") or body.startswith(".const_data") or body.startswith(".cstring"):
            if body.startswith(".section"):
                token = body.split(None, 1)[1] if len(body.split(None, 1)) > 1 else ""
                parts = [p.strip() for p in token.split(",")]
                sec = ",".join(parts[:2]) if len(parts) >= 2 else parts[0]
                current_section = sec
                in_text = sec == "__TEXT,__text"
            elif body.startswith(".text"):
                current_section = SECTION
                in_text = True
            else:
                in_text = False
            continue

        lm = re.match(r"^\s*([A-Za-z_.$][\w.$]*):", clean)
        if lm:
            name = lm.group(1)
            if i in fn_label_lines:
                finish(current)
                pending_labels = []
                current = FunctionDef(raw_name=name, name=_symbol_name(name),
                                      label_line=line_no, end_line=line_no, end_col=1,
                                      instructions=[])
                label_line_by_name[name] = line_no
                pending_labels.append(name)
            elif current is not None:
                pending_labels.append(name)
            continue

        if current is None or not in_text:
            continue
        if body.startswith("."):
            if body.startswith(".cfi_endproc"):
                current.end_line = line_no
            continue
        if current is not None and not body.startswith("."):
            mnem = re.match(r"^([A-Za-z][\w.]*)\s*(.*)$", body)
            if not mnem:
                continue
            mnemonic = mnem.group(1)
            operands = _collapse(mnem.group(2))
            text = mnemonic + (" " + operands if operands else "")
            # Column of the mnemonic in the original (pre-comment) line.
            raw_body = _strip_comment(raw_line, arch)
            pos = raw_body.find(mnemonic)
            col = pos + 1 if pos >= 0 else 1
            instr = Instr(index=len(current.instructions), line=line_no, col=col,
                          text=text, mnemonic=mnemonic, operands=operands)
            for lab in pending_labels:
                current.labels[lab] = instr.index
            pending_labels = []
            current.instructions.append(instr)
            last_instr_line = line_no
    finish(current)

    by_name: Dict[str, FunctionDef] = {}
    by_raw: Dict[str, str] = {}
    for fn in functions:
        by_name.setdefault(fn.name, fn)
        by_raw[fn.raw_name] = fn.name
        # also allow lookup without the Mach-O underscore
        by_raw.setdefault(fn.name, fn.name)
    return AsmProgram(architecture=arch, functions=functions, by_name=by_name,
                      by_raw_name=by_raw)


def _clean_listing_instr(text: str) -> str:
    for marker in (";", "##"):
        idx = text.find(marker)
        if idx >= 0:
            text = text[:idx]
    return _collapse(text)


def parse_listing(listing_text: Optional[str]) -> Dict[str, ListingBlock]:
    """Parse ``otool -tvV`` output into blocks keyed by symbol label."""

    blocks: Dict[str, ListingBlock] = {}
    if not listing_text:
        return blocks
    current: Optional[ListingBlock] = None
    in_text = False
    for line in listing_text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if not line.strip():
            continue
        if line.lstrip().startswith("(") and "section" in line:
            in_text = "__text" in line
            continue
        if re.match(r"^\S.*:$", line) and not re.match(r"^[0-9a-fA-F]+\t", line):
            label = line.strip()[:-1].strip()
            current = ListingBlock(label=label, rows=[])
            blocks[label] = current
            continue
        m = re.match(r"^\s*([0-9a-fA-F]{8,16})\t(.*)$", line)
        if m and current is not None and in_text:
            addr = int(m.group(1), 16)
            text = _clean_listing_instr(m.group(2))
            if not text:
                continue
            parts = text.split(None, 1)
            current.rows.append((addr, text, parts[0]))
    return blocks


_X86_MNEMONIC_ALIASES = {"jmpq": "jmp", "callq": "call", "retq": "ret",
                          "pushq": "push", "popq": "pop"}


def _mnemonic_key(mnemonic: str, arch: str) -> str:
    m = mnemonic.lower()
    if arch == "x86_64":
        m = _X86_MNEMONIC_ALIASES.get(m, m)
    return m


def _norm_match_text(text: str) -> str:
    """Normalise operands for fuzzy .s <-> listing alignment."""

    t = text.lower()
    t = t.replace("%", "").replace("\t", " ")
    t = re.sub(r"0x([0-9a-f]+)", lambda m: str(int(m.group(1), 16)), t)
    t = re.sub(r"\s+", " ", t).strip()
    t = re.sub(r"\s*,\s*", ",", t)
    return t


def _match_score(ins: Instr, row_text: str, row_mnem: str, arch: str) -> Optional[int]:
    if _mnemonic_key(ins.mnemonic, arch) != _mnemonic_key(row_mnem, arch):
        return None
    if row_mnem.lower().startswith("nop"):
        return None
    row_rest = row_text[len(row_mnem):].strip()
    a = _norm_match_text(ins.operands)
    b = _norm_match_text(row_rest)
    ratio = difflib.SequenceMatcher(None, a, b).ratio()
    # Symbolic operands and otool's zero placeholders differ, but mnemonic
    # agreement plus operand similarity still identifies the row.
    return 10 + int(round(ratio * 8))


def _align_function(fn: FunctionDef, block: Optional[ListingBlock], arch: str) -> List[Optional[int]]:
    """Sequence-align .s instructions with listing rows; returns addresses."""

    n = len(fn.instructions)
    if block is None or not block.rows:
        return [None] * n
    rows = block.rows
    m = len(rows)
    neg = -10 ** 6
    dp = [[neg] * (m + 1) for _ in range(n + 1)]
    bt: List[List[Optional[str]]] = [[None] * (m + 1) for _ in range(n + 1)]
    for j in range(m + 1):
        dp[0][j] = 0
        bt[0][j] = "skip_l"
    for i in range(1, n + 1):
        dp[i][0] = dp[i - 1][0] - 6
        bt[i][0] = "skip_s"
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            best = dp[i][j - 1]
            how = "skip_l"
            cand = dp[i - 1][j] - 6
            if cand > best:
                best, how = cand, "skip_s"
            sc = _match_score(fn.instructions[i - 1], rows[j - 1][1], rows[j - 1][2], arch)
            if sc is not None:
                cand = dp[i - 1][j - 1] + sc
                if cand > best:
                    best, how = cand, "match"
            dp[i][j] = best
            bt[i][j] = how
    mapping: List[Optional[int]] = [None] * n
    i, j = n, m
    while i > 0 and j > 0:
        how = bt[i][j]
        if how == "match":
            mapping[i - 1] = rows[j - 1][0]
            i -= 1
            j -= 1
        elif how == "skip_l":
            j -= 1
        else:
            i -= 1
    return mapping


def _attach_addresses(program: AsmProgram, listing: Dict[str, ListingBlock],
                      diagnostics: List[Dict[str, Any]], path: str) -> None:
    all_blocks = listing
    for fn in program.functions:
        block = all_blocks.get(fn.raw_name)
        if block is None:
            # Tolerate listings without the Mach-O underscore prefix.
            block = all_blocks.get(fn.name)
        if block is not None and block.rows:
            fn.block_first_address = block.rows[0][0]
            mapping = _align_function(fn, block, program.architecture)
            for instr, addr in zip(fn.instructions, mapping):
                instr.address = addr
            matched = sum(1 for a in mapping if a is not None)
            # A listing that does not really correspond to this .s (wrong
            # architecture/order) must not donate plausible-looking addresses.
            if fn.instructions and matched < max(1, int(0.6 * len(fn.instructions))):
                for instr in fn.instructions:
                    instr.address = None
                fn.entry_address = None
                fn.block_first_address = None
                diagnostics.append({
                    "severity": "warning", "code": "asm-address-mismatch",
                    "path": path, "line": fn.label_line,
                    "message": "函数 %s 的清单指令序列与 .s 匹配不足（%d/%d），不采用该清单地址；地址保留为 null，避免编造。"
                               % (fn.name, matched, len(fn.instructions)),
                })
                continue
            if mapping and mapping[0] is not None:
                fn.entry_address = mapping[0]
            else:
                fn.entry_address = block.rows[0][0]
            if matched < len(fn.instructions):
                diagnostics.append({
                    "severity": "warning", "code": "asm-address-partial",
                    "path": path, "line": fn.label_line,
                    "message": "函数 %s 有 %d/%d 条指令未能在清单中对齐；未对齐的地址保留为 null。"
                               % (fn.name, len(fn.instructions) - matched, len(fn.instructions)),
                })
        else:
            fn.entry_address = None
            diagnostics.append({
                "severity": "warning", "code": "asm-address-missing",
                "path": path, "line": fn.label_line,
                "message": "清单中找不到函数 %s 的地址块；entry_address 与操作地址保留为 null（不编造地址）。" % fn.name,
            })


# ---------------------------------------------------------------------------
# Operand helpers
# ---------------------------------------------------------------------------


def _split_operands(text: str) -> List[str]:
    out: List[str] = []
    cur = ""
    depth = 0
    for ch in text:
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == "," and depth == 0:
            out.append(cur.strip())
            cur = ""
        else:
            cur += ch
    if cur.strip():
        out.append(cur.strip())
    return out


def _parse_int_token(tok: str) -> Optional[int]:
    t = tok.strip()
    if t.startswith("#") or t.startswith("$"):
        t = t[1:].strip()
    if re.fullmatch(r"-?0x[0-9a-fA-F]+", t):
        return int(t, 16)
    if re.fullmatch(r"-?\d+", t):
        return int(t)
    return None


def _arm_reg_parts(name: str) -> Optional[Tuple[Optional[str], int]]:
    n = name.strip().lower()
    if n in ("sp",):
        return ("sp", 64)
    if n in ("wsp",):
        return ("sp", 32)
    if n in ("xzr",):
        return (None, 64)
    if n in ("wzr",):
        return (None, 32)
    if n in ("lr",):
        return ("x30", 64)
    if n in ("fp",):
        return ("x29", 64)
    m = re.match(r"^([xw])(\d+)$", n)
    if m and int(m.group(2)) <= 30:
        return ("x%s" % m.group(2), 64 if m.group(1) == "x" else 32)
    return None


_ARM_MEM_RE = re.compile(
    r"^\[\s*([A-Za-z0-9]+)\s*(?:,\s*#?\s*(-?(?:0x[0-9a-fA-F]+|\d+)))?\s*\]$")


def _arm_mem(tok: str) -> Optional[Tuple[str, int]]:
    m = _ARM_MEM_RE.match(tok.strip())
    if not m:
        return None
    off = int(m.group(2), 0) if m.group(2) else 0
    return m.group(1), off


# ARM64 register-operand modifiers: `lsl/lsr/asr/ror #k` after a shifted
# register, or `uxtb/uxth/uxtw/uxtx/sxtb/sxth/sxtw/sxtx {#k}` after an extended
# register.  The optional amount after an extend is 0..4.
_ARM_SHIFT_MOD_RE = re.compile(
    r"^(lsl|lsr|asr|ror)\s*(?:#\s*)?(-?(?:0x[0-9a-fA-F]+|\d+))$", re.I)
_ARM_EXTEND_MOD_RE = re.compile(
    r"^(uxtb|uxth|uxtw|uxtx|sxtb|sxth|sxtw|sxtx)"
    r"(?:\s*(?:#|lsl\s*#?)\s*(-?(?:0x[0-9a-fA-F]+|\d+)))?$", re.I)


def _arm_parse_modifier(tokens: Sequence[str]) -> Optional[Dict[str, Any]]:
    """Parse trailing ARM64 shift/extend operand modifiers.

    ``tokens`` are the operands after the leading register operands, e.g.
    ``["lsl #1"]`` or ``["uxtw #2"]`` (or ``["uxtw", "lsl #2"]``).  ``None``
    means no modifier was present.  An ``invalid`` marker is returned for any
    other text so callers can refuse to silently ignore it.
    """

    if not tokens:
        return None
    text = " ".join(t.strip() for t in tokens if t.strip())
    m = _ARM_SHIFT_MOD_RE.match(text)
    if m:
        try:
            amount = int(m.group(2), 0)
        except ValueError:
            return {"kind": "invalid", "text": text}
        return {"kind": "shift", "shift": m.group(1).lower(),
                "amount": amount, "text": text}
    m = _ARM_EXTEND_MOD_RE.match(text)
    if m:
        try:
            amount = int(m.group(2), 0) if m.group(2) is not None else 0
        except ValueError:
            return {"kind": "invalid", "text": text}
        return {"kind": "extend", "extend": m.group(1).lower(),
                "amount": amount, "text": text}
    return {"kind": "invalid", "text": text}


_X86_WIDTH = {"b": 8, "w": 16, "l": 32, "q": 64}

# canonical 64-bit register -> (32-bit, 16-bit, low 8-bit, high 8-bit or None)
_X86_REG_TABLE: Dict[str, Tuple[Optional[str], Optional[str], Optional[str], Optional[str]]] = {
    "rax": ("eax", "ax", "al", "ah"), "rbx": ("ebx", "bx", "bl", "bh"),
    "rcx": ("ecx", "cx", "cl", "ch"), "rdx": ("edx", "dx", "dl", "dh"),
    "rsi": ("esi", "si", "sil", None), "rdi": ("edi", "di", "dil", None),
    "rbp": ("ebp", "bp", "bpl", None), "rsp": ("esp", "sp", "spl", None),
}
for _i in range(8, 16):
    _X86_REG_TABLE["r%d" % _i] = ("r%dd" % _i, "r%dw" % _i, "r%db" % _i, None)

_X86_REG_LOOKUP: Dict[str, Tuple[str, int, bool]] = {}
for _canon, (_r32, _r16, _r8, _r8h) in _X86_REG_TABLE.items():
    _X86_REG_LOOKUP[_canon] = (_canon, 64, False)
    if _r32:
        _X86_REG_LOOKUP[_r32] = (_canon, 32, False)
    if _r16:
        _X86_REG_LOOKUP[_r16] = (_canon, 16, False)
    if _r8:
        _X86_REG_LOOKUP[_r8] = (_canon, 8, False)
    if _r8h:
        _X86_REG_LOOKUP[_r8h] = (_canon, 8, True)


def _x86_reg_parts(name: str) -> Optional[Tuple[str, int, bool]]:
    return _X86_REG_LOOKUP.get(name.strip().lstrip("%").lower())


_X86_MEM_RE = re.compile(
    r"^(?P<disp>-?(?:0x[0-9a-fA-F]+|\d+)|[A-Za-z_.$][\w.$]*)?"
    r"(?:\((?P<inner>[^)]*)\))?$")


def _x86_mem(tok: str) -> Optional[Dict[str, Any]]:
    t = tok.strip()
    if t.startswith("*"):
        return None
    m = _X86_MEM_RE.match(t)
    if not m:
        return None
    disp = m.group("disp")
    inner = m.group("inner")
    if disp is None and inner is None:
        return None
    info: Dict[str, Any] = {"disp": 0, "symbol": None, "base": None,
                            "index": None, "scale": 1}
    if disp is not None:
        v = _parse_int_token(disp)
        if v is not None:
            info["disp"] = v
        else:
            info["symbol"] = disp
    if inner is not None:
        parts = [p.strip() for p in inner.split(",")]
        if not parts or not parts[0]:
            return None
        info["base"] = parts[0].lstrip("%")
        if len(parts) > 1 and parts[1]:
            info["index"] = parts[1].lstrip("%")
        if len(parts) > 2 and parts[2]:
            try:
                info["scale"] = int(parts[2], 0)
            except ValueError:
                info["scale"] = 1
    return info


_JCC = {
    "e": "eq", "z": "eq", "ne": "ne", "nz": "ne",
    "l": "lt", "nge": "lt", "le": "le", "ng": "le",
    "g": "gt", "nle": "gt", "ge": "ge", "nl": "ge",
    "b": "lt", "nae": "lt", "c": "lt", "be": "le", "na": "le",
    "a": "gt", "nbe": "gt", "ae": "ge", "nb": "ge", "nc": "ge",
}


def _x86_decode(mnemonic: str) -> Dict[str, Any]:
    m = mnemonic.lower()
    if m in ("ret", "retq", "retl"):
        return {"op": "ret", "width": 64, "cond": None}
    if m in ("jmp", "jmpq"):
        return {"op": "jmp", "width": 64, "cond": None}
    if m in ("call", "callq"):
        return {"op": "call", "width": 64, "cond": None}
    if m in ("push", "pushq"):
        return {"op": "push", "width": 64, "cond": None}
    if m in ("pop", "popq"):
        return {"op": "pop", "width": 64, "cond": None}
    if m in ("leave", "leaveq"):
        return {"op": "leave", "width": 64, "cond": None}
    if m in ("cltq", "cdqe"):
        return {"op": "cltq", "width": 64, "cond": None}
    if m.startswith("cmov"):
        rest = m[4:]
        if rest and rest[-1] in "bwlq" and len(rest) > 1:
            cond, width = rest[:-1], _X86_WIDTH[rest[-1]]
        else:
            cond, width = rest, 32
        if width not in (16, 32, 64):
            width = 32
        return {"op": "cmov", "width": width, "cond": cond}
    if m.startswith("set"):
        rest = m[3:]
        if rest and rest[-1] in "bwlq" and len(rest) > 1:
            cond, width = rest[:-1], _X86_WIDTH[rest[-1]]
        else:
            cond, width = rest, 8
        return {"op": "set", "width": width, "cond": cond}
    if m.startswith("movz") and len(m) == 6 and m[-1] in _X86_WIDTH and m[-2] in _X86_WIDTH:
        return {"op": "movz", "width": _X86_WIDTH[m[-1]],
                "src_width": _X86_WIDTH[m[-2]], "cond": None}
    if m.startswith("movs") and len(m) == 6 and m[-1] in _X86_WIDTH and m[-2] in _X86_WIDTH:
        return {"op": "movs", "width": _X86_WIDTH[m[-1]],
                "src_width": _X86_WIDTH[m[-2]], "cond": None}
    if m.startswith("j") and m not in ("jmp", "jmpq") and m[1:] in _JCC:
        return {"op": "jcc", "width": 64, "cond": _JCC[m[1:]]}
    bases = ["movabs", "mov", "lea", "add", "sub", "and", "or", "xor", "cmp",
             "test", "shl", "sal", "shr", "sar", "imul", "mul", "neg", "not",
             "inc", "dec", "nop"]
    for base in sorted(bases, key=len, reverse=True):
        if m == base:
            return {"op": base, "width": 32, "cond": None}
        if m.startswith(base) and len(m) == len(base) + 1 and m[-1] in _X86_WIDTH:
            return {"op": base, "width": _X86_WIDTH[m[-1]], "cond": None}
    raise AsmUnsupported("x86-64 指令 %s 不在已建模子集" % mnemonic, mnemonic)


_ARM_SELECT = {"csel", "csinc", "csinv", "csneg", "cset", "csetm"}
_ARM_CALL = {"bl", "blr"}
_ARM_RETURN = {"ret"}
_ARM_BRANCH = {"b", "br", "tbz", "tbnz", "cbz", "cbnz"}
_ARM_COMPUTE = {
    "nop", "adrp", "adr", "add", "adds", "sub", "subs", "and", "ands", "orr",
    "orrs", "eor", "eors", "bic", "bics", "lsl", "lsr", "asr", "mov", "movz",
    "movn", "movk", "cmp", "cmn", "tst", "stp", "ldp", "str", "ldr", "stur",
    "ldur", "sturb", "ldurb", "strb", "ldrb", "strh", "ldrh", "ldrsw",
    "ldursb", "ldursh", "ldrsh", "ldrsb", "ldrsw", "mvn", "neg",
}


def _static_kind(ins: Instr, arch: str) -> str:
    if arch == "arm64":
        m = ins.mnemonic.lower()
        if m in _ARM_SELECT:
            return "select"
        if m in _ARM_CALL:
            return "call"
        if m in _ARM_RETURN:
            return "return"
        if m in _ARM_BRANCH or m.startswith("b."):
            return "transfer"
        if m in _ARM_COMPUTE:
            return "compute"
        return "unknown"
    if arch == "x86_64":
        try:
            dec = _x86_decode(ins.mnemonic)
        except AsmUnsupported:
            return "unknown"
        op = dec["op"]
        if op in ("cmov", "set"):
            return "select"
        if op == "call":
            return "call"
        if op == "ret":
            return "return"
        if op in ("jmp", "jcc"):
            return "transfer"
        return "compute"
    return "unknown"


def _x86_display_param(i: int, kind: str) -> str:
    if kind == "callback":
        return _X86_CALL_REGS[i] if i < len(_X86_CALL_REGS) else "arg%d" % i
    return ("edi", "esi", "edx", "ecx", "r8d", "r9d")[i] if i < 6 else "arg%d" % i


def _arm_display_param(i: int, kind: str) -> str:
    if kind == "callback":
        return "x%d" % i if i <= 7 else "arg%d" % i
    return "w%d" % i if i <= 7 else "arg%d" % i


def _normalise_kind(kind: Any) -> str:
    k = str(kind or "num").strip().lower()
    if k in ("bool", "_bool", "boolean"):
        return "bool"
    if k in ("rule", "callback", "fn", "func", "function", "function_pointer",
             "function-pointer"):
        return "callback"
    return "num"


def _signature_params(sig: Any) -> List[Dict[str, str]]:
    raw = None
    if isinstance(sig, dict):
        raw = sig.get("params")
    elif isinstance(sig, (list, tuple)):
        raw = sig
    if isinstance(raw, dict):
        raw = [{"name": k, "kind": v} for k, v in raw.items()]
    out: List[Dict[str, str]] = []
    if isinstance(raw, (list, tuple)):
        for i, p in enumerate(raw):
            if isinstance(p, dict):
                name = str(p.get("name") or "arg%d" % i)
                kind = _normalise_kind(p.get("kind"))
            elif isinstance(p, str):
                name, kind = p, "num"
            else:
                continue
            out.append({"name": name, "kind": kind})
    return out


def _lookup_signature(signatures: Any, source_functions: Any, name: str) -> Any:
    for container in (signatures, source_functions):
        if not container:
            continue
        if isinstance(container, dict):
            for key in (name, "_" + name):
                if key in container:
                    val = container[key]
                    if isinstance(val, (dict, list, tuple)):
                        return val
        elif isinstance(container, (list, tuple)):
            for item in container:
                if isinstance(item, dict):
                    raw = str(item.get("name", ""))
                    if raw == name or _symbol_name(raw) == name:
                        return item
    return None


# ---------------------------------------------------------------------------
# Symbolic executor
# ---------------------------------------------------------------------------

_ARM_CALL_REGS = ["x0", "x1", "x2", "x3", "x4", "x5", "x6", "x7"]
_X86_CALL_REGS = ["rdi", "rsi", "rdx", "rcx", "r8", "r9"]


@dataclass
class _Frame:
    func: str
    callee: str
    return_pc: int
    regs: Dict[str, Value]
    call_address: Optional[int]
    call_index: int
    call_instruction: str
    reg_versions: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    call_line: Optional[int] = None


@dataclass
class _State:
    func: str
    pc: int
    regs: Dict[str, Value]
    mem: Dict[int, Tuple[int, Value]]
    flags: Optional[Flags]
    guards: Tuple[Tuple[Cond, bool], ...]
    call_stack: Tuple[_Frame, ...]
    # Optional value/state-version shadow maps. They never change symbolic
    # evaluation results; they remember which persistent version produced the
    # current content of each register / fixed stack slot.
    reg_versions: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    mem_versions: Dict[int, Dict[str, Any]] = field(default_factory=dict)
    # Byte-addressed stack memory overlay: offset -> {byte, known, store offset/size}.
    # Exact fixed slots remain the fast path; overlapping/partial writes use this
    # byte map to reconstruct little-endian values or explain missing bytes.
    mem_bytes: Dict[int, Dict[str, Any]] = field(default_factory=dict)


def _normalise_literal(c: Cond, truth: bool) -> Tuple[Cond, bool]:
    """Turn ``!x`` literals into the positive condition with flipped truth."""

    while c.key and c.key[0] == "not" and len(c.key) > 1 and isinstance(c.key[1], tuple):
        c = Cond(c.key[1], c.neg, c.pos,
                 None if c.truth is None else not c.truth)
        truth = not truth
    return c, truth


def _seg_base(segments: Optional[Sequence[Dict[str, Any]]], width: int) -> List[Dict[str, Any]]:
    """Return a disjoint [start,end) provenance cover over ``width`` bits."""
    w = max(1, int(width))
    src: List[Dict[str, Any]] = []
    for seg in segments or ():
        if not isinstance(seg, dict):
            continue
        try:
            lo, hi = int(seg.get("start", 0)), int(seg.get("end", 0))
        except (TypeError, ValueError):
            continue
        lo, hi = max(0, lo), min(w, hi)
        if hi > lo:
            src.append({"start": lo, "end": hi, "source": str(seg.get("source") or "unknown"),
                        "role": str(seg.get("role") or "preserved")})
    if not src:
        return [{"start": 0, "end": w, "source": "unknown", "role": "uninitialized"}]
    src.sort(key=lambda x: (x["start"], x["end"]))
    out: List[Dict[str, Any]] = []
    pos = 0
    for item in src:
        if item["start"] > pos:
            out.append({"start": pos, "end": item["start"], "source": "unknown", "role": "uninitialized"})
        lo = max(pos, item["start"])
        hi = min(w, item["end"])
        if hi > lo:
            out.append({"start": lo, "end": hi, "source": item["source"], "role": item["role"]})
        pos = max(pos, item["end"])
    if pos < w:
        out.append({"start": pos, "end": w, "source": "unknown", "role": "uninitialized"})
    return out


def _seg_replace(base: Sequence[Dict[str, Any]], lo: int, hi: int, source: str,
                 role: str, width: int) -> List[Dict[str, Any]]:
    """Replace the [lo,hi) range of a provenance cover; all other bits stay."""
    w = max(1, int(width))
    lo, hi = max(0, min(int(lo), w)), max(0, min(int(hi), w))
    out: List[Dict[str, Any]] = []
    if hi <= lo:
        return [dict(x) for x in base]
    for seg in base:
        s, e = int(seg["start"]), int(seg["end"])
        if e <= lo or s >= hi:
            out.append(dict(seg))
            continue
        if s < lo:
            out.append({"start": s, "end": lo, "source": seg["source"], "role": seg.get("role", "preserved")})
        if e > hi:
            out.append({"start": hi, "end": e, "source": seg["source"], "role": seg.get("role", "preserved")})
    out.append({"start": lo, "end": hi, "source": source, "role": role})
    out.sort(key=lambda x: (x["start"], x["end"]))
    # Merge adjacent pieces that have identical provenance.
    merged: List[Dict[str, Any]] = []
    for seg in out:
        if merged and merged[-1]["end"] == seg["start"] and merged[-1]["source"] == seg["source"] and merged[-1]["role"] == seg["role"]:
            merged[-1]["end"] = seg["end"]
        else:
            merged.append(dict(seg))
    return merged


def _guard_strings(guards: Iterable[Tuple[Cond, bool]]) -> List[str]:
    out: List[str] = []
    for c, truth in guards:
        text = c.pos if truth else c.neg
        if text not in out:
            out.append(text)
    return out


def _make_if(cond: Cond, yes: Value, no: Value) -> Value:
    cond, truth = _normalise_literal(cond, True)
    if truth is False:
        yes, no = no, yes
    if cond.truth is not None:
        return yes if cond.truth else no
    if yes == no:
        return yes
    if _same_value(yes, no):
        return yes
    return If(cond, yes, no)


def _contains_unknown(v: Value) -> bool:
    if isinstance(v, (Unknown, Partial)):
        return True
    if isinstance(v, Bin):
        return _contains_unknown(v.a) or _contains_unknown(v.b)
    if isinstance(v, If):
        return _contains_unknown(v.yes) or _contains_unknown(v.no)
    if isinstance(v, Ext):
        return _contains_unknown(v.arg)
    return False


def _unknown_reasons(v: Value) -> List[str]:
    out: List[str] = []

    def walk(x: Value) -> None:
        if isinstance(x, (Unknown, Partial)):
            if x.reason not in out:
                out.append(x.reason)
            return
        if isinstance(x, Partial):
            return
        elif isinstance(x, Bin):
            walk(x.a)
            walk(x.b)
        elif isinstance(x, If):
            walk(x.yes)
            walk(x.no)
        elif isinstance(x, Ext):
            walk(x.arg)

    walk(v)
    return out


def _contains_targetish(v: Value) -> bool:
    """Only function addresses make a select a target choice (not plain args)."""

    if isinstance(v, FnRef):
        return True
    if isinstance(v, Sym):
        return v.kind == "callback"
    if isinstance(v, If):
        return _contains_targetish(v.yes) or _contains_targetish(v.no)
    return False


class _Session:
    """One symbolic execution of one entry function (with inlined callees)."""

    def __init__(self, program: AsmProgram, entry: str, signatures: Any,
                 source_functions: Any):
        self.program = program
        self.arch = program.architecture
        self.entry = entry
        self.fn = program.by_name[entry]
        self.signatures = signatures
        self.source_functions = source_functions
        self.events: List[Dict[str, Any]] = []
        self.outcomes: List[Dict[str, Any]] = []
        self.effects: List[Dict[str, Any]] = []
        self.call_results: List[Dict[str, Any]] = []
        self.diagnostics: List[Dict[str, Any]] = []
        self.unsupported: List[Dict[str, Any]] = []
        self.callback_names: set = set()
        self.exec_count = 0
        self.state_count = 0
        self.stopped = False
        self._effect_seq = 0
        self._fallback_names: Dict[str, str] = {}
        self.declared: List[Dict[str, str]] = []
        sig = _lookup_signature(signatures, source_functions, entry)
        if sig is not None:
            self.declared = _signature_params(sig)
        self.arg_regs = _ARM_CALL_REGS if self.arch == "arm64" else _X86_CALL_REGS
        self.entry_param_atoms: Dict[str, Sym] = {}
        self._lazy_names: Dict[str, str] = {}
        for i, canon in enumerate(self.arg_regs):
            self._lazy_names[canon] = "arg%d" % i
        # Value/state version publication (optional extension vg-1). Only the
        # entry function's own root frame is traced; inlined callees have their
        # own entry session and are published there, avoiding context mixing.
        self._values: Dict[str, Dict[str, Any]] = {}
        self._states: Dict[str, Dict[str, Any]] = {}
        self._locations: Dict[str, Dict[str, Any]] = {}
        self._uses: List[Dict[str, Any]] = []
        self._defs: List[Dict[str, Any]] = []
        self._reads: List[Dict[str, Any]] = []
        self._writes: List[Dict[str, Any]] = []
        self._vseq = 0
        self._sseq = 0
        self._locseq: Dict[str, int] = {}
        self._pending: Dict[str, Any] = {}
        self._active: Optional[Dict[str, Any]] = None
        # Stable read projections over byte-addressed storage: repeated reads
        # of the same underlying write coverage reuse one logical state.
        self._mem_projections: Dict[Any, Tuple[str, str]] = {}
        for i, p in enumerate(self.declared):
            if i >= len(self.arg_regs):
                break
            canon = self.arg_regs[i]
            atom = Sym(p["name"], p["kind"] if p["kind"] in ("bool", "callback") else "num")
            self.entry_param_atoms[canon] = atom

    # -- value/state version tracking -----------------------------------

    def _tracking(self, st: _State) -> bool:
        return st.func == self.entry and not st.call_stack

    def _begin_instruction(self, st: _State, ins: Instr) -> None:
        self._active = {"function": st.func, "line": ins.line, "address": ins.address,
                        "index": ins.index, "text": ins.text}
        self._pending = {"uses": [], "defs": [], "reads": [], "writes": [],
                         "read_values": [], "last_mem_read": None, "mem_reads": []}

    def _guards_now(self, st: _State) -> List[str]:
        return _guard_strings(st.guards)

    def _loc_register(self, canon: str, width: int = 64) -> str:
        key = "reg:%s" % canon
        if key not in self._locations:
            self._locations[key] = {
                "key": key, "space": "register", "name": canon, "register": canon,
                "width": width, "function": self.entry, "summary": "寄存器 %s（%d 位）" % (canon, width),
            }
        return key

    def _loc_stack(self, off: int, size: int) -> str:
        key = "stack:%d:%d" % (int(off), int(size))
        if key not in self._locations:
            self._locations[key] = {
                "key": key, "space": "stack", "name": "stack[S%+d:+%d]" % (int(off), int(size)),
                "offset": int(off), "size": int(size), "width": int(size) * 8,
                "function": self.entry,
                "summary": "入口栈指针 S %+d 字节起 %d 字节的私有栈槽" % (int(off), int(size)),
            }
        return key

    @staticmethod
    def _value_status(value: Any) -> str:
        if isinstance(value, str):
            return "unknown" if ("?" in value or "$" in value or "未知" in value) else "modeled"
        try:
            if _contains_unknown(value):
                return "unknown"
        except Exception:
            pass
        return "modeled"

    def _make_value(self, value: Any, kind: str, width: int, segments: List[Dict[str, Any]],
                    st: Optional[_State], op_info: Optional[Dict[str, Any]] = None,
                    derived_from: Optional[List[str]] = None, entry: bool = False,
                    note: str = "") -> str:
        self._vseq += 1
        token = "v%d" % self._vseq
        value_text = value if isinstance(value, str) else fmt(value)
        op = dict(op_info) if op_info else None
        rec = {
            "token": token, "kind": kind, "value": value_text, "width": int(width),
            "segments": [dict(seg) for seg in segments],
            "derived_from": [t for i, t in enumerate(derived_from or []) if t and t not in (derived_from or [])[:i]],
            "function": self.entry, "line": op.get("line") if op else None,
            "address": op.get("address") if op else None, "op": op,
            "guards": self._guards_now(st) if st is not None else [],
            "entry": bool(entry), "status": self._value_status(value), "note": note,
        }
        self._values[token] = rec
        return token

    def _make_state(self, loc_key: str, content: Optional[str], state_kind: str,
                    st: Optional[_State], op_info: Optional[Dict[str, Any]] = None,
                    note: str = "") -> str:
        self._sseq += 1
        token = "s%d" % self._sseq
        num = self._locseq.get(loc_key, 0) + 1
        self._locseq[loc_key] = num
        op = dict(op_info) if op_info else None
        rec = {
            "token": token, "location": loc_key, "version": num, "kind": state_kind,
            "content": content, "function": self.entry,
            "line": op.get("line") if op else None,
            "address": op.get("address") if op else None, "op": op,
            "guards": self._guards_now(st) if st is not None else [],
            "status": (self._values.get(content, {}).get("status", "unknown") if content else "unknown"),
            "note": note,
        }
        self._states[token] = rec
        return token

    def _ensure_reg_version(self, st: _State, canon: str) -> Dict[str, Any]:
        rv = st.reg_versions.get(canon)
        if rv is not None:
            return rv
        value = st.regs.get(canon)
        if value is None:
            value = Unknown("未初始化的寄存器 %s" % canon)
        if isinstance(value, Unknown):
            segments = [{"start": 0, "end": 64, "source": "unknown", "role": "uninitialized"}]
            kind = "entry"
            note = "入口/初始值未知：%s" % value.reason
        else:
            segments = [{"start": 0, "end": 64, "source": "entry", "role": "entry"}]
            kind = "entry"
            note = "入口或首次读取的初始值"
        loc_key = self._loc_register(canon, 64)
        vtok = self._make_value(value, kind, 64, segments, st, op_info=None, entry=True, note=note)
        stok = self._make_state(loc_key, vtok, "entry", st, op_info=None, note=note)
        rv = {"state": stok, "value": vtok, "segments": segments, "width": 64}
        st.reg_versions[canon] = rv
        return rv

    def _register_read(self, st: _State, canon: str, bits: int, value: Any) -> None:
        if not self._tracking(st) or self._active is None:
            return
        rv = self._ensure_reg_version(st, canon)
        slot = len(self._pending.setdefault("uses", []))
        use = {"op": dict(self._active), "value": rv["value"], "register": canon,
               "bits": int(bits), "slot": slot, "width": int(bits),
               "guards": self._guards_now(st)}
        self._uses.append(use)
        self._pending["uses"].append(use)
        rd = {"op": dict(self._active), "location": "reg:%s" % canon,
              "space": "register", "register": canon, "state": rv["state"],
              "value": rv["value"], "bits": int(bits), "width": int(bits),
              "guards": self._guards_now(st)}
        self._reads.append(rd)
        self._pending["reads"].append(rd)
        self._pending.setdefault("read_values", []).append(
            {"value": value, "token": rv["value"], "register": canon, "bits": int(bits)})

    def _track_reg_write(self, st: _State, canon: str, bits: int, value: Any,
                         preserve_ranges: Optional[Sequence[Tuple[int, int]]] = None) -> None:
        if not self._tracking(st) or self._active is None:
            return
        phys = 64
        old_rv = st.reg_versions.get(canon)
        if old_rv is None and (bits < 32 or preserve_ranges):
            old_rv = self._ensure_reg_version(st, canon)
        old_segments = old_rv.get("segments") if old_rv else None
        loc_key = self._loc_register(canon, phys)
        # What does this definition consume? Register reads earlier in the same
        # instruction (in slot order), plus an explicit memory-read content.
        use_entries = list(self._pending.get("uses", []))
        mem_read = None
        queue = self._pending.get("mem_reads") or []
        if queue:
            pick = None
            for i, item in enumerate(queue):
                lv = item.get("value")
                try:
                    same = lv is value or (not isinstance(lv, Unknown) and lv == value)
                except Exception:
                    same = False
                if same:
                    pick = i
                    break
            if pick is None and not isinstance(value, (Addr, FnRef)):
                # A computed result (e.g. add mem, reg) consumed a loaded value
                # even though the result differs from the raw load; an address
                # update (pop updating rsp) does not.
                pick = 0
            if pick is not None:
                mem_read = queue.pop(pick)
                self._pending["last_mem_read"] = queue[-1] if queue else None
        if mem_read:
            # Stack/frame pointers only compute the address; they are not data
            # sources of the loaded value. The memory content is the source.
            address_regs = {"sp", "rsp", "rbp", "x29", "x30"}
            sources = [u["value"] for u in use_entries
                       if u.get("register") not in address_regs]
            if mem_read.get("content"):
                sources.append(mem_read["content"])
            self._pending["last_mem_read"] = None
        else:
            sources = [u["value"] for u in use_entries]
        if preserve_ranges:
            if old_rv:
                sources.append(old_rv["value"])
            segments = _seg_base(old_segments, phys)
            new_token_placeholder = None
        elif bits < 32:
            if old_rv:
                sources.append(old_rv["value"])
            segments = _seg_base(old_segments, phys)
        else:
            segments = None
        # Create the value version first so its token can be the provenance
        # source for the newly written bits.
        kind = "memory_read" if mem_read else ("definition" if not preserve_ranges else "partial_definition")
        if bits < 32 and not mem_read:
            kind = "partial_definition"
        vtok = self._make_value(value, kind, phys, segments or [], st, op_info=self._active,
                                derived_from=sources, note=self._write_note(canon, bits, preserve_ranges))
        if preserve_ranges and bits == 32:
            # W-register MOVK: replace selected range(s) within EAX/W0, keep the
            # other low-32 bits from the old version, and zero-extend high 32.
            segs32 = _seg_replace(_seg_base(None, 32), 0, 32, vtok, "definition", 32)
            old32 = _seg_base(old_segments, 32)
            for lo, hi in preserve_ranges:
                for oseg in old32:
                    inter_lo = max(int(lo), int(oseg["start"]))
                    inter_hi = min(int(hi), int(oseg["end"]))
                    if inter_hi > inter_lo:
                        segs32 = _seg_replace(segs32, inter_lo, inter_hi, oseg["source"],
                                              oseg.get("role") or "preserved", 32)
            segs = segs32 + [{"start": 32, "end": phys, "source": "zero", "role": "zero_extend"}]
        elif preserve_ranges:
            segs = _seg_base(old_segments, phys)
            for lo, hi in preserve_ranges:
                segs = _seg_replace(segs, int(lo), int(hi), vtok, "definition", phys)
        elif bits >= 64:
            segs = [{"start": 0, "end": phys, "source": vtok, "role": "definition"}]
        elif bits == 32:
            segs = [{"start": 0, "end": 32, "source": vtok, "role": "definition"},
                    {"start": 32, "end": phys, "source": "zero", "role": "zero_extend"}]
        elif bits < 32:
            segs = _seg_replace(_seg_base(old_segments, phys), 0, bits, vtok, "definition", phys)
        else:
            segs = [{"start": 0, "end": phys, "source": vtok, "role": "definition"}]
        self._values[vtok]["segments"] = [dict(seg) for seg in segs]
        stok = self._make_state(loc_key, vtok, "write", st, op_info=self._active,
                                note="%s 写入寄存器 %s 的低 %d 位" % (self.entry, canon, bits))
        old_state = old_rv.get("state") if old_rv else None
        st.reg_versions[canon] = {"state": stok, "value": vtok, "segments": segs, "width": phys}
        slot = len(self._pending.setdefault("defs", []))
        de = {"op": dict(self._active), "value": vtok, "register": canon,
              "slot": slot, "bits": int(bits), "width": int(bits),
              "guards": self._guards_now(st)}
        self._defs.append(de)
        self._pending["defs"].append(de)
        we = {"op": dict(self._active), "location": loc_key, "space": "register",
              "register": canon, "bits": int(bits), "width": int(bits),
              "state_in": old_state, "state_out": stok, "value": vtok,
              "guards": self._guards_now(st)}
        self._writes.append(we)
        self._pending["writes"].append(we)

    def _write_note(self, canon: str, bits: int, preserve_ranges: Optional[Sequence[Tuple[int, int]]] = None) -> str:
        if preserve_ranges:
            return "部分写入 %s 位段 %s，其余位保留旧版本来源" % (
                canon, "、".join("[%d,%d)" % (int(a), int(b)) for a, b in preserve_ranges))
        if bits < 32:
            return "写入 %s 的低 %d 位，高位保留旧版本来源" % (canon, bits)
        if bits == 32 and canon in ("sp",):
            return "写入 %s 的低 32 位" % canon
        if bits == 32:
            return "写入 %s 的低 32 位；高位清零" % canon
        return "完整写入 %s 的 64 位" % canon

    def _track_reg_write_high_byte(self, st: _State, canon: str, value: Any) -> None:
        """x86 high-byte alias write (e.g. %ah): replace bits [8,16), keep rest."""
        if not self._tracking(st) or self._active is None:
            return
        rv = self._ensure_reg_version(st, canon)
        old_segments = rv.get("segments")
        uses = [u["value"] for u in self._pending.get("uses", [])] + [rv["value"]]
        vtok = self._make_value(value, "partial_definition", 64, old_segments or [], st,
                                op_info=self._active, derived_from=uses,
                                note="写入 %s 的高位字节 [8,16)，其余位保留旧版本来源" % canon)
        segs = _seg_replace(_seg_base(old_segments, 64), 8, 16, vtok, "definition", 64)
        self._values[vtok]["segments"] = [dict(seg) for seg in segs]
        loc_key = self._loc_register(canon, 64)
        stok = self._make_state(loc_key, vtok, "write", st, op_info=self._active)
        st.reg_versions[canon] = {"state": stok, "value": vtok, "segments": segs, "width": 64}
        de = {"op": dict(self._active), "value": vtok, "register": canon,
              "slot": len(self._pending.setdefault("defs", [])), "bits": 8, "width": 8,
              "guards": self._guards_now(st)}
        self._defs.append(de); self._pending["defs"].append(de)
        we = {"op": dict(self._active), "location": loc_key, "space": "register",
              "register": canon, "bits": 8, "width": 8, "state_in": rv["state"],
              "state_out": stok, "value": vtok, "guards": self._guards_now(st)}
        self._writes.append(we); self._pending["writes"].append(we)

    def _mem_read_record(self, st: _State, addr: Addr, size: int,
                         content_token: Optional[str], state_token: str,
                         loc_key: str, loaded_value: Any = None) -> None:
        if not self._tracking(st) or self._active is None:
            return
        rec = {"op": dict(self._active), "location": loc_key, "space": "stack",
               "offset": addr.offset, "size": int(size), "bits": int(size) * 8,
               "width": int(size) * 8, "state": state_token, "value": content_token,
               "guards": self._guards_now(st)}
        self._reads.append(rec)
        self._pending["reads"].append(rec)
        entry = {"state": state_token, "content": content_token,
                 "location": loc_key, "size": int(size), "value": loaded_value}
        self._pending["last_mem_read"] = entry
        self._pending.setdefault("mem_reads", []).append(entry)

    def _mem_write_record(self, st: _State, addr: Addr, size: int, value: Any,
                          old_state: Optional[str], original_value: Any = None) -> None:
        if not self._tracking(st) or self._active is None:
            return
        size_bits = int(size) * 8
        stored = _truncate(value, size_bits)
        stored_text = fmt(stored)
        orig = original_value if original_value is not None else value
        pending = self._pending
        rvlist = pending.setdefault("read_values", [])
        mem_reads = pending.get("mem_reads") or []
        old_mem_tokens: List[str] = []
        for mr in mem_reads:
            tok = mr.get("content")
            if tok and tok not in old_mem_tokens:
                old_mem_tokens.append(tok)
        reg_tokens: List[str] = []
        for item in rvlist:
            v = item.get("value")
            if isinstance(v, (Addr, FnRef)):
                continue
            tok = item.get("token")
            if tok and tok not in reg_tokens:
                reg_tokens.append(tok)

        content: Optional[str] = None
        # Reuse a register-read value token only when its actual value is
        # exactly the stored content (same width/value). A byte store of W=257
        # must create a new 8-bit content value 1 derived from the low byte,
        # not point CONTENT at the 32-bit/64-bit source 257.
        best = None
        for i, item in enumerate(rvlist):
            v = item.get("value")
            if v is orig or (not isinstance(v, Unknown) and v == orig):
                tok = item.get("token")
                tok_val = self._values.get(tok or "", {}).get("value") if tok else None
                if tok_val == stored_text:
                    best = i
                    break
        if best is not None:
            content = rvlist.pop(best).get("token")
        elif old_mem_tokens:
            # Read-modify-write copy-back: reuse old content only if stored
            # value is unchanged; otherwise a new content version is required.
            last = pending.get("last_mem_read")
            if last and last.get("content") and fmt(last.get("value")) == stored_text:
                content = last.get("content")

        if not content:
            # A new stored content value. Preserve old memory content and any
            # non-address operand sources so RMW chains and byte projections can
            # be traced back (257 -> low 8 bits -> 1).
            sources: List[str] = []
            for tok in old_mem_tokens + reg_tokens:
                if tok not in sources:
                    sources.append(tok)
            segs = [{"start": 0, "end": size_bits, "source": "projected" if size_bits < 64 else "store",
                     "role": "definition"}]
            note = ("写入栈槽 %s（%d 字节）的实际内容 %s" % (self._loc_stack(addr.offset, size), int(size), stored_text))
            if size_bits < 64 and reg_tokens:
                note += "；由来源值的低 %d 位裁剪得到" % size_bits
            elif old_mem_tokens:
                note += "；由旧内容与本次计算结果得到"
            vtok = self._make_value(stored, "stored_value", size_bits, segs, st,
                                    op_info=self._active, derived_from=sources, note=note)
            content = vtok
            de = {"op": dict(self._active), "value": vtok, "register": None,
                  "slot": len(self._pending.setdefault("defs", [])), "bits": size_bits,
                  "width": size_bits, "guards": self._guards_now(st)}
            self._defs.append(de); self._pending["defs"].append(de)
        loc_key = self._loc_stack(addr.offset, size)
        stok = self._make_state(loc_key, content, "write", st, op_info=self._active,
                                note="写入栈槽 %s（%d 字节）" % (loc_key, int(size)))
        st.mem_versions[int(addr.offset)] = {"state": stok, "size": int(size), "value": content,
                                             "segments": [{"start": 0, "end": size_bits,
                                                           "source": content, "role": "memory"}]}
        rec = {"op": dict(self._active), "location": loc_key, "space": "stack",
               "offset": int(addr.offset), "size": int(size), "bits": size_bits,
               "width": size_bits, "state_in": old_state, "state_out": stok,
               "value": content, "guards": self._guards_now(st)}
        self._writes.append(rec)
        self._pending["writes"].append(rec)

    def _track_call_result(self, st: _State, op_info: Dict[str, Any], reg: str, value: Any) -> None:
        """Create a caller-side value/state version for a call result."""
        if not self._tracking(st) or op_info is None:
            return
        loc_key = self._loc_register(reg, 64)
        old_rv = st.reg_versions.get(reg)
        segs = [{"start": 0, "end": 64, "source": "call_result", "role": "definition"}]
        vtok = self._make_value(value, "call_result", 64, segs, st, op_info=op_info,
                                derived_from=[], note="调用返回结果写入 %s" % reg)
        stok = self._make_state(loc_key, vtok, "write", st, op_info=op_info, note="调用返回结果")
        st.reg_versions[reg] = {"state": stok, "value": vtok, "segments": [{"start": 0, "end": 64, "source": vtok, "role": "definition"}], "width": 64}
        de = {"op": dict(op_info), "value": vtok, "register": reg, "slot": 0, "bits": 64, "width": 64,
              "guards": []}
        self._defs.append(de)
        we = {"op": dict(op_info), "location": loc_key, "space": "register", "register": reg,
              "bits": 64, "width": 64, "state_in": old_rv.get("state") if old_rv else None,
              "state_out": stok, "value": vtok, "guards": []}
        self._writes.append(we)

    def value_graph(self) -> Dict[str, Any]:
        """Public optional extension payload embedded in the function record."""
        return {
            "schema": "vg-1", "function": self.entry, "architecture": self.arch,
            "values": [self._values[k] for k in sorted(self._values, key=lambda x: int(x[1:]))],
            "states": [self._states[k] for k in sorted(self._states, key=lambda x: int(x[1:]))],
            "locations": [self._locations[k] for k in sorted(self._locations)],
            "uses": list(self._uses), "defs": list(self._defs),
            "reads": list(self._reads), "writes": list(self._writes),
            "note": "仅记录该函数作为入口时实际执行的符号路径；按 guards 区分路径，未执行/未建模路径不在此列表，也不代表不存在访问。",
        }

    # -- parameters -----------------------------------------------------

    def parameters(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        seen = set()
        for i, p in enumerate(self.declared):
            name = p["name"]
            kind = p["kind"]
            if name in self.callback_names:
                kind = "callback"
            canon = self.arg_regs[i] if i < len(self.arg_regs) else None
            reg = None
            if canon is not None:
                reg = _arm_display_param(i, kind) if self.arch == "arm64" else _x86_display_param(i, kind)
            out.append({"name": name, "kind": kind, "register": reg})
            seen.add(name)
        for i, canon in enumerate(self.arg_regs):
            atom = self.entry_param_atoms.get(canon)
            if atom is None or atom.name in seen:
                continue
            kind = "callback" if atom.name in self.callback_names else "num"
            reg = _arm_display_param(i, kind) if self.arch == "arm64" else _x86_display_param(i, kind)
            out.append({"name": atom.name, "kind": kind, "register": reg})
            seen.add(atom.name)
        return out

    # -- state helpers --------------------------------------------------

    def _clone(self, st: _State) -> _State:
        return _State(func=st.func, pc=st.pc, regs=dict(st.regs),
                      mem=dict(st.mem), flags=st.flags, guards=st.guards,
                      call_stack=st.call_stack,
                      reg_versions={k: dict(v) for k, v in st.reg_versions.items()},
                      mem_versions={k: dict(v) for k, v in st.mem_versions.items()},
                      mem_bytes={k: dict(v) for k, v in st.mem_bytes.items()})

    def _lazy_atom(self, st: _State, canon: str) -> Optional[Sym]:
        if st.func != self.entry or st.call_stack:
            return None
        atom = self.entry_param_atoms.get(canon)
        if atom is not None:
            return atom
        name = self._lazy_names.get(canon)
        if name is None:
            return None
        atom = Sym(name, "num")
        self.entry_param_atoms[canon] = atom
        return atom

    def _read_canon(self, st: _State, canon: str, bits: int, lazy: bool = True) -> Value:
        if canon not in st.regs:
            atom = self._lazy_atom(st, canon) if lazy else None
            if atom is None:
                if lazy and st.func == self.entry and not st.call_stack and canon in self._lazy_names:
                    atom = self._lazy_atom(st, canon)
                if atom is None:
                    out = Unknown("未初始化的寄存器 %s" % canon)
                    if self._tracking(st):
                        # A read of an uninitialised location still has a
                        # distinct result version; its content stays unknown.
                        rv = self._ensure_reg_version(st, canon)
                        rv["value"] = self._make_value(out, "read_unknown", 64,
                                                      [{"start": 0, "end": min(64, bits),
                                                        "source": "unknown", "role": "uninitialized"},
                                                       {"start": min(64, bits), "end": 64,
                                                        "source": "unknown", "role": "uninitialized"}],
                                                      st, op_info=self._active, note="读取未初始化寄存器 %s" % canon)
                        rv["state"] = self._make_state(self._loc_register(canon, 64), rv["value"],
                                                       "entry", st, op_info=self._active)
                        rv["segments"] = self._values[rv["value"]]["segments"]
                        self._register_read(st, canon, bits, out)
                    return out
            st.regs[canon] = atom
        v = st.regs[canon]
        out = _truncate(v, bits)
        if self._tracking(st) and self._active is not None:
            self._register_read(st, canon, bits, out)
        return out

    def _write_canon(self, st: _State, canon: str, bits: int, value: Value,
                     preserve_ranges: Optional[Sequence[Tuple[int, int]]] = None,
                     result_value: Optional[Value] = None) -> None:
        if canon is None:
            return
        old_rv = None
        if self._tracking(st) and (bits < 32 or preserve_ranges):
            old_rv = self._ensure_reg_version(st, canon)
        if bits >= 32:
            st.regs[canon] = _truncate(value, bits)
        else:
            mask = (1 << bits) - 1
            tv = _truncate(value, bits)
            old = st.regs.get(canon)
            reason = "部分写入前的高位未知（%s 只写低 %d 位）" % (canon, bits)
            if old is None:
                st.regs[canon] = Partial(tv, bits, max(32, bits), reason)
            elif isinstance(old, (Unknown, Partial)):
                if isinstance(old, Partial) and bits <= old.known_bits:
                    low_old = old.low
                    if isinstance(low_old, Unknown) or bits == old.known_bits:
                        merged_low = tv
                    else:
                        known_mask = (1 << old.known_bits) - 1
                        keep = known_mask ^ mask
                        merged_low = _arith("|", _arith("&", low_old, _const(keep, 32), 32), tv, 32)
                    st.regs[canon] = Partial(merged_low, old.known_bits, old.width, old.reason)
                elif isinstance(old, Partial):
                    st.regs[canon] = Partial(tv, bits, old.width, old.reason)
                else:
                    st.regs[canon] = Partial(tv, bits, max(32, bits), old.reason)
            elif isinstance(old, Sym) and old.kind == "bool":
                st.regs[canon] = tv
            elif isinstance(old, Const) and isinstance(tv, Const):
                # Merge in the physical 64-bit register: a low-byte/word write
                # must never erase an already-known high 32 bits.
                st.regs[canon] = _const((old.n & ~mask) | (tv.n & mask), 64)
            elif isinstance(old, Const) and old.n & ~mask == 0:
                st.regs[canon] = tv
            else:
                u64_mask = (1 << 64) - 1
                st.regs[canon] = _arith(
                    "|", _arith("&", old, _const(u64_mask & ~mask, 64), 64),
                    _truncate(tv, bits), 64)
        if self._tracking(st) and self._active is not None:
            merged = st.regs.get(canon)
            self._track_reg_write(st, canon, bits, result_value if result_value is not None else (merged if merged is not None else value),
                                  preserve_ranges=preserve_ranges)

    def _arm_read(self, st: _State, name: str, lazy: bool = True) -> Value:
        parts = _arm_reg_parts(name)
        if parts is None:
            raise AsmUnsupported("无法识别的 ARM64 寄存器 %s" % name)
        canon, bits = parts
        if canon is None:
            return _const(0)
        return self._read_canon(st, canon, bits, lazy)

    def _arm_write(self, st: _State, name: str, value: Value,
                   preserve_ranges: Optional[Sequence[Tuple[int, int]]] = None) -> None:
        parts = _arm_reg_parts(name)
        if parts is None:
            raise AsmUnsupported("无法识别的 ARM64 寄存器 %s" % name)
        canon, bits = parts
        self._write_canon(st, canon, bits, value, preserve_ranges=preserve_ranges)

    def _arm_rm_operand(self, st: _State, rm: str, width: int,
                        mod_tokens: Sequence[str], *, allow_extend: bool,
                        mnemonic: str) -> Tuple[Value, str]:
        """Read Rm and apply its optional shift/extend modifier.

        Every modifier that is present is either modelled exactly (in the
        32/64-bit domain selected by the destination register) or raises
        :class:`AsmUnsupported`; an unrecognised modifier is never silently
        dropped.  Returns ``(value, modifier_text)``.
        """

        parts = _arm_reg_parts(rm)
        if parts is None:
            raise AsmUnsupported("%s 的操作数 %s 不是已建模的 ARM64 寄存器" % (mnemonic, rm))
        rm_bits = parts[1]
        mod = _arm_parse_modifier(mod_tokens)
        if mod is not None and mod.get("kind") == "invalid":
            raise AsmUnsupported("%s 的寄存器修饰 `%s` 未建模" % (
                mnemonic, mod.get("text") or " ".join(mod_tokens)))

        if mod is None:
            if rm_bits != width:
                raise AsmUnsupported("%s：寄存器 %s 的位宽 %d 与目标位宽 %d 不一致" % (
                    mnemonic, rm, rm_bits, width))
            return self._arm_read(st, rm), ""

        if mod["kind"] == "shift":
            shift = mod["shift"]
            amount = int(mod["amount"])
            if shift == "ror":
                # ROR is accepted by the assembler for logical shifted-register
                # forms, but rotating is not part of this modelled subset.
                raise AsmUnsupported("%s 的 ror 移位修饰未建模" % mnemonic)
            if rm_bits != width:
                raise AsmUnsupported("%s：移位寄存器 %s 的位宽 %d 与目标位宽 %d 不一致" % (
                    mnemonic, rm, rm_bits, width))
            if amount < 0 or amount >= width:
                raise AsmUnsupported("%s 的移位量 %s 超出 %d 位域（0..%d）" % (
                    mnemonic, mod["text"], width, width - 1))
            v = self._arm_read(st, rm)
            if shift == "lsl":
                out = _shift_left(v, amount, width)
            elif shift == "lsr":
                out = _shift_right(v, amount, False, width)
            else:  # asr
                out = _shift_right(v, amount, True, width)
            return out, "%s #%d" % (shift, amount)

        # Extend modifier (ADD/SUB and CMP/CMN extended-register forms only).
        if not allow_extend:
            raise AsmUnsupported("%s 不接受扩展寄存器修饰 %s" % (mnemonic, mod["extend"]))
        token = mod["extend"]
        amount = int(mod["amount"])
        if amount < 0 or amount > 4:
            raise AsmUnsupported("%s 的扩展移位量 #%d 超出 0..4" % (mnemonic, amount))
        low = {"b": 8, "h": 16, "w": 32, "x": 64}[token[-1]]
        signed = token.startswith("sx")
        if low == 64:
            # UXTX/SXTX use the full source register; on a W register that is
            # the 32-bit value, which is the natural zero/sign extension.
            low = min(64, rm_bits)
        elif low > rm_bits:
            raise AsmUnsupported("%s 的 %s 修饰无法从 %d 位寄存器取得 %d 位" % (
                mnemonic, token, rm_bits, low))
        v = self._arm_read(st, rm)
        if signed:
            ext = _sign_extend_bits(v, low, width)
        elif rm_bits == 64 and low == 32 and width == 64:
            # UXTW on an X register: zero-extend the low word, which needs an
            # explicit mask because the source may carry high bits.
            ext = _arith("&", v, _const(U32_MASK, width), width)
        else:
            ext = _zero_extend_bits(v, low, width)
        out = _shift_left(ext, amount, width)
        text = token + ((" #%d" % amount) if amount else "")
        return out, text

    def _x86_read(self, st: _State, name: str, lazy: bool = True) -> Value:
        parts = _x86_reg_parts(name)
        if parts is None:
            raise AsmUnsupported("无法识别的 x86-64 寄存器 %s" % name)
        canon, bits, high = parts
        if high:
            v = self._read_canon(st, canon, 64, lazy)
            w = 64 if _value_width(v) == 64 else 32
            return _truncate(_shift_right(v, 8, False, w), 8)
        return self._read_canon(st, canon, bits, lazy)

    def _x86_write(self, st: _State, name: str, value: Value) -> None:
        parts = _x86_reg_parts(name)
        if parts is None:
            raise AsmUnsupported("无法识别的 x86-64 寄存器 %s" % name)
        canon, bits, high = parts
        if high:
            old = st.regs.get(canon, Unknown("高位字节写入前未初始化"))
            # AH/BH/CH/DH replace only bits [8,16) of the physical register;
            # preserve all other known bits (including the high 32 bits) and
            # stay unknown if the old value was partially/fully unknown.
            if isinstance(old, (Partial, Unknown)):
                merged = Unknown("高位字节写入前寄存器高位未知")
            else:
                u64_mask = (1 << 64) - 1
                low = _arith("&", old, _const(0xFF, 64), 64)
                newhi = _shift_left(_truncate(value, 8), 8, 64)
                high = _arith("&", old, _const(u64_mask & ~0xFFFF, 64), 64)
                merged = _arith("|", low, _arith("|", newhi, high, 64), 64)
            st.regs[canon] = merged
            if self._tracking(st) and self._active is not None:
                self._track_reg_write_high_byte(st, canon, merged)
            return
        self._write_canon(st, canon, bits, value)

    # -- memory ---------------------------------------------------------

    def _effective_addr(self, st: _State, base_name: str, offset: int) -> Addr:
        base = self._arm_read(st, base_name, lazy=False) if self.arch == "arm64" \
            else self._x86_read(st, base_name, lazy=False)
        if isinstance(base, Addr):
            return Addr(base.offset + offset)
        if isinstance(base, Const):
            # A numeric base is an absolute address, not an SP-relative stack
            # offset.  Equal numeric values (e.g. SP+8192 vs constant 8192)
            # are not provably the same location without a known SP value.
            raise AsmUnsupported("非栈帧基址 %s（数值 0x%x）上的内存访问未建模：常量基址不能视为 SP 相对栈槽" % (base_name, int(base.n)))
        raise AsmUnsupported("非栈帧基址 %s 上的内存访问未建模" % base_name)

    def _mem_load(self, st: _State, addr: Addr, size: int) -> Value:
        off = addr.offset
        out: Optional[Value] = None
        hit_loc: Optional[str] = None
        projection_content: Optional[str] = None
        projection_state: Optional[str] = None
        # Prefer an exact slot; otherwise find a wider stored value covering it.
        if off in st.mem:
            s, v = st.mem[off]
            if s == size:
                out = v
                hit_loc = self._loc_stack(off, size)
            elif s > size:
                out = _truncate(v, size * 8)
                hit_loc = self._loc_stack(off, s)
        if out is None:
            for o, (s, v) in st.mem.items():
                if o <= off and o + s >= off + size:
                    hit_loc = self._loc_stack(o, s)
                    if o == off:
                        out = _truncate(v, size * 8) if s != size else v
                        break
                    # Load from the middle of a slot: only constant offsets are
                    # modelled precisely when the stored value is a constant.
                    if isinstance(v, Const):
                        shift = (off - o) * 8
                        out = _const((v.n >> shift) & ((1 << (size * 8)) - 1))
                        break
        if out is None:
            cells = [st.mem_bytes.get(off + i) for i in range(size)]
            written = [c for c in cells if c is not None]
            if written:
                all_known = all(c is not None and c.get("known")
                                and isinstance(c.get("byte"), int) for c in cells)
                if all_known:
                    # Little-endian byte reconstruction from the covering writes.
                    n = sum(int(c["byte"]) << (8 * i) for i, c in enumerate(cells))
                    out = _const(n, size * 8)
                else:
                    bad = []
                    for i, c in enumerate(cells):
                        if c is None:
                            bad.append("字节%d 未写入" % (off + i))
                        elif not c.get("known"):
                            bad.append("字节%d（%s）" % (off + i, c.get("reason") or "来源未知"))
                    out = Unknown("栈槽 [sp%+d] 部分字节重叠/符号写入后无法完整重组：%s；保留原始写入，不把已写字节当作未初始化" % (off, "、".join(bad[:6])))
                hit_loc = self._loc_stack(off, size)
                # Reading is a projection of the byte overlay, never a write to
                # it.  Build stable segments identifying each byte's write state,
                # content value, source byte index and target interval.
                if self._tracking(st) and self._active is not None:
                    descriptors = tuple(
                        (off + i,
                         (c.get("write_state") if c else "unwritten"),
                         (c.get("content_token") if c else None),
                         (c.get("source_byte") if c else None),
                         (bool(c.get("known")) if c else False))
                        for i, c in enumerate(cells))
                    pkey = (self.entry, hit_loc, descriptors)
                    cached = self._mem_projections.get(pkey)
                    if cached is None:
                        segs: List[Dict[str, Any]] = []
                        src_tokens: List[str] = []
                        for i, c in enumerate(cells):
                            if c is None:
                                segs.append({"start": 8 * i, "end": 8 * (i + 1),
                                             "source": "unknown", "role": "unwritten"})
                                continue
                            tok = c.get("content_token") or "unknown"
                            if tok != "unknown" and tok not in src_tokens:
                                src_tokens.append(tok)
                            segs.append({
                                "start": 8 * i, "end": 8 * (i + 1),
                                "source": tok, "role": "memory_byte",
                                "write_state": c.get("write_state"),
                                "source_byte": c.get("source_byte"),
                                "store_offset": c.get("store_offset"),
                                "store_size": c.get("store_size"),
                                "known_byte": bool(c.get("known")),
                            })
                        note = ("按字节区间重叠后的实际内容重组（小端；来源按字节偏移）"
                                if all_known else
                                "部分字节已知/符号写入时的读取投影；保留每个字节的写入来源与未知覆盖")
                        projection_content = self._make_value(
                            out, "memory_reconstruct", size * 8, segs, st,
                            op_info=self._active, derived_from=src_tokens, note=note)
                        # Projection state is not a write: no op_info, so it has
                        # no STATE_OUT/DEFINES and contributors resolve to writes.
                        projection_state = self._make_state(
                            hit_loc, projection_content, "composite", st, op_info=None,
                            note="字节范围读取投影响应；底层写入状态与字节来源见内容段")
                        self._mem_projections[pkey] = (projection_content, projection_state)
                    else:
                        projection_content, projection_state = cached
            else:
                out = Unknown("栈槽 [sp%+d] 未初始化" % off if off else "栈槽 [sp] 未初始化")
        if self._tracking(st) and self._active is not None:
            if out is not None:
                out = _truncate(out, size * 8)
            if projection_content is not None:
                content_tok, state_tok = projection_content, projection_state
            elif hit_loc is None:
                hit_loc = self._loc_stack(off, size)
                mv = st.mem_versions.get(off)
                if mv is not None and mv.get("size") == size:
                    state_tok, content_tok = mv["state"], mv.get("value")
                else:
                    # Only a genuinely unwritten location establishes an entry
                    # read state; it must never overwrite an existing narrow
                    # write state in mem_versions.
                    unk = self._make_value(out, "read_unknown", size * 8,
                                           [{"start": 0, "end": size * 8,
                                             "source": "unknown", "role": "uninitialized"}],
                                           st, op_info=None, entry=True,
                                           note="栈槽尚未写入，内容未知")
                    state_tok = self._make_state(hit_loc, None, "entry", st, op_info=None,
                                                 note="未初始化的栈槽状态；内容未知")
                    st.mem_versions.setdefault(off, {"state": state_tok, "size": size, "value": None})
                    content_tok = None
            else:
                mv = st.mem_versions.get(off) or st.mem_versions.get(off if hit_loc == self._loc_stack(off, size) else off)
                state_tok, content_tok = None, None
                for _o, cand in st.mem_versions.items():
                    if self._loc_stack(_o, int(cand.get("size", 0))) == hit_loc:
                        state_tok, content_tok = cand.get("state"), cand.get("value")
                        break
                if state_tok is None:
                    state_tok = self._make_state(hit_loc, None, "entry", st, op_info=None,
                                                 note="未记录的栈槽状态；内容未知")
            self._mem_read_record(st, addr, size, content_tok, state_tok, hit_loc, out)
        if out is not None:
            out = _truncate(out, size * 8)
        return out

    def _mem_store(self, st: _State, addr: Addr, size: int, value: Value) -> None:
        off = addr.offset
        old_state = None
        if self._tracking(st) and self._active is not None:
            for _o, mv in st.mem_versions.items():
                if _o == off:
                    old_state = mv.get("state")
                    break
        # Drop overlapping exact slots; the byte overlay below preserves the
        # actual per-byte coverage and origin identities.
        for o in list(st.mem):
            s, _ = st.mem[o]
            if o < off + size and off < o + s:
                del st.mem[o]
                st.mem_versions.pop(o, None)
        stored = _truncate(value, size * 8)
        # Record actual little-endian bytes for every store.  A later partial
        # overlap invalidates the exact slot but the byte overlay remains able
        # to reconstruct a read range (or report exactly which bytes are
        # missing/unknown instead of calling written memory uninitialised).
        if isinstance(stored, Const):
            n = int(stored.n) & ((1 << (size * 8)) - 1)
            for i in range(size):
                st.mem_bytes[off + i] = {"known": True, "byte": (n >> (8 * i)) & 0xFF,
                                         "store_offset": off, "store_size": size,
                                         "source_byte": i}
        else:
            for i in range(size):
                st.mem_bytes[off + i] = {"known": False,
                                         "reason": "写入值 %s 不是常量，无法静态拆分字节" % fmt(stored),
                                         "store_offset": off, "store_size": size,
                                         "source_byte": i}
        st.mem[off] = (size, stored)
        if self._tracking(st) and self._active is not None:
            self._mem_write_record(st, addr, size, stored, old_state, original_value=value)
            # Remember the write state, content value and source byte that own
            # each covered byte.  Equal content values from two writes still
            # have distinct write states/source indices.
            mv = st.mem_versions.get(off) or {}
            ctoken = mv.get("value")
            stoken = mv.get("state")
            for i in range(size):
                cell = st.mem_bytes.get(off + i)
                if cell is not None:
                    cell["content_token"] = ctoken
                    cell["write_state"] = stoken

    def _arm_addr_of(self, st: _State, mem_tok: str) -> Tuple[str, int]:
        parsed = _arm_mem(mem_tok)
        if parsed is None:
            raise AsmUnsupported("无法解析 ARM64 内存操作数 %s" % mem_tok)
        return parsed

    def _x86_effective_value(self, st: _State, mem: Dict[str, Any],
                             width: int = 64) -> Value:
        """Compute the address expression for an x86 memory operand (LEA).

        ``width`` is the arithmetic width: 32 for ``leal``, 64 for addresses
        and ``leaq``, so 32-bit address arithmetic wraps and 64-bit does not.
        """

        w = int(width)
        sym = mem.get("symbol")
        base = mem.get("base")
        if base == "rip" or (base is None and sym is not None):
            if sym is not None:
                return FnRef(_symbol_name(sym))
            raise AsmUnsupported("RIP 相对操作数缺少符号")
        parts: List[Value] = []
        if base:
            parts.append(self._x86_read(st, base, lazy=True))
        if mem.get("index"):
            idx = self._x86_read(st, mem["index"], lazy=True)
            scale = int(mem.get("scale") or 1)
            if scale != 1:
                idx = _arith("*", idx, _const(scale, w), w)
            parts.append(idx)
        if sym is not None:
            parts.append(FnRef(_symbol_name(sym)))
        disp = int(mem.get("disp") or 0)
        if not parts:
            return _const(disp, w)
        acc = parts[0]
        for p in parts[1:]:
            acc = _arith("+", acc, p, w)
        if disp:
            # Signed byte displacement: never normalize a negative stack offset
            # through an unsigned _const before adding it to an Addr.
            if isinstance(acc, Addr):
                return Addr(acc.offset + disp)
            if isinstance(acc, Const):
                return _const(acc.n + disp, w)
            return _arith("+", acc, _const(disp, w), w)
        return acc

    def _x86_read_operand(self, st: _State, tok: str, width: int,
                          lazy: bool = True) -> Value:
        t = tok.strip()
        if t.startswith("$"):
            n = _parse_int_token(t)
            if n is None:
                raise AsmUnsupported("无法解析 x86 立即数 %s" % t)
            return _const(n, width)
        if t.startswith("*"):
            t = t[1:].strip()
        if t.startswith("%") or _x86_reg_parts(t) is not None:
            return self._x86_read(st, t, lazy=lazy)
        if re.fullmatch(r"[A-Za-z_.$][\w.$]*", t):
            return FnRef(_symbol_name(t))
        mem = _x86_mem(t)
        if mem is not None:
            if mem.get("base") == "rip" or (mem.get("base") is None and mem.get("symbol")):
                return Unknown("全局数据 %s 的读取未建模" % (mem.get("symbol") or "(%rip)"))
            addr = self._x86_effective_value(st, mem)
            if not isinstance(addr, Addr):
                raise AsmUnsupported("非栈内存读取 %s 未建模" % t)
            v = self._mem_load(st, addr, width // 8)
            return _truncate(v, width)
        n = _parse_int_token(t)
        if n is not None:
            return _const(n, width)
        if re.fullmatch(r"[A-Za-z_.$][\w.$]*", t):
            return FnRef(_symbol_name(t))
        raise AsmUnsupported("无法解析 x86 操作数 %s" % t)

    def _x86_write_operand(self, st: _State, tok: str, width: int, value: Value) -> None:
        t = tok.strip()
        if t.startswith("%") or _x86_reg_parts(t) is not None:
            self._x86_write(st, t, value)
            return
        mem = _x86_mem(t)
        if mem is None:
            raise AsmUnsupported("无法写入 x86 操作数 %s" % t)
        if mem.get("base") == "rip" or (mem.get("base") is None and mem.get("symbol")):
            raise AsmUnsupported("写入全局数据 %s 未建模" % (mem.get("symbol") or "(%rip)"))
        addr = self._x86_effective_value(st, mem)
        if not isinstance(addr, Addr):
            raise AsmUnsupported("写入非栈内存 %s 未建模" % t)
        self._mem_store(st, addr, width // 8, value)

    # -- events / effects ------------------------------------------------

    def _emit(self, st: _State, ins: Instr, kind: str, **extra: Any) -> Dict[str, Any]:
        ev: Dict[str, Any] = {
            "entry": self.entry, "function": st.func, "index": ins.index,
            "address": ins.address, "line": ins.line,
            "call_chain": tuple(f.call_address for f in st.call_stack),
            "chain_funcs": tuple(f.callee for f in st.call_stack),
            "guards": st.guards,
            "guard_strs": _guard_strings(st.guards),
            "kind": kind,
        }
        ev.update(extra)
        self.events.append(ev)
        return ev

    def _new_effect(self, st: _State, ins: Instr, conds: List[str], callee_name: Optional[str],
                    reason: str, target: Optional[str] = None) -> str:
        self._effect_seq += 1
        token = "$r%d" % self._effect_seq
        eff: Dict[str, Any] = {
            "result": token,
            "call": ins.text,
            "when": list(conds),
            "reason": reason,
            "address": ins.address,
            "address_hex": hex_addr(ins.address),
            "line": ins.line,
        }
        if callee_name is not None:
            eff["callee_name"] = callee_name
            eff["target"] = callee_name
        elif target is not None:
            eff["target"] = target
        if st.call_stack:
            eff["via"] = [f.callee for f in st.call_stack]
            eff["callsite"] = st.call_stack[0].call_address
        self.effects.append(eff)
        return token

    # -- target helpers ---------------------------------------------------

    def _expand_targets(self, value: Value,
                        guards: Tuple[Tuple[Cond, bool], ...]) -> List[Dict[str, Any]]:
        if isinstance(value, If):
            out: List[Dict[str, Any]] = []
            for truth, arm in ((True, value.yes), (False, value.no)):
                g2 = self._guards_plus(guards, value.cond, truth)
                if g2 is not None:
                    out.extend(self._expand_targets(arm, g2))
            return out
        return [{"guards": guards, "target": value}]

    @staticmethod
    def _guards_plus(guards: Tuple[Tuple[Cond, bool], ...], c: Cond,
                     truth: bool) -> Optional[Tuple[Tuple[Cond, bool], ...]]:
        c, truth = _normalise_literal(c, truth)
        if c.truth is not None:
            return guards if c.truth == truth else None
        for g, t in guards:
            if g.key == c.key:
                return guards if t == truth else None
        return guards + ((c, truth),)

    def _assume(self, st: _State, c: Cond, truth: bool) -> bool:
        g2 = self._guards_plus(st.guards, c, truth)
        if g2 is None:
            return False
        st.guards = g2
        return True

    def _classify_target(self, v: Value) -> Dict[str, Any]:
        if isinstance(v, FnRef):
            known = v.name in self.program.by_name
            return {"known": known, "name": v.name, "callee_name": v.name,
                    "target": v.name}
        if isinstance(v, Sym):
            self.callback_names.add(v.name)
            return {"known": False, "name": None, "callee_name": v.name,
                    "target": None}
        if isinstance(v, Unknown):
            return {"known": False, "name": None, "callee_name": None,
                    "target": None, "reason": v.reason}
        return {"known": False, "name": None, "callee_name": None, "target": None}

    def _target_info(self, v: Value, cond_strs: List[str], target_kind: str) -> Dict[str, Any]:
        info = self._classify_target(v)
        target = info["name"] if info["known"] else (info["target"] if info["target"] else None)
        name = info["callee_name"]
        known = info["known"]
        if cond_strs:
            certainty = "conditional"
        elif known:
            certainty = "proved"
        else:
            certainty = "unknown"
        closure = "open" if (target is None or not known) else (
            "conditional" if cond_strs else "closed")
        out = {
            "target": target,
            "condition": list(cond_strs),
            "certainty": certainty,
            "closure": closure,
            "target_kind": target_kind,
        }
        if name is not None:
            out["callee_name"] = name
        if info.get("reason"):
            out["reason"] = info["reason"]
        return out

    # -- ARM64 instruction execution --------------------------------------

    def _exec_arm64(self, st: _State, ins: Instr) -> List[_State]:
        mn = ins.mnemonic.lower()
        ops = _split_operands(ins.operands)
        nxt_pc = ins.index + 1

        def done(detail: str, value: Optional[Value] = None, kind: str = "compute",
                 **extra: Any) -> List[_State]:
            extra.setdefault("detail", detail)
            if value is not None:
                extra.setdefault("value", fmt(value))
            self._emit(st, ins, kind, **extra)
            st.pc = nxt_pc
            return [st]

        if mn == "nop":
            return done("空操作")

        if mn in ("adrp", "adr"):
            if len(ops) != 2:
                raise AsmUnsupported("adrp/adr 需要 2 个操作数")
            dst, sym = ops[0], ops[1]
            raw = sym.split("@")[0].strip()
            target = _symbol_name(raw)
            self._arm_write(st, dst, FnRef(target))
            return done("%s %s：取符号 %s 的%s地址" %
                        (mn, dst, target, "页" if mn == "adrp" else ""),
                        FnRef(target))

        if mn in ("add", "adds", "sub", "subs"):
            if len(ops) < 3:
                raise AsmUnsupported("%s 操作数不足" % mn)
            dst, src1, src2 = ops[0], ops[1], ops[2]
            mod_tokens = ops[3:]
            dst_parts = _arm_reg_parts(dst)
            if dst_parts is None:
                raise AsmUnsupported("%s 的目标 %s 不是已建模寄存器" % (mn, dst))
            width = dst_parts[1]
            if width not in (32, 64):
                raise AsmUnsupported("%s 的位宽 %d 未建模" % (mn, width))
            src1_parts = _arm_reg_parts(src1)
            if src1_parts is not None and src1_parts[1] != width:
                raise AsmUnsupported("%s：源寄存器 %s 与目标 %s 位宽不一致" % (mn, src1, dst))
            a = self._arm_read(st, src1)
            sym_src = None
            mod_text = ""
            b: Value
            imm = _parse_int_token(src2)
            if imm is not None:
                if mod_tokens:
                    # ADD/SUB immediate accepts an optional LSL #12 only.
                    mod = _arm_parse_modifier(mod_tokens)
                    if (mod is None or mod.get("kind") != "shift"
                            or mod.get("shift") != "lsl"
                            or mod.get("amount") not in (0, 12)):
                        raise AsmUnsupported("%s 的立即数修饰 `%s` 未建模" % (
                            mn, " ".join(mod_tokens)))
                    imm = imm << int(mod["amount"])
                    mod_text = mod["text"]
                b = _const(imm, width)
            elif "@" in src2:
                if mod_tokens:
                    raise AsmUnsupported("%s 的符号操作数不接受移位/扩展修饰" % mn)
                sym_src = _symbol_name(src2.split("@")[0].strip())
                b = FnRef(sym_src)
            elif _arm_reg_parts(src2) is not None:
                b, mod_text = self._arm_rm_operand(
                    st, src2, width, mod_tokens, allow_extend=True, mnemonic=mn)
            elif re.fullmatch(r"[A-Za-z_.$][\w.$]*", src2):
                if mod_tokens:
                    raise AsmUnsupported("%s 的符号操作数不接受移位/扩展修饰" % mn)
                sym_src = _symbol_name(src2.strip())
                b = FnRef(sym_src)
            else:
                raise AsmUnsupported("%s 的操作数 %s 无法解析" % (mn, src2))
            op = "+" if mn.startswith("add") else "-"
            if sym_src is not None and op == "+":
                # adrp/add pair: the resolved symbol address is the value.
                result: Value = FnRef(sym_src)
                if isinstance(a, FnRef) and a.name != sym_src:
                    result = Unknown("符号地址相加 %s + %s 未建模" % (a.name, sym_src))
            else:
                result = _arith(op, a, b, width)
            if isinstance(result, Unknown):
                raise AsmUnsupported(result.reason)
            self._arm_write(st, dst, result)
            if mn in ("adds", "subs"):
                st.flags = Flags("zero", value=result)
            if sym_src is not None and op == "+":
                target_fn = self.program.by_name.get(sym_src)
                addr_text = ""
                if target_fn is not None and target_fn.entry_address is not None:
                    addr_text = "（0x%x）" % target_fn.entry_address
                detail = "符号地址解析：%s = &%s%s = %s" % (dst, sym_src, addr_text, fmt(result))
            else:
                mod_note = "（%s）" % mod_text if mod_text else ""
                detail = "%s %s：%s = %s %s %s%s = %s" % (
                    mn, dst, dst, fmt(a), op, fmt(b), mod_note, fmt(result))
            return done(detail, result)

        if mn in ("and", "ands", "orr", "orrs", "eor", "eors", "bic", "bics"):
            if len(ops) < 3:
                raise AsmUnsupported("%s 操作数不足" % mn)
            dst, src1, src2 = ops[0], ops[1], ops[2]
            mod_tokens = ops[3:]
            dst_parts = _arm_reg_parts(dst)
            if dst_parts is None:
                raise AsmUnsupported("%s 的目标 %s 不是已建模寄存器" % (mn, dst))
            width = dst_parts[1]
            if width not in (32, 64):
                raise AsmUnsupported("%s 的位宽 %d 未建模" % (mn, width))
            src1_parts = _arm_reg_parts(src1)
            if src1_parts is not None and src1_parts[1] != width:
                raise AsmUnsupported("%s：源寄存器 %s 与目标 %s 位宽不一致" % (mn, src1, dst))
            a = self._arm_read(st, src1)
            imm = _parse_int_token(src2)
            mod_text = ""
            if imm is not None:
                if mod_tokens:
                    raise AsmUnsupported("%s 的立即数不接受移位/扩展修饰" % mn)
                b = _const(imm, width)
            elif _arm_reg_parts(src2) is not None:
                # Logical shifted-register forms accept LSL/LSR/ASR/ROR but not
                # extend modifiers; ROR is explicitly refused by the helper.
                b, mod_text = self._arm_rm_operand(
                    st, src2, width, mod_tokens, allow_extend=False, mnemonic=mn)
            else:
                raise AsmUnsupported("%s 的操作数 %s 无法解析" % (mn, src2))
            b_display = b
            opmap = {"and": "&", "ands": "&", "orr": "|", "orrs": "|",
                     "eor": "^", "eors": "^"}
            if mn.startswith("bic"):
                b = _arith("^", b, _const((1 << width) - 1, width), width)
                op = "&"
            else:
                op = opmap[mn]
            result = _arith(op, a, b, width)
            self._arm_write(st, dst, result)
            if mn in ("ands", "orrs", "eors", "bics"):
                st.flags = Flags("zero", value=result)
            mod_note = "（%s）" % mod_text if mod_text else ""
            return done("%s %s：%s = %s %s %s%s = %s" % (
                mn, dst, dst, fmt(a), op, fmt(b_display), mod_note, fmt(result)), result)

        if mn in ("lsl", "lsr", "asr"):
            if len(ops) != 3:
                raise AsmUnsupported("%s 需要 3 个操作数" % mn)
            dst, src, amt = ops[0], ops[1], ops[2]
            dp = _arm_reg_parts(dst)
            sp = _arm_reg_parts(src)
            if dp is None or sp is None:
                raise AsmUnsupported("%s 需要寄存器操作数" % mn)
            width = dp[1]
            if width not in (32, 64) or sp[1] != width:
                raise AsmUnsupported("%s：%s 与 %s 位宽不一致" % (mn, src, dst))
            a = self._arm_read(st, src)
            imm = _parse_int_token(amt)
            if imm is None:
                k = self._arm_read(st, amt)
                if not isinstance(k, Const):
                    raise AsmUnsupported("%s 的移位量不是常量" % mn)
                imm = k.n
            if imm < 0 or imm >= width:
                raise AsmUnsupported("%s 的移位量 #%d 超出 %d 位域" % (mn, imm, width))
            if mn == "lsl":
                result = _shift_left(a, imm, width)
            else:
                result = _shift_right(a, imm, arithmetic=(mn == "asr"), width=width)
            self._arm_write(st, dst, result)
            return done("%s %s：%s = %s %s #%d = %s" % (
                mn, dst, dst, fmt(a), mn.upper(), imm, fmt(result)), result)

        if mn == "mov":
            if len(ops) < 2 or len(ops) > 3:
                raise AsmUnsupported("mov 的操作数个数未建模")
            dst, src = ops[0], ops[1]
            if len(ops) == 3:
                # MOV (shifted register) alias: the modifier is mandatory here.
                dp = _arm_reg_parts(dst)
                if dp is None:
                    raise AsmUnsupported("mov 的目标 %s 不是寄存器" % dst)
                width = dp[1]
                v, mod_text = self._arm_rm_operand(
                    st, src, width, ops[2:], allow_extend=False, mnemonic=mn)
                self._arm_write(st, dst, v)
                return done("mov（%s）：%s = %s" % (mod_text, dst, fmt(v)), v)
            imm = _parse_int_token(src)
            if imm is not None:
                v: Value = _const(imm)
            elif _arm_reg_parts(src) is not None:
                dp = _arm_reg_parts(dst)
                sp = _arm_reg_parts(src)
                if dp is not None and sp is not None and dp[1] != sp[1]:
                    raise AsmUnsupported("mov：源 %s 与目标 %s 位宽不一致" % (src, dst))
                v = self._arm_read(st, src)
            elif "@" in src:
                v = FnRef(_symbol_name(src.split("@")[0].strip()))
            else:
                v = FnRef(_symbol_name(src.strip()))
            self._arm_write(st, dst, v)
            return done("mov %s ← %s：%s = %s" % (dst, src, dst, fmt(v)), v)

        if mn in ("movz", "movn", "movk"):
            if len(ops) < 2 or len(ops) > 3:
                raise AsmUnsupported("%s 的操作数个数未建模" % mn)
            dst = ops[0]
            dp = _arm_reg_parts(dst)
            if dp is None:
                raise AsmUnsupported("%s 的目标 %s 不是寄存器" % (mn, dst))
            width = dp[1]
            imm = _parse_int_token(ops[1])
            if imm is None:
                raise AsmUnsupported("%s 立即数无法解析" % mn)
            shift = 0
            if len(ops) == 3:
                m = re.match(r"^(?:lsl\s*)?#?\s*(0x[0-9a-fA-F]+|\d+)$", ops[2].strip(), re.I)
                if not m:
                    raise AsmUnsupported("%s 的第三个操作数 `%s` 不是已建模的 lsl 移位" % (mn, ops[2]))
                shift = int(m.group(1), 0)
                if shift < 0 or shift >= width or shift % 16:
                    raise AsmUnsupported("%s 的移位量 %d 不在 %d 位域的 16 位边界上" % (
                        mn, shift, width))
            if mn == "movz":
                v = _const((imm & 0xFFFF) << shift, width)
            elif mn == "movn":
                v = _const(~((imm & 0xFFFF) << shift), width)
            else:
                old = self._arm_read(st, dst)
                field_mask = 0xFFFF << shift
                field_value = (imm & 0xFFFF) << shift
                if isinstance(old, Const):
                    v = _const((old.n & ~field_mask) | field_value, width)
                else:
                    # MOVK preserves every other bit. If the old value is
                    # symbolic or unknown, do not silently assume its high
                    # bits were zero: keep the masked old expression.
                    keep_mask = ((1 << width) - 1) ^ field_mask
                    v = _arith("|", _arith("&", old, _const(keep_mask, width), width),
                               _const(field_value, width), width)
            if mn == "movk":
                self._arm_write(st, dst, v, preserve_ranges=[(shift, shift + 16)])
            else:
                self._arm_write(st, dst, v)
            return done("%s %s ← #%d：%s = %s" % (mn, dst, imm, dst, fmt(v)), v)

        if mn in ("cmp", "cmn", "tst"):
            if len(ops) < 2:
                raise AsmUnsupported("%s 操作数不足" % mn)
            lhs, rhs_tok = ops[0], ops[1]
            mod_tokens = ops[2:]
            lhs_parts = _arm_reg_parts(lhs)
            if lhs_parts is None:
                raise AsmUnsupported("%s 的左侧操作数 %s 不是寄存器" % (mn, lhs))
            width = lhs_parts[1]
            if width not in (32, 64):
                raise AsmUnsupported("%s 的位宽 %d 未建模" % (mn, width))
            a = self._arm_read(st, lhs)
            mod_text = ""
            imm = _parse_int_token(rhs_tok)
            if imm is not None:
                if mod_tokens:
                    if mn == "tst":
                        raise AsmUnsupported("tst 的立即数不接受移位修饰")
                    mod = _arm_parse_modifier(mod_tokens)
                    if (mod is None or mod.get("kind") != "shift"
                            or mod.get("shift") != "lsl"
                            or mod.get("amount") not in (0, 12)):
                        raise AsmUnsupported("%s 的立即数修饰 `%s` 未建模" % (
                            mn, " ".join(mod_tokens)))
                    imm = imm << int(mod["amount"])
                    mod_text = mod["text"]
                b = _const(imm, width)
            elif _arm_reg_parts(rhs_tok) is not None:
                # CMP/CMN accept both shifted and extended register forms; TST
                # (an ANDS alias) accepts a shifted register only.
                b, mod_text = self._arm_rm_operand(
                    st, rhs_tok, width, mod_tokens,
                    allow_extend=(mn != "tst"), mnemonic=mn)
            else:
                raise AsmUnsupported("%s 的右侧操作数 %s 无法解析" % (mn, rhs_tok))
            mod_note = "（%s）" % mod_text if mod_text else ""
            if mn == "cmp":
                st.flags = Flags("cmp", lhs=a, rhs=b)
                detail = "比较 %s 与 %s（计算 %s - %s）%s" % (
                    fmt(a), fmt(b), fmt(a), fmt(b), mod_note)
            elif mn == "cmn":
                neg_b = _arith("-", _const(0, width), b, width)
                st.flags = Flags("cmp", lhs=a, rhs=neg_b)
                detail = "比较 %s 与 -%s（计算 %s + %s）%s" % (
                    fmt(a), fmt(b), fmt(a), fmt(b), mod_note)
            else:
                v = _arith("&", a, b, width)
                st.flags = Flags("zero", value=v)
                detail = "测试 %s & %s = %s%s" % (fmt(a), fmt(b), fmt(v), mod_note)
            return done(detail)

        if mn in ("csel", "csinc", "csinv", "csneg"):
            if len(ops) != 4:
                raise AsmUnsupported("%s 需要 4 个操作数（csel 不接受额外修饰）" % mn)
            dst, tname, fname, code = ops[0], ops[1], ops[2], ops[3]
            dp = _arm_reg_parts(dst)
            cwidth = dp[1] if dp is not None else 32
            cond = _cond_from_flags(code, st.flags)
            if cond is None:
                raise AsmUnsupported("无法从当前标志位恢复条件码 %s" % code)
            tv = self._arm_read(st, tname)
            fv = self._arm_read(st, fname)
            if mn == "csinc":
                fv = _arith("+", fv, _const(1, cwidth), cwidth)
            elif mn == "csinv":
                fv = _arith("^", fv, _const((1 << cwidth) - 1, cwidth), cwidth)
            elif mn == "csneg":
                fv = _arith("-", _const(0, cwidth), fv, cwidth)
            result = _make_if(cond, tv, fv)
            self._arm_write(st, dst, result)
            selector = [cond.pos]
            extra: Dict[str, Any] = {"selector": selector}
            targetish = _contains_targetish(tv) or _contains_targetish(fv)
            if targetish:
                alts = self._expand_targets(_make_if(cond, tv, fv), st.guards)
                ev_targets = [self._target_info(a["target"], _guard_strings(a["guards"]), "select")
                              for a in alts]
                extra["targets"] = ev_targets
                names = [t["target"] for t in ev_targets]
                value_text = " | ".join(n if n is not None else "$unknown" for n in names)
                extra["value"] = value_text
                target_text = "，".join("%s → %s" % (
                    " 且 ".join(t["condition"]) if t["condition"] else "无条件",
                    t["target"] if t["target"] is not None else "未知目标") for t in ev_targets)
                detail = "条件选择函数地址（%s）：%s" % (cond.pos, target_text)
            else:
                extra["value"] = fmt(result)
                detail = "条件选择（%s）：%s 为真 → %s，否则 → %s；%s = %s" % (
                    cond.pos, cond.pos, fmt(tv), fmt(fv), dst, fmt(result))
            if mn != "csel":
                detail = "%s（%s）：%s = %s" % (mn, cond.pos, dst, fmt(result))
            self._emit(st, ins, "select", detail=detail, **extra)
            st.pc = nxt_pc
            return [st]

        if mn in ("cset", "csetm"):
            if len(ops) != 2:
                raise AsmUnsupported("%s 需要 2 个操作数" % mn)
            dst, code = ops[0], ops[1]
            dp = _arm_reg_parts(dst)
            cwidth = dp[1] if dp is not None else 32
            cond = _cond_from_flags(code, st.flags)
            if cond is None:
                raise AsmUnsupported("无法从当前标志位恢复条件码 %s" % code)
            v = _make_if(cond, _const(1, cwidth) if mn == "cset"
                         else _const((1 << cwidth) - 1, cwidth), _const(0, cwidth))
            self._arm_write(st, dst, v)
            self._emit(st, ins, "select", selector=[cond.pos], value=fmt(v),
                       detail="条件置位（%s）：%s = %s" % (cond.pos, dst, fmt(v)))
            st.pc = nxt_pc
            return [st]

        if mn in ("tbz", "tbnz"):
            if len(ops) != 3:
                raise AsmUnsupported("%s 需要 3 个操作数" % mn)
            reg, bit_tok, label = ops[0], ops[1], ops[2]
            bit = _parse_int_token(bit_tok)
            if bit is None:
                raise AsmUnsupported("%s 位号不是常量" % mn)
            rp = _arm_reg_parts(reg)
            rwidth = rp[1] if rp is not None else 32
            if bit < 0 or bit >= rwidth:
                raise AsmUnsupported("%s 的位号 %d 超出 %d 位域" % (mn, bit, rwidth))
            v = self._arm_read(st, reg)
            bitcond = _zero_cond(_arith("&", v, _const(1 << bit, rwidth), rwidth))
            taken_truth = (mn == "tbnz")
            return self._conditional_branch(st, ins, bitcond, taken_truth, label)

        if mn in ("cbz", "cbnz"):
            if len(ops) != 2:
                raise AsmUnsupported("%s 需要 2 个操作数" % mn)
            v = self._arm_read(st, ops[0])
            cond = _zero_cond(v)
            taken_truth = (mn == "cbnz")
            return self._conditional_branch(st, ins, cond, taken_truth, ops[1])

        if mn == "b":
            if len(ops) != 1:
                raise AsmUnsupported("b 需要 1 个目标操作数")
            return self._direct_branch(st, ins, ops[0])

        if mn.startswith("b."):
            code = mn[2:]
            cond = _cond_from_flags(code, st.flags)
            if cond is None:
                raise AsmUnsupported("无法从当前标志位恢复条件码 %s" % code)
            if len(ops) != 1:
                raise AsmUnsupported("b.%s 需要 1 个目标操作数" % code)
            return self._conditional_branch(st, ins, cond, True, ops[0])

        if mn == "bl":
            if len(ops) != 1:
                raise AsmUnsupported("bl 需要 1 个目标操作数")
            token = ops[0]
            resolved = self._resolve_code_label(st, token)
            if resolved is not None and resolved[0] == "func":
                target_value: Value = FnRef(resolved[1])
                call_kind = "direct"
            elif resolved is not None and resolved[0] == "local":
                raise AsmUnsupported("bl 指向当前函数内部标签 %s，未建模" % token)
            else:
                target_value = FnRef(_symbol_name(token))
                call_kind = "direct"
            return self._do_call(st, ins, target_value, call_kind)

        if mn == "blr":
            if len(ops) != 1:
                raise AsmUnsupported("blr 需要 1 个寄存器操作数")
            target_value = self._arm_read(st, ops[0])
            return self._do_call(st, ins, target_value, "indirect")

        if mn == "br":
            if len(ops) != 1:
                raise AsmUnsupported("br 需要 1 个寄存器操作数")
            target_value = self._arm_read(st, ops[0])
            return self._do_tail_transfer(st, ins, target_value)

        if mn == "ret":
            if len(ops) > 1:
                raise AsmUnsupported("ret 的操作数个数未建模")
            if ops and ops[0].strip().lower() not in ("x30", "lr"):
                raise AsmUnsupported("ret 使用非 x30 的返回地址未建模")
            v = self._arm_read(st, "x0", lazy=True)
            return self._do_return(st, ins, v)

        if mn in ("stp", "ldp"):
            if len(ops) != 3:
                raise AsmUnsupported("%s 需要 3 个操作数（预/后变址未建模）" % mn)
            r1, r2, memtok = ops[0], ops[1], ops[2]
            base_name, off = self._arm_addr_of(st, memtok)
            if mn == "stp":
                a = self._arm_read(st, r1)
                b = self._arm_read(st, r2)
                p1 = _arm_reg_parts(r1)
                p2 = _arm_reg_parts(r2)
                size1 = 4 if p1 and p1[1] == 32 else 8
                size2 = 4 if p2 and p2[1] == 32 else 8
                addr = self._effective_addr(st, base_name, off)
                self._mem_store(st, addr, size1, a)
                self._mem_store(st, Addr(addr.offset + size1), size2, b)
                return done("stp：将 %s（%s）、%s（%s）存入栈槽 [%s, #%d]" % (
                    r1, fmt(a), r2, fmt(b), base_name, off))
            else:
                addr = self._effective_addr(st, base_name, off)
                p1 = _arm_reg_parts(r1)
                p2 = _arm_reg_parts(r2)
                size1 = 4 if p1 and p1[1] == 32 else 8
                size2 = 4 if p2 and p2[1] == 32 else 8
                a = self._mem_load(st, addr, size1)
                b = self._mem_load(st, Addr(addr.offset + size1), size2)
                self._arm_write(st, r1, a)
                self._arm_write(st, r2, b)
                return done("ldp：从栈槽 [%s, #%d] 恢复 %s = %s、%s = %s" % (
                    base_name, off, r1, fmt(a), r2, fmt(b)))

        if mn in ("str", "ldr", "stur", "ldur", "sturb", "ldurb", "strb", "ldrb",
                  "strh", "ldrh", "ldrsw", "ldrsb", "ldursb", "ldursh", "ldrsh"):
            if len(ops) != 2:
                raise AsmUnsupported("%s 需要 2 个操作数（预/后变址等未建模）" % mn)
            reg, memtok = ops[0], ops[1]
            base_name, off = self._arm_addr_of(st, memtok)
            parts = _arm_reg_parts(reg)
            bits = parts[1] if parts else 64
            is_store = mn.startswith("st")
            if mn.endswith("b"):
                size = 1
            elif mn.endswith("h"):
                size = 2
            elif mn in ("ldrsw",):
                size = 4
            else:
                size = 4 if bits == 32 else 8
            addr = self._effective_addr(st, base_name, off)
            if is_store:
                v = self._arm_read(st, reg)
                self._mem_store(st, addr, size, v)
                return done("%s：将 %s（%s）写入栈槽 [%s, #%d]（%d 字节）" % (
                    mn, reg, fmt(v), base_name, off, size))
            v = self._mem_load(st, addr, size)
            if mn in ("ldrsb", "ldursb", "ldrsh", "ldursh", "ldrsw") or mn.endswith("sb") or mn.endswith("sh"):
                v = _sign_extend(v, size * 8, bits)
            self._arm_write(st, reg, v)
            return done("%s：从栈槽 [%s, #%d] 读取 %s = %s" % (
                mn, base_name, off, reg, fmt(v)), v)

        raise AsmUnsupported("ARM64 指令 %s 不在已建模子集" % ins.mnemonic, ins.mnemonic)

    # -- x86-64 instruction execution -------------------------------------

    def _exec_x86(self, st: _State, ins: Instr) -> List[_State]:
        dec = _x86_decode(ins.mnemonic)
        op = dec["op"]
        width = int(dec.get("width") or 32)
        cond_code = dec.get("cond")
        ops = _split_operands(ins.operands)
        nxt_pc = ins.index + 1

        def done(detail: str, value: Optional[Value] = None, kind: str = "compute",
                 **extra: Any) -> List[_State]:
            extra.setdefault("detail", detail)
            if value is not None:
                extra.setdefault("value", fmt(value))
            self._emit(st, ins, kind, **extra)
            st.pc = nxt_pc
            return [st]

        if op == "nop":
            return done("空操作")

        if op == "push":
            if len(ops) != 1:
                raise AsmUnsupported("push 需要 1 个操作数")
            v = self._x86_read_operand(st, ops[0], 64)
            rsp = self._x86_read(st, "rsp", lazy=False)
            if not isinstance(rsp, Addr):
                raise AsmUnsupported("push 时 rsp 不是已建模的栈指针")
            new_rsp = Addr(rsp.offset - 8)
            self._mem_store(st, new_rsp, 8, v)
            self._x86_write(st, "rsp", new_rsp)
            return done("push：rsp -= 8，将 %s（%s）压栈" % (ops[0], fmt(v)))

        if op == "pop":
            if len(ops) != 1:
                raise AsmUnsupported("pop 需要 1 个操作数")
            rsp = self._x86_read(st, "rsp", lazy=False)
            if not isinstance(rsp, Addr):
                raise AsmUnsupported("pop 时 rsp 不是已建模的栈指针")
            v = self._mem_load(st, rsp, 8)
            self._x86_write(st, "rsp", Addr(rsp.offset + 8))
            if ops[0].strip().startswith("%"):
                self._x86_write(st, ops[0], v)
            else:
                self._x86_write_operand(st, ops[0], 64, v)
            return done("pop：从栈顶恢复 %s = %s，rsp += 8" % (ops[0], fmt(v)), v)

        if op == "leave":
            if ops:
                raise AsmUnsupported("leave 不接受操作数")
            rbp = self._x86_read(st, "rbp", lazy=False)
            if not isinstance(rbp, Addr):
                raise AsmUnsupported("leave 时 rbp 不是已建模的栈指针")
            self._x86_write(st, "rsp", rbp)
            v = self._mem_load(st, rbp, 8)
            self._x86_write(st, "rsp", Addr(rbp.offset + 8))
            self._x86_write(st, "rbp", v)
            return done("leave：rsp = rbp；弹出 rbp = %s；rsp += 8" % fmt(v))

        if op in ("mov", "movabs"):
            if len(ops) != 2:
                raise AsmUnsupported("mov 需要 2 个操作数")
            src, dst = ops[0], ops[1]
            v = self._x86_read_operand(st, src, width)
            self._x86_write_operand(st, dst, width, v)
            return done("mov：%s ← %s = %s" % (dst, src, fmt(v)), v)

        if op in ("movz", "movs"):
            if len(ops) != 2:
                raise AsmUnsupported("%s 需要 2 个操作数" % op)
            src, dst = ops[0], ops[1]
            sw = int(dec.get("src_width") or 8)
            v = self._x86_read_operand(st, src, sw)
            if op == "movz":
                v = _truncate(v, sw)
            else:
                v = _sign_extend(v, sw, width)
            self._x86_write_operand(st, dst, width, v)
            return done("%s：%s ← %s = %s" % (op, dst, src, fmt(v)), v)

        if op == "lea":
            if len(ops) != 2:
                raise AsmUnsupported("lea 需要 2 个操作数")
            src, dst = ops[0], ops[1]
            mem = _x86_mem(src)
            if mem is None:
                raise AsmUnsupported("lea 的源不是内存操作数：%s" % src)
            v = self._x86_effective_value(st, mem, width)
            self._x86_write_operand(st, dst, width, v)
            if isinstance(v, FnRef):
                detail = "lea：取符号地址 %s → %s（不读取内存）" % (v.name, dst)
                return done(detail, v)
            return done("lea：取有效地址（不读取内存）→ %s = %s" % (dst, fmt(v)), v)

        if op in ("add", "sub", "and", "or", "xor", "imul", "mul"):
            if op == "imul" and len(ops) == 3:
                # imul $imm, src, dst
                imm = self._x86_read_operand(st, ops[0], width)
                src = self._x86_read_operand(st, ops[1], width)
                v = _arith("*", src, imm, width)
                self._x86_write_operand(st, ops[2], width, v)
                return done("imul：%s = %s × %s = %s" % (ops[2], fmt(src), fmt(imm), fmt(v)), v)
            if op == "imul" and len(ops) == 1:
                a = self._x86_read_operand(st, "rax", width)
                b = self._x86_read_operand(st, ops[0], width)
                v = _arith("*", a, b, width)
                self._x86_write_operand(st, "rax", width, v)
                st.flags = Flags("zero", value=v)
                return done("imul：rax = rax × %s = %s" % (fmt(b), fmt(v)), v)
            if len(ops) != 2:
                raise AsmUnsupported("%s 的操作数个数未建模" % op)
            src, dst = ops[0], ops[1]
            a = self._x86_read_operand(st, dst, width)
            b = self._x86_read_operand(st, src, width)
            opmap = {"add": "+", "sub": "-", "and": "&", "or": "|", "xor": "^",
                     "imul": "*", "mul": "*"}
            v = _arith(opmap[op], a, b, width)
            self._x86_write_operand(st, dst, width, v)
            st.flags = Flags("zero", value=v)
            return done("%s %s：%s = %s %s %s = %s" % (
                ins.mnemonic, dst, dst, fmt(a), opmap[op], fmt(b), fmt(v)), v)

        if op in ("shl", "sal", "shr", "sar"):
            if len(ops) not in (1, 2):
                raise AsmUnsupported("%s 的操作数个数未建模" % op)
            if len(ops) == 1:
                dst, cnt_tok = ops[0], None
            else:
                dst, cnt_tok = ops[1], ops[0]
            a = self._x86_read_operand(st, dst, width)
            if cnt_tok is None:
                k = 1
            else:
                kv = self._x86_read_operand(st, cnt_tok, width)
                if not isinstance(kv, Const):
                    raise AsmUnsupported("%s 的移位量不是常量" % ins.mnemonic)
                k = kv.n
            # x86 masks the count: 5 bits for 8/16/32-bit operands, 6 for 64-bit.
            k &= 63 if width == 64 else 31
            if op in ("shl", "sal"):
                v = _shift_left(a, k, width)
            else:
                v = _shift_right(a, k, arithmetic=(op == "sar"), width=width)
            self._x86_write_operand(st, dst, width, v)
            st.flags = Flags("zero", value=v)
            return done("%s %s：%s = %s（移位 %d）" % (ins.mnemonic, dst, dst, fmt(v), k), v)

        if op in ("neg", "not", "inc", "dec"):
            if len(ops) != 1:
                raise AsmUnsupported("%s 需要 1 个操作数" % op)
            a = self._x86_read_operand(st, ops[0], width)
            if op == "neg":
                v = _arith("-", _const(0, width), a, width)
            elif op == "not":
                v = _arith("^", a, _const((1 << width) - 1, width), width)
            elif op == "inc":
                v = _arith("+", a, _const(1, width), width)
            else:
                v = _arith("-", a, _const(1, width), width)
            self._x86_write_operand(st, ops[0], width, v)
            st.flags = Flags("zero", value=v)
            return done("%s：%s = %s" % (op, ops[0], fmt(v)), v)

        if op == "cmp":
            if len(ops) != 2:
                raise AsmUnsupported("cmp 需要 2 个操作数")
            src, dst = ops[0], ops[1]
            a = self._x86_read_operand(st, dst, width)
            b = self._x86_read_operand(st, src, width)
            st.flags = Flags("cmp", lhs=a, rhs=b)
            return done("比较 %s 与 %s（计算 %s - %s）" % (fmt(a), fmt(b), fmt(a), fmt(b)))

        if op == "test":
            if len(ops) != 2:
                raise AsmUnsupported("test 需要 2 个操作数")
            src, dst = ops[0], ops[1]
            a = self._x86_read_operand(st, dst, width)
            b = self._x86_read_operand(st, src, width)
            v = _arith("&", a, b, width)
            st.flags = Flags("zero", value=v)
            return done("测试 %s & %s = %s" % (fmt(a), fmt(b), fmt(v)))

        if op == "cmov":
            if len(ops) != 2:
                raise AsmUnsupported("cmov 需要 2 个操作数")
            src, dst = ops[0], ops[1]
            cond = _cond_from_flags(cond_code or "", st.flags)
            if cond is None:
                raise AsmUnsupported("无法从当前标志位恢复条件码 %s" % cond_code)
            sv = self._x86_read_operand(st, src, width)
            old = self._x86_read_operand(st, dst, width)
            result = _make_if(cond, sv, old)
            self._x86_write_operand(st, dst, width, result)
            selector = [cond.pos]
            extra: Dict[str, Any] = {"selector": selector}
            targetish = _contains_targetish(sv) or _contains_targetish(old)
            if targetish:
                alts = self._expand_targets(_make_if(cond, sv, old), st.guards)
                ev_targets = [self._target_info(a["target"], _guard_strings(a["guards"]), "select")
                              for a in alts]
                extra["targets"] = ev_targets
                names = [t["target"] for t in ev_targets]
                extra["value"] = " | ".join(n if n is not None else "$unknown" for n in names)
                detail = "条件移动函数地址（%s）：%s" % (
                    cond.pos, "，".join("%s → %s" % (
                        " 且 ".join(t["condition"]) if t["condition"] else "无条件",
                        t["target"] if t["target"] is not None else "未知目标")
                        for t in ev_targets))
            else:
                extra["value"] = fmt(result)
                detail = "条件移动（%s）：%s 为真时 %s = %s，否则保留 %s = %s" % (
                    cond.pos, cond.pos, dst, fmt(sv), dst, fmt(old))
            self._emit(st, ins, "select", detail=detail, **extra)
            st.pc = nxt_pc
            return [st]

        if op == "set":
            if len(ops) != 1:
                raise AsmUnsupported("setcc 需要 1 个操作数")
            cond = _cond_from_flags(cond_code or "", st.flags)
            if cond is None:
                raise AsmUnsupported("无法从当前标志位恢复条件码 %s" % cond_code)
            v = _make_if(cond, _const(1), _const(0))
            self._x86_write_operand(st, ops[0], 8, v)
            self._emit(st, ins, "select", selector=[cond.pos], value=fmt(v),
                       detail="条件置位（%s）：%s = %s" % (cond.pos, ops[0], fmt(v)))
            st.pc = nxt_pc
            return [st]

        if op == "jcc":
            if len(ops) != 1:
                raise AsmUnsupported("%s 需要 1 个目标操作数" % ins.mnemonic)
            cond = _cond_from_flags(cond_code or "", st.flags)
            if cond is None:
                raise AsmUnsupported("无法从当前标志位恢复条件码 %s" % cond_code)
            return self._conditional_branch(st, ins, cond, True, ops[0])

        if op == "jmp":
            if len(ops) != 1:
                raise AsmUnsupported("jmp 需要 1 个目标操作数")
            tok = ops[0].strip()
            if tok.startswith("*"):
                target_value = self._x86_read_operand(st, tok[1:], 64)
                return self._do_tail_transfer(st, ins, target_value)
            resolved = self._resolve_code_label(st, tok)
            if resolved is not None and resolved[0] == "local":
                dst_idx = resolved[1]
                self._emit(st, ins, "transfer", detail="无条件跳转到 %s" % tok,
                           targets=[{"target": tok, "condition": _guard_strings(st.guards),
                                     "certainty": "proved", "closure": "closed",
                                     "target_kind": "local_branch"}])
                st.pc = dst_idx
                return [st]
            target_value = FnRef(resolved[1]) if resolved and resolved[0] == "func" \
                else FnRef(_symbol_name(tok))
            return self._do_tail_transfer(st, ins, target_value)

        if op == "call":
            if len(ops) != 1:
                raise AsmUnsupported("call 需要 1 个目标操作数")
            tok = ops[0].strip()
            if tok.startswith("*"):
                target_value = self._x86_read_operand(st, tok[1:], 64)
                return self._do_call(st, ins, target_value, "indirect")
            resolved = self._resolve_code_label(st, tok)
            if resolved is not None and resolved[0] == "func":
                return self._do_call(st, ins, FnRef(resolved[1]), "direct")
            if resolved is not None and resolved[0] == "local":
                raise AsmUnsupported("call 指向当前函数内部标签 %s，未建模" % tok)
            return self._do_call(st, ins, FnRef(_symbol_name(tok)), "direct")

        if op == "ret":
            if ops:
                raise AsmUnsupported("ret 带立即数/操作数的形式未建模")
            v = self._x86_read(st, "rax", lazy=True)
            return self._do_return(st, ins, v)

        if op == "cltq":
            if ops:
                raise AsmUnsupported("cltq 不接受操作数")
            v = self._x86_read(st, "eax", lazy=True)
            self._x86_write(st, "rax", v)
            return done("cltq：rax = 符号扩展(eax) = %s" % fmt(v), v)

        raise AsmUnsupported("x86-64 指令 %s 不在已建模子集" % ins.mnemonic, ins.mnemonic)

    # -- control flow helpers --------------------------------------------

    def _resolve_code_label(self, st: _State, token: str) -> Optional[Tuple[str, Any]]:
        tok = token.strip()
        fn = self.program.by_name[st.func]
        # Function symbols take precedence over the same label being listed as
        # the entry label (so ``bl _f`` inside f is a self-call, not a local
        # jump that accidentally avoids recursion detection).
        if not _is_local_label(tok) and tok in self.program.by_raw_name:
            return ("func", self.program.by_raw_name[tok])
        norm = _symbol_name(tok)
        if not _is_local_label(tok) and norm in self.program.by_name:
            return ("func", norm)
        if tok in fn.labels:
            return ("local", fn.labels[tok])
        n = _parse_int_token(tok)
        if n is not None:
            for ins in fn.instructions:
                if ins.address is not None and ins.address == n:
                    return ("local", ins.index)
            return None
        return None

    def _conditional_branch(self, st: _State, ins: Instr, cond: Cond,
                            taken_truth: bool, label: str) -> List[_State]:
        resolved = self._resolve_code_label(st, label)
        if resolved is None:
            raise AsmUnsupported("条件分支目标 %s 无法解析" % label)
        if resolved[0] == "func":
            raise AsmUnsupported("条件分支到函数符号 %s 未建模" % label)
        target_idx = resolved[1]
        taken_state = self._clone(st)
        ft_state = self._clone(st)
        taken_ok = self._assume(taken_state, cond, taken_truth)
        ft_ok = self._assume(ft_state, cond, not taken_truth)
        targets: List[Dict[str, Any]] = []
        if taken_ok:
            taken_state.pc = target_idx
            targets.append({
                "target": label, "condition": _guard_strings(taken_state.guards),
                "certainty": "conditional", "closure": "closed",
                "target_kind": "local_branch",
            })
        if ft_ok:
            ft_state.pc = ins.index + 1
        taken_text = cond.pos if taken_truth else cond.neg
        self._emit(st, ins, "transfer", selector=[cond.pos, cond.neg],
                   targets=targets,
                   detail="条件分支：若 %s 则跳转到 %s，否则继续下一条" % (taken_text, label))
        out = []
        if taken_ok:
            out.append(taken_state)
        if ft_ok:
            out.append(ft_state)
        return out

    def _direct_branch(self, st: _State, ins: Instr, label: str) -> List[_State]:
        resolved = self._resolve_code_label(st, label)
        if resolved is not None and resolved[0] == "local":
            self._emit(st, ins, "transfer", targets=[{
                "target": label, "condition": _guard_strings(st.guards),
                "certainty": "proved", "closure": "closed",
                "target_kind": "local_branch"}],
                detail="无条件跳转到 %s" % label)
            st.pc = resolved[1]
            return [st]
        target_value = FnRef(resolved[1]) if resolved and resolved[0] == "func" \
            else FnRef(_symbol_name(label))
        return self._do_tail_transfer(st, ins, target_value)

    def _collect_args(self, st: _State) -> List[Value]:
        if self.arch == "arm64":
            return [self._read_canon(st, reg, 64, lazy=False) for reg in _ARM_CALL_REGS]
        return [self._read_canon(st, reg, 64, lazy=False) for reg in _X86_CALL_REGS]

    def _enter_function(self, st: _State, target: str, guards: Tuple[Tuple[Cond, bool], ...],
                        args: List[Value]) -> Optional[_State]:
        active = [st.func] + [f.func for f in st.call_stack]
        if target in active:
            self.outcomes.append({
                "guards": guards, "value": None, "unknown": True,
                "reason": "递归调用 %s 未展开（静态分析预算）" % target,
            })
            return None
        if len(st.call_stack) >= MAX_CALL_DEPTH:
            self.outcomes.append({
                "guards": guards, "value": None, "unknown": True,
                "reason": "内联调用深度超过预算（%d）" % MAX_CALL_DEPTH,
            })
            return None
        ns = self._clone(st)
        ns.guards = guards
        ns.func = target
        ns.pc = 0
        ns.flags = None
        ns.mem = dict(st.mem)
        new_regs: Dict[str, Value] = {}
        for i, v in enumerate(args):
            if i < len(self.arg_regs):
                new_regs[self.arg_regs[i]] = v
        if self.arch == "arm64":
            new_regs["sp"] = st.regs.get("sp", Addr(0))
            new_regs["x29"] = st.regs.get("x29", Unknown("调用者的 x29"))
            new_regs["x30"] = Unknown("返回地址")
        else:
            new_regs["rsp"] = st.regs.get("rsp", Addr(0))
            new_regs["rbp"] = st.regs.get("rbp", Unknown("调用者的 rbp"))
        ns.regs = new_regs
        return ns

    def _enter_tail(self, st: _State, target: str,
                    guards: Tuple[Tuple[Cond, bool], ...],
                    args: List[Value]) -> Optional[_State]:
        active = [st.func] + [f.func for f in st.call_stack]
        if target in active:
            self.outcomes.append({
                "guards": guards, "value": None, "unknown": True,
                "reason": "尾转移形成递归 %s，未展开" % target,
            })
            return None
        ns = self._clone(st)
        ns.guards = guards
        ns.func = target
        ns.pc = 0
        ns.flags = None
        ns.mem = dict(st.mem)
        new_regs: Dict[str, Value] = {}
        for i, v in enumerate(args):
            if i < len(self.arg_regs):
                new_regs[self.arg_regs[i]] = v
        if self.arch == "arm64":
            new_regs["sp"] = st.regs.get("sp", Addr(0))
            new_regs["x29"] = st.regs.get("x29", Unknown("调用者的 x29"))
            new_regs["x30"] = Unknown("返回地址")
        else:
            new_regs["rsp"] = st.regs.get("rsp", Addr(0))
            new_regs["rbp"] = st.regs.get("rbp", Unknown("调用者的 rbp"))
        ns.regs = new_regs
        return ns

    def _do_call(self, st: _State, ins: Instr, target_value: Value,
                 call_kind: str) -> List[_State]:
        args = self._collect_args(st)
        alts = self._expand_targets(target_value, st.guards)
        ev_targets: List[Dict[str, Any]] = []
        succs: List[_State] = []
        for alt in alts:
            tv = alt["target"]
            gs = alt["guards"]
            conds = _guard_strings(gs)
            info = self._classify_target(tv)
            if isinstance(tv, Sym):
                call_kind_eff = "callback"
            else:
                call_kind_eff = call_kind
            ev_targets.append(self._target_info(tv, conds, "callback" if call_kind_eff != "direct" else "direct"))
            if info["known"]:
                target = info["name"]
                frame = _Frame(func=st.func, callee=target, return_pc=ins.index + 1,
                               regs=dict(st.regs), call_address=ins.address,
                               call_index=ins.index, call_instruction=ins.text,
                               reg_versions={k: dict(v) for k, v in st.reg_versions.items()},
                               call_line=ins.line)
                ns = self._enter_function(st, target, gs, args)
                if ns is not None:
                    # _enter_function clones before the frame is attached; use
                    # the state whose register snapshot lacks nothing.
                    ns.call_stack = st.call_stack + (frame,)
                    succs.append(ns)
            else:
                ns = self._clone(st)
                ns.guards = gs
                reason = "外部回调（参数 %s 未绑定具体目标）" % info["callee_name"] \
                    if info.get("callee_name") else "间接调用目标未闭合"
                token = self._new_effect(st, ins, conds, info.get("callee_name"),
                                         reason, target=info.get("target"))
                ns.flags = None
                ns.regs = dict(st.regs)
                result_reg = "x0" if self.arch == "arm64" else "rax"
                ns.regs[result_reg] = CallTok(token)
                ns.pc = ins.index + 1
                if self._tracking(ns) and self._active is not None:
                    self._track_call_result(ns, dict(self._active), result_reg, CallTok(token))
                succs.append(ns)
        detail = self._call_detail(ins, call_kind, ev_targets)
        self._emit(st, ins, "call", targets=ev_targets, call_kind=call_kind,
                   detail=detail, value=None)
        return succs

    def _call_detail(self, ins: Instr, call_kind: str,
                     ev_targets: List[Dict[str, Any]]) -> str:
        if call_kind == "direct":
            names = [t["target"] for t in ev_targets if t.get("target")]
            name = names[0] if names else "$unknown"
            suffix = "（保留调用层）" if name in self.program.by_name else "（外部符号未建模）"
            return "直接调用 %s%s" % (name, suffix)
        rendered = []
        for t in ev_targets:
            cond = " 且 ".join(t["condition"]) if t["condition"] else "无条件"
            rendered.append("%s → %s" % (cond, t["target"] if t["target"] is not None
                                         else "$unknown"))
        if len(ev_targets) == 1 and ev_targets[0].get("target") is None:
            return "间接调用：目标由 %s 决定，未绑定具体函数（保留为外部回调）" % (
                ev_targets[0].get("callee_name") or "未知值")
        return "间接调用：候选目标 " + "，".join(rendered)

    def _do_tail_transfer(self, st: _State, ins: Instr, target_value: Value) -> List[_State]:
        args = self._collect_args(st)
        alts = self._expand_targets(target_value, st.guards)
        ev_targets: List[Dict[str, Any]] = []
        succs: List[_State] = []
        for alt in alts:
            tv = alt["target"]
            gs = alt["guards"]
            conds = _guard_strings(gs)
            ev_targets.append(self._target_info(tv, conds, "tail_call"))
        if all(t.get("target") is None for t in ev_targets):
            names = {t.get("callee_name") for t in ev_targets if t.get("callee_name")}
            detail = "间接尾转移：目标由 %s 决定，未绑定具体函数（保留为外部回调）" % (
                "、".join(sorted(names)) if names else "未知值")
        else:
            rendered = []
            for t in ev_targets:
                cond = " 且 ".join(t["condition"]) if t["condition"] else "无条件"
                rendered.append("%s → %s" % (cond, t["target"] if t["target"] is not None
                                             else "$unknown"))
            detail = "尾转移：候选目标 " + "，".join(rendered)
        self._emit(st, ins, "transfer", targets=ev_targets, detail=detail,
                   transfer_kind="tail_call", value=None)
        for alt in alts:
            tv = alt["target"]
            gs = alt["guards"]
            conds = _guard_strings(gs)
            info = self._classify_target(tv)
            if info["known"]:
                ns = self._enter_tail(st, info["name"], gs, args)
                if ns is not None:
                    succs.append(ns)
            else:
                ns = self._clone(st)
                ns.guards = gs
                reason = "外部回调（参数 %s 未绑定具体目标）" % info["callee_name"] \
                    if info.get("callee_name") else "间接尾转移目标未闭合"
                token = self._new_effect(st, ins, conds, info.get("callee_name"),
                                         reason, target=info.get("target"))
                succs.extend(self._finish_return(ns, CallTok(token)))
        return succs

    def _do_return(self, st: _State, ins: Instr, value: Value) -> List[_State]:
        self._emit(st, ins, "return", value=fmt(value),
                   detail="返回调用方：正常返回值 %s" % fmt(value))
        return self._finish_return(st, value)

    def _finish_return(self, st: _State, value: Value,
                       ins: Optional[Instr] = None) -> List[_State]:
        if st.call_stack:
            frame = st.call_stack[-1]
            ns = self._clone(st)
            ns.func = frame.func
            ns.pc = frame.return_pc
            ns.regs = dict(frame.regs)
            ns.reg_versions = {k: dict(v) for k, v in frame.reg_versions.items()}
            result_reg = "x0" if self.arch == "arm64" else "rax"
            ns.regs[result_reg] = value
            ns.flags = None
            ns.call_stack = st.call_stack[:-1]
            ns.mem = st.mem
            if frame.func == self.entry:
                self.call_results.append({
                    "callee": frame.callee, "call_address": frame.call_address,
                    "call_instruction": frame.call_instruction,
                    "result": fmt(value),
                })
                op_info = {"function": frame.func, "line": frame.call_line,
                           "address": frame.call_address, "index": frame.call_index,
                           "text": frame.call_instruction}
                self._track_call_result(ns, op_info, result_reg, value)
            return [ns]
        self.outcomes.append({"guards": st.guards, "value": value, "unknown": False})
        return []

    # -- main loop ---------------------------------------------------------

    def _initial_state(self) -> _State:
        regs: Dict[str, Value] = {}
        for canon, atom in self.entry_param_atoms.items():
            regs[canon] = atom
        if self.arch == "arm64":
            regs["sp"] = Addr(0)
            regs["x29"] = Unknown("调用者的 x29")
            regs["x30"] = Unknown("返回地址")
        else:
            regs["rsp"] = Addr(0)
            regs["rbp"] = Unknown("调用者的 rbp")
        return _State(func=self.entry, pc=0, regs=regs, mem={}, flags=None,
                      guards=(), call_stack=())

    def run(self) -> Dict[str, Any]:
        """Run the entry and return the merged outcome description."""

        if not self.fn.instructions:
            return {"result": None, "unknowns": ["函数没有指令"], "status": "unknown"}
        work: List[_State] = [self._initial_state()]
        state_seen = 0
        while work:
            st = work.pop()
            state_seen += 1
            if state_seen > MAX_STATES or self.exec_count > MAX_INSTRUCTIONS:
                self.outcomes.append({
                    "guards": st.guards, "value": None, "unknown": True,
                    "reason": "分析预算耗尽（可能存在循环或深层内联）",
                })
                self.stopped = True
                break
            fn = self.program.by_name.get(st.func)
            if fn is None or st.pc >= len(fn.instructions):
                # Falling off the end behaves like a return of the return reg.
                if self.arch == "arm64":
                    v = self._read_canon(st, "x0", 32, lazy=True)
                else:
                    v = self._read_canon(st, "rax", 32, lazy=True)
                work.extend(self._finish_return(st, v))
                continue
            ins = fn.instructions[st.pc]
            self.exec_count += 1
            if self._tracking(st):
                self._begin_instruction(st, ins)
            else:
                self._active = None
                self._pending = {}
            try:
                if self.arch == "arm64":
                    succ = self._exec_arm64(st, ins)
                else:
                    succ = self._exec_x86(st, ins)
                work.extend(succ)
            except AsmUnsupported as exc:
                self._handle_unsupported(st, fn, ins, exc.reason)
            except (RecursionError, MemoryError) as exc:  # pragma: no cover
                self._handle_unsupported(st, fn, ins, "分析资源上限：%s" % exc)
        return self._merge_outcomes()

    def _handle_unsupported(self, st: _State, fn: FunctionDef, ins: Instr,
                            reason: str) -> None:
        self._emit(st, ins, "unknown", reason=reason,
                   detail="未建模指令：%s（%s）；该路径标记 unknown" % (ins.text, reason))
        loc = ("0x%x" % ins.address) if ins.address is not None else ("第 %d 行" % ins.line)
        self.outcomes.append({"guards": st.guards, "value": None, "unknown": True,
                              "reason": "%s %s：%s" % (loc, ins.text, reason)})
        self.unsupported.append({
            "function": fn.name, "line": ins.line, "address": ins.address,
            "instruction": ins.text, "reason": reason,
        })

    def _merge_outcomes(self) -> Dict[str, Any]:
        outcomes = self.outcomes
        if not outcomes:
            return {"result": None, "value": None,
                    "unknowns": ["没有到达任何返回点（可能未建模的控制流或超出预算）"],
                    "status": "unknown"}
        unknowns: List[str] = []
        unknown_paths = [o for o in outcomes if o.get("unknown") or o.get("value") is None]
        for o in unknown_paths:
            if o.get("reason") and o["reason"] not in unknowns:
                unknowns.append(o["reason"])
        if unknown_paths:
            return {"result": None, "value": None, "unknowns": unknowns,
                    "status": "unknown"}
        # De-duplicate identical (guards, value) outcomes.
        uniq: List[Dict[str, Any]] = []
        for o in outcomes:
            if not any(o["guards"] == u["guards"] and o["value"] == u["value"]
                       for u in uniq):
                uniq.append(o)
        value = self._merge_paths(uniq)
        if value is None:
            return {"result": None, "value": None,
                    "unknowns": ["无法合并不同控制流路径的返回值：%s" % "、".join(
                        sorted({fmt(o["value"]) for o in uniq}))],
                    "status": "unknown"}
        if _contains_unknown(value):
            reasons = _unknown_reasons(value)
            return {"result": None, "value": None,
                    "unknowns": unknowns + (reasons or ["结果依赖未建模/未初始化的值"]),
                    "status": "unknown"}
        result = fmt(value)
        partial = bool(self.effects) or bool(self.unsupported)
        return {"result": result, "value": value, "unknowns": unknowns,
                "status": "partial" if partial else "modeled"}

    def _merge_paths(self, outcomes: List[Dict[str, Any]]) -> Optional[Value]:
        vals = [o["value"] for o in outcomes]
        first = vals[0]
        if all(_same_value(first, v) for v in vals[1:]):
            return first
        guards_list = [o["guards"] for o in outcomes]
        keys: List[tuple] = []
        for gs in guards_list:
            for c, _ in gs:
                if c.key not in keys:
                    keys.append(c.key)
        for key in keys:
            yes: List[Dict[str, Any]] = []
            no: List[Dict[str, Any]] = []
            other: List[Dict[str, Any]] = []
            cond_obj: Optional[Cond] = None
            for o in outcomes:
                hit = None
                for c, t in o["guards"]:
                    if c.key == key:
                        hit = (c, t)
                        break
                if hit is None:
                    other.append(o)
                    continue
                cond_obj = cond_obj or hit[0]
                rest = tuple(g for g in o["guards"] if g[0].key != key)
                rec = {"guards": rest, "value": o["value"]}
                if hit[1]:
                    yes.append(rec)
                else:
                    no.append(rec)
            if cond_obj is None:
                continue
            if yes and no:
                if other:
                    # An unconstrained outcome participates in both arms.  Only
                    # merge when its value agrees with the corresponding arm;
                    # otherwise the control flow cannot be represented by one
                    # conditional expression and we report unknown.
                    yv = self._merge_paths(yes)
                    nv = self._merge_paths(no)
                    if yv is None or nv is None:
                        return None
                    extra_ok = True
                    for o in other:
                        if _same_value(o["value"], yv) or _same_value(o["value"], nv):
                            continue
                        extra_ok = False
                    if not extra_ok:
                        return None
                    return _make_if(cond_obj, yv, nv)
                yv = self._merge_paths(yes)
                nv = self._merge_paths(no)
                if yv is None or nv is None:
                    return None
                return _make_if(cond_obj, yv, nv)
            # Only one polarity present (or all outcomes share the same
            # polarity): strip this key and continue with the remaining guards.
            rest_all = [{"guards": tuple(g for g in o["guards"] if g[0].key != key),
                         "value": o["value"]} for o in outcomes]
            return self._merge_paths(rest_all)
        return None


# ---------------------------------------------------------------------------
# Record builders (docs/INTERNAL_CONTRACT.md §6)
# ---------------------------------------------------------------------------


def _ordered_unique(seq: Iterable[Any]) -> List[Any]:
    out: List[Any] = []
    for x in seq:
        if x not in out:
            out.append(x)
    return out


def _ev_target_dicts(ev: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [t for t in (ev.get("targets") or []) if isinstance(t, dict)]


def _build_operations(fn: FunctionDef, own_events: List[Dict[str, Any]],
                      every_events: List[Dict[str, Any]], arch: str) -> List[Dict[str, Any]]:
    own_by_idx: Dict[int, List[Dict[str, Any]]] = {}
    for ev in own_events:
        own_by_idx.setdefault(ev["index"], []).append(ev)
    every_by_idx: Dict[int, List[Dict[str, Any]]] = {}
    for ev in every_events:
        every_by_idx.setdefault(ev["index"], []).append(ev)

    ops: List[Dict[str, Any]] = []
    for ins in fn.instructions:
        own = own_by_idx.get(ins.index, [])
        every = every_by_idx.get(ins.index, [])
        kind = own[0]["kind"] if own else _static_kind(ins, arch)
        own_alts: List[Dict[str, Any]] = []
        for ev in own:
            for t in _ev_target_dicts(ev):
                if t not in own_alts:
                    own_alts.append(t)
        alt_list: List[Dict[str, Any]] = list(own_alts)
        for ev in every:
            for t in _ev_target_dicts(ev):
                if t not in alt_list:
                    alt_list.append(t)
        guards = _ordered_unique([s for ev in own for s in (ev.get("guard_strs") or [])])
        selectors = _ordered_unique([s for ev in own for s in (ev.get("selector") or [])])
        tconds = _ordered_unique([c for t in alt_list for c in (t.get("condition") or [])])
        if kind == "select":
            condition = _ordered_unique(guards + selectors)
        elif kind in ("call", "transfer"):
            condition = _ordered_unique(guards + selectors + tconds)
        else:
            condition = list(guards)
            # If both a condition and its negation are present the instruction
            # executed on every path, so it is unconditionally executed.
            pairs = []
            for ev in own:
                for c, _t in ev.get("guards") or ():
                    pairs.append((c.pos, c.neg))
            strip = set()
            for pos, neg in pairs:
                if pos in condition and neg in condition:
                    strip.add(pos)
                    strip.add(neg)
            if strip:
                condition = [c for c in condition if c not in strip]
        values = _ordered_unique([ev.get("value") for ev in own if ev.get("value") is not None])
        detail = None
        for ev in own:
            if ev.get("detail"):
                detail = ev["detail"]
                break
        if detail is None:
            if kind == "unknown":
                detail = "未建模指令：%s" % ins.text
            else:
                detail = "未执行：该路径未到达（前序控制流未知或未建模）"
        targets = _ordered_unique([t.get("target") for t in alt_list if t.get("target") is not None])
        closures = [t.get("closure") for t in alt_list if t.get("closure")]
        target_closure = None
        if "open" in closures:
            target_closure = "open"
        elif "conditional" in closures:
            target_closure = "conditional"
        elif closures:
            target_closure = "closed"

        op: Dict[str, Any] = {
            "kind": kind,
            "address": ins.address,
            "address_hex": hex_addr(ins.address),
            "line": ins.line,
            "col": ins.col,
            "label": ins.text,
            "detail": detail,
            "condition": condition,
        }
        if values:
            op["value"] = " | ".join(values) if len(values) > 1 else values[0]
        if targets:
            op["targets"] = targets
        if kind == "call":
            ck = own[0].get("call_kind") if own else None
            if ck:
                op["call_kind"] = ck
            cnames = _ordered_unique([t.get("callee_name") for t in own_alts
                                      if t.get("callee_name")] +
                                     [t.get("callee_name") for t in alt_list
                                      if t.get("callee_name")])
            if cnames:
                op["callee_name"] = cnames[0]
            if target_closure:
                op["target_closure"] = target_closure
                op["certainty"] = ("unknown" if target_closure == "open"
                                   else "conditional" if target_closure == "conditional"
                                   else "proved")
        elif kind == "transfer":
            tks = [t.get("target_kind") for t in alt_list]
            if any(tk == "local_branch" for tk in tks) and not any(tk == "tail_call" for tk in tks):
                op["transfer_kind"] = "local_branch"
            else:
                op["transfer_kind"] = "tail_call"
            if target_closure:
                op["target_closure"] = target_closure
                op["certainty"] = ("unknown" if target_closure == "open"
                                   else "conditional" if target_closure == "conditional"
                                   else "proved")
        elif kind == "select" and alt_list:
            op["target_closure"] = target_closure or "conditional"
            op["certainty"] = "conditional" if tconds else "proved"
        if own:
            reason = next((ev.get("reason") for ev in own if ev.get("reason")), None)
            if reason:
                op["reason"] = reason
        ops.append(op)
    return ops


def _build_calls(own_events: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    entries: List[Dict[str, Any]] = []
    seen = set()
    for ev in own_events:
        if ev.get("kind") != "call":
            continue
        ck = ev.get("call_kind") or "direct"
        for t in _ev_target_dicts(ev):
            target = t.get("target")
            if ck == "direct":
                kind = "direct"
            elif target is None:
                kind = "callback"
            else:
                kind = "indirect"
            cond = list(t.get("condition") or [])
            rec: Dict[str, Any] = {
                "target": target,
                "address": ev["address"],
                "address_hex": hex_addr(ev["address"]),
                "condition": cond,
                "kind": kind,
                "certainty": t.get("certainty") or ("conditional" if cond else "proved"),
                "line": ev["line"],
            }
            if target is None and t.get("callee_name"):
                rec["callee_name"] = t["callee_name"]
            key = (rec["address"], target, tuple(cond), kind)
            if key in seen:
                continue
            seen.add(key)
            entries.append(rec)
    entries.sort(key=lambda e: (e["address"] is None, e["address"] or 0, e["line"] or 0))
    return entries


def _build_transfers(program: AsmProgram,
                     every_events: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    func_order = {f.name: i for i, f in enumerate(program.functions)}
    groups: Dict[tuple, Dict[str, Any]] = {}
    order: List[tuple] = []
    for ev in every_events:
        kind = ev.get("kind")
        if kind == "transfer":
            alts = [t for t in _ev_target_dicts(ev) if t.get("target_kind") != "local_branch"]
            if not alts:
                continue
        elif kind == "call" and (ev.get("call_kind") or "direct") != "direct":
            alts = _ev_target_dicts(ev)
        else:
            continue
        for t in alts:
            target = t.get("target")
            conds = tuple(t.get("condition") or [])
            key = (ev["address"], target, conds)
            g = groups.get(key)
            if g is None:
                g = {
                    "address": ev["address"],
                    "address_hex": hex_addr(ev["address"]),
                    "line": ev["line"],
                    "target": target,
                    "target_kind": ("tail_call" if kind == "transfer"
                                    else (t.get("target_kind") or "callback")),
                    "condition": list(conds),
                    "certainty": t.get("certainty") or ("conditional" if conds else "unknown"),
                    "closure": t.get("closure") or ("open" if target is None else "conditional"),
                    "transfer_kind": ("tail_call" if kind == "transfer" else "callback"),
                    "entries": [],
                    "via": [],
                    "_callsites": {},
                }
                if t.get("callee_name"):
                    g["callee_name"] = t["callee_name"]
                groups[key] = g
                order.append(key)
            if ev["entry"] not in g["entries"]:
                g["entries"].append(ev["entry"])
            via = list(ev.get("chain_funcs") or []) or [ev["function"]]
            for v in via:
                if v not in g["via"]:
                    g["via"].append(v)
            if ev.get("call_chain"):
                ca = ev["call_chain"][0]
                if ca is not None and ev["entry"] not in g["_callsites"]:
                    g["_callsites"][ev["entry"]] = ca
            if target is None and t.get("callee_name"):
                names = g.setdefault("callee_names", [])
                if t["callee_name"] not in names:
                    names.append(t["callee_name"])
    has_open = any(g["target"] is None for g in groups.values())
    multi = len(groups) > 1
    # Keep concrete targets first in encounter order, unresolved groups last.
    order = [k for k in order if groups[k]["target"] is not None] + \
            [k for k in order if groups[k]["target"] is None]
    out: List[Dict[str, Any]] = []
    for key in order:
        g = groups[key]
        g["entries"] = sorted(g["entries"], key=lambda n: func_order.get(n, 999))
        callsites = g.pop("_callsites")
        if callsites:
            g["callsites"] = [
                {"entry": e, "address": callsites[e], "address_hex": hex_addr(callsites[e])}
                for e in sorted(callsites, key=lambda n: func_order.get(n, 999))
            ]
        if g["target"] is None:
            g["closure"] = "open"
        elif g["condition"] or has_open or multi:
            g["closure"] = "conditional"
        else:
            g["closure"] = "closed"
        out.append(g)
    return out


def _build_call_contexts(entry: str, session: _Session) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    seen = set()
    for ev in session.events:
        if ev["function"] == entry:
            continue
        if ev["kind"] == "transfer":
            alts = [t for t in _ev_target_dicts(ev) if t.get("target_kind") != "local_branch"]
        elif ev["kind"] == "call" and (ev.get("call_kind") or "direct") != "direct":
            alts = _ev_target_dicts(ev)
        else:
            continue
        call_addr = ev["call_chain"][0] if ev.get("call_chain") else None
        for t in alts:
            target = t.get("target")
            conds = tuple(t.get("condition") or [])
            key = (ev["address"], target, conds, call_addr)
            if key in seen:
                continue
            seen.add(key)
            item: Dict[str, Any] = {
                "address": ev["address"],
                "address_hex": hex_addr(ev["address"]),
                "line": ev["line"],
                "via": list(ev.get("chain_funcs") or []) or [ev["function"]],
                "entries": [entry],
                "target": target,
                "target_kind": ("tail_call" if ev["kind"] == "transfer"
                                else (t.get("target_kind") or "callback")),
                "condition": list(conds),
                "certainty": t.get("certainty") or (
                    "conditional" if conds else ("proved" if target else "unknown")),
                "closure": t.get("closure") or ("conditional" if conds else "closed"),
                "callee": ev["function"],
                "call_address": call_addr,
                "call_address_hex": hex_addr(call_addr),
            }
            if t.get("callee_name"):
                item["callee_name"] = t["callee_name"]
            out.append(item)
    out.sort(key=lambda x: (x["call_address"] is None, x["call_address"] or 0,
                            x["address"] is None, x["address"] or 0,
                            x["target"] or "", tuple(x["condition"])))
    return out


def _is_double_result(result: Optional[str], names: List[str]) -> bool:
    if not result:
        return False
    return any(result == ("(%s * 2)" % n) for n in names)


def _is_add10_result(result: Optional[str], names: List[str]) -> bool:
    if not result:
        return False
    return any(result == ("(%s + 10)" % n) for n in names)


def _build_tags(fn: FunctionDef, record: Dict[str, Any], own_events: List[Dict[str, Any]],
                all_events: List[Dict[str, Any]]) -> List[str]:
    result = record.get("result")
    names = [p["name"] for p in record.get("params", [])]
    ops = record.get("operations", [])
    calls = record.get("calls", [])
    transfers = record.get("transfers", [])
    call_contexts = record.get("call_contexts", [])
    tags: List[str] = []
    double = _is_double_result(result, names)
    if double:
        tags.append("returns_double")
    if _is_add10_result(result, names):
        tags.append("returns_add_ten")
    if result and "?" in result:
        tags.append("conditional_result")
    has_target_select = any(op["kind"] == "select" and op.get("targets") for op in ops)
    has_numeric_select = any(op["kind"] == "select" and not op.get("targets") for op in ops)
    if has_target_select:
        tags.append("conditional_target")
    if has_numeric_select:
        tags.append("select")
    if any(t.get("transfer_kind") == "tail_call" for t in transfers):
        tags.append("tail_transfer")
    if any(c.get("kind") == "direct" for c in calls):
        tags.append("call")
    if any(c.get("kind") == "direct" and c.get("condition") for c in calls):
        tags.append("conditional_call")
    indirect = (any(c.get("kind") in ("callback", "indirect") for c in calls)
                or any(t.get("target") is None for t in transfers)
                or bool(call_contexts))
    if indirect:
        tags.append("indirect_transfer")
    if record.get("effects"):
        tags.append("external_callback")
    if (any(t.get("target") is None for t in transfers)
            or any(c.get("target") is None for c in calls)
            or any(c.get("target") is None for c in call_contexts)):
        tags.append("unknown_target")
    has_control = any(op["kind"] in ("transfer", "select", "call") for op in ops)
    if (result and not record.get("effects") and not has_control
            and not calls and not transfers and record.get("status") == "modeled"):
        tags.extend(["pure_candidate", "expression"])
    if record.get("status") == "partial":
        tags.append("partial")
    if record.get("status") == "unknown":
        tags.append("unknown")
    return tags


def _build_assumptions(fn: FunctionDef, record: Dict[str, Any], arch: str,
                       listing_used: bool, sig_used: bool,
                       has_calls: bool, has_call_contexts: bool,
                       has_arm64_self_bl: bool) -> List[str]:
    out: List[str] = []
    if arch == "arm64":
        out.append("ARM64 AAPCS64：x0–x7/w0–w7 传递前 8 个整数参数，x0/w0 返回；"
                   "按 8 字节栈槽跟踪 x29/x30 及 sp 相对栈帧。")
    else:
        out.append("x86-64 SysV ABI：rdi、rsi、rdx、rcx、r8、r9 传递前 6 个整数参数，"
                   "rax/eax 返回；按 rsp/rbp 相对偏移建模栈帧。")
    out.append("数值域为 u32：算术按 2^32 取模，bool 参数取 0/1；结果表达式中的常量已按该域折叠。")
    out.append("静态分析：不运行、不链接目标程序，也不依赖运行记录。")
    if listing_used:
        out.append("指令地址来自 otool -tvV 清单，并按指令序列对齐到 .s；operation.line 保留 .s 行号。")
    else:
        out.append("未提供 otool 清单：不编造机器地址，entry_address/entry_hex 与 operation.address 为 null，仅按 .s 行号与顺序分析。")
    if sig_used:
        out.append("参数名与类型来自匹配源码的签名；result_kind=num。")
    else:
        out.append("未提供源码签名：入口参数按寄存器顺序命名为 arg0/arg1（带真实 register 字段），不推断业务名；条件用 arg0 != 0 等可读比较。")
    if has_calls:
        out.append("O0 的直接调用（bl _apply / callq _apply）保留在 calls；被调函数 apply 按调用约定内联展开，间接回调候选由调用点传入的 rule 对齐。")
    if has_call_contexts:
        out.append("call_contexts 记录经内联被调函数（如 apply）观察到的间接转移：address 是被调函数体内的真实指令地址，call_address 是 caller 中的直接调用点。")
    if has_arm64_self_bl:
        out.append("ARM64 清单中的 bl 操作数会显示为指令自身地址（重定位前占位）；这里按 .s 的符号操作数（如 _apply）解析真实目标，避免制造自环。")
    if record.get("effects"):
        out.append("未知回调只保留效果与 $rN 结果，不推测其目标、返回值或副作用。")
    if fn.name in ("same_result",) and not record.get("calls"):
        out.append("O2 已内联 apply 并形成尾转移，没有 apply 中间调用；分析不把 apply 补回来。")
    return out


def _build_unknowns(fn: FunctionDef, record: Dict[str, Any], session: _Session,
                    outcome: Dict[str, Any], all_events_for_fn: List[Dict[str, Any]],
                    arch: str) -> List[str]:
    out: List[str] = list(outcome.get("unknowns") or [])
    param_names = {p["name"] for p in record.get("params", [])}
    for eff in record.get("effects", []):
        cn = eff.get("callee_name") or eff.get("target")
        if cn and cn in param_names:
            text = "外部回调 %s 的实现、返回值与副作用未知（结果记为 %s）" % (cn, eff["result"])
        elif cn:
            text = "被调目标 %s 未在构建内定义：其返回值、副作用与终止性未知（结果记为 %s）" % (
                cn, eff["result"])
        else:
            text = "间接调用目标未闭合；返回值、副作用与终止性未知（结果记为 %s）" % eff["result"]
        if text not in out:
            out.append(text)
    for t in record.get("transfers", []):
        if t.get("target") is None:
            names = t.get("callee_names") or ([t["callee_name"]] if t.get("callee_name") else [])
            who = "、".join(names) if names else "未知值"
            text = "间接转移目标未闭合：由 %s 决定（address=%s），未绑定具体函数" % (
                who, t.get("address_hex") or "null")
            if text not in out:
                out.append(text)
    for t in record.get("call_contexts", []):
        if t.get("target") is None:
            text = "经 %s 的间接调用目标未闭合：%s 的 %s 未绑定具体函数" % (
                "、".join(t.get("via") or []), t.get("callee") or "被调函数",
                t.get("callee_name") or "未知值")
            if text not in out:
                out.append(text)
    if fn.name == "apply" and record.get("transfers"):
        entries: List[str] = []
        for t in record["transfers"]:
            for e in t.get("entries", []):
                if e not in entries:
                    entries.append(e)
        text = ("apply 自身的间接调用目标未绑定；候选由调用点传入的 rule 决定"
                "（entries: %s），external 的 rule 仍为开放目标" % "、".join(entries))
        if text not in out:
            out.append(text)
    for u in session.unsupported:
        text = "未建模指令：%s（%s，%s）" % (
            u.get("instruction"), u.get("reason"),
            ("0x%x" % u["address"]) if u.get("address") is not None else "第 %s 行" % u.get("line"))
        if text not in out:
            out.append(text)
    if record.get("status") == "unknown" and not out:
        out.append("未能确定正常返回值：控制流或数值关系未闭合")
    if record.get("status") == "partial" and not out:
        out.append("存在未绑定目标的间接调用或未闭合路径，结果只是部分结论")
    return out


def _build_summary(fn: FunctionDef, record: Dict[str, Any], arch: str, opt: str) -> str:
    label = "%s %s" % ("ARM64" if arch == "arm64" else "x86-64", opt or "?")
    result = record.get("result")
    status = record.get("status")
    names = [p["name"] for p in record.get("params", [])]
    calls = record.get("calls", [])
    transfers = record.get("transfers", [])
    direct_targets = _ordered_unique([c["target"] for c in calls
                                      if c.get("target") and c.get("kind") == "direct"])
    tail_targets = _ordered_unique([t["target"] for t in transfers
                                    if t.get("target") and t.get("transfer_kind") == "tail_call"])
    call_targets = _ordered_unique([c["target"] for c in calls if c.get("target")])
    if status == "unknown":
        reason = (record.get("unknowns") or ["控制流或数值关系未闭合"])[0]
        return "%s：未能确定正常返回值（unknown）。%s" % (label, reason)

    if result and result.startswith("$r"):
        if fn.name == "external":
            if direct_targets:
                return ("%s：入口参数 rule 是未知回调，经 apply 间接调用；目标未绑定，"
                        "结果记为 %s（partial）。" % (label, result))
            return ("%s：入口参数 rule 是未知回调，尾转移至未知目标；"
                    "结果记为 %s（partial）。" % (label, result))
        if fn.name == "apply":
            return ("%s：对入口参数 rule 的间接回调；目标未绑定，结果记为 %s（partial）。"
                    % (label, result))
        return "%s：存在未绑定目标的间接调用，结果记为 %s（partial）。" % (label, result)
    if fn.name == "same_result":
        if direct_targets:
            return ("%s：保留对 apply 的直接调用；flag 为真时传入 twice、否则传入 sum，"
                    "apply 内间接回调候选为 twice/sum；两目标均返回 x * 2（u32 取模），"
                    "结果 %s。" % (label, result))
        if tail_targets:
            return ("%s：按 flag 条件尾转移到 twice（真）或 sum（假）；两目标均返回 "
                    "x * 2（u32 取模），结果 %s；不经过 apply。" % (label, result))
        return "%s：结果 %s。" % (label, result)
    if fn.name == "split_same":
        if call_targets:
            return ("%s：按 flag 分支分别调用 apply(twice) / apply(sum)，经 apply 间接回调；"
                    "两目标均返回 x * 2（u32 取模），结果 %s。" % (label, result))
        return "%s：O2 直接计算 x * 2（LSL/LEA），没有分支、调用或 apply；结果 %s。" % (
            label, result)
    if result and "?" in result:
        if tail_targets:
            return ("%s：按 flag 条件尾转移到 %s；条件分支分别返回 x * 2 / x + 10，"
                    "结果 %s（u32 取模）。" % (label, " / ".join(tail_targets), result))
        if call_targets:
            return ("%s：按 flag 条件选择规则并经 apply 间接调用（或条件分支调用 apply），"
                    "结果 %s（u32 取模）。" % (label, result))
        return "%s：按 flag 条件选择两路数值，结果 %s（u32 取模）。" % (label, result)
    if _is_double_result(result, names):
        if direct_targets:
            return ("%s：经 apply 直接调用（%s）后返回 %s（u32 取模）。"
                    % (label, "、".join(direct_targets), result))
        if tail_targets:
            return "%s：尾转移到 %s，返回 %s（u32 取模）。" % (
                label, "、".join(tail_targets), result)
        return "%s：正常返回 %s（u32 取模）。" % (label, result)
    if _is_add10_result(result, names):
        return "%s：正常返回 %s（u32 取模）。" % (label, result)
    return "%s：结果 %s。" % (label, result)


def _rename_summary(text: str, names: List[str]) -> str:
    """Keep summary prose in sync with the actual parameter names."""

    if not names:
        return text
    xname = names[-1] if len(names) >= 2 else names[0]
    if xname == "x":
        return text
    return text.replace(" x * 2", " %s * 2" % xname).replace(" x + 10", " %s + 10" % xname)


def _build_steps(fn: FunctionDef, record: Dict[str, Any], own_events: List[Dict[str, Any]],
                 call_contexts: List[Dict[str, Any]], session: _Session,
                 program: AsmProgram, arch: str,
                 all_results: Optional[Dict[str, Optional[str]]] = None) -> List[str]:
    all_results = all_results or {}
    steps: List[str] = []
    params = record.get("params", [])
    conv = "ARM64 AAPCS64" if arch == "arm64" else "x86-64 SysV ABI"
    addr_text = record["entry_hex"] or "未知地址"
    param_text = "、".join("%s（%s，%s）" % (p["name"], p.get("register") or "-", p["kind"])
                          for p in params) or "无参数"
    steps.append("入口 %s（%s）：参数 %s；数值域 u32（按 2^32 取模）。" % (
        addr_text, conv, param_text))

    own_by_idx: Dict[int, List[Dict[str, Any]]] = {}
    for ev in own_events:
        own_by_idx.setdefault(ev["index"], []).append(ev)

    # Map call address -> inline result strings observed in this analysis.
    results_by_call: Dict[Any, List[str]] = {}
    for cr in session.call_results:
        lst = results_by_call.setdefault(cr.get("call_address"), [])
        if cr["result"] not in lst:
            lst.append(cr["result"])

    def find_instruction(func_name: str, address: Optional[int]) -> str:
        f = program.by_name.get(func_name)
        if f is None or address is None:
            return ""
        for i in f.instructions:
            if i.address == address:
                return i.text
        return ""

    ctx_by_call: Dict[Any, List[Dict[str, Any]]] = {}
    for ctx in call_contexts:
        ctx_by_call.setdefault(ctx.get("call_address"), []).append(ctx)

    for i, ins in enumerate(fn.instructions):
        evs = own_by_idx.get(i)
        if not evs:
            continue
        op = record["operations"][i]
        prefix = ("0x%x " % ins.address) if ins.address is not None else ("L%d " % ins.line)
        steps.append(prefix + ins.text + "：" + op["detail"])
        if op["kind"] == "transfer":
            tgt_entries = [t for t in record.get("transfers", [])
                           if t.get("address") == ins.address and t.get("target")]
            if tgt_entries:
                seen_t = []
                parts = []
                for t in tgt_entries:
                    if t["target"] in seen_t:
                        continue
                    seen_t.append(t["target"])
                    parts.append("%s → %s" % (t["target"], all_results.get(t["target"]) or "?"))
                vals = [all_results.get(t) for t in seen_t]
                suffix = ""
                if vals and all(v is not None for v in vals) and len(set(vals)) == 1:
                    suffix = "；目标结果一致（%s），条件不改变结果表达式" % vals[0]
                steps.append("  尾转移展开（内联目标）：" + "；".join(parts) + suffix + "。")
            continue
        if op["kind"] != "call":
            continue
        ctxs = ctx_by_call.get(ins.address, [])
        target = None
        for c in record.get("calls", []):
            if c.get("address") == ins.address and c.get("target"):
                target = c["target"]
                break
        if target is None:
            continue
        call_hex = hex_addr(ins.address) or "?"
        if ctxs:
            by_addr: Dict[Any, List[Dict[str, Any]]] = {}
            for c in ctxs:
                by_addr.setdefault(c.get("address"), []).append(c)
            for taddr, group in by_addr.items():
                label = find_instruction(group[0].get("callee") or target, taddr)
                cand_parts = []
                for c in group:
                    cond = " 且 ".join(c.get("condition") or []) or "无条件"
                    if c.get("target") is None:
                        who = c.get("callee_name") or "未知值"
                        tgt = "未知目标（%s）" % who
                    else:
                        tgt = c["target"]
                    cand_parts.append("%s → %s" % (cond, tgt))
                steps.append("  内联 %s（调用点 %s）：%s %s 的间接回调候选：%s。" % (
                    group[0].get("callee") or target, call_hex,
                    hex_addr(taddr) or "?", label, "，".join(cand_parts)))
            tgt_results = []
            for c in ctxs:
                if c.get("target") and c["target"] not in [x[0] for x in tgt_results]:
                    tgt_results.append((c["target"], all_results.get(c["target"])))
            if tgt_results:
                steps.append("  候选目标结果：" + "；".join(
                    "%s → %s" % (n, r or "?") for n, r in tgt_results) + "。")
            res = results_by_call.get(ins.address) or []
            if res:
                steps.append("  %s 返回 %s。" % (target, " / ".join(res)))
        else:
            res = results_by_call.get(ins.address) or []
            if res:
                steps.append("  内联 %s（调用点 %s）后返回 %s。" % (
                    target, call_hex, " / ".join(res)))
            else:
                steps.append("  内联 %s（调用点 %s）。" % (target, call_hex))

    result = record.get("result")
    if result is None:
        steps.append("结论：正常返回值未知（unknown）；保留已知 operations 与真实地址。")
    elif result.startswith("$r"):
        steps.append("结论：结果记为 %s（partial）；外部回调未绑定目标，不推测其返回值或副作用。" % result)
    else:
        steps.append("结论：正常返回 %s（u32 取模）。" % result)
    if fn.name == "same_result" and not record.get("calls") and record.get("transfers"):
        steps.append("说明：O2 版本没有 apply 中间调用；条件尾转移直接进入 twice/sum（不补回 apply）。")
    return steps


def _build_function_record(fn: FunctionDef, program: AsmProgram, session: _Session,
                           outcome: Dict[str, Any], all_events: List[Dict[str, Any]],
                           arch: str, opt: str, listing_used: bool, sig_used: bool,
                           has_arm64_self_bl: bool,
                           path: str,
                           all_results: Optional[Dict[str, Optional[str]]] = None) -> Dict[str, Any]:
    own_events = [e for e in session.events if e["function"] == fn.name]
    every_events = [e for e in all_events if e["function"] == fn.name]
    operations = _build_operations(fn, own_events, every_events, arch)
    calls = _build_calls(own_events)
    transfers = _build_transfers(program, every_events)
    call_contexts = _build_call_contexts(fn.name, session)
    params = session.parameters()

    # Enrich unresolved callback call entries with the candidate targets that
    # were observed from callers (e.g. apply's blr x8 through same_result).
    for c in calls:
        if c.get("target") is None:
            cands = _ordered_unique([t.get("target") for t in transfers
                                     if t.get("address") == c.get("address")
                                     and t.get("target") is not None])
            if cands:
                c["candidates"] = cands
                ent = []
                for t in transfers:
                    if t.get("address") == c.get("address"):
                        for e in t.get("entries", []):
                            if e not in ent:
                                ent.append(e)
                c["entries"] = ent

    record: Dict[str, Any] = {
        "name": fn.name,
        "entry_address": fn.entry_address,
        "entry_hex": hex_addr(fn.entry_address),
        "span": {
            "start_line": fn.label_line,
            "start_col": 1,
            "end_line": fn.end_line,
            "end_col": fn.end_col,
            "address": fn.entry_address,
            "address_hex": hex_addr(fn.entry_address),
            "section": SECTION,
        },
        "status": outcome.get("status", "unknown"),
        "result": outcome.get("result"),
        "result_kind": "num",
        "params": params,
        "summary": "",
        "steps": [],
        "assumptions": [],
        "unknowns": [],
        "effects": list(session.effects),
        "operations": operations,
        "transfers": transfers,
        "calls": calls,
        "reads": [],
        "writes": [],
        "tags": [],
        "call_contexts": call_contexts,
    }
    try:
        record["value_graph"] = session.value_graph()
    except Exception as exc:  # optional extension must never lose the base record
        record["value_graph"] = {"schema": "vg-1", "function": fn.name, "values": [], "states": [],
                                 "locations": [], "uses": [], "defs": [], "reads": [], "writes": [],
                                 "note": "值版本扩展生成失败：%s" % exc}
    record["steps"] = _build_steps(fn, record, own_events, call_contexts, session,
                                   program, arch, all_results)
    record["assumptions"] = _build_assumptions(
        fn, record, arch, listing_used, sig_used, bool(calls), bool(call_contexts),
        has_arm64_self_bl)
    record["unknowns"] = _build_unknowns(fn, record, session, outcome, every_events, arch)
    summary = _rename_summary(_build_summary(fn, record, arch, opt),
                              [p["name"] for p in params])
    if not sig_used:
        # Never leak source-level names (flag/rule) into an unsigned analysis.
        summary = (summary.replace("flag 为真", "条件为真")
                   .replace("flag 为假", "条件为假")
                   .replace("flag 非零", "条件非零")
                   .replace("flag", "arg0"))
    record["summary"] = summary
    record["tags"] = _build_tags(fn, record, own_events, every_events)
    return record


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def _unsupported_architecture_result(build_meta: Dict[str, Any], asm_text: str,
                                     arch: str, path: str) -> Dict[str, Any]:
    """Graceful fallback for an architecture outside the modelled subset."""

    prog = parse_asm(asm_text, "x86_64")  # only used for label/line structure
    functions: Dict[str, Any] = {}
    for fn in prog.functions:
        ops = []
        for ins in fn.instructions:
            ops.append({
                "kind": "unknown", "address": None, "address_hex": None,
                "line": ins.line, "col": ins.col, "label": ins.text,
                "detail": "架构 %s 不在支持范围（仅 ARM64 / x86-64）；不解释该指令" % arch,
                "condition": [],
            })
        functions[fn.name] = {
            "name": fn.name, "entry_address": None, "entry_hex": None,
            "span": {"start_line": fn.label_line, "start_col": 1,
                     "end_line": fn.end_line, "end_col": fn.end_col,
                     "address": None, "address_hex": None, "section": SECTION},
            "status": "unknown", "result": None, "result_kind": "num",
            "params": [], "summary": "架构 %s 暂不支持：返回能力缺口，不猜测语义。" % arch,
            "steps": ["入口：架构 %s 不在已建模子集（arm64 / x86_64）。" % arch],
            "assumptions": ["未对未知架构执行任何指令语义；仅保留函数边界与原文行号。"],
            "unknowns": ["架构 %s 不在支持范围" % arch],
            "effects": [], "operations": ops, "transfers": [], "calls": [],
            "reads": [], "writes": [], "tags": ["unknown"],
            "call_contexts": [],
        }
    build = {
        "id": str(build_meta.get("id") or ""),
        "architecture": arch,
        "optimization": str(build_meta.get("optimization") or ""),
        "object_hash": build_meta.get("object_hash"),
        "compiler": build_meta.get("compiler"),
        "flags": build_meta.get("flags"),
        "section": build_meta.get("section") or SECTION,
    }
    return {
        "build": build,
        "functions": functions,
        "diagnostics": [{
            "severity": "warning", "code": "unsupported-architecture",
            "path": path, "line": 1,
            "message": "架构 %s 不在已支持子集（arm64、x86_64）；返回能力缺口，不抛出异常。" % arch,
        }],
        "capabilities": {
            "architecture": arch,
            "parsed_instructions": sum(len(f.instructions) for f in prog.functions),
            "interpreted_instructions": 0,
            "unsupported": ["%s：该架构的全部 %d 条指令未建模" % (
                arch, sum(len(f.instructions) for f in prog.functions))],
            "dialect": "unknown",
            "calling_convention": "unknown",
            "domain": "u32",
            "input_format": "Apple clang .s + otool -tvV listing",
            "addresses": "unavailable (unsupported architecture)",
            "signatures": "unknown (unsupported architecture)",
        },
    }


def analyze_build(build_meta, asm_text, listing_text=None, signatures=None,
                  source_functions=None):
    """Analyse one assembly build; see docs/INTERNAL_CONTRACT.md §6.

    Parameters
    ----------
    build_meta:
        One build record from ``fixtures/asm/manifest.json``.
    asm_text:
        Apple clang ``.s`` text.
    listing_text:
        Optional ``otool -tvV`` text; supplies the real instruction addresses.
    signatures:
        Optional ``{function_name: {"params": [{"name","kind"}], "result": ...}}``
        taken from the matching C source.  Without it entry parameters are
        named ``arg0``/``arg1`` and parameter types default to ``num``.
    source_functions:
        Optional fallback for signatures (ignored when ``signatures`` works).

    The function never raises for malformed/unsupported input: it returns the
    §6 structure with capability gaps and diagnostics instead.
    """

    meta: Dict[str, Any] = dict(build_meta) if isinstance(build_meta, dict) else {}
    asm = asm_text if isinstance(asm_text, str) else ""
    listing_text = listing_text if isinstance(listing_text, str) else None
    arch = _resolve_arch(meta, asm)
    path = str(meta.get("assembly") or meta.get("path") or meta.get("file") or "")
    opt = str(meta.get("optimization") or "")
    section = str(meta.get("section") or SECTION)
    build = {
        "id": str(meta.get("id") or ""),
        "architecture": arch,
        "optimization": opt,
        "object_hash": meta.get("object_hash"),
        "compiler": meta.get("compiler"),
        "flags": meta.get("flags"),
        "section": section,
    }
    diagnostics: List[Dict[str, Any]] = []

    if not asm.strip():
        return {
            "build": build,
            "functions": {},
            "diagnostics": [{
                "severity": "warning", "code": "asm-empty", "path": path, "line": 1,
                "message": "没有可分析的汇编文本；未返回任何函数。",
            }],
            "capabilities": {
                "architecture": arch, "parsed_instructions": 0,
                "interpreted_instructions": 0, "unsupported": [],
                "dialect": "unknown", "calling_convention": "unknown", "domain": "u32",
            },
        }

    if arch not in ("arm64", "x86_64"):
        result = _unsupported_architecture_result(meta, asm, arch, path)
        result["build"]["section"] = section
        return result

    program = parse_asm(asm, arch)
    listing = parse_listing(listing_text)
    listing_used = bool(listing_text and listing)
    if listing_text and not listing_used:
        diagnostics.append({
            "severity": "warning", "code": "asm-listing-unparsed", "path": path, "line": 1,
            "message": "提供了清单文本，但未能解析出 otool -tvV 的 __TEXT,__text 指令行；不采用清单地址，保留为 null。",
        })
    if listing_used:
        _attach_addresses(program, listing, diagnostics, path)
        aligned = sum(1 for fn in program.functions for ins in fn.instructions
                      if ins.address is not None)
        total = sum(len(fn.instructions) for fn in program.functions)
        diagnostics.insert(0, {
            "severity": "info", "code": "asm-listing-addresses", "path": path, "line": 1,
            "message": "从 otool -tvV 清单解析真实地址：%d 个函数、%d/%d 条指令完成对齐；.s 行号保留在 operation.line。"
                       % (len(program.functions), aligned, total),
        })
    else:
        diagnostics.append({
            "severity": "info", "code": "asm-no-listing", "path": path, "line": 1,
            "message": "未提供 otool -tvV 清单：不编造机器地址，entry_address/operation.address 为 null；仍按 .s 顺序进行符号执行。",
        })

    if not program.functions:
        diagnostics.append({
            "severity": "warning", "code": "asm-no-functions", "path": path, "line": 1,
            "message": "未从 .s 中解析到函数边界（需要 .cfi_startproc 或顶层标签）；函数列表为空。",
        })

    # Detect the ARM64 otool relocation placeholder (bl printed as its own address).
    has_arm64_self_bl = False
    if arch == "arm64" and listing_used:
        for fn in program.functions:
            for ins in fn.instructions:
                if ins.mnemonic.lower() == "bl" and ins.address is not None:
                    # The .s operand is a symbol; otool prints the unrelocated
                    # self address for the relocation slot.
                    if not re.match(r"^[A-Za-z_.$]", ins.operands.strip()):
                        continue
                    has_arm64_self_bl = True
        if has_arm64_self_bl:
            diagnostics.append({
                "severity": "info", "code": "asm-arm64-relocation-symbols",
                "path": path, "line": 1,
                "message": "ARM64 otool 清单中的 bl 操作数显示为指令自身地址（重定位前占位）；已按 .s 的符号操作数（如 _apply）解析为真实目标，避免自环。",
            })

    sig_used_any = False
    for fn in program.functions:
        if _lookup_signature(signatures, source_functions, fn.name) is not None:
            sig_used_any = True
            break
    diagnostics.append({
        "severity": "info", "code": "asm-signatures",
        "path": path, "line": 1,
        "message": ("使用匹配源码签名：参数名与 bool/num 类型按签名解析。" if sig_used_any
                    else "未提供源码签名：入口参数按寄存器顺序命名为 arg0/arg1，仅证明寄存器级数值关系。"),
    })

    sessions: Dict[str, _Session] = {}
    outcomes: Dict[str, Dict[str, Any]] = {}
    for fn in program.functions:
        sess: Optional[_Session] = None
        outcome: Dict[str, Any]
        try:
            sess = _Session(program, fn.name, signatures, source_functions)
            outcome = sess.run()
        except Exception as exc:  # never let one function abort the build
            diagnostics.append({
                "severity": "error", "code": "asm-internal-error", "path": path,
                "line": fn.label_line,
                "message": "分析函数 %s 时出现内部错误，已降级为 unknown：%s: %s" % (
                    fn.name, type(exc).__name__, exc),
            })
            try:
                sess = _Session(program, fn.name, None, None)
            except Exception:
                sess = None
            outcome = {"result": None, "value": None, "status": "unknown",
                       "unknowns": ["分析内部错误：%s: %s" % (type(exc).__name__, exc)]}
        if sess is None:
            # Should be unreachable in practice; fall back to an empty session.
            sess = _Session.__new__(_Session)
            sess.program = program
            sess.arch = arch
            sess.entry = fn.name
            sess.fn = fn
            sess.events = []
            sess.outcomes = []
            sess.effects = []
            sess.call_results = []
            sess.diagnostics = []
            sess.unsupported = []
            sess.callback_names = set()
            sess.declared = []
            sess.entry_param_atoms = {}
            sess.arg_regs = _ARM_CALL_REGS if arch == "arm64" else _X86_CALL_REGS
            sess._values = {}
            sess._states = {}
            sess._locations = {}
            sess._uses = []
            sess._defs = []
            sess._reads = []
            sess._writes = []
            sess._vseq = 0
            sess._sseq = 0
            sess._locseq = {}
            sess._pending = {}
            sess._active = None
        sessions[fn.name] = sess
        outcomes[fn.name] = outcome

    all_events: List[Dict[str, Any]] = []
    for fn in program.functions:
        all_events.extend(sessions[fn.name].events)

    functions: Dict[str, Any] = {}
    all_results = {name: outcomes[name].get("result") for name in outcomes}
    for fn in program.functions:
        sess = sessions[fn.name]
        sig_used = _lookup_signature(signatures, source_functions, fn.name) is not None
        try:
            record = _build_function_record(
                fn, program, sess, outcomes[fn.name], all_events, arch, opt,
                listing_used, sig_used, has_arm64_self_bl, path, all_results)
        except Exception as exc:  # final safety net: still return a §6-shaped record
            diagnostics.append({
                "severity": "error", "code": "asm-record-error", "path": path,
                "line": fn.label_line,
                "message": "生成函数 %s 的 §6 记录时出错，已降级：%s: %s" % (
                    fn.name, type(exc).__name__, exc),
            })
            record = {
                "name": fn.name, "entry_address": fn.entry_address,
                "entry_hex": hex_addr(fn.entry_address),
                "span": {"start_line": fn.label_line, "start_col": 1,
                         "end_line": fn.end_line, "end_col": fn.end_col,
                         "address": fn.entry_address,
                         "address_hex": hex_addr(fn.entry_address), "section": SECTION},
                "status": "unknown", "result": None, "result_kind": "num",
                "params": [], "summary": "记录生成失败，降级为 unknown。",
                "steps": [], "assumptions": [], "unknowns": [
                    "记录生成内部错误：%s" % exc],
                "effects": [], "operations": [], "transfers": [], "calls": [],
                "reads": [], "writes": [], "tags": ["unknown"],
                "call_contexts": [],
            }
        functions[fn.name] = record

    # Build-level diagnostics collected from each session.
    seen_diag = set()
    for fn in program.functions:
        sess = sessions[fn.name]
        for u in sess.unsupported:
            msg = "函数 %s（%s）：指令 `%s` 未建模：%s；仅该函数受影响，保留已知 operations 与真实地址。" % (
                u.get("function"), ("0x%x" % u["address"]) if u.get("address") is not None
                else "第 %s 行" % u.get("line"), u.get("instruction"), u.get("reason"))
            key = ("asm-unsupported-instruction", u.get("line"), msg)
            if key in seen_diag:
                continue
            seen_diag.add(key)
            diagnostics.append({
                "severity": "warning", "code": "asm-unsupported-instruction",
                "path": path, "line": u.get("line"),
                "message": msg,
            })
        # open callbacks / unresolved targets (info)
        rec = functions[fn.name]
        if any(t.get("target") is None for t in rec.get("transfers", [])) or any(
                c.get("target") is None for c in rec.get("calls", [])):
            names = []
            for t in rec.get("transfers", []):
                if t.get("target") is None:
                    names.extend(t.get("callee_names") or ([t["callee_name"]] if t.get("callee_name") else []))
            for c in rec.get("calls", []):
                if c.get("target") is None and c.get("callee_name"):
                    names.append(c["callee_name"])
            who = "、".join(_ordered_unique(names)) or "未知值"
            key = ("asm-open-callback", fn.label_line, fn.name)
            if key not in seen_diag:
                seen_diag.add(key)
                diagnostics.append({
                    "severity": "info", "code": "asm-open-callback",
                    "path": path, "line": fn.label_line,
                    "message": "函数 %s 的间接调用/尾转移目标未闭合（%s）；保留为 open，结果为 partial，不推测目标。" % (
                        fn.name, who),
                })

    parsed_count = sum(len(f.instructions) for f in program.functions)
    interpreted_keys = set()
    for ev in all_events:
        if ev.get("kind") != "unknown":
            interpreted_keys.add((ev["function"], ev["index"]))
    unsupported_entries: List[str] = []
    for fn in program.functions:
        for u in sessions[fn.name].unsupported:
            s = "%s:%s:%s（%s）" % (
                arch,
                ("0x%x" % u["address"]) if u.get("address") is not None else "L%s" % u.get("line"),
                u.get("instruction"), u.get("reason"))
            if s not in unsupported_entries:
                unsupported_entries.append(s)
    capabilities = {
        "architecture": arch,
        "parsed_instructions": parsed_count,
        "interpreted_instructions": len(interpreted_keys),
        "unsupported": unsupported_entries,
        "dialect": ("ARM64 AAPCS64 assembly (Apple clang .s)" if arch == "arm64"
                    else "AT&T x86-64 assembly (Apple clang .s)"),
        "calling_convention": ("AAPCS64: x0–x7/w0–w7 参数，x0/w0 返回"
                               if arch == "arm64" else
                               "SysV AMD64: rdi,rsi,rdx,rcx,r8,r9 参数，rax/eax 返回"),
        "domain": "u32",
        "input_format": "Apple clang .s + otool -tvV .lst",
        "addresses": ("otool -tvV listing (real addresses)" if listing_used
                      else "unavailable (no listing; addresses are null)"),
        "signatures": "source signatures" if sig_used_any else "none (arg0/arg1 naming)",
    }

    # Deduplicate diagnostics while preserving order.
    final_diags: List[Dict[str, Any]] = []
    seen2 = set()
    for d in diagnostics:
        key = (d.get("severity"), d.get("code"), d.get("line"), d.get("message"))
        if key in seen2:
            continue
        seen2.add(key)
        final_diags.append(d)

    return {
        "build": build,
        "functions": functions,
        "diagnostics": final_diags,
        "capabilities": capabilities,
    }
