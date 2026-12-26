"""CA62-08 guard compatibility and entailment on a finite Boolean domain.

The public adapter contract (v0.6.2, ch. 21 M2 and ch. 26 section 2) is small:
each condition denotes a set of allowed assignments and we report only two
Booleans.  This module keeps the reasoning and the diagnostics behind that
contract separate so the CLI never has to guess.

Canonical guards
----------------
A three-character string over ``*01`` describes variables ``a``, ``b``, ``c``
in that order: ``*`` leaves the variable unconstrained, ``0`` means false and
``1`` means true.  ``***`` is the empty conjunction (true, all eight
assignments); an empty list means the same thing.  An empty allowed set (an
"empty antecedent", e.g. ``{"op": "literal", "value": false}`` or ``a and
not a``) is infeasible, not unknown.

Extended conditions
-------------------
JSON booleans are literal constants.  Lists are conjunctions.  Strings may
also be a single Boolean atom (``"c1"``, ``"旧值"``), a negated atom
(``"!c1"``), or ``"true"``/``"false"``.  Object nodes (all take ``op``):

* ``literal``: ``value`` is a JSON boolean.
* ``bound_bool``: ``name`` is a display name; its identity is the optional
  ``binding`` string, otherwise ``name`` plus the optional identity fields
  ``scope``, ``definition``, ``version``, ``point`` and ``read``.  Two atoms
  with the same name but different identity fields are independent.  A
  ``bound_bool`` with only ``name`` is the same atom as the matching pattern
  position; an explicit ``binding`` equal to the name also matches it.
* ``not``: ``arg``; ``and`` / ``or``: ``args`` (empty and/or are true/false).
* ``opaque`` / ``unknown``: an atom whose theory/meaning is not available.
  Its optional readable identity is ``predicate`` (or ``binding``/``name``
  with identity fields).  A bare ``unknown`` gets a fresh identity per
  occurrence, so two unresolved conditions are never equated by accident.
* ``compare`` / ``same_instance``: same treatment; identity is the node's
  structural fields (excluding notes).  Equal nodes denote the same opaque
  atom, different predicates are never assumed independent witnesses.
* ``sequence`` (alias ``trace``): ``steps`` are ``assign``/``set`` and
  ``guard``/``assume`` operations executed in order.  ``assign`` resolves its
  ``value`` in the current environment, creates a fresh internal binding (or
  uses explicit ``binding``/identity fields), and makes it current for that
  name; a later assignment overwrites the current binding.  ``guard`` /
  ``assume`` conjoins ``condition`` (negated when ``expected`` is false).
  Guards already conjoined stay as constraints even if a later assignment
  overwrites the name.  Assignments are local to their sequence and do not
  leak into the other side.

Decisions
---------
For pure Boolean conditions, L and R are exact model sets.  ``compatible`` is
``L & R != 0``; ``left_implies_right`` is ``L <= R`` (no assignment in L
violates R).  If L is empty, compatibility is false and implication is true
*vacuously*; the decision carries ``outcome='infeasible'``,
``entailment_status='vacuous'`` and ``left_feasible=False`` and never emits a
witness, so callers cannot mistake it for an executable path.

Opaque atoms (unknown theory) are semantically undecided.  They are never
used to claim ``compatible=True``: that answer requires a concrete model over
the full Boolean state.  Entailment can still be ``True`` when the Boolean
skeleton alone guarantees it for every interpretation of the opaque atoms
(for example ``p & q => p`` or ``p => true``); otherwise it stays unknown and
the reported Boolean is conservative false.  ``explain_record`` reveals the
difference and never presents an abstract countermodel as a real one.

Limits
------
Exceeding any limit reports ``outcome='over_budget'`` with conservative
false/false and no model counts.  Defaults: 12 atoms (2**12 valuations), 512
parsed nodes, depth 64, 256 sequence steps.  These are engineering guards for
this finite Boolean adapter, not completeness claims.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Dict, List, Optional, Tuple, Union

PATTERN_VARS: Tuple[str, ...] = ("a", "b", "c")
_BOUND_IDENTITY_FIELDS: Tuple[str, ...] = (
    "scope", "definition", "version", "point", "read")
_MISSING = object()


class GuardInputError(ValueError):
    """Malformed guard input or unsupported condition syntax."""


@dataclass(frozen=True)
class GuardLimits:
    """Resource bounds for the finite-domain evaluator (engineering guards)."""

    max_atoms: int = 12
    max_nodes: int = 512
    max_depth: int = 64
    max_steps: int = 256


@dataclass(frozen=True)
class GuardDecision:
    """Both public Booleans plus diagnostics; booleans stay conservative."""

    compatible: bool
    left_implies_right: bool
    outcome: str
    compatible_status: str
    entailment_status: str
    left_feasible: Optional[bool]
    right_feasible: Optional[bool]
    left_models: Optional[int]
    right_models: Optional[int]
    intersection_models: Optional[int]
    counterexample_models: Optional[int]
    atoms: Tuple[str, ...] = ()
    opaque_atoms: Tuple[str, ...] = ()
    witness: Optional[Dict[str, bool]] = None
    counterexample: Optional[Dict[str, bool]] = None
    notes: Tuple[str, ...] = ()


@dataclass(frozen=True)
class _Const:
    value: bool


@dataclass(frozen=True)
class _Atom:
    key: Tuple[Any, ...]


@dataclass(frozen=True)
class _Not:
    arg: "_Expr"


@dataclass(frozen=True)
class _And:
    args: Tuple["_Expr", ...]


@dataclass(frozen=True)
class _Or:
    args: Tuple["_Expr", ...]


_Expr = Union[_Const, _Atom, _Not, _And, _Or]


@dataclass(frozen=True)
class _AtomInfo:
    label: str
    opaque: bool


@dataclass
class _Scope:
    env: Dict[str, Tuple[Any, ...]]
    bindings: Dict[Tuple[Any, ...], _Expr]


class _OverBudget(Exception):
    """Internal signal; converted into a conservative GuardDecision."""


def _canonical(value: Any) -> str:
    """Use typed JSON for identity. The string "1" and the number 1 are distinct."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _short(text: str, limit: int = 72) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _bound_key_and_label(node: Dict[str, Any]) -> Tuple[Tuple[Any, ...], str]:
    name = node.get("name")
    if not isinstance(name, str) or not name:
        raise GuardInputError("bound_bool requires a non-empty string 'name'")
    binding = node.get("binding")
    if binding is not None:
        binding_text = _canonical(binding)
        return ("bound", ("binding", binding_text)), f"{name}@{_short(binding_text, 48)}"
    fields = tuple(
        (field, _canonical(node[field]))
        for field in _BOUND_IDENTITY_FIELDS
        if node.get(field) is not None
    )
    if not fields:
        return ("bound", ("binding", _canonical(name))), name
    suffix = ",".join(f"{field}={_short(value, 32)}" for field, value in fields)
    return ("bound", ("versioned", name, fields)), f"{name}[{suffix}]"


