"""Independent tests for the frozen R3-B fixtures.

The expectations in these tests come only from the fixture generator's own
templates/layout arithmetic.  No test imports the product frontend or calls a
Store: syntactic sanity checks (when tree-sitter is installed) parse the
fixture text directly to prove non-corrupt samples are valid and corrupt
samples really contain a syntax error.
"""
from __future__ import annotations

import collections
import hashlib
import json
import os
import re
import tempfile
import time
import unittest
from pathlib import Path

from scripts import backend_r3_b_cases as B


def _find_work_dir():
    env = os.environ.get("W") or os.environ.get("DS_WORK_DIR")
    if env:
        root = Path(env)
        if all((root / c / "workspace").is_dir() for c in B.FLOW_CORPORA):
            return root
    homes = []
    for base in (Path.home() / ".gemini" / "antigravity" / "brain",):
        if base.is_dir():
            homes.extend(base.glob("*/scratch/public_bench_work"))
    roots = [p for p in homes
             if all((p / c / "workspace").is_dir() for c in B.FLOW_CORPORA)]
    if len(roots) == 1:
        return roots[0]
    return None


WORK_DIR = _find_work_dir()
_TS = {}


def _syntax_error(source: str, lang: str):
    try:
        if lang not in _TS:
            from tree_sitter import Language, Parser
            import tree_sitter_javascript
            import tree_sitter_c_sharp
            grammar = tree_sitter_javascript if lang == "js" else tree_sitter_c_sharp
            _TS[lang] = Parser(Language(grammar.language()))
        root = _TS[lang].parse(source.encode("utf8")).root_node
        return bool(root.has_error)
    except ImportError:
        return None


def _row(case, *, origin=None, gaps=(), inputs=None, target=None, op_present=True):
    exp = case["expected"]
    if target is None:
        target = {"text": (exp.get("target") or {}).get("text") or case["target_text"],
                  "binding": "resolved"}
    ev = {"target": target, "value": {"kind": "reference", "text": ""},
          "inputs": list(inputs or []), "gaps": list(gaps)}
    ops = []
    if op_present:
        ops.append({"id": case["op_id"], "kind": case["kind"],
                    "line": case["op_line"], "col": case["op_col"],
                    "evidence": ev})
    return {"operations": ops}


def _input_from_exp(case, origin, *, multi=None, sources=None, gaps_required=None):
    exp = case["expected"]
    inp_exp = exp["inputs"][0]
    if multi is not None:
        inp_exp = dict(inp_exp, multi_source=multi)
    entry = {"slot": "value[0]", "role": "reference",
             "text": inp_exp.get("text") or case.get("target_text"),
             "multi_source": bool(inp_exp.get("multi_source")),
             "origin": origin}
    return entry


class AnnotationFixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rows = B.generate_annotations(B.DEFAULT_SEEDS)
        cls.by_id = {r["id"]: r for r in cls.rows}

    def test_counts_groups_must_not_unique_and_seeds(self):
        rows = self.rows
        self.assertEqual(len(rows), 120)
        self.assertEqual(collections.Counter(r["lang"] for r in rows), {"js": 60, "cs": 60})
        self.assertEqual(len({r["id"] for r in rows}), 120)
        self.assertEqual(len({r["path"] for r in rows}), 120)
        for lang in ("js", "cs"):
            for group in B.ANNOTATION_GROUPS:
                grp = [r for r in rows if r["lang"] == lang and r["group"] == group]
                self.assertEqual(len(grp), 10, (lang, group))
                self.assertGreaterEqual(sum(1 for r in grp if r["must_not_unique"]), 3,
                                        (lang, group))
                self.assertGreaterEqual(len({r["seed"] for r in grp}), 2,
                                        (lang, group))
        summary = B.annotation_summary(rows)
        self.assertEqual(summary["total"], 120)
        self.assertEqual(summary["js"], 60)
        self.assertEqual(summary["cs"], 60)
        self.assertGreaterEqual(summary["min_must_not_unique_per_group"], 3)
        self.assertEqual(summary["seeds"], list(B.DEFAULT_SEEDS))
        self.assertGreater(summary["holdout"], 0)
        self.assertLess(summary["holdout"], len(rows))
        self.assertTrue(0.1 <= summary["holdout_fraction"] <= 0.3)
        # Same family is never split across dev/holdout.
        fam_splits = collections.defaultdict(set)
        for row in rows:
            fam_splits[row["family"]].add(row["split"])
        self.assertTrue(all(len(v) == 1 for v in fam_splits.values()))
        self.assertEqual(len(fam_splits), summary["family_count"])

    def test_annotation_schema_coordinates_and_bindings(self):
        for row in self.rows:
            cid = row["id"]
            self.assertEqual(row["schema"], B.SCHEMA_ANNOTATION)
            self.assertEqual(row["language"], B.LANG_NAMES[row["lang"]])
            self.assertEqual(row["expected"]["mode"], row["mode"])
            self.assertEqual(row["expected"]["must_not_unique"], row["must_not_unique"])
            self.assertEqual(row["expected"]["partial_allowed"], row["partial_allowed"])
            source = row["source"]
            self.assertEqual(hashlib.sha256(source.encode("utf8")).hexdigest(),
                             row["source_sha256"])
            lines = source.splitlines()
            self.assertTrue(row["op_id"].startswith(
                "op:%s:L%d:C%d:%s:1" % (row["path"], row["op_line"],
                                         row["op_col"], row["kind"])), cid)
            raw = lines[row["op_line"] - 1]
            start = row["op_col"] - 1
            got = raw.encode("utf8")[start:start + len(row["target_text"].encode("utf8"))].decode("utf8")
            self.assertEqual(got, row["target_text"], cid)
            self.assertTrue(row["entry"].endswith("::Case.run") or
                            row["entry"].endswith("::Case.Run") or
                            "::B." in row["entry"], cid)
            self.assertEqual(row["query"]["target"], row["entry"])
            self.assertEqual(row["query"]["evidence"], True)
            self.assertEqual(row["expected"]["bindings"], row["bindings"])
            # declaration spans slice back to the declared token
            for b in row["bindings"]:
                line = lines[b["line"] - 1].encode("utf8")
                token = line[b["col"] - 1:b["end_col"] - 1].decode("utf8")
                self.assertEqual(token, b["token"], (cid, b))
                self.assertGreaterEqual(b["col"], 1)
                self.assertGreaterEqual(b["end_col"], b["col"])
            # every expected input occurrence lies in the source
            for inp in row["expected"]["inputs"]:
                for ev in inp.get("chain_events") or []:
                    self.assertTrue(1 <= ev["line"] <= len(lines), (cid, ev))
                for src in inp.get("sources") or []:
                    self.assertTrue(1 <= src["line"] <= len(lines), (cid, src))
                    for cond in src.get("conditions") or []:
                        self.assertTrue(1 <= cond["line"] <= len(lines), (cid, cond))
                if inp.get("origin_kinds"):
                    self.assertTrue(isinstance(inp["origin_kinds"], list))
            if row["mode"] in ("multi", "not_unique"):
                self.assertTrue(row["expected"]["forbidden_unique_values"],
                                "non-unique case needs forbidden values: %s" % cid)
            if row["mode"] == "multi" or (row["mode"] == "not_unique"
                                          and row["expected"]["inputs"]):
                self.assertTrue(any("multiple_sources" in (i.get("gaps_any") or [])
                                    or "multiple_sources" in (i.get("gaps_required") or [])
                                    or i.get("allowed_unknown_gaps")
                                    for i in row["expected"]["inputs"]), cid)
            if row["mode"] == "exact" and row["kind"] == "write":
                self.assertTrue(row["expected"]["inputs"], cid)
                for inp in row["expected"]["inputs"]:
                    self.assertEqual(inp["multi_source"], False, cid)
            if row["mode"] == "partial":
                self.assertEqual(row["group"], "external_exception_broken", cid)
                self.assertTrue(row["partial_allowed"])

    def test_non_corrupt_sources_parse_and_corrupt_sources_are_broken(self):
        probe = _syntax_error("class C {}", "js")
        if probe is None:
            self.skipTest("tree-sitter grammar not installed")
        for row in self.rows:
            err = _syntax_error(row["source"], row["lang"])
            if row["mode"] == "partial":
                self.assertTrue(err, "corrupt source unexpectedly parses clean: %s" % row["id"])
            else:
                self.assertFalse(err, "valid source does not parse clean: %s" % row["id"])

    def test_exact_binding_spans_and_language_specific_structures(self):
        # Parameter default: origin must bind the parameter declaration, not 13.
        p03 = self.by_id["js-p-03"]
        inp = p03["expected"]["inputs"][0]
        self.assertEqual(inp["origin_kinds"], ["parameter"])
        self.assertEqual(inp["origin_name"], "a")
        self.assertIn("13", p03["expected"]["forbidden_unique_values"])
        # C# defaults carry typed signatures; JS rest/default syntax demonstrated.
        for cid in ("js-p-03", "cs-p-03", "js-p-05", "cs-p-05", "js-p-06", "cs-p-06"):
            self.assertIn(cid, self.by_id)
        self.assertIn("params int[] items", self.by_id["cs-p-05"]["source"])
        self.assertIn("...items", self.by_id["js-p-05"]["source"])
        # Closure group exercises arrow/lambda and local functions.
        self.assertIn("=>", self.by_id["js-c-03"]["source"])
        self.assertIn("=>", self.by_id["cs-c-03"]["source"])
        self.assertIn("function", self.by_id["js-c-02"]["source"])
        self.assertIn("int Get()", self.by_id["cs-c-02"]["source"])
        # Field group has field declarations and an update operator.
        self.assertIn("this.state = 17;", self.by_id["js-f-04"]["source"])
        self.assertIn("z++;", self.by_id["js-f-10"]["source"])
        self.assertIn("z++;", self.by_id["cs-f-10"]["source"])
        # Corrupt group really contains the damaged statement.
        for cid in ("js-e-08", "cs-e-08", "js-e-09", "cs-e-09", "js-e-10", "cs-e-10"):
            self.assertTrue(self.by_id[cid]["must_not_unique"])
            self.assertTrue("broken =" in self.by_id[cid]["source"]
                            or "this.outVal = ;" in self.by_id[cid]["source"])

    def test_annotation_workspace_has_114_strict_and_6_corrupt(self):
        with tempfile.TemporaryDirectory() as td:
            strict = B.make_annotation_workspace(self.rows, Path(td) / "strict", corrupt=False)
            corrupt = B.make_annotation_workspace(self.rows, Path(td) / "corrupt", corrupt=True)
            all_ = B.make_annotation_workspace(self.rows, Path(td) / "all")
            self.assertEqual(strict["count"], 114)
            self.assertEqual(corrupt["count"], 6)
            self.assertEqual(all_["count"], 120)
            self.assertEqual(set(strict["files"]) & set(corrupt["files"]), set())
            self.assertEqual(len(set(strict["files"]) | set(corrupt["files"])), 120)
            for row in self.rows:
                sub = corrupt if row["mode"] == "partial" else strict
                path = Path(td) / ("corrupt" if row["mode"] == "partial" else "strict") / row["path"]
                self.assertTrue(path.is_file())
                self.assertEqual(path.read_text(encoding="utf8"), row["source"])
            self.assertTrue(all(not p.startswith("/") for p in all_["files"]))

    def test_evaluation_helper_accepts_truth_and_rejects_tampering(self):
        # exact parameter origin
        c = self.by_id["js-p-01"]
        b = c["bindings"][0]
        origin = {"kind": "parameter", "name": "a", "line": b["line"], "col": b["col"],
                  "binding": "b:param:a"}
        row = _row(c, origin=origin, inputs=[
            _input_from_exp(c, origin)])
        ok, probs = B.evaluate_annotation(c, row)
        self.assertTrue(ok, probs)
        tampered = dict(origin, kind="literal", text="13")
        ok, probs = B.evaluate_annotation(c, _row(c, origin=tampered, inputs=[
            _input_from_exp(c, tampered)]))
        self.assertFalse(ok)
        # optional parameter must not fold its default
        c = self.by_id["js-p-03"]
        b = c["bindings"][0]
        row = _row(c, origin={"kind": "parameter", "name": "a", "line": b["line"],
                              "col": b["col"], "binding": "b:param:a"},
                   inputs=[_input_from_exp(c, {"kind": "parameter", "name": "a",
                                               "line": b["line"], "col": b["col"],
                                               "binding": "b:param:a"})])
        ok, probs = B.evaluate_annotation(c, row)
        self.assertTrue(ok, probs)
        folded = {"kind": "literal", "text": "13"}
        ok, probs = B.evaluate_annotation(c, _row(c, origin=folded, inputs=[
            _input_from_exp(c, folded)]))
        self.assertFalse(ok)

        # exact field origin
        c = self.by_id["js-f-01"]
        inp_exp = c["expected"]["inputs"][0]
        origin = {"kind": "field", "text": "this.state", "binding": "b:field:this:state",
                  "multi_source": False,
                  "value": {"kind": "literal", "text": "92", "multi_source": False, "chain": []},
                  "chain": [{"kind": "field_assignment", "name": "state",
                             "line": inp_exp["chain_events"][0]["line"],
                             "col": inp_exp["chain_events"][0]["col"],
                             "text": "92"}]}
        row = _row(c, origin=origin, inputs=[_input_from_exp(c, origin)])
        ok, probs = B.evaluate_annotation(c, row)
        self.assertTrue(ok, probs)
        wrong = {"kind": "field", "text": "this.state", "binding": "b:field:this:state",
                 "multi_source": False, "value": {"kind": "literal", "text": "17"},
                 "chain": []}
        ok, probs = B.evaluate_annotation(c, _row(c, origin=wrong, inputs=[
            _input_from_exp(c, wrong)]))
        self.assertFalse(ok)

        # explicit multi-source literal
        c = self.by_id["js-l-05"]
        inp_exp = c["expected"]["inputs"][0]
        origin = {"kind": "literal", "text": "92", "multi_source": True,
                  "sources": inp_exp["sources"], "chain": inp_exp["chain_events"]}
        row = _row(c, origin=origin, inputs=[_input_from_exp(c, origin, multi=True)],
                   gaps=["multiple_sources"])
        ok, probs = B.evaluate_annotation(c, row)
        self.assertTrue(ok, probs)
        tampered = dict(origin, sources=inp_exp["sources"][:1])
        ok, probs = B.evaluate_annotation(c, _row(c, origin=tampered, inputs=[
            _input_from_exp(c, tampered, multi=True)], gaps=["multiple_sources"]))
        self.assertFalse(ok)

        # not_unique accepts explicit field/capture gap but not a unique literal
        c = self.by_id["js-f-02"]
        origin = {"kind": "field", "text": "this.state", "binding": "b:field:this:state",
                  "value": {"kind": "unknown", "text": "17", "reason": "initializer_only"},
                  "multi_source": False, "chain": []}
        ok, probs = B.evaluate_annotation(
            c, _row(c, origin=origin, inputs=[_input_from_exp(c, origin)],
                    gaps=["field_entry_value_unknown"]))
        self.assertTrue(ok, probs)
        ok, probs = B.evaluate_annotation(
            c, _row(c, origin=origin, inputs=[_input_from_exp(c, origin)], gaps=[]))
        self.assertFalse(ok)
        unique = {"kind": "literal", "text": "17", "multi_source": False, "chain": []}
        ok, probs = B.evaluate_annotation(
            c, _row(c, origin=unique, inputs=[_input_from_exp(c, unique)], gaps=[]))
        self.assertFalse(ok)

        # closure non-unique accepts escaped unknown, rejects unique 13
        c = self.by_id["js-c-03"]
        origin = {"kind": "unknown", "text": "x", "reason": "escaped_or_unknown",
                  "multi_source": True, "sources": [{"value": None, "kind": "capture",
                                                    "line": 5, "col": 16,
                                                    "conditions": []}],
                  "chain": []}
        ok, probs = B.evaluate_annotation(
            c, _row(c, origin=origin, inputs=[_input_from_exp(c, origin, multi=True)],
                    gaps=["escaped_or_unknown", "multiple_sources"]))
        self.assertTrue(ok, probs)
        unique = {"kind": "literal", "text": "13", "multi_source": False, "chain": []}
        ok, probs = B.evaluate_annotation(
            c, _row(c, origin=unique, inputs=[_input_from_exp(c, unique)], gaps=[]))
        self.assertFalse(ok)

        # unresolved call target must stay unresolved
        c = self.by_id["js-s-08"]
        ok, probs = B.evaluate_annotation(
            c, _row(c, inputs=[], gaps=["call_target_unresolved"],
                    target={"text": "obj.get", "binding": "unresolved"}))
        self.assertTrue(ok, probs)
        ok, probs = B.evaluate_annotation(
            c, _row(c, inputs=[], gaps=["call_target_unresolved"],
                    target={"text": "obj.get", "binding": "resolved"}))
        self.assertFalse(ok)

        # partial: absent passes; explicit gap passes; unique literal/no gap fails
        c = self.by_id["js-e-08"]
        ok, probs = B.evaluate_annotation(c, _row(c, op_present=False))
        self.assertTrue(ok, probs)
        ok, probs = B.evaluate_annotation(
            c, _row(c, gaps=["flow_facts_unavailable"],
                    inputs=[{"slot": "value[0]", "text": "z",
                             "origin": {"kind": "unknown", "text": "z"}}]))
        self.assertTrue(ok, probs)
        ok, probs = B.evaluate_annotation(c, _row(c, gaps=[]))
        self.assertFalse(ok)
        row = _row(c, gaps=["flow_facts_unavailable"])
        row["operations"][0]["evidence"]["value"] = {"kind": "literal", "text": "13"}
        ok, probs = B.evaluate_annotation(c, row)
        self.assertFalse(ok)


