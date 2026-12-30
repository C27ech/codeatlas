"""R1: frontend flow facts (ca-flow-1) for Python, C and GDScript.

These tests assert the per-function facts emitted by the language frontends in
``program.extra["flows"]``.  The shared evidence layer consumes these facts;
the frontends must never guess across scopes, branches or pseudo-assignments in
comments/strings.
"""
from __future__ import annotations

import unittest

from codeatlas.frontends import parse_source
from codeatlas.frontends.c_frontend import parse as parse_c
from codeatlas.frontends.gdscript_frontend import parse as parse_gd


def parse_flows(src, path, lang):
    if lang == "c":
        program = parse_c(src, path)
    elif lang == "gdscript":
        program = parse_gd(src, path)
    else:
        program = parse_source(src, path, lang)
    return program, (program.extra or {}).get("flows") or {}


def line_of(src, needle, start=1):
    for index, line in enumerate(src.splitlines(), 1):
        if index >= start and needle in line:
            return index
    raise AssertionError("line not found: %r" % (needle,))


def bindings_named(flow, name, kind=None):
    return [b for b in flow["bindings"] if b["name"] == name
            and (kind is None or b["kind"] == kind)]


def binding_named(flow, name, kind=None):
    found = bindings_named(flow, name, kind)
    if len(found) != 1:
        raise AssertionError("expected one %r binding for %r, got %r" % (kind, name, found))
    return found[0]


def events_at(flow, line, target=None, kind=None):
    return [e for e in flow["events"] if e["line"] == line
            and (target is None or e["target"] == target)
            and (kind is None or e["kind"] == kind)]


def event_at(flow, line, target=None, kind=None):
    found = events_at(flow, line, target, kind)
    if len(found) != 1:
        raise AssertionError("expected one event at line %r target=%r kind=%r, got %r"
                             % (line, target, kind, found))
    return found[0]


def site_at(flow, line, category, display=None):
    found = [s for s in flow["sites"].values()
             if s["line"] == line and s["category"] == category
             and (display is None or s.get("display") == display
                  or s.get("target", {}).get("display") == display)]
    if display is not None and len(found) == 0:
        all_sites = [s for s in flow["sites"].values()
                     if s["line"] == line and s["category"] == category]
        raise AssertionError("site %s@%s not found; candidates=%r" % (category, line, all_sites))
    if len(found) != 1:
        raise AssertionError("expected one %s site at line %r, got %r" % (category, line, found))
    return found[0]


def ref_names(site):
    return [r["name"] for r in site["refs"]]


def ref_args(site):
    return [(r["name"], r["role"], r["arg_index"]) for r in site["refs"]]


class FlowContractMixin(object):
    def assertWellFormed(self, flow, language, key):
        self.assertEqual(flow["version"], "ca-flow-1")
        self.assertEqual(flow["language"], language)
        self.assertEqual(flow["function"], key)
        for field in ("params", "bindings", "events", "sites"):
            self.assertIn(field, flow)
        ids = []
        for binding in flow["bindings"]:
            for field in ("id", "name", "kind", "line", "col", "offset", "scope"):
                self.assertIn(field, binding)
            self.assertIn(binding["kind"],
                          ("param", "local", "field", "entry", "global", "unknown"))
            self.assertIsInstance(binding.get("escaped", False), bool)
            if binding["kind"] == "field":
                self.assertTrue(binding.get("receiver"))
                self.assertTrue(binding.get("field"))
            ids.append(binding["id"])
        self.assertEqual(len(ids), len(set(ids)), "duplicate binding ids")
        id_set = set(ids)
        for param in flow["params"]:
            for field in ("name", "binding", "line", "col", "offset"):
                self.assertIn(field, param)
            self.assertIn(param["binding"], id_set)
        for event in flow["events"]:
            for field in ("id", "binding", "name", "kind", "line", "col", "offset",
                          "end_offset", "op", "target", "rhs_text", "guards", "loop",
                          "try", "unknown", "refs"):
                self.assertIn(field, event, event)
            self.assertIn(event["binding"], id_set, event)
            self.assertIn(event["kind"],
                          ("param", "init", "assign", "field_init", "update", "capture"))
            self.assertIsInstance(event["loop"], bool)
            self.assertIsInstance(event["try"], bool)
            self.assertIsInstance(event["unknown"], bool)
            for guard in event["guards"]:
                self.assertEqual(set(guard), {"text", "taken", "line"})
                self.assertIsInstance(guard["taken"], bool)
            for ref in event["refs"]:
                self.assertRefWellFormed(ref, id_set)
        positions = [(e["offset"], e["col"]) for e in flow["events"]]
        self.assertEqual(positions, sorted(positions), "events must be source ordered")
        for site_key, site in flow["sites"].items():
            self.assertEqual(site_key, "%d:%d:%s" % (site["line"], site["col"], site["category"]))
            self.assertIn(site["category"], ("write", "read", "call", "branch"))
            for guard in site["guards"]:
                self.assertEqual(set(guard), {"text", "taken", "line"})
                self.assertIsInstance(guard["taken"], bool)
            self.assertIn("target", site)
            self.assertIn("binding", site["target"])
            self.assertIn("display", site["target"])
            if site["target"].get("binding") is not None:
                self.assertIn(site["target"]["binding"], id_set)
            for ref in site["refs"]:
                self.assertRefWellFormed(ref, id_set)
        return flow

    def assertRefWellFormed(self, ref, id_set):
        for field in ("name", "display", "binding", "offset", "line", "col",
                      "role", "arg_index"):
            self.assertIn(field, ref, ref)
        self.assertIn(ref["role"], ("value", "argument", "callee", "condition", "target"))
        if ref["role"] == "argument":
            self.assertIsInstance(ref["arg_index"], int)
            self.assertGreaterEqual(ref["arg_index"], 0)
        if ref["binding"] is not None:
            self.assertIn(ref["binding"], id_set, ref)
        self.assertIsInstance(ref["offset"], int)
        self.assertGreaterEqual(ref["offset"], 0)

    def assertSiteKeysMatchOperations(self, flow, operations):
        expected = {"%d:%d:%s" % (s["line"], s["col"], s["category"])
                    for s in operations if s.get("category") in ("write", "read", "call", "branch")}
        self.assertEqual(set(flow["sites"]), expected)


