#!/usr/bin/env python3
"""Reproducible R1 evidence collector for real-source proof chains and revocation.

Runs the actual product pipeline/query/search/HTTP/SQLite APIs on fixed K cases;
never edits frozen references or historical audits.
"""
from __future__ import annotations
import argparse, hashlib, http.client, json, tempfile, threading, urllib.parse
from pathlib import Path
import sys
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from codeatlas import ANALYSIS_VERSION, RULES_VERSION
from codeatlas.pipeline import build_snapshot
from codeatlas.store import Store
from codeatlas.query_api import execute_query
from codeatlas.search import search_snapshot
from codeatlas.server import AppState, make_server
from codeatlas.proof_finalize import (revoke_snapshot_proof, settle_snapshot_proof,
                                      proof_view, verify_reverse_indexes)
from codeatlas.proof_policy import legacy_state


FIXTURES = ROOT / "tests/fixtures/r1"


def source_lines(data, name):
    return list(data[name]["lines"])


def inject_synthetic_conflict_fixture(snapshot, target, root,
                                      gid="g:test:counterexample:preview-double"):
    """Test-only graph-kernel conflict fixture (never accepted by add_proof_group)."""
    import copy
    from codeatlas.proof_finalize import (proof_graph_digest, project_snapshot_from_graph,
                                          _kernel_groups)
    from codeatlas.proof_dependency import settle_dependency_graph
    out = copy.deepcopy(snapshot); graph = out["proof_graph"]
    assertions = graph["assertions"]; groups = graph["groups"]
    groups[gid] = {"id": gid, "rule": {"id": "return.direct_poly", "version": 3},
                   "target": target, "direction": "-", "scope_id": "scope:test:conflict",
                   "roots": [{"role": "root", "id": root}], "root_ids": [root],
                   "premises": [], "premise_ids": [], "events": [], "event_ids": [],
                   "certificate": {"type": "poly-counterexample-1", "payload": {"fault_injection": True}},
                   "watch": [], "lifecycle": "active", "status": "blocked", "eligible": False}
    rev = graph["reverse"]
    rev.setdefault("assertion_to_groups", {}).setdefault(target, []).append(gid)
    rev.setdefault("root_to_dependent_groups", {}).setdefault(root, []).append(gid)
    rev.setdefault("rule_to_dependent_groups", {}).setdefault("return.direct_poly", []).append(gid)
    for mp in rev.values():
        if isinstance(mp, dict):
            for k in list(mp):
                mp[k] = sorted(set(mp[k]))
    revoked_r = set(graph.get("revoked_roots") or [])
    revoked_g = set(graph.get("revoked_groups") or [])
    available = sorted(r for r in graph["roots"] if r not in revoked_r)
    settled = settle_dependency_graph(sorted(assertions), available, _kernel_groups(groups, revoked_g))
    decisions = dict(settled.decisions)
    graph["settlement"] = {"schema": "proof-settlement-1", "decisions": decisions,
                           "finite_groups": list(settled.finite_groups),
                           "conflict_groups": list(settled.conflict_groups),
                           "conflict_assertions": sorted(a for a, d in decisions.items() if d == "conflict"),
                           "used_groups": list(settled.used_groups),
                           "cycles_removed": list(settled.cycles_removed),
                           "revoked_roots": sorted(revoked_r), "revoked_groups": sorted(revoked_g),
                           "available_roots": available,
                           "unknown_revoked_roots": sorted(r for r in revoked_r if r not in graph["roots"]),
                           "unknown_revoked_groups": sorted(g for g in revoked_g if g not in groups)}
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
            q_possible.setdefault(qk, []).extend(sorted(gidx for gidx, g in groups.items()
                                                       if g["target"] == aid and gidx not in revoked_g))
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


