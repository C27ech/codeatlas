"""R5 review regressions: strict verification, exact C# truth/matching and
the independent Orchard omitted-declaration audit.

The corpus-dependent tests use ``CA_R5_WORK_DIR`` (or the known local corpus
location) and return early when the read-only corpora are unavailable.
"""
from __future__ import annotations

import json
import os
import shutil
import statistics
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CORPUS = Path("/tmp/codeatlas_public_bench_work")
CORPUS = Path(os.environ.get("CA_R5_WORK_DIR", str(DEFAULT_CORPUS)))
FINAL_RUN = ROOT / "research" / "ds_runs" / "20261229-r2-g0-g5"
OLD_RUN = ROOT / "research" / "ds_runs" / "20261229-g0-g5"


def _cb():
    from scripts import check_backend as cb
    return cb


def _audit_module():
    from scripts import backend_orchard_audit as audit
    return audit


def _corpus_orchard_large() -> Path:
    return CORPUS / "orchard_large" / "workspace"


def _has_corpus() -> bool:
    return (_corpus_orchard_large() / "OrchardCore.Modules").is_dir()


class CSharpTruthAndMatchingTests(unittest.TestCase):
    """R5-B: byte-safe text, exact arguments/writes/conditions and one-to-one matching."""

    def test_unicode_byte_offsets_do_not_corrupt_calls_or_writes(self):
        cb = _cb()
        demo = "// 说明\nclass Box { void Run() { Apply(41); this.slot = 9; } }"
        declarations, operations = cb._cs_independent_truth(demo)
        calls = [o for o in operations if o["kind"] == "call"]
        writes = [o for o in operations if o["kind"] == "write"]
        self.assertEqual([o["name"] for o in calls], ["Apply"])
        self.assertEqual(calls[0]["args"], ["41"])
        self.assertEqual([o["lhs"] for o in writes], ["this.slot"])
        self.assertEqual(declarations, [("type", "Box", 2), ("func", "Run", 2)])

    def test_call_arguments_named_literal_and_nested_are_extracted(self):
        cb = _cb()
        source = (
            'namespace N {\n'
            'public class Box {\n'
            '  void Run(int x) {\n'
            '    Apply(41, "a, b", true, name: x, nested: Make(2));\n'
            '  }\n'
            '}\n'
            '}\n'
        )
        _, operations = cb._cs_independent_truth(source)
        apply_op = next(o for o in operations if o["kind"] == "call" and o["name"] == "Apply")
        self.assertEqual(len(apply_op["args"]), 5)
        self.assertEqual(apply_op["args"][0], "41")
        self.assertEqual(apply_op["args"][1], '"a, b"')
        self.assertEqual(apply_op["args"][2], "true")
        self.assertEqual(cb._cs_code_key(apply_op["args"][3]), "name:x")
        self.assertEqual(cb._cs_code_key(apply_op["args"][4]), "nested:Make(2)")
        # Nested invocations are independently visible operations.
        nested = next(o for o in operations if o["kind"] == "call" and o["name"] == "Make")
        self.assertEqual(nested["args"], ["2"])
        self.assertEqual(nested["owner"], "N.Box.Run")

    def test_write_targets_increments_and_same_line_duplicates(self):
        cb = _cb()
        source = (
            'class C {\n'
            '  void Run() {\n'
            '    this.slot = 9; this.slot2 = 10; this.slot++;\n'
            '  }\n'
            '}\n'
        )
        _, operations = cb._cs_independent_truth(source)
        writes = [o for o in operations if o["kind"] == "write"]
        self.assertEqual([o["lhs"] for o in writes], ["this.slot", "this.slot2", "this.slot"])
        self.assertEqual([o["target"] for o in writes], ["slot", "slot2", "slot"])
        self.assertEqual([o["col"] for o in writes], [5, 20, 37])
        self.assertEqual(writes[2]["operator"], "++")

    def test_branch_conditions_and_polarity_are_preserved(self):
        cb = _cb()
        source = (
            'namespace N {\n'
            'public class Box {\n'
            '  void Run(bool ok, int x) {\n'
            '    if (ok) F(1); else F(2);\n'
            '    if (x > 0) { if (ok) { G(1); } else { G(2); } }\n'
            '    bool y = ok ? H(1) : H(2);\n'
            '  }\n'
            '}\n'
            '}\n'
        )
        _, operations = cb._cs_independent_truth(source)
        ifs = [o for o in operations if o["kind"] == "branch" and o["name"] == "if"]
        ternary = [o for o in operations if o["kind"] == "branch" and o["name"] == "ternary"]
        self.assertEqual([o["line"] for o in ifs], [4, 5, 5])
        self.assertEqual(len(ternary), 1)
        self.assertEqual(ternary[0]["test"], "ok")
        f_ops = [o for o in operations if o["kind"] == "call" and o["name"] == "F"]
        self.assertEqual([(c["args"], c["conditions"]) for c in f_ops],
                         [(["1"], [["ok", True]]), (["2"], [["ok", False]])])
        g_ops = [o for o in operations if o["kind"] == "call" and o["name"] == "G"]
        self.assertEqual(g_ops[0]["conditions"], [["x > 0", True], ["ok", True]])
        self.assertEqual(g_ops[1]["conditions"], [["x > 0", True], ["ok", False]])
        h_ops = [o for o in operations if o["kind"] == "call" and o["name"] == "H"]
        self.assertEqual(h_ops[0]["conditions"], [["ok", True]])
        self.assertEqual(h_ops[1]["conditions"], [["ok", False]])
        nested_if = [o for o in operations if o["kind"] == "branch" and o["line"] == 5]
        self.assertIn([["x > 0", True]], [o["conditions"] for o in nested_if])

    def test_owner_is_qualified_and_distinguishes_same_named_members(self):
        cb = _cb()
        source = (
            'namespace N {\n'
            'public class A { public void Run() { Apply(1); } }\n'
            'public class B { public void Run() { Apply(1); } }\n'
            '}\n'
        )
        _, operations = cb._cs_independent_truth(source)
        calls = [o for o in operations if o["kind"] == "call"]
        self.assertEqual(sorted(o["owner"] for o in calls), ["N.A.Run", "N.B.Run"])
        product = [{
            "kind": "call", "line": o["line"], "col": o["col"],
            "function": o["owner"], "callee_name": o["name"],
            "callee_expr": o["callee_expr"], "args": list(o["args"]),
            "condition": [],
        } for o in calls]
        pairs, unmatched = cb._op_match_one_to_one(calls, product)
        self.assertEqual(len(pairs), 2)
        self.assertEqual(unmatched, [])
        wrong_owner = dict(product[0], function="N.C.Run")
        self.assertFalse(cb._op_matches(calls[0], wrong_owner))

    def test_op_match_rejects_wrong_target_and_argument(self):
        cb = _cb()
        self.assertFalse(cb._op_match(
            {"kind": "write", "owner": "Run", "lhs": "this.slot", "line": 7},
            [{"kind": "write", "function": "Box.Run", "line": 7,
              "display": "this.slot2", "source": "this.slot2 = 9;"}]))
        self.assertFalse(cb._op_match(
            {"kind": "call", "owner": "Run", "name": "Apply", "line": 7,
             "arguments": ["41"]},
            [{"kind": "call", "function": "Box.Run", "line": 7,
              "callee_name": "Apply", "source": "Apply(7)"}]))
        self.assertTrue(cb._op_match(
            {"kind": "call", "owner": "Run", "name": "Apply", "line": 7,
             "arguments": ["41"]},
            [{"kind": "call", "function": "Box.Run", "line": 7,
              "callee_name": "Apply", "args": ["41"], "source": "Apply(41)"}]))
        self.assertTrue(cb._op_match(
            {"kind": "write", "owner": "Run", "lhs": "this.slot", "line": 7},
            [{"kind": "write", "function": "Box.Run", "line": 7,
              "display": "this.slot", "source": "this.slot = 9;"}]))

    def test_one_to_one_matching_forbids_double_counting_and_line_duplicates(self):
        cb = _cb()
        truth = [
            {"kind": "write", "owner": "Box.Run", "lhs": "this.slot", "line": 7,
             "col": 5, "conditions": []},
            {"kind": "write", "owner": "Box.Run", "lhs": "this.slot", "line": 7,
             "col": 21, "conditions": []},
        ]
        product = [
            {"kind": "write", "function": "N.Box.Run", "line": 7, "col": 5,
             "display": "this.slot", "source": "this.slot = 1", "condition": []},
            {"kind": "write", "function": "N.Box.Run", "line": 7, "col": 21,
             "display": "this.slot", "source": "this.slot = 2", "condition": []},
        ]
        pairs, unmatched = cb._op_match_one_to_one(truth, product)
        self.assertEqual(len(pairs), 2)
        self.assertEqual(unmatched, [])
        # Only one product instance: it can satisfy at most one truth.
        pairs1, unmatched1 = cb._op_match_one_to_one(truth, product[:1])
        self.assertEqual(len(pairs1), 1)
        self.assertEqual(len(unmatched1), 1)
        # Same line but swapped columns must pair with the matching columns.
        pairs_col, _ = cb._op_match_one_to_one(truth, list(reversed(product)))
        self.assertEqual([(t["col"], p["col"]) for t, p in pairs_col],
                         [(5, 5), (21, 21)])

    def test_rename_move_constant_scope_and_polarity_mutations_do_not_match(self):
        cb = _cb()
        truth = {
            "kind": "call", "name": "Apply", "owner": "N.Box.Run",
            "line": 7, "col": 5, "args": ["41"], "callee_expr": "Apply",
            "conditions": [["ok", True]],
        }
        product = {
            "kind": "call", "line": 7, "col": 5, "function": "N.Box.Run",
            "callee_name": "Apply", "callee_expr": "Apply", "args": ["41"],
            "condition": ["ok"],
        }
        self.assertTrue(cb._op_matches(truth, product))
        self.assertFalse(cb._op_matches(truth, dict(product, callee_name="Apply2", callee_expr="Apply2")))
        self.assertFalse(cb._op_matches(truth, dict(product, line=8)))
        self.assertFalse(cb._op_matches(truth, dict(product, args=["7"])))
        self.assertFalse(cb._op_matches(truth, dict(product, function="N.Box.Run2")))
        self.assertFalse(cb._op_matches(truth, dict(product, condition=["!(ok)"])))
        self.assertFalse(cb._op_matches(truth, dict(product, condition=["ok", "extra"])))
        # Scope mutation in truth also fails against the old product owner.
        renamed_scope = dict(truth, owner="N.Other.Run")
        self.assertFalse(cb._op_matches(renamed_scope, product))

    def test_decl_match_allows_span_for_attributes_and_qualified_generic_names(self):
        cb = _cb()
        entities = [
            {"kind": "type", "name": "IAsyncOptions",
             "raw_name": "Microsoft.Extensions.Options.IAsyncOptions",
             "line": 7, "span": {"start_line": 7, "end_line": 9}},
            {"kind": "type", "name": "IDocumentManager",
             "raw_name": "OrchardCore.Documents.IDocumentManager",
             "line": 8, "span": {"start_line": 8, "end_line": 9}},
            {"kind": "type", "name": "LocalizationStateDocument",
             "raw_name": "OrchardCore.ContentLocalization.Services.LocalizationStateDocument",
             "line": 5, "span": {"start_line": 5, "end_line": 5}},
        ]
        self.assertTrue(cb._decl_match(("type", "IAsyncOptions", 9), entities))
        self.assertTrue(cb._decl_match(("type", "Microsoft.Extensions.Options.IAsyncOptions", 9), entities))
        self.assertTrue(cb._decl_match(
            ("type", "IDocumentManager<TDocumentStore, TDocument>", 8), entities))
        self.assertTrue(cb._decl_match(
            ("type", "OrchardCore.ContentLocalization.Services.LocalizationStateDocument", 5), entities))
        self.assertFalse(cb._decl_match(("type", "OtherType", 9), entities))
        self.assertFalse(cb._decl_match(("func", "IAsyncOptions", 9), entities))
        # span containment must not match a name that is not the entity's name
        self.assertFalse(cb._decl_match(("type", "SomethingElse", 8), entities))

    def test_fine_grained_operation_statistics(self):
        cb = _cb()
        truth = [
            {"kind": "call", "name": "Apply", "owner": "N.Box.Run", "line": 4,
             "col": 5, "args": ["41"], "callee_expr": "Apply", "conditions": []},
            {"kind": "call", "name": "Apply", "owner": "N.Box.Run", "line": 5,
             "col": 5, "args": ["7"], "callee_expr": "Apply", "conditions": []},
            {"kind": "write", "name": "slot", "lhs": "this.slot", "target": "slot",
             "owner": "N.Box.Run", "line": 6, "col": 5, "conditions": []},
            {"kind": "branch", "name": "if", "test": "ok", "owner": "N.Box.Run",
             "line": 7, "col": 5, "conditions": [], "loop": False},
        ]
        product = [
            {"kind": "call", "line": 4, "col": 5, "function": "N.Box.Run",
             "callee_name": "Apply", "callee_expr": "Apply", "args": ["41"], "condition": []},
            {"kind": "call", "line": 5, "col": 5, "function": "N.Box.Run",
             "callee_name": "Apply", "callee_expr": "Apply", "args": ["99"], "condition": []},
            {"kind": "write", "line": 6, "col": 5, "function": "N.Box.Run",
             "display": "this.slot", "source": "this.slot = 42", "condition": []},
            {"kind": "branch", "line": 7, "col": 5, "function": "N.Box.Run",
             "branch_kind": "if", "test": "ok", "value": "ok", "condition": []},
        ]
        stats = cb._score_operations(truth, product)
        self.assertEqual(stats["truth"], 4)
        self.assertEqual(stats["matched"], 3)
        by_kind = stats["by_kind"]
        self.assertEqual(by_kind["call"]["truth"], 2)
        self.assertEqual(by_kind["call"]["matched"], 1)
        self.assertEqual(by_kind["write"]["matched"], 1)
        self.assertEqual(by_kind["branch"]["matched"], 1)
        slots = stats["call_argument_slots"]
        self.assertEqual(slots["truth_calls"], 2)
        self.assertEqual(slots["matched_calls"], 1)
        self.assertEqual(slots["truth_slots"], 2)
        self.assertEqual(slots["matched_slots"], 1)
        bindings = stats["bindings_owners"]
        self.assertEqual(bindings["truth_ops"], 4)
        self.assertEqual(bindings["matched_owner"], 3)

    def test_negated_conditions_lambda_scope_field_writes_and_owners(self):
        cb = _cb()
        # Lead review counterexample: truth base itself starts with '!'.
        truth = {"kind": "call", "name": "Where", "owner": "C.Run", "line": 4,
                 "col": 9, "args": ["pred"], "callee_expr": "contentTypes.Where",
                 "conditions": [["!string.IsNullOrEmpty(stereotype)", True]]}
        product = {"kind": "call", "line": 4, "col": 9, "function": "C.Run",
                   "callee_name": "Where", "callee_expr": "contentTypes.Where",
                   "args": ["pred"],
                   "condition": ["!string.IsNullOrEmpty(stereotype)"]}
        self.assertTrue(cb._op_matches(truth, product))
        self.assertFalse(cb._op_matches(truth, dict(product, condition=["string.IsNullOrEmpty(stereotype)"])))
        double_neg = dict(truth, conditions=[["!x", False]])
        self.assertTrue(cb._op_matches(double_neg, dict(product, condition=["!(!x)"])))
        self.assertTrue(cb._op_matches(double_neg, dict(product, condition=["x"])))
        self.assertFalse(cb._op_matches(double_neg, dict(product, condition=["!x"])))
        # Guard from the defining method does not leak into lambda bodies.
        source = (
            'namespace N;\n'
            'public class C {\n'
            '  int field;\n'
            '  void Run(int param) {\n'
            '    int local = 0;\n'
            '    local = 1; param = 2; field = 3;\n'
            '    var o = new Other { Name = "x" };\n'
            '    if (!string.IsNullOrEmpty(s)) { Items.Where(x => x.Check()); }\n'
            '  }\n'
            '  void M(int x) { A(); }\n'
            '  void M(string s) { B(); }\n'
            '}\n'
        )
        _, operations = cb._cs_independent_truth(source)
        writes = [o for o in operations if o["kind"] == "write"]
        self.assertEqual([(w["line"], w["lhs"]) for w in writes], [(6, "field")])
        where = next(o for o in operations if o["kind"] == "call" and o["name"] == "Where")
        self.assertEqual(where["conditions"], [["!string.IsNullOrEmpty(s)", True]])
        check = next(o for o in operations if o["kind"] == "call" and o["name"] == "Check")
        self.assertEqual(check["conditions"], [])
        self.assertTrue(check["owner"].endswith("<lambda_expression@8:49>"))
        a = next(o for o in operations if o["kind"] == "call" and o["name"] in ("A", "B"))
        owners = {o["name"]: o["owner"] for o in operations
                  if o["kind"] == "call" and o["name"] in ("A", "B")}
        self.assertEqual(owners["A"], "N.C.M")
        self.assertEqual(owners["B"], "N.C.M@11:3")
        # Field/property initializer call outside any callable has product owner <module>.
        module_source = (
            'namespace N;\n'
            'public class C {\n'
            '  int x = Compute();\n'
            '  Action a = () => Helper();\n'
            '}\n'
        )
        _, module_ops = cb._cs_independent_truth(module_source)
        self.assertEqual(next(o for o in module_ops if o["name"] == "Compute")["owner"], "<module>")
        self.assertEqual(next(o for o in module_ops if o["name"] == "Helper")["owner"], "N.C.a")