PYTHON_SRC = '''class Meter:
    limit: int = 10

    def bump(self, n: int, flag: bool) -> int:
        if flag:
            self.hp = 45
        else:
            self.other = self.hp
        n = 84
        self.hp = n
        total = 12; total = 83
        self.other = total
        quota = 5 if flag else 6
        # quota = 73
        text = "quota = 73"
        self.hp = quota
        tmp = n
        n = 99
        out = tmp
        self.other = out
        label = "中文"; count2 = 5
        return helper(self.hp, n, self.other)
'''


class PythonFlowFactsTests(FlowContractMixin, unittest.TestCase):
    def test_python_fields_branches_param_reassign_and_call_slots(self):
        program, flows = parse_flows(PYTHON_SRC, "meter.py", "python")
        self.assertIn("Meter.bump", flows)
        flow = self.assertWellFormed(flows["Meter.bump"], "python", "Meter.bump")

        # params include every lexical parameter with a stable binding id.
        self.assertEqual([p["name"] for p in flow["params"]], ["self", "n", "flag"])
        param_n = binding_named(flow, "n", "param")
        param_flag = binding_named(flow, "flag", "param")
        self.assertEqual(flow["params"][1]["binding"], param_n["id"])

        # class field init is visible in the method flow with empty guards.
        limit_binding = binding_named(flow, "limit", "field")
        self.assertEqual((limit_binding["receiver"], limit_binding["field"]), ("self", "limit"))
        line_limit = line_of(PYTHON_SRC, "limit: int = 10")
        limit_init = events_at(flow, line_limit, kind="field_init")
        self.assertEqual(len(limit_init), 1)
        self.assertEqual(limit_init[0]["binding"], limit_binding["id"])
        self.assertEqual(limit_init[0]["guards"], [])
        self.assertEqual(limit_init[0]["rhs_text"], "10")
        self.assertFalse(limit_init[0]["loop"])

        hp = binding_named(flow, "hp", "field")
        self.assertEqual((hp["receiver"], hp["field"]), ("self", "hp"))
        other = binding_named(flow, "other", "field")

        line_if = line_of(PYTHON_SRC, "if flag:")
        line_hp = line_of(PYTHON_SRC, "self.hp = 45")
        line_else = line_of(PYTHON_SRC, "else:")
        line_other_read = line_of(PYTHON_SRC, "self.other = self.hp")
        line_n84 = line_of(PYTHON_SRC, "n = 84")
        line_hp_n = line_of(PYTHON_SRC, "self.hp = n")
        line_ret = line_of(PYTHON_SRC, "return helper(self.hp, n, self.other)")

        # Field assignment in the taken branch carries the branch path and refs.
        hp_ev = event_at(flow, line_hp, target="self.hp")
        self.assertEqual(hp_ev["binding"], hp["id"])
        self.assertEqual(hp_ev["op"], "=")
        self.assertEqual(hp_ev["guards"], [{"text": "flag", "taken": True, "line": line_if}])
        self.assertFalse(hp_ev["loop"])
        self.assertFalse(hp_ev["try"])
        self.assertFalse(hp_ev["unknown"])
        self.assertEqual(hp_ev["rhs_text"], "45")
        self.assertEqual(hp_ev["refs"], [])
        hp_site = site_at(flow, line_hp, "write", "self.hp")
        self.assertEqual(hp_site["target"], {"binding": hp["id"], "display": "self.hp"})
        self.assertEqual(hp_site["guards"], [{"text": "flag", "taken": True, "line": line_if}])
        self.assertEqual([(r["name"], r["role"], r["binding"]) for r in hp_site["refs"]],
                         [("hp", "target", hp["id"])])

        # The else write/read cannot happen on the taken path.
        other_ev = event_at(flow, line_other_read, target="self.other")
        self.assertEqual(other_ev["binding"], other["id"])
        self.assertEqual(other_ev["guards"], [{"text": "flag", "taken": False, "line": line_if}])
        self.assertEqual([(r["name"], r["role"], r["binding"]) for r in other_ev["refs"]],
                         [("hp", "value", hp["id"])])
        read_site = site_at(flow, line_other_read, "read", "self.hp")
        self.assertEqual(read_site["guards"], [{"text": "flag", "taken": False, "line": line_if}])
        self.assertEqual(read_site["target"], {"binding": hp["id"], "display": "self.hp"})
        self.assertEqual([(r["name"], r["role"], r["binding"]) for r in read_site["refs"]],
                         [("hp", "target", hp["id"])])
        else_site = site_at(flow, line_else, "branch")
        self.assertEqual(else_site["refs"], [])

        # Parameter reassignment is an event on the parameter binding.
        n84 = event_at(flow, line_n84, target="n")
        self.assertEqual(n84["binding"], param_n["id"])
        self.assertEqual(n84["kind"], "assign")
        self.assertEqual(n84["op"], "=")
        self.assertEqual(n84["guards"], [])
        self.assertEqual(n84["rhs_text"], "84")
        hp_n = event_at(flow, line_hp_n, target="self.hp")
        self.assertEqual(hp_n["binding"], hp["id"])
        self.assertEqual([(r["name"], r["role"], r["binding"]) for r in hp_n["refs"]],
                         [("n", "value", param_n["id"])])

        # Call site: callee then args in slot order; no kwargs here.
        call = site_at(flow, line_ret, "call")
        self.assertEqual(ref_args(call),
                         [("helper", "callee", None),
                          ("hp", "argument", 0),
                          ("n", "argument", 1),
                          ("other", "argument", 2)])
        self.assertEqual([r["binding"] for r in call["refs"]],
                         [None, hp["id"], param_n["id"], other["id"]])
        self.assertEqual(call["target"], {"binding": None, "display": "helper"})
        offsets = [r["offset"] for r in call["refs"]]
        self.assertEqual(offsets, sorted(offsets))
        self.assertEqual(call["guards"], [])

        branch_site = site_at(flow, line_if, "branch")
        self.assertEqual([(r["name"], r["role"], r["binding"]) for r in branch_site["refs"]],
                         [("flag", "condition", param_flag["id"])])
        self.assertEqual(branch_site["guards"], [])

        # The flow sites correspond one-to-one with the existing syntax operations.
        from codeatlas import python_syntax
        info = python_syntax.analyze_file("meter.py", PYTHON_SRC)
        self.assertSiteKeysMatchOperations(flow, info["operations"]["Meter.bump"])

    def test_python_same_line_order_old_value_comments_strings_unicode(self):
        program, flows = parse_flows(PYTHON_SRC, "meter.py", "python")
        flow = flows["Meter.bump"]
        param_n = binding_named(flow, "n", "param")
        total = binding_named(flow, "total", "local")
        tmp = binding_named(flow, "tmp", "local")

        line_total = line_of(PYTHON_SRC, "total = 12; total = 83")
        total_events = events_at(flow, line_total, target="total")
        self.assertEqual([e["rhs_text"] for e in total_events], ["12", "83"])
        self.assertEqual(total_events[0]["binding"], total["id"])
        self.assertEqual(total_events[1]["binding"], total["id"])
        self.assertEqual(total_events[1]["kind"], "assign")
        self.assertLess(total_events[0]["offset"], total_events[1]["offset"])
        self.assertEqual(total_events[0]["guards"], [])
        self.assertEqual(total_events[1]["guards"], [])

        # Old value capture: tmp = n; n = 99; out = tmp.
        line_tmp = line_of(PYTHON_SRC, "tmp = n")
        line_n99 = line_of(PYTHON_SRC, "n = 99")
        line_out = line_of(PYTHON_SRC, "out = tmp")
        tmp_ev = event_at(flow, line_tmp, target="tmp")
        self.assertEqual(tmp_ev["kind"], "init")
        self.assertEqual([(r["name"], r["role"], r["binding"]) for r in tmp_ev["refs"]],
                         [("n", "value", param_n["id"])])
        n99 = event_at(flow, line_n99, target="n")
        self.assertEqual(n99["binding"], param_n["id"])
        self.assertEqual(n99["rhs_text"], "99")
        out_ev = event_at(flow, line_out, target="out")
        self.assertEqual([(r["name"], r["role"], r["binding"]) for r in out_ev["refs"]],
                         [("tmp", "value", tmp["id"])])
        self.assertNotEqual(tmp["id"], param_n["id"])

        # Comment and string pseudo assignments are ignored.
        line_comment = line_of(PYTHON_SRC, "# quota = 73")
        self.assertEqual(events_at(flow, line_comment), [])
        self.assertEqual([s for s in flow["sites"].values() if s["line"] == line_comment], [])
        quota = binding_named(flow, "quota", "local")
        quota_events = [e for e in flow["events"] if e["binding"] == quota["id"]]
        self.assertEqual(len(quota_events), 1)
        self.assertNotEqual(quota_events[0]["line"], line_comment)
        self.assertEqual(quota_events[0]["rhs_text"], "5 if flag else 6")
        line_text = line_of(PYTHON_SRC, 'text = "quota = 73"')
        text_ev = event_at(flow, line_text, target="text")
        self.assertEqual(text_ev["refs"], [])
        line_hp_quota = line_of(PYTHON_SRC, "self.hp = quota")
        hp_quota = event_at(flow, line_hp_quota, target="self.hp")
        self.assertEqual([(r["name"], r["binding"]) for r in hp_quota["refs"]],
                         [("quota", quota["id"])])

        # Unicode prefix before a same-line declaration: offsets are UTF-8 bytes.
        line_unicode = line_of(PYTHON_SRC, 'label = "中文"; count2 = 5')
        len_line = [line for line in PYTHON_SRC.splitlines() if 'count2 = 5' in line][0]
        count_ev = event_at(flow, line_unicode, target="count2")
        self.assertEqual(count_ev["kind"], "init")
        self.assertEqual(count_ev["rhs_text"], "5")
        encoded = PYTHON_SRC.encode("utf-8")
        self.assertEqual(encoded[count_ev["offset"]:count_ev["end_offset"]], b"count2")
        expected_col = len(len_line[:len_line.index("count2")].encode("utf-8")) + 1
        self.assertEqual(count_ev["col"], expected_col)

        # Events are completely source ordered (same-line repeats by offset).
        self.assertEqual([(e["offset"], e["col"]) for e in flow["events"]],
                         sorted((e["offset"], e["col"]) for e in flow["events"]))

    def test_python_call_refs_nested_args_and_keywords(self):
        src = '''def run(n: int, flag: bool) -> int:
    return helper(n, inner(n + 1, flag), key=n, **rest)
'''
        program, flows = parse_flows(src, "calls.py", "python")
        flow = self.assertWellFormed(flows["run"], "python", "run")
        param_n = binding_named(flow, "n", "param")
        param_flag = binding_named(flow, "flag", "param")
        line = line_of(src, "return helper")
        call = site_at(flow, line, "call", "helper")
        self.assertEqual(ref_args(call),
                         [("helper", "callee", None),
                          ("n", "argument", 0),
                          ("inner", "callee", 1),
                          ("n", "argument", 1),
                          ("flag", "argument", 1),
                          ("n", "argument", 2),
                          ("rest", "argument", 3)])
        self.assertEqual([r["binding"] for r in call["refs"]],
                         [None, param_n["id"], None, param_n["id"],
                          param_flag["id"], param_n["id"], None])
        call_offsets = [r["offset"] for r in call["refs"]]
        self.assertEqual(call_offsets, sorted(call_offsets))

        # Nested call site keeps its own argument slots.
        inner_site = next(s for s in flow["sites"].values()
                          if s["category"] == "call" and s["target"]["display"] == "inner")
        self.assertEqual(ref_args(inner_site),
                         [("inner", "callee", None),
                          ("n", "argument", 0),
                          ("flag", "argument", 1)])

    def test_python_early_exit_guards_and_nested_capture(self):
        src = '''def run(obj, flag):
    tmp = 5
    if not flag:
        return 0
    obj.field = tmp
    helper(tmp, 7)


def outer(n: int) -> int:
    def bump() -> int:
        nonlocal n
        n = 1
        return n
    bump()
    return n


def alias(n: int) -> int:
    cb = lambda: n
    return cb()
'''
        program, flows = parse_flows(src, "guard.py", "python")
        run = self.assertWellFormed(flows["run"], "python", "run")
        tmp = binding_named(run, "tmp", "local")
        line_if = line_of(src, "if not flag:")
        line_write = line_of(src, "obj.field = tmp")
        field_ev = event_at(run, line_write, target="obj.field")
        self.assertEqual(field_ev["guards"], [{"text": "not flag", "taken": False, "line": line_if}])
        self.assertEqual([(r["name"], r["role"], r["binding"]) for r in field_ev["refs"]],
                         [("tmp", "value", tmp["id"])])
        write_site = site_at(run, line_write, "write", "obj.field")
        self.assertEqual(write_site["guards"], [{"text": "not flag", "taken": False, "line": line_if}])
        self.assertEqual(write_site["refs"][0]["role"], "target")
        self.assertEqual(write_site["refs"][0]["binding"], field_ev["binding"])
        helper_site = site_at(run, line_of(src, "helper(tmp, 7)"), "call")
        self.assertEqual(helper_site["guards"], [{"text": "not flag", "taken": False, "line": line_if}])

        outer = self.assertWellFormed(flows["outer"], "python", "outer")
        param_n = binding_named(outer, "n", "param")
        line_capture = line_of(src, "n = 1")
        capture = [e for e in outer["events"] if e["kind"] == "capture"]
        self.assertEqual(len(capture), 1)
        self.assertEqual(capture[0]["binding"], param_n["id"])
        self.assertEqual(capture[0]["unknown"], True)
        self.assertEqual(capture[0]["guards"], [])
        self.assertFalse(capture[0]["loop"])
        self.assertEqual(capture[0]["line"], line_capture)
        self.assertEqual(capture[0]["target"], "n")
        # The nested body event itself is not an outer-scope assignment event.
        self.assertEqual([e for e in outer["events"]
                          if e["line"] == line_capture and e["kind"] != "capture"], [])

        inner = self.assertWellFormed(flows["outer.bump"], "python", "outer.bump")
        inner_capture_binding = binding_named(inner, "n")
        self.assertEqual(inner_capture_binding["id"], param_n["id"])
        inner_assign = event_at(inner, line_capture, target="n")
        self.assertEqual(inner_assign["binding"], param_n["id"])

        alias = self.assertWellFormed(flows["alias"], "python", "alias")
        cb = binding_named(alias, "cb", "local")
        self.assertTrue(cb["escaped"])
        call_site = site_at(alias, line_of(src, "return cb()"), "call", "cb")
        self.assertTrue(call_site.get("unknown"))
        self.assertEqual(call_site["target"], {"binding": cb["id"], "display": "cb"})

    def test_python_broken_function_omits_flow(self):
        src = '''def good(n: int) -> int:
    n = 5
    return n

def broken(n: int) -> int:
    y = = 1
    return n
'''
        program, flows = parse_flows(src, "broken.py", "python")
        self.assertEqual(program.extra.get("syntax_state"), "partial")
        self.assertIn("good", flows)
        self.assertNotIn("broken", flows)
        good = self.assertWellFormed(flows["good"], "python", "good")
        line = line_of(src, "n = 5")
        self.assertEqual(event_at(good, line, target="n")["kind"], "assign")

    def test_python_object_param_fields_and_compat_match_flow(self):
        src = '''class Box:
    def put(self, box: Box, n: int) -> int:
        box.slot = n
        self.inner.value = box.slot
        return self.inner.value
'''
        program, flows = parse_flows(src, "box.py", "python")
        self.assertIn("Box.put", flows)
        flow = self.assertWellFormed(flows["Box.put"], "python", "Box.put")
        obj_slot = binding_named(flow, "slot", "field")
        self.assertEqual((obj_slot["receiver"], obj_slot["field"]), ("box", "slot"))
        obj_ev = event_at(flow, line_of(src, "box.slot = n"), target="box.slot")
        self.assertEqual(obj_ev["binding"], obj_slot["id"])
        self.assertEqual([(r["name"], r["role"], r["binding"]) for r in obj_ev["refs"]],
                         [("n", "value", binding_named(flow, "n", "param")["id"])])
        inner = binding_named(flow, "inner", "field")
        self.assertEqual((inner["receiver"], inner["field"]), ("self", "inner"))
        value = binding_named(flow, "value", "field")
        self.assertEqual((value["receiver"], value["field"]), ("self.inner", "value"))
        chained = event_at(flow, line_of(src, "self.inner.value = box.slot"),
                           target="self.inner.value")
        self.assertEqual(chained["binding"], value["id"])
        self.assertEqual([(r["name"], r["role"], r["binding"]) for r in chained["refs"]],
                         [("slot", "value", obj_slot["id"])])

        match_src = '''def choose(x: int) -> int:
    match x:
        case 1:
            y = 10
            return y
        case _:
            y = 20
            return y
'''
        program2, flows2 = parse_flows(match_src, "match.py", "python")
        self.assertIn("choose", flows2)
        choose = self.assertWellFormed(flows2["choose"], "python", "choose")
        line_one = line_of(match_src, "case 1:")
        line_default = line_of(match_src, "y = 20")
        y_events = [e for e in choose["events"] if e["target"] == "y"]
        self.assertEqual(len(y_events), 2)
        self.assertEqual([[g["taken"] for g in e["guards"] if g["text"] == "1"]
                          for e in y_events], [[True], [False]])
        self.assertEqual(y_events[0]["guards"][0]["line"], line_one)
        self.assertEqual(y_events[1]["guards"][0]["line"], line_one)
        self.assertTrue(y_events[0]["loop"] is False)
        self.assertTrue(any(e["line"] == line_default for e in y_events))


