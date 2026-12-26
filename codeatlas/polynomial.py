"""Bounded canonical polynomial equality for ordinary integer and u32 values.

M1 contract (v0.6.2, ch. 21/26):
- Only MODE/domain ``int`` and ``u32`` with NUM values participate.
- One comparison uses ONE atom table for both sides: bindings are identities,
  never positional encounter order. Literals are normalized by domain first.
- Equal normal-form term tables prove equality. Different tables are not by
  themselves a witness of inequality; a concrete evaluated input or another
  registered complete criterion is required to report ``different``.
- Resource limits return ``unknown`` with the reason and measured usage; text
  display truncation never feeds back into equality.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

U32_MODULUS = 2 ** 32
SUPPORTED_DOMAINS = {"int": "math_int", "u32": "u32_mod"}
RESOURCE_REASONS = {
    "depth_limit", "terms_limit", "product_limit", "degree_limit",
    "coefficient_limit", "unsupported_domain", "unsupported_value", "budget_exceeded",
}


@dataclass(frozen=True)
class PolyLimits:
    max_depth: int = 128
    max_terms: int = 4096
    max_product_pairs: int = 65536
    max_degree: int = 128
    max_coeff_bits: int = 16384
    max_display_chars: int = 4096
    max_witness_atoms: int = 3
    max_witness_samples: int = 256


@dataclass
class PolyBudget:
    limits: PolyLimits = field(default_factory=PolyLimits)
    max_depth_seen: int = 0
    max_terms_seen: int = 0
    max_degree_seen: int = 0
    max_coeff_bits_seen: int = 0
    product_pairs: int = 0
    zero_products: int = 0
    operations: int = 0

    def usage(self) -> Dict[str, int]:
        return {
            "max_depth": self.max_depth_seen,
            "max_terms": self.max_terms_seen,
            "max_degree": self.max_degree_seen,
            "max_coeff_bits": self.max_coeff_bits_seen,
            "product_pairs": self.product_pairs,
            "zero_products": self.zero_products,
            "operations": self.operations,
        }


class PolyError(Exception):
    def __init__(self, reason: str, message: str, detail: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.detail = detail or {}


@dataclass(frozen=True)
class PolyOutcome:
    status: str  # "equal" | "different" | "unknown"
    domain: str  # internal code int/u32 (empty when unsupported)
    reason: Optional[str]
    certificate: Dict[str, Any]
    budget: Dict[str, int]
    limits: Dict[str, int]
    display: str
    display_truncated: bool
    witness: Optional[Dict[str, Any]] = None
    message: str = ""

    def as_dict(self) -> Dict[str, Any]:
        out = {
            "schema": "poly-cert-1", "status": self.status, "domain": self.domain,
            "reason": self.reason, "certificate": self.certificate,
            "budget": self.budget, "limits": self.limits,
            "display": self.display, "display_truncated": self.display_truncated,
            "message": self.message,
        }
        if self.witness is not None:
            out["witness"] = self.witness
        return out

    @property
    def equal(self) -> bool:
        return self.status == "equal"


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _as_atom_key(val: Any) -> Any:
    """A stable hashable structural identity for a non-arithmetic atom.

    Val is already frozen/hashable in normal engine use.  Tuples/dicts from
    external adapters are handled only if structurally hashable; anything
    mutable is rejected instead of compared by object id or encounter order.
    """
    try:
        hash(val)
    except TypeError:
        raise PolyError("unsupported_value", "非冻结/不可哈希的原子值不能进入规范多项式")
    return val


def _atom_label(val: Any) -> str:
    op = getattr(val, "op", None)
    kind = getattr(val, "kind", None)
    value = getattr(val, "value", None)
    meta = getattr(val, "meta", ()) or ()
    if op in ("param", "result", "fn"):
        return str(value)
    if op == "field" and len(meta) >= 3:
        return str(meta[2])
    if op in ("max", "min", "abs"):
        return str(val)
    if op == "if":
        return str(val)
    try:
        text = str(val)
    except Exception:
        text = repr(val)
    return text or f"{kind}:{op}:{value}"


def _atom_meta(val: Any) -> Dict[str, Any]:
    op = getattr(val, "op", None)
    value = getattr(val, "value", None)
    meta = getattr(val, "meta", ()) or ()
    out: Dict[str, Any] = {"label": _atom_label(val), "op": str(op)}
    if op in ("param", "result", "fn"):
        out["name"] = str(value)
    if op == "field":
        # Two fields may display the same leaf name/version (p.n and q.n);
        # origin keeps the owning object/display/location identity distinct.
        out["field"] = str(meta[2]) if len(meta) >= 3 else str(value)
        out["read_version"] = int(meta[4]) if len(meta) >= 5 and isinstance(meta[4], int) else None
        out["owner_type"] = str(meta[0]) if len(meta) >= 1 else None
        out["field_name"] = str(meta[1]) if len(meta) >= 2 else None
        out["display"] = str(meta[2]) if len(meta) >= 3 else None
        out["origin_value"] = str(value)
        out["object_param"] = (str(getattr(getattr(val, "args", ())[0], "value", ""))
                               if getattr(val, "args", ()) else None)
    else:
        out["origin_value"] = str(getattr(val, "value", ""))
    out["identity"] = json.dumps([str(op), str(value), str(getattr(val, "meta", ()))],
                                 ensure_ascii=False, default=str)
    return out


def _norm_coeff(x: int, domain: str) -> int:
    return x % U32_MODULUS if domain == "u32" else x


def _check_coeff(coeff: int, budget: PolyBudget) -> None:
    bits = abs(int(coeff)).bit_length()
    if bits > budget.limits.max_coeff_bits:
        raise PolyError("coefficient_limit", "系数位长超过预算：%d > %d" % (bits, budget.limits.max_coeff_bits),
                        {"bits": bits, "limit": budget.limits.max_coeff_bits})
    if bits > budget.max_coeff_bits_seen:
        budget.max_coeff_bits_seen = bits


def _add_term(poly: Dict[Tuple[int, ...], int], monomial: Tuple[int, ...], coeff: int,
              domain: str, budget: PolyBudget) -> None:
    base = poly.get(monomial, 0)
    total = _norm_coeff(base + coeff, domain)
    _check_coeff(total, budget)
    if total:
        poly[monomial] = total
    else:
        poly.pop(monomial, None)


def _check_terms(poly: Dict[Tuple[int, ...], int], budget: PolyBudget) -> None:
    if len(poly) > budget.limits.max_terms:
        raise PolyError("terms_limit", "有效项数超过预算：%d > %d" % (len(poly), budget.limits.max_terms),
                        {"terms": len(poly), "limit": budget.limits.max_terms})
    if len(poly) > budget.max_terms_seen:
        budget.max_terms_seen = len(poly)
    if poly:
        deg = max(len(m) for m in poly)
        if deg > budget.limits.max_degree:
            raise PolyError("degree_limit", "最大次数超过预算：%d > %d" % (deg, budget.limits.max_degree),
                            {"degree": deg, "limit": budget.limits.max_degree})
        if deg > budget.max_degree_seen:
            budget.max_degree_seen = deg


ALLOWED_ATOM_OPS = {"param", "result", "field", "max", "min", "abs", "if"}


def _subtree_height(val: Any, limit: int = 512) -> int:
    """Height of an opaque atom's operand tree for termination accounting."""
    op = getattr(val, "op", None)
    args = tuple(getattr(val, "args", ()) or ())
    if op in ("param", "result", "field") or not args:
        return 1
    h = 1
    for a in args[:limit]:
        h = max(h, 1 + _subtree_height(a, limit))
    return h


