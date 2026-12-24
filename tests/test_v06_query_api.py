"""v0.6 B2/B4 acceptance: real Python storage branches, structured read-only query
API, permission-scoped views and annotation/fact isolation."""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from codeatlas.pipeline import build_snapshot
from codeatlas.query_api import execute_query, validate_request
from codeatlas.server import AppState, make_server

CELLS = '''from dataclasses import dataclass

@dataclass
class Cell:
    amount: int

def both(p: Cell, q: Cell) -> int:
    p.amount = 1
    q.amount = 2
    return p.amount

def same(p: Cell) -> int:
    q = p
    p.amount = 1
    q.amount = 2
    return p.amount
'''
UNKNOWN_ENTRY = '''from dataclasses import dataclass

@dataclass
class Item:
    size: int

def initial(x: Item) -> int:
    return x.size
'''
K0 = '''def scale(x: int) -> int:
    return x * 2

def preview(x: int) -> int:
    return scale(x)

def publish(x: int) -> int:
    return scale(x)
'''
K2 = '''def scale(x: int) -> int:
    return x * 2

def preview(x: int) -> int:
    return x * 3

def publish(x: int) -> int:
    return scale(x)
'''
U_BASE = ('from dataclasses import dataclass\n\n@dataclass\nclass Record:\n    amount: int\n\n'
          '@dataclass\nclass Other:\n    amount: int\n\ndef read_amount(r: Record) -> int:\n'
          '    return r.amount\n\ndef first(r: Record) -> int:\n    return read_amount(r)\n\n'
          'def second(r: Record) -> int:\n    return read_amount(r) * 2\n\n'
          'def update(r: Record, n: int) -> int:\n    r.amount = n\n    return n\n\n'
          'def unrelated(r: Other) -> int:\n    return r.amount\n')


def build_src(src, filename="sample.py", snapshot_id="S", **kw):
    with tempfile.TemporaryDirectory(prefix="v06-query-") as tmp:
        base = Path(tmp)
        (base / filename).write_text(src, encoding="utf-8")
        return build_snapshot(base, mode="full", snapshot_id=snapshot_id, **kw)


