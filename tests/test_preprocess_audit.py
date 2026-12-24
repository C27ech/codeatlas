"""Regression tests from preprocess-a983770 audit: return/claim consistency,
provider barriers, per-field evidence, publication checks, real batch work,
shared call chains, snapshot/scope-bound queries and projection limits."""
from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from codeatlas import engine, pipeline, preprocess, query_api
from codeatlas.pipeline import build_snapshot
from codeatlas.query_api import execute_query
from codeatlas.store import Store

BOX = "from dataclasses import dataclass\n\n@dataclass\nclass Box:\n    n: int\n"
PROBE = BOX + "\ndef probe(p: Box, q: Box) -> int:\n    p.n = 3\n    q.n = 8\n"
FRONT = BOX + '''
def fetch(p: Box) -> int:
    return p.n

def via(p: Box) -> int:
    return fetch(p)

def alpha(p: Box) -> int:
    return via(p)

def beta(p: Box) -> int:
    return via(p)

def other(p: Box) -> int:
    return p.n

def put(p: Box) -> int:
    p.n = 3
    return p.n

def mystery(p: Box) -> int:
    return hook(p)
'''


def build(source, sid="S", name="a.py", **kw):
    with tempfile.TemporaryDirectory(prefix="prep-audit-") as tmp:
        root = Path(tmp)
        if isinstance(source, dict):
            for path, text in source.items():
                (root / path).write_text(text, encoding="utf-8")
        else:
            (root / name).write_text(source, encoding="utf-8")
        return build_snapshot(root, mode="full", snapshot_id=sid, **kw)


def compact(x):
    return str(x).replace(" ", "")


def evidence(s, name="probe", path="a.py"):
    return next(e for e in s["storage_evidence"]["entries"]
                if e["function"] == name and e["path"] == path)


def field_id(s, name="n", path="a.py"):
    return next(e["id"] for e in s["entities"] if e["kind"] == "field"
                and e["name"] == name and e["path"] == path)


