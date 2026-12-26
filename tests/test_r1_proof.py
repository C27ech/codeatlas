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
                                      verify_reverse_indexes)
from codeatlas.proof_policy import legacy_state
from codeatlas.query_api import execute_query
from codeatlas.search import search_snapshot
from codeatlas.server import AppState, make_server
from codeatlas.store import Store

ROOT = Path(__file__).resolve().parents[1]
DEP = ROOT / "工程框架/v0.6.2-首批补修与证明依赖图"
Q = ROOT / "工程框架/查询与维护-固定样例.json"
M = ROOT / "工程框架/v0.6.2/维护对照.json"


def _lines(data, name):
    if name == "K4":
        # K3-style context plus one extra unit: scale(x + 1) + x = 3x + 2.
        base = _lines(data, "K0")
        base[4] = "    return scale(x + 1) + x"
        return base
    spec = data[name]
    if "lines" in spec:
        return list(spec["lines"])
    base = _lines(data, spec["base"])
    base[spec["line"] - 1] = spec["replacement"]
    return base


def _build(root, data, name, seq=1):
    (root / "calc.py").write_text("\n".join(_lines(data, name)) + "\n", encoding="utf-8")
    return build_snapshot(root, snapshot_id=name, seq=seq)


def _by_subject(graph):
    out = {}
    for a in graph["assertions"].values():
        out.setdefault(a["subject_id"], []).append(a)
    return out


@unittest.skipUnless((DEP / "图输入.jsonl").is_file() and (DEP / "图期望.jsonl").is_file(),
                     "proof dependency design fixtures not present")
class Dependency576Tests(unittest.TestCase):
    def test_576_rows_match_independent_expected_and_byte_digest(self):
        raw = (DEP / "图输入.jsonl").read_bytes()
        expected_raw = (DEP / "图期望.jsonl").read_bytes()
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
        rows = [json.loads(line) for line in (DEP / "图输入.jsonl").read_text().splitlines()]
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
        self.q = json.loads(Q.read_text(encoding="utf-8"))["inputs"]
        self.m = json.loads(M.read_text(encoding="utf-8"))["inputs"]
        self.snaps = {}

    def tearDown(self):
        self.tmp.cleanup()

    def _snap(self, name, seq=None):
        src = self.m if name in self.m else self.q
        seq = seq if seq is not None else {"K0": 1, "K1": 2, "K2": 3, "K3": 4, "K4": 5}[name]
        snap = _build(self.root, src, name, seq=seq)
        self.snaps[name] = snap
        return snap

    def test_k0_to_k4_real_chain_settlement_projection_and_search(self):
        k0 = self._snap("K0")
        graph = k0["proof_graph"]
        self.assertEqual(graph["schema"], "proof-graph-1")
        self.assertFalse(legacy_state(k0)["applies"])
        by_subject = _by_subject(graph)
        self.assertEqual({a["predicate"].get("factor") for a in by_subject["fn:calc.py:scale"]
                          if a["predicate"]["kind"] == "return_scale"}, {2})
        self.assertEqual({a["predicate"].get("factor") for a in by_subject["fn:calc.py:preview"]
                          if a["predicate"]["kind"] == "return_scale"}, {2})
        # Preview factor assertion has a real premise on scale's factor assertion.
        q_group = next(g for g in graph["groups"].values()
                       if g["target"] == "as:fn:calc.py:preview:return_scale:math_int:2")
        p_aid = "as:fn:calc.py:scale:return_scale:math_int:2"
        self.assertIn(p_aid, q_group["premise_ids"])
        self.assertTrue(q_group["eligible"])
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
        self.assertIn("as:fn:calc.py:scale:return_scale:math_int:2",
                      k3["proof_graph"]["groups"]["g:fn:calc.py:preview:return_scale:3:compose"]["premise_ids"])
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

    def test_conflict_evidence_isolated_and_reverse_indexes_consistent(self):
        k0 = self._snap("K0")
        target = "as:fn:calc.py:preview:return_scale:math_int:2"
        proot = k0["proof_graph"]["groups"]["g:fn:calc.py:preview:return_scale:2:compose"]["root_ids"][0]
        extra = {"id": "g:test:counterexample:preview-double", "target": target, "direction": "-",
                 "rule_id": "return.direct_poly", "root_ids": [proot],
                 "certificate": {"type": "poly-counterexample-1", "input": {"x": 1},
                                 "observed": 3, "expected": 2}, "payload": {"fault_injection": True}}
        conflict = add_proof_group(k0, extra)
        dec = conflict["proof_graph"]["settlement"]["decisions"]
        self.assertEqual(dec[target], "conflict")
        self.assertEqual(dec["as:fn:calc.py:preview:normal_return:math_int"], "unknown")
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
        # Removing a forward premise without updating reverse is detected.
        bad = copy.deepcopy(conflict["proof_graph"])
        bad["groups"]["g:fn:calc.py:preview:return_scale:2:compose"]["root_ids"].append("root:missing")
        self.assertTrue(verify_reverse_indexes(bad))
        Store(self.db, self.root).save_snapshot(conflict)
        reopened = Store(self.db, self.root).get_snapshot_raw(conflict["id"])
        self.assertEqual({c["strength"] for c in reopened["claims"] if c["subject"].endswith("preview")}, {"unknown"})
        self.assertNotIn("preview", [r["title"] for r in search_snapshot(reopened, "哪些函数返回输入的两倍")["results"]
                                     if r.get("strength") == "proved"])


if __name__ == "__main__":
    unittest.main()
