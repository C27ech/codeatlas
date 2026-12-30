"""R1 review: shared flow-fact evidence and JS/C# reachability (ca-flow-1).

These tests freeze the reviewer's counterexamples before the implementation:
shared evidence must resolve values only from frontend flow facts, exclude
mutually exclusive branches, order same-line writes by offset, keep old-value
captures at the assignment point, isolate block scopes, ignore comments and
strings, and report explicit gaps for unknown/escaped/captured values.
"""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
import zlib
from pathlib import Path

from codeatlas.frontends import parse_source
from codeatlas.store import Store


def workspace(files):
    td = tempfile.TemporaryDirectory(prefix="backend-r1-")
    root = Path(td.name) / "src"
    root.mkdir()
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf8")
    return td, root


def publish(root, files, *, allow_partial=False):
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf8")
    store = Store(root / "data" / "db.sqlite3", root)
    store.publish_workspace(allow_partial=allow_partial)
    return Store(root / "data" / "db.sqlite3", root, read_only=True)


def trace_ops(ro, target, *, limit=100):
    return ro.query_indexed("trace", target, limit=limit, evidence=True)["rows"][0]["operations"]


def write_at(ops, line):
    found = [o for o in ops if o["kind"] == "write" and o["line"] == line]
    if not found:
        raise AssertionError("no write on line %s in %s" % (
            line, [(o["kind"], o["line"], o.get("label")) for o in ops]))
    return found[-1]


def write_op_id(ops, line, text=None):
    matches = [o for o in ops if o["kind"] == "write" and o["line"] == line
               and (text is None or o["evidence"]["target"]["text"] == text)]
    if len(matches) != 1:
        raise AssertionError("write op not unique: %s" % (
            [(o["id"], o["line"], o["evidence"]["target"]["text"]) for o in matches],))
    return matches[0]["id"]


BAY = """class Bay {
  count=0;
  seen=0;
  revise(n,flag) {
    if (flag) {
      this.seen=38;
    } else {
      this.count=this.seen;
    }
    n=84;
    this.count=n;
    let total=12; total=83;
    this.count=total;
    let quota;
    // quota=73;
    this.count=quota;
    let next=n;
    { let next=57; }
    this.count=next;
  }
}
"""


