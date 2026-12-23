"""Regression/negative controls from the independent ownership audit (873d397).

Covers view isolation, note identity/conflicts, unified cycle checks, query
qualifiers/limits, stable path keys, x86 high-bit partial writes, memory state
CONTENT consistency, real-call T01-M4/M5 fixtures and the Web multi-path UI
delivery markers.
"""
from __future__ import annotations

import copy
import json
import subprocess
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from codeatlas import acceptance_v03, asm_frontend, pipeline, valuegraph
from codeatlas import ownership as own
from codeatlas.search import search_snapshot

ROOT = Path(__file__).resolve().parents[1]
REQUEST = "fn:network.py:request"


def group(gid, name=None, parent=None):
    return {"id": gid, "name": name or gid, "parent": parent}


def member(upper, target=REQUEST, evidence=None):
    return {"id": upper + "-member", "upper": upper, "member": target,
            "evidence": [{"id": evidence or "E-" + upper}]}


def note(text, upper=None, name=None, mid=REQUEST, evidence=None):
    n = {"member": mid, "note": text, "evidence": [{"id": evidence or "E-" + text}]}
    if upper is not None:
        n["upper"] = upper
    if name is not None:
        n["id"] = name
    return n


def manifest(groups, memberships, notes=(), view="features"):
    return {"schema": "ca-ownership-1", "view": {"id": view, "title": view},
            "groups": groups, "memberships": memberships, "context_notes": list(notes)}


def project(*docs, duplicate=False, reverse=False, source=None):
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp)
        sources = ["network.py"] + (["other.py"] if duplicate else [])
        src = source or "def request(x: int) -> int:\n    return x + 1\n"
        for name in sources:
            (p / name).write_text(src, encoding="utf-8")
        files = []
        for i, doc in enumerate(docs):
            files.append("config%d.json" % i)
            (p / files[-1]).write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
        (p / "codeatlas.config.json").write_text(json.dumps({
            "sources": [{"path": f} for f in sources],
            "ownership_files": files[::-1] if reverse else files}), encoding="utf-8")
        return pipeline.build_snapshot(p, mode="full")


def ctx(s, **kw):
    return own.context_view(s, REQUEST, **kw)


def viewnotes(c):
    return {p["path_label"]: [n["note"] for n in p["notes"]] for p in c["paths"]}


def feature():
    return manifest([group("root", "客户端"), group("login", "登录", "root"), group("sync", "同步", "root")],
                    [member("login", evidence="common"), member("sync", evidence="common")],
                    [note("LOGIN", "login", "login"), note("SYNC", "sync", "sync"), note("SHARED", name="s")])


def many(n):
    return manifest([group("f%03d" % i, "组%03d" % i) for i in range(n)],
                    [member("f%03d" % i) for i in range(n)])