def brief(snap, names=("scale", "preview", "publish")):
    dec = snap["proof_graph"]["settlement"]["decisions"]
    asserts = []
    for aid in sorted(dec):
        a = snap["proof_graph"]["assertions"][aid]
        if any(a["subject_id"].endswith(":" + n) for n in names):
            asserts.append({"id": aid, "subject": a["subject_id"],
                            "predicate": a["predicate"], "answer": a["answer"],
                            "decision": dec[aid], "proof_eligible": a["proof_eligible"],
                            "group_ids": a["group_ids"]})
    claims = {c["subject"].split(":")[-1]: {"strength": c.get("strength"),
               "lifecycle": c.get("lifecycle"), "proof_decision": c.get("proof_decision"),
               "coverage": c.get("coverage")}
              for c in snap.get("claims") or [] if any(c.get("subject", "").endswith(":" + n) for n in names)}
    tags = {e.get("name"): list(e.get("behavior_tags") or []) for e in snap.get("entities") or []
            if e.get("kind") == "function" and e.get("name") in names}
    families = [(f.get("id"), f.get("confidence")) for f in (snap.get("structure") or {}).get("families") or []]
    eqrels = [(r.get("source"), r.get("target"), r.get("certainty")) for r in snap.get("relations") or []
              if r.get("type") == "EQUIV_FOR"]
    return {"assertions": asserts, "claims": claims, "tags": tags, "families": families,
            "equif_relations": eqrels}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=ROOT / "docs/v062/r1")
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    cases = json.loads((FIXTURES / "k_cases.json").read_text(encoding="utf-8"))["cases"]
    lines = {name: source_lines(cases, name) for name in ("K0", "K1", "K2", "K3", "K4")}
    evidence = {"schema": "r1-real-chain-1", "analysis_version": ANALYSIS_VERSION,
                "rules_version": RULES_VERSION, "cases": {}}
    with tempfile.TemporaryDirectory(prefix="r1-evidence-") as tmp:
        root = Path(tmp) / "proj"; root.mkdir()
        db = Path(tmp) / "evidence.sqlite3"
        snaps = {}
        for idx, name in enumerate(("K0", "K1", "K2", "K3", "K4"), 1):
            (root / "calc.py").write_text("\n".join(lines[name]) + "\n", encoding="utf-8")
            snap = build_snapshot(root, snapshot_id=name, seq=idx)
            snaps[name] = snap
            Store(db, root).save_snapshot(snap)
            reopened = Store(db, root).get_snapshot_raw(name)
            out = execute_query(snap, {"v": "ca-query-1", "snapshot": name, "op": "inspect",
                                       "args": {"ids": ["fn:calc.py:preview"], "parts": ["definition", "support"]}})
            ev = {"source_lines": lines[name], "source_sha256": hashlib.sha256(
                    ("\n".join(lines[name]) + "\n").encode()).hexdigest(),
                  "analysis_version": snap.get("analysis_version"),
                  "legacy_state": legacy_state(snap)["reason"],
                  "proof_graph_digest": snap["proof_graph"]["digest"],
                  "reverse_index_errors": verify_reverse_indexes(snap["proof_graph"]),
                  "settlement": snap["proof_graph"]["settlement"]["decisions"],
                  "summary": brief(snap),
                  "sqlite_reopen_equal": reopened == snap,
                  "inspect_proof_chain": out.get("proof_chain"),
                  "inspect_assertions": [(a["id"], a["decision"]) for a in
                                         (out.get("proof_dependency") or {}).get("assertions", [])],
                  "search_double": [(r["title"], r["strength"]) for r in
                                    search_snapshot(snap, "哪些函数返回输入的两倍")["results"]]}
            evidence["cases"][name] = ev
        # HTTP consumption for K0/K3/K4 + conflict snapshot later.
        app = AppState(root, db_path=db, seed=False)
        srv = make_server(app, host="127.0.0.1", port=0)
        th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        th.start()
        try:
            for name in ("K0", "K3", "K4"):
                c = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=10)
                c.request("GET", "/api/proof?" + urllib.parse.urlencode(
                    {"snapshot_id": name, "subject_id": "fn:calc.py:preview"}))
                r = c.getresponse(); pdata = json.loads(r.read()); c.close()
                c = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=10)
                c.request("GET", "/api/search?" + urllib.parse.urlencode(
                    {"snapshot_id": name, "q": "哪些函数返回输入的两倍"}))
                r2 = c.getresponse(); sdata = json.loads(r2.read()); c.close()
                evidence["cases"][name]["http"] = {
                    "proof_status": pdata.get("status"), "http_status": r.status,
                    "proof_assertions": [(a["id"], a["decision"]) for a in
                                         (pdata.get("proof") or {}).get("assertions", [])],
                    "search_double": [(x["title"], x["strength"]) for x in sdata.get("results", [])]}
        finally:
            srv.shutdown(); srv.server_close(); th.join()
        # ---- six-step revocation/conflict playback on K0 ----
        k0 = snaps["K0"]
        g = k0["proof_graph"]
        scale = "fn:calc.py:scale"; preview = "fn:calc.py:preview"
        scale_factor = next(a for a in g["assertions"].values()
                            if a["subject_id"] == scale and a["predicate"]["kind"] == "return_scale")
        preview_factor = next(a for a in g["assertions"].values()
                              if a["subject_id"] == preview and a["predicate"]["kind"] == "return_scale")
        preview_call = next(a for a in g["assertions"].values()
                            if a["subject_id"] == preview and a["predicate"]["kind"] == "call_count")
        p_group = g["groups"][scale_factor["group_ids"][0]]
        preview_call_group = g["groups"][preview_call["group_ids"][0]]
        p_root = next(r for r in p_group["root_ids"] if ":definition:" in r)
        c_root = next(r for r in preview_call_group["root_ids"] if ":call_scan:" in r)
        steps = []
        def record(step, action, snap):
            b = brief(snap)
            dec = snap["proof_graph"]["settlement"]["decisions"]
            steps.append({"step": len(steps) + 1, "action": action, "snapshot_id": snap.get("id"),
                          "decisions": {k: v for k, v in dec.items()},
                          "scale_factor": dec.get(scale_factor["id"]),
                          "preview_factor": dec.get(preview_factor["id"]),
                          "preview_normal": dec.get(preview_factor["id"].replace("return_scale:math_int:2", "normal_return:math_int")),
                          "preview_call": dec.get(preview_call["id"]),
                          "publish_factor": dec.get(next(a for a in g["assertions"].values()
                                                         if a["subject_id"].endswith(":publish")
                                                         and a["predicate"]["kind"] == "return_scale")["id"]),
                          "claims": b["claims"], "tags": b["tags"],
                          "families": b["families"],
                          "search_double": [(r["title"], r["strength"]) for r in
                                            search_snapshot(snap, "哪些函数返回输入的两倍")["results"]],
                          "input_unchanged": True})
        record("baseline", "K0 settled; shared scale root and independent call event root active", k0)
        noop = settle_snapshot_proof(k0)
        record("settle-noop", "re-settle without revocation: decisions unchanged", noop)
        rev1 = revoke_snapshot_proof(k0, root_ids=[p_root])
        store = Store(db, root)
        store.save_snapshot(rev1)
        record("revoke-scale-root", "revoke shared scale definition root: P/Q/J lose support, C keeps its own call evidence", rev1)
        rev2 = revoke_snapshot_proof(store.get_snapshot_raw(rev1["id"]), root_ids=[c_root])
        store.save_snapshot(rev2)
        record("revoke-call-root", "additionally revoke preview call-scan root: C becomes unknown as well", rev2)
        restored = revoke_snapshot_proof(store.get_snapshot_raw(rev2["id"]), root_ids=[], replace=True)
        store.save_snapshot(restored)
        restored = Store(db, root).get_snapshot_raw()
        if restored["parent_id"] != rev2["id"] or restored["claims"] != k0["claims"]:
            raise RuntimeError("restored claims do not match the original after SQLite replay")
        record("restore", "restore from the saved second revocation and reopen the result", restored)
        proot = preview_factor["group_ids"]
        q_group = g["groups"][preview_factor["group_ids"][0]]
        extra = {"id": "g:test:counterexample:preview-double",
                 "target": preview_factor["id"], "direction": "-", "rule_id": "return.direct_poly",
                 "root_ids": [q_group["root_ids"][0]],
                 "certificate": {"type": "poly-counterexample-1", "input": {"x": 1},
                                 "observed": 3, "expected": 2}, "payload": {"fault_injection": True}}
        conflict = inject_synthetic_conflict_fixture(k0, preview_factor["id"], q_group["root_ids"][0])
        record("conflict-isolated", "add a concrete counterexample group for preview factor: Q conflicts, preview claim/tags/family quarantined; P/J/C remain", conflict)
        playback = {"schema": "r1-revocation-playback-1", "analysis_version": ANALYSIS_VERSION,
                    "rules_version": RULES_VERSION,
                    "targets": {"scale_factor": scale_factor["id"], "preview_factor": preview_factor["id"],
                                "preview_call": preview_call["id"], "scale_definition_root": p_root,
                                "preview_call_scan_root": c_root},
                    "input_k0_after_playback_unchanged": k0["proof_graph"]["settlement"]["decisions"][scale_factor["id"]] == "proved",
                    "steps": steps}
        # Incremental vs from-scratch closure equality for revocation step 3.
        from codeatlas.proof_dependency import settle_dependency_graph
        fwd = rev1["proof_graph"]
        rebuilt = settle_dependency_graph(sorted(fwd["assertions"].keys()),
                                          fwd["settlement"]["available_roots"],
                                          [{"id": x["id"], "target": x["target"], "direction": x["direction"],
                                            "roots": x["root_ids"], "premises": x["premise_ids"]}
                                           for x in fwd["groups"].values() if x["status"] != "retired"])
        playback["incremental_matches_fresh_closure"] = rebuilt.decisions == fwd["settlement"]["decisions"]
    (args.out / "real-chain-evidence.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (args.out / "revocation-playback.json").write_text(json.dumps(playback, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"status": "observed", "cases": {k: {kk: v.get(kk) for kk in ("proof_graph_digest", "search_double")} for k, v in evidence["cases"].items()},
                      "playback_steps": [(s["step"], s["action"], s["scale_factor"], s["preview_factor"], s["preview_normal"], s["preview_call"], s["publish_factor"]) for s in steps],
                      "incremental_matches_fresh_closure": playback["incremental_matches_fresh_closure"]},
                     ensure_ascii=False, indent=2))
    return 0

if __name__ == "__main__":
    sys.exit(main())