C_SRC = '''typedef struct {
    unsigned hp;
    unsigned other;
} Unit;

unsigned run(Unit *p, unsigned flag, unsigned n) {
    /* 中文 */ unsigned total = 12; total = 83;
    p->other = total;
    // quota = 73;
    if (flag) {
        p->hp = 45;
    } else {
        p->other = p->hp;
    }
    unsigned tmp = n;
    n = 84;
    unsigned out = tmp;
    p->other = out;
    sink("slot = 45");
    return helper(p->hp, n, p->other);
}
'''


class CFlowFactsTests(FlowContractMixin, unittest.TestCase):
    def test_c_fields_branches_same_line_old_value_and_unicode(self):
        program, flows = parse_flows(C_SRC, "unit.c", "c")
        self.assertEqual(program.extra.get("syntax_state"), "ok")
        self.assertIn("run", flows)
        flow = self.assertWellFormed(flows["run"], "c", "run")
        self.assertEqual([p["name"] for p in flow["params"]], ["p", "flag", "n"])
        param_n = binding_named(flow, "n", "param")
        param_flag = binding_named(flow, "flag", "param")

        hp = binding_named(flow, "hp", "field")
        self.assertEqual((hp["receiver"], hp["field"]), ("p", "hp"))
        other = binding_named(flow, "other", "field")
        self.assertEqual((other["receiver"], other["field"]), ("p", "other"))

        line_total = line_of(C_SRC, "unsigned total = 12; total = 83;")
        total_events = events_at(flow, line_total, target="total")
        # declaration init plus same-line reassignment, ordered by offset
        self.assertEqual(len(total_events), 2)
        self.assertEqual(total_events[0]["kind"], "init")
        self.assertEqual(total_events[0]["rhs_text"], "12")
        self.assertEqual(total_events[1]["kind"], "assign")
        self.assertEqual(total_events[1]["rhs_text"], "83")
        self.assertLess(total_events[0]["offset"], total_events[1]["offset"])
        total_binding = binding_named(flow, "total", "local")
        self.assertEqual(total_events[0]["binding"], total_binding["id"])
        self.assertEqual(total_events[1]["binding"], total_binding["id"])

        line_if = line_of(C_SRC, "if (flag)")
        line_hp = line_of(C_SRC, "p->hp = 45")
        line_else_read = line_of(C_SRC, "p->other = p->hp")
        hp_ev = event_at(flow, line_hp, target="p->hp")
        self.assertEqual(hp_ev["binding"], hp["id"])
        self.assertEqual(hp_ev["guards"], [{"text": "flag", "taken": True, "line": line_if}])
        self.assertEqual(hp_ev["rhs_text"], "45")
        self.assertEqual(hp_ev["refs"], [])
        self.assertFalse(hp_ev["loop"])
        hp_site = site_at(flow, line_hp, "write", "p->hp")
        self.assertEqual(hp_site["target"], {"binding": hp["id"], "display": "p->hp"})
        self.assertEqual(hp_site["guards"], [{"text": "flag", "taken": True, "line": line_if}])
        self.assertEqual([(r["name"], r["role"], r["binding"]) for r in hp_site["refs"]],
                         [("hp", "target", hp["id"])])
        other_ev = event_at(flow, line_else_read, target="p->other")
        self.assertEqual(other_ev["binding"], other["id"])
        self.assertEqual(other_ev["guards"], [{"text": "flag", "taken": False, "line": line_if}])
        self.assertEqual([(r["name"], r["role"], r["binding"]) for r in other_ev["refs"]],
                         [("hp", "value", hp["id"])])
        read_site = site_at(flow, line_else_read, "read", "p->hp")
        self.assertEqual(read_site["guards"], [{"text": "flag", "taken": False, "line": line_if}])
        self.assertEqual([(r["name"], r["role"], r["binding"]) for r in read_site["refs"]],
                         [("hp", "target", hp["id"])])
        branch_site = site_at(flow, line_if, "branch")
        self.assertEqual([(r["name"], r["role"], r["binding"]) for r in branch_site["refs"]],
                         [("flag", "condition", param_flag["id"])])

        # Old value capture: tmp = n; n = 84; out = tmp.
        line_tmp = line_of(C_SRC, "unsigned tmp = n")
        line_n84 = line_of(C_SRC, "n = 84")
        line_out = line_of(C_SRC, "unsigned out = tmp")
        tmp = binding_named(flow, "tmp", "local")
        tmp_ev = event_at(flow, line_tmp, target="tmp")
        self.assertEqual(tmp_ev["kind"], "init")
        self.assertEqual([(r["name"], r["role"], r["binding"]) for r in tmp_ev["refs"]],
                         [("n", "value", param_n["id"])])
        n84 = event_at(flow, line_n84, target="n")
        self.assertEqual(n84["binding"], param_n["id"])
        self.assertEqual(n84["rhs_text"], "84")
        out_ev = event_at(flow, line_out, target="out")
        self.assertEqual([(r["name"], r["role"], r["binding"]) for r in out_ev["refs"]],
                         [("tmp", "value", tmp["id"])])

        # Comment/string pseudo assignments are ignored.
        line_comment = line_of(C_SRC, "// quota = 73;")
        self.assertEqual(events_at(flow, line_comment), [])
        self.assertEqual([s for s in flow["sites"].values() if s["line"] == line_comment], [])
        self.assertEqual(bindings_named(flow, "quota"), [])
        line_sink = line_of(C_SRC, 'sink("slot = 45");')
        self.assertEqual(bindings_named(flow, "slot"), [])
        sink_site = site_at(flow, line_sink, "call", "sink")
        self.assertEqual(len(sink_site["refs"]), 1)
        self.assertEqual(sink_site["refs"][0]["role"], "callee")

        # Unicode prefix: C flow coordinates are Unicode code-point offsets and columns.
        line_unicode = line_of(C_SRC, "/* 中文 */")
        line_text = [line for line in C_SRC.splitlines() if line_unicode == C_SRC.splitlines().index(line) + 1][0]
        first_total = events_at(flow, line_unicode, target="total")[0]
        self.assertEqual(C_SRC[first_total["offset"]:first_total["end_offset"]], "total")
        self.assertEqual(line_text[first_total["col"] - 1:first_total["col"] - 1 + 5], "total")

        # Call slot order matches the product args list.
        line_ret = line_of(C_SRC, "return helper(p->hp, n, p->other)")
        call = site_at(flow, line_ret, "call", "helper")
        self.assertEqual(ref_args(call),
                         [("helper", "callee", None),
                          ("hp", "argument", 0),
                          ("n", "argument", 1),
                          ("other", "argument", 2)])
        self.assertEqual([r["binding"] for r in call["refs"]],
                         [None, hp["id"], param_n["id"], other["id"]])
        self.assertEqual([r["offset"] for r in call["refs"]],
                         sorted(r["offset"] for r in call["refs"]))
        self.assertSiteKeysMatchOperations(flow, program.extra["syntax_sites"]["run"])

    def test_c_nested_call_refs_and_block_shadowing(self):
        src = '''typedef struct { unsigned hp; } Unit;

unsigned nested(unsigned n, unsigned flag) {
    return helper(n, inner(n + 1, flag), n);
}

unsigned scoped(unsigned n) {
    unsigned next = n;
    {
        unsigned next = 57;
        next = next + 1;
    }
    next = 84;
    return next;
}

unsigned dot(Unit u, unsigned n) {
    u.hp = n;
    return u.hp;
}
'''
        program, flows = parse_flows(src, "nested.c", "c")
        nested = self.assertWellFormed(flows["nested"], "c", "nested")
        param_n = binding_named(nested, "n", "param")
        param_flag = binding_named(nested, "flag", "param")
        call = site_at(nested, line_of(src, "return helper"), "call", "helper")
        self.assertEqual(ref_args(call),
                         [("helper", "callee", None),
                          ("n", "argument", 0),
                          ("inner", "callee", 1),
                          ("n", "argument", 1),
                          ("flag", "argument", 1),
                          ("n", "argument", 2)])
        self.assertEqual([r["binding"] for r in call["refs"]],
                         [None, param_n["id"], None, param_n["id"],
                          param_flag["id"], param_n["id"]])
        inner = next(s for s in nested["sites"].values()
                     if s["category"] == "call" and s["target"]["display"] == "inner")
        self.assertEqual(ref_args(inner),
                         [("inner", "callee", None),
                          ("n", "argument", 0),
                          ("flag", "argument", 1)])

        scoped = self.assertWellFormed(flows["scoped"], "c", "scoped")
        next_bindings = bindings_named(scoped, "next", "local")
        self.assertEqual(len(next_bindings), 2)
        outer_line = line_of(src, "unsigned next = n;")
        inner_line = line_of(src, "unsigned next = 57;")
        inner_assign_line = line_of(src, "next = next + 1;")
        outer_assign_line = line_of(src, "next = 84;")
        outer_init = event_at(scoped, outer_line, target="next")
        inner_init = event_at(scoped, inner_line, target="next")
        inner_assign = event_at(scoped, inner_assign_line, target="next")
        outer_assign = event_at(scoped, outer_assign_line, target="next")
        self.assertNotEqual(outer_init["binding"], inner_init["binding"])
        self.assertEqual(outer_init["binding"], outer_assign["binding"])
        self.assertEqual(inner_init["binding"], inner_assign["binding"])
        outer_binding = next(b for b in next_bindings if b["id"] == outer_init["binding"])
        inner_binding = next(b for b in next_bindings if b["id"] == inner_init["binding"])
        self.assertEqual(outer_binding["scope"], "fn")
        self.assertNotEqual(inner_binding["scope"], "fn")
        self.assertTrue(inner_binding["scope"].startswith("block:"))
        # After the block, `next` resolves to the outer binding, not the shadow.
        self.assertEqual([(r["name"], r["role"], r["binding"]) for r in outer_assign["refs"]], [])
        self.assertEqual([(r["name"], r["role"], r["binding"]) for r in inner_assign["refs"]],
                         [("next", "value", inner_init["binding"])])

        dot = self.assertWellFormed(flows["dot"], "c", "dot")
        dot_field = binding_named(dot, "hp", "field")
        self.assertEqual((dot_field["receiver"], dot_field["field"]), ("u", "hp"))
        dot_write = event_at(dot, line_of(src, "u.hp = n"), target="u.hp")
        self.assertEqual(dot_write["binding"], dot_field["id"])
        self.assertEqual([(r["name"], r["role"], r["binding"]) for r in dot_write["refs"]],
                         [("n", "value", binding_named(dot, "n", "param")["id"])])

    def test_c_escaped_callback_and_partial_omission(self):
        src = '''typedef unsigned (*Apply)(unsigned *, unsigned);
unsigned alias(unsigned n, Apply cb) {
    unsigned slot = 5;
    cb(&slot, 7);
    return slot;
}
'''
        program, flows = parse_flows(src, "alias.c", "c")
        alias = self.assertWellFormed(flows["alias"], "c", "alias")
        slot = binding_named(alias, "slot", "local")
        self.assertTrue(slot["escaped"])
        cb = binding_named(alias, "cb", "param")
        line_cb = line_of(src, "cb(&slot, 7);")
        call = site_at(alias, line_cb, "call", "cb")
        self.assertEqual(call["target"]["display"], "cb")
        self.assertEqual([(r["name"], r["role"], r["arg_index"]) for r in call["refs"]],
                         [("cb", "callee", None), ("slot", "argument", 0)])
        self.assertEqual(call["refs"][0]["binding"], cb["id"])
        self.assertEqual(call["refs"][1]["binding"], slot["id"])
        self.assertTrue(call.get("unknown"))

        # A local syntax error drops the damaged function's flow but keeps the
        # clean function's facts (partial recovery).
        partial = '''unsigned good(unsigned n) { if (n > 1) { return helper(n); } return n; }
unsigned broken(unsigned n) { x = = 1; return n; }
'''
        program2, flows2 = parse_flows(partial, "partial.c", "c")
        self.assertEqual(program2.extra.get("syntax_state"), "partial")
        self.assertIn("good", flows2)
        self.assertNotIn("broken", flows2)
        good = self.assertWellFormed(flows2["good"], "c", "good")
        self.assertTrue(good["sites"])
        self.assertEqual(good["sites"], {
            "%d:%d:%s" % (s["line"], s["col"], s["category"]): good["sites"]["%d:%d:%s" % (s["line"], s["col"], s["category"])]
            for s in program2.extra["syntax_sites"]["good"]})