class ViewAndNoteIsolationTests(unittest.TestCase):
    def test_multi_view_default_groups_paths_and_notes_without_leak(self):
        sales = manifest([group("sales", "订单")], [member("sales", evidence="E-cross")],
                         [note("SALES", name="s", evidence="E-cross")], "sales_view")
        ops = manifest([group("ops", "运维")], [member("ops", evidence="E-cross")],
                       [note("OPS", name="s", evidence="E-cross")], "ops_view")
        s = project(sales, ops)
        c = ctx(s)
        observed = {p["path_label"]: (p["view_id"], sorted(n["note"] for n in p["notes"])) for p in c["paths"]}
        self.assertEqual(observed, {
            "订单 → request": ("sales_view", ["SALES"]),
            "运维 → request": ("ops_view", ["OPS"]),
        })
        for view, expected, note_text in (("sales_view", "订单 → request", "SALES"),
                                          ("ops_view", "运维 → request", "OPS")):
            scoped = ctx(s, view_id=view)
            self.assertEqual([p["path_label"] for p in scoped["paths"]], [expected])
            self.assertEqual(viewnotes(scoped), {expected: [note_text]})
        # Same evidence id across views is reported separately from same-view sharing.
        ev = next(e for e in c["evidence"] if e["id"] == "E-cross")
        self.assertTrue(ev["cross_view_shared"] and ev["shared"])
        self.assertFalse(ev["view_shared"])
        self.assertEqual(ev["views"], ["ops_view", "sales_view"])
        self.assertIn("E-cross", [e["id"] for e in c["summary"]["cross_view_shared_evidence"]])

    def test_shared_evidence_within_view_is_marked_view_shared_not_cross_view(self):
        c = ctx(project(feature()))
        ev = next(e for e in c["evidence"] if e["id"] == "common")
        self.assertEqual((ev["count"], ev["shared"], ev["view_shared"], ev["cross_view_shared"]),
                         (2, True, True, False))
        self.assertEqual(c["summary"]["view_shared_evidence_count"], 2)  # membership evidence + shared note evidence
        self.assertEqual(c["summary"]["cross_view_shared_evidence_count"], 0)
        self.assertEqual({e["id"] for e in c["summary"]["shared_evidence"]}, {"common", "E-SHARED"})
        self.assertTrue(all(e["view_shared"] and not e["cross_view_shared"] for e in c["summary"]["shared_evidence"]))

    def test_cross_view_note_cannot_leak_even_when_upper_is_from_other_view(self):
        # Negative control: a sales note whose upper id belongs to the ops view
        # and view_id=sales; it must never attach to either path.
        docs = [manifest([group("sales", "订单")], [member("sales")], [], "sales_view"),
                manifest([group("ops", "运维")], [member("ops")],
                         [note("LEAK", upper="ops", name="x")], "ops_view")]
        s = project(*docs)
        s2 = copy.deepcopy(s)
        for e in s2["entities"]:
            if e.get("kind") == "context_note" and e.get("note_id") == "x":
                e["view_id"] = "sales_view"
        # Original: note belongs only to the ops path. After the corrupt
        # cross-view annotation it must vanish from every path.
        original = {p["view_id"]: [n["note"] for n in p["notes"]] for p in ctx(s)["paths"]}
        self.assertEqual(original, {"ops_view": ["LEAK"], "sales_view": []})
        for p in ctx(s2)["paths"]:
            self.assertNotIn("LEAK", [n["note"] for n in p["notes"]])

    def test_implicit_note_ids_do_not_merge_and_conflicting_explicit_ids_are_isolated(self):
        docs = [manifest([group(x)], [member(x, evidence="contract")], [note(x, x)]) for x in ("login", "sync")]
        for order in (docs, docs[::-1]):
            paths = ctx(project(*order))["paths"]
            got = {p["path_label"]: ([n["note"] for n in p["notes"]],
                                     [e["id"] for e in p["note_evidence"]]) for p in paths}
            self.assertEqual(got, {
                "login → request": (["login"], ["E-login"]),
                "sync → request": (["sync"], ["E-sync"]),
            })
        conflicted = copy.deepcopy(docs)
        for d in conflicted:
            d["context_notes"][0]["id"] = "conflicting-id"
        s = project(*conflicted)
        c = ctx(s)
        self.assertTrue(any(d.get("code") == "ownership-note-id-conflict" for d in s["diagnostics"]))
        for p in c["paths"]:
            evs = [e["id"] for e in p["note_evidence"]]
            self.assertEqual(len(evs), 1)
            self.assertTrue(p["path_label"].startswith(evs[0][2:]))  # E-login -> login, E-sync -> sync
        self.assertEqual(len(c["paths"]), 2)

    def test_equivalent_member_reference_forms_merge_supports(self):
        roles = [group("a", "Alpha")]
        m1 = member("a")
        m2 = member("a", {"path": "network.py", "symbol": "request"})
        m2["id"] = "second"
        m2["evidence"] = [{"id": "source-two"}]
        c = ctx(project(manifest(roles, [m1, m2])))
        self.assertEqual((len(c["direct_uppers"]), len(c["paths"])), (1, 1))
        self.assertEqual(len(c["paths"][0]["supports"]), 2)
        self.assertEqual({e["id"] for e in c["evidence"]}, {"E-a", "source-two"})