class TargetGeneratorTests(unittest.TestCase):
    def test_perf_spec_18_combinations_and_low_density(self):
        spec = B.build_perf_spec()
        b41 = spec["b4_1"]
        combos = b41["combinations"]
        self.assertEqual(len(combos), 18)
        self.assertEqual(b41["combination_count"], 18)
        self.assertEqual(len(b41["low_density"]), 6)
        self.assertEqual(sorted({c["lang"] for c in combos}), ["cs", "js"])
        self.assertEqual(sorted({c["size_mib"] for c in combos}), [1, 8, 32])
        self.assertEqual(sorted({c["target_pos"] for c in combos}), list(B.TARGET_POSITIONS))
        self.assertEqual(spec["workload_families_total"], 19)
        for lang in ("js", "cs"):
            methods = {c["target_method_sha256"] for c in combos if c["lang"] == lang}
            self.assertEqual(len(methods), 1, "target method text must be fixed per language")
            self.assertEqual(len({c["target_method_sha256"] for c in combos}), 2)
            for size in (1, 8, 32):
                group = {c["target_pos"]: c for c in combos
                         if c["lang"] == lang and c["size_mib"] == size}
                self.assertEqual(set(group), set(B.TARGET_POSITIONS))
                self.assertLess(group["head"]["target_method_start_line"],
                                group["middle"]["target_method_start_line"])
                self.assertLess(group["middle"]["target_method_start_line"],
                                group["tail"]["target_method_start_line"])
                self.assertEqual(group["head"]["filler_count"], group["middle"]["filler_count"])
                self.assertEqual(group["middle"]["filler_count"], group["tail"]["filler_count"])
                self.assertGreater(group["head"]["target_op_line"],
                                   group["head"]["target_method_start_line"])
        for lang in ("js", "cs"):
            counts = [c["filler_count"] for c in combos if c["lang"] == lang]
            self.assertLess(counts[0], counts[3])
            self.assertLess(counts[3], counts[6])
        for c in combos + b41["low_density"]:
            self.assertLessEqual(c["target_method_bytes"], B.TARGET_METHOD_MAX_BYTES)
            self.assertTrue(B.TARGET_OP_RANGE[0] <= c["target_ops_expected"] <= B.TARGET_OP_RANGE[1])
            self.assertEqual(c["target_ops_expected"], B.TARGET_OP_EXPECTED)
            self.assertLessEqual(abs(c["actual_bytes"] - c["target_bytes"]),
                                 c["tolerance_bytes"])
        for c in b41["low_density"]:
            self.assertTrue(c["low_density"])
            self.assertEqual(c["filler_count"], 0)
            self.assertEqual(c["actual_bytes"], c["target_bytes"])
            self.assertEqual(c["target_pos"], "middle")

    def test_generated_sources_match_plan_target_positions_and_method_count(self):
        for lang in ("js", "cs"):
            for size in (0.05, 1):
                seen_target_lines = {}
                for pos in B.TARGET_POSITIONS:
                    plan = B.plan_target_file(lang, size, pos)
                    source = (B.make_target_js if lang == "js" else B.make_target_cs)(
                        0, size, pos)
                    self.assertEqual(len(source.encode("utf8")), plan["actual_bytes"])
                    self.assertEqual(source.count("\n"), plan["total_lines"])
                    self.assertLessEqual(abs(plan["actual_bytes"] - plan["target_bytes"]),
                                         plan["tolerance_bytes"])
                    self.assertLessEqual(plan["target_method_bytes"],
                                         B.TARGET_METHOD_MAX_BYTES)
                    self.assertTrue(B.TARGET_OP_RANGE[0] <= plan["target_ops_expected"]
                                    <= B.TARGET_OP_RANGE[1])
                    lines = source.splitlines()
                    target_sig = lines[plan["target_method_start_line"] - 1]
                    self.assertTrue("runTarget" in target_sig or "RunTarget" in target_sig)
                    target_op_line = lines[plan["target_op_line"] - 1]
                    expected_prefix = "this.out = targetHelper(this.state);" if lang == "js" \
                        else "this.out = TargetHelper(this.state);"
                    self.assertIn(expected_prefix, target_op_line)
                    # method count: filler_count methods + one target (plus helpers)
                    if lang == "js":
                        filler_re = re.compile(r"^  m\d{6}\(v\) \{$")
                    else:
                        filler_re = re.compile(r"^  public int M\d{6}\(int v\) \{$")
                    fillers = [line for line in lines if filler_re.match(line)]
                    self.assertEqual(len(fillers), plan["filler_count"])
                    self.assertEqual(len({line for line in fillers}), plan["filler_count"])
                    self.assertEqual(len(re.findall(r"^  (?:public int )?[rR]unTarget",
                                                    source, re.M)), 1)
                    if lang == "js":
                        self.assertEqual(len(re.findall(
                            r"^    let n\d{6} = v \+ 1;$", source, re.M)), plan["filler_count"])
                        self.assertEqual(len(re.findall(
                            r"^    this\.pad = r\d{6};$", source, re.M)), plan["filler_count"])
                        self.assertEqual(len(re.findall(
                            r"^    padHelper\(q\d{6}\);$", source, re.M)), plan["filler_count"])
                    else:
                        self.assertEqual(len(re.findall(
                            r"^    int n\d{6} = v \+ 1;$", source, re.M)), plan["filler_count"])
                        self.assertEqual(len(re.findall(
                            r"^    this\.pad = r\d{6};$", source, re.M)), plan["filler_count"])
                        self.assertEqual(len(re.findall(
                            r"^    PadHelper\(q\d{6}\);$", source, re.M)), plan["filler_count"])
                    seen_target_lines[pos] = plan["target_method_start_line"]
                self.assertLess(seen_target_lines["head"], seen_target_lines["middle"])
                self.assertLess(seen_target_lines["middle"], seen_target_lines["tail"])

    def test_low_density_diagnostics(self):
        for lang in ("js", "cs"):
            for size in (0.05, 1):
                plan = B.plan_target_file(lang, size, "middle", low_density=True)
                source = (B.make_target_js if lang == "js" else B.make_target_cs)(
                    0, size, "middle", low_density=True)
                self.assertTrue(plan["low_density"])
                self.assertEqual(plan["filler_count"], 0)
                self.assertEqual(len(source.encode("utf8")), plan["actual_bytes"])
                self.assertEqual(plan["actual_bytes"], plan["target_bytes"])
                self.assertEqual(source.count("\n"), plan["total_lines"])
                lines = source.splitlines()
                self.assertTrue("runTarget" in lines[plan["target_method_start_line"] - 1]
                                or "RunTarget" in lines[plan["target_method_start_line"] - 1])
                self.assertIn("this.out = ", lines[plan["target_op_line"] - 1])
                self.assertGreater(plan["target_method_start_line"], 1)
                self.assertGreater(plan["pre_comment_bytes"], 0)
                self.assertGreater(plan["post_comment_bytes"], 0)

    def test_target_workspace_writes_one_source_file_and_metadata(self):
        with tempfile.TemporaryDirectory() as td:
            meta = B.generate_target_workspace(Path(td), "js", 0.05, "head")
            files = sorted(p.relative_to(td).as_posix()
                           for p in Path(td).rglob("*") if p.is_file())
            self.assertEqual(files, [meta["path"]])
            self.assertEqual(meta["entry"], meta["path"] + "::Case.runTarget")
            self.assertTrue(meta["target_op_id"].startswith("op:" + meta["path"] + ":"))
            self.assertEqual(meta["source_bytes"], Path(td, meta["path"]).stat().st_size)
            low = B.generate_target_workspace(Path(td) / "low", "cs", 0.05, "middle",
                                               low_density=True)
            self.assertTrue(low["low_density"])
            self.assertIn("lowdensity", low["path"])
            self.assertEqual(low["entry"], low["path"] + "::Case.RunTarget")

    def test_anti_spin_layout_matches_backend_g3_target_positions(self):
        source = B.make_70k_source()
        meta = B.anti_spin_metadata()
        self.assertEqual(source.count("\n"), 70029)
        self.assertEqual(meta["total_lines"], 70029)
        self.assertEqual(meta["primary_ops_total"], 70000)
        expected_ids = [
            "op:spin.js:L4:C5:write:1",
            "op:spin.js:L15008:C5:write:1",
            "op:spin.js:L30011:C5:write:1",
            "op:spin.js:L30016:C5:call:1",
            "op:spin.js:L45020:C5:call:1",
            "op:spin.js:L60023:C5:call:1",
        ]
        self.assertEqual([s["anomaly_op_id"] for s in meta["scenarios"]], expected_ids)
        self.assertEqual(meta["const_variant"]["changed_op_id"],
                         "op:spin.js:L65028:C5:write:1")
        self.assertEqual(meta["const_variant"]["representative_line"], 60028)
        self.assertEqual(source.count("this.value = "), 40000)
        self.assertEqual(source.count("    helper_spin("), 30000)
        self.assertIn("this.value = Math.min(0, 99);", source)
        self.assertIn("helper_spin(5000, 99);", source)
        self.assertIn("this.value = 7777;", source)
        cs_source = B.make_70k_cs_source()
        cs_meta = B.anti_spin_cs_metadata()
        self.assertEqual(cs_source.count("\n"), cs_meta["total_lines"])
        self.assertEqual(cs_meta["primary_ops_total"], 70000)
        self.assertEqual(cs_source.count("this.value = "), 40000)
        self.assertEqual(cs_source.count("    SpinHelper.HelperSpin("), 30000)
        self.assertEqual(cs_meta["const_variant"]["changed_value"], "7777")