class OrchardOmittedAuditTests(unittest.TestCase):
    """R5-C: independent manual audit of declaration-less Orchard failures."""

    def test_manual_type_candidates_cover_semicolon_forms(self):
        audit = _audit_module()
        source = (
            'using X;\n'
            '\n'
            'namespace N.Services;\n'
            '\n'
            '[Obsolete("x")]\n'
            '[AttributeUsage(AttributeTargets.Class)]\n'
            'public sealed class AttrDoc : Attribute;\n'
            '\n'
            'public interface IOpen;\n'
            'public sealed class OpenFeature : IOpen;\n'
            '\n'
            'internal interface IInternal : IBase;\n'
            '\n'
            'public interface IGeneric<TStore, TDoc> : IGeneric<TDoc>\n'
            'where TStore : IStore where TDoc : class, new();\n'
        )
        candidates = audit.manual_type_candidates(source)
        by_name = {c["name"]: c for c in candidates}
        self.assertEqual(set(by_name), {"AttrDoc", "IOpen", "OpenFeature", "IInternal", "IGeneric"})
        self.assertEqual(by_name["AttrDoc"]["line"], 7)
        self.assertEqual(by_name["AttrDoc"]["kind"], "class")
        self.assertEqual(by_name["AttrDoc"]["visibility"], "public")
        self.assertTrue(by_name["AttrDoc"]["attribute_prefixed"])
        self.assertEqual(by_name["IInternal"]["visibility"], "internal")
        self.assertEqual(by_name["IGeneric"]["generic_params"], "<TStore, TDoc>")
        self.assertIn("where TStore", by_name["IGeneric"]["tail"])
        self.assertTrue(by_name["IGeneric"]["generic_where_semicolon"])
        self.assertEqual(by_name["AttrDoc"]["namespace"], "N.Services")
        self.assertTrue(by_name["AttrDoc"]["trailing_semicolon"])

    def test_manifest_assembly_attribute_only_has_no_declaration(self):
        audit = _audit_module()
        source = (
            'using OrchardCore.Modules.Manifest;\n'
            '[assembly: Module(Name = "X")]\n'
            '[assembly: Feature(Id = "Y")]\n'
        )
        self.assertEqual(audit.manual_type_candidates(source), [])
        self.assertTrue(audit.is_manifest_assembly_only(source))

    def test_synthetic_audit_classifies_gaps_and_denominators(self):
        audit = _audit_module()
        files = {
            "plain.cs": (
                'namespace N;\n'
                'public class PlainDoc : Document;\n'
            ),
            "attr.cs": (
                'namespace N;\n'
                '[AttributeUsage(AttributeTargets.Class)]\n'
                'public sealed class AttrDoc : Attribute;\n'
            ),
            "internal.cs": (
                'namespace N;\n'
                'internal interface IInternal : IBase;\n'
            ),
            "generic.cs": (
                'namespace N;\n'
                'public interface IGeneric<TStore, TDoc> : IGeneric<TDoc>\n'
                'where TStore : IStore where TDoc : class, new();\n'
            ),
            "Manifest.cs": (
                'using OrchardCore.Modules.Manifest;\n'
                '[assembly: Module(Name = "X")]\n'
            ),
        }
        errors = [[name, 1, "empty_brackets"] for name in files]
        product_entities = {
            "plain.cs": [{"kind": "type", "name": "PlainDoc", "raw_name": "N.PlainDoc",
                          "line": 2, "span": {"start_line": 2, "end_line": 2}}],
            "attr.cs": [{"kind": "type", "name": "AttrDoc", "raw_name": "N.AttrDoc",
                         "line": 2, "span": {"start_line": 2, "end_line": 3}}],
            "internal.cs": [{"kind": "type", "name": "IInternal", "raw_name": "N.IInternal",
                             "line": 2, "span": {"start_line": 2, "end_line": 2}}],
            "generic.cs": [{"kind": "type", "name": "IGeneric", "raw_name": "N.IGeneric",
                            "line": 2, "span": {"start_line": 2, "end_line": 3}}],
            "Manifest.cs": [],
        }
        audit_doc = audit.build_omitted_audit(errors, lambda path: files[path],
                                              product_entities=product_entities)
        summary = audit_doc["summary"]
        self.assertEqual(summary["omitted_files"], 5)
        self.assertEqual(summary["files_with_candidates"], 4)
        self.assertEqual(summary["candidate_declarations"], 4)
        self.assertEqual(summary["plain_public_candidates"], 1)
        self.assertEqual(summary["attribute_prefixed_candidates"], 1)
        self.assertEqual(summary["internal_semicolon_interfaces"], 1)
        self.assertEqual(summary["generic_where_interfaces"], 1)
        self.assertEqual(summary["manifest_assembly_only_files"], 1)
        self.assertEqual(summary["parse_missing_grammar_files"], 4)
        self.assertEqual(summary["parse_missing_grammar_candidates"], 4)
        self.assertEqual(summary["product_qualified_name_only_candidates"], 4)
        self.assertEqual(summary["scoring_attribute_start_line_candidates"], 1)
        self.assertEqual(summary["scoring_visibility_internal_candidates"], 1)
        self.assertEqual(summary["scoring_generic_name_candidates"], 1)
        self.assertEqual(summary["primary_category_counts"], {
            "product_qualified_name_only": 1, "attribute_start_line": 1,
            "visibility_internal": 1, "generic_name": 1,
            "manifest_no_type_excluded": 1,
        })
        self.assertEqual(summary["cause_counts"]["manifest_assembly_only_excluded"], 1)
        self.assertEqual(summary["revised_denominator_delta"], 4)
        self.assertEqual(summary["excluded_files"], 1)
        self.assertEqual(summary["omitted_product_recovered_files"], 4)
        by_path = {row["path"]: row for row in audit_doc["files"]}
        self.assertFalse(by_path["Manifest.cs"]["included_in_revised_denominator"])
        self.assertTrue(by_path["attr.cs"]["included_in_revised_denominator"])
        self.assertTrue(by_path["attr.cs"]["candidates"][0]["product"]["recovered"])
        self.assertTrue(by_path["generic.cs"]["candidates"][0]["product"]["recovered"])
        self.assertEqual(by_path["attr.cs"]["candidates"][0]["line"], 3)
        self.assertEqual(by_path["attr.cs"]["candidates"][0]["owner"], "N")

    def test_known_corpus_audit_denominators_and_recovery(self):
        if not _has_corpus():
            return
        cb = _cb()
        audit = _audit_module()
        root = _corpus_orchard_large()
        fixture = json.loads((ROOT / "research" / "DS_BACKEND_388f870" /
                              "orchard_failures.json").read_text(encoding="utf8"))
        info = fixture["corpora"]["orchard_large"]
        # Independent source-only audit first.
        structural = audit.audit_corpus(root, "orchard_large")
        s0 = structural["summary"]
        self.assertEqual(s0["omitted_files"], 98)
        self.assertEqual(s0["files_with_candidates"], 97)
        self.assertEqual(s0["manual_public_rule_files"], 93)
        self.assertEqual(s0["manual_public_rule_candidates"], 96)
        self.assertEqual(s0["candidate_declarations"], 100)
        self.assertEqual(s0["plain_public_candidates"], 90)
        self.assertEqual(s0["attribute_prefixed_candidates"], 5)
        self.assertEqual(s0["generic_single_line_candidates"], 1)
        self.assertEqual(s0["internal_semicolon_interfaces"], 2)
        self.assertEqual(s0["generic_where_interfaces"], 2)
        self.assertEqual(s0["generic_candidates_total"], 3)
        self.assertEqual(s0["manifest_assembly_only_files"], 1)
        self.assertEqual(s0["original_denominator"], 783)
        self.assertEqual(s0["revised_denominator"], 880)
        # Now add product observations for the 98 omitted files only.
        from codeatlas.pipeline import build_snapshot
        omitted = [row["path"] for row in structural["files"]]
        with tempfile.TemporaryDirectory(prefix="r5-audit-") as td:
            copy_root = Path(td) / "src"
            for rel in omitted:
                dst = copy_root / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(root / rel, dst)
            snap = build_snapshot(copy_root)
            entities = cb._entity_index(snap)
        full = audit.audit_corpus(root, "orchard_large", product_entities=entities)
        sf = full["summary"]
        self.assertEqual(sf["omitted_product_recovered_files"], 97)
        self.assertEqual(sf["products_with_type_structure"], 97)
        self.assertEqual(sf["product_qualified_name_only_candidates"], 100)
        self.assertEqual(sf["scoring_attribute_start_line_candidates"], 5)
        self.assertEqual(sf["scoring_visibility_internal_candidates"], 2)
        self.assertEqual(sf["scoring_generic_name_candidates"], 3)
        self.assertEqual(sf["excluded_files"], 1)

    def test_truth_revision_reports_six_files_and_zero_review_changes(self):
        if not _has_corpus():
            return
        cb = _cb()
        fixture = json.loads((ROOT / "research" / "DS_BACKEND_388f870" /
                              "orchard_failures.json").read_text(encoding="utf8"))
        info = fixture["corpora"]["orchard_large"]
        diff = cb._orchard_truth_revision(_corpus_orchard_large(), info)
        self.assertEqual(diff["failure_files"], 881)
        self.assertEqual(diff["changed_failure_files"], 6)
        self.assertEqual(diff["review_files"], 72)
        self.assertEqual(diff["changed_review_files"], 0)
        self.assertEqual(len(diff["changed_paths"]), 6)


