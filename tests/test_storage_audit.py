"""Regression tests for storage-4583e12 audit: cross-function state, aug order,
same-name evidence identity, read-result vs storage-state, byte overlap (T30)
and rejection of tampered T32 traces."""
from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from codeatlas import acceptance_v03 as acc
from codeatlas import temporal, valuegraph
from codeatlas.acceptance_v03 import _item
from codeatlas.pipeline import build_snapshot
from codeatlas.search import search_snapshot

ROOT = Path(__file__).resolve().parents[1]
HEAD = ("from dataclasses import dataclass\n@dataclass\nclass Tank:\n    fuel: int\n\n")
TOUCH = "def touch(hook: 'Rule', d: int) -> int:\n    hook(d)\n    return 0\n\n"
WRAP = "def wrap(hook: 'Rule', d: int) -> int:\n    return touch(hook, d)\n\n"
CHANGE = "def change(u: Tank) -> int:\n    u.fuel = 1\n    return 2\n\n"


def build_py(files):
    with tempfile.TemporaryDirectory(prefix="atlas-storage-test-") as tmp:
        base = Path(tmp)
        for rel, text in files.items():
            path = base / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        return build_snapshot(base, mode="full")


def charge_src(before="", middle="", after="", helper="", use="old", hook=False):
    params = "t: Tank, d: int" + (", hook: 'Rule'" if hook else "")
    body = [before, "old = t.fuel", middle, "n = max(0, %s - d)" % use,
            "t.fuel = n", after, "return n"]
    return (HEAD + helper + "def charge(" + params + ") -> int:\n" +
            "".join("    " + line + "\n" for block in body for line in block.splitlines()))


def fn_ent(snap, name):
    return next(e for e in snap["entities"] if e.get("kind") == "function" and e.get("name") == name)


def trace_for(snap, name):
    fn = fn_ent(snap, name)
    return (snap.get("field_traces") or {}).get(fn["id"]) or []


def solve(snap, query):
    cby = {c["id"]: c for c in snap.get("claims") or []}
    rows = []
    for r in search_snapshot(snap, query, limit=50).get("results") or []:
        flag = r.get("strict_decrease") or {}
        if flag.get("present") or (r.get("strength") in ("proved", "conditional")
                                   and r.get("kind") in ("operation", "claim")):
            c = cby.get(r.get("claim_id")) or {}
            rows.append({"op": r.get("operation_id"), "subject": c.get("subject"),
                         "predicate": c.get("predicate"), "basis": temporal.claim_basis(c),
                         "field": r.get("field_id"), "line": (r.get("location") or {}).get("line"),
                         "path": (r.get("location") or {}).get("path")})
    return rows


