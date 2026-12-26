"""v0.6.2 first-batch regressions: CA62-00..07 (M1 algebra, proof contract,
legacy isolation, independent acceptance controls). Self-contained fixtures."""
from __future__ import annotations

import copy
import itertools
import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path

from codeatlas import ANALYSIS_VERSION
from codeatlas import engine
from codeatlas.frontends import parse_source
from codeatlas.polynomial import (PolyLimits, compare_polynomials, evaluate_polynomial,
                                  is_zero_polynomial, polynomial_equivalent)
from codeatlas.proof_policy import (LEGACY_RULE_UNVERIFIED, isolate_snapshot_for_current_use,
                                    legacy_state, resolve_support_groups)
from codeatlas.proof_types import (ExternalCallPredicate, NormalReturnPredicate, ProofScope,
                                   ReturnScalePredicate, StrictDecreasePredicate,
                                   default_reference_registry, parse_predicate,
                                   proposition_from_record, resolve_independent_roots,
                                   validate_assertion, validate_assertion_shape,
                                   assertion_record_from_parts)
from codeatlas.v062_acceptance import (GATE_PROBE_NAMES, acceptance_record_errors,
                                       baseline_acceptance_fixture, mutate_acceptance_record,
                                       run_gate_probes, validate_frozen_suites,
                                       validate_result_collection)

NUM = engine.NUM


def V(name):
    return engine.Val(NUM, "param", name)


def B(op, a, b):
    return engine.Val(NUM, op, None, (a, b))


def U(a):
    return engine.Val(NUM, "unary", "-", (a,))


def N(c):
    return engine.lit(c)