class VerifyStrictnessTests(unittest.TestCase):
    """R5-A: strict plans/perf/baseline/suite verification and tamper rejection."""

    def test_plans_are_checked_per_record_sql_params_and_index_family(self):
        cb = _cb()
        plans, checks, _checks_by_id = _plan_fixture()
        self.assertEqual(cb._verify_plans_records(plans, checks), [])
        # Review attack: replace the plan with a full table scan.
        tampered = json.loads(json.dumps(plans))
        tampered[0]["plan"] = ["SCAN ca_node"]
        tampered[0]["scan"] = False
        problems = cb._verify_plans_records(tampered, checks)
        self.assertTrue(any("SCAN" in p for p in problems), problems)
        # SQL template substitution / parameter count mismatch.
        tampered = json.loads(json.dumps(plans))
        tampered[0]["sql"] = tampered[0]["sql"].replace("ca_node", "ca_operation")
        problems = cb._verify_plans_records(tampered, checks)
        self.assertTrue(any("sql" in p.lower() for p in problems), problems)
        tampered = json.loads(json.dumps(plans))
        tampered[0]["params"] = [1, 2]
        problems = cb._verify_plans_records(tampered, checks)
        self.assertTrue(any("param" in p.lower() for p in problems), problems)
        # Missing, duplicate and forbidden TEMP B-TREE plans.
        problems = cb._verify_plans_records(plans[1:], checks)
        self.assertTrue(any("missing plan" in p.lower() for p in problems), problems)
        dup = plans + [json.loads(json.dumps(plans[0]))]
        problems = cb._verify_plans_records(dup, checks)
        self.assertTrue(any("duplicate plan" in p.lower() for p in problems), problems)
        tampered = json.loads(json.dumps(plans))
        target = next(r for r in tampered if r["id"] == "entity_part_order_browse")
        target["plan"] = target["plan"] + ["USE TEMP B-TREE FOR ORDER BY"]
        target["temp_btree"] = True
        problems = cb._verify_plans_records(tampered, checks)
        self.assertTrue(any("TEMP B-TREE" in p for p in problems), problems)
        # Recorded check actuals must match recomputation.
        bad_checks = json.loads(json.dumps(checks))
        row = next(c for c in bad_checks if c["id"] == "G4-plans-no-full-scan")
        row["actual"]["scanned"] = [["fake", "SCAN"]]
        problems = cb._verify_plans_records(plans, bad_checks)
        self.assertTrue(any("check actual mismatch" in p for p in problems), problems)

    def test_benchmark_records_require_unique_raw_data_counts_rss_p95_and_calls(self):
        cb = _cb()
        perf, checks = _benchmark_fixture()
        self.assertEqual(cb._verify_benchmark_records(perf, checks), [])
        # Review attack: 20k write peak 999 MiB on the stages copy.
        t = json.loads(json.dumps(perf))
        row = next(r for r in t if r["kind"] == "benchmark_20001")
        row["stages"]["indexed_build"]["peak_mib"] = 999
        problems = cb._verify_benchmark_records(t, checks)
        self.assertTrue(any("write_peak_mib" in p for p in problems), problems)
        # Removing the 20k record and duplicating the 50k record both fail.
        t = [r for r in perf if r["kind"] != "benchmark_20001"]
        problems = cb._verify_benchmark_records(t, checks)
        self.assertTrue(any("benchmark_20001" in p for p in problems), problems)
        t = json.loads(json.dumps(perf))
        t.append(json.loads(json.dumps(next(r for r in t if r["kind"] == "benchmark_50000"))))
        problems = cb._verify_benchmark_records(t, checks)
        self.assertTrue(any("duplicate" in p.lower() and "benchmark_50000" in p for p in problems), problems)
        # 50k counts must be exact; read thresholds enforced from raw data.
        t = json.loads(json.dumps(perf))
        row = next(r for r in t if r["kind"] == "benchmark_50000")
        row["raw_json"][0]["functions"] = 99999
        problems = cb._verify_benchmark_records(t, checks)
        self.assertTrue(any("benchmark_50000" in p for p in problems), problems)
        t = json.loads(json.dumps(perf))
        row = next(r for r in t if r["kind"] == "benchmark_20001")
        row["raw_json"][1]["p95_ms"]["locate"] = 9.5
        problems = cb._verify_benchmark_records(t, checks)
        self.assertTrue(any("locate" in p for p in problems), problems)
        t = json.loads(json.dumps(perf))
        row = next(r for r in t if r["kind"] == "benchmark_20001")
        row["raw_json"][1]["forbidden_calls"] = 1
        problems = cb._verify_benchmark_records(t, checks)
        self.assertTrue(any("forbidden_calls" in p for p in problems), problems)

    def test_baseline_compare_rounds_medians_ratios_and_absolute_thresholds(self):
        cb = _cb()
        runs, summary, checks = _baseline_fixture()
        self.assertEqual(cb._verify_baseline_compare_records(runs + [summary], checks), [])
        # Median/ratio tamper: fake summary and check actual while runs stay raw.
        t_runs = json.loads(json.dumps(runs))
        t_summary = json.loads(json.dumps(summary))
        t_summary["metrics"]["write_peak_mib"]["new"] = 200.0
        t_summary["ratios"]["write_peak_mib"] = 0.9
        problems = cb._verify_baseline_compare_records(t_runs + [t_summary], checks)
        self.assertTrue(any("summary" in p.lower() or "ratio" in p.lower() for p in problems), problems)
        # Round order/duplicate tamper.
        bad_runs = json.loads(json.dumps(runs))
        bad_runs[1]["which"] = "base"
        problems = cb._verify_baseline_compare_records(bad_runs + [summary], checks)
        self.assertTrue(any("round" in p.lower() or "alternat" in p.lower() for p in problems), problems)
        dup = json.loads(json.dumps(runs))
        dup[1]["round"] = dup[0]["round"]
        problems = cb._verify_baseline_compare_records(dup + [summary], checks)
        self.assertTrue(any("round" in p.lower() for p in problems), problems)
        # Raw data mismatch: run field changed without raw_json.
        bad_runs = json.loads(json.dumps(runs))
        bad_runs[0]["write_peak_mib"] = 999
        problems = cb._verify_baseline_compare_records(bad_runs + [summary], checks)
        self.assertTrue(any("write_peak_mib" in p or "raw" in p.lower() for p in problems), problems)
        # Ratio > 1.25 or absolute thresholds must reject even with consistent
        # raw data, summary and checks (recomputed).
        for mutate in ("ratio", "absolute_peak", "absolute_db"):
            bad_runs = json.loads(json.dumps(runs))
            raw = json.loads(json.dumps(runs[1]["data"]))
            if mutate == "ratio":
                for idx in (1, 3, 5):
                    bad_runs[idx]["data"][0]["peak_mib"] = 300.0
                    bad_runs[idx]["write_peak_mib"] = 300.0
            elif mutate == "absolute_peak":
                for idx in (1, 3, 5):
                    bad_runs[idx]["data"][0]["peak_mib"] = 450.0
                    bad_runs[idx]["write_peak_mib"] = 450.0
            else:
                for idx in range(6):
                    after = bad_runs[idx]["db_files_after_checkpoint"]
                    after["files"] = {k: v for k, v in after["files"].items()}
                    after["persistent_bytes"] = 90 * 1048576
                    after["persistent_mib"] = 90.0
                    bad_runs[idx]["persistent_bytes"] = after["persistent_bytes"]
                    bad_runs[idx]["persistent_mib"] = 90.0
            recomputed = cb._recompute_baseline_compare(bad_runs, t_summary)
            bad_summary = dict(t_summary, metrics=recomputed["medians"],
                               ratios=recomputed["ratios"],
                               absolute_ok=recomputed["rounds_ok"],
                               write_peak_ok=recomputed["peak_ok"],
                               build_time_ok=recomputed["time_ok"],
                               passed=recomputed["passed"])
            bad_checks = _checks_from_actuals(cb._baseline_compare_check_actuals(bad_runs, recomputed))
            problems = cb._verify_baseline_compare_records(bad_runs + [bad_summary], bad_checks)
            self.assertTrue(problems, mutate)

    def test_stress_hooks_search_and_call_counts(self):
        cb = _cb()
        perf, checks = _support_fixture()
        self.assertEqual(cb._verify_support_perf_records(perf, checks), [])
        # Stress P95 / error tamper.
        t = json.loads(json.dumps(perf))
        stress = next(r for r in t if r["kind"] == "stress_20001")
        stress["categories"]["peers"]["p95_ms"] = 99.0
        problems = cb._verify_support_perf_records(t, checks)
        self.assertTrue(any("stress" in p.lower() for p in problems), problems)
        # Full-read hook counts must be zero.
        t = json.loads(json.dumps(perf))
        hook = next(r for r in t if r["kind"] == "failure_hooks" and
                    r["phase"] == "first_open_stream_db")
        hook["counts"]["get_snapshot_raw"] = 1
        problems = cb._verify_support_perf_records(t, checks)
        self.assertTrue(any("hook" in p.lower() or "count" in p.lower() for p in problems), problems)
        # Search perf must be complete and consistent with samples.
        t = json.loads(json.dumps(perf))
        sp = next(r for r in t if r["kind"] == "search_perf_literal_high_selectivity")
        sp["p95_ms"] = 0.01
        problems = cb._verify_support_perf_records(t, checks)
        self.assertTrue(any("search" in p.lower() for p in problems), problems)
        # Deleting a required hook phase.
        t = [r for r in perf if not (r.get("kind") == "failure_hooks" and
                                     r.get("phase") == "legacy_readonly")]
        problems = cb._verify_support_perf_records(t, checks)
        self.assertTrue(any("hook" in p.lower() for p in problems), problems)

    def test_sanitized_temp_commands_keep_benchmark_basename_verifiable(self):
        cb = _cb()
        runs, summary, checks = _baseline_fixture()
        runs[0]["command"] = [
            "python3", "-B",
            "/var/folders/ab/T/r5-baseline-123/baseline-src/scripts/"
            "benchmark_large_workspace.py",
            "20001", "--padding-kib", "0", "--indexed", "--db",
            "/tmp/r5-baseline-123/atlas.sqlite3",
        ]
        sanitized = cb._sanitize_tree(runs + [summary])
        command = sanitized[0]["command"]
        self.assertNotIn("/var/folders", json.dumps(sanitized))
        self.assertNotIn("/tmp/", json.dumps(sanitized))
        command_text = " ".join(str(part) for part in command)
        self.assertIn("benchmark_large_workspace.py", command_text)
        self.assertIn("<TMP>/atlas.sqlite3", command_text)
        self.assertEqual(cb._verify_baseline_compare_records(sanitized, checks), [])

    def test_suite_log_parser_handles_docstrings_skips_failures_and_wrapping(self):
        cb = _cb()
        log = (
            "noise line\n"
            "test_a (mod.Cls)\n"
            "Line one docstring ... ok\n"
            "test_b (mod.Cls) ... ok\n"
            "test_c (mod.Cls) ... skipped 'not supported'\n"
            "test_d (tests.mod.Cls.test_d) ... FAIL\n"
            "\n"
            "----------------------------------------------------------------------\n"
            "Ran 4 tests in 1.2s\n"
            "\n"
            "FAILED (failures=1, skipped=1)\n"
            "EXIT_CODE=1\n"
        )
        parsed = cb._parse_unittest_log(log)
        self.assertEqual(parsed["ran"], 4)
        self.assertEqual(parsed["exit_code"], 1)
        self.assertFalse(parsed["ok"])
        self.assertEqual(parsed["failed"], 1)
        self.assertEqual(parsed["skipped"], 1)
        self.assertEqual(parsed["executed_ids"],
                         ["mod.Cls.test_a", "mod.Cls.test_b", "mod.Cls.test_c",
                          "tests.mod.Cls.test_d"])
        self.assertEqual(parsed["statuses"], {
            "mod.Cls.test_a": "ok", "mod.Cls.test_b": "ok",
            "mod.Cls.test_c": "skipped", "tests.mod.Cls.test_d": "FAIL",
        })
        passed = cb._parse_unittest_log(
            "test_a (mod.Cls)\nDocstring ... ok\ntest_b (mod.Cls) ... ok\n"
            "Ran 2 tests in 0.1s\n\nOK\nEXIT_CODE=0\n"
        )
        self.assertTrue(passed["ok"])
        self.assertEqual(passed["failed"], 0)
        self.assertEqual(passed["skipped"], 0)

    def test_suite_verification_requires_baseline_ids_executed_without_skip(self):
        cb = _cb()
        baseline = ["mod.Cls.test_a", "mod.Cls.test_b", "mod.Cls.test_c"]
        log = (
            "test_a (mod.Cls)\nDocstring ... ok\n"
            "test_b (mod.Cls) ... ok\n"
            "test_c (mod.Cls) ... ok\n"
            "test_new (mod.Cls) ... ok\n"
            "Ran 4 tests in 0.1s\n\nOK\n"
            "EXIT_CODE=0\n"
        )
        parsed = cb._parse_unittest_log(log)
        summary_suite = {k: parsed[k] for k in (
            "ran", "ok", "skipped", "failed", "exit_code", "executed_ids_count",
            "baseline_missing")}
        check_actual = dict(summary_suite)
        self.assertEqual(cb._verify_suite_records(
            log, baseline, summary_suite, check_actual, ran=4), [])
        # Deleted baseline test id (count still says 4): reject.
        tampered = log.replace("test_c (mod.Cls) ... ok\n", "test_fake (mod.Cls) ... ok\n")
        p = cb._parse_unittest_log(tampered)
        problems = cb._verify_suite_records(tampered, baseline, summary_suite, check_actual, ran=4)
        self.assertTrue(any("baseline" in x.lower() for x in problems), problems)
        # Skipped baseline test: reject even though 'Ran' matches.
        tampered = log.replace("test_c (mod.Cls) ... ok", "test_c (mod.Cls) ... skipped 'x'")
        p = cb._parse_unittest_log(tampered)
        summary_skip = {k: p[k] for k in summary_suite}
        problems = cb._verify_suite_records(tampered, baseline, summary_skip, summary_skip, ran=4)
        self.assertTrue(any("skip" in x.lower() for x in problems), problems)
        # Failing result or nonzero exit: reject.
        tampered = log.replace("test_b (mod.Cls) ... ok", "test_b (mod.Cls) ... FAIL")
        p = cb._parse_unittest_log(tampered)
        summary_fail = {k: p[k] for k in summary_suite}
        problems = cb._verify_suite_records(tampered, baseline, summary_fail, summary_fail, ran=4)
        self.assertTrue(any("fail" in x.lower() or "error" in x.lower() for x in problems), problems)
        tampered = log.replace("EXIT_CODE=0", "EXIT_CODE=1")
        problems = cb._verify_suite_records(tampered, baseline, summary_suite, check_actual, ran=4)
        self.assertTrue(any("exit" in x.lower() for x in problems), problems)
        # Summary/check record must agree with parsed suite.log.
        bad_summary = dict(summary_suite, executed_ids_count=3)
        problems = cb._verify_suite_records(log, baseline, bad_summary, check_actual, ran=4)
        self.assertTrue(any("suite summary" in x.lower() or "summary" in x.lower() for x in problems), problems)

    def test_review_attacks_rejected_on_current_final_evidence_when_present(self):
        summary_path = FINAL_RUN / "summary.json"
        if not summary_path.is_file():
            return
        cb = _cb()
        summary = json.loads(summary_path.read_text(encoding="utf8"))
        # If the final directory is mid-regeneration (for example a second
        # `--gate all` run rewriting suite.log), do not race the writer.
        for name, digest in (summary.get("digests") or {}).items():
            candidate = FINAL_RUN / name
            if candidate.is_file() and cb.sha256_file(candidate) != digest:
                return
        check_path = FINAL_RUN / "checks.jsonl"
        if not check_path.is_file():
            return
        check_ids = {c.get("id") for c in
                     [json.loads(l) for l in check_path.read_text(
                         encoding="utf8").splitlines() if l.strip()]}
        if "G4-baseline-compare-rounds" not in check_ids:
            return
        self.assertEqual(cb.verify_output(FINAL_RUN), [])
        for mode in ("plan_scan", "peak_999"):
            with tempfile.TemporaryDirectory(prefix="r5-attack-") as td:
                dst = Path(td) / "out"
                shutil.copytree(FINAL_RUN, dst)
                if mode == "plan_scan":
                    name = "plans.jsonl"
                    rows = [json.loads(l) for l in (dst / name).read_text(encoding="utf8").splitlines() if l.strip()]
                    rows[0]["plan"] = ["SCAN ca_node"]
                    (dst / name).write_text("".join(
                        json.dumps(r, ensure_ascii=False, separators=(",", ":"),
                                   sort_keys=True) + "\n" for r in rows), encoding="utf8")
                else:
                    name = "perf.jsonl"
                    rows = [json.loads(l) for l in (dst / name).read_text(encoding="utf8").splitlines() if l.strip()]
                    item = next(r for r in rows if r.get("kind") == "benchmark_20001")
                    item["stages"]["indexed_build"]["peak_mib"] = 999
                    (dst / name).write_text("".join(
                        json.dumps(r, ensure_ascii=False, separators=(",", ":"),
                                   sort_keys=True) + "\n" for r in rows), encoding="utf8")
                cb._tamper_resign(dst, name)
                problems = cb.verify_output(dst)
                self.assertTrue(problems, mode)


