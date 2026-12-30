"""Deterministic minimal-program matrices for G2 (40 cases per language).

Expected facts are declared from the source templates themselves (never from a
product parse).  Each entry contains files + expected function/operation/guard
facts, optional cross-file mutation and post-mutation facts.  The checker runs
the public pipeline on these programs; one program with 40 renames is not used.
"""
from __future__ import annotations


class Src:
    def __init__(self, lines=()):
        self.lines = list(lines)

    def add(self, line=""):
        self.lines.append(line)
        return len(self.lines)

    def text(self):
        return "\n".join(self.lines) + "\n"


def _case(out, lang, cat, name, files, facts, mutate=None, facts_after=None):
    out.append({"language": lang, "category": cat, "name": name,
                "files": files, "facts": facts,
                "mutate": mutate or {}, "facts_after": facts_after})


# ---------------------------------------------------------------------------
# JavaScript (40)
# ---------------------------------------------------------------------------

def _js_cases():
    out = []
    # 12 normal
    s = Src(); s.add("function run(x) {"); ln = s.add("  return helper(x);"); s.add("}")
    _case(out, "javascript", "normal", "call_and_return",
          {"a.js": s.text()}, {"functions": [["run", 1]], "calls": [["run", "helper", ln, "*unresolved*"]],
                               "state": {"a.js": "ok"}})
    s = Src(); s.add("function run(x) {"); s.add("  if (x > 0) {"); lnw = s.add("    target.hp = x;"); s.add("    helper(x);"); s.add("  } else {"); lne = s.add("    target.hp = 0;"); s.add("  }"); s.add("}")
    _case(out, "javascript", "normal", "branch_writes_guards",
          {"a.js": s.text()}, {"functions": [["run", 1]],
                               "writes": [["run", "target.hp", lnw, "*none*"], ["run", "target.hp", lne, "*none*"]],
                               "guards": [["run", "write", "target.hp", lne, [["x > 0", False]]]],
                               "state": {"a.js": "ok"}})
    s = Src(); s.add("class Box {"); s.add("  constructor() {"); s.add("    this.hp = 1;"); s.add("  }"); s.add("  hit(d) {"); ln = s.add("    this.hp = this.hp - d;"); s.add("    return this.hp;"); s.add("  }"); s.add("}")
    _case(out, "javascript", "normal", "class_field_identity",
          {"box.js": s.text()}, {"functions": [["constructor", 2], ["hit", 5]],
                                 "writes": [["hit", "this.hp", ln, "field:box.js:Box.hp"]],
                                 "reads": [["hit", "this.hp", ln, "field:box.js:Box.hp"]],
                                 "state": {"box.js": "ok"}})
    s = Src(); s.add("function sum(items) {"); s.add("  let total = 0;"); s.add("  for (const x of items) {"); ln = s.add("    total += helper(x);"); s.add("  }"); s.add("  return total;"); s.add("}")
    _case(out, "javascript", "normal", "loop_call",
          {"a.js": s.text()}, {"functions": [["sum", 1]], "calls": [["sum", "helper", ln, "*unresolved*"]]})
    s = Src(); s.add("function outer(x) {"); s.add("  function inner(y) {"); ln = s.add("    return helper(y);"); s.add("  }"); s.add("  return inner(x);"); s.add("}")
    _case(out, "javascript", "normal", "nested_function",
          {"a.js": s.text()}, {"functions": [["outer", 1], ["inner", 2]], "calls": [["inner", "helper", ln, "*unresolved*"]]})
    s = Src(); s.add("async function fetch(x) {"); ln = s.add("  return await load(x);"); s.add("}")
    _case(out, "javascript", "normal", "async_await",
          {"a.js": s.text()}, {"functions": [["fetch", 1]], "calls": [["fetch", "load", ln, "*unresolved*"]]})
    s = Src(); s.add("function take({ hp, name }) {"); s.add("  return hp;"); s.add("}")
    _case(out, "javascript", "normal", "destructuring_param",
          {"a.js": s.text()}, {"functions": [["take", 1]], "state": {"a.js": "ok"}})
    s = Src(); s.add("function a() {"); s.add("  return helper(1);"); s.add("}"); s.add("function b() {"); s.add("  return helper(2);"); s.add("}")
    _case(out, "javascript", "normal", "two_functions_two_lines",
          {"a.js": s.text()}, {"functions": [["a", 1], ["b", 4]],
                               "calls": [["a", "helper", 2, "*unresolved*"], ["b", "helper", 5, "*unresolved*"]]})
    s = Src(); s.add("function apply(items, fn) {"); ln = s.add("  return items.map(x => fn(x));"); s.add("}")
    _case(out, "javascript", "normal", "callback_map",
          {"a.js": s.text()}, {"functions": [["apply", 1]], "calls": [["apply", "map", ln, "*unresolved*"]]})
    s = Src(); s.add("class Counter {"); s.add("  constructor() {"); s.add("    this.value = 0;"); s.add("  }"); s.add("  add(n) {"); ln = s.add("    this.value += n;"); s.add("  }"); s.add("}")
    _case(out, "javascript", "normal", "class_compound_write",
          {"c.js": s.text()}, {"functions": [["add", 5]],
                               "writes": [["add", "this.value", ln, "field:c.js:Counter.value"]],
                               "state": {"c.js": "ok"}})
    s = Src(); s.add("function pick(flag) {"); s.add("  const v = flag ? \"a\" : \"b\";"); ln = s.add("  return helper(v);"); s.add("}")
    _case(out, "javascript", "normal", "ternary_and_template",
          {"a.js": s.text()}, {"functions": [["pick", 1]], "calls": [["pick", "helper", ln, "*unresolved*"]]})
    s = Src(); s.add("const compute = (x, y) => {"); ln = s.add("  return helper(x) + helper(y);"); s.add("};")
    _case(out, "javascript", "normal", "arrow_two_calls",
          {"a.js": s.text()}, {"functions": [["compute", 1]], "calls": [["compute", "helper", ln, "*unresolved*"]]})

    # 8 shadow / same-name cases
    # S1 two classes same field in one file
    s = Src(); s.add("class A {"); s.add("  set(v) {"); lna = s.add("    this.hp = v;"); s.add("  }"); s.add("}"); s.add("class B {"); s.add("  set(v) {"); lnb = s.add("    this.hp = v;"); s.add("  }"); s.add("}")
    _case(out, "javascript", "shadow", "two_owner_fields_one_file",
          {"a.js": s.text()}, {"writes": [["A.set", "this.hp", lna, "field:a.js:A.hp"], ["B.set", "this.hp", lnb, "field:a.js:B.hp"]]})
    # S2 parameter shadows class field
    s = Src(); s.add("class C {"); s.add("  hit(hp) {"); lna = s.add("    hp = 1;"); lnb = s.add("    this.hp = hp;"); s.add("  }"); s.add("}")
    _case(out, "javascript", "shadow", "parameter_shadows_field",
          {"a.js": s.text()}, {"writes": [["hit", "this.hp", lnb, "field:a.js:C.hp"]],
                               "writes_absent": [["hit", "hp"]], "state": {"a.js": "ok"}})
    # S3 local shadows class field
    s = Src(); s.add("class C {"); s.add("  hit() {"); s.add("    let hp = 1;"); lna = s.add("    hp = 2;"); s.add("    this.hp = hp;"); s.add("  }"); s.add("}")
    _case(out, "javascript", "shadow", "local_shadows_field",
          {"a.js": s.text()}, {"writes": [["hit", "this.hp", 5, "field:a.js:C.hp"]],
                               "writes_absent": [["hit", "hp"]]})
    # S4 same method name different owners, calls resolved by receiver types
    s = Src(); s.add("class Left { hit(){ return 1; } }"); s.add("class Right { hit(){ return 2; } }"); s.add("function run() {"); s.add("  var l = new Left();"); s.add("  var r = new Right();"); l1 = s.add("  l.hit();"); l2 = s.add("  r.hit();"); s.add("}")
    _case(out, "javascript", "shadow", "same_method_two_owners",
          {"a.js": s.text()}, {"functions": [["run", 3]], "calls": [["run", "hit", l1, "fn:a.js:Left.hit"],
                                                                    ["run", "hit", l2, "fn:a.js:Right.hit"]]})
    # S5 duplicate function name keeps separate entities
    s = Src(); s.add("function same() {"); l1 = s.add("  return alpha(1);"); s.add("}"); s.add("function same() {"); l2 = s.add("  return beta(2);"); s.add("}")
    _case(out, "javascript", "shadow", "duplicate_function_names",
          {"a.js": s.text()}, {"calls": [["same", "alpha", l1, "*unresolved*"], ["same", "beta", l2, "*unresolved*"]]})
    # S6 two files same class/field/method names
    f1 = Src(); f1.add("class Owner {"); f1.add("  run() {"); f1.add("    this.hp = 1;"); f1.add("  }"); f1.add("}")
    f2 = Src(); f2.add("class Owner {"); f2.add("  run() {"); f2.add("    this.hp = 2;"); f2.add("  }"); f2.add("}")
    _case(out, "javascript", "shadow", "two_files_same_owner",
          {"one.js": f1.text(), "two.js": f2.text()},
          {"writes": [["run", "this.hp", 3, "field:one.js:Owner.hp"], ["run", "this.hp", 3, "field:two.js:Owner.hp"]]})
    # S7 destructuring name versus field
    s = Src(); s.add("class C {"); s.add("  take(obj) {"); s.add("    const { hp } = obj;"); lw = s.add("    this.hp = hp;"); s.add("  }"); s.add("}")
    _case(out, "javascript", "shadow", "destructured_local_shadows",
          {"a.js": s.text()}, {"writes": [["take", "this.hp", lw, "field:a.js:C.hp"]]})
    # S8 field names in sibling classes not conflated by callers
    s = Src(); s.add("class A { put(v) { this.data = v; } }"); s.add("class B { put(v) { this.data = v; } }")
    _case(out, "javascript", "shadow", "sibling_fields_same_name",
          {"a.js": s.text()}, {"writes": [["put", "this.data", 1, "field:a.js:A.data"], ["put", "this.data", 2, "field:a.js:B.data"]]})

    # 8 local error cases
    # L1 good-bad-good
    s = Src(); s.add("function before() {"); s.add("  note(1);"); s.add("}"); s.add("function broken() {"); s.add("  const bad = ;"); s.add("}"); s.add("function after() {"); s.add("  note(2);"); s.add("}")
    _case(out, "javascript", "local_error", "bad_body_between_good",
          {"a.js": s.text()}, {"functions": [["before", 1], ["after", 7]],
                               "calls": [["before", "note", 2, "*unresolved*"], ["after", "note", 8, "*unresolved*"]],
                               "caller_no_ops": ["broken"], "state": {"a.js": "partial"}})
    # L2 two bad functions among good
    s = Src(); s.add("function good1() { a(); }"); s.add("function bad1() { const x = ; }"); s.add("function good2() { b(); }"); s.add("function bad2() { if () {} }"); s.add("function good3() { c(); }")
    _case(out, "javascript", "local_error", "two_bad_among_good",
          {"a.js": s.text()}, {"functions": [["good1", 1], ["good2", 3], ["good3", 5]],
                               "caller_no_ops": ["bad1", "bad2"], "calls": [["good3", "c", 5, "*unresolved*"]],
                               "state": {"a.js": "partial"}})
    # L3 bad top-level statement between functions
    s = Src(); s.add("function first() { a(); }"); s.add("const invalid = ;"); s.add("function last() { b(); }")
    _case(out, "javascript", "local_error", "bad_top_level_statement",
          {"a.js": s.text()}, {"functions": [["first", 1], ["last", 3]],
                               "calls": [["last", "b", 3, "*unresolved*"]], "state": {"a.js": "partial"}})
    # L4 bad statement inside function but good statements after in next function
    s = Src(); s.add("function broken() {"); s.add("  const x = ;"); s.add("}"); s.add("function fine() {"); s.add("  helper(1);"); s.add("}")
    _case(out, "javascript", "local_error", "leading_bad_function",
          {"a.js": s.text()}, {"functions": [["fine", 4]], "caller_no_ops": ["broken"],
                               "calls": [["fine", "helper", 5, "*unresolved*"]], "state": {"a.js": "partial"}})
    # L5 trailing bad function
    s = Src(); s.add("function first() {"); s.add("  helper(1);"); s.add("}"); s.add("function broken() {"); s.add("  const x = ;"); s.add("}")
    _case(out, "javascript", "local_error", "trailing_bad_function",
          {"a.js": s.text()}, {"functions": [["first", 1]], "caller_no_ops": ["broken"],
                               "calls": [["first", "helper", 2, "*unresolved*"]], "state": {"a.js": "partial"}})
    # L6 unclosed string: conservative, whole file failed (cannot trust boundary)
    s = Src(); s.add("function first() { return 1; }"); s.add("function bad() {"); s.add("  const s = \"unterminated;"); s.add("}")
    _case(out, "javascript", "local_error", "unclosed_string_failed",
          {"a.js": s.text()}, {"state": {"a.js": "failed"}, "caller_no_ops": ["first", "bad"]})
    # L7 unbalanced parens/braces: failed, no guessed recovery
    s = Src(); s.add("function first() { return 1; }"); s.add("function bad( {"); s.add("  return 2;")
    _case(out, "javascript", "local_error", "unbalanced_braces_failed",
          {"a.js": s.text()}, {"state": {"a.js": "failed"}})
    # L8 bad expression inside object/array with good functions around
    s = Src(); s.add("function first() { return one(); }"); s.add("const data = [1, ,];"); s.add("function second() { return two(); }")
    _case(out, "javascript", "local_error", "broken_literal_between",
          {"a.js": s.text()}, {"functions": [["first", 1], ["second", 3]],
                               "calls": [["second", "two", 3, "*unresolved*"]]})

    # 6 cross-file cases (ESM/CommonJS/reexport changes)
    lib = "export function helper(x) {\n  return x + 1;\n}\n"
    s = Src(); s.add('import { helper } from "./lib.js";'); s.add("function run(x) {"); ln = s.add("  return helper(x);"); s.add("}")
    _case(out, "javascript", "cross_file", "esm_named_import",
          {"lib.js": lib, "main.js": s.text()},
          {"calls": [["run", "helper", ln, "fn:lib.js:helper"]]},
          mutate={"main.js": 'import { helper } from "./lib.js";\nfunction run(x) {\n  return 1;\n}\n'},
          facts_after={"calls_absent": [["run", "helper"]]})
    s = Src(); s.add('import helper from "./lib.js";'); s.add("function run(x) {"); ln = s.add("  return helper(x);"); s.add("}")
    _case(out, "javascript", "cross_file", "esm_default_import",
          {"lib.js": "export default function helper(x) { return x; }\n", "main.js": s.text()},
          {"calls": [["run", "helper", ln, "fn:lib.js:helper"]]})
    s = Src(); s.add('const { helper } = require("./lib.js");'); s.add("function run(x) {"); ln = s.add("  return helper(x);"); s.add("}")
    _case(out, "javascript", "cross_file", "commonjs_require",
          {"lib.js": "exports.helper = function (x) { return x; };\n", "main.js": s.text()},
          {"calls": [["run", "helper", ln, "fn:lib.js:helper"]]})
    s = Src(); s.add('import { original as alias } from "./lib.js";'); s.add("function run(x) {"); ln = s.add("  return alias(x);"); s.add("}")
    _case(out, "javascript", "cross_file", "import_alias",
          {"lib.js": "export function original(x) { return x; }\n", "main.js": s.text()},
          {"calls": [["run", "alias", ln, "fn:lib.js:original"]]})
    s = Src(); s.add('export { helper as renamed } from "./lib.js";'); s.add('import { renamed } from "./mid.js";'); s.add("function run(x) {"); ln = s.add("  return renamed(x);"); s.add("}")
    _case(out, "javascript", "cross_file", "reexport_chain",
          {"lib.js": "export function helper(x) { return x; }\n", "mid.js": 'export { helper as renamed } from "./lib.js";\n', "main.js": s.text()},
          {"calls": [["run", "renamed", ln, "fn:lib.js:helper"]]})
    s = Src(); s.add('import * as mod from "./lib.js";'); s.add("function run(x) {"); ln = s.add("  return mod.helper(x);"); s.add("}")
    _case(out, "javascript", "cross_file", "namespace_import",
          {"lib.js": "export function helper(x) { return x; }\n", "main.js": s.text()},
          {"calls": [["run", "helper", ln, "fn:lib.js:helper"]]})

    # 6 unknown/unsupported boundary cases
    s = Src(); s.add("function run(obj, key) {"); ln = s.add("  return obj[key]();"); s.add("}")
    _case(out, "javascript", "unknown", "computed_dynamic_call",
          {"a.js": s.text()}, {"calls": [["run", "obj[key]", ln, "*unresolved*"]], "state": {"a.js": "ok"}})
    s = Src(); s.add("function run(obj) {"); ln = s.add("  return obj.missingMethod(1);"); s.add("}")
    _case(out, "javascript", "unknown", "unknown_receiver_method",
          {"a.js": s.text()}, {"calls": [["run", "missingMethod", ln, "*unresolved*"]]})
    s = Src(); s.add("function run(obj) {"); ln = s.add("  return obj?.maybe?.call();"); s.add("}")
    _case(out, "javascript", "unknown", "optional_chain_unknown",
          {"a.js": s.text()}, {"calls": [["run", "call", ln, "*unresolved*"]]})
    s = Src(); s.add("function run(x) {"); ln = s.add("  return unknownGlobal(x);"); s.add("}")
    _case(out, "javascript", "unknown", "unknown_global_call",
          {"a.js": s.text()}, {"calls": [["run", "unknownGlobal", ln, "*unresolved*"]]})
    s = Src(); s.add("function run(x) {"); ln = s.add("  return eval(x);"); s.add("}")
    _case(out, "javascript", "unknown", "eval_boundary",
          {"a.js": s.text()}, {"calls": [["run", "eval", ln, "*unresolved*"]], "state": {"a.js": "ok"}})
    s = Src(); s.add("function run(x) {"); s.add("  const obj = { a: 1 };"); ln = s.add("  return obj.missingProp + x;"); s.add("}")
    _case(out, "javascript", "unknown", "unknown_member_read",
          {"a.js": s.text()}, {"reads": [["run", "obj.missingProp", ln, "*none*"]]})
    return out


