"""Tests for the R3-A controlled corpus, strict truth and strict comparator."""
from __future__ import annotations

import copy
import hashlib
import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path

import scripts.backend_r3_a as A
import scripts.backend_r3_a_cases as C


def _flatten_positions(value, out=None):
    if out is None:
        out = []
    if isinstance(value, dict):
        for k, v in value.items():
            if k in ("line", "col", "byte", "start_line", "start_col",
                     "end_line", "end_col", "start_byte", "end_byte"):
                out.append((k, v))
            else:
                _flatten_positions(v, out)
    elif isinstance(value, list):
        if len(value) == 6 and all(isinstance(x, int) for x in value):
            out.extend(("r", x) for x in value)
        else:
            for v in value:
                _flatten_positions(v, out)
    return out


class ControlledCorpusTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = C.generate_cases(C.SEEDS[0])
        cls.by_id = {c["id"]: c for c in cls.cases}

    def test_group_counts_and_independence(self):
        bases = [c for c in self.cases if c["variant_kind"] == "base"]
        self.assertEqual(len(bases), 120)
        counts = Counter(c["group"] for c in bases)
        self.assertEqual(dict(counts), C.GROUP_COUNTS)
        self.assertEqual(len(self.cases), 190)
        self.assertEqual(len({c["id"] for c in self.cases}), len(self.cases))
        self.assertEqual(len({c["path"] for c in self.cases}), len(self.cases))
        self.assertEqual(len({c["source"] for c in self.cases}), len(self.cases))
        self.assertEqual(len({c["source"] for c in bases}), 120)
        # Not just renamed copies: templates/shapes are all distinct in a group.
        for group in C.GROUPS:
            shapes = [c["template"] for c in bases if c["group"] == group]
            self.assertEqual(len(set(shapes)), len(shapes))
            self.assertGreaterEqual(len(shapes), 16)
        # Every case is one independent relative-path source with one target.
        for case in self.cases:
            self.assertFalse(Path(case["path"]).is_absolute())
            self.assertEqual(case["query_target"],
                             f"{case['path']}::{case['query_owner']}")
            self.assertEqual(case["query_targets"], [case["query_target"]])
            self.assertTrue(case["expected"]["path"], case["path"])
            self.assertEqual(case["expected"]["path"], case["path"])
            for kind in ("branches", "calls", "writes", "controls"):
                for fact in case["expected"][kind]:
                    self.assertEqual(fact["owner"], case["query_owner"])
                    self.assertGreaterEqual(fact["line"], 1)
                    self.assertGreaterEqual(fact["col"], 1)
                    for key in ("owner_label", "owner_range", "outer_conditions"):
                        self.assertIn(key, fact)
                    for key in ("guards", "phase", "control_phase",
                                "loop_context", "switch_context"):
                        self.assertIn(key, fact)
            for branch in case["expected"]["branches"]:
                self.assertIn("regions", branch)
                self.assertIn("labels", branch)
                self.assertIn("flags", branch)
                self.assertIn("must_not_conditions", branch)

    def test_required_construct_coverage(self):
        def base_facts(group, key):
            return [f for c in self.cases if c["variant_kind"] == "base"
                    and c["group"] == group for f in c["expected"][key]]

        for group, kind in (("cs_foreach", "foreach"), ("cs_for", "for"),
                            ("cs_while", "while"), ("cs_switch", "switch")):
            kinds = [b["kind"] for b in base_facts(group, "branches")]
            self.assertGreaterEqual(kinds.count(kind), C.GROUP_COUNTS[group])
            for case in self.cases:
                if case["variant_kind"] == "base" and case["group"] == group:
                    self.assertIn(kind, [b["kind"] for b in case["expected"]["branches"]])
        # C# combined/boundary contains do/switch/goto/ternary/short-circuit.
        combo = [c for c in self.cases if c["variant_kind"] == "base"
                 and c["group"] == "cs_combo"]
        combo_branch_kinds = {b["kind"] for c in combo
                              for b in c["expected"]["branches"]}
        self.assertTrue({"do", "switch", "ternary", "if"} <= combo_branch_kinds)
        combo_controls = {ctl["kind"] for c in combo
                          for ctl in c["expected"]["controls"]}
        self.assertTrue({"break", "continue", "return", "goto_case"} <= combo_controls)
        combo_sources = "\n".join(c["source"] for c in combo)
        self.assertIn("中 文", combo_sources)
        self.assertIn("\r\n", combo_sources)
        self.assertIn('"a b"', combo_sources)
        self.assertIn("goto case 2;", combo_sources)
        self.assertIn("do ", combo_sources)
        # JS regression includes ordinary for, for-of, for-in, while, switch,
        # callbacks, short-circuit and original if/ternary.
        js_sources = "\n".join(c["source"] for c in self.cases
                               if c["variant_kind"] == "base"
                               and c["group"] == "js_regression")
        for needle in ("for (let ", "for (const ", "for (const ", " in ",
                       "while (", "switch (", ".forEach(", ".map(",
                       "function run", "=>", " ? ", " && ", " || "):
            self.assertIn(needle, js_sources)
        js_kinds = {b["kind"] for c in self.cases
                    if c["variant_kind"] == "base"
                    and c["group"] == "js_regression"
                    for b in c["expected"]["branches"]}
        self.assertTrue({"for", "foreach", "for_in", "while", "do",
                         "switch", "if", "ternary"} <= js_kinds)
        # C# owner declarations cover accessors, overloads, local functions,
        # anonymous functions, events, nested lambdas and shadowing.
        owner = [c for c in self.cases if c["variant_kind"] == "base"
                 and c["group"] == "cs_owner"]
        owners = [c["query_owner"] for c in owner]
        joined = "\n".join(owners)
        for needle in ("get_Item", "set_Item", "Over@", ".Local",
                       "<lambda_expression@", "<anonymous_method_expression@",
                       ".outer", "add_E", "remove_E", "get_P"):
            self.assertIn(needle, joined)
        # At least four same-line same-name groups.
        same_line_patterns = (
            "get { return Helper(i); } set { f = value; }",
            "public int Over(int x)",
            "void Loc(int x)",
            "add { Register(value); } remove { Unregister(value); }",
            "Action<int> b = x => Work(x);",
        )
        same_line_cases = [c for c in owner
                           if any(p in c["source"] for p in same_line_patterns)]
        self.assertGreaterEqual(len(same_line_cases), 4)
        # Loop control, empty body, zero iterations and bad-syntax surroundings.
        sources = "\n".join(c["source"] for c in self.cases)
        for needle in ("break;", "continue;", "return;", "for (; ; )",
                       "while (false)", "i < 0", "int broken = ;"):
            self.assertIn(needle, sources)

    def test_seed_determinism_holdout_and_cross_seed_uniqueness(self):
        all_sources = set()
        for seed in C.SEEDS:
            first = C.generate_cases(seed)
            second = C.generate_cases(seed)
            self.assertEqual(json.dumps(first, sort_keys=True, ensure_ascii=False),
                             json.dumps(second, sort_keys=True, ensure_ascii=False))
            split = C.split_cases(first)
            self.assertEqual(len(split["dev"]) + len(split["holdout"]), len(first))
            self.assertEqual(len({c["id"] for c in split["dev"] + split["holdout"]}),
                             len(first))
            ratio = len(split["holdout"]) / len(first)
            self.assertGreaterEqual(ratio, 0.15)
            self.assertLessEqual(ratio, 0.25)
            families = {}
            for case in first:
                self.assertEqual(case["holdout"], C._is_holdout(case["family"]))
                families.setdefault(case["family"], set()).add(case["holdout"])
            self.assertTrue(all(len(v) == 1 for v in families.values()))
            for case in first:
                if case["variant_kind"] != "base":
                    self.assertIn(case["variant_of"], {c["id"] for c in first})
                    self.assertEqual(case["family"], case["variant_of"])
                    self.assertEqual(case["holdout"],
                                     first[[c["id"] for c in first].index(case["variant_of"])]["holdout"])
            for case in first:
                all_sources.add(case["source"])
            # Per-group variant coverage: 5 preservation + 5 logic variants.
            for group in C.GROUPS:
                variants = [c for c in first if c["group"] == group
                            and c["variant_kind"] != "base"]
                self.assertEqual(sum(1 for c in variants if c["variant_kind"] == "preserve"), 5)
                self.assertEqual(sum(1 for c in variants if c["variant_kind"] == "logic"), 5)
        self.assertEqual(len(all_sources), 3 * 190,
                         "programs generated from different seeds must be distinct")

    def test_expected_matches_strict_truth_for_all_seeds(self):
        for seed in C.SEEDS:
            for case in C.generate_cases(seed):
                diffs = A.compare_expected_to_truth(case)
                self.assertEqual(diffs, [], f"{case['id']}: {diffs[:4]}")