# ---------------------------------------------------------------------------
# Fixture builders for verify tests (using the verifier's pure recomputations)
# ---------------------------------------------------------------------------

def _checks_from_actuals(actuals: dict) -> list:
    return [{"id": cid, "gate": "G4", "status": "PASS", "expected": None,
             "actual": actual, "evidence": None, "command": None}
            for cid, actual in actuals.items()]


def _plan_fixture():
    cb = _cb()
    specs = cb._plan_expectations()
    plans = []
    for pid, spec in specs.items():
        params = [1 if t == "int" else "s" for t in spec["param_types"]]
        plans.append({
            "id": pid, "sql": spec["sql"], "params": params,
            "access_scope": spec["scope"], "family": spec["family"],
            "required_plan_tokens": list(spec["required_plan_tokens"]),
            "ordered_no_temp": bool(spec["ordered_no_temp"]),
            "part_param": params[0] if spec["part_scoped"] else None,
            "scan": False, "temp_btree": bool(spec.get("allow_temp_btree")),
            "rows": 1, "expected_rows_nonempty": True,
            "rows_sha256": "0" * 64, "note": "fixture",
            "source": "fixture",
        })
        if spec["ordered_no_temp"]:
            plans[-1]["rows_sorted"] = True
        if spec["part_scoped"]:
            plans[-1]["all_rows_in_part"] = True
    # Plans sample values are generic; verification only checks tokens/family.
    sample_plan = {
        "entity_part_order_browse": ["SEARCH ca_node USING INDEX ca_node_part_pos (part=?)"],
        "operation_part_order_browse_limit2000": ["SEARCH ca_operation USING INDEX ca_operation_part_pos (part=?)"],
        "entity_part_order_unbounded": ["SEARCH ca_node USING INDEX ca_node_part_pos (part=?)"],
        "operation_part_order_unbounded": ["SEARCH ca_operation USING INDEX ca_operation_part_pos (part=?)"],
        "operation_line_window_annotate": ["SEARCH ca_operation USING INDEX ca_operation_part_pos (part=? AND line>? AND line<?)"],
        "browse_entities_page_bounded": ["SEARCH f USING PRIMARY KEY (sid=?)",
                                         "SEARCH n USING INDEX ca_node_part_pos (part=?)",
                                         "USE TEMP B-TREE FOR ORDER BY"],
        "path_rows_enumeration": ["SEARCH f USING PRIMARY KEY (sid=?)",
                                  "SEARCH n USING INDEX ca_node_part_pos (part=?)",
                                  "USE TEMP B-TREE FOR FOR GROUP BY" if False else "USE TEMP B-TREE FOR GROUP BY",
                                  "USE TEMP B-TREE FOR ORDER BY"],
        "fn_span_at_line": ["SEARCH s USING PRIMARY KEY (part=? AND line<?)",
                            "SEARCH n USING PRIMARY KEY (id=? AND part=?)",
                            "USE TEMP B-TREE FOR LAST 4 TERMS OF ORDER BY"],
        "reverse_callers_distinct": ["SEARCH f USING PRIMARY KEY (sid=?)",
                                     "SEARCH u USING COVERING INDEX ca_part_use (part=? AND subject=?)",
                                     "SEARCH o USING PRIMARY KEY (id=? AND part=?)",
                                     "SEARCH n USING PRIMARY KEY (id=? AND part=?)",
                                     "USE TEMP B-TREE FOR DISTINCT"],
    }
    for row in plans:
        if row["id"] in sample_plan:
            row["plan"] = sample_plan[row["id"]]
            continue
        tokens = row["required_plan_tokens"]
        if tokens:
            row["plan"] = [f"SEARCH t USING INDEX {tokens[0]} (part=?)"]
        else:
            row["plan"] = ["SEARCH t USING PRIMARY KEY (id=?)"]
        if row["temp_btree"]:
            row["plan"].append("USE TEMP B-TREE FOR ORDER BY")
    actuals = cb._plan_check_actuals(plans)
    checks = _checks_from_actuals(actuals)
    # Real-SQL-observed check is validated by the perf/support verifier; add a
    # consistent record here so the plans list is complete.
    checks.append({"id": "G4-plans-real-sql-observed", "gate": "G4",
                   "status": "PASS", "expected": None,
                   "actual": {"observed": {}, "browse_source_observed": True},
                   "evidence": None, "command": None})
    return plans, checks, {c["id"]: c for c in checks}