class StorageEvidenceConsistencyTests(unittest.TestCase):
    def test_return_value_not_overwritten_by_reads_and_claims_stay_conditional(self):
        direct = PROBE + "    return p.n\n"
        s = build(direct)
        ent = next(e for e in s["entities"] if e["id"] == "fn:a.py:probe")
        self.assertEqual(compact(ent["result"]), "if(alias(p,q),8,3)")
        unconditional = [c for c in s["claims"] if c["subject"] == ent["id"]
                         and c["predicate"] == "normal_return" and c["strength"] == "proved"
                         and c["coverage"] == "closed" and not c.get("assumptions")]
        self.assertEqual(unconditional, [])
        self.assertIn("条件返回", ent["summary"])
        self.assertNotEqual(ent["summary"].strip(), "正常返回 3。")

        unused = build(PROBE + "    saved = p.n\n    return 77\n")
        uent = next(e for e in unused["entities"] if e["id"] == "fn:a.py:probe")
        self.assertEqual(str(uent["result"]), "77")
        self.assertEqual(uent["summary"], "正常返回 77。")
        ev = evidence(unused)
        self.assertEqual([b["guard"] for b in ev["branches"]], ["same_object", "distinct_objects"])
        self.assertEqual([b["value"] for b in ev["branches"]], [8, 3])

        expr = build(PROBE + "    return p.n + 10\n")
        eent = next(e for e in expr["entities"] if e["id"] == "fn:a.py:probe")
        self.assertIn("+10", compact(eent["result"]))

        extra = build(PROBE + "    unused = q.n\n    return p.n\n")
        xent = next(e for e in extra["entities"] if e["id"] == "fn:a.py:probe")
        self.assertEqual(compact(xent["result"]), "if(alias(p,q),8,3)")

        same_ret = build(PROBE + "    return q.n\n")
        sent = next(e for e in same_ret["entities"] if e["id"] == "fn:a.py:probe")
        self.assertEqual(str(sent["result"]), "8")

    def test_assumption_builds_and_no_entry_default(self):
        direct = PROBE + "    return p.n\n"
        same = build(direct, sid="S1", alias_assumptions={"probe": "same_object"})
        sep = build(direct, sid="S2", alias_assumptions={"probe": "distinct_objects"})
        self.assertEqual(str(next(e for e in same["entities"] if e["id"] == "fn:a.py:probe")["result"]), "8")
        self.assertEqual(str(next(e for e in sep["entities"] if e["id"] == "fn:a.py:probe")["result"]), "3")
        default = build(direct, sid="S0")
        self.assertEqual(len(evidence(default)["branches"]), 2)
        unknown = build(
            "from dataclasses import dataclass\n\n@dataclass\nclass Box:\n    n: int\n\n"
            "def probe(p: Box, q: Box) -> int:\n    q.n = 8\n    return p.n\n", sid="S3")
        ev = evidence(unknown)
        self.assertEqual(ev["branches"][0]["guard"], "same_object")
        distinct = ev["branches"][1]
        self.assertEqual(distinct["guard"], "distinct_objects")
        self.assertIsNone(distinct["value"])
        self.assertEqual(distinct["coverage"], "partial")
        self.assertTrue(distinct["gaps"])
        ent = next(e for e in unknown["entities"] if e["id"] == "fn:a.py:probe")
        self.assertNotEqual(compact(ent["result"]), "8")

    def test_inline_provider_callback_barrier_cross_file_and_two_fields(self):
        inline_src = (BOX + "\ndef change(r: Box) -> int:\n    r.n = 9\n    return 0\n\n"
                      "def probe(p: Box) -> int:\n    p.n = 3\n    change(p)\n    return p.n\n")
        s = build(inline_src)
        ev = evidence(s)["branches"][0]
        self.assertEqual((ev["value"], ev["provider_line"], ev["coverage"]), (9, 8, "closed"))
        op = next(o for o in s["operations"] if o["id"] == ev["provider_op"])
        self.assertEqual((op["function"], op["kind"]), ("change", "write"))

        callback = build(BOX + "\ndef probe(p: Box) -> int:\n    p.n = 3\n    hook(p)\n    return p.n\n")
        cev = evidence(callback)["branches"][0]
        self.assertIsNone(cev["value"]); self.assertIsNone(cev["provider_op"])
        self.assertNotEqual(cev["coverage"], "closed")
        self.assertTrue(cev["gaps"])
        self.assertEqual(cev["historical_provider"]["provider_line"], 8)

        b_src = (BOX + "\ndef probe(p: Box, q: Box) -> int:\n    p.n = 3\n"
                 "    q.n = 9\n    return p.n\n")
        both = build({"a.py": PROBE + "    return p.n\n", "b.py": b_src})
        bev = evidence(both, path="b.py")
        reads = [x["read_op"] for x in bev["branches"]]
        providers = [x["provider_op"] for x in bev["branches"]]
        self.assertTrue(all(":b.py:" in x for x in reads + providers))
        self.assertEqual([x["value"] for x in bev["branches"]], [9, 3])

        m_src = BOX.rstrip("\n") + "\n    m: int\n\n" + (
            "def probe(p: Box, q: Box) -> int:\n    p.n = 3\n    p.m = 4\n    return p.n + p.m\n")
        m = build(m_src)
        fid_n, fid_m = field_id(m, "n"), field_id(m, "m")
        self.assertEqual(sorted(m["preprocess"]["usage"][fid_n]["storage_evidence"][0].keys())[:1], ["assumptions"])
        for fid in (fid_n, fid_m):
            sels = m["preprocess"]["usage"][fid]["storage_evidence"]
            self.assertTrue(sels)
            self.assertTrue(all(b["field_id"] == fid for e in sels for b in e["branches"]))
        self.assertEqual({e["field_id"] for e in m["storage_evidence"]["entries"]}, {fid_n, fid_m})

    def test_equal_values_keep_distinct_providers_and_states(self):
        s = build(PROBE.replace("= 8", "= 3") + "    return p.n\n")
        ev = evidence(s)
        self.assertEqual(sorted([b["value"], b["provider_line"]] for b in ev["branches"]),
                         [[3, 8], [3, 9]])
        self.assertEqual(len({b["provider_state"] for b in ev["branches"]}), 2)