class _Resolver:
    """Parse a condition into a Boolean expression and its atom registry."""

    def __init__(self, limits: GuardLimits):
        self.limits = limits
        self.node_count = 0
        self.step_count = 0
        self._anon = 0
        self.atom_order: List[Tuple[Any, ...]] = []
        self.atoms: Dict[Tuple[Any, ...], _AtomInfo] = {}
        self._used_labels: Dict[str, Tuple[Any, ...]] = {}

    # -- budgets ---------------------------------------------------------
    def _tick(self, count: int = 1) -> None:
        self.node_count += count
        if self.node_count > self.limits.max_nodes:
            raise _OverBudget(
                f"node_budget: more than {self.limits.max_nodes} parsed nodes")

    def _check_depth(self, depth: int) -> None:
        if depth > self.limits.max_depth:
            raise _OverBudget(
                f"depth_budget: condition nesting exceeds {self.limits.max_depth}")

    # -- atoms -----------------------------------------------------------
    def _atom(self, key: Tuple[Any, ...], label: str, opaque: bool = False) -> _Atom:
        self._tick()
        if key in self.atoms:
            return _Atom(key)
        base = label or "atom"
        label = base
        suffix = 2
        while label in self._used_labels:
            label = f"{base}#{suffix}"
            suffix += 1
        self._used_labels[label] = key
        self.atoms[key] = _AtomInfo(label, opaque)
        self.atom_order.append(key)
        return _Atom(key)

    def _bound_atom(self, node: Dict[str, Any]) -> _Atom:
        key, label = _bound_key_and_label(node)
        return self._atom(key, label, opaque=False)

    def _anonymous_opaque(self, op: str) -> _Atom:
        self._anon += 1
        key = (f"opaque.anon.{op}", self._anon)
        return self._atom(key, f"{op}#{self._anon}", opaque=True)

    # -- parsing ---------------------------------------------------------
    def resolve(self, node: Any, scope: _Scope, depth: int = 1) -> _Expr:
        self._check_depth(depth)
        self._tick()
        if isinstance(node, bool):
            return _Const(node)
        if node is None:
            return self._anonymous_opaque("unknown")
        if isinstance(node, str):
            return self._resolve_string(node, scope, depth)
        if isinstance(node, (list, tuple)):
            return _And(tuple(self.resolve(item, scope, depth + 1) for item in node))
        if isinstance(node, dict):
            return self._resolve_dict(node, scope, depth)
        raise GuardInputError(f"unsupported condition value: {node!r}")

    def _resolve_string(self, text: str, scope: _Scope, depth: int) -> _Expr:
        if text == "":
            return _And(())
        if text == "true":
            return _Const(True)
        if text == "false":
            return _Const(False)
        if len(text) == 3 and all(ch in "*01" for ch in text):
            parts: List[_Expr] = []
            for name, mark in zip(PATTERN_VARS, text):
                if mark == "*":
                    continue
                atom = self._bound_atom({"name": name})
                parts.append(atom if mark == "1" else _Not(atom))
            return _And(tuple(parts))
        if all(ch in "*01" for ch in text):
            raise GuardInputError(
                f"pattern {text!r} must contain exactly 3 positions for a, b, c")
        if text.startswith("!"):
            name = text[1:]
            if not name:
                raise GuardInputError("negated atom '!' needs a name")
            # Negation has the same operand semantics as the structured "not".
            return _Not(self.resolve(name, scope, depth + 1))
        return self.resolve({"op": "bound_bool", "name": text}, scope, depth + 1)

    def _resolve_dict(self, node: Dict[str, Any], scope: _Scope, depth: int) -> _Expr:
        op = node.get("op", _MISSING)
        if op is _MISSING:
            raise GuardInputError("condition object requires an 'op' field")
        if not isinstance(op, str):
            raise GuardInputError("condition 'op' must be a string")
        if op == "literal":
            if "value" not in node:
                raise GuardInputError("'literal' requires 'value'")
            value = node["value"]
            if type(value) is not bool:
                raise GuardInputError("'literal' value must be a JSON boolean")
            return _Const(value)
        if op == "bound_bool":
            key, label = _bound_key_and_label(node)
            name = node["name"]
            explicit = node.get("binding") is not None or any(
                node.get(field) is not None for field in _BOUND_IDENTITY_FIELDS)
            if explicit:
                bound = scope.bindings.get(key)
                if bound is not None:
                    return bound
            else:
                current = scope.env.get(name)
                if current is not None:
                    bound = scope.bindings.get(current)
                    if bound is not None:
                        return bound
            return self._atom(key, label, opaque=False)
        if op == "not":
            if "arg" not in node:
                raise GuardInputError("'not' requires 'arg'")
            return _Not(self.resolve(node["arg"], scope, depth + 1))
        if op in ("and", "or"):
            args = node.get("args", _MISSING)
            if args is _MISSING or not isinstance(args, list):
                raise GuardInputError(f"{op!r} requires a list 'args'")
            resolved = tuple(self.resolve(arg, scope, depth + 1) for arg in args)
            return _And(resolved) if op == "and" else _Or(resolved)
        if op in ("opaque", "unknown", "compare", "same_instance"):
            return self._opaque_atom(node, op)
        if op in ("sequence", "trace"):
            return self._resolve_sequence(node, scope, depth)
        raise GuardInputError(f"unsupported condition op: {op!r}")

    def _opaque_atom(self, node: Dict[str, Any], op: str) -> _Atom:
        if op in ("opaque", "unknown"):
            binding = node.get("binding")
            if binding is not None:
                text = _canonical(binding)
                key = ("opaque.binding", text)
                label = f"{op}({_short(text, 48)})"
            elif "predicate" in node:
                text = _canonical(node["predicate"])
                key = ("opaque.predicate", text)
                display = node["predicate"] if isinstance(node["predicate"], str) else text
                label = f"{op}({_short(display, 72)})"
            elif node.get("name") is not None:
                name = node["name"]
                if not isinstance(name, str) or not name:
                    raise GuardInputError(f"{op!r} requires a non-empty string 'name'")
                fields = tuple(
                    (field, _canonical(node[field]))
                    for field in _BOUND_IDENTITY_FIELDS
                    if node.get(field) is not None
                )
                key = ("opaque.named", op, name, fields)
                label = f"{op}({_short(name, 48)})"
            else:
                return self._anonymous_opaque(op)
        else:
            structural = {
                field: value for field, value in node.items()
                if field not in ("op", "reason", "note", "label")
            }
            text = _canonical(structural)
            key = (f"opaque.struct.{op}", text)
            label = f"{op}({_short(text, 72)})"
        return self._atom(key, label, opaque=True)

    # -- ordered overwrite / assignment sequences ------------------------
    def _assignment_key(self, step: Dict[str, Any], name: str) -> Tuple[Any, ...]:
        explicit = step.get("binding") is not None or any(
            step.get(field) is not None for field in _BOUND_IDENTITY_FIELDS)
        if not explicit:
            # Every unversioned assignment creates a fresh binding.  Earlier
            # atoms already conjoined into the path condition keep their own
            # identity; the name now resolves to this new binding.
            return ("local", name, self.step_count)
        identity = {"name": name}
        if step.get("binding") is not None:
            identity["binding"] = step["binding"]
        for field in _BOUND_IDENTITY_FIELDS:
            if step.get(field) is not None:
                identity[field] = step[field]
        key, _ = _bound_key_and_label(identity)
        return key

    def _resolve_sequence(self, node: Dict[str, Any], scope: _Scope, depth: int) -> _Expr:
        steps = node.get("steps", _MISSING)
        if steps is _MISSING or not isinstance(steps, list):
            raise GuardInputError("'sequence' requires a list 'steps'")
        local = _Scope(dict(scope.env), dict(scope.bindings))
        guards: List[_Expr] = []
        for index, step in enumerate(steps):
            if not isinstance(step, dict):
                raise GuardInputError(f"sequence step {index} must be an object")
            operation = step.get("op")
            self.step_count += 1
            if self.step_count > self.limits.max_steps:
                raise _OverBudget(
                    f"step_budget: more than {self.limits.max_steps} sequence steps")
            if operation in ("guard", "assume"):
                if "condition" not in step:
                    raise GuardInputError(
                        f"sequence {operation!r} step {index} requires 'condition'")
                expected = step.get("expected", True)
                if type(expected) is not bool:
                    raise GuardInputError("guard 'expected' must be a JSON boolean")
                condition = self.resolve(step["condition"], local, depth + 1)
                guards.append(condition if expected else _Not(condition))
                if not expected:
                    self._tick()
            elif operation in ("assign", "set"):
                name = step.get("name")
                if not isinstance(name, str) or not name:
                    raise GuardInputError(
                        f"sequence assign step {index} requires a non-empty 'name'")
                if "value" not in step:
                    raise GuardInputError(
                        f"sequence assign step {index} requires 'value'")
                value = self.resolve(step["value"], local, depth + 1)
                key = self._assignment_key(step, name)
                local.bindings[key] = value
                local.env[name] = key
            else:
                raise GuardInputError(f"unsupported sequence step op: {operation!r}")
        return _And(tuple(guards))