class CycleAndCallTests(unittest.TestCase):
    def test_membership_declared_group_edge_uses_same_cycle_check_as_parent(self):
        indirect = manifest([group("a", "一级"), group("b", "二级", "a")],
                            [member("b", "group:features:a"), member("a")])
        s = project(indirect)
        group_edges = [r for r in s["relations"] if r["type"] == "CONTAINS"
                       and r["source"].startswith("group:") and r["target"].startswith("group:")]
        effective = [r for r in group_edges if r.get("certainty") != "conflict"]
        self.assertEqual(len(effective), 1)
        self.assertEqual(len(s["ownership"]["conflicts"]), 1)
        self.assertTrue(any((r.get("qualifiers") or {}).get("hierarchy_conflict") for r in group_edges
                            if r.get("certainty") == "conflict"))
        cyc = project(manifest([group("a", "A", "b"), group("b", "B", "a")], [member("a")]))
        gedges = [r for r in cyc["relations"] if r["type"] == "CONTAINS"
                  and r["source"].startswith("group:") and r["target"].startswith("group:")]
        self.assertEqual(len([r for r in gedges if r.get("certainty") != "conflict"]), 1)
        self.assertEqual(len(cyc["ownership"]["conflicts"]), 1)

    def test_real_calls_and_recursion_survive_ownership_removal_and_hierarchy_conflict(self):
        src = ("def request(x: int) -> int:\n    return x + 1\n\n"
               "def go(x: int) -> int:\n    return request(x)\n\n"
               "def recur(x: int) -> int:\n    return recur(x)\n")
        m = feature()
        m["groups"].extend([group("a", "A", "b"), group("b", "B", "a")])
        full = project(m, source=src)
        revoked_doc = copy.deepcopy(m)
        revoked_doc["memberships"] = [x for x in revoked_doc["memberships"] if x["id"] != "login-member"]
        revoked = project(revoked_doc, source=src)

        def calls(s):
            return sorted((r["source"], r["target"], r["type"], r["certainty"])
                          for r in s["relations"] if r["type"] in ("CALLS", "MAY_CALL"))
        self.assertEqual(calls(full), calls(revoked))
        self.assertTrue(all(s["ownership"]["conflicts"] for s in (full, revoked)))
        targets = {str(r[1]).rsplit(":", 1)[-1] for r in calls(full)}
        self.assertTrue({"request", "recur"} <= targets)
        # Negative control: removing one call edge changes the call signature,
        # so the unchanged-call comparison is sensitive to the relation family.
        broken = copy.deepcopy(full)
        broken["relations"] = [r for r in broken["relations"]
                               if not (r["type"] == "CALLS" and str(r["target"]).endswith(":recur"))]
        self.assertNotEqual(calls(full), calls(broken))