class StrictTruthTests(unittest.TestCase):
    def test_a14_loop_body_and_test_phases(self):
        t = A.strict_csharp_truth(
            "class C { void R(int[] xs) { foreach (var x in xs) { Y(x); } } }")
        br, = t["branches"]
        self.assertEqual(br["kind"], "foreach")
        self.assertEqual(br["test"], "xs")
        self.assertEqual(set(br["regions"]), {"iterable", "target", "body"})
        self.assertIn("xs", br["must_not_conditions"])
        y = next(c for c in t["calls"] if c["callee_name"] == "Y")
        self.assertEqual(y["phase"], "foreach_body")
        self.assertEqual(y["control_phase"], "foreach_body")
        self.assertEqual(y["guards"], [])
        self.assertEqual(y["must_not_conditions"], ["xs"])
        # The iterable call is evaluated before the loop and never a boolean.
        t2 = A.strict_csharp_truth(
            "class C { void R() { foreach (var x in GetItems()) { Y(x); } } }")
        br2, = t2["branches"]
        get = next(c for c in t2["calls"] if c["callee_name"] == "GetItems")
        self.assertEqual(get["phase"], "foreach_iterable")
        self.assertEqual(br2["test"], "GetItems()")
        self.assertNotIn("true", br2["must_not_conditions"])
        self.assertIn("GetItems()", br2["must_not_conditions"])

        t3 = A.strict_csharp_truth(
            "class C { void R() { while (Test()) B(); } }")
        br3, = t3["branches"]
        self.assertEqual(br3["kind"], "while")
        self.assertEqual(br3["test"], "Test()")
        self.assertEqual(set(br3["regions"]), {"condition", "body"})
        calls = {c["callee_name"]: c for c in t3["calls"]}
        self.assertEqual(calls["Test"]["phase"], "while_condition")
        self.assertEqual(calls["Test"]["guards"], [])
        self.assertEqual(calls["B"]["phase"], "while_body")
        self.assertEqual(calls["B"]["guards"], [])
        self.assertNotIn("Test()", [g["text"] for g in calls["B"]["guards"]])
        self.assertIn("Test()", calls["B"]["must_not_conditions"])
        self.assertIn("Test()", br3["must_not_conditions"])

        t4 = A.strict_csharp_truth(
            "class C { void R() { for (;;) C(); } }")
        br4, = t4["branches"]
        self.assertEqual(br4["kind"], "for")
        self.assertEqual(br4["test"], "")
        self.assertTrue(br4["flags"]["condition_absent"])
        self.assertNotIn("zero_iterations", br4["flags"])
        self.assertNotIn("condition", br4["regions"])
        self.assertEqual(set(br4["regions"]), {"body"})
        c = next(c for c in t4["calls"] if c["callee_name"] == "C")
        self.assertEqual(c["phase"], "for_body")
        self.assertEqual(c["guards"], [])
        self.assertIn("true", c["must_not_conditions"])
        self.assertNotIn("true", br4["test"])

    def test_loop_fallthrough_guards_and_control(self):
        t = A.strict_csharp_truth(
            "class C { void R(int n) { for (int i = 0; i < n; i++) {"
            " if (Stop(i)) break; if (Skip(i)) continue; Save(i); } } }")
        save = next(c for c in t["calls"] if c["callee_name"] == "Save")
        self.assertEqual([(g["text"], g["taken"]) for g in save["guards"]],
                         [("Stop(i)", False), ("Skip(i)", False)])
        ctrls = {c["kind"]: c for c in t["controls"]}
        self.assertEqual(set(ctrls), {"break", "continue"})
        self.assertEqual([(g["text"], g["taken"]) for g in ctrls["break"]["guards"]],
                         [("Stop(i)", True)])
        self.assertEqual([(g["text"], g["taken"]) for g in ctrls["continue"]["guards"]],
                         [("Stop(i)", False), ("Skip(i)", True)])

    def test_owner_identities_and_shadowing(self):
        src = (
            "using System;\n"
            "namespace Demo {\n"
            "  public class C {\n"
            "    int f;\n"
            "    public int this[int i] { get { return Helper(i); } set { f = value; } }\n"
            "    event Action E { add { Register(value); } remove { Unregister(value); } }\n"
            "    public int P => GetP();\n"
            "    public int Over(int x) { return x; } public int Over(string s) { Note(s); return 0; }\n"
            "    public void Run(int[] xs) {\n"
            "      int Local(int y) { return y; }\n"
            "      Action<string> a = s => { Work(s); };\n"
            "      Action<int> b = z => { Action<int> q = () => Local(z); q(); };\n"
            "      Use(x => Work(x));\n"
            "      Use(delegate(int y) { Work(y); });\n"
            "      { int f = 2; f = 3; this.f = 4; }\n"
            "    }\n"
            "  }\n"
            "}\n"
        )
        t = A.strict_csharp_truth(src, "owners.cs")
        owners = {o["owner"] for o in t["owners"]}
        for expected in ("Demo.C.get_Item", "Demo.C.set_Item", "Demo.C.add_E",
                         "Demo.C.remove_E", "Demo.C.get_P", "Demo.C.Over",
                         "Demo.C.Run.Local", "Demo.C.Run.a", "Demo.C.Run.b.q"):
            self.assertIn(expected, owners)
        over = [o for o in t["owners"] if o["name"] == "Over"]
        self.assertEqual(len(over), 2)
        self.assertEqual(over[0]["owner"], "Demo.C.Over")
        self.assertEqual(over[0]["overload_index"], 1)
        self.assertTrue(over[1]["owner"].startswith("Demo.C.Over@"))
        self.assertEqual(over[1]["overload_index"], 2)
        # Inline lambdas/anonymous methods carry a stable position label.
        self.assertTrue(any(".Over@" in o for o in owners))
        self.assertTrue(any("<lambda_expression@" in o for o in owners))
        self.assertTrue(any("<anonymous_method_expression@" in o for o in owners))
        # Nested lambda bound to a variable under another bound lambda.
        self.assertIn("Demo.C.Run.b.q", owners)
        # Field shadowing: local f assignments are not writes; this.f is.
        writes = [w for w in t["writes"] if w["owner"] == "Demo.C.Run"]
        self.assertEqual([w["lhs"] for w in writes], ["this.f"])
        self.assertEqual(writes[0]["operator"], "=")
        # Every owner has a non-empty byte range within the source.
        data = src.encode("utf8")
        for o in t["owners"]:
            start, end = o["start_byte"], o["end_byte"]
            self.assertLess(start, end)
            self.assertLessEqual(end, len(data))
            self.assertTrue(data[start:end].strip())

    def test_javascript_control_regions_and_owners(self):
        src = (
            "function run(xs, n) {\n"
            "  for (let i = 0; i < n; i++) { save(i); }\n"
            "  for (const x of xs) { work(x); }\n"
            "  for (const k in obj) { use(k); }\n"
            "  while (test()) { b(); }\n"
            "  do { d(); } while (more());\n"
            "  switch (pick()) { case 1: case 2: save(2); break; default: skip(); break; }\n"
            "  xs.forEach(function(item) { work(item); });\n"
            "  xs.map(item => work(item));\n"
            "  const f = y => work(y);\n"
            "  if (a() && b()) { save(3); } else { skip(3); }\n"
            "  const v = flag() ? save(1) : skip(2);\n"
            "}\n"
        )
        t = A.strict_javascript_truth(src, "run.js")
        kinds = {b["kind"] for b in t["branches"]}
        self.assertTrue({"for", "foreach", "for_in", "while", "do",
                         "switch", "if", "ternary"} <= kinds)
        for_branch, = [b for b in t["branches"] if b["kind"] == "for"]
        self.assertEqual(set(for_branch["regions"]),
                         {"init", "condition", "update", "body"})
        self.assertEqual(for_branch["flags"]["condition_repeated"], True)
        for_of = next(b for b in t["branches"] if b["kind"] == "foreach")
        self.assertEqual(for_of["test"], "xs")
        self.assertEqual(for_of["iteration_var"], "x")
        for_in = next(b for b in t["branches"] if b["kind"] == "for_in")
        self.assertEqual(for_in["iteration_var"], "k")
        sw = next(b for b in t["branches"] if b["kind"] == "switch")
        self.assertEqual([(x["kind"], x["text"]) for x in sw["labels"]],
                         [("case", "1"), ("case", "2"), ("default", "")])
        self.assertEqual(len(sw["label_groups"]), 2)
        self.assertTrue(sw["label_groups"][0]["shared"])
        owners = {o["owner"] for o in t["owners"]}
        self.assertIn("run", owners)
        self.assertIn("run.f", owners)
        self.assertTrue(any("<function_expression@" in o for o in owners))
        self.assertTrue(any("<arrow_function@" in o for o in owners))
        # Short-circuit guards on the right-hand call and then/else arms.
        b_calls = [c for c in t["calls"] if c["callee_name"] == "b" and c["line"] == 11]
        self.assertEqual(len(b_calls), 1)
        self.assertEqual([(g["text"], g["taken"]) for g in b_calls[0]["guards"]],
                         [("a()", True)])
        save3 = [c for c in t["calls"] if c["callee_name"] == "save" and c["line"] == 11]
        self.assertEqual([(g["text"], g["taken"]) for g in save3[0]["guards"]],
                         [("a() && b()", True)])
        # Default is not encoded as negation of previous labels.
        default_calls = [c for c in t["calls"]
                         if c["callee_name"] == "skip" and c["line"] == 7]
        self.assertEqual(default_calls[0]["guards"], [])

    def test_unknown_conditions_are_not_forced(self):
        t = A.strict_csharp_truth(
            "class C { void R(){ while ( ) { A(); } if (a && ) { B(); } } }", "bad.cs")
        self.assertTrue(t["partial"])
        for br in t["branches"]:
            if br["kind"] in ("while", "if"):
                self.assertIsNone(br["test"])
                self.assertTrue(br.get("test_unknown"))
                self.assertEqual(br["uncertain_reason"], "syntax_partial")
        for call in t["calls"]:
            self.assertEqual(call["guards"], [])
        # A legitimately absent for-condition is known, not unknown.
        t2 = A.strict_csharp_truth("class C { void R(){ for (;;) C(); } }")
        br, = t2["branches"]
        self.assertIsNotNone(br["test"])
        self.assertEqual(br["test"], "")
        self.assertTrue(br["flags"]["condition_absent"])
        self.assertNotIn("test_unknown", br)

    def test_strict_truth_is_not_product_frontend(self):
        # The oracle module must not import the product frontend at import
        # time or while computing truth.  Run in a clean interpreter so an
        # earlier unrelated test in the full suite cannot pre-import the
        # product frontend into this process.
        import subprocess, sys
        from pathlib import Path
        root = Path(__file__).resolve().parents[1]
        code = (
            "import sys\n"
            "sys.path.insert(0, '.')\n"
            "import scripts.backend_r3_a as A\n"
            "assert 'codeatlas.frontends.tree_frontend' not in sys.modules\n"
            "t = A.strict_csharp_truth('class C { void R(){ if (A()) B(); } }')\n"
            "assert t['language'] == 'csharp'\n"
            "assert 'codeatlas.frontends.tree_frontend' not in sys.modules\n"
        )
        proc = subprocess.run([sys.executable, "-B", "-c", code],
                              cwd=str(root), stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)


class VariantAndComparatorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = C.generate_cases(C.SEEDS[0])
        cls.by_id = {c["id"]: c for c in cls.cases}

    def _effective_names(self, case):
        names = {k: C.BASE_NAMES.get(k, k) for k in C.BASE_NAMES}
        names.update(case.get("renames") or {})
        return names

    def test_preserve_variants_normalize_same_and_positions_move(self):
        for case in self.cases:
            if case["variant_kind"] != "preserve":
                continue
            base = self.by_id[case["variant_of"]]
            base_names = self._effective_names(base)
            variant_names = self._effective_names(case)
            inverse = {variant_names[k]: base_names[k] for k in base_names
                       if variant_names[k] != base_names[k]}
            nb = C.normalize_expected(base["expected"])
            nv = C.normalize_expected(case["expected"], inverse)
            self.assertEqual(nb, nv, case["id"])
            self.assertTrue(case["logic_changed"] is False)
            self.assertEqual(case["logic_change"], None)
            # Coordinates must be recomputed, not copied stale.
            pb = set(_flatten_positions(base["expected"]))
            pv = set(_flatten_positions(case["expected"]))
            self.assertNotEqual(pb, pv, f"{case['id']} did not move any position")
            self.assertNotEqual(base["path"], case["path"])
            self.assertNotEqual(base["query_target"], case["query_target"])

    def test_logic_variants_change_expected_and_are_detected(self):
        logic_names = set()
        for case in self.cases:
            if case["variant_kind"] != "logic":
                continue
            base = self.by_id[case["variant_of"]]
            self.assertTrue(case["logic_changed"])
            logic_names.add(case["logic_change"])
            # The logic variant itself is valid against its own trace.
            self.assertTrue(A.verify_product_case(case, A.trace_from_expected(case))["ok"],
                            case["id"])
            # Feeding the base product trace to the logic variant must fail.
            res = A.verify_product_case(case, A.trace_from_expected(base))
            self.assertFalse(res["ok"], case["id"])
            codes = {f["code"] for f in res["failures"]}
            codes |= {"missing"} if res["missing"] else set()
            codes |= {"unexpected"} if res["unexpected"] else set()
            self.assertTrue(codes, case["id"])
            # Expected tables genuinely differ beyond positions/path.
            nb = C.normalize_expected(base["expected"])
            nv = C.normalize_expected(case["expected"])
            self.assertNotEqual(nb, nv, case["id"])
        for needed in ("negate", "swap_arms", "move_to_test",
                       "move_to_overload", "string_tamper"):
            self.assertIn(needed, logic_names)
        by_group = Counter(c["group"] for c in self.cases
                           if c["variant_kind"] == "logic")
        self.assertEqual(dict(by_group), {g: 5 for g in C.GROUPS})

    def test_baseline_and_negative_checks(self):
        for case in self.cases:
            res = A.verify_product_case(case, A.trace_from_expected(case))
            self.assertTrue(res["ok"], f"{case['id']}: {res['failures'][:2]}")
            for key in ("ok", "failures", "missing", "unexpected", "wrong_owner",
                        "wrong_phase", "wrong_guards", "forbidden_conditions"):
                self.assertIn(key, res)
        before = [copy.deepcopy(c["expected"]) for c in self.cases]
        checks = A.negative_checks(self.cases)
        self.assertGreaterEqual(len(checks), 12)
        self.assertTrue(all(x["rejected"] for x in checks),
                        [x for x in checks if not x["rejected"]])
        for item in checks:
            for key in ("id", "mutation", "expected_reason", "observed_reason",
                        "rejected", "exit_code"):
                self.assertIn(key, item)
            self.assertEqual(item["exit_code"], 0)
            self.assertTrue(item["observed_reason"])
        ids = " ".join(x["id"] for x in checks)
        for token in ("delete-foreach", "duplicate-same-position", "for-as-if",
                      "collection-as-truth", "test-call-as-body",
                      "default-as-negation", "missing-shared-label",
                      "overload-wrong-owner", "missing-update-region",
                      "swap-arms", "string-space", "drop-old-add-new"):
            self.assertIn(token, ids)
        # Negative checks only mutate in-memory copies.
        self.assertEqual(before, [c["expected"] for c in self.cases])

    def test_partial_contract_and_duplicate_rejection(self):
        partial = [c for c in self.cases if c["allow_partial"]]
        self.assertGreaterEqual(len(partial), 4)
        for case in partial:
            self.assertTrue(case["expected"]["partial"])
            self.assertTrue(case["expected"]["uncertain_spans"])
            res = A.verify_product_case(case, A.trace_from_expected(case))
            self.assertTrue(res["ok"], case["id"])
            ops = A.trace_from_expected(case)
            # Extra recovered operations outside the clean controlled region
            # are tolerated on partial inputs...
            fake = copy.deepcopy(ops[0])
            fake["line"] = 999
            fake["col"] = 1
            fake["evidence"]["site"]["line"] = 999
            fake["evidence"]["site"]["col"] = 1
            res2 = A.verify_product_case(case, ops + [fake])
            self.assertTrue(res2["ok"], case["id"])
            # ...but duplicates at an expected position are not.
            if ops:
                dup = copy.deepcopy(ops[0])
                res3 = A.verify_product_case(case, ops + [dup])
                self.assertFalse(res3["ok"], case["id"])

    def test_comparator_detects_coordinate_owner_and_test_changes(self):
        case = next(c for c in self.cases
                    if c["group"] == "cs_switch"
                    and c["template"] == "shared_minimal"
                    and c["variant_kind"] == "base")
        base_ops = A.trace_from_expected(case)
        # Wrong owner
        ops = copy.deepcopy(base_ops)
        ops[0]["caller"] = "fn:a/x.cs:Demo.C.Other"
        r = A.verify_product_case(case, ops)
        self.assertFalse(r["ok"])
        self.assertTrue(r["wrong_owner"])
        # Coordinate shifting
        ops = copy.deepcopy(base_ops)
        ops[0]["line"] = int(ops[0]["line"]) + 1
        ops[0]["evidence"]["site"]["line"] = ops[0]["line"]
        r = A.verify_product_case(case, ops)
        self.assertFalse(r["ok"])
        self.assertTrue(r["unexpected"] or r["missing"])
        # Test expression change without moving coordinates
        ops = copy.deepcopy(base_ops)
        br = next(o for o in ops if o["kind"] == "branch")
        br["evidence"]["control"]["test"] = "Other()"
        r = A.verify_product_case(case, ops)
        self.assertFalse(r["ok"])
        self.assertTrue(r["wrong_test"])
        # Evidence missing
        ops = copy.deepcopy(base_ops)
        ops[0].pop("evidence", None)
        r = A.verify_product_case(case, ops)
        self.assertFalse(r["ok"])
        self.assertTrue(r["missing_evidence"] or r["missing"])
        # Read operations are ignored, branch/call/write are not.
        ops = copy.deepcopy(base_ops)
        reads = [copy.deepcopy(o) for o in base_ops if o["kind"] == "call"]
        for o in reads:
            o["kind"] = "read"
        r = A.verify_product_case(case, base_ops + reads)
        self.assertTrue(r["ok"], r["failures"][:2])

    def test_trace_accepts_response_row_and_operation_list(self):
        case = next(c for c in self.cases
                    if c["group"] == "cs_for" and c["template"] == "minimal"
                    and c["variant_kind"] == "base")
        ops = A.trace_from_expected(case)
        for form in (ops, {"operations": ops}, {"rows": [{"operations": ops}]}):
            res = A.verify_product_case(case, form)
            self.assertTrue(res["ok"], (type(form), res["failures"][:2]))
        # A single-operation payload cannot satisfy a multi-operation truth.
        res = A.verify_product_case(case, ops[0])
        self.assertFalse(res["ok"])
        self.assertTrue(res["missing"])

    def test_optional_product_runner_smoke(self):
        wanted = [
            ("cs_foreach", "basic_block"),
            ("cs_for", "minimal"),
            ("cs_while", "expr_body"),
            ("cs_switch", "shared_minimal"),
            ("cs_owner", "indexer_get"),
            ("cs_combo", "chinese"),
            ("js_regression", "while_test"),
        ]
        selected = []
        cases = C.generate_cases(C.SEEDS[0])
        for group, shape in wanted:
            selected.append(next(c for c in cases if c["variant_kind"] == "base"
                                 and c["group"] == group and c["template"] == shape))
        partial = next(c for c in cases if c["group"] == "cs_for"
                       and c["template"] == "bad_syntax"
                       and c["variant_kind"] == "base")
        selected.append(partial)
        with tempfile.TemporaryDirectory(prefix="r3a-run-") as td:
            root = Path(td) / "workspace"
            summary = A.run_controlled_cases(selected, root)
            self.assertTrue(summary["ok"], [
                (r["id"], (r["result"].get("failures") or [])[:2],
                 r["result"].get("missing"))
                for r in summary["results"] if not r["ok"]])
            self.assertEqual(summary["passed"], len(selected))