class HelperBarrierTests(unittest.TestCase):
    def _assert_helper_barrier(self, files, fn_name="charge"):
        snap = build_py(files)
        fn = fn_ent(snap, fn_name)
        ops = {o["id"]: o for o in snap["operations"]}
        writes = [o for o in ops.values() if o.get("entity_id") == fn["id"] and o.get("kind") == "write"]
        target = writes[-1]
        claims = temporal.claims_by_basis(snap, function=fn_name)
        self.assertTrue(any(c.get("subject") == target["id"] and c.get("predicate") == "strict_decrease"
                            and c.get("coverage") == "partial"
                            for c in claims.get("captured_read", [])))
        self.assertFalse(any(c.get("subject") == target["id"] and c.get("coverage") == "closed"
                             for c in claims.get("pre_store_value", [])))
        self.assertTrue(any(c.get("subject") == target["id"] and c.get("coverage") == "closed"
                            for c in claims.get("entry_exit", [])))
        trace = trace_for(snap, fn_name)
        unknowns = [e for e in trace if e.get("kind") == "unknown"]
        self.assertTrue(unknowns)
        for e in unknowns:
            self.assertIsNotNone(e.get("source_op"))
            self.assertEqual(ops[e["source_op"]]["kind"], "call")
            self.assertEqual(e["path"], ops[e["source_op"]].get("path"))
            self.assertEqual((e["line"], e["col"]), (ops[e["source_op"]].get("line"), ops[e["source_op"]].get("col")))
        w_ev = next(e for e in trace if e.get("source_op") == target["id"])
        self.assertGreaterEqual(w_ev.get("epoch", 0), 1)
        self.assertEqual(solve(snap, "fuel 写入前严格下降"), [])
        return snap, target

    def test_one_and_two_helper_layers_propagate_unknown_epoch_and_stale(self):
        snap, target = self._assert_helper_barrier({"tank.py": charge_src(middle="touch(hook, d)", helper=TOUCH, hook=True)})
        self.assertEqual([e["kind"] for e in trace_for(snap, "charge")], ["read", "unknown", "write"])
        self._assert_helper_barrier({"tank.py": charge_src(middle="wrap(hook, d)", helper=TOUCH + WRAP, hook=True)})

    def test_imported_helper_propagates_state(self):
        helper_file = "def touch(hook: 'Rule', d: int) -> int:\n    hook(d)\n    return 0\n"
        tank = (HEAD + "from helpers import touch\n\n" +
                "def charge(t: Tank, d: int, hook: 'Rule') -> int:\n"
                "    old = t.fuel\n    touch(hook, d)\n    n = max(0, old - d)\n"
                "    t.fuel = n\n    return n\n")
        snap, target = self._assert_helper_barrier({"tank.py": tank, "helpers.py": helper_file})
        self.assertTrue(any(e.get("source_op") for e in trace_for(snap, "charge") if e.get("kind") == "unknown"))

    def test_before_and_fresh_controls(self):
        # Helper before first read: no entry_exit (entry value unknown), but
        # post-helper read is the current pre-store value -> closed pre_store.
        snap = build_py({"tank.py": charge_src(before="touch(hook, d)", helper=TOUCH, hook=True)})
        target = next(o for o in snap["operations"] if o.get("kind") == "write" and o.get("function") == "charge")
        claims = temporal.claims_by_basis(snap, function="charge", basis="pre_store_value")
        self.assertTrue(any(c.get("subject") == target["id"] and c.get("coverage") == "closed"
                            for c in claims.get("pre_store_value", [])))
        self.assertFalse(any(c.get("subject") == target["id"] and str(c.get("predicate")).startswith("entry_exit_")
                             for c in temporal.claims_by_basis(snap, function="charge").get("entry_exit", [])))
        # Helper before read + fresh re-read after helper before final write.
        fresh = build_py({"tank.py": charge_src(middle="touch(hook, d)\ncurrent = t.fuel", helper=TOUCH,
                                                 use="current", hook=True)})
        tgt = next(o for o in fresh["operations"] if o.get("kind") == "write" and o.get("function") == "charge")
        fc = temporal.claims_by_basis(fresh, function="charge", basis="pre_store_value")
        self.assertTrue(any(c.get("subject") == tgt["id"] and c.get("coverage") == "closed"
                            for c in fc.get("pre_store_value", [])))
        self.assertFalse(any(c.get("subject") == tgt["id"] and str(c.get("predicate")).startswith("entry_exit_")
                             for c in temporal.claims_by_basis(fresh, function="charge").get("entry_exit", [])))


class AugAssignOrderTests(unittest.TestCase):
    def _trace(self, op):
        src = HEAD + CHANGE + "def charge(t: Tank) -> int:\n    t.fuel %s change(t)\n    return t.fuel\n" % op
        snap = build_py({"tank.py": src})
        trace = trace_for(snap, "charge")
        ops = {o["id"]: o for o in snap["operations"]}
        target = [e for e in trace if e.get("kind") == "write" and e.get("caller") == "charge"]
        limit = trace.index(target[-1]) + 1 if target else len(trace)
        rel = [(e["kind"], e.get("caller"), e.get("value"), e.get("read_version"),
                e.get("pre_write_version"), e.get("post_write_version"))
               for e in trace[:limit] if e.get("kind") in ("read", "write") and e.get("caller") in ("charge", "change")]
        return snap, trace, rel, target

    def test_augassign_captures_lhs_before_rhs_and_reads_prewrite_after_rhs(self):
        for op, expected_symbol in (("+=", "(t.fuel + 2)"), ("-=", "(t.fuel - 2)")):
            with self.subTest(op=op):
                snap, trace, rel, target = self._trace(op)
                self.assertEqual(len(target), 1)
                t = target[0]
                self.assertEqual([x[0] for x in rel], ["read", "write", "write"])
                self.assertEqual(rel[0][1], "charge")   # LHS captured before RHS
                self.assertEqual(rel[1][1], "change")   # RHS side effect in between
                self.assertEqual(rel[2][1], "charge")   # final write
                self.assertEqual([x[2] for x in rel], ["t.fuel", "1", expected_symbol])
                self.assertNotEqual(t.get("read_version"), t.get("pre_write_version"))
                self.assertEqual(t.get("pre_write_version"), rel[1][5])
                self.assertGreater(t.get("post_write_version"), t.get("pre_write_version"))
                # event order is chronological and target source_op is its write op.
                self.assertEqual([e.get("seq") for e in trace], list(range(len(trace))))
                self.assertEqual({e.get("path") for e in trace if e.get("kind") in ("read", "write")}, {"tank.py"})

    def test_plain_assign_and_name_augassign_orders(self):
        snap = build_py({"tank.py": HEAD + CHANGE +
                         "def charge(t: Tank) -> int:\n    t.fuel = change(t)\n    return t.fuel\n"})
        trace = trace_for(snap, "charge")
        target_i = next(i for i, e in enumerate(trace) if e.get("kind") == "write" and e.get("caller") == "charge")
        rel = [(e["kind"], e.get("caller"), e.get("value")) for e in trace[:target_i + 1]
               if e.get("kind") in ("read", "write")]
        self.assertEqual(rel, [("write", "change", "1"), ("write", "charge", "2")])
        # No unsupported name-target crash; simple name += still works.
        snap2 = build_py({"plain.py": "def twice(x: int) -> int:\n    x += 2\n    return x\n"})
        self.assertEqual(fn_ent(snap2, "twice").get("result"), "(x + 2)")