class PolynomialEqualityTests(unittest.TestCase):
    def test_bound_atoms_domains_and_literals(self):
        x, y = V("x"), V("y")
        self.assertFalse(polynomial_equivalent(x, y, "int"))
        self.assertFalse(polynomial_equivalent(B("*", N(2), x), B("*", N(2), y), "int"))
        self.assertFalse(polynomial_equivalent(B("-", x, y), B("-", y, x), "int"))
        self.assertTrue(polynomial_equivalent(B("+", x, N(0)), x, "int"))
        self.assertTrue(polynomial_equivalent(B("+", x, x), B("*", x, N(2)), "int"))
        self.assertTrue(polynomial_equivalent(B("+", x, y), B("+", y, x), "u32"))
        self.assertTrue(polynomial_equivalent(B("*", x, B("+", y, N(1))),
                                              B("+", B("*", x, y), x), "u32"))
        self.assertTrue(polynomial_equivalent(B("+", x, U(x)), N(0), "int"))
        # u32 literal normalization precedes zero elimination; math-int 2^32 != 0.
        self.assertTrue(polynomial_equivalent(N(2 ** 32), N(0), "u32"))
        self.assertFalse(polynomial_equivalent(N(2 ** 32), N(0), "int"))
        self.assertTrue(is_zero_polynomial(N(2 ** 32), "u32"))
        self.assertFalse(is_zero_polynomial(N(2 ** 32), "int"))
        # (M-1)x + x = Mx = 0 only in u32.
        expr = B("+", B("*", N(2 ** 32 - 1), x), x)
        self.assertTrue(polynomial_equivalent(expr, N(0), "u32"))
        self.assertFalse(polynomial_equivalent(expr, N(0), "int"))
        out = compare_polynomials(x, x, "u64")
        self.assertEqual((out.status, out.reason), ("unknown", "unsupported_domain"))
        self.assertFalse(polynomial_equivalent(x, x, "u64"))
        self.assertEqual(polynomial_equivalent(x, x, "math_int"), False)  # whitelist is internal int/u32
        # Canonical domain mapping is reported separately from the evidence key.
        eq = compare_polynomials(x, x, "int")
        self.assertEqual((eq.status, eq.certificate["domain"], eq.certificate["internal_domain"]),
                         ("equal", "math_int", "int"))

    def test_certificate_witness_and_vanishing_field_polynomial(self):
        x, y = V("x"), V("y")
        diff = compare_polynomials(x, y, "int")
        self.assertEqual(diff.status, "different")
        self.assertEqual(diff.witness["bindings"], {"x": 0, "y": 1})
        self.assertEqual((diff.witness["left"], diff.witness["right"]), (0, 1))
        eq = compare_polynomials(x, x, "u32")
        self.assertEqual(eq.status, "equal")
        self.assertTrue(eq.certificate["same_term_table"])
        self.assertEqual(eq.certificate["difference_terms"], [])
        # 2^31*x*(x-1) vanishes for all u32 inputs, yet term table differs from 0.
        vanish = B("*", N(2 ** 31), B("*", x, B("-", x, N(1))))
        out = compare_polynomials(vanish, N(0), "u32")
        self.assertEqual(out.status, "unknown")
        self.assertEqual(out.reason, "normal_forms_differ")
        self.assertFalse(out.equal)
        self.assertNotEqual(out.certificate["difference_terms"], [])
        # Explicit concrete witness can always be recomputed from evaluator.
        w = compare_polynomials(B("-", x, y), B("-", y, x), "u32").witness
        self.assertIsNotNone(w)
        env = w["bindings"]
        self.assertNotEqual(evaluate_polynomial(B("-", x, y), "u32", env),
                            evaluate_polynomial(B("-", y, x), "u32", env))

    def test_depth_terms_product_degree_coefficient_and_display_budgets(self):
        x, a, b, c, d = V("x"), V("a"), V("b"), V("c"), V("d")
        # Depth: binary expression is depth 2; exact allowed, max=1 rejected.
        d2 = B("+", x, N(1))
        self.assertEqual(compare_polynomials(d2, N(3), "int", PolyLimits(max_depth=1), False).reason,
                         "depth_limit")
        self.assertNotEqual(compare_polynomials(d2, N(3), "int", PolyLimits(max_depth=2), False).reason,
                            "depth_limit")
        # Terms: a+b+c is exactly 3 terms.
        three = B("+", B("+", a, b), c)
        out3 = compare_polynomials(three, N(0), "int", PolyLimits(max_terms=3), False)
        self.assertEqual(out3.reason, "normal_forms_differ")
        self.assertEqual(out3.budget["max_terms"], 3)
        out2 = compare_polynomials(three, N(0), "int", PolyLimits(max_terms=2), False)
        self.assertEqual((out2.status, out2.reason), ("unknown", "terms_limit"))
        # Product pairs: (a+b)(c+d) is exactly 4 pairs.
        prod = B("*", B("+", a, b), B("+", c, d))
        ok4 = compare_polynomials(prod, N(0), "int", PolyLimits(max_product_pairs=4), False)
        self.assertEqual(ok4.budget["product_pairs"], 4)
        self.assertEqual(ok4.reason, "normal_forms_differ")
        bad3 = compare_polynomials(prod, N(0), "int", PolyLimits(max_product_pairs=3), False)
        self.assertEqual((bad3.status, bad3.reason), ("unknown", "product_limit"))
        self.assertEqual(bad3.budget["product_pairs"], 0)
        # Degree: x*x*x is degree 3.
        cube = B("*", B("*", x, x), x)
        self.assertEqual(compare_polynomials(cube, N(0), "int", PolyLimits(max_degree=2), False).reason,
                         "degree_limit")
        ok_deg = compare_polynomials(cube, N(0), "int", PolyLimits(max_degree=3), False)
        self.assertEqual((ok_deg.reason, ok_deg.budget["max_degree"]), ("normal_forms_differ", 3))
        # Coefficient bit length: 2^199 has bit length 200; normalized u32 fits.
        self.assertEqual(compare_polynomials(N(2 ** 199), N(0), "int",
                                               PolyLimits(max_coeff_bits=199), False).reason,
                         "coefficient_limit")
        self.assertEqual(compare_polynomials(N(2 ** 199), N(0), "int",
                                               PolyLimits(max_coeff_bits=200), False).reason,
                         "normal_forms_differ")
        self.assertEqual(compare_polynomials(N(2 ** 100000), N(0), "u32",
                                               PolyLimits(max_coeff_bits=8), False).status, "equal")
        # Display truncation must not participate in equality.
        wide_l = B("+", N(10 ** 100), x)
        wide_r = B("+", x, N(10 ** 100))
        wide = compare_polynomials(wide_l, wide_r, "int", PolyLimits(max_display_chars=24), False)
        self.assertEqual(wide.status, "equal")
        self.assertTrue(wide.display_truncated)
        self.assertLessEqual(len(wide.display), 24)

    def test_full_reference_grammar_6320_pairs_against_independent_table(self):
        # Build the fixed 80-term grammar from ch.26 §1.3 (no reference answer
        # reads; independent coefficient table computed by this test).
        atoms = ["x", "y", "0", "1", "2"]
        exprs = list(atoms)
        for l, r in itertools.product(atoms, repeat=2):
            for op in ("+", "-", "*"):
                exprs.append([l, op, r])
        self.assertEqual(len(exprs), 80)
        def _pv(e):
            if isinstance(e, list):
                return B(e[1], _pv(e[0]), _pv(e[2]))
            return V(e) if e in ("x", "y") else N(int(e))
        def canon(expr, domain):
            mod = 2 ** 32 if domain == "u32" else None
            def add(poly, m, c):
                v = poly.get(m, 0) + c
                if mod: v %= mod
                if v: poly[m] = v
                else: poly.pop(m, None)
            def ev(e):
                if isinstance(e, list):
                    l, op, r = e; A, Bv = ev(l), ev(r); out = {}
                    if op == "*":
                        for ma, ca in A.items():
                            for mb, cb in Bv.items(): add(out, tuple(sorted(ma + mb)), ca * cb)
                    else:
                        for m, c in A.items(): add(out, m, c)
                        for m, c in Bv.items(): add(out, m, c if op == "+" else -c)
                    return out
                if isinstance(e, str):
                    return {("x",) if e == "x" else ("y",): 1} if e in ("x", "y") else {(): int(e) % mod if mod else int(e)} if int(e) else {}
                v = int(e) % mod if mod else int(e)
                return {(): v} if v else {}
            return ev(expr)
        for dom in ("int", "u32"):
            match = false_equal = missed_equal = 0
            true_count = 0
            for i in range(80):
                for j in range(i + 1, 80):
                    el, er = exprs[i], exprs[j]
                    expected = canon(el, dom) == canon(er, dom)
                    got = polynomial_equivalent(_pv(el), _pv(er), dom)
                    if got == expected:
                        match += 1
                    elif got:
                        false_equal += 1
                    else:
                        missed_equal += 1
                    if expected:
                        true_count += 1
            self.assertEqual((match, false_equal, missed_equal), (3160, 0, 0), dom)
            self.assertEqual(true_count, 201, dom)

    def test_engine_branch_merge_tags_and_budget_gap(self):
        prog = parse_source("def pick(flag: bool, x: int, y: int) -> int:\n"
                            "    return x if flag else y\n\n"
                            "def twice(x: int) -> int:\n    return x + x\n\n"
                            "def bad(x: int) -> int:\n    return 2 * abs(x)\n\n"
                            "def negcase(x: int) -> int:\n    return -x + x\n", "calc.py")
        pick = engine.analyze_entry(prog, "pick")
        self.assertNotIn(pick["result"], ("x", "y", "(x + 0)"))
        self.assertNotIn("returns_input", pick["behavior_tags"])
        self.assertIn("returns_double", engine.analyze_entry(prog, "twice")["behavior_tags"])
        bad = engine.analyze_entry(prog, "bad")
        self.assertNotIn("returns_double", bad["behavior_tags"])
        self.assertTrue(polynomial_equivalent(B("+", V("x"), U(V("x"))), N(0), "int"))
        # Over-budget comparison preserves branch and records a concrete reason.
        deep = " + ".join(["x"] * 140)
        huge = parse_source("def huge(x: int) -> int:\n    return " + deep + "\n", "huge.py")
        res = engine.analyze_entry(huge, "huge")
        self.assertEqual(res["status"], "modeled")
        self.assertTrue(any(str(g.get("kind", "")).startswith("polynomial_") for g in res["proof_gaps"]),
                        res["proof_gaps"][:2])
        cert = engine.polynomial_certificate(N(2 ** 32), N(0), "u32")
        self.assertEqual((cert["status"], cert["domain"]), ("equal", "u32"))
        self.assertEqual(engine.verify_polynomial_witness(V("x"), V("y"), "int", {"x": 2, "y": 7}),
                         {"bindings": {"x": 2, "y": 7}, "left": 2, "right": 7})