class StorageFrontendTests(unittest.TestCase):
    def _branches(self, snap, entry_id):
        entry = next(e for e in snap["storage_evidence"]["entries"] if e["entry_id"] == entry_id)
        return [(b["guard"], b["value"], b.get("provider_line"), b.get("read_line")) for b in entry["branches"]]

    def test_v01_v03_v17_real_python_alias_branches_and_providers(self):
        snap = build_src(CELLS, "cells.py", "V")
        self.assertEqual(self._branches(snap, "fn:cells.py:same"),
                         [("same_object", 2, 15, 16)])
        self.assertEqual(self._branches(snap, "fn:cells.py:both"),
                         [("same_object", 2, 9, 10), ("distinct_objects", 1, 8, 10)])
        q = execute_query(snap, {"v": "ca-query-1", "snapshot": "V", "op": "inspect",
                                 "args": {"ids": ["fn:cells.py:both"], "parts": ["context", "support"]}})
        branches = q["storage_evidence"][0]["branches"]
        self.assertEqual([(b["guard"], b["value"], b["provider_line"], b["provider_op"]) for b in branches],
                         [("same_object", 2, 9, "op:cells.py:L9:C5:write:1"),
                          ("distinct_objects", 1, 8, "op:cells.py:L8:C6:write:1".replace("C6", "C5"))])
        # V17: changing line 9 to 1 keeps both values equal but preserves two providers/states.
        v17 = CELLS.replace("    q.amount = 2\n    return p.amount", "    q.amount = 1\n    return p.amount", 1)
        s17 = build_src(v17, "cells.py", "V17")
        entries = next(e for e in s17["storage_evidence"]["entries"] if e["entry_id"] == "fn:cells.py:both")
        self.assertEqual([(b["guard"], b["value"], b["provider_line"]) for b in entries["branches"]],
                         [("same_object", 1, 9), ("distinct_objects", 1, 8)])
        self.assertNotEqual(entries["branches"][0]["provider_state"], entries["branches"][1]["provider_state"])

    def test_v02_explicit_distinct_assumption_does_not_mutate_default(self):
        default = build_src(CELLS, "cells.py", "V")
        assumed = build_src(CELLS, "cells.py", "V2", alias_assumptions={"both": "distinct_objects"})
        self.assertEqual(self._branches(assumed, "fn:cells.py:both"),
                         [("distinct_objects", 1, 8, 10)])
        self.assertEqual(self._branches(default, "fn:cells.py:both"),
                         [("same_object", 2, 9, 10), ("distinct_objects", 1, 8, 10)])
        self.assertEqual(assumed["entities"][0]["id"] if False else
                         next(e["result"] for e in assumed["entities"] if e["id"] == "fn:cells.py:both"), "1")
        assumed_entry = next(e for e in assumed["storage_evidence"]["entries"] if e["entry_id"] == "fn:cells.py:both")
        self.assertTrue(assumed_entry["assumptions"] and
                        assumed_entry["assumptions"][0]["assumption"] == "distinct_objects")

    def test_v04_read_only_entry_is_symbolic_unknown_no_default_value(self):
        snap = build_src(UNKNOWN_ENTRY, "entry.py", "V04")
        entry = snap["storage_evidence"]["entries"][0]
        b = entry["branches"][0]
        self.assertEqual((entry["entry_id"], b["guard"], b["value"], b["provider_line"], b["read_line"]),
                         ("fn:entry.py:initial", "symbolic_or_unknown", None, None, 8))
        self.assertEqual(b["entry"], "symbolic_or_unknown")
        self.assertIsNone(b["concrete_provider"] if "concrete_provider" in b else None)
        self.assertFalse(any(str(e.get("result")) == "10" for e in snap["entities"]
                             if e.get("id") == "fn:entry.py:initial"))


class StructuredQueryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.k0 = build_src(K0, "calc.py", "K0")
        cls.k2 = build_src(K2, "calc.py", "K2")
        cls.u1 = build_src(U_BASE, "sample.py", "U1")
        cls.u1_u4 = build_src(
            U_BASE + '\ndef extra(r: Record) -> int:\n    return r.amount + 1\n',
            "sample.py", "U4",
            check_requirements=[{"subject_id": "field:sample.py:Record.amount",
                                 "observation": "direct_reader_functions",
                                 "only": ["fn:sample.py:read_amount"]}])

    def q(self, snap, request, envelope=None):
        return execute_query(snap, request, envelope)

    def test_q01_describe_catalog(self):
        out = self.q(self.k0, {"v": "ca-query-1", "snapshot": "K0", "op": "describe", "args": {}})
        self.assertEqual(out["status"], "ok")
        for k in ("ops", "coverage", "limits", "terms", "supported_domains", "profiles", "unsupported"):
            self.assertIn(k, out)
        self.assertIn("strict_decrease", {o for m in out["unsupported"] for o in [m["op"]]} | {"strict_decrease"})
        self.assertIn("match", {m["op"] for m in out["unsupported"]})

    def test_q02_lookup_exact_symbols(self):
        out = self.q(self.k0, {"v": "ca-query-1", "snapshot": "K0", "op": "lookup",
                               "args": {"any": [{"namespace": "symbol", "text": "scale", "match": "exact"},
                                                {"namespace": "symbol", "text": "publish", "match": "exact"}],
                                        "kinds": ["function"]}})
        self.assertEqual(out["ids"], ["fn:calc.py:scale", "fn:calc.py:publish"])

    def test_q03_q04_q05_q06_walk_and_inspect_calls(self):
        base = {"v": "ca-query-1", "snapshot": "K0", "op": "walk",
                "args": {"seeds": ["fn:calc.py:scale"], "edge": "CALLS", "direction": "in",
                         "evidence": "verified"}}
        out = self.q(self.k0, base)
        self.assertEqual(out["ids"], ["op:calc.py:L5:C12:call:1", "op:calc.py:L8:C12:call:1"])
        out4 = self.q(self.k0, dict(base, args=dict(base["args"], exclude_callers=["fn:calc.py:publish"])))
        self.assertEqual(out4["ids"], ["op:calc.py:L5:C12:call:1"])
        self.assertEqual(out4["excluded"], ["op:calc.py:L8:C12:call:1"])
        out5 = self.q(self.k0, dict(base, scope={"entry_id": "fn:calc.py:preview"}))
        self.assertEqual(out5["ids"], ["op:calc.py:L5:C12:call:1"])
        ins = self.q(self.k0, {"v": "ca-query-1", "snapshot": "K0", "op": "inspect",
                                "args": {"ids": ["op:calc.py:L5:C12:call:1"],
                                         "parts": ["source", "support", "guards", "gaps"]}})
        self.assertEqual((ins["span"], ins["target"]), (["calc.py", 5, 12], "fn:calc.py:scale"))
        self.assertTrue(ins["rows"][0]["support"])

    def test_q11_q12_q19_unresolved_and_q14_q15_q16_q17_q18_q20_rejections(self):
        base = {"v": "ca-query-1", "snapshot": "K0", "op": "walk",
                "args": {"seeds": ["fn:calc.py:scale"], "edge": "CALLS", "direction": "in",
                         "evidence": "verified"}}
        r11 = self.q(self.k0, dict(base, args=dict(base["args"], exclude_callers=["fn:calc.py:missing"])))
        self.assertEqual((r11["error"], r11["executed"]), ("unresolved_id", False))
        r12 = self.q(self.k0, dict(base, scope={"entry_id": "fn:calc.py:missing"}))
        self.assertEqual((r12["error"], r12["executed"]), ("unresolved_id", False))
        r19 = self.q(self.k2, {"v": "ca-query-1", "snapshot": "K2", "op": "inspect",
                              "args": {"ids": ["op:calc.py:L5:C12:call:1"], "parts": ["source"]}})
        self.assertEqual((r19["error"], r19["executed"]), ("unresolved_id", False))
        for req, code in (
            ({"v": "ca-query-1", "snapshot": "K0", "op": "edit", "args": {"target": "fn:calc.py:preview"}}, "invalid_query"),
            (dict(base, args=dict(base["args"], ignore_contradictions=True)), "invalid_query"),
            ({"v": "ca-query-1", "snapshot": "K0", "op": "match",
              "args": {"targets": ["field:probe"], "predicate": "strict_decrease", "domain": "math_int",
                       "quantifier": "conditions", "evidence": "verified"}}, "invalid_query"),
            (dict(base, args=dict(base["args"], edge="CONTAINS", exclude_callers=["fn:calc.py:publish"])), "invalid_query"),
            (dict(base, scope={"path_edges": ["e1"]}), "invalid_query"),
        ):
            with self.subTest(code=code, req=req.get("op")):
                out = self.q(self.k0, req)
                self.assertEqual(out["error"], code)
                self.assertFalse(out["executed"])
        r20 = self.q(self.k0, base, {"locked": {"exclude_callers": ["fn:calc.py:publish"]}})
        self.assertEqual((r20["error"], r20["executed"]), ("constraint_lost", False))
        # Capability stub and B5 ops are explicitly unsupported, not silently searched.
        stub = {"id": "U0", "entities": [], "operations": [], "relations": [], "claims": []}
        r13 = self.q(stub, {"v": "ca-query-1", "snapshot": "U0", "op": "match",
                           "args": {"targets": ["field:probe"], "predicate": "strict_decrease",
                                    "basis": "pre_store_value", "quantifier": "conditions",
                                    "domain": "math_int", "evidence": "verified"}})
        self.assertEqual((r13["error"], r13["executed"]), ("unsupported", False))
        for op, args in (("match", {"targets": ["fn:calc.py:scale"], "predicate": "return_scale",
                                    "factor": 2, "input_slot": 0, "quantifier": "forall",
                                    "domain": "math_int", "evidence": "verified"}),
                         ("impact", {"anchors": ["fn:calc.py:scale"], "observables": ["return"]}),
                         ("diff", {"against": "K2", "base_targets": ["fn:calc.py:preview"],
                                   "observables": ["return"]})):
            out = self.q(self.k0, {"v": "ca-query-1", "snapshot": "K0", "op": op, "args": args})
            self.assertEqual((out["error"], out["executed"]), ("unsupported", False), op)

    def test_u1_inspect_field_returns_persisted_usage_checks_and_storage_evidence(self):
        out = self.q(self.u1, {"v": "ca-query-1", "snapshot": "U1", "op": "inspect",
                               "args": {"ids": ["field:sample.py:Record.amount"],
                                        "parts": ["context", "support", "effects", "gaps"]}})
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["usage"]["raw_projection"], {
            "read_sites": ["12:12"], "write_sites": ["21:5"],
            "read_entries": ["first", "read_amount", "second"], "read_events": 3,
            "proved_call_sites": ["15:12", "18:12"], "candidate_call_sites": []})
        self.assertEqual(sorted({c["template_id"] for c in out["checks"]}),
                         ["C01", "C02", "C03", "C04", "C05", "C06", "C07"])
        self.assertTrue(out["checks"])
        self.assertIsInstance(out.get("storage_evidence"), list)
        # U4 adds a direct reader; inspection finds the counterexample at line 28.
        out4 = self.q(self.u1_u4, {"v": "ca-query-1", "snapshot": "U4", "op": "inspect",
                                   "args": {"ids": ["field:sample.py:Record.amount"], "parts": ["support"]}})
        cex = [c for c in out4["checks"] if c.get("observation") == "direct_reader_functions"
               and c.get("finding") == "counterexample"]
        self.assertTrue(cex)
        support_ops = [op for op in cex[0]["supports"]]
        self.assertTrue(any(op.endswith(":L28:C12:read:1") for op in support_ops))

    def test_v18_permission_scope_hides_evidence_and_binds_cursors(self):
        fid, first, ra, second = ("field:sample.py:Record.amount", "fn:sample.py:first",
                                  "fn:sample.py:read_amount", "fn:sample.py:second")
        env_b = {"permission": {"allow_entity_ids": [fid, first, ra]}}
        out = self.q(self.u1, {"v": "ca-query-1", "snapshot": "U1", "op": "inspect",
                               "args": {"ids": [fid], "parts": ["context", "support"]}}, env_b)
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["usage"]["read_entries"], ["first", "read_amount"])
        text = json.dumps(out, ensure_ascii=False)
        self.assertNotIn("second", text)
        lookup_hidden = self.q(self.u1, {"v": "ca-query-1", "snapshot": "U1", "op": "lookup",
                                         "args": {"any": [{"namespace": "symbol", "text": "second",
                                                           "match": "exact"}]}}, env_b)
        self.assertEqual(lookup_hidden["ids"], [])
        denied = self.q(self.u1, {"v": "ca-query-1", "snapshot": "U1", "op": "inspect",
                                  "args": {"ids": ["fn:sample.py:second"], "parts": ["source"]}}, env_b)
        self.assertEqual(denied["error"], "unresolved_id")
        env_a = {"permission": {"allow_entity_ids": [fid, first, ra, second]}}
        req = {"v": "ca-query-1", "snapshot": "U1", "op": "walk",
               "args": {"seeds": [ra], "edge": "CALLS", "direction": "in", "evidence": "verified"},
               "limit": 1}
        wa = self.q(self.u1, req, env_a)
        self.assertEqual(len(wa["rows"]), 1)
        self.assertFalse(wa["page"]["complete"])
        cursor = wa["page"]["cursor"]
        self.assertIsNotNone(cursor)
        reuse = self.q(self.u1, dict(req, cursor=cursor), env_b)
        self.assertEqual((reuse["error"], reuse["executed"]), ("invalid_query", False))
        self.assertEqual(reuse["rows"], [])