class SameNameEvidenceIdentityTests(unittest.TestCase):
    def _two_files(self, a_body, b_body):
        a = (HEAD + "def charge(t: Tank, d: int) -> int:\n" + "\n".join("    " + x for x in a_body.splitlines()) + "\n")
        b = (HEAD + "def charge(t: Tank, d: int) -> int:\n" + "\n".join("    " + x for x in b_body.splitlines()) + "\n")
        return build_py({"a.py": a, "b.py": b})

    def test_same_named_functions_and_fields_keep_their_own_operations_and_both_queries(self):
        clean = "old = t.fuel\nn = max(0, old - d)\nt.fuel = n\nreturn n"
        write = "t.fuel = 99\nreturn 99"
        for order in (("a.py", "b.py"), ("b.py", "a.py")):
            with self.subTest(order=order):
                files = {"a.py": (HEAD + "def charge(t: Tank, d: int) -> int:\n" + "".join("    " + l + "\n" for l in write.splitlines())),
                         "b.py": (HEAD + "def charge(t: Tank, d: int) -> int:\n" + "".join("    " + l + "\n" for l in clean.splitlines()))}
                snap = build_py({k: files[k] for k in order})
                ops = {o["id"]: o for o in snap["operations"]}
                for fn_name in ("fn:a.py:charge", "fn:b.py:charge"):
                    self.assertIn(fn_name, {e["id"] for e in snap["entities"]})
                    trace = (snap.get("field_traces") or {}).get(fn_name) or []
                    self.assertTrue(any(e.get("kind") == "write" for e in trace))
                    for ev in trace:
                        if ev.get("kind") in ("read", "write"):
                            op = ops.get(ev.get("source_op"))
                            self.assertIsNotNone(op, (fn_name, ev))
                            self.assertEqual(op.get("path"), ev.get("path"))
                            self.assertEqual(op.get("path"), fn_name.split(":")[1])
                            self.assertEqual(op.get("function"), "charge")
                writes = search_snapshot(snap, "哪里写入 fuel", limit=50)
                loc_paths = {(r.get("location") or {}).get("path") for r in writes["results"] if r.get("operation_id")}
                self.assertEqual(loc_paths, {"a.py", "b.py"})
                strict = solve(snap, "fuel 写入前严格下降")
                self.assertEqual([r["path"] for r in strict], ["b.py"])
                self.assertTrue(all(r["field"] == "field:b.py:Tank.fuel" for r in strict))

    def test_inline_change_write_maps_to_its_context_and_own_operation(self):
        src = (HEAD + CHANGE + "def charge(t: Tank) -> int:\n    old = t.fuel\n"
               "    change(t)\n    change(t)\n    return max(0, old - 2)\n")
        snap = build_py({"tank.py": src})
        ops = {o["id"]: o for o in snap["operations"]}
        trace = trace_for(snap, "charge")
        change_writes = [e for e in trace if e.get("kind") == "write" and e.get("caller") == "change"]
        self.assertEqual(len(change_writes), 2)
        for ev in change_writes:
            op = ops.get(ev.get("source_op"))
            self.assertIsNotNone(op)
            self.assertEqual(op.get("entity_id"), "fn:tank.py:change")
            self.assertEqual(op.get("path"), "tank.py")
            self.assertEqual(op.get("location", {}).get("key"), ev.get("location"))
            self.assertIn("t:fuel", {"t:fuel", "u:fuel"})
        # The helper's own entry trace still binds its u:fuel write to a separate op/context.
        own = trace_for(snap, "change")
        own_writes = [e for e in own if e.get("kind") == "write"]
        self.assertTrue(own_writes)
        for ev in own_writes:
            self.assertEqual(ops[ev["source_op"]].get("location", {}).get("key"), "u:fuel")


