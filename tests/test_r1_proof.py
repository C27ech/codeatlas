# -*- coding: utf-8 -*-
"""R1 first-repair tests: 576 dependency inputs, real K-chain, revocation/conflict."""
from __future__ import annotations

import copy
import hashlib
import http.client
import json
import tempfile
import threading
import unittest
import urllib.parse
from pathlib import Path

from codeatlas import ANALYSIS_VERSION
from codeatlas.pipeline import build_snapshot, canonical_snapshot
from codeatlas.proof_dependency import observe_dependency_rows, settle_dependency_graph
from codeatlas.proof_finalize import (add_proof_group, proof_view, revoke_snapshot_proof,
                                      verify_reverse_indexes, proof_snapshot_validation_errors)
from codeatlas.proof_policy import legacy_state
from codeatlas.query_api import execute_query
from codeatlas.search import search_snapshot
from codeatlas.server import AppState, make_server
from codeatlas.store import Store

ROOT = Path(__file__).resolve().parents[1]
DEP = ROOT / "tests/fixtures/r1"
K_CASES = DEP / "k_cases.json"


def _lines(data, name):
    # Self-contained tracked fixture: expanded minimal K0-K4 sources only.
    return list(data[name]["lines"])


def _build(root, data, name, seq=1):
    (root / "calc.py").write_text("\n".join(_lines(data, name)) + "\n", encoding="utf-8")
    return build_snapshot(root, snapshot_id=name, seq=seq)


def _inject_synthetic_conflict_fixture(snapshot, target, root, gid="g:test:counterexample:preview-double"):
    """Test-only fault injection: mutate a temporary graph copy directly.

    Production add_proof_group validates/rejects invented refutations; this
    helper exists solely to exercise the settlement/projection kernel's
    conflict isolation and is never used by product runtime code.
    """
    from codeatlas.proof_finalize import (proof_graph_digest, project_snapshot_from_graph,
                                          _kernel_groups)
    from codeatlas.proof_dependency import settle_dependency_graph
    out = copy.deepcopy(snapshot)
    graph = out["proof_graph"]
    assertions = graph["assertions"]
    groups = graph["groups"]
    groups[gid] = {
        "id": gid, "rule": {"id": "return.direct_poly", "version": 3}, "target": target,
        "direction": "-", "scope_id": "scope:test:conflict", "roots": [{"role": "root", "id": root}],
        "root_ids": [root], "premises": [], "premise_ids": [], "events": [], "event_ids": [],
        "certificate": {"type": "poly-counterexample-1", "payload": {"fault_injection": True}},
        "watch": [], "lifecycle": "active", "status": "blocked", "eligible": False,
    }
    rev = graph["reverse"]
    rev.setdefault("assertion_to_groups", {}).setdefault(target, []).append(gid)
    rev.setdefault("root_to_dependent_groups", {}).setdefault(root, []).append(gid)
    rev.setdefault("rule_to_dependent_groups", {}).setdefault("return.direct_poly", []).append(gid)
    for key, mp in rev.items():
        if isinstance(mp, dict):
            for k in list(mp):
                mp[k] = sorted(set(mp[k]))
    revoked_r = set(graph.get("revoked_roots") or [])
    revoked_g = set(graph.get("revoked_groups") or [])
    available = sorted(r for r in graph["roots"] if r not in revoked_r)
    settled = settle_dependency_graph(sorted(assertions), available, _kernel_groups(groups, revoked_g))
    decisions = dict(settled.decisions)
    graph["settlement"] = {
        "schema": "proof-settlement-1", "decisions": decisions,
        "finite_groups": list(settled.finite_groups), "conflict_groups": list(settled.conflict_groups),
        "conflict_assertions": sorted(a for a, d in decisions.items() if d == "conflict"),
        "used_groups": list(settled.used_groups), "cycles_removed": list(settled.cycles_removed),
        "revoked_roots": sorted(revoked_r), "revoked_groups": sorted(revoked_g),
        "available_roots": available,
        "unknown_revoked_roots": sorted(r for r in revoked_r if r not in graph["roots"]),
        "unknown_revoked_groups": sorted(g for g in revoked_g if g not in groups),
    }
    for aid, a in assertions.items():
        dec = decisions.get(aid, "unknown")
        a["decision"] = dec; a["proof_eligible"] = dec == "proved"
        a["lifecycle"] = "active" if dec in ("proved", "refuted") else "quarantined"
        a["conflict"] = dec == "conflict"
    for gidx, g in groups.items():
        dec = decisions.get(g["target"], "unknown")
        g["status"] = ("retired" if gidx in revoked_g else "conflict" if dec == "conflict"
                       else "usable" if gidx in set(settled.used_groups or []) else "blocked")
        g["eligible"] = gidx in set(settled.finite_groups or [])
    q_possible = {}
    for aid, a in assertions.items():
        qk = a["proposition"]["question_key"]
        if decisions.get(aid) == "conflict":
            q_possible.setdefault(qk, []).extend(sorted(
                gidx for gidx, g in groups.items() if g["target"] == aid and gidx not in revoked_g))
        else:
            q_possible.setdefault(qk, [])
    rev["question_to_possible_conflicts"] = {k: sorted(set(v)) for k, v in sorted(q_possible.items())}
    graph["reverse"] = rev
    graph["digest"] = proof_graph_digest(graph)
    out = project_snapshot_from_graph(out, graph)
    out["proof_binding"]["proof_graph_digest"] = graph["digest"]
    if isinstance(out.get("proof_summary"), dict):
        out["proof_summary"]["graph_digest"] = graph["digest"]
    return out


def _by_subject(graph):
    out = {}
    for a in graph["assertions"].values():
        out.setdefault(a["subject_id"], []).append(a)
    return out


@unittest.skipUnless((DEP / "proof_graph_input.jsonl").is_file() and (DEP / "proof_graph_expected.jsonl").is_file(),
                     "proof dependency design fixtures not present")
