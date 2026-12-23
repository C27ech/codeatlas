"""Tests for multi-ownership DAG, path contexts and T01 supplement (v0.3)."""
from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from codeatlas import acceptance_v03, ownership
from codeatlas.pipeline import build_snapshot
from codeatlas.search import search_snapshot

ROOT = Path(__file__).resolve().parents[1]
MID = "fn:examples/ownership/network/request.py:request"


def _fixture_workspace(base: Path, order=("login", "sync"), drop_login_membership=False, cycle=False):
    (base / "network").mkdir(parents=True)
    shutil.copy2(ROOT / "examples/ownership/network/request.py", base / "network/request.py")
    if cycle:
        data = {"schema": "ca-ownership-1", "view": {"id": "function_map", "title": "功能地图"},
                "groups": [{"id": "a", "name": "A", "parent": "b"},
                           {"id": "b", "name": "B", "parent": "a"}],
                "memberships": [{"id": "a-req", "upper": "a",
                                 "member": {"path": "network/request.py", "symbol": "request"}}]}
        (base / "cycle.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        (base / "codeatlas.config.json").write_text(json.dumps({
            "sources": [{"path": "network/request.py"}], "ownership_files": ["cycle.json"]}), encoding="utf-8")
        return
    for name in order:
        data = json.loads((ROOT / ("examples/ownership/%s.json" % name)).read_text(encoding="utf-8"))
        for m in data.get("memberships", []):
            m["member"] = {"path": "network/request.py", "symbol": "request"}
        for n in data.get("context_notes", []):
            n["member"] = {"path": "network/request.py", "symbol": "request"}
        if name == "login" and drop_login_membership:
            data["memberships"] = [m for m in data.get("memberships", []) if m.get("id") != "login-request"]
            data["context_notes"] = [n for n in data.get("context_notes", []) if n.get("upper") != "login"]
        (base / ("%s.json" % name)).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    (base / "codeatlas.config.json").write_text(json.dumps({
        "sources": [{"path": "network/request.py"}],
        "ownership_files": ["%s.json" % n for n in order]}), encoding="utf-8")


class OwnershipTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.snap = build_snapshot(ROOT, mode="full")
        cls.ctx = ownership.context_view(cls.snap, MID, view_id="function_map")

    def test_two_direct_uppers_two_paths_one_definition_and_no_parent_field(self):
        reqs = [e for e in self.snap["entities"] if e.get("kind") == "function" and e.get("name") == "request"]
        self.assertEqual([e["id"] for e in reqs], [MID])
        self.assertNotIn("parent_id", reqs[0])
        info = self.snap["ownership"]
        self.assertEqual((info["schema"], info["status"]), ("ca-ownership-1", "recorded"))
        self.assertEqual(info["counts"]["groups"], 3)
        self.assertEqual(info["counts"]["memberships"], 2)
        self.assertEqual([u["upper"]["name"] for u in self.ctx["direct_uppers"]], ["登录", "同步"])
        self.assertEqual([p["path_label"] for p in self.ctx["paths"]],
                         ["客户端 → 登录 → request", "客户端 → 同步 → request"])
        self.assertEqual({p["member_id"] for p in self.ctx["paths"]}, {MID})
        logical = [r for r in self.snap["relations"] if r.get("type") == "CONTAINS"
                   and (r.get("qualifiers") or {}).get("containment_kind") == "logical_group"]
        self.assertEqual(len(logical), 4)
        self.assertEqual(len({r["id"] for r in logical}), 4)
        for r in logical:
            self.assertIn("view_id", r.get("qualifiers") or {})
            self.assertEqual((r.get("scope") or {}).get("view_id"), "function_map")
            self.assertTrue(r.get("qualifiers", {}).get("supports"))

    def test_shared_evidence_counted_once_and_upper_notes_scoped_to_their_path(self):
        by_label = {p["path_label"]: p for p in self.ctx["paths"]}
        login = next(p for l, p in by_label.items() if "登录" in l)
        sync = next(p for l, p in by_label.items() if "同步" in l)
        self.assertIn("note:ownership:function_map:login-session", [n["id"] for n in login["notes"]])
        self.assertNotIn("note:ownership:function_map:login-session", [n["id"] for n in sync["notes"]])
        self.assertIn("note:ownership:function_map:sync-version", [n["id"] for n in sync["notes"]])
        self.assertNotIn("note:ownership:function_map:sync-version", [n["id"] for n in login["notes"]])
        shared_note = "note:ownership:function_map:shared-contract"
        self.assertIn(shared_note, [n["id"] for n in login["notes"]])
        self.assertIn(shared_note, [n["id"] for n in sync["notes"]])
        self.assertEqual([n["id"] for n in self.ctx["summary"]["shared_notes"]], [shared_note])
        ev = next(e for e in self.ctx["evidence"] if e["id"] == "ev:shared-contract")
        self.assertEqual((ev["count"], ev["shared"]), (2, True))
        self.assertEqual([e["id"] for e in self.ctx["summary"]["shared_evidence"]], ["ev:shared-contract"])
        # Login-only evidence/notes are absent from sync path and global summary.
        self.assertEqual({e["id"] for e in login["all_evidence"]}, {"ev:shared-contract", "ev:login-doc"})
        self.assertEqual({e["id"] for e in sync["all_evidence"]}, {"ev:shared-contract", "ev:sync-doc"})
        self.assertNotIn("ev:login-doc", [e["id"] for e in self.ctx["summary"]["shared_evidence"]])
        self.assertNotIn("note:ownership:function_map:login-session",
                         [n["id"] for n in self.ctx["summary"]["shared_notes"]])

    def test_ownership_search_queries(self):
        d = search_snapshot(self.snap, "request 属于哪些直接上层？", limit=10)
        self.assertEqual((d["parsed"]["intent"], d["total"]), ("ownership", 2))
        self.assertEqual({r["entity_id"] for r in d["results"]},
                         {"group:function_map:login", "group:function_map:sync"})
        p = search_snapshot(self.snap, "从客户端到 request 有几条功能路径？", limit=10)
        self.assertEqual((p["parsed"]["intent"], p["total"]), ("ownership", 2))
        self.assertEqual({r["kind"] for r in p["results"]}, {"ownership_path"})
        self.assertEqual({r["entity_id"] for r in p["results"]}, {MID})
        c = search_snapshot(self.snap, "request 的用途说明", limit=10)
        self.assertEqual((c["parsed"]["intent"], c["total"]), ("ownership", 2))
        by_title = {r["title"]: r for r in c["results"]}
        login = next(r for t, r in by_title.items() if "登录" in t)
        sync = next(r for t, r in by_title.items() if "同步" in t)
        self.assertIn("note:ownership:function_map:login-session", [n["id"] for n in login["notes"]])
        self.assertNotIn("note:ownership:function_map:login-session", [n["id"] for n in sync["notes"]])
        m = search_snapshot(self.snap, "同步有哪些成员", limit=10)
        self.assertEqual((m["parsed"]["intent"], m["total"]), ("ownership", 1))
        self.assertEqual(m["results"][0]["entity_id"], MID)

    def test_import_order_does_not_change_graph_or_contexts(self):
        with tempfile.TemporaryDirectory() as t1, tempfile.TemporaryDirectory() as t2:
            _fixture_workspace(Path(t1), ("login", "sync"))
            _fixture_workspace(Path(t2), ("sync", "login"))
            a = build_snapshot(Path(t1), mode="full")
            b = build_snapshot(Path(t2), mode="full")

        def signature(snap):
            cv = ownership.context_view(snap, "fn:network/request.py:request", view_id="function_map")
            return ([(u["upper_id"], [e["id"] for e in u["edges"]]) for u in cv["direct_uppers"]],
                    [(p["path_label"], p["node_ids"], p["edge_ids"], [n["id"] for n in p["notes"]],
                      [e["id"] for e in p["all_evidence"]]) for p in cv["paths"]],
                    [(e["id"], e["count"]) for e in cv["evidence"]],
                    [n["id"] for n in cv["summary"]["shared_notes"]])
        self.assertEqual(signature(a), signature(b))
        self.assertEqual(a["ownership"]["counts"], b["ownership"]["counts"])
        # Entities/relations (excluding order-specific metadata) are identical too.
        ea = sorted((e["id"], e["kind"], e.get("name")) for e in a["entities"])
        eb = sorted((e["id"], e["kind"], e.get("name")) for e in b["entities"])
        self.assertEqual(ea, eb)
        ra = sorted((r["id"], r["type"], r["source"], r["target"]) for r in a["relations"])
        rb = sorted((r["id"], r["type"], r["source"], r["target"]) for r in b["relations"])
        self.assertEqual(ra, rb)

    def test_revoking_login_membership_retains_sync_path_common_evidence_and_definition(self):
        # Query-level exclusion of the login membership edge.
        login_edge = next(e["id"] for item in self.ctx["direct_uppers"] if item["upper"]["name"] == "登录"
                          for e in item["edges"])
        cv = ownership.context_view(self.snap, MID, view_id="function_map", excluded_edge_ids=[login_edge])
        self.assertEqual([u["upper"]["name"] for u in cv["direct_uppers"]], ["同步"])
        self.assertEqual([p["path_label"] for p in cv["paths"]], ["客户端 → 同步 → request"])
        self.assertNotIn("note:ownership:function_map:login-session", [n["id"] for n in cv["notes"]])
        self.assertIn("note:ownership:function_map:sync-version", [n["id"] for n in cv["notes"]])
        self.assertIn("ev:shared-contract", [e["id"] for e in cv["paths"][0]["all_evidence"]])
        self.assertTrue(any(e["id"] == MID for e in self.snap["entities"]))
        # Rebuild with the login membership removed: same retention, persisted source.
        with tempfile.TemporaryDirectory() as tmp:
            _fixture_workspace(Path(tmp), ("login", "sync"), drop_login_membership=True)
            revoked = build_snapshot(Path(tmp), mode="full")
        rcv = ownership.context_view(revoked, "fn:network/request.py:request", view_id="function_map")
        self.assertEqual([u["upper"]["name"] for u in rcv["direct_uppers"]], ["同步"])
        self.assertEqual([p["path_label"] for p in rcv["paths"]], ["客户端 → 同步 → request"])
        self.assertIn("ev:shared-contract", [e["id"] for e in rcv["paths"][0]["all_evidence"]])
        self.assertTrue(any(e["id"] == "fn:network/request.py:request" and e["kind"] == "function"
                            for e in revoked["entities"]))

    def test_hierarchy_cycle_is_conflict_not_effective_path_but_calls_can_recurse(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            _fixture_workspace(base, cycle=True)
            # Add a recursive Python function: call recursion is a different
            # relation family and must not be rejected by hierarchy checks.
            (base / "rec.py").write_text("def rec(n: int) -> int:\n    return rec(n)\n", encoding="utf-8")
            cfg = json.loads((base / "codeatlas.config.json").read_text(encoding="utf-8"))
            cfg["sources"].append({"path": "rec.py"})
            (base / "codeatlas.config.json").write_text(json.dumps(cfg), encoding="utf-8")
            snap = build_snapshot(base, mode="full")
        info = snap["ownership"]
        self.assertEqual(len(info["conflicts"]), 1)
        conflict_edges = [r for r in snap["relations"] if r.get("type") == "CONTAINS"
                          and r.get("certainty") == "conflict"
                          and (r.get("qualifiers") or {}).get("hierarchy_conflict")]
        self.assertEqual(len(conflict_edges), 1)
        self.assertTrue(any(d.get("code") == "ownership-hierarchy-cycle" for d in snap["diagnostics"]))
        cv = ownership.context_view(snap, "fn:network/request.py:request", view_id="function_map")
        self.assertEqual([u["upper"]["name"] for u in cv["direct_uppers"]], ["A"])
        self.assertEqual([p["path_label"] for p in cv["paths"]], ["A → request"])
        # Recursive call is still registered; the logical hierarchy conflict did
        # not suppress CALLS/MAY_CALL relations.
        call_rels = [r for r in snap["relations"] if r.get("type") in ("CALLS", "MAY_CALL")
                     and r.get("target") == "fn:rec.py:rec"]
        self.assertTrue(call_rels)

    def test_missing_membership_member_is_diagnosed_not_guessed(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "codeatlas.config.json").write_text(json.dumps({
                "sources": [], "ownership_files": ["bad.json"]}), encoding="utf-8")
            (base / "bad.json").write_text(json.dumps({
                "schema": "ca-ownership-1", "view": {"id": "function_map"},
                "groups": [{"id": "login", "name": "登录"}],
                "memberships": [{"id": "bad", "upper": "login",
                                 "member": {"path": "missing.py", "symbol": "request"}}]}), encoding="utf-8")
            snap = build_snapshot(base, mode="full")
        self.assertFalse([r for r in snap["relations"] if r.get("type") == "CONTAINS"
                          and (r.get("qualifiers") or {}).get("containment_kind") == "logical_group"
                          and (r.get("qualifiers") or {}).get("category") == "功能归属"])
        self.assertTrue(any(d.get("code") == "ownership-member-missing" for d in snap["diagnostics"]))

    def test_legacy_snapshot_without_ownership_reports_not_recorded(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "a.py").write_text("def request(x: int) -> int:\n    return x\n", encoding="utf-8")
            old = build_snapshot(base, mode="full")
        self.assertEqual((old.get("ownership") or {}).get("status"), "not_recorded")
        self.assertEqual(ownership.ownership_info(old)["status"], "not_recorded")
        res = search_snapshot(old, "request 属于哪些直接上层？", limit=10)
        self.assertEqual((res["parsed"]["intent"], res["total"]), ("ownership", 0))
        self.assertIn("未记录", res["parsed"]["explanation"])
        self.assertEqual(ownership.context_view(old, "fn:a.py:request")["status"], "not_recorded")

    def test_t01_ownership_supplement_items(self):
        res = acceptance_v03.compute_ownership_acceptance(None, self.snap, self.snap, [])
        statuses = {i["id"]: i["status"] for i in res["items"]}
        self.assertEqual([i["id"] for i in res["items"]], ["T01-M1", "T01-M2", "T01-M3", "T01-M4", "T01-M5"])
        self.assertEqual(statuses, {"T01-M1": "pass", "T01-M2": "partial", "T01-M3": "pass",
                                    "T01-M4": "pass", "T01-M5": "pass"})
        self.assertEqual((res["passed"], res["partial"], res["failed"], res["total"]), (4, 1, 0, 5))
        self.assertEqual(res["status"], "partial")


if __name__ == "__main__":
    unittest.main()