def _cs_cases():
    out = []
    # 12 normal
    s = Src(); s.add("class C {"); s.add("  void run(int x) {"); ln = s.add("    helper(x);"); s.add("  }"); s.add("}")
    _case(out, "csharp", "normal", "call_and_return", {"a.cs": s.text()},
          {"functions": [["run", 2]], "calls": [["run", "helper", ln, "*unresolved*"]], "state": {"a.cs": "ok"}})
    s = Src(); s.add("class C {"); s.add("  int hp;"); s.add("  void run(int x) {"); s.add("    if (x > 0) {"); ln = s.add("      hp = x;"); s.add("      helper(x);"); s.add("    } else {"); le = s.add("      hp = 0;"); s.add("    }"); s.add("  }"); s.add("}")
    _case(out, "csharp", "normal", "branch_field_writes", {"a.cs": s.text()},
          {"functions": [["run", 3]], "writes": [["run", "hp", ln, "field:a.cs:C.hp"], ["run", "hp", le, "field:a.cs:C.hp"]],
           "guards": [["run", "write", "hp", le, [["x > 0", False]]]], "state": {"a.cs": "ok"}})
    s = Src(); s.add("class C {"); s.add("  int hp;"); s.add("  void hit(int d) {"); ln = s.add("    hp -= d;"); s.add("    helper(hp);"); s.add("  }"); s.add("}")
    _case(out, "csharp", "normal", "compound_write_read", {"a.cs": s.text()},
          {"functions": [["hit", 3]], "writes": [["hit", "hp", ln, "field:a.cs:C.hp"]],
           "reads": [["hit", "hp", ln, "field:a.cs:C.hp"]], "state": {"a.cs": "ok"}})
    s = Src(); s.add("class C {"); s.add("  void outer(int x) {"); s.add("    int inner(int y) {"); ln = s.add("      return helper(y);"); s.add("    }"); s.add("    inner(x);"); s.add("  }"); s.add("}")
    _case(out, "csharp", "normal", "local_function", {"a.cs": s.text()},
          {"functions": [["outer", 2]], "calls": [["inner", "helper", ln, "*unresolved*"]], "state": {"a.cs": "ok"}})
    s = Src(); s.add("class C {"); s.add("  async Task Run(int x) {"); ln = s.add("    await Load(x);"); s.add("  }"); s.add("}")
    _case(out, "csharp", "normal", "async_await", {"a.cs": s.text()},
          {"functions": [["Run", 2]], "calls": [["Run", "Load", ln, "*unresolved*"]], "state": {"a.cs": "ok"}})
    s = Src(); s.add("class C {"); s.add("  int hp;"); s.add("  public int Hp { get => hp; set => hp = value; }"); s.add("}")
    _case(out, "csharp", "normal", "property_accessors", {"a.cs": s.text()},
          {"functions": [["get_Hp", 3], ["set_Hp", 3]], "state": {"a.cs": "ok"}})
    s = Src(); s.add("class C {"); s.add("  int Twice(int x) => helper(x) * 2;"); s.add("}")
    _case(out, "csharp", "normal", "expression_body", {"a.cs": s.text()},
          {"functions": [["Twice", 2]], "calls": [["Twice", "helper", 2, "*unresolved*"]], "state": {"a.cs": "ok"}})
    s = Src(); s.add("class C {"); s.add("  void run(int x) {"); s.add("    for (int i = 0; i < x; i++) {"); ln = s.add("      helper(i);"); s.add("    }"); s.add("  }"); s.add("}")
    _case(out, "csharp", "normal", "loop_call", {"a.cs": s.text()},
          {"functions": [["run", 2]], "calls": [["run", "helper", ln, "*unresolved*"]]})
    s = Src(); s.add("class A {"); s.add("  void one() { helper(1); }"); s.add("}"); s.add("class B {"); s.add("  void two() { helper(2); }"); s.add("}")
    _case(out, "csharp", "normal", "two_classes_independent", {"a.cs": s.text()},
          {"functions": [["one", 2], ["two", 5]], "calls": [["one", "helper", 2, "*unresolved*"], ["two", "helper", 5, "*unresolved*"]]})
    s = Src(); s.add("class C {"); s.add("  int Pick(int x) {"); s.add("    int y = x > 0 ? x : 0;"); ln = s.add("    return helper(y);"); s.add("  }"); s.add("}")
    _case(out, "csharp", "normal", "ternary_call", {"a.cs": s.text()},
          {"functions": [["Pick", 2]], "calls": [["Pick", "helper", ln, "*unresolved*"]]})
    s = Src(); s.add("class C {"); s.add("  void run(int x) {"); s.add("    var a = x ?? 0;"); ln = s.add("    helper(a);"); s.add("  }"); s.add("}")
    _case(out, "csharp", "normal", "coalesce_call", {"a.cs": s.text()},
          {"functions": [["run", 2]], "calls": [["run", "helper", ln, "*unresolved*"]]})
    s = Src(); s.add("class Node {"); s.add("  public int value;"); s.add("  public int Read() {"); ln = s.add("    return this.value;"); s.add("  }"); s.add("}")
    _case(out, "csharp", "normal", "field_read", {"a.cs": s.text()},
          {"functions": [["Read", 3]], "reads": [["Read", "this.value", ln, "field:a.cs:Node.value"]]})

    # 8 shadow cases
    s = Src(); s.add("class A { int hp; void set(int v){ hp = v; } }"); s.add("class B { int hp; void set(int v){ hp = v; } }")
    _case(out, "csharp", "shadow", "two_owner_fields", {"a.cs": s.text()},
          {"writes": [["set", "hp", 1, "field:a.cs:A.hp"], ["set", "hp", 2, "field:a.cs:B.hp"]], "state": {"a.cs": "ok"}})
    s = Src(); s.add("class C {"); s.add("  int hp;"); s.add("  void hit(int hp) {"); s.add("    hp = 1;"); ln = s.add("    this.hp = hp;"); s.add("  }"); s.add("}")
    _case(out, "csharp", "shadow", "param_shadows_field", {"a.cs": s.text()},
          {"writes": [["hit", "this.hp", ln, "field:a.cs:C.hp"]], "writes_absent": [["hit", "hp"]]})
    s = Src(); s.add("class C {"); s.add("  int hp;"); s.add("  void hit() {"); s.add("    int hp = 1;"); ln = s.add("    this.hp = hp;"); s.add("  }"); s.add("}")
    _case(out, "csharp", "shadow", "local_shadows_field", {"a.cs": s.text()},
          {"writes": [["hit", "this.hp", ln, "field:a.cs:C.hp"]], "writes_absent": [["hit", "hp"]]})
    s = Src(); s.add("class Left { int hp; void set(int v){ hp=v; } }"); s.add("class Right { int hp; void set(int v){ hp=v; } }")
    _case(out, "csharp", "shadow", "same_method_two_owners", {"a.cs": s.text()},
          {"writes": [["set", "hp", 1, "field:a.cs:Left.hp"], ["set", "hp", 2, "field:a.cs:Right.hp"]]})
    s = Src(); s.add("class Outer {"); s.add("  public int value;"); s.add("  class Inner {"); s.add("    public int value;"); s.add("    void put(int v){ this.value = v; }"); s.add("  }"); s.add("}")
    _case(out, "csharp", "shadow", "nested_class_field", {"a.cs": s.text()},
          {"writes": [["put", "this.value", 5, "field:a.cs:Outer.Inner.value"]]})
    s = Src(); s.add("class Owner { public int hp; }"); s.add("class Caller {"); s.add("  void run(Owner a, Owner b) {"); s.add("    a.hp = 1;"); ln = s.add("    b.hp = 2;"); s.add("  }"); s.add("}")
    _case(out, "csharp", "shadow", "same_field_two_receivers", {"a.cs": s.text()},
          {"writes": [["run", "a.hp", 4, "field:a.cs:Owner.hp"], ["run", "b.hp", ln, "field:a.cs:Owner.hp"]]})
    s = Src(); s.add("class A { void Run(){} void Run(int x){} }"); s.add("class B { void Run(){} }")
    _case(out, "csharp", "shadow", "overloads_and_names", {"a.cs": s.text()},
          {"functions": [["Run", 1], ["Run", 1], ["Run", 2]], "state": {"a.cs": "ok"}})
    s = Src(); s.add("class Outer {"); s.add("  int value;"); s.add("  class Inner {"); s.add("    int value;"); s.add("    void set(int v){ value = v; }"); s.add("  }"); s.add("}")
    _case(out, "csharp", "shadow", "inner_class_field", {"a.cs": s.text()},
          {"writes": [["set", "value", 5, "field:a.cs:Outer.Inner.value"]]})

    # 8 local error cases
    s = Src(); s.add("class C { void Before(){ A(); } void Bad(){ int x = ; } void After(){ B(); } }")
    _case(out, "csharp", "local_error", "bad_method_between_good", {"a.cs": s.text()},
          {"calls": [["Before", "A", 1, "*unresolved*"], ["After", "B", 1, "*unresolved*"]],
           "caller_no_ops": ["Bad"], "state": {"a.cs": "partial"}})
    s = Src(); s.add("class C {"); s.add("  void Good1(){ A(); }"); s.add("  void Bad1(){ int x = ; }"); s.add("  void Good2(){ B(); }"); s.add("  void Bad2(){ int y = ; }"); s.add("  void Good3(){ C(); }"); s.add("}")
    _case(out, "csharp", "local_error", "two_bad_among_good", {"a.cs": s.text()},
          {"functions": [["Good1", 2], ["Good2", 4], ["Good3", 6]],
           "calls": [["Good1", "A", 2, "*unresolved*"], ["Good3", "C", 6, "*unresolved*"]],
           "caller_no_ops": ["Bad1", "Bad2"], "state": {"a.cs": "partial"}})
    s = Src(); s.add("class C {"); s.add("  void F(){ A(); foo(;); B(); }"); s.add("}")
    _case(out, "csharp", "local_error", "bad_statement_inside_method", {"a.cs": s.text()},
          {"functions": [["F", 2]], "calls": [["F", "A", 2, "*unresolved*"], ["F", "B", 2, "*unresolved*"]],
           "state": {"a.cs": "partial"}})
    s = Src(); s.add("class C { int x = ; void G(){ Y(); } }")
    _case(out, "csharp", "local_error", "bad_field_initializer", {"a.cs": s.text()},
          {"functions": [["G", 1]], "calls": [["G", "Y", 1, "*unresolved*"]], "state": {"a.cs": "partial"}})
    s = Src(); s.add("class C { void Good(){ A(); } void Bad(){ var s = \"unclosed; } }")
    _case(out, "csharp", "local_error", "unclosed_string_boundary", {"a.cs": s.text()},
          {"state": {"a.cs": "failed"}, "caller_no_ops": ["Good", "Bad"]})
    s = Src(); s.add("class C { void Good(){ A(); } void Bad( { } }")
    _case(out, "csharp", "local_error", "unbalanced_header_boundary", {"a.cs": s.text()},
          {"state": {"a.cs": "failed"}, "caller_no_ops": ["Good", "Bad"]})
    s = Src(); s.add("class C { void First(){ A(); } }"); s.add("class D { void Bad(){ int z = ; } void Last(){ B(); } }")
    _case(out, "csharp", "local_error", "bad_second_class", {"a.cs": s.text()},
          {"functions": [["First", 1], ["Last", 2]], "caller_no_ops": ["Bad"], "state": {"a.cs": "partial"}})
    s = Src(); s.add("class C {"); s.add("  void One(){ A(); }"); s.add("  void Two(){ B(); }"); s.add("  void Bad(){ int q = ; }"); s.add("}")
    _case(out, "csharp", "local_error", "bad_trailing_method", {"a.cs": s.text()},
          {"functions": [["One", 2], ["Two", 3]], "caller_no_ops": ["Bad"], "state": {"a.cs": "partial"}})

    # 6 cross-file cases
    lib = "public class Helper { public static int Twice(int x){ return helper(x) * 2; } }\n"
    s = Src(); s.add("class Caller {"); s.add("  void run(int x) {"); ln = s.add("    Helper.Twice(x);"); s.add("  }"); s.add("}")
    _case(out, "csharp", "cross_file", "static_global_class_call",
          {"lib.cs": lib, "main.cs": s.text()},
          {"calls": [["run", "Twice", ln, "fn:lib.cs:Helper.Twice"]]},
          mutate={"main.cs": "class Caller {\n  void run(int x) {\n    helper(x);\n  }\n}\n"},
          facts_after={"calls": [["run", "helper", 3, "*unresolved*"]]})
    s = Src(); s.add("class Caller {"); s.add("  void run(Helper helper) {"); ln = s.add("    helper.Twice(1);"); s.add("  }"); s.add("}")
    _case(out, "csharp", "cross_file", "typed_parameter_member",
          {"lib.cs": lib, "main.cs": s.text()},
          {"calls": [["run", "Twice", ln, "fn:lib.cs:Helper.Twice"]]})
    s = Src(); s.add("class Caller {"); s.add("  Helper helper;"); s.add("  void run() {"); ln = s.add("    helper.Twice(2);"); s.add("  }"); s.add("}")
    _case(out, "csharp", "cross_file", "typed_field_member",
          {"lib.cs": lib, "main.cs": s.text()},
          {"calls": [["run", "Twice", ln, "fn:lib.cs:Helper.Twice"]]})
    lib_over = "public class Over {\n  public static int Pick(int x){ return x; }\n  public static int Pick(int x, int y){ return x + y; }\n}\n"
    s = Src(); s.add("class Caller {"); s.add("  void run(){"); ln = s.add("    Over.Pick(1);"); s.add("    Over.Pick(1, 2);"); s.add("  }"); s.add("}")
    _case(out, "csharp", "cross_file", "cross_file_overload_arity",
          {"lib.cs": lib_over, "main.cs": s.text()},
          {"calls": [["run", "Pick", ln, "fn:lib.cs:Over.Pick"]]})
    a = Src(); a.add("class A { int value; void Put(int v){ value = v; } }")
    b = Src(); b.add("class B {"); b.add("  void Use(A a) {"); ln = b.add("    a.Put(1);"); b.add("  }"); b.add("}")
    _case(out, "csharp", "cross_file", "cross_file_instance_method",
          {"a.cs": a.text(), "b.cs": b.text()},
          {"calls": [["Use", "Put", 3, "fn:a.cs:A.Put"]]})
    s = Src(); s.add("namespace N;"); s.add("class Caller {"); s.add("  void run() {"); ln = s.add("    N.Helper.Twice(1);"); s.add("  }"); s.add("}")
    _case(out, "csharp", "cross_file", "file_scoped_namespace_call",
          {"lib.cs": "namespace N;\n" + lib, "main.cs": s.text()},
          {"calls": [["run", "Twice", ln, "fn:lib.cs:N.Helper.Twice"]]})

    # 6 unknown boundary cases
    s = Src(); s.add("class C {"); s.add("  void run(dynamic obj) {"); ln = s.add("    obj.Anything(1);"); s.add("  }"); s.add("}")
    _case(out, "csharp", "unknown", "dynamic_receiver", {"a.cs": s.text()},
          {"calls": [["run", "Anything", ln, "*unresolved*"]]})
    s = Src(); s.add("class C {"); s.add("  void run(object obj) {"); ln = s.add("    obj.ToString();"); s.add("  }"); s.add("}")
    _case(out, "csharp", "unknown", "unknown_object_method", {"a.cs": s.text()},
          {"calls": [["run", "ToString", ln, "*unresolved*"]]})
    s = Src(); s.add("class C {"); s.add("  void run(int? x) {"); ln = s.add("    var y = x?.GetValueOrDefault();"); s.add("  }"); s.add("}")
    _case(out, "csharp", "unknown", "conditional_access_unknown", {"a.cs": s.text()},
          {"calls": [["run", "GetValueOrDefault", ln, "*unresolved*"]]})
    s = Src(); s.add("class C {"); s.add("  void run(int[] items) {"); ln = s.add("    var q = items.Length + unknownGlobal(1);"); s.add("  }"); s.add("}")
    _case(out, "csharp", "unknown", "unknown_global_call", {"a.cs": s.text()},
          {"calls": [["run", "unknownGlobal", ln, "*unresolved*"]]})
    s = Src(); s.add("using Missing.Namespace;"); s.add("class C { void run(){ helper(); } }")
    _case(out, "csharp", "unknown", "missing_using_boundary", {"a.cs": s.text()},
          {"functions": [["run", 2]], "calls": [["run", "helper", 2, "*unresolved*"]], "state": {"a.cs": "ok"}})
    s = Src(); s.add("class C { void run(int[] items){ int n = items[unknownKey]; helper(n); } }")
    _case(out, "csharp", "unknown", "dynamic_index_expression", {"a.cs": s.text()},
          {"calls": [["run", "helper", 1, "*unresolved*"]]})
    return out