class ProofContractTests(unittest.TestCase):
    def scope(self, project="demo", snapshot="K0", build="src", entry="fn:calc.py:scale",
              guard="guard:true", assumptions="env:int"):
        return ProofScope(project, snapshot, build, entry, "call:root", guard, assumptions)

    def test_four_predicate_types_and_layered_validation(self):
        reg = default_reference_registry()
        base_scope = self.scope()
        common = dict(run_id="run:K0", subject_id="fn:calc.py:scale", scope=base_scope,
                      observation="return", domain="math_int", conversion_profile="profile:py_int",
                      exit_kind="normal", quantifier="forall", decision="proved", coverage="closed")
        # Valid positive for each of the four predicates.
        scale = assertion_record_from_parts(record_id="a:scale", predicate=ReturnScalePredicate(0, 2, "map:x"),
                                            support_group_ids=["proof:double"], closure_ids=["closure:normal"], **common)
        self.assertTrue(validate_assertion(scale, reg).eligible_for_positive_proof)
        ret = assertion_record_from_parts(record_id="a:ret", predicate=NormalReturnPredicate("expr:2x"),
                                          support_group_ids=["proof:expr"], closure_ids=["closure:normal"], **common)
        self.assertTrue(validate_assertion(ret, reg).eligible_for_positive_proof)
        ext = assertion_record_from_parts(record_id="a:ext", predicate=ExternalCallPredicate("absent", "transitive", "boundary:project"),
                                          observation="calls", domain="events", exit_kind="all_executions",
                                          support_group_ids=["proof:no_call"], closure_ids=["closure:all"],
                                          run_id="run:K0", subject_id="fn:calc.py:scale", scope=base_scope,
                                          conversion_profile="profile:events", quantifier="forall",
                                          decision="proved", coverage="closed")
        self.assertTrue(validate_assertion(ext, reg).eligible_for_positive_proof)
        hist = assertion_record_from_parts(record_id="a:hist", predicate=StrictDecreasePredicate("captured_read", "loc:h", "read:10", "post:8"),
                                           observation="writes", domain="math_int", exit_kind="event",
                                           support_group_ids=["proof:historical"], closure_ids=["closure:guard"],
                                           run_id="run:F", subject_id="write:f:2",
                                           scope=self.scope(snapshot="F", entry="fn:f", guard="guard:10_1_2"),
                                           conversion_profile="profile:py_int", quantifier="forall",
                                           decision="proved", coverage="closed")
        self.assertTrue(validate_assertion(hist, reg).eligible_for_positive_proof)
        self.assertIsInstance(parse_predicate(scale["predicate"]), ReturnScalePredicate)
        # Shape: empty domain / unknown decision / wrong quantifier for absent call.
        missing_domain = copy.deepcopy(scale); missing_domain.pop("domain")
        self.assertFalse(validate_assertion(missing_domain, reg).schema_valid)
        bad_grade = copy.deepcopy(scale); bad_grade["decision"] = "not_verified"
        self.assertFalse(validate_assertion(bad_grade, reg).schema_valid)
        wrong_q = copy.deepcopy(ext); wrong_q["quantifier"] = "exists"
        self.assertFalse(validate_assertion(wrong_q, reg).schema_valid)
        wrong_exit = copy.deepcopy(hist)
        wrong_exit["predicate"]["basis"] = "entry_exit"  # observation/exit pair now wrong
        self.assertFalse(validate_assertion(wrong_exit, reg).schema_valid)
        # Semantic: foreign subject, wrong slot, expired rule, lifecycle, conflict.
        foreign = copy.deepcopy(scale); foreign["subject_id"] = "fn:other.py:x"
        af = validate_assertion(foreign, reg)
        self.assertTrue(af.schema_valid)
        self.assertFalse(af.eligible_for_positive_proof)
        self.assertFalse(af.semantics_ok)
        slot = copy.deepcopy(scale); slot["predicate"]["input_slot"] = 1
        self.assertFalse(validate_assertion(slot, reg).eligible_for_positive_proof)
        stale = dict(reg.current_rules); stale["rule:B06"] = "rules-v9"
        reg_stale = copy.deepcopy(reg); reg_stale.current_rules = stale
        self.assertFalse(validate_assertion(scale, reg_stale).eligible_for_positive_proof)
        self.assertTrue(any("过期" in r or "版本" in r for r in validate_assertion(scale, reg_stale).reasons))
        quarant = copy.deepcopy(scale); quarant["lifecycle"] = "quarantined"
        self.assertFalse(validate_assertion(quarant, reg).eligible_for_positive_proof)
        conflict = copy.deepcopy(scale); conflict["decision"] = "conflict"; conflict["counter_group_ids"] = ["counter:one"]
        self.assertFalse(validate_assertion(conflict, reg).eligible_for_positive_proof)
        self.assertTrue(validate_assertion_shape(scale) == [])
        # Wrong basis/evidence: historical captured_read proof cannot back pre_store_value.
        wrong_basis = copy.deepcopy(hist)
        wrong_basis["predicate"] = {"kind": "strict_decrease", "basis": "pre_store_value",
                                    "location_id": "loc:h", "before_id": "pre:1", "after_id": "post:8"}
        self.assertFalse(validate_assertion(wrong_basis, reg).eligible_for_positive_proof)
        key1 = proposition_from_record(scale); key2 = proposition_from_record(slot)
        self.assertNotEqual(key1.digest(), key2.digest())

    def test_independent_support_roots_and_two_group_survival(self):
        g1 = {"id": "g1", "root_ids": ["r1"], "lifecycle": "active"}
        g2 = {"id": "g2", "root_ids": ["r2"], "lifecycle": "active"}
        cyc = [{"id": "c1", "premise_ids": ["c2"], "root_ids": []},
               {"id": "c2", "premise_ids": ["c1"], "root_ids": []}]
        self.assertEqual(resolve_independent_roots([g1, g2]), ["r1", "r2"])
        one = resolve_support_groups([g1, g2], corrupted_or_removed=["r1"])
        self.assertTrue(one["eligible"])
        self.assertEqual(one["conclusion_groups"], ["g2"])
        self.assertEqual(one["roots"], ["r2"])
        none = resolve_support_groups([g1, g2], corrupted_or_removed=["r1", "r2"])
        self.assertFalse(none["eligible"])
        self.assertFalse(resolve_support_groups(cyc)["eligible"])
        expired = resolve_support_groups(
            [dict(g1, rule_id="rule:B06", rule_version="rules-v0.3")],
            expired_rules=["rule:B06"])
        self.assertFalse(expired["eligible"])
        self.assertEqual(expired["rejected"][0]["reasons"], ["expired_rule:rule:B06"])
        stale = resolve_support_groups(
            [dict(g1, rule_id="rule:B06", rule_version="rules-v0.3")],
            current_rules={"rule:B06": "rules-v9"})
        self.assertFalse(stale["eligible"])


