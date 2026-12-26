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
    run_entries: Dict[str, Set[str]] = field(default_factory=dict)
    run_contexts: Dict[str, Set[str]] = field(default_factory=dict)
    run_guards: Dict[str, Set[str]] = field(default_factory=dict)
    run_assumptions: Dict[str, Set[str]] = field(default_factory=dict)
    allowed_profiles: Set[str] = field(default_factory=set)
    roots: Set[str] = field(default_factory=set)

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
                    expires_version: Optional[str] = None,
                    premise_ids: Optional[Sequence[str]] = None) -> None:
        if root_ids is None:
            roots_value = ["root:" + sid] if not premise_ids else []
        else:
            roots_value = list(root_ids)
        self.roots.update(str(x) for x in roots_value)
        self.support_groups[sid] = {
            "id": sid, "premise_ids": list(premise_ids or ()),
            "rule_id": rule_id, "rule_version": rule_version,
            "subject_ids": list(subject_ids), "predicate": dict(predicate),
            "domain": domain, "run_ids": list(run_ids or []),
            "lifecycle": lifecycle,
            "root_ids": roots_value,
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
    reg.run_entries.update({"run:K0": {"fn:calc.py:scale"}, "run:F": {"fn:f"}})
    reg.run_contexts.update({"run:K0": {"call:root"}, "run:F": {"call:root"}})
    reg.run_guards.update({"run:K0": {"guard:true"}, "run:F": {"guard:10_1_2"}})
    reg.run_assumptions.update({"run:K0": {"env:int"}, "run:F": {"env:int"}})
    reg.allowed_profiles.update({"profile:py_int", "profile:events"})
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
    rule_id = str(item.get("rule_id") or "rule:unknown")
    current = reg.current_rules.get(rule_id)
    if current is None:
        reasons.append(f"{rule_id} 未登记规则版本")
    elif item.get("rule_version") != current:
        reasons.append(f"{rule_id} 版本过期：{item.get('rule_version')} != {current}")
    if item.get("expires_version") and item.get("expires_version") == item.get("rule_version"):
        reasons.append(f"{rule_id} 支持组已过期")
    # Direct roots must be registered and currently available.
    for root in item.get("root_ids") or []:
        if reg.roots and str(root) not in reg.roots:
            reasons.append(f"{sid} 使用了未登记根 {root}")
    subject = record.get("subject_id")
    if item.get("subject_ids") and subject not in item["subject_ids"]:
        reasons.append(f"{sid} 不支持主体 {subject}")
    if item.get("domain") and item.get("domain") != record.get("domain"):
        reasons.append(f"{sid} 域不匹配")
    scope = record.get("scope") or {}
    run_id = str(record.get("run_id") or "")
    if item.get("run_ids") and run_id not in item["run_ids"]:
        reasons.append(f"{sid} 不属于本次运行 {run_id}")
    for rid in item.get("run_ids") or []:
        if rid not in reg.active_run_ids:
            reasons.append(f"{sid} 引用的运行 {rid} 不活跃")
        elif reg.run_lifecycle.get(rid, "active") != "active":
            reasons.append(f"{sid} 运行 {rid} 生命周期异常")
        elif reg.run_scopes.get(rid) != {"project": scope.get("project"),
                                          "snapshot": scope.get("snapshot"),
                                          "build": scope.get("build")}:
            reasons.append(f"{sid} 运行作用域不匹配：{rid}")
    spred = item.get("predicate") or {}
    if role == "support":
        if spred.get("kind") != pred.kind:
            reasons.append(f"{sid} 谓词种类不支持 {pred.kind}")
        else:
            # The requested proposition's complete predicate parameters must
            # match the support group; sharing a kind alone is insufficient.
            if pred.kind == "return_scale":
                if spred.get("input_slot") != pred.input_slot:
                    reasons.append(f"{sid} 不支持输入槽 {pred.input_slot}")
                if spred.get("factor") != pred.factor:
                    reasons.append(f"{sid} 倍率不匹配")
                if spred.get("slot_map_id") != pred.slot_map_id:
                    reasons.append(f"{sid} 槽映射不匹配")
            elif pred.kind == "normal_return":
                if spred.get("expr_id") != pred.expr_id:
                    reasons.append(f"{sid} 表达式引用不匹配")
            elif pred.kind == "strict_decrease":
                for key in ("basis", "location_id", "before_id", "after_id"):
                    if spred.get(key) != getattr(pred, key) or (item.get(key) and item.get(key) != getattr(pred, key)):
                        reasons.append(f"{sid} {key} 不匹配")
            elif pred.kind == "external_call":
                for key in ("polarity", "reach", "boundary_id"):
                    if spred.get(key) != getattr(pred, key):
                        reasons.append(f"{sid} {key} 不匹配")
                if item.get("boundary_id") and item.get("boundary_id") != pred.boundary_id:
                    reasons.append(f"{sid} 边界不匹配")
            if item.get("observation") and item.get("observation") != record.get("observation"):
                reasons.append(f"{sid} 观察项 {item.get('observation')} != 记录 {record.get('observation')}")
            if item.get("exit") and item.get("exit") != record.get("exit"):
                reasons.append(f"{sid} 出口 {item.get('exit')} != 记录 {record.get('exit')}")
        # Named premises must resolve through rooted closure (checked globally
        # in validate_assertion); direct REQUIRES roles are kept visible here.
        if item.get("premise_ids"):
            try:
                from .proof_dependency import settle_support_groups
                all_groups = list(reg.support_groups.values()) + list(reg.counter_groups.values())
                closure = settle_support_groups(all_groups, current_rules=reg.current_rules)
                if sid not in set(closure.get("conclusion_groups") or []):
                    reasons.append(f"{sid} 必要前提未闭合：{list(item.get('premise_ids'))}")
            except Exception as error:
                reasons.append(f"{sid} 前提检查异常：{error}")
    return not reasons, reasons, item

def resolve_independent_roots(support_groups: Iterable[Dict[str, Any]],
                              unavailable: Optional[Set[str]] = None) -> List[str]:
    """Delegate to the single rooted-closure kernel (ch.27 §3.3)."""
    from .proof_dependency import settle_support_groups
    result = settle_support_groups(list(support_groups), corrupted_or_removed=unavailable)
    return list(result["roots"])

def validate_assertion(record: Any, registry: Optional[ProofRegistry] = None) -> AssertionAssessment:
    """Validate shape, references and semantics in three distinct layers.

    A registry must be passed explicitly by production/acceptance callers; the
    built-in sample registry is never used implicitly.
    """
    shape_errors = validate_assertion_shape(record)
    if not isinstance(record, dict):
        return AssertionAssessment(False, False, False, False, False, "invalid", "unknown",
                                   shape_errors=tuple(shape_errors))
    shape_ok = not shape_errors
    lifecycle = str(record.get("lifecycle") or "")
    decision = str(record.get("decision") or "")
    if registry is None:
        return AssertionAssessment(shape_ok, shape_ok, False, False, False, lifecycle, decision,
                                   reasons=("explicit_registry_required",),
                                   shape_errors=tuple(shape_errors))
    if not shape_ok:
        return AssertionAssessment(False, False, False, False, False, lifecycle, decision,
                                   reasons=("schema_invalid",), shape_errors=tuple(shape_errors))
    reg = registry
    reasons: List[str] = []
    sem_errors: List[str] = []
    ref_errors: List[str] = []
    pred = parse_predicate(record["predicate"])
    scope = record.get("scope") or {}
    run_id = str(record.get("run_id") or "")
    subject_id = str(record.get("subject_id") or "")
    # Layer 2a: run/scope/registry identity.
    if run_id not in reg.active_run_ids:
        sem_errors.append(f"run {run_id} 未登记/不活跃")
    elif reg.run_lifecycle.get(run_id, "active") != "active":
        sem_errors.append(f"run {run_id} 生命周期非活跃")
    else:
        expected_scope = {"project": scope.get("project"), "snapshot": scope.get("snapshot"),
                          "build": scope.get("build")}
        if reg.run_scopes.get(run_id) != expected_scope:
            sem_errors.append("record 作用域与声明运行不一致")
        if reg.run_entries.get(run_id) and scope.get("entry") not in reg.run_entries[run_id]:
            sem_errors.append(f"入口 {scope.get('entry')} 未在本运行登记")
        if reg.run_contexts.get(run_id) and scope.get("context") not in reg.run_contexts[run_id]:
            sem_errors.append(f"上下文 {scope.get('context')} 未在本运行登记")
        if reg.run_guards.get(run_id) and scope.get("guard") not in reg.run_guards[run_id]:
            sem_errors.append(f"条件 {scope.get('guard')} 未在本运行登记")
        if reg.run_assumptions.get(run_id) and scope.get("assumptions") not in reg.run_assumptions[run_id]:
            sem_errors.append(f"假设环境 {scope.get('assumptions')} 未在本运行登记")
    profile = str(record.get("conversion_profile") or "")
    if reg.allowed_profiles and profile not in reg.allowed_profiles:
        sem_errors.append(f"转换档 {profile} 未登记")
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
            else:
                target_slot = smap.get(pred.input_slot)
                if target_slot not in (subject.get("slots") or []):
                    sem_errors.append(f"槽映射目标 {target_slot} 不是主体有效槽")
                if target_slot != pred.input_slot:
                    sem_errors.append(f"槽映射目标 {target_slot} 与请求输入槽 {pred.input_slot} 不一致")
        if pred.kind == "strict_decrease":
            if subject.get("write_location") and subject.get("write_location") != pred.location_id:
                sem_errors.append(f"主体写入位置与 {pred.location_id} 不一致")
    # Layer 2b: typed objects/owners.
    if pred.kind == "normal_return":
        obj = reg.objects.get(pred.expr_id)
        if obj is None:
            sem_errors.append(f"未登记返回表达式 {pred.expr_id}")
        else:
            if obj.get("kind") != "expression":
                sem_errors.append(f"{pred.expr_id} 不是表达式对象")
            if obj.get("subject_id") and obj.get("subject_id") != subject_id:
                sem_errors.append(f"{pred.expr_id} 不属于主体 {subject_id}")
    elif pred.kind == "external_call":
        obj = reg.objects.get(pred.boundary_id)
        if obj is None:
            sem_errors.append(f"未登记外部边界 {pred.boundary_id}")
        else:
            if obj.get("kind") != "boundary":
                sem_errors.append(f"{pred.boundary_id} 不是边界对象")
            if obj.get("scope") == "project" and "project" in obj and obj.get("project") != scope.get("project"):
                sem_errors.append(f"{pred.boundary_id} 边界不属于当前项目")
    elif pred.kind == "strict_decrease":
        loc = reg.objects.get(pred.location_id)
        before = reg.objects.get(pred.before_id)
        after = reg.objects.get(pred.after_id)
        if loc is None:
            sem_errors.append(f"未登记时序位置 {pred.location_id}")
        else:
            if loc.get("kind") != "location":
                sem_errors.append(f"{pred.location_id} 不是位置对象")
            if loc.get("subject_id") and loc.get("subject_id") != subject_id:
                sem_errors.append(f"{pred.location_id} 不属于主体 {subject_id}")
        if before is None:
            sem_errors.append(f"未登记时序对象 {pred.before_id}")
        else:
            expected = {"captured_read": ("read", "captured_read"),
                        "pre_store_value": ("value", "pre_store_value"),
                        "entry_exit": ("value", "entry_exit")}[pred.basis]
            if before.get("kind") != expected[0] or before.get("basis") != expected[1]:
                sem_errors.append(f"{pred.before_id} 不是 {pred.basis} 基准对象")
            if before.get("subject_id") != subject_id:
                sem_errors.append(f"{pred.before_id} 不属于主体 {subject_id}")
        if after is None:
            sem_errors.append(f"未登记时序对象 {pred.after_id}")
        else:
            if after.get("kind") != "write":
                sem_errors.append(f"{pred.after_id} 不是写后值对象")
            if after.get("subject_id") != subject_id:
                sem_errors.append(f"{pred.after_id} 不属于主体 {subject_id}")
    # Layer 2c: closure records must cover exactly this subject/observation/domain/exit.
    for cid in record.get("closure_ids") or []:
        cl = reg.closures.get(str(cid))
        if cl is None:
            ref_errors.append(f"闭合记录 {cid} 未登记")
            continue
        if subject_id not in (cl.get("subject_ids") or []):
            ref_errors.append(f"闭合记录 {cid} 不覆盖主体 {subject_id}")
        if cl.get("observation") and cl.get("observation") != record.get("observation"):
            ref_errors.append(f"闭合记录 {cid} observation 不匹配")
        if cl.get("domain") and cl.get("domain") != record.get("domain"):
            ref_errors.append(f"闭合记录 {cid} domain 不匹配")
        if cl.get("exits") and record.get("exit") not in cl["exits"]:
            ref_errors.append(f"闭合记录 {cid} 不覆盖出口 {record.get('exit')}")
    if decision == "proved" and not record.get("closure_ids"):
        sem_errors.append("proved 缺闭合记录")
    # Layer 2d: witnesses.
    positive_witness = False
    for wid in record.get("witness_ids") or []:
        w = reg.witnesses.get(str(wid))
        if w is None:
            ref_errors.append(f"见证 {wid} 未登记")
            continue
        if w.get("lifecycle", "active") != "active":
            sem_errors.append(f"见证 {wid} 生命周期非活跃")
        if w.get("subject_id") and w.get("subject_id") != subject_id:
            sem_errors.append(f"见证 {wid} 主体不匹配")
        wp = w.get("predicate") or {}
        if wp:
            if wp.get("kind") and wp.get("kind") != pred.kind:
                sem_errors.append(f"见证 {wid} 谓词种类不匹配")
            for key, value in wp.items():
                if key != "kind" and key in record["predicate"] and record["predicate"].get(key) != value:
                    sem_errors.append(f"见证 {wid} {key} 不匹配")
                elif key != "kind" and key not in record["predicate"]:
                    sem_errors.append(f"见证 {wid} 携带未请求参数 {key}")
        if w.get("kind") != "counterexample":
            positive_witness = True
    # Layer 2e: support / counter groups (predicate roles, runs, roots, premises).
    support_items = []
    for sid in record.get("support_group_ids") or []:
        ok, errs, item = _support_check(reg, str(sid), role="support", record=record, pred=pred)
        if not ok:
            sem_errors.extend(errs)
        support_items.append((str(sid), item))
    counter_items = []
    for sid in record.get("counter_group_ids") or []:
        ok, errs, item = _support_check(reg, str(sid), role="counter", record=record, pred=pred)
        if not ok:
            sem_errors.extend(errs)
        counter_items.append((str(sid), item))
    for gid in record.get("gaps") or []:
        if gid not in reg.gaps and gid not in reg.objects:
            ref_errors.append(f"缺口 {gid} 未登记")
    # Layer 3: decision semantics.
    if decision == "proved":
        if not support_items:
            sem_errors.append("proved 缺支持组")
        if counter_items or record.get("counter_group_ids"):
            sem_errors.append("proved 不能带反证")
        if record.get("quantifier") == "forall" and record.get("coverage") != "closed":
            sem_errors.append("全称 proved 需要 closed 覆盖")
        if record.get("quantifier") == "exists":
            if not record.get("witness_ids"):
                sem_errors.append("exists proved 缺见证")
            elif not positive_witness:
                sem_errors.append("exists proved 的见证是反例/非正向见证")
        if record.get("witness_ids") and not positive_witness and record.get("quantifier") == "forall":
            sem_errors.append("全称 proved 不能只附反例见证")
    elif decision == "refuted":
        if not counter_items:
            sem_errors.append("refuted 缺有效反证组")
        if record.get("quantifier") == "forall" and not record.get("witness_ids"):
            sem_errors.append("全称 refuted 缺具体反例见证")
        if record.get("witness_ids") and not any(
                (reg.witnesses.get(str(w)) or {}).get("kind") == "counterexample"
                for w in record.get("witness_ids") or []):
            sem_errors.append("refuted 见证不是反例")
    elif decision == "unknown":
        if not (record.get("gaps") or []):
            sem_errors.append("unknown 缺缺口")
    elif decision == "conflict":
        if not support_items or not counter_items:
            sem_errors.append("conflict 需要双向理由")
        sem_errors.append("冲突记录不得用于普通肯定投影")
    elif decision == "infeasible":
        if not (record.get("support_group_ids") or []):
            sem_errors.append("infeasible 缺前提不可行支持")
    if lifecycle != "active":
        sem_errors.append(f"生命周期 {lifecycle} 不得用于当前肯定证明")
    ref_ok = not ref_errors
    sem_ok = not sem_errors
    roots: List[str] = []
    if support_items:
        from .proof_dependency import settle_support_groups
        by_id = {str(sid): item for sid, item in support_items if item}
        # Only groups relevant to this assertion: use registry root closure.
        all_groups = list(reg.support_groups.values()) + list(reg.counter_groups.values())
        closure = settle_support_groups(all_groups, current_rules=reg.current_rules)
        usable = set(closure.get("conclusion_groups") or [])
        for sid, _item in support_items:
            if sid not in usable:
                sem_errors.append(f"支持组 {sid} 未通过独立根/前提闭包")
        used_groups = [g for g in all_groups if str(g.get("id")) in usable and str(g.get("id")) in record.get("support_group_ids", [])]
        roots = sorted({str(r) for g in used_groups for r in (g.get("root_ids") or [])})
        if decision == "proved" and not roots:
            sem_errors.append("没有可用的独立根支持")
        sem_ok = not sem_errors
    eligible = (shape_ok and ref_ok and sem_ok and decision == "proved"
                and lifecycle == "active" and record.get("quantifier") in ("forall", "exists")
                and not record.get("counter_group_ids"))
    reasons_list: List[str] = []
    if not shape_ok:
        reasons_list.append("schema_invalid")
    if not ref_ok:
        reasons_list.extend(ref_errors)
    if not sem_ok:
        reasons_list.extend(sem_errors)
    if decision != "proved":
        reasons_list.append(f"decision_{decision}_not_positive_proof")
    if not eligible and not reasons_list:
        reasons_list.append("not_eligible")
    return AssertionAssessment(shape_ok, shape_ok, ref_ok, sem_ok, eligible, lifecycle,
                               decision, tuple(dict.fromkeys(reasons_list)),
                               tuple(shape_errors), tuple(dict.fromkeys(sem_errors + ref_errors)),
                               tuple(roots))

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