class PublicationValidationTests(unittest.TestCase):
    def mutate_and_expect_reject(self, tag):
        src = PROBE + "    return p.n\n"
        if tag == "swap-equal":
            src = src.replace("= 8", "= 3")
        raw = build(src, sid="new")
        prep = raw["preprocess"]
        fid = field_id(raw)
        if tag == "missing-support":
            prep["checks"][0]["supports"].append("op:missing")
        elif tag == "missing-partition":
            prep["manifest"]["partition_refs"] = [{"id": "missing"}]
        elif tag == "wrong-snapshot":
            prep["manifest"]["snapshot_id"] = "elsewhere"
        elif tag == "missing-checks":
            del prep["checks"]
        elif tag == "missing-usage":
            del prep["usage"]
        elif tag == "missing-index":
            del prep["indexes"]
        elif tag == "bad-digest":
            prep["manifest"]["input_digest"] = "0" * 64
        elif tag == "dangling-packet-check":
            prep["packets"][fid]["checks"][0] = "check:missing"
        elif tag == "missing-reverse":
            prep["indexes"]["relations_by_type"]["READS"]["target"].pop(fid)
        elif tag == "bad-root-provider":
            raw["storage_evidence"]["entries"][0]["branches"][0]["provider_op"] = "op:missing"
        elif tag == "bad-field-copy":
            prep["usage"][fid]["storage_evidence"][0]["branches"][0]["provider_op"] = "op:missing"
        elif tag == "bad-packet-copy":
            prep["packets"][fid]["storage_evidence"][0]["branches"][0]["provider_op"] = "op:missing"
        elif tag in ("swap-providers", "swap-equal", "read-as-write", "missing-state", "missing-read", "changed-value"):
            branches = raw["storage_evidence"]["entries"][0]["branches"]
            same = next(b for b in branches if b["guard"] == "same_object")
            diff = next(b for b in branches if b["guard"] == "distinct_objects")
            if tag in ("swap-providers", "swap-equal"):
                for k in ("provider_op", "provider_line", "provider_col", "provider_event", "provider_state"):
                    same[k], diff[k] = diff[k], same[k]
            elif tag == "read-as-write":
                same["provider_op"] = same["read_op"]
            elif tag == "missing-state":
                same["provider_state"] = "state:missing"
            elif tag == "missing-read":
                same["read_result"] = "value:missing"
            elif tag == "changed-value":
                same["value"] = 77
        self.assertTrue(preprocess.validate_preprocess(raw), tag)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "p"; root.mkdir()
            store = Store(Path(tmp) / "db.sqlite3", root)
            store.save_snapshot(build("def old(x: int) -> int:\n    return x\n", sid="old", seq=1))
            with self.assertRaises(ValueError):
                store.save_snapshot(raw, set_current=True)
            self.assertEqual(store.current_snapshot_id(), "old")
            self.assertIsNone(store.get_snapshot_raw("new"))

    def test_rejects_all_tampered_publication_variants(self):
        for tag in ("missing-support", "missing-partition", "wrong-snapshot", "missing-checks",
                    "missing-usage", "missing-index", "bad-digest", "dangling-packet-check",
                    "missing-reverse", "bad-root-provider", "bad-field-copy", "bad-packet-copy",
                    "swap-providers", "swap-equal", "read-as-write", "missing-state",
                    "missing-read", "changed-value"):
            with self.subTest(tag=tag):
                self.mutate_and_expect_reject(tag)

    def test_good_and_equal_value_publications_succeed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "p"; root.mkdir()
            store = Store(Path(tmp) / "db.sqlite3", root)
            good = build(PROBE + "    return p.n\n", sid="good", seq=1)
            store.save_snapshot(good, set_current=True)
            self.assertEqual(store.current_snapshot_id(), "good")
            eq = build(PROBE.replace("= 8", "= 3") + "    return p.n\n", sid="eq", seq=2)
            store.save_snapshot(eq, set_current=True)
            self.assertEqual(store.current_snapshot_id(), "eq")