GD_SRC = '''class_name Meter
var hp: int = 10
var other: int = 0

func bump(n: int, flag: bool) -> int:
    if flag:
        self.hp = 45
    else:
        self.other = self.hp
    n = 84
    self.hp = n
    var total = 12; total = 83
    self.other = total
    var quota = 5 if flag else 6
    # quota = 73
    var text = "quota = 73"
    self.hp = quota
    var tmp = n
    n = 99
    var out = tmp
    self.other = out
    var label = "中文"; var count2 = 5
    return helper(self.hp, n, self.other)
'''


class GdscriptFlowFactsTests(FlowContractMixin, unittest.TestCase):
    def test_gdscript_fields_branches_same_line_old_value_and_call_slots(self):
        program, flows = parse_flows(GD_SRC, "meter.gd", "gdscript")
        self.assertEqual(program.extra.get("syntax_state"), "ok")
        self.assertIn("Meter.bump", flows)
        flow = self.assertWellFormed(flows["Meter.bump"], "gdscript", "Meter.bump")
        self.assertEqual([p["name"] for p in flow["params"]], ["n", "flag"])
        param_n = binding_named(flow, "n", "param")
        param_flag = binding_named(flow, "flag", "param")

        # Class member fields are field bindings with field_init events.
        hp = binding_named(flow, "hp", "field")
        self.assertEqual((hp["receiver"], hp["field"]), ("self", "hp"))
        other = binding_named(flow, "other", "field")
        self.assertEqual((other["receiver"], other["field"]), ("self", "other"))
        line_hp_init = line_of(GD_SRC, "var hp: int = 10")
        hp_init = event_at(flow, line_hp_init, kind="field_init")
        self.assertEqual(hp_init["binding"], hp["id"])
        self.assertEqual(hp_init["guards"], [])
        self.assertEqual(hp_init["rhs_text"], "10")
        self.assertFalse(hp_init["loop"])

        line_if = line_of(GD_SRC, "if flag:")
        line_hp = line_of(GD_SRC, "self.hp = 45")
        line_else = line_of(GD_SRC, "else:")
        line_else_read = line_of(GD_SRC, "self.other = self.hp")
        hp_ev = event_at(flow, line_hp, target="self.hp")
        self.assertEqual(hp_ev["binding"], hp["id"])
        self.assertEqual(hp_ev["guards"], [{"text": "flag", "taken": True, "line": line_if}])
        self.assertEqual(hp_ev["rhs_text"], "45")
        self.assertEqual(hp_ev["refs"], [])
        hp_site = site_at(flow, line_hp, "write", "self.hp")
        self.assertEqual(hp_site["target"], {"binding": hp["id"], "display": "self.hp"})
        self.assertEqual(hp_site["guards"], [{"text": "flag", "taken": True, "line": line_if}])
        self.assertEqual([(r["name"], r["role"], r["binding"]) for r in hp_site["refs"]],
                         [("hp", "target", hp["id"])])
        other_ev = event_at(flow, line_else_read, target="self.other")
        self.assertEqual(other_ev["binding"], other["id"])
        self.assertEqual(other_ev["guards"], [{"text": "flag", "taken": False, "line": line_if}])
        self.assertEqual([(r["name"], r["role"], r["binding"]) for r in other_ev["refs"]],
                         [("hp", "value", hp["id"])])
        read_site = site_at(flow, line_else_read, "read", "self.hp")
        self.assertEqual(read_site["guards"], [{"text": "flag", "taken": False, "line": line_if}])
        self.assertEqual([(r["name"], r["role"], r["binding"]) for r in read_site["refs"]],
                         [("hp", "target", hp["id"])])

        # Parameter reassignment and same-line declaration/repeat.
        n84 = event_at(flow, line_of(GD_SRC, "n = 84"), target="n")
        self.assertEqual(n84["binding"], param_n["id"])
        self.assertEqual(n84["rhs_text"], "84")
        line_total = line_of(GD_SRC, "var total = 12; total = 83")
        total_events = events_at(flow, line_total, target="total")
        self.assertEqual([e["kind"] for e in total_events], ["init", "assign"])
        self.assertEqual([e["rhs_text"] for e in total_events], ["12", "83"])
        self.assertLess(total_events[0]["offset"], total_events[1]["offset"])
        total = binding_named(flow, "total", "local")
        self.assertEqual(total_events[0]["binding"], total["id"])
        self.assertEqual(total_events[1]["binding"], total["id"])

        # Old value capture: tmp = n; n = 99; out = tmp.
        tmp = binding_named(flow, "tmp", "local")
        tmp_ev = event_at(flow, line_of(GD_SRC, "var tmp = n"), target="tmp")
        self.assertEqual(tmp_ev["kind"], "init")
        self.assertEqual([(r["name"], r["role"], r["binding"]) for r in tmp_ev["refs"]],
                         [("n", "value", param_n["id"])])
        n99 = event_at(flow, line_of(GD_SRC, "n = 99"), target="n")
        self.assertEqual(n99["binding"], param_n["id"])
        out_ev = event_at(flow, line_of(GD_SRC, "var out = tmp"), target="out")
        self.assertEqual([(r["name"], r["role"], r["binding"]) for r in out_ev["refs"]],
                         [("tmp", "value", tmp["id"])])

        # Comment/string pseudo assignments are ignored.
        line_comment = line_of(GD_SRC, "# quota = 73")
        self.assertEqual(events_at(flow, line_comment), [])
        self.assertEqual([s for s in flow["sites"].values() if s["line"] == line_comment], [])
        quota = binding_named(flow, "quota", "local")
        quota_events = [e for e in flow["events"] if e["binding"] == quota["id"]]
        self.assertEqual(len(quota_events), 1)
        self.assertEqual(quota_events[0]["rhs_text"], "5 if flag else 6")
        line_text = line_of(GD_SRC, 'var text = "quota = 73"')
        text_ev = event_at(flow, line_text, target="text")
        self.assertEqual(text_ev["refs"], [])

        # Unicode prefix: GDScript offsets are UTF-8 byte offsets.
        line_unicode = line_of(GD_SRC, 'var label = "中文"; var count2 = 5')
        count_ev = event_at(flow, line_unicode, target="count2")
        encoded = GD_SRC.encode("utf-8")
        self.assertEqual(encoded[count_ev["offset"]:count_ev["end_offset"]], b"count2")
        self.assertEqual([(e["offset"], e["col"]) for e in flow["events"]],
                         sorted((e["offset"], e["col"]) for e in flow["events"]))

        # Call site slot order and bindings.
        line_ret = line_of(GD_SRC, "return helper(self.hp, n, self.other)")
        call = site_at(flow, line_ret, "call", "helper")
        self.assertEqual(ref_args(call),
                         [("helper", "callee", None),
                          ("hp", "argument", 0),
                          ("n", "argument", 1),
                          ("other", "argument", 2)])
        self.assertEqual([r["binding"] for r in call["refs"]],
                         [None, hp["id"], param_n["id"], other["id"]])
        branch_site = site_at(flow, line_if, "branch")
        self.assertEqual([(r["name"], r["role"], r["binding"]) for r in branch_site["refs"]],
                         [("flag", "condition", param_flag["id"])])
        self.assertEqual(branch_site["guards"], [])
        self.assertSiteKeysMatchOperations(flow, program.extra["syntax"]["Meter.bump"]["sites"])

    def test_gdscript_nested_calls_and_block_shadowing(self):
        src = '''class_name Scoped
var hp: int = 0

func nested(n: int, flag: bool) -> int:
    return helper(n, inner(n + 1, flag), n)

func scoped(n: int) -> int:
    var next = n
    if true:
        var next = 57
        next = next + 1
    next = 84
    return next

func relay(other: Scoped, n: int) -> int:
    other.hp = n
    return other.hp

func use_block(n: int) -> int:
    if true:
        var local = n
        helper(local)
    return n
'''
        program, flows = parse_flows(src, "scope.gd", "gdscript")
        nested = self.assertWellFormed(flows["Scoped.nested"], "gdscript", "Scoped.nested")
        param_n = binding_named(nested, "n", "param")
        param_flag = binding_named(nested, "flag", "param")
        call = site_at(nested, line_of(src, "return helper"), "call", "helper")
        self.assertEqual(ref_args(call),
                         [("helper", "callee", None),
                          ("n", "argument", 0),
                          ("inner", "callee", 1),
                          ("n", "argument", 1),
                          ("flag", "argument", 1),
                          ("n", "argument", 2)])
        self.assertEqual([r["binding"] for r in call["refs"]],
                         [None, param_n["id"], None, param_n["id"],
                          param_flag["id"], param_n["id"]])
        inner = next(s for s in nested["sites"].values()
                     if s["category"] == "call" and s["target"]["display"] == "inner")
        self.assertEqual(ref_args(inner),
                         [("inner", "callee", None),
                          ("n", "argument", 0),
                          ("flag", "argument", 1)])

        scoped = self.assertWellFormed(flows["Scoped.scoped"], "gdscript", "Scoped.scoped")
        next_bindings = bindings_named(scoped, "next", "local")
        self.assertEqual(len(next_bindings), 2)
        line_outer = line_of(src, "var next = n")
        line_inner = line_of(src, "var next = 57")
        line_inner_assign = line_of(src, "next = next + 1")
        line_outer_assign = line_of(src, "next = 84")
        outer_init = event_at(scoped, line_outer, target="next")
        inner_init = event_at(scoped, line_inner, target="next")
        inner_assign = event_at(scoped, line_inner_assign, target="next")
        outer_assign = event_at(scoped, line_outer_assign, target="next")
        self.assertNotEqual(outer_init["binding"], inner_init["binding"])
        self.assertEqual(outer_init["binding"], outer_assign["binding"])
        self.assertEqual(inner_init["binding"], inner_assign["binding"])
        outer_binding = next(b for b in next_bindings if b["id"] == outer_init["binding"])
        inner_binding = next(b for b in next_bindings if b["id"] == inner_init["binding"])
        self.assertEqual(outer_binding["scope"], "fn")
        self.assertTrue(inner_binding["scope"].startswith("block:"))

        relay = self.assertWellFormed(flows["Scoped.relay"], "gdscript", "Scoped.relay")
        relay_fields = [b for b in relay["bindings"]
                        if b["name"] == "hp" and b["kind"] == "field"
                        and b["receiver"] == "other"]
        self.assertEqual(len(relay_fields), 1)
        relay_field = relay_fields[0]
        self.assertEqual((relay_field["receiver"], relay_field["field"]), ("other", "hp"))
        relay_write = event_at(relay, line_of(src, "other.hp = n"), target="other.hp")
        self.assertEqual(relay_write["binding"], relay_field["id"])
        self.assertEqual([(r["name"], r["role"], r["binding"]) for r in relay_write["refs"]],
                         [("n", "value", binding_named(relay, "n", "param")["id"])])

        use_block = self.assertWellFormed(flows["Scoped.use_block"], "gdscript",
                                          "Scoped.use_block")
        local = binding_named(use_block, "local", "local")
        self.assertTrue(local["scope"].startswith("block:"))
        call = site_at(use_block, line_of(src, "helper(local)"), "call", "helper")
        self.assertEqual([(r["name"], r["role"], r["binding"]) for r in call["refs"]],
                         [("helper", "callee", None), ("local", "argument", local["id"])])

    def test_gdscript_lambda_capture_alias_and_broken_omission(self):
        src = '''class_name Collector

func outer(n: int) -> int:
    var cb = func(x: int) -> int:
        n = x
        return n
    cb.call(5)
    return n
'''
        program, flows = parse_flows(src, "capture.gd", "gdscript")
        outer = self.assertWellFormed(flows["Collector.outer"], "gdscript", "Collector.outer")
        param_n = binding_named(outer, "n", "param")
        capture = [e for e in outer["events"] if e["kind"] == "capture"]
        self.assertEqual(len(capture), 1)
        self.assertEqual(capture[0]["binding"], param_n["id"])
        self.assertEqual(capture[0]["unknown"], True)
        self.assertEqual(capture[0]["guards"], [])
        self.assertFalse(capture[0]["loop"])
        self.assertEqual(capture[0]["target"], "n")

        inner_key = "Collector.outer.cb"
        self.assertIn(inner_key, flows)
        inner = self.assertWellFormed(flows[inner_key], "gdscript", inner_key)
        captured = binding_named(inner, "n")
        self.assertEqual(captured["id"], param_n["id"])
        inner_assign = event_at(inner, line_of(src, "n = x"), target="n")
        self.assertEqual(inner_assign["binding"], param_n["id"])
        self.assertEqual([(r["name"], r["role"], r["binding"]) for r in inner_assign["refs"]],
                         [("x", "value", binding_named(inner, "x", "param")["id"])])

        # Assigning a lambda to a local creates an alias: the local is escaped and
        # calls through it are flagged unknown rather than resolved to a target.
        cb = binding_named(outer, "cb", "local")
        self.assertTrue(cb["escaped"])
        line_call = line_of(src, "cb.call(5)")
        alias_call = site_at(outer, line_call, "call", "cb.call")
        self.assertTrue(alias_call.get("unknown"))
        self.assertEqual(alias_call["target"]["binding"], None)
        self.assertEqual([(r["name"], r["role"], r["binding"]) for r in alias_call["refs"]],
                         [("cb", "value", cb["id"]), ("call", "callee", None)])

        # Broken function: no flow entry, clean siblings keep facts.
        partial = '''class_name Pos
func good(n: int) -> int:
    n = 5
    return n

func broken(n: int) -> int:
    var x = = 1
    return n
'''
        program2, flows2 = parse_flows(partial, "pos.gd", "gdscript")
        self.assertEqual(program2.extra.get("syntax_state"), "partial")
        self.assertIn("Pos.good", flows2)
        self.assertNotIn("Pos.broken", flows2)
        good = self.assertWellFormed(flows2["Pos.good"], "gdscript", "Pos.good")
        self.assertEqual(event_at(good, line_of(partial, "n = 5"), target="n")["kind"], "assign")


if __name__ == "__main__":
    unittest.main()
