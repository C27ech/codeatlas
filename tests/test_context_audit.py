"""Product regressions for context-37bbe1d: entry/context identity, accessor
extraction equivalence, scoped query paths/guards, budget frontiers, stateful
resume and derivation-aware publication checks."""
from __future__ import annotations

import copy
import itertools
import json
import tempfile
import threading
import unittest
import urllib.request
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from codeatlas import preprocess
from codeatlas.pipeline import build_snapshot
from codeatlas.query_api import execute_query
from codeatlas.server import AppState, make_server
from codeatlas.store import Store

BOX = "from dataclasses import dataclass\n\n@dataclass\nclass Box:\n    n: int\n"
PAIR = BOX + """
def probe(p: Box, q: Box) -> int:
    p.n = 0
    q.n = 7
    return p.n
"""
SHARE = BOX + """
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
"""
CALLERS = BOX + """
def set_n(r: Box, x: int) -> int:
    r.n = x
    return 0

def one(p: Box) -> int:
    set_n(p, 11)
    return p.n

def two(p: Box) -> int:
    set_n(p, 22)
    return p.n
"""
INDIRECT = BOX + """
def read_n(r: Box) -> int:
    return r.n

def probe(p: Box, q: Box) -> int:
    p.n = 0
    q.n = 7
    return read_n(p)
"""


def build(source, sid="S", **kw):
    with tempfile.TemporaryDirectory(prefix="ctx-test-") as d:
        root = Path(d)
        if isinstance(source, dict):
            for path, text in source.items():
                (root / path).write_text(text, encoding="utf-8")
        else:
            (root / "a.py").write_text(source, encoding="utf-8")
        return build_snapshot(root, mode="full", snapshot_id=sid, **kw)


def q(snap, op, args, **kw):
    return execute_query(snap, {"v": "ca-query-1", "snapshot": snap["id"], "op": op,
                                "args": args, **kw})


def fn(name, path="a.py"):
    return "fn:%s:%s" % (path, name)


def entity(snap, eid):
    return next(e for e in snap["entities"] if e["id"] == eid)


def field(snap):
    return next(e["id"] for e in snap["entities"] if e["kind"] == "field" and e["name"] == "n")