class Dependency576Tests(unittest.TestCase):
    def test_576_rows_match_independent_expected_and_byte_digest(self):
        raw = (DEP / "proof_graph_input.jsonl").read_bytes()
        expected_raw = (DEP / "proof_graph_expected.jsonl").read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(),
                         "fc3c65a3619226a3db2c75942fb50f38765ea27667a1eaae6730672e60e41707")
        rows = [json.loads(line) for line in raw.splitlines()]
        expected = {r["id"]: r for r in (json.loads(line) for line in expected_raw.splitlines())}
        self.assertEqual(len(rows), 576)
        observed = observe_dependency_rows(rows)
        self.assertEqual(len(observed), 576)
        models = {"M": 0, "L": 0}
        for row, got in zip(rows, observed):
            want = expected[row["id"]]
            self.assertEqual(got["id"], row["id"])
            self.assertEqual(got["decisions"], want["decisions"])
            self.assertEqual(sorted(got["finite_groups"]), sorted(want["finite_groups"]))
            self.assertEqual(sorted(got["conflict_groups"]), sorted(want["conflict_groups"]))
            models[row["model"]] += 1
        self.assertEqual(models, {"M": 64, "L": 512})
        # Serialize in the public observation format; byte identity with the
        # independent reference is diagnostic, not read by the product kernel.
        out = "".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n"
                      for r in observed).encode("utf-8")
        self.assertEqual(hashlib.sha256(out).hexdigest(),
                         "6c9c1afa76ae0f96cc6a26912c4fad14bc1ace5589d2da27ec34313d84da658c")

    def test_conflict_isolated_and_independent_c_survives_in_kernel(self):
        # M-... shape: P has two positive groups and one counter; C is independent.
        rows = [json.loads(line) for line in (DEP / "proof_graph_input.jsonl").read_text().splitlines()]
        sample = next(r for r in rows if r.get("model") == "M"
                      and set(r["active_roots"]) == {"S", "B", "U", "W"})
        got = settle_dependency_graph(sample["claims"], sample["active_roots"], sample["groups"])
        self.assertEqual(got.decisions["P"], "conflict")
        self.assertEqual(got.decisions["Q"], "unknown")
        self.assertEqual(got.decisions["C"], "proved")
        self.assertEqual(sorted(got.conflict_groups), ["gB", "gW"])
        self.assertIn("gC", got.finite_groups)
        self.assertNotIn("gQ", got.finite_groups)


class RealProofChainTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="r1-proof-")
        self.root = Path(self.tmp.name) / "proj"
        self.root.mkdir()
        self.db = Path(self.tmp.name) / "db.sqlite3"
        self.cases = json.loads(K_CASES.read_text(encoding="utf-8"))["cases"]
        self.snaps = {}

    def tearDown(self):
        self.tmp.cleanup()

    def _snap(self, name, seq=None):
        seq = seq if seq is not None else {"K0": 1, "K1": 2, "K2": 3, "K3": 4, "K4": 5}[name]
        snap = _build(self.root, self.cases, name, seq=seq)
        self.snaps[name] = snap
        return snap

    def test_k0_to_k4_real_chain_settlement_projection_and_search(self):
        k0 = self._snap("K0")
        graph = k0["proof_graph"]
        self.assertEqual(graph["schema"], "proof-graph-2")
        self.assertFalse(legacy_state(k0)["applies"])
        by_subject = _by_subject(graph)
        self.assertEqual({a["predicate"].get("factor") for a in by_subject["fn:calc.py:scale"]
                          if a["predicate"]["kind"] == "return_scale"}, {2})
        self.assertEqual({a["predicate"].get("factor") for a in by_subject["fn:calc.py:preview"]
                          if a["predicate"]["kind"] == "return_scale"}, {2})
        # Acyclic dependency: callee normal_return -> caller normal_return ->
        # caller factor (same-layer return/factor are never mutual premises).
        q_aid = "as:fn:calc.py:preview:return_scale:math_int:2"
        q_group = next(g for g in graph["groups"].values() if g["target"] == q_aid)
        q_normal = "as:fn:calc.py:preview:normal_return:math_int"
        p_normal = "as:fn:calc.py:scale:normal_return:math_int"
        p_factor = "as:fn:calc.py:scale:return_scale:math_int:2"
        p_aid = p_factor
        self.assertEqual(q_group["premise_ids"], [q_normal])
        self.assertTrue(q_group["eligible"])
        q_nr_group = next(g for g in graph["groups"].values() if g["target"] == q_normal)
        self.assertEqual(q_nr_group["premise_ids"], [p_normal])
        p_factor_group = next(g for g in graph["groups"].values() if g["target"] == p_factor)
        self.assertEqual(p_factor_group["premise_ids"], [p_normal])
        self.assertNotIn(p_factor, q_nr_group["premise_ids"])
        self.assertNotIn(q_aid, q_nr_group["premise_ids"])
        self.assertIn(q_group["rule"]["id"], graph["rules"])
        self.assertTrue(all(r["id"] in graph["roots"] for r in q_group["roots"]))
        self.assertEqual(verify_reverse_indexes(graph), [])
        self.assertNotIn("requires", graph["groups"]["g:fn:calc.py:preview:call_count:fn:calc.py:scale:positive"]["premise_ids"])
        # K0 evidence is present in inspect support; HTTP exposes the same chain.
        out = execute_query(k0, {"v": "ca-query-1", "snapshot": "K0", "op": "inspect",
                                 "args": {"ids": ["fn:calc.py:preview"], "parts": ["support"]}})
        self.assertEqual(out["status"], "ok")
        self.assertIn("proof_dependency", out)
        self.assertIn("proof_chain", out)
        self.assertTrue(out["proof_roots"])
        self.assertEqual(out["proof_settlement"]["decisions"][p_aid], "proved")
        self.assertEqual([r["title"] for r in search_snapshot(k0, "哪些函数返回输入的两倍")["results"]],
                         ["scale", "preview", "publish"])
        # K1 changes shared scale to 3x: preview and publish follow the new
        # factor (no stale two-times claim), K2 removes preview's call, K3
        # adds +x while still calling once, K4 adds a concrete +2 counterexample.
        k1 = self._snap("K1")
        self.assertEqual({a["predicate"]["factor"] for a in _by_subject(k1["proof_graph"])["fn:calc.py:publish"]
                          if a["predicate"]["kind"] == "return_scale"}, {3})
        self.assertEqual(search_snapshot(k1, "哪些函数返回输入的两倍")["results"], [])
        k1_factors = {}
        for a in k1["proof_graph"]["assertions"].values():
            if a["predicate"]["kind"] == "return_scale":
                k1_factors[a["subject_id"]] = (a["decision"], a["predicate"]["factor"])
        self.assertEqual(set(k1_factors.values()), {("proved", 3)})
        k2 = self._snap("K2")
        self.assertEqual(k2["proof_graph"]["assertions"]["as:fn:calc.py:preview:call_count:fn:calc.py:scale:1"]["decision"], "refuted")
        self.assertEqual([r["title"] for r in search_snapshot(k2, "哪些函数返回输入的两倍")["results"]],
                         ["scale", "publish"])
        k3 = self._snap("K3")
        preview3 = k3["proof_graph"]["assertions"]["as:fn:calc.py:preview:return_scale:math_int:3"]
        self.assertEqual(preview3["decision"], "proved")
        self.assertEqual(k3["proof_graph"]["groups"]["g:fn:calc.py:preview:return_scale:3:compose"]["premise_ids"],
                         ["as:fn:calc.py:preview:normal_return:math_int"])
        nr3_group = k3["proof_graph"]["groups"]["g:fn:calc.py:preview:normal_return:compose"]
        self.assertEqual(nr3_group["premise_ids"], ["as:fn:calc.py:scale:normal_return:math_int"])
        self.assertEqual(k3["proof_graph"]["assertions"]["as:fn:calc.py:preview:call_count:fn:calc.py:scale:1"]["decision"], "proved")
        self.assertEqual([r["title"] for r in search_snapshot(k3, "哪些函数返回输入的两倍")["results"]],
                         ["scale", "publish"])
        k4 = self._snap("K4")
        self.assertNotIn("as:fn:calc.py:preview:return_scale:math_int:3", k4["proof_graph"]["assertions"])
        self.assertEqual(k4["proof_graph"]["assertions"]["as:fn:calc.py:preview:call_count:fn:calc.py:scale:1"]["decision"], "proved")
        self.assertNotIn("preview", [r["title"] for r in search_snapshot(k4, "哪些函数返回输入的两倍")["results"]])
        self.assertEqual([r["title"] for r in search_snapshot(k4, "哪些函数返回输入的两倍")["results"]],
                         ["scale", "publish"])

    def test_revocation_keeps_c_independent_and_is_saveable_readable(self):
        # Add K3 as well to cover the +x context in the saved chain.
        k0 = self._snap("K0"); k3 = self._snap("K3")
        Store(self.db, self.root).save_snapshot(k0)
        Store(self.db, self.root).save_snapshot(k3)
        graph = k0["proof_graph"]
        p_group = graph["groups"]["g:fn:calc.py:scale:return_scale:2:direct"]
        scale_root = next(r for r in p_group["root_ids"] if ":definition:" in r)
        revoked = revoke_snapshot_proof(k0, root_ids=[scale_root])
        self.assertNotEqual(revoked["id"], k0["id"])
        self.assertGreater(revoked["seq"], k0["seq"])
        self.assertEqual(revoked["parent_id"], k0["id"])
        dec = revoked["proof_graph"]["settlement"]["decisions"]
        self.assertEqual(dec["as:fn:calc.py:scale:return_scale:math_int:2"], "unknown")
        self.assertEqual(dec["as:fn:calc.py:preview:return_scale:math_int:2"], "unknown")
        self.assertEqual(dec["as:fn:calc.py:publish:return_scale:math_int:2"], "unknown")
        # C has its own call event/root and does not depend on the shared proof P.
        self.assertEqual(dec["as:fn:calc.py:preview:call_count:fn:calc.py:scale:1"], "proved")
        self.assertEqual(dec["as:fn:calc.py:publish:call_count:fn:calc.py:scale:1"], "proved")
        claims = {c["subject"].split(":")[-1]: c for c in revoked["claims"]}
        self.assertTrue(all(claims[n]["strength"] == "unknown" for n in ("scale", "preview", "publish")))
        self.assertEqual(claims["preview"]["lifecycle"], "quarantined")
        tags = {e["name"]: e["behavior_tags"] for e in revoked["entities"] if e.get("kind") == "function"}
        self.assertNotIn("returns_double", tags["scale"] + tags["preview"] + tags["publish"])
        self.assertEqual(revoked["structure"]["families"][0]["confidence"], "quarantined")
        self.assertEqual({r["certainty"] for r in revoked["relations"] if r["type"] == "EQUIV_FOR"},
                         {"quarantined"})
        self.assertTrue(all(r["title"] not in ("scale", "preview", "publish")
                            for r in search_snapshot(revoked, "哪些函数返回输入的两倍")["results"]
                            if r.get("strength") == "proved"))
        self.assertEqual(verify_reverse_indexes(revoked["proof_graph"]), [])
        Store(self.db, self.root).save_snapshot(revoked)
        self.assertEqual(Store(self.db, self.root).current_snapshot_id(), revoked["id"])
        # Raw old publication is untouched and still proved; new raw reopens isolated.
        self.assertTrue(all(c["strength"] == "proved" for c in Store(self.db, self.root).get_snapshot_raw("K0")["claims"]))
        reopened = Store(self.db, self.root).get_snapshot_raw(revoked["id"])
        self.assertEqual(legacy_state(reopened)["applies"], False)
        self.assertEqual({c["strength"] for c in reopened["claims"]}, {"unknown"})
        pv = proof_view(reopened, subject_id="fn:calc.py:preview")
        self.assertTrue(any(a["decision"] == "unknown" for a in pv["assertions"]))
        self.assertTrue(any(a["decision"] == "proved" and a["predicate"]["kind"] == "call_count"
                            for a in pv["assertions"]))
        # Revocation is deterministic from the immutable projection base and
        # does not mutate the input snapshot.
        self.assertEqual(k0["proof_graph"]["settlement"]["decisions"]["as:fn:calc.py:scale:return_scale:math_int:2"], "proved")
        # HTTP API + search consume the same settled projection (use K3 saved too).
        app = AppState(self.root, db_path=self.db, seed=False)
        server = make_server(app, host="127.0.0.1", port=0)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
            conn.request("GET", "/api/proof?" + urllib.parse.urlencode(
                {"snapshot_id": revoked["id"], "subject_id": "fn:calc.py:preview"}))
            resp = conn.getresponse(); data = json.loads(resp.read()); conn.close()
            self.assertEqual((resp.status, data["status"]), (200, "ok"))
            self.assertTrue(data["proof"]["assertions"])
            self.assertEqual(data["proof"]["settlement"]["decisions"][
                "as:fn:calc.py:preview:call_count:fn:calc.py:scale:1"], "proved")
            # K3 still has all three factors proved in its own saved version.
            self.assertEqual(app.proof(snapshot_id="K3", subject_id="fn:calc.py:preview")["proof"]["settlement"]["decisions"][
                "as:fn:calc.py:preview:return_scale:math_int:3"], "proved")
        finally:
            server.shutdown(); server.server_close(); thread.join()

    def test_restore_from_saved_revocations_matches_original_claims(self):
        k0 = self._snap("K0")
        store = Store(self.db, self.root)
        store.save_snapshot(k0)
        roots = k0["proof_graph"]["roots"]
        definition = next(k for k, v in roots.items()
                          if v["subject_id"] == "fn:calc.py:scale" and v["kind"] == "source_anchor")
        scan = next(k for k, v in roots.items()
                    if v["subject_id"] == "fn:calc.py:preview" and v["kind"] == "call_event_scan")
        for root in (definition, scan):
            store.save_snapshot(revoke_snapshot_proof(store.get_snapshot_raw(), root_ids=[root]))
        withdrawn = store.get_snapshot_raw()
        self.assertTrue(any(c.get("proof_gap") for c in withdrawn["claims"]))
        restored = revoke_snapshot_proof(withdrawn, root_ids=[], replace=True)
        store.save_snapshot(restored)
        current = Store(self.db, self.root).get_snapshot_raw()
        self.assertEqual(current["parent_id"], withdrawn["id"])
        self.assertEqual(current["claims"], k0["claims"])
        self.assertEqual(current["proof_summary"]["decisions"], k0["proof_summary"]["decisions"])
        self.assertEqual(store.get_snapshot_raw(withdrawn["id"]), withdrawn)
        self.assertEqual(store.get_snapshot_raw(k0["id"]), k0)

    def test_conflict_evidence_isolated_and_reverse_indexes_consistent(self):
        k0 = self._snap("K0")
        target = "as:fn:calc.py:preview:return_scale:math_int:2"
        proot = next(r for r in k0["proof_graph"]["roots"]
                     if k0["proof_graph"]["roots"][r]["subject_id"] == "fn:calc.py:preview"
                     and k0["proof_graph"]["roots"][r]["kind"] == "source_anchor")
        # Test-only direct kernel fixture (not accepted by production append API).
        conflict = _inject_synthetic_conflict_fixture(k0, target, proot)
        dec = conflict["proof_graph"]["settlement"]["decisions"]
        self.assertEqual(dec[target], "conflict")
        # A factor conflict does not invalidate the separate exact-value
        # normal_return assertion; it does quarantine the carried claim,
        # numeric tags and equivalence family in the public projection.
        self.assertEqual(dec["as:fn:calc.py:preview:normal_return:math_int"], "proved")
        self.assertEqual(dec["as:fn:calc.py:preview:call_count:fn:calc.py:scale:1"], "proved")
        self.assertEqual(dec["as:fn:calc.py:publish:return_scale:math_int:2"], "proved")
        claims = {c["subject"].split(":")[-1]: c for c in conflict["claims"]}
        self.assertEqual(claims["preview"]["strength"], "unknown")
        self.assertEqual(claims["preview"]["proof_decision"], "conflict")
        self.assertEqual(claims["scale"]["strength"], "proved")
        self.assertEqual(conflict["structure"]["families"][0]["confidence"], "quarantined")
        rev = conflict["proof_graph"]["reverse"]
        question = conflict["proof_graph"]["assertions"][target]["proposition"]["question_key"]
        self.assertIn("g:test:counterexample:preview-double", rev["question_to_possible_conflicts"][question])
        self.assertEqual(verify_reverse_indexes(conflict["proof_graph"]), [])
        # Removing a forward root without updating reverse is detected.
        bad = copy.deepcopy(conflict["proof_graph"])
        bad["groups"]["g:fn:calc.py:preview:return_scale:2:compose"]["root_ids"].append("root:missing")
        self.assertTrue(verify_reverse_indexes(bad))

    def test_production_appendix_rejects_forged_certificates_and_roots(self):
        k0 = self._snap("K0")
        scale_src = next(r for r in k0["proof_graph"]["roots"]
                         if k0["proof_graph"]["roots"][r]["subject_id"] == "fn:calc.py:scale"
                         and k0["proof_graph"]["roots"][r]["kind"] == "source_anchor")
        other_subject_root = next(r for r in k0["proof_graph"]["roots"]
                                  if k0["proof_graph"]["roots"][r]["subject_id"] == "fn:calc.py:preview"
                                  and k0["proof_graph"]["roots"][r]["kind"] == "binding_contract")
        revoked = revoke_snapshot_proof(k0, root_ids=[scale_src])
        before = copy.deepcopy(revoked["proof_graph"]["settlement"]["decisions"])
        for kind in ("return_scale", "normal_return"):
            aid = next(k for k, v in k0["proof_graph"]["assertions"].items()
                       if v["subject_id"] == "fn:calc.py:scale" and v["predicate"]["kind"] == kind)
            for mode in ("invented", "poly-cert-1"):
                extra = {"id": "extra-%s-%s" % (kind, mode), "target": aid,
                         "direction": "+", "rule_id": "return.direct_poly",
                         "scope_id": "scope:test:forged", "root_ids": [other_subject_root],
                         "certificate": {"type": mode}}
                with self.assertRaises(ValueError):
                    add_proof_group(revoked, extra)
        self.assertEqual(revoked["proof_graph"]["settlement"]["decisions"], before)
        self.assertEqual([r["title"] for r in search_snapshot(revoked, "哪些函数返回输入的两倍")["results"]
                          if r.get("strength") == "proved"], [])

    def test_publication_and_activation_reject_corrupt_proof_material(self):
        import sqlite3
        from codeatlas.proof_finalize import finalize_proof, proof_graph_digest
        old = self._snap("K0", seq=1)
        clean = self._snap("K0", seq=2)
        clean = copy.deepcopy(clean)
        clean["id"] = "D2"; clean["seq"] = 2
        clean["proof_graph"]["run"]["snapshot_id"] = "D2"
        clean["proof_graph"]["run"]["run_id"] = "run:proof:D2"
        clean["proof_graph"]["digest"] = proof_graph_digest(clean["proof_graph"])
        clean["proof_binding"]["snapshot_id"] = "D2"
        clean["proof_binding"]["proof_graph_digest"] = clean["proof_graph"]["digest"]
        # A separately built snapshot at this id is the clean baseline for modes.
        clean = build_snapshot(self.root, snapshot_id="D2", seq=2)
        scale_src = next(r for r in clean["proof_graph"]["roots"]
                         if clean["proof_graph"]["roots"][r]["subject_id"] == "fn:calc.py:scale"
                         and clean["proof_graph"]["roots"][r]["kind"] == "source_anchor")
        modes = ("no-graph", "no-binding", "wrong-claim", "missing-root", "bad-index",
                 "stale-decision", "empty-certificate")
        for mode in modes:
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as td:
                t = copy.deepcopy(clean); g = t["proof_graph"]
                if mode == "no-graph": del t["proof_graph"]
                if mode == "no-binding": del t["proof_binding"]
                if mode == "wrong-claim":
                    next(c for c in t["claims"] if c["subject"] == "fn:calc.py:preview"
                         and c["predicate"] == "normal_return")["value"] = "999"
                if mode == "missing-root": del g["roots"][scale_src]
                if mode == "bad-index": g["reverse"]["root_to_dependent_groups"] = {}
                if mode == "stale-decision":
                    k = next(k for k, v in g["assertions"].items() if v["subject_id"] == "fn:calc.py:scale"
                             and v["predicate"]["kind"] == "return_scale")
                    g["settlement"]["decisions"][k] = "unknown"
                if mode == "empty-certificate":
                    grp = next(v for v in g["groups"].values() if v["rule"]["id"] == "return.direct_poly")
                    grp["certificate"] = {"type": "poly-cert-1"}
                if mode in ("missing-root", "bad-index", "empty-certificate"):
                    g["digest"] = proof_graph_digest(g)
                    t["proof_binding"]["proof_graph_digest"] = g["digest"]
                db = Path(td) / "temp.db"; st = Store(db, Path(td))
                st.save_snapshot(old)
                with self.assertRaises(ValueError):
                    st.save_snapshot(t)
                self.assertEqual(Store(db, Path(td)).current_snapshot_id(), old["id"])
                # Activating a stored candidate damaged after save also fails closed.
                if mode == "missing-root":
                    st.save_snapshot(clean, set_current=False)
                    with sqlite3.connect(db) as conn:
                        conn.execute("UPDATE snapshots SET raw_json=? WHERE id=?", (json.dumps(t), t["id"]))
                    with self.assertRaises(ValueError):
                        st.activate_snapshot(t["id"])
                    self.assertEqual(Store(db, Path(td)).current_snapshot_id(), old["id"])

    def test_source_transforms_and_local_alias_revocation_chain(self):
        head = "def scale(x: int) -> int:\n    return 2*x\n\n"
        from codeatlas.proof_finalize import proof_graph_digest
        def doubles(snapshot):
            return sorted(r["title"] for r in search_snapshot(snapshot, "哪些函数返回输入的两倍")["results"]
                          if r["strength"] == "proved")
        def build_src(text, seq):
            (self.root / "calc.py").write_text(text, encoding="utf-8")
            return build_snapshot(self.root, snapshot_id="R%d" % seq, seq=seq)
        # B: the callee has no constant factor (x+1), yet callers reduce to 2x
        # through legal substitution/context and must build/prove without KeyError.
        for idx, expr in enumerate(["scale(x)-1+x", "scale(x-1)*2", "scale(x)+scale(x)-2"]):
            src = ("def scale(x: int) -> int:\n    return x+1\n\n"
                   "def outer(x: int) -> int:\n    return " + expr + "\n")
            b = build_src(src, 10 + idx)
            self.assertEqual(doubles(b), ["outer"])
            factors = [a for a in b["proof_graph"]["assertions"].values()
                       if a["subject_id"] == "fn:calc.py:scale" and a["predicate"]["kind"] == "return_scale"]
            self.assertEqual(factors, [])
            values = [c["value"] for c in b["claims"] if c["subject"] == "fn:calc.py:outer"
                      and c["predicate"] == "normal_return" and c["strength"] == "proved"]
            self.assertEqual(len(values), 1)
        # R: direct/local/relay/two-call callers all depend on scale's normal
        # return; revoking its source root drops all of them. Independent x+x stays.
        for idx, (tag, body) in enumerate([
                ("direct", "return scale(x)"),
                ("local", "v = scale(x)\nreturn v"),
                ("relay", "a = scale(x)\nb = a\nreturn b"),
                ("double-call", "return scale(x)+scale(x)-2*x"),
                ("independent", "return x+x")]):
            src = head + "def outer(x: int) -> int:\n    " + body.replace("\n", "\n    ") + "\n"
            snap = build_src(src, 20 + idx)
            self.assertIn("outer", doubles(snap), tag)
            scale_src = next(r for r in snap["proof_graph"]["roots"]
                             if snap["proof_graph"]["roots"][r]["subject_id"] == "fn:calc.py:scale"
                             and snap["proof_graph"]["roots"][r]["kind"] == "source_anchor")
            revoked = revoke_snapshot_proof(snap, root_ids=[scale_src])
            expected = ["outer"] if tag == "independent" else []
            self.assertEqual(doubles(revoked), expected, tag)
            decisions = revoked["proof_graph"]["settlement"]["decisions"]
            if tag != "independent":
                self.assertFalse(any(v == "proved" and "call_count" not in k
                                     for k, v in decisions.items()), tag)
            # Two distinct call sites are retained as two premise occurrences.
            if tag == "double-call":
                group = revoked["proof_graph"]["groups"]["g:fn:calc.py:outer:normal_return:compose"]
                self.assertEqual(len(group["premise_ids"]), 2)
                self.assertEqual(len(group["premises"]), 2)
                self.assertEqual(len(group["event_ids"]), 2)

    def test_conditional_call_count_matrix_exact_and_linear_claims(self):
        head = "def scale(x: int) -> int:\n    return 2*x\n\n"
        for n in range(3):
            for i in range(3):
                for j in range(3):
                    body = "    scale(x)\n" * n
                    if i or j:
                        body += "    if flag:\n" + ("        scale(x)\n" * i or "        r = x\n")
                        body += "    else:\n" + ("        scale(x)\n" * j or "        r = x\n")
                    src = (head + "def outer(x: int, flag: bool) -> int:\n" + body + "    return 2*x\n"
                           "def spare(x: int) -> int:\n    return scale(x)\n")
                    (self.root / "calc.py").write_text(src, encoding="utf-8")
                    snap = build_snapshot(self.root, snapshot_id="C-%d%d%d" % (n, i, j), seq=1)
                    out = execute_query(snap, {"v": "ca-query-1", "snapshot": snap["id"], "op": "inspect",
                                               "args": {"ids": ["fn:calc.py:outer"], "parts": ["support"]}})
                    got = [a["decision"] for a in out.get("proof_dependency", {}).get("assertions", [])
                           if a["subject_id"] == "fn:calc.py:outer"
                           and a["predicate"].get("kind") == "call_count"
                           and a["predicate"].get("callee_id") == "fn:calc.py:scale"]
                    expected = "proved" if (n + i, n + j) == (1, 1) else "refuted"
                    self.assertEqual(got, [expected], (n, i, j))
                    # Deep validation is the save/activate gate: conditional
                    # calls must survive it under the versioned trace rule.
                    self.assertEqual(proof_snapshot_validation_errors(snap, deep=True), [], (n, i, j))
        # N unrelated caller/callee pairs produce only N count claims, not N^2.
        for count in (4, 8, 16):
            src = "\n".join("def callee%d(x: int) -> int:\n    return x*2\n"
                            "def user%d(x: int) -> int:\n    return callee%d(x)\n"
                            "def plain%d(x: int) -> int:\n    return x+1\n" % (k, k, k, k)
                            for k in range(count))
            (self.root / "calc.py").write_text(src, encoding="utf-8")
            snap = build_snapshot(self.root, snapshot_id="N%d" % count, seq=1)
            claims = [a for a in snap["proof_graph"]["assertions"].values()
                      if a["predicate"]["kind"] == "call_count"]
            self.assertEqual(len(claims), count)
            self.assertEqual(sum(a["decision"] == "refuted" for a in claims), 0)

    def test_inconsistent_producer_claim_does_not_promote_wrong_factor(self):
        from codeatlas.proof_finalize import finalize_proof
        src = "def scale(x: int) -> int:\n    return 2*x\n\ndef outer(x: int) -> int:\n    return scale(x)\n"
        (self.root / "calc.py").write_text(src, encoding="utf-8")
        seed = build_snapshot(self.root, snapshot_id="V1", seq=1)
        for c in seed["claims"]:
            if c["subject"] == "fn:calc.py:scale" and c["predicate"] == "normal_return":
                c["value"] = "3 * x"
        result = finalize_proof(seed)
        proved = [a["predicate"]["factor"] for a in result["proof_graph"]["assertions"].values()
                  if a["subject_id"] == "fn:calc.py:scale" and a["predicate"]["kind"] == "return_scale"
                  and a["decision"] == "proved"]
        self.assertTrue(all(v == 2 for v in proved))
        scale_claim = next(c for c in result["claims"] if c["subject"] == "fn:calc.py:scale"
                           and c["predicate"] == "normal_return")
        self.assertNotEqual(scale_claim.get("strength"), "proved")

    def test_valid_registered_append_succeeds_but_reopen_detects_stored_damage(self):
        from codeatlas.proof_finalize import (_poly_equal, _seal_certificate, proof_graph_digest)
        k0 = self._snap("K0")
        g = k0["proof_graph"]
        aid = "as:fn:calc.py:preview:return_scale:math_int:2"
        normal = "as:fn:calc.py:preview:normal_return:math_int"
        subject = g["assertions"][aid]["subject_id"]
        roots = [r for r, v in g["roots"].items() if v["subject_id"] == subject
                 and v["kind"] in ("source_anchor", "binding_contract", "closure_record")]
        cert = _seal_certificate({"type": "poly-cert-1", "subject": subject, "domain": "math_int",
                                  "expression": "2 * x", "target_expression": "2 * x",
                                  "premise_normal_assertion": normal,
                                  "poly_certificate": _poly_equal("2 * x", "2 * x", "int")})
        extra = {"id": "g:extra:valid-support", "target": aid, "direction": "+",
                 "rule_id": "return.direct_poly", "rule_version": 3, "scope_id": "scope:extra:valid",
                 "root_ids": roots, "premise_ids": [normal], "certificate": cert}
        appended = add_proof_group(k0, extra, new_snapshot_id="K0-extra", new_seq=50)
        self.assertEqual(appended["proof_graph"]["settlement"]["decisions"][aid], "proved")
        self.assertIn("g:extra:valid-support", appended["proof_graph"]["groups"])
        self.assertEqual(verify_reverse_indexes(appended["proof_graph"]), [])
        # Validated attachment persists through save/reopen and can be revoked.
        import sqlite3
        old = self._snap("K0", seq=1)
        Store(self.db, self.root).save_snapshot(old)
        Store(self.db, self.root).save_snapshot(appended)
        reopened_extra = Store(self.db, self.root).get_snapshot_raw("K0-extra")
        self.assertEqual(reopened_extra["proof_graph"]["settlement"]["decisions"][aid], "proved")
        self.assertTrue(reopened_extra["proof_graph"].get("attachments"))
        extra_scale_src = next(r for r in k0["proof_graph"]["roots"]
                               if k0["proof_graph"]["roots"][r]["subject_id"] == "fn:calc.py:scale"
                               and k0["proof_graph"]["roots"][r]["kind"] == "source_anchor")
        revoked_extra = revoke_snapshot_proof(appended, root_ids=[extra_scale_src])
        Store(self.db, self.root).save_snapshot(revoked_extra)
        self.assertEqual(Store(self.db, self.root).current_snapshot_id(), revoked_extra["id"])
        # Store save/activate validation; then simulate damage to stored row.
        damaged = copy.deepcopy(k0)
        damaged["id"] = "D2"; damaged["seq"] = 2
        damaged["proof_graph"]["run"]["snapshot_id"] = "D2"
        damaged["proof_graph"]["run"]["run_id"] = "run:proof:D2"
        damaged["proof_binding"]["snapshot_id"] = "D2"
        # Rebuild a damage-ready clean snapshot via pipeline at D2.
        (self.root / "calc.py").write_text("\n".join(_lines(self.cases, "K0")) + "\n", encoding="utf-8")
        clean = build_snapshot(self.root, snapshot_id="D2", seq=2)
        st = Store(self.db, self.root)
        st.save_snapshot(clean, set_current=False)
        broke = copy.deepcopy(clean)
        scale_src = next(r for r in broke["proof_graph"]["roots"]
                         if broke["proof_graph"]["roots"][r]["subject_id"] == "fn:calc.py:scale"
                         and broke["proof_graph"]["roots"][r]["kind"] == "source_anchor")
        del broke["proof_graph"]["roots"][scale_src]
        broke["proof_graph"]["digest"] = proof_graph_digest(broke["proof_graph"])
        broke["proof_binding"]["proof_graph_digest"] = broke["proof_graph"]["digest"]
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE snapshots SET raw_json=? WHERE id=?", (json.dumps(broke), "D2"))
        reopened = Store(self.db, self.root).get_snapshot_raw("D2")
        self.assertTrue(reopened.get("proof_validation_errors"))
        self.assertTrue(legacy_state(reopened)["applies"])
        self.assertTrue(all(r["strength"] != "proved" for r in
                            search_snapshot(reopened, "哪些函数返回输入的两倍")["results"]))
        with self.assertRaises(ValueError):
            Store(self.db, self.root).activate_snapshot("D2")

    def _read_counts(self, snapshot, target="scale"):
        out = execute_query(snapshot, {"v": "ca-query-1", "snapshot": snapshot["id"], "op": "inspect",
                                       "args": {"ids": ["fn:calc.py:outer"], "parts": ["support"]}})
        deps = out.get("proof_dependency") or {}
        return [a["decision"] for a in deps.get("assertions", [])
                if a["subject_id"] == "fn:calc.py:outer"
                and a["predicate"]["kind"] == "call_count"
                and a["predicate"]["callee_id"] == "fn:calc.py:" + target]

    def test_assigned_conditions_ternaries_aliases_and_save_reopen(self):
        cases = [
            ("if_else", ["if flag:", "    scale(x)", "else:", "    scale(x)"], "proved"),
            ("fixed", ["flag = True", "if flag:", "    scale(x)"], "proved"),
            ("local", ["active = True", "if active:", "    scale(x)"], "proved"),
            ("flip", ["if flag:", "    scale(x)", "flag = not flag", "if flag:", "    scale(x)"], "proved"),
            ("flip_back", ["if flag:", "    scale(x)", "flag = not flag", "if not flag:", "    scale(x)"], "refuted"),
            ("alias", ["if flag:", "    scale(x)", "other = not flag", "if other:", "    scale(x)"], "proved"),
            ("ternary", ["return scale(x) if flag else x+x"], "refuted"),
            ("ternary_both", ["return scale(x) if flag else scale(x)"], "proved"),
            ("nested", ["return scale(scale(x))"], "refuted"),
            ("direct", ["scale(x)"], "proved"),
        ]
        head = "def scale(x: int) -> int:\n    return 2*x\n\ndef outer(x: int, flag: bool) -> int:\n"
        for idx, (tag, lines, expected) in enumerate(cases):
            src = head + "\n".join("    " + line for line in lines) + "\n    return 2*x\n"
            (self.root / "calc.py").write_text(src, encoding="utf-8")
            snap = build_snapshot(self.root, snapshot_id="A-%d" % idx, seq=idx + 1)
            self.assertEqual(self._read_counts(snap), [expected], tag)
            st = Store(self.db, self.root)
            st.save_snapshot(snap)
            reopened = Store(self.db, self.root).get_snapshot_raw(snap["id"])
            self.assertFalse(legacy_state(reopened)["applies"], tag)
            self.assertEqual(self._read_counts(reopened), [expected], tag)
            self.assertEqual(proof_snapshot_validation_errors(reopened, deep=True), [], tag)

    def test_declared_parameter_slots_and_explicit_target_registration(self):
        # L: numeric parameter at declaration slot 0/1/2 -> same predicate slot.
        for slot in (0, 1, 2):
            params = ["a%d: bool" % k for k in range(slot)] + ["x: int"] + \
                     ["b%d: bool" % k for k in range(2 - slot)]
            src = "def outer(%s) -> int:\n    return x+x\n" % ", ".join(params)
            (self.root / "calc.py").write_text(src, encoding="utf-8")
            snap = build_snapshot(self.root, snapshot_id="L%d" % slot, seq=slot + 1)
            fa = next(a for a in snap["proof_graph"]["assertions"].values()
                      if a["subject_id"] == "fn:calc.py:outer"
                      and a["predicate"]["kind"] == "return_scale")
            self.assertEqual(fa["decision"], "proved")
            self.assertEqual(fa["predicate"]["input_slot"], slot)
            self.assertEqual(fa["answer"]["input_slot"], slot)
            self.assertEqual(proof_snapshot_validation_errors(snap, deep=True), [])
            out = execute_query(snap, {"v": "ca-query-1", "snapshot": snap["id"], "op": "inspect",
                                       "args": {"ids": ["fn:calc.py:outer"], "parts": ["support"]}})
            slots = [a["predicate"]["input_slot"] for a in out["proof_dependency"]["assertions"]
                     if a["subject_id"] == "fn:calc.py:outer"
                     and a["predicate"]["kind"] == "return_scale" and a["decision"] == "proved"]
            self.assertEqual(slots, [slot])
        # T: explicit registrations are additive, persisted in projection base,
        # and survive deep rebuild/save/reopen as zero-call refutations.
        src = ("def scale(x: int) -> int:\n    return 2*x\n\n"
               "def spare(x: int) -> int:\n    return 2*x\n\n"
               "def outer(x: int) -> int:\n    return x+x\n")
        (self.root / "calc.py").write_text(src, encoding="utf-8")
        from codeatlas.proof_finalize import finalize_proof
        seed = build_snapshot(self.root, snapshot_id="Tseed", seq=20)
        for field, values in (("proof_call_targets", {"fn:calc.py:outer": ["fn:calc.py:scale"]}),
                              ("previous_call_count_targets", {"fn:calc.py:outer": ["fn:calc.py:spare"]})):
            s = copy.deepcopy(seed)
            s[field] = values
            t = finalize_proof(s)
            self.assertEqual(proof_snapshot_validation_errors(t, deep=True), [], field)
            with tempfile.TemporaryDirectory(prefix="r1-target-") as td:
                db2 = Path(td) / "db.sqlite3"
                Store(db2, self.root).save_snapshot(t)
                reopened = Store(db2, self.root).get_snapshot_raw(t["id"])
            target = "scale" if field == "proof_call_targets" else "spare"
            other = "spare" if target == "scale" else "scale"
            self.assertEqual(self._read_counts(reopened, target), ["refuted"], field)
            self.assertEqual(self._read_counts(reopened, other), [], field)

    def test_material_mutations_detected_and_legacy_consumers_quarantined(self):
        import sqlite3
        from codeatlas.proof_finalize import proof_graph_digest
        src = ("def scale(x: int) -> int:\n    return 2*x\n\n"
               "def outer(x: int) -> int:\n    return scale(x)\n")
        (self.root / "calc.py").write_text(src, encoding="utf-8")
        old = build_snapshot(self.root, snapshot_id="D1", seq=1)
        Store(self.db, self.root).save_snapshot(old)
        clean = build_snapshot(self.root, snapshot_id="D2", seq=2)
        st = Store(self.db, self.root)
        st.save_snapshot(clean, set_current=False)
        clean_raw = Store(self.db, self.root).get_snapshot_raw("D2")
        self.assertIsNone(legacy_state(clean_raw).get("applies") or None)
        self.assertEqual(self._read_counts(clean_raw), ["proved"])
        for mode in ("source", "result", "operation", "root"):
            mut = copy.deepcopy(clean)
            if mode == "source":
                f = next(f for f in mut["files"] if f["path"] == "calc.py")
                f["content"] = f["content"].replace("return 2*x", "return 3*x")
            if mode == "result":
                e = next(e for e in mut["entities"] if e.get("name") == "outer")
                e["result"] = "(3 * x)"
            if mode == "operation":
                op = next(o for o in mut["operations"] if o.get("kind") == "call")
                op["callee_entity"] = "fn:calc.py:missing"
            if mode == "root":
                root = next(r for r in mut["proof_graph"]["roots"]
                            if mut["proof_graph"]["roots"][r]["subject_id"] == "fn:calc.py:outer"
                            and mut["proof_graph"]["roots"][r]["kind"] == "source_anchor")
                del mut["proof_graph"]["roots"][root]
            # Bypass validation and simulate an externally damaged stored row.
            with sqlite3.connect(self.db) as conn:
                conn.execute("UPDATE snapshots SET raw_json=? WHERE id=?", (json.dumps(mut), "D2"))
            reopened = Store(self.db, self.root).get_snapshot_raw("D2")
            self.assertTrue(reopened.get("proof_validation_errors"), mode)
            self.assertTrue(legacy_state(reopened)["applies"], mode)
            out = execute_query(reopened, {"v": "ca-query-1", "snapshot": "D2", "op": "inspect",
                                           "args": {"ids": ["fn:calc.py:outer"], "parts": ["support"]}})
            numeric = [a["decision"] for a in (out.get("proof_dependency") or {}).get("assertions", [])
                       if a["predicate"]["kind"] in ("normal_return", "return_scale")]
            self.assertNotIn("proved", numeric, mode)
            proved = [r["title"] for r in search_snapshot(reopened, "哪些函数返回输入的两倍")["results"]
                      if r.get("strength") == "proved"]
            self.assertNotIn("outer", proved, mode)
            self.assertNotIn("scale", proved, mode)
            with self.assertRaises(ValueError):
                Store(self.db, self.root).activate_snapshot("D2")

    def test_legacy_return_dependencies_withdraw_restore_and_consumers(self):
        """R direct/local/ternary/branches/discarded calls: revocation is
        persisted, observable through inspect/search, restored from the saved
        revoked snapshot, and independent returns keep their original claim.
        """
        head = ("def scale(x: int) -> int:\n    return 2*x\n\n"
                "def outer(x: int, a: bool) -> int:\n    ")
        tail = "\n\ndef independent(x: int) -> int:\n    return x+x\n"
        question = "哪些函数返回输入的两倍"
        # (label, body, expected proved titles after scale-root revocation,
        #  expected outer claim strength after revocation)
        cases = [
            ("direct", "return scale(x)", ["independent"], "unknown"),
            ("local", "v = scale(x)\nreturn v", ["independent"], "unknown"),
            ("ternary", "return scale(x) if a else scale(x)", ["independent"], "unknown"),
            ("one", "return scale(x) if a else x+x", ["independent"], "unknown"),
            ("local-branch", "v = scale(x)\nreturn v if a else x+x", ["independent"], "unknown"),
            ("if", "if a:\n    return scale(x)\nreturn x+x", ["independent"], "unknown"),
            ("expression", "scale(x)\nreturn scale(x)", ["independent"], "unknown"),
            ("unused", "scale(x)\nreturn x+x", ["independent", "outer"], "proved"),
            ("unused-branch", "if a:\n    scale(x)\nreturn x+x", ["independent", "outer"], "proved"),
            ("pure", "return x+x", ["independent", "outer"], "proved"),
            ("overwrite-independent", "v = scale(x)\nv = x+x\nreturn v",
             ["independent", "outer"], "proved"),
            ("overwrite-alias-dependent", "v = scale(x)\nw = v\nv = x+x\nreturn w",
             ["independent"], "unknown"),
            ("selection-condition-dependent", "return x+x if scale(x) > 0 else x+x",
             ["independent"], "unknown"),
        ]
        for label, body, expected_proved, expected_strength in cases:
            src = head + body.replace("\n", "\n    ") + tail
            with self.subTest(label=label), tempfile.TemporaryDirectory(prefix="r1-dep-") as td:
                p = Path(td); db = p / "db.sqlite3"
                (p / "calc.py").write_text(src, encoding="utf-8")
                snap = build_snapshot(p, snapshot_id="base", seq=1)
                st = Store(db, p)
                st.save_snapshot(snap)
                base_raw = st.get_snapshot_raw("base")

                def view(snapshot):
                    claims = [c for c in snapshot["claims"]
                              if c["subject"] == "fn:calc.py:outer"
                              and c["predicate"] == "normal_return"]
                    hits = search_snapshot(snapshot, question)["results"]
                    out = execute_query(snapshot, {
                        "v": "ca-query-1", "snapshot": snapshot["id"], "op": "inspect",
                        "args": {"ids": ["fn:calc.py:outer"], "parts": ["support"]}})
                    dep = out.get("proof_dependency") or {}
                    count = [a["decision"] for a in dep.get("assertions", [])
                             if a["subject_id"] == "fn:calc.py:outer"
                             and a["predicate"]["kind"] == "call_count"
                             and a["predicate"]["callee_id"] == "fn:calc.py:scale"]
                    outer_ent = next(e for e in snapshot["entities"]
                                     if e.get("kind") == "function" and e.get("name") == "outer")
                    return {
                        "claims": [[c.get("strength"), c.get("value"), c.get("proof_decision")]
                                   for c in claims],
                        "proved": sorted(r["title"] for r in hits if r.get("strength") == "proved"),
                        "call_count": count,
                        "legacy": {d["id"]: (d["status"], d["grants_proof"])
                                   for d in dep.get("legacy_dependencies", [])},
                        "tags": list(outer_ent.get("behavior_tags") or []),
                        "has_normal_assertion": any(
                            a["subject_id"] == "fn:calc.py:outer"
                            and a["predicate"]["kind"] == "normal_return"
                            for a in (snapshot.get("proof_graph") or {}).get("assertions", {}).values()),
                    }

                before = view(snap)
                self.assertIn("outer", before["proved"], label)
                self.assertIn("returns_double", before["tags"], label)
                dep_records = list((snap["proof_graph"].get("legacy_dependencies") or {}).values())
                migrated_labels = {"pure", "direct", "local", "overwrite-independent",
                                   "overwrite-alias-dependent"}
                if label in migrated_labels:
                    self.assertTrue(before["has_normal_assertion"], label)
                else:
                    self.assertFalse(before["has_normal_assertion"], label)
                    self.assertTrue(abs(len(dep_records) - 1) == 0, label)
                    # Legacy dependencies are invalidation-only; never new proof.
                    self.assertTrue(all(d.get("grants_proof") is False for d in dep_records), label)

                root = next(k for k, v in snap["proof_graph"]["roots"].items()
                            if v["subject_id"] == "fn:calc.py:scale" and v["kind"] == "source_anchor")
                revoked_snap = revoke_snapshot_proof(snap, root_ids=[root])
                st.save_snapshot(revoked_snap)
                after = view(Store(db, p).get_snapshot_raw())
                self.assertEqual(after["proved"], expected_proved, label)
                self.assertEqual(after["claims"][0][0], expected_strength, label)
                if expected_strength == "unknown":
                    self.assertEqual(after["claims"][0][2], "unknown", label)
                    self.assertNotIn("returns_double", after["tags"], label)
                    if label not in migrated_labels:
                        self.assertFalse(after["has_normal_assertion"], label)
                        # The dependency record reports the actual withdrawn basis.
                        self.assertTrue(any(st == "withdrawn" and grants is False
                                            for st, grants in after["legacy"].values()), label)
                        if label == "ternary":
                            app = AppState(p, db_path=db, seed=False)
                            pv = app.proof(subject_id="fn:calc.py:outer").get("proof") or {}
                            deps = pv.get("legacy_dependencies") or []
                            self.assertEqual(len(deps), 1)
                            self.assertEqual(deps[0].get("status"), "withdrawn")
                            self.assertIs(deps[0].get("grants_proof"), False)
                            outer_claim = next(c for c in app.store.get_snapshot_raw()["claims"]
                                               if c["subject"] == "fn:calc.py:outer"
                                               and c["predicate"] == "normal_return")
                            self.assertIs(outer_claim.get("proof_eligible"), False)
                    else:
                        self.assertTrue(after["has_normal_assertion"], label)
                else:
                    self.assertIn("returns_double", after["tags"], label)
                # Revocation does not recompute unrelated call-count evidence.
                if label == "unused-branch":
                    self.assertEqual(after["call_count"], ["refuted"], label)
                elif label in ("direct", "local", "local-branch", "unused"):
                    self.assertEqual(after["call_count"], ["proved"], label)

                # Old published version remains byte-for-byte logical raw/claims.
                self.assertEqual(Store(db, p).get_snapshot_raw("base")["claims"],
                                 base_raw["claims"])
                self.assertEqual(view(Store(db, p).get_snapshot_raw("base")), before)

                # Restore by clearing revocations on the *saved revoked* state.
                restored_in = Store(db, p).get_snapshot_raw()
                restored = revoke_snapshot_proof(restored_in, root_ids=[], replace=True)
                st.save_snapshot(restored)
                reopened = Store(db, p).get_snapshot_raw()
                self.assertEqual(reopened["parent_id"], restored_in["id"], label)
                self.assertEqual(reopened["claims"], snap["claims"], label)
                self.assertEqual(view(reopened), before, label)
                self.assertEqual(proof_snapshot_validation_errors(reopened, deep=True), [], label)

    def test_previous_proof_schema_records_are_quarantined_not_trusted(self):
        from codeatlas.proof_finalize import proof_graph_digest
        snap = self._snap("K0")
        legacy = copy.deepcopy(snap)
        legacy["proof_graph"]["schema"] = "proof-graph-1"
        legacy["proof_graph"]["digest"] = proof_graph_digest(legacy["proof_graph"])
        legacy["proof_binding"]["schema"] = "proof-binding-1"
        legacy["proof_binding"]["proof_graph_digest"] = legacy["proof_graph"]["digest"]
        self.assertTrue(proof_snapshot_validation_errors(legacy, deep=True))
        self.assertTrue(legacy_state(legacy)["applies"])
        out = execute_query(legacy, {"v": "ca-query-1", "snapshot": legacy["id"], "op": "inspect",
                                     "args": {"ids": ["fn:calc.py:preview"], "parts": ["support"]}})
        self.assertNotIn("proof_dependency", out)
        self.assertEqual([r["title"] for r in search_snapshot(
            legacy, "哪些函数返回输入的两倍")["results"] if r.get("strength") == "proved"], [])
        with self.assertRaises(ValueError):
            Store(self.db, self.root).save_snapshot(legacy)


if __name__ == "__main__":
    unittest.main()