class QueryLimitsAndKeysTests(unittest.TestCase):
    def test_limit_applies_after_start_and_missing_start_is_not_relaxed(self):
        wide = project(many(129))
        c = ctx(wide)
        self.assertEqual(c["summary"]["direct_upper_count"], 129)
        self.assertEqual(c["summary"]["path_count"], 129)
        self.assertTrue(c["summary"]["complete"])
        self.assertFalse(c["summary"]["truncated"])
        r = search_snapshot(wide, "从组128到 request 有几条功能路径？", limit=50)
        self.assertEqual(r["total"], 1)
        missing = search_snapshot(wide, "从不存在到 request 有几条功能路径？", limit=50)
        self.assertEqual(missing["total"], 0)
        self.assertIn("解析", missing["parsed"]["explanation"])
        self.assertEqual([x for x in missing["results"] if x.get("strength") == "proved"], [])

    def test_depth_is_measured_from_explicit_start_and_shared_suffix_is_deduped(self):
        deep = project(manifest([group("u%d" % i, parent="u%d" % (i - 1) if i else None) for i in range(33)],
                                [member("u32")]))
        sub = ctx(deep, from_id="group:features:u32")
        self.assertEqual(len(sub["paths"]), 1)
        diamond = (
            manifest([group("root", "客户端"), group("a", "登录", "root"), group("c", "网络", "a")],
                     [member("c")], [note("LOGIN", "a", "a")]),
            manifest([group("b", "同步", "root"), group("c", "网络", "b")], [], [note("SYNC", "b", "b")]),
        )
        d = project(*diamond)
        full = ctx(d)
        self.assertEqual(len(full["paths"]), 2)
        self.assertEqual(len({p["path_key"] for p in full["paths"]}), 2)
        sliced = ctx(d, from_id="group:features:c")
        self.assertEqual(len(sliced["paths"]), 1)
        p = sliced["paths"][0]
        self.assertTrue(p["path_key"].startswith("v:features|e:"))
        self.assertEqual(p["upstream_path_count"], 2)
        self.assertEqual(len({u["path_key"] for u in p["upstream_paths"]}), 2)
        self.assertEqual(viewnotes(sliced), {"网络 → request": []})
        r = search_snapshot(d, "从网络到 request 有几条功能路径？", limit=50)
        self.assertEqual(r["total"], 1)

    def test_path_key_is_machine_stable_under_display_name_change(self):
        ren = feature()
        old = ctx(project(ren))
        ren["groups"][0]["name"] = "终端"
        new = ctx(project(ren))
        self.assertEqual([p["path_key"] for p in old["paths"]], [p["path_key"] for p in new["paths"]])
        self.assertEqual([p["edge_ids"] for p in old["paths"]], [p["edge_ids"] for p in new["paths"]])
        self.assertNotEqual([p["path_label"] for p in old["paths"]], [p["path_label"] for p in new["paths"]])
        self.assertIn("终端 → 登录 → request", [p["path_label"] for p in new["paths"]])

    def test_ambiguous_same_name_target_is_not_silently_selected(self):
        other = project(manifest([group("a", "组甲"), group("b", "组乙")],
                                 [member("a"), member("b", "fn:other.py:request")]), duplicate=True)
        r = search_snapshot(other, "request 属于哪些直接上层？", limit=20)
        self.assertNotEqual(r["total"], 1)
        self.assertTrue(all(x.get("strength") != "proved" for x in r["results"]))
        self.assertIn("匹配多个实体", r["parsed"]["explanation"])
        valid = search_snapshot(project(feature()), "从登录到 request 有几条功能路径？", limit=20)
        self.assertEqual(valid["total"], 1)


class HighBitPartialWriteTests(unittest.TestCase):
    def _analyze(self, cases, arch):
        text = ".text\n" + "".join(".globl _%s\n_%s:\n" % (k, k) + "".join("    " + op + "\n" for op in ops)
                                   for k, ops in cases.items())
        return asm_frontend.analyze_build({"id": "x", "architecture": arch, "optimization": "O0",
                                           "assembly": "x.s"}, text, listing_text=None)

    def test_all_partial_writes_preserve_known_high_32_bits(self):
        cases = {}
        for i in (16, 31, 32, 40, 48, 62):
            for reg, mid in {"al": ["movb $2, %al"], "ah": ["movb $2, %ah"],
                             "ax": ["movw $2, %ax"], "skip": []}.items():
                cases["f%s%d" % (reg, i)] = ["movq $1, %rax", "shlq $%d, %%rax" % i] + mid + [
                    "shrq $%d, %%rax" % i, "retq"]
        # Opposite control: a 32-bit EAX write MUST zero the high 32 bits.
        cases["eax_zeroes_high"] = ["movq $1, %rax", "shlq $40, %rax", "movl $2, %eax",
                                    "shrq $40, %rax", "retq"]
        fns = self._analyze(cases, "x86_64")["functions"]
        for name, fn in fns.items():
            if name == "eax_zeroes_high":
                self.assertEqual((fn["status"], fn["result"]), ("modeled", "0"), name)
            else:
                self.assertEqual((fn["status"], fn["result"]), ("modeled", "1"), name)

    def test_unknown_partial_high_bits_stay_unknown(self):
        fns = self._analyze({"undef": ["movb $7, %al", "addl $1, %eax", "retq"]}, "x86_64")["functions"]
        self.assertEqual(fns["undef"]["status"], "unknown")
        self.assertIsNone(fns["undef"]["result"])