class FlowFactTests(unittest.TestCase):
    def test_js_flow_facts_schema_scopes_offsets_and_sites(self):
        src = '''function schema(n, flag) {
  // quota=73;
  let total = 12;
  total = 83;
  let text = "qty=99;";
  { let total = 5; }
  this.y = helper(n, 7);
  if (flag) { this.x = total; }
}
'''
        program = parse_source(src, "schema.js")
        flows = program.extra.get("flows") or {}
        self.assertIn("schema", flows)
        flow = flows["schema"]
        self.assertEqual(flow["version"], "ca-flow-1")
        self.assertEqual(flow["language"], "javascript")
        self.assertEqual(flow["function"], "schema")
        for key in ("params", "bindings", "events", "sites"):
            self.assertIn(key, flow)
        self.assertEqual([p["name"] for p in flow["params"]], ["n", "flag"])
        by_id = {b["id"]: b for b in flow["bindings"]}
        for p in flow["params"]:
            self.assertIn(p["binding"], by_id)
            self.assertEqual(by_id[p["binding"]]["kind"], "param")
        offsets = [e["offset"] for e in flow["events"]]
        self.assertEqual(offsets, sorted(offsets))
        self.assertTrue(len(offsets) == len(set(offsets)) or
                        all(e["kind"] == "capture" for e in flow["events"]
                            if offsets.count(e["offset"]) > 1))
        # Local declarations and assignments are events with source order and
        # explicit flags; strings/comments never become events or bindings.
        names = {b["name"] for b in flow["bindings"]}
        self.assertNotIn("quota", names)
        total_bindings = [b for b in flow["bindings"] if b["name"] == "total"]
        self.assertEqual(len(total_bindings), 2)
        self.assertNotEqual(total_bindings[0]["id"], total_bindings[1]["id"])
        self.assertNotEqual(total_bindings[0]["scope"], total_bindings[1]["scope"])
        total_events = [e for e in flow["events"] if e["name"] == "total"]
        self.assertEqual([e["kind"] for e in total_events], ["init", "assign", "init"])
        self.assertEqual(len({e["binding"] for e in total_events}), 2)
        outer = total_bindings[0]["id"]
        self.assertEqual(total_events[0]["binding"], outer)
        self.assertEqual(total_events[1]["binding"], outer)
        self.assertNotEqual(total_events[2]["binding"], outer)
        self.assertEqual(total_events[0]["rhs_text"], "12")
        self.assertEqual(total_events[1]["rhs_text"], "83")
        self.assertEqual(total_events[2]["rhs_text"], "5")
        for event in flow["events"]:
            for key in ("id", "binding", "name", "kind", "line", "col", "offset",
                        "end_offset", "op", "target", "rhs_text", "guards", "loop",
                        "try", "unknown", "refs"):
                self.assertIn(key, event)
            self.assertGreater(event["end_offset"], event["offset"])
            self.assertIsInstance(event["guards"], list)
            self.assertIsInstance(event["loop"], bool)
            self.assertIsInstance(event["try"], bool)
            self.assertIsInstance(event["unknown"], bool)
        self.assertFalse(any(e["rhs_text"] == "qty=99;" for e in flow["events"]))
        # Inferred field binding is visible in the function.
        self.assertTrue(any(b["kind"] == "field" and b["receiver"] == "this"
                            and b["field"] == "y" for b in flow["bindings"]))
        # Write site refs resolve target and RHS arguments lexically.
        lines = src.splitlines()
        write_line = next(i + 1 for i, line in enumerate(lines) if "this.y = helper" in line)
        write_col = len(lines[write_line - 1]) - len(lines[write_line - 1].lstrip()) + 1
        site = flow["sites"][f"{write_line}:{write_col}:write"]
        self.assertEqual(site["category"], "write")
        self.assertEqual(site["target"]["display"], "this.y")
        self.assertEqual(site["target"]["binding"], next(
            b["id"] for b in flow["bindings"] if b["kind"] == "field" and b["field"] == "y"))
        roles = [(r["role"], r["display"], r.get("arg_index")) for r in site["refs"]]
        self.assertEqual(roles[0], ("target", "this.y", None))
        self.assertEqual(roles[1], ("callee", "helper", None))
        self.assertEqual(roles[2], ("argument", "n", 0))
        self.assertNotIn("7", [r["display"] for r in site["refs"]])
        self.assertIsInstance(site["guards"], list)
        # Branch site carries condition refs and taken guards on inner write.
        branch_sites = [s for s in flow["sites"].values() if s["category"] == "branch"]
        self.assertEqual(len(branch_sites), 1)
        self.assertEqual([(r["role"], r["display"]) for r in branch_sites[0]["refs"]],
                         [("condition", "flag")])
        branch_write = [s for s in flow["sites"].values()
                        if s["category"] == "write" and s["target"]["display"] == "this.x"]
        self.assertEqual(len(branch_write), 1)
        self.assertEqual([(g["text"], g["taken"]) for g in branch_write[0]["guards"]],
                         [("flag", True)])
        self.assertEqual(branch_write[0]["target"]["binding"], send_field(flow, "x"))

    def test_nested_call_arg_indexes_align_with_source_order(self):
        src = '''function calls(target, a, b) {
  target.Method(a.b, helper(c, 7));
  if (target.ok) { this.y = target.value + b; }
}
'''
        program = parse_source(src, "calls.js")
        flow = program.extra["flows"]["calls"]
        call_sites = [s for s in flow["sites"].values() if s["category"] == "call"]
        self.assertEqual(len(call_sites), 2)
        outer = next(s for s in call_sites if s["target"]["display"] == "target.Method")
        refs = [(r["role"], r["display"], r["arg_index"]) for r in outer["refs"]]
        self.assertEqual(refs, [
            ("callee", "target.Method", None),
            ("argument", "a.b", 0),
            ("callee", "helper", 1),
            ("argument", "c", 1),
        ])
        self.assertTrue(any(b["name"] == "target" and b["escaped"] for b in flow["bindings"]))
        branch = next(s for s in flow["sites"].values() if s["category"] == "branch")
        self.assertEqual([(r["role"], r["display"]) for r in branch["refs"]],
                         [("condition", "target.ok")])
        write = next(s for s in flow["sites"].values()
                     if s["category"] == "write" and s["target"]["display"] == "this.y")
        self.assertEqual([(g["text"], g["taken"]) for g in write["guards"]],
                         [("target.ok", True)])
        value_refs = [(r["role"], r["display"]) for r in write["refs"][1:]]
        self.assertEqual(value_refs, [("value", "target.value"), ("value", "b")])

    def test_loop_try_capture_flags_and_nested_outer_writes(self):
        src = '''class Cap {
  x=0; y=0; z=0; v=0;
  run(flag) {
    for (let i = 0; i < 3; i++) {
      this.x = i;
    }
    try {
      this.y = 1;
    } catch (e) {
      this.y = 2;
    }
    let n = 1;
    const cb = () => { n = 2; this.z = 3; };
    this.v = n;
    this.w = this.z;
  }
}
'''
        flows = parse_source(src, "cap.js").extra["flows"]
        flow = flows["Cap.run"]
        by_name = {}
        for event in flow["events"]:
            by_name.setdefault((event["name"], event["kind"]), []).append(event)
        x_event = next(e for e in flow["events"]
                       if e["name"] == "x" and e["kind"] == "assign")
        self.assertTrue(x_event["loop"])
        self.assertFalse(x_event["try"])
        self.assertEqual(x_event["guards"], [])
        y_events = [e for e in flow["events"] if e["name"] == "y" and e["kind"] == "assign"]
        self.assertEqual(len(y_events), 2)
        self.assertTrue(all(e["try"] for e in y_events))
        captures = [e for e in flow["events"] if e["kind"] == "capture"]
        captured_bindings = {e["binding"] for e in captures}
        n_binding = next(b["id"] for b in flow["bindings"] if b["name"] == "n")
        z_binding = next(b["id"] for b in flow["bindings"]
                         if b["kind"] == "field" and b["field"] == "z")
        self.assertIn(n_binding, captured_bindings)
        self.assertIn(z_binding, captured_bindings)
        for event in captures:
            self.assertTrue(event["unknown"])
            self.assertEqual(event["guards"], [])
            self.assertFalse(event["loop"])
        self.assertTrue(next(b for b in flow["bindings"] if b["id"] == n_binding)["escaped"])
        # A nested flow gets its own key and keeps its writes while the outer
        # value is tainted by capture.
        nested_keys = [k for k in flows if k != "Cap.run" and k.startswith("Cap.run")]
        self.assertTrue(nested_keys, flows.keys())
        self.assertTrue(any(e["name"] == "n" and e["kind"] == "assign"
                            for k in nested_keys for e in flows[k]["events"]))

    def test_broken_function_has_no_flow_facts(self):
        src = "function good(){ this.x = 1; }\nfunction bad(){ a(); foo(;); b(); }\n"
        program = parse_source(src, "broken.js")
        flows = program.extra.get("flows") or {}
        self.assertIn("good", flows)
        self.assertNotIn("bad", flows)


