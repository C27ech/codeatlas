"""Regression tests for independent review findings (docs/review/README.md)."""
from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from codeatlas import pipeline
from codeatlas.engine import analyze_entry
from codeatlas.frontends.python_frontend import parse as pyparse
from codeatlas.search import search_snapshot

ROOT = Path(__file__).resolve().parents[1]


class BooleanAndBindingTests(unittest.TestCase):
    def test_python_and_or_short_circuit_three_operands(self):
        cases = [
            ("True and False and True", "false"),
            ("False or True or False", "true"),
            ("False and True and True", "false"),
            ("True or False or False", "true"),
            ("0 or 9 or 4", "9"),
            ("7 or 8 or 9", "7"),
            ("7 and 8 and 9", "9"),
        ]
        for expr, expected in cases:
            with self.subTest(expr=expr):
                prog = pyparse("def f() -> int:\n    return %s\n" % expr)
                r = analyze_entry(prog, "f")
                self.assertEqual(r["result"], expected)
                self.assertEqual(r["status"], "modeled")

    def test_boolean_symbolic_expression_is_not_folded_to_literal(self):
        prog = pyparse("def f(a: bool, b: bool, c: bool) -> int:\n    return 1 if (a and b and c) else 0\n")
        r = analyze_entry(prog, "f")
        self.assertEqual(r["status"], "modeled")
        self.assertNotIn("returns_constant", r["behavior_tags"])
        self.assertIn("a && b && c", r["result"])

    def test_local_definition_shadows_builtin_max(self):
        prog = pyparse(
            "def max(x: int, y: int) -> int:\n    return x - y\n\n"
            "def use() -> int:\n    return max(2, 5)\n"
        )
        r = analyze_entry(prog, "use")
        self.assertEqual((r["status"], r["result"]), ("modeled", "-3"))
        self.assertTrue(any(c["callee_name"] == "max" and c["caller"] == "use" for c in r["calls"]))

    def test_module_import_named_max_shadows_builtin_through_import_resolution(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "tools.py").write_text("def max(x: int, y: int) -> int:\n    return x - y\n", encoding="utf-8")
            (base / "app.py").write_text("from tools import max\ndef use() -> int:\n    return max(2, 5)\n", encoding="utf-8")
            snap = pipeline.build_snapshot(base, mode="full")
            use = next(e for e in snap["entities"] if e["id"] == "fn:app.py:use")
            self.assertEqual((use["status"], use["result"]), ("modeled", "-3"))


class PredicateDisplayTests(unittest.TestCase):
    def test_less_than_and_greater_than_are_distinct_in_display(self):
        neg = analyze_entry(pyparse("def f(x: int) -> int:\n    return 3 if x < 0 else 5\n"), "f")
        pos = analyze_entry(pyparse("def f(x: int) -> int:\n    return 3 if x > 0 else 5\n"), "f")
        self.assertNotEqual(neg["result"], pos["result"])
        self.assertIn("< 0", neg["result"])
        self.assertIn("> 0", pos["result"])
        self.assertNotIn("compare(x, 0)", neg["result"] + pos["result"])
        self.assertEqual(neg["status"], "modeled")
        self.assertEqual(pos["status"], "modeled")