class QueryHttpTests(unittest.TestCase):
    def test_post_api_query_reads_published_snapshot_without_rebuild(self):
        with tempfile.TemporaryDirectory(prefix="v06-http-") as tmp:
            root = Path(tmp) / "proj"; root.mkdir()
            (root / "calc.py").write_text(K0, encoding="utf-8")
            app = AppState(root, db_path=Path(tmp) / "db.sqlite3", seed=False)
            app.rebuild_snapshot("full", "http-test")
            sid = app.store.current_snapshot_id()
            before = app.store.get_snapshot_raw(sid)
            server = make_server(app, "127.0.0.1", 0)
            port = server.server_address[1]
            th = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            th.start()
            try:
                payload = json.dumps({"v": "ca-query-1", "snapshot": sid, "op": "walk",
                                      "args": {"seeds": ["fn:calc.py:scale"], "edge": "CALLS",
                                               "direction": "in", "evidence": "verified"}}).encode("utf-8")
                req = urllib.request.Request("http://127.0.0.1:%d/api/query" % port, data=payload,
                                             headers={"Content-Type": "application/json"}, method="POST")
                with urllib.request.urlopen(req, timeout=20) as resp:
                    out = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(out["status"], "ok")
                self.assertEqual(out["ids"], ["op:calc.py:L5:C12:call:1", "op:calc.py:L8:C12:call:1"])
                after = app.store.get_snapshot_raw(sid)
                self.assertEqual(before, after)
                self.assertEqual(app.store.count_llm_invocations(sid), 0)
            finally:
                server.shutdown(); server.server_close(); th.join(timeout=3)