# ---------------------------------------------------------------------------
# Finite Boolean evaluation as bit masks
# ---------------------------------------------------------------------------

@lru_cache(maxsize=32)
def _base_masks(atom_count: int) -> Tuple[Tuple[int, ...], int]:
    """Bit i of a mask is the model with atom i true (least-significant first)."""
    size = 1 << atom_count
    full = (1 << size) - 1
    masks: List[int] = []
    for bit in range(atom_count):
        run = 1 << bit
        block = (1 << run) - 1
        mask = 0
        start = run
        while start < size:
            mask |= block << start
            start += run << 1
        masks.append(mask)
    return tuple(masks), full


def _eval_mask(expr: _Expr, atom_masks: Dict[Tuple[Any, ...], int], full: int) -> int:
    if isinstance(expr, _Const):
        return full if expr.value else 0
    if isinstance(expr, _Atom):
        return atom_masks[expr.key]
    if isinstance(expr, _Not):
        return full ^ _eval_mask(expr.arg, atom_masks, full)
    if isinstance(expr, _And):
        result = full
        for arg in expr.args:
            result &= _eval_mask(arg, atom_masks, full)
        return result
    if isinstance(expr, _Or):
        result = 0
        for arg in expr.args:
            result |= _eval_mask(arg, atom_masks, full)
        return result
    raise AssertionError(f"unexpected expression node: {expr!r}")