class LegacyIsolationTests(unittest.TestCase):
    def make_old(self):
        return {
            "id": "snap_old", "seq": 1, "analysis_version": "ca-2026.12.13", "schema_version": 1,
            "files": [{"path": "a.py", "language": "python", "lines": 3,
                       "content": "def f(x: int) -> int:\n    return 0\n"}],
            "entities": [{"id": "fn:a.py:f", "kind": "function", "name": "f", "path": "a.py",
                          "language": "python", "status": "modeled", "result": "0",
                          "summary": "正常返回 0。", "behavior_tags": ["returns_zero", "returns_constant"],
                          "poly_signature": {"1": 0}, "domain": "int",
                          "span": {"start_line": 1, "start_col": 1, "end_line": 2, "end_col": 12}}],
            "operations": [], "relations": [
                {"id": "rel:equiv", "type": "EQUIV_FOR", "source": "fn:a.py:f",
                 "target": "fn:a.py:f", "certainty": "proved", "scope": {}}],
            "builds": [], "structure": {"families": [{
                "id": "family:value:int:x", "kind": "value_equivalence",
                "confidence": "proved", "members": [{"entity_id": "fn:a.py:f"}],
                "shared_summary": "旧数值等价"}]},
            "claims": [{"id": "c1", "subject": "fn:a.py:f", "subject_type": "function",
                        "predicate": "normal_return", "value": "0", "summary": "正常返回 0",
                        "strength": "proved", "coverage": "closed", "scope": {"entry": "f"},
                        "basis": "rule", "lifecycle": "active"}],
        }

    def test_readable_projection_quarantines_proof_and_keeps_raw_copy(self):
        old = self.make_old()
        before = json.dumps(old, sort_keys=True)
        state = legacy_state(old)
        self.assertTrue(state["applies"])
        view, state2 = isolate_snapshot_for_current_use(old)
        self.assertTrue(state2["applies"])
        self.assertEqual(json.dumps(old, sort_keys=True), before)
        self.assertEqual(view["legacy_isolation"]["schema"], "legacy-isolation-1")
        claim = view["claims"][0]
        self.assertEqual((claim["strength"], claim["lifecycle"], claim["proof_eligible"]),
                         ("unknown", "quarantined", False))
        self.assertTrue(claim[LEGACY_RULE_UNVERIFIED])
        self.assertEqual(claim["legacy_original_strength"], "proved")
        self.assertEqual(claim["value"], "0")  # historical value remains readable
        ent = view["entities"][0]
        self.assertIsNone(ent["result"]); self.assertIsNone(ent["poly_signature"])
        self.assertEqual(ent["legacy_original_result"], "0")
        self.assertEqual(ent["behavior_tags"], [])
        self.assertEqual(ent["legacy_original_behavior_tags"], ["returns_zero", "returns_constant"])
        self.assertEqual(ent["status"], "legacy_unverified")
        self.assertEqual(view["structure"]["families"][0]["confidence"], "quarantined")
        self.assertEqual(view["relations"][0]["certainty"], "quarantined")
        # A current-version snapshot with no proof graph/binding is fail-closed
        # under the R1 supplement: it is not accepted as current evidence.
        current = {"id": "snap_cur", "analysis_version": ANALYSIS_VERSION,
                   "source_hash": "sha-current", "proof_binding": {
                       "schema": "proof-binding-1", "analysis_version": ANALYSIS_VERSION,
                       "snapshot_id": "snap_cur", "input_digest": "sha-current"},
                   "claims": [{"id": "c", "strength": "proved"}], "entities": []}
        same, st = isolate_snapshot_for_current_use(current)
        self.assertIsNot(same, current); self.assertTrue(st["applies"])
        self.assertEqual(same["claims"][0]["strength"], "unknown")
        # A per-claim self mark inside a stale snapshot cannot re-enable proof;
        # current eligibility needs the whole snapshot's registered version AND
        # a matching proof-binding for its run/input digest.
        old2 = self.make_old()
        old2["claims"].append(dict(old["claims"][0], id="c2", legacy_rule_unverified=False,
                                   rule_version="rules-v0.3", independent_root=True,
                                   current_analysis=True, proof_eligible=True))
        view2, _ = isolate_snapshot_for_current_use(old2)
        by_id = {c["id"]: c for c in view2["claims"]}
        self.assertFalse(by_id["c2"]["proof_eligible"])
        self.assertTrue(by_id["c2"][LEGACY_RULE_UNVERIFIED])
        self.assertEqual(by_id["c2"]["strength"], "unknown")
        # Re-labelling only the top-level version (or a future version, or a
        # missing version on a full artifact) is still projected, not trusted.
        for relabel in ("ca-2026.12.14", "ca-2099.12.99", None):
            fake = self.make_old()
            if relabel is None:
                fake.pop("analysis_version")
                fake["preprocess"] = {"manifest": {"publish_state": "complete"}}
            else:
                fake["analysis_version"] = relabel
            vfake, stfake = isolate_snapshot_for_current_use(fake)
            self.assertTrue(stfake["applies"], relabel)
            self.assertEqual(vfake["claims"][0]["strength"], "unknown")
        # Projection is idempotent: historical values are not overwritten on
        # a second read and warning text is not duplicated.
        twice, _ = isolate_snapshot_for_current_use(view)
        self.assertEqual(twice["entities"][0]["legacy_original_result"], "0")
        self.assertEqual(twice["claims"][0]["legacy_original_strength"], "proved")
        self.assertEqual(twice["entities"][0]["summary"].count("[历史投影"), 1)

    def test_search_and_bootstrap_do_not_publish_legacy_proof(self):
        old = self.make_old()
        # Keep an untouched reference to prove search did not mutate the input.
        snapshot = copy.deepcopy(old)
        from codeatlas import search
        result = search.search_snapshot(snapshot, "哪些函数正常返回零", limit=20)
        self.assertEqual(snapshot, old)
        proved_groups = [g for g in result.get("groups") or [] if g.get("id") == "proved"]
        self.assertTrue(all(not g.get("results") for g in proved_groups))
        self.assertTrue(all(r.get("strength") != "proved" for r in result.get("results") or []))
        # Server bootstrap on a stored old copy exposes the isolation markers.
        from codeatlas.server import AppState
        with tempfile.TemporaryDirectory(prefix="v062-legacy-") as tmp:
            root = Path(tmp) / "proj"; root.mkdir()
            app = AppState(root, db_path=Path(tmp) / "db.sqlite3", seed=False)
            app.store.save_snapshot(old)
            boot = app.bootstrap()
            snap = boot["snapshot"]
            self.assertTrue(snap.get("legacy_rule_unverified"))
            self.assertEqual(snap["claims"][0]["strength"], "unknown")
            self.assertEqual(snap["structure"]["families"][0]["confidence"], "quarantined")
            # Raw stored snapshot stays intact for history/readback.
            raw = app.store.get_snapshot_raw("snap_old")
            self.assertEqual(raw["claims"][0]["strength"], "proved")