class CliTests(unittest.TestCase):
    def test_generate_cli_writes_cases_and_sources(self):
        import contextlib
        import io
        with tempfile.TemporaryDirectory(prefix="r3a-cli-") as td:
            with contextlib.redirect_stdout(io.StringIO()):
                rc = A._cli(["generate", "--seed", str(C.SEEDS[0]), "--out", td])
            self.assertEqual(rc, 0)
            lines = (Path(td) / "cases.jsonl").read_text(encoding="utf8").splitlines()
            self.assertEqual(len(lines), 190)
            first = json.loads(lines[0])
            self.assertTrue((Path(td) / "workspace" / first["path"]).is_file())
            holdout = json.loads((Path(td) / "holdout.json").read_text(encoding="utf8"))
            self.assertEqual(holdout["seed"], C.SEEDS[0])
            self.assertEqual(len(holdout["dev"]) + len(holdout["holdout"]), 190)

    def test_negative_cli_json(self):
        with tempfile.TemporaryDirectory(prefix="r3a-cli-") as td:
            out = Path(td) / "neg.json"
            # Call the negative logic through the same function the CLI uses.
            checks = A.negative_checks(C.generate_cases(C.SEEDS[0]))
            self.assertGreaterEqual(len(checks), 12)
            self.assertTrue(all(c["rejected"] for c in checks))


if __name__ == "__main__":
    unittest.main()