class AccessorEquivalenceTests(unittest.TestCase):
    def test_72_equivalent_rewrites_exact_and_no_contradictions(self):
        def fixture(names, nums, order, selected, depth):
            body = BOX + "\ndef get(x: Box) -> int:\n    return x.n\n\ndef relay(y: Box) -> int:\n    return get(y)\n\n"
            body += "def probe(%s: Box, %s: Box) -> int:\n" % names
            for i in order:
                body += "    %s.n = %d\n" % (names[i], nums[i])
            target = names[selected]
            body += "    return " + [target + ".n", "get(" + target + ")", "relay(" + target + ")"][depth] + "\n"
            return body
        for (names, nums, order, selected, depth) in itertools.product(
                [("p", "q"), ("left", "right")], [(0, 7), (19, 3), (4, 4)], [(0, 1), (1, 0)], (0, 1), (0, 1, 2)):
            with self.subTest(names=names, nums=nums, order=order, selected=selected, depth=depth):
                s = build(fixture(names, nums, order, selected, depth))
                oracle = {"same_object": nums[order[-1]], "distinct_objects": nums[selected]}
                ent = entity(s, fn("probe"))
                claims = [c for c in s["claims"] if c["subject"] == fn("probe")
                          and c["predicate"] == "normal_return"]
                answers = {}
                false = []
                for c in claims:
                    try:
                        v = int(str(c.get("value")))
                    except ValueError:
                        continue
                    sc = c.get("scope") or {}
                    guard = sc.get("alias_condition")
                    if guard in oracle:
                        answers[guard] = v
                        if oracle[guard] != v:
                            false.append((guard, v))
                    elif (c.get("strength") == "proved" and c.get("quantifier") == "all"
                          and c.get("coverage") == "closed" and not c.get("guard_ids")
                          and not sc.get("guard_ids") and not c.get("assumptions")
                          and not sc.get("preconditions")):
                        for key, expected in oracle.items():
                            answers[key] = v
                            if expected != v:
                                false.append((key, v))
                self.assertEqual(false, [])
                self.assertEqual(answers, oracle)
                self.assertFalse(ent.get("status") == "unknown")
        # A helper entry with equal branch values must stay unconditional.
        s = build(INDIRECT)
        self.assertEqual(str(entity(s, fn("probe"))["result"]), "if(alias(p,q),7,0)")

    def test_shared_helper_states_ambiguity_three_refs_and_cross_file(self):
        s = build(CALLERS)
        makers = {}
        for fname in ("one", "two"):
            entry = next(e for e in s["storage_evidence"]["entries"] if e["entry_id"] == fn(fname))
            b = entry["branches"][0]
            makers[fname] = (b["value"], b["provider_state"], b["provider_op"])
        self.assertEqual([makers["one"][0], makers["two"][0]], [11, 22])
        self.assertEqual(makers["one"][2], makers["two"][2])
        self.assertNotEqual(makers["one"][1], makers["two"][1])
        same = build(CALLERS.replace("22", "11"))
        vals = []
        states = []
        for fname in ("one", "two"):
            b = next(e for e in same["storage_evidence"]["entries"]
                     if e["entry_id"] == fn(fname))["branches"][0]
            vals.append(b["value"]); states.append(b["provider_state"])
        self.assertEqual(vals, [11, 11]); self.assertNotEqual(states[0], states[1])

        with self.assertRaises(ValueError):
            build({"a.py": PAIR, "b.py": PAIR}, alias_assumptions={"probe": "same_object"})
        qual = build({"a.py": PAIR, "b.py": PAIR},
                     alias_assumptions={fn("probe"): "same_object"})
        counts = {e["path"]: len(e["branches"]) for e in qual["storage_evidence"]["entries"]}
        self.assertEqual(counts, {"a.py": 1, "b.py": 2})

        three = build(BOX + "\ndef probe(p: Box, q: Box, r: Box) -> int:\n"
                      "    p.n = 3\n    q.n = 5\n    r.n = 7\n    return p.n\n")
        proofs = [c for c in three["claims"] if c["subject"] == fn("probe")
                  and c["predicate"] == "normal_return" and c["strength"] == "proved"
                  and c["coverage"] == "closed" and str(c["value"]).isnumeric()
                  and not c.get("guard_ids") and not c.get("assumptions")]
        self.assertEqual(proofs, [])
        self.assertTrue(any(e.get("conservative") for e in three["storage_evidence"]["entries"]))
        xfile = {"a.py": "from b import update\n" + BOX + "\ndef probe(p: Box) -> int:\n"
                         "    p.n = 2\n    update(p)\n    return p.n\n",
                 "b.py": BOX + "\ndef update(q: Box) -> int:\n    q.n = 9\n    return 0\n"}
        cross = build(xfile)
        pe = entity(cross, fn("probe"))
        self.assertEqual(pe.get("status"), "partial")
        self.assertIsNone(pe.get("result"))
        self.assertTrue(any("cross_file_type_identity" in (b.get("gaps") or [])
                            for e in cross["storage_evidence"]["entries"]
                            for b in e["branches"]))


class ContextQueryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.share = build(SHARE)
        cls.fid = field(cls.share)
        cls.pair = build(PAIR)

    def test_entry_scoped_walk_and_event_usage(self):
        s, fid = self.share, self.fid
        rels = {r["id"]: r for r in s["relations"]}
        for who in ("other", "alpha", "beta", "via", "fetch"):
            with self.subTest(entry=who):
                r = q(s, "walk", {"seeds": [fid], "edge": "READS", "direction": "in",
                                  "evidence": "verified"}, scope={"entry_id": fn(who)})
                self.assertEqual([rels[x["relation"]]["scope"]["entry"] for x in r["rows"]], [who])
                ins = q(s, "inspect", {"ids": [fid], "parts": ["context"]}, scope={"entry_id": fn(who)})
                self.assertEqual([e["entry_id"] for e in ins["usage"]["event_refs"]], [fn(who)])
        read_op = next(o["id"] for o in s["operations"] if o["function"] == "fetch" and o["kind"] == "read")
        self.assertEqual(q(s, "walk", {"seeds": [read_op], "edge": "READS", "direction": "out",
                                       "evidence": "verified"}, scope={"entry_id": fn("alpha")})["ids"], [fid])
        alpha_call = next(o["id"] for o in s["operations"] if o["function"] == "alpha" and o["kind"] == "call")
        via_call = next(o["id"] for o in s["operations"] if o["function"] == "via" and o["kind"] == "call")
        out = q(s, "walk", {"seeds": [alpha_call], "edge": "CALLS", "direction": "out",
                            "evidence": "verified"})
        self.assertEqual([row["target"] for row in out["rows"]], [fn("via")])
        self.assertEqual(out["ids"], [fn("via")])
        trans = q(s, "walk", {"seeds": [fn("fetch")], "edge": "CALLS", "direction": "in",
                              "evidence": "verified"}, scope={"entry_id": fn("alpha")})
        self.assertEqual(trans["ids"], [via_call])

    def test_scope_types_paths_guards_and_reverse_consumers(self):
        s, fid = self.share, self.fid
        r = q(s, "walk", {"seeds": [fid], "edge": "READS", "direction": "in",
                          "evidence": "verified"}, scope={"guard_ids": [fn("alpha")]})
        self.assertEqual(r["status"], "error")
        r = q(s, "walk", {"seeds": [fid], "edge": "READS", "direction": "in",
                          "evidence": "verified"}, scope={"entry_id": fid})
        self.assertEqual(r["status"], "error")
        # Assembly value-flow scope uses its entry/function identity.
        asm = build({"u.s": ".text\n.globl probe\nprobe:\n    movl $7, %eax\n    addl $4, %eax\n    retq\n"})
        afn = next(e["id"] for e in asm["entities"] if e["kind"] == "function")
        flow = next(r for r in asm["relations"] if r["type"] == "FLOWS_TO")
        self.assertEqual(q(asm, "walk", {"seeds": [flow["source"]], "edge": "FLOWS_TO",
                                         "direction": "out", "evidence": "verified"},
                           scope={"entry_id": afn})["ids"], [flow["target"]])
        self.assertEqual(q(asm, "walk", {"seeds": [flow["target"]], "edge": "FLOWS_TO",
                                         "direction": "in", "evidence": "verified"},
                           scope={"entry_id": afn})["ids"], [flow["source"]])

        # Pair guards: filter branches and reverse-link provider writes to reads.
        p = self.pair
        branches = next(e for e in p["storage_evidence"]["entries"] if e["entry_id"] == fn("probe"))["branches"]
        self.assertEqual({b["guard"] for b in branches}, {"same_object", "distinct_objects"})
        for b in branches:
            ins = q(p, "inspect", {"ids": [fn("probe")], "parts": ["support"]},
                    scope={"guard_ids": b["guard_ids"], "entry_id": fn("probe")})
            se = ins["storage_evidence"]
            self.assertEqual([x["guard"] for e in se for x in e["branches"]], [b["guard"]])
            rev = q(p, "inspect", {"ids": [b["provider_op"]],
                                    "parts": ["context", "support", "effects", "gaps"]})
            text = json.dumps(rev, ensure_ascii=False)
            self.assertIn(b["read_result"], text)
            self.assertIn(b["guard_ids"][0], text)
            self.assertEqual(rev["provider_consumers"][0]["guard"], b["guard"])
        both = [b["guard_ids"][0] for b in branches]
        conf = q(p, "inspect", {"ids": [fn("probe")]}, scope={"guard_ids": both})
        self.assertEqual(conf["status"], "error")
        self.assertEqual(conf["rows"], [])

        # Ownership path_edges must be a connected chain under the requested view.
        member = {"path": "a.py", "symbol": "fetch"}
        manifest = {"schema": "ca-ownership-1", "view": {"id": "product", "title": "Product"},
                    "groups": [{"id": "root", "name": "Root"}, {"id": "left", "name": "Left", "parent": "root"},
                               {"id": "right", "name": "Right", "parent": "root"}],
                    "memberships": [{"id": side + "-fetch", "upper": side, "member": member,
                                     "category": "功能归属"} for side in ("left", "right")]}
        group = build({"a.py": SHARE, "groups.json": json.dumps(manifest),
                       "codeatlas.config.json": json.dumps({"sources": [{"path": "a.py", "role": "source"}],
                                                           "ownership_files": ["groups.json"]})})
        edges = {(r["source"], r["target"]): r["id"] for r in group["relations"] if r["type"] == "CONTAINS"}
        left, right, root = ["group:product:" + x for x in ("left", "right", "root")]
        both_parents = q(group, "walk", {"seeds": [fn("fetch")], "edge": "CONTAINS", "direction": "in",
                                         "evidence": "verified"}, scope={"view_id": "product"})
        self.assertEqual(sorted(both_parents["ids"]), [left, right])
        for first, second, expected in ((left, left, [left]), (right, right, [right])):
            r = q(group, "walk", {"seeds": [fn("fetch")], "edge": "CONTAINS", "direction": "in",
                                  "evidence": "verified"},
                  scope={"view_id": "product", "path_edges": [edges[(root, first)], edges[(second, fn("fetch"))]]})
            self.assertEqual(r["ids"], expected)
        bad = q(group, "walk", {"seeds": [fn("fetch")], "edge": "CONTAINS", "direction": "in",
                                "evidence": "verified"},
                scope={"view_id": "product", "path_edges": [edges[(root, left)], edges[(right, fn("fetch"))]]})
        self.assertEqual((bad["status"], bad["rows"]), ("error", []))