class AcceptanceHarnessTests(unittest.TestCase):
    def valid_manifest(self):
        suites = {}
        for name in ("baseline-unittest", "legacy-gate", "independent-identity",
                     "core-observation", "graph", "model", "math-reference"):
            suites[name] = {"count": 2, "ids": [name + ":a", name + ":b"],
                            "source": name + ".json", "source_sha256": "0" * 64}
        return {"suites": suites}

    def test_frozen_manifest_rejects_missing_group_duplicates_empty_controls(self):
        m = self.valid_manifest()
        self.assertEqual(validate_frozen_suites(m), [])
        m1 = self.valid_manifest(); m1["suites"].pop("model")
        self.assertIn("missing_suite:model", validate_frozen_suites(m1))
        m2 = self.valid_manifest(); m2["suites"]["graph"]["ids"] = ["x", "x"]
        self.assertIn("duplicate_id:graph", validate_frozen_suites(m2))
        m3 = self.valid_manifest(); m3["suites"]["graph"] = {"count": 0, "ids": [], "source": "x", "source_sha256": "y"}
        self.assertIn("empty_positive_control:graph", validate_frozen_suites(m3))
        m4 = self.valid_manifest()
        self.assertTrue(validate_frozen_suites(m4, required=("Q",)))

    def test_result_collection_rejects_missing_duplicate_wrong_status(self):
        exp = ["a", "b", "c"]
        recs = [{"id": "a", "status": "pass"}, {"id": "b", "status": "fail"}, {"id": "c", "status": "not_run"}]
        good = validate_result_collection("s", exp, recs, required_positive_ids=["a"])
        self.assertTrue(good["valid"]); self.assertEqual(good["counts"]["pass"], 1)
        missing = validate_result_collection("s", exp, recs[:2], required_positive_ids=["a"])
        self.assertFalse(missing["valid"]); self.assertIn("missing_ids:s:1", missing["errors"])
        dup = validate_result_collection("s", exp, recs + [recs[0]], required_positive_ids=["a"])
        self.assertFalse(dup["valid"]); self.assertTrue(any("duplicate_record_id" in e for e in dup["errors"]))
        wrong = copy.deepcopy(recs); wrong[0]["status"] = "maybe"
        bad = validate_result_collection("s", exp, wrong, required_positive_ids=["a"])
        self.assertFalse(bad["valid"]); self.assertTrue(any("wrong_status" in e for e in bad["errors"]))
        empty = validate_result_collection("s", [], [])
        self.assertFalse(empty["valid"])
        neg = copy.deepcopy(recs); neg[0]["status"] = "fail"
        self.assertFalse(validate_result_collection("s", exp, neg, required_positive_ids=["a"])["valid"])

    def test_twelve_gate_probes_green_fixture_and_specific_rejections(self):
        base = baseline_acceptance_fixture()
        self.assertEqual(acceptance_record_errors(base), [])
        probes = run_gate_probes()
        self.assertTrue(probes["pass"])
        self.assertEqual(probes["passed"], 12)
        self.assertEqual(len(probes["trials"]), 12)
        self.assertEqual({t["name"] for t in probes["trials"]}, set(GATE_PROBE_NAMES))
        for name in GATE_PROBE_NAMES:
            mutated = mutate_acceptance_record(base, name)
            errs = acceptance_record_errors(mutated)
            target = "probe:" + name
            self.assertTrue(any(e == target or e.startswith(target + ":") for e in errs),
                            (name, errs))
        # Explicit N_value both directions: correct 1/9 passes, wrong 9/9 fails.
        good = baseline_acceptance_fixture(); good["probe_rejected"] = {
            t["name"]: {"error_codes": t["error_codes"]} for t in probes["trials"]}
        self.assertEqual(acceptance_record_errors(good, require_probe_evidence=True), [])
        good["N_value"] = {"by_value": 9, "pointer": 9}
        self.assertTrue(any("C_by_value_wrong_to_correct" in e
                            for e in acceptance_record_errors(good, require_probe_evidence=True)))
        # Q02 wrong entity IDs, even with nonempty rows, is not shape-only pass.
        q = copy.deepcopy(good); q["q02"]["ids"] = ["fn:wrong"]
        self.assertIn("probe:Q02_wrong_ids_and_empty_rows", acceptance_record_errors(q, require_probe_evidence=True))


if __name__ == "__main__":
    unittest.main()