class StateBarrierTests(unittest.TestCase):
    SOURCE = (
        "from dataclasses import dataclass\n"
        "@dataclass\n"
        "class Tank:\n"
        "    fuel: int\n\n"
        "def charge(t: Tank, d: int, hook: 'Rule') -> int:\n"
        "    old = t.fuel\n"
        "    hook(d)\n"
        "    n = max(0, old - d)\n"
        "    t.fuel = n\n"
        "    return n\n"
    )

    def test_intervening_unknown_call_blocks_pre_store_decrease_claim(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "fuel.py").write_text(self.SOURCE, encoding="utf-8")
            snap = pipeline.build_snapshot(base, mode="full")
            write = next(o for o in snap["operations"] if o["kind"] == "write" and o.get("display") == "t.fuel")
            claims = [c for c in snap["claims"] if c["subject"] == write["id"] and c["predicate"] in ("strict_decrease", "non_increasing")]
            self.assertTrue(claims)
            for c in claims:
                self.assertEqual(c["strength"], "conditional")
                self.assertEqual(c["coverage"], "partial")
                self.assertTrue(c["unknowns"])
                self.assertEqual(c["scope"].get("comparison_basis"), "captured_read")
                self.assertIn("读取时旧值", " ".join(c["scope"].get("condition") or []))
                self.assertIn("不能断言相对写回前当前值", c["summary"])
            fn = next(e for e in snap["entities"] if e["id"] == "fn:fuel.py:charge")
            self.assertNotIn("strict_decrease", fn["behavior_tags"])
            self.assertIn("decrease_relative_to_captured_read", fn["behavior_tags"])
            self.assertEqual(fn["status"], "partial")
            # The write formula and the external effect remain visible instead of being deleted.
            self.assertEqual(write["new_value"], "max(0, (t.fuel - d))")
            effects = [c for c in snap["claims"] if c["subject"] == "fn:fuel.py:charge"
                       and c["predicate"] == "external_effect"]
            self.assertTrue(any("hook(d)" in str(c.get("value")) for c in effects))

    def test_no_intervening_call_keeps_closed_f02_claim(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source = self.SOURCE.replace("    hook(d)\n", "")
            (base / "fuel.py").write_text(source, encoding="utf-8")
            snap = pipeline.build_snapshot(base, mode="full")
            write = next(o for o in snap["operations"] if o["kind"] == "write" and o.get("display") == "t.fuel")
            strict = next(c for c in snap["claims"] if c["subject"] == write["id"] and c["predicate"] == "strict_decrease")
            self.assertEqual(strict["coverage"], "closed")
            self.assertEqual(strict["unknowns"], [])
            fn = next(e for e in snap["entities"] if e["id"] == "fn:fuel.py:charge")
            self.assertIn("strict_decrease", fn["behavior_tags"])


class CrossFileImportTests(unittest.TestCase):
    def test_explicit_from_import_is_inlined_and_call_edge_is_recorded(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "a.py").write_text("def fee(n: int) -> int:\n    return n * 2\n", encoding="utf-8")
            (base / "b.py").write_text(
                "from a import fee\n\ndef pay(n: int) -> int:\n    return fee(n)\n", encoding="utf-8"
            )
            snap = pipeline.build_snapshot(base, mode="full")
            pay = next(e for e in snap["entities"] if e["id"] == "fn:b.py:pay")
            self.assertEqual((pay["status"], pay["result"]), ("modeled", "(n * 2)"))
            call_rels = [r for r in snap["relations"] if r["type"] == "CALLS" and r["source"].startswith("op:b.py:")
                         and r["target"] == "fn:a.py:fee"]
            self.assertTrue(call_rels)
            # Same-file form yields the same normal return expression under the same preconditions.
            (base / "b.py").write_text("def fee(n: int) -> int:\n    return n * 2\n\ndef pay(n: int) -> int:\n    return fee(n)\n", encoding="utf-8")
            snap2 = pipeline.build_snapshot(base, mode="full")
            pay2 = next(e for e in snap2["entities"] if e["id"] == "fn:b.py:pay")
            claims = lambda s: sorted((c["predicate"], c["value"], c["strength"])
                                      for c in s["claims"] if c["subject"] == "fn:b.py:pay" and c["predicate"] == "normal_return")
            self.assertEqual(claims(snap), claims(snap2))

    def test_incremental_cache_invalidates_importing_entry_when_dependency_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "a.py").write_text("def fee(n: int) -> int:\n    return n * 2\n", encoding="utf-8")
            (base / "b.py").write_text("from a import fee\n\ndef pay(n: int) -> int:\n    return fee(n)\n", encoding="utf-8")
            (base / "c.py").write_text("def steady(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
            cache = {}
            s1 = pipeline.build_snapshot(base, mode="full", analysis_cache=cache)
            self.assertEqual(next(e for e in s1["entities"] if e["id"] == "fn:b.py:pay")["result"], "(n * 2)")
            (base / "a.py").write_text("def fee(n: int) -> int:\n    return n * 3\n", encoding="utf-8")
            s2 = pipeline.build_snapshot(base, mode="incremental", analysis_cache=cache,
                                         snapshot_id="s2", seq=2, label="inc")
            pay = next(e for e in s2["entities"] if e["id"] == "fn:b.py:pay")
            self.assertEqual(pay["result"], "(n * 3)")
            self.assertGreater(s2["rebuild"]["reused_functions"], 0)

    def test_relative_import_within_package(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            pkg = base / "pkg"
            pkg.mkdir()
            (pkg / "__init__.py").write_text("", encoding="utf-8")
            (pkg / "a.py").write_text("def fee(n: int) -> int:\n    return n + n\n", encoding="utf-8")
            (pkg / "b.py").write_text("from .a import fee\n\ndef pay(n: int) -> int:\n    return fee(n)\n", encoding="utf-8")
            snap = pipeline.build_snapshot(base, mode="full")
            pay = next(e for e in snap["entities"] if e["id"] == "fn:pkg/b.py:pay")
            self.assertEqual((pay["status"], pay["result"]), ("modeled", "(n * 2)"))


class AssemblyInputAndMappingTests(unittest.TestCase):
    def test_auto_discovered_assembly_has_no_fabricated_addresses_and_keeps_transfers(self):
        text = (ROOT / "fixtures/asm/arm64_O2.s").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "trial.s").write_text(text, encoding="utf-8")
            snap = pipeline.build_snapshot(base, mode="full")
            self.assertEqual(len(snap["builds"]), 1)
            self.assertEqual(len([e for e in snap["entities"] if e["kind"] == "function"]), 9)
            self.assertGreater(sum(1 for r in snap["relations"] if r["type"] == "TRANSFERS_TO"), 0)
            # No listing -> no machine addresses may be invented.
            asm_ops = [o for o in snap["operations"] if o.get("language") == "assembly"]
            self.assertTrue(asm_ops)
            self.assertTrue(all(o.get("address") is None and o.get("address_hex") is None for o in asm_ops))
            self.assertTrue(all(o["id"].startswith("op:asm:trial:") and ":L" in o["id"] for o in asm_ops))
            self.assertFalse([r for r in snap["relations"] if r["type"] == "MAPS_TO"])

    def test_explicit_no_listing_arm64_o0_keeps_context_transfer_edges(self):
        text = (ROOT / "fixtures/asm/arm64_O0.s").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "t.s").write_text(text, encoding="utf-8")
            (base / "codeatlas.config.json").write_text(json.dumps({
                "sources": [], "assembly_files": [{"path": "t.s", "architecture": "arm64", "optimization": "O0"}]
            }), encoding="utf-8")
            snap = pipeline.build_snapshot(base, mode="full")
            rels = [r for r in snap["relations"] if r["type"] == "TRANSFERS_TO"]
            self.assertGreaterEqual(len(rels), 10)
            same = [r for r in rels if r.get("scope", {}).get("entry") == "same_result"]
            targets = {r["target"] for r in same}
            self.assertEqual(targets, {"asm:t:twice", "asm:t:sum"})
            self.assertTrue(all(r["source"].startswith("op:asm:t:apply:L38") for r in same))
            calls = [r for r in snap["relations"] if r["type"] == "CALLS"]
            self.assertTrue(any(r["target"] == "asm:t:apply" and r.get("scope", {}).get("entry") == "same_result" for r in calls))

    def test_stale_source_mapping_is_isolated_but_assembly_still_analysed(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            shutil.copy2(ROOT / "dispatch.c", base / "dispatch.c")
            shutil.copy2(ROOT / "codeatlas.config.json", base / "codeatlas.config.json")
            shutil.copytree(ROOT / "fixtures", base / "fixtures")
            # Source changed without rebuilding the committed assembly/object files.
            src = (base / "dispatch.c").read_text(encoding="utf-8").replace("return x * 2u;", "return x * 3u;", 1)
            (base / "dispatch.c").write_text(src, encoding="utf-8")
            snap = pipeline.build_snapshot(base, mode="full")
            builds = {b["id"]: b for b in snap["builds"]}
            self.assertTrue(builds)
            self.assertTrue(all(not b["source_verified"] for b in builds.values()))
            self.assertTrue(all(not b["source_hash_matches"] for b in builds.values()))
            self.assertFalse([r for r in snap["relations"] if r["type"] == "MAPS_TO"])
            self.assertTrue(any(d["code"] == "asm-source-hash-mismatch" for d in snap["diagnostics"]))
            src_twice = next(e for e in snap["entities"] if e["id"] == "fn:dispatch.c:twice")
            self.assertEqual(src_twice["result"], "(x * 3)")
            asm_twice = next(e for e in snap["entities"] if e["id"] == "asm:arm64-o2:twice")
            self.assertEqual(asm_twice["status"], "modeled")
            self.assertEqual(asm_twice["result"], "(arg0 * 2)")  # independent assembly, no source signature
            self.assertEqual(asm_twice["build_id"], "arm64-o2")

    def test_matching_hashes_keep_maps_to_edges(self):
        snap = pipeline.build_snapshot(ROOT, mode="full")
        self.assertTrue(all(b["source_verified"] for b in snap["builds"]))
        maps = [r for r in snap["relations"] if r["type"] == "MAPS_TO"]
        self.assertGreater(len(maps), 0)
        self.assertEqual(len({r["target"] for r in maps}), len(maps))


class StructuralGraphAndLookupTests(unittest.TestCase):
    SOURCE = (
        "class Box:\n"
        "    def show(self, x):\n"
        "        return helper(x)\n\n"
        "def helper(x):\n"
        "    return x + 1\n\n"
        "def outer(x):\n"
        "    def inner(y):\n"
        "        return helper(y)\n"
        "    return inner(x)\n"
    )

    def test_untyped_method_and_nested_functions_remain_structural_nodes_with_candidate_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "a.py").write_text(self.SOURCE, encoding="utf-8")
            snap = pipeline.build_snapshot(base, mode="full")
            ids = {e["id"]: e for e in snap["entities"] if e["kind"] == "function"}
            for fid in ("fn:a.py:helper", "fn:a.py:Box.show", "fn:a.py:outer", "fn:a.py:outer.inner"):
                self.assertIn(fid, ids)
            for fid in ("fn:a.py:Box.show", "fn:a.py:outer.inner"):
                self.assertEqual(ids[fid]["status"], "unknown")
                self.assertIn("structural_only", ids[fid]["behavior_tags"])
                self.assertFalse(ids[fid]["is_entry_candidate"])
            call_ops = [o for o in snap["operations"] if o["kind"] == "call" and o.get("language") == "python"]
            targeted = [o for o in call_ops if any(t.get("name") == "helper" for t in (o.get("targets") or []))]
            self.assertEqual({o["entity_id"] for o in targeted}, {"fn:a.py:Box.show", "fn:a.py:outer.inner"})
            rels = [r for r in snap["relations"] if r["type"] == "CALLS" and r["target"] == "fn:a.py:helper"]
            self.assertEqual({r["source"] for r in rels}, {o["id"] for o in targeted})
            self.assertTrue(all(r["certainty"] == "candidate" and r["qualifiers"]["verified"] is False
                                for r in rels))

    def test_where_called_query_returns_syntax_candidates_in_methods_and_nested_scopes(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "a.py").write_text(self.SOURCE, encoding="utf-8")
            snap = pipeline.build_snapshot(base, mode="full")
            res = search_snapshot(snap, "哪里调用了 helper", limit=10)
            self.assertEqual(res["parsed"]["intent"], "callers")
            lines = {(r["location"]["path"], r["location"]["line"]) for r in res["results"]}
            # Both call sites (method body and nested function body) must be returned.
            self.assertEqual(lines, {("a.py", 3), ("a.py", 10)})
            self.assertTrue(all(r["operation_id"] for r in res["results"]))
            self.assertTrue(all(r["strength"] == "candidate" for r in res["results"]))
            self.assertTrue(all(r["strength"] == "candidate" for r in res["results"]))
            self.assertTrue(any("候选" in " ".join(r.get("gaps") or []) for r in res["results"]))

    def test_identifier_ending_in_entry_is_not_misparsed_as_entry_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "m.py").write_text(
                "def analyze_entry(x: int) -> int:\n    return x + 1\n\n"
                "def caller(y: int) -> int:\n    return analyze_entry(y)\n", encoding="utf-8")
            snap = pipeline.build_snapshot(base, mode="full")
            res = search_snapshot(snap, "哪里调用了 analyze_entry", limit=10)
            self.assertEqual(res["parsed"]["intent"], "callers")
            self.assertNotIn("entry", res["parsed"]["filters"])
            self.assertEqual([(r["location"]["path"], r["location"]["line"]) for r in res["results"]],
                             [("m.py", 5)])

    def test_exact_symbol_query_keeps_definition_line_first_and_includes_real_call_site(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "k.py").write_text(
                "def const(v: int) -> int:\n    return v\n\ndef caller(x: int) -> int:\n    return const(x)\n",
                encoding="utf-8")
            snap = pipeline.build_snapshot(base, mode="full")
            res = search_snapshot(snap, "const", limit=5)
            self.assertEqual(res["parsed"]["intent"], "exact")
            self.assertEqual(res["results"][0]["location"]["line"], 1)
            self.assertTrue(any(r["kind"] == "operation" and r["location"]["line"] == 5
                                for r in res["results"]))


if __name__ == "__main__":
    unittest.main()