def _benchmark_record(count, functions, operations, relations, peak, first, p95,
                      prefix_p95=0.9, read_peak=18.0, forbidden=0, samples=101,
                      seconds=20.0, exit_code=0, timed_out=False):
    build = {
        "stage": "indexed_build", "files": count, "functions": functions,
        "operations": operations, "relations": relations, "peak_mib": peak,
        "seconds": {"build_and_publish": seconds},
    }
    query = {
        "stage": "indexed_query", "files": count, "samples_per_op": samples,
        "forbidden_calls": forbidden, "peak_mib": read_peak, "passed": True,
        "first_ms": first, "p95_ms": p95, "prefix_p95_ms": prefix_p95,
        "open_ms": 0.04,
    }
    data = [build, query]
    main_bytes = int(70 * 1048576) if count == 20001 else int(150 * 1048576)
    after = {
        "files": {"atlas.sqlite3": main_bytes, "atlas.sqlite3-wal": 0,
                  "atlas.sqlite3-shm": 32768},
        "persistent_bytes": main_bytes,
        "persistent_mib": round(main_bytes / 1048576.0, 3),
        "persistent_without_shm": {"atlas.sqlite3": main_bytes},
        "main_bytes": main_bytes, "wal_bytes": 0, "shm_bytes": 32768,
        "shm_excluded_from_persistent": True,
    }
    return {
        "kind": f"benchmark_{count}", "gate": "G4",
        "command": ["python3", "-B", "scripts/benchmark_large_workspace.py",
                    str(count), "--padding-kib", "0", "--indexed", "--db", "/tmp/x"],
        "returncode": exit_code, "timed_out": timed_out, "seconds": seconds,
        "stages": {"indexed_build": build, "indexed_query": query},
        "raw_json": data, "stderr_tail": "",
        "db_files_before_checkpoint": after, "db_files_after_checkpoint": after,
        "persistent_bytes_after_checkpoint": main_bytes,
        "system_cache_cleared": False, "note": "fixture",
    }