def _count_bits(mask: int) -> int:
    return bin(mask).count("1")


def _first_model(
        mask: int,
        keys: List[Tuple[Any, ...]],
        labels: List[str]) -> Optional[Dict[str, bool]]:
    if not mask:
        return None
    index = (mask & -mask).bit_length() - 1
    return {labels[i]: bool((index >> i) & 1) for i in range(len(keys))}


def _over_budget(reason: str) -> GuardDecision:
    return GuardDecision(
        compatible=False,
        left_implies_right=False,
        outcome="over_budget",
        compatible_status="over_budget",
        entailment_status="over_budget",
        left_feasible=None,
        right_feasible=None,
        left_models=None,
        right_models=None,
        intersection_models=None,
        counterexample_models=None,
        notes=(f"evaluation budget exceeded ({reason}); conservative false/false, no decision claimed",),
    )


def analyze_pair(
        left: Any,
        right: Any,
        limits: Optional[GuardLimits] = None) -> GuardDecision:
    """Compute compatibility and left-entails-right for two guard conditions.

    Both sides share one atom table: equal binding identities are correlated,
    distinct identities (including same name with another definition/version)
    stay independent.  See the module docstring for the accepted forms.
    """
    limits = limits or GuardLimits()
    resolver = _Resolver(limits)
    scope = _Scope(env={}, bindings={})
    try:
        left_expr = resolver.resolve(left, scope)
        right_expr = resolver.resolve(right, scope)
        if len(resolver.atom_order) > limits.max_atoms:
            raise _OverBudget(
                f"atom_budget: {len(resolver.atom_order)} atoms > {limits.max_atoms}")
    except _OverBudget as exc:
        return _over_budget(str(exc))

    keys = list(resolver.atom_order)
    labels = [resolver.atoms[key].label for key in keys]
    opaque_flags = [resolver.atoms[key].opaque for key in keys]
    base_masks, full = _base_masks(len(keys))
    atom_masks = {key: base_masks[index] for index, key in enumerate(keys)}
    left_mask = _eval_mask(left_expr, atom_masks, full)
    right_mask = _eval_mask(right_expr, atom_masks, full)
    intersection = left_mask & right_mask
    counterexamples = left_mask & (full ^ right_mask)

    atom_labels = tuple(labels)
    opaque_labels = tuple(label for label, flag in zip(labels, opaque_flags) if flag)
    has_opaque = bool(opaque_labels)
    left_count = _count_bits(left_mask)
    right_count = _count_bits(right_mask)

    if left_mask == 0:
        # The empty allowed set: implication is mathematically vacuous.  Keep
        # it visibly infeasible and emit no witness; never suggest an execution.
        right_feasible = False if right_mask == 0 else (None if has_opaque else True)
        return GuardDecision(
            compatible=False,
            left_implies_right=True,
            outcome="infeasible",
            compatible_status="infeasible",
            entailment_status="vacuous",
            left_feasible=False,
            right_feasible=right_feasible,
            left_models=0,
            right_models=right_count,
            intersection_models=0,
            counterexample_models=0,
            atoms=atom_labels,
            opaque_atoms=opaque_labels,
            notes=("left allowed set is empty; entailment is vacuously true and does not establish an executable path",),
        )

    if has_opaque:
        # Boolean abstraction is an over-approximation.  Nonempty intersection
        # is not a real witness, so compatibility is never claimed; a Boolean
        # skeleton proof of implication is sound for every opaque interpretation.
        if counterexamples == 0:
            entails = True
            entailment_status = "entailed"
            notes = ("entailment follows from the Boolean skeleton for every interpretation of opaque atoms; compatible stays conservative false",)
        else:
            entails = False
            entailment_status = "unknown"
            notes = ("opaque/unknown atoms have no theory here; compatibility is not established and the abstract countermodel is not a real execution counterexample",)
        return GuardDecision(
            compatible=False,
            left_implies_right=entails,
            outcome="unknown",
            compatible_status="incompatible" if intersection == 0 else "unknown",
            entailment_status=entailment_status,
            left_feasible=None,
            right_feasible=False if right_mask == 0 else None,
            left_models=left_count,
            right_models=right_count,
            intersection_models=_count_bits(intersection),
            counterexample_models=_count_bits(counterexamples),
            atoms=atom_labels,
            opaque_atoms=opaque_labels,
            notes=notes,
        )

    compatible = intersection != 0
    entails = counterexamples == 0
    return GuardDecision(
        compatible=compatible,
        left_implies_right=entails,
        outcome="decided",
        compatible_status="compatible" if compatible else "incompatible",
        entailment_status="entailed" if entails else "not_entailed",
        left_feasible=True,
        right_feasible=right_mask != 0,
        left_models=left_count,
        right_models=right_count,
        intersection_models=_count_bits(intersection),
        counterexample_models=_count_bits(counterexamples),
        atoms=atom_labels,
        opaque_atoms=(),
        witness=_first_model(intersection, keys, labels) if compatible else None,
        counterexample=_first_model(counterexamples, keys, labels) if not entails else None,
    )


def public_row(row_id: str, decision: GuardDecision) -> Dict[str, Any]:
    """The audit-compatible three-key row; booleans are real JSON booleans."""
    return {
        "id": row_id,
        "compatible": bool(decision.compatible),
        "left_implies_right": bool(decision.left_implies_right),
    }


def explain_record(row_id: str, decision: GuardDecision) -> Dict[str, Any]:
    """Detailed diagnostics for ``--explain``; never part of the 3-key answer."""
    return {
        "id": row_id,
        "outcome": decision.outcome,
        "compatible": decision.compatible,
        "left_implies_right": decision.left_implies_right,
        "compatible_status": decision.compatible_status,
        "entailment_status": decision.entailment_status,
        "left_feasible": decision.left_feasible,
        "right_feasible": decision.right_feasible,
        "left_models": decision.left_models,
        "right_models": decision.right_models,
        "intersection_models": decision.intersection_models,
        "counterexample_models": decision.counterexample_models,
        "atoms": list(decision.atoms),
        "opaque_atoms": list(decision.opaque_atoms),
        "witness": decision.witness,
        "counterexample": decision.counterexample,
        "notes": list(decision.notes),
    }