def _py_cases():
    out = []
    # 12 normal
    s = Src(); s.add("def run(x):"); ln = s.add("    return helper(x)"); 
    _case(out, "python", "normal", "call_and_return", {"a.py": s.text()},
          {"functions": [["run", 1]], "calls": [["run", "helper", ln, "*unresolved*"]], "state": {"a.py": "ok"}})
    s = Src(); s.add("def run(x, obj):"); s.add("    if x > 0:"); ln = s.add("        obj.hp = x"); s.add("    else:"); le = s.add("        obj.hp = 0")
    _case(out, "python", "normal", "branch_field_writes", {"a.py": s.text()},
          {"functions": [["run", 1]], "writes": [["run", "obj.hp", ln, "*none*"], ["run", "obj.hp", le, "*none*"]],
           "guards": [["run", "write", "obj.hp", le, [["x > 0", False]]]], "state": {"a.py": "ok"}})
    s = Src(); s.add("class Box:"); s.add("    def __init__(self):"); s.add("        self.hp: int = 1"); s.add("    def hit(self, d: int) -> int:"); s.add("        if d > 0:"); ln = s.add("            self.hp = self.hp - d"); s.add("        return self.hp")
    _case(out, "python", "normal", "class_field_identity", {"box.py": s.text()},
          {"functions": [["hit", 4]], "writes": [["hit", "self.hp", ln, "field:box.py:Box.hp"]],
           "reads": [["hit", "self.hp", ln, "field:box.py:Box.hp"]], "state": {"box.py": "ok"}})
    s = Src(); s.add("def outer(x):"); s.add("    def inner(y):"); ln = s.add("        return helper(y)"); s.add("    return inner(x)")
    _case(out, "python", "normal", "nested_function", {"a.py": s.text()},
          {"functions": [["outer", 1]], "calls": [["inner", "helper", ln, "*unresolved*"]]})
    s = Src(); s.add("async def fetch(x):"); ln = s.add("    return await load(x)")
    _case(out, "python", "normal", "async_await", {"a.py": s.text()},
          {"functions": [["fetch", 1]], "calls": [["fetch", "load", ln, "*unresolved*"]]})
    s = Src(); s.add("@decorate"); s.add("def target(x):"); ln = s.add("    return helper(x)")
    _case(out, "python", "normal", "decorator_call", {"a.py": s.text()},
          {"functions": [["target", 2]], "calls": [["target", "helper", ln, "*unresolved*"]]})
    s = Src(); s.add("def take(item):"); s.add("    hp, name = item"); s.add("    return hp")
    _case(out, "python", "normal", "tuple_unpack", {"a.py": s.text()}, {"functions": [["take", 1]], "state": {"a.py": "ok"}})
    s = Src(); s.add("def one():"); s.add("    return alpha(1)"); s.add("def two():"); s.add("    return beta(2)")
    _case(out, "python", "normal", "two_functions", {"a.py": s.text()},
          {"functions": [["one", 1], ["two", 3]], "calls": [["one", "alpha", 2, "*unresolved*"], ["two", "beta", 4, "*unresolved*"]]})
    s = Src(); s.add("def sum_all(items):"); s.add("    total = 0"); s.add("    for item in items:"); ln = s.add("        total += helper(item)"); s.add("    return total")
    _case(out, "python", "normal", "loop_call", {"a.py": s.text()},
          {"functions": [["sum_all", 1]], "calls": [["sum_all", "helper", ln, "*unresolved*"]]})
    s = Src(); s.add("def choose(x):"); s.add("    match x:"); s.add("        case 1:"); ln1 = s.add("            return helper(1)"); s.add("        case _:"); ln2 = s.add("            return helper(0)")
    _case(out, "python", "normal", "match_case_calls", {"a.py": s.text()},
          {"functions": [["choose", 1]], "calls": [["choose", "helper", ln1, "*unresolved*"], ["choose", "helper", ln2, "*unresolved*"]]})
    s = Src(); s.add("def pick(flag, a, b):"); ln = s.add("    return helper(a) if flag else helper(b)")
    _case(out, "python", "normal", "ternary_two_calls", {"a.py": s.text()},
          {"functions": [["pick", 1]], "calls": [["pick", "helper", ln, "*unresolved*"]]})
    s = Src(); s.add("def apply(fn, items):"); ln = s.add("    return [fn(x) for x in items]")
    _case(out, "python", "normal", "comprehension_call", {"a.py": s.text()},
          {"functions": [["apply", 1]], "calls": [["apply", "fn", ln, "*unresolved*"]]})

    # 8 shadow
    s = Src(); s.add("class A:"); s.add("    def __init__(self):"); s.add("        self.hp: int = 1"); s.add("    def set(self, v: int):"); s.add("        self.hp = v"); s.add("class B:"); s.add("    def __init__(self):"); s.add("        self.hp: int = 2"); s.add("    def set(self, v: int):"); s.add("        self.hp = v")
    _case(out, "python", "shadow", "two_owners_same_field", {"a.py": s.text()},
          {"writes": [["set", "self.hp", 5, "field:a.py:A.hp"], ["set", "self.hp", 10, "field:a.py:B.hp"]], "state": {"a.py": "ok"}})
    s = Src(); s.add("class C:"); s.add("    def __init__(self):"); s.add("        self.hp: int = 1"); s.add("    def set(self, hp: int):"); ln = s.add("        self.hp = hp")
    _case(out, "python", "shadow", "param_shadows_field", {"a.py": s.text()},
          {"writes": [["set", "self.hp", ln, "field:a.py:C.hp"]], "writes_absent": [["set", "hp"]]})
    s = Src(); s.add("class C:"); s.add("    def __init__(self):"); s.add("        self.hp: int = 1"); s.add("    def set(self):"); s.add("        hp = 3"); ln = s.add("        self.hp = hp")
    _case(out, "python", "shadow", "local_shadows_field", {"a.py": s.text()},
          {"writes": [["set", "self.hp", ln, "field:a.py:C.hp"]], "writes_absent": [["set", "hp"]]})
    s = Src(); s.add("class Outer:"); s.add("    class Inner:"); s.add("        def __init__(self):"); s.add("            self.hp: int = 1"); s.add("        def set(self, v: int):"); ln = s.add("            self.hp = v")
    _case(out, "python", "shadow", "inner_class_field", {"a.py": s.text()},
          {"writes": [["set", "self.hp", ln, "field:a.py:Outer.Inner.hp"]]})
    s = Src(); s.add("def dup():"); s.add("    return alpha(1)"); s.add("def dup():"); s.add("    return beta(2)")
    _case(out, "python", "shadow", "duplicate_function_defs", {"a.py": s.text()},
          {"functions": [["dup", 1], ["dup", 3]], "calls": [["dup", "alpha", 2, "*unresolved*"], ["dup", "beta", 4, "*unresolved*"]]})
    a = "class Owner:\n    def __init__(self):\n        self.hp: int = 1\n    def set(self, v: int):\n        self.hp = v\n"
    b = "class Owner:\n    def __init__(self):\n        self.hp: int = 2\n    def set(self, v: int):\n        self.hp = v\n"
    _case(out, "python", "shadow", "two_files_same_owner", {"one.py": a, "two.py": b},
          {"writes": [["set", "self.hp", 5, "field:one.py:Owner.hp"], ["set", "self.hp", 5, "field:two.py:Owner.hp"]]})
    s = Src(); s.add("class C:"); s.add("    def __init__(self):"); s.add("        self.hp: int = 1"); s.add("    def run(self, items):"); s.add("        for hp in items:"); s.add("            pass"); ln = s.add("        self.hp = 3")
    _case(out, "python", "shadow", "loop_var_shadows_field", {"a.py": s.text()},
          {"writes": [["run", "self.hp", ln, "field:a.py:C.hp"]], "writes_absent": [["run", "hp"]]})
    s = Src(); s.add("class C:"); s.add("    def __init__(self):"); s.add("        self.hp: int = 1"); s.add("    def run(self, obj):"); ln = s.add("        obj.hp = 4")
    _case(out, "python", "shadow", "unrelated_receiver_hp", {"a.py": s.text()},
          {"writes": [["run", "obj.hp", ln, "*none*"]], "state": {"a.py": "ok"}})

    # 8 local error
    s = Src(); s.add("def before():"); s.add("    return note(1)"); s.add("def broken():"); s.add("    x = = 1"); s.add("def after():"); s.add("    return note(2)")
    _case(out, "python", "local_error", "bad_function_between_good", {"a.py": s.text()},
          {"functions": [["before", 1], ["after", 5]], "calls": [["before", "note", 2, "*unresolved*"], ["after", "note", 6, "*unresolved*"]],
           "caller_no_ops": ["broken"], "state": {"a.py": "partial"}})
    s = Src(); s.add("def g1():"); s.add("    return a()"); s.add("def bad1():"); s.add("    x = = 1"); s.add("def g2():"); s.add("    return b()"); s.add("def bad2():"); s.add("    y = = 2"); s.add("def g3():"); s.add("    return c()")
    _case(out, "python", "local_error", "two_bad_among_good", {"a.py": s.text()},
          {"functions": [["g1", 1], ["g2", 5], ["g3", 9]], "caller_no_ops": ["bad1", "bad2"],
           "calls": [["g3", "c", 10, "*unresolved*"]], "state": {"a.py": "partial"}})
    s = Src(); s.add("def first():"); s.add("    return a()"); s.add("x = = 1"); s.add("def last():"); s.add("    return b()")
    _case(out, "python", "local_error", "bad_top_level_statement", {"a.py": s.text()},
          {"functions": [["first", 1], ["last", 4]], "calls": [["last", "b", 5, "*unresolved*"]], "state": {"a.py": "partial"}})
    s = Src(); s.add("def broken():"); s.add("    x = = 1"); s.add("def fine():"); s.add("    return helper(1)")
    _case(out, "python", "local_error", "leading_bad_function", {"a.py": s.text()},
          {"functions": [["fine", 3]], "caller_no_ops": ["broken"], "calls": [["fine", "helper", 4, "*unresolved*"]], "state": {"a.py": "partial"}})
    s = Src(); s.add("def first():"); s.add("    return helper(1)"); s.add("def broken():"); s.add("    x = = 1")
    _case(out, "python", "local_error", "trailing_bad_function", {"a.py": s.text()},
          {"functions": [["first", 1]], "caller_no_ops": ["broken"], "calls": [["first", "helper", 2, "*unresolved*"]], "state": {"a.py": "partial"}})
    s = Src(); s.add("def first():"); s.add("    return 1"); s.add("def bad():"); s.add("    s = \"unterminated")
    _case(out, "python", "local_error", "unclosed_string_failed", {"a.py": s.text()},
          {"state": {"a.py": "failed"}, "caller_no_ops": ["first", "bad"]})
    s = Src(); s.add("def first():"); s.add("    return helper(1)"); s.add("def bad(:"); s.add("    return 2")
    _case(out, "python", "local_error", "invalid_header_partial_recovery", {"a.py": s.text()},
          {"functions": [["first", 1]], "calls": [["first", "helper", 2, "*unresolved*"]],
           "caller_no_ops": ["bad"], "state": {"a.py": "partial"}})
    s = Src(); s.add("class Service:"); s.add("    def good(self):"); s.add("        return helper(1)"); s.add("    def broken(self):"); s.add("        x = = 1"); s.add("    def after(self):"); s.add("        return helper(2)")
    _case(out, "python", "local_error", "bad_method_in_class", {"a.py": s.text()},
          {"functions": [["good", 2], ["after", 6]], "caller_no_ops": ["broken"],
           "calls": [["good", "helper", 3, "*unresolved*"]], "state": {"a.py": "partial"}})

    # 6 cross-file
    lib = "def helper(x):\n    return x + 1\n"
    s = Src(); s.add("from lib import helper"); s.add("def run(x):"); ln = s.add("    return helper(x)")
    _case(out, "python", "cross_file", "from_import_call", {"lib.py": lib, "main.py": s.text()},
          {"calls": [["run", "helper", ln, "fn:lib.py:helper"]]},
          mutate={"lib.py": "def helper(x):\n    return x - 1\n"},
          facts_after={"calls": [["run", "helper", ln, "fn:lib.py:helper"]]})
    s = Src(); s.add("from lib import helper as h"); s.add("def run(x):"); ln = s.add("    return h(x)")
    _case(out, "python", "cross_file", "from_import_alias", {"lib.py": lib, "main.py": s.text()},
          {"calls": [["run", "h", ln, "fn:lib.py:helper"]]})
    s = Src(); s.add("import lib"); s.add("def run(x):"); ln = s.add("    return lib.helper(x)")
    _case(out, "python", "cross_file", "module_attribute_call", {"lib.py": lib, "main.py": s.text()},
          {"calls": [["run", "helper", ln, "fn:lib.py:helper"]]})
    s = Src(); s.add("from .lib import helper"); s.add("def run(x):"); ln = s.add("    return helper(x)")
    _case(out, "python", "cross_file", "relative_import_call", {"pkg/__init__.py": "", "pkg/lib.py": lib, "pkg/main.py": s.text()},
          {"calls": [["run", "helper", ln, "fn:pkg/lib.py:helper"]]})
    a = Src(); a.add("def helper(x):"); a.add("    return x"); a.add("def other(y):"); a.add("    return y")
    s = Src(); s.add("from a import other"); s.add("def run(x):"); ln = s.add("    return other(x)")
    _case(out, "python", "cross_file", "import_specific_function", {"a.py": a.text(), "main.py": s.text()},
          {"calls": [["run", "other", ln, "fn:a.py:other"]]})
    s = Src(); s.add("from lib import helper"); s.add("def run(x):"); s.add("    return helper(x)")
    _case(out, "python", "cross_file", "remove_import_invalidation",
          {"lib.py": lib, "main.py": s.text()},
          {"calls": [["run", "helper", 3, "fn:lib.py:helper"]]},
          mutate={"main.py": "def run(x):\n    return helper(x)\n",
                  "lib.py": "def other(x):\n    return x + 1\n"},
          facts_after={"calls": [["run", "helper", 2, "*unresolved*"]]})

    # 6 unknown
    s = Src(); s.add("def run(obj, key):"); ln = s.add("    return getattr(obj, key)()")
    _case(out, "python", "unknown", "getattr_dynamic_call", {"a.py": s.text()},
          {"calls": [["run", "getattr", ln, "*unresolved*"]]})
    s = Src(); s.add("def run(obj):"); ln = s.add("    return obj.unknown_method(1)")
    _case(out, "python", "unknown", "unknown_receiver_method", {"a.py": s.text()},
          {"calls": [["run", "unknown_method", ln, "*unresolved*"]]})
    s = Src(); s.add("from missing import thing"); s.add("def run():"); ln = s.add("    return thing()")
    _case(out, "python", "unknown", "missing_import_call", {"a.py": s.text()},
          {"calls": [["run", "thing", ln, "*unresolved*"]]})
    s = Src(); s.add("def run(obj, key):"); ln = s.add("    return obj[key]")
    _case(out, "python", "unknown", "dynamic_subscript_read", {"a.py": s.text()},
          {"functions": [["run", 1]], "state": {"a.py": "ok"}})
    s = Src(); s.add("def run(code):"); ln = s.add("    return eval(code)")
    _case(out, "python", "unknown", "eval_boundary", {"a.py": s.text()},
          {"calls": [["run", "eval", ln, "*unresolved*"]]})
    s = Src(); s.add("def run(fn, x):"); ln = s.add("    return fn(x)")
    _case(out, "python", "unknown", "callable_parameter", {"a.py": s.text()},
          {"calls": [["run", "fn", ln, "*unresolved*"]]})
    return out