class UsageBudgetAndResumeTests(unittest.TestCase):
    def test_path_budget_and_invalidation_dependencies(self):
        s = build(SHARE); fid = field(s)
        u = s["preprocess"]["usage"][fid]
        self.assertTrue({tuple(c) for c in u["known_chains"]} >= {("alpha", "via", "fetch"),
                                                                ("beta", "via", "fetch")})
        def with_callers(n):
            return build(BOX + "\ndef fetch(p: Box) -> int:\n    return p.n\n" + "".join(
                "\ndef root%03d(p: Box) -> int:\n    return fetch(p)\n" % i for i in range(n)))
        fifty = with_callers(50); u50 = fifty["preprocess"]["usage"][field(fifty)]
        self.assertEqual(len(u50["known_chains"]), 50)
        many = with_callers(140); um = many["preprocess"]["usage"][field(many)]
        self.assertTrue(um.get("paths_truncated"))
        self.assertTrue(any("path" in str(fr) and ("truncat" in str(fr) or "limit" in str(fr))
                            for fr in um["frontiers"]))
        for tag, extra, should in (
                ("direct", "def added(p: Box) -> int:\n    return p.n\n", True),
                ("upstream", "def added(p: Box) -> int:\n    return via(p)\n", True),
                ("write", "def added(p: Box) -> int:\n    p.n = 8\n    return 1\n", True),
                ("unrelated", "def added(x: int) -> int:\n    return x + 1\n", False)):
            other = build(SHARE + "\n" + extra)
            d = preprocess.diff_preprocess(s["preprocess"], other["preprocess"], other)
            with self.subTest(tag=tag):
                self.assertEqual(fid in d["invalidated_subjects"], should)
                a = s["preprocess"]["usage"][fid]; b = other["preprocess"]["usage"][fid]
                changed = any(a[k] != b[k] for k in ("read_entries", "read_sites", "write_sites"))
                self.assertEqual(changed, should)

    def test_stateful_resume_derives_each_task_once_and_rejects_changed_input(self):
        with tempfile.TemporaryDirectory(prefix="ctx-resume-") as d:
            root = Path(d)
            raw = "".join("def f%d(x: int) -> int:\n    return x + %d\n\n" % (i, i) for i in range(4))
            (root / "a.py").write_text(raw, encoding="utf-8")
            full = build_snapshot(root, mode="full", snapshot_id="S")["preprocess"]
            keys = Counter(c["check_id"] for c in full["checks"])
            derived = []
            orig = preprocess.derive_checks

            def record(*a, **kw):
                out = orig(*a, **kw)
                derived.extend(c["check_id"] for c in out.get("checks") or [])
                return out
            cursor = 0
            pages = []
            first_partial_cursor = None
            with patch.object(preprocess, "derive_checks", side_effect=record):
                for _ in range(10):
                    snap = build_snapshot(root, mode="full", snapshot_id="S",
                                          prep_batch_limit=4, prep_cursor=cursor)
                    prep = snap["preprocess"]
                    pages.append(len(prep["checks"]))
                    if prep["manifest"]["publish_state"] == "published":
                        self.assertIsNone(prep["manifest"].get("next_cursor"))
                        final_prep = prep
                        break
                    cursor = prep["manifest"]["next_cursor"]
                    if first_partial_cursor is None:
                        first_partial_cursor = cursor
            self.assertEqual(pages, [4, 8, 12, 16])
            self.assertEqual(final_prep, full)
            self.assertEqual(Counter(derived), keys)
            self.assertEqual(sum(keys.values()), 16)
            # Input changes invalidate a saved cursor instead of silently mixing pages.
            (root / "a.py").write_text(raw + "\ndef extra(x: int) -> int:\n    return x\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                build_snapshot(root, mode="full", snapshot_id="S",
                               prep_batch_limit=4, prep_cursor=first_partial_cursor)