def _benchmark_fixture():
    cb = _cb()
    first = {"compare": 1.0, "inspect": 2.0, "locate": 3.0, "trace": 1.0}
    p95 = {"compare": 0.5, "inspect": 0.6, "locate": 4.0, "trace": 0.7}
    perf = [
        _benchmark_record(20001, 40002, 100005, 160008, 200.0, first, p95),
        _benchmark_record(50000, 100000, 250000, 400000, 300.0, first, p95),
    ]
    actuals = {}
    for row in perf:
        actuals.update(cb._benchmark_check_actuals(row))
    return perf, _checks_from_actuals(actuals)


def _baseline_record(round_no, which, peak, seconds, function_count=40002):
    build = {
        "stage": "indexed_build", "files": 20001, "functions": function_count,
        "operations": 100005, "relations": 160008, "peak_mib": peak,
        "seconds": {"build_and_publish": seconds},
    }
    query = {
        "stage": "indexed_query", "files": 20001, "samples_per_op": 101,
        "forbidden_calls": 0, "peak_mib": 18.0, "passed": True,
        "first_ms": {"compare": 1.0, "inspect": 2.0, "locate": 3.0, "trace": 1.0},
        "p95_ms": {"compare": 0.5, "inspect": 0.6, "locate": 4.0, "trace": 0.7},
        "prefix_p95_ms": 0.9, "open_ms": 0.04,
    }
    after = {
        "files": {"atlas.sqlite3": 60 * 1048576, "atlas.sqlite3-wal": 0,
                  "atlas.sqlite3-shm": 32768},
        "persistent_bytes": 60 * 1048576, "persistent_mib": 60.0,
        "persistent_without_shm": {"atlas.sqlite3": 60 * 1048576},
        "main_bytes": 60 * 1048576, "wal_bytes": 0, "shm_bytes": 32768,
        "shm_excluded_from_persistent": True,
    }
    return {
        "kind": "baseline_compare_run", "gate": "G4", "round": round_no,
        "which": which, "returncode": 0, "timed_out": False,
        "build_seconds": seconds, "write_peak_mib": peak,
        "persistent_mib": 60.0, "persistent_bytes": 60 * 1048576,
        "wal_bytes": 0, "data": [build, query],
        "command": ["python3", "-B", "scripts/benchmark_large_workspace.py",
                    "20001", "--padding-kib", "0", "--indexed", "--db", "/tmp/y"],
        "db_files_after_checkpoint": after, "system_cache_cleared": False,
    }


