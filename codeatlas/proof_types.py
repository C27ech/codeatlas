"""Typed proof/assertion contracts for v0.6.2 M6a and exchange format ca-assertion-1.

The module deliberately separates four layers:
1. exchange shape (JSON-Schema 2020-12 subset, no third-party dependency);
2. typed predicate/proposition records;
3. reference/scope/rule eligibility checks;
4. support-group closure from independent roots.

No function here evaluates source programs or derives a mathematical claim.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

ASSERTION_SCHEMA_VERSION = "ca-assertion-1"
PREDICATE_KINDS = ("normal_return", "return_scale", "strict_decrease", "external_call")
DECISIONS = ("proved", "refuted", "unknown", "conflict", "infeasible")
COVERAGES = ("closed", "partial", "open", "not_recorded")
LIFECYCLES = ("active", "quarantined", "retracted", "superseded")
RUN_STATES = ("pending", "running", "finished", "blocked", "failed", "not_applicable")
READ_RULES = {
    "normal_return": {"observation": {"return"}, "exit": {"normal"},
                      "domain": {"math_int", "u32_mod", "u64_mod"}},
    "return_scale": {"observation": {"return"}, "exit": {"normal"},
                     "domain": {"math_int", "u32_mod", "u64_mod"}},
    "strict_decrease": {"observation": {"writes", "net_state"}, "exit": {"event", "normal"},
                        "domain": {"math_int", "u32_mod", "u64_mod"}},
    "external_call": {"observation": {"calls"}, "exit": {"all_executions"},
                      "domain": {"events"}},
}


@dataclass(frozen=True)
class ProofTypeError(ValueError):
    message: str
    code: str = "invalid_proof_record"

    def __str__(self) -> str:
        return self.message


@dataclass(frozen=True)
class RunContext:
    project: str
    snapshot: str
    build: str
    source_digest: str
    config_digest: str
    assumptions: str
    frontend_version: str
    analysis_version: str
    rules_version: str
    template_version: str
    target_platform: str = "not_applicable"
    run_id: str = ""

    def scope_ref(self) -> Dict[str, str]:
        return {"project": self.project, "snapshot": self.snapshot, "build": self.build,
                "entry": "", "context": "", "guard": "", "assumptions": self.assumptions}


@dataclass(frozen=True)
class ProofScope:
    project: str
    snapshot: str
    build: str
    entry: str
    context: str
    guard: str
    assumptions: str


@dataclass(frozen=True)
class NormalReturnPredicate:
    expr_id: str
    kind: str = "normal_return"


@dataclass(frozen=True)
class ReturnScalePredicate:
    input_slot: int
    factor: int
    slot_map_id: str
    kind: str = "return_scale"


@dataclass(frozen=True)
class StrictDecreasePredicate:
    basis: str
    location_id: str
    before_id: str
    after_id: str
    kind: str = "strict_decrease"


@dataclass(frozen=True)
class ExternalCallPredicate:
    polarity: str
    reach: str
    boundary_id: str
    kind: str = "external_call"


@dataclass(frozen=True)
class PropositionKey:
    """Canonical logical key; separators never encode user strings ambiguously."""
    scope: Tuple[Any, ...]
    subject: str
    observation: str
    predicate: Tuple[Any, ...]
    domain: str
    conversion_profile: str
    quantifier: str
    exit: str
    slot_map_id: str = ""
    assumptions: str = ""
    guard: str = ""

    def canonical(self) -> Tuple[Any, ...]:
        return (self.scope, self.subject, self.observation, self.predicate,
                self.domain, self.conversion_profile, self.quantifier, self.exit,
                self.slot_map_id, self.assumptions, self.guard)

    def digest(self) -> str:
        import hashlib
        return hashlib.sha256(json.dumps(self.canonical(), ensure_ascii=False,
                                         sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class SupportGroup:
    id: str
    rule_id: str
    rule_version: str
    conclusion: str
    premise_ids: Tuple[str, ...] = ()
    event_ids: Tuple[str, ...] = ()
    root_ids: Tuple[str, ...] = ()
    certificate: Optional[Dict[str, Any]] = None
    subject_ids: Tuple[str, ...] = ()
    predicate_kinds: Tuple[str, ...] = ()
    domains: Tuple[str, ...] = ()
    lifecycle: str = "active"
    expires_version: Optional[str] = None

    def is_independent_root(self) -> bool:
        return bool(self.root_ids) and self.lifecycle == "active"


@dataclass(frozen=True)
class FindingWitness:
    id: str
    assertion_id: str
    kind: str  # positive / counterexample
    bindings: Tuple[Tuple[str, Any], ...] = ()
    actual: Any = None
    expected: Any = None

    def canonical(self) -> Dict[str, Any]:
        return {"id": self.id, "assertion_id": self.assertion_id, "kind": self.kind,
                "bindings": dict(self.bindings), "actual": self.actual, "expected": self.expected}


@dataclass(frozen=True)
class Annotation:
    id: str
    kind: str
    target_id: str
    display_name: str = ""
    scope: Tuple[Tuple[str, str], ...] = ()
    status: str = "active"
    confirmed: bool = False
    aliases: Tuple[str, ...] = ()


@dataclass(frozen=True)
class AssertionAssessment:
    shape_ok: bool
    schema_valid: bool
    references_ok: bool
    semantics_ok: bool
    eligible_for_positive_proof: bool
    lifecycle: str
    decision: str
    reasons: Tuple[str, ...] = ()
    shape_errors: Tuple[str, ...] = ()
    semantic_errors: Tuple[str, ...] = ()
    support_roots: Tuple[str, ...] = ()

    def as_dict(self) -> Dict[str, Any]:
        return {"shape_valid": self.shape_ok, "schema_valid": self.schema_valid,
                "references_valid": self.references_ok, "semantics_valid": self.semantics_ok,
                "eligible_for_requested_proof": self.eligible_for_positive_proof,
                "lifecycle": self.lifecycle, "decision": self.decision,
                "reasons": list(self.reasons), "shape_errors": list(self.shape_errors),
                "semantic_errors": list(self.semantic_errors),
                "support_roots": list(self.support_roots)}


def _schema_path() -> Path:
    return Path(__file__).resolve().with_name("assertion_schema.json")


def load_assertion_schema() -> Dict[str, Any]:
    return json.loads(_schema_path().read_text(encoding="utf-8"))


def _type_ok(instance: Any, expected: str) -> bool:
    if expected == "object":
        return isinstance(instance, dict)
    if expected == "array":
        return isinstance(instance, list)
    if expected == "string":
        return isinstance(instance, str)
    if expected == "integer":
        return isinstance(instance, int) and not isinstance(instance, bool)
    if expected == "number":
        return isinstance(instance, (int, float)) and not isinstance(instance, bool)
    if expected == "boolean":
        return isinstance(instance, bool)
    if expected == "null":
        return instance is None
    return True


def _validate_schema(instance: Any, schema: Dict[str, Any], root: Dict[str, Any],
                     path: str = "$") -> List[str]:
    """Small deterministic JSON-Schema 2020-12 subset sufficient for ca-assertion-1."""
    errors: List[str] = []
    if not isinstance(schema, dict):
        return errors
    ref = schema.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/"):
        target: Any = root
        for part in ref[2:].split("/"):
            target = target.get(part, {}) if isinstance(target, dict) else {}
        errors.extend(_validate_schema(instance, target, root, path))
        return errors
    if "type" in schema and not _type_ok(instance, str(schema["type"])):
        return [f"{path}: expected {schema['type']}"]
    if "const" in schema and instance != schema["const"]:
        errors.append(f"{path}: expected const {schema['const']!r}")
    if "enum" in schema and instance not in schema["enum"]:
        errors.append(f"{path}: value {instance!r} not in enum")
    if isinstance(instance, str):
        if "minLength" in schema and len(instance) < int(schema["minLength"]):
            errors.append(f"{path}: string shorter than minLength")
        if "maxLength" in schema and len(instance) > int(schema["maxLength"]):
            errors.append(f"{path}: string longer than maxLength")
        if "pattern" in schema and re.search(str(schema["pattern"]), instance) is None:
            errors.append(f"{path}: string does not match pattern")
    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        if "minimum" in schema and instance < schema["minimum"]:
            errors.append(f"{path}: below minimum")
        if "maximum" in schema and instance > schema["maximum"]:
            errors.append(f"{path}: above maximum")
    if isinstance(instance, list):
        if "minItems" in schema and len(instance) < int(schema["minItems"]):
            errors.append(f"{path}: fewer than minItems")
        if "maxItems" in schema and len(instance) > int(schema["maxItems"]):
            errors.append(f"{path}: more than maxItems")
        if schema.get("uniqueItems"):
            seen: List[str] = []
            for item in instance:
                key = json.dumps(item, ensure_ascii=False, sort_keys=True)
                if key in seen:
                    errors.append(f"{path}: duplicate item")
                    break
                seen.append(key)
        if "items" in schema:
            for i, item in enumerate(instance):
                errors.extend(_validate_schema(item, schema["items"], root, f"{path}[{i}]"))
    if isinstance(instance, dict):
        for req in schema.get("required") or []:
            if req not in instance:
                errors.append(f"{path}: missing required {req}")
        props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        for key, val in instance.items():
            if key in props:
                errors.extend(_validate_schema(val, props[key], root, f"{path}.{key}"))
            elif schema.get("additionalProperties") is False:
                errors.append(f"{path}: additional property {key}")
    if "oneOf" in schema and isinstance(schema["oneOf"], list):
        valid_branches = 0
        first_errors: List[str] = []
        for idx, branch in enumerate(schema["oneOf"]):
            branch_errors = _validate_schema(instance, branch, root, path)
            if not branch_errors:
                valid_branches += 1
            elif idx == 0:
                first_errors = branch_errors
        if valid_branches != 1:
            errors.append(f"{path}: oneOf matched {valid_branches} branches")
            if valid_branches == 0:
                errors.extend(first_errors[:2])
    if "allOf" in schema and isinstance(schema["allOf"], list):
        for branch in schema["allOf"]:
            errors.extend(_validate_schema(instance, branch, root, path))
    if "if" in schema and "then" in schema:
        if not _validate_schema(instance, schema["if"], root, path):
            errors.extend(_validate_schema(instance, schema["then"], root, path))
    return errors


def validate_assertion_shape(record: Any, schema: Optional[Dict[str, Any]] = None) -> List[str]:
    """Layer 1: exchange shape only (does not decide evidence/reference truth)."""
    schema = schema or load_assertion_schema()
    return _validate_schema(record, schema, schema)


def parse_predicate(data: Any) -> Any:
    if not isinstance(data, dict):
        raise ProofTypeError("谓词必须是对象")
    kind = data.get("kind")
    try:
        if kind == "normal_return":
            return NormalReturnPredicate(expr_id=str(data["expr_id"]))
        if kind == "return_scale":
            return ReturnScalePredicate(int(data["input_slot"]), int(data["factor"]),
                                        str(data["slot_map_id"]))
        if kind == "strict_decrease":
            return StrictDecreasePredicate(str(data["basis"]), str(data["location_id"]),
                                            str(data["before_id"]), str(data["after_id"]))
        if kind == "external_call":
            return ExternalCallPredicate(str(data["polarity"]), str(data["reach"]),
                                         str(data["boundary_id"]))
    except (KeyError, TypeError, ValueError) as error:
        raise ProofTypeError("谓词参数缺失或类型错误：%s" % error, "invalid_predicate")
    raise ProofTypeError("未知谓词类型：%s" % kind, "unknown_predicate")


def proposition_from_record(record: Dict[str, Any]) -> PropositionKey:
    scope = record.get("scope") if isinstance(record.get("scope"), dict) else {}
    pred = parse_predicate(record.get("predicate"))
    pred_tuple = tuple(sorted((k, v) for k, v in record["predicate"].items()))
    return PropositionKey(
        scope=tuple(scope.get(k) for k in ("project", "snapshot", "build", "entry",
                                            "context", "guard", "assumptions")),
        subject=str(record.get("subject_id")), observation=str(record.get("observation")),
        predicate=pred_tuple, domain=str(record.get("domain")),
        conversion_profile=str(record.get("conversion_profile")),
        quantifier=str(record.get("quantifier")), exit=str(record.get("exit")),
        slot_map_id=str(getattr(pred, "slot_map_id", "")),
        assumptions=str(scope.get("assumptions", "")), guard=str(scope.get("guard", "")))


# ---------------------------------------------------------------------------
# Layer 2: declared reference registry and semantic checks


@dataclass
class ProofRegistry:
    """Declarative references used by semantic validation.

    Keys are opaque fixture ids; values describe type/scope/rule expiry.  The
    validator never infers missing references from spelling, titles or samples.
    """
    active_run_ids: Set[str] = field(default_factory=set)
    run_scopes: Dict[str, Dict[str, str]] = field(default_factory=dict)
    subjects: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    support_groups: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    counter_groups: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    closures: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    witnesses: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    gaps: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    objects: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    current_rules: Dict[str, str] = field(default_factory=dict)
    run_lifecycle: Dict[str, str] = field(default_factory=dict)

    def add_run(self, run_id: str, project: str, snapshot: str, build: str,
                lifecycle: str = "active") -> None:
        self.active_run_ids.add(run_id)
        self.run_scopes[run_id] = {"project": project, "snapshot": snapshot, "build": build}
        self.run_lifecycle[run_id] = lifecycle

    def add_subject(self, subject_id: str, *, kind: str, slots: Sequence[int] = (),
                    domain: str = "math_int", slot_maps: Optional[Dict[str, Dict[int, int]]] = None,
                    write_location: Optional[str] = None, entry: str = "") -> None:
        self.subjects[subject_id] = {
            "kind": kind, "slots": list(slots), "domain": domain,
            "slot_maps": slot_maps or {}, "write_location": write_location, "entry": entry,
        }

    def add_support(self, sid: str, *, rule_id: str, rule_version: str,
                    subject_ids: Sequence[str], predicate: Dict[str, Any],
                    domain: str = "math_int", run_ids: Optional[Sequence[str]] = None,
                    lifecycle: str = "active", root_ids: Optional[Sequence[str]] = None,
                    basis: Optional[str] = None, input_slots: Optional[Sequence[int]] = None,
                    observation: Optional[str] = None, exit: Optional[str] = None,
                    boundary_id: Optional[str] = None, location_id: Optional[str] = None,
                    before_id: Optional[str] = None, after_id: Optional[str] = None,
                    expires_version: Optional[str] = None) -> None:
        self.support_groups[sid] = {
            "rule_id": rule_id, "rule_version": rule_version,
            "subject_ids": list(subject_ids), "predicate": dict(predicate),
            "domain": domain, "run_ids": list(run_ids or []),
            "lifecycle": lifecycle,
            "root_ids": list(root_ids if root_ids is not None else ["root:" + sid]),
            "basis": basis, "input_slots": list(input_slots or []),
            "observation": observation, "exit": exit, "boundary_id": boundary_id,
            "location_id": location_id, "before_id": before_id, "after_id": after_id,
            "expires_version": expires_version,
        }

    def add_closure(self, cid: str, *, subject_ids: Sequence[str], observation: str,
                    exits: Sequence[str], domain: str = "math_int") -> None:
        self.closures[cid] = {"subject_ids": list(subject_ids), "observation": observation,
                              "exits": list(exits), "domain": domain}

    def add_witness(self, wid: str, *, subject_id: str, kind: str = "counterexample",
                    predicate: Optional[Dict[str, Any]] = None, observation: str = "",
                    bindings: Optional[Dict[str, Any]] = None) -> None:
        self.witnesses[wid] = {"subject_id": subject_id, "kind": kind,
                               "predicate": predicate or {}, "observation": observation,
                               "bindings": dict(bindings or {}), "lifecycle": "active"}


def default_reference_registry() -> ProofRegistry:
    """Declarative K0/F fixture registry used by the 19 exchange samples.

    These are fixture references, not a substitute for executable product
    evidence; external callers can construct their own ProofRegistry.
    """
    reg = ProofRegistry()
    reg.add_run("run:K0", "demo", "K0", "src")
    reg.add_run("run:F", "demo", "F", "src")
    reg.add_subject("fn:calc.py:scale", kind="function", slots=[0], domain="math_int",
                    slot_maps={"map:x": {0: 0}}, entry="scale")
    reg.add_subject("fn:f", kind="function", slots=[0], domain="math_int", entry="f")
    reg.add_subject("write:f:2", kind="write_event", domain="math_int", write_location="loc:h")
    reg.add_closure("closure:normal", subject_ids=["fn:calc.py:scale"], observation="return",
                    exits=["normal"], domain="math_int")
    reg.add_closure("closure:all", subject_ids=["fn:calc.py:scale"], observation="calls",
                    exits=["all_executions"], domain="events")
    reg.add_closure("closure:guard", subject_ids=["write:f:2"], observation="writes",
                    exits=["event"], domain="math_int")
    reg.add_support("proof:double", rule_id="rule:B06", rule_version="rules-v0.3",
                    subject_ids=["fn:calc.py:scale"],
                    predicate={"kind": "return_scale", "input_slot": 0, "factor": 2,
                               "slot_map_id": "map:x"},
                    domain="math_int", run_ids=["run:K0"], input_slots=[0],
                    observation="return", exit="normal")
    reg.add_support("proof:expr", rule_id="rule:B09", rule_version="rules-v0.3",
                    subject_ids=["fn:calc.py:scale"],
                    predicate={"kind": "normal_return", "expr_id": "expr:2x"},
                    domain="math_int", run_ids=["run:K0"], observation="return", exit="normal")
    reg.add_support("proof:no_call", rule_id="rule:F07", rule_version="rules-v0.3",
                    subject_ids=["fn:calc.py:scale"],
                    predicate={"kind": "external_call", "polarity": "absent",
                               "reach": "transitive", "boundary_id": "boundary:project"},
                    domain="events", run_ids=["run:K0"], observation="calls",
                    exit="all_executions", boundary_id="boundary:project")
    reg.add_support("proof:historical", rule_id="rule:F02", rule_version="rules-v0.3",
                    subject_ids=["write:f:2"],
                    predicate={"kind": "strict_decrease", "basis": "captured_read",
                               "location_id": "loc:h", "before_id": "read:10", "after_id": "post:8"},
                    domain="math_int", run_ids=["run:F"], basis="captured_read",
                    observation="writes", exit="event", location_id="loc:h",
                    before_id="read:10", after_id="post:8")
    reg.add_support("counter:one", rule_id="rule:B06", rule_version="rules-v0.3",
                    subject_ids=["fn:calc.py:scale"],
                    predicate={"kind": "return_scale", "input_slot": 0, "factor": 1,
                               "slot_map_id": "map:x"},
                    domain="math_int", run_ids=["run:K0"], lifecycle="active",
                    observation="return", exit="normal")
    reg.add_support("counter:1to8", rule_id="rule:F02", rule_version="rules-v0.3",
                    subject_ids=["write:f:2"],
                    predicate={"kind": "strict_decrease", "basis": "pre_store_value",
                               "location_id": "loc:h", "before_id": "pre:1", "after_id": "post:8"},
                    domain="math_int", run_ids=["run:F"], basis="pre_store_value",
                    observation="writes", exit="event", location_id="loc:h",
                    before_id="pre:1", after_id="post:8")
    reg.add_witness("w:F-00227", subject_id="write:f:2", kind="counterexample",
                    predicate={"kind": "strict_decrease", "basis": "pre_store_value"},
                    observation="writes", bindings={"h": 10, "p": 1, "d": 2, "z": 8})
    reg.objects.update({
        "loc:h": {"kind": "location", "subject_id": "write:f:2"},
        "read:10": {"kind": "read", "subject_id": "write:f:2", "basis": "captured_read"},
        "pre:1": {"kind": "value", "subject_id": "write:f:2", "basis": "pre_store_value"},
        "post:8": {"kind": "write", "subject_id": "write:f:2"},
        "boundary:project": {"kind": "boundary", "scope": "project"},
        "expr:2x": {"kind": "expression", "subject_id": "fn:calc.py:scale", "slot_map": "map:x"},
        "gap:call_frontier": {"kind": "gap", "reason": "unresolved_external_call"},
        "gap:other_inputs": {"kind": "gap", "reason": "other_inputs_not_closed"},
    })
    reg.current_rules.update({"rule:B06": "rules-v0.3", "rule:B09": "rules-v0.3",
                              "rule:F02": "rules-v0.3", "rule:F07": "rules-v0.3"})
    return reg


def _support_check(reg: ProofRegistry, sid: str, *, role: str, record: Dict[str, Any],
                   pred: Any) -> Tuple[bool, List[str], Dict[str, Any]]:
    reasons: List[str] = []
    table = reg.support_groups if role == "support" else reg.counter_groups
    if role == "counter" and sid in reg.counter_groups:
        item = reg.counter_groups[sid]
    elif sid in table:
        item = table[sid]
    elif role == "counter" and sid in reg.support_groups:
        item = reg.support_groups[sid]
    else:
        return False, [f"{role} {sid} 未登记"], {}
    if item.get("lifecycle", "active") != "active":
        reasons.append(f"{role} {sid} 生命周期为 {item.get('lifecycle')}")
    if sid.startswith("counter:"):
        # Counter group records are checked with the same structural rules.
        pass
    rule_id = str(item.get("rule_id") or "rule:unknown")
    current = reg.current_rules.get(rule_id)
    if current is None:
        reasons.append(f"{rule_id} 未登记规则版本")
    elif item.get("rule_version") != current:
        reasons.append(f"{rule_id} 版本过期：{item.get('rule_version')} != {current}")
    if item.get("expires_version") and item.get("expires_version") == item.get("rule_version"):
        reasons.append(f"{rule_id} 支持组已过期")
    subject = record.get("subject_id")
    if item.get("subject_ids") and subject not in item["subject_ids"]:
        reasons.append(f"{sid} 不支持主体 {subject}")
    if item.get("domain") and item.get("domain") != record.get("domain"):
        reasons.append(f"{sid} 域不匹配")
    scope = record.get("scope") or {}
    scope_ref = {"project": scope.get("project"), "snapshot": scope.get("snapshot"),
                 "build": scope.get("build")}
    for rid in item.get("run_ids") or []:
        if rid not in reg.active_run_ids:
            reasons.append(f"{sid} 引用的运行 {rid} 不活跃")
        elif reg.run_lifecycle.get(rid, "active") != "active":
            reasons.append(f"{sid} 运行 {rid} 生命周期异常")
        elif reg.run_scopes.get(rid) != scope_ref:
            reasons.append(f"{sid} 运行作用域不匹配：{rid}")
    # Predicate structural matching for support groups (counterexample may
    # intentionally negate value/basis; its subject/domain/rule must still match).
    spred = item.get("predicate") or {}
    if role == "support":
        if spred.get("kind") != pred.kind:
            reasons.append(f"{sid} 谓词种类不支持 {pred.kind}")
        elif pred.kind == "return_scale":
            if item.get("input_slots") and pred.input_slot not in item["input_slots"]:
                reasons.append(f"{sid} 不支持输入槽 {pred.input_slot}")
            if spred.get("factor") is not None and pred.factor != spred.get("factor"):
                reasons.append(f"{sid} 倍率不匹配")
            if spred.get("slot_map_id") is not None and pred.slot_map_id != spred.get("slot_map_id"):
                reasons.append(f"{sid} 槽映射不匹配")
        elif pred.kind == "normal_return":
            if spred.get("expr_id") is not None and pred.expr_id != spred.get("expr_id"):
                reasons.append(f"{sid} 表达式引用不匹配")
        elif pred.kind == "strict_decrease":
            if item.get("basis") and pred.basis != item.get("basis"):
                reasons.append(f"{sid} 比较基准不支持 {pred.basis}")
            for key in ("location_id", "before_id", "after_id"):
                if item.get(key) and getattr(pred, key) != item.get(key):
                    reasons.append(f"{sid} {key} 不匹配")
        elif pred.kind == "external_call":
            if spred.get("polarity") and pred.polarity != spred.get("polarity"):
                reasons.append(f"{sid} 极性不匹配")
            if spred.get("reach") and pred.reach != spred.get("reach"):
                reasons.append(f"{sid} 到达范围不匹配")
            if item.get("boundary_id") and pred.boundary_id != item.get("boundary_id"):
                reasons.append(f"{sid} 边界不匹配")
    return not reasons, reasons, item


def resolve_independent_roots(support_groups: Iterable[Dict[str, Any]],
                              unavailable: Optional[Set[str]] = None) -> List[str]:
    """Remove unavailable roots; a support remains iff it has an independent root.

    Groups without root evidence (including mutually-referential cycles) cannot
    prove each other.  A second independent group for the same conclusion keeps
    the conclusion eligible when another group is removed.
    """
    unavailable = unavailable or set()
    groups = [g for g in support_groups if isinstance(g, dict)]
    active: Dict[str, Dict[str, Any]] = {}
    for g in groups:
        gid = str(g.get("id") or "")
        if not gid or gid in unavailable or g.get("lifecycle", "active") != "active":
            continue
        active[gid] = g
    # A group is usable if (a) it owns at least one non-group independent root
    # not in unavailable, or (b) it cites another usable group's root.  Cycles
    # with no such root never become usable.
    def independent_roots(g: Dict[str, Any]) -> Set[str]:
        roots = set()
        for root in g.get("root_ids") or []:
            rid = str(root)
            if rid in unavailable or rid in active:
                continue
            roots.add(rid)
        return roots
    usable: Set[str] = set()
    changed = True
    while changed:
        changed = False
        for gid, g in active.items():
            if gid in usable:
                continue
            if independent_roots(g):
                usable.add(gid); changed = True
                continue
            premises = [str(x) for x in (g.get("premise_ids") or [])]
            if any(p in usable and p != gid for p in premises):
                usable.add(gid); changed = True
    roots: Set[str] = set()
    for gid in usable:
        g = active[gid]
        roots.update(independent_roots(g))
        for p in g.get("premise_ids") or []:
            if str(p) in usable:
                pg = active.get(str(p), {})
                roots.update(independent_roots(pg))
    return sorted(roots)


def validate_assertion(record: Any, registry: Optional[ProofRegistry] = None) -> AssertionAssessment:
    """Validate shape, references and semantics in three distinct layers."""
    shape_errors = validate_assertion_shape(record)
    if not isinstance(record, dict):
        return AssertionAssessment(False, False, False, False, False, "invalid", "unknown",
                                   shape_errors=tuple(shape_errors))
    reg = registry or default_reference_registry()
    shape_ok = not shape_errors
    lifecycle = str(record.get("lifecycle") or "")
    decision = str(record.get("decision") or "")
    reasons: List[str] = []
    sem_errors: List[str] = []
    if not shape_ok:
        return AssertionAssessment(False, False, False, False, False, lifecycle, decision,
                                   reasons=("schema_invalid",), shape_errors=tuple(shape_errors))
    # Shape valid from here.
    pred = parse_predicate(record["predicate"])
    scope = record.get("scope") or {}
    run_id = str(record.get("run_id") or "")
    if run_id not in reg.active_run_ids:
        sem_errors.append(f"run {run_id} 未登记/不活跃")
    elif reg.run_lifecycle.get(run_id, "active") != "active":
        sem_errors.append(f"run {run_id} 生命周期非活跃")
    elif reg.run_scopes.get(run_id) != {"project": scope.get("project"),
                                         "snapshot": scope.get("snapshot"),
                                         "build": scope.get("build")}:
        sem_errors.append("record 作用域与声明运行不一致")
    subject_id = str(record.get("subject_id") or "")
    subject = reg.subjects.get(subject_id)
    if subject is None:
        sem_errors.append(f"主体 {subject_id} 未登记")
    else:
        if pred.kind != "external_call" and subject.get("domain") and subject.get("domain") != record.get("domain"):
            sem_errors.append(f"主体域 {subject.get('domain')} 与记录域 {record.get('domain')} 不一致")
        if pred.kind == "return_scale":
            if pred.input_slot not in (subject.get("slots") or []):
                sem_errors.append(f"主体没有输入槽 {pred.input_slot}")
            smap = (subject.get("slot_maps") or {}).get(pred.slot_map_id)
            if smap is None:
                sem_errors.append(f"未登记槽映射 {pred.slot_map_id}")
            elif pred.input_slot not in smap:
                sem_errors.append(f"槽映射 {pred.slot_map_id} 不覆盖输入槽 {pred.input_slot}")
        if pred.kind == "strict_decrease":
            if subject.get("write_location") and subject.get("write_location") != pred.location_id:
                sem_errors.append(f"主体写入位置与 {pred.location_id} 不一致")
        if pred.kind == "external_call":
            if pred.boundary_id and pred.boundary_id not in reg.objects:
                sem_errors.append(f"未登记外部边界 {pred.boundary_id}")
        if pred.kind == "normal_return":
            if pred.expr_id and pred.expr_id not in reg.objects:
                sem_errors.append(f"未登记返回表达式 {pred.expr_id}")
    # Object-kind checks for strict decrease temporal anchors.
    if pred.kind == "strict_decrease":
        for key in ("location_id", "before_id", "after_id"):
            oid = getattr(pred, key)
            if oid not in reg.objects:
                sem_errors.append(f"未登记时序对象 {oid}")
        before = reg.objects.get(pred.before_id, {})
        after = reg.objects.get(pred.after_id, {})
        expected_before = {"captured_read": "captured_read", "pre_store_value": "pre_store_value",
                           "entry_exit": "entry_exit"}.get(pred.basis)
        if before and expected_before and before.get("basis") != expected_before:
            sem_errors.append(f"{pred.before_id} 不是 {pred.basis} 基准对象")
        if after and after.get("kind") != "write":
            sem_errors.append(f"{pred.after_id} 不是写后值对象")
    # All references must resolve before eligibility.
    refs = list(record.get("support_group_ids") or []) + list(record.get("counter_group_ids") or [])
    refs += list(record.get("witness_ids") or []) + list(record.get("closure_ids") or [])
    refs += list(record.get("gaps") or [])
    ref_errors: List[str] = []
    for cid in record.get("closure_ids") or []:
        cl = reg.closures.get(cid)
        if cl is None:
            ref_errors.append(f"闭合记录 {cid} 未登记")
            continue
        if subject_id not in (cl.get("subject_ids") or []) and (reg.subjects.get(subject_id, {}).get("kind") != "function" or
                                                               not any(str(x).startswith("fn:") for x in cl.get("subject_ids") or [])):
            if subject_id not in (cl.get("subject_ids") or []):
                ref_errors.append(f"闭合记录 {cid} 不覆盖主体 {subject_id}")
        for key, field_name in (("observation", "observation"), ("domain", "domain")):
            if cl.get(key) and cl.get(key) != record.get(field_name):
                ref_errors.append(f"闭合记录 {cid} {field_name} 不匹配")
        if cl.get("exits") and record.get("exit") not in cl["exits"]:
            ref_errors.append(f"闭合记录 {cid} 不覆盖出口 {record.get('exit')}")
    for wid in record.get("witness_ids") or []:
        w = reg.witnesses.get(wid)
        if w is None:
            ref_errors.append(f"见证 {wid} 未登记")
        elif w.get("subject_id") and w.get("subject_id") != subject_id:
            ref_errors.append(f"见证 {wid} 主体不匹配")
    for gid in record.get("gaps") or []:
        if gid not in reg.gaps and gid not in reg.objects:
            ref_errors.append(f"缺口 {gid} 未登记")
    support_items = []
    for sid in record.get("support_group_ids") or []:
        ok, errs, item = _support_check(reg, str(sid), role="support", record=record, pred=pred)
        if not ok:
            sem_errors.extend(errs)
        support_items.append((sid, item))
    counter_items = []
    for sid in record.get("counter_group_ids") or []:
        ok, errs, item = _support_check(reg, str(sid), role="counter", record=record, pred=pred)
        if not ok:
            sem_errors.extend(errs)
        counter_items.append((sid, item))
    # Decision/evidence coherence beyond schema (schema already enforces basic).
    if decision == "proved":
        if not support_items:
            sem_errors.append("proved 缺支持组")
        if counter_items:
            sem_errors.append("proved 不能带反证支持")
        elif record.get("counter_group_ids"):
            sem_errors.append("proved 的反证未登记")
        if record.get("quantifier") == "forall" and record.get("coverage") != "closed":
            sem_errors.append("全称 proved 需要 closed 覆盖")
        if record.get("quantifier") == "exists" and not record.get("witness_ids"):
            sem_errors.append("exists proved 缺见证")
        # Support group's own separator: every positive support must be active.
    if decision == "refuted":
        if not counter_items:
            sem_errors.append("refuted 缺有效反证组")
        if record.get("quantifier") == "forall" and not record.get("witness_ids"):
            sem_errors.append("全称 refuted 缺具体反例见证")
    if lifecycle != "active":
        sem_errors.append(f"生命周期 {lifecycle} 不得用于当前肯定证明")
    if decision == "conflict":
        sem_errors.append("冲突记录不得用于普通肯定投影")
    if decision == "unknown" and not (record.get("gaps") or []):
        sem_errors.append("unknown 缺缺口")
    if decision == "infeasible" and not (record.get("support_group_ids") or []):
        sem_errors.append("infeasible 缺前提不可行支持")
    ref_ok = not ref_errors
    sem_ok = not sem_errors
    roots: List[str] = []
    if role_supports := [item for sid, item in support_items if item]:
        roots = resolve_independent_roots(
            [dict(item, id=str(sid)) for sid, item in support_items if item],
            unavailable=set(record.get("counter_group_ids") or []))
        if decision == "proved" and not roots:
            sem_errors.append("没有可用的独立根支持")
            sem_ok = False
    eligible = (shape_ok and ref_ok and sem_ok and decision == "proved"
                and lifecycle == "active" and record.get("quantifier") in ("forall", "exists")
                and not record.get("counter_group_ids"))
    if decision == "refuted" and sem_ok and ref_ok and record.get("quantifier") == "forall":
        # A valid refutation is reportable as a counterexample, but is not a
        # positive proof for the requested universal proposition.
        eligible = False
    reasons_list: List[str] = []
    if not shape_ok:
        reasons_list.append("schema_invalid")
    if sem_errors:
        reasons_list.extend(sem_errors)
    if ref_errors:
        reasons_list.extend(ref_errors)
    if decision != "proved":
        reasons_list.append(f"decision_{decision}_not_positive_proof")
    if not eligible and not reasons_list:
        reasons_list.append("not_eligible")
    return AssertionAssessment(shape_ok, shape_ok, ref_ok, sem_ok, eligible, lifecycle,
                               decision, tuple(dict.fromkeys(reasons_list)),
                               tuple(shape_errors), tuple(sem_errors + ref_errors), tuple(roots))


def assertion_record_from_parts(*, record_id: str, run_id: str, subject_id: str,
                                scope: ProofScope, predicate: Any, observation: str,
                                domain: str, conversion_profile: str, exit_kind: str,
                                quantifier: str, decision: str, coverage: str,
                                support_group_ids: Sequence[str] = (),
                                counter_group_ids: Sequence[str] = (),
                                witness_ids: Sequence[str] = (), closure_ids: Sequence[str] = (),
                                gaps: Sequence[str] = (), lifecycle: str = "active") -> Dict[str, Any]:
    pred = predicate
    if not isinstance(pred, dict):
        if isinstance(pred, NormalReturnPredicate):
            pred = {"kind": pred.kind, "expr_id": pred.expr_id}
        elif isinstance(pred, ReturnScalePredicate):
            pred = {"kind": pred.kind, "input_slot": pred.input_slot, "factor": pred.factor,
                    "slot_map_id": pred.slot_map_id}
        elif isinstance(pred, StrictDecreasePredicate):
            pred = {"kind": pred.kind, "basis": pred.basis, "location_id": pred.location_id,
                    "before_id": pred.before_id, "after_id": pred.after_id}
        elif isinstance(pred, ExternalCallPredicate):
            pred = {"kind": pred.kind, "polarity": pred.polarity, "reach": pred.reach,
                    "boundary_id": pred.boundary_id}
        else:
            raise ProofTypeError("未知谓词对象")
    return {"schema": ASSERTION_SCHEMA_VERSION, "id": record_id, "run_id": run_id,
            "subject_id": subject_id,
            "scope": {"project": scope.project, "snapshot": scope.snapshot,
                      "build": scope.build, "entry": scope.entry, "context": scope.context,
                      "guard": scope.guard, "assumptions": scope.assumptions},
            "predicate": pred, "observation": observation, "domain": domain,
            "conversion_profile": conversion_profile, "exit": exit_kind,
            "quantifier": quantifier, "decision": decision, "coverage": coverage,
            "lifecycle": lifecycle, "support_group_ids": list(support_group_ids),
            "counter_group_ids": list(counter_group_ids), "witness_ids": list(witness_ids),
            "closure_ids": list(closure_ids), "gaps": list(gaps)}