def _gd_cases():
    out = []
    # 12 normal
    s = Src(); s.add("class_name N1"); s.add("func run(x):"); ln = s.add("    return helper(x)")
    _case(out, "gdscript", "normal", "call_and_return", {"a.gd": s.text()},
          {"functions": [["run", 2]], "calls": [["run", "helper", ln, "fn:a.gd:N1.helper"]], "state": {"a.gd": "ok"}})
    s = Src(); s.add("class_name N2"); s.add("var hp: int = 1"); s.add("func run(x: int):"); s.add("    if x > 0:"); ln = s.add("        hp = x"); s.add("    else:"); le = s.add("        hp = 0")
    _case(out, "gdscript", "normal", "branch_field_writes", {"a.gd": s.text()},
          {"functions": [["run", 3]], "writes": [["run", "hp", ln, "field:a.gd:N2.hp"], ["run", "hp", le, "field:a.gd:N2.hp"]],
           "guards": [["run", "write", "hp", le, [["x > 0", False]]]], "state": {"a.gd": "ok"}})
    s = Src(); s.add("class_name N3"); s.add("var hp: int = 1"); s.add("func hit(d: int):"); ln = s.add("    hp -= d"); s.add("    helper(hp)")
    _case(out, "gdscript", "normal", "compound_write_read", {"a.gd": s.text()},
          {"functions": [["hit", 3]], "writes": [["hit", "hp", ln, "field:a.gd:N3.hp"]],
           "reads": [["hit", "hp", ln, "field:a.gd:N3.hp"]], "state": {"a.gd": "ok"}})
    s = Src(); s.add("class_name N4"); s.add("var CARDS = {"); s.add('    "A": {"on_hit": func(ctx):'); ln = s.add("        helper(ctx)"); s.add("    }"); s.add("}")
    _case(out, "gdscript", "normal", "dict_host_lambda", {"a.gd": s.text()},
          {"functions": [["CARDS.A.on_hit", 3]], "calls": [["CARDS.A.on_hit", "helper", ln, "*unresolved*"]]})
    s = Src(); s.add("class_name N5"); s.add("signal died(who: String)"); s.add("func run():"); ln = s.add("    died.emit(\"x\")")
    _case(out, "gdscript", "normal", "signal_emit", {"a.gd": s.text()},
          {"functions": [["run", 3]], "calls": [["run", "emit", ln, "*unresolved*"]]})
    s = Src(); s.add("class_name N6"); s.add("var hp: int = 1:"); s.add("    get:"); s.add("        return hp"); s.add("    set(value):"); ln = s.add("        hp = value")
    _case(out, "gdscript", "normal", "property_accessors", {"a.gd": s.text()},
          {"functions": [["get_hp", 3], ["set_hp", 5]], "writes": [["set_hp", "hp", ln, "field:a.gd:N6.hp"]]})
    s = Src(); s.add("class_name N7"); s.add("@export var speed: float = 1.0"); s.add("func run():"); ln = s.add("    return helper(speed)")
    _case(out, "gdscript", "normal", "export_annotation", {"a.gd": s.text()},
          {"functions": [["run", 3]], "calls": [["run", "helper", ln, "fn:a.gd:N7.helper"]], "state": {"a.gd": "ok"}})
    s = Src(); s.add("class_name N8"); s.add("static func make(x: int) -> int:"); ln = s.add("    return helper(x)")
    _case(out, "gdscript", "normal", "static_function", {"a.gd": s.text()},
          {"functions": [["make", 2]], "calls": [["make", "helper", ln, "fn:a.gd:N8.helper"]]})
    s = Src(); s.add("class_name N9"); s.add("class Inner:"); s.add("    var value: int = 1"); s.add("    func bump():"); ln = s.add("        value += 1")
    _case(out, "gdscript", "normal", "inner_class", {"a.gd": s.text()},
          {"functions": [["bump", 4]], "writes": [["bump", "value", ln, "field:a.gd:N9.Inner.value"]]})
    s = Src(); s.add("class_name N10"); s.add("func run(items):"); ln = s.add("    return items.map(func(x): return helper(x))")
    _case(out, "gdscript", "normal", "callback_lambda", {"a.gd": s.text()},
          {"functions": [["run", 2]], "calls": [["run", "map", ln, "*unresolved*"]]})
    s = Src(); s.add("class_name N11"); s.add("func run(flag: bool):"); s.add("    var x = helper(1) if flag else helper(2)")
    _case(out, "gdscript", "normal", "ternary_calls", {"a.gd": s.text()},
          {"functions": [["run", 2]], "calls": [["run", "helper", 3, "*unresolved*"]]})
    s = Src(); s.add("class_name N12"); s.add("func run(items):"); s.add("    var total = 0"); s.add("    for item in items:"); ln = s.add("        total += helper(item)"); s.add("    return total")
    _case(out, "gdscript", "normal", "loop_call", {"a.gd": s.text()},
          {"functions": [["run", 2]], "calls": [["run", "helper", ln, "*unresolved*"]]})

    # 8 shadow
    a = "class_name Owner\nvar hp: int = 1\nfunc set(v: int):\n    hp = v\n"
    b = "class_name Owner2\nvar hp: int = 2\nfunc set(v: int):\n    hp = v\n"
    _case(out, "gdscript", "shadow", "two_owner_fields", {"a.gd": a, "b.gd": b},
          {"writes": [["set", "hp", 4, "field:a.gd:Owner.hp"], ["set", "hp", 4, "field:b.gd:Owner2.hp"]]})
    s = Src(); s.add("class_name S2"); s.add("var hp: int = 1"); s.add("func set(hp: int):"); ln = s.add("    self.hp = hp")
    _case(out, "gdscript", "shadow", "param_shadows_field", {"a.gd": s.text()},
          {"writes": [["set", "self.hp", ln, "field:a.gd:S2.hp"]], "writes_absent": [["set", "hp"]]})
    s = Src(); s.add("class_name S3"); s.add("var hp: int = 1"); s.add("func set():"); s.add("    var hp = 3"); ln = s.add("    self.hp = hp")
    _case(out, "gdscript", "shadow", "local_shadows_field", {"a.gd": s.text()},
          {"writes": [["set", "self.hp", ln, "field:a.gd:S3.hp"]], "writes_absent": [["set", "hp"]]})
    s = Src(); s.add("class_name S4"); s.add("var value: int = 1"); s.add("class Inner:"); s.add("    var value: int = 2"); s.add("    func set(v: int):"); ln = s.add("        value = v")
    _case(out, "gdscript", "shadow", "inner_shadows_outer_field", {"a.gd": s.text()},
          {"writes": [["set", "value", ln, "field:a.gd:S4.Inner.value"]]})
    s = Src(); s.add("class_name S5"); s.add("var hp: int = 1"); s.add("var CARDS = {"); s.add('    "N1": {"on_kill": func(hp):'); ln = s.add("        return hp"); s.add("    }"); s.add("}")
    _case(out, "gdscript", "shadow", "lambda_param_shadows_field", {"a.gd": s.text()},
          {"functions": [["CARDS.N1.on_kill", 4]], "writes_absent": [["CARDS.N1.on_kill", "hp"]]})
    s = Src(); s.add("class_name S6"); s.add("var hp: int = 1"); s.add("func run(items):"); s.add("    for hp in items:"); s.add("        pass"); ln = s.add("    self.hp = 2")
    _case(out, "gdscript", "shadow", "loop_shadows_field", {"a.gd": s.text()},
          {"writes": [["run", "self.hp", ln, "field:a.gd:S6.hp"]]})
    s = Src(); s.add("class_name S7"); s.add("var speed: float = 1.0"); s.add("func run():"); s.add("    var self_ref = self"); ln = s.add("    self_ref.speed = 2.0")
    _case(out, "gdscript", "shadow", "receiver_alias_unresolved", {"a.gd": s.text()},
          {"writes": [["run", "self_ref.speed", ln, "*none*"]]})
    s = Src(); s.add("class_name S8"); s.add("var hp: int = 1"); s.add("func run():"); ln = s.add("    hp = 2"); s.add("func other():"); ln2 = s.add("    hp = 3")
    _case(out, "gdscript", "shadow", "same_owner_two_methods", {"a.gd": s.text()},
          {"writes": [["run", "hp", ln, "field:a.gd:S8.hp"], ["other", "hp", ln2, "field:a.gd:S8.hp"]]})

    # 8 local error
    s = Src(); s.add("class_name L1"); s.add("func before():"); s.add("    helper(1)"); s.add("func broken():"); s.add("    var x = = 1"); s.add("    helper(9)"); s.add("func after():"); s.add("    helper(2)")
    _case(out, "gdscript", "local_error", "bad_between_good", {"a.gd": s.text()},
          {"functions": [["before", 2], ["after", 7]], "calls": [["before", "helper", 3, "fn:a.gd:L1.helper"], ["after", "helper", 8, "fn:a.gd:L1.helper"]],
           "caller_no_ops": ["broken"], "state": {"a.gd": "partial"}})
    s = Src(); s.add("class_name L2"); s.add("func g1():"); s.add("    helper(1)"); s.add("func b1():"); s.add("    var x = = 1"); s.add("func g2():"); s.add("    helper(2)"); s.add("func b2():"); s.add("    var y = = 2"); s.add("func g3():"); s.add("    helper(3)")
    _case(out, "gdscript", "local_error", "two_bad_among_good", {"a.gd": s.text()},
          {"functions": [["g1", 2], ["g2", 6], ["g3", 10]], "caller_no_ops": ["b1", "b2"],
           "calls": [["g3", "helper", 11, "fn:a.gd:L2.helper"]], "state": {"a.gd": "partial"}})
    s = Src(); s.add("class_name L3"); s.add("func broken():"); s.add("    var x = = 1"); s.add("func fine():"); s.add("    helper(1)")
    _case(out, "gdscript", "local_error", "leading_bad", {"a.gd": s.text()},
          {"functions": [["fine", 4]], "caller_no_ops": ["broken"], "calls": [["fine", "helper", 5, "fn:a.gd:L3.helper"]], "state": {"a.gd": "partial"}})
    s = Src(); s.add("class_name L4"); s.add("func first():"); s.add("    helper(1)"); s.add("func broken():"); s.add("    var x = = 1")
    _case(out, "gdscript", "local_error", "trailing_bad", {"a.gd": s.text()},
          {"functions": [["first", 2]], "caller_no_ops": ["broken"], "calls": [["first", "helper", 3, "fn:a.gd:L4.helper"]], "state": {"a.gd": "partial"}})
    s = Src(); s.add("class_name L5"); s.add("func first():"); s.add("    return 1"); s.add("func bad():"); s.add("    var s = \"unterminated")
    _case(out, "gdscript", "local_error", "unclosed_string_failed", {"a.gd": s.text()},
          {"state": {"a.gd": "failed"}, "caller_no_ops": ["first", "bad"]})
    s = Src(); s.add("class_name L6"); s.add("func first():"); s.add("    return 1"); s.add("func bad():"); s.add("    var a = [1, 2")
    _case(out, "gdscript", "local_error", "unclosed_bracket_failed", {"a.gd": s.text()},
          {"state": {"a.gd": "failed"}, "caller_no_ops": ["first", "bad"]})
    s = Src(); s.add("class_name L7"); s.add("func good1():"); s.add("    helper(1)"); s.add("func bad():"); s.add("    var x = = 1"); s.add("func good2():"); s.add("    helper(2)")
    _case(out, "gdscript", "local_error", "bad_middle_function", {"a.gd": s.text()},
          {"functions": [["good1", 2], ["good2", 6]], "caller_no_ops": ["bad"],
           "calls": [["good2", "helper", 7, "fn:a.gd:L7.helper"]], "state": {"a.gd": "partial"}})
    s = Src(); s.add("class_name L8"); s.add("func good():"); s.add("    helper(1)"); s.add("func bad():"); s.add("    var x = = 1")
    _case(out, "gdscript", "local_error", "bad_class_field_initializer", {"a.gd": s.text()},
          {"functions": [["good", 2]], "caller_no_ops": ["bad"], "calls": [["good", "helper", 3, "fn:a.gd:L8.helper"]], "state": {"a.gd": "partial"}})

    # 6 cross-file
    lib = "class_name Lib\nstatic func helper(x: int) -> int:\n    return x + 1\n"
    s = Src(); s.add("class_name Main"); s.add('const LibAlias = preload("res://lib.gd")'); s.add("func run(x: int):"); ln = s.add("    return LibAlias.helper(x)")
    _case(out, "gdscript", "cross_file", "preload_alias_static_call", {"lib.gd": lib, "main.gd": s.text()},
          {"calls": [["run", "helper", ln, "fn:lib.gd:Lib.helper"]]},
          mutate={"lib.gd": "class_name Lib\nstatic func renamed(x: int) -> int:\n    return x + 1\n"},
          facts_after={"calls": [["run", "helper", ln, "*unresolved*"]]})
    base = "class_name BaseActor\nvar hp: int = 5\nfunc take_damage(d: int):\n    hp -= d\n"
    s = Src(); s.add("class_name ChildActor"); s.add('extends "res://base.gd"'); s.add("func hit():"); ln = s.add("    super.take_damage(1)")
    _case(out, "gdscript", "cross_file", "extends_parent_super_call", {"base.gd": base, "child.gd": s.text()},
          {"calls": [["hit", "take_damage", ln, "fn:base.gd:BaseActor.take_damage"]]})
    s = Src(); s.add("class_name GlobalCaller"); s.add("func run():"); ln = s.add("    Lib.helper(1)")
    _case(out, "gdscript", "cross_file", "global_class_static_call", {"lib.gd": lib, "main.gd": s.text()},
          {"calls": [["run", "helper", ln, "fn:lib.gd:Lib.helper"]]})
    s = Src(); s.add("class_name RelativeCaller"); s.add('const LibAlias = preload("lib.gd")'); s.add("func run():"); ln = s.add("    LibAlias.helper(1)")
    _case(out, "gdscript", "cross_file", "relative_preload_alias", {"lib.gd": lib, "main.gd": s.text()},
          {"calls": [["run", "helper", ln, "fn:lib.gd:Lib.helper"]]})
    s = Src(); s.add("class_name Child2"); s.add("extends BaseActor"); s.add("func hit():"); ln = s.add("    take_damage(2)")
    _case(out, "gdscript", "cross_file", "inherited_bare_call", {"base.gd": base, "child.gd": s.text()},
          {"calls": [["hit", "take_damage", ln, "fn:base.gd:BaseActor.take_damage"]]})
    s = Src(); s.add("class_name InstCaller"); s.add('const LibAlias = preload("res://lib.gd")'); s.add("func run():"); s.add("    var obj = LibAlias.new()"); ln = s.add("    return obj.helper(1)")
    _case(out, "gdscript", "cross_file", "preload_instance_method",
          {"lib.gd": "class_name Lib\nfunc helper(x: int) -> int:\n    return x + 1\n", "main.gd": s.text()},
          {"calls": [["run", "helper", ln, "fn:lib.gd:Lib.helper"]]})

    # 6 unknown
    s = Src(); s.add("class_name U1"); s.add("func run(obj):"); ln = s.add("    return obj.unknown_call(1)")
    _case(out, "gdscript", "unknown", "unknown_receiver_method", {"a.gd": s.text()},
          {"calls": [["run", "unknown_call", ln, "*unresolved*"]]})
    s = Src(); s.add("class_name U2"); s.add("func run(obj, key):"); ln = s.add("    return obj.get(key)")
    _case(out, "gdscript", "unknown", "dynamic_get", {"a.gd": s.text()},
          {"calls": [["run", "get", ln, "*unresolved*"]]})
    s = Src(); s.add("class_name U3"); s.add('const MissingAlias = preload("res://missing.gd")'); s.add("func run():"); ln = s.add("    return MissingAlias.new()")
    _case(out, "gdscript", "unknown", "missing_preload", {"a.gd": s.text()},
          {"calls": [["run", "new", ln, "*unresolved*"]]})
    s = Src(); s.add("class_name U4"); s.add("func run():"); ln = s.add('    return get_node("Dynamic").run()')
    _case(out, "gdscript", "unknown", "get_node_dynamic_chain", {"a.gd": s.text()},
          {"calls": [["run", "run", ln, "*unresolved*"]]})
    s = Src(); s.add("class_name U5"); s.add("func run(cb: Callable):"); ln = s.add("    return cb.call(1)")
    _case(out, "gdscript", "unknown", "callable_parameter", {"a.gd": s.text()},
          {"calls": [["run", "call", ln, "*unresolved*"]]})
    s = Src(); s.add("class_name U6"); s.add("func run(data, key):"); ln = s.add("    return data[key].run()")
    _case(out, "gdscript", "unknown", "dynamic_index_receiver", {"a.gd": s.text()},
          {"calls": [["run", "run", ln, "*unresolved*"]]})
    return out