def _baseline_summary(runs, recomputed):
    base_runs = [r for r in runs if r["which"] == "base"]
    new_runs = [r for r in runs if r["which"] == "new"]
    return {
        "kind": "baseline_compare_summary", "gate": "G4",
        "baseline_commit": "388f870ceabc0f7896ea78deed51568ddf929218",
        "rounds": len(runs), "order": [r["which"] for r in runs],
        "base_runs": [{k: r[k] for k in ("round", "write_peak_mib", "build_seconds", "persistent_mib")}
                      for r in base_runs],
        "new_runs": [{k: r[k] for k in ("round", "write_peak_mib", "build_seconds", "persistent_mib")}
                     for r in new_runs],
        "metrics": recomputed["medians"], "ratios": recomputed["ratios"],
        "thresholds": {"max_ratio": 1.25, "max_write_peak_mib": 400.0,
                       "max_persistent_mib": 80.0, "files": 20001,
                       "functions": 40002, "operations": 100005, "relations": 160008},
        "absolute_ok": recomputed["rounds_ok"],
        "write_peak_ok": recomputed["peak_ok"],
        "build_time_ok": recomputed["time_ok"],
        "passed": recomputed["passed"],
        "system_cache_cleared": False,
        "note": "fixture",
    }


def _baseline_fixture():
    cb = _cb()
    specs = [("base", 200.0, 20.0), ("new", 210.0, 21.0)] * 3
    runs = []
    for idx, (which, peak, seconds) in enumerate(specs, 1):
        runs.append(_baseline_record(idx, which, peak, seconds))
    recomputed = cb._recompute_baseline_compare(runs, None)
    summary = _baseline_summary(runs, recomputed)
    checks = _checks_from_actuals(cb._baseline_compare_check_actuals(runs, recomputed))
    return runs, summary, checks


