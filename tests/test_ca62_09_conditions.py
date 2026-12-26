"""CA62-09: scoped assumptions, structured conditions, cross-function substitution,
independent product collector and strict evidence audit."""
from __future__ import annotations

import copy
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from codeatlas import conditions as C
from codeatlas.condition_audit import validate_claim_conditions, validate_snapshot_conditions
from codeatlas.conditions import assumption_record, condition_entails, evaluate_condition, parse_condition_text
from codeatlas.pipeline import build_snapshot, validate_preprocess

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "tests/fixtures/ca62"
INPUTS09 = FIX / "inputs09.jsonl"
COLLECTOR = ROOT / "scripts/ca62_09_collector.py"


def _rows(path: Path = INPUTS09):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _group_sources():
    out = {}
    for row in _rows():
        g = row["id"].split("/")[0]
        out.setdefault(g, row["source"])
    return out


def _build(source: str, *, enabled: bool = True, path: str = "calc.py"):
    with tempfile.TemporaryDirectory(prefix="ca6209-test-") as td:
        root = Path(td)
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source, encoding="utf-8")
        return build_snapshot(root, mode="full", snapshot_id="ca6209", seq=1,
                              assertions_enabled=enabled)


def _claim(snapshot, entry: str, predicate: str, basis: str = "pre_store_value"):
    for claim in snapshot.get("claims") or []:
        scope = claim.get("scope") or {}
        if claim.get("predicate") == predicate and scope.get("entry") == entry \
                and scope.get("comparison_basis") == basis:
            return claim
    return None


def _refs(node, out=None):
    out = [] if out is None else out
    if isinstance(node, dict):
        if node.get("node") == "ref":
            out.append(node)
        for value in node.values():
            _refs(value, out)
    elif isinstance(node, list):
        for value in node:
            _refs(value, out)
    return out


class StructuredConditionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sources = _group_sources()
        cls.snaps = {g: _build(src) for g, src in cls.sources.items()}

    def test_preflight_groups_retain_complete_typed_conditions(self):
        self.assertEqual(set(self.sources), {
            "bare", "disjunction", "negative", "substitution", "conditional_assert",
            "shadow", "prefix", "other_binding", "negated_lhs", "reversed", "local_contract"})
        for group in ("bare", "disjunction", "negative", "substitution", "conditional_assert",
                      "prefix", "other_binding", "negated_lhs"):
            snap = self.snaps[group]
            self.assertEqual(validate_snapshot_conditions(snap), [], group)
            for pred, op in (("non_increasing", ">="), ("strict_decrease", ">")):
                claim = _claim(snap, "charge", pred)
                self.assertIsNotNone(claim, (group, pred))
                sc = claim["structured_condition"]
                self.assertEqual(sc["full"]["id"], C.condition_id(sc["full"]))
                reqs = sc["requirements"]
                self.assertEqual(len(reqs), 2)
                shown_dec = [r for r in reqs if r["kind"] == "decrement_lower_bound" or
                             r["kind"] == "decrement_strict_positive"]
                self.assertEqual(len(shown_dec), 1)
                dec = shown_dec[0]
                self.assertTrue(dec["shown"], (group, pred))
                self.assertEqual(dec["covered_by"], [], (group, pred))
                self.assertEqual(dec["condition"]["op"], op)
                side = dec["condition"]["left"]
                self.assertEqual(side["node"], "ref")
                self.assertEqual(side["binding"]["kind"], "param")
                self.assertEqual(side["binding"]["name"], "d")
                # The complete/displayed IR contains a typed parameter comparison.
                self.assertIn("参数 d", dec["condition"]["display"])
                # Legacy display values retain the complete required conditions for
                # unrecognized/disjunctive/negated/other-binding assumptions.
                self.assertTrue(any("d" in item for item in claim["scope"]["condition"]), group)
        # Substitution call-site contract is -d >= 0, not d >= 0.
        snap = self.snaps["substitution"]
        call_pre = [a for a in snap["condition_assumptions"] if a["source"] == "call_pre"]
        self.assertEqual(len(call_pre), 1)
        cond = call_pre[0]["condition"]
        self.assertEqual(call_pre[0]["raw"], "d >= 0")
        self.assertIn("-参数 d", cond["display"])
        self.assertEqual(cond["left"]["node"], "unary")
        self.assertEqual(cond["left"]["op"], "-")
        self.assertEqual(cond["left"]["arg"]["node"], "ref")
        self.assertEqual(cond["left"]["arg"]["binding"]["kind"], "param")
        self.assertEqual(cond["left"]["arg"]["binding"]["name"], "d")

    def test_shadow_binding_and_entry_exit_rebinding_are_typed(self):
        snap = self.snaps["shadow"]
        pre = _claim(snap, "charge", "non_increasing")
        sc = pre["structured_condition"]
        old, dec = sc["full"]["args"]
        self.assertEqual(old["left"]["binding"]["kind"], "field_read")
        self.assertEqual(old["left"]["binding"]["location"], "t:fuel")
        self.assertEqual(dec["left"]["binding"]["kind"], "param")
        self.assertEqual(dec["left"]["binding"]["name"], "旧值")
        self.assertNotEqual(old["left"]["binding"]["id"], dec["left"]["binding"]["id"])
        self.assertEqual(old["left"]["label"], "写前 fuel")
        self.assertEqual(dec["left"]["label"], "参数 旧值")
        self.assertEqual(pre["value"], "写前 fuel ≥ 0 且 参数 旧值 ≥ 0")
        self.assertNotIn("入口值 ≥ 0 且 入口值 ≥ 0", pre["value"])
        ee = _claim(snap, "charge", "entry_exit_non_increasing", basis="entry_exit")
        self.assertEqual(ee["value"], "入口值 ≥ 0 且 参数 旧值 ≥ 0")
        ee_old = ee["structured_condition"]["full"]["args"][0]["left"]["binding"]
        self.assertEqual(ee_old["kind"], "field_read")
        self.assertEqual(ee_old["read_version"], ee["scope"]["entry_read_version"])
        self.assertEqual(ee_old["read_seq"], ee["scope"]["entry_read_seq"])
        self.assertEqual(validate_snapshot_conditions(snap), [])

    def test_reversed_and_local_contract_omit_only_covered_premise_with_evidence(self):
        for group in ("reversed", "local_contract"):
            snap = self.snaps[group]
            noninc = _claim(snap, "charge", "non_increasing")
            sc = noninc["structured_condition"]
            self.assertNotIn("d ≥ 0", noninc["value"])
            self.assertIn("旧值 ≥ 0", noninc["value"])
            dec_req = next(r for r in sc["requirements"] if r["kind"] == "decrement_lower_bound")
            self.assertFalse(dec_req["shown"])
            self.assertTrue(dec_req["covered_by"])
            self.assertTrue(all(c["id"] for c in dec_req["covered_by"]))
            # Complete condition still contains every required atom.
            self.assertIn("参数 d ≥ 0", sc["full"]["display"])
            strict = _claim(snap, "charge", "strict_decrease")
            str_req = next(r for r in strict["structured_condition"]["requirements"]
                           if r["kind"] == "decrement_strict_positive")
            self.assertTrue(str_req["shown"])
            self.assertIn("参数 d > 0", strict["structured_condition"]["full"]["display"])
        # A disjunctive assumption does not cover d >= 0.
        disj = _claim(self.snaps["disjunction"], "charge", "non_increasing")
        dec_req = next(r for r in disj["structured_condition"]["requirements"]
                       if r["kind"] == "decrement_lower_bound")
        self.assertTrue(dec_req["shown"])
        self.assertEqual([], dec_req["covered_by"])

    def test_assert_paths_and_disabled_assertions(self):
        enabled = self.snaps["conditional_assert"]
        claim = _claim(enabled, "charge", "non_increasing")
        models = claim["structured_condition"]["path_models"]
        self.assertEqual(len(models), 2)
        sources = [sorted({a["source"] for a in m["path_assumptions"]}) for m in models]
        self.assertIn(["assert_guard", "if_guard"], sources)
        self.assertIn(["if_guard"], sources)
        disabled = _build(self.sources["conditional_assert"], enabled=False)
        dclaim = _claim(disabled, "charge", "non_increasing")
        dmodels = dclaim["structured_condition"]["path_models"]
        self.assertEqual(len(dmodels), 2)
        all_sources = {a["source"] for m in dmodels for a in m["path_assumptions"]}
        self.assertNotIn("assert_guard", all_sources)
        self.assertFalse(disabled["assertions_enabled"])
        self.assertEqual(validate_snapshot_conditions(disabled), [])

    def test_callback_and_cross_entry_evidence_are_isolated(self):
        head = ("from dataclasses import dataclass\n@dataclass\nclass Tank:\n    fuel: int\n\n")
        cb = _build(head + 'def charge(t: Tank, d: int, hook: "Rule") -> int:\n'
                    "    old = t.fuel\n    hook(d)\n    n = max(0, old - d)\n"
                    "    t.fuel = n\n    return n\n")
        caps = [c for c in cb["claims"] if c.get("predicate") in ("non_increasing", "strict_decrease")]
        self.assertTrue(caps)
        for c in caps:
            self.assertEqual(c["scope"]["comparison_basis"], "captured_read")
            self.assertEqual(c["coverage"], "partial")
            self.assertIn("读取时旧值", c["structured_condition"]["full"]["display"])
            self.assertEqual(validate_snapshot_conditions(cb), [])
        # Two entries with identical parameter names do not share assumptions/bindings.
        cross = _build(head + 'def charge_a(t: Tank, d: int) -> int:\n    """@pre d >= 0"""\n'
                       "    t.fuel = max(0, t.fuel - d)\n    return t.fuel\n\n"
                       "def charge_b(t: Tank, d: int) -> int:\n"
                       "    t.fuel = max(0, t.fuel - d)\n    return t.fuel\n")
        a = _claim(cross, "charge_a", "non_increasing")
        b = _claim(cross, "charge_b", "non_increasing")
        self.assertNotIn("d ≥ 0", a["value"])
        self.assertIn("d ≥ 0", b["value"])
        self.assertEqual(len(a["structured_condition"]["path_assumptions"]), 1)
        self.assertEqual(b["structured_condition"]["path_assumptions"], [])
        ba = a["structured_condition"]["full"]["args"][1]["left"]["binding"]
        bb = b["structured_condition"]["full"]["args"][1]["left"]["binding"]
        self.assertNotEqual(ba["id"], bb["id"])
        self.assertEqual(ba["function"], "charge_a")
        self.assertEqual(bb["function"], "charge_b")
        self.assertEqual(validate_snapshot_conditions(cross), [])

    def test_branch_paths_with_different_f02_conditions_are_withheld(self):
        head = "from dataclasses import dataclass\n@dataclass\nclass Tank:\n    fuel: int\n\n"
        mixed = _build(head + "def charge(t: Tank, d: int, a: bool) -> int:\n"
                       "    if a:\n        n = max(0, t.fuel - d)\n"
                       "    else:\n        n = max(0, t.fuel + 1)\n"
                       "    t.fuel = n\n    return n\n")
        self.assertIsNone(_claim(mixed, "charge", "non_increasing"))
        self.assertIsNone(_claim(mixed, "charge", "strict_decrease"))
        gap = [c for c in mixed["claims"] if c["predicate"] == "proof_gap"
               and (c.get("scope") or {}).get("entry") == "charge"]
        self.assertTrue(gap)
        self.assertEqual(gap[0]["strength"], "unknown")
        self.assertIn("branch", " ".join(gap[0].get("unknowns") or []).lower()
                      .replace("some_branch_path_lacks_f02", "branch"))
        self.assertTrue(any(o.get("f02_withheld") for o in mixed["operations"] if o["kind"] == "write"))
        self.assertFalse(any(o.get("f02") for o in mixed["operations"] if o["kind"] == "write"))
        # Uniform formulas on both paths keep one typed claim with both path models.
        uniform = _build(head + "def charge(t: Tank, d: int, a: bool) -> int:\n"
                         "    if a:\n        n = max(0, t.fuel - d)\n"
                         "    else:\n        n = max(0, t.fuel - d)\n"
                         "    t.fuel = n\n    return n\n")
        claim = _claim(uniform, "charge", "non_increasing")
        self.assertIsNotNone(claim)
        self.assertEqual(len(claim["structured_condition"]["path_models"]), 2)
        self.assertEqual(validate_snapshot_conditions(uniform), [])

    def test_parser_and_integer_bound_entailment(self):
        bind = {"schema": C.BINDING_SCHEMA, "kind": "param", "name": "d", "type": "int",
                "entry": "f", "function_id": "fn:a.py:f", "function": "f", "path": "a.py",
                "slot": 0, "call_instance": "entry"}
        bind["id"] = "binding:param:" + C._digest({k: v for k, v in bind.items() if k != "id"})[:20]

        def resolve(name):
            return C.term_ref(bind, "参数 " + name) if name == "d" else None

        def p(text):
            return parse_condition_text(text, resolve)

        d_ge = p("d >= 0")
        d_gt = p("d > 0")
        self.assertTrue(condition_entails(d_ge, d_ge))
        self.assertTrue(condition_entails(p("0 <= d"), d_ge))
        self.assertTrue(condition_entails(d_gt, d_ge))
        self.assertFalse(condition_entails(d_ge, d_gt))
        self.assertFalse(condition_entails(p("not (d >= 0)"), d_ge))
        self.assertFalse(condition_entails(p("-d >= 0"), d_ge))
        self.assertFalse(condition_entails(p("d >= 0 or d < -10"), d_ge))
        self.assertTrue(condition_entails(p("d >= 0 and d < 10"), d_ge))
        self.assertTrue(condition_entails(p("d >= 1"), d_gt))
        self.assertIsNone(p("unknown_fn(d) >= 0"))
        self.assertIsNone(p("d >= 0 if d else False"))
        self.assertIsNone(p("other >= 0"))
        # Evaluate with concrete binding values.
        lookup = lambda bid: 3
        self.assertTrue(evaluate_condition(p("d >= 0 and d < 10"), lookup))
        self.assertFalse(evaluate_condition(p("d > 3"), lookup))

    def test_validator_rejects_scope_minus_branch_and_entry_slot_mutations(self):
        shadow = self.snaps["shadow"]
        claim = copy.deepcopy(_claim(shadow, "charge", "non_increasing"))
        self.assertEqual(validate_claim_conditions(claim, shadow), [])
        # 1) scope/binding identity shuffled (with freshly recomputed binding id).
        bad = copy.deepcopy(claim)
        b = bad["structured_condition"]["full"]["args"][0]["left"]["binding"]
        b["entry"] = "other_entry"
        b["id"] = "binding:field:" + C._digest({k: v for k, v in b.items() if k != "id"})[:20]
        self.assertTrue(any("entry_scope" in e for e in validate_claim_conditions(bad, shadow)))
        # 2) replace -d >= 0 call contract with d >= 0: assumption content mismatch.
        subst = self.snaps["substitution"]
        sclaim = copy.deepcopy(_claim(subst, "charge", "non_increasing"))
        orig_assumptions = {a["id"]: a for a in subst["condition_assumptions"]}
        mutated_snap = copy.deepcopy(subst)
        call_pre = next(a for a in mutated_snap["condition_assumptions"] if a["source"] == "call_pre")
        call_pre["condition"] = C.annotate(C.compare(">=", C.term_ref(
            call_pre["condition"]["left"]["arg"]["binding"], "参数 d"), C.term_const(0)))
        self.assertTrue(validate_claim_conditions(sclaim, mutated_snap))
        # 3) drop one branch model from the conditional-assert claim.
        cond = copy.deepcopy(_claim(self.snaps["conditional_assert"], "charge", "non_increasing"))
        self.assertEqual(len(cond["structured_condition"]["path_models"]), 2)
        cond["structured_condition"]["path_models"] = cond["structured_condition"]["path_models"][:1]
        self.assertTrue(any("path_models" in e for e in validate_claim_conditions(cond, self.snaps["conditional_assert"])))
        # 4) replace the typed entry-read value with a parameter binding in entry_exit.
        ee = copy.deepcopy(_claim(shadow, "charge", "entry_exit_non_increasing", basis="entry_exit"))
        full = ee["structured_condition"]["full"]
        old_atom, dec_atom = full["args"]
        old_atom["left"] = copy.deepcopy(dec_atom["left"])
        self.assertTrue(validate_claim_conditions(ee, shadow))
        # Mutating an observed event/order list in a claim's path evidence is rejected too.
        ev = copy.deepcopy(cond)
        ev["structured_condition"]["path_models"][0]["guards"] = ["forged"]
        self.assertTrue(any("path_models" in e for e in validate_claim_conditions(ev, self.snaps["conditional_assert"])))


class CollectorFixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="ca6209-fixture-")
        base = Path(cls.tmp.name)
        cls.candidate = base / "observed09.jsonl"
        cls.evidence_path = base / "evidence09.json"
        proc = subprocess.run([sys.executable, "-B", str(COLLECTOR), "--input", str(INPUTS09),
                               "--output", str(cls.candidate), "--evidence", str(cls.evidence_path)],
                              cwd=str(ROOT), capture_output=True, text=True, timeout=120)
        if proc.returncode != 0:
            raise AssertionError("collector failed: " + proc.stderr[:500])
        cls.answers = _rows(cls.candidate)
        cls.evidence = json.loads(cls.evidence_path.read_text(encoding="utf-8"))

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_inputs09_candidate_contract_and_evidence_reopen(self):
        rows = _rows(INPUTS09)
        self.assertEqual(len(rows), 520)
        self.assertEqual([r["id"] for r in self.answers], [r["id"] for r in rows])
        for ans in self.answers:
            self.assertEqual(set(ans), {"id", "non_increasing", "strict_decrease"})
            self.assertIs(type(ans["non_increasing"]), bool)
            self.assertIs(type(ans["strict_decrease"]), bool)
        ev = self.evidence
        self.assertEqual(ev["schema"], "ca62-09-evidence-1")
        self.assertEqual(len(ev["groups"]), 11)
        self.assertEqual(len(ev["row_evaluations"]), 520)
        self.assertTrue(all(g["build_reopen_equal"] for g in ev["groups"].values()))
        self.assertTrue(all(g["search_stable"] for g in ev["groups"].values()))
        self.assertEqual(ev["inputs_sha256"], hashlib.sha256(INPUTS09.read_bytes()).hexdigest())
        # The independent validator accepts the clean evidence document.
        proc = subprocess.run([sys.executable, "-B", str(COLLECTOR), "--input", str(INPUTS09),
                               "--output", str(Path(self.tmp.name) / "unused.jsonl"),
                               "--validate-evidence", str(self.evidence_path)],
                              cwd=str(ROOT), capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_validator_rejects_evidence_mutations(self):
        from importlib.util import module_from_spec, spec_from_file_location
        spec = spec_from_file_location("ca6209_collector_mod", COLLECTOR)
        mod = module_from_spec(spec)
        spec.loader.exec_module(mod)
        base = copy.deepcopy(self.evidence)
        self.assertEqual(mod.validate_evidence_document(base, deep_source=False), [])

        def has_error(doc, needle):
            errs = mod.validate_evidence_document(doc, deep_source=True)
            return any(needle in e for e in errs), errs[:4]

        # 1) shuffle scope/binding entry
        d = copy.deepcopy(base)
        for g in d["groups"].values():
            for c in g["claims"]:
                if c["predicate"] == "non_increasing":
                    c["scope"]["entry"] = "charge_other"
                    break
            else:
                continue
            break
        ok, errs = has_error(d, "binding_entry_scope_mismatch")
        self.assertTrue(ok, errs)

        # 2) replace -d contract by d in assumption and claim path assumptions
        d = copy.deepcopy(base)
        target_id = None
        for gid, g in d["groups"].items():
            callpre = next((a for a in g["condition_assumptions"] if a["source"] == "call_pre"), None)
            if callpre is None:
                continue
            target_id = callpre["id"]
            param = callpre["condition"]["left"]["arg"]["binding"]
            repl = C.annotate(C.compare(">=", C.term_ref(param, "参数 d"), C.term_const(0)))
            callpre["condition"] = repl
            callpre["raw"] = "d >= 0"
            for c in g["claims"]:
                sc = c.get("structured_condition") or {}
                for a in sc.get("path_assumptions") or []:
                    if a.get("id") == target_id:
                        a["condition"] = copy.deepcopy(repl)
            break
        self.assertIsNotNone(target_id)
        ok, errs = has_error(d, "differ_from_source")
        self.assertTrue(ok, errs)

        # 3) drop a branch model
        d = copy.deepcopy(base)
        for g in d["groups"].values():
            for c in g["claims"]:
                sc = c.get("structured_condition") or {}
                if c["predicate"] == "non_increasing" and len(sc.get("path_models") or []) > 1:
                    sc["path_models"] = sc["path_models"][:1]
                    break
            else:
                continue
            break
        ok, errs = has_error(d, "path_models_mismatch_operation")
        self.assertTrue(ok, errs)

        # 4) entry value replaced by a parameter binding in an entry_exit claim
        d = copy.deepcopy(base)
        for g in d["groups"].values():
            for c in g["claims"]:
                if c["predicate"] == "entry_exit_non_increasing":
                    full = c["structured_condition"]["full"]
                    if len(full.get("args") or []) >= 2:
                        full["args"][0]["left"] = copy.deepcopy(full["args"][1]["left"])
                        break
            else:
                continue
            break
        ok, errs = has_error(d, "entry")
        self.assertTrue(ok or any("full_" in e for e in errs), errs)

        # 5) flip a recorded row value
        d = copy.deepcopy(base)
        detail = next(row for row in d["row_evaluations"]
                      if isinstance(row.get("predicates", {}).get("non_increasing"), dict)
                      and row["predicates"]["non_increasing"].get("value") is not None)
        detail["predicates"]["non_increasing"]["value"] = not detail["predicates"]["non_increasing"]["value"]
        ok, errs = has_error(d, "row_value_mismatch")
        self.assertTrue(ok, errs)

        # 6) revoke an entry assumption in source without rebuilding evidence:
        # source hash may be refreshed, but old claims/assumptions still differ
        # from a source-rooted reanalysis and must be rejected.
        d = copy.deepcopy(base)
        target = None
        for gid, g in d["groups"].items():
            src = g.get("source")
            if isinstance(src, str) and "@pre d >= 0" in src:
                new_src = src.replace('"""@pre d >= 0"""', '""')
                g["source"] = new_src
                g["source_sha256"] = hashlib.sha256(new_src.encode("utf-8")).hexdigest()
                target = gid
                break
        self.assertIsNotNone(target)
        ok, errs = has_error(d, "differ_from_source")
        self.assertTrue(ok, errs)


class CollectorBoundaryTests(unittest.TestCase):
    def test_contract_violation_assert_off_and_valid_rows(self):
        src = _group_sources()
        rows = [
            {"id": "contract-violated", "path": "calc.py", "source": src["local_contract"],
             "entry": "charge", "before": {"t.fuel": 10}, "params": {"d": -3, "a": False},
             "assertions_enabled": True},
            {"id": "assert-violated", "path": "calc.py", "source": src["conditional_assert"],
             "entry": "charge", "before": {"t.fuel": 10}, "params": {"d": -3, "a": True},
             "assertions_enabled": True},
            {"id": "assert-off", "path": "calc.py", "source": src["conditional_assert"],
             "entry": "charge", "before": {"t.fuel": 10}, "params": {"d": -3, "a": True},
             "assertions_enabled": False},
            {"id": "assert-false-branch", "path": "calc.py", "source": src["conditional_assert"],
             "entry": "charge", "before": {"t.fuel": 10}, "params": {"d": -3, "a": False},
             "assertions_enabled": True},
            {"id": "shadow-true", "path": "calc.py", "source": src["shadow"],
             "entry": "charge", "before": {"t.fuel": 10}, "params": {"旧值": 1, "a": False},
             "assertions_enabled": True},
            {"id": "shadow-false", "path": "calc.py", "source": src["shadow"],
             "entry": "charge", "before": {"t.fuel": 10}, "params": {"旧值": -5, "a": False},
             "assertions_enabled": True},
        ]
        with tempfile.TemporaryDirectory(prefix="ca6209-boundary-") as td:
            base = Path(td)
            inp = base / "in.jsonl"; out = base / "out.jsonl"; ev = base / "ev.json"
            inp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
            proc = subprocess.run([sys.executable, "-B", str(COLLECTOR), "--input", str(inp),
                                   "--output", str(out), "--evidence", str(ev)],
                                  cwd=str(ROOT), capture_output=True, text=True, timeout=120)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            got = {r["id"]: r for r in _rows(out)}
        self.assertEqual((got["contract-violated"]["non_increasing"],
                          got["contract-violated"]["strict_decrease"]), (None, None))
        self.assertEqual((got["assert-violated"]["non_increasing"],
                          got["assert-violated"]["strict_decrease"]), (None, None))
        self.assertEqual((got["assert-off"]["non_increasing"],
                          got["assert-off"]["strict_decrease"]), (False, False))
        self.assertEqual((got["assert-false-branch"]["non_increasing"],
                          got["assert-false-branch"]["strict_decrease"]), (False, False))
        self.assertEqual((got["shadow-true"]["non_increasing"],
                          got["shadow-true"]["strict_decrease"]), (True, True))
        self.assertEqual((got["shadow-false"]["non_increasing"],
                          got["shadow-false"]["strict_decrease"]), (False, False))


if __name__ == "__main__":
    unittest.main()