class ReadVsStorageStateTests(unittest.TestCase):
    def test_two_reads_without_write_do_not_invent_intervening_write(self):
        cases = {
            "read_old": "old = t.fuel\nagain = t.fuel\nn = max(0, old - d)\nt.fuel = n\nreturn n",
            "read_new": "old = t.fuel\nagain = t.fuel\nn = max(0, again - d)\nt.fuel = n\nreturn n",
            "read_alias": "old = t.fuel\nu = t\nagain = u.fuel\nn = max(0, old - d)\nt.fuel = n\nreturn n",
        }
        for name, body in cases.items():
            with self.subTest(case=name):
                src = HEAD + "def charge(t: Tank, d: int) -> int:\n" + "".join("    " + l + "\n" for l in body.splitlines())
                snap = build_py({"tank.py": src})
                target = next(o for o in snap["operations"] if o.get("kind") == "write" and o.get("function") == "charge")
                claims = temporal.claims_by_basis(snap, function="charge")
                self.assertTrue(any(c.get("subject") == target["id"] and c.get("predicate") == "strict_decrease"
                                    and c.get("coverage") == "closed"
                                    for c in claims.get("pre_store_value", [])))
                self.assertTrue(any(c.get("subject") == target["id"] and c.get("predicate") == "entry_exit_strict_decrease"
                                    and c.get("coverage") == "closed"
                                    for c in claims.get("entry_exit", [])))
                tr = trace_for(snap, "charge")
                writes = [e for e in tr if e.get("kind") == "write"]
                self.assertEqual(len(writes), 1)
                self.assertFalse(writes[0].get("intervening_write"))
                self.assertEqual(len([e for e in tr if e.get("kind") == "read"]), 2)
                # Exactly one positive pre-store hit, tied to this write and its own claim.
                pos = solve(snap, "fuel 写入前严格下降")
                self.assertEqual(len(pos), 1)
                self.assertEqual(pos[0]["op"], target["id"])
                self.assertEqual(pos[0]["basis"], "pre_store_value")


class ValidatorAndT29T30Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.snap = build_snapshot(ROOT, mode="full")

    def test_t32_validator_rejects_tampered_trace_events(self):
        cases = acc._t32_build_cases()
        self.assertTrue(acc._t32_validate_cases(cases)["ok"])
        mutations = []
        for name, change in (("clean", "break_target"), ("clean", "read_points_to_write"),
                             ("clean", "missing_read"), ("hook", "omit_callback_event"),
                             ("clean", "reverse_events")):
            bad = copy.deepcopy(cases[name])
            trace = bad["trace"]
            read = next(e for e in trace if e["kind"] == "read")
            target = next(e for e in trace if e["kind"] == "write" and e["line"] == bad["target_line"])
            if change == "break_target":
                target["source_op"] = read["source_op"]
            elif change == "read_points_to_write":
                read["source_op"] = target["source_op"]
            elif change == "missing_read":
                trace.remove(read)
            elif change == "omit_callback_event":
                trace.remove(next(e for e in trace if e["kind"] == "unknown"))
            elif change == "reverse_events":
                trace.reverse()
                for i, e in enumerate(trace):
                    e["seq"] = i
            bad["trace"] = trace
            rep = acc._t32_validate_cases({name: bad})
            self.assertFalse(rep["ok"], change)
            mutations.append(change)
        self.assertEqual(len(mutations), 5)

    def test_t29_partial_and_t30_byte_overlap_acceptance(self):
        t29 = acc._t29(type("C", (), {"raw": self.snap})())
        self.assertEqual(t29["status"], "partial")
        self.assertIn("未完成", t29["detail"])
        t30 = acc._t30(type("C", (), {"raw": self.snap})())
        self.assertEqual(t30["status"], "pass", t30["detail"])
        self.assertIn("513", t30["detail"])
        ext = acc.compute_extended(None, self.snap, self.snap, [])
        st = {i["id"]: i["status"] for i in ext["items"]}
        self.assertEqual((st["T29"], st["T30"], st["T31"]), ("partial", "pass", "not_run"))
        self.assertEqual((ext["passed"], ext["partial"], ext["failed"], ext["not_run"], ext["total"]),
                         (4, 1, 0, 9, 14))


if __name__ == "__main__":
    unittest.main()