def send_field(flow, name):
    return next(b["id"] for b in flow["bindings"]
                if b["kind"] == "field" and b["field"] == name)


class EvidenceReachabilityTests(unittest.TestCase):
    def test_review_bay_example_branch_scope_same_line_and_comment(self):
        td, root = workspace({"bay.js": BAY})
        self.addCleanup(td.cleanup)
        ro = publish(root, {})
        ops = trace_ops(ro, "revise")
        writes = {o["line"]: o for o in ops if o["kind"] == "write"}
        self.assertEqual(sorted(writes), [6, 8, 11, 13, 16, 19])
        self.assertEqual([(c["text"], c["taken"]) for c in writes[6]["evidence"]["conditions"]],
                         [("flag", True)])
        self.assertEqual(writes[6]["evidence"]["inputs"], [])
        # Else branch read of this.seen cannot come from the if-branch write.
        ev8 = writes[8]["evidence"]
        self.assertEqual([(c["text"], c["taken"]) for c in ev8["conditions"]],
                         [("flag", False)])
        self.assertEqual([i["text"] for i in ev8["inputs"]], ["this.seen"])
        origin8 = ev8["inputs"][0]["origin"]
        self.assertEqual(origin8["kind"], "field")
        self.assertIs(origin8["multi_source"], False)
        self.assertNotEqual(origin8.get("origin_op"), writes[6]["id"])
        self.assertEqual(origin8["value"]["text"], "0")
        # Parameter reassignment overrides the entry value.
        ev11 = writes[11]["evidence"]
        self.assertEqual([i["text"] for i in ev11["inputs"]], ["n"])
        self.assertEqual(ev11["inputs"][0]["origin"]["kind"], "literal")
        self.assertEqual(ev11["inputs"][0]["origin"]["text"], "84")
        # Same-line writes: the later assignment wins (83, not 12).
        ev13 = writes[13]["evidence"]
        self.assertEqual(ev13["inputs"][0]["origin"]["kind"], "literal")
        self.assertEqual(ev13["inputs"][0]["origin"]["text"], "83")
        # Uninitialized local (comment must not create an assignment).
        ev16 = writes[16]["evidence"]
        self.assertEqual([i["text"] for i in ev16["inputs"]], ["quota"])
        self.assertEqual(ev16["inputs"][0]["origin"]["kind"], "unknown")
        self.assertIn("uninitialized_or_unknown", ev16["gaps"])
        self.assertNotIn("73", json.dumps(ev16["inputs"]))
        # Block shadowing does not leak; outer next traces through n=84.
        ev19 = writes[19]["evidence"]
        self.assertEqual([i["text"] for i in ev19["inputs"]], ["next"])
        self.assertEqual(ev19["inputs"][0]["origin"]["kind"], "literal")
        self.assertEqual(ev19["inputs"][0]["origin"]["text"], "84")
        self.assertIs(ev19["inputs"][0]["multi_source"], False)
        self.assertNotIn("57", json.dumps(ev19["inputs"]))

    def test_review_extra_csharp_and_js_same_line_qty_and_else_field(self):
        source = """class Garage { int slot; int other; void Save(bool ok){
    if (ok) {
        this.slot = 45;
    } else {
        this.other = this.slot;
    }
    int qty = 11; qty = 76;
    this.other = qty;
   }
}
"""
        jssource = """class Garage { slot=0; other=0; Save(ok){
    if (ok) {
        this.slot = 45;
    } else {
        this.other = this.slot;
    }
    let qty = 11; qty = 76;
    this.other = qty;
   }
}
"""
        td, root = workspace({"g.cs": source, "g.js": jssource})
        self.addCleanup(td.cleanup)
        ro = publish(root, {})
        for path in ("g.cs", "g.js"):
            ops = trace_ops(ro, path + "::Garage.Save")
            slot_write = write_at(ops, 3)
            self.assertEqual([(c["text"], c["taken"]) for c in slot_write["evidence"]["conditions"]],
                             [("ok", True)])
            self.assertEqual(slot_write["evidence"]["inputs"], [])
            else_write = write_at(ops, 5)
            self.assertEqual(else_write["evidence"]["target"]["text"], "this.other")
            inputs = else_write["evidence"]["inputs"]
            self.assertEqual([i["text"] for i in inputs], ["this.slot"])
            origin = inputs[0]["origin"]
            self.assertNotEqual(origin.get("origin_op"), slot_write["id"])
            if path.endswith(".js"):
                # JS field initializer slot=0 is a reachable source; if-branch
                # write is excluded by guards.
                self.assertEqual(origin["kind"], "field")
                self.assertIs(origin["multi_source"], False)
                self.assertEqual(origin["value"]["text"], "0")
            else:
                # C# has no field initializer: explicit gap, never the if write.
                self.assertIn("uninitialized_or_unknown", else_write["evidence"]["gaps"])
                self.assertNotEqual(origin.get("kind"), "literal")
            qty_write = write_at(ops, 8)
            qin = qty_write["evidence"]["inputs"]
            self.assertEqual([i["text"] for i in qin], ["qty"])
            self.assertEqual(qin[0]["origin"]["kind"], "literal")
            self.assertEqual(qin[0]["origin"]["text"], "76")
            self.assertIs(qin[0]["multi_source"], False)
            chain = qin[0]["origin"].get("chain") or []
            self.assertTrue(any(c.get("line") == 7 and c.get("text") == "76" for c in chain))

    def test_conditional_paths_keep_all_sources_and_same_branch_is_unique(self):
        src = '''class Pick {
  x=0; y=0; z=0; w=0; q=0;
  multi(flag, a) {
    if (flag) { this.x = a; } else { this.x = 2; }
    this.y = this.x;
  }
  same(flag) {
    if (flag) {
      this.x = 1;
      this.y = this.x;
    } else {
      this.x = 2;
      this.y = this.x;
    }
  }
  over(n, flag) {
    if (flag) { n = 5; }
    this.x = n;
  }
}
'''
        td, root = workspace({"pick.js": src})
        self.addCleanup(td.cleanup)
        ro = publish(root, {})
        multi_ops = trace_ops(ro, "Pick.multi")
        y_write = write_at(multi_ops, 5)
        y_input = y_write["evidence"]["inputs"][0]
        origin = y_input["origin"]
        self.assertTrue(origin["multi_source"])
        self.assertIsNone(origin.get("origin_op"))
        sources = origin.get("sources") or []
        self.assertEqual(len(sources), 2)
        branch_write_ids = {o["id"] for o in multi_ops
                            if o["kind"] == "write" and o["line"] == 4}
        self.assertEqual(len(branch_write_ids), 2)
        for source in sources:
            self.assertIn("op", source)
            self.assertIn("line", source)
            self.assertIn("col", source)
            self.assertIn("conditions", source)
            self.assertIn("value", source)
            self.assertEqual(source["line"], 4)
            self.assertIn(source["op"], branch_write_ids)
        self.assertEqual({s["value"] for s in sources}, {"a", "2"})
        self.assertEqual({tuple((c["text"], c["taken"]) for c in s["conditions"])
                          for s in sources}, {(("flag", True),), (("flag", False),)})
        same_ops = trace_ops(ro, "Pick.same")
        for line, expected, op_line, taken in ((10, "1", 9, True),
                                               (13, "2", 12, False)):
            y = write_at(same_ops, line)
            inp = y["evidence"]["inputs"][0]
            self.assertIs(inp["origin"]["multi_source"], False)
            self.assertEqual(inp["origin"]["origin_op"], write_op_id(same_ops, op_line, "this.x"))
            self.assertEqual(inp["origin"]["value"]["text"], expected)
            self.assertEqual([(c["text"], c["taken"]) for c in y["evidence"]["conditions"]],
                             [("flag", taken)])
        over_ops = trace_ops(ro, "Pick.over")
        over_write = write_at(over_ops, 18)
        over_inp = over_write["evidence"]["inputs"][0]
        origin = over_inp["origin"]
        self.assertTrue(origin["multi_source"])
        # The entry parameter value remains a possible source; no branch is
        # uninitialized because the parameter is always bound at entry.
        self.assertNotIn("uninitialized_or_unknown", over_write["evidence"]["gaps"])
        source_kinds = {s.get("kind") for s in origin["sources"]}
        self.assertIn("param", source_kinds)
        self.assertIn("assign", source_kinds)
        self.assertEqual({s["value"] for s in origin["sources"]}, {None, "5"})

    def test_old_value_capture_resolves_at_assignment_point(self):
        src = '''function locals() {
  let a = 1;
  let b = a;
  a = 2;
  this.y = b;
}
class Old {
  x=0; y=0; z=0;
  run() {
    this.x = 1;
    this.y = this.x;
    this.x = 2;
    this.z = this.y;
  }
}
'''
        td, root = workspace({"old.js": src})
        self.addCleanup(td.cleanup)
        ro = publish(root, {})
        local_ops = trace_ops(ro, "locals")
        y = write_at(local_ops, 5)
        inp = y["evidence"]["inputs"][0]
        self.assertEqual(inp["text"], "b")
        self.assertEqual(inp["origin"]["kind"], "literal")
        self.assertEqual(inp["origin"]["text"], "1")
        self.assertIs(inp["origin"]["multi_source"], False)
        self.assertTrue(any(c.get("line") == 3 and c.get("text") == "a"
                            for c in inp["origin"]["chain"]))
        self.assertTrue(any(c.get("line") == 2 and c.get("text") == "1"
                            for c in inp["origin"]["chain"]))
        run_ops = trace_ops(ro, "Old.run")
        z = write_at(run_ops, 13)
        zinp = z["evidence"]["inputs"][0]
        self.assertEqual(zinp["text"], "this.y")
        origin = zinp["origin"]
        self.assertEqual(origin["origin_op"], write_op_id(run_ops, 11, "this.y"))
        self.assertIs(origin["multi_source"], False)
        # this.y was assigned from this.x before the later this.x = 2.
        self.assertEqual(origin["value"]["value"]["text"], "1")
        # x=2 must not be a source for this.y's captured value.
        self.assertNotIn('"text":"2"', json.dumps(origin, ensure_ascii=False))

    def test_alias_unknown_receiver_and_callback_capture_gaps(self):
        src = '''class Safe {
  x=0; y=0; z=0; v=0;
  unknown(o) {
    o.x = 5;
    this.y = o.x;
  }
  alias() {
    const a = this;
    a.x = 5;
    this.y = this.x;
  }
  callback() {
    let n = 1;
    const cb = () => { n = 2; this.z = 3; };
    this.y = n;
    this.v = this.z;
  }
}
'''
        td, root = workspace({"safe.js": src})
        self.addCleanup(td.cleanup)
        ro = publish(root, {})
        # Layout above: class line1, unknown line3-6, alias line7-11, callback 12-17.
        unknown_ops = trace_ops(ro, "Safe.unknown")
        y = write_at(unknown_ops, 5)
        inp = y["evidence"]["inputs"][0]
        self.assertEqual(inp["text"], "o.x")
        self.assertEqual(inp["origin"]["kind"], "unknown")
        self.assertTrue(any(g in y["evidence"]["gaps"]
                            for g in ("uninitialized_or_unknown", "escaped_or_unknown")))
        self.assertNotIn("5", json.dumps(inp["origin"]))
        alias_ops = trace_ops(ro, "Safe.alias")
        y = write_at(alias_ops, 10)
        inp = y["evidence"]["inputs"][0]
        self.assertEqual(inp["text"], "this.x")
        self.assertEqual(inp["origin"]["kind"], "unknown")
        self.assertIn("escaped_or_unknown", y["evidence"]["gaps"])
        self.assertNotIn('"text":"5"', json.dumps(inp["origin"]))
        cb_ops = trace_ops(ro, "Safe.callback")
        yn = write_at(cb_ops, 15)
        zn = write_at(cb_ops, 16)
        for write in (yn, zn):
            inp = write["evidence"]["inputs"][0]
            self.assertEqual(inp["origin"]["kind"], "unknown")
            self.assertTrue(any(g in write["evidence"]["gaps"]
                                for g in ("escaped_or_unknown",
                                          "callback_or_capture_unknown")))
            self.assertTrue(inp["multi_source"] or "escaped_or_unknown" in write["evidence"]["gaps"])
        self.assertNotIn('"text":"1"', json.dumps(yn["evidence"]["inputs"]))
        self.assertNotIn('"text":"3"', json.dumps(zn["evidence"]["inputs"]))

    def test_try_loop_and_missing_flow_are_explicit_gaps(self):
        src = '''class T {
  x=0; y=0;
  risky() {
    try {
      this.x = 1;
    } catch (e) {
      this.x = 2;
    }
    this.y = this.x;
  }
  looped() {
    for (let i = 0; i < 3; i++) {
      this.x = i;
    }
    this.y = this.x;
  }
}
'''
        td, root = workspace({"t.js": src})
        self.addCleanup(td.cleanup)
        ro = publish(root, {})
        risky_ops = trace_ops(ro, "T.risky")
        y = write_at(risky_ops, 9)
        inp = y["evidence"]["inputs"][0]
        self.assertTrue(inp["multi_source"])
        self.assertTrue(any(g in y["evidence"]["gaps"]
                            for g in ("multiple_sources", "exception_path_unknown")))
        self.assertGreaterEqual(len(inp["origin"].get("sources") or []), 2)
        loop_ops = trace_ops(ro, "T.looped")
        y = write_at(loop_ops, 15)
        inp = y["evidence"]["inputs"][0]
        self.assertTrue(inp["multi_source"])
        self.assertTrue(any(g in y["evidence"]["gaps"]
                            for g in ("multiple_sources", "loop_may_not_execute")))
        self.assertGreaterEqual(len(inp["origin"].get("sources") or []), 2)

    def test_missing_flow_facts_never_guess_from_source(self):
        src = "function good(){ this.x = 1; }\nfunction bad(){ a(); foo(;); b(); }\n"
        td, root = workspace({"broken.js": src})
        self.addCleanup(td.cleanup)
        ro = publish(root, {}, allow_partial=True)
        ops = trace_ops(ro, "bad")
        self.assertTrue(ops)
        for op in ops:
            ev = op["evidence"]
            self.assertIn("flow_facts_unavailable", ev["gaps"])
            self.assertEqual(ev["version"], "ca-evidence-1")
        good = trace_ops(ro, "good")
        self.assertTrue(good)
        self.assertNotIn("flow_facts_unavailable", good[0]["evidence"]["gaps"])
        # A healthy branch/loop expression must not be replaced by unknown.
        self.assertEqual(good[0]["evidence"]["target"]["text"], "this.x")

    def test_flow_facts_are_on_demand_not_persisted_in_snapshots(self):
        src = "function f(n){ this.x = n + 1; }\n"
        program = parse_source(src, "f.js")
        self.assertIn("f", program.extra.get("flows") or {})
        from codeatlas.frontends import tree_frontend
        indexed = tree_frontend.parse(src, "f.js", "javascript", index_only=True)
        self.assertFalse(indexed.extra.get("flows"))
        td, root = workspace({"f.js": src})
        self.addCleanup(td.cleanup)
        ro = publish(root, {})
        ops = trace_ops(ro, "f")
        write = next(o for o in ops if o["kind"] == "write")
        self.assertEqual(write["evidence"]["inputs"][0]["origin"]["kind"], "parameter")
        self.assertTrue(all("flow" not in o for o in ops))
        db = sqlite3.connect(root / "data" / "db.sqlite3")
        try:
            rows = db.execute("SELECT payload FROM ca_op_meta_blocks").fetchall()
        finally:
            db.close()
        for (payload,) in rows:
            data = json.loads(zlib.decompress(payload))
            for _part, records in data.items():
                for _oid, rec in records.items():
                    self.assertNotIn("fl", rec)

    def test_csharp_this_argument_and_member_callee_do_not_recurse(self):
        src = '''class Deep {
  int hp;
  void Run() {
    this.Helper(this);
    this.hp = this.Limit(this.hp - 1);
    this.hp = this.Limit(this.Limit(this.Limit(this.hp)));
  }
  int Limit(int n) { return n > 0 ? n : 0; }
  void Helper(Deep d) { }
}
'''
        program = parse_source(src, "deep.cs")
        flow = program.extra["flows"]["Deep.Run"]
        # Method names are not fields: only the declared int hp is a field.
        fields = [b["field"] for b in flow["bindings"] if b["kind"] == "field"]
        self.assertEqual(fields, ["hp"])
        td, root = workspace({"deep.cs": src})
        self.addCleanup(td.cleanup)
        ro = publish(root, {})
        ops = trace_ops(ro, "Deep.Run")
        self.assertTrue(ops)
        for op in ops:
            self.assertIn("evidence", op)
            self.assertNotIn("flow_facts_unavailable", op["evidence"]["gaps"])
        writes = [o for o in ops if o["kind"] == "write"]
        self.assertTrue(any("this.Limit" in o["evidence"]["value"]["text"] for o in writes))


if __name__ == "__main__":
    unittest.main()