def _support_fixture():
    cb = _cb()
    perf = []
    # Four failure-hook phases, all zero counts.
    zero_counts = {"get_snapshot_raw": 0, "snapshot_pages.decode": 0,
                   "snapshot_pages.read_block": 0, "stream_build.replay": 0}
    calls = [{"call": f"api{i}", "ok": True, "ms": 0.1, "summary": {}} for i in range(3)]
    perf.append({"kind": "failure_hooks", "gate": "G4", "phase": "first_open_stream_db",
                 "counts": dict(zero_counts), "calls": calls, "raw_storage": "ca-stream-1"})
    perf.append({"kind": "failure_hooks", "gate": "G4", "phase": "legacy_readonly",
                 "counts": dict(zero_counts), "calls": calls, "storage": "single_blob",
                 "tables_unchanged": True})
    perf.append({"kind": "failure_hooks", "gate": "G4", "phase": "writable_migration_old_snapshot",
                 "counts": dict(zero_counts), "calls": calls})
    perf.append({"kind": "failure_hooks", "gate": "G4", "phase": "republished_after_migration",
                 "counts": dict(zero_counts), "calls": calls,
                 "stats": {"files": 7, "functions": 11, "operations": 11, "relations": 36,
                           "claims": 0, "fields": 3, "failed_files": 0, "parse_errors": 0,
                           "partial_files": 0, "languages": ["csharp", "javascript"]},
                 "rebuild": {"mode": "stream"}})
    perf.append({"kind": "paths_no_decompress", "gate": "G4", "counts": {
        "block_decodes": 0, "iter_source_lines": 0, "paths": 7, "read_line_window": 0,
        "reconstruct_source": 0, "scoped_paths": 6, "sorted": True,
        "zlib_bytes": 0, "zlib_calls": 0, "full_read_counts": dict(zero_counts)}})
    perf.append({"kind": "sql_trace", "gate": "G4", "statements": 610,
                 "observed_families": {
                     "browse_source": True, "coverage": True, "edges": True,
                     "node_key": True, "operation_key": True, "peers_name": True,
                     "shape_fallback": True, "statements": 610, "suffix_tail": True,
                     "use_subject": True},
                 "sample": ["SELECT 1"]})
    # Stress: five categories x 100 samples.
    cats = {}
    for name in ("peers", "context_3_lines", "evidence", "compare_functions", "compare_files"):
        samples = [1.0] * 100
        cats[name] = {"samples_ms": samples,
                      "n": 100, "p50_ms": 1.0, "p95_ms": 1.0,
                      "max_ms": 1.0, "min_ms": 1.0,
                      "errors": [], "error_count": 0, "shape_bad": [],
                      "shape_bad_count": 0}
    perf.append({"kind": "stress_20001", "gate": "G4", "files": 20001,
                 "samples_per_category": 100,
                 "full_read_counts": dict(zero_counts),
                 "categories": cats,
                 "targets": {"functions": 200, "files": 200},
                 "system_cache_cleared": False})
    # Search frozen inputs and four performance records.
    perf.append({"kind": "search_frozen_inputs", "gate": "G4", "files": 17,
                 "specs": 136, "sha256": "a" * 64, "bytes": 1280511})
    search_specs = [
        ("search_perf_literal_high_selectivity", "CROSS_BLOCK_ALPHA", "literal"),
        ("search_perf_literal_common", "alpha", "literal"),
        ("search_perf_regex_arbitrary", "(?i)alpha[_a-z]*", "regex"),
        ("search_perf_regex_rare", "CROSS_[A-Z_]+", "regex"),
    ]
    for kind, pattern, mode in search_specs:
        samples = [1.5] * 20
        perf.append({"kind": kind, "gate": "G4", "pattern": pattern, "mode": mode,
                     "repeats": 20, "samples_ms": samples, "n": 20,
                     "p50_ms": 1.5, "p95_ms": 1.5, "max_ms": 1.5, "min_ms": 1.5,
                     "hits": 1, "complete": True, "total": 1,
                     "examined_parts": 4, "examined_lines": 6872,
                     "decompressed_bytes": 1280511, "note": "fixture"})
    actuals = cb._support_check_actuals(perf)
    return perf, _checks_from_actuals(actuals)


if __name__ == "__main__":
    unittest.main()