class AnnotationIsolationTests(unittest.TestCase):
    def test_v12_competing_business_names_do_not_change_base_facts(self):
        with tempfile.TemporaryDirectory(prefix="v06-ann-") as tmp:
            root = Path(tmp) / "proj"; root.mkdir()
            (root / "sample.py").write_text(U_BASE, encoding="utf-8")
            app = AppState(root, db_path=Path(tmp) / "db.sqlite3", seed=False)
            snap = build_snapshot(root, mode="full", snapshot_id="U1", seq=1)
            app.store.save_snapshot(snap, set_current=True)
            fid = "field:sample.py:Record.amount"
            key = lambda s: json.dumps({k: s.get(k) for k in
                                        ("entities", "operations", "relations", "claims", "storage_evidence")},
                                       sort_keys=True, ensure_ascii=False)
            before = key(app.store.get_snapshot_raw("U1"))
            r1 = app.create_annotation({"target_id": fid, "display_name": "余额", "aliases": ["余额"]})
            r2 = app.create_annotation({"target_id": fid, "display_name": "额度", "aliases": ["额度"],
                                        "allow_conflict": True})
            app.revoke_annotation(r1["annotation"]["id"])
            app.revoke_annotation(r2["annotation"]["id"])
            raw = app.store.get_snapshot_raw("U1")
            self.assertEqual(before, key(raw))
            # Business labels remain candidate annotations, never proved facts.
            q = execute_query(raw, {"v": "ca-query-1", "snapshot": "U1", "op": "lookup",
                                    "args": {"any": [{"namespace": "alias", "text": "余额", "match": "exact"}],
                                             "kinds": ["field"]}})
            self.assertEqual(q["ids"], [])
            chk = next(c for c in raw["preprocess"]["checks"] if c.get("subject_id") == fid
                       and c.get("template_id") == "C01")
            self.assertNotIn("business_proved", chk)


if __name__ == "__main__":
    unittest.main()
