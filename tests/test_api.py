"""End-to-end HTTP API tests against a temporary SQLite project database."""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from codeatlas.server import AppState, make_server

ROOT = Path(__file__).resolve().parents[1]
F18 = "field:examples/health/state.py:PlayerState.field_18"
F24 = "field:examples/health/state.py:PlayerState.field_24"


class HttpApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="codeatlas-api-")
        db = str(Path(self.tmp.name) / "test.sqlite3")
        self.app = AppState(ROOT, db_path=db, seed=True)
        self.server = make_server(self.app, "127.0.0.1", 0)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self.tmp.cleanup()

    def request(self, method, path, body=None, query=None):
        url = self.base + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as err:
            raw = err.read().decode("utf-8")
            try:
                payload = json.loads(raw)
            except ValueError:
                payload = {"raw": raw}
            return err.code, payload

    # ---------------- read/static ----------------
    def test_health_bootstrap_and_static_baseline(self):
        status, health = self.request("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["name"], "CodeAtlas")
        status, b = self.request("GET", "/api/bootstrap")
        self.assertEqual(status, 200)
        for key in ("app", "snapshots", "current_snapshot_id", "snapshot", "annotations", "all_annotations",
                    "tasks", "llm", "observations", "activity", "acceptance"):
            self.assertIn(key, b)
        self.assertEqual(b["snapshot"]["stats"]["model_requests"], 0)
        self.assertEqual(b["snapshot"]["schema_version"], 1)
        self.assertEqual(len(b["tasks"]), 7)
        self.assertGreaterEqual(len(b["tasks"][0]["evidence"]), 5)
        self.assertEqual(b["llm"]["provider"], "disabled")
        self.assertEqual(b["llm"]["budget"]["used"], 0)
        self.assertEqual(len(b["observations"]), 1)
        self.assertTrue(b["observations"][0]["is_demo"])
        self.assertEqual(b["acceptance"]["total"], 26)
        self.assertEqual(b["acceptance"]["failed"], 0)

    def test_search_endpoint_and_filters(self):
        status, res = self.request("GET", "/api/search", query={"q": "正常返回零且仍调用外部函数", "limit": 5})
        self.assertEqual(status, 200)
        titles = [r["title"] for r in res["results"]]
        self.assertEqual(titles[:2], ["keep_effect", "called_once"])
        self.assertEqual(res["parsed"]["intent"], "zero_return_external")
        self.assertEqual(res["results"][0]["strength"], "conditional")
        for values in (("a", "!a"), ("!a", "a"), ("!a", "a", "")):
            params = [("q", "正常返回零且仍调用外部函数")] + [("condition", c) for c in values]
            status, conflict = self.request("GET", "/api/search", query=params)
            self.assertEqual(status, 200)
            self.assertEqual(conflict["results"], [])
            self.assertIn("冲突", conflict["parsed"]["explanation"])
        # exact raw symbol and architecture filter
        status, exact = self.request("GET", "/api/search", query={"q": "* 2", "limit": 10})
        self.assertEqual(status, 200)
        self.assertTrue(any(r["location"]["path"] == "examples/dispatch.py" for r in exact["results"]))
        status, asm = self.request("GET", "/api/search", query={
            "q": "哪些函数等于输入两倍", "build": "arm64-o2", "limit": 10})
        self.assertEqual(status, 200)
        self.assertTrue(asm["results"])
        self.assertTrue(all(r.get("build_id") in (None, "arm64-o2") for r in asm["results"]))
        # empty query and missing snapshot
        status, empty = self.request("GET", "/api/search", query={"q": ""})
        self.assertEqual(status, 200)
        self.assertEqual(empty["results"], [])
        status, err = self.request("GET", "/api/search", query={"q": "apply", "snapshot_id": "nope"})
        self.assertEqual(status, 404)
        self.assertEqual(err["error"]["code"], "snapshot_not_found")

    def test_graph_endpoint_entry_filter(self):
        status, g = self.request("GET", "/api/graph", query={
            "focus": "fn:examples/dispatch.py:same_result", "entry": "same_result", "depth": 2})
        self.assertEqual(status, 200)
        self.assertEqual(g["focus"], "fn:examples/dispatch.py:same_result")
        funcs = {n.get("original_name") for n in g["nodes"] if n["kind"] == "function"}
        self.assertIn("twice", funcs)
        self.assertIn("add_self", funcs)
        self.assertNotIn("bonus", funcs)
        self.assertFalse(g["truncated"])
        self.assertTrue(g["edges"])
        # Uncertainty is explicit in edges.
        call_edges = [e for e in g["edges"] if e["type"] == "CALLS" and e["target"].endswith(":twice")]
        self.assertTrue(call_edges)
        self.assertTrue(any(e["certainty"] == "conditional" and "flag" in e["condition"] for e in call_edges))
        status, missing = self.request("GET", "/api/graph", query={"focus": "fn:nope", "snapshot_id": "missing"})
        self.assertEqual(status, 404)

    def test_acceptance_endpoint(self):
        status, acc = self.request("GET", "/api/acceptance")
        self.assertEqual(status, 200)
        ids = [i["id"] for i in acc["items"]]
        self.assertEqual(sorted(ids), [f"T{n:02d}" for n in range(1, 27)])
        self.assertEqual(acc["total"], 26)
        self.assertEqual(acc["failed"], 0)
        self.assertGreaterEqual(acc["passed"], 24)
        self.assertTrue(all(i.get("detail") for i in acc["items"]))
        # The only partial item is an explicit, honest capability gap (register-level graph nodes).
        partial = [i for i in acc["items"] if i["status"] == "partial"]
        self.assertTrue(all(i["id"] == "T10" for i in partial))

    # ---------------- task/model flow ----------------
    def test_scripted_task_run_cache_and_dismiss(self):
        status, llm = self.request("POST", "/api/settings/llm", {"provider": "scripted", "max_requests": 20})
        self.assertEqual(status, 200)
        self.assertEqual(llm["provider"], "scripted")
        self.assertEqual(llm["available_providers"][:2], ["disabled", "scripted"])
        _, tasks = self.request("GET", "/api/tasks")
        task = next(t for t in tasks["tasks"] if t["kind"] == "M02" and t["target_id"] == F18)
        status, res = self.request("POST", f"/api/tasks/{task['id']}/run", {})
        self.assertEqual(status, 200)
        self.assertEqual(res["task"]["status"], "answered")
        self.assertEqual(res["annotations"][0]["display_name"], "health")
        self.assertEqual(res["annotations"][0]["status"], "active")
        self.assertEqual(res["budget"]["used"], 1)
        self.assertFalse(res["llm"]["cache_hit"])
        self.assertTrue(res["validation"]["accepted_suggestions"])
        rej = res["validation"]["rejected_items"]
        self.assertTrue(any("always_decrease" in json.dumps(r, ensure_ascii=False) or "每次" in json.dumps(r, ensure_ascii=False) for r in rej))
        self.assertTrue(res["validation"]["counterexamples"])
        # Second run is served from task cache, no budget increment.
        status, cached = self.request("POST", f"/api/tasks/{task['id']}/run", {})
        self.assertEqual(status, 200)
        self.assertTrue(cached["llm"]["cache_hit"])
        self.assertEqual(cached["llm"]["requests"], 0)
        self.assertEqual(cached["budget"]["used"], 1)
        # Batch runs the next pending tasks; inventory M02 abstains.
        status, batch = self.request("POST", "/api/tasks/run", {"max": 6})
        self.assertEqual(status, 200)
        states = {t["id"]: t["status"] for t in batch["tasks"]}
        inv = next(t for t in tasks["tasks"] if t["kind"] == "M02" and "InventoryState.field_18" in t["target_id"])
        self.assertEqual(states[inv["id"]], "abstained")
        self.assertGreater(batch["budget"]["used"], 1)
        # Dismiss one task, then running it is refused but static search still works.
        pending = next((t for t in batch["tasks"] if t["status"] == "pending"), None)
        if pending:
            status, dis = self.request("POST", f"/api/tasks/{pending['id']}/dismiss", {})
            self.assertEqual(status, 200)
            self.assertEqual(dis["task"]["status"], "dismissed")
            status, err = self.request("POST", f"/api/tasks/{pending['id']}/run", {})
            self.assertEqual(status, 409)
            self.assertEqual(err["error"]["code"], "task_dismissed")
        status, sr = self.request("GET", "/api/search", query={"q": "keep_effect"})
        self.assertEqual(status, 200)
        self.assertTrue(sr["results"])

    def test_disabled_provider_and_remote_guard(self):
        _, tasks = self.request("GET", "/api/tasks")
        pending = tasks["tasks"][0]
        status, err = self.request("POST", f"/api/tasks/{pending['id']}/run", {})
        self.assertEqual(status, 422)
        self.assertEqual(err["error"]["code"], "llm_disabled")
        _, llm = self.request("GET", "/api/settings/llm")
        self.assertEqual(llm["provider"], "disabled")
        self.assertEqual(llm["budget"]["used"], 0)
        status, err = self.request("POST", "/api/settings/llm", {"provider": "openai"})
        self.assertEqual(status, 422)
        self.assertIn(err["error"]["code"], ("llm_not_configured", "invalid_provider"))
        status, err = self.request("POST", "/api/settings/llm", {"provider": "nonsense"})
        self.assertEqual(status, 422)
        # Static search remains available while model is disabled.
        status, sr = self.request("GET", "/api/search", query={"q": "哪里会降低生命值"})
        self.assertEqual(status, 200)
        self.assertEqual(len(sr["results"]), 3)

    def test_budget_exhaustion_does_not_block_static(self):
        status, llm = self.request("POST", "/api/settings/llm", {"provider": "scripted", "max_requests": 1})
        self.assertEqual(status, 200)
        _, tasks = self.request("GET", "/api/tasks")
        t1 = tasks["tasks"][0]
        t2 = tasks["tasks"][1]
        status, res = self.request("POST", f"/api/tasks/{t1['id']}/run", {})
        self.assertEqual(status, 200)
        self.assertEqual(res["budget"]["remaining"], 0)
        status, err = self.request("POST", f"/api/tasks/{t2['id']}/run", {})
        self.assertEqual(status, 429)
        self.assertEqual(err["error"]["code"], "budget_exhausted")
        status, sr = self.request("GET", "/api/search", query={"q": "apply"})
        self.assertEqual(status, 200)
        self.assertTrue(sr["results"])
        # Raising the budget unblocks.
        status, _ = self.request("POST", "/api/settings/llm", {"provider": "scripted", "max_requests": 5})
        self.assertEqual(status, 200)
        status, res2 = self.request("POST", f"/api/tasks/{t2['id']}/run", {})
        self.assertEqual(status, 200)

    def test_tasks_plan_is_idempotent(self):
        status, res = self.request("POST", "/api/tasks/plan", {"mode": "health"})
        self.assertEqual(status, 200)
        self.assertEqual(res["created"], 0)
        self.assertEqual(len(res["tasks"]), 7)
        status, bad = self.request("POST", "/api/tasks/plan", {"mode": "bad"})
        self.assertEqual(status, 422)

    # ---------------- annotations & propagation ----------------
    def test_annotation_create_conflict_revoke(self):
        write_op = next(o for o in self.app.store.get_snapshot_raw()["operations"]
                        if o.get("field_entity") == F18 and o["kind"] == "write")
        status, res = self.request("POST", "/api/annotations", {
            "target_id": F18, "display_name": "health", "display_name_zh": "生命值",
            "aliases": ["生命值", "血量"], "scope": {"type": "PlayerState"},
            "note": "依据 read_health_bar 的独立线索", "evidence_refs": [write_op["id"]],
        })
        self.assertEqual(status, 200)
        ann = res["annotation"]
        self.assertEqual((ann["display_name"], ann["source"], ann["confirmed"], ann["status"]), ("health", "user", True, "active"))
        self.assertEqual(res["effective_labels"]["entities"][F18]["display_name"], "health")
        labeled = res["effective_labels"]["operations"]
        self.assertEqual(labeled[write_op["id"]]["field_label"], "候选 health")
        # Candidate naming makes the health query specific.
        status, sr = self.request("GET", "/api/search", query={"q": "哪里会降低生命值"})
        self.assertEqual(len(sr["results"]), 1)
        self.assertEqual(sr["results"][0]["title"], "update_health")
        self.assertIn("候选", sr["results"][0]["behavior"])
        # A different name on the same target is refused unless conflict is explicit.
        status, err = self.request("POST", "/api/annotations", {"target_id": F18, "display_name": "vitality"})
        self.assertEqual(status, 409)
        self.assertEqual(err["error"]["code"], "candidate_conflict")
        self.assertEqual(err["error"]["details"]["existing"][0]["display_name"], "health")
        status, conflict = self.request("POST", "/api/annotations", {
            "target_id": F18, "display_name": "vitality", "allow_conflict": True})
        self.assertEqual(status, 200)
        self.assertEqual(conflict["annotation"]["status"], "conflict")
        _, b = self.request("GET", "/api/bootstrap")
        ent = b["snapshot"]["effective_labels"]["entities"][F18]
        self.assertTrue(ent["has_conflict"])
        self.assertIsNone(ent["display_name"])
        self.assertEqual(set(ent["annotation_ids"]), {ann["id"], conflict["annotation"]["id"]})
        # Revoke conflicting candidate => original health propagates again.
        status, rv = self.request("POST", f"/api/annotations/{conflict['annotation']['id']}/revoke", {})
        self.assertEqual(status, 200)
        self.assertIn(F18, rv.get("affected_entities", []))
        self.assertEqual(rv["effective_labels"]["entities"][F18]["display_name"], "health")
        _ = [o for o in res["effective_labels"]["operations"].values()]
        # Revoke health => propagation disappears, mathematical strict-decrease remains.
        status, rv2 = self.request("POST", f"/api/annotations/{ann['id']}/revoke", {})
        self.assertEqual(status, 200)
        self.assertNotIn(F18, rv2["effective_labels"]["entities"])
        self.assertFalse([lab for lab in rv2["effective_labels"]["operations"].values()
                          if lab.get("field_label") or lab.get("role_labels")])
        _, sr2 = self.request("GET", "/api/search", query={"q": "哪里会降低生命值"})
        self.assertEqual(len(sr2["results"]), 3)
        _, b2 = self.request("GET", "/api/bootstrap")
        strict = [c for c in b2["snapshot"]["claims"] if c["predicate"] == "strict_decrease"]
        self.assertEqual(len(strict), 3)
        # invalid inputs
        status, err = self.request("POST", "/api/annotations", {"target_id": F18, "display_name": "x", "evidence_refs": ["E999"]})
        self.assertEqual(status, 422)
        self.assertEqual(err["error"]["code"], "invalid_evidence_ref")
        status, err = self.request("POST", "/api/annotations", {"target_id": "field:nope", "display_name": "x"})
        self.assertEqual(status, 404)
        status, err = self.request("POST", "/api/annotations", {"target_id": F24, "display_name": ""})
        self.assertEqual(status, 422)

    def test_annotation_confirm_is_display_preference(self):
        status, res = self.request("POST", "/api/annotations", {"target_id": F24, "display_name": "shield", "display_name_zh": "护盾"})
        self.assertEqual(status, 200)
        aid = res["annotation"]["id"]
        self.assertTrue(res["annotation"]["confirmed"])  # user-created preference
        status, c = self.request("POST", f"/api/annotations/{aid}/confirm", {})
        self.assertEqual(status, 200)
        self.assertTrue(c["annotation"]["confirmed"])
        self.assertTrue(any("人工确认" in ev.get("label", "") for ev in c["annotation"]["evidence"]))
        # A user confirmation is not a mathematical proof claim.
        _, b = self.request("GET", "/api/bootstrap")
        math_claims = [cl for cl in b["snapshot"]["claims"] if cl["subject"] == F24]
        self.assertTrue(all(cl["basis"] != "annotation" for cl in math_claims))

    # ---------------- versions & observations ----------------
    def test_rebuild_rollback_and_history(self):
        status, created = self.request("POST", "/api/annotations", {"target_id": F18, "display_name": "health"})
        self.assertEqual(status, 200)
        aid = created["annotation"]["id"]
        _, b1 = self.request("GET", "/api/bootstrap")
        sid1 = b1["snapshot"]["id"]
        status, rb = self.request("POST", "/api/rebuild", {"mode": "incremental", "label": "测试增量"})
        self.assertEqual(status, 200)
        sid2 = rb["snapshot_id"]
        self.assertNotEqual(sid1, sid2)
        self.assertGreater(rb["snapshot"]["rebuild"]["reused_functions"], 0)
        self.assertEqual(rb["snapshot"]["effective_labels"]["entities"][F18]["display_name"], "health")
        self.assertEqual(len(self.app.store.list_snapshot_summaries()), 2)
        # Revoke at seq 2; seq 2 loses the label, seq 1 (historical) still shows it.
        status, _ = self.request("POST", f"/api/annotations/{aid}/revoke", {})
        self.assertEqual(status, 200)
        _, b2 = self.request("GET", "/api/bootstrap")
        self.assertNotIn(F18, b2["snapshot"]["effective_labels"]["entities"])
        _, old = self.request("GET", "/api/bootstrap", query={"snapshot_id": sid1})
        self.assertEqual(old["snapshot"]["effective_labels"]["entities"][F18]["display_name"], "health")
        # Roll back to seq 1.
        status, act = self.request("POST", f"/api/snapshots/{sid1}/activate", {})
        self.assertEqual(status, 200)
        self.assertEqual(act["current_snapshot_id"], sid1)
        _, b3 = self.request("GET", "/api/bootstrap")
        self.assertEqual(b3["snapshot"]["id"], sid1)
        self.assertEqual(b3["snapshot"]["effective_labels"]["entities"][F18]["display_name"], "health")
        self.assertEqual({s["is_current"] for s in b3["snapshots"] if s["id"] == sid1}, {True})
        # Reactivate seq 2 and run a full rebuild (all functions recomputed).
        status, _ = self.request("POST", f"/api/snapshots/{sid2}/activate", {})
        self.assertEqual(status, 200)
        status, rb3 = self.request("POST", "/api/rebuild", {"mode": "full"})
        self.assertEqual(status, 200)
        self.assertEqual(rb3["snapshot"]["rebuild"]["mode"], "full")
        self.assertEqual(rb3["snapshot"]["rebuild"]["reused_functions"], 0)
        self.assertEqual(rb3["snapshot"]["rebuild"]["analyzed_functions"], 72)  # +1 ownership shared-component fixture (request)
        self.assertEqual(rb3["snapshot"]["seq"], 3)
        status, err = self.request("POST", "/api/snapshots/nope/activate", {})
        self.assertEqual(status, 404)

    def test_observations_create_delete(self):
        status, res = self.request("POST", "/api/observations", {
            "build_id": "arm64-o2", "entry": "same_result", "inputs": {"flag": False, "x": 9},
            "events": [{"kind": "transfer", "address": 96, "address_hex": "0x60", "target": "sum"}],
            "note": "这次观察仅说明本次输入",
        })
        self.assertEqual(status, 200)
        oid = res["observation"]["id"]
        _, listing = self.request("GET", "/api/observations")
        self.assertTrue(any(o["id"] == oid for o in listing["observations"]))
        # Static possible targets are unchanged by one observed run.
        status, g = self.request("GET", "/api/graph", query={
            "focus": "asm:arm64-o2:same_result", "entry": "same_result", "depth": 2})
        self.assertEqual(status, 200)
        self.assertTrue(any(e["type"] == "TRANSFERS_TO" for e in g["edges"]))
        status, err = self.request("POST", "/api/observations", {"build_id": "nope", "entry": "same_result"})
        self.assertEqual(status, 422)
        status, d = self.request("DELETE", f"/api/observations/{oid}")
        self.assertEqual(status, 200)
        self.assertEqual(d["deleted"], oid)
        status, _ = self.request("DELETE", f"/api/observations/{oid}")
        self.assertEqual(status, 404)

    def test_errors_and_static_fallback(self):
        status, err = self.request("GET", "/api/unknown")
        self.assertEqual(status, 404)
        self.assertEqual(err["error"]["code"], "not_found")
        # malformed body
        req = urllib.request.Request(self.base + "/api/annotations", data=b"{not json",
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            urllib.request.urlopen(req, timeout=5)
            self.fail("expected 400")
        except urllib.error.HTTPError as e:
            self.assertEqual(e.code, 400)
            payload = json.loads(e.read().decode())
            self.assertEqual(payload["error"]["code"], "invalid_json")
        # Static frontend: if built, / and SPA fallback return HTML; otherwise 503 with instructions.
        try:
            with urllib.request.urlopen(self.base + "/", timeout=5) as resp:
                ctype = resp.headers.get("Content-Type", "")
                html = resp.read().decode("utf-8")
                if "CodeAtlas" in html and "前端构建产物尚未" not in html:
                    self.assertIn("text/html", ctype)
                    self.assertIn("<div id=", html)
                else:
                    self.assertIn("前端构建产物尚未", html)
        except urllib.error.HTTPError as e:
            self.assertEqual(e.code, 503)


if __name__ == "__main__":
    unittest.main()