class DerivationPublicationTests(unittest.TestCase):
    def test_derivation_tampering_rejected_without_touching_current(self):
        pair = copy.deepcopy(build(PAIR))
        share = copy.deepcopy(build(SHARE))
        fid = field(share)
        mutations = []
        def add(name, snap, fnname):
            c = copy.deepcopy(snap); fnname(c); mutations.append((name, c))
        add("removed-storage", pair, lambda s: s.pop("storage_evidence"))
        add("entity-result", pair, lambda s: entity(s, fn("probe")).__setitem__("result", "99"))
        def wrong_claim(s):
            next(c for c in s["claims"] if c["predicate"] == "normal_return" and c["value"] == "7")["value"] = "99"
        add("claim-value", pair, wrong_claim)
        def wrong_guard(s):
            c = next(c for c in s["claims"] if c["predicate"] == "normal_return" and c["value"] == "7")
            b = next(x for x in next(e for e in s["storage_evidence"]["entries"]
                                     if e["entry_id"] == fn("probe"))["branches"]
                     if x["guard"] == "distinct_objects")
            c["guard_ids"] = list(b["guard_ids"]); c["scope"]["guard_ids"] = c["guard_ids"]
        add("claim-guard", pair, wrong_guard)
        def coordinated_read(s):
            e = next(e for e in s["storage_evidence"]["entries"] if e["entry_id"] == fn("probe"))
            b = next(x for x in e["branches"] if x["guard"] == "same_object")
            b["value"] = 99; b["storage_value"] = "99"; b["provider_event"]["value"] = 99
            st = s["storage_evidence"]["states"][b["provider_state"]]
            st["value"] = 99; st["provider_event"]["value"] = 99
            s["storage_evidence"]["read_results"][b["read_result"]]["value"] = 99
        add("coordinated-read", pair, coordinated_read)
        def coordinated_exit(s):
            for e in s["storage_evidence"]["entries"]:
                for br in e.get("branch_results") or []:
                    if br["guard"] == "same_object":
                        br["result"] = "99"
        add("coordinated-exit", pair, coordinated_exit)
        def swap_packet(s):
            p = s["preprocess"]; foreign = next(c for c in p["checks"]
                                               if c["subject_id"] == fn("beta") and c["template_id"] == "C01")
            p["packets"][fn("alpha")]["checks"][0] = foreign["check_id"]
        add("exchange-packet", share, swap_packet)
        add("impact-call", share, lambda s: s["preprocess"]["impact_base"][fn("fetch")]
            .__setitem__("reverse_callers", ["op:a.py:L14:C12:call:1"]))
        add("impact-dangling", share, lambda s: s["preprocess"]["impact_base"][fn("fetch")]
            .__setitem__("reverse_callers", ["op:missing"]))
        add("wrong-event-entry", share, lambda s: next(
            e for e in s["preprocess"]["usage"][fid]["event_refs"]
            if e["entry_id"] == fn("alpha")).__setitem__("entry_id", fn("other")))
        add("wrong-call-owner", share, lambda s: s["preprocess"]["indexes"]["owner_by_op"]
            .__setitem__(next(o["id"] for o in s["operations"] if o["function"] == "alpha"
                              and o["kind"] == "call"), fn("beta")))
        add("missing-job", share, lambda s: s["preprocess"]["packets"].pop(fn("beta")))
        add("discard-caller", share, lambda s: s["preprocess"]["usage"][fid].__setitem__(
            "known_chains", [z for z in s["preprocess"]["usage"][fid]["known_chains"] if z[0] != "beta"]))
        for name, snap in mutations:
            with self.subTest(mutation=name):
                self.assertTrue(preprocess.validate_preprocess(snap))
        with tempfile.TemporaryDirectory(prefix="ctx-pub-") as d:
            root = Path(d) / "p"; root.mkdir()
            store = Store(Path(d) / "db.sqlite3", root)
            good = build(PAIR, sid="good", seq=1)
            store.save_snapshot(good, set_current=True)
            bad = copy.deepcopy(good); bad["id"] = "bad"; bad["seq"] = 2
            entity(bad, fn("probe"))["result"] = "99"
            with self.assertRaises(ValueError):
                store.save_snapshot(bad, set_current=True)
            self.assertEqual(store.current_snapshot_id(), "good")
            self.assertIsNone(store.get_snapshot_raw("bad"))