class NegativeFixtureTests(unittest.TestCase):
    def test_negative_spec_covers_required_classes_and_generators(self):
        spec = B.build_negative_spec()
        self.assertEqual(spec["schema"], B.SCHEMA_NEGATIVE_SPEC)
        areas = set(spec["areas"])
        for area in ("B3.2-1", "B3.2-2", "B3.2-3", "B3.2-4", "B3.2-5",
                     "B3.2-6", "B4.2"):
            self.assertIn(area, areas)
        self.assertGreaterEqual(spec["case_count"], 30)
        for key, ids in spec["required_b32_six_classes"].items():
            self.assertTrue(ids, key)
            for cid in ids:
                self.assertIn(cid, {c["id"] for c in spec["cases"]}, (key, cid))
        for key, ids in spec["required_b42_assertions"].items():
            self.assertTrue(ids, key)
        id_set = {c["id"] for c in spec["cases"]}
        self.assertEqual(len(id_set), len(spec["cases"]))
        for case in spec["cases"]:
            self.assertTrue(case["check_rule"])
            self.assertTrue(case["must_fail_if"])
            if case.get("generator"):
                self.assertTrue(callable(getattr(B, case["generator"], None)),
                                case["generator"])
        required_snippets = {
            "b32-4-and-rhs", "b32-4-or-rhs", "b32-4-switch-context",
            "b32-4-loop-context", "b32-5-truncated-local-record",
            "b32-5-replace-version", "b32-5-lost-block", "b32-5-cancel-publish",
            "b32-6-page-400", "b32-6-page-1225", "b32-6-page-2160",
            "b32-6-old-260-limit", "b42-anti-spin-inspect-budget",
            "b42-anti-spin-workload-proof", "b42-csharp-twin",
            "b42-build-budget", "b42-original-g3-retained",
        }
        self.assertTrue(required_snippets <= id_set,
                        sorted(required_snippets - id_set))

    def test_closure_and_conditional_generators(self):
        for lang in ("js", "cs"):
            for variant in ("modify", "removed", "shadow", "escape"):
                case = B.make_closure_case(lang, variant)
                self.assertTrue(case["source"])
                err = _syntax_error(case["source"], lang)
                if err is not None:
                    self.assertFalse(err, (lang, variant))
                if variant in ("modify", "escape"):
                    self.assertTrue(case["must_not_unique"], (lang, variant))
                else:
                    self.assertFalse(case["must_not_unique"], (lang, variant))
            for variant in ("keep", "negate", "force", "and_rhs", "or_rhs",
                            "switch", "loop"):
                case = B.make_conditional_case(lang, variant)
                err = _syntax_error(case["source"], lang)
                if err is not None:
                    self.assertFalse(err, (lang, variant))
                if variant in ("keep", "negate"):
                    self.assertFalse(case["must_not_unique"], (lang, variant))
                else:
                    self.assertTrue(case["must_not_unique"], (lang, variant))
                self.assertTrue(case["check_rule"])

    def test_same_line_lambda_shift_keeps_byte_column(self):
        for lang in ("js", "cs"):
            base = B.make_same_line_lambda_case(lang, False)
            shifted = B.make_same_line_lambda_case(lang, True)
            self.assertEqual(base["target_col"], shifted["target_col"], lang)
            self.assertLess(base["target_line"], shifted["target_line"], lang)
            self.assertIn("中文", shifted["source"])
            self.assertNotIn("中文", base["source"])
            self.assertIn("keep", base["source"])
            self.assertIn("cap", base["source"])
            self.assertIn("this.outVal = x;", base["source"])
            self.assertEqual(base["target_op_id"],
                             "op:%s:L%d:C%d:write:1" % (base["path"], base["target_line"],
                                                      base["target_col"]))
            for item in (base, shifted):
                err = _syntax_error(item["source"], lang)
                if err is not None:
                    self.assertFalse(err, (lang, item["shifted"]))
                lines = item["source"].splitlines()
                raw = lines[item["target_line"] - 1].encode("utf8")
                start = item["target_col"] - 1
                self.assertEqual(raw[start:start + len(b"this.outVal")], b"this.outVal")
                self.assertIn("y", lines[item["non_capturing_parameter"]["line"] - 1])
            # Exactly one lambda captures x (the second), the other uses y.
            grab = [ln for ln in base["source"].splitlines()
                    if "this.outVal = x;" in ln]
            self.assertEqual(len(grab), 1)
            self.assertEqual(grab[0].count("=>"), 2)

    def test_samename_budget_versioned_and_query_state_workspaces(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for lang in ("js", "cs"):
                method = B.make_samename_workspace(root / ("m" + lang), "method", lang)
                self.assertEqual(len(method["files"]), 1)
                self.assertEqual(method["expected_value"], 92)
                script = B.make_samename_workspace(root / ("s" + lang), "script", lang)
                self.assertEqual(len(script["files"]), 2)
                self.assertEqual(script["files"][0].split("/")[0], "a")
                self.assertEqual(script["files"][1].split("/")[0], "b")
            typed = B.make_samename_workspace(root / "type", "type_decl")
            self.assertEqual(typed["files"], ["case_a.cs", "case_b.cs", "types.cs"])
            body_a = (root / "type" / "case_a.cs").read_text()
            body_b = (root / "type" / "case_b.cs").read_text()
            self.assertIn(typed["local_fragment"], body_a)
            self.assertIn(typed["local_fragment"], body_b)
            self.assertIn("Run(Alpha obj)", body_a)
            self.assertIn("Run(Beta obj)", body_b)
            self.assertFalse(typed["local_fragment_changed_bytes"])
            imported = B.make_samename_workspace(root / "imp", "import")
            self.assertEqual(imported["files"], ["case_a.js", "case_b.js",
                                                 "lib_a.js", "lib_b.js"])
            self.assertIn(imported["local_fragment"],
                          (root / "imp" / "case_a.js").read_text())
            self.assertIn(imported["local_fragment"],
                          (root / "imp" / "case_b.js").read_text())
            for lang in ("js", "cs"):
                for n in (400, 1225, 2160):
                    budget = B.make_budget_workspace(root / ("b%s%d" % (lang, n)), n, lang)
                    self.assertEqual(budget["op_count"], n)
                    self.assertEqual(budget["source"].count("this.outVal = "), n)
                    self.assertEqual(budget["first_op_line"], 4)
                    self.assertEqual(budget["last_op_line"], n + 3)
                    self.assertTrue(budget["entry"].startswith(budget["path"] + "::"))
                    if n == 400:
                        err = _syntax_error(budget["source"], lang)
                        if err is not None:
                            self.assertFalse(err)
                version = B.make_versioned_workspace(root / ("v" + lang), 13, lang)
                self.assertEqual(version["value"], 13)
                self.assertIn("this.outVal = 13;", version["source"])
                version2 = B.make_versioned_workspace(root / ("v2" + lang), 92, lang)
                self.assertIn("this.outVal = 92;", version2["source"])
                query = B.make_query_state_workspace(root / ("q" + lang), lang)
                self.assertEqual(len(query["entries"]), 2)
                self.assertTrue(query["entries"][0].startswith(query["path"] + "::"))


@unittest.skipUnless(WORK_DIR is not None,
                     "real work dir not found; set W to a directory containing the three corpora")
class FrozenMaterialsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._td = tempfile.TemporaryDirectory(prefix="r3-b-cases-")
        cls.frozen = Path(cls._td.name)
        t0 = time.monotonic()
        cls.summary = B.freeze_b(cls.frozen, WORK_DIR, B.DEFAULT_SEEDS)
        cls.freeze_seconds = time.monotonic() - t0
        cls.problems = B.validate_frozen(cls.frozen)
        cls.annotations = [json.loads(line) for line in
                           (cls.frozen / "b" / "annotations.jsonl").read_text(
                               encoding="utf8").splitlines() if line.strip()]
        cls.flow = [json.loads(line) for line in
                    (cls.frozen / "b" / "flow-files.jsonl").read_text(
                        encoding="utf8").splitlines() if line.strip()]
        cls.api = json.loads((cls.frozen / "b" / "api-samples.json").read_text(encoding="utf8"))
        cls.perf = json.loads((cls.frozen / "b" / "perf-spec.json").read_text(encoding="utf8"))
        cls.negative = json.loads((cls.frozen / "b" / "negative-spec.json").read_text(
            encoding="utf8"))

    @classmethod
    def tearDownClass(cls):
        cls._td.cleanup()

    def test_freeze_is_fast_valid_and_writes_five_files(self):
        self.assertLess(self.freeze_seconds, 60.0,
                        "freeze should take tens of seconds at most")
        self.assertEqual(self.problems, [])
        self.assertEqual(self.summary["state"], "OK")
        names = sorted(p.name for p in (self.frozen / "b").iterdir())
        self.assertEqual(set(names), {"annotations.jsonl", "api-samples.json",
                                      "flow-files.jsonl", "negative-spec.json",
                                      "perf-spec.json", "freeze-summary.json"})
        self.assertEqual(len(self.annotations), 120)
        self.assertEqual(len(self.flow), 1290)
        self.assertEqual(self.perf["b4_1"]["combination_count"], 18)
        self.assertEqual(self.perf["workload_families_total"], 19)
        self.assertEqual(self.negative["case_count"], self.summary["negative_spec"]["case_count"])
        self.assertEqual(self.summary["schema"], "rb-freeze-summary-1")
        self.assertTrue((self.frozen / "b" / "freeze-summary.json").is_file())
        # No full multi-MiB source is embedded in frozen JSON.
        for path in (self.frozen / "b").iterdir():
            self.assertLess(path.stat().st_size, 4 * 1024 * 1024, path.name)
        self.assertNotIn("m000001(v)", (self.frozen / "b" / "perf-spec.json").read_text())
        self.assertNotIn("helper_spin(0)", (self.frozen / "b" / "perf-spec.json").read_text())

    def test_flow_files_counts_hashes_duplicates_and_rule(self):
        rows = self.flow
        self.assertEqual(len(rows), 1290)
        self.assertEqual([r["parse_index"] for r in rows], list(range(1, 1291)))
        self.assertEqual(collections.Counter(r["corpus"] for r in rows),
                         {"frappe_crosslang": 136, "orchard_small": 273,
                          "orchard_large": 881})
        self.assertEqual(collections.Counter(r["lang"] for r in rows),
                         {"js": 138, "cs": 1152})
        self.assertTrue(all(len(r["sha256"]) == 64 for r in rows))
        self.assertTrue(all(r["bytes"] >= 0 for r in rows))
        self.assertTrue(all(r["rule"] == "flow-equality.py" for r in rows))
        dup = [r for r in rows if not r["independent_sample"]]
        self.assertGreater(len(dup), 0)
        for row in dup:
            self.assertTrue(row["duplicate_peers"])
            self.assertTrue(row["duplicate_group"])
            self.assertIn("duplicate", row["note"])
        self.assertEqual(sum(1 for r in rows if r["same_path_corpora"]),
                         self.summary["flow_files"]["same_path_overlap_rows"])
        # shared S/L files are the same content and must be flagged, not sold as independent
        self.assertEqual(self.summary["flow_files"]["total"], 1290)

    def test_api_samples_cover_strata_and_files(self):
        api = self.api
        rows = api["samples"]
        self.assertGreaterEqual(len(rows), 600)
        self.assertEqual(len({r["id"] for r in rows}), len(rows))
        self.assertEqual(len({r["op_id"] for r in rows}), api["coverage"]["unique_op_ids"])
        self.assertGreaterEqual(api["coverage"]["unique_op_ids"], 600)
        self.assertEqual(len({(r["corpus"], r["op_id"]) for r in rows}), len(rows))
        self.assertEqual(api["selection"]["target"], B.API_SAMPLE_TARGET)
        self.assertEqual(api["selection"]["hash_rule"], B.API_SAMPLE_HASH_RULE)
        for r in rows:
            self.assertEqual(r["op_id"], "op:%s:L%d:C%d:%s:1" % (
                r["path"], r["line"], r["col"], r["kind"]))
            self.assertFalse(r["path"].startswith("/"))
            self.assertIn(r["kind"], ("write", "call", "branch"))
            self.assertEqual(r["category"], r["kind"])
            self.assertTrue(r["selection_reason"])
        # One sample for every file with a candidate in the independent frame.
        self.assertEqual(api["coverage"]["unique_files"],
                         api["denominators"]["files_with_candidates"])
        self.assertEqual(api["coverage"]["per_file_selected"],
                         api["denominators"]["files_with_candidates"])
        # every candidate value bucket is represented in the selected sample
        for dim, cov_key in (("corpus", "by_corpus"), ("lang", "by_lang"),
                             ("category", "by_category"),
                             ("function_size", "by_function_size"),
                             ("position_bucket", "by_position"),
                             ("fallback_hint", "by_fallback_hint")):
            denom_keys = set(api["denominators"]["candidates_by_%s" % (
                "position" if dim == "position_bucket" else
                "fallback_hint" if dim == "fallback_hint" else
                "function_size" if dim == "function_size" else dim)].keys())
            self.assertTrue(denom_keys <= set(api["coverage"][cov_key].keys()),
                            (dim, denom_keys - set(api["coverage"][cov_key].keys())))
        self.assertGreater(api["denominators"]["flow_files_scanned"], 1000)
        self.assertGreater(api["denominators"]["candidates_total"], 600)
        self.assertEqual(api["denominators"]["flow_files_total"], 1290)

    def test_api_sampling_is_deterministic(self):
        again = B.make_api_samples(WORK_DIR, B.DEFAULT_SEEDS)
        self.assertEqual(again["samples"], self.api["samples"])
        self.assertEqual(again["denominators"], self.api["denominators"])
        self.assertEqual(B.make_flow_file_list(WORK_DIR), self.flow)
        self.assertEqual(B.generate_annotations(B.DEFAULT_SEEDS), self.annotations)

    def test_frozen_workspace_and_no_machine_absolute_paths(self):
        home = str(Path.home())
        for name in ("annotations.jsonl", "flow-files.jsonl", "api-samples.json",
                     "perf-spec.json", "negative-spec.json", "freeze-summary.json"):
            text = (self.frozen / "b" / name).read_text(encoding="utf8")
            self.assertNotIn(str(WORK_DIR), text)
            self.assertNotIn(home, text)
            self.assertNotIn("/tmp/", text)
        with tempfile.TemporaryDirectory() as td:
            info = B.make_annotation_workspace(
                self.frozen / "b" / "annotations.jsonl", Path(td))
            self.assertEqual(info["count"], 120)
            self.assertTrue((Path(td) / "annotations" / "js-c-03.js").is_file())
            corrupt = B.make_annotation_workspace(
                self.frozen / "b" / "annotations.jsonl", Path(td) / "c", corrupt=True)
            self.assertEqual(corrupt["count"], 6)

    def test_frozen_perf_and_negative_specs_are_consistent(self):
        perf = self.perf
        self.assertEqual(perf["b4_1"]["combination_count"], 18)
        self.assertEqual(len(perf["b4_1"]["low_density"]), 6)
        self.assertEqual(perf["b4_2"]["primary_ops_total"], 70000)
        self.assertEqual(len(perf["b4_2"]["scenarios"]), 6)
        self.assertEqual(perf["b4_2"]["const_variant"]["changed_line"], 65028)
        self.assertEqual(perf["b4_2"]["const_variant"]["representative_line"], 60028)
        self.assertEqual(perf["b4_2"]["workload_assertions"]["const_slot_value"], "7777")
        self.assertEqual(perf["b4_2"]["workload_assertions"][
            "parsed_independent_sibling_function_bodies_max"], 0)
        self.assertEqual(perf["b4_2"]["required_measurements"]["rounds_min"], 3)
        self.assertTrue(perf["b4_2"]["csharp_twin"]["scenarios"])
        neg = self.negative
        self.assertEqual(neg["schema"], B.SCHEMA_NEGATIVE_SPEC)
        for area in ("B3.2-1", "B3.2-2", "B3.2-3", "B3.2-4", "B3.2-5",
                     "B3.2-6", "B4.2"):
            self.assertIn(area, neg["areas"])
        self.assertTrue(neg["required_b32_six_classes"]["initial13_conditional92"])
        self.assertTrue(neg["required_b42_assertions"]["budgets"])
        self.assertTrue(neg["required_b42_assertions"]["workload_counts_and_targets"])


if __name__ == "__main__":
    unittest.main()