def _terms(val: Any, domain: str, atoms: Dict[Any, int],
           budget: PolyBudget, depth: int = 1) -> Dict[Tuple[int, ...], int]:
    if depth > budget.limits.max_depth:
        raise PolyError("depth_limit", "表达式深度超过预算：%d > %d" % (depth, budget.limits.max_depth),
                        {"depth": depth, "limit": budget.limits.max_depth})
    if depth > budget.max_depth_seen:
        budget.max_depth_seen = depth
    budget.operations += 1
    kind = getattr(val, "kind", None)
    op = getattr(val, "op", None)
    if kind != "num":
        raise PolyError("unsupported_value", "表达式不是 NUM 值（%r）" % kind)
    if op == "literal":
        raw = getattr(val, "value", None)
        if not _is_int(raw):
            raise PolyError("unsupported_value", "NUM 字面量必须是整数")
        # Normalize first per domain: u32 literal 2**32 becomes zero and must
        # not be charged against the coefficient budget of the original integer.
        normalized = _norm_coeff(raw, domain)
        raw_bits = abs(normalized).bit_length()
        if raw_bits > budget.limits.max_coeff_bits:
            raise PolyError("coefficient_limit", "字面量位长超过预算：%d > %d" % (
                raw_bits, budget.limits.max_coeff_bits),
                {"bits": raw_bits, "limit": budget.limits.max_coeff_bits})
        if normalized == 0:
            return {}
        _check_coeff(normalized, budget)
        return {(): normalized}
    args = tuple(getattr(val, "args", ()) or ())
    if op in ("+", "-", "*") and len(args) == 2:
        left = _terms(args[0], domain, atoms, budget, depth + 1)
        right = _terms(args[1], domain, atoms, budget, depth + 1)
        out: Dict[Tuple[int, ...], int] = {}
        if op == "*":
            if not left or not right:
                budget.zero_products += 1
                return {}
            pairs = len(left) * len(right)
            if pairs > budget.limits.max_product_pairs or budget.product_pairs + pairs > budget.limits.max_product_pairs:
                raise PolyError("product_limit", "乘积项对超过预算：需要 %d，已用 %d，上限 %d" % (
                    pairs, budget.product_pairs, budget.limits.max_product_pairs),
                    {"needed_pairs": pairs, "used_pairs": budget.product_pairs,
                     "limit": budget.limits.max_product_pairs})
            # Coefficient bit length of a*b is either m+n or m+n-1.  Reject
            # only when the minimum exceeds the limit; at the exact boundary
            # compare the actual product before allocating it.
            max_left = max(abs(c).bit_length() for c in left.values())
            max_right = max(abs(c).bit_length() for c in right.values())
            if domain == "int":
                if max_left + max_right - 1 > budget.limits.max_coeff_bits:
                    raise PolyError("coefficient_limit", "乘积累积系数位长超过预算",
                                    {"min_bits": max_left + max_right - 1,
                                     "limit": budget.limits.max_coeff_bits})
                if max_left + max_right - 1 == budget.limits.max_coeff_bits:
                    bound = (1 << budget.limits.max_coeff_bits) - 1
                    for ca in left.values():
                        for cb in right.values():
                            if abs(ca) > bound // max(1, abs(cb)):
                                raise PolyError("coefficient_limit", "乘积累积系数位长超过预算",
                                                {"limit": budget.limits.max_coeff_bits})
            budget.product_pairs += pairs
            for ma, ca in left.items():
                for mb, cb in right.items():
                    monomial = tuple(sorted(ma + mb))
                    if len(monomial) > budget.limits.max_degree:
                        raise PolyError("degree_limit", "乘积次数超过预算：%d > %d" % (
                            len(monomial), budget.limits.max_degree),
                            {"degree": len(monomial), "limit": budget.limits.max_degree})
                    _add_term(out, monomial, ca * cb, domain, budget)
                    if len(out) > budget.limits.max_terms:
                        raise PolyError("terms_limit", "有效项数超过预算：%d > %d" % (
                            len(out), budget.limits.max_terms),
                            {"terms": len(out), "limit": budget.limits.max_terms})
            _check_terms(out, budget)
            return out
        for monomial, coeff in left.items():
            _add_term(out, monomial, coeff, domain, budget)
        sign = 1 if op == "+" else -1
        for monomial, coeff in right.items():
            _add_term(out, monomial, sign * coeff, domain, budget)
        _check_terms(out, budget)
        return out
    if op == "unary" and getattr(val, "value", None) == "-" and len(args) == 1:
        inner = _terms(args[0], domain, atoms, budget, depth + 1)
        out = {}
        for monomial, coeff in inner.items():
            _add_term(out, monomial, -coeff, domain, budget)
        _check_terms(out, budget)
        return out
    # Opaque/result atoms are legitimate only for registered value-producing
    # operations; an unknown operator must not silently acquire a fresh atom.
    if op not in ALLOWED_ATOM_OPS:
        raise PolyError("unsupported_value", "未登记的操作不能作为多项式原子：%s" % op)
    height = _subtree_height(val)
    total_depth = depth + height - 1
    if total_depth > budget.limits.max_depth:
        raise PolyError("depth_limit", "不透明子树深度超过预算：%d > %d" % (
            total_depth, budget.limits.max_depth),
            {"depth": total_depth, "limit": budget.limits.max_depth})
    if total_depth > budget.max_depth_seen:
        budget.max_depth_seen = total_depth
    # Any other pure NUM atom: scalar params, opaque result tokens, field read
    # results, max/min/abs/if results.  The atom identity is its full structural
    # value; one comparison shares the mapping for both sides.
    key = _as_atom_key(val)
    idx = atoms.get(key)
    if idx is None:
        idx = len(atoms)
        atoms[key] = idx
    _check_coeff(1, budget)
    return {(idx,): 1}