class ContextHttpTests(unittest.TestCase):
    def test_http_entry_scoped_reads_and_unknown_version(self):
        with tempfile.TemporaryDirectory(prefix="ctx-http-") as d:
            root = Path(d) / "proj"; root.mkdir()
            (root / "a.py").write_text(SHARE, encoding="utf-8")
            app = AppState(root, db_path=Path(d) / "db.sqlite3", seed=False)
            snap = build(SHARE, sid="S")
            app.store.save_snapshot(snap)
            server = make_server(app, "127.0.0.1", 0)
            port = server.server_address[1]
            th = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            th.start()
            def post(version, who):
                req = {"v": "ca-query-1", "snapshot": version, "op": "walk",
                       "scope": {"entry_id": fn(who)},
                       "args": {"seeds": [field(snap)], "edge": "READS", "direction": "in",
                                "evidence": "verified"}}
                r = urllib.request.Request("http://127.0.0.1:%d/api/query" % port,
                                           data=json.dumps(req).encode("utf-8"),
                                           headers={"Content-Type": "application/json"}, method="POST")
                with urllib.request.urlopen(r, timeout=20) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            try:
                rels = {r["id"]: r for r in snap["relations"]}
                for who in ("other", "alpha", "beta", "via", "fetch"):
                    out = post("S", who)
                    self.assertEqual([rels[x["relation"]]["scope"]["entry"] for x in out["rows"]], [who])
                missing = post("S404", "alpha")
                self.assertEqual((missing["status"], missing["error"], missing["rows"]),
                                 ("error", "unresolved_id", []))
            finally:
                server.shutdown(); server.server_close(); th.join(3)


if __name__ == "__main__":
    unittest.main()