class BatchAndCoverageTests(unittest.TestCase):
    def test_real_preprocess_batching_only_derives_needed_subjects(self):
        s = build(FRONT, sid="F")
        full_ids = [c["check_id"] for c in s["preprocess"]["checks"]]
        calls = []
        orig = preprocess.derive_checks

        def counted(*a, **kw):
            out = orig(*a, **kw)
            calls.append([c["check_id"] for c in out["checks"]])
            return out

        with tempfile.TemporaryDirectory(prefix="prep-batch-") as tmp:
            root = Path(tmp); (root / "a.py").write_text(FRONT, encoding="utf-8")
            with patch.object(preprocess, "derive_checks", side_effect=counted):
                first = build_snapshot(root, mode="full", snapshot_id="S", prep_batch_limit=1)
                cur = first["preprocess"]["manifest"]["next_cursor"]
                second = build_snapshot(root, mode="full", snapshot_id="S", prep_batch_limit=1,
                                        prep_cursor=cur)
        self.assertEqual([len(first["preprocess"]["checks"]), len(second["preprocess"]["checks"])], [1, 2])
        self.assertFalse(all(set(c) == set(full_ids) for c in calls))
        self.assertGreater(len(full_ids), max(len(c) for c in calls))

    def test_after_last_batch_rejected_and_config_input_in_inventory(self):
        with tempfile.TemporaryDirectory(prefix="prep-batch2-") as tmp:
            root = Path(tmp)
            (root / "0.py").write_text("def f0(x: int) -> int:\n    return x\n", encoding="utf-8")
            (root / "1.py").write_text("def f1(x: int) -> int:\n    return x\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                build_snapshot(root, mode="full", snapshot_id="E", batch_limit=1, batch_offset=2)
        with tempfile.TemporaryDirectory(prefix="prep-cfg-") as tmp:
            root = Path(tmp); (root / "tests").mkdir()
            (root / "tests" / "tiny.py").write_text("def tiny(x: int) -> int:\n    return x+1\n", encoding="utf-8")
            (root / "codeatlas.config.json").write_text(json.dumps({
                "sources": [{"path": "tests/tiny.py", "role": "source"}]}), encoding="utf-8")
            conf = build_snapshot(root, mode="full", snapshot_id="cfg")
            self.assertEqual([f["path"] for f in conf["files"]], ["tests/tiny.py"])
            self.assertEqual([e["path"] for e in conf["inventory"]["entries"] if e["selected"]],
                             ["tests/tiny.py"])

    def test_shared_chains_open_context_impact_anchors_and_full_function_coverage(self):
        s = build(FRONT, sid="F")
        fid = field_id(s)
        u = s["preprocess"]["usage"][fid]
        self.assertEqual(sorted(u["read_entries"]), ["alpha", "beta", "fetch", "other", "put", "via"])
        self.assertEqual(sorted(ch for ch in u["known_chains"] if ch and ch[0] in ("alpha", "beta")),
                         [["alpha", "via", "fetch"], ["beta", "via", "fetch"]])
        self.assertFalse(any("only" in (c.get("requirement") or {}) for c in s["preprocess"]["checks"]
                             if c.get("observation") == "direct_reader_functions"))
        req = [{"subject_id": fid, "observation": "direct_reader_functions",
                "only": ["fn:a.py:fetch", "fn:a.py:other", "fn:a.py:put"]}]
        with tempfile.TemporaryDirectory(prefix="prep-req-") as tmp:
            root = Path(tmp); (root / "a.py").write_text(FRONT, encoding="utf-8")
            explicit = build_snapshot(root, mode="full", snapshot_id="R1", check_requirements=req)
        self.assertTrue(all("only" in (c.get("requirement") or {}) for c in explicit["preprocess"]["checks"]
                            if c.get("observation") == "direct_reader_functions" and c.get("subject_id") == fid))
        mystery = next(e["id"] for e in s["entities"] if e["kind"] == "function" and e["name"] == "mystery")
        op = next(o for o in s["operations"] if o["entity_id"] == mystery and o["kind"] == "call")
        c3 = [c for c in s["preprocess"]["checks"]
              if c["subject_id"] == mystery and c["template_id"] == "C03"]
        self.assertTrue(c3 and all(c["coverage"] != "closed" and c["missing"] for c in c3))
        self.assertIn(op["id"], json.dumps(s["preprocess"]["impact_base"][mystery]["unknown_frontier"]))
        put = next(e["id"] for e in s["entities"] if e["kind"] == "function" and e["name"] == "put")
        writeid = next(o["id"] for o in s["operations"] if o["function"] == "put" and o["kind"] == "write")
        self.assertIn(writeid, s["preprocess"]["impact_base"][put]["write_anchors"])
        many = build("".join("def calc_%03d(x: int) -> int:\n    return x + 1\n\n" % i
                             for i in range(130)), sid="M")
        funcs = {e["id"] for e in many["entities"] if e["kind"] == "function"}
        self.assertEqual(len(funcs), 130)
        self.assertEqual(funcs & set(many["preprocess"]["packets"]), funcs)
        self.assertEqual(funcs & set(many["preprocess"]["usage"]), funcs)
        completed = {c["subject_id"] for c in many["preprocess"]["checks"]
                     if c["template_id"] == "C01"}
        self.assertEqual(funcs - completed, set())

    def test_c_capability_and_asm_value_version_checks(self):
        sc = build({"a.c": "unsigned int twice(unsigned int x) {return x + x;}\n"}, sid="C")
        cap = sc["preprocess"]["capabilities"].get("c") or {}
        calc = next(e for e in sc["entities"] if e["kind"] == "function" and e["name"] == "twice")["result"]
        self.assertTrue(calc)
        self.assertTrue(cap.get("available") and cap.get("executed"))
        sa = build({"x.s": ".text\n.globl probe\nprobe:\n    movl $7, %eax\n    retq\n"}, sid="A")
        versions = {e["id"] for e in sa["entities"] if e["kind"] == "value_version"}
        self.assertTrue(versions)
        subjects = {c["subject_id"] for c in sa["preprocess"]["checks"]}
        self.assertEqual(sorted(versions - subjects), [])


class QueryBindingProjectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.s = build(FRONT, sid="F")
        cls.fid = field_id(cls.s)
        cls.ops = {o["id"]: o for o in cls.s["operations"]}

    def q(self, request):
        return execute_query(self.s, request)

    def test_snapshot_binding_and_scope_validation(self):
        bad = self.q({"v": "ca-query-1", "snapshot": "other-version", "op": "inspect",
                      "args": {"ids": [self.fid], "parts": ["definition"]}})
        self.assertEqual(bad["status"], "error")
        entry_missing = self.q({"v": "ca-query-1", "snapshot": "F", "op": "walk",
                                "args": {"seeds": [self.fid], "edge": "READS", "direction": "in",
                                         "evidence": "verified"}, "scope": {"entry_id": "missing"}})
        self.assertEqual(entry_missing["error"], "unresolved_id")
        for key in ("guard_ids",):
            r = self.q({"v": "ca-query-1", "snapshot": "F", "op": "walk",
                        "args": {"seeds": [self.fid], "edge": "READS", "direction": "in",
                                 "evidence": "verified"}, "scope": {key: ["nonexistent"]}})
            self.assertEqual(r["error"], "unresolved_id")
        self.assertEqual(r["rows"], [])
        r = self.q({"v": "ca-query-1", "snapshot": "F", "op": "inspect",
                    "args": {"ids": [self.fid], "parts": ["context"]},
                    "scope": {"entry_id": "nonexistent"}})
        self.assertEqual(r["error"], "unresolved_id")

    def test_reads_scope_direction_and_open_call_frontier(self):
        other = next(e["id"] for e in self.s["entities"] if e["kind"] == "function" and e["name"] == "other")
        read = next(k for k, v in self.ops.items() if v["entity_id"] == other and v["kind"] == "read")
        r = self.q({"v": "ca-query-1", "snapshot": "F", "op": "walk",
                    "args": {"seeds": [self.fid], "edge": "READS", "direction": "in",
                             "evidence": "verified"}, "scope": {"entry_id": other}})
        self.assertEqual([row["source"] for row in r["rows"]], [read])
        r_all = self.q({"v": "ca-query-1", "snapshot": "F", "op": "walk",
                        "args": {"seeds": [self.fid], "edge": "READS", "direction": "in",
                                 "evidence": "verified"}})
        self.assertTrue(r_all["rows"])
        for row in r_all["rows"]:
            self.assertEqual(row["id"], row["source"])
            self.assertEqual(row["span"][1], self.ops[row["source"]]["line"])
        out = self.q({"v": "ca-query-1", "snapshot": "F", "op": "walk",
                      "args": {"seeds": [read], "edge": "READS", "direction": "out",
                               "evidence": "verified"}})
        self.assertEqual(out["ids"], [self.fid])
        mystery = next(e["id"] for e in self.s["entities"] if e["kind"] == "function" and e["name"] == "mystery")
        ext = next(o["id"] for o in self.s["operations"] if o["entity_id"] == mystery and o["kind"] == "call")
        op = self.q({"v": "ca-query-1", "snapshot": "F", "op": "walk",
                     "args": {"seeds": [ext], "edge": "CALLS", "direction": "out",
                              "evidence": "verified"}})
        self.assertFalse(op["coverage"]["closed"])
        self.assertTrue(op["gaps"] or op["candidates"])

    def test_inspect_projection_pagination_and_cursor_query_binding(self):
        r = self.q({"v": "ca-query-1", "snapshot": "F", "op": "inspect",
                    "args": {"ids": [self.fid, next(e["id"] for e in self.s["entities"]
                                                    if e["kind"] == "function" and e["name"] == "other")],
                             "parts": ["definition"]}, "limit": 1})
        self.assertEqual(len(r["rows"]), 1)
        self.assertFalse(r["page"]["complete"]); self.assertIsNotNone(r["page"]["cursor"])
        small = self.q({"v": "ca-query-1", "snapshot": "F", "op": "inspect",
                        "args": {"ids": [self.fid], "parts": ["definition"]}})
        self.assertFalse(any(small.get(k) for k in ("usage", "checks", "packet",
                                                    "materials_usage", "materials_storage_evidence")))
        self.assertFalse(set(small["rows"][0]) & {"packet", "context", "effects", "usage",
                                                 "storage_evidence", "checks"})
        # Pagination cursor binds op+args/scope, not only the snapshot.
        many = build("".join("def calc_%03d(x: int) -> int:\n    return x + 1\n\n" % i
                             for i in range(130)), sid="M")
        def lookup(prefix, **kw):
            return execute_query(many, {"v": "ca-query-1", "snapshot": "M", "op": "lookup",
                                        "args": {"any": [{"namespace": "symbol", "text": prefix, "match": "prefix"}],
                                                 "kinds": ["function"]}, "limit": 1, **kw})
        start = lookup("calc_0")
        cur = start["page"]["cursor"]
        nxt = lookup("calc_0", cursor=cur)
        self.assertEqual(start["ids"] + nxt["ids"],
                         ["fn:a.py:calc_000", "fn:a.py:calc_001"])
        replay = lookup("calc_1", cursor=cur)
        self.assertEqual(replay["status"], "error")
        self.assertEqual(replay["error"], "invalid_query")

    def test_cold_read_uses_only_published_material(self):
        raw = json.loads(json.dumps(self.s))
        before = json.dumps(raw)
        fid = self.fid
        stored_checks = [c for c in raw["preprocess"]["checks"] if c["subject_id"] == fid]
        banned = []

        def deny(*a, **kw):
            banned.append("unexpected")
            raise AssertionError("recomputed")

        names = ("pipeline.build_snapshot", "pipeline.load_project_inputs", "pipeline.run_preprocess",
                 "preprocess.run_preprocess", "preprocess.derive_checks", "preprocess.collect_usage",
                 "preprocess.build_index", "query_index.build_index", "checklist.derive_checks",
                 "usage.collect_usage", "storage_frontend.analyze_entry", "engine.analyze_entry")
        from contextlib import ExitStack
        with ExitStack() as stack:
            for name in names:
                mod, attr = name.split(".")
                stack.enter_context(patch("codeatlas.%s.%s" % (mod, attr), side_effect=deny))
            from codeatlas import checklist, query_index, storage_frontend, usage
            for mod, attr in ((checklist, "derive_checks"), (usage, "collect_usage"),
                              (query_index, "build_index"), (storage_frontend, "analyze_entry")):
                stack.enter_context(patch.object(mod, attr, side_effect=deny))
            r = execute_query(raw, {"v": "ca-query-1", "snapshot": "F", "op": "inspect",
                                    "args": {"ids": [fid], "parts": ["context", "support", "gaps", "effects"]}})
        row = r["rows"][0]
        self.assertFalse(banned)
        self.assertEqual(row["checks"], stored_checks)
        self.assertEqual(row["usage"], raw["preprocess"]["usage"][fid])
        self.assertEqual(row["packet"], raw["preprocess"]["packets"][fid])
        self.assertEqual(raw, json.loads(before))


if __name__ == "__main__":
    unittest.main()
