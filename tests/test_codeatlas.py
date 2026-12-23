"""Unit and integration tests for CodeAtlas semantic core, graph and pipeline."""
from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from codeatlas import pipeline
from codeatlas.engine import AnalysisInputError, analyze_entry
from codeatlas.frontends import parse_source
from codeatlas.frontends.c_frontend import parse as cparse
from codeatlas.frontends.ir_frontend import parse as irparse
from codeatlas.frontends.python_frontend import parse as pyparse
from codeatlas.graphview import build_graph
from codeatlas.labels import decorate_snapshot

ROOT = Path(__file__).resolve().parents[1]


def _id(name):
    return f"fn:examples/dispatch.py:{name}"


class EngineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.py = parse_source((ROOT / "examples/dispatch.py").read_text(encoding="utf-8"), "examples/dispatch.py")
        cls.c = parse_source((ROOT / "dispatch.c").read_text(encoding="utf-8"), "dispatch.c")
        cls.ir = parse_source((ROOT / "examples/logic.json").read_text(encoding="utf-8"), "examples/logic.json")
        cls.health = parse_source((ROOT / "examples/health/state.py").read_text(encoding="utf-8"), "examples/health/state.py")

    def test_python_entries(self):
        expected = {
            "twice": "(x * 2)", "bonus": "(x + 10)", "add_self": "(x * 2)",
            "fixed": "(x * 2)", "choice": "(flag ? (x * 2) : (x + 10))",
            "same_result": "(x * 2)", "keep_effect": "0", "called_once": "0",
            "called_twice": "($r1 - $r2)", "square": "((x + 1) * (x + 1))",
            "apply": "$r1", "external": "$r1",
        }
        for name, result in expected.items():
            with self.subTest(name=name):
                r = analyze_entry(self.py, name)
                self.assertEqual(r["result"], result)
                self.assertEqual(r["status"], "partial" if name in ("apply", "external", "keep_effect", "called_once", "called_twice") else "modeled")

    def test_c_entries_and_u32(self):
        expected = {
            "twice": "(x * 2)", "bonus": "(x + 10)", "sum": "(x * 2)", "fixed": "(x * 2)",
            "choice": "(flag ? (x * 2) : (x + 10))", "same_result": "(x * 2)",
            "split_choice": "(flag ? (x * 2) : (x + 10))", "split_same": "(x * 2)",
            "apply": "$r1", "external": "$r1",
        }
        for name, result in expected.items():
            with self.subTest(name=name):
                r = analyze_entry(self.c, name)
                self.assertEqual(r["result"], result)
                self.assertEqual(r["domain"], "u32")
        self.assertEqual(analyze_entry(self.c, "apply")["status"], "partial")

    def test_ir_entries(self):
        self.assertEqual(analyze_entry(self.ir, "same_result")["result"], "(x * 2)")
        self.assertEqual(analyze_entry(self.ir, "twice")["result"], "(x * 2)")
        self.assertEqual(analyze_entry(self.ir, "add_self")["result"], "(x * 2)")

    def test_conditional_effects_are_kept(self):
        r = analyze_entry(self.py, "keep_effect")
        self.assertEqual((r["status"], r["result"]), ("partial", "0"))
        self.assertEqual(len(r["effects"]), 1)
        self.assertEqual(r["effects"][0]["when"], ["flag"])
        self.assertEqual(r["effects"][0]["call"], "rule(x)")

    def test_once_versus_twice(self):
        once = analyze_entry(self.py, "called_once")
        twice = analyze_entry(self.py, "called_twice")
        self.assertEqual((once["result"], len(once["effects"])), ("0", 1))
        self.assertEqual((twice["result"], len(twice["effects"])), ("($r1 - $r2)", 2))
        self.assertEqual([e["result"] for e in twice["effects"]], ["$r1", "$r2"])
        self.assertEqual(len([c for c in twice["calls"] if c["caller"] == "called_twice"]), 2)

    def test_call_target_entry_specialisation(self):
        fixed = analyze_entry(self.py, "fixed")
        same = analyze_entry(self.py, "same_result")
        choice = analyze_entry(self.py, "choice")
        self.assertEqual([c["callee_name"] for c in fixed["calls"] if c["caller"] == "fixed"], ["apply"])
        self.assertEqual({(c["callee_name"], tuple(c["guards"])) for c in same["calls"] if c["caller"] == "apply"},
                         {("twice", ("flag",)), ("add_self", ("!flag",))})
        self.assertEqual({(c["callee_name"], tuple(c["guards"])) for c in choice["calls"] if c["caller"] == "apply"},
                         {("twice", ("flag",)), ("bonus", ("!flag",))})
        self.assertEqual(analyze_entry(self.py, "external")["result"], "$r1")

    def test_explicit_binding_is_local(self):
        special = analyze_entry(self.py, "external", {"rule": "twice"})
        self.assertEqual((special["status"], special["result"]), ("modeled", "(x * 2)"))
        self.assertTrue(any("rule" in a and "twice" in a for a in special["assumptions"]))
        self.assertEqual(analyze_entry(self.py, "external")["result"], "$r1")
        with self.assertRaises(AnalysisInputError):
            analyze_entry(self.py, "external", {"rule": "choice"})
        with self.assertRaises(AnalysisInputError):
            analyze_entry(self.py, "external", {"nope": "twice"})

    def test_square_polynomial_identity(self):
        r = analyze_entry(self.py, "square")
        self.assertTrue(any("多项式规范形" in s and "分支" in s for s in r["steps"]))
        self.assertIn("B09", r["rules_used"])

    def test_recursion_kept_as_opaque(self):
        prog = pyparse("def f(x: int) -> int: return f(x) * 0")
        r = analyze_entry(prog, "f")
        self.assertEqual((r["status"], r["result"]), ("partial", "0"))
        self.assertEqual(len(r["effects"]), 1)
        self.assertEqual(r["effects"][0]["reason"], "递归调用，保留一次外部求值")
        self.assertTrue(any(c["call_kind"] == "recursive" for c in r["calls"]))

    def test_unknown_loop_is_unknown_not_dead(self):
        prog = pyparse("def f(x: int) -> int:\n    while x:\n        x -= 1\n    return 0")
        r = analyze_entry(prog, "f")
        self.assertEqual(r["status"], "unknown")
        self.assertIsNone(r["result"])
        self.assertTrue(any("while" in u["message"] for u in r["unknowns"]))

    def test_type_errors_and_unbound(self):
        for src in ("def f(x: bool) -> int: return x + x",
                    "def f(x: int) -> int: return y"):
            r = analyze_entry(pyparse(src), "f")
            self.assertEqual(r["status"], "unknown")
        r = analyze_entry(cparse("unsigned f(unsigned x) { return x / x; }"), "f")
        self.assertEqual(r["status"], "unknown")

    def test_parse_errors_are_isolated(self):
        p = cparse("unsigned f(unsigned x) { return x / x; } unsigned g(unsigned x) { return x; }")
        self.assertEqual(analyze_entry(p, "f")["status"], "unknown")
        self.assertEqual(analyze_entry(p, "g")["result"], "x")
        bad = pyparse("def broken(:\n    pass\n")
        self.assertTrue(bad.diagnostics)
        self.assertEqual(bad.functions, {})

    def test_u32_domain_and_wrap(self):
        c = cparse("unsigned f(void) { return 4294967295u + 1u; }")
        p = pyparse("def f() -> int:\n    return 4294967295 + 1")
        self.assertEqual(analyze_entry(c, "f")["result"], "0")
        self.assertEqual(analyze_entry(p, "f")["result"], "4294967296")

    def test_probe_core_keeps_condition_and_gap(self):
        prog = cparse("unsigned probe(_Bool flag, unsigned x) { return flag ? 2147483648u * x * (x - 1u) : 0u; }")
        r = analyze_entry(prog, "probe")
        self.assertEqual(r["status"], "modeled")
        self.assertIn("?", r["result"])
        self.assertIn("proof_gap", r["behavior_tags"])
        self.assertTrue(r["proof_gaps"])
        self.assertNotIn("returns_double", r["behavior_tags"])

    def test_health_f02_conditions_and_arg_origins(self):
        r = analyze_entry(self.health, "update_health")
        self.assertEqual(r["status"], "modeled")
        self.assertEqual(r["result"], "max(0, (state.field_18 - d))")
        self.assertEqual(len(r["writes"]), 1)
        f02 = r["writes"][0]["f02"]
        self.assertEqual(f02["pattern"], "clamp_decrement")
        self.assertEqual(f02["lower_bound"], 0)
        self.assertEqual(f02["strict_decrease_when"], ["旧值 > 0", "d > 0"])
        self.assertEqual(f02["non_increasing_when"], ["旧值 ≥ 0"])
        call = next(c for c in r["calls"] if c["callee_name"] == "clamp_sub")
        self.assertEqual(call["arg_origins"], ["field:examples/health/state.py:PlayerState.field_18", None])
        for name, field in (("update_shield", "field:examples/health/state.py:PlayerState.field_24"),
                            ("update_inventory", "field:examples/health/state.py:InventoryState.field_18")):
            rr = analyze_entry(self.health, name)
            self.assertEqual(rr["writes"][0]["f02"]["pattern"], "clamp_decrement")
            self.assertEqual(rr["writes"][0]["field_entity"], field)

    def test_unknown_call_between_reads_creates_new_version(self):
        r = analyze_entry(self.health, "read_around_unknown")
        self.assertEqual(r["status"], "partial")
        self.assertIn("#v2", r["result"])
        self.assertNotEqual(r["result"], "0")
        field_reads = [x for x in r["reads"] if x["field_entity"] == "field:examples/health/state.py:PlayerState.field_18"]
        self.assertEqual(len(field_reads), 2)
        self.assertTrue(r["effects"])
        self.assertEqual(r["effects"][0]["call"], "probe(state.field_24)")

    def test_read_bars_preserve_external_clue(self):
        h = analyze_entry(self.health, "read_health_bar")
        s = analyze_entry(self.health, "read_shield_bar")
        self.assertEqual(h["status"], "partial")
        self.assertEqual(h["effects"][0]["call"], "health_bar(state.field_18)")
        self.assertEqual(s["effects"][0]["call"], "shield_bar(state.field_24)")
        self.assertEqual(h["calls"][0]["arg_origins"], ["field:examples/health/state.py:PlayerState.field_18"])


class SnapshotTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cache = {}
        cls.snap = pipeline.build_snapshot(ROOT, mode="full", analysis_cache=cls.cache,
                                           snapshot_id="snap_test_0001", seq=1,
                                           label="tests", created_at="2026-12-23T09:00:00+08:00")
        cls.entities = {e["id"]: e for e in cls.snap["entities"]}
        cls.ops = {o["id"]: o for o in cls.snap["operations"]}
        cls.claims = cls.snap["claims"]
        cls.relations = cls.snap["relations"]

    def test_snapshot_counts_and_ids(self):
        stats = self.snap["stats"]
        self.assertEqual(stats["assembly_builds"], 4)
        self.assertEqual(stats["model_requests"], 0)
        self.assertEqual(stats["functions"], 72)  # +1 ownership shared-component fixture (request)
        self.assertEqual(stats["fields"], 3)
        self.assertGreater(stats["claims"], 100)
        self.assertEqual(len({e["id"] for e in self.snap["entities"]}), len(self.snap["entities"]))
        self.assertEqual(len({o["id"] for o in self.snap["operations"]}), len(self.snap["operations"]))
        self.assertEqual(len({r["id"] for r in self.relations}), len(self.relations))
        self.assertTrue(self.snap["diagnostics"])

    def test_all_relation_endpoints_exist(self):
        known = set(self.entities) | set(self.ops)
        for r in self.relations:
            self.assertIn(r["source"], known, r)
            self.assertIn(r["target"], known, r)
        # No duplicate semantic edges after deduplication.
        keys = []
        for r in self.relations:
            keys.append((r["type"], r["source"], r["target"], json.dumps(r["scope"], sort_keys=True), tuple(r["condition"])))
        self.assertEqual(len(keys), len(set(keys)))

    def test_build_metadata_and_real_addresses(self):
        builds = {b["id"]: b for b in self.snap["builds"]}
        self.assertEqual(builds["arm64-o0"]["object_hash_short"], "88eb141711cd")
        self.assertEqual(builds["arm64-o2"]["object_hash_short"], "1349ea28647f")
        self.assertEqual(builds["x86_64-o0"]["object_hash_short"], "4a8e12ba086b")
        self.assertEqual(builds["x86_64-o2"]["object_hash_short"], "44bba3e09c08")
        arm_o2 = self.entities["asm:arm64-o2:same_result"]
        self.assertEqual((arm_o2["status"], arm_o2["result"], arm_o2["entry_hex"]), ("modeled", "(x * 2)", "0x44"))
        self.assertEqual(self.entities["asm:arm64-o2:split_same"]["entry_hex"], "0x80")
        self.assertEqual(self.entities["asm:x86_64-o2:split_same"]["entry_hex"], "0xb0")
        # O2 has no apply entity, and no synthetic apply call anywhere in the build.
        o2_names = {e["name"] for e in self.snap["entities"] if e["kind"] == "function" and e.get("build_id") == "arm64-o2"}
        self.assertNotIn("apply", o2_names)
        self.assertFalse([r for r in self.relations if r.get("scope", {}).get("build_id") == "arm64-o2" and
                          (r["type"] == "CALLS" and "apply" in r["target"])])
        # O2 same_result has conditional transfers at +0x60 to twice and sum.
        tr = [r for r in self.relations if r["type"] == "TRANSFERS_TO" and r["source"].startswith("op:asm:arm64-o2:same_result:")]
        self.assertTrue(any(r["target"] == "asm:arm64-o2:twice" and r["condition"] == ["flag"] and r.get("scope", {}).get("entry") == "same_result" for r in tr))
        self.assertTrue(any(r["target"] == "asm:arm64-o2:sum" and r["condition"] == ["!flag"] for r in tr))
        sel = next(o for o in self.ops.values() if o["id"].startswith("op:asm:arm64-o2:same_result:0x58:"))
        self.assertEqual(sel["kind"], "select")
        # O0 same_result calls apply at 0x134 and reaches twice/sum only through apply contexts.
        o0_tr = [r for r in self.relations if r["type"] == "TRANSFERS_TO" and r["source"].startswith("op:asm:arm64-o0:apply:") and r.get("scope", {}).get("entry") == "same_result"]
        self.assertEqual({r["target"] for r in o0_tr}, {"asm:arm64-o0:twice", "asm:arm64-o0:sum"})
        o0_call = next(o for o in self.ops.values() if o["id"].startswith("op:asm:arm64-o0:same_result:0x134:"))
        self.assertEqual(o0_call["callee_name"], "apply")
        bridge = [r for r in self.relations if r["type"] == "CALLS" and r["source"] == o0_call["id"] and r.get("scope", {}).get("entry") == "same_result"]
        self.assertEqual({r["target"] for r in bridge} - {"asm:arm64-o0:apply"}, {"asm:arm64-o0:twice", "asm:arm64-o0:sum"})

    def test_entry_scopes_on_source_calls(self):
        by = {}
        for r in self.relations:
            if r["type"] != "CALLS":
                continue
            op = self.ops.get(r["source"])
            entry = (r.get("scope") or {}).get("entry")
            if op and op.get("path") == "examples/dispatch.py" and op.get("function") == "apply" and entry in ("fixed", "choice", "same_result", "external"):
                by.setdefault(entry, set()).add((self.entities[r["target"]]["name"], tuple(r["condition"])))
        self.assertEqual(by["fixed"], {("twice", ())})
        self.assertEqual(by["choice"], {("twice", ("flag",)), ("bonus", ("!flag",))})
        self.assertEqual(by["same_result"], {("twice", ("flag",)), ("add_self", ("!flag",))})
        self.assertNotIn("external", by)

    def test_same_result_equivalence_family_and_clamp_family(self):
        fams = {f["id"]: f for f in self.snap["structure"]["families"]}
        self.assertIn("family:clamp-decrement", fams)
        members = {m["name"] for m in fams["family:clamp-decrement"]["members"]}
        self.assertEqual(members, {"update_health", "update_shield", "update_inventory"})
        self.assertEqual(fams["family:clamp-decrement"]["confidence"], "candidate")
        value_int = [f for f in fams.values() if f["kind"] == "value_equivalence" and f["domain"] == "int" and "两倍" in f["title"]]
        self.assertEqual(len(value_int), 1)
        names = {e["name"] for m in value_int[0]["members"] for e in [self.entities[m["entity_id"]]]}
        self.assertTrue({"twice", "add_self", "fixed", "same_result"} <= names)
        self.assertNotIn("choice", names)
        # Same_result's equivalent targets are preserved as graph edges, not erased by the value family.
        rels = [r for r in self.relations if r["type"] == "EQUIV_FOR" and r["scope"].get("domain") == "int"]
        self.assertTrue(rels)
        self.assertTrue(all(r["scope"].get("observables") == ["normal_return"] for r in rels))

    def test_health_claims(self):
        write_op = next(o for o in self.ops.values() if o.get("field_entity") == "field:examples/health/state.py:PlayerState.field_18" and o["kind"] == "write")
        strict = [c for c in self.claims if c["subject"] == write_op["id"] and c["predicate"] == "strict_decrease"]
        noninc = [c for c in self.claims if c["subject"] == write_op["id"] and c["predicate"] == "non_increasing"]
        self.assertEqual(len(strict), 1)
        self.assertEqual(strict[0]["strength"], "conditional")
        self.assertEqual(strict[0]["value"], "旧值 > 0 且 d > 0")
        self.assertEqual(strict[0]["scope"]["condition"], ["旧值 > 0", "d > 0"])
        self.assertIn("旧值 ≥ 0", strict[0]["scope"]["preconditions"])
        self.assertTrue(strict[0]["counterexamples"])
        self.assertEqual(noninc[0]["value"], "旧值 ≥ 0")
        self.assertEqual(write_op["f02"]["pattern"], "clamp_decrement")
        # All F02 claims are conditional; none asserts every write decreases.
        self.assertTrue(all(c["strength"] == "conditional" for c in strict))

    def test_probe_claim_and_unknown_ops(self):
        gap = [c for c in self.claims if c["predicate"] == "proof_gap" and "probe_core" in c["subject"]]
        self.assertEqual(len(gap), 1)
        self.assertEqual(gap[0]["strength"], "unknown")
        self.assertIn("尚未", gap[0]["summary"] + gap[0]["unknowns"][0] + gap[0]["scope"].get("domain", ""))
        self.assertTrue(any(o["kind"] == "unknown" for o in self.ops.values()))

    def test_labels_propagation_scope(self):
        target = "field:examples/health/state.py:PlayerState.field_18"
        ann = {"id": "ann_test", "kind": "name", "target_id": target, "display_name": "health",
               "display_name_zh": "生命值", "aliases": ["生命值", "血量"], "scope": {"type": "PlayerState"},
               "source": "user", "confirmed": True, "status": "active", "valid_from_seq": 1,
               "revoked_at_seq": None, "created_at": "2026-12-23T09:00:00+08:00",
               "evidence": [{"kind": "annotation", "ref": "manual", "label": "测试"}]}
        dec = decorate_snapshot(self.snap, [ann])
        self.assertEqual(dec["effective_labels"]["entities"][target]["display_name"], "health")
        ops = dec["effective_labels"]["operations"]
        read_op = next(o for o in self.ops.values() if o.get("field_entity") == target and o["kind"] == "read" and o.get("function") == "update_health")
        self.assertEqual(ops[read_op["id"]]["field_label"], "候选 health")
        # Generic function clamp_sub is not renamed or given a field label; only the call argument role carries the link.
        clamp_ops = [o for o in self.ops.values() if o["kind"] == "call" and o.get("callee_name") == "clamp_sub"]
        for o in clamp_ops:
            lab = ops.get(o["id"], {})
            self.assertIsNone(lab.get("field_label"))
            if o.get("path") == "examples/health/state.py" and o.get("function") == "update_health":
                self.assertTrue(lab.get("role_labels"))
        for o in self.ops.values():
            if o.get("field_entity") in ("field:examples/health/state.py:PlayerState.field_24", "field:examples/health/state.py:InventoryState.field_18"):
                lab = ops.get(o["id"], {})
                self.assertIsNone(lab.get("field_label"))
                self.assertFalse(lab.get("role_labels"))
        # revoke at seq 1 => not effective on current snapshot
        revoked = dict(ann, revoked_at_seq=1, revoked_at="2026-12-23T09:01:00+08:00")
        dec2 = decorate_snapshot(self.snap, [revoked])
        self.assertNotIn(target, dec2["effective_labels"]["entities"])
        self.assertEqual(dec2["annotations"], [])
        # math claims remain untouched by label revocation
        self.assertEqual(self.snap["claims"], dec2["source_claims"] if "source_claims" in dec2 else self.snap["claims"])
        write_op = next(o for o in self.ops.values() if o.get("field_entity") == target and o["kind"] == "write" and o.get("function") == "update_health")
        self.assertTrue(any(c["subject"] == write_op["id"] and c["predicate"] == "strict_decrease" for c in self.snap["claims"]))

    def test_graph_entry_filter_keeps_paths_distinct(self):
        g = build_graph(self.snap, focus=_id("same_result"), depth=2, entry="same_result")
        fn_names = {n.get("original_name") for n in g["nodes"] if n["kind"] == "function"}
        self.assertIn("twice", fn_names)
        self.assertIn("add_self", fn_names)
        self.assertNotIn("bonus", fn_names)
        g2 = build_graph(self.snap, focus=_id("fixed"), depth=2, entry="fixed")
        fn_names2 = {n.get("original_name") for n in g2["nodes"] if n["kind"] == "function"}
        self.assertIn("twice", fn_names2)
        self.assertNotIn("add_self", fn_names2)
        self.assertNotIn("bonus", fn_names2)
        # With fixed's context, apply's indirect target is only twice (no conditional extras).
        g3 = build_graph(self.snap, focus=_id("apply"), depth=1, entry="fixed")
        edge_targets = {n.get("original_name") for n in g3["nodes"] if n["kind"] == "function"} - {"apply", "fixed"}
        self.assertEqual(edge_targets, {"twice"})

    def test_graph_unknown_targets_are_separate_nodes(self):
        unknown_nodes = [e for e in self.snap["entities"] if e["kind"] == "unknown_target"]
        self.assertGreater(len(unknown_nodes), 3)
        self.assertEqual(len({e["id"] for e in unknown_nodes}), len(unknown_nodes))
        g = build_graph(self.snap, focus=_id("external"), depth=2, entry="external")
        self.assertTrue(any(n.get("kind") == "unknown_target" for n in g["nodes"]))
        # a generic hub should have in/out degrees in structure
        hubs = self.snap["structure"]["hubs"]["functions"]
        self.assertTrue(hubs and hubs[0]["in_degree"] > 0)

    def test_canonical_snapshot_roundtrip_json(self):
        dumped = json.dumps(self.snap, ensure_ascii=False)
        loaded = json.loads(dumped)
        self.assertEqual(pipeline.canonical_snapshot(loaded), pipeline.canonical_snapshot(self.snap))

    def test_incremental_matches_full(self):
        full = pipeline.build_snapshot(ROOT, mode="full", analysis_cache={},
                                       snapshot_id="snap_full", seq=2, created_at="2026-12-23T09:00:00+08:00")
        inc = pipeline.build_snapshot(ROOT, mode="incremental", analysis_cache=self.cache,
                                      snapshot_id="snap_inc", seq=2, created_at="2026-12-23T09:00:00+08:00")
        self.assertEqual(pipeline.canonical_snapshot(full), pipeline.canonical_snapshot(inc))
        self.assertGreater(inc["rebuild"]["reused_functions"], 0)
        self.assertEqual(inc["rebuild"]["analyzed_functions"], 0)


class AppendOnlyHistoryTests(unittest.TestCase):
    def test_no_mutation_of_inputs(self):
        root = Path(tempfile.mkdtemp(prefix="codeatlas-input-"))
        (root / "codeatlas.config.json").write_text(json.dumps({"name": "x", "sources": [{"path": "a.py"}]}), encoding="utf-8")
        (root / "a.py").write_text("def f(x: int) -> int:\n    return x - x\n", encoding="utf-8")
        before = (root / "a.py").read_bytes()
        snap = pipeline.build_snapshot(root, mode="full", analysis_cache={}, snapshot_id="s", seq=1, created_at="t")
        self.assertEqual((root / "a.py").read_bytes(), before)
        self.assertEqual(snap["entities"][-1]["kind"], "function")


if __name__ == "__main__":
    unittest.main()