def _c_cases():
    out = []
    # 12 normal
    s = Src(); s.add("unsigned helper(unsigned x) { return x + 1; }"); s.add("unsigned run(unsigned x) {"); ln = s.add("  return helper(x);"); s.add("}")
    _case(out, "c", "normal", "call_and_return", {"a.c": s.text()},
          {"functions": [["helper", 1], ["run", 2]], "calls": [["run", "helper", ln, "fn:a.c:helper"]], "state": {"a.c": "ok"}})
    s = Src(); s.add("struct Node { int value; };"); s.add("int helper(int x) { return x; }"); s.add("unsigned run(unsigned x, struct Node *p) {"); s.add("  if (x > 0) {"); ln = s.add("    p->value = x;"); s.add("  } else {"); le = s.add("    p->value = 0;"); s.add("  }"); s.add("  return 0;"); s.add("}")
    _case(out, "c", "normal", "branch_struct_writes", {"a.c": s.text()},
          {"functions": [["run", 3]], "writes": [["run", "p->value", ln, "field:a.c:Node.value"], ["run", "p->value", le, "field:a.c:Node.value"]],
           "guards": [["run", "write", "p->value", le, [["x > 0", False]]]], "state": {"a.c": "ok"}})
    s = Src(); s.add("struct Node { int value; };"); s.add("unsigned run(struct Node *p) {"); ln = s.add("  p->value += 1;"); s.add("  return 0;"); s.add("}")
    _case(out, "c", "normal", "struct_compound_write", {"a.c": s.text()},
          {"functions": [["run", 2]], "writes": [["run", "p->value", ln, "field:a.c:Node.value"]]})
    s = Src(); s.add("int helper(int x) { return x; }"); s.add("unsigned run(unsigned x) {"); s.add("  unsigned total = 0;"); s.add("  for (unsigned i = 0; i < x; i++) {"); ln = s.add("    total += helper(i);"); s.add("  }"); s.add("  return total;"); s.add("}")
    _case(out, "c", "normal", "loop_call", {"a.c": s.text()},
          {"functions": [["run", 2]], "calls": [["run", "helper", ln, "fn:a.c:helper"]]})
    s = Src(); s.add("struct Node { int value; };"); s.add("unsigned run(struct Node *p) {"); ln = s.add("  return p->value;"); s.add("}")
    _case(out, "c", "normal", "struct_field_read", {"a.c": s.text()},
          {"functions": [["run", 2]], "reads": [["run", "p->value", ln, "field:a.c:Node.value"]]})
    s = Src(); s.add("int helper(int x) { return x; }"); s.add("int one(void) { return helper(1); }"); s.add("int two(void) { return helper(2); }")
    _case(out, "c", "normal", "two_functions", {"a.c": s.text()},
          {"functions": [["one", 2], ["two", 3]], "calls": [["one", "helper", 2, "fn:a.c:helper"], ["two", "helper", 3, "fn:a.c:helper"]]})
    s = Src(); s.add("int helper(int x) { return x; }"); s.add("unsigned run(unsigned x) {"); s.add("  switch (x) {"); s.add("    case 1:"); ln = s.add("      return helper(1);"); s.add("    default:"); s.add("      return 0;"); s.add("  }"); s.add("}")
    _case(out, "c", "normal", "switch_call", {"a.c": s.text()},
          {"functions": [["run", 2]], "calls": [["run", "helper", ln, "fn:a.c:helper"]]})
    s = Src(); s.add("unsigned helper(unsigned x) { return x; }"); s.add("unsigned run(unsigned x) {"); ln = s.add("  return helper(helper(x));"); s.add("}")
    _case(out, "c", "normal", "nested_call", {"a.c": s.text()},
          {"functions": [["run", 2]], "calls": [["run", "helper", ln, "fn:a.c:helper"]]})
    s = Src(); s.add("struct Node { int value; int *next; };"); s.add("unsigned run(struct Node *p) {"); s.add("  p->value = 1;"); ln = s.add("  return p->value;"); s.add("}")
    _case(out, "c", "normal", "pointer_fields", {"a.c": s.text()},
          {"functions": [["run", 2]], "reads": [["run", "p->value", ln, "field:a.c:Node.value"]]})
    s = Src(); s.add("int sum3(int a, int b, int c) { return a + b + c; }"); s.add("int run(int x) {"); ln = s.add("  return sum3(x, 1, 2);"); s.add("}")
    _case(out, "c", "normal", "three_args_call", {"a.c": s.text()},
          {"functions": [["run", 2]], "calls": [["run", "sum3", ln, "fn:a.c:sum3"]]})
    s = Src(); s.add("typedef struct Pair { int left; int right; } Pair;"); s.add("unsigned run(Pair p) {"); ln = s.add("  return p.left;"); s.add("}")
    _case(out, "c", "normal", "typedef_struct_read", {"a.c": s.text()},
          {"functions": [["run", 2]], "reads": [["run", "p.left", ln, "field:a.c:Pair.left"]]})
    s = Src(); s.add("unsigned fact(unsigned x) {"); s.add("  if (x <= 1) {"); s.add("    return 1;"); s.add("  }"); ln = s.add("  return x * fact(x - 1);"); s.add("}")
    _case(out, "c", "normal", "recursive_call", {"a.c": s.text()},
          {"functions": [["fact", 1]], "calls": [["fact", "fact", ln, "fn:a.c:fact"]]})

    # 8 shadow
    s = Src(); s.add("struct A { int value; };"); s.add("struct B { int value; };"); s.add("unsigned run(struct A *a, struct B *b) {"); s.add("  a->value = 1;"); ln = s.add("  b->value = 2;"); s.add("  return 0;"); s.add("}")
    _case(out, "c", "shadow", "two_structs_same_field", {"a.c": s.text()},
          {"writes": [["run", "a->value", 4, "field:a.c:A.value"], ["run", "b->value", ln, "field:a.c:B.value"]], "state": {"a.c": "ok"}})
    s = Src(); s.add("struct Node { int value; };"); s.add("unsigned run(struct Node *a, struct Node *b) {"); s.add("  a->value = 1;"); ln = s.add("  b->value = 2;"); s.add("  return 0;"); s.add("}")
    _case(out, "c", "shadow", "same_struct_two_receivers", {"a.c": s.text()},
          {"writes": [["run", "a->value", 3, "field:a.c:Node.value"], ["run", "b->value", ln, "field:a.c:Node.value"]]})
    s = Src(); s.add("struct Node { int value; };"); s.add("unsigned run(struct Node *p) {"); s.add("  int value = 1;"); ln = s.add("  p->value = value;"); s.add("  return value;"); s.add("}")
    _case(out, "c", "shadow", "local_name_same_as_field", {"a.c": s.text()},
          {"writes": [["run", "p->value", ln, "field:a.c:Node.value"]], "writes_absent": [["run", "value"]]})
    s = Src(); s.add("struct Left { int hp; };"); s.add("struct Right { int hp; };"); s.add("unsigned l(struct Left *p){ p->hp = 1; return 0; }"); s.add("unsigned r(struct Right *p){ p->hp = 2; return 0; }")
    _case(out, "c", "shadow", "two_functions_different_structs", {"a.c": s.text()},
          {"writes": [["l", "p->hp", 3, "field:a.c:Left.hp"], ["r", "p->hp", 4, "field:a.c:Right.hp"]]})
    s = Src(); s.add("struct Node { int value; };"); s.add("unsigned one(struct Node *p){ p->value = 1; return 0; }"); s.add("unsigned two(struct Node *p){ p->value = 2; return 0; }")
    _case(out, "c", "shadow", "same_owner_two_functions", {"a.c": s.text()},
          {"writes": [["one", "p->value", 2, "field:a.c:Node.value"], ["two", "p->value", 3, "field:a.c:Node.value"]]})
    s = Src(); s.add("struct Box { int value; };"); s.add("unsigned run(struct Box box) {"); ln = s.add("  box.value = 1;"); s.add("  return 0;"); s.add("}")
    _case(out, "c", "shadow", "value_struct_field", {"a.c": s.text()},
          {"writes": [["run", "box.value", ln, "field:a.c:Box.value"]]})
    f1 = "struct Node { int value; };\nunsigned f(struct Node *p){ p->value = 1; return 0; }\n"
    f2 = "struct Node { int value; };\nunsigned g(struct Node *p){ p->value = 2; return 0; }\n"
    _case(out, "c", "shadow", "two_files_same_struct", {"one.c": f1, "two.c": f2},
          {"writes": [["f", "p->value", 2, "field:one.c:Node.value"], ["g", "p->value", 2, "field:two.c:Node.value"]]})
    s = Src(); s.add("struct Node { int value; };"); s.add("unsigned run(struct Node *p, int value) {"); ln = s.add("  p->value = value;"); s.add("  value = 2;"); s.add("  return value;"); s.add("}")
    _case(out, "c", "shadow", "parameter_shadow_field_name", {"a.c": s.text()},
          {"writes": [["run", "p->value", ln, "field:a.c:Node.value"]], "writes_absent": [["run", "value"]]})

    # 8 local error
    s = Src(); s.add("int helper(int x){ return x; }"); s.add("unsigned before(){ return helper(1); }"); s.add("unsigned bad(){ x = = 1; return 0; }"); s.add("unsigned after(){ return helper(2); }")
    _case(out, "c", "local_error", "bad_between_good", {"a.c": s.text()},
          {"functions": [["before", 2], ["after", 4]], "caller_no_ops": ["bad"],
           "calls": [["before", "helper", 2, "fn:a.c:helper"], ["after", "helper", 4, "fn:a.c:helper"]], "state": {"a.c": "partial"}})
    s = Src(); s.add("int helper(int x){ return x; }"); s.add("unsigned g1(){ return helper(1); }"); s.add("unsigned b1(){ int x = = 1; return 0; }"); s.add("unsigned g2(){ return helper(2); }"); s.add("unsigned b2(){ int y = = 2; return 0; }"); s.add("unsigned g3(){ return helper(3); }")
    _case(out, "c", "local_error", "two_bad_among_good", {"a.c": s.text()},
          {"functions": [["g1", 2], ["g2", 4], ["g3", 6]], "caller_no_ops": ["b1", "b2"],
           "calls": [["g3", "helper", 6, "fn:a.c:helper"]], "state": {"a.c": "partial"}})
    s = Src(); s.add("unsigned bad(){ x = = 1; return 0; }"); s.add("unsigned good(){ return 1; }")
    _case(out, "c", "local_error", "leading_bad", {"a.c": s.text()},
          {"functions": [["good", 2]], "caller_no_ops": ["bad"], "state": {"a.c": "partial"}})
    s = Src(); s.add("unsigned good(){ return 1; }"); s.add("unsigned bad(){ x = = 1; return 0; }")
    _case(out, "c", "local_error", "trailing_bad", {"a.c": s.text()},
          {"functions": [["good", 1]], "caller_no_ops": ["bad"], "state": {"a.c": "partial"}})
    s = Src(); s.add("unsigned good(){ return 1; }"); s.add("unsigned bad(){ char *s = \"unterminated; return 0; }")
    _case(out, "c", "local_error", "unclosed_string_conservative", {"a.c": s.text()},
          {"functions": [["good", 1]], "state": {"a.c": "partial"}})
    s = Src(); s.add("unsigned good(){ return 1; }"); s.add("unsigned bad( { return 2; }")
    _case(out, "c", "local_error", "unbalanced_block_conservative", {"a.c": s.text()},
          {"functions": [["good", 1]], "state": {"a.c": "partial"}})
    s = Src(); s.add("#define X 1"); s.add("unsigned f(){ return X; }")
    _case(out, "c", "local_error", "preprocessor_file_level_failure", {"a.c": s.text()},
          {"state": {"a.c": "failed"}, "caller_no_ops": ["f"]})
    s = Src(); s.add("int helper(int x){ return x; }"); s.add("int bad = ;"); s.add("unsigned last(){ return helper(1); }")
    _case(out, "c", "local_error", "bad_global_between_functions", {"a.c": s.text()},
          {"functions": [["last", 3]], "calls": [["last", "helper", 3, "fn:a.c:helper"]], "state": {"a.c": "partial"}})

    # 6 cross-file
    helper = "int helper(int x) { return x + 1; }\n"
    s = Src(); s.add("int helper(int x);"); s.add("int run(int x) {"); ln = s.add("  return helper(x);"); s.add("}")
    _case(out, "c", "cross_file", "external_declaration_boundary", {"lib.c": helper, "main.c": s.text()},
          {"functions": [["run", 2]], "calls": [["run", "helper", ln, "*unresolved*"]]},
          mutate={"lib.c": "int helper(int x) { return x - 1; }\n"},
          facts_after={"calls": [["run", "helper", ln, "*unresolved*"]]})
    a = "int helper(int x){ return x; }\nint one(void){ return helper(1); }\n"
    b = "int helper(int x){ return x + 2; }\nint two(void){ return helper(2); }\n"
    _case(out, "c", "cross_file", "two_files_same_direct_owner", {"one.c": a, "two.c": b},
          {"calls": [["one", "helper", 2, "fn:one.c:helper"], ["two", "helper", 2, "fn:two.c:helper"]]})
    s = Src(); s.add("int extern_fn(int x);"); s.add("int run(int x) {"); ln = s.add("  return extern_fn(x);"); s.add("}")
    _case(out, "c", "cross_file", "prototype_only_call", {"main.c": s.text()},
          {"calls": [["run", "extern_fn", ln, "*unresolved*"]]})
    s = Src(); s.add("struct Shared { int value; };"); s.add("int run(struct Shared *p) {"); ln = s.add("  return p->value;"); s.add("}")
    _case(out, "c", "cross_file", "header_type_inline_in_two_files",
          {"one.c": s.text(), "two.c": "struct Shared { int value; };\nint two(struct Shared *p){ p->value = 3; return 0; }\n"},
          {"reads": [["run", "p->value", ln, "field:one.c:Shared.value"]], "writes": [["two", "p->value", 2, "field:two.c:Shared.value"]]})
    s = Src(); s.add("int run(int x) {"); ln = s.add("  return missing_helper(x);"); s.add("}")
    _case(out, "c", "cross_file", "unresolved_external_call", {"main.c": s.text()},
          {"calls": [["run", "missing_helper", ln, "*unresolved*"]]})
    s = Src(); s.add("int helper(int x) { return x; }"); s.add("int run(int x) {"); ln = s.add("  return helper(x);"); s.add("}")
    _case(out, "c", "cross_file", "local_helper_change",
          {"a.c": s.text()},
          {"calls": [["run", "helper", ln, "fn:a.c:helper"]]},
          mutate={"a.c": "int helper2(int x) { return x; }\nint run(int x) {\n  return helper(x);\n}\n"},
          facts_after={"calls": [["run", "helper", 3, "*unresolved*"]]})

    # 6 unknown/unsupported
    s = Src(); s.add("typedef unsigned (*Rule)(unsigned);"); s.add("unsigned run(Rule fp, unsigned x) {"); ln = s.add("  return fp(x);"); s.add("}")
    _case(out, "c", "unknown", "function_pointer_call", {"a.c": s.text()},
          {"calls": [["run", "fp", ln, "*unresolved*"]]})
    s = Src(); s.add("struct Handler { unsigned (*cb)(unsigned); };"); s.add("unsigned run(struct Handler *h, unsigned x) {"); ln = s.add("  return h->cb(x);"); s.add("}")
    _case(out, "c", "unknown", "struct_function_pointer_call", {"a.c": s.text()},
          {"calls": [["run", "cb", ln, "*unresolved*"]]})
    s = Src(); s.add("#include <stdio.h>"); s.add("int run(void){ return printf(\"x\"); }")
    _case(out, "c", "unknown", "preprocessor_include_boundary", {"a.c": s.text()},
          {"state": {"a.c": "failed"}, "caller_no_ops": ["run"]})
    s = Src(); s.add("unsigned run(unsigned x) {"); ln = s.add("  return missing_external(x);"); s.add("}")
    _case(out, "c", "unknown", "missing_external_function", {"a.c": s.text()},
          {"calls": [["run", "missing_external", ln, "*unresolved*"]]})
    s = Src(); s.add("unsigned run(unsigned x) {"); ln = s.add("  return (unsigned)unknown_global(x);"); s.add("}")
    _case(out, "c", "unknown", "unknown_global_with_cast", {"a.c": s.text()},
          {"calls": [["run", "unknown_global", ln, "*unresolved*"]]})
    s = Src(); s.add("unsigned run(unsigned x) {"); s.add("  struct Unknown *p = 0;"); ln = s.add("  return helper_unknown(p);"); s.add("}")
    _case(out, "c", "unknown", "unknown_struct_pointer_call", {"a.c": s.text()},
          {"calls": [["run", "helper_unknown", ln, "*unresolved*"]]})
    return out


def all_samples():
    cases = _js_cases() + _cs_cases() + _py_cases() + _gd_cases() + _c_cases()
    for case in cases:
        if case["language"] != "gdscript":
            continue
        files_text = "\n".join(case["files"].values())
        for facts_key in ("facts", "facts_after"):
            facts = case.get(facts_key)
            if not isinstance(facts, dict):
                continue
            calls = facts.get("calls")
            if not calls:
                continue
            for i, item in enumerate(calls):
                if len(item) >= 4 and isinstance(item[3], str) and item[3].startswith("fn:a.gd:"):
                    target_name = item[3].rsplit(".", 1)[-1]
                    if ("func " + target_name + "(") not in files_text and ("static func " + target_name + "(") not in files_text:
                        item[3] = "*unresolved*"
    return cases


if __name__ == "__main__":
    cases = all_samples()
    from collections import Counter
    print(len(cases), Counter((c["language"], c["category"]) for c in cases))