def _serialize_terms(poly: Dict[Tuple[int, ...], int], atom_labels: List[str],
                     atoms_meta: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    items = []
    for monomial, coeff in sorted(poly.items(), key=lambda kv: (len(kv[0]), kv[0])):
        items.append({
            "monomial_atoms": [atoms_meta[i]["atom_id"] for i in monomial],
            "monomial_labels": [atom_labels[i] for i in monomial],
            "coefficient": str(coeff),
            "coefficient_int": coeff,
        })
    return items


def _display_poly(poly: Dict[Tuple[int, ...], int], atom_labels: List[str]) -> str:
    if not poly:
        return "0"
    parts: List[str] = []
    for monomial, coeff in sorted(poly.items(), key=lambda kv: (len(kv[0]), kv[0])):
        if not monomial:
            term = str(coeff)
        else:
            base = "*".join(atom_labels[i] for i in monomial)
            term = base if coeff == 1 else ("-" + base if coeff == -1 else "%d*%s" % (coeff, base))
        if parts and not term.startswith("-"):
            parts.append("+" + term)
        else:
            parts.append(term)
    return "".join(parts)


def _display_truncated(text: str, limit: int) -> Tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    marker = "…<truncated>"
    if limit <= len(marker):
        return marker[:max(0, limit)], True
    return text[:limit - len(marker)] + marker, True


def _value_to_val(value: Any) -> Any:
    from .engine import NUM, Val
    if isinstance(value, Val):
        return value
    if isinstance(value, list):
        if len(value) != 3:
            raise PolyError("unsupported_value", "表达式数组必须是 [left, op, right]")
        left, op, right = value
        if op not in ("+", "-", "*"):
            raise PolyError("unsupported_value", "未登记的多项式运算符：%s" % (op,))
        return Val(NUM, op, None, (_value_to_val(left), _value_to_val(right)))
    if isinstance(value, str):
        return Val(NUM, "param", value)
    if _is_int(value):
        return Val(NUM, "literal", value)
    raise PolyError("unsupported_value", "不支持的表达式项：%r" % (value,))


def _evaluate(val: Any, domain: str, env: Dict[str, int]) -> Optional[int]:
    """Evaluate a pure polynomial expression for a concrete witness check."""
    from .engine import NUM, Val
    if not isinstance(val, Val):
        try:
            val = _value_to_val(val)
        except PolyError:
            return None
    if val.kind != NUM:
        return None
    if val.op == "literal":
        if not _is_int(val.value):
            return None
        return _norm_coeff(val.value, domain)
    if val.op in ("+", "-", "*") and len(val.args) == 2:
        a = _evaluate(val.args[0], domain, env)
        b = _evaluate(val.args[1], domain, env)
        if a is None or b is None:
            return None
        raw = {"+": a + b, "-": a - b, "*": a * b}[val.op]
        return _norm_coeff(raw, domain)
    if val.op == "unary" and val.value == "-" and len(val.args) == 1:
        a = _evaluate(val.args[0], domain, env)
        return None if a is None else _norm_coeff(-a, domain)
    if val.op == "param":
        name = str(val.value)
        if name not in env:
            return None
        bound = env[name]
        if type(bound) is not int:
            return None
        if domain == "u32" and not (0 <= bound < U32_MODULUS):
            return None
        return _norm_coeff(bound, domain)
    return None


def _find_witness(left: Any, right: Any, domain: str, atoms: Dict[Any, int],
                  budget: PolyBudget) -> Optional[Dict[str, Any]]:
    """Find a small concrete input for the difference, without consulting any oracle.

    Only bound NUM params of the compared expression are enumerated.  A witness
    is returned only after evaluating both original expressions at that input.
    """
    from .engine import Val
    params: List[str] = []
    non_param_atom = False
    for atom in atoms:
        if getattr(atom, "kind", None) == "num" and getattr(atom, "op", None) == "param":
            name = str(getattr(atom, "value", ""))
            if name and name not in params:
                params.append(name)
        else:
            non_param_atom = True
    if non_param_atom or len(params) > budget.limits.max_witness_atoms:
        return None
    vals = [0, 1, 2, 3, U32_MODULUS - 1] if domain == "u32" else [0, 1, 2, -1, 3]
    tested = 0
    def walk(i: int, env: Dict[str, int]) -> Optional[Dict[str, Any]]:
        nonlocal tested
        if i == len(params):
            if tested >= budget.limits.max_witness_samples:
                return None
            tested += 1
            lv = _evaluate(left, domain, env)
            rv = _evaluate(right, domain, env)
            if lv is None or rv is None:
                return None
            if lv != rv:
                return {"bindings": dict(env), "left": lv, "right": rv,
                        "domain": SUPPORTED_DOMAINS.get(domain, domain),
                        "checked": True}
            return None
        name = params[i]
        for v in vals:
            env[name] = v
            found = walk(i + 1, env)
            if found is not None:
                return found
        return None
    return walk(0, {})


def compare_polynomials(left: Any, right: Any, domain: str,
                        limits: Optional[PolyLimits] = None,
                        search_witness: bool = True) -> PolyOutcome:
    """Compare two pure NUM expressions in one shared, bounded atom table."""
    limits = limits or PolyLimits()
    budget = PolyBudget(limits=limits)
    limits_dict = {
        "max_depth": limits.max_depth, "max_terms": limits.max_terms,
        "max_product_pairs": limits.max_product_pairs, "max_degree": limits.max_degree,
        "max_coeff_bits": limits.max_coeff_bits,
        "max_display_chars": limits.max_display_chars,
    }
    domain_key = str(domain)
    if domain_key not in SUPPORTED_DOMAINS:
        return PolyOutcome("unknown", "", "unsupported_domain",
                           {"supported_domains": ["int", "u32"],
                            "domain": domain_key},
                           budget.usage(), limits_dict, "", False, None,
                           "不支持的多项式数值域：%s" % domain_key)
    try:
        lv = _value_to_val(left)
        rv = _value_to_val(right)
        if lv.kind != "num" or rv.kind != "num":
            raise PolyError("unsupported_value", "多项式比较需要 NUM 值")
        atoms: Dict[Any, int] = {}
        lp = _terms(lv, domain_key, atoms, budget)
        # Right side MUST reuse the same atom table.  A new table here is the
        # historical bug that treated the first atom of each side as index 0.
        rp = _terms(rv, domain_key, atoms, budget)
        atom_labels = [_atom_label(a) for a in atoms]
        atom_ids = ["a%d" % i for i in range(len(atoms))]
        atoms_meta = []
        for i, atom in enumerate(atoms):
            m = _atom_meta(atom)
            m["atom_id"] = atom_ids[i]
            m["index"] = i
            atoms_meta.append(m)
        left_items = _serialize_terms(lp, atom_labels, atoms_meta)
        right_items = _serialize_terms(rp, atom_labels, atoms_meta)
        diff = dict(lp)
        for monomial, coeff in rp.items():
            nv = _norm_coeff(diff.get(monomial, 0) - coeff, domain_key)
            if nv:
                diff[monomial] = nv
            else:
                diff.pop(monomial, None)
        diff_items = _serialize_terms(diff, atom_labels, atoms_meta)
        full_text = "left=" + _display_poly(lp, atom_labels) + "; right=" + _display_poly(rp, atom_labels)
        display, display_truncated = _display_truncated(full_text, limits.max_display_chars)
        cert = {
            "schema": "poly-terms-1",
            "domain": SUPPORTED_DOMAINS[domain_key],
            "internal_domain": domain_key,
            "atoms": atoms_meta,
            "left_terms": left_items,
            "right_terms": right_items,
            "difference_terms": diff_items,
            "same_term_table": lp == rp,
            "display_full_chars": len(full_text),
        }
        if lp == rp:
            return PolyOutcome("equal", domain_key, None, cert, budget.usage(), limits_dict,
                               display, display_truncated, None,
                               "规范项表相同，同绑定同域下恒等")
        witness = None
        if search_witness:
            try:
                witness = _find_witness(lv, rv, domain_key, atoms, budget)
            except Exception:
                witness = None
        if witness is not None:
            return PolyOutcome("different", domain_key, None, cert, budget.usage(), limits_dict,
                               display, display_truncated, witness,
                               "规范项表不同，且已由具体输入复算左右值不同")
        return PolyOutcome("unknown", domain_key, "normal_forms_differ", cert,
                           budget.usage(), limits_dict, display, display_truncated, None,
                           "规范项表不同，但尚未取得具体反例或完备判据；不声明恒等也不声明处处不等")
    except PolyError as err:
        return PolyOutcome("unknown", domain_key if domain_key in SUPPORTED_DOMAINS else "",
                           err.reason, {"error": err.message, "detail": err.detail},
                           budget.usage(), limits_dict, "", False, None, err.message)
    except Exception as err:  # malformed external adapter value: conservative unknown
        return PolyOutcome("unknown", domain_key if domain_key in SUPPORTED_DOMAINS else "",
                           "unsupported_value", {"error": "%s: %s" % (type(err).__name__, err)},
                           budget.usage(), limits_dict, "", False, None,
                           "表达式无法进入规范多项式")


def polynomial_equivalent(left: Any, right: Any, domain: str) -> bool:
    """Compatibility boolean: True only for a proved equality certificate.

    False deliberately covers both a concrete difference and an unknown
    (unsupported domain/value/resource/no witness); callers needing the
    distinction must use :func:`compare_polynomials`.
    """
    return compare_polynomials(left, right, domain).status == "equal"


def is_zero_polynomial(value: Any, domain: str) -> bool:
    """True only when the canonical term table is empty in a supported domain."""
    outcome = compare_polynomials(value, 0, domain, search_witness=False)
    # compare_polynomials(value,0)==equal iff canonical table empty (or value is
    # itself a literal that normalizes to 0).
    return outcome.status == "equal"


def _check_bindings(domain: str, bindings: Any) -> bool:
    if not isinstance(bindings, dict):
        return False
    for key, val in bindings.items():
        if not isinstance(key, str) or not key:
            return False
        if type(val) is not int:
            return False
        if domain == "u32" and not (0 <= val < U32_MODULUS):
            return False
    return True


def evaluate_polynomial(value: Any, domain: str, bindings: Dict[str, int]) -> Optional[int]:
    """Evaluate a pure canonical expression at strict concrete integer bindings."""
    if domain not in SUPPORTED_DOMAINS or not _check_bindings(domain, bindings):
        return None
    try:
        return _evaluate(_value_to_val(value), domain, bindings)
    except Exception:
        return None