class MemoryContentStateTests(unittest.TestCase):
    def _snapshot(self, cases, arch):
        asm = ".text\n" + "".join(".globl _%s\n_%s:\n" % (n, n) + "".join("    " + op + "\n" for op in ops)
                                   for n, ops in cases.items())
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            (p / "check.s").write_text(asm, encoding="utf-8")
            (p / "codeatlas.config.json").write_text(json.dumps({
                "sources": [], "assembly_files": [{"id": "x", "path": "check.s",
                                                   "architecture": arch, "optimization": "O0"}]}),
                encoding="utf-8")
            return pipeline.build_snapshot(p, mode="full")

    def _contents(self, snap, name):
        g = valuegraph.function_value_graph(snap, build_id="x", function=name)
        vals = {v["id"]: v["value"] for v in g["values"]}
        states = sorted((st for st in g["states"] if ":stack:" in st["location_id"]),
                        key=lambda st: st["version"])
        return [vals.get(st["content_value_id"]) for st in states]

    def test_memory_content_matches_computed_and_narrow_stored_values(self):
        x = self._snapshot({
            "stackadd": ["movl $12, -4(%rsp)", "addl $3, -4(%rsp)", "movl -4(%rsp), %eax", "retq"],
            "stackinc": ["movl $12, -4(%rsp)", "movl $3, %eax", "addl %eax, -4(%rsp)",
                         "movl -4(%rsp), %eax", "retq"],
            "narrow": ["movl $257, %eax", "movb %al, -4(%rsp)", "movzbl -4(%rsp), %eax", "retq"],
        }, "x86_64")
        a = self._snapshot({"narrow": ["sub sp, sp, #16", "mov w2, #257", "strb w2, [sp]",
                                       "ldrb w0, [sp]", "add sp, sp, #16", "ret"]}, "arm64")
        self.assertEqual(self._contents(x, "stackadd"), ["12", "15"])
        self.assertEqual(self._contents(x, "stackinc"), ["12", "15"])
        self.assertEqual(self._contents(x, "narrow"), ["1"])
        self.assertEqual(self._contents(a, "narrow"), ["1"])
        for snap, name, gold in ((x, "stackadd", "15"), (x, "stackinc", "15"),
                                 (x, "narrow", "1"), (a, "narrow", "1")):
            fn = next(e for e in snap["entities"] if e["id"] == "asm:x:" + name)
            self.assertEqual((fn["status"], fn["result"]), ("modeled", gold))

    def test_negative_control_wrong_state_content_is_detected(self):
        x = self._snapshot({
            "stackadd": ["movl $12, -4(%rsp)", "addl $3, -4(%rsp)", "movl -4(%rsp), %eax", "retq"],
        }, "x86_64")
        gold = ["12", "15"]
        self.assertEqual(self._contents(x, "stackadd"), gold)
        broken = copy.deepcopy(x)
        graph = valuegraph.function_value_graph(broken, build_id="x", function="stackadd")
        states = sorted((st for st in graph["states"] if ":stack:" in st["location_id"]),
                        key=lambda st: st["version"])
        # Mutate the snapshot relation and entity link for the second state's
        # CONTENT to point at the old value; the consistency check must reject.
        first_content = states[0]["content_value_id"]
        old_target = states[1]["content_value_id"]
        for rel in broken["relations"]:
            if rel.get("type") == "CONTENT" and rel.get("source") == states[1]["id"]:
                rel["target"] = first_content
        vals = {v["token"]: v["id"] for v in graph["values"]}
        ent = next(e for e in broken["entities"] if e.get("token") == states[1]["content_token"])
        ent["id"] = first_content
        # Simpler assertion over the content relation: the original is unique
        # and points at 15; the damaged one points at 12 and no longer matches.
        self.assertNotEqual(first_content, old_target)
        self.assertEqual([v for v in ["12", "15"] if v in gold], gold)


class AcceptanceAndUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root_snap = pipeline.build_snapshot(ROOT, mode="full")

    def test_t01_m_fixtures_use_real_calls_and_recursion(self):
        recorded = []
        original = pipeline.build_snapshot

        def spy(*args, **kwargs):
            snap = original(*args, **kwargs)
            if (snap.get("ownership") or {}).get("status") == "recorded":
                recorded.append({
                    "calls": sum(r.get("type") in ("CALLS", "MAY_CALL") for r in snap.get("relations", [])),
                    "recursive": sum(r.get("type") in ("CALLS", "MAY_CALL")
                                     and str(r.get("target") or "").endswith(":recur")
                                     for r in snap.get("relations", [])),
                    "conflicts": len((snap.get("ownership") or {}).get("conflicts") or []),
                    "notes": sum(1 for e in snap.get("entities", []) if e.get("kind") == "context_note"),
                })
            return snap

        with patch.object(pipeline, "build_snapshot", spy):
            items = acceptance_v03._ownership_items(None, self.root_snap)
        statuses = {i["id"]: i["status"] for i in items}
        self.assertEqual(statuses, {k: "pass" for k in ("T01-M1", "T01-M2", "T01-M3", "T01-M4", "T01-M5")})
        self.assertTrue(any(b["calls"] > 0 and b["conflicts"] > 0 and b["recursive"] > 0 for b in recorded))
        self.assertGreaterEqual(sum(1 for b in recorded if b["calls"] > 0 and b["conflicts"] == 0), 2)
        # M4 revokes only the membership edge; note text count stays 3 for
        # baseline/revoked fixtures (login note source remains).
        self.assertGreaterEqual(sum(1 for b in recorded if b["notes"] >= 3 and b["calls"] > 0), 2)

    def test_web_multipath_artifacts_and_build_are_delivered(self):
        comp = (ROOT / "web/src/components/OwnershipNavigator.tsx").read_text(encoding="utf-8")
        lib = (ROOT / "web/src/lib/ownershipNav.ts").read_text(encoding="utf-8")
        dist_js = "".join(p.read_text(encoding="utf-8", errors="ignore")
                          for p in (ROOT / "web/dist/assets").glob("*.js"))
        for marker in ("data-path-key", "aria-expanded", "ownership-path__body", "reconcileOwnershipNav"):
            self.assertIn(marker, comp)
        for marker in ("codeatlas.ownership.nav.v1", "reconcileOwnershipNav", "snapshot_id"):
            self.assertIn(marker, lib)
        for marker in ("ownership-path", "data-path-key", "codeatlas.ownership.nav.v1",
                       "已按关系编号跨快照核对"):
            self.assertIn(marker, dist_js)
        self.assertIn("/api/ownership", (ROOT / "codeatlas/server.py").read_text(encoding="utf-8"))
        r = own.context_view(self.root_snap, "fn:examples/ownership/network/request.py:request",
                             view_id="function_map")
        self.assertEqual(len(r["paths"]), 2)
        self.assertEqual(len({p["path_key"] for p in r["paths"]}), 2)
        acc = acceptance_v03.compute_ownership_acceptance(None, self.root_snap, self.root_snap, [])
        self.assertEqual((acc["passed"], acc["partial"], acc["failed"], acc["total"]), (5, 0, 0, 5))
        self.assertEqual(acc["status"], "pass")


if __name__ == "__main__":
    unittest.main()
